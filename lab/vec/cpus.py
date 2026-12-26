"""One index on x86 CPUs of different kinds: this machine's, and older ones made in two ways.
  avx2, sse        this CPU at full speed, with CPUID answered as if it had no AVX-512 (avx2: as Haswell) or no AVX, F16C and FMA either
                   (sse: as Nehalem); cpuid_mask.c does it. An instruction that the code uses without asking for it still runs.
  Haswell, ...     a CPU that qemu emulates in user mode (the whole server runs in it): there such an instruction fails. 10 to 100 times slower.

pg_calipers' kernel and pgvector pick their code by what the CPU has, when they run. The checks:
  1. an index built on this CPU: its cache file is removed and a server on each other CPU makes it again. With AVX2 and FMA the bytes must
     be the build's; without FMA the number of bytes that differ is printed. Exact searches must give the rows and distances of a
     sequential scan on the same CPU, and the rows found on this CPU (two rows may change places where their distances differ by less
     than pgvector's own rounding: it computes them with other code without F16C and FMA). For approximate searches (recall 0.95) the
     script counts the answers with the same rows;
  2. an index built on each other CPU: this CPU makes its cache again, with the same checks;
  3. a standby of each kind behind a primary on this CPU, after inserts, deletes, a VACUUM and a fold: with the cache it has, and with one it
     makes there. With a mask the standby runs all the time; with qemu it follows on this CPU and answers there.
qemu's user mode crashes Postgres now and then (signal 11), also with no pg_calipers: the startup process in a stream of WAL, and a backend
in about 1 of 100 to 200 sequential scans. A run that ends with a lost connection says nothing; the masks do not have this fault.
Vectors are cut to DIMS (256) dimensions, and there are ROWS (6,000) of them; a mask also takes ROWS=50000 DIMS=768.
usage: [ROWS= DIMS= DIR= PORT=] cpus.py BIN [CPU ...]     BIN's pgvector must run on those CPUs (a library built with -march=native does not); run as root"""
import os, shutil, subprocess, sys, time
sys.path.insert(0, '/home/user/open-search-bench/lab/vec')
from pathlib import Path
import numpy as np, psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector
from common import Dataset
B, CPUS = Path(sys.argv[1]), sys.argv[2:] or ["avx2", "sse"]
MASKS, NO_FMA, PORT = ("avx2", "sse"), ("sse", "Nehalem"), int(os.environ.get("PORT", "28986"))
V, N, DIM = Path(os.environ.get("DIR", "/root/vecbench/cpus")), int(os.environ.get("ROWS", "6000")), int(os.environ.get("DIMS", "256"))
AS, fails = ["runuser", "-u", "vecbench", "--"], 0
run = lambda *a: subprocess.run([*AS, *map(str, a)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, close_fds=True)
base = np.memmap("/home/user/open-search-bench/data/vec/cohere-1m/base.f32", dtype=np.float32, mode="r", shape=(1_000_000, 768))
Q = [HalfVector(q[:DIM]) for q in Dataset('cohere-1m').queries[:30]]
def ok(good, what):
    global fails
    fails += not good; print("PASS" if good else "FAIL", what, flush=True)
def con(port, **k): return psycopg.connect(f"host=localhost port={port} user=bench dbname=postgres", autocommit=True, prepare_threshold=None, **k)
class Server:
    def __init__(self, name, port): self.d, self.port, self.p = V / name, port, None
    def init(self):
        self.d.mkdir(mode=0o700); shutil.chown(self.d, "vecbench"); run(B / "initdb", "-D", self.d, "-U", "bench", "--no-sync")
        open(self.d / "postgresql.conf", "a").write(f"listen_addresses = 'localhost'\nunix_socket_directories = ''\nshared_preload_libraries = 'pg_calipers'\nshared_buffers = 256MB\nmaintenance_work_mem = 256MB\nautovacuum = off\njit = off\nfsync = off\nmax_wal_size = 1GB\nwal_keep_size = 512MB\nhot_standby_feedback = on\ncalipers.rebuild_wait = -1\n")
        return self
    def start(self, cpu=None):
        how = ["env", f"CPU_AS={cpu}", f"LD_PRELOAD={V}/cpuid_mask.so"] if cpu in MASKS else ["qemu-x86_64-static", "-cpu", cpu] if cpu else []
        self.p = subprocess.Popen([*AS, *how, str(B / "postgres"), "-D", str(self.d), "-p", str(self.port)], stdout=open(self.d / "server.log", "a"), stderr=subprocess.STDOUT, close_fds=True)
        for _ in range(600):
            try: con(self.port, connect_timeout=5).close(); return self
            except psycopg.OperationalError:
                if self.p.poll() is not None: raise SystemExit(open(self.d / "server.log").read()[-1500:])
                time.sleep(0.2)
        raise SystemExit("no start")
    def stop(self):
        if self.p and self.p.poll() is None: run(B / "pg_ctl", "-D", self.d, "-m", "fast", "-w", "-t", "120", "stop"); self.p.wait()
    def cache(self): return sorted(f for f in (self.d / "pg_calipers").rglob("*") if f.suffix == ".seg" and not f.name.startswith("pgsql_tmp"))
read = lambda fs: [f.read_bytes() for f in fs]
def load(c, a, b):
    with c.cursor().copy("COPY t FROM STDIN WITH (FORMAT BINARY)") as cp:
        cp.set_types(["int4", "int4", "halfvec"])
        for i in range(a, b): cp.write_row((i, i % 50, HalfVector(base[i, :DIM])))
def wait(s):  # a first search starts the rebuild of a missing cache; the next searches read the table until it is there
    with con(s.port) as c:
        register_vector(c); c.execute("SET enable_seqscan = off"); c.execute("SELECT id FROM t ORDER BY embedding <=> %s LIMIT 1", (Q[0],))
    for _ in range(1200):
        if s.cache(): time.sleep(0.5); return
        time.sleep(0.25)
    raise SystemExit("no cache after 300 s")
CELLS = ((1, ""), (0.95, ""), (1, "WHERE g = 7"), (0.95, "WHERE g = 7"))
SQL = "SELECT id, embedding <=> %s FROM t {} ORDER BY embedding <=> %s LIMIT 20"
def answers(port):  # by cell: the index's rows and distances; for the exact cells also the sequential scan's
    out, true = [], []
    with con(port) as c:
        register_vector(c)
        for recall, where in CELLS:
            c.execute(f"SET calipers.recall = {recall}; SET enable_seqscan = off; SET enable_bitmapscan = off; SET enable_indexscan = on")
            assert "t_ix" in str(c.execute("EXPLAIN " + SQL.format(where), (Q[0], Q[0])).fetchall())
            out.append([c.execute(SQL.format(where), (q, q), binary=True).fetchall() for q in Q])
            if recall == 1:
                c.execute("SET enable_seqscan = on; SET enable_indexscan = off")
                true.append([c.execute(SQL.format(where), (q, q), binary=True).fetchall() for q in Q])
    return out, true
def judge(got, here, tag):
    (g, own), (h, _) = got, here
    ok([g[0], g[2]] == own, f"{tag}: exact answers are the sequential scan's there, rows and distances")
    ids = lambda a: [r[0] for r in a]
    far = max((abs(x[1] - y[1]) for cell in zip(g, h) for a, b in zip(*cell) for x, y in zip(sorted(a), sorted(b)) if x[0] == y[0]), default=0)
    def near(a, b):  # the same distances place by place to within the rounding, so only rows as good as tied changed places (or the last left)
        return all(abs(x[1] - y[1]) <= 2 * far for x, y in zip(a, b))
    exact = [(a, b) for k in (0, 2) for a, b in zip(g[k], h[k])]; equal = sum(ids(a) == ids(b) for a, b in exact)
    ok(all(near(a, b) for a, b in exact), f"{tag}: exact: {equal} of {len(exact)} answers have this CPU's rows in order, the others change places of ties; largest difference of a distance {far:.1e}")
    rough = [(a, b) for k in (1, 3) for a, b in zip(g[k], h[k])]; same = sum(set(ids(a)) == set(ids(b)) for a, b in rough)
    ok(same >= 0.95 * len(rough), f"{tag}: approximate: {same} of {len(rough)} answers have this CPU's rows")
def bytes_as(new, want, cpu, tag):  # lists of bytes, one a file
    n = -1 if [*map(len, new)] != [*map(len, want)] else sum(int((np.frombuffer(a, np.uint8) != np.frombuffer(b, np.uint8)).sum()) for a, b in zip(new, want))
    ok(n == 0 or cpu in NO_FMA and 0 < n < N, f"{tag}: the cache made again has {'the build' + chr(39) + 's bytes' if n == 0 else f'{n} bytes that differ from the build' + chr(39) + 's'} (of {sum(map(len, want)):,})")
def build(port):
    with con(port) as c:
        for q in ("SET max_parallel_maintenance_workers = 1", "CREATE INDEX t_ix ON t USING calipers (embedding halfvec_cosine_ops, g)", "VACUUM ANALYZE t", "CHECKPOINT"): c.execute(q)
if V.exists(): sys.exit(f"{V} exists")
V.mkdir(mode=0o711); live = []
if set(CPUS) & set(MASKS): subprocess.run(["gcc", "-O2", "-shared", "-fPIC", "-o", V / "cpuid_mask.so", Path(__file__).with_name("cpuid_mask.c")], check=True)
try:
    s = Server("one", PORT).init(); live.append(s); s.start()
    with con(s.port) as c: c.execute(f"CREATE EXTENSION vector; CREATE EXTENSION pg_calipers; CREATE TABLE t (id int PRIMARY KEY, g int, embedding halfvec({DIM}))"); register_vector(c); load(c, 0, N)
    build(s.port); here = answers(s.port); files = s.cache(); want = read(files); s.stop()
    print(f"built on this CPU: {[(f.name, f.stat().st_size) for f in files]}", flush=True)
    judge(here, here, "this CPU")
    def again(cpu, want, here, tag, built=None):  # the cache made again on `cpu`, and its answers
        for f in s.cache(): f.unlink()
        t0 = time.time(); s.start(cpu); wait(s); took = time.time() - t0; got = answers(s.port); s.stop(); bytes_as(read(s.cache()), want, cpu or built, tag)
        judge(got, here, f"{tag} (the cache took {took:.0f} s)")
    for cpu in CPUS: again(cpu, want, here, f"built here, made again on {cpu}")
    for cpu in CPUS:
        s.start(cpu)
        with con(s.port) as c: c.execute("DROP INDEX t_ix")
        t0 = time.time(); build(s.port); took = time.time() - t0; there = answers(s.port); s.stop(); w = read(s.cache())
        judge(there, here, f"built on {cpu} ({took:.0f} s)")
        again(None, w, there, f"built on {cpu}, made again here", cpu)
    s.start()
    with con(s.port) as c: c.execute("REINDEX INDEX t_ix"); c.execute("CHECKPOINT")
    kinds = [(None, [c for c in CPUS if c not in MASKS])] + [(c, [c]) for c in CPUS if c in MASKS]  # (what the standby runs on as it follows, what it answers on)
    behind = []
    for k, (on, cpus) in enumerate(kinds):
        if not cpus: continue
        r = Server(f"standby{k}", PORT + 1 + k); r.d.mkdir(mode=0o700); shutil.chown(r.d, "vecbench"); behind.append((r, on, cpus)); live.append(r)
        run(B / "pg_basebackup", "-h", "localhost", "-p", s.port, "-U", "bench", "-D", r.d, "-R", "-c", "fast", "-X", "stream"); r.start(on); answers(r.port)
    def step(tag):
        with con(s.port) as c: lsn = c.execute("SELECT pg_current_wal_lsn()").fetchone()[0]; c.execute("CHECKPOINT")
        p = answers(s.port); judge(p, p, f"primary, {tag}")
        for r, on, cpus in behind:
            with con(r.port) as c:
                while not c.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)).fetchone()[0]: time.sleep(0.2)
                c.execute("CHECKPOINT")
            g = answers(r.port)
            if on: judge(g, p, f"standby on {on} that followed, {tag}")
            r.stop()
            for cpu in cpus:
                for how in ("its own cache", "a cache made there"):
                    if how != "its own cache":
                        for f in r.cache(): f.unlink()
                    r.start(cpu); wait(r); g = answers(r.port); r.stop(); judge(g, p, f"standby on {cpu}, started with {how}, {tag}")
            r.start(on)
    with con(s.port) as c: register_vector(c); load(c, N, N + 3000); c.execute("DELETE FROM t WHERE id % 11 = 0")
    step("after 3,000 inserts and a delete of 1 row in 11")
    with con(s.port) as c: c.execute("VACUUM t"); c.execute("SELECT calipers_fold('t_ix'::regclass)")
    step("after a VACUUM and a fold")
    logs = "".join(open(x.d / "server.log").read() for x in live)
    ok(not any(w in logs for w in ("PANIC", "was terminated by signal", "corrupt", "damaged")), "no crash and no damaged file in the servers' logs")
finally:
    for x in live:
        try: x.stop()
        except Exception as e: print("stop:", e)
        shutil.copy(x.d / "server.log", f"/tmp/cpus-{x.d.name}.log")
    shutil.rmtree(V, ignore_errors=True)
print("fails:", fails)
