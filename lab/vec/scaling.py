"""How a query's time at a fixed recall grows with the row count: calipers against pgvector's HNSW, both in memory
(round 14, objection 4: "past 10M a graph wins").

calipers is an IVF index: as rows grow it has more lists, and a search at a fixed recall reads more of them. A graph's
search grows more slowly with the rows (about with their logarithm) when the graph is in memory. On this machine the
10M HNSW did not fit in memory, so the 1M to 10M comparison in REPORT is not of like with like. This script measures
both in memory at 125,000, 250,000, 500,000 and 1,000,000 rows of Cohere 1M (halfvec(768), in the row). It logs each
setting's recall and time; the fit of time against rows at a fixed recall is made from the logged rows (JOURNAL P103).

For each size below 1M, a table `sc_<rows>` holds the first rows of `cohere_1m_s` (skewfilters.py made it; its HNSW,
m 16 and ef_construction 200, and its calipers index serve the 1M point), with the same column storage, and gets an HNSW
index (m 16, ef_construction 200) and a calipers index (defaults); the build times are logged. For each engine the other
indexes of the table are marked invalid (as contend.py does), the table and the index are prewarmed, and the plan is
checked. One client; for each setting, 200 queries once untimed and three timed passes, the middle pass logged (median
and p95). Recall is against the exact 10 nearest of the table's rows (numpy, cosine, on the float32 data). Settings:
HNSW ef_search 20 to 640; calipers.recall 0.85 to 0.995. A table below 1M is dropped after its run.

    VECBENCH_PG=/root/vecbench/pg-fold python -I lab/vec/scaling.py   (the server running on port 28900)
"""
import os, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
BASE = "cohere_1m_s"
SIZES = [int(x) for x in os.environ.get("SIZES", "125000,250000,500000,1000000").split(",")]
NQ = 200
SETTINGS = {
    "hnsw": [f"hnsw.ef_search={e}" for e in (20, 40, 80, 160, 320, 640)],
    "calipers": [f"calipers.recall={r}" for r in (0.85, 0.9, 0.95, 0.97, 0.98, 0.99, 0.995)],
}


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII)


def connect():
    c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None)
    c.execute("SET client_encoding = 'UTF8'")
    c.execute("SET max_parallel_workers_per_gather = 0")
    return c


def truth(ds, n, Q):
    """The exact 10 nearest of the first n rows, by cosine, for each query."""
    if n == ds.n:
        return np.asarray(ds.gt)[:, :10]
    out = np.empty((len(Q), 10), dtype=np.int64)
    qn = Q / np.linalg.norm(Q, axis=1, keepdims=True)
    best = [None] * len(Q)
    for lo in range(0, n, 100_000):
        B = np.array(ds.base[lo:min(lo + 100_000, n)], dtype=np.float32)
        B /= np.linalg.norm(B, axis=1, keepdims=True)
        s = qn @ B.T
        for i in range(len(Q)):
            top = np.argpartition(-s[i], 10)[:10]
            cand = list(zip(s[i][top], top + lo))
            best[i] = sorted((best[i] or []) + cand, key=lambda t: -t[0])[:10]
    for i in range(len(Q)):
        out[i] = [int(j) for _, j in best[i]]
    return out


def make(c, n):
    t = f"sc_{n}"
    c.execute(f"DROP TABLE IF EXISTS {t}")
    c.execute(f"CREATE TABLE {t} (LIKE {BASE} INCLUDING STORAGE)")
    c.execute(f"INSERT INTO {t} SELECT * FROM {BASE} WHERE id < %s ORDER BY id", (n,))
    c.execute(f"VACUUM ANALYZE {t}")
    c.execute("SET maintenance_work_mem = '2GB'")
    c.execute("SET max_parallel_maintenance_workers = 3")
    times = {}
    for engine, sql in (("hnsw", f"CREATE INDEX {t}_hnsw ON {t} USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)"),
                        ("calipers", f"CREATE INDEX {t}_calipers ON {t} USING calipers (embedding halfvec_cosine_ops)")):
        t0 = time.perf_counter()
        c.execute(sql)
        times[engine] = time.perf_counter() - t0
        print(f"{t}: {engine} built in {times[engine]:.1f} s", flush=True)
    c.execute("RESET maintenance_work_mem")
    c.execute("RESET max_parallel_maintenance_workers")
    return t, times


def indexes(c, t):
    rows = c.execute("SELECT x.relname, a.amname, pg_relation_size(x.oid) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                     "JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid = %s::regclass", (t,)).fetchall()
    return {text(am): (text(name), size) for name, am, size in rows}, [text(r[0]) for r in rows]


def run(c, t, n, gt, texts, build):
    idx, allidx = indexes(c, t)
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    sql = f"SELECT id FROM {t} ORDER BY embedding <=> %s::halfvec LIMIT 10"
    c.execute(f"SELECT pg_prewarm('{t}', 'read')")
    try:
        for engine, settings in SETTINGS.items():
            own, size = idx[engine]
            c.execute(flip, (True, allidx))
            c.execute(flip, (False, [x for x in allidx if x != own]))
            if engine == "calipers":
                c.execute("SELECT calipers_prewarm(%s::regclass::oid)", (own,))  # (index_mb is then its pages; the codes are in its cache file)
            else:
                c.execute("SELECT pg_prewarm(%s::regclass)", (own,))
            for setting in settings:
                k, v = setting.split("=")
                c.execute(f"SET {k} = {v}")
                c.execute("SET enable_seqscan = off")
                plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + sql, (texts[0],)).fetchall())
                assert own in plan, plan
                found, passes = 0, []
                for p in range(4):
                    ms = np.empty(NQ)
                    for i in range(NQ):
                        t0 = time.perf_counter()
                        ids = [r[0] for r in c.execute(sql, (texts[i],)).fetchall()]
                        ms[i] = (time.perf_counter() - t0) * 1e3
                        if p == 0:
                            found += len(set(ids) & set(gt[i].tolist()))
                    if p:
                        passes.append(ms)
                passes.sort(key=np.median)
                ms = passes[1]
                c.execute("RESET ALL")
                c.execute("SET client_encoding = 'UTF8'")
                c.execute("SET max_parallel_workers_per_gather = 0")
                log("scaling", f"cohere-1m[:{n}]/halfvec", engine=engine, setting=setting, rows=n, recall=f"{found / (NQ * 10):.4f}",
                    ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.percentile(ms, 95):.3f}",
                    pass_medians="/".join(f"{np.median(x):.2f}" for x in passes), index_mb=f"{size / 2**20:.0f}",
                    build_s=f"{build.get(engine, float('nan')):.1f}" if build else "-")
    finally:
        c.execute("RESET ALL")
        c.execute(flip, (True, allidx))


def main():
    ds = Dataset("cohere-1m")
    Q = np.asarray(ds.queries[:NQ], dtype=np.float32)
    texts = ["[" + ",".join(f"{x:.6g}" for x in q) + "]" for q in Q]
    c = connect()
    for n in SIZES:
        gt = truth(ds, n, Q)
        if n == ds.n:
            run(c, BASE, n, gt, texts, None)
            continue
        t, build = make(c, n)
        try:
            run(c, t, n, gt, texts, build)
        finally:
            if not os.environ.get("KEEP"):
                c.execute(f"DROP TABLE IF EXISTS {t}")


if __name__ == "__main__":
    main()
