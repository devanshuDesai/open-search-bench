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


@dataclasses.dataclass
class Stmt:
    kind: str  # topk_score | topk_cols | count | agg
    where: str  # SQL with {L0}, {L1}, ... where the leaves go
    leaves: list  # [(field expression, query text or None)]
    k: int = 10
    group: str | None = None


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
    table with several indexes, a leaf is an `==> ANY` a quarter of the time."""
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


def make_table(con, name: str, seed: int, rows: int, several: bool = False) -> Spec:
    rng = random.Random(seed)
    icu = bool(con.execute("SELECT count(*) FROM pg_collation WHERE collprovider = 'i'").fetchone()[0])
    if icu:
        con.execute("CREATE COLLATION IF NOT EXISTS bench_ci (provider = icu, locale = 'und-u-ks-level2', deterministic = false)")
    ci = 'COLLATE "bench_ci"' if icu else ""
    con.execute(f"DROP TABLE IF EXISTS {name}")
    con.execute(
        f"""CREATE TABLE {name} (id bigint, title text, body text, tags text[], category text, category_c text COLLATE "C",
            category_ci text {ci}, n int4, big int8, price numeric(12,3), huge numeric(1,-100), tiny numeric(2,5), v float8,
            at timestamptz, d date, flag bool, u uuid, during tstzrange, meta jsonb, note text)"""
    )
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
        con.execute(
            f"""CREATE INDEX {name}_idx ON {name} USING bitbm25 (title, body, tags, category bitbm25_keyword_ops,
                category_c bitbm25_keyword_ops, category_ci bitbm25_keyword_ops, n, big, price, huge, tiny, v, at, d, flag, u,
                during, meta) WITH (tokenizer = 'whitespace')"""
        )
    con.execute(f"ANALYZE {name}")
    return Spec(name, rows, icu, several=several)


def load_leaves(con, spec: Spec, stmt: Stmt):
    """Each leaf's oracle answer over the heap as the current snapshot sees it, in temp table l<i>."""
    for i, (field, query) in enumerate(stmt.leaves):
        values = dict(con.execute(f"SELECT id, {field} FROM {spec.name}").fetchall())
        if isinstance(query, list):
            scores = any_leaf(values, query, spec.gaps, spec.transpositions)
        else:
            scores = leaf_scores(values, query, spec.gaps, spec.transpositions)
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


def run(dsn: str, seeds, rows: int, statements: int = 50, concurrent: bool = False, several: bool = False):
    """`statements` random statements on a fresh table per seed, each compared. With
    `concurrent`, a second connection updates and deletes rows between comparisons: the index's
    statistics then count row versions the heap oracle doesn't see, so scores aren't compared."""
    with psycopg.connect(dsn, autocommit=True) as con, psycopg.connect(dsn, autocommit=True) as writer:
        for seed in seeds:
            rng = random.Random(seed)
            spec = make_table(con, f"so_{seed}", seed, rows, several)
            for _ in range(statements):
                if concurrent:
                    ids = [rng.randint(1, rows) for _ in range(20)]
                    writer.execute(f"UPDATE {spec.name} SET n = n + 1, body = coalesce(body, '') || ' w1' WHERE id = ANY(%s)", [ids[:15]])
                    writer.execute(f"DELETE FROM {spec.name} WHERE id = ANY(%s)", [ids[15:]])
                compare(con, random_stmt(rng, spec), spec, scores_valid=not concurrent)
            con.execute(f"DROP TABLE {spec.name}")
