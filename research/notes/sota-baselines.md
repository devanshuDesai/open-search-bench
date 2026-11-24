# sota-baselines: the actual state of the art on our corpus family, and an entry in Search Benchmark, the Game

Research notes, 2026-11-20. Question: what do Lucene 10.x, PISA, IResearch (SereneDB), Tantivy forced to
one segment, and the newer entrants actually do on the Wikipedia corpus and queries our harness uses; is the
kernel's ranked OR ahead of vectorized MAXSCORE at all; which mechanisms are worth porting; what headline
replaces "7x faster than Tantivy"; and how the kernel becomes an engine a third party can rerun.

Tags: **[V]** verified (I read the primary source, the code, or computed it from the published raw data),
**[L]** likely (secondary source or strong inference), **[U]** unverified, **[E]** my estimate or arithmetic.
Sources are paraphrased. "The Game" = github.com/quickwit-oss/search-benchmark-game.

Disclosure: no build and no benchmark was run. I fetched public text files (three `results.json` files, the
Game's engine adapters, tantivy-py and Tantivy collector sources) into the session scratchpad and computed
statistics from them offline, and read this repository's logs and result rows (read-only). All latencies
below are microseconds unless stated, single thread, index in memory.

Extends, does not repeat: `bench-method.md` (protocol, statistics, extrapolation rules), `pruning.md`
(algorithms, Lucene MaxScoreBulkScorer internals), `compression.md` (index size), `reordering.md` (BP),
`positions.md` (phrase), `tin.md` / `paradedb.md` (the Postgres competitors).

---

## 1. Summary

1. **Our Tantivy baseline never runs Tantivy's top-k algorithm.** tantivy-py 0.27.0 wraps every
   `Searcher.search` call in a `MultiCollector`. In Tantivy, block-max WAND / block-max AND is reached only
   through the top-by-score collector's own `collect_segment` (`for_each_pruning`); `MultiCollector` uses
   the trait default, which scores every match. Our logs agree: Tantivy top-10 OR 199.3 QPS equals its
   COUNT OR 203.3 QPS, with p95 23.5 ms. That is the profile of the Game's exhaustive `TOP_100_COUNT`
   (p90 14.0 ms, p99 21.2 ms), not of its pruned `TOP_10` (p90 1.4 ms, p99 7.3 ms). On top of that: 7
   segments instead of 1, and COUNT measured through a scoring collector. [V code, V logs]
2. **The query sets are the same, so a per-class comparison is possible today.** ParadeDB's 302 Wikipedia
   query texts are exactly the Game's 301 union queries plus `the` (302 of 302 match). [V, local diff]
3. **Published frontier for those queries, top-10 union, mean / p50:** on a Ryzen 7 9800X3D (official
   results, May 2026) Lucene 10.4.0 309 / 169, Lucene 10.4.0-bp 242 / 134, IResearch 26.03.1 372 / 229,
   PISA 0.8.2 587 / 203, Tantivy 0.26 792 / 310. On a cloud Sapphire Rapids vCPU (GCP c3-highcpu-8,
   2026-11-15): IResearch 26.10.3 314 / 191, infino 0.11.26 316 / 216, Lucene 10.5.0-bp 470 / 291,
   Lucene 10.5.0 607 / 370, Tantivy 0.27 1382 / 551. [V, computed from the published results.json files]
4. **The kernel on the same texts (Apple M4, 4.64M docs): top-10 OR p50 490, 1/QPS 698, p99 1916.** Against
   numbers from a different (and on single-thread benchmarks slightly slower) desktop CPU this is about
   Tantivy-with-WAND speed at the mean, 2.1x to 3.7x behind Lucene 10.4 / Lucene-BP / IResearch at the
   median, and level with Lucene 10.4 at p99. Top-10 AND is 2.1x to 3.3x behind at the median. COUNT OR is
   the kernel's best class: mean 245 against 303 to 936, p99 471 against 1,322 to 8,417; but IResearch
   26.09 reports 144 on its own Zen 5 box. [L: cross-machine, cross-harness, corpus differs slightly]
5. **So "7x faster than Tantivy" and "COUNT OR 20x" are artefacts.** With Tantivy's real paths the ratios
   are roughly 1.1x to 1.4x (top-10 OR mean) and about 4x (COUNT OR mean, below 1x at the median). The
   median gap to Lucene and IResearch is the kernel's fixed per-query cost (dense N/64 arrays, collect,
   heapify), exactly the weakness the brief lists as (4). [L]
6. **The frontier moved after the versions named in the brief.** Lucene 10.4 (Feb 2026) doubled the
   postings block to 256 and the skip levels to 256 / 8,192; 10.5 (Jun 2026) widened SIMD use in bulk
   scoring; a 10.6 change log exists. IResearch got about 2x faster between 26.03.1 and 26.10 (blocks of
   256, block index, rebuilt execution layer). infino (Rust, BP at compaction, threshold seeding) entered
   upstream on 2026-11-12. Tantivy 0.27 added block-max pruning for conjunctions but still uses block-max
   WAND for unions and is 5x slower than Lucene 10.5 on turbopuffer's long-query set. [V]
7. **Exact BM25 is not unique, and nobody checks it.** IResearch stores document lengths at full
   precision and says so. The Game prints `1` for every TOP_k command and compares only counts. The PISA
   entry scores with 8-bit quantized BM25, primes every union with a top-10 threshold even for TOP_100 and
   TOP_1000 (not rank-safe), and mis-parses negation and required/optional queries. Lucene's entry sets
   k1 = 0.9, b = 0.4 while Tantivy's uses 1.2 / 0.75. [V code]
8. **Index and build, with positions, 5,032,104 docs:** Lucene 10.5.0-bp 2.51 GB (498 B/doc), IResearch
   26.10.3 2.60 GB, infino 2.65 GB, Lucene 10.5.0 2.81 GB, Tantivy 0.27 3.03 GB; build 80.5 s (IResearch,
   one thread) to 688 s (Lucene-BP). The kernel: 3.27 GB (704 B/doc) without positions, 238 s on a faster
   core. [V for the engines; V for our log]
9. **Entering the Game is two small binaries and a Makefile** (section 4.1). Without phrase queries the
   kernel is excluded from the headline AVERAGE row, as PISA is. Maintainers require a pinned version,
   single-threaded queries, reordering declared in the engine name, and an honest `details.json`. [V]
10. **Honest headline today:** exact, oracle-verified BM25 at roughly Tantivy's pruned speed for ranked OR,
    with the flattest tails and among the fastest union counts; behind Lucene 10.4+/IResearch/infino by
    2x to 4x at the median, with a larger index and no phrase queries. Everything else is a forecast until
    one same-box run exists.

---

## 2. Findings

### 2.1 The Game: protocol, rules, what it does and does not measure

All [V] (README.md, CONTRIBUTE.md, Makefile, src/client.py, corpus_transform.py at master, 2026-11-20).

- **Corpus**: `make corpus` downloads a Wikipedia JSON dump and runs `corpus_transform.py`, which lowercases
  and replaces every run of non-letters (`[^a-zA-Z]+`) with one space. Output lines are
  `{"id": url, "text": ..., "sort_field": random u32}`. 5,032,104 documents, 8,327,453,114 bytes
  (run metadata in infino's results file). Digits do not survive; any whitespace tokenizer is correct.
- **Queries**: `queries.txt`, 962 JSON lines with tags. 301 union (198 two-term, 83 three-term, 20 longer,
  max 21 terms), 300 intersection, 300 phrase, 40 required+optional (`+climate policy`), 19 negated
  (`+python -snake -monty`), 1 term (`the`), 1 two-phase (`+"the who" +uk`). Only six syntactic shapes:
  clauses `word`, `+word`, `-word`, `"words"`, `+"words"`. Four queries repeat a term. Mean 2.5 terms.
  Stopword-only queries: `the` and the three forms of `to be or not to be`.
- **Engine contract**: a directory under `engines/` with a Makefile providing `clean`, `compile`, `index`
  (program reads corpus lines on stdin), `serve` (program reads `COMMAND<TAB>query` lines on stdin and
  prints one line per query: the match count for COUNT and TOP_k_COUNT, `1` for TOP_k, `UNSUPPORTED`
  otherwise). Optional `details.json` (list of description strings shown in the table header).
- **Driver**: one process per (engine, command); queries shuffled once with seed 2; warm-up loops over all
  queries until `WARMUP_TIME` (60 s) has passed; then `NUM_ITER` (10) passes; per query the 10 wall times
  (`time.monotonic` around write, flush, readline) are stored sorted. The time therefore includes query
  parsing and one pipe round trip. Floor: COUNT of `the` (a document-frequency lookup) takes 3 to 6 us
  on the 9800X3D run and 16 to 26 us on the cloud run.
- **Commands** in the default run: `TOP_10 TOP_100 TOP_1000 TOP_100_COUNT COUNT`.
- **Page metric**: until 2026-09-05 the web page showed, per query, the minimum of the 10 runs; PR #95
  switched it to the average of the 10. Aggregates are AVERAGE, P50, P90, P99 over queries. An engine with
  any unsupported query gets no aggregate row ("Some Unsupported Queries").
- **Not measured**: top-k results are never checked (TOP_k prints `1`); index size and build time
  (infino's fork adds both); deletes, multiple segments, multiple fields, filters (a filter PR has been
  open since 2024), cold cache, scale beyond 5M documents. The ten heaviest queries are 26% to 37% of an
  engine's total time, so the ALL average is driven by about 1% of the queries [V, computed]. Maintainers
  are discussing geometric means and per-category views (PR #92 thread).
- **Rules maintainers applied to new engines** (PR #82 IResearch, PR #92 infino, PR #89): pin the engine
  to a version; the query side must be single-threaded (infino was sent back for using 4 threads);
  document reordering must appear in the engine name (`-bp`) and in `details.json`; a two-pass
  TOP_k_COUNT (pruned top-k plus a separate count) is accepted by Paul Masurel, although the IResearch
  author argues it removes the only command that times exhaustive scoring; threshold seeding before the
  main pass is accepted as fair if described. Review latency: IResearch 5 days, infino 3.5 months, an
  engine that is slower than the incumbents (PR #99) still open.
- The README forbids marketing that quotes a single favourable ratio, with a threatened wall of shame.

### 2.2 Three public result sets, and a correction to the brief

| Label | Source | Date | Hardware | Engines |
|---|---|---|---|---|
| A | quickwit repo, commit f414945 | 2026-03-24 | not recorded; README at that commit still names an AWS c7i.2xlarge from 2025 [V]; committed by a SereneDB engineer whose company publishes on a Ryzen 9 9950X [L] | tantivy-0.25, lucene-10.3.0, lucene-10.3.0-bp, pisa-0.8.2, iresearch-26.03.1 |
| B | quickwit repo, master (commit c2b2850) | 2026-05-30 | AMD Ryzen 7 9800X3D, 32 GB (PR #89 comment; README updated 2026-07-18) [V] | tantivy-0.26, lucene-10.4.0, lucene-10.4.0-bp, pisa-0.8.2, iresearch-26.03.1 |
| C | infino-ai fork, `results-full.json` | 2026-11-15 | GCP c3-highcpu-8, Xeon Platinum 8481C 2.7 GHz (Sapphire Rapids), 8 vCPU / 16 GiB [V] | infino-0.11.26, infino-main, tantivy-0.27, lucene-10.5.0, lucene-10.5.0-bp, iresearch-26.10.3 |

- The brief's reference (Tantivy 0.25 980 us, Lucene 10.3.0 626, Lucene 10.3.0-bp 416, IResearch 558,
  p50 312 / 229 / 180 / 217) is set A with the per-query-minimum page metric. I reproduce it from the raw
  file: 980 / 626 / 417 / 558 and p50 309 / 228 / 179 / 216. [V] The 9800X3D belongs to set B, not A.
  A's machine is of the same class: PISA, whose code did not change, averages 462 in A and 495 in B. [E]
- Set C is run by a competitor of everyone in it (infino), nightly, with public scripts. It also contains
  a second file with turbopuffer's 31 queries and turbopuffer's own published timings spliced in.
- A fourth, vendor-run set: SereneDB's playground (Ryzen 9 9950X; IResearch 26.09, Lucene 10.5, Tantivy
  0.26; per-query best of 10, mean). COUNT / TOP_100 / TOP_100_COUNT: union 144 / 336 / 1063 (Lucene 349 /
  577 / 4904, Tantivy 917 / 1089 / 2666); intersection 199 / 240 / 327 (305 / 338 / 504; 357 / 482 /
  491); phrase 694 / 627 / 733 (1508 / 1276 / 1578; 900 / 926 / 927). [V that the page says so; the cell
  mapping is confirmed by their published ratio table]
- Other forks exist: turbopuffer (FTS v2, c7i.2xlarge), SeekStorm (claims 7.2x over the better of Lucene
  and Tantivy using the top-k-plus-count result type), and a draft entry that reports itself slower than
  both incumbents. [V pages exist; numbers are the vendors'. L, my inference from the adapters: in that
  result type Lucene and Tantivy score every match, so the comparison is pruned against exhaustive, the
  same mistake as ours in 2.7]

### 2.3 Latency per query class

Computed by me from the raw files; per-query statistic = minimum of 10 runs; cells are mean / p50 / p99 over
the queries of the class. `*` = aggregate over supported queries only. [V]

**Set B, Ryzen 7 9800X3D, TOP_10**

| class (queries) | tantivy-0.26 | lucene-10.4.0 | lucene-10.4.0-bp | pisa-0.8.2 | iresearch-26.03.1 |
|---|---|---|---|---|---|
| all (962) | 796 / 259 / 7657 | 556 / 204 / 4877 | 379 / 149 / 2820 | 495* / 177 / 3785 | 571 / 222 / 5347 |
| union (301) | 792 / 310 / 7291 | 309 / 169 / 1798 | 242 / 134 / 1503 | 587 / 203 / 3932 | 372 / 229 / 2738 |
| union, 2 terms (198) | 342 / 195 / 2156 | 169 / 119 / 860 | 136 / 97 / 790 | 211 / 140 / 1323 | 205 / 169 / 865 |
| union, 3 terms (83) | 952 / 772 / 4364 | 372 / 305 / 1305 | 291 / 252 / 1204 | 613 / 539 / 2013 | 486 / 456 / 1474 |
| union, 4+ terms (20) | 4594 / 1571 / 32599 | 1426 / 617 / 8966 | 1085 / 524 / 6108 | 4191 / 1138 / 31001 | 1557 / 831 / 7017 |
| intersection (300) | 486 / 174 / 3299 | 241 / 156 / 1447 | 181 / 112 / 1086 | 354 / 147 / 2502 | 390 / 149 / 2471 |
| intersection, 2 terms (198) | 300 / 126 / 2510 | 159 / 120 / 814 | 121 / 89 / 750 | 237 / 116 / 2054 | 230 / 107 / 1798 |
| intersection, 3 terms (83) | 601 / 330 / 3067 | 326 / 278 / 1168 | 237 / 191 / 1008 | 423 / 258 / 2244 | 531 / 323 / 2388 |
| intersection, 4+ terms (19) | 1921 / 365 / 22302 | 717 / 360 / 4946 | 560 / 266 / 4807 | 1272 / 246 / 13882 | 1447 / 359 / 15467 |
| phrase (300) | 952 / 254 / 11373 | 940 / 315 / 5165 | 584 / 211 / 2820 | unsupported | 846 / 256 / 9663 |
| phrase, 2 terms (198) | 673 / 200 / 8415 | 442 / 230 / 3653 | 294 / 164 / 2409 | | 527 / 202 / 7392 |
| phrase, 3 terms (83) | 921 / 437 / 6666 | 1107 / 594 / 4624 | 618 / 368 / 2736 | | 980 / 523 / 6539 |
| phrase, 4+ terms (19) | 4002 / 635 / 53568 | 5394 / 757 / 63781 | 3465 / 443 / 42069 | | 3581 / 670 / 42953 |
| required+optional (40) | 1842 / 1251 / 6109 | 1444 / 914 / 5647 | 984 / 660 / 3970 | 388 (wrong semantics) | 1158 / 707 / 4459 |
| negated (19) | 220 / 160 / 784 | 270 / 255 / 620 | 198 / 166 / 507 | 98 (wrong semantics) | 184 / 123 / 604 |

**Set B, COUNT**

| class | tantivy-0.26 | lucene-10.4.0 | lucene-10.4.0-bp | pisa-0.8.2 | iresearch-26.03.1 |
|---|---|---|---|---|---|
| all | 731 / 170 / 8424 | 700 / 225 / 6925 | 550 / 162 / 4597 | 1564* / 244 / 18328 | 466 / 176 / 3462 |
| union | 936 / 178 / 8417 | 364 / 219 / 1638 | 368 / 163 / 2805 | 3002 / 548 / 24433 | 303 / 190 / 1322 |
| union, 2 terms | 234 / 109 / 4144 | 178 / 137 / 722 | 125 / 102 / 444 | 602 / 285 / 8513 | 162 / 132 / 502 |
| union, 3 terms | 1608 / 703 / 4717 | 580 / 597 / 1067 | 773 / 428 / 2914 | 4973 / 3297 / 14291 | 459 / 460 / 849 |
| union, 4+ terms | 5104 / 4864 / 22557 | 1303 / 1150 / 5513 | 1091 / 1011 / 4597 | 18581 / 17589 / 114114 | 1054 / 768 / 5128 |
| intersection | 376 / 128 / 2803 | 295 / 183 / 1571 | 187 / 119 / 1046 | 311 / 135 / 2001 | 283 / 136 / 1963 |
| intersection, 2 terms | 231 / 101 / 1877 | 205 / 129 / 1005 | 139 / 93 / 612 | 207 / 105 / 1688 | 181 / 95 / 1042 |
| intersection, 3 terms | 485 / 266 / 2460 | 438 / 328 / 1622 | 261 / 203 / 1047 | 383 / 239 / 1876 | 444 / 291 / 1963 |
| phrase | 954 / 251 / 11551 | 1493 / 350 / 14266 | 1138 / 274 / 9780 | unsupported | 841 / 256 / 9515 |
| required+optional | 51 / 33 / 202 | 10 / 11 / 20 | 9 / 10 / 14 | 878 | 8 / 8 / 10 |

Exhaustive scoring (`TOP_100_COUNT`, set B, mean / p50): union Tantivy 3253 / 1181, Lucene 5206 / 1629,
Lucene-BP 4658 / 1308, PISA 2948 / 557, IResearch 1480 / 610; intersection 511 / 190, 508 / 231, 348 / 163,
359 / 148, 398 / 155. Deeper k (union mean): TOP_100 1236 / 602 / 451 / 833 / 624; TOP_1000 2258 / 1436 /
1022 / 1126 / 1166 (the PISA figures at k = 100 and 1000 are not rank-safe, see 2.8).

**Set A (Lucene 10.3.0, the versions in the brief), mean / p50 / p99**

| | tantivy-0.25 | lucene-10.3.0 | lucene-10.3.0-bp | pisa-0.8.2 | iresearch-26.03.1 |
|---|---|---|---|---|---|
| TOP_10 all | 980 / 309 / 7776 | 626 / 228 / 5201 | 417 / 179 / 3104 | 462* / 167 / 3536 | 558 / 216 / 5140 |
| TOP_10 union | 806 / 322 / 6617 | 367 / 193 / 2935 | 307 / 162 / 2255 | 547 / 190 / 3657 | 363 / 225 / 2612 |
| TOP_10 intersection | 599 / 229 / 3599 | 287 / 173 / 1635 | 216 / 130 / 1317 | 331 / 138 / 2320 | 381 / 149 / 2336 |
| TOP_10 phrase | 1042 / 326 / 11660 | 1053 / 355 / 5201 | 607 / 226 / 3132 | unsupported | 831 / 255 / 10439 |
| COUNT union | 867 / 163 / 7931 | 424 / 226 / 2256 | 415 / 173 / 2733 | 2820 / 514 / 22931 | 284 / 178 / 1237 |
| COUNT intersection | 468 / 192 / 3080 | 324 / 194 / 1811 | 201 / 126 / 1118 | 293 / 131 / 1855 | 275 / 134 / 1865 |
| COUNT phrase | 1016 / 324 / 11475 | 1553 / 388 / 15720 | 1205 / 292 / 11411 | unsupported | 817 / 254 / 10129 |

**Set C, cloud Sapphire Rapids vCPU, newest versions, mean / p50 / p99**

| | infino-0.11.26 (BP) | tantivy-0.27 | lucene-10.5.0 | lucene-10.5.0-bp | iresearch-26.10.3 |
|---|---|---|---|---|---|
| TOP_10 all | 467 / 227 / 3246 | 1313 / 440 / 12258 | 1068 / 421 / 8375 | 800 / 322 / 6253 | 531 / 221 / 4442 |
| TOP_10 union | 316 / 216 / 1602 | 1382 / 551 / 12258 | 607 / 370 / 3785 | 470 / 291 / 3064 | 314 / 191 / 2485 |
| union, 2 terms | 195 / 159 / 792 | 626 / 372 / 3606 | 350 / 272 / 1602 | 282 / 229 / 1430 | 184 / 142 / 825 |
| union, 3 terms | 398 / 325 / 1156 | 1669 / 1327 / 7563 | 735 / 648 / 2352 | 580 / 485 / 2172 | 391 / 321 / 1356 |
| union, 4+ terms | 1178 / 593 / 6182 | 7681 / 2355 / 53241 | 2620 / 1262 / 13734 | 1869 / 902 / 9190 | 1283 / 653 / 6210 |
| TOP_10 intersection | 219 / 157 / 909 | 486 / 263 / 2541 | 490 / 342 / 2726 | 371 / 244 / 2032 | 262 / 164 / 1441 |
| TOP_10 phrase | 780 / 375 / 4405 | 1768 / 499 / 20649 | 1779 / 597 / 8375 | 1310 / 425 / 6539 | 947 / 359 / 5454 |
| required+optional | 753 / 571 | 3332 / 2207 | 2737 / 1760 | 1833 / 1256 | 770 / 575 |
| COUNT union | 275 / 219 / 1029 | 1733 / 326 / 15824 | 767 / 458 / 3512 | 732 / 326 / 5221 | 303 / 205 / 1284 |
| COUNT intersection | 229 / 171 / 825 | 654 / 283 / 4048 | 582 / 345 / 3228 | 364 / 235 / 2008 | 283 / 158 / 1964 |
| COUNT phrase | 1395 / 515 / 14062 | 1719 / 481 / 20289 | 2738 / 646 / 25136 | 2211 / 519 / 19321 | 1208 / 398 / 11402 |
| TOP_100_COUNT union | 1902 / 958 | 5171 / 1999 | 9874 / 3166 | 9077 / 2576 | 2125 / 1019 |

Readings:

- Document reordering is worth 22% to 38% on Lucene (set B: union 309 to 242, intersection 241 to 181,
  phrase 940 to 584, all queries 556 to 379), and Lucene-BP is the fastest of Tantivy, Lucene, Lucene-BP
  and IResearch on 273 of the 301 union queries. [V]
- IResearch improved about 2x in seven months: 372 on a 9800X3D in May versus 314 on a cloud vCPU that
  runs the other engines 1.75x to 1.9x slower in November. [E from V numbers]
- WAND ages badly with query length: Tantivy's union mean grows 13x from 2 terms to 4+ terms (342 to
  4594), Lucene's 8.4x, IResearch's 7.6x. [V]
- Tantivy's COUNT union median (178) is close to the best (163) and it is the fastest engine on 123 of
  the 301 queries, yet its mean (936) is the worst of the four complete engines: a few dense unions cost
  it 4 to 23 ms. Means and medians rank engines differently; report both. [V]

### 2.4 Stopword-only, single-term and long queries (per query, minimum of 10 runs)

| query, command | tantivy | lucene | lucene-bp | pisa | iresearch | infino |
|---|---|---|---|---|---|---|
| **Set B (9800X3D)**: `the`, TOP_10 | 679 | 666 | 442 | 26807 | 78 | |
| `to be or not to be` union, TOP_10 | 19710 | 5344 | 4203 | 31001 | 5347 | |
| same as intersection, TOP_10 | 22302 | 4946 | 4807 | 13882 | 15467 | |
| same as phrase, TOP_10 | 53568 | 63781 | 42069 | unsupported | 42953 | |
| `the incredibles` union, TOP_10 | 445 | 330 | 428 | 60 | 128 | |
| 21-term paragraph union, TOP_10 | 32599 | 8966 | 6108 | 25915 | 7017 | |
| `to be or not to be` union, COUNT | 6972 | 1402 | 1392 | 24433 | 1751 | |
| `the incredibles` union, COUNT | 4207 | 57 | 34 | 8508 | 308 | |
| 21-term paragraph union, COUNT | 22557 | 5513 | 4597 | 114114 | 5128 | |
| **Set C (cloud)**: `the`, TOP_10 | 1484 | 982 | 672 | | 70 | 89 |
| `to be or not to be` union, TOP_10 | 35516 | 8869 | 5841 | | 3527 | 3353 |
| same as intersection, TOP_10 | 4714 | 8526 | 6647 | | 5058 | 3107 |
| same as phrase, TOP_10 | 101455 | 129610 | 113483 | | 53539 | 35660 |
| `the incredibles` union, TOP_10 | 724 | 528 | 523 | | 150 | 75 |
| 21-term paragraph union, TOP_10 | 53241 | 13734 | 9190 | | 6210 | 6182 |
| `to be or not to be` union, COUNT | 10886 | 3120 | 2872 | | 954 | 1029 |

turbopuffer's 31-query set (two single terms, stopword pairs, 3 to 4 term queries with and without
stopwords as union and intersection, seven long natural-language unions of 8 to 57 words; set C machine;
turbopuffer's own column is its published c7i.2xlarge run through localhost HTTP). TOP_10 mean / p50:
infino-main 2039 / 433, IResearch 26.10.3 2178 / 542, infino 0.11.26 2240 / 434, turbopuffer 3170 / 2540,
Lucene 10.5.0-bp 3323 / 1057, Lucene 10.5.0 4379 / 1169, Tantivy 0.27 22968 / 2102. The slowest query (a
44-word question): turbopuffer about 10 ms, IResearch 15.7 ms, infino 22.6 ms, Lucene-BP 29.7 ms, Lucene
34.0 ms, Tantivy 342 ms. COUNT mean: infino 1012, IResearch 1198, Lucene-BP 2521, Lucene 3384,
turbopuffer 4635, Tantivy 10100. [V] Three of its queries contain numbers, which the Game corpus does not
have. This set, not the 962-query one, is the public proxy for agent-style and Stack-Exchange-span
queries, and it is where the ranking among engines changes most.

Readings:

- A stopword-only union costs the best engines 3 to 5 ms at 5M documents and nobody prunes it well; the
  phrase form costs 36 to 130 ms for everyone. This is the class that dominates the Stack Exchange trace.
- A rare term next to a stopword is where a primed threshold pays: 60 to 150 us for PISA (stored
  thresholds), infino (seeding) and IResearch, against 330 to 720 us for Lucene and Tantivy, and Lucene-BP
  gets worse when reordering moves the rare term's documents late (1,270 us in set A). [V numbers; the
  explanation is Adrien Grand's]
- `the incredibles` COUNT in 34 to 57 us on Lucene is the dense-bitset path: blocks of a dense term are
  stored as bit sets and ORed into a 4,096-doc window, then popcounted, below one instruction per match.

### 2.5 Index size and build time

Set C run metadata (same box, same corpus, positions on, plus a stored id and one numeric column) [V]:

| engine | index bytes | B/doc | build s | notes |
|---|---:|---:|---:|---|
| lucene-10.5.0-bp | 2,508,272,762 | 498 | 688.5 | all cores, force-merge to 1 segment, BP at the forced merge with a 256 MB budget |
| iresearch-26.10.3 | 2,596,071,366 | 516 | 80.5 | its README says indexing is deliberately single-threaded [L for this version] |
| infino-main | 2,641,584,990 | 525 | 147.9 | writer pool, compaction reorders by graph bisection |
| infino-0.11.26 | 2,648,023,198 | 526 | 163.1 | |
| lucene-10.5.0 | 2,806,485,465 | 558 | 164.8 | all cores, force-merge |
| tantivy-0.27 | 3,030,818,854 | 602 | 140.6 | 4 writer threads, 2 GB, then one merge |

- BP on Lucene: index 10.6% smaller, build 4.2x longer. infino's build with reordering takes the time of
  Lucene's build without it, so reordering need not cost 4x. [V numbers]
- Without positions: not published by any Game run. Tantivy's files on our own corpus (measured by the
  compression agent) put positions at 60.7% of the index, i.e. about 1.2 GB (258 B/doc) for documents,
  frequencies, skip data and dictionary. [V there, L as a proxy for Lucene and IResearch]
- The kernel: 3,117.5 MiB = 3.27 GB for 4,640,493 docs = 704 B/doc, no positions; build 237.9 s through
  the Python binding on an M4 (19,500 docs/s). That is 1.4x the best index that includes positions, about
  2.7x Tantivy's non-position part, and a third of IResearch's single-threaded ingest rate (62,500 docs/s
  on a slower core, positions included). [V our log; E ratios]
- Lucene 10.4's move to 256-doc blocks cost 0.5% on document/frequency files and 3.6% on position files
  (PR 15160). IResearch's October format (256-doc blocks, block index, short terms inlined in the
  dictionary, norms packed per row group) made documents+frequencies 20% smaller, positions 15% smaller
  and norms more than 50% smaller, by its vendor's account. [V sources say so]

### 2.6 Our harness against those numbers

Our rows (Apple M4, 4,640,493 docs, 302 texts, one client; `results/20261119-...` and `20261116-...`) [V]:

| workload | bitbm25 p50 / p95 / p99 ms | bitbm25 1/QPS ms | tantivy-py p50 / p95 / p99 ms | tantivy-py 1/QPS ms |
|---|---|---:|---|---:|
| top-10 OR | 0.490 / 1.021 / 1.916 | 0.698 | 1.697 / 23.50 / 31.81 | 5.02 |
| top-10 AND | 0.372 / 2.133 / 3.282 | 0.635 | 0.501 / 2.714 / 7.444 | 1.06 |
| top-10 phrase | unsupported | | 0.517 / 3.929 / 13.41 | 1.53 |
| COUNT OR | 0.241 / 0.359 / 0.472 | 0.245 | 1.451 / 24.06 / 32.58 | 4.92 |
| COUNT AND | 0.345 / 1.991 / 3.184 | 0.599 | 0.261 / 1.727 / 5.604 | 0.66 |

(1/QPS in those runs still contained result verification, so it overstates mean latency; p50 does not.)

Side by side with set B (9800X3D), same query texts, ratio = kernel / engine, above 1 means the kernel is
slower [L: different machine, harness, corpus normalisation and document count]:

| | kernel | Tantivy 0.26 | Lucene 10.4.0 | Lucene 10.4.0-bp | IResearch 26.03.1 | PISA 0.8.2 |
|---|---:|---:|---:|---:|---:|---:|
| top-10 OR p50 | 490 | 310 (1.6) | 169 (2.9) | 134 (3.7) | 229 (2.1) | 203 (2.4) |
| top-10 OR mean | <= 698 | 792 (0.9) | 309 (2.3) | 242 (2.9) | 372 (1.9) | 587 (1.2) |
| top-10 OR p99 | 1916 | 7291 (0.26) | 1798 (1.07) | 1503 (1.3) | 2738 (0.70) | 3932 (0.49) |
| top-10 AND p50 | 372 | 174 (2.1) | 156 (2.4) | 112 (3.3) | 149 (2.5) | 147 (2.5) |
| top-10 AND mean | <= 635 | 486 (1.3) | 241 (2.6) | 181 (3.5) | 390 (1.6) | 354 (1.8) |
| top-10 AND p99 | 3282 | 3299 (1.0) | 1447 (2.3) | 1086 (3.0) | 2471 (1.3) | 2502 (1.3) |
| COUNT OR p50 | 241 | 178 (1.35) | 219 (1.1) | 163 (1.5) | 190 (1.3) | 548 (0.44) |
| COUNT OR mean | <= 245 | 936 (0.26) | 364 (0.67) | 368 (0.67) | 303 (0.81) | 3002 (0.08) |
| COUNT OR p99 | 471 | 8417 (0.06) | 1638 (0.29) | 2805 (0.17) | 1322 (0.36) | 24433 (0.02) |
| COUNT AND p50 | 345 | 128 (2.7) | 183 (1.9) | 119 (2.9) | 136 (2.5) | 135 (2.6) |
| COUNT AND mean | <= 599 | 376 (1.6) | 295 (2.0) | 187 (3.2) | 283 (2.1) | 311 (1.9) |

What makes this more than a guess, and what limits it:

- The query texts are identical (302 of 302) [V]. Class membership differs by one or two queries: our OR
  and AND sets each hold all 302 texts (so they include `the`, and AND includes the 21-term paragraph),
  the Game's union class has 301 and its intersection class 300; our harness also removes repeated terms.
- Hardware does not rescue the kernel: Geekbench 6 single-core puts the M4 at about 3,770 to 3,850 and the
  9800X3D at about 2,970 to 3,340 [L, aggregator sites]. The 9800X3D has a 96 MB L3, which favours
  pointer-chasing over postings; our machine was shared and under memory pressure, which favours nothing.
- Corpus: ours keeps digits and has 4.64M documents; the Game's has 5.03M and letters only. Harness: ours
  is an in-process Python call, theirs a pipe round trip of 3 to 6 us.
- Our own numbers vary 1.6x to 2.7x between sessions (`bench-method.md` 2.8), so every ratio above carries
  at least that uncertainty.

Interpretation: the kernel's median is high and its tail is low. A fixed cost of roughly 0.25 to 0.4 ms
per query (allocate and scan two arrays of N/64 entries, collect every touched block into 16-byte tuples,
heapify, binary-search every term from scratch for every popped block) sits under every query, while the
frontier answers its median query in 110 to 230 us. The same structure gives a hard ceiling on the worst
case, hence the best COUNT OR tail and a top-10 OR p99 equal to Lucene's. [L; the cost breakdown is from
reading `lib.rs`, not from a profile]

### 2.7 Why our Tantivy numbers are five times its public ones

1. **No pruning.** `tantivy-py/src/searcher.rs` (tags 0.24.0, 0.25.0, 0.27.0 and master): `search()`
   creates a `MultiCollector`, adds `Count` if `count=True`, adds the `TopDocs` collector, and searches
   with the multi-collector. `tantivy/src/collector/mod.rs`: the default `Collector::collect_segment`
   calls `weight.for_each` (score every match) or `for_each_no_score`. `multi_collector.rs` does not
   override it (checked on main and at tag 0.27.0). The only callers of `Weight::for_each_pruning` are in
   `collector/sort_key/sort_by_score.rs`, reached through the top-k collector's own `collect_segment`. A
   Tantivy commit message of June 2026 states the same for the `(TopDocs, Count)` tuple. [V]
2. **Seven segments** against one in every Game engine. With pruning, each segment starts its threshold
   from zero. The comment in `bench/engines/tantivy_.py` that a forced single segment searched slower was
   an observation made on the unpruned path, where segment count hardly matters. [V code, L inference]
3. **COUNT through a scoring collector.** `search(q, 1, count=True)` is top-1 plus count: every match is
   scored. The Game calls `query.count(&searcher)`, which uses the bit-set popcount path. [V]
4. Evidence in our logs: top-10 OR and COUNT OR have the same throughput (199.3 and 203.3 QPS) and the
   same tail (p95 23.5 and 24.1 ms). The Game's exhaustive profile for Tantivy 0.26 unions is p50 1.18 ms,
   p90 13.95 ms, p99 21.18 ms; its pruned profile is 0.31 / 1.44 / 7.29 ms. [V]
5. By-product: because that run was exhaustive, Tantivy's 0.963 agreement with exact BM25 cannot come
   from unsafe pruning; it comes from the 256-entry fieldnorm table (plus float ties). That answers open
   question 2 of `bench-method.md` for Tantivy. [L]

### 2.8 What each Game engine actually runs (things an expert reviewer knows)

- **Lucene** (`DoQuery.java`, `BuildIndex.java`) [V]: `BM25Similarity(0.9f, 0.4f)`, not Lucene's defaults;
  query cache off; classic QueryParser with StandardAnalyzer without stopwords; `TOP_k` =
  `TopScoreDocCollectorManager(k, null, k, false)`; `TOP_k_COUNT` = same with an unbounded hit-count
  threshold (no pruning); COUNT = `searcher.count`; runs with `--add-modules jdk.incubator.vector`,
  ParallelGC. Index: all cores, 1 GB buffer, `forceMerge(1)`; the `-bp` variant wraps the merge policy in
  `BPReorderingMergePolicy` and reorders only at the forced merge. Lucene deduplicates repeated query
  terms into boosts (`to be or not to be` becomes four clauses, two with boost 2).
- **Tantivy** (`do_query.rs`, `build_index.rs`) [V]: k1 = 1.2, b = 0.75 are compile-time constants;
  `TopDocs::with_limit(k)` for TOP_k (pruned), the `(TopDocs, Count)` tuple for TOP_k_COUNT (exhaustive),
  `query.count` for COUNT; 4 writer threads then one merge; compiled with `-C target-cpu=native`.
- **PISA 0.8.2** (`tools/build_index.cpp`, `tools/do_query.cpp`) [V]: BP reordering; `block_simdbp`
  codec; block-max data in fixed blocks of 40 postings; **scores are 8-bit quantized BM25 computed at
  index time**, not BM25 at query time; unions use `block_max_wand_query` **primed with the maximum over
  query terms of a stored per-term 10th-best score, for every k**, which over-estimates the threshold for
  TOP_100 and TOP_1000; intersections and the single-term query use exhaustive `ranked_and_query`
  (26.8 ms for `the`); any query that starts with `+` has every `+` stripped and is run as a plain
  conjunction of whatever the term parser finds, so required+optional timings are for a different query,
  and a maintainer observed in PR #89 that negated terms are parsed as non-existent terms, which makes
  those timings too good; phrases are unsupported.
  PISA's own guide lists block-max MaxScore and block-max ranked AND, which this adapter does not use.
- **IResearch** (`details.json`; SereneDB posts) [V that they say so]: block-at-a-time scoring;
  block MaxScore for OR, block WAND for single terms; block maxima stored as the single best
  (tf, norm) pair under the segment's statistics and re-scored with global statistics, which its own
  description calls an approximation, with a precise alternative available; requires a single segment for
  stored impacts; 26.10.3: blocks of 256, block index searched with SIMD instead of a skip list.
- **infino** (`details.json`, README) [V that they say so]: Parquet file with an embedded BM25 index;
  PFOR postings with a skip table; BP at compaction; block-max WAND or block-max MaxScore chosen per
  query; SIMD scoring four terms at a time; lower-bound threshold seeding before the main pass; k1 = 1.2,
  b = 0.75; index preloaded into memory.
- Consequence: the Game's engines do not compute one common ranking (two parameter sets, quantized and
  unquantized norms, one quantized-score engine), and since TOP_k output is never inspected, speed
  bought with an unsafe shortcut is invisible there.

### 2.9 Mechanisms behind the frontier, with their measured value

| Mechanism | Who | Measured effect (source) |
|---|---|---|
| Block-max MAXSCORE, term-at-a-time inside doc-ID windows (outer window from block-max boundaries, inner 4,096-doc window with a bit set and a score array; essential clauses bulk-scored, non-essential applied to survivors after a branch-free score filter) | Lucene 10.3+, turbopuffer, ParadeDB's Tantivy fork, IResearch, infino | Lucene PR 14701: +27.8% OrHighHigh, +23.2% OrStopWords (read by the pruning agent, see `pruning.md` 2.2); Tantivy 0.27 (WAND) 5.2x slower than Lucene 10.5 on turbopuffer's set [V] |
| Score-first conjunction: lead with the rarest clause, bulk-score its block, drop rows that cannot reach the threshold minus the other clauses' block maxima, only then probe the other clauses; doc-first for the first k matches | Lucene 10.3 | about 40% on nightly conjunction tasks (Grand, Aug 2025) [V] |
| Two skip levels with impacts (128 / 4,096, now 256 / 8,192 docs), inlined | Lucene 9.12+ | +33% CountAndHighMed, attributed mostly to simpler skipping [V] |
| 256-doc blocks | Lucene 10.4, IResearch 26.10 | Lucene: OrHighHigh +22.9%, CountOrHighHigh +36.3%, CountAndHighHigh +34.1%, FilteredTerm -10.9%; 512 was faster still on most tasks but rejected for memory and risk [V] |
| Dense blocks as bit sets, ORed/ANDed into windows, popcount for counts | Tantivy (count), Lucene 10.2+, IResearch | counts of dense unions below one instruction per match; `the incredibles` COUNT 34 us [V] |
| Recursive graph bisection | PISA, Lucene `-bp`, infino | Lucene: -22% to -38% latency, -10.6% bytes, 4.2x build [V computed] |
| Threshold available before the main pass | PISA (stored per-term k-th score), infino (seeding from highest-bound blocks; rare term walked alone, common terms probed) | `the incredibles` 60 to 75 us against 330 to 720 us [V numbers] |
| Top-k collection by `nth_element` over a 2k buffer with a SIMD threshold pre-filter instead of a heap | IResearch | vendor description, no isolated number [V that they say so] |
| Batch scoring over columns (tf column, exact norm column, constants), no norm quantization; contiguous-block fast path for norm reads (2.7 ns versus 19 to 26 ns per 128 norms) | IResearch | microbenchmark on a Ryzen 9 9950X [V that they say so] |
| Per-block adaptive encoding (bit-packing, bit set, constant delta, StreamVByte, raw) with SIMD bit-set materialisation | IResearch | 15 to 20 ns per 128-doc block [V that they say so] |
| Query-term deduplication into boosts | Lucene | `to be or not to be`: 4 lists instead of 6 [V] |
| Count rewrites: single term = df; required+optional = count of the required clause | Lucene, IResearch, infino | 8 to 36 us against Tantivy's 51 to 126 us and PISA's 878 us [V] |
| Phrase: skip non-competitive documents in top-k mode | Lucene 10.5 | change-log entry [V] |

NEON caveat for any Apple-silicon comparison: before Lucene 10.5 the vectorized `findNextGEQ` path was
disabled on aarch64 cores with fewer than 8 integer lanes (128-bit NEON); enabling it gave +75% on
Graviton4 in a microbenchmark. Lucene older than 10.5 is handicapped on an M4. [V change log]

### 2.10 Hardware translation

- Same engine, 9800X3D to c3-highcpu-8 vCPU: Tantivy union top-10 792 to 1382 (1.75x), phrase 952 to 1768
  (1.86x), across 0.26 to 0.27 whose union and phrase paths did not change materially. Use 1.75x to 1.9x
  as the desktop-to-cloud-vCPU factor for this workload. [E from V numbers]
- c3-highcpu-8 (Sapphire Rapids, 2.7 GHz) is the same class as the i7i family (Emerald Rapids) used in
  the PlanetScale / ParadeDB benchmark, so set C is the closest public proxy for per-vCPU cost there. [L]
- PISA cannot be measured on the laptop: the existing local build attempt failed because FastPFor is
  compiled with `-msse4.1` and x86 intrinsic headers
  (`/Volumes/ExternalData/repos/_ext/pisa/build/make.log`). That checkout is PISA master, not 0.8.2. The
  Game's own Makefile runs PISA and IResearch inside Docker on macOS, which puts a container stdio proxy
  in the timed path. Both need a Linux x86 host. [V]
- Lucene (JDK 21+), Tantivy and the kernel build natively on the M4. [L]

### 2.11 What the frontier implies at 150M documents (forecast, not measurement)

[E] Using the published exponents (`bench-method.md` 2.7: time grows as N^0.62 to N^0.98; long queries
near the top of that range): 30x more documents costs 8x to 28x. Starting from set C's per-vCPU numbers:
short AOL-style unions 0.31 ms to roughly 2.5 to 9 ms; turbopuffer-style long or stopword-bearing unions
2.2 ms to roughly 45 to 60 ms. Eight vCPUs at 45 to 60 ms per query is 130 to 180 QPS, the same range as
the published exact-scoring disjunction numbers on the 150M Stack Exchange trace (TIN_FULL 85, ParadeDB 65,
TIN with elision 236). The IResearch / infino class would therefore be expected to land at or somewhat
above TIN's exact mode on that workload. To be significantly ahead there, the kernel must be significantly
ahead of that class per core, and at 5M documents it is behind it on short queries. Long, stopword-heavy
queries are the regime where a best-first block design should do relatively best; that is untested.

---

## 3. What "state of the art" means per workload (November 2026)

Per-core, 5M Wikipedia documents, index in memory. Desktop = Zen 5 (sets B and SereneDB's), cloud = set C.

| workload | best published | figure (mean us) | kernel today (M4) |
|---|---|---|---|
| top-10 union, 2 to 3 terms | Lucene 10.4-bp desktop; IResearch 26.10.3 and infino cloud | 242; 314 to 316 | <= 698, p50 490 |
| top-10 union, stopword-only or 20+ terms | infino, IResearch (cloud) | 3.4 to 3.5 ms; 6.2 ms | unmeasured |
| top-10 single stopword | IResearch | 70 to 78 | unmeasured (in the OR set) |
| top-10 intersection | Lucene 10.4-bp desktop; infino cloud | 181; 219 | <= 635, p50 372 |
| top-10 phrase | Lucene 10.4-bp desktop; infino cloud | 584; 780 | unsupported |
| COUNT union | IResearch 26.09 desktop (vendor); infino cloud | 144; 275 | <= 245, p50 241 |
| COUNT intersection | Lucene 10.4-bp desktop; infino cloud | 187; 229 | <= 599, p50 345 |
| COUNT phrase | IResearch | 841 desktop; 1208 cloud | unsupported |
| exhaustive scored union (TOP_100_COUNT) | IResearch | 1063 to 1480 desktop | unmeasured |
| index with positions | Lucene 10.5-bp | 498 B/doc | 704 B/doc without positions |
| build, one thread, with positions | IResearch | 62,500 docs/s (cloud core) | 19,500 docs/s without positions |
| exact document lengths | IResearch; the kernel | | yes |
| top-k results verified against an exhaustive reference | nobody in the Game | | yes (own harness) |

Headline that the evidence supports today: "exact BM25, every result checked against two independent
oracles; ranked OR at about the speed of Tantivy's block-max WAND, with a p99 equal to Lucene 10.4's;
union counts among the fastest published; 2x to 4x behind Lucene 10.4+, IResearch and infino at the
median; no phrase queries yet; index larger than theirs." The speed half of any future headline should be
a per-class table from one box with Lucene-BP, IResearch and infino in it, produced by `make bench`.

---

## 4. Ideas for our kernel

### 4.1 Enter the Game, and rerun the frontier on one box (measurement first)

**Mechanism.** An engine directory `engines/bitbm25-<rev>/` in a fork of the Game: the Tantivy engine's
Makefile with the names changed, `details.json`, and two binaries. The kernel already exposes everything
needed (`Builder`, `Analyzer::whitespace`, `Index::save/open`, `top_k`, `top_k_exhaustive`, `count`,
nested `Query`). Sketch against the API in `/Volumes/ExternalData/repos/bitbm25/src` at 39367f4:

```rust
// src/bin/build_index.rs: corpus lines {"id","text","sort_field"} on stdin, one segment out
use std::io::{self, BufRead};
use bitbm25::{Analyzer, Builder, Params};

fn main() -> io::Result<()> {
    let dir = std::env::args().nth(1).expect("usage: build_index <dir>");
    let env = |k: &str, d: f64| std::env::var(k).ok().and_then(|v| v.parse().ok()).unwrap_or(d);
    let params = Params { k1: env("BM25_K1", 1.2), b: env("BM25_B", 0.75) }; // Lucene's entry uses 0.9 / 0.4
    let mut b = Builder::new(params, Analyzer::whitespace())?; // the corpus is already [a-z ] only
    let mut row = 0u64;
    for line in io::stdin().lock().lines() {
        let line = line?;
        if line.trim().is_empty() { continue; }
        let doc: serde_json::Value = serde_json::from_str(&line)?;
        b.add(row, doc["text"].as_str().unwrap_or(""))?;
        row += 1;
    }
    b.finish().save(format!("{dir}/index.bitbm25"))
}
```

```rust
// src/bin/do_query.rs: "COMMAND\tquery" on stdin, one line out per query
use std::io::{self, BufRead};
use bitbm25::{count, top_k, top_k_exhaustive, Index, Query};

/// The Game's subset of Lucene syntax: word, +word, -word. Quoted phrases need positions.
fn parse(q: &str) -> Option<Query> {
    if q.contains('"') { return None; }
    let term = |w: &str| Query::Term(w.to_string());
    let (mut must, mut should, mut not) = (vec![], vec![], vec![]);
    for c in q.split_ascii_whitespace() {
        match c.as_bytes()[0] {
            b'+' => must.push(term(&c[1..])),
            b'-' => not.push(Query::Not(Box::new(term(&c[1..])))),
            _ => should.push(term(c)),
        }
    }
    if must.is_empty() && not.is_empty() { return Some(Query::Or(should)); }
    // `+a b`: a row must hold a; b only adds score. (a AND (a OR b)) matches like a and scores a and b.
    let mut all = must.clone();
    if !should.is_empty() { must.extend(should); all.push(Query::Or(must)); }
    all.extend(not);
    Some(Query::And(all))
}

fn main() -> io::Result<()> {
    let dir = std::env::args().nth(1).expect("usage: do_query <dir>");
    let idx = Index::open(format!("{dir}/index.bitbm25"))?;
    let none: &[u64] = &[];
    let segs = [(&idx, none)];
    for line in io::stdin().lock().lines() {
        let line = line?;
        let (cmd, q) = line.split_once('\t').expect("COMMAND<TAB>query");
        let k = cmd.split('_').nth(1).and_then(|n| n.parse().ok()).unwrap_or(0);
        let out = match (cmd, parse(q)) {
            ("COUNT", Some(q)) => Some(count(&segs, &q)?),
            ("TOP_10" | "TOP_100" | "TOP_1000", Some(q)) => { top_k(&segs, &q, k)?; Some(1) }
            // one unpruned scored pass plus the count: the strict reading of this command
            ("TOP_10_COUNT" | "TOP_100_COUNT" | "TOP_1000_COUNT", Some(q)) => {
                top_k_exhaustive(&segs, &q, k)?;
                Some(count(&segs, &q)?)
            }
            _ => None,
        };
        match out { Some(n) => println!("{n}"), None => println!("UNSUPPORTED") } // stdout is line-buffered
    }
    Ok(())
}
```

Things the adapter must state in `details.json` and README, because reviewers checked them for others:
single segment, documents in corpus order (no reordering; a reordered variant must be named `-bp`), exact
document lengths, block-max pruning over 64-doc-ID bitmap blocks visited best-first, no positions (phrase
and two-phase queries unsupported), single-threaded build and search, repeated query terms scored once
(Lucene scores them twice; either add per-term multiplicity or document the difference), k1 and b used.
Known weak spots before submitting: required+optional and negated queries go through the kernel's generic
tree path (it accumulates bounds for every positive term, including the optional one), and
required+optional COUNT should be rewritten to the count of the required part (others answer it in about
10 us).

**Expected gain.** Not speed: validity. It replaces a headline that a reviewer can dismantle in one
paragraph (2.7) with per-class numbers anyone can regenerate, and it tells us which of sections 4.3 to 4.6
matters. It also gives the phrase work a public scoreboard, since the kernel only gets an AVERAGE row once
all 962 queries are supported.

**Smallest laptop experiment.** In a Game checkout on the M4, natively: `tantivy-0.27`, `lucene-10.5.0`,
`lucene-10.5.0-bp` (from infino's fork; upstream master has 10.4.0), and the kernel engine;
`COMMANDS="TOP_10 COUNT TOP_100_COUNT"`, `WARMUP_TIME=20`. About 25 minutes of machine time, one engine in
memory at a time (under 3.5 GB each), index builds of 2 to 12 minutes. Apply the gates of
`bench-method.md` section 3 (P-core share, instruction counts) around each engine's run. Report per class:
mean and p50 / p90 / p99 of the per-query minimum, geometric mean, and per-query win counts. Kill
criterion for the current design: if the kernel's union p50 is not within 1.5x of Lucene 10.5's on the
same box, ranked OR is behind vectorized MAXSCORE and 4.3 becomes the first engineering task.

**Extrapolation.** (a) Repeat on corpus prefixes (`head -n` 0.31M, 0.63M, 1.26M, 2.5M, 5.03M lines; the
Game takes `CORPUS` and `QUERIES` from the environment) and fit the exponent of each engine per class: if
the kernel's is near 1.0 and Lucene's near 0.7, the gap grows 30^0.3 = 2.8x by 150M. Nobody has published
a multi-engine N-ladder on this harness. (b) One x86 run on a c7i.2xlarge or c3-highcpu-8 (the instance
types turbopuffer and infino publish on, well under one US dollar per hour) adds PISA, IResearch, infino
and AVX-512, and is the per-vCPU proxy for i7i. (c) For the Stack Exchange replica: export it once as
Game corpus lines (the harness's `normalize` already yields whitespace-separable tokens; drop or keep
digits consistently for every engine) and write the span trace as Game query lines (`w1 w2 ...`,
`+w1 +w2 ...`, `"w1 w2 ..."`), then the same engines run it unchanged.

### 4.2 Repair the baselines in our own harness: drive Game engines through their protocol

**Mechanism.** One Python engine class that starts any Game engine's `serve` binary and speaks the
tab-separated protocol, so every engine in the Game's `engines/` directory (Lucene, Lucene-BP, Tantivy
pruned and single-segment, PISA, IResearch, infino) becomes a baseline for any corpus the harness can
prepare, including the span trace. To keep the oracle check, add one command to each adapter that prints
the top-10 ids (10 lines each; the IResearch author already carries `DOCS` and `HITS` commands in his
fork). Laziest first step: only Tantivy, by copying the Game's `do_query.rs` and adding that command.

**Expected gain.** Tantivy top-10 OR from 199 QPS to roughly 1,000 to 1,300 on the M4 and COUNT OR from
203 to roughly 1,000 or more [E from 2.3 and 2.6], i.e. the published ratios shrink from 7.2x and 20x to
about 1.1x to 1.4x and 4x. An exactness column for Lucene, IResearch and PISA comes for free.

**Smallest experiment.** Build the Tantivy binary, merge to one segment, run the existing 302 queries.
Confirm in one run that top-10 OR and COUNT OR stop having equal throughput.

**Extrapolation.** None needed; this is a correction. The bridge is what makes the 150M comparison
possible later without writing a Java or C++ adapter per engine.

### 4.3 Remove the fixed per-query cost: essential-term-led evaluation in doc-ID windows

**Mechanism.** What Lucene, turbopuffer, ParadeDB, IResearch and infino converged on, mapped onto bitmap
blocks: a threshold known before the pass (4.4) splits terms into essential and non-essential; only
essential terms' block entries are walked; accumulation happens in windows of 4,096 rows (64 blocks: 64
bound floats and 64 masks, L1-resident) instead of two arrays of N/64 entries; a second-level bound per
term per window (the analogue of Lucene's 8,192-doc skip level) lets a whole window be skipped without
touching its entries; non-essential terms are probed only for rows that survive a score filter, and a
probe is a block lookup plus one bit test. `pruning.md` section 1 item 4 proposes the same direction from
the literature; the contribution here is the target it has to hit.

**Expected gain.** Median top-10 OR from 490 us to 150 to 200 us (the frontier's medians are 134 to 229
on comparable hardware), mean from about 700 to about 300 [E]. At 150M documents the present design
allocates and scans roughly 28 MB per OR query before scoring anything; the windowed design's scratch is
constant.

**Smallest experiment.** (1) Confirm the diagnosis without writing the feature: time a one-term rare
query and a two-term rare-rare query; if both sit near 0.25 to 0.4 ms the floor is the linear phase.
Regress per-query latency of the 302 OR queries on (blocks in the segment, block entries walked, blocks
touched, blocks popped); the first three coefficients are the floor. (2) Run the existing lab prototype
(`topk_v2`, mentioned in `pruning.md` 2.5) on the Game's 301 union queries and compare per token-count
class with section 2.3.

**Extrapolation.** Entries walked by essential terms scale like essential postings (N^0.6 to N^0.9);
the removed terms scaled exactly like N. Validate on the prefix ladder of 4.1.

### 4.4 A threshold before the pass, and rare-term-led probing (also for AND)

**Mechanism.** Two cheap, rank-safe sources of an initial threshold on an immutable segment: (a) per term
whose list is long, the k-th best score for k in {10, 100, 1000} stored at build time (what PISA's adapter
stores, done correctly per k); (b) infino's seeding: score the few highest-bound blocks of each term
first. Best-first block order already gives (b) for a single term; the point is to have the threshold
before deciding which lists to read at all. With a threshold, a union of a rare and a dense term walks
only the rare term's blocks and probes the dense term by direct block index. The same idea applied to
conjunctions is Lucene's score-first evaluation: score the rarest term's rows in a block, drop rows below
threshold minus the other terms' block bounds, and only then AND with the other bitmaps; process in row
order with a running threshold instead of collecting and heapifying all co-occurring blocks, and keep
cursors instead of binary-searching each term from the start for every block.

**Expected gain.** Rare+dense unions from an estimated 0.4 to 0.5 ms to under 0.1 ms (published: 60 to 150
us for engines with a primed threshold, 330 to 720 us without). Top-10 AND median from 372 us toward the
frontier's 110 to 170 us [E]. Under deletes the stored k-th scores become over-estimates and must be
discounted or disabled, see the exactness checklist in `pruning.md`.

**Smallest experiment.** Offline, for the 302 texts: compute per-term 10th-best scores with the existing
exhaustive path, take the maximum over each query's terms as the starting threshold, and count block
entries that belong to terms whose summed bounds fall below it (these need not be walked) and blocks
popped. No engine change is needed to know the ceiling of the gain.

**Extrapolation.** Stored thresholds grow more valuable with N (the k-th best score of a term rises as its
list grows), so the fraction of non-essential work should rise from 5M to 150M; the prefix ladder shows
the trend.

### 4.5 Put exactness on neutral ground: a verified-results command for the Game

**Mechanism.** A command (for example `TOP_10_IDS`) that prints the ids and scores of the top 10, plus a
small checker that compares each engine with exhaustive BM25 under that engine's own k1 and b. Propose it
upstream after running it in a fork. This turns "exact" from a claim in our README into a column in the
one benchmark the field reads, and it would expose today's unsafe shortcuts (2.8).

**Expected gain.** The only axis on which the kernel can be first today. Expected agreement with exact
BM25: kernel 1.000; IResearch near 1.000 in a single segment; Lucene and Tantivy near 0.96 because of
quantized lengths; PISA lower (8-bit scores) and wrong at k = 100 and 1000. [E] IResearch matching us
would also be worth knowing before we advertise exactness as a differentiator.

**Smallest experiment.** Patch the Tantivy and Lucene adapters (about 10 lines each), run the 301 union
queries, feed the ids to our existing oracle with digits removed from the corpus.

**Extrapolation.** Exactness is independent of N for single-segment engines. For multi-segment engines
that store one (tf, norm) pair per block under segment statistics, pruning safety is not guaranteed once
global statistics differ; a multi-segment variant of the test would show whether that ever bites.

### 4.6 Micro-architecture borrowed from IResearch and Lucene

**Mechanism.** (a) Score a block's rows as a batch from columns (tf bytes, exact lengths) and filter
against the threshold with SIMD before anything reaches the collector; (b) collect with a 2k buffer and
`select_nth_unstable` instead of a binary heap push per row; (c) deduplicate repeated query terms into
weights; (d) count rewrites: required+optional count equals the count of the required part, single-term
count equals df (already present); (e) a contiguous-rows fast path for length reads.

**Expected gain.** 10% to 30% on queries that score many rows (stopword unions, exhaustive mode) [E];
(d) is roughly 30x on the 40 required+optional COUNT queries (10 us against a tree-path evaluation).

**Smallest experiment.** A sampling profile of the three heaviest union queries of section 2.4 to see what
share the heap, `seek` and `score` take; implement (d) in five lines and time the 40 queries.

**Extrapolation.** Per-row constants; they carry to any N and matter most on AVX-512 hosts, where the
competition already vectorizes.

---

## 5. What a hostile expert reviewer says about the current claims

1. The Tantivy you beat was running without block-max WAND, across seven segments, through a Python
   binding; your 7x compares pruned against exhaustive. (2.7)
2. Your COUNT baseline scores every document; Tantivy's count path does not. Real ratio about 4x at the
   mean and below 1x at the median.
3. Lucene 10.4 was 2.5x faster than Tantivy on unions on the public page for half a year, IResearch and
   infino are faster again, and none of them is in your table.
4. IResearch also keeps exact document lengths, so exactness is not yours alone; and nobody has verified
   your rankings but you.
5. Best-first block-max pruning over docID-aligned blocks is Dimopoulos et al. 2013 plus Mallia et al.
   2024; the engines you omit moved to MAXSCORE in windows because a dense per-query pass does not scale.
6. Your index is larger without positions than everyone else's with them, you cannot run a third of the
   benchmark, and your build is three times slower than a single-threaded C++ build that writes positions.
7. M4, NEON, 4.64M documents, one shared laptop: where is the x86 box and the scale curve?
8. Every vendor in this benchmark (SeekStorm 7.2x, infino 2.2x, SereneDB 2x, turbopuffer) publishes a
   fork in which it wins; why is yours different? Answer available only after 4.1 and 4.5.

---

## 6. Open questions

1. Same-box numbers for the kernel against Lucene 10.5 / 10.5-bp, Tantivy 0.27 pruned, IResearch 26.10,
   infino and PISA: everything in 2.6 is cross-machine.
2. Is the kernel's median really the linear phase (4.3 step 1), and how much of the AND gap is the
   per-block binary searches?
3. Does best-first block pruning win on long and stopword-heavy queries (turbopuffer's set, the Stack
   Exchange spans), where Tantivy collapses and Lucene needs 6 to 34 ms? This decides whether the design
   has a regime of its own.
4. N-exponents per engine on one harness between 0.3M and 5M documents, and whether they predict a single
   larger run.
5. Which machine produced result set A; does anyone have a published Game run on Apple silicon or
   Graviton to anchor NEON expectations? (Tantivy's own union benchmark was run on an M4 Max.)
6. Why does our ParadeDB-hosted Wikipedia export yield 4,640,493 documents when the Game's corpus has
   5,032,104, and should the harness switch to the Game's corpus so counts can be compared directly?
7. Which k1 and b should the entry use (Lucene's adapter 0.9 / 0.4, Tantivy and infino 1.2 / 0.75), and
   should repeated query terms be weighted as Lucene does?
8. Will the maintainers take an engine that cannot run phrase queries (PISA is the precedent), and is it
   wiser to wait for positions so the first public appearance has an AVERAGE row? Publishing a fork or a
   pull request is the user's decision.
9. Is IResearch's default block-max (one stored pair, segment statistics) ever rank-unsafe across
   segments in practice?
10. How do Lucene 10.5+ and IResearch behave with deletes and several segments, which the Game never
    exercises and a Postgres host always has?

---

## 7. Sources

Primary, read for this note:

- Search Benchmark, the Game: https://github.com/quickwit-oss/search-benchmark-game (README.md,
  CONTRIBUTE.md, RUNNING.md, Makefile, src/client.py, corpus_transform.py, queries.txt, results.json at
  master and at commit f4149454e8de6d97a0b5c1b4253db1a6e2c82622; engines/tantivy-0.25, lucene-10.4.0,
  lucene-10.4.0-bp, lucene-10.3.0 (at f414945), pisa-0.8.2, iresearch-26.03.1, infino-0.11.29-bp; pull
  requests 63, 82, 85, 89, 92, 95, 99 and their comment threads; commit history)
- Published page: https://tantivy-search.github.io/bench/
- infino fork: https://github.com/infino-ai/search-benchmark-game (README.md, REPRODUCE.md,
  results-full.json and results.json of 2026-11-15, queries-tpuf.txt, src/corpora.py, engine details);
  pages https://infino-ai.github.io/search-benchmark-game/tpuf/ and
  https://infino.ai/benchmarks/search-benchmark-game/
- Adrien Grand: https://jpountz.github.io/2025/05/12/analysis-of-Search-Benchmark-the-Game.html ;
  https://jpountz.github.io/2025/04/12/why-is-Tantivy-faster-than-Lucene.html ;
  https://jpountz.github.io/2025/08/28/compiled-vs-vectorized-search-engine-edition.html ;
  https://jpountz.github.io/2025/10/11/vectorized-evaluation-of-disjunctive-queries.html
- Lucene: https://github.com/apache/lucene/pull/15160 (block size 256, with benchmark tables);
  https://lucene.apache.org/core/corenews.html (10.4.0 of 2026-02-25, 10.5.0 of 2026-06-25);
  https://lucene.apache.org/core/10_6_0/changes/Changes.html (10.5.0, 10.5.1, 10.5.2, 10.6.0 entries)
- SereneDB / IResearch: https://serenedb.com/blog/search-benchmark-game-overview ;
  https://serenedb.com/blog/search-optimization-1 (top-k collection) ;
  https://serenedb.com/blog/search-optimization-2 (block scoring, exact norms) ;
  https://serenedb.com/blog/norm-gathering ; https://serenedb.com/blog/search-optimization-5 (adaptive
  postings) ; https://serenedb.com/blog/state-of-serene-2026-09 ;
  https://serenedb.com/blog/state-of-serene-2026-10 ; https://playground.serenedb.com/search-benchmark-game ;
  https://serenedb.com/docs/benchmarks/search-benchmark-game ; https://github.com/serenedb/serenedb/issues/364
- Tantivy: https://github.com/quickwit-oss/tantivy (CHANGELOG.md; src/collector/mod.rs,
  multi_collector.rs at main and tag 0.27.0, sort_key_top_collector.rs, sort_key/sort_by_score.rs,
  src/query/bm25.rs, src/fieldnorm/code.rs); pull request 2863; commit a9733ba
- tantivy-py: https://github.com/quickwit-oss/tantivy-py (src/searcher.rs at tags 0.24.0, 0.25.0, 0.27.0
  and master; Cargo.toml)
- turbopuffer: https://turbopuffer.com/blog/fts-v2-maxscore ; https://turbopuffer.com/blog/fts-v2 ;
  https://github.com/turbopuffer/search-benchmark-game
- PISA: https://pisa-engine.github.io/pisa/book/guide/algorithms.html ; https://github.com/pisa-engine/pisa ;
  local checkout and failed build log at `/Volumes/ExternalData/repos/_ext/pisa/build/make.log`
- SeekStorm fork: https://github.com/SeekStorm/search-benchmark-game ; https://github.com/seekstorm/seekstorm
- Local: `bench/engines/tantivy_.py`, `bench/engines/bitbm25_.py`, `bench/corpus.py`, `bench/queries.py`,
  `bench/run.py`, `lab/export.py` (this worktree); `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`,
  `query.rs`, `analyzer.rs` at 39367f4; `/Volumes/ExternalData/repos/open-search-bench/data/pw-*.log` and
  `results/2026111[69]-*-paradedb-wikipedia.jsonl`;
  `/Volumes/ExternalData/repos/_ext/paradedb-benchmarker-cfg/wikipedia/k6/queries.json`;
  installed `tantivy-0.27.0.dist-info`

Secondary, tagged [L] where used:

- Geekbench 6 single-core figures for Apple M4 and Ryzen 7 9800X3D:
  https://www.cpu-monkey.com/en/compare_cpu-apple_m4-vs-amd_ryzen_7_9800x3d ;
  https://www.topcpu.net/en/cpu-c/amd-ryzen-7-9800x3d-vs-apple-m4-10-cores ;
  https://benchmarkextreme.com/benchmarks/geekbench-6/
- `research/notes/bench-method.md`, `pruning.md`, `compression.md`, `tin.md` in this worktree (sibling
  agents), for scaling exponents, the kernel's cost structure, Tantivy's file-size breakdown and the
  150M-document competitor numbers.
