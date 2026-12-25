"""The vector queries that Python frameworks send, run against calipers on Cohere 1M (halfvec) with framework-style
JSONB metadata. Each query is compared row for row with the same query planned without index scans (exact).

The forms, as the frameworks' current releases write them (read from their PyPI source, 2026-12-11):
  LangChain PGVector v1 (langchain-postgres 0.0.19): a JOIN to the collection table, `e.collection_id = $2`,
      `ORDER BY distance ASC LIMIT $3`, filters as jsonb_path_match or `->> IN`; server-side binds (psycopg 3
      prepares a statement after 5 runs).
  LangChain PGVectorStore v2: `cosine_distance(embedding, $q)` in the select list, `ORDER BY embedding <=> $q`,
      filters as `(metadata->>'k')::INTEGER = $p` or `= ANY($p)`; asyncpg prepares every statement.
  LlamaIndex PGVectorStore (llama-index-vector-stores-postgres 0.10.0): literals, `ORDER BY distance asc LIMIT 10`,
      filters as `(metadata_->>'k')::float = 3.0`, `->> IN (...)`, `->'k' @> '["v"]'`; MMR at LIMIT top_k * 4;
      with asyncpg, binds in a prepared statement.
  vecs 0.4.5: literals, `metadata @> '{"k": v}'` under a GIN (jsonb_path_ops) index, `->'k' = '"v"'::jsonb`.
  Haystack (pgvector-haystack 8.2.3): `1 - (embedding <=> q) AS score`, `(meta->>'k')::numeric = $1`,
      `IS DISTINCT FROM`; an embedding column that may be NULL.
  Django and SQLAlchemy (pgvector-python 0.5.1): `ORDER BY ("embedding" <=> '...') ASC LIMIT 5`, a distance alias,
      a distance bound, binds, and `ORDER BY similarity DESC` (which no index serves).

One table holds them all (int8 ids, halfvec(768) to fit in memory, jsonb metadata): the forms differ in their SQL,
not in their tables. The rows' collections c0..c3 hold 90%, 9%, 0.9% and 0.1% of them. Six more rows have cat 5000,
three of them with no embedding (a document Haystack stored before it was embedded).

  python -I lab/vec/frameworks.py setup                      # load cohere-1m, build a GIN and a calipers index
  python -I lab/vec/frameworks.py run [--nq 20] [--cases lc1,li] [--index plain|coll] [--set "SET calipers.recall = 0.95"]
  python -I lab/vec/frameworks.py stats | nostats            # make (or drop) statistics on the JSONB expressions the cases filter by

`--index coll` builds a calipers index with the collection as a filter column (`(embedding, collection_id)`) and
drops the plain one. Logged per case and mode (bind: psycopg's server-side binds; literal: values in the SQL text;
generic: a prepared statement under plan_cache_mode = force_generic_plan): median and max ms with calipers's plan,
median ms of the reference plan (enable_indexscan off, which is exact), mean rows of each, the queries whose rows
differ from the reference's, the mean recall against the reference (`recall`) with a 95% bootstrap interval over the
queries (`recall_ci`), and both plans. `--set` runs a SET statement on the index's connections only; repeated, it runs
each case at each setting against one run of the reference. `--refs FILE` keeps the reference's rows for runs on other
indexes (the data must not change between them).
"""
import argparse, json, os, re, statistics, sys, time, uuid

import numpy as np
import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log

DSN = "host=localhost port=28995 user=bench dbname=postgres"
COLL = [uuid.UUID(f"00000000-0000-4000-8000-00000000000{c}") for c in range(4)]
W = 112  # (each row's JSON, padded with spaces to a fixed width for the binary COPY)


def coll_of(ids):
    r = ids % 1000
    return np.select([r < 900, r < 990, r < 999], [0, 1, 2], 3)


def meta_of(i):
    rare = ', "rare": 1' if i % 100_000 == 77 else ""
    return (f'{{"cat": {(i // 7) % 100}, "tenant": {(i // 1000) % 1000}, "year": {2000 + (i // 13) % 25}, '
            f'"lang": "{("en", "de", "fr", "ja")[(i // 3) % 4]}", "tags": ["t{(i // 11) % 50}", "t{50 + (i // 17) % 7}"]{rare}}}')


def setup(a):
    ds = Dataset("cohere-1m")
    assert max(len(meta_of(i)) for i in range(200_000)) <= W
    with psycopg.connect(a.dsn, autocommit=True) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_calipers")
        t0 = time.perf_counter()
        with c.transaction():
            c.execute("DROP TABLE IF EXISTS docs, coll")
            c.execute("CREATE TABLE coll (uuid uuid PRIMARY KEY, name varchar UNIQUE, cmetadata json)")
            c.execute("INSERT INTO coll SELECT u, 'c' || (n - 1), '{}' FROM unnest(%s::uuid[]) WITH ORDINALITY AS x(u, n)", (COLL,))
            c.execute(f"CREATE TABLE docs (id int8, collection_id uuid, embedding halfvec({ds.d}), meta jsonb)")
            row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i8"), ("l2", ">i4"), ("u", "V16"), ("l3", ">i4"), ("dim", ">i2"),
                            ("z", ">i2"), ("v", ">f2", ds.d), ("l4", ">i4"), ("ver", "u1"), ("m", f"S{W}")])
            us = np.array([u.bytes for u in COLL], dtype="V16")
            with c.cursor().copy("COPY docs (id, collection_id, embedding, meta) FROM STDIN WITH (FORMAT BINARY)") as cp:
                cp.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
                for s in range(0, ds.n, 20_000):
                    x = ds.base[s : s + 20_000]
                    ids = np.arange(s, s + len(x))
                    buf = np.empty(len(x), dtype=row)
                    buf["n"], buf["l1"], buf["id"], buf["l2"], buf["u"], buf["l3"] = 4, 8, ids, 16, us[coll_of(ids)], 4 + 2 * ds.d
                    buf["dim"], buf["z"], buf["v"], buf["l4"], buf["ver"] = ds.d, 0, x, 1 + W, 1
                    buf["m"] = [meta_of(int(i)).ljust(W).encode() for i in ids]
                    cp.write(buf.tobytes())
                cp.write(b"\xff\xff")
            c.execute("INSERT INTO docs SELECT 2000000 + g, %s, CASE WHEN g > 3 THEN (SELECT embedding FROM docs WHERE id = g) END, "
                      "'{\"cat\": 5000}' FROM generate_series(1, 6) g", (COLL[0],))
        c.execute("ALTER TABLE docs ADD PRIMARY KEY (id)")
        c.execute("ALTER TABLE docs ADD FOREIGN KEY (collection_id) REFERENCES coll (uuid)")
        c.execute("VACUUM (ANALYZE) docs")
        c.execute("ANALYZE coll")
        size = c.execute("SELECT pg_total_relation_size('docs')").fetchone()[0]
        log("fw_load", "cohere-1m/halfvec", rows=ds.n + 6, seconds=f"{time.perf_counter() - t0:.1f}", table_mb=size >> 20)
        for name, using in [("docs_gin", "gin (meta jsonb_path_ops)"), ("docs_calipers", "calipers (embedding halfvec_cosine_ops)")]:
            build(c, name, using)


# --index: the vector index the cases run on. HNSW at pgvector's defaults (m 16, ef_construction 64), as a framework
# creates it; VectorChord as lab/vec/pgbench.py builds it for 1M rows. Their search settings come with --set, such as
# "SET hnsw.iterative_scan = relaxed_order; SET hnsw.ef_search = 200" (pgbench.py's filtered settings).
INDEXES = {
    "plain": ("docs_calipers", "calipers (embedding halfvec_cosine_ops)"),
    "coll": ("docs_calipers_coll", "calipers (embedding halfvec_cosine_ops, collection_id)"),
    # meta as a filter column (pg_calipers's jsonb_ops, round 21): `meta @> '{...}'` answered in the index
    "meta": ("docs_calipers_meta", "calipers (embedding halfvec_cosine_ops, meta)"),
    "hnsw": ("docs_hnsw", "hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"),
    "vchord": ("docs_vchord", "vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\n[build.internal]\n"
                              "lists = [2000]\nspherical_centroids = true\nbuild_threads = 4\n$$)"),
}


# `stats`: statistics on each JSONB expression a case filters by (Postgres 14+), so that the planner estimates the
# share of rows each filter keeps from the data, not a fixed default (0.5% for `meta->>'k' = v`). Logged as `stats`.
STATS = ["(meta->>'lang')", "(meta->>'tenant')", "(meta->>'cat')", "(meta->>'year')", "((meta->>'year')::integer)",
         "((meta->>'tenant')::integer)", "((meta->>'cat')::float8)", "((meta->>'cat')::numeric)", "(meta->'lang')", "(meta->'year')"]


def stats(a, make):
    with psycopg.connect(a.dsn, autocommit=True) as c:
        for i, e in enumerate(STATS):
            c.execute(f"DROP STATISTICS IF EXISTS docs_meta_{i}")
            if make:
                c.execute(f"CREATE STATISTICS docs_meta_{i} ON {e} FROM docs")
        c.execute("ANALYZE docs")


def build(c, name, using):
    c.execute("SET maintenance_work_mem = '4GB'" if "hnsw" in using else "SET maintenance_work_mem = '2GB'")
    c.execute("SET max_parallel_maintenance_workers = 3")
    c.execute("ALTER TABLE docs SET (parallel_workers = 3)")
    t = time.perf_counter()
    c.execute(f"CREATE INDEX {name} ON docs USING {using}")
    log("fw_index", "cohere-1m/halfvec", index=name, seconds=f"{time.perf_counter() - t:.1f}",
        mb=c.execute(f"SELECT pg_relation_size('{name}')").fetchone()[0] >> 20)


class Case:
    def __init__(self, name, mode, sql, args=None, prepare=5):
        # mode: bind (server-side binds, psycopg prepares after `prepare` runs) or literal (values in the text; `$Q` is
        # the vector's literal)
        self.name, self.mode, self.sql, self.args, self.prepare = name, mode, sql, args or {}, prepare


LC1 = ("SELECT e.*, e.embedding <=> %(q)s AS distance FROM docs e JOIN coll c ON e.collection_id = c.uuid "
       "WHERE e.collection_id = %(c)s{f} ORDER BY distance ASC LIMIT %(k)s")
JP = " AND jsonb_path_match(e.meta, CAST(%(p)s AS jsonpath), CAST(%(v)s AS jsonb))"
LC2 = "SELECT id, collection_id, meta, cosine_distance(embedding, %(q)s) AS distance FROM docs WHERE {f} ORDER BY embedding <=> %(q)s LIMIT %(k)s"
LI = "SELECT id, meta, embedding <=> '$Q' AS distance FROM docs {f}ORDER BY distance asc LIMIT {k}"
VECS = "SELECT id, embedding <=> '$Q', meta FROM docs WHERE {f} ORDER BY embedding <=> '$Q' LIMIT 10"
HS = "SELECT *, 1 - (embedding <=> '$Q') AS score FROM docs WHERE {f} ORDER BY embedding <=> '$Q' ASC LIMIT 10"
CASES = [
    *[Case(f"lc1 c{i}", "bind", LC1.format(f=""), dict(c=COLL[i], k=4)) for i in range(4)],
    Case("lc1 c0 tenant (jsonpath, 0.1%)", "bind", LC1.format(f=JP), dict(c=COLL[0], k=4, p="$.tenant == $value", v='{"value": 123}')),
    Case("lc1 c0 tenant absent (jsonpath)", "bind", LC1.format(f=JP), dict(c=COLL[0], k=4, p="$.tenant == $value", v='{"value": 5000}')),
    Case("lc1 c3 cat (jsonpath)", "bind", LC1.format(f=JP), dict(c=COLL[3], k=4, p="$.cat == $value", v='{"value": 3}')),
    Case("lc1 c0 lang (jsonpath, 25%)", "bind", LC1.format(f=JP), dict(c=COLL[0], k=4, p="$.lang == $value", v='{"value": "ja"}')),
    Case("lc1 c0 cat IN (2%)", "bind", LC1.format(f=" AND (e.meta ->> 'cat') IN (%(a)s, %(b)s)"), dict(c=COLL[0], k=4, a="3", b="4")),
    Case("lc1 c0 mmr k=20", "bind", LC1.format(f=""), dict(c=COLL[0], k=20)),
    Case("lc2 year (4%)", "bind", LC2.format(f="(meta->>'year')::INTEGER = %(y)s"), dict(y=2010, k=4), prepare=0),
    Case("lc2 tenants ANY (0.3%)", "bind", LC2.format(f="(meta->>'tenant')::INTEGER = ANY(%(t)s)"), dict(t=[1, 2, 3], k=4), prepare=0),
    Case("lc2 lang (25%)", "bind", LC2.format(f="meta->>'lang' = %(l)s"), dict(l="ja", k=4), prepare=0),
    Case("li plain", "literal", LI.format(f="", k=10)),
    Case("li cat float (1%)", "literal", LI.format(f="WHERE (meta->>'cat')::float = 3.0 ", k=10)),
    Case("li tenant IN (0.2%)", "literal", LI.format(f="WHERE meta->>'tenant' IN ('1','2') ", k=10)),
    Case("li tags contains (2%)", "literal", LI.format(f="WHERE meta::jsonb->'tags' @> '[\"t3\"]' ", k=10)),
    Case("li lang (25%)", "literal", LI.format(f="WHERE meta->>'lang' = 'ja' ", k=10)),
    Case("li mmr k=40", "literal", "SELECT id, meta, embedding, embedding <=> '$Q' AS distance FROM docs ORDER BY distance asc LIMIT 40"),
    Case("li async cat (1%)", "bind", "SELECT id, meta, embedding <=> %(q)s AS distance FROM docs WHERE (meta->>'cat')::float = %(v)s "
         "ORDER BY distance asc LIMIT %(k)s", dict(v=3.0, k=10), prepare=0),
    Case("vecs cat @> (1%)", "literal", VECS.format(f="meta @> '{\"cat\": 3}'")),
    Case("vecs lang @> (25%)", "literal", VECS.format(f="meta @> '{\"lang\": \"en\"}'")),
    Case("vecs rare @> (10 rows)", "literal", VECS.format(f="meta @> '{\"rare\": 1}'")),
    Case("vecs lang = (25%)", "literal", VECS.format(f="meta->'lang' = '\"de\"'::jsonb")),
    Case("vecs year > (16%)", "literal", VECS.format(f="meta->'year' > '2020'::jsonb")),
    Case("hs cat (1%)", "bind", HS.format(f="(meta->>'cat')::numeric = %(v)s"), dict(v=3)),
    Case("hs cat 5000 (3 of 6 rows NULL)", "bind", HS.format(f="(meta->>'cat')::numeric = %(v)s"), dict(v=5000)),
    Case("hs lang IS DISTINCT FROM (75%)", "bind", HS.format(f="meta->>'lang' IS DISTINCT FROM %(l)s"), dict(l="en")),
    Case("dj plain", "literal", 'SELECT "docs"."id" FROM "docs" ORDER BY ("docs"."embedding" <=> \'$Q\') ASC LIMIT 5'),
    Case("dj alias", "literal", 'SELECT "docs"."id", ("docs"."embedding" <=> \'$Q\') AS "distance" FROM "docs" ORDER BY "distance" ASC LIMIT 5'),
    Case("dj bound 0.5", "literal", 'SELECT "docs"."id" FROM "docs" WHERE ("docs"."embedding" <=> \'$Q\') < 0.5 '
         'ORDER BY ("docs"."embedding" <=> \'$Q\') ASC LIMIT 5'),
    Case("dj similarity DESC", "literal", 'SELECT "docs"."id", (1 - ("docs"."embedding" <=> \'$Q\')) AS "similarity" FROM "docs" '
         'ORDER BY "similarity" DESC LIMIT 5'),
    Case("sa bind", "bind", "SELECT docs.id, docs.embedding FROM docs ORDER BY docs.embedding <=> %(q)s LIMIT %(k)s", dict(k=5)),
]


def lit(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "ARRAY[" + ",".join(lit(x) for x in v) + "]"
    return "'" + str(v).replace("'", "''") + "'"


def numbered(sql):
    """`sql` with %(name)s as $1, $2, ... in order of first use, and the names in that order."""
    names = []
    def sub(m):
        if m.group(1) not in names:
            names.append(m.group(1))
        return f"${names.index(m.group(1)) + 1}"
    return re.sub(r"%\((\w+)\)s", sub, sql), names


def shape(lines):
    """The plan's nodes, outermost first (detail lines, which hold a colon, left out)."""
    nodes = []
    for l in lines:
        l = l.strip().removeprefix("->").strip()
        if not l or ":" in l:
            continue
        nodes.append(re.sub(r"\s+on \w+.*$", "", l).replace(" using ", " "))
    return " > ".join(nodes)


def text(q):
    return "[" + ",".join(f"{x:.6g}" for x in q) + "]"


def connect(a, ref, prepare):
    c = psycopg.connect(a.dsn, autocommit=True, prepare_threshold=prepare)
    c.execute("SET client_encoding = 'UTF8'")  # (the database is SQL_ASCII: text would come back as bytes)
    c.execute("SET statement_timeout = '120s'")
    if ref:
        c.execute("SET enable_indexscan = off")
        c.execute("SET enable_indexonlyscan = off")
    elif a.set:
        for stmt in a.set.split(";"):  # (one statement at a time: a connection that prepares cannot prepare several)
            if stmt.strip():
                c.execute(stmt)
    return c


def run_cell(a, case, mode, ref, qs):
    """Rows (ids) and ms of each query, and the plan of the first, for one case in one mode."""
    out, ms, plan = [], [], ""
    with connect(a, ref, case.prepare if mode == "bind" else None) as c:
        if mode == "generic":
            sql, names = numbered(case.sql)
            c.execute("SET plan_cache_mode = force_generic_plan")
            c.execute(f"PREPARE g AS {sql}")
            stmt = lambda q: "EXECUTE g(" + ",".join(lit(q if n == "q" else case.args[n]) for n in names) + ")"
            plan = shape(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + stmt(qs[0])))
            run = lambda q: c.execute(stmt(q)).fetchall()
        elif mode == "bind":
            if "$Q" in case.sql:
                # (the vector written into the text, as Haystack writes it, and the filter's value bound)
                sql_of = lambda q: case.sql.replace("$Q", q)
                plan = shape(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + sql_of(qs[0]), case.args))
                run = lambda q: c.execute(sql_of(q), case.args).fetchall()
            else:
                params = lambda q: {"q": q, **case.args}
                plan = shape(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + case.sql, params(qs[0])))
                run = lambda q: c.execute(case.sql, params(q)).fetchall()
        else:
            plan = shape(r[0] for r in c.execute("EXPLAIN (COSTS OFF) " + case.sql.replace("$Q", qs[0])))
            run = lambda q: c.execute(case.sql.replace("$Q", q)).fetchall()
        t_cell = time.perf_counter()
        for q in qs:
            t = time.perf_counter()
            rows = run(q)
            ms.append((time.perf_counter() - t) * 1000)
            out.append([r[0] for r in rows])
            if time.perf_counter() - t_cell > a.cap:
                break
    return out, ms, plan


def recall(c, q, got, ref):
    """The share of the reference's rows with a distance (rows with no vector, which no index holds, left out) that
    the rows got match: rows got no farther than the reference's farthest, ties counted as matches."""
    d = dict(c.execute("SELECT id, embedding <=> %s::halfvec FROM docs WHERE id = ANY(%s)", (q, list(set(got) | set(ref)))).fetchall())
    want = [d.get(r) for r in ref if d.get(r) is not None]
    if not want:
        return 1.0
    edge = max(want) + 1e-9
    return min(1.0, sum(1 for g in set(got) if d.get(g) is not None and d[g] <= edge) / len(want))


def interval(xs, n=2000):
    """A 95% bootstrap interval of the mean of xs (2,000 resamples of the queries, a fixed seed)."""
    xs = np.asarray(xs, dtype=float)
    if len(xs) < 2:
        return float("nan"), float("nan")
    means = np.random.default_rng(0).choice(xs, (n, len(xs))).mean(axis=1)
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def equivalent(c, q, got, ref):
    """Same rows in an order the reference's distances allow: at each place the same distance (ties in any order)."""
    if got == ref:
        return True
    if len(got) != len(ref):
        return False
    d = dict(c.execute("SELECT id, embedding <=> %s::halfvec FROM docs WHERE id = ANY(%s)", (q, list(set(got) | set(ref)))).fetchall())
    same = lambda x, y: (x is None and y is None) or (x is not None and y is not None and abs(x - y) <= 1e-9)
    return len(set(got)) == len(got) and all(same(d.get(g), d.get(r)) for g, r in zip(got, ref))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["setup", "run", "stats", "nostats"])
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--nq", type=int, default=20)
    ap.add_argument("--cases", default="", help="comma-separated prefixes of case names")
    ap.add_argument("--index", default="plain", choices=list(INDEXES))
    ap.add_argument("--cap", type=float, default=90.0)
    ap.add_argument("--set", action="append", default=[], help="a SET statement for the index's connections (not the reference's), e.g. 'SET calipers.recall = 0.95'; "
                    "repeat it to run each case at each setting against one reference run")
    ap.add_argument("--refs", default="", help="a JSON file that keeps each case's reference rows (by case, mode and --nq), so that "
                    "runs on other indexes reuse them")
    a = ap.parse_args()
    if a.what == "setup":
        return setup(a)
    if a.what in ("stats", "nostats"):
        return stats(a, a.what == "stats")
    ds = Dataset("cohere-1m")
    qs = [text(ds.queries[i]) for i in range(a.nq)]
    with psycopg.connect(a.dsn, autocommit=True) as c:
        c.execute("SET client_encoding = 'UTF8'")  # (SQL_ASCII: the names would come back as bytes, and match no name below)
        have = {r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'docs'::regclass")}
        name, using = INDEXES[a.index]
        for other, _ in INDEXES.values():  # (one vector index at a time, so that the plans use the one named)
            if other != name and other in have:
                c.execute(f"DROP INDEX {other}")
        if name not in have:
            build(c, name, using)
        n_stats = c.execute("SELECT count(*) FROM pg_statistic_ext WHERE stxrelid = 'docs'::regclass").fetchone()[0]
    prefixes = [p for p in a.cases.split(",") if p]
    cases = [x for x in CASES if not prefixes or any(x.name.startswith(p) for p in prefixes)]
    summary = []
    with psycopg.connect(a.dsn, autocommit=True) as check:
        check.execute("SET client_encoding = 'UTF8'")
        sets = a.set or [""]
        cache = json.load(open(a.refs)) if a.refs and os.path.exists(a.refs) else {}
        for case in cases:
            key = f"{case.name}|{case.mode}|{a.nq}"
            if key in cache:
                ref, ref_ms, ref_plan = cache[key]
            else:
                ref, ref_ms, ref_plan = run_cell(a, case, case.mode, True, qs)
                if a.refs:
                    cache[key] = [ref, ref_ms, ref_plan]
                    with open(a.refs + ".tmp", "w") as f:
                        json.dump(cache, f)
                    os.replace(a.refs + ".tmp", a.refs)
            for a.set in sets:
                # (a statement whose text holds the vector is never run twice, so it has no generic plan)
                for mode in [case.mode] + (["generic"] if case.mode == "bind" and "$Q" not in case.sql else []):
                    got, ms, plan = run_cell(a, case, mode, False, qs)
                    n = min(len(got), len(ref))
                    differ = sum(not equivalent(check, qs[i], got[i], ref[i]) for i in range(n))
                    recs = [recall(check, qs[i], got[i], ref[i]) for i in range(n)]
                    rec = np.mean(recs) if n else float("nan")
                    lo, hi = interval(recs)
                    row = dict(case=case.name, mode=mode, index=a.index, set=a.set.replace("SET ", "") or "-", queries=n, ms=f"{statistics.median(ms):.2f}", max_ms=f"{max(ms):.1f}",
                               ref_ms=f"{statistics.median(ref_ms):.1f}", rows=f"{np.mean([len(x) for x in got]):.1f}",
                               ref_rows=f"{np.mean([len(x) for x in ref]):.1f}", differ=differ, recall=f"{rec:.4f}", recall_ci=f"{lo:.4f}-{hi:.4f}", plan=plan, ref_plan=ref_plan,
                               **({"stats": n_stats} if n_stats else {}))
                    log("frameworks", "cohere-1m/halfvec", **row)
                    summary.append(row)
    print()
    for r in summary:
        print(f"{r['case']:34} {r['mode']:8} {r['ms']:>9} ms (max {r['max_ms']:>7})  ref {r['ref_ms']:>8} ms  rows {r['rows']:>5}/{r['ref_rows']:<5} "
              f"differ {r['differ']} recall {r['recall']} ({r['recall_ci']}) {r['set'][:24]} | {r['plan'][:60]}")


if __name__ == "__main__":
    main()
