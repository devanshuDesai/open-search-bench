# Phrase, proximity and span queries; positional indexes

Research notes for the bitbm25 kernel. Date: 2026-11-20. Author: research subagent ("positions").

Confidence tags used throughout: **[verified]** = I read the primary source (paper, official doc, source
code, or a file on this machine) and it says this; **[likely]** = secondary source, summarizer-extracted
table, or strong inference; **[unverified]** = could not confirm. Numbers marked "local" were measured on
this laptop from files that already existed (no builds or benchmarks were run); the only thing executed was
a throwaway read-only sampling script (Appendix A).

---

## 1. Summary

1. **Positions are the bulk of a positional index and they barely compress.** Tantivy's `.pos` file is
   61% of its Wikipedia index here: 1.852 GB = **11.1 bits per token occurrence** (local). The literature
   agrees: 8.7-11.1 bits/occurrence on GOV2 depending on codec. A sample of our corpora gives the floor for
   any code that treats terms independently: **8.06 bits** (Wikipedia), 6.68 (Stack Exchange), 5.51
   (MS MARCO). So a better codec buys roughly 15-25% of the positions file, not 2x. Anyone claiming
   much more is storing something lossy.
2. **The speed problem is not positions in general, it is phrases whose terms are all frequent.** TIN's
   benchmark samples 2-15 consecutive words, so it contains "is it", "to a", "is to". In our samples 12%
   (Wikipedia) to 17% (Stack Exchange) of all adjacent token pairs are made of two top-64 terms. Every
   engine that verifies those per candidate document does work proportional to the collection.
3. **The fix for (2) is 20 years old and still right:** index frequent-frequent bigrams as terms
   (nextword / CommonGrams / `index_phrases`). Restricted to pairs where *both* words are in the top 32-64,
   it costs +0.05 to +0.15 postings per token here, and turns those phrases into single-term queries with
   the exact same BM25 score.
4. **Bit-parallel phrase matching on position bitmaps ("Roaringish") is real but is not a storage
   format.** As published it costs 8-16 bytes per (doc, 16- or 64-position group): 74 GB of index for
   20 GB of text. Its fast path needs VP2INTERSECT, which exists only on Tiger Lake and Zen 5, not on the
   Xeons in TIN's benchmark. The useful part is the matching kernel (shift-AND on occurrence bitmaps),
   which we can run on bitmaps materialized at query time from compact positions.
5. **Recommended design** (section 4): compact directly-addressable positions keyed off the exact
   doc length and tf we already store; a hot low-bits plane for a residue-first prefilter; dense-pair
   terms; bound-ordered (BMP-style) verification for phrase top-k; a token-level bit-parallel span engine
   for TINQL-class operators. Nothing here is approximate.
6. **What is novel vs. done** is stated per idea in section 4 and tabulated in section 4.8. Short version:
   pair terms, min-tf phrase bounds, Elias-Fano positions, forward-index recheck are all prior art. The
   residue-first prefilter, bound-ordered phrase verification on block bitmaps, and a Parabix/Wu-Manber
   style span algebra over token-occurrence bitmaps appear to be new combinations (no source found).

---

## 2. Findings

### 2.1 What the competitors and the benchmark actually are

**TIN benchmark and results**
- Corpus: Stack Exchange export, 85 GB, 150M documents. Queries: "sampling substrings ranging from 2 to
  15 terms", each run as conjunction, disjunction and phrase; 3,762 queries in the launch post, 1,254
  texts x 3 in the v1.0.6 post. **[verified]** https://planetscale.com/blog/introducing-tin ,
  https://planetscale.com/blog/tin-v106
- Phrase, top-10 ranked, 8 vCPU / 64 GB container, TIN v1.0.6 vs ParadeDB 0.26.0 **[verified]**
  (tin-v106 post):

  | engine | x86 i7i QPS | p99 | MB/query | ARM i8g QPS | p99 | MB/query |
  |---|---|---|---|---|---|---|
  | TIN (default, dense terms not scored) | 514 | 120 ms | 28 | 381 | 202 ms | 28 |
  | TIN_FULL (all terms scored) | 386 | 157 ms | 37 | 284 | 246 ms | 37 |
  | ParadeDB | 166 | 327 ms | 73 | 122 | 415 ms | 72 |

  ParadeDB's own run of the same workload reports phrase QPS 115.3 (ParadeDB) vs 117.4 (TIN with
  `dense_ratio=2`, i.e. exact scoring), "150M documents, 8 concurrent clients, five-minute runs".
  **[verified]** https://www.paradedb.com/blog/opening-a-closed-tin
  Derived: with 8 clients on 8 vCPUs, 514 QPS is about 15.6 ms of core time per phrase query, 166 QPS is
  about 48 ms. **[likely]** (assumes the 8-client setup applies to PlanetScale's run too.)
- COUNT(*) over the mixed conjunction/disjunction/phrase workload (launch post, 32 GB container, v1.0.2):
  TIN 179 QPS, p99 438 ms, 97 MB/query; ParadeDB 10 QPS, p99 2,704 ms. **[verified]** (introducing-tin)
- Queries made entirely of common words exist in that benchmark ("is it", "to a", "is to") and "dominated
  the list" of largest latency gaps. **[verified]** (ParadeDB post)
- Index build: TIN 50.7 GB in 8m10s, ParadeDB 52.1 GB in 19m20s, for the 85 GB corpus. **[verified]**
  (introducing-tin)

**TIN design and feature surface**
- Postings are keyed by Postgres `ctid`: a 256-bit page-level bitmap per term plus per-page offset
  bitmaps (a page holds at most 291 tuples, so an offset bitmap fits one AVX-512 register); "high-frequency
  terms approach 1 bit per posting, medium-frequency terms settle around 7 bits per posting, and
  rare-frequency terms can approach 25 bits". AND/OR/POPCNT on vector registers. **[verified]**
  (introducing-tin). This is structurally the same idea as our 64-row block bitmaps. The post says nothing
  about how positions are stored. **[verified]** (absence checked in the full text)
- TINQL is a span algebra: "Every TINQL expression produces spans (position ranges)". Operators we must
  match for parity **[verified]** https://planetscale.com/docs/postgres/search/tinql :
  - phrases: `"a b c"`, one-word gap `"a _ c"`, per-position alternatives `"a [b c] d"`, tolerance `"a b"~N`
    ("up to N extra word gaps")
  - proximity: `A THEN/N B` (ordered), `A NEAR/N B` (either order), `(...) WITHIN N` (span width)
  - span relations: `ENCLOSES`, `ENCLOSED BY`, `OVERLAPPING`, `BEFORE`, `AFTER` and `NOT` forms
  - positional filters: `IN FIRST N WORDS`, `IN LAST N%`, `IN MIDDLE N%`, `IN WORDS X TO Y` (0-based)
  - plus fuzzy, wildcard, regex, ranges, `AT LEAST N OF [...]`, boosts, `tin.highlight`
- TIN's default score "leaves out dense terms" (terms in more than 10% of documents); `tin.full_score`
  keeps them. Matching is unaffected. **[verified]** (tin-v106 post, functions reference)

**ParadeDB / Tantivy** (local source, ParadeDB's fork, `version = "0.27.0"`)
- Positions format **[verified]** `/Volumes/ExternalData/repos/_ext/tantivy/src/positions/mod.rs`,
  `serializer.rs`: per term, position deltas (first position of each doc is a delta from 0) are bit-packed
  in blocks of 128 with one bit-width byte per block; the tail is VInt. Blocks span documents.
- Locating a document's positions **[verified]** `src/postings/skip.rs` (`write_total_term_freq`,
  `position_offset += tf_sum`), `src/postings/segment_postings.rs` (`PositionOffsetCache`): the skip entry
  of each 128-doc block carries the sum of term frequencies; inside the block the reader prefix-sums the
  freqs. So random access to one document's positions costs a block decode plus a prefix sum.
- Phrase scoring **[verified]** `src/query/phrase_query/phrase_scorer.rs`: document-level `Intersection`
  (docsets sorted by cost, `src/query/intersection.rs`), then per candidate: decode each term's positions
  with its offset added and intersect sorted `u32` arrays with a scalar two-pointer merge. Slop uses
  `intersection_count_with_carrying_slop`, whose own comment says it "may return an incorrect count in
  some cases".
- Score **[verified]** `src/query/bm25.rs::for_terms`: idf is the *sum* of the terms' idfs; score =
  `weight.score(fieldnorm_id, phrase_count)`. So a phrase is scored like one term whose tf is the phrase
  frequency.
- Top-k pruning **[verified]** `phrase_scorer.rs`: (a) per doc, "An exact phrase cannot occur more often
  than its rarest constituent term": bound = score(min tf), skip the position work if it cannot beat the
  threshold (not for slop); (b) `BlockPruningPhraseScorer` drives a block-max WAND over the first term's
  postings with a phrase-specific block-max weight (`Bm25Weight::for_phrase_pruning`).
- ParadeDB exposes slop as a typmod (`'...'::slop(3)`), phrase via `###`. **[verified]**
  `/Volumes/ExternalData/repos/_ext/paradedb/pg_search/src/api/operator/slop.rs`, `hashhashhash.rs`

**Lucene**
- `.pos` file: PFOR-packed blocks of 128 position deltas, VInt tail; "PositionDelta is ... the difference
  between the position of the current occurrence in the document and the previous occurrence (or zero, if
  this is the first occurrence in this document)". **[verified]**
  https://lucene.apache.org/core/10_3_1/core/org/apache/lucene/codecs/lucene103/Lucene103PostingsFormat.html
- `ExactPhraseMatcher`: conjunction approximation, then a leapfrog over positions led by `postings[0]`
  (`advancePosition` on each other term to `phrasePos + offset`, restart from the lead when one overshoots);
  `maxFreq()` = min of the terms' freqs; in `TOP_SCORES` mode the approximation is wrapped in an
  `ImpactsDISI` whose impacts are the per-term impacts merged by taking the lowest freq and highest norm.
  **[verified]**
  https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/ExactPhraseMatcher.java
- Two-phase iteration with a min-tf score bound dates from LUCENE-8249 (2018). **[verified]** patch text at
  https://issues-test.apache.org/jira/secure/attachment/12922661/LUCENE-8249.patch . A 2026 PR moved the
  bound check before `resetPositions()` for about +5% on exact phrases. **[verified]**
  https://github.com/apache/lucene/pull/15861
- Phrase queries are Lucene's slow category. Nightly luceneutil, 2025-08-25: `Phrase` 46.9 QPS,
  `CountPhrase` 21.7, `SloppyPhrase` 8.4, `FilteredPhrase` 83.7, against `AndHighMed` 361.0 and
  `CountOrHighHigh` 451.6 on the same box. **[verified]**
  https://benchmarks.mikemccandless.com/2025.08.25.18.04.16.html
- Lucene Intervals "implement minimum-interval algorithms taken from the paper Efficient Optimally Lazy
  Algorithms for Minimal-Interval Semantics". **[verified]**
  https://lucene.apache.org/core/10_3_0/queries/org/apache/lucene/queries/intervals/Intervals.html
- Elasticsearch `index_phrases`: "two-term word combinations (shingles) are indexed into a separate field.
  This allows exact phrase queries (no slop) to run more efficiently, at the expense of a larger index".
  **[verified]** https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/index-phrases .
  With it the explain output shows `weight(artist._index_phrase:at the ...)`, i.e. the shingle is scored
  with its *own* statistics, so scores differ from a `PhraseQuery`. **[verified]**
  https://spinscale.de/posts/2021-04-14-using-the-common-grams-filter-for-faster-queries.html
- Elasticsearch `match_only_text` stores no positions: "phrase queries run slower because positions are
  read from `_source` rather than the index". **[verified]**
  https://www.elastic.co/docs/deploy-manage/production-guidance/optimize-performance/search-speed

**PISA** has no positional index and no phrase queries: no match for "phrase", "positional" or
"proximity" in `include/`, `src/`, `tools/`, `docs/src`. **[verified]** (grep of
`/Volumes/ExternalData/repos/_ext/pisa`)

**SereneDB** (2026-11) documents the same structure again: conjunction first, leapfrog led by the rarest
part, top-k pruning from "the rarest part's position count", slop computed as Lucene does (largest shift
minus smallest shift). With gap ranges the frequency bound becomes lead count x window widths. A sloppy
matcher beat rewriting to a disjunction of exact phrases by 13x-41x at slop 5. **[verified]**
https://serenedb.com/blog/phrases-gaps-intervals-slop

**Local baselines** (existing result files, `results/*.jsonl` in the main checkout, one thread)
**[verified, local]**

| corpus | engine | top10:phrase QPS | count:phrase QPS |
|---|---|---|---|
| Wikipedia 4.64M docs | tantivy (in-process) | 654 | 853 |
| Wikipedia 4.64M docs | paradedb (Postgres) | 185 | 329 |

Caveat that matters for every experiment below **[verified, local]**: the *generated* phrase workload is
2-3 consecutive tokens and resamples any phrase matching more than 20,000 documents
(`bench/queries.py:12`, `:56-66`), and phrase top-10 correctness is match-set membership only, not a
phrase-BM25 ranking (`bench/run.py:70-72`). So today's laptop numbers exclude exactly the queries that
dominate TIN's benchmark. In the ParadeDB-Wikipedia query set (302 texts), phrase lengths are
2 (198), 3 (83), 4 (13), 5-7 (6), 21 (1); median match count 61, p90 969.

### 2.2 How many bits a position costs

**Measured on this machine** **[verified, local]** (Tantivy index files under
`/Volumes/ExternalData/repos/open-search-bench/indexes/*/tantivy`, summed by extension; token counts from
the prepare logs: Wikipedia 4,640,493 docs x 287 tokens, MS MARCO 5,000,000 x 58)

| corpus | `.pos` | `.idx` (docs+freqs+skips) | `.term` | total | positions, bits/occurrence |
|---|---|---|---|---|---|
| Wikipedia | 1,851,968,222 B | 1,062,718,363 B | 105 MB | 2,907.6 MB | **11.1** |
| MS MARCO 5M | 255,373,764 B | 327,923,390 B | 15 MB | 595.1 MB | **7.0** |
| cooking.stackexchange (92K docs) | 13,515,248 B | 10,334,885 B | 0.9 MB | 24.2 MB | about 9.9 (token count estimated from a 40K-doc sample mean of 118.2; +-10%) |

Positions are 61% of Tantivy's Wikipedia index and 41% of its MS MARCO index.

**Sample statistics** **[verified, local sample]** (Appendix A; 20,000 Wikipedia docs / 6.59M tokens,
50,000 MS MARCO docs / 2.84M tokens, 40,000 Stack Exchange docs / 4.73M tokens)

| quantity | Wikipedia | Stack Exch. | MS MARCO |
|---|---|---|---|
| mean doc length (tokens) | 330 | 118 | 57 |
| token-weighted mean doc length | 1,727 | 240 | 66 |
| share of tokens in docs <= 64 / <= 256 tokens | 3.6% / 16.5% | 12.2% / 71.9% | 61.0% / 100% |
| (term, doc) postings per token | 0.425 | 0.618 | 0.702 |
| postings with tf = 1 | 68.3% | 73.2% | 74.7% |
| occurrences that sit in tf = 1 postings | 29.0% | 45.2% | 52.4% |
| A: fixed width, ceil(log2 dl) per position | 10.24 bits | 7.85 | 6.38 |
| B: sum over postings of log2 C(dl, tf) (floor for any per-term code that knows dl and tf) | **8.06** | **6.68** | **5.51** |
| C: log2(dl! / prod tf!) per doc (floor given the bag of words) | 6.64 | 5.28 | 4.15 |
| zero-order word entropy H0 | 11.03 | 9.77 | 11.00 |
| Tantivy actual (above) | 11.1 | ~9.9 | 7.0 |

Reading: Tantivy's block-of-128 bit-packing is *worse than naive fixed-width positions* on Wikipedia
(11.1 vs 10.24). The likely reason (inference from the format, not measured) is that it mixes
first-in-document positions (large) and in-document gaps (small) in one block with one bit width. A code
parameterized by the document's length and the posting's tf can approach
row B. Row C is not reachable by per-term lists (it needs cross-term exclusivity). A forward index at H0
costs about as much as Tantivy's positions alone while also containing the doc ids and tfs, but it is not
searchable by term.

**Literature**
- GOV2 (25M docs, 5.5G postings, 23G occurrences), bits per element **[likely]** (table extracted from
  arXiv HTML by a summarizer; column mapping inferred): positions 10.17 (Elias-Fano "quasi-succinct"),
  11.11 (gamma/delta), 8.65 (Golomb); pointers 7.42 / 8.47 / 6.94; counts 2.98 / 2.56. Titles: positions
  3.84; tweets: 4.67. Vigna, "Quasi-succinct indices", WSDM 2013, https://arxiv.org/abs/1206.4300
  The same paper reports "a ≈40% improvement for phrasal queries" over MG4J's gap-coded index because
  "being able to address in average constant time every element of the index is a real advantage", and the
  phrase "Romeo and Juliet" at 2.53 against Lucene's 6.36 (same units in the paper's table).
  **[verified]** (quoted text in the arXiv HTML)
- "the position data in the index is significantly larger (by a factor of 3 to 5) than the docID and
  frequency data"; page-adaptive codes (Rice parameter chosen from the page size and the in-document
  frequency) beat list-adaptive ones by 10-15%; best scheme 19.58 MB/query vs PForDelta 23.67.
  **[verified]** Yan, Ding, Suel, "Compressing Term Positions in Web Indexes", SIGIR 2009,
  https://research.engineering.nyu.edu/~suel/papers/position.pdf
- GOV2: non-positional index 9,739 MB; positional lists 28,373 MB (Rice, 2.91x) or 31,338 MB (S16, 3.22x).
  **[verified]** Arroyuelo et al., SIGIR 2012, https://users.dcc.uchile.cl/~darroyue/papers/sigir2012.pdf
  Derived: 28,373 MB over 23G occurrences is about 10.3 bits per occurrence. **[likely]**
- PFBC: fixed bit width per block of positions gives direct addressing with "marginal" size loss vs
  OptPFD. **[verified]** Akritidis and Bozanis, DEXA 2012,
  https://people.iee.ihu.gr/~lakritidis/downloads/papers/DEXA_2012_ab.pdf
- Dynamic index: about 2 bytes per posting document-level and "less than three bytes per posting if
  term-position information is also required". **[verified]** Moffat and Mackenzie,
  https://arxiv.org/abs/2211.06030
- Books (HathiTrust, about 100,000 words per document): "the positions index ... is about 85% of the total
  index size". **[verified]**
  https://old.www.hathitrust.org/blogs/large-scale-search/slow-queries-and-common-words-part-1.html

### 2.3 Bigram / nextword / CommonGrams indexes

- Auxiliary nextword index for the commonest first words: phrase queries in "half the time" for a space
  overhead of "only 10% of the size of the inverted file". **[verified]** Bahle, Williams, Zobel, SIGIR
  2002, https://dl.acm.org/doi/10.1145/564376.564415
- Partial nextword + partial phrase + inverted index: "a quarter the time ... the additional space
  overhead is only 26% of the size of the inverted file"; a *full* nextword index is "twice as large as
  conventional inverted files". **[verified]** Williams, Zobel, Bahle, TOIS 2004,
  http://dl.acm.org/doi/10.1145/1028099.1028102
- HathiTrust CommonGrams (bigram when *one or both* words are in a 32-word list): index +40% (35% to 47% of
  document size); average response 459 ms to 68 ms; p99 6,784 ms to 2,226 ms; the slowest query went from
  about 2 minutes to 3.6 s; 400 common words brought p99 to 1,200 ms. Full bigrams would triple the index.
  **[verified]**
  https://old.www.hathitrust.org/blogs/large-scale-search/slow-queries-and-common-words-part-2.html ,
  https://old.www.hathitrust.org/comment/reply/159.html
- Menezes' simdphrase merges "common tokens" (top 50, sequences up to 3) at index time and picks the
  cheapest segmentation of the query by dynamic programming. **[verified]**
  https://gab-menezes.github.io/2025/01/13/using-the-most-unhinged-avx-512-instruction-to-make-the-fastest-phrase-search-algo.html
- Nextword indexes hold up in a modern comparison: "The nextword index (NW) is smaller than all suffix
  array indexes, and provides materialization times which are reasonably fast". **[verified]** Petri and
  Moffat, "On the Cost of Phrase-Based Ranking", SIGIR 2015, https://doi.org/10.1145/2766462.2767769
- Sketch-based n-gram statistics (approximate) exist but are not exact. **[verified]** Huston, Culpepper,
  Croft, TOIS 2014, https://doi.org/10.1145/2559168

**How big would a both-words-frequent pair index be here?** **[verified, local sample]**

| K (top terms by collection frequency) | corpus | top-K share of tokens | adjacent pairs with both in top-K (share of positions) | extra (pair, doc) postings per token | all-top-K trigrams | pairs with df >= 1% |
|---|---|---|---|---|---|---|
| 16 | Wikipedia | 29.8% | 5.9% | 0.026 | 0.4% | 86 |
| 32 | Wikipedia | 35.3% | 8.7% | 0.046 | 1.0% | 222 |
| 64 | Wikipedia | 40.0% | 12.1% | 0.072 | 2.4% | 446 |
| 128 | Wikipedia | 45.1% | 17.0% | 0.111 | 5.4% | 719 |
| 16 | Stack Exch. | 28.6% | 4.5% | 0.037 | 0.4% | 67 |
| 32 | Stack Exch. | 36.9% | 9.8% | 0.083 | 1.9% | 175 |
| 64 | Stack Exch. | 45.5% | 17.3% | 0.152 | 5.8% | 374 |
| 128 | Stack Exch. | 54.7% | 27.5% | 0.244 | 13.2% | 575 |
| 64 | MS MARCO | 38.6% | 11.4% | 0.099 | 2.4% | 106 |

For comparison, base postings per token are 0.425 / 0.618 / 0.702. So K = 64 adds 17% (Wikipedia), 25%
(Stack Exchange), 14% (MS MARCO) more postings; K = 32 adds 11% / 13% / 9%. CommonGrams-style "either
word frequent" would cover 58-73% of all positions at K = 32-64, which is why HathiTrust paid +40%.
Document frequency of the top pairs: "of the" 61% of Wikipedia docs, "in the" 60%, "is a" 53%; on Stack
Exchange "in the" 34%, "of the" 31%, "if you" 23%, "it is" 16%. Terms with df >= 10% of docs (TIN's
dense threshold): 138 on Wikipedia (45% of tokens), 113 on Stack Exchange (53% of tokens), 38 on MS MARCO.

### 2.4 Roaringish and bit-parallel matching

- Turnbull (Jan 2024): pack `doc_id:32 | position_group:16 | 16-bit position bitmap` into a `u64`, keep
  one sorted array per term, intersect on the upper 48 bits, then `(lhs_bits << 1) & rhs_bits`; popcount
  gives the phrase frequency; a second pass handles matches that straddle a group. Slop "doesn't (yet)
  handle this case". **[verified]** https://softwaredoug.com/blog/2024/01/21/search-array-phrase-algorithm ,
  https://softwaredoug.com/blog/2024/03/24/searcharray-spans
- Menezes (Jan 2025): same layout with an AVX-512 intersection (`VP2INTERSECTQ` + compress), galloping when
  one side is 650x (first phase) or 120x (second phase) larger, plus common-token merging. On 3.2M
  MS MARCO documents (20 GB of text) single-threaded, returning matching doc ids with no ranking:
  0.003-14 ms per query, and the scalar ("naive") path is typically 2x-7x slower than the SIMD one (e.g.
  9.375 ms vs 1.776 ms). **[likely]** (per-query table extracted from the post by a summarizing fetch)
  "We beat Meilisearch in 49/53 queries". Index: "When compared to my version the index size is only 74GB"
  (Meilisearch "almost 300GB"). **[verified]** (quoted verbatim from the page tail)
- ClickHouse RFC (Apr 2026): the same idea with `UInt128 = doc_id:32 | group:32 | bitmap:64`, i.e. exactly
  "64-token bitmap windows at the position level"; keys delta+bit-packed, bitmaps stored raw; estimated
  "roughly 2-3x index size increase"; NEON path compares 2 keys per iteration. **[verified]**
  https://github.com/ClickHouse/ClickHouse/issues/101473
- VP2INTERSECT: Intel lists "Tiger Lake (not currently supported in any other processors)"; AMD Zen 5 has
  it. Sapphire Rapids: no. **[verified]** Intel ISE reference 319433-051 table 1-2,
  https://cdrdv2-public.intel.com/812218/architecture-instruction-set-extensions-programming-reference.pdf ;
  https://en.wikipedia.org/wiki/AVX-512 . The i7i's "5th generation Xeon" is Emerald Rapids, same feature
  set as Sapphire Rapids. **[likely]** On Tiger Lake the native instruction is slower than an emulation
  built from AVX-512F (22.5 vs 24.5 cycles per 16x16 compare). **[verified]** Diez-Canas,
  https://arxiv.org/abs/2112.06342
- Bit-parallel regular expression matching over *character-class* bitstreams is established: Parabix /
  icgrep, with `MatchStar(M, C) = (((M & C) + C) xor C) | M` to advance markers through runs of a class.
  **[verified]** Cameron et al., PACT 2014, https://www2.cs.sfu.ca/~ashriram/papers/2014_PACT_GREP.pdf
- I found no paper or engine that applies Wu-Manber style error registers, Parabix-style marker streams,
  or minimal-interval algebra to *token-occurrence* bitmaps. The closest are the three Roaringish sources
  above (exact phrase only) and a 2014 patent on restricting positional checks to rows selected by term
  bitmaps (US 8,843,499), which is what every engine's conjunction-then-verify already does.
  **[unverified absence]** (two targeted searches; absence of evidence only)

### 2.5 Storing the text instead of positions

- GOV2, extracting query-term positions for the top 200 documents **[verified]** (Arroyuelo et al. 2012,
  Table 2): positional lists 1.75 ms (S16) to 3.27 ms (Rice) per query at 28-31 GB; VByte-coded term-id
  text 3.81 ms at 38.3 GB; snappy blocks 33.5 ms at 34.6 GB; lzma blocks 482 ms at 15.0 GB; VByte+lzma
  906 ms at 12.5 GB. Their conclusion: "not to index" is viable *when positions are needed only for a few
  hundred top documents*.
  Derived: about 19 us per (long) document for the VByte forward scan, 2.4 ms for lzma. **[likely]**
- Word-based compressed suffix arrays replace the text in 35-43% of its size and count phrase occurrences
  in time independent of the number of occurrences. **[verified]** Farina et al., TOIS 2012,
  https://users.dcc.uchile.cl/~gnavarro/ps/tois11.pdf . But in a ranked-retrieval comparison, positional
  intersection (Elias-Fano) is faster when the shortest list is short (1.22 ms vs 18.16 ms), suffix-array
  methods win only when no term is infrequent, and the fastest variant needed 98 GiB for GOV2. **[verified]**
  Petri and Moffat 2015. "inverted indexes are preferable over purely suffix-array-based techniques for
  in-memory (English) text search engines". **[verified]** Transier and Sanders, TOIS 2010,
  https://dl.acm.org/doi/10.1145/1877766.1877768
- A positional inverted index that doubles as the text ("PISI") is possible at about 40-43% of the text
  but 23x slower than a plain positional index. **[verified]** https://doi.org/10.1109/dcc.2016.97

### 2.6 Interval semantics

- Minimal-interval semantics: a query maps a document to an antichain of intervals (no interval contains
  another); AND/OR are linear in the intervals and logarithmic in the operands; ordered AND and the
  Brouwerian difference are linear; operators include BLOCK (phrase), AND<, LOWPASS_k (width filter).
  **[verified]** Boldi and Vigna, https://arxiv.org/abs/0710.1525 (TCS 648, 2016); origin: Clarke, Cormack,
  Burkowski, "An Algebra for Structured Text Search and a Framework for its Implementation" (1995), cited
  there as [5].
- Engines disagree on frequencies, which matters for "exact" claims: Lucene counts minimal matches only
  (`quick quick fox` gives 1 for `ordered(quick fox)`), SereneDB counts every combination (2), Lucene's
  sloppy phrase frequency weights matches by distance, Tantivy counts. **[verified]** (SereneDB post;
  Tantivy source)

---

## 3. What this means for our kernel

Facts about the kernel that constrain the design **[verified]**
(`/Volumes/ExternalData/repos/bitbm25/src/lib.rs`):
- Per (term, block) either a *single* (`s_rows: u32`, `s_tfs: u8`, `s_ub: u8`) or a *multi* (`m_blocks: u32`,
  `m_masks: u64`, `m_tf_off: u32`, `m_ub: u8`, plus `m_tfs` bytes). Exact `dl: u32` per row. The bound byte
  is the block's max `tf_part`, independent of idf, so it can be reused with any idf, including a phrase's
  summed idf.
- `and_blocks` already produces (block, row mask) for the rows containing all terms. That is the phrase
  candidate set, for free.
- The builder sorts each document's token spans by text and so discards order (`Builder::add`,
  lib.rs:1047). Positions must be captured before that sort.
- The standard analyzer drops stopwords with `continue`, without a position increment
  (`analyzer.rs:104`). For TIN-parity phrases the stopwords must be indexed, or at least advance the
  position.

The cost model that decides everything. For a phrase with terms t1..tn:
`T = c_and * (blocks of the rarest term) + c_bound * (candidate rows) + c_verify * (rows verified) +
c_cold * (rows whose cold position bits are read)`.
- If one term is rare, the candidate set is small and everything is cheap. Tantivy is already fine here.
- If all terms are frequent, candidates are a constant fraction of the collection. At 150M documents and
  10 ns per candidate that is over a second on one core. Top-k pruning rescues the ranked case only when
  matches are common among candidates; COUNT gets no help at all.
- Therefore: (1) make the all-frequent case a different query (pair terms); (2) make `rows verified` small
  for top-k (bound ordering); (3) make `c_verify` and `c_cold` small (hot residues, O(1) addressing).

---

## 4. Ideas for our kernel

Ranked by expected value. Each has: mechanism, expected gain, smallest laptop experiment that confirms or
kills it, how it extrapolates, what a hostile reviewer says, novelty.

### 4.1 Dense-pair terms: index bigrams whose two words are both frequent

**Mechanism.** Per segment, pick a dense set D (top K terms by df, K about 32-64, or "df >= 10%" to mirror
TIN's `dense_ratio`). For every adjacent token pair (a, b) with both in D, add an ordinary term `a\x1fb`
with ordinary postings: row masks, tf = number of start positions of the pair in the row, the usual bound
byte. No positions for pair terms. Query planning per segment:
- 2-word phrase, both dense: it *is* the pair term. Score = (idf(a) + idf(b)) x tf_part(pair tf, dl), which
  is exactly the positional phrase score (same pf, same dl), so results are identical whichever path runs.
  The stored bound byte is idf-free, so block-max pruning works unchanged. COUNT = popcount over the pair's
  masks (or its df when there are no deletes or filters).
- Longer phrases: cover runs of dense words with pair terms (overlapping pairs: "is to a" becomes
  `is_to` AND `to_a`), intersect those with the non-dense terms, then verify the survivors with the
  unigram positions. Candidates shrink from "documents containing these stopwords" (nearly all) to
  "documents containing these bigrams".
- Build: at `finish`, walk the dense terms' positions in row order (K cursors) and emit adjacent pairs;
  at merge, regenerate the same way. No forward buffer needed.

**Expected gain.** These are the queries that set the tail. With K = 64, 12% of 2-token windows on
Wikipedia and 17% on Stack Exchange are dense-dense (section 2.3). Without pair terms, COUNT("of the") at
150M docs must verify every document that contains both words, which is most of the collection: on the
order of 1-2 s of core time at 10-20 ns per candidate (estimate). With the pair term it is a popcount over
at most N/64 = 2.3M masks: a few milliseconds (estimate). Ranked top-10 becomes a single-term block-max
query. Prior evidence of the effect size:
HathiTrust average 459 ms to 68 ms and p99 6.8 s to 2.2 s; Williams et al. 4x at +26% space.
Cost: +0.046 (K=32) to +0.072 (K=64) postings per token on Wikipedia, +0.083 to +0.152 on Stack Exchange,
i.e. +11% to +25% postings. Most of those postings are in dense blocks (the top pairs have df of 30-60%).

**Smallest experiment.** (a) Offline: generate pair postings for K in {16, 32, 64, 128} on the 4.64M
Wikipedia and 5M MS MARCO corpora, encode them in the kernel's block layout, report added bytes. (b) Add a
TIN-like workload to the harness: sample 2-15 consecutive tokens with *no* match cap, tag each query as
rare-led, medium-led, all-dense-2, all-dense-3+. (c) Run COUNT and top-10 with and without pair terms.
Kill if the added bytes exceed about 15% of the index for less than a 3x p99 improvement on the all-dense
classes.

**Extrapolation.** Pair-term cost is the cost of a single dense term, which the kernel already scales
linearly (masks per block). Postings per token is a property of the language, so the size ratio carries to
150M documents; the Stack Exchange sample is the relevant one (+13% to +25%). Graviton vs Xeon: only
popcount and AND, no ISA risk.

**Hostile reviewer.** "This is CommonGrams; Elasticsearch has had `index_phrases` since 6.4." Correct, and
we should say so. The differences are narrow and concrete: both-words-dense only (5-17% of positions, not
60-70%), identical scores to the positional path, and block-max on the pair term. "K is arbitrary": make it
a build parameter and publish the size/latency curve. "Dense sets differ across segments": plan per
segment, fall back to the positional path where a pair is missing.

**Novelty.** Low (2/5). It is the right old idea, tuned.

### 4.2 Bound-ordered phrase top-k ("BMP for phrases")

**Mechanism.** Phrase score = S x tf_part(pf, dl) with S = sum of idfs and pf <= min_i tf_i. So:
- block bound = S x unit x min_i ub_i(block), all from data the AND already touches (no positions);
- row bound = S x tf_part(min_i tf_i(row), dl[row]), from tf bytes and dl (no positions). Because 68-75%
  of postings have tf = 1, the row bound usually *equals* the score if the phrase matches at all.
Collect candidate blocks from `and_blocks`, heapify by block bound, pop in descending order, stop when the
bound cannot beat the k-th score. Inside a block compute row bounds, skip rows that cannot compete, verify
positions only for the rest. This is Block-Max Pruning (Mallia, Suel, Tonellotto, SIGIR 2024,
https://arxiv.org/abs/2405.01117 **[verified]**) with the sum replaced by a min and with verification as the
"evaluate block" step.

**Expected gain.** Rows verified falls from "all candidates" to roughly k / (match rate among the best
candidates), plus ties. Phrase top-10 should then cost about what our AND top-10 costs (1,574 QPS on
Wikipedia, per the brief) plus a few dozen verifications, against Tantivy's 654 and ParadeDB's 185 on the
same corpus: an estimated 1.5-2.3x over Tantivy in-process and 5-8x over ParadeDB before any work on the
AND path itself. No gain for COUNT, and little when matches are rare among candidates (see 4.1 and 4.4 for
those).

**Smallest experiment.** Implement phrase top-k on the kernel with the dumbest possible positions (a flat
`u32` array plus offsets) so that only the traversal is under test. Extend the oracle with phrase BM25
(sum of idfs x tf_part(pf, dl)) to check exactness. Measure rows verified / candidate rows and QPS vs
Tantivy at one thread on Wikipedia and MS MARCO. Kill if the median query still verifies more than half its
candidates, or if QPS does not beat Tantivy.

**Extrapolation.** Blocks visited before termination depends on the bound distribution, not on N, once N
is large enough to contain k good matches; the fixed cost is the AND over the rarest term's blocks, linear
in N. Measure at 0.5M / 1M / 2M / 4.64M documents and fit both terms.

**Hostile reviewer.** "Lucene and Tantivy already prune phrases with the min-tf bound." Yes (section 2.1);
the difference is visiting blocks in bound order instead of doc-id order, which the 64-row block layout
makes cheap. "Phrase top-10 by BM25 with pf = 1 just returns the shortest matching documents": true, that
is what the benchmark defines, and it is why the bound is tight.

**Novelty.** Medium (3/5): a new combination of two published techniques.

### 4.3 Compact, directly addressable positions

**Mechanism.** One positions stream per term, in posting order, with the code for each posting chosen from
values the index already stores exactly: the row's `dl` and the posting's tf.
- tf = 1 (68-75% of postings): the position in `bits(dl - 1)` bits. No header.
- tf >= 2: Elias-Fano over the universe [0, dl) with `l = floor(log2(dl / tf))` low bits per position and
  unary high bits. No header either: l is derived from (dl, tf). At most 2 + log2(dl/tf) bits per position,
  about half a bit above row B of the table in 2.2.
- Keep first-in-document positions and in-document gaps out of the same fixed-width block. This is what
  costs Tantivy and Lucene their extra bits.
- Addressing: multis get a positions offset per block entry (the block's `dl` and tf bytes are contiguous,
  so the in-block prefix is one short loop); singles need a sampled offset plus a way to size their
  predecessors without touching `dl` at random. Options to measure: (i) an 8-bit inline slot per single
  holding the low 8 position bits, which is the whole position for documents of at most 256 tokens (72% of
  Stack Exchange tokens, 100% of MS MARCO, 16.5% of Wikipedia), with the remaining high bits in a cold
  stream; (ii) fully packed with an offset every 16 singles and a 4-bit width class per row; (iii) plain
  `u16` inline with an escape.

**Expected gain.** Target 8.6-9.5 bits per occurrence on Wikipedia against Tantivy's measured 11.1: a
positions file of about 1.43-1.58 GB instead of 1.85 GB (15-23% smaller). On Stack Exchange text about
7.2-7.6 bits against about 9.9. The floor for this family is 8.06 / 6.68 / 5.51 bits (row B). The larger
win is access: a posting's positions are located without decoding a 128-entry block.

**Smallest experiment.** A size-only script over the full Wikipedia and MS MARCO corpora that emits, for
each layout, total bits including every offset and class array. No query code. Kill the size claim if the
best layout is above 0.9x Tantivy's `.pos` (1.67 GB on Wikipedia, 230 MB on MS MARCO); then keep the layout
only for its access cost.

**Extrapolation.** Bits per occurrence depend on the document length distribution, not on N. For the
150M-document Stack Exchange corpus (about 100 tokens per document, so about 15 billion occurrences
**[likely]**, from 85 GB / 150M docs), 7.5 bits is about 14 GB of positions. Whole-index arithmetic, to
keep us honest: base postings at today's roughly 5.5 bytes each would be about 51 GB on that corpus, more
than TIN's entire 50.7 GB index. Positions are not where our size problem is; the 6-byte single is.

**Hostile reviewer.** "8.06 is a bound, not a file size, and you have ignored addressing overhead."
Correct: the experiment reports files. "Elias-Fano for positions is Vigna 2013 and (dl, tf)-adaptive
parameters are Yan-Ding-Suel 2009." Also correct; this is engineering, not research.

**Novelty.** Low (2/5).

### 4.4 Residue-first verification on a hot low-bits plane

**Mechanism.** Split each position p into low bits r = p mod 64 (hot, next to the tf bytes) and the rest
(cold). For a candidate row build one `u64` per term: `sig = OR of (1 << r)`. For an exact phrase with
offsets o_i, `m = AND_i rotr(sig_i, o_i mod 64)`. If m = 0 the row cannot match and nothing cold is read.
If the row has at most 64 tokens, use shifts instead of rotates and m is the exact match bitmap:
`popcount(m)` is the phrase frequency. Otherwise read the cold bits only for the occurrences whose residues
survived.
- False-positive rate for two tf = 1 terms in a long document: 1/64. In general about tf_a x tf_b / 64,
  multiplied again by each further term's residue density.
- Exact with no cold access for 75% of MS MARCO documents (61% of its tokens) and 35% of Stack Exchange
  documents; with the 8-bit variant of 4.3, for every document of at most 256 tokens.
- Note what does *not* help: two coprime moduli (say 64 and 63). By the Chinese remainder theorem the pair
  of residues is just the position mod 4032, i.e. more low bits. Residues only become a lossy signature
  when several positions are OR-ed into one word, which is precisely the per-row `sig` above.

**Expected gain.** Verification cost for non-matching candidates drops to a few shifts and ANDs on bytes
already in cache, and cold position reads drop to (true matches + about 2% of the rest). That attacks the
two cases 4.1 and 4.2 do not cover: COUNT on medium-frequency phrases, and top-k when matches are rare
among candidates. It also attacks MB/query (TIN reports 28-37 MB per phrase query). Estimated 2-5x on
COUNT(phrase) verification versus decoding and merging full position lists; this is an estimate and is the
least certain number in these notes.

**Smallest experiment.** Record the candidate sets from the 4.2 experiment. Microbenchmark three kernels
on them: (a) decode + leapfrog (Lucene style), (b) residue-first, (c) full per-document bitmaps. Report ns
per candidate, the fraction of candidates that touch cold data, and bytes touched per query. Kill if (b) is
not at least 1.5x faster than (a) on the medium-led class.

**Extrapolation.** ns per candidate is independent of N while the hot plane fits in cache per query; at
150M documents it will not for frequent terms, so repeat the microbenchmark with a working set larger than
the M4's L2 (interleave queries over a large index) to get the memory-bound constant. Uses only 64-bit
rotates, AND, popcount: the same code on NEON, SVE2 and AVX-512 hosts; x86 can batch 8 rows per vector
later.

**Hostile reviewer.** "Roaringish already does bitmap phrase matching." It intersects (doc, group) keys
first and tests bits second, on 8-16 bytes per group. This tests the low bits first on 6-8 bits per
occurrence and reads the group only for survivors; candidates come from the document-level block bitmaps,
so there is no key intersection and no dependence on VP2INTERSECT. "Residue tests are useless for dense
terms in long documents (the signature saturates)": true, which is why dense-dense goes to pair terms.

**Novelty.** High-ish (4/5), confidence in novelty moderate: I found no description of low-bits-first
positional filtering, but it is simple enough that it may exist unpublished.

### 4.5 A token-level bit-parallel span engine (for TINQL-class operators)

**Mechanism.** For a candidate row, materialize each operand as a bitstream over token positions (bit p
set iff the operand occurs at p; multiword with carries; only the windows near the rarest operand for long
documents). Compile the span expression to straight-line word operations:
- exact phrase, gaps `_`, alternatives: `M = AND_i (B_i >> o_i)` with `B = B_b | B_c` for alternatives.
  This is Shift-And with the roles of text and pattern swapped, and is what Roaringish does.
- `A THEN/N B`: `B_B & smear_up(B_A, N+1)`, where `smear_up(X, k) = OR_{j=1..k} (X << j)` in O(log k)
  shift-ORs. `NEAR/N`: the symmetric OR of two of those.
- `"a b c"~N` (total gap budget N, ordered): Wu-Manber registers. Keep G^0..G^N, where G^j marks ends of
  partial matches that used j extra words; start with G^0 = B of the first term and the rest zero. For the
  next term with bitstream B: `T^0 = G^0 << 1; T^j = (G^j | T^{j-1}) << 1; G'^j = B & T^j`. The result is
  the OR of the final G^j. O(n x N) word operations per 64 positions.
- Lucene-style slop (largest shift minus smallest shift <= s, any order): align the streams by their query
  offsets (`D_i = B_i` shifted by `o_max - o_i`), `W_i = OR_{j=0..s} (D_i >> j)`, a match exists iff
  `AND_i W_i != 0`. (This ignores Lucene's rule that a repeated term may not reuse one position.)
- `WITHIN w` over n operands: `AND_i OR_{j<w} (B_i >> j)`. `IN FIRST N WORDS`: AND with a mask.
  `AT LEAST m OF [...]` at a position: bit-sliced counter (carry-save adders) over the aligned streams.
- "followed by any run of class C" (for example, skip stopwords): Parabix `MatchStar`.
- Span relations: under minimal-interval semantics a result is an antichain, so its starts and its ends are
  both strictly increasing. Represent it as two bitstreams (S, E) where the k-th set bit of S pairs with the
  k-th set bit of E. Then `A ENCLOSES B` for an A-span [s, e] is `rank(E_B, e+1) > rank(S_B, s)`: two
  popcounts per span, no merge loop. `BEFORE`/`AFTER`/`OVERLAPPING` reduce similarly.

**Expected gain.** Feature parity with TINQL and Lucene intervals from one small evaluator instead of one
matcher per operator; cost per candidate is (number of operators) x ceil(window / 64) word operations with
no data-dependent branches. For exact phrases on short documents it coincides with 4.4. For sloppy and
proximity queries the incumbents are slow (Lucene `SloppyPhrase` 8.4 QPS vs `Phrase` 46.9; Tantivy's slop
count is admittedly inexact), so there is room, but I have no measurement.

**Smallest experiment.** Implement exact phrase, `THEN/N`, `NEAR/N` and the gap-budget phrase over
`Vec<u64>` bitstreams. Differential-test against a brute-force enumerator on 100K documents (as SereneDB's
contributors did for their matcher). Then time against Tantivy's slop on the Wikipedia phrase set. Kill if
it is slower than leapfrog on the exact-phrase class *and* not faster on slop >= 2.

**Extrapolation.** Per-candidate cost, independent of N. Long documents (books) are the risk: a
100,000-token document is 1,563 words per stream, so the window restriction is mandatory there.

**Hostile reviewer.** "Materializing bitmaps for sparse terms in long documents is slower than a leapfrog
over three positions." Yes; choose per row (all in-row tfs small: leapfrog; otherwise bitmaps). "Your
frequencies will not match Lucene's or TIN's": frequency semantics differ between Lucene, Tantivy and
SereneDB already (section 2.6); pick one, document it, and put it in the oracle.

**Novelty.** High (4/5) as a combination; each ingredient is published (Shift-And, Wu-Manber, Parabix,
minimal-interval semantics, Roaringish).

### 4.6 Positions optional, with exact recheck from the host's text

**Mechanism.** A per-index option: store no positions; verify phrase candidates by re-tokenizing the row's
text from the host (heap tuple in Postgres, column chunk in an analytics engine), or from an optional
compressed forward index (term ids per row). Top-k needs rechecks only for the best-bounded candidates
(4.2); COUNT needs one per candidate.

**Expected gain.** Removes the largest part of a positional index (61% of Tantivy's Wikipedia index, 41%
on MS MARCO) for users who rarely run phrase queries, with exact answers. Precedent: Elasticsearch
`match_only_text`; ClickHouse's text index today; Arroyuelo et al. for the top-200 case.

**Smallest experiment.** Measure recheck cost per row with our analyzer on real documents (expect
microseconds: 19 us per long GOV2 document in the literature for a VByte forward scan), then compute the
candidate count at which COUNT(phrase) exceeds 100 ms. That number is the whole decision.

**Extrapolation.** Recheck cost is per row and adds I/O in Postgres (heap and TOAST fetch). At 150M
documents any phrase with more than about 10^4 candidates is too slow to COUNT this way.

**Hostile reviewer.** "So phrases are slow." Yes; it is a size/speed switch, off by default.

**Novelty.** None (1/5).

### 4.7 Considered and rejected

- **Storing Roaringish entries** (`u64` or `u128` per (doc, position group)): 8-16 bytes where a position
  needs about 1 byte; 74 GB for 20 GB of text in the one published system; ClickHouse's own estimate is a
  2-3x larger index. Even the densest English term ("the", about 6-7% of tokens, about 4 occurrences per 64
  positions) is cheaper as offsets (about 5 bits each) than as a 64-bit bitmap. Keep the matching kernel
  (4.4, 4.5), not the format.
- **Suffix arrays / compressed suffix arrays / FM-index over words**: 35-43% of the text, or up to 98 GiB
  for GOV2 for the fast variant; counts *occurrences*, not rows, so COUNT(*) and BM25 need extra document
  listing structures; no incremental merge for an LSM; published comparisons favour positional or nextword
  indexes for ranked phrases.
- **Wavelet tree over the token sequence**: at least H0 (about 11 bits per token) and 20-plus rank steps per
  access; useless for BM25 over documents; Arroyuelo et al. found it competitive only at high space.
- **Per-document or per-block Bloom / fuse filters of bigrams**: about 8-9 bits per distinct bigram for a
  1/256 false-positive rate, i.e. the price of exact positions for an inexact answer.
- **Successor lists** (for every occurrence store the id of the next token; this is an order-1 context
  transform of the document and determines the text): answers 2-word phrases from one posting list, but a
  token id costs 13-22 bits against 8-10 for a position unless it is entropy-coded per term.
- **A shared "stopword stream"** (a small code per token position naming which dense term, if any, sits
  there; bit-sliced it yields any dense term's occurrence bitmap in a handful of word operations): 3.3-6
  bits per corpus token, against about 2.4 bits per corpus token for the same terms' positions as lists.
  Faster, not smaller; pair terms cover its main use.

### 4.8 Novel versus already done

| piece | status | closest prior art |
|---|---|---|
| bigram terms for frequent pairs | done | Bahle/Williams/Zobel 2002-04; CommonGrams; ES `index_phrases`; Menezes 2025 |
| pair-term scores identical to positional phrase scores, block-max on the pair term | small twist | ES scores the shingle with its own statistics |
| phrase bound from min tf; skip position work below threshold | done | Lucene (LUCENE-8249, 2018), Tantivy fork, SereneDB |
| visiting phrase candidate blocks in descending bound order | new combination | BMP (2024) for disjunctions |
| Elias-Fano positions, (dl, tf)-adaptive parameters, fixed-width direct access | done | Vigna 2013; Yan/Ding/Suel 2009; PFBC 2012 |
| shift-AND phrase matching on position bitmaps | done | Turnbull 2024; Menezes 2025; ClickHouse RFC 2026 |
| 64-position bitmap windows as the stored format | done (and too big) | ClickHouse RFC 2026 |
| low-bits-first residue prefilter with cold high bits | not found | - |
| Wu-Manber registers / Parabix markers / antichain start-end streams over token bitmaps | not found | ingredients published separately |
| verify from text instead of positions | done | Arroyuelo 2012; ES `match_only_text` |

---

## 5. Open questions

1. How does TIN store positions and execute phrases? Nothing public. Its phrase MB/query (28-37) suggests
   positions are read at volume; whether it has any bigram shortcut is unknown.
2. What does the real distribution of TIN-style sampled phrases look like on Stack Exchange: what fraction
   is all-dense at K = 32 / 64, and what are their match rates among candidates? Needs the uncapped
   workload generator (4.1b).
3. Which single-posting layout wins in bytes *and* access cost (4.3 options i-iii)? The 6-byte single is
   already our size problem; adding 1-2 bytes of position to each makes it worse unless the base postings
   are recompressed first. This idea is coupled to the index-size workstream.
4. Is the residue prefilter still a win once the base postings and tf bytes are compressed (it wants the
   low bits byte-addressable next to tf)?
5. Frequency semantics for slop, gaps and intervals: Tantivy's (count, known inexact), Lucene's (minimal
   intervals; distance-weighted sloppy freq), or TIN's (unknown)? "Exact" must be defined in the oracle
   before anyone benchmarks.
6. Position increments: multi-valued fields (gap of 100 in Elasticsearch), synonyms at the same position,
   removed stopwords. The bitmap engine handles equal positions by OR; the codec must allow gaps.
7. Books and other 100K-token documents: positions were 85% of HathiTrust's index. Is the window
   restriction in 4.5 enough, and do the fixed-width codes degrade gracefully?
8. Is the claimed novelty of 4.4 and 4.5 real? Two searches found nothing; a hostile reviewer will look
   harder (patents, older IR theses on signature files).
9. Per-segment dense sets under an LSM: how much pair coverage is lost in small fresh segments, and does it
   matter (they are small)?

---

## 6. Sources

Local (read-only)
- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`, `analyzer.rs`, `query.rs` (kernel)
- `/Volumes/ExternalData/repos/_ext/tantivy/src/positions/{mod,reader,serializer}.rs`,
  `src/postings/{skip,segment_postings}.rs`, `src/query/phrase_query/{phrase_scorer,phrase_weight}.rs`,
  `src/query/bm25.rs`, `src/query/intersection.rs` (ParadeDB fork, 0.27.0)
- `/Volumes/ExternalData/repos/_ext/paradedb/pg_search/src/api/operator/slop.rs`
- `/Volumes/ExternalData/repos/_ext/pisa` (grep only)
- `/Volumes/ExternalData/repos/open-search-bench/indexes/*/tantivy/*` (file sizes),
  `data/*-prepare.log`, `data/*/queries.jsonl`, `results/*.jsonl`
- `bench/queries.py`, `bench/oracle.py`, `bench/run.py` in this worktree

Engines and vendors
- https://planetscale.com/blog/introducing-tin
- https://planetscale.com/blog/tin-v106
- https://planetscale.com/docs/postgres/search/tinql
- https://planetscale.com/docs/postgres/search/reference/functions
- https://www.paradedb.com/blog/opening-a-closed-tin
- https://lucene.apache.org/core/10_3_1/core/org/apache/lucene/codecs/lucene103/Lucene103PostingsFormat.html
- https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/ExactPhraseMatcher.java
- https://issues-test.apache.org/jira/secure/attachment/12922661/LUCENE-8249.patch
- https://github.com/apache/lucene/pull/15861 , https://github.com/apache/lucene/pull/14032
- https://benchmarks.mikemccandless.com/2025.08.25.18.04.16.html
- https://lucene.apache.org/core/10_3_0/queries/org/apache/lucene/queries/intervals/Intervals.html
- https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/index-phrases
- https://www.elastic.co/docs/deploy-manage/production-guidance/optimize-performance/search-speed
- https://spinscale.de/posts/2021-04-14-using-the-common-grams-filter-for-faster-queries.html
- https://serenedb.com/blog/phrases-gaps-intervals-slop
- https://github.com/ClickHouse/ClickHouse/issues/101473
- https://old.www.hathitrust.org/blogs/large-scale-search/slow-queries-and-common-words-part-1.html
- https://old.www.hathitrust.org/blogs/large-scale-search/slow-queries-and-common-words-part-2.html
- https://old.www.hathitrust.org/comment/reply/159.html

Roaringish and SIMD
- https://softwaredoug.com/blog/2024/01/21/search-array-phrase-algorithm
- https://softwaredoug.com/blog/2024/03/24/searcharray-spans
- https://gab-menezes.github.io/2025/01/13/using-the-most-unhinged-avx-512-instruction-to-make-the-fastest-phrase-search-algo.html
- https://github.com/gab-menezes/simdphrase , https://docs.rs/crate/simdphrase/latest/source/src/roaringish/intersect/gallop_first.rs
- https://arxiv.org/abs/2112.06342 (VP2INTERSECT emulation)
- https://cdrdv2-public.intel.com/812218/architecture-instruction-set-extensions-programming-reference.pdf
- https://en.wikipedia.org/wiki/AVX-512 , https://x86-64.net/isa/avx512-vp2intersect/
- https://www2.cs.sfu.ca/~ashriram/papers/2014_PACT_GREP.pdf (Parabix / MatchStar)

Papers
- Bahle, Williams, Zobel. Efficient phrase querying with an auxiliary index. SIGIR 2002. https://dl.acm.org/doi/10.1145/564376.564415
- Williams, Zobel, Bahle. Fast phrase querying with combined indexes. TOIS 22(4), 2004. http://dl.acm.org/doi/10.1145/1028099.1028102
- Yan, Ding, Suel. Compressing term positions in web indexes. SIGIR 2009. https://research.engineering.nyu.edu/~suel/papers/position.pdf
- Transier, Sanders. Engineering basic algorithms of an in-memory text search engine. TOIS 29(1), 2010. https://dl.acm.org/doi/10.1145/1877766.1877768
- Fontoura et al. Efficiently encoding term co-occurrences in inverted indexes. CIKM 2011. https://fontoura.org/papers/cikm2011-bitmaps.pdf
- Arroyuelo, Gonzalez, Marin, Oyarzun, Suel. To index or not to index. SIGIR 2012. https://users.dcc.uchile.cl/~darroyue/papers/sigir2012.pdf
- Akritidis, Bozanis. Positional data organization and compression in web inverted indexes. DEXA 2012. https://people.iee.ihu.gr/~lakritidis/downloads/papers/DEXA_2012_ab.pdf
- Farina, Brisaboa, Navarro, Claude, Places, Rodriguez. Word-based self-indexes for natural language text. TOIS 30(1), 2012. https://users.dcc.uchile.cl/~gnavarro/ps/tois11.pdf
- Vigna. Quasi-succinct indices. WSDM 2013. https://arxiv.org/abs/1206.4300
- Huston, Culpepper, Croft. Indexing word sequences for ranked retrieval. TOIS 2014. https://doi.org/10.1145/2559168
- Petri, Moffat. On the cost of phrase-based ranking. SIGIR 2015. https://doi.org/10.1145/2766462.2767769
- Boldi, Vigna. Efficient optimally lazy algorithms for minimal-interval semantics. TCS 648, 2016. https://arxiv.org/abs/0710.1525
- Prochazka, Holub. Positional inverted self-index. DCC 2016. https://doi.org/10.1109/dcc.2016.97
- Goodwin et al. BitFunnel: revisiting signatures for search. SIGIR 2017. https://dl.acm.org/doi/pdf/10.1145/3077136.3080789
- Moffat, Mackenzie. Efficient immediate-access dynamic indexing. 2022. https://arxiv.org/abs/2211.06030
- Mallia, Suel, Tonellotto. Faster learned sparse retrieval with block-max pruning. SIGIR 2024. https://arxiv.org/abs/2405.01117

---

## Appendix A. How the sample statistics were produced

A throwaway script (reproduced verbatim in Appendix B; the working copy lived in the session scratchpad
and will not survive a reboot) read the first N rows of each parquet row group of
`data/<corpus>/corpus.parquet` through a memory map (4,000 x 5 row groups for Wikipedia, 10,000 x 5 for
MS MARCO, the first 40,000 rows for cooking.stackexchange), split the already-normalized text on spaces,
and computed per document, with L = number of tokens and tf the count of each distinct term:

- A = L x ceil(log2 L)
- B = sum over distinct terms of log2 C(L, tf)
- C = log2(L!) - sum over distinct terms of log2(tf!)
- postings = number of distinct terms; tf = 1 share; H0 from collection frequencies of the sample
- for each K: the top-K terms by sample collection frequency; the number of adjacent pairs with both tokens
  in the top K; the number of distinct such pairs per document (= pair postings); the number of positions
  starting an all-top-K trigram; pairs present in at least 1% of sampled documents

Limits: these are samples of the first rows of each row group, not random samples; the Wikipedia sample's
mean length (330) is above the corpus mean (287); vocabulary-size numbers (distinct pairs) do not
extrapolate, per-token ratios do. Tantivy bits per occurrence divide exact file sizes by token counts that
the prepare logs round to the nearest token per document.

## Appendix B. The sampling script (verbatim, so the numbers can be reproduced)

Run as `.venv/bin/python -I posstats.py data/<corpus>/corpus.parquet <rows per row group>` from the main
checkout. It reads a few thousand rows per row group and finishes in seconds.

```python
"""Light sample statistics for positional-index design (read-only; a few seconds per corpus).

Usage: posstats.py <corpus.parquet> <docs_per_row_group>
Text is already normalized to single-space-separated [a-z0-9] tokens.
"""
import math
import sys
from collections import Counter

import pyarrow.parquet as pq

path, per_rg = sys.argv[1], int(sys.argv[2])
f = pq.ParquetFile(path, memory_map=True)
docs = []
for rg in range(f.metadata.num_row_groups):
    got = 0
    for batch in f.iter_batches(batch_size=500, row_groups=[rg], columns=["body"]):
        for s in batch.column(0).to_pylist():
            docs.append(s.split())
        got += batch.num_rows
        if got >= per_rg:
            break

n_docs = len(docs)
lens = [len(d) for d in docs]
tokens = sum(lens)
print(f"sample: {n_docs} docs, {tokens} tokens, mean len {tokens / n_docs:.1f}, "
      f"token-weighted mean len {sum(l * l for l in lens) / tokens:.0f}")
sl = sorted(lens)
print("len quantiles p10/p50/p90/p99/max:", [sl[int(n_docs * q)] for q in (0.1, 0.5, 0.9, 0.99)], sl[-1])
print(f"docs <=64 tokens: {sum(l <= 64 for l in lens) / n_docs:.3f} of docs, "
      f"{sum(l for l in lens if l <= 64) / tokens:.3f} of tokens; "
      f"<=256: {sum(l for l in lens if l <= 256) / tokens:.3f} of tokens; "
      f"<=4096: {sum(l for l in lens if l <= 4096) / tokens:.3f} of tokens")

cf = Counter()  # collection frequency
df = Counter()
postings = 0
tf1 = 0
fixed_bits = 0.0     # ceil(log2 L) per occurrence
comb_bits = 0.0      # log2 C(L, tf) per (term, doc): best an independent per-term code can do
perm_bits = 0.0      # log2(L! / prod tf!): bound given the bag of words
cold_bits = 0.0      # bits above the low 6
lg = math.lgamma
LN2 = math.log(2)
for d in docs:
    L = len(d)
    if L == 0:
        continue
    c = Counter(d)
    cf.update(c)
    df.update(c.keys())
    postings += len(c)
    w = max(1, math.ceil(math.log2(L))) if L > 1 else 1
    fixed_bits += L * w
    cold_bits += L * max(0, w - 6)
    p = lg(L + 1)
    for t, k in c.items():
        if k == 1:
            tf1 += 1
        comb_bits += (lg(L + 1) - lg(k + 1) - lg(L - k + 1)) / LN2
        p -= lg(k + 1)
    perm_bits += p / LN2
print(f"postings (term,doc): {postings}, per token {postings / tokens:.3f}; tf=1 share of postings {tf1 / postings:.3f}; "
      f"occurrences in tf=1 postings {tf1 / tokens:.3f}")
print(f"bits/occurrence: fixed ceil(log2 L) {fixed_bits / tokens:.2f} | per-(term,doc) combinatorial log2 C(L,tf) "
      f"{comb_bits / tokens:.2f} | permutation bound log2(L!/prod tf!) {perm_bits / tokens:.2f} | "
      f"cold bits above low-6 {cold_bits / tokens:.2f}")
h0 = -sum(v / tokens * math.log2(v / tokens) for v in cf.values())
print(f"zero-order word entropy H0 (sample): {h0:.2f} bits/token; distinct terms in sample {len(cf)}")

ranked = [t for t, _ in cf.most_common()]
for thr in (0.10, 0.05, 0.02):
    dense = [t for t in ranked[:5000] if df[t] >= thr * n_docs]
    share = sum(cf[t] for t in dense) / tokens
    print(f"terms with df >= {thr:.0%} of docs: {len(dense)}; they are {share:.3f} of tokens")

for K in (16, 32, 64, 128, 256, 1024):
    top = set(ranked[:K])
    share = sum(cf[t] for t in ranked[:K]) / tokens
    pair_occ = 0
    pair_postings = 0
    any_pair_occ = 0   # CommonGrams: at least one side common
    tri_occ = 0
    pairs = Counter()
    for d in docs:
        seen = set()
        prev_c = False
        prev2_c = False
        for i in range(len(d) - 1):
            a, b = d[i] in top, d[i + 1] in top
            if a or b:
                any_pair_occ += 1
            if a and b:
                pair_occ += 1
                seen.add((d[i], d[i + 1]))
                if prev_c:
                    tri_occ += 1
            prev_c = a
        pair_postings += len(seen)
        pairs.update(seen)
    big = sum(1 for v in pairs.values() if v >= 0.01 * n_docs)
    top5 = ", ".join(f"{a} {b}:{v / n_docs:.2f}" for (a, b), v in pairs.most_common(5))
    print(f"K={K}: top-K are {share:.3f} of tokens; both-common adjacent pairs {pair_occ / tokens:.3f} of positions, "
          f"(pair,doc) postings {pair_postings / tokens:.3f} per token ({pair_postings / n_docs:.1f}/doc), "
          f"distinct pairs seen {len(pairs)}, pairs with df>=1% {big}; any-side-common pairs {any_pair_occ / tokens:.3f}; "
          f"all-common trigrams {tri_occ / tokens:.3f}; top pairs df: {top5}")
```
