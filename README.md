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

Real data:

- `uv run bench prepare stackexchange:cooking.stackexchange.com` downloads that site's dump from
  archive.org (the same corpus family PlanetScale and ParadeDB benchmarked on).
- `uv run bench prepare msmarco --docs 5000000` downloads MS MARCO passages (~1 GB) and uses the first
  N passages. OR queries are the real MS MARCO dev queries; AND and phrase queries are generated.
- `uv run bench prepare paradedb:wikipedia` uses the 5M-document Wikipedia corpus and the 302 query texts
  from ParadeDB's own [benchmarker](https://github.com/paradedb/benchmarker) (~2.7 GB download). Every
  text runs as OR, AND and phrase, as in their benchmark; ParadeDB is indexed with their settings.

Each run writes one JSON line per (engine, workload) to `results/` and prints a Markdown summary.
`--clients N` (or a list such as `1,8`) runs each workload from N threads (only engines that release the GIL gain from it).

## Engines

| engine | what it is | top-10 BM25 | AND | phrase | count |
|---|---|---|---|---|---|
| `tantivy` | Tantivy via tantivy-py, in-process. The library inside ParadeDB. Its top-k scores every match: see below. | yes | yes | yes | yes |
| `tantivy-ram` | Same, with a RAM directory instead of memory-mapped files | yes | yes | yes | yes |
| `null` | No-op: the floor set by the harness and the Python call itself | | | | |
| `duckdb` | DuckDB core `fts` extension (`match_bm25`) | yes | yes | no | via scan |
| `lance` | LanceDB native inverted index | yes | yes | yes | fetches all matches (no count API) |
| `paradedb` | Postgres + `pg_search` `bm25` index, `|||` / `&&&` / `###` operators | yes | yes | yes | yes |
| `gin` | Postgres built-in `tsvector` + GIN | ranks with `ts_rank_cd`, not BM25 | yes | yes | yes |
| `bitbm25` | Experimental exact-BM25 kernel, separate repo, installed with `uv pip install ../bitbm25`. Memory-mapped. | yes | yes | yes | yes |

Planned: ClickHouse text index (filter and count only, it does not rank), pg_textsearch.

**Tantivy through Python measures the wrong thing for top-k.** tantivy-py wraps every search in a
`MultiCollector`, which scores every match, so Tantivy's block-max WAND never runs. For Tantivy's
real top-k speed use `baselines/tantivy-native` (Rust, `TopDocs` and `Count` collectors, the same
queries and output table as the kernel's lab tool, below).

## Lab: two engines, instruction counts, query by query

The harness measures engines through their Python bindings, with correctness against the oracle.
For kernel work, two Rust tools read the same exported corpus and query file and print the same
table: queries per second, mean and percentile latency (each query's best of several passes), and
instructions and cycles per query, which repeat to a few parts in 100,000 on a busy laptop where
wall time moves by a factor of two. `DUMP=<file>` writes each query's time, for comparing engines
query by query.

```bash
uv run python lab/export.py paradedb-wikipedia 2000000     # data/lab/<dataset>.txt and .queries.tsv
../bitbm25/target/release/examples/lab build data/lab/paradedb-wikipedia.txt 1000000 indexes/lab/wiki-1m.idx
../bitbm25/target/release/examples/lab bench indexes/lab/wiki-1m.idx data/lab/paradedb-wikipedia.queries.tsv 5
baselines/tantivy-native/target/release/tantivy-lab build data/lab/paradedb-wikipedia.txt 1000000 indexes/tantivy-native/wiki-1m
baselines/tantivy-native/target/release/tantivy-lab bench indexes/tantivy-native/wiki-1m data/lab/paradedb-wikipedia.queries.tsv 5
```

The query file holds the dataset's own `or`, `and` and `phrase` texts plus `span` lines: 2-15
consecutive words sampled from documents, stopwords included, as in PlanetScale's TIN benchmark,
each run as OR, AND and phrase. `bench prepare subset:<dataset> --docs N` makes a smaller dataset
with ground truth from the first N documents of a prepared one.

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
  query from the client. Correctness is checked after the clock stops. Postgres numbers include the
  round trip into the container. Index build time excludes data loading, except that corpora over 1M
  docs are streamed from Parquet while indexing (so the corpus never sits in memory next to the index).

## Current limits

- No update-under-load or memory measurements yet. Workloads of 100 queries finish in well under a
  second for fast engines, so expect run-to-run noise; use larger query sets for decisions.
- Development runs happen on a laptop with Postgres in a Docker VM. Numbers worth publishing should
  come from a dedicated Linux machine with engines pinned to the same cores and memory.
- The oracle is plain Python/NumPy and holds postings in memory, which is fine up to a few million docs.
