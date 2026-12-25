"""Does pg_calipers stay correct, and how fast is it, when its nodes are on different machines: a synchronous standby
read right after each commit, a failover under writes and the old primary brought back with pg_rewind, a standby (and
its cascading standby) cut off while the primary folds and REINDEXes, and shards behind a coordinator? Also: a failover
while the standby makes its cache from the table (rebuildfo), what a standby does with a dropped or REINDEXed index's
cache files (dropfiles, dropleak), calipers.preload while a CREATE INDEX CONCURRENTLY waits (preloadcic), and recovery
conflicts without hot_standby_feedback (conflicts).

The "machines" are clusters on loopback; every link between them (replication, pg_basebackup, pg_rewind, postgres_fdw,
and the clients' connections) goes through a TCP proxy written here (asyncio, in a process of its own) that adds a
one-way delay to each direction, can cap bandwidth, and can cut a link (close its connections and refuse new ones) and
heal it. Postgres listens on 127.0.0.1 only; no namespaces, veth pairs or tc rules.

The checks are ops.py's and robust.py's: pg_calipers's default search is exact, so in one REPEATABLE READ snapshot an
index scan's ten distances must equal a sequential scan's, position by position (to 1e-6), each side with its own settings
(enable_indexscan, enable_bitmapscan, enable_seqscan) and its own SQL text, and the snapshot counts only if EXPLAIN in
it shows a calipers index scan on one side and a Seq Scan on the other. Here each check is one simple-protocol round
trip (BEGIN ... ROLLBACK with the vector inline: nothing is ever prepared). A node is also checked row by row: its
table must hold exactly the rows of the writers' committed transactions (the new primary's commit log decides the
transactions whose commit the writer did not see), with the vectors written.

Clusters of the benchmark's Postgres build ($VECBENCH_PG) run as the OS user vecbench on 127.0.0.1 ports 28960-28979
(nodes 28960-28962 and 28970-28973, proxies the others) under /root/vecbench/multinode (MULTINODE_DIR), fsync on,
shared_buffers 128MB, pg_calipers in shared_preload_libraries with calipers.preload = on (the README's advice for
standbys), and are stopped and removed at the end. Data: Cohere 100k (768 d, cosine). Results go to the log as
`multinode` rows; a run's details (file listings, log lines) to stdout.

Usage: python -I lab/vec/multinode.py [test ...]    (default: all, in order, then clean)
Tests: sync failover rebuildfo partition dropfiles dropleak preloadcic conflicts shards clean
       (failover, rebuildfo and partition continue on the nodes the test before leaves, or make their own; shards stands alone)
"""
import asyncio, concurrent.futures as cf, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
import ops
from ops import AS, BIN, SPAWN, cache_files, copy_rows, du, lsn_int, own, pg, running, table_rows

DIR = Path(os.environ.get("MULTINODE_DIR", "/root/vecbench/multinode")).resolve()
DS = "cohere-100k"
T, IDX = "items", "items_calipers"
# nodes: (data directory, port)
A, B, C = (DIR / "a", 28960), (DIR / "b", 28961), (DIR / "c", 28962)
SH = [(DIR / f"shard{s}", 28970 + s) for s in range(3)]
COORD = (DIR / "coord", 28973)
NODES = [A, B, C] + SH + [COORD]
# proxies: name -> (listen port, target port)
LINKS = {"a_cli": (28963, A[1]), "b_cli": (28964, B[1]), "c_cli": (28965, C[1]),
         "to_a": (28966, A[1]), "to_b": (28967, B[1]), "c_up": (28968, B[1]),
         **{f"s{s}": (28974 + s, SH[s][1]) for s in range(3)}, "coord_cli": (28977, COORD[1])}
PORT_RANGE = range(28960, 28980)
assert all(n[1] in PORT_RANGE for n in NODES) and all(p in PORT_RANGE and t in PORT_RANGE for p, t in LINKS.values())
results = []
NET = None
PROCS = []  # (every process started, stopped at the end whatever happens)
KEEP = []


def ci(port, db="postgres", app=None):
    return f"host=127.0.0.1 port={port} user=bench dbname={db} connect_timeout=5" + (f" application_name={app}" if app else "")


def link_ci(name, app=None):
    return ci(LINKS[name][0], app=app)


def connect(conninfo, autocommit=True):
    return ops.connect(conninfo, autocommit=autocommit)


def record(test, ok, **fields):
    results.append((test, ok))
    log("multinode", DS, test=test, result="pass" if ok else "FAIL", build=os.environ.get("MULTINODE_LABEL", "pg_calipers 3b33f4e"), **fields)


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- the network: a TCP proxy per link

class Link:
    def __init__(self, name, listen, target, delay, bw):
        self.name, self.listen, self.target, self.delay, self.bw = name, listen, target, delay, bw
        self.server, self.conns, self.cut, self.bytes, self.accepted, self.refused = None, set(), False, 0, 0, 0


async def _pump(link, r, w):
    """r -> w, each chunk delivered `link.delay` seconds after it was read (in order), at most `link.bw` bytes a second."""
    loop = asyncio.get_running_loop()
    q = asyncio.Queue(maxsize=256)

    async def rd():
        try:
            while True:
                data = await r.read(65536)
                if not data:
                    break
                await q.put((loop.time() + link.delay, data))
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                await q.put(None)

    task = asyncio.create_task(rd())
    free = 0.0
    try:
        while True:
            item = await q.get()
            if item is None:
                break
            due, data = item
            if link.bw:
                free = max(free, loop.time()) + len(data) / link.bw
                due = max(due, free)
            dt = due - loop.time()
            if dt > 0:
                await asyncio.sleep(dt)
            w.write(data)
            await w.drain()
            link.bytes += len(data)
    except OSError:
        pass
    finally:
        task.cancel()


async def _handle(link, cr, cw):
    if link.cut:
        link.refused += 1
        cw.transport.abort()
        return
    try:
        tr, tw = await asyncio.open_connection("127.0.0.1", link.target)
    except OSError:
        cw.transport.abort()
        return
    link.accepted += 1
    pair = (cw, tw)
    link.conns.add(pair)
    try:
        tasks = [asyncio.create_task(_pump(link, cr, tw)), asyncio.create_task(_pump(link, tr, cw))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        await asyncio.sleep(link.delay)  # (what the other direction still carries)
        for t in tasks:
            t.cancel()
    finally:
        for w in pair:
            w.transport.abort()
        link.conns.discard(pair)


async def _listen(link):
    link.server = await asyncio.start_server(lambda r, w: _handle(link, r, w), "127.0.0.1", link.listen, reuse_address=True)


async def _command(links, cmd, kw):
    if cmd == "add":
        if kw["name"] in links:  # (the caller then sets the existing one: replacing it would orphan its listener)
            raise RuntimeError(f"link {kw['name']} exists")
        link = links[kw["name"]] = Link(kw["name"], kw["listen"], kw["target"], kw.get("delay_ms", 0) / 1e3, kw.get("bw"))
        await _listen(link)
    elif cmd == "set":
        link = links[kw["name"]]
        if "delay_ms" in kw:
            link.delay = kw["delay_ms"] / 1e3
        if "bw" in kw:
            link.bw = kw["bw"]
        if "target" in kw:
            link.target = kw["target"]
    elif cmd == "cut":  # close its connections and refuse new ones (the port no longer listens)
        link = links[kw["name"]]
        link.cut = True
        if link.server:
            link.server.close()
            link.server = None
        for pair in list(link.conns):
            for w in pair:
                w.transport.abort()
    elif cmd == "heal":
        link = links[kw["name"]]
        link.cut = False
        if link.server is None:
            await _listen(link)
    elif cmd == "stats":
        return {n: dict(delay_ms=l.delay * 1e3, bw=l.bw, cut=l.cut, bytes=l.bytes, open=len(l.conns), accepted=l.accepted) for n, l in links.items()}
    return None


def proxy_main(conn):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    links = {}

    def on_cmd():
        try:
            cmd, kw = conn.recv()
        except EOFError:
            loop.stop()
            return
        if cmd == "quit":
            conn.send(("ok", None))
            loop.stop()
            return

        async def run():
            try:
                conn.send(("ok", await _command(links, cmd, kw)))
            except Exception as e:  # (to the caller)
                conn.send(("err", repr(e)))
        loop.create_task(run())

    loop.add_reader(conn.fileno(), on_cmd)
    loop.run_forever()


class Net:
    """The proxies, in a process of their own (so that the GIL of the test's own work never delays a byte)."""

    def __init__(self):
        self.conn, child = SPAWN.Pipe()
        self.proc = SPAWN.Process(target=proxy_main, args=(child,), daemon=True)
        self.proc.start()

    def call(self, cmd, **kw):
        self.conn.send((cmd, kw))
        st, res = self.conn.recv()
        if st != "ok":
            raise RuntimeError(f"proxy {cmd} {kw}: {res}")
        return res

    def add(self, name, delay_ms=0, bw=None, target=None):
        listen, tgt = LINKS[name]
        return self.call("add", name=name, listen=listen, target=target or tgt, delay_ms=delay_ms, bw=bw)

    def delay(self, names, ms):
        for n in names:
            self.call("set", name=n, delay_ms=ms)

    def target(self, name, port):
        self.call("set", name=name, target=port)

    def cut(self, name):
        self.call("cut", name=name)

    def heal(self, name):
        self.call("heal", name=name)

    def stats(self):
        return self.call("stats")

    def close(self):
        try:
            self.call("quit")
        except Exception:
            pass
        self.proc.join(5)
        if self.proc.is_alive():
            self.proc.kill()


def rtt_ms(conninfo, n=30):
    with connect(conninfo) as c:
        c.execute("SELECT 1")
        ts = []
        for _ in range(n):
            t = time.perf_counter()
            c.execute("SELECT 1").fetchone()
            ts.append((time.perf_counter() - t) * 1e3)
    return float(np.median(ts))


# ---------------------------------------------------------------- clusters

def conf(port, extra=""):
    return (f"listen_addresses = '127.0.0.1'\nunix_socket_directories = ''\nport = {port}\nshared_buffers = 128MB\n"
            "maintenance_work_mem = 256MB\nfsync = on\nmax_connections = 40\njit = off\nwal_level = replica\n"
            "max_wal_senders = 8\nmax_replication_slots = 8\nmax_wal_size = 256MB\nmin_wal_size = 32MB\n"
            "wal_keep_size = 768MB\nhot_standby = on\nhot_standby_feedback = on\nwal_log_hints = on\n"
            "wal_retrieve_retry_interval = 1s\nmax_worker_processes = 16\nshared_preload_libraries = 'pg_calipers'\n"
            "calipers.preload = on\nlog_line_prefix = '%m [%p] %b '\n" + extra)


def start(node):
    ops.start(node)


def stop(node, mode="fast"):
    if node[0].exists() and running(node):
        ops.stop(node, mode)


def drop(node):
    if node[0].exists():
        if running(node):
            ops.stop(node, "immediate")
        shutil.rmtree(node[0], ignore_errors=True)


def init(node, extra=""):
    drop(node)
    DIR.mkdir(parents=True, exist_ok=True)
    own(DIR)
    pg("initdb", "-D", node[0], "-U", "bench", "--no-sync", "--data-checksums")
    with open(node[0] / "postgresql.conf", "a") as f:
        f.write(conf(node[1], extra))
    start(node)
    with connect(ci(node[1])) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")


def auto_conf(node, text):
    """Appends to a node's postgresql.auto.conf (later lines win), as its owner."""
    p = node[0] / "postgresql.auto.conf"
    with open(p, "a") as f:
        f.write(text)
    own(p)


def reload(node):
    pg("pg_ctl", "-D", node[0], "reload")


def basebackup(link, node, app):
    """A standby of the link's target at `node`, made by pg_basebackup through the link, streaming from it."""
    drop(node)
    t0 = time.time()
    pg("pg_basebackup", "-h", "127.0.0.1", "-p", LINKS[link][0], "-U", "bench", "-D", node[0], "-X", "stream", "-c", "fast", "-R")
    took = time.time() - t0
    auto_conf(node, f"port = {node[1]}\nprimary_conninfo = '{link_ci(link, app)}'\nsynchronous_standby_names = ''\n")
    start(node)
    return took


def make_sync(primary, app):
    """The standby named `app` becomes the primary's synchronous standby (once it streams)."""
    with connect(ci(primary[1])) as c:
        c.execute(f"ALTER SYSTEM SET synchronous_standby_names = '{app}'")
        c.execute("SELECT pg_reload_conf()")
        t0 = time.time()
        while c.execute("SELECT sync_state FROM pg_stat_replication WHERE application_name = %s", (app,)).fetchone() != ("sync",):
            if time.time() - t0 > 120:
                sys.exit(f"{app} never became the synchronous standby")
            time.sleep(0.5)


def current_lsn(conninfo):
    with connect(conninfo) as c:
        return lsn_int(c.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])


def wait_replay(conninfo, lsn, timeout=600):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with connect(conninfo) as c:
                r = c.execute("SELECT pg_last_wal_replay_lsn()::text").fetchone()[0]
            if r and lsn_int(r) >= lsn:
                return time.time() - t0
        except psycopg.OperationalError:
            pass
        time.sleep(0.2)
    return None


def load(node, ds):
    with connect(ci(node[1])) as c:
        c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding vector({ds.d}))")
        c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
        copy_rows(c, np.arange(ds.n, dtype=np.int32), np.asarray(ds.base))
        t0 = time.time()
        c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding vector_cosine_ops)")
        build = time.time() - t0
        c.execute(f"VACUUM ANALYZE {T}")
    return build


def meta(conninfo):
    with connect(conninfo) as c:
        return ops.info(c)


def node_log(node, since=0, pat=r"calipers|\b(ERROR|FATAL|PANIC|WARNING)\b"):
    p = node[0] / "server.log"
    if not p.exists():
        return []
    with open(p, errors="replace") as f:
        f.seek(since)
        return [l.rstrip() for l in f if re.search(pat, l)]


def log_pos(node):
    p = node[0] / "server.log"
    return p.stat().st_size if p.exists() else 0


def interesting(lines):
    """Log lines that would worry an operator: errors, warnings, crashes; and pg_calipers's own (not its routine
    'folded the cache forward')."""
    return [l for l in lines if re.search(r"\b(ERROR|PANIC|WARNING)\b|terminated by signal|server process|checksum", l)
            and "canceling statement due to user request" not in l]


# ---------------------------------------------------------------- one round trip a check

def lit(v):
    return "'[" + ",".join(f"{float(x):.9g}" for x in v) + "]'"


INDEX_SIDE = "SET LOCAL enable_seqscan = off; SET LOCAL enable_indexscan = on; SET LOCAL enable_bitmapscan = on"
SEQ_SIDE = "SET LOCAL enable_seqscan = on; SET LOCAL enable_indexscan = off; SET LOCAL enable_bitmapscan = off; SET LOCAL max_parallel_workers_per_gather = 0"


def sets(cur):
    """Every result set of a simple-protocol multi-statement query that returned rows."""
    out = []
    while True:
        if cur.description is not None:
            out.append(cur.fetchall())
        if not cur.nextset():
            return out


def plan_kind(rows):
    plan = "\n".join(r[0] for r in rows)
    if re.search(r"Index Scan using \S*calipers", plan) and "Disabled: true" not in plan and "Seq Scan" not in plan:
        return "index"
    if "Seq Scan" in plan and "Index" not in plan:
        return "seq"
    return "other"


def check_sql(v, k=10):
    """Both sides of the exactness check, each with its EXPLAIN, in one REPEATABLE READ snapshot."""
    L = lit(v)
    q = lambda side: f"/* {side} */ SELECT id, embedding <=> {L} FROM {T} ORDER BY embedding <=> {L} LIMIT {k}"
    return (f"BEGIN ISOLATION LEVEL REPEATABLE READ; {INDEX_SIDE}; EXPLAIN {q('index')}; {q('index')}; "
            f"{SEQ_SIDE}; EXPLAIN {q('seq')}; {q('seq')}; ROLLBACK")


def one_check(c, v, k=10):
    """('ok' | 'bad' | 'noindex', index ids, seq ids, index distances, seq distances)"""
    rs = sets(c.execute(check_sql(v, k)))
    pi, ri, ps, rsq = rs
    ia, da = [r[0] for r in ri], np.array([r[1] for r in ri])
    ib, db = [r[0] for r in rsq], np.array([r[1] for r in rsq])
    if plan_kind(pi) != "index" or plan_kind(ps) != "seq":
        return "noindex", ia, ib, da, db
    same = len(da) == len(db) and np.allclose(da, db, atol=1e-6, rtol=0)
    return ("ok" if same else "bad"), ia, ib, da, db


def exact_on(conninfo, queries, wait_index=300):
    """Index against sequential scan for each query, each in its own snapshot; waits up to `wait_index` s for the
    planner to take the index (a node making its cache from the table prices it out meanwhile). Returns (checked,
    mismatched, examples, seconds waited for the index) or None if the index never planned."""
    t0 = time.time()
    with connect(conninfo) as c:
        while True:
            st = one_check(c, queries[0])[0]
            if st != "noindex":
                break
            if time.time() - t0 > wait_index:
                return None
            time.sleep(0.5)
        waited = time.time() - t0
        checked = bad = noindex = 0
        ex = []
        for i, q in enumerate(queries):
            st, ia, ib, da, db = one_check(c, q)
            if st == "noindex":
                noindex += 1
                continue
            checked += 1
            if st == "bad":
                bad += 1
                if len(ex) < 3:
                    ex.append(dict(q=i, index=ia, seq=ib, d_index=[round(x, 6) for x in da], d_seq=[round(x, 6) for x in db]))
    return checked, bad, ex, waited, noindex


def checker(conninfo, seconds, seed, out, stop_evt):
    """Exactness checks on a node, one snapshot at a time, until stopped: queries from the query set."""
    ds = Dataset(DS)
    rng = np.random.default_rng(seed)
    st = dict(checked=0, bad=0, noindex=0, errors=0, examples=[], error_examples=[])
    t0, c = time.time(), None
    while time.time() - t0 < seconds and not stop_evt.is_set():
        try:
            if c is None:
                c = connect(conninfo)
            qi = int(rng.integers(ds.nq))
            s, ia, ib, da, db = one_check(c, ds.queries[qi])
            if s == "noindex":
                st["noindex"] += 1
                time.sleep(0.05)
                continue
            st["checked"] += 1
            if s == "bad":
                st["bad"] += 1
                if len(st["examples"]) < 3:
                    st["examples"].append(dict(t=round(time.time() - t0, 1), q=qi, index=ia, seq=ib, d_index=[round(float(x), 6) for x in da], d_seq=[round(float(x), 6) for x in db]))
        except psycopg.Error as e:
            st["errors"] += 1
            if len(st["error_examples"]) < 5:
                st["error_examples"].append(f"{time.time() - t0:.1f}s {str(e).splitlines()[0][:160]}")
            try:
                if c is not None:
                    c.close()
            except Exception:
                pass
            c = None
            time.sleep(0.2)
    out.put(st)


# ---------------------------------------------------------------- writers

def ryw_writer(primary, standby, seconds, seed, out, stop_evt, maint=(3.0, 11.0)):
    """Test 1: one session writes on the primary (synchronous_commit = remote_apply), each write its own
    transaction: inserts 60%, updates 20% (a new vector), deletes 20%; after each commit, the standby must give the
    write back through a calipers index scan: the row first at distance ~0 for the vector written, a deleted row not
    among the ten nearest its last vector. A failed read is read again (50 ms, 0.5 s, 2 s later) to tell lag from
    loss. Also folds every maint[0] s and VACUUMs every maint[1] s."""
    ds = Dataset(DS)
    rng = np.random.default_rng(seed)
    st = dict(writes=0, checks=0, fails=0, late=0, noindex=0, errors=0, fail_examples=[], error_examples=[], kinds={"i": 0, "u": 0, "d": 0},
              folds=0, vacuums=0, write_ms=[], read_ms=[])
    p = connect(primary)
    p.execute("SET synchronous_commit = remote_apply")
    s = connect(standby)
    cur_vec, deleted = {}, set()
    nid = 30_000_000 + seed * 100_000
    t0 = last_fold = last_vac = time.time()
    while time.time() - t0 < seconds and not stop_evt.is_set():
        r = rng.random()
        v = (ds.base[rng.integers(ds.n)] + rng.normal(0, 0.01, ds.d)).astype(np.float32)
        if r < 0.6:
            k, i = "i", nid
            nid += 1
            sql = f"INSERT INTO {T} VALUES ({i}, {lit(v)})"
        else:
            i = int(rng.integers(ds.n))
            while i in deleted:
                i = int(rng.integers(ds.n))
            if r < 0.8:
                k, sql = "u", f"UPDATE {T} SET embedding = {lit(v)} WHERE id = {i}"
            else:
                k, sql = "d", f"DELETE FROM {T} WHERE id = {i}"
                v = cur_vec.get(i, np.asarray(ds.base[i]))
        try:
            tw = time.perf_counter()
            hit = p.execute(sql + " RETURNING id").fetchall()
            st["write_ms"].append((time.perf_counter() - tw) * 1e3)
        except psycopg.Error as e:
            st["errors"] += 1
            st["error_examples"].append(str(e).splitlines()[0][:160])
            if p.closed or p.broken:
                break
            continue
        st["writes"] += 1
        if not hit:  # (an update or delete of a row a previous phase deleted: nothing to read back)
            st["noops"] = st.get("noops", 0) + 1
            continue
        st["kinds"][k] += 1
        if k == "d":
            deleted.add(i)
            cur_vec.pop(i, None)
        else:
            cur_vec[i] = v
        L = lit(v)
        sql_r = (f"BEGIN; {INDEX_SIDE}; EXPLAIN SELECT id FROM {T} ORDER BY embedding <=> {L} LIMIT 10; "
                 f"/* ryw */ SELECT id, embedding <=> {L} FROM {T} ORDER BY embedding <=> {L} LIMIT 10; ROLLBACK")
        ok, tries = None, 0
        for wait in (0, 0.05, 0.5, 2.0):
            time.sleep(wait)
            try:
                tr = time.perf_counter()
                plan, rows = sets(s.execute(sql_r))
                if wait == 0:
                    st["read_ms"].append((time.perf_counter() - tr) * 1e3)
            except psycopg.Error as e:
                st["errors"] += 1
                st["error_examples"].append(str(e).splitlines()[0][:160])
                if s.closed or s.broken:
                    s = connect(standby)
                continue
            if plan_kind(plan) != "index":
                ok = "noindex"
                break
            ids, d = [x[0] for x in rows], [x[1] for x in rows]
            ok = (bool(ids) and ids[0] == i and d[0] < 1e-6) if k != "d" else (i not in ids)
            if ok:
                break
            tries += 1
            if len(st["fail_examples"]) < 5:
                st["fail_examples"].append(dict(t=round(time.time() - t0, 1), kind=k, id=i, wait=wait, got=ids[:3], d=[round(x, 6) for x in d[:3]]))
        if ok == "noindex":
            st["noindex"] += 1
        else:
            st["checks"] += 1
            if ok and tries:
                st["late"] += 1
            elif not ok:
                st["fails"] += 1
        now = time.time()
        try:
            if now - last_vac > maint[1]:
                p.execute(f"VACUUM {T}")
                st["vacuums"] += 1
                last_vac = last_fold = now
            elif now - last_fold > maint[0]:
                p.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
                st["folds"] += 1
                last_fold = now
        except psycopg.Error as e:
            st["errors"] += 1
            st["error_examples"].append(str(e).splitlines()[0][:160])
    for key in ("write_ms", "read_ms"):
        x = st.pop(key)
        st[key.replace("_ms", "_ms_median")] = round(float(np.median(x)), 2) if x else None
        st[key.replace("_ms", "_ms_p95")] = round(float(np.percentile(x, 95)), 2) if x else None
    st["error_examples"] = st["error_examples"][:5]
    out.put(st)


def logged_writer(targets, cur, wid, nw, rate, seconds, out_path, stop_evt, sync, maint=None, phase=0):
    """Inserts (60%), updates (20%), deletes (20%) at `rate` a second, each its own transaction (BEGIN and the write in
    one round trip, the xid read inside it; then COMMIT), logged: kind, id, xid, rows hit, vector, the node it ran on
    (an index into `targets`), and whether the COMMIT returned (acked) or the connection broke during it (unsure).
    Updates and deletes touch only base rows whose id is `wid` mod `nw`. When the connection breaks, it connects to
    targets[cur.value] again (the main process points that at the new primary on a failover). `maint`: (fold every,
    vacuum every) seconds, not logged."""
    ds = Dataset(DS)
    rng = np.random.default_rng(7000 + wid)
    kinds, ids, xids, hits, nodes, acked, ts = [], [], [], [], [], [], []
    vecs = np.empty((int(rate * seconds * 1.1) + 100, ds.d), np.float32)
    nid = 60_000_000 + phase * 1_000_000 + wid * 100_000  # (new ids of their own in each phase)
    per, errors, n = ds.n // nw, [], 0
    c, node, last_f, last_v = None, None, time.time(), time.time()
    t0 = time.time()
    while time.time() - t0 < seconds and not stop_evt.is_set() and n < len(vecs):
        if c is None:
            node = cur.value
            try:
                c = psycopg.connect(targets[node], autocommit=True, prepare_threshold=None)
                c.execute(f"SET synchronous_commit = {sync}")
            except psycopg.Error as e:
                errors.append(f"{time.time() - t0:.1f}s connect {node}: {str(e).splitlines()[0][:120]}")
                c = None
                time.sleep(0.3)
                continue
        ahead = t0 + n / rate - time.time()
        if ahead > 0:
            time.sleep(ahead)
        r = rng.random()
        v = (ds.base[rng.integers(ds.n)] + rng.normal(0, 0.01, ds.d)).astype(np.float32)
        if r < 0.6:
            k, i = "i", nid
            w = f"INSERT INTO {T} VALUES ({i}, {lit(v)}) RETURNING 1"
        elif r < 0.8:
            k, i = "u", int(rng.integers(per)) * nw + wid
            w = f"UPDATE {T} SET embedding = {lit(v)} WHERE id = {i} RETURNING 1"
        else:
            k, i = "d", int(rng.integers(per)) * nw + wid
            w = f"DELETE FROM {T} WHERE id = {i} RETURNING 1"
        try:
            (xid, hit), = sets(c.execute(f"BEGIN; WITH w AS ({w}) SELECT pg_current_xact_id()::text::bigint, (SELECT count(*) FROM w)"))[0]
        except psycopg.Error as e:  # (not committed: no COMMIT was sent)
            errors.append(f"{time.time() - t0:.1f}s write on {node}: {str(e).splitlines()[0][:120]}")
            try:
                c.close()
            except Exception:
                pass
            c = None
            time.sleep(0.2)
            continue
        try:
            c.execute("COMMIT")
            ok = True
        except psycopg.Error as e:
            errors.append(f"{time.time() - t0:.1f}s commit on {node}: {str(e).splitlines()[0][:120]}")
            ok = False
            try:
                c.close()
            except Exception:
                pass
            c = None
        if k == "i":
            nid += 1
        kinds.append(k), ids.append(i), xids.append(xid), hits.append(hit), nodes.append(node), acked.append(ok), ts.append(time.time() - t0)
        vecs[n] = v
        n += 1
        if maint and c is not None:
            now = time.time()
            try:
                if now - last_v > maint[1]:
                    c.execute(f"VACUUM {T}")
                    last_v = last_f = now
                elif now - last_f > maint[0]:
                    c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
                    last_f = now
            except psycopg.Error as e:
                errors.append(f"{time.time() - t0:.1f}s maintenance on {node}: {str(e).splitlines()[0][:120]}")
                try:
                    c.close()
                except Exception:
                    pass
                c = None
    np.savez(out_path, kinds=np.array(kinds, dtype="U1"), ids=np.array(ids, np.int64), xids=np.array(xids, np.int64),
             hits=np.array(hits, np.int64), nodes=np.array(nodes, np.int64), acked=np.array(acked, bool), ts=np.array(ts),
             vecs=vecs[:n], errors=np.array(errors[:40], dtype=object), nerrors=np.int64(len(errors)))


def run_writers(targets, cur, nw, rate, seconds, tag, sync="on", maint=None, phase=0):
    stop_evt = SPAWN.Event()
    paths = [DIR / "logs" / f"{tag}-w{w}.npz" for w in range(nw)]
    (DIR / "logs").mkdir(parents=True, exist_ok=True)
    ps = [SPAWN.Process(target=logged_writer, args=(targets, cur, w, nw, rate, seconds, str(p), stop_evt, sync, maint if w == 0 else None, phase))
          for w, p in enumerate(paths)]
    for p in ps:
        p.start()
    PROCS.extend(ps)
    KEEP.append((cur, stop_evt))  # (a Value or Event must outlive the start of the processes that use it)
    return ps, paths, stop_evt


def load_log(path):
    z = np.load(path, allow_pickle=True)
    return {k: z[k] for k in z.files}


def expected_state(ds, logs, coms, initial=None):
    """As ops.expected_state, with each log's own committed flags `coms`. The table starts as the base rows, or as
    `initial` (the first log: a snapshot of the table, as inserts that all committed)."""
    state = {} if initial is not None else {i: (-1, i) for i in range(ds.n)}
    model = 0
    for li, (L, com) in enumerate(zip(logs, coms)):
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
    return state, model


def xact_status(conninfo, xids):
    if not len(xids):
        return {}
    with connect(conninfo) as c:
        xmax = int(c.execute("SELECT pg_snapshot_xmax(pg_current_snapshot())::text::bigint").fetchone()[0])
        ask = [int(x) for x in xids if x < xmax]
        got = dict(c.execute("SELECT x, pg_xact_status(x::text::xid8) FROM unnest(%s::bigint[]) AS x", (ask,)).fetchall()) if ask else {}
    return got


def snapshot_log(conninfo):
    """The table now, as a log of inserts (the start of a row check)."""
    ids, vecs = table_rows(conninfo)
    return {"kinds": np.full(len(ids), "i"), "ids": ids, "xids": np.zeros(len(ids), np.int64), "hits": np.ones(len(ids), np.int64),
            "nodes": np.zeros(len(ids), np.int64), "acked": np.ones(len(ids), bool), "vecs": vecs}


def rows_check(ds, conninfo, logs, coms, initial=None):
    if initial is not None:
        logs, coms = [initial] + list(logs), [np.ones(len(initial["ids"]), bool)] + list(coms)
    state, model = expected_state(ds, logs, coms, initial)
    got_ids, got_vecs = table_rows(conninfo)
    missing, extra, changed = ops.compare(ds, state, logs, got_ids, got_vecs)
    return dict(rows=len(got_ids), expected_rows=len(state), missing=missing, extra=extra, changed_vectors=changed, model_mismatch=model)


def same_rows(ci1, ci2):
    a_ids, a_v = table_rows(ci1)
    b_ids, b_v = table_rows(ci2)
    same_ids = np.array_equal(a_ids, b_ids)
    return same_ids and bool((a_v == b_v).all()), len(a_ids), len(b_ids)


def files_note(node):
    """pg_calipers's files under a data directory: (relative name, MiB, fold, nonce, temporary?)."""
    return cache_files(node[0])


# ---------------------------------------------------------------- 1. synchronous standby, read your writes

def t_sync(ds):
    """A primary (A) and a synchronous standby (B, remote_apply) through 2 ms, then 20 ms, proxies; a writer on A
    reads each write back on B through a calipers index scan; a checker runs the exactness check on B meanwhile."""
    for n in (C, B, A):
        drop(n)
    for name in ("a_cli", "b_cli", "c_cli", "to_a", "to_b", "c_up"):
        NET.add(name, delay_ms=2)
    init(A)
    build = load(A, ds)
    bb = basebackup("to_a", B, "nodeb")
    make_sync(A, "nodeb")
    say(f"A loaded and indexed ({build:.1f} s), B made through the 2 ms link in {bb:.1f} s and synchronous")
    t0 = time.time()
    ex = exact_on(link_ci("b_cli"), ds.queries[:50])
    say(f"B before writes: {ex[:2]} after waiting {ex[3]:.1f} s for the index plan")
    for delay, seconds in ((2, 75), (20, 75)):
        NET.delay(["a_cli", "b_cli", "to_a"], delay)
        rtt_a, rtt_b = rtt_ms(link_ci("a_cli")), rtt_ms(link_ci("b_cli"))
        with connect(ci(A[1])) as c:
            fold0 = ops.info(c)["fold"]
        pos = log_pos(B)
        q, stop_evt = SPAWN.Queue(), SPAWN.Event()
        w = SPAWN.Process(target=ryw_writer, args=(link_ci("a_cli"), link_ci("b_cli"), seconds, delay, q, stop_evt))
        r = SPAWN.Process(target=checker, args=(link_ci("b_cli"), seconds, 100 + delay, q, stop_evt))
        w.start(), r.start()
        PROCS.extend([w, r])
        got = [q.get(timeout=seconds + 600) for _ in range(2)]
        w.join(), r.join()
        wst = [g for g in got if "writes" in g][0]
        rst = [g for g in got if "checked" in g][0]
        with connect(ci(A[1])) as c:
            fold1 = ops.info(c)["fold"]
        lsn = current_lsn(ci(A[1]))
        wait_replay(link_ci("b_cli"), lsn)
        after = exact_on(link_ci("b_cli"), ds.queries[100:200])
        same, na, nb = same_rows(ci(A[1]), link_ci("b_cli"))
        lines = interesting(node_log(B, pos))
        say(f"--- sync at {delay} ms: writer {json.dumps(wst)}\n    checker {json.dumps(rst)}\n    after: {after[:3] if after else None}; "
            f"rows A {na} B {nb} same {same}; B log: {lines[:8]}")
        ok = (wst["fails"] == 0 and wst["checks"] > 0 and rst["bad"] == 0 and rst["checked"] > 0 and after is not None and after[1] == 0 and same)
        record(f"sync_{delay}ms", ok, one_way_ms=delay, rtt_client_a_ms=f"{rtt_a:.1f}", rtt_client_b_ms=f"{rtt_b:.1f}", writes=wst["writes"],
               inserts=wst["kinds"]["i"], updates=wst["kinds"]["u"], deletes=wst["kinds"]["d"], ryw_checks=wst["checks"], ryw_fails=wst["fails"],
               ryw_late=wst["late"], ryw_noindex=wst["noindex"], write_ms_median=wst["write_ms_median"], write_ms_p95=wst["write_ms_p95"],
               read_ms_median=wst["read_ms_median"], read_ms_p95=wst["read_ms_p95"], folds=f"{fold0}->{fold1}", fold_calls=wst["folds"],
               vacuums=wst["vacuums"], writer_errors=wst["errors"], exact_checked=rst["checked"], exact_mismatched=rst["bad"],
               exact_noindex=rst["noindex"], exact_errors=rst["errors"], after_checked=after[0] if after else "no index",
               after_mismatched=after[1] if after else "no index", same_rows=same, standby_log_issues=len(lines))
    NET.delay(["a_cli", "b_cli", "to_a"], 2)


# ---------------------------------------------------------------- 2. failover under writes, then pg_rewind

def failover(ds, old, new, old_cli, new_cli, to_old, to_new, old_app, new_app, label, variant, phase):
    """`old` is the primary, `new` its synchronous standby (streaming through `to_old`). Two writers on `old`; the
    standby's link is cut; on `old`, a local session (synchronous_commit = local, as autovacuum and any job on that
    machine) deletes the true nearest rows of queries 0-99, inserts copies of queries 100-199, VACUUMs and folds, so
    the old primary's diverged timeline has folds of its own; then `old` is stopped (immediate). `new` is promoted,
    the writers move to it and it folds. Checked row by row and for exactness; then `old` is rewound from `new`
    (pg_rewind through `to_new`), started as its standby, and checked again: what happened to its cache files?"""
    cur = SPAWN.Value("i", 0)
    targets = [link_ci(old_cli), link_ci(new_cli)]
    initial = snapshot_log(link_ci(old_cli))
    ps, paths, stop_evt = run_writers(targets, cur, 2, 25, 400, f"fo-{label}", sync="on", maint=(3.0, 10.0), phase=phase)
    time.sleep(30)
    oc, nc = ci(old[1]), link_ci(new_cli)  # (oc: a session on the old primary's own machine)
    with connect(oc) as c:
        m_before = ops.info(c)
    say(f"[{label}] writers on {old[0].name} for 30 s; fold {m_before['fold']}; cutting {to_old}")
    files_old_before = files_note(old)
    NET.cut(to_old)
    cut_t = time.time()
    time.sleep(2)
    # the old primary's own timeline: local work while it is cut off (the writers' commits wait for the standby)
    gone = sorted({int(ds.gt[i][0]) for i in range(100)})
    with connect(oc) as c:
        c.execute("SET synchronous_commit = local")
        c.execute(f"WITH x AS (SELECT id FROM {T} WHERE id = ANY(%s) FOR UPDATE SKIP LOCKED) DELETE FROM {T} USING x WHERE {T}.id = x.id", (gone,))
        copy_rows(c, np.arange(50_000_000, 50_000_100, dtype=np.int32), np.asarray(ds.queries[100:200]))
        c.execute(f"VACUUM {T}")
        c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
        copy_rows(c, np.arange(50_000_100, 50_000_200, dtype=np.int32), np.asarray(ds.queries[200:300]))
        c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
        m_div = ops.info(c)
    files_old_div = files_note(old)
    diverged = {f[3] for f in files_old_div if f[3] and f[2] is not None and f[2] > m_before["fold"]}
    say(f"[{label}] {old[0].name}'s diverged timeline: fold {m_before['fold']} -> {m_div['fold']} nonce {m_div['nonce']}; files {files_old_div}")
    NET.cut(old_cli)
    stop(old, "immediate")
    # promote the standby (it no longer waits for a synchronous standby of its own)
    auto_conf(new, "synchronous_standby_names = ''\n")
    reload(new)
    t0 = time.time()
    pg("pg_ctl", "-D", new[0], "-w", "promote")
    promote_s = time.time() - t0
    with connect(nc) as c:
        xmax_new = int(c.execute("SELECT pg_snapshot_xmax(pg_current_snapshot())::text::bigint").fetchone()[0])
        m_promoted = ops.info(c)
    # status on the new primary, now, of every xid the old primary may have given out (none of its own yet)
    cur.value = 1
    say(f"[{label}] {new[0].name} promoted in {promote_s:.1f} s ({time.time() - cut_t:.1f} s after the cut), fold {m_promoted['fold']}; writers move to it")
    time.sleep(40)
    stop_evt.set()
    for p in ps:
        p.join()
    logs = [load_log(p) for p in paths]
    # which transactions committed on the new primary: those run on the old one by the status the new one gave them
    # at promotion (xids at or past its xmax then never reached it); those run on the new one by its status now
    old_x = sorted({int(x) for L in logs for x, nd in zip(L["xids"], L["nodes"]) if nd == 0})
    st_old = xact_status(nc, [x for x in old_x if x < xmax_new])
    new_x = sorted({int(x) for L in logs for x, nd in zip(L["xids"], L["nodes"]) if nd == 1})
    st_new = xact_status(nc, new_x)
    coms, acked_lost, noop_lost, unsure, unsure_committed, run_old, run_new = [], 0, 0, 0, 0, 0, 0
    for L in logs:
        com = np.array([(st_old.get(int(x)) == "committed" if x < xmax_new else False) if nd == 0 else st_new.get(int(x)) == "committed"
                        for x, nd in zip(L["xids"], L["nodes"])], dtype=bool)
        # (an update or delete that hit no row wrote no WAL before its commit record, so its COMMIT did not wait for
        # the synchronous standby: Postgres's rule, and harmless; counted apart)
        noop = L["hits"] == 0
        acked_lost += int((L["acked"] & ~com & ~noop).sum())
        noop_lost += int((L["acked"] & ~com & noop).sum())
        unsure += int((~L["acked"]).sum())
        unsure_committed += int((~L["acked"] & com).sum())
        run_old += int((L["nodes"] == 0).sum())
        run_new += int((L["nodes"] == 1).sum())
        coms.append(com)
    rc = rows_check(ds, nc, logs, coms, initial)
    del initial
    ex_new = exact_on(nc, ds.queries[:100])
    with connect(nc) as c:
        m_new = ops.info(c)
    werr = [e for L in logs for e in L["errors"]]
    say(f"[{label}] new primary {new[0].name}: {run_old} transactions logged on the old, {run_new} on the new; acked lost {acked_lost} (no-ops {noop_lost}), "
        f"unsure {unsure} ({unsure_committed} committed); rows {rc}; exact {ex_new[:3] if ex_new else None}; fold {m_new['fold']} "
        f"nonce {m_new['nonce']}\n    writer errors ({sum(int(L['nerrors']) for L in logs)}): {werr[:6]}")
    ok_new = (acked_lost == 0 and not (rc["missing"] or rc["extra"] or rc["changed_vectors"] or rc["model_mismatch"]) and ex_new is not None and ex_new[1] == 0)
    record(f"failover_{label}", ok_new, variant=variant, transactions_old=run_old, transactions_new=run_new, acked_lost=acked_lost, acked_noop_not_replicated=noop_lost, unsure=unsure,
           unsure_committed=unsure_committed, promote_s=f"{promote_s:.1f}", **rc, exact_checked=ex_new[0] if ex_new else "no index",
           exact_mismatched=ex_new[1] if ex_new else "no index", exact_wait_s=f"{ex_new[3]:.1f}" if ex_new else "", fold_at_cut=m_before["fold"],
           old_diverged_fold=m_div["fold"], new_fold=m_new["fold"], writer_errors=len(werr))
    # pg_rewind the old primary from the new one, through the link to it, and start it as its standby
    NET.heal(old_cli)
    files_before_rewind = files_note(old)
    t0 = time.time()
    rw = pg("pg_rewind", "-D", old[0], f"--source-server={link_ci(to_new)}", "-R", "--progress", "--debug", check=False)
    rewind_s = time.time() - t0
    rewind_out = (rw.stdout + rw.stderr).strip().splitlines()
    rewind_calipers = [l for l in rewind_out if "pg_calipers" in l and "received chunk" not in l]
    need = [re.search(r"need to copy (\d+) MB \(total source directory size is (\d+) MB\)", l) for l in rewind_out]
    need = [m for m in need if m]
    rewind_out = [l for l in rewind_out if "debug" not in l] or rewind_out
    files_after_rewind = files_note(old)
    copied_cache_mib = round(sum(f[1] for f in files_after_rewind if any(f[0] in l and "(COPY)" in l for l in rewind_calipers)), 1)
    if rw.returncode:
        say(f"[{label}] pg_rewind failed: {rewind_out[-10:]}")
        record(f"rewind_{label}", False, variant=variant, error=rewind_out[-1][:200] if rewind_out else "")
        return False
    auto_conf(old, f"port = {old[1]}\nprimary_conninfo = '{link_ci(to_new, old_app)}'\nsynchronous_standby_names = ''\n")
    NET.heal(to_old)  # (back up, though nothing uses it now)
    pos = log_pos(old)
    start(old)
    lsn = current_lsn(nc)
    caught = wait_replay(link_ci(old_cli), lsn)
    with connect(oc) as c:
        m_old = ops.info(c)
        first_plan = ops.plan_of(c)[0]
    ex_old = exact_on(link_ci(old_cli), ds.queries[:100])
    files_after_start = files_note(old)
    same1, n_new, n_old = same_rows(nc, link_ci(old_cli))
    # it follows: more writes and folds on the new primary
    ps, paths2, stop_evt = run_writers([link_ci(new_cli)], SPAWN.Value("i", 0), 2, 25, 20, f"fo-{label}-after", sync="on", maint=(2.0, 8.0), phase=phase + 1)
    for p in ps:
        p.join()
    lsn = current_lsn(nc)
    wait_replay(link_ci(old_cli), lsn)
    ex_old2 = exact_on(link_ci(old_cli), ds.queries[100:200])
    same2, n_new2, n_old2 = same_rows(nc, link_ci(old_cli))
    lines = node_log(old, pos)
    issues = interesting(lines)
    files_end = files_note(old)
    # cache files on the rewound node that are not the new timeline's: a nonce the new primary's history lacks
    with connect(nc) as c:
        m_end = ops.info(c)
    say(f"[{label}] pg_rewind {rewind_s:.1f} s: {rewind_out[-3:]}\n    files before rewind {files_before_rewind}\n    after rewind {files_after_rewind}\n"
        f"    pg_rewind's actions on pg_calipers: {rewind_calipers[:12]}\n    after start {files_after_start}\n    at the end {files_end}\n    rewound metapage fold {m_old['fold']} nonce {m_old['nonce']} "
        f"(new primary then {m_end['fold']}); first plan {first_plan}; exact {ex_old[:3] if ex_old else None} after {ex_old[3] if ex_old else None} s; "
        f"rows same {same1} ({n_old}/{n_new}); after more writes exact {ex_old2[:3] if ex_old2 else None}, same {same2}\n    log:\n      "
        + "\n      ".join(lines[-25:]))
    ok = (ex_old is not None and ex_old[1] == 0 and ex_old2 is not None and ex_old2[1] == 0 and same1 and same2 and not issues)
    record(f"rewind_{label}", ok, variant=variant, rewind_s=f"{rewind_s:.1f}", rewind_copy_mib=need[0][1] if need else "?",
           source_dir_mib=need[0][2] if need else "?", cache_files_copied_mib=copied_cache_mib,
           cache_files_removed=len([l for l in rewind_calipers if "(REMOVE)" in l and l.rstrip().endswith(".seg (REMOVE)")]), catch_up_s=f"{caught:.1f}" if caught is not None else "never",
           files_before=len(files_before_rewind), files_after_rewind=len(files_after_rewind), files_end=len(files_end),
           diverged_files_kept=len([f for f in files_after_rewind if f[3] in diverged]), diverged_files_at_end=len([f for f in files_end if f[3] in diverged]),
           first_plan=first_plan, exact_checked=ex_old[0] if ex_old else "no index", exact_mismatched=ex_old[1] if ex_old else "no index",
           index_wait_s=f"{ex_old[3]:.1f}" if ex_old else "", same_rows=same1, rows=n_old, after_writes_exact_mismatched=ex_old2[1] if ex_old2 else "no index",
           after_writes_same_rows=same2, folded_forward=len([l for l in lines if "folded the cache" in l]),
           rebuilt_from_table=len([l for l in lines if "again from the table" in l or "made from the table" in l]), log_issues=len(issues))
    if issues:
        say(f"[{label}] log issues on the rewound node: {issues[:10]}")
    return ok


def t_failover(ds):
    """Round 1: A (primary) fails over to B; A is rewound and follows B. Round 2, with calipers.cache_in_backups = off
    on both (cache files in pg_calipers/pgsql_tmp, which pg_rewind skips, so the rewound node keeps its own): B fails
    back to A, and B is rewound."""
    if not (running(A) and running(B)):
        t_sync_setup_only(ds)
    failover(ds, A, B, "a_cli", "b_cli", "to_a", "to_b", "nodea", "nodeb", "a_to_b", "pg_calipers in PGDATA (copied by pg_rewind)", 1)
    # A now streams from B; make it synchronous, and move new cache files where pg_rewind does not look
    with connect(ci(B[1])) as c:
        c.execute("ALTER SYSTEM SET synchronous_standby_names = 'nodea'")
        c.execute("ALTER SYSTEM SET calipers.cache_in_backups = off")
        c.execute("SELECT pg_reload_conf()")
    auto_conf(A, "calipers.cache_in_backups = off\n")
    reload(A)
    time.sleep(2)
    with connect(ci(B[1])) as c:
        copy_rows(c, np.arange(51_000_000, 51_000_050, dtype=np.int32), np.asarray(ds.queries[300:350]))
        c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
    wait_replay(link_ci("a_cli"), current_lsn(ci(B[1])))
    exact_on(link_ci("a_cli"), ds.queries[:5])  # (A folds its cache forward, into pgsql_tmp)
    say(f"round 2 setup: B files {files_note(B)}; A files {files_note(A)}")
    failover(ds, B, A, "b_cli", "a_cli", "to_b", "to_a", "nodeb", "nodea", "b_to_a", "cache_in_backups = off (files in pg_calipers/pgsql_tmp)", 3)


def t_sync_setup_only(ds):
    for n in (C, B, A):
        drop(n)
    for name in ("a_cli", "b_cli", "c_cli", "to_a", "to_b", "c_up"):
        try:
            NET.add(name, delay_ms=2)
        except RuntimeError:
            NET.delay([name], 2)
    init(A)
    load(A, ds)
    basebackup("to_a", B, "nodeb")
    make_sync(A, "nodeb")


# ---------------------------------------------------------------- 2b. failover while the standby makes its cache

def t_rebuildfo(ds):
    """A REINDEX CONCURRENTLY on the primary gives the standby a build it has no cache of, which it makes from the
    table (calipers.preload starts that; the test hook file calipers_slow_chunks makes each chunk hold 1.5 s longer).
    While that rebuild runs, the standby's link is cut and it is promoted, and at once (through its client proxy)
    the true nearest rows of queries 0-49 are deleted and VACUUMed (vacuum's verdict without a cache, ctids freed),
    copies of queries 50-99 inserted (into the freed ctids, as like as not), a fold forced, and again. When the
    rebuild is done (it began on a standby, it ends on a primary), the new primary must answer exactly."""
    if not (running(A) and running(B)):
        t_sync_setup_only(ds)
    roles = {}
    for n in (A, B):
        with connect(ci(n[1])) as c:
            roles[n] = c.execute("SELECT pg_is_in_recovery()").fetchone()[0]
    P = [n for n, r in roles.items() if not r][0]
    S = [n for n, r in roles.items() if r][0]
    s_cli, s_up = ("b_cli", "to_a") if S == B else ("a_cli", "to_b")
    with connect(ci(P[1])) as c:
        c.execute("ALTER SYSTEM SET synchronous_standby_names = ''")
        c.execute("SELECT pg_reload_conf()")
    slow = S[0] / "calipers_slow_chunks"
    slow.write_text("")
    own(slow)
    pos = log_pos(S)
    with connect(ci(P[1])) as c:
        c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        gen = ops.info(c)["generation"]
    wait_replay(link_ci(s_cli), current_lsn(ci(P[1])))
    t0, state = time.time(), None
    with connect(link_ci(s_cli)) as c:
        while time.time() - t0 < 60:
            c.execute(f"EXPLAIN SELECT id FROM {T} ORDER BY embedding <=> %s LIMIT 10", (ds.queries[0],))  # (starts it, should preload not have)
            state = c.execute("SELECT state, phase, rows_done, rows_total FROM calipers_rebuilds").fetchall()
            if any(r[2] and r[2] > 0 for r in state if r[0] not in ("done", "failed")) or any(r[1] not in (None, "", "starting") and r[0] == "running" for r in state):
                break
            time.sleep(0.2)
    say(f"rebuildfo: standby {S[0].name} rebuilding build {gen}: {state} after {time.time() - t0:.1f} s; cutting and promoting it")
    NET.cut(s_up)
    pg("pg_ctl", "-D", S[0], "-w", "promote")
    t_prom = time.time()
    steps = []
    gone = sorted({int(ds.gt[i][0]) for i in range(50)})
    with connect(link_ci(s_cli)) as c:
        steps.append(("promoted", c.execute("SELECT state, phase, rows_done FROM calipers_rebuilds").fetchall()))
        c.execute(f"DELETE FROM {T} WHERE id = ANY(%s)", (gone,))
        c.execute(f"VACUUM {T}")
        steps.append(("deleted+vacuum", c.execute("SELECT state, phase, rows_done FROM calipers_rebuilds").fetchall(), ops.info(c)["fold"]))
        copy_rows(c, np.arange(52_000_000, 52_000_050, dtype=np.int32), np.asarray(ds.queries[50:100]))
        c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
        steps.append(("inserted+fold", c.execute("SELECT state, phase, rows_done FROM calipers_rebuilds").fetchall(), ops.info(c)["fold"]))
        gone2 = [int(x) for x in range(52_000_000, 52_000_010)]
        c.execute(f"DELETE FROM {T} WHERE id = ANY(%s)", (gone2,))
        c.execute(f"VACUUM {T}")
        copy_rows(c, np.arange(52_000_100, 52_000_110, dtype=np.int32), np.asarray(ds.queries[50:60]) * np.float32(1.0001))
        steps.append(("again", c.execute("SELECT state, phase, rows_done FROM calipers_rebuilds").fetchall(), ops.info(c)["fold"]))
        # and on while the rebuild reads: a true nearest row deleted and VACUUMed, a query's copy inserted, every third
        # round a fold, every 0.25 s
        extra_gone, extra_new, r = [], [], 0
        while r < 60 and any(x[0] == "running" for x in c.execute("SELECT state FROM calipers_rebuilds").fetchall()):
            g = int(ds.gt[100 + r][0])
            c.execute(f"DELETE FROM {T} WHERE id = %s", (g,))
            c.execute(f"VACUUM {T}")
            copy_rows(c, np.array([52_001_000 + r], dtype=np.int32), np.asarray(ds.queries[160 + r:161 + r]))
            if r % 3 == 2:
                c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
            extra_gone.append((100 + r, g))
            extra_new.append((160 + r, 52_001_000 + r))
            r += 1
            time.sleep(0.25)
        steps.append(("rounds during the rebuild", r, c.execute("SELECT state, phase, rows_done FROM calipers_rebuilds").fetchall(), ops.info(c)["fold"]))
    writes_s = time.time() - t_prom
    slow.unlink()
    ex = exact_on(link_ci(s_cli), ds.queries[:200], wait_index=600)
    fails = []
    with connect(link_ci(s_cli)) as c:
        for j in range(10, 50):
            st, ia, ib, da, db = one_check(c, ds.queries[50 + j])
            if st != "ok" or ia[0] != 52_000_000 + j or da[0] > 1e-6:
                fails.append(f"copy of query {50 + j}: {st} {ia[:2]}")
        for j in range(10):
            st, ia, ib, da, db = one_check(c, ds.queries[50 + j])
            if st != "ok" or ia[0] != 52_000_100 + j:
                fails.append(f"re-inserted copy of query {50 + j}: {st} {ia[:2]}")
        for i, g in zip(range(50), [int(ds.gt[i][0]) for i in range(50)]):
            st, ia, *_ = one_check(c, ds.queries[i])
            if g in ia:
                fails.append(f"deleted row {g} returned")
        for qi, g in extra_gone:
            st, ia, *_ = one_check(c, ds.queries[qi])
            if st != "ok" or g in ia:
                fails.append(f"row {g} deleted during the rebuild: {st}, returned {g in ia}")
        for qi, nid in extra_new:
            st, ia, *_ = one_check(c, ds.queries[qi])
            if st != "ok" or ia[0] != nid:
                fails.append(f"copy {nid} of query {qi} inserted during the rebuild: {st} {ia[:2]}")
        final = c.execute("SELECT state, phase, rows_done, rows_total, failures FROM calipers_rebuilds").fetchall()
        m = ops.info(c)
    lines = node_log(S, pos)
    issues = interesting(lines)
    say(f"rebuildfo: writes on the new primary took {writes_s:.1f} s: {steps}\n    exact {ex[:3] if ex else None} (index after {ex[3] if ex else None} s); "
        f"fails {fails[:5]}; rebuilds {final}; fold {m['fold']}\n    log:\n      " + "\n      ".join(lines[-20:]))
    record("rebuild_during_failover", ex is not None and ex[1] == 0 and not fails and not issues, rebuild_at_promotion=str(steps[0][1])[:80],
           writes_s=f"{writes_s:.1f}", rounds_during_rebuild=len(extra_new), targeted_checks=100 + len(extra_gone) + len(extra_new),
           exact_checked=ex[0] if ex else "no index", exact_mismatched=ex[1] if ex else "no index",
           index_wait_s=f"{ex[3]:.1f}" if ex else "", targeted_failures=len(fails), fold=m["fold"], log_issues=len(issues),
           log_issue_kinds=";".join(sorted({l.split("ERROR:")[-1].strip()[:60] for l in issues}))[:200],
           rebuild_lines=len([l for l in lines if "rebuil" in l or "from the table" in l]))
    stop(P, "immediate")  # (the old primary, cut off: not used again)
    NET.heal(s_up)


# ---------------------------------------------------------------- 3. partition and heal

def t_partition(ds):
    """The primary P and its standby S (async now) from the failover test, and a cascading standby C of S (through
    its own proxy). A writer on P folds every second; S's link is cut for about 80 s, during which P folds some 60
    times, VACUUMs, and runs REINDEX INDEX CONCURRENTLY; healed, S catches up (a new build: it makes the cache from
    the table); C's link is cut for 20 s after S's heals. A checker runs the exactness check on S throughout. At
    the end S and C must hold P's rows and answer exactly."""
    # who is primary now?
    roles = {}
    for n in (A, B):
        if running(n):
            with connect(ci(n[1])) as c:
                roles[n] = c.execute("SELECT pg_is_in_recovery()").fetchone()[0]
    prim = [n for n, rec in roles.items() if not rec]
    stby = [n for n, rec in roles.items() if rec]
    if len(prim) != 1 or len(stby) != 1:
        t_sync_setup_only(ds)
        prim, stby = [A], [B]
    P, S = prim[0], stby[0]
    p_cli, s_cli = ("a_cli", "b_cli") if P == A else ("b_cli", "a_cli")
    s_up = "to_a" if P == A else "to_b"
    with connect(ci(P[1])) as c:
        c.execute("ALTER SYSTEM SET synchronous_standby_names = ''")
        c.execute("SELECT pg_reload_conf()")
    NET.target("c_up", S[1])
    NET.delay(["a_cli", "b_cli", "c_cli", "to_a", "to_b", "c_up"], 2)
    bb = basebackup("c_up", C, "nodec")
    wait_replay(link_ci("c_cli"), current_lsn(ci(P[1])))
    say(f"partition: P = {P[0].name}, S = {S[0].name}, C (cascading from S) made in {bb:.1f} s")
    with connect(ci(P[1])) as c:
        m0 = ops.info(c)
    pos_s, pos_c = log_pos(S), log_pos(C)
    cur = SPAWN.Value("i", 0)
    initial = snapshot_log(link_ci(p_cli))
    ps, paths, stop_evt = run_writers([link_ci(p_cli)], cur, 1, 40, 400, "part", sync="local", maint=(1.0, 9.0), phase=5)
    q, cstop = SPAWN.Queue(), SPAWN.Event()
    chk = SPAWN.Process(target=checker, args=(link_ci(s_cli), 1000, 300, q, cstop))
    chk.start()
    PROCS.append(chk)
    time.sleep(15)
    NET.cut(s_up)
    t_cut = time.time()
    with connect(ci(P[1])) as c:
        f_cut = ops.info(c)["fold"]
    say(f"cut S's link at fold {f_cut}")
    time.sleep(25)
    with connect(ci(P[1])) as c:
        t0 = time.time()
        c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        reindex_s = time.time() - t0
        f_reindex = ops.info(c)["fold"]
    say(f"REINDEX CONCURRENTLY on P during the cut: {reindex_s:.1f} s")
    time.sleep(max(0, 80 - (time.time() - t_cut)))
    with connect(ci(P[1])) as c:
        m_heal = ops.info(c)
    with connect(link_ci(s_cli)) as c:
        m_s_cut = ops.info(c)
    NET.heal(s_up)
    NET.cut("c_up")
    t_heal = time.time()
    say(f"healed S's link after {t_heal - t_cut:.0f} s; P fold {m_heal['fold']} (folds before the REINDEX up to {f_reindex}); S saw fold {m_s_cut['fold']}; C's link cut")
    lsn = current_lsn(ci(P[1]))
    s_catch = wait_replay(link_ci(s_cli), lsn)
    time.sleep(max(0, 20 - (time.time() - t_heal)))
    NET.heal("c_up")
    time.sleep(25)
    stop_evt.set()
    for p in ps:
        p.join()
    cstop.set()
    rst = q.get(timeout=600)
    chk.join()
    lsn = current_lsn(ci(P[1]))
    s_final = wait_replay(link_ci(s_cli), lsn)
    c_final = wait_replay(link_ci("c_cli"), lsn)
    logs = [load_log(p) for p in paths]
    st = xact_status(ci(P[1]), sorted({int(x) for L in logs for x in L["xids"]}))
    coms = [np.array([st.get(int(x)) == "committed" for x in L["xids"]], dtype=bool) for L in logs]
    acked_lost = sum(int((L["acked"] & ~cm & (L["hits"] > 0)).sum()) for L, cm in zip(logs, coms))
    rc = rows_check(ds, link_ci(p_cli), logs, coms, initial)
    del initial
    out = {}
    for name, node, cli, pos in (("standby", S, s_cli, pos_s), ("cascade", C, "c_cli", pos_c)):
        ex = exact_on(link_ci(cli), ds.queries[:100])
        same, n_p, n_n = same_rows(ci(P[1]), link_ci(cli))
        with connect(link_ci(cli)) as c:
            mm = ops.info(c)
        lines = node_log(node, pos)
        out[name] = (ex, same, n_n, mm, lines, interesting(lines), files_note(node))
    with connect(ci(P[1])) as c:
        m_end = ops.info(c)
    say(f"partition: writer {sum(len(L['xids']) for L in logs)} transactions, errors {[e for L in logs for e in L['errors']][:5]}; P rows {rc}; "
        f"P fold {m0['fold']} -> {m_end['fold']}\n    checker on S: {json.dumps(rst)}")
    for name, (ex, same, n, mm, lines, issues, files) in out.items():
        say(f"--- {name}: exact {ex[:3] if ex else None} (waited {ex[3] if ex else None} s); same rows as P {same} ({n}); fold {mm['fold']}; files {files}\n    log:\n      "
            + "\n      ".join(lines[-15:]))
    for name, (ex, same, n, mm, lines, issues, files) in out.items():
        record(f"partition_{name}", ex is not None and ex[1] == 0 and same and not issues and (name != "standby" or (rst["bad"] == 0 and rst["checked"] > 0)),
               cut_s=f"{t_heal - t_cut:.0f}", folds_during_cut=f"{f_cut}->{m_heal['fold']} (old index {f_cut}->{f_reindex}, then a new build)",
               reindex_s=f"{reindex_s:.1f}", catch_up_s=f"{(s_catch if name == 'standby' else c_final) or -1:.1f}",
               exact_checked=ex[0] if ex else "no index", exact_mismatched=ex[1] if ex else "no index", index_wait_s=f"{ex[3]:.1f}" if ex else "",
               same_rows=same, rows=n, during_checked=rst["checked"] if name == "standby" else "", during_mismatched=rst["bad"] if name == "standby" else "",
               during_noindex=rst["noindex"] if name == "standby" else "", during_errors=rst["errors"] if name == "standby" else "",
               folded_forward=len([l for l in lines if "folded the cache" in l]), rebuilds=len([l for l in lines if "rebuil" in l]),
               log_issues=len(issues))
    record("partition_primary", acked_lost == 0 and not (rc["missing"] or rc["extra"] or rc["changed_vectors"] or rc["model_mismatch"]),
           transactions=sum(len(L["xids"]) for L in logs), acked_lost=acked_lost, **rc, fold_start=m0["fold"], fold_end=m_end["fold"])
    for n in (C,):
        drop(n)


# ---------------------------------------------------------------- 3b. what a standby does with a dropped index's cache

def t_dropfiles(ds):
    """A primary (A) and a streaming standby (B, through the 2 ms link). On B a session maps the index's cache and
    stays open; on A, REINDEX INDEX CONCURRENTLY, then (later) DROP INDEX. After each, B's open session runs more
    transactions, a new session queries, and 35 s pass (calipers.preload's window): are the dropped index's cache files
    gone from B, as they are from A? Also counts the ERRORs the preload checks log on A and B while the REINDEX runs
    (an index whose file is still empty: created, not yet built)."""
    for n in (C, B, A):
        drop(n)
    for name in ("a_cli", "b_cli", "to_a"):
        try:
            NET.add(name, delay_ms=2)
        except RuntimeError:
            NET.delay([name], 2)
    init(A)
    load(A, ds)
    basebackup("to_a", B, "nodeb")
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    held = connect(link_ci("b_cli"))
    assert one_check(held, ds.queries[0])[0] == "ok"
    with connect(ci(A[1])) as c:
        old = ops.info(c)
        old_oid = c.execute(f"SELECT '{IDX}'::regclass::oid").fetchone()[0]
    files0 = (files_note(A), files_note(B))
    pos_a, pos_b = log_pos(A), log_pos(B)
    with connect(ci(A[1])) as c:
        t0 = time.time()
        c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        reindex_s = time.time() - t0
        new_oid = c.execute(f"SELECT '{IDX}'::regclass::oid").fetchone()[0]
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    for q in ds.queries[1:4]:
        one_check(held, q)
    ex = exact_on(link_ci("b_cli"), ds.queries[:20])
    time.sleep(35)
    for q in ds.queries[4:6]:
        one_check(held, q)
    files1 = (files_note(A), files_note(B))
    err_a = [l for l in node_log(A, pos_a) if "ERROR" in l]
    err_b = [l for l in node_log(B, pos_b) if "ERROR" in l]
    old_left = lambda files: [f for f in files if f[0].split("/")[-1].startswith(f"{old_oid}-")]
    say(f"dropfiles: REINDEX CONCURRENTLY {reindex_s:.1f} s (index {old_oid} -> {new_oid}); B exact after {ex[:2] if ex else None}\n"
        f"    before: A {files0[0]}\n            B {files0[1]}\n    after 35 s: A {files1[0]}\n                B {files1[1]}\n"
        f"    ERRORs during it: A {err_a[:3]} ({len(err_a)}), B {err_b[:3]} ({len(err_b)})")
    # a plain DROP INDEX, the open session on B still there
    pos_b2 = log_pos(B)
    with connect(ci(A[1])) as c:
        c.execute(f"DROP INDEX {IDX}")
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    for q in ds.queries[6:9]:
        held.execute(f"SELECT id FROM {T} ORDER BY embedding <=> {lit(q)} LIMIT 10").fetchall()
    with connect(link_ci("b_cli")) as c:
        c.execute(f"SELECT id FROM {T} ORDER BY embedding <=> {lit(ds.queries[9])} LIMIT 10").fetchall()
    time.sleep(35)
    held.execute("SELECT 1")
    files2 = (files_note(A), files_note(B))
    new_left = [f for f in files2[1] if f[0].split("/")[-1].startswith(f"{new_oid}-")]
    held.close()
    # does a reconnect, a new index and a rebuild on B clean them up?
    with connect(ci(A[1])) as c:
        c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding vector_cosine_ops)")
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    ex3 = exact_on(link_ci("b_cli"), ds.queries[:10])
    time.sleep(5)
    files3 = (files_note(A), files_note(B))
    say(f"dropfiles: after DROP INDEX and 35 s: A {files2[0]}\n                B {files2[1]}\n"
        f"    after a new CREATE INDEX and its rebuild on B: B {files3[1]}")
    leaked = old_left(files1[1]) + new_left
    record("standby_dropped_index_files", not leaked and not old_left(files3[1]) and not err_a and not err_b,
           reindex_s=f"{reindex_s:.1f}", primary_old_files_after_reindex=len(old_left(files1[0])),
           standby_old_files_after_reindex=len(old_left(files1[1])), standby_old_mib_after_reindex=round(sum(f[1] for f in old_left(files1[1])), 1),
           standby_files_after_drop_index=len(new_left), standby_mib_after_drop_index=round(sum(f[1] for f in new_left), 1),
           standby_old_files_after_new_build=len(old_left(files3[1])) + len([f for f in files3[1] if f[0].split("/")[-1].startswith(f"{new_oid}-")]),
           preload_errors_primary=len(err_a), preload_errors_standby=len(err_b),
           error_text=(err_a or err_b or [""])[0].split("ERROR:")[-1].strip()[:90], exact_after=ex[1] if ex else "no index",
           exact_after_new_build=ex3[1] if ex3 else "no index")
    for n in (B, A):
        drop(n)


def _two_nodes(ds):
    """A loaded primary A and its streaming standby B (2 ms links), B caught up."""
    for n in (C, B, A):
        drop(n)
    for name in ("a_cli", "b_cli", "to_a"):
        try:
            NET.add(name, delay_ms=2)
        except RuntimeError:
            NET.delay([name], 2)
    init(A)
    load(A, ds)
    basebackup("to_a", B, "nodeb")
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))


def t_dropleak(ds):
    """Does a standby ever remove a dropped index's cache files when no backend that had them mapped commits a
    transaction after the drop? On B one session maps the cache and runs only transactions that end in ROLLBACK (the
    shape of the exactness check: BEGIN ISOLATION LEVEL REPEATABLE READ ... ROLLBACK); A runs REINDEX INDEX
    CONCURRENTLY; the session disconnects and B restarts (fast). Then new sessions on B query in autocommit for 35 s
    (calipers.preload checks at startup), and A deletes rows, VACUUMs and folds, which B folds forward."""
    _two_nodes(ds)
    held = connect(link_ci("b_cli"))
    assert one_check(held, ds.queries[0])[0] == "ok"
    with connect(ci(A[1])) as c:
        old_oid = c.execute(f"SELECT '{IDX}'::regclass::oid").fetchone()[0]
        c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        new_oid = c.execute(f"SELECT '{IDX}'::regclass::oid").fetchone()[0]
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    one_check(held, ds.queries[1])
    held.close()
    files0 = files_note(B)
    stop(B)
    start(B)
    ex = exact_on(link_ci("b_cli"), ds.queries[:20])
    for i in range(20, 40):
        with connect(link_ci("b_cli")) as c:
            c.execute(f"SELECT id FROM {T} ORDER BY embedding <=> {lit(ds.queries[i])} LIMIT 10").fetchall()
    time.sleep(35)
    files1 = files_note(B)
    with connect(ci(A[1])) as c:
        c.execute(f"DELETE FROM {T} WHERE id < 50")
        copy_rows(c, np.arange(53_000_000, 53_000_200, dtype=np.int32), np.asarray(ds.queries[100:300]))
        c.execute(f"VACUUM {T}")
        c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
        fold = ops.info(c)["fold"]
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    ex2 = exact_on(link_ci("b_cli"), ds.queries[40:60])
    for i in range(60, 70):
        with connect(link_ci("b_cli")) as c:
            c.execute(f"SELECT id FROM {T} ORDER BY embedding <=> {lit(ds.queries[i])} LIMIT 10").fetchall()
    time.sleep(5)
    files2 = files_note(B)
    # a build in the database on A (another table's index), which B makes from the table
    with connect(ci(A[1])) as c:
        c.execute(f"CREATE TABLE {T}3 AS SELECT * FROM {T} WHERE id < 3000")
        c.execute(f"CREATE INDEX {T}3_calipers ON {T}3 USING calipers (embedding vector_cosine_ops)")
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    with connect(link_ci("b_cli")) as c:
        oid3 = c.execute(f"SELECT '{T}3_calipers'::regclass::oid").fetchone()[0]
        for _ in range(60):
            c.execute(f"SELECT id FROM {T}3 ORDER BY embedding <=> {lit(ds.queries[0])} LIMIT 10").fetchall()
            if any(f[0].split("/")[-1].startswith(f"{oid3}-") for f in files_note(B)):
                break
            time.sleep(0.5)
    time.sleep(5)
    files3, files_a = files_note(B), files_note(A)
    old = lambda files: [f for f in files if f[0].split("/")[-1].startswith(f"{old_oid}-")]
    say(f"dropleak: index {old_oid} -> {new_oid}\n    B before restart {files0}\n    B after restart, queries and 35 s {files1}\n"
        f"    B after A's fold (fold {fold}) and B's fold forward {files2}\n    B after a build of another index on A and its rebuild on B {files3}\n    A {files_a}")
    record("standby_dropped_index_files_restart", not old(files1) and not old(files2) and not old(files3),
           old_files_before_restart=len(old(files0)), old_files_after_restart=len(old(files1)),
           old_mib_after_restart=round(sum(f[1] for f in old(files1)), 1), primary_fold=fold, old_files_after_fold_forward=len(old(files2)),
           old_files_after_other_build=len(old(files3)), primary_old_files=len(old(files_a)), exact_after=ex[1] if ex else "no index",
           exact_after_fold=ex2[1] if ex2 else "no index")
    for n in (B, A):
        drop(n)


def t_preloadcic(ds):
    """calipers.preload's check of a database is one transaction over every calipers index in it; an index whose file is
    still empty (CREATE INDEX CONCURRENTLY, catalog entry committed, waiting for an older writer before its build)
    raises an ERROR there. Does that stop the standby from starting the rebuild of another index? A: items (100k)
    and items2 (2000 rows); B its standby. Control: a plain REINDEX of items_calipers on A, and the seconds until B has a
    cache file for the new relfilenode without any query to B. Then: a transaction on A holds a write on items2,
    CREATE INDEX CONCURRENTLY on items2 waits for it, and A REINDEXes items_calipers again: does B make that cache
    within 60 s? Then B's first query, and the writer commits."""
    import threading
    _two_nodes(ds)
    with connect(ci(A[1])) as c:
        c.execute(f"CREATE TABLE {T}2 AS SELECT * FROM {T} WHERE id < 2000")
        c.execute(f"ALTER TABLE {T}2 ADD PRIMARY KEY (id)")
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    rel_b = B[0]

    def reindex_and_wait(timeout=60):
        with connect(ci(A[1])) as c:
            c.execute(f"REINDEX INDEX {IDX}")
            fn = c.execute(f"SELECT pg_relation_filenode('{IDX}')").fetchone()[0]
        wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
        t0 = time.time()
        while time.time() - t0 < timeout:
            if any(re.search(rf"/\d+-\d+-{fn}-[0-9a-f]+-\d+(\.[0-9a-f]+)?\.seg$", "/" + f[0]) for f in files_note(B)):
                return fn, time.time() - t0
            time.sleep(0.25)
        return fn, None

    pos_b, pos_a = log_pos(B), log_pos(A)
    fn0, control_s = reindex_and_wait()
    err_control = [l for l in node_log(B, pos_b) if "ERROR" in l]
    say(f"preloadcic: control: B has the cache of filenode {fn0} {control_s} s after the REINDEX replayed; ERRORs {len(err_control)}")
    # the blocker and the concurrent build
    blocker = psycopg.connect(ci(A[1]), autocommit=False)
    blocker.execute(f"INSERT INTO {T}2 SELECT id + 1000000, embedding FROM {T}2 WHERE id = 0")
    cic_err = []

    def cic():
        try:
            with connect(ci(A[1])) as c:
                c.execute(f"CREATE INDEX CONCURRENTLY {T}2_calipers ON {T}2 USING calipers (embedding vector_cosine_ops)")
        except Exception as e:  # noqa: BLE001
            cic_err.append(repr(e))
    th = threading.Thread(target=cic)
    th.start()
    with connect(ci(A[1])) as c:
        t0 = time.time()
        while not c.execute("SELECT 1 FROM pg_stat_progress_create_index WHERE phase LIKE 'waiting%'").fetchone():
            if time.time() - t0 > 60:
                break
            time.sleep(0.2)
        phase = c.execute("SELECT phase FROM pg_stat_progress_create_index").fetchone()
    pos_b = log_pos(B)
    fn1, blocked_s = reindex_and_wait()
    err_blocked = [l for l in node_log(B, pos_b) if "ERROR" in l]
    files_b = files_note(B)
    with connect(link_ci("b_cli")) as c:
        first_plan = plan_kind(c.execute(f"EXPLAIN SELECT id FROM {T} ORDER BY embedding <=> {lit(ds.queries[0])} LIMIT 10").fetchall())
    ex = exact_on(link_ci("b_cli"), ds.queries[:10])
    blocker.commit()
    blocker.close()
    th.join(120)
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    err_a = [l for l in node_log(A, pos_a) if "ERROR" in l]
    say(f"preloadcic: CIC phase {phase}; B has the cache of filenode {fn1}: {blocked_s} s; B's ERRORs meanwhile {len(err_blocked)} "
        f"{err_blocked[:2]}\n    B's files {files_b}\n    B's first plan {first_plan}; exact {ex[:2] if ex else None} after {ex[3] if ex else None} s; "
        f"CIC error {cic_err}")
    record("preload_during_concurrent_build", blocked_s is not None, control_ready_s=f"{control_s:.1f}" if control_s is not None else "never",
           blocked_ready_s=f"{blocked_s:.1f}" if blocked_s is not None else ">60", cic_phase=phase[0] if phase else "",
           preload_errors_standby=len(err_blocked), preload_errors_primary=len(err_a), standby_first_plan=first_plan,
           standby_index_wait_s=f"{ex[3]:.1f}" if ex else "", exact_mismatched=ex[1] if ex else "no index",
           error_text=(err_blocked or [""])[0].split("ERROR:")[-1].strip()[:90])
    for n in (B, A):
        drop(n)


def t_conflicts(ds, seconds=120):
    """Recovery conflicts on a standby without hot_standby_feedback (max_standby_streaming_delay 1 s): A deletes and
    inserts rows, VACUUMs and folds (one writer thread); on B one thread alternates REPEATABLE READ transactions of
    about 3 s (a query, then pg_sleep, five times) that use the calipers index and ones that use a sequential scan.
    Are index transactions cancelled more often, or for other reasons (pg_stat_database_conflicts), than seq ones?"""
    import threading
    _two_nodes(ds)
    auto_conf(B, "hot_standby_feedback = off\nmax_standby_streaming_delay = 1s\n")
    reload(B)
    time.sleep(1)
    stop_evt = threading.Event()
    wst = dict(rounds=0, folds=0, vacuums=0, errors=[])

    def writer():
        rng = np.random.default_rng(7)
        nxt = 54_000_000
        with connect(ci(A[1])) as c:
            while not stop_evt.is_set():
                try:
                    ids = [int(x) for x in rng.integers(0, ds.n, 20)]
                    c.execute(f"DELETE FROM {T} WHERE id = ANY(%s)", (ids,))
                    copy_rows(c, np.arange(nxt, nxt + 20, dtype=np.int32), np.asarray(ds.base[rng.integers(0, ds.n, 20)]) * np.float32(1.001))
                    nxt += 20
                    wst["rounds"] += 1
                    if wst["rounds"] % 4 == 0:
                        c.execute(f"VACUUM {T}")
                        wst["vacuums"] += 1
                        c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
                        wst["folds"] += 1
                except Exception as e:  # noqa: BLE001
                    wst["errors"].append(repr(e)[:120])
                time.sleep(0.5)
    th = threading.Thread(target=writer)
    th.start()
    stats = {k: dict(txns=0, cancelled=0, ok_checks=0, bad=0, other=0, msgs={}) for k in ("index", "seq")}
    with connect(link_ci("b_cli")) as c:
        before = c.execute("SELECT confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock FROM pg_stat_database_conflicts WHERE datname = 'postgres'").fetchone()
    t0, i = time.time(), 0
    c = connect(link_ci("b_cli"))
    while time.time() - t0 < seconds:
        kind = ("index", "seq")[i % 2]
        st = stats[kind]
        st["txns"] += 1
        q = ds.queries[i % ds.nq]
        try:
            c.execute(f"BEGIN ISOLATION LEVEL REPEATABLE READ; {INDEX_SIDE if kind == 'index' else SEQ_SIDE}")
            for _ in range(5):
                c.execute(f"SELECT id FROM {T} ORDER BY embedding <=> {lit(q)} LIMIT 10").fetchall()
                c.execute("SELECT pg_sleep(0.6)")
            c.execute("COMMIT")
        except psycopg.Error as e:
            msg = (e.sqlstate or "") + " " + str(e).splitlines()[0][:90] + " | " + (str(e.diag.message_detail or "")[:90])
            if "conflict with recovery" in str(e) or e.sqlstate in ("40001", "57P04"):
                st["cancelled"] += 1
            else:
                st["other"] += 1
            st["msgs"][msg] = st["msgs"].get(msg, 0) + 1
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
            c = connect(link_ci("b_cli"))
        i += 1
    stop_evt.set()
    th.join(30)
    c.close()
    with connect(link_ci("b_cli")) as c:
        after = c.execute("SELECT confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock FROM pg_stat_database_conflicts WHERE datname = 'postgres'").fetchone()
    wait_replay(link_ci("b_cli"), current_lsn(ci(A[1])))
    ex = exact_on(link_ci("b_cli"), ds.queries[:50])
    delta = dict(zip(("tablespace", "lock", "snapshot", "bufferpin", "deadlock"), (a - b for a, b in zip(after, before))))
    say(f"conflicts: writer {dict((k, v) for k, v in wst.items() if k != 'errors')} errors {wst['errors'][:2]}\n    {stats}\n    pg_stat_database_conflicts delta {delta}; exact after {ex[:2] if ex else None}")
    ok = ex is not None and ex[1] == 0 and stats["index"]["other"] == 0 and stats["index"]["cancelled"] <= stats["seq"]["cancelled"] + 2
    record("standby_recovery_conflicts", ok, hot_standby_feedback="off", max_standby_streaming_delay_s=1, seconds=seconds,
           index_txns=stats["index"]["txns"], index_cancelled=stats["index"]["cancelled"], index_other_errors=stats["index"]["other"],
           seq_txns=stats["seq"]["txns"], seq_cancelled=stats["seq"]["cancelled"], seq_other_errors=stats["seq"]["other"],
           **{f"confl_{k}": v for k, v in delta.items()}, writer_rounds=wst["rounds"], folds=wst["folds"],
           exact_after=ex[1] if ex else "no index")
    for n in (B, A):
        drop(n)


# ---------------------------------------------------------------- 4. shards behind latency

NEAREST = """CREATE OR REPLACE FUNCTION nearest(q vector, k int) RETURNS TABLE (id int, distance float8)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT id, distance FROM (
    {branches}
  ) s ORDER BY distance, id LIMIT k
$$"""


async def _scatter(conns, v, k=10):
    sql = f"SELECT id, embedding <=> {lit(v)} FROM {T} ORDER BY embedding <=> {lit(v)} LIMIT {k}"

    async def one(c):
        cur = await c.execute(sql)
        return await cur.fetchall()
    parts = await asyncio.gather(*[one(c) for c in conns])
    rows = sorted([r for p in parts for r in p], key=lambda r: (r[1], r[0]))
    return rows[:k]


def t_shards(ds, nq=200):
    """Cohere 100k split by id % 3 over three shard clusters, a postgres_fdw coordinator; every link (coordinator to
    shards, client to coordinator, client to shards) through a proxy with 2 ms one way. Recall against the global exact
    top 10, median and p95 latency of nearest(q, 10) on the coordinator and of a client's scatter-gather (one client
    thread, the three shards queried at once), calipers at its default (exact) and pgvector HNSW (m 16,
    ef_construction 64, ef_search 40 and 100)."""
    for n in SH + [COORD]:
        drop(n)
    for s in range(3):
        try:
            NET.add(f"s{s}", delay_ms=2)
        except RuntimeError:
            NET.delay([f"s{s}"], 2)
    try:
        NET.add("coord_cli", delay_ms=2)
    except RuntimeError:
        NET.delay(["coord_cli"], 2)
    for s, node in enumerate(SH):
        init(node)
        with connect(ci(node[1])) as c:
            c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding vector({ds.d}))")
            c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
            ids = np.arange(s, ds.n, 3, dtype=np.int32)
            copy_rows(c, ids, np.asarray(ds.base[s::3]))
            c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding vector_cosine_ops)")
            c.execute(f"VACUUM ANALYZE {T}")
    init(COORD)
    with connect(ci(COORD[1])) as c:
        c.execute("CREATE EXTENSION postgres_fdw")
        c.execute(f"CREATE TABLE {T} (id int, embedding vector({ds.d})) PARTITION BY LIST ((id % 3))")
        for s in range(3):
            c.execute(f"CREATE SERVER shard{s} FOREIGN DATA WRAPPER postgres_fdw OPTIONS (host '127.0.0.1', port '{LINKS[f's{s}'][0]}', "
                      "dbname 'postgres', extensions 'vector', async_capable 'true', fetch_size '100')")
            c.execute(f"CREATE USER MAPPING FOR bench SERVER shard{s} OPTIONS (user 'bench')")
            c.execute(f"CREATE FOREIGN TABLE {T}_{s} PARTITION OF {T} FOR VALUES IN ({s}) SERVER shard{s} OPTIONS (table_name '{T}')")
        branches = "\n    UNION ALL ".join(f"(SELECT id, embedding <=> q AS distance FROM {T}_{s} ORDER BY embedding <=> q LIMIT k)" for s in range(3))
        c.execute(NEAREST.format(branches=branches))
    # the global exact top 10, and its distances
    qs = np.asarray(ds.queries[:nq], dtype=np.float64)
    base = np.asarray(ds.base, dtype=np.float64)
    norms = np.linalg.norm(base, axis=1)
    sims = (qs @ base.T) / (np.linalg.norm(qs, axis=1)[:, None] * norms[None, :])
    gd = 1 - sims
    gt = np.argsort(gd, axis=1)[:, :10]
    gt_d = np.take_along_axis(gd, gt, axis=1)
    del sims, gd, base
    rtt_coord = rtt_ms(link_ci("coord_cli"))
    rtt_shard = rtt_ms(link_ci("s0"))
    with connect(link_ci("coord_cli")) as c:
        plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN (VERBOSE) SELECT id FROM nearest({lit(qs[0])}::vector, 10)").fetchall())
    remote = [l.strip() for l in plan.splitlines() if "Remote SQL" in l]
    say(f"shards: client->coordinator RTT {rtt_coord:.2f} ms, client->shard {rtt_shard:.2f} ms; nearest() remote SQL: {remote[:1]}; async {'Async Foreign Scan' in plan}")

    def measure(engine, setting):
        out = {}
        # through the coordinator
        with connect(link_ci("coord_cli")) as c:
            found, ms = [], []
            for timed in (False, True):
                for i in range(nq):
                    t = time.perf_counter()
                    rows = c.execute(f"SELECT id, distance FROM nearest({lit(qs[i])}::vector, 10)").fetchall()
                    if timed:
                        ms.append((time.perf_counter() - t) * 1e3)
                        found.append(rows)
        out["fdw"] = (found, ms)
        # client scatter-gather, one thread, three connections at once
        async def sg():
            conns = [await psycopg.AsyncConnection.connect(link_ci(f"s{s}"), autocommit=True, prepare_threshold=None) for s in range(3)]
            for c in conns:
                for st in setting:
                    await c.execute(st)
            found, ms = [], []
            for timed in (False, True):
                for i in range(nq):
                    t = time.perf_counter()
                    rows = await _scatter(conns, qs[i])
                    if timed:
                        ms.append((time.perf_counter() - t) * 1e3)
                        found.append(rows)
            for c in conns:
                await c.close()
            return found, ms
        out["scatter"] = asyncio.run(sg())
        for way, (found, ms) in out.items():
            ids = [[r[0] for r in f] for f in found]
            rec = float(np.mean([len(set(a) & set(map(int, g))) / 10 for a, g in zip(ids, gt)]))
            differ = sum(not np.allclose(np.array([r[1] for r in f]), gt_d[i], atol=1e-5) for i, f in enumerate(found))
            record(f"shards_{engine}_{way}", engine != "calipers" or differ == 0, engine=engine, setting=" ".join(setting) or "default",
                   way=way, shards=3, one_way_ms=2, queries=nq, recall=f"{rec:.4f}", differing_from_exact=differ,
                   ms_median=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}", rtt_ms=f"{rtt_coord if way == 'fdw' else rtt_shard:.2f}")
    # the shards plan a calipers index scan
    for s in range(3):
        with connect(link_ci(f"s{s}")) as c:
            p = "\n".join(r[0] for r in c.execute(f"EXPLAIN SELECT id FROM {T} ORDER BY embedding <=> {lit(qs[0])} LIMIT 10").fetchall())
            if "items_calipers" not in p:
                say(f"shard {s} does not plan the calipers index:\n{p}")
    measure("calipers", [])
    # pgvector HNSW on the same shards (the calipers index dropped)
    for s, node in enumerate(SH):
        with connect(ci(node[1])) as c:
            c.execute("SET max_parallel_maintenance_workers = 1")
            t0 = time.time()
            c.execute(f"CREATE INDEX {T}_hnsw ON {T} USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)")
            say(f"shard {s}: HNSW built in {time.time() - t0:.1f} s")
            c.execute(f"DROP INDEX {IDX}")
            c.execute(f"ANALYZE {T}")
    measure("hnsw", [])
    for s, node in enumerate(SH):
        with connect(ci(node[1])) as c:
            c.execute("ALTER DATABASE postgres SET hnsw.ef_search = 100")
    measure("hnsw", ["SET hnsw.ef_search = 100"])
    for n in SH + [COORD]:
        drop(n)


# ---------------------------------------------------------------- clean

def t_clean(ds=None):
    for n in NODES:
        drop(n)
    shutil.rmtree(DIR, ignore_errors=True)


TESTS = {"sync": t_sync, "failover": t_failover, "rebuildfo": t_rebuildfo, "partition": t_partition, "dropfiles": t_dropfiles, "dropleak": t_dropleak, "preloadcic": t_preloadcic, "conflicts": t_conflicts, "shards": t_shards, "clean": t_clean}


def main():
    global NET
    names = sys.argv[1:] or list(TESTS)
    unknown = [n for n in names if n not in TESTS]
    if unknown:
        sys.exit(f"unknown tests {unknown}; tests: {' '.join(TESTS)}")
    ds = Dataset(DS)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # (so that the clusters are stopped)
    NET = Net()
    try:
        for n in names:
            say(f"== {n}")
            TESTS[n](ds)
    finally:
        for p in PROCS:
            if p.is_alive():
                p.terminate()
                p.join(5)
        for node in NODES:
            if node[0].exists() and running(node):
                stop(node, "immediate")
        NET.close()
        if "clean" in names or not sys.argv[1:]:
            shutil.rmtree(DIR, ignore_errors=True)
    print("\n".join(f"{'pass' if ok else 'FAIL'}  {t}" for t, ok in results))
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
