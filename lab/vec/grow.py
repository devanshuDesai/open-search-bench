"""An index created on an empty table, then loaded, as a schema migration or an ORM does it.

For each engine: CREATE TABLE g and its index while g is empty, then load the first BASE rows of
Cohere 1M (writes.py's table base) by INSERT ... SELECT, CHUNK rows a transaction, and time it.
Then a sweep of each engine's search setting: recall@10 on NQ queries against the exact top 10 of
those BASE rows (computed here from the stored halfvec values), and the median time of NQ other
queries, one client. Then the index dropped and created again, timed, and the same sweep: the same
rows indexed after the load (a REINDEX, without two copies on the disk at once). One row to
results/log.tsv for each engine, phase and setting.

    python lab/vec/grow.py [engine ...]          (default: proven hnsw vchordrq)

FROM (0) rows are in g when the index is created, so that the index grows from FROM to BASE: 0 is a
table created empty. GROWTH, if set, is put in proven.reindex_growth (ALTER SYSTEM). BULK_REUSE=1 starts writes.py's cluster as it is (table base kept) instead of
making it again.
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
from common import log, recall
from pgvector import HalfVector

CHUNK = int(os.environ.get("CHUNK", "50000"))
FROM = int(os.environ.get("FROM", "0"))
GROWTH = os.environ.get("GROWTH")
NQ = int(os.environ.get("NQ", "300"))
SQL = "SELECT id FROM g ORDER BY embedding <=> %s LIMIT 10"
SWEEP = {
    "proven": [["SET proven.probes = %d" % p] for p in (8, 16, 32, 64, 128, 256)]
    + [["SET proven.recall = %s" % r] for r in ("0.95", "0.99")],
    "hnsw": [["SET hnsw.ef_search = %d" % e] for e in (40, 80, 160, 320)],
    "vchordrq": [["SET vchordrq.probes = '%d'" % p, "SET vchordrq.epsilon = 1.9"] for p in (20, 40, 80, 160)],
}
ds = W.Dataset(W.DS)


def truth():
    """The exact top 10 by cosine distance among the first BASE rows, as halfvec holds them."""
    q = ds.queries[:NQ].astype(np.float16).astype(np.float32)
    q /= np.linalg.norm(q, axis=1, keepdims=True)
    best_s = np.full((NQ, 10), -np.inf, dtype=np.float32)
    best_i = np.zeros((NQ, 10), dtype=np.int64)
    for s in range(0, W.BASE, 100_000):
        x = ds.base[s:min(s + 100_000, W.BASE)].astype(np.float16).astype(np.float32)
        x /= np.linalg.norm(x, axis=1, keepdims=True)
        sc = q @ x.T
        top = np.argpartition(-sc, 10, axis=1)[:, :10]
        cand_s = np.concatenate([best_s, np.take_along_axis(sc, top, 1)], 1)
        cand_i = np.concatenate([best_i, top + s], 1)
        o = np.argsort(-cand_s, axis=1)[:, :10]
        best_s, best_i = np.take_along_axis(cand_s, o, 1), np.take_along_axis(cand_i, o, 1)
    return best_i


def wait_for_folds(c):
    """Waits for proven's background folds, and a rebuild (proven.reindex_growth) if one runs."""
    t = time.perf_counter()
    quiet = 0  # (a rebuild's worker starts a moment after the fold that asks for it: 2 s with none running)
    while quiet < 4:
        busy = c.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type IN ('proven fold', 'proven reindex')").fetchone()[0]
        quiet = 0 if busy else quiet + 1
        time.sleep(0.5)
    return time.perf_counter() - t


def sweep(c, engine, phase, gt, extra):
    cur = c.cursor(binary=True)
    for settings in SWEEP[engine]:
        c.execute("RESET ALL")
        for s in settings:
            c.execute(s)
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + SQL.replace("%s", "'[%s]'::halfvec" % ",".join(["0.1"] * ds.d))))
        assert "g_ix" in plan, plan
        found = [[r[0] for r in cur.execute(SQL, (HalfVector(v),)).fetchall()] for v in ds.queries[:NQ]]
        ms = []
        for v in ds.queries[NQ:2 * NQ]:
            t = time.perf_counter()
            cur.execute(SQL, (HalfVector(v),)).fetchall()
            ms.append((time.perf_counter() - t) * 1e3)
        log("grow", W.DS, engine=engine, build=W.LABEL, phase=phase, rows=W.BASE, setting=";".join(settings),
            recall=f"{recall(found, gt):.4f}", ms_p50=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}", **extra)


def run(engine, gt):
    using = W.ENGINES[engine][0]
    with W.connect() as c:
        c.execute("DROP TABLE IF EXISTS g")
        c.execute(f"CREATE TABLE g (id int, embedding halfvec({ds.d}))")
        c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
        if FROM:
            c.execute("INSERT INTO g SELECT * FROM base WHERE id < %s", (FROM,))
            c.execute("VACUUM ANALYZE g")
        t = time.perf_counter()
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        empty_s = time.perf_counter() - t
        t = time.perf_counter()
        for s in range(FROM, W.BASE, CHUNK):
            c.execute("INSERT INTO g SELECT * FROM base WHERE id >= %s AND id < %s", (s, min(s + CHUNK, W.BASE)))
        load_s = time.perf_counter() - t
        fold_wait_s = wait_for_folds(c) if engine == "proven" else 0.0
        c.execute("VACUUM ANALYZE g")  # proven folds what is left; every engine gets the same statistics
        vacuum_s = time.perf_counter() - t - load_s - fold_wait_s
        if engine == "proven":
            fold_wait_s += wait_for_folds(c)  # (a rebuild the vacuum's fold may have started)
        built = c.execute("SELECT built_rows FROM proven_index_info('g_ix'::regclass)").fetchone()[0] if engine == "proven" else ""
        growth = (c.execute("SELECT current_setting('proven.reindex_growth', true)").fetchone()[0] or "none") if engine == "proven" else ""
        size = c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0]
        lists = c.execute("SELECT max(lists) FROM proven_recall('g_ix'::regclass)").fetchone()[0] if engine == "proven" else ""
        sweep(c, engine, f"created on {FROM} rows, then loaded" if FROM else "created empty, then loaded", gt,
              dict(create_s=f"{empty_s:.1f}", load_s=f"{load_s:.1f}", fold_wait_s=f"{fold_wait_s:.1f}", vacuum_s=f"{vacuum_s:.1f}",
                   index_mb=size >> 20, recall_table_lists_max=lists, built_rows=built, reindex_growth=growth))
        t = time.perf_counter()
        c.execute("DROP INDEX g_ix")  # not REINDEX: the disk here cannot hold two HNSW indexes at once
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        reindex_s = time.perf_counter() - t
        size = c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0]
        lists = c.execute("SELECT max(lists) FROM proven_recall('g_ix'::regclass)").fetchone()[0] if engine == "proven" else ""
        sweep(c, engine, "built after the load", gt, dict(build_s=f"{reindex_s:.1f}", index_mb=size >> 20, recall_table_lists_max=lists))
        c.execute("DROP TABLE g")
        c.execute("CHECKPOINT")


def start():
    """Starts writes.py's cluster as it is (BULK_REUSE=1), or makes it again."""
    if os.environ.get("BULK_REUSE") and W.DIR.exists():
        W.pg("pg_ctl", "-D", W.DIR, "-l", W.DIR / "log", "-w", "start")
    else:
        W.setup(ds)


if __name__ == "__main__":
    start()
    try:
        if GROWTH is not None:
            with W.connect() as c:
                c.execute(f"ALTER SYSTEM SET proven.reindex_growth = {float(GROWTH)}")
                c.execute("SELECT pg_reload_conf()")
        gt = truth()
        for engine in sys.argv[1:] or ["proven", "hnsw", "vchordrq"]:
            run(engine, gt)
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
