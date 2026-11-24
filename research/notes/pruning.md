# Dynamic pruning and top-k query processing: research notes

Scope: exact (rank-safe) top-k over inverted indexes, 2011-2026, and what transfers to the bitbm25
kernel (64-row bitmap blocks, exact BM25, hosted by Postgres and analytics engines).

Confidence tags: **[V]** verified (I read the primary source or the local file and it says this),
**[L]** likely (secondary source or strong inference), **[U]** unverified, **[E]** my own estimate
or arithmetic (not a measurement; treat as a hypothesis to test).

Notation: N rows, B = ceil(N/64) blocks, m query terms, e_t = block entries of term t (singles +
multis), BM_t(b) = term t's bound in block b (idf times the stored bound byte), U_t = idf_t times
the term's largest bound, theta = current k-th score, theta0 = threshold before the main pass.

---

## 1. Summary

1. Our kernel is, structurally, Dimopoulos-Nepomnyachiy-Suel 2013 (docID-aligned 64-doc blocks,
   summed block maxima, "posting bitsets") executed in Block-Max Pruning order (Mallia, Suel,
   Tonellotto 2024: sum bounds for all blocks, visit best first). Neither is new. A reviewer will
   say so; the notes below say it first.
2. The literature and the three production engines that matter (Lucene 10.3, turbopuffer FTS v2,
   ParadeDB 0.26 after its October 2026 rewrite) all converged on the same answer for long
   queries with common terms: **block-max MAXSCORE with term-at-a-time evaluation inside doc-ID
   windows**, not WAND and not pure BMP. The decisive property is that cost follows the postings
   of the *essential* terms, not of all terms (turbopuffer: a 14-term query with 363M postings at
   200M docs costs 107.7 ms because only 2.57M postings are essential).
3. Our kernel does the opposite in its first phase: it walks every block entry of every term,
   stopwords included, into two dense per-query arrays of 12 bytes per block, then heapifies all
   touched blocks. At 150M rows that is 28 MB zeroed per query per segment before any pruning.
   Local evidence that this is already the bottleneck: OR top-10 scales 2.1x from 1 to 8 clients
   on Wikipedia while AND scales 4.6x and COUNT OR 3.0x.
4. The techniques that would cut the most work, in order: (a) a safe initial threshold from real
   stored documents, used to (b) split terms into essential / non-essential / required *before*
   bound accumulation, so only essential entries are walked; (c) row-level filters inside live
   blocks (presence classes via the bitmaps, then a division-free tf test) so exact scoring
   touches a few rows instead of 64 x m; (d) dense direct-indexed u8 bound arrays for the
   ~0.1% of terms that hold ~60% of postings, summed with SIMD into cache-resident windows;
   (e) a dedicated path for all-dense queries ("is it", "to a"), which dominate the competitors'
   tail latency and are exactly where TIN drops exactness.
5. Hierarchical (superblock) bounds are worth little for *safe* pruning: the SP paper prunes only
   24% of superblocks at k=10 with rank-safe settings and is 1.3x faster than BMP; its large
   wins (and LSP's) are approximate. Their real value for us is cache locality (accumulate one
   window at a time) and visiting order, not skipping.
6. Threshold priming alone is worth 10-50% in doc-at-a-time engines (Petri 2019, Mallia 2020,
   Mackenzie-Moffat 2020). In a BMP-style engine it is worth more, because the threshold decides
   which lists are read at all and how many blocks must be ordered. That claim is an inference
   and is the first thing to measure.
7. Exactness is lost in the literature in many quiet ways: 8-bit impact quantization (BMP's
   "safe" is relative to quantized scores), threshold over-estimation, query-term pruning,
   superblock averages, stored k-th-score quantiles under deletes, float summation order. A
   checklist is in section 5.

---

## 2. Findings

### 2.1 The algorithms and their published numbers

All single thread, index in memory, unless noted.

**Classic doc-at-a-time on BM25** [V] (Mallia, Ottaviano, Porciani, Tonellotto, Venturini, SIGIR
2017, Table 6; ClueWeb09B 50M docs, URL order, top-10, i7-4770K 3.5 GHz, ms/query by number of
query terms):

| ClueWeb09B, TREC05 | 2 | 3 | 4 | 5 | 6+ | avg |
|---|---:|---:|---:|---:|---:|---:|
| RankedOR (exhaustive) | 77.9 | 228.3 | 429.3 | 659.7 | 1214.0 | 312.6 |
| WAND | 23.8 | 29.2 | 25.7 | 29.1 | 57.1 | 28.7 |
| MaxScore | 19.3 | 22.9 | 22.7 | 28.1 | 42.2 | 23.4 |
| BMW (40 postings/block) | 4.2 | 10.2 | 14.7 | 22.5 | 49.7 | 12.6 |
| C-VBMW (variable blocks) | 2.2 | 5.4 | 7.8 | 13.2 | 29.1 | 7.1 |

Reading: block-max WAND variants win on short queries and lose their advantage as terms are
added (VBMW grows 13x from 2 to 6+ terms, MaxScore 2.2x). VBMW is about 2x BMW at equal space.
Best fixed block size for BMW is 40 postings, not 64 or 128.

**Live-block filtering on BM25** [V] (Mallia, Siedlaczek, Suel, WSDM 2021, Table 7; BP-reordered,
8-bit quantized, all methods given a "3-Q^k" threshold estimate; i7-7820X 3.6 GHz, AVX-512; ms):

| ClueWeb09B (50.2M docs, 15.4B postings), TREC05, top-10 | 2 | 3 | 4 | 5 | 6+ | avg |
|---|---:|---:|---:|---:|---:|---:|
| VBMW | 3.00 | 6.49 | 6.87 | 12.19 | 29.09 | 7.73 |
| MaxScore | 4.75 | 5.09 | 4.96 | 6.87 | 8.72 | 5.42 |
| BMW-LB (Dimopoulos 2013 live blocks) | 0.66 | 1.64 | 2.05 | 3.64 | 9.43 | 2.20 |
| Range-MaxScore (MaxScore inside live 128-doc blocks) | 0.46 | 1.08 | 1.83 | 3.09 | 6.79 | 1.65 |
| Range-DRAAT (SIMD term-at-a-time inside live 32-doc blocks) | 0.86 | 2.18 | 3.63 | 6.76 | 31.22 | 4.99 |

Same paper, averages by k on ClueWeb09B TREC05: Range-MaxScore 1.65 / 7.29 / 19.14 ms at k = 10 /
1,000 / 10,000; Range-DRAAT 4.99 / 9.53 / 17.93; MaxScore 5.42 / 11.12 / 20.65; VBMW 7.73 / 20.61
/ 38.09. So MaxScore-in-live-blocks is best for small k and exhaustive SIMD accumulation inside
live blocks takes over around k = 10^3-10^4.

This is the closest published relative of our kernel on BM25, and the numbers to beat in a paper:
about 1.2-1.7 ms average and 5-7 ms for 6+ terms at 50M web pages, top-10, one core.

**Cost of summing block maxima** [V for values; L that the unit is microseconds, the symbol is
lost in the PDF text but Table 4 of the same paper is explicitly microseconds] (same paper, Table
6; GOV2 25.2M docs, TREC05 queries, average per query):

| block size (docs) | 32 | 64 | 128 | 256 | 512 | 1024 |
|---|---:|---:|---:|---:|---:|---:|
| scalar | 2,444 | 1,220 | 610 | 304 | 152 | 75 |
| SSE | 289 | 155 | 60 | 22 | 10 | 5 |
| AVX2 | 199 | 81 | 36 | 12 | 6 | 3 |
| AVX-512 | 180 | 67 | 27 | 7 | 4 | 2 |

At 64-doc blocks SIMD is 8x (SSE) to 18x (AVX-512) faster than a scalar dense loop. Scaled
linearly to 150M docs (6x), block 64: about 0.4 ms per query on AVX-512, 0.5 ms AVX2, 0.9 ms
SSE-class [E]. Space for uncompressed block-max arrays at block size 64 on GOV2 (index 8.25 GB):
27.6 GB if every list longer than 2^11 postings gets one, 6.1 GB at 2^14, 1.28 GB at 2^18 (Table
3); shorter lists are materialized on the fly at 12-385 microseconds per query (Table 4).

**The 2013 ancestor** [V] (Dimopoulos, Nepomnyachiy, Suel, SIGIR 2013): docID-oriented block-max
with fixed 64-docID blocks; a "liveness bitset" per window, window sized to L1/L2; SSE sums; plus
a per-term "posting bitset" at 8 sub-blocks per block to mask bounds where the term has no
posting. GOV2 25.2M docs, BM25 top-10, one 2.27 GHz Xeon core: exhaustive OR becomes 10x faster
with live blocks (13.47 ms) and 16x with live blocks + posting bitsets (8.59 ms). They observe
that fewer blocks are live with smaller blocks and higher starting thresholds, and that "the
early knowledge of a good threshold makes the filtering mechanism very effective".

**Block-Max Pruning (BMP)** [V] (Mallia, Suel, Tonellotto, SIGIR 2024, Table 2; MS MARCO 8.8M
passages, learned sparse indexes, BP-reordered, 8-bit impacts, dual 2.8 GHz Xeon; ms, safe):

| | SPLADE k=10 | k=100 | k=1000 | ESPLADE k=10 | uniCOIL k=10 |
|---|---:|---:|---:|---:|---:|
| MaxScore | 120.6 | 152.8 | 193.8 | 13.6 | 14.5 |
| BMW | 614.2 | 658.7 | 686.7 | 10.8 | 12.4 |
| IOQP (score-at-a-time, exhaustive) | 79.1 | 80.2 | 80.8 | 27.3 | 34.8 |
| Anytime (100 clusters + MaxScore) | 80.6 | 114.0 | 163.1 | 8.2 | 8.3 |
| BMP, block 32 | 10.5 | 23.1 | 66.9 | 2.3 | 2.5 |
| BMP, block 16 | 11.0 | 15.9 | 37.8 | 2.6 | 3.2 |
| BMP, block 8 | 15.0 | 16.9 | 27.6 | 4.2 | 5.0 |

Mechanics as implemented [V] (pisa-engine/BMP `src/search.rs`, `src/query/live_block.rs`): all
arithmetic is integer (u8 impact x u8 query weight into u16, saturating add); the bound array is
dense over all blocks; the initial threshold is the max over query terms of the stored k-th
highest score times the weight; only blocks with bound above it are pushed into 2^16 buckets
indexed by bound; buckets are drained from the top with a prefetch of the next block's forward
index; stop when the heap threshold exceeds the current bound. An uncompressed block-max index is
1.5-2.5x faster than the compressed one. Best block size falls from 32 to 8 as k rises. "We
assign docIDs according to BP ordering ... This leads to ... tighter upper bounds for blocks".
There is no BM25 result in the paper.

**Superblock pruning (SP)** [V] (Carlson, Xie, He, Yang, SIGIR 2025; MS MARCO, SPLADE, i7-1260P
AVX2): superblocks of c = 64 blocks of b = 8 docs. Rank-safe: 2.15 ms vs BMP 2.70 at k=10, 10.5
vs 13.9 at k=1000 ("up to 1.3x"). With rank-safe settings only 24.2% of superblocks are pruned at
k=10 (15.7% at k=1000) while 96.6% of blocks are; the paper's 2.3-9x gains are at 99-99.9% recall
budgets using an average-bound test and threshold over-estimation. Accumulating bounds
superblock-at-a-time instead of term-at-a-time is "up to 1.89x faster" (L1 reuse). Extra space
about 2 GB (b=8) on a 37 GB raw index.

**Lightweight superblock pruning (LSP)** [V] (Carlson, Xie, Shah, Yang, SIGIR 2026, arXiv
2602.02883): always visit the top-gamma superblocks, drop the average bound; 4-bit block maxima
and SIMDBP-256* compression; "1.8-12x faster than BMP while using 3.3x less memory", "up to 17x
faster than SP"; best with 4 <= b <= 16 and b x c <= 256. Approximate by design (gamma = 250-2000).

**Other 2025-2026 learned-sparse work** [L, abstracts only]: Seismic and successors (static
pruning, never rank-safe; 3 ms at 98% accuracy on 138M MS MARCO v2 passages, less than 8x slower
for 15x more data [V, Bruch et al. ECIR 2025]); "Compact and Efficient Indexes for Learned Sparse
Retrieval" (arXiv 2610.12300); graph-based GRIP (arXiv 2610.30425); GPUSparse (arXiv 2606.26441,
exact on GPU). None targets exact BM25 on CPU. I found no 2025-2026 paper that beats
Range-MaxScore/BMP-style processing for rank-safe BM25; the frontier moved to approximate LSR.

**Score-at-a-time** [V] (IOQP, Mackenzie, Petri, Gallagher, DESIRES 2022): exhaustive BM25 on MS
MARCO passages at k=1000: mean 5.8 ms, P99 17.5 ms (JASSv2: 8.2 / 30.5); Gov2 BM25: 16.7 / 43.1.
Latency is nearly flat in k and bounded by a postings budget, but exactness requires processing
every posting and scores are 8-bit impacts.

**Anytime ranking over clusters** [V] (Mackenzie, Petri, Moffat, TOIS 2021): reorder documents
into topical ranges, keep a per-term per-range bound U_{t,i}, sum them ("BoundSum"), visit ranges
in decreasing order, stop safely when the next range's sum is at or below theta. This is BMP with
very large blocks; it helps MaxScore and WAND, less so BMW/VBMW whose block bounds are already
tighter.

**Document order** [V]: Kane and Tompa (SIGIR 2018, Table 1): BMW top-10 on GOV2 18.93 ms with
random order vs 6.10 ms with URL order (3.1x); ClueWeb09B 54.51 vs 24.68 (2.2x). Mackenzie and
Moffat (CIKM 2020, Table 5, ClueWeb12B, k=1000, median): BP reordering vs random gives WAND 1.8x,
BMW 2.4x, VBMW 2.6x, exhaustive 0.9x. Mallia 2021: "BP reordering results in fewer live blocks".
Every BMP/SP/LSP result above is on BP-ordered collections.

### 2.2 What production engines do now

**Lucene** [V]. Block-max WAND in 8.0; block-max MAXSCORE for top-level disjunctions since July
2022; Grand (Elastic, Sept 2023): on 10M Wikipedia docs with 2-24 high-frequency terms (df
400K-4M), "it only takes 8 terms before exhaustive evaluation runs faster than top-k
optimizations", and at 24 terms WAND/MAXSCORE were 2.5x slower than exhaustive; some learned
sparse queries ran 5x slower with WAND. The fix (announced for Lucene 9.8) merged MAXSCORE with
the windowed bit-set accumulator ("BS1"). Lucene 9.9 added required-clause detection ("(the) +quick +fox",
OrHighHigh +11%). Lucene 9.12 (PR 13585) inlined skip data with exactly two levels carrying
impacts: every 128 docs and every 4,096 docs. Lucene 10.2 encodes dense postings blocks as bit
sets and intersects them with bitwise AND (counts 38%-5x faster). Lucene 10.3 "vectorized"
lexical search: +40% on top-100 disjunctions and conjunctions vs 10.2; the enabling PR (14701)
makes `MaxScoreBulkScorer` and `BlockMaxConjunctionBulkScorer` evaluate term-at-a-time inside a
window (OrHighHigh +27.8%, AndHighHigh +30.5%, OrStopWords +23.2%; filtered conjunctions -9%).

`MaxScoreBulkScorer` (source read) [V]: inner window 4,096 docs with a bit set and a score array;
outer windows from the essential clauses' block boundaries, grown until each clause yields about
32 candidates per window; partition chosen as a knapsack heuristic, sorting clauses by
`maxWindowScore / cost` ("the optimal set of non-essential scorers is the subset ... whose sum of
max window scores is less than the minimum competitive score that maximizes the sum of costs");
a single essential clause is iterated directly; `firstRequiredScorer` turns non-essential clauses
into required ones when the rest cannot reach the threshold; non-essential clauses are applied
last-to-first with a branch-free `filterCompetitiveHits`; float sums are padded with
`MathUtil.sumUpperBound`.

**turbopuffer FTS v2** [V] (Grand, Gallant; blog, Dec 2025-Jan 2026): same vectorized block-max
MAXSCORE, about 256 postings per block; "up to several times faster than block-max WAND" on long
queries. On a 5M Wikipedia export: "the" 3.9 ms, "the who" 4.8 ms, "lord of the rings" 4.2 ms
(top-10). On a 200M-doc Common Crawl namespace, top-20, one thread, index in RAM:

| query (terms) | total postings | ms | essential postings (most of the run) |
|---|---:|---:|---:|
| singer (1) | 0.86M | 1.0 | 0.86M |
| pop singer (2) | 5.8M | 9.6 | 0.86M |
| pop singer songwriter (3) | 6.1M | 5.5 | 0.29M |
| ... born 1989 (6) | 24.5M | 21.0 | 0.29M |
| ... won best country song (10) | 72.4M | 61.6 | 1.15M |
| ... time person of year (14, includes "of") | 363.4M | 107.7 | 2.57M |

Fitted latency ~ C x N^K from 1M to 200M docs: K = 0.63, 0.84, 0.92 for the 6-, 10- and 14-term
queries; ~ top_k^K with K = 0.19-0.46 ("multiplying top_k by 10 only increases latency by 65%").
Takeaway in their words: "the total number of postings of essential terms sometimes has a bigger
impact on BM25 latencies than total number of terms".

**Tantivy and ParadeDB** [V, local source `/Volumes/ExternalData/repos/_ext/tantivy`, the
paradedb/tantivy fork at bac3b26]. Upstream design: 128-doc blocks, each storing the
(fieldnorm id, tf) pair that maximizes BM25 (`src/postings/skip.rs:175`), block-max WAND for
unions (`block_wand_union.rs`, the Ding-Suel algorithm). ParadeDB 0.26 added
`boolean_query/block_maxscore.rs`: used when there are at least 3 terms and at least one posting
per 256 doc IDs; bounds over outer windows of at least 8,192 docs; terms sorted by bound per
posting; the weak prefix whose bounds sum to at most the threshold is deferred; strong terms are
accumulated into a 4,096-entry score array with a 64-word bitmap; weak terms are then applied in
reverse with pruning; all bounds padded by `1 + (n+1) * f32::EPSILON`. `block_wand_intersection.rs`
leads with the rarest term in 128-doc windows and skips a window when the summed block maxima
cannot beat the threshold. ParadeDB reports the MAXSCORE path made a 10-term OR on 28.7M Hacker
News rows about 6x faster at p50 (blog, Oct 2026).

**PlanetScale TIN** [V for quotes, L for mechanism; see `research/notes/tin.md`]. Postings are
ctids in two-level bitmaps (256-page masks, per-page offset masks); "a block-max algorithm" for
top-k; by default terms in more than 10% of documents are not scored ("dense-term elision").
TIN v1.0.6 on 150M Stack Exchange docs, 8 vCPU, x86 / ARM: exact scoring (`TIN_FULL`) 85 / 58 QPS
disjunction (p99 331 / 548 ms), 501 / 336 conjunction; default elision 236 / 143 and 842 / 594;
ParadeDB 0.26.0: 65 / 45 and 169 / 142. ParadeDB measured that elision changes at least one of
the top 10 for 88.2% of disjunction queries, and that the benchmark's 2-15-word spans include
all-stopword queries ("is it", "to a", "is to") which dominate the latency gap. TIN reads 106
MB/query with exact scoring vs 31 with elision.

Derived [E]: 85 QPS on 8 vCPUs is about 94 ms of CPU per exact disjunction; ParadeDB about 123
ms; TIN with elision about 34 ms. The corpus is roughly 10-15 billion postings, the same order as
ClueWeb09B, where Range-MaxScore needs 1.65 ms on average and under 7 ms for 6+ terms with real
queries, reordered documents and 8-bit scores. Even allowing 5x for the harder query mix, natural
order and exact float scoring, there is plausibly an order of magnitude between today's exact
Postgres engines and what the algorithms allow.

### 2.3 Threshold estimation and priming

- **k-th highest score per term (Q^k)** [V]. Kane and Tompa (SIGIR 2018): store the k-th highest
  score of every list with at least k postings, start at the max over query terms; overhead under
  0.01% at k=1000; BMW on GOV2 5.29 to 5.23 ms at k=10 and 17.03 to 14.74 at k=1000. Never an
  overestimate *on a static index*.
- **Oracle headroom in doc-at-a-time engines** [V]. Petri et al. (SIGIR 2019, Gov2, BMW mean):
  2.3 ms cold, 2.1 with Q^k, 1.6 with the true threshold at k=10; 9.7 / 6.7 / 5.0 at k=1000. "Up
  to approximately 30% when k=10 and 50% when k=1000". Gains need the estimate above about 0.9 of
  the true value; at 0.75 they are "moderate (only)". Mallia et al. (CIKM 2020, ClueWeb09B):
  k=10 MaxScore 20.01 to 18.43 ms and BMW 15.42 to 11.79 with an oracle; k=1000 BMW 43.45 to 30.53.
  Mackenzie and Moffat (CIKM 2020): Q^k alone is x1.0-1.2 at k=1000.
- **Pairs and triples** [V]. Mallia et al. 2020: storing the k-th score for selected term pairs
  and triples gives estimates at 0.99 / 0.96 / 0.93 / 0.90 / 0.83 of the truth across five
  buckets of increasing query length (k=1000; the bucket labels were lost in my text extraction,
  the group's usual buckets are 2, 3, 4, 5 and 6+ terms [L]), in a few microseconds, with zero
  overestimates; single-term quantiles and ML regressors are the next-worst methods after Taily.
  PISA ships this as `tools/kth_threshold.cpp` (local tree).
- **Sampling** [V]. A 0.2-1% document sample gives 0.89-0.94 regardless of query length but can
  overestimate, which forces a re-run (Mallia 2020; Petri 2019 describe the re-run protocol).
- **Real documents from a first tier** [V]. Rossi et al. (SIGIR 2013): a small first tier of
  high-impact postings; BMW-t uses it only for the threshold, stays rank-safe, and is about 10%
  faster than BMW; BMW-CS uses it for candidates, 40x faster but not guaranteed. Shao et al.
  (SIGIR 2021, window navigation with adaptive probing) [L, read only through a citing thesis]:
  visit promising doc-ID windows first to raise the threshold, then the rest, safely.
- **Threshold changes the access path, not just the skip rate** [V]. Siedlaczek, Mallia, Suel
  (WSDM 2022): with a good estimate, MaxScore can use precomputed *intersections* as essential
  lists; every top-k document must fall in a "critical result class" (a subset of terms whose max
  scores reach the threshold). ClueWeb09B, k=1000: essential postings per query 1.23M (MaxScore),
  1.06M (with estimate), 0.23M (with all pair intersections); 10.62 to 4.64 ms on quantized
  indexes. Same paper: MaxScore on raw tf indexes 22.91 ms vs 10.62 ms on quantized ones, i.e.
  computing BM25 from tf and length at query time is about half the cost of MaxScore.

### 2.4 Scaling, summarized

| axis | what is known | source |
|---|---|---|
| collection size | MAXSCORE latency ~ N^0.63 to N^0.92 for 6-14 term queries (1M to 200M docs); long stopword-bearing queries are near-linear | turbopuffer [V] |
| | BMP-style bound summation is exactly linear in N/b per term | BMP, Mallia 2021 [V] |
| query terms | VBMW 13x slower from 2 to 6+ terms, MaxScore 2.2x, Range-MaxScore 15x (from a much lower base) | SIGIR 2017, WSDM 2021 [V] |
| | WAND/MAXSCORE without windowed accumulation lose to exhaustive at 8+ frequent terms | Elastic 2023 [V] |
| | cost tracks essential postings, not total postings | turbopuffer [V] |
| k | ~ k^0.2 to k^0.46 for MAXSCORE; BMP block 8: 15.0 to 27.6 ms from k=10 to 1000; DAAT slows 3-5x from k=10 to 1000 | turbopuffer, BMP, WSDM 2021 [V] |
| common terms | "stopping" is x1.3-1.5 at the median and up to x2.8 at P95 (k=1000); TIN elision is x1.3-2.8; ParadeDB stopwords x2 | Mackenzie-Moffat, PlanetScale, ParadeDB [V] |
| doc order | 1.8-3.1x for block-max methods | Kane-Tompa, Mackenzie-Moffat [V] |
| SIMD width | block-max sums: SSE 155, AVX2 81, AVX-512 67 (us, 25M docs, block 64); TIN exact disjunction 1.47x faster on AVX-512 Xeon than Graviton4 | Mallia 2021, PlanetScale [V] |

### 2.5 Local facts about our kernel

- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` [V]: `or_blocks` allocates `vec![0f32; B]` and
  `vec![0u64; B]` per query per segment, `add_term_blocks` walks every single and multi of every
  term, the result is collected into 16-byte tuples, `search_into` builds a `BinaryHeap` of all of
  them, and every popped block calls `seek(t, &mut (0, 0), b)` for every term: two binary
  searches from scratch per term per block. All rows in `present` (the OR of all masks) are
  scored for all terms, so one stopword in the query means 64 rows x m terms per visited block.
- Exactness is defined by tests as `top_k == top_k_exhaustive` bit for bit, with scores summed in
  query-term order in f32 (`score_block`), ties to the lower id, and blocks pruned only when
  `ub * (1 + 1e-5) < theta` (strict).
- `/Volumes/ExternalData/repos/open-search-bench/data/pw-bitbm25-v5.log` [V]: Wikipedia 4.64M
  docs, Apple M4. One client: top-10 OR 1,433 QPS (p50 0.49 ms, p99 1.92), AND 1,574, COUNT OR
  4,089. Eight clients: OR 3,052 (2.1x), AND 7,196 (4.6x), COUNT OR 12,445 (3.0x).
- Density of terms (computed from the df arrays other agents exported, Bernoulli occupancy of
  64-row blocks) [E on the model, V on the df data]:

| corpus | terms touching at least half of all blocks | their share of block entries | of postings | dense u8 bound arrays | today's 5 B/entry for the same |
|---|---:|---:|---:|---:|---:|
| Wikipedia 4.64M (3.96M terms) | 1,929 (df/N >= 1.1%) | 32.9% | 60.0% | 140 MB | 526 MB |
| MS MARCO 5M (1.26M terms) | 446 | 22.2% | 51.2% | 35 MB | 128 MB |

  At 90% block coverage: 492 terms (df/N >= 3.6%) on Wikipedia hold 38.7% of postings. A term in
  1% of rows still touches 47% of 64-row blocks. BM25 does not make these terms negligible: U is
  about 1.5 at df/N = 50%, 3.0 at 25%, 5.1 at 10%, 10 at 1%, 20 at 0.01% (Lucene idf, k1 = 1.2).
- The worktree already has a lab (`engine/src/lab.rs`) with phase timers, a `savings` counter
  (per-row bound filter, oracle priming) and a `topk_v2` prototype: dense f32 bounds, a seed of
  the 32 best blocks, one ascending sweep with galloping cursors and a NEON 64-lane presence
  filter (`rows_reaching`). It still walks all entries of all terms and allocates B floats.

---

## 3. Which techniques cut our kernel's work the most

Cost today, per segment [E]: zero 12B bytes; sum_t e_t scattered read-modify-writes; scan B;
heapify C candidates of 16 bytes; then per visited block 2m binary searches plus up to 64m exact
score evaluations (one f32 division each).

At 150M rows (B = 2.34M) for an 8-word span with five very common words: 28 MB zeroed, about
12-15M entry visits, a 37 MB heap, and for every visited block about 16 cache-missing binary
searches over arrays of up to 2.3M entries and 512 divisions. My estimate is 50-100 ms, no better
than TIN_FULL [E]. The same query should need the entries of two or three essential terms, a few
tens of thousands of block tests, and exact scores for a few thousand rows.

| technique | what it removes | evidence | expected effect on a long, stopword-bearing OR [E] |
|---|---|---|---|
| Essential / non-essential / required split before accumulation | walking stopword entries (the bulk of sum e_t) | turbopuffer, Lucene, WSDM 2022 | 3-10x fewer entries |
| Safe priming from stored documents | makes the split possible at time zero; shrinks the set of blocks to order | Petri 2019 (need >= 0.9 of truth), Mallia 2020 (pairs reach 0.83-0.99) | prerequisite; alone 1.1-1.5x |
| Row filters in live blocks (presence classes, then tf test) | 64m divisions per block down to a few rows | WSDM 2022 critical classes; Dimopoulos posting bitsets; lab `savings` | 5-50x fewer exact scores |
| Dense u8 arrays + SIMD + windows | f32 scatter, 12B-byte arrays, binary searches | Mallia 2021 Table 6 (8-18x), SP (1.89x from locality) | 8-18x on dense terms' accumulation; fixes 8-client scaling |
| Buckets in block order instead of a heap | heapify and log-time pops over a 37 MB heap; random seeks | BMP source | removes a phase; enables forward cursors |
| Superblock bounds for pruning | whole 4,096-row ranges | SP: 24% of superblocks pruned, 1.3x, on BP-ordered data | under 1.3x; not worth index bytes for pruning alone |
| Document reordering | loosens nothing, tightens every bound | 1.8-3.1x in DAAT block-max engines | large but costly; measure before building |

Two structural remarks.

1. **Best-first (BMP) and window order are both needed.** Best-first raises theta fastest and
   yields a resumable stream (the `Cursor` API can continue instead of re-running with 2k), but
   it needs every candidate's bound before scoring anything, so it cannot let a rising theta
   shrink the essential set. Window order (Lucene, Dimopoulos) lets theta shrink the essential set
   as it goes and is sequential, but wastes work on early windows. Priming removes most of the
   second weakness. Recommended shape: prime, then process windows of 4,096 blocks with a
   partition that is recomputed when theta crosses the next boundary; inside a window, or after a
   first sampled pass, order live blocks by coarse bound bands, each band in ascending block order
   so cursors only move forward.
2. **64 rows per block is coarse for mid-frequency terms.** A 1% term is in half the blocks; TIN's
   block is a heap page (about 14 rows for this corpus [E]) and BMP/LSP prefer 8-32. We should not
   shrink blocks (the bitmap is the point); the row filters recover row granularity from the
   masks at a few nanoseconds per block.

### 3.1 The pipeline the ideas below add up to (flat OR, one segment)

```
U[t]  = idf[t] * unit * max_bound_byte[t]                 # per-term ceiling
# 0. prime: exact scores of real rows (Idea 2)
for b in blocks_of(champions of each term, pair champions of dense pairs): score_block(b); done.add(b)
theta = heap.kth() if heap.len() == k else -inf
# 1. partition, strict comparisons (Idea 1)
order terms by U[t] / entries[t] ascending
NE       = longest prefix with sum(U) < theta ;  S_ne = sum(U over NE) ;  ESS = the rest
required = { t in ESS : theta > sum(U over all) - U[t] }
# 2. candidates, one window of 4,096 blocks at a time (Ideas 1 and 4)
for each window:
    if required: cand = AND of required terms' entries (rarest leads, others gallop)
    else:        acc[4096 x u16] = ceil(S_ne); add BM_t for t in ESS (dense: SIMD, sparse: scatter)
                 cand = blocks with acc >= floor(theta)
    for b in cand, ascending (forward cursors), b not in done:
        rows = rows whose ESS bounds + S_ne reach theta          # bit ops on ESS masks (Idea 3)
        if rows == 0: continue                                   # no non-essential term touched
        fetch NE entries of b; rows &= rows whose real block bounds reach theta
        for dense t with x_t = theta - (other terms' block bounds) > 0:
            rows &= residual_tf_test(t, x_t)                     # multiply-compare, no division
        for r in rows: heap.push(id[r], exact score in query-term order)
    if theta passed the next partition boundary: recompute NE, ESS, required
```

Work is O(entries of essential or required terms) + O(m x candidate blocks that survive the
essential bound) + O(m x rows in a critical class). Per-query scratch is 8 KB plus the cursors.
For a resumable `Cursor`, keep the candidates that failed only the theta test in coarse bound
bands (each band ascending in block number) and continue from the top band when the host asks for
more, instead of re-running with 2k.

---

## 4. Ideas for our kernel

Each idea lists the mechanism, why it is safe, the expected gain, the smallest experiment, and how
the result extrapolates. All experiments use the existing lab tool and the `span` query set (2-15
consecutive corpus words, as in the TIN benchmark), on prefixes of 0.5M, 1M, 2M and 4.64M rows so
that every counter gets a fitted exponent K in count ~ N^K. Counters extrapolate to 150M with K;
times come from multiplying counters by per-operation costs measured on arrays allocated at
150M-row sizes (2.34 MB per dense term), which a laptop can do.

### Idea 1. Essential-driven candidate generation (MaxScore partition inside the block loop)

Mechanism.
- Per term keep its largest bound byte (1 byte). U_t = idf_t x unit x that byte.
- With a threshold theta0 from Idea 2 and a full heap: order terms by U_t / e_t ascending
  (Lucene's knapsack heuristic) and take the longest prefix NE with sum U_t < theta0 (strict).
  S_ne = that sum. The rest are essential.
- A term t is *required* when theta0 > sum of all U minus U_t (strict): no row without it can
  qualify. If any term is required, candidates are the AND of the required terms' block lists,
  led by the rarest with galloping seeks into the others (the code path `and_blocks` already has).
  Otherwise candidates are the union of essential terms' entries.
- Candidate bound: sum over essential terms of BM_t(b) plus S_ne. Blocks below theta are dropped
  without ever touching a non-essential term.
- For a surviving block, fetch the non-essential entries (O(1) for dense terms after Idea 4, a
  forward gallop otherwise), replace S_ne by the real bounds, re-test, then hand over to Idea 3.
- Re-partition whenever theta crosses the next boundary (Lucene's `nextMinCompetitiveScore`).

Why it is safe. A row holding only NE terms scores at most S_ne < theta0 <= final theta, so it
cannot enter even on a tie. A row in block b scores at most the essential block bounds plus S_ne.
theta0 is the k-th exact score of k real, live, matching rows.

Expected gain [E]. Entries walked fall from sum_t e_t to those of the essential terms, or of the
rarest required term. For the example span above about 8x; turbopuffer's table shows 20-140x in
postings terms on real long queries. The competitor already does part of this: TIN has a
"sparse" driver that "drive[s] from the rarest required term" (tin.md 2.5) [L].

Smallest experiment. Counters only: for each span query record sum e_t; essential entries under
(i) the final theta (oracle), (ii) theta0 from Idea 2; the entries of the rarest required term
when one exists; candidate blocks surviving the essential bound. Kill if essential entries under
realistic priming exceed half of all entries on the span set, or if K for essential entries is
not below K for all entries.

Extrapolation. Entry counts are exactly linear in N for fixed df/N; the essential set shrinks as N
grows because theta grows, so K < 1 is expected (turbopuffer: 0.63-0.92). Cloud nodes change only
the per-entry constant.

### Idea 2. Safe threshold priming from stored documents

Mechanism.
- Per term with at least a few thousand postings, store the 16 rows with the largest bound byte
  ("champions": 64 bytes per term, a few MB per segment).
- For the densest 64-128 terms, store 16 rows per *pair* with the best combined score at build
  time (about 2,000-8,000 pairs, well under 1 MB). On merge, take the union of the inputs' lists,
  rescore under the new statistics, keep 16; never rebuilt from scratch.
- At query time, before anything else: collect the blocks holding the champions of the query's
  terms and of its dense pairs, score those blocks through the normal exact path, mark them done.
- Optional second source when the heap is still not full or weak: run the AND of the two or
  three highest-U terms over a short prefix or a stride sample of windows and score what it finds.

Why it is safe. Nothing is estimated. The heap holds exact scores, under current statistics, of
rows that are live, pass the host filter and match the query. Stored k-th *scores* (Kane-Tompa)
would be unsafe for us: after a delete, a filter, a merge with different statistics, or an AND
query, the documents that justified the number may no longer count. Storing rows instead of
scores removes that failure mode.

Expected gain [E]. In DAAT engines 10-50% (section 2.3). Here it is what lets Idea 1 start with a
partition instead of treating every term as essential, and what bounds the number of blocks that
need ordering. Pair champions should make theta0 essentially exact for two-term all-dense
queries.

Smallest experiment. For the span set and for all-dense pairs and triples, report theta0 / theta
by query length for: champions only; plus dense-pair champions; plus the AND-prefix sample; and
the resulting essential-entry counts from Idea 1. Target from Petri 2019: at least 0.9 for most
queries. Kill the pair lists if they do not move the all-dense cases.

Extrapolation. theta0 / theta is a ratio; check it is stable or improving across the four prefix
sizes. Cost is fixed per query (tens of block scores).

### Idea 3. Row-level filters before exact scoring

Mechanism, applied to a block that passed the bound test.
1. Presence classes. From the terms' row masks and block bounds, compute the rows whose summed
   bound reaches theta (the WSDM 2022 "critical result classes", evaluated with bit operations).
   The lab's `rows_reaching` does this with 64 saturating u8 lanes; do it first for essential
   terms only (with S_ne) so most blocks die before non-essential terms are fetched.
2. Residual tf test for dense terms. A qualifying row must get from each term t at least
   x_t = theta - sum of the other terms' block bounds. When x_t > 0, tf / (tf + c0 + c1 dl) >= y
   is equivalent to tf (1 - y) >= y (c0 + c1 dl): a multiply-compare over the block's tf bytes and
   lengths, no division. Test against x_t (1 - 1e-5); a tf byte of 255 always passes.
3. Exact scores only for surviving rows, summed in query-term order.

Why it is safe. If a row's score reaches theta then every term's contribution is at least theta
minus the others' upper bounds; presence sums use bounds that dominate real contributions.

Expected gain [E]. Exact evaluations per visited block fall from |present| x m (64m when a
stopword is in the query) to the few rows in a critical class; the lab's `savings` command
already counts the presence part. The residual test matters for all-dense queries, where every
row is present for every term and only magnitudes separate them.

Prior art. Bit-sliced threshold functions over bitmaps: Rinfret, O'Neil, O'Neil (2001) and Kaser,
Lemire (2016, "BSTM"); posting bitsets at 8 sub-blocks per block: Dimopoulos 2013; lookup-state
pruning: WSDM 2022; Lucene's `filterCompetitiveHits`. The residual tf test I did not find
published; it is elementary.

Smallest experiment. Extend `savings`: rows passing (a) essential-only presence, (b) all-term
presence, (c) presence plus residual test, against rows that actually enter the heap. Then time
`rows_reaching` plus the residual test per block on the M4.

Extrapolation. Pass rates fall as theta rises with N; a 4.64M-row measurement is an upper bound
for 150M.

### Idea 4. Dense direct-indexed bound and mask arrays, SIMD sums in cache-sized windows

Mechanism.
- For a term present in more than about a quarter of all blocks, store its bound bytes (and
  masks) indexed directly by block number instead of (u32 block, u8 bound) pairs. Break-even is
  one fifth of blocks; above it the index gets *smaller* (table in 2.5: 140 MB instead of 526 MB
  on Wikipedia for 1,929 terms) and a lookup is O(1).
- Accumulate bounds a window at a time (4,096 blocks = 262,144 rows): a u16 accumulator of 8 KB
  that lives in L1, dense terms added with SIMD (u8 x u8 weight into u16, saturating), sparse
  essential terms scattered with a forward cursor, then one compare against the quantized
  threshold to get a 64-word liveness mask. No per-query array proportional to B.
- Order live blocks with coarse bound bands (BMP uses one bucket per u16 value); each band is
  filled in ascending block order, so draining a band needs only forward cursors.

Why it is safe. Each term's integer weight is rounded up, the threshold down; additions saturate
and a saturated sum is treated as live; the float comparison keeps the existing 1e-5 margin.

Expected gain. Mallia 2021 Table 6: 8x (SSE-class) to 18x (AVX-512) over a scalar dense loop at
64-doc blocks; ours is a scalar *scatter* in f32, so at least that. SP: 1.89x from
superblock-at-a-time locality. Removes 12B bytes of zeroing, the candidate vector and the heap,
which is the likely cause of OR's 2.1x eight-client scaling (AND gets 4.6x).

Smallest experiment. Synthetic, at full scale: 8 arrays of 2.34M bytes, sum into 8 KB windows with
NEON, compare with the current scatter; run 1 and 8 threads. Then the real thing on Wikipedia and
re-measure 1-to-8-client scaling. Kill criterion: none expected; if 8-thread scaling does not
improve, the bottleneck is elsewhere and the profile must be redone.

Extrapolation. The synthetic test is already at 150M-row size. For x86 multiply NEON times by the
SSE : AVX2 : AVX-512 ratios 155 : 81 : 67; PlanetScale's own exact disjunction is 1.47x faster on
AVX-512 Xeon than on Graviton4.

### Idea 5. An exact path for all-dense queries

The competitors' worst queries are spans made only of very common words. TIN answers them by not
scoring (88% of its disjunction top-10s differ from exact); ParadeDB and TIN_FULL pay hundreds of
milliseconds at p99.

Mechanism. All terms have dense arrays (Idea 4): sum bounds over all blocks with SIMD (about
2.3 MB per term at 150M rows, under a millisecond for a few terms [E]); theta0 from pair
champions (Idea 2); for live blocks run the residual tf test (Idea 3) on 64 rows per term, then
exact scores for survivors. Fallback when too many blocks are live: vectorized exact scoring of
whole blocks (shared c0 + c1 dl per row, one SIMD division per term per 4-16 rows), which is
still a bounded cost.

Expected gain [E]. If block bounds leave 10-30% of blocks live, a two-stopword query at 150M rows
costs about 0.5 ms (sums) plus a few ms (residual tests), against a full exact scan of roughly
15-45 ms per dense term (NEON to AVX-512 class). Unknown: how loose summed block maxima are when
every row holds every term (the maxima come from different rows).

Smallest experiment. For pairs and triples of the 100 most frequent terms: fraction of blocks with
summed bound at or above the true theta, at the four prefix sizes; residual-test pass rate; time
per query. Kill the block-max stage for this class if the live fraction is above 30% and does not
fall with N; keep the vectorized exact scan as the answer.

Extrapolation. The live fraction should fall with N (theta rises, the per-block bound distribution
does not move), so the laptop number is conservative.

### Idea 6. Tighter bounds through segment-local row order (measure first)

Mechanism. Rows inside an immutable segment can be in any order (the id array maps them back).
Candidates, cheapest first: bucket rows by length (makes length-driven bounds of common terms
tight within a block); order by a similarity sketch; recursive graph bisection at merge time.

Expected gain. 1.8-3.1x for block-max DAAT methods (Kane-Tompa, Mackenzie-Moffat); every
BMP/SP/LSP number in the literature assumes BP order, so our natural-order results will be worse
than papers suggest until this is measured.

Smallest experiment. Build 1M Wikipedia rows four ways (shuffled, natural, length-bucketed,
BP via an offline tool) and count live blocks at the true theta for the span set. Proceed only if
the best order removes at least half of the live blocks relative to natural order.

Risks. Build and merge cost; loses heap-order output for unscored scans; interacts with
block-aligned merging proposed elsewhere.

### Not recommended for now

- Superblock bounds as a pruning device (section 3). Keep the 4,096-block window as a unit of
  work and, if wanted, a per-window bound to choose which windows to sample first.
- Variable-size blocks (VBMW): incompatible with aligned bitmaps, and aligned blocks are what
  make bound sums vectorizable.
- Impact-ordered / score-at-a-time layouts: exactness needs every posting; they would double the
  index.
- Anything with alpha, beta, gamma, mu, eta below 1 (BMP, SP, LSP), static pruning (Seismic),
  elision or stopping: not rank-safe. They are legitimate *opt-in* modes later.
- Large k (analytics hosts asking for thousands of rows): above k of roughly 10^3-10^4 switch to
  exhaustive vectorized accumulation inside live blocks (Range-DRAAT wins there in Mallia 2021).

---

## 5. Where exactness can be lost: checklist

1. Partition tests must be strict (sum of non-essential U < theta) because ties go to the lower
   id; "required" likewise. No threshold-based pruning before the heap holds k real hits.
2. A bound must dominate the f32 score as the kernel computes it, and a sum of bounds must
   dominate the f32 sum in canonical order: keep the relative margin (kernel 1e-5; Lucene
   `sumUpperBound`; ParadeDB `1 + (n+1) eps`).
3. Integer bound sums: weights rounded up, threshold rounded down, saturating adds, saturated
   means live.
4. Final scores must be summed in one canonical order (query-term order today), whatever order
   the terms were evaluated in, or `top_k == top_k_exhaustive` stops holding bit for bit and
   near-ties flip between plans.
5. Average length drift: scale stored bounds by max(1, avgdl_now / avgdl_then) (already done).
   Champions chosen under old statistics are only less good, never wrong, because they are
   rescored.
6. Deletes, host filters, boolean structure: a champion must be live, allowed and matching before
   it enters the heap. Stored score quantiles cannot satisfy this; stored rows can.
7. No double insertion: blocks scored during priming must be marked done.
8. tf bytes of 255 are escapes: SIMD tests must let them pass.
9. "Rank-safe" in the learned-sparse papers is relative to 8-bit quantized impacts. A third-party
   benchmark reports BMP at alpha = 1 returning 97.4% of the exact float top-10 for SPLADE
   (xpmir/impact-index README) [L]. We must not quote those systems' latencies as "exact".
10. Tantivy, ParadeDB and Lucene quantize lengths to one byte; TIN buckets tf (tin.md 2.6) and
    elides dense terms by default. Any comparison must state which ranking each engine computes.

---

## 6. What a hostile expert reviewer would say

- "This is Dimopoulos 2013 plus BMP 2024 with a bitmap; Lucene, turbopuffer and ParadeDB already
  ship vectorized block-max MAXSCORE." True. The defensible claims are: exact float BM25 under
  changing statistics and deletes; bounds and priming that stay safe under both; AND, COUNT and
  boolean trees from the same bitmaps; and measured wins on the competitor's own workload.
- "Your bounds only look good because the query set is easy. Show the fraction of live blocks at
  the final threshold per query length, in natural order, and the p99." We have not measured it.
- "BMP needs BP order and 8-32 doc blocks; you have 64 rows in insertion order." Ideas 3 and 6.
- "Dense per-query arrays: show eight clients." Today 2.1x on OR. Idea 4.
- "Priming is worth 10% (Rossi 2013, Mackenzie-Moffat 2020)." In DAAT engines. We must show the
  ablation: entries walked with and without theta0.
- "A larger-than-RAM index visited best-first is random I/O." Only live blocks are touched; drain
  bands in block order and prefetch (BMP does); report MB read per query next to TIN's 31-106.
- "Exactness with f32 sums, ties and deletes: prove it." Differential tests against the
  exhaustive path for every new plan, on corpora with heavy ties, deletes and merged segments.
- "Wikipedia at 4.6M rows says nothing about 150M." Report fitted exponents for every counter and
  validate one mid-size point (for example 20-30M rows from a streamed corpus) before claiming.

---

## 7. Open questions

1. What fraction of blocks is live at the final threshold for span queries in natural order, by
   query length, and how does it scale with N? Everything else depends on it.
2. How good is theta0 from 16 champions per term on 6-15 term spans? Mallia 2020 suggests single
   terms are poor on long queries; does the AND-prefix sample close the gap cheaply?
3. For all-dense queries, how loose is the sum of block maxima? If very loose, is a 16-row
   sub-block bound for dense terms (3 more bytes per block) better than the residual test?
4. Does U_t / e_t ordering (knapsack heuristic) beat plain U_t ordering on BM25 spans, where
   mid-frequency terms have high U and many entries?
5. Where is the crossover in k between the pruned path and exhaustive vectorized accumulation on
   our layout (the literature says 10^3-10^4)?
6. How should priming and the partition work across many LSM segments? Prime all segments first,
   largest first, with one shared heap?
7. Selective host filters: when the allowed-rows bitset is sparser than the rarest essential
   term, should the filter drive? Lucene and ParadeDB both special-case this.
8. I could not find a published rank-safe BM25 result for BMP, SP or LSP; all are learned-sparse.
   Is there one?
9. Does TIN_FULL's 85 QPS include tf bucketing (tin.md says yes)? Then no shipping Postgres
   engine computes exact BM25 at this scale, and our baseline must be our own exhaustive path.

---

## 8. Sources

Papers
- Dimopoulos, Nepomnyachiy, Suel. A candidate filtering mechanism for fast top-k query processing
  on modern CPUs. SIGIR 2013. https://research.engineering.nyu.edu/~suel/papers/filter.pdf
- Mallia, Siedlaczek, Suel. Fast disjunctive candidate generation using live block filtering.
  WSDM 2021. https://www.antoniomallia.it/uploads/WSDM21.pdf
- Mallia, Suel, Tonellotto. Faster learned sparse retrieval with block-max pruning. SIGIR 2024.
  https://arxiv.org/abs/2405.01117 ; code https://github.com/pisa-engine/BMP
  (`src/search.rs`, `src/query/live_block.rs`)
- Carlson, Xie, He, Yang. Dynamic superblock pruning for fast learned sparse retrieval. SIGIR
  2025. https://arxiv.org/abs/2504.17045
- Carlson, Xie, Shah, Yang. Efficient sparse retrieval with lightweight superblock pruning. SIGIR
  2026. https://arxiv.org/abs/2602.02883
- Mallia, Ottaviano, Porciani, Tonellotto, Venturini. Faster BlockMax WAND with variable-sized
  blocks. SIGIR 2017. https://www.antoniomallia.it/uploads/SIGIR17a.pdf
- Khattab, Hammoud, Elsayed. Finding the best of both worlds: faster and more robust top-k
  document retrieval (LazyBM). SIGIR 2020. https://web2.qatar.cmu.edu/~mhhammou/SIGIR_20_LazyBM.pdf
- Siedlaczek, Mallia, Suel. Using conjunctions for faster disjunctive top-k queries. WSDM 2022.
  https://par.nsf.gov/servlets/purl/10519413
- Mallia, Siedlaczek, Sun, Suel. A comparison of top-k threshold estimation techniques for
  disjunctive query processing. CIKM 2020. https://www.antoniomallia.it/uploads/CIKM20.pdf
- Petri, Moffat, Mackenzie, Culpepper, Beck. Accelerated query processing via similarity score
  prediction. SIGIR 2019. https://jmmackenzie.io/pdf/pm+19-sigir.pdf
- Kane, Tompa. Split-lists and initial thresholds for WAND-based search. SIGIR 2018.
  https://dl.acm.org/doi/pdf/10.1145/3209978.3210066
- Mackenzie, Moffat. Examining the additivity of top-k query processing innovations. CIKM 2020.
  https://jmmackenzie.io/pdf/mm20-cikm.pdf
- Mackenzie, Petri, Moffat. Anytime ranking on document-ordered indexes. TOIS 2021.
  https://jmmackenzie.io/pdf/mpm22-tois.pdf
- Mackenzie, Petri, Gallagher. IOQP: a simple impact-ordered query processor written in Rust.
  DESIRES 2022. https://ceur-ws.org/Vol-3480/paper-03.pdf
- Rossi, de Moura, Carvalho, da Silva. Fast document-at-a-time query processing using two-tier
  indexes. SIGIR 2013. https://dl.acm.org/doi/10.1145/2484028.2484085 (abstract; thesis abstract
  https://tede.ufam.edu.br/handle/tede/4123)
- Shao et al. Window navigation with adaptive probing for executing BlockMax WAND. SIGIR 2021.
  https://dl.acm.org/doi/pdf/10.1145/3404835.3463109 (seen through a citing thesis:
  https://escholarship.org/content/qt8xm8845k/qt8xm8845k_noSplash_93c068201e67c4ee8fa439d538a44c8b.pdf)
- Bruch, Nardini, Rulli, Venturini, Venuta. Investigating the scalability of approximate sparse
  retrieval algorithms to massive datasets. ECIR 2025. https://arxiv.org/abs/2501.11628
- Kaser, Lemire. Compressed bitmap indexes: beyond unions and intersections. SPE 2016.
  https://arxiv.org/abs/1402.4466
- Mallia, Siedlaczek, Suel. An experimental study of index compression and DAAT query processing
  methods. ECIR 2019. https://www.antoniomallia.it/uploads/ECIR19c.pdf (slides and abstract)

Engineering sources
- Grand. Vectorized evaluation of disjunctive queries. 2025-10-11.
  https://jpountz.github.io/2025/10/11/vectorized-evaluation-of-disjunctive-queries.html
- Lucene `MaxScoreBulkScorer.java` (main).
  https://github.com/apache/lucene/blob/main/lucene/core/src/java/org/apache/lucene/search/MaxScoreBulkScorer.java
- Lucene PR 14701 (term-at-a-time bulk scorers) https://github.com/apache/lucene/pull/14701 ;
  PR 13585 (two skip levels) https://github.com/apache/lucene/pull/13585 ; release notes 10.2
  and 10.3 https://lucene.apache.org/core/corenews.html ; Lucene912PostingsFormat javadoc.
- Grand. Bringing speedups to top-k queries with many and/or high-frequency terms. Elastic, 2023.
  https://www.elastic.co/blog/speedups-top-k-queries-high-frequency-terms
- Grand. More skipping with block-max MAXSCORE. Elastic, 2023.
  https://www.elastic.co/search-labs/blog/more-skipping-with-bm-maxscore
- turbopuffer. Vectorized MAXSCORE over WAND. https://turbopuffer.com/blog/fts-v2-maxscore ;
  Why BM25 queries with more terms can be faster. https://turbopuffer.com/blog/bm25-latency-musings ;
  FTS v2 postings. https://turbopuffer.com/blog/fts-v2-postings
- PlanetScale. Introducing TIN. https://planetscale.com/blog/introducing-tin ; TIN v1.0.6.
  https://planetscale.com/blog/tin-v106
- ParadeDB. PlanetScale released text search and we have a lot to say (Part I).
  https://www.paradedb.com/blog/opening-a-closed-tin
- xpmir/impact-index README (third-party BMP/Seismic exactness numbers).
  https://github.com/xpmir/impact-index

Local
- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (kernel query path, tests)
- `/Volumes/ExternalData/repos/_ext/tantivy/src/query/boolean_query/block_maxscore.rs`,
  `block_wand_union.rs`, `block_wand_intersection.rs`, `src/postings/skip.rs`
- `/Volumes/ExternalData/repos/_ext/pisa/include/pisa/query/algorithm/block_max_maxscore_query.hpp`,
  `range_query.hpp`, `tools/kth_threshold.cpp`
- `/Volumes/ExternalData/repos/open-search-bench/data/pw-bitbm25-v5.log` (kernel throughput, 1 and 8 clients)
- `/Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec/engine/src/lab.rs`
  (existing counters and the `topk_v2` prototype)
- `/Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec/research/notes/tin.md`
  (another agent's TIN teardown, used for TIN internals)
