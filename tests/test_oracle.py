import math

from bench.corpus import normalize
from bench.oracle import B, K1, Oracle
from bench.run import correctness

DOCS = ["apple banana", "apple apple cherry", "banana cherry date", "cherry banana"]


def test_normalize():
    assert normalize("Héllo, WORLD_42!  <b>x</b>") == "hello world 42 b x b"
    assert normalize("a" * 40 + " ok") == "ok"


def test_bm25_matches_hand_computation():
    o = Oracle(DOCS)
    idf = math.log(1 + (4 - 2 + 0.5) / (2 + 0.5))  # "apple" is in 2 of 4 docs
    tf, dl, avgdl = 2, 3, 10 / 4
    want = idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * dl / avgdl))
    assert math.isclose(o.scores(["apple"])[1], want)


def test_and_or_phrase():
    o = Oracle(DOCS)
    assert o.matches(["apple", "cherry"], "and").tolist() == [1]
    assert o.matches(["apple", "date"], "or").tolist() == [0, 1, 2]
    assert o.phrase_matches(["cherry", "banana"]).tolist() == [3]
    assert o.phrase_matches(["banana", "cherry"]).tolist() == [2]


def test_sql_oracle_agrees(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from bench.corpus import synthetic
    from bench.oracle_sql import SqlOracle

    docs = synthetic(3_000, seed=1, vocab=500)
    pq.write_table(pa.table({"body": docs}), tmp_path / "c.parquet")
    py, sql = Oracle(docs), SqlOracle(tmp_path / "c.parquet", tmp_path / "o.duckdb")
    assert sql.n == py.n and math.isclose(sql.avgdl, py.avgdl)
    terms, df = sql.vocab()
    assert dict(zip(terms, df.tolist())) == {t: py.df(t) for t in py.postings}
    for q in (["w0"], ["w0", "w7"], ["w3", "w40", "w300"], ["w2", "w5"], ["w1", "nope"]):
        for mode in ("or", "and"):
            a, b = py.answer(q, mode, 10), sql.answer(q, mode, 10)
            assert a[2] == b[2] and sorted(a[1]) == sorted(b[1]), (q, mode)
    for q in (["w0", "w1"], ["w5", "w0", "w2"]):
        assert py.phrase_matches(q).tolist() == sql.phrase_matches(q).tolist()


def test_ties_are_acceptable():
    o = Oracle(["x y", "x y", "x y", "z"])
    top, ok = o.topk(["x"], "or", k=2)
    assert len(top) == 2 and sorted(ok) == [0, 1, 2]
    q = {"count": 3, "acceptable": ok}
    assert correctness("top10", q, [2, 0, 1]) == 1.0  # top-10 of a 3-match query must return all 3
    assert math.isclose(correctness("top10", q, [2, 0]), 2 / 3)
    assert correctness("top10", q, [3]) == 0.0
    assert correctness("count", q, 3) == 1.0
