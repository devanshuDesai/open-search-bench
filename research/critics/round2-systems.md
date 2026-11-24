# Round 2, systems critic: C5 and "will this hold at 150M rows on a cloud node"

Kernel commit 4441791 (read-only tree `engine/`; experiments in the scratch worktree `engine-review-c/`).
Machine: Apple M4 laptop, 16 GB, shared with other jobs (load average 5-11 during this review).
Scratchpad paths below are relative to
`/private/tmp/claude-501/-Volumes-ExternalData-repos-open-search-bench--claude-worktrees-fulltext-search-framework-e3d4ec/e458bdfa-16e5-43dd-bb2b-eb4d8c15dfaf/scratchpad/`
(`$B` = its `sys/bin`); every binary there can be rebuilt from `engine-review-c` with
`CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo build --release --offline --example lab|sys [--features count|scalar]`.
Indexes built for this review: `engine-review-c/idx/`.
Wall-clock numbers below are noisy; instruction counts (proc_pid_rusage) are the primary metric.

Written as I go; each entry says what was run and what came out.

## Log

### 1. Baseline instruction counts (lab-v5, K = 1/10/100/1000) and Tantivy at 1M/2M

`K=$k indexes/lab/lab-v5 bench indexes/lab/<idx> data/lab/<queries> 2` for wiki-1m, wiki-2m, msm-5m and
`K=$k baselines/tantivy-native/target/release/tantivy-lab bench indexes/tantivy-native/<wiki-1m|wiki-full> ... 2`.
Raw tables: scratchpad `sys/*-k*.txt`. "exact" was true on every row (K = 1, 10, 100, 1000; 3 indexes).

Instructions per query (thousands), top-10, 1M -> 2M Wikipedia (same 300-302 queries per kind):

| kind | kernel 1M | kernel 2M | x | Tantivy 1M | Tantivy 2M | x |
|---|---:|---:|---:|---:|---:|---:|
| or | 1013 | 1525 | 1.51 | 3781 | 6607 | 1.75 |
| and | 909 | 1646 | 1.81 | 1307 | 2410 | 1.84 |
| phrase | 2281 | 3374 | 1.48 | 2414 | 4715 | 1.95 |
| span-or | 4168 | 6630 | 1.59 | 21014 | 36873 | 1.75 |
| span-and | 965 | 1748 | 1.81 | 8682 | 13075 | 1.51 |
| span-phr | 2409 | 4274 | 1.77 | 9067 | 17429 | 1.92 |
| or count | 854 | 1691 | 1.98 | 3925 | 7912 | 2.02 |
| and count | 677 | 1335 | 1.97 | 1102 | 2149 | 1.95 |

Both engines grow at 1.5-2.0x per doubling of N; the kernel no faster than Tantivy except span-and
top-10. Ranked AND (1.81x) and the count paths (1.97x) are essentially linear in N.

### 2. Non-aarch64 builds take scalar fallbacks (measured on the M4 with the fallbacks forced)

Scratch worktree feature `scalar` flips the five `cfg(target_arch = "aarch64")` sites (seg.rs `spread`,
scan.rs `Lanes`, `add_bounds`, `next_reaching`) to their `not(aarch64)` code; LLVM may still
auto-vectorize them. Same machine, alternating runs, wiki-2m, K=10, 3 reps
(`$B/lab-neon` vs `$B/lab-scalar bench indexes/lab/wiki-2m.v5.idx ...`; instructions repeat to <0.5%):

| kind/mode | NEON k-instr | scalar k-instr | NEON k-cycles (r1, r2) | scalar k-cycles (r1, r2) |
|---|---:|---:|---|---|
| or top | 1525 | 3115-3123 | 475, 590 | 771, 814 |
| or count | 1691 | 2266 | 321, 333 | 601, 609 |
| and count | 1335 | 1693-1697 | 323, 317 | 506, 489 |
| span-or top | 6630 | 12634-12673 | 2169, 2156 | 3238, 3575 |
| span-or count | 4180 | 7334 | 944, 820 | 2004, 2018 |
| span-and count | 1469 | 2193 | 372, 365 | 619, 617 |
| and / phrase / span-phr top | 1646 / 3373 / 4282 | 1676 / 3481 / 4385 | ~1.0-1.1x | |

And it is worse on a real x86 build: `rustc --print cfg --target x86_64-unknown-linux-gnu` gives only
fxsr, sse, sse2 (no popcnt, no ssse3, no avx2), there is no `.cargo/config` or RUSTFLAGS setting a
target CPU anywhere above the crate, and LLVM lowers a 64-bit popcount on that baseline to 19
instructions including an imul (`clang -target x86_64-unknown-linux-gnu -O2 -S` on
`__builtin_popcountll`), against one `popcnt` with `-mpopcnt`. The kernel calls `count_ones` per
block in counts, ORs of bytes/bitmap terms, `bits::select` (6 per call), `Ef::bucket_start`,
`first`, and per term per scored row in `score`. There is no runtime dispatch
(`is_x86_feature_detected!`) anywhere in src/. Tantivy's bitpacker (bitpacking 0.9.3,
`src/bitpacker4x.rs` lines 72-76, 373-383) selects SSE3 at run time on x86_64 and NEON on aarch64,
so Tantivy keeps its SIMD decode on a default x86 build and the kernel does not.

### 3. Work counters vs N (what grows with the collection, not the answer)

Scratch feature `count` adds Relaxed counters (scan.rs/seg.rs): add_bounds blocks (addb),
accumulators scanned (acc), postings decoded by `for_each_bounded` (febpost), blocks scored, rows
scored, `Postings::block` lookups, `lead_block` calls (lead), stretches visited / skipped (str /
strskip). Tool: `engine-review-c/examples/sys.rs perq` (per query: instructions from the build
without counters, min of 2 passes, proc_pid_rusage overhead subtracted; counters from the build with
them). Indexes: wiki 250K/500K (built here with lab-v5), wiki-1m/2m.v5; msm 1M/2M (built here) and
msm-5m.v5. Same query files at every size. Output: scratchpad `sys/perq/*.tsv`, `an.py`, `an2.py`, `reg.py`.

Mean per top-10 query (wiki 250K/500K/1M/2M):

| kind | addb | febpost | blocks scored | rows scored | lookups | lead | stretches / skipped |
|---|---|---|---|---|---|---|---|
| or | 5563/11952/23541/47185 | 500/921/1916/3724 | 198/367/562/809 | 90/112/127/142 | 370/717/1045/1468 | - | - |
| span-or | 22830/46930/92604/185000 | 928/1588/3369/6393 | 649/1297/2378/3876 | 227/276/351/433 | 1890/.../9830 | - | - |
| and | - | - | - | 129/207/269/276 | 243/385/535/714 | 572/1345/2583/5111 | 57 / 2 at 2M |
| span-and | - | - | - | 85/157/226/310 | 266/507/872/1466 | 517/1131/2176/4308 | 34 / 2 at 2M |

msm 1M/2M/5M: and lead 3678/7349/18289 (stretches 103, skipped 11 at 5M); phrase lead
3559/7103/17621; or addb 60625/121188/302656, febpost 2232/4480/11444, blocks 1924/3002/4901.

So: `lead` (blocks of the rarest term visited by a ranked AND or phrase) is exactly linear in N
and the stretch skip that C5 describes fires on 2-4% of stretches (wiki 2M) and 11% (msm 5M).
Root cause, seg.rs `bound_over` (lines 703-710) and `stretches` (964-972): only Elias-Fano terms
without bound bytes keep per-stretch bytes; a term with bound bytes or a mask form returns its
global `top` for any stretch, and a driver without them is one stretch covering every block
(`stretches` with shift 32). A typical AND (one rare term, one common term) therefore tests the
stretch against the common term's global maximum and almost never skips.

Least-squares fit of instructions on the counters (R^2 0.94-0.99), e.g. wiki ranked AND:
instr = 72K + 233.5*lead + 366.7*lookup + 193*rows; msm: 98K + 191*lead + 371*lookup + 448*rows.
About 200 instructions per driver block visited, before any lookup. Share of instructions in
N-linear counters (addb, acc, febpost, lead): measured at 2M wiki / 5M msm, then extrapolated to
150M rows with each counter's own growth exponent from the last two sizes (extrapolation, not
measurement): ranked AND 75% -> 98% (wiki), 57% -> 87% (msm); OR 23% -> 69%, 36% -> 79%;
span-or 22% -> 53%, 31% -> 60%; phrase 9% -> 35%, 57% -> 85%. Extrapolated mean instructions per
top-10 query at 150M: AND 85M (wiki) / 118M (msm), OR 24M / 118M, phrase 57M / 132M, span-or
170M / 267M. At the measured M4 IPC (~3.3) that is ~6-20 ms per query per M4 P-core; at an i7i
vCPU's ~1.5 IPC and 3.2 GHz (tin.md) ~18-55 ms.

Growth exponents of mean instructions per query (log ratio / log N ratio), consecutive sizes:
or top 0.62/0.54/0.60 (wiki), 0.67/0.62 (msm); and top 1.04/0.82/0.86, 0.81/0.83; phrase top
1.23/0.67/0.56, 0.82/0.78; span-or top 0.77/0.74/0.67, 0.75/0.72; span-and 0.92/0.83/0.86,
0.89/0.92; counts 0.92-1.02.

### 4. Distinct index pages touched per query (mmap working set)

`sys.rs pages`: maps the file itself, `mprotect(PROT_NONE)` before each query, a SIGBUS/SIGSEGV
handler re-enables and records each 16 KB page touched (macOS ARM page size; 4 KB pages on Linux
would give at most these bytes). Output: scratchpad `sys/pages/*.tsv`, `pg.py`.

Mean distinct 16 KB pages per top-10 query, wiki 250K/500K/1M/2M: or 72/111/157/209 (3.4 MB at
2M; p99 590 pages), and 52/77/100/130, phrase 62/102/152/238, span-or 137/212/336/502 (8.2 MB),
span-and 92/124/163/218, span-phr 114/160/225/334 (p99 1986 pages = 32 MB). msm 1M/2M/5M: or
174/235/343 (5.6 MB), and 106/156/261 (p99 1865 = 30 MB), phrase 204/339/639 (10.5 MB, p99 2534 =
41 MB). Growth exponents 0.4-0.7. At 2M wiki the top-10 pages are mostly `dl` and `ids` (random
rows scored: or 67 + 79 of 209) and the lexicon (34 per query: binary search over the mmap'd group
heads, ~2 pages per probe), not postings.
Extrapolated to 150M with those exponents: ~20-110 MB per query (means), p99 several hundred MB
for phrases. TIN publishes 21-31 MB default, 34-106 MB full scoring (logical 8 KB buffer accesses
including hits, Stack Exchange, 150M): the kernel's footprint is in the same range, not lower.
I record this as "holds up, no advantage", not as a defect.

### 5. Build: the final merge is single-threaded and holds the largest term (with its positions) in memory

Scratch `lib.rs::build_in` prints the parallel phase's time and peak footprint (proc_pid_rusage
ri_lifetime_max_phys_footprint) and the merge's time (`$B/lab-build build <corpus> <docs> <out>`):

| corpus, docs, threads | parts | parallel phase | merge (1 thread) | peak footprint parallel / overall |
|---|---:|---:|---:|---|
| msm 1M, 4 | 5 | 5.1 s | 6.3 s | 614 / 638 MB |
| msm 2M, 4 | 10 | 8.7 s | 19.3 s | 1021 / 1021 MB |
| wiki 250K, 4 | 6 | 6.4 s | 8.0 s | 680 / 680 MB |
| wiki 500K, 4 | 15 | 15.6 s | 30.7 s | 1035 / 1035 MB |
| wiki 250K, 1 | 6 | 31.7 s | 4.0 s | 375 / 390 MB |
| wiki 1M, 1 | 29 | 75.3 s | 26.6 s | 550 / 877 MB |

(load average 6-10 from other jobs; times are noisy, but every run spends 56-69% of its wall time
in the merge when built on 4 threads.) The merge (lib.rs `merged`, lines ~421-498) is one loop on
one thread; `build_file`'s threads only cover the batch builds. It also holds, at once: per row
`rows` (12 B, kept alive to the end of the function), `new_of` (4 B), `ids` (8 B), the assembler's
`dl` (4 B), and at `finish_file` the narrowed dl/ids columns (2 + 4-8 B): about 34 B per row; and
for the term being merged `pairs` (16 B per posting, capacity kept from the largest term),
`term_rows` + `tfs` (8 B per posting), `at` + `sorted` (two u32 copies of every position), plus
its encoded postings and positions. Measured heaviest term (`sys heavy`): wiki-2m "the" df
1,806,724 with 46,632,544 occurrences; msm-5m "the" df 4,386,675, 16,454,785 occurrences.
Extrapolated to 150M Wikipedia rows (x75 of 2M): "the" ~3.5 billion occurrences -> ~28 GB for
`at` + `sorted`, ~3.3 GB for its posting tuples, ~5.1 GB of per-row arrays: a merge peak near
36-40 GB, so a 32 GB node (TIN builds 150M in 32 GB) cannot run `build_file` at that size. The
doc comment of `build_file` ("in memory that doesn't grow with the corpus") is false for the merge.
Time: the merge alone was 26.6 s for 1M wiki here; linear extrapolation gives >= 66 min of
single-threaded merge at 150M whatever THREADS is (TIN: 8m10s total for 150M on 8 vCPU). The
claimed build ratios against Tantivy already worsen with N (C4: 43 vs 46 s at 1M, 93 vs 60 s at
2M), as an Amdahl-bound final step predicts.

### 6. x86-64 code generation of the fallbacks (actual x86 assembly)

No x86 std is installed, so: `core` built from the Homebrew rust-src for x86_64-unknown-linux-gnu
(`RUSTC_BOOTSTRAP=1 rustc --crate-name core --target x86_64-unknown-linux-gnu -C opt-level=3
.../library/core/src/lib.rs`), a stub `compiler_builtins`, then a `#![no_std]` file with verbatim
copies of the non-aarch64 `add_bounds`, `next_reaching`, `Lanes::{add, any_reaching, reaching}`,
`spread` and a `count_ones`, compiled with `-C opt-level=3 -C target-cpu=x86-64 | x86-64-v3 |
x86-64-v4 --emit asm` (scratchpad `x86/hot.rs`, `x86/hot-*.s`). Instruction / SIMD-op counts:

| function | x86-64 | x86-64-v3 (AVX2) | x86-64-v4 (AVX-512) |
|---|---|---|---|
| add_bounds | 55 / 0 SIMD | 50 / 0 | 50 / 0 |
| next_reaching | 20 / 0 | 20 / 0 | 20 / 0 |
| Lanes::reaching | 27 / 0 | 121 / 84 | 60 / 37 |
| Lanes::any_reaching | 26 / 22 | 11 / 6 | 6 / 2 |
| count_ones | 20 (SWAR + imul) | 1 popcnt | 1 popcnt |

`add_bounds` stays a scalar loop even at AVX-512: per block a `shrx`, `movzbl`, `imul`, add,
saturating `cmovb` and two bounds checks (~19 instructions per block per term), where the NEON
path does 8 blocks per ~6 instructions. `next_reaching` is one `cmpw`+branch per accumulator. At
msm 5M the mean ranked OR sums 302,656 block bounds per query (counter `addb`): ~5.7M extra
instructions per query on x86 against a NEON total of 8.1M; at 150M (extrapolated addb 9.0M) the
x86 bound pass alone is ~170M instructions per query. (Also: seg.rs line 10 and scan.rs line 6 say
bounds are summed "sixteen blocks" per step; the NEON loop does eight.)

### 7. Ranked queries cost about as much as counting every match

Same lab-v5 tables as section 1 (instructions per query, thousands, K=10):

| | top-10 | count | top / count |
|---|---:|---:|---:|
| wiki 2M or | 1525 | 1691 | 0.90 |
| wiki 2M and | 1646 | 1335 | 1.23 |
| wiki 2M span-and | 1748 | 1469 | 1.19 |
| msm 5M or | 8006 | 8395 | 0.95 |
| msm 5M and | 6422 | 2750 | 2.34 |
| msm 5M span-and | 2401 | 2107 | 1.14 |

The exact top-10 of an AND costs 1.1-2.3x an exact count of all its matches, and a top-10 OR
about the same as its count: the bounds save divisions, not the block-level walk. At msm 5M the
kernel's ranked AND equals Tantivy's (6,422K vs 6,516K instructions, 1,687K vs 1,678K cycles,
`tv-msm-5m-k10.txt`).

### 8. Collection merges in memory

`sys coll <dir> data/lab/paradedb-wikipedia.txt 250000 2` (Collection::open, 250K adds, commit,
250K adds, commit; the second commit merges the two segments by the size rule):

    commit 0: rows 250000  add 11.7s (peak 324 MB)  commit 2.0s  peak after commit 457 MB  segments ["0.seg 145 MB"]
    commit 1: rows 500000  add 19.6s (peak 461 MB)  commit 14.5s  peak after commit 874 MB  segments ["2.seg 369 MB"]

The merging commit raised the peak footprint by 413 MB for a 369 MB merged segment: collection.rs
`Collection::merged` calls `crate::merge` (in-memory `Assembler`, `Words::Mem`) and then saves,
instead of `merge_to` (spilled). The size rule merges until segment sizes strictly decrease, so a
collection of N rows eventually merges two segments of ~N/2: at 150M Wikipedia-like rows with
positions (~700 B/row, section 4 table) that is a ~100 GB heap during one commit, which also holds
the writer mutex (adds block) for the whole merge (14.5 s at 500K rows here).
Also measured: `Index::row_of`'s first call (sort of all rows by id, run on the first delete per
segment in a process) is 0.04/0.08/0.11 s and 4/8/20 MB at 1M/2M/5M rows; ~3-4 s and 600 MB per
150M-row segment by extrapolation. Tolerable; noted, not a finding.

### 9. What held up

- Exactness: lab "exact" column true for K = 1, 10, 100, 1000 on wiki-1m, wiki-2m, msm-5m (36
  workload rows each); also true with the scalar fallbacks forced (`lab-scalar`, K=10, wiki-2m).
- Builds are byte-identical across thread counts: `cmp` of wiki 250K built on 4 vs 1 threads, and
  of wiki 1M built here on 1 thread vs `indexes/lab/wiki-1m.v5.idx`.
- Per-query heap allocation does not grow with N (counting global allocator, `sys allocs`): 17-55
  allocations and 1.5-135 KB per query, max live 363 KB (span-or window lists), identical at 1M
  and 2M wiki and similar at 5M msm.
- Thread scaling (`sys mt`, wiki-2m, 3 s per point, two passes in opposite orders, load 7-11):
  OR top-10 6.0-8.2K qps on 1 thread, 28.6K on 4, 39.8-41.8K on 8 (4.9-7.0x); AND top-10
  6.1-8.2K -> 37-42K; span-or 1.1-1.9K -> 9.5-9.8K; OR count 8.1-12.4K -> 53-62K. No sign of the
  2.1x eight-client OR ceiling recorded in simd-hw.md for the older design.
- Instruction growth vs Tantivy 1M -> 2M (section 1): the kernel grows no faster than Tantivy on
  any top-10 workload except span-and, so the instruction ratios of C3 are not an artefact of the
  1M/2M sizes; OR top-10 grows clearly slower (exponent ~0.6 vs ~0.8).
- Distinct pages per query grow at exponent 0.4-0.7 (section 4); comparable to TIN's figures.
- NEON code uses only ARMv8.0 AdvSIMD intrinsics (vqtbl1q_u8, vtstq_u8, vqaddq_u8, vmaxvq_u8,
  vaddv_u8, vcgeq_u16, vmovn_u16, vtbl1_u8), so Graviton/Axion get the same paths as the M4.

### 10. Addenda

- Scalar fallbacks on msm 5M (same protocol as section 2, two alternating pairs): OR top-10 8,007-8,083K
  -> 16,789-16,802K instructions, 2,397-2,756K -> 3,661-3,729K cycles, median 0.30-0.35 -> 0.55 ms;
  OR count 1,365-1,434K -> 2,794-2,809K cycles (mean 0.34 -> 0.70 ms); AND count 580-594K ->
  962-971K cycles; span-or count 1,620-1,653K -> 3,419-3,775K cycles; ranked AND/phrase ~1.03x.
  The kernel would still beat Tantivy's OR on this machine (Tantivy OR top-10 median 1.30 ms, count
  mean 7.9 ms), but C3's OR/count margins shrink 1.4-2.4x, before the x86-only popcount cost.
- `cargo test --features scalar --lib` in the scratch worktree: 39 passed. The fallbacks are correct,
  only slow.
- No madvise, prefetch or huge-page code anywhere in src/ (`grep -rn "advise|MADV|prefetch|populate|huge"`):
  the only I/O path is a synchronous page fault through `memmap2::Mmap::map`. Index bytes per row
  measured: 673.5 (wiki 2M, positions 57% of it), 143.7 (msm 5M); at 150M rows that is ~101 GB and
  ~22 GB (TIN: 50.7 GB for 150M Stack Exchange; its benchmark node has 64 GB).

### 11. Growth 1M -> 2M Wikipedia by K (lab-v5, thousands of instructions per query; exponent in brackets)

| kind | K=1 | K=10 | K=100 | K=1000 |
|---|---|---|---|---|
| or | 570 -> 925 (0.70) | 1013 -> 1525 (0.59) | 2586 -> 3803 (0.56) | 8335 -> 11482 (0.46) |
| and | 715 -> 1341 (0.91) | 909 -> 1646 (0.86) | 1360 -> 2305 (0.76) | 2145 -> 3782 (0.82) |
| phrase | 883 -> 1512 (0.78) | 2281 -> 3374 (0.56) | 3411 -> 6262 (0.88) | 4040 -> 7541 (0.90) |
| span-or | 1596 -> 2644 (0.73) | 4168 -> 6630 (0.67) | 10509 -> 16035 (0.61) | 32953 -> 47602 (0.53) |
| span-and | 815 -> 1485 (0.87) | 965 -> 1748 (0.86) | 1259 -> 2177 (0.79) | 2060 -> 3400 (0.72) |
| span-phr | 1102 -> 1972 (0.84) | 2409 -> 4274 (0.83) | 3500 -> 6099 (0.80) | 6253 -> 10099 (0.69) |

The smaller K, the closer to linear: the fixed per-N passes dominate exactly where pruning
should help most (K=1 ranked AND: exponent 0.91).

## Verdict (summary of the above)

Measured up to 5M rows, nothing breaks and nothing is wrong: exactness held at K = 1-1000, builds
are byte-identical across thread counts, per-query allocation is constant, 8 threads scale 5-7x.
But the C5 design is not sublinear where it matters: ranked AND and phrase walk every block of the
rarest term (the stretch skip fires on 0.3-11% of stretches), ranked AND costs 1.1-2.3x an exact
count and equals Tantivy at 5M MS MARCO; OR's bound pass and decode are N-linear and become the
majority of its cost by 150M (extrapolated). The NEON-only hot loops are scalar on every x86 level
including AVX-512, with no runtime dispatch and no popcnt on the default target. At 150M rows the
build's single-threaded merge needs ~36-40 GB and over an hour, a Collection commit that merges
the halves needs a heap the size of the index (~100 GB for Wikipedia-like rows), and the only I/O
path is synchronous mmap faults on an index larger than a 64 GB node's RAM.
