"""Near-duplicates at 768 dimensions (round 13, objection 3): rows that are copies of one another up to a little noise.

Real corpora hold them: the same paragraph in many documents, a page and its print version, chunks that overlap. A
query near such a group has a true top 10 of rows almost the same distance away, and which 10 they are is decided by
tiny differences. The objection: an index that ranks by codes, then checks distances, either loses the order of rows
that close, or its recall target, measured on the build's rows, does not hold near them.

Rows: the first BASE rows of Cohere 1M (vector(768)), then GROUPS of them, picked at random, each given COPIES
copies: the row plus Gaussian noise of NOISE times its length over sqrt(768) (cosine distance between copies about
NOISE^2 / 2: 5e-5 at 0.01). Queries:
  random  the first NQ queries of the dataset;
  group   NQ rows of the groups, each plus noise of QNOISE: their true top 10 are 10 of the group's COPIES + 1 rows.
Truth: a sequential scan's top 10 in the same database (pgvector's own arithmetic), with its distances. For each
engine and setting, per query set: recall by row (the true 10 found), recall within ties (a found row counts when its
distance is at most 1e-6 past the true 10th's: float4 rounding of a 768-term sum is of that order, so rows that
close are equally good answers), the queries whose 10 differ
from the truth at all, and the median time (one client, after a warm pass). calipers at calipers.recall = 1 must return
exactly the sequential scan's rows.

One index at a time: calipers (default options), then HNSW (m 16, ef_construction 200, as the scorecard). The other is
dropped, so each plan is checked to use the index under test. The table is dropped at the end.

    VECBENCH_PG=/root/vecbench/pg-sb python -I lab/vec/neardup.py   (the server running on port 28900)
"""
import os, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
BASE = int(os.environ.get("BASE", "100000"))
GROUPS = int(os.environ.get("GROUPS", "2000"))
COPIES = int(os.environ.get("COPIES", "19"))
NOISE = float(os.environ.get("NOISE", "0.01"))
QNOISE = float(os.environ.get("QNOISE", "0.05"))
NQ = int(os.environ.get("NQ", "200"))
T = "nd"
TIE = 1e-6
SQL = f"SELECT id, embedding <=> %(q)s::vector FROM {T} ORDER BY embedding <=> %(q)s::vector LIMIT 10"
ENGINES = [
    ("calipers", f"CREATE INDEX nd_calipers ON {T} USING calipers (embedding vector_cosine_ops)",
     [("exact", ["SET calipers.probes = 0", "SET calipers.recall = 1"])]
     + [(f"recall={r}", ["SET calipers.probes = 0", f"SET calipers.recall = {r}"]) for r in ("0.9", "0.95", "0.99")]),
    ("hnsw", f"CREATE INDEX nd_hnsw ON {T} USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 200)",
     [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}"]) for e in (40, 100, 200, 400)]),
]


def text(v):
    return v.decode() if isinstance(v, bytes) else v


def session(c):
    for s in ("SET client_encoding = 'UTF8'", "SET max_parallel_workers_per_gather = 0", "SET maintenance_work_mem = '2GB'",
              "SET max_parallel_maintenance_workers = 3"):
        c.execute(s)


def connect():
    c = psycopg.connect(DSN, autocommit=True)
    session(c)
    return c


def vec(x):
    return "[" + ",".join(f"{v:.7g}" for v in x) + "]"


def load(c, rows):
    """Binary COPY of (id int4, embedding vector(d))."""
    n, d = rows.shape
    c.execute(f"DROP TABLE IF EXISTS {T}")
    c.execute(f"CREATE TABLE {T} (id int, embedding vector({d}))")
    row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f4", d)])
    with c.cursor().copy(f"COPY {T} (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        for s in range(0, n, 20_000):
            x = rows[s:s + 20_000]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 4 * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")
    c.execute(f"ANALYZE {T}")


def score(found, truth):
    """(recall by row, recall within ties, queries whose 10 differ) over a query set."""
    by_row = within = differ = 0
    for f, (ids, dists) in zip(found, truth):
        tid = set(ids)
        by_row += len(tid & {i for i, _ in f})
        edge = dists[-1] + TIE
        within += min(10, sum(1 for i, dd in f if i in tid or dd <= edge))
        differ += [i for i, _ in f] != ids
    n = len(truth)
    return by_row / (10 * n), within / (10 * n), differ


def main():
    ds = Dataset("cohere-1m")
    rng = np.random.default_rng(13)
    d = ds.d
    base = np.asarray(ds.base[:BASE], dtype=np.float32)
    picked = rng.choice(BASE, GROUPS, replace=False)
    norms = np.linalg.norm(base[picked], axis=1, keepdims=True)
    copies = np.repeat(base[picked], COPIES, axis=0)
    copies += rng.standard_normal(copies.shape).astype(np.float32) * (NOISE * np.repeat(norms, COPIES, axis=0) / np.sqrt(d))
    rows = np.concatenate([base, copies])
    group_of = rng.choice(GROUPS, NQ, replace=False)
    gq = base[picked[group_of]] + rng.standard_normal((NQ, d)).astype(np.float32) * (QNOISE * norms[group_of] / np.sqrt(d))
    sets = {"random": [vec(q) for q in ds.queries[:NQ]], "group": [vec(q) for q in gq]}
    c = connect()
    t = time.time()
    load(c, rows)
    print(f"{T}: {len(rows)} rows ({BASE} + {GROUPS} groups of {COPIES} copies, noise {NOISE}); loaded in {time.time() - t:.0f} s", flush=True)
    c.execute("SET enable_indexscan = off")
    c.execute("SET enable_bitmapscan = off")
    truth = {}
    for name, qs in sets.items():
        truth[name] = []
        for q in qs:
            r = c.execute(SQL, {"q": q}).fetchall()
            truth[name].append(([i for i, _ in r], [dd for _, dd in r]))
    c.execute("RESET enable_indexscan")
    c.execute("RESET enable_bitmapscan")
    gaps = [ds_[-1] - ds_[0] for _, ds_ in truth["group"]]
    print(f"truth: group queries' 1st to 10th distance spread, median {np.median(gaps):.2e}", flush=True)
    try:
        for engine, ddl, settings in ENGINES:
            t = time.time()
            c.execute(ddl)
            build_s = time.time() - t
            index = ddl.split()[2]
            size = c.execute("SELECT pg_relation_size(%s)", (index,)).fetchone()[0]
            print(f"{engine}: built in {build_s:.1f} s, {size / 2**20:.0f} MiB of pages", flush=True)
            for label, sets_sql in settings:
                for s in sets_sql:
                    c.execute(s)
                plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + SQL, {"q": sets["random"][0]}).fetchall())
                assert index in plan, plan
                for name, qs in sets.items():
                    for q in qs:  # warm
                        c.execute(SQL, {"q": q}).fetchall()
                    found, ms = [], []
                    for q in qs:
                        t0 = time.perf_counter()
                        found.append(c.execute(SQL, {"q": q}).fetchall())
                        ms.append((time.perf_counter() - t0) * 1e3)
                    by_row, within, differ = score(found, truth[name])
                    log("neardup", "cohere-1m", engine=engine, setting=label, queries=name, rows=len(rows), groups=GROUPS,
                        copies=COPIES, noise=NOISE, qnoise=QNOISE, nq=len(qs), recall=f"{by_row:.4f}", recall_ties=f"{within:.4f}",
                        differ=differ, ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.percentile(ms, 95):.3f}",
                        build_s=f"{build_s:.1f}", index_mib=f"{size / 2**20:.0f}")
                c.execute("RESET ALL")
                session(c)
            c.execute(f"DROP INDEX {index}")
    finally:
        c.execute(f"DROP TABLE IF EXISTS {T}")


if __name__ == "__main__":
    main()
