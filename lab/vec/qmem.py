"""Memory per vector: calipers against Qdrant with its vectors on disk and binary quantization, each server in a
memory cgroup of the same size (round 16, objection 2: "your index wants about 0.9 GB of RAM per million vectors;
Qdrant with binary quantization keeps a tenth").

Rows and queries: Cohere 1M (768 d), LIMIT 10, recall against the data set's true 10 (float32 truth for both).

Postgres: pg-fold, table cohere_1m_s (Cohere 1M as halfvec(768) in the row; skewfilters.py made it) and its calipers
index. The table's other indexes are marked invalid for the run, and the plan is checked. shared_buffers is 128 MB
for the run (QMEM_SB; huge_pages off, so the cgroup counts it), so most of what Postgres reads sits in the page
cache, which the cgroup also counts.

Qdrant (the release binary; lab/vec/qdrant.sh, loopback only, telemetry off): collections with Qdrant's settings
for low memory: the vectors on disk (on_disk) as float16 (2 bytes a coordinate, as halfvec stores), the graph on
disk (hnsw on_disk; m 16 and ef_construct 100, Qdrant's defaults), binary quantization kept in memory
(always_ram), no payload, two segments (default_segment_number 2, max_segment_size 5,000,000 KB: Qdrant's
setting for throughput, as qdrantbench.py --segments 2). Collections (KIND):
  one_bit_s8          1-bit codes (96 bytes a vector here), the query as 8-bit scalars (query_encoding scalar8bits)
  two_bits_s8         2-bit codes (192 bytes a vector), the query as 8-bit scalars
  two_bits_s8_inline  two_bits_s8 with hnsw inline_storage: copies of the vectors and codes in the graph file,
                      which Qdrant describes as "reducing amount of random seeks during the search" (types.rs)
  one_bit             1-bit codes, binary query (Qdrant's plain binary quantization)
  int8                scalar quantization, 8-bit codes (768 bytes a vector; quantile 0.99) kept in memory, the
                      vectors and the graph on disk as above (round 18, objection 4: "Qdrant with int8 codes in RAM
                      and the originals on disk was not run"); searched at oversampling 1 to 4, hnsw_ef 64 to 512
  int8_disk           int8 with the codes on disk too (always_ram false), read through the page cache: int8's codes
                      (732 MiB) did not fit at 512 MiB and below, and Qdrant did not start there (P131)
Searches rescore from the vectors on disk (rescore true) at oversampling 2 to 16, hnsw_ef 64 to 512. The server
runs with its default reads (memory maps), or with KIND:uring, with io_uring for reads from disk
(storage.performance async_scorer true and io_uring auto: config.yaml, "use io_uring for components with a cold
memory placement, where reads hit the disk"). Storage is on the real disk (QDRANT_STORAGE), not /dev/shm. Before
the budgets, the collection must be green with every vector indexed once, no optimization running, and as many
segment directories on disk as the server counts, and its configuration as the server reports it is logged. (A
load that stopped the server just after its optimizer finished left the source segment on disk; at the next start
Qdrant found its 1M points superseded, reported the collection grey with 5 segments and 2M indexed vectors, and
would have searched the extra segment. So a load waits for the disk to match, and a grey collection gets its
optimizers started, outside the cgroup, before any timed run.)

Memory: each server runs in the cgroup v1 memory controller CG, whose limit is the budget. The cgroup charges its
processes' anonymous memory, their shared memory (Postgres's buffers) and the page cache they read in. The machine
has no swap: anonymous memory cannot leave, page cache can. Before each start the cgroup is emptied and the page
cache is dropped, so no page that another cgroup read serves the server. A start is refused if a Qdrant already
answers on its port, and after a start the server's process must be in the cgroup.

For each budget and setting: drop the page cache; start the server in the cgroup; run queries 0 to NQ-1 untimed
(they warm the cache; at most CAP_S / 2 seconds); time queries NQ to 2NQ-1 once, from one client outside the
cgroup (a setting that reads most of its index from disk each query stops after CAP_S seconds and at least
MIN_NQ queries, and its row says capped=1 with the queries timed in nq); stop the server. Logged:
recall, median, p95 and mean ms; over the timed queries, the bytes the server's processes read from storage a query
(/proc/<pid>/io read_bytes: page faults, readahead, pread and io_uring alike), the sectors the disk read a query
(/sys/block/DEV/stat, all processes), and the cgroup's major faults a query; the cgroup's peak use, its anonymous
(rss) and page-cache use at the end (Postgres's shared buffers are in the cache figure, and also shown as shmem);
failcnt (times it reached the limit); OOM kills. A server that does not start, or that the OOM killer stops, is
logged as failed.

    python -I lab/vec/qmem.py load KIND                  (Qdrant, no limit: create and load the collection)
    python -I lab/vec/qmem.py run qdrant KIND[:uring] 2048 1024 512 256
    python -I lab/vec/qmem.py run calipers - 2048 1024 512 256
    python -I lab/vec/qmem.py drop KIND

QMEM_SMOKE=1 prints the rows and logs nothing (with a small NQ, a check of the harness).
"""
import os, socket, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qdrantbench as qb
from common import Dataset, log, recall

HERE = Path(__file__).resolve().parent
CG = Path(os.environ.get("QMEM_CG", "/sys/fs/cgroup/memory/vecbench_qmem"))
NQ = int(os.environ.get("NQ", "300"))
CAP_S = float(os.environ.get("QMEM_CAP_S", "240"))  # a setting's timed queries stop after this many seconds,
MIN_NQ = 20  # once at least this many ran (the row says capped=1 and gives nq); the warm queries stop at CAP_S / 2
# CLIENTS=N (round 21, objection 3: "your memory-budget wins are single-client"): after the warm queries, N client
# processes, each with its own connection, ask the timed queries (each from its own offset, round and round) for
# QMEM_DUR_S seconds at once; the row gives clients, qps, and the latency's median, p95 and p99 over all of them.
CLIENTS = int(os.environ.get("CLIENTS", "1"))
DUR_S = float(os.environ.get("QMEM_DUR_S", "30"))
# QMEM_ONLY="recall=0.95;exact": run only the settings with these labels (separated by ;)
ONLY = [x for x in os.environ.get("QMEM_ONLY", "").split(";") if x]
DEV = os.environ.get("QMEM_DEV", "vda")
PG = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold"))
SB = os.environ.get("QMEM_SB", "128MB")
T, IX = os.environ.get("TABLE", "cohere_1m_s"), os.environ.get("INDEX", "cohere_1m_s_calipers")
DSN = "host=localhost port=28900 user=bench dbname=postgres"
QENV = {"QDRANT_BIN": os.environ.get("QDRANT_BIN", "/root/vecbench/qdrant-v1.20.3/qdrant"),
        "QDRANT_CONF": os.environ.get("QDRANT_CONF", "/home/user/qdrant/qdrant"),
        "QDRANT_STORAGE": os.environ.get("QDRANT_STORAGE", "/root/vecbench/qdrant-qmem")}
URING = {"QDRANT__STORAGE__PERFORMANCE__ASYNC_SCORER": "true", "QDRANT__STORAGE__PERFORMANCE__IO_URING": "auto"}
KINDS = ("one_bit", "one_bit_s8", "two_bits_s8", "two_bits_s8_inline", "int8", "int8_disk")
CALIPERS = [("recall=0.9", "SET calipers.recall = 0.9"), ("recall=0.95", "SET calipers.recall = 0.95"),
          ("recall=0.99", "SET calipers.recall = 0.99"), ("probes=2048", "SET calipers.probes = 2048"),
          ("exact", "SET calipers.probes = 0")]
QDRANT = [(f"hnsw_ef={ef},oversampling={o:g}", dict(ef=ef, oversampling=o))
          for ef, o in ((64, 2.0), (128, 4.0), (128, 8.0), (256, 8.0), (256, 16.0), (512, 16.0))]
QDRANT_INT8 = [(f"hnsw_ef={ef},oversampling={o:g}", dict(ef=ef, oversampling=o))
               for ef, o in ((64, 1.0), (128, 1.0), (128, 2.0), (256, 2.0), (512, 2.0), (512, 4.0))]
SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
SMOKE = os.environ.get("QMEM_SMOKE") == "1"  # print only, log nothing (a check of the harness)
FLIP = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII: some text comes back as bytes)


def collection(kind):
    return f"cohere_1m_bq_{kind}"


# --- the cgroup and the counters ------------------------------------------------------------------------------------

def cg(name, value=None):
    p = CG / name
    if value is not None:
        p.write_text(str(value))
        return None
    return p.read_text()


def cg_stat():
    return dict(line.split() for line in cg("memory.stat").splitlines())


def ooms():
    return next((int(l.split()[1]) for l in cg("memory.oom_control").splitlines() if l.startswith("oom_kill ")), -1)


def procs():
    return [int(p) for p in cg("cgroup.procs").split()]


def read_bytes():
    """Bytes the cgroup's processes have read from storage (/proc/<pid>/io; a process that ended is not counted)."""
    total = 0
    for pid in procs():
        try:
            total += int(next(l.split()[1] for l in Path(f"/proc/{pid}/io").read_text().splitlines() if l.startswith("read_bytes:")))
        except (OSError, StopIteration):
            pass
    return total


def sectors():
    """Sectors (512 bytes) the disk has read, all processes (/sys/block/DEV/stat, field 3)."""
    return int(Path(f"/sys/block/{DEV}/stat").read_text().split()[2])


def counters():
    return read_bytes(), sectors(), int(cg_stat().get("total_pgmajfault", 0))


def drop_page_cache():
    subprocess.run(["sync"], check=True)
    Path("/proc/sys/vm/drop_caches").write_text("3\n")


def prepare(limit_mib):
    """Empties the cgroup (no process may be left in it) and sets its limit and counters."""
    CG.mkdir(exist_ok=True)
    if procs():
        sys.exit(f"processes still in {CG}: {procs()}")
    cg("memory.force_empty", 0)
    cg("memory.limit_in_bytes", f"{limit_mib}M" if limit_mib else -1)
    cg("memory.max_usage_in_bytes", 0)
    cg("memory.failcnt", 0)


def in_cgroup(cmd, env=None, timeout=600):
    """Runs cmd with its process (and so every process it starts) in the cgroup."""
    return subprocess.run(["sh", "-c", f'echo $$ > {CG}/cgroup.procs && exec "$@"', "sh", *cmd],
                          env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=timeout)


def wait_empty(seconds=120):
    """Waits for every process of the cgroup to end (a stopped server's children)."""
    end = time.time() + seconds
    while procs() and time.time() < end:
        time.sleep(0.5)
    return not procs()


# --- the servers --------------------------------------------------------------------------------------------------

def pg_ctl(*args):
    return ["runuser", "-u", "vecbench", "--", str(PG / "18.7" / "bin" / "pg_ctl"), "-D", str(PG / "data-18"), *args]


def pg_start():
    return in_cgroup(pg_ctl("-l", str(PG / "data-18" / "server.log"), "-w", "-t", "300", "-o", f"-c shared_buffers={SB} -c huge_pages=off", "start"))


def pg_stop():
    subprocess.run(pg_ctl("-m", "fast", "-w", "-t", "300", "stop"), capture_output=True)


def pg_connect():
    c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None)
    c.execute("SET client_encoding = 'UTF8'")  # (pg-fold's database is SQL_ASCII)
    return c


def q_answers():
    try:
        with socket.create_connection((qb.HOST, 6333), timeout=1):
            return True
    except OSError:
        return False


class Failed(Exception):
    pass


def q_start(uring=False, limited=True):
    """Starts Qdrant (in the cgroup when limited). Refuses if a Qdrant already answers; checks the new process is the
    one in the pid file, alive, and (limited) in the cgroup."""
    if q_answers():
        raise Failed("a Qdrant already answers on port 6333")
    env = {**QENV, **(URING if uring else {})}
    cmd = ["sh", str(HERE / "qdrant.sh"), "start"]
    r = in_cgroup(cmd, env=env) if limited else subprocess.run(cmd, env={**os.environ, **env}, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise Failed((r.stdout + r.stderr).strip().replace("\n", " ")[-200:])
    pid = int(Path(QENV["QDRANT_STORAGE"] + ".pid").read_text().split()[0])
    if not Path(f"/proc/{pid}").exists() or (limited and pid not in procs()):
        raise Failed(f"qdrant pid {pid} not running in the cgroup")
    return pid


def q_stop():
    subprocess.run(["sh", str(HERE / "qdrant.sh"), "stop"], env={**os.environ, **QENV}, capture_output=True)


def disk_segments(name):
    """The segment directories of the collection on disk."""
    return len(list(Path(QENV["QDRANT_STORAGE"], "collections", name).glob("*/segments/*/")))


def clean(info, name, n):
    """Green, every point indexed once (no segment holding points the optimizer already moved: P111), no
    optimization running, and as many segment directories on disk as Qdrant counts."""
    from qdrant_client import models as m
    return info.status == m.CollectionStatus.GREEN and info.points_count == n and n <= (info.indexed_vectors_count or 0) <= n * 1.01 \
        and not qb.optimizing(name) and disk_segments(name) == info.segments_count


def q_ready(name, n, seconds=600):
    """Waits for the collection to be clean (above); its info. A grey collection (optimizations pending, as after a
    restart that found a segment the optimizer had replaced) fails at once: the timed runs do not optimize."""
    from qdrant_client import models as m
    q, end, last = qb.connect(), time.time() + seconds, None
    while time.time() < end:
        try:
            info = q.get_collection(name)
            last = (info.status, info.points_count, info.indexed_vectors_count, info.segments_count, disk_segments(name))
            if info.status == m.CollectionStatus.GREY:
                raise Failed(f"collection {name} is grey (optimizations pending): {last}")
            if clean(info, name, n):
                return info
        except Failed:
            raise
        except Exception:
            pass
        time.sleep(0.5)
    raise Failed(f"collection {name} not ready in {seconds} s: {last}")


def q_settle(name, n, seconds=3600):
    """Outside the cgroup: starts the optimizers of a grey collection (an empty optimizer update, as Qdrant's
    documentation gives), then waits until the collection is clean and stays so for 30 s, so that a later
    restart finds the same segments. A red collection with no optimization running gets the same update at most
    once a minute: Qdrant 1.20.3 keeps an optimizer's error, and so the red status, after a later try of the same
    optimization succeeds (P131: its first merge failed the free-disk check, a try 5 s later passed and finished,
    and the collection stayed red for 105 minutes, until an empty optimizer update cleared the error)."""
    import json, urllib.request
    from qdrant_client import models as m
    q, end, last, kicked = qb.connect(), time.time() + seconds, None, 0.0

    def kick(why):
        req = urllib.request.Request(f"http://{qb.HOST}:6333/collections/{name}", method="PATCH",
                                     data=json.dumps({"optimizers_config": {}}).encode(), headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=60).read()
        print(f"{name}: {why} {last}; optimizers started", flush=True)

    while time.time() < end:
        info = q.get_collection(name)
        last = (info.status, info.points_count, info.indexed_vectors_count, info.segments_count, disk_segments(name))
        if info.status == m.CollectionStatus.GREY:
            kick("grey")
        elif info.status == m.CollectionStatus.RED and not qb.optimizing(name) and time.time() - kicked >= 60:
            kicked = time.time()
            kick(f"red ({info.optimizer_status})")
        elif clean(info, name, n):
            time.sleep(30)
            info = q.get_collection(name)
            if clean(info, name, n):
                return info
        time.sleep(2)
    raise Failed(f"collection {name} not clean in {seconds} s: {last}")


# --- Qdrant's collections -------------------------------------------------------------------------------------------

def load(kind):
    from qdrant_client import models as m
    if kind not in KINDS:
        sys.exit(f"KIND must be one of {KINDS}")
    ds = Dataset("cohere-1m")
    name = collection(kind)
    q_start(limited=False)
    try:
        q = qb.connect()
        if q.collection_exists(name):
            sys.exit(f"collection {name} exists; drop it first")
        BQ, QE = m.BinaryQuantizationEncoding, m.BinaryQuantizationQueryEncoding
        enc = {"one_bit": dict(encoding=BQ.ONE_BIT),
               "one_bit_s8": dict(encoding=BQ.ONE_BIT, query_encoding=QE.SCALAR8BITS),
               "two_bits_s8": dict(encoding=BQ.TWO_BITS, query_encoding=QE.SCALAR8BITS),
               "two_bits_s8_inline": dict(encoding=BQ.TWO_BITS, query_encoding=QE.SCALAR8BITS),
               "int8": None, "int8_disk": None}[kind]
        quant = (m.ScalarQuantization(scalar=m.ScalarQuantizationConfig(type=m.ScalarType.INT8, quantile=0.99, always_ram=kind == "int8"))
                 if enc is None else m.BinaryQuantization(binary=m.BinaryQuantizationConfig(always_ram=True, **enc)))
        q.create_collection(name, vectors_config=m.VectorParams(size=ds.d, distance=m.Distance.COSINE, on_disk=True, datatype=m.Datatype.FLOAT16),
                            hnsw_config=m.HnswConfigDiff(on_disk=True, **({"inline_storage": True} if kind.endswith("_inline") else {})),
                            optimizers_config=m.OptimizersConfigDiff(default_segment_number=2, max_segment_size=5_000_000),
                            quantization_config=quant)
        start = time.perf_counter()
        batch = 1000
        for lo in range(0, ds.n, batch):
            hi = min(lo + batch, ds.n)
            q.upload_collection(name, vectors=np.asarray(ds.base[lo:hi]), ids=list(range(lo, hi)), batch_size=batch, wait=False)
        loaded = time.perf_counter() - start
        info = q_settle(name, ds.n, seconds=7200)
        ready = time.perf_counter() - start
        du = subprocess.run(["du", "-sm", QENV["QDRANT_STORAGE"]], capture_output=True, text=True).stdout.split()[0]
        log("qmem_load", ds.name, collection=name, version=qb.version(), kind=kind, vectors="on_disk,float16",
            hnsw=f"on_disk,m={info.config.hnsw_config.m},ef_construct={info.config.hnsw_config.ef_construct},inline={info.config.hnsw_config.inline_storage}",
            points=info.points_count, indexed_vectors=info.indexed_vectors_count, segments=info.segments_count,
            load_s=f"{loaded:.1f}", ready_s=f"{ready:.1f}", storage_mb=du, status=str(info.status.value))
    finally:
        q_stop()


def drop(kind):
    q_start(limited=False)
    try:
        qb.connect().delete_collection(collection(kind))
    finally:
        q_stop()


# --- the runs -------------------------------------------------------------------------------------------------------

def pg_flip(valid_others):
    """Marks the table's other indexes valid or invalid (the server must be running)."""
    with pg_connect() as c:
        others = [text(r[0]) for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()]
        others = [o for o in others if o != IX]
        c.execute(FLIP, (valid_others, others))
        return others


_SHARED = {}  # what the client processes of a run with CLIENTS > 1 read (set before they fork)


def _client(k):
    """Client k of CLIENTS: its own connection; from the shared start time, the timed queries from its own offset,
    round and round, until the end time. Returns (query, ms, ids) for each."""
    s = _SHARED
    conn = None
    try:
        if s["engine"] == "calipers":
            conn = pg_connect()
            cur = conn.cursor(binary=True)
            conn.execute(s["setting"])

            def ask(i):
                return [r[0] for r in cur.execute(SQL, (s["texts"][i],), prepare=True).fetchall()]
        else:
            conn = qb.connect()
            stub = conn.grpc_points
            reqs = {}

            def ask(i):
                if i not in reqs:
                    reqs[i] = qb.request(s["name"], s["Q"][i], **s["setting"])
                return [p.id.num for p in stub.Query(reqs[i]).result]
        idx = list(range(s["n0"], 2 * s["n0"]))
        at = k * len(idx) // s["clients"]
        idx = idx[at:] + idx[:at]
        ask(idx[-1])  # (the connection's first query, before the start)
        while time.time() < s["start"]:
            time.sleep(0.001)
        out, j = [], 0
        while time.time() < s["end"]:
            i = idx[j % len(idx)]
            t = time.perf_counter()
            ids = ask(i)
            out.append((i, (time.perf_counter() - t) * 1e3, ids))
            j += 1
        return out
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def concurrent(engine, name, setting, Q, texts, n0):
    """CLIENTS processes asking at once for DUR_S seconds (`_client`): their (query, ms, ids), all together."""
    import multiprocessing
    _SHARED.update(engine=engine, name=name, setting=setting, Q=Q, texts=texts, n0=n0, clients=CLIENTS,
                   start=time.time() + 3.0, end=time.time() + 3.0 + DUR_S)
    with multiprocessing.get_context("fork").Pool(CLIENTS) as pool:
        return [r for part in pool.map(_client, range(CLIENTS)) for r in part]


def run_one(engine, kind, uring, budget, label, setting, Q, texts, gt, n):
    """One setting at one budget: a fresh start in the cgroup, NQ untimed, NQ timed. Returns the log fields."""
    drop_page_cache()
    prepare(budget)
    oom0 = ooms()
    c = qc = None
    try:
        n0 = NQ
        if engine == "calipers":
            started = pg_start()
            if started.returncode != 0:
                raise Failed((started.stdout + started.stderr).strip().replace("\n", " ")[-200:])
            c = pg_connect()
            cur = c.cursor(binary=True)
            c.execute(setting)
            plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + SQL, (texts[0],)).fetchall())
            if IX not in plan:
                return dict(status="wrong_plan", detail=plan[:200])

            def ask(i):
                return [r[0] for r in cur.execute(SQL, (texts[i],), prepare=True).fetchall()]
        else:
            q_start(uring=uring)
            name = collection(kind)
            q_ready(name, n)
            qc = qb.connect()  # (kept: a client that Python frees closes its channel, and the stub fails)
            stub = qc.grpc_points
            reqs = {i: qb.request(name, Q[i], **setting) for i in range(2 * n0)}

            def ask(i):
                return [p.id.num for p in stub.Query(reqs[i]).result]
        t0 = time.perf_counter()
        for i in range(n0):  # warm (untimed), at most CAP_S / 2
            ask(i)
            if time.perf_counter() - t0 > CAP_S / 2:
                break
        rb0, sec0, mf0 = counters()
        if CLIENTS > 1:
            for conn in (c, qc):  # (closed before the clients fork: a gRPC channel does not survive a fork)
                if conn is not None:
                    conn.close()
            c = qc = None
            got = concurrent(engine, None if engine == "calipers" else name, setting, Q, texts, n0)
            rb1, sec1, mf1 = counters()
            st = cg_stat()
            done = len(got)
            if done == 0:
                return dict(status="failed", detail="no query finished", clients=CLIENTS, oom_kills=ooms() - oom0)
            ms = np.array([g[1] for g in got])
            return dict(status="ok", clients=CLIENTS, seconds=f"{DUR_S:g}", qps=f"{done / DUR_S:.1f}",
                        recall=f"{recall([g[2] for g in got], gt[[g[0] for g in got]], 10):.4f}",
                        ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", ms_p99=f"{np.quantile(ms, .99):.3f}",
                        ms_mean=f"{ms.mean():.3f}", nq=done, timed_from=n0,
                        mib_read_per_query=f"{(rb1 - rb0) / done / 2**20:.3f}", disk_mib_per_query=f"{(sec1 - sec0) * 512 / done / 2**20:.3f}",
                        major_faults_per_query=f"{(mf1 - mf0) / done:.1f}",
                        peak_mib=int(cg("memory.max_usage_in_bytes")) >> 20, rss_mib=int(st["total_rss"]) >> 20,
                        shmem_mib=int(st.get("total_shmem", 0)) >> 20, cache_mib=int(st["total_cache"]) >> 20,
                        failcnt=int(cg("memory.failcnt")), oom_kills=ooms() - oom0)
        ids, ms = [], np.empty(n0)
        t0 = time.perf_counter()
        for j, i in enumerate(range(n0, 2 * n0)):
            t = time.perf_counter()
            ids.append(ask(i))
            ms[j] = (time.perf_counter() - t) * 1e3
            if t - t0 > CAP_S and j + 1 >= MIN_NQ:  # (a setting that reads the whole index from disk each query)
                break
        done = len(ids)
        ms = ms[:done]
        rb1, sec1, mf1 = counters()
        st = cg_stat()
        return dict(status="ok", recall=f"{recall(ids, gt[n0:n0 + done], 10):.4f}", ms_median=f"{np.median(ms):.3f}",
                    ms_p95=f"{np.quantile(ms, .95):.3f}", ms_mean=f"{ms.mean():.3f}", nq=done, timed_from=n0, capped=int(done < n0),
                    mib_read_per_query=f"{(rb1 - rb0) / done / 2**20:.3f}", disk_mib_per_query=f"{(sec1 - sec0) * 512 / done / 2**20:.3f}",
                    major_faults_per_query=f"{(mf1 - mf0) / done:.1f}",
                    peak_mib=int(cg("memory.max_usage_in_bytes")) >> 20, rss_mib=int(st["total_rss"]) >> 20,
                    shmem_mib=int(st.get("total_shmem", 0)) >> 20, cache_mib=int(st["total_cache"]) >> 20,
                    failcnt=int(cg("memory.failcnt")), oom_kills=ooms() - oom0)
    except Exception as e:  # (an OOM kill shows here as a lost connection)
        status = "failed_start" if isinstance(e, Failed) else "failed"
        return dict(status=status, detail=f"{type(e).__name__}: {e}".replace("\n", " ")[:200], oom_kills=ooms() - oom0,
                    peak_mib=int(cg("memory.max_usage_in_bytes")) >> 20, failcnt=int(cg("memory.failcnt")))
    finally:
        for conn in (c, qc):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        pg_stop() if engine == "calipers" else q_stop()
        if not wait_empty():
            for pid in procs():  # (only the processes this run started are in the cgroup)
                subprocess.run(["kill", "-9", str(pid)])
            wait_empty()


def run(engine, arm, budgets):
    ds = Dataset("cohere-1m")
    Q = np.asarray(ds.queries, dtype=np.float32)
    texts = ["[" + ",".join(f"{x:.6g}" for x in v) + "]" for v in Q]
    gt = np.asarray(ds.gt)[:, :10]
    kind, _, io = arm.partition(":")
    uring = io == "uring"
    settings = CALIPERS if engine == "calipers" else QDRANT_INT8 if kind.startswith("int8") else QDRANT
    settings = [(label, setting) for label, setting in settings if not ONLY or label in ONLY]
    flipped = False
    prepare(0)
    if engine == "calipers":
        if pg_start().returncode != 0:
            sys.exit("Postgres did not start")
        try:
            pg_flip(False)
            flipped = True
            with pg_connect() as c:
                db = c.execute("SELECT oid FROM pg_database WHERE datname = current_database()").fetchone()[0]
                info = c.execute(f"SELECT built_rows, cache_file FROM calipers_index_info('{IX}'::regclass)").fetchone()
                cache = PG / "data-18" / "pg_calipers" / str(db) / text(info[1])
                extra = dict(index=IX, cache_file_mib=f"{cache.stat().st_size / 2**20:.0f}",
                             index_pages_mib=c.execute("SELECT pg_relation_size(%s::regclass) >> 20", (IX,)).fetchone()[0],
                             table_mib=c.execute("SELECT pg_relation_size(%s::regclass) >> 20", (T,)).fetchone()[0],
                             shared_buffers=SB, build=os.environ.get("RUN_LABEL", ""))
        finally:
            pg_stop()
            wait_empty()
    else:
        if kind not in KINDS:
            sys.exit(f"KIND must be one of {KINDS}")
        name = collection(kind)
        q_start(uring=uring, limited=False)
        try:
            info = q_settle(name, ds.n)
            qc = info.config.quantization_config
            vp = info.config.params.vectors
            extra = dict(collection=name, kind=kind, io="io_uring" if uring else "mmap", version=Path(QENV["QDRANT_BIN"]).parent.name,
                         segments=info.segments_count, indexed_vectors=info.indexed_vectors_count,
                         quant=(f"int8,quantile={qc.scalar.quantile},always_ram={qc.scalar.always_ram}" if getattr(qc, "scalar", None) is not None else
                                f"{getattr(qc.binary.encoding, 'value', qc.binary.encoding)},{getattr(qc.binary.query_encoding, 'value', qc.binary.query_encoding)},always_ram={qc.binary.always_ram}"),
                         hnsw=f"on_disk={info.config.hnsw_config.on_disk},inline={info.config.hnsw_config.inline_storage}",
                         vectors=f"on_disk={vp.on_disk},{getattr(vp.datatype, 'value', vp.datatype)}",
                         storage_mb=subprocess.run(["du", "-sm", QENV["QDRANT_STORAGE"]], capture_output=True, text=True).stdout.split()[0])
        finally:
            q_stop()
            wait_empty()
    print(engine, arm, extra, flush=True)
    try:
        for budget in budgets:
            for label, setting in settings:
                r = run_one(engine, kind, uring, budget, label, setting, Q, texts, gt, ds.n)
                print(f"  {budget} MiB {label}: {r}", flush=True)
                if not SMOKE:
                    log("qmem_run", ds.name, engine=engine, budget_mib=budget or "none", setting=label, **extra, **r)
    finally:
        if flipped:
            prepare(0)
            if pg_start().returncode == 0:
                try:
                    pg_flip(True)
                finally:
                    pg_stop()
                    wait_empty()
            else:
                print("could not start Postgres to mark the other indexes valid again", flush=True)


def main():
    what = sys.argv[1]
    if what == "load":
        load(sys.argv[2])
    elif what == "drop":
        drop(sys.argv[2])
    elif what == "run":
        run(sys.argv[2], sys.argv[3], [int(b) for b in sys.argv[4:]])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
