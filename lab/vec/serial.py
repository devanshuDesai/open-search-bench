"""SERIALIZABLE: how often a transaction that searches, then writes, fails with a serialization
failure (SQLSTATE 40001), when the search goes through proven, through HNSW, or through no vector
index.

The objection: an index that takes no predicate locks of its own (its access method sets
ampredlocks to false, as pgvector's HNSW and IVFFlat) has Postgres lock the whole index for each
scan under SERIALIZABLE, so every insert into the table conflicts with every search that runs
beside it; a sequential scan locks the whole table. pg_proven (0.3.0) locks the lists a search
read, or their groups (see its README), and checks an insert against the lock of its row's list.
Postgres turns a transaction's page locks on one relation into one lock of the relation past
max_pred_locks_per_relation (by default PRED_LOCKS / 2 - 1), so PRED_LOCKS sets how many lists a
search can lock. This measures what each costs, and against what.

One cluster (PORT, loopback only), a table of ROWS rows of Cohere 1M (halfvec, a b-tree primary
key), and in turn: a proven index (searched at proven.recall = 0.95), an HNSW index (m 16,
ef_construction 64, ef_search 40 as shipped), and no vector index (a sequential scan). For each,
first at SERIALIZABLE, then at READ COMMITTED for scale: CLIENTS clients for RUN_S seconds, each a
transaction at a time:
  the 10 nearest rows to a query (a vector from the top of Cohere 1M, not in the table), then
  INSERT of one new row (the next unused vector), then COMMIT ("is there a near duplicate? if not,
  add it" is the shape that needs SERIALIZABLE).
A transaction that fails with 40001 is rolled back and counted, not retried. Logged: commits,
40001 failures and their share of attempts, other errors, the median and p99 time of a committed
transaction, and the median time of its three steps (search, INSERT, COMMIT). After each run, the
recall of the search: for RECALL_Q query vectors (the same each run), the share of the 10 nearest
rows by a sequential scan of the table as it is then that the search, at the run's settings, gives.

RECALL sets proven.recall (0.95), EF sets HNSW's ef_search (40, as shipped).

TENANTS=n (0: off): the table has a column tenant (id mod n), and each transaction picks a tenant
at random, searches only its rows (WHERE tenant = t), and inserts its new row into it. proven's
index then holds the column (a filter the index applies); HNSW's does not, and searches with
hnsw.iterative_scan = relaxed_order (pgvector 0.8: without it a filter of 1 row in n leaves short
results); engine "btree" is a b-tree on tenant and no vector index (the planner then sorts the
tenant's rows by distance: exact). The recall and lock queries use tenant i mod n for query i.
SKEW=s (0: off, tenants of one size): tenant t has weight 1 / (t + 1)^s, and both the rows' tenants
(drawn with a fixed seed) and each transaction's tenant follow the weights, so large tenants get
the most traffic (s = 1, 100 tenants: tenant 0 holds about 19% of the rows and the transactions).

WAL_MINIMAL=1: wal_level = minimal, so the load (a CREATE TABLE and its COPY in one transaction)
writes no WAL: for a large ROWS on a small disk. No standby can follow such a cluster.

RETRY=1: a transaction that fails with 40001 is rolled back and run again (the same query, tenant
and new row) until it commits, as an application does. Then commits are transactions finished,
serialization_failures the attempts that failed, retries_per_commit their ratio, and the times of
a committed transaction run from its first attempt to its COMMIT.

Before each SERIALIZABLE run, what a search locks of the index: for LOCK_Q query vectors (other
than the recall's), each in a SERIALIZABLE transaction of its own, the SIRead locks it holds on the
index after the search (pg_locks). Logged: the index's lists (proven: its built rows / 64), the mean
page locks of lists and of groups, the share of searches that hold a lock of the whole index (which
HNSW always does), and the mean share of the lists the locks cover (a group's lock covers each list
in it; a lock of the whole index, every list). An insert into a covered list conflicts with the
search.

Usage: VECBENCH_PG=/root/vecbench/pg-fold python -I lab/vec/serial.py
"""
import os, random, subprocess, sys, threading, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
from common import log
from pgvector import HalfVector
from pgvector.psycopg import register_vector
import psycopg

ds = W.Dataset(W.DS)
ROOT = Path(os.environ.get("SERIAL_ROOT", "~/vecbench")).expanduser()
DIR = ROOT / "serial"
PORT = int(os.environ.get("SERIAL_PORT", "28960"))
ROWS = int(os.environ.get("ROWS", "100000"))
CLIENTS = int(os.environ.get("CLIENTS", "8"))
RUN_S = float(os.environ.get("RUN_S", "60"))
PRED_LOCKS = int(os.environ.get("PRED_LOCKS", "256"))  # max_pred_locks_per_transaction; a relation's page locks past half of it become one relation lock
PRED_REL = int(os.environ.get("PRED_REL", "-2"))  # max_pred_locks_per_relation (-2, Postgres's default: PRED_LOCKS / 2 - 1); a reload sets it
ENGINES = os.environ.get("ENGINES", "proven,hnsw,none").split(",")
LEVELS = os.environ.get("LEVELS", "serializable,read committed").split(",")
RECALL = float(os.environ.get("RECALL", "0.95"))  # proven.recall
EF = int(os.environ.get("EF", "40"))  # hnsw.ef_search
RECALL_Q = int(os.environ.get("RECALL_Q", "200"))  # query vectors for the recall measure
LOCK_Q = int(os.environ.get("LOCK_Q", "50"))  # query vectors for the lock count
TENANTS = int(os.environ.get("TENANTS", "0"))  # tenants (0: none; see the module's text)
SKEW = float(os.environ.get("SKEW", "0"))  # Zipf exponent of the tenants' sizes and traffic (0: one size)
RETRY = os.environ.get("RETRY", "0") == "1"
WAL_MINIMAL = os.environ.get("WAL_MINIMAL", "0") == "1"  # wal_level = minimal (see the module's text)  # retry a transaction that fails with 40001 until it commits
WEIGHTS = (lambda w: w / w.sum())(1.0 / np.arange(1, TENANTS + 1) ** SKEW) if TENANTS else None
CUM = list(np.cumsum(WEIGHTS)) if TENANTS else None
QUERIES = 10_000  # query vectors: the last rows of Cohere 1M, never inserted
SQL = "SELECT id FROM s WHERE tenant = %s::int ORDER BY embedding <=> %s LIMIT 10" if TENANTS else "SELECT id FROM s ORDER BY embedding <=> %s LIMIT 10"


def args(q, i):
    """The query's parameters: (tenant i mod TENANTS, q), or (q,)."""
    return (i % TENANTS, q) if TENANTS else (q,)


def connect(autocommit=True):
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=autocommit, prepare_threshold=None)
    register_vector(c)
    return c


def setup():
    if DIR.exists():
        W.pg("pg_ctl", "-D", DIR, "-m", "immediate", "-w", "stop", check=False)
        subprocess.run(["rm", "-rf", "--", str(DIR)], check=True)
    import pwd
    DIR.mkdir(mode=0o700)
    if W.AS:
        o = pwd.getpwnam("vecbench")
        os.chown(DIR, o.pw_uid, o.pw_gid)
    W.pg("initdb", "-D", DIR, "-U", "bench")
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 1GB\n"
                f"max_connections = 40\nmax_pred_locks_per_transaction = {PRED_LOCKS}\nmax_pred_locks_per_relation = {PRED_REL}\njit = off\nmax_parallel_workers_per_gather = 0\n"
                "shared_preload_libraries = 'pg_proven'\n" + ("wal_level = minimal\nmax_wal_senders = 0\n" if WAL_MINIMAL else ""))
    W.pg("pg_ctl", "-D", DIR, "-l", DIR / "log", "-w", "start")
    with psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_proven")


def load():
    with connect() as c:
        c.execute("DROP TABLE IF EXISTS s")
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("lt", ">i4"), ("tenant", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", ds.d)])
        tenants = (np.random.default_rng(7).choice(TENANTS, size=ROWS, p=WEIGHTS) if SKEW else np.arange(ROWS) % TENANTS) if TENANTS else np.zeros(ROWS, dtype=np.int64)
        # (the CREATE and the COPY in one transaction: under wal_level = minimal the COPY writes no WAL)
        with c.transaction():
            c.execute(f"CREATE TABLE s (id int PRIMARY KEY, tenant int, embedding halfvec({ds.d}))")
            with c.cursor().copy("COPY s (id, tenant, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
                copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
                for at in range(0, ROWS, 100_000):
                    x = ds.base[at:min(ROWS, at + 100_000)]
                    buf = np.empty(len(x), dtype=row)
                    buf["n"], buf["l1"], buf["id"], buf["lt"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 3, 4, np.arange(at, at + len(x)), 4, 4 + 2 * ds.d, ds.d, 0, x
                    buf["tenant"] = tenants[at:at + len(x)]
                    copy.write(buf.tobytes())
                copy.write(b"\xff\xff")
        c.execute("VACUUM ANALYZE s")


def index(engine):
    with connect() as c:
        t = time.perf_counter()
        if engine == "proven":
            c.execute(f"CREATE INDEX s_ix ON s USING proven (embedding halfvec_cosine_ops{', tenant' if TENANTS else ''})")
        elif engine == "btree":
            c.execute("CREATE INDEX s_ix ON s (tenant)")
        elif engine == "hnsw":
            c.execute("SET maintenance_work_mem = '2GB'")
            c.execute("CREATE INDEX s_ix ON s USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)")
        c.execute("CHECKPOINT")
        return time.perf_counter() - t


class Pool:
    def __init__(self):
        self.next, self.lock = ROWS, threading.Lock()

    def take(self):
        with self.lock:
            self.next += 1
            if self.next > ds.n - QUERIES:
                raise RuntimeError("out of new vectors")
            return self.next - 1


def client(k, level, engine, pool, stop, out):
    rng = random.Random(1000 * k + len(level))
    c = connect(autocommit=False)
    c.execute(f"SET default_transaction_isolation = '{level}'")
    settings(c, engine)
    c.commit()
    done = fails = other = 0
    times, steps, why = [], [], {}
    again = None  # (with RETRY: the transaction to run again, and when its first attempt began)
    while not stop.is_set():
        if again:
            q, tenant, nid, first = again
        else:
            q = HalfVector(ds.base[ds.n - 1 - rng.randrange(QUERIES)])
            tenant = (rng.choices(range(TENANTS), cum_weights=CUM)[0] if SKEW else rng.randrange(TENANTS)) if TENANTS else 0
            nid, first = None, None
        t0 = time.perf_counter()
        try:
            with c.cursor() as cur:
                cur.execute(SQL, (tenant, q) if TENANTS else (q,))
                cur.fetchall()
                t1 = time.perf_counter()
                nid = pool.take() if nid is None else nid
                cur.execute("INSERT INTO s VALUES (%s, %s, %s)", (nid, tenant, HalfVector(ds.base[nid])))
                t2 = time.perf_counter()
            c.commit()
            t3 = time.perf_counter()
            done += 1
            times.append(t3 - (first or t0))
            steps.append((t1 - t0, t2 - t1, t3 - t2))
            again = None
        except psycopg.errors.SerializationFailure:
            c.rollback()
            fails += 1
            again = (q, tenant, nid, first or t0) if RETRY else None
        except Exception as e:
            c.rollback()
            other += 1
            why[type(e).__name__] = why.get(type(e).__name__, 0) + 1
    c.close()
    out[k] = (done, fails, other, times, why, steps)


def settings(c, engine):
    if engine == "proven":
        c.execute(f"SET proven.recall = {RECALL}")
    elif engine == "hnsw":
        c.execute(f"SET hnsw.ef_search = {EF}")
        if TENANTS:
            c.execute("SET hnsw.iterative_scan = relaxed_order")


def recall(engine):
    """The search's recall of the 10 nearest rows, against a sequential scan of the table now."""
    qs = [HalfVector(ds.base[ds.n - 1 - i * (QUERIES // RECALL_Q)]) for i in range(RECALL_Q)]
    with connect() as c:
        settings(c, engine)
        got = [{r[0] for r in c.execute(SQL, args(q, i)).fetchall()} for i, q in enumerate(qs)]
        c.execute("SET enable_indexscan = off")
        c.execute("SET enable_bitmapscan = off")
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + SQL, args(qs[0], 0)).fetchall())
        assert "Index" not in plan, plan
        true = [{r[0] for r in c.execute(SQL, args(q, i)).fetchall()} for i, q in enumerate(qs)]
    return float(np.mean([len(g & t) / 10 for g, t in zip(got, true)]))


def locks(engine):
    """What a SERIALIZABLE search locks of the index s_ix (see the module's text); {} without one."""
    if engine not in ("proven", "hnsw", "btree"):
        return {}
    qs = [HalfVector(ds.base[ds.n - 2 - i * (QUERIES // LOCK_Q)]) for i in range(LOCK_Q)]
    with connect(autocommit=False) as c:
        lists = c.execute("SELECT greatest(1, built_rows / 64) FROM proven_index_info('s_ix'::regclass)").fetchone()[0] if engine == "proven" else 0
        c.rollback()
        per = -(-lists // max(1, int(lists ** 0.5 + 0.5))) if lists > 1024 else 0
        n_lists, n_groups, n_values, n_pages, whole, covered = [], [], [], [], [], []
        for i, q in enumerate(qs):
            c.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            settings(c, engine)
            c.execute(SQL, args(q, i)).fetchall()
            rows = c.execute("SELECT locktype, page FROM pg_locks WHERE pid = pg_backend_pid() AND mode = 'SIReadLock' AND relation = 's_ix'::regclass").fetchall()
            c.rollback()
            pages = [int(pg) for t, pg in rows if t == "page"]
            ls = {pg for pg in pages if 0 <= pg < lists}
            gs = {pg - lists for pg in pages if lists and pg >= lists}
            n_values.append(sum(1 for pg in pages if -(2 ** 31) <= pg < -(2 ** 30)))  # (proven's filter-value targets)
            n_pages.append(len(pages))
            rel = any(t == "relation" for t, _ in rows)
            n_lists.append(len(ls))
            n_groups.append(len(gs))
            whole.append(rel)
            cover = ls | {l for g in gs for l in range(g * per, min(lists, (g + 1) * per))}
            covered.append(1.0 if rel or not lists else len(cover) / lists)
    return dict(lists=lists, lock_lists=f"{np.mean(n_lists):.1f}", lock_groups=f"{np.mean(n_groups):.1f}", lock_values=f"{np.mean(n_values):.1f}",
                lock_pages=f"{np.mean(n_pages):.1f}", lock_whole=f"{np.mean(whole):.2f}", covered="-" if TENANTS else f"{np.mean(covered):.3f}")


def run(engine, level):
    pool, stop, out = Pool(), threading.Event(), {}
    with connect() as c:
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + SQL, args(HalfVector(ds.base[-1]), 0)).fetchall())
        rows0, next_id = c.execute("SELECT count(*), coalesce(max(id), -1) + 1 FROM s").fetchone()
    pool.next = next_id  # (each run inserts new rows after the last run's)
    lk = locks(engine) if level == "serializable" else {}
    ts = [threading.Thread(target=client, args=(k, level, engine, pool, stop, out)) for k in range(CLIENTS)]
    for t in ts:
        t.start()
    time.sleep(RUN_S)
    stop.set()
    for t in ts:
        t.join()
    done = sum(o[0] for o in out.values())
    fails = sum(o[1] for o in out.values())
    other = sum(o[2] for o in out.values())
    times = sorted(x for o in out.values() for x in o[3])
    why = {}
    for o in out.values():
        for kk, v in o[4].items():
            why[kk] = why.get(kk, 0) + v
    steps = np.array([x for o in out.values() for x in o[5]]).reshape(-1, 3)
    med = lambda j: f"{np.median(steps[:, j]) * 1e3:.2f}" if len(steps) else "nan"
    pct = lambda p: times[min(len(times) - 1, int(p * len(times)))] * 1e3 if times else float("nan")
    rec = recall(engine)
    log("serial", W.DS, build=os.environ.get("RUN_LABEL", W.LABEL), engine=engine, level=level.replace(" ", "_"), clients=CLIENTS, run_s=RUN_S, rows=rows0, tenants=TENANTS, skew=SKEW, retry=int(RETRY),
        retries_per_commit=f"{fails / max(1, done):.3f}" if RETRY else "-", pred_locks=PRED_LOCKS, pred_rel=PRED_REL,
        knob=f"recall={RECALL}" if engine == "proven" else f"ef_search={EF}" if engine == "hnsw" else "-", recall10=f"{rec:.4f}",
        plan="bitmap" if "Bitmap" in plan else "index" if "Index Scan" in plan else "seq", commits=done, commits_per_s=f"{done / RUN_S:.0f}", serialization_failures=fails,
        failed_share=f"{fails / max(1, done + fails):.3f}", other_errors=other, other_kinds=";".join(f"{a}:{b}" for a, b in why.items()) or "-",
        ms_p50=f"{pct(0.5):.2f}", ms_p99=f"{pct(0.99):.2f}", search_ms_p50=med(0), insert_ms_p50=med(1), commit_ms_p50=med(2), **lk)


def main():
    setup()
    try:
        for engine in ENGINES:
            load()
            build_s = index(engine)
            print(f"{engine}: index built in {build_s:.1f} s", flush=True)
            for level in LEVELS:
                run(engine, level)
    finally:
        W.pg("pg_ctl", "-D", DIR, "-m", "fast", "-w", "stop", check=False)


if __name__ == "__main__":
    main()
