"""The memory a calipers build holds: CREATE INDEX on a dataset's table, with the building backend's
footprint (anonymous and compressed pages, swapped ones included: what Activity Monitor shows; a
file's pages in the page cache are not in it) read every 0.2 s.

Usage: python -I lab/vec/buildmem.py [dataset]   (the benchmark Postgres must be up)"""
import ctypes, sys, threading, time
import psycopg
sys.path.insert(0, "lab/vec")
from common import log
table = (sys.argv[1] if len(sys.argv) > 1 else "cohere-100k").replace("-", "_")
libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
def footprint(pid):
    info = (ctypes.c_uint64 * 64)()
    return info[9] if libproc.proc_pid_rusage(pid, 2, ctypes.byref(info)) == 0 else 0
conn = psycopg.connect("host=localhost port=28900 user=bench dbname=postgres", autocommit=True)
pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
conn.execute(f"DROP INDEX IF EXISTS {table}_buildmem")
peak, done = [footprint(pid)], threading.Event()
def watch():
    while not done.is_set():
        peak.append(footprint(pid))
        if "-v" in sys.argv:
            print(f"{time.perf_counter() - t:5.1f}s {peak[-1] >> 20} MB", flush=True)
        time.sleep(0.2)
t = time.perf_counter()
threading.Thread(target=watch, daemon=True).start()
conn.execute(f"CREATE INDEX {table}_buildmem ON {table} USING calipers (embedding vector_cosine_ops)")
took, done_at = time.perf_counter() - t, done.set()
mb = conn.execute(f"SELECT pg_relation_size('{table}_buildmem') >> 20").fetchone()[0]
recall = conn.execute(f"SELECT string_agg(lists || ':' || round(recall::numeric, 3), ' ') FROM calipers_recall('{table}_buildmem'::regclass)").fetchone()[0]
log("pg_buildmem", table, seconds=f"{took:.1f}", footprint_peak_mb=max(peak) >> 20, footprint_before_mb=peak[0] >> 20, index_mb=mb, recall=recall)
conn.execute(f"DROP INDEX {table}_buildmem")
