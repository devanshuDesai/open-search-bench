"""Re-embedding in place: every row's vector replaced by its vector under a new model, index kept.

A team that changes embedding models can rewrite the column in place (UPDATE ... SET embedding =
new_model(text)) and keep the index. An IVF index (calipers's lists and PCA basis, VectorChord's
centres) was trained on the old vectors; a graph (HNSW) takes each new vector as an insert.

The new model here is a fixed random rotation of the space (seeded): each row's new vector is its
old one rotated, and so is each query. A rotation keeps every distance, so an index built afresh
on the new vectors should do about as well as the old index on the old ones (the last phase
checks that; not exactly, since the rotated vectors are rounded to f16 again and the updates
changed the heap's order), and any loss in between comes from an index trained on the old vectors. Real models
differ by more than a rotation; this isolates the cost of a stale index.

Rows: the first ROWS rows of writes.py's table base. Phases, for each engine:
1. "built": the old vectors, the old queries.
2. "half re-embedded": half the rows (every other id, so spread over the space) given their new
   vectors, CHUNK rows a transaction; new queries. Truth: the exact top 10 among the column as it
   is (old and new vectors together; the old ones are rarely near a new query).
3. "all re-embedded": the other half too, then VACUUM; new queries.
4. calipers: phase 3 after calipers_calibrate on NQ other new queries.
5. "rebuilt": the index dropped and made again; new queries.
Recall on NQ queries, times on NQ others, one client.

    VECBENCH_PG=~/vecbench/pg-F python -I lab/vec/reembed.py [engine ...]   (default: calipers vchordrq hnsw)
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grow as G
import writes as W
import drift as D
from common import log
from pgvector import HalfVector

ROWS = int(os.environ.get("ROWS", "200000"))
NQ = int(os.environ.get("NQ", "500"))
CHUNK = int(os.environ.get("CHUNK", "10000"))
SEED = 11
ds = G.ds


def rotation():
    """A random rotation of the space, from SEED."""
    q, r = np.linalg.qr(np.random.default_rng(SEED).standard_normal((ds.d, ds.d)))
    return (q * np.sign(np.diag(r))).astype(np.float32)


def half(x):
    """As a halfvec column holds x."""
    return np.asarray(x, dtype=np.float32).astype(np.float16).astype(np.float32)


def top10(q, x):
    """The exact top 10 rows of x by cosine distance, for each query of q."""
    qn = q / np.linalg.norm(q, axis=1, keepdims=True)
    best_s = np.full((len(q), 10), -np.inf, dtype=np.float32)
    best_i = np.zeros((len(q), 10), dtype=np.int64)
    for a in range(0, len(x), 100_000):
        xs = x[a:a + 100_000]
        sc = qn @ (xs / np.linalg.norm(xs, axis=1, keepdims=True)).T
        top = np.argpartition(-sc, 10, axis=1)[:, :10]
        cand_s = np.concatenate([best_s, np.take_along_axis(sc, top, 1)], 1)
        cand_i = np.concatenate([best_i, top + a], 1)
        o = np.argsort(-cand_s, axis=1)[:, :10]
        best_s, best_i = np.take_along_axis(cand_s, o, 1), np.take_along_axis(cand_i, o, 1)
    return best_i


def sweep(c, engine, phase, recall_q, timed_q, gt, extra, settings_list=None):
    cur = c.cursor(binary=True)
    for settings in settings_list or D.SWEEP[engine]:
        c.execute("RESET ALL")
        for s in settings:
            c.execute(s)
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + G.SQL.replace("%s", "'[%s]'::halfvec" % ",".join(["0.1"] * ds.d))))
        assert "g_ix" in plan, plan
        found = [[r[0] for r in cur.execute(G.SQL, (HalfVector(v),)).fetchall()] for v in recall_q]
        per = np.array([len(set(f[:10]) & set(g[:10])) / 10 for f, g in zip(found, gt)])
        ms = []
        for v in timed_q:
            t = time.perf_counter()
            cur.execute(G.SQL, (HalfVector(v),)).fetchall()
            ms.append((time.perf_counter() - t) * 1e3)
        log("reembed", W.DS, engine=engine, build=W.LABEL, phase=phase, rows=ROWS, setting=";".join(settings),
            recall=f"{per.mean():.4f}", recall_p5=f"{np.percentile(per, 5):.2f}",
            ms_p50=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}", **extra)


def size(c, engine):
    out = dict(index_mb=c.execute("SELECT pg_relation_size('g_ix')").fetchone()[0] >> 20)
    if engine == "calipers":
        built, name = c.execute("SELECT built_rows, cache_file FROM calipers_index_info('g_ix'::regclass)").fetchone()
        out.update(built_rows=built, cache_mb=c.execute(
            "SELECT (pg_stat_file('pg_calipers/' || (SELECT oid FROM pg_database WHERE datname = current_database()) || '/' || %s)).size",
            (name,)).fetchone()[0] >> 20)
    return out


def rewrite(c, engine, ids):
    """New vectors for the rows ids, CHUNK a transaction; then calipers's folds. Wall and machine CPU seconds."""
    cpu0, t = D.busy_cpu_s(), time.perf_counter()
    for a in range(0, len(ids), CHUNK):
        c.execute("UPDATE g SET embedding = r.embedding FROM reembed_new r WHERE r.id = g.id AND g.id = ANY(%s)", (ids[a:a + CHUNK].tolist(),))
    wall = time.perf_counter() - t
    fold = G.wait_for_folds(c) if engine == "calipers" else 0.0
    return dict(update_s=f"{wall:.1f}", update_cpu_s=f"{D.busy_cpu_s() - cpu0:.1f}", fold_wait_s=f"{fold:.1f}")


def run(engine, old, new, q_old, q_new):
    using = D.ENGINES[engine][0]
    ids_half = np.arange(0, ROWS, 2)
    ids_rest = np.arange(1, ROWS, 2)
    mixed = old.copy()
    mixed[ids_half] = new[ids_half]
    gt_built = top10(q_old[:NQ], old)
    gt_half = top10(q_new[:NQ], mixed)
    gt_all = top10(q_new[:NQ], new)
    with W.connect() as c:
        c.execute("DROP TABLE IF EXISTS g")
        c.execute(f"CREATE TABLE g (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
        c.execute("INSERT INTO g SELECT * FROM base WHERE id < %s ORDER BY id", (ROWS,))
        c.execute("VACUUM ANALYZE g")
        t = time.perf_counter()
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        sweep(c, engine, "built", q_old[:NQ], q_old[NQ:2 * NQ], gt_built, dict(create_s=f"{time.perf_counter() - t:.1f}", **size(c, engine)))
        extra = rewrite(c, engine, ids_half)
        sweep(c, engine, "half re-embedded", q_new[:NQ], q_new[NQ:2 * NQ], gt_half, dict(extra, **size(c, engine)))
        extra = rewrite(c, engine, ids_rest)
        cpu0, t = D.busy_cpu_s(), time.perf_counter()
        c.execute("VACUUM (PARALLEL 0) g")
        extra.update(vacuum_s=f"{time.perf_counter() - t:.1f}", vacuum_cpu_s=f"{D.busy_cpu_s() - cpu0:.1f}")
        if engine == "calipers":
            extra["fold_wait_s"] = f"{float(extra['fold_wait_s']) + G.wait_for_folds(c):.1f}"
        c.execute("ANALYZE g")
        sweep(c, engine, "all re-embedded", q_new[:NQ], q_new[NQ:2 * NQ], gt_all, dict(extra, **size(c, engine)))
        if engine == "calipers":
            t = time.perf_counter()
            table = c.execute("SELECT lists, recall, mean FROM calipers_calibrate('g_ix', %s::halfvec[])",
                              ([HalfVector(v) for v in q_new[2 * NQ:]] if len(q_new) > 2 * NQ else [HalfVector(v) for v in q_new[NQ:2 * NQ]],)).fetchall()
            sweep(c, engine, "all re-embedded, calibrated", q_new[:NQ], q_new[NQ:2 * NQ], gt_all,
                  dict(calibrate_s=f"{time.perf_counter() - t:.1f}", calibrated=" ".join(f"{p}:{r:.3f}" for p, r, _ in table)),
                  [s for s in D.SWEEP[engine] if "calipers.recall" in s[0]])
            c.execute("SELECT calipers_calibrate('g_ix', '{}'::halfvec[])")
        t = time.perf_counter()
        c.execute("DROP INDEX g_ix")
        c.execute(f"CREATE INDEX g_ix ON g USING {using}")
        sweep(c, engine, "rebuilt", q_new[:NQ], q_new[NQ:2 * NQ], gt_all, dict(build_s=f"{time.perf_counter() - t:.1f}", **size(c, engine)))
        c.execute("DROP TABLE g")
        c.execute("CHECKPOINT")


if __name__ == "__main__":
    assert W.BASE >= ROWS
    R = rotation()
    old = half(ds.base[:ROWS])
    new = half(old @ R.T)
    q_old = half(ds.queries)
    q_new = half(q_old @ R.T)
    G.start()
    try:
        with W.connect() as c:
            c.execute("DROP TABLE IF EXISTS reembed_new")
            c.execute(f"CREATE TABLE reembed_new (id int PRIMARY KEY, embedding halfvec({ds.d}))")
            # (binary COPY, as writes.py loads base: a halfvec is int16 dim, int16 0, float2[dim])
            row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", ds.d)])
            buf = np.empty(ROWS, dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(ROWS), 4 + 2 * ds.d, ds.d, 0, new
            with c.cursor().copy("COPY reembed_new (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
                cp.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8) + buf.tobytes() + b"\xff\xff")
            c.execute("VACUUM ANALYZE reembed_new")
        for engine in sys.argv[1:] or ["calipers", "vchordrq", "hnsw"]:
            run(engine, old, new, q_old, q_new)
        with W.connect() as c:
            c.execute("DROP TABLE reembed_new")
    finally:
        W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
