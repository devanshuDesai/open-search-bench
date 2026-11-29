# 01 — Vector search inside Postgres: state of the art (teardown)

Date of research: 2026-11-27. Sources are primary where possible (repos, source files, official docs, vendor
engineering blogs, papers). Tags used below:

- **[verified]** read directly in the cited source during this session.
- **[derived]** my own arithmetic from verified struct layouts / numbers.
- **[local]** observed on this machine (Apple M4, 16 GB RAM, macOS 27.2.1 arm64).
- **[secondary]** third-party summary (DeepWiki, blogs); treat as a pointer, not proof.
- **[unverified]** from memory or inference; check before relying on it.

All vendor benchmark numbers are vendor-run and not independently reproduced unless stated.

---

## 0. TL;DR map (late 2026)

| Extension | Latest | Index family | Quantizer | Full vectors for rerank live in | License | Status |
|---|---|---|---|---|---|---|
| pgvector | 0.8.7 (2026-10-01); 0.9.0 unreleased | HNSW, IVFFlat | none in-index (halfvec / `binary_quantize` via expression index) | the index itself (HNSW element tuples, IVF list tuples) | PostgreSQL-style | the default everywhere |
| VectorChord (`vchord`) | 1.1.1 (2026-02-28) | `vchordrq` = hierarchical IVF + RaBitQ + fastscan; `vchordg` = DiskANN-style graph + RaBitQ (preview) | RaBitQ 1-bit (rq), 1–2 bit (g) | the index (separate vector tuples); heap only with `rerank_in_table` | AGPLv3 / ELv2 | production, strongest OSS numbers |
| pg_vectorsearch (PRISM) | 0.2.0 (2026-11-20), alpha, PG18+ | hierarchical IVF + RaBitQ + fastscan + SOAR/boundary replication | RaBitQ ~1 bit/dim on residuals | the heap (TOAST unless `STORAGE PLAIN`) | PostgreSQL | alpha; Tiger Data's new focus |
| pgvectorscale | 0.9.1 (2026-09-04) | StreamingDiskANN (Vamana) | SBQ 1–2 bit | the heap | PostgreSQL | entering maintenance mode |
| ParadeDB (`pg_search`) | 0.27.0+ (vectors beta since 0.25.0, 2026-07) | cluster-based vectors inside the Tantivy-style LSM index | n/a (not documented in what I read) | index segments | AGPL [unverified] | static data only so far |
| Azure `pg_diskann` | 0.6.5 [secondary] | DiskANN + PQ | PQ | heap for PQ rerank (manual SQL subquery); otherwise [unverified] | closed, Azure only | GA since 2025-05 |
| AlloyDB `alloydb_scann` | 0.1.3 [secondary] | ScaNN tree (2/3/4-level) + SOAR | SQ8 / PQ-style [unverified] | [unverified] | closed, GCP only | 4-level tree GA 2026-10-28 |
| PostgreSQL-V (Purdue) | research (CIDR'26, v2.0 arXiv 2026-08) | decoupled Faiss/hnswlib/DiskANN behind IndexAM, LSM segments | library-native | library files | research | prototype |

Sources: pgvector CHANGELOG https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md ;
VectorChord releases https://github.com/tensorchord/VectorChord/releases ;
pg_vectorsearch https://github.com/timescale/pg_vectorsearch and release https://github.com/timescale/pg_vectorsearch/releases/tag/v0.2.0 ;
pgvectorscale releases https://github.com/timescale/pgvectorscale/releases ;
ParadeDB https://www.paradedb.com/blog/filter-aware-vector-search ;
ecosystem table (third party, checked 2026-10-27) https://pgvector.app/ecosystem/ .

The single most important 2026 shift: **the field moved from graphs to "IVF + RaBitQ + fastscan + rerank"**.
VectorChord did it first (2024-12), Tiger Data abandoned DiskANN for it (PRISM, 2026-10), AlloyDB ScaNN is the
same family, EDB ships `ivfplus` (IVF + RaBitQ) and ParadeDB/Lakebase are cluster based too. Any new index is
competing against this design, not against pgvector HNSW.

PostgreSQL itself: **19.0 was released 2026-11-19** (per pgrx 0.20.1 notes,
https://github.com/pgcentralfoundation/pgrx/releases/tag/v0.20.1). pgvector 0.8.7 already documents PG19
(https://github.com/pgvector/pgvector). VectorChord main and pgvectorscale main still list features only up to
`pg18` (Cargo.toml files cited in section 7).

---

## 1. pgvector

Repo/README: https://github.com/pgvector/pgvector — all README facts below are [verified] there.

### 1.1 Versions

- 0.8.0 (2024-10-30): iterative index scans, better filter costing.
- 0.8.1 (2025-09-04): PG18 rc1. 0.8.2 (2026-02-25): buffer overflow in parallel HNSW build fixed.
- 0.8.3 (2026-06-17) "possible index corruption with HNSW vacuuming"; 0.8.4 (2026-06-30) `hnsw graph not repaired`;
  0.8.5–0.8.7 (2026-07/10): IVFFlat build memory and buffer-overflow fixes.
- **0.9.0 (unreleased)**: "asynchronous I/O for indexes", vacuum progress, faster IVFFlat scans, AVX-512F / F16C / SVE2
  dispatch improvements, drops PG13/14.
- Source: https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md [verified]. Note how many 2026 point releases are
  HNSW-vacuum correctness fixes: concurrency of graph repair is still being debugged five years in.

### 1.2 Types and limits [verified, README]

| Type | Storage | Max dims (type) | Max dims (HNSW / IVFFlat index) |
|---|---|---|---|
| `vector` | `4*dim + 8` bytes | 16,000 | 2,000 |
| `halfvec` | `2*dim + 8` bytes | 16,000 | 4,000 |
| `bit` | `dim/8 + 8` bytes | — | 64,000 |
| `sparsevec` | `8*nnz + 16` bytes | 16,000 nnz | 1,000 nnz (HNSW only) |

`Vector` struct = varlena header (4) + `int16 dim` + `int16 unused` + `float x[]`
(https://github.com/pgvector/pgvector/blob/master/src/vector.h [verified]). Column storage has been `EXTERNAL` since
0.6.0 (CHANGELOG), i.e. any vector above the ~2 kB TOAST threshold is stored out of line, uncompressed. README
recommends `STORAGE PLAIN` "for best performance" and notes the planner does not cost out-of-line storage. A 768-d
float32 vector is 3,080 bytes, so **it is TOASTed by default**; that matters to every design that reranks from the heap.

### 1.3 HNSW on-disk layout

From https://github.com/pgvector/pgvector/blob/master/src/hnsw.h [verified]:

- Block 0 = metapage (`HnswMetaPageData`: magic, version, dimensions, m, efConstruction, entry blkno/offno/level,
  insertPage). Block 1 = first element page. Pages are chained by `nextblkno` in the special area.
- Two tuple types on ordinary 8 kB pages:
  - **Element tuple** (`HnswElementTupleData`): type, level, deleted, version, `heaptids[10]` (`HNSW_HEAPTIDS 10`,
    "make graph robust against non-HOT updates" and duplicates), `neighbortid`, then the **full vector inline**.
  - **Neighbor tuple** (`HnswNeighborTupleData`): type, version, count, then `ItemPointerData indextids[]` sized
    `(level + 2) * m` — neighbors are 6-byte index TIDs, `2*m` on layer 0.
- An element must fit on one page (`HNSW_MAX_SIZE`), which is where the 2,000-dim cap comes from; the neighbor tuple
  must also fit one page, bounding `(L_max + 2) * M * 6 <= page` (also spelled out in the Google SIGMOD'26 paper,
  https://arxiv.org/html/2603.23710).
- Defaults: m=16 (2..100), ef_construction=64 (4..1000), ef_search=40 (1..1000).
- [derived] Per-vector index footprint, m=16, layer 0: element header is 72 bytes; neighbor tuple 200 bytes.
  - `vector(768)`: 3,152 + 200 (+ line pointers) => **2 elements per 8 kB page, ~4.1 kB per vector, ~4.1 GB per 1M**.
  - `halfvec(768)`: 1,616 + 200 => 4 per page => **~2.05 GB per 1M**. This matches Tiger Data's measured 2.05 GB for
    1M halfvec HNSW exactly (https://www.tigerdata.com/blog/announcing-pg_vectorsearch-scalable-open-source-vector-search-postgresql).
  - `vector(1536)`: 6,224 + 200 => **1 element per page, 8 kB per vector, ~8 GB per 1M** (raw data is 6.1 GB).
  Page granularity alone wastes 15–25%.

Search (`hnswscan.c`, https://github.com/pgvector/pgvector/blob/master/src/hnswscan.c [verified by grep]):
requires an MVCC snapshot; takes a share `LockPage` on `HNSW_SCAN_LOCK` around the graph walk; every neighbor
expansion is a buffer-manager page access by TID; distances use the full-precision vector stored in the element tuple.
On master (0.9.0-to-be) it uses `read_stream` on PG19 and `PrefetchBuffer` on older versions (hnsw.h); 0.8.x reads
synchronously [unverified for 0.8.7]. The upstream experience with AIO is
instructive: with PG18 `io_method=worker` the maintainer saw "a significant regression" when data did not fit shared
buffers; it only became a win on PG19 beta and was merged 2026-10-24
(https://github.com/pgvector/pgvector/issues/906 [verified]).

### 1.4 HNSW build, parallel build, WAL

Header comment of https://github.com/pgvector/pgvector/blob/master/src/hnswbuild.c [verified]:

1. **In-memory phase**: graph lives in memory, bounded by `maintenance_work_mem`. Parallel builds allocate one
   contiguous shared-memory chunk, use relative pointers, and one LWLock per element.
2. **On-disk phase**: when memory runs out the graph is flushed (`FlushPages`) and the remaining tuples are inserted
   "one by one, just like on INSERT", only without per-insert WAL. The NOTICE "hnsw graph no longer fits into
   maintenance_work_mem" marks the cliff.
3. Finally "one more scan through the index and write all the pages to the WAL" (`log_newpage_range`): **build WAL
   volume is about the index size**, as full-page images.

Workers: `max_parallel_maintenance_workers` (README: default 2, "plus leader"); table `parallel_workers` reloption is
honoured. Docker needs `--shm-size >= maintenance_work_mem` (README).

Inserts and vacuum use Generic WAL (`GenericXLogStart/RegisterBuffer/Finish` in `hnswinsert.c`, `hnswvacuum.c`
[verified by grep]; API: https://www.postgresql.org/docs/current/generic-wal.html). One insert dirties the new
element's page plus the neighbor-tuple pages of every neighbor whose list changes, so WAL per insert is many pages
of deltas (plus full-page images after each checkpoint). Nobody publishes WAL-bytes-per-insert numbers. A
low-trust blog claims "4.2x write amplification" under upserts
(https://logic42.ai/articles/pgvector-hnsw-memory-cliff-wal-bloat-iterative-scan [secondary, unverified]).

### 1.5 HNSW vacuum

`hnswvacuum.c` runs three passes: `RemoveHeapTids` -> `RepairGraph` (re-runs neighbor search for every element that
pointed at a deleted one) -> `MarkDeleted` [verified by grep]. Consequences in the tracker:

- "Vacuums extremely slow for HNSW indices?" — 20M rows, 31 GB index, vacuum cancelled after 10 h, single core;
  reindex took 20 min. Maintainer: vacuum cost is close to an on-disk build; parallel vacuum is one worker per index.
  Official advice became `REINDEX INDEX CONCURRENTLY` then `VACUUM`.
  https://github.com/pgvector/pgvector/issues/450
- hlinnaka: "We are pretty aggressive in the RepairGraph phase ... I'm not sure that's a good tradeoff" (same issue).
- Dead tuples reduce results: `ef_search=10` with dead top-10 returns 0 rows
  (https://github.com/pgvector/pgvector/issues/244), papered over by iterative scans in 0.8.0.
- 2026 races: https://github.com/pgvector/pgvector/issues/993 ; index growth on delete/vacuum/reinsert cycles for
  large sparsevec, PR opened 2026-11-26: https://github.com/pgvector/pgvector/pull/1074

### 1.6 IVFFlat

https://github.com/pgvector/pgvector/blob/master/src/ivfflat.h [verified]: metapage (block 0), list pages from block 1
holding `IvfflatListData {startPage, insertPage, Vector center}`, then per-list chains of entry pages with
`(heap TID, full vector)` index tuples. lists default 100, max 32,768; probes default 1; max dim 2,000.
Build (`ivfbuild.c` [verified by grep]): sample `lists * 50` rows (min 10,000), k-means (k-means++ / Elkan per README
credits), tuplesort by list, write pages; four progress phases. Scan: pairing heap of nearest lists, `read_stream`
on PG17+, scores every tuple in probed lists at full precision, then a tuplesort — no quantization and no
`k`-bounded heap for large lists. No rebalancing: centroids are fixed at build time.

### 1.7 Quantization and rerank patterns [verified, README]

- `halfvec` expression index: `USING hnsw ((embedding::halfvec(768)) halfvec_l2_ops)`.
- Binary quantization + rerank:
  ```sql
  CREATE INDEX ON items USING hnsw ((binary_quantize(embedding)::bit(768)) bit_hamming_ops);
  SELECT * FROM (
    SELECT * FROM items ORDER BY binary_quantize(embedding)::bit(768) <~> binary_quantize($1) LIMIT 200
  ) ORDER BY embedding <=> $1 LIMIT 10;
  ```
  The rerank is an ordinary SQL sort over heap (TOAST) fetches; the candidate count is a fixed guess, and it does
  not compose with iterative scans. Tiger Data: with BQ "the index is still double the size of PRISM while recall
  drops sharply ... We couldn't get good recall at competitive speed that way" (footnote in
  https://www.tigerdata.com/blog/announcing-pg_vectorsearch-scalable-open-source-vector-search-postgresql).
- Subvector (Matryoshka) expression indexes with the same rerank pattern.

### 1.8 Filtering and iterative scans [verified, README]

"With approximate indexes, filtering is applied *after* the index is scanned. If a condition matches 10% of rows,
with HNSW and the default `hnsw.ef_search` of 40, only 4 rows will match on average."
Iterative scans (0.8.0): `hnsw.iterative_scan = strict_order | relaxed_order`, `ivfflat.iterative_scan = relaxed_order`,
bounded by `hnsw.max_scan_tuples` (20,000), `hnsw.scan_mem_multiplier` (x `work_mem`), `ivfflat.max_probes`.
Alternatives offered: B-tree on the filter column (exact), partial indexes, partitioning. Nothing evaluates the
predicate inside the traversal.

---

## 2. VectorChord (TensorChord)

Repo https://github.com/tensorchord/VectorChord (redirects to `supervc-stack/VectorChord`; docs say the GitHub org
"was recently transferred", https://docs.vectorchord.ai/vectorchord/getting-started/installation.html).
Rust + pgrx. Depends on pgvector for the `vector`/`halfvec` types (`requires = 'vector'` in `vchord.control`).

### 2.1 Versions and features [verified, releases page]

- 0.1 (2024-12) launch; 0.2.x `rerank_in_table`, `max_scan_tuples`; 0.3.0 MaxSim (`vector[]`, `@#`); 0.4.0 prefetch
  (read_stream), prefilter, new rotation (removed `prewarm_dim`); 0.5.0 (2025-08) `vchordg` preview +
  `vchordrq_evaluate_query_recall`; 0.5.2 query sampling, **fixed an MVCC violation with `rerank_in_table` or
  prefilter**; 1.0.0 (2025-11) hierarchical k-means, k-means dimension reduction, parallel compaction, lock-contention
  work; 1.1.0 (2026-02-11) `rabitq8` / `rabitq4` column types, index-bound search parameters ("fallback parameters");
  **1.1.1 (2026-02-28) is the latest release**. No release in the nine months since.

### 2.2 `vchordrq` storage layout

Read from https://raw.githubusercontent.com/tensorchord/VectorChord/main/crates/vchordrq/src/tuples.rs [verified;
magic `"vchordrq"`, format `VERSION = 1001`, all tuples 8-byte aligned, zerocopy]:

| Tuple | Contents | Role |
|---|---|---|
| `MetaTuple` | dim, `height_of_root`, `is_residual`, `rerank_in_heap`, `cells[]` per level, `centroids_first`, `vectors_first[]`, `freepages_first`, root centroid prefetch/head/norm, `first` | root of everything |
| `CentroidTuple` | full-precision centroid, chunked (`_0` head with metadata, `_1` continuation) | exact centroids for residuals / rerank of routing |
| `H1Tuple` | internal tree node in **blocks of 32 children**: `metadata [[f32;32];4]`, `delta [f32;32]`, `norm`, `first`, `head`, `prefetch`, `elements: Vec<[u8;16]>` | children's RaBitQ codes in fastscan layout, so routing itself is a quantized scan [inferred from the layout] |
| `JumpTuple` | per leaf list: `directory_first`, `frozen_first`, `appendable_first`, `tuples` | list header |
| `DirectoryTuple` | arrays of `u32` page ids | lets the scan hand the whole list to `read_stream` up front |
| `FrozenTuple` | **32 vectors per tuple**: `metadata [[f32;32];4]`, `delta [f32;32]`, `payload [Option<NonZero<u64>>;32]` (heap TIDs), `prefetch Vec<[u32;32]>`, `head [u16;32]`, `elements Vec<[u8;16]>` | bulk-built posting data, column-transposed 4-bit nibbles for SIMD shuffle (fastscan) |
| `AppendableTuple` | one vector: `metadata [f32;4]`, `delta`, `payload`, `prefetch`, `head`, `elements Vec<u64>` (1 bit/dim) | inserts after build |
| `VectorTuple` | **full-precision vector stored in the index**, chunked, with `payload` = heap TID | rerank source |
| `FreepagesTuple` | free page list | space reuse |

[derived] Per vector in a frozen list: `dim/8` bytes of code + 5 f32 factors (20 B) + 8 B payload + prefetch/head
pointers; for 768-d about 96 + ~40 bytes, plus the 3,080-byte full vector in `VectorTuple` pages.

What is in the index vs the heap:

- Default: **both** the table and the index hold full-precision vectors; rerank reads `VectorTuple` pages from the
  index, never the heap/TOAST. Docs: "you pay twice the storage cost for the vectors".
- `rerank_in_table = true`: index keeps only codes; rerank fetches from the table; "query latency will increase
  significantly"; prefetch does not work in this mode; not supported by `vchordg`.
  https://docs.vectorchord.ai/vectorchord/usage/rerank-in-table.html [verified]

### 2.3 Search path and knobs

https://docs.vectorchord.ai/vectorchord/usage/indexing.html [verified]:

- `vchordrq.probes` — comma list, one entry per level of `lists` (e.g. `lists = [400, 160000]`, `probes = '40,140'`).
- `vchordrq.epsilon` (default 1.9, range 0–4) — conservativeness of the RaBitQ **lower bound**; the index "computes
  the lower bound for each vector and dynamically adjusts the number of vectors needing recalculated distances".
  So the rerank set is adaptive (bound-driven), not a fixed `rescore` count. Vendor says the default "tends to
  favor higher accuracy than needed".
- `vchordrq.max_scan_tuples` (-1), `vchordrq.prefilter` (off), `vchordrq.io_search` / `vchordrq.io_rerank`
  (`read_stream` default on PG17/18, `prefetch_buffer` fallback, `read_buffer`).
- Index options (TOML): `residual_quantization` (quantize `x - centroid`; recommended with `spherical_centroids`
  for cosine), `build.pin` (-1..2, pins hot index parts in shared memory during build), `degree_of_parallelism`,
  `build.internal.{lists, spherical_centroids, sampling_factor=256, kmeans_iterations=10, build_threads,
  kmeans_algorithm.{lloyd|hierarchical}, kmeans_dimension}`.
- Since 1.1.0 `probes`/`epsilon` can be bound to the index as storage parameters.
- Operators come from pgvector (`<->`, `<#>`, `<=>`); VectorChord adds `<<->>`-style sphere/"similarity filter"
  operators and `@#` MaxSim.
- Recall measurement: `vchordrq_evaluate_query_recall(query => $$SELECT ctid ...$$, exact_search => true)` plus
  query sampling GUCs; preview, `vchordrq` only.
  https://docs.vectorchord.ai/vectorchord/usage/measure-recall.html [verified]

### 2.4 Prefilter / postfilter

https://docs.vectorchord.ai/vectorchord/usage/prefilter.html [verified]: default is post-filter by the executor.
`SET vchordrq.prefilter = on` makes the index evaluate the scan's filter per candidate **before** computing its
exact distance. Recommended only when the filter is strict and cheap; vendor numbers: +200% QPS at 1% selectivity,
+5% at 10%. This is "check predicate before rerank", not a filter-aware probe: quantized scanning of the lists is
unchanged, and each check needs the heap row. ParadeDB's run shows what that buys at 1% selectivity (section 6.3):
~1.7 QPS.

### 2.5 Build path

- Internal build: sample `sampling_factor * lists[-1]` vectors, k-means in Rust threads (`build_threads`), then
  insert via PG parallel workers, then compaction. Memory approx. linear in `sampling_factor * lists * dim`.
  https://docs.vectorchord.ai/vectorchord/usage/partitioning-tuning.html [verified]
- 1.0 tricks: hierarchical k-means, Johnson–Lindenstrauss projection for k-means (`kmeans_dimension = 100`),
  IVF over the centroids for assignment, lock/alloc path tuning until "the dominant cost becomes Postgres allocating
  and writing index pages at roughly the SSD limit".
  https://blog.vectorchord.ai/vectorchord-10-developer-first-vector-search-on-postgres-100x-faster-indexing-than-pgvector
  and https://blog.vectorchord.ai/how-we-made-100m-vector-indexing-in-20-minutes-possible-on-postgresql [verified]
- External build: run k-means elsewhere (GPU), load centroids into a table, point the index at it
  (`build.external.table`); "better query performance", harder to operate.
  https://blog.vectorchord.ai/vector-search-over-postgresql-a-comparative-analysis-of-memory-and-disk-solutions
  (the docs page https://docs.vectorchord.ai/vectorchord/usage/external-build.html failed to load for me).
- EDB ships `pgpu`, GPU k-means for VectorChord builds (https://github.com/enterpriseDB/vsbt).

### 2.6 `vchordg` (graph, preview since 0.5.0)

https://docs.vectorchord.ai/vectorchord/usage/graph-index.html [verified]: disk-based graph, RaBitQ codes
(`bits = 2` default, `bits = 1` halves memory), `m = 32`, `ef_construction = 64`, `alpha = [1.0, 1.2]`,
`beam_construction`; GUCs `vchordg.ef_search` (64), `vchordg.beam_search` (1), `vchordg.max_scan_tuples`,
`vchordg.io_search/io_rerank`. Vendor caveats: "slow build, and insert/delete are weaker than IVF", "can be faster
than IVF+RaBitQ on some embeddings (OpenAI/Cohere) — but not always". No prefilter, no `rerank_in_table`, no recall
evaluation.

### 2.7 Published numbers (vendor)

| Dataset | Hardware | Build | Query | Source |
|---|---|---|---|---|
| LAION-100M, 768d, IP | i7i.4xlarge (16 vCPU, 128 GB, NVMe) | 18 min total, peak 6 GiB (blog table says 12 GB) with `lists=[400,160000]`, hierarchical k-means, `kmeans_dimension=100`, `sampling_factor=64` | 120 QPS at recall@10 0.949 (`probes='40,140'`, `epsilon=1.4`) | https://docs.vectorchord.ai/vectorchord/usage/partitioning-tuning.html |
| DEEP-1B, 96d, L2 | i7ie.6xlarge (24 vCPU, 192 GB) | 107 min, peak 64 GiB, `lists=[800,640000]`, residual | 68 QPS at recall@10 0.951 | same |
| LAION-100M, 768d | i4i.xlarge (4 vCPU, 32 GB, 937 GB NVMe), index far larger than RAM | (0.1: GPU k-means 2 h + 20 h insert) | 16.2 QPS at recall@10 0.95, 4.3 QPS at recall@100 0.95, single thread; "35 ms p50" | https://blog.vectorchord.ai/vectorchord-store-400k-vectors-for-1-in-postgresql , https://docs.vectorchord.ai/vectorchord/getting-started/overview.html |
| LAION-5M / 100M | r7i.xlarge x7 / r7i.16xlarge x2 | — | 10,000 QPS at recall@10 ~0.93 / 0.90 (`nprobe 20`, `epsilon 1.0`) | https://blog.vectorchord.ai/vector-search-at-10000-qps-in-postgresql-with-vectorchord |
| LAION-5M, 768d, L2 (v0.2.2 vs pgvector 0.8.0 vs pgvectorscale 0.6.0) | i4i.xlarge; disk case c6id.large 4 GB | peak build memory: pgvector 2.1 GB, pgvectorscale 15.2 GB, VectorChord 1.1 GB (external) / 9.8 GB (internal) | "consistently higher QPS at >95% recall" (curves only, no table); inserts/s: VectorChord 1,565, pgvector 246, pgvectorscale 107 | https://blog.vectorchord.ai/vector-search-over-postgresql-a-comparative-analysis-of-memory-and-disk-solutions , https://docs.vectorchord.ai/vectorchord/benchmark/pgvectorscale.html |
| pgvector HNSW comparison | 16 vCPU | LAION-100M: "around 200 GB of memory and about 40 hours" (1.0 blog: ">50 hours") | — | the two 1.0 blog posts above |

Index size numbers are **not** published as tables anywhere I found; "Total Disk Usage: Largest" of the three in
their own comparison (vectors are stored twice).

---

## 3. pgvectorscale (Timescale / Tiger Data)

README https://github.com/timescale/pgvectorscale [verified].

- `diskann` AM = StreamingDiskANN (Vamana graph, single layer). Build options: `storage_layout`
  (`memory_optimized` = SBQ, default; `plain`), `num_neighbors` 50, `search_list_size` 100, `max_alpha` 1.2,
  `num_dimensions` (index a Matryoshka prefix), `num_bits_per_dimension` (2 below 900 dims, else 1).
- Query GUCs: `diskann.query_search_list_size` (100), `diskann.query_rescore` (50; 0 disables).
- Results are relaxed-order (streaming post-filter that is "correct" but may be slightly out of order).
- **Label filtering** (0.7.0, Filtered DiskANN): index `(embedding vector_cosine_ops, labels)` where `labels` is
  `smallint[]`; queries use `labels && ARRAY[...]`. Arbitrary `WHERE` is post-filter.
- Parallel build arrived in 0.9.0 (2025-11) for SBQ, non-label indexes; `maintenance_work_mem` respected since 0.8.0.
- No unlogged tables. Intel macOS builds unsupported. Max 16,000 dims with SBQ, 2,000 plain.
- 0.9.1 (2026-09-04) is a security hardening release (type confusion / OOB in DiskANN paths).
  https://github.com/timescale/pgvectorscale/releases [verified]
- Internals [secondary, DeepWiki https://deepwiki.com/timescale/pgvectorscale/3-the-streamingdiskann-index ,
  https://deepwiki.com/timescale/pgvectorscale/4.2-sbq-compression]: each graph node is one index tuple
  (rkyv-serialized) holding `heap_pointer`, the bit-packed SBQ vector, neighbor index TIDs and optional labels;
  metapage keeps 3 start nodes and the SBQ means; search reads nodes straight from pages with no cache; **rescore
  fetches full vectors from the heap**. SBQ = per-dimension mean threshold (1 bit) or z-score buckets (2 bit),
  XOR + popcount distance. Timescale: 2-bit improved recall from 96.5% to 98.6% on one 768-d set
  (https://www.tigerdata.com/blog/how-we-made-postgresql-as-fast-as-pinecone-for-vector-data).

Published numbers [verified in the cited posts]:

- 50M Cohere 768d, r6id.4xlarge (16 vCPU, 128 GB, local NVMe), PG 16.8, pgvectorscale 0.7.0: **471.57 QPS at 99%
  recall**; latency at 99%: p50 31.07 ms, p95 60.42 ms, p99 74.60 ms; at 90%: p50 9.54 ms, p95 13.30 ms, p99 15.73 ms;
  **index build 11.1 h** (serial). Settings at 99%: `query_rescore=400`, `query_search_list_size=75`.
  https://www.tigerdata.com/blog/pgvector-vs-qdrant
- Versus Pinecone s1: 28x lower p95, 16x QPS at 99% recall, same hardware class.
  https://www.tigerdata.com/blog/pgvector-vs-pinecone

Why it is being retired — Tiger Data's own words: "portions of the graph could become unreachable, causing recall to
degrade. We searched the literature for a principled solution but couldn't find one"; pgvectorscale "will enter
maintenance mode" (pg_vectorsearch announcement). Independent data points: PostgreSQL-V 2.0 measured native DiskANN
7.3–8.0x faster in latency than pgvectorscale on Cohere-10M with a 5 GB cap, and gave up on pgvectorscale at
SIFT-100M because "index construction ... exceeds a week" (https://arxiv.org/html/2608.15994).

---

## 4. Everything else, 2025–2026

### 4.1 pg_vectorsearch / PRISM (Tiger Data) — the closest thing to "what we would build"

Sources [all verified]: announcement
https://www.tigerdata.com/blog/announcing-pg_vectorsearch-scalable-open-source-vector-search-postgresql ;
README https://github.com/timescale/pg_vectorsearch ; architecture
https://github.com/timescale/pg_vectorsearch/blob/main/docs/architecture.md ; tuning
https://github.com/timescale/pg_vectorsearch/blob/main/docs/tuning.md ; changelog
https://github.com/timescale/pg_vectorsearch/blob/main/CHANGELOG.md .

- C, Meson, **PostgreSQL 18+ only**, PostgreSQL License. 0.1.0 on 2026-10-13, 0.2.0 on 2026-11-20 (on-disk format
  changed, REINDEX required). Alpha.
- Own types `vec32` / `vec16` binary-compatible with pgvector `vector` / `halfvec`; indexes existing pgvector columns.
- Structure: metapage; **centroid pages** forming a k-means tree (`fan_out` 32, formats RaBitQ / fastscan / float32 /
  float16; 768-d RaBitQ entry = 112 B, ~72 per page); **posting-list pages** linked per leaf, laid out contiguously at
  build time; entries are TID + RaBitQ bits (`d/8` bytes) + `f_error`, packed in 32-vector fastscan groups.
  Since 0.2.0 codes run across page boundaries and the per-list reference vector is float16.
- Vectors are encoded as **residuals to the list centroid** ("Partitioning also makes RaBitQ's error bounds tighter").
- Replication at build time: SOAR secondary assignment (`soar_lambda` 1.0) and SPANN-style boundary replication
  (`boundary_epsilon` 0.35). Primary assignment by greedy tree descent (same path as queries); secondary by batched
  brute-force `sgemm` over all centroids.
- Search: level-by-level beam search over centroid pages -> scan `nprobe` lists with fastscan -> RaBitQ lower bound
  filter ("filters 80–95% of candidates") -> **exact rerank from the heap**. They document the TOAST cost: "TID lookup
  ... discover vector is TOASTed ... index scan on TOAST chunk_id index ... read TOAST heap page(s)", and recommend
  `STORAGE PLAIN`.
- Top-k is computed **entirely on the first `amgettuple` call**, sized from the plan's `LIMIT` (inflated by
  estimated filter selectivity) and capped by `work_mem`. Hence known issue #188: "A `WHERE` filter can return fewer
  rows than `LIMIT` ... The scan does not go back for more."
- Knobs: `prism.nprobe` (0 = auto `~0.5*sqrt(nlist)`, clamp 10..2048, "targeting roughly 0.95 recall@10"),
  `prism.rerank`, `prism.rerank_pool`, `prism.fastscan_bits` (16 / 8), `prism.centroid_beam_scale` (0.5),
  `prism.probe_expand` (2.0), `prism.recent_buffers` (a backend-local buffer-id cache "that skips the shared
  buffer-mapping lookup on warm re-pins" — i.e. they measured buffer-mapping overhead and worked around it),
  build `nlist` (auto: `max(rows/target_entries, sqrt(rows))`, `target_pages` 3).
- Dimensions: up to 1,968 any value; above that only 2048/3072/4096/6144/8192; inner product routes on uncompressed
  centroids and stops at 2,036 (`vec32`) / 4,072 (`vec16`).
- Not there yet: automatic rebalancing (manual `prism_rebalance`, split only, flat index only), space reuse after
  delete (tombstones only; REINDEX), streaming filtered search, replication/backup hardening, multi-client
  throughput testing, parallel query, multi-column/tenant indexes, recall measurement (`EXPLAIN (RECALL)` is a
  design sketch), unlogged tables, expression indexes.

Vendor numbers ("100 million Cohere embeddings", recall@10, HNSW baseline = pgvector halfvec):

| | PRISM r8i.4xlarge (16 vCPU, 128 GB) | PRISM r8i.16xlarge (64 vCPU, 512 GB) | HNSW r8i.16xlarge |
|---|---|---|---|
| Build | 1 h 40 min | 49 min | 42 h (did not finish on 128 GB) |
| Index size | 25 GB | — | 180 GB |
| p50 at 95% | 6 ms | — | 8 ms |
| p50 at 99% | 21 ms | 19 ms | not reached at usable latency |

1M vectors: PRISM on c8g.medium (2 GB): build ~3 min, 280 MB index, 9 ms / 15 ms p50 at 95% / 99%; HNSW on c8g.large
(4 GB): build 21.7 h (thrashing), 2.05 GB, 122 ms / 392 ms. Latency only; **no QPS, no concurrency numbers**.

### 4.2 Azure `pg_diskann` and HorizonDB (closed)

- GA 2025-05-19; PQ in preview at GA: 35M x 768d on 8 cores / 32 GB: "32x lower memory footprint than pgvector's
  HNSW", "up to 10x lower latency @ 95% recall"; 3072-d vectors compress 12 kB -> 128 B (96x).
  https://techcommunity.microsoft.com/blog/adforpostgresql/diskann-on-azure-database-for-postgresql-%E2%80%93-now-generally-available/4414723
- Parameters: `max_neighbors` 32, `l_value_ib` 100, `product_quantized`, `pq_param_num_chunks`,
  `pq_param_training_samples`; GUCs `diskann.l_value_is` 100, `diskann.iterative_search` =
  `relaxed_order` (default) | `strict_order` | `off`. PQ rerank is a manual SQL subquery.
  https://learn.microsoft.com/en-us/azure/postgresql/extensions/how-to-use-pgdiskann
- 2026 "advanced filtering": a **Custom Scan (`DiskANNFilteredScan`)** that collects TIDs from a B-tree on the
  indexable predicate and runs ANN restricted to that set, chosen by selectivity (roughly: <1% exact scan, <12%
  filtered ANN, otherwise iterative post-filter). GUCs `diskann.enable_filter_hook`, `diskann.selectivity_min`,
  `diskann.selectivity_threshold`, `diskann.filtering_beta`.
  https://learn.microsoft.com/en-us/azure/horizondb/ai/vector-index-diskann ,
  https://dev.to/franckpachot/vector-search-with-filters-pgvector-vs-diskann-on-horizondb-i2k (EXPLAIN output),
  https://techcommunity.microsoft.com/blog/adforpostgresql/whats-new-with-postgres-at-microsoft-2026-edition/4526963
  Lesson: Microsoft bypassed the index-AM API with a planner hook + custom scan to get a TID set into the index.

### 4.3 AlloyDB ScaNN (closed)

- Tree-quantization index; whitepaper claims vs pgvector HNSW: up to 8x faster build, 3–4x smaller memory, up to 10x
  write throughput, up to 4x faster queries. https://services.google.com/fh/files/misc/scann_for_alloydb_whitepaper.pdf
- BigANN-1B on 16 vCPU / 128 GB: 431 ms vs >4 s for HNSW out of memory; 30 ms on 64 vCPU / 512 GB.
  https://cloud.google.com/blog/products/databases/how-scann-for-alloydb-vector-search-compares-to-pgvector-hnsw
- 2026: four-level tree, "<= 51 ms p95 latency and 95% recall at 10 billion vectors" (GA 2026-10-28), automatic
  index maintenance (centroid updates, splits of outlier partitions), auto-tuned builds.
  https://cloud.google.com/blog/products/databases/alloydb-scann-index-four-level-tree-improves-vector-search ,
  https://docs.cloud.google.com/alloydb/docs/release-notes
- **Inline filtering** (bitmap from secondary B-tree/GIN/GiST consulted while scanning leaves) and **adaptive
  filtering** (optimizer switches inline <-> pre-filter at run time).
  https://docs.cloud.google.com/alloydb/docs/ai/adaptive-filtering ,
  https://cloud.google.com/blog/products/databases/enhancing-alloydb-vector-search-with-inline-filtering-and-enterprise-observability

### 4.4 ParadeDB

Vectors inside the BM25/columnar index (2026-11-19 post; beta since 0.25.0, recommended >= 0.27.0): the filter is
evaluated first into a doc-id bitset, and candidates are checked against the bitset "before it loads or scores the
vector". Claims on Cohere-10M (1,024-d) with 1% text filter at 95% recall: 101 QPS vs VectorChord 1.68 and
pg_vectorsearch failing the recall target; unfiltered parity with both (table in 6.3). "Support for continuous
updates is still in development." https://www.paradedb.com/blog/filter-aware-vector-search ,
https://www.paradedb.com/docs/concepts/vector/overview

### 4.5 Others

- **Lantern** (HNSW via usearch, external indexer): "No commits since Dec 2024 — appears inactive"
  (https://pgvector.app/ecosystem/ [secondary]); repo https://github.com/lanterndata/lantern .
- **Neon**: `pg_embedding` sunset in 2023 (https://neon.com/blog/sunset-pgembedding). Neon docs now push
  **Lakebase Search** (`lakebase_vector`, index `lakebase_ann` on pgvector columns): "vector indexes build 50 to 100
  times faster than HNSW, and a single index handles over a billion vectors"
  (https://neon.com/docs/extensions/pgvector, updated 2026-11-18). Proprietary; internals not published in what I
  read [unverified].
- **Supabase**: plain pgvector plus guidance on iterative scans
  (https://supabase.com/docs/guides/database/extensions/pgvector).
- **EDB**: `edb_vectorplus` with an `ivfplus` index ("IVF + RaBitQ, quantized + rerank") and `pgpu`; their benchmark
  suite `vsbt` covers pgvector, VectorChord, vectorplus on LAION-1M..400M, DEEP-1B, OpenAI, Cohere
  (https://github.com/enterpriseDB/vsbt). Proprietary.
- **Alibaba PolarDB-PG**: HNSW with PQ / SQ4 / SQ8 / RaBitQ and a "Graph Cache" (VectorDBBench README,
  https://github.com/zilliztech/VectorDBBench). Proprietary.
- **pg_turbovec** (PGXN, v1.20.x, pgrx): flat/IVF + RaBitQ-style codes, an "allowlist" GUC that pushes a
  pre-materialized TID set into the SIMD kernel (32-vector block skipping). Its docs are a candid statement of the
  IndexAM limit: "the index AM's `ORDER BY` scan does not itself evaluate `WHERE col = x` ... True in-traversal
  pushdown ... is not implemented". https://pgxn.org/dist/pg_turbovec/docs/FILTERING.html
- **pgvecto.rs**: superseded by VectorChord.
- **OpenAI**: I found no OpenAI-authored Postgres vector extension (not searched exhaustively).

### 4.6 PostgreSQL core

- **Index prefetching / `amgetbatch`** (Geoghegan, Vondra): moves scan positioning into the table AM so heap fetches
  go through a read stream; "Patches implementing index prefetching almost made it into Postgres 19". Not in 19.
  It targets heap fetches of plain index scans — exactly the rerank / visibility fetch pattern of ANN indexes.
  https://www.pgevents.ca/events/pgconfdev2026/sessions/session/659/slides/107/index%20(scan)%20prefetching%20_%20pgconf.dev%202026-6.pdf ,
  thread https://www.postgresql.org/message-id/CAH2-WzkZTkDuyVFszLwPJesF9pS5E8m0UA%2B344bx-B-zfA5kaw%40mail.gmail.com
- PG18 added AIO (`io_method`), PG19 improved read-ahead scheduling and worker auto-scaling
  (https://www.postgresql.org/docs/release/19.0/). Extensions use `read_stream` for index pages themselves.
- pgsql-hackers, 2026-10: "Let an ordering index scan hand its ORDER BY value to the target list" — avoiding
  re-evaluating the distance operator per returned row
  (https://postgrespro.com/list/id/CAEze2WjTLEmka6fSz_0A6PVsnoLYdXH6mwScx5cQ7MmOO4k_8w@mail.gmail.com; I only saw a
  snippet [unverified details]).
- The index AM contract is unchanged: "the index access method is responsible for regurgitating the TIDs ... The
  access method is not involved in actually fetching those tuples from the index's parent table, nor in determining
  whether they pass the scan's visibility test or other conditions"
  (https://www.postgresql.org/docs/current/index-scanning.html). There is no API to hand a filter or a TID bitmap to
  an ordered index scan; pgvecto.rs asked for this in 2023
  (https://www.postgresql.org/message-id/638a161a379d27580cde9bc3c59611440e99861f.3a8eb354.997d.4987.b026.f98b30871c10%40feishu.cn).
- No vector type or ANN AM proposal for core that I could find.

### 4.7 Academic work: where does the Postgres overhead come from?

**(a) Zhang, Liu, Wang — "Are There Fundamental Limitations in Supporting Vector Data Management in Relational
Databases? A Case Study of PostgreSQL", ICDE 2024.**
https://cs.purdue.edu/homes/csjgwang/pubs/ICDE24_VecDB.pdf [verified]. PASE vs Faiss, same index and parameters, all
in memory. Gaps: IVFFlat build 35–85x, IVF_PQ build 6.5–20x, HNSW build 1.6–8.7x; search IVFFlat 2.0–3.4x, IVF_PQ
3.9–11.2x, HNSW 2.2–7.3x; HNSW index size 2.9–13.3x. Root causes:

| RC | Cause | Fundamental? |
|---|---|---|
| 1 | No SGEMM (BLAS) for batched centroid assignment | no, engineering |
| 2 | **Memory management / tuple access**: every access goes through the buffer pool and page/tuple indirection. HNSW build: 46% of time in tuple access + 14% in the visited-set lookup, vs ~0 in Faiss; IVFFlat search: 23.5% tuple access | "bridgeable" but needs a memory-optimized design that bypasses the buffer manager |
| 3 | Parallelism: no parallel build; intra-query parallel search bottlenecked on a locked global heap | no |
| 4 | **Page-centric layout**: 24-byte neighbor entries vs 4 bytes, one adjacency list per page | layout choice |
| 5 | k-means implementation quality | no |
| 6 | Top-k heap of size n instead of k | no |
| 7 | PQ precomputed-table implementation | no |

Conclusion: "no fundamental limitation", but RC2/RC4 push toward leaving the page model. Note the paper studied
PASE, not pgvector, and predates fastscan-style IVF: sequential posting-list scans largely dodge RC2, which is one
reason the IVF+RaBitQ family won inside Postgres.

**(b) Liu et al. — "Fast Vector Search in PostgreSQL: A Decoupled Approach" (PostgreSQL-V), CIDR 2026.**
https://cs.purdue.edu/homes/csjgwang/pubs/CIDR26_PostgreSQLVector.pdf , code https://github.com/purduedb/PostgreSQL-V
[verified]. Keeps the IndexAM interface but stores the index outside PG pages (Faiss / hnswlib / DiskANN) in an
LSM (memtable + immutable segments, per-segment delete bitmaps); consistency via WAL-logged "status pages" of
`<VID, TID>` pairs that are replayed to rebuild memtables/bitmaps. Results (112-core Xeon, 251 GB): 2.9–3.5x faster
than pgvector HNSW and 6.5–8.9x faster than pgvector IVFFlat on SIFT10M / DEEP10M; 3.2–4.0x faster than pgvectorscale
on Cohere-10M with a 3 GB buffer. Residual cost vs the bare library: **"constant overhead (around 0.8ms) to parse
SQL and retrieve rows from the heap table"**. Their argument for disk indexes: DiskANN's in-memory PQ codes compete
with unrelated pages in shared buffers and can be evicted.

**(c) "Building An Integrated Vector Database System in PostgreSQL" (PostgreSQL-V 2.0), arXiv 2608.15994, 2026-08.**
https://arxiv.org/html/2608.15994 [verified]. Adds concurrency and background merge. 32 clients: 3.2–3.6x pgvector
HNSW throughput, 3.4–4.2x IVFFlat. Disk: 7.3–8.0x latency and 7.7–19.4x peak throughput vs pgvectorscale on
Cohere-10M (5 GB cap). Streaming runbook (msturing-10M sliding window, 300 steps, 32 clients): 13.0K vs 2.5K ops/s,
and **pgvector HNSW recall decays 0.9298 -> 0.8407** while the LSM design rises 0.9106 -> 0.9422. Also notes IVFFlat
scaling is limited by memory bandwidth at high concurrency.
Not compared against VectorChord or PRISM in what I read [unverified whether any such comparison exists].

**(d) Lu et al. (Google) — "An In-Depth Study of Filter-Agnostic Vector Search on a PostgreSQL Database System",
SIGMOD 2026.** https://arxiv.org/html/2603.23710 [verified]. pgvector HNSW filtered latency is up to 10x hnswlib,
and the gap varies with selectivity, so library-derived crossover points are wrong in a DBMS. Their overhead table:

| Aspect | Library | pgvector | Overhead |
|---|---|---|---|
| Index storage | raw pointers, packed nodes | 6-byte TIDs, tuples with headers in 8 kB pages | space amplification, worse cache density |
| Node access | pointer dereference | TIDs to arbitrary pages | random I/O (or buffer lookups) amplified by fanout |
| **Filter evaluation** | one id indexes vector and attributes | index page -> heap TID -> heap page | **double lookup per filtered candidate** |
| Parallelism | OpenMP/threads/SIMD batch | one query per connection, no batch primitive | architectural |

Findings: filter-first graph methods (ACORN, NaviX) lose much of their library advantage because filter checks are
heap accesses; clustering (ScaNN) is 2–3x better than graphs on low-dim data and converges at high dims because
"the number of vectors fitting on a page drops drastically ... which seriously affects the performance for the
rescoring part"; TOASTing neighbor lists is ruled out (random I/O per hop).

**(e) PASE** (Alibaba, SIGMOD 2020) — the original page-based IVF/HNSW in PG; credited in pgvector's README.
DOI 10.1145/3318464.3386131 [unverified from memory].

**Synthesis of root causes** (what each overhead is, who has mitigated it):

| Overhead | Evidence | Mitigations seen |
|---|---|---|
| Buffer-manager indirection per page access (mapping hash, pin, content lock) | ICDE'24 RC2; PG-V ~3–9x; PRISM's `recent_buffers` cache | sequential posting lists (few pages per many vectors); backend-local buffer-id cache (PRISM); `build.pin` (VectorChord, build only); bypass entirely (PG-V) |
| Tuple/page layout waste | ICDE'24 RC4; 1 vector per page at 1536d in pgvector [derived] | 1-bit codes in 32-wide fastscan blocks; codes spanning pages (PRISM 0.2) |
| Heap fetch for rerank + TOAST | PRISM architecture doc; Google SIGMOD'26 Trend 1 | duplicate full vectors in the index (pgvector, VectorChord); bound-driven rerank to shrink the set (RaBitQ); `STORAGE PLAIN` |
| Heap fetch for visibility and filters | index-scanning docs; Google table | none in OSS index AMs (ParadeDB owns the columns; Azure/AlloyDB use planner hooks) |
| Executor recomputes distance per returned row / orders via reorder queue | hackers thread 2026-10 | open |
| No intra-query parallelism, one backend per query | Google table; PRISM roadmap | none |
| SIMD | pgvector relies on autovectorization plus dispatch for some functions (CHANGELOG 0.7.0/0.9.0); VectorChord, PRISM hand-written AVX2/AVX-512/NEON | fastscan (pshufb / tbl LUTs) |
| Memory management for build (maintenance_work_mem cliff) | pgvector hnswbuild.c; Tiger Data 21.7 h for 1M on 4 GB | IVF builds that sample; hierarchical k-means; JL projection |
| WAL: full index image at build; multi-page deltas per insert | hnswbuild.c; hnswinsert.c | append-only posting lists reduce pages touched per insert; nobody uses a custom rmgr [unverified] |
| HOT/visibility: index entries for dead tuples; vector column updates are never HOT for the vector index | pgvector #244; HNSW_HEAPTIDS | iterative scans; tombstones |

---

## 5. Pain points users actually hit

| Pain | Evidence |
|---|---|
| Filtered search returns too few rows or silently loses recall | pgvector README ("only 4 rows will match on average"); Supabase docs; Azure blog ("pgvector simply returns no results at all"); HN: "you will still run into issues with highly restrictive filters ... the planner still doesn't deeply understand the cost model of filtered vector search" https://news.ycombinator.com/item?id=45798479 ; PRISM known issue #188; ParadeDB runs (6.3) |
| Unknown recall | No built-in measurement in pgvector (README: compare against exact search by hand); VectorChord's function is preview; PRISM's is unimplemented. Tiger Data on DiskANN: "when recall degrades, you might not even notice" |
| Build time and memory | pgvector #300 (10M x 768d, >24 h on 4 vCPU / 16 GB, CPU at 10%); Tiger Data: 42 h / 512 GB for 100M, 21.7 h for 1M on 4 GB; "The Case Against pgvector": "building an HNSW index on a few million vectors can consume 10+ GB of RAM ... On your production database" https://alex-jacobs.com/posts/the-case-against-pgvector/ ; HN reply: "the knob existing doesn't solve the operational challenge of safely allocating GBs of RAM on prod for hours-long index builds" https://news.ycombinator.com/item?id=45799559 |
| Index size / RAM | HNSW must be memory-resident: moved 100M HNSW to a 128 GB box "took over a second per query at 95% recall" (Tiger Data); AlloyDB >4 s on BigANN-1B; [derived] 8 kB per 1536-d vector |
| Update / delete / vacuum | pgvector #450 (10 h vacuum), #244, #763 (asks about recall degradation with updates), #993, PR #1074; PG-V 2.0 recall decay measurement; IVFFlat never rebalances (Jacobs post); PRISM needs manual `prism_rebalance` / REINDEX |
| High dimensions | pgvector index caps at 2,000 (`vector`) / 4,000 (`halfvec`); text-embedding-3-large (3,072-d) needs halfvec, BQ, subvectors, or another extension; PRISM allows only specific sizes above 1,968 |
| Cold start | HNSW cold cache is random reads; pgvector AIO work only paid off on PG19 (#906); VectorChord publishes separate "first query" curves and ships prewarm/prefetch docs |
| Replication / WAL volume | Build writes the whole index to WAL (hnswbuild.c); "watch replica lag during rebuilds" https://aicassindra.com/blogs/databases/pgvector_at_100m_scale.html [secondary]; PRISM lists physical replication and backup as untested; VectorChord query samples are per-server, not replicated |
| Operational tuning burden | ef_search, max_scan_tuples, scan_mem_multiplier, strict vs relaxed order, probes per level, epsilon, rescore counts — every extension exposes a different set (section 7.5) |

---

## 6. Benchmark practice

### 6.1 Datasets and where to get them

VectorDBBench bucket: `s3://assets.zilliz.com/benchmark/<dir>/` (region us-west-2, anonymous:
`aws s3 ls s3://assets.zilliz.com/benchmark/ --region us-west-2 --no-sign-request`), also served as
`https://assets.zilliz.com/benchmark/<dir>/<file>` [secondary, https://github.com/vortex-data/vortex/pull/7446]. Parquet; train columns `id`, `emb`; `test.parquet` has 1,000
queries; `neighbors.parquet` has `neighbors_id` ground truth; `neighbors_int_<p>p.parquet` / `neighbors_labels_*`
are filtered ground truths; `scalar_labels.parquet` holds label columns. Schema from
https://github.com/zilliztech/VectorDBBench/blob/main/vectordb_bench/backend/dataset.py ; directory list from
https://github.com/pgvectorBench/pgvectorBench . **Sizes below I listed myself from the bucket on 2026-11-27**
(S3 list API) [verified]:

| Dir | Vectors | Dim | Metric | One train set | Whole dir | Notes |
|---|---|---|---|---|---|---|
| `cohere_small_100k` | 100K | 768 | cosine | `train.parquet` 313 MB | 0.65 GB | dev size |
| `cohere_medium_1m` | 1M | 768 | cosine | `train.parquet` 3.13 GB (or `shuffle_train.parquet` 3.13 GB) | 6.38 GB | "Performance768D1M" |
| `cohere_large_10m` | 10M | 768 | cosine | 10 x `shuffle_train-0N-of-10.parquet` at 4.72 GB each (~47 GB) | 78.8 GB | "Performance768D10M" |
| `openai_small_50k` | 50K | 1536 | cosine | 450 MB | 0.93 GB | dev size |
| `openai_medium_500k` | 500K | 1536 | cosine | 4.49 GB | 9.07 GB | "Performance1536D500K" |
| `openai_large_5m` | 5M | 1536 | cosine | 10 x 4.50 GB (~45 GB) | 90.0 GB | "Performance1536D5M" |
| `laion_large_100m` | 100M | 768 | L2 | 100 files | 231 GB | "Performance768D100M" |

Other standard sources:

- Cohere Wikipedia 768-d originals: https://huggingface.co/datasets/Cohere/wikipedia-22-12-en-embeddings (plus
  `-simple-`, `-de-`); Tiger Data's 50M set is a concatenation of these.
- OpenAI ada-002 1536-d: https://huggingface.co/datasets/KShivendu/dbpedia-entities-openai-1M (1M rows, 9.52 GB
  parquet, columns `_id,title,text,openai`). text-embedding-3-large variants at
  `Qdrant/dbpedia-entities-openai3-text-embedding-3-large-1536-1M` and `-3072-1M` [unverified from memory].
- LAION 768-d CLIP: SISAP 2024 challenge files https://sisap-challenges.github.io/2024/datasets/ (the source
  VectorChord cites for LAION-100M; HDF5); LAION-5M from the MyScale benchmark [unverified URL].
- Classic: `ftp://ftp.irisa.fr/local/texmex/corpus/sift.tar.gz`, `gist.tar.gz` (fvecs), ann-benchmarks HDF5 at
  `http://ann-benchmarks.com/<name>.hdf5` [unverified sizes], DEEP1B via https://big-ann-benchmarks.com/neurips21.html .
- VectorDBBench added Hugging Face hosted sets in 2026-09: 24 VIBE HDF5 datasets plus multimodal 1M/10M/100M
  (https://github.com/zilliztech/VectorDBBench).

For this machine (16 GB RAM): `cohere_small_100k` for iteration, `cohere_medium_1m` (3.1 GB parquet, ~3.1 GB heap) and
`openai_medium_500k` as the real targets; 10M needs ~31 GB of heap alone and is out of scope locally.

### 6.2 Metrics and conventions

- Recall@k against exact ground truth, k = 10 (Tiger Data, VectorChord, ParadeDB) or k = 100 (VectorDBBench default
  `--k 100`).
- QPS at a fixed recall target (0.90 / 0.95 / 0.99), stating client concurrency; VectorDBBench runs each
  concurrency level for 30 s (`--num-concurrency 1,10,20`), and measures serial latency and recall at concurrency 1.
- Latency p50/p95/p99, warm; cold / "first query" separately (VectorChord).
- Load + index build time, peak build memory, index size on disk, heap size.
- Filtered: recall and QPS across selectivity (VectorDBBench int-filter rates 0.1% ... 99.9%, label filters
  0.1% ... 50%), and across filter/vector correlation (Google SIGMOD'26).
- Streaming: QPS and recall under constant ingest (VectorDBBench 500 / 1000 rows/s; Big-ANN runbooks).
- VectorDBBench reference server for open-source systems: 8 cores / 32 GB client, timeouts 2.5 h load + 15 min
  optimize for 1M x 768d. PG clients available: `pgvectorhnsw`, `pgvectorivfflat`, `vectorchordrq`, pgvectorscale,
  pgdiskann, alloydb (README). None of the Postgres backends support batched queries (`nq > 1`).
- State PG settings: `shared_buffers`, `maintenance_work_mem`, `max_parallel_maintenance_workers`, JIT off,
  `effective_io_concurrency`, storage type (`PLAIN` vs TOAST), and whether the build is assert-enabled (section 7).

### 6.3 Best published numbers per extension

There is **no shared leaderboard for Postgres extensions**: the Zilliz leaderboard shows no pgvector-family rows
in the current view (https://zilliz.com/vdbbench-leaderboard), and every vendor uses a different dataset. Closest to
apples-to-apples is ParadeDB's CI run (their harness, their hardware: 64 CPUs, 32 GiB RAM, 8 GiB shared buffers,
Cohere-10M at 1,024-d, top-10, **one client**, k6; https://www.paradedb.com/blog/filter-aware-vector-search ,
config in https://github.com/paradedb/paradedb/pull/7470):

| Workload | Recall | ParadeDB QPS | VectorChord QPS | pg_vectorsearch QPS |
|---|---|---|---|---|
| Unfiltered | 90% | 263.6 | 259.6 | 227.4 |
| Unfiltered | 95% | 154.4 | 117.9 | 147.3 |
| Unfiltered | 99% | 72.9 | 44.2 | 53.8 |
| Text filter ~10% | 95% | 93.5 | 26.2 | 3.7 |
| Text filter ~1% | 95% | 101.3 | 1.68 | recall missed (75.5%) |

So single-client unfiltered latency at 95% recall on 10M is **~6.5–8.5 ms for all three**; the spread is in filters.

Per extension, best vendor figures (details and URLs in sections 2–4):

| Extension | Dataset | Number |
|---|---|---|
| pgvector HNSW (as a baseline in others' posts) | Cohere 100M halfvec | 8 ms p50 at 95%, 42 h build on 512 GB, 180 GB index |
| VectorChord | LAION-100M 768d | 120 QPS at 0.949 recall@10 on 16 vCPU; build 18 min; DEEP-1B 68 QPS at 0.951 |
| pg_vectorsearch | Cohere 100M | 6 ms p50 at 95%, 21 ms at 99% on 128 GB; build 1 h 40 min; 25 GB index |
| pgvectorscale | Cohere 50M 768d | 471.57 QPS at 99% recall, p95 60 ms; build 11.1 h |
| pg_diskann | 35M 768d | "32x lower memory", "up to 10x lower latency at 95% recall" vs HNSW (no absolute numbers) |
| AlloyDB ScaNN | 10B vectors | <= 51 ms p95 at 95% recall; BigANN-1B 431 ms on 128 GB |

Published VectorDBBench-case numbers (Cohere 1M / OpenAI 500K) for the OSS extensions: **none found**. That is an
opening: a reproducible run of the standard cases on one machine would be new information.

---

## 7. Practical: building on macOS arm64 against the pgrx-managed PostgreSQL

### 7.1 What is on this machine [local]

- `cargo 1.100.0` / `rustc 1.100.0` (Homebrew); `cargo-pgrx 0.20.1` in `/Volumes/ExternalData/XDG/cargo/bin`.
- `PGRX_HOME=/Volumes/ExternalData/XDG/pgrx`, `config.toml` lists
  `pg17 = .../17.12/pgrx-install/bin/pg_config`, `pg18 = .../18.7/pgrx-install/bin/pg_config`; data dirs `data-17`,
  `data-18`; pg18 port 28818.
- **The pgrx-managed 18.7 is an assert build**: `pg_config --configure` shows `--enable-debug --enable-cassert
  --enable-injection-points` and `CPPFLAGS=-DUSE_ASSERT_CHECKING=1 -DRANDOMIZE_ALLOCATED_MEMORY=1`, CFLAGS `-g -O2`.
  This is documented pgrx behaviour ("configures them for debugging, compiles them with assertions",
  https://crates.io/crates/cargo-pgrx/0.17.0). C extensions built against it (pgvector, pg_vectorsearch) inherit
  `USE_ASSERT_CHECKING`. **Absolute QPS / build times measured on this server are not comparable to published
  numbers**, and relative numbers are skewed against code that leans on buffer-manager and memory-context paths.
- Homebrew PostgreSQL 18.7 (`/opt/homebrew/bin/pg_config`, no cassert) is also installed and is the right target
  for timing runs; `cargo pgrx init --pg18 /opt/homebrew/bin/pg_config` can register it instead (needs a writable
  extension dir or `--sudo`). No pgvector, meson, or ninja installed yet. Apple clang 21, Homebrew clang 23.

```sh
export CARGO_HOME=/Volumes/ExternalData/XDG/cargo
export PGRX_HOME=/Volumes/ExternalData/XDG/pgrx
export PGC=$PGRX_HOME/18.7/pgrx-install/bin/pg_config   # or /opt/homebrew/bin/pg_config for timing runs
```

### 7.2 pgvector (C, PGXS)

```sh
git clone --branch v0.8.7 https://github.com/pgvector/pgvector.git && cd pgvector
make PG_CONFIG=$PGC && make install PG_CONFIG=$PGC
```
No `shared_preload_libraries` needed. README notes: `make OPTFLAGS=""` for portable builds; "warning: no such
sysroot directory" means the Postgres was configured against an SDK path that moved (pgrx README: re-run
`cargo pgrx init` after Xcode updates). Docs: https://github.com/pgvector/pgvector#installation-notes---linux-and-mac

### 7.3 VectorChord (Rust; does **not** need the cargo-pgrx binary)

Requirements (https://docs.vectorchord.ai/vectorchord/getting-started/installation.html): make, `clang >= 16` with
libclang, `rust >= 1.93`; tested on macOS aarch64; pgvector must be installed first.

```sh
curl -fsSL https://github.com/tensorchord/VectorChord/archive/refs/tags/1.1.1.tar.gz | tar -xz && cd VectorChord-1.1.1
PG_CONFIG=$PGC make build && PG_CONFIG=$PGC make install
# postgresql.conf of the target cluster:
#   shared_preload_libraries = 'vchord'      (required; restart)
```
- The Makefile runs `cargo run -p xtask -- build` and copies `./build/{pkglibdir,sharedir}` into the `pg_config`
  directories (https://raw.githubusercontent.com/tensorchord/VectorChord/main/Makefile). xtask derives the `pgNN`
  feature from `pg_config --version`.
- `main` pins the **library** `pgrx = "=0.17.0"` with features pg14–pg18
  (https://raw.githubusercontent.com/tensorchord/VectorChord/main/Cargo.toml). It is a normal Cargo dependency, so the
  installed cargo-pgrx 0.20.1 is irrelevant. **No pg19 feature**: do not point it at PG19.
- Release profile is `lto = "fat"`, `codegen-units = 1`: slow and memory hungry to link on a 16 GB machine
  [unverified how bad]. `RUSTFLAGS="-Ctarget-cpu=native" make build` is the documented tuning.
- macOS history: 0.4.2 "fix compilation on aarch64 macos"; mimalloc is linked on aarch64/x86_64 Linux and macOS
  (Cargo.toml). CI has an opt-in `psql_macos` job on macos-15 arm64 for PG14–18 [secondary, DeepWiki].
- If bindgen cannot find libclang: `export LIBCLANG_PATH=/opt/homebrew/opt/llvm/lib` [unverified, standard bindgen fix].
- Apple Silicon has NEON but no SVE, so the SVE C shims are irrelevant; fastscan runs on NEON.

### 7.4 pgvectorscale (Rust + cargo-pgrx, exact version match required)

`main` (0.9.2-dev) pins `pgrx = "=0.16.1"`, default feature `pg18`
(https://raw.githubusercontent.com/timescale/pgvectorscale/main/pgvectorscale/Cargo.toml). The README installs a
matching cargo-pgrx: `cargo install --locked cargo-pgrx --version $(cargo metadata ... | jq ...)`. The local
cargo-pgrx is 0.20.1, so install 0.16.1 side by side rather than downgrading:

```sh
cargo install cargo-pgrx --version 0.16.1 --locked --root /Volumes/ExternalData/XDG/cargo-pgrx-0.16.1
git clone --branch 0.9.1 https://github.com/timescale/pgvectorscale && cd pgvectorscale/pgvectorscale
PATH=/Volumes/ExternalData/XDG/cargo-pgrx-0.16.1/bin:$PATH cargo pgrx install --release --pg-config $PGC
```
Gotchas:
- The repo's `.cargo/config.toml` sets `rustflags = ["-Clink-arg=-Wl,-undefined,dynamic_lookup"]` for macOS
  (https://github.com/timescale/pgvectorscale/blob/main/.cargo/config.toml [verified]). An exported `RUSTFLAGS`
  **replaces** config rustflags in Cargo, so `RUSTFLAGS=-Ctarget-cpu=native` breaks linking unless the link args are
  repeated.
- `DEVELOPMENT.md`: "fatal error: 'stdio.h' file not found" -> `xcode-select --install` or
  `export SDKROOT=$(xcrun --sdk macosx --show-sdk-path)`; cargo-pgrx must be rebuilt with the same rustc.
- Whether cargo-pgrx 0.16.1 builds cleanly with rustc 1.100 and reads a `PGRX_HOME` initialised by 0.20.1 is
  [unverified]. Intel macOS is unsupported (README). No `shared_preload_libraries` documented.
- Given maintenance mode and a week-long build at 100M, treat it as a secondary baseline.

### 7.5 pg_vectorsearch (C, Meson; PG18+)

```sh
brew install meson ninja            # optional: openblas for ~4x faster RaBitQ encoding at build
git clone --branch v0.2.0 https://github.com/timescale/pg_vectorsearch && cd pg_vectorsearch
make install PG_CONFIG=$PGC         # wrapper around: meson setup builddir --buildtype=release -Dpg_config=...
```
https://github.com/timescale/pg_vectorsearch/blob/main/docs/development.md . Options: `-Dsimd=full|compiler|none`,
`-Dnative=true`, `-Dblas=auto`. Whether Meson's CBLAS detection picks up Apple Accelerate is [unverified]. No
`shared_preload_libraries` requirement stated [unverified].

### 7.6 pgrx facts

- cargo-pgrx 0.20.1 (2026-11-22) supports PG15–19; 0.20.0 dropped PG13/14; 0.17.0 (2026-02-09) and 0.16.1
  (2025-09-25, first with PG18) are what the two Rust extensions pin.
  https://github.com/pgcentralfoundation/pgrx/releases/tag/v0.20.1 ,
  https://github.com/pgcentralfoundation/pgrx/releases/tag/v0.20.0
- macOS notes from https://github.com/pgcentralfoundation/pgrx : `brew install git icu4c pkg-config`,
  `export PKG_CONFIG_PATH=/opt/homebrew/opt/icu4c/lib/pkgconfig` before `cargo pgrx init` (else "ICU library not
  found"); `unknown type name: uint8_t` means Xcode/clang is too old; re-run `cargo pgrx init` after Xcode moves.
- A new Rust index AM in this repo can use pgrx 0.20.1 and still be benchmarked next to VectorChord (0.17.0 lib) and
  pgvectorscale (0.16.1) in the same server: each `.dylib` carries its own pgrx.

### 7.7 Minimal SQL and recall knobs

```sql
-- pgvector
CREATE EXTENSION vector;
CREATE TABLE items (id bigint PRIMARY KEY, embedding vector(768));
ALTER TABLE items ALTER COLUMN embedding SET STORAGE PLAIN;      -- before loading; avoids TOAST for <= ~2000 dims
SET maintenance_work_mem = '4GB'; SET max_parallel_maintenance_workers = 7;
CREATE INDEX ON items USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
CREATE INDEX ON items USING ivfflat (embedding vector_cosine_ops) WITH (lists = 1000);
SET hnsw.ef_search = 100;                 -- 1..1000, default 40
SET hnsw.iterative_scan = relaxed_order;  -- off | strict_order | relaxed_order
SET hnsw.max_scan_tuples = 20000; SET hnsw.scan_mem_multiplier = 2;
SET ivfflat.probes = 32;                  -- default 1
SET ivfflat.iterative_scan = relaxed_order; SET ivfflat.max_probes = 100;

-- VectorChord (shared_preload_libraries = 'vchord')
CREATE EXTENSION vchord CASCADE;
CREATE INDEX ON items USING vchordrq (embedding vector_cosine_ops) WITH (options = $$
residual_quantization = true
[build.internal]
lists = [2000]
spherical_centroids = true
build_threads = 8
$$);
SET vchordrq.probes = '20';               -- one integer per level of lists
SET vchordrq.epsilon = 1.9;               -- 0..4, lower = fewer reranks
SET vchordrq.prefilter = on;              -- optional
SET vchordrq.max_scan_tuples = -1;
SELECT vchordrq_evaluate_query_recall(query => $$SELECT ctid FROM items ORDER BY embedding <=> '[...]' LIMIT 10$$,
                                      exact_search => true);
CREATE INDEX ON items USING vchordg (embedding vector_cosine_ops) WITH (options = $$
m = 64
ef_construction = 128
$$);
SET vchordg.ef_search = 128; SET vchordg.beam_search = 1;

-- pgvectorscale
CREATE EXTENSION vectorscale CASCADE;
CREATE INDEX ON items USING diskann (embedding vector_cosine_ops)
  WITH (num_neighbors = 50, search_list_size = 100, max_alpha = 1.2);
SET diskann.query_search_list_size = 100;
SET diskann.query_rescore = 400;          -- default 50, 0 disables rerank

-- pg_vectorsearch (PG18+)
CREATE EXTENSION pg_vectorsearch;
CREATE INDEX ON items USING prism (embedding vec32_cosine_ops);   -- works on a pgvector column
SET prism.nprobe = 40;                    -- 0 = auto (~0.95 recall@10)
-- inspect: SELECT * FROM prism_index_settings('items_embedding_idx');
```
VectorChord's lists guidance by row count: `[]` for small tables, `[2000]`, `[10000]`, `[80000]` as rows grow (the
row thresholds were rendered as formulas I could not read on the docs page; the 100M example uses
`[400, 160000]`). Sources: READMEs and docs cited in sections 1–4.

---

## 8. Gaps nobody in Postgres fills

Ordered by how decision-relevant I think they are. "Open" means no open-source, self-hostable Postgres extension
does it today.

1. **Filter-aware search for arbitrary predicates in an open index AM.** pgvector post-filters and iterates;
   VectorChord's prefilter checks each candidate via the heap and collapses to ~1.7 QPS at 1% selectivity on 10M;
   PRISM returns short results (#188) and missed recall at 1%; pgvectorscale only handles `smallint[]` labels.
   The systems that solve it either are closed and step outside the AM API (Azure `DiskANNFilteredScan` custom
   scan; AlloyDB inline/adaptive filtering) or own all the columns in one index (ParadeDB, static data only).
   Root cause: the AM API has no channel for a predicate or TID bitmap, and filter columns live in the heap
   (Postgres docs; Google SIGMOD'26 "double lookup"; pg_turbovec FILTERING.md §6). A posting-list index that
   stores selected filter columns next to the codes, or accepts a TID bitmap, has no OSS competitor.

2. **Recall you can see or target.** No extension offers a calibrated "recall target" setting. PRISM's auto
   `nprobe` is a heuristic aimed at ~0.95; VectorChord's evaluation function is preview, `vchordrq`-only and
   per-server; PRISM's `EXPLAIN (RECALL)` is unimplemented; pgvector says compare by hand. Under filters or churn
   nobody reports recall at all. RaBitQ's bounds make the rerank stage rigorous, but the probe stage (which lists)
   has no guarantee anywhere.

3. **Updates without decay or rebuilds.** HNSW: vacuum as slow as an on-disk build (#450), recall decay under
   sliding-window churn (0.93 -> 0.84, PG-V 2.0), vacuum races still being fixed in 2026. IVF family: pgvector
   IVFFlat never rebalances; PRISM has manual split only, no merge/reassign, no space reuse; ParadeDB is
   static-only; VectorChord's 1.0 notes mention freespace recycling in `vchordg` but I found no description of
   centroid maintenance for `vchordrq` [unverified]. Only AlloyDB (closed) claims automatic incremental
   maintenance. SPFresh/LIRE-style split/merge/reassign with WAL and MVCC inside Postgres is open.

4. **Rerank without paying random heap/TOAST I/O or 2x storage.** Today it is a binary choice: duplicate full
   vectors in the index (pgvector, VectorChord default: fast, but "twice the storage") or fetch from the heap,
   where anything over ~2 kB is TOASTed and costs a TID lookup plus a TOAST index probe plus chunk reads (PRISM
   architecture doc; VectorChord `rerank_in_table` "latency will increase significantly"; Google: rescoring is
   what erodes ScaNN's lead at high dimension). No index keeps a middle tier (for example 4–8-bit codes beside the
   1-bit codes) so that exact fetches shrink to about k. VectorChord has `rabitq4/8` as column types, not as an
   in-index tier [unverified that no such tier exists internally].

5. **Library-speed search that still lives in Postgres pages.** PostgreSQL-V shows 3–9x over pgvector by
   bypassing the buffer manager, but it is a prototype with its own LSM files, status-page recovery, and no
   story for physical replication/backup in what I read. PRISM's `recent_buffers` cache is the only in-page-model
   attack on buffer-mapping cost. Nobody has published how close a page-native IVF+RaBitQ index gets to Faiss
   on the same parameters; the ICDE'24 numbers are for PASE-era code.

6. **A permissively licensed, production-ready IVF+RaBitQ index.** VectorChord is AGPLv3/ELv2; PRISM is
   PostgreSQL-licensed but alpha, PG18+ only, missing filters, rebalancing, space reuse and replication testing;
   EDB/PolarDB/Lakebase/AlloyDB/Azure are proprietary.

7. **Throughput and tail latency under concurrency, published.** PRISM publishes p50 latency only and lists
   "multi-client throughput" as untested; ParadeDB's comparison is one client; VectorChord's 10K-QPS result is
   horizontal replicas. PG-V 2.0 notes IVF scans hit memory-bandwidth limits at 32 clients. No one reports p99
   under mixed read/write for the IVF+RaBitQ designs in Postgres.

8. **Intra-query parallelism and batched queries.** One backend per query everywhere; PRISM lists parallel query
   as "further out"; VectorDBBench rejects `nq > 1` for all Postgres backends; Google calls it an architectural
   limit. Large-k or high-recall probes over many lists are embarrassingly parallel and unexploited.

9. **Multi-tenant single index.** PRISM designed `(tenant_id, vector)` subtrees but did not implement them; pgvector
   says partition; pgvectorscale labels are 16-bit. Thousands of small tenants in one index with isolation is open.

10. **WAL and replica cost as a first-class metric.** Builds log the full index image; inserts into graphs log
    many pages. No extension publishes WAL bytes per insert / per build, replica lag, or uses a purpose-built WAL
    record format [unverified: I did not audit VectorChord's or PRISM's WAL code]. PRISM explicitly has not
    hardened physical replication yet.

11. **High-dimension coverage with one code path.** pgvector stops at 2,000 / 4,000; PRISM supports only
    particular sizes above 1,968 and limits inner product; VectorChord reaches 16,000 but chunks vectors across
    tuples. 3,072-d embeddings remain awkward everywhere except VectorChord.

12. **Reproducible, neutral numbers.** No Postgres extension has published standard VectorDBBench cases
    (Cohere 1M/10M, OpenAI 500K/5M) with configs; every vendor picks its own dataset, k, hardware and concurrency.
    Whoever publishes a fair, scripted comparison (including assert-free builds, storage mode, and cold cache)
    sets the reference point.

Partly filled already (not gaps): build speed and memory at 100M–1B (VectorChord 18 min / 6–12 GB; PRISM 1 h 40 min),
index size (25 GB for 100M x 768d in PRISM), cold-cache I/O (read_stream prefetch in VectorChord, PRISM, pgvector
0.9), multi-vector MaxSim (VectorChord only).
