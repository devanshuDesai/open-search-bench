# Vector-search research program

The loop that produced the BM25 kernel, pointed at embeddings. Modelled on Karpathy's autoresearch:
a fixed evaluation, one thing changed per experiment, every result logged, keep or discard.

## Fixed (experiments never edit these)

- `lab/vec/prepare.py`: datasets and exact ground truth (float64-rescored, ties to the lower id).
- Datasets (`data/vec/`): `cohere-1m` (768d, cosine, VectorDBBench's Cohere 1M) and its `cohere-100k`
  prefix; `openai-500k` (1536d, cosine, VectorDBBench's OpenAI 500K); `sift-1m` (128d, L2) as a
  non-embedding sanity check. Queries are each dataset's own 1,000 test queries.
- The scoreboard: recall@10 against that ground truth, and cost.

## What counts as cost

The machine is a shared laptop (load 4-80), so wall time alone decides nothing.
1. Algorithmic counters first: vectors touched per level, bytes of index read, exact distance
   evaluations, heap rows fetched. These are deterministic.
2. Instructions retired per query for compiled kernels (`/usr/bin/time -l`), then wall time as a
   secondary check, best of several runs.
3. In Postgres: single-client latency and QPS at recall@10 of 0.95, 0.99 and 1.000 (exact), index
   build time, index size.

## Rules

- One hypothesis per experiment, written down before the run. Each run appends rows to
  `research/vec/results/log.tsv`; the verdict (keep / discard, and why) goes in `results/JOURNAL.md`.
- Speed is never reported without recall. "Exact" means identical to the ground truth, checked.
- A bound is only called deterministic if it holds under the rounding the code actually performs;
  each such bound gets a test that tries to break it.
- Baselines are run by us, with their own best settings, on the same machine and data. Numbers we
  did not measure are quoted with their source and labelled as such.
- Critics get the last word: before claiming anything is new or better, an independent review
  looks for prior art and for unfair comparisons, and its findings go in `research/vec/critics/`.

## Round 2: the hill

The first round followed one line. The second is a hill climb in the sense of Anthropic's
"Automating eval design and hillclimbing" (2026-09-28) and Karpathy's autoresearch: a fixed
scorer, one change per experiment, keep or discard, a held-out split, many scouts.

- **The scorer** is `lab/vec/hill.py`. An idea is a module in `lab/vec/ideas/` that says, stage by
  stage, what it reads per row and what lower bound on each row's distance that proves. The score
  is byte-equivalents read per row to answer an exact top-10 query on `cohere-100k`, with a heap
  fetch charged for every row the idea cannot decide. It has no noise: the same idea scores the
  same. The index as built (`ideas/baseline.py`) scores 181.78.
- **It cannot be gamed by a wrong bound:** every bound is checked against the true distance and one
  violation voids the run.
- **Train and test.** Scouts climb on the even-numbered queries. A change is kept only if the
  odd-numbered queries agree, and then only if `openai-500k` (another model, twice the dimensions)
  agrees too. Nothing built at index time may look at test queries.
- **The proxy has to earn its keep.** Byte-equivalents were priced from the kernel's measured times
  (int8 1.0 a byte, packed nibbles 1.4, floats 1.5, bits 2.0, a heap fetch 200,000). An idea that
  wins on the hill is rebuilt in the compiled kernel and timed before it counts.
- **Approximate search** has its own count: rows scanned at a mean recall, thresholds set on train
  queries and scored on test (`lab/vec/e03_stopping.py` is the first such experiment).
- Every run appends to `results/log.tsv` (`hill` rows); verdicts go in the journal, including the
  ideas that did nothing.
