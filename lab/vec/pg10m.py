"""Cohere 10M inside Postgres: calipers against the competitors on a table that does not fit in memory.

The table is `items (id int, embedding halfvec(768))`: 10M rows of 16-bit floats, 16 GB. As
float32 it would be 31 GB, which with an index does not fit this machine's disk allowance; every
engine indexes the same halfvec column with its halfvec cosine class. The ground truth is the
float32 one (data/vec/cohere-10m/gt.i32), so the rounding to 16 bits costs every engine the same:
the recall of calipers's exact search is the ceiling for all of them.

One cluster (port 28950, ~/vecbench/pg10m), one engine's index at a time (the disk holds one):

  setup              initdb, then COPY FREEZE of the rows in the transaction that creates the table
                     (with wal_level minimal this writes no WAL, and no later pass sets hint bits)
  build ENGINE       CREATE INDEX, timed; logs its size and the peak memory in use above idle
  run ENGINE         the sweep: per setting, one untimed pass and three timed (the middle logged),
                     then 4 clients for one pass each
  check              calipers's exact search against a sequential scan on a few queries
  drop ENGINE | stop

Usage: python -I lab/vec/pg10m.py setup | build calipers | run calipers [--nq 300] | check | drop calipers | stop
"""
import argparse, multiprocessing, os, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, log, recall

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve() / "18.7" / "bin"
DIR = Path("~/vecbench/pg10m").expanduser().resolve()
PORT = 28950
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
DS, N, D = "cohere-10m", 10_000_000, 768
LABEL = DS + "/halfvec"

ENGINES = {
    "calipers": ("calipers (embedding halfvec_cosine_ops)",
               [("exact", ["SET calipers.probes = 0"])] + [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768)]
               # calipers.tail: the share of an unread part's worst case a search of some lists allows for (default 0.5)
               + [(f"probes={p},tail={t}", [f"SET calipers.probes = {p}", f"SET calipers.tail = {t}"]) for t in (0.75, 1) for p in (1024, 2048, 4096, 8192)]),
    # calipers with lists about 4 x sqrt(rows) (12,649) instead of one per 64 rows (156,250)
    "calipers_sqrt": ("calipers (embedding halfvec_cosine_ops) WITH (lists = 12649)",
                    [("exact", ["SET calipers.probes = 0"])] + [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (16, 32, 64, 128, 256, 512, 1024, 2048, 4096)]
                    + [(f"probes={p},tail=1", [f"SET calipers.probes = {p}", "SET calipers.tail = 1"]) for p in (128, 256, 512, 1024)]
                    + [(f"probes={p},hedge={h}", [f"SET calipers.probes = {p}", f"SET calipers.hedge = {h}"]) for h in (0.25, 0.4, 0.5) for p in (256, 512, 768, 1024, 2048)]),
    # calipers_sqrt with every level int8 (pg_calipers's four_bit_levels off): the row layout before 4-bit levels
    "calipers_sqrt_int8": ("calipers (embedding halfvec_cosine_ops) WITH (lists = 12649, four_bit_levels = false)",
                    [("exact", ["SET calipers.probes = 0"])] + [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (16, 32, 64, 96, 128, 192, 256, 384, 512, 768, 1024, 2048, 4096)]
                    + [(f"probes={p},hedge={h}", [f"SET calipers.probes = {p}", f"SET calipers.hedge = {h}"]) for h in (0.25, 0.4, 0.5) for p in (256, 512, 768, 1024, 2048)]
                    # (a smaller share drops more rows a list: more lists for the same recall, a shorter tail)
                    + [(f"probes={p},tail={t}", [f"SET calipers.probes = {p}", f"SET calipers.tail = {t}"]) for t in (0.25, 0.35) for p in (128, 192, 256, 384, 512, 768, 1024, 1536, 2048)]
                    # (a larger share for the top recall: with 384-bit sketches, 2,048 lists at 0.5 give 0.998)
                    + [(f"probes={p},tail={t}", [f"SET calipers.probes = {p}", f"SET calipers.tail = {t}"]) for t in (0.6, 0.75) for p in (1024, 2048, 3072, 4096)]),
    # the same with codes for the first 384 coordinates only (smaller index, more rows for the executor)
    "calipers_sqrt_c384": ("calipers (embedding halfvec_cosine_ops) WITH (lists = 12649, coded_dims = 384)",
                    [("exact", ["SET calipers.probes = 0"])] + [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (16, 32, 64, 128, 256, 512, 1024, 2048, 4096)]
                    + [(f"probes={p},tail=1", [f"SET calipers.probes = {p}", "SET calipers.tail = 1"]) for p in (128, 256, 512, 1024)]
                    + [(f"probes={p},hedge={h}", [f"SET calipers.probes = {p}", f"SET calipers.hedge = {h}"]) for h in (0.25, 0.4, 0.5) for p in (256, 512, 768, 1024, 2048)]),
    # VectorChord: lists about 3 x sqrt(rows) (its 1M runs used 2,000, 2 x sqrt); rerank_in_table keeps
    # the full vectors out of the index (they are read from the table), which is what lets it fit here
    "vchordrq": ("vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\nrerank_in_table = true\n"
                 "[build.internal]\nlists = [10000]\nspherical_centroids = true\nbuild_threads = 4\n$$)",
                 [(f"probes={p},epsilon=1.9", [f"SET vchordrq.probes = '{p}'", "SET vchordrq.epsilon = 1.9"]) for p in (20, 40, 80, 160, 320, 640, 1280)]),
    # pg_vectorsearch's PRISM on its 16-bit type, which takes a halfvec column as it is
    "prism": ("prism (embedding vec16_cosine_ops)", [(f"nprobe={p}", [f"SET prism.nprobe = {p}"]) for p in (10, 20, 40, 80, 160, 320, 640, 1280)]),
    "hnsw": ("hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)",
             [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}"]) for e in (40, 80, 160, 320, 640, 1000)]),
    # HNSW with pgvector's default ef_construction (64), iterative scan off (its default)
    "hnsw_ef64": ("hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)",
                  [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}", "SET hnsw.iterative_scan = off"]) for e in (40, 100, 200, 400, 800)]),
    # pgvector's README approach for large tables: HNSW over the sign bits (binary_quantize), then the
    # top `limit` candidates re-ranked by the exact cosine distance read from the table; a setting
    # may carry its own query (a third element), here the candidate count; ef_search >= that count
    "hnsw_bq": ("hnsw ((binary_quantize(embedding)::bit(768)) bit_hamming_ops) WITH (m = 16, ef_construction = 64)",
                [(f"limit={n},ef_search={e}", [f"SET hnsw.ef_search = {e}", "SET hnsw.iterative_scan = off"],
                  "SELECT id FROM (SELECT id, embedding FROM items ORDER BY binary_quantize(embedding)::bit(768) <~> binary_quantize(%s) "
                  f"LIMIT {n}) s ORDER BY embedding <=> %s LIMIT 10")
                 for n, e in ((40, 40), (100, 100), (200, 200), (400, 400), (800, 800), (40, 80), (100, 200), (200, 400), (400, 800), (800, 1000))]),
}
# settings for the CREATE INDEX of an engine (session-level), beyond postgresql.conf; log_min_messages
# puts pgvector's "graph no longer fits into maintenance_work_mem" notice in the server log. The full
# graph (~2.2 KB a row in memory) cannot fit; the bit graph (~0.8 KB a row, 2.9M halfvec rows filled 6 GB)
# needs about 8 GB for 10M rows
BUILD_SETTINGS = {e: [f"SET maintenance_work_mem = '{m}'", "SET max_parallel_maintenance_workers = 3", "SET log_min_messages = notice"]
                  for e, m in (("hnsw_ef64", "6GB"), ("hnsw_bq", "8GB"))}
SQL = "SELECT id FROM items ORDER BY embedding <=> %s LIMIT 10"


def params(sql, q):
    """The query vector once per placeholder (the re-ranking queries use it twice)."""
    return (HalfVector(q),) * sql.count("%s")


def pg(*args, check=True):
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def start():
    if pg("pg_ctl", "-D", DIR, "status", check=False).returncode:
        pg("pg_ctl", "-D", DIR, "-l", DIR / "server.log", "-w", "start")


def stop():
    if DIR.exists():
        pg("pg_ctl", "-D", DIR, "-m", "fast", "-w", "stop", check=False)


def connect(autocommit=True):
    c = psycopg.connect(DSN, autocommit=autocommit)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:
        pass
    return c


def queries():
    p = ROOT / DS
    q = np.fromfile(p / "queries.f32", dtype=np.float32).reshape(-1, D)
    gt = np.fromfile(p / "gt.i32", dtype=np.int32).reshape(len(q), -1)
    return q, gt


def setup():
    base = np.memmap(ROOT / DS / "base.f32", dtype=np.float32, mode="r", shape=(N, D))
    if DIR.exists():
        sys.exit(f"{DIR} exists; remove it first")
    DIR.mkdir(parents=True)
    if AS:
        import shutil
        shutil.chown(DIR, "vecbench")
        DIR.chmod(0o700)
    pg("initdb", "-D", DIR, "-U", "bench", "--no-sync")
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nshared_buffers = 2GB\nmaintenance_work_mem = 4GB\n"
                "max_parallel_maintenance_workers = 3\nmax_parallel_workers_per_gather = 0\nwal_level = minimal\nmax_wal_senders = 0\n"
                "max_wal_size = 2GB\nfsync = off\nsynchronous_commit = off\nfull_page_writes = off\njit = off\n"
                "effective_cache_size = 10GB\nmax_connections = 40\nshared_preload_libraries = 'vchord'\n")
    start()
    with connect() as c:
        for ext in ("vector", "pg_calipers", "vchord", "pg_vectorsearch", "pg_prewarm"):
            c.execute(f"CREATE EXTENSION IF NOT EXISTS {ext} CASCADE")
    t0 = time.perf_counter()
    with connect(autocommit=False) as c:
        c.execute(f"CREATE TABLE items (id int, embedding halfvec({D}))")
        # binary COPY: per row a field count, then (length, value) for the int and the halfvec,
        # whose value is (int16 dim, int16 0, float16[dim]), all big-endian
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", D)])
        with c.cursor().copy("COPY items (id, embedding) FROM STDIN WITH (FORMAT BINARY, FREEZE)") as copy:
            copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
            for s in range(0, N, 50_000):
                x = base[s : s + 50_000]
                buf = np.empty(len(x), dtype=row)
                buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 2 * D, D, 0, x
                copy.write(buf.tobytes())
            copy.write(b"\xff\xff")
        c.commit()
    with connect() as c:
        c.execute("ALTER TABLE items SET (parallel_workers = 3)")
        c.execute("VACUUM ANALYZE items")
        size = c.execute("SELECT pg_total_relation_size('items')").fetchone()[0]
    log("pg10m_load", LABEL, rows=N, seconds=f"{time.perf_counter() - t0:.1f}", table_mb=size >> 20)


def build(engine, timeout_h):
    start()
    using = ENGINES[engine][0]
    with connect() as c:
        if c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (f"items_{engine}",)).fetchone():
            return
        c.execute(f"SET statement_timeout = '{timeout_h}h'")
        for s in BUILD_SETTINGS.get(engine, []):
            c.execute(s)
        t0 = time.perf_counter()
        # peak memory: sample the backends while the build runs
        peak, base_mb = [0], used_mb()
        stop_flag = multiprocessing.Event()
        def sample():
            while not stop_flag.wait(5):
                peak[0] = max(peak[0], used_mb() - base_mb)
        th = threading.Thread(target=sample, daemon=True)
        th.start()
        ok, err, cancelled = True, "", False
        try:
            c.execute(f"CREATE INDEX items_{engine} ON items USING {using}")
        except psycopg.Error as e:
            ok, err = False, str(e).splitlines()[0]
            cancelled = "user request" in err
        stop_flag.set()
        th.join()
        seconds = time.perf_counter() - t0
        if ok:
            size = c.execute(f"SELECT pg_relation_size('items_{engine}')").fetchone()[0]
            log("pg10m_build", LABEL, engine=engine, seconds=f"{seconds:.1f}", index_mb=size >> 20, machine_mb_above_idle_peak=peak[0])
        else:
            log("pg10m_build", LABEL, engine=engine, seconds=f"{seconds:.1f}", result="cancelled" if cancelled else "did_not_finish", error=err.replace("\t", " "), machine_mb_above_idle_peak=peak[0])


def used_mb():
    """Memory in use on the machine (MemTotal - MemAvailable), in MB. Counts the build's memory once,
    shared buffers included, without counting a page shared by several processes twice."""
    m = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
    return (m["MemTotal"] - m["MemAvailable"]) >> 10


def client(settings, Q, ready, go, out, sql=SQL):
    with connect() as c:
        for s in settings:
            c.execute(s)
        cur = c.cursor(binary=True)
        cur.execute(sql, params(sql, Q[0]), prepare=True).fetchall()
        ready.release()
        go.wait()
        t0 = time.perf_counter()
        for q in Q:
            cur.execute(sql, params(sql, q), prepare=True).fetchall()
        out.put((t0, time.perf_counter()))


def run(engine, nq, clients, only, build=""):
    start()
    Q, gt = queries()
    with connect() as c:
        # the other engines' indexes, if any, are marked invalid for the run, so the planner ignores
        # them (a throwaway benchmark database only), and valid again after
        others = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'items'::regclass").fetchall() if r[0] != f"items_{engine}"]
        flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
        c.execute(flip, (False, others))
        try:
            sweep(c, engine, nq, clients, only, Q, gt, build)
        finally:
            c.execute(flip, (True, others))


def sweep(c, engine, nq, clients, only, Q, gt, build=""):
    if True:
        c.execute(f"SELECT {'calipers_prewarm' if engine.startswith('calipers') else 'pg_prewarm'}('items_{engine}'::regclass)")
        for label, settings, *own in ENGINES[engine][1]:
            sql = own[0] if own else SQL
            # --only: a setting's label contains it, or, given as a list (";" between labels, or "," for
            # labels without commas), is one of them
            sep = ";" if ";" in only else ","
            if only and (label not in only.split(sep) if sep in only else only not in label):
                continue
            n = min(nq, 50) if label == "exact" else nq
            if engine.startswith("calipers"):  # a setting must not carry over from the row before
                for g in ("calipers.tail", "calipers.hedge", "calipers.recall"):
                    c.execute(f"RESET {g}")
            for s in settings:
                c.execute(s)
            cur = c.cursor(binary=True)
            passes = []
            for timed in ([False, True] if label == "exact" else [False, True, True, True]):
                ids, ms = [], np.empty(n)
                for i in range(n):
                    t = time.perf_counter()
                    rows = cur.execute(sql, params(sql, Q[i]), prepare=True).fetchall()
                    ms[i] = (time.perf_counter() - t) * 1e3
                    ids.append([r[0] for r in rows])
                if timed:
                    passes.append(ms)
            passes.sort(key=np.median)
            ms = passes[len(passes) // 2]
            qps = ""
            if clients > 1 and label != "exact":
                ctx = multiprocessing.get_context("spawn")
                ready, go, out = ctx.Semaphore(0), ctx.Event(), ctx.Queue()
                procs = [ctx.Process(target=client, args=(settings, Q[:n], ready, go, out, sql)) for _ in range(clients)]
                for p in procs:
                    p.start()
                for _ in procs:
                    ready.acquire()
                go.set()
                spans = [out.get() for _ in procs]
                for p in procs:
                    p.join()
                qps = f"{clients * n / (max(e for _, e in spans) - min(s for s, _ in spans)):.0f}"
            log("pg10m_run", LABEL, engine=engine, setting=label, recall=f"{recall(ids, gt[:n]):.4f}", ms_median=f"{np.median(ms):.3f}",
                ms_p95=f"{np.quantile(ms, .95):.3f}", pass_medians="/".join(f"{np.median(p):.2f}" for p in passes), nq=n,
                clients=clients if qps else 1, qps_clients=qps, **({"build": build} if build else {}))


def check(nq):
    """calipers's exact search against a scan of every row: for each query, both in one snapshot, both plans checked (the
    first reads a calipers index and no other scan, the second no index), the same distances at every rank, and the same
    rows but where distances tie at the last rank. Three workers help the scan of every row (logged)."""
    start()
    Q, _ = queries()
    sql = "SELECT id, embedding <=> %s FROM items ORDER BY embedding <=> %s LIMIT 10"
    bad, seq_ms = 0, []
    with connect() as c:
        calipers = {r[0] for r in c.execute("SELECT x.indexrelid::regclass::text FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_am a ON a.oid = i.relam "
                                          "WHERE x.indrelid = 'items'::regclass AND x.indisvalid AND a.amname = 'calipers'").fetchall()}
        plan = lambda q: "\n".join(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql, (q, q), prepare=False).fetchall())
        for i in range(nq):
            q = HalfVector(Q[i])
            with c.transaction():
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                c.execute("SET LOCAL calipers.probes = 0")
                c.execute("SET LOCAL calipers.recall = 1")
                c.execute("SET LOCAL enable_seqscan = off")
                p = plan(q)
                if not any(f"Index Scan using {x} on items" in p for x in calipers):
                    sys.exit(f"the search does not read a calipers index:\n{p}")
                got = c.execute(sql, (q, q)).fetchall()
                c.execute("SET LOCAL enable_seqscan = on")
                c.execute("SET LOCAL enable_indexscan = off")
                c.execute("SET LOCAL enable_bitmapscan = off")
                c.execute("SET LOCAL max_parallel_workers_per_gather = 3")
                p = plan(q)
                if "Seq Scan on items" not in p or "Index" in p:
                    sys.exit(f"the reference is not a scan of every row:\n{p}")
                t = time.perf_counter()
                want = c.execute(sql, (q, q)).fetchall()
                seq_ms.append((time.perf_counter() - t) * 1e3)
            last = want[-1][1]
            bad += [r[1] for r in got] != [r[1] for r in want] or {r[0] for r in got if r[1] < last} != {r[0] for r in want if r[1] < last}
    log("pg10m_check", LABEL, engine="calipers", setting="exact", queries=nq, mismatched=bad, seqscan_workers=3, seqscan_ms_median=f"{np.median(seq_ms):.0f}")


def drop(engine):
    start()
    with connect() as c:
        c.execute(f"DROP INDEX IF EXISTS items_{engine}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["setup", "build", "run", "check", "drop", "stop"])
    ap.add_argument("engine", nargs="?", choices=list(ENGINES))
    ap.add_argument("--nq", type=int, default=300)
    ap.add_argument("--clients", type=int, default=4)
    ap.add_argument("--only", help="the settings whose label contains this, or (a comma list) those labels exactly")
    ap.add_argument("--build", default="", help="a tag for the extension build, logged with each row (the .so's md5, say)")
    ap.add_argument("--timeout-h", type=float, default=4)
    ap.add_argument("--keep-running", action="store_true", help="leave the server up afterwards")
    a = ap.parse_args()
    try:
        {"setup": setup, "build": lambda: build(a.engine, a.timeout_h), "run": lambda: run(a.engine, a.nq, a.clients, a.only, a.build),
         "check": lambda: check(min(a.nq, 10)), "drop": lambda: drop(a.engine), "stop": lambda: None}[a.what]()
    finally:
        if not a.keep_running:
            stop()


if __name__ == "__main__":
    main()
