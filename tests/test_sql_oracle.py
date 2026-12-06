"""The SQL oracle (bitbm25 foundation plan 0b, Task 18): independent leaf scores joined into
Postgres's own evaluation under one snapshot.

The server tests need `docker compose up -d` with the pg_bitbm25 image; they are skipped when it
is not reachable."""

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


def test_repeated_term_weighs_twice():
    """Foundation revision 5: a term written twice counts twice; matching is unchanged."""
    from bench.sql_oracle import leaf_scores

    vals = {1: "a b", 2: "b c", 3: "a a c", 4: None}
    once, twice = leaf_scores(vals, "a"), leaf_scores(vals, "a a")
    assert {i: t for i, (t, _) in once.items()} == {i: t for i, (t, _) in twice.items()}
    assert all(twice[i][1] == 2 * once[i][1] for i in vals)
    mixed = leaf_scores(vals, "a OR a OR b")
    assert mixed[1][1] == leaf_scores(vals, "a OR b")[1][1] + once[1][1]
