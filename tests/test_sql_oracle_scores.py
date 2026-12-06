"""The scoring-functions SQL oracle (functions plan, Task B9). The server test needs a Postgres with
pg_bitbm25 at BENCH_PG_DSN and is skipped when it isn't reachable."""

import psycopg
import pytest

from bench import sql_oracle_scores as ss
from bench.engines.postgres import DSN


def _up():
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except psycopg.OperationalError:
        return False


server = pytest.mark.skipif(not _up(), reason="needs a Postgres with pg_bitbm25 at BENCH_PG_DSN")

DOCS = {1: "a b", 2: "a c c", 3: "a w3", 4: "c"}


def score(words, op="OR", boosts=None, dense=None, k1=None, b=None, add=None, replace=None):
    return ss.policy_scores(DOCS, words, op, boosts or {}, dense, k1, b, add, replace)


def test_matching_is_unchanged():
    assert score(["a"]).keys() == score(["a"], dense=0.5).keys() == score(["a"], replace=["b"]).keys() == {1, 2, 3}
    assert score(["a", "b"], "AND").keys() == {1}


def test_dense_and_pinned():
    # a is in 3 of 4 rows: dense at 0.5, not at 0.8; pinned by a boost or term_add
    assert set(score(["a"], dense=0.5).values()) == {0.0}
    assert all(s > 0 for s in score(["a"], dense=0.8).values())
    assert score(["a"], boosts={"a": 1.0}, dense=0.5) == score(["a"], boosts={"a": 1.0})
    assert score(["a"], dense=0.5, add=["a"]) == score(["a"])


def test_stop_words_only_with_dense():
    assert score(["w3"])[3] > 0
    assert score(["w3"], dense=2.0) == {3: 0.0}
    assert score(["a"], dense=2.0, add=["w3"]) == score(["a"])  # never re-added


def test_term_edits():
    plain_b = score(["b"])
    assert score(["a"], replace=["b"]) == {1: plain_b[1], 2: 0.0, 3: 0.0}
    added = score(["a"], add=["b"])
    assert added[1] == pytest.approx(score(["a"])[1] + plain_b[1]) and added[2] == score(["a"])[2]


def test_k1_b():
    flat, own = score(["a"], b=0.0), score(["a"])
    assert flat[1] == flat[2] and own[1] > own[2]  # b 0: no length normalization
    assert score(["a"], k1=0.6) != own


@server
def test_scores_against_oracle():
    with psycopg.connect(DSN, autocommit=True) as con:
        for seed in (1, 2, 3):
            ss.run_scores(con, seed)
