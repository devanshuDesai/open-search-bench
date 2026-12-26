"""One extension under two names, side by side: pg_proven 0.4.0 and pg_calipers 0.5.0, whose code is the same but for the names.

Two clusters hold the same 200,000 Cohere rows (halfvec(768)). In the first half server 1 has pg_proven's index and server 2 has
pg_calipers'; in the second half they change places, so that what belongs to a copy falls on both names. The two indexes of a half are
built at the same time, one thread each, which gives equal lists. Then the two servers answer the same queries in turn, over PAIRS fresh
pairs of connections. CPU of each backend from schedstat. Prints calipers/proven by cell, with a 95% interval, and the build times.
usage: twinnames.py BIN     BIN is the bin directory of a Postgres that has both libraries; run as root (the servers run as vecbench)"""
import os, shutil, subprocess, sys, threading, time
sys.path.insert(0, '/home/user/open-search-bench/lab/vec')
from pathlib import Path
import numpy as np, psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector
from common import Dataset
B, V = Path(sys.argv[1]), Path("/root/vecbench")
PAIRS, ROUNDS, ROWS = 8, 6, 200_000
run = lambda *a: subprocess.run(["runuser", "-u", "vecbench", "--", *map(str, a)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, close_fds=True)
d = {1: V / "twin-1", 2: V / "twin-2"}
def con(k):
    c = psycopg.connect(f"host=localhost port={28980 + k} user=bench dbname=postgres", autocommit=True)
    try: register_vector(c)
    except psycopg.ProgrammingError: pass
    return c
start = lambda k: run(B / "pg_ctl", "-D", d[k], "-l", d[k] / "server.log", "-o", f"-p {28980 + k}", "-w", "-t", "120", "start")
stop = lambda k: subprocess.run(["runuser", "-u", "vecbench", "--", str(B / "pg_ctl"), "-D", str(d[k]), "-m", "fast", "-w", "stop"], capture_output=True)
cpu = lambda pid: int(open(f"/proc/{pid}/schedstat").read().split()[0]) / 1e3
Q = [HalfVector(q) for q in Dataset('cohere-1m').queries]
OPS = {"proven": "public", "calipers": "calipers"}
built = {"proven": [], "calipers": []}
def build(k, name):
    with con(k) as c:
        c.execute("DROP INDEX IF EXISTS t_ix"); c.execute("SET max_parallel_maintenance_workers = 0")
        t0 = time.time()
        c.execute(f"CREATE INDEX t_ix ON t USING {name} (embedding {OPS[name]}.halfvec_cosine_ops, (id % 200), (id % 2000))")
        built[name].append(time.time() - t0); c.execute("VACUUM ANALYZE t"); c.execute("CHECKPOINT")
for p in d.values():
    if p.exists(): sys.exit(f"{p} exists")
d[1].mkdir(mode=0o700); shutil.chown(d[1], "vecbench")
try:
    run(B / "initdb", "-D", d[1], "-U", "bench", "--no-sync")
    with open(d[1] / "postgresql.conf", "a") as f:
        f.write("listen_addresses = 'localhost'\nunix_socket_directories = ''\nshared_preload_libraries = 'pg_proven,pg_calipers'\nshared_buffers = 1GB\njit = off\nautovacuum = off\nmax_wal_size = 1GB\nwal_level = minimal\nmax_wal_senders = 0\nmaintenance_work_mem = 1GB\n")
    start(1)
    with con(1) as c:
        c.execute("CREATE EXTENSION vector; CREATE EXTENSION pg_proven; CREATE SCHEMA calipers; CREATE EXTENSION pg_calipers SCHEMA calipers; CREATE EXTENSION pg_prewarm"); register_vector(c)
        print("versions", c.execute("SELECT string_agg(extname || ' ' || extversion, ', ' ORDER BY extname) FROM pg_extension").fetchone()[0], flush=True)
        c.execute("CREATE TABLE t (id int, embedding halfvec(768))")
        base = np.memmap("/home/user/open-search-bench/data/vec/cohere-1m/base.f32", dtype=np.float32, mode="r", shape=(1_000_000, 768))
        with c.cursor().copy("COPY t FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.set_types(["int4", "halfvec"])
            for i in range(ROWS): cp.write_row((i, HalfVector(base[i])))
        c.execute("VACUUM ANALYZE t"); c.execute("CHECKPOINT")
    stop(1); subprocess.run(["cp", "-a", str(d[1]), str(d[2])], check=True)
    for k in (1, 2): start(k)
    cells = {"1 in 2,000, exact": ("WHERE id %% 2000 = 7", 1, 50), "1 in 200, exact": ("WHERE id %% 200 = 7", 1, 50), "all rows, recall 0.95": ("", 0.95, 50), "all rows, recall 0.99": ("", 0.99, 50), "all rows, exact": ("", 1, 10)}
    logs, us, same, asked = {n: [] for n in cells}, {n: [] for n in cells}, 0, 0
    for half, names in enumerate(({1: "proven", 2: "calipers"}, {1: "calipers", 2: "proven"})):
        ts = [threading.Thread(target=build, args=(k, names[k])) for k in (1, 2)]
        [t.start() for t in ts]; [t.join() for t in ts]
        for k in (1, 2):
            with con(k) as c:
                c.execute("SELECT pg_prewarm('t'), pg_prewarm('t_ix')"); c.execute(f"SELECT {OPS[names[k]]}.{names[k]}_prewarm('t_ix'::regclass::oid)")
        for p in range(PAIRS):
            cs = {k: con(k) for k in ((1, 2) if p % 2 == 0 else (2, 1))}
            for n, (where, recall, turn) in cells.items():
                sql, tot = f"SELECT id FROM t {where} ORDER BY embedding <=> %s LIMIT 10", {"proven": 0.0, "calipers": 0.0}
                for k, c in cs.items():
                    c.execute(f"SET enable_seqscan = off; SET enable_bitmapscan = off; SET {names[k]}.recall = {recall}")
                    if p == 0: assert "t_ix" in str(c.execute("EXPLAIN " + sql, (Q[0],)).fetchall())
                    for q in Q[:10]: c.execute(sql, (q,), binary=True, prepare=True).fetchall()
                for r in range(ROUNDS):
                    qs = [Q[(p * 997 + r * turn + i) % len(Q)] for i in range(turn)]; got = {}
                    for k in ((1, 2) if r % 2 == 0 else (2, 1)):
                        t0 = cpu(cs[k].info.backend_pid)
                        got[k] = [cs[k].execute(sql, (q,), binary=True, prepare=True).fetchall() for q in qs]
                        tot[names[k]] += cpu(cs[k].info.backend_pid) - t0
                    same += sum(x == y for x, y in zip(got[1], got[2])); asked += turn
                logs[n].append(np.log(tot["calipers"] / tot["proven"])); us[n].append([tot[x] / ROUNDS / turn for x in ("proven", "calipers")])
            for c in cs.values(): c.close()
    for n in cells:
        x = np.array(logs[n]); h = 2.131 * x.std(ddof=1) / 4  # (16 pairs)
        a, b = np.median(np.array(us[n]), axis=0)
        print(f"{n}: proven {a:.0f} us, calipers {b:.0f} us, ratio {np.exp(x.mean()):.3f} ({np.exp(x.mean() - h):.3f} to {np.exp(x.mean() + h):.3f})", flush=True)
    print(f"same answers {same} of {asked}; build s {({k: [round(s, 1) for s in v] for k, v in built.items()})}")
finally:
    for k in (1, 2): stop(k); shutil.rmtree(d[k], ignore_errors=True)
