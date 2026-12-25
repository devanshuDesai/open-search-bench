"""How much address space and resident memory a calipers build takes, by rows, dimensions and threads.

On once-oom (oomrepro.py setup), no limit. For each case: a fresh connection, its backend's VmPeak and VmHWM
(from /proc) before and after CREATE INDEX, and the index dropped. Usage: vmpeak.py [bigrows]
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import oomrepro as o  # noqa: E402  (lab/vec/oomrepro.py)


def status(pid):
    out = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        k, _, v = line.partition(":")
        if k in ("VmPeak", "VmSize", "VmHWM", "VmRSS"):
            out[k] = int(v.split()[0]) // 1024
    return out


CASES = [
    ("a", "embedding halfvec_cosine_ops", 50_000, 768),
    ("a", "embedding halfvec_cosine_ops, tenant", 50_000, 768),
    ("w", "embedding vector_cosine_ops", 12_000, 4096),
]

if __name__ == "__main__":
    o.start()
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "bigrows":
            with o.conn() as c:
                if not c.execute("SELECT to_regclass('b')").fetchone()[0]:
                    c.execute("CREATE TABLE b (id int PRIMARY KEY, tenant int, embedding halfvec(768))")
                    c.execute("INSERT INTO b SELECT i, i % 2000, (SELECT array_agg(random()::real) FROM generate_series(1, 768) "
                              "WHERE i > 0)::halfvec(768) FROM generate_series(1, 300000) i")
                    c.execute("VACUUM ANALYZE b")
            CASES.append(("b", "embedding halfvec_cosine_ops", 300_000, 768))
        for workers in (0, 2):
            for table, cols, n, d in CASES:
                with o.conn() as c:
                    pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
                    c.execute(f"SET max_parallel_maintenance_workers = {workers}")
                    before = status(pid)
                    t0 = time.time()
                    c.execute(f"CREATE INDEX vm_ix ON {table} USING calipers ({cols})")
                    ms = (time.time() - t0) * 1000
                    after = status(pid)
                    c.execute("DROP INDEX vm_ix")
                print(f"threads {workers + 1}  {table} ({cols}) n={n} d={d}: VmPeak {before['VmPeak']} -> {after['VmPeak']} MB "
                      f"(+{after['VmPeak'] - before['VmSize']}), VmHWM {before['VmHWM']} -> {after['VmHWM']} MB "
                      f"(+{after['VmHWM'] - before['VmRSS']}); {ms:.0f} ms", flush=True)
    finally:
        o.stop()
