"""When a filter has an index of its own: calipers's ordered scan against a GIN bitmap scan and a sort, on the
frameworks.py table (Cohere 1M as halfvec(768), JSONB metadata under a jsonb_path_ops GIN index).

For `meta @> '{...}'` filters that keep 10 rows, 0.1%, 1%, 4% and 25% of the rows, with LIMIT k, each plan is forced
in turn (calipers: enable_bitmapscan and enable_seqscan off; bitmap: enable_indexscan off) and then left to the
planner. Logged per filter, setting and random_page_cost: each plan's estimated cost (the Limit's total) and median
ms over the queries, and the plan the planner picked with its median ms.

  python -I lab/vec/gincost.py [--k 10] [--nq 8] [--rpc 4,1.1] [--set "SET calipers.probes = 128"]
"""
import argparse, re, statistics, sys, time

import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
import frameworks as fw

FILTERS = [("10 rows", '{"rare": 1}'), ("0.1%", '{"tenant": 123}'), ("1%", '{"cat": 3}'),
           ("4%", '{"year": 2010}'), ("25%", '{"lang": "en"}')]
FORCE = {"calipers": ["SET enable_bitmapscan = off", "SET enable_seqscan = off"], "bitmap": ["SET enable_indexscan = off"],
         "auto": []}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=fw.DSN)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--nq", type=int, default=8)
    ap.add_argument("--rpc", default="4,1.1")
    ap.add_argument("--set", action="append", default=[], help="a SET statement run before each plan")
    a = ap.parse_args()
    ds = Dataset("cohere-1m")
    qs = [fw.text(ds.queries[i]) for i in range(a.nq)]
    setting = "; ".join(a.set) or "exact"
    with psycopg.connect(a.dsn, autocommit=True) as c:
        for rpc in a.rpc.split(","):
            for label, f in FILTERS:
                row = dict(filter=label, k=a.k, setting=setting, random_page_cost=rpc)
                for how, sets in FORCE.items():
                    c.execute("RESET ALL")
                    for s in ["SET client_encoding = 'UTF8'", f"SET random_page_cost = {rpc}"] + sets + a.set:
                        c.execute(s)
                    sql = lambda q: (f"SELECT id, embedding <=> '{q}', meta FROM docs WHERE meta @> '{f}' "
                                     f"ORDER BY embedding <=> '{q}' LIMIT {a.k}")
                    plan = [r[0] for r in c.execute("EXPLAIN " + sql(qs[0])).fetchall()]
                    cost = float(re.search(r"cost=[\d.]+\.\.([\d.]+)", plan[0]).group(1))
                    node = ("calipers" if any("docs_calipers" in r for r in plan) else
                            "bitmap" if any("Bitmap" in r for r in plan) else "seq")
                    c.execute(sql(qs[0])).fetchall()  # (warm)
                    ms = []
                    for q in qs:
                        t = time.perf_counter()
                        c.execute(sql(q)).fetchall()
                        ms.append((time.perf_counter() - t) * 1000)
                    if how == "auto":
                        row.update(picked=node, picked_ms=f"{statistics.median(ms):.1f}")
                    else:
                        assert node == how, (how, plan)
                        row.update({f"{how}_cost": f"{cost:.0f}", f"{how}_ms": f"{statistics.median(ms):.1f}"})
                log("gincost", "cohere-1m/halfvec", **row)
                print(row, flush=True)


if __name__ == "__main__":
    main()
