"""SQL-oracle cases for pg_bitbm25's scoring functions (functions piece, Task B9).

`bitbm25.score` with `dense_ratio`, `k1`, `b`, `term_add` and `term_replace`, and
`bitbm25.max_score`, against BM25 computed here over the heap's texts, following the spec's
"relation's scoring policy" (functions design): a term is dense when `df >= dense_ratio * N`, and
scores nothing unless pinned (an explicit `^`) or named by `term_add`; with `dense_ratio` given the
index's `score_stop_words` score nothing too; `term_add` keeps a term the query scores (pinned) and
adds an absent one with weight 1; `term_replace` scores only its terms, weight 1; added and
replacing terms count once per matching row. Matching is never changed. Scores agree within the
engine's f32 tolerance; a row with no scored term scores exactly 0. `max_score` is the most any row
the statement returns scores, under the policy with the field's own `k1` and `b`.

Texts are whitespace-separated lowercase words (the default analyzer's tokens as written), so the
oracle needs no analyzer of its own.
"""

import math
import random
from collections import Counter

import psycopg

from bench.sql_oracle import REL

K1, B = 1.2, 0.75
VOCAB = [f"w{i}" for i in range(60)]
DENSE = ["d0", "d1", "d2"]  # in most rows, so some ratios make them dense
STOP = ["w3", "d2"]  # the index's score_stop_words


def _text(rng: random.Random) -> str:
    words = rng.choices(VOCAB, weights=[1 / (i + 1) for i in range(len(VOCAB))], k=rng.randint(1, 15))
    words += [d for j, d in enumerate(DENSE) if rng.random() < 0.8 - 0.2 * j]
    rng.shuffle(words)
    return " ".join(words)


def policy_scores(docs: dict, words: list, op: str, boosts: dict, dense, k1, b, add, replace) -> dict:
    """{id: score} of the rows `words` joined by `op` (OR, or AND as a space) match, under the
    policy; boosts {word: b} are written `word^b` (pinned)."""
    rows = {i: Counter(t.split()) for i, t in docs.items()}
    n = len(rows)
    lens = {i: sum(c.values()) for i, c in rows.items()}
    avg = sum(lens.values()) / n
    df = Counter(t for c in rows.values() for t in c)
    k1 = K1 if k1 is None else k1
    b = B if b is None else b
    stop = lambda t: dense is not None and t in STOP
    weight = {w: boosts.get(w, 1.0) for w in words}
    leaf, pseudo = {}, {}
    if replace is not None:
        for t in replace:
            if not stop(t):
                pseudo[t] = 1.0
    else:
        added = [t for t in (add or []) if not stop(t)]
        for w, wt in weight.items():
            pinned = w in boosts or w in added
            if stop(w) or (dense is not None and df[w] >= dense * n and not pinned):
                continue
            leaf[w] = wt
        for t in added:
            if t not in weight:
                pseudo[t] = 1.0

    def bm25(i, terms):
        s = 0.0
        for t, wt in terms.items():
            tf = rows[i][t]
            if tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += wt * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * lens[i] / avg))
        return s

    match = any if op == "OR" else all
    return {i: bm25(i, leaf) + bm25(i, pseudo) for i, c in rows.items() if match(c[w] > 0 for w in words)}


def _case(rng: random.Random) -> dict:
    words = rng.sample(VOCAB[:12] + DENSE + STOP[:1], rng.randint(1, 3))
    boosts = {w: rng.choice([0.5, 1.0, 2.0]) for w in words if rng.random() < 0.25}
    pick = lambda: rng.sample(VOCAB[:20] + DENSE + STOP, rng.randint(1, 2))
    edit = rng.random()
    return {
        "words": words,
        "op": rng.choice(["OR", "AND"]),
        "boosts": boosts,
        "dense": rng.choice([None, 0.3, 0.5, 0.7, 2.0]),
        "k1": rng.choice([None, None, 0.6, 2.0]),
        "b": rng.choice([None, None, 0.0, 0.4, 1.0]),
        "add": pick() if edit < 0.25 else None,
        "replace": pick() if 0.25 <= edit < 0.4 else None,
        "residual": rng.random() < 0.3,
    }


def _lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, list):
        return "ARRAY[" + ", ".join(f"'{t}'" for t in v) + "]::text[]"
    return repr(float(v))


def check(con, table: str, docs: dict, c: dict):
    """One case: every matching row's score, the top 10 by that score, and max_score."""
    query = (" OR " if c["op"] == "OR" else " ").join(w + (f"^{c['boosts'][w]}" if w in c["boosts"] else "") for w in c["words"])
    opts = f"dense_ratio => {_lit(c['dense'])}, k1 => {_lit(c['k1'])}, b => {_lit(c['b'])}, term_add => {_lit(c['add'])}, term_replace => {_lit(c['replace'])}"
    keep = (lambda i: i % 3 != 0) if c["residual"] else (lambda i: True)
    where = "body ==> %s" + (" AND id %% 3 <> 0" if c["residual"] else "")
    want = {i: s for i, s in policy_scores(docs, c["words"], c["op"], c["boosts"], c["dense"], c["k1"], c["b"], c["add"], c["replace"]).items() if keep(i)}
    ctx = f"{query!r} {opts} residual={c['residual']}"
    near = lambda got, w: got == w if w == 0 else abs(got - w) <= REL * abs(w)
    got = dict(con.execute(f"SELECT id, bitbm25.score(ctid, {opts}) FROM {table} WHERE {where}", [query]).fetchall())
    assert got.keys() == want.keys(), f"{ctx}: rows {sorted(got.keys() ^ want.keys())[:10]} differ"
    bad = [(i, got[i], want[i]) for i in want if not near(got[i], want[i])]
    assert not bad, f"{ctx}: {len(bad)} scores differ, e.g. {bad[:3]}"
    top = con.execute(f"SELECT id, bitbm25.score(ctid, {opts}) FROM {table} WHERE {where} ORDER BY 2 DESC, id LIMIT 10", [query]).fetchall()
    ranked = sorted(want.items(), key=lambda kv: (-kv[1], kv[0]))
    assert len(top) == min(10, len(ranked)), f"{ctx}: top {len(top)} rows"
    if ranked:
        kth = ranked[len(top) - 1][1]
        assert all(near(s, want[i]) and (want[i] >= kth or near(want[i], kth)) for i, s in top), f"{ctx}: top {top} vs {ranked[:12]}"
    # max_score follows the policy with the field's own k1 and b
    policy = f"dense_ratio => {_lit(c['dense'])}, term_add => {_lit(c['add'])}, term_replace => {_lit(c['replace'])}"
    own = {i: s for i, s in policy_scores(docs, c["words"], c["op"], c["boosts"], c["dense"], None, None, c["add"], c["replace"]).items() if keep(i)}
    rows = con.execute(f"SELECT bitbm25.score(ctid, {policy}), bitbm25.max_score(ctid) FROM {table} WHERE {where}", [query]).fetchall()
    if own:
        m = max(own.values())
        assert all(near(mx, m) for _, mx in rows), f"{ctx}: max_score {rows[0][1]} vs {m}"
        assert all(s <= mx for s, mx in rows), f"{ctx}: a row scores above max_score"
    else:
        assert rows == [], f"{ctx}: {rows}"


def load(con, table: str, seed: int, rows: int) -> dict:
    rng = random.Random(seed)
    docs = {i: _text(rng) for i in range(1, rows + 1)}
    con.execute(f"DROP TABLE IF EXISTS {table}")
    con.execute(f"CREATE TABLE {table} (id int, body text)")
    with con.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
        for i, t in docs.items():
            cp.write_row((i, t))
    con.execute(f"CREATE INDEX {table}_idx ON {table} USING bitbm25 (body) WITH (score_stop_words = '{', '.join(STOP)}')")
    return docs


def run_scores(con, seed: int, rows: int = 1500, cases: int = 60):
    docs = load(con, "sc_policy", seed, rows)
    rng = random.Random(seed + 1)
    for _ in range(cases):
        check(con, "sc_policy", docs, _case(rng))
    con.execute("DROP TABLE sc_policy")


def run(dsn: str, seeds):
    with psycopg.connect(dsn, autocommit=True) as con:
        for seed in seeds:
            run_scores(con, seed)
