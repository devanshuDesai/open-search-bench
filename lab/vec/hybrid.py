"""Hybrid search with its keyword half timed (round 16, objection 7: "you never timed the keyword half of hybrid
search"): Postgres (full-text search with a GIN index, and proven for the vectors, in one SQL statement) against
Weaviate's own hybrid search, on the same text and the same Cohere 1M vectors.

Text. The Cohere rows carry no text, and this machine has no corpus with judged queries. So each row gets a synthetic
text: words drawn by their English frequency (wordfreq's 50,000 most common alphabetic words), a length drawn from a
lognormal with median 60 words (8 to 400). Queries: 2 or 3 different words drawn by frequency from ranks 100 to 20,000
(the first 100 are mostly stop words). The words have no tie to the vectors, so the fused lists measure cost, not
relevance. Each word's document frequency is counted as the text is made, and each row logs the median, over the
queries, of the sum of their words' document frequencies (the rows an OR query matches before ranking).

Postgres (pg-fold, port 28900): table cohere_1m_text (id int primary key, body text, tsv tsvector generated from
body with the 'english' configuration) and a GIN index on tsv (fastupdate off). Modes:
  kw_or, kw_and   rows whose tsv matches any word (OR) or every word (AND), ranked by ts_rank_cd, top 10
  hy_or, hy_and   Supabase's hybrid_search form in one statement: the keyword top 20 and the top 20 by cosine distance
                  from cohere_1m's proven index (proven.probes = PROBES), fused by reciprocal rank (k 60), top 10
Weaviate (inside lab/vec/loonly.sh): collection Hybrid1m (rid int, body text tokenized by word, the vectors as
given, Weaviate's HNSW defaults, ef EF set on the collection). Modes: kw_or / kw_and by BM25 (operator Or / And),
hy_or / hy_and by Weaviate's hybrid search with fusion RANKED (reciprocal rank) at alpha 0.5, through the gRPC stub
as weaviatebench.py does (each request built before the clock starts; the server's own time over the timed passes logged as srv_ms).

Each mode: the queries once untimed, then three timed passes from one client; the row gives the middle pass's
median and p95 and the three medians. Then CLIENTS clients at once (queries a second; with Weaviate, its CPU a query).
The keyword scores differ (ts_rank_cd against BM25) and Postgres stems words where Weaviate's word tokenizer does
not, so the two engines' keyword answers differ; the row gives the mean number of rows each mode returned.

  python -I lab/vec/hybrid.py pg-load | pg-run | pg-drop      [--nq 500] [--clients 8] [--probes 256]
  python -I lab/vec/hybrid.py wv-load | wv-run                [--nq 500] [--clients 8] [--ef 64]
  HYBRID_N=20000 ...: a smoke test on the first 20,000 rows (table cohere_1m_text_smoke, collection Hybrid1mSmoke)
"""
import argparse, multiprocessing, os, sys, time, uuid

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import Dataset, log

DS = "cohere-1m"
N = int(os.environ.get("HYBRID_N", "0"))  # a smoke test: the first N rows only, in a table and collection of their own
TABLE, VTABLE, COLLECTION = "cohere_1m_text" + ("_smoke" if N else ""), "cohere_1m", "Hybrid1m" + ("Smoke" if N else "")
VOCAB, CHUNK = 50_000, 100_000


def vocab():
    import wordfreq
    words = [w for w in wordfreq.top_n_list("en", 2 * VOCAB) if w.isascii() and w.isalpha()][:VOCAB]
    f = np.array([wordfreq.word_frequency(w, "en") for w in words])
    return np.array(words, dtype=object), f / f.sum()


def texts(n, words, p):
    """Yields (first id, list of texts) a chunk at a time, the same every run; and counts document frequencies."""
    rng = np.random.default_rng(20261214)
    df = np.zeros(len(words), dtype=np.int64)
    for lo in range(0, n, CHUNK):
        m = min(CHUNK, n - lo)
        lens = np.clip(rng.lognormal(np.log(60), 0.5, m).astype(np.int64), 8, 400)
        picks = rng.choice(len(words), int(lens.sum()), p=p)
        cuts = np.concatenate([[0], np.cumsum(lens)])
        out = []
        for i in range(m):
            w = picks[cuts[i]:cuts[i + 1]]
            df[np.unique(w)] += 1
            out.append(" ".join(words[w]))
        yield lo, out
    texts.df = df


def queries(nq, words, p):
    rng = np.random.default_rng(7)
    lo, hi = 100, 20_000
    q = p[lo:hi] / p[lo:hi].sum()
    return [list(words[lo + rng.choice(hi - lo, 2 + (j % 2), replace=False, p=q)]) for j in range(nq)]


def df_median(qs, words, df):
    at = {w: i for i, w in enumerate(words)}
    return int(np.median([sum(df[at[w]] for w in q) for q in qs]))


def timed(run, reqs, reset=None):
    """One client: the requests once untimed, then three timed passes; (middle pass ms, the three medians)."""
    for r in reqs:
        run(r)
    if reset:
        reset()
    passes = []
    for _ in range(3):
        ms = []
        for r in reqs:
            t = time.perf_counter()
            run(r)
            ms.append((time.perf_counter() - t) * 1e3)
        passes.append(np.array(ms))
    passes.sort(key=np.median)
    return passes[1], [float(np.median(x)) for x in passes]


# --- Postgres ---------------------------------------------------------------------------------------------------

KW = "SELECT id FROM {t}, to_tsquery('english', %s) q WHERE tsv @@ q ORDER BY ts_rank_cd(tsv, q) DESC LIMIT 10"
HY = """WITH full_text AS (
  SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS rank_ix
  FROM {t}, to_tsquery('english', %s) q WHERE tsv @@ q ORDER BY rank_ix LIMIT 20),
semantic AS (
  SELECT id, row_number() OVER (ORDER BY embedding <=> %s) AS rank_ix FROM {v} ORDER BY rank_ix LIMIT 20)
SELECT coalesce(f.id, s.id) AS id FROM full_text f FULL OUTER JOIN semantic s ON f.id = s.id
ORDER BY coalesce(1.0 / (60 + f.rank_ix), 0.0) + coalesce(1.0 / (60 + s.rank_ix), 0.0) DESC LIMIT 10"""


def pg_connect():
    import psycopg
    from pgvector.psycopg import register_vector
    c = psycopg.connect(pgbench.DSN, autocommit=True)
    register_vector(c)
    return c


def pg_text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII)


def pg_load(a):
    ds = Dataset(DS)
    words, p = vocab()
    with pg_connect() as c:
        c.execute(f"DROP TABLE IF EXISTS {TABLE}")
        c.execute(f"CREATE TABLE {TABLE} (id int PRIMARY KEY, body text, tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED)")
        t0 = time.perf_counter()
        for lo, chunk in texts(N or ds.n, words, p):
            with c.cursor().copy(f"COPY {TABLE} (id, body) FROM STDIN") as cp:
                for i, s in enumerate(chunk):
                    cp.write_row((lo + i, s))
        loaded = time.perf_counter() - t0
        c.execute(f"CREATE INDEX {TABLE}_gin ON {TABLE} USING gin (tsv) WITH (fastupdate = off)")
        indexed = time.perf_counter() - t0 - loaded
        c.execute(f"VACUUM (ANALYZE) {TABLE}")
        size = c.execute(f"SELECT pg_total_relation_size('{TABLE}'), pg_relation_size('{TABLE}_gin')").fetchone()
    np.save(a.dir / "df.npy", texts.df)
    log("hybrid_load", DS, engine="postgres", rows=N or ds.n, load_s=f"{loaded:.1f}", gin_s=f"{indexed:.1f}", table_mb=size[0] >> 20, gin_mb=size[1] >> 20)


def pg_client(sql, args, sets, ready, go, out):
    c = pg_connect()
    for s in sets:
        c.execute(s)
    cur = c.cursor(binary=True)
    for x in args[:10]:
        cur.execute(sql, x, prepare=True).fetchall()
    ready.release()
    go.wait()
    start = time.perf_counter()
    for x in args:
        cur.execute(sql, x, prepare=True).fetchall()
    out.put((start, time.perf_counter()))
    c.close()


def pg_qps(sql, args, sets, clients):
    ctx = multiprocessing.get_context("spawn")
    ready, go, out = ctx.Semaphore(0), ctx.Event(), ctx.Queue()
    procs = [ctx.Process(target=pg_client, args=(sql, args, sets, ready, go, out)) for _ in range(clients)]
    for p in procs:
        p.start()
    for _ in procs:
        ready.acquire()
    go.set()
    spans = [out.get(timeout=7200) for _ in procs]
    for p in procs:
        p.join()
    return clients * len(args) / (max(s[1] for s in spans) - min(s[0] for s in spans))


def pg_run(a):
    ds = Dataset(DS)
    words, p = vocab()
    qs = queries(a.nq, words, p)
    dfm = df_median(qs, words, np.load(a.dir / "df.npy"))
    own = pgbench.index_name(ds, "proven")
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    sets = ["SET enable_seqscan = off", f"SET proven.probes = {a.probes}"]
    with pg_connect() as c:
        others = [n for n in pgbench.index_names(c, ds) if n != own]
        print("other indexes on the vector table, marked invalid for the run:", others)
        c.execute(flip, (False, others))
        try:
            for s in sets:
                c.execute(s)
            for mode in ("kw_or", "kw_and", "hy_or", "hy_and"):
                op = " | " if mode.endswith("or") else " & "
                sql = (KW if mode.startswith("kw") else HY).format(t=TABLE, v=VTABLE)
                args = [(op.join(q),) if mode.startswith("kw") else (op.join(q), ds.queries[j]) for j, q in enumerate(qs)]
                plan = "\n".join(pg_text(r[0]) for r in c.execute("EXPLAIN " + sql, args[0]).fetchall())
                need = [f"{TABLE}_gin"] + ([own] if mode.startswith("hy") else [])
                if not all(n in plan for n in need):
                    sys.exit(f"{mode}: the plan does not read {need}:\n{plan}")
                cur = c.cursor(binary=True)
                got = [len(cur.execute(sql, x, prepare=True).fetchall()) for x in args]
                ms, meds = timed(lambda x: cur.execute(sql, x, prepare=True).fetchall(), args)
                qps = pg_qps(sql, args, sets, a.clients) if a.clients else 0
                log("hybrid", DS, engine="postgres", rows=N or ds.n, mode=mode, setting=f"probes={a.probes}" if mode.startswith("hy") else "",
                    ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", pass_medians="/".join(f"{x:.2f}" for x in meds),
                    returned_mean=f"{np.mean(got):.2f}", clients=a.clients, qps=f"{qps:.0f}", nq=a.nq, df_median=dfm)
        finally:
            c.execute(flip, (True, others))


def pg_drop(a):
    with pg_connect() as c:
        c.execute(f"DROP TABLE IF EXISTS {TABLE}")


# --- Weaviate ---------------------------------------------------------------------------------------------------

def wv_load(a):
    import weaviate.classes.config as wc
    import weaviatebench as wb
    ds = Dataset(DS)
    words, p = vocab()
    client = wb.connect()
    try:
        if client.collections.exists(COLLECTION):
            sys.exit(f"collection {COLLECTION} exists; delete it first")
        hnsw = wc.Configure.VectorIndex.hnsw(distance_metric=wc.VectorDistances.COSINE, quantizer=wc.Configure.VectorIndex.Quantizer.none())
        props = [wc.Property(name="rid", data_type=wc.DataType.INT, index_filterable=True, index_range_filters=False),
                 wc.Property(name="body", data_type=wc.DataType.TEXT, tokenization=wc.Tokenization.WORD, index_searchable=True, index_filterable=False)]
        client.collections.create(COLLECTION, vector_config=wc.Configure.Vectors.self_provided(vector_index_config=hnsw), properties=props)
        col = client.collections.get(COLLECTION)
        t0 = time.perf_counter()
        with col.batch.fixed_size(batch_size=1000, concurrent_requests=2) as batch:
            for lo, chunk in texts(N or ds.n, words, p):
                for s in range(0, len(chunk), 10_000):
                    block = np.asarray(ds.base[lo + s:lo + min(s + 10_000, len(chunk))], dtype=np.float32)
                    for j, v in enumerate(block):
                        i = lo + s + j
                        batch.add_object(properties={"rid": i, "body": chunk[s + j]}, vector=v.tolist(), uuid=uuid.UUID(int=i))
                    if batch.number_errors:
                        sys.exit(f"batch errors: {batch.number_errors}")
        failed = col.batch.failed_objects
        if failed:
            sys.exit(f"{len(failed)} objects failed, first: {failed[0].message}")
        loaded = time.perf_counter() - t0
        while True:
            objs = col.aggregate.over_all(total_count=True).total_count
            _, qlen, ready = wb.queues(COLLECTION)
            if objs >= (N or ds.n) and qlen == 0 and ready:
                break
            time.sleep(2)
        log("hybrid_load", DS, engine="weaviate", version=wb.version(), rows=N or ds.n, load_s=f"{loaded:.1f}", ready_s=f"{time.perf_counter() - t0:.1f}")
    finally:
        client.close()
    np.save(a.dir / "df.npy", texts.df)


def wv_request(mode, q, v):
    import weaviatebench as wb
    sg, _, bs, _ = wb.pb()
    op = bs.SearchOperatorOptions(operator=bs.SearchOperatorOptions.OPERATOR_OR if mode.endswith("or") else bs.SearchOperatorOptions.OPERATOR_AND)
    common = dict(collection=COLLECTION, limit=10, uses_123_api=True, uses_125_api=True, uses_127_api=True,
                  metadata=sg.MetadataRequest(uuid=True), properties=sg.PropertiesRequest(non_ref_properties=[]))
    if mode.startswith("kw"):
        return sg.SearchRequest(bm25_search=bs.BM25(query=" ".join(q), properties=["body"], search_operator=op), **common)
    hy = bs.Hybrid(query=" ".join(q), properties=["body"], alpha=0.5, alpha_param=0.5, use_alpha_param=True,
                   fusion_type=bs.Hybrid.FUSION_TYPE_RANKED, near_vector=bs.NearVector(vector_bytes=np.asarray(v, dtype="<f4").tobytes()),
                   bm25_search_operator=op)
    return sg.SearchRequest(hybrid_search=hy, **common)


def wv_run(a):
    import weaviatebench as wb
    ds = Dataset(DS)
    words, p = vocab()
    qs = queries(a.nq, words, p)
    dfm = df_median(qs, words, np.load(a.dir / "df.npy"))
    wb.configure(COLLECTION, ef=a.ef)
    ch, st = wb.stub()
    try:
        for mode in ("kw_or", "kw_and", "hy_or", "hy_and"):
            reqs = [wv_request(mode, q, ds.queries[j]) for j, q in enumerate(qs)]
            replies = [st.Search(r) for r in reqs]
            got = [len(r.results) for r in replies]
            took = []
            ms, meds = timed(lambda r: took.append(st.Search(r).took), reqs, reset=took.clear)
            qps = wb.throughput(reqs, a.clients) if a.clients else 0
            cpu = pgbench.LAST_CPU if a.clients else {}
            log("hybrid", DS, engine="weaviate", rows=N or ds.n, mode=mode, setting=f"ef={a.ef}" if mode.startswith("hy") else "",
                ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", pass_medians="/".join(f"{x:.2f}" for x in meds),
                srv_ms_median=f"{np.median(took) * 1e3:.3f}", returned_mean=f"{np.mean(got):.2f}", clients=a.clients, qps=f"{qps:.0f}",
                srv_cpu_ms=f"{cpu['server'] / cpu['queries'] * 1e3:.3f}" if cpu.get("server") else "", nq=a.nq, df_median=dfm,
                version=wb.version())
    finally:
        ch.close()


def main():
    from pathlib import Path
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["pg-load", "pg-run", "pg-drop", "wv-load", "wv-run"])
    ap.add_argument("--nq", type=int, default=500)
    ap.add_argument("--clients", type=int, default=8)
    ap.add_argument("--probes", type=int, default=256)
    ap.add_argument("--ef", type=int, default=64)
    ap.add_argument("--dir", default=os.environ.get("HYBRID_DIR", "/root/vecbench/hybrid"))
    a = ap.parse_args()
    a.dir = Path(a.dir)
    a.dir.mkdir(parents=True, exist_ok=True)
    {"pg-load": pg_load, "pg-run": pg_run, "pg-drop": pg_drop, "wv-load": wv_load, "wv-run": wv_run}[a.what](a)


if __name__ == "__main__":
    main()
