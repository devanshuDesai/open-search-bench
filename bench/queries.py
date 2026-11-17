"""Query sets with ground truth, generated once per dataset so every engine runs identical queries.

Works with either oracle (oracle.Oracle in memory, oracle_sql.SqlOracle for large corpora).
"""

import numpy as np

# Share of query terms drawn from each document-frequency band. "dense" (>10% of docs) is included
# on purpose: it is where approximate engines (e.g. TIN's default dense-term elision) lose accuracy.
BANDS = {"rare": (2, 0.001), "medium": (0.001, 0.01), "common": (0.01, 0.1), "dense": (0.1, 1.01)}
WEIGHTS = {"rare": 0.3, "medium": 0.35, "common": 0.25, "dense": 0.1}
MAX_PHRASE_MATCHES = 20_000  # keeps the query file small; phrases matching more docs are resampled


def generate(o, n: int, seed: int = 0, k: int = 10, or_queries: list[list[str]] | None = None) -> list[dict]:
    """`n` queries per kind. If `or_queries` (e.g. real user queries) is given, OR queries are sampled from it."""
    rng = np.random.default_rng(seed)
    terms, df = o.vocab()
    pools = {}
    for band, (lo, hi) in BANDS.items():
        lo_n = lo if lo >= 1 else lo * o.n
        idx = np.flatnonzero((df >= lo_n) & (df < hi * o.n))
        if len(idx):
            pools[band] = [terms[i] for i in idx]
    names = list(pools)
    w = np.array([WEIGHTS[b] for b in names])
    w /= w.sum()

    def random_terms(m: int) -> list[str]:
        out: set[str] = set()
        while len(out) < m:
            pool = pools[names[rng.choice(len(names), p=w)]]
            out.add(pool[rng.integers(len(pool))])
        return sorted(out)

    def random_doc() -> list[str]:
        return o.doc(int(rng.integers(o.n))).split()

    real = list(rng.permutation(len(or_queries))) if or_queries else []
    qs = []
    for kind in ("or", "and", "phrase"):
        made = tries = 0
        while made < n and tries < n * 50:
            tries += 1
            if kind == "or" and or_queries:  # real queries, in random order
                if not real:
                    break
                t = or_queries[real.pop()]
            elif kind == "or":  # 2-5 terms across frequency bands
                t = random_terms(int(rng.integers(2, 6)))
            elif kind == "and":  # 2-3 distinct terms that co-occur in a real document
                uniq = sorted(set(random_doc()))
                m = int(rng.integers(2, 4))
                if len(uniq) < m:
                    continue
                t = sorted(rng.choice(uniq, m, replace=False).tolist())
            else:  # 2-3 consecutive tokens from a real document
                doc, m = random_doc(), int(rng.integers(2, 4))
                if len(doc) < m:
                    continue
                s = int(rng.integers(len(doc) - m + 1))
                t = doc[s : s + m]
            if kind == "phrase":
                hits = o.phrase_matches(t, MAX_PHRASE_MATCHES + 1)
                if len(hits) > MAX_PHRASE_MATCHES:
                    continue
                q = {"kind": kind, "terms": t, "count": len(hits), "acceptable": hits.tolist()}
            else:
                top, ok, count = o.answer(t, kind, k)
                if count == 0:
                    continue
                q = {"kind": kind, "terms": t, "count": count, "top": top, "acceptable": ok}
            q["id"] = f"{kind}-{made}"
            qs.append(q)
            made += 1
    return qs


def from_texts(o, texts: list[list[str]], k: int = 10) -> list[dict]:
    """Fixed query texts (e.g. another benchmark's), each run as OR, AND and phrase. Zero-match queries are
    kept: they are part of that benchmark. Phrases with too many matches store no match list; the runner
    verifies returned docs against the corpus instead."""
    qs = []
    for kind in ("or", "and", "phrase"):
        for i, text in enumerate(texts):
            if kind == "phrase":
                hits = o.phrase_matches(text)
                ok = hits.tolist() if len(hits) <= MAX_PHRASE_MATCHES else None
                q = {"kind": kind, "terms": text, "count": len(hits), "acceptable": ok}
            else:
                t = list(dict.fromkeys(text))
                top, ok, count = o.answer(t, kind, k)
                q = {"kind": kind, "terms": t, "count": count, "top": top, "acceptable": ok}
            q["id"] = f"{kind}-{i}"
            qs.append(q)
    return qs
