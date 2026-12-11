"""The SQL oracle for pg_bitbm25's predicate trees (bitbm25 foundation plan 0b, Task 18).

Each `==>` is answered by an independent leaf oracle in Python (BM25 over the heap's own texts),
loaded into a temp table `l<i>(id, m, s)`; everything else (filters, NULLs, NOT, sorting,
aggregates) is Postgres's own evaluation over a materialized heap scan that gets no bitbm25 path.
The oracle statement and the extension's statement run in one REPEATABLE READ transaction, so
both see one snapshot.
"""

import dataclasses
import datetime
import decimal
import math
import random
import re
import uuid
from collections import Counter

import numpy as np
import psycopg

from . import tinql

VOCAB = [f"w{i}" for i in range(300)]
K1, B = 1.2, 0.75
REL = 1e-5  # the engine's own ranking tolerance (each term in f32), as check_ranking allows
FIELDS = ["title", "body", "tags", "meta->>'color'"]


# ---- the leaf oracle ----


def tokens(value) -> list[str]:
    """A field value's terms: whitespace tokens, a text[]'s elements one after another."""
    if isinstance(value, list):
        return [t for e in value if e is not None for t in e.split()]
    return value.split()


def field_len(value) -> int:
    return len(tokens(value))


def leaf_scores(values: dict, query: str | None, gaps: str = "collapse", transpositions: bool = False, an: tinql.Analysis = tinql.PLAIN) -> dict:
    """{id: (truth, score)} for `field ==> query` over a field's values (None: NULL): the query read
    as TINQL by `bench.tinql` (written from the query-language spec, not the engine), both sides
    analyzed with the field's analysis `an`, positions placed by the field's `gaps`, fuzzy swaps
    costing 1 when `transpositions`. BM25 with the field's
    own N, average length and df over its non-NULL values, Lucene idf, k1 1.2, b 0.75, over the
    leaf's scoring terms present in the row; contributions summed in f64. A term written n times
    weighs n, and a boosted occurrence its boost (TIN's additive rule, query-shape spec); a whole
    text's `(q)^=c` scores c. NULL field or NULL query: UNKNOWN (None); no match: False."""
    if query is None:
        return {i: (None, 0.0) for i in values}
    q, constant = tinql.compile_leaf(query, an, gaps)
    weight = tinql.scoring_weights(q)
    rows = {i: tinql.row_of(v, gaps, an) for i, v in values.items()}
    present = [r for r in rows.values() if r is not None]
    n = len(present)
    avg = sum(r.n for r in present) / n if n else 0.0
    df = Counter(t for r in present for t in r.pos if t in weight)
    out = {}
    for i, r in rows.items():
        if r is None:
            out[i] = (None, 0.0)
            continue
        if not tinql.matches(q, r, transpositions):
            out[i] = (False, 0.0)
            continue
        if constant is not None:  # `(q)^=c`: the leaf scores c wherever q matches
            out[i] = (True, constant)
            continue
        s = 0.0
        for t, w in weight.items():
            tf = len(r.pos.get(t, ()))
            if tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * w
                s += idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * r.n / avg))
        out[i] = (True, s)
    return out


def any_leaf(values: dict, elements: list | None, gaps: str = "collapse", transpositions: bool = False, an: tinql.Analysis = tinql.PLAIN) -> dict:
    """{id: (truth, score)} for `field ==> ANY (elements)`, SQL's `= ANY` three values (query-shape
    spec): a NULL array is UNKNOWN on every row; an empty one FALSE on every row (NULL fields too);
    else TRUE where the OR of the non-NULL elements matches, otherwise UNKNOWN where the field is
    NULL or an element is NULL, else FALSE. A TRUE row scores as the OR of the elements, one leaf
    (its terms weighed by the additive rule)."""
    if elements is None:
        return {i: (None, 0.0) for i in values}
    if not elements:
        return {i: (False, 0.0) for i in values}
    kept = [e for e in elements if e is not None]
    whole = leaf_scores(values, " OR ".join(f"({e})" for e in kept), gaps, transpositions, an) if kept else {i: (False, 0.0) for i in values}
    out = {}
    for i, v in values.items():
        t, sc = whole[i]
        if t:
            out[i] = (True, sc)
        else:
            out[i] = (None if v is None or len(kept) < len(elements) else False, 0.0)
    return out


def score_of(contribs: list[float]) -> np.float32:
    """A row's score: one f64 sum rounded once to f32 (spec "Statistics and scoring")."""
    return np.float32(sum(contribs))


# ---- statements ----


@dataclasses.dataclass
class Spec:
    name: str
    rows: int
    icu: bool
    gaps: str = "collapse"  # the index's position_gaps
    transpositions: bool = False  # bitbm25.fuzzy_transposition_cost = 1
    several: bool = False  # one bitbm25 index per searched column (query shape: several indexes)
    cv: bool = False  # the covering surface's table (make_cv_table) and statements
    layout: str = "plain"  # LAYOUTS
    # partitioned with per-partition statistics: each partition's id range [lo, hi), whose rows
    # alone a leaf's statistics count (each partition's index is its own collection)
    parts: tuple = ()


@dataclasses.dataclass
class Stmt:
    kind: str  # topk_score | topk_cols | count | agg | cv
    where: str  # SQL with {L0}, {L1}, ... where the leaves go
    leaves: list  # [(field expression, query text or None)]
    k: int | None = 10
    group: str | None = None
    # kind cv: shape agg (grouped aggregates) or win (OVER () beside an ordered LIMIT, or none);
    # cols [(select item, tag)] (tags: _cv_agg, _cv_norm); tail the GROUP BY / HAVING / WINDOW / ORDER BY
    shape: str = ""
    cols: list = dataclasses.field(default_factory=list)
    tail: str = ""
    offset: int = 0


def _q(text: str | None) -> str:
    # NULL query text as an InitPlan's value: a NULL constant would be folded away by Postgres
    # (`a ==> NULL::text` is NULL, and WHERE simplifies `x AND NULL`), taking its siblings with it
    return "(SELECT NULL::text)" if text is None else "'" + text.replace("'", "''") + "'"


def _parts(stmt: Stmt, score: str, idcol: str):
    """(select list, order by, group by) for a statement kind."""
    if stmt.kind == "count":
        return "count(*)", "", ""
    if stmt.kind == "agg":
        g = f"{stmt.group}, " if stmt.group else ""
        return f"{g}count(*), sum(n), min(price), max(d)", "", f" GROUP BY {stmt.group}" if stmt.group else ""
    if stmt.kind == "topk_score":
        return f"{idcol}, {score}, n", f" ORDER BY 2 DESC, n, {idcol} LIMIT {stmt.k}", ""
    return f"{idcol}, n, price", f" ORDER BY n DESC NULLS LAST, price, {idcol} LIMIT {stmt.k}", ""


def _leaf(f: str, q) -> str:
    """The extension's `==>` for a leaf: a query text, or a list of elements as `==> ANY`."""
    if isinstance(q, list):
        return f"{f} ==> ANY (ARRAY[{', '.join('NULL' if e is None else _q(e) for e in q)}]::text[])"
    return f"{f} ==> {_q(q)}"


def extension_sql(stmt: Stmt, table: str = "t", limit: bool = True) -> str:
    where = stmt.where.format(**{f"L{i}": _leaf(f, q) for i, (f, q) in enumerate(stmt.leaves)})
    sel, order, group = _parts(stmt, "bitbm25.score(ctid)", "id")
    if not limit:
        order = ""
    return f"SELECT {sel} FROM {table} WHERE {where}{group}{order}"


def oracle_sql(stmt: Stmt, table: str = "t", limit: bool = True) -> str:
    where = stmt.where.format(**{f"L{i}": f"l{i}.m" for i in range(len(stmt.leaves))})
    score = "(" + " + ".join(f"coalesce(CASE WHEN l{i}.m THEN l{i}.s END, 0)" for i in range(len(stmt.leaves))) + ")::real" if stmt.leaves else "0::real"
    sel, order, group = _parts(stmt, score, "h.id")
    if not limit:
        order = ""
    joins = "".join(f" LEFT JOIN l{i} ON l{i}.id = h.id" for i in range(len(stmt.leaves)))
    return f"WITH h AS MATERIALIZED (SELECT ctid AS c, * FROM {table}) SELECT {sel} FROM h{joins} WHERE {where}{group}{order}"


FILTERS = [
    lambda r: f"n > {r.randint(-500, 500)}",
    lambda r: f"n BETWEEN {r.randint(-800, 0)} AND {r.randint(0, 800)}",
    lambda r: "n IS NULL",
    lambda r: f"big < {r.randint(-(2**62), 2**62)}",
    lambda r: f"price >= {r.randint(0, 9000) / 10}",
    lambda r: f"v > {r.choice(['0', '-0', '1.5', '''-'Infinity'::float8''', '''-'NaN'::float8'''])}",
    lambda r: f"d < date '2020-01-01' + {r.randint(0, 400)}",
    lambda r: f"at >= timestamptz '2020-01-01 00:00+00' + interval '{r.randint(0, 9000)} hours'",
    lambda r: f"flag = {r.choice(['true', 'false'])}",
    lambda r: "flag IS NULL",
    lambda r: f"category = '{r.choice(['alpha', 'beta', 'Delta'])}'",
    lambda r: f"category IN ('alpha', '{r.choice(['beta', 'gamma'])}')",
    lambda r: "category LIKE 'ga%'",
    lambda r: f"category_c > '{r.choice(['Delta', 'beta'])}'",
    lambda r: "u IS NOT NULL",
    lambda r: f"during && tstzrange(timestamptz '2020-01-01 00:00+00' + interval '{r.randint(0, 300)} days', NULL)",
    lambda r: f"(meta->>'n')::int > {r.randint(-50, 50)}",
    lambda r: f"(meta->>'n')::bigint > {r.randint(-50, 50)}",
    lambda r: f"price IN ({r.randint(0, 9000) / 10}, {r.randint(0, 9000) / 1000 + 0.0001}, 1.001)",
    lambda r: f"price < {r.choice(['1e40', '100.0005', '(SELECT 50.5)'])}",
    lambda r: f"tiny < {r.randint(0, 99) / 100000}",
]
WORDS = VOCAB[:40]  # common enough to match


def _query(rng: random.Random) -> str | None:
    if rng.random() < 0.08:
        return None
    a, b = rng.sample(WORDS, 2)
    return rng.choice([a, f"{a} {b}", f"{a} OR {b}"])


def _elements(rng: random.Random) -> list:
    """An `==> ANY` array: empty, or 1-3 elements, a NULL among them now and then."""
    if rng.random() < 0.1:
        return []
    return [None if rng.random() < 0.15 else rng.choice(WORDS) for _ in range(rng.randint(1, 3))]


def random_stmt(rng: random.Random, spec: Spec) -> Stmt:
    """1–3 leaves and 0–3 filters under AND/OR, NOT over single atoms only (a leaf a passing NOT
    rejects contributes nothing either way), plus a residual on `note` half the time. On a
    table with several indexes, a leaf is an `==> ANY` a quarter of the time. On a covering table
    (`spec.cv`): random_cv_stmt."""
    if spec.cv:
        return random_cv_stmt(rng, spec)
    leaves = [(rng.choice(FIELDS), _elements(rng) if spec.several and rng.random() < 0.25 else _query(rng)) for _ in range(rng.randint(1, 3))]
    atoms = [f"{{L{i}}}" for i in range(len(leaves))] + [rng.choice(FILTERS)(rng) for _ in range(rng.randint(0, 3))]
    if spec.icu and rng.random() < 0.2:
        atoms.append(f"category_ci = '{rng.choice(['ALPHA', 'beta'])}'")
    rng.shuffle(atoms)
    atoms = [f"NOT ({a})" if rng.random() < 0.2 else f"({a})" for a in atoms]
    where = atoms[0]
    for a in atoms[1:]:
        where = f"({where} {rng.choice(['AND', 'OR'])} {a})"
    if rng.random() < 0.5:
        where = f"{where} AND {rng.choice(['note = ' + chr(39) + 'x' + chr(39), 'note IS NOT NULL'])}"
    kind = rng.choice(["topk_score", "topk_cols", "count", "agg"])
    group = rng.choice([None, "category", "flag", "n"]) if kind == "agg" else None
    return Stmt(kind=kind, where=where, leaves=leaves, k=rng.choice([5, 10, 20]), group=group)


# ---- the table ----


def _text(rng: random.Random):
    r = rng.random()
    if r < 0.10:
        return None
    if r < 0.12:
        return ""
    return " ".join(rng.choices(VOCAB, weights=[1 / (i + 1) for i in range(len(VOCAB))], k=rng.randint(3, 25)))


# Execution and scale, Part C (C7): the same statements over other layouts of the same rows.
# plain: one table, one index. partitioned: 4 range partitions by id, a partitioned index, each
# partition scored by its own statistics; partitioned-global: the same table under
# bitbm25.partition_statistics = global, scored over every row; partition_by: one index clustered
# by the covered int `n` (NULLs in a range of their own); parallel: built by 2 workers (asserted
# from the build NOTICE) and queried with workers forced.
LAYOUTS = ("plain", "partitioned", "partitioned-global", "partition_by", "parallel")
# Every bitbm25.enable_* execution switch (registered off until the wave gate), each run once on.
SWITCHES = ["bitbm25.enable_read_stream", "bitbm25.enable_index_only", "bitbm25.enable_join_limit_hint", "bitbm25.enable_pending_reuse"]
FORCE_PARALLEL = [
    "max_parallel_workers_per_gather = 2", "parallel_setup_cost = 0", "parallel_tuple_cost = 0", "min_parallel_table_scan_size = 0",
    "bitbm25.max_parallel_workers = 2", "bitbm25.parallel_min_matches = 0",
]


def partition_bounds(rows: int, n: int = 4) -> tuple:
    """`n` id ranges [lo, hi) of about equal rows over ids 1..rows."""
    cuts = [1 + rows * k // n for k in range(n + 1)]
    return tuple((cuts[k], cuts[k + 1]) for k in range(n))


def session(con, spec: Spec, switches: bool = False):
    """The connection's settings for `spec`'s layout, with every enable_* switch on or reset."""
    con.execute(f"SET bitbm25.partition_statistics = {'global' if spec.layout == 'partitioned-global' else 'partition'}")
    for s in FORCE_PARALLEL:
        con.execute(f"SET {s}" if spec.layout == "parallel" else f"RESET {s.split(' = ')[0]}")
    for s in SWITCHES:
        con.execute(f"SET {s} = {'on' if switches else 'off'}")


def make_table(con, name: str, seed: int, rows: int, several: bool = False, layout: str = "plain") -> Spec:
    assert layout in LAYOUTS and (layout == "plain" or not several), layout
    rng = random.Random(seed)
    icu = bool(con.execute("SELECT count(*) FROM pg_collation WHERE collprovider = 'i'").fetchone()[0])
    if icu:
        con.execute("CREATE COLLATION IF NOT EXISTS bench_ci (provider = icu, locale = 'und-u-ks-level2', deterministic = false)")
    ci = 'COLLATE "bench_ci"' if icu else ""
    con.execute(f"DROP TABLE IF EXISTS {name}")
    partitioned = layout.startswith("partitioned")
    con.execute(
        f"""CREATE TABLE {name} (id bigint, title text, body text, tags text[], category text, category_c text COLLATE "C",
            category_ci text {ci}, n int4, big int8, price numeric(12,3), huge numeric(1,-100), tiny numeric(2,5), v float8,
            at timestamptz, d date, flag bool, u uuid, during tstzrange, meta jsonb, note text){' PARTITION BY RANGE (id)' if partitioned else ''}"""
    )
    parts = partition_bounds(rows) if partitioned else ()
    for k, (lo, hi) in enumerate(parts):
        con.execute(f"CREATE TABLE {name}_p{k} PARTITION OF {name} FOR VALUES FROM ({'MINVALUE' if k == 0 else lo}) TO ({'MAXVALUE' if k == len(parts) - 1 else hi})")
    t0 = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
    vals = []
    for i in range(1, rows + 1):
        cat = rng.choice(["alpha", "beta", "gamma", "Delta", "ALPHA", None])
        tags = None if rng.random() < 0.1 else [rng.choice(VOCAB[:50]) + (" " + rng.choice(VOCAB[:50]) if rng.random() < 0.3 else "") for _ in range(rng.randint(0, 4))]
        v = rng.choice([None, float("nan"), float("inf"), float("-inf"), 0.0, -0.0] + [rng.uniform(-10, 10)] * 6)
        at = rng.choice(["infinity", "-infinity"] if rng.random() < 0.03 else [(t0 + datetime.timedelta(hours=rng.randint(0, 9000))).isoformat()])
        lo = t0 + datetime.timedelta(days=rng.randint(0, 300))
        during = rng.choice(["empty", f"[{lo.isoformat()},)", f"[{lo.isoformat()},{(lo + datetime.timedelta(days=9)).isoformat()})"])
        meta = {"color": rng.choice(VOCAB[:30]), "n": rng.randint(-100, 100), "x": rng.choice([rng.randint(0, 9), "s"])}
        if rng.random() < 0.1:
            del meta["color"]
        vals.append((
            i, _text(rng), _text(rng), tags, cat, cat, cat,
            None if rng.random() < 0.05 else rng.randint(-1000, 1000),
            rng.randint(-(2**62), 2**62),
            decimal.Decimal(rng.randint(0, 9_999_999)) / 1000,
            None if rng.random() < 0.7 else decimal.Decimal(f"{rng.randint(1, 9)}E+100"),
            decimal.Decimal(rng.randint(0, 99)) / 100000,
            v, at, (datetime.date(2020, 1, 1) + datetime.timedelta(days=rng.randint(0, 400))),
            rng.choice([True, False, None]), uuid.UUID(int=rng.getrandbits(128)) if rng.random() < 0.9 else None,
            during, psycopg.types.json.Jsonb(meta), rng.choice(["x", "y", None]),
        ))
    with con.cursor() as cur:
        cur.executemany(f"INSERT INTO {name} VALUES ({', '.join(['%s'] * 20)})", vals)
    if several:
        # a bitbm25 index per searched column (the filters are Postgres's), and btree indexes
        for col in ["title", "body", "tags", "meta"]:
            con.execute(f"CREATE INDEX {name}_{col} ON {name} USING bitbm25 ({col}) WITH (tokenizer = 'whitespace')")
        con.execute(f"CREATE INDEX {name}_n ON {name} (n)")
        con.execute(f"CREATE INDEX {name}_category ON {name} (category)")
    else:
        # parallel: four segments (a row scan plans a worker fewer than the index's parts)
        opts = "tokenizer = 'whitespace'" + {"partition_by": ", partition_by = 'n', target_segment_count = 4", "parallel": ", target_segment_count = 4"}.get(layout, "")
        notices = []
        if layout == "parallel":
            con.execute(f"ALTER TABLE {name} SET (parallel_workers = 2)")
            con.execute("SET max_parallel_maintenance_workers = 2")
            con.execute("SET maintenance_work_mem = '96MB'")  # Postgres plans a worker per 32 MB
            con.execute("SET bitbm25.build_summary_min_duration = 0")
            def heard(d):
                notices.append(d.message_primary or "")

            con.add_notice_handler(heard)
        con.execute(
            f"""CREATE INDEX {name}_idx ON {name} USING bitbm25 (title, body, tags, category bitbm25_keyword_ops,
                category_c bitbm25_keyword_ops, category_ci bitbm25_keyword_ops, n, big, price, huge, tiny, v, at, d, flag, u,
                during, meta) WITH ({opts})"""
        )
        if layout == "parallel":
            con.remove_notice_handler(heard)
            con.execute("RESET max_parallel_maintenance_workers")
            con.execute("RESET maintenance_work_mem")
            con.execute("RESET bitbm25.build_summary_min_duration")
            built = [t for t in notices if t.startswith("bitbm25 build:")]
            assert built and ", 2 workers," in built[-1], f"a build by two workers: {notices}"
    con.execute(f"ANALYZE {name}")
    return Spec(name, rows, icu, several=several, layout=layout, parts=parts if layout == "partitioned" else ())


def layout_scores(values: dict, query, spec: Spec) -> dict:
    """A leaf's oracle answer over `values` (id -> field value) under `spec`'s layout: over every
    row, or, partitioned with per-partition statistics, each partition's rows scored alone."""
    score = any_leaf if isinstance(query, list) else leaf_scores
    if not spec.parts:
        return score(values, query, spec.gaps, spec.transpositions)
    out = {}
    for lo, hi in spec.parts:
        out.update(score({i: v for i, v in values.items() if lo <= i < hi}, query, spec.gaps, spec.transpositions))
    return out


def load_leaves(con, spec: Spec, stmt: Stmt):
    """Each leaf's oracle answer over the heap as the current snapshot sees it, in temp table l<i>."""
    for i, (field, query) in enumerate(stmt.leaves):
        values = dict(con.execute(f"SELECT id, {field} FROM {spec.name}").fetchall())
        scores = layout_scores(values, query, spec)
        con.execute(f"CREATE TEMP TABLE l{i} (id bigint, m bool, s float8) ON COMMIT DROP")
        with con.cursor().copy(f"COPY l{i} (id, m, s) FROM STDIN") as cp:
            for id_, (m, s) in scores.items():
                cp.write_row((id_, m, s))


# ---- comparison ----


def same_ordered(got: list, want: list, limit: int) -> bool:
    """`got` and `want` as (id, sort key) in order: equal tie group by tie group (groups of rows
    equal on every sort key as sets, in order), the group the limit cuts as a subset."""
    if len(got) != min(limit, len(want)):
        return False
    groups = []
    for id_, key in want:
        if groups and groups[-1][0] == key:
            groups[-1][1].add(id_)
        else:
            groups.append((key, {id_}))
    at = 0
    for _, ids in groups:
        if at >= len(got):
            break
        part = {g for g, _ in got[at : at + len(ids)]}
        if at + len(ids) <= len(got):
            if part != ids:
                return False
        elif not part <= ids:
            return False
        at += len(ids)
    return True


def _norm(row):
    return tuple("NaN" if isinstance(x, float) and math.isnan(x) else (0.0 if x == 0 and isinstance(x, float) else x) for x in row)


def compare(con, stmt: Stmt, spec: Spec, scores_valid: bool):
    """Raises AssertionError, naming the statement, when the extension and the oracle differ."""
    if stmt.kind == "cv":
        return compare_cv(con, stmt, spec, scores_valid)
    name = spec.name
    ctx = f"{extension_sql(stmt, name)}\n-- oracle: {oracle_sql(stmt, name)}"
    with con.transaction():
        con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        load_leaves(con, spec, stmt)
        if stmt.kind in ("count", "agg"):
            ours = sorted(map(_norm, con.execute(extension_sql(stmt, name)).fetchall()), key=repr)
            want = sorted(map(_norm, con.execute(oracle_sql(stmt, name)).fetchall()), key=repr)
            assert ours == want, f"{ctx}\nours {ours[:5]}\nwant {want[:5]}"
            return
        if stmt.kind == "topk_cols":
            ours = [(r[0], (r[1], r[2])) for r in con.execute(extension_sql(stmt, name)).fetchall()]
            want = [(r[0], (r[1], r[2])) for r in con.execute(oracle_sql(stmt, name, limit=False) + " ORDER BY n DESC NULLS LAST, price, h.id").fetchall()]
            assert same_ordered(ours, want, stmt.k), f"{ctx}\nours {ours}\nwant {want[: stmt.k + 3]}"
            return
        if not scores_valid:
            # membership doesn't depend on statistics: the match sets
            plain = dataclasses.replace(stmt, kind="topk_cols")
            ours = {r[0] for r in con.execute(extension_sql(plain, name, limit=False)).fetchall()}
            want = {r[0] for r in con.execute(oracle_sql(plain, name, limit=False)).fetchall()}
            assert ours == want, f"{ctx}\nonly ours {sorted(ours - want)[:10]}\nonly oracle {sorted(want - ours)[:10]}"
            return
        ours = con.execute(extension_sql(stmt, name)).fetchall()  # (id, score, n)
        want = con.execute(oracle_sql(stmt, name, limit=False) + " ORDER BY 2 DESC, n, h.id").fetchall()
        score = {r[0]: r[1] for r in want}
        for id_, s, _ in ours:
            assert id_ in score and abs(s - score[id_]) <= REL * max(abs(score[id_]), 1e-30), f"{ctx}\nid {id_}: {s} vs {score.get(id_)}"
        keyed = [(-s, (n is None, n), id_) for id_, s, n in ours]
        assert keyed == sorted(keyed), f"{ctx}\nnot in its own order: {ours}"
        if want:
            kth = want[min(stmt.k, len(want)) - 1][1]
            near = lambda s: abs(s - kth) <= REL * max(abs(kth), 1e-30)
            must = {r[0] for r in want[: stmt.k] if not near(r[1])}
            may = {r[0] for r in want if r[1] >= kth or near(r[1])}
            got = {r[0] for r in ours}
            assert must <= got <= may and len(got) == min(stmt.k, len(want)), f"{ctx}\nours {ours}\nwant {want[: stmt.k + 3]}"
        else:
            assert not ours, ctx


def run(dsn: str, seeds, rows: int, statements: int = 50, concurrent: bool = False, several: bool = False, layout: str = "plain", switches: bool = False):
    """`statements` random statements on a fresh table per seed, each compared. With
    `concurrent`, a second connection updates and deletes rows between comparisons: the index's
    statistics then count row versions the heap oracle doesn't see, so scores aren't compared.
    `layout` (LAYOUTS) builds the table and sets the session for it; `switches` turns every
    bitbm25.enable_* switch on."""
    with psycopg.connect(dsn, autocommit=True) as con, psycopg.connect(dsn, autocommit=True) as writer:
        for seed in seeds:
            rng = random.Random(seed)
            spec = make_table(con, f"so_{seed}", seed, rows, several, layout)
            session(con, spec, switches)
            if layout == "parallel":
                plan = "\n".join(r[0] for r in con.execute(f"EXPLAIN SELECT id FROM {spec.name} WHERE body ==> 'w1 OR w2' ORDER BY bitbm25.score(ctid) DESC LIMIT 10").fetchall())
                assert "Workers Planned: 2" in plan, plan
            for _ in range(statements):
                if concurrent:
                    ids = [rng.randint(1, rows) for _ in range(20)]
                    writer.execute(f"UPDATE {spec.name} SET n = n + 1, body = coalesce(body, '') || ' w1' WHERE id = ANY(%s)", [ids[:15]])
                    writer.execute(f"DELETE FROM {spec.name} WHERE id = ANY(%s)", [ids[15:]])
                compare(con, random_stmt(rng, spec), spec, scores_valid=not concurrent)
            con.execute(f"DROP TABLE {spec.name}")


# ---- the covering surface (covering plan Task 14's SQL oracle; revision A2's B9) ----
#
# Aggregates with 0–3 GROUP BY keys and key expressions, FILTER, DISTINCT, HAVING, `OVER ()`
# aggregates and facets beside an ordered LIMIT, array and range predicates, on a table holding
# every covered kind. Each statement runs as written (the extension) and over the materialized
# heap with each `==>` replaced by its leaf oracle (Postgres), in one snapshot; EXPLAIN says whether
# the extension took its aggregate/count/window path ("bitbm25 count").

CV_UUIDS = [str(uuid.UUID(int=random.Random(i).getrandbits(128))) for i in range(12)]
# i128's bounds, and past them
I128_MAX, P127, I128_MIN, M127 = "170141183460469231731687303715884105727", "170141183460469231731687303715884105728", "-170141183460469231731687303715884105728", "-170141183460469231731687303715884105729"
CV_POOLS = {  # revision A2's B9 and fill_ar's columns: NULLs, '{}', NULL elements, NaN, ±0, empty, unbounded, wide
    "ia": [None, "{}", "{1}", "{1,2}", "{NULL}", "{2,1}", "{1,NULL}", "{2,2,3}", "{3}", "{5,1}", "{4,NULL,6}"],
    "ta": [None, "{}", "{a}", "{a,b}", "{NULL}", "{b,a}", '{"",a}', "{B}", "{a,a}", "{c,a}", "{a,NULL}"],
    "fa": [None, "{}", "{NaN}", "{-0}", "{0}", "{0,NULL}", "{1.5,NaN}", "{-Infinity,2}", "{NULL}", "{-0,1}", "{0,1}", "{Infinity}"],
    "ir": [None, "empty", "(,)", "[1,5)", "[5,6)", "(,3)", "[3,)", "[2,4]", "[6,8)", "[1,2)", "[0,1)", "(,5)", "[4,5)"],
    "i8r": [None, "empty", "[-9223372036854775808,0)", "[0,9223372036854775807)", "(,)", "[5,10)", "[10,)", "(,5)"],
    "nr": [None, "empty", "[1.0,2)", "[1.00,2.0)", "[1.5,3]", "[NaN,NaN]", "(-Infinity,Infinity)", "[-Infinity,1.5)", "(,1.0]",
           "[12345678901234567890123456789012345678,)", "[0.00000000000000000000000000000000000001,1)", "[2.00,3)", "[3,4)",
           "(1,NaN)", "[1.5,1.5]", "(2,3)", "[1,2)", "[1.000,2.00)", f"[{I128_MAX},{P127})", f"[{M127},{I128_MIN}]", "(,1e400]",
           "[12345678901234567890123456789012345678901234567890.5,)"],
    "dr": [None, "empty", "[2020-01-01,2020-02-01)", "(,2020-01-15)", "[2020-01-15,)", "[2020-02-01,2020-03-01)", "(,)",
           "[2019-12-31,2020-01-01]", "[2020-03-01,infinity)"],
    "tr": [None, "empty", "[2020-01-01 00:00,2020-01-02 00:00)", "(2020-01-01,2020-01-03]", "(,2020-01-02)", "[2020-01-02,)",
           "[2020-01-01,2020-01-01]", "(,)", "[2020-01-03,2020-01-04)"],
    "tzr": [None, "empty", "[2020-01-01 00:00+00,2020-01-02 00:00+00)", "(2020-01-01 12:00+00,2020-01-03 00:00+00]",
            "(,2020-01-02 00:00+00)", "[2020-01-02 00:00+00,)", "[-infinity,infinity]", "[2020-01-01 00:00+00,2020-01-01 00:00+00]"],
    # numerics of any precision (covering Task 17): either side of i128 at the display scale, equal values
    # at other scales, wide fractions (NULL and the specials: _cv_values, rare)
    "un": ["0", "0.000", "1", "1.0", "1.50", I128_MAX, P127, I128_MIN, M127, f"{P127}.5",
           "12345678901234567890123456789012345678901234567890.123", "-98765432109876543210987654321098765432109876543210"],
    "w": ["0", "1.5", "1701411834604692317316873037158841.05727", "1701411834604692317316873037158841.05728",
          "-1701411834604692317316873037158841.05728", "-1701411834604692317316873037158841.05729",
          "1234567890123456789012345678901234567890123456789012345.12345", "-99999999999999999999999999999999999999999999999.5"],
}
CV_COLUMNS = """id bigint, title text, body text, n int4, s int2, b int8, price numeric(12,3), v float8, f4 float4, d date,
    ts timestamp, tz timestamptz, ok bool, u uuid, cat text COLLATE "C", k text, ia int4[], ta text[] COLLATE "C", fa float8[],
    ir int4range, i8r int8range, nr numrange, dr daterange, tr tsrange, tzr tstzrange, un numeric, w numeric(60,5)"""
CV_INDEXED = """title, body, id, n, s, b, price, v, f4, d, ts, tz, ok, u, cat bitbm25_keyword_ops, k bitbm25_keyword_ops, ia,
    ta bitbm25_keyword_ops, fa, ir, i8r, nr, dr, tr, tzr, un, w"""
TS_SPECIAL = ["infinity", "-infinity", "0044-03-15 12:00 BC", "2000-06-01", "2001-01-01", "1900-12-31 23:59:59.999999", "0001-01-01 BC"]


def _cv_values(rng: random.Random, i: int) -> tuple:
    """One row of the covering table, every value as Postgres's input text (None: NULL)."""
    r = rng.random

    def pick(col, rand):
        return rand() if r() < 0.3 else rng.choice(CV_POOLS[col])

    def num(x, scale):
        return f"{x:.{scale}f}"

    def rand_nr():  # bounds of one decimal digit written at scales 0 (when whole) to 3
        lo, hi = (x / 10 for x in sorted(rng.sample(range(0, 50), 2)))
        sc = lambda x: rng.randint(0 if x == int(x) else 1, 3)
        return f"{rng.choice('[(')}{num(lo, sc(lo))},{num(hi, sc(hi))}{rng.choice('])')}"

    def rand_ir():
        lo = rng.randint(-5, 10)
        return f"{rng.choice('[(')}{lo},{lo + rng.randint(0, 5)}{rng.choice('])')}"  # [3,3) is empty

    def wide(col, narrow, specials):
        # NULL 5%; the specials rare, so most sums and moments are finite; the pool's wide values 10%;
        # else narrow at scales 0 to 4 (equal values at several). 1e400, rarer still, is the one value
        # past float8, so a percentile_cont's 22003 names the same value whichever row raises first.
        x = r()
        if x < 0.05:
            return None
        if x < 0.0505 and col == "un":
            return "1e400"
        return rng.choice(specials) if x < 0.053 else rng.choice(CV_POOLS[col]) if x < 0.15 else narrow

    t0 = datetime.datetime(2020, 1, 1)
    v = rng.choice([None, "NaN", "Infinity", "-Infinity", "0", "-0"]) if r() < 0.25 else (repr(rng.uniform(-1e3, 1e3)) if r() < 0.3 else str(rng.randint(-40, 40) / 4))
    f4 = rng.choice([None, "NaN", "Infinity", "-Infinity", "0", "-0"]) if r() < 0.2 else (repr(float(np.float32(rng.uniform(-100, 100)))) if r() < 0.3 else str(rng.randint(-9, 9) / 2))
    b = None if r() < 0.05 else (rng.choice(["-9223372036854775808", "9223372036854775807", "9223372036854775000"]) if r() < 0.003 else rng.randint(-(2**40), 2**40))
    ts = rng.choice([None, *TS_SPECIAL]) if r() < 0.12 else (t0 + rng.randint(0, 300) * datetime.timedelta(hours=7, minutes=13, seconds=17, microseconds=123456)).isoformat(" ")
    tz = rng.choice([None, "infinity"]) if r() < 0.06 else (datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=5, minutes=1) * rng.randint(0, 600)).isoformat(" ")
    return (
        i, _text(rng), _text(rng),
        None if r() < 0.05 else rng.randint(-60, 60),
        None if r() < 0.05 else rng.randint(-100, 100),
        b,
        None if r() < 0.05 else ("NaN" if r() < 0.04 else num(rng.choice([rng.randint(0, 400) / 8, rng.randint(0, 40000) / 1000]), 3)),
        v, f4,
        None if r() < 0.05 else (rng.choice(["infinity", "-infinity"]) if r() < 0.03 else (datetime.date(2020, 1, 1) + datetime.timedelta(days=rng.randint(0, 40))).isoformat()),
        ts, tz,
        rng.choice([True, False, None]),
        None if r() < 0.1 else rng.choice(CV_UUIDS),
        rng.choice([None, "k0", "k1", "k2", "k3", "", "K1", "é"]),
        rng.choice([None, "v0", "v1", "v2", "v3", "v4", "v5"]),
        pick("ia", lambda: "{" + ",".join(rng.choice(["1", "2", "3", "5", "NULL"]) for _ in range(rng.randint(0, 4))) + "}"),
        pick("ta", lambda: "{" + ",".join(rng.choice(["a", "b", "c", "B", "NULL"]) for _ in range(rng.randint(0, 3))) + "}"),
        pick("fa", lambda: "{" + ",".join(rng.choice(["0", "-0", "NaN", "1.5", "-2", "NULL"]) for _ in range(rng.randint(1, 3))) + "}"),
        pick("ir", rand_ir),
        pick("i8r", lambda: f"[{rng.randint(-5, 10)},{rng.randint(11, 20)})"),
        pick("nr", rand_nr),
        pick("dr", lambda: f"[2020-01-{rng.randint(1, 20):02},2020-01-{rng.randint(21, 31):02})"),
        pick("tr", lambda: f"[2020-01-01 {rng.randint(0, 23):02}:00,2020-01-0{rng.randint(2, 4)} 00:00)"),
        pick("tzr", lambda: f"(2020-01-01 {rng.randint(0, 23):02}:00+00,2020-01-0{rng.randint(2, 4)} 00:00+00]"),
        wide("un", num(rng.randint(-400, 400) / 8, rng.randint(0, 4)), ["NaN", "Infinity", "-Infinity"]),
        wide("w", num(rng.randint(-4000, 4000) / 16, 5), ["NaN"]),
    )


def make_cv_table(con, name: str, seed: int, rows: int) -> Spec:
    """The covering surface's table: every covered kind with NULLs, NaN, ±0, ±Infinity, ties, empty
    and NULL-element arrays, empty, unbounded and mixed-scale ranges; half the rows before the index
    (its build), half after (inserted)."""
    rng = random.Random(seed)
    con.execute(f"DROP TABLE IF EXISTS {name}")
    con.execute(f"CREATE TABLE {name} ({CV_COLUMNS})")
    vals = [_cv_values(rng, i) for i in range(1, rows + 1)]

    def load(part):
        with con.cursor().copy(f"COPY {name} FROM STDIN") as cp:
            for row in part:
                cp.write_row(row)

    load(vals[: rows // 2])
    con.execute(f"CREATE INDEX {name}_idx ON {name} USING bitbm25 ({CV_INDEXED}) WITH (tokenizer = 'whitespace')")
    load(vals[rows // 2 :])
    con.execute(f"ANALYZE {name}")
    return Spec(name, rows, icu=False, cv=True)


# predicates: in WHERE beside the leaves, and in FILTER; the Rust tests' forms (covering_tests.rs)
CV_SCALAR = [
    lambda r: f"n > {r.randint(-60, 60)}",
    lambda r: f"n BETWEEN {r.randint(-60, 0)} AND {r.randint(0, 60)}",
    lambda r: r.choice(["n IS NULL", "n IS NOT NULL", "n > (SELECT NULL::int)"]),
    lambda r: f"s <= {r.randint(-100, 100)}",
    lambda r: f"b < {r.randint(-(2**40), 2**40)}",
    lambda r: "price >= " + r.choice(["1.5", "12.250", "30", "'NaN'"]),
    lambda r: "v > " + r.choice(["0", "'-0'", "1.5", "'-Infinity'", "'NaN'"]),
    lambda r: "v = " + r.choice(["'-0'", "0", "'NaN'", "'Infinity'"]),
    lambda r: "f4 < " + r.choice(["0.5", "'-0'", "'Infinity'", "2"]),
    lambda r: f"d < date '2020-01-01' + {r.randint(0, 40)}",
    lambda r: f"ts >= timestamp '2020-01-01' + interval '{r.randint(0, 2000)} hours'",
    lambda r: f"tz < timestamptz '2020-01-01 00:00+00' + interval '{r.randint(0, 3000)} hours'",
    lambda r: r.choice(["ok", "NOT ok", "ok IS NULL", "ok IS NOT TRUE"]),
    lambda r: r.choice(["u IS NOT NULL", f"u = '{r.choice(CV_UUIDS)}'"]),
    lambda r: r.choice([f"cat = 'k{r.randint(0, 3)}'", "cat IN ('k1', 'k2')", "cat > 'k1'", "cat IS NULL"]),
    lambda r: r.choice([f"k = 'v{r.randint(0, 5)}'", "k IS NULL", "k <> 'v1'"]),
    lambda r: f"id <= {r.randint(1, 2000)}",
    lambda r: "un > " + r.choice(["1", "1.50", "0", P127, I128_MAX, I128_MIN, "1e300", "'NaN'", "'-Infinity'", "-1e40", "(SELECT 2.5)"]),
    lambda r: "un = " + r.choice(["1", "1.0", "1.5", "2.250", P127, M127, "'Infinity'", "1e400"]),
    lambda r: r.choice(["un IS NULL", "un BETWEEN -1e39 AND 1e39", f"un IN (1.0, 1.5, {P127})", "un <> 'NaN'"]),
    lambda r: "w < " + r.choice(["0", "1.5", "1701411834604692317316873037158841.05728", "-1701411834604692317316873037158841.05728", "1e50", "'NaN'"]),
    lambda r: r.choice(["w = 1.5", "w = 1701411834604692317316873037158841.05728", "w IS NOT NULL", "w >= -1e47"]),
]
CV_ARRAY = [
    "3 < ANY(ia)", "1 = ANY(ia)", "1 <> ANY(ia)", "2 >= ALL(ia)", "3 < ALL(ia)", "NULL::int < ANY(ia)", "NULL::int = ALL(ia)", "(SELECT NULL::int) < ANY(ia)",
    "ia && '{1,5}'", "ia && '{NULL}'", "ia && '{}'", "'{1,5}' && ia", "ia && (SELECT NULL::int[])",
    "ia @> '{1}'", "ia @> '{1,NULL}'", "ia @> '{}'", "'{1}' <@ ia", "ia @> (SELECT NULL::int[])", "ia @> '{{1}}'", "ia @> '[0:0]={1}'", "ARRAY[1,2] @> ia",
    "ia <@ '{1,2,3}'", "ia <@ '{}'", "ia <@ '{1,2,NULL}'",
    "ia = '{1,2}'", "ia = '{}'", "ia = '{NULL}'", "ia = '{1,NULL}'", "ia = '[0:1]={1,2}'", "ia = '{{1,2}}'", "ia <> '{1,2}'", "ia <> '[0:1]={1,2}'",
    "ia = (SELECT NULL::int[])", "ia IS NULL",
    "ta && '{a}'", "ta @> '{a,NULL}'", "ta @> '{a}'", "ta = '{a,NULL}'", "ta <@ '{a,b,\"\"}'", "'b' > ANY(ta)", "'a' = ALL(ta)", "'a' <> ANY(ta)",
    "'' = ANY(ta)", "ta = '[0:0]={a}'", "ta @> NULL::text[]",
    "fa @> '{NaN}'", "fa @> '{0}'", "fa = '{-0}'", "fa = '{0}'", "fa && '{-0}'", "'NaN' = ANY(fa)", "0 = ANY(fa)", "'NaN'::float8 > ALL(fa)",
    "fa <@ '{0,1,NaN}'", "-0.0::float8 = ALL(fa)", "'-Infinity' < ANY(fa)", "fa @> '{NULL}'", "fa = '[2:2]={0}'", "fa = '{0,NULL}'",
]
CV_RANGE = [
    "ir && '[2,3)'", "ir @> 3", "ir @> '[2,3)'", "ir <@ '[0,10)'", "ir << '[5,6)'", "'[5,6)' >> ir", "ir >> '[1,2)'", "ir &< '[1,4)'",
    "ir &> '[2,4)'", "ir -|- '[5,6)'", "'[5,6)' -|- ir", "ir = '[1,5)'", "ir <> '[1,5)'", "ir < '[3,4)'", "ir >= 'empty'", "ir = 'empty'",
    "lower(ir) < 3", "3 > upper(ir)", "upper(ir) >= 5", "isempty(ir)", "lower_inf(ir)", "upper_inf(ir)", "ir << (SELECT NULL::int4range)",
    "lower(ir) < (SELECT NULL::int)", "ir -|- 'empty'",
    "i8r << '[0,1)'", "i8r &> '[0,1)'", "i8r -|- '[0,5)'", "lower(i8r) < 0", "upper(i8r) > 9223372036854775806", "i8r > '[0,1)'", "isempty(i8r)",
    "upper_inf(i8r)", "i8r @> 9223372036854775806",
    "dr << '[2020-02-01,2020-03-01)'", "dr -|- '[2020-02-01,2020-03-01)'", "lower(dr) >= '2020-01-15'", "upper(dr) < '2020-02-01'::date",
    "dr &< '[2020-01-01,2020-02-01)'", "dr >= '[2020-01-15,)'", "lower_inf(dr)", "upper(dr) = 'infinity'", "dr @> '2020-01-20'::date",
    "tr >> '[2020-01-01,2020-01-02)'", "tr -|- '[2020-01-03,2020-01-05)'", "tr -|- '(2020-01-02,2020-01-05)'", "tr &> '(2020-01-01,2020-01-02)'",
    "lower(tr) > '2020-01-01'", "upper(tr) <= '2020-01-02 00:00'::timestamp", "tr = '[2020-01-01,2020-01-01]'", "tr < '(2020-01-01,2020-01-03]'", "upper_inf(tr)",
    "tzr << '[2020-01-02 00:00+00,)'", "tzr -|- '[2020-01-02 00:00+00,2020-01-05 00:00+00)'", "lower(tzr) < '2020-01-01 06:00+00'", "upper_inf(tzr)",
    "tzr <> '(,)'", "upper(tzr) = 'infinity'",
    # numrange: constants of other scales than the stored bounds', NaN, ±Infinity, 38 digits
    "nr @> 1.50", "nr @> 1.5", "nr @> 'NaN'::numeric", "lower(nr) >= 1.0", "lower(nr) = 1.000", "upper(nr) < 'Infinity'", "nr = '[1.00,2)'",
    "nr = '[1.0,2.0)'", "nr = '[1,2.000)'", "nr -|- '[2.00,3)'", "nr << '[2,3)'", "nr >> '[1.0,1.5)'", "nr &< '[0,2.0)'", "nr &> '[1.5,2)'",
    "nr < '[1.5,2)'", "nr >= '[NaN,NaN]'", "isempty(nr)", "lower_inf(nr)", "upper_inf(nr)", "nr <@ '(-Infinity,Infinity)'",
    "lower(nr) > 12345678901234567890123456789012345677", "upper(nr) = 'NaN'", "nr && '[1.50,1.75)'", "nr @> '[1.10,1.2]'", "nr = (SELECT NULL::numrange)",
    # wide bounds and constants (covering Task 17: pushed)
    "nr @> 1e50", f"nr @> {P127}", f"lower(nr) >= {P127}", "upper(nr) <= 1e400", "nr && '[1e40,1e60)'", f"nr << '[{I128_MAX},)'", "nr @> (SELECT 1e300)",
]
CV_RESIDUAL = ["lower(k) = 'v1'", "price = 1.0005", "w = 1.000001", "ia < '{1,2}'", "'[5,6)' &< ir", "ia::text = '{1}'"]  # never pushed


def _cv_pred(rng: random.Random) -> str:
    x = rng.random()
    if x < 0.35:
        return rng.choice(CV_SCALAR)(rng)
    if x < 0.65:
        return rng.choice(CV_ARRAY)
    return rng.choice(CV_RANGE) if x < 0.97 else rng.choice(CV_RESIDUAL)


CV_KEYS = [  # (GROUP BY key, how its value compares: see _cv_norm)
    *[(c, "x") for c in ["n", "s", "b", "price", "d", "ts", "tz", "ok", "u", "cat", "k", "ia", "ta", "ir", "i8r", "dr", "tr", "tzr"]],
    ("v", "z"), ("f4", "z"), ("fa", "z"), ("nr", "r"), ("un", "n"), ("w", "x"), ("coalesce(un, 1e400)", "n"), ("coalesce(w, -1.00000)", "x"),
    *[(f"date_trunc('{u}', ts)", "x") for u in ["microseconds", "milliseconds", "second", "minute", "hour", "day", "week", "month", "quarter", "year", "decade", "century", "MILLENNIUM"]],
    ("date_bin('1 hour 30 minutes', ts, '2031-01-01 00:07:00')", "x"), ("date_bin('2 days 3 hours', tz, '2031-01-01 00:00+00')", "x"),
    ("date_bin('15 minutes', ts, '2000-01-01')", "x"), ("ts::date", "x"), ("date(ts)", "x"),
    ("width_bucket(v, 0, 10, 4)", "x"), ("width_bucket(v, 10, -3, 7)", "x"), ("width_bucket(n::float8, -60, 60, 10)", "x"),
    ("width_bucket(f4, 0, 5, 3)", "x"), ("width_bucket(s, -50, 50, 4)", "x"),
    ("floor((v - 3) / 7) * 7 + 3", "z"), ("floor((v - 3) / 7)", "z"), ("floor(v / 7)", "z"), ("floor(v / 7) * 7", "z"),
    ("floor((n::float8 - 3) / 7) * 7 + 3", "z"), ("floor(n::float8 / 7)", "z"), ("floor(f4::float8 / 0.5)", "z"),
    ("n / 7", "x"), ("(b - 3) / 5", "x"), ("s / 2", "x"), ("(s - 1::int2) / 3::int2", "x"), ("(n - 3::int8) / 5", "x"),
    ("coalesce(cat, 'none')", "x"), ("coalesce(date_trunc('month', ts), '2000-01-01')", "x"), ("coalesce(n / 7, -1)", "x"),
    ("date_trunc('day', tz)", "x"),  # not pushed: depends on the session's time zone
]
CV_SCALARS = ["n", "s", "b", "price", "v", "f4", "d", "ts", "tz", "ok", "u", "cat", "k", "un", "w"]
CV_ORDERABLE = ["n", "s", "b", "price", "v", "f4", "d", "ts", "tz", "cat", "k", "un", "w"]
CV_NUMBERS = ["n", "s", "b", "price", "un", "w"]
CV_COLLECT_ORDERS = ["id", "id DESC", "cat DESC NULLS FIRST, id", "v, id", "price DESC, id", "ts NULLS FIRST, id", "d, id", "ok DESC, id",
                     "n DESC NULLS LAST, id", "s, id", "k, id", "un, id", "w DESC, id"]
CV_MOMENTS = ["stddev", "stddev_samp", "stddev_pop", "variance", "var_samp", "var_pop"]
CV_HAVING = ["count(*) > {c}", "sum(n) > 0", "max(d) < date '2020-01-25'", "bool_or(ok)", "min(v) < 1", "count(DISTINCT cat) > 1", "sum(un) > 0"]
CV_ORDERS = [  # (ORDER BY of a window statement, columns shown): a total order (or the score: random_cv_stmt)
    ("id", []), ("id DESC", []), ("n DESC NULLS LAST, id", ["n"]), ("price, id", ["price"]),
    ("v, id", ["v"]), ("d DESC, id", ["d"]), ("ir, id", ["ir"]), ("ir DESC, id", ["ir"]), ("nr DESC NULLS LAST, id", ["nr"]),
    ("nr NULLS FIRST, id", ["nr"]), ("tr, id", ["tr"]), ("tzr DESC, id", ["tzr"]), ("dr, id", ["dr"]), ("i8r DESC NULLS LAST, id", ["i8r"]),
    ("un, id", ["un"]), ("w DESC NULLS LAST, id", ["w"]),
]


def _cv_agg(rng: random.Random, leaf, over: str, scored: bool = False) -> tuple[str, object]:
    """One aggregate select item and its tag: "x" exact, "z" exact but a float zero's sign, or
    ("f", fn, arg, distinct, filter, over) for a float sum/avg (R3's bound). `over` is "" or the
    window clause; `leaf` makes a leaf for a FILTER; `scored`: the WHERE has a leaf to score."""
    c = rng.choice
    # DISTINCT and ordered input (2, 4, 8–12) aren't window aggregates
    which = c([w for w in range(16) if not (over and w in (2, 4, 8, 9, 10, 11, 12))])
    distinct = which in (2, 4)
    tag = "x"
    if which == 0:
        fn, arg = "count", "*"
    elif which == 1:
        fn, arg = "count", c(CV_SCALARS + ["ia", "ta", "fa", "ir", "i8r", "nr", "dr", "tr", "tzr"])
    elif which == 2:
        fn, arg = "count", c(CV_SCALARS + ["ia"])
    elif which in (3, 4):
        fn, arg = c(["sum", "avg"]), c(CV_NUMBERS + ["v", "f4", "v"])
        if arg in ("v", "f4"):
            tag = "f"
        elif arg == "un" and distinct:
            # the DISTINCT value kept among equal ones decides the sum's display scale, and an
            # average's scale beyond trailing zeros (pg_bitbm25 README, "Documented differences"): not compared
            tag = "n" if fn == "sum" else "skip"
    elif which == 5:
        fn, arg = c(["min", "max"]), c(CV_ORDERABLE)
        tag = {"v": "z", "f4": "z", "un": "n"}.get(arg, "x")  # spec anti-goals: a float zero's sign, a numeric's display scale
    elif which == 6:
        fn, arg = c(["bool_and", "bool_or", "every"]), "ok"
    elif which == 7:
        fn, arg = c(CV_MOMENTS), c(CV_NUMBERS)
    elif which == 8:
        frac = c(["0", "0.25", "0.5", "1", "0.3", "ARRAY[0, 0.25, NULL, 1]", "ARRAY[0.5]", "NULL"])
        fn, arg, tag = f"percentile_cont({frac}) WITHIN GROUP (ORDER BY ", c(["n", "s", "b", "price", "v", "f4", "un", "w"]), "z"
    elif which == 9:
        frac = c(["0", "0.5", "0.75", "1", "ARRAY[0.25, NULL, 1, 0]", "'{}'::float8[]"])
        fn, arg = f"percentile_disc({frac}) WITHIN GROUP (ORDER BY ", c(CV_ORDERABLE + ["u", "ir", "ok"])
        tag = "n" if arg == "un" else "z"
    elif which == 10:
        fn, arg = "array_agg", f"{c(['id', 'n', 's', 'b', 'price', 'v', 'f4', 'd', 'ts', 'tz', 'ok', 'u', 'cat', 'k', 'ir', 'nr', 'dr', 'tr', 'tzr', 'i8r', 'un', 'w'])} ORDER BY {c(CV_COLLECT_ORDERS)}"
    elif which == 11:  # top hits, by a column or by the score (ties by id)
        fn, arg = "array_agg", f"{c(['id', 'n', 'price', 'v', 'cat', 'ts', 'nr'])} ORDER BY {c(CV_COLLECT_ORDERS + ['{S} DESC, id'] * scored)}"
    elif which == 12:
        fn, arg = "string_agg", f"{c(['cat', 'k'])}, {c([chr(39) + ',' + chr(39), chr(39) + ' | ' + chr(39), chr(39) * 2])} ORDER BY {c(CV_COLLECT_ORDERS)}"
    elif which == 13:
        top = c(["", "", ", 0", ", 1", ", 2", ", 3", ", 5", ", NULL"]) if rng.random() < 0.98 else ", -1"  # -1: facet-top-invalid
        fn, arg = "bitbm25.facet", f"{c(['cat', 'k', 'n', 's', 'b', 'ok', 'd', 'ts', 'tz', 'u', 'ia', 'ta'])}{top}"
    elif which == 14:  # expressions over aggregates (computed above the scan, ruling A1)
        sql = c([f"count(*){over} * 2", f"sum(n){over} + 1", f"coalesce(max(cat){over}, '-')", f"count(*){over} + count(n){over}"])
        return sql, "x"
    else:
        fn, arg = "count", "*"
    filt = ""
    if rng.random() < 0.25:
        filt = _cv_pred(rng) if (leaf is None or rng.random() < 0.85) else leaf()
    body = f"{fn}{arg})" if fn.endswith("(ORDER BY ") else f"{fn}({'DISTINCT ' if distinct else ''}{arg})"
    sql = body + (f" FILTER (WHERE {filt})" if filt else "") + over
    if which == 11:
        sql = f"({sql})[1:{rng.randint(1, 4)}]"
    if tag == "f":
        tag = ("f", fn, arg, distinct, filt, over)
    return sql, tag


def random_cv_stmt(rng: random.Random, spec: Spec) -> Stmt:
    """A covering statement: shape agg (0–3 keys of CV_KEYS, 1–4 aggregates with FILTER and
    DISTINCT, HAVING, ORDER BY keys LIMIT) or win (`OVER ()` aggregates and facets, 0–3, beside
    ORDER BY score or a column order, LIMIT and OFFSET), over 1–2 leaves and 0–3 scalar, array and
    range predicates under AND/OR/NOT."""
    leaves = []

    def leaf():
        leaves.append((rng.choice(["title", "body"]), _query(rng)))
        return f"{{L{len(leaves) - 1}}}"

    # no leaf now and then: a filter-only scan aggregates too (and isn't scored)
    nleaves = rng.choice([0, 1, 1, 1, 1, 2, 2, 2, 2, 2])
    atoms = [leaf() for _ in range(nleaves)] + list(dict.fromkeys(_cv_pred(rng) for _ in range(rng.randint(0 if nleaves else 1, 3))))
    rng.shuffle(atoms)
    atoms = [f"NOT ({a})" if rng.random() < 0.1 else f"({a})" for a in atoms]
    where = atoms[0]
    for a in atoms[1:]:
        where = f"({where} {'AND' if rng.random() < 0.8 else 'OR'} {a})"
    if rng.random() < 0.6:
        keys = rng.sample(CV_KEYS, rng.choice([0, 0, 1, 1, 1, 2, 3]))
        for col in ("v", "f4"):  # a NaN width_bucket operand raises (both raise; usually leave them out)
            if any(f"width_bucket({col}," in k for k, _ in keys) and rng.random() < 0.8:
                where = f"{where} AND {col} <> 'NaN'"
        cols = list(keys) + [_cv_agg(rng, leaf, "", nleaves > 0) for _ in range(rng.randint(1, 4))]
        if keys and rng.random() < 0.2:
            rng.shuffle(cols)  # keys after aggregates (B2: a reordered target)
        tail = f" GROUP BY {', '.join(k for k, _ in keys)}" if keys else ""
        if rng.random() < 0.2:
            tail += " HAVING " + rng.choice(CV_HAVING).replace("{c}", str(rng.randint(0, 30)))
        limit = None
        if keys and rng.random() < 0.25:
            # by position (`ts::date` is named ts too); an exact aggregate first (terms: ORDER BY
            # count DESC LIMIT n), the keys after it make the order total
            by = [str(cols.index(k) + 1) for k in keys]
            exact = [str(i + 1) for i, col in enumerate(cols) if col[1] == "x" and col not in keys]
            if exact and rng.random() < 0.5:
                by.insert(0, rng.choice(exact) + " DESC")
            tail += f" ORDER BY {', '.join(by)}"
            limit = rng.choice([1, 3, 10])
        return Stmt(kind="cv", shape="agg", where=where, leaves=leaves, k=limit, cols=cols, tail=tail)
    order, shown = ("{S} DESC, id", []) if nleaves and rng.random() < 0.4 else rng.choice(CV_ORDERS)
    over = " OVER w" if rng.random() < 0.2 else " OVER ()"
    cols = [("id", "x")] + ([("{S}", "score")] if "{S}" in order else [(c, "x") for c in shown])
    cols += [_cv_agg(rng, leaf, over) for _ in range(rng.choice([0, 1, 1, 2, 3]))]
    tail = (" WINDOW w AS ()" if "OVER w" in str(cols) else "") + f" ORDER BY {order}"
    offset = rng.choice([0, 0, 0, 1, 3]) if "{S}" not in order else 0
    return Stmt(kind="cv", shape="win", where=where, leaves=leaves, k=rng.choice([1, 5, 10, 25]), cols=cols, tail=tail, offset=offset)


def _sub(sql: str, leaves: dict, score: str) -> str:
    # {L<i>} and {S} only: the SQL holds array literals' braces
    return re.sub(r"\{(L\d+|S)\}", lambda m: score if m[1] == "S" else leaves[m[1]], sql)


def _where_leaves(stmt: Stmt) -> list[int]:
    return [i for i in range(len(stmt.leaves)) if f"{{L{i}}}" in stmt.where]


def cv_extension_sql(stmt: Stmt, table: str = "t") -> str:
    leaves = {f"L{i}": f"{f} ==> {_q(q)}" for i, (f, q) in enumerate(stmt.leaves)}
    sub = lambda s: _sub(s, leaves, "bitbm25.score(ctid)")
    sql = f"SELECT {', '.join(sub(c) for c, _ in stmt.cols)} FROM {table} WHERE {sub(stmt.where)}{sub(stmt.tail)}"
    if stmt.k is not None:
        sql += f" LIMIT {stmt.k}" + (f" OFFSET {stmt.offset}" if stmt.offset else "")
    return sql


def cv_oracle_sql(stmt: Stmt, table: str = "t", limit: bool = True) -> str:
    """The statement over the materialized heap, each leaf its oracle table (columns renamed: the
    covering table has a column `s`), the score their sum; each float sum/avg followed by its
    count and Σ|x| (R3's bound), at the end of the select list."""
    leaves = {f"L{i}": f"l{i}.lm" for i in range(len(stmt.leaves))}
    wl = _where_leaves(stmt)
    score = "(" + " + ".join(f"coalesce(CASE WHEN l{i}.lm THEN l{i}.ls END, 0)" for i in wl) + ")::real" if wl else "0::real"
    sub = lambda s: _sub(s, leaves, score)
    items = [sub(c) for c, _ in stmt.cols]
    for _, tag in stmt.cols:
        if isinstance(tag, tuple):
            _, fn, arg, distinct, filt, over = tag
            f = sub(f" FILTER (WHERE {filt})") if filt else ""
            o = " OVER ()" if over else ""
            items += [f"count({'DISTINCT ' if distinct else ''}{arg}){f}{o}", f"sum(abs({arg}::float8)){f}{o}"]
    joins = "".join(f" LEFT JOIN (SELECT id, m AS lm, s AS ls FROM l{i}) l{i} USING (id)" for i in range(len(stmt.leaves)))
    sql = f"WITH h AS MATERIALIZED (SELECT * FROM {table}) SELECT {', '.join(items)} FROM h{joins} WHERE {sub(stmt.where)}{sub(stmt.tail)}"
    if limit and stmt.k is not None:
        sql += f" LIMIT {stmt.k}" + (f" OFFSET {stmt.offset}" if stmt.offset else "")
    return sql


# ---- comparing a covering statement ----

ZERO = re.compile(r"(?<![\w.])-0(?![\w.])")
NUMRANGE = re.compile(r"([\[(])([^,]*),([^,]*)([\])])")
FRACTION = re.compile(r"\d+\.\d+")


def _trim(x: str) -> str:
    """Numeric text by value: each number's fraction's trailing zeros dropped, alone or in an
    array's cells (exact at any precision; Decimal.normalize rounds to 28 digits)."""
    return FRACTION.sub(lambda m: m[0].rstrip("0").rstrip("."), x)


def _cv_norm(value: str | None, tag: str) -> str | None:
    """A value as compared. "z": a float zero's sign dropped (documented display exceptions: a
    float group key shows its group's representative row's zero, a percentile its pick among
    equal values, float min/max either zero: covering spec "Exactness" and anti-goals). "r": a
    numrange by its bounds' values (a numrange group key shows its representative's display
    scale: 1.0 and 1.00 are one group; spec "Tests", compared with range `=`). "n": an
    unconstrained numeric by its value: equal values of other display scales (1.5, 1.50) can tie,
    and which one shows is unspecified (covering plan A5 minor 4: Postgres's min/max keep the later
    in scan order, DISTINCT the first after its sort; the engine the lowest id's or the first
    visited), so a group key, min, max, percentile_disc and a DISTINCT sum or average show either."""
    if value is None or tag == "x":
        return value
    if tag == "z":
        return ZERO.sub("0", value)
    if tag == "n":
        return _trim(value)
    m = NUMRANGE.fullmatch(value)
    if not m:
        return value  # empty
    lo, hi = (_trim(x) for x in (m[2], m[3]))
    return f"{m[1]}{lo},{hi}{m[4]}"


def _float_ok(got: str | None, want: str | None, n: str, sumabs: str, tag: tuple) -> bool:
    """Revision R3's bound (foundation extension plan): |ours − Postgres's| ≤ γ(n−1)·Σ|x| (/ n for
    avg) + 1 ulp, u the f32 unit roundoff for sum(float4), f64's otherwise; non-finite values exact.
    sum(DISTINCT x) of only ±0 is either zero (the distinct value kept): equal here."""
    if got is None or want is None:
        return got is None and want is None
    g, w = float(got), float(want)
    if not (math.isfinite(g) and math.isfinite(w)):
        return g == w or (math.isnan(g) and math.isnan(w))
    f4 = tag[1] == "sum" and tag[2] == "f4"
    u = 2.0**-24 if f4 else 2.0**-53
    m = int(n) - 1
    gamma = m * u / (1 - m * u) if m > 0 else 0.0
    bound = gamma * float(sumabs) / (int(n) if tag[1] == "avg" else 1)
    ulp = float(max(np.spacing(np.float32(abs(g))), np.spacing(np.float32(abs(w))))) if f4 else max(math.ulp(g), math.ulp(w))
    return abs(g - w) <= bound + ulp


def _cv_parts(row: tuple, cols: list, oracle: bool):
    """(the exact values, normalized; [(value, n, Σ|x|, tag)] for float sums and averages)."""
    exact, floats, j = [], [], len(cols)
    for value, (_, tag) in zip(row, cols):
        if isinstance(tag, tuple):
            floats.append((value, row[j] if oracle else None, row[j + 1] if oracle else None, tag))
            j += 2 if oracle else 0
        elif tag not in ("score", "skip"):
            exact.append(_cv_norm(value, tag))
    return tuple(exact), floats


def _cv_key(parts):
    exact, floats = parts
    f = lambda v: (v is None, 0.0 if v is None or math.isnan(float(v)) else float(v))
    return tuple((x is None, x or "") for x in exact), tuple(f(v) for v, *_ in floats)


def _cv_same(ours: list, want: list, cols: list) -> str | None:
    """None when every pair of rows agree; else what differs."""
    for o, w in zip(ours, want):
        if o[0] != w[0]:
            return f"{o[0]} vs {w[0]}"
        for (g, *_), (wv, n, sa, tag) in zip(o[1], w[1]):
            if not _float_ok(g, wv, n, sa, tag):
                return f"{tag[1]}({tag[2]}): {g} vs {wv} (n {n}, sum|x| {sa})"
    return None if len(ours) == len(want) else f"{len(ours)} rows vs {len(want)}"


def _texts(con, sql: str):
    """(rows as the server's text, None for NULL; None) or (None, (sqlstate, message)). A savepoint
    keeps the snapshot's transaction after an error."""
    try:
        with con.transaction():
            res = con.execute(sql).pgresult
            return [tuple(None if (v := res.get_value(r, c)) is None else v.decode() for c in range(res.nfields)) for r in range(res.ntuples)], None
    except psycopg.Error as e:
        return None, (e.sqlstate, e.diag.message_primary)


WITHOUT_INDEX = "==> can only be used with a bitbm25 index scan"
WITHOUT_SEARCH = "bitbm25.score requires a bitbm25 index scan in the same query"
UNBOUND = "bitbm25.score can't find the scan it belongs to"


def compare_cv(con, stmt: Stmt, spec: Spec, scores_valid: bool = True) -> tuple:
    """Raises AssertionError, naming both statements, when they differ. Returns (shape, pushed,
    outcome, the not-pushed notes): pushed when EXPLAIN shows the aggregate/count/window path.
    Without `scores_valid` (rows updated and deleted: the index's statistics count versions the
    heap oracle doesn't see), a top k by score is checked for membership only."""
    name = spec.name
    scored = any(t == "score" for _, t in stmt.cols)
    ext, ora = cv_extension_sql(stmt, name), cv_oracle_sql(stmt, name, limit=not scored)
    ctx = f"{ext}\n-- oracle: {ora}"
    with con.transaction():
        con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        load_leaves(con, spec, stmt)
        plan, perr = _texts(con, "EXPLAIN (COSTS OFF) " + ext)
        oplan, _ = _texts(con, "EXPLAIN (COSTS OFF) " + ora)
        ours, oerr = _texts(con, ext)
        want, werr = _texts(con, ora)
        if (oerr is None) != (werr is None) and stmt.k is not None:
            # a LIMIT plan stops before rows the other side's plan evaluates (Postgres's own plans
            # differ so): an error is the same error only if both raise it without the LIMIT
            whole = dataclasses.replace(stmt, k=None)
            _, oall = _texts(con, cv_extension_sql(whole, name))
            _, wall = _texts(con, cv_oracle_sql(whole, name))
    plan = "\n".join(r[0] for r in plan or [])
    assert "Custom Scan (bitbm25" not in "\n".join(r[0] for r in oplan or []), f"the oracle statement uses the index: {ora}"
    pushed = "bitbm25 count" in plan
    notes = tuple(sorted({ln.split("Not Pushed Down: ", 1)[1] for ln in plan.splitlines() if "Not Pushed Down: " in ln}))
    if oerr or werr:
        if oerr and oerr[1] == WITHOUT_INDEX and not pushed and len(_where_leaves(stmt)) < len(stmt.leaves):
            # documented (operator-without-index): a FILTER's ==> has no answer unless the aggregate is pushed
            return stmt.shape, pushed, "refused", notes
        if oerr and oerr[1] in (WITHOUT_SEARCH, UNBOUND) and "Leaf" not in plan:
            # documented (score-without-search): Postgres folded every ==> away (`(x AND p) OR p` is p;
            # a NULL constant makes its AND false), so no search is left to score. A filter-only
            # bitbm25 scan chosen for ORDER BY score raises score-unbound instead (a finding:
            # counted apart, see the report)
            return stmt.shape, pushed, "refused" if oerr[1] == WITHOUT_SEARCH else "score-unbound without a leaf", notes
        if (oerr is None) != (werr is None) and stmt.k is not None and oall and oall == wall:
            return stmt.shape, pushed, f"error {oall[0]} past the LIMIT", notes
        assert oerr == werr, f"{ctx}\nours {oerr or (ours or [])[:5]}\nwant {werr or (want or [])[:5]}\n{plan}"
        return stmt.shape, pushed, f"error {oerr[0]}", notes
    # under churn the scores aren't the oracle's: an aggregate ordered by the score isn't compared
    cols = [(c, "skip" if not scores_valid and "{S}" in c else t) for c, t in stmt.cols]
    if not scored:
        o, w = [_cv_parts(r, cols, False) for r in ours], [_cv_parts(r, cols, True) for r in want]
        if stmt.shape == "agg":  # groups in any order
            o, w = sorted(o, key=_cv_key), sorted(w, key=_cv_key)
        diff = _cv_same(o, w, cols)
        assert diff is None, f"{ctx}\n{diff}\nours {ours[:6]}\nwant {want[:6]}\n{plan}"
        return stmt.shape, pushed, "rows", notes
    # ORDER BY score DESC, id LIMIT k: scores within the engine's tolerance, the rows a top k of the
    # oracle's ranking (ties within the tolerance either way), every row's window values the same
    got = [(int(r[0]), float(r[1])) for r in ours]
    ranked = [(int(r[0]), float(r[1])) for r in want]
    keyed = [(-s, id_) for id_, s in got]
    assert keyed == sorted(keyed), f"{ctx}\nnot in its own order: {got}"
    if not ranked:
        assert not ours, ctx
        return stmt.shape, pushed, "rows", notes
    ids = {i for i, _ in got}
    if scores_valid:
        score = dict(ranked)
        for id_, s in got:
            assert id_ in score and abs(s - score[id_]) <= REL * max(abs(score[id_]), 1e-30), f"{ctx}\nid {id_}: {s} vs {score.get(id_)}"
        kth = ranked[min(stmt.k, len(ranked)) - 1][1]
        near = lambda s: abs(s - kth) <= REL * max(abs(kth), 1e-30)
        must = {i for i, s in ranked[: stmt.k] if not near(s)}
        may = {i for i, s in ranked if s >= kth or near(s)}
        assert must <= ids <= may and len(ids) == min(stmt.k, len(ranked)), f"{ctx}\nours {got}\nwant {ranked[: stmt.k + 3]}"
    else:
        assert ids <= {i for i, _ in ranked} and len(ids) == min(stmt.k, len(ranked)), f"{ctx}\nours {got}\nwant {ranked[: stmt.k + 3]}"
    win = cols[2:]  # after id and the score
    ref = _cv_parts(want[0][2:], win, True)
    diff = _cv_same([_cv_parts(r[2:], win, False) for r in ours], [ref] * len(ours), win)
    assert diff is None, f"{ctx}\nwindow values: {diff}\nours {ours[:3]}\nwant {want[:3]}\n{plan}"
    return stmt.shape, pushed, "rows", notes


def run_cv(dsn: str, seeds, rows: int, statements: int = 40, stop: bool = True, churn: bool = False) -> dict:
    """`statements` random covering statements on a fresh covering table per seed, each compared.
    With `churn`, a second connection updates and deletes rows between statements (and now and
    then VACUUMs): the index holds versions no snapshot sees. Returns the counts: statements,
    pushed (the aggregate/count/window path), by shape, outcomes, the not-pushed notes, and (with
    `stop` False) the failures instead of raising at the first."""
    stats = {"statements": 0, "pushed": 0, "shapes": Counter(), "pushed_shapes": Counter(), "outcomes": Counter(), "notes": Counter(), "failures": []}
    with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as con, psycopg.connect(dsn, autocommit=True) as writer:
        for seed in seeds:
            rng = random.Random(seed)
            spec = make_cv_table(con, f"cv_{seed}", seed, rows)
            for _ in range(statements):
                if churn:
                    ids = [rng.randint(1, rows) for _ in range(20)]
                    writer.execute(
                        f"""UPDATE {spec.name} SET n = n + 1, v = -v, price = price + 1, cat = 'k' || (id %% 3), ia = ia || 3, un = un + 1.25, w = -w,
                            nr = CASE WHEN id %% 2 = 0 THEN '[1.50,2)'::numrange END, body = coalesce(body, '') || ' w1' WHERE id = ANY(%s)""",
                        [ids[:15]],
                    )
                    writer.execute(f"DELETE FROM {spec.name} WHERE id = ANY(%s)", [ids[15:]])
                    if rng.random() < 0.1:
                        writer.execute(f"VACUUM {spec.name}")
                stmt = random_stmt(rng, spec)
                try:
                    shape, pushed, outcome, notes = compare(con, stmt, spec, scores_valid=not churn)
                except AssertionError as e:
                    if stop:
                        raise
                    stats["failures"].append(f"seed {seed}: {e}")
                    continue
                stats["statements"] += 1
                stats["pushed"] += pushed
                stats["shapes"][shape] += 1
                stats["pushed_shapes"][shape] += pushed
                stats["outcomes"][outcome] += 1
                stats["notes"].update(notes)
            con.execute(f"DROP TABLE {spec.name}")
    return stats


def main(argv=None):
    import argparse

    p = argparse.ArgumentParser(description="the SQL oracle: random statements, the extension against Postgres over leaf oracles")
    p.add_argument("--dsn", default=None, help="default: bench.engines.postgres.DSN (BENCH_PG_DSN)")
    p.add_argument("--seeds", default="0-4", help="a range lo-hi (inclusive) or a comma list")
    p.add_argument("--rows", type=int, default=3000)
    p.add_argument("--statements", type=int, default=50)
    p.add_argument("--layout", choices=LAYOUTS, default="plain")
    p.add_argument("--switches", action="store_true", help="every bitbm25.enable_* switch on")
    a = p.parse_args(argv)
    if a.dsn is None:
        from .engines.postgres import DSN

        a.dsn = DSN
    lo, _, hi = a.seeds.partition("-")
    seeds = range(int(lo), int(hi) + 1) if hi else [int(x) for x in a.seeds.split(",")]
    run(a.dsn, seeds, a.rows, a.statements, layout=a.layout, switches=a.switches)
    print(f"ok: {len(seeds) * a.statements} statements, layout {a.layout}, switches {'on' if a.switches else 'off'}")


if __name__ == "__main__":
    main()
