"""What `calipers.recall` finds when it searches the first list count the build measured to reach
its target, against a count read between that one and the one before.

The build measures the share of the true 10 nearest found at 1, 2, 4, ... lists
(`calipers_recall`), with the index's own rows as queries. `calipers.recall = t` searches the first of
those counts that reached t: up to twice the lists the table says t needs. The other pick reads the
count off a straight line, in the logarithm of the count, between that one and the one before (it
reaches t in the table), and is run as `SET calipers.probes`: a scan whose lists `calipers.probes`
named runs at the same calipers.tail and calipers.hedge defaults (0.5 and 0.4) as one whose lists
`calipers.recall` chose, so it is the same search. (The rows of 2026-12-07 ran that pick on a build of
pg_calipers that made it itself, as `calipers.recall`; it was not kept.) Both run on one index, in turns.

Uses writes.py's cluster and table base (BULK_REUSE=1 keeps it), as grow.py does: table g holds
the first BASE rows, with a calipers index built after the load (FROM > 0: built on the first FROM
rows, then loaded to BASE, with calipers.reindex_growth 0). For each target: recall@10 on NQ queries
against the exact top 10, and the median time of NQ other queries, one client, ROUNDS times, the two
picks in turns. One row to results/log.tsv for each target, pick and round.

    BULK_REUSE=1 python lab/vec/recall_pick.py

PG10M=<index> runs the same on pg10m.py's cluster and an index it holds on Cohere 10M (its other
indexes marked invalid meanwhile, as pg10m.py does), with pg10m.py's queries and ground truth.
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grow as G
import writes as W
from common import log, recall
from pgvector import HalfVector

ROUNDS = int(os.environ.get("ROUNDS", "3"))
FROM = int(os.environ.get("FROM", "0"))
TARGETS = [float(t) for t in os.environ.get("TARGETS", "0.8 0.85 0.9 0.93 0.95 0.97 0.98 0.99").split()]


def new_pick(table, t):
    """pg_calipers's lists_for: the line in log2 between the first rung that reached t and the one before."""
    before = None
    for p, r in table:
        if r >= t:
            if before and before[1] >= 0.5 and r > before[1]:
                q, s = before
                return int(np.ceil(q * (p / q) ** ((t - s) / (r - s))))
            return p
        before = (p, r)
    return 0


def measure(c, cur, settings, gt, sql=G.SQL, Q=G.ds.queries, nq=G.NQ):
    """Recall@10 on the first nq queries, and the median time of the next nq."""
    c.execute("RESET ALL")
    for s in settings:
        c.execute(s)
    found = [[r[0] for r in cur.execute(sql, (HalfVector(v),), prepare=True).fetchall()] for v in Q[:nq]]
    ms = []
    for v in Q[nq:2 * nq]:
        t = time.perf_counter()
        cur.execute(sql, (HalfVector(v),), prepare=True).fetchall()
        ms.append((time.perf_counter() - t) * 1e3)
    return recall(found, gt[:nq]), float(np.median(ms))


def compare(c, table, gt, phase, ds, rows, label, **kw):
    """Old and new picks for each target, in turns, ROUNDS times."""
    print("table:", " ".join(f"{p}:{r:.4f}" for p, r in table), flush=True)
    cur = c.cursor(binary=True)
    measure(c, cur, ["SET calipers.recall = 0.95"], gt, **kw)  # (warm the cache)
    for rnd in range(ROUNDS):
        for t in TARGETS:
            old = next((p for p, r in table if r >= t), 0)
            new = new_pick(table, t)
            picks = [("first rung", [f"SET calipers.recall = {t}"], old),
                     ("between rungs", [f"SET calipers.probes = {new}"] if new else ["SET calipers.recall = 1"], new)]
            if rnd % 2:
                picks.reverse()
            for name, settings, p in picks:
                r, ms = measure(c, cur, settings, gt, **kw)
                print(f"round {rnd} target {t}: {name:13} lists {p:5}  recall {r:.4f}  {ms:.2f} ms", flush=True)
                log("recall_pick", ds, build=label, phase=phase, rows=rows, target=t, pick=name,
                    lists=p, setting=";".join(settings), round=rnd, recall=f"{r:.4f}", ms_p50=f"{ms:.2f}")


def pg10m(index):
    import pg10m as P
    P.start()
    try:
        Q, gt = P.queries()
        nq = min(G.NQ, len(Q) // 2)
        with P.connect() as c:
            others = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'items'::regclass").fetchall() if r[0] != index]
            flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
            c.execute(flip, (False, others))
            try:
                c.execute("SELECT calipers_prewarm(%s::regclass)", (index,))
                table = [(p, r) for p, r in c.execute("SELECT lists, recall FROM calipers_recall(%s::regclass) ORDER BY lists", (index,))]
                compare(c, table, gt, index, P.DS, P.N, P.BIN.parent.parent.name, sql=P.SQL, Q=Q, nq=nq)
            finally:
                c.execute(flip, (True, others))
    finally:
        P.stop()


def main():
    G.start()
    try:
        gt = G.truth()
        with W.connect() as c:
            c.execute("DROP TABLE IF EXISTS g")
            c.execute(f"CREATE TABLE g (id int, embedding halfvec({G.ds.d}))")
            c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
            c.execute("INSERT INTO g SELECT * FROM base WHERE id < %s", (FROM or W.BASE,))
            c.execute("VACUUM ANALYZE g")
            c.execute(f"CREATE INDEX g_ix ON g USING {W.ENGINES['calipers'][0]}")
            if FROM:
                c.execute("ALTER SYSTEM SET calipers.reindex_growth = 0")
                c.execute("SELECT pg_reload_conf()")
                for s in range(FROM, W.BASE, G.CHUNK):
                    c.execute("INSERT INTO g SELECT * FROM base WHERE id >= %s AND id < %s", (s, min(s + G.CHUNK, W.BASE)))
                G.wait_for_folds(c)
                c.execute("VACUUM ANALYZE g")
                G.wait_for_folds(c)
            table = [(p, r) for p, r in c.execute("SELECT lists, recall FROM calipers_recall('g_ix'::regclass) ORDER BY lists")]
            compare(c, table, gt, f"built on {FROM} rows, then loaded" if FROM else "built after the load", W.DS, W.BASE, W.LABEL)
            c.execute("DROP TABLE g")
            c.execute("ALTER SYSTEM RESET calipers.reindex_growth")
            c.execute("SELECT pg_reload_conf()")
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)


if __name__ == "__main__":
    pg10m(os.environ["PG10M"]) if os.environ.get("PG10M") else main()
