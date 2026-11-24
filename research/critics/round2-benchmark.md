# Round 2 critic: benchmark sceptic (claims C2, C3, C4)

Kernel commit 4441791 (lab binary indexes/lab/lab-v5), Tantivy 0.27 native baseline
(baselines/tantivy-native, binary target/release/tantivy-lab). Machine: Apple M4 (4P+6E), 16 GB,
shared: load average 5-6, swap 9.1 of 10 GB in use at the start (2026-11-21 ~03:00).
Notes are appended as evidence comes in; most severe findings are collected at the end.

## Log

### 1. Reproduction of C3 at k = 10 (paired, alternating K T T K; per query min over runs)

Commands (from the worktree root; S = scratchpad):
`DUMP=$S/k.dump indexes/lab/lab-v5 bench indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.queries.tsv 5`,
`DUMP=$S/t.dump baselines/tantivy-native/target/release/tantivy-lab bench indexes/tantivy-native/wiki-1m <same tsv> 5`,
then a paired script (per-query min over runs; ratio of sums T/K with 2,000-resample bootstrap CI;
geometric mean of per-query T/K; queries won by each side). Run-to-run spread of means 5-10% at 1M/2M;
during the 5M run the load average rose from 6.3 to 7.8 and one Tantivy workload (span-phr top) came out
5x slower in wall time with unchanged instruction counts (cycles 6.5M/query vs 6.8 ms/query wall), i.e.
best-of-3 does not protect against a disturbance that lasts a whole workload.

Wikipedia 1M (3 runs each engine, 3/5/5 reps):

| workload | K sum ms | T sum ms | T/K sums [95% CI] | geomean T/K | K p50 us | T p50 us | queries K wins / T wins |
|---|---:|---:|---|---:|---:|---:|---|
| or top | 22.8 | 67.6 | 2.97 [2.51, 3.48] | 1.77 | 49 | 87 | 225 / 77 |
| or count | 11.9 | 103.6 | 8.72 [6.79, 10.73] | 2.44 | 32 | 56 | 174 / 126 |
| and top | 20.3 | 24.1 | 1.19 [1.00, 1.44] | **0.90** | 52 | 36 | 103 / **198** |
| and count | 12.2 | 26.5 | 2.18 [1.64, 2.91] | 1.13 | 37 | 34 | 170 / 131 |
| phrase top | 51.4 | 66.7 | 1.30 [1.08, 1.68] | **0.93** | 79 | 67 | 117 / **184** |
| phrase count | 73.2 | 65.5 | **0.89** [0.81, 0.96] | **0.71** | 86 | 64 | 54 / **248** |
| span-or top | 100.0 | 423.7 | 4.24 [3.99, 4.51] | 4.04 | 180 | 829 | 294 / 6 |
| span-or count | 30.4 | 1086.6 | 35.8 [33.3, 38.6] | 31.3 | 92 | 3564 | 292 / 8 |
| span-and top | 24.0 | 127.8 | 5.31 [4.70, 6.03] | 7.75 | 39 | 398 | 277 / 23 |
| span-and count | 14.5 | 67.2 | 4.63 [3.32, 6.21] | 2.78 | 33 | 69 | 270 / 30 |
| span-phr top | 55.0 | 224.3 | 4.08 [1.91, 7.75] | 1.78 | 46 | 78 | 216 / 84 |
| span-phr count | 205.1 | 210.2 | 1.02 [0.96, 1.14] | 1.38 | 54 | 76 | 221 / 79 |

Wikipedia 2M (2 runs each, 3 reps): or top 34.5 vs 117.8 (3.41x, geo 2.00); or count 24.0 vs 211.0 (8.78x,
geo 2.37, T wins 139/302); and top 36.5 vs 43.8 (1.20x [0.98, 1.50], geo **0.84**, T wins **209/302**);
and count 23.9 vs 55.1; phrase top 79.3 vs 134.2 (1.69x, geo 1.08, T wins 158/302); phrase count
141.8 vs 131.2 (**0.93x**, geo **0.72**, T wins **233/302**); span-or top 4.84x, count 36.5x; span-and top
4.81x; span-phr top 4.47x [2.06, 8.49]; span-phr count 1.08x.

MS MARCO 5M (2 runs each, 3 reps): or top 295.7 vs 1074.8 (3.63x, geo 3.75, K wins 490/500); or count
168.9 vs 3848 (22.8x); and top 207.0 vs 215.7 (**1.04x [0.87, 1.22]**, a tie); and count 71.1 vs 434.1;
phrase top 259.1 vs 912.7 (3.52x, geo 1.72); phrase count 720.6 vs 870.0 (1.21x); span-or top 3.17x,
count 30.2x; span-and top 6.79x; span-phr top 4.04x [2.11, 6.77]; span-phr count 1.20x.

Verdict on reproduction: the claimed totals reproduce within run-to-run noise (all within ~5%, except
MS MARCO and-top which is a tie either way). Not fabricated. But the totals hide the distribution: on
Wikipedia's standard and/phrase sets Tantivy is faster on 60-82% of the queries; the kernel's totals
win there because of a handful of heavy queries (CI on and-top at 2M includes 1.0).

### 2. k = 100 and k = 1,000 (claims report k = 10 only) -- wiki-1m, paired K T T K, 3 reps

`K=100` / `K=1000` env on both binaries (same commands as section 1).

| workload | k=10 T/K | k=100 T/K [CI], geo, T wins | k=1000 T/K [CI], geo, T wins |
|---|---:|---|---|
| or top | 2.97 | 1.76 [1.55, 1.96], 1.30, 100/302 | 1.40 [1.31, 1.49], 1.26, 54/302 |
| and top | 1.19 | **0.98** [0.85, 1.12], 0.83, **204/302** | **0.93** [0.82, 1.06], 0.81, **200/302** |
| phrase top | 1.30 | **0.90** [0.76, 1.16], 0.69, **245/302** | **0.79** [0.70, 0.93], 0.64, **266/302** |
| span-or top | 4.24 | 3.04 [2.87, 3.20] | 2.13 [2.04, 2.22] |
| span-and top | 5.31 | 3.87 [3.40, 4.41] | 3.26 [2.72, 3.96] |
| span-phr top | 4.08 | 2.83 [1.43, 5.02] | 1.84 [1.08, 3.02] |

Kernel means (ms/query) k=10 -> 100 -> 1000: or 0.076 -> 0.223 -> 0.691; and 0.067 -> 0.115 -> 0.181;
phrase 0.171 -> 0.254 -> 0.304. Tantivy: or 0.227 -> 0.399 -> 0.907; and 0.080 -> 0.117 -> 0.159; phrase
0.230 -> 0.234 -> 0.242. All "exact" columns true. Single-term `the` as a phrase: kernel 1.43 ms at
k=100 vs Tantivy 0.32 ms (4.5x slower), 2.97 vs 1.05 ms at k=1000.
=> At k=100/1000 Tantivy is faster than the kernel on Wikipedia's AND and phrase sets, and the OR lead
falls from 3.0x to 1.4x. The Game runs TOP_10, TOP_100 and TOP_1000; reporting k=10 only is selective.

### 3. Baseline harness wraps one-term queries in a one-clause BooleanQuery (unfair to Tantivy)

baselines/tantivy-native/src/main.rs:81-89 builds `BooleanQuery::new([(Should|Must, TermQuery)])` even
when the deduplicated query has one term. Tantivy's own QueryParser would build a TermQuery. For
Wikipedia's `the` (query 0 of the or/and sets) the same run shows the cost of the wrapper, because the
phrase set sends `the` as a plain TermQuery (main.rs:87):
- 1M: top-10 2.29 ms (BooleanQuery) vs 0.21 ms (TermQuery); count 0.566 ms vs 0.0015 ms (Count ->
  `weight.count` = doc_freq only for TermWeight; a one-clause union iterates every posting).
- 2M: top-10 4.69 vs 0.47 ms; count 1.13 vs 0.002 ms.
With a TermQuery (my variant `SINGLE=1`, engine-review-b/r2/tantivy-lab2) Tantivy's top-10 AND total at
1M drops 24.1 -> 22.9 ms (1 run), at 2M by 4.2 ms of 43.8 (-> about 39.6). So the claimed top-10 AND
lead (1M 21.4 vs 24.6, 2M 35.6 vs 42.7) shrinks to about 1.08-1.13x, inside the run-to-run noise; the
kernel's own count path has the same df shortcut (lib.rs:209-211) that the wrapper denies Tantivy.

### 4. Tantivy 0.27's block-max intersection is slower than its own unpruned intersection on long ANDs

`NOPRUNE=1` in my variant sends ANDs through `BoostQuery(BooleanQuery(Must..), 1.0)`; BoostWeight does
not override `for_each_pruning`, so this is Tantivy's plain scored intersection with the same scores.
wiki-1m, top-10, 3 reps:
- span-and (300 TIN-style spans): pruned 127.8 ms total vs unpruned 66.7 ms (Tantivy's own pruning
  costs it 1.9x). Kernel 24.0 ms: lead 5.31x vs pruned, **2.78x** vs unpruned.
- long spans (100 spans of 20-60 words, mean 40): pruned 229.9 ms vs unpruned 16.8 ms (13.7x).
  Kernel 4.5 ms: lead 50.7x vs pruned, **3.70x** vs unpruned.
- standard and set: pruned is right there (24.1 vs 32.0 unpruned).
Cause (block_wand_intersection.rs:51-80): every window seeks every secondary's skip reader and the
window ends at the smallest block end over all terms, so with many dense secondaries each leader doc
gets its own window. The kernel's "span AND top 5.5x" and the long-AND 50x are wins over a Tantivy
regression, not over Tantivy's intersection.

### 5. Missing case: conjunctions of very common terms -- kernel 2-12x slower than Tantivy

Query file: `and\tthe of and`, `in the`, `and the`, `of the`, `what is the`, `how to`, `is a`, `it is`,
`to be or not to be` (plus `the` at 1M). `lab-v5 bench <idx> dense-and.tsv 5` vs `tantivy-lab bench`.
Per query top-10 ms, kernel/Tantivy (all kernel results exact):
- wiki-1m: the of and 8.14/0.74, in the 4.13/0.42, and the 1.92/0.25, of the 0.76/0.25, to be or not
  to be 1.03/0.77. Instructions per query (6 queries incl. `the`): 60.7M vs 15.9M.
- wiki-2m: the of and 10.23/1.06, in the 5.12/0.68, and the 2.69/0.47, of the 1.19/0.41, what is the
  0.19/0.30, how to 0.35/0.13, is a 2.38/0.20, it is 0.46/0.21, to be or not to be 1.34/1.24; total
  24.0 vs 4.7 ms (5.1x slower); instructions 59.0M vs 9.6M per query.
- msm-5m: the of and 13.93/3.86, in the 1.62/0.73, and the 3.27/1.18, of the 1.07/0.48, what is the
  0.64/0.52, how to 0.50/0.21, is a 0.91/0.57, it is 0.68/0.37, to be or not to be 1.98/4.18; total
  24.6 vs 12.1 ms (2x slower); instructions 48.0M vs 23.3M.
The same queries' counts are 50-200x faster in the kernel (bitmap AND + popcount). Stopword-only
conjunctions are exactly the class that decided the TIN/ParadeDB dispute (bench-method.md 2.1); the
claimed tables contain almost none of them (Wikipedia and-set has `the` and `to be or not to be`).

### 6. Multi-threaded throughput (held up)

engine-review-b/examples/r2.rs `hot` and r2/tantivy-lab2 `HOT=<kind>,<mode>,4,<threads>` (both: N threads
share one opened index, each loops over the query set from its own offset for 4 s; Tantivy SINGLE=1).
wiki-1m, order 1,4,4,1 threads, both engines interleaved; qps:

| workload | kernel 1 thr | kernel 4 thr | Tantivy 1 thr | Tantivy 4 thr | K/T at 4 thr |
|---|---|---|---|---|---:|
| or top | 11,474 / 10,004 | 40,560 / 40,819 | 4,099 / 4,256 | 14,324 / 11,786 | 3.1 |
| span-or top | 2,730 / 2,772 | 9,223 / 9,749 | 588 / 644 | 2,266 / 2,276 | 4.2 |
| or count | 14,860 / 20,965 | 72,576 / 73,261 | 2,588 / 2,576 | 9,985 / 9,080 | 7.7 |
| and top | 12,280 / 13,122 | 42,298 / 48,531 | 12,829 / 11,741 | 37,961 / 37,922 | 1.2 |

The kernel scales 3.5-4.9x on 4 threads, Tantivy 2.9-3.9x: the lead does not shrink under concurrency
(load average 7-8 from other jobs during the run). Note single-thread and-top throughput is a tie
(~1.0x) once Tantivy gets a TermQuery for `the`.

### 7. Cold page cache: the lead disappears, first query 2.7x slower

Eviction without root: msync(MS_INVALIDATE) on a shared read-only map of each index file
($S/evict.py; mincore confirms 42,626 -> 0 resident pages; dd of the kernel file: 0.30 s cold vs 0.039 s
warm, so the eviction is real). Before each run both engines' wiki-1m files are evicted; then
`r2 first <idx> <one-kind tsv>` / `FIRST=1 tantivy-lab2 bench ...` (open, then pass 1 and pass 2 of
each workload). External PCIe SSD, 2.3 GB/s sequential. Two rounds, both shown:

| file, first workload | kernel first query | Tantivy first query | kernel pass1 / pass2 ms | Tantivy pass1 / pass2 ms |
|---|---:|---:|---|---|
| or (302), or top | 24.3 / 24.8 ms | 9.4 / 8.8 ms | 380 / 24.0; 394 / 26.6 | 372 / 68.0; 400 / 69.6 |
| phrase (302), phrase top | 24.1 / 24.4 | 8.7 / 8.7 | 780 / 55.6; 810 / 56.2 | 834 / 69.8; 854 / 69.5 |
| span (300), span-or top | 44.7 / 43.5 | 33.9 / 33.8 | 730 / 101; 732 / 105 | 941 / 425; 1021 / 448 |

Cold first pass: or top 1.0x (tie), phrase top 1.06x, span-or top 1.3-1.4x, against 2.8x / 1.3x /
4.2x warm. Pages touched by all workloads of a file (mincore after the run): or file kernel 5,353 vs
Tantivy 4,824 16-KB pages (88 vs 79 MB); span file 21,266 vs 18,348 (348 vs 301 MB). Index open:
kernel 0.03-0.2 ms, Tantivy 1.6-6.9 ms (mmap both). Every claimed number is warm-cache, best of reps;
this is not stated next to the numbers.

### 8. C4 build: byte-identity holds; the speed claim does not reproduce

Commands: `THREADS=4|1 /usr/bin/time -l indexes/lab/lab-v5 build data/lab/paradedb-wikipedia.txt <N> <out>`;
`/usr/bin/time -l baselines/tantivy-native/target/release/tantivy-lab build <same> <N> <dir>`
(and my variant with `TTHREADS=4`). Outputs under engine-review-b/r2/build (deleted after).

| build | wall s | user CPU s | peak footprint | note |
|---|---:|---:|---:|---|
| kernel 300K, 4 threads | 13.8 | 22.8 | 863 MB | 201.6 MB index |
| kernel 300K, 1 thread | 29.9 | 18.8 | 452 MB | **byte-identical** to the 4-thread file (cmp, md5 66303f90...) |
| Tantivy 300K, default (8 threads) | 8.55 | 15.8 | 614 MB | add 4.1 s, merge to 1 segment 4.4 s |
| Tantivy 300K, 4 threads | 12.3 | 15.6 | 569 MB | add 3.9 s (load avg jumped 7.4 -> 9.9) |
| kernel 1M, 4 threads, round 1 | 61.6 | 85.4 | 1,033 MB | rebuilt file == shipped wiki-1m.v5.idx (cmp) |
| Tantivy 1M, default, round 1 | 44.8 | 56.5 | 1,242 MB | load avg rose to 12.3 during this run |
| Tantivy 1M, default, round 2 | 27.0 | 50.5 | 1,240 MB | |
| kernel 1M, 4 threads, round 2 | 69.5 | 83.1 | 1,314 MB | |

- Claimed: "1M in 43 s on 4 threads (Tantivy 46 s)". Measured (alternated K T T K): kernel 61.6 /
  69.5 s, Tantivy 44.8 / 27.0 s. The kernel spends 1.5-1.7x Tantivy's CPU (83-85 vs 50-57 user s) for
  the same 1M docs; at 300K also 1.4x (22.8 vs 15.8). The kernel is not faster than Tantivy at 1M; the
  claim's 46 s for Tantivy looks like a contended run (my round 2 took 27 s).
- Tantivy's default `Index::writer(1 GB)` uses min(available_parallelism = 10, MAX_NUM_THREAD = 8) = 8
  indexing threads (tantivy-0.27.0/src/index/index.rs:757); the claim compares "4 threads" to 8 without
  saying so. On this 4P+6E machine the extra threads bought nothing in the add phase (4.1 vs 3.9 s).
- Peak memory is comparable (kernel 0.86-1.31 GB vs Tantivy 0.57-1.24 GB) and the kernel's grows
  little from 300K to 1M (batches of 64 MB text, lib.rs:503-512): "bounded memory" holds roughly.

### 9. C2 sizes like for like: the Wikipedia "smaller than Tantivy" is the row order, not the format

Section sizes, `lab-v5 stats <idx>` vs Tantivy's files (`ls -l`), MB = 1e6 bytes:

| | kernel lexicon | kernel postings (docs+tfs+bounds) | lengths + ids | positions | total |
|---|---:|---:|---:|---:|---:|
| wiki-1m | 26.3 | 267.5 | 2.0 + 4.0 | 398.5 | 698.4 |
| wiki-2m | 38.6 | 522.7 | 4.0 + 8.0 | 773.6 | 1,346.9 |
| msm-5m | 19.0 | 400.6 | 10.0 + 20.0 | 268.9 | 718.6 |

| | Tantivy .term | .idx (docs+freqs+skips/block-max) | .fieldnorm | .pos | .store (empty) | total |
|---|---:|---:|---:|---:|---:|---:|
| wiki-1m | 20.2 | 248.1 | 1.0 | 446.8 | 4.0 | 720.1 |
| wiki-2m | 29.7 | 483.8 | 2.0 | 871.2 | 8.0 | 1,394.8 |
| msm-5m | 15.5 | 324.9 | 5.0 | 255.9 | 20.1 | 621.4 |

- Everything but positions (what every non-phrase query reads): kernel 299.8 vs Tantivy 269.3 MB at 1M
  (+11%), 573.3 vs 515.5 at 2M (+11%), 449.7 vs 345.4 at 5M MS MARCO (+30%). The 1M/2M total win
  comes only from positions (-11%).
- Same row order for Tantivy: my variant `SORTLEN=1 tantivy-lab2 build ...` adds a u64 fast field `len`
  (token count) and sets `IndexSettings.sort_by_field = len Asc` (shortest first, the kernel's
  Order::Length; Tantivy 0.27 supports this natively). wiki-1m: **628.3 MB** total (.idx 216.5, .pos
  386.6, .term 20.1, .store 4.0, .fast 0.07, .fieldnorm 1.0), i.e. 624 MB without the empty store and
  the sort field: **the kernel (698.4 MB) is 12% larger than Tantivy given the same row order**.
  msm-5m sorted: 592.6 MB (572.5 without store/fast) vs kernel 718.6 (+21% / +25%).
- Same row order also speeds Tantivy's top-k (wiki-1m, paired vs unsorted Tantivy): or top 1.14x,
  and top 1.14x, span-or top 1.11x, span-and top 1.08x; counts within 5%. Kernel vs length-sorted
  Tantivy at k=10: or top 2.61x [2.24, 2.98] (was 2.97), and top **1.04x [0.87, 1.28]**, geo 0.81,
  Tantivy wins 207/302; phrase top 1.29x; phrase count 0.89x; span-or top 3.80x. At 5M the sort helps
  Tantivy ~5% on or/and top (noisy, load 10-13): kernel lead or top 3.45x, and top 1.00x.
- Build of the sorted Tantivy 1M index: 31.7 s wall, 61 user s, 1.30 GB peak footprint (vs kernel
  61-69 s, 83-85 user s).

### 10. MS MARCO 5M at k = 100 / 1,000 (one run each, load average up to 12.6)

T/K ratio of sums, k = 10 -> 100 -> 1000: or top 3.63 -> 2.55 -> 1.94; and top 1.04 -> **0.96 -> 0.94**;
phrase top 3.52 -> 2.13 -> 1.45; span-or 3.17 -> 2.64 -> 2.14; span-and 6.79 -> 6.05 -> 3.85 (vs
Tantivy's slow pruned AND, section 4); span-phr 4.04 -> 3.52 -> 1.74. Worst AND queries for the kernel
are stopword-only: `of the to` 44.9 vs 9.75 ms at k=100 and 60.6 vs 14.1 ms at k=1000; `a the`
16.9 vs 3.3 ms (k=100), 40.4 vs 7.3 ms (k=1000).

### 11. MS MARCO "500 real queries": only the OR set is real

bench/queries.py:45-66: with real queries given, only `or` samples them; `and` is 2-3 distinct words
drawn from one random document, `phrase` is 2-3 consecutive tokens from a random document, resampled
when it matches more than MAX_PHRASE_MATCHES = 20,000 docs (0.4% of 5M) (queries.py:12, 63-66). The
query file confirms it: and max 3 terms (254 two-term, 246 three-term), phrase max 3, or mean 5.71.
So "MS MARCO 5M (500 real queries): top-10 AND ... phrase ..." describes synthetic sets, and the
phrase set excludes every common phrase by construction. Run on the real 500 queries as AND/phrase
($S/msm-real.tsv, 2 runs each): and top 63.5 vs 266.4 ms (4.2x; 2.97x vs Tantivy's unpruned AND),
and count 3.5x, phrase top 67.7 vs 77.3 (1.14x), phrase count 52.6 vs 76.6 (1.46x) -- the label is
wrong, but the real set does not hurt the kernel.

### 12. Instructions are not comparable across engines

Same pass, wiki-1m (k-instr / k-cycles per query, IPC): or top kernel 1013/326 (3.1), Tantivy
3781/918 (4.1): the instruction ratio says 3.7x, cycles 2.8x, time 3.0x. and top 909/289 (3.1) vs
1303/325 (4.0): instructions 1.43x, cycles 1.12x, time 1.19x. phrase count 3454/1019 vs 2357/895:
instructions 0.68x, cycles 0.88x. span-and top 965/341 vs 8683/1768: 9.0x vs 5.2x. IPC differs by up
to 1.6x between the engines, so "instructions per query" is a stable A/A metric for one engine but
overstates the kernel's cross-engine lead by up to 1.7x where Tantivy runs at higher IPC.

### 13. Phrase top-k compares two different ranking functions (up to 176x from semantics alone)

The kernel ranks phrase matches by the AND-of-words BM25 sum, so its top-k can stop after k good
matches using word bounds; Tantivy ranks by BM25 of the phrase frequency, which needs every match's
positions, and has no phrase pruning (PhraseWeight uses the default for_each_pruning). The baseline
README calls "the work done comparable"; it is not. wiki-1m, dense.tsv (top-10 ms kernel/Tantivy):
`of the` 0.84/147.8, `in the` 3.15/138.2, `to the` 0.50/111.5, `the who` 2.06/35.2, `one of the most`
0.36/17.1, `at the end of the` 0.42/20.1. The same queries' counts (identical semantics for both:
the number of docs containing the phrase) total kernel 886.8 vs Tantivy 750.8 ms (Tantivy faster).
In the claimed tables the like-for-like phrase comparison is count: wiki-1m 73.2 vs 65.5 (Tantivy
wins 248/302), 2M 141.8 vs 131.2, span 205 vs 210, MS MARCO 720 vs 870 (1.2x); the claimed top-10
phrase leads (1.3x, 1.7x, 4.0x, 3.5x) are produced by the cheaper ranking definition.

Single dense terms, top-10 (Tantivy as TermQuery): the 0.626/0.188, is 0.155/0.045, of 0.117/0.051,
and 0.114/0.043, was 0.084/0.040: kernel 1.1-3.4x slower on every one-term stopword query.

### 14. A/A: this machine cannot resolve differences below ~20%

Same binary, same index, back-to-back (pair.py on two dumps of one engine; ratio of sums):
kernel wiki-1m run c / run b: 0.83 to 1.10 across workloads (or top 1.10, span-phr top 0.83);
Tantivy wiki-1m: 0.97 to 1.05; Tantivy msm-5m: 0.96 to 1.17, and span-phr top 0.15 (one run 6.7x
slower with the same instruction counts). bench-method.md 3.4 (this project's own protocol) accepts a
session only if the A/A interval lies within [0.98, 1.02] and asks for R = 10 shuffled passes,
P-cycle-share and page-in gates, bootstrap intervals, geometric means and win counts; the lab binaries
implement none of that (best of 3-5 passes in fixed order). Consequence: the claimed AND top-10 leads
(1.15x, 1.20x), the MS MARCO AND "Tantivy faster in total" (0.92x), the count-phrase gaps (0.9x) and
all build-time comparisons are inside the noise and should not be stated as wins or losses.

Tools and inputs for re-running are copied to engine-review-b/r2/tools (pair.py, evict.py, query
files); Tantivy variant: engine-review-b/r2/tantivy-lab2 (env SINGLE, NOPRUNE, HOT, FIRST, TTHREADS,
SORTLEN); kernel probe: engine-review-b/examples/r2.rs (`cargo build --release --example r2`);
length-sorted Tantivy indexes kept at engine-review-b/r2/build/t-sorted-1m and t-sorted-5m.

### 15. Missing baselines

Only Tantivy was measured. No JDK is installed (`/usr/libexec/java_home -V`: "Unable to locate a Java
Runtime"), so Lucene was never attempted although it runs natively on the M4; PISA and IResearch need
x86 Linux (sota-baselines.md 2.10); ParadeDB needs the Docker daemon (down); TIN is closed. In the
public Game results (sota-baselines.md 2.3, set B, 9800X3D) Tantivy is the slowest complete engine on
exactly the classes with the largest claimed ratios: TOP_10 union mean Tantivy 792 us vs Lucene 10.4-bp
242 / IResearch 372; COUNT union 936 vs 368 / 303; intersection top-10 486 vs 181 / 390; phrase 952 vs
584 / 846. [E, cross-machine] Dividing the kernel's measured leads by those gaps: top-10 OR ~0.8-1.1x
vs Lucene-bp, ~1.2-1.7x vs IResearch; top-10 AND ~2-3x behind Lucene-bp; union count still ~3x ahead.

### 16. Ranked summary (most severe first)

1. critical -- C4 1M build ordering is false here: kernel 61.6 / 69.5 s vs Tantivy 44.8 / 27.0 s
   (alternated), 1.5-1.7x Tantivy's CPU; Tantivy ran 8 threads, undisclosed. Byte-identity holds.
2. major -- top-k phrase is a different (cheaper, prunable) ranking than Tantivy's; same-semantics
   counts are a tie or Tantivy-faster; up to 176x on common phrases from semantics alone.
3. major -- k = 10 only: at k = 100/1000 Tantivy is faster on Wikipedia AND and phrase; OR lead 3.0x
   -> 1.4x (1M), 3.6x -> 1.9x (5M).
4. major -- C2: with the same (length) row order Tantivy is 12% smaller than the kernel at 1M; the
   kernel's non-position data is 11-30% larger; MS MARCO kernel 21-25% larger than sorted Tantivy.
5. major -- totals hide that Tantivy wins 60-82% of Wikipedia AND/phrase queries; no CIs; A/A noise
   up to 17% per workload and one 6.7x outlier; the project's own protocol is not followed.
6. major -- stopword conjunctions (top-k) 2-12x slower than Tantivy; not in the claims.
7. major -- span/long AND wins are over Tantivy 0.27's block-max intersection, which is 1.9x-13.7x
   slower than Tantivy's own unpruned intersection; vs the better path 2.8x / 3.7x, not 5.3x / 50x.
8. major -- cold page cache: OR top tie, phrase 1.06x, first query 2.7x slower; claims are warm only.
9. major -- missing baselines; Tantivy is the weakest frontier engine in the claim's best categories.
10. minor -- one-term queries wrapped in a one-clause BooleanQuery (11x / 377x penalty on `the`).
11. minor -- "500 real queries" on MS MARCO: and/phrase sets are synthetic, phrase capped at 20K hits.
12. minor -- instruction ratios across engines overstate the lead (IPC differs up to 1.6x).

Held up: C3 k=10 totals reproduce within ~5%; the baseline really uses Tantivy's pruned TopDocs and
Count fast paths, one segment, same dedup, same rusage counting, same build profile, NEON bitpacking;
4-thread throughput lead holds (3.1x / 4.2x / 7.7x); long queries favour the kernel; real MS MARCO
queries as AND/phrase favour the kernel; byte-identical parallel builds; comparable bounded build
memory; C2 raw byte totals are correct; every "exact" column was true, including k=100/1000.

Honest headline (suggested): "Apple M4, shared and noisy (A/A +-17%), one thread, warm page cache,
one segment, 1M-5M docs, k = 10, against Tantivy 0.27 only: exact top-10 OR 2.6-3.6x faster in total
(geometric mean 1.6-3.8x); union counts 9-23x (Tantivy's weakest class); top-10 AND a tie (Tantivy
faster on two thirds of Wikipedia queries, 2-12x faster on stopword conjunctions); phrase counts a tie;
top-k phrase uses a cheaper ranking than Tantivy's and is not comparable. The lead shrinks with k
(OR 1.4-1.9x at k = 1000; AND and phrase Tantivy-faster) and vanishes with a cold cache. Index within
3% of insertion-order Tantivy on Wikipedia, 12% larger than Tantivy in the same row order, 21-25%
larger on MS MARCO. Build costs 1.5x Tantivy's CPU. Lucene, IResearch, PISA, ParadeDB, TIN: not run."
