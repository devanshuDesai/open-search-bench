# ParadeDB pg_search and the other Postgres BM25 engines: teardown and what to take from it

Research date: 2026-11-20. Scope: ParadeDB pg_search (Tantivy inside Postgres), Tiger Data pg_textsearch,
VectorChord-bm25 / vchord_bm25, RUM, built-in GIN/tsvector, plus the ParadeDB <-> PlanetScale TIN exchange.

Confidence tags: **[V]** verified (I read the primary source / code and it says this), **[L]** likely
(secondary source or strong inference), **[U]** unverified (from memory or not found). Local code paths are
absolute. ParadeDB tree is at commit `383176d` (2026-11-17, workspace version 0.26.0); the Tantivy tree is
ParadeDB's fork (`github.com/paradedb/tantivy`, commit `bac3b26`, 2026-11-17), not upstream Tantivy.

---

## Summary

- The public scoreboard moved three times in four weeks. Latest state (PlanetScale, 2026-10-08, 150M Stack
  Exchange docs, i7i, 8 vCPU / 64 GB): top-10 QPS TIN / TIN_FULL (exact) / ParadeDB 0.26.0 = conjunction
  842 / 501 / 169, disjunction 236 / 85 / 65, phrase 514 / 386 / 166, mixed 413 / 180 / 98. **The bar an exact
  engine has to clear is TIN_FULL, and the bar for the headline is TIN's approximate default.**
- TIN's default is not BM25: it drops every term with df > 10% from scoring. ParadeDB measured that 47.8% of
  benchmark queries (88.2% of disjunctions) then return at least one non-top-10 document.
- ParadeDB is not exact either: 1-byte quantized lengths, and its block-max bound is by its own code comment
  unsafe when an index has more than one segment (which is always, by default).
- ParadeDB closed most of the gap with four cheap, transferable changes: a per-posting copy of the norm byte
  (locality), a MAXSCORE path, ctid-sorted segments with a heap-block -> DocId map plus visibility-map proofs,
  and dense-term bitmaps for counts. Costs: +9% to +29% index size, reindex required.
- Structural weaknesses we can exploit: per-query re-indexing of the write buffer (QPS 17 -> 2.2 under 1000
  updates/s), full-page-image WAL of every segment page, renumbering merges, expanding-window re-query instead
  of a resumable cursor, approximate scoring, no physical replicas in the community build (ParadeDB), text-only
  index with B-tree filters (TIN, 10-22x slower on filtered / time-sorted queries), no positions
  (pg_textsearch, vchord_bm25), one sealed segment rewritten on every merge (vchord_bm25).
- Our own exposed flank, by the same public numbers: index size. We are at 440 B/doc on MS MARCO without
  positions; pg_textsearch is at 123-137 B/doc without positions and ParadeDB at 166-170 B/doc with them. At
  our current 440-668 B/doc, 150M docs project to 66-100 GB (my arithmetic; Stack Exchange density not
  measured), against the 64 GB container and 24 GB shared_buffers of the public benchmark.

---

## Findings

### F1. Published performance numbers (the scoreboard)

All numbers are vendor-published. None were reproduced here.

**F1.1 TIN launch post, 2026-09-16** [V] https://planetscale.com/blog/introducing-tin
Stack Exchange export, 85 GB, 150M docs; 3,762 synthetic queries (substrings of 2-15 terms sampled from the
corpus, each run as conjunction, disjunction, phrase); AWS i7i.8xlarge, Postgres 18.6 in a container limited
to 8 vCPU / 32 GB, shared_buffers 24 GB, maintenance_work_mem 24 GB, max_parallel_workers 8; TIN v1.0.2 vs
ParadeDB v0.25.2, pg_textsearch v1.4.0, GIN.

| Build | Total time | Index size | RAM needed |
|---|---|---|---|
| TIN | 8m10s | 50.7 GB | 32 GB |
| ParadeDB | 19m20s | 52.1 GB | 64 GB |
| pg_textsearch | 26m49s | 41.5 GB | 128 GB |
| GIN | 2h09m04s | 28.0 GB | 64 GB |

| Workload (top-10 unless noted) | Engine | QPS | p99 | MB/query | Updates in 10 min |
|---|---|---|---|---|---|
| mixed, read-only | TIN | 199 | 256 ms | 65 | |
| mixed, with 1000 UPDATE/s target | TIN | 172 | 284 ms | 88 | 271,398 |
| mixed, read-only | ParadeDB | 7.9 | 6,765 ms | 582 | |
| mixed, with updates | ParadeDB | 6.0 | 7,990 ms | 591 | 193,487 |
| conj+phrase | TIN / ParadeDB / GIN | 242 / 24 / 0.4 | 212 ms / 1,279 ms / 288 s | 73 / 668 / 595 | |
| disjunction, read-only | TIN / ParadeDB / pg_textsearch | 148 / 17 / 3.5 | 324 ms / 2,385 ms / 8,646 ms | 48 / 303 / 11,639 | |
| disjunction, with updates | TIN / ParadeDB / pg_textsearch | 125 / 2.2 / 3.5 | 354 ms / 12,634 ms / 8,409 ms | 77 / 394 / 11,656 | 270,279 / 185,584 / 735 |
| COUNT(*) mixed | TIN / ParadeDB | 179 / 10 | 438 ms / 2,704 ms | 97 / 544 | |
| COUNT(*) disjunction, Wikipedia 8.0 GB (fits in RAM) | TIN / ParadeDB / GIN | 10,260 / 291 / 1.4 | 2 ms / 95 ms / 30 s | 1.7 / 22 / 2.5 | |

TIN's own explanation of why it is fast [V, same URL]: postings are Postgres ctids, stored as two-level
bitmaps (256-bit page-level bitmaps, per-page offset bitmaps of up to 291 bits); "high-frequency terms
approach 1 bit per posting, medium-frequency terms settle around 7 bits per posting, and rare-frequency
terms can approach 25 bits per posting"; terms occurring once are not bitmaps at all; AND/OR on AVX2/AVX-512
registers; COUNT of a disjunction is the sum of exact posting counts when the page-level bitmaps are
disjoint; page-level bitmaps are ANDed with the visibility map; a per-segment liveness bitmap is cleared
by VACUUM; merges "transfer ownership of bitmaps stored on disk" without renumbering.

**F1.2 ParadeDB reply, part I, 2026-10-01** [V] https://www.paradedb.com/blog/opening-a-closed-tin
ParadeDB 0.26.0-rc.2 vs TIN run on PlanetScale's cloud (8 CPU / 32 GB / NVMe); TIN forced to exact scoring
(`dense_ratio=2`) in the headline.

| StackExchange top-10, 150M, 8 clients | ParadeDB QPS | TIN (exact) QPS | ParadeDB p99 | TIN p99 |
|---|---|---|---|---|
| mixed | 81.9 | 33 | 465.6 ms | 2,271.6 ms |
| conjunction | 133.3 | 121.2 | 280 ms | 574.6 ms |
| disjunction | 49 | 14.1 | 595.4 ms | 3,157.1 ms |
| phrase | 115.3 | 117.4 | 369.3 ms | 690.3 ms |

Same post, mixed workload under different scoring settings: ParadeDB 81.9; ParadeDB with stopwords 161.9;
TIN `dense_ratio=2` 35.5; TIN default `dense_ratio=0.1` 114.4.

Hacker News 28.7M docs, 8 clients (ParadeDB / TIN QPS): top-10 1 term 4939 / 1143; 2-term AND 2197 / 716;
2-term OR 927 / 667; 10-term AND 2208 / 665; 10-term OR 345 / 146; top-100 1 term 3181 / 547; top-100
10-term OR 289 / 104.

Accuracy of TIN's default elision, measured by ParadeDB against TIN's own exact mode [V]: 47.8% of queries
return at least one result outside the true top 10 (conjunction 39.9%, disjunction 88.2%, phrase 13.8%);
6.4% return none of the true top 10.

**F1.3 TIN v1.0.6, 2026-10-08** [V] https://planetscale.com/blog/tin-v106
Same corpus, 1,254 query texts x 3 interpretations, containers now 8 vCPU / 64 GB with CPU pinning,
shared_buffers 24 GB ("the index is about twice the size of the shared buffers"), ParadeDB 0.26.0 final with
`|||`, `&&&`, `###`.

| Top-10 QPS / p99 / MB per query | x86-64 i7i (5th gen Xeon) | ARM64 i8g (Graviton4) |
|---|---|---|
| conjunction TIN | 842 / 57 ms / 21 | 594 / 94 ms / 21 |
| conjunction TIN_FULL | 501 / 117 ms / 34 | 336 / 195 ms / 34 |
| conjunction ParadeDB | 169 / 253 ms / 44 | 142 / 278 ms / 43 |
| disjunction TIN | 236 / 132 ms / 31 | 143 / 243 ms / 31 |
| disjunction TIN_FULL | 85 / 331 ms / 106 | 58 / 548 ms / 106 |
| disjunction ParadeDB | 65 / 532 ms / 128 | 45 / 684 ms / 126 |
| phrase TIN | 514 / 120 ms / 28 | 381 / 202 ms / 28 |
| phrase TIN_FULL | 386 / 157 ms / 37 | 284 / 246 ms / 37 |
| phrase ParadeDB | 166 / 327 ms / 73 | 122 / 415 ms / 72 |
| mixed TIN | 413 / 119 ms / 27 | 265 / 218 ms / 27 |
| mixed TIN_FULL | 180 / 275 ms / 59 | 125 / 444 ms / 59 |
| mixed TIN v1.0.2 (default / full) | 110 / 36 | 135 / 44 |
| mixed ParadeDB | 98 / 442 ms / 81 | 79 / 548 ms / 80 |

Also [V, same URL]: ParadeDB 0.26.0's norm optimisation grew its index on this corpus from 52.1 GB to
67.3 GB (+29%) and needs a reindex; TIN's format did not change. PlanetScale attributes the x86 advantage to
AVX-512 width. TIN added stemming (rust_stemmers, 18 languages) in v1.0.4.

**F1.4 ParadeDB reply, part II, 2026-10-13** [V] https://www.paradedb.com/blog/opening-a-closed-tin-part-2
Wikipedia COUNT, 8 clients, server-side PL/pgSQL harness after pg_prewarm, ParadeDB `main` at `a637cbe` vs
TIN 1.0.4: mixed 5353 vs 2646 QPS; disjunction 6731 vs 5081; conjunction 7969 vs 4371; phrase 3251 vs 1436.
Hacker News 28.7M with non-text predicates (ParadeDB / TIN QPS): filtered COUNT (`score > 10`) 777 / 78;
filtered top-10 by BM25 820 / 71; top-10 most recent 378 / 17. TIN used separate B-trees on `score` and
`time`. ParadeDB index DDL used `pnorms=true`, `partition_by=ctid, target_segment_count=4`.

**F1.5 pg_textsearch** [V] https://www.tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres and
https://timescale.github.io/pg_textsearch/benchmarks/comparison.html (snapshot 2026-03-10, ParadeDB v0.21.6)

| | pg_textsearch | ParadeDB 0.21.6 |
|---|---|---|
| MS MARCO v1 8.8M: index size / build | 1,215 MB / 233.5 s | 1,503 MB / 140.1 s |
| MS MARCO v1: p50 1 / 2 / 3 / 4 / 8+ tokens | 0.70 / 1.53 / 3.00 / 4.52 / 26.32 ms | 18.84 / 18.40 / 24.74 / 26.71 / 44.87 ms |
| MS MARCO v2 138M: index size / build (15 vs 14 workers) | 17 GB / 17m37s | 23 GB / 8m55s |
| MS MARCO v2: p50 1 / 2 / 3 / 4 / 5 / 6 / 7 / 8+ tokens | 5.11 / 9.14 / 20.04 / 41.92 / 67.76 / 102.82 / 159.37 / 177.95 ms | 59.83 / 59.65 / 77.62 / 98.89 / 125.38 / 148.78 / 169.65 / 190.47 ms |
| MS MARCO v2: p95 6 / 8+ tokens | 262 / 405 ms | 202 / 311 ms |
| MS MARCO v2: pgbench, 16 clients | 91.4 TPS (blog: 198.7) | 19.4 TPS (blog: 22.8) |

c6i.4xlarge (Xeon 8375C, 8 cores / 16 threads, 123 GB RAM), shared_buffers 31 GB, warm cache, index fits in
memory. MS MARCO v2 has 17,373,764 unique terms. Derived: 123 B/doc (pg_textsearch, no positions) vs
166 B/doc (ParadeDB with positions) at 138M; 137 vs 170 B/doc at 8.8M.

**F1.6 ParadeDB vs Postgres FTS** [V] https://www.paradedb.com/compare/postgresql.md (pg_search 0.25.6, HN
28.7M, 4 pinned CPUs / 8 GB, through pgbouncer). One client: top-10 over `text`, 1 term 348 QPS (p50 2.8 ms),
10 terms 28 QPS (p50 30.9 ms); COUNT over `text` 27 QPS (p50 37.6 ms); terms facet 22 QPS; highlighting 307
QPS. GIN + `ts_rank` times out (>30 s) on 10-term top-10. https://www.paradedb.com/blog/optimizing-top-k.md:
100M-row logs table, filtered BM25 top-10 300 ms (8 workers) vs GIN 33 s.

**F1.7 Per-core normalisation and what it means for us** (derived, my arithmetic)

| Source | Workload | QPS at 8 vCPU | QPS per vCPU |
|---|---|---|---|
| TIN_FULL, 150M, x86 | disjunction top-10 | 85 | 10.6 |
| TIN default, 150M, x86 | disjunction top-10 | 236 | 29.5 |
| TIN_FULL / TIN, 150M, x86 | conjunction top-10 | 501 / 842 | 63 / 105 |
| TIN_FULL / TIN, 150M, x86 | phrase top-10 | 386 / 514 | 48 / 64 |
| ParadeDB, Wikipedia | COUNT disjunction | 6731 | 841 |
| TIN, Wikipedia (PlanetScale's own number) | COUNT disjunction | 10,260 | 1,283 |

Our kernel (project brief, M4, one thread, in-process, 4.64M Wikipedia, ParadeDB's 302 query texts): OR
top-10 1433 QPS, AND 1574, COUNT OR 4089. These are not comparable to the rows above: different corpus size
(32x smaller), different query set (PlanetScale's is 2-15-term substrings including stopword-only queries),
no Postgres, no MVCC, no buffer manager, and an Apple P-core.

### F2. ParadeDB pg_search, code-level

**F2.1 Storage in Postgres pages** [V]
`/Volumes/ExternalData/repos/_ext/paradedb/storage/src/postgres/storage/mod.rs` (layout comment),
`.../storage/block.rs`, https://www.paradedb.com/blog/block-storage-part-one
- Block 0 is a metapage holding block numbers of: merge-lock block, cleanup-lock block, schema block,
  settings block, segment-meta-entries block. Everything else is segment component data.
- Each Tantivy segment file (postings, positions, fast fields, fieldnorms, terms, store, delete, vectors,
  `.stats`, `.ctid_map`, posting norms, posting bitmaps: see `SegmentMetaEntryImmutable` in `block.rs`) is a
  linked list of 8 KB pages; page special space holds `next_blockno` and `xmax`. A header block holds a
  bit-packed list of all the file's block numbers so a byte offset maps to a block in O(1) (blog).
- Pages are not memory-mappable: Tantivy was changed to dereference byte ranges lazily and cache them
  (blog, "Challenge 2"). Reads go through 8192-byte buffered slices (`BufferedFileSlice`, e.g.
  `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/term_norms.rs`, `BUFFER_SIZE = 8192`).
- Segment visibility is MVCC: each segment meta entry carries `xmax`; a reader builds its segment list by
  snapshot rules (blog). Blocks can only be recycled through the FSM, never returned to the OS short of
  REINDEX (blog).

**F2.2 WAL and replication** [V] `.../storage/src/postgres/storage/xlog.rs`, `.../storage/custom_rmgr.rs`
- Existing pages are modified under `GenericXLogStart / RegisterBuffer / Finish`; **new pages are logged as
  full-page images** (`log_newpage_buffer(buffer, true)`). So every byte of every new segment, including
  every merge output, is written twice (page + WAL), before `wal_compression`.
- A custom resource manager (id 137, "pg_search") exists with a single record, `INIT_INDEX`, whose redo
  raises `replicas are not supported on community and require paradedb enterprise` when in standby mode.
  https://www.paradedb.com/llms.txt confirms: community = "single-node deployments (no read replicas)".
- Physical consistency on replicas needs every multi-page change to be atomic: the segment list is edited
  by copy-on-write and an atomic head swap; logical consistency needs `hot_standby_feedback`, because
  merges happen many times per minute and would otherwise delete segments a standby query still reads.
  [V] https://www.paradedb.com/blog/lsm-trees-in-postgres.md

**F2.3 Write path** [V] `.../index_write/src/postgres/insert.rs`, `.../index_read/src/index/directory/mvcc.rs`,
`.../storage/src/postgres/storage/block.rs` (`MutableSegmentEntry::{Add,Remove}(ctid)`),
`docs/operate/performance-tuning/writes.mdx`, https://www.paradedb.com/blog/increased-write-performance.md
- A **mutable segment is a list of ctids** in a page-backed linked list, default cap 1000 rows
  (`mutable_segment_rows`). `aminsert` only appends the ctid (`InsertModeMutable { ctids, row_limit }`); a
  statement that exceeds the cap switches to writing an immutable Tantivy segment directly.
- **Readers re-index it**: "A mutable segment is materialized from the heap on open" (`mvcc.rs`, comment at
  the `MutableSegmentBound` definitions and `fn` near line 1093, which builds a `RamDirectory` by fetching each
  ctid from the heap with the active snapshot and tokenizing it). The docs concede "the mutable data
  structure is slower to search" and "is read into memory, so higher values cause reads to consume more RAM".
- A background worker sweeps under-filled mutable segments every `paradedb.mutable_sweep_interval` = 1 s.
- Merging is size-tiered ("layers"): background layer sizes 100 KB, 1 MB, 10 MB, 100 MB, 1 GB, 10 GB
  (`DEFAULT_BACKGROUND_LAYER_SIZES` in `.../storage/src/postgres/options.rs`, docs), done by dynamic
  background workers; foreground layers are empty by default. Minimum merge count is 2
  (`.../index_write/src/index/merge_policy.rs`).
- Each writer needs at least 15 MB (`memory_budget_per_thread(15 * 1024 * 1024)`,
  `.../index_read/src/index/writer/index.rs`).
- Effect measured by PlanetScale (F1.1): disjunction QPS 17 -> 2.2 and p99 2.4 s -> 12.6 s once a client
  targets 1000 UPDATE/s. [L] The per-query re-indexing of up to 1000 x (number of open mutable segments) rows
  is the most plausible cause; ParadeDB has not published a profile.
- BM25 statistics include dead rows until VACUUM (`docs/reference/full-text/score.mdx`, "Score Refresh";
  `total_num_docs` sums `max_doc` over segments in
  `/Volumes/ExternalData/repos/_ext/tantivy/src/query/bm25.rs`). [V]

**F2.4 Deletes, VACUUM, visibility** [V] `.../index_write/src/postgres/delete.rs`,
`docs/operate/performance-tuning/reads.mdx`
- `ambulkdelete` freezes mutable segments, then for every live doc of every immutable segment reads the ctid
  fast field and asks Postgres's callback whether it is dead (`for doc_id in segment_reader.doc_ids_alive()`),
  writing a Tantivy delete bitset per segment. Cost is O(live docs in the index) per VACUUM.
- After deleting, VACUUM takes an exclusive "cleanup admission" lock that waits for all running scans, so
  that a scan that already read a dead ctid cannot see it become all-visible.
- Queries rely on the visibility map: aggregates skip MVCC checks for whole segments or bitmap windows whose
  heap blocks are all-visible; otherwise per-row ctid lookups and heap fetches. A single UPDATE clears the
  bit for its whole 8 KB page. The docs recommend autovacuum every 100,000 row updates and
  `vacuum_index_cleanup = on`, and emit a warning when >= 10,000 blocks and >= 50% of scanned blocks are not
  all-visible.
- Top-K is "iterative, expanding-window Sorted Access": the search is re-run with a larger K when visibility
  or post-filters discard results (`.../scan/src/scan/lazy_sort.rs` module comment and
  `compute_initial_window`; GUCs `limit_fetch_multiplier` 1.0, `topk_retry_scale_factor` 2,
  `max_topk_chunk_size` 100,000 in `.../common/src/gucs.rs`). It is not a resumable cursor.

**F2.5 DocId <-> ctid** [V] `.../index_read/src/index/ctid_map/mod.rs`,
https://www.paradedb.com/blog/opening-a-closed-tin-part-2, `docs/reference/indexing/partition-by.mdx`
- DocIds are dense u32 per segment. Since the TIN reply, segments are **sorted by ctid**
  (`sort_by_field == ctid`), so documents of one heap page have consecutive DocIds.
- `.ctid_map` is one nullable column: heap block number -> first DocId on that block
  (BlockwiseLinear codec, 512-value blocks, read lazily). Given dirty heap-block ranges it returns DocId
  ranges; only matches inside those ranges need a ctid lookup. ParadeDB's numbers: single-term COUNT after
  1000 updated rows went from >7,500 to <400 buffer accesses.
- `partition_by = ctid` gives each segment a disjoint heap-page range, so a whole segment can be proven
  all-visible from the visibility map: visibility-related page accesses 1,382 (81% of all) -> 30.
  Partitioning is a kd-tree over the listed columns, inspired by Spooky
  (https://www.vldb.org/pvldb/vol15/p3071-dayan.pdf). Boundaries are fixed at CREATE INDEX / REINDEX and
  "are not yet rebalanced as new data is inserted"; performance decays until REINDEX (docs). Beta.
- Default segment count target: `max(4, max_parallel_workers_per_gather) x max(1, partition columns)`
  (`docs/operate/performance-tuning/reads.mdx`). So a default ParadeDB index always has >= 4 segments.

**F2.6 Top-K pruning algorithms now in the fork** [V]
- Block-WAND union: `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_wand_union.rs`
  (pivot selection on term-level max scores, block-max refinement, "advance the scorer with the best max
  score").
- **Term-level max score is not a measured maximum**: `Bm25Weight::max_score()` returns
  `score(255, 2_013_265_944)`, i.e. about idf x (k1 + 1) (`.../src/query/bm25.rs`). WAND pivoting therefore
  uses the loosest possible term bound; all real pruning comes from block maxima.
- **MAXSCORE path** (`.../boolean_query/block_maxscore.rs`): chosen when
  `scorers.len() >= 3 && postings >= 256 && postings * 256 >= max_doc` (comment: "Benchmark cutoffs keep WAND
  for 1-2 terms or fewer than 256 postings. Require one posting per 256 doc IDs"). It takes each term's
  maximum over whole posting blocks covering an outer window of at least 8192 doc ids (`MIN_BOUND_WINDOW`,
  "Benchmarks favored 8192-doc windows to reduce bound setup work"), sorts terms by bound x 1/df, makes the
  longest prefix whose cumulative bound is <= threshold "weak", skips the window if every term is weak,
  accumulates the strong terms into a 4096-slot dense score array with a 64-word candidate bitmap, then
  adds weak terms in reverse order with early drops. A filter docset can skip windows via
  `is_empty_in_range`. Selectable by GUC (`DisjunctionPruning::Auto` default, `.../common/src/gucs.rs`).
  ParadeDB's claim: ~6x p50, ~8x p95 on a 10-term OR on HN.
- Block-WAND intersection for top-K AND (`.../boolean_query/block_wand_intersection.rs`): rarest term leads
  128-doc windows; a window is skipped if the sum of block maxima cannot beat the threshold; a candidate is
  dropped before seeking the other lists if leader score + other block maxima cannot beat it.
- Across parallel workers the BM25 threshold is shared through a lock-free atomic in shared memory
  (`.../index_read/src/postgres/shared_threshold.rs`).

**F2.7 The block-max bound is not safe across segments** [V]
- At indexing time, each full 128-doc block stores one (fieldnorm_id, term_freq) pair: the one maximising
  the tf factor **under that segment's own average field length**
  (`/Volumes/ExternalData/repos/_ext/tantivy/src/postings/serializer.rs`, `write_block`, `blockwand_params`;
  2 bytes, `write_blockwand_max` in `.../postings/skip.rs`; tf is clamped to 255).
- At query time the bound is the query-time BM25 weight (global average over all segments) applied to that
  stored pair. The doc comment on `TermScorer::block_max_score`
  (`.../src/query/term_query/term_scorer.rs`) says: "In some rare case, the result may not be exact. In this
  case a lower value is returned, (and may lead us to return a lesser document)... (The result is on the
  other hand guaranteed to be correct if there is only one segment)."
- It is a real effect, not just theory: with k1 = 1.2, b = 0.75, a block holding A = (dl 10, tf 1) and
  B = (dl 1000, tf 10) stores B if the segment average is 1000 (0.893 vs 0.764) but A wins if the query-time
  average is 10 (0.455 vs 0.100). [my arithmetic] How often it changes a top-10 in practice is unmeasured.
- The fork knows this: phrase pruning builds a corrected weight (`Bm25Weight::for_phrase_pruning`, "Uniform
  scaling preserves the index-time winner and bounds the query-time TF factor"); the term path does not.
- The last, partial block of a list (and every list with df < 128) has no stored maximum.
- Contrast: Lucene stores the Pareto set of competitive (tf, norm) pairs per block and per skip level, so
  bounds stay valid for any similarity [V, https://pmc.ncbi.nlm.nih.gov/articles/PMC7148045/]; pg_textsearch
  stores (max tf, min fieldnorm) per block, which is always safe but looser [V, Tiger Data blog];
  vchord_bm25 1.0 says its "WAND upper bounds adjust for avgdl drift" [V, vchord release notes]; ours is a
  ceiling of the build-time tf part, scaled by max(1, avgdl_now / avgdl_then) (project brief).

**F2.8 Length-norm quantisation** [V] `/Volumes/ExternalData/repos/_ext/tantivy/src/fieldnorm/code.rs`
One byte per document per field, Lucene's table: exact for 0..=40, then steps of 2, 4, 8, 16, ...
(40, 42, ..., 56, 60, ..., 88, 96, ...). `fieldnorm_to_id` rounds down. Eight values per octave, so a length
is under-stated by up to ~12%. BM25's length term is a 256-entry lookup (`compute_tf_cache`). Our harness
measures Tantivy/ParadeDB at 0.96 of the exact top-10 on Wikipedia (project brief).

**F2.9 "pnorms": the norm byte copied next to each posting** [V] blog part I,
`docs/reference/indexing/faster-bm25-queries.mdx`, `.../tantivy/src/postings/term_norms.rs`
A single-term top-10 touched 1,513 fieldnorm pages (83% of page accesses) because norms live in one array
indexed by DocId. Storing a norm byte per posting, in posting order, cut that to 30 pages. Opt-in
(`pnorms=true`, default false), needs a reindex, costs "roughly one byte per distinct term in each
document": +9% on HN, +29% on Stack Exchange (52.1 -> 67.3 GB per PlanetScale).

**F2.10 Counts and dense-term bitmaps** [V] `.../tantivy/src/postings/term_bitmaps.rs`,
`.../tantivy/src/index/index_meta.rs` (`BitmapPostingsConfig`), `.../tantivy/src/query/bitmap_combination.rs`,
`.../tantivy/src/query/boolean_query/boolean_weight.rs`, `docs/reference/indexing/bitmap-postings.mdx`
- A term gets an extra full-segment bitmap (`max_doc / 8` bytes) if df >= 128 and df >= 10% of the segment
  (`min_docs: 128`, `min_density_percent: 10`). The BP128 list is kept as well.
- Bitmaps are used **only for unscored queries** (`!scoring_enabled`). AND/OR/exclude are evaluated in
  1,024-document windows of sixteen u64 words; sparse children set bits for the current window only. Used
  for intersections only when every child has size_hint x 32 >= num_docs.
- Claim: halved p99 on the Wikipedia COUNT benchmark. Default on from 0.26.2; reindex needed.

**F2.11 Phrase** [V] `.../tantivy/src/query/phrase_query/phrase_scorer.rs`,
`.../tantivy/src/positions/mod.rs`, `.../tantivy/src/positions/reader.rs`
- Positions are a separate per-term stream of position deltas, bit-packed in blocks of 128 with a
  per-block bit width, tail in vints; reached from the postings skip data, which stores the sum of term
  frequencies per block when positions are indexed.
- Evaluation: intersect the doc sets, then for each candidate doc load each term's positions (shifted by the
  term's offset in the phrase) and intersect sorted position arrays with scalar two-pointer merges
  (`intersection`, `intersection_count`, slop variants).
- New in the fork: phrase top-K pruning. Before decoding positions, the phrase frequency is bounded by the
  minimum term frequency over the phrase's terms in that doc, and the doc is skipped if
  `score(fieldnorm, min tf) <= threshold` (`phrase_match`).
- Also present: phrase prefix, regex phrase, and ParadeDB's own proximity query
  (`.../paradedb/index_read/src/query/proximity/`).

**F2.12 Fast fields, filters, sorts, aggregates** [V] https://www.paradedb.com/blog/optimizing-top-k.md,
https://www.paradedb.com/blog/faceting.md, `docs/concepts/architecture.mdx`
- One covering index: inverted index for text, Tantivy columnar "fast fields" for everything else, all keyed
  by DocId (`value = column[row_id]`), with per-column min/max. Range filters become doc sets intersected
  with postings; top-K by a field uses the column as the sort key with a shared threshold.
- Facets: `pdb.agg('{...}') OVER ()` is planned as a custom scan that runs a TopDocs collector and an
  aggregation collector over one doc stream. HN 46M: terms facet over 4.7M matches 227 ms (108 ms without
  MVCC); over 27.7M matches 799 ms (362 ms); manual SQL 1.7 s / 9.7 s. MVCC checking costs ~2-3x on large
  result sets and can be turned off per aggregate.
- Aggregates are only pushed down when a ParadeDB operator is present
  (`docs/reference/aggregates/limitations.mdx`).
- Segment pruning from `.stats` and fast-field bounds (`.../index_read/src/query/segment_pruning.rs`).

**F2.13 Joins** [V] https://www.paradedb.com/blog/joins.md (2026-10-27), crates `scan/`, `joinscan/`
DataFusion runs inside the backend for multi-table search: rank joins (sorted access + random-access probes,
Fagin-style thresholds) for top-K over summed scores; tuple tagging for OR across tables; co-partitioned
indexes for parallel hash joins; late materialisation. StackOverflow (20M posts, 29M comments, 2.3M users):
3-table top-20 in 101-603 ms on one core vs ~118 s for natural SQL on Postgres; facet over a join 422 ms vs
35.3 s.

**F2.14 Parallel build and memory** [V] `.../index_write/src/postgres/build_parallel.rs`,
`docs/operate/performance-tuning/create-index.mdx`
Postgres parallel maintenance workers each scan a share of the heap with their own single-threaded Tantivy
writer and a share of `maintenance_work_mem`, flush a segment when the budget is hit, and merge their own
segments down in chunks to their share of `target_segment_count` (never across workers). A partitioned build
is two-phase: route each row's ctid to a per-partition spill file, then each partition is drained by one
worker in ctid order. Published: 138M MS MARCO in 8m55s with 14 workers (Tiger Data's run); 150M Stack
Exchange in 19m20s needing 64 GB (PlanetScale's run).

**F2.15 Feature surface to match and stated limits** [V] `docs/reference/**`, `docs/concepts/limitations.mdx`
match (any / all), term, phrase with slop, phrase prefix, regex, regex phrase, fuzzy, proximity, range and
term sets, more-like-this, query-string parser, boosts and constant scores, snippets / highlighting,
synonyms; tokenizers: unicode words, ICU, whitespace, simple, regex, n-gram, edge n-gram, source code,
literal, literal-normalized, jieba, lindera, chinese-compatible; filters: lowercase, ASCII folding, stemming,
stopwords, alphanumeric, token length, trim; multiple tokenizers per field; JSON, arrays, expressions,
partial and composite indexes; aggregates: count, sum, avg, min/max, stats, percentiles, cardinality, top
hits, terms, histogram, date histogram, range, filters; joins; vector search in the same index.
Limits: one covering index per table, adding a column needs REINDEX; vertical scale on one primary (largest
known deployment 10 TB); AGPL-3.0; read replicas only in Enterprise; top-K supports a bounded number of
ORDER BY keys (docs say 3; `MAX_TOPK_FEATURES = 5` in `.../index_read/src/index/reader/index.rs`).

### F3. Tiger Data pg_textsearch (C, PostgreSQL licence, v1.5.1)

[V] https://www.tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres,
https://github.com/timescale/pg_textsearch (README, ARCHITECTURE.md, docs/memtable_v2.md),
https://github.com/timescale/pg_textsearch/releases/tag/v1.5.0

- LSM-like: memtable -> immutable L0 segments -> levels; `segments_per_level` 8; merged segments capped at
  4095 MB.
- Memtable (v1.3+): a WAL-logged chain of index pages holding one record per document
  `{ctid, flags, doc_length, tokenized vector bytes}`, mutated with GenericXLog. A **shared-memory cache**
  of its inverted form is derived lazily, is disposable, and is bounded by `pg_textsearch.memory_limit`
  (2 GB default); standbys read the chain. Spill when the chain reaches 64 pages or a transaction adds
  100,000 terms. The earlier design (shared-memory memtable + custom rmgr 149) was dropped because
  single-page redo runs without the extension loaded.
- Segment: sorted term dictionary (offsets into a string pool, binary search), posting blocks of up to 128
  docs (delta doc ids, bit-packed at the block's max width; tfs packed separately; a 1-byte fieldnorm per
  posting inline), a skip entry per block with (max tf, min fieldnorm), a fieldnorm table (same SmallFloat
  quantisation as Lucene; "exact for lengths 0-39", error "from ~5% to ~11%"), and the doc id -> ctid map as
  two arrays (u32 pages, u16 offsets). Doc ids are reassigned so doc id order equals ctid order.
- Compression saves 41%; decode is ~6% of query time; SIMD only for mask-and-store (SSE2 / NEON).
- Query: WAND pivot on term maxima + block-max refinement, "following Tantivy". Top-k ctids are resolved
  only for the final results.
- Parallel build: workers tokenize disjoint TID ranges and write segments to BufFiles; the leader does a
  single-threaded N-way merge into one segment, which dominates at 138M docs (17m37s vs ParadeDB 8m55s).
- WAL: GenericXLog for in-place changes, `log_newpage_buffer` for new segment pages, no custom rmgr.
  Physical replication works; hot standbys need `hot_standby_feedback = on`.
- Limits: **no positions** (phrase and weight conditions are "conservative heap rechecks"); Boolean filtering
  through `tsquery` exists since v1.5 but "combining Boolean filtering with BM25 ranking is ... not yet
  optimized as a single index scan"; no highlighting; no fuzzy; one text expression per index; statistics are
  per partition and physical, not MVCC; needs `shared_preload_libraries`; background compaction needs
  pg_durable; no two-phase commit after index DDL.
- Concurrency history: in PlanetScale's run (v1.4.0) it completed 735 updates in ten minutes under read load
  because readers starved writers of the index lock (F1.1); v1.5.0 says merges "that previously blocked
  writers for seconds or minutes now hold the exclusive index lock only for publication".

### F4. VectorChord-bm25 / vchord_bm25 (Rust + pgrx, AGPL-3.0 / ELv2)

[V] https://github.com/tensorchord/VectorChord-bm25,
https://blog.vectorchord.ai/vectorchord-bm25-revolutionize-postgresql-search-with-bm25-ranking-3x-faster-than-elasticsearch,
https://vchord.pgsty.com/blog/release/vchord-bm25-1.0.0/, https://vchord.pgsty.com/docs/bm25/usage/indexing/,
https://github.com/pgsty/vchord_bm25

- 0.1-0.3 (TensorChord): a `bm25vector` column of (token id, tf) pairs produced by a separate tokenizer
  extension; index = growing segment (append-only pages) + sealed segments (128-doc delta-bit-packed blocks,
  block maxima, 1-byte fieldnorms); Block-WeakAnd; `bm25_limit` (default 100, max 65,535) was a hard cap on
  results; MVCC prefilter option. Claimed 3x Elasticsearch on top-1000 QPS, which fell to 1.4x once stopwords
  and stemmer matched.
- 1.0 / 1.1 (PGSTY, November 2026): indexes native `tsvector` (tf = number of stored positions, so capped at
  256 per lexeme and positions at 16,383); `limit` is now only the first WAND batch and scans continue;
  runtime SIMD dispatch (AVX-512 / AVX2 / NEON); bounds adjusted for avgdl drift.
- **There is exactly one sealed segment. "Each merge rewrites all of it together with the growing records,
  so its cost is proportional to the whole index."** One retirement slot: a long snapshot delays recycling
  and the next merge, so the growing segment has no hard size bound. Scoring the growing segment needs
  memory proportional to it. Every non-ANALYZE VACUUM scans the whole index.
- Limits: single column, no positions / phrase, no Boolean operators, no unlogged tables, forward scans
  only, rejects queries under RLS.

### F5. Built-in GIN / tsvector and RUM

- GIN [V] https://www.postgresql.org/docs/current/gin.html,
  https://github.com/postgres/postgres/blob/master/src/backend/access/gin/README: B-tree over keys; posting
  lists / posting trees of ctids, delta + varbyte, at most 6 bytes per item (43 bits: 11 offset bits + block
  number); no term frequencies, no positions, no ordering. Bitmap scans only. `fastupdate` pending list
  (default 4 MB) must be scanned by every query and is flushed in the foreground by the unlucky writer.
  Ranking means fetching every match from the heap and running `ts_rank`: 33 s for a 10M-match query
  (ParadeDB's logs test), >30 s time-outs on 10-term queries, 0.4 QPS on the 150M conj+phrase workload.
  `tsvector` limits: 1 MB per value, positions capped at 16,383 [L, ParadeDB compare page].
  Smallest index of all (28.0 GB vs 50.7-52.1 GB on Stack Exchange), slowest build (2h09m).
- RUM [V] https://github.com/postgrespro/rum, https://postgrespro.com/blog/pgsql/4262305: GIN plus
  per-posting "additional information" (positions, or a timestamp), so phrase search and `ORDER BY tsv <=>
  query` run from the index. No fast update. Ranking is a ts_rank variant, not BM25. Slower builds and
  inserts; 457 MB vs GIN 179 MB on the blog's mail archive; generic WAL made an update-heavy test write
  ~3 GB of WAL vs ~700 MB for GIN, because inserting inside a page shifts bytes and generic WAL logs byte
  diffs.

### F6. Side-by-side

| | ParadeDB 0.26 | TIN 1.0.6 (closed) | pg_textsearch 1.5 | vchord_bm25 1.1 | ours today |
|---|---|---|---|---|---|
| Doc identity | dense u32, sorted by ctid, block->DocId map | ctid | dense u32, ctid order, u32+u16 arrays | internal ids | row position, u64 host ids |
| Postings | BP128 delta + tf, vint tail; full bitmaps for df >= 10% (unscored only) | 2-level bitmaps (256-page groups, per-page offsets) | 128-doc delta bit-packed | 128-doc delta bit-packed | 64-row blocks: 6-byte singles, 17-byte + 1 B/row multis |
| Length norm | 1 byte, quantised; optional per-posting copy | not published | 1 byte, quantised, per posting | 1 byte, quantised | exact u32 per row |
| Block bound | one (norm, tf) pair, segment-time argmax, unsafe across segments | "block-max", details not published | (max tf, min norm), safe, loose | block max, drift-adjusted | 1-byte ceiling, drift-scaled, safe |
| OR top-k | block-WAND; MAXSCORE if >= 3 terms and dense | block-max; drops df > 10% terms by default | WAND + block-max | block-WAND | BMP over all block entries |
| Exact BM25 | no | no by default, yes with `full_score` | no | no | yes |
| Positions / phrase | yes | yes | no (heap recheck) | no | no |
| Non-text filters, sort, facets | columnar in the same index | none; B-trees + bitmap AND | none; Postgres filters | none | none |
| Write buffer | ctid list, re-indexed from heap by readers | "mutable segments", details not published | WAL-logged tokenized chain + shared cache | growing segment | none (segments only) |
| Merges | size-tiered, renumber + re-encode | bitmaps reused, no renumbering (claimed) | levelled, 8 per level | whole index rewritten | logarithmic, rewrite |
| WAL | generic xlog + full-page images | not published | generic xlog + full-page images | xlog (details not read) | none yet |
| Replicas | Enterprise only | managed service | yes | yes | n/a |
| Licence | AGPL-3.0 | closed, PlanetScale cloud only | PostgreSQL | AGPL-3.0 / ELv2 | MIT / Apache-2.0 |

"Not published" entries for TIN are gaps in public information, not findings.

### F7. Structural weaknesses a new engine can exploit, with evidence

1. **Nobody in Postgres ships exact BM25 fast.** ParadeDB: quantised norms + unsafe multi-segment bounds
   (F2.7, F2.8). TIN default: 47.8% of queries perturbed (F1.2); its exact mode costs 1.3-2.8x (F1.3).
   pg_textsearch, vchord: quantised norms.
2. **ParadeDB reads degrade under writes** because readers rebuild the mutable segment from the heap (F2.3):
   17 -> 2.2 QPS. TIN loses 16%.
3. **ParadeDB writes every segment page twice** (full-page images, F2.2) and merges renumber and re-encode
   everything; its partitioning does not survive writes (F2.5).
4. **ParadeDB's sorted access restarts** with a bigger K (F2.4); we already have a resumable best-first
   cursor (`/Volumes/ExternalData/repos/bitbm25`, commit `78edb9d`).
5. **ParadeDB's speed-ups cost space and a reindex**: +29% for pnorms (F2.9); bitmaps duplicate dense lists
   (F2.10).
6. **TIN is a text-only index**: 10-22x slower than ParadeDB with a numeric filter or a time sort (F1.4);
   closed source, cloud only, x86 strongly preferred (ARM64 is 30-40% slower, F1.3).
7. **pg_textsearch and vchord_bm25 have no positions**, so no index-only phrase; pg_textsearch's leader
   merge is single-threaded; vchord_bm25 rewrites its whole index per merge (F3, F4).
8. **Tantivy's WAND pivots on idf x (k1+1)** rather than real term maxima (F2.6), and lists shorter than 128
   and tail blocks have no block maximum (F2.7).
9. **Long disjunctions are everyone's worst case.** TIN_FULL 85 QPS and 106 MB/query, ParadeDB 65 QPS and
   128 MB/query at 150M (F1.3); pg_textsearch p50 grows 35x from 1 to 8+ terms (F1.5).

### F8. What a hostile expert will say about our current claims

- "1433 vs 199 / 215 QPS compares an in-process kernel on an M4 with engines paying for Postgres, MVCC,
  WAL-safe page storage and a Docker VM round trip, on a corpus 32x smaller than the public benchmark, with
  a friendlier query set." All true. The ParadeDB build compared must be >= 0.26.2 with `pnorms=true`,
  bitmap postings, `partition_by=ctid, target_segment_count=4`, after VACUUM and pg_prewarm, or the
  comparison is against the version ParadeDB itself retired in October.
- "Your index is 3.7x Tantivy's on MS MARCO and you have no positions. You bought speed with memory."
  By published numbers we are at 440 B/doc where the field is at 123-170 B/doc.
- "Exact BM25 is a non-feature; Lucene has quantised norms for twenty years." ParadeDB made the same
  argument in reverse about TIN ("different from exact BM25" is not automatically "worse"). Exactness has to
  be sold as free, deterministic and checkable, not as better relevance.
- "This is BMP (Mallia et al.) with bitmaps, MAXSCORE, and TIN's page bitmaps. What is new?" Fair for the
  traversal. The defensible claims are the combination and the Postgres integration, each backed by a
  measurement others can rerun.
- "Linear walks over every block entry and a dense N/64 float array per query do not scale to 150M docs or
  to 2 MB L2 caches." At 150M rows that array is 9.4 MB per query per backend. An M4's large L2 hides this.
- "Another vibe-coded BM25 extension." That was literally the top comment thread on TIN's launch
  (https://news.ycombinator.com/item?id=49766611), together with "BM25 is the easy part... the real work is
  ... keeping them in sync, fault tolerance, batching". Replication, crash recovery, VACUUM and concurrent
  writers are where the credibility is won.

---

## Ideas for our kernel

Ranked by expected value. Each has the smallest laptop experiment that can kill it, and how the result is
meant to extrapolate. Sizes of our structures are from `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`
(`Index` struct): a single is `s_rows u32 + s_tfs u8 + s_ub u8` = 6 B; a multi is
`m_blocks u32 + m_masks u64 + m_tf_off u32 + m_ub u8` = 17 B plus 1 tf byte per row.

### Idea 1. Exact essential / non-essential block traversal, seeded with real top-k candidates, over a per-term skip directory

**Why (evidence).** OR cost today is linear in the block entries of every query term. ParadeDB's MAXSCORE
path bought ~6x p50 on a 10-term OR (F2.6); TIN's elision of df > 10% terms buys 2.8x on disjunctions
(236 vs 85 QPS) and cuts MB/query from 106 to 31 (F1.3). Elision is what MAXSCORE does exactly once the
threshold is high enough, minus the correctness.

**Mechanism.**
1. Per term, a skip directory: one entry per run of 64 consecutive block entries with
   `{first block id, max bound in the run}`; term-level max bound.
2. Seeding: for every term with df >= 4096 store its 10 highest-impact rows (40 B per such term; a few tens
   of thousands of terms). At query time fully score those rows for the whole query, skipping excluded
   rows, and start the heap with them. This gives a real, visibility-correct threshold before any list is
   walked. Storing only a k-th-best score per term would be smaller but is wrong under deletes and filters.
3. Sort terms by idf x term max; the longest prefix whose sum stays <= threshold is non-essential. Walk only
   essential terms, run by run, skipping a run when run max + sum of the other terms' maxima <= threshold.
4. For a surviving block, add the non-essential terms by probing their entry for that block. Terms present
   in more than about half of all blocks get a direct-indexed array (block id -> mask), so the probe is one
   load, with no binary search.
5. Process a segment in windows of at most 2^15 blocks (2M rows) so the accumulators stay inside a 2 MB L2.

**Expected gain.** On PlanetScale-style queries (2-15 terms with stopwords): entries walked per query down
5-20x and QPS up 3-8x on the long-query half; within +/-5% on two rare terms. Nothing for queries made only
of dense terms ("is it").

**Smallest experiment.** On the 4.64M Wikipedia corpus, generate the PlanetScale query shape (random
substrings of 2-15 consecutive tokens, no stopword removal, run as OR). Add counters: entries walked, blocks
heapified, blocks scored, bytes touched. Step A, seeding only (no format change). Step B, essential split
with binary-search probes. Step C, direct-indexed dense terms. Check every result against the oracle.
Kill if the long-query bucket gains < 1.5x after step B or any result differs.

**Extrapolation.** Run at 0.58M, 1.16M, 2.32M and 4.64M docs and fit entries walked ~ N^beta and
QPS ~ N^-alpha per query-length bucket. Report alpha and beta, not QPS. Predicted 150M cost =
cost(4.64M) x 32^alpha. Repeat with the window forced to 2^13 blocks to emulate a 2 MB L2
[U: cache sizes of M4 / Xeon / Graviton4 are from memory, check before relying on them].

**Risks / reviewer.** Not novel as an algorithm (MAXSCORE, BMP, threshold estimation are published). Probes
into mid-density non-essential terms cost a binary search each. All-dense queries remain exhaustive; whether
an exact engine can beat TIN's approximate default on PlanetScale's query set depends on how many of its
queries are of that kind, which is unknown.

### Idea 2. Density-tiered posting containers so the index is no larger than Tantivy's with positions

**Why (evidence).** Bytes per posting in our layout as a function of rows k per (term, block): k=1: 6.0;
k=2: 9.5; k=3: 6.7; k=4: 5.3; k=8: 3.1; k=16: 2.1; k=32: 1.5; k=64: 1.3 [derived from the struct layout].
The 1-4 rows-per-block regime (df between roughly 1.5% and 6% of rows) is the worst, and rare terms pay 48
bits where TIN reports ~25 and BP128 pays one vint. Published footprints: 123-137 B/doc without positions
(pg_textsearch), 166-170 B/doc with (ParadeDB), 338 B/doc with positions on Stack Exchange (TIN, 50.7 GB /
150M); ours 440 B/doc on MS MARCO and 668 B/doc on Wikipedia without positions (project brief). The public
benchmark runs in 64 GB with a 50 GB index; at our density 150M docs project to 66-100 GB before positions.

**Mechanism.** Keep 64-row blocks and bitmaps where they pay; change the encoding of everything else.
- Inside a 64-entry run (the same runs as idea 1's directory): block id as a delta (1 byte typical);
  k <= 9 rows as k 6-bit offsets, k >= 10 as a u64 mask, k = 64 as a marker; tf as 2-bit codes
  (1, 2, 3, escape) with escapes in a byte stream; tf offsets implicit.
- One bound byte per run, plus optionally a 2-4 bit per-entry refinement (ablate it).
- Dense terms: direct-indexed masks (8 B per block) and the 2-bit tf stream.
- Lexicon: front-coded groups of 16 terms; fixed 12-16 B of metadata per term instead of ~40.
- ctid-ordered rows (idea 3) replace the 8 B/row id array with about 2-3 B/row.

**Expected gain.** Singles 6 -> ~2.5 B, small multis 5-9.5 -> ~2.5 B per posting, dense 1.3 -> ~0.4 B.
Projected MS MARCO 5M: 2.2 GB -> 0.6-0.8 GB; Wikipedia: 3.1 GB -> 1.2-1.5 GB, both before positions.

**Smallest experiment.** A size calculator, not an engine change: one pass over an existing index that
histograms k per (term, block), tf values and block-id gaps, and prints the exact encoded size of each
candidate layout. An afternoon. Then implement decode for the walk and for AND seeks and require <= 15% QPS
loss on OR / AND / COUNT. Kill a layout if the calculator shows < 2x saving or QPS drops > 15%.

**Extrapolation.** Bytes per posting by density class are corpus-independent; the class mix is not. Run the
calculator on Wikipedia (long docs), MS MARCO (short) and one Stack Exchange site (the benchmark family),
and report B/doc and B/posting for each; multiply by 150M.

**Risks / reviewer.** "You are converging on BP128 / Roaring, so the speed will converge too." Variable-length
entries make the walk a decoder and AND a skip-then-scan; the claim to defend is that 64-row blocks keep
block-at-a-time scoring. The per-run bound is looser than a per-entry bound and may cost pruning.

### Idea 3. Postgres host layout: ctid-ordered rows, visibility-map proofs per 64-row block, extent-allocated sections, counts by arithmetic

**Why (evidence).** Visibility checks were 81% of ParadeDB's page accesses for COUNT and fell from 1,382 to
30 pages once segments covered disjoint ctid ranges; a heap-block -> DocId map cut a post-update COUNT from
>7,500 to <400 buffers (F2.5). TIN reads 1.7 MB per Wikipedia COUNT against ParadeDB 0.25's 22 MB (F1.1).
pg_textsearch and ParadeDB both ended up ordering doc ids by ctid. Every page touched in Postgres costs a
buffer lookup, pin and lock even when cached (Tiger Data blog).

**Mechanism.**
- Build each segment with rows in ctid order; store per block the first heap page and per row a small
  (page delta, offset). Segments cover disjoint heap-page ranges when built by CREATE INDEX.
- The kernel takes a per-block visibility oracle instead of only an excluded-rows bitset: a segment or a
  block whose heap pages are all-visible needs no checks; only matching rows on other pages are checked,
  and for top-k only rows about to enter the heap (the cursor makes this lazy, no restart).
- COUNT(a OR b) = df(a) + df(b) - COUNT(a AND b) when the segment has no deletes and is all-visible: cost of
  the rarer term only. TIN's disjoint-bitmap shortcut is the special case where the intersection is empty.
- Each section of a segment is a contiguous run of index pages, reserved up front because we know section
  sizes before writing. Element i lives at page base + i / per_page: arithmetic, no block list, and
  sequential read-ahead works. Hot loops run on pinned pages in place.

**Expected gain.** COUNT inside Postgres within 1.3x of the in-process kernel on vacuumed tables; < 400
buffers for a single-term COUNT after 1000 updates (ParadeDB's own bar); MB/query at or below TIN's.

**Smallest experiment.** No Postgres needed first. (a) Wrap array access with a recorder that maps offsets
to 8,168-byte pages and report distinct pages and MB per query for OR / AND / COUNT on Wikipedia; compare
with the published MB/query columns. (b) Feed a synthetic visibility map with 0%, 0.1%, 1%, 10%, 50% dirty
pages and a 150 ns callback per checked row; report COUNT QPS. Kill criterion: > 10% QPS loss at 1% dirty
pages. (c) Then a minimal pgrx access method on 1M rows to measure the real cost per page access and fit
time = kernel time + pages x c_pin.

**Extrapolation.** Pages per query scale with entries walked (linear in N today, N^beta after idea 1).
Predicted MB/query at 150M = measured x 32^beta; the public MB/query numbers are the yardstick.

**Risks / reviewer.** Contiguous extents under concurrent relation extension need our own extent free list.
HOT chains: the index sees root ctids and must follow chains like ParadeDB had to (F2.3 blog). Any write
clears a page's all-visible bit, so update-heavy tables fall back to per-row checks until VACUUM.
Novelty is low: this is where TIN and ParadeDB already are.

### Idea 4. Phrase and proximity: positions addressed from block entries, single positions stored inline, verification only for rows that can still win

**Why (evidence).** Phrase is a third of the public benchmark and we have nothing. Tantivy's method is
doc-set intersection plus a scalar position merge per candidate, and the fork's new trick is to skip
position decoding when `score(length, min tf over the phrase terms) <= threshold` (F2.11). Bars: 386 QPS
(TIN_FULL) / 514 (TIN) / 166 (ParadeDB) for phrase top-10 at 150M; 3,251 (ParadeDB) / 1,436 (TIN) for
Wikipedia phrase COUNT. pg_textsearch and vchord_bm25 cannot do it from the index at all.

**Mechanism.** One position stream per term in (block, row) order, byte-oriented deltas. A multi gets a u32
offset into it and the row's start is a prefix sum over the block's tf bytes. A single with tf = 1 (the
common case) stores its position inline as a u16 with an escape. Query: AND the masks (our fastest path
today), visit blocks in bound order, apply the min-tf bound, decode positions only for survivors. COUNT has
no threshold, so it must verify every AND candidate: position decode throughput is the whole cost there.

**Expected gain.** Phrase top-10 at 0.6-0.8x our AND throughput. Size cost unknown until measured.

**Smallest experiment.** (a) Build Tantivy on Wikipedia with and without positions to learn what share of
its 2.9 GB is positions: that is the budget. (b) Add a positions sidecar to the kernel for the harness's
existing phrase workload (2-3 consecutive tokens), check against the oracle's exact phrase matches, report
top-10 and COUNT QPS against Tantivy and ParadeDB. Kill if phrase COUNT is below Tantivy's.

**Extrapolation.** Cost per query = AND candidates x fraction surviving the bound x positions decoded per
survivor. Log those three factors per query at four corpus sizes and extrapolate each.

**Risks / reviewer.** Phrases of stopwords have millions of AND candidates and long position lists; without
bigram / next-word acceleration for dense pairs they will dominate the tail exactly as they do for
ParadeDB. Positions could double the index and undo idea 2.

### Idea 5. Fast fields as per-block mask generators with zone maps, and a pluggable bound for ORDER BY

**Why (evidence).** ParadeDB beats TIN by 10x, 11.6x and 21.7x on filtered COUNT, filtered top-10 and top-10
by time (777 / 820 / 378 QPS on HN 28.7M) only because its columns share DocIds with its postings (F1.4).
We have no columns. A 64-row block is exactly one AVX-512 byte-compare mask, or four NEON compares.

**Mechanism.** Columns stored in 64-value frames aligned with posting blocks, with a min/max per frame. A
predicate on a visited block becomes a u64 mask ANDed into the postings mask; frames whose zone map fails
never enter the heap. For ORDER BY a column, the block's zone-map max plays the role of the BM25 bound and
the same best-first traversal runs unchanged; in append-mostly tables time correlates with ctid, so the
walk terminates after a few blocks.

**Expected gain.** Filtered top-10 and COUNT within 1.2x of the unfiltered query; top-10 by time touching
O(k / selectivity) blocks.

**Smallest experiment.** A 5M-row Hacker News slice with `score` and `time`. Implement u32 columns, NEON
mask generation and zone maps; run ParadeDB's three part-II queries against ParadeDB >= 0.26.2 in Docker on
the same laptop; check results against plain SQL. Kill if not at least at parity per core.

**Extrapolation.** Cost = visited blocks x (mask cost of about 1-3 ns [U, to be measured]) + zone-map
checks; pruning ratio depends on clustering, so report it for time-ordered and for shuffled row order.

**Risks / reviewer.** "You are rebuilding a column store; ParadeDB uses DataFusion." Strings, NULLs,
multi-valued and JSON fields are the long tail. Facets and GROUP BY need a real aggregation path, not masks.

### Idea 6. Write path: a WAL-logged tokenized delta, one shared incrementally maintained delta segment, and merges that do not renumber

**Why (evidence).** ParadeDB readers rebuild up to 1000 rows per mutable segment per query: QPS 17 -> 2.2,
p99 2.4 s -> 12.6 s under 1000 updates/s (F2.3, F1.1). pg_textsearch got 735 updates through in ten minutes
at v1.4.0 because of lock starvation, and its fix (v1.3 / v1.5) is the design to copy: a durable chain of
tokenized records plus a disposable shared-memory cache (F3). vchord_bm25 rewrites the whole index per merge
(F4). TIN loses 16% and claims merges without renumbering (F1.1).

**Mechanism.** `aminsert` appends `{ctid, length, (term, tf)...}` to tail pages under generic WAL. A shared
mini-segment in the kernel's own block format is maintained incrementally: rows only append, so only each
term's last block entry changes and readers can use a published row count without locks. At 64K rows a
background worker writes an immutable segment. Segments covering adjacent ctid ranges, padded to 64 rows,
merge by concatenation with a constant added to block ids, reusing masks unchanged.

**Expected gain.** <= 15% read QPS loss at 1000 updates/s (TIN's level); write amplification about
log10(N / 64K) + 1 passes.

**Smallest experiment.** Base 4.64M Wikipedia plus a writer thread at 1000 docs/s for 60 s. Compare
(A) rebuilding a <= 1000-row mini-index per query, (B) the shared incremental delta. Report reader QPS and
p99, delta memory, and QPS as a function of segment count (1 to 256). Kill (B) if it is not within 15% of
the no-writer baseline.

**Extrapolation.** Delta cost does not depend on corpus size. Per-query segment overhead is
segments x terms x one lexicon lookup; measure it and multiply.

**Risks / reviewer.** Updates in Postgres land wherever there is free space, so new segments interleave with
old ctid ranges and concatenation merges only apply to bulk loads; interleaved merges still renumber. The
shared cache must be rebuilt after a crash and cannot be used on standbys. Delta rows are never all-visible.

---

## Open questions

1. How many of PlanetScale's 1,254 query texts consist only of terms with df > 10%? That decides whether an
   exact engine can beat TIN's default on "mixed" (413 QPS) or only TIN_FULL (180). The query file is in
   PlanetScale's fork of ParadeDB's benchmarker; I did not locate its URL. [U]
2. For such all-dense queries, what fraction of blocks must our kernel score exactly? Unmeasured.
3. Does our QPS fall linearly from 4.64M to 150M docs, and how much of today's speed is the M4's cache?
4. Which ParadeDB version and index options were used for the 215 / 532 / 557 QPS figures in the brief?
5. Is Tantivy's multi-segment bound error visible in practice? The harness can measure it: same corpus,
   1 segment vs 8, top-10 agreement with the oracle. It may explain part of the 0.96.
6. What share of a Tantivy index is positions on Wikipedia and MS MARCO?
7. TIN internals that are not public: how tf and positions are stored, what its block-max structure is, how
   mutable segments work, whether "1 / 7 / 25 bits per posting" includes tf. TIN cannot be run locally; a
   Hacker News comment says the open `planetscale/lead` repo only reproduces syntax, and mentions a
   third-party clone attempt (`TeamSpringbird/stannum`). [L, https://news.ycombinator.com/item?id=49766611]
8. Real cost of touching a cached page from an index AM (pin, lock, unpin), how many pins a backend may
   hold, and whether the PG17/18 read-stream API is usable for index relations. Not researched.
9. WAL volume: both benchmark forks can record WAL bytes, but neither vendor published them.
10. How should BM25 statistics behave under MVCC? Every engine here uses physical statistics that include
    dead rows until VACUUM; none offers snapshot-consistent scores.

---

## Sources

Web (all fetched and read on 2026-11-20 unless marked):
- PlanetScale, "Introducing TIN", 2026-09-16: https://planetscale.com/blog/introducing-tin
- PlanetScale, "TIN v1.0.6", 2026-10-08: https://planetscale.com/blog/tin-v106
- ParadeDB, "PlanetScale Released Text Search and We Have a Lot to Say (Part I)", 2026-10-01:
  https://www.paradedb.com/blog/opening-a-closed-tin
- ParadeDB, "Making COUNTs and the Rest of Search Really Fast (Part II)", 2026-10-13:
  https://www.paradedb.com/blog/opening-a-closed-tin-part-2
- ParadeDB, "A New Postgres Block Storage Layout for Full Text Search", 2025-01-16:
  https://www.paradedb.com/blog/block-storage-part-one
- ParadeDB, "We Made Postgres Writes Faster, but it Broke Replication", 2025-06-30:
  https://www.paradedb.com/blog/lsm-trees-in-postgres.md
- ParadeDB, "Postgres as a Search Engine: The Write Performance Problem", 2025-12-15:
  https://www.paradedb.com/blog/increased-write-performance.md
- ParadeDB, "How We Optimized Top K in Postgres", 2026-02-13: https://www.paradedb.com/blog/optimizing-top-k.md
- ParadeDB, "Teaching Postgres to Facet Like Elasticsearch", 2025-12-10: https://www.paradedb.com/blog/faceting.md
- ParadeDB, "Do We Still Have to Denormalize?", 2026-10-27: https://www.paradedb.com/blog/joins.md
- ParadeDB, "Same Query, Three Results", 2026-06-02: https://www.paradedb.com/blog/benchmarker-iteration.md
- ParadeDB vs Postgres FTS: https://www.paradedb.com/compare/postgresql.md
- ParadeDB site index and editions: https://www.paradedb.com/llms.txt
- Tiger Data, "pg_textsearch 1.0: How We Built a BM25 Search Engine on Postgres Pages":
  https://www.tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres
- pg_textsearch README: https://github.com/timescale/pg_textsearch ;
  ARCHITECTURE.md: https://github.com/timescale/pg_textsearch/blob/main/ARCHITECTURE.md ;
  memtable v2 (search excerpt only): https://github.com/timescale/pg_textsearch/blob/main/docs/memtable_v2.md ;
  v1.5.0 notes (search excerpt): https://github.com/timescale/pg_textsearch/releases/tag/v1.5.0 ;
  comparison page (search excerpt): https://timescale.github.io/pg_textsearch/benchmarks/comparison.html
- VectorChord-bm25 README: https://github.com/tensorchord/VectorChord-bm25 ; launch blog:
  https://blog.vectorchord.ai/vectorchord-bm25-revolutionize-postgresql-search-with-bm25-ranking-3x-faster-than-elasticsearch ;
  1.0.0 notes (search excerpt): https://vchord.pgsty.com/blog/release/vchord-bm25-1.0.0/ ;
  indexing and maintenance (search excerpt): https://vchord.pgsty.com/docs/bm25/usage/indexing/ ;
  repository (search excerpt): https://github.com/pgsty/vchord_bm25 ;
  architecture summary, secondary: https://deepwiki.com/tensorchord/VectorChord-bm25/1.1-architecture
- RUM: https://github.com/postgrespro/rum ; https://postgrespro.com/blog/pgsql/4262305 (search excerpts)
- GIN: https://www.postgresql.org/docs/current/gin.html ;
  https://github.com/postgres/postgres/blob/master/src/backend/access/gin/README (search excerpts)
- Grand, Muir, Ferenczi, Lin, "From MAXSCORE to Block-Max Wand", ECIR 2020:
  https://pmc.ncbi.nlm.nih.gov/articles/PMC7148045/ (search excerpt)
- Dayan et al., "Spooky: Granulating LSM-Tree Compactions Correctly", PVLDB 15(11), 2022:
  https://www.vldb.org/pvldb/vol15/p3071-dayan.pdf (search excerpt)
- Hacker News thread on the TIN launch: https://news.ycombinator.com/item?id=49766611

Local code (read-only):
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_maxscore.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_wand_union.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_wand_intersection.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/boolean_weight.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/term_query/term_scorer.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/bm25.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/bitmap_combination.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/phrase_query/phrase_scorer.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/serializer.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/skip.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/block_segment_postings.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/term_norms.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/term_bitmaps.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/index/index_meta.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/fieldnorm/code.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/positions/mod.rs`, `.../positions/reader.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/storage/src/postgres/storage/mod.rs`, `block.rs`, `xlog.rs`,
  `custom_rmgr.rs`; `/Volumes/ExternalData/repos/_ext/paradedb/storage/src/postgres/options.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/index_write/src/postgres/insert.rs`, `delete.rs`,
  `build_parallel.rs`; `/Volumes/ExternalData/repos/_ext/paradedb/index_write/src/index/merge_policy.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/index_read/src/index/directory/mvcc.rs`,
  `.../index/ctid_map/mod.rs`, `.../index/writer/index.rs`, `.../index/reader/index.rs`,
  `.../postgres/shared_threshold.rs`, `.../query/segment_pruning.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/scan/src/scan/lazy_sort.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/basescan/src/postgres/customscan/basescan/exec_methods/top_k.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/common/src/gucs.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/docs/concepts/architecture.mdx`, `limitations.mdx`;
  `docs/operate/performance-tuning/{reads,writes,create-index}.mdx`;
  `docs/reference/indexing/{faster-bm25-queries,bitmap-postings,partition-by}.mdx`;
  `docs/reference/full-text/{top-k,score}.mdx`; `docs/reference/aggregates/limitations.mdx`
- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (our kernel: header comment and `Index` struct)
