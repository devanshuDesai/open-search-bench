"""Hybrid search with its keyword half timed (round 16, objection 7: "you never timed the keyword half of hybrid
search"): Postgres (full-text search with a GIN index, and calipers for the vectors, in one SQL statement) against
Weaviate's own hybrid search, on the same text and the same Cohere 1M vectors.

Text. The Cohere rows carry no text, and this machine has no corpus with judged queries. So each row gets a synthetic
text: words drawn by their English frequency (wordfreq's 50,000 most common alphabetic words), a length drawn from a
lognormal with median 60 words (8 to 400). Queries: 2 or 3 different words drawn by frequency from ranks 100 to 20,000
(the first 100 are mostly stop words). The words have no tie to the vectors, so the fused lists measure cost, not
relevance. Each word's document frequency is counted as the text is made, and each row logs the median, over the
queries, of the sum of their words' document frequencies (the rows an OR query matches before ranking).

The same question to both engines:
  words   Postgres's 'simple' text configuration and Weaviate's word tokenizer with stop-word preset "none": both cut
          the text into lower-case words, neither stems nor drops a word (Postgres's 'english' would stem and drop
          127 stop words, Weaviate's default drops 33, so the two would match different rows)
  fusion  reciprocal rank over the keyword top 20 and the vector top 20, both halves weighted the same: Weaviate
          (fusion RANKED, alpha 0.5) scores 1/(60 + i) with i counted from 0, so the SQL uses 59 + row_number().
          Weaviate takes QUERY_HYBRID_MAXIMUM_RESULTS rows from each half (default 100); hybrid.sh starts it with 20,
          and the hy rows log how many rows a hybrid search for 100 returns (at most 40 if each half gives 20)
  vectors the vector half at the same recall: pg-run measures calipers's recall@20 at PROBES (mode vec, logged) and
          wv-run picks the smallest ef whose recall@20 reaches it (each ef tried is logged), unless --ef is given
  answers each engine's top-10 ids are saved, and Weaviate's rows log their mean overlap with Postgres's
The keyword scores still differ (ts_rank_cd against BM25), so the keyword top 10s differ; the overlap says by how much.

Postgres (pg-fold, port 28900): table cohere_1m_text (id int primary key, body text, tsv tsvector generated from
body with the 'simple' configuration) and a GIN index on tsv (fastupdate off). Modes:
  vec             the top 20 by cosine distance from cohere_1m's calipers index (calipers.probes = PROBES); recall@20 logged
  kw_or, kw_and   rows whose tsv matches any word (OR) or every word (AND), ranked by ts_rank_cd, top 10
  hy_or, hy_and   Supabase's hybrid_search form in one statement: the keyword top 20 and the calipers top 20, fused as above
Before each mode is timed, the statement is prepared and run six times, and EXPLAIN ANALYZE EXECUTE shows the plan
Postgres runs, custom and then forced generic: it must read the GIN index (and the calipers index in vec and hy_*),
and the calipers scan must hand out at most 100 rows (pg_calipers takes out the sort that would otherwise read every row
of the window; without that, the scan would hand out the whole table).
Weaviate (inside lab/vec/loonly.sh): collection Hybrid1m (rid int, body text tokenized by word, the vectors as
given, Weaviate's HNSW defaults with no compression, read back, and ef set on the collection). Modes: vec (near-vector
top 20), kw_or / kw_and by BM25 (operator Or with at least 1 word / And), hy_or / hy_and by its hybrid search, through
the gRPC stub as weaviatebench.py does (each request built before the clock starts; the server's own time over the
timed passes logged as srv_ms). Before the hy modes, 50 queries check that alpha 1 gives the vector search's ids and
alpha 0 the BM25 search's (the share that agree is logged).

Each mode: the queries once untimed, then three timed passes from one client; the row gives the middle pass's
median and p95 and the three medians. Then CLIENTS clients at once (queries a second; with Weaviate, its CPU a query).

  python -I lab/vec/hybrid.py pg-load | pg-run | pg-drop      [--nq 500] [--clients 8] [--probes 256]
  python -I lab/vec/hybrid.py wv-load | wv-run                [--nq 500] [--clients 8] [--ef 0 (match calipers)]
  HYBRID_N=20000 ...: a smoke test on the first 20,000 rows (table cohere_1m_text_smoke, collection Hybrid1mSmoke)
"""
import argparse, json, multiprocessing, os, sys, time, uuid

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import Dataset, log

DS = "cohere-1m"
N = int(os.environ.get("HYBRID_N", "0"))  # a smoke test: the first N rows only, in a table and collection of their own
TABLE, VTABLE, COLLECTION = "cohere_1m_text" + ("_smoke" if N else ""), "cohere_1m", "Hybrid1m" + ("Smoke" if N else "")
VOCAB, CHUNK = 50_000, 100_000
EFS = (20, 24, 32, 40, 48, 64, 80, 96, 128, 160, 192, 256, 384, 512)  # the ef values wv-run tries for the vector half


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


def saved(a, name):
    return a.dir / f"{name}-{TABLE}.json"


def recall_at(found, gt, k):
    return float(np.mean([len(set(f[:k]) & set(int(x) for x in g[:k])) / k for f, g in zip(found, gt)]))


def overlap(mine, theirs):
    """Mean share of the other engine's list that this engine's list holds, query by query."""
    return float(np.mean([len(set(x) & set(y)) / max(1, len(y)) for x, y in zip(mine, theirs)]))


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

VEC = "SELECT id FROM {v} ORDER BY embedding <=> %s LIMIT 20"
KW = "SELECT id FROM {t}, to_tsquery('simple', %s) q WHERE tsv @@ q ORDER BY ts_rank_cd(tsv, q) DESC LIMIT 10"
HY = """WITH full_text AS (
  SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS rank_ix
  FROM {t}, to_tsquery('simple', %s) q WHERE tsv @@ q ORDER BY rank_ix LIMIT 20),
semantic AS (
  SELECT id, row_number() OVER (ORDER BY embedding <=> %s) AS rank_ix FROM {v} ORDER BY rank_ix LIMIT 20)
SELECT coalesce(f.id, s.id) AS id FROM full_text f FULL OUTER JOIN semantic s ON f.id = s.id
ORDER BY coalesce(1.0 / (59 + f.rank_ix), 0.0) + coalesce(1.0 / (59 + s.rank_ix), 0.0) DESC LIMIT 10"""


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
        c.execute(f"CREATE TABLE {TABLE} (id int PRIMARY KEY, body text, tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED)")
        t0 = time.perf_counter()
        copy_s = 0.0  # (the load's time less the time spent making the text)
        for lo, chunk in texts(N or ds.n, words, p):
            t = time.perf_counter()
            with c.cursor().copy(f"COPY {TABLE} (id, body) FROM STDIN") as cp:
                for i, s in enumerate(chunk):
                    cp.write_row((lo + i, s))
            copy_s += time.perf_counter() - t
        loaded = time.perf_counter() - t0
        c.execute(f"CREATE INDEX {TABLE}_gin ON {TABLE} USING gin (tsv) WITH (fastupdate = off)")
        indexed = time.perf_counter() - t0 - loaded
        c.execute(f"VACUUM (ANALYZE) {TABLE}")
        size = c.execute(f"SELECT pg_total_relation_size('{TABLE}'), pg_relation_size('{TABLE}_gin')").fetchone()
    np.save(a.dir / f"df-{TABLE}.npy", texts.df)
    log("hybrid_load", DS, engine="postgres", rows=N or ds.n, load_s=f"{loaded:.1f}", copy_s=f"{copy_s:.1f}", gin_s=f"{indexed:.1f}",
        table_mb=size[0] >> 20, gin_mb=size[1] >> 20, text="simple")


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


def plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


def pg_plan_check(mode, sql, x, sets, own):
    """EXPLAIN ANALYZE of the prepared statement's seventh run, as Postgres plans it and then forced generic: the GIN
    index (kw_*, hy_*) and the calipers index (vec, hy_*) must be read, and the calipers scan must hand out at most 100
    rows. Returns the rows the calipers scan handed out, custom and generic."""
    lits = ["'" + v + "'" if isinstance(v, str) else "'[" + ",".join(f"{float(f):.9g}" for f in v) + "]'" for v in x]
    body = sql
    for i in range(len(x)):
        body = body.replace("%s", f"${i + 1}", 1)
    need = ([f"{TABLE}_gin"] if mode != "vec" else []) + ([own] if mode in ("vec", "hy_or", "hy_and") else [])
    rows = []
    with pg_connect() as c:
        for s in sets:
            c.execute(s)
        for cache in ("auto", "force_generic_plan"):
            c.execute(f"SET plan_cache_mode = {cache}")
            c.execute(f"PREPARE check_{cache} AS {body}")
            run = f"EXECUTE check_{cache}({', '.join(lits)})"
            for _ in range(6):
                c.execute(run).fetchall()
            out = c.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + run).fetchone()[0]
            out = json.loads(pg_text(out)) if isinstance(out, (str, bytes)) else out
            nodes = list(plan_nodes(out[0]["Plan"]))
            names = {pg_text(n.get("Index Name")) for n in nodes}
            if not all(n in names for n in need):
                sys.exit(f"{mode} ({cache}): the plan does not read {need}:\n{json.dumps(out)[:3000]}")
            got = sum(n["Actual Rows"] * n["Actual Loops"] for n in nodes if pg_text(n.get("Index Name")) == own)
            if own in need and got > 100:
                sys.exit(f"{mode} ({cache}): the calipers scan handed out {got} rows; the LIMIT does not reach it:\n{json.dumps(out)[:3000]}")
            rows.append(int(got))
            c.execute(f"DEALLOCATE check_{cache}")
    return rows


def pg_run(a):
    ds = Dataset(DS)
    words, p = vocab()
    qs = queries(a.nq, words, p)
    dfm = df_median(qs, words, np.load(a.dir / f"df-{TABLE}.npy"))
    own = pgbench.index_name(ds, "calipers")
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    sets = ["SET enable_seqscan = off", f"SET calipers.probes = {a.probes}"]
    ids = {}
    with pg_connect() as c:
        others = [n for n in pgbench.index_names(c, ds) if n != own]
        print("other indexes on the vector table, marked invalid for the run:", others)
        c.execute(flip, (False, others))
        try:
            for s in sets:
                c.execute(s)
            for mode in ("vec", "kw_or", "kw_and", "hy_or", "hy_and"):
                op = " | " if mode.endswith("or") else " & "
                sql = {"vec": VEC, "kw": KW, "hy": HY}[mode[:3].rstrip("_")].format(t=TABLE, v=VTABLE)
                args = [(ds.queries[j],) if mode == "vec" else (op.join(q),) if mode.startswith("kw") else (op.join(q), ds.queries[j])
                        for j, q in enumerate(qs)]
                scanned = pg_plan_check(mode, sql, args[0], sets, own)
                cur = c.cursor(binary=True)
                found = [[r[0] for r in cur.execute(sql, x, prepare=True).fetchall()] for x in args]
                ids[mode] = found
                ms, meds = timed(lambda x: cur.execute(sql, x, prepare=True).fetchall(), args)
                qps = pg_qps(sql, args, sets, a.clients) if a.clients else 0
                extra = {}
                if mode == "vec":
                    extra["recall20"] = f"{recall_at(found, ds.gt, 20):.4f}"
                    saved(a, "pg-vec").write_text(json.dumps({"probes": a.probes, "recall20": recall_at(found, ds.gt, 20)}))
                if mode in ("vec", "hy_or", "hy_and"):
                    extra["calipers_rows"] = "/".join(map(str, scanned))  # (custom/generic plan, from EXPLAIN ANALYZE)
                log("hybrid", DS, engine="postgres", rows=N or ds.n, mode=mode, text="simple",
                    setting=f"probes={a.probes}" if mode in ("vec", "hy_or", "hy_and") else "",
                    ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", pass_medians="/".join(f"{x:.2f}" for x in meds),
                    returned_mean=f"{np.mean([len(f) for f in found]):.2f}", clients=a.clients, qps=f"{qps:.0f}", nq=a.nq, df_median=dfm, **extra)
        finally:
            c.execute(flip, (True, others))
    saved(a, "pg-ids").write_text(json.dumps(ids))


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
        client.collections.create(COLLECTION, vector_config=wc.Configure.Vectors.self_provided(vector_index_config=hnsw), properties=props,
                                  inverted_index_config=wc.Configure.inverted_index(stopwords_preset=wc.StopwordsPreset.NONE))
        cfg = wb.http(f"/v1/schema/{COLLECTION}")
        vic = cfg.get("vectorConfig", {}).get("default", {}).get("vectorIndexConfig") or cfg.get("vectorIndexConfig") or {}
        on = [k for k in ("pq", "bq", "sq", "rq") if (vic.get(k) or {}).get("enabled")]
        stop = ((cfg.get("invertedIndexConfig") or {}).get("stopwords") or {}).get("preset")
        if on or stop != "none":
            sys.exit(f"the collection is not as asked: compression {on}, stop-word preset {stop!r}")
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
        log("hybrid_load", DS, engine="weaviate", version=wb.version(), rows=N or ds.n, load_s=f"{loaded:.1f}",
            ready_s=f"{time.perf_counter() - t0:.1f}", text="word,stopwords=none")
    finally:
        client.close()
    np.save(a.dir / f"df-{TABLE}.npy", texts.df)


def wv_request(mode, q, v, limit=10, alpha=0.5):
    import weaviatebench as wb
    sg, _, bs, _ = wb.pb()
    common = dict(collection=COLLECTION, limit=limit, uses_123_api=True, uses_125_api=True, uses_127_api=True,
                  metadata=sg.MetadataRequest(uuid=True), properties=sg.PropertiesRequest(non_ref_properties=[]))
    if mode == "vec":
        return sg.SearchRequest(near_vector=bs.NearVector(vector_bytes=np.asarray(v, dtype="<f4").tobytes()), **dict(common, limit=20))
    if mode.endswith("or"):
        op = bs.SearchOperatorOptions(operator=bs.SearchOperatorOptions.OPERATOR_OR, minimum_or_tokens_match=1)
    else:
        op = bs.SearchOperatorOptions(operator=bs.SearchOperatorOptions.OPERATOR_AND)
    if mode.startswith("kw"):
        return sg.SearchRequest(bm25_search=bs.BM25(query=" ".join(q), properties=["body"], search_operator=op), **common)
    hy = bs.Hybrid(query=" ".join(q), properties=["body"], alpha=alpha, alpha_param=alpha, use_alpha_param=True,
                   fusion_type=bs.Hybrid.FUSION_TYPE_RANKED, near_vector=bs.NearVector(vector_bytes=np.asarray(v, dtype="<f4").tobytes()),
                   bm25_search_operator=op)
    return sg.SearchRequest(hybrid_search=hy, **common)


def wv_run(a):
    import weaviatebench as wb
    ds = Dataset(DS)
    words, p = vocab()
    qs = queries(a.nq, words, p)
    dfm = df_median(qs, words, np.load(a.dir / f"df-{TABLE}.npy"))
    depth = int(os.environ.get("QUERY_HYBRID_MAXIMUM_RESULTS", "100"))
    pg_ids = json.loads(saved(a, "pg-ids").read_text()) if saved(a, "pg-ids").exists() else {}
    ch, st = wb.stub()
    try:
        vreqs = [wv_request("vec", None, ds.queries[j]) for j in range(a.nq)]
        ef = a.ef
        if not ef:  # the smallest ef whose recall@20 reaches calipers's in pg-run
            target = json.loads(saved(a, "pg-vec").read_text())["recall20"]
            for ef in EFS:
                wb.configure(COLLECTION, ef=ef)
                r = recall_at([wb.ids_of(st.Search(q)) for q in vreqs], ds.gt, 20)
                log("hybrid_ef", DS, engine="weaviate", rows=N or ds.n, ef=ef, recall20=f"{r:.4f}", target=f"{target:.4f}", nq=a.nq, version=wb.version())
                if r >= target:
                    break
        wb.configure(COLLECTION, ef=ef)
        # (if each half hands the fusion `depth` rows whatever the limit, a hybrid search for 100 returns at most 2 x depth)
        wide = max(len(st.Search(wv_request("hy_or", q, ds.queries[j], limit=100)).results) for j, q in enumerate(qs[:20]))
        for mode in ("vec", "kw_or", "kw_and", "hy_or", "hy_and"):
            reqs = vreqs if mode == "vec" else [wv_request(mode, q, ds.queries[j]) for j, q in enumerate(qs)]
            found = [wb.ids_of(st.Search(r)) for r in reqs]
            extra = {}
            if mode == "vec":
                extra["recall20"] = f"{recall_at(found, ds.gt, 20):.4f}"
            if mode.startswith("hy"):  # alpha 1 must be the vector search, alpha 0 the BM25 search
                vec10 = [wb.ids_of(st.Search(wv_request("vec", None, ds.queries[j])))[:10] for j in range(50)]
                kw10 = [wb.ids_of(st.Search(wv_request("kw" + mode[2:], q, None))) for q in qs[:50]]
                a1 = [wb.ids_of(st.Search(wv_request(mode, q, ds.queries[j], alpha=1.0))) for j, q in enumerate(qs[:50])]
                a0 = [wb.ids_of(st.Search(wv_request(mode, q, ds.queries[j], alpha=0.0))) for j, q in enumerate(qs[:50])]
                extra.update(alpha1_vec=f"{overlap(a1, vec10):.3f}", alpha0_bm25=f"{overlap(a0, kw10):.3f}", rows_of_100=wide)
            if mode in pg_ids:
                extra["overlap_pg"] = f"{overlap(found, pg_ids[mode]):.3f}"
            took = []
            ms, meds = timed(lambda r: took.append(st.Search(r).took), reqs, reset=took.clear)
            qps = wb.throughput(reqs, a.clients) if a.clients else 0
            cpu = pgbench.LAST_CPU if a.clients else {}
            setting = f"ef={ef}" + (f",depth={depth}" if mode.startswith("hy") else "") if mode in ("vec", "hy_or", "hy_and") else ""
            log("hybrid", DS, engine="weaviate", rows=N or ds.n, mode=mode, text="word,stopwords=none", setting=setting,
                ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}", pass_medians="/".join(f"{x:.2f}" for x in meds),
                srv_ms_median=f"{np.median(took) * 1e3:.3f}", returned_mean=f"{np.mean([len(f) for f in found]):.2f}", clients=a.clients, qps=f"{qps:.0f}",
                srv_cpu_ms=f"{cpu['server'] / cpu['queries'] * 1e3:.3f}" if cpu.get("server") else "", nq=a.nq, df_median=dfm,
                version=wb.version(), **extra)
    finally:
        ch.close()


def main():
    from pathlib import Path
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["pg-load", "pg-run", "pg-drop", "wv-load", "wv-run"])
    ap.add_argument("--nq", type=int, default=500)
    ap.add_argument("--clients", type=int, default=8)
    ap.add_argument("--probes", type=int, default=256)
    ap.add_argument("--ef", type=int, default=0)
    ap.add_argument("--dir", default=os.environ.get("HYBRID_DIR", "/root/vecbench/hybrid"))
    a = ap.parse_args()
    a.dir = Path(a.dir)
    a.dir.mkdir(parents=True, exist_ok=True)
    {"pg-load": pg_load, "pg-run": pg_run, "pg-drop": pg_drop, "wv-load": wv_load, "wv-run": wv_run}[a.what](a)


if __name__ == "__main__":
    main()
