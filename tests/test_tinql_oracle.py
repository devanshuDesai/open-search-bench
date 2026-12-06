"""The SQL oracle's TINQL leaves (pg_bitbm25 query-language plan, addendum Task 15): the span table
and filters checked on hand-made rows from the spec, then random TINQL leaves inside random
statements against the extension, under both position-gap modes and both transposition costs.

The server test needs BENCH_PG_DSN pointing at a server with pg_bitbm25 installed; it is skipped
when that is not reachable."""

import random

import psycopg
import pytest

from bench import sql_oracle as so
from bench import tinql
from bench.engines.postgres import DSN


def hit(query: str, value, gaps: str = "collapse", swaps: bool = False, an: tinql.Analysis = tinql.PLAIN) -> bool:
    return tinql.matches(tinql.compile_query(query, an, gaps), tinql.row_of(value, gaps, an), swaps)


def test_at_least_counts():
    # repeats count; a no-token item (a run of commas) drops out before counting, as in every list
    assert hit("AT LEAST 2 OF [beer beer wine]", "beer") and not hit("AT LEAST 2 OF [beer wine]", "beer")
    assert hit("AT LEAST 100% OF [, t1]", "t1") and not hit("AT LEAST 100% OF [, t1]", "t2")
    assert hit("AT LEAST 67% OF [, t1 t2]", "t1 t2") and not hit("AT LEAST 67% OF [, t1 t2]", "t1")
    assert not hit("AT LEAST 0 OF [t1]", "") and hit("AT LEAST 0 OF [t1]", "x")
    assert not hit("AT LEAST 4 OF [a b c]", "a b c") and hit("x OR AT LEAST 4 OF [a b c]", "x")
    assert hit("(AT LEAST 2 OF [a b c]) NEAR/1 d", "a c d") and not hit("(AT LEAST 2 OF [a b a]) NEAR/5 x", "a x")
    assert hit("(AT LEAST 2 OF [a b a]) NEAR/5 x", "a a x")


def test_boost_weights():
    w = lambda text: tinql.scoring_weights(tinql.compile_query(text))
    assert w('"craft beer"^3 OR (craft NEAR/5 beer)') == {"craft": 4.0, "beer": 4.0}
    assert w("(AT LEAST 2 OF [be be or]) NEAR/3 to") == {"be": 2.0, "or": 1.0, "to": 1.0}
    assert w("x OR AT LEAST 4 OF [a b c]") == {"x": 1.0, "a": 1.0, "b": 1.0, "c": 1.0}
    assert w("t1 AND NOT t2^2") == {"t1": 1.0}
    assert w("AT LEAST 2 OF [a^2 b a]") == {"a": 3.0, "b": 1.0}
    assert w("(t1 t2)^-0.5") == {"t1": -0.5, "t2": -0.5}
    for bad, err in [("t^10001", "tinql-boost-out-of-range"), ("t ^2", "tinql-syntax-error"), ("a OR b^=1", "tinql-constant-not-whole-query")]:
        with pytest.raises(tinql.TinqlError, match=err):
            tinql.compile_query(bad)


def test_constant():
    got = so.leaf_scores({1: "t1 t2", 2: "t2", 3: None}, "t1^=2")
    assert got == {1: (True, 2.0), 2: (False, 0.0), 3: (None, 0.0)}


def test_any_three_valued():
    rows = {1: "apple pie", 2: "apple", 3: "pie", 4: "", 5: None}
    truth = lambda arr: {i: t for i, (t, _) in so.any_leaf(rows, arr).items()}
    assert truth(["apple"]) == {1: True, 2: True, 3: False, 4: False, 5: None}
    assert truth(["apple", None]) == {1: True, 2: True, 3: None, 4: None, 5: None}
    assert truth([]) == {1: False, 2: False, 3: False, 4: False, 5: False}
    assert truth(None) == {i: None for i in rows}
    # one leaf: apple weighs 2 in ANY(ARRAY['apple', 'apple pie'])
    assert so.any_leaf(rows, ["apple", "apple pie"])[1] == so.leaf_scores(rows, "apple OR (apple pie)")[1]


def test_analysis_lowering():
    # the query-language spec's "Parsing and matching per field" under the analysis piece's filters
    stop, short = tinql.Analysis(frozenset({"the", "a"})), tinql.Analysis(min_bytes=3)
    both = tinql.Analysis(frozenset({"the", "of"}), 3)
    # stopwords alone: the word drops out; any other filter: it matches nothing
    assert hit("the cat", "cat x", an=stop) and hit("the", "cat", an=stop) is False
    assert not hit("x cat", "x cat", an=short) and hit("x OR cat", "cat", an=short)
    assert not hit("of cat", "cat", an=both) and hit("the cat", "cat", an=both)  # "of" is short too
    assert not hit("the AND NOT cat", "dog", an=stop) and hit("cat AND NOT the", "cat", an=stop)
    assert hit("the NEAR/2 cat", "cat", an=stop) and hit("[the cat]", "cat", an=stop)
    assert not hit("the NOT ENCLOSES cat", "dog", an=stop) and hit("the ENCLOSES cat", "cat", an=stop)
    # in a phrase a dropped word only moves positions: preserve keeps its place, collapse closes up
    assert hit('"running the cat"', "running a cat", "preserve", an=stop)
    assert not hit('"running the cat"', "running cat", "preserve", an=stop)
    assert hit('"running the cat"', "running cat", "collapse", an=stop)
    assert hit('"running x cat"', "running yz cat", "preserve", an=short)
    # a phrase of dropped words alone matches nothing; a slot of them drops out, its _ stays
    assert not hit('"the"', "cat", an=stop)
    assert hit('"cat [the] _ dog"', "cat x dog", an=stop) and not hit('"cat [the] _ dog"', "cat dog", an=stop)
    # the index side: dropped words aren't terms and don't count in the length
    assert tinql.row_of("the cat sat", "preserve", stop).pos == {"cat": [1], "sat": [2]}
    assert tinql.row_of("the cat sat", "collapse", stop).n == 2


def test_span_table():
    # gap filters read the operand's antichain: t1 t1 t3's only minimal Ordered(t1, t3) is [1, 2]
    assert not hit('"t1 _ t3"', "t1 t1 t3")
    assert hit('"t1 _ t3"', "t1 x t3")
    # the disjoint form of a gap-read Unordered
    assert hit("t1 NEAR/0 [t1 t2]", "t1 t2")
    assert hit("(t1 AND t2) NEAR/3 t3", "t1 x t2 t3")
    assert not hit("(t1 AND t2) NEAR/3 t3", "t1 x x x x t3 t2")
    assert hit('"a _ b __ c"', "a x b x x c")
    assert not hit('"a _ b __ c"', "a x b x c")
    assert hit('"a _ b"~1', "a x x b") and not hit('"a _ b"~1', "a b")
    assert hit('"a b"~2', "a x x b") and not hit('"a b"~2', "a x x x b")
    assert hit("a THEN/1 b", "a x b") and not hit("a THEN/1 b", "b x a")
    assert hit("a NEAR/1 b", "b x a")
    assert not hit("t1 BEFORE t2", "t2 t1") and hit("t1 BEFORE t2", "t1 t2")
    assert hit("t1 AFTER t2", "t2 t1")
    assert hit("(a NEAR/5 b) WITHIN 3", "a x b") and not hit("(a NEAR/5 b) WITHIN 2", "a x b")
    assert hit("(a NEAR/10 b) ENCLOSES c", "a c b") and not hit("(a NEAR/10 b) ENCLOSES c", "a b c")
    assert hit("c ENCLOSED BY (a NEAR/10 b)", "a c b")
    assert hit("a NOT ENCLOSED BY (b NEAR/5 c)", "a b c") and not hit("a NOT ENCLOSED BY (b NEAR/5 c)", "b a c")
    assert hit("(a NEAR/5 b) OVERLAPPING (c NEAR/5 d)", "a c b d")
    assert hit("a NOT OVERLAPPING b", "a b") and hit("a NOT OVERLAPPING b", "a") and not hit("a NOT OVERLAPPING b", "b")
    # inside a span, x AND NOT y is NotContaining(x, y): intervals of x holding no y, not rows
    assert hit("(a AND NOT b) NEAR/3 c", "a c") and hit("(a AND NOT b) NEAR/3 c", "a b c")
    assert hit('("a x" AND NOT b) NEAR/3 c', "a x c") and not hit('("a x" AND NOT x) NEAR/3 c', "a x c")
    # * is the whole row's interval [0, extent - 1]: across preserved array elements too
    assert hit("* NOT ENCLOSES t1", "t2 t3") and not hit("* NOT ENCLOSES t1", "t2 t1")
    assert not hit("* NOT ENCLOSES t1", ["t2", "t1"], "preserve")
    assert hit("(* ENCLOSES t1) IN FIRST 2 WORDS", "t1 t2")
    assert not hit("(* ENCLOSES t1) IN FIRST 2 WORDS", ["t1", "t2"], "preserve")
    assert hit("(* ENCLOSES t1) IN FIRST 2 WORDS", ["t1", "t2"], "collapse")
    # a phrase across array elements: collapse follows on, preserve puts 100 positions between
    assert hit('"t2 t3"', ["t1 t2", "t3"]) and not hit('"t2 t3"', ["t1 t2", "t3"], "preserve")
    assert hit("t2 NEAR/150 t3", ["t1 t2", "t3"], "preserve")
    # phrase slots and a slot of several positions
    assert hit('"t1 [t2 t9] t3"', "t1 t9 t3") and not hit('"t1 [t2 t9] t3"', "t1 t3")
    assert hit('"[t2 NEAR/1 t3] t4"', "t3 x t2 t4")


def test_windows():
    row = "w0 w1 w2 w3 w4 w5 w6"  # 7 words
    at = lambda q: [i for i in range(7) if hit(f"w{i} IN {q}", row)]
    assert at("FIRST 3 WORDS") == [0, 1, 2]
    assert at("FIRST 25%") == [0, 1]  # ceil(7 * 25 / 100) = 2
    assert at("LAST 2 WORDS") == [5, 6]
    assert at("LAST 50%") == [3, 4, 5, 6]  # 4
    assert at("MIDDLE 50%") == [2, 3, 4]  # x = ceil(7 * 50 / 200) = 2
    assert at("WORDS 1 TO 1") == at("FIRST 1 WORDS") == [0]
    assert at("WORDS 2 TO 4") == [1, 2, 3]
    assert at("WORDS 3 TO 2") == at("FIRST 0 WORDS") == at("WORDS 0 TO 0") == []
    assert tinql.window(("first_pct", 100), 50_000_000) == (0, 42_949_672)  # saturating, as Lead
    assert tinql.window(("last_words", 3), 0) is None


def test_terms():
    assert [w for w in ["abc", "abx", "abcd", "ab", "acb", "bbc"] if hit("abc~1", w)] == ["abc", "abx", "abcd", "ab"]
    assert [w for w in ["abc", "acb", "bbc"] if hit("abc~1", w, swaps=True)] == ["abc", "acb"]
    assert hit("ab~0:2", "ba") and not hit("ab~1:2", "ba")
    assert hit("ab~0", "ab") and not hit("ab~0", "abc")
    assert [w for w in ["w0", "w1", "w15", "w2", "w20", "w3"] if hit("w1 TO w2", w)] == ["w1", "w15", "w2"]
    assert hit("* TO w2", "a") and not hit("w5 TO *", "w0")
    assert hit("MATCHES w1.*", "w15") and not hit("MATCHES w1", "w15") and not hit("MATCHES W1", "w1")
    assert hit("w?1", "wx1") and not hit("w?1", "w11x")
    assert hit("*1", "w21") and hit("w1*", "w1") and hit("w1*", "w19") and not hit("w1*", "w2")
    assert hit("*", "x") and not hit("*", "") and not hit("*", [])


def test_scores():
    terms = lambda q: dict(tinql.scoring_terms(tinql.compile_query(q)))
    assert terms("(apple NEAR/5 pie) NOT ENCLOSES apple") == {"apple": 1, "pie": 1}
    assert terms("x AND NOT y") == {"x": 1}
    assert terms("colour~2") == {"colour": 1}
    assert terms("appl* OR MATCHES a.* OR a TO b OR *") == {}
    assert terms('"a b" a') == {"a": 2, "b": 1}  # a term written twice weighs twice
    assert terms("[a b] BEFORE c") == {"a": 1, "b": 1, "c": 1}
    vals = {1: "apple pie", 2: "pie", 3: None, 4: ""}
    got = so.leaf_scores(vals, "appl*")
    assert got == {1: (True, 0.0), 2: (False, 0.0), 3: (None, 0.0), 4: (False, 0.0)}


def test_leaf_scores_unchanged_for_the_old_subset():
    rng = random.Random(5)
    vals = {i: " ".join(rng.choice(so.VOCAB[:20]) for _ in range(rng.randint(1, 12))) for i in range(300)}
    for q in ["w1", "w1 w2", "w1 OR w2", "w3 w3"]:
        got = so.leaf_scores(vals, q)
        words = q.split()
        assert sum(1 for t, _ in got.values() if t) == sum(1 for v in vals.values() if (all if "OR" not in q else any)(w in v.split() for w in words if w != "OR"))


# ---- random TINQL against the extension ----

WORDS = so.VOCAB[:40]


def random_tinql(rng: random.Random, depth: int = 2) -> str:
    """A TINQL text over common vocabulary words using every construct, never an error."""
    w = lambda: rng.choice(WORDS)

    def term():
        r = rng.random()
        if r < 0.55:
            return w()
        if r < 0.65:
            return w()[:2] + "*"
        if r < 0.70:
            return "*" + w()[-1]
        if r < 0.75:
            x = w()
            return x[0] + "?" + x[2:] if len(x) > 2 else x
        if r < 0.85:
            return f"{w()}~{rng.choice(['1', '2', '0:1', '2:1'])}"
        if r < 0.92:
            a, b = sorted([w(), w()])
            return rng.choice([f"{a} TO {b}", f"* TO {a}", f"{b} TO *"])
        return f"MATCHES w{rng.randint(1, 3)}[0-9]"

    def phrase():
        parts = []
        for i in range(rng.randint(2, 3)):
            if i and rng.random() < 0.25:
                parts.append("_" * rng.randint(1, 2))
            parts.append(f"[{term()} {w()}]" if rng.random() < 0.2 else w())
        slop = f"~{rng.randint(0, 3)}" if rng.random() < 0.3 else ""
        return '"' + " ".join(parts) + '"' + slop

    def span(d):
        r = rng.random()
        if d == 0 or r < 0.35:
            return term() if rng.random() < 0.7 else phrase()
        a, b = span(d - 1), span(d - 1)
        if r < 0.50:
            return f"({a} NEAR/{rng.randint(0, 6)} {b})"
        if r < 0.62:
            return f"({a} THEN/{rng.randint(0, 6)} {b})"
        if r < 0.68:
            return f"({a} {rng.choice(['AND', 'OR', 'AND NOT'])} {b})"
        if r < 0.74:
            return f"[{a} {b}]"
        if r < 0.80:
            return f"({a} WITHIN {rng.randint(1, 8)})"
        if r < 0.90:
            op = rng.choice(["ENCLOSES", "ENCLOSED BY", "OVERLAPPING", "NOT ENCLOSES", "NOT ENCLOSED BY", "NOT OVERLAPPING", "BEFORE", "AFTER"])
            return f"({a} {op} {b})"
        f = rng.choice([f"FIRST {rng.randint(0, 8)} WORDS", f"FIRST {rng.randint(0, 100)}%", f"LAST {rng.randint(0, 8)} WORDS", f"LAST {rng.randint(0, 100)}%", f"MIDDLE {rng.randint(0, 100)}%", f"WORDS {rng.randint(0, 5)} TO {rng.randint(0, 9)}"])
        return f"({a} IN {f})"

    def boolean(d):
        r = rng.random()
        if d == 0 or r < 0.3:
            return span(1) if rng.random() < 0.6 else term()
        if r < 0.38:
            return rng.choice(["*", f"(* NOT ENCLOSES {span(0)})", f"(* AND NOT {term()})"])
        a, b = boolean(d - 1), boolean(d - 1)
        return rng.choice([f"({a} {b})", f"({a} AND {b})", f"({a} OR {b})", f"({a} AND NOT {b})", f"[{a} {b}]", f"ALL OF [{a} {b}]"])

    return boolean(depth)


def test_random_tinql_parses():
    rng = random.Random(11)
    for _ in range(2000):
        q = random_tinql(rng)
        tinql.compile_query(q)  # no error


def _up():
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except psycopg.OperationalError:
        return False


@pytest.mark.skipif(not _up(), reason="needs BENCH_PG_DSN with pg_bitbm25")
@pytest.mark.parametrize("gaps,cost", [("collapse", 2), ("preserve", 2), ("collapse", 1), ("preserve", 1)])
def test_tinql_against_extension(gaps, cost):
    with psycopg.connect(DSN, autocommit=True) as con:
        spec = so.make_table(con, f"tq_{gaps}_{cost}", 7 + cost, 3000)
        spec.gaps, spec.transpositions = gaps, cost == 1
        con.execute(f"ALTER INDEX {spec.name}_idx SET (positions = true, position_gaps = '{gaps}')")
        con.execute(f"REINDEX INDEX {spec.name}_idx")
        con.execute(f"SET bitbm25.fuzzy_transposition_cost = {cost}")
        rng = random.Random(1000 + cost)
        for _ in range(120):
            stmt = so.random_stmt(rng, spec)
            stmt.leaves = [(f, None if q is None else random_tinql(rng)) for f, q in stmt.leaves]
            so.compare(con, stmt, spec, scores_valid=True)
        con.execute(f"DROP TABLE {spec.name}")


def test_parser_edges():
    # a ^ or ~ left over (a boost with no number, a spaced one, a bare ~) is an error, not a hang
    for bad in ["a^", "a ^2", "t1~"]:
        with pytest.raises(tinql.TinqlError):
            tinql.parse(bad)
    with pytest.raises(tinql.TinqlError, match="tinql-empty"):
        tinql.compile_query('""')
    assert not hit("", "a b")  # empty text matches nothing


def test_null_array_elements_dropped():
    # the extension drops NULL elements before placing (pg/src/row.rs text_array)
    assert tinql.row_of([None, "t1 t2"], "preserve").pos == {"t1": [0], "t2": [1]}
    assert hit("t1 IN FIRST 1 WORDS", [None, "t1"], "preserve")
