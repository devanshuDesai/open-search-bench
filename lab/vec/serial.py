"""SERIALIZABLE: how often a transaction that searches, then writes, fails with a serialization
failure (SQLSTATE 40001), when the search goes through calipers, through HNSW, or through no vector
index.

The objection: an index that takes no predicate locks of its own (its access method sets
ampredlocks to false, as pgvector's HNSW and IVFFlat) has Postgres lock the whole index for each
scan under SERIALIZABLE, so every insert into the table conflicts with every search that runs
beside it; a sequential scan locks the whole table. pg_calipers (0.3.0) locks the lists a search
read, or their groups (see its README), and checks an insert against the lock of its row's list.
Postgres turns a transaction's page locks on one relation into one lock of the relation past
max_pred_locks_per_relation (by default PRED_LOCKS / 2 - 1), so PRED_LOCKS sets how many lists a
search can lock. This measures what each costs, and against what.

One cluster (PORT, loopback only), a table of ROWS rows of Cohere 1M (halfvec, a b-tree primary
key), and in turn: a calipers index (searched at calipers.recall = 0.95), an HNSW index (m 16,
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

RECALL sets calipers.recall (0.95), EF sets HNSW's ef_search (40, as shipped).

ENGINES may also name calipers_pages: a calipers index WITH (codes_in_pages = true), format 4, which
keeps its codes in the pages too. Up to pg_calipers 181abd9 its inserts had no built rows' bmax and
checked ELSEWHERE with every row, so each conflicted with each search of some lists beside it.

TENANTS=n (0: off): the table has a column tenant (id mod n), and each transaction picks a tenant
at random, searches only its rows (WHERE tenant = t), and inserts its new row into it. calipers's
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

MODE=absent: each transaction is insert-if-absent. It takes the next item (a vector not in the
table) from a shared queue that hands each item to DUP (2) clients in a row, as a queue that
delivers a message at least once can; searches the item's tenant for it; and inserts it (with
src, its number) only if no row is nearer than EPS (cosine distance 0.001), then commits. After the
run: items offered, rows inserted, duplicates (rows past the first for an item), items with no
row (missing); for each duplicate, whether the search, run alone after the run, finds a copy
(dup_found_alone), and whether the two transactions that inserted it ran together: each INSERT
returns its transaction's id and snapshot (pg_current_xact_id, pg_current_snapshot; under
SERIALIZABLE the snapshot of the transaction's first statement, its search), and a duplicate is
dup_concurrent if neither snapshot saw the other transaction commit. dup_ssi counts the duplicates
that are both: no serial order of the two gives them, unless the search that missed the copy would
miss it run alone too. (A duplicate whose second transaction's snapshot saw the first commit came
from a search that missed a committed copy: the approximate search, not the isolation.) And
copy_found, the share of 200 inserted items whose search alone finds a copy. Commits then count
each committed transaction, inserted or found.

MODE=near: as plain, but the new row lies near the transaction's own query (the query plus a
random vector of NEAR_NOISE times its length, 0.1: a cosine distance of about 0.005), not an
unrelated vector. The write then lands where the search read, in the lists that searches of
nearby queries lock: plain mode's unrelated rows favour per-list locks.

REINDEX_AT=s (0: off): s seconds into each run, a separate connection runs REINDEX INDEX
CONCURRENTLY on the index while the clients go on (with the build's maintenance_work_mem). Logged: its time (reindex_s), whether it ended before
the clients stopped (reindex_in_run; if not, the run waits for it), and any error (reindex_err).

READ_SHARE=p: a share p of the transactions only search (no INSERT; not declared READ ONLY), then
commit; logged apart (reads, read_failed_share). SEARCHES=n: each transaction runs n searches (n
query vectors, one tenant) before its INSERT.

Engines ivfflat (pgvector IVFFlat: lists max(10, ROWS / 1000), ivfflat.probes IVF_PROBES, 10) and
vchordrq (VectorChord: lists max(16, ROWS / 500), vchordrq.probes VCHORD_PROBES, 20, epsilon 1.9;
the cluster then preloads vchord) take no predicate locks of their own either, as HNSW.

Engines hnsw_part and seq_part (with TENANTS): the table is partitioned by LIST (tenant), one
partition per tenant, with an HNSW index on each partition (hnsw_part) or none (seq_part: a scan of
the tenant's partition, exact). A search then locks one partition's index or table whole, so an
insert conflicts only with searches of its tenant. Their lock count is the relation-level SIRead
locks a search holds (lock_relations).

RUNS=n: n runs of each engine, the levels in turn in reverse order (SERIALIZABLE first in runs 0,
2, ...). FRESH=1: each run loads the table and builds the index anew, so each level starts on the
same table. RETRY=1 waits before each new attempt a random time up to BACKOFF_MS * 2^(attempt - 1)
(1 ms; at most BACKOFF_CAP_MS, 100 ms); BACKOFF_MS=0 retries at once. A transaction still
retrying at the stop is counted (unfinished) with its age (unfinished_ms_max), as the p99 of
committed transactions leaves it out. max_connections is max(40, CLIENTS + 10). The clients are
threads of one Python process on the same CPUs as Postgres.

Before each SERIALIZABLE run, what a search locks of the index: for LOCK_Q query vectors (other
than the recall's), each in a SERIALIZABLE transaction of its own, the SIRead locks it holds on the
index after the search (pg_locks). Logged: the index's lists (calipers: its built rows / 64), the mean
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
ENGINES = os.environ.get("ENGINES", "calipers,hnsw,none").split(",")
LEVELS = os.environ.get("LEVELS", "serializable,read committed").split(",")
RECALL = float(os.environ.get("RECALL", "0.95"))  # calipers.recall
EF = int(os.environ.get("EF", "40"))  # hnsw.ef_search
RECALL_Q = int(os.environ.get("RECALL_Q", "200"))  # query vectors for the recall measure
LOCK_Q = int(os.environ.get("LOCK_Q", "50"))  # query vectors for the lock count
TENANTS = int(os.environ.get("TENANTS", "0"))  # tenants (0: none; see the module's text)
SKEW = float(os.environ.get("SKEW", "0"))  # Zipf exponent of the tenants' sizes and traffic (0: one size)
RETRY = os.environ.get("RETRY", "0") == "1"
WAL_MINIMAL = os.environ.get("WAL_MINIMAL", "0") == "1"  # wal_level = minimal (see the module's text)
MODE = os.environ.get("MODE", "plain")  # plain, near, or absent (insert-if-absent; see the module's text)
ABSENT = MODE == "absent"
NEAR = MODE == "near"
NEAR_NOISE = float(os.environ.get("NEAR_NOISE", "0.1"))  # (near) the noise's length, as a share of the query's
REINDEX_AT = float(os.environ.get("REINDEX_AT", "0"))  # seconds into a run for REINDEX CONCURRENTLY (0: none)
DUP = int(os.environ.get("DUP", "2"))  # (absent) clients each item is handed to
EPS = float(os.environ.get("EPS", "0.001"))  # (absent) a row nearer than this is a copy
READ_SHARE = float(os.environ.get("READ_SHARE", "0"))  # share of transactions that only search
SEARCHES = int(os.environ.get("SEARCHES", "1"))  # searches per transaction (plain)
RUNS = int(os.environ.get("RUNS", "1"))
FRESH = os.environ.get("FRESH", "0") == "1"  # load and build anew before each run
BACKOFF_MS = float(os.environ.get("BACKOFF_MS", "1"))  # (RETRY) first wait's upper bound
BACKOFF_CAP_MS = float(os.environ.get("BACKOFF_CAP_MS", "100"))
IVF_PROBES = int(os.environ.get("IVF_PROBES", "10"))
VCHORD_PROBES = int(os.environ.get("VCHORD_PROBES", "20"))
WEIGHTS = (lambda w: w / w.sum())(1.0 / np.arange(1, TENANTS + 1) ** SKEW) if TENANTS else None
CUM = list(np.cumsum(WEIGHTS)) if TENANTS else None
QUERIES = 10_000  # query vectors: the last rows of Cohere 1M, never inserted
SQL = "SELECT id FROM s WHERE tenant = %s::int ORDER BY embedding <=> %s LIMIT 10" if TENANTS else "SELECT id FROM s ORDER BY embedding <=> %s LIMIT 10"
# (absent) the same search with each row's distance: parameters (q, tenant, q), or (q, q)
SQL_D = ("SELECT id, embedding <=> %s FROM s WHERE tenant = %s::int ORDER BY embedding <=> %s LIMIT 10" if TENANTS
         else "SELECT id, embedding <=> %s FROM s ORDER BY embedding <=> %s LIMIT 10")


def near(cur, q, tenant):
    """(absent) the distance of the nearest row the search gives, or None."""
    rows = cur.execute(SQL_D, (q, tenant, q) if TENANTS else (q, q)).fetchall()
    return min((r[1] for r in rows), default=None)


def tenant_of(j):
    """(absent) item j's tenant: drawn by the weights with seed j, or j mod TENANTS."""
    return (random.Random(j).choices(range(TENANTS), cum_weights=CUM)[0] if SKEW else j % TENANTS) if TENANTS else 0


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
                f"max_connections = {max(40, CLIENTS + 10)}\nmax_pred_locks_per_transaction = {PRED_LOCKS}\nmax_pred_locks_per_relation = {PRED_REL}\njit = off\nmax_parallel_workers_per_gather = 0\n"
                f"shared_preload_libraries = 'pg_calipers{", vchord" if "vchordrq" in ENGINES else ""}'\n" + ("wal_level = minimal\nmax_wal_senders = 0\n" if WAL_MINIMAL else ""))
    W.pg("pg_ctl", "-D", DIR, "-l", DIR / "log", "-w", "start")
    with psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_calipers")
        if "vchordrq" in ENGINES:
            c.execute("CREATE EXTENSION IF NOT EXISTS vchord CASCADE")


def load(engine):
    part = engine.endswith("_part")
    assert TENANTS or not part, "partitions need TENANTS"
    with connect() as c:
        c.execute("DROP TABLE IF EXISTS s")
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("lt", ">i4"), ("tenant", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", ds.d)])
        tenants = (np.random.default_rng(7).choice(TENANTS, size=ROWS, p=WEIGHTS) if SKEW else np.arange(ROWS) % TENANTS) if TENANTS else np.zeros(ROWS, dtype=np.int64)
        # (the CREATE and the COPY in one transaction: under wal_level = minimal the COPY writes no WAL)
        with c.transaction():
            cols = f"id int, tenant int, embedding halfvec({ds.d})" + (", src int" if ABSENT else "")
            if part:
                c.execute(f"CREATE TABLE s ({cols}, PRIMARY KEY (id, tenant)) PARTITION BY LIST (tenant)")
                for t in range(TENANTS):
                    c.execute(f"CREATE TABLE s_p{t} PARTITION OF s FOR VALUES IN ({t})")
            else:
                c.execute(f"CREATE TABLE s ({cols}, PRIMARY KEY (id))")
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
        if engine in ("calipers", "calipers_pages"):
            c.execute(f"CREATE INDEX s_ix ON s USING calipers (embedding halfvec_cosine_ops{', tenant' if TENANTS else ''})"
                      + (" WITH (codes_in_pages = true)" if engine == "calipers_pages" else ""))
        elif engine == "btree":
            c.execute("CREATE INDEX s_ix ON s (tenant)")
        elif engine == "ivfflat":
            c.execute("SET maintenance_work_mem = '2GB'")
            c.execute(f"CREATE INDEX s_ix ON s USING ivfflat (embedding halfvec_cosine_ops) WITH (lists = {max(10, ROWS // 1000)})")
        elif engine == "vchordrq":
            c.execute(f"CREATE INDEX s_ix ON s USING vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\n"
                      f"[build.internal]\nlists = [{max(16, ROWS // 500)}]\nspherical_centroids = true\nbuild_threads = 4\n$$)")
        elif engine in ("hnsw", "hnsw_part"):  # (on a partitioned table: an index on each partition)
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


class Items:
    """(absent) the queue: item j (a vector of Cohere 1M not in the table) handed out DUP times in a row."""
    def __init__(self, start):
        self.start, self.n, self.lock = start, 0, threading.Lock()

    def take(self):
        with self.lock:
            j = self.start + self.n // DUP
            self.n += 1
        if j >= ds.n - QUERIES:
            raise RuntimeError("out of new vectors")
        return j

    def offered(self):
        return -(-self.n // DUP)


def job(rng, items):
    """The next transaction: its kind (read: search only), query vectors, tenant and (absent) item."""
    if ABSENT:
        j = items.take()
        return dict(read=False, qs=[HalfVector(ds.base[j])], tenant=tenant_of(j), src=j, nid=None, first=None, tries=0)
    qi = [ds.n - 1 - rng.randrange(QUERIES) for _ in range(SEARCHES)]
    qs = [HalfVector(ds.base[i]) for i in qi]
    tenant = (rng.choices(range(TENANTS), cum_weights=CUM)[0] if SKEW else rng.randrange(TENANTS)) if TENANTS else 0
    return dict(read=READ_SHARE > 0 and rng.random() < READ_SHARE, qs=qs, qv=ds.base[qi[0]], tenant=tenant, src=None, nid=None, first=None, tries=0)


def client(k, level, engine, pool, items, stop, out):
    rng = random.Random(1000 * k + len(level))
    nrng = np.random.default_rng(1000 * k + len(level))  # (near) the noise
    c = connect(autocommit=False)
    c.execute(f"SET default_transaction_isolation = '{level}'")
    settings(c, engine)
    c.commit()
    o = dict(done=0, fails=0, other=0, reads=0, read_fails=0, inserted=0, found=0, times=[], steps=[], why={}, unfinished=[], ins=[])
    x = None  # the transaction to run (with RETRY, again after a 40001)
    while not stop.is_set():
        x = x or job(rng, items)
        t0 = time.perf_counter()
        try:
            with c.cursor() as cur:
                d = None
                for q in x["qs"]:
                    if ABSENT:
                        d = near(cur, q, x["tenant"])
                    else:
                        cur.execute(SQL, (x["tenant"], q) if TENANTS else (q,))
                        cur.fetchall()
                t1 = time.perf_counter()
                write = not x["read"] and not (ABSENT and d is not None and d < EPS)
                if write:
                    x["nid"] = pool.take() if x["nid"] is None else x["nid"]
                    if ABSENT:
                        cur.execute("INSERT INTO s (id, tenant, embedding, src) VALUES (%s, %s, %s, %s) RETURNING pg_current_xact_id()::text, pg_current_snapshot()::text",
                                    (x["nid"], x["tenant"], HalfVector(ds.base[x["src"]]), x["src"]))
                        x["xs"] = cur.fetchone()
                    else:
                        if NEAR and "v" not in x:  # (the same row on a retry)
                            q = x["qv"].astype(np.float32)
                            g = nrng.standard_normal(len(q)).astype(np.float32)
                            x["v"] = HalfVector(q + NEAR_NOISE * np.linalg.norm(q) / np.linalg.norm(g) * g)
                        cur.execute("INSERT INTO s (id, tenant, embedding) VALUES (%s, %s, %s)", (x["nid"], x["tenant"], x["v"] if NEAR else HalfVector(ds.base[x["nid"]])))
                t2 = time.perf_counter()
            c.commit()
            t3 = time.perf_counter()
            if x["read"]:
                o["reads"] += 1
            else:
                o["done"] += 1
                o["inserted" if write else "found"] += 1
                if write and ABSENT:
                    o["ins"].append((x["src"], *x["xs"]))
                o["times"].append(t3 - (x["first"] or t0))
                o["steps"].append((t1 - t0, t2 - t1, t3 - t2))
            x = None
        except psycopg.errors.SerializationFailure:
            c.rollback()
            o["read_fails" if x["read"] else "fails"] += 1
            if RETRY:
                x["first"], x["tries"] = x["first"] or t0, x["tries"] + 1
                if BACKOFF_MS:
                    stop.wait(rng.uniform(0, min(BACKOFF_CAP_MS, BACKOFF_MS * 2 ** (x["tries"] - 1))) / 1e3)
            else:
                x = None
        except Exception as e:
            c.rollback()
            o["other"] += 1
            o["why"][type(e).__name__] = o["why"].get(type(e).__name__, 0) + 1
            x = None
    if x and x["first"]:
        o["unfinished"].append(time.perf_counter() - x["first"])
    c.close()
    out[k] = o


def settings(c, engine):
    if engine.startswith("calipers"):
        c.execute(f"SET calipers.recall = {RECALL}")
    elif engine == "ivfflat":
        c.execute(f"SET ivfflat.probes = {IVF_PROBES}")
        if TENANTS:
            c.execute("SET ivfflat.iterative_scan = relaxed_order")
    elif engine == "vchordrq":
        c.execute(f"SET vchordrq.probes = '{VCHORD_PROBES}'")
        c.execute("SET vchordrq.epsilon = 1.9")
    elif engine in ("hnsw", "hnsw_part"):
        c.execute(f"SET hnsw.ef_search = {EF}")
        if TENANTS and engine == "hnsw":  # (a partition holds one tenant: no filter to iterate past)
            c.execute("SET hnsw.iterative_scan = relaxed_order")


def recall(engine):
    """The search's recall of the 10 nearest rows, against a sequential scan of the table now: over tenants drawn as the
    transactions draw them (by weight where they are skewed; until 2026-12-24 every tenant had the same share here)."""
    draw = random.Random(20261224)
    who = [draw.choices(range(TENANTS), cum_weights=CUM)[0] if TENANTS and SKEW else i for i in range(RECALL_Q)]
    qs = [HalfVector(ds.base[ds.n - 1 - i * (QUERIES // RECALL_Q)]) for i in range(RECALL_Q)]
    with connect() as c:
        settings(c, engine)
        got = [{r[0] for r in c.execute(SQL, args(q, i)).fetchall()} for i, q in zip(who, qs)]
        c.execute("SET enable_indexscan = off")
        c.execute("SET enable_bitmapscan = off")
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + SQL, args(qs[0], 0)).fetchall())
        assert "Index" not in plan, plan
        true = [{r[0] for r in c.execute(SQL, args(q, i)).fetchall()} for i, q in zip(who, qs)]
    return float(np.mean([len(g & t) / max(1, len(t)) for g, t in zip(got, true)]))


def locks(engine):
    """What a SERIALIZABLE search locks of the index s_ix (see the module's text); {} without one."""
    if engine not in ("calipers", "calipers_pages", "hnsw", "btree", "hnsw_part", "seq_part", "ivfflat", "vchordrq"):
        return {}
    qs = [HalfVector(ds.base[ds.n - 2 - i * (QUERIES // LOCK_Q)]) for i in range(LOCK_Q)]
    if engine.endswith("_part"):  # (what a search holds of any relation: its partition, or that partition's index)
        rels, pages, names = [], [], set()
        with connect(autocommit=False) as c:
            for i, q in enumerate(qs):
                c.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                settings(c, engine)
                c.execute(SQL, args(q, i)).fetchall()
                rows = c.execute("SELECT locktype, relation::regclass::text FROM pg_locks WHERE pid = pg_backend_pid() AND mode = 'SIReadLock'").fetchall()
                c.rollback()
                rels.append(sum(1 for t, _ in rows if t == "relation"))
                pages.append(sum(1 for t, _ in rows if t == "page"))
                names |= {"index" if n.endswith("_idx") else "partition" for t, n in rows if t == "relation"}
        return dict(lists=0, lock_relations=f"{np.mean(rels):.2f}", lock_relation_kinds="+".join(sorted(names)) or "-", lock_pages=f"{np.mean(pages):.1f}",
                    lock_whole=f"{np.mean([r > 0 for r in rels]):.2f}")
    with connect(autocommit=False) as c:
        lists = c.execute("SELECT greatest(1, built_rows / 64) FROM calipers_index_info('s_ix'::regclass)").fetchone()[0] if engine.startswith("calipers") else 0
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
            n_values.append(sum(1 for pg in pages if -(2 ** 31) <= pg < -(2 ** 30)))  # (calipers's filter-value targets)
            n_pages.append(len(pages))
            rel = any(t == "relation" for t, _ in rows)
            n_lists.append(len(ls))
            n_groups.append(len(gs))
            whole.append(rel)
            cover = ls | {l for g in gs for l in range(g * per, min(lists, (g + 1) * per))}
            covered.append(1.0 if rel or not lists else len(cover) / lists)
    return dict(lists=lists, lock_lists=f"{np.mean(n_lists):.1f}", lock_groups=f"{np.mean(n_groups):.1f}", lock_values=f"{np.mean(n_values):.1f}",
                lock_pages=f"{np.mean(n_pages):.1f}", lock_whole=f"{np.mean(whole):.2f}", covered="-" if TENANTS else f"{np.mean(covered):.3f}")


def visible(xid, snap):
    """Whether a transaction id (text) is visible in a snapshot (pg_snapshot text, 'xmin:xmax:xip,...')."""
    xmin, xmax, xip = snap.split(":")
    return int(xid) < int(xmin) or (int(xid) < int(xmax) and xid not in xip.split(","))


def concurrent(recs):
    """Whether two of the (xid, snapshot) of an item's committed inserts ran together: neither saw the other commit."""
    return any(not visible(a[0], b[1]) and not visible(b[0], a[1]) for i, a in enumerate(recs) for b in recs[i + 1:])


def dupes(engine, items, ins=()):
    """(absent) after a run: items offered, rows and duplicates, whether the search alone finds a copy, and
    whether the inserting transactions ran together (`ins`: (src, xid, snapshot) of each committed insert)."""
    lo, hi = items.start, items.start + items.offered()
    by = {}
    for j, xid, snap in ins:
        by.setdefault(j, []).append((xid, snap))
    with connect() as c:
        settings(c, engine)
        per = c.execute("SELECT src, count(*), min(tenant) FROM s WHERE src >= %s AND src < %s GROUP BY src", (lo, hi)).fetchall()
        dup = [(j, n, t) for j, n, t in per if n > 1]
        found = {j: (lambda d: d is not None and d < EPS)(near(c, HalfVector(ds.base[j]), t)) for j, _, t in dup}
        alone = sum(found.values())
        conc = {j for j, n, _ in dup if len(by.get(j, ())) >= n and concurrent(by[j])}
        unrecorded = sum(1 for j, n, _ in dup if len(by.get(j, ())) < n)
        sample = random.Random(5).sample(per, min(200, len(per)))
        copy = np.mean([(lambda d: d is not None and d < EPS)(near(c, HalfVector(ds.base[j]), t)) for j, _, t in sample]) if sample else float("nan")
    return dict(items=hi - lo, rows_inserted=sum(n for _, n, _ in per), duplicates=sum(n - 1 for _, n, _ in dup), dup_items=len(dup),
                dup_found_alone=alone, dup_concurrent=len(conc), dup_ssi=sum(1 for j in conc if found[j]), dup_unrecorded=unrecorded,
                missing=(hi - lo) - len(per), copy_found=f"{copy:.3f}")


def run(engine, level, r=0):
    pool, stop, out = Pool(), threading.Event(), {}
    with connect() as c:
        settings(c, engine)
        plan = "\n".join(r_[0] for r_ in c.execute("EXPLAIN " + SQL, args(HalfVector(ds.base[-1]), 0)).fetchall())
        rows0, next_id = c.execute("SELECT count(*), coalesce(max(id), -1) + 1 FROM s").fetchone()
        start = max(ROWS, c.execute("SELECT coalesce(max(src), -1) + 1 FROM s").fetchone()[0]) if ABSENT else 0
    pool.next = next_id  # (each run inserts new rows after the last run's)
    items = Items(start)
    lk = locks(engine) if level == "serializable" else {}
    ts = [threading.Thread(target=client, args=(k, level, engine, pool, items, stop, out)) for k in range(CLIENTS)]
    rx = {}
    if REINDEX_AT and engine not in ("none", "seq_part") and not engine.endswith("_part"):
        def reindex():
            if stop.wait(REINDEX_AT):
                return
            t0 = time.perf_counter()
            try:
                with connect() as c:
                    if engine in ("ivfflat", "hnsw"):  # (as for its build: `index`)
                        c.execute("SET maintenance_work_mem = '2GB'")
                    c.execute("REINDEX INDEX CONCURRENTLY s_ix")
                rx["s"] = time.perf_counter() - t0
            except Exception as e:
                rx["err"] = f"{type(e).__name__}: {str(e).splitlines()[0][:120]}"
            rx["ended_in_run"] = not stop.is_set()
        ts.append(threading.Thread(target=reindex))
    for t in ts:
        t.start()
    time.sleep(RUN_S)
    stop.set()
    for t in ts:
        t.join()
    tot = lambda key: sum(o[key] for o in out.values())
    done, fails, reads, read_fails = tot("done"), tot("fails"), tot("reads"), tot("read_fails")
    times = sorted(x for o in out.values() for x in o["times"])
    unfinished = [x for o in out.values() for x in o["unfinished"]]
    why = {}
    for o in out.values():
        for kk, v in o["why"].items():
            why[kk] = why.get(kk, 0) + v
    steps = np.array([x for o in out.values() for x in o["steps"]]).reshape(-1, 3)
    med = lambda j: f"{np.median(steps[:, j]) * 1e3:.2f}" if len(steps) else "nan"
    pct = lambda p: times[min(len(times) - 1, int(p * len(times)))] * 1e3 if times else float("nan")
    ab = dupes(engine, items, [r_ for o in out.values() for r_ in o["ins"]]) if ABSENT else {}
    rec = recall(engine)
    log("serial", W.DS, build=os.environ.get("RUN_LABEL", W.LABEL), engine=engine, level=level.replace(" ", "_"), run=r, fresh=int(FRESH), mode=MODE, clients=CLIENTS, run_s=RUN_S, rows=rows0,
        tenants=TENANTS, skew=SKEW, read_share=READ_SHARE, searches=SEARCHES, retry=int(RETRY), backoff_ms=BACKOFF_MS if RETRY else "-",
        retries_per_commit=f"{fails / max(1, done):.3f}" if RETRY else "-", unfinished=len(unfinished), unfinished_ms_max=f"{max(unfinished) * 1e3:.0f}" if unfinished else "-",
        pred_locks=PRED_LOCKS, pred_rel=PRED_REL,
        knob=f"recall={RECALL}" if engine.startswith("calipers") else f"ef_search={EF}" if engine.startswith("hnsw") else f"probes={IVF_PROBES}" if engine == "ivfflat" else f"probes={VCHORD_PROBES}" if engine == "vchordrq" else "-", recall10=f"{rec:.4f}",
        plan="bitmap" if "Bitmap" in plan else "index" if "Index Scan" in plan else "seq", commits=done, commits_per_s=f"{done / RUN_S:.0f}", serialization_failures=fails,
        failed_share=f"{fails / max(1, done + fails):.3f}", reads=reads, read_failed_share=f"{read_fails / max(1, reads + read_fails):.3f}" if READ_SHARE else "-",
        inserted=tot("inserted"), found=tot("found"), other_errors=tot("other"), other_kinds=";".join(f"{a}:{b}" for a, b in why.items()) or "-",
        ms_p50=f"{pct(0.5):.2f}", ms_p99=f"{pct(0.99):.2f}", search_ms_p50=med(0), insert_ms_p50=med(1), commit_ms_p50=med(2), **ab, **lk,
        **(dict(reindex_at=REINDEX_AT, reindex_s=f"{rx['s']:.1f}" if "s" in rx else "-", reindex_in_run=int(bool(rx.get("ended_in_run"))), reindex_err=rx.get("err", "-")) if REINDEX_AT else {}),
        **(dict(near_noise=NEAR_NOISE) if NEAR else {}))
    print(f"{engine} {level} run {r}: {done} commits, {fails} failed" + (f", {ab['duplicates']} duplicates" if ab else ""), flush=True)


def main():
    setup()
    try:
        for engine in ENGINES:
            for r in range(RUNS):
                for i, level in enumerate(LEVELS if r % 2 == 0 else LEVELS[::-1]):
                    if FRESH or (r == 0 and i == 0):
                        load(engine)
                        build_s = index(engine)
                        print(f"{engine}: index built in {build_s:.1f} s", flush=True)
                    run(engine, level, r)
    finally:
        W.pg("pg_ctl", "-D", DIR, "-m", "fast", "-w", "stop", check=False)


if __name__ == "__main__":
    main()
