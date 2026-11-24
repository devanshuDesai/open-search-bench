"""Exports a prepared corpus for the Rust lab tool: one normalized doc per line, plus a query file.

    uv run python lab/export.py msmarco-5000000 5000000
    uv run python lab/export.py paradedb-wikipedia 2000000

Writes data/lab/<dataset>.txt (first N docs) and data/lab/<dataset>.queries.tsv with lines `kind<TAB>terms`:
  or / and / phrase   the dataset's own query set (bench prepare)
  span                2-15 consecutive tokens sampled from the first 200k docs, stopwords included, as in
                      PlanetScale's TIN benchmark; the lab runs each as OR, AND and phrase.
Any prefix of the corpus file is a valid smaller corpus, which is what the scaling runs use.
"""

import json
import pathlib
import random
import sys

import pyarrow.parquet as pq

SPAN_DOCS, SPANS = 200_000, 300

ds, limit = sys.argv[1], int(sys.argv[2])
out = pathlib.Path("data/lab")
out.mkdir(parents=True, exist_ok=True)
rng = random.Random(0)
spans, n = [], 0
with open(out / f"{ds}.txt", "w") as f:
    for batch in pq.ParquetFile(f"data/{ds}/corpus.parquet").iter_batches(batch_size=50_000, columns=["body"]):
        for d in batch.column(0).to_pylist()[: limit - n]:
            f.write(d + "\n")
            if n < SPAN_DOCS and rng.random() < 0.02:
                toks, m = d.split(), rng.randint(2, 15)
                if len(toks) >= m:
                    s = rng.randrange(len(toks) - m + 1)
                    spans.append(toks[s : s + m])
            n += 1
        if n == limit:
            break
with open(out / f"{ds}.queries.tsv", "w") as f:
    for line in open(f"data/{ds}/queries.jsonl"):
        q = json.loads(line)
        if q["terms"]:
            f.write(f"{q['kind']}\t{' '.join(q['terms'])}\n")
    for s in rng.sample(spans, min(SPANS, len(spans))):
        f.write(f"span\t{' '.join(s)}\n")
print(f"{ds}: {n:,} docs, {len(spans)} candidate spans")
