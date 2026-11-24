# Analytical (OLAP) text search: what an embeddable kernel must expose

Research date: 2026-11-20. Scope: how analytical systems combine text search with filters, aggregations,
joins and large scans, and what our kernel (bitbm25: 64-row bitmap blocks, exact BM25, hosted by Postgres
and by DuckDB / DataFusion style engines) must expose so an OLAP host gets the most out of it.

Method: 26 Exa searches (whose results carry long extracts of the primary pages), 17 further pages
fetched in full (engineering blogs, docs, papers, source files), plus read-only inspection of
`/Volumes/ExternalData/repos/bitbm25/src`,
`/Volumes/ExternalData/repos/_ext/paradedb` (commit `383176d`, 2026-11-17) and
`/Volumes/ExternalData/repos/_ext/tantivy` (ParadeDB's fork). Nothing was built or run.

Confidence tags on every claim:

- **[V] verified**: I read the primary source in this session and it says this.
- **[L] likely**: secondary source, a sibling note in this directory, or a strong inference (marked).
- **[U] unverified**: from memory or not found.
- **[E] estimate**: my own arithmetic or prediction. Unverified until measured. Never quote as a result.

Vendor benchmarks are quoted as published. None were reproduced here.

Overlap with sibling notes: `paradedb.md` (ParadeDB internals), `pruning.md` (dynamic pruning, windowed
arrays), `features.md` (parity matrix, block-aligned columns for the Postgres host), `tin.md` (superblock
bound directory), `dictionary.md` (lexicon). This note does not repeat them; it adds the analytical-host
view and cites them where an idea depends on theirs.

---

## 1. Summary

1. Analytical systems have converged on one integration contract: **the text index is positional and
   local to the storage unit** (ClickHouse data part, Doris/StarRocks segment, Parquet file, Lance
   fragment), its result is a **row-level match set handed to the scan as a mask**, and the engine never
   reads the text column for exact token predicates. ClickHouse calls it "direct read"; it is the reason
   a 10.5-billion-row count-by-month dropped from 193 s (scan) and 143 s (bloom filter) to 0.42 s. [V:C1]
2. Everything else an OLAP engine does to avoid work (zone maps, time-range pruning, LIMIT early stop,
   dynamic filters from TopK and joins, late materialization, morsel parallelism) operates on **row
   ranges**. A kernel that can only answer "the whole segment" (ours today: `top_k`, `count`,
   `for_each_match` over whole segments, with dense per-query arrays of N/64 entries) cannot take part
   in any of it. The single most valuable primitive is a **range-restricted, lazily evaluated match and
   score scan** whose output words are bit-identical to Arrow and DuckDB bitmaps.
3. The published "search + analytics" bars are low per matched row and per query: ParadeDB facets cost
   8 to 48 ns per matching row [V:P1]; turbopuffer v3 grouped count is 521 ms p90 over 10M documents
   [V:T4]; ClickHouse answers "newest 100 matching logs" in 433 ms at 10 billion rows where a
   search-native engine takes 13 ms (vendor numbers) [V:S1]; Elasticsearch ES|QL needed until version 9.6
   to push a TopN threshold back into the scan (500 s to 5 s on 346M documents) [V:E3].
4. Filtered top-k has no robust answer in lexical engines. Lance switches to a flat scan when the
   prefilter keeps 10% or less of the rows [V:L2 for the switch, L for the value]; ParadeDB's filtered
   MAXSCORE checks the filter per candidate after scoring the strong terms [V: local code]; Lucene
   chooses the lead iterator by cost with a fixed 8x penalty for doc values [V:LU2]. I found no paper
   that studies block-max pruning under filters of varying selectivity (the vector-search literature is
   full of them). An exact, selectivity-adaptive plan is open ground.
5. On object storage every mature design reaches the same shape: a small hot footer, then about three
   dependent round trips (dictionary, postings, payload), with reads planned up front and executed by
   the host's IO layer (Quickwit warmup, turbopuffer "3 to 4 roundtrips", ClickHouse block dictionary).
   Our flat-array file needs the whole lexicon (about 158 MB on Wikipedia [E]) before the first lookup.
6. Recommended minimal primitive set (section 3): positional alignment, two-phase global statistics, a
   prepared shareable query, range-restricted masks and counts, range popcounts, pushed-down filters in
   three shapes, score bounds per range plus a shared threshold, row-order early termination, and a
   sans-IO read plan. Two laptop experiments are specified in section 5: a 10M-row TextBench slice
   against `clickhouse-local`, and a filter-selectivity sweep on the existing Wikipedia harness.

---

## 2. Findings

### 2.1 Two classes of text index in analytical systems

| Class | Systems | Granularity of the answer | What a stale or loose index costs |
|---|---|---|---|
| Coarse, "negative" (says where a token is not) | BigQuery search index: token to files, optional per-column granularity [V:W2]; Snowflake search access path: "which values of the table's columns might be found in each of its micro-partitions" [V:W1]; ClickHouse bloom skip indexes (granule level) [V:C1]; Iceberg phase-1 bloom proposal [V:I2]; Rottnest: postings point to Parquet data pages, then in-situ verification [V:R1] | file, micro-partition, granule, page | speed only: candidates are scanned and re-checked |
| Row-level, "positive" (says exactly which rows) | ClickHouse text index [V:C2,C3]; Doris and StarRocks inverted index per segment [V:D1,SR1]; Pinot Lucene index per segment [V:R2]; Lance FTS [V:L1]; Quickwit/Tantivy splits [V:Q1]; turbopuffer [V:T2] | row | correctness: must be exactly consistent with the data it indexes |

Consequences:

- Only the row-level class can answer counts from the index alone, skip the text column, and rank.
  ClickHouse: "The indexed text column is not read at all because the query is answered solely using the
  row-level information stored in the text index" [V:C2], and since 26.x "count() is answered directly
  from the index cardinality metadata ... 1 million rows matched; rows actually read: 1" [V:C4].
- The Iceberg community draws the same line. The secondary-index spec (PR #16961, open, last updated
  2026-11-12) requires that "an index snapshot must index exactly the live rows of the referenced table
  snapshot"; a compaction can invalidate every index snapshot; a `TERM` index type was only suggested
  for reservation, and a full-text index is listed as a later type "backed by a materialized view".
  [V:I1 for the PR state, L:I3 for the summary quotes]
- Our kernel is in the row-level class. Its block-id arrays (`m_blocks`, `s_rows >> 6`) are also a
  ready-made 64-row "granule" skip index for predicates it cannot answer exactly (regex, `LIKE`), the
  role ClickHouse calls "direct read with hint". [V: `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`]

### 2.2 ClickHouse text index (GA in 26.2)

Sources: [C1] GA announcement, [C2] object-storage design post, [C3] docs, [C4] 2026 user-council deck,
[C5] ClickHouse vs Elasticsearch post, [C6] TextBench README.

- **Scope.** "It is not a relevance engine and does not implement scoring models such as TF IDF or BM25"
  [V:C1]. Phrase search with positions is an experimental opt-in (`support_phrase_search = 1`, a `.pos`
  file) [V:C3]; a third party measured 2.5x index size and +25% ingest time for it [V:S1].
- **Per part, positional.** Three files per data part: sparse dictionary index (kept in memory),
  dictionary blocks, posting lists. Postings are row numbers within the part. The index uses "an infinite
  granularity (100 million)" so one index covers the whole part. [V:C2,C3]
- **Dictionary for object storage.** FST replaced by sorted, front-coded blocks ("many small random
  reads ... become incredibly inefficient when the index is stored on object storage"). The blog says
  blocks of 512 tokens; the current docs say `dictionary_block_size` default 8192. "A block scan is about
  as fast as a point lookup in the block - the runtime is dominated by the latency to make a request".
  [V:C2,C3]
- **Posting representations** (blog): roaring bitmap above 12 row ids, varints for 7 to 12, and 6 or
  fewer row ids embedded in the dictionary entry in place of the posting offset. Measured on 21.79 and
  25.51 billion distinct tokens: 94.5% and 90.2% of tokens occur in six rows or fewer, median cardinality
  2 and 1, only 3% and 6.1% exceed 12. [V:C2] The docs now list `posting_list_codec` default `pfor`
  (delta + patched frame of reference), `posting_list_block_size` default 1,048,576 rows with per-block
  min/max row id, and the deck says "posting lists are now decoded lazily, at packed-block granularity,
  instead of being eagerly materialized into bitmaps" with the v2 format as default. [V:C3,C4] So the
  format moved from roaring to lazily decoded packed lists between 26.2 and 26.8.
- **Three execution modes**, chosen per predicate [V:C2,C3]:
  1. Direct read: `hasToken`, `hasAnyTokens`, `hasAllTokens` (and `hasPhrase` with positions). The
     engine builds a virtual boolean column per read range from the postings (AND/OR across terms), and
     rewrites the query to `PREWHERE virtual_column = 1`. The text column is never read.
  2. Direct read as hint: `LIKE`, `startsWith`, `endsWith`. The index narrows candidates, the original
     predicate re-checks. Used only if the estimated match count (from dictionary cardinalities, no
     posting reads) is at most `text_index_hint_max_selectivity` = 20% of the part's rows.
  3. Classic skip index: regex and multi-search; granule-level skipping, then decompress and scan.
- **Streaming.** Since 25.9 index reads happen "together when scanning the data. Queries start faster
  and can finish earlier, e.g., when LIMIT is reached" (`use_skip_indexes_on_data_read`). [V:C4]
- **Merges** remap posting row numbers "using the row-id mapping produced during the main part merge,
  so the original text columns do not need to be read again"; cost "scales with the size of the index
  itself, not with the size of the original text data". [V:C2]
- **Numbers.** GitHub events, 10.5 billion rows, 32 cores, count of a token by month: 193.0 s scan,
  143.3 s with a bloom filter (80% of granules pruned), 0.422 s with the text index (334.9M rows
  processed). Insert throughput about -50% with the index. [V:C1] Hacker News 27M rows: a token in 90%
  of rows went from 1.6-2.2 s to 0.43-0.6 s cold and 0.026-0.06 s hot once row-level direct read
  replaced granule filtering. [V:C7]
- **TextBench** (ClickHouse's own benchmark, 1B/10B/50B OpenTelemetry log rows, m6i.8xlarge, 32 vCPU):
  nine queries, each a token search followed by filter, count, GROUP BY service, hourly histogram, or
  newest-100 fetch. Total hot runtime ClickHouse / Elasticsearch: 0.68 s / 1.78 s at 1B, 4.54 / 7.89 at
  10B, 20.3 / 34.2 at 50B; cold 1.54 / 9.55, 7.41 / 30.6, 26.2 / 111.4. Inverted index size at 1B rows:
  10.15 GiB vs 68.37 GiB. Their own reading: "the more the workload shifts from pure retrieval toward
  search + analytics ... the stronger ClickHouse's advantage becomes". [V:C5,C6]
- **Join-side pruning.** "The right table is an index": build-side keys become an index condition on
  the probe table; 100M rows joined to 100 rows: granules read 12,216 to 100, 0.177 s to 0.022 s. [V:C4]

### 2.3 Doris, StarRocks, Pinot

- **Doris**: CLucene index in a sibling `.idx` file per segment; "each row in the segment maps 1:1 to a
  CLucene DocID, so the index never has to maintain a separate row-to-doc table"; predicates become
  posting-list set operations and "hand a row bitmap to the scanner"; composes with zone maps and bloom
  filters. BM25 arrived in 4.0 but only in one plan shape: `score()` in the select list, a `MATCH_*` or
  `SEARCH` predicate, and a single `ORDER BY score LIMIT N`. Docs warn that a predicate matching 80% of
  rows gains nothing. [V:D1,D2]
- **StarRocks**: CLucene since 3.3 (shared-nothing only); since 4.1 a built-in implementation "on top of
  bitmap index" that also works on shared data. Only `MATCH`, `MATCH_ANY`, `MATCH_ALL` filters. Bitmap
  indexes are used adaptively: only when the values in the filter are under 1/1000 of the column's
  cardinality (`bitmap_max_filter_ratio`), because loading the index must pay for itself. [V:SR1]
- **Pinot on Iceberg** (arXiv 2611.11031, 2026-11-08): one Parquet data file is one segment; "the source
  file is the forward index"; Lucene text index built beside it; Iceberg v3 deletion vectors applied at
  query time. BM25 needed a **statistics phase**: `TEXT_SCORE_STATS` reads only index metadata, the
  broker sums document frequencies and token counts across segments, and `TEXT_SCORE` scores with the
  merged statistics, "because one file is one segment, per-segment IDF would make scores incomparable
  across files". 277M products, one 16-vCPU node: 635 BM25 searches/s under 180 ms p99 for
  brand-scoped queries. [V:R2]

### 2.4 Object storage: Lance, turbopuffer, Quickwit

- **Quickwit** [V:Q1,Q2,Q3]: a split is one immutable Tantivy index in one object, with a footer
  holding file ranges and a "hotcache" (under 0.1% of the split, about 10 MB for a 15 GB split of 10M
  documents; opening a split takes about 60 ms on S3). Leaf search is IO then CPU: fetch hotcache;
  "warmup": for each term fetch the posting-list byte range, then the posting list, plus positions and
  columns if needed; then run the query in memory; then fetch documents. So a term query is footer,
  dictionary, postings, documents: four dependent steps, three if the footer is cached. On 23 TB with
  no cache every query fetched every split's hotcache (715 GETs, 6.45 GB); with hotcaches cached one
  searcher answered a term query in under a second with about 2,000 GETs ($0.0008). Split pruning by
  time range and by the current worst top-k hit (`CanSplitDoBetter`). A per-(split, term) negative cache
  exists because "a required term's absence in a split is immutable" [V:Q4].
- **turbopuffer** [V:T1,T2,T3,T4,T5]: S3 GET p50 63 ms, p99 78 ms; "the 3-4 required roundtrips for a
  cold query often take as little as ~400ms"; hot p50 14 ms on 1M documents. FTS v2 postings are KV
  blocks of about 256 postings (128 to 512), bit-packed, 741M postings/s decode on one core; index
  size on 40M MS MARCO fell from 51.6 GiB to 5.22 GiB. Vectorized block-max MAXSCORE. In v3 (rolling out
  since 2026-11-16) every query is a vectorized operator pipeline: filter bitmaps are built "a page at a
  time", grouped count over 10M documents with 1,000 groups is 521 ms p90 (50x faster than v2), an
  order-by with a dynamic filter is 95% faster, and one object-storage round trip was removed from cold
  FTS by fetching corpus statistics concurrently with postings instead of during planning. Their
  stated principle: "doing more work, predictably, is faster than doing less work, unpredictably".
- **Lance** [V:L1,L2,L3]: native FTS (no Tantivy) with compressed 128-document blocks and block-max
  WAND (PR #3720, 2025). The prefilter is a row-id mask tested per WAND candidate (`mask.selected`);
  when the mask selects at most `FLAT_SEARCH_PERCENT_THRESHOLD` percent of documents it runs a flat
  search over the mask's rows instead (the comparison is in `wand.rs` [V]; the default of 10 is from a
  secondary description of the code [L]). Scores are computed per partition and the top-k re-scored
  with statistics over all partitions. The 2026 v3 work (256-document blocks, impact skip data, PR
  #7466 and #7602) reports on 200M documents: OR top-10 0.025 s and 318 QPS warm, and it quantizes
  document lengths to a byte, measuring a top-k overlap against exact scoring of 98.1% (phrase) and
  89.7% (3-word AND) on their corpus. Exact lengths cost 800 MB at 200M documents.

### 2.5 Elasticsearch and Lucene

- **Doc-values skippers** (Lucene 10.0): a hierarchical min/max index over a column: base blocks of
  4,096 documents, eight per parent, up to four levels (about 2 million documents at the top), under
  0.1% of the column's size. Used for range queries, for sort pruning ("any document with a sort value
  lower than the bottom document in the list can be skipped") and for ordinal ranges. "If the values are
  randomly distributed across documents ... the skipper index will be pure overhead." [V:LU1]
- **Columnar index modes** (Elasticsearch 9.5, technical preview): fields stored once as doc values,
  not indexed by default; text fields keep their inverted index; relies on bulk doc-value reads and
  skippers, and therefore on index sorting. [V:E1]
- **ES|QL**: a vectorized engine of pages and blocks over Lucene. If every condition has a Lucene
  equivalent and the sort is pushable, `LuceneTopNSourceOperator` emits only k rows; "the moment we have
  a filter condition that is not pushed down" it falls back to `LuceneSourceOperator`, which "will
  output all docs that match the query string" for the engine to filter and sort [V:E2]. TopN pushdown
  is capped at 10,000 [V:E4]. Version 9.6 added "min-competitive TopN": the TopN heap's worst value is
  pushed down to Lucene dynamically and shared across parallel drivers; 346M log documents, a wildcard
  filter and a top 500 by timestamp: about 500 s to about 5 s on one node. Currently only for
  `@timestamp` sorts. [V:E3]
- **Sort optimization history** (2021): numeric sorts were accelerated with BKD cell min/max (up to
  35x), but "only work if you don't need to track the exact number of total hits ... and the request
  doesn't contain aggregations". [V:E5]
- **Lead-iterator choice**: `IndexOrDocValuesQuery` uses the index structure "when we need a good lead
  iterator that will be almost entirely consumed" and doc values "in the case that another part of the
  query is already leading iteration"; since Lucene 7.1 the range cost must be more than 8x the lead
  cost for doc values to be used. An open 2026 issue calls the 8x "arbitrary" and predating skippers.
  [V:LU2,LU3]

### 2.6 The vectorized-engine machinery a kernel must plug into

- **Dynamic filters from TopK and joins.** DataFusion 50: the TopK operator updates a
  `DynamicFilterPhysicalExpr` that the scan uses to skip files, row groups and rows; ClickBench Q23
  (a `LIKE` filter, `ORDER BY EventTime LIMIT 10`) up to 22x faster with late materialization; a hash
  join with a min/max dynamic filter 2.5 s to 0.1 s. The filter is pushed, not polled: "the scan path
  has minimal locking and the write path (e.g. the TopK operator) is responsible for updating the
  filter". [V:DF1] Snowflake does the same with a "boundary value" against micro-partition min/max:
  top-k queries are 5.55% of all SELECTs, the average pruning ratio where it applies is about 77%, and
  join pruning removes 79% of probe-side micro-partitions. Snowflake's LIMIT pruning needs "fully
  matching" partitions, found by a second pruning pass with the inverted predicate. [V:SN1]
- **Late materialization.** arrow-rs evaluates predicates column by column and carries a `RowSelection`
  through the decode; it now has two representations, run-length selectors and a bitmask, chosen by
  average run length (threshold 32) [V:AR1]. Since 2026-07-24 `RowSelection::from_boolean_buffer` lets
  a caller hand in a bitmap directly: "the practical benefit is for integrations that already have a
  row-level bitmap"; a scattered selection costs about 11.2 bytes per input row as selectors and 1 bit
  as a mask [V:AR2]. DataFusion's `ParquetAccessPlan::try_new_from_overall_row_selection` splits a
  file-level selection into per-row-group skip / scan / selection [V:DF2]. DuckDB rewrites top-N into
  `rowid IN (SELECT rowid ... LIMIT)` on top of a row-id filter pushdown (2.1 s to 0.01 s on a lineitem
  top-5; triggered only for limits of 50 or less when merged) [V:DK2].
- **Decode dominates.** In DataFusion's ClickBench Q22 profile: decompress 206 ms, decode 117 ms, apply
  filter 22 ms [V:DF3]. Selection pushdown onto bit-packed values with PEXT/PDEP makes a Parquet select
  up to 10x faster and Spark TPC-H queries 1.1x to 5.5x faster [V:SP1]. The mask is the cheap part;
  what it saves is decode.
- **Mask or selection vector.** Ngom et al. (DaMoN 2021): selection vectors win at selectivity up to
  about 0.15; beyond that bitmaps with SIMD kernels are 3x to 11x faster; without hand-written SIMD
  bitmaps win beyond 0.35; "supporting both representations and dynamically choosing between them
  results in better performance". Bitmap intersection is one AND; selection-vector intersection is a
  sorted-set merge. [V:FR1] Converting a bitmap to indexes costs about 3 to 6.5 cycles per set bit with
  a trailing-zero loop; SIMD table decoders reach 0.4 to 3 cycles at densities of 1/8 and above and
  gain nothing on sparse bitmaps (Skylake) [V:BD1,BD2].
- **Layouts match ours.** DuckDB: `validity_t` is `uint64_t`, bit `i` tested as
  `entry & (1 << idx_in_entry)`; `STANDARD_VECTOR_SIZE` 2048; `sel_t` is `uint32_t` [V:DK1]. Arrow:
  validity bitmaps use least-significant-bit numbering, with 64-byte padding recommended [V:AW1]. So an
  array of our little-endian u64 block masks is, byte for byte, an Arrow boolean buffer and a DuckDB
  validity mask; one DuckDB vector is 32 of our blocks, one ClickHouse granule (8,192 rows [V:C3]) is
  128, one Lucene skipper block is 64. This settles the question left open in `features.md` section
  2.12. (DuckDB filters travel as selection vectors, not masks, so a conversion is still needed there.)

### 2.7 Lakes and warehouses

- **Rottnest** (ICDE 2025): indexes beside Parquet files on object storage, maintained lazily
  ("consistent on demand": new files are indexed later and brute-force scanned meanwhile); postings
  point to data pages, not rows, to keep the index small; indexes are split into "components" so one
  access fetches several dependent nodes; targets "latencies of just a few seconds". [V:R1]
- **Puffin** is a container of blobs with offsets and lengths, snapshot id and sequence number [V:I4];
  Iceberg v3 deletion vectors are positional per data file [L:R2,I3]. A kernel segment per data file
  with row = file position composes with deletion vectors by one bitmap conversion [E].
- **Snowflake / BigQuery** search indexes are coarse (section 2.1); their `SEARCH` functions are
  boolean token predicates (BigQuery: all terms; Snowflake: OR, AND, PHRASE, EXACT modes). [V:W1,W2,W3]

### 2.8 Filtered top-k as engines do it today

| Engine | Mechanism | Source |
|---|---|---|
| Lance | mask tested per WAND candidate; flat search over the mask when it keeps 10% of rows or fewer | [V:L2 logic, L threshold value] |
| ParadeDB / Tantivy fork | A term union with a constant-score filter runs `block_maxscore_filtered` (or a filtered block-WAND). Per outer window (8,192 doc ids or more) it skips if the filter docset is empty in the window. Otherwise, with two or more strong terms, it accumulates their scores for every candidate in the window and only then calls `filter.seek_danger(doc)` per candidate (with one strong term the filter is tested first). The threshold rises only from candidates that pass | [V: `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_maxscore.rs` lines 49-219; `boolean_weight.rs` lines 1176-1225] |
| ParadeDB (planner) | filters on indexed columns run inside the index scan; since 0.25.5 a Postgres bitmap index scan on another index (GiST, ltree) can supply candidates; for vectors a cost model picks `Pre { uses_fast_fields }` or `Post { estimated_selectivity }` once at plan time | [V: `docs/reference/filtering/*.mdx`, `basescan/src/postgres/customscan/basescan/vector_cost.rs`] |
| Lucene | conjunctions lead with the cheapest clause; `IndexOrDocValuesQuery` 8x rule | [V:LU2] |
| ES|QL | all-or-nothing pushdown until 9.6 (section 2.5) | [V:E2,E3] |
| Our kernel | excluded-rows bitset ANDed into every candidate block before the bound heap is built, so blocks with no surviving row are never scored; bounds are not tightened by the filter; no filter-driven plan; the Postgres `Cursor` re-runs top-k with k doubled | [V: `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` `blocks`, `search_into`, `Cursor`] |

I searched for academic work on block-max / MaxScore pruning under attribute filters and found none;
results were dominated by filtered vector search (JAG, SIEVE, Grant), where robustness across
selectivity is the stated open problem [V: search results, absence is weak evidence]. The closest
lexical classics are faceted-search papers (section 2.9) and threshold algorithms for rank joins.

### 2.9 Aggregations and facets over matches

Published costs (my division for the per-row figures):

| System | Workload | Time | Per matching row |
|---|---|---|---|
| ParadeDB 0.22+, Hacker News 46M [V:P1] | terms facet + top-k, 4.74M matches | 227 ms (108 ms MVCC off) | 48 ns (23 ns) |
| same | 27.7M matches | 799 ms (362 ms) | 29 ns (13 ns) |
| same | 45.9M matches (all) | 1,054 ms (363 ms) | 23 ns (7.9 ns) |
| same, "manual" SQL faceting | 4.74M / 27.7M matches | 1,744 ms / 9,695 ms | 368 ns / 349 ns |
| turbopuffer v3 [V:T4] | count grouped by a 1,000-value string, 10M docs, p90 at 8 QPS | 521 ms | 52 ns per doc |
| Postgres + roaring bitmaps per facet value [V:F3] | 351 facet values, 60.8M matches of 100M | 1,057 ms (32 s naive SQL) | 17 ns |
| SereneDB vs ClickHouse, 10B logs, 32 vCPU, medians (vendor) [V:S1] | group-by family | 1.29 s vs 2.61 s | n/a |

Methods in the literature and in engines:

- Per matching document, look up its values in a columnar store and bump counters (Lucene facets,
  Tantivy aggregations collecting blocks of 64 doc ids: `COLLECT_BLOCK_BUFFER_LEN = 64`
  [V: `/Volumes/ExternalData/repos/_ext/tantivy/src/docset.rs`], ParadeDB `pdb.agg` [V:P1]).
- Per facet value, intersect its bitset with the match set and count (Solr's method). Dash et al. (CIKM
  2008) compare both: the per-value method wins when values are compressed and a "bitset tree" prunes
  values that cannot intersect; on their largest set it ran "at least two to three times as fast as
  Solr and orders of magnitude faster than" the per-document store method (disk-bound, 2008 hardware).
  [V:F1]
- Complements: when the match set is nearly everything, count the complement and subtract from cached
  totals (Lucene facet user guide). Sampling, then exact counts for the top values only. [V:F2]
- Bit-sliced indexes: SUM over a match bitmap as a weighted sum of popcounts per bit slice; top-k by
  value by walking slices from the most significant [V:F4 Hologres BSI docs; classic O'Neil and Quass
  1997, cited in `features.md`].

### 2.10 Benchmarks that define the bar

- **TextBench** (ClickHouse, Apache-2.0, public Parquet on S3): nine log queries; table sorted by
  `(ServiceName, Timestamp)`; text index on `Body` only. [V:C6]
- **SearchBench** (SereneDB, extends TextBench): 92 queries in five families: count, top-k by BM25,
  group-by, top-k by time ("log tailing"), join; crossed with term, AND, OR, minimum-should-match,
  phrase, proximity, prefix, regexp, wildcard, fuzzy, negation, time windows and term frequency classes.
  Vendor-published medians at 10B rows (32 vCPU), SereneDB vs sorted ClickHouse: count 106 ms vs 2.41 s;
  group-by 1.29 s vs 2.61 s; top-k by time 13 ms vs 433 ms; top-k BM25 194 ms vs not expressible.
  SereneDB growth from 100M to 10B rows: top-k by time 1.25x, top-k BM25 10.8x, count 13.2x, group-by
  64x. ClickHouse cannot express 22 of 92 (no BM25, no proximity) and runs prefix, regex, wildcard and
  fuzzy as scans. Their observation: ClickHouse's sorting key "is worth more than the text index" on
  this workload. [V:S1, vendor numbers]
- **ParadeDB vs TIN with non-text predicates** (Hacker News 28.7M, 8 clients): filtered COUNT 777 vs 78
  QPS; filtered top-10 by BM25 820 vs 71; top-10 most recent 378 vs 17. [L: `paradedb.md` F1.4, which
  cites https://www.paradedb.com/blog/opening-a-closed-tin-part-2] At 8 clients, 378 QPS is about 21 ms
  per query [E].

### 2.11 Local facts about our kernel that matter here

All [V] from `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` unless marked.

- Public query surface: `top_k(segs, q, k)`, `top_k_exhaustive`, `count`, `for_each_match(segs, q,
  f(id))`, `Cursor` (re-runs top-k with k doubled), `merge`. A segment view is `(&Index, &[u64])`: the
  index and an excluded-rows bitset of exactly `rows.div_ceil(64)` words.
- No way to restrict a query to a row range, to get the match set as words, to supply statistics from
  outside (`prepare` sums df over the segments it is given), to share a threshold, or to get row
  positions back (results are host ids from the 8-byte `ids` array).
- A flat OR allocates `vec![0f32; n_blocks]` and `vec![0u64; n_blocks]` per query per segment and then
  scans all `n_blocks` (`or_blocks`). That is 12 bytes per block: 0.87 MB at 4.64M rows, 28 MB at 150M,
  188 MB at 1 billion, 1.9 GB at 10 billion [E arithmetic]. Every OR, however rare its terms, pays this
  floor; `pruning.md` Idea 4 proposes windows of 4,096 blocks for cache reasons, and the analytical
  host needs the same change for a different reason (section 3, P4).
- Each visited block is scored with `seek(t, &mut (0, 0), b)`: a binary search from scratch per term.
- The excluded-rows bitset is applied to all candidate blocks before the heap is built (`blocks`), so
  pre-filtering by mask already exists; the stored bound is not adjusted.
- `count` of a single term with no exclusions is answered from df (as ClickHouse does from dictionary
  cardinality).
- `merge` rebuilds postings by replaying them through a row remap, without re-tokenizing: the same
  shape as ClickHouse's index merge.
- The file is 17 flat sections; a term lookup is a binary search over `lex_off`/`lex_bytes` and then
  three `usize` start arrays. With about 40 bytes of per-term overhead (project brief) and 3.96M terms
  that is about 158 MB that must be resident before the first lookup [E].

---

## 3. What the kernel must expose: the minimal primitive set

"Exists" refers to `/Volumes/ExternalData/repos/bitbm25/src` today.

| # | Primitive | Why (who does this in production) | Exists |
|---|---|---|---|
| P1 | **Positional alignment**: a segment's row number is the host's row position in its storage unit; the `ids` array becomes optional (absent = identity); results can be returned as (segment, row) | ClickHouse part offsets, Doris 1:1 DocID, Pinot one file one segment, Lance row addresses (2.2-2.4) | no (ids mandatory, results are ids) |
| P2 | **Two-phase statistics**: `term_stats(query) -> (rows, total_len, df[])` per segment from the lexicon and header only; `prepare(query, merged_stats)` | Pinot `TEXT_SCORE_STATS`, Lance re-scoring across partitions, Elasticsearch DFS phase (2.3, 2.4) | partly (statistics are query-time already; no external entry point) |
| P3 | **Prepared query**: immutable, `Sync`, shared by all workers; per-thread cursors and scratch only | morsel-driven engines; ParadeDB parallel workers | no |
| P4 | **Range-restricted match scan**: `matches(seg, block_range, filter) -> &[u64]` (LSB-first words), `count(range)`, optional `rows: &[u32]` output when sparse; cost O(log + entries in range), no whole-segment arrays | ClickHouse virtual column per read range and lazy decoding; arrow-rs `RowSelection::from_boolean_buffer`; DataFusion `ParquetAccessPlan`; DuckDB vectors (2.2, 2.6) | no |
| P5 | **Range popcounts**: `popcount_ranges(matches, ranges[]) -> counts[]` | GROUP BY on a sort-key prefix and time histograms on ordered rows without reading a column (idea 4) | no |
| P6 | **Pushed-down filter in three shapes**: bitmap words, sorted row list, row ranges; plus `estimate(query) -> (lower, upper)` from df for the host optimizer | Lance mask and flat search; ParadeDB external-index candidates; ClickHouse 20% hint rule from dictionary cardinalities (2.2, 2.8) | partly (full-length exclusion bitset only) |
| P7 | **Score bounds per range and a shared threshold**: `score_bound(range) -> f32`, an atomic minimum-competitive score read and written by kernel and host, and `scores(rows) -> f32[]` for probing | ES|QL 9.6, DataFusion dynamic filters, Snowflake boundary value, ParadeDB's atomic threshold in shared memory [V: `/Volumes/ExternalData/repos/_ext/paradedb/index_read/src/postgres/shared_threshold.rs`], ES|QL `LuceneQueryScoreEvaluator` [V:E6] (2.5, 2.6) | no |
| P8 | **Row-order early termination**: first / last k matches of a range in row order; best-first over host-supplied zone maps | log tailing; Lucene index sort and skipper sort pruning (2.5, 2.10) | no |
| P9 | **Sans-IO read plan**: `plan(query) -> byte ranges`, then resume with the bytes; hot footer; bound-first streams | Quickwit warmup, turbopuffer round-trip budget, ClickHouse block dictionary (2.2, 2.4) | no (needs the whole file mapped) |

What an analytical host should **not** get from the kernel: columns, joins, hash aggregation, sort.
The host owns them and receives masks, ranges, counts and bounds. Kernel-owned columns (`features.md`
Idea 5, `paradedb.md` Idea 5) are for the Postgres host, where nothing else is columnar.

---

## 4. Ideas for our kernel

Ranked by expected value. Every "expected gain" is [E] until an experiment in section 5 confirms it.

### Idea 1. The scan contract: range-restricted, positionally aligned masks (P1, P3, P4)

**Mechanism.** A query is prepared once (terms resolved per segment, idf from supplied statistics).
A worker asks for a block range `[a, b)` of one segment. For each term the kernel seeks its singles and
multis to block `a` (binary search the first time, then a remembered cursor, so consecutive ranges cost
O(1) to enter), walks entries until block `b`, and evaluates the query's AND/OR/NOT tree per block into
caller-provided words. An optional filter (words, rows or ranges) is ANDed in. Nothing is sized to the
segment. The words are handed to the host unchanged: an Arrow `BooleanBuffer`, a DuckDB validity-layout
array, or converted to a selection vector when fewer than about 1 in 8 bits are set (DaMoN crossover
0.15 to 0.35; arrow-rs switches at an average run of 32).

**What the host then does for free** (all verified patterns): skips ranges by its own zone maps and
partition pruning before calling the kernel; stops calling when a LIMIT is satisfied; applies the mask
before decoding other columns (where the time goes: 323 ms of decode against 22 ms of filter in
DataFusion's profile [V:DF3]); runs ranges on all cores.

**Expected gain.** (a) A query confined to a fraction f of the row space costs about f of the full
query plus one binary search per term: about 48x for TextBench's 30-minute windows over a day (2.08%).
(b) Removes the O(N/64) floor of the current OR path (28 MB of scratch per query at 150M rows [E]).
(c) Counts and aggregations scale with cores because ranges are independent.

**Prior art.** ClickHouse direct read and streaming index reads [V:C2,C4]; Lucene's windowed bulk
scorers; Tantivy fork's `DocSetBatch::Bitmap` of sixteen u64 words per 1,024-doc window
[V: `/Volumes/ExternalData/repos/_ext/tantivy/src/docset.rs`]. Not novel as an idea; what is specific
to us is that the stored representation is already the wire representation (no decode step between
posting and mask for multi entries).

**Smallest experiment.** Section 5, E1.

**Extrapolation.** Work is the number of block entries of the query terms inside the requested ranges,
which can be counted from the block-id arrays without running anything. Fit it at 1M, 3M, 10M rows and
check linearity; 150M and 1 billion follow from the same count. Wall time per entry is hardware
(report it for the M4 and re-measure one point on x86 and Graviton).

**Risks / hostile reviewer.** "ClickHouse already does this." True for filters; it has no ranking, and
its mask is a byte per row built by decoding packed lists. "Positional indexes die at compaction." The
Iceberg thread says exactly this about positive indexes [L:I3]; the answer is the one ClickHouse uses:
merge the index with the host's row remap (our `merge` already replays postings through a remap).

### Idea 2. Selectivity-adaptive exact filtered top-k (P6)

**Mechanism.** Three plans and one bound refinement, chosen inside the kernel from numbers it already
has: E = block entries of the query terms (from the lexicon), F = rows passing the filter (popcount or
host estimate), and the filter's shape.

1. Dense filter (roughly F/N above a few percent): today's bound-ordered traversal, plus
   **filter-aware bounds**: a term adds its bound to a block only if the term's row mask intersects the
   filter in that block. For singles (most entries) this is an exact test of one row. Rank-safe,
   because a term with no surviving row in a block contributes zero there.
2. Clustered filter (row ranges, such as a time window on ordered data): Idea 1's range restriction.
3. Sparse filter (F below about E x c_acc / (m x c_probe), where m is the number of terms and the two
   constants are the per-entry accumulate cost and the per-row probe cost; my guess is F < E / (50 m)
   [E]): **filter-driven**. Walk the filter's rows in order, gallop each term's entries forward to the
   row's block, score the surviving rows exactly, keep a heap. No bounds are needed.

All three compute exact scores for every row that can enter the top-k, so the result is identical to
`top_k_exhaustive` over the filtered rows.

**Why it could win.** ParadeDB scores before it filters and its threshold rises only with passing
candidates (2.8); Lance has one hard switch at 10%; nobody adjusts bounds for the filter. The plan
choice needs no statistics beyond df and a popcount.

**Expected gain.** At 0.01% to 0.1% selectivity, 10x to 100x over a postings-driven plan; at 1% to 30%,
fewer scored blocks from filter-aware bounds (size unknown, measure); never more than about 1.3x off
the best single plan.

**Smallest experiment.** Section 5, E2.

**Extrapolation.** The crossover is a ratio of work counts (F x m against E), so it is scale-free in
relative terms; verify at 1M and 4.64M rows that the measured crossover moves as the formula says.

**Risks / hostile reviewer.** "A dense filter bitmap is N/8 bytes: 18.75 MB at 150M rows." Hosts send
ranges or row lists for selective filters and words per range otherwise. "Filter-aware bounds add a
load and an AND per entry." Measure the dense, unfiltered regression; kill the refinement if it costs
more than 5% there.

### Idea 3. Row-order early termination: log tailing in O(k / density) (P8)

**Mechanism.** When the host declares that row order is the wanted order (append-ordered logs, a table
sorted by time within a key, ctid order on insert-only tables), "newest k matching rows" are the last
k set bits of the match set. Evaluate ranges from the end backwards (AND: walk the rarest term's
entries in reverse and seek the others in reverse; OR: reverse merge) and stop at k. When order is only
approximate, take per-range min/max of the sort column from the host (or store 16 bytes per 4,096
rows), visit ranges best-first by max, evaluate matches lazily in each (Idea 1), read the column for
the matches, and stop when the next range's max is below the heap's minimum. This is Lucene's skipper
sort pruning and the DataFusion / Snowflake / ES|QL dynamic filter, applied at our block granularity
with the text predicate evaluated lazily.

**Expected gain.** Work is about k divided by the match density, independent of N: 100 newest rows of
a term in 1% of rows is about 10,000 rows, 156 blocks [E]. Published times for this shape: SereneDB 10
to 13 ms flat from 100M to 10B rows, sorted ClickHouse 14 ms at 100M and 433 ms at 10B [V:S1 vendor];
ParadeDB about 21 ms per query at 8 clients on 28.7M rows, TIN about 470 ms [L, E]. Tens of
microseconds in the kernel is plausible [E].

**Smallest experiment.** Part of E1 (three tailing queries), plus the same three on the Wikipedia
harness against Tantivy `order_by_fast_field` and ParadeDB's Top K scan.

**Extrapolation.** Count blocks visited at 1M, 3M, 10M rows; the prediction is a flat line for fixed
density, as SereneDB's 1.25x from 100M to 10B suggests is achievable.

**Risks / hostile reviewer.** Worst case (an AND of two common terms that almost never co-occur) is
the full AND. In Postgres, updates break ctid order and visibility must be rechecked, so the scan must
be resumable. Sorting by an arbitrary uncorrelated column gets nothing from zone maps ("pure overhead"
per Lucene [V:LU1]); say so.

### Idea 4. Aggregation over matches: range popcounts first, selected histograms second (P5)

**Mechanism.**

1. **Range popcount.** If the group key is a prefix of the host's sort key, or a time bucket on rows
   ordered by time within that prefix, every group is a contiguous row range and its count is the
   popcount of the match words in that range. No column is read. On a table sorted by `(ServiceName,
   Timestamp)` this covers all four TextBench aggregation queries (GROUP BY service; hourly histogram).
   The host supplies the range boundaries from its sparse primary index.
2. **Selected histogram.** Otherwise, per 64-row block: take the block's dictionary codes (u8 or u16,
   from the host as an Arrow buffer or from a kernel column in Postgres), compact the selected codes,
   and bump counters in four interleaved tables. Dense blocks use SIMD compaction, sparse ones a
   trailing-zero loop.
3. **Complement** when more than half the rows match [V:F2 for the idea].
4. **Per-value block bitmaps** (a facet value stored as a zero-weight term, Solr's method) only for
   sparse, multi-valued or clustered attributes, where the sum of the values' block entries is small.

**Expected gain.** Path 1 costs nothing beyond the count. Path 2 at 1 to 2 ns per matching row [E],
against 8 to 48 ns published by ParadeDB and 17 to 52 ns elsewhere (table in 2.9).

**Smallest experiment.** E1 covers path 1. For path 2: three synthetic columns on the 4.64M Wikipedia
rows (16 clustered values; 100 random; 10,000 random as u16), match densities from 0.01% to 60%,
report ns per matching row against Tantivy terms aggregation, ParadeDB `pdb.agg` in Docker, and DuckDB
fed a positional mask versus an `id IN (...)` semi-join.

**Extrapolation.** Cost is (matching rows) x (ns per row) for path 2 and (N/64 words) x (popcount cost)
for path 1, both linear with constants measured once. Report the constants per architecture; AVX-512
has byte compaction, NEON needs table lookups, so the M4 figure is an upper bound for x86 [U].

**Risks / hostile reviewer.** "Counters for 10,000 groups do not fit in L1; high cardinality needs a
hash table": true, hand high-cardinality keys to the host. "MVCC": ParadeDB's own numbers show
visibility checks cost 2x to 3x; in Postgres the mask must be intersected with visibility first
(`features.md` Idea 6).

### Idea 5. Score zone maps and a shared threshold: make BM25 look like a sorted column (P2, P7)

**Mechanism.** For each host range (row group, granule), expose an upper bound of the query's score:
the maximum over the superblocks in the range of the summed per-term bounds (needs per-term maxima at
a coarser level, shared with `tin.md` Idea 2 and `pruning.md`). The host treats `[0, bound]` as the
min/max statistics of a virtual `_score` column. Its existing TopK dynamic filter then prunes ranges,
its own filters and joins stay where they are, and a monotone blend with real columns (recency or
popularity boost) gets a bound by interval arithmetic on two zone maps. One atomic minimum-competitive
score is read by the kernel at block boundaries and written by whoever owns the heap. `scores(rows)`
covers the case where text is not the driving scan (after a join, or a very selective filter): the
filter-driven plan of Idea 2 exposed as a function.

**Why.** ES|QL shows the cliff when this is missing: one non-pushable predicate turned a top-k into
"emit every match", and min-competitive pushdown gave 100x [V:E2,E3]. With bounds as statistics the
host does not need to know what BM25 is.

**Expected gain.** Host-side filtered, joined or blended top-k at a cost proportional to the ranges
visited instead of to the matches; near-linear parallel scaling of top-k with a shared threshold.

**Smallest experiment.** In a Rust harness, simulate a TopK operator over row groups of 122,880 rows
(DuckDB's row-group size [L]) with a predicate the kernel cannot see and `ORDER BY score LIMIT 10`;
count row groups scanned and rows scored with and without bounds, and with 1, 4, 8 threads sharing the
threshold.

**Extrapolation.** Pruning ratio as a function of rows per range and term count; more ranges at 150M
rows means a higher threshold earlier, so the laptop ratio is a lower bound.

**Risks / hostile reviewer.** Summed coarse maxima are loose for multi-term queries; if under 30% of
ranges are pruned for 3-term queries at 4.64M rows, drop it and keep only the shared threshold.

### Idea 6. Sans-IO, bound-first layout: three round trips cold, bytes proportional to work (P9)

**Mechanism.** (1) A hot footer of at most about 1% of the segment: header, section table, a sparse
lexicon index with one key per dictionary block, statistics, and offsets of the coarse bound
directory. (2) Front-coded dictionary blocks that carry each term's metadata and, for tiny document
frequencies, its postings inline (ClickHouse: six or fewer rows covers 90% to 94.5% of tokens [V:C2]).
(3) Per-term streams ordered as coarse bounds, then block ids with block bounds, then masks, then term
frequencies, so a prefix read serves pruning and a count never touches frequencies. (4) Lengths read
per visited block. (5) An API in two steps, `plan(query) -> ranges` and `resume(bytes)`, so the host's
cache and IO stack performs the reads and the kernel never blocks (Quickwit's warmup, turned inside
out).

**Expected gain.** Cold top-k in three dependent round trips (dictionary; bound directories; entries,
frequencies and lengths of surviving superblocks), about 200 to 250 ms at S3's 63 ms p50 [E from
V:T1], in line with turbopuffer's 306 ms p90 cold FTS on 10M documents [V:T4]; today the format needs
the lexicon (about 158 MB on Wikipedia [E]) before the first lookup.

**Smallest experiment.** A byte-range tracer in the lab harness: for each query record (section,
offset, length) of every read, computed from the term ranges and the visited blocks; report dependent
round trips, GET count and bytes per query for the current layout and a simulated proposed one, at 1M
and 4.64M rows.

**Extrapolation.** Round trips are constant. Bytes: the bound directory is N/4096 bytes per dense term
(36.6 KB at 150M rows); the payload is proportional to surviving superblocks. Both follow from counters.

**Risks / hostile reviewer.** Largest effort, and it overlaps the dictionary and pruning work; the
Postgres host reads 8 KB pages, not ranges, so the plan API must serve both.

---

## 5. The two experiments to run first

### E1. TextBench-mini: search + analytics against `clickhouse-local`

- **Data.** The first 10M rows of `part_000.parquet` from TextBench's public bucket [V:C6] (about 40
  bytes per row in Parquet by SereneDB's "roughly 40 GB" per billion-row part [V:S1], so about 400 MB
  [E]), re-sorted by `(ServiceName, Timestamp)` as TextBench's table is. Columns kept: `Timestamp`,
  `ServiceName`, `SeverityNumber`, `Body`. Repeat at 1M and 3M (and 30M if memory allows).
- **Engines, one thread each.** (A) kernel prototype of Ideas 1, 3, 4 in the lab crate, with the three
  non-text columns as plain arrays in row order; (B) `clickhouse-local` 26.x with a `text` index on
  `Body` (`splitByNonAlpha`, `lower`), `max_threads = 1`; (C) Tantivy with fast fields and
  aggregations; (D) DuckDB as the SQL oracle on the raw table, and as a host fed row ids, to price the
  id join against a positional mask.
- **Queries.** TextBench Q1 to Q9 with the time windows rescaled to 2% of the slice; three tailing
  queries (newest 100 for one term, an AND, a 5-term OR); three BM25 top-10 queries with a service
  filter (ClickHouse cannot run these; compare with Tantivy).
- **Checks.** Tokenization must agree with ClickHouse's (split on non-alphanumeric, lowercase, no
  stemming); every count and every group must equal the DuckDB oracle before any time is reported.
- **Metrics.** Median of 20 hot runs; counters: block entries touched, rows materialized, index bytes
  touched. No cold numbers are claimed from a laptop.
- **Win condition.** At least 3x faster than `clickhouse-local` per core on the median of Q1 to Q9, and
  at least 10x on the grouped counts and the tailing queries. **Kill** the OLAP claim if the kernel
  loses on Q2 or Q7 (plain counts), because everything else builds on the match scan.
- **Extrapolation.** Fit counters against N at three sizes; predict 150M and 1B; compare the 1B
  prediction per core with ClickHouse's published 0.68 s total on 32 vCPUs [V:C5], stating that theirs
  includes SQL, IO and parallel overhead and ours does not.

### E2. Filter-selectivity sweep for exact top-10 (existing Wikipedia harness, 4.64M rows)

- **Filters.** Selectivity 100%, 30%, 10%, 3%, 1%, 0.1%, 0.01%; two shapes: random rows and one
  contiguous range.
- **Plans.** Current kernel (mask before heap); plus filter-aware bounds; filter-driven; range
  restricted; and the automatic choice.
- **Baselines.** Tantivy BM25 with a fast-field filter (ParadeDB's fork, MAXSCORE and WAND paths),
  ParadeDB in Docker with an indexed numeric filter.
- **Metrics.** Time, blocks visited, rows scored; result identity with `top_k_exhaustive` over the
  filtered rows on every query.
- **Win condition.** The automatic plan within 1.3x of the lower envelope of the fixed plans at every
  point, and faster than Tantivy at every point. **Kill** filter-aware bounds if they cost more than 5%
  at 100% selectivity.

---

## 6. What a hostile expert reviewer would say

| Objection | Status | Answer or preparation |
|---|---|---|
| "OLAP users want filters, not BM25. ClickHouse says so in its GA post." | Half true [V:C1] | Doris 4.0, Pinot, Lance and turbopuffer all added BM25; SearchBench has 21 ranking queries ClickHouse cannot run [V:D2,R2,L1,S1]. But offer a filter-only segment (no tf, no bounds), as turbopuffer does with a zero-sized weight [V:T2], or the index-size comparison is lost |
| "You are rebuilding a column store." | Avoidable | In analytical hosts the kernel owns no columns (section 3) |
| "Ten million rows on a laptop, in memory, one thread: irrelevant to 50B rows on EBS." | True | Report counters and a work model, per core; claim nothing cold; reproduce one point on x86 and Graviton |
| "Positional indexes break on compaction and row movement." | True in general [L:I3] | Segment per storage unit; merge with the host's row remap; rebuild is O(postings), no re-tokenization [V: lib.rs `merge`] |
| "Exact BM25 across files needs a statistics round trip; hosts will skip it." | True | Two-phase API (P2); the stats phase reads only lexicon and header, as in Pinot [V:R2]; offer per-segment statistics as an explicit approximate mode |
| "Bitmaps are wasteful for sparse results and DuckDB wants selection vectors." | True [V:FR1,DK1] | Emit row lists below about 1/8 density; conversion costs 0.4 to 6.5 cycles per set bit [V:BD1] |
| "Your OR path allocates N/64 entries per query; at 10B rows that is 1.9 GB." | True today [E] | Range-restricted evaluation removes it; this is a precondition, not an optimization |
| "Sorted tables make ClickHouse fast without any index; your wins come from the sort key." | Partly true: "worth more than the text index" [V:S1] | Run E1 on sorted and unsorted copies and report both |
| "Filtered top-k: Lance's 10% rule is good enough." | Unknown | E2 shows whether a three-plan choice beats a single switch |
| "Top-k by an arbitrary column gets nothing from zone maps." | True [V:LU1] | Claim only ordered and correlated columns; otherwise cost is O(matches) like everyone else |

---

## 7. Open questions

1. Can a DuckDB extension push a positional mask (or sorted row ids) into a base-table scan without a
   join? The row-id filter pushdown and the late-materialization rewrite exist [V:DK2]; whether an
   extension can produce that plan is [U].
2. DuckDB row-group size (122,880 rows) and ClickHouse's filter type (a byte per row) are from memory
   [L]/[U]; check before designing range sizes around them.
3. How loose are per-range score bounds built from coarse per-term maxima for 3 to 10 term queries?
   Decides Idea 5.
4. Where exactly is the crossover between filter-driven and postings-driven top-k on our layout (the
   constants c_acc and c_probe)? Decides the planner rule in Idea 2.
5. Does row order equal time order often enough in Postgres tables (after updates and VACUUM) for Idea
   3's fast path, or is the zone-map path the common case?
6. NEON has no byte compaction; what is the real cost per selected row of the histogram on the M4, on
   Graviton4 (SVE2) and with AVX-512? [U]
7. What does ClickHouse's current posting format (pfor, lazily decoded) cost per row to turn into its
   mask, single-threaded? E1 measures it indirectly; a profile would say whether "stored form = wire
   form" is a real advantage.
8. Iceberg's index specification is still moving (PR #16961 open). Is a kernel segment as a Puffin blob
   per data file within what the "pluggable Puffin blob types" proposal [V:I5] would allow? [U]
9. How should deletes arrive from analytical hosts: Iceberg deletion vectors and ClickHouse lightweight
   deletes are positional bitmaps, which map to our excluded-rows bitset [E]; not checked in detail.
10. Is there any published study of block-max pruning under filters? I found none; a negative search
    result is weak evidence.

---

## 8. Sources

ClickHouse
- [C1] Announcing General Availability of ClickHouse Full-text Search: https://clickhouse.com/blog/full-text-search-ga-release
- [C2] Building high-performance full-text search for object storage: https://clickhouse.com/blog/clickhouse-full-text-search-object-storage
- [C3] Docs, Full-text Search with Text Indexes: https://clickhouse.com/docs/reference/engines/table-engines/mergetree-family/textindexes
- [C4] My Favorite ClickHouse Features (2026 user council deck): https://presentations.clickhouse.com/2026-user-council-amsterdam/
- [C5] Do you still need Elasticsearch for log analytics?: https://clickhouse.com/blog/elasticsearch-log-analytics-clickhouse
- [C6] TextBench: https://github.com/ClickHouse/TextBench/
- [C7] Inside ClickHouse full-text search: https://clickhouse.com/blog/clickhouse-full-text-search

Doris, StarRocks, Pinot, Rottnest
- [D1] Doris inverted index: https://doris.apache.org/docs/4.x/key-features/inverted-index/
- [D2] Doris relevance scoring: https://doris.apache.org/docs/4.x/table-design/index/inverted-index/scoring/ and full-text search: https://doris.apache.org/docs/4.x/key-features/full-text-search/
- [SR1] StarRocks full-text inverted index: https://docs.starrocks.io/docs/table_design/indexes/inverted_index/ and bitmap indexes: https://docs.starrocks.io/docs/table_design/indexes/Bitmap_index/
- [R1] Wang et al., Rottnest: Indexing Data Lakes for Search, ICDE 2025: https://theory.stanford.edu/~aiken/publications/papers/icde25.pdf
- [R2] Yadav, Fu, Soman, Hybrid Product Search Without the Copy, arXiv 2611.11031: https://arxiv.org/abs/2611.11031

Lance, turbopuffer, Quickwit
- [L1] Lance PR #3720 (compression, block-max WAND): https://github.com/lancedb/lance/pull/3720
- [L2] Lance `wand.rs`: https://github.com/lancedb/lance/blob/119f87b3/rust/lance-index/src/scalar/inverted/wand.rs and `index.rs`: https://github.com/lancedb/lance/blob/119f87b3/rust/lance-index/src/scalar/inverted/index.rs
- [L3] Lance PR #7466 (block size, quantized lengths): https://github.com/lance-format/lance/pull/7466 and PR #7602 (impact skip data): https://github.com/lance-format/lance/pull/7602
- [T1] turbopuffer architecture: https://turbopuffer.com/docs/architecture
- [T2] Designing inverted indexes in a KV-store on object storage: https://turbopuffer.com/blog/fts-v2-postings
- [T3] Vectorized MAXSCORE over WAND: https://turbopuffer.com/blog/fts-v2-maxscore
- [T4] turbopuffer v3 dev log and benchmark: https://turbopuffer.com/v3
- [T5] The first search engine with fully vectorized query execution: https://turbopuffer.com/blog/fully-vectorized-search-engine
- [Q1] Quickwit 101: https://quickwit.io/blog/quickwit-101
- [Q2] Quickwit split format: https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md
- [Q3] Scaling search to terabytes on a budget: https://quickwit.io/blog/benchmarking-quickwit-engine-on-an-adversarial-dataset
- [Q4] Quickwit commit 80d70a7 (negative predicate cache): https://github.com/quickwit-oss/quickwit/commit/80d70a7ce66687a0982a6b75285e95bba005b580

Elasticsearch and Lucene
- [E1] Columnar storage in Elasticsearch: https://www.elastic.co/search-labs/blog/columnar-storage-elasticsearch-index-modes
- [E2] ES|QL: Add min competitive optimization for lucene operators (issue #136267): https://github.com/elastic/elasticsearch/issues/136267
- [E3] 100x faster ES|QL TopN: https://www.elastic.co/search-labs/blog/elasticsearch-performance-tuning-esql-topn
- [E4] ESQL: Limit when we push topn to lucene (PR #134497): https://github.com/elastic/elasticsearch/pull/134497
- [E5] Optimizing sort queries in Elasticsearch: https://www.elastic.co/blog/optimizing-sort-queries-in-elasticsearch-for-faster-results
- [E6] `LuceneQueryEvaluator` javadoc (evaluating a Lucene query for a page of rows when it cannot be pushed to the source operator): https://artifacts.elastic.co/javadoc/org/elasticsearch/plugin/x-pack-esql-compute/9.5.0/org.elasticsearch.compute/org/elasticsearch/compute/lucene/query/LuceneQueryEvaluator.html
- [LU1] How DocValuesSkippers work: https://www.elastic.co/search-labs/blog/docvaluesskippers-lucene-range-queries
- [LU2] IndexOrDocValuesQuery javadoc: https://lucene.apache.org/core/9_11_1/core/org/apache/lucene/search/IndexOrDocValuesQuery.html and LUCENE-7897: https://issues.apache.org/jira/browse/LUCENE-7897
- [LU3] Lucene issue #16425: https://github.com/apache/lucene/issues/16425

Vectorized engines
- [DF1] DataFusion dynamic filters: https://datafusion.apache.org/blog/2025/09/10/dynamic-filters/
- [DF2] `ParquetAccessPlan`: https://docs.rs/datafusion/latest/datafusion/datasource/physical_plan/parquet/struct.ParquetAccessPlan.html and example: https://github.com/apache/datafusion/blob/main/datafusion-examples/examples/data_io/parquet_advanced_index.rs
- [DF3] Efficient Filter Pushdown in Parquet: https://datafusion.apache.org/blog/2025/03/21/parquet-pushdown/
- [AR1] Late materialization in arrow-rs: https://arrow.apache.org/blog/2025/12/11/parquet-late-materialization-deep-dive/
- [AR2] arrow-rs PR #10141 (`RowSelection` backed by a `BooleanBuffer`): https://github.com/apache/arrow-rs/pull/10141
- [AW1] Arrow columnar format: https://arrow.apache.org/docs/format/Columnar.html
- [DK1] DuckDB headers: https://raw.githubusercontent.com/duckdb/duckdb/main/src/include/duckdb/common/types/validity_mask.hpp , https://raw.githubusercontent.com/duckdb/duckdb/main/src/include/duckdb/common/vector_size.hpp , https://raw.githubusercontent.com/duckdb/duckdb/main/src/include/duckdb/common/typedefs.hpp
- [DK2] DuckDB late materialization optimizer (PR #15692): https://github.com/duckdb/duckdb/pull/15692
- [SN1] Zimmerer et al., Pruning in Snowflake: Working Smarter, Not Harder, SIGMOD 2025: https://arxiv.org/abs/2504.11540
- [FR1] Ngom et al., Filter Representation in Vectorized Query Execution, DaMoN 2021: https://db.cs.cmu.edu/papers/2021/ngom-damon2021.pdf
- [SP1] Li, Lu, Chandramouli, Selection Pushdown in Column Stores using Bit Manipulation Instructions, SIGMOD 2023: https://www.microsoft.com/en-us/research/wp-content/uploads/2023/06/parquet-select-sigmod23.pdf
- [BD1] Lemire, Iterating over set bits quickly (SIMD edition): https://lemire.me/blog/2018/03/08/iterating-over-set-bits-quickly-simd-edition/
- [BD2] Langdale, Bits to indexes in BMI2 and AVX-512: https://branchfree.org/2018/05/22/bits-to-indexes-in-bmi2-and-avx-512/

Warehouses and lakes
- [W1] Snowflake search optimization service: https://docs.snowflake.com/en/user-guide/search-optimization-service
- [W2] BigQuery search indexes: https://docs.cloud.google.com/bigquery/docs/search-index and column granularity: https://cloud.google.com/blog/products/data-analytics/search-indexes-with-column-granularity-in-bigquery
- [W3] Snowflake full-text search functions: https://docs.snowflake.com/en/user-guide/querying-with-search-functions
- [I1] Iceberg secondary index specification (PR #16961): https://github.com/apache/iceberg/pull/16961
- [I2] Iceberg dev list, Secondary Indexes (Phase 1), bloom filter skipping index: https://www.mail-archive.com/dev@iceberg.apache.org/msg12189.html
- [I3] Summary article (secondary): https://iceberglakehouse.com/posts/iceberg-secondary-indexes-rest-puffin-lifecycle/
- [I4] Puffin spec: https://iceberg.apache.org/puffin-spec/
- [I5] Iceberg dev list, pluggable Puffin blob types: https://lists.apache.org/thread/sl67qzcqqnqpdk25c90wq7xyqfq1ogmy

Benchmarks and facets
- [S1] SereneDB vs ClickHouse (SearchBench): https://serenedb.com/blog/searchbench-clickhouse
- [P1] ParadeDB, Teaching Postgres to Facet Like Elasticsearch: https://www.paradedb.com/blog/faceting.md
- [F1] Dash et al., Dynamic Faceted Search for Discovery-driven Analysis, CIKM 2008: https://www.cs.cmu.edu/~ddash/papers/facets-cikm.pdf
- [F2] Lucene facet user guide (complements, sampling): https://lucene.apache.org/core/4_4_0/facet/org/apache/lucene/facet/doc-files/userguide.html
- [F3] Aasma, Counting things at the speed of light with roaring bitmaps, PGConf.EU 2023: https://www.postgresql.eu/events/pgconfeu2023/sessions/session/4762/slides/408/roaring.pdf
- [F4] Hologres BSI functions: https://www.alibabacloud.com/help/en/hologres/developer-reference/bsi-functions

Local files
- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`, `collection.rs`, `query.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_maxscore.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/docset.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/basescan/src/postgres/customscan/basescan/vector_cost.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/index_read/src/postgres/shared_threshold.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/docs/reference/full-text/top-k.mdx`, `docs/reference/filtering/overview.mdx`, `docs/reference/filtering/external-indexes.mdx`
- Sibling notes in this directory: `paradedb.md`, `pruning.md`, `features.md`, `tin.md`
