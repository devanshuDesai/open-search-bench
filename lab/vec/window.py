"""A ranked list from a window over the index scan, as hybrid search (reciprocal rank fusion) writes it. Supabase's
`hybrid_search` takes its semantic list as

    SELECT id, row_number() OVER (ORDER BY embedding <#> q) AS rank_ix FROM documents ORDER BY rank_ix LIMIT n

Forms, each with LIMIT --limit (60: Supabase's `least(match_count, 30) * 2`):
  plain  `SELECT id FROM t ORDER BY embedding <=> q LIMIT n` (no window: the reference)
  dist   the window, ordered by the distance: `... row_number() OVER (ORDER BY embedding <=> q) ... ORDER BY embedding <=> q`
  rank   the window, ordered by its rank, as Supabase writes it: `... ORDER BY rank_ix`

  python -I lab/vec/window.py cohere-1m [--nq 50] [--engines calipers,hnsw,vchordrq] [--forms plain,dist,rank]
                                        [--limit 60] [--cap 60]

Uses the indexes pgbench.py built and builds none; each engine runs with the others' indexes dropped in a transaction
it rolls back. Prints each form's plan once per engine. Logged per cell: median and p99 ms (one client), rows returned
(mean), recall against the true top `limit` (gt.i32), timeouts (statement_timeout 60 s). A cell stops after --cap s.
"""
import argparse, sys, time

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
from pgbench import DSN, index_name, index_names, table

SETTINGS = {
    "calipers": [("exact", []), ("probes=1024", ["SET calipers.probes = 1024"]),
               ("exact,k=10", ["SET calipers.k = 10"])],  # (k = 10: a first search that does not know the LIMIT)
    "hnsw": [("ef_search=40", ["SET hnsw.ef_search = 40"]),
             ("ef_search=40,iterative", ["SET hnsw.ef_search = 40", "SET hnsw.iterative_scan = relaxed_order"])],
    "vchordrq": [("probes=40", ["SET vchordrq.probes = '40'", "SET vchordrq.epsilon = 1.9"])],
}


def text(x):
    return x if isinstance(x, str) else x.decode()  # (bytes from a SQL_ASCII database)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--nq", type=int, default=50)
    ap.add_argument("--engines", default="calipers,hnsw,vchordrq")
    ap.add_argument("--forms", default="plain,dist,rank")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--cap", type=float, default=60.0)
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    tab = table(ds)
    nq, n = min(a.nq, ds.nq), a.limit
    assert n <= ds.gt.shape[1], "gt has too few rows"
    sql = {
        "plain": f"SELECT id FROM {tab} ORDER BY embedding <=> %(q)s LIMIT {n}",
        "dist": f"SELECT id, row_number() OVER (ORDER BY embedding <=> %(q)s) AS rank_ix FROM {tab} ORDER BY embedding <=> %(q)s LIMIT {n}",
        "rank": f"SELECT id, row_number() OVER (ORDER BY embedding <=> %(q)s) AS rank_ix FROM {tab} ORDER BY rank_ix LIMIT {n}",
    }
    with psycopg.connect(DSN, autocommit=True) as c:
        register_vector(c)
        have = index_names(c, ds)
        for engine in a.engines.split(","):
            name = index_name(ds, engine)
            if name not in have:
                print(f"{engine}: no index {name}: skipped", flush=True)
                continue
            c.execute("BEGIN")
            for other in have:
                if other != name and not other.endswith("_pkey"):
                    c.execute(f"DROP INDEX {other}")
            c.execute("SET statement_timeout = '60s'")
            for label, sets in SETTINGS[engine]:
                for s in sets:
                    c.execute(s)
                for form in a.forms.split(","):
                    plan = "\n".join(text(r[0]) for r in c.execute("EXPLAIN (COSTS OFF) " + sql[form], {"q": ds.queries[0]}).fetchall())
                    if label == SETTINGS[engine][0][0]:
                        print(f"-- {engine} {form}:\n{plan}", flush=True)
                    if f"Index Scan using {name}" not in plan:
                        print(f"{engine} {label} {form}: plan does not use {name}: skipped", flush=True)
                        continue
                    times, rows, recalls, timeouts, spent = [], [], [], 0, 0.0
                    for i in range(nq):
                        true = set(int(x) for x in ds.gt[i][:n])
                        c.execute("SAVEPOINT q")  # (a timeout must not end the transaction that hides the other indexes)
                        start = time.perf_counter()
                        try:
                            got = [r[0] for r in c.execute(sql[form], {"q": ds.queries[i]}).fetchall()]
                        except psycopg.errors.QueryCanceled:
                            timeouts += 1
                            got = None
                        ms = (time.perf_counter() - start) * 1000
                        c.execute("ROLLBACK TO SAVEPOINT q" if got is None else "RELEASE SAVEPOINT q")
                        spent += ms / 1000
                        times.append(ms)
                        if got is not None:
                            rows.append(len(got))
                            recalls.append(len(true & set(got)) / n)
                        if spent > a.cap:
                            break
                    shape = "sort" if "Sort" in plan else "no sort"
                    log("window", ds.name, engine=engine, setting=label, form=form, limit=n, plan=shape, nq=len(times),
                        ms_median=f"{np.median(times):.2f}", ms_p99=f"{np.percentile(times, 99):.2f}",
                        rows_mean=f"{np.mean(rows):.2f}" if rows else "", recall=f"{np.mean(recalls):.4f}" if recalls else "",
                        timeouts=timeouts, capped=int(len(times) < nq))
                    print(f"{engine:9} {label:24} {form:5} ({shape:7}): {np.median(times):9.2f} ms median, p99 {np.percentile(times, 99):9.2f}, "
                          f"rows {np.mean(rows) if rows else float('nan'):6.2f}, recall {np.mean(recalls) if recalls else float('nan'):.4f}, "
                          f"timeouts {timeouts}, n {len(times)}", flush=True)
                c.execute("RESET ALL")
                c.execute("SET statement_timeout = '60s'")
            c.execute("ROLLBACK")


if __name__ == "__main__":
    main()
