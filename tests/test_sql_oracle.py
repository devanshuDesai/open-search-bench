"""The SQL oracle (bitbm25 foundation plan 0b, Task 18): independent leaf scores joined into
Postgres's own evaluation under one snapshot.

The server tests need `docker compose up -d` with the pg_bitbm25 image; they are skipped when it
is not reachable."""

import functools
import math
import operator
import random

import numpy as np
import psycopg
import pytest

from bench import sql_oracle as so
from bench.engines.postgres import DSN
from bench.oracle import Oracle


def _up():
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except psycopg.OperationalError:
        return False


server = pytest.mark.skipif(not _up(), reason="needs the ParadeDB container: docker compose up -d")


def test_leaf_oracle_matches_bench_oracle():
    rng = random.Random(7)
    docs = [" ".join(rng.choice(so.VOCAB[:60]) for _ in range(rng.randint(3, 30))) for _ in range(2000)]
    got = so.leaf_scores({i: d for i, d in enumerate(docs)}, "w3 OR w17 OR w40")
    o = Oracle(docs)
    want = o.scores(["w3", "w17", "w40"])
    for i in o.matches(["w3", "w17", "w40"], "or"):
        assert got[int(i)][0] is True
        assert got[int(i)][1] == pytest.approx(want[i], rel=1e-12)
    assert sum(1 for v in got.values() if v[0]) == len(o.matches(["w3", "w17", "w40"], "or"))


def test_leaf_three_values():
    got = so.leaf_scores({1: "a b", 2: "", 3: None, 4: ["a", "c d"]}, "a")
    assert got[1][0] is True and got[2][0] is False and got[3][0] is None and got[4][0] is True
    assert all(v[0] is None for v in so.leaf_scores({1: "a"}, None).values())
    # a text[] field's length is its elements' terms: 3 here
    assert so.field_len(["a", "c d"]) == 3


def test_three_valued_rewrite():
    stmt = so.Stmt(kind="count", where="NOT ({L0}) AND n > 3", leaves=[("body", "a")])
    assert so.oracle_sql(stmt) == (
        "WITH h AS MATERIALIZED (SELECT ctid AS c, * FROM t) "
        "SELECT count(*) FROM h LEFT JOIN l0 ON l0.id = h.id WHERE NOT (l0.m) AND n > 3"
    )
    assert so.extension_sql(stmt) == "SELECT count(*) FROM t WHERE NOT (body ==> 'a') AND n > 3"


def test_single_rounding():
    # two contributions whose f32 sum differs from their f64 sum rounded once
    a, b = 6.515929727227629, 7.887233511355132
    assert np.float32(np.float32(a) + np.float32(b)) != np.float32(a + b)
    assert so.score_of([a, b]) == np.float32(a + b)
    stmt = so.Stmt(kind="topk_score", where="{L0} OR {L1}", leaves=[("title", "a"), ("body", "b")], k=5)
    assert "(coalesce(CASE WHEN l0.m THEN l0.s END, 0) + coalesce(CASE WHEN l1.m THEN l1.s END, 0))::real" in so.oracle_sql(stmt)


def test_tie_groups():
    want = [(1, (1,)), (2, (1,)), (3, (2,)), (4, (2,)), (5, (2,)), (6, (3,))]
    # order within a tie group, and which members of the cut group: equal
    assert so.same_ordered([(2, (1,)), (1, (1,)), (5, (2,)), (3, (2,))], want, limit=4)
    # a missing row from a full group: not
    assert not so.same_ordered([(1, (1,)), (3, (2,)), (4, (2,)), (5, (2,))], want, limit=4)
    # a row from outside the cut group: not
    assert not so.same_ordered([(1, (1,)), (2, (1,)), (3, (2,)), (6, (3,))], want, limit=4)


def test_random_stmt_shapes():
    rng = random.Random(3)
    stmts = [so.random_stmt(rng, so.Spec("t", 100, icu=False)) for _ in range(200)]
    assert {s.kind for s in stmts} == {"topk_score", "topk_cols", "count", "agg"}
    assert any(q is None for s in stmts for _, q in s.leaves), "NULL query text"
    assert any(f == "tags" for s in stmts for f, _ in s.leaves)
    assert any(f == "meta->>'color'" for s in stmts for f, _ in s.leaves)
    assert any("note" in s.where for s in stmts), "a residual on note"
    several = [so.random_stmt(rng, so.Spec("t", 100, icu=False, several=True)) for _ in range(200)]
    arrays = [q for s in several for _, q in s.leaves if isinstance(q, list)]
    assert [] in arrays and any(None in a for a in arrays), "ANY with an empty array and a NULL element"
    assert so.extension_sql(so.Stmt("count", "{L0}", [("body", [None, "w1"])])) == "SELECT count(*) FROM t WHERE body ==> ANY (ARRAY[NULL, 'w1']::text[])"


@server
def test_oracle_statement_has_no_bitbm25():
    with psycopg.connect(DSN, autocommit=True) as con:
        spec = so.make_table(con, "so_explain", 1, 500)
        rng = random.Random(1)
        for _ in range(50):
            stmt = so.random_stmt(rng, spec)
            with con.transaction():
                so.load_leaves(con, spec, stmt)
                plan = "\n".join(r[0] for r in con.execute("EXPLAIN " + so.oracle_sql(stmt, spec.name)).fetchall())
            assert "bitbm25" not in plan, plan


@server
def test_sql_oracle_against_extension():
    so.run(DSN, seeds=range(20), rows=5000, statements=50, concurrent=False)
    so.run(DSN, seeds=range(100, 102), rows=5000, statements=50, concurrent=True)


@server
def test_query_shape_against_extension():
    """Query shape: a bitbm25 index per searched column (several indexes in one query), btree
    indexes beside them, `==> ANY` with NULL elements and empty arrays."""
    so.run(DSN, seeds=range(300, 304), rows=3000, statements=60, several=True)


def test_partition_bounds():
    assert so.partition_bounds(3000) == ((1, 751), (751, 1501), (1501, 2251), (2251, 3001))
    assert so.partition_bounds(10) == ((1, 3), (3, 6), (6, 8), (8, 11))


def test_partitioned_leaves_score_per_partition():
    """Under `partitioned`, each partition's rows are scored by that partition's statistics alone
    (its own index); under every other layout, by all the rows."""
    rng = random.Random(11)
    values = {i: " ".join(rng.choice(so.VOCAB[:20]) for _ in range(rng.randint(2, 12))) for i in range(1, 201)}
    parts = so.partition_bounds(200)
    per = so.layout_scores(values, "w1 OR w2", so.Spec("t", 200, False, layout="partitioned", parts=parts))
    for lo, hi in parts:
        own = so.leaf_scores({i: v for i, v in values.items() if lo <= i < hi}, "w1 OR w2")
        assert {i: per[i] for i in own} == own
    every = so.layout_scores(values, "w1 OR w2", so.Spec("t", 200, False, layout="partitioned-global"))
    assert every == so.leaf_scores(values, "w1 OR w2")
    assert any(per[i][1] != every[i][1] for i in values if per[i][0]), "per-partition statistics differ from all rows'"
    # ==> ANY's elements alike
    per = so.layout_scores(values, ["w3", None], so.Spec("t", 200, False, layout="partitioned", parts=parts))
    lo, hi = parts[1]
    assert {i: per[i] for i in range(lo, hi)} == so.any_leaf({i: v for i, v in values.items() if lo <= i < hi}, ["w3", None])


@server
@pytest.mark.parametrize("layout", so.LAYOUTS)
def test_layouts_against_extension(layout):
    """300 random statements per layout (execution and scale C7): 150 at the switches' defaults,
    150 with every bitbm25.enable_* switch on; results equal the oracle's."""
    so.run(DSN, seeds=range(500, 503), rows=3000, statements=50, layout=layout)
    so.run(DSN, seeds=range(510, 513), rows=3000, statements=50, layout=layout, switches=True)


def test_repeated_term_weighs_twice():
    """Foundation revision 5: a term written twice counts twice; matching is unchanged."""
    from bench.sql_oracle import leaf_scores

    vals = {1: "a b", 2: "b c", 3: "a a c", 4: None}
    once, twice = leaf_scores(vals, "a"), leaf_scores(vals, "a a")
    assert {i: t for i, (t, _) in once.items()} == {i: t for i, (t, _) in twice.items()}
    assert all(twice[i][1] == 2 * once[i][1] for i in vals)
    mixed = leaf_scores(vals, "a OR a OR b")
    assert mixed[1][1] == leaf_scores(vals, "a OR b")[1][1] + once[1][1]


# ---- the covering surface (covering plan Task 14; revision A2's B9) ----


def test_random_cv_stmt_shapes():
    rng = random.Random(5)
    stmts = [so.random_stmt(rng, so.Spec("t", 100, icu=False, cv=True)) for _ in range(1000)]
    assert {s.kind for s in stmts} == {"cv"} and {s.shape for s in stmts} == {"agg", "win"}
    ext = [so.cv_extension_sql(s) for s in stmts]
    ora = [so.cv_oracle_sql(s) for s in stmts]
    text = "\n".join(ext)
    for needle in [
        # aggregates, DISTINCT, FILTER, HAVING, keys and key expressions, facets, windows
        "count(DISTINCT", "sum(DISTINCT", "avg(DISTINCT", "bool_and(ok)", "stddev_samp(", "var_pop(", "percentile_cont(ARRAY[0, 0.25, NULL, 1])",
        "percentile_disc(", "array_agg(", ")[1:", "string_agg(", "bitbm25.facet(ia", "bitbm25.facet(ta, ", "FILTER (WHERE", "HAVING", "GROUP BY",
        "date_trunc('century', ts)", "date_bin(", "width_bucket(v,", "floor((v - 3) / 7) * 7 + 3", "(b - 3) / 5", "coalesce(cat, 'none')",
        "OVER ()", "OVER w", "WINDOW w AS ()", "ORDER BY bitbm25.score(ctid) DESC, id LIMIT", "ORDER BY nr", "OFFSET",
        # array predicates: NaN, -0, NULL elements and constants, other lower bounds
        "fa @> '{NaN}'", "fa @> '{0}'", "fa = '{-0}'", "ia @> '{1,NULL}'", "ia = '[0:1]={1,2}'", "(SELECT NULL::int[])", "NULL::int = ALL(ia)",
        # ranges of every type, numrange constants of other scales and 38 digits
        "ir -|- ", "i8r ", "dr ", "tr ", "tzr ", "nr @> 1.50", "nr = '[1.0,2.0)'", "lower(nr) > 12345678901234567890123456789012345677",
        # numerics of any precision: an unconstrained column and a wide numeric(60,5), wide constants and bounds
        "un = ", "un > 170141183460469231731687303715884105728", "w < ", "w = 1701411834604692317316873037158841.05728", "nr @> 1e50",
        "coalesce(un, 1e400)", "(ORDER BY un)", "sum(un", "ORDER BY un, id",
        "NOT (", " OR ", "==> (SELECT NULL::text)",
    ]:
        assert needle in text, needle
    assert any(s.tail.count(",") >= 2 and "GROUP BY" in s.tail for s in stmts), "three keys"
    assert any(t == "r" for s in stmts for _, t in s.cols), "a numrange key"
    assert any(t == "n" for s in stmts for _, t in s.cols), "an unconstrained numeric compared by value"
    assert any(isinstance(t, tuple) for s in stmts for _, t in s.cols), "a float sum or avg"
    assert any(len(so._where_leaves(s)) < len(s.leaves) for s in stmts), "a leaf in a FILTER"
    assert any(not so._where_leaves(s) for s in stmts), "a filter-only statement"
    assert not any("{S}" in s.tail + str(s.cols) and not so._where_leaves(s) for s in stmts), "a score needs a leaf"
    for e, o in zip(ext, ora):
        assert "{L" not in e and "{S}" not in e and "{L" not in o and "{S}" not in o
        assert "==>" not in o and "bitbm25.score" not in o and "WITH h AS MATERIALIZED" in o


def test_cv_comparisons():
    # the documented display exceptions: a float zero's sign, a numrange key's display scale
    assert so._cv_norm("-0", "z") == "0" and so._cv_norm("{-0,1,-0}", "z") == "{0,1,0}"
    assert so._cv_norm("-0.5", "z") == "-0.5" and so._cv_norm("1e-05", "z") == "1e-05" and so._cv_norm("-0", "x") == "-0"
    assert so._cv_norm("[1.0,2)", "r") == so._cv_norm("[1.00,2.0)", "r") != so._cv_norm("[1.0,2]", "r")
    assert so._cv_norm("(,1.0]", "r") == "(,1]" and so._cv_norm("empty", "r") == "empty" and so._cv_norm(None, "r") is None
    # an unconstrained numeric by its value, exactly at any precision: 1.50 and 1.5 tie, i128's bound and past it don't
    assert so._cv_norm("1.50", "n") == so._cv_norm("1.5", "n") == "1.5" and so._cv_norm("10", "n") == "10" and so._cv_norm("0.000", "n") == "0"
    assert so._cv_norm(so.I128_MAX + ".0", "n") != so._cv_norm(so.P127, "n") and so._cv_norm("NaN", "n") == "NaN"
    assert so._cv_norm(f"[{so.I128_MAX},{so.P127}.00)", "r") == f"[{so.I128_MAX},{so.P127})" != so._cv_norm(f"[{so.P127},{so.P127})", "r")
    # an array's cells too (percentile_disc's array form), each by its value
    assert so._cv_norm("{1.0,NULL,2.50}", "n") == so._cv_norm("{1,NULL,2.5}", "n") == "{1,NULL,2.5}" != so._cv_norm("{1.0,NULL,2.05}", "n")
    # avg(DISTINCT un) can differ beyond trailing zeros (pg_bitbm25 README): not compared; sum(DISTINCT un) by value
    r = random.Random(0)
    items = [so._cv_agg(r, None, "") for _ in range(5000)]
    assert {tag for sql, tag in items if sql.startswith("avg(DISTINCT un)")} == {"skip"}
    assert {tag for sql, tag in items if sql.startswith("sum(DISTINCT un)")} == {"n"}
    # R3's bound: a reordered sum is within it, a different one is not; non-finite values exact
    r = random.Random(3)
    xs = [r.uniform(-1e3, 1e3) for _ in range(999)]
    rowwise = functools.reduce(operator.add, xs)  # Postgres's recursive sum (Python's sum compensates)
    exact, n, abs_sum = repr(math.fsum(xs)), str(len(xs)), repr(math.fsum(map(abs, xs)))
    tag = ("f", "sum", "v", False, "", "")
    assert rowwise != math.fsum(xs)
    assert so._float_ok(exact, repr(rowwise), n, abs_sum, tag)
    assert not so._float_ok(repr(math.fsum(xs) + 1e-6), repr(rowwise), n, abs_sum, tag)
    assert so._float_ok("NaN", "NaN", "3", "NaN", tag) and not so._float_ok("Infinity", "NaN", "3", "Infinity", tag)
    assert so._float_ok("-0", "0", "2", "0", tag) and so._float_ok(None, None, "0", None, tag) and not so._float_ok("0", None, "0", None, tag)
    # groups pair by their exact values, in any order
    cols = [("cat", "x"), ("sum(v)", tag)]
    ours = sorted([so._cv_parts(("b", "2"), cols, False), so._cv_parts(("a", "1"), cols, False)], key=so._cv_key)
    want = sorted([so._cv_parts(("a", "1", "1", "1"), cols, True), so._cv_parts(("b", "2", "1", "2"), cols, True)], key=so._cv_key)
    assert so._cv_same(ours, want, cols) is None
    assert so._cv_same(ours, want[:1], cols) is not None


def _covering_up():
    try:
        with psycopg.connect(DSN, connect_timeout=2) as con:
            return con.execute("SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'bitbm25' AND p.proname = 'facet'").fetchone()[0] > 0
    except psycopg.Error:
        return False


@pytest.mark.skipif(not _covering_up(), reason="needs a server with the covering pg_bitbm25 (bitbm25.facet): BENCH_PG_DSN")
def test_covering_oracle():
    for seeds, churn in [(range(20), False), (range(100, 103), True)]:
        stats = so.run_cv(DSN, seeds=seeds, rows=2000, statements=40, churn=churn)
        pushed = stats["pushed"] / stats["statements"]
        print(f"\ncovering oracle{' under churn' if churn else ''}: {stats['statements']} statements, {pushed:.0%} through the bitbm25 "
              f"aggregate/count/window path; by shape {dict(stats['pushed_shapes'])} of {dict(stats['shapes'])}; outcomes {dict(stats['outcomes'])}")
        assert stats["statements"] == 40 * len(seeds)
        # a statement that never takes the pushed path proves nothing about it
        assert pushed >= 0.4 and stats["pushed_shapes"]["win"] > 0, stats["notes"].most_common(10)
