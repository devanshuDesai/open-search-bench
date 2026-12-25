"""What TOAST costs an index that has the executor check its candidates: the same rows in a table
whose vector column is stored inline (STORAGE PLAIN) and in one where it is TOASTed (the default
for 768 floats), each with only a calipers index.

Usage: python -I lab/vec/storage.py [dataset] [rows] [engine ...]   (the benchmark Postgres must be up)
Engines: calipers (default) and prism (pg_vectorsearch), each with its own settings below.
With `rows`, only the dataset's first rows are copied (a large table would not fit the machine
this ran on) and recall is against the index's own exact search of that subset."""
import shutil, sys, time
import numpy as np, psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, "lab/vec")
from common import Dataset, log, recall
ds = Dataset(sys.argv[1] if len(sys.argv) > 1 else "cohere-100k")
src = ds.name.replace("-", "_")
rows = int(sys.argv[2]) if len(sys.argv) > 2 else 0
INDEXES = {"calipers": ("calipers (embedding vector_cosine_ops)", [f"SET calipers.probes = {p}" for p in (0, 32, 256)]),
           "prism": ("prism (embedding vec32_cosine_ops)", [f"SET prism.nprobe = {p}" for p in (10, 20, 40, 80)]),
           "diskann": ("diskann (embedding vector_cosine_ops)", [f"SET diskann.query_rescore = {r}" for r in (50, 100, 200, 400)])}
engines = sys.argv[3:] or ["calipers"]
truth = ds.gt[:500]
conn = psycopg.connect("host=localhost port=28900 user=bench dbname=postgres", autocommit=True)
register_vector(conn)
cur = conn.cursor(binary=True)
for storage in ("external", "plain"):
    if shutil.disk_usage("/System/Volumes/Data").free < 5e9:
        sys.exit("the system disk is short: not run")
    t = f"storage_{storage}"
    cur.execute(f"DROP TABLE IF EXISTS {t}")
    cur.execute(f"CREATE TABLE {t} (id int, embedding vector({ds.d}))")
    cur.execute(f"ALTER TABLE {t} ALTER COLUMN embedding SET STORAGE {storage.upper()}")
    cur.execute(f"INSERT INTO {t} SELECT id, embedding FROM {src}" + (f" WHERE id < {rows}" if rows else ""))
    for e in engines:
        cur.execute(f"CREATE INDEX {t}_{e} ON {t} USING {INDEXES[e][0]}")
    # (VACUUM, not just ANALYZE: a freshly loaded table is otherwise vacuumed by autovacuum while
    # the queries are being timed. On 500k rows that made the TOASTed copy read three times slower.)
    cur.execute(f"VACUUM (ANALYZE) {t}")
    mb = cur.execute(f"SELECT pg_table_size('{t}') >> 20").fetchone()[0]
    for e in engines:
      with conn.transaction(force_rollback=True):  # only this engine's index exists while it is timed
        for other in engines:
            if other != e:
                cur.execute(f"DROP INDEX {t}_{other}")
        plan = cur.execute(f"EXPLAIN SELECT id FROM {t} ORDER BY embedding <=> %s LIMIT 10", (ds.queries[0],)).fetchall()
        assert f"{t}_{e}" in str(plan), plan
        for setting in INDEXES[e][1]:
            cur.execute(setting.replace("SET ", "SET LOCAL ", 1))
            medians = []
            for rep in range(4):  # the first pass warms; the median of the other three is reported
                found, ms = [], []
                for q in ds.queries[:500]:
                    s = time.perf_counter()
                    found.append([r[0] for r in cur.execute(f"SELECT /* {e} */ id FROM {t} ORDER BY embedding <=> %s LIMIT 10", (q,), prepare=True).fetchall()])
                    ms.append((time.perf_counter() - s) * 1e3)
                if rep:
                    medians.append(float(np.median(ms)))
            if rows and setting == "SET calipers.probes = 0":
                truth = np.array(found)  # the exact search's answer on the subset
            log("pg_storage", ds.name + (f"/{rows}" if rows else ""), storage=storage, table_mb=mb, engine=e, setting=setting[4:], recall=f"{recall(found, truth):.4f}", ms_median=f"{sorted(medians)[1]:.3f}")
    cur.execute(f"DROP TABLE {t}")
