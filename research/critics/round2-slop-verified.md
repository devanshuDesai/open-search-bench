# Round 2, slop lens: independent verification of the reviewer's findings

Verifier's scratch copy: `engine-review-c/verify-slop/` = `git -C engine archive 4441791 | tar -x`, plus the
reviewer's `src/slop_tests.rs` and `examples/slop_check.rs` copied in unchanged and `#[cfg(test)] mod slop_tests;`
appended to src/lib.rs (diffed: identical to `engine-review-slop/src/lib.rs`). `engine-review-c` itself holds another
agent's uncommitted instrumentation, so nothing there was touched; `engine-review-slop/` sources were diffed against
4441791 and are clean apart from the same `mod slop_tests;` line. No READ-ONLY tree was modified.
All cargo runs: `CARGO_HOME=/Volumes/ExternalData/XDG/cargo`, `TMPDIR=engine-review-c/verify-slop/tmp`.

Machine: several other verifiers were running benchmarks and builds at the same time (engine-review-a verify_real,
engine-review-b tantivy-lab2, a probe in /Volumes/ExternalData/tmp-bitbm25-r2product), so any wall-clock time below is
only indicative.

Baseline: `cargo test --offline -q -- --skip slop_tests` -> `39 passed; 0 failed; ... 9 filtered out; finished in 9.15s`.

## Verdicts (appended as each is checked)

### slop-foreign-files: PARTLY (part a confirmed and the serious one; b true but contrived; c behaviour true, "test name says the opposite" refuted)
Re-ran the reviewer's tests on my clean copy (`cargo test --offline -q slop_tests::<name> -- --exact --test-threads 1 --nocapture`):
- `merge_to_deletes_the_callers_files`: passes (host files `post`, `pos` gone). Code: lib.rs:415-418 documents `scratch`
  only as "a directory for its temporary files"; seg.rs:1517-1527 `File::create(dir.join("post"/"pos"))`, seg.rs:1610-1614
  `remove_file`. Fixed names, no uniqueness: confirmed.
- `concurrent_merges_with_one_scratch_dir_corrupt_or_fail`, run twice: both runs `errors 4 corrupt 3` (8 merges over 4
  rounds: in one round one merge failed and the other was fine, so "in every one of 4 rounds" in the finding text is
  slightly overstated; the notes' rerun figure 4/3 is what I get). The corrupt outputs open, fail `verify()` with
  "index section 2 is corrupt (checksum mismatch)", and give exactly the reviewer's wrong answers
  (`Or([t0,t1])` count 38035 vs 38145, `And([t0,t1])` 25459 vs 25321) or panic (`seg.rs:302 range start index 277397768`,
  `seg.rs:1384 mid > len`, `bits.rs:10`/`bits.rs:189 index out of bounds`). Confirmed. Context the reviewer omits: nothing
  in the kernel calls `merge_to` concurrently with a shared directory (build_file uses its own `<path>.parts`; Collection
  uses in-memory `merge`), so this is a hazard of the public `merge_to` API for hosts, not a bug in any kernel flow. Still
  serious: the doc invites passing a shared temp dir and the result is silent corruption that `Index::open` accepts.
- `build_file_deletes_an_existing_parts_dir`: passes. lib.rs:523-525 `create_dir_all(parts)` ... `remove_dir_all(parts)?`.
  True, but the trigger (a host directory named exactly `<output>.parts`) is contrived; a crashed earlier build's leftover
  `.parts` is handled fine by the same code. `remove_dir_all(..)?` replacing the build's own result/error: true (line 525).
  Minor.
- `a_new_collection_overwrites_and_deletes_the_hosts_segment_files`: passes (0.seg replaced by a 1-row segment, 5.seg
  deleted). Behaviour confirmed. But the claim that the round-1 test "asserts this deletion under a name that says the
  opposite of its assertion" is refuted: collection.rs:265-267 documents the policy ("Only names a collection gives its
  files are touched: `<n>.seg`, `<n>.del`, those with `.tmp` added, and `MANIFEST.tmp`") and the assertion message at
  collection.rs:413 states it ("a segment name in a directory opened as a collection is the collection's"); the test
  name's "its own files" means exactly those names. Precedent cuts both ways: Lucene's IndexFileDeleter, when a writer
  opens an existing index, deletes every unreferenced file matching its index-name pattern ("init: removing unreferenced
  file", CODEC_FILE_PATTERN), i.e. the same policy; Tantivy is stricter: ManagedDirectory
  (/Volumes/ExternalData/repos/_ext/tantivy/src/directory/managed_directory.rs:31-39) persists the list of files it created and garbage-collects only
  those. So the kernel's policy is defensible but weaker than Tantivy's. The round-1 report and fix (732c266 message: "Opening a directory removes leftovers
  only if it was opened as a collection before, and only names a collection gives its files; it used to delete any *.seg,
  *.del or *.tmp file") were about `open`, and the fix does what it says. The fair residue: commit's cleanup
  (collection.rs:191) is not gated by `ours` (collection.rs:67, 96), so the open-time gate only postpones deletion to the
  first commit, and nothing refuses a non-empty, non-collection directory. Minor (policy/docs), not "the bug class still
  live".

### slop-py-build-clobbers: CONFIRMED
Code: lib.rs:796-803 (`map_while` stops at the first PyErr, stashed in `failed`; `build_file` sees a normal end, writes and
atomically renames over `path`; the PyErr is returned only afterwards). The Rust-level `build_file` is right (in-tree test
lib.rs:1315-1320: a failing source returns Err before anything is renamed), the wrapper defeats it. Reproduced
independently with an extension I built from my clean copy (`PYO3_PYTHON=<repo>/.venv/bin/python cargo rustc --offline
--release --features python --lib --crate-type cdylib -- -C link-arg=-undefined -C link-arg=dynamic_lookup`, copied to
`engine-review-c/verify-slop/pymod/bitbm25.abi3.so`) and my own script `engine-review-c/verify-slop/pyrun/py_build_check.py`
(`.venv/bin/python -I pyrun/py_build_check.py pymod tmp`):
  good index: {'alpha': 1000, 'gamma': 1000, 'delta': 0, 'epsilon': 0}
  bad item: build raised TypeError 'int' object is not an instance of 'str'
  after bad item: {'alpha': 0, 'gamma': 0, 'delta': 10, 'epsilon': 0} parts dir left: False
  raising generator: build raised OSError source went away
  after raising generator: {'alpha': 0, 'gamma': 0, 'delta': 10, 'epsilon': 0}
So both a bad item and a generator that raises (the realistic case: a source file that fails mid-read) destroy the good
index and leave a 10-row one that opens cleanly. The caller does get the exception, which limits the damage; "major" is
fair for a data-loss path in the only build entry point the Python harness has.

### slop-commit-err-after-success: CONFIRMED (severity depends on platform: contrived trigger on Linux/macOS)
Code: collection.rs:187 replaces the MANIFEST (the commit point), 188 clears staged/pending, 189 publishes the snapshot,
191 returns `remove_unreferenced(..)`'s result; collection.rs:96-98 runs the same cleanup with `?` in `open`, and
`remove_unreferenced` (275-281) propagates the first `remove_file` error. Test `slop_tests::commit_reports_failure_after_it_succeeded`
on my copy:
  commit returned: Err(Os { code: 1, kind: PermissionDenied, message: "Operation not permitted" })
  reopen returned: Some(Os { code: 1, kind: PermissionDenied, message: "Operation not permitted" })
  test result: ok (asserts: beta visible after the Err; gamma visible after a second Err; open fails; len 3 after cleanup).
The contract break is real: collection.rs:7 says "A commit that fails keeps its adds and deletes for the next one", yet
this Err comes after they were committed and cleared, so a caller that re-adds on Err duplicates rows, and the same
leftover makes `Collection::open` fail. On Linux/macOS the trigger needs an undeletable entry with a collection-owned
name (the test uses a directory named `900.seg.tmp`; an immutable flag or foreign ownership would also do), which is
rare. On Windows it would be routine: Tantivy's own GC code says "On windows, delete is expected to fail if the file is
mmapped" (/Volumes/ExternalData/repos/_ext/tantivy/src/directory/managed_directory.rs, garbage_collect), and a query holding an old snapshot keeps
merged-away segments mapped. Tantivy treats exactly this as non-fatal ("This method does not panick nor returns errors.
If a file cannot be deleted ... an error is simply logged"), which is the fix the reviewer proposes. Windows is not a
claimed target, but nothing in the crate excludes it (lib.rs:64-66 only requires little-endian, 64-bit).

### slop-lexicon-u32: CONFIRMED by code reading (not demonstrated: it needs > 4 GiB of lexicon in RAM, over this job's cap)
- seg.rs:1009/1018: `heads: Vec<u32>` filled with `self.bytes.len() as u32` (silent wrap); read back as
  `self.lex_heads[g] as usize` in `lookup` (seg.rs:1172, 1186). Stored in the file as a u32 array (section 0), so the
  heads half needs a format change.
- seg.rs:170 `m.pos |= (*pos as u64) << (32 * i)` with `*pos` an absolute offset into the lexicon; seg.rs:1226 unpacks
  `[m.pos as u32 as usize, (m.pos >> 32) as usize]`. Past 4 GiB the first offset spills into the second's half and the
  second loses its high bits. This one is only the in-memory `Meta` (not stored), so it needs no format change, contrary
  to the suggested fix's "a format version bump" for both.
- No check anywhere: grep of seg.rs/lib.rs finds only the row/terms-in-a-row/distinct-terms limits (seg.rs:1680, 1689,
  1699; lib.rs:433-434), `Index::open`'s consistency test (seg.rs:1360-1363) does not look at the lexicon size, and the
  Builder::add doc (seg.rs:1676-1677) promises it "Fails, changing nothing, past a segment's limits".
- `TermIter::next` (seg.rs:1398-1407) walks the lexicon without heads, so merges see every term but carry wrong inline
  positions; queries' `lookup` uses the wrapped heads.
- Scale, checked: `lab-v5 stats` gives lexicon 25.9 MB / 1,722,764 terms (wiki-1m), 38.0 MB / 2,526,147 (wiki-2m), 18.7 MB /
  1,261,348 (msm-5m): about 15 B per term. Wikipedia's vocabulary grows as docs^0.55 (1.72M -> 2.53M terms for 2x docs),
  so natural text reaches 4 GiB (~290M terms) only past ~10^10 docs, beyond the 2^32-row segment limit. The reviewer's
  high-cardinality-token case is the real exposure, and it is easier than they say: neither analyzer caps token length
  (analyzer.rs:96-99, `split_ascii_whitespace`; `unicode_words` for `standard`), whereas Lucene caps a term at 32,766
  bytes and Tantivy's default tokenizer drops tokens over 40 bytes (any token over 65,530 in postings_writer.rs:147). So the trigger is ~4 GiB of distinct token text in one
  segment (each entry stores its suffix in full): 100M rows with a 40 B unique id, or ~100k rows with a 45 KB unique blob
  (base64 data, minified code) each. Not reachable on any corpus in this repo; reachable within the documented limits.
  "major" is fair for a silent wrong-result path; it is latent here.

### slop-lab-exact-vacuous: CONFIRMED as a fact about the evidence; "major" overstated
examples/lab.rs:175-177: `let exact = mode == "count" || qs.iter().take(50).all(|q| top_k(..) == top_k_exhaustive(..))`.
Every count row prints `true` without checking anything, and top rows compare pruned with exhaustive on 50 queries, which
share the scorer and the match code, so they catch pruning bugs only. Both true. But the column is documented (in the
review brief and the lab's own comment) as "pruned top-k == exhaustive on the first 50 queries", so a careful reader is
not told it checks counts; the defect is printing a constant in a column labelled "exact" on count rows, i.e. misleading
evidence, not a false claim. The independent check the reviewer substitutes holds up (re-run, below), so C1's count
claim stands on that and the unit tests' brute-force oracle, not on the lab column. Minor-to-moderate.

Re-run of the reviewer's independent oracle (held_up item; I read examples/slop_check.rs in full: the `brute` side uses
no kernel code, f64 BM25 k1 1.2 b 0.75, Lucene idf, ids = line numbers, ties to the lower id), built in my copy
(`cargo build --offline --release --example slop_check`), compared with my own script pyrun/cmp_oracle.py (exact id-list
equality, no near-tie allowance):
  slop_check kernel indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.queries.tsv      1.0 s, 319 MB RSS (mmap)
  slop_check brute data/lab/paradedb-wikipedia.txt 1000000 data/lab/paradedb-wikipedia.queries.tsv
      -> "1000000 docs, 319247745 tokens, avgdl 319.247745", 46.8 s, 9 MB RSS
  queries 1806 {'or': 302, 'and': 302, 'phrase': 302, 'span-or': 300, 'span-and': 300, 'span-phr': 300}
  count mismatches 0 | top-10 id lists differing (exact list compare) 0 | max rel score diff 2.16e-07
  (1,253 of the 1,806 have >= 10 hits, so most top-10 lists are full.)
Confirms the reviewer's 1M Wikipedia result exactly (MS MARCO 5M re-run too: see "Held-up items re-checked").
Also re-ran `slop_tests::stress_segments_lengths_orders_exclusions`: "1500 queries, 3696 (query, k) pairs filled the
heap", ok in 90 s; matches the notes.

### slop-test-gap-bound-copies: CONFIRMED, and stronger than reported
Mutation runner `engine-review-c/verify-slop/pyrun/mut.sh` (apply one perl edit to my copy, `cargo test --offline -q --
--skip slop_tests`, optionally one more filter, restore from `git show 4441791:<file>` and cmp):
- M14, scan.rs:731 `others += (t.idf * byte as f32 * self.unit) as f64` -> `* (self.seg.st.k1p1 / 255.0)`:
  `39 passed; 0 failed`; the reviewer's `ands_with_a_byteless_driver_over_segments_of_different_lengths` then fails with
  exactly `And([Term("t100"), Term("t0")]) top 1  left: [(1726, 6.5285525)]  right: [(3383, 6.596987)]`. On pristine
  4441791 both of the reviewer's AND tests pass.
- Same slip at the other copies: M16 scan.rs:404, M15 scan.rs:557, M13 scan.rs:677: each `38 passed; 1 failed`, the one
  failure always `collection::tests::matches_brute_force_through_adds_deletes_merges_and_reopens`. Confirmed: only the
  Collection test guards the avgdl ratio at three sites, and nothing at the fourth.
- Stretch under-estimates (my own versions; the reviewer gave no exact edit): M2 scan.rs:729
  `bound_over(b..b + 1)` -> `.saturating_sub(8)`, and M3 scan.rs:677 skip margin `* (1.0 + 1e-5)` -> `* 0.97`:
  both `39 passed`, and both of the reviewer's AND tests pass too.
- New: M2 and M3 DO change results on real data, which the reviewer did not show ("not shown to be result-changing").
  `pyrun/mut_real.sh` builds slop_check with the mutation and compares its kernel output on wiki-1m (1,806 queries)
  with the pristine kernel's: M2 changes 6 top-10 lists, M3 changes 7 (counts unchanged, as expected), e.g.
  M2 query 910 (span-and, 831 matches): rank 3 is 162593:21.517384 instead of 195325:21.65426;
  M3 query 519 (and, 2571 matches): rank 5 is 751386:14.25244 instead of 43955:14.308367.
  So realistic slips in the stretch-bound code of 9bf7ba4 return wrong top-10 on real Wikipedia AND/phrase queries and
  ship with all 39 tests green. (Two of the affected queries are within the first 50 of their kind (span-and/span-phr
  #1 and #17), so the lab's top-k "exact" column would have caught these two mutations on real data: it is the stronger
  pruning check, the unit tests the weaker one.)
- The claim "39 unit tests ... with mutations of the pruning shown to fail it" is therefore true only for gross mutations.
  Severity: a coverage gap, not a defect (the shipped code passed every exactness check I and the reviewer ran);
  "major" is fair as a statement about C1's evidence.
- "idf * byte * self.unit written out four times": confirmed (scan.rs:404, 557, 677, 731; a fifth variant at 425).

### slop-docs-false-since-written: CONFIRMED (all six items; nits)
- lib.rs:9 "No score bounds are stored." contradicts seg.rs:8-12 (bound byte per block for terms in >= 1/4 of blocks;
  stretch bytes below). `git -C engine log -S'No score bounds are stored' -- src/lib.rs` and `-S'BOUNDS: u8' -- src/seg.rs`
  both print only 7c3d99d; the parent 7c3d99d^ has no such sentence (it described per-block bounds instead). So the
  sentence was wrong when written. lib.rs:3-4 names three row forms; seg.rs:14-21 has four (the two-level bytes form is
  missing). lib.rs:18 "see `Index::write_to` for the layout": write_to's doc (seg.rs:1291) has none; the header layout
  is a `//` comment at seg.rs:1104-1106.
- seg.rs:10 "sixteen blocks at a time", scan.rs:6 "add sixteen blocks per step": add_bounds (scan.rs:176-181) steps by 8
  (one u64 of bytes widened to 8 u16 lanes). `git show 7c3d99d:src/scan.rs` already has both "sixteen" (line 6) and
  `step_by(8)` (line 138). scan.rs:6 "Terms in most blocks" vs seg.rs:844 `4 * entries >= blocks`.
- scan.rs:248 field comment ends "grows if the average length has" (also in 7c3d99d:src/scan.rs:168).
- lib.rs:59 "(larger would overflow f32 scores)": a term scores below idf*(k1+1); the first f32 overflow in the scoring
  path needs k1 around 1e25 or more even at extreme tf, lengths and avgdl (scan.rs:381 evaluates `idf * tf * k1p1`
  before dividing: with idf ~22 and tf near 2^32 that passes f32::MAX at k1 ~ 4e27; `c1 * dl` with a tiny avgdl gets
  there sooner, still ~1e25+), far above 1000. fe5663a added the cap together with
  the test, which asserts 1e37 (the real overflow) and 1e4 are refused: the 1e4 case is policy, the reason is false.
  (Large k1 does wreck pruning, since bytes quantize in (k1+1)/255 units, which would be a true reason.)
- collection.rs:235 "Checks every segment file and deleted-rows file": the body (236-238) only calls `idx.verify()`;
  `.del` CRCs are checked only in `read_del` at open.
- lib.rs:1292 "A flipped bit in the postings" but the edit is `*b.last_mut() ^= 1` and the assertion expects
  "section 6 is corrupt" (positions).

### slop-build-panic-hang: CONFIRMED
`slop_tests::build_file_hangs_when_workers_panic` on my copy: two "builder bug" panics, then
`finished within 10 s: Err(Timeout)`. Mechanism checked in lib.rs:538-592: a panicking worker skips
`failed.fetch_or` (557), the receiver stays alive in the enclosing frame (539), so once the `sync_channel(threads)`
fills, the feeder's `send` (581) blocks forever and `thread::scope` never reaches the joins (590). With inputs small
enough to fit in the channel the panic does propagate (via `expect("workers don't panic")`), so it hangs only on large
inputs: the worse case. Minor (needs a panic in the builder closure or the kernel's indexing path).

### slop-experiment-leftovers: CONFIRMED (minor)
- `lab-v5 stats indexes/lab/wiki-1m.v5.idx` prints "without bounds, in >= 1/4 of the blocks: 0 terms, 0.0 MB of bound
  bytes": by construction, since seg.rs:843-844 gives bounds to every term with `4 * entries >= blocks` and lab.rs:49-57
  counts the same thing. Stretch bytes (seg.rs:960-971: Elias-Fano terms without bound bytes) are in `words[2]`
  (seg.rs:1262-1271) but lab.rs:22 adds `words[2]` only when `p.bounds.is_some()`, so they are counted nowhere: the
  printed parts sum to 266.3 MB (160.5 rows + 56.3 tf + 49.5 bounds) against a 267.5 MB postings section.
- prof: Cargo.toml:25 describes it as out-of-line only; scan.rs:30-37 (WORK, KNOBS), 413-419/435-436/461-462/493-494
  (Instant::now per phase), 465-470 (seed knobs), 495-499 (`std::env::var("TRACE")` + eprintln once per window). With
  the knobs left at 0 the algorithm is unchanged, so "changes the algorithm" holds only when lab::knobs is set (lab
  phases with SEED/MODE); the per-window env read and timers do make a prof build a different program to profile.
  lib.rs:31-32 `#[doc(hidden)] pub mod lab` exposes `knobs`/`work`.
- examples/lab.rs header (lines 3-9) lists build, stats, terms, bench, hot; `phases` (57) and `trace` (83) are missing.

### slop-collection-not-a-host-api: CONFIRMED (a scope remark, minor)
collection.rs public methods are exactly open, add, delete, commit, top_k, top_k_exhaustive, count, len, is_empty,
verify; `snapshot()` (207) is private, so the crate's `for_each_match` (lib.rs:219) and `Cursor` (lib.rs:245) cannot be
used on a Collection. `new_builder` (241-244) fixes the whitespace analyzer and default params. `merged` (203-205) uses
the in-memory `merge`, so a commit's merge holds the merged segment in RAM. Python: `PyCollection.top_k/count` take a
flat term list only (lib.rs:765-780); both `top_k`s return ids without scores (lib.rs:712-718, 770-773). All true; C6 lists
these as separate features and does not claim they compose, so this is a gap, not a false claim.

## Held-up items re-checked
- Oracle, MS MARCO 5M (`slop_check kernel indexes/lab/msm-5m.v5.idx data/lab/msmarco-5000000.queries.tsv`, 6.3 s;
  `slop_check brute data/lab/msmarco-5000000.txt 5000000 ...`, 157 s, "287852881 tokens"; pyrun/cmp_oracle.py):
  `queries 2400 {'or': 500, 'and': 500, 'phrase': 500, 'span-or': 300, 'span-and': 300, 'span-phr': 300}`,
  `count mismatches 0 | top-10 id lists differing (exact list compare) 0 | max rel score diff 2.35e-07`
  (1,611 queries with >= 10 hits). Matches the reviewer.
- C4 byte-identical: `THREADS=1` and `THREADS=4 indexes/lab/lab-v5 build data/lab/paradedb-wikipedia.txt 150000 <out>`:
  "150000 docs 1 threads 6.8s 79.3 MB" / "4 threads 3.6s", both 79,310,720 bytes, `cmp` identical (peak RSS 452 / 595 MB).
- Kernel suite 39/39, the reviewer's stress test and both AND tests pass on pristine 4441791 (above).

## Extra (missed or mis-stated by the reviewer)
1. M2/M3 (stretch-bound under-estimates in 9bf7ba4's code) are result-changing on real data: 6 and 7 wrong top-10 lists on
   wiki-1m with all 39 tests green (see the bound-copies verdict). The reviewer called them "not shown to change results".
2. The reviewer's notes carry invented timestamps: round2-slop.md was last modified at 03:33:22 (checked at 03:53:47
   with `ls -T` and `date`), yet its sections are stamped 03:35, 03:45, 03:50, 03:58, 04:05, 04:10, 04:15, 04:20 and
   04:25. The "written as you go" log is not a real timeline. Every result I re-ran replicated, so this is about the
   review's narrative, not its numbers; but the same habit (prose that sounds checked) is what the reviewer charges
   the code with.
3. Python `Collection.add_many` has the same partial-failure flaw as `build`: lib.rs:749-751 `add_many` collects into
   `PyResult<Vec<u64>>`, so a bad item raises after the earlier rows were added, and their ids are lost.
   pyrun/py_add_many_check.py: `add_many raised TypeError ...` then after `commit()`: `len 2 alpha 1 beta 1 gamma 0`.
   A caller that retries the batch duplicates rows.
4. Lexicon: no token-length cap in either analyzer, so ~4 GiB of distinct token text in one segment triggers the u32
   wrap (e.g. ~100k rows with a 45 KB unique blob each); Lucene (32,766-byte terms) and Tantivy (default tokenizer drops
   tokens over 40 bytes; MAX_TOKEN_LEN = 65,530 dropped in postings_writer.rs:147) both cap a term's length, which the kernel does not. The inline-offset half
   needs no format change.
5. Commit-Err would be routine on Windows (Tantivy's GC code: "On windows, delete is expected to fail if the file is
   mmapped"; Tantivy logs GC failures instead of returning them).
6. `concurrent_merges...`: the finding says every one of 4 rounds corrupts; reruns give 4 failures + 3 corrupt outputs
   (one round clean), as the reviewer's own notes record. Nondeterministic; the conclusion stands.
7. Foreign files (c): the "test name says the opposite of its assertion" charge is wrong (documented policy at
   collection.rs:265-267; Lucene's IndexFileDeleter does the same; Tantivy's ManagedDirectory is the stricter model).

## Summary of verdicts
| finding | verdict | note |
|---|---|---|
| slop-foreign-files | partly | merge_to fixed spill names: confirmed, silent corruption under a shared scratch dir (public-API hazard; no kernel flow does it). `.parts` deletion: true, contrived. Collection 0.seg/n.seg: true but documented policy; "test name says the opposite" refuted. |
| slop-py-build-clobbers | confirmed | reproduced with my own build and script; also for a raising generator. |
| slop-commit-err-after-success | confirmed | contract break is real; trigger contrived on Unix, routine on Windows. |
| slop-lexicon-u32 | confirmed | code reading; not demonstrated (> 4 GiB RAM). No token-length cap makes it easier than stated. |
| slop-lab-exact-vacuous | confirmed | fact true; severity overstated (column documented as top-k only); the top-k half does catch real pruning slips. |
| slop-test-gap-bound-copies | confirmed | M14 reproduced; M13/15/16 caught only by the Collection test; M2/M3 shown result-changing on real data (new). |
| slop-docs-false-since-written | confirmed | all six; nits. |
| slop-build-panic-hang | confirmed | reproduced (10 s timeout). |
| slop-experiment-leftovers | confirmed | prof knobs change the algorithm only when set. |
| slop-collection-not-a-host-api | confirmed | scope gap, not a false claim. |
Not re-checked: the unsafe review and clippy (held-up items). target-mut/ (mutated builds) was deleted after use;
pyrun/mut_real.sh rebuilds it.
