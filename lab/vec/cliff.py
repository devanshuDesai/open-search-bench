"""The cost of pg_calipers's table pass against reading on through the index, by where the one row that passes lies.

A filter the index does not hold (`id + 0 = x`, which no index serves) keeps exactly one row; that row is the r-th
nearest to the query. An ordered scan with LIMIT 1 hands out rows in distance order until the row passes: r rows.
Once it has handed out max(1000, reltuples/32) rows and found none, it reads the table once instead (P94). For each
rank this prints the scan's time, whether the pass ran (from its DEBUG1 line), and the time of the same query
planned with no index scans. Runs against the frameworks.py cluster (table docs, index docs_calipers).

    python cliff.py [--nq 3] [--reps 3] [--ranks 5000,20000,...]
"""
import argparse, statistics, sys, time

import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
from frameworks import DSN, text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--nq", type=int, default=3)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--ranks", default="5000,15000,25000,30000,35000,50000,100000,190000,400000,990000")
    a = ap.parse_args()
    ranks = [int(r) for r in a.ranks.split(",")]
    ds = Dataset("cohere-1m")
    notes = []
    with psycopg.connect(a.dsn, autocommit=True) as c:
        c.execute("SET client_encoding = 'UTF8'")
        c.add_notice_handler(lambda d: notes.append(d.message_primary or ""))
        idx = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'docs'::regclass")]
        assert "docs_calipers" in idx, idx
        rows = {}
        for qi in range(a.nq):
            q = text(ds.queries[qi])
            # (the rank of each row in distance order, ties broken by id, as a sequential scan would give them)
            got = c.execute("SELECT rn, id FROM (SELECT id, row_number() OVER (ORDER BY embedding <=> %s::halfvec, id) rn "
                            "FROM docs WHERE embedding IS NOT NULL) s WHERE rn = ANY(%s)", (q, ranks)).fetchall()
            ids = dict(got)
            for r in ranks:
                sql = f"SELECT id FROM docs WHERE id + 0 = {ids[r]} ORDER BY embedding <=> '{q}'::halfvec LIMIT 1"
                plan = "\n".join(p[0] for p in c.execute("EXPLAIN (COSTS OFF) " + sql))
                assert "docs_calipers" in plan, plan
                ms, passes = [], 0
                for _ in range(a.reps):
                    c.execute("SET client_min_messages = debug1")
                    notes.clear()
                    t = time.perf_counter()
                    out = c.execute(sql).fetchall()
                    ms.append((time.perf_counter() - t) * 1000)
                    c.execute("RESET client_min_messages")
                    assert out == [(ids[r],)], (r, out)
                    passes += any("pass over the table" in n for n in notes)
                c.execute("SET enable_indexscan = off")
                t = time.perf_counter()
                ref = c.execute(sql).fetchall()
                ref_ms = (time.perf_counter() - t) * 1000
                c.execute("RESET enable_indexscan")
                assert ref == [(ids[r],)], (r, ref)
                rows.setdefault(r, []).append((statistics.median(ms), passes, a.reps, ref_ms))
    print(f"{'rank':>8} {'calipers ms':>10} {'pass ran':>9} {'ms/rank us':>11} {'seq scan ms':>12}")
    for r in ranks:
        cell = rows[r]
        med = statistics.median(x[0] for x in cell)
        ran = sum(x[1] for x in cell)
        reps = sum(x[2] for x in cell)
        ref = statistics.median(x[3] for x in cell)
        print(f"{r:>8} {med:>10.1f} {ran:>4}/{reps:<4} {med * 1000 / r:>11.2f} {ref:>12.1f}")
        log("cliff", "cohere-1m/halfvec", index="docs_calipers", rank=r, calipers_ms=round(med, 2), passes=f"{ran}/{reps}", seq_ms=round(ref, 2), nq=a.nq)


if __name__ == "__main__":
    main()
