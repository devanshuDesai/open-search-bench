"""Query sets with ground truth, generated once per dataset so every engine runs identical queries."""

import numpy as np

from .oracle import Oracle

# Share of query terms drawn from each document-frequency band. "dense" (>10% of docs) is included
# on purpose: it is where approximate engines (e.g. TIN's default dense-term elision) lose accuracy.
BANDS = {"rare": (2, 0.001), "medium": (0.001, 0.01), "common": (0.01, 0.1), "dense": (0.1, 1.01)}
WEIGHTS = {"rare": 0.3, "medium": 0.35, "common": 0.25, "dense": 0.1}
MAX_PHRASE_MATCHES = 20_000  # keeps the query file small; phrases matching more docs are resampled


def generate(o: Oracle, n: int, seed: int = 0, k: int = 10) -> list[dict]:
    rng = np.random.default_rng(seed)
    terms = list(o.postings)
    df = np.array([o.df(t) for t in terms])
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
        return o.docs[rng.integers(o.n)].split()

    qs = []
    for kind in ("or", "and", "phrase"):
        made = tries = 0
        while made < n and tries < n * 50:
            tries += 1
            if kind == "or":  # 2-5 terms across frequency bands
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
                hits = o.phrase_matches(t)
                if len(hits) > MAX_PHRASE_MATCHES:
                    continue
                q = {"kind": kind, "terms": t, "count": len(hits), "acceptable": hits.tolist()}
            else:
                top, ok = o.topk(t, kind, k)
                q = {"kind": kind, "terms": t, "count": len(o.matches(t, kind)), "top": top, "acceptable": ok}
            q["id"] = f"{kind}-{made}"
            qs.append(q)
            made += 1
    return qs
