"""Several indexes timed in turn, round after round, so that a change in the host's speed during the
run falls on each of them alike (a cloud host here was 20% to 30% faster for some minutes).

    python -I lab/vec/turns.py openai3072-200k --nq 300 --rounds 5 \
        'calipers 32|openai3072_200k_calipers|SET calipers.probes = 32' \
        'prism 5|openai3072_200k_prism|SET prism.nprobe = 5'

Each spec is LABEL|INDEX|SETTINGS (settings separated by ';'). With --where (e.g. 'WHERE id % 1000 = 7')
every query carries the filter, and recall is against the exact top 10 of the rows it keeps, found
first by a sequential scan; the plan check then also accepts a bitmap scan of INDEX. In each round every spec runs once,
in a transaction that hides the table's other indexes (DROP INDEX, rolled back), with sequential
scans off and the plan checked; the order of the specs turns by one each round. A spec's pass is
its 300 queries (prepared) after 50 untimed ones. Logged as `pg_turns`: the median of its rounds'
medians, each round's median, and recall.
"""
import argparse, statistics, sys, time

import numpy as np, psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log, recall

DSN = "host=localhost port=28900 user=bench dbname=postgres"
text = lambda v: v.decode() if isinstance(v, bytes) else v  # the benchmark database is SQL_ASCII

ap = argparse.ArgumentParser()
ap.add_argument("dataset")
ap.add_argument("specs", nargs="+")
ap.add_argument("--nq", type=int, default=300)
ap.add_argument("--rounds", type=int, default=5)
ap.add_argument("--table", help="the table, if not the dataset's (e.g. its halfvec copy)")
ap.add_argument("--cast", default="", help="a cast for the query, e.g. '::halfvec'")
ap.add_argument("--where", default="", help="a filter for every query, e.g. 'WHERE id %% 1000 = 7'")
a = ap.parse_args()
ds = Dataset(a.dataset)
table = a.table or ds.name.replace("-", "_")
Q = ds.queries[:a.nq]
specs = [s.split("|") for s in a.specs]
sql = f"SELECT id FROM {table} {a.where.replace('%', '%%')} ORDER BY embedding <=> %s{a.cast} LIMIT 10"
rounds = {s[0]: [] for s in specs}
found = {}
with psycopg.connect(DSN, autocommit=True) as c:
    register_vector(c)
    others = [text(r[0]) for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (table,)).fetchall()]
    truth = ds.gt
    if a.where:
        # (the exact answer under the filter: a sequential scan, no index)
        with c.transaction(force_rollback=True):
            for s in ("enable_indexscan", "enable_bitmapscan", "enable_indexonlyscan"):
                c.execute(f"SET LOCAL {s} = off")
            c.execute("SET LOCAL max_parallel_workers_per_gather = 0")
            truth = [[x[0] for x in c.execute(sql, (q,), prepare=True).fetchall()] for q in Q]
    for r in range(a.rounds):
        for label, index, settings in specs[r % len(specs):] + specs[:r % len(specs)]:
            with c.transaction(force_rollback=True):
                for o in others:
                    if o != index:
                        c.execute(f"DROP INDEX {o}")
                c.execute("SET LOCAL enable_seqscan = off")
                for s in filter(None, (x.strip() for x in settings.split(";"))):
                    c.execute(s.replace("SET ", "SET LOCAL ", 1))
                plan = "\n".join(text(p[0]) for p in c.execute("EXPLAIN " + sql, (Q[0],)).fetchall())
                if index not in plan:
                    raise SystemExit(f"{label}: the plan does not read {index}:\n{plan}")
                cur = c.cursor(binary=True)
                for q in Q[:50]:
                    cur.execute(sql, (q,), prepare=True).fetchall()
                times, ids = [], []
                for q in Q:
                    t = time.perf_counter()
                    ids.append([x[0] for x in cur.execute(sql, (q,), prepare=True).fetchall()])
                    times.append(time.perf_counter() - t)
                rounds[label].append(statistics.median(times) * 1e3)
                found[label] = ids
            print(f"round {r + 1} {label}: {rounds[label][-1]:.3f} ms", flush=True)
for label, index, settings in specs:
    where = {"where": a.where.replace(" ", "")} if a.where else {}
    log("pg_turns", ds.name, index=label, set=settings.replace(" ", ""), **where, k=10, recall=f"{recall(found[label], truth):.4f}",
        ms_median=f"{statistics.median(rounds[label]):.3f}", rounds="/".join(f"{m:.2f}" for m in rounds[label]), nq=len(Q))
