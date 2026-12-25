"""Filters that depend on the vector, and a filter on a column the index does not hold.

skewfilters.py's tenants and tags are drawn independently of the vectors, as in VectorDBBench. Real
filters often are not: a product's category goes with what its description says. Here each row of
Cohere 1M gets
  topic  the nearest of TOPICS k-means centres (k-means on a sample, from SEED): a filter on it
         keeps rows of one region of the space;
  price  numeric, uniform in [0, 100) from SEED, independent of the vector. pg_calipers cannot hold a
         numeric filter column, so its index leaves this filter to the executor (and HNSW's and
         VectorChord's leave every filter to it, or to a prefilter).
Filters, per query (the 10 nearest rows that pass, scored against the exact ones):
  same topic    topic = the query's nearest centre: the kept rows are near the query.
  far topic     topic = the query's FARth nearest centre: the kept rows are far from it, so its
                nearest kept rows are not among its nearest rows at all.
  price < 10    10% of the rows, in no vector index (the prefilter engine has a b-tree on it; VectorChord
                checks it inside its scan with its prefilter on, calipers and HNSW leave it to the executor).
  price < 1     1%, likewise.
  same topic and price < 10, far topic and price < 10.
Engines, each through its own index alone (as skewfilters.py):
  calipers     (embedding halfvec_cosine_ops, topic): topic answered in the index, price by the executor.
  hnsw       m 16, ef_construction 200, iterative scan (relaxed order).
  vchordrq   2,000 lists, prefilter on.
  prefilter  a b-tree on topic and one on price, then a sort: exact.

  load:  python -I lab/vec/corrfilters.py load      (from skewfilters.py's table cohere_1m_s)
  index: python -I lab/vec/corrfilters.py index calipers hnsw vchordrq support
  run:   python -I lab/vec/corrfilters.py run calipers hnsw vchordrq prefilter [--nq 100]
  each:  python -I lab/vec/corrfilters.py each calipers hnsw vchordrq prefilter   (build, run, drop: one index at a time)
  --generic: the price limit becomes a parameter (price < $n) and each setting runs with
         plan_cache_mode = force_generic_plan, as drivers that prepare statements (asyncpg; JDBC
         after 5 runs) get: the plan then estimates the share of rows that pass without the limit.
         Logged with ",generic" after the setting. --generic auto: the same prepared statements under
         the default plan_cache_mode (auto), which makes a generic plan after five runs and keeps it
         if it costs no more than the custom ones; logged with ",generic-auto".
"""
import argparse, sys, time
import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log, recall
import skewfilters as S

DSN = S.DSN
T = "cohere_1m_c"
TOPICS, FAR, SEED = 100, 50, 20261209

INDEXES = {
    "calipers": [f"CREATE INDEX {T}_calipers ON {T} USING calipers (embedding halfvec_cosine_ops, topic)"],
    "hnsw": [f"CREATE INDEX {T}_hnsw ON {T} USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)"],
    "vchordrq": [f"CREATE INDEX {T}_vchordrq ON {T} USING vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\n"
                 "[build.internal]\nlists = [2000]\nspherical_centroids = true\nbuild_threads = 4\n$$)"],
    "support": [f"CREATE INDEX {T}_topic ON {T} (topic)", f"CREATE INDEX {T}_price ON {T} (price)"],
}
READS = {"calipers": [f"{T}_calipers"], "hnsw": [f"{T}_hnsw"], "vchordrq": [f"{T}_vchordrq"], "prefilter": [f"{T}_topic", f"{T}_price"]}
SETTINGS = dict(S.SETTINGS, prefilter=[("bitmap, then sort", ["SET enable_indexscan = off", "SET max_parallel_workers_per_gather = 0"])])
# label -> (SQL condition with a %s for the query's topic where it has one, which topic: "same", "far" or None)
FILTERS = [
    ("same topic", "topic = %s", "same"),
    ("far topic", "topic = %s", "far"),
    ("price < 10 (10%, in no vector index)", "price < 10", None),
    ("price < 1 (1%, in no vector index)", "price < 1", None),
    ("same topic and price < 10", "topic = %s AND price < 10", "same"),
    ("far topic and price < 10", "topic = %s AND price < 10", "far"),
]


def unit(x):
    x = np.asarray(x, dtype=np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def half(x):
    """Unit vectors as the halfvec column and the ::halfvec query hold them (rounded to f16), so
    that the truth is the exact answer of the table as stored."""
    return unit(np.asarray(x).astype(np.float16).astype(np.float32))


def model(ds):
    """The centres (k-means on 100,000 rows from SEED, 20 rounds), every row's topic and price, and
    each query's same and far topic: kept in data/vec."""
    path = ROOT / ds.name / f"corr_{TOPICS}.npz"
    if path.exists():
        return dict(np.load(path))
    rng = np.random.default_rng(SEED)
    sample = unit(ds.base[np.sort(rng.choice(ds.n, 100_000, replace=False))])
    c = sample[rng.choice(len(sample), TOPICS, replace=False)]
    for _ in range(20):
        lab = np.argmax(sample @ c.T, axis=1)
        for t in range(TOPICS):
            m = lab == t
            if m.any():
                c[t] = sample[m].mean(0)
        c = unit(c)
    topic = np.concatenate([np.argmax(unit(ds.base[a:a + 100_000]) @ c.T, axis=1) for a in range(0, ds.n, 100_000)]).astype(np.int32)
    price = np.round(rng.uniform(0, 100, ds.n), 2)
    order = np.argsort(-(unit(ds.queries) @ c.T), axis=1)
    out = dict(centres=c, topic=topic, price=price, same=order[:, 0].astype(np.int32), far=order[:, FAR - 1].astype(np.int32))
    np.savez(path, **out)
    return out


def truth(ds, m, nq, k=10):
    """For each filter and query, the exact k nearest rows that pass."""
    path = ROOT / ds.name / f"corr_gt16_{nq}.npz"
    if path.exists():
        return dict(np.load(path))
    q = half(ds.queries[:nq])
    best = {label: (np.full((nq, k), -np.inf), np.zeros((nq, k), dtype=np.int64)) for label, _, _ in FILTERS}
    kept = {label: np.zeros(nq, dtype=np.int64) for label, _, _ in FILTERS}
    for s in range(0, ds.n, 100_000):
        sims = q @ half(ds.base[s:s + 100_000]).T  # unit vectors: cosine similarity
        topic, price = m["topic"][s:s + 100_000], m["price"][s:s + 100_000]
        for label, cond, which in FILTERS:
            mask = np.ones((nq, len(topic)), dtype=bool)
            if which:
                mask &= topic[None, :] == m[which][:nq, None]
            if "price < 10" in cond:
                mask &= (price < 10)[None, :]
            if "price < 1" in cond and "price < 10" not in cond:
                mask &= (price < 1)[None, :]
            kept[label] += mask.sum(1)
            sub = np.where(mask, sims, -np.inf)
            vals, ids = best[label]
            allv = np.concatenate([vals, sub], axis=1)
            alli = np.concatenate([ids, np.broadcast_to(np.arange(s, s + sub.shape[1]), sub.shape)], axis=1)
            top = np.argpartition(-allv, k - 1, axis=1)[:, :k]
            best[label] = (np.take_along_axis(allv, top, 1), np.take_along_axis(alli, top, 1))
    out = {}
    for label in best:
        vals, ids = best[label]
        o = np.argsort(-vals, axis=1, kind="stable")
        out[label] = np.take_along_axis(ids, o, 1)
        out[f"n:{label}"] = kept[label]
    np.savez(path, **out)
    return out


def load(ds):
    m = model(ds)
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS corr_cols")
        c.execute("CREATE TABLE corr_cols (id int PRIMARY KEY, topic int, price numeric(5, 2))")
        with c.cursor().copy("COPY corr_cols (id, topic, price) FROM STDIN") as cp:
            for i in range(ds.n):
                cp.write_row((i, int(m["topic"][i]), f"{m['price'][i]:.2f}"))
        c.execute(f"DROP TABLE IF EXISTS {T}")
        t = time.perf_counter()
        # (no ORDER BY: on this disk a sort would spill about as many bytes as the table)
        c.execute(f"CREATE TABLE {T} AS SELECT s.id, s.embedding, k.topic, k.price FROM {S.T} s JOIN corr_cols k USING (id)")
        c.execute("DROP TABLE corr_cols")
        c.execute(f"VACUUM (ANALYZE) {T}")
        size = c.execute(f"SELECT pg_total_relation_size('{T}')").fetchone()[0]
        sizes = np.bincount(m["topic"], minlength=TOPICS)
        log("corr_load", ds.name + "/halfvec", rows=ds.n, topics=TOPICS, topic_rows_min=int(sizes.min()), topic_rows_median=int(np.median(sizes)),
            topic_rows_max=int(sizes.max()), seconds=f"{time.perf_counter() - t:.1f}", table_mb=size >> 20)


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
                log("corr_build", ds.name + "/halfvec", index=name, seconds=f"{time.perf_counter() - start:.1f}", index_mb=size >> 20)


def run(ds, engines, nq, only, generic=None):
    m = model(ds)
    Q = ds.queries[:nq]
    gt = truth(ds, m, nq)
    with psycopg.connect(DSN, autocommit=True) as c:
        register_vector(c)
        names = [bytes(r[0]).decode() if isinstance(r[0], bytes) else r[0]
                 for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()]
        for e in engines:
            with c.transaction(force_rollback=True):
                for other in names:
                    if other not in READS[e]:
                        c.execute(f"DROP INDEX {other}")
                c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
                # the table into the page cache first (not shared_buffers, where it would push the
                # index out), then the index: into shared_buffers, or calipers's cache file into the
                # page cache
                c.execute(f"SELECT pg_prewarm('{T}'::regclass, 'read')")
                for name in READS[e]:
                    c.execute(f"SELECT {'calipers_prewarm' if e == 'calipers' else 'pg_prewarm'}('{name}'::regclass)")
                c.execute("SET LOCAL enable_seqscan = off")
                c.execute("SET LOCAL statement_timeout = '20s'")
                for label, cond, which in FILTERS:
                    if only and only not in label:
                        continue
                    lim = 10 if "price < 10" in cond else 1 if "price < 1" in cond else None
                    if generic and lim is None:
                        continue
                    if generic:
                        cond = cond.replace(f"price < {lim}", "price < %s::numeric")
                    sql = f"SELECT id FROM {T} WHERE {cond} ORDER BY embedding <=> %s::halfvec LIMIT 10"
                    extra = (lim,) if generic else ()
                    args = (lambda i: (int(m[which][i]), *extra, Q[i])) if which else (lambda i: (*extra, Q[i]))
                    for setting, sets in SETTINGS[e]:
                        with c.transaction(force_rollback=True):
                            for s in sets:
                                c.execute(s.replace("SET ", "SET LOCAL ", 1))
                            if generic == "force":
                                c.execute("SET LOCAL plan_cache_mode = force_generic_plan")
                            plan = "\n".join((r[0].decode() if isinstance(r[0], bytes) else r[0]) for r in c.execute("EXPLAIN " + sql, args(0)).fetchall())
                            if not any(n in plan for n in READS[e]):
                                raise SystemExit(f"{e} under {cond}: the plan reads none of {READS[e]}:\n{plan}")
                            cur = c.cursor(binary=True)
                            slow = e == "prefilter"
                            n = min(nq, 20) if slow else nq
                            passes, timeouts = [], 0
                            for timed in ([False, True] if slow else [False, True, True, True]):
                                ids, ms = [], np.empty(n)
                                for i in range(n):
                                    try:
                                        with c.transaction():
                                            t = time.perf_counter()
                                            rows = cur.execute(sql, args(i), prepare=True).fetchall()
                                            ms[i] = (time.perf_counter() - t) * 1e3
                                    except psycopg.errors.QueryCanceled:
                                        rows, timeouts = [], timeouts + 1
                                        ms[i] = (time.perf_counter() - t) * 1e3
                                    ids.append([r[0] for r in rows])
                                if timed:
                                    passes.append(ms)
                                if timeouts or ms.sum() > 30e3:
                                    if not timed:
                                        passes.append(ms)
                                    break
                            passes.sort(key=np.median)
                            ms = passes[len(passes) // 2]
                            log("corr_run", ds.name + "/halfvec", engine=e, setting=setting + {None: "", "force": ",generic", "auto": ",generic-auto"}[generic], filter=label,
                                rows_kept_median=int(np.median(gt[f"n:{label}"][:n])), rows_kept_min=int(gt[f"n:{label}"][:n].min()),
                                recall=f"{recall(ids, gt[label][:n]):.4f}", ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}",
                                short=sum(len(x) < 10 for x in ids), timeouts=timeouts, nq=n,
                                pass_medians="/".join(f"{np.median(p):.2f}" for p in passes))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["load", "index", "run", "truth", "each"])
    ap.add_argument("engines", nargs="*")
    ap.add_argument("--nq", type=int, default=100)
    ap.add_argument("--only", default="")
    ap.add_argument("--generic", nargs="?", const="force", choices=["force", "auto"])
    a = ap.parse_args()
    ds = Dataset("cohere-1m")
    if a.what == "load":
        load(ds)
    elif a.what == "index":
        index(ds, a.engines)
    elif a.what == "truth":
        gt = truth(ds, model(ds), a.nq)
        for label, _, _ in FILTERS:
            print(f"{int(np.median(gt[f'n:{label}'])):>8}  {label}")
    elif a.what == "each":
        # one engine's index at a time (the disk need not hold all three): build, run, drop
        index(ds, ["support"])
        for e in a.engines:
            if e != "prefilter":
                index(ds, [e])
            run(ds, [e], a.nq, a.only, a.generic)
            if e != "prefilter":
                with psycopg.connect(DSN, autocommit=True) as c:
                    c.execute(f"DROP INDEX {T}_{e}")
    else:
        run(ds, a.engines, a.nq, a.only, a.generic)


if __name__ == "__main__":
    main()
