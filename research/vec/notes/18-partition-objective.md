# 18 — What the partition should optimise

Partition-objective scout's note for the second hill (`research/vec/SCOUT2.md`), 2026-11-27/28.
Written incrementally; the session was cut once by a machine restart. Everything below was measured
after it, through `lab/vec/job.py`, at the granularity note 16 settled on: **about 62 rows per list**
(16,129 lists at 1M; 1,612 lists on the 100k set, the lab, where a variant costs seconds).

- Code: `lab/vec/ideas/q_common.py` (the objective, 30 lines), the ideas `q_q2l.py` and `q_spill.py`,
  `lab/vec/scratch/q/` (harness `qlab.py` on top of the routing scout's `rlab.py`, one script per
  experiment, `log.txt` with every harness line quoted here, `scored.sh` with the scored runs).
  Caches in `data/vec/cohere-1m/q_cache/` (not in git); the k-means partitions at 16,129 and 1,612
  lists were built with the routing scout's `partition()` and sit in its `r_cache` directories.
  Libraries added to `.venv` (wheels): `pymetis`, `kaminpar`.
- Markers: **[M]** measured here; **[V]** read in the source this session (the passages a search
  returned, not whole papers); **[U]** not verified; **[D]** derived here.
- Readings as in note 16. **Rows**: rows scanned with every int8 centroid ranked and routing free,
  smallest number of lists that reaches the target on all 1,000 queries. **Total**: with the graph
  router (HNSW over int8 centroids, ef tuned per target), the scorer's `rank + rows + 2 x lists`,
  on all queries. **Scorer**: `hill2.py`, lists fitted on the even queries, cost on the odd ones
  (the logged numbers; +-10% between equivalent partitions, as note 16 found).
- **Oracle**: the lists that hold a query's true top 10, fullest first, the same number of lists for
  every query: what a perfect router would scan on that partition.
- "Wants": row r *wants* row x when x is among r's 10 nearest rows. Rows stand in for queries
  throughout (the 500 train queries are far too few to place a million rows; queries and rows have
  the same distribution here: median squared distance to the 10th neighbour on the 128 coordinates
  0.159 against 0.157, the one figure in this note measured before the restart and not re-run).

## 0. Summary

1. **The objective was wrong, and the right one is three Lloyd rounds away from k-means.** k-means
   minimises the distance from a row to its list's centroid. A query pays for the distance from
   *itself* to the centroid of the list that holds its neighbour. With rows as queries that is
   `sum_x w(x) |m(x) - c(list of x)|^2`, where `m(x)` is the mean of x and the rows that want it
   and `w(x)` one plus their number: weighted k-means on `m`, raw queries routed to the resulting
   centroids exactly as before (`q_common.q2l`). At 1M, 16,129 lists, one copy, same router:

   | | 0.95 | 0.98 | 0.99 |
   |---|---|---|---|
   | k-means, rows | 9,031 | 25,327 | 46,932 |
   | query-to-list, rows | 5,533 (-39%) | 18,580 (-27%) | 39,978 (-15%) |
   | k-means, scored (M=64 / note 16's M=32 run) | 10,497 / 10,247 | 30,938 / 28,094 | 48,250 / 48,667 |
   | **query-to-list, scored** (`q_q2l`) | **6,361** | **20,907** | **40,398** |
   | k-means + a quarter more rows (note 17), scored | 7,686 | 18,004 | 32,611 |
   | **query-to-list + a quarter more rows**, scored (`q_spill`) | **5,956** | **14,112** | **26,451** |

   Nothing is added to the index and nothing changes at query time. The build adds a row graph
   (the index queried with its own rows), one scatter-add and three passes: about 3 minutes on top
   of k-means' 3. An insert is unchanged (nearest centroid); with 20% of rows inserted that way
   after the build, three quarters of the gain remains.
2. **How much of the rows scanned is the objective's fault: 39% at 0.95, 27% at 0.98, 15% at
   0.99; the rest is the router's.** On the k-means partition a query's ten neighbours sit
   in 4.5 lists and a perfect router would scan 402 rows for 0.98; centroid routing scans 25,327.
   No single-assignment objective changes that ratio much, because what ranks a list badly is the
   *direction* of the row's residual relative to the query (correlation -0.70), and one list has
   one residual. A second copy attacks exactly that (note 17) and the two gains multiply.
3. **Neighbour-preserving partitions are the wrong target at this granularity.** A balanced graph
   partition of the exact 10-NN graph (METIS) cuts 54% of neighbour edges where k-means cuts 65%,
   leaves the fan-out of real queries where it was (6.0 lists), and needs 49% *more* rows under
   centroid routing. Majority-vote moves ("put the row where most of its neighbours are") give
   +-0 with a size cap and -2% to +66% without. Fan-out is not what the query pays.
4. Also measured: which rows stand for the queries matters completely (the rows that *want* x:
   -25 to -31%; the rows x wants: +9 to +45%, they are hubs and drag lists onto themselves); rank
   losses and a cross-entropy-trained linear router add nothing stable over the closed form;
   following the found rows' neighbour links to other lists gives a further -12% and then runs
   dry, because a query's neighbours are not each other's neighbours.

Limits: one dataset (Cohere, 768-d), 1,000 queries drawn like the rows. The objective leans on that
last fact; for queries unlike the rows, the wanting side has to come from a query log (section 6).
The 100k lab overstated the gain at 0.99 (-29% there, -15% at 1M), so lab-only rows are directions,
not sizes.

## 1. Headroom: the partition is not what is wrong, the route to it is [M]

100k set, 1,612 lists of 62 rows (`h0_headroom.py`, `h1_assign.py`); 1M in the last two rows (`m2_q2l.py`).

| Partition | 10-NN edges cut | lists a query's top 10 span | oracle rows 0.95 / 0.98 / 0.99 | rows, centroid routing 0.95 / 0.98 / 0.99 | lists at 0.98 |
|---|---|---|---|---|---|
| k-means (note 16) | 0.65 | 5.99 | 501 / 535 / 554 | 6,724 / 12,802 / 19,375 | 170 |
| METIS, exact 10-NN graph, parts 59-63 | 0.54 | 6.01 | 359 / 370 / 370 | 9,884 / 19,094 / 27,755 | 309 |
| METIS, parts 41-80 | 0.52 | 5.85 | 350 / 384 / 384 | 8,483 / 17,093 / 25,758 | 282 |
| query-to-list (section 2) | 0.60 (k-means 0.67 on the same 768-d graph) | 5.64 | 413 / 440 / 453 | 4,373 / 8,880 / 13,763 | 124 |
| 1M: k-means, 16,129 lists | 0.48 | 4.47 | 349 / 402 / 402 | 9,031 / 25,327 / 46,932 | 325 |
| 1M: query-to-list | 0.41 | 4.00 | 294 / 313 / 326 | 5,533 / 18,580 / 39,978 | 245 |

- **A query's ten neighbours sit in six lists under k-means (4.5 at 1M), and a perfect router would
  scan 535 rows for 0.98 (402 at 1M). Centroid routing scans 12,802 (25,327): 24 and 63 times
  more.** The partition already keeps neighbours together well enough; the loss is that the router
  ranks one or two of those lists 100th to 300th. Fan-out is not the cost; *the rank of the
  worst-ranked list* is.
- **Both halves of the graph-partition idea fail at 62 rows per list.** (1) The parts are barely
  more neighbour-preserving: 54% of 10-NN edges cut against 65%, and for real queries (whose
  neighbours are 768-d neighbours) the fan-out does not move (6.0). In 128 dimensions a 10-NN graph
  has no 62-row communities to find: a row's neighbours are not each other's neighbours. Its only
  gain is balance (perfect-router rows 370 against 535). (2) The parts are not compact, so their
  means describe them badly: 309 lists for 0.98 against 170, +49% rows. Graph partitioning earns
  its published gains at 16-256 parts of thousands of rows each (Neural LSH: up to 2.2x on GloVe,
  1.03-1.18x on SIFT; Gottesbueren et al.: 40 shards) [V]; not here. The repair "several
  representatives per part" is a finer list count under another name (note 16, 1.4); it was not run.
- What a badly ranked (query q, neighbour x in the list with centroid c) pair looks like [M]: the
  rank correlates with cos(q - x, c - x) at -0.70 (Spearman), with |q - x|^2 at +0.36, and with
  |x - c|^2, the row's in-degree and the list's size at under 0.1. The query sits on the far side
  of the row from the row's centroid. This is SOAR's observation (note 07, 2.1): it is why a
  second copy on the other side works (note 17) and why no single list can serve both sides.
- The ceiling for any rule that picks one list per (query, row): if each row sat in the best of
  its 2 / 4 / 8 / 16 nearest lists *for each query*, the lists needed at 0.98 would be 94 / 50 /
  24 / 12 instead of 169. A single assignment has to pick one list for all the queries that want
  the row; section 2 is the best single pick found.

## 2. The objective that pays: the query's distance to the list, not the row's [M]

`q_common.py`. `m(x) = (x + sum of the rows that want x) / w(x)`, `w(x) = 1 + their number`.
Lloyd's on `sum_x w(x) |m(x) - c|^2` from the k-means centroids: assign x to the centroid nearest to
`m(x)`; set each centroid to the weighted mean of its `m`. Queries are routed raw. The derivation
[D]: the expected squared distance from a query to the centroid of the list holding its neighbour x
is `E|q - x|^2 + |x - c|^2 + 2 E[q - x].(x - c)`; k-means drops the last term, which is zero only
when the queries that want x surround it evenly. They do not: `m(x) - x` is where they lean.

### 2.1 The lab: which ingredient does what (100k, 1,612 lists, rows 0.90 / 0.95 / 0.98 / 0.99)

| Variant (`h1_assign.py`, `h2_demand.py`, `h4_q2l.py`) | IF | 0.90 | 0.95 | 0.98 | 0.99 |
|---|---|---|---|---|---|
| k-means | 1.34 | 3,498 | 6,724 | 12,802 | 19,375 |
| *control:* 3 more plain Lloyd rounds | 1.33 | 3,411 | 6,638 | 12,711 | 19,426 |
| assign to the centroid nearest `m(x)`, centroids untouched (prefix 10-NN graph, as the next four rows) | 1.32 | 2,929 | 5,966 | 11,528 | 16,980 |
| k-means' lists, centroids moved to the weighted mean of `m` | 1.34 | 3,162 | 6,017 | 11,760 | 17,128 |
| both (= round 1) | 1.32 | 2,711 | 5,338 | 10,007 | 15,270 |
| 3 rounds, wanting rows from the prefix 10-NN graph | 1.29 | 2,516 | 5,028 | 9,551 | 14,455 |
| 10 rounds | 1.29 | 2,461 | 4,779 | 9,894 | 15,123 |
| 3 rounds, prefix 5-NN / 20-NN | | 2,733 / 2,497 | 5,381 / 4,709 | 10,532 / 9,197 | 15,257 / 14,203 |
| **3 rounds, 768-d 10-NN graph** | 1.30 | **2,297** | **4,373** | **8,880** | **13,763** |
| same, the row itself weighted 4 / 0.25 | | 2,277 / 2,423 | 4,333 / 4,614 | 8,664 / 9,073 | 13,026 / 14,337 |
| smoothing without the weights | 1.32 | 2,547 | 4,928 | 9,817 | 14,849 |
| weights without the smoothing (raw rows, weighted k-means) | 1.32 | 3,271 | 6,065 | 11,802 | 17,804 |
| *wrong side:* mean of the rows x wants, weight 0.5 / 1.0 | 1.57 / 2.47 | 3,918 / 5,518 | 7,507 / 10,229 | 13,926 / 18,551 | 20,790 / 25,999 |
| mean of both sides | 1.74 | 3,634 | 7,250 | 13,837 | 21,003 |
| two hops (mean of neighbours' means) | 2.92 | 5,526 | 10,175 | 17,863 | 25,535 |
| k-means on unweighted smoothed rows, both sides, 5 rounds | 1.47 | 3,303 | 6,083 | 11,880 | 18,761 |

- **-34% / -35% / -31% / -29%** on the lab with the 768-d graph; graph-router totals 2,722 / 5,020 /
  9,882 / 14,914 against 3,955 / 7,426 / 13,925 / 20,749.
- The control settles what it is not: more Lloyd rounds of the old objective change nothing.
- Half the gain is where the row goes, half where the centroid stands, and they add. Three rounds
  are enough; ten drift at high recall.
- **The side matters completely.** The rows that *want* x are the queries that will ask for it.
  The rows x wants are hubs (popular rows): averaging towards them pulls every list towards the
  same few places, imbalance goes from 1.3 to 2.5-2.9 and cost up by 9-45%. Mean shift, kNN
  smoothing and spectral-style diffusion all average over the wrong side or both.
- The graph should be the true one (768-d order among 40 prefix candidates) rather than the
  128-coordinate one: another 7%. 10 wanting neighbours beat 5; 20 are marginally better again.
- The row's own weight is a recall dial: 4 is better at 0.98-0.99, 1 at 0.90-0.95.
- 25% of rows end up in a list that is not their nearest centroid's.

### 2.2 What did not add to it (lab, same reading)

| Variant | 0.90 | 0.95 | 0.98 | 0.99 | Verdict |
|---|---|---|---|---|---|
| rank loss over the wanting rows, `sum log(1 + rank)` among 32 candidate lists | 3,104 | 6,094 | 11,755 | 17,284 | worse than the squared distance (2,929 / 5,966 / 11,528 / 16,980 for the same step) |
| same, `rank >= 40` / `rank >= 150` | 3,358 / 3,361 | 6,219 / 6,235 | 11,662 / 11,366 | 16,613 / 16,927 | same |
| rank loss over the rows x wants | 5,447 | 9,970 | 18,827 | 26,554 | wrong side again (IF 2.47) |
| centroids trained as a router by cross-entropy on the final lists (softmax of -80 d^2, rows as queries), epoch 1 / 2 / 3 | 2,051 / 2,102 / 2,042 | 3,964 / 4,143 / 4,179 | 8,710 / 8,638 / 8,872 | 12,980 / 14,110 / 14,773 | -10% at 0.90-0.95, nothing stable at 0.98+; not kept |
| majority vote: move a row to the list with most of its 10 neighbours, 3 sweeps, margin 1 / 2 / 3, centroids recomputed | 4,540 / 3,621 / 3,454 | 7,756 / 6,586 / 6,543 | 15,264 / 13,318 / 12,522 | 22,458 / 20,724 / 20,159 | IF 3.15 / 2.03 / 1.54: lists collapse onto hubs |
| same with k-means' centroids kept | 6,320 / 4,452 / 3,814 | 11,396 / 8,656 / 7,269 | 21,228 / 16,473 / 14,362 | 28,961 / 24,520 / 21,157 | worse: the centroid no longer describes the list |
| vote with a list capped at 1.3x the mean, margin 1 / 2 | 3,497 / 3,413 | 6,646 / 6,516 | 13,196 / 12,795 | 19,026 / 19,513 | +-0; edges cut 0.62 / 0.63 from 0.65 |

The vote is the "cheap middle ground" of the brief and of Starling's block shuffling (BNF): it
optimises edges kept, and edges kept is not the cost. Its capped form moves so few rows that
nothing happens; its free form destroys balance and routability together.

### 2.3 At 1M, 16,129 lists (`m2_q2l.py`, `m5_route.py`, `scored.sh`)

| | IF | rows 0.90 / 0.95 / 0.98 / 0.99 | lists at 0.98 | total, M=32 graph | total, M=64 graph |
|---|---|---|---|---|---|
| k-means (flat, 10 iterations) | 1.30 | 3,267 / 9,031 / 25,327 / 46,932 | 325 | 4,544 / 11,653 / 29,341 / 53,502 | - / 11,459 / 28,945 / 52,342 |
| query-to-list, row weight 1 | 1.27 | 1,988 / 5,533 / 18,580 / 39,978 | 245 | 3,647 / 9,084 / 23,319 / 46,180 | 3,622 / 7,391 / 21,612 / 45,040 |
| query-to-list, row weight 4 | 1.27 | 2,092 / 5,687 / 17,496 / 37,162 | 227 | | 3,521 / 7,715 / 21,251 / 42,672 |

- Rows -39% / -39% / -27% / -15%; totals (both on the M=64 graph) -35% / -25% / -14% at 0.95 /
  0.98 / 0.99. The gain shrinks with the target, as on no other lever of this hill: the last
  percent of neighbours are the ones on the far side of their row (section 1), which a first list
  cannot serve.
- **The centroid graph needs M=64 on these centroids.** They are means of smoothed rows, raw
  queries sit further outside them, and an M=32 graph strands a few queries in the wrong region;
  at 0.95, where the recall curve is flat, that costs 33% more rows than the exact order (10% for
  k-means). M=64 or efConstruction 600 removes it. The int8 grid is not the cause (no query
  coordinate is clipped; float, int8 and wider grids agree within 2%).
- Scored (`hill2.py`; all one copy; `ef` per target):

| # | Idea | graph | 0.95 (ef) | 0.98 (ef) | 0.99 (ef) |
|---|---|---|---|---|---|
| - | k-means 16,000, note 16 | M=32 | 10,247 (154) | 28,094 (368) | 48,667 (682) |
| 4-6 | k-means 16,129 (`r_route`) | M=32 | 10,610 (185) | 32,505 (525) | 49,037 (1,227) |
| 10-12 | k-means 16,129 | M=64 | 10,497 (151) | 30,938 (362) | 48,250 (677) |
| 1-3 | `q_q2l` | M=32 | 7,463 (150) | 20,866 (400) | 40,180 (700) |
| 7-9 | **`q_q2l`** | M=64 | **6,361** (152) | **20,907** (280) | **40,398** (704) |

  (Test-half recall at the fitted setting: 0.935-0.940, 0.975-0.979, 0.985-0.987 for `q_q2l`;
  0.941-0.943, 0.979-0.981, 0.987-0.988 for k-means. The test half lands 0.2-0.5 points lower on
  the new partition, so the scored gap flatters it a little at 0.95; and the 0.98 k-means runs
  differ by 10% between two graphs for the same reason. The fair comparison is the table above,
  on all queries: rows -39% / -27% / -15%.)

### 2.4 With a second copy (note 17's rule) [M] (`h6_spill.py`, `m4_spill.py`)

The second list by SOAR's loss, computed against the residual to the row's *first* list (the
query-to-list one, which is not the nearest for a quarter of the rows); copies for the rows whose
loss is lowest relative to the first list's own.

| 1M, 16,129 lists, M=64 graph | copies | rows 0.95 / 0.98 / 0.99 | total 0.95 / 0.98 / 0.99 | scored 0.95 / 0.98 / 0.99 |
|---|---|---|---|---|
| k-means (note 17, 16,000 lists, M=32) | 1.00 | 9,253 / 25,935 / 47,721 | 11,690 / 29,312 / 52,574 | 10,247 / 28,094 / 48,667 |
| k-means + SOAR (note 17) | 1.25 | 6,222 / 15,765 / 28,057 | 8,093 / 18,574 / 31,193 | 7,686 / 18,004 / 32,611 |
| query-to-list | 1.00 | 5,533 / 18,580 / 39,978 | 7,391 / 21,612 / 45,040 | 6,361 / 20,907 / 40,398 |
| query-to-list + SOAR | 1.10 | 4,674 / 12,474 / 23,096 | 6,309 / 15,781 / 29,859 | |
| **query-to-list + SOAR** (`q_spill`) | 1.25 | 4,398 / 11,294 / 21,873 | 6,304 / 13,885 / 26,308 | **5,956 / 14,112 / 26,451** |
| query-to-list + copy placed for the wanting rows | 1.10 | 4,240 / 14,039 / 30,505 | 6,165 / 17,038 / 35,527 | |
| query-to-list + copy placed for the wanting rows | 1.25 | 3,687 / 11,935 / 25,673 | 6,026 / 14,694 / 30,429 | |

- **The two stack**: -22% / -25% / -16% (totals) on top of note 17's k-means + SOAR at the same
  budget. At 0.95-0.98 one copy of the query-to-list partition costs about what k-means
  costs with a tenth more rows (7,391 / 21,612 against note 17's 8,635 / 20,016); at 0.99 it does not (45,040 against 36,421).
- The same objective asked of the second copy ("the list that best serves the wanting rows the
  first list serves worst", copies for the rows with the largest total gain) wins at 0.90-0.95
  (-16% rows at 0.95) and loses at 0.98-0.99 (+6%, +17%). The wanting rows describe the typical
  query; SOAR's orthogonality rule covers the query nobody resembles, and that query is the 0.99.
  On the lab the two were level at 0.98 (7,170 against 7,388).

### 2.5 Build, size, inserts

- Size: nothing added. One copy of each row; the row graph is a build-time work file (40 MB for
  10 neighbours). An M=64 centroid graph allocates 8 MB at 16,129 lists (4 MB for M=32).
- Build at 1M, on top of note 16's k-means (193 s): 40 prefix neighbours of every row from an IVF
  over the k-means lists themselves, 128 lists probed (about 100 s; finds 97% of the exact prefix
  10-NN); re-ranked on 384 coordinates (27 s); the scatter-add (12 s); three Lloyd rounds and the
  final assignment, four n x L passes (66 s). About 205 s, single machine, numpy and faiss.
- **Insert: the row goes to the centroid nearest to itself, as before.** [M, `h5_insert.py`, lab]

| Rows inserted after the build | rows 0.90 / 0.95 / 0.98 / 0.99 | against k-means built the same way |
|---|---|---|
| none (all rows in the build) | 2,297 / 4,373 / 8,880 / 13,763 | -34% / -35% / -31% / -29% |
| 20%, nearest centroid of the row | 2,517 / 4,936 / 9,703 / 14,299 | -34% / -29% / -24% / -25% |
| 20%, nearest centroid of mean(row, old rows that want it) | 2,521 / 5,018 / 9,786 / 15,058 | no better: only 2.8 old rows want a new row |
| 20%, majority list of its 10 nearest rows | 2,801 / 5,338 / 10,333 / 15,600 | worse |
| 50%, nearest centroid of the row | 2,935 / 5,418 / 11,190 / 17,933 | -23% / -24% / -11% / -11% |

  The centroids carry the part of the gain that survives; the part that came from placing rows by
  their wanting rows is lost for the inserted rows, because a new row's wanting rows are mostly
  not there yet. So: insert by nearest centroid, and re-place rows in the background (a
  maintenance pass recomputes `m` for the rows of a list from the index's own answers and moves
  those whose nearest centroid changed; it is the same Lloyd round, one list at a time).

## 3. Link routing: finding the far-side list through the rows already found [M] (`links.py`, `h3_links.py`, lab)

Since a perfect router needs 24 times fewer rows, a different router was tried, once. Every row
stores the list numbers of its 10 nearest rows (20 bytes). A query opens 2 lists in centroid order;
after that the next list is the unopened one that its best 10 rows so far point to most; when none
is pointed to, the next list in centroid order.

| Partition | router | rows 0.90 / 0.95 / 0.98 | lists at 0.98 |
|---|---|---|---|
| k-means | centroid order | 3,498 / 6,724 / 12,802 | 170 |
| k-means | + links (768-d 10-NN) | 3,044 / 4,789 / 8,192 | 104 |
| k-means | + links, the best 20 rows vote | 3,222 / 5,551 / 8,434 | 104 |
| k-means | + links, the best 5 rows vote | 2,766 / 4,475 / 8,730 | 113 |
| k-means | + links to the lists of 5 neighbours | 2,760 / 4,546 / 8,802 | 114 |
| k-means | + links from the prefix 20-NN graph | 3,275 / 5,630 / 8,509 | 106 |
| query-to-list | centroid order | 2,297 / 4,373 / 8,880 | 124 |
| query-to-list | + links | 2,842 / 4,429 / 7,829 | 107 |
| METIS (balanced) | + links | 3,721 / 6,128 / unreached in 150 lists | |

- -36% at 0.98 on k-means, but only -12% on the query-to-list partition, and worse at 0.90.
  About 23 link records are read per query; of the 104 lists opened at 0.98, **92 still come from
  the centroid order**. The links run dry after a dozen lists: the ten best rows point to lists
  already opened.
- Why [D from section 1's numbers]: a query's neighbours lie at squared distance about 0.19 from
  it in independent directions, so about 0.38 from each other, while a row's 10th neighbour is at
  0.20. The missing neighbour is not among the found neighbours' neighbours. A graph index gets
  there in several hops through rows that are *not* results; here a hop costs a 62-row list.
- It does not rescue the graph partition either: METIS parts with links are worse than k-means
  without. Not pursued to 1M: it adds 14% to the index for less than the objective gives for free.
  (Priced at 2 rows per link record read, the 23 reads are 46 rows: negligible either way.)

## 4. Off the fixed granularity: 64,000 lists (built, not read) (`m2_q2l.py L=64000`, `m6_spill64.py`)

The same three rounds from note 16's 64,000-list partition (two-level k-means + 6 Lloyd rounds)
were built: 221 s, 10-NN edges cut 0.537 from 0.609; cached as
`q_cache/cohere-1m_q2l_63999_full_s1_r3.npz`. **Its cost is not measured.** The reading was killed
once at the launcher's 2.5 GB limit (cause not established; the script still held the rows), and the lighter job
(`m6_spill64.py`, which also adds note 17's second copies) was not started by the launcher: the
system disk stayed under 8 GB free. To finish: `job.py lab/vec/scratch/q/m6_spill64.py`, then
`Q_PART=cohere-1m_q2l_63999_full_s1_r3 R_CFG=lists=64000,build=hk,fix=6,router=graph,M=64,width=... hill2.py q_q2l`
(and `q_spill` with `Q_SPILL=cohere-1m_q2l64_soar_1.25`). What to expect [D]: at 16 rows per list
a list is about the size of a row's neighbourhood, so the smoothing is relatively coarser; the
edge-cut gain is the same 7 points as at 16,129 lists.

## 5. Techniques considered

Graph and hypergraph partitioning
- **Neural LSH** (Dong, Indyk, Razenshteyn, Wagner, ICLR 2020) [V]: KaHIP on the 10-NN graph, a
  classifier as the router; 16-256 bins; up to 2.2x fewer candidates than k-means on GloVe,
  1.03-1.18x on SIFT. Transfers: no, measured (section 1). At 62 rows per part neither half holds.
- **Gottesbueren, Dhulipala, Jayaram, Lacki, "Unleashing graph partitioning"** (PVLDB 18, 2025)
  [V]: 40 shards; router = sub-cluster each shard, route by nearest representative; a graph of
  recall 0.3 is enough (81% of top-10 in one shard against 84% with the exact graph); overlap by
  greedily replicating boundary nodes; 1.19-2.14x QPS at recall 0.9. Transfers: no; representatives
  per 62-row list are a finer list count. Its "a rough graph suffices" does transfer: the IVF
  graph (97% of the prefix 10-NN) was enough here.
- **METIS** (pymetis wheel): run; 3 s at 100k rows and 1,612 parts. **KaMinPar** (wheel
  installed): its Python binding loads graphs from files only; not run. KaHIP, hMETIS, KaHyPar: not
  installed. Leiden/Louvain: not run; METIS shows the graph has no communities of this size.
- **Hypergraph partitioning, the connectivity (lambda - 1) objective** (KaHyPar; Schlag et al.
  2023; the 2023 Computing Surveys overview) [V]: each query's neighbours a net, minimise the
  parts a net spans; the survey names database sharding as its application. Transfers as the
  *measure* used here (fan-out 6.0 / 4.5), not as a lever: fan-out is not the cost.
- **Social Hash Partitioner** (Kabiljo et al., PVLDB 2017; Shalita et al., NSDI 2016) [V]:
  minimises query fan-out by local swaps on "probabilistic fan-out" `sum_i 1 - (1-p)^(n_i(q))`,
  p = 0.5 (optimising fan-out itself is 45% worse; p -> 0 is edge cut). Same verdict. The smoothing
  is the thing to take if fan-out ever becomes the cost (a router that follows links).
- **Balanced label propagation** (Ugander and Backstrom 2013; restreaming, KDD 2020) [V, citation]
  and **Starling's block shuffling** (Wang et al., SIGMOD 2024) [V]: "move a vertex to the block
  holding most of its neighbours, if not full" (BNF), maximising the share of a vertex's
  block-mates that are its neighbours; they report graph partitioners 40% worse than BNF on vector
  graphs. This is the capped vote: measured, +-0. It pays in Starling because its search follows
  edges, so a neighbour's block is the next read; in a centroid-routed index it is not.
- **HyperPage** (arXiv 2611.16149, Nov 2026) [V, abstract]: page layouts for disk graph indexes
  learned from logged traversals with a hypergraph objective, 5-21% fewer page reads. Same remark.
- **Graph reordering** (Coleman et al., NeurIPS 2022; Gorder, RCM) [V]: up to 40% on HNSW by
  laying neighbours out together. A layout gain, for the order of lists on disk (see section 6).
- **Fennel / LDG streaming partitioners** [U]: place an arriving vertex with most of its
  neighbours, minus a size penalty. As the insert rule: measured, worse than nearest centroid.

Database physical design
- **Schism** (Curino et al., VLDB 2010) [V]: tuples co-accessed by a transaction are joined, the
  graph is cut, then a decision tree *explains* the cut as predicates so that a new tuple can be
  routed; hypergraphs did no better in their tests; replication by exploding a tuple into a star.
  Transfers: the shape (partition, then learn the router) is Neural LSH's, and fails here at the
  explain step for the same reason: the router is the constraint, so it must be in the objective.
- **Qd-tree** (Yang et al., SIGMOD 2020) and **MTO** (Ding et al., SIGMOD 2021) [V]: minimise
  rows scanned for a workload; the layout *is* the routing tree, used both to place a record and
  to route a query; within 2x of the selectivity lower bound. Transfers as the principle this note
  ends on (optimise what the query scans, through the router it will use). Its cuts on single
  columns do not: 16 coordinates route nothing here (note 16, 1.2).
- **Clay** (Serafini et al., VLDB 2017) [V, title]: hot tuples and the tuples co-accessed with
  them moved together. The query-log variant of section 6.

Learned partitions
- **CwA, Cluster with Auctions** (Bessa, Fernandez, Szilvasy, Douze, Jegou, arXiv 2607.13728)
  [V]: partition and probing function are separate objects; alternate SGD on the probing function
  (cross-entropy against where a query's neighbours are) with a capacitated assignment of rows by
  auction; quota 1.05 x mean; up to 1.3x over k-means in distribution at recall 0.8 with a linear
  probing function, 2-4.7x out of distribution; 5-50M training queries; no insert. **This is the
  nearest published thing.** The query-to-list objective is its squared-distance special case
  with rows as queries: both steps become closed forms (nearest centroid of `m`; weighted mean),
  no queries, no auction, three passes, and inserts work. Its cross-entropy step was tried on top
  (2.2): nothing stable at 0.98.
- **BLISS** (Gupta et al., KDD 2022), **IRLI** (Gupta et al., 2021) [V]: train a classifier on
  (query, buckets of its neighbours), re-assign each item to its top-affinity bucket, repeat;
  measured below k-means by CwA and by Gottesbueren et al. The re-assignment step is 2.1's first
  row. **USP** (Fahim et al., 2022) [V via CwA]: below k-means at 1,024 lists.
- **LIRA** (Zeng et al., WWW 2025) [V]: a probing network plus copies for long-tail neighbours;
  -30% at recall 0.98, k = 10, on a handful of partitions. Needs a network per query; not tried.
- **Learned linear router** (Vecchiato et al., SIGIR 2024) [V]: rows of a matrix trained by
  cross-entropy replace the centroids. Tried with rows as queries (2.2): -10% at 0.90-0.95 only.
  The weighted mean of `m` is the closed-form version and takes most of it.
- **Anisotropic / score-aware loss** (ScaNN) [U this session] and **SOAR** (note 07): penalise
  the residual along the direction queries come from. The diagnosis (cos at -0.70) says this is
  the right quantity; for a first list it reduces to `m(x)`, for a second to SOAR.

Clustering beyond k-means
- **Balanced / capacity-constrained k-means** (BalLOT, 2026; Elastic's balanced IVF, April 2026:
  "throughput increases at iso-accuracy"; Elastic's 2025 post: a balance penalty "slightly degraded
  index quality") [V]. Note 16 measured +-3%. METIS's parts (IF 1.00) show what balance is worth
  to a perfect router (535 -> 370 rows) and that centroid routing cannot collect it.
- **Hubness** (Radovanovic et al., JMLR 2010) and **hub-based clustering** (Tomasev et al., TKDE
  2013) [V]: a few rows are in very many neighbour lists. Here: 7.8% of rows are wanted by nobody,
  6% by 30 or more. The weights `w` are the hubness scores; alone they give -6 to -10%.
- **Spectral clustering on the kNN graph, mean shift, kNN-consistent clustering** (Ding and He
  2004 [U]): one step of neighbour averaging is one step of each. Measured (2.1): right with the
  wanting side, harmful with the other side or with more than one step.
- **Spherical k-means**: the rows are centred, not unit-norm, in these coordinates (note 16, 1.5);
  inner-product routing loses there. Not re-measured. **k-means on 256 or 768 coordinates**: not
  run; the 768-d graph brings the other coordinates into the assignment at no routing cost (2.1:
  -7% over the prefix graph), which is the cheap version of that experiment.
- **Co-clustering of queries and rows**: with rows as queries it is this objective's Lloyd's.

## 6. What I would try next

1. **The query log as the wanting side.** `m(x)` from the queries that actually returned x: exact
   where rows-as-queries is a proxy, and it handles out-of-distribution queries (CwA's 2-4.7x
   regime). One maintenance pass per list.
2. **Background re-placement** after inserts (2.5), and its cost in moved rows per insert.
3. **The self-weight as a function of the target**: 1 for 0.95, 4 for 0.99 (2.3); or two
   partitions' worth of information in one: weight by how far the wanting rows are.
4. **The second copy by a blend**: wanting rows at low recall, SOAR at high (2.4).
5. **Graph partitioning where fan-out is the cost: the order of lists on disk.** A query opens
   250-600 lists; which lists share an extent decides how many pages are cold. Nets = the lists
   each row-as-query opens, parts = extents, connectivity objective, KaMinPar or SHP's
   probabilistic fan-out. The hill's cost model has no term for it; the engine does.
6. The row graph from the engine itself (the index queried with its rows during build), to
   confirm the 190 s.
