"""What a rebuild costs the queries that run meanwhile: calipers's automatic rebuild against a REINDEX by hand.

On writes.py's cluster (table base, Cohere's first 800,000 rows): table r holds the first FROM rows, its calipers index is
built, and the other rows are loaded with calipers.reindex_growth = 0, so the index has outgrown its lists 800000/FROM
times. Then CLIENTS sessions query it without a pause (calipers.recall = RECALL, LIMIT 10), each query's time kept, while:

    before    QUIET seconds with nothing else running;
    auto      calipers.reindex_growth set to 4 and the index folded: the background worker's REINDEX CONCURRENTLY, until it ends;
    after     QUIET seconds;
    by hand   (the index built again on FROM rows first, then loaded) REINDEX INDEX CONCURRENTLY from a session, until it ends;
    after     QUIET seconds.

THREADS, if set, is put in max_parallel_maintenance_workers (the build's threads less one) for both rebuilds. One row
to results/log.tsv for each phase.

    python lab/vec/rebuild_impact.py
"""
import os, sys, threading, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
from common import log
from pgvector import HalfVector

FROM = int(os.environ.get("FROM", "200000"))
CLIENTS = int(os.environ.get("CLIENTS", "2"))
QUIET = float(os.environ.get("QUIET", "30"))
RECALL = os.environ.get("RECALL", "0.95")
THREADS = os.environ.get("THREADS")
SQL = "SELECT id FROM r ORDER BY embedding <=> %s LIMIT 10"
ds = W.Dataset(W.DS)


def client(n, stop, out):
    """Queries without a pause until `stop`; (end time, ms) for each."""
    with W.connect() as c:
        c.execute(f"SET calipers.recall = {RECALL}")
        cur = c.cursor(binary=True)
        qs = ds.queries
        i = n * 997
        while not stop.is_set():
            v = qs[i % len(qs)]
            i += 1
            t = time.perf_counter()
            cur.execute(SQL, (HalfVector(v),)).fetchall()
            e = time.perf_counter()
            out.append((e, (e - t) * 1e3))


def busy(c, kind):
    return c.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = %s", (kind,)).fetchone()[0]


def load(c):
    c.execute("DROP TABLE IF EXISTS r")
    c.execute(f"CREATE TABLE r (id int, embedding halfvec({ds.d}))")
    c.execute("ALTER TABLE r SET (autovacuum_enabled = off)")
    c.execute("INSERT INTO r SELECT * FROM base WHERE id < %s", (FROM,))
    c.execute("VACUUM ANALYZE r")
    c.execute("CREATE INDEX r_ix ON r USING calipers (embedding halfvec_cosine_ops)")
    for s in range(FROM, W.BASE, 50_000):
        c.execute("INSERT INTO r SELECT * FROM base WHERE id >= %s AND id < %s", (s, min(s + 50_000, W.BASE)))
    while busy(c, "calipers fold"):
        time.sleep(0.5)
    c.execute("VACUUM ANALYZE r")
    c.execute("SELECT calipers_fold('r_ix'::regclass)")


def phase(name, marks, lat, extra):
    t0, t1 = marks
    ms = np.array([m for e, m in lat if t0 <= e < t1])
    log("rebuild_impact", W.DS, build=W.LABEL, phase=name, rows=W.BASE, from_rows=FROM, clients=CLIENTS, recall_target=RECALL,
        threads=THREADS or "default", seconds=f"{t1 - t0:.1f}", queries=len(ms), qps=f"{len(ms) / (t1 - t0):.0f}",
        ms_p50=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}", ms_p99=f"{np.percentile(ms, 99):.2f}",
        ms_max=f"{ms.max():.1f}", **extra)


def run_clients(during):
    """Starts the clients, runs `during(marks)`, stops them; the latencies."""
    stop, lat = threading.Event(), []
    ts = [threading.Thread(target=client, args=(n, stop, lat)) for n in range(CLIENTS)]
    for t in ts:
        t.start()
    time.sleep(3)  # (connected and warm)
    try:
        during()
    finally:
        stop.set()
        for t in ts:
            t.join()
    return lat


def main():
    W.pg("pg_ctl", "-D", W.DIR, "-l", W.DIR / "log", "-w", "start")
    try:
        with W.connect() as c:
            c.execute("ALTER SYSTEM SET calipers.reindex_growth = 0")
            if THREADS is not None:
                c.execute(f"ALTER SYSTEM SET max_parallel_maintenance_workers = {int(THREADS)}")
            else:
                c.execute("ALTER SYSTEM RESET max_parallel_maintenance_workers")
            c.execute("SELECT pg_reload_conf()")
            load(c)
            built0 = c.execute("SELECT built_rows FROM calipers_index_info('r_ix'::regclass)").fetchone()[0]
            marks = {}

            def auto():
                t = time.perf_counter()
                time.sleep(QUIET)
                marks["before"] = (t, time.perf_counter())
                t = time.perf_counter()
                c.execute("ALTER SYSTEM SET calipers.reindex_growth = 4")
                c.execute("SELECT pg_reload_conf()")
                time.sleep(1)
                c.execute("SELECT calipers_fold('r_ix'::regclass)")  # (asks for the rebuild: the index outgrew its lists)
                while not busy(c, "calipers reindex"):
                    time.sleep(0.1)
                while busy(c, "calipers reindex"):
                    time.sleep(0.2)
                marks["automatic rebuild"] = (t, time.perf_counter())
                t = time.perf_counter()
                time.sleep(QUIET)
                marks["after the automatic rebuild"] = (t, time.perf_counter())

            lat = run_clients(auto)
            built1 = c.execute("SELECT built_rows FROM calipers_index_info('r_ix'::regclass)").fetchone()[0]
            for name in ("before", "automatic rebuild", "after the automatic rebuild"):
                phase(name, marks[name], lat, dict(built_before=built0, built_after=built1))

            c.execute("ALTER SYSTEM SET calipers.reindex_growth = 0")
            c.execute("SELECT pg_reload_conf()")
            load(c)
            marks = {}

            def by_hand():
                t = time.perf_counter()
                time.sleep(QUIET)
                marks["before (2)"] = (t, time.perf_counter())
                t = time.perf_counter()
                c.execute("REINDEX INDEX CONCURRENTLY r_ix")
                marks["REINDEX CONCURRENTLY by hand"] = (t, time.perf_counter())
                t = time.perf_counter()
                time.sleep(QUIET)
                marks["after the REINDEX by hand"] = (t, time.perf_counter())

            lat = run_clients(by_hand)
            built2 = c.execute("SELECT built_rows FROM calipers_index_info('r_ix'::regclass)").fetchone()[0]
            for name in ("before (2)", "REINDEX CONCURRENTLY by hand", "after the REINDEX by hand"):
                phase(name, marks[name], lat, dict(built_before=built0, built_after=built2))
            c.execute("DROP TABLE r")
            c.execute("ALTER SYSTEM RESET calipers.reindex_growth")
            c.execute("ALTER SYSTEM RESET max_parallel_maintenance_workers")
            c.execute("SELECT pg_reload_conf()")
            c.execute("CHECKPOINT")
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)


if __name__ == "__main__":
    main()
