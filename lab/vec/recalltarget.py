"""Does calipers.recall hold its target on real queries, from the table the build measured on the rows? (JOURNAL P154)

On the 10M table of pg10m.py (`items`, Cohere 10M as halfvec(768)), for each N given: a partial index on the first N
rows (scale10m.py's build), then the 1,000 queries of the set at each target. For each target: the lists the search
read (from the build's table), the mean share of the true 10 nearest over all 1,000 queries, over the first 200 (those
P104 and P112 timed, the hardest of the set), and the lowest mean over five blocks of 200. The truth is calipers's exact
search (scale10m.py checked it against a scan of every row for the first 200). Not timed.

    VECBENCH_PG=/root/vecbench/pg-sb python -I lab/vec/recalltarget.py 2000000 4000000        (KEEP=1: keep the index)"""
import os, sys, time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pg10m, scale10m as S
from common import log
from pg10m import connect, start, stop

TARGETS = [float(t) for t in os.environ.get("TARGETS", "0.8,0.85,0.9,0.95,0.97,0.98,0.99,0.995").split(",")]


def main():
    Q, _ = pg10m.queries()
    texts = [S.text(q) for q in Q[:1000]]
    start()
    try:
        with connect() as c:
            c.execute("SET max_parallel_workers_per_gather = 0")
            for n in map(int, sys.argv[1:]):
                name, _, seconds = S.build(c, "calipers", n)
                others = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'items'::regclass").fetchall() if r[0] != name]
                flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
                c.execute(flip, (False, others))
                try:
                    table = c.execute("SELECT lists, recall FROM calipers_recall(%s::regclass)", (name,)).fetchall()
                    print(f"{n} rows, build {seconds or 0:.0f} s, table:", " ".join(f"{l}:{r:.4f}" for l, r in table), flush=True)
                    sql = f"SELECT id FROM items WHERE id < {n} ORDER BY embedding <=> %s::halfvec LIMIT 10"
                    plan = " ".join(r[0] for r in c.execute("EXPLAIN " + sql, (texts[0],)).fetchall())
                    assert name in plan, plan
                    c.execute("SET calipers.recall = 1")
                    t0 = time.time()
                    truth = [{r[0] for r in c.execute(sql, (t,)).fetchall()} for t in texts]
                    print(f"  exact: {(time.time() - t0) / len(texts) * 1e3:.0f} ms a query", flush=True)
                    done = {}
                    for target in TARGETS:
                        lists = next((l for l, r in table if r >= target), 0)
                        if lists not in done:
                            c.execute(f"SET calipers.recall = {target}")
                            done[lists] = np.array([len({r[0] for r in c.execute(sql, (t,)).fetchall()} & g) / 10 for t, g in zip(texts, truth)])
                        x = done[lists]
                        blocks = [x[i:i + 200].mean() for i in range(0, 1000, 200)]
                        log("recalltarget", f"cohere-10m[:{n}]/halfvec", rows=n, target=target, lists=lists or "all", recall=f"{x.mean():.4f}",
                            first200=f"{blocks[0]:.4f}", lowest_block=f"{min(blocks):.4f}", held=int(x.mean() >= target), build=os.environ.get("RUN_LABEL", "?"))
                finally:
                    c.execute(flip, (True, others))
                    if not os.environ.get("KEEP"):
                        c.execute(f"DROP INDEX {name}")
            S.drop_tablespace(c)
    finally:
        stop()


main()
