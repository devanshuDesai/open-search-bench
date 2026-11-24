# Round 2: independent verification of the product-lens findings

Verifier: independent, read-only on the kernel (engine/ at 4441791), engine-lex, engine-hl and the
Tantivy baseline. The reviewer's report is `research/critics/round2-product.md`; their probe is
`/Volumes/ExternalData/tmp-bitbm25-r2product/kernel/examples/probe.rs`. I checked that its `src/` is
byte-identical to `engine/src` (`diff -r -q`) and that the probe binary was built after the last edit
of probe.rs (03:24:55 vs 03:24:48). Any probe of my own is compiled in the scratch worktree
`engine-review-c` (its uncommitted edits are review counters behind the `count`/`scalar` features;
a default build is the 4441791 code). My outputs: `/Volumes/ExternalData/tmp-bitbm25-r2product-verify/`.

Machine state at start (03:31): load average 8.2 on 10 cores; two `lab build` jobs (another critic,
and an msm 2M build) and a `verify_real` run in parallel. Wall times are therefore noisy; I use
instruction counts and paired, alternating runs.

Verdict key: confirmed / partly / refuted / cannot_check.

## Verdicts (appended as evidence comes in)

### product-host-order: PARTLY (every number reproduces; the generalisations about filters and counts go too far)

Re-ran (outputs `stats.out`, `bench-alt.out`, `filter.out`, `vmcount.out` in my out dir):

- `lab-v5 stats`: length order 698.4 MB, the reviewer's added-order build 825.0 MB. Rows, terms,
  postings and tokens are identical (same corpus, positions on). +18.1%, and 825.0 / 720.1 = 1.146
  against Tantivy (`find indexes/tantivy-native/wiki-1m -type f` sums to 720,124,222 B). Most of the
  growth is positions (398.5 -> 501.4 MB, 9.99 -> 12.56 bits/token), then postings (267.5 -> 291.4 MB).
  Confirmed.
- Speed, alternating length / added / Tantivy x2, `bench ... 3`, load average 7-12. k-instr per query
  for top-10: or 1015-1016 / 1418-1424 / 3782-3798; and 909-910 / 1159-1163 / 1303; phrase 2282 /
  2702-2708 / 2407-2409, within 0.5% of the reviewer's. So +40% / +28% / +18% is confirmed. Pass 2
  (the quieter one) p50 ms: or 0.060 / 0.085 / 0.091; and 0.059 / 0.096 / 0.038 (2.5x; pass 1 2.8x);
  phrase 0.086 / 0.117 / 0.070 (1.7x; pass 1 1.9x). Every kernel pass `exact true`.
- What the finding leaves out: in added order the kernel is still 2x faster than Tantivy in total on
  top-10 OR (mean 0.121 vs 0.236 ms, 1418 vs 3782 k-instr). Counts are still about 8x faster (or count
  0.041 vs 0.357 ms). AND and phrase totals are close (AND mean 0.102 vs 0.084, phrase 0.231 vs 0.236).
  "OR is even" holds only for the median. The JSON verdict quotes only the medians where the kernel loses.
- Filter probe: length order, walking ids 3.27 ms (reviewer 2.95) at 1M and 19.3 ms (15.9) at 5M,
  against a 0.044 / 0.058 ms search. Confirmed as measured. But the same walk executes 17.6 M
  instructions in length order and 17.5 M in added order (0.91 ms, which is 20x the search too). So
  the walk is a per-row predicate pass whose cost is O(N) in any order. Length order adds cache-miss and
  misprediction time, and the need to permute a bitmap the host already holds in its own order.
- "every host filter or visibility map costs a pass over all rows on each query" is too general.
  (1) A delete set or visibility map changes far less often than queries run, so its translated
  excluded-rows bitset can be cached and patched per change instead of rebuilt per query. (2) Top-k
  visibility can be checked on the candidates, at O(k) heap checks. ParadeDB does exactly this
  ("iterative, expanding-window Sorted Access", `research/notes/paradedb.md:235`), and the kernel's
  Cursor exists for it. (3) A sparse filter costs O(N/64) to fill the words plus O(m) `row_of` lookups,
  not a pass over all rows. The O(N)-per-query cost is real for dense, ad-hoc, per-query filters.
- Visibility count probe (`probe vmcount`): per-row id + VM bit on the OR set took 102.3 ms total in
  length order and 103.4 ms in added order, with 7722 vs 7858 k-instr per query. So the per-row cost
  does not depend on row order; it is the cost of enumerating every match. My 102 ms equals Tantivy's
  unchecked Count (103-107 ms) rather than being slower (the reviewer had 127 ms). Tantivy hosted in
  Postgres (ParadeDB) also has to resolve visibility per match or per page, so comparing the kernel
  with a check against Tantivy without one is lopsided. The underlying point does hold: in ctid order
  a visibility map maps to row ranges cheaply, which is why ParadeDB moved to ctid-sorted segments
  (`paradedb.md:242-249`) and TIN keys postings by ctid. The project's own notes raise the same choice
  (`features.md:570-618`, "Idea 6").
- Net: C2/C3 are measured in the kernel's best row order, and a Postgres host that wants cheap
  visibility for COUNT would want ctid order. In that order the 1M index is 15% larger than Tantivy
  and AND/phrase medians lose. This is real and worth reporting. "every filter costs a full pass on
  each query" and "the count lead survives only if ..." overstate it.

### product-write-path: PARTLY (the structure is confirmed; the throughput figure measures this laptop's disk flush)

Code (4441791): `add` and `delete` take the writer mutex (`collection.rs:110`, `120`), and `commit`
holds it from line 128 to the end. Merges run inside `commit` (158-171); the authors' own comment at
158 says "merges run inside commit, blocking adds (not queries)". The policy has no size cap (168-171).
`merged()` (203-205) uses the in-memory `merge`. The streaming `merge_to` (`lib.rs:417`) is used only
by `build_file` (`lib.rs:596`). No query function takes a `Builder` (`SegView = (&Index, &[u64])`,
`lib.rs:190`). Rows become visible at commit, which is also TIN's rule ("rows searchable once
committed", `features.md` F5). All confirmed.

Re-run (`commits.out`): `probe commits msmarco 512000 1000`: p50 24.5 ms, p99 617 ms, max 3334 ms.
The max came at 43,000 rows with 4 segments, an I/O stall rather than a cascade. The cascades at 256K
and 512K rows took 1.17 s and 2.23 s (reviewer: 2.06 and 3.78 s): the same doubling, about 40% lower.
Peak footprint was 230 MB at 512K rows, the merged segment held in memory. 200 one-row updates
averaged 23.7 ms (42/s; reviewer 46/s). `probe pending`: 16,384 rows in 473 ms (Wikipedia) and 133 ms
(MS MARCO); reviewer 508 / 183.

What is overstated:
1. "One writer achieves 46 durable one-row updates/s" measures the flush on this machine, not the
   design. Rust's `File::sync_all` issues `F_FULLFSYNC` on Apple platforms, and `replace_file`
   (`lib.rs:142-153`) calls it twice: on the file, then on the directory. On this external APFS SSD,
   one such durable replace takes a median 10.0 ms with F_FULLFSYNC and 0.18-0.41 ms with plain fsync
   (`fsync.out`; script `scratchpad/fsync_cost.py`). 200 one-row updates took 4.3-9.7 s of wall time
   but only 0.53 s of CPU (user 0.04-0.05 s, sys 0.48-0.49 s, `updates-cpu.out`), so about 90% of each
   update waits on the flush. Batched, the same Collection commits 1,000 rows at p50 24.5 ms, about
   40K durable rows/s. TIN's ~450 updates/s is Postgres WAL on server hardware (`oltp.md:31,257`), not
   a like-for-like number. "No group commit" is literally true, since concurrent `commit()` calls
   serialize. But rows added by many threads before one `commit()` share it, so a host can batch.
2. The 16,384-row rebuild (183-508 ms, "4,000-10,000x a query") prices a design the Collection does
   not use: rebuilding a 16K-row buffer on every change, which is the uncommitted Postgres draft's plan.
   A Collection commit builds only the rows added since the last commit.
3. The linear extrapolation (about 37 s at 5M, about 19 min at 150M) is labelled as such. At 150M it
   is moot: at 230 MB per 512K rows, the in-memory merge would need on the order of 67 GB of RAM
   first. That is a stronger form of the reviewer's own RAM point.

### product-collection-host: CONFIRMED for (a), (c), (d), (e); (b) partly

- (a) Re-ran `probe readers`: "child: Collection::open failed: collection is open elsewhere
  (WouldBlock)", then the child opens it once the writer has closed. `collection.rs:68-69` is an
  exclusive `try_lock` with no read-only path; `read_del` (256) and the MANIFEST parsing (71-95) are
  private. Confirmed.
- (b) `new_builder()` (241-244) fixes `Analyzer::whitespace()` and `Params::default()`. Confirmed for
  k1/b: there is no way to change them. "Cannot use the standard analyzer, stemming, stopwords" is
  overstated. `add` documents its input as "pre-tokenized: whitespace-separated terms" (107), so a host
  can pass `Analyzer::parse("standard stem=english")?.terms(text).join(" ")` and query with
  `Query::parse(&that_analyzer, ..)`. Pre-analysis works (with the stopword-gap caveat below); the
  Collection just doesn't do or record it.
- (c) "Ids of rows not yet committed are reused after a crash" is the code's own doc (107-108), and
  ids are assigned in `add` (111-113). Confirmed.
- (d) The MANIFEST is the header, `next_id`, `next_file` and one line per segment (183-186). There is
  no slot for host data, so (c) cannot be made crash-consistent through the API. Confirmed.
- (e) Python `Collection.top_k` / `count` take `terms` only (`lib.rs:765-779`). Re-ran
  `e2_analyzer.py`: "unexpected keyword argument 'query'". Confirmed.

### product-query-semantics: CONFIRMED (the code documents part of it, and C1's pruning claim is unaffected)

- Re-ran `probe parse` on the reviewer's strings plus a few of mine; the outputs are identical
  (`semantics-all.out`). The TIN side, checked against the primary docs
  (planetscale.com/docs/postgres/search/tinql and .../reference/indexes, fetched 2026-11-21):
  juxtaposition is AND; `*` alone matches all; `wi-fi` is searched as `"wi fi"`; `NEAR/N`, `THEN/N`,
  `^N`, `"a b"~N`, `AT LEAST N OF [..]` and `A TO B` are operators; `position_gaps` defaults to
  `preserve`. Every comparison the reviewer made holds.
- One more silent case of my own: an unclosed quote, `"unclosed`, parses to `Term("unclosed")` with no
  error. Real errors exist only for a bare NOT and for dangling operators.
- In fairness: the grammar is documented (`query.rs:42-46`: "Adjacent words are ORed ... `wi-fi`
  becomes their AND"), and `features.md` A3 calls the OR default "a dialect difference". So this is
  undocumented-to-the-user, not hidden. `title:apple` is one term under TINQL too: `:` is allowed in
  TIN terms, and UAX#29 treats `:` as MidLetter. That example differs only from Tantivy syntax.
- Stopword gaps: re-ran `probe semantics`; `Phrase(["bank","america"])` matches docs 0-3, as
  reported. `Builder::add` (`seg.rs:1685-1689`) numbers positions over the emitted terms;
  `analyzer.rs:104-106` drops stopwords with `continue`; the oracle's phrase check (`query.rs:102`)
  uses the same windows. Tantivy 0.27 keeps gaps: positions are assigned per token by the tokenizer
  (`simple_tokenizer.rs:44`), `StopWordFilterStream::advance` skips tokens without renumbering, and
  the query parser builds phrases from token positions (`query_parser.rs:1048-1053`). Confirmed.
- Scope: this only arises with `stop=<lang>`, which no benchmark index uses (they are `whitespace`
  on normalized text). "Phrases are exact" in C1 means pruned = exhaustive under the kernel's own
  analysis, and that still holds. The finding is about semantics, not about the exactness claim.

### product-analyzer-not-stored: CONFIRMED (deliberate, but neither of the crate's own hosts stores it)

The header (`seg.rs:1104-1106`) holds k1, b, block shift, flags (order, positions), rows, total length
and terms; no analyzer. Python `Index.open(path, analyzer = "whitespace")` (`lib.rs:682-686`) says
"The analyzer isn't stored in the file". Re-ran: built with `standard stem=english`; 'Running'
matches [0, 1] with the right analyzer and [] with `whitespace` or plain `standard`, with no error.
Python gives `[] count 0` vs `[0, 1] count 2`. The design is deliberate (`analyzer.rs:1-2`: "The host
stores the analyzer's text form ... with its index"), but the crate's own hosts don't do it: Python
defaults on open, and the Collection hard-codes whitespace. A silent wrong answer on a mismatch is a
real usability defect.

### product-format-lockin: CONFIRMED as facts; "major" overstates it, and the branch part goes away on merge

Re-ran (`format.out`): `lab-v5 stats` on `wiki-1m.v3.idx` and `wiki-1m.q4b.idx` refuses versions 3
and 4; the lex lab refuses v5. The version history from `git rev-list --reverse 4441791`:
v1 cb7f91a 11-17 17:51, v2 325c111 11-18 00:32, v3 7c3d99d 11-20 22:48, v4 9bf7ba4 11-21 02:39,
v5 4441791 11-21 02:56. v3 to v5 is 4 h 08 min ("within four hours" is 8 minutes short), and five
versions span 3.38 days. `seg.rs:1325-1327` accepts only `VERSION`. Cargo.toml: 0.1.0,
`publish = false`. All confirmed.
Caveats. No claim (C1-C7) asserts format stability; churn in a pre-0.1 research kernel is expected,
so this is a readiness note rather than a major defect. "The kernel and branches cannot open each
other's indexes" is true of the branch heads only. The reviewer's own trial merge of highlight onto
4441791 (`/Volumes/ExternalData/tmp-bitbm25-r2product/clone`, branch `trial-hl`) has
`const VERSION: u32 = 5`, so a merged product reads and writes v5. "A Collection stores no source
text" is true.

### product-branch-features: PARTLY (some of it is stale, and two code states were mixed)

- Confirmed: none of prefix/wildcard/fuzzy/regex/highlight is in the measured kernel; both branch
  heads have `VERSION = 3` (`engine-lex/src/seg.rs:929`, `engine-hl/src/seg.rs:929`); expansions are
  an OR of BM25-scored terms (`engine-lex/src/lib.rs:236-262`), whereas Tantivy's `AutomatonWeight`
  scores with `ConstScorer::new(doc_bitset, boost)` (tantivy-0.27.0 `src/query/automaton_weight.rs:110`,
  used by `FuzzyTermQuery` and `RegexQuery`). Re-ran the current lex lab (`lex-expand.out`):
  `inter*` 2277 terms, `comp*` 1398, `colour~2` 258 (11 ms); `th*`, `*ing` and `a*` refused "past
  8192 terms".
- Stale: "the lex head a11c93a fails two of its own tests". The branch moved after the report
  (written 03:26): 7e169f3 "Split query text in linear time" at 03:26, a1d9d44 "Query text: read
  pattern syntax as typed" at 03:27, then 59e52b7, 8b7cacc and b2bb8c7 by 03:34. At b2bb8c7, exported
  with `git archive` into `engine-review-c/vp-lex` and run with `cargo test --offline --lib`:
  "47 passed; 0 failed". Both tests exist (`src/query.rs:671`, `:922`) and pass by name
  (`lex-head-tests.out`). I did not re-run the merge onto 4441791 at b2bb8c7.
- Wrong about a11c93a: in held_up, "I first suspected lex had no expansion cap; it does". At a11c93a
  there is no cap: `git grep -E 'MAX_TERMS|MAX_PATTERNS|8192|1 << 13' a11c93a -- src` is empty. The
  cap (`MAX_PATTERNS = 16`, `MAX_TERMS = 1 << 13`) arrived in 59e52b7 at 03:29, whose message says
  patterns "were expanded without bound ... 1.34 GB for eight [`*`] on Wikipedia 1M, so 200 bytes of
  query text could have the host killed for memory" and "apple AND c*" counted for 24 s. The
  reviewer's cap evidence (`out/lex-expand.out`, 03:22) came from the engine-lex worktree binary,
  built from then-uncommitted code, while their test results came from a11c93a. Their first
  suspicion was right for the commit they named.
- Not raised by the reviewer: even within the cap, 59e52b7's message says "8,192 terms cost about
  two seconds per million rows under an AND". That is the authors' own number; I did not measure it.

### product-structured-search: PARTLY (the missing features are confirmed; "cannot be built on top" is refuted)

- Confirmed: the public API (`lib.rs:190-274, 411-503`; `seg.rs:1114-1371`; `collection.rs:212-238`)
  has no columns, range filters, ORDER BY a column, facets, aggregations beyond count, fields or JSON.
  C7 already disclaims fields, facets and columns. There is no direct `score(row, query)` or
  explain. `Cursor::next` reruns `top_k` with k doubled (`lib.rs:264-269`), and its doc says reading n
  hits costs "two to four times one top-n, measured" (`lib.rs:243-244`).
- Refuted: "an exact top-k of a sum needs each row's score on demand, which the kernel does not offer",
  and with it "Neither can TIN's model ... be built on top". The excluded-rows bitset already gives
  exact scores for any candidate set: exclude every other row and run `top_k` with
  k = |candidates|. The statistics include excluded rows (`lib.rs:193-195`), so the scores are those
  of the unfiltered index. Probe `engine-review-c/vp-kernel/examples/score_rows.rs` (a clean
  `git archive 4441791`), on 100K Wikipedia rows (`score_rows.out`):
  `Or([american, history])`: 23729 matches, 642 candidates; `And([the, war, of])`: 6649 matches,
  180 candidates; `Phrase([united, states])`: 6708 matches, 182 candidates. In every case the ids and
  f32 bits equal those of `top_k_exhaustive` on the whole index. Also, `top_k` with k >= the count
  returns every match with its exact score. So a host can compute TIN's per-column sum exactly:
  intersect or union the per-column matches, score each column's candidates by exclusion, add, and
  take the top k. Sorted access alone (Fagin's NRA over Cursors) also gives an exact top-k of a sum.
  What is missing is efficiency, roughly O(matches) per column plus an O(N/64) bitset, not
  possibility. The same goes for "none of ParadeDB's covering-index features can be built on top":
  host-side filters and facets work through the bitset and `for_each_match`, at O(matches) or
  O(N/64) cost, just with no pushdown.

### product-analysis-coverage: CONFIRMED

Re-ran `probe analyzers` (`semantics-all.out`); every refusal and term list matches the reviewer's.
`analyzer.rs:36-117` is the whole surface: `whitespace` (ASCII split, case kept) or `standard`
(UAX#29, lowercase, at most one `stop=` and one `stem=` language out of 18, then NFKD fold). One
nuance: "Japanese splits into single characters" holds for kanji and hiragana; katakana runs stay
whole (`タワー`). Not claimed anywhere in C1-C7, so "minor" is right.

### product-observability: CONFIRMED (one nuance)

`lab.rs:1`: "Introspection for experiments ... Not part of the API"; `lib.rs:31-32` `#[doc(hidden)]`.
Cargo.toml has no log/tracing/metrics dependency. `verify()` compares section CRCs only
(`seg.rs:1371-1379`); `open`/`from_bytes` check only the header and section sizes (`seg.rs:1332-1366`).
Python returns ids only (`lib.rs:717, 771`) and exposes `Index`, `Collection` and `build` only
(`lib.rs:790-810`). Nuance: `Index::rows`, `size_bytes`, `params`, `order` and `has_positions` are
public, so a minimal statistics surface exists; per-term and per-form statistics are lab-only.

### product-framing: CONFIRMED as facts; the tally is slightly low, and C7 already concedes the host

- No Postgres code: re-ran the pgrx search with build directories pruned
  (`find /Volumes/ExternalData/repos \( -name target -o -name node_modules -o -name .git -o -name .venv \) -prune -o -name Cargo.toml -print | xargs grep -l pgrx`):
  the only hits are `_ext/paradedb/**` (third-party). In `/Volumes/ExternalData/repos/bitbm25`, no
  branch tip (main, claude/fts-framework, -highlight, -lex, -merge, pg-extension-design) has a
  `.sql`, `.control` or pg-named file. The only Postgres artifacts are design commit 8fa24b8 ("Design:
  core engine seams for Postgres and analytics hosts") and the untracked
  `bitbm25-pg-design/docs/superpowers/specs/2026-11-20-postgres-extension-design.md` ("Status: draft
  for approval, 2026-11-20"). Its round-1 non-goals are exactly as quoted: phrases and positions,
  prefix/wildcard/fuzzy/regex, boosts, elision, highlighting, parallel build and scan. The spec is
  also stale against the kernel: it says positions "come next", but v5 already has them.
- The matrix has exactly 120 rows (A38, B15, C22, D13, E13, F19). The reviewer's HOST-only list is
  the matrix's own (`features.md:326`, 17 rows, F1 included). The "38 present at least in part" is
  defensible but not applied evenly. The reviewer counts B2 ("build time only") and C7 ("one list") as
  partial, so by the same standard these are partial too: C4 (case folding, always on in
  `standard`), C5 (accent folding, always on), C9 (position gaps: v5 has positions, numbered like
  TIN's `collapse` mode; the matrix's "no positions" is stale) and F7 (excluded bitset, `row_of`,
  segments more than 1/5 deleted rewritten at commit). That makes about 42 of 120. "The P0
  operational rows F2 and F5-F9" is a little off: F9 (physical replication) is P1.
- Scope: C7 already says a Postgres host is NOT claimed, so the finding refutes the goal sentence,
  not a claim C1-C7 makes. The new information is the size of the gap: roughly a third of the
  project's own matrix exists even in part, and nothing that needs a database host does.
  "Critical" is right for the goal, and irrelevant to C1-C6 as stated.

## Summary

| finding | verdict | in one line |
|---|---|---|
| product-framing | confirmed | No Postgres code anywhere (pgrx only in `_ext/paradedb`); tally about 42/120 rather than 38; C7 already disclaims the host |
| product-host-order | partly | 825.0 MB and +40/+28/+18% instructions reproduce; "every filter costs a full pass each query" and "count lead needs heap order" overreach; OR stays 2x faster than Tantivy in total even in added order |
| product-write-path | partly | Inline, uncapped, in-memory merges under the writer lock confirmed (cascades 1.17 s / 2.23 s at 256K / 512K); 46 updates/s is F_FULLFSYNC-bound (0.53 s CPU per 4.3-9.7 s wall) |
| product-collection-host | confirmed | One process per Collection, no read-only open, ids reused after crash, no commit payload, Python takes word lists; "cannot use standard analyzer" overstated (pre-tokenize) |
| product-query-semantics | confirmed | Every parse output reproduces; TIN semantics checked against PlanetScale's docs; stopword gaps collapse where TIN and Tantivy preserve; C1's pruning exactness unaffected |
| product-analyzer-not-stored | confirmed | Silent empty results on mismatch; deliberate per `analyzer.rs:1-2`, but neither Collection nor Python stores it |
| product-format-lockin | confirmed | One readable version; v3-v5 in 4 h 08 min; severity overstated for a 0.1.0 unpublished crate; a merged tree is v5 |
| product-structured-search | partly | Missing features confirmed; "cannot be built on top" refuted: exact per-row scores via the excluded bitset match exhaustive bit for bit |
| product-branch-features | partly | Not in kernel, BM25-summed expansions, `th*` refused: confirmed; "a11c93a fails two tests" stale (b2bb8c7: 47/47); cap evidence came from uncommitted code |
| product-analysis-coverage | confirmed | Reproduces exactly |
| product-observability | confirmed | Reproduces; a minimal public stats surface exists (`rows`, `size_bytes`) |

## What the reviewer missed or got wrong (extra)

1. Mixed code states on the lex branch: the cap evidence came from a worktree binary built from
   uncommitted code, while the test evidence came from a11c93a, which had no cap at all ("1.34 GB for
   eight `*`", per 59e52b7's message). The branch head now passes every test.
2. Exact per-row scoring exists via the excluded-rows bitset (`score_rows.rs`, bit-identical on OR,
   AND and phrase).
3. Durable one-row commits are flush-bound on macOS: Rust's `sync_all` is F_FULLFSYNC, about 10 ms
   per durable replace on this SSD against 0.2-0.4 ms for fsync. Don't compare 46/s with TIN's
   server number.
4. The per-row visibility probe shows no row-order effect (7722 vs 7858 k-instr per query); my run
   puts it level with Tantivy's unchecked Count, not slower.
5. Supporting the reviewer: Tantivy's 720 MB index is not length-sorted (doc ids follow
   indexing), and ParadeDB moved to ctid-sorted segments for visibility shortcuts
   (`paradedb.md:242-249`). So 825 vs 720 MB is the like-for-like row-order comparison, and the
   kernel's size lead in C2 comes from length reordering.
6. One more silent parse: an unclosed quote, `"unclosed`, becomes `Term("unclosed")`.
7. The Postgres draft plans to store the analyzer text form in the metapage
   (`2026-11-20-postgres-extension-design.md:212-213`) and to replace the grammar with a TIN subset
   that refuses what it does not support (173-174, 413, 446). Both are plans, not code, and the
   spec predates v5's positions.

## Noise

Load average 5.3-12.6 during my runs; two `lab build` jobs and another verifier were running.
Instruction counts repeated within 0.5% between passes. Wall-time means moved up to 1.5x between
passes (for example, added-order phrase top-10 0.352 vs 0.231 ms). Commit latencies varied up to
3.3 s on single commits from I/O contention.
