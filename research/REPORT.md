# bitbm25: an exact-BM25 search kernel, measured against Tantivy

Status: working library with a benchmark harness, November 2026. Not a Postgres extension yet.

bitbm25 is an exact-BM25 search library in Rust, written to be hosted by a database. It was
measured against Tantivy 0.27, the engine inside ParadeDB, called from Rust with its own pruning,
on the same queries, on one Apple M4 core, at 1M, 2M and 4.64M Wikipedia articles and 5M MS MARCO
passages:

- **Faster:** ranked ORs, 2.9x to 3.9x Tantivy's total time on Wikipedia (growing with size) and
  3.5x on MS MARCO's real queries; counts of ORs, 9x to 23x; TIN-style span queries (2-15
  consecutive words, stopwords kept) run as ORs and ANDs, 3x to 37x, and as phrases 4x to 5x on
  top-10 (counts 1.05x to 1.2x).
- **About even:** ranked ANDs, 1.1x in total, but Tantivy is faster on about two-thirds of
  Wikipedia's AND queries; phrases, 1.3x to 3.4x on top-10 in total but 0.9x to 1.2x on counts,
  and Tantivy is faster on phrase top-k at k = 100 and 1,000.
- **Slower:** top-10 of conjunctions of stopwords ("the of and", "in the") on Wikipedia, 0.6x to
  0.7x; index builds, 1.2x to 1.7x Tantivy's time.
- **Exact:** an independent checker that computes BM25 from the corpus itself matched every count
  and every top-k list (k = 1, 2, 10, 100, 1,000) bit for bit at every size: 39,090 lists.
- **Size:** 3-4% smaller than Tantivy's index on Wikipedia, only because rows are sorted by length
  (Tantivy sorted the same way is smaller), and 16% larger on MS MARCO.

So it is not "significantly better than the state of the art": two rounds of critics showed that,
and they are right. It is a correct kernel that clearly beats upstream Tantivy on ORs, counts and
long queries and matches it elsewhere, with its weak spots measured. It is not yet a Postgres
extension, and TIN and ParadeDB were not run here.

## What exists

**The kernel** (`bitbm25` repo, branch `claude/fts-framework-e3d4ec`, local only): a Rust library
(about 7,400 lines, tests included) that indexes text and answers BM25 queries exactly. Pruned top-k
returns the same ids and the same f32 scores as scoring every match, ties going to the lower id.

- Queries: terms, AND / OR / NOT trees, phrases, prefix, wildcard, fuzzy (edit distance 1 or 2,
  with transpositions) and regex patterns (expanded over the lexicon, each matching term scoring
  with its own idf), top-k, a cursor that returns matches best first for as long as the host asks
  (it reruns top-k with k doubled), exact counts, unscored visits of every match.
- Highlighting and snippets, worked out from a row's text alone.
- Segments: immutable, memory-mapped or held in any host buffer, checksummed; built in batches on
  several threads in bounded memory; merged. An excluded-rows bitset per segment carries deletes
  or any host filter.
- `Collection`: a directory of segments with adds, deletes, crash-safe commits and merges.
- Analyzers: whitespace, or Unicode words with lowercasing, accent folding, stopwords and Snowball
  stemming in 18 languages.
- Python bindings (`bitbm25`), used by the harness.

**The benchmark** (`open-search-bench`, this repo):
- the existing harness with an exact oracle: every engine runs the same queries and is scored
  against exhaustive BM25;
- `baselines/tantivy-native`, Tantivy 0.27 called from Rust with its own pruning collectors;
- the lab tools, which time both engines query by query and count instructions per query;
- `lab/export.py` and `lab/compare.py`, which make the inputs and the comparison tables.

**Research**: 17 notes in `research/notes/` (TIN and ParadeDB teardowns, pruning, compression,
positions, dictionaries, SIMD and hardware, the mathematics of bounds, OLTP and OLAP hosting,
Postgres storage, ingest, scale-out, benchmark method, state-of-the-art baselines), condensed in
[`research/notes/DIGEST.md`](notes/DIGEST.md). Critics' reports are in `research/critics/`.

## How it compares

### Method

- **Baseline.** Tantivy is the engine inside ParadeDB, and the strongest open BM25 library we could
  run here. The harness reaches it through tantivy-py, whose `MultiCollector` scores every match,
  so Tantivy's block-max pruning never ran there. That made the first round of comparisons
  meaningless for top-k. `baselines/tantivy-native` calls Tantivy 0.27 from Rust with
  `TopDocs::with_limit(10).order_by_score()` (block-max WAND for unions, block-max pruning for
  intersections) and `Count`.
- **Index settings.** Same documents, same normalized tokens (the corpus is exported already split),
  frequencies and positions, one segment, no stored fields.
- **Workloads.** Each dataset's own query texts, run as OR, AND and phrase; plus TIN-style spans,
  2-15 consecutive words sampled from documents with stopwords kept, run as all three. Top-10 and
  count for each. Queries: 302 ParadeDB Wikipedia texts; 500 MS MARCO queries of each kind (the
  ORs are real dev queries, the ANDs and phrases are words taken from documents); 300 spans per
  dataset; and ten conjunctions of stopwords ("the of and", "in the", "to be or not to be").
- **Scoring.** The two engines do not rank identically. Tantivy stores lengths as one-byte
  fieldnorms, and scores a phrase by the phrase's own frequency, where bitbm25 scores it as the AND
  of its words (as TIN does). For terms the work is the same and the rankings differ in places;
  for phrases the scoring also changes the work (see the caveats under Speed).
- **Timing.** One thread on an Apple M4 (4 performance and 6 efficiency cores, 16 GB), indexes
  memory-mapped and warm. Each query's best of five passes, summed over the query set; medians and
  p99 of the same per-query times. Instructions per query are reported too: they repeat to a
  fraction of a percent on this shared laptop, where wall time moves by up to 2x.
- **Not measured.** TIN runs only inside PlanetScale. ParadeDB needs Docker, which was not running
  for these runs. Lucene, PISA and IResearch, the fastest engines in the Search Benchmark Game,
  were not run either (Lucene could be: a JDK is installed). Nothing ran on a server-class x86 or
  Graviton machine.

### Exactness

`examples/verify.rs` (written by a critic, independent of the crate's own exhaustive path) reads
each corpus prefix, computes every query's matches and BM25 scores itself, and compares the
kernel's count and pruned top-k bit for bit, on the final indexes:

| index | queries | top-k lists (k = 1, 2, 10, 100, 1,000) | counts | mismatches |
|---|---:|---:|---:|---:|
| Wikipedia 1M | 1,806 | 9,030 | 1,806 | 0 |
| Wikipedia 2M | 1,806 | 9,030 | 1,806 | 0 |
| Wikipedia 4.64M | 1,806 | 9,030 | 1,806 | 0 |
| MS MARCO 5M | 2,400 | 12,000 | 2,400 | 0 |

The kernel's 61 tests compare it with a brute-force oracle on generated corpora (both row orders,
several segments with excluded rows, merges, collections with failures and crashes). Through the
Python bindings, the harness's own oracle (`bench/oracle.py`, exhaustive BM25 in NumPy) scores the
final kernel 1.000 on every workload at 1M rows; there it serves 12.3K, 14.6K and 5.5K top-10
OR, AND and phrase queries a second on one client thread and 36K, 51K and 14K on eight
(`research/results/harness-wiki-1m.txt`).

### Speed

Tantivy's time over bitbm25's (above 1: bitbm25 is faster), top-10 unless the row says count. Each
cell: ratio of the summed per-query times; in brackets, the geometric mean of per-query ratios,
which a few heavy queries can't sway, and the share of queries bitbm25 is faster on.

| workload | Wikipedia 1M | Wikipedia 2M | Wikipedia 4.64M | MS MARCO 5M |
|---|---|---|---|---|
| OR | 2.87 (1.77; 75%) | 3.22 (1.94; 76%) | 3.92 (2.24; 76%) | 3.47 (3.52; 97%) |
| OR count | 8.71 (2.40; 57%) | 8.92 (2.38; 56%) | 8.96 (2.25; 52%) | 23.0 (13.6; 84%) |
| AND | 1.12 (0.90; 35%) | 1.09 (0.83; 31%) | 1.11 (0.81; 31%) | 1.07 (1.30; 50%) |
| AND count | 2.17 (1.15; 58%) | 2.23 (1.14; 57%) | 2.16 (1.06; 55%) | 5.90 (2.16; 68%) |
| phrase | 1.30 (0.93; 40%) | 1.76 (1.07; 47%) | 2.36 (1.30; 59%) | 3.35 (1.58; 61%) |
| phrase count | 0.91 (0.73; 20%) | 0.93 (0.72; 23%) | 0.92 (0.70; 21%) | 1.18 (1.08; 60%) |
| span OR | 4.33 (4.19; 98%) | 4.81 (4.75; 98%) | 5.35 (5.15; 99%) | 3.03 (3.67; 99%) |
| span OR count | 35.9 (31.3; 98%) | 36.8 (32.3; 97%) | 37.2 (32.5; 97%) | 30.0 (24.2; 93%) |
| span AND | 5.45 (7.98; 92%) | 4.77 (7.09; 93%) | 5.24 (8.82; 92%) | 6.54 (10.8; 92%) |
| span AND count | 4.58 (2.66; 89%) | 5.57 (4.21; 92%) | 5.74 (4.90; 91%) | 3.68 (2.73; 83%) |
| span phrase | 4.00 (1.61; 69%) | 4.74 (2.75; 77%) | 5.10 (3.30; 78%) | 3.99 (1.85; 67%) |
| span phrase count | 1.05 (1.40; 74%) | 1.09 (2.12; 81%) | 1.12 (2.58; 83%) | 1.21 (1.63; 69%) |
| stopword AND (10 queries) | 0.58 (0.64; 20%) | 0.64 (0.68; 30%) | 0.72 (0.71; 30%) | 1.10 (0.73; 20%) |
| stopword AND count | 103 | 112 | 113 | 144 |

Median top-10 latency, microseconds, bitbm25 / Tantivy: OR 49 / 87, 71 / 148, 114 / 271,
288 / 1,213; AND 52 / 36, 93 / 60, 169 / 109, 233 / 279; phrase 78 / 66, 127 / 124, 213 / 245,
318 / 397. Full tables, with p99 and instructions per query: `research/results/`.

Larger k, Wikipedia 1M (ratio of totals): OR 2.87 / 1.81 / 1.34 at k = 10 / 100 / 1,000; AND 1.12 /
1.03 / 1.00; phrase 1.30 / 0.92 / 0.77; span OR 4.33 / 3.08 / 2.06; span AND 5.45 / 4.41 / 3.39.

Read these with the critics' caveats (all reproduced by their verifiers):
- Against the strongest Tantivy setup available here (rows sorted by length too, a `TermQuery`
  for one word, its unpruned intersection for long ANDs, which beats its pruned one there), the
  1M top-10 OR lead is 2.35x and the span-AND lead about 2.7x. Union counts are unaffected.
- Phrases rank differently: bitbm25 scores a phrase as the AND of its words (as TIN does), which
  lets it skip position checks for rows that can't make the top k; Tantivy scores the phrase's own
  frequency and checks every candidate. Given the same scoring, a verifier measured bitbm25's
  phrase top-k at 1.44x on the standard set and 4.3x on spans.
- MS MARCO's OR queries are its real dev queries; its AND and phrase queries are generated from
  documents, and the stopword set is ten hand-picked queries.
- Indexes were warm. Cold, the first query after opening was about 2.6x slower than Tantivy's,
  and the first pass over the OR set level with it.
- The machine was shared with other work (an iOS simulator, a load average of 4-11): wall times
  move by up to 2x between runs, which is why each query's best of five passes is used and why the
  instruction counts in `research/results/` are the more stable comparison.

### Size and build

| | Wikipedia 1M | Wikipedia 2M | Wikipedia 4.64M | MS MARCO 5M |
|---|---:|---:|---:|---:|
| bitbm25 index | 698.4 MB | 1,346.9 MB | 2,848.0 MB | 718.6 MB |
| Tantivy 0.27 index | 720.1 MB | 1,394.8 MB | 2,969.5 MB | 621.4 MB |
| bitbm25 / Tantivy | 0.97 | 0.97 | 0.96 | 1.16 |
| bitbm25 build, 4 threads | 55 s | 83 s | 211 s | 48 s |
| Tantivy build, merged to one segment | 46 s | 60 s | 123 s | 33 s |

Both indexes hold frequencies and positions and no stored fields. bitbm25 keeps exact lengths and
ids (2 to 4 bytes per row each), Tantivy a one-byte fieldnorm per document. On Wikipedia bitbm25's
positions are about 11% smaller and its postings, with their bound bytes, about 8% larger. Sorted
by length as bitbm25 sorts its rows, Tantivy's 1M index is 645 MB. Builds are slower mostly
because bitbm25 merges its batches on one thread at the end. bitbm25's query-time memory is a few
MB beyond the mapped index.

## How it works

Each part below is standard on its own; what is particular to bitbm25 is how they combine around
one choice, ordering a segment's rows by length, and keeping every result exact.

- **Rows ordered by length, in 64-row blocks.** The rows of a block are about equally long, so a
  term's best possible BM25 contribution in a block follows from its largest tf there and the
  block's shortest row: no per-posting bound is stored. Prior art reorders documents for
  compression and pruning (BP reordering, used by Lucene and infino in the Search Benchmark Game);
  sorting by length makes the length part of the bound tight instead.
- **Postings in one of four forms per term:** one or two rows inline in the lexicon; Elias-Fano
  over row numbers (Vigna 2013) with a bucket per block; a bitmap word per block; or two levels of
  bytes (which 8-row groups of a block hold the term, then their rows), expanded with a NEON table
  lookup. Docid-aligned block bitsets are Dimopoulos, Nepomnyachiy and Suel (2013) and the block
  layout of Block-Max Pruning (Mallia, Suel, Tonellotto, SIGIR 2024). Term frequencies are 2-bit
  codes with nibble escapes, or bytes.
- **Bounds:** a byte per block for terms in at least a quarter of the blocks (the largest
  length-dependent part of the score there, rounded up to a 255th of k1 + 1), and a byte per
  stretch of 64 Elias-Fano buckets for the others. Block-max scores per 128 postings are what
  Lucene's impacts and Tantivy's skip data hold; these are per 64 rows, read without decoding.
- **Positions** per term in chunks of 64 postings: one position in as many bits as the chunk's
  longest row needs, several as Elias-Fano. No per-posting headers: sizes follow from the tf. About
  10 bits a token on Wikipedia and 7.5 on MS MARCO (Tantivy: 11% more bytes on 2M Wikipedia).
- **Ranked OR** is block-max MaxScore in windows (as in the Lucene work of Grand et al. 2020), over
  bound accumulators of 4,096 blocks: bounds summed 16 blocks per NEON step, the best blocks scored
  first to set a threshold, then only blocks whose bound reaches it. Inside a block, 64 saturating
  byte lanes add terms heaviest first and drop the block once no row can still qualify; rows whose
  tf is too low to make up the difference are dropped before exact scoring.
- **Ranked AND and phrases** walk the rarest term's blocks, skip stretches whose bounds can't reach
  the threshold, and look other terms up only after their bound bytes say they are there and can
  lift a row high enough: the score-first conjunction of Lucene and Tantivy 0.27, on blocks. A
  phrase is an AND whose rows are then checked against positions, rarest word first, striking out
  starts as words fail; ranked, a row is scored first and its positions read only if it would
  enter the top k (as TIN does).
- **Counts** popcount row masks a window at a time and never read frequencies: an OR's count is the
  popcount of the ORed masks.
- **Exactness.** Bounds are rounded up and thresholds down wherever they are quantized, scores and
  sums of bounds are added in f64 and rounded once, and ties on the k-th score are kept, so pruned
  results equal exhaustive scoring. A bound byte stored under one average length is scaled by how
  much it has grown since. Tantivy, Lucene, PISA and TIN all quantize somewhere (lengths, tfs or
  scores); IResearch keeps exact lengths too.
- **Hosting.** Segments are plain byte arrays the host owns (a mapped file, a cache, Postgres pages
  in future), opened in place after a header check; rows carry the host's ids; deletes and filters
  are bitsets the host passes per query. The core holds no files, locks or threads.

## What was tried

The kernel was rebuilt over the session in steps, each measured on the same queries. Every
change kept results equal to exhaustive scoring. Instructions per query are on 1M Wikipedia rows.

| change | effect | kept |
|---|---|---|
| Compact segments: bitmap, two-level bytes, Elias-Fano or inline per term; 2-bit tfs; rows ordered by length | index 796 to 263 MB (no positions); top-10 OR 0.18 to 0.15 ms | yes |
| Windows of 4,096 blocks with bound accumulators, a 64-lane row filter | per-query state 8 KB whatever the collection size | yes |
| Ranked ORs: terms added heaviest first into the lanes, a block dropped once no row can qualify | top-10 OR 0.15 to 0.13 ms; count OR 0.12 to 0.04 ms | yes |
| Positions in 64-posting chunks (fixed width for tf = 1, Elias-Fano above) | 10.0 bits a token on Wikipedia | yes |
| Phrases verified rarest word first | "to be or not to be" 21 to 9 ms | yes |
| Unranked ANDs of common terms: AND whole windows of row masks | count AND 0.10 to 0.04 ms | yes |
| Running an OR's AND first to set the threshold | 4x fewer blocks scored, but slower overall at every scale | no |
| Log-scale tf classes as bounds | replaced by stored bound bytes | no |
| Batched multi-threaded build, streamed merge | 1M docs 64 s to 47 s on 8 threads; byte-identical output | yes |
| Rows dropped by a least tf found once per block | "the" scores 60x fewer rows | yes |
| Position offsets counted by popcount over tf codes | phrase count 4.38M to 3.71M instructions | yes |
| Ranked ANDs check other terms' bound bytes before lookups | AND top-10 1.22M to 1.14M | yes |
| Ranked ANDs by window accumulators, as ORs | slower: blocks holding every term often share no row | no |
| A cost model choosing between the two | slower | no |
| Decoding bound-less AND terms whole into lists | slower: the coarse check already spares most lookups | no |
| A forward-walking Elias-Fano cursor for lookups | no measurable change | no |
| Bound bytes from a quarter of the blocks (was half); a byte per Elias-Fano stretch below | OR 1.69M to 1.02M, AND 1.14M to 0.91M; +37 MB | yes |
| Denser Elias-Fano samples for those terms too | 13 MB more for under 1% | no |
| Per-block first postings and tf escape counts carried between rows in phrases | phrase count 3.71M to 3.46M | yes |
| Lengths and ids stored as narrow as their values allow | 704 to 698 MB at 1M; 30 MB at 5M MS MARCO | yes |
| Ranked ANDs drop rows by tf before scoring, as ORs do | stopword ANDs 40.8M to 9.8M instructions; AND set -5% | yes |
| One capped helper for bound bytes (a critic's mutation slipped past the tests) | bounds under drift capped at k1 + 1 | yes |
| 4-bit bounds for terms in a quarter to a half of the blocks (simulated) | 18 MB smaller at 1M, 31 MB at 5M; +1-5% instructions | not yet |
| Exact per-64-block maxima for AND drivers (a verifier's experiment) | 10-21% fewer driver blocks: not enough to make ANDs sublinear | no |

## Adversarial review

Two rounds of six critics (correctness, benchmark method, systems, novelty, product, code quality)
attacked the work. An independent verifier reproduced or refuted each finding.

**Round 1** (critics interrupted by a usage limit; findings recovered from their test files and
logs, all reproduced and fixed with regression tests that fail without the fix):

1. Ties lost on queries of thousands of terms: f32 summation drifted past the 1e-5 bound margins
   (3,000 terms, k1 = 14, b = 0: 12 of 120 idf values). Scores and bound sums are now f64.
2. A commit that failed while writing the MANIFEST dropped its adds and deletes, and the retry
   reported success.
3. `Collection::open` on a directory that was not a collection deleted every `*.seg`, `*.del` and
   `*.tmp` file in it.
4. `delete(id)` of an id not yet assigned deleted the row that a later `add` was given.
5. `build_file` hung forever when every worker failed.
6. Merging segments with and without positions silently dropped positions; now refused.
7. The Tantivy baseline never ran Tantivy's top-k (see Method).

**Round 2** (on kernel commit 4441791; reports in `research/critics/`, with the verifiers'):

What held up, under attacks designed to break it:
- **Exactness.** An independent checker that reads the corpus and computes BM25 itself (now
  `examples/verify.rs` in the kernel) agreed bit for bit on every query of every workload at 1M and
  2M Wikipedia rows and 5M MS MARCO passages: counts, and pruned top-k for k = 1, 2, 10, 100 and
  1,000 (30,060 top-k lists), plus query trees the lab never runs (13,575 lists). Also exact under
  25,920 adversarial cases of segments with different average lengths, across segmentations, under
  injected commit failures and crashes (558 commits, 513 failed ones, no model violation), and
  through merges and batched builds (byte-identical to one builder).
- **Safety.** Every `unsafe` block is sound; crafted or torn files panic on a bounds check and
  never read out of bounds.
- **The OR advantage is not the row order.** Given the same length order, Tantivy still takes
  3.2x the kernel's instructions on top-10 ORs and 4.5x on OR counts.
- **Threads.** On 4 threads the kernel scales 3.5-4.9x and Tantivy 2.9-3.9x.

Found and fixed (each with a test that fails without the fix):
1. **Ranked ANDs of stopwords** were 2-12x slower than Tantivy ("the of and": 8.1 vs 0.74 ms at
   1M): bound bytes don't prune common words, and every row of the intersection was scored. Rows
   whose tfs can't reach the threshold are now dropped first, as in ORs: 40.8M to 9.8M
   instructions per query on ten such queries (Tantivy 10.6M).
2. **A builder that panicked hung `build_file`.**
3. **Temporary files clobbered other files.** `merge_to` truncated and deleted fixed names in its
   scratch directory (a host's files, or another merge's: two merges sharing one wrote a corrupt
   segment); `build_file` deleted `<path>.parts`; a new `Collection` overwrote a host's `0.seg`
   and deleted its other `<n>.seg` files. Temporary files now live in directories of their own,
   and a collection refuses a directory that holds files named as its own.
4. **Python's `build` replaced a good index with a partial one** when a document raised.
5. **A commit could return an error after its commit point** (a cleanup failure), inviting a
   retry that duplicates rows; the same leftover made `open` fail.
6. **A lexicon over 4 GiB** (about 100M distinct ids or URLs) would have been read through wrapped
   u32 offsets; it is now refused.
7. **`merge` kept rows of a wrong-length exclusion bitset**; a crafted header could make the
   lengths and ids columns read twice as wide (widths are now in the header).
8. **A one-line slip in bound arithmetic passed all 39 tests** (one of four copies of the same
   computation); there is now one helper and a test that catches it. Bounds scaled for a segment
   much shorter than the collection were not capped, which turned row pruning off (48x the rows).
9. **The Tantivy baseline wrapped one-word queries in a one-clause `BooleanQuery`**, which counts
   by iterating postings; it now uses a `TermQuery`, as Tantivy's parser does.
10. Stale documentation, profiling knobs that changed the algorithm, a lab column that reported
   counts as checked, and x86 builds without POPCNT.

Confirmed, and not fixed (they shape the claims below):
- **Not state of the art.** Placed against the Search Benchmark Game through Tantivy as the
  common anchor, ranked OR sits between Lucene-BP and IResearch/infino, ranked AND behind every
  frontier engine, phrase counts level with Lucene; only union counts lead everything published.
  Cross-machine, so indicative only.
- **The Wikipedia size win is the row order.** Tantivy given rows in length order is 645 MB at 1M
  against the kernel's 698; the difference is about the 49.5 MB of bound bytes.
- **Totals hide the distribution.** On Wikipedia's AND and phrase sets Tantivy is faster on most
  queries; the kernel's totals win on a few heavy ones. At k = 100 and 1,000 Tantivy wins ANDs and
  phrases, and the OR lead falls to 1.8x and 1.4x.
- **Phrase top-10 compares different functions.** The kernel's scoring (phrase as AND of words)
  lets it skip position checks; Tantivy's (phrase frequency) doesn't. With equal work (counts)
  Tantivy is faster on Wikipedia.
- **Tantivy's pruned intersection loses to its own unpruned one on long ANDs**, so against
  Tantivy's better mode the span-AND lead is 2.8x, not 5.3x.
- **Cold cache.** The first query after opening is about 2.6x slower than Tantivy's (24 vs 9 ms); a cold
  first pass is level for ORs. All other numbers are warm.
- **x86 is a second-class target.** The hot loops are NEON; the scalar fallbacks cost 1.4-2.3x the
  cycles, measured on the M4 with them forced.
- **Work that grows with the collection.** A ranked AND visits every block of its rarest term, and
  a ranked OR reads every block byte of its common terms, whatever the threshold; extrapolated to
  TIN's 150M rows these phases would dominate.
- **No page advantage.** The pages a query touches are in TIN's published range, not below it.

## Limits and what comes next

What a database company would need before this could stand in for ParadeDB or TIN (from the
product critic's gap list, which the verifier confirmed):

- **A host.** There is no Postgres extension: no index access method, WAL, crash recovery
  through Postgres, MVCC visibility, VACUUM, replicas or planner integration. The kernel's design
  (segments as byte arrays, host ids, exclusion bitsets) is meant for one, but none exists.
- **Writes.** New rows are searchable only once a segment is built at `commit`; merges run inside
  commits and block adds; one process opens a collection.
- **Row order versus hosts.** Length order is worth 1.2-1.4x of the ranked work and the whole
  Wikipedia size advantage, but a host's filters and visibility maps come in its own row order:
  each query would have to permute them (O(rows)), or the kernel would give up length order.
- **Query language.** No proximity or slop, fields, boosts, ranges, min-should-match, facets or
  TIN's dense-term elision mode; other engines' syntax is read as words.
- **Analysis.** Two tokenizers and one stop list; no CJK segmentation, n-grams or ICU; the analyzer
  is not stored with an index, so a wrong one gives wrong results silently.
- **Scale and hardware.** Nothing ran above 5M rows or on x86 or Graviton; the figures for 150M
  rows are extrapolations. TIN and ParadeDB were not measured here at all.

Measured next steps, each with its own evidence above or in the notes:
- superblock bounds (one byte per 64 blocks) so ANDs and ORs skip whole stretches of every term,
  removing the work that grows with the collection;
- 4-bit bounds for terms in a quarter to a half of the blocks: 18-31 MB smaller for 1-5% more work;
- x86 SIMD paths (SSE4/AVX2) for the four NEON loops;
- storing the analyzer in the index; a TIN-compatible query grammar that refuses what it can't do;
- a same-machine run against Lucene, PISA, IResearch and ParadeDB, and the TIN benchmark's 150M
  Stack Exchange corpus on cloud x86 and ARM.

## Reproducing

Everything ran on one Apple M4 laptop (4 performance + 6 efficiency cores, 16 GB, macOS), with
the indexes memory-mapped from an external SSD and warm, and Rust 1.99.

```bash
# the kernel: bitbm25 repo, branch claude/fts-framework-e3d4ec
cargo test --release                                   # 61 tests, against a brute-force oracle
cargo build --release --example lab --example verify

# this repo: corpora and queries (ParadeDB's Wikipedia and its 302 query texts; MS MARCO passages
# with 500 dev queries; 300 TIN-style spans each), exported one document per line
uv run bench prepare paradedb:wikipedia && uv run bench prepare msmarco --docs 5000000
uv run python lab/export.py paradedb-wikipedia 5000000
uv run python lab/export.py msmarco-5000000 5000000

# indexes: the kernel's lab, and Tantivy through baselines/tantivy-native (one segment each)
lab build data/lab/paradedb-wikipedia.txt 1000000 indexes/lab/wiki-1m.v6.idx
tantivy-lab build data/lab/paradedb-wikipedia.txt 1000000 indexes/tantivy-native/wiki-1m
# ... likewise for 2M and 4,640,493 Wikipedia rows and 5M MS MARCO passages

lab/final.sh                                           # every table above, into research/results/
verify indexes/lab/wiki-1m.v6.idx data/lab/paradedb-wikipedia.txt 1000000 data/lab/paradedb-wikipedia.queries.tsv
```

Raw outputs are in `research/results/`; the critics' commands and outputs are in their reports.
