"""Exhaustive reference answers: exact BM25 top-k, exact match counts, exact phrase matches."""

import math
from collections import Counter, defaultdict

import numpy as np

K1, B = 1.2, 0.75  # Okapi defaults, also the default in Tantivy, Lucene and DuckDB
REL_TIE = 1e-6


def has_phrase(tokens: list[str], terms: list[str]) -> bool:
    n = len(terms)
    return any(tokens[i : i + n] == terms for i in range(len(tokens) - n + 1) if tokens[i] == terms[0])


class Oracle:
    def __init__(self, docs: list[str]):
        self.docs = docs
        self.n = len(docs)
        self.dl = np.array([len(d.split()) for d in docs], dtype=np.float64)
        self.avgdl = float(self.dl.mean())
        acc = defaultdict(lambda: ([], []))
        for i, d in enumerate(docs):
            for t, tf in Counter(d.split()).items():
                acc[t][0].append(i)
                acc[t][1].append(tf)
        self.postings = {t: (np.array(ids, np.int64), np.array(tfs, np.float64)) for t, (ids, tfs) in acc.items()}

    def df(self, t: str) -> int:
        return len(self.postings[t][0]) if t in self.postings else 0

    # Interface shared with SqlOracle, used by query generation.
    def vocab(self) -> tuple[list[str], np.ndarray]:
        terms = list(self.postings)
        return terms, np.array([self.df(t) for t in terms])

    def doc(self, i: int) -> str:
        return self.docs[i]

    def answer(self, terms: list[str], mode: str, k: int) -> tuple[list[int], list[int], int]:
        top, ok = self.topk(terms, mode, k)
        return top, ok, len(self.matches(terms, mode))

    def idf(self, t: str) -> float:
        df = self.df(t)
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))  # Lucene/Tantivy form, never negative

    def matches(self, terms: list[str], mode: str) -> np.ndarray:
        empty = np.empty(0, np.int64)
        sets = [self.postings[t][0] if t in self.postings else empty for t in terms]
        combine = np.intersect1d if mode == "and" else np.union1d
        out = sets[0]
        for s in sets[1:]:
            out = combine(out, s)
        return out

    def phrase_matches(self, terms: list[str], limit: int | None = None) -> np.ndarray:
        cand = self.matches(terms, "and")
        return np.array([d for d in cand if has_phrase(self.docs[d].split(), terms)], np.int64)

    def scores(self, terms: list[str]) -> np.ndarray:
        s = np.zeros(self.n)
        for t in terms:
            if t in self.postings:
                ids, tf = self.postings[t]
                s[ids] += self.idf(t) * tf * (K1 + 1) / (tf + K1 * (1 - B + B * self.dl[ids] / self.avgdl))
        return s

    def topk(self, terms: list[str], mode: str, k: int = 10) -> tuple[list[int], list[int]]:
        """Returns (exact top-k, every doc that may legitimately appear in a top-k because of score ties)."""
        m = self.matches(terms, mode)
        if len(m) == 0:
            return [], []
        ms = self.scores(terms)[m]
        order = np.argsort(-ms, kind="stable")
        kth = ms[order[min(k, len(m)) - 1]]
        return m[order[:k]].tolist(), m[ms >= kth * (1 - REL_TIE)].tolist()
