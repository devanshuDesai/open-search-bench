"""Where a calipers insert spends its time: one session inserts rows one a transaction into the
800k-row index (writes.py's cluster), synchronous_commit off so the CPU shows; perf samples the
backend. Engines: calipers, vchordrq (same table, same rows). Prints rows/s; perf data to the
directory given first. PERF names the perf binary (on some kernels the wrapper in PATH fails; give
the one under /usr/lib/linux-tools-*).

    python lab/vec/insert_profile.py OUTDIR [engine ...]
"""
import os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
from pgvector import HalfVector

OUT = sys.argv[1]
N = 20000
ds = W.Dataset(W.DS)
W.setup(ds)
try:
    for engine in sys.argv[2:] or ["calipers", "vchordrq"]:
        using, settings, _ = W.ENGINES[engine]
        with W.connect() as c:
            c.execute("DROP TABLE IF EXISTS w")
            c.execute(f"CREATE TABLE w (id int, embedding halfvec({ds.d}))")
            c.execute("INSERT INTO w SELECT * FROM base")
            c.execute("ALTER TABLE w SET (autovacuum_enabled = off)")
            c.execute("VACUUM ANALYZE w")
            c.execute(f"CREATE INDEX w_ix ON w USING {using}")
            c.execute("CHECKPOINT")
        for sync in ("off", "on"):
            with W.connect() as c:
                for s in settings:
                    c.execute(s)
                c.execute(f"SET synchronous_commit = {sync}")
                pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
                cur = c.cursor(binary=True)
                lo = W.BASE + (0 if sync == "off" else N)
                for i in range(lo, lo + 200):  # warm: map the cache, read the model
                    cur.execute("INSERT INTO w (id, embedding) VALUES (%s, %s)", (i, HalfVector(ds.base[i])))
                perf = subprocess.Popen([os.environ.get("PERF", "perf"), "record", "-F", "999", "-g", "-p", str(pid), "-o", f"{OUT}/perf-{engine}-{sync}.data"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if sync == "off" else None
                t = time.perf_counter()
                for i in range(lo + 200, lo + N):
                    cur.execute("INSERT INTO w (id, embedding) VALUES (%s, %s)", (i, HalfVector(ds.base[i])))
                secs = time.perf_counter() - t
                if perf:
                    perf.send_signal(2)
                    perf.wait()
                print(f"{engine} synchronous_commit={sync}: {(N - 200) / secs:.0f} rows/s, {secs / (N - 200) * 1e3:.3f} ms a row", flush=True)
finally:
    W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
