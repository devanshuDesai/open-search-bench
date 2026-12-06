"""SQL-oracle cases of the analysis piece (bitbm25 analysis plan, Task 12.6). The server tests need
a Postgres with pg_bitbm25 at BENCH_PG_DSN and are skipped when it isn't reachable."""

import psycopg
import pytest

from bench import sql_oracle_analysis as sa
from bench.engines.postgres import DSN


def _up():
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except psycopg.OperationalError:
        return False


server = pytest.mark.skipif(not _up(), reason="needs a Postgres with pg_bitbm25 at BENCH_PG_DSN")


def test_analyze():
    assert sa.analyze("The cat x of Dogs", {"the", "of"}, 0) == ["cat", "x", "dogs"]
    assert sa.analyze("The cat x of Dogs", set(), 3) == ["the", "cat", "dogs"]


def test_expand_spec_example():
    assert sa.expand("sofa bed", ["sofa, couch, settee chair"], "all", set()) == '["couch" "settee chair" "sofa"] "bed"'
    assert sa.expand("sofa bed", ["sofa, couch"], "any", set()) == '[["couch" "sofa"] "bed"]'


def test_expand_rule_forms():
    # the longest left side wins; a directed rule drops the typed words
    assert sa.expand("sofa bed", ["sofa bed => futon", "sofa, couch"], "all", set()) == '["futon"]'
    # a no-op longest match falls back to the shorter one
    assert sa.expand("sofa bed", ["sofa bed => sofa bed", "sofa, couch"], "all", set()) == '["couch" "sofa"] "bed"'
    # escapes, comments, quoting, stopwords in the words, no run
    assert sa.expand("c", ["a\\,b, c"], "all", set()) == '["a,b" "c"]'
    assert sa.expand("sofa", ["# x\n\nsofa, couch"], "all", set()) == '["couch" "sofa"]'
    assert sa.expand("a_b", [], "all", set()) == '"a\\_b"'
    assert sa.expand("sofa the bed", ["sofa bed, futon"], "all", {"the"}) == '["futon" "sofa the bed"]'
    assert sa.expand("the", ["sofa, couch"], "any", {"the"}) == ""


def test_check_top():
    want = {1: 3.0, 2: 2.0, 3: 2.0, 4: 1.0}
    sa.check_top([(1, 3.0), (3, 2.0)], want, 2, "ties")
    with pytest.raises(AssertionError):
        sa.check_top([(1, 3.0), (4, 1.0)], want, 2, "wrong row")


@server
def test_options_against_oracle():
    with psycopg.connect(DSN, autocommit=True) as con:
        for seed in (1, 2):
            sa.run_options(con, seed)


@server
def test_synonyms_against_oracle():
    with psycopg.connect(DSN, autocommit=True) as con:
        for seed in (1, 2, 3):
            sa.run_synonyms(con, seed)
