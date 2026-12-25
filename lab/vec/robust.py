"""Does pg_calipers stay correct where a customer would push it: transactions, concurrent writes,
crashes, a streaming standby and its promotion, dump and restore, partitioned tables?

pg_calipers's default search is exact (README: the rows ORDER BY ... LIMIT returns without an
index), so every check here is strict: in one snapshot (REPEATABLE READ), the index scan's ten
distances must equal a sequential scan's, position by position. A missing, stale or invisible row
changes a distance and fails the check. No recall slack hides anything.

Each test runs on throwaway clusters of the benchmark's Postgres build ($VECBENCH_PG), on loopback
ports 28911 (primary) and 28912 (standby), under ~/vecbench/test, with fsync on, and stops them at
the end. ROBUST_DIR and ROBUST_PORT move them (to test another build beside this one).
Data: Cohere 100k (768 d, cosine). Results go to the log as `robust` rows.

Usage: python -I lab/vec/robust.py [test ...]    (default: all, in order)
Tests: setup exact mvcc concurrent crash cache replica promote dump partition files checksql
"""
import multiprocessing, os, re, shutil, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve() / "18.7" / "bin"
TEST = Path(os.environ.get("ROBUST_DIR", "~/vecbench/test")).expanduser().resolve()
PORT = int(os.environ.get("ROBUST_PORT", "28911"))  # the primary's; the standby's is the next
# How long the writers of `concurrent` and `approx` run (120 s: each adds about 370,000 rows, 1.1 GB with its
# cache and WAL; the standby of `replica` copies all of it). ROBUST_LOAD_S makes them shorter where the disk is short.
LOAD_S = float(os.environ.get("ROBUST_LOAD_S", "120"))
PRIMARY, STANDBY = (TEST / "primary", PORT), (TEST / "standby", PORT + 1)
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
DS = "cohere-100k"
T = "items"
CHECKSQL = Path(os.environ.get("ROBUST_CHECKSQL", "~/vecbench/src/pg_calipers/sql/check.sql")).expanduser()
results = []


def pg(*args, check=True):
    """A Postgres binary, as the server's user when root."""
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def dsn(node, db="postgres"):
    return f"host=localhost port={node[1]} user=bench dbname={db}"


def connect(node, db="postgres", autocommit=True):
    """(psycopg prepares a statement it has run 5 times, and Postgres then runs the prepared statement's cached plan
    whatever enable_seqscan and enable_indexscan say: so no automatic prepares here.)"""
    c = psycopg.connect(dsn(node, db), autocommit=autocommit, prepare_threshold=None)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:  # a new database: no vector type yet
        if not autocommit:
            c.rollback()
    return c


def start(node):
    pg("pg_ctl", "-D", node[0], "-l", node[0] / "server.log", "-w", "start")


def stop(node, mode="fast"):
    pg("pg_ctl", "-D", node[0], "-m", mode, "-w", "stop", check=False)


def running(node):
    return pg("pg_ctl", "-D", node[0], "status", check=False).returncode == 0


def record(test, ok, **fields):
    results.append((test, ok))
    log("robust", DS, test=test, result="pass" if ok else "FAIL", build=os.environ.get("ROBUST_LABEL", BIN.parent.parent.name), **fields)


def topk(c, q, k=10, index=True, where=""):
    """(ids, distances) of the k nearest, by the index or by a sequential scan, inside the caller's transaction."""
    sides(c, index)
    side = "index" if index else "seq"  # (a text of each side's own, so that no prepared statement serves both)
    rows = c.execute(f"/* {side} */ SELECT id, embedding <=> %s FROM {T} {where} ORDER BY embedding <=> %s LIMIT {k}", (q, q)).fetchall()
    return [r[0] for r in rows], np.array([r[1] for r in rows])


def sides(c, index):
    """The settings for one side of the check. Each side sets all three scan types: SET LOCAL lasts to the end of the
    transaction, and with every scan type disabled Postgres 18 takes the cheaper disabled path, the index scan."""
    if index:
        c.execute("SET LOCAL enable_seqscan = off")
        c.execute("SET LOCAL enable_indexscan = on")
    else:
        c.execute("SET LOCAL enable_seqscan = on")
        c.execute("SET LOCAL enable_indexscan = off")
        c.execute("SET LOCAL enable_bitmapscan = off")
        c.execute("SET LOCAL max_parallel_workers_per_gather = 0")


def check_sides(c, k=10, where=""):
    """Exits unless, in this transaction, the index side plans a calipers index scan and the other side a Seq Scan, in
    the order the check runs them."""
    q = np.zeros(768, dtype=np.float32)
    q[0] = 1
    got = []
    for index in (True, False, True, False):
        sides(c, index)
        plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id, embedding <=> %s FROM {T} {where} ORDER BY embedding <=> %s LIMIT {k}", (q, q)).fetchall())
        # (by access method, not name: a partitioned index's partitions get names of their own)
        used = re.findall(r"Index Scan using (\S+)", plan)
        ams = {r[0] for r in c.execute("SELECT am.amname FROM pg_class i JOIN pg_am am ON am.oid = i.relam WHERE i.relname = ANY(%s)", (used,)).fetchall()}
        calipers_only = bool(used) and ams == {"calipers"} and "Seq Scan" not in plan and "Disabled: true" not in plan
        got.append("index" if calipers_only else ("seq" if "Seq Scan" in plan and "Index" not in plan else plan))
    if got != ["index", "seq", "index", "seq"]:
        sys.exit(f"the check's two sides do not plan as they should: {got}")


def uses_index(c, where=""):
    q = np.zeros(768, dtype=np.float32)
    q[0] = 1
    plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id FROM {T} {where} ORDER BY embedding <=> %s LIMIT 10", (q,)).fetchall())
    used = re.findall(r"Index Scan using (\S+)", plan)
    ams = {r[0] for r in c.execute("SELECT am.amname FROM pg_class i JOIN pg_am am ON am.oid = i.relam WHERE i.relname = ANY(%s)", (used,)).fetchall()}
    return bool(used) and ams == {"calipers"}, plan


def exact(node, queries, db="postgres", k=10, where=""):
    """Queries whose index answer differs from the sequential scan's in the same snapshot."""
    bad = []
    with connect(node, db, autocommit=False) as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        used, plan = uses_index(c, where)
        if not used:
            sys.exit(f"the index scan is not used:\n{plan}")
        check_sides(c, k, where)
        for i, q in enumerate(queries):
            ia, da = topk(c, q, k, True, where)
            ib, db_ = topk(c, q, k, False, where)
            if len(da) != len(db_) or not np.allclose(da, db_, atol=1e-6, rtol=0):
                bad.append((i, ia, ib, da, db_))
        c.rollback()
    return bad


def copy_rows(c, ids, vecs, table=T):
    with c.cursor().copy(f"COPY {table} (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        d = vecs.shape[1]
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f4", d)])
        for s in range(0, len(ids), 20_000):
            x = vecs[s : s + 20_000]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, ids[s : s + len(x)], 4 + 4 * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")


def wait_replay(timeout=300):
    with connect(PRIMARY) as p:
        lsn = p.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
    with connect(STANDBY) as s:
        t0 = time.time()
        while not s.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)).fetchone()[0]:
            if time.time() - t0 > timeout:
                sys.exit("the standby did not catch up")
            time.sleep(0.2)


# ---------------------------------------------------------------- tests

def t_setup(ds):
    """A fresh primary with Cohere 100k and a calipers index."""
    for node in (STANDBY, PRIMARY):
        if node[0].exists():
            stop(node, "immediate")
    shutil.rmtree(TEST, ignore_errors=True)
    TEST.mkdir(parents=True)
    if AS:
        shutil.chown(TEST, "vecbench")
    pg("initdb", "-D", PRIMARY[0], "-U", "bench", "--no-sync", "--data-checksums")
    with open(PRIMARY[0] / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PRIMARY[1]}\nshared_buffers = 1GB\nmaintenance_work_mem = 1GB\n"
                "wal_level = replica\nmax_wal_senders = 4\nhot_standby = on\nfsync = on\nmax_connections = 50\njit = off\n")
    start(PRIMARY)
    with connect(PRIMARY) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
    with connect(PRIMARY) as c:
        c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding vector({ds.d}))")
        c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
        copy_rows(c, np.arange(ds.n, dtype=np.int32), np.asarray(ds.base))
        t0 = time.time()
        c.execute(f"CREATE INDEX {T}_calipers ON {T} USING calipers (embedding vector_cosine_ops)")
        build = time.time() - t0
        c.execute(f"VACUUM ANALYZE {T}")
    record("setup", True, rows=ds.n, build_s=f"{build:.1f}")


def t_exact(ds):
    bad = exact(PRIMARY, ds.queries[:200])
    record("exact", not bad, queries=200, mismatched=len(bad))


def t_mvcc(ds):
    """Snapshots, own writes, rollback, update, delete: each by a query that finds the row at distance 0."""
    q = ds.queries
    fails = []
    with connect(PRIMARY, autocommit=False) as a, connect(PRIMARY) as b:
        # 1. a snapshot taken before another session's insert does not see it, through the index
        a.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        topk(a, q[0])
        copy_rows(b, np.arange(10_000_000, 10_000_010, dtype=np.int32), q[:10])
        for i in range(10):
            ids, _ = topk(a, q[i])
            if 10_000_000 + i in ids:
                fails.append(f"snapshot saw a later insert ({i})")
        a.commit()
        # 2. after commit, a new transaction finds each at distance 0
        for i in range(10):
            ids, d = topk(a, q[i])
            if ids[0] != 10_000_000 + i or d[0] > 1e-6:
                fails.append(f"committed insert not first ({i}: {ids[:3]})")
        a.commit()
        # 3. own uncommitted insert is found, and gone after rollback
        a.execute(f"INSERT INTO {T} VALUES (20000000, %s)", (q[20],))
        ids, _ = topk(a, q[20])
        if ids[0] != 20_000_000:
            fails.append("own uncommitted insert not found")
        a.rollback()
        ids, _ = topk(a, q[20])
        if 20_000_000 in ids:
            fails.append("rolled-back insert returned")
        a.commit()
        # 4. update: the row is found at its new vector, and not at its old one
        old = np.array(a.execute(f"SELECT embedding FROM {T} WHERE id = 5").fetchone()[0].to_numpy())
        a.commit()
        b.execute(f"UPDATE {T} SET embedding = %s WHERE id = 5", (q[30],))
        ids, d = topk(a, q[30])
        if ids[0] != 5 or d[0] > 1e-6:
            fails.append(f"updated row not found at its new vector ({ids[:3]})")
        ids, d = topk(a, old)
        if ids and ids[0] == 5 and d[0] < 1e-6:
            fails.append("updated row found at its old vector")
        a.commit()
        # 5. delete: the true nearest of a query, deleted, is not returned, before and after vacuum
        target = int(ds.gt[40][0])
        b.execute(f"DELETE FROM {T} WHERE id = %s", (target,))
        ids, _ = topk(a, q[40])
        a.commit()
        if target in ids:
            fails.append("deleted row returned before vacuum")
        b.execute(f"VACUUM {T}")
        ids, _ = topk(a, q[40])
        a.commit()
        if target in ids:
            fails.append("deleted row returned after vacuum")
    bad = exact(PRIMARY, q[:100])
    record("mvcc", not fails and not bad, failures="; ".join(fails) or "none", mismatched=len(bad))


def writer(seed, seconds, base_n, start_id, out):
    """Random inserts (60%), updates (20%) and deletes (20%), each its own transaction."""
    rng = np.random.default_rng(seed)
    ds = Dataset(DS)
    n = {"insert": 0, "update": 0, "delete": 0, "error": 0}
    nid = start_id
    try:
        c = connect(PRIMARY)
        c.execute("SET synchronous_commit = off")
        t0 = time.time()
        while time.time() - t0 < seconds:
            r = rng.random()
            v = (ds.base[rng.integers(base_n)] + rng.normal(0, 0.01, ds.d)).astype(np.float32)
            try:
                if r < 0.6:
                    c.execute(f"INSERT INTO {T} VALUES (%s, %s)", (nid, v))
                    nid += 1
                    n["insert"] += 1
                elif r < 0.8:
                    c.execute(f"UPDATE {T} SET embedding = %s WHERE id = %s", (v, int(rng.integers(base_n))))
                    n["update"] += 1
                else:
                    c.execute(f"DELETE FROM {T} WHERE id = %s", (int(rng.integers(base_n)),))
                    n["delete"] += 1
            except psycopg.OperationalError:
                n["error"] += 1
                break
            except psycopg.Error:
                n["error"] += 1
    except psycopg.OperationalError:
        n["error"] += 1
    out.put(n)


def reader(seed, seconds, out):
    """Index against sequential scan, one snapshot at a time, while the writers run."""
    rng = np.random.default_rng(seed)
    ds = Dataset(DS)
    checked, bad, errors = 0, 0, 0
    t0 = time.time()
    try:
        c = connect(PRIMARY, autocommit=False)
        while time.time() - t0 < seconds:
            q = ds.queries[rng.integers(ds.nq)]
            try:
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                _, da = topk(c, q, 10, True)
                _, db = topk(c, q, 10, False)
                c.rollback()
                checked += 1
                bad += not np.allclose(da, db, atol=1e-6, rtol=0)
            except psycopg.OperationalError:
                errors += 1
                break
            except psycopg.Error:
                errors += 1
                c.rollback()
    except psycopg.OperationalError:
        errors += 1
    out.put({"checked": checked, "bad": bad, "errors": errors})


def load(seconds, writers=3, readers=1, start_id=1_000_000, crash_after=None):
    out = multiprocessing.Queue()
    ps = [multiprocessing.Process(target=writer, args=(i, seconds, 100_000, start_id + i * 1_000_000, out)) for i in range(writers)]
    ps += [multiprocessing.Process(target=reader, args=(100 + i, seconds, out)) for i in range(readers)]
    for p in ps:
        p.start()
    if crash_after:
        time.sleep(crash_after)
        stop(PRIMARY, "immediate")  # what a crash leaves: no checkpoint, no clean shutdown
    got = [out.get() for _ in ps]
    for p in ps:
        p.join()
    w = {k: sum(g.get(k, 0) for g in got if "insert" in g) for k in ("insert", "update", "delete", "error")}
    r = {k: sum(g.get(k, 0) for g in got if "checked" in g) for k in ("checked", "bad", "errors")}
    return w, r


def t_concurrent(ds):
    """Three writers and one reader for LOAD_S (120 s); enough inserts to cross the fold line several times."""
    w, r = load(LOAD_S)
    bad1 = exact(PRIMARY, ds.queries[:100])
    with connect(PRIMARY) as c:
        c.execute(f"VACUUM {T}")
    bad2 = exact(PRIMARY, ds.queries[100:200])
    ok = r["bad"] == 0 and not bad1 and not bad2 and r["checked"] > 0
    record("concurrent", ok, load_s=f"{LOAD_S:g}", **w, reader_checked=r["checked"], reader_mismatched=r["bad"], reader_errors=r["errors"],
           after_mismatched=len(bad1), after_vacuum_mismatched=len(bad2))


def approx_probes():
    """The fewest lists that reached 0.98 recall when the index was built (calipers_recall: measured on its own rows)."""
    with connect(PRIMARY) as c:
        table = c.execute(f"SELECT lists, recall FROM calipers_recall('{T}_calipers'::regclass) ORDER BY lists").fetchall()
    return next((l for l, r in table if r >= 0.98), table[-1][0])


def approx_check(c, q, probes, k=10):
    """One approximate search, checked in the caller's snapshot against a sequential scan: (valid, recall, why).
    Valid: k distinct rows in order of distance, each visible in the snapshot with its true distance there."""
    sides(c, True)
    c.execute(f"SET LOCAL calipers.probes = {probes}")
    rows = c.execute(f"/* approx */ SELECT id, embedding <=> %s FROM {T} ORDER BY embedding <=> %s LIMIT {k}", (q, q)).fetchall()
    ids, da = [r[0] for r in rows], np.array([r[1] for r in rows])
    _, db = topk(c, q, k, False)
    sides(c, False)
    true = dict(c.execute(f"/* rows */ SELECT id, embedding <=> %s FROM {T} WHERE id = ANY(%s)", (q, ids)).fetchall())
    why = []
    if len(ids) != k:
        why.append(f"{len(ids)} rows")
    if len(set(ids)) != len(ids):
        why.append("a row twice")
    if len(da) > 1 and np.any(np.diff(da) < -1e-6):
        why.append("out of order")
    gone = [i for i in ids if i not in true]
    if gone:
        why.append(f"rows not in the snapshot {gone[:3]}")
    off = [i for i, d in zip(ids, da) if i in true and abs(true[i] - d) > 1e-6]
    if off:
        why.append(f"distances not the rows' own {off[:3]}")
    kth = db[-1] if len(db) else np.inf
    return not why, float(np.sum(da <= kth + 1e-6)) / k, "; ".join(why)


def approx_reader(seed, seconds, probes, out):
    """Approximate searches checked against a sequential scan, one snapshot at a time, while the writers run."""
    rng = np.random.default_rng(seed)
    ds = Dataset(DS)
    checked, invalid, recalls, errors, first = 0, 0, [], 0, ""
    t0 = time.time()
    try:
        c = connect(PRIMARY, autocommit=False)
        while time.time() - t0 < seconds:
            q = ds.queries[rng.integers(ds.nq)]
            try:
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                valid, r, why = approx_check(c, q, probes)
                c.rollback()
                checked += 1
                invalid += not valid
                first = first or why
                recalls.append(r)
            except psycopg.OperationalError:
                errors += 1
                break
            except psycopg.Error:
                errors += 1
                c.rollback()
    except psycopg.OperationalError:
        errors += 1
    out.put({"checked": checked, "invalid": invalid, "recall": recalls, "errors": errors, "why": first})


def t_approx(ds):
    """calipers at the lists that reached 0.98 recall, while three writers insert, update and delete for 120 s (across
    fold lines): every answer valid in its snapshot, and recall as on the quiet table."""
    probes = approx_probes()
    with connect(PRIMARY, autocommit=False) as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        check_sides(c)
        quiet = [approx_check(c, q, probes) for q in ds.queries[:200]]
        c.rollback()
    out = multiprocessing.Queue()
    ps = [multiprocessing.Process(target=writer, args=(i, LOAD_S, 100_000, 5_000_000 + i * 1_000_000, out)) for i in range(3)]
    ps += [multiprocessing.Process(target=approx_reader, args=(200 + i, LOAD_S, probes, out)) for i in range(2)]
    for p in ps:
        p.start()
    got = [out.get() for _ in ps]
    for p in ps:
        p.join()
    w = {k: sum(g.get(k, 0) for g in got if "insert" in g) for k in ("insert", "update", "delete", "error")}
    rd = [g for g in got if "checked" in g]
    during = [x for g in rd for x in g["recall"]]
    with connect(PRIMARY, autocommit=False) as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        after = [approx_check(c, q, probes) for q in ds.queries[200:400]]
        c.rollback()
    with connect(PRIMARY) as c:
        fold = c.execute(f"SELECT fold FROM calipers_index_info('{T}_calipers'::regclass)").fetchone()[0]
    rq, rd_, ra = np.mean([x[1] for x in quiet]), np.mean(during) if during else float("nan"), np.mean([x[1] for x in after])
    invalid = sum(g["invalid"] for g in rd) + sum(not x[0] for x in quiet + after)
    why = next((g["why"] for g in rd if g["why"]), "") or next((x[2] for x in quiet + after if x[2]), "")
    ok = invalid == 0 and len(during) > 0 and rd_ >= rq - 0.02 and ra >= rq - 0.02 and sum(g["errors"] for g in rd) == 0
    record("approx", ok, probes=probes, load_s=f"{LOAD_S:g}", **w, checked=len(during) + len(quiet) + len(after), invalid=invalid, why=why or "none",
           recall_quiet=f"{rq:.4f}", recall_during=f"{rd_:.4f}", recall_after=f"{ra:.4f}", reader_errors=sum(g["errors"] for g in rd), fold=fold)


def t_crash(ds):
    """Writers running, then the server killed without a checkpoint; restarted, it must recover and stay exact."""
    w, _ = load(40, readers=0, start_id=5_000_000, crash_after=20)
    start(PRIMARY)
    bad = exact(PRIMARY, ds.queries[:200])
    with connect(PRIMARY) as c:
        n = c.execute(f"SELECT count(*) FROM {T}").fetchone()[0]
        c.execute(f"INSERT INTO {T} VALUES (30000000, %s)", (ds.queries[50],))
    with connect(PRIMARY, autocommit=False) as c:
        ids, d = topk(c, ds.queries[50])
    ok = not bad and ids[0] == 30_000_000
    record("crash", ok, inserts_before_kill=w["insert"], rows_after=n, mismatched=len(bad), insert_after_recovery="found" if ids[0] == 30_000_000 else "missing")


def cache_files(node):
    return sorted(p for p in (node[0] / "pg_calipers").rglob("*") if p.is_file()) if (node[0] / "pg_calipers").exists() else []


def rebuilt(node, timeout=300):
    """Waits until the planner takes the index again (format 5: a node with no cache prices it out while a worker
    makes the cache from the table; the EXPLAIN starts that worker). Seconds waited; exits on timeout."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        with connect(node) as c:
            if uses_index(c)[0]:
                return time.time() - t0
        time.sleep(0.5)
    sys.exit(f"the index is not used {timeout} s after its cache was lost")


def rebuild_worker(node):
    with connect(node) as c:
        r = c.execute("SELECT pid FROM pg_stat_activity WHERE backend_type LIKE 'calipers rebuild%'").fetchone()
    return r[0] if r else None


def t_cache(ds):
    """The derived cache: deleted (a worker makes it again from the table, and the planner takes a sequential scan
    meanwhile), damaged (the file that fails its checksum is not used), and its rebuild killed part way (no
    temporary file is left, and the next rebuild completes)."""
    qs = ds.queries[:100]
    stop(PRIMARY)
    files = cache_files(PRIMARY)
    shutil.rmtree(PRIMARY[0] / "pg_calipers", ignore_errors=True)
    start(PRIMARY)
    with connect(PRIMARY) as c:
        first_plan = "index" if uses_index(c)[0] else "seq scan"
    took = rebuilt(PRIMARY)
    bad1 = exact(PRIMARY, qs)
    remade = cache_files(PRIMARY)
    # damaged: overwrite 64 KiB in the middle of the largest cache file with zeros
    stop(PRIMARY)
    note, big = "no cache file", None
    if remade:
        big = max(remade, key=lambda p: p.stat().st_size)
        with open(big, "r+b") as f:
            f.seek(big.stat().st_size // 2)
            f.write(bytes(65536))
        note = f"zeroed 64 KiB of {big.name} ({big.stat().st_size >> 20} MiB)"
    start(PRIMARY)
    err = ""
    try:
        bad2 = exact(PRIMARY, qs)  # (the index plan, if the planner still takes it: the scan finds the damage)
    except SystemExit:
        bad2 = []  # (the planner already prices the index out: its sequential scan is exact)
    except psycopg.Error as e:
        bad2, err = ["error"], str(e).splitlines()[0]
    if not running(PRIMARY):
        start(PRIMARY)
    rebuilt(PRIMARY)
    bad2 += exact(PRIMARY, qs)
    # the damaged bytes must not stay in use: the file is made again (or gone), not mapped as it is
    still_damaged = False
    if big is not None and big.exists():
        with open(big, "rb") as f:
            f.seek(big.stat().st_size // 2)
            still_damaged = f.read(65536) == bytes(65536)
    # a rebuild killed part way (its chunks slowed by the test hook) leaves no temporary file behind
    stop(PRIMARY)
    shutil.rmtree(PRIMARY[0] / "pg_calipers", ignore_errors=True)
    slow = PRIMARY[0] / "calipers_slow_chunks"
    slow.write_text("")
    shutil.chown(slow, "vecbench") if os.geteuid() == 0 else None
    start(PRIMARY)
    with connect(PRIMARY) as c:
        uses_index(c)  # (starts the worker)
    pid, t0 = None, time.time()
    while pid is None and time.time() - t0 < 30:
        time.sleep(0.2)
        pid = rebuild_worker(PRIMARY)
    time.sleep(1.0)
    with connect(PRIMARY) as c:
        killed = pid is not None and c.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone()[0]
    time.sleep(1.0)
    temps = [p.name for p in cache_files(PRIMARY) if "tmp" in p.name]
    slow.unlink()
    rebuilt(PRIMARY)
    bad3 = exact(PRIMARY, qs[:20])
    record("cache_deleted", not bad1 and bool(remade) and first_plan == "seq scan", files_before=len(files), files_remade=len(remade),
           first_plan=first_plan, rebuilt_s=f"{took:.1f}", mismatched=len(bad1))
    record("cache_damaged", not bad2 and not still_damaged, damage=note, mismatched=len(bad2), error=err or "none", still_damaged=still_damaged)
    record("cache_killed", bool(killed) and not temps and not bad3, killed=bool(killed), temporary_files=" ".join(temps) or "none", mismatched_after=len(bad3))


def t_replica(ds):
    """A streaming standby made by pg_basebackup: exact on it, then after inserts (past a fold), updates, deletes and vacuum on the primary."""
    if STANDBY[0].exists():
        stop(STANDBY, "immediate")
        shutil.rmtree(STANDBY[0])
    pg("pg_basebackup", "-h", "localhost", "-p", PRIMARY[1], "-U", "bench", "-D", STANDBY[0], "-R", "-X", "stream", "-c", "fast")
    with open(STANDBY[0] / "postgresql.auto.conf", "a") as f:
        f.write(f"port = {STANDBY[1]}\n")
    start(STANDBY)
    wait_replay()
    bad0 = exact(STANDBY, ds.queries[:100])
    # changes on the primary: 12,000 inserts (rows that are exact copies of queries 200-299 among them), updates, deletes of true nearest rows
    rng = np.random.default_rng(7)
    with connect(PRIMARY) as c:
        ids = np.arange(40_000_000, 40_012_000, dtype=np.int32)
        vecs = (np.asarray(ds.base)[rng.integers(0, ds.n, 12_000)] + rng.normal(0, 0.01, (12_000, ds.d))).astype(np.float32)
        vecs[:100] = ds.queries[200:300]
        copy_rows(c, ids, vecs)
        gone = [int(ds.gt[i][0]) for i in range(300, 350)]
        c.execute(f"DELETE FROM {T} WHERE id = ANY(%s)", (gone,))
        # (a row that still exists: the concurrent test's writers delete most of the first 100,000)
        moved = c.execute(f"SELECT min(id) FROM {T}").fetchone()[0]
        c.execute(f"UPDATE {T} SET embedding = %s WHERE id = %s", (ds.queries[400], moved))
        c.execute(f"VACUUM {T}")
    wait_replay()
    fails = []
    with connect(STANDBY, autocommit=False) as s:
        for j in range(100):
            got, d = topk(s, ds.queries[200 + j])
            if got[0] != 40_000_000 + j or d[0] > 1e-6:
                fails.append(f"insert {j} not first on the standby")
        for j, g in enumerate(gone):
            got, _ = topk(s, ds.queries[300 + j])
            if g in got:
                fails.append(f"deleted {g} returned")
        got, d = topk(s, ds.queries[400])
        if got[0] != moved:
            fails.append("update not seen")
        s.rollback()
    bad1 = exact(STANDBY, ds.queries[:200])
    # another fold after the standby made its cache: more inserts and deletes, and vacuum
    with connect(PRIMARY) as c:
        copy_rows(c, np.arange(40_012_000, 40_013_000, dtype=np.int32), vecs[1000:2000] + np.float32(0.001))
        c.execute(f"DELETE FROM {T} WHERE id >= 40011000 AND id < 40011100")
        c.execute(f"VACUUM {T}")
    wait_replay()
    bad2 = exact(STANDBY, ds.queries[:50])
    # one calipers index: the standby keeps its cache and at most the one file a fold replaced (calipers.replaced_cache_keep,
    # so that a base backup taken meanwhile holds a cache), not one per fold it replayed (two or more here)
    files = cache_files(STANDBY)
    record("replica", not bad0 and not bad1 and not bad2 and not fails and 1 <= len(files) <= 2, before_mismatched=len(bad0), after_mismatched=len(bad1),
           after_second_fold_mismatched=len(bad2), failures="; ".join(fails[:5]) or "none", standby_cache_files=len(files))


def t_promote(ds):
    """Fail over: promote the standby, write to it, and it stays exact."""
    stop(PRIMARY)
    pg("pg_ctl", "-D", STANDBY[0], "-w", "promote")
    fails = []
    with connect(STANDBY) as c:
        c.execute(f"INSERT INTO {T} VALUES (50000000, %s)", (ds.queries[500],))
        c.execute(f"DELETE FROM {T} WHERE id = %s", (int(ds.gt[501][0]),))
    with connect(STANDBY, autocommit=False) as c:
        got, d = topk(c, ds.queries[500])
        if got[0] != 50_000_000:
            fails.append("insert after promotion not found")
        got, _ = topk(c, ds.queries[501])
        if int(ds.gt[501][0]) in got:
            fails.append("delete after promotion returned")
        c.rollback()
    with connect(STANDBY) as c:
        folded = c.execute(f"SELECT calipers_fold('{T}_calipers'::regclass)").fetchone()[0]
    bad = exact(STANDBY, ds.queries[:100])
    stop(STANDBY)
    start(PRIMARY)
    record("promote", not fails and not bad, failures="; ".join(fails) or "none", mismatched=len(bad), fold_result=folded)


def t_dump(ds):
    """pg_dump of the database, restored into another: the index is rebuilt and exact."""
    with connect(PRIMARY) as c:
        c.execute("DROP DATABASE IF EXISTS restored")
        c.execute("CREATE DATABASE restored")
    dump = TEST / "dump.custom"
    pg("pg_dump", "-h", "localhost", "-p", PRIMARY[1], "-U", "bench", "-Fc", "-f", dump, "postgres")
    t0 = time.time()
    pg("pg_restore", "-h", "localhost", "-p", PRIMARY[1], "-U", "bench", "-d", "restored", dump)
    secs = time.time() - t0
    bad = exact(PRIMARY, ds.queries[:100], db="restored")
    record("dump_restore", not bad, mismatched=len(bad), restore_s=f"{secs:.1f}")


def t_partition(ds):
    """A hash-partitioned table (a stand-in for shards) with a calipers index on the parent: ORDER BY ... LIMIT across partitions."""
    global T
    with connect(PRIMARY) as c:
        c.execute("DROP TABLE IF EXISTS parts")
        c.execute(f"CREATE TABLE parts (id int, embedding vector({ds.d})) PARTITION BY HASH (id)")
        for i in range(4):
            c.execute(f"CREATE TABLE parts_{i} PARTITION OF parts FOR VALUES WITH (MODULUS 4, REMAINDER {i})")
        copy_rows(c, np.arange(ds.n, dtype=np.int32), np.asarray(ds.base), table="parts")
        c.execute("CREATE INDEX parts_calipers ON parts USING calipers (embedding vector_cosine_ops)")
        c.execute("VACUUM ANALYZE parts")
    saved, T = T, "parts"
    try:
        bad = exact(PRIMARY, ds.queries[:100])
        with connect(PRIMARY) as c:
            plan = uses_index(c)[1]
    finally:
        T = saved
    record("partition", not bad, partitions=4, mismatched=len(bad), merge_append="Merge Append" in plan)


def index_files(node, relfilenode):
    """The cache files of the index with this file number (named by it, among other parts)."""
    return [p for p in cache_files(node) if str(relfilenode) in p.name.split("-")[:3]]


def t_files(ds):
    """Cache files: an index in another tablespace keeps its cache when another build sweeps the directory; the caches of
    a dropped index and of a dropped database are swept."""
    # (a standby on this host would replay the tablespace into the same directory as the primary's)
    if STANDBY[0].exists() and running(STANDBY):
        stop(STANDBY)
    ts = TEST / "tablespace"
    ts.mkdir(exist_ok=True)
    if AS:
        shutil.chown(ts, "vecbench")
    n = 20_000
    sweeps = iter(range(1, 100))

    def sweep(c):  # a build sweeps its database's cache directory
        c.execute("DROP TABLE IF EXISTS sweeper")
        c.execute(f"CREATE TABLE sweeper (id int, embedding vector({ds.d}))")
        copy_rows(c, np.arange(100, dtype=np.int32), np.asarray(ds.base[next(sweeps) * 100:][:100]), table="sweeper")
        c.execute("CREATE INDEX ON sweeper USING calipers (embedding vector_cosine_ops)")

    global T
    with connect(PRIMARY) as c:
        c.execute("DROP TABLE IF EXISTS spaced")
        c.execute("DROP TABLESPACE IF EXISTS robust_ts")
        c.execute(f"CREATE TABLESPACE robust_ts LOCATION '{ts}'")
        c.execute(f"CREATE TABLE spaced (id int PRIMARY KEY, embedding vector({ds.d})) TABLESPACE robust_ts")
        copy_rows(c, np.arange(n, dtype=np.int32), np.asarray(ds.base[:n]), table="spaced")
        c.execute("CREATE INDEX spaced_calipers ON spaced USING calipers (embedding vector_cosine_ops) TABLESPACE robust_ts")
        c.execute("VACUUM ANALYZE spaced")
        node = c.execute("SELECT pg_relation_filenode('spaced_calipers')").fetchone()[0]
        made = len(index_files(PRIMARY, node))
        sweep(c)
        kept = len(index_files(PRIMARY, node))
    saved, T = T, "spaced"
    try:
        bad = exact(PRIMARY, ds.queries[:50])
    finally:
        T = saved
    with connect(PRIMARY) as c:
        c.execute("DROP INDEX spaced_calipers")
        sweep(c)
        dropped_index = len(index_files(PRIMARY, node))
        c.execute("DROP TABLE spaced, sweeper")
        c.execute("DROP TABLESPACE robust_ts")
        c.execute("DROP DATABASE IF EXISTS dropped")
        c.execute("CREATE DATABASE dropped")
        db = c.execute("SELECT oid FROM pg_database WHERE datname = 'dropped'").fetchone()[0]
    with connect(PRIMARY, "dropped") as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
    with connect(PRIMARY, "dropped") as c:
        sweep(c)
    made_db = (PRIMARY[0] / "pg_calipers" / str(db)).exists()
    with connect(PRIMARY) as c:
        c.execute("DROP DATABASE dropped")
        sweep(c)
        c.execute("DROP TABLE sweeper")
    dropped_db = (PRIMARY[0] / "pg_calipers" / str(db)).exists()
    ok = made > 0 and kept == made and not bad and dropped_index == 0 and made_db and not dropped_db
    record("files", ok, tablespace_cache_files=f"{made}->{kept}", mismatched=len(bad), dropped_index_files=dropped_index,
           dropped_database_dir="left" if dropped_db else "removed")


def t_checksql(ds):
    """pg_calipers's own check: index scans against sequential scans through a row's whole life."""
    with connect(PRIMARY) as c:
        c.execute("DROP DATABASE IF EXISTS checksql")
        c.execute("CREATE DATABASE checksql")
    with connect(PRIMARY, "checksql") as c:
        c.execute("CREATE EXTENSION vector")
    r = subprocess.run([str(BIN / "psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", "localhost", "-p", str(PRIMARY[1]), "-U", "bench",
                        "-d", "checksql", "-f", str(CHECKSQL)], capture_output=True, text=True)
    tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
    record("check_sql", r.returncode == 0, exit=r.returncode, tail=" | ".join(tail)[:300])


TESTS = {"setup": t_setup, "exact": t_exact, "mvcc": t_mvcc, "concurrent": t_concurrent, "approx": t_approx, "crash": t_crash, "cache": t_cache,
         "replica": t_replica, "promote": t_promote, "dump": t_dump, "partition": t_partition, "files": t_files, "checksql": t_checksql}


def main():
    names = sys.argv[1:] or list(TESTS)
    unknown = [n for n in names if n not in TESTS]
    if unknown:
        sys.exit(f"unknown tests {unknown}; tests: {' '.join(TESTS)}")
    ds = Dataset(DS)
    if names[0] != "setup" and not running(PRIMARY):
        start(PRIMARY)
    try:
        for n in names:
            print(f"== {n}", flush=True)
            TESTS[n](ds)
    finally:
        for node in (STANDBY, PRIMARY):
            if node[0].exists() and running(node):
                stop(node)
    print("\n".join(f"{'pass' if ok else 'FAIL'}  {t}" for t, ok in results))
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
