# Document reordering / docid assignment for the bitbm25 kernel

Research notes, 2026-11-20. Scope: how to assign row positions inside a segment so that the
64-row bitmap-block kernel stores fewer (term, block) entries, walks fewer entries per OR query and
gets tighter block bounds, and what that costs when the host (Postgres, an analytics engine) owns
the row addresses.

Status tags: **[verified]** = I read the primary source (or local code) and it says this;
**[likely]** = secondary source or strong inference; **[unverified]** = my estimate or model.
"Own measurement" = a light read-only probe I ran against the benchmark's oracle databases
(no index build, no benchmark; details in section 2.9).

---

## 1. Summary

1. Reordering is the largest known lever that is orthogonal to everything else in the engine.
   Published effects of recursive graph bisection (BP) versus a random order: docid gaps shrink by
   1.2 to 3.9 bits per posting (38% on Wikipedia, 65 to 70% on web and news crawls), block-max
   algorithms get 2.4x to 2.7x faster, plain WAND 1.8x; Lucene on Wikipedia gets +55 to +82% on
   conjunctions and +20 to +26% on disjunctions with postings 19% smaller. Every block-max-pruning
   paper (BMP, superblock pruning, LSP) assumes a BP order and none reports results without one.
2. For a 64-row bitmap-block index the problem changes type. In-block order is irrelevant, so
   docid assignment is not a linear-arrangement problem (LogGap, TSP) but a balanced hypergraph
   partitioning problem: documents are vertices, terms are hyperedges, blocks have capacity 64,
   and the number of (term, block) entries is exactly the connectivity ("fanout") metric. BP
   optimizes a proxy (LogGap) that a 2026 SIGIR paper shows correlates poorly with block-max
   latency (R^2 about 0.38, versus 0.75+ for a clustering objective). An objective that counts
   expected entries is a drop-in change to BP's move-gain formula.
3. Own measurement on the two benchmark corpora: the binomial model predicts entries under a
   hashed order within 0.1%; the Wikipedia corpus order is nearly random (7% fewer entries than
   random); sorting rows by length alone removes 21% of entries and 30% of the df-weighted OR
   walk on Wikipedia but only 2.5% on MS MARCO passages; MS MARCO's own corpus order already
   removes 24% of entries. Model-based projection for BP on Wikipedia: about 1.5x fewer entries
   than random, df-weighted OR walk about 2x shorter, index 15 to 20% smaller in the current
   format. The size gain is capped by the 17-byte multi header: a 2-row multi (19 bytes) costs
   more than the two singles (12 bytes) it replaces.
4. Hosting does not forbid reordering. Postgres only ever asks for row -> ctid (results, VACUUM
   callback) and accepts TIDs in any order into a bitmap; ParadeDB already maps internal doc ids
   to ctids through a column and already supports sorted segments with sorted merges. PlanetScale
   TIN cannot reorder at all because its doc id is the ctid. The costs are one extra u32 per row
   for the inverse map and a scatter when a host hands over a filter bitmap in host-row order;
   restricting the permutation to windows makes that scatter cache-resident.
5. Cost: BP is O(postings x log rows). Published single-machine numbers extrapolate to roughly
   10 to 25 minutes for 150M Stack Exchange documents on 8 vCPU with 3 iterations per level,
   against an 8-minute (TIN) to 19-minute (ParadeDB) total index build in the public benchmark, so
   it must run per segment, in the background at merge time, with a nearly free default order
   (length bucket + signature sort) at flush.

---

## 2. Findings

### 2.1 The BP algorithm and its published compression gains

- **Algorithm.** Recursive graph bisection (BP): split the documents into two halves, compute for
  every term its count in each half, compute for every document the estimated saving from moving it
  to the other half, swap the best pairs, iterate up to 20 times, recurse on each half. Objective:
  BiMLogA, the sum of log2 gaps; "LogGap" is the mean log2 gap per posting. Complexity
  O(m log n + n log^2 n). Memory "less than twice the space required to store the graph edges".
  **[verified]** Dhulipala et al., KDD 2016, https://arxiv.org/abs/1602.08820
- **Original results** (32 cores, 128 GB): Gov2 LogGap 2.12 -> 1.81 and ClueWeb09 2.91 -> 2.55
  against a URL ("Natural") order; partitioned Elias-Fano 3.12 -> 2.44 and 4.99 -> 4.34 bits per
  posting; FB-Posts-1B 8.03 (natural), 3.41 (minhash), 2.95 (BP). Run time 29 / 129 / 163 minutes
  for Gov2 / ClueWeb09 / FB-Posts-1B; minhash ordering took 14 / 42 / 70 minutes on the same
  inputs. **[verified]** same source.
- **Reproducibility study** (PISA implementation, 32 threads, 2x Xeon Gold 6144). LogGap by
  ordering **[verified]** Mackenzie, Mallia, Petri, Culpepper, Suel, ECIR 2019,
  https://research.engineering.nyu.edu/~suel/papers/bp-ecir19.pdf :

  | Collection | docs | Random | Natural | Minhash | BP | BP time |
  |---|---:|---:|---:|---:|---:|---:|
  | NYT | 1.86M | 3.79 | 3.50 | 3.18 | 2.61 | 2 min |
  | Wikipedia | 5.65M | 5.12 | 4.76 | 3.94 | 3.13 | 5 min |
  | Gov2 | 25.2M | 5.05 | 1.91 | 1.99 | 1.54 | 28 min |
  | ClueWeb09B | 50.2M | 4.88 | 2.71 | 3.00 | 2.38 | 90 min |
  | ClueWeb12B | 52.3M | 5.08 | 2.51 | 2.89 | 2.32 | 86 min |
  | CC-News | 43.5M | 3.56 | 1.49 | 1.95 | 1.39 | 97 min |

  Wikipedia partitioned Elias-Fano docids: 8.03 (random) -> 6.17 bits (BP); StreamVByte barely
  moves (12.45 -> 11.69). Only lists with at least 4,096 postings drive the reordering: on
  Wikipedia that is 14,038 of 5.6M terms but 749M of 837M postings (89%). Recursion to
  depth log2(n) - 5 (leaves of about 32 documents) with "marginal (if any) gains" beyond. Peak
  memory on CC-News 110 GiB for a 25 GiB compressed forward index. Minhash = sort by 10 minwise
  hashes. **[verified]** same source.
- **How gains differ by corpus type.** In bits of LogGap removed relative to random: web and news
  crawls 2.2 to 3.5 bits (templates, near-duplicates, site structure), Wikipedia 2.0, NYT 1.2.
  Minhash recovers 52 to 59% of BP's gain on NYT and Wikipedia but 74 to 87% on crawls; a URL
  sort is nearly as good as BP on crawls and nearly useless on Wikipedia (5.12 -> 4.76).
  **[verified]** computed from the table above. Q&A text: I found no published reordering numbers
  for Stack Exchange or any Q&A corpus. **[verified that none was found]** It has little
  near-duplication, so NYT/Wikipedia-like gains are the sensible prior **[unverified]**.
- **Length order is a strong free baseline.** Random / URL / Length (decreasing postings count) /
  BP LogGap: Wikipedia 5.38 / 5.00 / 4.29 / 3.33; Gov2 5.75 / 2.33 / 2.36 / 1.83; CC-News-En
  3.71 / 1.51 / 1.59 / 1.29. **[verified]** Mackenzie, Petri, Moffat, SIGIR 2021,
  https://jmmackenzie.io/pdf/mpm21-sigir.pdf and TKDE 2022,
  https://jmmackenzie.io/pdf/mpm22-tkde.pdf (Table 3).

### 2.2 Build cost: time, memory, cores

- **Faster BP** (Rust, 32 threads, same Xeon). Baseline BP -> best variant (two-logarithm
  estimator "Eqn 5" plus cooling, i.e. the swap threshold rises by one bit per iteration):
  Wikipedia (5.55M docs, 514M considered postings) 360 s -> 57 s with LogGap 3.33 -> 3.39; Gov2
  (25M docs, 3.28B) 1967 s -> 477 s; CC-News-En (43.5M docs, 8.78B) 5674 s -> 1535 s. Sorting is a
  small part of the cost; replacing it with median selection saves about 10%.
  **[verified]** TKDE 2022 Table 3 and 5, SIGIR 2021.
- **Parallel efficiency is poor at the top of the recursion.** Upper bound on wasted capacity:
  13% at 4 processors, 29% at 8, 50% at 16, 68% at 32. A level-synchronized implementation saves
  more than 25% of elapsed time. **[verified]** TKDE 2022 section 5, Table 6.
- **Skipping the top levels** is nearly free when the input already has an order (URL or
  length) and costly when the input is random. **[verified]** TKDE 2022 section 5.5 (Figure 11;
  numbers only in the plot).
- **Few iterations are enough.** MS MARCO passages, 8.8M docs, SPLADE++ vectors, leaves of 8
  documents, 12 threads on a laptop-class i7-1260P: BP takes 45 / 109 / 163 / 382 s at 1 / 3 / 5 /
  20 iterations per level and reaches block-bound tightness 0.336 / 0.402 / 0.407 / 0.410, so 3
  iterations give 98% of the quality at 29% of the time. **[verified]** Carlson, Lesner, Mallia,
  Yang, SIGIR 2026, https://dl.acm.org/doi/pdf/10.1145/3805712.3809971 (Table 2).
- **Lucene** (`BPIndexReorderer`, 24 threads, 10M-doc wikimedium): indexing 6.5 min, force-merge
  4.2 min, reorder including building the forward index 5.6 min, writing the reordered index
  (single thread) 7.4 min. Memory O(maxDoc + numTerms x numThreads), RAM budget default 10% of
  heap, reordering is skipped when the budget is too small. Defaults: minDocFreq 4,096,
  minPartitionSize 32, maxIters 20. **[verified]** https://github.com/apache/lucene/pull/12489 ,
  https://lucene.apache.org/core/10_5_1/misc/org/apache/lucene/misc/index/BPIndexReorderer.html
- **Extrapolation to the 150M-document benchmark [unverified, my arithmetic].** Throughput in the
  sources above is 6 to 16M postings per second in total (CC-News 8.78B postings in 1535 s on 32
  threads; MS MARCO SPLADE++ in 109 s on 12 threads at 3 iterations). Stack Exchange at about 60
  distinct terms per document is about 9B postings, perhaps 5 to 6B after dropping rare and
  stop-like terms. At 3 iterations on 8 vCPU that is roughly 10 to 25 minutes plus the forward
  index and the rewrite, against published total build times of 8m10s (TIN) and 19m20s
  (ParadeDB) for the same corpus. Memory: 5.4B considered postings x 4 bytes = 22 GB uncompressed,
  about 10 GB compressed, inside a 64 GB container but not comfortable.
  Build-time and size figures of the competitors: **[verified]**
  https://planetscale.com/blog/introducing-tin

### 2.3 Query-speed effects in document-ordered engines

- ClueWeb12B, k = 1000, SIMD-BP128, random order -> BP order, median latency in ms: exhaustive OR
  135.7 -> 148.0 (0.9x), WAND 49.1 -> 26.6 (1.8x), BMW 45.6 -> 19.2 (2.4x), variable BMW
  45.6 -> 17.9 (2.6x); 95th percentile 1.8x / 2.4x / 2.7x. "The dynamic pruning approaches derive
  the greatest relative benefit from index reordering"; it "should be the first priority for any
  practitioner". **[verified]** Mackenzie and Moffat, CIKM 2020,
  https://jmmackenzie.io/pdf/mm20-cikm.pdf (Table 5; the extracted table is garbled but every
  speedup recomputes correctly from the default row).
- Gov2, URL-sorted versus original (close to random) order, conjunctive DAAT: 6.15 versus 12.08 ms
  per query, 0.71M versus 1.53M docids decoded per query, index about 50% smaller. The speedup is
  "not due to savings in disk accesses ... and also not due to changes in decompression speed" but
  to decoding fewer blocks (balls-into-bins argument). **[verified]** Yan, Ding, Suel, WWW 2009,
  https://archives.iw3c2.org/www2009/proceedings/pdf/p401.pdf
- Lucene on Wikipedia (wikibigall, title order -> BP, after fixing a one-iteration bug):
  AndHighHigh +82%, AndHighMed +55%, AndHighLow +65%, OrHighHigh +19.5%, OrHighMed +25.6%,
  OrHighLow -3.5% (not significant), LowTerm +65%, LowPhrase +83%, MedPhrase +72%; postings
  2779 -> 2260 MB (-18.7%), positions 11356 -> 10522 MB (-7.3%). On the passage-chunked
  wikimedium corpus stored fields grew 255 -> 364 MB because adjacent chunks of one article were
  separated. **[verified]** https://github.com/apache/lucene/pull/12489
- **A pathology that does not apply to us.** With BP, a rare high-scoring term's documents can
  cluster late in docid space, so a docid-ordered traversal raises its threshold late: Lucene saw
  OrHighLow -31% in one run (the threshold was reached after 26% of the docid space instead of
  5%). **[verified]** same PR; also https://jpountz.github.io/2025/05/12/analysis-of-Search-Benchmark-the-Game.html
  A traversal in descending bound order (BMP, our kernel) visits the best blocks first wherever
  they are, so it keeps the benefit and not the pathology. **[likely]** The same reasoning is why
  access-count orderings (hot documents first, up to 1.33x for MaxScore, 1.12x WAND, 1.06x BMW)
  are of little use to a bound-ordered engine. Numbers **[verified]** Yafay and Altingovde, SIGIR
  2023, https://doi.org/10.1145/3539618.3591987 ; "little to be gained by reordering the
  collection if the processing is range oblivious" **[verified]** Mackenzie, Petri, Moffat, TOIS
  2022, https://arxiv.org/html/2104.08976v2
- **Optimizing directly for intersection.** BP-RUN replaces the size objective with the expected
  number of "runs" for query term pairs taken from a query log: 14 to 20% fewer forward seeks and
  17 to 19% faster DAAT intersection than BP on Gov2 and ClueWeb09B, at the cost of a larger
  index, and "we did not see consistent improvements in speed for the disjunctive top-k
  algorithms". Size and speed are "fundamentally different problems". **[verified]** Wang and
  Suel, PVLDB 2019, http://www.vldb.org/pvldb/vol12/p475-wang.pdf

### 2.4 Block-max pruning and its dependence on ordering (2024 to 2026)

- BMP divides docid space into blocks of b consecutive documents, stores a max impact per (term,
  block), sums them per query, and evaluates blocks in descending bound order. "We assign docIDs
  according to BP ordering ... This leads to sparser and thus more compressible block-max impact
  scores, and to tighter upper bounds for blocks after aggregation". The block-forward index
  shrinks as blocks grow because "larger blocks facilitate more term overlap": 7.1 / 6.0 / 5.1 /
  4.3 / 3.7 / 3.3 GB at b = 8 / 16 / 32 / 64 / 128 / 256 (SPLADE, MS MARCO). **[verified]** Mallia,
  Suel, Tonellotto, SIGIR 2024, https://arxiv.org/html/2405.01117 . This is the same quantity as
  our (term, block) entry count. The paper has no without-BP ablation. **[verified]**
- Superblock pruning groups c = 64 consecutive blocks and prunes superblocks first: 1.3x over BMP
  in rank-safe mode, up to 2.9x at a 99% recall budget; even in safe mode it prunes 24% of
  superblocks at k = 10. "We assume the documents are reordered based on a similarity-based
  clustering strategy like Bipartite Partitioning". **[verified]** Carlson, Xie, He, Yang, SIGIR
  2025, https://arxiv.org/html/2504.17045v1
- **LogGap is the wrong objective for block-max engines.** "The purpose of employing BP in BMP
  and Superblock Pruning is solely for grouping similar documents, but not for compressing
  document IDs." GuideKP keeps BP's bisection-and-swap skeleton and replaces the gain with the
  k-means cost (sum of squared distances to the two centroids), and aligns each split to the block
  size instead of splitting evenly. Results **[verified]** SIGIR 2026,
  https://dl.acm.org/doi/pdf/10.1145/3805712.3809971 :
  - Correlation with retrieval latency: SSE R^2 > 0.75, bound tightness 0.71 to 0.80, LogGap about
    0.38.
  - Bound tightness (mean term weight in a block divided by the block max, averaged over terms)
    on four small BEIR sets at b = 8: random 0.08 to 0.12, BP 0.37 to 0.41, GuideKP 0.42 to 0.49.
    MS MARCO, about 1M blocks: BP 0.410, GuideKP 0.455.
  - Unaligned splits cost about 10% of bound tightness and 3 to 5% of SSE.
  - Retrieval, MS MARCO SPLADE++: BMP rank-safe b = 8, k = 1000: 17.6 -> 13.3 ms (+32%); k = 10:
    7.80 -> 7.63 ms (+2.2%); LSP 303 -> 269 microseconds at k = 10. At fixed recall budgets 6 to
    31% faster.
  - Cost: same asymptotic complexity as BP, up to 2.1x slower.
- Cluster-then-BP: topical clusters (selective-search style, trained on a sample) with BP inside
  each cluster, ranges visited in BoundSum order. "We also explored utilizing only recursive graph
  partitioning without topical clustering, and found that the addition of clustering substantially
  improved range coherence." **[verified]** TOIS 2022, https://arxiv.org/html/2104.08976v2 . With
  100 uniform ranges over a BP order on MS MARCO, exact top-1000: BM25 8.3 -> 6.4 ms, uniCOIL-T5
  36.9 -> 20.9 ms, SPLADEv2 220 -> 156 ms, index overhead under 10%. **[verified]** Mackenzie,
  Trotman, Lin, TOIS 2023, https://dl.acm.org/doi/full/10.1145/3576922

### 2.5 Growing collections, merges, and what production engines do

- **Batch-local reordering keeps most of the benefit.** CC-News-En, 40% BP-ordered base plus ten
  chronological batches of about 6% (about 2.6M documents) each. Mean ms per query at the end,
  Ranked AND / MaxScore top-10: append in arrival order 20.9 / 39.3; batch sorted by URL
  15.0 / 31.1; BP inside each batch only 14.0 / 31.0; global BP after every batch 13.4 / 28.0.
  Reordering compute over the cycle: 2,222 s for batch-local BP versus 22,557 s for global.
  **[verified]** Mackenzie and Moffat, ADCS 2021,
  https://dl.acm.org/doi/fullHtml/10.1145/3503516.3503528 (Tables 2, 3). So appended data left in
  arrival order costs 40 to 56%, batch-local BP is within 4% (AND) and 11% (MaxScore) of global at
  a tenth of the compute.
- **A BP order survives random deletion.** Removing a random 50% of documents from a BP-ordered
  index and closing the gaps gives LogGap 1.366; re-running BP on the survivors gives 1.396 (no
  better). Leaving the gaps open is clearly worse (2.156). **[verified]** same source, Table 1.
  Consequences: deletes do not rot the order, and the structure BP finds is a property of the
  document distribution rather than of the particular sample **[likely, my inference]**.
- **Lucene.** `BPReorderingMergePolicy` reorders on forced merges and on natural merges above a
  document threshold (suggested 2^18 = 262,144), skips when RAM is short, leaves small merges
  untouched. **[verified]** https://github.com/apache/lucene/pull/12622 and the javadoc. A
  deliberately light configuration (minDocFreq 16,384, 3 iterations, stop at partitions of 8,192
  documents, threshold 131,072) made indexing 30% slower (3402 s versus 2610 s) and gave
  AndHighHigh +20%, AndHighMed +17.5%, OrHighMed +9.6%, OrHighHigh +7%; with that configuration
  more time went into building the forward index and re-sorting postings than into the
  bisection. **[verified]** https://github.com/apache/lucene/issues/12665 . Coarse-only BP
  therefore delivers roughly a quarter to a third of full BP's query gain **[likely]**. BP is
  still not on by default in Lucene ("a bit controversial"); OpenSearch has open requests;
  Solr made it configurable. **[verified]** same issue,
  https://github.com/opensearch-project/OpenSearch/issues/17054
- **Windowed sort keys lose a lot.** For run-length-compressed bitmap indexes, sorting rows inside
  disjoint blocks instead of globally: Netflix 129 MB (full sort) -> 264 MB (5 blocks) -> 806 MB
  (500 blocks) versus 1,552 MB unsorted; "block-wise sorting is not competitive". **[verified]**
  Lemire, Kaser, Aouiche, 2010, https://arxiv.org/abs/0901.3751 . This is about lexicographic sort
  keys on relational rows; the ADCS result above says clustering-based local reordering of text
  does not suffer the same way at batch sizes in the millions. Which regime a given window size
  falls in has to be measured.

### 2.6 Other ordering families

- **URL / natural order**: free where it exists; equals BP minus 15 to 25% on crawls, nearly
  useless on Wikipedia. **[verified]** tables in 2.1.
- **TSP on a sparse similarity graph** built with locality-sensitive hashing (100 min-hashes, 80
  superhashes per document): scales to tens of millions of documents and beats URL sorting; the
  TSP phase needs the graph in memory. **[verified]** Ding, Attenberg, Suel, WWW 2010,
  https://research.engineering.nyu.edu/~suel/papers/reorder.pdf . Superseded by BP in every later
  comparison **[likely]**.
- **Streaming hypergraph partitioning** (one pass, vertices arrive with their hyperedges; assign
  each to the block where most of its hyperedges were last seen, minus a balance penalty).
  FREIGHT: time linear in the number of pins, memory O(nets + blocks), connectivity 194% better
  than hashing, where the multilevel in-memory partitioner PaToH is 443% better; a newer
  hyperedge-stream algorithm improves connectivity over FREIGHT by 1.51x at about 3x the time per
  pin. **[verified]** https://link.springer.com/article/10.1007/s00453-024-01291-8 ,
  https://schulzchristian.github.io/preTRs/hedgestream.pdf . Tested with at most a few thousand
  blocks, not millions of capacity-64 blocks **[likely]**.
- **Fanout as an objective.** Social Hash Partitioner minimizes fanout (number of buckets a query
  touches, the "(k-1)-cut" or connectivity metric) by optimizing probabilistic fanout,
  sum over buckets of 1 - (1-p)^(count in bucket), because direct fanout gets stuck in local
  minima: direct optimization gives fanout 45% worse on average than p = 0.5. Its scalable
  variant is recursive bisection with 20 swap iterations, by the BP authors, at billions of
  vertices. **[verified]** Kabiljo et al., PVLDB 2017, https://arxiv.org/abs/1707.06665

### 2.7 The hosted setting: what Postgres and the competitors actually require

- **Index AM contract.** `amgettuple` returns one TID at a time with no order requirement for a
  non-ordered AM; `amgetbitmap` ORs TIDs into a `TIDBitmap`; `ambulkdelete` is "intended to be
  implemented by scanning the whole index and checking each entry" by calling
  `callback(TID, state)`. **[verified]** https://www.postgresql.org/docs/current/index-functions.html
  So the host needs row -> ctid only; it never asks ctid -> row.
- **TIDBitmap is a hash table keyed by heap block**, unordered until iterated; `tbm_add_tuples`
  caches the last page entry, which "saves cycles when the input includes consecutive tuples on
  the same page". **[verified]** https://doxygen.postgresql.org/tidbitmap_8c_source.html
  A permuted segment loses that fast path (one hash probe per TID) but nothing else.
- **ParadeDB** keeps internal Tantivy doc ids and stores the ctid as a u64 column: results resolve
  it per hit (`resolve_ctid`), and `ambulkdelete` loops over every doc id of every segment calling
  the VACUUM callback with `ctid_ff.as_u64(doc_id)`. **[verified]**
  /Volumes/ExternalData/repos/_ext/paradedb/index_read/src/index/fast_fields_helper.rs:942,
  /Volumes/ExternalData/repos/_ext/paradedb/index_write/src/postgres/delete.rs:97-206 .
  Doc ids are "assigned based purely on insertion order", and "ParadeDB defers ctid lookups until
  the final Top K documents have been gathered. For a top 10 query, that means 10 lookups."
  **[verified]** https://www.paradedb.com/blog/opening-a-closed-tin
- **ParadeDB already ships sorted segments.** Its Tantivy fork keeps index sorting (upstream
  removed it in 0.24, PR 2434): merges build a doc id mapping by k-way merge on the sort column,
  with a byte-concatenation fast path when segments are disjoint on it; the SQL surface is the
  `sort_by` and `partition_by` index options. **[verified]**
  /Volumes/ExternalData/repos/_ext/tantivy/src/indexer/merger.rs:236-250,426-548,
  /Volumes/ExternalData/repos/_ext/tantivy/CHANGELOG.md:104,
  /Volumes/ExternalData/repos/_ext/paradedb/docs/project/changelog/0.25.7.mdx:21 .
  So a Postgres-hosted engine whose segment order differs from heap order, maintained through
  merges by a sort key, exists in production; what nobody has is a content-derived key.
- **TIN cannot reorder.** "TIN directly uses Postgres' ctid value as a document identifier";
  postings are a 256-bit page-level bitmap plus per-page offset bitmaps; costs "approach 1 bit per
  posting" for high-frequency terms, "around 7 bits" for medium, "can approach 25 bits" for rare.
  It returns matches "in heap order", intersects its page bitmaps with the visibility map, and
  merges without renumbering. **[verified]** https://planetscale.com/blog/introducing-tin .
  Its document order is therefore the heap order, changeable only by physically rewriting the
  table **[likely, inference]**. Any gain from clustering is a structural advantage it cannot
  copy without giving up its central design choice.
- **Our kernel today.** `ids: Arr<u64>` maps row -> host id and is documented as ascending;
  `Builder::add(id, text)` accepts ids in any order; `Collection` relies on ascending ids
  (segments hold increasing id ranges, a delete finds its row by binary search); `merge` rebuilds
  from postings through an old-row -> new-row remap and `Builder::push` requires rows to increase
  per term; excluded rows are a bitset in segment row order with `rows.div_ceil(64)` words.
  **[verified]** /Volumes/ExternalData/repos/bitbm25/src/lib.rs:258,318-320,929-958,991-1095 and
  /Volumes/ExternalData/repos/bitbm25/src/collection.rs:10,122-124 . Ties go to the lower id, not
  the lower row (lib.rs:1195-1224), so results are independent of row order: reordering cannot
  change an answer.

### 2.8 What the published numbers imply for a 64-row bitmap-block index

- **Entries are a pure function of block co-membership.** For term t with density p and a random
  order, the expected number of touched blocks is (N/64)(1 - (1-p)^64). If an ordering confines
  the term to a fraction phi of the blocks, uniformly, the count becomes
  phi (N/64)(1 - (1-p/phi)^64). The ratio is 1 for rare terms (still one row per block), reaches
  1/phi for terms with 2 to 16 rows per block on average, and falls back to 1 for terms present in
  every block. Reordering is a band-pass: it cannot help terms rarer than about one row per
  several blocks, nor terms in more than about a quarter of the rows. **[unverified, my model]**
- **Mapping LogGap to phi.** For geometric gaps a LogGap reduction of Delta bits corresponds to
  local density 2^Delta higher, so phi is about 2^-Delta: BP on Wikipedia 0.25, on NYT 0.44, on
  crawls 0.07 to 0.2; length sort on Wikipedia 0.47; minhash on Wikipedia 0.44. **[unverified]**
- **Bounds.** With one row per entry the block bound is exact for that term but the summed bound
  assumes all query terms meet in one row. Tightness in the GuideKP sense is rows-per-entry / 64
  for us, about 0.03 in a random order, so at 64 rows with word-level BM25 our blocks are loose
  for multi-term queries regardless of order; reordering helps by concentrating real
  co-occurrences and by making block lengths homogeneous (the bound is set by the shortest
  document in the block: tf = 1 at 0.2x versus 3x average length differs by 2.7x in its
  length-dependent part). **[unverified]**

### 2.9 Own measurement on the benchmark corpora

Read-only queries against the benchmark's oracle databases
(/Volumes/ExternalData/repos/open-search-bench/data/*/oracle.duckdb: per-term document
frequencies for all terms; postings for a stratified sample of 110 terms per corpus, about 5.4M
postings each, 2 to 3 seconds each). "Random" = rows ranked by a hash of the id; "natural" =
corpus order, which is what the benchmark indexed; "length" = rows sorted by decreasing token
count. Whitespace analyzer, no stopword removal, as in the benchmark.

Corpus statistics **[verified, own measurement]**:

| | Wikipedia | MS MARCO |
|---|---:|---:|
| rows | 4,640,493 | 5,000,000 |
| distinct terms | 3,964,575 | 1,261,348 |
| postings | 586,083,525 (126.3 per row) | 200,909,722 (40.2 per row) |
| terms with df = 1 | 2,123,877 | 671,306 |
| postings in terms with df >= 4,096 | 86.1% | 83.3% |
| postings in terms with df >= 10% of rows | 21.9% (119 terms) | 26.4% (38 terms) |

Entries relative to the random order, by document-frequency band **[verified, own measurement
on the sample]**. The binomial model matches the hashed order to within 0.1% in every band.

| Wikipedia band (df) | share of postings | natural | length |
|---|---:|---:|---:|
| 100 to 999 | 4.6% | 0.97 | 0.99 |
| 1,000 to 4,095 | 6.2% | 0.90 | 0.89 |
| 4,096 to 72.5K | 32.6% | 0.93 | 0.77 |
| 72.5K to 290K | 24.3% | 0.89 | 0.65 |
| 290K to 464K | 7.3% | 0.95 | 0.70 |

| MS MARCO band (df) | share of postings | natural | length |
|---|---:|---:|---:|
| 100 to 999 | 5.5% | 0.69 | 0.98 |
| 1,000 to 4,095 | 8.4% | 0.70 | 0.98 |
| 4,096 to 78K | 37.7% | 0.73 | 0.97 |
| 78K to 312K | 15.5% | 0.87 | 0.97 |
| 312K to 500K | 3.7% | 0.98 | 0.98 |

Corpus-level estimates (sample ratios applied per band to the full histogram; df < 100 assumed
unchanged, df >= 10% taken from the top sampled band) **[likely]**:

| | entries | vs random | postings arrays | est. index | df-weighted OR walk |
|---|---:|---:|---:|---:|---:|
| Wikipedia random | 319.0M | 1.000 | 3,191 MB | 3,406 MB | 1.000 |
| Wikipedia natural | 295.7M | 0.927 | 3,055 MB | 3,270 MB | 0.928 |
| Wikipedia length | 251.4M | 0.788 | 2,746 MB | 2,960 MB | 0.697 |
| MS MARCO random | 115.5M | 1.000 | 1,056 MB | 1,166 MB | 1.000 |
| MS MARCO natural | 87.8M | 0.760 | 1,005 MB | 1,116 MB | 0.901 |
| MS MARCO length | 112.6M | 0.975 | 1,053 MB | 1,163 MB | 0.974 |

Readings:

1. The Wikipedia corpus order is close to random; the measured index (3,082 MB) sits 6% under
   the natural-order estimate, which bounds the error of this method.
2. Length sort is worth 15% of entries and 25% of the df-weighted OR walk over the natural order
   on Wikipedia, for free, and nothing on MS MARCO passages (little length variance).
3. MS MARCO's corpus order already removes 24% of entries (passages of one source page are
   adjacent), concentrated in rare and medium terms; the OR walk improves only 10% because the
   frequent terms are not clustered.
4. **Bytes do not follow entries in the current format.** On MS MARCO the natural order has 24%
   fewer entries but postings arrays only 4.8% smaller, and bytes per posting rise in the two
   rare bands (6.02 -> 6.23, 6.10 -> 6.35). A multi costs 17 bytes plus one per row, so a 2-row
   multi is 19 bytes against 12 for two singles and a 3-row multi 20 against 18; only at 4 rows
   does a multi win. Clustering produces many 2 to 3 row multis first.
5. **The quoted 2.2 GB for MS MARCO does not match the current format.** With 6-byte singles and
   17 + rows multis, 200.9M postings come to about 1.1 to 1.2 GB in any of these orders. 2,231 MB
   equals about 113M entries at 17 bytes plus one byte per posting, i.e. a format where every
   entry is a multi. The figure (run of 2026-11-16) therefore probably predates the 6-byte
   singles and should be re-measured before it is quoted. **[likely, arithmetic only]**

Uniform-phi model applied to the full histograms (terms with df >= 4,096 only)
**[unverified, model]**:

| | entries vs random | index vs random | df-weighted OR walk |
|---|---:|---:|---:|
| Wikipedia, phi 0.45 (length or minhash level) | 1.26x fewer | 1.13x smaller | 1.79x shorter |
| Wikipedia, phi 0.25 (BP level) | 1.51x fewer | 1.26x smaller | 2.63x shorter |
| Wikipedia, phi 0.10 (crawl level) | 2.05x fewer | 1.54x smaller | 4.16x shorter |
| MS MARCO, phi 0.45 | 1.19x fewer | 1.07x smaller | 1.69x shorter |
| MS MARCO, phi 0.25 | 1.39x fewer | 1.15x smaller | 2.29x shorter |
| MS MARCO, phi 0.10 | 1.81x fewer | 1.34x smaller | 3.17x shorter |

Calibration: for length sort on Wikipedia the model (phi 0.45) predicts 1.26x fewer entries and a
1.79x shorter walk; the measurement gives 1.27x and 1.43x. The model is right on total entries
and about 25% optimistic on the walk, because frequent terms concentrate less than average.
Applying the same discount to BP on Wikipedia: about 1.5x fewer entries than random (1.4x versus
the natural order), a df-weighted OR walk about 2x shorter, index 15 to 20% smaller.
For the benchmark's own query mix (terms drawn uniformly within bands rare / medium / common /
dense with weights 0.30 / 0.35 / 0.25 / 0.10,
/Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec/bench/queries.py)
the walk is dominated by common and dense terms, and dense terms touch every block in any order,
so the expected walk reduction is smaller: roughly 1.2x for length sort and 1.5x for BP on
Wikipedia. **[unverified]**

---

## 3. Ideas for our kernel

Ranked by expected value. Each has: mechanism, expected gain, smallest laptop experiment, how the
result extrapolates, and what a hostile reviewer will say.

### Idea 1. Block-aware bisection at segment build and at large merges

**Mechanism.** Keep BP's skeleton (recursive bisection, swap by sorted or median gain, cooling,
at most 3 iterations per level) and change four things for 64-row bitmap blocks:

1. *Objective = expected entries.* For a half that will hold m blocks, a term with a occurrences
   there is expected to touch m (1 - (1 - 1/m)^a) blocks if the half is then arranged at random.
   The gain of moving one document that contains t from the left (count a, q_L = 1 - 1/m_L) to
   the right (count b) is q_L^(a-1) - q_R^b, a number in (-1, 1) that reads directly as "entries
   saved". It is probabilistic fanout with p = 1/m, so p tightens by itself as the recursion
   descends and becomes exact fanout at the last level. It needs no minimum or maximum document
   frequency cut-offs: a term present in every block on both sides contributes about 0, and so
   does a term with a single occurrence. At the top levels it weights terms whose count is
   comparable to the number of blocks, which is exactly the band where entries can be saved.
   A byte-cost variant uses 17 (1 - P0) - 12 P1 + lambda per block with Poisson terms, so it
   knows a 2-row multi is a loss; a query-cost variant weights each term by its query probability.
2. *Splits aligned to 64 rows* (left size = a multiple of 64), as GuideKP found for its block size.
3. *Stop at one block*: depth log2(rows/64), no leaf sorting.
4. *Length as a free first key*: split by length bucket before bisecting (see Idea 2), so block
   lengths are homogeneous and the per-entry bound is close to the block's typical value.

Run it per segment at flush for large segments and at merges above a row threshold; smaller
segments get Idea 2 only.

**Expected gain [unverified].** Wikipedia-like text: 25 to 35% fewer entries than the corpus
order, df-weighted OR walk about 2x shorter (1.5x for the benchmark's query mix), AND 1.3 to 1.8x
by analogy with Lucene's +55 to +82%, index 10 to 20% smaller in the current format and more with
a cheaper multi header. Passage corpora that arrive grouped by source: 15 to 25% fewer entries
than the corpus order. Crawl-like or templated corpora: 2x or more. Cost: about 1 to 3 minutes for
4.6M Wikipedia rows on the M4 at 3 iterations (the current single-threaded build takes 190 s).

**Smallest experiment (E0, no kernel change, one day).** An offline "entry census":
- Input: 1M rows of each corpus as a forward index (row -> sorted term ids). Wikipedia needs
  about 0.5 GB as u32; only 13K terms have df >= 4,096 on the full corpus, so the bisection
  itself can use u16 ids.
- Orders: corpus, hashed, length, length bucket x minhash, minhash (10 hashes), BP with LogGap
  (a 150-line NumPy or Rust implementation of the two-logarithm estimator is enough at 1M rows;
  PISA's `reorder-docids --bp` in /Volumes/ExternalData/repos/_ext/pisa is the reference),
  BP with the expected-entries gain, aligned versus unaligned splits, 1 / 3 / 20 iterations.
- Metrics per order, each one pass over postings: singles, multis, rows-per-multi histogram,
  bytes in the current format and under entry costs of 6 / 9 / 13 / 17 bytes; entries by df band;
  for the benchmark's actual queries the sum of entries walked, the number of distinct blocks
  touched, and, using exact BM25 from tf and length, the number of blocks whose summed bound is at
  least the true 10th score ("must-score blocks", the floor for any safe block-max method with
  these bounds) and the rows in them.
- Kill criteria: if the best order improves neither the query-weighted walk nor must-score blocks
  by 15% over the corpus order, stop. If length + minhash gets 70% of BP's benefit, ship only
  Idea 2.

**End-to-end check (E1, still no kernel change).** `bitbm25.Index(docs)` takes rows in the order
given, so feed the corpus in permuted order and map result positions back through the permutation
in the harness; the oracle and correctness checks are unchanged because ties break on id. Measure
index size and single-thread QPS for top-10 OR, top-10 AND and both counts under corpus, length
and BP orders: six builds of 1 to 4 minutes.

**Extrapolation.** Entries, bytes and must-score blocks are hardware-independent counts. Repeat
E0 at 0.25M, 0.5M, 1M, 2M and 4M rows and plot each metric against log2(rows): random-order
entries per posting depend only on densities, while the achievable concentration improves with
collection size (halving CC-News raised LogGap by 7 to 9%, ADCS 2021 Table 1), so the 4M-row
result is a conservative estimate for 150M; state the fitted slope and its error rather than a
point estimate. Time per entry on NEON converts to AVX-512 and Graviton4 with one microbenchmark
of the walk loop on each. Bisection time is O(postings x levels): measure postings per second per
core on the M4 and scale.

**Risks / what a hostile reviewer says.** (a) "BP is 2016 work and Lucene has it": yes; the
claim is the objective and the alignment for bitmap blocks, and it stands only if E0 shows the
expected-entries gain beating LogGap on must-score blocks. (b) "Your gains are a model": correct
until E0 and E1 run; section 2.9 is the only measured part. (c) "Build time triples": true for a
foreground global run at 150M; hence per-segment, background, 3 iterations, with Idea 2 as the
default. (d) "Dense terms dominate your OR benchmark and reordering does nothing for them":
correct, the benchmark mix caps the walk reduction near 1.5x; the rest must come from pruning.
(e) "Size barely moves": correct in the current format, see reading 4 in 2.9.

### Idea 2. A free default order at flush: length bucket, then a content signature

**Mechanism.** When a memtable is flushed all rows are present, so sorting them costs one sort of
row numbers. Key = (length bucket, signature): 4 to 8 length quantiles, then within a bucket
either the lexicographic minhash of the row's terms or its "anchor terms" (the two rarest terms
above a small df floor). Length buckets make block lengths homogeneous, which tightens the stored
bound and makes the bound order informative (short-row blocks first); the signature gives
near-duplicate and same-topic adjacency. No forward index, no iterations.

**Expected gain.** Length alone, measured on the sample: Wikipedia 15% fewer entries and a 25%
shorter df-weighted OR walk than the corpus order, about 9% smaller index **[likely]**; MS MARCO
passages nothing **[verified, own measurement]**. Minhash recovers 52 to 59% of BP's LogGap gain
on Wikipedia and NYT and 74 to 87% on crawls **[verified, 2.1]**; its effect on entries for
passage or Q&A text is unmeasured.

**Smallest experiment.** Part of E0 (the length, minhash and bucket x minhash orders) plus E1 for
the length order on Wikipedia, which can be run today with no new code beyond sorting the input:
it is a one-line change in the harness and the prediction (index about 2.8 to 2.9 GB instead of
3.08 GB, OR walk about 25% shorter) is specific enough to fail.

**Extrapolation.** Length variance and duplication are corpus properties, not scale properties:
measure the length distribution of the Stack Exchange dump (questions and answers mixed, heavy
tail expected) to predict which regime it is in before building anything.

**Risks.** Corpus-dependent to the point of being useless on uniform-length passages; a length
sort breaks whatever locality the corpus order had (on MS MARCO it would throw away the 24% the
corpus order gives, so the signature must carry it: test bucket x minhash against corpus order
there). Windowed sort keys lose a lot (2.5), so this is for whole segments, and its benefit
shrinks for small flush segments.

### Idea 3. The hosted contract: segment-internal permutation, two maps, and a filter rule

**Mechanism.** A segment owns its row order. It stores `ids[row]` (already there) and adds
`by_id[k]`, the rows sorted by host id (u32 per row, 0.6 GB at 150M rows against an index of tens
of GB). Then:
- Top-k: k lookups in `ids`, unchanged.
- Postgres VACUUM: sequential pass over `ids` calling the callback, unchanged; the dead-row
  bitset stays in row order.
- Postgres bitmap scans: TIDs go into the TIDBitmap in row order; sort each batch of a few
  thousand TIDs first if the lost same-page fast path shows in a profile.
- Visibility-map counting: keep a per-segment "row is on a not-all-visible page" bitset,
  maintained by diffing the visibility map (about 1.25 MB for 150M rows at 30 rows per page) and
  marking the rows of changed pages through `by_id`.
- Host filters in host-row order: sparse filter -> scatter each set bit through `by_id` into a
  row-order bitset; dense filter -> do not translate, test candidates' ids against the host
  bitmap after scoring; filters that recur -> keep the columns inside the index in row order.
- Optional windowed mode: restrict the permutation to windows of 2^16 host-ordered rows (or the
  host's row group). The inverse map becomes u16 per row and the scatter of one window stays in
  an 8 KB target, so translation is L1-resident and parallel per window.
- For Postgres index builds this is the natural shape anyway: parallel workers build one segment
  per heap range and each reorders internally.

**Expected cost [unverified].** Global scatter into a 150M-bit (18.75 MB) target: several
nanoseconds per set bit once the target exceeds L2, so about 5 to 15 ms for a 1% filter and
hundreds of ms for a 50% filter, which is why dense filters must be probed, not translated.
Windowed: about 1 ns per set bit.

**Smallest experiment (E3).** A microbenchmark with no index: scatter a bitmap through a random
permutation at 4M and 150M bits (the latter fits in 19 MB plus 600 MB for the map), selectivity
0.1% to 50%, global versus 2^16 windows; gather `ids` for 10M matches; insert sorted versus
shuffled TIDs into a hash keyed by page. Together with E0's "gain retained versus window size"
curve (bisection restricted to windows of 2^12 to 2^20 rows) this decides between segment-wide
and windowed permutations.

**Extrapolation.** Linear in set bits; the only scale effect is the target bitset crossing cache
levels (2 MB L2 per core on both benchmark instance families), which the 150M-bit run on the
laptop already exercises.

**Risks.** "TIN's whole point is that there is no mapping": for top-k the mapping is k lookups,
as ParadeDB's own rebuttal argues; for unranked bulk retrieval and exact counts under heavy
update traffic the mapping is real work and has to be measured in the Postgres host, not in the
kernel. An analytics host that pushes a different dense filter on every query pays the probe
path, whose pruning is weaker for selective filters.

### Idea 4. A frozen topic tree: one global, merge-compatible sort key, then local bisection

**Mechanism.** With the two-logarithm estimator, a document's bias at a bisection node is the sum
over its terms of log(count right) - log(count left): the log-likelihood ratio of a two-class
naive Bayes over present terms with balanced classes (my observation; I did not find it stated
in the literature). So a trained node is a linear classifier that can route documents it has
never seen. Train the top L levels once on a sample (or on the first large segment), store each
node's term weights, and give every later row the L-bit path as its sort key; inside a leaf run
the block-aware bisection of Idea 1 on a problem that fits in L2.
- Segments sorted by the same key merge by a k-way merge on the key, with no bisection at merge
  time for the top levels (the mechanism ParadeDB's fork already has for `sort_by`).
- All segments share one topic layout, so a query's hot key ranges coincide across segments and
  any superblock structure is comparable across them.
- The routing pass is streaming and the local problems are independent: out-of-core and
  embarrassingly parallel, which addresses the larger-than-RAM and single-threaded-build
  weaknesses for this step.
- The top bits are a topical shard key for multi-node deployments (selective search), and can be
  exposed to the host as a column to cluster or partition the table on.

**Evidence.** Topical clusters trained on a sample with BP inside them beat BP alone on range
coherence (TOIS 2022); batch-local BP is within 4 to 11% of global (ADCS 2021); a BP order
restricted to a random half is as good as BP run on that half (ADCS 2021); skipping top levels is
nearly free when the input is already ordered (TKDE 2022). All **[verified]** as cited in section
2; that they add up to "a frozen tree keeps most of the gain" is **[unverified]**.

**Expected gain [unverified].** 80 to 95% of Idea 1's entry reduction at a merge cost close to a
plain merge; routing at roughly 100K to 200K rows per second per core for 12 levels (about 1,200
table lookups per row).

**Smallest experiment.** In the E0 harness: train on 10% of 1M rows, route the other 90%, pack,
run local bisection in leaves; compare entries, bytes and must-score blocks with full bisection
and with per-segment bisection; then simulate ten appended batches (the ADCS protocol) under four
policies: append, per-batch bisection, frozen tree, global. Record the router's memory (weights
kept per node) and rows per second.

**Extrapolation.** Leaf size = rows / 2^L: at 150M rows and 15 levels a leaf is about 4,600 rows
(72 blocks, about 2 MB of postings). The laptop can test the same leaf size with fewer levels.
Drift (new vocabulary, new topics) is the unknown that small static corpora cannot show; test it
by training on the chronologically first 10% of a dated corpus.

**Risks.** Router memory grows with levels x vocabulary; topic drift degrades the key until a
retrain, and a retrain makes old and new segments incompatible until they are rewritten;
unbalanced leaves after drift. A reviewer will call it IVF for sparse vectors, which is fair:
the contribution is the merge compatibility and the reuse of the bisection statistic.

### Idea 5. Recursive masks over the bisection tree (hierarchical bounds that need the order)

**Mechanism.** The bisection tree gives aligned groups of 64 blocks (4,096 rows). Store, per
term, level-2 entries in the kernel's own shape: (term, superblock) -> 64-bit mask of blocks
containing the term plus the max bound. An OR query sums level-2 bounds first, discards
superblocks under the threshold, and walks level-1 entries only inside the survivors; a count
can popcount level-2 masks for blocks it does not need to open. This is superblock pruning
(c = 64) expressed with the existing mask machinery; it only works if consecutive blocks are
similar, which is what the order provides.

**Expected gain [unverified].** For a medium term (df about 0.1% of rows) in a random order
nearly every superblock is touched (4 rows per superblock on average) so level 2 prunes nothing;
at phi 0.25 three quarters of superblocks are empty for that term. Published analogue: 1.3x over
BMP in safe mode, with 24% of superblocks pruned at k = 10. Extra space: one entry per (term,
superblock), a small fraction of level-1 entries after reordering.

**Smallest experiment.** In E0, count for each order the level-2 entries and, per benchmark
query, the superblocks whose summed level-2 bound reaches the true 10th score and the level-1
entries inside them. That is the walk a two-level scheme would do; compare with the flat walk.

**Extrapolation.** The level-2 universe grows with rows / 4,096 (36K superblocks at 150M), so
the dense per-query arrays shrink 64-fold, which matters when rows / 64 floats no longer fit in
L2. A third level is the same construction.

**Risks.** Overlaps the pruning work; summed level-2 bounds are looser than level-1 bounds
(max of maxes); useless without Idea 1 or 4.

### Idea 6. Query-aware and cost-aware weights in the objective

**Mechanism.** The expected-entries gain is a sum over a document's terms, so each term can carry
a weight at no extra cost: its probability of being queried (from a log, or inverse document
frequency as a prior), the byte cost of its entry form, or a penalty for mixing lengths. This is
the BP-RUN idea (query-pair run counts) moved to the block setting, where the cost model is
simpler: an OR query pays for each term's entries, an AND query pays for the rarest term's.

**Expected gain [unverified].** BP-RUN got 17 to 19% over BP for intersections; a similar margin
over the unweighted objective is plausible for the query-weighted walk, less for size.

**Smallest experiment.** In E0, weight terms by their frequency in the benchmark's query file
(split queries into train and test) and compare the test-query walk and must-score blocks with
the unweighted order.

**Extrapolation.** Depends on the stability of the query distribution, which a synthetic
benchmark cannot show; treat as an optional knob.

**Risks.** Overfitting to a benchmark's query generator is exactly what a hostile reviewer will
look for; report the unweighted order as the headline and this as a labelled extra.

### Not worth doing

- Access-count ("hot documents first") orders: they fix late threshold warm-up in docid-ordered
  traversal, which a bound-ordered traversal does not have.
- TSP over an LSH graph: heavier than BP and never better in later comparisons.
- Global bisection at every merge: ten times the compute of batch-local for 4 to 11% (ADCS 2021).
- Coarse-only bisection (stop at thousands of rows): a quarter to a third of the gain for a 30%
  indexing slowdown in Lucene; the fine levels are what a 64-row block structure needs.

---

## 4. Open questions

1. What does bisection actually do to (term, block) entries, bytes and must-score blocks on
   Wikipedia, MS MARCO and Stack Exchange? Everything beyond section 2.9 is a model until E0 runs.
2. Does the expected-entries objective beat LogGap and the k-means cost on must-score blocks for
   exact BM25, or is bound tightness the better target, as it was for learned sparse vectors?
3. How is the 150M Stack Exchange corpus ordered in the public benchmark (by site, by post id,
   questions and answers interleaved)? The corpus order was worth 24% of entries on MS MARCO and
   7% on Wikipedia, so the headroom differs by a factor of three depending on the answer.
4. Is the 2.2 GB MS MARCO index size stale (reading 5 in 2.9)?
5. How much gain survives when the permutation is confined to windows of 2^16 or 2^20 rows, and
   to per-worker heap ranges at index build?
6. How do the target analytics hosts hand over filters: a bitmap in host-row order per query, a
   selection vector per row group, or predicate columns the index can hold itself? This decides
   whether the windowed mode is needed.
7. Does clustering reduce or increase the co-occurrence slack of summed bounds for multi-term OR
   queries (bounds of different terms attained on different rows of one block)?
8. Memory for a segment-wide bisection at 150M rows (10 to 22 GB of forward index) versus the
   frozen-tree route-then-local scheme: which fits the 8 vCPU / 64 GB container alongside
   Postgres' shared buffers?
9. How fast does a frozen topic tree drift on a dated corpus, and what triggers a retrain?
10. Competitor counter-moves: ParadeDB can already sort segments by a column and could sort by a
    content-derived key; TIN would have to cluster the heap. How quickly could either copy the
    gain?
11. A cheaper multi header (or a compact form for 2 to 3 row multis) would convert the entry
    reduction into bytes; without it reordering can raise bytes per posting for rare terms. This
    belongs to the index-format work but its payoff is set by the order.

---

## 5. Sources

Primary papers
- Dhulipala, Kabiljo, Karrer, Ottaviano, Pupyrev, Shalita. Compressing Graphs and Indexes with
  Recursive Graph Bisection. KDD 2016. https://arxiv.org/abs/1602.08820
- Mackenzie, Mallia, Petri, Culpepper, Suel. Compressing Inverted Indexes with Recursive Graph
  Bisection: A Reproducibility Study. ECIR 2019.
  https://research.engineering.nyu.edu/~suel/papers/bp-ecir19.pdf
- Mackenzie, Petri, Moffat. Faster Index Reordering with Bipartite Graph Partitioning. SIGIR 2021.
  https://jmmackenzie.io/pdf/mpm21-sigir.pdf
- Mackenzie, Petri, Moffat. Tradeoff Options for Bipartite Graph Partitioning. TKDE 2022.
  https://jmmackenzie.io/pdf/mpm22-tkde.pdf
- Mackenzie, Moffat. Examining the Additivity of Top-k Query Processing Innovations. CIKM 2020.
  https://jmmackenzie.io/pdf/mm20-cikm.pdf
- Mackenzie, Moffat. Cost-Effective Updating of Distributed Reordered Indexes. ADCS 2021.
  https://dl.acm.org/doi/fullHtml/10.1145/3503516.3503528
- Mackenzie, Petri, Moffat. Anytime Ranking on Document-Ordered Indexes. TOIS 2022.
  https://arxiv.org/html/2104.08976v2
- Mackenzie, Trotman, Lin. Efficient Document-at-a-time and Score-at-a-time Query Evaluation for
  Learned Sparse Representations. TOIS 2023. https://dl.acm.org/doi/full/10.1145/3576922
- Wang, Suel. Document Reordering for Faster Intersection. PVLDB 2019.
  http://www.vldb.org/pvldb/vol12/p475-wang.pdf
- Yan, Ding, Suel. Inverted Index Compression and Query Processing with Optimized Document
  Ordering. WWW 2009. https://archives.iw3c2.org/www2009/proceedings/pdf/p401.pdf
- Ding, Attenberg, Suel. Scalable Techniques for Document Identifier Assignment in Inverted
  Indexes. WWW 2010. https://research.engineering.nyu.edu/~suel/papers/reorder.pdf
- Mallia, Suel, Tonellotto. Faster Learned Sparse Retrieval with Block-Max Pruning. SIGIR 2024.
  https://arxiv.org/html/2405.01117
- Carlson, Xie, He, Yang. Dynamic Superblock Pruning for Fast Learned Sparse Retrieval. SIGIR
  2025. https://arxiv.org/html/2504.17045v1
- Carlson, Lesner, Mallia, Yang. Scalable K-Means Guided Partitioning for Block-based Sparse
  Document Retrieval. SIGIR 2026. https://dl.acm.org/doi/pdf/10.1145/3805712.3809971
- Yafay, Altingovde. Faster Dynamic Pruning via Reordering of Documents in Inverted Indexes.
  SIGIR 2023. https://doi.org/10.1145/3539618.3591987
- Kabiljo, Karrer, Pundir, Pupyrev, Shalita. Social Hash Partitioner. PVLDB 2017.
  https://arxiv.org/abs/1707.06665
- Eyubov, Faraj, Schulz. FREIGHT: Fast Streaming Hypergraph Partitioning. Algorithmica 2025.
  https://link.springer.com/article/10.1007/s00453-024-01291-8 ; hyperedge-stream follow-up
  https://schulzchristian.github.io/preTRs/hedgestream.pdf
- Lemire, Kaser, Aouiche. Sorting improves word-aligned bitmap indexes. DKE 2010.
  https://arxiv.org/abs/0901.3751

Engineering sources
- Lucene: https://github.com/apache/lucene/pull/12489 ,
  https://github.com/apache/lucene/pull/12622 , https://github.com/apache/lucene/issues/12665 ,
  https://lucene.apache.org/core/10_5_1/misc/org/apache/lucene/misc/index/BPIndexReorderer.html ,
  https://lucene.apache.org/core/10_2_0/misc/org/apache/lucene/misc/index/BPReorderingMergePolicy.html
- Adrien Grand, An analysis of Search Benchmark, the Game.
  https://jpountz.github.io/2025/05/12/analysis-of-Search-Benchmark-the-Game.html
- OpenSearch requests: https://github.com/opensearch-project/OpenSearch/issues/17054 ,
  https://github.com/opensearch-project/OpenSearch/issues/12257
- PlanetScale, Introducing TIN. https://planetscale.com/blog/introducing-tin
- ParadeDB, PlanetScale Released Text Search and We Have a Lot to Say (Part I).
  https://www.paradedb.com/blog/opening-a-closed-tin
- PostgreSQL index access method functions.
  https://www.postgresql.org/docs/current/index-functions.html ; tidbitmap.c
  https://doxygen.postgresql.org/tidbitmap_8c_source.html

Local code and data
- Kernel: /Volumes/ExternalData/repos/bitbm25/src/lib.rs ,
  /Volumes/ExternalData/repos/bitbm25/src/collection.rs
- ParadeDB: /Volumes/ExternalData/repos/_ext/paradedb/index_read/src/index/fast_fields_helper.rs ,
  /Volumes/ExternalData/repos/_ext/paradedb/index_write/src/postgres/delete.rs ,
  /Volumes/ExternalData/repos/_ext/paradedb/docs/project/changelog/0.25.7.mdx
- ParadeDB's Tantivy fork: /Volumes/ExternalData/repos/_ext/tantivy/src/indexer/merger.rs ,
  /Volumes/ExternalData/repos/_ext/tantivy/CHANGELOG.md
- PISA: /Volumes/ExternalData/repos/_ext/pisa/docs/src/guide/reordering.md ,
  /Volumes/ExternalData/repos/_ext/pisa/include/pisa/recursive_graph_bisection.hpp
- Benchmark data used for section 2.9:
  /Volumes/ExternalData/repos/open-search-bench/data/paradedb-wikipedia/oracle.duckdb ,
  /Volumes/ExternalData/repos/open-search-bench/data/msmarco-5000000/oracle.duckdb ; build logs
  /Volumes/ExternalData/repos/open-search-bench/data/pw-bitbm25-v4.log ,
  /Volumes/ExternalData/repos/open-search-bench/data/msmarco-run.log

Not found
- Any published reordering result for Stack Exchange or other Q&A corpora.
- Any block-max-pruning result without BP reordering (the with/without ablation).
- Any statement that Elasticsearch enables BP reordering.

---

## Appendix: how section 2.9 was measured (to rerun or extend)

DuckDB, read-only, 2 threads, memory limit 900 MB, against the oracle database of a corpus
(tables `df(term, df)`, `dl(id, dl)`, `postings(id, term, tf, dl)` sorted by term, see
/Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec/bench/oracle_sql.py).

```sql
-- 1. histogram of document frequencies (all terms)
SELECT df, count(*) FROM df GROUP BY df ORDER BY df;

-- 2. stratified term sample: 30 terms in each of [100,1000), [1000,4096), [4096,N/64),
--    10 terms in each of [N/64,N/16), [N/16,N/10); reservoir sampling, seed 42
INSERT INTO s SELECT term, df, <bin> FROM (SELECT term, df FROM df WHERE df >= <lo> AND df < <hi>)
  USING SAMPLE reservoir(<k> ROWS) REPEATABLE (42);

-- 3. row ranks under the alternative orders
CREATE TEMP TABLE rk AS SELECT id,
  row_number() OVER (ORDER BY dl DESC, id) - 1 AS r_len,
  row_number() OVER (ORDER BY hash(id), id) - 1 AS r_rand FROM dl;

-- 4. per term: entries, singles, multis, rows in multis, for <col> in (id, r_rand, r_len)
SELECT term, count(*) AS entries,
       sum(CASE WHEN c = 1 THEN 1 ELSE 0 END) AS singles,
       sum(CASE WHEN c >= 2 THEN 1 ELSE 0 END) AS multis,
       sum(CASE WHEN c >= 2 THEN c ELSE 0 END) AS multi_rows
FROM (SELECT term, <col> >> 6 AS b, count(*) AS c
      FROM postings JOIN rk USING (id) WHERE term IN (SELECT term FROM s) GROUP BY term, b)
GROUP BY term;
```

Bytes use the current format: 6 per single, 17 per multi plus 1 per row in a multi; fixed
overhead 40 bytes per term and 12 per row. Random-order expectations use, per term with document
frequency d among N rows: blocks N/64, P0 = (1 - d/N)^64, P1 = 64 (d/N)(1 - d/N)^63, singles =
blocks x P1, multis = blocks x (1 - P0 - P1). The same four queries with a rank column produced
by any other ordering (minhash, bisection) measure that ordering on the sample in seconds; a full
census needs the forward index described in Idea 1.
