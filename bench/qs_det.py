"""Query shape's gate (pg_bitbm25 piece 3, plan Task 22): tables and single-user SQL files for
instruction counts with bitbm25's bench/det/ab.py (`STDIN=<file> postgres --single ...`).

    uv run python -m bench.qs_det setup DSN    # the tables, built on a running server
    uv run python -m bench.qs_det sql DIR      # the workload files
    uv run python -m bench.qs_det check DSN DIR  # every file runs with no error; each plans its node
    uv run python -m bench.wave ... --modules bench.qs_det  # WAVE_WORKLOADS in the per-wave gate

The gate tables are gate.py's (clean, churned, two_field, sparse_t) from synthetic-500000 at
100,000 docs; query shape's own tables are 100,000 Wikipedia docs: `docs` with one bitbm25
index on (title, body), `docs2` with one on title and one on body (the two-index workloads),
btrees on author_id and id, and `authors` (1,000 rows of query text).
"""

import itertools
import json
import pathlib
import random
import subprocess
import sys

from . import corpus, functions, ql

N = 100_000
QUERIES = 50  # the first 50 gate queries of each kind
REPS = 20  # each file runs them 20 times: 1,000 statements
PLAN_REPS = 100  # planning is cheap: 5,000 EXPLAINs a file


def _con(dsn):
    import psycopg

    c = psycopg.connect(dsn, autocommit=True)
    c.execute("SET statement_timeout = 0")
    return c


def _copy(c, table: str, cols: str, rows):
    with c.cursor().copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row(r)


def setup(dsn: str):
    c = _con(dsn)
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
    docs = list(itertools.islice(corpus.load("synthetic-500000"), N))
    titles = [" ".join(d.split()[:8]) for d in docs]
    rng = random.Random(7)
    sparse = {i for i in range(len(docs)) if rng.random() < 0.05}
    ws = "WITH (tokenizer = 'whitespace')"
    c.execute("CREATE TABLE docs_bb (id bigint PRIMARY KEY, body text NOT NULL)")
    _copy(c, "docs_bb", "id, body", enumerate(docs))
    c.execute(f"CREATE INDEX docs_bb_idx ON docs_bb USING bitbm25 (body) {ws}")
    c.execute("CREATE TABLE docs_churn AS SELECT * FROM docs_bb")
    c.execute("CREATE INDEX docs_churn_idx ON docs_churn USING bitbm25 (body) WITH (tokenizer = 'whitespace', dead_percent_threshold = 0.01)")
    c.execute("UPDATE docs_churn SET body = body WHERE id % 10 = 0")  # gate.py's churn 0.1
    c.execute("SELECT pg_stat_force_next_flush()")
    c.execute("CREATE TABLE two_field (id bigint, title text, body text)")
    _copy(c, "two_field", "id, title, body", ((i, titles[i], d) for i, d in enumerate(docs)))
    c.execute(f"CREATE INDEX two_field_idx ON two_field USING bitbm25 (title, body) {ws}")
    c.execute("CREATE TABLE sparse_t (id bigint, body text, sparse text)")
    _copy(c, "sparse_t", "id, body, sparse", ((i, d, d if i in sparse else None) for i, d in enumerate(docs)))
    c.execute(f"CREATE INDEX sparse_t_idx ON sparse_t USING bitbm25 (body, sparse) {ws}")
    # query shape's tables: Wikipedia text, a title of each doc's first 8 words, 10,000 authors
    import pyarrow.parquet as pq

    wiki = []
    for batch in pq.ParquetFile(corpus.DATA / "paradedb-wikipedia" / "corpus.parquet").iter_batches(batch_size=10_000, columns=["body"]):
        wiki.extend(batch.column(0).to_pylist())
        if len(wiki) >= N:
            break
    wiki = wiki[:N]
    _shape_tables(c, wiki)
    words = [w for b in wiki[:2_000] for w in b.split()[:3] if w.isalpha()]
    c.execute("CREATE TABLE authors (id int, topics text)")
    _copy(c, "authors", "id, topics", ((i, " ".join(rng.sample(words, 2))) for i in range(1_000)))
    c.execute("VACUUM ANALYZE")
    c.execute("CHECKPOINT")


def _shape_tables(c, texts, p: str = ""):
    """`{p}docs` with one bitbm25 index on (title, body) and `{p}docs2` with one on title and one on
    body, over `texts`: a title of each text's first 8 words, author_id = id % 10,000, btrees on
    author_id and id."""
    for t in (f"{p}docs", f"{p}docs2"):
        c.execute(f"CREATE TABLE {t} (id bigint, title text, body text, author_id int)")
        _copy(c, t, "id, title, body, author_id", ((i, " ".join(b.split()[:8]), b, i % 10_000) for i, b in enumerate(texts)))
        c.execute(f"CREATE INDEX {t}_author ON {t} (author_id)")
        c.execute(f"CREATE INDEX {t}_id ON {t} (id)")
    c.execute(f"CREATE INDEX {p}docs_tb ON {p}docs USING bitbm25 (title, body)")
    c.execute(f"CREATE INDEX {p}docs2_title ON {p}docs2 USING bitbm25 (title)")
    c.execute(f"CREATE INDEX {p}docs2_body ON {p}docs2 USING bitbm25 (body)")


def _queries(kind: str) -> list[list[str]]:
    qs = [json.loads(line) for line in open(corpus.DATA / "synthetic-500000" / "queries.jsonl")]
    return [q["terms"] for q in qs if q["kind"] == kind][:QUERIES]


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def workloads() -> dict:
    """{name: [statement]} for the judged workloads (each statement once; files repeat them)."""
    out = {}
    for kind, join in (("or", " OR "), ("and", " ")):
        texts = [join.join(t) for t in _queries(kind)]
        for table in ("docs_bb", "docs_churn"):
            side = "clean" if table == "docs_bb" else "churned"
            out[f"top10-{kind}-{side}"] = [f"SELECT id FROM {table} WHERE body ==> {_lit(t)} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;" for t in texts]
            out[f"count-{kind}-{side}"] = [f"SELECT count(*) FROM {table} WHERE body ==> {_lit(t)};" for t in texts]
    ors = [" OR ".join(t) for t in _queries("or")]
    out["two-field-order"] = [f"SELECT id FROM two_field WHERE title ==> {_lit(t)} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;" for t in ors]
    out["two-field-other"] = [f"SELECT id FROM two_field WHERE body ==> {_lit(t)} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;" for t in ors]
    out["sparse"] = [f"SELECT id FROM sparse_t WHERE sparse ==> {_lit(t)} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;" for t in ors]
    return out


def reported() -> dict:
    """Query shape's own workloads (measured at head, reported; base equivalents where one runs)."""
    ws = [t for t in _queries("or") if len(t) >= 2]
    w = lambda f: [f(t) for t in ws]
    out = {
        "qs-boost": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit(t[0] + '^2 ' + t[1])} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-boost-base": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit(t[0] + ' ' + t[1])} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-negboost": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit('(' + t[0] + ' ' + t[1] + ')^-0.5')} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-const": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit(t[0] + '^=1')} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-const-base": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit(t[0])} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-atleast": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit('AT LEAST 2 OF [' + ' '.join(t[:4]) + ']')} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-atleast-base": w(lambda t: f"SELECT id FROM docs_bb WHERE body ==> {_lit(' OR '.join(t[:4]))} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"),
        "qs-two-index-or": ["SELECT id FROM docs2 WHERE title ==> 'history' OR body ==> 'history' ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-one-index-or": ["SELECT id FROM docs WHERE title ==> 'history' OR body ==> 'history' ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-two-index-and": ["SELECT id FROM docs2 WHERE title ==> 'history' AND body ==> 'war' ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-btree-and": ["SELECT id FROM docs WHERE body ==> 'history' AND author_id = 42 ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-btree-or": ["SELECT id FROM docs WHERE body ==> 'history' OR id = 7 ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        # the same two with bitbm25.enable_index_probe set on (the default since ruling 23)
        "qs-btree-and-on": ["SELECT id FROM docs WHERE body ==> 'history' AND author_id = 42 ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-btree-or-on": ["SELECT id FROM docs WHERE body ==> 'history' OR id = 7 ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-any": ["SELECT id FROM docs WHERE body ==> ANY (ARRAY['history', 'war', 'city', 'river', 'music']) ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-lateral": ["SELECT a.id, s.id FROM authors a CROSS JOIN LATERAL (SELECT p.id FROM docs p WHERE p.body ==> a.topics ORDER BY bitbm25.score(p.ctid) DESC LIMIT 3) s;"],
        "qs-dismax-one": ["SELECT id FROM docs WHERE bitbm25.disjunction_max(ARRAY[title ==> 'history', body ==> 'history'], 0.1) ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
        "qs-dismax-two": ["SELECT id FROM docs2 WHERE bitbm25.disjunction_max(ARRAY[title ==> 'history', body ==> 'history'], 0.1) ORDER BY bitbm25.score(ctid) DESC LIMIT 10;"],
    }
    # ruling 23: a btree conjunct at 0.01% (author_id = 42: 10 rows) and at 50%, top 10 and count,
    # with bitbm25.enable_index_probe on and off (each file sets it first)
    words = ["history", "war", "city", "river", "music"]
    for sel, cond in (("eq", "author_id = 42"), ("lt", "author_id < 5000")):
        top = [f"SELECT id FROM docs WHERE body ==> {_lit(x)} AND {cond} ORDER BY bitbm25.score(ctid) DESC LIMIT 10;" for x in words]
        cnt = [f"SELECT count(*) FROM docs WHERE body ==> {_lit(x)} AND {cond};" for x in words]
        for name, stmts in ((f"qs-probe-{sel}-top10", top), (f"qs-probe-{sel}-count", cnt)):
            out[name] = stmts
            out[name + "-off"] = stmts
    return out


# The per-wave gate's (`bench/wave.py --modules bench.qs_det`): the judged query-shape workloads over
# the gate's corpus (`qs_docs`, `qs_docs2`: `_shape_tables`; author_id = 42 is 0.01% of rows,
# author_id < 5000 half), the probe at its default; and the TINQL span rows that read about 1.010 by
# instruction count (ledger Task 22 and round 2's gate) over `fn_docs`, their words the query's.
TOP = "ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
_DISMAX = "bitbm25.disjunction_max(ARRAY[title ==> %s, body ==> %s], 0.1)"
WAVE_WORKLOADS = [
    ("qs-two-index-or", f"SELECT id FROM qs_docs2 WHERE title ==> %s OR body ==> %s {TOP}"),
    ("qs-two-index-and", f"SELECT id FROM qs_docs2 WHERE title ==> %s AND body ==> %s {TOP}"),
    ("qs-one-index-or", f"SELECT id FROM qs_docs WHERE title ==> %s OR body ==> %s {TOP}"),
    ("qs-dismax-one", f"SELECT id FROM qs_docs WHERE {_DISMAX} {TOP}"),
    ("qs-dismax-two", f"SELECT id FROM qs_docs2 WHERE {_DISMAX} {TOP}"),
    ("qs-btree-or", f"SELECT id FROM qs_docs WHERE body ==> %s OR id = 7 {TOP}"),
] + [
    (f"qs-probe-{sel}-{kind}", f"SELECT id FROM qs_docs WHERE body ==> %s AND {cond} {TOP}" if kind == "top10"
     else f"SELECT count(*) FROM qs_docs WHERE body ==> %s AND {cond}")
    for sel, cond in (("eq", "author_id = 42"), ("lt", "author_id < 5000")) for kind in ("top10", "count")
] + [
    ("tin/allof5-near10/top10", ql.on_fn_docs("top10", r"ALL OF [\1 \2 \3 \4 \5] NEAR/10 \1")),
    ("tin/then0-then3/count", ql.on_fn_docs("count", r"\1 THEN/0 \2 THEN/3 \3")),
    ("tin/slop2/top10", ql.on_fn_docs("top10", r'"\1 \2"~2')),
    ("tin/near10-in-first100/top10", ql.on_fn_docs("top10", r"(\1 NEAR/10 \2) IN FIRST 100 WORDS")),
    # bench_v2's: the second word's first three letters
    ("tin/phrase-prefix/count", ql.on_fn_docs("count", r'"\1 [\2*]"', r"^(\S+) OR (\S{1,3})\S* OR .*$")),
]


def WAVE_SETUP(con, docs, side: str) -> None:
    """`qs_docs` and `qs_docs2` over the gate's corpus, and `fn_docs` for the TINQL rows, once."""
    functions.WAVE_SETUP(con, docs, side)
    if con.execute("SELECT to_regclass('qs_docs2_body') IS NOT NULL").fetchone()[0]:
        return
    con.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
    con.execute("DROP TABLE IF EXISTS qs_docs, qs_docs2")
    _shape_tables(con, docs, "qs_")
    con.execute("VACUUM ANALYZE qs_docs, qs_docs2")
    con.execute("CHECKPOINT")


PROBE_OFF = "SET bitbm25.enable_index_probe = off;\n"
PROBE_ON = "SET bitbm25.enable_index_probe = on;\n"


def _probe(name: str) -> str:
    """The setting a workload's files begin with: ruling 23's runs and the `-on` ones set it."""
    if name.endswith("-off"):
        return PROBE_OFF
    if name.startswith("qs-probe-") or name.endswith("-on"):
        return PROBE_ON
    return ""


def sql(dirname: str):
    d = pathlib.Path(dirname)
    d.mkdir(parents=True, exist_ok=True)
    for name, stmts in {**workloads(), **reported()}.items():
        reps = REPS if len(stmts) > 1 else REPS * QUERIES  # a one-statement workload: 1,000 runs too
        first = _probe(name)
        (d / f"{name}.sql").write_text(first + "\n".join(stmts * reps) + "\n")
        (d / f"{name}.open.sql").write_text(first + stmts[0] + "\n")
        plans = [f"EXPLAIN (COSTS OFF) {s}" for s in stmts]
        (d / f"plan-{name}.sql").write_text("\n".join(plans * (PLAN_REPS * (QUERIES if len(stmts) == 1 else 1))) + "\n")
        (d / f"plan-{name}.open.sql").write_text(plans[0] + "\n")
    # a residual with no bitmap source (two_field has no btree): must plan as before
    stmts = [f"EXPLAIN (COSTS OFF) SELECT id FROM two_field WHERE body ==> {_lit(' OR '.join(t))} AND id > 3;" for t in _queries("or")]
    (d / "plan-residual.sql").write_text("\n".join(stmts * PLAN_REPS) + "\n")
    (d / "plan-residual.open.sql").write_text(stmts[0] + "\n")
    (d / "build.sql").write_text("REINDEX INDEX docs_bb_idx;\n")
    (d / "build.open.sql").write_text("SELECT 1;\n")


MULTI = "Custom Scan (bitbm25 multi)"  # several indexes in one scan (round 2: intersect, union)


# the node each workload measures (judged workloads: the single-index scan; docs2's: the multi scan)
def _node(name: str) -> str | None:
    if name.startswith("count-"):
        return "bitbm25 count"
    if name.startswith("qs-two-index") or name == "qs-dismax-two":
        return MULTI
    if name.startswith(("top10-", "two-field", "sparse", "qs-")):
        return "Custom Scan (bitbm25"
    return None


def check(dsn: str, dirname: str, which: str = "all"):
    """`which` = judged: the judged workloads only (the branch point lacks query shape's SQL)."""
    d = pathlib.Path(dirname)
    bad = []
    judged = set(workloads()) | {"residual", "build"}
    for f in sorted(d.glob("*.open.sql")):
        if which == "judged" and f.name.removesuffix(".open.sql").removeprefix("plan-") not in judged:
            continue
        r = subprocess.run(["psql", dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(f)], capture_output=True, text=True)
        if r.returncode != 0:
            bad.append(f"{f.name}: {r.stderr.strip()[:300]}")
    c = _con(dsn)
    for name, stmts in ({**workloads(), **reported()} if which != "judged" else workloads()).items():
        want = _node(name)
        c.execute(_probe(name) or "RESET bitbm25.enable_index_probe")
        plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN (COSTS OFF) {stmts[0]}").fetchall())
        if want and want not in plan:
            bad.append(f"{name}: no {want!r} in\n{plan}")
    if bad:
        sys.exit("\n".join(bad))
    print("ok")


if __name__ == "__main__":
    cmd, *args = sys.argv[1:]
    {"setup": setup, "sql": sql, "check": check}[cmd](*args)
