"""One calipers index, swept over list counts: recall and single-client latency, logged as `pg_sweep`.

For variants of the index pgbench.py does not build (an index option, a build of another version):
build it under any name, then

    python -I lab/vec/sweep.py openai-500k INDEX LABEL [--nq 500] [--probes 8,16,32,...]

Each setting runs the query set once untimed, then three times and takes the median of the three passes' medians,
as pgbench.py does. Other indexes on the table are hidden in the transaction (DROP INDEX, rolled back).
"""
import argparse, statistics, sys, time

import numpy as np, psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log, recall

DSN = "host=localhost port=28900 user=bench dbname=postgres"

ap = argparse.ArgumentParser()
ap.add_argument("dataset"); ap.add_argument("index"); ap.add_argument("label")
ap.add_argument("--nq", type=int, default=500)
ap.add_argument("--probes", default="1,8,16,32,64,128,256,512,1024")
ap.add_argument("--set", action="append", default=[], help="a further SET, e.g. 'calipers.hedge = 0.25' (logged)")
a = ap.parse_args()
ds = Dataset(a.dataset)
table = ds.name.replace("-", "_")
Q = ds.queries[:a.nq]
with psycopg.connect(DSN) as c:
    register_vector(c)
    for (other,) in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass AND indexrelid <> %s::regclass", (table, a.index)).fetchall():
        c.execute(f"DROP INDEX {other.decode() if isinstance(other, bytes) else other}")  # in this transaction only: rolled back at the end
    cur = c.cursor(binary=True)
    sql = f"SELECT id FROM {table} ORDER BY embedding <=> %s LIMIT 10"
    text = lambda v: v.decode() if isinstance(v, bytes) else v  # the benchmark database is SQL_ASCII
    plan = "\n".join(text(r[0]) for r in c.execute(f"EXPLAIN {sql}", (Q[0],)).fetchall())
    assert a.index in plan, plan
    for p in [int(x) for x in a.probes.split(",")]:
        c.execute(f"SET LOCAL calipers.probes = {p}")
        for x in a.set:
            c.execute(f"SET LOCAL {x}")
        for q in Q:  # the whole set once, untimed, as pgbench.py does
            cur.execute(sql, (q,), prepare=True).fetchall()
        passes, found = [], []
        for _ in range(3):
            times, found = [], []
            for q in Q:
                t = time.perf_counter()
                found.append([r[0] for r in cur.execute(sql, (q,), prepare=True).fetchall()])
                times.append(time.perf_counter() - t)
            passes.append(times)
        meds = [statistics.median(t) * 1e3 for t in passes]
        allt = np.concatenate(passes) * 1e3
        log("pg_sweep", ds.name, index=a.label, **({"set": ";".join(x.replace(" ", "") for x in a.set)} if a.set else {}), probes=p, k=10, recall=f"{recall(found, ds.gt):.4f}",
            ms_median=f"{statistics.median(meds):.3f}", ms_p95=f"{np.percentile(allt, 95):.3f}",
            pass_medians="/".join(f"{m:.2f}" for m in meds), nq=len(Q))
    c.rollback()
