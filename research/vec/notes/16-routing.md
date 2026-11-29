# 16 — How many lists, and how to find the right ones cheaply

Routing scout's note for the second hill (`research/vec/SCOUT2.md`), 2026-11-27/28. The session was
cut once by a machine restart; everything below was re-measured after it through `lab/vec/job.py`.

- Code: `lab/vec/ideas/r_lib.py` (builders, routers), `lab/vec/ideas/r_route.py` (the idea, configured
  by `R_CFG`), `lab/vec/scratch/r/` (harness and one script per experiment; `log.txt` there holds
  every harness line quoted here; `scored.sh` lists the scored runs).
- Partitions are cached in `data/vec/cohere-1m/r_cache/` (not in git).
- Markers: **[M]** measured here; **[V]** read in the source this session (often only the passages
  a search returned, not the whole paper); **[U]** not verified; **[D]** derived here.

Two readings of every experiment. **Scorer**: number of lists fitted on the even queries, cost read
on the odd ones, exactly as `hill2.py` (these are the logged, official numbers). **All**: smallest
number of lists that reaches the target on all 1,000 queries, cost on all 1,000. The scorer's
reading moves by up to +-10% between equivalent partitions, because the 500 test queries land
anywhere from 0.972 to 0.983 for a "0.98" fitted on the other 500 and the cost curve is steep
there. Variants are compared on "all"; the kept ones are then scored. Cost is always the scorer's
`rank_cost + rows + 2 x lists`.

## 0. Summary

1. **Go to tens of thousands of lists and route with a small graph over int8 centroids.** Scored,
   64,000 lists (16 rows per list): **19,410 at 0.98** (baseline 106,981: 5.5x less), **7,749 at
   0.95** (57,880: 7.5x), **36,086 at 0.99** (147,994: 4.1x). 32,000 lists: 27,945 / 9,478 /
   48,348; 16,000 lists: 28,094 / 10,247 / 48,667. One copy of every row. The only query-time
   knob is the graph's `ef` = lists returned, set per target like `nprobe`. Idea: `r_best`.
2. **Recall-at-rows scales as a power law with a healthy exponent**: lists probed at fixed recall
   grow as `L^b` with b = 0.24 / 0.33 / 0.47 / 0.56 at 0.90 / 0.95 / 0.98 / 0.99 (flat k-means,
   1,000 to 16,000 lists), so rows scanned fall as `L^-0.5` at 0.98. No saturation up to 64,000
   lists (the last doubling still cut rows by 32%); on the 100k set the law holds down to about
   15 rows per list and then gets *better*.
3. **The partition is nowhere near what its coordinates allow.** Ranked by distance on the 128
   leading coordinates alone, 98% of true neighbours are among the nearest **58 rows** of the
   million (86 for 0.99). 16,000 lists scan 25,900 rows to find them. Everything scanned beyond
   those 58 is cell-boundary loss, not information loss.
4. **Under the scorer's prices the optimum is not an IVF.** Total cost keeps falling to 2-4 rows
   per list (measured on 100k rows), where two thirds of it is graph routing: the SPANN regime
   (centroids = 16% of points). What stops the descent in practice is the real price of a probe
   and of a graph hop, which the scorer sets at 2 rows and 0.75 rows.
5. Negative, all measured: a tree over centroids (must open a third to a half of its supers); a
   coordinate-prefix cascade (works, but costs more than the graph at 16,000+); returning every
   centroid a graph walk touched; any routing score other than plain squared distance (inner
   product, radius- or spread-corrected, size-aware, 256- or 768-coordinate centroids); balanced
   lists; float re-ranking of int8 centroids.

## 1. Results

### 1.1 List-count sweep: rows scanned with exact, uncharged routing ("all" reading) [M]

Flat = the baseline's k-means (128 leading coordinates, 10 iterations, up to 128 rows sampled per
list; from 8,000 lists up that is every row). hk = two-level k-means (sqrt(L) supers, then each
super's rows into its share of the lists), every row then assigned to its nearest of all centroids;
"+r" = r full Lloyd rounds afterwards. IF = `L * sum(n_i^2) / n^2`.

| Partition | IF | 0.90 | 0.95 | 0.98 | 0.99 | lists at 0.98 | build |
|---|---|---|---|---|---|---|---|
| flat 1,000 (baseline) | 1.23 | 24,396 | 52,577 | 102,746 | 149,301 | 91 | 5 s |
| flat 2,000 | 1.27 | 17,349 | 36,395 | 75,906 | 117,036 | 131 | 19 s |
| flat 4,000 | 1.27 | 10,658 | 25,732 | 62,299 | 97,158 | 207 | 40 s |
| flat 8,000 | 1.26 | 6,394 | 15,342 | 40,690 | 72,286 | 265 | 76 s |
| flat 16,000 | 1.30 | 3,378 | 9,256 | 25,858 | 46,828 | 329 | 193 s |
| hk 32,000 +6 | 1.36 | 2,389 | 6,770 | 19,636 | 35,265 | 510 | 287 s |
| hk 64,000 +6 | 1.53 | 1,526 | 4,366 | 13,359 | 24,519 | 613 | 431 s |
| *builder check:* hk 4,001 | 1.20 | 13,474 | 30,078 | 59,477 | 98,173 | 221 | 8 s |
| hk 4,001 +1 | 1.18 | 12,149 | 28,591 | 62,111 | 96,109 | 230 | 14 s |
| hk 7,998 | 1.19 | 9,407 | 21,428 | 50,827 | 82,758 | 376 | 9 s |
| hk 7,998 +1 | 1.18 | 8,527 | 19,855 | 46,175 | 75,159 | 338 | 14 s |
| hk 7,998 +3 | 1.17 | 7,688 | 18,678 | 43,800 | 71,489 | 315 | 32 s |
| hk 7,998 +6 | 1.17 | 7,136 | 17,794 | 42,158 | 69,111 | 297 | 48 s |
| hk 16,000 | 1.27 | 5,912 | 14,556 | 36,109 | 65,586 | 515 | 19 s |
| hk 64,000 (no rounds) | 1.58 | 2,553 | 6,784 | 19,289 | 31,237 | 878 | 53 s |

- Rows at 0.98 fall 0.74x, 0.82x, 0.65x, 0.64x, 0.76x, 0.68x per doubling from 1,000 to 64,000
  lists (the 16,000 to 32,000 step changes builder, so it understates). Lists probed grow more
  slowly at the fine end (510 to 613 for the last doubling: a local b of 0.27).
- **The exponent** [M, least squares on the five flat points]: lists probed `P(L) = P0 (L/1000)^b`
  with **b = 0.24 (0.90), 0.33 (0.95), 0.47 (0.98), 0.56 (0.99)**; P0 = 21, 46, 91, 133. Rows
  scanned are `IF * P * n / L` (probed lists are IF times fatter than average, see 1.6), so at 0.98
  rows fall as `L^-0.50`. The note-07 table assumed b between 0.3 and 0.7; b grows with the target,
  as the Faiss paper's time exponents do.
- A two-level k-means alone is a worse partition than flat k-means at the same list count: +25%
  rows at 0.98 and +47% at 0.90 with 8,000 lists. Lloyd rounds over all rows close most of it
  (+4% after six). The hierarchy is a way to *start* k-means, not a replacement for it (Elastic
  reports the same: hierarchical alone slightly worse, with a fix-up slightly better [V]).
- Build inside the limits: flat k-means is ten n x L passes (193 s at 16,000 on this laptop);
  hk +6 is seven (287 s at 32,000; 53 s + 378 s at 64,000, in two jobs). Flat k-means at 32,000 and
  anything at 128,000 would not fit a 10-minute job with full n x L passes and were skipped; the
  100k set (1.4) stands in for the finer end.

### 1.2 The floor set by the coordinates [M] (`floor.py`)

Rank every row by squared distance on the m leading coordinates only; the rows needed so that the
given share of true top-10 neighbours is inside the cut (one cut for all queries):

| m | 0.90 | 0.95 | 0.98 | 0.99 |
|---|---|---|---|---|
| 16 | 13,787 | 28,392 | 63,407 | 93,680 |
| 32 | 1,683 | 4,144 | 10,191 | 16,325 |
| 64 | 115 | 269 | 737 | 1,338 |
| 96 | 37 | 72 | 152 | 245 |
| 128 | 21 | 33 | 58 | 86 |

This is what "one row per list, free routing" would scan: the limit of the sweep. The 128
coordinates the lists are built on are a nearly exact proxy for the 768-d order; the lists waste a
factor of 300-400 against it. It also says how many coordinates a router or a partition needs:
96-128 lose nothing, 64 are usable, 32 cost 100x and 16 are useless (which is why a prefix screen
below 32 coordinates fails in 1.3, and why data-independent hashes or one-dimensional fences cannot
route here).

### 1.3 Routers at 16,000 lists, "all" reading, total cost [M] (`route.py`, `walk.py`)

Exact routing would cost 26,516 at 0.98 and 48,036 at 0.99 if it were free.

| Router | compares | rank cost | 0.95 | 0.98 | 0.99 |
|---|---|---|---|---|---|
| every centroid, float32 | 16,000 f32 | 48,000 | 57,486 | 74,516 | 96,036 |
| every centroid, int8 | 16,000 i8 | 12,000 | 21,483 | 38,595 | 60,800 |
| screen: all on 32 int8 coords, best 1,812 on 128 | 16,000/4 + 1,812 | 4,359 | 14,003 | 31,296 | 61,273 |
| screen: all on 32, best 3,020 on 128 | | 5,265 | 14,749 | 31,856 | 57,275 |
| screen: all on 16, best 3,020 on 128 | | 3,765 | 14,214 | 37,515 | 125,978 |
| screen: all on 8, best 7,248 on 32, best 1,812 on 128 | | 3,468 | 13,271 | 32,268 | 66,730 |
| tree: 252 float supers, open 88, their centroids int8 | 252 f32 + 6,096 i8 | 5,328 | 14,897 | 32,187 | 58,293 |
| tree: 126 supers, open 63 | 126 f32 + 8,278 i8 | 6,587 | 16,152 | 33,374 | 59,926 |
| tree: 252 supers, open 50 | 252 f32 + 3,551 i8 | 3,419 | 13,868 | 38,365 | 126,291 |
| tree, each centroid filed under 2 supers, open 50 of 252 | 7,345 i8 | 6,265 | 16,151 | 35,739 | 65,910 |
| graph: HNSW M=16 over int8 centroids, ef 394 | 2,949 i8 | 2,212 | 11,861 | 29,962 | unreached |
| graph: HNSW M=16, ef 724 | 4,525 i8 | 3,394 | 12,963 | 30,321 | 55,440 |
| graph: HNSW M=32, ef 724 | 5,152 i8 | 3,864 | 13,349 | 30,466 | 52,696 |
| **graph: HNSW M=32, ef set per target (154 / 368 / 682)** | | 1,324 / 2,450 / 3,717 | **11,716** | **29,312** | **52,554** |

- int8 centroids order the lists as well as float32 ones (330 lists against 329 at 0.98). The float
  re-rank of note 07's step 1 buys nothing (measured at 4,000 lists before the restart).
- A tree must open 35-50% of its supers to hold 0.98-0.99 (Quake and Chroma report the same
  need for generous upper-level probing [V]), so it saves half the comparisons at best. Filing each
  centroid under two supers costs more than it returns.
- The coordinate screen works because the coordinates are PCA-ordered, but needs 32 of them at
  this granularity (16 were enough at 4,000 lists), so its cost still grows with L.
- The graph costs about 7.5 (M=16) to 8.5 (M=32) comparisons per list returned, independent of L,
  and with `ef` 10-30% above the probes needed it returns the exact order. M=32 is the safer
  setting: M=16 degrades at 32,000 lists.
- **Routing accuracy is worth more than routing cost.** A wrongly ranked list costs its 30-60 rows;
  a comparison costs 0.75. Test: a best-first walk on the same graph that returns *every* centroid
  it compared, not only its beam (so lists beyond the beam are free). At 32,000 lists, beam 400:
  rank cost 2,961 against HNSW's 3,959, but rows 22,593 against 20,141: total 26,727 against
  25,146. Rejected.

### 1.4 The sweep with the best router (graph, M=32, ef per target), "all" reading, total [M] (`best.py`)

| Lists | rows / list | 0.90 | 0.95 | 0.98 | 0.99 | rank cost at 0.98 | every int8 centroid, 0.98 |
|---|---|---|---|---|---|---|---|
| 1,000 | 1,000 | 25,819 | 51,918 | 103,410 | 146,767 | 462 | 104,802 |
| 2,000 | 500 | 17,815 | 37,565 | 77,464 | 117,911 | 665 | 78,230 |
| 4,000 | 250 | 11,516 | 26,537 | 65,077 | 98,449 | 1,146 | 67,171 |
| 8,000 | 125 | 7,678 | 16,520 | 42,910 | 76,352 | 2,119 | 46,771 |
| 16,000 | 62 | 4,806 | 11,716 | 29,312 | 52,554 | 2,450 | 38,595 |
| 32,000 (hk+6) | 31 | 3,986 | 9,920 | 25,312 | 43,591 | 4,247 | 44,890 |
| 64,000 (hk+6) | 16 | 3,256 | 7,762 | 19,515 | 36,075 | 4,986 | 62,513 |

With exhaustive int8 ranking the optimum is 16,000 lists (38,595); the graph moves it out past
64,000 and halves it.

The same sweep on the 100k set, where 2 rows per list is affordable (flat k-means, graph M=32):

| Lists | rows / list | lists at 0.98 | rows at 0.98 (exact) | rank cost | total 0.90 | 0.95 | 0.98 | 0.99 |
|---|---|---|---|---|---|---|---|---|
| 316 | 316 | 58 | 19,566 | 182 | 6,691 | 11,770 | 19,863 | 26,935 |
| 1,000 | 100 | 133 | 15,005 | 504 | 4,619 | 8,392 | 15,785 | 21,123 |
| 3,000 | 33 | 222 | 10,275 | 1,103 | 3,437 | 6,447 | 11,973 | 16,778 |
| 6,000 | 17 | 301 | 8,287 | 1,728 | 2,898 | 5,696 | 10,627 | 15,367 |
| 12,500 | 8 | 390 | 6,178 | 2,691 | 2,808 | 5,074 | 9,851 | 14,092 |
| 25,000 | 4 | 393 | 3,632 | 3,481 | 2,487 | 4,440 | 8,182 | 12,652 |
| 50,000 | 2 | 304 | 1,494 | 5,022 | 2,234 | 3,832 | 7,948 | 12,816 |

- Lists probed rise as `L^0.45` down to about 15 rows per list, level off near 400, then fall as
  lists turn into single rows (towards the floor of 1.2). So the power law is the pessimistic end.
- The total keeps falling to the finest granularity (-34% from 33 to 2 rows per list at 0.98), but
  it changes nature: at 2 rows per list 63% of the cost is graph comparisons. SPANN's "centroids =
  16% of points, more does not help" [V] is this curve's knee (6 rows per list).
- Sensitivity [D from the tables]: the scorer charges a probe 2 rows and a graph comparison 0.75. A
  graph comparison is a random read; a probe of a 16-row list is a jump into a page. At 0.98, with
  the comparison at 1.5 and the probe at 10 rows the totals become 34,400 (16,000 lists), 33,700
  (32,000) and 29,400 (64,000): finer still wins, by less. With the probe at 25 rows (one cache-cold
  page per list) they are 39,400 / 41,500 / 38,500: level. So **64,000 lists is the best measured
  point at the scorer's prices and no worse than 16,000 even with a probe at 25 rows**; 16,000 lists
  (62 rows, about one 8 kB page of 144-byte rows per list) is the conservative choice at a 1.5x
  higher cost. Going below 16 rows per list is a bet on unit costs that only the engine can settle.

### 1.5 The routing score [M] (`score.py`, 16,000 lists, routing free, rows at 0.95 / 0.98 / 0.99)

| Score | 0.95 | 0.98 | 0.99 |
|---|---|---|---|
| squared distance on the 128 coordinates (reference) | 9,256 | 25,858 | 46,828 |
| inner product with the centroid | 24,672 | 62,771 | 107,127 |
| inner product / centroid norm | 10,738 | 32,141 | 63,374 |
| d^2 - 0.25 x (list's mean squared radius) | 11,196 | 30,626 | 56,664 |
| d^2 - 0.5 x radius^2 | 14,291 | 38,114 | 65,795 |
| d^2 minus / plus a list-size term | 30,822+ | 74,069+ | 123,406+ |
| d - 0.5 x (list's spread along the query-centroid direction) | 9,437 | 26,423 | 49,417 |
| d - 1.0 x spread | 9,771 | 26,750 | 50,771 |
| best 1,208 lists re-ranked on 256-coordinate centroids | 8,908 | 25,425 | 46,749 |
| best 1,208 re-ranked on 768-coordinate centroids | 8,983 | 25,843 | 47,912 |

Nothing beats plain squared distance. The data are centred (row norms about 0.55), so inner
product is the wrong score. Optimistic corrections (note 07 section 3.3, Optimist) lose: with
k-means cells in 128 dimensions the spread barely varies between lists (radius^2 0.109 +- 0.023)
and adds noise. Centroids on more coordinates do not help the order at all, because the lists were
formed on the first 128 and their means carry no signal on the rest; if clustering on more
coordinates helps (the partition scout's question), the gain has to come from the assignment.

### 1.6 Balance [M] (`balance.py`, 16,000 lists, routing free)

| Variant | IF | rows 0.95 | 0.98 | 0.99 | lists at 0.98 |
|---|---|---|---|---|---|
| as built | 1.30 | 9,256 | 25,858 | 46,828 | 329 |
| size-penalised assignment among the 8 nearest lists, penalty 0.1 | 1.20 | 9,314 | 25,568 | 48,335 | 349 |
| penalty 0.25 | 1.13 | 9,108 | 26,582 | 48,929 | 382 |
| penalty 0.5 | 1.10 | 10,333 | 27,377 | 47,624 | 397 |
| penalty 0.25, routed with the same penalty | 1.13 | 11,423 | 33,876 | 68,576 | 558 |
| split lists over 2x the mean, dissolve those under 1/8 (16,405 lists) | 1.20 | 8,741 | 25,338 | 44,951 | 354 |

Probed lists are fatter than average by exactly the imbalance factor (153 rows per probed list
against a mean of 125 at 8,000 lists, IF 1.26): queries fall where the data is. Balancing removes
that, and the same amount comes back as more probes. Within +-3%: lists need not be the same size.
(The split/dissolve row gains 2% with 2.5% more lists: the sweep's own exponent.) Tiny lists exist
(minimum size 1) but cost nothing measurable.

### 1.7 Scored runs (`hill2.py`, scorer's reading; logged in `research/vec/results/log.tsv`)

All `r_route`, copies 1.0. `ef` is the graph's search width = lists returned.

| # | Lists | Router | rank cost | 0.90 | 0.95 | 0.98 | 0.99 | Verdict |
|---|---|---|---|---|---|---|---|---|
| - | 1,000 | every float centroid (`a_baseline`) | 3,000 | 28,555 | 57,880 | 106,981 | 147,994 | baseline |
| 1 | 2,000 | every float centroid | 6,000 | 23,437 | 43,740 | 81,630 | 121,228 | sweep |
| 2 | 4,000 | every float centroid | 12,000 | 22,124 | 38,221 | 74,696 | 103,663 | sweep |
| 3 | 8,000 | every float centroid | 24,000 | 29,856 | 38,171 | 62,866 | 91,895 | sweep: float optimum |
| 4 | 16,000 | every float centroid | 48,000 | 51,048 | 55,875 | 71,785 | 91,749 | routing now dominates |
| 5 | 16,000 | every int8 centroid | 12,000 | 14,967 | 19,714 | 35,631 | 55,755 | keep int8, drop exhaustive |
| 6 | 16,000 | screen 32 coords, best 1,812 | 4,359 | 7,326 | 12,071 | 27,797 | 47,272 | works; test recall 0.975 / 0.985 |
| 7 | 16,000 | tree 252 supers, open 88 | 5,328 | 8,379 | 13,207 | 31,605 | 54,237 | discard |
| 8 | 16,000 | graph M=32, ef 682 | 3,717 | 6,684 | 11,431 | 28,623 | 48,667 | keep |
| 9 | 16,000 | graph M=32, ef 368 | 2,450 | 5,500 | 10,247 | 28,094 | unreached | keep (0.98 setting) |
| 10 | 16,000 | graph M=32, ef 154 | 1,324 | 4,541 | 10,416 | unreached | unreached | 0.95 setting |
| 11 | 32,000 | every int8 centroid | 23,997 | 26,425 | 30,748 | 46,043 | 66,136 | exhaustive is over |
| 12 | 32,000 | graph M=32, ef 1,208 | 6,385 | 8,812 | 13,136 | 28,393 | **48,348** | keep |
| 13 | 32,000 | graph M=32, ef 675 | 4,247 | 6,675 | 10,999 | 27,945 | unreached | keep (0.98 setting) |
| 14 | 32,000 | graph M=32, ef 285 | 2,271 | 4,741 | 9,478 | unreached | unreached | 0.95 setting |
| 15 | 8,000 | graph M=32, ef 535 | 2,446 | 8,303 | 16,785 | 40,405 | 71,451 | too coarse |
| 16 | 64,000 | graph M=32, ef 1,268 | 7,957 | 9,544 | 12,507 | 22,579 | **36,086** | **best at 0.99** (`r_best`) |
| 17 | 64,000 | graph M=32, ef 676 | 4,986 | 6,572 | 9,537 | **19,410** | unreached | **best at 0.98** |
| 18 | 64,000 | graph M=32, ef 258 | 2,399 | 4,158 | **7,749** | unreached | unreached | **best at 0.95** |

Partitions: flat k-means up to 16,000 lists; two-level k-means + 6 Lloyd rounds at 32,000 and
64,000. The scorer's reading puts 16,000 and 32,000 lists level at 0.98 and 0.99 because the test
half happens to land at 0.983 / 0.994 on the 32,000 partition (it pays for recall it was not asked
for); on all 1,000 queries 32,000 lists are 14-17% cheaper (1.4).

What the best scores are made of (64,000 lists):

| Target | ef | graph comparisons (int8) | rank cost | lists | rows | 2 x lists | total |
|---|---|---|---|---|---|---|---|
| 0.95 | 258 | 3,199 | 2,399 | 220 | 4,910 | 440 | 7,749 |
| 0.98 | 676 | 6,648 | 4,986 | 605 | 13,214 | 1,210 | 19,410 |
| 0.99 | 1,268 | 10,609 | 7,957 | 1,194 | 25,741 | 2,388 | 36,086 |

A quarter of the cost is now routing, and rows are still two thirds: a second copy of a row
(spilling) or a better objective still has most of the bill to work on.

### 1.8 Size, build, inserts

- Size: one copy of each row. Centroid table 128 bytes per list as int8 (2 / 4 / 8 MB at 16,000 /
  32,000 / 64,000 lists), graph up to 64 links x 4 bytes per list (4 / 8 / 16 MB as allocated; 17
  links are used on average, so a third of that packed). Against the 144 MB int8 level that is
  4% / 8% / 17%.
- Build: k-means dominates (3 / 5 / 7 minutes here at 16,000 / 32,000 / 64,000 lists, on 128
  coordinates, full n x L passes); the graph over the centroids builds in 1-3 s.
- Insert: route the new row with the same graph, append it to the nearest list. When a list
  outgrows its page, split it with 2-means, replace its centroid by the two new ones and link the
  new one into the graph (an HNSW insert); a list that shrinks under a floor is dissolved into its
  neighbours (SPFresh's split/merge [V]). Nothing is rebuilt; Lloyd rounds can run in the background.

## 2. For the other scouts

- **Spilling.** Build on 16,000-64,000 lists with graph routing (`r_best`, or `R_CFG` with
  `lists=16000,per=64` for a 3-minute build), not on 1,000. Judge spilling at that granularity:
  there a probe costs 16-60 rows + 2 + about 6 for routing, and lists probed (not list size) is
  what a second copy reduces. The floor (58 rows at 0.98 on 128 coordinates)
  says all remaining cost is boundary loss, which is spilling's target. One data point from my
  field: filing each *centroid* under two supers of a tree did not pay.
- **Partition objective.** Flat k-means beats two-level k-means by 25% at equal lists unless Lloyd
  rounds follow; balance is worth nothing (+-3%); the routing score should stay plain squared
  distance, and richer centroids (256, 768 coordinates) do not reorder lists better. The floor
  table (1.2) gives the price of clustering on fewer coordinates. A partition that cuts lists
  probed would also cut routing cost, since the graph is charged per list returned.

## 3. Techniques considered

Partition indexes that went fine-grained
- Faiss guidance: 4-16 sqrt(N) lists below 1M, `IVF65536_HNSW32` for 1M-10M; optimum K/sqrt(N)
  about 15-20 (note 07 [V]). Transfers: yes; our optimum is 16-32 sqrt(N).
- IVF with an HNSW coarse quantiser: Baranchuk, Babenko, Malkov, "Revisiting the inverted indices
  for billion-scale ANN", ECCV 2018 [V]: 2^20-2^22 centroids for 1B rows, HNSW with 32 links finds
  the nearest centroids "with almost perfect accuracy"; index quality "does not saturate even with
  several million centroids"; an earlier kd-tree over a large codebook failed on routing accuracy.
  Transfers: yes, it is the winner here (1.3).
- Same paper, grouping and pruning: sub-centroids inside a list as convex combinations of the
  centroid and its neighbours, half of the sub-regions skipped. Transfers: not on this hill
  (skipping part of a list without proof); it is what a finer list count does anyway.
- Inverted multi-index and GNO-IMI: product of two codebooks, K^2 cells. Per the same paper it
  loses to one large codebook on deep descriptors, saturates at K = 2^14 and pays random accesses
  [V]. Transfers: no; PCA-ordered coordinates do not split into two comparable halves.
- SPANN (NeurIPS 2021) [V]: centroids = 16% of points, tree + relative-neighbourhood graph over
  them (SPTAG), a real row as each list's representative so navigation work is candidate work.
  Transfers: its optimum is the knee of our 100k curve (1.4); the representative-row trick is the
  L -> n limit of the sweep.
- SPFresh (SOSP 2023) [V]: split/merge with local reassignment. Transfers: as the insert rule.
- Chroma's hierarchical SPANN (2025-26 engineering post) [V]: centroid tree of about 100 children,
  4-bit centroid codes for routing; "we lose the most accuracy when traversing the tree"; beams of
  thousands at depth. Transfers: confirms the tree result; quantised centroids confirmed lossless.
- Quake (OSDI 2025) [V]: two levels, the upper one probed to a 0.99 recall target or end-to-end
  recall drops (0.91 to 0.84 at 0.80); cost model `sum(access x scan(size))`. Transfers: confirms
  that an upper level must be opened generously (ours: 35-50%).
- ScaNN [V, builder source]: `num_leaves` about sqrt(n); int8 centroids (`quantize_centroids`); an
  optional `upper_tree` over the leaves with int8 / bfloat16 / float32 scoring. Transfers: int8
  yes; its sqrt(n) rule is too coarse for a 5 ns row.
- Elastic DiskBBQ and "K-means for building vector indices" (Veasey, 2025) [V]: hierarchical
  k-means with a neighbourhood fix-up (18x faster, recall -0.6% without the fix-up, +1.3% with);
  target 384 rows per list beats 512 by 6-12% in comparisons including the centroid scan; at most
  two centroid layers. Their two points give b about 0.5-0.6 [D]. Transfers: the builder, measured.
- PDX two-level IVF (Kuffo, 2025) [V]: k-means over the centroids plus dimension pruning while
  scanning them, 8-bit. Transfers: it is our tree plus screen; each measured, the graph beats both.
- SuperKMeans (2026) [V]: assignment on the first 12.5% of rotated coordinates, then pruning
  discards 97% of centroids. Transfers: as a way to make the n x L build passes cheap at 64,000+
  lists (not tried); the same idea as the screen.
- InSituANN (2026) [V]: at 1B, 0.5-1M lists best, 2-4M worse because of routing: the same optimum
  shape with a different router price.
- Couchbase: nvec/100 lists below 200k rows, 4 sqrt(n) above [V]. Fu et al., "Optimizing the number
  of clusters...", TKDE 2024: analytical model and local adjustment of the count [U beyond abstract].
- turbopuffer, VectorChord two-level lists, MicroNN: note 04.

Tree-structured quantisation (coding theory) and vocabulary trees (vision)
- Tree-structured VQ (Buzo, Gray; Gersho and Gray): tree search is suboptimal against full search
  [V]; multipath search (M-algorithm) and a (1+eps) adaptive path rule recover near full-search
  quality (EUSIPCO 2000; Chang et al. 1992: 4 paths, +2.5 dB) [V abstracts]. Transfers: this is the
  tree router with `open` paths; the (1+eps) rule is SPANN's ratio rule, already measured as useless.
- Multistage / residual VQ with M-candidate search: a code, not a router. Not applicable.
- Vocabulary tree (Nister and Stewenius 2006), greedy N-best paths (Schindler 2007), FLANN's
  priority-search k-means tree (Muja and Lowe 2014) [V]; Philbin et al. 2007: a flat vocabulary
  with approximate assignment beats a vocabulary tree; Faiss FAQ: "the most accurate way ... is to
  compute distances to all leaf centroids", sweet spot two levels [V]. Transfers: reproduced.
- Partial distance search (VQ encoders), ADSampling, BSA, PDX [V]: stop a distance after a prefix
  of coordinates. Transfers: the screen / cascade (1.3).
- Cascade classifiers and coarse-to-fine search: cheap test on everything, dear test on survivors.
  Transfers: the 8 -> 32 -> 128 cascade; a third stage did not beat two.

Cluster-based retrieval and selective search (IR)
- Cluster-based retrieval with small clusters (Can et al. 2004: 8-128 documents per cluster, 10%
  of clusters searched) [V via Kim et al.]. Same regime as SPANN, thirty years earlier.
- Selective search, resource ranking [V]: CORI (a shard as one big document), ReDDE and Rank-S
  (search a small central sample; sampled documents vote for their shards, votes decayed by rank),
  Taily (per-shard score distribution, expected number of top documents in the tail), learning to
  rank resources (Dai, Kim, Callan 2017). Hendriksen et al. (CLEF 2025): for high recall the simple
  rankers with a fixed cut-off win, and an oracle order needs under 10% of the resources.
  Transfers: sample-based ranking is "several representatives per list" (also Gottesbuern et al.
  2024, k-means-tree routing over representatives: 28% to 81% top-shard recall on graph-partitioned
  shards [V]); for k-means cells that is a finer list count, which the sweep covers. Taily's tail
  estimate is the spread-corrected score: measured, loses (1.5).

Routing as learning or hashing
- Learned linear router (Vecchiato et al. 2024), LIRA (2025: learned probing model plus
  redundancy), CwA, NeuRoute (2026), Optimist (Bruch et al. 2024) [V passages]. Not tried: needs a
  query log, and gains on 768-d normalised text were 1-2 points. The untrained corrections lost.
- Cross-polytope and other data-independent hashes as a centroid prefilter (FALCONN; hash routing
  in Gottesbuern et al., where the k-means tree had "a sizeable advantage") [V]. Transfers: no;
  PCA is the best linear prefilter and even its first 16 coordinates are useless here (1.2).
- B-tree-like fences on one projected coordinate (iDistance and relatives). No: same table.

## 4. Not done, and what I would try next

Not done: k-means trained on more than 128 coordinates, and more iterations or samples for flat
k-means (seed 6). The only evidence on iterations is the Lloyd series in 1.1 (rounds 3 to 6 still
cut rows by 4%, so ten sampled iterations are probably not converged), and on coordinates the floor
in 1.2 and the centroid re-rank in 1.5. Flat k-means at 32,000+ lists and any build at 128,000 did
not fit a 10-minute job. The 4,000-list router table from before the restart was not re-run.

1. A builder that reaches 125,000-250,000 lists inside the limits (assign among the nearest supers
   only, or with the centroid graph, so a pass is n x sqrt(L)) and the 1M sweep down to 4-8 rows
   per list, to check the 100k curve at scale.
2. The two unit prices in the engine: an int8 centroid comparison reached through a graph link, and
   a probe of a 30-60-row list. They decide between 16,000 and 100,000+ lists (1.4).
3. Layout that makes probes cheap: lists stored in the order of a super-level so that the lists a
   query probes sit on neighbouring pages.
4. A learned per-list offset fitted on rows used as pseudo-queries (one scalar per list, no
   change to the comparison).
