"""Memory per vector: proven against Qdrant with its vectors on disk and binary quantization, each server in a
memory cgroup of the same size (round 16, objection 2: "your index wants about 0.9 GB of RAM per million vectors;
Qdrant with binary quantization keeps a tenth").

Rows and queries: Cohere 1M (768 d), LIMIT 10, recall against the data set's true 10 (float32 truth for both).

Postgres: pg-fold, table cohere_1m_s (Cohere 1M as halfvec(768) in the row; skewfilters.py made it) and its proven
index. The table's other indexes are marked invalid for the run, and the plan is checked. shared_buffers is 128 MB
for the run (QMEM_SB; huge_pages off, so the cgroup counts it), so most of what Postgres reads sits in the page
cache, which the cgroup also counts.

Qdrant (the release binary; lab/vec/qdrant.sh, loopback only, telemetry off): a collection with Qdrant's settings
for low memory: the vectors on disk (on_disk) as float16 (2 bytes a coordinate, as halfvec stores), the graph on
disk (hnsw on_disk; m 16 and ef_construct 100, Qdrant's defaults), binary quantization kept in memory (always_ram),
no payload. ENCODING is one_bit (Qdrant's binary quantization: 96 bytes a vector here) or two_bits, with the query
as 8-bit scalars (query_encoding scalar8bits; 192 bytes a vector), which Qdrant's documentation gives for fewer
than 1,024 dimensions. Searches rescore from the vectors on disk (rescore true) at oversampling 2 and 4. The
storage is on the real disk (QDRANT_STORAGE), not on /dev/shm.

Memory: each server runs in the cgroup v1 memory controller CG, whose limit is the budget. The cgroup charges its
processes' anonymous memory, their shared memory (Postgres's buffers) and the page cache they read in. The machine
has no swap: anonymous memory cannot leave, page cache can. Before each start the cgroup is emptied and the page
cache is dropped, so no page that another cgroup read serves the server.

For each budget and setting: drop the page cache; start the server in the cgroup; run queries 0 to NQ-1 untimed
(they warm the cache); time queries NQ to 2NQ-1 once, from one client outside the cgroup; stop the server. Logged:
recall, median, p95 and mean ms; the bytes the server's processes read from storage a query in the timed queries
(/proc/<pid>/io); the cgroup's peak use, and its anonymous (rss) and page-cache use at the end; failcnt (times it
reached the limit); OOM kills. A server that does not start, or that the OOM killer stops, is logged as failed.

    python -I lab/vec/qmem.py load one_bit|two_bits      (Qdrant, no limit: create and load the collection)
    python -I lab/vec/qmem.py run qdrant one_bit 2048 1024 512 256
    python -I lab/vec/qmem.py run proven - 2048 1024 512 256
    python -I lab/vec/qmem.py drop one_bit

QMEM_SMOKE=1 prints the rows and logs nothing (with a small NQ, a check of the harness).
"""
import os, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qdrantbench as qb
from common import Dataset, log, recall

HERE = Path(__file__).resolve().parent
CG = Path(os.environ.get("QMEM_CG", "/sys/fs/cgroup/memory/vecbench_qmem"))
NQ = int(os.environ.get("NQ", "300"))
PG = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold"))
SB = os.environ.get("QMEM_SB", "128MB")
T, IX = os.environ.get("TABLE", "cohere_1m_s"), os.environ.get("INDEX", "cohere_1m_s_proven")
DSN = "host=localhost port=28900 user=bench dbname=postgres"
QENV = {"QDRANT_BIN": os.environ.get("QDRANT_BIN", "/root/vecbench/qdrant-v1.20.3/qdrant"),
        "QDRANT_CONF": os.environ.get("QDRANT_CONF", "/home/user/qdrant/qdrant"),
        "QDRANT_STORAGE": os.environ.get("QDRANT_STORAGE", "/root/vecbench/qdrant-qmem")}
PROVEN = [("recall=0.9", "SET proven.recall = 0.9"), ("recall=0.95", "SET proven.recall = 0.95"),
          ("recall=0.99", "SET proven.recall = 0.99"), ("probes=2048", "SET proven.probes = 2048"),
          ("exact", "SET proven.probes = 0")]
QDRANT = [(f"hnsw_ef={ef},oversampling={o:g}", dict(ef=ef, oversampling=o))
          for ef, o in ((64, 2.0), (128, 2.0), (128, 4.0), (256, 4.0), (512, 4.0))]
SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
SMOKE = os.environ.get("QMEM_SMOKE") == "1"  # print only, log nothing (a check of the harness)
FLIP = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"


def collection(encoding):
    return f"cohere_1m_bq_{encoding}"


# --- the cgroup -------------------------------------------------------------------------------------------------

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
    """Bytes the cgroup's processes have read from storage (/proc/<pid>/io; processes that ended are not counted)."""
    total = 0
    for pid in procs():
        try:
            total += int(next(l.split()[1] for l in Path(f"/proc/{pid}/io").read_text().splitlines() if l.startswith("read_bytes:")))
        except (OSError, StopIteration):
            pass
    return total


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


def q_start():
    return in_cgroup(["sh", str(HERE / "qdrant.sh"), "start"], env=QENV)


def q_stop():
    subprocess.run(["sh", str(HERE / "qdrant.sh"), "stop"], env={**os.environ, **QENV}, capture_output=True)


def wait_empty(seconds=120):
    """Waits for every process of the cgroup to end (a stopped server's children)."""
    end = time.time() + seconds
    while procs() and time.time() < end:
        time.sleep(0.5)
    return not procs()


# --- Qdrant's collection --------------------------------------------------------------------------------------------

def load(encoding):
    from qdrant_client import models as m
    ds = Dataset("cohere-1m")
    name = collection(encoding)
    if subprocess.run(["sh", str(HERE / "qdrant.sh"), "status"], env={**os.environ, **QENV}, capture_output=True).returncode != 0:
        r = subprocess.run(["sh", str(HERE / "qdrant.sh"), "start"], env={**os.environ, **QENV}, capture_output=True, text=True)
        print(r.stdout.strip(), r.stderr.strip(), flush=True)
    q = qb.connect()
    if q.collection_exists(name):
        sys.exit(f"collection {name} exists; drop it first")
    enc = {"one_bit": dict(encoding=m.BinaryQuantizationEncoding.ONE_BIT),
           "two_bits": dict(encoding=m.BinaryQuantizationEncoding.TWO_BITS,
                            query_encoding=m.BinaryQuantizationQueryEncoding.SCALAR8BITS)}[encoding]
    q.create_collection(name, vectors_config=m.VectorParams(size=ds.d, distance=m.Distance.COSINE, on_disk=True, datatype=m.Datatype.FLOAT16),
                        hnsw_config=m.HnswConfigDiff(on_disk=True),
                        quantization_config=m.BinaryQuantization(binary=m.BinaryQuantizationConfig(always_ram=True, **enc)))
    start = time.perf_counter()
    batch = 1000
    for lo in range(0, ds.n, batch):
        hi = min(lo + batch, ds.n)
        q.upload_collection(name, vectors=np.asarray(ds.base[lo:hi]), ids=list(range(lo, hi)), batch_size=batch, wait=False)
    loaded = time.perf_counter() - start
    quiet = None
    while True:  # ready: every point indexed and status green, or every point loaded and no optimization for 60 s
        info = q.get_collection(name)
        done = (info.indexed_vectors_count or 0) >= ds.n and info.points_count == ds.n
        if done and info.status == m.CollectionStatus.GREEN:
            break
        if info.points_count == ds.n and info.status in (m.CollectionStatus.RED, m.CollectionStatus.GREEN) and not qb.optimizing(name):
            quiet = quiet or time.perf_counter()
            if time.perf_counter() - quiet >= 60:
                break
        else:
            quiet = None
        time.sleep(2)
    ready = (quiet or time.perf_counter()) - start
    info = q.get_collection(name)
    du = subprocess.run(["du", "-sm", QENV["QDRANT_STORAGE"]], capture_output=True, text=True).stdout.split()[0]
    log("qmem_load", ds.name, collection=name, version=qb.version(), encoding=encoding, vectors="on_disk,float16", hnsw="on_disk,m=16,ef_construct=100",
        points=info.points_count, indexed_vectors=info.indexed_vectors_count, segments=info.segments_count,
        load_s=f"{loaded:.1f}", ready_s=f"{ready:.1f}", storage_mb=du, status=str(info.status.value))
    q_stop()


def drop(encoding):
    r = subprocess.run(["sh", str(HERE / "qdrant.sh"), "start"], env={**os.environ, **QENV}, capture_output=True, text=True)
    print(r.stdout.strip(), r.stderr.strip(), flush=True)
    qb.connect().delete_collection(collection(encoding))
    q_stop()


# --- the runs -------------------------------------------------------------------------------------------------------

def pg_flip(valid_others):
    """Marks the table's other indexes valid or invalid (the server must be running)."""
    with pg_connect() as c:
        others = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()
                  if r[0] != IX]
        c.execute(FLIP, (valid_others, others))
        return others


def run_one(engine, encoding, budget, label, setting, Q, texts, gt):
    """One setting at one budget: a fresh start in the cgroup, NQ untimed, NQ timed. Returns the log fields."""
    drop_page_cache()
    prepare(budget)
    oom0 = ooms()
    try:
        started = (pg_start() if engine == "proven" else q_start())
        if started.returncode != 0:
            return dict(status="failed_start", detail=(started.stdout + started.stderr).strip().replace("\n", " ")[-200:],
                        oom_kills=ooms() - oom0, peak_mib=int(cg("memory.max_usage_in_bytes")) >> 20, failcnt=int(cg("memory.failcnt")))
        n0 = NQ
        if engine == "proven":
            c = pg_connect()
            cur = c.cursor(binary=True)
            c.execute(setting)
            plan = " ".join(r[0] if isinstance(r[0], str) else r[0].decode() for r in c.execute("EXPLAIN " + SQL, (texts[0],)).fetchall())
            if IX not in plan:
                c.close()
                return dict(status="wrong_plan", detail=plan[:200])

            def ask(i):
                return [r[0] for r in cur.execute(SQL, (texts[i],), prepare=True).fetchall()]
        else:
            q = qb.connect()
            name = collection(encoding)
            for _ in range(600):  # (the collection loads after the server answers)
                try:
                    if q.get_collection(name).points_count:
                        break
                except Exception:
                    pass
                time.sleep(0.5)
            stub = q.grpc_points
            reqs = {i: qb.request(name, Q[i], **setting) for i in range(2 * n0)}

            def ask(i):
                return [p.id.num for p in stub.Query(reqs[i]).result]
        for i in range(n0):  # warm (untimed)
            ask(i)
        rb0 = read_bytes()
        ids, ms = [], np.empty(n0)
        for j, i in enumerate(range(n0, 2 * n0)):
            t = time.perf_counter()
            ids.append(ask(i))
            ms[j] = (time.perf_counter() - t) * 1e3
        rb1 = read_bytes()
        st = cg_stat()
        out = dict(status="ok", recall=f"{recall(ids, gt[n0:2 * n0], 10):.4f}", ms_median=f"{np.median(ms):.3f}",
                   ms_p95=f"{np.quantile(ms, .95):.3f}", ms_mean=f"{ms.mean():.3f}", nq=n0, timed_from=n0,
                   mib_read_per_query=f"{(rb1 - rb0) / n0 / 2**20:.3f}",
                   peak_mib=int(cg("memory.max_usage_in_bytes")) >> 20, rss_mib=int(st["total_rss"]) >> 20,
                   shmem_mib=int(st.get("total_shmem", 0)) >> 20, cache_mib=int(st["total_cache"]) >> 20,
                   failcnt=int(cg("memory.failcnt")), oom_kills=ooms() - oom0)
        if engine == "proven":
            c.close()
        return out
    except Exception as e:  # (an OOM kill shows here as a lost connection)
        return dict(status="failed", detail=f"{type(e).__name__}: {e}".replace("\n", " ")[:200], oom_kills=ooms() - oom0,
                    peak_mib=int(cg("memory.max_usage_in_bytes")) >> 20, failcnt=int(cg("memory.failcnt")))
    finally:
        pg_stop() if engine == "proven" else q_stop()
        if not wait_empty():
            for pid in procs():  # (only the processes this run started are in the cgroup)
                subprocess.run(["kill", "-9", str(pid)])
            wait_empty()


def run(engine, encoding, budgets):
    ds = Dataset("cohere-1m")
    Q = np.asarray(ds.queries, dtype=np.float32)
    texts = ["[" + ",".join(f"{x:.6g}" for x in v) + "]" for v in Q]
    gt = np.asarray(ds.gt)[:, :10]
    settings = PROVEN if engine == "proven" else QDRANT
    extra = {}
    if engine == "proven":
        prepare(0)
        if pg_start().returncode != 0:
            sys.exit("Postgres did not start")
        others = pg_flip(False)
        with pg_connect() as c:
            db = c.execute("SELECT oid FROM pg_database WHERE datname = current_database()").fetchone()[0]
            info = c.execute(f"SELECT built_rows, cache_file FROM proven_index_info('{IX}'::regclass)").fetchone()
            cache = PG / "data-18" / "pg_proven" / str(db) / (info[1] if isinstance(info[1], str) else info[1].decode())
            extra = dict(index=IX, cache_file_mib=f"{cache.stat().st_size / 2**20:.0f}",
                         index_pages_mib=c.execute("SELECT pg_relation_size(%s::regclass) >> 20", (IX,)).fetchone()[0],
                         table_mib=c.execute("SELECT pg_relation_size(%s::regclass) >> 20", (T,)).fetchone()[0],
                         shared_buffers=SB, build=os.environ.get("RUN_LABEL", ""))
        pg_stop()
        wait_empty()
    else:
        du = subprocess.run(["du", "-sm", QENV["QDRANT_STORAGE"]], capture_output=True, text=True).stdout.split()[0]
        extra = dict(collection=collection(encoding), encoding=encoding, storage_mb=du, version=Path(QENV["QDRANT_BIN"]).parent.name)
    print(engine, encoding, extra, flush=True)
    try:
        for budget in budgets:
            for label, setting in settings:
                r = run_one(engine, encoding, budget, label, setting, Q, texts, gt)
                print(f"  {budget} MiB {label}: {r}", flush=True)
                if not SMOKE:
                    log("qmem_run", ds.name, engine=engine, budget_mib=budget or "none", setting=label, **extra, **r)
    finally:
        if engine == "proven":
            prepare(0)
            if pg_start().returncode == 0:
                pg_flip(True)
                pg_stop()
                wait_empty()
            else:
                print("could not start Postgres to mark the other indexes valid again:", others, flush=True)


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
