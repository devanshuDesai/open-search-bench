"""Data whose variance is spread evenly over the coordinates (red-team round 15, objection 8: "your bounds work
because LLM embeddings put most of their variance in a few directions; on data with a flat spectrum they prune
nothing").

calipers rotates the rows to their principal directions and bounds a row's distance from its first coordinates, then
from more of them. The fewer coordinates hold most of the variance, the sooner a bound rules a row out. Cohere's
spectrum falls off: its first 64 of 768 principal directions hold about half its variance. This script takes the
first ROWS rows of Cohere 1M and the first NQ queries, and transforms both, each mode in turn:

  raw     unchanged (the baseline, the same pipeline)
  center  less the rows' mean, rotated to the principal directions (cosine changes with the centering, not the
          rotation)
  half    centered and rotated, each direction divided by the fourth root of its variance (the spectrum's
          square root: half-way to flat)
  white   centered and rotated, each direction divided by the square root of its variance: every direction has
          the same variance (flat). The smallest directions, mostly noise in the original, weigh as much as the
          largest, so this is a worst case for calipers and a hard case for any index.

The principal directions come from a sample of 100,000 rows. Each transformed row is scaled to length 1 and stored
as halfvec(768). The log gives each mode's spectrum: the share of the variance (of the stored rows) in their first
32, 64, 128 and 256 principal directions. Truth: the exact 10 nearest by cosine over the stored (16-bit) values,
by numpy. Indexes, one at a time (the other marked invalid, the plan checked): calipers with defaults, and pgvector's
HNSW (m 16, ef_construction 200, scaling.py's). One client; per setting, NQ queries once untimed and three timed
passes, the middle logged. Settings: calipers.recall 1 (exact) and 0.85 to 0.995; HNSW ef_search 20 to 1,000. The table
is dropped after each mode.

    VECBENCH_PG=/root/vecbench/pg-sb python -I lab/vec/flat.py   (the server running on port 28900)
"""
import os, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
ROWS = int(os.environ.get("ROWS", "500000"))
NQ = int(os.environ.get("NQ", "200"))
MODES = os.environ.get("MODES", "raw,center,half,white").split(",")
POWER = {"center": 0.0, "half": 0.5, "white": 1.0}  # divide direction i by lambda_i ** (power / 2)
T = "fl"
SETTINGS = {
    "calipers": [f"calipers.recall={r}" for r in (1, 0.85, 0.9, 0.95, 0.97, 0.98, 0.99, 0.995)],
    "hnsw": [f"hnsw.ef_search={e}" for e in (20, 40, 80, 160, 320, 640, 1000)],
}


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII)


def connect():
    c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None)
    c.execute("SET client_encoding = 'UTF8'")
    c.execute("SET max_parallel_workers_per_gather = 0")
    return c


def transform(base, Q, mode, rng):
    """The stored rows and queries of a mode: transformed, scaled to length 1, rounded to 16 bits."""
    if mode == "raw":
        X, Y = np.asarray(base, dtype=np.float32), Q.copy()
    else:
        sample = np.asarray(base[np.sort(rng.choice(len(base), 100_000, replace=False))], dtype=np.float64)
        mu = sample.mean(axis=0)
        lam, V = np.linalg.eigh(np.cov(sample - mu, rowvar=False))
        lam, V = lam[::-1].clip(min=1e-12), V[:, ::-1]
        scale = (lam ** (-POWER[mode] / 2)).astype(np.float32)
        V32, mu32 = V.astype(np.float32), mu.astype(np.float32)
        X = np.empty(base.shape, dtype=np.float32)
        for s in range(0, len(base), 50_000):
            X[s:s + 50_000] = ((np.asarray(base[s:s + 50_000], dtype=np.float32) - mu32) @ V32) * scale
        Y = ((Q - mu32) @ V32) * scale
    X /= np.linalg.norm(X, axis=1, keepdims=True)
    Y /= np.linalg.norm(Y, axis=1, keepdims=True)
    return X.astype(np.float16), Y.astype(np.float16)


def spectrum(X, rng):
    """Share of the variance of the stored rows in their first 32, 64, 128 and 256 principal directions."""
    s = X[np.sort(rng.choice(len(X), 100_000, replace=False))].astype(np.float64)
    lam = np.linalg.eigvalsh(np.cov(s, rowvar=False))[::-1]
    return {f"var_top{k}": f"{lam[:k].sum() / lam.sum():.3f}" for k in (32, 64, 128, 256)}


def truth(X, Y):
    """The exact 10 nearest by cosine over the stored values (as float32), for each query."""
    Yf = Y.astype(np.float32)
    Yf /= np.linalg.norm(Yf, axis=1, keepdims=True)
    best_s = np.full((len(Y), 10), -np.inf, dtype=np.float32)
    best_i = np.zeros((len(Y), 10), dtype=np.int64)
    for s in range(0, len(X), 100_000):
        B = X[s:s + 100_000].astype(np.float32)
        B /= np.linalg.norm(B, axis=1, keepdims=True)
        sim = Yf @ B.T
        top = np.argpartition(-sim, 10, axis=1)[:, :10]
        cs = np.concatenate([best_s, np.take_along_axis(sim, top, axis=1)], axis=1)
        ci = np.concatenate([best_i, top + s], axis=1)
        keep = np.argsort(-cs, axis=1)[:, :10]
        best_s, best_i = np.take_along_axis(cs, keep, axis=1), np.take_along_axis(ci, keep, axis=1)
    return best_i


def load(c, X):
    """Binary COPY of (id int4, embedding halfvec(d)): pgvector's halfvec wire form is dim, 0, then big-endian halves."""
    n, d = X.shape
    c.execute(f"DROP TABLE IF EXISTS {T}")
    c.execute(f"CREATE TABLE {T} (id int, embedding halfvec({d}))")
    row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])
    with c.cursor().copy(f"COPY {T} (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        for s in range(0, n, 20_000):
            x = X[s:s + 20_000]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 2 * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")
    c.execute(f"VACUUM ANALYZE {T}")


def build(c):
    c.execute("SET maintenance_work_mem = '2GB'")
    c.execute("SET max_parallel_maintenance_workers = 3")
    out = {}
    for engine, sql in (("calipers", f"CREATE INDEX {T}_calipers ON {T} USING calipers (embedding halfvec_cosine_ops)"),
                        ("hnsw", f"CREATE INDEX {T}_hnsw ON {T} USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)")):
        t0 = time.perf_counter()
        c.execute(sql)
        out[engine] = time.perf_counter() - t0
        print(f"{T}: {engine} built in {out[engine]:.1f} s", flush=True)
    c.execute("RESET maintenance_work_mem")
    c.execute("RESET max_parallel_maintenance_workers")
    return out


def run(c, mode, gt, texts, built, spec):
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    allidx = [f"{T}_calipers", f"{T}_hnsw"]
    sql = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
    c.execute(f"SELECT pg_prewarm('{T}', 'read')")
    try:
        for engine, settings in SETTINGS.items():
            own = f"{T}_{engine}"
            c.execute(flip, (True, allidx))
            c.execute(flip, (False, [x for x in allidx if x != own]))
            c.execute(f"SELECT {'calipers_prewarm' if engine == 'calipers' else 'pg_prewarm'}(%s::regclass)", (own,))
            size = c.execute("SELECT pg_relation_size(%s::regclass)", (own,)).fetchone()[0] >> 20
            for setting in settings:
                k, v = setting.split("=")
                c.execute(f"SET {k} = {v}")
                plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + sql, (texts[0],)).fetchall())
                assert own in plan, plan
                found, passes = 0, []
                for p in range(4):
                    ms = np.empty(len(texts))
                    for i, t in enumerate(texts):
                        t0 = time.perf_counter()
                        ids = [r[0] for r in c.execute(sql, (t,)).fetchall()]
                        ms[i] = (time.perf_counter() - t0) * 1e3
                        if p == 0:
                            found += len(set(ids) & set(gt[i].tolist()))
                    if p:
                        passes.append(ms)
                passes.sort(key=np.median)
                ms = passes[1]
                c.execute(f"RESET {k}")
                log("flat", f"cohere-1m[:{ROWS}]/{mode}/halfvec", engine=engine, setting=setting, mode=mode,
                    recall=f"{found / (len(texts) * 10):.4f}", ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.percentile(ms, 95):.3f}",
                    pass_medians="/".join(f"{np.median(x):.2f}" for x in passes), index_mb=size, build_s=f"{built[engine]:.1f}", **spec)
    finally:
        c.execute(flip, (True, allidx))


def main():
    ds = Dataset("cohere-1m")
    base = ds.base[:ROWS]
    Q = np.asarray(ds.queries[:NQ], dtype=np.float32)
    c = connect()
    for mode in MODES:
        rng = np.random.default_rng(15)
        X, Y = transform(base, Q, mode, rng)
        spec = spectrum(X, rng)
        gt = truth(X, Y)
        print(f"{mode}: {spec}", flush=True)
        texts = ["[" + ",".join(f"{float(x):.6g}" for x in y) + "]" for y in Y]
        t0 = time.perf_counter()
        load(c, X)
        print(f"{mode}: loaded in {time.perf_counter() - t0:.0f} s", flush=True)
        del X
        try:
            built = build(c)
            run(c, mode, gt, texts, built, spec)
        finally:
            c.execute(f"DROP TABLE IF EXISTS {T}")


if __name__ == "__main__":
    main()
