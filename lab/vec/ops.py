"""Does pg_calipers stay correct in the multi-node and recovery setups enterprises run: point-in-time recovery from a
base backup and a WAL archive, a base backup or a file-level backup taken while folds rewrite the cache file,
logical replication, a transaction-pooling connection pooler (pgbouncer), and pg_upgrade from 17?

The checks are robust.py's: pg_calipers's default search is exact, so in one snapshot (REPEATABLE READ) the index scan's
ten distances must equal a sequential scan's, position by position. A restored node is also checked row by row: its
table must hold exactly the rows of the transactions committed before the recovery target (each writer logs every
transaction's xid and an LSN; the restored node's commit log says which committed, and the LSNs say whether that
respects the target), with exactly the vectors written.

Throwaway clusters of the benchmark's Postgres build ($VECBENCH_PG) run as the OS user vecbench on loopback ports
28980-28989 under /root/vecbench/ops (OPS_DIR, OPS_PORT move them), with fsync on and shared_buffers 128MB, and are
stopped and removed at the end. Data: Cohere 100k (768 d, cosine). Results go to the log as `ops` rows.

Usage: python -I lab/vec/ops.py [test ...]    (default: all, in order, then clean)
Tests: pitr incremental backup filecopy logical pooler upgrade clean
"""
import multiprocessing, os, re, shutil, signal, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log

PGROOT = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve()
BIN = PGROOT / "18.7" / "bin"
BIN17 = Path(os.environ.get("OPS_PG17", "/root/vecbench/pg17")).resolve() / "bin"
OPS = Path(os.environ.get("OPS_DIR", "/root/vecbench/ops")).resolve()
PORT = int(os.environ.get("OPS_PORT", "28980"))  # this script uses PORT .. PORT + 9
PRIMARY, RESTORED = (OPS / "primary", PORT), (OPS / "restored", PORT + 1)
SUB1, SUB2 = (OPS / "sub1", PORT + 2), (OPS / "sub2", PORT + 3)
BOUNCER = PORT + 5
OLD17, NEW18 = (OPS / "old17", PORT + 6), (OPS / "new18", PORT + 7)
ARCHIVE, BACKUP, LOGS = OPS / "archive", OPS / "base", OPS / "logs"
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
DS = "cohere-100k"
T, IDX = "items", "items_calipers"
SPAWN = multiprocessing.get_context("spawn")
results = []


# ---------------------------------------------------------------- clusters (as robust.py)

def pg(*args, check=True, bin=None):
    """A Postgres binary, as the server's user when root."""
    r = subprocess.run(AS + [str((bin or BIN) / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def dsn(node, db="postgres"):
    return f"host=localhost port={node[1]} user=bench dbname={db}"


def connect(node, db="postgres", autocommit=True, **kw):
    """(psycopg prepares a statement it has run 5 times, and Postgres then runs a prepared statement's cached generic
    plan whatever enable_seqscan and enable_indexscan say: so no automatic prepares here.)"""
    kw.setdefault("prepare_threshold", None)
    c = psycopg.connect(dsn(node, db) if isinstance(node, tuple) else node, autocommit=autocommit, **kw)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:  # a new database: no vector type yet
        if not autocommit:
            c.rollback()
    return c


def start(node, bin=None):
    pg("pg_ctl", "-D", node[0], "-l", node[0] / "server.log", "-c", "-w", "-t", "1200", "start", bin=bin)  # (-c: core files, should a backend crash)


def stop(node, mode="fast", bin=None):
    pg("pg_ctl", "-D", node[0], "-m", mode, "-w", "-t", "600", "stop", check=False, bin=bin)


def running(node, bin=None):
    return node[0].exists() and pg("pg_ctl", "-D", node[0], "status", check=False, bin=bin).returncode == 0


def own(path):
    if AS:
        shutil.chown(path, "vecbench", "vecbench")


def conf(port, extra=""):
    return (f"listen_addresses = 'localhost'\nport = {port}\nshared_buffers = 128MB\nmaintenance_work_mem = 256MB\n"
            "fsync = on\nmax_connections = 60\njit = off\nwal_level = logical\nmax_wal_senders = 10\n"
            "max_replication_slots = 10\nmax_wal_size = 1GB\nlog_line_prefix = '%m [%p] %b '\n" + extra)


def init(node, extra="", bin=None, extensions=True):
    """A fresh cluster at `node`, started, with vector and pg_calipers."""
    if node[0].exists():
        if running(node, bin):
            stop(node, "immediate", bin)
        shutil.rmtree(node[0])
    OPS.mkdir(parents=True, exist_ok=True)
    own(OPS)
    pg("initdb", "-D", node[0], "-U", "bench", "--no-sync", "--data-checksums", bin=bin)
    with open(node[0] / "postgresql.conf", "a") as f:
        f.write(conf(node[1], extra))
    start(node, bin)
    if extensions:
        with connect(node) as c:
            c.execute("CREATE EXTENSION vector")
            c.execute("CREATE EXTENSION pg_calipers")


def drop(node, bin=None):
    if node[0].exists():
        if running(node, bin):
            stop(node, "immediate", bin)
        shutil.rmtree(node[0], ignore_errors=True)


def record(test, ok, **fields):
    results.append((test, ok))
    log("ops", DS, test=test, result="pass" if ok else "FAIL", build=os.environ.get("OPS_LABEL", PGROOT.name), **fields)


def copy_rows(c, ids, vecs, table=T, half=False):
    """Binary COPY of (id, vector) rows; `half` sends them as halfvec."""
    d = vecs.shape[1]
    with c.cursor().copy(f"COPY {table} (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2" if half else ">f4", d)])
        for s in range(0, len(ids), 20_000):
            x = vecs[s : s + 20_000]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, ids[s : s + len(x)], 4 + (2 if half else 4) * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")


def table_rows(node, table=T, d=768, db="postgres", half=False):
    """Every (id, vector) of the table, by id: a binary COPY out, parsed."""
    chunks = []
    with connect(node, db) as c, c.cursor().copy(f"COPY (SELECT id, embedding FROM {table} ORDER BY id) TO STDOUT (FORMAT BINARY)") as cp:
        for data in cp:
            chunks.append(bytes(data))
    raw = b"".join(chunks)
    row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2" if half else ">f4", d)])
    arr = np.frombuffer(raw[19:-2], dtype=row)
    return arr["id"].astype(np.int64), arr["v"].astype(np.float32)


def load_items(node, ds, table=T, index=IDX):
    with connect(node) as c:
        c.execute(f"CREATE TABLE {table} (id int PRIMARY KEY, embedding vector({ds.d}))")
        c.execute(f"ALTER TABLE {table} ALTER COLUMN embedding SET STORAGE PLAIN")
        copy_rows(c, np.arange(ds.n, dtype=np.int32), np.asarray(ds.base), table)
        t0 = time.time()
        if index:
            c.execute(f"CREATE INDEX {index} ON {table} USING calipers (embedding vector_cosine_ops)")
        build = time.time() - t0
        c.execute(f"VACUUM ANALYZE {table}")
    return build


def lsn_int(s):
    hi, lo = str(s).split("/")
    return (int(hi, 16) << 32) + int(lo, 16)


def du(path):
    r = subprocess.run(["du", "-sm", str(path)], capture_output=True, text=True)
    return int(r.stdout.split()[0]) if r.returncode == 0 and r.stdout else 0


# ---------------------------------------------------------------- searches

def sides(c, index):
    """The settings for one side of the check. (robust.py's topk leaves enable_seqscan off from the index side when it
    runs the sequential side in the same transaction: with every scan disabled, Postgres 18 takes the cheaper
    disabled path, the index scan, so its "sequential scan" is the index again. Here the sequential side turns it on.)"""
    if index:
        c.execute("SET LOCAL enable_seqscan = off")
        c.execute("SET LOCAL enable_indexscan = on")
    else:
        c.execute("SET LOCAL enable_seqscan = on")
        c.execute("SET LOCAL enable_indexscan = off")
        c.execute("SET LOCAL enable_bitmapscan = off")
        c.execute("SET LOCAL max_parallel_workers_per_gather = 0")


def topk(c, q, k=10, index=True, table=T, cast=""):
    """(ids, distances) of the k nearest, by the index or by a sequential scan, inside the caller's transaction."""
    sides(c, index)
    side = "index" if index else "seq"  # (a text of each side's own, so that no prepared statement serves both)
    rows = c.execute(f"/* {side} */ SELECT id, embedding <=> %s{cast} FROM {table} ORDER BY embedding <=> %s{cast} LIMIT {k}", (q, q)).fetchall()
    return [r[0] for r in rows], np.array([r[1] for r in rows])


def plan_of(c, table=T, cast=""):
    """The planner's own choice (no setting forced) for an ORDER BY ... LIMIT 10: 'index' if a calipers index scan, else the plan's first line."""
    q = np.zeros(768, dtype=np.float32)
    q[0] = 1
    plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id FROM {table} ORDER BY embedding <=> %s{cast} LIMIT 10", (q,)).fetchall())
    used = re.findall(r"Index Scan using (\S+)", plan)
    ams = {r[0] for r in c.execute("SELECT am.amname FROM pg_class i JOIN pg_am am ON am.oid = i.relam WHERE i.relname = ANY(%s)", (used,)).fetchall()}
    return ("index" if used and ams == {"calipers"} else ("seq scan" if "Seq Scan" in plan else plan.splitlines()[0])), plan


def check_sides(c, table=T, cast="", k=10):
    """Exits unless, in this transaction, the index side plans a calipers index scan and the other side a Seq Scan (in the
    order the check runs them, the index side first)."""
    q = np.zeros(768, dtype=np.float32)
    q[0] = 1
    got = []
    for index in (True, False, True, False):
        sides(c, index)
        plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id, embedding <=> %s{cast} FROM {table} ORDER BY embedding <=> %s{cast} LIMIT {k}", (q, q)).fetchall())
        got.append("index" if re.search(r"Index Scan using \S*calipers", plan) and "Disabled: true" not in plan else ("seq" if "Seq Scan" in plan and "Index" not in plan else plan))
    if got != ["index", "seq", "index", "seq"]:
        sys.exit(f"the check's two sides do not plan as they should: {got}")


def exact(node, queries, table=T, db="postgres", k=10, cast="", conninfo=None):
    """Queries whose index answer differs from the sequential scan's in one snapshot; None if the planner does not take the index."""
    bad = []
    with connect(conninfo or node, db, autocommit=False) as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        if plan_of(c, table, cast)[0] != "index":
            c.rollback()
            return None
        check_sides(c, table, cast, k)
        for i, q in enumerate(queries):
            ia, da = topk(c, q, k, True, table, cast)
            ib, db_ = topk(c, q, k, False, table, cast)
            if len(da) != len(db_) or not np.allclose(da, db_, atol=1e-6, rtol=0):
                bad.append(i)
        c.rollback()
    return bad


def rebuilt(node, timeout=600, table=T, cast=""):
    """Seconds until the planner takes the index (a node with no cache prices it out while a worker makes one)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        with connect(node) as c:
            if plan_of(c, table, cast)[0] == "index":
                return time.time() - t0
        time.sleep(0.2)
    return None


def info(c, index=IDX):
    cols = ("format", "generation", "fold", "nonce", "built_rows", "built_bytes", "model_bytes", "delta_bytes", "folded", "cache_file")
    return dict(zip(cols, c.execute("SELECT * FROM calipers_index_info(%s::regclass)", (index,)).fetchone()))


# (a cache file being written: `<name>.<what>tmp.<pid>`; after pg_calipers 3a7d34b, `pgsql_tmp<name>.<what>tmp.<pid>`)
NAME = re.compile(r"^(?:pgsql_tmp)?(\d+)-(\d+)-(\d+)-([0-9a-f]{16})-(\d+)(?:\.([0-9a-f]{16}))?\.seg(?:\.(\w*)tmp\.(\d+))?$")


def cache_files(path):
    """[(name, MiB, fold, nonce, temporary?)] under a data directory's pg_calipers."""
    out = []
    root = Path(path) / "pg_calipers"
    for p in sorted(root.rglob("*")) if root.exists() else []:
        if p.is_file():
            m = NAME.match(p.name)
            out.append((str(p.relative_to(root)), round(p.stat().st_size / 2**20, 1), int(m[5]) if m else None, m[6] if m else None, bool(m and m[8])))
    return out


def calipers_log(node, since=0):
    """The server log's lines about pg_calipers, and its errors, from byte `since`."""
    p = node[0] / "server.log"
    if not p.exists():
        return []
    with open(p, errors="replace") as f:
        f.seek(since)
        return [l.rstrip() for l in f if "calipers" in l or re.search(r"\b(ERROR|FATAL|PANIC|WARNING)\b", l)]


def log_size(node):
    p = node[0] / "server.log"
    return p.stat().st_size if p.exists() else 0


def heap_blocks(c, table=T):
    c.execute("SELECT pg_stat_clear_snapshot()")
    return c.execute("SELECT coalesce(heap_blks_read, 0) + coalesce(heap_blks_hit, 0) FROM pg_statio_user_tables WHERE relname = %s", (table,)).fetchone()[0]


def first_query(node, q, table=T, cast=""):
    """One index scan in a fresh session: (seconds, heap blocks the server counted for the table across it)."""
    with connect(node) as c:
        before = heap_blocks(c, table)
    with connect(node, autocommit=False) as c:
        t0 = time.time()
        topk(c, q, 10, True, table, cast)
        secs = time.time() - t0
        c.execute("SELECT pg_stat_force_next_flush()")
        c.commit()
    time.sleep(1.2)
    with connect(node) as c:
        after = heap_blocks(c, table)
    return secs, after - before


# ---------------------------------------------------------------- writers

def writer(node, wid, nw, phase, rate, seconds, out_path, stop_evt):
    """Inserts (60%), updates (20%), deletes (20%) at `rate` a second, each its own transaction, logged: kind, id, xid,
    an LSN read inside the transaction (so before its commit record), rows hit, and the vector written. Updates and
    deletes touch only base rows whose id is `wid` mod `nw`, so each id's history is one session's."""
    ds = Dataset(DS)
    rng = np.random.default_rng(1000 * phase + wid)
    kinds, ids, xids, lsns, hits = [], [], [], [], []
    vecs = np.empty((int(rate * seconds * 1.1) + 100, ds.d), np.float32)
    nid = 20_000_000 + phase * 1_000_000 + wid * 100_000
    per, errors = ds.n // nw, []
    tail = "SELECT pg_current_xact_id()::text::bigint, pg_current_wal_insert_lsn()::text, (SELECT count(*) FROM w)"
    c = connect(node)
    c.execute("SET synchronous_commit = off")
    t0, n = time.time(), 0
    while time.time() - t0 < seconds and not stop_evt.is_set() and n < len(vecs):
        ahead = t0 + n / rate - time.time()
        if ahead > 0:
            time.sleep(ahead)
        r = rng.random()
        v = (ds.base[rng.integers(ds.n)] + rng.normal(0, 0.01, ds.d)).astype(np.float32)
        if r < 0.6:
            k, i = "i", nid
            sql, args = f"WITH w AS (INSERT INTO {T} VALUES (%s, %b) RETURNING 1) {tail}", (i, v)
        elif r < 0.8:
            k, i = "u", int(rng.integers(per)) * nw + wid
            sql, args = f"WITH w AS (UPDATE {T} SET embedding = %b WHERE id = %s RETURNING 1) {tail}", (v, i)
        else:
            k, i = "d", int(rng.integers(per)) * nw + wid
            sql, args = f"WITH w AS (DELETE FROM {T} WHERE id = %s RETURNING 1) {tail}", (i,)
        try:
            xid, lsn, hit = c.execute(sql, args).fetchone()
        except psycopg.OperationalError as e:
            errors.append(str(e).splitlines()[0])
            break
        except psycopg.Error as e:  # (rolled back: not logged, as it did not commit)
            errors.append(str(e).splitlines()[0])
            continue
        if k == "i":
            nid += 1
        kinds.append(k), ids.append(i), xids.append(xid), lsns.append(lsn_int(lsn)), hits.append(hit)
        vecs[n] = v
        n += 1
    final = lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0])
    np.savez(out_path, kinds=np.array(kinds, dtype="U1"), ids=np.array(ids, np.int64), xids=np.array(xids, np.int64),
             lsns=np.array(lsns, np.int64), hits=np.array(hits, np.int64), vecs=vecs[:n], final=np.int64(final),
             errors=np.array(errors[:20], dtype=object), nerrors=np.int64(len(errors)))


def run_writers(node, phase, rate, seconds, nw=3, stop_evt=None):
    """Starts `nw` writer processes; returns (processes, paths, stop event)."""
    LOGS.mkdir(parents=True, exist_ok=True)
    stop_evt = stop_evt or SPAWN.Event()
    paths = [LOGS / f"w{phase}-{w}.npz" for w in range(nw)]
    ps = [SPAWN.Process(target=writer, args=(node, w, nw, phase, rate, seconds, str(p), stop_evt)) for w, p in enumerate(paths)]
    for p in ps:
        p.start()
    return ps, paths, stop_evt


def load_log(path):
    z = np.load(path, allow_pickle=True)
    return {k: z[k] for k in z.files}


def reader(node, seconds, seed, table, cast, out):
    """Index against sequential scan, one REPEATABLE READ snapshot at a time, for `seconds`."""
    ds = Dataset(DS)
    rng = np.random.default_rng(seed)
    checked = bad = errors = 0
    t0 = time.time()
    try:
        c = connect(node, autocommit=False)
        while time.time() - t0 < seconds:
            q = ds.queries[rng.integers(ds.nq)]
            try:
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                _, da = topk(c, q, 10, True, table, cast)
                _, db = topk(c, q, 10, False, table, cast)
                c.rollback()
                checked += 1
                bad += not (len(da) == len(db) and np.allclose(da, db, atol=1e-6, rtol=0))
            except psycopg.OperationalError:
                errors += 1
                break
            except psycopg.Error:
                errors += 1
                c.rollback()
    except psycopg.OperationalError:
        errors += 1
    out.put({"node": node[1], "checked": checked, "bad": bad, "errors": errors})


class Folder(threading.Thread):
    """Folds the index every `every` seconds (calipers_fold), and VACUUMs the table every `vacuum_every` (vacuum folds
    when it removes rows); notes (time, what, fold after) for each."""

    def __init__(self, node, index=IDX, table=T, every=2.0, vacuum_every=8.0):
        super().__init__(daemon=True)
        self.node, self.index, self.table, self.every, self.vacuum_every = node, index, table, every, vacuum_every
        self.done, self.paused, self.events, self.errors = threading.Event(), threading.Event(), [], []

    def run(self):
        c = connect(self.node)
        last_vac = time.time()
        while not self.done.wait(self.every):
            if self.paused.is_set():
                continue
            try:
                t0 = time.time()
                if t0 - last_vac > self.vacuum_every:
                    c.execute(f"VACUUM {self.table}")
                    what, last_vac = "vacuum", time.time()
                else:
                    c.execute("SELECT calipers_fold(%s::regclass)", (self.index,))
                    what = "fold"
                self.events.append((t0, time.time(), what, info(c, self.index)["fold"]))
            except psycopg.Error as e:
                self.errors.append(str(e).splitlines()[0])
        c.close()

    def folds_between(self, t0, t1):
        """Distinct fold numbers reached by calls that ended in [t0, t1]."""
        return sorted({f for (_, e, _, f) in self.events if t0 <= e <= t1})

    def stop(self):
        self.done.set()
        self.join()


# ---------------------------------------------------------------- 1. point-in-time recovery

def wait_archived(c, timeout=300):
    """Switches WAL and waits until the archiver has the segment just finished."""
    name = c.execute("SELECT pg_walfile_name(pg_switch_wal())").fetchone()[0]
    t0 = time.time()
    while time.time() - t0 < timeout:
        last, failed = c.execute("SELECT last_archived_wal, failed_count FROM pg_stat_archiver").fetchone()
        if last and last >= name:
            return name
        time.sleep(0.2)
    sys.exit(f"WAL {name} was not archived (last {last}, failed {failed})")


def expected_state(ds, logs, committed):
    """The rows the logged transactions leave, applying only those `committed` says committed, in each log's order
    (logs in the order they ran). Returns (state: id -> (log, op) or (-1, id) for a base row, prefix breaks, ops whose
    logged rows-hit disagrees with the model)."""
    state = {i: (-1, i) for i in range(ds.n)}
    breaks = model = 0
    for li, L in enumerate(logs):
        com = np.array([committed(int(x)) for x in L["xids"]], dtype=bool)
        if com.size and not com[: int(com.sum())].all():
            breaks += 1
        for j in np.flatnonzero(com):
            k, i = str(L["kinds"][j]), int(L["ids"][j])
            had = i in state
            if k == "i":
                want = 1
                state[i] = (li, j)
            elif k == "u":
                want = int(had)
                if had:
                    state[i] = (li, j)
            else:
                want = int(had)
                state.pop(i, None)
            model += want != int(L["hits"][j])
    return state, breaks, model


def compare(ds, state, logs, got_ids, got_vecs):
    """(missing, extra, changed) of the node's rows against the expected state."""
    exp_ids = np.array(sorted(state), dtype=np.int64)
    missing, extra = np.setdiff1d(exp_ids, got_ids), np.setdiff1d(got_ids, exp_ids)
    common = np.intersect1d(got_ids, exp_ids)
    pos = np.searchsorted(got_ids, common)
    exp = np.empty((len(common), ds.d), np.float32)
    srcs = [state[int(i)] for i in common]
    based = np.array([n for n, s in enumerate(srcs) if s[0] == -1], dtype=np.int64)
    if len(based):
        exp[based] = ds.base[np.array([srcs[n][1] for n in based])]
    for n, (li, j) in enumerate(srcs):
        if li >= 0:
            exp[n] = logs[li]["vecs"][j]
    changed = int((~(got_vecs[pos] == exp).all(axis=1)).sum())
    return len(missing), len(extra), changed


def boundary(logs, committed, lo, hi):
    """Transactions on the wrong side of a recovery target: committed though their LSN (read before the commit) is at
    or past `hi`, or not committed though the next LSN their session read (after the commit) is at or before `lo`;
    and how many fall between (undecidable from the client)."""
    late = lost = between = 0
    for L in logs:
        nxt = list(L["lsns"][1:]) + [int(L["final"])]
        for x, l, n in zip(L["xids"], L["lsns"], nxt):
            c = committed(int(x))
            if c and l >= hi:
                late += 1
            elif not c and n <= lo:
                lost += 1
            elif lo < n and l < hi:
                between += 1
    return late, lost, between


def restore_and_check(ds, name, target, logs, lo_hi, queries):
    """Restores the base backup into RESTORED with recovery `target` (settings), waits for promotion, and checks it."""
    drop(RESTORED)
    subprocess.run(AS + ["cp", "-a", str(BACKUP), str(RESTORED[0])], check=True)
    files_in_backup = cache_files(RESTORED[0])
    (RESTORED[0] / "recovery.signal").touch()
    own(RESTORED[0] / "recovery.signal")
    with open(RESTORED[0] / "postgresql.auto.conf", "a") as f:
        f.write(f"port = {RESTORED[1]}\narchive_mode = off\nautovacuum = off\nrestore_command = 'cp {ARCHIVE}/%f %p'\n"
                f"recovery_target_action = 'promote'\n{target}")
    t0 = time.time()
    start(RESTORED)
    with connect(RESTORED) as c:
        while c.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
            time.sleep(0.2)
        recover_s = time.time() - t0
        xmax = int(c.execute("SELECT pg_snapshot_xmax(pg_current_snapshot())::text::bigint").fetchone()[0])
        allx = sorted({int(x) for L in logs for x in L["xids"]})
        status = dict(c.execute("SELECT x, pg_xact_status(x::text::xid8) FROM unnest(%s::bigint[]) AS x", ([x for x in allx if x < xmax],)).fetchall())
        meta = info(c)
        first_plan = plan_of(c)[0]
        rebuilds = c.execute("SELECT state, phase, rows_done, rows_total FROM calipers_rebuilds").fetchall()
    committed = lambda x: status.get(x) == "committed"
    state, breaks, model = expected_state(ds, logs, committed)
    late, lost, between = boundary(logs, committed, *lo_hi) if lo_hi else (0, 0, 0)
    if not lo_hi:  # the end of the archive: every logged transaction committed
        lost = sum(not committed(int(x)) for L in logs for x in L["xids"])
    first_s, first_heap = first_query(RESTORED, queries[0])
    took = 0.0 if first_plan == "index" else rebuilt(RESTORED)
    got_ids, got_vecs = table_rows(RESTORED)
    missing, extra, changed = compare(ds, state, logs, got_ids, got_vecs)
    del got_vecs
    bad = exact(RESTORED, queries)
    files_after = cache_files(RESTORED[0])
    lines = calipers_log(RESTORED)
    # it takes writes on its new timeline, and stays exact
    fails = []
    with connect(RESTORED, autocommit=False) as c:
        victim = topk(c, ds.queries[501], 10, False)[0][0]
        c.rollback()
    with connect(RESTORED) as c:
        c.execute(f"INSERT INTO {T} VALUES (60000000, %b)", (ds.queries[500],))
        c.execute(f"DELETE FROM {T} WHERE id = %s", (victim,))
    with connect(RESTORED, autocommit=False) as c:
        got, d = topk(c, ds.queries[500])
        if got[0] != 60_000_000 or d[0] > 1e-6:
            fails.append("insert after promotion not first")
        if victim in topk(c, ds.queries[501])[0]:
            fails.append("delete after promotion returned")
        c.rollback()
    with connect(RESTORED) as c:
        c.execute(f"VACUUM {T}")
        c.execute("SELECT calipers_fold(%s::regclass)", (IDX,))
        meta_after = info(c)
    bad2 = exact(RESTORED, ds.queries[600:650])
    stop(RESTORED)
    print(f"--- {name}: backup's cache files: {files_in_backup}\n    restored metapage: fold {meta['fold']} nonce {meta['nonce']} "
          f"generation {meta['generation']} (cache file {meta['cache_file']}); first plan {first_plan}; rebuilds {rebuilds}\n"
          f"    files after checks: {files_after}\n    log:\n      " + "\n      ".join(lines[-15:]), flush=True)
    folded_fwd = [l for l in lines if "folded the cache" in l]
    from_table = [l for l in lines if "again from the table" in l]
    ok = (bad is not None and not bad and bad2 is not None and not bad2 and not (missing or extra or changed) and not (late or lost)
          and not breaks and not model and not fails)
    record(f"pitr_{name}", ok, recover_s=f"{recover_s:.1f}", rows=len(got_ids), expected_rows=len(state),
           missing=missing, extra=extra, changed_vectors=changed, committed_after_target=late, lost_before_target=lost,
           undecidable=between, prefix_breaks=breaks, model_mismatch=model, mismatched=len(bad) if bad is not None else "no index",
           after_writes_mismatched=len(bad2) if bad2 is not None else "no index", failures="; ".join(fails) or "none",
           backup_cache_files=len([f for f in files_in_backup if not f[4]]), backup_temp_files=len([f for f in files_in_backup if f[4]]),
           backup_folds=",".join(str(f[2]) for f in files_in_backup), restored_fold=meta["fold"], first_plan=first_plan,
           first_query_s=f"{first_s:.2f}", first_query_heap_blocks=first_heap, index_ready_s=f"{took:.1f}" if took is not None else "never",
           folded_forward=len(folded_fwd), rebuilt_from_table=len(from_table), cache_files_after=len(files_after),
           fold_after_writes=meta_after["fold"])
    drop(RESTORED)
    return ok


def t_pitr(ds):
    """Point-in-time recovery: a base backup taken while three writers insert, update and delete and the index folds
    (calipers_fold every 2 s, VACUUM every 8 s, and an insert that crosses the fold line); a restore point in the middle of
    a later write phase, an LSN at its end, then REINDEX CONCURRENTLY and more writes. The backup is restored to the
    restore point, to the LSN, and to the end of the archive."""
    for node in (RESTORED, PRIMARY):
        drop(node)
    for d in (ARCHIVE, BACKUP, LOGS):
        shutil.rmtree(d, ignore_errors=True)
    init(PRIMARY, "archive_mode = on\narchive_command = '/bin/true'\n")
    ARCHIVE.mkdir(parents=True)
    own(ARCHIVE)
    build = load_items(PRIMARY, ds)
    bad0 = exact(PRIMARY, ds.queries[:100])
    with connect(PRIMARY) as c:  # archive from here on (the load's WAL is not needed: the backup comes after it)
        c.execute(f"ALTER SYSTEM SET archive_command = 'test ! -f {ARCHIVE}/%f && cp %p {ARCHIVE}/%f'")
        c.execute("SELECT pg_reload_conf()")
        time.sleep(0.5)
        wait_archived(c)
        fold0 = info(c)["fold"]
    # phase 1: writers, folds, and the base backup
    ps, paths1, ev = run_writers(PRIMARY, 1, 120, 120)
    folder = Folder(PRIMARY)
    folder.start()
    time.sleep(3)
    with connect(PRIMARY) as c:
        fold_b0 = info(c)["fold"]
    t_b0 = time.time()
    bb = subprocess.Popen(AS + [str(BIN / "pg_basebackup"), "-h", "localhost", "-p", str(PRIMARY[1]), "-U", "bench", "-D", str(BACKUP),
                                "-X", "none", "-c", "fast", "--max-rate=40M"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(2)
    # an insert that crosses the fold line (10,000 unfolded rows), with the folder paused
    folder.paused.set()
    rng = np.random.default_rng(77)
    bulk_ids = np.arange(9_000_000, 9_011_000, dtype=np.int64)
    bulk_vecs = (np.asarray(ds.base[:11_000]) + rng.normal(0, 0.02, (11_000, ds.d))).astype(np.float32)
    with connect(PRIMARY) as c:
        before = info(c)["fold"]
        with c.transaction():
            bulk_xid = int(c.execute("SELECT pg_current_xact_id()::text::bigint").fetchone()[0])
            bulk_lsn = lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0])
            copy_rows(c, bulk_ids.astype(np.int32), bulk_vecs)
        bulk_next = lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0])
        bulk_fold = info(c)["fold"] - before
    folder.paused.clear()
    out = bb.communicate()[0]
    t_b1 = time.time()
    if bb.returncode:
        sys.exit(f"pg_basebackup failed: {out}")
    with connect(PRIMARY) as c:
        fold_b1 = info(c)["fold"]
    time.sleep(2)
    ev.set()
    for p in ps:
        p.join()
    folds_in_backup = list(range(fold_b0 + 1, fold_b1 + 1))  # (calipers_fold, VACUUM, autovacuum and the bulk insert's)
    label = (BACKUP / "backup_label").read_text()
    print(f"base backup: {t_b1 - t_b0:.1f} s, {du(BACKUP)} MiB, cache files {cache_files(BACKUP)}; folds reached during it {folds_in_backup}; "
          f"the bulk insert folded {bulk_fold} time(s)\n{label}", flush=True)
    # phase 2: writers and folds; a restore point at 15 s, an LSN at 30 s
    ps, paths2, ev = run_writers(PRIMARY, 2, 120, 45)
    time.sleep(15)
    with connect(PRIMARY) as c:
        rp = lsn_int(c.execute("SELECT pg_create_restore_point('ops_mid')::text").fetchone()[0])
        fold_rp = info(c)["fold"]
    time.sleep(15)
    with connect(PRIMARY) as c:
        l2 = lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0])
        fold_l2 = info(c)["fold"]
    for p in ps:
        p.join()
    # phase 3: REINDEX CONCURRENTLY (a new build) under writes, then more writes and folds
    folder.paused.set()
    ps, paths3, ev = run_writers(PRIMARY, 3, 120, 25)
    time.sleep(2)
    with connect(PRIMARY) as c:
        t0 = time.time()
        c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        reindex_s = time.time() - t0
    folder.paused.clear()
    for p in ps:
        p.join()
    folder.stop()
    with connect(PRIMARY) as c:
        fold_end = info(c)
        wait_archived(c)
    bad_p = exact(PRIMARY, ds.queries[:100])
    stop(PRIMARY)
    logs = [load_log(p) for p in paths1]
    logs.append({"kinds": np.array(["i"] * len(bulk_ids)), "ids": bulk_ids, "xids": np.full(len(bulk_ids), bulk_xid),
                 "lsns": np.full(len(bulk_ids), bulk_lsn), "hits": np.ones(len(bulk_ids), np.int64), "vecs": bulk_vecs, "final": bulk_next})
    logs += [load_log(p) for p in paths2] + [load_log(p) for p in paths3]
    ops = sum(len(L["xids"]) for L in logs)
    werr = sum(int(L.get("nerrors", 0)) for L in logs)
    print(f"writers: {ops} transactions logged, {werr} errors {[e for L in logs for e in L.get('errors', [])][:3]}; folds "
          f"{fold0} -> {fold_end['fold']} (restore point at fold {fold_rp}, LSN target at fold {fold_l2}); folder errors {folder.errors[:3]}; "
          f"archive {du(ARCHIVE)} MiB; ops dir {du(OPS)} MiB", flush=True)
    record("pitr_primary", bad0 == [] and bad_p == [] and len(folds_in_backup) >= 2 and not werr, rows=ds.n, build_s=f"{build:.1f}",
           transactions=ops, writer_errors=werr, folds_during_backup=len(folds_in_backup), bulk_insert_folds=bulk_fold,
           backup_s=f"{t_b1 - t_b0:.1f}", backup_mib=du(BACKUP), reindex_s=f"{reindex_s:.1f}", folds_total=len(folder.events),
           mismatched_before=len(bad0) if bad0 is not None else "no index", mismatched_end=len(bad_p) if bad_p is not None else "no index")
    restore_and_check(ds, "restore_point", "recovery_target_name = 'ops_mid'\n", logs, (rp - 256, rp), ds.queries[:100])
    l2s = f"{l2 >> 32:X}/{l2 & 0xFFFFFFFF:X}"
    restore_and_check(ds, "lsn", f"recovery_target_lsn = '{l2s}'\n", logs, (l2, l2 + 1), ds.queries[100:200])
    restore_and_check(ds, "end_of_wal", "", logs, None, ds.queries[200:300])
    for d in (ARCHIVE, BACKUP, LOGS):
        shutil.rmtree(d, ignore_errors=True)
    drop(PRIMARY)


def t_incremental(ds):
    """Incremental backups and point-in-time recovery across folds (round 21, objection 9: "our DR runs pgBackRest
    with PITR"; Ubuntu's pgBackRest, 2.50, predates Postgres 18, so this uses Postgres's own pg_basebackup
    --incremental and pg_combinebackup). summarize_wal on; a full base backup, then two incremental ones, each taken
    while three writers insert, update and delete and the index folds (calipers_fold every 2 s, VACUUM every 8 s), the
    first across an insert that crosses the fold line. A cache file is not a relation file: an incremental backup
    copies each cache file it finds whole, and pg_combinebackup takes each file from the newest backup that has it.
    The chain to the first incremental is restored to a restore point between the two; the chain to the second to a
    restore point after it, to an LSN 5 s after a REINDEX CONCURRENTLY, and to the end of the archive. Each restore
    is checked as t_pitr's are: row by row against the writers' logs, exact, and taking writes on its new timeline."""
    full, inc1, inc2 = OPS / "inc_full", OPS / "inc_1", OPS / "inc_2"
    for node in (RESTORED, PRIMARY):
        drop(node)
    for d in (ARCHIVE, BACKUP, LOGS, full, inc1, inc2):
        shutil.rmtree(d, ignore_errors=True)
    init(PRIMARY, "archive_mode = on\narchive_command = '/bin/true'\nsummarize_wal = on\n")
    ARCHIVE.mkdir(parents=True)
    own(ARCHIVE)
    build = load_items(PRIMARY, ds)
    bad0 = exact(PRIMARY, ds.queries[:100])
    with connect(PRIMARY) as c:
        c.execute(f"ALTER SYSTEM SET archive_command = 'test ! -f {ARCHIVE}/%f && cp %p {ARCHIVE}/%f'")
        c.execute("SELECT pg_reload_conf()")
        time.sleep(0.5)
        wait_archived(c)
        fold0 = info(c)["fold"]
    folder = Folder(PRIMARY)
    folder.start()
    taken = {}

    def backup(dest, since, rate, during=None):
        with connect(PRIMARY) as c:
            f0 = info(c)["fold"]
        t0 = time.time()
        args = AS + [str(BIN / "pg_basebackup"), "-h", "localhost", "-p", str(PRIMARY[1]), "-U", "bench", "-D", str(dest),
                     "-X", "none", "-c", "fast", f"--max-rate={rate}"]
        if since is not None:
            args += ["--incremental", str(since / "backup_manifest")]
        bb = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        extra = during() if during else None
        out = bb.communicate()[0]
        if bb.returncode:
            sys.exit(f"pg_basebackup to {dest.name} failed: {out}")
        with connect(PRIMARY) as c:
            f1 = info(c)["fold"]
        files = cache_files(dest)
        taken[dest.name] = {"s": round(time.time() - t0, 1), "mib": du(dest), "folds_during": list(range(f0 + 1, f1 + 1)), "cache_files": files}
        print(f"backup {dest.name}: {taken[dest.name]['s']} s, {taken[dest.name]['mib']} MiB, folds during it "
              f"{taken[dest.name]['folds_during']}, cache files {files}", flush=True)
        return extra

    def bulk():
        """An insert of 11,000 rows that crosses the fold line, with the folder paused (as t_pitr's)."""
        time.sleep(2)
        folder.paused.set()
        rng = np.random.default_rng(78)
        ids = np.arange(9_000_000, 9_011_000, dtype=np.int64)
        vecs = (np.asarray(ds.base[:11_000]) + rng.normal(0, 0.02, (11_000, ds.d))).astype(np.float32)
        with connect(PRIMARY) as c:
            with c.transaction():
                xid = int(c.execute("SELECT pg_current_xact_id()::text::bigint").fetchone()[0])
                lsn = lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0])
                copy_rows(c, ids.astype(np.int32), vecs)
            nxt = lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0])
        folder.paused.clear()
        return {"kinds": np.array(["i"] * len(ids)), "ids": ids, "xids": np.full(len(ids), xid), "lsns": np.full(len(ids), lsn),
                "hits": np.ones(len(ids), np.int64), "vecs": vecs, "final": nxt}

    def phase(n, seconds, during):
        ps, paths, ev = run_writers(PRIMARY, n, 120, seconds)
        time.sleep(3)
        out = during()
        ev.set()
        for p in ps:
            p.join()
        return paths, out

    def mark(name, wait):
        def at():
            time.sleep(wait)
            with connect(PRIMARY) as c:
                return lsn_int(c.execute(f"SELECT pg_create_restore_point('{name}')::text").fetchone()[0]), info(c)["fold"]
        return at

    paths1, _ = phase(1, 300, lambda: backup(full, None, "40M"))
    paths2, bulk_log = phase(2, 300, lambda: backup(inc1, full, "10M", bulk))
    paths3, (rp_mid, fold_mid) = phase(3, 300, mark("inc_mid", 12))
    paths4, _ = phase(4, 300, lambda: backup(inc2, inc1, "10M"))
    paths5, (rp_late, fold_late) = phase(5, 300, mark("inc_late", 12))
    # REINDEX CONCURRENTLY (a new build) under writers, and an LSN target 5 s after it
    folder.paused.set()

    def reindex():
        with connect(PRIMARY) as c:
            t0 = time.time()
            c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
            took = time.time() - t0
        folder.paused.clear()
        time.sleep(5)
        with connect(PRIMARY) as c:
            return took, lsn_int(c.execute("SELECT pg_current_wal_insert_lsn()::text").fetchone()[0]), info(c)["fold"]
    paths6, (reindex_s, l6, fold_l6) = phase(6, 300, reindex)
    folder.stop()
    with connect(PRIMARY) as c:
        fold_end = info(c)["fold"]
        wait_archived(c)
    bad_p = exact(PRIMARY, ds.queries[:100])
    stop(PRIMARY)
    logs = [load_log(p) for p in paths1] + [load_log(p) for p in paths2] + [bulk_log]
    for paths in (paths3, paths4, paths5, paths6):
        logs += [load_log(p) for p in paths]
    ops = sum(len(L["xids"]) for L in logs)
    werr = sum(int(L.get("nerrors", 0)) for L in logs)
    print(f"writers: {ops} transactions logged, {werr} errors; folds {fold0} -> {fold_end} (inc_mid at fold {fold_mid}, "
          f"inc_late at {fold_late}, LSN target at {fold_l6}); folder errors {folder.errors[:3]}; archive {du(ARCHIVE)} MiB", flush=True)
    folds_ok = all(len(taken[k]["folds_during"]) >= 1 for k in ("inc_full", "inc_1", "inc_2"))
    record("incremental_primary", bad0 == [] and bad_p == [] and folds_ok and not werr, rows=ds.n, build_s=f"{build:.1f}",
           transactions=ops, writer_errors=werr, reindex_s=f"{reindex_s:.1f}", folds_total=len(folder.events),
           **{f"{k}_{f}": (len(v[f]) if f in ("folds_during", "cache_files") else v[f]) for k, v in taken.items() for f in ("s", "mib", "folds_during", "cache_files")},
           mismatched_before=len(bad0) if bad0 is not None else "no index", mismatched_end=len(bad_p) if bad_p is not None else "no index")

    def combine(*parts):
        shutil.rmtree(BACKUP, ignore_errors=True)
        t0 = time.time()
        r = subprocess.run(AS + [str(BIN / "pg_combinebackup"), "-o", str(BACKUP), *[str(x) for x in parts]], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
        if r.returncode:
            sys.exit(f"pg_combinebackup {[x.name for x in parts]} failed: {r.stdout}")
        print(f"combined {[x.name for x in parts]} in {time.time() - t0:.1f} s: {du(BACKUP)} MiB, cache files {cache_files(BACKUP)}", flush=True)

    combine(full, inc1)
    restore_and_check(ds, "incremental_mid", "recovery_target_name = 'inc_mid'\n", logs, (rp_mid - 256, rp_mid), ds.queries[:100])
    combine(full, inc1, inc2)
    restore_and_check(ds, "incremental_late", "recovery_target_name = 'inc_late'\n", logs, (rp_late - 256, rp_late), ds.queries[100:200])
    l6s = f"{l6 >> 32:X}/{l6 & 0xFFFFFFFF:X}"
    restore_and_check(ds, "incremental_lsn_after_reindex", f"recovery_target_lsn = '{l6s}'\n", logs, (l6, l6 + 1), ds.queries[200:300])
    restore_and_check(ds, "incremental_end_of_wal", "", logs, None, ds.queries[300:400])
    for d in (ARCHIVE, BACKUP, LOGS, full, inc1, inc2):
        shutil.rmtree(d, ignore_errors=True)
    drop(PRIMARY)


# ---------------------------------------------------------------- 2. a base backup of a cache being written

def racer(node, seconds, out, stop_evt):
    """On the 300k-row halfvec table: COPY 1,000 new rows and fold, again and again; every fourth round DELETE 1,000 rows
    and VACUUM (a fold with vacuum's verdict). Notes (start, end, what, fold)."""
    ds = Dataset(DS)
    rng = np.random.default_rng(5)
    events = []
    c = connect(node)
    nid, t0 = 2_000_000, time.time()
    rounds = 0
    while time.time() - t0 < seconds and not stop_evt.is_set():
        s = time.time()
        vecs = (np.asarray(ds.base[rng.integers(0, ds.n, 1000)]) + rng.normal(0, 0.02, (1000, ds.d))).astype(np.float32)
        copy_rows(c, np.arange(nid, nid + 1000, dtype=np.int32), vecs, "big", half=True)
        nid += 1000
        rounds += 1
        if rounds % 4 == 0:
            c.execute("DELETE FROM big WHERE id = ANY(%s)", (list(map(int, rng.integers(0, 300_000, 1000))),))
            c.execute("VACUUM big")
            what = "vacuum"
        else:
            c.execute("SELECT calipers_fold('big_calipers'::regclass)")
            what = "fold"
        events.append((s, time.time(), what, int(info(c, "big_calipers")["fold"])))
    out.put(events)


def t_backup(ds):
    """pg_basebackup (streamed WAL) while a 300k-row table's 190 MB cache is folded again and again: does a backup ever
    hold a half-written cache, or one newer than its WAL, that the restored node uses? Three backups at different
    rates, each started as a node and checked; a fourth with calipers.cache_in_backups = off (the restore makes the cache
    from the table)."""
    for node in (RESTORED, PRIMARY):
        drop(node)
    init(PRIMARY)
    n = 300_000
    with connect(PRIMARY) as c:
        c.execute(f"CREATE TABLE big (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        c.execute("ALTER TABLE big ALTER COLUMN embedding SET STORAGE PLAIN")
        rng = np.random.default_rng(3)
        for s in range(0, n, 50_000):
            ids = np.arange(s, s + 50_000)
            v = np.asarray(ds.base[ids % ds.n]) + (ids >= ds.n)[:, None] * rng.normal(0, 0.02, (len(ids), ds.d))
            copy_rows(c, ids.astype(np.int32), v.astype(np.float32), "big", half=True)
        t0 = time.time()
        c.execute("CREATE INDEX big_calipers ON big USING calipers (embedding halfvec_cosine_ops)")
        build = time.time() - t0
        c.execute("VACUUM ANALYZE big")
    q = ds.queries
    bad0 = exact(PRIMARY, q[:50], table="big", cast="::halfvec")
    t0 = time.time()
    with connect(PRIMARY) as c:
        c.execute("SELECT calipers_fold('big_calipers'::regclass)")  # (nothing to fold: a no-op)
        c.execute(f"INSERT INTO big SELECT 1999999, embedding FROM big WHERE id = 7")
        c.execute("SELECT calipers_fold('big_calipers'::regclass)")
    one_fold = time.time() - t0
    print(f"big: {n} rows, build {build:.1f} s, table {du(PRIMARY[0] / 'base')} MiB, cache {cache_files(PRIMARY[0])}, a fold {one_fold:.2f} s", flush=True)
    out, stop_evt = SPAWN.Queue(), SPAWN.Event()
    rp = SPAWN.Process(target=racer, args=(PRIMARY, 3600, out, stop_evt))
    rp.start()
    time.sleep(5)
    runs = [("80M", ""), ("25M", ""), ("", ""), ("40M", "off")]
    spans = []
    for i, (rate, in_backups) in enumerate(runs):
        bdir = OPS / f"bb{i}"
        shutil.rmtree(bdir, ignore_errors=True)
        if in_backups:  # new cache files go where pg_basebackup does not look (the next fold writes one there)
            with connect(PRIMARY) as c:
                c.execute(f"ALTER SYSTEM SET calipers.cache_in_backups = {in_backups}")
                c.execute("SELECT pg_reload_conf()")
            time.sleep(8)
        t_b0 = time.time()
        pg("pg_basebackup", "-h", "localhost", "-p", PRIMARY[1], "-U", "bench", "-D", bdir, "-X", "stream", "-c", "fast",
           *([f"--max-rate={rate}"] if rate else []))
        t_b1 = time.time()
        spans.append((t_b0, t_b1))
        files = cache_files(bdir)
        node = (bdir, RESTORED[1])
        with open(bdir / "postgresql.auto.conf", "a") as f:
            f.write(f"port = {RESTORED[1]}\nautovacuum = off\n")
        t0 = time.time()
        start(node)
        up_s = time.time() - t0
        with connect(node) as c:
            meta = info(c, "big_calipers")
            first_plan = plan_of(c, "big", "::halfvec")[0]
        named = [f for f in files if f[2] == meta["fold"] and f[3] == meta["nonce"] and not f[4]]
        newer = [f for f in files if f[2] is not None and f[2] > meta["fold"] and not f[4]]
        same_fold_other = [f for f in files if f[2] == meta["fold"] and f[3] != meta["nonce"] and not f[4]]
        older = [f for f in files if f[2] is not None and f[2] < meta["fold"] and not f[4]]
        temps = [f for f in files if f[4]]
        first_s, first_heap = first_query(node, q[0], "big", "::halfvec")
        took = 0.0 if first_plan == "index" else rebuilt(node, table="big", cast="::halfvec")
        bad = exact(node, q[:100], table="big", cast="::halfvec")
        lines = calipers_log(node)
        after = cache_files(bdir)
        stop(node)
        print(f"--- backup {i} (rate {rate or 'unlimited'}, cache_in_backups {in_backups or 'on'}): {t_b1 - t_b0:.1f} s; files {files}\n"
              f"    restored metapage fold {meta['fold']} nonce {meta['nonce']}; named {len(named)} newer {len(newer)} older {len(older)} "
              f"other-nonce {len(same_fold_other)} temp {len(temps)}; first plan {first_plan}\n    files after {after}\n    log:\n      "
              + "\n      ".join(lines[-12:]), flush=True)
        record(f"backup_{i}", bad is not None and not bad and not [l for l in lines if re.search(r"\b(ERROR|PANIC|WARNING)\b", l)],
               rate=rate or "unlimited", cache_in_backups=in_backups or "on", backup_s=f"{t_b1 - t_b0:.1f}", start_s=f"{up_s:.1f}",
               backup_files=len(files), named=len(named), newer_than_wal=len(newer), older=len(older), other_nonce=len(same_fold_other),
               temp_files=len(temps), temp_mib=sum(f[1] for f in temps), restored_fold=meta["fold"], first_plan=first_plan,
               first_query_s=f"{first_s:.2f}", first_query_heap_blocks=first_heap, index_ready_s=f"{took:.1f}" if took is not None else "never",
               folded_forward=len([l for l in lines if "folded the cache" in l]), rebuilt_from_table=len([l for l in lines if "again from the table" in l]),
               damaged=len([l for l in lines if "fails its checksum" in l]), mismatched=len(bad) if bad is not None else "no index",
               files_after=len(after), temp_files_after=len([f for f in after if f[4]]))
        shutil.rmtree(bdir, ignore_errors=True)
    stop_evt.set()
    events = out.get()
    rp.join()
    at = lambda t: max([f for (_, e, _, f) in events if e <= t] or [0])
    during = [at(b) - at(a) for a, b in spans]
    bad1 = exact(PRIMARY, q[:50], table="big", cast="::halfvec")
    folds = [e - s for (s, e, w, _) in events if w == "fold"]
    record("backup_primary", bad0 == [] and bad1 == [], rows=n, build_s=f"{build:.1f}", racer_rounds=len(events),
           fold_s_median=f"{np.median(folds):.2f}" if folds else "none", folds_during_backups=",".join(map(str, during)),
           mismatched_before=len(bad0) if bad0 is not None else "no index", mismatched_after=len(bad1) if bad1 is not None else "no index")
    drop(PRIMARY)


# ---------------------------------------------------------------- 2b. a file-level backup of a cache being written

def file_copy(src, dst, rate=None):
    """Copy a running cluster's directory as a file-level backup tool does between pg_backup_start and pg_backup_stop
    (rsync, pgBackRest, a copy of a storage volume): every file as it is found, at `rate` bytes a second if given; a file
    that vanishes after it was listed is skipped (rsync's "vanished file"). pg_wal's files, the replication slots,
    postmaster.pid and .opts and the server's log are left out, as the Postgres documentation advises. Temporary files are copied: such tools do not skip them. Returns (files, vanished)."""
    files = vanished = 0
    for root, dirs, names in os.walk(src):
        rel = Path(root).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        if rel in (Path("pg_wal"), Path("pg_replslot")):  # (the WAL is copied after pg_backup_stop)
            dirs[:] = []
            continue
        for n in names:
            if rel == Path(".") and n in ("postmaster.pid", "postmaster.opts", "server.log", "backup_label", "tablespace_map"):
                continue
            try:
                with open(Path(root) / n, "rb") as f, open(dst / rel / n, "wb") as g:
                    t0 = time.time()
                    done = 0
                    while chunk := f.read(4 << 20):
                        g.write(chunk)
                        done += len(chunk)
                        if rate:
                            ahead = done / rate - (time.time() - t0)
                            if ahead > 0:
                                time.sleep(ahead)
                shutil.copymode(Path(root) / n, dst / rel / n)
                files += 1
            except FileNotFoundError:
                vanished += 1
                (dst / rel / n).unlink(missing_ok=True)
    return files, vanished


def t_filecopy(ds):
    """A file-level backup (pg_backup_start, a copy of the files, pg_backup_stop, then the WAL) while a 300k-row
    table's 190 MB cache is folded again and again: the copy can catch a cache file half written, a temporary file, or
    a new file and not the old one. Does the restored node ever use a cache that does not match its WAL? Four copies at
    different rates, the last with calipers.cache_in_backups = off; each restored node is checked against a sequential
    scan. A replication slot holds the WAL from the backup's start until it is copied, and the copy takes every segment
    up to the current insert point, so the restored node replays past the backup's end."""
    for node in (RESTORED, PRIMARY):
        drop(node)
    init(PRIMARY, "max_wal_size = 256MB\nmin_wal_size = 32MB\n")  # (little WAL: the disk is shared)
    n = 300_000
    with connect(PRIMARY) as c:
        c.execute(f"CREATE TABLE big (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        c.execute("ALTER TABLE big ALTER COLUMN embedding SET STORAGE PLAIN")
        rng = np.random.default_rng(3)
        for s in range(0, n, 50_000):
            ids = np.arange(s, s + 50_000)
            v = np.asarray(ds.base[ids % ds.n]) + (ids >= ds.n)[:, None] * rng.normal(0, 0.02, (len(ids), ds.d))
            copy_rows(c, ids.astype(np.int32), v.astype(np.float32), "big", half=True)
        t0 = time.time()
        c.execute("CREATE INDEX big_calipers ON big USING calipers (embedding halfvec_cosine_ops)")
        build = time.time() - t0
        c.execute("VACUUM ANALYZE big")
    q = ds.queries
    bad0 = exact(PRIMARY, q[:50], table="big", cast="::halfvec")
    print(f"big: {n} rows, build {build:.1f} s, cache {cache_files(PRIMARY[0])}", flush=True)
    out, stop_evt = SPAWN.Queue(), SPAWN.Event()
    rp = SPAWN.Process(target=racer, args=(PRIMARY, 3600, out, stop_evt))
    rp.start()
    time.sleep(5)
    runs = [(None, ""), (80 << 20, ""), (25 << 20, ""), (40 << 20, "off")]
    spans = []
    for i, (rate, in_backups) in enumerate(runs):
        bdir = OPS / f"fc{i}"
        shutil.rmtree(bdir, ignore_errors=True)
        bdir.mkdir(parents=True)
        if in_backups:
            with connect(PRIMARY) as c:
                c.execute(f"ALTER SYSTEM SET calipers.cache_in_backups = {in_backups}")
                c.execute("SELECT pg_reload_conf()")
            time.sleep(8)
        t_b0 = time.time()
        with connect(PRIMARY) as c:
            c.execute("SELECT pg_create_physical_replication_slot(%s, true)", (f"fc{i}",))  # (a checkpoint keeps this WAL)
            first_seg = c.execute("SELECT pg_walfile_name(pg_backup_start(%s, true))", (f"fc{i}",)).fetchone()[0]
            copied, vanished = file_copy(PRIMARY[0], bdir, rate)
            files = cache_files(bdir)
            lsn, label, spcmap = c.execute("SELECT * FROM pg_backup_stop(false)").fetchone()
            last_seg = c.execute("SELECT pg_walfile_name(pg_current_wal_insert_lsn())").fetchone()[0]
            segs = 0
            for p in sorted((PRIMARY[0] / "pg_wal").iterdir()):
                if re.fullmatch(r"[0-9A-F]{24}", p.name) and first_seg <= p.name <= last_seg:
                    shutil.copy2(p, bdir / "pg_wal" / p.name)
                    segs += 1
            c.execute("SELECT pg_drop_replication_slot(%s)", (f"fc{i}",))
        (bdir / "pg_wal" / "archive_status").mkdir(exist_ok=True)
        (bdir / "backup_label").write_text(label)
        if spcmap:
            (bdir / "tablespace_map").write_text(spcmap)
        t_b1 = time.time()
        spans.append((t_b0, t_b1))
        if AS:
            subprocess.run(["chown", "-R", "vecbench:vecbench", str(bdir)], check=True)
        os.chmod(bdir, 0o700)
        node = (bdir, RESTORED[1])
        with open(bdir / "postgresql.auto.conf", "a") as f:
            f.write(f"port = {RESTORED[1]}\nautovacuum = off\n")
        t0 = time.time()
        start(node)
        up_s = time.time() - t0
        with connect(node) as c:
            meta = info(c, "big_calipers")
            first_plan = plan_of(c, "big", "::halfvec")[0]
        named = [f for f in files if f[2] == meta["fold"] and f[3] == meta["nonce"] and not f[4]]
        newer = [f for f in files if f[2] is not None and f[2] > meta["fold"] and not f[4]]
        older = [f for f in files if f[2] is not None and f[2] < meta["fold"] and not f[4]]
        temps = [f for f in files if f[4]]
        first_s, first_heap = first_query(node, q[0], "big", "::halfvec")
        took = 0.0 if first_plan == "index" else rebuilt(node, table="big", cast="::halfvec")
        bad = exact(node, q[:100], table="big", cast="::halfvec")
        lines = calipers_log(node)
        stop(node)
        print(f"--- file copy {i} (rate {rate >> 20 if rate else 'unlimited'} MiB/s, cache_in_backups {in_backups or 'on'}): "
              f"{t_b1 - t_b0:.1f} s, {copied} files, {vanished} vanished, {segs} WAL segments; cache files {files}\n"
              f"    restored metapage fold {meta['fold']} nonce {meta['nonce']}; named {len(named)} newer {len(newer)} older {len(older)} "
              f"temp {len(temps)}; first plan {first_plan}\n    log:\n      " + "\n      ".join(lines[-12:]), flush=True)
        record(f"filecopy_{i}", bad is not None and not bad and not [l for l in lines if re.search(r"\b(ERROR|PANIC)\b", l)],
               rate=f"{rate >> 20}MiB/s" if rate else "unlimited", cache_in_backups=in_backups or "on", backup_s=f"{t_b1 - t_b0:.1f}",
               start_s=f"{up_s:.1f}", files=copied, vanished=vanished, wal_segments=segs, cache_files=len(files), named=len(named),
               newer_than_wal=len(newer), older=len(older), temp_files=len(temps), temp_mib=sum(f[1] for f in temps),
               restored_fold=meta["fold"], first_plan=first_plan, first_query_s=f"{first_s:.2f}", first_query_heap_blocks=first_heap,
               index_ready_s=f"{took:.1f}" if took is not None else "never",
               folded_forward=len([l for l in lines if "folded the cache" in l]), rebuilt_from_table=len([l for l in lines if "again from the table" in l]),
               damaged=len([l for l in lines if "fails its checksum" in l]), mismatched=len(bad) if bad is not None else "no index",
               warnings=len([l for l in lines if "WARNING" in l]))
        shutil.rmtree(bdir, ignore_errors=True)
    stop_evt.set()
    events = out.get()
    rp.join()
    at = lambda t: max([f for (_, e, _, f) in events if e <= t] or [0])
    during = [at(b) - at(a) for a, b in spans]
    bad1 = exact(PRIMARY, q[:50], table="big", cast="::halfvec")
    record("filecopy_primary", bad0 == [] and bad1 == [], rows=n, build_s=f"{build:.1f}", racer_rounds=len(events),
           folds_during_copies=",".join(map(str, during)),
           mismatched_before=len(bad0) if bad0 is not None else "no index", mismatched_after=len(bad1) if bad1 is not None else "no index")
    drop(PRIMARY)

# ---------------------------------------------------------------- 3. logical replication

def lag(sub, pub_lsn, name):
    with connect(sub) as c:
        r = c.execute("SELECT latest_end_lsn::text FROM pg_stat_subscription WHERE subname = %s AND relid IS NULL", (name,)).fetchone()
    return r and r[0] and lsn_int(r[0]) >= pub_lsn


def latency(node, queries, table=T, cast=""):
    with connect(node) as c:
        c.execute("SET enable_seqscan = off")
        for q in queries[:5]:
            c.execute(f"SELECT id FROM {table} ORDER BY embedding <=> %s{cast} LIMIT 10", (q,)).fetchall()
        t0 = time.time()
        for q in queries:
            c.execute(f"SELECT id FROM {table} ORDER BY embedding <=> %s{cast} LIMIT 10", (q,)).fetchall()
        return (time.time() - t0) / len(queries) * 1000


def t_logical(ds):
    """Logical replication: a publisher with a calipers index; one subscriber whose calipers index exists before the initial
    copy (the copy fills an index built empty), another whose index is created after the copy, while a writer runs.
    Readers check the subscribers while it writes; after catch-up both must be exact and hold the publisher's rows."""
    for node in (SUB2, SUB1, PRIMARY):
        drop(node)
    small = "max_wal_size = 256MB\nmin_wal_size = 32MB\n"  # (halfvec and little WAL: the disk is shared)
    H = "::halfvec"
    init(PRIMARY, small)
    with connect(PRIMARY) as c:
        c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
        copy_rows(c, np.arange(ds.n, dtype=np.int32), np.asarray(ds.base), half=True)
        t0 = time.time()
        c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding halfvec_cosine_ops)")
        build = time.time() - t0
        c.execute(f"VACUUM ANALYZE {T}")
        c.execute(f"CREATE PUBLICATION pub FOR TABLE {T}")
    for node in (SUB1, SUB2):
        init(node, small)
        with connect(node) as c:
            c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({ds.d}))")
            c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
    with connect(SUB1) as c:
        c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding halfvec_cosine_ops)")
    t0 = time.time()
    for node, name in ((SUB1, "sub1"), (SUB2, "sub2")):
        with connect(node) as c:
            c.execute(f"CREATE SUBSCRIPTION {name} CONNECTION '{dsn(PRIMARY)}' PUBLICATION pub WITH (copy_data = true)")
    ps, paths, ev = run_writers(PRIMARY, 7, 100, 90)
    folder = Folder(PRIMARY, every=5.0, vacuum_every=20.0)
    folder.start()
    synced = {}
    while len(synced) < 2 and time.time() - t0 < 600:
        for node, name in ((SUB1, "sub1"), (SUB2, "sub2")):
            if name not in synced:
                with connect(node) as c:
                    if c.execute("SELECT srsubstate FROM pg_subscription_rel").fetchone()[0] == "r":
                        synced[name] = time.time() - t0
        time.sleep(0.5)
    with connect(SUB1) as c:
        sub1_after_copy = info(c)
    with connect(SUB2) as c:
        t1 = time.time()
        c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding halfvec_cosine_ops)")
        sub2_build = time.time() - t1
    left = max(10, 90 - (time.time() - t0) - 5)
    q = SPAWN.Queue()
    rs = [SPAWN.Process(target=reader, args=(node, left, 200 + i, T, H, q)) for i, node in enumerate((SUB1, SUB2))]
    for r in rs:
        r.start()
    for p in ps:
        p.join()
    folder.stop()
    reads = [q.get() for _ in rs]
    for r in rs:
        r.join()
    with connect(PRIMARY) as c:
        pub_lsn = lsn_int(c.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])
    t1 = time.time()
    while not (lag(SUB1, pub_lsn, "sub1") and lag(SUB2, pub_lsn, "sub2")) and time.time() - t1 < 300:
        time.sleep(0.2)
    catch_up = time.time() - t1
    pub_ids, pub_vecs = table_rows(PRIMARY, half=True)
    out = {}
    for node, name in ((SUB1, "sub1"), (SUB2, "sub2")):
        ids, vecs = table_rows(node, half=True)
        same_ids = np.array_equal(ids, pub_ids)
        same_vecs = same_ids and bool((vecs == pub_vecs).all())
        del vecs
        bad = exact(node, ds.queries[:100], cast=H)
        with connect(node) as c:
            meta = info(c)
        lines = [l for l in calipers_log(node) if re.search(r"\b(ERROR|FATAL|PANIC|WARNING)\b", l)]
        out[name] = (same_ids, same_vecs, bad, meta, len(ids), lines)
    bad_p = exact(PRIMARY, ds.queries[:100], cast=H)
    ms = {name: latency(node, ds.queries[300:400], cast=H) for node, name in ((PRIMARY, "pub"), (SUB1, "sub1"), (SUB2, "sub2"))}
    with connect(PRIMARY) as c:
        pub_meta = info(c)
    w = [load_log(p) for p in paths]
    for name, (same_ids, same_vecs, bad, meta, n, lines) in out.items():
        rd = [r for r in reads if r["node"] == (SUB1 if name == "sub1" else SUB2)[1]][0]
        print(f"--- {name}: {n} rows (publisher {len(pub_ids)}), same ids {same_ids}, same vectors {same_vecs}; index {meta}; errors {lines[:5]}", flush=True)
        record(f"logical_{name}", same_ids and same_vecs and bad == [] and rd["bad"] == 0 and rd["checked"] > 0 and not lines,
               index_made="before the initial copy" if name == "sub1" else "after the initial copy", rows=n, publisher_rows=len(pub_ids),
               same_rows=same_ids, same_vectors=same_vecs, mismatched=len(bad) if bad is not None else "no index",
               reader_checked=rd["checked"], reader_mismatched=rd["bad"], reader_errors=rd["errors"], initial_sync_s=f"{synced.get(name, -1):.1f}",
               catch_up_s=f"{catch_up:.1f}", built_rows=meta["built_rows"], fold=meta["fold"], delta_bytes=meta["delta_bytes"],
               build_after_copy_s=f"{sub2_build:.1f}" if name == "sub2" else "", built_rows_after_copy=sub1_after_copy["built_rows"] if name == "sub1" else "",
               query_ms=f"{ms[name]:.2f}", publisher_query_ms=f"{ms['pub']:.2f}", server_errors=len(lines))
    record("logical_publisher", bad_p == [], transactions=sum(len(L["xids"]) for L in w), writer_errors=sum(int(L["nerrors"]) for L in w),
           folds=len(folder.events), fold=pub_meta["fold"], mismatched=len(bad_p) if bad_p is not None else "no index", build_s=f"{build:.1f}")
    for node, name in ((SUB1, "sub1"), (SUB2, "sub2")):
        with connect(node) as c:
            c.execute(f"DROP SUBSCRIPTION {name}")
    for node in (SUB2, SUB1, PRIMARY):
        drop(node)
    shutil.rmtree(LOGS, ignore_errors=True)


# ---------------------------------------------------------------- 4. connection pooler

BOUNCER_DIR = OPS / "bouncer"


def bouncer_start():
    BOUNCER_DIR.mkdir(parents=True, exist_ok=True)
    (BOUNCER_DIR / "users.txt").write_text('"bench" ""\n')
    (BOUNCER_DIR / "pgbouncer.ini").write_text(
        f"[databases]\none = host=localhost port={PRIMARY[1]} dbname=postgres pool_size=1\n"
        f"many = host=localhost port={PRIMARY[1]} dbname=postgres pool_size=2\n\n"
        f"[pgbouncer]\nlisten_addr = 127.0.0.1\nlisten_port = {BOUNCER}\nunix_socket_dir =\nauth_type = trust\n"
        f"auth_file = {BOUNCER_DIR}/users.txt\npool_mode = transaction\nmax_client_conn = 200\ndefault_pool_size = 2\n"
        f"max_prepared_statements = 100\nadmin_users = bench\nlogfile = {BOUNCER_DIR}/pgbouncer.log\npidfile = {BOUNCER_DIR}/pgbouncer.pid\n")
    for p in BOUNCER_DIR.iterdir():
        own(p)
    own(BOUNCER_DIR)
    subprocess.run(AS + ["pgbouncer", "-d", str(BOUNCER_DIR / "pgbouncer.ini")], check=True)
    time.sleep(1)


def bouncer_stop():
    pid = BOUNCER_DIR / "pgbouncer.pid"
    if pid.exists():
        try:
            os.kill(int(pid.read_text().split()[0]), signal.SIGTERM)
        except (ProcessLookupError, ValueError):
            pass
        time.sleep(1)


def admin(cmd):
    r = subprocess.run([str(BIN / "psql"), "-X", "-A", "-t", "-h", "127.0.0.1", "-p", str(BOUNCER), "-U", "bench", "pgbouncer", "-c", cmd],
                       capture_output=True, text=True)
    return r.stdout + r.stderr


def pooled(db="many", **kw):
    c = psycopg.connect(f"host=127.0.0.1 port={BOUNCER} user=bench dbname={db}", autocommit=True, prepare_threshold=None, **kw)
    register_vector(c)
    return c


def setting(c):
    return c.execute("SELECT current_setting('calipers.probes', true), pg_backend_pid()").fetchone()


def compare_one(c, q, k=10, prepared=False):
    """In one REPEATABLE READ transaction of `c`: is the index answer the sequential scan's? (and the server pid)"""
    with c.transaction():
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
        if prepared:
            c.execute("SET LOCAL enable_seqscan = off")
            da = np.array([r[1] for r in c.execute(f"SELECT id, embedding <=> %s FROM {T} ORDER BY embedding <=> %s LIMIT {k}", (q, q), prepare=True).fetchall()])
        else:
            da = topk(c, q, k, True)[1]
        db = topk(c, q, k, False)[1]
    return len(da) == len(db) and np.allclose(da, db, atol=1e-6, rtol=0), pid


def t_pooler(ds):
    """pgbouncer in transaction pooling: exact through it; SET LOCAL calipers.probes stays in its transaction (also on a
    server connection that has not loaded pg_calipers yet); prepared statements (max_prepared_statements), including a
    generic plan made under SET LOCAL probes and one whose planned LIMIT another client's planning replaced;
    ALTER ROLE / ALTER DATABASE SET calipers.probes on new server connections."""
    bouncer_stop()
    drop(PRIMARY)
    init(PRIMARY)
    load_items(PRIMARY, ds)
    bouncer_start()
    qs = ds.queries
    fails, notes = [], {}
    # 1. default search through the pooler: 8 clients, 2 server connections, each query its own transaction
    clients = [pooled("many") for _ in range(8)]
    pids, bad = set(), 0
    for i in range(100):
        ok, pid = compare_one(clients[i % 8], qs[i])
        bad += not ok
        pids.add(pid)
    record("pooler_exact", bad == 0, queries=100, mismatched=bad, clients=8, server_connections=len(pids))
    # 2. SET LOCAL stays in its transaction; first on fresh server connections (pg_calipers not loaded there yet)
    admin("RECONNECT one")
    a, b = pooled("one"), pooled("one")
    with a.transaction():
        loaded_before = a.execute("SELECT count(*) FROM pg_settings WHERE name = 'calipers.probes'").fetchone()[0]  # (0: a fresh backend)
        a.execute("SET LOCAL calipers.probes = 1")
        pid_a = a.execute("SELECT pg_backend_pid()").fetchone()[0]
        found = [topk(a, q, 10, True)[0] for q in qs[:100]]
        inner = a.execute("SELECT current_setting('calipers.probes')").fetchone()[0]
    recall_local = float(np.mean([len(set(f) & set(map(int, g[:10]))) / 10 for f, g in zip(found, ds.gt[:100])]))
    with b.transaction():
        after_b, pid_b = setting(b)
    bad_b = sum(not compare_one(b, q)[0] for q in qs[:100])
    if recall_local >= 0.999:
        fails.append(f"SET LOCAL calipers.probes = 1 had no effect (recall {recall_local:.3f})")
    if pid_a != pid_b:
        fails.append("the two clients did not share the server connection")
    if after_b not in ("0", None) or bad_b:
        fails.append(f"after the SET LOCAL transaction: probes {after_b}, {bad_b} mismatched")
    record("pooler_set_local", not fails, calipers_loaded_before=bool(loaded_before), setting_inside=inner, recall_inside=f"{recall_local:.3f}", same_server_connection=pid_a == pid_b,
           setting_next_transaction=after_b, next_transaction_mismatched=bad_b, failures="; ".join(fails) or "none")
    # 2b. (what any GUC does in transaction pooling) a session-level SET leaks to the next client of that server connection
    a.execute("SET calipers.probes = 1")
    leaked, pid_leak = setting(b)
    bad_leak = sum(not compare_one(b, q)[0] for q in qs[:100])
    a.execute("RESET calipers.probes")
    notes["session_set_leaks"] = f"{leaked == '1'} ({bad_leak}/100 approximate)"
    # 3. prepared statements through pgbouncer's max_prepared_statements: 6 clients, 2 server connections
    fails = []
    preps = [pooled("many") for _ in range(6)]
    pbad, ppids = 0, set()
    for i in range(120):
        ok, pid = compare_one(preps[i % 6], qs[100 + i % 100], prepared=True)
        pbad += not ok
        ppids.add(pid)
    srv = admin("SHOW SERVERS")
    # a generic plan made inside a transaction with SET LOCAL calipers.probes = 1, executed in the next one
    g = pooled("one")
    sql = f"SELECT id, embedding <=> %s FROM {T} ORDER BY embedding <=> %s LIMIT 10"
    with g.transaction():
        g.execute("SET LOCAL calipers.probes = 1")
        g.execute("SET LOCAL plan_cache_mode = force_generic_plan")
        g.execute("SET LOCAL enable_seqscan = off")
        approx = [[r[0] for r in g.execute(sql, (q, q), prepare=True).fetchall()] for q in qs[200:250]]
    gbad = 0
    for q in qs[200:250]:
        with g.transaction():
            g.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            g.execute("SET LOCAL plan_cache_mode = force_generic_plan")
            g.execute("SET LOCAL enable_seqscan = off")
            da = np.array([r[1] for r in g.execute(sql, (q, q), prepare=True).fetchall()])
            db = topk(g, q, 10, False)[1]
        gbad += not np.allclose(da, db, atol=1e-6, rtol=0)
    approx_recall = float(np.mean([len(set(f) & set(map(int, gt[:10]))) / 10 for f, gt in zip(approx, ds.gt[200:250])]))
    # a prepared LIMIT 50 whose generic plan was made, then another client plans LIMIT 1 on the same index and server
    # connection, then the first executes again (the scan prepares for the LIMIT the backend planned last)
    sql50 = f"SELECT id, embedding <=> %s FROM {T} ORDER BY embedding <=> %s LIMIT 50"
    h, other = pooled("one"), pooled("one")
    lbad = 0
    for q in qs[250:280]:
        with h.transaction():
            h.execute("SET LOCAL plan_cache_mode = force_generic_plan")
            h.execute(sql50, (q, q), prepare=True).fetchall()
        with other.transaction():
            other.execute(f"SELECT id FROM {T} ORDER BY embedding <=> %s LIMIT 1", (qs[999],)).fetchall()
        with h.transaction():
            h.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            h.execute("SET LOCAL plan_cache_mode = force_generic_plan")
            h.execute("SET LOCAL enable_seqscan = off")
            da = np.array([r[1] for r in h.execute(sql50, (q, q), prepare=True).fetchall()])
            db = topk(h, q, 50, False)[1]
        lbad += not (len(da) == 50 and np.allclose(da, db, atol=1e-6, rtol=0))
    with connect(PRIMARY) as c:  # the generic plan does take the index
        c.execute(f"PREPARE p(vector) AS SELECT id FROM {T} ORDER BY embedding <=> $1 LIMIT 10")
        c.execute("SET plan_cache_mode = force_generic_plan")
        lit = "'[" + ",".join(repr(float(x)) for x in qs[0]) + "]'"
        gplan = "\n".join(r[0] for r in c.execute(f"EXPLAIN EXECUTE p({lit})").fetchall())
    record("pooler_prepared", pbad == 0 and gbad == 0 and lbad == 0 and "items_calipers" in gplan, executions=120, mismatched=pbad,
           server_connections=len(ppids), generic_after_set_local_mismatched=gbad, recall_under_set_local=f"{approx_recall:.3f}",
           limit50_after_other_limit1_mismatched=lbad, generic_plan_uses_index="items_calipers" in gplan,
           pgbouncer_servers=len([l for l in srv.splitlines() if "|" in l]))
    # 4. ALTER ROLE / ALTER DATABASE SET: server connections opened before keep their setting until pgbouncer replaces them
    fails = []
    m = [pooled("many") for _ in range(4)]
    for c in m:
        c.execute("SELECT 1")
    with connect(PRIMARY) as c:
        c.execute("ALTER ROLE bench SET calipers.probes = 32")
    old = {setting(c)[0] for c in m}
    admin("RECONNECT many")
    time.sleep(0.5)
    new = {setting(c)[0] for c in m}
    role_bad = sum(not compare_one(m[i % 4], qs[300 + i])[0] for i in range(100))
    override_bad = sum(not compare_one_with(m[i % 4], qs[300 + i], "SET LOCAL calipers.probes = 0") for i in range(100))
    with connect(PRIMARY) as c:
        c.execute("ALTER ROLE bench RESET calipers.probes")
        c.execute("ALTER DATABASE postgres SET calipers.probes = 16")
    admin("RECONNECT many")
    time.sleep(0.5)
    dbset = {setting(c)[0] for c in m}
    db_bad = sum(not compare_one(m[i % 4], qs[400 + i])[0] for i in range(100))
    with connect(PRIMARY) as c:
        c.execute("ALTER DATABASE postgres RESET calipers.probes")
    admin("RECONNECT many")
    time.sleep(0.5)
    reset = {setting(c)[0] for c in m}
    final_bad = sum(not compare_one(m[i % 4], qs[500 + i])[0] for i in range(100))
    if new != {"32"} or role_bad == 0:
        fails.append(f"ALTER ROLE SET: new connections show {new}, {role_bad} approximate")
    if dbset != {"16"} or db_bad == 0:
        fails.append(f"ALTER DATABASE SET: {dbset}, {db_bad} approximate")
    if reset - {"0", None} or final_bad or override_bad:
        fails.append(f"after RESET: {reset}, {final_bad} mismatched; SET LOCAL 0 under the role setting: {override_bad} mismatched")
    record("pooler_role_database", not fails, before_reconnect=",".join(sorted(map(str, old))), role_setting=",".join(sorted(map(str, new))),
           role_approximate=role_bad, set_local_0_mismatched=override_bad, database_setting=",".join(sorted(map(str, dbset))),
           database_approximate=db_bad, after_reset=",".join(sorted(map(str, reset))), after_reset_mismatched=final_bad,
           session_set_leaks=notes["session_set_leaks"], failures="; ".join(fails) or "none")
    for c in clients + preps + m + [a, b, g, h, other]:
        c.close()
    bouncer_stop()
    drop(PRIMARY)


def compare_one_with(c, q, first):
    with c.transaction():
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        c.execute(first)
        da = topk(c, q, 10, True)[1]
        db = topk(c, q, 10, False)[1]
    return len(da) == len(db) and np.allclose(da, db, atol=1e-6, rtol=0)


# ---------------------------------------------------------------- 5. pg_upgrade from 17

def t_upgrade(ds):
    """pg_upgrade --link from Postgres 17 (pg_calipers 0.2.0, a format 4 index) to 18.7 (the 0.3.0 library): exact after
    the upgrade (the cache made from the pages), after ALTER EXTENSION UPDATE, and after REINDEX CONCURRENTLY (format 5)."""
    if not (BIN17 / "pg_upgrade").exists() or not (BIN17.parent / "lib" / "postgresql" / "pg_calipers.so").exists():
        record("upgrade", True, skipped="no Postgres 17 build with pg_calipers")
        return
    for node, b in ((NEW18, None), (OLD17, BIN17)):
        drop(node, b)
    small = "max_wal_size = 256MB\nmin_wal_size = 32MB\n"
    init(OLD17, small, bin=BIN17)
    with connect(OLD17) as c:
        v17 = c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_calipers'").fetchone()[0]
    load_items(OLD17, ds)
    bad17 = exact(OLD17, ds.queries[:100])
    stop(OLD17, bin=BIN17)
    pg("initdb", "-D", NEW18[0], "-U", "bench", "--no-sync", "--data-checksums")
    with open(NEW18[0] / "postgresql.conf", "a") as f:
        f.write(conf(NEW18[1], small))
    t0 = time.time()
    r = subprocess.run(AS + [str(BIN / "pg_upgrade"), "-b", str(BIN17), "-B", str(BIN), "-d", str(OLD17[0]), "-D", str(NEW18[0]),
                             "-p", str(OLD17[1]), "-P", str(NEW18[1]), "-U", "bench", "--link"], capture_output=True, text=True, cwd=str(OPS))
    up_s = time.time() - t0
    if r.returncode:
        print(r.stdout[-3000:], r.stderr[-2000:])
        record("upgrade", False, error=(r.stdout + r.stderr).strip().splitlines()[-1][:200])
        return
    start(NEW18)
    with connect(NEW18) as c:
        first_plan = plan_of(c)[0]
    took = 0.0 if first_plan == "index" else rebuilt(NEW18)
    bad1 = exact(NEW18, ds.queries[:100])
    with connect(NEW18) as c:
        c.execute("ALTER EXTENSION pg_calipers UPDATE")
        v18 = c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_calipers'").fetchone()[0]
        fmt0 = info(c)["format"]  # (calipers_index_info came with 0.3.0's SQL)
    bad2 = exact(NEW18, ds.queries[100:200])
    with connect(NEW18) as c:
        c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        fmt1 = info(c)["format"]
        c.execute(f"INSERT INTO {T} VALUES (70000000, %b)", (ds.queries[700],))
    bad3 = exact(NEW18, ds.queries[200:300])
    lines = calipers_log(NEW18)
    record("upgrade", bad17 == [] and bad1 == [] and bad2 == [] and bad3 == [], old=f"17 pg_calipers {v17}", new=f"18.7 pg_calipers {v18}",
           upgrade_s=f"{up_s:.1f}", format_after_upgrade=fmt0, first_plan=first_plan, index_ready_s=f"{took:.1f}" if took is not None else "never",
           mismatched_17=len(bad17) if bad17 is not None else "no index", mismatched_after_upgrade=len(bad1) if bad1 is not None else "no index",
           mismatched_after_update=len(bad2) if bad2 is not None else "no index", format_after_reindex=fmt1,
           mismatched_after_reindex=len(bad3) if bad3 is not None else "no index", log_errors=len([l for l in lines if "ERROR" in l]))
    for node, b in ((NEW18, None), (OLD17, BIN17)):
        drop(node, b)


def t_clean(ds):
    """Stops everything this script started and removes its directory."""
    bouncer_stop()
    for node, b in ((RESTORED, None), (SUB2, None), (SUB1, None), (PRIMARY, None), (NEW18, None), (OLD17, BIN17)):
        drop(node, b)
    for p in [*OPS.glob("bb*"), *OPS.glob("fc*")]:  # (restored backups: t_backup's and t_filecopy's)
        if running((p, RESTORED[1])):
            stop((p, RESTORED[1]), "immediate")
    shutil.rmtree(OPS, ignore_errors=True)


TESTS = {"pitr": t_pitr, "incremental": t_incremental, "backup": t_backup, "filecopy": t_filecopy, "logical": t_logical, "pooler": t_pooler, "upgrade": t_upgrade, "clean": t_clean}


def main():
    names = sys.argv[1:] or list(TESTS)
    unknown = [n for n in names if n not in TESTS]
    if unknown:
        sys.exit(f"unknown tests {unknown}; tests: {' '.join(TESTS)}")
    ds = Dataset(DS)
    try:
        for n in names:
            print(f"== {n}", flush=True)
            TESTS[n](ds)
    finally:
        bouncer_stop()
        for node, b in ((RESTORED, None), (SUB2, None), (SUB1, None), (PRIMARY, None), (NEW18, None), (OLD17, BIN17)):
            if running(node, b):
                stop(node, "fast", b)
        for p in [*OPS.glob("bb*"), *OPS.glob("fc*")]:  # (a restored backup a failed test left running)
            if running((p, RESTORED[1])):
                stop((p, RESTORED[1]), "immediate")
    print("\n".join(f"{'pass' if ok else 'FAIL'}  {t}" for t, ok in results))
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
