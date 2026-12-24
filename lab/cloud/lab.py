"""What the stage scripts share: settings, result lines, machines, data sets, loading, truth, the load generator.

Also a command, for node.sh and the runbook:
  lab.py fetch DATASET            downloads the files of data.etags, each checked against its size and ETag
  lab.py prep DATASET             rows as 16-bit floats, queries (a tuning half, a reporting half), exact truth
  lab.py copyfiles TABLE FIRST LAST [HOST PORT]   LAION files FIRST..LAST: fetch, load, delete, on the database's own machine (stage c)
"""
import concurrent.futures as cf, hashlib, json, os, shlex, shutil, subprocess, sys, threading, time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


def _config():
    """config.env as bash reads it; a variable already set in the environment wins where the file allows it (${X:-...})."""
    out = subprocess.run(["bash", "-c", f"set -a; . {shlex.quote(str(HERE / 'config.env'))}; env -0"], capture_output=True, check=True).stdout.decode()
    return dict(l.split("=", 1) for l in out.split("\0") if "=" in l)


CFG = _config()
LAB = Path(CFG["LAB"])
LOCAL = bool(os.environ.get("LAB_LOCAL"))
DATA, RESULTS = LAB / "data", LAB / "results"
NVME = Path(os.environ.get("LAB_NVME", LAB / "nvme"))  # the database's drive, on each machine
CRITERIA = json.loads((HERE / "criteria.json").read_text())
CRITERIA_SHA = hashlib.sha256((HERE / "criteria.json").read_bytes()).hexdigest()[:12]
RUN = (LAB / "run_id").read_text().strip() if (LAB / "run_id").exists() else os.environ.get("RUN_ID", "local")
PORT_MAIN, PORT_V1, GRPC = int(os.environ.get("PORT_MAIN", 5432)), int(os.environ.get("PORT_V1", 5433)), int(os.environ.get("QDRANT_GRPC", 6334))


def say(*a):
    print(time.strftime("%H:%M:%S", time.gmtime()), *a, flush=True)


# ---------------------------------------------------------------- result lines

class Results:
    """One JSON object a line in results/STAGE.jsonl. `done` finds a line by its key fields, so a stage run again skips what it has."""
    def __init__(self, stage):
        self.stage, self.path, self.mu = stage, RESULTS / f"{stage}.jsonl", threading.Lock()
        RESULTS.mkdir(parents=True, exist_ok=True)
        self.rows = [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()] if self.path.exists() else []

    def emit(self, kind, **f):
        row = {"run": RUN, "stage": self.stage, "kind": kind, "at": round(time.time(), 3), "criteria": CRITERIA_SHA, "size": CFG.get("LAB_SIZE") or "full", **f}
        with self.mu:
            self.rows.append(row)
            with open(self.path, "a") as o:
                o.write(json.dumps(row) + "\n")
        say(kind, " ".join(f"{k}={v}" for k, v in f.items() if not isinstance(v, (dict, list)))[:400])
        return row

    def done(self, kind, **key):
        return next((r for r in reversed(self.rows) if r["kind"] == kind and not r.get("error") and all(r.get(k) == v for k, v in key.items())), None)


# ---------------------------------------------------------------- machines

class Host:
    """A machine of the stage, by its name in /lab/hosts (lines: name, private address, type, zone); `local` is this one."""
    def __init__(self, name):
        self.name = name
        known = {l.split()[0]: l.split()[1:3] for l in (LAB / "hosts").read_text().splitlines()} if (LAB / "hosts").exists() else {}
        if name == "local" or LOCAL and name not in known:
            self.addr, self.type = "127.0.0.1", "local"
        else:
            self.addr, self.type = known[name]
        self.here = LOCAL or name == "local" or self.addr in subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()

    def sh(self, cmd, check=True, timeout=None):
        """A command as root on the machine. (One shared ssh connection a host: a call costs milliseconds.)"""
        if self.here:
            a = (["sudo"] if os.geteuid() else []) + ["bash", "-c", cmd]
        else:
            a = ["ssh", "-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/cm-%h", "-o", "ControlPersist=600", "-o", "StrictHostKeyChecking=accept-new",
                 "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3", f"ubuntu@{self.addr}", "sudo bash -c " + shlex.quote(cmd)]
        r = subprocess.run(a, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if check and r.returncode:
            raise RuntimeError(f"{self.name}: {cmd[:200]}: exit {r.returncode}: {(r.stderr or r.stdout)[-600:]}")
        return r.stdout

    def node(self, *args, **kw):
        return self.sh((f"LAB_NODE={self.name} " if LOCAL else "") + f"{HERE}/node.sh " + " ".join(shlex.quote(str(a)) for a in args), **kw)

    def stats(self, unit):
        return json.loads(self.node("stats", unit))

    def dsn(self, port=None, extra=""):
        return f"host={self.addr} port={port or PORT_MAIN} user=bench dbname=postgres connect_timeout=5 {extra}".strip()


class Peak:
    """The most memory a unit held (anonymous and shared: not the page cache) while a block ran, and what it wrote."""
    def __init__(self, host, unit, every=2.0):
        self.host, self.unit, self.every, self.stop, self.mb = host, unit, every, threading.Event(), 0.0

    def __enter__(self):
        self.a = self.host.stats(self.unit)
        self.base = self.a["anon_mb"] + self.a["shmem_mb"]
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
        return self

    def _run(self):
        while not self.stop.wait(self.every):
            try:
                s = self.host.stats(self.unit)
                self.mb = max(self.mb, s["anon_mb"] + s["shmem_mb"] - self.base)
            except Exception:
                pass

    def __exit__(self, *a):
        self.stop.set()
        self.t.join()
        self.b = self.host.stats(self.unit)
        self.cpu_s, self.written = self.b["cpu_s"] - self.a["cpu_s"], self.b["disk_written"] - self.a["disk_written"]


def connect(dsn, **kw):
    import psycopg
    return psycopg.connect(dsn, autocommit=True, prepare_threshold=None, **kw)


# ---------------------------------------------------------------- data sets

DATASETS = {  # files of assets.zilliz.com/benchmark/; `rows`: the rows used; `hold`: how many of them become queries and leave the table
    "cohere10m": dict(files=[f"cohere_large_10m/shuffle_train-{i:02d}-of-10.parquet" for i in range(10)], test="cohere_large_10m/test.parquet",
                      dim=768, metric="cosine", rows=10_000_000, hold=10_000),
    "cohere1m": dict(files=["cohere_large_10m/shuffle_train-00-of-10.parquet"], test="cohere_large_10m/test.parquet", dim=768, metric="cosine", rows=1_000_000, hold=10_000),
    "cohere2m": dict(files=[f"cohere_large_10m/shuffle_train-{i:02d}-of-10.parquet" for i in range(2)], test="cohere_large_10m/test.parquet", dim=768, metric="cosine", rows=2_000_000, hold=10_000),
    "cohere5m": dict(files=[f"cohere_large_10m/shuffle_train-{i:02d}-of-10.parquet" for i in range(5)], test="cohere_large_10m/test.parquet", dim=768, metric="cosine", rows=5_000_000, hold=10_000),
    "openai1m": dict(files=[f"openai_large_5m/shuffle_train-{i:02d}-of-10.parquet" for i in range(2)], test="openai_large_5m/test.parquet",
                     dim=1536, metric="cosine", rows=1_000_000, hold=10_000),
    "cohere100k": dict(files=["cohere_small_100k/shuffle_train.parquet"], test="cohere_small_100k/test.parquet", dim=768, metric="cosine", rows=100_000, hold=2_000),
    "laion100m": dict(files=[f"laion_large_100m/train-{i:02d}-of-100.parquet" for i in range(100)], test="laion_large_100m/test.parquet",
                      neighbors="laion_large_100m/neighbors.parquet", dim=768, metric="l2", rows=100_000_000, hold=0),
}
if os.environ.get("LOCAL_F32"):  # the dry run: PATH:DIM:ROWS:HOLD of a float32 file, and queries.f32 beside it
    _p, _d, _n, _h = os.environ["LOCAL_F32"].rsplit(":", 3)
    DATASETS["local"] = dict(files=[], f32=_p, dim=int(_d), metric="cosine", rows=int(_n), hold=int(_h))
OPS = {"cosine": ("cosine", "<=>"), "l2": ("l2", "<->")}
K = 100  # neighbours kept in a truth file


def fetch_one(name, dest):
    size, etag = next((int(l.split()[1]), l.split()[2]) for l in (HERE / "data.etags").read_text().splitlines() if l.startswith(name + " "))
    out = dest / name
    if out.exists() and out.with_suffix(".ok").exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(6):
        subprocess.run(["curl", "-fsS", "--retry", "8", "--retry-delay", "3", "--speed-limit", "200000", "--speed-time", "30", "-C", "-", "-o", str(out),
                        "https://assets.zilliz.com/benchmark/" + name])
        if out.exists() and out.stat().st_size == size:
            break
        time.sleep(3 * attempt)
    parts = []  # S3's ETag of a file sent in parts: the MD5 of the parts' MD5s, and how many there are
    with open(out, "rb") as f:
        while b := f.read(8 << 20):
            parts.append(hashlib.md5(b))
    got = parts[0].hexdigest() if "-" not in etag else hashlib.md5(b"".join(p.digest() for p in parts)).hexdigest() + f"-{len(parts)}"
    if got != etag or out.stat().st_size != size:
        out.unlink()
        raise SystemExit(f"{name}: wrong checksum ({got}, want {etag})")
    out.with_suffix(".ok").write_text(got)
    return out


def fetch(ds, dest=None):
    d, dest = DATASETS[ds], dest or DATA / "raw"
    names = d["files"] + [d[k] for k in ("test", "neighbors") if k in d]
    sizes = {l.split()[0]: int(l.split()[1]) for l in (HERE / "data.etags").read_text().splitlines() if not l.startswith("#")}
    need = sum(sizes[n] - ((dest / n).stat().st_size if (dest / n).exists() else 0) for n in names) + 2 * d["rows"] * d["dim"]
    dest.mkdir(parents=True, exist_ok=True)
    if need > (free := shutil.disk_usage(dest).free) * 0.95:  # (a full drive would break more than this)
        raise SystemExit(f"{ds} needs {need / 1e9:.1f} GB under {dest}; {free / 1e9:.1f} GB are free")
    with cf.ThreadPoolExecutor(5) as ex:
        list(ex.map(lambda n: fetch_one(n, dest), names))


def parquet_rows(path, dim):
    """Batches (ids, float32 matrix) of a parquet file with the columns id and emb."""
    import pyarrow.parquet as pq
    for b in pq.ParquetFile(path).iter_batches(batch_size=50_000, columns=["id", "emb"]):
        v = b.column(1).flatten().to_numpy(zero_copy_only=False).astype(np.float32)
        assert len(v) == len(b) * dim, f"{path}: rows of other than {dim} dimensions"
        yield b.column(0).to_numpy().astype(np.int64), v.reshape(-1, dim)


def f16(x):
    return x.astype(np.float16).astype(np.float32)


def unit(x):
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def exact_truth(base, ids, Q, metric, k=K):
    """The k nearest rows of each query, exactly: a float32 pass keeps k + 28 candidates, whose distances are then computed in
    float64 from the values stored (ties to the lower id). 1,000 queries against 50,000 rows at a time: under 1 GB of memory."""
    n, nq, keep = len(base), len(Q), k + 28
    q32 = unit(Q) if metric == "cosine" else Q
    parts, step = [q32[a:a + 1000] for a in range(0, nq, 1000)], 50_000
    D, I = [np.full((len(p), 0), np.inf, np.float32) for p in parts], [np.zeros((len(p), 0), np.int64) for p in parts]
    for s in range(0, n, step):
        x = np.asarray(base[s:s + step]).astype(np.float32)
        x, xx = (unit(x), None) if metric == "cosine" else (x, (x * x).sum(1))
        for j, p in enumerate(parts):
            d = -(p @ x.T) if metric == "cosine" else xx - 2 * (p @ x.T)
            # (after the first block few rows of a block beat a query's worst candidate: pad each query's with infinity and merge)
            if D[j].shape[1] < keep:
                m = min(keep, d.shape[1])
                i = np.argpartition(d, m - 1, axis=1)[:, :m]
                cd, ci = np.take_along_axis(d, i, 1), i + s
            else:
                r, c = np.nonzero(d < D[j].max(1)[:, None])
                cnt = np.bincount(r, minlength=len(p))
                w = max(1, int(cnt.max()))
                cd, ci = np.full((len(p), w), np.inf, np.float32), np.zeros((len(p), w), np.int64)
                pos = np.arange(len(r)) - np.repeat(np.cumsum(cnt) - cnt, cnt)
                cd[r, pos], ci[r, pos] = d[r, c], c + s
            D[j], I[j] = np.concatenate([D[j], cd], 1), np.concatenate([I[j], ci], 1)
            if D[j].shape[1] > keep:
                i = np.argpartition(D[j], keep - 1, axis=1)[:, :keep]
                D[j], I[j] = np.take_along_axis(D[j], i, 1), np.take_along_axis(I[j], i, 1)
    best_i = np.concatenate(I)
    out = np.empty((nq, k), np.int32)
    for j in range(nq):
        o = np.sort(best_i[j])
        x, q = np.asarray(base[o]).astype(np.float64), Q[j].astype(np.float64)
        d = 1 - (x @ q) / (np.linalg.norm(x, axis=1) * np.linalg.norm(q)) if metric == "cosine" else ((x - q) ** 2).sum(1)
        out[j] = ids[o][np.lexsort((ids[o], d))[:k]]
    return out


def prep(ds):
    """data/DS: base.f16 (the table's rows), ids.i32, tune.f32 and report.f32 (queries, already rounded to 16 bits), their truth,
    official.f32 (the data set's own queries of the reporting half) and meta.json, written last."""
    d, out = DATASETS[ds], DATA / ds
    if (out / "meta.json").exists():
        return json.loads((out / "meta.json").read_text())
    if "f32" not in d:
        fetch(ds)
    out.mkdir(parents=True, exist_ok=True)
    dim, rows, n = d["dim"], d["rows"], d["rows"] - d["hold"]
    say(f"prep {ds}: {n} rows, {d['hold']} held out")
    base = np.memmap(out / "base.f16", np.float16, "w+", shape=(n, dim))
    ids, held, at, sha = np.empty(n, np.int32), [], 0, hashlib.sha256()
    if "f32" in d:
        src = np.memmap(d["f32"], np.float32, "r").reshape(-1, dim)
        batches = ((np.arange(s, min(s + 50_000, rows)), np.array(src[s:min(s + 50_000, rows)])) for s in range(0, rows, 50_000))
        test = np.fromfile(Path(d["f32"]).with_name("queries.f32"), np.float32).reshape(-1, dim)
    else:
        batches = (b for f in d["files"] for b in parquet_rows(DATA / "raw" / f, dim))
        test = np.concatenate([v for _, v in parquet_rows(DATA / "raw" / d["test"], dim)])
    for i, v in batches:  # the files are shuffled: the last `hold` rows are a random sample
        i, v = i[:rows - at], v[:rows - at].astype(np.float16)
        sha.update(v.tobytes())
        a = max(0, min(len(v), n - at))
        base[at:at + a], ids[at:at + a] = v[:a], i[:a]
        held.append(v[a:])
        at += len(v)
        if at >= rows:
            break
    assert at == rows, f"{ds}: {at} rows, want {rows}"
    assert len(np.unique(ids)) == n, f"{ds}: ids repeat"
    base.flush()
    ids.tofile(out / "ids.i32")
    Q = np.concatenate([f16(test), np.concatenate(held).astype(np.float32)])
    official = np.arange(len(Q)) < len(test)
    say(f"prep {ds}: truth of {len(Q)} queries")
    t = time.time()
    T = exact_truth(base, ids, Q, d["metric"])
    p = np.random.default_rng(20261224).permutation(len(Q))
    for name, idx in (("tune", p[:len(Q) // 2]), ("report", p[len(Q) // 2:])):
        Q[idx].tofile(out / f"{name}.f32"), T[idx].tofile(out / f"{name}.truth")
        if name == "report":
            Q[idx[official[idx]]].tofile(out / "official.f32"), T[idx[official[idx]]].tofile(out / "official.truth")
    meta = dict(dataset=ds, rows=n, dim=dim, metric=d["metric"], held_out=d["hold"], own_queries=len(test), tune=len(Q) // 2, report=len(Q) - len(Q) // 2,
                rows_sha256=sha.hexdigest(), truth_s=round(time.time() - t, 1))
    (out / "meta.json").write_text(json.dumps(meta))
    return meta


# ---------------------------------------------------------------- loading

def copy_rows(c, table, columns, blocks):
    """Binary COPY of blocks (dict column -> array). A column is int32, int64, int16 or a float16 matrix (halfvec)."""
    with c.cursor().copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN WITH (FORMAT BINARY)") as cp:
        cp.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        for b in blocks:
            f, first = [("nf", ">i2")], b[columns[0]]
            for k in columns:
                a = b[k]
                f += [(k + "_l", ">i4")] + ([(k + "_d", ">i2"), (k + "_z", ">i2"), (k, ">f2", a.shape[1])] if a.ndim == 2 else [(k, f">i{a.dtype.itemsize}")])
            r = np.zeros(len(first), np.dtype(f))
            r["nf"] = len(columns)
            for k in columns:
                a = b[k]
                r[k] = a
                r[k + "_l"] = 4 + 2 * a.shape[1] if a.ndim == 2 else a.dtype.itemsize
                if a.ndim == 2:
                    r[k + "_d"] = a.shape[1]
            cp.write(r.tobytes())
        cp.write(b"\xff\xff")


def _load_part(a):
    dsn, table, ds, n, dim, lo, hi = a
    base = np.memmap(DATA / ds / "base.f16", np.float16, "r", shape=(n, dim))
    ids = np.memmap(DATA / ds / "ids.i32", np.int32, "r")
    with connect(dsn) as c:
        copy_rows(c, table, ["id", "embedding"], ({"id": np.array(ids[s:min(s + 20_000, hi)]), "embedding": np.array(base[s:min(s + 20_000, hi)])} for s in range(lo, hi, 20_000)))


def pool(n):
    import multiprocessing
    return cf.ProcessPoolExecutor(n, mp_context=multiprocessing.get_context("spawn"))


def load_table(dsn, table, ds, procs=8, workers=15):
    """TABLE (id int, embedding halfvec), all the data set's rows; checks the count."""
    m = json.loads((DATA / ds / "meta.json").read_text())
    n, dim = m["rows"], m["dim"]
    with connect(dsn) as c:
        if c.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] and c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == n:
            return None
        c.execute(f"DROP TABLE IF EXISTS {table}")
        c.execute(f"CREATE TABLE {table} (id int NOT NULL, embedding halfvec({dim}) NOT NULL) WITH (parallel_workers = {workers})")
        # (kept in the row when it fits a page: the default for a 1,536-dimension halfvec would move it out of line)
        c.execute(f"ALTER TABLE {table} ALTER COLUMN embedding SET STORAGE PLAIN")
    t = time.time()
    cut = [n * i // procs for i in range(procs + 1)]
    with pool(procs) as ex:
        list(ex.map(_load_part, [(dsn, table, ds, n, dim, cut[i], cut[i + 1]) for i in range(procs)]))
    with connect(dsn) as c:
        c.execute(f"VACUUM (ANALYZE, FREEZE) {table}")
        got = c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        assert got == n, f"{table}: {got} rows, want {n}"
        size = c.execute("SELECT pg_table_size(%s)", (table,)).fetchone()[0]
    return dict(rows=n, seconds=round(time.time() - t, 1), table_mb=size >> 20)


def halfvec(v):
    return "[" + ",".join(repr(float(x)) for x in v) + "]"


def check_truth(dsn, table, ds, n=20, workers=8):
    """The truth file against sequential scans in Postgres: queries whose 10 distances differ by more than 1e-5."""
    m = json.loads((DATA / ds / "meta.json").read_text())
    Q, T = np.fromfile(DATA / ds / "report.f32", np.float32).reshape(-1, m["dim"]), np.fromfile(DATA / ds / "report.truth", np.int32).reshape(-1, K)
    op, bad, same = OPS[m["metric"]][1], 0, 0
    with connect(dsn) as c:
        for s in ("enable_indexscan = off", "enable_bitmapscan = off", f"max_parallel_workers_per_gather = {workers}"):
            c.execute("SET " + s)
        for i in range(n):
            q = f"'{halfvec(Q[i])}'::halfvec({m['dim']})"
            want = c.execute(f"SELECT id, embedding {op} {q} FROM {table} ORDER BY embedding {op} {q}, id LIMIT 10").fetchall()
            mine = sorted(r[0] for r in c.execute(f"SELECT embedding {op} {q} FROM {table} WHERE id = ANY(%s)", (T[i, :10].tolist(),)).fetchall())
            bad += len(mine) != 10 or any(abs(a - b[1]) > 1e-5 for a, b in zip(mine, want))
            same += len({r[0] for r in want} & set(T[i, :10].tolist()))
    return dict(queries=n, mismatched=bad, same_ids=round(same / (10 * n), 4))


# ---------------------------------------------------------------- the load generator

def loadgen(args, host=None, unit=None, timeout=None):
    """Runs loadgen; with a host, reads the server's counters at the ends of its timed part. Returns its last line as a dict."""
    p = subprocess.Popen([str(HERE / "loadgen"), *map(str, args)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    a = b = None
    last = ""
    for line in p.stdout:
        if line.startswith("#begin") and host:
            a = host.stats(unit)
        elif line.startswith("#end") and host:
            b = host.stats(unit)
        else:
            last = line
    err = p.stderr.read()
    if p.wait() or not last.startswith("{"):
        raise RuntimeError(f"loadgen: exit {p.returncode}: {err[-600:]}")
    r = json.loads(last)
    r["cli_share"] = round(r["cli_cores"] / os.cpu_count(), 4)
    if a and b:
        r["srv_cores"] = round((b["cpu_s"] - a["cpu_s"]) / (b["t"] - a["t"]), 3)
        r["srv_cpu_ms"] = round(r["srv_cores"] * 1000 / r["qps"], 4) if r["qps"] else None
        r["disk_read_mb_s"], r["oom_kills"] = round((b["disk_read"] - a["disk_read"]) / 1e6 / (b["t"] - a["t"]), 1), b["oom_kills"]
    return r


def tune(measure, lo, hi, target, margin):
    """The least integer setting in lo..hi whose recall less `margin` standard errors reaches the target: doubling, then halving.
    measure(x) gives loadgen's line. Returns (setting, line), or (None, the last line) where no setting reaches it."""
    seen = {}

    def ok(x):
        if x not in seen:
            seen[x] = measure(x)
        r = seen[x]
        return r["recall"] - margin * r["recall_se"] >= target
    bad, x, tried = lo - 1, lo, []
    while not ok(x):
        tried.append(seen[x]["recall"])
        if x == hi or (len(tried) > 4 and max(tried[-3:]) - tried[-4] < 0.0005):  # (three doublings gained nothing: it has levelled off)
            return None, seen[x]
        bad, x = x, min(hi, max(x + 1, x * 2))
    while x - bad > max(1, x // 50):  # (to 2%)
        m = (x + bad) // 2
        if ok(m):
            x = m
        else:
            bad = m
    return x, seen[x]


def copyfiles(table, first, last, addr="127.0.0.1", port=None):
    """LAION files first..last into `table`, eight at a time: fetch, check, load, delete."""
    d = DATASETS["laion100m"]
    dsn, raw = f"host={addr} port={port or PORT_MAIN} user=bench dbname=postgres", NVME / "raw"

    def one(i):
        with connect(dsn) as c:  # (a file is loaded whole or not at all)
            if c.execute("SELECT 1 FROM loaded WHERE file = %s", (i,)).fetchone():
                return
        f = fetch_one(d["files"][i], raw)
        subprocess.run([sys.executable, __file__, "copyfile", table, str(i), str(f), dsn], check=True)
        f.unlink(), f.with_suffix(".ok").unlink()
    with connect(dsn) as c:
        c.execute("CREATE TABLE IF NOT EXISTS loaded (file int PRIMARY KEY, rows bigint)")
        c.execute(f"CREATE TABLE IF NOT EXISTS {table} (id int NOT NULL, embedding halfvec({d['dim']}) NOT NULL) WITH (parallel_workers = 30)")
        c.execute(f"ALTER TABLE {table} ALTER COLUMN embedding SET STORAGE PLAIN")
    with cf.ThreadPoolExecutor(8) as ex:
        list(ex.map(one, range(first, last + 1)))


def copyfile(table, i, path, dsn):
    n = 0

    def blocks():
        nonlocal n
        for ids, v in parquet_rows(path, DATASETS["laion100m"]["dim"]):
            n += len(ids)
            yield {"id": ids.astype(np.int32), "embedding": v.astype(np.float16)}
    with connect(dsn) as c, c.transaction():  # (the rows and the note that they are there, or neither)
        copy_rows(c, table, ["id", "embedding"], blocks())
        assert n == 1_000_000, f"{path}: {n} rows, want 1,000,000"
        c.execute("INSERT INTO loaded VALUES (%s, %s)", (int(i), n))


if __name__ == "__main__":
    what, a = sys.argv[1], sys.argv[2:]
    if what == "fetch":
        fetch(a[0])
    elif what == "prep":
        print(json.dumps(prep(a[0])))
    elif what == "copyfiles":
        copyfiles(a[0], int(a[1]), int(a[2]), *a[3:])
    elif what == "copyfile":
        copyfile(*a)
    else:
        sys.exit(__doc__)
