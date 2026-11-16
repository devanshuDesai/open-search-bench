# open-search-bench

A vendor-neutral, reproducible benchmark for full-text search engines, starting with BM25 search in
Postgres and embedded/analytical engines.

Most published search benchmarks are run by a vendor against its competitors. This one aims to be
boring and checkable: every engine indexes the same text, runs the same queries, and is scored
against an exhaustive reference implementation, so speed is never reported without correctness.

## Quickstart

```bash
uv sync
uv run bench prepare synthetic --docs 50000            # corpus + queries + exact ground truth
uv run bench run synthetic-50000                        # tantivy, duckdb, lance (in-process)

docker compose up -d                                    # Postgres with pg_search (ParadeDB)
uv run bench run synthetic-50000 --engines paradedb,gin
```

Real data: `uv run bench prepare stackexchange:cooking.stackexchange.com` downloads that site's dump
from archive.org (the same corpus family PlanetScale and ParadeDB benchmarked on). Each run writes one
JSON line per (engine, workload) to `results/` and prints a Markdown summary.

## Engines

| engine | what it is | top-10 BM25 | AND | phrase | count |
|---|---|---|---|---|---|
| `tantivy` | Tantivy via tantivy-py, in-process. The library inside ParadeDB. | yes | yes | yes | yes |
| `duckdb` | DuckDB core `fts` extension (`match_bm25`) | yes | yes | no | via scan |
| `lance` | LanceDB native inverted index | yes | yes | yes | fetches all matches (no count API) |
| `paradedb` | Postgres + `pg_search` `bm25` index, `|||` / `&&&` / `###` operators | yes | yes | yes | yes |
| `gin` | Postgres built-in `tsvector` + GIN | ranks with `ts_rank_cd`, not BM25 | yes | yes | yes |
| `bitbm25` | Experimental kernel, separate repo, installed with `uv pip install ../bitbm25`. In-memory. | yes | yes | no | yes |

Planned: ClickHouse text index (filter and count only, it does not rank), pg_textsearch, and the
experimental index this benchmark exists to evaluate.

## Methodology

- **Same tokens everywhere.** Text is normalized once at load time: lowercase, accents stripped, only
  `[a-z0-9]` words, tokens of 40+ characters dropped. Every engine is configured with no stemming and
  no stop words, so all engines and the oracle agree on what a term is.
- **Exact reference.** `bench/oracle.py` computes exhaustive BM25 (k1=1.2, b=0.75, Lucene's
  non-negative IDF), exact match sets and exact phrase matches. Ground truth is stored with the queries.
- **Correctness column.** For top-10 workloads: the share of expected results returned, where any doc
  tied with the 10th score counts as expected. For counts: 1 if the count is exact. Engines that
  approximate BM25 (for example by quantizing document lengths) show up below 1.000 here.
- **Workloads.** `or`: 2-5 terms drawn across document-frequency bands, including terms in more than
  10% of docs on purpose. `and`: 2-3 terms that co-occur in a real document. `phrase`: 2-3 consecutive
  tokens from a real document. Each runs as `top10` and as `count`.
- **Timing.** Single client, after one untimed warm-up pass, wall-clock per query from the client.
  Postgres numbers include the round trip into the container. Index build time excludes data loading.

## Current limits

- Single-client only; no concurrency, update-under-load, or memory measurements yet.
- Development runs happen on a laptop with Postgres in a Docker VM. Numbers worth publishing should
  come from a dedicated Linux machine with engines pinned to the same cores and memory.
- The oracle is plain Python/NumPy and holds postings in memory, which is fine up to a few million docs.
