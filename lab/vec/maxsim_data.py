"""A synthetic late-interaction (ColBERT-style) corpus for MaxSim tests, made from GloVe word vectors.

Hugging Face is not reachable from this machine, so no real ColBERT index can be downloaded. This builds
one with the structure that makes MaxSim search hard: a few very frequent tokens (stopwords) that sit in
most documents, topic vocabularies that many documents share, and each token's vector moved towards its
document's topic and its own document (as contextual encoders do).

  word vectors: the first V GloVe vectors (200 d), projected on their top D principal axes, unit length
  topics:       K random words; a topic's vocabulary is the 300 words nearest it
  a document:   a topic (Zipf), 12 to 52 tokens: 30% from all words by Zipf rank, 70% from the topic's
                vocabulary; each token's vector = unit(word + 0.35 topic + 0.15 document + noise)
  a query:      QLEN tokens about one target document: half its own words, half its topic's, with fresh
                context noise (and its topic), unit length

Writes into data/vec/maxsim-<docs/1000>k/: tokens.f16 (N x D), offsets.i64 (docs + 1), queries.f32
(Q x QLEN x D), gt.i32 and gt.f64 (each query's top 100 documents by exact MaxSim of cosines, and the scores),
gt_dot.i32 and gt_dot.f64 (the same by dot products), meta.json.

Usage: python -I lab/vec/maxsim_data.py [docs] [queries] [qlen]
"""
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
DOCS = int(sys.argv[1]) if len(sys.argv) > 1 else 25_000
QUERIES = int(sys.argv[2]) if len(sys.argv) > 2 else 500
QLEN = int(sys.argv[3]) if len(sys.argv) > 3 else 32
V, D, K, TOPIC_WORDS, GT = 60_000, 128, 400, 300, 100
rng = np.random.default_rng(20261218)


def unit(x):
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12)


t0 = time.time()
glove = np.fromfile(ROOT / "data/vec/glove-1m/base.f32", dtype=np.float32, count=V * 200).reshape(V, 200)
glove = glove - glove.mean(axis=0)
_, _, vt = np.linalg.svd(glove[rng.choice(V, 20_000, replace=False)], full_matrices=False)
words = unit(glove @ vt[:D].T).astype(np.float32)
zipf = 1.0 / np.arange(1, V + 1) ** 1.1
zipf /= zipf.sum()
centers = words[rng.choice(V, K, replace=False)]
vocab = np.argsort(-(centers @ words.T), axis=1)[:, :TOPIC_WORDS]
topic_p = 1.0 / np.arange(1, K + 1) ** 0.6
topic_p /= topic_p.sum()


def context(word_ids, topic, doc_vec, noise):
    w = words[word_ids]
    v = w + 0.35 * centers[topic] + 0.15 * doc_vec + noise * rng.standard_normal(w.shape).astype(np.float32) / np.sqrt(D)
    return unit(v).astype(np.float32)


lengths = rng.integers(12, 53, DOCS)
offsets = np.zeros(DOCS + 1, dtype=np.int64)
offsets[1:] = np.cumsum(lengths)
tokens = np.empty((offsets[-1], D), dtype=np.float32)
doc_topic = rng.choice(K, DOCS, p=topic_p)
doc_vecs = unit(rng.standard_normal((DOCS, D)).astype(np.float32))
doc_words = []
for d in range(DOCS):
    n = lengths[d]
    common = rng.random(n) < 0.3
    ids = np.where(common, rng.choice(V, n, p=zipf), vocab[doc_topic[d], rng.integers(0, TOPIC_WORDS, n)])
    doc_words.append(ids)
    tokens[offsets[d]:offsets[d + 1]] = context(ids, doc_topic[d], doc_vecs[d], 0.4)
print(f"{DOCS} documents, {len(tokens)} token vectors ({time.time() - t0:.0f} s)", flush=True)

targets = rng.choice(DOCS, QUERIES, replace=False)
queries = np.empty((QUERIES, QLEN, D), dtype=np.float32)
for i, d in enumerate(targets):
    own = rng.choice(doc_words[d], QLEN // 2)
    topical = vocab[doc_topic[d], rng.integers(0, TOPIC_WORDS, QLEN - QLEN // 2)]
    queries[i] = context(np.concatenate([own, topical]), doc_topic[d], unit(rng.standard_normal(D).astype(np.float32)), 0.5)

# The vectors as the databases keep them (half precision), and exact MaxSim over all documents: the sum over
# query tokens of the largest similarity to a document token. By cosine (pg_calipers's <<=>>, Qdrant's Cosine
# multivectors) and by dot product (VectorChord's @#), which differ where half precision moved a norm off 1.
tokens = tokens.astype(np.float16).astype(np.float32)
queries = queries.astype(np.float16).astype(np.float32)
starts = offsets[:-1]


def truth(t, q):
    gi, gs = np.empty((QUERIES, GT), dtype=np.int32), np.empty((QUERIES, GT), dtype=np.float64)
    for i in range(QUERIES):
        best = np.maximum.reduceat(q[i] @ t.T, starts, axis=1)  # QLEN x DOCS
        score = best.astype(np.float64).sum(axis=0)
        top = np.argpartition(-score, GT)[:GT]
        top = top[np.lexsort((top, -score[top]))]
        gi[i], gs[i] = top, score[top]
    return gi, gs


gt_i, gt_s = truth(unit(tokens), unit(queries))
gt_dot_i, gt_dot_s = truth(tokens, queries)
print(f"ground truth for {QUERIES} queries ({time.time() - t0:.0f} s)", flush=True)

out = ROOT / f"data/vec/maxsim-{DOCS // 1000}k"
out.mkdir(parents=True, exist_ok=True)
tokens.astype(np.float16).tofile(out / "tokens.f16")
offsets.tofile(out / "offsets.i64")
queries.tofile(out / "queries.f32")
gt_i.tofile(out / "gt.i32")
gt_s.tofile(out / "gt.f64")
gt_dot_i.tofile(out / "gt_dot.i32")
gt_dot_s.tofile(out / "gt_dot.f64")
(out / "meta.json").write_text(json.dumps({"docs": DOCS, "tokens": int(len(tokens)), "d": D, "queries": QUERIES, "qlen": QLEN, "gt_k": GT,
                                           "made_by": "lab/vec/maxsim_data.py", "seed": 20261218, "glove_words": V, "topics": K}))
print(f"wrote {out} ({time.time() - t0:.0f} s)")
