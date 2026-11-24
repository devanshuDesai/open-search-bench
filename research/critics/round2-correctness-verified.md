# Round 2, correctness critic: independent verification

Verifier's notes on `round2-correctness.md` (kernel commit 4441791). Read-only trees untouched
(`git -C engine status` is clean). The scratch `engine-review-a/src` differs from 4441791 only by
`#[path]` test includes: the reviewer's in lib.rs and collection.rs, and one of mine at the end of
seg.rs (`round2/verifier_lex.rs`, `#[ignore]`d); checked with `cmp` and `git diff`. `$S` below is my
scratchpad (`/private/tmp/claude-501/-Volumes-ExternalData-repos-open-search-bench--claude-worktrees-fulltext-search-framework-e3d4ec/e458bdfa-16e5-43dd-bb2b-eb4d8c15dfaf/scratchpad`).
Nothing here depends on wall-clock timings. Written as I go.

Verdicts: 1 confirmed (severity overstated), 2 confirmed, 3 confirmed (contrived trigger; its
"77 of 558" is self-inflicted by the test), 4 partly ("brings back deleted rows" overstated),
5 confirmed and reproduced. The reviewer's "C1 held up" also held up under re-runs (wiki-1m, msm-5m,
all synthetic suites) and a mutation test of the oracle. Extras at the end.

## Finding 1 (correctness-lab-exact-column): CONFIRMED, severity overstated

- `engine/examples/lab.rs:176-177`: `let exact = mode == "count" || qs.iter().take(50).all(|q| top_k(..) == top_k_exhaustive(..))`.
  Count rows print `true` with no check at all.
- Re-run: `indexes/lab/lab-v5 build data/lab/paradedb-wikipedia.txt 20000 $S/w20k.idx` then
  `indexes/lab/lab-v5 bench $S/w20k.idx data/lab/paradedb-wikipedia.queries.tsv 1`: all 12 rows print
  `true`, the six count rows included.
- `top_k_exhaustive` is `search(.., prune=false)` (lib.rs:201, 227): the same `prepare`, `Plan`,
  `locate`, `adjacent`, `score`, `TopK`. It is not even independent of the bounds: with prune off,
  `ranked` still skips every block whose summed bound units are 0 (`next_reaching(acc, at, 1)`,
  scan.rs:486), `locate` treats a term whose bound byte is 0 as absent (scan.rs:299), and `lead_block`
  returns on a 0 bound byte (scan.rs:727). So a wrongly-zero bound byte would fool both sides. The
  reviewer's "can only catch pruning errors" is, if anything, generous.
- Caveat against the reviewer: the author's description of the lab already says the column means
  "pruned top-k == exhaustive on the first 50 queries", so the top-row half was disclosed. What is
  misleading is the six count rows, and C1's wording ("the lab's exact column on every workload")
  read as covering counts and phrases. C1 itself is true (reviewer's corpus oracle, and my own spot
  check below), so this is an evidence-quality problem, not a correctness bug: I would call it
  moderate, not major.

## Finding 2 (correctness-build-file-worker-panic-hang): CONFIRMED

- Re-run: `cd engine-review-a && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --lib build_r2 -- --nocapture`
  -> `[r2-build] a worker panics: build_file has not returned after 30 s (hung)`; `some_workers_fail` ok.
- Reasoning is airtight: the `Receiver` lives in a `Mutex` owned by `build_in`'s frame (lib.rs:539),
  so it is never dropped while the feeder runs; a panicking worker never sets `failed` (only an
  `Err` does, lib.rs:557); once every worker is dead the bounded queue (capacity `threads`, lib.rs:538)
  fills and `send` (lib.rs:581) blocks for ever, so the scope never reaches `join` (lib.rs:590).
- Narrowing: through `build_file` (64 MB batches, lib.rs:509) it hangs only if the input is more
  than about 2 x threads batches (each dead worker took one, the queue holds `threads`), i.e. more
  than about 2 x threads x 64 MB of text (512 MB at 4 threads). With less, the feeder finishes,
  `join` panics ("workers don't panic", lib.rs:590) and the panic propagates. The reviewer's test
  calls the private `build_batched` with 1,000-byte batches; see below for the public API. All
  workers must panic: in practice a panicking builder closure, or a kernel panic every batch hits.
  Also: after a panic `<path>.parts` is left behind (lib.rs:524-525 never reached). Minor is right.
- Through the public API (my test, `engine-review-a/tests/verifier_build_panic.rs`):
  `cargo test --test verifier_build_panic -- --nocapture --test-threads=1` ->
  `build_file, panicking builder, 1 MB, 1 thread: Some(true)` (panic propagated) and
  `build_file, panicking builder, ~210 MB, 1 thread: None` (hung after 40 s). Both runs left an
  empty `<path>.parts` directory in $TMPDIR (removed by hand afterwards).

## Finding 3 (correctness-commit-error-after-commit-point): CONFIRMED, contrived trigger

- Re-run: `cargo test --lib collection_r2::an_error_after_the_commit_point -- --nocapture` ->
  `commit: Some("Operation not permitted (os error 1)"); rows visible after it: 1; next commit:
  Some(PermissionDenied); reopen: Some("Operation not permitted (os error 1)")`, then 1 row visible
  once the directory is removed.
- Code: MANIFEST replaced (collection.rs:187), staged/pending cleared (188), snapshot published (189),
  then `remove_unreferenced(..)` is the return value (191), with `?` on the first `remove_file` error
  (279); `open` calls it too (97).
- Against the reviewer: (a) the trigger is a directory carrying a name the collection owns; on
  Unix `remove_file` of a regular file in a writable directory does not otherwise fail, so this is
  rare. (b) The "77 of 558 commits" in the failure-injection run are self-inflicted: that test blocks
  commits by creating directories `<n>.seg.tmp`/`<n>.del.tmp` for 60 numbers ahead
  (collection_r2.rs:81), and a commit that does not use those numbers then fails to remove them. It
  is the same trigger counted 77 times, not independent evidence. (c) "*.tmp" is imprecise: only
  `<n>.seg[.tmp]`, `<n>.del[.tmp]` and `MANIFEST.tmp` are touched (collection.rs:270-274).
  (d) A caller that follows the doc (retry `commit` on Err) does not duplicate anything; only a caller
  that re-adds rows does. The real defect is that Err is ambiguous (committed or not).

## Finding 4 (correctness-merge-unchecked-exclusion-bitset): PARTLY

- Re-run: `cargo test --lib merge_r2::degenerate_merges -- --nocapture` -> `merge returns Ok(136)
  rows` for a 1-word bitset on a 200-row segment; `count` refuses it (InvalidInput).
- Code: `prepare` checks the length (lib.rs:377-378); `merged` does not, and reads a missing word as
  live (lib.rs:428). True.
- Overstated: "silently brings back excluded (deleted) rows". Rows past the end of a short bitset
  are not marked excluded by it; reading them as live is the natural meaning of a lazily sized
  bitset, so whether they "come back" depends on what the host meant. Within the crate no short
  bitset can arise: `Collection` always allocates `rows.div_ceil(64)` words (collection.rs:148) and
  `read_del` checks the length (259). The true, narrower statement: `merge`/`merge_to` skip the
  validation the query entry points do, so a malformed bitset is accepted silently instead of being
  refused. A too-long bitset is likewise accepted by merge and refused by queries.

## Finding 5 (correctness-lexicon-u32-offsets): CONFIRMED, and reproduced

- Code: `LexWriter::heads: Vec<u32>` filled with `self.bytes.len() as u32` (seg.rs:1009, 1018), a
  wrapping cast; `Index::lex_heads: Arr<u32>` (1034) is what is written to the file (section 0,
  1282/1600). `Meta::read` packs an inline term's position offsets as `(*pos as u64) << (32 * i)`
  (170) and `postings_sized` reads them back as `m.pos as u32 as usize` and `(m.pos >> 32)` (1226).
  No size check in `LexWriter::push`, `Assembler::term`, `finish` or `finish_file`; `Builder::add`
  checks rows and distinct terms only (1679, 1698).
- Reproduced cheaply (`engine-review-a/round2/verifier_lex.rs`, included from the scratch
  `src/seg.rs` by one `#[path]` line, `#[ignore]`d): the real `Assembler`/`LexWriter` appends two
  terms after a 4 GiB lexicon prefix (lazily zeroed memory, so peak RSS 3 MB):
  `cargo test --lib verifier_lex -- --ignored --nocapture` ->
  prefix 0: `lookup(alpha) found: true, count(alpha) = 1, count(beta) = 3, top_k = [(10, 1.20..), (11, ..), (12, ..)]`;
  prefix 4 GiB: `lexicon 4294967317 bytes, group starts [0]`, `lookup(alpha) found: false,
  count(alpha) = 0, count(beta) = 0, top_k(alpha OR beta) = []`. The zero prefix stands in for
  earlier entries; with real ones, wrapped starts land mid-entry (garbage metas or a panic).
- Reviewer's numbers check out (`lab-v5 stats`): lexicon 25.9 MB / 1,722,764 terms (wiki-1m),
  38.0 MB / 2,526,147 (wiki-2m), 18.7 MB / 1,261,348 (msm-5m): 15.0, 15.0, 14.8 bytes a term, so
  ~285M terms per segment. Sharper than the reviewer put it: `Builder::add` documents and enforces a
  limit of 2^32 - 1 distinct terms (seg.rs:1676-1677, 1698), about 15x more than the format can
  hold, so the limit it checks is not the one that binds. The inline-position truncation is a second,
  separate path: `TermIter` (used by every merge, lib.rs:453) reads the lexicon sequentially without
  the group starts, so a merge would read inline terms' positions from wrapped offsets. Minor
  (far beyond the benchmark data) but a silent wrong-answer bug, not a refusal.

## The reviewer's "C1 held up": re-checked

- Real data, reviewer's corpus-scan oracle, re-run by me:
  `engine-review-a/target/release/examples/verify_real indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.txt 1000000 data/lab/paradedb-wikipedia.queries.tsv`
  -> 1,806 queries, `9030 top-k lists and 1806 counts checked; 0 mismatches` (42 s, 344 MB RSS).
  Token total 319,247,745 = the index's (`lab stats`). Same tool on msm-5m
  (`... msm-5m.v5.idx data/lab/msmarco-5000000.txt 5000000 data/lab/msmarco-5000000.queries.tsv`):
  2,400 queries, `12000 top-k lists and 2400 counts checked; 0 mismatches` (135 s, 527 MB RSS).
  I did not re-run wiki-2m, the trees or the SPLIT/EXCL run.
- In-crate suites re-run (`cargo test --lib -- merge_r2 collection_r2::collection_with_failing_commits
  --nocapture --test-threads=2`, 238 s, 65 MB RSS): the collection run repeats exactly ("558 commits
  reached the MANIFEST (77 of them returned Err afterwards), 513 failed before it (130 followed by a
  crash), 160 plain crashes", 3,370 queries, 0 failures); merges byte-identical (240 / 240 merge_to /
  140 / 240 excluded / 148 mixed positions refused / 70 mixed orders); "160 builds, 110 of them in
  more than one batch: all byte-identical" (C4's byte-identical output holds).
- Synthetic suites re-run (`cargo test --test review_r2 --test review_r2_hostile --test review_a_fuzz
  --test review_a_adversarial --test review_a_manyterms --test review_a_robust -- --test-threads=2`,
  2 min 50 s): adversarial 6/6, fuzz 8/8 (58,410 queries), manyterms 5/5, robust 6/6, review_r2 3/3
  (450 + 1,386 + 9,967 queries, 0 failures), hostile 1/1; output as the reviewer reported. The
  quarter threshold is visible in the planted terms: on 257 blocks, terms in 65 blocks keep bound
  bytes and terms in 64 do not.
- I read `examples/verify_real.rs` end to end: it uses the crate only for `Query`, `Index::open`,
  `count`, `top_k` (and `build_file` for SPLIT). Tokens are `split_ascii_whitespace`, which is what
  `Analyzer::whitespace` documents (analyzer.rs:40). df, n, avgdl, idf (f64 then f32), c0/c1/k1p1 in
  f32, per-term f32 in the kernel's operand order (`idf*tf*k1p1/(tf+norm)`, cf. scan.rs:381), f64
  sum, one rounding, ties to the lower id, phrases as contiguous windows of term ids. It sums in the
  kernel's plan order (sorted words for or/and, first appearance for phrases and trees, as
  `Query::positive_terms` walks them), so even inexact f64 additions would agree.
- The oracle has teeth (my mutation test). Indexes built with `lab-v5 build` from altered copies of
  the 20,000-line prefix, checked against the unaltered text:
  - unaltered: 0 mismatches;
  - words 3 and 4 swapped in 1,978 rows (same tokens, tfs, lengths): only span-phr flags,
    `6 count mismatches, 20 top-k mismatches`; or/and/span-or/span-and 0 (as they should be);
  - one extra token in one row (avgdl moves): 4,653 mismatches across every kind.
  So 0 mismatches on the real indexes means something.
- The synthetic oracle (`tests/common/mod.rs`) is independent of the crate too: its own boolean
  evaluator (`World::matches`), df/idf/avgdl, f32 per-term score, f64 sum, plus an f64 textbook
  score it self-checks against (2e-5). It compares count, for_each_match (set and order),
  top_k, top_k_exhaustive and Cursor.

## Extra: what the reviewer missed

1. The unit-test half of C1's evidence, read closely. The 39 tests exist (analyzer 3, lib 20,
   collection 4, bits 3, query 7, seg 2). As worded ("pruned equals exhaustive"), they test C1
   directly: `check_query` asserts `top_k == top_k_exhaustive` bit for bit (engine/src/lib.rs:990).
   But their independent brute-force oracle is compared only at k = 10 and only to a 1e-5 relative
   tolerance (lib.rs:991-999: each returned row's oracle score >= the k-th x (1 - 1e-5), each score
   within 1e-5), and ties to the lower id only in three hand-built cases (lines 1071, 1454, 1467).
   No kernel test compares f32 bits with an independent reference (no `to_bits` anywhere in them);
   the closest is `block_bounds_never_underestimate` (1328), which checks every bound against every
   row's score. Bit-exactness against an independent spec rests on the reviewer's oracles, which I
   re-ran.
2. The lab's exhaustive reference shares the bound bytes too (see finding 1): with prune off,
   blocks whose summed bound units are 0 are still skipped, and a term whose bound byte is 0 in a
   block is treated as absent there. So on the real indexes it cannot catch a bound byte that is
   wrongly 0 (the synthetic `block_bounds_never_underestimate` would, on its corpora).
3. Phrases are exact as match sets, but they are not scored as Tantivy or ParadeDB score them.
   query.rs:3-5 documents the kernel's rule: a phrase match scores the sum of its words' term BM25
   (word tfs). Tantivy 0.27 scores a phrase as BM25 of the phrase count with the words' idfs summed
   (tantivy-0.27.0 in the cargo registry: src/query/bm25.rs:121-126; phrase_scorer.rs:458-466
   computes the full phrase count whenever scoring is on, 622-627 scores it). So top-k for phrase
   queries is a different ranking from
   ParadeDB's, and C3's top-10 phrase timings compare different work: the kernel scores by word tf
   and reads positions only for rows that would enter the top k, stopping at the first adjacency
   (scan.rs:765-773), while Tantivy reads positions for every candidate. Phrase counts are like for
   like. This is outside a strict correctness lens, but it qualifies "phrases are exact" and the
   phrase rows of C3.
4. Finding 5 understated: the limit `Builder::add` checks (2^32 - 1 distinct terms) is about 15 times
   what the format can hold, and the merge path (`TermIter`) mis-reads inline positions past 4 GiB on
   its own, without using the group starts.
5. Finding 2: `<path>.parts` is left behind after a worker panic, even when the panic does propagate.
