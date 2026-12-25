"""Churn: rows replaced over many rounds; recall and speed after each, and the bytes written to disk.

writes.py's table base holds the first WRITES_BASE rows of Cohere 1M (set WRITES_BASE=1000000). A
table g holds LIVE of them, with a b-tree on id and the engine's index, built after the load. Each
round deletes ROUND rows of g and inserts as many rows of base that g does not hold (rows deleted in
an earlier round can come back), BATCH deletes and BATCH inserts a transaction, then runs
VACUUM (PARALLEL 0) on g: one process, as autovacuum runs (autovacuum is off for g, so that each
round's vacuum comes at the same point; it has no cost delay here, which changes its time, not what
it writes). MODE "random" deletes rows at random; MODE "region" deletes the ROUND rows nearest a
row picked at random (a topic removed), which leaves a hole in the vector space.

After the build, and in each round both before and after its vacuum: recall@10 of NQ queries
against the exact top 10 of the rows g holds then, and the median and p95 time of NQ other queries
(one client). Before the vacuum, every index still holds the deleted rows. For each round: the bytes
the block device wrote (after a CHECKPOINT and a sync; the check is taken only between rounds, so a
page changed by both the writes and the vacuum is not written twice for the check's sake), Postgres's
own writes from pg_stat_io (relations and WAL, not calipers's cache file, which is plain file I/O),
the WAL bytes of the writes and of the vacuum, the full-page images and checkpoints among them, and
the busy CPU seconds of the whole machine (which counts calipers's fold workers, which run beside the
client). The device counts the whole disk, so nothing else may run; the idle rate is measured first
and logged. calipers's cache is not in the WAL: each standby writes its own, so its cache bytes are
paid again on every server, while the others' page writes reach a standby as WAL.

The engine "none" has the b-tree only: the table's own cost, which every engine also pays. After the
last round the index is dropped and made again, and measured. One row to results/log.tsv for each
engine, round, phase and setting.

    VECBENCH_PG=~/vecbench/pg-fold WRITES_BASE=1000000 python -I lab/vec/churn.py [engine ...]
        (default: none calipers hnsw vchordrq; BULK_REUSE=1 starts writes.py's cluster as it is)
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
MODE = os.environ.get("MODE", "random")
# HNSW as in the scorecard (pgbench.py), not writes.py's ef_construction 64
ENGINES = dict(W.ENGINES, hnsw=("hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)",))
SWEEP = {
    "calipers": [["SET calipers.probes = 64"]] + [["SET calipers.recall = %s" % r] for r in ("0.9", "0.95", "0.99", "1")],
    "hnsw": [["SET hnsw.ef_search = %d" % e] for e in (40, 80, 160, 320, 640)],
    "vchordrq": [["SET vchordrq.probes = '%d'" % p, "SET vchordrq.epsilon = 1.9"] for p in (20, 40, 80, 160)],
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


def device_bytes():
    st = os.stat(W.DIR)
    return int(Path(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}/stat").read_text().split()[6]) * 512


def busy_cpu_s():
    """Busy CPU seconds of the whole machine so far (every core)."""
    f = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]]
    return (f[0] + f[1] + f[2] + f[5] + f[6] + f[7]) / os.sysconf("SC_CLK_TCK")


def counters(c):
    """Postgres's own counters: WAL position, full-page images, checkpoints done, and the bytes of pg_stat_io's writes."""
    c.execute("SELECT pg_stat_force_next_flush()")
    lsn = int(c.execute("SELECT pg_current_wal_lsn() - '0/0'::pg_lsn").fetchone()[0])
    fpi = int(c.execute("SELECT wal_fpi FROM pg_stat_wal").fetchone()[0])
    ckpt = int(c.execute("SELECT num_done FROM pg_stat_checkpointer").fetchone()[0])
    io = int(c.execute("SELECT coalesce(sum(coalesce(write_bytes, 0) + coalesce(extend_bytes, 0)), 0) FROM pg_stat_io").fetchone()[0])
    return lsn, fpi, ckpt, io


def flushed(c):
    """The device's written bytes after a CHECKPOINT and a sync, with Postgres's counters after them."""
    c.execute("CHECKPOINT")
    os.sync()
    return device_bytes(), counters(c)


def idle_rate():
    """Bytes a second the device writes with no benchmark running (others' writes the counter also sees)."""
    os.sync()
    a = device_bytes()
    time.sleep(30)
    os.sync()
    return (device_bytes() - a) / 30


def state(c, engine):
    out = dict(table_mb=c.execute("SELECT pg_table_size('g')").fetchone()[0] >> 20)
    if engine == "none":
        return out
    out["index_mb"] = c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0] >> 20
    if engine == "calipers":
        fold, built, name = c.execute("SELECT fold, built_rows, cache_file FROM calipers_index_info('g_ix'::regclass)").fetchone()
        cache = c.execute("SELECT (pg_stat_file('pg_calipers/' || (SELECT oid FROM pg_database WHERE datname = current_database()) || '/' || %s)).size",
                          (name,)).fetchone()[0]
        out.update(folds=fold, built_rows=built, cache_mb=cache >> 20, reindex_growth=c.execute("SELECT current_setting('calipers.reindex_growth')").fetchone()[0])
    return out


def sweep(c, engine, phase, rnd, live, extra):
    if not SWEEP[engine]:
        log("churn", W.DS, engine=engine, build=W.LABEL, mode=MODE, phase=phase, round=rnd, rows=int(live.sum()), **extra)
        return
    gt = truth(live)
    recall_q = [HalfVector(v) for v in ds.queries[:NQ]]
    timed_q = [HalfVector(v) for v in ds.queries[NQ:2 * NQ]]
    cur = c.cursor(binary=True)
    for settings in SWEEP[engine]:
        c.execute("RESET ALL")
        for s in settings:
            c.execute(s)
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + G.SQL.replace("%s", "'[%s]'::halfvec" % ",".join(["0.1"] * ds.d))))
        assert "g_ix" in plan, plan
        found = [[r[0] for r in cur.execute(G.SQL, (v,)).fetchall()] for v in recall_q]
        rec = np.mean([len(set(f[:10]) & set(g[:10])) / 10 for f, g in zip(found, gt)])
        short = sum(len(f) < 10 for f in found)
        ms = []
        for v in timed_q:
            t = time.perf_counter()
            cur.execute(G.SQL, (v,)).fetchall()
            ms.append((time.perf_counter() - t) * 1e3)
        log("churn", W.DS, engine=engine, build=W.LABEL, mode=MODE, phase=phase, round=rnd, rows=int(live.sum()), setting=";".join(settings),
            recall=f"{rec:.4f}", short_answers=short, ms_p50=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}", **extra)


def build(c, engine):
    if engine == "none":
        return 0.0
    t = time.perf_counter()
    c.execute(f"CREATE INDEX g_ix ON g USING {ENGINES[engine][0]}")
    return time.perf_counter() - t


def pick(rng, live):
    """The rows a round deletes, and the rows it brings in."""
    on = np.flatnonzero(live)
    if MODE == "region":
        centre = unit(ds.base[[rng.choice(on)]])[0]
        sims = np.concatenate([unit(ds.base[a:min(a + 100_000, W.BASE)]) @ centre for a in range(0, W.BASE, 100_000)])
        sims[~live] = -np.inf
        gone = np.argpartition(-sims, ROUND)[:ROUND]
        rng.shuffle(gone)
    else:
        gone = rng.choice(on, ROUND, replace=False)
    return gone, rng.choice(np.flatnonzero(~live), ROUND, replace=False)


def run(engine, idle):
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
        w0, (l0, f0, k0, io0) = flushed(c)
        since = time.time()
        for rnd in range(1, ROUNDS + 1):
            gone, back = pick(rng, live)
            cpu0, t = busy_cpu_s(), time.perf_counter()
            for i in range(0, ROUND, BATCH):
                with c.transaction():
                    d = c.execute("DELETE FROM g WHERE id = ANY(%s)", (gone[i:i + BATCH].tolist(),)).rowcount
                    n = c.execute("INSERT INTO g SELECT * FROM base WHERE id = ANY(%s)", (back[i:i + BATCH].tolist(),)).rowcount
                    assert d == n == len(gone[i:i + BATCH]), (d, n)
            dml_s = time.perf_counter() - t
            live[gone], live[back] = False, True
            fold_wait_s = G.wait_for_folds(c) if engine == "calipers" else 0.0
            cpu1 = busy_cpu_s()
            l1, f1, k1, _ = counters(c)
            sweep(c, engine, "before vacuum", rnd, live, dict(**state(c, engine)))
            cpu2, t = busy_cpu_s(), time.perf_counter()
            c.execute("VACUUM (PARALLEL 0) g")
            vacuum_s = time.perf_counter() - t
            if engine == "calipers":
                fold_wait_s += G.wait_for_folds(c)
            cpu3 = busy_cpu_s()
            l2, f2, k2, _ = counters(c)
            w3, (l3, f3, k3, io3) = flushed(c)
            sweep(c, engine, "after vacuum", rnd, live,
                  dict(replaced=ROUND, batch=BATCH, dml_s=f"{dml_s:.1f}", vacuum_s=f"{vacuum_s:.1f}", fold_wait_s=f"{fold_wait_s:.1f}",
                       dml_cpu_s=f"{cpu1 - cpu0:.1f}", vacuum_cpu_s=f"{cpu3 - cpu2:.1f}",
                       disk_mb=(w3 - w0) >> 20, idle_mb=int(idle * (time.time() - since)) >> 20,
                       pgio_mb=(io3 - io0) >> 20, dml_wal_mb=(l1 - l0) >> 20, vacuum_wal_mb=(l2 - l1) >> 20,
                       dml_fpi=f1 - f0, vacuum_fpi=f2 - f1, checkpoints=k2 - k0, **state(c, engine)))
            w0, (l0, f0, k0, io0) = w3, (l3, f3, k3, io3)
            since = time.time()
        if engine != "none":
            c.execute("DROP INDEX g_ix")
            build_s = build(c, engine)
            sweep(c, engine, "rebuilt after churn", ROUNDS, live, dict(build_s=f"{build_s:.1f}", **state(c, engine)))
        c.execute("DROP TABLE g")
        c.execute("CHECKPOINT")


if __name__ == "__main__":
    G.start()
    try:
        with W.connect() as c:
            n, top = c.execute("SELECT count(*), max(id) + 1 FROM base").fetchone()
            assert n == top == W.BASE >= LIVE + ROUND, f"base holds {n} rows (ids to {top}); set WRITES_BASE=1000000 and do not reuse a smaller cluster"
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS base_id ON base (id)")
            c.execute("VACUUM ANALYZE base")
            c.execute("CHECKPOINT")
        idle = idle_rate()
        print(f"idle device writes: {idle / 1024:.0f} kB/s", flush=True)
        for engine in sys.argv[1:] or ["none", "calipers", "hnsw", "vchordrq"]:
            run(engine, idle)
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
