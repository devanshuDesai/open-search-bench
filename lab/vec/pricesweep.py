"""Plan choice under a filter the calipers index does not hold (red team round 25, A3). The executor checks such a
filter on each row the calipers scan hands out, and fetches each of those rows from the table, about a page each, so
where the filter keeps few rows the scan reads many pages before the LIMIT is met. Where another index serves the
filter, a bitmap scan of the rows that pass and a sort can be far faster. Does the planner pick the faster plan?

On pg-fold's `cohere_1m_s` (Cohere 1M as halfvec(768); the calipers index on (embedding, tenant, tags) is the only
vector index left valid, as in tenantmix.py), inside one transaction that is rolled back at the end:

  served    (id::int8 * 7919) % 1000003 < X, with a B-tree on that expression made in the transaction and the table
            analyzed, so the planner's row estimate comes from statistics. The rows that pass are spread over the
            table, as a tenant's or a category's are.
  stats     (id::int8 * 7901) % 1000003 < X, no index, but extended statistics on the expression (CREATE STATISTICS,
            made in the transaction): the planner knows the share, and the other plan is a sequential scan.
  unserved  (id::int8 * 7907) % 1000003 < X, no index: the planner guesses a third of the rows.

For X of 100 (0.01%) to 100,000 (10%), LIMIT 10 (or --limit), each plan is timed: the planner's own (auto), the calipers scan
(enable_bitmapscan, enable_seqscan and enable_sort off) and the rest (enable_indexscan off: a bitmap scan and a sort, or a
sequential scan). Each: one query to warm up, then the median of NQ queries' client time; the Limit's estimated
total cost from EXPLAIN. Run at random_page_cost 4 and 1.1. The auto plan's distances are checked against the
other plan's for each query (exact: the same).

    python -I lab/vec/pricesweep.py [--nq 8] [--limit 10] [--kinds served,stats,unserved] [--explain]
                                                         (PORT 28900; the pg-fold cluster, started here)

--explain records the plans and costs only (no timing): enough to compare two libraries' choices."""
import argparse, json, statistics, subprocess, sys, time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tenantmix as tm

LEVELS = [100, 1000, 3000, 10000, 30000, 100000]
# (the calipers scan forced: no bitmap, no sequential scan, and no sort, so not a B-tree scan and a sort either)
FORCE = {"auto": [], "calipers": ["enable_bitmapscan", "enable_seqscan", "enable_sort"], "other": ["enable_indexscan"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--nq", type=int, default=8)
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--kinds", default="served,unserved")
    a = ap.parse_args()
    tm.pg_ctl("-l", str(tm.DATA / "server.log"), "-w", "start")
    try:
        with psycopg.connect(tm.DSN, autocommit=True) as c:
            idx = [(tm.text(x), tm.text(y), tm.text(d)) for x, y, d in c.execute(
                "SELECT x.relname, a.amname, pg_get_indexdef(x.oid) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                "JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid = %s::regclass ORDER BY x.relname", (tm.T,)).fetchall()]
            own = [r[0] for r in idx if r[1] == "calipers" and "tenant" in r[2]][0]
            others = [r[0] for r in idx if r[0] != own and r[1] in ("calipers", "hnsw", "ivfflat", "vchordrq", "diskann")]
            c.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = ANY(%s::regclass[])", (others,))
        try:
            run(a, own)
        finally:
            with psycopg.connect(tm.DSN, autocommit=True) as c:
                c.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = ANY(%s::regclass[])", (others,))
    finally:
        tm.pg_ctl("-m", "fast", "-w", "stop")


def run(a, own):
    lib = subprocess.run(["md5sum", str(tm.PG / "18.7/lib/postgresql/pg_calipers.so")], capture_output=True, text=True).stdout[:8]
    with psycopg.connect(tm.DSN, autocommit=False) as c:
        qs = [tm.text(r[0]) for r in c.execute(f"SELECT embedding::text FROM {tm.T} WHERE id %% 400 = 9 LIMIT %s", (a.nq + 1,)).fetchall()]
        c.execute(f"CREATE INDEX sweep_h ON {tm.T} (((id::int8 * 7919) % 1000003))")
        c.execute(f"CREATE STATISTICS sweep_s ON ((id::int8 * 7901) % 1000003) FROM {tm.T}")
        c.execute(f"ANALYZE {tm.T}")
        print(f"table {tm.T}, index {own} (library {lib}); {a.nq} timed queries a plan; LIMIT {a.limit}; "
              f"{'plans only' if a.explain else 'timed'}", flush=True)
        for rpc in ("4", "1.1"):
            c.execute(f"SET random_page_cost = {rpc}")
            print(f"\nrandom_page_cost {rpc}")
            print(f"{'filter':9s} {'rows':>7s} {'est':>7s} | {'auto plan':9s} {'ms':>8s} | {'calipers cost':>11s} {'ms':>8s} | "
                  f"{'other':6s} {'cost':>9s} {'ms':>8s} | best  differ")
            kinds = {"served": 7919, "stats": 7901, "unserved": 7907}
            for kind_f, mult in ((k, kinds[k]) for k in a.kinds.split(",")):
                for x in LEVELS if kind_f != "unserved" else LEVELS[1::2]:
                    where = f"(id::int8 * {mult}) % 1000003 < {x}"
                    sql1 = (f"SELECT id, embedding <=> %(q)s::halfvec(768) AS d FROM {tm.T} WHERE {where.replace('%', '%%')} "
                            f"ORDER BY embedding <=> %(q)s::halfvec(768) LIMIT {a.limit}")
                    rows = c.execute(f"SELECT count(*) FROM {tm.T} WHERE {where}").fetchone()[0]
                    est = c.execute(f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {tm.T} WHERE {where}").fetchone()[0]
                    est = json.loads(tm.text(est)) if isinstance(est, (str, bytes)) else est
                    est = est[0]["Plan"]["Plan Rows"]
                    out, dists = {}, {}
                    for how, sets in FORCE.items():
                        for s in sets:
                            c.execute(f"SET {s} = off")
                        kind, cost = plan_kind(c, sql1, qs[0])
                        ms = None
                        if not a.explain:
                            c.execute(sql1, {"q": qs[0]}).fetchall()
                            ts, ds = [], []
                            for q in qs[1:]:
                                t0 = time.perf_counter()
                                r = c.execute(sql1, {"q": q}).fetchall()
                                ts.append((time.perf_counter() - t0) * 1e3)
                                ds.append([round(float(v[1]), 6) for v in r])
                            ms, dists[how] = statistics.median(ts), ds
                        out[how] = (kind, cost, ms)
                        for s in sets:
                            c.execute(f"RESET {s}")
                    differ = sum(x != y for x, y in zip(dists.get("auto", []), dists.get("other", []))) if not a.explain else "-"
                    best = "-" if a.explain else min(("calipers", "other"), key=lambda h: out[h][2])
                    f = lambda v: "-" if v is None else f"{v:.1f}"
                    print(f"{kind_f[:3]} {x/1e4:5.2f}% {rows:7d} {est:7.0f} | {out['auto'][0]:9s} {f(out['auto'][2]):>8s} | "
                          f"{out['calipers'][1]:11.0f} {f(out['calipers'][2]):>8s} | {out['other'][0]:6s} {out['other'][1]:9.0f} "
                          f"{f(out['other'][2]):>8s} | {best:6s} {differ}", flush=True)
        c.rollback()


def plan_kind(c, sql1, q):
    """(kind, Limit total cost) of the plan for one query vector."""
    j = c.execute("EXPLAIN (FORMAT JSON) " + sql1, {"q": q}).fetchone()[0]
    j = json.loads(tm.text(j)) if isinstance(j, (str, bytes)) else j
    top = j[0]["Plan"]
    names = []

    def walk(n):
        names.append(str(n.get("Index Name", "")))
        names.append(n["Node Type"])
        for s in n.get("Plans", []):
            walk(s)
    walk(top)
    kind = "calipers" if any("calipers" in x for x in names) else "bitmap" if "Bitmap Heap Scan" in names else \
        "btree" if "Index Scan" in names else "seq"
    return kind, top["Total Cost"]


if __name__ == "__main__":
    main()
