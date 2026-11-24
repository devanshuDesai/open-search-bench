# Research digest

What each research note (in this folder) found, what the kernel took from it, what measurement overturned, and what is still open. Condensed from the notes by four readers; the notes themselves hold the sources and the reasoning. Numbers are as the notes report them (vendors' own benchmarks unless said otherwise).

## [tin.md](tin.md)

Teardown of PlanetScale TIN (closed Rust/pgrx Postgres AM, ctid-keyed two-level bitmaps): its real speed sources are dense-term elision, a per-(term, 256-page group) bound directory read before payload, 4-bit tf buckets and AVX-512, and the note lists what it would take to claim faster and smaller than TIN.

**Findings**

- Postings are ctids stored as two-level bitmaps (256-bit page-group mask, then up to 291-bit offset mask per page); PlanetScale claims about 1 / 7 / 25 bits per posting for high / medium / rare terms.
- Default scoring drops terms with df >= 10% of N (dense_ratio 0.10). By PlanetScale's own v1.0.6 numbers this is worth 1.68x on conjunctions, 2.78x on disjunctions, 1.33x on phrases and 2.29x on mixed over TIN_FULL; it changes 47.8% of top-10 lists (88.2% of disjunctions).
- Even tin.full_score is not exact BM25: tf is quantised into 16 buckets (1, 2, 3-4, 5-9, ...), so tf 9 scored as 5 loses about 8.6% of that term's score; statistics include dead rows, and elision uses immutable-segment statistics only.
- Stannum's EXPLAIN probes [L] show a per-(term, group) bound footer read before any payload, with TF and lengths read only for surviving candidates. A ranked single-term query touched 78 footer pages against 10 payload and 14 TF pages.
- v1.0.6 bar (150M Stack Exchange docs, i7i, 8 pinned vCPU): TIN 842 / 236 / 514 / 413 QPS and TIN_FULL 501 / 85 / 386 / 180 QPS for conjunction / disjunction / phrase / mixed; MB/query 21 / 31 / 28 / 27 (default).
- Index is 50.7 GB with positions for an 85 GB corpus (0.60x); build takes 8m10s on 8 vCPU in 32 GB (about 22 MB/s per vCPU).
- Phrases score as the sum of their terms' BM25, so positions only need checking for candidates that would enter the top k; spans use Boldi-Vigna minimal-interval semantics with a fast path for exact phrases.
- COUNT uses stored exact per-term counts and intersects page bitmaps with the visibility map. TIN is text-only, which makes it 10-22x slower than ParadeDB on filtered and sorted queries.

**Adopted**

- Per-term bound structure read before payload, with tf and lengths read only for survivors: adopted as a bound byte per block, or per stretch of 64 Elias-Fano buckets.
- Compact two-level postings with exact bit-packed tf (idea 3): adopted as Elias-Fano / bitmap-word / two-level-byte containers with 2-bit tf codes plus nibble escapes, replacing the 6 B singles and 17 B multis.
- Removing the N/64 per-query dense array (reviewer point 3): adopted as windows of 4,096 blocks with bound accumulators.
- Positions verified only for surviving candidates (idea 4): adopted as phrases verified rarest word first over AND candidates, with positions in 64-posting chunks at about 10 bits per token.
- Parallel build (idea 6, partly): multi-threaded batched build, but the merge is streamed and single-threaded rather than concatenated.

**Rejected or superseded by measurement**

- 4-bit / log-scale tf buckets: the kernel tried log-scale tf classes and dropped them; it keeps exact tf.
- The size table (ours 9x / 2.8x / 2.6x TIN per posting) and 3,117 MB without positions are superseded: the index is now within 4% of Tantivy on Wikipedia and 16% larger on MS MARCO.
- The linear-scaling projection (about 44 QPS per thread for OR at 150M) assumed OR cost linear in block entries, which the windowed and seeded OR has since changed. It has not been re-measured at scale.
- The 'MS MARCO OR p99 25-100 ms' and 'Tantivy 22 QPS' local figures came from the old harness and are superseded by measurements against native Tantivy 0.27.

**Open**

- A TIN-compatible dense_ratio elision mode, plus exact MaxScore-style non-essential handling of dense terms. Without it a default-vs-default comparison is impossible. The note expects to match TIN's 1.3-2.8x on its trace (kill if under 1.5x on queries with a term above 10% df).
- Superblock directory (64 blocks = 4,096 rows, u64 presence mask, max byte, count) to cut OR work for common terms. Expected 64x fewer entries for a 10%-df term and about 1 MB of directory instead of 40-115 MB of block entries per 3-term query; the target is TIN's 2,700-4,000 pages per query.
- ctid-aligned page directory (heap block, tuple count prefix sums) in place of 8 B ids, giving visibility-map-aware COUNT. Ids would drop from 8 B to about 1-2 bits per row (1.2 GB saved at 150M).
- Block-aligned concatenation merges for disjoint row ranges, which would also make the merge parallel. Target: TIN's 8m10s for 85 GB (22 MB/s per vCPU); kill if more than 3% larger or under 5x on 8 threads.
- Page-touch accounting (distinct 8 KiB pages per query) as a hardware-independent metric against TIN's 21-31 MB/query; each page costs about 2,000 cycles under Postgres.

**Numbers worth citing**

- TIN v1.0.6 top-10 QPS, x86 i7i, 8 pinned vCPU, 150M Stack Exchange docs: default 842 / 236 / 514 / 413; TIN_FULL 501 / 85 / 386 / 180 (conj / disj / phrase / mixed); p99 default 57 / 132 / 120 / 119 ms
- TIN v1.0.6 on Graviton4: 594 / 143 / 381 / 265 default and 336 / 58 / 284 / 125 full
- TIN index 50.7 GB with positions for the 85 GB / 150M-doc corpus (0.60x); build 8m10s in 32 GB; ParadeDB 0.25 52.1 GB, ParadeDB 0.26 67.3 GB
- Elision accuracy (ParadeDB's measurement): 47.8% of queries have at least one result outside the exact top 10 (disjunction 88.2%); 6.4% share none
- TIN COUNT disjunction on Wikipedia: 10,260 QPS (PlanetScale, v1.0.2) or 5,081 QPS (ParadeDB's measurement of 1.0.4)
- Under 1,000 UPDATE/s: TIN disjunction 148 to 125 QPS at about 450 updates/s completed; ParadeDB 17 to 2.2
- Cross-vendor calibration band: two teams measure ParadeDB 0.26 20-40% apart on the same nominal setup
- Stannum [L]: marginal bytes per posting 0.14 B at 100% df, 1.3 B at 10%, 2.8 B at 1%, 4.5 B at 0.1%

**Sources**

- https://planetscale.com/blog/introducing-tin
- https://planetscale.com/blog/tin-v106
- https://planetscale.com/docs/postgres/search/scoring
- https://github.com/planetscale/lead (postgres/src/tf_bucket.rs, bm25.rs)

## [paradedb.md](paradedb.md)

Code-level teardown of ParadeDB pg_search (a Tantivy fork in Postgres pages) plus pg_textsearch, vchord_bm25, GIN and RUM: the public scoreboard, ParadeDB's four post-TIN fixes, and the structural weaknesses an exact engine can exploit.

**Findings**

- ParadeDB is not exact: it uses 1-byte quantised lengths (up to about 12% understated), and its block-max bound (one segment-time (norm, tf) argmax pair per 128-doc block) is unsafe across segments by its own code comment. A default index always has 4 or more segments.
- Its post-TIN fixes cost 9-29% in index size and a reindex: per-posting norm bytes (pnorms) cut fieldnorm pages from 1,513 to 30 but grew the index +9% on HN and +29% on Stack Exchange (52.1 to 67.3 GB).
- MAXSCORE path in the fork (at least 3 terms, dense postings, 8,192-doc outer windows, 4,096-slot score array): about 6x p50 and 8x p95 on a 10-term OR on HN.
- ctid-sorted segments, partition_by=ctid and a heap-block-to-first-DocId map cut visibility page accesses from 1,382 to 30, and single-term COUNT after 1,000 updates from over 7,500 to under 400 buffers.
- Dense-term bitmaps (df >= 10% and >= 128) are used for unscored queries only, in 1,024-doc windows; they halved the Wikipedia COUNT p99.
- Readers re-index the mutable segment (up to 1,000 rows) from the heap on every query: disjunction QPS falls from 17 to 2.2 at 1,000 UPDATE/s. New pages are WAL-logged as full-page images, and read replicas need Enterprise.
- Columnar fast fields sharing DocIds let ParadeDB beat TIN 10x / 11.6x / 21.7x on filtered COUNT, filtered top-10 and top-10 by time (777 / 820 / 378 vs 78 / 71 / 17 QPS, HN 28.7M).
- Long disjunctions are everyone's worst case: TIN_FULL 85 QPS at 106 MB/query, ParadeDB 65 QPS at 128 MB/query at 150M; pg_textsearch p50 grows 35x from 1 to 8+ terms.

**Adopted**

- MAXSCORE-style windowed traversal with a seeded threshold (Idea 1): adopted as ranked OR in windows of 4,096 blocks with bound accumulators, seeding from the best blocks, heaviest-first term addition into saturating byte lanes, and a tf filter.
- Density-tiered posting containers (Idea 2): adopted as inline (df <= 2) / Elias-Fano / bitmap word / two-level bytes, 2-bit tf codes with escapes, and a bound byte per block or per 64-bucket stretch.
- Phrase verification only for surviving rows, with positions addressed per term (Idea 4): adopted, with positions in 64-posting chunks (fixed width for tf=1, Elias-Fano for tf >= 2).
- Exact lengths and bounds kept safe under statistics drift: kept, because the kernel stays exact.

**Rejected or superseded by measurement**

- Direct-indexed arrays for dense terms in exact OR / AND probing (Idea 1 step 4): not built ('dense-term elision' is listed as not built). Window accumulators for ANDs and decoding bound-less AND terms whole were tried and dropped.
- The 440-668 B/doc size gap (66-100 GB projected at 150M) is superseded: the index is now within 4% of Tantivy on Wikipedia and 16% larger on MS MARCO.
- 'OR is BMP over all block entries' and the N/64 dense float array are superseded by the windowed OR.

**Open**

- Postgres host layout (Idea 3): ctid-ordered rows, visibility-map proofs per 64-row block, extent-allocated sections, and COUNT(a OR b) = df(a) + df(b) - COUNT(a AND b). Targets: under 400 buffers for single-term COUNT after 1,000 updates and COUNT within 1.3x of in-process. Kill if more than 10% QPS loss at 1% dirty pages.
- Fast fields as per-block mask generators with zone maps (Idea 5). This is the only regime where ParadeDB beats TIN by 10-22x. Target: filtered top-10 and COUNT within 1.2x of unfiltered.
- Write path (Idea 6): a WAL-logged tokenized delta plus a shared, incrementally maintained delta segment, with concatenation merges that do not renumber. Target: at most 15% read QPS loss at 1,000 updates/s (TIN's level).
- Bigram / next-word acceleration for dense pairs. Without it, stopword phrases dominate the tail, as they do for ParadeDB (cited risk in Idea 4).
- Measure Tantivy's multi-segment bound error (1 vs 8 segments, top-10 agreement with the oracle) to back the claim that the competitors are not exact.

**Numbers worth citing**

- ParadeDB 0.26.0 top-10 QPS at 150M on x86 (PlanetScale's run): 169 / 65 / 166 / 98 conj / disj / phrase / mixed; ARM 142 / 45 / 122 / 79
- ParadeDB Part I (0.26.0-rc.2 vs TIN dense_ratio=2): mixed 81.9 vs 33, conj 133.3 vs 121.2, disj 49 vs 14.1, phrase 115.3 vs 117.4 QPS
- ParadeDB Part II, Wikipedia COUNT, 8 clients: mixed 5,353 vs TIN 2,646; disj 6,731 vs 5,081; conj 7,969 vs 4,371; phrase 3,251 vs 1,436 QPS
- pg_textsearch MS MARCO v2 138M: 17 GB (123 B/doc, no positions) vs ParadeDB 23 GB (166 B/doc with positions); build 17m37s vs 8m55s
- pnorms: +29% index on Stack Exchange (52.1 to 67.3 GB), +9% on HN
- MAXSCORE in the Tantivy fork: about 6x p50, 8x p95 on a 10-term OR (HN)

**Sources**

- https://www.paradedb.com/blog/opening-a-closed-tin
- https://www.paradedb.com/blog/opening-a-closed-tin-part-2
- https://www.tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres
- Grand, Muir, Ferenczi, Lin, From MAXSCORE to Block-Max Wand, ECIR 2020: https://pmc.ncbi.nlm.nih.gov/articles/PMC7148045/

## [features.md](features.md)

Feature-parity matrix (about 120 rows: query types, scoring, analysis, results, data model, operations) for TIN vs ParadeDB vs the kernel, with priorities, the eight kernel primitives that unlock them, and the exact shape of the published benchmark.

**Findings**

- The two competitors are complementary: TIN is text-only with a rich positional language (TINQL); ParadeDB is a covering index with filters, top-k by field, facets, aggregates and joins. Parity means the union of both.
- The benchmark trace has 1,254 verbatim corpus substrings (mean 8.42 words, 2-15 words, with stopwords), each run as conjunction, disjunction and phrase, top-10 and COUNT, with 8 clients and the index about 2x shared_buffers. The trace file is on this machine.
- Trace composition: 91.5% of texts contain a common word, 59.9% contain an adjacent common-common pair, 2.3% are all common words, and 44% of query words are common.
- Phrase scoring semantics differ: TIN sums term scores, while Tantivy scores phrase frequency as a unit. This must be decided before the phrase benchmark (B12, P0).
- Runtime k1/b via a closed-form transform of the stored bound byte was tested: 0 violations in 200,000 cases; the bound loosens by at most 1.048 when only k1 changes (median 1.011, p99 1.8 when b changes).
- Eight primitives cover almost all rows: POS+SPAN (13 rows), SCORE (12), LEX+WOR (9), COL (9), ANA (14), FLD (5), DOC1 (5), IDMAP+MUT (P0 operations).
- Highlighting needs no index support in either product (re-tokenize the text), so a single-document evaluator gives highlight, recheck and a differential oracle in one piece of code.
- Semantic traps for parity claims include adjacent words (AND in TIN, OR in ParadeDB), fuzzy (TIN locks the first character, swap = 2 edits), slop (TIN keeps order), and default accent folding (on in TIN, off in ParadeDB).

**Adopted**

- POS (positions per term) and exact phrase with the two-phase plan (AND first, positions only for survivors): adopted (stage 1 item 4).
- Removing per-query O(N/64) state: adopted (windowed OR). Parallel build: adopted as a multi-threaded batched build.
- Segments with collection-wide statistics (Collection with MANIFEST commits): adopted.
- COUNT by popcount: kept.

**Rejected or superseded by measurement**

- Dense-pair side index (bigram pseudo-terms), slop/proximity/SPAN algebra, SCORE edits (elision mode, boosts), FLD, COL, LEX/WOR, MUT and IDMAP: all not built yet (listed as not built), not rejected by measurement.
- The '3.1 GB without positions' reference figure is superseded: the index now includes positions and is within 4% of Tantivy on Wikipedia.

**Open**

- SCORE: separate the scoring set from the match set. This enables opt-in TIN elision, exact non-essential handling of dense terms, boosts and runtime k1/b through the bound transform. Inside TIN elision is worth 2.78x on disjunctions; 91.5% of trace texts are affected. Kill exact-mode work if under 1.5x on texts with a term of df >= 10%.
- Dense-pair (bigram) side index for the 59.9% of trace texts with a common-common pair. Prior art: SeekStorm reports +15% size for 1.65x p99 and 2.32x p99.9; a combined nextword index gives phrases in a quarter of the time for 26% extra space.
- Single-document evaluator plus differential tests against Lead and pg_search (DOC1). No speed gain, but it delivers highlight and snippets and turns 'we support X' into a disagreement count.
- Span algebra (Boldi-Vigna minimal intervals) on top of the existing positions, covering slop, NEAR/THEN, WITHIN and span relations (rows A10-A18).
- Elias-Fano ascending-id column with rank(page) for visibility-aware COUNT and VACUUM. Expected under 1 byte per row instead of 8 (1.2 GB at 150M); kill if masked COUNT costs more than 1.5x at 1% dirty pages.

**Numbers worth citing**

- Trace: 1,254 texts, mean 8.42 words, 3,762 queries (3 forms); 91.5% contain a common word, 59.9% a common-common pair, 2.3% all-common
- Elision speedup inside TIN v1.0.6: 1.68x conj, 2.78x disj, 1.33x phrase, 2.29x mixed
- Runtime k1/b bound transform: 0 violations in 200,000 cases; at most 1.048x looser for k1 alone; median 1.011 and p99 1.8 when b changes
- ParadeDB filtered shapes on HN 28.7M: 777 / 820 / 378 QPS vs TIN 78 / 71 / 17
- ParadeDB mixed workload 81.9 to 161.9 QPS from enabling stopwords alone

**Sources**

- https://planetscale.com/docs/postgres/search/tinql
- https://www.paradedb.com/docs/reference/full-text/phrase (and the /reference tree)
- Boldi, Vigna, Efficient Optimally Lazy Algorithms for Minimal-Interval Semantics, TCS 2016: https://arxiv.org/abs/0710.1525
- Williams, Zobel, Bahle, Fast phrase querying with combined indexes, ACM TOIS 2004: https://doi.org/10.1145/1028099.1028102

## [sota-baselines.md](sota-baselines.md)

Places the kernel against the published Search Benchmark Game frontier (Lucene 10.4/10.5, IResearch, infino, PISA, Tantivy). It shows the earlier Tantivy baseline was unpruned, multi-segment and counted through a scoring collector, and that at the time the kernel trailed the frontier 2-4x at the median.

**Findings**

- tantivy-py wraps every search in a MultiCollector, so block-max WAND never ran; the old Tantivy top-10 OR (199 QPS) matched its COUNT OR (203 QPS). It also ran across 7 segments, so the '7x' and '20x' ratios were artefacts.
- ParadeDB's 302 Wikipedia query texts are the Game's 301 union queries plus 'the', so a per-class comparison with published Game results is possible.
- Frontier top-10 union mean / p50 (us): on a Ryzen 9800X3D, Lucene 10.4 309 / 169, Lucene-BP 242 / 134, IResearch 372 / 229, Tantivy 0.26 792 / 310; on a cloud Sapphire Rapids vCPU, IResearch 26.10.3 314 / 191, infino 316 / 216, Lucene 10.5-bp 470 / 291.
- The kernel at the time (M4, 4.64M docs) had top-10 OR p50 490 us and p99 1,916 us: about Tantivy-WAND speed at the mean and 2.1-3.7x behind Lucene, Lucene-BP and IResearch at the median. The cause was a fixed per-query cost of about 0.25-0.4 ms from the N/64 arrays, collect and heapify.
- Document reordering (BP) is worth 22-38% latency and 10.6% bytes on Lucene at 4.2x build time; infino reorders without the build penalty.
- A threshold available before the main pass (PISA stored k-th scores, infino seeding) makes rare+stopword unions take 60-150 us, against 330-720 us without one.
- Index with positions, 5.03M docs: Lucene 10.5-bp 498 B/doc, IResearch 516, infino 526, Lucene 558, Tantivy 0.27 602; the kernel then had 704 B/doc without positions.
- Nobody in the Game checks top-k results. PISA uses 8-bit quantized scores and primes with the 10th-best score for every k (not rank-safe), and Lucene runs k1=0.9, b=0.4. IResearch also keeps exact lengths, so exactness is not unique to the kernel.

**Adopted**

- Repairing the Tantivy baseline (4.2): adopted. The kernel is now measured against native Tantivy 0.27.
- Removing the fixed per-query cost with windowed evaluation (4.3): adopted as windows of 4,096 blocks with bound accumulators.
- Threshold before the pass via seeding from the highest-bound blocks (4.4b): adopted ('seeding of the best blocks').
- Rare-term-led AND with bound checks and skipping (4.4, Lucene score-first conjunction): adopted as ranked AND walking the rarest term's blocks with bound-byte presence and bound checks plus stretch skipping.

**Rejected or superseded by measurement**

- '7x faster than Tantivy' and 'COUNT OR 20x' are superseded by native-Tantivy measurements: ORs 3-4x faster, counts 2-23x, ANDs at parity with Tantivy faster at the median.
- 704 B/doc without positions is superseded: the index is now within 4% of Tantivy on Wikipedia.
- Window accumulators applied to ANDs and AND-first priming for ORs were tried and dropped (a different variant of the 4.3/4.4 direction than the one adopted).
- The forecast that the kernel's top-10 AND median would trail the frontier 2.1-3.3x has partly been confirmed: ANDs remain at parity with Tantivy, which is faster at the median.

**Open**

- Enter the Game, or run it on one box (4.1): the kernel, Lucene 10.5, Lucene 10.5-bp, Tantivy 0.27 and IResearch or infino on x86, with a corpus-prefix N-ladder. This replaces cross-machine ratios. Kill criterion: union p50 not within 1.5x of Lucene 10.5.
- A verified-results command (TOP_10_IDS) for the Game (4.5). It puts exactness on neutral ground; expected agreement is 1.000 for the kernel and about 0.96 for Lucene and Tantivy.
- Stored per-term k-th-best scores for k in {10, 100, 1000} as a rank-safe initial threshold (4.4a). Expected: rare+dense unions under 0.1 ms and top-10 AND median toward the frontier's 110-170 us.
- BP document reordering, which the frontier has and the kernel lacks. Published value on Lucene: -22% to -38% latency and -10.6% bytes.
- Micro-architecture items (4.6): batch SIMD score-filter, select_nth_unstable over a 2k buffer instead of a heap, query-term dedup into weights, and rewriting required+optional COUNT to the count of the required part. Expected 10-30% on many-row queries; (d) is about 30x on the 40 required+optional COUNT queries.

**Numbers worth citing**

- Game set B (9800X3D) top-10 union mean / p50 us: Lucene 10.4 309 / 169, Lucene-BP 242 / 134, IResearch 26.03 372 / 229, PISA 587 / 203, Tantivy 0.26 792 / 310
- Game set C (GCP c3-highcpu-8) top-10 union mean / p50: IResearch 26.10.3 314 / 191, infino 316 / 216, Lucene 10.5-bp 470 / 291, Lucene 10.5 607 / 370, Tantivy 0.27 1382 / 551
- Index with positions, 5,032,104 docs (set C): Lucene-BP 2.51 GB (498 B/doc) in 688.5 s; IResearch 2.60 GB in 80.5 s single-threaded; Tantivy 0.27 3.03 GB in 140.6 s
- Stopword-only union 'to be or not to be' top-10: 3-5 ms for the best engines at 5M; the phrase form costs 36-130 ms for everyone
- Desktop-to-cloud-vCPU factor for this workload: 1.75-1.9x (Tantivy, set B to set C)
- Positions are 60.7% of a Tantivy index on our corpus
- Forecast at 150M: long or stopword unions at 45-60 ms per query, which is 130-180 QPS on 8 vCPU, the same range as TIN_FULL's 85 disjunction QPS [E]

**Sources**

- https://github.com/quickwit-oss/search-benchmark-game (results.json, engines/)
- https://github.com/infino-ai/search-benchmark-game (results-full.json, 2026-11-15)
- https://jpountz.github.io/2025/10/11/vectorized-evaluation-of-disjunctive-queries.html
- https://github.com/apache/lucene/pull/15160

## [pruning.md](pruning.md)

Rank-safe top-k survey: the field converged on vectorized block-max MAXSCORE in doc-ID windows, where cost follows essential-term postings; the note sets out a pipeline for the kernel (priming, essential split, row filters, dense u8 bounds, an all-dense path).

**Findings**

- Live-block Range-MaxScore is the closest published BM25 relative and the number to beat: 1.65 ms on average and 6.79 ms for 6+ terms on ClueWeb09B (50M docs, top-10, one core, BP order, 8-bit scores).
- Lucene 10.3, turbopuffer and ParadeDB 0.26 all run block-max MAXSCORE term-at-a-time inside 4,096-doc windows; Lucene's PR 14701 gave OrHighHigh +27.8% and AndHighHigh +30.5%.
- Cost tracks essential postings: turbopuffer ran a 14-term query over 363M postings in 107.7 ms at 200M docs because only 2.57M postings were essential; latency scales as N^0.63-0.92.
- Summing block maxima with SIMD at 64-doc blocks is 8x (SSE) to 18x (AVX-512) faster than a scalar loop (GOV2: 1,220 vs 155/81/67 us).
- Safe superblock pruning is worth little: only 24% of superblocks are pruned at k=10 and it is 1.3x over BMP; the large LSP/SP gains are approximate.
- Threshold priming is worth 10-50% in DAAT engines and needs an estimate of at least 0.9 of the true threshold (Petri 2019); pair/triple k-th scores reach 0.83-0.99 (Mallia 2020).
- TIN's dense-term elision changes the top-10 for 88.2% of disjunctions; exact TIN_FULL runs 85 QPS (p99 331 ms) and ParadeDB 65 QPS on the 150M Stack Exchange disjunctions; all-stopword spans dominate the latency gap.
- Exactness traps: strict partition tests, f32 sum margins (1e-5 / sumUpperBound), integer bounds rounded the safe way, a canonical summation order, and stored rows rather than stored score quantiles under deletes and filters.

**Adopted**

- Window-at-a-time bound accumulation (4,096-block windows) instead of per-query arrays sized to B (Idea 4)
- Dense direct-indexed bound bytes for terms in at least a quarter of the blocks (Idea 4; the note put break-even at one fifth)
- Seeding the best blocks before the main pass (a form of Idea 2 priming, from blocks rather than stored champion rows)
- Row-level presence filter on 64 saturating byte lanes, terms added heaviest first (Idea 3 / the lab's rows_reaching)
- Residual tf filter before exact scoring (Idea 3)
- Ranked AND led by the rarest term with bound checks and stretch skipping (the 'required terms' AND path)
- Exact float BM25 with no elision, stopping or quantized-score shortcuts (the checklist in section 5)

**Rejected or superseded by measurement**

- AND-first priming for ORs (the note's optional AND-prefix sample in Idea 2) was tried and dropped
- Window accumulators for ANDs were tried and dropped
- A forward Elias-Fano cursor (forward cursors for band draining) was tried and dropped
- Superblock bounds for pruning: the note did not recommend them; the kernel only has a coarse per-stretch byte for sparse terms
- Variable-size blocks, impact-ordered layouts and approximate modes (BMP alpha, SP, LSP, Seismic, elision): not rank-safe or not block-aligned, so not built

**Open**

- Full essential/non-essential/required MAXSCORE partition before accumulation, re-partitioned as theta rises (Idea 1): the note estimates 3-10x fewer entries walked on long stopword-bearing ORs (turbopuffer saw 20-140x in postings).
- Champion rows per term plus pair champions for the densest 64-128 terms (Idea 2): makes theta0 nearly exact for all-dense pairs and is safe under deletes and filters; needs theta0/theta >= 0.9.
- Dedicated exact path for all-dense queries ('is it', 'to a') (Idea 5): these set the competitors' p99, and TIN only answers them by dropping exactness; estimated ~0.5 ms of SIMD sums plus a few ms of residual tests at 150M rows if 10-30% of blocks stay live.
- Measure the live-block fraction at the final threshold by span length and N (open question 1): every other gain depends on it, and a reviewer will ask for it.
- Large-k crossover to exhaustive vectorized accumulation inside live blocks (Range-DRAAT wins around k=10^3-10^4), for analytics hosts.

**Numbers worth citing**

- Range-MaxScore 1.65 ms avg / 6.79 ms for 6+ terms, ClueWeb09B 50M docs, top-10, one core (Mallia 2021, Table 7)
- turbopuffer: 14-term query, 363.4M postings, 107.7 ms, 2.57M essential postings, 200M Common Crawl docs, top-20, one thread
- SIMD block-max sums at block 64: scalar 1,220 / SSE 155 / AVX2 81 / AVX-512 67 us per query, GOV2 25.2M docs
- TIN v1.0.6, 150M Stack Exchange, 8 vCPU x86: TIN_FULL 85 QPS disjunction (p99 331 ms), 501 conjunction; elision 236 / 842; ParadeDB 0.26 65 / 169
- Elision changes at least one top-10 result for 88.2% of disjunction queries (ParadeDB measurement)
- TIN reads 106 MB/query with exact disjunction scoring vs 31 MB with elision
- Superblock pruning, rank-safe: 24.2% of superblocks pruned at k=10, 2.15 vs 2.70 ms vs BMP (MS MARCO SPLADE)
- Priming oracle headroom: BMW on Gov2 2.3 -> 1.6 ms at k=10 and 9.7 -> 5.0 at k=1000 (Petri 2019)
- Lucene: exhaustive beats WAND/MAXSCORE from 8 frequent terms without windowed accumulation; 2.5x slower at 24 terms (10M Wikipedia, Elastic 2023)
- Terms touching at least half of 64-row blocks: 1,929 on Wikipedia 4.64M hold 60.0% of postings; dense u8 arrays 140 MB vs 526 MB in the old pair format

**Sources**

- Mallia, Siedlaczek, Suel. Fast disjunctive candidate generation using live block filtering. WSDM 2021. https://www.antoniomallia.it/uploads/WSDM21.pdf
- Mallia, Suel, Tonellotto. Faster learned sparse retrieval with block-max pruning. SIGIR 2024. https://arxiv.org/abs/2405.01117
- turbopuffer. Vectorized MAXSCORE over WAND. https://turbopuffer.com/blog/fts-v2-maxscore
- PlanetScale. TIN v1.0.6. https://planetscale.com/blog/tin-v106 (and ParadeDB's rebuttal https://www.paradedb.com/blog/opening-a-closed-tin)

## [compression.md](compression.md)

Breaks down where the old 41.7 bits/posting went and sets the floor at about 9.3; proposes a tiered layout (dense masks, Elias-Fano for the rest, hapax inline, flag+nibble tf, cheap bounds) at 0.7-0.95x Tantivy's size.

**Findings**

- The old layout cost 41.67 bits/posting (3.269 GB on Wikipedia 4.64M); Tantivy's .idx costs 14.51 bits/posting on Wikipedia and 13.06 on MS MARCO 5M.
- The order-agnostic entropy floor is 9.29 bits/posting on Wikipedia (7.62 docid + 1.67 tf) and 8.97 on MS MARCO, so a non-positional index cannot be much below about 0.7x Tantivy without reordering.
- Elias-Fano on row ids with at least 6 low bits carries the in-block offset, so grouping on row >> 6 recovers (block, mask) pairs; modelled at 8.03 bits vs 11.49 for compacted block entries.
- Size-only runs on real postings with the tiered design give 9.08 / 10.64 / 10.88 bits/posting (cooking.SE / MS MARCO 150K / Wikipedia 50K), against 36.3 / 40.7 / 42.8 for the old layout.
- The bound byte decides whether the index beats Tantivy: 8 bits per entry lands at 15.6 bits/posting (above Tantivy's 14.5), 4 bits at 13.4, and 2-bit singles / 4-bit multis at about 12.6.
- In length-homogeneous blocks a bound derived as f(max tf, shortest length in the class) is within 2.6-4.5% of exact on average, with zero stored bytes; in corpus order it is 3.09x loose on Wikipedia.
- Uniform Elias-Fano chunks ignore clustering in row order (MS MARCO 8.65 corpus vs 8.66 shuffled), so a partition-adaptive codec is needed to cash in any reordering.
- Lucene 10.2, TIN and ParadeDB 0.26 all moved to bitmaps for dense terms within 20 months, so dense bitmaps are no longer a differentiator; 64-row bound granularity and exactness are.

**Adopted**

- Elias-Fano postings with at least 6 low bits, so a bucket is a block (Idea 1)
- Bitmap word per block for dense terms, indexed by block (Idea 1 dense tier)
- Inline postings in the lexicon for rare terms (the note proposed df=1; the kernel inlines df<=2)
- Compact tf as 2-bit codes with nibble escapes (close to the note's flag + nibble)
- Bound bytes kept per block only for dense terms; sparse terms get a byte per stretch of 64 buckets instead of a byte per entry (in the spirit of Idea 2: cheap bounds)
- Rows ordered by length (Idea 3's length partition, which tightens bounds)
- Positions in Elias-Fano with fixed-width tf=1 (Idea 5), at about 10 bits/token against the 9.11 predicted

**Rejected or superseded by measurement**

- Compacting the old entry arrays byte-wise (1.4x): rejected in the note and superseded by the tiered format
- ANS / interpolative / enumerative coding in the hot path: rejected (5-10% smaller for 2-4x slower queries)
- BitFunnel signatures: rejected (false positives, 2-5x more bits)
- Sparse or 4-bit bound bytes (Idea 2 B1'): not built; the per-stretch byte was chosen instead
- The prediction that length order would make MS MARCO about 4% larger, and that EF cannot use corpus clustering, matches the measured result: 16% larger than Tantivy on MS MARCO while within 4% on Wikipedia

**Open**

- Order-adaptive (PEF-style optimal partition) chunks or block-entry fallback for clustered terms (Idea 6): optimal partitions are 11% smaller than uniform; MS MARCO has 1.2 bits/posting of LogGap that uniform EF misses. This is the likely fix for the 16% MS MARCO gap.
- Fully derived bounds from length classes (Idea 3): removes 1.0-1.4 bits/posting of bound storage, makes k1, b and avgdl query-time parameters, and keeps the derived bound within 3-5% of exact. Experiment E4: kill it if the derived bound scores more than 1.3x the blocks.
- Bound-precision sweep (E3: round bound bytes to 6/4/3/2/1/0 bits, record blocks scored and QPS): decides whether 2-4-bit bounds can take the index under Tantivy; kill 2-bit singles at more than 5% QPS loss.
- Front-coded lexicon plus packed lengths and ids (Idea 4): 40.5 to about 8 B/term and 32 to about 11 bits per length; about 2.5 GB saved at 150M rows. The note sees no plausible kill.
- Bit planes for the tf of very dense terms (section 4.5): word-parallel 'tf >= t' tests inside a block, for the all-dense scoring cost that TIN skips.

**Numbers worth citing**

- Old layout 41.67 bits/posting, 3.269 GB, Wikipedia 4.64M docs / 586.08M postings
- Tantivy .idx 14.51 / 13.06 / 11.81 bits/posting; .pos 11.13 / 7.10 / 9.44 bits/position (Wikipedia / MS MARCO 5M / cooking.SE)
- Entropy floor 9.29 (Wikipedia) and 8.97 (MS MARCO) bits/posting, docid + tf
- Tiered design measured size-only: 9.08 / 10.64 / 10.88 bits/posting on cooking.SE 92K / MS MARCO 150K / Wikipedia 50K
- Bound cost: +4.35 bits/posting at 8 bits per entry; modelled totals 15.58 (8-bit), 13.40 (4-bit), about 12.6 (2/4-bit), 11.22 (derived), Wikipedia
- Derived bound looseness: 3.09x mean in corpus order vs 1.045x with quarter-octave length classes (Wikipedia 50K)
- Pibiri-Venturini survey: Roaring/Slicing are 3-8x faster at AND and 13-25x at OR than list codecs, for 1.2-4.8 more bits/docid than PEF
- Index sizes on Wikipedia: Tantivy 3.05 GB and ParadeDB 5.36 GB with positions; TIN 50.7 GB and ParadeDB 52.1-67.3 GB on 150M Stack Exchange
- Projected for 150M Stack Exchange: about 14-15 GB without positions and about 30 GB with them (an estimate from a 92K sample)

**Sources**

- Pibiri, Venturini. Techniques for Inverted Index Compression. ACM CSUR 2020. https://arxiv.org/abs/1908.10598
- Ottaviano, Venturini. Partitioned Elias-Fano Indexes. SIGIR 2014. https://pages.di.unipi.it/rossano/assets/pdf/papers/SIGIR14.pdf
- Vigna. Quasi-succinct indices. WSDM 2013. https://arxiv.org/abs/1206.4300
- PlanetScale. Introducing TIN. https://planetscale.com/blog/introducing-tin

## [reordering.md](reordering.md)

Row reordering (BP) is the largest lever orthogonal to the rest; for 64-row bitmap blocks it becomes a hypergraph-partition problem (minimize (term, block) entries); length order is a free baseline that helps Wikipedia and hurts MS MARCO.

**Findings**

- BP vs random order shrinks docid gaps by 1.2-3.9 bits/posting; Wikipedia PEF goes from 8.03 to 6.17 bits (ECIR 2019).
- Block-max methods gain most from BP: BMW 2.4x, VBMW 2.6x, WAND 1.8x, exhaustive 0.9x (ClueWeb12B, k=1000); every BMP/SP/LSP paper assumes BP order.
- Lucene BP on Wikipedia: AndHighHigh +82%, OrHighHigh +19.5%, MedPhrase +72%, postings -18.7%, positions -7.3%.
- LogGap correlates poorly with block-max latency (R^2 about 0.38 vs above 0.75 for a k-means objective); block-aligned splits matter (about 10% of bound tightness); 3 iterations give 98% of the quality at 29% of the time.
- Measured on the sample: length sort removes 21% of entries and 30% of the df-weighted OR walk on Wikipedia vs random, but only 2.5% on MS MARCO, whose corpus order already removes 24% of entries.
- Batch-local BP is within 4% (AND) and 11% (MaxScore) of global BP at a tenth of the compute, and a BP order survives 50% random deletes.
- TIN cannot reorder because its doc id is the ctid; Postgres needs only row -> ctid, and ParadeDB already ships sorted segments with sorted merges.
- Estimated BP cost at 150M Stack Exchange docs on 8 vCPU is 10-25 minutes, against total builds of 8m10s (TIN) and 19m20s (ParadeDB), so it must run per segment, in the background.

**Adopted**

- Length order inside segments (Idea 2's free first key; the note measured about 15% fewer entries than corpus order on Wikipedia)
- Ties broken on host id, not row, so reordering cannot change answers (already true; this precondition made length order safe)

**Rejected or superseded by measurement**

- Pure length sort on clustered passage corpora: the note warned it throws away MS MARCO's 24% corpus-order clustering, which fits the measured 16% size gap vs Tantivy on MS MARCO
- Access-count, TSP-over-LSH, global-at-every-merge and coarse-only bisection: not recommended in the note

**Open**

- Block-aware bisection with an expected-entries gain and 64-row-aligned splits, per segment at flush and large merges (Idea 1): estimated 25-35% fewer entries than corpus order, an OR walk about 2x shorter (1.5x for the benchmark mix), AND 1.3-1.8x and index 10-20% smaller. E0 entry census first; kill it below 15% gain on walk or must-score blocks.
- Length bucket x minhash or anchor-term signature as the flush order (Idea 2): keeps the length gain on Wikipedia and should recover MS MARCO's corpus clustering. Minhash recovers 52-59% of BP's LogGap gain on Wikipedia/NYT and 74-87% on crawls.
- Hosted contract for a permuted segment (Idea 3): add a by_id map (u32 per row, 0.6 GB at 150M), scatter sparse host filters and probe dense ones, with optional 2^16-row windows. Needed before the Postgres host; global scatter estimated at 5-15 ms for a 1% filter at 150M.
- Frozen topic tree as a merge-compatible global sort key with local bisection (Idea 4): estimated 80-95% of Idea 1's gain at near plain-merge cost.
- Measure how the 150M Stack Exchange benchmark corpus is ordered: corpus order was worth 24% of entries on MS MARCO and 7% on Wikipedia, so the headroom differs about 3x.

**Numbers worth citing**

- Wikipedia LogGap random 5.12 / natural 4.76 / minhash 3.94 / BP 3.13; BP in 5 min on 5.65M docs, 32 threads (ECIR 2019)
- BP speedups vs random order, ClueWeb12B k=1000 median: WAND 1.8x, BMW 2.4x, VBMW 2.6x, exhaustive 0.9x (CIKM 2020)
- Lucene BP on Wikipedia: AndHighHigh +82%, OrHighHigh +19.5%, MedPhrase +72%, postings 2779 -> 2260 MB
- Faster BP: Wikipedia 5.55M docs 360 s -> 57 s (LogGap 3.33 -> 3.39), 32 threads (TKDE 2022)
- Own sample, entries vs random: Wikipedia natural 0.927, length 0.788; MS MARCO natural 0.760, length 0.975
- Batch-local BP vs global, CC-News-En: AND 14.0 vs 13.4 ms, MaxScore 31.0 vs 28.0 ms, compute 2,222 s vs 22,557 s (ADCS 2021)
- GuideKP vs BP on MS MARCO: bound tightness 0.410 -> 0.455; BMP rank-safe k=1000 17.6 -> 13.3 ms (SIGIR 2026)

**Sources**

- Dhulipala et al. Compressing Graphs and Indexes with Recursive Graph Bisection. KDD 2016. https://arxiv.org/abs/1602.08820
- Mackenzie, Mallia, Petri, Culpepper, Suel. Compressing Inverted Indexes with Recursive Graph Bisection: A Reproducibility Study. ECIR 2019. https://research.engineering.nyu.edu/~suel/papers/bp-ecir19.pdf
- Carlson, Lesner, Mallia, Yang. Scalable K-Means Guided Partitioning for Block-based Sparse Document Retrieval. SIGIR 2026. https://dl.acm.org/doi/pdf/10.1145/3805712.3809971
- Lucene BP PR 12489. https://github.com/apache/lucene/pull/12489

## [positions.md](positions.md)

Positions are most of a positional index and compress only 15-25% below Tantivy; the phrase-speed problem is all-frequent phrases, best fixed by dense-pair bigram terms, with bound-ordered verification, a residue prefilter and a bit-parallel span engine as further ideas.

**Findings**

- Tantivy positions cost 11.1 bits per occurrence on Wikipedia (61% of its index) and 7.0 on MS MARCO; the per-term floor given dl and tf is 8.06 / 6.68 / 5.51 bits (Wikipedia / Stack Exchange / MS MARCO).
- Tantivy's 128-block bit-packing is worse than naive fixed-width positions on Wikipedia (11.1 vs 10.24 bits), because first-in-document positions and in-document gaps share one width.
- TIN's benchmark samples 2-15-word substrings, and 12% (Wikipedia) to 17% (Stack Exchange) of adjacent token pairs are both top-64 terms; all-stopword phrases like 'is it' dominate the latency gaps.
- TIN v1.0.6 phrase top-10 on 150M Stack Exchange (x86): default 514 QPS (p99 120 ms), TIN_FULL 386 (p99 157 ms), ParadeDB 166 (p99 327 ms).
- Dense-pair terms (both words in the top 32-64) add +0.046-0.072 postings per token on Wikipedia and +0.083-0.152 on Stack Exchange (+11-25% postings), and give the same BM25 score as the positional phrase.
- Prior evidence for bigram terms: HathiTrust CommonGrams took average latency from 459 to 68 ms and p99 from 6.8 to 2.2 s at +40% index size; a partial nextword index is 4x faster at +26% space.
- A phrase score is bounded by min-tf: the row bound usually equals the score because 68-75% of postings have tf=1, so bound-ordered (BMP-style) phrase top-k should verify very few rows.
- Roaringish bitmap-position storage is too large (74 GB for 20 GB of text; ClickHouse estimates 2-3x) and its fast path needs VP2INTERSECT, which the benchmark's Xeons lack; keep the shift-AND kernel, not the format.

**Adopted**

- Compact, directly addressable positions keyed off exact dl and tf: fixed width for tf=1 and Elias-Fano for tf>=2, in 64-posting chunks (idea 4.3); measured at about 10 bits/token on Wikipedia vs the 8.6-9.5 target and Tantivy's 11.1
- Phrase verification led by the rarest word over the AND candidate set (the standard conjunction-then-verify structure)

**Rejected or superseded by measurement**

- Storing Roaringish (doc, group, bitmap) entries: rejected (8-16 bytes per group)
- Suffix arrays / FM-index / wavelet trees over words: rejected
- Per-block Bloom/fuse bigram filters, successor lists and a shared stopword stream: rejected (not smaller, or inexact)

**Open**

- Dense-pair (bigram) terms for both-dense adjacent pairs, planned per segment (4.1): targets the all-dense phrase tail and the 1.1x phrase-count deficit vs Tantivy on Wikipedia; COUNT('of the') goes from an estimated 1-2 s to a few ms at 150M. Cost +11-25% postings; kill above +15% bytes for under 3x p99.
- Bound-ordered phrase top-k using the min-tf block and row bounds (4.2): the note estimates 1.5-2.3x over Tantivy and 5-8x over ParadeDB for phrase top-10 on Wikipedia.
- Residue-first prefilter on a hot low-6-bits plane (4.4): estimated 2-5x on COUNT(phrase) verification for medium-frequency phrases, exact with no cold reads for documents of at most 64 tokens; the least certain number in the note.
- Token-level bit-parallel span engine (shift-AND, Wu-Manber registers, start/end antichain streams) for slop, NEAR/THEN, WITHIN and ENCLOSES (4.5): needed for TINQL parity; incumbents are slow there (Lucene SloppyPhrase 8.4 QPS vs Phrase 46.9) and Tantivy's slop count is admittedly inexact.
- An uncapped TIN-style phrase workload (2-15 tokens, no 20,000-match cap) plus a phrase-BM25 oracle: today's harness excludes exactly the queries that dominate TIN's benchmark.

**Numbers worth citing**

- Tantivy .pos: 1.852 GB = 11.1 bits/occurrence (61% of index) on Wikipedia 4.64M; 255 MB = 7.0 bits on MS MARCO 5M
- Floor log2 C(dl, tf): 8.06 / 6.68 / 5.51 bits/occurrence (Wikipedia / Stack Exchange / MS MARCO samples)
- TIN v1.0.6 phrase, 150M Stack Exchange, 8 vCPU x86: 514 QPS default, 386 TIN_FULL, 166 ParadeDB; 28 / 37 / 73 MB read per query
- Local one-thread phrase on Wikipedia 4.64M: Tantivy 654 top-10 / 853 count QPS; ParadeDB 185 / 329
- Dense-dense adjacent pairs at K=64: 12.1% of positions on Wikipedia, 17.3% on Stack Exchange; +0.072 / +0.152 postings per token
- HathiTrust CommonGrams: average 459 -> 68 ms, p99 6,784 -> 2,226 ms, index +40%
- Lucene nightly: Phrase 46.9 QPS, SloppyPhrase 8.4, AndHighMed 361.0 (2025-08-25)

**Sources**

- Williams, Zobel, Bahle. Fast phrase querying with combined indexes. TOIS 2004. http://dl.acm.org/doi/10.1145/1028099.1028102
- Yan, Ding, Suel. Compressing term positions in web indexes. SIGIR 2009. https://research.engineering.nyu.edu/~suel/papers/position.pdf
- PlanetScale. TIN v1.0.6 and TINQL docs. https://planetscale.com/blog/tin-v106 , https://planetscale.com/docs/postgres/search/tinql
- Boldi, Vigna. Efficient optimally lazy algorithms for minimal-interval semantics. https://arxiv.org/abs/0710.1525

## [dictionary.md](dictionary.md)

Term dictionary and expansions: a block front-coded lexicon with LCP bytes and inline rare postings, plus prefix/wildcard/fuzzy/regex run as one exact BM25 'class term' with subadditive block bounds.

**Findings**

- The old lexicon cost 40.5 B/term (160.6 MB, 5.2% of the 3.1 GB Wikipedia index; 3,964,575 terms, 8.52 B average); front coding at 32 terms/block needs only 2.74 B/term of suffix, so a target of about 8 B/term saves about 4% of the index (2% on MS MARCO), and the real gains are cold lookups (1 page instead of about 22-26), sequential expansion scans and small LSM segments.
- 53.6% of terms have df=1 and 82.8% have df<=6, yet df<=6 terms hold only about 1% of postings, so inlining them removes a random access for most lookups at almost no size cost (ClickHouse inlines <=6 row ids).
- ParadeDB uses Tantivy's SSTable dictionary (about 4,000-byte front-coded blocks), prunes automata only per block, never skips dead suffixes, re-runs the automaton per matched key, and scores fuzzy/regex/prefix matches with constant scores (boost/(1+distance)), not BM25.
- Fuzzy expansions in ParadeDB are uncapped today (PR #7467 proposes 50 per segment); Lucene caps fuzzy at 50 with blended df = max df; TIN locks the first character, counts a transposition as 2 edits and documents no cap or expansion scoring.
- An expansion can run as one virtual term: OR the members' block masks (O(1) per entry, no heap merge), df = exact popcount of the union, block bound = min(255, sum of member bounds), which is safe because BM25 tf saturation is concave and so subadditive; top-k and COUNT stay exact.
- Uncapped 1-character prefixes on Wikipedia union up to 384,129 terms and 55.1M postings (9.4% of the index); from 3 characters on the median is 136 postings (p99 812K), so only 1-2 character prefixes need precomputed masks.
- Building a Levenshtein DFA in levenshtein_automata costs 35.6 us (distance 1) and 97.1 us (distance 2) per query; a bit-parallel NFA walked over the sorted lexicon, skipping dead subtrees via the LCP bytes, avoids the build (unmeasured estimate: 20-50 us for distance 2 with a locked prefix).
- FST (6.3 B/term), MARISA (3.2 B/key but 1.3 us per lookup), SymSpell (hundreds of B/term), BK-trees and an MPHF as the primary index are all rejected; ClickHouse, Quickwit/ParadeDB and Lucene 10.3 all moved away from FSTs.

**Adopted**

- Partly: the lexicon is sorted and front-coded, in groups of 16 terms (seg.rs), not the proposed 32-64-term LCP-byte blocks with an S+-tree top index.
- Partly: postings are inline in the lexicon for df<=2 (the note suggested K=1 first, then testing 4 and 6).

**Rejected or superseded by measurement**

- None of the note's ideas was dropped by measurement; the expansion features (prefix, wildcard, fuzzy, regex) are simply not built yet.

**Open**

- Class-term expansions (prefix, range, wildcard, fuzzy, regex) with exact union df and summed bounds: feature parity with TIN and ParadeDB plus exact BM25 and exact COUNT where they return constant scores; kill if summed bounds prune fewer than half the blocks on fuzzy classes.
- Automaton intersection over the sorted lexicon with LCP next-smaller-value skipping and a bit-parallel Levenshtein NFA: no 36-97 us DFA build per query, and far fewer terms decoded than ParadeDB's block-pruned scan (estimate: 20-50 us at distance 2 with one locked character, 0.2-1 ms unlocked, over 4M terms).
- Opt-in 1-2 character prefix masks for search-as-you-type (TIN's advertised pattern): avoids unions over 10^4-10^5 terms (up to 55.1M postings); 1-character masks are about 15-21 MB on Wikipedia (0.5-0.7%).
- Raise the inline threshold from df<=2 to 4-6 and move to 64-term LCP blocks: inline would then cover 78-83% of terms instead of 67.5%, and the lexicon would shrink toward about 8 B/term with one page per cold lookup.
- A per-segment binary fuse filter (9 bits/term, 0.39% false positives) for many-segment Collections: saves S-1 dictionary block reads for rare terms, and only matters when blocks are not cached; measure first.

**Numbers worth citing**

- Wikipedia lexicon: 3,964,575 terms, 33.76 MB of term bytes, average length 8.52, average LCP 5.96 (MS MARCO 5M: 1,261,348 terms).
- Front-coded suffix bytes/term at 16/32/64/256 terms per block: 2.93/2.74/2.65/2.58 (Wikipedia), 3.18/3.01/2.92/2.86 (MS MARCO).
- Share of terms at df=1: 53.6% (Wikipedia), 53.2% (MS MARCO); at df<=2/<=4/<=6: 67.5/78.1/82.8% (Wikipedia).
- Postings under a 1-character prefix on Wikipedia: median 23.4M (4.0%), max 55.1M (9.4%, 's'), up to 384,129 terms.
- levenshtein_automata DFA build for an 11-character word: 35.6 us (d=1), 97.1 us (d=2).
- Mihov-Schulz, 3.87M-word German lexicon: 3.2-4.3 ms at distance 2 for a forward walk, 175-221 us with a reversed dictionary (18-20x faster).
- ClickHouse corpora: 94.5% and 90.2% of tokens occur in <=6 rows, out of 21.79B and 25.51B distinct tokens.

**Sources**

- https://planetscale.com/docs/postgres/search/tinql
- https://clickhouse.com/blog/clickhouse-full-text-search-object-storage
- Mihov & Schulz 2004, Fast approximate search in large dictionaries: https://aclanthology.org/J04-4003.pdf
- Ferragina, Rotundo, Vinciguerra, Two-level massive string dictionaries: https://www.iris.santannapisa.it/retrieve/edebb23f-7d04-4229-ac6f-65f9c7a0b8fc/Two-level%20massive%20string%20dictionaries.pdf

## [simd-hw.md](simd-hw.md)

Target cloud CPUs (Graviton4, Emerald/Granite Rapids, Zen 4/5) against the M4 laptop: per-query state must stay in L1, NEON only on ARM, an AVX-512 Ice Lake tier on x86, no gathers or memory compress-stores, and huge pages for large indexes.

**Findings**

- The M4 hides cache cliffs: 128 KB L1d and a 16 MB shared L2 with no L3, against 48-64 KB L1d and 2 MB L2 per core on Graviton4 and Intel (1 MB on Zen); per-query state between 2 and 16 MB is 3-8x slower per random access in the cloud.
- Per core, Graviton4 runs general code at about 0.5x of an M4 P-core and an i7i core at about 0.6x; an i7i vCPU with a busy sibling is about 0.35-0.4x (estimate).
- Per-core DRAM bandwidth is 12-37 GB/s on an idle socket but only 3.8-6.8 GB/s on a busy one, so a plan that moves 28 MB per query cannot exceed about 135-240 QPS per core.
- A window of 4,096 blocks (8 KB of u16 sums plus a 512-byte liveness mask) fits even Zen 4's 32 KB L1d and half of an SMT-shared 48 KB L1d; a scatter into it costs about 0.5-0.9 ns per entry, against 1-5.5 ns once the accumulator is in DRAM.
- Every x86 target has AVX-512 F/BW/VL/DQ/VBMI/VBMI2/BITALG/VPOPCNTDQ/GFNI with no frequency penalty any more, and it is stable in Rust since 1.89; Zen 4 compress-to-memory costs 142 cycles (compress to a register instead), and gathers are slow or microcoded, so never gather.
- Graviton4, Axion and Cobalt implement SVE2 at 128 bits only, so SVE brings no width over NEON, and its intrinsics are nightly-only; NEON with the SHRN movemask trick and TBL-based compress is the ARM path.
- Neoverse V2 divides f32 at about one lane per cycle whether scalar or vector, so on ARM rows must be filtered before the exact BM25 division; keeping the scalar IEEE operation order (no reciprocals, no FMA) keeps SIMD scores bit-identical.
- A 100 GB index with 4 KB pages needs 200 MB of page tables against an 8-12 MB L2 TLB reach; huge pages (MADV_HUGEPAGE plus large folios, or huge_pages=on in Postgres) shrink that to 400 KB; mmap is safe only while the index fits in RAM and is read-only.

**Adopted**

- Ranked OR over windows of 4,096 blocks with bound accumulators, exactly the window size the note recommends (Idea 1).
- Saturating narrow lanes for bound sums (the kernel uses 64 saturating byte lanes; the note proposed u16 sums).
- NEON as the ARM SIMD path (seg.rs and scan.rs use baseline NEON); no SVE.
- Counts by popcount over masks (the note's COUNT item).
- One contiguous bound byte per block for dense terms, summed 16 blocks at a time.

**Rejected or superseded by measurement**

- Idea 2's forward cursors were tried as a forward Elias-Fano cursor and dropped by measurement; O(1) block lookup in Elias-Fano (a bucket is a block) superseded the binary-search problem the idea targeted.
- Window accumulators for ANDs were tried and dropped (the windows idea holds for ORs only).

**Open**

- AVX-512 Ice Lake tier plus an AVX2 v3 tier with dispatch once per query: the prize is roughly PlanetScale's 1.35-1.65x x86-over-Graviton ratio on the benchmark's i7i box; kill a tier whose end-to-end gain is under 10%.
- Gather-free block scoring with vpexpandb on x86, and on ARM integer filtering before division: estimated 3-5x on the scoring phase on x86 when blocks hold 8 or more rows of a term; on ARM the gain comes only from dividing fewer rows.
- Huge pages and a page-local layout for 150M-row and larger indexes and the Postgres host: 3-4% of cycles in the measured Postgres setting, more for random access at 150M rows; kill if under 2% on an aliased mapping.
- MLP-sized prefetch batches for random lookups (16 on Graviton4, 16-24 on Intel, 48 on Zen 5), gated off when the arrays fit L2 (in-cache prefetching costs up to 2.7-5x).
- Extrapolation harness: tile real per-term arrays 32x to 150M-row sizes, use E-cores as a Graviton-class proxy, and spend one calibration hour on c8g/i7i/m8a; this pins down the L2-to-L3 cliff, the SMT factor and the AVX-512 gain, and the proxy is dropped if it is off by more than 30%.

**Numbers worth citing**

- Cache sizes: M4 P-core 128 KB L1d and 16 MB L2 shared by 4, no L3; Graviton4 64 KB L1d, 2 MB L2, 36 MB L3 shared by up to 96 cores; Emerald Rapids (i7i) 48 KB L1d, 2 MB L2, 320 MB L3 per 48-core socket.
- L3 hit latency: 25 ns on Graviton4, 39-48.5 ns on Sapphire Rapids; random DRAM access 133 ns (Granite Rapids), 142 ns (Zen 5), 90-92 ns (M4).
- Per-core DRAM bandwidth when the socket is busy: 6.8 GB/s (Graviton4), 5.25 GB/s (Sapphire Rapids), 3.75 GB/s (Genoa); one idle Graviton4 core reaches 37 GB/s.
- Cache misses in flight per core: Graviton4 18, Granite Rapids 30, Zen 5 58.
- Geekbench 6 single-core: M4 3,763, Graviton4 c8g 1,898, Xeon 8559C 2,288.
- Zen 4 vpcompress to memory: 142 cycles; simdjson's minifier went from 1.25 to 22 GB/s by compressing to a register instead.
- Old OR path at 150M rows with one frequent term: 28 MB zeroed plus up to 75 MB of candidates and heap, estimated 5-19 ms per query idle and 26-59 ms busy.

**Sources**

- Chips and Cheese, Neoverse V2 in Graviton 4: https://chipsandcheese.com/p/arms-neoverse-v2-in-awss-graviton-4
- Arm Neoverse V2 Software Optimization Guide: https://support.arm.com/documentation/110646/4-0/
- Lemire, memory-level parallelism across EC2 CPUs: https://github.com/lemire/Code-used-on-Daniel-Lemire-s-blog/tree/master/2026/07/25
- Crotty, Leis, Pavlo, Are You Sure You Want to Use MMAP in Your DBMS? (CIDR 2022): https://db.cs.cmu.edu/papers/2022/cidr2022-p13-crotty.pdf

## [math.md](math.md)

Theory screened for real advantages: Fagin-style certificates and threshold scans, a Moebius map for safe bounds under average-length drift, block-aligned Elias-Fano and the k/N scaling collapse; most other mathematics is rejected as decoration.

**Findings**

- On 16 Wikipedia OR queries (top-10) the old kernel walked 1,278,768 block entries, against 228,436 for MaxScore essential lists under an oracle threshold (17.9%), 53,063 for a single-driver threshold scan (4.15%), 36,907 for the shortest min-plus certificate (2.9%), and 3,764 blocks that must be opened (0.29%).
- Scaling from 145K to 4.64M rows: entries walked grow as N^1.03, essential lists as N^0.80 (median 0.96), the min-plus certificate as N^0.39, the driver scan as N^0.29, and blocks that must be opened as N^-0.01, so per-block scoring is flat in N while list walking is linear.
- Running the conjunction first gave theta0/theta = 1.000 on 16 of 16 web-style OR queries, while scoring each term's 10 best blocks (champions) gave a mean of 0.728 and reached 0.9 on only 3 of 16; untested on TIN-style spans.
- Under average-length drift r>=1 a stored bound x transforms safely as M_r(x) = K r x/(K+(r-1)x) with K = k1+1; at r=1.5 the linear rule is 46.7% loose on the top 1% of blocks, the Moebius map 1.4%, and the map can also tighten bounds when avgdl shrinks.
- The size floor on Wikipedia is 7.60 bits per posting for docids and 1.76 for tf; plain Elias-Fano costs 8.11 and the old layout 43.6, with the waste concentrated at densities 1/4096 to 1/16 (62.6% of postings at 50.5-56.8 bits each).
- Elias-Fano with l = max(6, floor(log2(N/df))) low bits makes each bucket a whole 64-row block and gives O(1) select-based seeks; projected postings are 12.8-15.0 bits per posting (about 0.95-1.1 GiB on Wikipedia).
- The k/N collapse holds for workload totals at scaled k>=8 (within 1.33x across a 32-fold size change) but not per query at scaled k=1 (x1.8-1.9); extreme-value extrapolation of thresholds fails (median error 16.6%).
- Rejected as decoration: tropical algebra, GraphBLAS, FFT, wavelet trees and FM/r-indexes, grammar compression, ANS, filters for postings, onion layers, number-theoretic positional signatures, and RRR (under 1.2 bits per posting saved).

**Adopted**

- Elias-Fano with at least 6 low bits so a bucket is a block, and O(1) block lookup (Idea 5).
- A contiguous bound byte column for terms in at least a quarter of the blocks, kept separate from postings so SIMD can scan it (the note's warning against interleaving).
- Partly: inline postings for the rarest terms (df<=2).
- Ranked AND with per-block bound checks and stretch skipping, related to the required-term bound-threshold idea (2.4(c)).

**Rejected or superseded by measurement**

- Idea 1's 'conjunction first' (AND-first priming for ORs) was tried in the kernel and dropped by measurement, despite theta0/theta = 1.000 in the counts-only probe.
- Champion priming is weak in the note (0.728); the kernel instead seeds from its best blocks.
- Extreme-value threshold extrapolation was rejected by the note's own probe.

**Open**

- Moebius drift table (256 entries per segment per query) to replace the linear 'scale by ratio' rule that scan.rs still uses: in Collections with uneven segments it cuts looseness on the top 1% of blocks from 46.7% to 1.4% at r=1.5, with no format change; kill if it scores under 5% fewer blocks than capped linear.
- Certificate scorecard in the harness: report entries, blocks and rows as multiples of provable lower bounds (live blocks, mask-aware live blocks, min-plus certificate); the old kernel was 34.6x the certificate and 340x live blocks, and the scorecard turns 'faster than Tantivy' into 'within c of optimal'.
- Single-driver threshold scan of one required term's bound column, with a min-plus plan from 256-bin bound histograms when no term is required: counted work 4.15% of entries, growing as N^0.29; estimated 2-4x fewer ns at 4.64M (time not measured).
- Collapse ladder with corrected pass criteria (totals and medians at scaled k>=8, exponents checked against 1 - rho): forecasts 150M rows within about 1.33x from laptop prefixes.
- Measure the conjunction primer and required-term counts on TIN-style spans of 2-15 words (open question 1), since every count above comes from 2-4 term web queries.

**Numbers worth citing**

- 16 Wikipedia OR queries, top-10: entries walked 1,278,768; essential 228,436; min-plus certificate 36,907; driver 53,063; blocks that must be opened 3,764.
- Exponents in N (145K to 4.64M rows): walked 1.03, essential 0.80 (median 0.96), certificate 0.39, driver 0.29, live blocks -0.01.
- Live blocks per result at k=16: 1.1 to 121 (median about 7), independent of N; mean rho = 1.009.
- Drift looseness on the top 1% of blocks at r = 1.1/1.25/1.5/2.0: linear 9.6/23.5/46.7/92.3%, Moebius 0.6/1.0/1.4/1.8%.
- Bits per posting on Wikipedia: floor 7.60, Elias-Fano 8.11, best mix 8.48, old layout 43.56; MS MARCO floor 7.80. Tantivy .idx is 14.5 bits per posting.
- Zero-order tf entropy: 1.761 bits (Wikipedia), 1.234 (MS MARCO); tf=1 for 68.8% and 74.3% of postings.
- Heaps exponent against rows: 0.634 (Wikipedia), 0.611 (MS MARCO).

**Sources**

- Fagin, Lotem, Naor, Optimal aggregation algorithms for middleware: https://www.wisdom.weizmann.ac.il/~naor/PAPERS/middle_agg.pdf
- Vigna, Quasi-succinct indices (WSDM 2013): https://arxiv.org/abs/1206.4300
- Grand, Muir, Ferenczi, Lin, From MAXSCORE to Block-Max WAND (ECIR 2020): https://pmc.ncbi.nlm.nih.gov/articles/PMC7148045/
- Bast et al., IO-Top-k (VLDB 2006): https://www.vldb.org/conf/2006/p475-bast.pdf

## [bench-method.md](bench-method.md)

Benchmark methodology: what lost the TIN/ParadeDB dispute (workload and configuration, not timing), a protocol for the noisy shared M4, k/N scaling laws for forecasting 150M documents, and which claims are legitimate from a laptop.

**Findings**

- TIN's launch numbers were undone by its defaults: dense-term elision changed 47.8% of top-10 lists (88.2% for disjunctions), the query trace was synthetic, and ParadeDB was queried unqualified across two fields; with exact scoring TIN's mixed QPS fell from 114.4 to 35.5 against ParadeDB's 81.9.
- One engine's x86/ARM throughput ratio moved from 0.81 (TIN v1.0.2) to 1.56 (v1.0.6), and engines differ from 1.19 to 1.65 on the same day, so no constant converts M4 numbers into i7i or i8g numbers.
- The Stack Exchange 150M query set has 1,254 texts with mean 8.42 terms, 88.6% containing a stopword; the Wikipedia set has 302 texts with mean 2.5 terms, too few for p99 (which needs at least 381 queries).
- Instruction counts from proc_pid_rusage repeat to 0.008% without root, while wall time spreads 3-33% even in a 30 ms loop; under load a default-QoS process silently loses 29% of its cycles to E-cores.
- Back-to-back harness runs of very likely the same code differed by 1.6x to 2.7x in QPS, and QPS included result verification in its denominator.
- Pruned top-k time scales as N^a k^c with a + c about 1 (Gallagher-Mackenzie-Moffat: BMW a = 0.62-0.86; turbopuffer: N^0.44-0.92 from 1M to 200M documents), so top-1 at 4.64M bounds threshold-dependent work of top-10 at 150M.
- Client placement changed TIN's COUNT results by 2.5-5x (about 2,000 against 10,000 QPS), and workload choice flips rankings (filtered top-k 820 vs 71 QPS in ParadeDB's favour).
- Legitimate laptop claims are exactness, index size, work counters with fitted exponents, aarch64 instructions per query, and paired in-process ratios with intervals; anything about 150M documents, vCPUs, AVX-512, out-of-RAM behaviour or 'faster than TIN' is a forecast.

**Adopted**

- None verifiable from the kernel description; the kernel has phase timers and counters behind a 'prof' feature (lab.rs), which matches the counters idea in part. The harness changes (provenance, repeated passes, gates, A/A tests) are outside the engine and their status is unknown.

**Rejected or superseded by measurement**

- The proposed pass criterion (points of equal k/N within 10% per query) was superseded by math.md's measurement: the collapse holds only for totals and medians at scaled k>=8.
- The audit's sizes are stale: the kernel's index is now within 4% of Tantivy on Wikipedia (the note recorded 3.1 GB without positions against Tantivy's 2.9 GB with positions).

**Open**

- Gated, paired timing protocol: per-pass gates (P-share >= 0.98, zero page-ins, instructions within 0.5%), ABBA ordering, an A/A test inside [0.98, 1.02], bootstrap ratio intervals, verification moved out of timed passes; this brings the observed 1.6-2.7x run spread down to a few percent for ratios.
- Deterministic work counters plus a per-machine cost model and megabytes per query in TIN's definition: noise-free A/B decisions, and the only like-for-like comparison with closed-source TIN's published 21-128 MB per query.
- Quantile-matched downscaling ladder (W = N g(k/N)): extrapolate 3.2x in k/N instead of 32x in N, and register the 150M forecast before any cloud run.
- Benchmark on the TIN Stack Exchange span workload (mean 8.42 terms, stopword-heavy) and per query stratum, including the workloads where we lose; this closes reviewer items C2, C3 and C5.
- One pre-registered cloud run on i7i.8xlarge and i8g.8xlarge (about 3 USD per hour each) with Tantivy and ParadeDB on the same node, MS MARCO v2 (138M passages) and Stack Exchange 150M: the only evidence that turns forecasts into claims.

**Numbers worth citing**

- TIN v1.0.6 at 150M Stack Exchange docs, mixed top-10 QPS (x86 i7i / ARM i8g): TIN 413/265, TIN_FULL 180/125, ParadeDB 98/79.
- TIN v1.0.6 disjunction top-10: TIN 236, TIN_FULL 85, ParadeDB 65 QPS (x86); conjunction TIN 842, TIN_FULL 501, ParadeDB 169.
- Equal-scoring comparison (ParadeDB part I): ParadeDB 81.9 QPS (p99 465.6 ms) vs TIN dense_ratio=2 35.5 QPS (p99 2,290 ms) vs TIN default 114.4.
- TIN launch build at 150M docs: 8m10s, 50.7 GB, 32 GB RAM; ParadeDB 19m20s, 52.1 GB.
- Dense-term elision changed 47.8% of top-10 lists overall (39.9% conjunction, 88.2% disjunction, 13.8% phrase).
- Queries needed to bound a percentile: 73 for p95, 381 for p99, 3,836 for p99.9.
- Old harness noise: MS MARCO 5M top-10 OR at 313.7/285.6/192.0 QPS in three runs within two minutes.

**Sources**

- https://planetscale.com/blog/tin-v106
- https://www.paradedb.com/blog/opening-a-closed-tin
- Gallagher, Mackenzie, Moffat, Empirical Asymptotic Growth of Dynamic Pruning Mechanisms (SIGIR-AP 2025): https://jmmackenzie.io/pdf/gmm25-sigirap.pdf
- Raasveldt et al., Fair Benchmarking Considered Difficult (DBTest 2018): https://hannes.muehleisen.org/publications/DBTEST2018-performance-testing.pdf

## [oltp.md](oltp.md)

How Postgres BM25 engines handle INSERT/UPDATE/DELETE with MVCC; proposes a tokenized document log plus volatile memtable front, ctid-sorted durable tiers, map-first visibility, collection-avgdl bounds and a WAL-minimising tiered merge.

**Findings**

- Every Postgres BM25 engine converged on mutable buffer + immutable segments + background merge + VACUUM-filled delete bitmap + physical (non-MVCC) statistics; they differ only in the buffer (ParadeDB ctid list of ~1,000 rows re-tokenized per reader, pg_textsearch WAL-logged token chain of 64 pages, TIN 4 MiB / 16,384-doc mutable segment).
- Under one client targeting 1,000 UPDATE/s on 150M Stack Exchange rows, TIN lost 14-16% QPS and read 35-60% more index pages per query, ParadeDB lost 24-87%, pg_textsearch let 735 updates through in 600 s; nobody reached 1,000/s (TIN ~450/s, ParadeDB ~310-320/s).
- The index AM is never told about DELETE or the old UPDATE version; dead rows are learned only from VACUUM (ambulkdelete), so heap-free COUNT must interlock with the visibility map; ParadeDB does it by making VACUUM wait for scans.
- Custom WAL resource managers are not portable (pg_textsearch dropped its rmgr to run on Aurora, AlloyDB, Neon, HorizonDB); generic WAL is required, so every index byte written is also a WAL byte.
- Proposed invariant I4 ('read visibility-map bits before delete bits') allows lock-free heap-free COUNT without making VACUUM wait, provided VACUUM sets delete bits in every live version (I3).
- Per-segment bounds computed against the segment's own avgdl, scaled by avgdl_all/avgdl_seg, saturate (lose all pruning) once the ratio exceeds about 2.2; the kernel's own test had a ratio of 25.
- Binary logarithmic merging rewrites a row ~21 times at 150M rows (~9 KB WAL/update) vs ~3 rewrites (1.8-2.9 KB WAL/update) for tiered fanout 8, 5M-row cap, persist at 128K rows.
- Lucene measured 18-46% lower QPS when a third of the physical index was dead; Lucene's default deletesPctAllowed is 20%.

**Adopted**

- Collection with LSM-style segments and MANIFEST commits (the immutable-segment half of the converged architecture); none of the OLTP-specific proposals (memtable, document log, map-first visibility, tiered WAL-aware merge, ctid ordering) are adopted, and the Postgres host is not built.
- Rows ordered by length in blocks diverges from the note's recommended ctid order under Postgres (the note flags this tension).

**Rejected or superseded by measurement**

- Note's default 'ctid-sorted rows inside a segment' is superseded for the standalone kernel by length-ordered rows; the note itself required a per-row map if content/length order is chosen.
- Note's concern that OR allocates two dense rows/64 arrays per query is superseded by the 4,096-block windowed OR.

**Open**

- Volatile two-level front (lock-free watermark memtable <=16K rows + in-memory kernel segments to ~128K) over a tokenized generic-WAL log: targets <=3% structural reader loss at 1,000 updates/s and <=15 us memtable search per query, vs TIN's +35-60% pages/query.
- Bounds against a host-supplied collection avgdl (ref_avgdl), scaled by max(1, rho) and capped at k1+1: restores pruning in small/heterogeneous LSM segments; kill if <5% fewer blocks scored on a length-sorted 8-way split.
- Map-first/delete-bits-second visibility protocol plus kill hints and a resumable top-k cursor: exact COUNT with no reader lock or VACUUM stall; target COUNT within 1.3x of in-process kernel.
- Tiered fanout-8 merge with a size cap and block-aligned concatenation for disjoint ascending ctid ranges: ~3x less merge output than binary policy, writers never stall.
- Garbage-collect dead versions at flush/merge by probing the heap (bottom-up deletion moved to LSM rewrite time): kill if <10% fewer bytes written at Zipf theta 0.99.

**Numbers worth citing**

- TIN 1.0.2 mixed workload 199 -> 172 QPS (-13.6%), index MB/query 65 -> 88 (+35%) under updates, 150M Stack Exchange, 8 vCPU/32 GB (PlanetScale).
- TIN disjunction 148 -> 125 QPS, 48 -> 77 MB/query (+60%); ParadeDB 0.25.2 disjunction 17 -> 2.2 QPS (-87%), p99 2,385 -> 12,634 ms.
- Achieved update rates: TIN ~452/s, ParadeDB ~322/s, pg_textsearch 1.2/s against a 1,000/s target (note's arithmetic).
- Lucene: 150M physical docs with 50M deleted is 18-46% slower than a clean 100M index (McCandless 2015).
- Earlybird: 7,000 tweets/s at p99 180 ms indexing latency under full query load, one writer thread.
- WAL per update model: ~9 KB for today's binary policy vs 1.8-3.2 KB for tiered T=8 (s=350 B/row, l=400 B log).

**Sources**

- https://planetscale.com/blog/introducing-tin
- https://github.com/timescale/pg_textsearch/blob/main/docs/memtable_v2.md
- https://www.postgresql.org/docs/current/index-functions.html
- Busch et al., Earlybird: Real-Time Search at Twitter, ICDE 2012 (https://cs.uwaterloo.ca/~jimmylin/publications/Busch_etal_ICDE2012.pdf)

## [olap.md](olap.md)

What analytical hosts (ClickHouse, Doris, Pinot, Lance, turbopuffer, DataFusion, DuckDB) need from a text kernel: positional, range-restricted match masks, two-phase stats, filter-adaptive top-k, row-order early termination, range popcounts, score zone maps and a sans-IO read plan.

**Findings**

- Analytical systems converged on a positional, per-storage-unit row-level index whose result is a mask handed to the scan; ClickHouse's text index cut a 10.5B-row count-by-month from 193 s (scan) / 143 s (bloom) to 0.42 s.
- Zone maps, LIMIT early stop, TopK/join dynamic filters and morsel parallelism all operate on row ranges, so a kernel that only answers whole segments cannot participate; the key primitive is a range-restricted lazy match/score scan with LSB-first u64 words (byte-identical to Arrow and DuckDB validity masks).
- ClickHouse does no BM25 ('not a relevance engine'); ClickHouse/Elasticsearch TextBench hot totals 0.68/1.78 s at 1B rows, 20.3/34.2 s at 50B; index 10.15 vs 68.37 GiB at 1B.
- Filtered top-k has no robust lexical answer: Lance switches to flat scan at <=10% selectivity, ParadeDB scores strong terms before checking the filter, and no paper on block-max pruning under filters was found.
- Per-matching-row facet costs published: ParadeDB 8-48 ns, turbopuffer v3 52 ns/doc (grouped count 521 ms p90 on 10M docs), Postgres+roaring 17 ns.
- ES|QL min-competitive TopN pushdown (9.6) took a 346M-doc wildcard-filtered top-500 from ~500 s to ~5 s, showing the cliff when a threshold is not shared with the scan.
- Pinot-on-Iceberg needed a TEXT_SCORE_STATS phase summing df/token counts across files because per-file idf makes scores incomparable; 635 BM25 searches/s under 180 ms p99 on 277M products, 16 vCPU.
- Object-storage designs reach ~3 dependent round trips (dictionary, postings, payload); turbopuffer cold FTS ~400 ms with 3-4 roundtrips, S3 GET p50 63 ms.

**Adopted**

- Ranked OR by windows of 4,096 blocks removes the O(N/64) per-query dense-array floor the note called a precondition (28 MB at 150M rows).
- Count from popcount and per-term df (single-term count from df already existed).
- Bound bytes per stretch of 64 Elias-Fano buckets / per block are a partial coarse bound directory, a prerequisite for score zone maps.

**Open**

- Range-restricted, positionally aligned match/score scan (P1/P3/P4) with optional row-id map and Arrow/DuckDB-compatible words: a query confined to fraction f of rows costs ~f (e.g. ~48x for TextBench's 2% time windows); kill the OLAP claim if it loses to clickhouse-local on plain counts Q2/Q7.
- Selectivity-adaptive exact filtered top-k (filter-aware bounds when dense, range restriction when clustered, filter-driven galloping when sparse): expected 10-100x at 0.01-0.1% selectivity, within 1.3x of the best fixed plan everywhere.
- Row-order early termination for log tailing (newest k matches, reverse walk): work ~k/density independent of N; SereneDB 13 ms vs sorted ClickHouse 433 ms at 10B rows is the bar.
- Range popcounts for GROUP BY on sort-key prefixes and selected histograms: target 1-2 ns per matching row vs 8-48 ns ParadeDB.
- Score zone maps plus a shared atomic threshold so the host's TopK dynamic filter prunes ranges; drop if <30% of ranges pruned for 3-term queries.

**Numbers worth citing**

- ClickHouse text index: 10.5B GitHub events, count by month 193.0 s scan / 143.3 s bloom / 0.422 s text index, 32 cores; insert throughput ~-50%.
- TextBench hot total ClickHouse vs Elasticsearch: 0.68/1.78 s (1B), 4.54/7.89 s (10B), 20.3/34.2 s (50B); cold 1.54/9.55, 7.41/30.6, 26.2/111.4 s.
- SearchBench (SereneDB vendor) at 10B rows: count 106 ms vs 2.41 s, top-k by time 13 ms vs 433 ms, top-k BM25 194 ms vs not expressible in ClickHouse.
- ParadeDB vs TIN with non-text predicates, HN 28.7M, 8 clients: filtered COUNT 777 vs 78 QPS, filtered top-10 BM25 820 vs 71, top-10 most recent 378 vs 17 (via paradedb.md).
- ClickHouse token cardinality: 90.2-94.5% of tokens occur in <=6 rows, median 1-2.
- DaMoN 2021: selection vectors win up to selectivity ~0.15; bitmaps with SIMD 3-11x faster beyond.

**Sources**

- https://clickhouse.com/blog/clickhouse-full-text-search-object-storage
- https://github.com/ClickHouse/TextBench/
- https://datafusion.apache.org/blog/2025/09/10/dynamic-filters/
- https://serenedb.com/blog/searchbench-clickhouse

## [pg-storage-seam.md](pg-storage-seam.md)

Cost of reading flat-array kernel segments through Postgres 8 KB shared buffers: pin-path atomics in PG 18/19, measured pin costs, legal envelope, fixed per-query floor, and a page-count model at 150M rows across three layouts vs TIN.

**Findings**

- A cached ReadBuffer hit is 4 atomics (6 with a share content lock) in PG 18 and 4 (5) in PG 19; ReadRecentBuffer with a remembered buffer id is 2, and PG 19 removed its header spinlock.
- The only at-scale measurement (Stannum TIN clone, 150M rows, 24 GB shared buffers) puts one pin+release at ~1,300-2,000 cycles (0.4-0.6 us), 3,600-7,700 times per query, 3-10% of query cycles; server costs 1.5-1.8x the cycles of in-process replay.
- Holding >8 pins overflows PG's private-refcount array into a hash (3% of a conjunction's CPU); holding only 4 pinned 3-7x as many pages; copying pages into backend chunks instead of reading in place was 2.4x fewer QPS.
- Fast engines (ParadeDB ImmutablePage, Stannum, pg_textsearch get_direct) read write-once pages pinned without a content lock, which buffer README rule 2 permits.
- The public 'MB per query' metric is (idx_blks_read + idx_blks_hit) x 8 KiB / queries, i.e. counted ReadBuffer calls; ReadRecentBuffer and shared-memory mirrors are invisible unless counted by hand.
- Page model at 150M rows: today's flat arrays chunked into pages cost ~1,776 pages for a 2-keyword OR, 5,009 for 3 terms, 27,349 for an 8-word stopword span, vs TIN's 3,968 (default) / 13,568 (full scoring) per disjunction; a superblock bound directory plus co-located payload brings the first two to 361 and 830.
- Exact document lengths dominate ranked page accesses everywhere measured: 83% of ParadeDB's before per-posting norms, 161 of 218 pages in the TIN clone at 1M rows, 235 of 360-830 pages in the model.
- TIN plans in ~0.55 ms over 39 buffers, which is ~70% of its 0.78 ms vCPU per Wikipedia COUNT; the clone plans warm in 0.04-0.08 ms over 15 buffers.

**Adopted**

- Partly: per-block bound bytes for dense terms and per-stretch bounds for sparse ones approximate the note's bound directory (layout B/C prerequisite).
- Rows ordered by length inside 64-row blocks matches the note's option (a) for bounding a row's length from its row number (deferring exact lengths); whether the scorer defers dl reads to finalists is not stated.
- Postgres host itself: none (not built).

**Rejected or superseded by measurement**

- Layout A (today's 17 flat sections chunked into pages with today's algorithm) is rejected by the note's own model as over TIN's page budget; the current kernel's windowed OR and bound bytes supersede the 'walk every block entry' algorithm it modelled.
- Stannum's own CAS on BufferDesc (own_pin) rejected as unsafe/private-layout dependent.
- Private files / private mmap of segment bytes rejected (no WAL, no standby, not on Neon/Aurora).

**Open**

- Write-once sections on 1 MiB extents, element-aligned pages (no straddles; padding <=1 KiB units costs 0.9% and removes 63% of straddles), pin-only ReadRecentBuffer hints, bounded pin budget (<=8 on PG 17/18), manual pgstat counting; kill if layout C exceeds 4,000 counted accesses per disjunction on a PlanetScale-shaped trace.
- Co-locate what a scored block needs on 1-2 pages and read exact lengths only for finalists: keyword queries 361-830 pages -> ~150-620; kill a variant if it removes <half the length pages or costs >5% index size.
- Shared generation-keyed DSM mirror for bound planes, lexicon tops and extent tables (37 MB for 1,000 hot terms at 150M rows): removes shared buffer-header atomics on hot pages; defer if <5% gain at 8 clients.
- Custom-scan floor under 100 us: O(terms) term resolution via mirror/memo, manifest cached in rd_amcache; up to 2-3x on sub-millisecond queries vs TIN's 0.55 ms planning.
- Block-major plane for the densest ~32 terms (3.6% of a 50 GB index): 8-word stopword span 11,531 -> ~2,540 pages.

**Numbers worth citing**

- Stannum TIN clone pages per query (conjunction/disjunction/phrase): 3,191 / 6,318 / 4,264 vs TIN's 2,688 / 3,968 / 3,584 (default); TIN full scoring 4,352 / 13,568 / 4,736.
- One hinted pin+release: ~1,300-2,000 cycles on an i7i hyperthread; pins/buffer manager 6.8% of mixed workload cycles.
- Shared hint table hit rate 96-99% vs 38-78% backend-local; -5 to -10% backend CPU, +6% QPS.
- vmcache (SIGMOD 2023): hash-table page translation 336 ns vs 219 ns plain over 128 GB; 10.7 vs 1.6 ns cache-resident.
- Model at 150M rows, layout A vs C: 2-keyword OR 1,776 vs 361 pages; 3-term 5,009 vs 830; COUNT(10% OR 1% OR 0.1%) 4,353 vs 2,812.
- pgbench bare primary-key SELECT over TCP with planning: 14.5 us (Zen 5, PG 19rc1).

**Sources**

- https://github.com/postgres/postgres/blob/REL_19_STABLE/src/backend/storage/buffer/bufmgr.c
- https://github.com/TeamSpringbird/stannum/blob/main/docs/architecture/tin-shape.md
- Leis et al., Virtual-Memory Assisted Buffer Management, SIGMOD 2023 (https://www.cs.cit.tum.de/fileadmin/w00cfj/dis/papers/vmcache.pdf)
- Zhang, Liu, Wang, Are There Fundamental Limitations in Supporting Vector Data Management in Relational Databases?, ICDE 2024

## [build-ingest.md](build-ingest.md)

Build-path analysis: our measured 33 MB/s covers far less work than TIN's 21.6 MB/s/vCPU; proposes single-pass recorder inversion, stripe-parallel block-aligned runs published without re-inversion, a mask tokenizer, and a stated target of 36-52 MB/s per i7i core all-in.

**Findings**

- Our quoted build (238 s for 7.86 GB Wikipedia, 33 MB/s on an M4 P-core) uses a whitespace analyzer over pre-normalised ASCII, no positions, no heap scan or WAL, so it is not comparable with TIN's all-in 21.6 MB/s per vCPU (150M rows, 84.5 GB in 490 s).
- Normalised to an i7i core (0.61 of an M4) we do 20-29 MB/s on the easy workload; with the kernel's own standard analyzer it would be ~11-19 MB/s per M4 core, a third to a half of TIN per core.
- Derived (not measured) profile: per-document sort of term strings 27-46% of the Wikipedia build, posting path (two SipHash lookups per distinct term, per-term Vec, finish) 34-47%.
- Fast indexers (Lucene, Tantivy) hash each token once, keep per-term state next to the key, append to arena streams and sort the vocabulary once per flush; Tantivy's stacker alone runs 237 MiB/s.
- Production engines with real analyzers and durable output sit at 7-22 MB/s per x86 core (Lucene 16.5 MB/s single-thread; ParadeDB 9.1 MB/s/vCPU); 100+ MiB/s only with delimiter tokenisers and tf-only postings.
- Single-threaded final phases cap parallel builds: PG 18 parallel GIN tops out at 2.9x with 6 workers; pg_textsearch leader merge took 17m37s with 15 workers vs ParadeDB 8m55s with 14; ParadeDB's leader-only log_newpage_range WAL pass re-reads the whole index.
- Tantivy's decode/re-encode merge runs 50-75 MB/s of index bytes, which would be 400-600 s for a 30 GB index, more than the whole build budget; a merge of runs over disjoint ascending row ranges needs only concatenation.
- SeekStorm frequent bigrams cost +8% build time and +15% size, 'mixed' bigrams +283% time and +192% size.

**Adopted**

- Multi-threaded batched build (parallel inversion across workers).
- Rows ordered by length in 64-row blocks (the note's Idea 6 windowed length sort, or an equivalent).
- Whether single-pass recorder inversion replaced the per-document sort is not stated in the kernel description.

**Rejected or superseded by measurement**

- Recursive bisection at build time rejected by the note (10-25 min at 150M); BP reordering remains not built.
- The kernel's streamed single-threaded merge is the pattern the note warns against (single-threaded final phase); parallel merge is listed as not built, so this finding is open rather than superseded.

**Open**

- Single-pass recorder inversion with one-line (32 B) term slots, one fast hash per token, no per-document sort: expected 2-2.6x on today's build (Wikipedia 238 s -> 90-120 s), memory per term ~115 B -> ~55 B; kill if Wikipedia improves <1.5x.
- Stripes claimed dynamically via table_index_build_range_scan, runs flushed only at 64-row boundaries in final encoding, published by concatenation or a merged lexicon over extents, pages via bulk_write: removes serial tails; kill if size overhead >3% or QPS -5% at <=8 extents, or 4-thread speedup <3.4x.
- Parallel term-range merge via exact multisequence splitting (if one contiguous segment is required): ~12 s CPU on 8 workers for 30 GB vs 400-600 s decoding merge.
- Mask-based (64-byte class mask) UAX #29 tokenizer with per-block ASCII path plus a surface-form memo: tokenizing >=500 MB/s vs 76-110 MiB/s, stemmed build within 1.15x of unstemmed.
- Sampling pre-pass (0.1% of heap) to fix the dense-term set for bigram terms, table sizes and stripe boundaries: dense pairs at +5-10% build time.

**Numbers worth citing**

- TIN 1.0.2: 150M Stack Exchange, 84.5 GB in 490 s on 8 vCPU = 21.6 MB/s per vCPU, 38.3K docs/s per vCPU.
- ParadeDB 0.25/0.26 same benchmark: 1,160 s, 9.1 MB/s per vCPU, needed 64 GB.
- Ours: Wikipedia 4.64M (7.86 GB) 237.9 s single M4 P-core = 33 MB/s (earlier builders 163.0 s and 189.9 s); Tantivy 0.27 via tantivy-py 175.6 s with positions.
- Lucene nightly single thread 16.5 MB/s (c5.4xlarge); Tantivy bench 41 MiB/s without commit, 21 MiB/s with.
- Moffat and Mackenzie single-core indexer: tokenising and tf counting 420.7 of 574.5 s (73%) on Wikipedia.
- Stated targets: kernel-only >=75 MB/s and all-in >=60 MB/s per M4 P-core; 36-52 MB/s per i7i core, 85 GB in 3.8-5.3 min on 8 unpinned vCPUs; peak ~11.3 GB anonymous memory.

**Sources**

- https://planetscale.com/docs/postgres/search/operations
- https://fulmicoton.com/posts/tantivy-stacker/
- Moffat and Mackenzie, Efficient Immediate-Access Dynamic Indexing, IP&M 2023 (https://jmmackenzie.io/pdf/mm23-ipm.pdf)
- https://github.com/postgres/postgres/commit/8af256524893987a3e534c6578dd60edfb782a77

## [scale-out.md](scale-out.md)

Exact BM25 across shards and partitions, intra-query parallelism, out-of-RAM behaviour and replicas: the kernel is one small API (external additive stats, idf as bits, residual bound, floor) away from bit-identical sharded top-k, which no Postgres engine offers.

**Findings**

- No Postgres search engine scores exactly across partitions or shards: TIN documents per-partition statistics, ParadeDB on Citus only shows ORDER BY id; Elasticsearch, Solr and Vespa make global statistics opt-in.
- Postgres shards and partitions are content-correlated (tenant, time), the regime where Viles and French (SIGIR 1995) show local statistics are harmful.
- Kernel prepare already sums rows, total length and df over segments and bounds do not depend on N or df, so exact sharding needs only exported stats, external-stats prepare, validation (df <= rows, else negative idf misorders the bound heap) and a total (score desc, id asc) order.
- Rust documents f64::ln precision as non-deterministic across platforms/versions; idf must travel as f32 bits to guarantee bit-identical results across x86 and ARM nodes.
- Sharding CPU overhead is S^(1-a) when cost grows as N^a: 8 shards cost 1.34-2.2x the CPU for a = 0.62-0.86 unless the threshold is shared.
- Intra-query parallelism: Postgres worker launch+shutdown 4-5 ms; on 2 cores with 2 clients parallel plans ran 77-79 tps vs 140-147 serial; Bing halved p99 (200 -> 100 ms) by parallelizing only the 3.71% of queries predicted long, for +5% CPU.
- Out of RAM at 150M rows, a term in 10% of docs has an entry in every block: 30.5 MB of block ids/masks/bounds read before scoring, vs TIN's 31 MB per whole disjunction (default).
- WAL replay is single-process at ~190 MB/s: a 50.7 GB end-of-build WAL pass is 4.4-13 min of replica lag and a 2 GB merge a 10-31 s spike; every engine requires hot_standby_feedback.

**Adopted**

- Ties ordered by lower host id and strict pruning (pre-existing, per the note); multi-segment search with the threshold carried from segment to segment.
- Per-stretch / per-block bound bytes partly address the note's 'bound-first reads' requirement for out-of-core (bytes proportional to work).
- Exported stats, external Weights, residual bound, floor, parallel segments with atomic threshold: none adopted.

**Rejected or superseded by measurement**

- The note's observation that today's OR has a = 1 (walks every block entry, so sharding is free) is superseded by the windowed OR with bound accumulators and seeding, which prunes; the S^(1-a) overhead forecast therefore now applies and needs re-measurement.
- Ungated intra-query parallelism rejected (halves throughput when clients saturate cores).

**Open**

- Statistics as an explicit, additive, validated query input (stats(), Weights with idf bits, analyzer fingerprint, top_k_with): exact cross-partition/shard BM25 identical to one index, a claim neither TIN nor ParadeDB makes; E1 is a ~60-line test with no kernel change.
- Out-of-core discipline: page census per query and section, logical and physical MB/query (nobody publishes physical), contiguous per-term ranges with read streams/madvise read-ahead, bound-first reads: up to ~10x on the I/O part at depth 16.
- Residual-bound certificates with a score floor: two-wave shard search proven exact at the coordinator, removing most of the S^(1-a) factor for heavy queries; asking each of 8 shards for 5 instead of 10 needs a revisit for ~3.5% of queries.
- Cost-gated parallel segments with an AtomicU32 fetch_max threshold, gate from lexicon block-entry counts: ~2x lower p99 for gated queries at <2% throughput cost if 2-4% of queries are gated; kill if p99 improves <25%.
- Statistics epochs (cached table-wide stats) plus a WAL budget throttling merges below replica replay (~50 MB/s default): halves fan-out tail exposure (14.9% -> 7.7% at 8 shards) and bounds replica lag.

**Numbers worth citing**

- Sharding CPU factor at S = 8: 2.20 (a = 0.62), 1.68 (a = 0.75), 1.34 (a = 0.86), 1.00 (a = 1).
- Kim et al. ECIR 2016: WAND evaluates 0.34-0.36 of postings on 100 random ClueWeb09-B shards with private heaps; shared thresholds have 'a large effect'.
- Kane and Tompa SIGIR 2018: BMW on GOV2 5.29 ms at k = 10 vs 17.03 ms at k = 1000.
- Bing (Jeon et al. SIGIR 2014): predictive parallelization of 3.71% of queries held p99 at 100 ms instead of 200 ms up to 750 QPS, CPU 28% -> 33%.
- Postgres parallel worker launch+shutdown 4-5 ms (Pettus 2026).
- WAL replay ~188-195 MB/s single process; Lucene 10 prefetch cut a cold 3-term disjunction P50 286 -> 148 us over a 50 GB dictionary.

**Sources**

- https://www.elastic.co/docs/solutions/search/full-text/search-relevance/consistent-scoring
- https://planetscale.com/docs/postgres/search/reference/limitations
- Kim, Callan, Culpepper, Moffat, Does Selective Search Benefit from WAND Optimization?, ECIR 2016 (https://www.cs.cmu.edu/~callan/Papers/ecir16-yubink.pdf)
- Jeon et al., Predictive Parallelization: Taming Tail Latencies in Web Search, SIGIR 2014
