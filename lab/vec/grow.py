"""An index created on an empty table, then loaded, as a schema migration or an ORM does it.

For each engine: CREATE TABLE g and its index while g is empty, then load the first BASE rows of
Cohere 1M (writes.py's table base) by INSERT ... SELECT, CHUNK rows a transaction, and time it.
Then a sweep of each engine's search setting: recall@10 on NQ queries against the exact top 10 of
those BASE rows (computed here from the stored halfvec values), and the median time of NQ other
queries, one client. Then the index dropped and created again, timed, and the same sweep: the same
rows indexed after the load (a REINDEX, without two copies on the disk at once). One row to
results/log.tsv for each engine, phase and setting.

    python lab/vec/grow.py [engine ...]          (default: calipers hnsw vchordrq)

FROM (0) rows are in g when the index is created, so that the index grows from FROM to BASE: 0 is a
table created empty. GROWTH, if set, is put in calipers.reindex_growth (ALTER SYSTEM). BULK_REUSE=1 starts writes.py's cluster as it is (table base kept) instead of
making it again.

ORDER=topic loads the rows from FROM on grouped by topic, as data that arrives one source or one
customer at a time does: the nearest of TOPICS (32) k-means centres (cosine, 10 rounds on 20,000
of those rows), topic after topic, by id within a topic. The rows, the queries and the truth are
the same as for ORDER=id (the default); only the order of the load differs. For calipers, the
server log's count of automatic rebuilds goes to the result rows (rebuilds).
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
ORDER = os.environ.get("ORDER", "id")
TOPICS = int(os.environ.get("TOPICS", "32"))
SQL = "SELECT id FROM g ORDER BY embedding <=> %s LIMIT 10"
SWEEP = {
    "calipers": [["SET calipers.probes = %d" % p] for p in (8, 16, 32, 64, 128, 256)]
    + [["SET calipers.recall = %s" % r] for r in ("0.95", "0.99")],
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


def topic_order():
    """The ids FROM..BASE-1 grouped by topic (ORDER=topic): the order the load inserts them in."""
    n = W.BASE - FROM
    rng = np.random.default_rng(5)

    def unit(x):
        x = np.asarray(x, dtype=np.float32)
        return x / np.linalg.norm(x, axis=1, keepdims=True)

    sample = unit(ds.base[np.sort(rng.choice(n, min(20_000, n), replace=False)) + FROM])
    centres = sample[rng.choice(len(sample), TOPICS, replace=False)].copy()
    for _ in range(10):
        near = np.argmax(sample @ centres.T, axis=1)
        for k in range(TOPICS):
            if (near == k).any():
                centres[k] = unit(sample[near == k].mean(0, keepdims=True))[0]
    topic = np.concatenate([np.argmax(unit(ds.base[s:min(s + 100_000, W.BASE)]) @ centres.T, axis=1)
                            for s in range(FROM, W.BASE, 100_000)])
    ids = np.arange(FROM, W.BASE)
    sizes = np.bincount(topic, minlength=TOPICS)
    print(f"topics: {TOPICS}, rows a topic from {sizes.min()} to {sizes.max()} (median {int(np.median(sizes))})", flush=True)
    return ids[np.lexsort((ids, topic))]


def load_order(c):
    """Table ord (id, rank): the rank each row from FROM on is loaded at (ORDER=topic)."""
    order = topic_order()
    c.execute("DROP TABLE IF EXISTS ord")
    c.execute("CREATE TABLE ord (id int, rank int)")
    with c.cursor().copy("COPY ord (id, rank) FROM STDIN") as cp:
        for r, i in enumerate(order):
            cp.write_row((int(i), FROM + r))
    c.execute("ANALYZE ord")


def rebuilds():
    """The automatic rebuilds the server log shows so far."""
    log = W.DIR / "log"
    return log.read_text(errors="replace").count("rebuilt it with REINDEX CONCURRENTLY") if log.exists() else 0


def wait_for_folds(c):
    """Waits for calipers's background folds, and a rebuild (calipers.reindex_growth) if one runs."""
    t = time.perf_counter()
    quiet = 0  # (a rebuild's worker starts a moment after the fold that asks for it: 2 s with none running)
    while quiet < 4:
        busy = c.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type IN ('calipers fold', 'calipers reindex')").fetchone()[0]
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
        rebuilt0 = rebuilds()
        t = time.perf_counter()
        for s in range(FROM, W.BASE, CHUNK):
            if ORDER == "topic":
                c.execute("INSERT INTO g SELECT b.* FROM base b JOIN ord o USING (id) WHERE o.rank >= %s AND o.rank < %s",
                          (s, min(s + CHUNK, W.BASE)))
            else:
                c.execute("INSERT INTO g SELECT * FROM base WHERE id >= %s AND id < %s", (s, min(s + CHUNK, W.BASE)))
        load_s = time.perf_counter() - t
        fold_wait_s = wait_for_folds(c) if engine == "calipers" else 0.0
        c.execute("VACUUM ANALYZE g")  # calipers folds what is left; every engine gets the same statistics
        vacuum_s = time.perf_counter() - t - load_s - fold_wait_s
        if engine == "calipers":
            fold_wait_s += wait_for_folds(c)  # (a rebuild the vacuum's fold may have started)
        built = c.execute("SELECT built_rows FROM calipers_index_info('g_ix'::regclass)").fetchone()[0] if engine == "calipers" else ""
        growth = (c.execute("SELECT current_setting('calipers.reindex_growth', true)").fetchone()[0] or "none") if engine == "calipers" else ""
        size = c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0]
        lists = c.execute("SELECT max(lists) FROM calipers_recall('g_ix'::regclass)").fetchone()[0] if engine == "calipers" else ""
        phase = f"created on {FROM} rows, then loaded" if FROM else "created empty, then loaded"
        sweep(c, engine, phase + (" by topic" if ORDER == "topic" else ""), gt,
              dict(create_s=f"{empty_s:.1f}", load_s=f"{load_s:.1f}", fold_wait_s=f"{fold_wait_s:.1f}", vacuum_s=f"{vacuum_s:.1f}",
                   index_mb=size >> 20, recall_table_lists_max=lists, built_rows=built, reindex_growth=growth,
                   rebuilds=(rebuilds() - rebuilt0) if engine == "calipers" else ""))
        t = time.perf_counter()
        c.execute("DROP INDEX g_ix")  # not REINDEX: the disk here cannot hold two HNSW indexes at once
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        reindex_s = time.perf_counter() - t
        size = c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0]
        lists = c.execute("SELECT max(lists) FROM calipers_recall('g_ix'::regclass)").fetchone()[0] if engine == "calipers" else ""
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
                c.execute(f"ALTER SYSTEM SET calipers.reindex_growth = {float(GROWTH)}")
                c.execute("SELECT pg_reload_conf()")
        gt = truth()
        if ORDER == "topic":
            with W.connect() as c:
                load_order(c)
        for engine in sys.argv[1:] or ["calipers", "hnsw", "vchordrq"]:
            run(engine, gt)
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
