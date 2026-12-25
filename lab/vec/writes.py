"""Writes under load: what each engine's inserts cost, one row a transaction, while queries run.

A table holds the first BASE rows of a dataset (Cohere 1M by default), indexed; WRITERS clients
then insert the rest, one row per transaction, and one reader runs queries all the while. Every
insert's and every query's latency is kept. For calipers, a background thread notes each fold (the
metapage's fold number), so the slow inserts can be lined up with the folds: at 800k rows a fold
comes every 50k or so inserts, about four in the run. After the inserts, recall is measured on
the full table (the dataset's truth).

The cluster is a throwaway one of the benchmark's build ($VECBENCH_PG), on loopback port 28970
under ~/vecbench/writes, durable as a production server is: fsync, synchronous_commit and
full_page_writes on, wal_level replica. It is stopped at the end.

Engines (each on its own copy of the base table, dropped afterwards):
  calipers         calipers, folds in a background worker (pg_calipers's default since the fold worker)
  calipers_inline  the same build with calipers.background_fold = off: the insert that reaches the
                 fold line folds itself, as every earlier build did
  hnsw           pgvector HNSW, m 16, ef_construction 64 (pgvector's default)
  vchordrq       VectorChord, 2,000 lists, residual quantization, vectors reranked from the table
  prism          pg_vectorsearch PRISM, its defaults

Usage: python -I lab/vec/writes.py [engine ...]   (WRITES_DS, WRITES_BASE, WRITES_WRITERS, WRITES_LIMIT_S)
"""
import multiprocessing as mp, os, shutil, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).parent))
from common import Dataset, log, recall

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve() / "18.7" / "bin"
LABEL = Path(os.environ.get("VECBENCH_PG", "pg-bench")).name
DIR = Path(os.environ.get("WRITES_DIR", "~/vecbench/writes")).expanduser()
PORT = int(os.environ.get("WRITES_PORT", "28970"))
DS = os.environ.get("WRITES_DS", "cohere-1m")
BASE = int(os.environ.get("WRITES_BASE", "800000"))
WRITERS = int(os.environ.get("WRITES_WRITERS", "3"))
LIMIT_S = float(os.environ.get("WRITES_LIMIT_S", "1200"))  # the insert phase stops after this long
OUT = Path(os.environ.get("WRITES_OUT", "/tmp/writes"))
MAX_WAL = os.environ.get("WRITES_MAX_WAL", "4GB")  # a smaller cap where the disk is short (more checkpoints)
SAMPLE = os.environ.get("WRITES_SAMPLE") == "1"  # sample the inserts' wait events every 10 ms (saved with the latencies)
SQL = "SELECT id FROM w ORDER BY embedding <=> %s LIMIT 10"
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []

ENGINES = {
    "calipers": ("calipers (embedding halfvec_cosine_ops)", [], ["SET calipers.probes = 256"]),
    "calipers_inline": ("calipers (embedding halfvec_cosine_ops)", ["SET calipers.background_fold = off"], ["SET calipers.probes = 256"]),
    "hnsw": ("hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)", [], ["SET hnsw.ef_search = 160"]),
    "vchordrq": ("vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\nrerank_in_table = true\n"
                 "[build.internal]\nlists = [2000]\nspherical_centroids = true\nbuild_threads = 4\n$$)", [],
                 ["SET vchordrq.probes = '80'", "SET vchordrq.epsilon = 1.9"]),
    "prism": ("prism (embedding vec16_cosine_ops)", [], ["SET prism.nprobe = 160"]),
}


def pg(*args, check=True):
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def connect(autocommit=True):
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=autocommit, prepare_threshold=None)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:
        pass
    return c


def setup(ds):
    if DIR.exists():
        shutil.rmtree(DIR)
    DIR.mkdir(parents=True)
    if AS:
        shutil.chown(DIR, "vecbench")
        DIR.chmod(0o700)
    pg("initdb", "-D", DIR, "-U", "bench", "--data-checksums")
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 2GB\n"
                "maintenance_work_mem = 4GB\nmax_parallel_maintenance_workers = 3\nmax_parallel_workers_per_gather = 0\n"
                "wal_level = replica\nmax_wal_size = " + MAX_WAL + "\nfsync = on\nsynchronous_commit = on\nfull_page_writes = on\njit = off\n"
                "max_connections = 40\nmax_worker_processes = 16\nshared_preload_libraries = 'vchord'\nlog_autovacuum_min_duration = 0\n"
                # (a fold's replaced file goes at once: the disk here cannot hold two of every cache)
                "calipers.replaced_cache_keep = 0\n")
    pg("pg_ctl", "-D", DIR, "-l", DIR / "log", "-w", "start")
    with connect() as c:
        for ext in ("vector", "pg_calipers", "vchord", "pg_vectorsearch"):
            c.execute(f"CREATE EXTENSION IF NOT EXISTS {ext} CASCADE")
    d = ds.d
    with connect(autocommit=False) as c:
        c.execute(f"CREATE TABLE base (id int, embedding halfvec({d}))")
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])
        with c.cursor().copy("COPY base (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
            for s in range(0, BASE, 50_000):
                x = ds.base[s:min(s + 50_000, BASE)]
                buf = np.empty(len(x), dtype=row)
                buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 2 * d, d, 0, x
                copy.write(buf.tobytes())
            copy.write(b"\xff\xff")
        c.commit()


def writer(w, lo, hi, setting, stop_at, q):
    """Inserts rows lo..hi-1 (every WRITERS-th from lo+w), one a transaction; puts (start, ms) pairs."""
    ds = Dataset(DS)
    out = []
    with connect() as c:
        for s in setting:
            c.execute(s)
        cur = c.cursor(binary=True)
        try:
            for i in range(lo + w, hi, WRITERS):
                t = time.time()
                if t > stop_at:
                    break
                cur.execute("INSERT INTO w (id, embedding) VALUES (%s, %s)", (i, HalfVector(ds.base[i])))
                out.append((t, (time.time() - t) * 1e3))
        except Exception as e:  # report it; a writer that dies silently would hang the run
            q.put((out, f"row {i}: {e}".splitlines()[0]))
            return
    q.put((out, ""))


def reader(search, stop, q):
    ds = Dataset(DS)
    out = []
    with connect() as c:
        for s in search:
            c.execute(s)
        cur = c.cursor(binary=True)
        i = 0
        while not stop.is_set():
            qv = ds.queries[i % 1000]
            t = time.time()
            cur.execute(SQL, (HalfVector(qv),)).fetchall()
            out.append((t, (time.time() - t) * 1e3))
            i += 1
    q.put(out)


def pct(a, p):
    return float(np.percentile(a, p)) if len(a) else float("nan")


def run(engine, ds):
    using, write_settings, search = ENGINES[engine]
    with connect() as c:
        c.execute("DROP TABLE IF EXISTS w")
        c.execute(f"CREATE TABLE w (id int, embedding halfvec({ds.d}))")
        c.execute("INSERT INTO w SELECT * FROM base")
        c.execute("ALTER TABLE w SET (parallel_workers = 3)")
        c.execute("VACUUM ANALYZE w")
        t0 = time.perf_counter()
        c.execute(f"CREATE INDEX w_ix ON w USING {using}")
        build_s = time.perf_counter() - t0
        c.execute("CHECKPOINT")
    folds, done = [], threading.Event()

    def watch():  # calipers's folds: (time the fold number moved, fold)
        with connect() as c:
            last = None
            while not done.wait(0.2):
                f = c.execute("SELECT fold FROM calipers_index_info('w_ix'::regclass)").fetchone()[0]
                if f != last:
                    if last is not None:
                        folds.append((time.time(), f))
                    last = f
    if engine.startswith("calipers"):
        th = threading.Thread(target=watch, daemon=True)
        th.start()
    waits = []  # with WRITES_SAMPLE: (time, wait event type, wait event, query start) of each insert in progress, every 10 ms

    def sample():
        with connect() as c:
            while not done.wait(0.01):
                t = time.time()
                for et, ev, qs in c.execute("SELECT coalesce(wait_event_type, 'CPU'), coalesce(wait_event, ''), extract(epoch FROM query_start) "
                                            "FROM pg_stat_activity WHERE state = 'active' AND query LIKE 'INSERT INTO w %'").fetchall():
                    waits.append((t, et, ev, float(qs)))
    if SAMPLE:
        threading.Thread(target=sample, daemon=True).start()
    q = mp.Queue()
    stop = mp.Event()
    t_start = time.time()
    stop_at = t_start + LIMIT_S
    ws = [mp.Process(target=writer, args=(w, BASE, ds.n, write_settings, stop_at, q)) for w in range(WRITERS)]
    rd = mp.Process(target=reader, args=(search, stop, q))
    rd.start()
    time.sleep(2)
    for p in ws:
        p.start()
    results = [q.get() for _ in ws]
    t_end = time.time()
    for p in ws:
        p.join()
    stop.set()
    reads = q.get()
    rd.join()
    done.set()
    errors = [e for _, e in results if e]
    for e in errors:
        print(f"writer failed at {e}", flush=True)
    ins = sorted(x for r, _ in results for x in r)
    ins_ms = np.array([m for _, m in ins])
    during = np.array([m for t, m in reads if t_start + 2 <= t <= t_end])
    n_ins = len(ins_ms)
    wall = t_end - t_start - 2
    # recall on the full table, if every row went in
    with connect() as c:
        rows = c.execute("SELECT count(*) FROM w").fetchone()[0]
        for s in search:
            c.execute(s)
        cur = c.cursor(binary=True)
        found = [[r[0] for r in cur.execute(SQL, (HalfVector(qv),)).fetchall()] for qv in ds.queries[:300]]
        rec = recall(found, ds.gt[:300]) if rows == ds.n else float("nan")
        ms_after = []
        for qv in ds.queries[300:600]:
            t = time.perf_counter()
            cur.execute(SQL, (HalfVector(qv),)).fetchall()
            ms_after.append((time.perf_counter() - t) * 1e3)
        size = c.execute("SELECT pg_relation_size('w_ix')").fetchone()[0]
    OUT.mkdir(parents=True, exist_ok=True)
    np.savez(OUT / f"writes-{engine}.npz", ins=np.array(ins), reads=np.array(reads), folds=np.array(folds), t_start=t_start,
             waits=np.array(waits, dtype=object))
    slow_ins = int((ins_ms > 1000).sum())
    log("writes", DS, engine=engine, build=LABEL, base_rows=BASE, writers=WRITERS, inserted=n_ins, rows_after=rows,
        writer_errors=len(errors), index_build_s=f"{build_s:.1f}", insert_rows_per_s=f"{n_ins / wall:.0f}",
        insert_ms_p50=f"{pct(ins_ms, 50):.3f}", insert_ms_p99=f"{pct(ins_ms, 99):.2f}", insert_ms_p999=f"{pct(ins_ms, 99.9):.1f}",
        insert_ms_max=f"{ins_ms.max():.0f}", inserts_over_100ms=int((ins_ms > 100).sum()), inserts_over_1s=slow_ins,
        folds=len(folds), query_setting=";".join(search), queries_during=len(during),
        query_ms_p50_during=f"{pct(during, 50):.2f}", query_ms_p99_during=f"{pct(during, 99):.1f}", query_ms_max_during=f"{during.max() if len(during) else float('nan'):.0f}",
        query_ms_p50_after=f"{pct(ms_after, 50):.2f}", recall_after=f"{rec:.4f}", index_mb=size >> 20)
    with connect() as c:
        c.execute("DROP TABLE w")
        c.execute("CHECKPOINT")


def main():
    engines = sys.argv[1:] or list(ENGINES)
    ds = Dataset(DS)
    setup(ds)
    try:
        for e in engines:
            print(f"== {e}", flush=True)
            run(e, ds)
    finally:
        pg("pg_ctl", "-D", DIR, "-m", "fast", "stop", check=False)


if __name__ == "__main__":
    main()
