"""Read checks under filters: what checking the filter columns' values costs a filtered search.

The same two indexes as readcost.py (<table>_calipers_rc0 WITH (read_checks = false), and _rc1
with read checks; filter columns (id % 100) and (id % 10)), built by readcost.py's `build` if
they are missing. Each query keeps one row in 100 or one in 10, by a value drawn at random for
each query (seeded, the same for both indexes). A backend keeps the bits of its 8 latest sets of
quals, so with 100 values most queries read the column again (and, in rc1, check its sum), and
with 10 values most do not.

Runs alternate A B B A, 5 times, each in one connection with the other index dropped in a
transaction that is rolled back. Recall is against exact truth among the rows each query keeps.

  python -I lab/vec/readcost_filt.py cohere-1m [--blocks 5] [--nq 1000] [--pair rc0,rc1]

--pair names the two indexes as readcost.py's --pair does (its first runs first: A in A B B A);
every other index on the table that is not a b-tree is dropped while one runs.
"""
import argparse, sys, time

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
import readcost
from common import Dataset, log, recall

APPROX = ["SET LOCAL calipers.probes = 0", "SET LOCAL calipers.recall = 0.95"]
EXACT = ["SET LOCAL calipers.probes = 0", "SET LOCAL calipers.recall = 1"]


def truth(ds, Q, keep, values, k=10):
    """Exact top k of each query among the rows with id % keep == its value (unit vectors)."""
    out = np.empty((len(Q), k), dtype=np.int64)
    for v in np.unique(values):
        at = np.flatnonzero(values == v)
        ids = np.arange(v, ds.n, keep)
        sims = Q[at].astype(np.float64) @ np.asarray(ds.base[ids], dtype=np.float64).T
        out[at] = ids[np.argsort(-sims, axis=1, kind="stable")[:, :k]]
    return out


def run(c, ds, own, sql, settings, Q, values):
    with c.transaction(force_rollback=True):
        for other in readcost.others(c, ds, own):
            c.execute(f"DROP INDEX {other}")
        c.execute(f"SELECT calipers_prewarm('{own}'::regclass)")
        c.execute("SET LOCAL enable_seqscan = off")
        for s in settings:
            c.execute(s)
        pgbench.planned(c, sql.replace("%s", str(int(values[0])), 1), Q[0], own)
        cur = c.cursor(binary=True)
        for q, v in zip(Q[:100], values[:100]):
            cur.execute(sql, (int(v), q), prepare=True).fetchall()
        ids, ms = [], np.empty(len(Q))
        for i, (q, v) in enumerate(zip(Q, values)):
            t = time.perf_counter()
            rows = cur.execute(sql, (int(v), q), prepare=True).fetchall()
            ms[i] = (time.perf_counter() - t) * 1e3
            ids.append([r[0] for r in rows])
        return ids, ms


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--blocks", type=int, default=5)
    ap.add_argument("--nq", type=int, default=1000)
    ap.add_argument("--pair", default="rc0,rc1", help="the two indexes; the first runs first in each block (A in A B B A)")
    a = ap.parse_args()
    pair = a.pair.split(",")
    assert len(pair) == 2 and all(k in readcost.KINDS or k == "calipers" for k in pair), a.pair
    ds = Dataset(a.dataset)
    rng = np.random.default_rng(84)
    cases = []
    for keep, label, settings, nq in ((100, "1in100_recall0.95", APPROX, a.nq), (10, "1in10_recall0.95", APPROX, a.nq), (100, "1in100_exact", EXACT, a.nq // 5)):
        Q = ds.queries[:nq]
        values = rng.integers(0, keep, len(Q))
        cases.append((keep, label, settings, Q, values, truth(ds, Q, keep, values)))
    with psycopg.connect(pgbench.DSN, autocommit=True) as c:
        register_vector(c)
        names = {k: f"{pgbench.table(ds)}_calipers" if k == "calipers" else readcost.build(c, ds, k) for k in pair}
        for k, name in names.items():
            c.execute(f"SELECT calipers_prewarm('{name}'::regclass)")
            log("readcost_cache", ds.name, index=k, magic=readcost.magic(c, name))
        for keep, label, settings, Q, values, gt in cases:
            sql = f"SELECT id FROM {pgbench.table(ds)} WHERE {pgbench.col(keep).replace('%', '%%')} = %s ORDER BY embedding <=> %s LIMIT 10"
            a_, b_ = pair
            for n, k in enumerate([a_, b_, b_, a_] * a.blocks):
                ids, ms = run(c, ds, names[k], sql, settings, Q, values)
                log("readcost_filt", ds.name, index=k, run=n, setting=label, recall=f"{recall(ids, gt, 10):.4f}",
                    ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", nq=len(Q))


if __name__ == "__main__":
    main()
