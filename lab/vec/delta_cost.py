"""Query time against the unfolded rows: calipers at 800k built rows, folds off, the delta grown in
steps. At each step: 500 queries with no writes, then 500 with one row inserted before each query
(so each query lays out a new batch). Uses lab/vec/writes.py's cluster and table.

Found (P41): before pg_calipers 71c8064 a query after an insert copied the backend's whole delta,
18.9 ms in median at 48,000 unfolded rows against 1.0 ms with no insert; after it, 1.0 ms at
every size. Usage: VECBENCH_PG=... python -I lab/vec/delta_cost.py"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import numpy as np
import writes as W
from pgvector import HalfVector

ds = W.Dataset(W.DS)
W.setup(ds)
with W.connect() as c:
    c.execute("CREATE TABLE w (id int, embedding halfvec(768))")
    c.execute("INSERT INTO w SELECT * FROM base")
    c.execute("VACUUM ANALYZE w")
    c.execute("ALTER TABLE w SET (autovacuum_enabled = off)")
    c.execute("CREATE INDEX w_ix ON w USING calipers (embedding halfvec_cosine_ops)")
    c.execute("CHECKPOINT")
nxt = W.BASE
wr = W.connect()
wr.execute("SET calipers.background_fold = off")
wcur = wr.cursor(binary=True)


def insert(n):
    global nxt
    for i in range(nxt, nxt + n):
        wcur.execute("INSERT INTO w (id, embedding) VALUES (%s, %s)", (i, HalfVector(ds.base[i])))
    nxt += n


def queries(n, write_between):
    out = []
    with W.connect() as c:
        c.execute("SET calipers.probes = 256")
        cur = c.cursor(binary=True)
        cur.execute(W.SQL, (HalfVector(ds.queries[999]),)).fetchall()  # lay out the delta once
        for i in range(n):
            if write_between:
                insert(1)
            t = time.perf_counter()
            cur.execute(W.SQL, (HalfVector(ds.queries[i % 1000]),)).fetchall()
            out.append((time.perf_counter() - t) * 1e3)
    return np.array(out)


done = 0
for target in [0, 5_000, 10_000, 20_000, 30_000, 40_000, 48_000]:
    insert(target - done)
    done = target
    info = W.connect().execute("SELECT fold, delta_bytes, folded FROM calipers_index_info('w_ix'::regclass)").fetchone()
    a = queries(500, False)
    b = queries(500, True)
    done += 500
    print(f"unfolded~{target:6d} fold={info[0]} | still: p50 {np.percentile(a,50):.2f} p90 {np.percentile(a,90):.2f} p99 {np.percentile(a,99):.1f} max {a.max():.0f}"
          f" | one insert a query: p50 {np.percentile(b,50):.2f} p90 {np.percentile(b,90):.2f} p99 {np.percentile(b,99):.1f} max {b.max():.0f}", flush=True)
W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
