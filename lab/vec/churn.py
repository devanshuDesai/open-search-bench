"""Churn: rows replaced over many rounds; recall and speed after each, and the bytes written to disk.

writes.py's table base holds the first WRITES_BASE rows of Cohere 1M (set WRITES_BASE=1000000). A
table g holds LIVE of them, with a b-tree on id and the engine's index, built after the load. Each
round deletes ROUND rows of g at random and inserts as many rows of base that g does not hold (rows
deleted in an earlier round can come back), BATCH deletes and BATCH inserts a transaction, then runs
VACUUM on g, as autovacuum would (it is off for g, so that each round's vacuum comes at the same
point). After the build and after each round: recall@10 of NQ queries against the exact top 10 of
the rows g holds then, the median and p95 time of NQ other queries (one client), the index's size,
and the bytes written for the round: the block device's counter (after a CHECKPOINT and a sync) and
the WAL, for the round's writes and its vacuum apart. After the last round the index is dropped and
made again, and measured the same way. The engine "none" has the b-tree only: the table's own cost,
which every engine also pays. One row to results/log.tsv for each engine, round and setting.

    VECBENCH_PG=~/vecbench/pg-fold WRITES_BASE=1000000 python -I lab/vec/churn.py [engine ...]
        (default: none proven hnsw vchordrq; BULK_REUSE=1 starts writes.py's cluster as it is)
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grow as G
import writes as W
from common import log
from pgvector import HalfVector

LIVE = int(os.environ.get("LIVE", "800000"))
ROUNDS = int(os.environ.get("ROUNDS", "4"))
ROUND = int(os.environ.get("ROUND", "80000"))
BATCH = int(os.environ.get("BATCH", "1000"))
NQ = int(os.environ.get("NQ", "300"))
SWEEP = {
    "proven": [["SET proven.probes = 64"]] + [["SET proven.recall = %s" % r] for r in ("0.9", "0.95", "0.99")],
    "hnsw": [["SET hnsw.ef_search = %d" % e] for e in (40, 80, 160)],
    "vchordrq": [["SET vchordrq.probes = '%d'" % p, "SET vchordrq.epsilon = 1.9"] for p in (20, 40, 80)],
    "none": [],
}
ds = G.ds


def unit(x):
    x = np.asarray(x).astype(np.float16).astype(np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def truth(live):
    """The exact top 10 by cosine distance among the rows live marks, for the first NQ queries."""
    q = unit(ds.queries[:NQ])
    best_s = np.full((NQ, 10), -np.inf, dtype=np.float32)
    best_i = np.zeros((NQ, 10), dtype=np.int64)
    for a in range(0, W.BASE, 100_000):
        e = min(a + 100_000, W.BASE)
        sc = q @ unit(ds.base[a:e]).T
        sc[:, ~live[a:e]] = -np.inf
        top = np.argpartition(-sc, 10, axis=1)[:, :10]
        cand_s = np.concatenate([best_s, np.take_along_axis(sc, top, 1)], 1)
        cand_i = np.concatenate([best_i, top + a], 1)
        o = np.argsort(-cand_s, axis=1)[:, :10]
        best_s, best_i = np.take_along_axis(cand_s, o, 1), np.take_along_axis(cand_i, o, 1)
    return best_i


def written(c):
    """(bytes the data directory's block device has written, WAL position), after a checkpoint and a sync."""
    c.execute("CHECKPOINT")
    lsn = int(c.execute("SELECT pg_current_wal_lsn() - '0/0'::pg_lsn").fetchone()[0])
    os.sync()
    st = os.stat(W.DIR)
    sectors = int(Path(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}/stat").read_text().split()[6])
    return sectors * 512, lsn


def state(c, engine):
    if engine == "none":
        return dict(table_mb=c.execute("SELECT pg_table_size('g')").fetchone()[0] >> 20)
    out = dict(index_mb=c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0] >> 20,
               table_mb=c.execute("SELECT pg_table_size('g')").fetchone()[0] >> 20)
    if engine == "proven":
        fold, built, cache = c.execute("SELECT fold, built_rows, built_bytes FROM proven_index_info('g_ix'::regclass)").fetchone()
        out.update(folds=fold, built_rows=built, cache_mb=cache >> 20)
    return out


def sweep(c, engine, phase, rnd, live, extra):
    if not SWEEP[engine]:
        log("churn", W.DS, engine=engine, build=W.LABEL, phase=phase, round=rnd, rows=int(live.sum()), **extra)
        return
    gt = truth(live)
    cur = c.cursor(binary=True)
    for settings in SWEEP[engine]:
        c.execute("RESET ALL")
        for s in settings:
            c.execute(s)
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + G.SQL.replace("%s", "'[%s]'::halfvec" % ",".join(["0.1"] * ds.d))))
        assert "g_ix" in plan, plan
        found = [[r[0] for r in cur.execute(G.SQL, (HalfVector(v),)).fetchall()] for v in ds.queries[:NQ]]
        rec = np.mean([len(set(f[:10]) & set(g[:10])) / 10 for f, g in zip(found, gt)])
        ms = []
        for v in ds.queries[NQ:2 * NQ]:
            t = time.perf_counter()
            cur.execute(G.SQL, (HalfVector(v),)).fetchall()
            ms.append((time.perf_counter() - t) * 1e3)
        log("churn", W.DS, engine=engine, build=W.LABEL, phase=phase, round=rnd, rows=int(live.sum()), setting=";".join(settings),
            recall=f"{rec:.4f}", ms_p50=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}", **extra)


def build(c, engine):
    if engine == "none":
        return 0.0
    t = time.perf_counter()
    c.execute(f"CREATE INDEX g_ix ON g USING {W.ENGINES[engine][0]}")
    return time.perf_counter() - t


def run(engine):
    rng = np.random.default_rng(7)
    live = np.zeros(W.BASE, dtype=bool)
    live[:LIVE] = True
    with W.connect() as c:
        c.execute("DROP TABLE IF EXISTS g")
        c.execute(f"CREATE TABLE g (id int, embedding halfvec({ds.d}))")
        c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
        c.execute("INSERT INTO g SELECT * FROM base WHERE id < %s", (LIVE,))
        c.execute("CREATE UNIQUE INDEX g_id ON g (id)")
        c.execute("VACUUM ANALYZE g")
        build_s = build(c, engine)
        sweep(c, engine, "built", 0, live, dict(build_s=f"{build_s:.1f}", **state(c, engine)))
        w0, l0 = written(c)
        for rnd in range(1, ROUNDS + 1):
            gone = rng.choice(np.flatnonzero(live), ROUND, replace=False)
            back = rng.choice(np.flatnonzero(~live), ROUND, replace=False)
            t = time.perf_counter()
            for i in range(0, ROUND, BATCH):
                with c.transaction():
                    c.execute("DELETE FROM g WHERE id = ANY(%s)", (gone[i:i + BATCH].tolist(),))
                    c.execute("INSERT INTO g SELECT * FROM base WHERE id = ANY(%s)", (back[i:i + BATCH].tolist(),))
            dml_s = time.perf_counter() - t
            live[gone], live[back] = False, True
            fold_wait_s = G.wait_for_folds(c) if engine == "proven" else 0.0
            w1, l1 = written(c)
            t = time.perf_counter()
            c.execute("VACUUM g")
            vacuum_s = time.perf_counter() - t
            if engine == "proven":
                fold_wait_s += G.wait_for_folds(c)
            w2, l2 = written(c)
            sweep(c, engine, "after churn", rnd, live,
                  dict(replaced=ROUND, batch=BATCH, dml_s=f"{dml_s:.1f}", vacuum_s=f"{vacuum_s:.1f}", fold_wait_s=f"{fold_wait_s:.1f}",
                       dml_disk_mb=(w1 - w0) >> 20, dml_wal_mb=(l1 - l0) >> 20, vacuum_disk_mb=(w2 - w1) >> 20, vacuum_wal_mb=(l2 - l1) >> 20,
                       **state(c, engine)))
            w0, l0 = written(c)
        if engine != "none":
            c.execute("DROP INDEX g_ix")
            build_s = build(c, engine)
            sweep(c, engine, "rebuilt after churn", ROUNDS, live, dict(build_s=f"{build_s:.1f}", **state(c, engine)))
        c.execute("DROP TABLE g")
        c.execute("CHECKPOINT")


if __name__ == "__main__":
    assert W.BASE >= LIVE + ROUND, "set WRITES_BASE=1000000: base must hold rows to bring in"
    G.start()
    try:
        with W.connect() as c:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS base_id ON base (id)")
            c.execute("VACUUM ANALYZE base")
        for engine in sys.argv[1:] or ["none", "proven", "hnsw", "vchordrq"]:
            run(engine)
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
