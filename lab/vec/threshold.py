"""Distance thresholds: `WHERE embedding <=> q < t ORDER BY embedding <=> q LIMIT 10`, the form of Supabase's
`match_documents`, when fewer rows than the LIMIT pass. Each threshold lies between two exact distances of the query
(gt.f64), so that 0, 3, 10 or 50 rows pass. A scan that does not know the bound keeps searching for the rows the LIMIT
wants and that no row past the bound gives.

  python -I lab/vec/threshold.py cohere-1m [--nq 50] [--engines calipers,hnsw,vchordrq] [--forms lt,sim,fn]
                                           [--passing 0,3,10,50] [--cap 120]

Forms: lt, `embedding <=> q < t`; sim, `1 - (embedding <=> q) > s` (a similarity); fn, a SQL function as Supabase's
(`WHERE embedding <=> q < 1 - s ... LIMIT least(n, 200)`), called with a similarity. Uses the indexes pgbench.py built
on `<dataset>` and builds none: an engine without one is skipped. Each engine runs with the others' indexes dropped in a
transaction it rolls back. A cell stops after --cap seconds of queries; statement_timeout is 60 s. Logged per cell:
median and p99 ms (one client), rows returned (mean), recall of the rows that pass (top 10 of them), timeouts.
"""
import argparse, sys, time

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
from pgbench import DSN, index_name, index_names, table

SETTINGS = {
    "calipers": [("exact", []), ("probes=1024", ["SET calipers.probes = 1024"])],
    "hnsw": [("ef_search=40", ["SET hnsw.ef_search = 40"]),
             ("ef_search=40,iterative", ["SET hnsw.ef_search = 40", "SET hnsw.iterative_scan = relaxed_order"])],
    "vchordrq": [("probes=40", ["SET vchordrq.probes = '40'", "SET vchordrq.epsilon = 1.9"])],
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--nq", type=int, default=50)
    ap.add_argument("--engines", default="calipers,hnsw,vchordrq")
    ap.add_argument("--forms", default="lt,sim,fn")
    ap.add_argument("--passing", default="0,3,10,50")
    ap.add_argument("--cap", type=float, default=120.0)
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    tab = table(ds)
    nq = min(a.nq, ds.nq)
    passing = [int(x) for x in a.passing.split(",")]
    assert max(passing) < ds.gt_d.shape[1], "gt has too few distances"
    # gt.f64 holds squared L2 distances. On unit vectors (as these are) the cosine distance `<=>` is half of that.
    assert np.allclose(np.linalg.norm(ds.queries[:100], axis=1), 1, atol=1e-3), "the thresholds assume unit vectors"
    gt_cos = ds.gt_d / 2
    sql = {
        "lt": (f"SELECT id FROM {tab} WHERE embedding <=> %s < %s ORDER BY embedding <=> %s LIMIT 10", lambda q, t: (q, t, q)),
        "sim": (f"SELECT id FROM {tab} WHERE 1 - (embedding <=> %s) > %s ORDER BY embedding <=> %s LIMIT 10", lambda q, t: (q, 1 - t, q)),
        "fn": ("SELECT id FROM pg_temp.match_documents(%s, %s, 10)", lambda q, t: (q, 1 - t)),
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
            c.execute(f"""CREATE FUNCTION pg_temp.match_documents(query_embedding vector, match_threshold float, match_count int)
                          RETURNS TABLE (id int, similarity float) LANGUAGE sql STABLE AS $$
                            SELECT id, 1 - (embedding <=> query_embedding) FROM {tab}
                            WHERE embedding <=> query_embedding < 1 - match_threshold
                            ORDER BY embedding <=> query_embedding LIMIT least(match_count, 200) $$""")
            c.execute("SET statement_timeout = '60s'")
            for label, sets in SETTINGS[engine]:
                for s in sets:
                    c.execute(s)
                for form in a.forms.split(","):
                    text, args = sql[form]
                    q0 = ds.queries[0]
                    plan = "\n".join(r[0] if isinstance(r[0], str) else r[0].decode() for r in c.execute("EXPLAIN " + text, args(q0, float(gt_cos[0, 3]))).fetchall())  # (bytes from a SQL_ASCII database)
                    if form != "fn" and f"Index Scan using {name}" not in plan:
                        print(f"{engine} {label} {form}: plan does not use {name}:\n{plan}", flush=True)
                        continue
                    for m in passing:
                        times, rows, recalls, timeouts, spent = [], [], [], 0, 0.0
                        for i in range(nq):
                            d = gt_cos[i]
                            t = float(d[0] / 2) if m == 0 else float((d[m - 1] + d[m]) / 2)
                            true = set(int(x) for x in ds.gt[i][:min(m, 10)])
                            c.execute("SAVEPOINT q")  # (a timeout must not end the transaction that hides the other indexes)
                            start = time.perf_counter()
                            try:
                                got = [r[0] for r in c.execute(text, args(ds.queries[i], t)).fetchall()]
                            except psycopg.errors.QueryCanceled:
                                timeouts += 1
                                got = None
                            ms = (time.perf_counter() - start) * 1000
                            c.execute("ROLLBACK TO SAVEPOINT q" if got is None else "RELEASE SAVEPOINT q")
                            spent += ms / 1000
                            times.append(ms)
                            if got is not None:
                                rows.append(len(got))
                                recalls.append(len(true & set(got)) / len(true) if true else float(not got))
                            if spent > a.cap:
                                break
                        log("threshold", ds.name, engine=engine, setting=label, form=form, passing=m, nq=len(times),
                            ms_median=f"{np.median(times):.2f}", ms_p99=f"{np.percentile(times, 99):.2f}",
                            rows_mean=f"{np.mean(rows):.2f}" if rows else "", recall=f"{np.mean(recalls):.4f}" if recalls else "",
                            timeouts=timeouts, capped=int(len(times) < nq))
                        print(f"{engine:9} {label:24} {form:4} pass {m:3}: {np.median(times):9.2f} ms median, p99 {np.percentile(times, 99):9.2f}, "
                              f"rows {np.mean(rows) if rows else float('nan'):5.2f}, recall {np.mean(recalls) if recalls else float('nan'):.4f}, "
                              f"timeouts {timeouts}, n {len(times)}", flush=True)
                c.execute("RESET ALL")
                c.execute("SET statement_timeout = '60s'")
            c.execute("ROLLBACK")


if __name__ == "__main__":
    main()
