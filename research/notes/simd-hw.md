# SIMD, caches and cloud hardware: research notes

Scope: what the target CPUs really offer (caches, memory bandwidth, SIMD extensions, SMT), what
Rust can use today, and what that means for each hot loop of the bitbm25 kernel at 150M+ rows.
Companion notes: `pruning.md` (algorithms; its Idea 4 is the windowed dense accumulator that this
file sizes and costs), `tin.md`, `paradedb.md`, `features.md`.

Claim tags: **[V]** verified (I read the primary source or ran the command), **[L]** likely
(secondary source or strong inference), **[U]** unverified, **[E]** my own estimate or arithmetic
from verified inputs. Source ids (S1...) are listed in section 7; `L:` means a local file.

Nothing in this file was benchmarked: builds and benchmarks were out of scope for this agent. Every
cycle count for our own loops is an estimate from published instruction tables and must be
measured before it is quoted anywhere.

---

## 1. Summary

1. **The laptop flatters the kernel exactly where 150M rows will hurt.** An M4 P-core has a 128 KB
   L1d and a 16 MB L2 (shared by 4 cores) at 5-8 ns, 16 KB pages, and no L3 [V]. Graviton4, Axion,
   Emerald/Granite Rapids give each core 48-64 KB L1d and 2 MB L2; Zen 4/5 give 32-48 KB and 1 MB.
   Past L2, a hit costs 25 ns on Graviton4's L3 and 39-48 ns on Sapphire Rapids' L3 with 4 KB
   pages [V]. Any per-query state between 2 MB and 16 MB is L2-speed on the laptop and 3-8x
   slower per random access in the cloud. Per core, general code runs at about 0.5x (Graviton4)
   and 0.6x (i7i core, sibling idle) of the M4 [V, Geekbench 6]; an i7i vCPU with its sibling busy
   is about 0.35-0.4x [E].
2. **Today's OR path allocates 0.69 bytes of per-query state per row** (12 bytes per block of
   dense arrays, then 16 bytes per touched block for the candidate vector and again for the heap)
   and moves about 1.2-1.5 bytes per row through memory [E from L:lib.rs]. At 4.64M rows the dense
   part is 870 KB and fits every L2. At 150M rows with one frequent term it is 28 MB zeroed plus
   up to 75 MB of candidates and heap, 180-225 MB of traffic per query, DRAM-resident on every
   target, the M4 included. A core gets 12-37 GB/s of DRAM when the socket is idle and only
   3.8-6.8 GB/s when it is busy [E from V], so this bookkeeping alone costs 5-19 ms per query on an
   idle machine and 26-59 ms on a busy one.
3. **The cure is to keep all per-query state in L1** (window of 4,096 blocks: 8 KB of u16 sums and
   a 512-byte liveness mask), which fits even Zen 4's 32 KB L1d and half of an SMT-shared 48 KB
   L1d. A scatter into an L1-resident accumulator costs about 2 cycles per entry (0.5-0.9 ns);
   into a DRAM-resident one it is bounded by bandwidth for dense terms (1-3 ns per entry) and by
   memory-level parallelism for sparse ones (2.4-5.5 ns per entry) [E from V].
4. **SIMD menu.** Every x86 target (Sapphire/Emerald/Granite Rapids, Zen 4, Zen 5) has
   AVX-512 F/BW/VL/DQ/VBMI/VBMI2/BITALG/VPOPCNTDQ/GFNI; only Zen 5 has VP2INTERSECT [V by lscpu
   for Sapphire Rapids, Granite Rapids, Zen 4 and Zen 5; L for Emerald Rapids].
   AVX-512 no longer costs frequency on these parts [V]. Zen 4 must never compress-store to memory
   (142 cycles) [V]. Gathers are slow or microcoded on AMD and unnecessary for us. On ARM,
   Graviton4/Axion/Cobalt implement SVE2 at 128 bits, so SVE gives no width over NEON, its
   COMPACT works only on 32/64-bit lanes, and stable Rust has no SVE intrinsics [V]. Plan: NEON
   only on ARM; x86-64-v3 and an "Ice Lake" AVX-512 tier on x86, both on stable Rust >= 1.89 [V].
5. **Division is the scoring cost on ARM.** Neoverse V2 divides f32 at about one lane per cycle
   whether scalar or 4-wide [V, SWOG], so vectorising exact BM25 buys nothing there; rows must be
   filtered before dividing. x86 has real vector dividers [U on exact numbers].
6. **Address translation is invisible on the laptop and large in the cloud.** A 100 GB index with
   4 KB pages needs 200 MB of last-level page tables, against an L2 TLB reach of 8 MB (Neoverse
   V2, Golden Cove) [V/E]. Huge pages shrink that to 400 KB of tables. For file mappings this needs
   `MADV_HUGEPAGE`, XFS or ext4 large folios and a kernel with the December 2024 readahead fix; in
   Postgres it comes from `huge_pages=on` for `shared_buffers` [V].
7. **mmap is acceptable only while the index fits in RAM and is read-only** (the CIDR 2022 paper's
   own prescription) [V/L]; the public benchmark runs with the index at twice `shared_buffers`, and
   in Postgres the kernel must read through the buffer manager anyway. The "file is one contiguous
   buffer" assumption in `Index::from_bytes` does not survive either case.

---

## 2. Findings

### 2.1 Target hardware, per vCPU

| Platform | CPU | a vCPU is | clock | L1d | L2 per core | L3 | DDR |
|---|---|---|---|---|---|---|---|
| AWS i7i (TIN benchmark) | Xeon Platinum 8559C, Emerald Rapids | 1 of 2 hyperthreads [V S7b] | 3.2 GHz all-core turbo, 4.0 max [V S7] | 48 KB [V S8] | 2 MB [V S8] | 320 MB per 48-core socket [V S8] | DDR5-5600 [V S7c] |
| AWS i8g/c8g/m8g/r8g | Graviton4, Neoverse V2 | a full core [V S5] | 2.8 GHz (2.7 on 48xlarge), no turbo [V S1] | 64 KB [V S1,S9] | 2 MB [V S1,S9] | 36 MB shared by up to 96 cores [V S1,S6] | 12 x DDR5-5600 [V S5] |
| AWS m7i/c7i | Xeon 8488C, Sapphire Rapids | hyperthread [V S9] | - | 48 KB [V S9] | 2 MB [V S9] | 105 MB [V S9] | DDR5 |
| AWS m8i/c8i/r8i | Xeon 6975P-C, Granite Rapids | hyperthread [V S9,S11] | 3.9 GHz [V S9] | 48 KB [V] | 2 MB [V] | 480 MB [V] | DDR5-7200 [V S9] |
| AWS m7a | EPYC 9R14, Zen 4 | a full core, SMT off [V S9,S10] | 3.7 GHz max [V S10] | 32 KB [V S9] | 1 MB [V S9] | 8 MB visible to a 2-vCPU guest (4 MB per core) [V S9] | DDR5-4800 [L] |
| AWS m8a | EPYC 9R45, Zen 5 (Turin) | a full core [V S10] | 4.5 GHz max [V S10] | 48 KB [V S9] | 1 MB [V S9] | 8 MB visible to a 2-vCPU guest [V S9] | DDR5-6400 [V S9] |
| GCP C4A | Axion, Neoverse V2 | a full core, no SMT [V S12] | - | 64 KB [V S12] | 2 MB [V S12] | 80 MB shared by 72 cores [V S12] | DDR5-5600 [L S12] |
| Azure Cobalt 100 | Neoverse N2 | a full core | - | [U] | [U] | [U] | - |
| Dev laptop | Apple M4, 4P + 6E | a core | 4.41 GHz P [V S27] | P 128 KB, E 64 KB [V L:sysctl] | P 16 MB shared by 4, E 4 MB shared by 6 [V L:sysctl] | none exposed [V S27] | LPDDR5X |

Consequences:

- **"8 vCPU" means 4 cores on i7i and 8 cores on i8g** if the container is pinned to sibling
  pairs (PlanetScale does not say; `tin.md`). Two hyperthreads share one 48 KB L1d and one 2 MB L2.
  Budget per-query state at half of each on Intel.
- **Graviton4's L3 is small and shared**: 36 MB for 96 cores is 0.375 MB per core [E]. Treat
  Graviton4 as "2 MB of cache per core, then DRAM". Emerald Rapids has 6.7 MB of L3 per core, but
  it is slow (below).
- NUMA: Graviton4 is one node except 48xlarge [V S1]; the 8559C is 48 cores per socket and shows
  two nodes only at 192 vCPUs [V S8], so the 8xlarge benchmark shapes are single-node [L].

Cache and memory latencies [V unless noted]:

| | L2 hit | L3 hit | DRAM, random | source |
|---|---|---|---|---|
| Neoverse V2 (Graviton4) | 11 cycles | 68 cycles = 25 ns | - | S6 |
| Sapphire Rapids | 16 cycles | 39 ns with 4 KB pages; 48.5 ns once the L2 TLB is exceeded | - | S41 |
| Zen 4 | 14 cycles | (fast L3, AMD's strength) | - | S6, S42 |
| Granite Rapids m8i | | | 133 ns | S9 |
| Zen 5 m8a | | | 142 ns | S9 |
| Graviton5 m9g | | | 96 ns | S9 |
| Apple M4 P-core | 4.7-8.2 ns up to 10 MiB, 14 ns at 16 MiB | none | 90-92 ns | S27 |

TLB [V]: Neoverse V2 has a 48-entry L1 DTLB and a 2,048-entry L2 TLB, 5 cycles (S6). Golden Cove
has 2,048 STLB entries, of which 1,024 can hold 2 MB pages and 1,024 can hold 1 GB pages (S41).
Zen 4: 72-entry L1 DTLB, 3,072-entry L2 DTLB (S6). Reach with 4 KB pages is therefore 8-12 MB; with
2 MB pages 2-6 GB [E].

### 2.2 Memory bandwidth and memory-level parallelism

- Graviton4, one core, sequential [V S4]: 321 GB/s from L1, 95 from L2, 78 from the LLC, **37 GB/s
  from DRAM**. STREAM on `m8g.medium` (1 vCPU): copy 47.5, triad 39.3 GB/s [V S42]. Chips and
  Cheese measured 28 GB/s read for one core [V S42].
- Graviton4, 64 vCPUs busy: triad 434.5 GB/s, i.e. **6.8 GB/s per core** [V S42, division mine].
- Sapphire Rapids 8470: 273 GB/s measured for 52 cores, **5.25 GB/s per core, 2.6 per
  hyperthread**; Genoa 9684X: 360 GB/s for 96 cores, **3.75 GB/s per core** [V S42, division mine].
- One core alone: Zen 4 pulls about 37 GB/s from DRAM; Sapphire Rapids is "2 to 3x" lower than AMD
  once outside L2 [V S42], so roughly 12-18 GB/s [E].
- **Concurrent cache misses one core can sustain** (Lemire, July 2026, 1 GiB pointer chase) [V S9]:
  Graviton4 18, Graviton5 19, Ice Lake 20, Granite Rapids 30, Zen 3 22, **Zen 5 58**; Broadwell and
  Cascade Lake 10. Random-access throughput of one core: Granite Rapids 13.3 GiB/s, Zen 5 24.5,
  Graviton5 12.0. Sapphire/Emerald Rapids were not in the text I read; between 20 and 30 [L].
- Rule for scan-heavy plans [E]: `bytes moved per query x QPS per core <= 3.8-6.8 GB/s` when the
  socket is busy, and at most 12-37 GB/s when it is idle. A plan that moves 28 MB per query cannot
  exceed about 135-240 QPS per core on a busy socket even if it computes nothing.

### 2.3 AVX-512: which extensions exist, and what they cost in frequency

Flags read from `lscpu` on the instances [V S9, S11]:

| | F BW VL DQ CD | VBMI | VBMI2 (compress/expand bytes) | BITALG | VPOPCNTDQ | GFNI | VP2INTERSECT | FP16 |
|---|---|---|---|---|---|---|---|---|
| Sapphire Rapids (m7i) | yes | yes | yes | yes | yes | yes | no | yes |
| Granite Rapids (m8i) | yes | yes | yes | yes | yes | yes | no | yes |
| Zen 4 (m7a) | yes | yes | yes | yes | yes | yes | no | no |
| Zen 5 (m8a) | yes | yes | yes | yes | yes | yes | **yes** | no |
| Emerald Rapids (i7i) | yes [V S8] | same as Sapphire Rapids [L] | | | | | no [L] | yes [V S8] |

- **Frequency.** Emerald Rapids 8592+: peak 2.95 GHz with AVX-512 vs 3.01 GHz without, over 68
  benchmarks, still reaching 3.9 GHz turbo [V S14]. Ice Lake server lost about 175 MHz; Sapphire
  Rapids and Genoa show no drop [V S14]. Ice Lake client: 100 MHz with one core active, nothing
  otherwise; Rocket Lake: nothing [V S15]. Zen 5 has no fixed offset; worst case 5.7 to 5.3 GHz
  under heavy 512-bit load on desktop [V S16]. Intel still publishes lower AVX-512 and AMX turbo
  bins for its Xeon 600 workstation parts [L S14b, headline only]. Integer compare, compress and
  popcount loops are "light"; treat the cost as zero on cloud parts and confirm with one run.
- **Width.** Zen 4 executes 512-bit operations on 256-bit datapaths; Zen 5 is AMD's first core
  with full 512-bit datapaths [V S14, S16]. Intel issues 512-bit operations on ports 0 and 5 only, and byte permutes
  and `vpcompressb` on port 5 alone [V S22], so shuffle-heavy AVX-512 code on Intel is
  port-5-bound.
- **Zen 4 compress-store hazard.** `vpcompressd/w/b` with a memory destination is microcoded on
  Zen 4: 142 cycles per instruction (Yee) and 256 micro-ops (Lemire); simdjson's minifier went from
  1.25 to 22 GB/s by compressing to a register and storing separately [V S17, S18]. Expand-load is
  fine on Zen 4 [V S17]. Zen 5 fixed it (3 cycles per store) [V S17]. Rule: always register form
  plus an unmasked store, advance by popcount.
- **VP2INTERSECT** was microcoded on Tiger Lake (about 25 cycles, 46 micro-ops), removed by
  Intel, and is 1 cycle on Zen 5 [V S17]; an AVX-512F emulation that returns one mask beats the
  Tiger Lake instruction [V S19]. Not worth a code path: only Zen 5 has it and our intersections
  are bitmap ANDs, not sorted-list merges.
- **Gathers.** Intel's Downfall microcode fix costs up to 50% on gather-heavy code for Skylake
  through Ice Lake/Tiger Lake [V S37]; Sapphire and Granite Rapids report "Not affected" [V S9].
  LLVM's model for Sapphire Rapids gives a 16-element `vpgatherdd` latency 30, one per 5.3 cycles;
  AMD lists gathers as microcode on Zen 3/4/5 [L S37]. A code base measured its AVX2 gather loop
  slower than scalar under the mitigation and noted "Zen 4 gathers are also slow" [L S37].
  Conclusion: design layouts so the kernel never gathers.
- `PDEP/PEXT` are fast on Intel and on Zen 3+, microcoded and very slow on Zen 1/2; Tantivy keeps
  a PDEP-based select commented out for that reason [V L:tantivy dense.rs].

### 2.4 ARM: NEON, SVE2 at 128 bits, and Apple's SME

- Graviton4 flags [V S3, S9]: `asimd sve sve2 svebitperm sveaes svepmull svesha3 svei8mm svebf16
  i8mm bf16`. SVE vector length is 128 bits ("4x128b Neon or 4x128b SVE2") [V S5, S21]. Axion is the
  same core [V S12]; Cobalt 100 is Neoverse N2, also 128-bit SVE2 [V S13].
- Neoverse V2 Software Optimization Guide, latency / instructions per cycle [V S21]:

  | instruction group | latency | per cycle |
  |---|---|---|
  | ASIMD add, compare, logical, `CNT`, `TBL` (1-2 tables), `ADDP/UADDLP` | 2 | 4 |
  | ASIMD `SHRN`, shifts | 2 | 2 |
  | ASIMD `ADDV/UADDLV` 4S / 8H / 16B | 3 / 5 / 6 | 2 / 2 / 1 |
  | ASIMD `FDIV` 4 x f32 | 7-10 | 2/9 to 2/7 |
  | ASIMD `FDIV` 2 x f32 | 7-10 | 4/9 to 4/7 |
  | SVE `COMPACT` | 3 | 1 |
  | SVE `MATCH/NMATCH` | 2 | 1 |
  | SVE `HISTCNT/HISTSEG` | 2 | 4 (as extracted; re-check before relying on it) |
  | SVE `BDEP/BEXT/BGRP` (vector PDEP/PEXT) | 6 | 1/2 |
  | SVE compare to predicate | 4 | 1 |
  | SVE gather load, 32-bit / 64-bit elements | 9 / 10 | 1 / 1/2 |
  | SVE contiguous load | 6 | 3 |

  The two `FDIV` rows say the divider retires about one f32 lane per cycle regardless of vector
  width: 4 lanes per 3.5-4.5 cycles or 2 lanes per 1.75-2.25 cycles [E from V].
- NEON has no movemask and no compress. The accepted substitutes [V S20, S43]: `SHRN #4` turns a
  16-byte compare into a 64-bit nibble mask in one instruction (10-15% faster `strlen`, 3.5-4.5%
  faster zstd levels 5-9); for long runs test a reduced maximum (`UMAXP`) first and extract the
  mask only on a hit; compress by indexing a table of shuffle patterns and applying `TBL`
  (16 x 16 bytes for four 32-bit lanes; two 256-entry tables for bytes, as simdjson does), always
  storing the full vector and advancing by popcount. Measured on an M3: table compress of `u32`
  1.4x and of `u8` 3.3x faster than a scalar loop at 50% selectivity [L S43].
- SVE2 `COMPACT` exists only for 32- and 64-bit elements; byte and word forms arrive with SVE2.2,
  which no hardware implements [V S22]. At 128 bits `COMPACT` handles 4 lanes at 1 per cycle: no
  better than NEON + `TBL`.
- **The local Tantivy fork already ships this pattern** [V L:tantivy]:
  `bitpacker/src/filter_vec/neon.rs` (compare, AND with bit weights, `vaddvq_u32` to a 4-bit mask,
  16-entry table, `vqtbl1q_u8`, full store, advance by popcount), `avx2.rs`, and `sve.rs` written
  in `asm!` with `cmphs`, `cntp`, `compact` because "the SVE intrinsics are not available in
  stable Rust". SVE is compiled out on Apple targets.
- Apple M4 [V S27, L:sysctl]: `FEAT_SME` and `FEAT_SME2` present, no SVE outside streaming mode
  (an SVE instruction faults); streaming vector length 512 bits; the SME unit is one shared
  coprocessor per cluster reached through L2; streaming-mode `FMLA` reaches 31 GFLOPS against 107
  for NEON on a P-core; `COMPACT`, `MATCH`, `HISTCNT` are not available in streaming mode [L S27].
  SME is useless for search kernels. `hw.cachelinesize` is 128 and `hw.pagesize` 16384 [V
  L:sysctl]; Apple's guide gives 64-byte L1 lines and 128-byte L2 lines [L S27]. The P-core is
  about 10 wide with a reorder window near 3,000 instructions; the E-core window is about 513 [L
  S27]. Neoverse V2: decode 6, rename 8, ROB 320 [L S13].

### 2.5 Rust: what compiles on stable

- **AVX-512 is stable since Rust 1.89 (7 August 2025)**: the `avx512*` target features (including
  `avx512vbmi2`, `avx512bitalg`, `avx512vpopcntdq`, `avx512vp2intersect`, `gfni`) and about 857
  intrinsics [V S23]. `#[target_feature]` functions and value-based intrinsics became callable
  without `unsafe` in 1.86/1.87 [L S23].
- **SVE is nightly only.** The intrinsics landed in stdarch on 15 April 2026 behind
  `stdarch_aarch64_sve`; RFC 3838 (scalable vector types) is still open; stabilisation depends on
  the `Sized` hierarchy work in the 2026 project goals [V S24]. On stable the only route is
  `asm!`, as Tantivy does.
- **`std::simd` (portable SIMD) is nightly only**; the tracking issue is still open and blocked on
  design questions [V S25].
- **Dispatch.** `is_x86_feature_detected!` caches in an atomic, but each use reloads it and the
  compiler will not inline across a `#[target_feature]` boundary, so detection inside a hot loop is
  slow; dispatch once at a high entry point and keep an unbroken inlined call tree below it [V
  S26]. The `multiversion` crate generates clones and a cached function pointer; by default it
  enables AVX-512 only at the Ice Lake feature level, citing the old frequency penalties [V S26].
  NEON needs no detection on aarch64.

### 2.6 Building blocks: published speeds

- **Population count** [V S35]: `popcnt` 1.01 cycles per 64-bit word; AVX2 Harley-Seal 0.52 for
  arrays of 8 KB and up; scalar tricks 2.4-5.2. With AVX-512 the carry-save adder is two
  `vpternlogd`, and `VPOPCNTQ` counts 8 words per instruction; one benchmark shows 8.4x over a
  guarded scalar loop on Rocket Lake [L S35]. Past the caches every variant is bandwidth-bound [L
  S35].
- **Bit unpacking** [V S36]: SIMD-BP128 decodes 2.3 billion integers per second including delta
  decoding (1.5 cycles per integer, 2012 Core i7); simdcomp claims about 0.3 cycles per integer on
  Skylake; FastLanes' interleaved layout reaches 70 values per cycle (3-bit into 8-bit) on AVX-512
  from auto-vectorised scalar code. The `bitpacking` crate that Tantivy uses has SSE3 **and NEON**
  `BitPacker4x` back ends on its master branch (whether the pinned 0.9.3 includes the NEON one I
  did not check), so "Tantivy is scalar on ARM" must not be claimed.
- **Search in sorted arrays** [V S29]: on a 1-4 GB array of `u32` binary search costs 1,150 ns
  per lookup; the Eytzinger layout with prefetch 200-240 ns; an S+-tree with 16-key nodes and SIMD
  node search 115 ns; batching 16 or more lookups 45 ns; adding prefetch 30 ns; interleaving 27 ns.
  Space overhead 6.25%. Batch gains saturate at 12-16 on that Intel laptop, matching its line-fill buffers.
  Interpolation search (SIP) is up to 4x faster than an optimised binary search on uniform keys and
  can be thousands of times slower on skewed ones; TIP is 2-3x faster on some skewed sets [V S30].
- **Hiding cache misses** [V S31]: group prefetching, software-pipelined prefetching and AMAC speed
  up large hash probes 2.8x, 3.8x and 4.3x; AMAC reaches 4.45x on tree search and keeps its gain
  under skew. When the structure fits the cache all of them lose: the plain loop is up to 2.7x,
  2.9x and 5.1x faster than group prefetching, AMAC and coroutines.
- **Block-max pruning in practice.** BMP's source [V S32]: per-term block maxima are `u8`, query
  weights `u8`, sums `u16` with `saturating_add` in a loop the compiler vectorises; the threshold
  is primed with each term's stored k-th score; only blocks above it go into 65,537 buckets indexed
  by bound, drained from the top with a prefetch of the next block. The superblock paper [V S33]
  reports that accumulating one superblock at a time for all terms is up to 1.89x faster than one
  term at a time over all blocks, purely from L1 reuse. Lucene 10.2/10.3 [V S34]: dense postings
  blocks stored as bit sets, 4,096-document inner windows with a bit set and a score array,
  branchless SIMD filtering of scores under the threshold; counting disjunctions 77% to 4x faster
  than 10.1 and top-100 40% faster than 10.2; making the `score >= min` branch a conditional move
  gained about 5%.
- **Top-k collection.** Tantivy buffers 2k hits and truncates with `select_nth_unstable`,
  publishing the median as the new threshold [V L:tantivy top_score_collector.rs]. Our `TopK` is a
  `BinaryHeap` with a peek before push [V L:lib.rs 1206-1230]; for k = 10 the heap is not a cost.

### 2.7 Huge pages, mmap and explicit I/O

- Linux file-backed huge pages [V S39]: the kernel documentation still says THP "only works for
  anonymous memory mappings and tmpfs/shmem"; in practice, since 5.18 the page cache has large
  folios and "page fault will allocate PMD-order pages if `MADV_HUGEPAGE` is set" on file systems
  that support them (XFS; ext4 in some configurations). Until a December 2024 fix (sent to stable),
  a 1 GB file read through `MADV_HUGEPAGE` with the default 128 KB `read_ahead_kb` ended with 4 MB
  PMD-mapped instead of 1 GB. `CONFIG_READ_ONLY_THP_FOR_FS` (khugepaged and `MADV_COLLAPSE` for
  read-only files) is experimental and is being removed in 2026 in favour of large folios.
  `MADV_COLLAPSE` exists since 6.1.
- PostgreSQL [V S40]: `huge_pages` (default `try`) applies only to the main shared memory area;
  the documentation discourages transparent huge pages. The TIN-clone measurement in `tin.md` puts
  the cost of having no huge pages in the benchmark containers at 2.6-3.9% of cycles [L L:tin.md].
- PostgreSQL 18 AIO [V S40]: `io_method` = `sync`, `worker` (default) or `io_uring`; used by
  sequential scans, bitmap heap scans and vacuum; "index scans don't (yet) use AIO". On local NVMe
  the three modes are close.
- "Are You Sure You Want to Use MMAP in Your Database Management System?" [V for the argument, L
  for the figures, S38]: read-only mmap matches `fio` with `O_DIRECT` until the page cache fills,
  then drops to about half on random reads and is about 20x worse on a 10-SSD sequential scan,
  because of page-table contention, single-threaded eviction (`kswapd`) and TLB shootdowns that
  grow with core count. Their prescription allows mmap when the working set fits in memory and is
  read-only.

### 2.8 Translating M4 numbers

- Geekbench 6 single core [V S27, S28, S8]: Apple M4 3,763; Graviton4 `c8g` 1,898 (`r8g.medium`
  1,759); Axion `c4a` 1,958; Xeon 8559C 2,288. PassMark single thread: `c8g.large` 1,946,
  `i7i.large` 2,959 [V S28].
- The TIN-clone agent measured an i7i hyperthread at 1.45-1.68 instructions per cycle against
  3.7-4.1 for an M4 Max core, SMT adding 10-20%, and a whole 8-client run on i7i at 0.75-0.81 of
  the laptop figure [L L:tin.md]. PlanetScale's own numbers put x86 at 1.35-1.65x Graviton4 at
  equal vCPU count [L L:tin.md].
- Our eight-client scaling on the M4 is 2.1x for OR, 4.6x for AND, 3.0x for COUNT OR [V
  L:pruning.md citing the result log]. The M4 has four P-cores sharing one L2, and OR allocates
  and zeroes 870 KB per query; both point at memory traffic, not compute [E].

---

## 3. What this means for each hot loop

### 3.1 Where each structure stops fitting

Bytes per row of per-query state and the largest N that still fits (one segment) [E]:

| structure | bytes per block | fits 32-48 KB L1d up to | fits 1 MB L2 (Zen) | fits 2 MB L2 (Intel, Graviton4, Axion) | fits M4's 16 MB L2 |
|---|---|---|---|---|---|
| today: `f32` bound + `u64` mask | 12 | 0.17-0.26M rows | 5.3M | 10.7M | 85M |
| today: plus candidate tuples and heap (touched blocks) | 12 + 16 + 16 | - | 1.5M | 2.9M | 23M |
| `u16` bound only | 2 | 1.0-1.5M | 32M | 64M | 512M |
| one dense `u8` bound array per term | 1 per term | - | 64M / terms | 128M / terms | - |
| row bitmap for COUNT | 8 | 0.26-0.38M | 8M | 16M | 128M |
| a frequent term's block-id array (binary search target) | 4 | - | 16M | 32M | 256M |

At the benchmark's 4.64M rows everything in the first row fits L2 on every target, which is why
the laptop numbers look scalable. At 150M rows nothing in rows 1-2 fits anywhere, and a frequent
term's block-id array (9.4 MB) fits only the M4's L2.

### 3.2 Per loop: best implementation per ISA and estimated cost

All costs are estimates [E] derived from section 2; "c" is cycles. Convert with 3.2 GHz (i7i), 2.8
GHz (Graviton4), 4.4 GHz (M4 P).

| loop | AVX-512 (Ice Lake tier) | AVX2 | NEON (Graviton4, M4) | becomes bandwidth-bound |
|---|---|---|---|---|
| A. sparse bound scatter, `acc[b] += w` | scalar, 1.5-2.5 c per entry; no scatter instruction (slow on Intel, microcoded on AMD) | same | same | when `acc` leaves L2: dense terms stream at 1-3 ns per entry (bandwidth); sparse terms are MLP-bound at 133 ns / 30 = 4.4 ns (Granite Rapids), 142 / 58 = 2.4 ns (Zen 5), about 100 / 18 = 5.5 ns (Graviton4) per entry |
| B. dense bound sum, `u8 x u8 -> u16` | `vpmovzxbw`, `vpmullw`, `vpaddusw`, 32 lanes: 0.04-0.06 c per block per term | 0.08-0.12 | `vmlal_u8`, 8 lanes: 0.10-0.15 | reads 1 byte per block per term; 7 MB per query for 3 dense terms at 150M rows |
| C. threshold test and liveness mask | `vpcmpuw` to a 32-bit mask, store: 0.03-0.06 c per block | `vpcmpgtw` + `vpmovmskb`: 0.08 | compare, AND bit weights, `ADDV`: 0.15-0.25 | never, with windows |
| D. survivor ids from the mask | iterate set bits (survivors are rare); or `vpcompressd` to a register, then store | bit iteration | bit iteration | - |
| E. bitmap AND/OR + popcount | `vpandq/vporq` + `VPOPCNTQ`: 0.1-0.2 c per word | Harley-Seal 0.52 | `CNT` + `UADALP`: about 0.5 | as soon as the bitmap leaves L2: 8 bytes per word at 5-37 GB/s is 0.6-4 c per word on Graviton4 |
| F. tf bytes into row slots | `vpexpandb` with the 64-bit mask (one instruction, load form is safe on Zen 4) | 8 x (256-entry table + `pshufb`) | 8 x (256-entry table + `TBL`) | - |
| G. exact score of one (term, block) | shared `norm = c0 + c1*dl` from 4 contiguous lines; 4 x `vdivps zmm`; about 40-50 c per (term, block) [U divider speed] | 8 x `vdivps ymm` | about 1 c per row divided; divide only surviving rows | - |
| H. threshold test of 64 scores | 4 `vcmpps` to masks | 8 + movemask | 16 compares + reduce: about 10 c | - |
| I. ordering candidates | coarse bound bands, about 2-3 c per survivor | same | same | a 37 MB heap at 150M rows: each pop is about 10 cache misses |
| J. finding a term's entry for a block | forward cursor or directory; see idea 2 | same | same | binary search over 9.4 MB: about 9 dependent misses = 225 ns from Graviton4's L3, 0.9 us from DRAM, 45-70 ns on the M4 |
| K. bit unpacking | interleaved layout, tens of values per cycle | 0.3 c per value | 0.3-0.5 c per value | - |

Notes on the table:

- Loop A cannot be vectorised usefully, so its speed is set entirely by where `acc` lives. That is
  the whole argument for windows: 0.5-0.9 ns per entry in L1 against 1-5.5 ns in DRAM, before
  counting the zeroing, the scan and the candidate arrays that windows also remove.
- Loop G: do not use reciprocal approximations (`vrcp14ps`, Newton steps) or FMA contraction.
  IEEE division, addition and multiplication are correctly rounded on every ISA, so a SIMD path
  that keeps the scalar operation order is bit-identical to the scalar path and to the other
  architectures; that is what keeps `top_k == top_k_exhaustive` true on every target.
- Loop E: an AVX-512 popcount is about 10x faster than DRAM can feed one core on Intel. COUNT
  over dense terms at 150M rows is a bandwidth problem (two 18.75 MB bitmaps per query), not a
  SIMD problem; only window-local scratch and smaller postings help.

### 3.3 Sizing the window

- Window of 4,096 blocks (262,144 rows): 8 KB of `u16` sums, a 512-byte liveness mask, and 4 KB
  per dense term being added. This fits Zen 4's 32 KB L1d and half of an SMT-shared 48 KB L1d.
  16,384 blocks (32 KB) would fit only Graviton4 and the M4. Keep 4,096; 8,192 is the ceiling for
  x86.
- Do not carry the `u64` row masks through the first pass: they are 8 of today's 12 bytes per
  block and are needed only for live blocks.
- Integer weights: `w_t = ceil(idf_t * S)` with `S` chosen so that `sum(w_t) <= 257`; then
  `sum(w_t * bound_t) <= 65,535` and no saturation is possible. Rounding weights up and the
  threshold down keeps the test safe. The slack is about `1 / w_t` per term: under 1% for two
  terms, about 3% for eight, 14% for thirty-two, so queries with more than about eight scoring
  terms need `u32` sums (16 lanes on AVX-512, 4 on NEON) or an exact `f32` re-check of live blocks
  [E].
- At 150M rows one segment has 572 windows; the threshold test costs about 0.05 ms on AVX-512 and
  0.16 ms on Graviton4 per query even when every window is touched [E]. Skip windows with no
  essential entry by jumping to the smallest next block over the cursors.

---

## 4. Ideas for our kernel

Numbered by theme. Expected-value ranking: 1, 2, 6, 3, 5, 4 (the harness of idea 6 is cheap and
decides whether the benefit of the others can be measured at all on this laptop). Ideas 1 and 3
quantify and constrain ideas already proposed in `pruning.md`; ideas 2, 4, 5, 6 are specific to
this note.

### Idea 1. A bytes-moved budget: L1-resident windows, no per-query allocation proportional to N

Mechanism. Replace the per-query `vec![0f32; B]`, `vec![0u64; B]`, the 16-byte candidate vector
and the `BinaryHeap` over all touched blocks (L:lib.rs 455-464, 520-527) with a per-thread scratch
of fixed size: the 8 KB window of section 3.3, a liveness mask, and bounded candidate bands. Add a
counter of bytes read and written per query to the lab and treat it as a first-class metric next
to QPS.

Why it wins. At 150M rows today's path zeroes 28 MB and writes up to 75 MB more per query. Large
allocations of that size are either fresh mappings (about 6,900 page faults of 4 KB each on Linux)
or a `memset`; with eight clients this is memory-bus and kernel-VM work, which matches OR scaling
only 2.1x on eight clients while AND, which allocates little, scales 4.6x [E]. In L1 the scatter
runs at about 2 cycles per entry; in DRAM it is capped by memory-level parallelism (section 3.2).

Expected gain [E]. Bookkeeping for a two-term OR at 150M rows with one term in 5% of rows (2.25M
block entries) and one in 0.5% (0.64M): about 20 ms today (180-225 MB at roughly 10 GB/s) against
about 2 ms (2.9M entries at 2 cycles) with windows alone, and 0.5-0.7 ms once the frequent term
uses a dense bound array. At 4.64M rows on the M4: 1.2-2x single client, and eight-client OR
scaling from 2.1x towards the 4.6x that AND already gets.

Smallest experiment. No index needed. Take the (block id, bound byte) arrays of the terms of 200
real queries and tile each 32 times with block offsets, which gives 150M-row arrays with real
local statistics in under 100 MB. Time accumulate plus select, old against new, with 1, 4 and 8
threads, on P-cores and (through background QoS) on E-cores. Kill: under 3x at the tiled scale, or
no change in eight-thread scaling.

Extrapolation. The tiled arrays are already at target size. Cloud numbers follow from where the
state lives: with windows nothing depends on cache size, so only clock and width differ (0.5x of
M4 per Graviton4 core). Without windows the cloud is worse than the laptop by the L2-against-L3
gap.

### Idea 2. Stop searching: forward cursors, a sampled directory, and MLP-sized prefetch batches

Mechanism.
- `seek` is called with a fresh `(0, 0)` cursor for every term of every scored block (L:lib.rs
  536): two binary searches over the term's whole arrays. In AND, `seek` runs
  `partition_point` over the *whole remaining slice* (L:lib.rs 368, 373), whose middle probes land
  megabytes ahead. Replace both with exponential (galloping) search from the cursor, and score
  candidates in ascending block order inside a band so that cursors only move forward.
- For lookups that must be random (the non-leading terms of an AND, resuming a `Cursor`), give
  each frequent term a directory: one `u32` entry position per 64 block ids, then a SIMD scan of
  at most a few cache lines. That is 1-2 misses instead of about 9. An S+-tree is the heavier
  alternative (6.25% space, 27-45 ns per lookup at any size).
- Resolve candidates in batches sized to what the core can keep in flight: 16 on Graviton4, 16-24
  on Intel, 48 on Zen 5 (section 2.2). For each batch, issue prefetches for every term's entry record,
  its tf bytes and the block's four `dl` lines, then score. BMP prefetches one block ahead; the
  hardware supports 18-58 misses in flight.
- Put what one scored block needs side by side: today a multi is spread over `m_blocks`,
  `m_masks`, `m_tf_off`, `m_ub`, `m_tfs` (five arrays, five cache lines and five TLB entries per
  term). Keep `m_blocks` and `m_ub` apart for the sequential bound pass, and store mask plus tf
  offset as one 16-byte record.

Expected gain [E]. Per (term, block) lookup at 150M rows: 225 ns to 0.9 us today on Graviton4
against 10-30 ns amortised. For a query that scores 1,000 blocks with three terms that is 1.4-5 ms
saved. Nothing at 4.64M rows on the M4, where every array fits L2: the laptop cannot see this
problem without tiling.

Smallest experiment. Same tiled arrays as idea 1. Measure ns per lookup for: `partition_point`
from zero, `partition_point` on the remainder, galloping, directory + scan, S+-tree; at array
sizes 300 KB, 3 MB, 30 MB; unbatched and in batches of 8, 16, 32 with prefetch; on P- and E-cores.
Kill the directory if galloping in ascending order is within 1.5x of it on the 30 MB arrays.
Prefetching must be switched off when the arrays fit L2, where it costs up to 2.7-5x [V S31].

Extrapolation. Miss counts are architecture-independent; multiply by the latencies in 2.1. The
batch size is the only per-CPU constant; make it a runtime parameter.

### Idea 3. Gather-free block scoring with ISA-specific expand, and no division for dead rows

Mechanism.
- `dl` for a block is 64 contiguous `u32` (4 cache lines), so `norm[r] = c0 + c1 * dl[r]` is
  computed once per scored block and shared by all terms. No gather is ever needed.
- AVX-512 tier: `_mm512_maskz_expandloadu_epi8(mask, tfs)` puts a multi's tf bytes into their row
  slots in one instruction; four 16-lane steps convert, divide and add under the presence mask.
  Escaped tf (255) is a rare scalar fix-up. NEON and AVX2: eight lookups in a 256-entry table of
  shuffle patterns, or the current bit loop when the mask has four or fewer rows.
- On ARM the divider gives about one lane per cycle (section 2.4), so the order must be: integer
  or multiply-only tests first (the residual tf test of `pruning.md`), exact division only for
  rows still alive. On x86 the whole block can be divided.
- Exactness rule for every path: IEEE `+ * /` in the scalar order, no reciprocals, no fused
  multiply-add.

Expected gain [E]. x86: 3-5x on the scoring phase when blocks hold 8 or more rows of a term. ARM:
gain comes only from dividing fewer rows, not from SIMD.

Smallest experiment. Microbenchmark scoring of blocks sampled from Wikipedia at popcounts 1, 2, 4,
8, 16, 32, 64: scalar, NEON table-expand, NEON compress-then-divide; assert bit equality with
the scalar path on 10M blocks. The AVX-512 path cannot run on the laptop (no Rosetta support); it
needs one cloud hour (idea 6).

Extrapolation. The cost per scored block does not depend on N; the number of scored blocks is the
pruning agent's metric.

### Idea 4. Huge pages and page-local layout

Mechanism.
- Standalone and analytics hosts: `madvise(MADV_HUGEPAGE)` on the mapping, files on XFS (or ext4
  with large folios), 2 MB-aligned sections, and a kernel that has the December 2024 readahead
  fix; verify with `FilePmdMapped` in `/proc/meminfo`. Postgres: the index pages live in
  `shared_buffers`, so `huge_pages=on` is the whole fix and must be part of any published
  configuration.
- Arithmetic [E]: a 100 GB index needs 200 MB of last-level page tables with 4 KB pages, far
  beyond any L2, so a random block visit pays a TLB miss whose page-table read is itself a cache
  miss for each array it touches (five arrays per term today). With 2 MB pages the tables are 400
  KB and stay in L2. The laptop hides this twice: 16 KB pages, and a 3 GB index whose tables (1.5
  MB) fit the M4's L2.
- Layout: everything one scored block needs in as few pages as possible (idea 2's 16-byte
  records; `dl` as its own dense array, or `u16` with an escape, halving it to two lines per
  block). In Postgres every distinct 8 KB page is a buffer pin, so pages touched per query is the
  number that TIN publishes as megabytes per query.

Expected gain [E]. 3-4% of cycles in the measured Postgres setting [L L:tin.md]; more for random
access at 150M rows, where translation can add one DRAM access per array touched.

Smallest experiment. On Linux only (a small cloud instance or a local VM): build the 4.64M-row
index on XFS, run AND and OR with and without `MADV_HUGEPAGE`, record `dTLB-load-misses`,
`page-faults` and QPS. To imitate 150M rows, map the same index file 32 times at different
addresses and spread the queries over the mappings: page-table and TLB pressure are then those of
a 100 GB index while RAM use stays at 3 GB plus about 190 MB of page tables. This isolates
translation cost only, because the 32 aliases share data-cache lines. Kill if the difference is
under 2% on the aliased mapping.

### Idea 5. Three code paths on stable Rust, with the hazards written down

Mechanism.
- x86-64: baseline; **v3** (AVX2, BMI1/2, POPCNT, LZCNT); **AVX-512 "Ice Lake" tier** (F, BW, VL,
  DQ, VBMI, VBMI2, BITALG, VPOPCNTDQ, GFNI), which is exactly what Sapphire, Emerald and Granite
  Rapids, Zen 4 and Zen 5 all report. aarch64: NEON only. Requires Rust 1.89.
- Dispatch once per query through a table of function pointers; every kernel below is
  `#[target_feature]` with its helpers inlined. No detection macro inside loops.
- Rules encoded in code review, not in comments only: never compress-store to memory (Zen 4);
  no gathers or scatters; no VP2INTERSECT path; no PDEP/PEXT on the v3 path unless Zen 1/2 is
  excluded; no SVE (128-bit on every target, nightly-only intrinsics, `COMPACT` limited to 32/64
  bits).
- On Intel, budget shuffles: 512-bit operations use two ports and byte permutes one.

Expected gain. PlanetScale's own x86-to-Graviton ratio of 1.35-1.65x at equal vCPU count is the
size of the prize for the AVX-512 tier on loops B, C, E, F, G [L]. Without it we concede that
ratio on the x86 benchmark box, where a vCPU is only half a core.

Smallest experiment. Compile-time only on the laptop: build the three x86 paths with
`--target x86_64-unknown-linux-gnu` and check the emitted instructions (no `vpcompress*` with a
memory operand, no gathers). Run them in the cloud hour of idea 6 and under CI on any AVX-512
runner. Kill a tier whose measured gain over the one below is under 10% end to end.

### Idea 6. An extrapolation harness that a hostile reviewer accepts

Mechanism.
- **Tiling**: replicate real per-term arrays 32 times to reach 150M-row sizes for every phase that
  scales with N (ideas 1, 2, 4). Phases that scale with the number of scored blocks need no
  scaling.
- **E-cores as a pessimistic Graviton-class proxy**: run benchmarks under background QoS, which
  keeps them on the six E-cores [V S27]: 64 KB L1d (same as Graviton4), 4 MB L2 shared by six, a
  narrower core. Report P-core and E-core figures side by side; a result that only holds on
  P-cores is a cache artefact.
- **Counters, not only QPS**: bytes moved per query, entries visited, blocks scored, rows divided,
  lookups and their miss counts. These transfer between machines; QPS does not.
- **One calibration hour in the cloud** on `c8g.2xlarge`, `i7i.2xlarge` (once pinned to 8 vCPUs =
  4 cores, once to 4 vCPUs on 4 distinct cores) and `m8a.2xlarge`, running the same
  microbenchmarks. This fixes the three constants the laptop cannot give: the L2-to-L3 cliff, the
  SMT factor, and the AVX-512 gain.
- Translation rules to state with every laptop number [E from V]: Graviton4 core = 0.5x M4 P-core
  for cache-resident code; i7i core = 0.6x, i7i vCPU with a busy sibling = 0.35-0.4x; any state
  between 2 and 16 MB is 3-8x slower per random access in the cloud; page-table costs are absent
  on the laptop.

Expected gain. No speedup; it converts "1,433 QPS on a laptop" into a claim with error bars, and
it is the cheapest defence against the two strongest criticisms in section 5.

Smallest experiment. Predict the cloud result of idea 1's microbenchmark from laptop P- and E-core
runs with the rules above, then run it. Kill the proxy if the prediction is off by more than 30%.

### Smaller items

- COUNT: never touch `f32` bounds; OR and AND `u64` masks into a window-local bitmap and count
  with `VPOPCNTQ` or `CNT`. For terms present in most blocks a direct-indexed mask array (8 bytes
  per block) is smaller than today's 17-byte multi and turns COUNT into contiguous bitmap
  operations, as Lucene 10.2 did. Expect bandwidth, not compute, to bound it at 150M rows.
- False sharing: pad per-thread scratch to 128 bytes, the M4's reported line size; 64 is enough
  on the cloud parts.
- NUMA: irrelevant for 8xlarge and smaller; on two-socket hosts keep a backend and the pages it
  reads on one node.

---

## 5. What a hostile expert reviewer would say

| criticism | true? | answer |
|---|---|---|
| "All your per-query state fits the M4's 16 MB L2. Graviton4 has 2 MB and a 25 ns shared L3." | yes | idea 1 removes the state; idea 6 measures on E-cores and in the cloud |
| "You count 8 vCPUs; on i7i that is 4 cores, each sharing L1 and L2 between two threads." | yes | size windows for half an L1d; report per core and per vCPU |
| "Your NEON-only results say nothing about the AVX-512 box the benchmark is run on." | yes | idea 5; the laptop cannot execute AVX-512 at all |
| "mmap of a 100 GB index on a 64 GB box collapses under eviction and TLB shootdowns." | yes for mmap | stay inside the paper's safe zone (read-only, fits RAM) for standalone use; in Postgres read through the buffer manager; the contiguous-buffer assumption has to go |
| "SIMD scoring changes the low bits, so it is no longer exact." | no, if the rules in idea 3 hold | bit-equality test against the scalar path on every ISA |
| "u16 bounds are looser, you visit more blocks." | slightly | under 1% for 2 terms, 3% for 8; wider sums or an exact re-check beyond that; report blocks scored |
| "Prefetching helps only your synthetic large arrays." | partly | it is harmful in cache [V S31]; gate it on array size |
| "Huge pages for file mappings are unreliable." | yes on kernels before the 2024 fix and on file systems without large folios | verify `FilePmdMapped`; in Postgres use `huge_pages=on` |
| "Tantivy is slow on your laptop because it lacks NEON." | no | its bitpacker and filters have NEON paths [V]; do not use this argument |

---

## 6. Open questions

1. What does the phase profile of today's OR look like at 4.64M rows (accumulate, collect, heap,
   seek, score)? Every estimate in section 3 assumes it; the lab's phase timers can answer in
   minutes.
2. Is the 2.1x eight-client OR scaling caused by the per-query allocations? Test: thread-local
   scratch only, nothing else changed.
3. Exact `vdivps` throughput on Emerald Rapids and Zen 4/5 (I have no verified figure) and scalar
   `FDIV` on Neoverse V2: these decide between "divide the whole block" and "filter first" on x86.
4. Memory-level parallelism of Emerald Rapids and of the M4 (not in the sources I read): sets the
   prefetch batch size.
5. How far is an M4 E-core from a Neoverse V2 on our loops? If the proxy is off by more than 30%
   it should be dropped rather than tuned.
6. Does the 8559C in an 8-vCPU container get whole cores or sibling pairs in the published
   benchmark, and with what L3 share? It changes x86 expectations by up to 1.7x.
7. Which Linux kernel and file system will a self-hosted deployment have? File huge pages need
   5.18+ with large folios and the 2024 readahead fix; Amazon Linux and RHEL defaults should be
   checked, as should 64 KB-page ARM kernels.
8. How should the kernel read through Postgres buffers without one contiguous slice: page-chunked
   arrays, or small hot structures (bounds, directories) copied into contiguous memory with the
   bulk paged? This is a design decision other notes must settle; the cache arithmetic here favours
   keeping the 1-byte-per-block bound arrays and directories contiguous and hot.
9. Is AVX-512 available on the CI runners we can use, or does every AVX-512 path need a paid
   instance to be tested?
10. `HISTCNT` at 4 per cycle on Neoverse V2 looks too good; confirm in the PDF before building on
    it. It would matter only for position or phrase kernels, not for the loops above.

---

## 7. Sources

Local:
- L:lib.rs `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (or_blocks 455-464, add_term_blocks
  467-480, seek 366-375, search_into 520-547, score/score_block 378-407, TopK 1206-1230).
- L:sysctl `sysctl hw.perflevel*.l1dcachesize hw.perflevel*.l2cachesize hw.cachelinesize
  hw.pagesize hw.optional.arm.FEAT_SME*` on the development machine.
- L:tantivy `/Volumes/ExternalData/repos/_ext/tantivy/bitpacker/src/filter_vec/{mod,neon,avx2,sve}.rs`,
  `columnar/src/column_index/optional_index/set_block/dense.rs`,
  `src/collector/top_score_collector.rs`.
- L:tin.md, L:pruning.md in this directory.

Web:
- S1 AWS Graviton Technical Guide. https://github.com/aws/aws-graviton-getting-started/blob/main/README.md
- S2 Arm Learning Path, cache hierarchy. https://learn.arm.com/learning-paths/servers-and-cloud-computing/memory-subsystem/cache-hierarchy/
- S3 Arm Learning Path, system overview (lscpu of c8g.16xlarge). https://learn.arm.com/learning-paths/servers-and-cloud-computing/memory-subsystem/system-overview/
- S4 Arm Learning Path, single-core bandwidth. https://learn.arm.com/learning-paths/servers-and-cloud-computing/memory-subsystem/streaming-bandwidth/
- S5 Arm blog, Graviton4 for HPC. https://developer.arm.com/community/arm-community-blogs/b/servers-and-cloud-computing-blog/posts/leading-hpc-performance-with-graviton4
- S6 Chips and Cheese, Neoverse V2 in Graviton 4. https://chipsandcheese.com/p/arms-neoverse-v2-in-awss-graviton-4
- S7 AWS I7i. https://aws.amazon.com/ec2/instance-types/i7i/ ; S7b https://docs.aws.amazon.com/ec2/latest/instancetypes/so.html ; S7c https://aws.amazon.com/ec2/instance-types/storage-optimized/
- S8 Geekbench, Xeon 8559C. https://browser.geekbench.com/v6/cpu/9204985 ; https://browser.geekbench.com/v6/cpu/17621979 ; lscpu of a 192-vCPU 8559C host: https://huggingface.co/cbensimon/WanTransformer3DModel-sm120-cu130-ref
- S9 Lemire, "Memory-level parallelism: AMD is the king" (25 July 2026) with lscpu dumps for m7a, m8a, m7i, m8i, m8g. https://github.com/lemire/Code-used-on-Daniel-Lemire-s-blog/tree/master/2026/07/25
- S10 AWS M8a. https://aws.amazon.com/ec2/instance-types/m8a/ ; https://aws.amazon.com/blogs/aws/new-general-purpose-amazon-ec2-m8a-instances-are-now-available/ ; AMD tuning guide for EC2: https://www.amd.com/content/dam/amd/en/documents/products/epyc/63841-amd-epyc-9004-tg-aws.pdf
- S11 lscpu of m8i. https://dev.classmethod.jp/articles/amazon-ec2-m8i-and-m8i-flex-instances-generally-available/
- S12 Google Axion. https://en.wikipedia.org/wiki/Google_Axion ; https://www.nextplatform.com/cloud/2026/07/23/partner-content/5272323 ; https://medium.com/google-cloud/google-axion-is-a-game-changer-let-me-show-you-why-b6c38f14c21c
- S13 Arm Neoverse (N2, V2 parameters). https://en.wikipedia.org/wiki/ARM_Neoverse
- S14 Phoronix AVX-512 on/off: Emerald Rapids https://www.phoronix.com/review/intel-5th-gen-xeon-avx512/5 ; Sapphire Rapids, Genoa, Ice Lake https://www.phoronix.com/review/intel-sapphirerapids-avx512/8 ; Zen 4 https://www.phoronix.com/review/amd-zen4-avx512/6 ; S14b Xeon 600 turbo tables https://www.techpowerup.com/346889/intel-publishes-granite-rapids-ws-xeon-600-turbo-frequencies-avx-512-and-amx-slash-boost-speeds
- S15 Travis Downs, Ice Lake AVX-512 downclocking. https://travisdowns.github.io/blog/2020/08/19/icl-avx512-freq.html
- S16 Chips and Cheese, Zen 5's AVX-512 frequency behavior. https://chipsandcheese.com/p/zen-5s-avx-512-frequency-behavior ; https://www.tomshardware.com/pc-components/cpus/ryzen-9000-cpus-drop-10-frequency-executing-avx-512-instructions-intel-cpus-typically-suffer-from-more-substantial-clock-speed-drops
- S17 Alexander Yee, Zen 5 AVX-512 teardown. https://numberworld.org/blogs/2024_8_7_zen5_avx512_teardown/ ; Zen 4 teardown https://www.mersenneforum.org/node/21615
- S18 Lemire, compress-store on Zen 4. https://lemire.me/blog/2025/02/14/avx-512-gotcha-avoid-compressing-words-to-memory-with-amd-zen-4-processors/
- S19 Díez-Cañas, Faster-Than-Native Alternatives for x86 VP2INTERSECT Instructions. https://arxiv.org/abs/2112.06342
- S20 Kutenin, Bit twiddling with Arm Neon. https://developer.arm.com/community/arm-community-blogs/b/servers-and-cloud-computing-blog/posts/porting-x86-vector-bitmask-optimizations-to-arm-neon
- S21 Arm Neoverse V2 Core Software Optimization Guide, issue 4.0. https://support.arm.com/documentation/110646/4-0/
- S22 Lemire, Fast Forgiving Base64 Decoding with SIMD Instructions (SVE2 COMPACT limits, Intel port 5). https://arxiv.org/abs/2610.17406
- S23 Rust 1.89.0. https://blog.rust-lang.org/2025/08/07/Rust-1.89.0/ ; inventory https://imazen.github.io/archmage/archmage/reference/rust-189-simd/
- S24 Rust SVE. https://github.com/rust-lang/stdarch/pull/2071 ; https://goals.rust-lang.org/2026/scalable-vectors.html ; https://github.com/rust-lang/rfcs/pull/3838
- S25 Portable SIMD. https://github.com/rust-lang/rust/issues/86656 ; https://doc.rust-lang.org/std/simd/
- S26 multiversion. https://docs.rs/multiversion/latest/multiversion/attr.multiversion.html ; feature-detection codegen https://internals.rust-lang.org/t/better-codegen-for-cpu-feature-detection/22083
- S27 Apple M4. https://eclecticlight.co/2024/11/11/inside-m4-chips-p-cores/ ; https://github.com/tzakharko/m4-sme-exploration/blob/main/reports/01-sme-overview.md ; https://tnzr.org/sme/micro.html ; https://arxiv.org/abs/2409.18779 ; https://jia.je/hardware/2025/05/21/apple-m4/ ; https://ark.marianposaceanu.com/measuring-apple-m4-cache-latency ; https://browser.geekbench.com/v6/cpu/11020192 ; SVE2 instructions absent from SME: https://gist.github.com/zingaburga/805669eb891c820bd220418ee3f0d6bd
- S28 Geekbench and PassMark for Graviton4 and i7i. https://browser.geekbench.com/v6/cpu/9018347 ; https://browser.geekbench.com/v6/cpu/compare/6855244?baseline=7931746 ; https://runs-on.com/benchmarks/aws-ec2-instances/c8g.large/ ; https://runs-on.com/benchmarks/aws-ec2-instances/i7i.large/
- S29 Groot Koerkamp, Static search trees. https://curiouscoding.nl/posts/static-search-tree/ ; https://en.algorithmica.org/hpc/data-structures/s-tree/
- S30 Van Sandt, Chronis, Patel, Revenge of the Interpolation Search (SIGMOD 2019). https://pages.cs.wisc.edu/~jignesh/publ/Revenge_of_the_Interpolation_Search.pdf
- S31 Kocberber, Falsafi, Grot, Asynchronous Memory Access Chaining (VLDB 2015). http://www.vldb.org/pvldb/vol9/p252-kocberber.pdf ; Jonathan et al., coroutines (VLDB 2018). https://vldb.org/pvldb/vol11/p1702-jonathan.pdf
- S32 Mallia, Suel, Tonellotto, Block-Max Pruning (SIGIR 2024). https://arxiv.org/abs/2405.01117 ; source https://raw.githubusercontent.com/pisa-engine/BMP/main/src/query/live_block.rs ; https://raw.githubusercontent.com/pisa-engine/BMP/main/src/search.rs
- S33 Carlson, Xie, He, Yang, Dynamic Superblock Pruning (SIGIR 2025). https://arxiv.org/abs/2504.17045
- S34 Lucene. https://jpountz.github.io/2025/10/11/vectorized-evaluation-of-disjunctive-queries.html ; https://github.com/apache/lucene/pull/14133 ; https://github.com/apache/lucene/pull/14701 ; https://github.com/apache/lucene/releases/tag/releases/lucene/10.2.0 ; https://github.com/apache/lucene/releases/tag/releases/lucene/10.3.0 ; https://bsky.app/profile/jpountz.bsky.social
- S35 Muła, Kurz, Lemire, Faster Population Counts Using AVX2 Instructions. https://arxiv.org/abs/1611.07612 ; https://github.com/chrisarg/bench_popcount ; https://pkg.go.dev/github.com/go-simd/popcount
- S36 Lemire, Boytsov, Decoding billions of integers per second through vectorization. https://arxiv.org/abs/1209.2137 ; https://fast-pack.github.io/simdcomp/ ; FastLanes https://ir.cwi.nl/pub/33289/33289.pdf ; https://github.com/quickwit-oss/bitpacking/blob/master/src/bitpacker4x.rs
- S37 Intel, Gather Data Sampling. https://www.intel.com/content/www/us/en/developer/articles/technical/software-security-guidance/technical-documentation/gather-data-sampling.html ; https://x86-64.net/insn/vpgatherdd/ ; https://moghimi.org/downfall_performance_degradation_3_years_later.html ; https://zivgitlab.uni-muenster.de/ag-salinga/fastatomstruct/-/merge_requests/214
- S38 Crotty, Leis, Pavlo, Are You Sure You Want to Use MMAP in Your Database Management System? (CIDR 2022). https://db.cs.cmu.edu/papers/2022/cidr2022-p13-crotty.pdf ; section-by-section reading https://aviavni.github.io/database-learning-path/topics/06-buffer-pool/reading-mmap-paper.html
- S39 Linux huge pages for files. https://docs.kernel.org/admin-guide/mm/transhuge.html ; https://lwn.net/Articles/881555/ ; https://www.infradead.org/~willy/linux/2022-06_LCNA_Folios.pdf ; https://www.spinics.net/lists/linux-fsdevel/msg288836.html ; https://lwn.net/Articles/1066582/ ; https://lwn.net/Articles/1070484/ ; https://man.archlinux.org/man/madvise.2.en.txt
- S40 PostgreSQL. https://www.postgresql.org/docs/current/release-18.html ; https://www.postgresql.org/about/news/postgresql-18-released-3142/ ; https://planetscale.com/blog/benchmarking-postgres-17-vs-18 ; https://www.postgresql.org/docs/current/runtime-config-resource.html ; https://www.postgresql.org/docs/current/kernel-resources.html
- S41 TLBs and Sapphire Rapids caches. https://chipsandcheese.com/p/a-peek-at-sapphire-rapids ; https://ksiresearch.org/seke/seke23paper/paper139.pdf ; https://par.nsf.gov/servlets/purl/10464985
- S42 Memory bandwidth. https://arxiv.org/abs/2409.08108 ; https://dev.classmethod.jp/articles/graviton3-vs-graviton4-stream-memory-bandwidth-comparison/ ; https://chipsandcheese.com/p/genoa-x-server-v-cache-round-2 ; https://chipsandcheese.com/p/amds-zen-4-part-2-memory-subsystem-and-conclusion ; https://chipsandcheese.com/p/grace-hopper-nvidias-halfway-apu
- S43 NEON compress. https://aviavni.github.io/database-learning-path/topics/17-simd/reading-simdjson.html ; https://largo.lip6.fr/~lacas/Publications/WPMVP20.pdf ; https://github.com/noctisatrae/optimized_compress
