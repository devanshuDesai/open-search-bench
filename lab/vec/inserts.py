"""What inserting does: time to add rows to an indexed table, and what queries cost afterwards.

A copy of the dataset's table less its last rows is indexed; the last rows are then inserted one
by one, and the same queries are timed before and after (recall against the full table's truth,
so it is low before the inserts by construction).

Usage: python -I lab/vec/inserts.py <calipers|hnsw> <rows to insert> [dataset]"""
import sys, time
import numpy as np, psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, "lab/vec")
from common import Dataset, log, recall
engine, extra = sys.argv[1], int(sys.argv[2])
ds = Dataset(sys.argv[3] if len(sys.argv) > 3 else "cohere-100k")
table = ds.name.replace("-", "_")
conn = psycopg.connect("host=localhost port=28900 user=bench dbname=postgres", autocommit=True)
register_vector(conn)
cur = conn.cursor(binary=True)
base = ds.n - extra
cur.execute("DROP TABLE IF EXISTS ins_test")
cur.execute(f"CREATE TABLE ins_test AS SELECT id, embedding FROM {table} WHERE id < {base}")
import os
if engine == "hnsw":
    # as pgbench.py builds it: in parallel (the vector column is TOASTed, so the heap looks tiny to
    # the planner), with INS_MWM of memory (a graph that outgrows it is finished on disk, slowly)
    cur.execute(f"SET maintenance_work_mem = '{os.environ.get('INS_MWM', '6GB')}'")
    cur.execute("SET max_parallel_maintenance_workers = 7")
    cur.execute("ALTER TABLE ins_test SET (parallel_workers = 7)")
t = time.perf_counter()
cur.execute({"calipers": "CREATE INDEX ON ins_test USING calipers (embedding vector_cosine_ops)", "hnsw": "CREATE INDEX ON ins_test USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 200)"}[engine])
build = time.perf_counter() - t
cur.execute("ANALYZE ins_test")
setting = {"calipers": "SET calipers.probes = 256", "hnsw": "SET hnsw.ef_search = 160"}[engine]
cur.execute(setting)
def queries(label):
    found, ms = [], []
    for rep in range(2):
        found, ms = [], []
        for q in ds.queries[:300]:
            s = time.perf_counter()
            found.append([r[0] for r in cur.execute("SELECT id FROM ins_test ORDER BY embedding <=> %s LIMIT 10", (q,), prepare=True).fetchall()])
            ms.append((time.perf_counter() - s) * 1e3)
    log("pg_inserts", ds.name, engine=engine, step=label, recall=f"{recall(found, ds.gt[:300]):.4f}", ms_median=f"{np.median(ms):.3f}")
log("pg_inserts", ds.name, engine=engine, step="build", rows=base, seconds=f"{build:.1f}")
queries("before inserts")
t = time.perf_counter()
for i in range(base, ds.n):
    cur.execute("INSERT INTO ins_test VALUES (%s, %s)", (i, ds.base[i]), prepare=True)
took = time.perf_counter() - t
log("pg_inserts", ds.name, engine=engine, step="insert", rows=extra, seconds=f"{took:.1f}", ms_a_row=f"{took / extra * 1e3:.3f}")
queries("after inserts")
cur.execute("DROP TABLE ins_test")
