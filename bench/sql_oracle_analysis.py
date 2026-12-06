"""SQL-oracle cases for pg_bitbm25's analysis options and synonyms (bitbm25 analysis piece, Task 12).

The whitespace tokenizer's analysis is reproduced independently (split on whitespace, fold case,
drop stopwords and short words: `bench.tinql.Analysis`), and queries are TINQL leaves read by
`bench.tinql` under that analysis (`sql_oracle.leaf_scores`), so the extension's `stopwords`,
`stopword_list` and `min_token_bytes` are checked by row counts and BM25 scores of words, ORs,
phrases and NEAR under both position-gap modes; `bitbm25.expand_synonyms` by its exact output
against a Python implementation of the spec's rules ("Synonyms"), and `==>` over that output by
its rows and scores. The synonym expander follows the engine's algorithm closely (longest left
side, union, no-op fallback), so it checks the SQL plumbing, quoting, analysis and modes more than
the algorithm, which the engine's own brute-force test covers; max_alternatives, positions and rule
errors are pg regression tests. Other tokenizers are checked by fixtures in the engine: a Python
copy of ICU or Jieba would prove nothing more.
"""

import random

import psycopg

from bench import sql_oracle as so
from bench import tinql
from bench.sql_oracle import REL

VOCAB = [f"w{i}" for i in range(100)]
# words of NLTK's English stopword list (the engine's `stopwords = 'en'`), and words under 3 bytes
STOP_EN = ["the", "a", "of", "and", "to", "in", "is", "it"]
SHORT = ["x", "yz"]

# (table, WITH options, stopwords the oracle drops, min_token_bytes)
CASES = [
    ("an_stop", "stopwords = 'en'", set(STOP_EN), 0),
    ("an_list", "stopword_list = 'w1 W2'", {"w1", "w2"}, 0),
    ("an_short", "min_token_bytes = 3", set(), 3),
    ("an_all", "stopwords = 'en', stopword_list = 'w1, w2', min_token_bytes = 3", set(STOP_EN) | {"w1", "w2"}, 3),
]


def analyze(text: str, stop: set, min_bytes: int) -> list[str]:
    """The whitespace tokenizer under TIN's default folding, with the drop filters."""
    an = tinql.Analysis(frozenset(stop), min_bytes)
    return [t for w in text.split() if (t := an.kept(w)) is not None]


def scores(docs: dict, query: str, stop: set, min_bytes: int, gaps: str = "collapse") -> dict:
    """{id: score} of the rows matching the TINQL leaf `query`, both sides analyzed with the drop
    filters: BM25 over the analyzed texts (k1 1.2, b 0.75, Lucene idf; a term written n times
    weighs n), as `sql_oracle.leaf_scores` scores every leaf."""
    an = tinql.Analysis(frozenset(stop), min_bytes)
    return {i: sc for i, (m, sc) in so.leaf_scores(docs, query, gaps, False, an).items() if m}


def check_top(ours: list, want: dict, k: int, ctx: str):
    """`ours` (id, score) is a valid top `k` of `want` within the engine's f32 tolerance."""
    for i, s in ours:
        assert i in want and abs(s - want[i]) <= REL * max(abs(want[i]), 1e-30), f"{ctx}: id {i} {s} vs {want.get(i)}"
    ranked = sorted(want.items(), key=lambda kv: (-kv[1], kv[0]))
    assert len(ours) == min(k, len(ranked)), f"{ctx}: {len(ours)} rows"
    if ranked:
        kth = ranked[min(k, len(ranked)) - 1][1]
        near = lambda s: abs(s - kth) <= REL * max(abs(kth), 1e-30)
        must = {i for i, s in ranked[:k] if not near(s)}
        may = {i for i, s in ranked if s >= kth or near(s)}
        got = {i for i, _ in ours}
        assert must <= got <= may, f"{ctx}: ours {ours} want {ranked[: k + 3]}"


def _text(rng: random.Random) -> str:
    words = VOCAB[:40] + STOP_EN + SHORT
    return " ".join(rng.choices(words, weights=[1 / (i + 1) for i in range(len(words))], k=rng.randint(1, 20)))


def _query(rng: random.Random) -> str:
    """Words (stopwords and short words among them) as an AND, an OR, a phrase or a NEAR chain."""
    words = rng.sample(VOCAB[:15] + STOP_EN[:3] + SHORT, rng.randint(1, 3))
    r = rng.random()
    if r < 0.3:
        return " OR ".join(words)
    if r < 0.6:
        return " ".join(words)
    if r < 0.85:
        return '"' + " ".join(words) + '"'
    return f" NEAR/{rng.randint(0, 3)} ".join(words)


def compare(con, table: str, sql_query: str, args: list, want: dict, ctx: str):
    """`table`'s count and top 10 for `body ==> <sql_query>` equal the oracle's `want`."""
    (count,) = con.execute(f"SELECT count(*) FROM {table} WHERE body ==> {sql_query}", args).fetchone()
    assert count == len(want), f"{ctx}: count {count} vs {len(want)}"
    ours = con.execute(f"SELECT id, bitbm25.score(ctid) FROM {table} WHERE body ==> {sql_query} ORDER BY 2 DESC, id LIMIT 10", args).fetchall()
    check_top(ours, want, 10, ctx)


def _load(con, table: str, docs: dict):
    con.execute(f"DROP TABLE IF EXISTS {table}")
    con.execute(f"CREATE TABLE {table} (id int, body text)")
    with con.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
        for i, t in docs.items():
            cp.write_row((i, t))


def run_options(con, seed: int, rows: int = 2000, queries: int = 40):
    """Each case's table (positions on; `collapse` for odd seeds, `preserve` for even ones):
    every query's count and top 10 equal the oracle's."""
    rng = random.Random(seed)
    gaps = "preserve" if seed % 2 == 0 else "collapse"
    docs = {i: _text(rng) for i in range(1, rows + 1)}
    for table, with_, stop, min_bytes in CASES:
        _load(con, table, docs)
        con.execute(f"CREATE INDEX ON {table} USING bitbm25 (body) WITH (tokenizer = 'whitespace', positions = true, position_gaps = '{gaps}', {with_})")
        for _ in range(queries):
            q = _query(rng)
            compare(con, table, "%s", [q], scores(docs, q, stop, min_bytes, gaps), f"{table} ({with_}, {gaps}): {q!r}")
        con.execute(f"DROP TABLE {table}")


# ---- synonyms ----


def _side(text: str) -> list[str]:
    """One side's terms: split on unescaped commas, `\\x` read as `x`, each trimmed."""
    terms, term, chars = [], "", iter(text)
    for c in chars:
        if c == "\\":
            term += next(chars)
        elif c == ",":
            terms.append(term.strip())
            term = ""
        else:
            term += c
    terms.append(term.strip())
    assert all(terms), f"empty term in {text!r}"
    return terms


def parse_rules(text: str) -> list[tuple[list[str], list[str], bool]]:
    """Every rule of one element: (left terms, right terms, equivalence?)."""
    out = []
    for line in text.split("\n"):
        if not line.strip() or line.strip().startswith("#"):
            continue
        at, esc = None, False
        for i, c in enumerate(line):
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif line.startswith("=>", i):
                at = i
        if at is None:
            terms = _side(line)
            out.append((terms, terms, True))
        else:
            out.append((_side(line[:at]), _side(line[at + 2 :]), False))
    return out


def quote(text: str) -> str:
    return '"' + "".join("\\" + c if c in '"\\_[]' else c for c in text) + '"'


def expand(words: str, rules: list, mode: str, stop: set) -> str:
    """The spec's synonym expansion over the whitespace analysis."""
    an = lambda t: tuple(analyze(t, stop, 0))
    by_left, lengths = {}, set()
    for element in rules:
        if element is None:
            continue
        for lefts, rights, same in parse_rules(element):
            rs = [(an(t), t) for t in rights]
            for left in lefts:
                lt = an(left)
                lengths.add(len(lt))
                e = by_left.setdefault(lt, {"alts": [], "seen": set(), "lists": False})
                for r in rs:
                    if r[0] not in e["seen"]:
                        e["seen"].add(r[0])
                        e["alts"].append(r)
                e["lists"] |= same or any(r[0] == lt for r in rs)
    # kept tokens with their source spans (stopwords are not tokens)
    toks, pos = [], 0
    for w in words.split():
        start = words.index(w, pos)
        pos = start + len(w)
        if an(w):
            toks.append((an(w)[0], start, pos))
    runs, at = [], 0
    while at < len(toks):
        matched = None
        for n in sorted(lengths, reverse=True):
            if n > len(toks) - at or (key := tuple(t for t, _, _ in toks[at : at + n])) not in by_left:
                continue
            e = by_left[key]
            typed = (key, words[toks[at][1] : toks[at + n - 1][2]])
            in_rules = key in e["seen"]
            if len(e["alts"]) + (e["lists"] and not in_rules) == 1 and in_rules:
                continue  # only the typed words: try a shorter match
            union = ([typed] if e["lists"] else []) + [a for a in e["alts"] if not e["lists"] or a[0] != key]
            matched = (n, sorted(union, key=lambda a: a[0]))
            break
        if matched is None:
            runs.append(quote(words[toks[at][1] : toks[at][2]]))
            at += 1
            continue
        runs.append("[" + " ".join(quote(t) for _, t in matched[1]) + "]")
        at += matched[0]
    if mode == "any":
        return "[" + " ".join(runs) + "]" if runs else ""
    return " ".join(runs)


def _term(rng: random.Random) -> str:
    words = rng.sample(VOCAB[:8], rng.randint(1, 2))
    return "\\,".join(words) if rng.random() < 0.05 else " ".join(words)


def _rule(rng: random.Random) -> str:
    if rng.random() < 0.5:
        return ", ".join(_term(rng) for _ in range(rng.randint(2, 3)))
    left = [_term(rng) for _ in range(rng.randint(1, 2))]
    right = left[:1] if rng.random() < 0.1 else [_term(rng) for _ in range(rng.randint(1, 2))]
    return ", ".join(left) + " => " + ", ".join(right)


def run_synonyms(con, seed: int, cases: int = 200, rows: int = 300):
    """`bitbm25.expand_synonyms` equals `expand` on random rules and words, and `==>` over the
    function finds the rows and scores the oracle reads from that TINQL."""
    rng = random.Random(seed)
    docs = {i: " ".join(rng.choices(VOCAB[:8] + ["the"], k=rng.randint(1, 8))) for i in range(1, rows + 1)}
    _load(con, "an_syn", docs)
    con.execute(
        "CREATE INDEX an_syn_idx ON an_syn USING bitbm25 "
        "(body bitbm25_text_ops (positions = true)) WITH (tokenizer = 'whitespace', stopwords = 'en')"
    )
    for _ in range(cases):
        rules = [_rule(rng) for _ in range(rng.randint(1, 4))]
        if rng.random() < 0.1:
            rules.append(None)
        if rng.random() < 0.1:
            rules[0] = "# a comment\n\n" + rules[0]
        words = "  ".join(rng.choices(VOCAB[:8] + ["the", "The"], k=rng.randint(1, 6)))
        mode = rng.choice(["all", "any"])
        (got,) = con.execute("SELECT bitbm25.expand_synonyms('an_syn_idx', 'body', %s, %s, %s)", [words, rules, mode]).fetchone()
        want = expand(words, rules, mode, set(STOP_EN))
        ctx = f"words {words!r} rules {rules!r} mode {mode}"
        assert got == want, f"{ctx}: {got!r} vs {want!r}"
        call = "bitbm25.expand_synonyms('an_syn_idx', 'body', %s, %s, %s)"
        compare(con, "an_syn", call, [words, rules, mode], scores(docs, want, set(STOP_EN), 0), f"{ctx}: ==> {want!r}")
    con.execute("DROP TABLE an_syn")


def run(dsn: str, seeds):
    with psycopg.connect(dsn, autocommit=True) as con:
        for seed in seeds:
            run_options(con, seed)
            run_synonyms(con, seed)
