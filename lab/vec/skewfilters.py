"""Skewed tenants and array tags in one table: calipers against HNSW and VectorChord.

  load:  python -I lab/vec/skewfilters.py load
  index: python -I lab/vec/skewfilters.py index calipers hnsw vchordrq support
  run:   python -I lab/vec/skewfilters.py run calipers hnsw vchordrq prefilter [--nq 100] [--only TEXT]

Cohere 1M as halfvec(768), cosine, in table `cohere_1m_s` (id, embedding, tenant, tags). Each row
gets, from a fixed seed (so the exact answers can be computed here):
  tenant  one of 2,000 tenants, tenant t with a share of rows proportional to t^-1.1: tenant 1 has
          about 17% of the rows, tenant 10 1.3%, tenant 100 0.1%, tenant 1,000 86
          rows. One large tenant among many small ones.
  tags    1 to 6 distinct tags (int4[]) of 500, tag t drawn with weight 1/t: tag 1 is on 41%
          of the rows, tag 10 on 5%, tag 100 on 0.5%.
Neither depends on the vector (as in VectorDBBench's filter cases).

Each filter is scored against the exact 10 nearest rows that pass it. The engines:
  calipers     one index: (embedding halfvec_cosine_ops, tenant, tags); the filters are index conditions.
  hnsw       pgvector HNSW (m 16, ef_construction 200), iterative scan (relaxed order); its index
             alone, so the executor drops the rows that fail the filter as the scan goes.
  vchordrq   VectorChord (2,000 lists), with its prefilter; its index alone.
  prefilter  a b-tree on tenant and a GIN index on tags find the rows, then a sort: exact. What the
             planner picks for a selective filter when the vector index is slow under it.
`support` builds the b-tree and the GIN index. A run hides the other engines' indexes by dropping
them in a transaction it rolls back, as lab/vec/pgbench.py does.
"""
import argparse, struct, sys, time

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log, recall

DSN = "host=localhost port=28900 user=bench dbname=postgres"
T = "cohere_1m_s"
TENANTS, TAGS, SEED = 2000, 500, 20261208

INDEXES = {
    "calipers": [f"CREATE INDEX {T}_calipers ON {T} USING calipers (embedding halfvec_cosine_ops, tenant, tags)"],
    "hnsw": [f"CREATE INDEX {T}_hnsw ON {T} USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)"],
    "vchordrq": [f"CREATE INDEX {T}_vchordrq ON {T} USING vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\n"
                 "[build.internal]\nlists = [2000]\nspherical_centroids = true\nbuild_threads = 4\n$$)"],
    "support": [f"CREATE INDEX {T}_tenant ON {T} (tenant)", f"CREATE INDEX {T}_tags ON {T} USING gin (tags)"],
}
# The indexes each engine reads; every other index of the table is hidden while it runs.
READS = {"calipers": [f"{T}_calipers"], "hnsw": [f"{T}_hnsw"], "vchordrq": [f"{T}_vchordrq"], "prefilter": [f"{T}_tenant", f"{T}_tags"]}

SETTINGS = {
    "calipers": [("exact", [])] + [(f"recall={r}", [f"SET calipers.recall = {r}"]) for r in (0.9, 0.95, 0.99)],
    "hnsw": [(f"ef_search={e},max_scan={m}", [f"SET hnsw.ef_search = {e}", "SET hnsw.iterative_scan = relaxed_order", f"SET hnsw.max_scan_tuples = {m}"])
             for e, m in ((40, 20000), (200, 20000), (200, 1000000))],
    "vchordrq": [(f"probes={p},prefilter", [f"SET vchordrq.probes = '{p}'", "SET vchordrq.epsilon = 1.9", "SET vchordrq.prefilter = on"]) for p in (20, 80, 320)],
    "prefilter": [("bitmap, then sort", ["SET enable_indexscan = off", "SET max_parallel_workers_per_gather = 0"])],
}

FILTERS = [
    ("tenant 1 (17%)", "tenant = 1"),
    ("tenant 10 (1.3%)", "tenant = 10"),
    ("tenant 100 (0.1%)", "tenant = 100"),
    ("tenant 1000 (86 rows)", "tenant = 1000"),
    ("tag 1 (41%)", "tags @> ARRAY[1]"),
    ("tag 10 (5%)", "tags @> ARRAY[10]"),
    ("tag 100 (0.5%)", "tags @> ARRAY[100]"),
    ("tags 2 and 5", "tags @> ARRAY[2, 5]"),
    ("any of tags 300-303", "tags && ARRAY[300, 301, 302, 303]"),
    ("tenant 10 and tag 1", "tenant = 10 AND tags @> ARRAY[1]"),
]


def columns(n):
    """Each row's tenant and tags, from SEED."""
    rng = np.random.default_rng(SEED)
    w = 1.0 / np.arange(1, TENANTS + 1) ** 1.1
    tenant = rng.choice(np.arange(1, TENANTS + 1), size=n, p=w / w.sum()).astype(np.int32)
    wt = 1.0 / np.arange(1, TAGS + 1)
    p = wt / wt.sum()
    count = rng.integers(1, 7, size=n)
    tags = [np.sort(rng.choice(np.arange(1, TAGS + 1), size=c, replace=False, p=p)).astype(np.int32) for c in count]
    return tenant, tags


def passes(where, tenant, tags):
    """The rows a filter of FILTERS keeps, as a boolean mask."""
    has = lambda t: np.fromiter((t in x for x in tags), dtype=bool, count=len(tags))
    return {
        "tenant = 1": tenant == 1, "tenant = 10": tenant == 10, "tenant = 100": tenant == 100, "tenant = 1000": tenant == 1000,
        "tags @> ARRAY[1]": has(1), "tags @> ARRAY[10]": has(10), "tags @> ARRAY[100]": has(100),
        "tags @> ARRAY[2, 5]": has(2) & has(5),
        "tags && ARRAY[300, 301, 302, 303]": np.fromiter((bool(set(x.tolist()) & {300, 301, 302, 303}) for x in tags), dtype=bool, count=len(tags)),
        "tenant = 10 AND tags @> ARRAY[1]": (tenant == 10) & has(1),
    }[where]


def truth(ds, Q, k=10):
    """The exact k nearest rows that pass each filter, for each query: kept in data/vec."""
    path = ROOT / ds.name / f"skew_gt_{len(Q)}.npz"
    if path.exists():
        return dict(np.load(path))
    tenant, tags = columns(ds.n)
    masks = {w: passes(w, tenant, tags) for _, w in FILTERS}
    best = {w: (np.full((len(Q), k), -np.inf), np.zeros((len(Q), k), dtype=np.int64)) for w in masks}
    q = Q.astype(np.float32)
    for s in range(0, ds.n, 100_000):
        sims = q @ np.asarray(ds.base[s : s + 100_000]).T  # unit vectors: cosine similarity
        for w, m in masks.items():
            sub = np.where(m[s : s + 100_000], sims, -np.inf)
            vals, ids = best[w]
            allv = np.concatenate([vals, sub], axis=1)
            alli = np.concatenate([ids, np.broadcast_to(np.arange(s, s + sub.shape[1]), sub.shape)], axis=1)
            top = np.argpartition(-allv, k - 1, axis=1)[:, :k]
            best[w] = (np.take_along_axis(allv, top, 1), np.take_along_axis(alli, top, 1))
    for w in masks:  # nearest first
        vals, ids = best[w]
        order = np.argsort(-vals, axis=1, kind="stable")
        best[w] = (np.take_along_axis(vals, order, 1), np.take_along_axis(ids, order, 1))
    out = {w: best[w][1] for w in masks} | {f"n:{w}": np.array(int(m.sum())) for w, m in masks.items()}
    np.savez(path, **out)
    return out


def elements(t):
    """An int4 array's elements in binary COPY: (4, value) each, big-endian."""
    e = np.empty((len(t), 2), dtype=">i4")
    e[:, 0], e[:, 1] = 4, t
    return e.tobytes()


def load(ds):
    tenant, tags = columns(ds.n)
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute(f"DROP TABLE IF EXISTS {T}")
        c.execute(f"CREATE TABLE {T} (id int, embedding halfvec({ds.d}), tenant int, tags int4[])")
        start = time.perf_counter()
        # Binary COPY: a field count, then (length, value) per field, big-endian. A halfvec is
        # (int16 dim, int16 0, float2[dim]); an int4[] is (ndim 1, no NULLs, element type 23, length,
        # lower bound 1), then (4, value) per element.
        head = struct.Struct(">hii")  # 4 fields; id's length and value
        with c.cursor().copy(f"COPY {T} (id, embedding, tenant, tags) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
            vec = struct.pack(">ihh", 4 + 2 * ds.d, ds.d, 0)
            for s in range(0, ds.n, 20_000):
                x = np.asarray(ds.base[s : s + 20_000]).astype(">f2")
                parts = []
                for i in range(len(x)):
                    r = s + i
                    t = tags[r]
                    parts += [head.pack(4, 4, r), vec, x[i].tobytes(), struct.pack(">ii", 4, int(tenant[r])),
                              struct.pack(">iiiiii", 20 + 8 * len(t), 1, 0, 23, len(t), 1),
                              elements(t)]
                copy.write(b"".join(parts))
            copy.write(b"\xff\xff")
        c.execute(f"VACUUM (ANALYZE) {T}")
        size = c.execute(f"SELECT pg_total_relation_size('{T}')").fetchone()[0]
        log("skew_load", ds.name + "/halfvec", rows=ds.n, seconds=f"{time.perf_counter() - start:.1f}", table_mb=size >> 20)


def index(ds, engines):
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("SET maintenance_work_mem = '3GB'")
        c.execute("SET max_parallel_maintenance_workers = 3")
        for e in engines:
            for sql in INDEXES[e]:
                name = sql.split()[2]
                if c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (name,)).fetchone():
                    continue
                start = time.perf_counter()
                c.execute(sql)
                size = c.execute(f"SELECT pg_relation_size('{name}')").fetchone()[0]
                log("skew_build", ds.name + "/halfvec", index=name, seconds=f"{time.perf_counter() - start:.1f}", index_mb=size >> 20)


def plan_of(c, sql, q):
    text = lambda v: v.decode() if isinstance(v, bytes) else v
    return "\n".join(text(r[0]) for r in c.execute("EXPLAIN " + sql, (q,)).fetchall())


def run(ds, engines, nq, only):
    Q = ds.queries[:nq]
    gt = truth(ds, Q)
    with psycopg.connect(DSN, autocommit=True) as c:
        register_vector(c)
        # (the benchmark database is SQL_ASCII: text comes back as bytes)
        names = [bytes(r[0]).decode() for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()]
        for e in engines:
            with c.transaction(force_rollback=True):
                for other in names:
                    if other not in READS[e]:
                        c.execute(f"DROP INDEX {other}")
                c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
                for name in READS[e]:
                    c.execute(f"SELECT {'calipers_prewarm' if e == 'calipers' else 'pg_prewarm'}('{name}'::regclass)")
                c.execute(f"SELECT pg_prewarm('{T}'::regclass)")
                c.execute("SET LOCAL enable_seqscan = off")
                c.execute("SET LOCAL statement_timeout = '20s'")
                for label, w in FILTERS:
                    if only and only not in label:
                        continue
                    sql = f"SELECT id FROM {T} WHERE {w} ORDER BY embedding <=> %s::halfvec LIMIT 10"
                    for setting, sets in SETTINGS[e]:
                        with c.transaction(force_rollback=True):  # (a savepoint: the SET LOCALs end with it)
                            for s in sets:
                                c.execute(s.replace("SET ", "SET LOCAL ", 1))
                            plan = plan_of(c, sql, Q[0])
                            if not any(n in plan for n in READS[e]):
                                raise SystemExit(f"{e} under {w}: the plan reads none of {READS[e]}:\n{plan}")
                            cur = c.cursor(binary=True)
                            # (every engine gets the same queries and passes; until 2026-12-24 prefilter got 20 queries,
                            # one pass and no untimed one. A pass past 30 s still ends the setting, below.)
                            n = nq
                            passes_, timeouts = [], 0
                            for timed in (False, True, True, True):
                                ids, ms = [], np.empty(n)
                                for i in range(n):
                                    # (each query in a savepoint, so that a timeout ends only it; the
                                    # savepoint's own round trips are not timed)
                                    try:
                                        with c.transaction():
                                            t = time.perf_counter()
                                            rows = cur.execute(sql, (Q[i],), prepare=True).fetchall()
                                            ms[i] = (time.perf_counter() - t) * 1e3
                                    except psycopg.errors.QueryCanceled:
                                        rows, timeouts = [], timeouts + 1
                                        ms[i] = (time.perf_counter() - t) * 1e3
                                    ids.append([r[0] for r in rows])
                                if timed:
                                    passes_.append(ms)
                                if timeouts or ms.sum() > 30e3:  # a slow setting: one pass is enough
                                    if not timed:
                                        passes_.append(ms)
                                    break
                            passes_.sort(key=np.median)
                            ms = passes_[len(passes_) // 2]
                            log("skew_run", ds.name + "/halfvec", engine=e, setting=setting, filter=label, rows_kept=int(gt[f"n:{w}"]),
                                recall=f"{recall(ids, gt[w][:n]):.4f}", ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}",
                                short=sum(len(x) < 10 for x in ids), timeouts=timeouts, nq=n,
                                pass_medians="/".join(f"{np.median(p):.2f}" for p in passes_))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load", "index", "run", "truth"])
    ap.add_argument("engines", nargs="*")
    ap.add_argument("--nq", type=int, default=100)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    ds = Dataset("cohere-1m")
    if a.what == "load":
        load(ds)
    elif a.what == "index":
        index(ds, a.engines)
    elif a.what == "truth":
        gt = truth(ds, ds.queries[: a.nq])
        for _, w in FILTERS:
            print(f"{int(gt[f'n:{w}']):>8}  {w}")
    else:
        run(ds, a.engines, a.nq, a.only)


if __name__ == "__main__":
    main()
