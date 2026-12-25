"""What a table that keeps growing does to a calipers index: inserts one at a time with a query after
every `every` of them (an application that writes and reads), then eight clients inserting at once.

The index is built on the first half of the rows asked for; the second half is inserted. Logged as
the delta grows: insert time and the query's time. At the end, recall at half, once and twice
`probes` lists against the index's own exact answer over the same rows, grown and then REINDEXed.

Usage: python -I lab/vec/livewrites.py [dataset] [rows] [every] [probes]   (the benchmark Postgres must be up)"""
import sys, threading, time
import numpy as np, psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, "lab/vec")
from common import Dataset, log, recall
ds = Dataset(sys.argv[1] if len(sys.argv) > 1 else "cohere-100k")
rows = int(sys.argv[2]) if len(sys.argv) > 2 else 100_000
every = int(sys.argv[3]) if len(sys.argv) > 3 else 10
probes = int(sys.argv[4]) if len(sys.argv) > 4 else 64
src, base, name = ds.name.replace("-", "_"), rows // 2, ds.name + f"/{rows}"
dsn = "host=localhost port=28900 user=bench dbname=postgres"
conn = psycopg.connect(dsn, autocommit=True)
register_vector(conn)
cur = conn.cursor(binary=True)
cur.execute("DROP TABLE IF EXISTS live")
cur.execute("CREATE TABLE live (id int, embedding vector(%d))" % ds.d)
cur.execute("ALTER TABLE live ALTER COLUMN embedding SET STORAGE PLAIN")
cur.execute(f"INSERT INTO live SELECT id, embedding FROM {src} WHERE id < {base}")
t = time.perf_counter()
cur.execute("CREATE INDEX live_idx ON live USING calipers (embedding vector_cosine_ops)")
log("pg_live", name, step="build", rows=base, seconds=f"{time.perf_counter() - t:.1f}")
cur.execute("VACUUM (ANALYZE) live")
cur.execute(f"SET calipers.probes = {probes}")
query = lambda q: cur.execute("SELECT id FROM live ORDER BY embedding <=> %s LIMIT 10", (q,), prepare=True).fetchall()

# One client: insert, and every `every` inserts a query (a new one each time, from the query set).
half = rows - base - 16_000  # the last 16,000 rows are for the eight clients
ins, qms, qi = [], [], 0
for i in range(base, base + half):
    s = time.perf_counter()
    cur.execute("INSERT INTO live VALUES (%s, %s)", (i, ds.base[i]), prepare=True)
    ins.append(time.perf_counter() - s)
    if (i - base + 1) % every == 0:
        s = time.perf_counter()
        query(ds.queries[qi % len(ds.queries)])
        qms.append(time.perf_counter() - s)
        qi += 1
    done = i - base + 1
    if done % (half // 5) == 0:
        log("pg_live", name, step="mixed", delta=done, insert_ms=f"{np.median(ins) * 1e3:.3f}", query_ms=f"{np.median(qms) * 1e3:.3f}", query_p99_ms=f"{np.percentile(qms, 99) * 1e3:.3f}")
        ins, qms = [], []

# Eight clients inserting 2,000 rows each, at once.
def client(lo):
    with psycopg.connect(dsn, autocommit=True) as c:
        register_vector(c)
        k = c.cursor(binary=True)
        for i in range(lo, lo + 2000):
            k.execute("INSERT INTO live VALUES (%s, %s)", (i, ds.base[i]), prepare=True)
t = time.perf_counter()
threads = [threading.Thread(target=client, args=(base + half + 2000 * c,)) for c in range(8)]
[th.start() for th in threads]
[th.join() for th in threads]
log("pg_live", name, step="8 clients insert", rows=16000, rows_per_s=f"{16000 / (time.perf_counter() - t):.0f}")

# Queries on the grown table: time, and recall against the exact search of the same rows.
def timed(setting):
    cur.execute(setting)
    for rep in range(2):
        found, ms = [], []
        for q in ds.queries[:300]:
            s = time.perf_counter()
            found.append([r[0] for r in query(q)])
            ms.append((time.perf_counter() - s) * 1e3)
    return found, float(np.median(ms))
# Against the same rows indexed afresh: the grown index keeps the lists (and basis) it was built
# with, each now holding more rows, which a REINDEX would split again.
for label in ("grown", "reindexed"):
    if label == "reindexed":
        t = time.perf_counter()
        cur.execute("REINDEX INDEX live_idx")
        log("pg_live", name, step="reindex", seconds=f"{time.perf_counter() - t:.1f}")
    truth, exact_ms = timed("SET calipers.probes = 0")
    for p in (probes // 2, probes, probes * 2):
        found, ms = timed(f"SET calipers.probes = {p}")
        log("pg_live", name, step=label, probes=p, recall=f"{recall(found, np.array(truth)):.4f}", ms_median=f"{ms:.3f}", exact_ms=f"{exact_ms:.3f}")
cur.execute("DROP TABLE live")
