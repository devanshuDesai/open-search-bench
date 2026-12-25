"""Round 26 A1: does a failed allocation in pg_calipers end one session with an ERROR, or crash the server?

A scratch cluster (once-oom, port 28991) is loaded without a limit, then restarted under `prlimit --as=L` for each
L given (in MB). At each L: a second session holds an open transaction; the first runs SELECT 1, a B-tree build, and
then each case. After each case: the client's error, whether the server log shows a crash restart, and whether the
second session is still alive. Usage: oomrepro.py setup | run L1 L2 ... [--cases a,c,h] | drop
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import psycopg

BIN = Path(os.environ.get("ONCE_BIN", "/root/vecbench/pg-F/bin"))
DIR = Path("/root/vecbench/once-oom")
PORT = 28991
AS = ["runuser", "-u", "vecbench", "--"]


def sh(args, check=True):
    r = subprocess.run(AS + [str(a) for a in args], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{args}: {r.stdout}{r.stderr}")
    return r


def conn(autocommit=True):
    return psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=autocommit)


def log():
    p = DIR / "server.log"
    return p.read_text(errors="replace") if p.exists() else ""


def start(limit_mb=None):
    pre = ["prlimit", f"--as={limit_mb << 20}"] if limit_mb else []
    sh(pre + [BIN / "pg_ctl", "-D", DIR, "-l", DIR / "server.log", "-w", "-t", "120", "start"])


def stop():
    sh([BIN / "pg_ctl", "-D", DIR, "-m", "fast", "-w", "stop"], check=False)


def setup():
    drop()
    DIR.mkdir(mode=0o700)
    subprocess.run(["chown", "vecbench", str(DIR)], check=True)
    sh([BIN / "initdb", "-D", DIR, "-U", "bench", "--no-sync"])
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = '{DIR}'\nshared_buffers = 128MB\n"
                "max_connections = 10\njit = off\nmax_wal_size = 2GB\nlog_line_prefix = '%m [%p] '\n")
    start()
    with conn() as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        c.execute("CREATE TABLE a (id int PRIMARY KEY, tenant int, embedding halfvec(768))")
        c.execute("INSERT INTO a SELECT i, i % 2000, (SELECT array_agg(random()::real) FROM generate_series(1, 768) "
                  "WHERE i > 0)::halfvec(768) FROM generate_series(1, 50000) i")
        c.execute("CREATE TABLE w (id int PRIMARY KEY, embedding vector(4096))")
        c.execute("INSERT INTO w SELECT i, (SELECT array_agg(random()::real) FROM generate_series(1, 4096) "
                  "WHERE i > 0)::vector(4096) FROM generate_series(1, 12000) i")
        c.execute("VACUUM ANALYZE")
    stop()
    print("set up", flush=True)


CASES = {
    "a": ("CREATE INDEX on 50,000 rows of halfvec(768)",
          ["CREATE INDEX a_ix ON a USING calipers (embedding halfvec_cosine_ops)"], ["DROP INDEX IF EXISTS a_ix"]),
    "f": ("CREATE INDEX on 50,000 rows of halfvec(768) with a tenant column",
          ["CREATE INDEX a_fx ON a USING calipers (embedding halfvec_cosine_ops, tenant)"], ["DROP INDEX IF EXISTS a_fx"]),
    "c": ("CREATE INDEX on 12,000 rows of vector(4096)",
          ["CREATE INDEX w_ix ON w USING calipers (embedding vector_cosine_ops)"], ["DROP INDEX IF EXISTS w_ix"]),
    "h": ("control: HNSW build, maintenance_work_mem 2GB",
          ["SET maintenance_work_mem = '2GB'", "SET max_parallel_maintenance_workers = 0",
           "CREATE INDEX a_hx ON a USING hnsw (embedding halfvec_cosine_ops)"], ["DROP INDEX IF EXISTS a_hx"]),
}


def run_at(limit, cases):
    start(limit)
    out = []
    try:
        with conn() as c:
            c.execute("SELECT 1")
            c.execute("CREATE INDEX IF NOT EXISTS a_bt ON a (tenant)")
            c.execute("DROP INDEX a_bt")
        for k in cases:
            name, sqls, cleanup = CASES[k]
            other = conn(autocommit=False)
            other.execute("SELECT txid_current()")
            before = len(log())
            err = "ok"
            t0 = time.time()
            try:
                with conn() as c:
                    for q in sqls:
                        c.execute(q)
            except Exception as e:
                err = f"{type(e).__name__}: {str(e).strip().splitlines()[0][:120]}"
            ms = (time.time() - t0) * 1000
            time.sleep(1.5)
            tail = log()[before:]
            crash = ("terminated by signal" in tail) or ("reinitializing" in tail)
            alloc = [l.split("] ", 1)[-1][:120] for l in tail.splitlines() if "memory allocation" in l or "signal" in l]
            try:
                other.execute("SELECT 1")
                other.rollback()
                alive = True
            except Exception:
                alive = False
            other.close()
            if crash:
                for _ in range(100):
                    try:
                        conn().close()
                        break
                    except Exception:
                        time.sleep(0.3)
            try:
                with conn() as c:
                    for q in cleanup:
                        c.execute(q)
            except Exception:
                pass
            out.append((limit, k, name, err, crash, alive, round(ms), alloc[:3]))
            print(f"L={limit} MB  {k}: {name}: {err}; crash restart {crash}; other session alive {alive}; {ms:.0f} ms; {alloc[:3]}", flush=True)
    except Exception as e:
        print(f"L={limit} MB: baseline failed: {type(e).__name__}: {str(e).strip()[:160]}", flush=True)
    finally:
        stop()
    return out


def drop():
    if DIR.exists():
        stop()
        subprocess.run(["rm", "-rf", str(DIR)], check=True)


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "setup":
        setup()
    elif mode == "drop":
        drop()
    else:
        args = sys.argv[2:]
        cases = "a,f,c,h"
        if "--cases" in args:
            i = args.index("--cases")
            cases = args[i + 1]
            del args[i:i + 2]
        for L in [int(x) for x in args]:
            run_at(L, cases.split(","))
