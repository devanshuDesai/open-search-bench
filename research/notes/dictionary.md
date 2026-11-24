# Term dictionary; fuzzy, prefix, wildcard and regex matching

Research notes for the bitbm25 kernel. Date: 2026-11-20. Scope: the lexicon (term dictionary), exact
lookups, and term-expansion queries (prefix, range, wildcard, fuzzy, regex), including how expansions
should execute on 64-row bitmap blocks and how they should be scored and capped.

Confidence tags: **[V]** verified (I read the primary source or the code, or measured it here),
**[L]** likely (secondary source or strong inference), **[U]** unverified (my estimate; needs the
experiment). Nothing was built or benchmarked; the only measurements are two read-only scans of the
oracle's `df` tables (appendix A).

---

## 1. Summary

1. **The lexicon is not why the index is big, but it is the wrong shape for everything else.** Measured
   on our Wikipedia corpus: 3,964,575 terms, 8.52 bytes average, 40.5 bytes per term in the current
   layout (four `usize` arrays + bytes) = 160.6 MB = 5.2% of the 3.1 GB index. Front coding with 32
   terms per block needs 2.74 bytes of suffix per term (measured). A realistic target is about 8
   bytes per term including posting metadata, a 5x reduction, worth about 4% of the Wikipedia index
   and 2% of MS MARCO. The real gains are elsewhere: one page touched per cold lookup instead of
   about 26, sequential expansion scans, and small per-term cost in small LSM segments.
2. **Recommended structure: a two-level, block front-coded lexicon with a byte vector of LCPs per
   block ("LCP-block lexicon")**, a small in-memory top index over 8-byte block-head prefixes
   (Eytzinger or S+-tree layout), per-block delta-coded posting metadata, and postings of rare terms
   (df <= 4..6, which is 78-83% of our terms) stored inline in the dictionary block. Not an FST, not a
   succinct trie, not a hash. ClickHouse (GA March 2026), Quickwit/ParadeDB (SSTable dictionary) and
   Lucene 10.3 (trie instead of FST for the terms index) all moved in this direction; Ferragina et
   al. show the two-level scheme matches sophisticated tries at 3.5 billion strings.
3. **Sorted terms + LCP array = an implicit trie.** A depth-first automaton intersection (Levenshtein
   NFA, wildcard/regex DFA) becomes a forward scan that reuses automaton state up to the LCP and
   skips dead subtrees with a "next smaller value" search on the LCP bytes (SIMD inside a block,
   one summary byte per block across blocks). This gives FST-like pruning without an FST. ParadeDB
   today prunes only at 4 KB block granularity and re-runs the automaton on every matched key.
4. **An expansion should execute as one virtual "class term"**: OR the matched terms' block bitmaps
   (cost O(1) per block entry, no heap merge), score it as a single BM25 term whose tf is the
   (weighted) sum of member tfs and whose df is the exact popcount of the union, with block bound
   min(cap, sum of member bounds). The bound is safe because BM25's tf saturation is concave
   (subadditive). Matching is exact and uncapped by default, so COUNT(*) is right; caps
   (`max_expansions`) are opt-in compatibility. Lucene blends df = max df and caps at 50; ParadeDB
   and Tantivy return constant scores.
5. **Feature parity needed** (TIN, ParadeDB, Lucene/ES): prefix, `*`/`?` wildcards anywhere
   including leading, term ranges, fuzzy with edit distance 0-2, a locked prefix length (TIN locks 1
   char by default), transposition cost 1 or 2, full-term regex. All of it reduces to "a set of term
   ids from the dictionary" plus the class-term executor.
6. **What to reject**: FST as the dictionary (6.3 B/term on 3.5M words, random access, hard to
   merge), MARISA-style succinct tries (3.2 B/key but 1.3 us per lookup), SymSpell (hundreds of
   bytes per term), BK-trees (17-61% of the vocabulary compared), MPHF as the primary index (no order,
   no prefix), a full k-gram inverted index over terms by default (larger than the dictionary).

---

## 2. Findings

### 2.1 Our lexicon today (code + measurement)

- Layout **[V]** (`/Volumes/ExternalData/repos/bitbm25/src/lib.rs` lines 238-262): `lex_bytes: Arr<u8>`,
  `lex_off: Arr<usize>`, and three posting-offset arrays `s_start`, `m_start`, `mt_start: Arr<usize>`,
  all indexed by term id (= rank). That is four 8-byte arrays, 32 bytes per term, plus the term bytes.
  (The brief says three `usize` arrays; the code has four.)
- Lookup **[V]** (`lib.rs` lines 285-296): plain binary search over `lex_off`/`lex_bytes`, about 22
  iterations at 3.96M terms, each touching `lex_off[mid..=mid+1]` and `lex_bytes`. `prepare()`
  (line 897) performs one lookup per (query term, segment).
- Measured on the oracle `df` tables **[V]** (appendix A):

| | Wikipedia (ParadeDB corpus) | MS MARCO 5M |
|---|---|---|
| docs | 4,640,493 | 5,000,000 |
| distinct terms | 3,964,575 | 1,261,348 |
| postings (term, doc) | 586,083,525 | 200,909,722 |
| term bytes, average length | 33.76 MB, 8.52 | 10.51 MB, 8.33 |
| average LCP with previous sorted term | 5.96 | 5.50 |
| current lexicon cost | 40.5 B/term = 160.6 MB (5.2% of 3.1 GB) | 40.3 B/term = 50.9 MB (2.3% of 2.2 GB) |
| front-coded suffix bytes/term, 16 / 32 / 64 / 256 per block | 2.93 / 2.74 / 2.65 / 2.58 | 3.18 / 3.01 / 2.92 / 2.86 |
| ... plus a 1-byte (keep, add) nibble header | 3.93 / 3.75 / 3.65 / 3.58 | 4.19 / 4.01 / 3.93 / 3.86 |
| ... plus 2 bytes (LCP byte + suffix-end byte, SoA) | 4.93 / 4.74 / 4.65 / 4.58 | 5.18 / 5.01 / 4.92 / 4.86 |
| terms with df = 1 | 53.6% | 53.2% |
| df <= 2 / <= 4 / <= 6 / <= 12 / <= 100 | 67.5 / 78.1 / 82.8 / 88.8 / 97.0% | 67.7 / 78.3 / 82.7 / 88.4 / 96.2% |
| terms under a 1-char prefix: median / max | 146,477 / 384,129 | 31,155 / 132,559 |
| terms under a 2-char prefix: median / p99 / max | 798 / 59,660 / 105,113 | 123 / 11,709 / 24,843 |
| terms under a 3-char prefix: distinct, median / p99 / max | 17,102; 20 / 3,848 / 22,444 | 32,223; 4 / 762 / 7,303 |
| postings under a 1-char prefix: median / max (share of all) | 23.4M (4.0%) / 55.1M (9.4%, `s`) | 3.4M (1.7%) / 22.1M (11.0%, `a`) |
| postings under a 2-char prefix: median / p90 / p99 / max | 15.9K / 3.4M / 9.7M (1.65%) / 19.6M (3.3%) | 1.1K / 306K / 2.6M (1.3%) / 10.4M (5.2%) |
| postings under a 3-char prefix: median / p90 / p99 / max | 136 / 14.1K / 812K (0.14%) / 9.3M (1.6%) | 10 / 760 / 131K / 6.4M (3.2%) |
| postings under a 4-char prefix: median / p90 / p99 / max | 5 / 336 / 35.3K / 2.95M (0.5%) | 3 / 78 / 12.5K / 1.56M (0.8%) |

  Derived **[V, arithmetic on the histogram]**: terms with df <= 6 hold at most 6.0M of the 586M
  Wikipedia postings (1.0%), so inlining them moves little data but removes one random access for 83%
  of terms.
- Not measured **[U]**: lookup latency of the current binary search (expected 0.3-1 us warm from the
  binary-search numbers in 2.4), and the size of delta-coded posting metadata (estimated 2.6 B/term).

### 2.2 How the competitors define and execute expansions

**PlanetScale TIN** (closed source; docs only) **[V]**
- TINQL terms: `*`/`?` wildcards anywhere including leading (`appl*`, `p?ach`, `*house`); `term~N`
  Levenshtein fuzzy with the **first character locked** and adjacent swaps costing **two** edits
  ("start at `~2`"); `term~P:N` with an explicit locked prefix length (`apple~0:2` unlocks the first
  character); inclusive term-dictionary ranges `A TO B`, `* TO B`; `MATCHES regex` is a full-term
  regex and is not case/accent folded; boosts `^N`. Fuzzy needs exactly one token.
  https://planetscale.com/docs/postgres/search/tinql
- With a stemmer, "wildcard, fuzzy, and range literals stay unstemmed and search stored stems".
  https://planetscale.com/docs/postgres/search/reference/indexes
- Scoring: `tin.score` drops terms with df >= `dense_ratio` x N (default 0.10) from the BM25 sum;
  `tin.full_score` scores all. No documented rule for how wildcard/fuzzy/regex expansions are scored
  and no documented cap on the number of expanded terms (TINQL, Settings, Limitations and Operations
  pages checked). https://planetscale.com/docs/postgres/search/scoring ,
  https://planetscale.com/docs/postgres/search/reference/settings
- Nothing public about the dictionary structure. The launch post says only that "terms that appear
  only once are not stored as bitmaps at all". https://planetscale.com/blog/introducing-tin
- Usage pattern they advertise: search-as-you-type with the last word as a wildcard
  (`planetscale datab*`); `to b` counted 1,054,718 results and ranked the top 30 in 11 ms on Hacker
  News; fuzzy applied to the rarest term when results are few.
  https://planetscale.com/blog/searching-hn-with-tin
- One segment per core at build by default, plus mutable segments for writes, so a term is looked up
  in many segment dictionaries. https://planetscale.com/docs/postgres/search/operations

**ParadeDB pg_search** (Tantivy fork; local source at
`/Volumes/ExternalData/repos/_ext/paradedb` rev 383176d and `/Volumes/ExternalData/repos/_ext/tantivy`
rev bac3b26, both 2026-11-17)
- API **[V]**: `::pdb.fuzzy(distance, prefix, transposition_cost_one)`, maximum distance 2,
  transposition costs 2 by default, optional fuzzy-prefix mode; `pdb.regex` (Rust regex syntax minus
  lazy quantifiers and word boundaries, token level); `pdb.phrase_prefix(max_expansions default 50,
  lexicographic)`, `pdb.regex_phrase(max_expansions default 16384, error if exceeded)`,
  `pdb.prox_regex(max_expansions default 50)`.
  https://www.paradedb.com/docs/reference/full-text/fuzzy ,
  https://www.paradedb.com/docs/reference/full-text/regex ,
  https://www.paradedb.com/docs/reference/full-text/phrase-prefix ,
  https://www.paradedb.com/docs/reference/full-text/regex-phrase
- Fuzzy expansions are **uncapped** today; PR #7467 (opened 2026-11-14, draft) proposes a default of 50
  **per segment** and notes "each matching term opens a posting list, so a short or common fuzzy token
  can expand to thousands of terms and use a lot of memory". **[V]**
  https://github.com/paradedb/paradedb/pull/7467
- Dictionary **[V]**: ParadeDB builds Tantivy with the `quickwit` feature, i.e. the **SSTable**
  dictionary, not the FST (`paradedb/Cargo.toml` lines 92-100, comment "Enables the SSTable backend";
  `tantivy/src/termdict/mod.rs` lines 20-29). The SSTable is front-coded blocks of about 4,000 bytes
  of deltas (`sstable/src/delta.rs` `BLOCK_LEN = 4_000`; blocks over 2,048 bytes are zstd-compressed
  when that feature is on **[L]**), a 1-byte (keep, add) nibble header per key
  (`sstable/README.md`), and an FST that maps block boundary keys to block numbers.
- Automaton search on that dictionary **[V]**: block-level pruning only. `get_block_for_automaton`
  streams the **entire** block index and tests each block's (previous key, last key] range with
  `can_block_match_automaton` (`sstable/src/index/v3.rs` lines 139-180, with a TODO saying exactly
  this; `sstable/src/block_match_automaton.rs`). Inside a surviving block every key is processed:
  the state stack is truncated to the common prefix and all suffix bytes are fed to the automaton
  (`sstable/src/streamer.rs` lines 246-253); there is no skip when the state is dead.
  `StreamerWithState::advance` then **re-runs the automaton over the whole key** for each emitted
  term (`streamer.rs` lines 434-451). ParadeDB's docs describe this as "an FST that jumps straight to
  the matching terms"; the code is a block-pruned scan. Consequence **[L]**: a distance-2 fuzzy query
  without a locked prefix keeps most 4 KB blocks alive (block bounds share only 2-3 leading bytes),
  so it decodes most of the dictionary. Not timed here.
- Scoring **[V]** (`tantivy/src/query/automaton_weight.rs` lines 107-176): one `ConstScorer` per
  matched term with score `boost / (1 + distance)` for Levenshtein automata and `boost` for other
  automata, combined by `BufferedUnionScorer` with `SumCombiner`; when scoring is off, a bitmap
  union. No BM25. Upstream Tantivy is simpler still: all matching docs go into one `BitSet` and get
  the constant `boost`.
  https://raw.githubusercontent.com/quickwit-oss/tantivy/main/src/query/automaton_weight.rs
- Levenshtein DFA from the `levenshtein_automata` crate; construction alone costs 35.6 us (distance
  1) and 97.1 us (distance 2) for an 11-character word. **[V]**
  https://raw.githubusercontent.com/tantivy-search/levenshtein-automata/master/README.md

**Lucene / Elasticsearch** **[V]**
- `FuzzyQuery`: max edits 2 (`MAXIMUM_SUPPORTED_DISTANCE`), `defaultPrefixLength = 0`,
  `defaultMaxExpansions = 50`, `defaultTranspositions = true` (optimal string alignment); edit
  distance is in Unicode code points.
  https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/FuzzyQuery.java
- `FuzzyTermsEnum`: per-term boost `1 - ed / min(termLength, queryLength)`; the enum lowers the
  automaton from ed=2 to ed=1 once the top-terms queue is full of better terms.
  https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/FuzzyTermsEnum.java
- Rewrite for fuzzy: `TopTermsBlendedFreqScoringRewrite(50)`, a SHOULD-boolean of boosted term
  queries with "frequencies blended across the terms, otherwise the rarest term typically ranks
  highest"; `BlendedTermQuery` sets df = max df and ttf = sum ttf for all members.
  https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/MultiTermQuery.java ,
  https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/BlendedTermQuery.java
- Rewrite for prefix, wildcard, regexp and term range: `CONSTANT_SCORE_BLENDED_REWRITE`, constant
  score. Up to 16 terms become a boolean query; beyond that the 16 highest-df terms stay as posting
  iterators and all others are OR-ed into a doc-id set first (terms with df <= 512 go straight to the
  set). https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/search/MultiTermQuery.html ,
  https://github.com/jbellis/lucene/commit/27e50cbec4a55acdef50f9b59bbb70f8c4389d03 ,
  https://github.com/apache/lucene/issues/14313
- `WildcardQuery` javadoc: "a Wildcard term should not start with the wildcard `*`".
  https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/search/WildcardQuery.html
- Mechanism since Lucene 4.0: build the Levenshtein automaton once, intersect it with each
  segment's sorted term dictionary by "iteratively seeking to the next possible match"; about 30-40
  QPS on full Wikipedia in 2012.
  https://blog.mikemccandless.com/2011/03/lucenes-fuzzyquery-is-100-times-faster.html
- BlockTree terms dictionary: blocks of 25-48 entries under a shared prefix; since 10.3 the terms
  index is a specialised trie instead of an FST (.tip 14.2% smaller; about 1.2M primary-key lookups
  per second in the nightly benchmark). https://github.com/apache/lucene/pull/14333 ,
  https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/codecs/lucene103/blocktree/Lucene103BlockTreeTermsWriter.html
- `SingletonDocID`: when a term appears in one document, the doc id is written into the term
  dictionary instead of a pointer.
  https://lucene.apache.org/core/10_3_2/core/org/apache/lucene/codecs/lucene103/Lucene103PostingsFormat.html
- Lookup amplification across segments is a real cost: with about 400 segments, 256,000
  `seekExact` calls per second consumed 10-16.6% of write-thread CPU.
  https://github.com/apache/lucene/issues/15820
- Elasticsearch: fuzzy `max_expansions` 50, `prefix_length` 0, `transpositions` true; `match` with
  fuzziness rewrites with `top_terms_blended_freqs_50`; `index_prefixes` indexes edge n-grams with
  `min_chars` 2 and `max_chars` 5 into a hidden subfield; the `wildcard` field type uses a 3-gram
  index plus binary doc values verified by an automaton. `AUTO` fuzziness = 0 edits for lengths 0-2,
  1 for 3-5, 2 above **[L, secondary source]**.
  https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-fuzzy-query/ ,
  https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-match-query ,
  https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/index-prefixes ,
  https://www.elastic.co/blog/find-strings-within-strings-faster-with-the-new-elasticsearch-wildcard-field

**Meilisearch** **[V]**: one FST of all words intersected with a Levenshtein DFA (Damerau:
transposition = 1); 0 typos for words of 1-4 characters, 1 for 5-8, 2 for 9+; a typo on the first
character counts as two ("it permits to drastically reduce the search space"); typo count is a
ranking rule, not a score; a second FST and database of the most frequent prefixes is precomputed for
search-as-you-type.
https://www.meilisearch.com/docs/resources/internals/typo_tolerance ,
https://github.com/meilisearch/specifications/blob/main/text/0117-typo-tolerance-setting-api.md ,
https://www.meilisearch.com/blog/how-full-text-search-engines-work

**ClickHouse text index** (GA March 2026) **[V]**: the dictionary was an FST and was replaced because
"FSTs rely on many small random reads"; now sorted tokens in front-coded blocks of 512 with a sparse
in-memory index of block-first tokens; posting lists of <= 6 row ids are embedded in the dictionary
entry, 7-12 are varints, more are Roaring bitmaps. On corpora with 21.79 billion (logs) and 25.51
billion (FineWeb) distinct tokens, 94.5% and 90.2% of tokens occur in <= 6 rows and the median
cardinality is 2 and 1. Tokenizers include `ngrams(N)` and `sparseGrams`.
https://clickhouse.com/blog/clickhouse-full-text-search-object-storage ,
https://clickhouse.com/blog/clickhouse-full-text-search

### 2.3 Dictionary structures: memory per term and lookup latency

| structure | data | terms | bytes/term | exact lookup | source, tag |
|---|---|---|---|---|---|
| bitbm25 today | Wikipedia terms | 3.96M | 40.5 | 22-step binary search, not timed | code + appendix A [V] |
| front coding, 32/block, strings only | Wikipedia terms | 3.96M | 2.74 suffix (3.75 with nibble header) | - | appendix A [V] |
| front coding, 32/block, strings only | MS MARCO terms | 1.26M | 3.01 suffix (4.01) | - | appendix A [V] |
| front coding, bucket 16, uncompressed heads | AOL query terms | 3.8M | 9.22 (raw 15.58) | Locate 0.41 us, Extract 0.10 us, LocatePrefix 0.18-0.62 us | Pibiri & Venturini, arXiv 2005.06213 [V] |
| `fst` crate (set, no values) | Project Gutenberg words | 3.5M | 6.3 (22 MB) | - | burntsushi.net/transducers [V] |
| `fst` crate (set) | Wikipedia titles | 16M | 9.8 (157 MB from 384 MB) | CLI fuzzy distance 2: 94 ms, regex prefix: 23 ms (process wall time, 2015) | same [V] |
| MARISA (nested LOUDS Patricia) | "distinct" English words | 28.77M | 3.17 (87 MiB) | 1,311 ns | kampersanda.github.io/xcdat [V] |
| SuRF FST (LOUDS-DS) | same | 28.77M | 5.87 (161 MiB) | 1,201 ns | same [V] |
| xcdat<15> (compressed double array) | same | 28.77M | 7.5 (206 MiB) | 451 ns | same [V] |
| darts-clone | same | 28.77M | 14.9 (409 MiB) | 198 ns | same [V] |
| MARISA / PDT / SuRF FST | Wikipedia titles | 14.13M | 5.1 / 6.6 / 8.5 | 1,818 / 1,456 / 2,309 ns | same [V] |
| LOUDS-Sparse trie | - | - | 10 bits per trie node; SuRF-Base 10-14 bits/key as a truncated filter | - | SuRF, SIGMOD 2018 / CACM 2021 [V] |
| rear-coded 4-32 KiB blocks + succinct Patricia trie | URLs | 3.5B | 23 on disk (82 GB from 273 GB) + 23-195 MB RAM | at most 2 I/Os | Ferragina, Rotundo, Vinciguerra [V] |
| Lucene BlockTree + trie index | - | - | not stated | about 1.2M PK lookups/s | Lucene PR 14333 [V] |
| SymSpell v7, prefix 7 | English | 500K | about 900 at distance 3 (436 MiB resident) | all matches at distance 2: 407 us; best match: 12.6 us | seekstorm.com 2026-10 [V] |

Notes.
- TREC GOV2 has 32.2M distinct terms over a 36-symbol alphabet with average distinguishing-prefix
  length 7.8 and average LCP 6.5 (CoCo-trie paper, Table 2) **[V]**. It is the natural scale-up
  lexicon for our experiment: same alphabet as our normalised corpora.
  https://www.boffa.top/files/IS.pdf
- Ferragina et al. conclusions **[V]**: (i) simple rear coding is competitive with Zstd block-wise
  and 67-80x faster to compress, which matters for LSM rebuilds; (ii) "sophisticated string
  dictionaries like FST, PDT, and CoCo-trie ... do not provide substantial space-time performance
  advantage" as the in-memory level over a succinct Patricia trie; (iii) array-of-heads indexes cost
  2.3-5x more RAM than the Patricia trie but need exactly one I/O.
  https://www.iris.santannapisa.it/retrieve/edebb23f-7d04-4229-ac6f-65f9c7a0b8fc/Two-level%20massive%20string%20dictionaries.pdf
- Tantivy's own README on its SSTable: "The benefit compared to the fst crate is locality. Searching
  a key in the fst crate requires downloading the entire dictionary"; "the front compression is
  leveraged to optimize the intersection with an automaton" **[V]**
  (`/Volumes/ExternalData/repos/_ext/tantivy/sstable/README.md`).
- A third-party library benchmark (author-run, treat with care) reports a 256-per-block
  front-coded dictionary at 2.62 B/key and 292 ns per lookup against MARISA at 2.98 B/key and 439 ns
  on 479,823 English words **[L]**. https://ilgrad.github.io/lexindex/benchmarks/

### 2.4 Exact-lookup accelerators

- Static search trees **[V]**: on 1 GB of sorted u32, binary search 1,150 ns/query, Eytzinger about
  200 ns, S+-tree (16 keys per cache line) 115 ns unbatched, 45 ns with batching, 27-30 ns with
  prefetch and interleaving; the overhead of the tree levels is 6.25%.
  https://curiouscoding.nl/posts/static-search-tree/
- Minimal perfect hashing **[V]**: PHOBIC on 100M string keys: 3.18 bits/key at 40 ns/query, 2.11 bits
  at 57 ns, 1.85 bits at 52 ns; PTHash 3.19 bits at 35 ns; ShockHash-RS 1.52 bits at 160 ns. An MPHF
  gives no order, no prefix ranges and still needs the key bytes to reject non-members.
  https://dl.acm.org/doi/10.1145/3849725
- Negative-lookup filters **[V]**: binary fuse filter with 8-bit fingerprints: 9.0 bits/key, 0.39%
  false positives; 4-wise 8.6 bits; xor filter 9.84 bits. About 3.5 ns per query at 10M keys and 17 ns
  at 100M on an Apple M2 (blocked Bloom 3.8 / 11 ns at 12.8 bits and 0.6% FPR).
  https://dl.acm.org/doi/full/10.1145/3510449 ,
  https://speakerdeck.com/lemire/binary-fuse-filters-fast-and-tiny-immutable-filters

### 2.5 Fuzzy matching: algorithms and numbers

- Schulz & Mihov 2002 (IJDAR 5(1):67-85): parametric Levenshtein DFA built in time linear in the
  word length; Lucene and Tantivy use table-driven versions for distance 1 and 2 **[V via
  secondary descriptions]**. https://fulmicoton.com/posts/levenshtein/
- Mihov & Schulz 2004, "Fast approximate search in large dictionaries" **[V; I read the
  introduction, section 5.2 and section 6 tables, not the whole paper]**. Basic method = parallel
  traversal of the dictionary automaton and a universal Levenshtein automaton. On a 1.6 GHz Pentium
  IV, German lexicon of 3,871,605 words: 0.17-0.26 ms at distance 1, 3.2-4.3 ms at distance 2,
  19-24 ms at distance 3; about 0.1 us per state visit. With a second **reversed** dictionary (split
  the pattern in two halves; one half has at most half the errors, so the search can start with an
  exact or low-error walk from one end): 7-10 us at distance 1 (17-38x), 175-221 us at distance 2
  (18-20x), 0.39-0.67 ms at distance 3 (33-49x). On a 956K-word Bulgarian lexicon the gains are
  1.1-7.7x at distance 2. Their diagnosis: "most of the search time is spent visiting paths of this
  initial wall" of prefixes of length 3-5. https://aclanthology.org/J04-4003.pdf
- Bit-parallel edit distance (Hyyro 2003 OSA variant) costs 14-17 ns per word pair in Rust **[V]**,
  so a brute-force scan of 4M terms is about 60 ms and of 100M terms 1.5 s on one core: a baseline,
  not a design. https://seekstorm.com/blog/symspell_rs-3x-faster-lookup-40-less-memory-11x-faster-levenshtein/
- SymSpell (symmetric deletes) **[V]**: 500K-word dictionary, prefix 7: 16 us (distance 1) and 407 us
  (distance 2) to enumerate all matches; resident memory 436 MiB at distance 3. BK-trees compute the
  distance for 17-61% of the vocabulary. Not viable at 4M-100M terms per segment.
  https://seekstorm.com/blog/symspell-vs-bk-tree/
- Bast & Celikik, TOIS 2013 **[V]**: for fuzzy full-text search the expensive part is not finding the
  similar words but computing the union of their posting lists: a multi-way merge costs
  c2 x |L| x log|Q| where |Q| is "in the order of hundreds for fuzzy word matching and in the order
  of thousands for fuzzy prefix matching" and the union is up to 10x larger than the original list.
  Their answer is a precomputed index of fuzzy word/prefix clusters (up to 7x faster in memory, 4x on
  disk). https://ad-publications.cs.uni-freiburg.de/TOIS_fuzzy_BC_2013.pdf

### 2.6 Wildcard, substring and regex acceleration

- N-gram index over the **lexicon** is 1993 prior art **[V]**: Zobel, Moffat, Sacks-Davis index the
  n-grams of the dictionary words with compressed postings, stop merging once the candidate set is
  below 1-2% of the lexicon and verify directly, and index **blocks** of adjacent words instead of
  words; "orders of magnitude faster than brute force search" and smaller than permuted lexicons or
  tries. https://www.vldb.org/conf/1993/P290.PDF
- Regex to n-gram query **[V]**: Russ Cox's rules derive an AND/OR trigram query from a regex
  (prefix, suffix, exact and match sets); candidates are then verified.
  https://swtch.com/~rsc/regexp/regexp4.html
- pg_trgm **[V]**: GIN and GiST trigram indexes support `LIKE`, `ILIKE`, `~`, `~*`; the GiST class
  approximates a trigram set by a bitmap signature of 12 bytes by default.
  https://www.postgresql.org/docs/current/pgtrgm.html
- Sparse n-grams **[V]**: GitHub Blackbird selects variable-length grams whose border bigram weights
  exceed all inner weights; queries need only the covering grams. SereneDB measures 1.7 grams per
  character at index time (1.8x the postings of trigrams) and 4.3x fewer postings read at query
  time. Blackbird: p99 about 100 ms per shard over 15.5 billion documents.
  https://github.blog/engineering/architecture-optimization/the-technology-behind-githubs-new-code-search/ ,
  https://serenedb.com/blog/sparse-ngrams , https://cursor.com/blog/fast-regex-search
- SIMD scanning speeds **[V]**: Rust `regex` literal search 29 GB/s and `memmem` 43-54 GB/s on x86,
  24.5 GB/s on aarch64 NEON; multi-literal Teddy 12 GB/s; Hyperscan is 1.8-2.3x faster than PCRE2
  per regex. These are for rare matches in long haystacks; a dictionary of 9-byte terms has a
  candidate every few bytes, so expect much less. https://github.com/BurntSushi/rebar ,
  https://github.com/BurntSushi/memchr/pull/129 , https://www.usenix.org/system/files/nsdi19-wang-xiang.pdf ,
  https://github.com/BurntSushi/aho-corasick/blob/master/src/packed/teddy/README.md

---

## 3. Recommended dictionary design

### 3.1 Layout ("LCP-block lexicon"), per segment

- Term id stays the rank in byte order. Terms are grouped into blocks of B terms (candidate B = 32
  or 64; 64 matches the kernel's 64-row blocks and one AVX-512 register of LCP bytes).
- Per block, structure-of-arrays:
  - `lcp[B]: u8`: LCP with the previous term (the head's entry holds the LCP with the last term of
    the previous block; the head itself is stored in full so a block decodes on its own).
  - `end[B]: u8` (u16 variant when a block's suffix bytes exceed 255): cumulative suffix end offsets.
  - suffix bytes, concatenated.
  - posting metadata, column-wise: a 2-bit kind per term (inline, external), counts as varints, and
    three absolute base offsets per block instead of three `usize` per term.
  - inline postings `(row u32, tf u8, bound u8)` for terms with df <= K (start with K = 1, test 4 and 6).
- Per block in RAM: `head8: u64` (first 8 bytes of the head, big-endian) in Eytzinger or S+-tree
  order, the block's byte offset, and `min_lcp: u8` (minimum of the block's LCP bytes). About 18
  bytes per block = 0.28-0.56 B/term.
- Optional per segment: an 8-bit binary fuse filter over the terms (1.13 B/term), per-block trigram
  signatures (about 2 B/term) and a reversed lexicon (about +8 B/term).
- Multi-field: prefix the term key with a 1-2 byte field id. Front coding absorbs it (it is always
  inside the LCP), so one dictionary serves all fields and every query runs inside a key range.

Size estimate for Wikipedia with B = 64: suffix 2.65 + LCP 1 + end 1 + top level 0.28 = 4.9 B/term
for strings (**[V]** inputs, arithmetic), plus about 2.6 B/term of metadata (**[U]**) = about 7.5-8
B/term against 40.5 today. That is 30-32 MB instead of 160.6 MB (minus 129 MB, 4.2% of the index);
41 MB (2%) on MS MARCO; at 100M terms 0.8 GB instead of 4.05 GB.

### 3.2 Exact lookup

1. Search `head8` (S+-tree, 16 keys per node; upper levels stay cached) to find the block. If
   several heads share the same 8-byte prefix, binary-search that run on the full heads (rare).
2. Inside the block, an LCP-guided scan: keep l = LCP(query, current term); the next candidate is the
   first j with `lcp[j] <= l` (one SIMD compare per 16-64 terms); if `lcp[j] < l` the term is absent;
   if equal, compare suffix bytes from position l.
Expected **[U]**: about 100 ns warm (one tree leaf miss plus 1-4 block cache lines) against an
estimated 0.3-1 us today; cold, one page (the block) against about 22-26 pages (binary search touches
log2(size/page) pages in each of `lex_off` and `lex_bytes`).

### 3.3 Expansion = a set of term ids

- Prefix and term range: two lower-bound lookups give a contiguous id range; the scan of that range
  reads the inline postings of rare terms as it goes.
- Automaton intersection (fuzzy; `?` and inner `*` wildcards; regex): a forward scan with a state
  stack indexed by byte depth. At entry i: truncate the stack to `lcp[i]`, feed the suffix bytes. If
  the state dies at depth d, every following entry with `lcp > d` shares the dead prefix: jump to the
  next j with `lcp[j] <= d`. That is a next-smaller-value query: SIMD over the block's LCP bytes,
  then whole blocks while `min_lcp[b] > d`. Correctness: after the jump LCP(term i, term j) =
  `lcp[j]`, so the stack truncated to `lcp[j]` and the key buffer are valid, and term j's stored
  suffix is exactly its bytes from that depth. If the state becomes "accept everything below"
  (prefix-style automata, fuzzy-prefix mode), the same jump yields the whole subtree as one id range.
  Literal prefixes (locked fuzzy prefix, `abc*def`, regex literal prefix) first narrow the scan to a
  key range.
- Automaton for fuzzy: a bit-parallel Levenshtein NFA (Wu-Manber style, D+1 words of 64 bits, alive
  iff the top word is non-zero, stepped per code point), with an optional transposition word. No DFA
  construction, which alone costs 36-97 us per query in `levenshtein_automata`. For regex and
  wildcards use `regex-automata` DFAs behind the same four-method interface Tantivy uses
  (start, accept, is_match, can_match).
- Leading wildcard, infix and unanchored regex: no key range. Use per-block trigram signatures to
  skip blocks and decode the survivors; a reversed lexicon (opt-in) turns `*suffix` into a prefix
  range and enables the Mihov-Schulz forward/backward fuzzy filter.

### 3.4 Executing an expansion on 64-row blocks (the "class term")

Given matched term ids with weights w_i in (0, 1]:
- **Match set**: for every member, OR its singles (one bit) and multis (a u64 mask) into a per-block
  mask. Cost is O(1) per block entry and independent of the number of members: no heap merge and no
  log|Q| factor. Use dense arrays when the members' entry count is comparable to the block count,
  else a small hash or sort keyed by block. COUNT is the popcount; the single-term "COUNT = df"
  shortcut does not apply because members overlap.
- **Score (default)**: one BM25 term with tf_e(row) = sum of w_i x tf_i(row) and df_e = popcount of
  the union over all segments, counted before deletes as the kernel does for ordinary terms. With all
  w = 1 this is exactly the score the row would get had the analyzer conflated the members into one
  token (what stemming does at index time). Lucene's `SynonymQuery`-like semantics, but with the
  exact union df instead of max df.
- **Block bound**: ub_e[block] = min(255, sum of ub_i[block]) in the existing bound units. Safe
  because f(tf) = tf (k1 + 1) / (tf + c) is increasing and concave with f(0) = 0, hence subadditive:
  f(sum w_i tf_i) <= sum f(tf_i) <= sum ub_i, and f < k1 + 1 gives the cap. Rounded-up bytes and the
  avgdl drift factor preserve the inequality. So expansions enter the existing block-max pruning loop
  unchanged and top-k stays exact.
- **Other score modes**: `const` (Lucene's default for prefix/wildcard/regex, Tantivy's only mode);
  `blended` (Lucene fuzzy: per-member BM25 with shared df, boost 1 - ed/min(len), sum; bound = sum
  of w_i ub_i).
- **Caps**: none for matching by default. `max_expansions` is an opt-in for parity with
  Elasticsearch/ParadeDB and must be applied across segments (keep the best n by (distance, term)
  globally, as Lucene does), not per segment as ParadeDB's PR proposes.
- **Cost control**: the dictionary knows every member's entry count before any posting is read, so
  the planner can choose between materialising the union (sum of entries x about 1-2 ns **[U]**) and
  probing members only in the blocks a selective AND partner produced (members x candidate blocks x
  seek cost). Dense classes (df_e above a threshold) can skip tf accumulation when the user selects
  TIN-style dense-term elision.

### 3.5 Semantics to copy

| | TIN | ParadeDB | Lucene / ES | Meilisearch | proposed default |
|---|---|---|---|---|---|
| max distance | N (docs show up to 2) | 2 | 2 | 2 | 2 |
| locked prefix | 1 (`~P:N` to change) | 0 (or fuzzy-prefix mode) | 0 | first-char typo costs 2 | 1, settable |
| transposition cost | 2 | 2 (1 optional) | 1 (optional 2) | 1 | 2, settable |
| expansion cap | undocumented | none (PR: 50 per segment) | 50 by boost | n/a | none; opt-in global cap |
| expansion score | undocumented | boost/(1+distance) per term, summed | blended-df BM25 x (1 - ed/min len); const for wildcards | ranking rule | class BM25; `blended`, `const` |
| wildcard / regex | `*`, `?` anywhere; full-term regex | token-level regex, phrase prefix, fuzzy prefix | `*`, `?`; leading `*` discouraged | prefix only | `*`, `?` anywhere; full-term regex |
| literals vs stemming | unstemmed, match stored stems | token level | not analysed | n/a | fold case and accents, do not stem |

---

## 4. Ideas for our kernel (ranked by expected value)

Final ranking after the prefix-volume measurement (one-letter prefixes cover 4.0-9.4% of all
postings): Idea 1, Idea 2, Idea 3, Idea 6, Idea 5, Idea 4. The numbering below is the order in which
they were written. Ideas 2 and 6 do not depend on Idea 1 (prefix ranges work on today's sorted
lexicon); Ideas 3, 4 and 5 build on it.

### Idea 1. LCP-block lexicon with inline rare postings

- Mechanism: section 3.1-3.2.
- Expected gain: lexicon 40.5 to about 8 B/term (5x); minus 129 MB (4.2%) on Wikipedia; cold lookup
  1 page instead of about 22-26; warm lookup about 100 ns **[U]**; 83% of terms need no access
  outside the dictionary block; prefix and range expansions become sequential scans.
- Smallest experiment: a standalone example binary that loads the sorted terms and dfs (export of the
  oracle `df` table, or the lexicon section of a saved index) and builds (a) today's layout, (b) the
  LCP-block layout for B in {16, 32, 64} with inline df <= {1, 4, 6}, (c) `fst::Map`. Report
  bytes/term; ns per lookup for hits (terms drawn by query-log frequency) and misses (random and
  one-edit-away strings), single and in interleaved batches of 8; and the number of distinct 4 KB
  pages touched per lookup as the cold-I/O proxy. Kill if the layout exceeds 10 B/term, or is not at
  least 3x faster warm and does not touch <= 2 pages.
- Extrapolation: sizes are per term and LCP grows with dictionary size, so they improve at scale;
  rerun on the 32.2M-term TREC GOV2 list (same 36-symbol alphabet) and on 0.25M-16M subsamples to
  fit the trend; cold cost on i7i/i8g is pages touched x the measured NVMe read latency.
- Reviewer attack: "the dictionary is 5% of the index". Correct; this idea is about cold lookups,
  expansions and small segments, and must be reported as a 2-4% size gain, not as the fix for index
  size.

### Idea 2. Expansions as one class term with exact union df and subadditive bounds

- Mechanism: section 3.4.
- Expected gain: prefix, range, wildcard, fuzzy and regex queries with exact matching, exact
  COUNT(*), BM25 scores and exact top-k pruning, where ParadeDB/Tantivy give constant scores and
  Lucene caps at 50 terms. Union cost per posting entry is constant, against c x log|Q| for the
  merge-based baseline of Bast & Celikik.
- Smallest experiment: in the lab module, take member lists from real expansions (prefixes of length
  1-6, distance-1/2 neighbours of 1,000 query terms) and (a) build the union three ways (heap merge,
  dense scatter, sparse hash) and time COUNT; (b) run top-10 with class BM25 and the summed bounds;
  check both against a brute-force oracle (DuckDB: postings joined to `term LIKE 'ab%'`), and count
  how many blocks the summed bound lets the loop skip versus exhaustive scoring. Kill if the summed
  bound prunes fewer than half the blocks on fuzzy classes (then tighten with per-member top-16
  handling as Lucene does).
- Extrapolation: union cost is linear in posting entries; the entry count of any expansion at 150M
  docs can be predicted from the dictionary (sum of member entry counts), so measure entries per
  second once and multiply.
- Reviewer attack: an uncapped one-letter prefix unions up to 384,129 terms and 55.1M postings on
  Wikipedia (9.4% of the index, measured), i.e. tens of milliseconds there and seconds at 150M docs
  on one core; scratch memory for dense classes is proportional to matched rows per segment;
  ranking differs from Lucene.
  Answers: cost-based planning, the elision and `const` modes, and the compatibility mode.

### Idea 3. Automaton intersection on the LCP array (NSV skipping) with a bit-parallel Levenshtein NFA

- Mechanism: section 3.3.
- Expected gain **[U]**: distance-2 fuzzy over 4M terms in about 20-50 us with the first character
  locked and 0.2-1 ms unlocked (extrapolated from Mihov-Schulz state-visit counts: 32-43K visits on a
  3.87M-word lexicon); no per-query DFA build (saves 36-97 us); far fewer terms decoded than
  ParadeDB's block-pruned scan, which re-runs the automaton on every match.
- Smallest experiment: on the Wikipedia lexicon, 1,000 query terms with injected typos, distance
  {1, 2} x locked prefix {0, 1, 2} x transposition {1, 2}. Engines: (a) LCP skip + bit-parallel NFA,
  (b) full front-coded scan + bit-parallel distance (brute force), (c) `fst` + `levenshtein_automata`
  (Tantivy's FST path), (d) Tantivy SSTable search (ParadeDB's path) if it can be driven standalone.
  Report us per query (p50, p99), entries visited, skips, terms matched. Kill if (a) is more than
  1.5x slower than (c) at distance 2 with one locked character; then keep the layout and store an
  explicit child index for the top two trie levels.
- Extrapolation: visited nodes grow sublinearly with dictionary size (the "wall" saturates at the
  alphabet's 2-3 character combinations); fit the exponent on 0.25M-32M term subsamples.
- Reviewer attack: Unicode (edit distance must be in code points; an LCP can end inside a code
  point), very long terms (> 64 code points need a multi-word NFA), and the claim of novelty (state
  reuse by common prefix exists in Tantivy's SSTable streamer; the NSV skip on LCP bytes is the new
  part, analogous to enhanced suffix arrays).

### Idea 4. Negative-lookup filter and batched lookups for many segments

- Mechanism: an 8-bit binary fuse filter per segment over its terms (9 bits/term), consulted before
  the dictionary; lookups for all query terms of a segment issued as one interleaved batch.
- Expected gain: for a rare term in an LSM of S segments, S - 1 dictionary block reads avoided
  (0.39% false positives). Negligible when everything is in RAM (60 lookups x 100 ns for a 3-term
  query over 20 segments); decisive when dictionary blocks are on disk (60 page reads, several ms on
  NVMe) or when there are hundreds of small segments (Lucene issue 15820).
- Smallest experiment: split Wikipedia into 16 and 64 segments with the existing `Collection`,
  count dictionary lookups and distinct pages touched per query with and without the filter; time
  `prepare()` alone.
- Extrapolation: pages avoided per query x NVMe latency; filter RAM = 1.13 B/term.
- Reviewer attack: adds RAM and build time for a case the top index already reduces to one block
  read; only worth it if blocks are not cached. Measure before adding.

### Idea 5. Leading-wildcard, infix and unanchored regex: block trigram signatures, optional reversed lexicon

- Mechanism: per dictionary block a small Bloom signature of the block's term trigrams (with begin
  and end markers); a pattern's required literals (regex-syntax literal extraction, or Cox's rules)
  are hashed and tested against each signature; surviving blocks are decoded and verified. Optional
  reversed lexicon for `*suffix` and for the forward/backward fuzzy split (18-20x at distance 2 on
  3.87M words in Mihov-Schulz). The fully general alternative, already described in 1993, is a
  compressed n-gram inverted index over dictionary blocks; in our kernel it could literally be a
  small bitbm25 segment whose rows are terms and whose tokens are character grams.
- Expected gain **[U]**: suffix/infix patterns with a literal of >= 4 characters decode a few percent
  of blocks instead of all; full decode-and-verify is roughly 5-10 ns per term (20-40 ms per 4M
  terms, 0.5-1 s per 100M on one core), so the signature decides whether this is interactive at
  scale.
- Smallest experiment: patterns `*ing`, `*ation`, `*ous*`, `*berg*`, `(un|re)do.*`, `.*[0-9]{4}`;
  measure blocks surviving for signature sizes 256/512/1024 bits per 64 terms, total us per query,
  against full scan and against `fst` + regex automaton.
- Extrapolation: signature scan is linear in blocks (one SIMD test each); at 100M terms 1.56M blocks
  x a few ns = several ms, so beyond that scale the inverted n-gram form wins.
- Reviewer attack: prior art (Zobel 1993, pg_trgm GiST signatures); signatures saturate for short
  literals; a second dictionary doubles the lexicon.

### Idea 6. Opt-in prefix masks for search-as-you-type

- Mechanism: at build time store, as ordinary hidden terms, the union row mask for every 1-character
  prefix and optionally 2-character prefixes (Elasticsearch `index_prefixes`, Meilisearch prefix
  database). A final-word prefix of that length becomes a single mask-only term.
- Expected gain: 1-2 character prefixes stop costing a union over 10^4-10^5 terms. Measured on
  Wikipedia: a 1-character prefix covers 23-55M postings (4.0-9.4% of the index, up to 384,129 terms);
  a 2-character prefix 9.7M at p99 and 19.6M at most; from 3 characters on the median is 136 postings
  and p99 812K, so no mask is needed there. Size **[U]**: 1-character masks
  are dense, 26-36 x N/8 bytes = 15-21 MB on Wikipedia (0.5-0.7%); 2-character masks are at most
  676 x N/8 = 392 MB if all were dense (12.6% of today's index), much less on short fields.
- Smallest experiment: compute the masks from the existing postings, report real size per prefix
  length, and time COUNT and top-10 for `x*`, `xy*` with and without them.
- Extrapolation: mask size is linear in rows; benefit is linear in posting volume of the prefix.
- Reviewer attack: mask-only means constant score for that term unless tf sums are stored too; that
  is acceptable when the class is dense (near-zero idf).

---

## 5. Rejected or deferred, with reasons

- **FST as the dictionary**: 6.3 B/term on 3.5M words without values, random access per byte,
  complex builder that complicates LSM merges; ClickHouse, Quickwit/ParadeDB and Lucene's terms
  index have all moved away. An FST's node-level pruning is recovered by the LCP array.
- **MARISA / LOUDS / CoCo / PDT**: smallest (3.2 B/key) but 1.2-1.8 us per lookup and slow child
  enumeration; no advantage as the top level either (Ferragina et al.).
- **SymSpell / deletion neighbourhoods**: hundreds of bytes per term per segment.
- **BK-tree**: compares against 17-61% of the vocabulary.
- **MPHF as primary lookup**: 2-3 bits/key and 40-57 ns, but no order and still needs key bytes;
  possible later for keyword/id fields.
- **Pigeonhole partition filters (Pass-Join style) for fuzzy**: pieces of an 8.5-character term at
  distance 2 are 2-3 characters long and not selective **[U]**.
- **Text-level n-gram index for substring search over raw text**: a different feature; available
  without kernel changes by an n-gram or sparse-gram analyzer plus host-side verification.

---

## 6. What a hostile reviewer will say

1. "You optimise 5% of the index." True for size. State the 2-4% honestly.
2. "FSTs share suffixes, front coding does not." On our lexicon front coding stores 2.7 bytes per term;
   published FST and succinct-trie numbers on comparable word lists are 3.2-6.3 with slower lookups.
   Tantivy's `.term` size on the same corpus is not measured yet and must be.
3. "The LCP-skip traversal is unproven." It has a kill criterion against `fst` +
   `levenshtein_automata`. The ParadeDB comparison rests on code reading, not timing.
4. "Uncapped expansions are a denial-of-service vector." Entry counts are known from the dictionary
   before reading postings; enforce a posting budget and return an error or switch mode, as
   ParadeDB's `regex_phrase` does with 16,384 terms.
5. "Class BM25 is your invention." It is the synonym/stemming semantics with an exact df; Lucene's
   blended mode is offered for compatibility; no canonical semantics exists across TIN, ParadeDB and
   Lucene.
6. "Exact union df forces a full union even for top-k." Yes. Alternatives (max df, or df upper bound
   = min(N, sum df)) are selectable and cost nothing; the masks are needed for candidates anyway.
7. "Wikipedia with letters only is a friendly lexicon." MS MARCO (36 symbols, 16% of terms contain
   digits) gives 3.0 bytes of suffix per term; Stack Exchange with code tokens will be worse; rerun
   there.

---

## 7. Open questions

1. TIN's dictionary structure, expansion cap and expansion scoring are undocumented. Can they be
   inferred from `tin.score_inspect` output for a wildcard query on a PlanetScale instance?
2. Actual latency of ParadeDB and Tantivy for fuzzy, prefix and regex on our Wikipedia corpus (the
   harness has no such workloads yet), and the size of Tantivy's term dictionary there.
3. Vocabulary size at 150M Stack Exchange documents. Heaps-style growth from our two corpora
   suggests tens of millions of terms **[U]**; code tokens could multiply that.
4. Class BM25 versus Lucene-blended scoring on relevance (for example MS MARCO dev queries with
   injected typos): which ranks better, and does the choice of weight (1 - ed/len against
   1/(1+ed)) matter?
5. Block size 32 or 64; u8 or u16 suffix offsets; behaviour with terms up to 255+ bytes (TIN allows
   `max_token_bytes` up to 2,692).
6. Posting-metadata size after delta coding (estimated 2.6 B/term) and the best inline threshold K.
7. Scratch memory for dense class terms inside Postgres backends (per-process), and whether
   dense-term elision should be the default as in TIN.
8. Edit distance definition: optimal string alignment (Lucene, SymSpell) or true Damerau; code points
   or grapheme clusters; interaction with accent folding and stemming.
9. Whether a reversed lexicon pays for itself (leading wildcards + unlocked fuzzy) or signatures
   suffice.

---

## 8. Sources

Competitors
- TIN: https://planetscale.com/docs/postgres/search , https://planetscale.com/docs/postgres/search/tinql ,
  https://planetscale.com/docs/postgres/search/scoring ,
  https://planetscale.com/docs/postgres/search/reference/indexes ,
  https://planetscale.com/docs/postgres/search/reference/settings ,
  https://planetscale.com/docs/postgres/search/reference/limitations ,
  https://planetscale.com/docs/postgres/search/operations ,
  https://planetscale.com/blog/introducing-tin , https://planetscale.com/blog/tin-v106 ,
  https://planetscale.com/blog/searching-hn-with-tin
- ParadeDB docs: https://www.paradedb.com/docs/reference/full-text/fuzzy ,
  https://www.paradedb.com/docs/reference/full-text/regex ,
  https://www.paradedb.com/docs/reference/full-text/phrase-prefix ,
  https://www.paradedb.com/docs/reference/full-text/regex-phrase ,
  https://www.paradedb.com/docs/reference/sql-functions ,
  https://github.com/paradedb/paradedb/pull/7467
- Local code: `/Volumes/ExternalData/repos/_ext/paradedb/Cargo.toml` (lines 92-100);
  `/Volumes/ExternalData/repos/_ext/tantivy/src/query/automaton_weight.rs`,
  `src/query/fuzzy_query.rs`, `src/termdict/mod.rs`, `src/termdict/fst_termdict/term_info_store.rs`,
  `sstable/README.md`, `sstable/src/delta.rs`, `sstable/src/streamer.rs`,
  `sstable/src/index/v3.rs`, `sstable/src/block_match_automaton.rs`, `sstable/src/dictionary.rs`;
  `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`, `src/query.rs`.
- Upstream Tantivy: https://raw.githubusercontent.com/quickwit-oss/tantivy/main/src/query/automaton_weight.rs
- Lucene: FuzzyQuery.java, FuzzyTermsEnum.java, MultiTermQuery.java, BlendedTermQuery.java under
  https://raw.githubusercontent.com/apache/lucene/main/lucene/core/src/java/org/apache/lucene/search/ ;
  https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/search/MultiTermQuery.html ;
  https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/search/WildcardQuery.html ;
  https://github.com/jbellis/lucene/commit/27e50cbec4a55acdef50f9b59bbb70f8c4389d03 ;
  https://github.com/apache/lucene/issues/14313 ; https://github.com/apache/lucene/pull/14333 ;
  https://github.com/apache/lucene/issues/15820 ;
  https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/codecs/lucene103/blocktree/Lucene103BlockTreeTermsWriter.html ;
  https://lucene.apache.org/core/10_3_2/core/org/apache/lucene/codecs/lucene103/Lucene103PostingsFormat.html ;
  https://blog.mikemccandless.com/2011/03/lucenes-fuzzyquery-is-100-times-faster.html
- Elasticsearch: https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-fuzzy-query/ ,
  https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-match-query ,
  https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/index-prefixes ,
  https://www.elastic.co/blog/find-strings-within-strings-faster-with-the-new-elasticsearch-wildcard-field
- Meilisearch: https://www.meilisearch.com/docs/resources/internals/typo_tolerance ,
  https://www.meilisearch.com/docs/capabilities/full_text_search/relevancy/typo_tolerance_settings ,
  https://github.com/meilisearch/specifications/blob/main/text/0117-typo-tolerance-setting-api.md ,
  https://www.meilisearch.com/blog/how-full-text-search-engines-work
- ClickHouse: https://clickhouse.com/blog/clickhouse-full-text-search-object-storage ,
  https://clickhouse.com/blog/clickhouse-full-text-search

Dictionaries and lookups
- https://burntsushi.net/transducers/ (fst crate; article read up to the Levenshtein section, the
  experiments section was truncated by the fetch)
- SuRF / FST: https://db.cs.cmu.edu/papers/2018/mod601-zhangA-hm.pdf ,
  https://cacm.acm.org/research/succinct-range-filters/
- CoCo-trie: https://www.boffa.top/files/IS.pdf (dataset table and experimental text read; result
  figures are plots)
- Two-level dictionaries: https://www.iris.santannapisa.it/retrieve/edebb23f-7d04-4229-ac6f-65f9c7a0b8fc/Two-level%20massive%20string%20dictionaries.pdf
  (extends SPIRE 2023, doi 10.1007/978-3-031-43980-3_16)
- Trie library benchmark: https://kampersanda.github.io/xcdat/ ; third-party:
  https://ilgrad.github.io/lexindex/benchmarks/
- Front coding: https://arxiv.org/abs/2005.06213 (Pibiri & Venturini, SIGIR 2020)
- Static search trees: https://curiouscoding.nl/posts/static-search-tree/
- MPHF: https://dl.acm.org/doi/10.1145/3849725 , https://dl.acm.org/doi/full/10.1145/3797036
- Filters: https://dl.acm.org/doi/full/10.1145/3510449 ,
  https://speakerdeck.com/lemire/binary-fuse-filters-fast-and-tiny-immutable-filters ,
  https://github.com/fastfilter/xorfilter

Fuzzy
- https://fulmicoton.com/posts/levenshtein/ ,
  https://raw.githubusercontent.com/tantivy-search/levenshtein-automata/master/README.md
- Mihov & Schulz 2004: https://aclanthology.org/J04-4003.pdf ; Schulz & Mihov 2002, IJDAR 5(1):67-85;
  Wu & Manber 1992, CACM 35(10):83-91, doi 10.1145/135239.135244 (citations confirmed through
  reference lists; papers not fetched)
- SymSpell: https://seekstorm.com/blog/symspell_rs-3x-faster-lookup-40-less-memory-11x-faster-levenshtein/ ,
  https://seekstorm.com/blog/symspell-vs-bk-tree/
- Bast & Celikik 2013: https://ad-publications.cs.uni-freiburg.de/TOIS_fuzzy_BC_2013.pdf
- Enhanced suffix arrays (Abouelhoda, Kurtz, Ohlebusch 2004) are cited from memory for the
  LCP-interval analogy; not fetched **[U]**.

Wildcard / regex
- https://www.vldb.org/conf/1993/P290.PDF , https://swtch.com/~rsc/regexp/regexp4.html ,
  https://www.postgresql.org/docs/current/pgtrgm.html ,
  https://github.blog/engineering/architecture-optimization/the-technology-behind-githubs-new-code-search/ ,
  https://serenedb.com/blog/sparse-ngrams , https://cursor.com/blog/fast-regex-search ,
  https://www.usenix.org/system/files/nsdi19-wang-xiang.pdf ,
  https://github.com/BurntSushi/aho-corasick/blob/master/src/packed/teddy/README.md ,
  https://github.com/BurntSushi/rebar , https://github.com/BurntSushi/memchr/pull/129

---

## Appendix A. How the lexicon statistics were measured

Read-only, about a minute, 1 GB memory limit, 2 threads, `nice 15`. Input: the `df` table
(`term`, `df`) that `bench/oracle_sql.py` stores in
`/Volumes/ExternalData/repos/open-search-bench/data/paradedb-wikipedia/oracle.duckdb` and
`data/msmarco-5000000/oracle.duckdb`, opened with `duckdb.connect(path, read_only=True)`.
Query: `SELECT term, df FROM df ORDER BY term`, streamed in chunks of 200,000 rows. For each term:
length L, LCP l with the previous term; suffix bytes for block size b are L when the term's rank is a
multiple of b, else L - l; the nibble header costs 1 byte when l < 16 and L - l < 16, else 3; df
buckets 1, 2, <= 4, <= 6, <= 12, <= 100; counts of terms per 1-, 2- and 3-byte prefix. Posting
volume per prefix: `SELECT substr(term, 1, k), sum(df), count(*) FROM df GROUP BY 1` for k = 1..4. The Wikipedia
lexicon contains letters only (26 first characters, no digit terms); MS MARCO has 36 first
characters, 4.6% all-digit terms and 11.7% mixed.
