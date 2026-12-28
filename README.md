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

docker compose up -d --build                            # Postgres with pg_search (ParadeDB) and pg_bitbm25
uv run bench run synthetic-50000 --engines paradedb,gin,bitbm25-pg
```

Real data:

- `uv run bench prepare stackexchange:cooking.stackexchange.com` downloads that site's dump from
  archive.org (the same corpus family PlanetScale and ParadeDB benchmarked on).
- `uv run bench prepare msmarco --docs 5000000` downloads MS MARCO passages (~1 GB) and uses the first
  N passages. OR queries are the real MS MARCO dev queries; AND and phrase queries are generated.
- `uv run bench prepare paradedb:wikipedia` uses the 5M-document Wikipedia corpus and the 302 query texts
  from ParadeDB's own [benchmarker](https://github.com/paradedb/benchmarker) (~2.7 GB download). Every
  text runs as OR, AND and phrase, as in their benchmark; ParadeDB is indexed with their settings.

Each run writes one JSON line per (engine, workload) to `results/` and prints a Markdown summary.
A workload that loses any query to an error (a timeout, an engine error) is marked failed, and the run
exits non-zero: its numbers measured a different workload.
`--clients N` (or a list such as `1,8`) runs each workload from N threads (only engines that release the GIL gain from it).
`--churn F` (Postgres engines) updates a fraction F of rows in place after the build, then runs `VACUUM ANALYZE` and a checkpoint, and measures the index as it is after that: the state a table under updates lives in, rather than a freshly built index. The time it took and the index size after it are reported as a `churn` step.

## Engines

| engine | what it is | top-10 BM25 | AND | phrase | count |
|---|---|---|---|---|---|
| `tantivy` | Tantivy via tantivy-py, in-process. The library inside ParadeDB. | yes | yes | yes | yes |
| `tantivy-ram` | Same, with a RAM directory instead of memory-mapped files | yes | yes | yes | yes |
| `null` | No-op: the floor set by the harness and the Python call itself | | | | |
| `duckdb` | DuckDB core `fts` extension (`match_bm25`) | yes | yes | no | via scan |
| `lance` | LanceDB native inverted index | yes | yes | yes | fetches all matches (no count API) |
| `paradedb` | Postgres + `pg_search` `bm25` index, `|||` / `&&&` / `###` operators | yes | yes | yes | yes |
| `gin` | Postgres built-in `tsvector` + GIN | ranks with `ts_rank_cd`, not BM25 | yes | yes | yes |
| `bitbm25-pg` | Postgres + `pg_bitbm25`, the bitbm25 engine as an index access method (`==>` with TIN query text), built into the same ParadeDB image from a checkout at `$BITBM25_DIR` (default `../bitbm25-pg`). Size is index pages plus its cache files. | yes | yes | no | yes |
| `bitbm25-pg-positions` | The same with `positions = true`: a larger index that also answers phrases. | yes | yes | yes | yes |
| `bitbm25` | Experimental kernel, separate repo, installed with `uv pip install ../bitbm25`. In-memory. | yes | yes | no | yes |

Planned: ClickHouse text index (filter and count only, it does not rank), pg_textsearch, and the
experimental index this benchmark exists to evaluate.

## Methodology

- **Same tokens everywhere.** Text is normalized once at load time: lowercase, accents stripped, only
  `[a-z0-9]` words, tokens of 40+ characters dropped. Every engine is configured with no stemming and
  no stop words, so all engines and the oracle agree on what a term is.
- **Exact reference.** `bench/oracle.py` computes exhaustive BM25 (k1=1.2, b=0.75, Lucene's
  non-negative IDF), exact match sets and exact phrase matches. Corpora over 1M docs use
  `bench/oracle_sql.py`, an independent DuckDB implementation of the same math; a test checks that the
  two agree. Ground truth is stored with the queries.
- **Correctness column.** For top-10 workloads: the share of expected results returned, where any doc
  tied with the 10th score counts as expected. For counts: 1 if the count is exact. Engines that
  approximate BM25 (for example by quantizing document lengths) show up below 1.000 here.
- **Workloads.** `or`: 2-5 terms drawn across document-frequency bands, including terms in more than
  10% of docs on purpose. `and`: 2-3 terms that co-occur in a real document. `phrase`: 2-3 consecutive
  tokens from a real document. Each runs as `top10` and as `count`.
- **Timing.** One untimed warm-up pass, then throughput = queries / wall-clock time; latency is per
  query from the client. Postgres numbers include the round trip into the container. Index build time
  excludes data loading, except that corpora over 1M docs are streamed from Parquet while indexing (so the corpus never sits in memory next to the index).

## Vector search

The same method, pointed at embeddings: [`proven`](https://github.com/devanshuDesai/proven) is a
nearest-neighbour kernel whose results come with bounds, and
[`pg_proven`](https://github.com/devanshuDesai/pg_proven) hosts it in Postgres as an index for
pgvector columns that returns exactly what a sequential scan would. Both live in their own
repositories; `lab/vec/` here prepares the datasets (exact ground truth first) and runs them
against pgvector HNSW and IVFFlat, VectorChord, pg_pinecone, pg_vectorsearch, pgvectorscale and the
sequential scan in one Postgres. What was measured, and what it does worse, is in
[`research/vec/REPORT.md`](research/vec/REPORT.md); `lab/vec/cloud/` sets the whole benchmark up on
another machine.

## Current limits

- No update-under-load or memory measurements yet. Workloads of 100 queries finish in well under a
  second for fast engines, so expect run-to-run noise; use larger query sets for decisions.
- Development runs happen on a laptop with Postgres in a Docker VM. Numbers worth publishing should
  come from a dedicated Linux machine with engines pinned to the same cores and memory.
- The oracle is plain Python/NumPy and holds postings in memory, which is fine up to a few million docs.
