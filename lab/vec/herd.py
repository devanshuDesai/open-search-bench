"""A pool that reconnects at once after a restart (round 23, A2): N backends, each with one exact search through
the calipers index, all released together right after `pg_ctl restart`. Reports each search's time and, from the
server log (log_min_messages = debug1 for the run), how many backends read the cache file whole and how many
waited for another's read.

    python -I lab/vec/herd.py            (PORT 28900, TABLE cohere_1m_s, N 64; the pg-fold cluster)

The table's other vector indexes are marked invalid for the run (as conns.py does) and valid again after it."""
import os, re, subprocess, sys, threading, time
from pathlib import Path
import psycopg
sys.path.insert(0, str(Path(__file__).resolve().parent))

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
T = os.environ.get("TABLE", "cohere_1m_s")
N = int(os.environ.get("N", "64"))
PG = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-fold")).expanduser().resolve()
BIN, DATA = PG / "18.7" / "bin", PG / "data-18"
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []


def text(x):
    """A name as str: pg-fold's databases are SQL_ASCII, so psycopg returns bytes."""
    return x.decode() if isinstance(x, (bytes, bytearray)) else x


def pg_ctl(*args):
    subprocess.run(AS + [str(BIN / "pg_ctl"), "-D", str(DATA), *args], check=True, stdout=subprocess.DEVNULL, pass_fds=())


def main():
    log_path = DATA / "server.log"
    with psycopg.connect(DSN, autocommit=True) as c:
        idx = [(text(a), text(b)) for a, b in c.execute("SELECT x.relname, a.amname FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                                                        "JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid = %s::regclass ORDER BY x.relname", (T,)).fetchall()]
        own = [r[0] for r in idx if r[1] == "calipers"][0]
        others = [r[0] for r in idx if r[0] != own and r[1] in ("calipers", "hnsw", "ivfflat", "vchordrq", "diskann")]
        qs = [text(r[0]) for r in c.execute(f"SELECT embedding::text FROM {T} ORDER BY id LIMIT %s OFFSET 1000", (N,)).fetchall()]
        typ = text(c.execute("SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = %s::regclass AND attname = 'embedding'", (T,)).fetchone()[0])
        flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
        c.execute(flip, (False, others))
        preload = text(c.execute("SELECT current_setting('calipers.preload', true)").fetchone()[0])
    try:
        sql = f"SELECT id FROM {T} ORDER BY embedding <=> %s::{typ} LIMIT 10"
        pg_ctl("-m", "fast", "-w", "stop")
        off = log_path.stat().st_size
        pg_ctl("-l", str(log_path), "-o", "-c max_connections=300 -c log_min_messages=debug1", "-w", "start")
        out, ready = [None] * N, threading.Barrier(N + 1)

        def one(i):
            try:
                with psycopg.connect(DSN, autocommit=True) as c:
                    c.execute("SET enable_seqscan = off")
                    ready.wait(timeout=120)
                    t0 = time.perf_counter()
                    rows = c.execute(sql, (qs[i],)).fetchall()
                    out[i] = (time.perf_counter() - t0, len(rows), None)
            except Exception as e:  # noqa: BLE001 (counted)
                out[i] = (None, 0, f"{type(e).__name__}: {str(e)[:80]}")
                try:
                    ready.abort()
                except threading.BrokenBarrierError:
                    pass

        ths = [threading.Thread(target=one, args=(i,)) for i in range(N)]
        for t in ths:
            t.start()
        ready.wait(timeout=120)
        t0 = time.perf_counter()
        for t in ths:
            t.join(timeout=600)
        wall = time.perf_counter() - t0
        with open(log_path, errors="replace") as f:
            f.seek(off)
            log = f.read()
        times = sorted(o[0] for o in out if o and o[0] is not None)
        errors = [o[2] for o in out if o and o[2]]
        q = lambda p: times[min(len(times) - 1, int(p * len(times)))] if times else float("nan")
        print(f"table {T}, index {own}, {N} backends at once after a restart (calipers.preload {preload}); library "
              f"{subprocess.run(['md5sum', str(BIN.parent / 'lib/postgresql/pg_calipers.so')], capture_output=True, text=True).stdout[:8]}")
        print(f"first search: median {q(0.5) * 1e3:.0f} ms, p90 {q(0.9) * 1e3:.0f} ms, most {times[-1] * 1e3 if times else float('nan'):.0f} ms; "
              f"all {N} done in {wall:.2f} s; errors {len(errors)} {errors[:2]}")
        print(f"log: read whole {log.count('read it whole and found it sound in ')}, waited for another {log.count('while this one waited')}, "
              f"gave up waiting {len(re.findall('reads it whole itself', log))}, mapped as noted before {log.count('this server found it sound before')}")
    finally:
        pg_ctl("-m", "fast", "-w", "stop")
        pg_ctl("-l", str(log_path), "-o", "-c max_connections=300", "-w", "start")
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = ANY(%s::regclass[])", (others,))
        pg_ctl("-m", "fast", "-w", "stop")


if __name__ == "__main__":
    main()
