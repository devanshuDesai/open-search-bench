# Round 2 critic: careful engineering or plausible AI output? (slop lens)

Target: bitbm25 kernel at commit 4441791 (`engine/`), focus on `git diff 07eac70..4441791`.
Scratch copy for compiling/tests: `engine-review-slop/` (git archive of 4441791; no READ-ONLY tree touched).

Findings are appended as soon as their evidence is in hand. Severity: critical (claim false / wrong results),
major (misleading claim or serious gap), minor (worth fixing).

## Log

### Setup (03:10)
- `engine-review-slop/` = `git -C engine archive 4441791 | tar -x`; `cargo test --offline` there: 39 passed in ~8 s (matches the claimed 39).
- My tests: `engine-review-slop/src/slop_tests.rs` (wired in with `#[cfg(test)] mod slop_tests;` at the end of src/lib.rs).
  Run: `cd engine-review-slop && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --offline slop_tests -- --test-threads 1 --nocapture`
  All 5 pass, i.e. every behaviour below is present at 4441791.

### F: Collection::commit returns Err after its commit point (asked about explicitly)
collection.rs:187-191: MANIFEST replaced, staged/pending cleared, snapshot published, then `remove_unreferenced(...)` is
returned as the commit's result. Test `commit_reports_failure_after_it_succeeded`: a directory named `900.seg.tmp`
(a name the collection claims) makes `remove_file` fail; output:
`commit returned: Err(Os { code: 1, kind: PermissionDenied, message: "Operation not permitted" })` yet `count(beta) == 1`;
every later commit also returns Err while committing; `Collection::open` then fails with the same error (open runs the same
cleanup with `?`, collection.rs:96-98), so one undeletable leftover bricks the collection; after removing it `len() == 3`.
The comment on line 190 itself says leftovers are removed by the next commit or open: the error should be swallowed/logged.
A caller that re-adds on Err (natural, since the doc says "A commit that fails keeps its adds") duplicates rows.

### F: the round-1 "deletes foreign files" fix was applied to one call site; merge_to and build_file still do it
- seg.rs:1517-1527 `Assembler::spill` creates `scratch/post` and `scratch/pos` with File::create (truncate) and
  seg.rs:1610-1614 removes them. Test `merge_to_deletes_the_callers_files`: host files `post`, `pos` in the scratch dir are gone.
- Test `concurrent_merges_with_one_scratch_dir_corrupt_or_fail`: two merge_to calls, same scratch dir, 4 rounds:
  every round one merge fails `No such file or directory` and the other writes a segment that `Index::open` accepts but
  `verify()` rejects ("index section 2 is corrupt (checksum mismatch)"). 4 errors + 4 silently corrupt outputs of 8.
- lib.rs:520-526 `build_batched`: `create_dir_all(<path>.parts)` then `remove_dir_all(<path>.parts)`. Test
  `build_file_deletes_an_existing_parts_dir`: a pre-existing `<path>.parts/notes.txt` is deleted. Also `remove_dir_all(..)?`
  replaces the build's own error, and turns a written file into an Err if removal fails (same pattern as commit).
- lib.rs:548-592: a worker that panics (e.g. the caller's `builder` closure) never drains the queue; the feeder blocks
  in `send` forever. Test `build_file_hangs_when_workers_panic`: `finished within 10 s: Err(Timeout)`. Round-1's hang
  fix covers `Err` only.
  Follow-up (same test, now also querying the corrupt output against the input index, rerun: errors 4, corrupt 3):
  `Or([t0, t1])`: wrong answer (38035, top3 [35399, 19170, 9842]) want (38145, [34158, 7378, 27817]);
  `And([t0, t1])`: count 25459 want 25321; other queries panic: `seg.rs:1384 mid > len`,
  `bits.rs:189 index out of bounds: the len is 44 but the index is 49963770`, `seg.rs:302 range start index 277397768 out of
  range for slice of length 4112`. So the corrupt segment gives wrong counts/top-k or panics; only `verify()` notices.

### F: the 39 tests miss a result-changing bug in the new AND bound code (mutation testing, 03:35)
Script: scratchpad `mutate.sh <file> <perl s///> <label>` = apply one edit to engine-review-slop, run the kernel's own 39
tests (`cargo test --offline -q -- --skip slop_tests`), restore (sources re-checked equal to `git show 4441791:<file>` after).
- M1 scan.rs:267 drop the avgdl ratio from `unit`: caught (only by the collection test).
- M14 scan.rs:731 lead_block `others += (t.idf * byte as f32 * self.unit)` -> `* (st.k1p1 / 255.0)` (forget the cross-segment
  avgdl ratio in ONE of the four copies of `idf * byte * unit`): **39/39 pass**. My test
  `ands_with_a_byteless_driver_over_segments_of_different_lengths` (short-row segment + long-row segment, AND of a driver
  without bound bytes and a partner with them; passes on 4441791) fails under M14:
  `And([Term("t100"), Term("t0")]) top 1  left: [(1726, 6.5285525)] right: [(3383, 6.596987)]` (pruned != exhaustive).
  M13/M15/M16 (same mistake in the other three copies) are caught by the collection test.
- M2 lead_block stretch byte `-8` and M3 `all()` stretch skip 3% too eager: 39/39 pass (also pass my tests; not shown to be
  result-changing, so only evidence that the stretch tests are coarse). M2c (byte/2), M3b (20%), M3c (skip ignores driver),
  M11 (reader uses stretch shift+1), M4 (enough_tf 3% eager): caught.
So the claim "mutations of the pruning shown to fail it" holds for gross mutations; a realistic one-site slip in the code that
changed since round 1 ships green.

### HELD UP: counts, match sets and top-10 on real data (1M Wikipedia), independent oracle (03:45)
The lab's "exact" column proves nothing for counts (examples/lab.rs:176 `let exact = mode == "count" || ...` is
hard-coded true for every count row) and checks top-k only as pruned==exhaustive on 50 queries, so I checked independently.
`engine-review-slop/examples/slop_check.rs` builds queries exactly like lab.rs `load` and either asks the kernel (count +
top_k 10) or scans the text itself (whitespace split, f64 BM25 with k1 1.2, b 0.75, ids = line numbers, ties to lower id).
  slop_check kernel indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.queries.tsv  (2.6 s)
  slop_check brute data/lab/paradedb-wikipedia.txt 1000000 data/lab/paradedb-wikipedia.queries.tsv  (50 s; 319,247,745 tokens = the index's)
  compare.py: 1806 queries (or/and/phrase 302 each, span-or/and/phr 300 each): count mismatches 0; top-10 id lists
  differing 0 (not even near-tie reorderings); max relative score difference for the same id 2.2e-7.

### F: Python `bitbm25.build` replaces a good index with a partial one, then raises (03:50)
lib.rs:796-803: a Python error while iterating is stashed in `failed` and ends the iterator via `map_while`, so
`build_file` sees a normal end, writes the partial index and atomically renames it over `path`; only then is the error raised.
(Rust `build_file` itself handles a failing source correctly: `fed = Err` and no file.) Repro with the extension built from
4441791 (`cargo rustc --offline --release --features python --lib --crate-type cdylib -- -C link-arg=-undefined -C
link-arg=dynamic_lookup`, copied to scratchpad/pymod/bitbm25.abi3.so), script scratchpad/pybuild.py:
  good index: alpha 1000 gamma 1000
  rebuild raised TypeError 'int' object is not an instance of 'str'
  file at the same path after the failed rebuild: alpha 0 delta 10 epsilon 0
Fix: map the PyErr into the iterator's io::Error (io::Error::other) so build_file aborts before writing.
(Also: the Python bindings do compile at 4441791 with pyo3 0.30.1: held up.)
  MS MARCO 5M (indexes/lab/msm-5m.v5.idx vs data/lab/msmarco-5000000.txt, 287,852,881 tokens = the index's): 2400 queries
  (or/and/phrase 500 each, spans 300 x3): count mismatches 0, top-10 id lists differing 0, max rel. score diff 2.4e-7.
  So C1 holds on real data for counts, phrase/AND/OR match counts and top-10 vs an f64 BM25 oracle; what is wrong is
  only the evidence offered (a constant `true` for counts).

### HELD UP: C4 byte-identical builds on real text (03:58)
`THREADS=1` vs `THREADS=4 indexes/lab/lab-v5 build data/lab/paradedb-wikipedia.txt 150000 ...`: both 79,310,720 bytes,
`cmp` identical (7.7 s vs 8.4 s; 3 batches, noisy machine, timing not meaningful).

### F: module docs that were wrong the day they were written (code reading + git history, 04:05)
- lib.rs:9 crate doc: "No score bounds are stored." `git log -S'No score bounds are stored'` and `git log -S'BOUNDS: u8'`
  both give 7c3d99d: the sentence was committed together with the per-block bound bytes it denies; 9bf7ba4 then added
  per-stretch bytes too. lib.rs:3-4 also lists three posting forms (seg.rs has four: inline, bitmap, bytes, Elias-Fano), and
  lib.rs:18 "see `Index::write_to` for the layout": write_to's doc (seg.rs:1291) has none (it is a `//` comment at seg.rs:1104).
- seg.rs:10 "Queries sum those bytes sixteen blocks at a time" and scan.rs:6 "add sixteen blocks per step": add_bounds
  (scan.rs:177-181) does `step_by(8)`, one u64 of bytes widened to 8 u16 lanes. Also wrong since 7c3d99d (step_by(8) there too).
  scan.rs:6 "Terms in most blocks keep a bound byte" vs seg.rs:844 `4 * entries >= blocks` (a quarter).
- scan.rs:248 field doc ends mid-sentence: "nudged up; grows if the average length has" (also since 7c3d99d).
- lib.rs:59 "k1 in [0, 1000] (larger would overflow f32 scores)" and test `k1_too_large_for_f32_scores_is_refused`
  (asserts 1e4 is refused): a term scores at most idf*(k1+1) with idf <= ln(2^33) ~ 23, i.e. ~2.3e5 at k1 = 1e4; f32
  overflow needs k1 ~ 1e37 (the case fe5663a was fixing). The cap is a policy; the stated reason and the test name are false.
- lab.rs:44-62 "What bound bytes would cost for the terms that keep none": since 9bf7ba4 every term in >= 1/4 of blocks keeps
  bytes, so the first line is 0 by construction: `lab-v5 stats wiki-1m.v5.idx` prints
  "without bounds, in >= 1/4 of the blocks: 0 terms, 0.0 MB of bound bytes" (experiment leftover). The same report counts
  bound bytes only when `p.bounds.is_some()` (lab.rs:22), so per-stretch bytes appear in no line.
- prof feature (Cargo.toml: "keeps hot functions out of line") also turns on experiment knobs that change the algorithm
  (scan.rs:34-37 KNOBS seed count / always-seed, scan.rs:466-470), Instant::now() per phase and a per-window
  `std::env::var("TRACE")` + eprintln (scan.rs:496-499); `lab::knobs` is `pub` (doc-hidden). Profiles of a prof build measure
  a different program from the release one.

### F: a segment's lexicon is addressed with u32 byte offsets, unchecked (code reading, 04:10)
- seg.rs:1018 `self.heads.push(self.bytes.len() as u32)` (group heads, read back at seg.rs:1172/1186 as `lex_heads[g] as usize`).
- seg.rs:170 inline (df <= 2) terms' position offsets packed two per u64: `m.pos |= (*pos as u64) << (32 * i)`, unpacked at
  seg.rs:1226 `[m.pos as u32 as usize, (m.pos >> 32) as usize]`.
No check anywhere (grep: the only limits are rows and distinct terms, seg.rs:1679/1698, lib.rs:433). Past 4 GiB of lexicon,
lookups binary-search on truncated group heads (terms not found / wrong Meta) and inline terms' positions are read from
wrong offsets (phrases wrong), silently; merges read through the same Meta::read. Scale: 15 B/term on wiki-1m (25.9 MB
for 1.72M terms, lab stats), so ~290M distinct terms; natural text needs absurd corpora, but a table with one unique id
token per row (UUIDs, URLs, log ids ~40 B each with no shared prefix) gets there at ~100M rows, well inside the documented
2^32 - 1 rows / terms. Not demonstrated (needs > 4 GiB in memory); fix: u64 heads (or a check that refuses the segment).

### Unsafe review: held up (04:10)
All unsafe blocks read: bits::as_u8/as_u32 (u64 storage, LE asserted at lib.rs:67), as_bytes (Plain), Arr::mapped (bounds
+ address alignment checked on the very slice whose pointer is kept; owner Arc kept), Arr deref, NEON in scan.rs
(Lanes/add_bounds/next_reaching: loads only from constants or bounds-checked subslices `acc[i..i+8]`, `bounds[b/8]`;
u16 math max 255*256+255 = 65535), seg.rs spread (SPREAD row indexed by u8; vtbl1 yields 0 for index 255),
examples/lab.rs proc_pid_rusage (rusage_info_v4 = 37 u64 < 64-word buffer; indices 30/31/32 = lifetime_max_phys_footprint,
instructions, cycles: correct). The Shifty test shows a moving AsRef buffer is refused. A crafted or torn file panics on
bounds checks (seen above: "index out of bounds", "mid > len"), never reads out of bounds. Nits: `unsafe impl<T: Sync> Send
for Arr<T>` (lib.rs:123) should require `T: Send + Sync` (or Plain): it owns a Vec<T>; harmless since Arr is private and
only holds u8/u16/u32/u64. `Index::open` is a safe fn over `Mmap::map` (documented "must not be modified while open").

### F (adds to the foreign-files finding): a Collection on an existing directory overwrites and deletes `<n>.seg` (04:15)
Test `a_new_collection_overwrites_and_deletes_the_hosts_segment_files`: host saves real indexes as `dir/0.seg`, `dir/5.seg`;
`Collection::open(dir)`, one add, commit: `0.seg` is replaced by the collection's 1-row segment (numbering starts at 0 and
`replace_file` renames over it) and `5.seg` is deleted (commit's cleanup is not gated by the LOCK check that open's is).
The round-1 regression test named `deletes_touch_only_assigned_ids_and_open_only_its_own_files` asserts exactly this
deletion (collection.rs:413: `assert!(!dir.0.join("7.seg").exists(), "a segment name in a directory opened as a collection
is the collection's")`): the test's name says the opposite of its assertion.
Also `Collection::verify` doc (collection.rs:235) "Checks every segment file and deleted-rows file": it only calls
`s.idx.verify()`; .del files are checked once, at open.

### HELD UP: randomized multi-segment stress (04:20)
Test `stress_segments_lengths_orders_exclusions` (engine-review-slop/src/slop_tests.rs): segments of 7,000 short rows
(Order::Length, ~1/8 rows left out), 2,500 rows of up to 400 words (Order::Added), 5,000 rows (~1/4 left out); 1,500
queries (random trees from the kernel's own generator, flat ORs/ANDs of 2-5 skewed terms, 2-3 word phrases cut from rows);
pruned == exhaustive at k = 1, 3, 50 (3,696 pairs filled the heap) and check_query vs the f64 brute force at k = 10:
all pass (97 s). Plus `ands_with_a_byteless_driver_over_segments_of_different_lengths` and
`ands_over_segments_of_different_lengths`: pass. No exactness bug found at 4441791.

### Other checks (04:25)
- `cargo clippy --offline --all-targets` on the pristine 4441791 sources: no warnings (clippy 0.1.99).
- Round-1 fixes re-checked: f64 tie test passes; failed commits keep adds/deletes (their test + mine); delete of an
  unassigned id ignored; build_file returns on Err (still hangs on panic, above); Collection::open no longer deletes
  non-numbered foreign files (but commit/numbering still destroy `<n>.seg`, above).
- Collection API for a host: whitespace analyzer and default k1/b hard-wired (collection.rs:242-244), no
  for_each_match / Cursor / snapshot (snapshot() is private), Python Collection takes flat term lists only, Python top_k
  returns ids without scores (lib.rs:712-718, 765-773); Collection merges call in-memory `merge` (collection.rs:203-205),
  not the bounded-memory `merge_to`, so a commit's merge holds the whole merged segment in RAM.

## Summary (final)
Verdict: careful core, sloppy periphery. Exactness (C1) survived an independent f64 oracle on real data (4,206 queries,
0 count mismatches, 0 top-10 differences), a randomized multi-segment stress test, and gross mutations; unsafe is sound;
builds byte-identical; clippy clean. Findings, most severe first (no critical):
1. major  foreign files destroyed / silent corruption: merge_to fixed `post`/`pos`, build_file `<path>.parts`, new
   Collection overwrites `0.seg` + deletes `<n>.seg` (test name says the opposite of its assertion).
2. major  Python build replaces a good index with a partial one, then raises.
3. major  Collection::commit returns Err after its commit point; same leftover makes open fail (bricked).
4. major  lexicon addressed with unchecked u32 offsets: silent wrong lookups/phrases past 4 GiB.
5. major  lab "exact" column is a constant true for every count row (evidence for C1 vacuous there).
6. major  one-site slip in lead_block's copy of the bound arithmetic changes top-1 across segments and passes all 39 tests.
7. minor  docs false since written: "No score bounds are stored", "sixteen blocks", "most blocks", truncated comment,
   k1 rationale + test name, Collection::verify doc, write_to "layout".
8. minor  build_file still hangs when workers panic.
9. minor  experiment leftovers: dead lab line, uncounted stretch bytes, prof knobs that change the algorithm, env reads +
   eprintln in the ranked loop.
10. minor Collection is not a host API (fixed analyzer/params, no Cursor/visits, in-memory merges; Python drops scores).
