# Round 2, systems critic: independent verification

Verifier's notes, written as I go. Kernel commit 4441791 (read-only `engine/`); experiments in the scratch
worktree `engine-review-c/` with my own target dir `engine-review-c/target-vs` (so I don't share build
state with anyone else). Machine: Apple M4 (4 P + 6 E cores, 16 GB), shared; load average 6.7-8 when I started.
Wall-clock numbers are noisy; instruction counts are the primary metric.

Findings checked: systems-and-walk-linear, systems-x86-scalar, systems-build-merge,
systems-collection-merge-in-memory, systems-or-linear-passes, systems-mmap-only-io.

## Log

### V1. Ranked AND / OR versus count, and versus Tantivy, at msm-5m (re-run)

`K=10 indexes/lab/lab-v5 bench indexes/lab/msm-5m.v5.idx data/lab/msmarco-5000000.queries.tsv 2`, then
`K=10 baselines/tantivy-native/target/release/tantivy-lab bench indexes/tantivy-native/msm-5m <same> 2`
(load 5-9). Output: scratchpad `vs/msm5m-v5-vs-tv.txt`. Thousands of instructions / cycles per query:

| | kernel top-10 | kernel count | top/count | Tantivy top-10 |
|---|---:|---:|---:|---:|
| and | 6446 / 1932 | 2754 / 657 | 2.34 (cycles 2.94) | 6528 / 1936 |
| or | 8028 / 2760 | 8402 / 1553 | 0.96 (cycles 1.78) | 30571 / 8854 |
| span-and | 2404 / 847 | 2110 / 541 | 1.14 | 27330 / 5276 |

Reviewer's figures (6422 / 2750 / 6516 instructions) reproduce to <1%. Ranked AND at 5M MS MARCO is at
parity with Tantivy in instructions and in cycles. Caveat on the reviewer's wording: "a top-10 OR costs
about the same as an exact count" holds in instructions only; in cycles a top-10 OR costs 1.8x its count
(and 2.2x in mean time), because the count is a high-IPC popcount pass. "exact" was true on every row.

### V2. systems-and-walk-linear: counters re-run, and a test of the reviewer's root cause

Rebuilt the reviewer's `examples/sys.rs` from `engine-review-c` into my own target dir, with and without
the `count` feature (`CARGO_TARGET_DIR=target-vs[-count] cargo build --release --offline --example sys
[--features count]`), and ran `K=10 sys-{plain,count} perq <index> <queries> <out>` on wiki-1m.v5,
wiki-2m.v5 and msm-5m.v5 (instructions from the plain build, counters from the counting one). My
analysis script: scratchpad `vs/perq.py`; outputs `vs/perq/*.tsv`.

Reproduced exactly (top-10, means per query):
- wiki ranked AND `lead` 2583 (1M) -> 5111 (2M), x1.98; instructions x1.81. msm-5m 18289.
- stretches skipped/visited: wiki-2m and 470/17300 (2.7%), phrase 316/17299 (1.8%), span-and 466/10117
  (4.6%); msm-5m and 5316/51646 (10.3%), phrase 10.8%, span-and 51/17981 (0.3%). 207/302 wiki-2m AND
  queries skip no stretch.
- fit over wiki 1M+2M ranked AND/span-and (1,204 queries): instr = 124K + 230.6*lead + 360.4*lookup +
  194.5*rows, R^2 0.936 (reviewer: 72K + 233.5*lead + 366.7*lookup + 193*rows over 250K-2M). msm-5m: 191.2*lead,
  R^2 0.985. Lead share of ranked-AND instructions by the fit: 72% (wiki 2M), 54% (msm 5M).
- The driver ("rarest term") is in 16% (wiki) to 23% (msm) of all blocks on average in these query sets,
  so walking it is a walk over a sixth to a quarter of the segment.

Code (engine/src/seg.rs 703-717): `bound_over` returns `top` unless the term keeps per-stretch bytes
(`segs`, only Elias-Fano terms without bound bytes spanning >1 sample), and `stretches` yields one range
covering every block when the driver has no `segs`. Confirmed.

Root-cause test (my experiment, private crate copy `engine-review-c/vs-exp`, feature `tight`): made
`bound_over` return the true maximum of the per-block bound bytes over the range for terms with bound
bytes, and walked drivers with bound bytes in 64-block stretches (this is the reviewer's suggested
superblock fix, computed exactly). Counters (`sys-tight-count perq`, same queries):

| | lead blocks before -> after | stretches skipped after |
|---|---|---|
| wiki-2m and | 5111 -> 4576 (-10.5%) | 7.8% |
| wiki-2m phrase | 5040 -> 4714 (-6.5%) | 5.1% |
| msm-5m and | 18289 -> 14513 (-21%) | 22.1% |
| msm-5m span-and | 8194 -> 6460 (-21%) | 17.5% |

So the loose `top` is a cause, but not the main one: even with exact per-64-block maxima for every bounded
term, most stretches still hold some block that can reach the threshold (per block, at least 86% of
driver blocks already fail the bound test before any lookup: 714 lookups against 5111 lead blocks at
wiki-2m), and the walk stays
linear in the driver's blocks. Limits of this test: only terms with bound bytes were tightened;
Elias-Fano non-drivers kept their (coarser) stretch bytes and mask-form terms without bound bytes kept
`top`, so a complete superblock scheme could skip somewhat more. The superblock part of the reviewer's
suggested fix buys 10-21% fewer driver blocks here, not sublinearity; its other part (testing 8-16 driver
blocks at once with SIMD) would cut the ~200 instructions per block, a constant factor I did not test.

Exactness and cost of that experiment: `lab-tight bench` (K=10) on wiki-2m: "exact" true on all 12 rows;
ranked AND rose to 1833K instructions from 1645K, because I compute each range maximum by scanning the
range's bytes. A stored superblock maximum would be cheap, but by the counters above it could save at most
the 10-21% of driver blocks it skips.

### V3. systems-x86-scalar: code and x86 code generation

- `grep -n "target_arch\|is_x86_feature_detected\|target_feature\|std::arch" engine/src/*.rs`: the only
  arch-specific code is `cfg(target_arch = "aarch64")` NEON in scan.rs (Lanes struct and impl,
  add_bounds, next_reaching) and seg.rs (`spread`), each with a scalar `not(aarch64)` fallback. No runtime
  dispatch, no `target_feature`. `git ls-tree -r 4441791` has no `.cargo/config*`; none in parent
  directories or in CARGO_HOME. (The later branch in `engine-merge/` has since added
  `.cargo/config.toml` with `target-cpu=x86-64-v2` for x86_64: that is after the commit under review,
  and a crate-local `.cargo/config.toml` does not apply when the crate is built as someone's dependency.)
- `rustc --print cfg --target x86_64-unknown-linux-gnu | grep feature`: fxsr, sse, sse2 only.
- Recompiled the reviewer's verbatim copies (`x86/hot.rs`, checked line by line against scan.rs 127-186
  and seg.rs 314-322) with their `libcore.rlib`, `rustc --edition=2021 --crate-type=rlib --target
  x86_64-unknown-linux-gnu -C opt-level=3 -C panic=abort -C target-cpu=<cpu> -L <their x86 dir> --emit asm`
  (scratchpad `vs/x86/`; `vs/asmcount.py` counts instructions / xmm-ymm-zmm ops per function):

| function | x86-64 | x86-64-v2 | x86-64-v3 | x86-64-v4 |
|---|---|---|---|---|
| add_bounds | 55 / 0 SIMD | 55 / 0 | 50 / 0 | 50 / 0 |
| next_reaching | 20 / 0 | 20 / 0 | 20 / 0 | 20 / 0 |
| lanes_reaching | 27 / 0 | 27 / 0 | 121 / 119 | 60 / 58 |
| popcount (incl. ret) | 20 | 2 | 2 | 2 |

  The v4 add_bounds loop body is one block per iteration: two bounds checks (cmpq/jbe), shrxq, movzbl,
  imull, add, shr, addw, cmovbl, movw: about 21 instructions per block per term, against the NEON loop's
  8 blocks per step. Confirmed. (The edition matters only for `#[no_mangle]`: under `--edition=2024` the
  copy does not compile; the reviewer's command passes no `--edition`, so rustc's default applies and it
  compiles; I used 2021.)
- The NEON add_bounds loop is `step_by(8)` (one u64 of bound bytes widened to 8 u16 lanes), while
  seg.rs line 10 says "sixteen blocks at a time" and scan.rs line 6 "add sixteen blocks per step". Confirmed.
- Tantivy side: `bitpacking-0.9.3/src/bitpacker4x.rs` `BitPacker4x::new` picks SSE3 when
  `is_x86_feature_detected!("sse3")` on x86_64 and NEON on aarch64 (lines ~62-76 and ~373-383); the
  tantivy-native Cargo.lock pins bitpacking 0.9.3. Confirmed.

### V4. systems-x86-scalar: NEON versus forced fallbacks on the M4 (re-run)

Binaries built from `engine-review-c` into my own target dirs: `lab-plain` (NEON) and `lab-scalar`
(`--features scalar`). Alternating runs, `K=10 <bin> bench indexes/lab/wiki-2m.v5.idx
data/lab/paradedb-wikipedia.queries.tsv 3`, order plain, scalar, plain, scalar; load average 5.0-5.8
(quieter than during the review). Outputs: scratchpad `vs/scalar/`. Thousands of instructions / cycles per query:

| kind/mode | NEON r1 | scalar r1 | NEON r2 | scalar r2 | cycle ratio |
|---|---|---|---|---|---:|
| or top | 1525 / 474 | 3111 / 708 | 1525 / 467 | 3112 / 705 | 1.50 |
| or count | 1690 / 322 | 2264 / 569 | 1691 / 322 | 2264 / 570 | 1.77 |
| and count | 1335 / 324 | 1693 / 471 | 1335 / 324 | 1693 / 475 | 1.46 |
| span-or top | 6628 / 2105 | 12637 / 3221 | 6632 / 2123 | 12637 / 3203 | 1.52 |
| span-or count | 4179 / 816 | 7333 / 1999 | 4180 / 814 | 7334 / 2012 | 2.46 |
| span-and count | 1468 / 369 | 2195 / 644 | 1469 / 370 | 2193 / 620 | 1.71 |
| and / phrase / span-phr top | 1646 / 3372 / 4277 | 1674 / 3471 / 4379 | | | 1.02-1.04 |

Instructions repeat to 0.1%; cycles to 1-4% at this load. "exact" true on all 12 rows of the scalar
build. The reviewer's 1.3-2.4x (OR and count workloads) reproduces as 1.46-2.46x; ranked AND and
phrases are unaffected, as they said. This is a proxy (aarch64 with the fallbacks; LLVM may vectorize
differently for x86, and on the default x86-64 target every popcount is ~20 instructions on top), so
it is an estimate of the x86 penalty, not an x86 measurement; nobody has run the kernel on x86.

msm-5m, same protocol (one pair, `vs/scalar/m5m-*.txt`): OR top 8005 -> 16789 K-instr, 2411 -> 3657
K-cycles (1.52x), p50 0.297 -> 0.541 ms; OR count mean 0.357 -> 0.695 ms (cycles 2.05x); AND count cycles
1.66x; span-or count 2.12x; ranked AND/phrase 1.03-1.06x. All rows exact. Matches the reviewer's addendum.

### V5. systems-build-merge

Code (engine/src/lib.rs 421-498, 500-604): `build_in`'s worker threads only build the 64 MB-of-text
batches; `merge_to` -> `merged` is one loop on the calling thread. Confirmed. Holdings during the term
loop: `rows: Vec<(u32,u32,u32)>` (12 B/row, a function-scope local, so alive until `merged` returns),
`new_of` (4 B/row), `ids` (8 B/row, moved into the Assembler), the Assembler's `dl` (4 B/row): 28 B per
row. The narrowed dl/ids `Column`s are built in `finish_file`, after `merged` has returned and dropped
`rows`/`new_of`/`pairs`/`at`/`sorted`, so they do not coexist with the term loop: the per-row peak is
~28 B, not the reviewer's ~34 B (minor). Per term: `pairs` (16 B per posting), `term_rows`+`tfs`
(8 B), `at` and `sorted` (two u32 copies of every position, lines 473 and 492: both are always built,
in either row order), plus the term's encoded postings and positions in `Assembler.term` before they are
appended to the spill file. Confirmed. The doc comments of `build_file` (lib.rs 500-502) and of the Python
`build` (lib.rs 786-788) say "in memory that doesn't grow with the corpus": false for the merge.

Runs (`lab-plain` built from engine-review-c, whose `build_in` prints phase times; `/usr/bin/time -l`):

| corpus, docs, threads | parts | parallel phase | merge | total | peak footprint parallel / overall |
|---|---:|---:|---:|---:|---|
| msm 2M, 4 | 10 | 6.5 s | 12.5 s (66%) | 19.0 s | 966 / 966 MB |
| wiki 1M, 1 | 29 | 83.7 s | 36.9 s | 120.7 s | 583 / 825 MB |

(load 5-7.) The merge is two thirds of a 4-thread build here too (reviewer: 69% at msm 2M). The 1M wiki
1-thread build is byte-identical to `indexes/lab/wiki-1m.v5.idx` (`cmp`), as the reviewer said. The
merge added 242 MB over the parallel phase at 1M wiki (reviewer: 327 MB); its 1M merge time was 36.9 s
here against their 26.6 s, so the "at least 66 min at 150M" figure (26.6 s x 150) carries that noise too.

Arithmetic of the 150M extrapolation: 46,632,544 x 75 = 3.50e9 occurrences of "the"; x 8 B (`at` +
`sorted`) = 28.0 GB; postings 1,806,724 x 75 x 24 B = 3.25 GB; per-row 150M x 28 B = 4.2 GB; plus the
term's encoded positions (~9.9 bits/token, 4.3 GB) and the lexicon. 36-40 GB is a fair estimate of the
peak for one 150M-row segment with Wikipedia-like rows. It is an extrapolation from 2M rows, not a run.
Context the finding leaves out: the limit is `build_file`'s policy (always one output segment), not the
format's. `top_k`/`count` take a slice of segments with collection-wide statistics (lib.rs ~380-405), so
a host can build 150M rows as, say, 15 segments of 10M and never run the 150M merge; it then pays a
per-segment query cost the review did not measure.

### V6. systems-collection-merge-in-memory

Code: collection.rs 203-205 `Collection::merged` = `self.write_segment(next_file, &merge(&views(segs))?)`,
and `crate::merge` = `merged(segs, None)?.finish()`: an Assembler with `Words::Mem`, the whole segment in
heap, then `save`. `merge_to` (spilled) exists in lib.rs 417 but the collection does not use it.
Confirmed. The merge rule (collection.rs 165-171) merges the newest adjacent pair with older <= newer
until live sizes strictly decrease: with equal commits this is a binary counter, and every time the
number of commits reaches a power of two the cascade ends in one merge of two halves into a segment of the
whole collection. Confirmed by reading. `commit` holds `self.w` (the writer mutex) throughout, so adds
block during merges: true, but the code says so itself (collection.rs 158, "ponytail: merges run inside
commit, blocking adds (not queries)") and C7 disclaims background merging, so that part is disclosed, not
found. `add` appends to one `Builder` with no size cap until `commit`: true (collection.rs 108-115).

Runs:
- reviewer's `sys coll idx-vs/coll-wiki data/lab/paradedb-wikipedia.txt 250000 2` (my build):
  commit 0: 250,000 rows, peak 330 MB after adds, commit 5.5 s, peak 593 MB, 0.seg 145 MB;
  commit 1: 500,000 rows, peak 604 MB after adds, commit 7.9 s, peak 1077 MB, merged 2.seg 369 MB.
  The merging commit raised the peak by 473 MB (reviewer: 413 MB), but this number mixes in the
  second builder's `finish` (commit 0, with no merge, also raised it by 263 MB).
- Cleaner, my `engine-review-c/examples/vsmem.rs`: the same two segment files merged in a fresh process,
  `vsmem mem engine-review-c/idx/wiki-250000.idx engine-review-c/idx/wiki-500000.idx <out>` (what the
  collection calls) versus `vsmem file ...` (`merge_to`), alternated mem, file, mem:
  mem +1137 MB / +1136 MB peak footprint, file +310 MB, for the same 502 MB output (both outputs 501,541,192
  bytes). The in-memory merge needs about 2.3x the merged segment in heap, so "a heap the size of the
  index" understates it; `merge_to` would cut it 3.7x at this size.

### V7. Extra: the build merge's term selection is a linear scan over all parts (O(parts x terms))

lib.rs 459-466: for every output term, `merged` scans all `segs.len()` heads twice (`min_by` over the
heads' current terms, then `for s in 0..segs.len()` comparing each head to the chosen name). No heap.
`build_file` makes one part per 64 MB of text, so parts grow linearly with the corpus and the merged
term count grows too (Heaps' law): this part of the merge is superlinear in N, on one thread.

Measured with my `engine-review-c/examples/vsmerge.rs` (the first 200,000 wiki rows split into P
segments with positions, then `merge_to` of all of them; same rows and same 564,373 merged terms every
time; two passes, instructions from proc_pid_rusage):

| parts | merge instructions (pass 1 / pass 2) | merge time |
|---:|---|---|
| 4 | 16.97G / 16.96G | 1.4-2.1 s |
| 64 | 21.35G / 21.26G | 1.9-2.1 s |
| 1021 | 56.99G / 56.94G | 6.1-6.2 s |

`sample` of the 1021-part merge (4 s): `_platform_memcmp` + its stub 458 samples and `merge_to`'s own
code (the inlined loop) 328, together ~49% of the merge; `TermIter::next` 116, `Postings::positions`
210, `Assembler::term` 123. Scaling that head scan by parts x terms from this run (P=1021, T=564K, ~3.2 s)
to a 150M-row Wikipedia-like build_file (~4,100 parts of 64 MB; T ~ 42M if the 200K->2M vocabulary
growth, exponent 0.65, holds) gives roughly 1,000 s, on top of the reviewer's linear 66 min. At 2M rows
(55 parts, 2.53M terms) it is under a second, so it is invisible in today's builds. Extrapolation, not a run.

### V8. systems-or-linear-passes and systems-mmap-only-io

OR code (engine/src/scan.rs 437-492): every window, every bounded term runs `add_bounds` over all of the
window's blocks, every unbounded term's postings in the window are decoded (`for_each_bounded`), and
`next_reaching` scans every accumulator. No window-level skip. Confirmed. Counters (V2 runs) double with N:
wiki 1M->2M OR addb x2.004, febpost x1.94, instructions x1.50; msm-5m addb 302,656 and febpost 11,444 per
query, as the reviewer said.

Direct timing instead of a fit (`lab-prof phases`, built with `--features prof`, best of 5):

| | total ms | bound phase (add_bounds + decode) | scoring phase (incl. accumulator scan) |
|---|---:|---:|---:|
| wiki-1m or | 0.081 | 0.016 (20%) | 0.061 |
| wiki-2m or | 0.116 | 0.030 (26%) | 0.082 |
| msm-5m or | 0.607 | 0.092 (15%) | 0.506 |
| wiki-2m span-or | 0.531 | 0.058 (11%) | 0.461 |
| msm-5m span-or | 1.403 | 0.141 (10%) | 1.248 |

The bound phase doubles with N (x1.9) while scoring grows x1.34, so its share rises; that part holds.
But the reviewer's 22-36% comes from a least-squares fit in which `acc` (accumulators scanned) equals the
index's block count for every query, i.e. it is a per-index constant confounded with the intercept: my
refit with their feature set gives `acc` a negative coefficient (-13.6 and -20.4 instructions per
accumulator), and for msm-5m the direct split is 15% of time, not 36%. "A top-10 OR costs about the same
as an exact count" holds in instructions (0.90 wiki-2m, 0.96 msm-5m) but not in cycles (1.47x, 1.77x) or
mean time (1.5x, 2.2x). L1: `sys allocs` on wiki-2m gives a per-query heap high-water of 198 KB (OR top)
and 357 KB (span-or top), on top of 8-64 KB of stack windows, so scan.rs line 3 ("per-query state stays in
L1 however large the segment is") is loose, as the reviewer said; the state does not grow with N.

mmap: `grep -rn -i "advise|MADV|prefetch|populate|huge|pread|io_uring" engine/src` finds only test names
and the SPREAD tables; the only read path is `Mmap::map` (seg.rs 1307), and `from_bytes` takes one
contiguous buffer. Confirmed. `K=10 sys pages` reproduced the reviewer's per-query distinct 16 KB pages
exactly (wiki-2m means 130-502, p99 up to 1,986; msm-5m means 205-639, phrase p99 2,534). For ORs, 55%
(msm-5m) to 86% (wiki-2m) of the pages touched are lexicon/dl/ids pages, which are random. Two errors in
the finding: tin.md (lines 416-419) records i7i.8xlarge as 256 GiB; 64 GB is TIN's v1.0.6 container
limit, not the node. And "each cold page costs one device round trip" ignores the OS's fault-around and
readahead for mapped files, which serve the sequential postings/positions runs; it is right for the random
pages. No cold-cache run was made by anyone, so the cost at 2x RAM is reasoned, not measured.

### V9. Spot checks of the reviewer's "held up" list

- Exactness: "exact" true on every row at K=10 (wiki-2m, msm-5m; NEON, scalar and my `tight` builds),
  K=1000 (wiki-1m) and K=1 (msm-5m) with lab-v5 (`vs/exact-k.txt`).
- Byte identity: confirmed (V5). Allocation per query: confirmed (above; 17-55 allocations).
- Pages: reproduced exactly (V8). NEON intrinsics: by inspection all base AArch64 AdvSIMD.
- Slip: the M4 here has 4 P + 6 E cores (`sysctl hw.perflevel0/1.physicalcpu` = 4/6), not "4 P- plus
  4 E-cores"; 8 threads still fit. I did not re-run `sys mt`.

### V10. State of the later branch (not under review, for the author)

`engine-merge/` at 3462398 already: uses `merge_to` in `Collection::merged` (collection.rs 209-212); says
"eight blocks" in seg.rs line 10 and scan.rs line 6; adds `.cargo/config.toml` with `target-cpu=x86-64-v2`
for x86_64. The last covers popcnt only when this crate is the one being built (cargo does not read a
dependency's `.cargo/config.toml`) and adds no x86 SIMD paths or runtime dispatch.

## Verdicts

| finding | verdict | one line |
|---|---|---|
| systems-and-walk-linear | partly | every measurement reproduces exactly; the diagnosis does not: exact per-64-block bounds (the suggested fix) cut the walk only 10-21% |
| systems-x86-scalar | confirmed | NEON-only, no dispatch, scalar add_bounds/next_reaching to AVX-512, popcount 20 instr; M4 proxy 1.46-2.46x cycles on OR/count; a portability limit, C3 is M4-scoped |
| systems-build-merge | confirmed | one-thread merge (66% of a 4-thread build), memory O(N) incl. 2 u32 copies of the heaviest term's positions; ~28 B/row not 34; plus an O(parts x terms) head scan (extra) |
| systems-collection-merge-in-memory | confirmed | in-memory merge measured at 2.3x the merged segment in heap (+1137 MB vs +310 MB with merge_to); the mutex part was already disclosed |
| systems-or-linear-passes | partly | the linear passes exist and grow x2 per doubling; their share is 15-26% of time (not 36% at msm), the fit behind the shares is confounded, top~count holds in instructions only |
| systems-mmap-only-io | partly | code facts and page counts exact; i7i.8xlarge is 256 GiB not 64 GB; readahead ignored; no claim contradicted, impact unmeasured |

Noise during my runs: load average 3.6-9.2. Instruction counts repeated to 0.1-0.3% between runs; cycles
to 1-4% between paired runs at load ~5; wall-clock build and merge times differed from the reviewer's by
up to 40% (1M wiki merge 36.9 s here vs 26.6 s).
