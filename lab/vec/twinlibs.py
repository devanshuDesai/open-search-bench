"""Two libraries side by side, default options: one cluster with 200,000 Cohere rows (halfvec(768)) and a calipers index
is built under library A (once-pgprev, the session build) and copied; then server 1 runs one library and server 2 the
other, query by query in turn, over PAIRS fresh pairs of connections; then the libraries are swapped, so that what
belongs to a copy (its place in memory) falls on both. CPU of each backend from schedstat. Prints B/A by cell.
usage: twinlibs.py DIR (the Postgres under /root/vecbench that holds library B)"""
import os, shutil, subprocess, sys, time
sys.path.insert(0, '/home/user/open-search-bench/lab/vec')
from pathlib import Path
import numpy as np, psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector
from common import Dataset
V = Path("/root/vecbench"); A, B = V / "once-pgprev/bin", V / sys.argv[1] / "bin"
PAIRS, TURN, ROUNDS = 8, 50, 6
AS = ["runuser", "-u", "vecbench", "--"]
run = lambda *a: subprocess.run([*AS, *map(str, a)], check=True, capture_output=True, text=True)
d = {1: V / "twin-1", 2: V / "twin-2"}
def start(k, b): run(b / "pg_ctl", "-D", d[k], "-l", d[k] / "server.log", "-o", f"-p {28980 + k}", "-w", "-t", "120", "start")
def stop(k): subprocess.run([*AS, str(A / "pg_ctl"), "-D", str(d[k]), "-m", "fast", "-w", "stop"], capture_output=True)
def con(k):
    c = psycopg.connect(f"host=localhost port={28980 + k} user=bench dbname=postgres", autocommit=True)
    try: register_vector(c)
    except psycopg.ProgrammingError: pass
    return c
cpu = lambda pid: int(open(f"/proc/{pid}/schedstat").read().split()[0]) / 1e3
co = Dataset('cohere-1m'); Q = [HalfVector(q) for q in co.queries]
for p in d.values(): shutil.rmtree(p, ignore_errors=True); p.mkdir(mode=0o700); shutil.chown(p, "vecbench")
try:
    run(A / "initdb", "-D", d[1], "-U", "bench", "--no-sync")
    with open(d[1] / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nunix_socket_directories = ''\nshared_buffers = 1GB\njit = off\nautovacuum = off\nmax_wal_size = 1GB\nwal_level = minimal\nmax_wal_senders = 0\nmaintenance_work_mem = 1GB\n")
    start(1, A)
    with con(1) as c:
        c.execute("CREATE EXTENSION vector"); c.execute("CREATE EXTENSION pg_calipers"); c.execute("CREATE EXTENSION pg_prewarm"); register_vector(c)
        c.execute("CREATE TABLE t (id int, embedding halfvec(768))")
        base = np.memmap("/home/user/open-search-bench/data/vec/cohere-1m/base.f32", dtype=np.float32, mode="r", shape=(1_000_000, 768))
        with c.cursor().copy("COPY t FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.set_types(["int4", "halfvec"])
            for i in range(200_000): cp.write_row((i, HalfVector(base[i])))
        c.execute("CREATE INDEX t_ix ON t USING calipers (embedding halfvec_cosine_ops, (id % 200), (id % 2000))"); c.execute("VACUUM ANALYZE t"); c.execute("CHECKPOINT")
    stop(1); d[2].rmdir(); subprocess.run(["cp", "-a", str(d[1]), str(d[2])], check=True)
    cells = {"1/2000": ("WHERE id %% 2000 = 7", 1), "1/200": ("WHERE id %% 200 = 7", 1), "r0.99": ("", 0.99), "all": ("", 1)}
    logs, us, same, asked = {n: [] for n in cells}, {n: [] for n in cells}, 0, 0
    for half, libs in enumerate(((A, B), (B, A))):
        for k in (1, 2): start(k, libs[k - 1])
        for k in (1, 2):
            with con(k) as c: c.execute("SELECT pg_prewarm('t'), pg_prewarm('t_ix')"); c.execute("SELECT calipers_prewarm('t_ix'::regclass::oid)")
        for p in range(PAIRS):
            cs = {k: con(k) for k in ((1, 2) if p % 2 == 0 else (2, 1))}
            for n, (where, recall) in cells.items():
                turn = TURN if where else 10
                sql = f"SELECT id FROM t {where} ORDER BY embedding <=> %s LIMIT 10"
                tot = {1: 0.0, 2: 0.0}
                for k, c in cs.items():
                    c.execute("SET enable_seqscan = off"); c.execute("SET enable_bitmapscan = off"); c.execute(f"SET calipers.recall = {recall}")
                    for q in Q[:10]: c.execute(sql, (q,), binary=True, prepare=True).fetchall()
                for r in range(ROUNDS):
                    qs = [Q[(p * 997 + r * turn + i) % len(Q)] for i in range(turn)]; got = {}
                    for k in ((1, 2) if r % 2 == 0 else (2, 1)):
                        t0 = cpu(cs[k].info.backend_pid)
                        got[k] = [cs[k].execute(sql, (q,), binary=True, prepare=True).fetchall() for q in qs]
                        tot[k] += cpu(cs[k].info.backend_pid) - t0
                    same += sum(x == y for x, y in zip(got[1], got[2])); asked += turn
                a, b = (tot[1], tot[2]) if half == 0 else (tot[2], tot[1])
                logs[n].append(np.log(b / a)); us[n].append((a / ROUNDS / turn, b / ROUNDS / turn))
            for c in cs.values(): c.close()
        for k in (1, 2): stop(k)
    for n in cells:
        x = np.array(logs[n]); h = 2.131 * x.std(ddof=1) / 4  # (16 pairs)
        a, b = np.median(np.array(us[n]), axis=0)
        print(f"twin\t{sys.argv[1]}\t{n}\tpairs={len(x)}\tA_us={a:.1f}\tB_us={b:.1f}\tratio={np.exp(x.mean()):.4f}\tci_lo={np.exp(x.mean() - h):.4f}\tci_hi={np.exp(x.mean() + h):.4f}", flush=True)
    print(f"same answers {same} of {asked}")
finally:
    for k in (1, 2): stop(k); shutil.rmtree(d[k], ignore_errors=True)
