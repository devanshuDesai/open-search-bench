"""Writes into every partition, a restore with no caches, 64 connections, and parallel queries, on P95's partitions.

A review's objection: "We partition by month or tenant: hundreds of caches, folds and rebuild workers. Test, on
P95's 100 partitions: writes into every partition, so folds run at the same time; a restore with no caches, under
load, at max_worker_processes 8: time until every partition uses its index; memory and mappings per backend at 64
connections; DSM errors with parallel queries."

The table is P95's (lab/vec/partitions.py): Cohere 1M as halfvec(768), PARTITION BY LIST (tenant), the tenant being
the row's id mod 100, so 10,000 rows a partition, and one calipers index made on the partitioned table, so each
partition has its own, with calipers's defaults. One thing is added: a btree on id, so that the writers' deletes find
their rows without reading the partition.

One throwaway cluster of $VECBENCH_PG (Postgres 18.7, default /root/vecbench/pg-sb) runs as the OS user vecbench on
127.0.0.1:28940, with no Unix socket, under /root/vecbench/partw. Settings: max_worker_processes 8 (and 8 parallel
workers), max_connections 100, shared_buffers 1GB, fsync on, autovacuum at its defaults with every run logged, and
calipers.reindex_growth 2 (the default is 4), so that writes of one build's worth of rows have the partitions rebuilt
by REINDEX CONCURRENTLY while the test runs. The cluster is stopped and its data directory removed at the end, also
on an error. The server log stays at /root/vecbench/partw/server.log.

Phases, one log row each (experiment `partwrites`):
1. writes. 8 writers each insert 50 rows a transaction (a binary COPY) into a random partition, and delete 50 rows of
   that partition by id, for 600 s or until they have inserted as many rows as the table had. 4 readers meanwhile run
   `ORDER BY embedding <=> q LIMIT 10` on the parent table: half across all tenants, half in one tenant. A sampler
   reads pg_stat_activity every 0.25 s (fold, rebuild, reindex, parallel and autovacuum workers at once) and each
   partition index's calipers_index_info every 2 s: a step of its fold number counts as folds, a new build as a
   reindex. Logged: write and query p50 and p99, rows a second, errors by kind (from the clients and from the server
   log), folds, and the most fold workers at once. With the writers stopped, it waits until no fold or reindex
   worker runs (up to 300 s), then checks 10 queries: the index plan's ten distances against a sequential scan's,
   in one REPEATABLE READ snapshot, and the plan must scan every partition it reads by its calipers index.
2. restore. The server is stopped, every cache file removed, and the server started. At once 4 readers send 2
   queries a second each (as in phase 1, with statement_timeout 2 s). A sampler reads each partition index's
   idx_scan every 0.5 s. Logged: seconds until every partition's index has been scanned since the start, reader
   p50 and p99 and timeouts until then, the most rebuild workers at once, and the server log's rebuild lines
   (failures for want of a worker slot among them).
3. conns. 64 connections each run 3 queries across all tenants, then stay open while each backend's /proc/PID/status,
   smaps_rollup and maps are read: RSS, its anonymous part (the backend's own memory), PSS, page tables, and the
   cache files mapped. Logged: mean and largest per backend, the sums, and four backends in full.
4. parallel. Twice: the server is restarted (so pg_calipers makes its shared tables in the DSM registry again), with
   3 partitions' caches removed. At once 16 clients run parallel queries on another table (a parallel hash join and
   a parallel aggregate, max_parallel_workers_per_gather 4, parallel_setup_cost and parallel_tuple_cost 0), while 4
   clients each run one query across all tenants in one fresh connection after another, and one inserts into
   partition 0 until a fold starts. 60 s a round. Logged: errors by kind, the most DSM segments mapped at once
   (/dev/shm/PostgreSQL.* in the server's processes' maps) against the slots Postgres has (64, plus 5 for each
   backend slot), and the parallel workers launched of those planned.

Run as root (it takes the CPU for about 40 minutes; queue it):
    /home/user/open-search-bench/.venv/bin/python -I lab/vec/partwrites.py

Knobs (environment): PARTW_PARTS (100), PARTW_ROWS (rows a partition, 10000), PARTW_SECONDS (600), PARTW_MAX_INSERT
(rows; default the table's rows), PARTW_WRITERS (8), PARTW_READERS (4), PARTW_BATCH (50), PARTW_DELETE (rows deleted
for each row inserted, 1), PARTW_GROWTH (2), PARTW_SETTLE (300), PARTW_RATE (queries a second per reader in phase 2,
2), PARTW_RESTORE_MAX (900), PARTW_CONNS (64), PARTW_CONN_QUERIES (3), PARTW_P4_CLIENTS (16), PARTW_P4_SECONDS (60),
PARTW_P4_ROUNDS (2), PARTW_P4_DROP (3), PARTW_FILLER (rows of the other table, 1000000), PARTW_SB (1GB), PARTW_CONF
(more server settings, ";" between them), PARTW_PHASES (1234), PARTW_NQ (10), PARTW_MIN_FREE_GB (1.5: the writers
stop when the disk has less free), PARTW_LABEL (the build logged; default "library <md5 of pg_calipers.so>"),
VECBENCH_LOG (another log file, for a smoke test).
"""
import os, random, re, shutil, signal, subprocess, sys, threading, time
from collections import Counter, defaultdict, deque
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log

E = os.environ.get
PARTS, ROWS = int(E("PARTW_PARTS", "100")), int(E("PARTW_ROWS", "10000"))
TOTAL = PARTS * ROWS
SECONDS = float(E("PARTW_SECONDS", "600"))
MAX_INSERT = int(E("PARTW_MAX_INSERT", str(TOTAL)))
WRITERS, READERS, BATCH = int(E("PARTW_WRITERS", "8")), int(E("PARTW_READERS", "4")), int(E("PARTW_BATCH", "50"))
DELETE = float(E("PARTW_DELETE", "1"))
GROWTH = E("PARTW_GROWTH", "2")
SETTLE = float(E("PARTW_SETTLE", "300"))
RATE, RESTORE_MAX = float(E("PARTW_RATE", "2")), float(E("PARTW_RESTORE_MAX", "900"))
CONNS, CONN_QUERIES = int(E("PARTW_CONNS", "64")), int(E("PARTW_CONN_QUERIES", "3"))
P4_CLIENTS, P4_SECONDS = int(E("PARTW_P4_CLIENTS", "16")), float(E("PARTW_P4_SECONDS", "60"))
P4_ROUNDS, P4_DROP = int(E("PARTW_P4_ROUNDS", "2")), int(E("PARTW_P4_DROP", "3"))
FILLER = int(E("PARTW_FILLER", "1000000"))
SB, CONF, PHASES = E("PARTW_SB", "1GB"), E("PARTW_CONF", ""), E("PARTW_PHASES", "1234")
NQ = int(E("PARTW_NQ", "10"))
MIN_FREE = float(E("PARTW_MIN_FREE_GB", "1.5")) * 2**30

PGROOT = Path(E("VECBENCH_PG", "/root/vecbench/pg-sb")).expanduser().resolve()
BIN = PGROOT / "18.7" / "bin"
TOP = Path("/root/vecbench/partw")
DATA, SLOG = TOP / "data", TOP / "server.log"
PORT = 28940
DSN = f"host=127.0.0.1 port={PORT} user=bench dbname=postgres"
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
DS = f"cohere-1m-{PARTS}x{ROWS // 1000}k" if ROWS % 1000 == 0 else f"cohere-1m-{PARTS}x{ROWS}"
NEWBASE = 10**9  # (ids of inserted rows: above every id of the dataset)

ALL = "SELECT id FROM parts ORDER BY embedding <=> '{q}' LIMIT 10"
ONE = "SELECT id FROM parts WHERE tenant = {t} ORDER BY embedding <=> '{q}' LIMIT 10"
IDXNAME = r"^parts_[0-9]+_embedding_idx$"
INFO = ("SELECT x.indrelid::regclass::text, p.generation, p.fold FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
        f"CROSS JOIN LATERAL calipers_index_info(x.indexrelid) p WHERE x.indisvalid AND i.relname ~ '{IDXNAME}'")
IDX = f"SELECT relname, idx_scan FROM pg_stat_user_indexes WHERE indexrelname ~ '{IDXNAME}'"
WATCH = ("calipers fold", "calipers rebuild", "calipers reindex", "parallel worker", "autovacuum worker")
PAR_SET = ("SET max_parallel_workers_per_gather = 4", "SET parallel_setup_cost = 0", "SET parallel_tuple_cost = 0",
           "SET min_parallel_table_scan_size = 0")
PAR_Q = ("SELECT count(*), sum(a.k) FROM filler a JOIN filler b ON b.id = a.id WHERE b.id % 10 = 0",  # parallel hash join
         "SELECT count(*), max(pad) FROM filler WHERE pad LIKE '%ab%'")  # parallel aggregate

# Errors by kind, from a client's message or a server log line (first match wins).
KINDS = [
    ("worker_slot", r"could not register background|too many background workers|no background worker slot"),
    ("dsm", r"too many dynamic shared memory segments"),
    ("oom", r"out of memory|cannot allocate memory|could not resize shared memory|could not map"),
    ("timeout", r"statement timeout"),
    ("rebuilding", r"cache is being made again"),
    ("deadlock", r"deadlock detected"),
    ("disk", r"no space left|could not extend"),
    ("crash", r"terminated by signal|server closed the connection|terminating connection|was terminated"),
    ("connection", r"connection refused|connection failed|connection timeout|too many clients|the database system is"),
]


def kind_of(msg):
    for k, rx in KINDS:
        if re.search(rx, msg, re.I):
            return k
    first = (msg.strip().splitlines() or ["?"])[0]
    return "other:" + re.sub(r"[\s,:=]+", "_", re.sub(r"\d+", "N", first))[:60]


def counts(c):
    return ",".join(f"{k}:{v}" for k, v in sorted(c.items())) or "none"


def pct(xs, p):
    return f"{np.percentile(xs, p):.2f}" if len(xs) else "-"


def text(q):
    return "[" + ",".join(f"{x:.6g}" for x in q) + "]"


def label():
    if E("PARTW_LABEL") or E("RUN_LABEL"):
        return E("PARTW_LABEL") or E("RUN_LABEL")
    so = PGROOT / "18.7" / "lib" / "postgresql" / "pg_calipers.so"
    return "library " + subprocess.run(["md5sum", str(so)], capture_output=True, text=True).stdout[:8]


# ---------------------------------------------------------------- the cluster (as ops.py)

def pg(*args, check=True):
    """A Postgres binary, as the server's user when root."""
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True,
                       cwd=str(TOP) if TOP.exists() else "/")
    if check and r.returncode:
        raise RuntimeError(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def running():
    return (DATA / "postmaster.pid").exists() and pg("pg_ctl", "-D", DATA, "status", check=False).returncode == 0


def start():
    pg("pg_ctl", "-D", DATA, "-l", SLOG, "-w", "-t", "600", "start")


def stop(mode="fast"):
    if running():
        pg("pg_ctl", "-D", DATA, "-m", mode, "-w", "-t", "600", "stop", check=False)


def init():
    if DATA.exists():
        stop("immediate")
        shutil.rmtree(DATA)
    TOP.mkdir(parents=True, exist_ok=True)
    if AS:
        shutil.chown(TOP, "vecbench", "vecbench")
    SLOG.unlink(missing_ok=True)
    pg("initdb", "-D", DATA, "-U", "bench", "-E", "UTF8", "--locale=C", "--no-sync")
    extra = "".join(s.strip() + "\n" for s in CONF.split(";") if s.strip())
    with open(DATA / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = '127.0.0.1'\nport = {PORT}\nunix_socket_directories = ''\nmax_connections = 100\n"
                f"shared_buffers = {SB}\nmaintenance_work_mem = 512MB\nmax_worker_processes = 8\nmax_parallel_workers = 8\n"
                "fsync = on\njit = off\nmax_wal_size = 1GB\nlog_line_prefix = '%m [%p] %b '\n"
                f"log_autovacuum_min_duration = 0\ncalipers.reindex_growth = {GROWTH}\n{extra}")
    start()
    with connect() as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")


def teardown():
    try:
        stop("fast")
        stop("immediate")
    finally:
        shutil.rmtree(DATA, ignore_errors=True)


def connect(autocommit=True, timeout_ms=None):
    """(no automatic prepares: a prepared statement's generic plan would not follow the session's settings)"""
    kw = {"options": f"-c statement_timeout={int(timeout_ms)}"} if timeout_ms is not None else {}
    return psycopg.connect(DSN, autocommit=autocommit, prepare_threshold=None, connect_timeout=30, **kw)


def postmaster_pid():
    try:
        return int((DATA / "postmaster.pid").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def cache_roots(c):
    """The directories that hold this cluster's cache files: calipers.cache_dir's own subdirectory, then $PGDATA/pg_calipers."""
    c.execute("LOAD 'pg_calipers'")
    roots = [DATA.resolve() / "pg_calipers"]
    d = c.execute("SELECT current_setting('calipers.cache_dir', true)").fetchone()[0]
    if d:  # (pg_calipers's cluster_name: the system identifier, and an FNV-1a hash of the data directory)
        sysid = int(c.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0]) & (2**64 - 1)
        h = 0xCBF29CE484222325
        for b in c.execute("SHOW data_directory").fetchone()[0].encode():
            h = ((h ^ b) * 0x100000001B3) & (2**64 - 1)
        roots.insert(0, Path(d) / f"{sysid:016x}-{h:016x}")
    return roots


def cache_files(roots, prefix=""):
    return [p for r in roots if r.exists() for p in r.rglob(prefix + "*") if p.is_file()]


def data_mb():
    r = subprocess.run(["du", "-sm", str(DATA)], capture_output=True, text=True)
    return int(r.stdout.split()[0]) if r.returncode == 0 and r.stdout else 0


def log_offset():
    return SLOG.stat().st_size if SLOG.exists() else 0


def scan_log(since):
    """The server log from byte `since`: errors by kind, and pg_calipers's lines about workers. (counts, longest
    run of rebuild failures, first line of each kind)"""
    out, first, streak = Counter(), {}, 0
    if not SLOG.exists():
        return out, streak, first
    with open(SLOG, errors="replace") as f:
        f.seek(since)
        for l in f:
            k = None
            m = re.search(r"\b(ERROR|FATAL|PANIC):\s+(.*)", l)
            if m:
                k = f"{m[1].lower()}:{kind_of(m[2])}"
            elif "WARNING:" in l:
                k = "warning"
            elif "no background worker slot" in l:
                k = "rebuild_no_slot"
            elif "from the table failed" in l:
                k = "rebuild_failed"
            elif re.search(r"made the cache of index \d+ again from the table", l):
                k = "rebuilt_from_table"
            elif "rebuilt it with REINDEX CONCURRENTLY" in l:
                k = "reindexed"
            elif "is tried again in" in l or "was not rebuilt; a fold" in l:
                k = "reindex_failed"
            elif re.search(r"automatic vacuum of table \"[^\"]*\.parts_\d+\"", l):
                k = "autovacuum"
            elif "terminated by signal" in l:
                k = "crash"
            if k:
                out[k] += 1
                first.setdefault(k, l.strip()[:300])
            s = re.search(r"from the table failed \((\d+) in a row\)", l)
            if s:
                streak = max(streak, int(s[1]))
    return out, streak, first


def par_workers(c):
    """(parallel workers planned, launched) in this database so far (Postgres 18's pg_stat_database)."""
    try:
        c.execute("SELECT pg_stat_clear_snapshot()")
        return c.execute("SELECT parallel_workers_to_launch, parallel_workers_launched FROM pg_stat_database "
                         "WHERE datname = current_database()").fetchone()
    except psycopg.Error:
        return (0, 0)


def dsm_mapped(pids):
    """Distinct dynamic shared memory segments (/dev/shm/PostgreSQL.N) mapped by these processes."""
    names = set()
    for pid in pids:
        try:
            with open(f"/proc/{pid}/maps") as f:
                for l in f:
                    i = l.find("/dev/shm/PostgreSQL.")
                    if i >= 0:
                        names.add(l[i:].split()[0])
        except OSError:
            pass
    return len(names)


def proc_mem(pid, roots):
    """A backend's memory in kB (VmRSS, RssFile, RssShmem, VmPTE; Pss, Anonymous) and the cache files it maps:
    (kB by name, maps lines, distinct files)."""
    kb = {}
    with open(f"/proc/{pid}/status") as f:
        for l in f:
            k, _, v = l.partition(":")
            if k in ("VmRSS", "RssFile", "RssShmem", "VmPTE"):
                kb[k] = int(v.split()[0])
    with open(f"/proc/{pid}/smaps_rollup") as f:
        for l in f:
            k, _, v = l.partition(":")
            if k in ("Pss", "Anonymous"):
                kb[k] = int(v.split()[0])
    lines, files = 0, set()
    with open(f"/proc/{pid}/maps") as f:
        for l in f:
            if any(r in l for r in roots):
                lines += 1
                files.add(l.split(None, 5)[-1].strip())
    return kb, lines, len(files)


# ---------------------------------------------------------------- loading and writing

def rows_bytes(ids, tenants, vecs):
    """Binary COPY rows of (id int8, tenant int4, embedding halfvec)."""
    d = vecs.shape[1]
    row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i8"), ("l2", ">i4"), ("t", ">i4"), ("l3", ">i4"),
                    ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])
    buf = np.empty(len(ids), dtype=row)
    buf["n"], buf["l1"], buf["id"], buf["l2"], buf["t"], buf["l3"] = 3, 8, ids, 4, tenants, 4 + 2 * d
    buf["dim"], buf["z"], buf["v"] = d, 0, vecs
    return buf.tobytes()


def copy_rows(c, chunks):
    with c.cursor() as cur, cur.copy("COPY parts (id, tenant, embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
        cp.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        for ids, tenants, vecs in chunks:
            cp.write(rows_bytes(ids, tenants, vecs))
        cp.write(b"\xff\xff")


def setup(ds):
    """P95's table and index (partitions.py setup and index), and a btree on id. Returns (load s, build s)."""
    with connect() as c:
        c.execute(f"CREATE TABLE parts (id int8, tenant int, embedding halfvec({ds.d})) PARTITION BY LIST (tenant)")
        for p in range(PARTS):
            c.execute(f"CREATE TABLE parts_{p} PARTITION OF parts FOR VALUES IN ({p})")
        t0 = time.time()
        copy_rows(c, ((np.arange(s, min(TOTAL, s + 20_000)), np.arange(s, min(TOTAL, s + 20_000)) % PARTS,
                       np.asarray(ds.base[s : min(TOTAL, s + 20_000)])) for s in range(0, TOTAL, 20_000)))
        c.execute("VACUUM (ANALYZE) parts")
        c.execute("CREATE INDEX parts_id ON parts (id)")
        load = time.time() - t0
        c.execute("SET maintenance_work_mem = '512MB'")
        t0 = time.time()
        c.execute("CREATE INDEX parts_calipers ON parts USING calipers (embedding halfvec_cosine_ops)")
        build = time.time() - t0
        n = c.execute(f"SELECT count(*) FROM pg_class WHERE relname ~ '{IDXNAME}'").fetchone()[0]
        if n != PARTS:
            raise RuntimeError(f"{n} partition indexes named parts_N_embedding_idx, not {PARTS}")
    return load, build


def new_vectors(rng, pool, n):
    """Rows like the dataset's, none the same as another: one row of the pool plus a tenth of another."""
    a, b = rng.integers(len(pool), size=(2, n))
    return pool[a] + 0.1 * pool[b]


def writer(w, stop_evt, low_disk, tally, lock, pool, out):
    """Inserts BATCH rows into a random partition and deletes BATCH * DELETE rows of it, a transaction at a time:
    first the dataset's rows this writer owns (id mod WRITERS), then rows it inserted. out: (time, ms, error kind)."""
    rng = np.random.default_rng(100 + w)
    own, m, c = {}, 0, None
    while not stop_evt.is_set() and not low_disk.is_set():
        with lock:
            if tally["ins"] >= MAX_INSERT:
                break
            tally["ins"] += BATCH
        t = int(rng.integers(PARTS))
        if t not in own:
            own[t] = deque(int(t + PARTS * k) for k in rng.permutation(np.arange(w, ROWS, WRITERS)))
        q = own[t]
        dels = [q.popleft() for _ in range(min(int(round(BATCH * DELETE)), len(q)))]
        ids = NEWBASE + (m * WRITERS + w) * BATCH + np.arange(BATCH, dtype=np.int64)
        m += 1
        vecs = new_vectors(rng, pool, BATCH)
        t0 = time.perf_counter()
        try:
            if c is None or c.closed:
                c = connect(timeout_ms=60_000)
            with c.transaction():
                copy_rows(c, [(ids, np.full(BATCH, t), vecs)])
                gone = c.execute("DELETE FROM parts WHERE tenant = %s AND id = ANY(%s)", (t, dels)).rowcount if dels else 0
            out.append((time.time(), (time.perf_counter() - t0) * 1000, None))
            q.extend(ids.tolist())
            with lock:
                tally["del"] += gone
        except psycopg.Error as e:
            out.append((time.time(), (time.perf_counter() - t0) * 1000, kind_of(str(e))))
            q.extendleft(reversed(dels))
            with lock:
                tally["ins"] -= BATCH
            if c is None or c.closed:
                c = None
                stop_evt.wait(1)
    if c is not None:
        c.close()


def reader(r, stop_evt, qs, out, timeout_ms=30_000, rate=0.0):
    """Queries on the parent table, half across all tenants, half in one; one after another, or `rate` a second
    (a query whose time has passed by a second is skipped). out: (time, kind, ms, error kind)."""
    rng = random.Random(200 + r)
    c, nxt = None, time.time()
    while not stop_evt.is_set():
        if rate:
            if stop_evt.wait(max(0.0, nxt - time.time())):
                break
            nxt = max(nxt + 1 / rate, time.time() - 1)
        kind = "all" if rng.random() < 0.5 else "one"
        q = qs[rng.randrange(len(qs))]
        sql = ALL.format(q=q) if kind == "all" else ONE.format(t=rng.randrange(PARTS), q=q)
        t0, err = time.perf_counter(), None
        try:
            if c is None or c.closed:
                c = connect(timeout_ms=timeout_ms)
            c.execute(sql).fetchall()
        except psycopg.Error as e:
            err = kind_of(str(e))
            if c is None or c.closed:
                c = None
        out.append((time.time(), kind, (time.perf_counter() - t0) * 1000, err))
        if err and c is None:
            stop_evt.wait(0.5)
    if c is not None:
        c.close()


class Sampler(threading.Thread):
    """Every `every` s: the workers of each kind at once (pg_stat_activity), and the disk's free space; every
    `info_every` s the fold number and build of each partition index; with `idx_base`, when each partition index's
    idx_scan first passes it; every `dsm_every` s the DSM segments the server's processes map."""

    def __init__(self, every=0.25, info_every=0.0, idx_base=None, dsm_every=0.0):
        super().__init__(daemon=True)
        self.every, self.info_every, self.idx_base, self.dsm_every = every, info_every, idx_base, dsm_every
        self.stop_evt, self.low_disk = threading.Event(), threading.Event()
        self.most, self.pids = Counter(), defaultdict(set)
        self.last, self.folds, self.reindexes, self.folded, self.reindexed = {}, 0, 0, set(), set()
        self.used_at, self.dsm_most, self.free_min = {}, 0, float("inf")
        if info_every:
            with connect(timeout_ms=30_000) as c:
                self.info(c)

    def info(self, c):
        for part, gen, fold in c.execute(INFO).fetchall():
            old = self.last.get(part)
            if old and old[0] == gen and fold > old[1]:
                self.folds += fold - old[1]
                self.folded.add(part)
            elif old and old[0] != gen:  # (a new build: the folds since it, and those before it since the last look are lost)
                self.reindexes += 1
                self.folds += fold
                self.reindexed.add(part)
            self.last[part] = (gen, fold)

    def run(self):
        c, next_info, next_dsm = None, 0.0, 0.0
        while not self.stop_evt.is_set():
            now = time.time()
            try:
                if c is None or c.closed:
                    c = connect(timeout_ms=10_000)
                    c.execute("SET lock_timeout = '2s'")
                rows = c.execute("SELECT backend_type, pid FROM pg_stat_activity").fetchall()
                n = Counter(bt for bt, _ in rows)
                for bt in WATCH:
                    self.most[bt] = max(self.most[bt], n[bt])
                for bt, pid in rows:
                    if bt in WATCH:
                        self.pids[bt].add(pid)
                if self.dsm_every and now >= next_dsm:
                    self.dsm_most = max(self.dsm_most, dsm_mapped({pid for _, pid in rows} | {postmaster_pid()}))
                    next_dsm = now + self.dsm_every
                if self.idx_base is not None:
                    for part, scans in c.execute(IDX).fetchall():
                        if part not in self.used_at and scans > self.idx_base.get(part, 0):
                            self.used_at[part] = now
                if self.info_every and now >= next_info:
                    next_info = now + self.info_every
                    self.info(c)
            except psycopg.Error:
                if c is not None and c.closed:
                    c = None
            free = shutil.disk_usage(TOP).free
            self.free_min = min(self.free_min, free)
            if free < MIN_FREE:
                self.low_disk.set()
            self.stop_evt.wait(self.every)
        if c is not None:
            c.close()

    def finish(self):
        self.stop_evt.set()
        self.join(60)
        return self


def busy_workers(kinds):
    try:
        with connect(timeout_ms=10_000) as c:
            return c.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = ANY(%s)", (list(kinds),)).fetchone()[0]
    except psycopg.Error:
        return 0


def exact_check(qs):
    """NQ queries (alternately across all tenants and in one), each in one REPEATABLE READ snapshot: the index side's
    ten distances against a sequential scan's. (checked, differing, plans not as they should be)"""
    checked = bad = plan_bad = 0
    with connect(autocommit=False, timeout_ms=600_000) as c:
        for i in range(NQ):
            q, one = qs[i], i % 2 == 1
            where = f"WHERE tenant = {(i * 37) % PARTS} " if one else ""
            sql = lambda side: f"/* {side} */ SELECT id, embedding <=> '{q}' FROM parts {where}ORDER BY embedding <=> '{q}' LIMIT 10"
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            for s in ("enable_seqscan = off", "enable_indexscan = on", "enable_bitmapscan = off"):
                c.execute("SET LOCAL " + s)
            pi = [r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql("index"))]
            ri = c.execute(sql("index")).fetchall()
            for s in ("enable_seqscan = on", "enable_indexscan = off", "enable_bitmapscan = off", "max_parallel_workers_per_gather = 0"):
                c.execute("SET LOCAL " + s)
            ps = [r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql("seq"))]
            rs = c.execute(sql("seq")).fetchall()
            c.rollback()
            scans = sum(1 for l in pi if re.search(r"Index Scan using parts_\d+_embedding_idx", l))
            if scans != (1 if one else PARTS) or any("Disabled: true" in l for l in pi) or any("embedding_idx" in l for l in ps):
                plan_bad += 1
                continue
            checked += 1
            da, db = np.array([r[1] for r in ri]), np.array([r[1] for r in rs])
            if len(da) != len(db) or not np.allclose(da, db, atol=1e-6, rtol=0):
                bad += 1
    return checked, bad, plan_bad


def index_scans_now(q):
    """Partitions the planner reads by their calipers index in a query across all tenants, now."""
    with connect(timeout_ms=60_000) as c:
        return sum(1 for (l,) in c.execute("EXPLAIN (COSTS OFF) " + ALL.format(q=q)) if re.search(r"Index Scan using parts_\d+_embedding_idx", l))


# ---------------------------------------------------------------- phases

def phase_writes(qs, pool, lab, load, build):
    stop_evt, lock, tally = threading.Event(), threading.Lock(), {"ins": 0, "del": 0}
    wout, rout = [[] for _ in range(WRITERS)], [[] for _ in range(READERS)]
    off = log_offset()
    with connect() as c:
        pw0 = par_workers(c)
    smp = Sampler(every=0.25, info_every=2.0)
    smp.start()
    t0 = time.time()
    ws = [threading.Thread(target=writer, args=(w, stop_evt, smp.low_disk, tally, lock, pool, wout[w]), daemon=True) for w in range(WRITERS)]
    rs = [threading.Thread(target=reader, args=(r, stop_evt, qs, rout[r]), daemon=True) for r in range(READERS)]
    for t in ws + rs:
        t.start()
    while time.time() - t0 < SECONDS and any(t.is_alive() for t in ws) and not smp.low_disk.is_set():
        time.sleep(0.5)
    stop_evt.set()
    for t in ws + rs:
        t.join(180)
    secs = time.time() - t0
    # The folds and the reindex asked for by the last writes: until no such worker has run for 5 s.
    t1 = last_busy = time.time()
    while time.time() - t1 < SETTLE and time.time() - last_busy < 5:
        if busy_workers(("calipers fold", "calipers reindex")):
            last_busy = time.time()
        time.sleep(0.5)
    settle = last_busy - t1
    checked, bad, plan_bad = exact_check(qs)
    smp.finish()
    with connect() as c:
        pw = [b - a for a, b in zip(pw0, par_workers(c))]
    lg, streak, first = scan_log(off)
    wl = [x[1] for o in wout for x in o if x[2] is None]
    werr = Counter("w:" + x[2] for o in wout for x in o if x[2])
    rq = [x for o in rout for x in o]
    rerr = Counter("r:" + x[3] for x in rq if x[3])
    qa, q1 = [x[2] for x in rq if x[1] == "all" and not x[3]], [x[2] for x in rq if x[1] == "one" and not x[3]]
    log("partwrites", DS, engine="calipers", build=lab, phase="writes", parts=PARTS, rows_per=ROWS, seconds=f"{secs:.0f}",
        writers=WRITERS, readers=READERS, batch=BATCH, delete=DELETE, growth=GROWTH, load_s=f"{load:.1f}", build_s=f"{build:.1f}",
        inserted=tally["ins"], deleted=tally["del"], rows_s=f"{tally['ins'] / secs:.0f}", writes=len(wl),
        write_p50_ms=pct(wl, 50), write_p99_ms=pct(wl, 99), write_max_ms=f"{max(wl):.0f}" if wl else "-",
        q_all=len(qa), q_all_p50_ms=pct(qa, 50), q_all_p99_ms=pct(qa, 99), q_one=len(q1), q_one_p50_ms=pct(q1, 50), q_one_p99_ms=pct(q1, 99),
        folds=smp.folds, parts_folded=len(smp.folded), reindexes=smp.reindexes, parts_reindexed=len(smp.reindexed),
        fold_workers_most=smp.most["calipers fold"], fold_workers_seen=len(smp.pids["calipers fold"]),
        reindex_workers_most=smp.most["calipers reindex"], rebuild_workers_most=smp.most["calipers rebuild"],
        parallel_workers_most=smp.most["parallel worker"], autovacuum_workers_most=smp.most["autovacuum worker"],
        parallel_launched=f"{pw[1]}/{pw[0]}", settle_s=f"{settle:.1f}", errors=counts(werr + rerr), server_log=counts(lg),
        exact_checked=checked, exact_bad=bad, plan_bad=plan_bad, low_disk=int(smp.low_disk.is_set()),
        free_gb_min=f"{smp.free_min / 2**30:.1f}", data_mb=data_mb())
    return (f"writes: {tally['ins']} rows in {secs:.0f} s ({tally['ins'] / secs:.0f}/s), write p50 {pct(wl, 50)} p99 {pct(wl, 99)} ms; "
            f"all tenants p50 {pct(qa, 50)} p99 {pct(qa, 99)} ms, one p50 {pct(q1, 50)} p99 {pct(q1, 99)} ms; {smp.folds} folds in "
            f"{len(smp.folded)} partitions, at most {smp.most['calipers fold']} fold workers, {smp.reindexes} reindexes; "
            f"errors {counts(werr + rerr)}; exact {checked - bad}/{checked} (plans off {plan_bad}); settle {settle:.0f} s"), first


def phase_restore(qs, lab):
    with connect() as c:
        roots = cache_roots(c)
    stop("fast")
    files = cache_files(roots)
    mb = sum(p.stat().st_size for p in files) / 2**20
    for p in files:
        p.unlink()
    off = log_offset()
    start()
    t0 = time.time()
    with connect() as c:
        base = dict(c.execute(IDX).fetchall())
        pw0 = par_workers(c)
    smp = Sampler(every=0.5, idx_base=base)
    smp.start()
    stop_evt, outs = threading.Event(), [[] for _ in range(READERS)]
    rs = [threading.Thread(target=reader, args=(r, stop_evt, qs, outs[r]), kwargs=dict(timeout_ms=2000, rate=RATE), daemon=True) for r in range(READERS)]
    for t in rs:
        t.start()
    while time.time() - t0 < RESTORE_MAX and len(smp.used_at) < len(base):
        time.sleep(0.25)
    stop_evt.set()
    for t in rs:
        t.join(60)
    smp.finish()
    done = len(smp.used_at) >= len(base) > 0
    t_all = max(smp.used_at.values()) if done else time.time()
    scans = index_scans_now(qs[0])
    with connect() as c:
        pw = [b - a for a, b in zip(pw0, par_workers(c))]
    lg, streak, first = scan_log(off)
    q = [x for o in outs for x in o if x[0] <= t_all]
    lat = [x[2] for x in q if not x[3]]
    tmo = sum(1 for x in q if x[3] == "timeout")
    err = Counter(x[3] for x in q if x[3] and x[3] != "timeout")
    used = sorted(t - t0 for t in smp.used_at.values())
    secs = f"{t_all - t0:.1f}" if done else f">{RESTORE_MAX:.0f}"
    log("partwrites", DS, engine="calipers", build=lab, phase="restore", parts=PARTS, cache_files_removed=len(files),
        cache_mb_removed=f"{mb:.0f}", readers=READERS, rate=RATE, secs_all_used=secs, parts_used=f"{len(used)}/{len(base)}",
        first_used_s=f"{used[0]:.1f}" if used else "-", median_used_s=f"{used[len(used) // 2]:.1f}" if used else "-",
        queries=len(q), p50_ms=pct(lat, 50), p99_ms=pct(lat, 99), timeouts=tmo, errors=counts(err),
        rebuild_workers_most=smp.most["calipers rebuild"], parallel_workers_most=smp.most["parallel worker"],
        parallel_launched=f"{pw[1]}/{pw[0]}", rebuild_fail_streak=streak, plan_index_scans_after=scans, server_log=counts(lg),
        data_mb=data_mb())
    return (f"restore: every partition's index used after {secs} s ({len(used)}/{len(base)}); readers p50 {pct(lat, 50)} "
            f"p99 {pct(lat, 99)} ms, {tmo} timeouts of {len(q)}, errors {counts(err)}; at most {smp.most['calipers rebuild']} "
            f"rebuild workers; log {counts(lg)}"), first


def phase_conns(qs, lab):
    with connect() as c:
        roots = [str(r) for r in cache_roots(c)]
        files = cache_files([Path(r) for r in roots])
    off = log_offset()
    hold, lock = threading.Event(), threading.Lock()
    done, lat, err = [], [], Counter()

    def client(i):
        c = None
        try:
            c = connect(timeout_ms=300_000)
            pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
            for j in range(CONN_QUERIES):
                t0 = time.perf_counter()
                c.execute(ALL.format(q=qs[(i * CONN_QUERIES + j) % len(qs)])).fetchall()
                with lock:
                    lat.append((time.perf_counter() - t0) * 1000)
            with lock:
                done.append(pid)
            hold.wait(900)
        except psycopg.Error as e:
            with lock:
                err[kind_of(str(e))] += 1
        finally:
            if c is not None:
                c.close()

    ts = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(CONNS)]
    for t in ts:
        t.start()
    t0 = time.time()
    while len(done) + sum(err.values()) < CONNS and time.time() - t0 < 900:
        time.sleep(0.2)
    mem = {}
    for pid in list(done):
        try:
            mem[pid] = proc_mem(pid, roots)
        except OSError:
            pass
    hold.set()
    for t in ts:
        t.join(60)
    lg, _, first = scan_log(off)
    mb = lambda k: [m[0].get(k, 0) / 1024 for m in mem.values()]
    rss, anon, pss, pte = mb("VmRSS"), mb("Anonymous"), mb("Pss"), mb("VmPTE")
    maps, nfiles = [m[1] for m in mem.values()], [m[2] for m in mem.values()]
    mean = lambda xs: f"{np.mean(xs):.1f}" if xs else "-"
    top = lambda xs: f"{max(xs):.1f}" if xs else "-"
    sample = ";".join(f"{pid}/rss{m[0].get('VmRSS', 0) >> 10}/anon{m[0].get('Anonymous', 0) >> 10}/pss{m[0].get('Pss', 0) >> 10}"
                      f"/pte{m[0].get('VmPTE', 0)}k/maps{m[1]}/files{m[2]}" for pid, m in list(mem.items())[:4])
    log("partwrites", DS, engine="calipers", build=lab, phase="conns", parts=PARTS, conns=CONNS, opened=len(done),
        measured=len(mem), queries=len(lat), q_p50_ms=pct(lat, 50), q_p99_ms=pct(lat, 99), errors=counts(err),
        rss_mb_mean=mean(rss), rss_mb_max=top(rss), anon_mb_mean=mean(anon), anon_mb_max=top(anon), pss_mb_mean=mean(pss),
        pte_mb_mean=mean(pte), rss_mb_sum=f"{sum(rss):.0f}", anon_mb_sum=f"{sum(anon):.0f}", pss_mb_sum=f"{sum(pss):.0f}",
        pte_mb_sum=f"{sum(pte):.0f}", maps_mean=mean(maps), maps_max=max(maps) if maps else "-", maps_sum=sum(maps),
        files_mapped_mean=mean(nfiles), cache_files=len(files), cache_mb=f"{sum(p.stat().st_size for p in files) / 2**20:.0f}",
        sample=sample, server_log=counts(lg))
    return (f"conns: {len(done)}/{CONNS} open, query p50 {pct(lat, 50)} p99 {pct(lat, 99)} ms; per backend RSS {mean(rss)} MB "
            f"(max {top(rss)}), anonymous {mean(anon)} MB (max {top(anon)}), PSS {mean(pss)} MB, page tables {mean(pte)} MB, "
            f"{mean(maps)} cache maps lines over {mean(nfiles)} files; sums RSS {sum(rss):.0f} MB, anonymous {sum(anon):.0f} MB, "
            f"PSS {sum(pss):.0f} MB, maps lines {sum(maps)}; errors {counts(err)}; log {counts(lg)}"), first


def fold_writer(stop_evt, pool, rnd, out):
    """Inserts 500 rows a transaction into partition 0 until its fold number moves (a fold ran: the first of this
    server's run) or 30,000 rows. out: [rows, folded?, error kinds]"""
    rng = np.random.default_rng(300 + rnd)
    out.extend([0, False, Counter()])
    try:
        with connect(timeout_ms=120_000) as c:
            fold0 = c.execute("SELECT fold FROM calipers_index_info('parts_0_embedding_idx'::regclass)").fetchone()[0]
            while not stop_evt.is_set() and out[0] < 30_000:
                ids = 2 * NEWBASE + rnd * 100_000 + out[0] + np.arange(500, dtype=np.int64)
                with c.transaction():
                    copy_rows(c, [(ids, np.zeros(500, dtype=np.int64), new_vectors(rng, pool, 500))])
                out[0] += 500
                if c.execute("SELECT fold FROM calipers_index_info('parts_0_embedding_idx'::regclass)").fetchone()[0] != fold0:
                    out[1] = True
                    break
    except psycopg.Error as e:
        out[2][kind_of(str(e))] += 1


def par_client(i, stop_evt, out):
    c = None
    while not stop_evt.is_set():
        t0, e_ = time.perf_counter(), None
        try:
            if c is None or c.closed:
                c = connect(timeout_ms=60_000)
                for s in PAR_SET:
                    c.execute(s)
            c.execute(PAR_Q[i % len(PAR_Q)]).fetchall()
        except psycopg.Error as e:
            e_ = kind_of(str(e))
            if c is None or c.closed:
                c = None
                stop_evt.wait(0.5)
        out.append(((time.perf_counter() - t0) * 1000, e_))
    if c is not None:
        c.close()


def calipers_client(i, stop_evt, qs, out):
    """One query a fresh connection (each backend's first use of pg_calipers), under the parallel settings."""
    rng = random.Random(400 + i)
    while not stop_evt.is_set():
        q = qs[rng.randrange(len(qs))]
        sql = ALL.format(q=q) if rng.random() < 0.5 else ONE.format(t=rng.randrange(PARTS), q=q)
        t0, e_ = time.perf_counter(), None
        try:
            with connect(timeout_ms=60_000) as c:
                for s in PAR_SET:
                    c.execute(s)
                c.execute(sql).fetchall()
        except psycopg.Error as e:
            e_ = kind_of(str(e))
            stop_evt.wait(0.2)
        out.append(((time.perf_counter() - t0) * 1000, e_))


def phase_parallel(qs, pool, lab):
    with connect() as c:
        if not c.execute("SELECT to_regclass('filler')").fetchone()[0]:
            c.execute(f"CREATE TABLE filler AS SELECT g::int8 AS id, (g % 1000)::int AS k, md5(g::text) AS pad FROM generate_series(1, {FILLER}) g")
            c.execute("VACUUM (ANALYZE) filler")
        slots = 64 + 5 * c.execute("SELECT current_setting('max_connections')::int + current_setting('autovacuum_worker_slots')::int "
                                   "+ current_setting('max_worker_processes')::int + current_setting('max_wal_senders')::int + 2").fetchone()[0]
    par_err, prov_err, lg, first = Counter(), Counter(), Counter(), {}
    nq_par = nq_prov = folds = rows = dropped = 0
    dsm_most, most, pw_all, streak = 0, Counter(), [0, 0], 0
    par_lat, prov_lat = [], []
    for rnd in range(P4_ROUNDS):
        drop = [1 + (rnd * P4_DROP + i) % max(1, PARTS - 1) for i in range(min(P4_DROP, PARTS - 1))]
        with connect() as c:
            roots = cache_roots(c)
            oids = [c.execute(f"SELECT 'parts_{p}_embedding_idx'::regclass::oid").fetchone()[0] for p in drop]
        stop("fast")
        for oid in oids:
            for p in cache_files(roots, f"{oid}-"):
                p.unlink()
                dropped += 1
        off = log_offset()
        start()
        with connect() as c:
            pw0 = par_workers(c)
        smp = Sampler(every=0.5, dsm_every=0.5)
        smp.start()
        stop_evt = threading.Event()
        pout, vout, fout = [[] for _ in range(P4_CLIENTS)], [[] for _ in range(4)], []
        ts = [threading.Thread(target=par_client, args=(i, stop_evt, pout[i]), daemon=True) for i in range(P4_CLIENTS)]
        for t in ts:
            t.start()
        time.sleep(0.3)  # (the parallel queries under way when pg_calipers is first used)
        more = [threading.Thread(target=calipers_client, args=(i, stop_evt, qs, vout[i]), daemon=True) for i in range(4)]
        more.append(threading.Thread(target=fold_writer, args=(stop_evt, pool, rnd, fout), daemon=True))
        for t in more:
            t.start()
        stop_evt.wait(P4_SECONDS)
        stop_evt.set()
        for t in ts + more:
            t.join(120)
        smp.finish()
        time.sleep(1.5)  # (each backend's statistics reach the shared ones within a second)
        with connect() as c:
            pw = par_workers(c)
        pw_all = [pw_all[0] + pw[0] - pw0[0], pw_all[1] + pw[1] - pw0[1]]
        l, s, f = scan_log(off)
        lg.update(l)
        streak = max(streak, s)
        for k, v in f.items():
            first.setdefault(k, v)
        for o in pout:
            nq_par += len(o)
            par_lat += [x[0] for x in o if not x[1]]
            par_err.update(x[1] for x in o if x[1])
        for o in vout:
            nq_prov += len(o)
            prov_lat += [x[0] for x in o if not x[1]]
            prov_err.update(x[1] for x in o if x[1])
        if fout:
            rows += fout[0]
            folds += int(fout[1])
            prov_err.update({"insert:" + k: v for k, v in fout[2].items()})
        dsm_most = max(dsm_most, smp.dsm_most)
        for k in WATCH:
            most[k] = max(most[k], smp.most[k])
    log("partwrites", DS, engine="calipers", build=lab, phase="parallel", parts=PARTS, rounds=P4_ROUNDS, seconds=P4_SECONDS,
        clients=P4_CLIENTS, par_queries=nq_par, par_p50_ms=pct(par_lat, 50), par_p99_ms=pct(par_lat, 99), par_errors=counts(par_err),
        calipers_queries=nq_prov, calipers_p50_ms=pct(prov_lat, 50), calipers_p99_ms=pct(prov_lat, 99), calipers_errors=counts(prov_err),
        cache_files_removed=dropped, inserted=rows, folds_started=f"{folds}/{P4_ROUNDS}", dsm_most=dsm_most, dsm_slots=slots,
        parallel_launched=f"{pw_all[1]}/{pw_all[0]}", parallel_workers_most=most["parallel worker"],
        rebuild_workers_most=most["calipers rebuild"], fold_workers_most=most["calipers fold"], rebuild_fail_streak=streak,
        server_log=counts(lg), data_mb=data_mb())
    return (f"parallel: {nq_par} parallel queries (errors {counts(par_err)}), {nq_prov} first-use queries (errors {counts(prov_err)}); "
            f"at most {dsm_most} DSM segments of {slots} slots; parallel workers launched {pw_all[1]} of {pw_all[0]}; "
            f"fold started in {folds}/{P4_ROUNDS} rounds; log {counts(lg)}"), first


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # (so that the finally below stops the server)
    for p in (PORT,):
        assert 28940 <= p <= 28944
    lab = label()
    ds = Dataset("cohere-1m")
    if TOTAL > ds.n:
        sys.exit(f"{PARTS} x {ROWS} rows is more than the dataset's {ds.n}")
    qs = [text(q) for q in ds.queries[:200]]
    rng = np.random.default_rng(7)
    idx = np.arange(TOTAL, TOTAL + 20_000) if TOTAL + 20_000 <= ds.n else np.sort(rng.choice(ds.n, 20_000, replace=False))
    pool = np.asarray(ds.base[idx], dtype=np.float32)
    lines, firsts = [], {}
    t0 = time.time()
    try:
        init()
        load, build = setup(ds)
        print(f"setup: {TOTAL} rows in {PARTS} partitions loaded in {load:.0f} s, calipers indexes built in {build:.0f} s", flush=True)
        for ph, fn in (("1", lambda: phase_writes(qs, pool, lab, load, build)), ("2", lambda: phase_restore(qs, lab)),
                       ("3", lambda: phase_conns(qs, lab)), ("4", lambda: phase_parallel(qs, pool, lab))):
            if ph in PHASES:
                line, first = fn()
                lines.append(line)
                print(line, flush=True)
                for k, v in first.items():
                    firsts.setdefault(k, v)
    finally:
        teardown()
        print(f"\nsummary ({lab}, {DS}, {(time.time() - t0) / 60:.1f} min; server log {SLOG}, {log_offset() >> 10} kB):")
        for line in lines:
            print("  " + line)
        for k, v in sorted(firsts.items()):
            if re.search(r"error|fatal|panic|warning|fail|no_slot|crash", k):
                print(f"  first {k}: {v}")


if __name__ == "__main__":
    main()
