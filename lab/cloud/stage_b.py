"""Stage b: a Patroni cluster of three nodes under load for a day, and failures. Run it on the load generator:

  stage_b.py setup            the cluster, the table with its index, both standbys level; then the searches a second it can serve
  stage_b.py soak             B_SOAK_HOURS of searches, writes and checks; its own events in the first and last hours
  stage_b.py begin KIND       waits for a quiet, healthy cluster, notes the time, prints the primary's name (KIND lose or cut; run.sh calls it)
  stage_b.py finish KIND NODE brings NODE back, watches, checks, writes the event's line

Load: two loadgen processes, open loop at half the capacity (B_LOAD): 90% on the primary, 10% on a standby; half of the searches have a filter
(a tenant drawn from a Zipf law, or a status), and some ask for 100 rows. B_WRITERS processes change B_WRITES_S rows a second:
35% inserts, 30% deletes, 25% new vectors, 10% changes of the status column, five rows a transaction.

What is checked. Each writer owns the ids of its residue and keeps what every row must be after each acknowledged commit; a commit whose
answer was lost is settled by reading its rows back. A check stops the writers for a moment, opens a snapshot, lets them go on, and
compares the whole table with what they hold. A row's vector follows from its id and version, so it can be made again and compared.
Exact answers: in one snapshot of one node, a search through the index that reads every list, against a sequential scan.
"""
import json, multiprocessing, os, subprocess, sys, threading, time, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np

import lab
from lab import CFG, DATA, HERE, LAB, LOCAL, RESULTS, Host, Results, connect, say

SPAWN = multiprocessing.get_context("spawn")
PG_PORT, REST = int(os.environ.get("PG_PORT", 5432)), int(os.environ.get("PATRONI_PORT", 8008))
DS, ROWS, W, TENANTS = CFG["B_DATASET"], int(CFG["B_ROWS"]), int(CFG["B_WRITERS"]), int(CFG["B_TENANTS"])
BASE_S, AFTER_S, RECALL = float(CFG["B_BASE_S"]), float(CFG["B_AFTER_S"]), CFG["B_RECALL"]
WINDOW = 2 if LOCAL else 5
RUNDIR = LAB / "run"
NODES = [l.split()[0] for l in (LAB / "hosts").read_text().splitlines() if l.startswith("pg")]
H = {n: Host(n) for n in NODES}
KEEP = "connect_timeout=2 keepalives_idle=2 keepalives_interval=1 keepalives_count=3 tcp_user_timeout=3000"  # a dead machine is noticed in about 5 s
MANY = f"host={','.join(H[n].addr for n in NODES)} port={PG_PORT} user=bench dbname=postgres {KEEP}"
RW, RO = MANY + " target_session_attrs=read-write", MANY + " target_session_attrs=prefer-standby load_balance_hosts=random"
R = Results("b")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def meta():
    return json.loads((DATA / DS / "meta.json").read_text())


# ---------------------------------------------------------------- the rows: everything about a row follows from its id and version

def vectors(base, ids, vvers):
    """Version 0 is a row of the data set; a later version is another row of it with a little noise, so that no two are alike."""
    out = np.empty((len(ids), base.shape[1]), np.float16)
    for j, (i, v) in enumerate(zip(ids, vvers)):
        x = np.asarray(base[(int(i) * 2654435761 + int(v) * 40503 if v or i >= ROWS else int(i)) % len(base)])
        out[j] = x if v == 0 and i < ROWS else x.astype(np.float32) + np.random.default_rng((int(i), int(v))).normal(0, 0.004, len(x)).astype(np.float32)
    return out


def tenant(ids):
    """Zipf over the tenants, fixed by the id."""
    c = np.cumsum(np.arange(1, TENANTS + 1, dtype=float) ** -float(CFG["B_ZIPF"]))
    u = ((np.asarray(ids, np.uint64) * np.uint64(0x9E3779B97F4A7C15)) >> np.uint64(11)).astype(float) * 2.0 ** -53
    return (np.searchsorted(c / c[-1], u) + 1).clip(1, TENANTS).astype(np.int32)


def status(ids, vers):
    return ((np.asarray(ids, np.int64) * 7 + np.asarray(vers, np.int64)) % 10).astype(np.int32)


# ---------------------------------------------------------------- the cluster

def rest(node, path, method="GET", body=None):
    try:
        r = urllib.request.Request(f"http://{H[node].addr}:{REST}{path}", method=method, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json"})
        with OPENER.open(r, timeout=70 if method == "POST" else 3) as f:
            t = f.read().decode()
            return f.status, json.loads(t) if t[:1] in "{[" else t
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]
    except Exception as e:
        return None, str(e)


def members():
    for n in NODES:
        s, c = rest(n, "/cluster")
        if s == 200 and isinstance(c, dict):
            return {m["name"]: m for m in c["members"]}
    return {}


def leader():
    return next((n for n, m in members().items() if m["role"] == "leader" and m["state"] == "running"), None)


def healthy():
    m = members()
    return (len(m) == len(NODES) and sum(x["role"] == "leader" for x in m.values()) == 1 and any(x["role"] == "sync_standby" for x in m.values())
            and all(x["state"] in ("running", "streaming") for x in m.values()) and all(isinstance(x.get("lag", 0), int) and x.get("lag", 0) < 64 << 20 for x in m.values()))


def wait(pred, timeout, what, step=1.0):
    t = time.time()
    while not (v := pred()):
        if time.time() - t > timeout:
            raise RuntimeError(f"waited {timeout:.0f} s for {what}")
        time.sleep(step)
    return v


# ---------------------------------------------------------------- setup

def _part(a):
    lo, hi = a
    m = meta()
    base = np.memmap(DATA / DS / "base.f16", np.float16, "r", shape=(m["rows"], m["dim"]))

    def blocks():
        for s in range(lo, hi, 10_000):
            i = np.arange(s, min(s + 10_000, hi), dtype=np.int64)
            z = np.zeros(len(i), np.int64)
            yield {"id": i, "tenant": tenant(i), "status": status(i, z), "ver": z, "vver": z, "embedding": vectors(base, i, z) if hi > len(base) else np.array(base[s:s + len(i)])}
    with connect(RW) as c:
        lab.copy_rows(c, "items", ["id", "tenant", "status", "ver", "vver", "embedding"], blocks())


def setup():
    lab.prep(DS)
    m = meta()
    for n in NODES:
        H[n].node("patroni", "START")
    def writable():  # (Patroni's list of members can be older than a restart: ask Postgres)
        try:
            return connect(RW).close() is None
        except Exception:
            return False
    wait(writable, 300, "a primary that takes writes")
    with connect(RW) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_calipers")
        if not c.execute("SELECT to_regclass('items_calipers')").fetchone()[0]:
            c.execute("DROP TABLE IF EXISTS items")
            c.execute(f"CREATE TABLE items (id bigint, tenant int NOT NULL, status int NOT NULL, ver bigint NOT NULL, vver bigint NOT NULL, embedding halfvec({m['dim']}) NOT NULL)")
            t = time.time()
            cut = [ROWS * i // 8 for i in range(9)]
            with lab.pool(8 if not LOCAL else 2) as ex:
                list(ex.map(_part, zip(cut, cut[1:])))
            c.execute("ALTER TABLE items ADD PRIMARY KEY (id)")
            c.execute("CREATE TABLE marks (id int PRIMARY KEY, at timestamptz DEFAULT clock_timestamp())")
            c.execute("VACUUM ANALYZE items")
            load = time.time() - t
            t = time.time()
            c.execute("CREATE INDEX items_calipers ON items USING calipers (embedding halfvec_cosine_ops, tenant, status)")
            R.emit("setup", rows=ROWS, load_s=round(load, 1), build_s=round(time.time() - t, 1), extversion=c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_calipers'").fetchone()[0])
    wait(healthy, 3600, "both standbys level")
    R.emit("versions", **json.loads(H[NODES[0]].node("versions")))
    if not R.done("load_rate"):
        w = Writers(60)  # (the capacity is measured with the writes running)
        best = max((lab.loadgen(["-d", RW, *search_args(), "-n", n, "-t", 10 if not LOCAL else 3, "-w", 3])["qps"], n) for n in ([16, 32, 64, 128] if not LOCAL else [4]))
        if bad := w.stop():
            raise RuntimeError("; ".join(bad))
        R.emit("load_rate", capacity=best[0], clients=best[1], searches_s=round(best[0] * float(CFG["B_LOAD"]), 1), writes_s=float(CFG["B_WRITES_S"]))


def search_args():
    q = "ORDER BY embedding <=> $1 LIMIT"
    st = [(40, 10, f"SELECT id FROM items {q} 10"), (35, 10, f"SELECT id FROM items WHERE tenant = $2 {q} 10"), (15, 100, f"SELECT id FROM items {q} 100"), (10, 10, f"SELECT id FROM items WHERE status = 3 {q} 10")]
    return ["-q", DATA / DS / "report.f32", "-D", meta()["dim"], "-z", f"{TENANTS}:{CFG['B_ZIPF']}", "-S", f"SET calipers.recall = {RECALL}"] + [x for w, k, s in st for x in ("-s", f"{w}:{k}:{s}")]


# ---------------------------------------------------------------- writers

def writer(w, until, rate):
    """One transaction at a time, `rate` rows a second. ver[] and vver[] hold each own row's versions (-1: no such row), by id // W."""
    import psycopg
    m = meta()
    base = np.memmap(DATA / DS / "base.f16", np.float16, "r", shape=(m["rows"], m["dim"]))
    state = RUNDIR / f"writer-{w}.npz"
    if state.exists():
        z = np.load(state)
        ver, vver, n, acked = z["ver"], z["vver"], int(z["n"]), int(z["acked"])
    else:
        n = len(range(w, ROWS, W))
        ver, vver, acked = np.zeros(n, np.int64), np.zeros(n, np.int64), 0
    ver, vver = (np.concatenate([a[:n], np.full(max(1000, n // 4), -1, np.int64)]) for a in (ver, vver))
    rng, parent, c, t0, done, errors, unsure = np.random.default_rng((w, int(time.time()))), os.getppid(), None, time.time(), 0, 0, 0
    log = open(RUNDIR / f"writer-{w}.log", "a")

    def save(tag):
        tmp = RUNDIR / f".w{w}.npz"
        np.savez(tmp, ver=ver[:n], vver=vver[:n], n=n, acked=acked, errors=errors, unsure=unsure, done=done, seconds=time.time() - t0)
        os.replace(tmp, state)
        (RUNDIR / f"{tag}-{w}").touch()
    pause = RUNDIR / "pause"
    while time.time() < until and not (RUNDIR / "stop").exists() and os.getppid() == parent:
        if pause.exists():
            token = pause.read_text()
            save(f"paused{token}")
            while pause.exists() and os.getppid() == parent:
                time.sleep(0.005)
        ahead = t0 + done / rate - time.time()
        if ahead > 0:
            time.sleep(min(ahead, 0.5))
            if ahead > 0.5:
                continue
        elif ahead < -5:
            t0 = time.time() - done / rate  # (no burst after an outage)
        if c is None:
            try:
                c = psycopg.connect(RW, autocommit=False, prepare_threshold=None)
            except psycopg.Error:
                errors += 1
                time.sleep(0.1)
                continue
        ops, used = [], set()
        for u in rng.random(5):
            if u < 0.35:
                j, kind = n + len([o for o in ops if o[0] == "i"]), "i"
            else:
                j, kind = int(rng.integers(n)), "d" if u < 0.65 else "v" if u < 0.9 else "s"
                if ver[j] < 0 or j in used:
                    continue
            used.add(j)
            i, v = j * W + w, 0 if kind == "i" else int(ver[j]) + 1
            ops.append((kind, j, i, v))
        if not ops:
            continue
        vec = {i: lab.halfvec(x) for (k, _, i, v), x in zip([o for o in ops if o[0] in "iv"], vectors(base, [o[2] for o in ops if o[0] in "iv"], [o[3] for o in ops if o[0] in "iv"]))}
        sent = False
        try:
            hits = []
            for k, j, i, v in ops:
                if k == "i":
                    r = c.execute("INSERT INTO items VALUES (%s, %s, %s, %s, %s, %s::halfvec)", (i, int(tenant([i])[0]), int(status([i], [v])[0]), v, v, vec[i]))
                elif k == "d":
                    r = c.execute("DELETE FROM items WHERE id = %s AND ver = %s", (i, int(ver[j])))
                elif k == "v":
                    r = c.execute("UPDATE items SET embedding = %s::halfvec, ver = %s, vver = %s, status = %s WHERE id = %s AND ver = %s", (vec[i], v, v, int(status([i], [v])[0]), i, int(ver[j])))
                else:
                    r = c.execute("UPDATE items SET ver = %s, status = %s WHERE id = %s AND ver = %s", (v, int(status([i], [v])[0]), i, int(ver[j])))
                hits.append(r.rowcount)
            if any(h != 1 for h in hits):  # a row this writer was told is there is not (the table check will count it): leave these rows alone
                log.write(f"{time.time():.3f} MISSING {ops} {hits}\n"), log.flush()
                c.rollback()
                continue
            sent = True
            c.commit()
            ok = True
        except psycopg.Error as e:
            errors += 1
            log.write(f"{time.time():.3f} {'commit' if sent else 'statement'}: {str(e).splitlines()[0][:160]}\n"), log.flush()
            try:
                c.close()
            except Exception:
                pass
            c, ok = None, False
            if sent:  # the answer to the COMMIT was lost: read the rows back; all of the transaction is there, or none
                unsure += 1
                got = None
                while got is None and time.time() < until + 120 and os.getppid() == parent:
                    try:
                        c = psycopg.connect(RW, autocommit=False, prepare_threshold=None)
                        got = dict(c.execute("SELECT id, ver FROM items WHERE id = ANY(%s)", ([o[2] for o in ops],)).fetchall())
                        c.rollback()
                    except psycopg.Error:
                        c = None
                        time.sleep(0.2)
                if got is None:  # (no row check can be right after this: the run fails)
                    log.write(f"{time.time():.3f} UNSETTLED {ops}\n"), log.flush()
                    save("ended")
                    sys.exit(f"writer {w}: no primary for 120 s after the end, so the last commit is not settled")
                there = [(i not in got) if k == "d" else got.get(i) == v for k, _, i, v in ops]
                if any(there) and not all(there):
                    log.write(f"{time.time():.3f} TORN {ops} {got}\n"), log.flush()
                ok = all(there)
        if ok:
            for k, j, i, v in ops:
                if j >= len(ver):
                    ver, vver = (np.concatenate([a, np.full(len(a) // 4 + 1000, -1, np.int64)]) for a in (ver, vver))
                ver[j] = -1 if k == "d" else v
                if k in "iv":
                    vver[j] = v
                n = max(n, j + 1)
            acked += len(ops)
            done += len(ops)
    save("ended")


class Writers:
    def __init__(self, seconds):
        RUNDIR.mkdir(exist_ok=True)
        for f in list(RUNDIR.glob("paused*")) + list(RUNDIR.glob("ended*")) + [RUNDIR / "stop", RUNDIR / "pause"]:
            f.unlink(missing_ok=True)
        self.p = [SPAWN.Process(target=writer, args=(w, time.time() + seconds, float(CFG["B_WRITES_S"]) / W)) for w in range(W)]
        for p in self.p:
            p.start()

    def stop(self):
        (RUNDIR / "stop").touch()
        for p in self.p:
            p.join(180)
        return [f"writer {w}: {'still runs' if p.exitcode is None else f'exit {p.exitcode}'}" for w, p in enumerate(self.p) if p.exitcode != 0]


def frozen(then):
    """Stops the writers between two transactions, calls then(), lets them go on; returns (what then() gave, what the writers hold)."""
    token = f"{time.time():.3f}"
    (RUNDIR / ".pause").write_text(token)
    os.replace(RUNDIR / ".pause", RUNDIR / "pause")
    try:
        wait(lambda: all((RUNDIR / f"paused{token}-{w}").exists() or (RUNDIR / f"ended-{w}").exists() for w in range(W)), 300, "the writers to pause", 0.01)
        got = then()
        held = [dict(np.load(RUNDIR / f"writer-{w}.npz")) for w in range(W)]
    finally:
        (RUNDIR / "pause").unlink()
        for f in RUNDIR.glob("paused*"):
            f.unlink()
    return got, held


def compare(c, held, sample=4000):
    """The table as connection c sees it, against what the writers hold."""
    m, base = meta(), None
    d = np.dtype([("n", ">i2"), ("a", ">i4"), ("id", ">i8"), ("b", ">i4"), ("ver", ">i8"), ("d", ">i4"), ("vver", ">i8"), ("e", ">i4"), ("status", ">i4"), ("f", ">i4"), ("tenant", ">i4")])
    with c.cursor().copy("COPY (SELECT id, ver, vver, status, tenant FROM items) TO STDOUT WITH (FORMAT BINARY)") as cp:
        raw = b"".join(bytes(b) for b in cp)
    r = np.frombuffer(raw[19:-2], d)
    ids, vers = r["id"].astype(np.int64), r["ver"].astype(np.int64)
    out = dict(rows=len(ids), lost=0, unexpected=int(len(ids) - len(np.unique(ids))), wrong_vectors=0, acked_ops=int(sum(int(h["acked"]) for h in held)), unsure=int(sum(int(h["unsure"]) for h in held)))
    for w, h in enumerate(held):
        mine = ids % W == w
        j, v = ids[mine] // W, vers[mine]
        have = np.full(max(len(h["ver"]), int(j.max()) + 1 if len(j) else 0), -1, np.int64)
        have[j] = v
        want = np.full(len(have), -1, np.int64)
        want[:len(h["ver"])] = h["ver"]
        # a version older than the acknowledged one, a row that is missing, or one whose delete was acknowledged: a commit was lost
        gone = np.arange(len(have)) < len(h["ver"])
        out["lost"] += int(((have < want) | ((want < 0) & (have >= 0) & gone)).sum())
        out["unexpected"] += int(((have > want) & (want >= 0)).sum() + ((have >= 0) & ~gone).sum())
    out["unexpected"] += int((r["status"] != status(ids, vers)).sum() + (r["tenant"] != tenant(ids)).sum())
    # vectors: rows drawn at random and the rows changed most
    pick = np.unique(np.concatenate([np.random.default_rng().integers(len(ids), size=sample // 2), np.argsort(vers)[-sample // 2:]]))
    base = np.memmap(DATA / DS / "base.f16", np.float16, "r", shape=(m["rows"], m["dim"]))
    want = vectors(base, ids[pick], r["vver"][pick].astype(np.int64))
    got = {}
    row = 2 + 4 + 8 + 4 + 4 + 2 * m["dim"]
    with c.cursor().copy("COPY (SELECT id, embedding FROM items WHERE id = ANY('{%s}')) TO STDOUT WITH (FORMAT BINARY)" % ",".join(map(str, ids[pick]))) as cp:
        raw = b"".join(bytes(b) for b in cp)[19:-2]
    for s in range(0, len(raw), row):
        got[int.from_bytes(raw[s + 6:s + 14], "big")] = np.frombuffer(raw[s + 22:s + row], ">f2")
    out["wrong_vectors"] = int(sum(i not in got or not np.array_equal(got[i], x) for i, x in zip(ids[pick].tolist(), want)))
    return out


def snapshot():
    c = connect(RW)
    c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    c.execute("SELECT 1 FROM items LIMIT 1")
    return c


def rows_check(why):
    c, held = frozen(snapshot)
    try:
        return R.emit("rows", why=why, **compare(c, held))
    finally:
        c.close()


# ---------------------------------------------------------------- exact answers

def exact_once(dsn, qs, seed, workers=4):
    """For each query, in one snapshot: 10 nearest, 10 of a tenant, 100 of a status, by the index and by a sequential scan."""
    import psycopg
    out = dict(checked=0, wrong=0, no_index=0, cancelled=0, recall=[])
    rng, dim = np.random.default_rng(seed), meta()["dim"]
    c = connect(dsn)
    try:
        for q in qs:
            v = f"'{lab.halfvec(q)}'::halfvec({dim})"
            for where, k in (("", 10), (f"WHERE tenant = {int(tenant([rng.integers(ROWS)])[0])}", 10), ("WHERE status = 3", 100)):
                sql = f"SELECT id, embedding <=> {v} AS d FROM items {where} ORDER BY embedding <=> {v} LIMIT {k}"
                try:
                    with c.transaction():
                        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        for s in ("calipers.recall = 1", "enable_seqscan = off", "enable_bitmapscan = off", "enable_sort = off"):
                            c.execute("SET LOCAL " + s)
                        if "items_calipers" not in "\n".join(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql).fetchall()):
                            out["no_index"] += 1
                            continue
                        a = c.execute(sql).fetchall()
                        c.execute(f"SET LOCAL calipers.recall = {RECALL}")
                        near = c.execute(sql).fetchall()
                        for s in ("enable_seqscan = on", "enable_sort = on", "enable_indexscan = off", f"max_parallel_workers_per_gather = {workers}"):
                            c.execute("SET LOCAL " + s)
                        if "Seq Scan" not in "\n".join(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql).fetchall()):
                            raise RuntimeError("the reference is not a sequential scan")
                        b = c.execute(sql).fetchall()
                    out["checked"] += 1
                    out["wrong"] += len(a) != len(b) or any(abs(x[1] - y[1]) > 1e-6 for x, y in zip(a, b))
                    if b:
                        out["recall"].append(len({r[0] for r in near} & {r[0] for r in b}) / len(b))
                except psycopg.errors.OperationalError as e:
                    if c.closed:
                        raise
                    out["cancelled"] += 1  # (a standby cancels a snapshot that replay needs gone)
    finally:
        c.close()
    out["recall"] = round(float(np.mean(out["recall"])), 4) if out["recall"] else None
    return out


def checker(until):
    Q = np.fromfile(DATA / DS / "tune.f32", np.float32).reshape(-1, meta()["dim"])
    n, parent = 0, os.getppid()
    while time.time() < until and not (RUNDIR / "stop").exists() and os.getppid() == parent:
        t = time.time()
        for name in NODES:
            n += 1
            try:
                R.emit("exact", node=name, **exact_once(f"host={H[name].addr} port={PG_PORT} user=bench dbname=postgres {KEEP}", Q[[n * 37 % len(Q)]], n))
            except Exception as e:
                R.emit("exact", node=name, checked=0, wrong=0, unreachable=str(e).splitlines()[0][:120])
        time.sleep(max(0.5, float(CFG["B_CHECK_S"]) - (time.time() - t)))


# ---------------------------------------------------------------- events

def windows(since, name="primary"):
    out = []
    p = RESULTS / f"raw-search-{name}.jsonl"
    for l in p.read_text().splitlines() if p.exists() else []:
        r = json.loads(l) if l.endswith("}") else {}
        if r.get("what") == "window" and r["t"] - r["seconds"] >= since or r.get("what") == "gap" and r["to"] >= since:
            out.append(r)
    return out


def quiet(kind):
    """Waits until the cluster is healthy and has been without an event for the base period; returns the p99 of that period, its median window."""
    while True:
        wait(healthy, 3600, "a healthy cluster")
        last = max((json.loads(l)["until"] for l in (RUNDIR / "events").read_text().splitlines()) if (RUNDIR / "events").exists() else [], default=0)
        left = max(last, float((RUNDIR / "soak").read_text())) + BASE_S - time.time()
        if left <= 0:
            break
        time.sleep(min(left, 5))
    w = [r for r in windows(time.time() - BASE_S) if r["what"] == "window" and r["queries"]]
    return float(np.median([r["p99_ms"] for r in w]))


class Lock:
    """One event at a time, the laptop's (begin, finish) and the soak's own."""
    path = RUNDIR / "event"

    def take(self, what, timeout=4 * 3600):
        def tryit():
            try:
                with open(self.path, "x") as f:
                    f.write(what)
                return True
            except FileExistsError:
                return False
        wait(tryit, timeout, "the event before this one", 5 if not LOCAL else 0.2)

    def free(self):
        self.path.unlink(missing_ok=True)


def round_of(kind):
    return 1 + sum(r["kind"] == "event" and r["event"] == kind for r in Results("b").rows)


def recovered(rows, t0, start, limit):
    """Seconds from start to the first half minute at or under the limit, with answers and no errors, or None. An outage can begin some
    seconds after its cause (a full drive): what was normal before the event's last gap or error is not a recovery."""
    w = [r for r in rows if r["what"] == "window"]
    after = max([start] + [r["to"] for r in rows if r["what"] == "gap" and r["from"] >= t0 - 1] + [r["t"] for r in w if r["errors"] and r["t"] >= t0])
    tail, need = [r for r in w if r["t"] > after], round((30 if not LOCAL else 4) / WINDOW)
    for i in range(len(tail) - need + 1):
        if all(r["queries"] and r["p99_ms"] <= limit for r in tail[i:i + need]):
            return max(0.0, tail[i]["t"] - tail[i]["seconds"] - start)
    return None


def judge(kind, before, t0, t1, detail, error=None, watch=True):
    """The event's line: started at t0, the last act ended at t1. The gap counts from t0; the time to a normal p99 from t0 for a failure, from t1 for work."""
    limit, start = lab.CRITERIA["b"]["p99_within"] * before, t0 if kind in lab.CRITERIA["b"]["unplanned"] else t1
    if watch:
        time.sleep(max(0, start + AFTER_S - time.time()))
        try:
            wait(healthy, 1800, "a healthy cluster after the event")
        except RuntimeError as e:
            error = error or str(e)
        # (the queue of an outage takes time to drain: the next event must not start in it. No new window: the soak is over)
        while recovered(windows(t0 - 0.5), t0, start, limit) is None and time.time() < start + lab.CRITERIA["b"]["p99_within_s"] and windows(time.time() - 4 * WINDOW - 5):
            time.sleep(WINDOW)
    all_ = windows(t0 - 0.5)
    gap = max([g["gap_s"] for g in all_ if g["what"] == "gap" and g["from"] >= t0 - 1] or [0.0])
    w = [r for r in all_ if r["what"] == "window"]
    back = recovered(all_, t0, start, limit)
    rows = rows_check(kind)
    ex = [r for r in Results("b").rows if r["kind"] == "exact" and r["at"] >= t0]
    R.emit("event", event=kind, round=round_of(kind), started=round(t0, 1), seconds=round(t1 - t0, 1), gap_s=round(gap, 2), p99_before_ms=round(before, 2), p99_worst_ms=max([r["p99_ms"] for r in w] or [0]),
           **({"recover_s": None if back is None else round(back, 1)} if watch else {}), lost=rows["lost"], wrong=sum(r["wrong"] for r in ex), checked=sum(r["checked"] for r in ex), detail=str(detail)[:400], **({"error": str(error)[:300]} if error else {}))
    with open(RUNDIR / "events", "a") as f:
        f.write(json.dumps({"event": kind, "until": time.time()}) + "\n")


def do(kind, act, watch=True):
    lock = Lock()
    lock.take(kind)
    try:
        before = quiet(kind)
        say(f"== event {kind}, round {round_of(kind)}; p99 before {before:.1f} ms")
        t0, err, detail = time.time(), None, ""
        try:
            detail = act()
        except Exception as e:
            err = e
        judge(kind, before, t0, time.time(), detail, err, watch)
    except Exception as e:
        R.emit("event", event=kind, round=round_of(kind), error=str(e)[:300])
    finally:
        lock.free()


def pgdata(n):
    return f"{lab.NVME}/pg/cluster-{n}"


def switchover(to=None):
    m, was = members(), leader()
    to = to or next(n for n, x in m.items() if x["role"] == "sync_standby")
    s, body = rest(was, "/switchover", "POST", {"leader": was, "candidate": to})
    if s != 200:
        raise RuntimeError(f"switchover: {s} {body}")
    wait(lambda: leader() == to, 60, f"{to} to lead", 0.2)
    return f"{was} to {to}: {body}"


def timeline():
    return max([m.get("timeline") or 0 for m in members().values()] or [0])


def kill9():
    was, line = leader(), timeline()
    H[was].sh(f"kill -9 $(head -1 {pgdata(was)}/postmaster.pid)")
    # (Patroni's view is some seconds old, so the old primary still "leads" at first: a promotion shows as a new timeline)
    wait(lambda: timeline() > line and leader(), 120, "a new primary", 0.2)
    return f"postmaster of {was} killed; {leader()} leads"


def reindex():
    t = time.time()
    with connect(RW) as c:
        c.execute("REINDEX INDEX CONCURRENTLY items_calipers")
    return f"{time.time() - t:.0f} s"


def diskfull():
    """The primary's drive filled to the last byte for a minute, then freed. (Not in the dry run: there the drive is not ours alone.)"""
    was = leader()
    f = f"{lab.NVME}/fill"
    H[was].sh(f"fallocate -l $(( $(df --output=avail -B1 {lab.NVME} | tail -1) )) {f} || true; dd if=/dev/zero of={f}2 bs=64k 2>/dev/null || true; df {lab.NVME} | tail -1")
    try:
        time.sleep(60)
        during = leader()
    finally:
        H[was].sh(f"rm -f {f} {f}2")
    return f"{was} full for 60 s; {during} led meanwhile"


def pitr():
    """On the spare: WAL streamed from the primary, a base backup, a named point between two marks while the writers stand still; then a
    restore to it: the first mark and every row as the writers held it, and not the second mark."""
    spare, k, port = Host("spare"), round_of("pitr"), PG_PORT + (1 if LOCAL else 0)
    d, bindir = f"{lab.NVME}/pitr", os.environ.get("PGBIN", f"/usr/lib/postgresql/{CFG['PGMAJOR']}/bin")
    u = os.environ.get("PGUSER_OS", "postgres")
    pg = lambda cmd: spare.sh(f"cd / && runuser -u {u} -- {cmd}", timeout=5400)
    t = time.time()
    spare.sh(f"mkdir -p {d} && chown {u} {d}")
    if spare.sh(f"ls {d}").split():
        raise RuntimeError(f"{d} on the spare is not empty: an earlier restore did not end")
    pg(f"mkdir {d}/wal")
    spare.sh(f"cd /; setsid nohup runuser -u {u} -- {bindir}/pg_receivewal -D {d}/wal -d '{RW}' > {d}/receive.log 2>&1 9>&- < /dev/null & echo $! > {d}/receive.pid")
    try:
        pg(f"{bindir}/pg_basebackup -D {d}/data -d '{RW}' -X none -c fast 2>&1")
        backup_s = time.time() - t
        time.sleep(5 if LOCAL else 120)  # (some WAL to replay)

        def marks():
            with connect(RW) as c:
                c.execute("INSERT INTO marks (id) VALUES (%s)", (2 * k,))
                c.execute("SELECT pg_create_restore_point(%s)", (f"lab_{k}",))
                c.execute("INSERT INTO marks (id) VALUES (%s)", (2 * k + 1,))
        _, held = frozen(marks)
        with connect(RW) as c:
            seg = c.execute("SELECT pg_walfile_name(pg_switch_wal())").fetchone()[0]
        wait(lambda: spare.sh(f"ls {d}/wal/{seg} 2>/dev/null || true").strip(), 300, f"{seg} on the spare")
        t = time.time()
        quarter = min(3072, int(spare.sh("awk '/^MemTotal/{print int($2 / 4096)}' /proc/meminfo")))  # (3 GB is the spare's own size in vm.env)
        conf = (f"listen_addresses = '{'127.0.0.1' if LOCAL else '*'}'\nport = {port}\nunix_socket_directories = ''\nshared_buffers = {'128MB' if LOCAL else f'{quarter}MB'}\nmax_connections = 300\nmax_worker_processes = 48\nmax_wal_senders = 12\n"
                f"shared_preload_libraries = 'pg_calipers'\ncalipers.preload = on\nhot_standby = on\njit = off\nrestore_command = 'cp {d}/wal/%f %p'\nrecovery_target_name = 'lab_{k}'\nrecovery_target_action = 'promote'\nsynchronous_standby_names = ''\nprimary_conninfo = ''\nprimary_slot_name = ''\n")
        spare.sh(f"cat > {d}/data/postgresql.conf <<'E'\n{conf}E\n: > {d}/data/postgresql.auto.conf; touch {d}/data/recovery.signal; {HERE}/node.sh hba > {d}/data/pg_hba.conf; rm -f {d}/data/standby.signal; chown {u} {d}/data/postgresql.conf {d}/data/recovery.signal {d}/data/pg_hba.conf")
        spare.sh(f"cd /; setsid runuser -u {u} -- {bindir}/pg_ctl -D {d}/data -l {d}/server.log -w -t 5000 start > /dev/null 2>&1 9>&- < /dev/null", timeout=5400)
        dsn = f"host={spare.addr} port={port} user=bench dbname=postgres connect_timeout=5"

        def up():
            try:
                with connect(dsn) as c:
                    return not c.execute("SELECT pg_is_in_recovery()").fetchone()[0]
            except Exception:
                return False
        wait(up, 3600, "the restored server")
        restore_s = time.time() - t
        with connect(dsn) as c:
            m = {r[0] for r in c.execute("SELECT id FROM marks").fetchall()}
            r = compare(c, held)
            c.execute("SELECT calipers_rebuild('items_calipers'::regclass)")
        ex = exact_once(dsn, np.fromfile(DATA / DS / "tune.f32", np.float32).reshape(-1, meta()["dim"])[:5], k, workers=2)
        what = f"backup {backup_s:.0f} s, restore {restore_s:.0f} s, marks {'right' if 2 * k in m and 2 * k + 1 not in m else 'WRONG'}, rows {r}, exact {ex}"
        if 2 * k not in m or 2 * k + 1 in m or r["lost"] or r["unexpected"] or r["wrong_vectors"] or ex["wrong"] or not ex["checked"]:
            raise RuntimeError(what)
        return what
    finally:
        spare.sh(f"kill $(cat {d}/receive.pid) 2>/dev/null || true; [ ! -f {d}/data/postmaster.pid ] || runuser -u {u} -- {bindir}/pg_ctl -D {d}/data -m immediate -w stop >/dev/null || true; rm -rf -- {d}", check=False)


def library(version):
    """Another pg_calipers on every node: the standbys first, then a switchover, then the old primary."""
    v = {"new": (CFG["NEXT_VERSION"], CFG["NEXT_URL"], CFG["NEXT_SHA256_arm64"]), "old": (CFG["CALIPERS_VERSION"], CFG["CALIPERS_URL"], CFG["CALIPERS_SHA256_arm64"])}[version]
    deb = f"postgresql-{CFG['PGMAJOR']}-pg-calipers_{v[0]}_arm64.deb"

    def put(n):
        H[n].sh(f"cd /lab/dl && (echo '{v[2]}  {deb}' | sha256sum -c --quiet 2>/dev/null || curl -fsSL --retry 5 -o {deb} {v[1]}/{deb}) && echo '{v[2]}  {deb}' | sha256sum -c --quiet && {HERE}/node.sh calipers /lab/dl/{deb}")
        s, body = rest(n, "/restart", "POST", {})
        if s != 200:
            raise RuntimeError(f"restart of {n}: {s} {body}")
        wait(healthy, 1800, f"{n} to come back")
    was = leader()
    for n in [n for n in NODES if n != was]:
        put(n)
    moved = switchover()
    put(was)
    with connect(RW) as c:
        if version == "new":
            c.execute("ALTER EXTENSION pg_calipers UPDATE")
        ext = c.execute("SELECT extversion FROM pg_extension WHERE extname = 'pg_calipers'").fetchone()[0]
        bad = c.execute("SELECT count(*) FROM pg_index WHERE NOT indisvalid").fetchone()[0]
    if bad:
        raise RuntimeError(f"{bad} invalid indexes")
    return f"library {v[0]} on all nodes, extension {ext}; {moved}"


EVENTS = {"switchover": (switchover, True), "kill9": (kill9, True), "diskfull": (diskfull, True), "reindex": (reindex, True), "pitr": (pitr, False),
          "update": (lambda: library("new"), True), "back": (lambda: library("old"), True)}


def own_events():
    e = CFG["B_EVENTS"].split()
    if not LOCAL and "spare" not in (LAB / "hosts").read_text():
        e = [x for x in e if x != "pitr"]  # (the restore needs the spare machine)
    return [x for x in e if x in EVENTS and (x not in ("update", "back") or CFG["NEXT_VERSION"])]


# ---------------------------------------------------------------- the soak

def soak():
    RUNDIR.mkdir(exist_ok=True)
    hours, q0, q1 = float(os.environ.get("B_HOURS", CFG["B_SOAK_HOURS"])), float(CFG["B_QUIET_FROM"]), float(CFG["B_QUIET_TO"])
    rate, clients = R.done("load_rate")["searches_s"], int(CFG["B_CONNECTIONS"])
    wait(healthy, 600, "a healthy cluster")
    start = time.time()
    until = start + hours * 3600
    Lock().free()
    for name in ("primary", "standby"):  # (an earlier soak's windows keep their file under another name)
        p = RESULTS / f"raw-search-{name}.jsonl"
        if p.exists():
            p.rename(RESULTS / f"raw-search-{name}-before-{int(start)}.jsonl")
    (RUNDIR / "soak").write_text(str(start))
    ws = Writers(hours * 3600)
    searches = [subprocess.Popen([str(HERE / "loadgen"), "-d", dsn, *map(str, search_args()), "-n", str(n), "-t", str(int(hours * 3600)), "-w", "0", "-r", str(rate * share), "--keep", "--window", str(WINDOW),
                                  "-o", str(RESULTS / f"raw-search-{name}.jsonl"), "--seed", str(int(start))], stdout=open(RUNDIR / f"search-{name}.out", "w"), stderr=subprocess.STDOUT)
                for name, dsn, share, n in (("primary", RW, 0.9, clients), ("standby", RO, 0.1, max(4, clients // 8)))]
    ck = SPAWN.Process(target=checker, args=(until,))
    ck.start()
    over = threading.Event()

    def monitor():
        while not over.wait(60 if not LOCAL else 10):
            m = members()
            for n in NODES:
                try:
                    s = H[n].stats("patroni") if not LOCAL or (Path(pgdata(n)) / "postmaster.pid").exists() else {}
                    R.emit("memory", node=n, hour=round((time.time() - start) / 3600, 4), anon_mb=s["anon_mb"], oom_kills=s["oom_kills"], role=m.get(n, {}).get("role"), lag=m.get(n, {}).get("lag"),
                           disk_used_mb=int(H[n].sh(f"df --output=used -BM {lab.NVME} | tail -1").strip(" M\n")), written_mb=round(s["disk_written"] / 1e6))
                except Exception as e:
                    R.emit("note", node=n, what=f"no memory reading: {str(e)[:120]}")
    mon = threading.Thread(target=monitor, daemon=True)
    mon.start()
    try:
        for part in (0, q1):
            time.sleep(max(0, min(start + part * 3600, until) - time.time()))
            for name in own_events():
                if time.time() < min(until, start + (q0 if part == 0 else hours) * 3600) - AFTER_S:
                    do(name, *EVENTS[name])
        time.sleep(max(0, until - time.time()))
    finally:
        bad = ws.stop()
        for p in searches:
            p.wait(120)
        ck.join(300)
        over.set()
        mon.join(120)
    held = [dict(np.load(RUNDIR / f"writer-{w}.npz")) for w in range(W)]
    R.emit("writers", asked=float(CFG["B_WRITES_S"]), rate=round(sum(float(h["done"]) / float(h["seconds"]) for h in held), 1), unsure=int(sum(int(h["unsure"]) for h in held)), errors=int(sum(int(h["errors"]) for h in held)))
    for name in ("primary", "standby"):
        last = (RUNDIR / f"search-{name}.out").read_text().strip().splitlines()
        R.emit("search", where=name, **(json.loads(last[-1]) if last and last[-1].startswith("{") else {"error": " ".join(last)[-300:]}))
    if bad:
        raise RuntimeError("; ".join(bad))
    wait(healthy, 1800 if not LOCAL else 120, "a healthy cluster")
    with connect(RW) as c:
        R.emit("rows", why="end", **compare(c, held, 20_000 if not LOCAL else 4000))
    R.emit("exact", node="end", **exact_once(RW, np.fromfile(DATA / DS / "tune.f32", np.float32).reshape(-1, meta()["dim"])[:20], 99))
    say("soak done")


def begin(kind, force):
    start = float((RUNDIR / "soak").read_text())
    hour = (time.time() - start) / 3600
    if not time.time() < start + float(os.environ.get("B_HOURS", CFG["B_SOAK_HOURS"])) * 3600:
        sys.exit("no soak runs")
    if float(CFG["B_QUIET_FROM"]) <= hour < float(CFG["B_QUIET_TO"]) and not force:
        sys.exit(f"hour {hour:.1f} of the soak is in its quiet part (hours {CFG['B_QUIET_FROM']} to {CFG['B_QUIET_TO']}), which the memory check needs. Wait, or give --force")
    Lock().take(kind)
    before = quiet(kind)
    node = leader()
    (RUNDIR / "begun").write_text(json.dumps(dict(kind=kind, before=before, node=node, t0=time.time())))
    print(node)


def finish(kind, node):
    b = json.loads((RUNDIR / "begun").read_text())
    assert (b["kind"], b["node"]) == (kind, node), f"begun: {b}"
    err = None
    try:
        t = time.time()
        if kind == "lose":  # the drive came back blank: a file system on it, and Patroni copies the primary
            H[node].node("disk")
            H[node].node("patroni", "START")
        # (Patroni shows the lost primary as a healthy leader until its lease ends: the node is back when another one leads)
        wait(lambda: healthy() and leader() != node, 3600 if not LOCAL else 300, f"{node} to follow again")
        detail = f"{node} back {time.time() - b['t0']:.0f} s after the event began ({time.time() - t:.0f} s after the machine or network did); {leader()} leads"
    except Exception as e:
        err, detail = e, ""
    try:
        judge(kind, b["before"], b["t0"], time.time(), detail, err)
    finally:
        Lock().free()


if __name__ == "__main__":
    what, a = sys.argv[1], [x for x in sys.argv[2:] if x != "--force"]
    if what in ("setup", "soak"):
        {"setup": setup, "soak": soak}[what]()
    elif what == "begin":
        begin(a[0], "--force" in sys.argv)
    elif what == "finish":
        finish(*a)
    elif what in EVENTS:  # one event by hand, beside a running soak
        do(what, *EVENTS[what])
    else:
        sys.exit(__doc__)
