"""Drift: an index built on one part of the vector space, then given rows and queries from another part.

Rows: the first BASE rows of Cohere 1M (writes.py's table base). Each row is ranked by its position
along the main direction of those rows (their first principal component). Side A is the FROM rows of
lowest rank; side B is the others. That split is harsher than most real drift (a new product line, a
new market, a new language): side B's rows are the half of the data that differs most from side A.

For each engine, three sweeps of its search settings:
1. "side A only": the table holds side A, and the index is built on it. The dataset's queries on side
   B are out of the distribution of the rows (query drift); those on side A are not. Truth: the exact
   top 10 among side A's rows.
Side A is loaded in id order (random along the main direction), so no engine builds from sorted rows.
2. "built on side A, side B loaded": side B loaded by INSERT, CHUNK rows a transaction, in rank order
   (data drift). The index was trained on side A only. Truth: the exact top 10 among all BASE rows.
   Since pg_calipers 347dfe5, calipers rebuilds its index in the background when the rows a fold adds
   went to lists several times as long as the build's: here twice, at about 590k and 800k rows
   held (the second as the load ends), so after it the index is the one a build on all rows
   makes (calsplits.py turns that off to study an index that keeps its side-A lists). With
   CALIBRATE_WITH=1 (the default) the index's calibrate_with option names a table of the NQ timing
   queries before the load, so that each rebuild measures its recall table again on them
   (pg_calipers 1dc1296); this phase then reads that table.
3. "built on both sides": the index dropped and made again on every row (what a REINDEX gives).
For calipers, after each sweep, the recall table is measured again on the NQ timing queries (none of the
recall queries) with calipers_calibrate, and its calipers.recall settings are swept again (phase "..., calibrated";
CALIBRATE=0 skips this).

Recall is reported for the queries on each side (NQ queries, split by side), and times for NQ other
queries, also split by side; one client. One row to results/log.tsv for each engine, phase and setting.

    VECBENCH_PG=~/vecbench/pg-fold python -I lab/vec/drift.py [engine ...]   (default: calipers hnsw vchordrq)
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grow as G
import writes as W
from common import log
from pgvector import HalfVector

FROM = int(os.environ.get("FROM", str(W.BASE // 2)))
NQ = int(os.environ.get("NQ", "500"))
CALIBRATE = os.environ.get("CALIBRATE", "1") == "1"
CALIBRATE_WITH = os.environ.get("CALIBRATE_WITH", "1") == "1"
SWEEP = dict(G.SWEEP, calipers=G.SWEEP["calipers"][:-2] + [["SET calipers.recall = %s" % r] for r in ("0.9", "0.95", "0.99")],
             hnsw=[["SET hnsw.ef_search = %d" % e] for e in (40, 80, 160, 320, 640)])
# HNSW as in the scorecard (pgbench.py), not writes.py's ef_construction 64
ENGINES = dict(W.ENGINES, hnsw=("hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)",))
ds = G.ds


def unit(x):
    """As halfvec holds the values, unit length."""
    x = np.asarray(x).astype(np.float16).astype(np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def sides():
    """Each row's rank along the rows' main direction, and for each query whether it is on side B."""
    s = unit(ds.base[:W.BASE:8])
    mean = s.mean(0)
    c = s - mean
    u = np.linalg.eigh(c.T @ c)[1][:, -1]
    proj = np.concatenate([(unit(ds.base[a:min(a + 100_000, W.BASE)]) - mean) @ u for a in range(0, W.BASE, 100_000)])
    order = np.argsort(proj, kind="stable")
    rank = np.empty(W.BASE, dtype=np.int64)
    rank[order] = np.arange(W.BASE)
    on_b = (unit(ds.queries) - mean) @ u >= proj[order[FROM]]
    return rank, on_b


def busy_cpu_s():
    """Busy CPU seconds of the whole machine so far (every core: counts calipers's fold workers too)."""
    f = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]]
    return (f[0] + f[1] + f[2] + f[5] + f[6] + f[7]) / os.sysconf("SC_CLK_TCK")


def truth(keep):
    """The exact top 10 by cosine distance among the rows that keep marks, for the first NQ queries."""
    q = unit(ds.queries[:NQ])
    best_s = np.full((NQ, 10), -np.inf, dtype=np.float32)
    best_i = np.zeros((NQ, 10), dtype=np.int64)
    for a in range(0, W.BASE, 100_000):
        e = min(a + 100_000, W.BASE)
        sc = q @ unit(ds.base[a:e]).T
        sc[:, ~keep[a:e]] = -np.inf
        top = np.argpartition(-sc, 10, axis=1)[:, :10]
        cand_s = np.concatenate([best_s, np.take_along_axis(sc, top, 1)], 1)
        cand_i = np.concatenate([best_i, top + a], 1)
        o = np.argsort(-cand_s, axis=1)[:, :10]
        best_s, best_i = np.take_along_axis(cand_s, o, 1), np.take_along_axis(cand_i, o, 1)
    return best_i


def sweep(c, engine, phase, rows, gt, on_b, extra, settings_list=None):
    cur = c.cursor(binary=True)
    rq, tq = on_b[:NQ], on_b[NQ:2 * NQ]
    assert 0 < rq.sum() < NQ and 0 < tq.sum() < NQ, "each side needs queries"
    recall_q = [HalfVector(v) for v in ds.queries[:NQ]]
    timed_q = [HalfVector(v) for v in ds.queries[NQ:2 * NQ]]
    for settings in settings_list or SWEEP[engine]:
        c.execute("RESET ALL")
        for s in settings:
            c.execute(s)
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + G.SQL.replace("%s", "'[%s]'::halfvec" % ",".join(["0.1"] * ds.d))))
        assert "g_ix" in plan, plan
        found = [[r[0] for r in cur.execute(G.SQL, (v,)).fetchall()] for v in recall_q]
        per = np.array([len(set(f[:10]) & set(g[:10])) / 10 for f, g in zip(found, gt)])
        ms = []
        for v in timed_q:
            t = time.perf_counter()
            cur.execute(G.SQL, (v,)).fetchall()
            ms.append((time.perf_counter() - t) * 1e3)
        ms = np.array(ms)
        log("drift", W.DS, engine=engine, build=W.LABEL, phase=phase, rows=rows, side_a_rows=FROM, setting=";".join(settings),
            recall_a=f"{per[~rq].mean():.4f}", recall_b=f"{per[rq].mean():.4f}", recall=f"{per.mean():.4f}",
            ms_p50_a=f"{np.median(ms[~tq]):.2f}", ms_p50_b=f"{np.median(ms[tq]):.2f}",
            ms_p95_a=f"{np.percentile(ms[~tq], 95):.2f}", ms_p95_b=f"{np.percentile(ms[tq], 95):.2f}",
            nq_a=int((~rq).sum()), nq_b=int(rq.sum()), **extra)


def calibrated(c, engine, phase, rows, gt, on_b, extra):
    """calipers: the recall table measured on the NQ timing queries (none of those whose recall is reported), stored
    with calipers_calibrate; then the calipers.recall settings swept again. The table is cleared after."""
    if engine != "calipers" or not CALIBRATE:
        return
    sample = [HalfVector(v) for v in ds.queries[NQ:2 * NQ]]
    c.execute("RESET ALL")
    # (a table already stored: one the rebuild measured on the calibrate_with query, the same queries)
    stored = dict(c.execute("SELECT lists, recall FROM calipers_calibration('g_ix'::regclass)").fetchall())
    t = time.perf_counter()
    table = c.execute("SELECT lists, recall, mean FROM calipers_calibrate('g_ix', %s::halfvec[])", (sample,)).fetchall()
    calibrate_s = time.perf_counter() - t
    built = dict(c.execute("SELECT lists, recall FROM calipers_recall('g_ix'::regclass)").fetchall())
    print(phase, "calibrated in %.1f s (lists: stored/mean/build's):" % calibrate_s,
          " ".join(f"{p}:{r:.3f}/{m:.3f}/{built[p]:.3f}" for p, r, m in table), flush=True)
    sweep(c, engine, phase + ", calibrated", rows, gt, on_b,
          dict(extra, calibrate_s=f"{calibrate_s:.1f}", calibrate_queries=len(sample),
               calibrated=" ".join(f"{p}:{r:.3f}" for p, r, _ in table), calibrated_mean=" ".join(f"{p}:{m:.3f}" for p, _, m in table),
               built_table=" ".join(f"{p}:{r:.3f}" for p, r in sorted(built.items())),
               **({"stored_before_max_diff": f"{max(abs(stored.get(p, -1) - r) for p, r, _ in table):.2e}"} if stored else {})),
          [s for s in SWEEP[engine] if "calipers.recall" in s[0]])
    c.execute("SELECT calipers_calibrate('g_ix', '{}'::halfvec[])")


LOG0 = 0  # the server log's size when this engine's run began


def log_since(offset):
    try:
        with open(W.DIR / "log", "rb") as f:
            f.seek(offset)
            return f.read().decode(errors="replace")
    except FileNotFoundError:
        return ""


def info(c, engine):
    size = c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0]
    if engine != "calipers":
        return dict(index_mb=size >> 20)
    built, name = c.execute("SELECT built_rows, cache_file FROM calipers_index_info('g_ix'::regclass)").fetchone()
    cache = c.execute("SELECT (pg_stat_file('pg_calipers/' || (SELECT oid FROM pg_database WHERE datname = current_database()) || '/' || %s)).size",
                      (name,)).fetchone()[0]
    log_text = log_since(LOG0)
    return dict(index_mb=size >> 20, cache_mb=cache >> 20, built_rows=built,
                recall_table_lists_max=c.execute("SELECT max(lists) FROM calipers_recall('g_ix'::regclass)").fetchone()[0],
                reindex_growth=c.execute("SELECT current_setting('calipers.reindex_growth')").fetchone()[0],
                calibrated_on=c.execute("SELECT coalesce(min(queries), 0) FROM calipers_calibration('g_ix'::regclass)").fetchone()[0],
                rebuilds_logged=log_text.count("rebuilt it with REINDEX CONCURRENTLY"),
                remeasured_logged=log_text.count("measured the recall table of index"))


def run(engine, on_b, gt_a, gt_all):
    global LOG0
    using = ENGINES[engine][0]
    LOG0 = (W.DIR / "log").stat().st_size if (W.DIR / "log").exists() else 0
    with W.connect() as c:
        c.execute("DROP TABLE IF EXISTS g")
        c.execute(f"CREATE TABLE g (id int, embedding halfvec({ds.d}))")
        c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
        c.execute("INSERT INTO g SELECT b.* FROM base b JOIN drift_rank d USING (id) WHERE d.r < %s ORDER BY id", (FROM,))
        c.execute("VACUUM ANALYZE g")
        t = time.perf_counter()
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        create_s = time.perf_counter() - t
        sweep(c, engine, "side A only", FROM, gt_a, on_b, dict(create_s=f"{create_s:.1f}", **info(c, engine)))
        calibrated(c, engine, "side A only", FROM, gt_a, on_b, info(c, engine))
        if engine == "calipers" and CALIBRATE_WITH:
            # (the NQ timing queries, as calibrated() uses: each rebuild during the load measures the table again on them)
            c.execute("DROP TABLE IF EXISTS drift_cal")
            c.execute(f"CREATE TABLE drift_cal (i int, q halfvec({ds.d}))")
            c.cursor().executemany("INSERT INTO drift_cal VALUES (%s, %s)", [(i, HalfVector(v)) for i, v in enumerate(ds.queries[NQ:2 * NQ])])
            c.execute("ALTER INDEX g_ix SET (calibrate_with = 'SELECT q FROM public.drift_cal ORDER BY i')")
        cpu0, t = busy_cpu_s(), time.perf_counter()
        for s in range(FROM, W.BASE, G.CHUNK):
            c.execute("INSERT INTO g SELECT b.* FROM base b JOIN drift_rank d USING (id) WHERE d.r >= %s AND d.r < %s ORDER BY d.r",
                      (s, min(s + G.CHUNK, W.BASE)))
        load_s = time.perf_counter() - t
        fold_wait_s = G.wait_for_folds(c) if engine == "calipers" else 0.0
        load_cpu_s = busy_cpu_s() - cpu0
        cpu0, t = busy_cpu_s(), time.perf_counter()
        c.execute("VACUUM (PARALLEL 0) g")
        c.execute("ANALYZE g")
        vacuum_s = time.perf_counter() - t
        if engine == "calipers":
            fold_wait_s += G.wait_for_folds(c)
        sweep(c, engine, "built on side A, side B loaded", W.BASE, gt_all, on_b,
              dict(load_s=f"{load_s:.1f}", load_cpu_s=f"{load_cpu_s:.1f}", vacuum_s=f"{vacuum_s:.1f}",
                   vacuum_cpu_s=f"{busy_cpu_s() - cpu0:.1f}", fold_wait_s=f"{fold_wait_s:.1f}", **info(c, engine)))
        calibrated(c, engine, "built on side A, side B loaded", W.BASE, gt_all, on_b, info(c, engine))
        t = time.perf_counter()
        c.execute("DROP INDEX g_ix")  # not REINDEX: the disk here cannot hold two HNSW indexes at once
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        build_s = time.perf_counter() - t
        sweep(c, engine, "built on both sides", W.BASE, gt_all, on_b, dict(build_s=f"{build_s:.1f}", **info(c, engine)))
        calibrated(c, engine, "built on both sides", W.BASE, gt_all, on_b, info(c, engine))
        c.execute("DROP TABLE g")
        c.execute("DROP TABLE IF EXISTS drift_cal")
        c.execute("CHECKPOINT")


if __name__ == "__main__":
    rank, on_b = sides()
    print(f"side B: {W.BASE - FROM} rows, {on_b[:NQ].sum()} of the first {NQ} queries", flush=True)
    keep_a = rank < FROM
    gt_a, gt_all = truth(keep_a), truth(np.ones(W.BASE, dtype=bool))
    share = np.mean([np.mean(~keep_a[g]) for g in gt_all[on_b[:NQ]]])
    print(f"share of side B queries' true neighbours on side B: {share:.3f}", flush=True)
    G.start()
    try:
        with W.connect() as c:
            c.execute("DROP TABLE IF EXISTS drift_rank")
            c.execute("CREATE TABLE drift_rank (id int PRIMARY KEY, r int)")
            with c.cursor().copy("COPY drift_rank (id, r) FROM STDIN") as cp:
                for i in range(W.BASE):
                    cp.write_row((i, int(rank[i])))
            c.execute("CREATE INDEX ON drift_rank (r)")
            c.execute("VACUUM ANALYZE drift_rank")
        for engine in sys.argv[1:] or ["calipers", "hnsw", "vchordrq"]:
            run(engine, on_b, gt_a, gt_all)
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
