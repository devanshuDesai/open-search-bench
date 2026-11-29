# 17 — Which lists a row is stored in (multiple assignment)

Assignment scout's note for the second hill (`research/vec/SCOUT2.md`), 2026-11-27/28. Written
incrementally; the session was cut once by a machine restart. Section 2 is from before it (1,000
lists, exhaustive float routing, the first baseline); everything else is on the routing scout's
ground (`notes/16-routing.md`: 16,000 and 64,000 lists, HNSW over int8 centroids) and was run
through `lab/vec/job.py`.

- Code: `lab/vec/ideas/m_spill.py` (the rules; no router), the `m_*.py` ideas, `lab/vec/scratch/m/`
  (harness `mlab.py`, one script per experiment, `log.txt` with every harness line quoted here).
- Markers: **[M]** measured here; **[V]** read in the source this session (the passages a search
  returned, not whole papers); **[U]** not verified; **[D]** derived here.
- Two readings, as in note 16. **Scorer**: lists fitted on the even queries, cost read on the odd
  ones (`hill2.py`; the logged numbers). **All**: on all 1,000 queries (less noisy; used to compare
  variants). `copies` = rows stored / rows. Every stored copy scanned is counted as a row.

## 0. Summary

1. **A second copy for a quarter of the rows cuts the cost by a third to two fifths, on top of the
   routing scout's result.** Scored at 64,000 lists (one copy: 7,749 / 19,410 / 36,086 at 0.95 /
   0.98 / 0.99):

   | copies | 0.95 | 0.98 | 0.99 | index bytes added per row |
   |---|---|---|---|---|
   | 1.25 | **5,229** (-33%) | 12,142 (-37%) | 20,686 (-43%) | 37 |
   | 1.5 | 5,287 (-32%) | **11,673** (-40%) | **18,848** (-48%) | 75 |
   | 2.0 | 5,748 (-26%) | 13,397 (-31%) | 20,477 (-43%) | 150 |

   At 16,000 lists (one copy 10,247 / 28,094 / 48,667): 7,686 / 18,004 / 32,611 with copies 1.25;
   1.5 and 2.0 are no better. Ideas: `m_route` (configurable), `m_best` (64,000 lists, copies 1.5).
2. **The rule**: among the row's 16 nearest lists, the second list minimises SOAR's loss
   `|r'|^2 + 4 (r.r'/|r|)^2`; the rows that get a copy are those where that loss is lowest relative
   to the primary list's own. Both halves are needed: the same list for random rows gains nothing,
   the second-nearest list gains 15% at best (and loses 11% at 1,000 lists), SPANN's distance-ratio
   closure gains nothing or loses. No query is used anywhere.
3. **Spilling pays more as lists get finer** ("all" reading, 0.98, copies 1.25: -17% at 1,000
   lists, -21% at 4,000, -37% at 16,000, -29% at 32,000, -38% at 64,000) and the useful budget
   shrinks: at 64,000 lists 5% of copies give -27%, 25% give nearly everything, and 1.25 to 3.0
   copies cost the same.
4. **Why so few copies suffice**: few rows have a second list in a direction different enough from
   the first (SPANN's RNG test admits 0.27 extra lists per row at 64,000 lists and 0.15 at 16,000,
   whatever the distance limit), and the misses sit with them: the quarter of rows the rule ranks
   first holds 62-67% of the single-copy misses, and a copy catches nine of those in ten.
5. **Nothing tried beats the rule**: a model fitted on the train queries, rows voting as
   pseudo-queries (seeds 4 and 5), the geometric distance to the nearest boundary (the spill-tree
   rule), a hubness prior, third copies, residuals on all 768 coordinates. The only knob that moves
   is the candidate count (32 instead of 16 lists: -2% at 0.98, -7% at 0.99 at 64,000 lists on all
   queries; the scorer's reading does not resolve it).
6. **Duplicates are a non-issue**: nine scanned copies in ten are rows the query would not
   otherwise have seen. `row_cost` stays 1.0. A 4-byte pointer in place of the copy keeps part of
   the gain only if fetching a row costs under 8 scanned rows.

## 1. On fine lists with the graph router (16,000 and 64,000 lists) [M]

Partitions and router are note 16's (`r_route`): flat k-means at 16,000 lists (62 rows per list),
two-level k-means + 6 Lloyd rounds at 64,000 (16 rows per list), HNSW M=32 over int8 centroids, its
`ef` set per target. The rule (`m_spill.py`): a row's candidates are its 16 nearest lists; the second
list minimises SOAR's loss `|r'|^2 + lam (r.r'/|r|)^2` with lam = 4; the rows that get a copy are the
`(copies - 1) n` rows whose loss is lowest *relative to the primary list's own* (`(1 + lam)|r|^2`).
No query is used anywhere in the build.

### 1.1 The curve: total cost against the copy budget ("all" reading; `sweep.py`)

64,000 lists (rows scanned in brackets):

| copies | 0.95 | 0.98 | 0.99 | lists probed at 0.98 |
|---|---|---|---|---|
| 1.00 (note 16's best) | 7,805 (4,345) | 19,537 (13,294) | 36,093 (24,816) | 610 |
| 1.05 | 6,249 | 14,189 (9,208) | 25,035 | 397 |
| 1.10 | 5,875 | 13,191 (8,654) | 23,152 | 353 |
| 1.15 | 5,615 | 12,260 (7,881) | 21,957 | 305 |
| 1.25 | 5,393 (2,701) | 12,069 (7,797) | 20,951 (14,814) | 274 |
| 1.35 | 5,303 | 11,795 (7,529) | 19,210 | 242 |
| 1.50 | 5,140 (2,644) | 11,649 (7,503) | 18,646 (13,584) | 214 |
| 2.00 | 5,509 (3,013) | 12,497 (8,231) | 20,140 (14,803) | 175 |
| 3.00 (every row in three lists) | 5,379 | 12,345 | 20,644 | |
| *control:* second-nearest list, rows nearest a boundary, 1.25 | 7,094 | 16,829 | 28,981 | 385 |
| *control:* second-nearest list, every row, 2.00 | 7,181 | 16,567 | 30,947 | 243 |
| *control:* SOAR list, random rows, 1.25 | 7,538 | 19,759 | 34,149 | 494 |

16,000 lists:

| copies | 0.95 | 0.98 | 0.99 | lists probed at 0.98 |
|---|---|---|---|---|
| 1.00 | 11,690 (9,253) | 29,312 (25,935) | 52,574 (47,721) | 330 |
| 1.10 | 8,635 | 20,016 (16,991) | 36,421 | 191 |
| 1.25 | 8,093 (6,222) | 18,574 (15,765) | 31,193 (28,057) | 153 |
| 1.50 | 8,045 | 19,387 (15,719) | 29,912 | 125 |
| 2.00 | 8,734 | 19,390 (16,701) | 29,859 | 98 |
| *control:* second-nearest, every row, 2.00 | 11,450 | 27,151 | 47,073 | 126 |
| *control:* second-nearest, rows nearest a boundary, 1.25 | 11,536 | 28,636 | 54,970 | 228 |
| *control:* SOAR list, random rows, 1.25 | 11,332 | 28,788 | 56,481 | 256 |

- **Spilling pays more on fine lists, not less**: -31% / -38% / -42% at 0.95 / 0.98 / 0.99 for a
  quarter more rows at 64,000 lists; -31% / -37% / -41% at 16,000; it was -16% at 1,000 (section 2).
- **A twentieth of the rows carries most of it** (copies 1.05: -27% at 0.98), a quarter carries all
  of it; from 1.25 to 3.0 the cost is flat (lists probed keep falling, each list is fatter by as
  much). The budget to recommend is 1.25; 1.5 buys another 6-10% at 0.99 only.
- 16,000 lists with a quarter more rows cost what 64,000 lists cost with one copy (18,574 against
  19,537 at 0.98; 31,193 against 36,093 at 0.99): where a list must fill a page, copies are the
  substitute for finer lists, and the two stack.
- Both halves of the rule are necessary. The published loss on random rows gains nothing; the
  second-nearest list gains 7-14% at best, even for boundary rows.
- Routing shrinks with the lists: at 64,000 lists and 0.98, `ef` falls from 680 to 368 and the graph
  from 5,008 to 3,143 rows.

### 1.2 Scored runs (`hill2.py`, idea `m_route`, scorer's reading; `scratch/m/scored.sh`)

One run per target (the graph's `ef` is fixed per run, as in note 16). Single-copy references are
note 16's scored runs.

| Lists | copies | rule | 0.95 (ef) | 0.98 (ef) | 0.99 (ef) |
|---|---|---|---|---|---|
| 16,000 | 1.0 | - | 10,247 (154) | 28,094 (368) | 48,667 (682) |
| 16,000 | 2.0 | second-nearest, every row | | 27,248 (264) | |
| 16,000 | 1.25 | SOAR list, random rows | | 28,442 (344) | |
| 16,000 | 1.25 | SOAR 4, by loss ratio | 7,686 (104) | 18,004 (312) | 32,611 (368) |
| 16,000 | 1.5 | SOAR 4, by loss ratio | 7,818 (104) | 19,476 (256) | 31,770 (352) |
| 16,000 | 2.0 | SOAR 4, every row | 8,268 (80) | 18,983 (208) | 32,330 (328) |
| 64,000 | 1.0 | - | 7,749 (258) | 19,410 (676) | 36,086 (1,268) |
| 64,000 | 2.0 | second-nearest, every row | | 16,383 (400) | |
| 64,000 | 1.25 | SOAR 4, by loss ratio | **5,229** (192) | 12,142 (368) | 20,686 (696) |
| 64,000 | 1.5 | SOAR 4, by loss ratio | 5,287 (128) | **11,673** (440) | **18,848** (440) |
| 64,000 | 2.0 | SOAR 4, every row | 5,748 (112) | 13,397 (288) | 20,477 (648) |
| 64,000 | 1.25 | SOAR 4 over 32 candidates | 5,371 (200) | 12,113 (352) | 20,129 (632) |
| 64,000 | 1.5 | SOAR 4 over 32 candidates | 5,255 (128) | 12,255 (272) | 20,089 (608) |
| 1,000, every float centroid | 2.0 | second-nearest, every row | 58,266 | 118,589 | 173,764 |
| 1,000, every float centroid | 2.0 | SOAR 4, every row | 43,100 | 88,779 | 125,768 |
| 1,000, every float centroid | 1.25 | SOAR 4, by loss ratio | 48,471 | 91,677 | 134,725 |

- Test-half recall at the fitted setting is 0.943-0.952, 0.978-0.984 and 0.990-0.992 in these runs;
  the scorer's reading moves by several percent with where the test half lands (the two 32-candidate
  rows at 1.5 landed at 0.984 and 0.992 and paid for it), so rules are compared on all queries (1.1,
  1.5) and the scored numbers are the record.
- 31 scored runs in `log.tsv` (idea `m_route`, and the presets `m_best` and `m_naive`). The
  1,000-list rows put section 2 on record: baseline 57,880 / 106,981 / 147,994.

### 1.3 Duplicates, and a pointer in place of a copy (`ptr.py`)

The router hands back every list it will probe before the scan starts, so a copy can be recognised
as a second sighting (its home list is among them) by one bitmap test on a 2-byte home-list number.

| | copies | 0.95 | 0.98 | 0.99 |
|---|---|---|---|---|
| 64,000: scanned rows that are copies | 1.25 | 22% | 22% | 22% |
| 64,000: copies that are second sightings | 1.10 / 1.25 / 1.5 / 2.0 | 6 / 6 / 8 / 11% | 9 / 10 / 11 / 15% | 12 / 13 / 15 / 17% |
| 16,000: copies that are second sightings | 1.10 / 1.25 / 2.0 | 4 / 5 / 10% | 7 / 8 / 15% | 11 / 11 / 18% |

- **A scanned copy is a new row nine times in ten.** That is the rule working (the copy sits where
  the home list is *not* probed), and it means deduplication is not worth a mechanism: skipping
  second sightings at 0.2 rows each would save 1-3% (12,069 to 11,917 at 64,000 lists, 0.98).
  `row_cost` stays 1.0: recognise a row seen twice when it reaches the result heap (compare ids
  among the k held; a second sighting that is not in the heap fails the bound again like any row).
- **Pointer instead of copy** (4 bytes in the second list; the row is fetched from its home list
  only when that list is not probed; a pointer entry read costs 0.05 rows, a fetch pi rows). Total
  at 0.98, 64,000 lists, one copy = 19,537:

| pointers per row | pi = 1 | 2 | 3 | 5 | 10 |
|---|---|---|---|---|---|
| 0.10 | 13,151 | 13,988 | 14,825 | 16,499 | 20,684 |
| 0.25 | 11,972 | 13,639 | 15,305 | 18,638 | 26,970 |
| 0.50 | 11,471 | 13,938 | 16,405 | 21,339 | 33,675 |

  A pointer keeps a gain while a fetch costs under about 8 rows (40 ns) and then only with few
  pointers; at the scorer's own prices (a jump is 2 rows, so pi = 3) it gives -24% for 0.4 bytes per
  row where the copy gives -38% for 36. A cache-cold row fetch is nearer 15-20 rows: then the
  pointer loses to no spilling at all. It is a way to trade time back for bytes, not a better trade.
  At 16,000 lists the same table reads 19,974 / 21,673 / 23,371 / 26,768 / 35,259 for 0.10 pointers
  per row (one copy 29,312).

### 1.4 Can the rule be beaten? Seven attempts, none wins

What a second copy could catch, on the 5,000 train (query, true neighbour) pairs at 16,000 lists
(`diag.py`; recall of the pairs when the first p lists are probed):

| stored in | p=30 | p=60 | p=150 | p=300 |
|---|---|---|---|---|
| home list | 0.888 | 0.928 | 0.964 | 0.980 |
| + second-nearest | 0.938 | 0.961 | 0.983 | 0.991 |
| + SOAR lam 4 | 0.945 | 0.971 | 0.988 | 0.995 |
| + the best of the 15 next lists *for that query* (oracle) | 0.989 | 0.997 | 0.999 | 0.999 |
| all of the 4 nearest / 8 nearest | 0.965 / 0.979 | 0.982 / 0.990 | 0.993 / 0.996 | 0.996 / 0.999 |

The misses are almost all within reach of the row's 16 nearest lists, but which one depends on the
query: SOAR's single choice catches two thirds of them.

- **Why the home list is missed** [M]: with delta = q - z (query minus neighbour) and r = z - c,
  cos(delta, r) has mean -0.45, sd 0.14 over true pairs, and its correlation with log(rank of the
  home list) is +0.68; |r|^2 has +0.19, |delta|^2 +0.37. SOAR's premise holds on this data. (The
  negative mean is geometry: the neighbour sits on the query's side of its cell.)
- **A rule learned from the train queries** (`fit.py`): logistic model of "candidate rescues the
  pair at p = 150" on log d2-ratio, cos(r, r'), the row's boundary ratio and |r|; fitted weights
  -5.5 per unit log ratio and -3.5 per unit cos. Cost at 0.98, copies 1.25, odd queries only: 19,387
  (2 features), 19,942 (4), 21,172 (6) against SOAR 4's 18,945. No gain; the fit agrees with SOAR
  between lam 1 and 4 and adds nothing.
- **Rows as pseudo-queries** (`vote.py`; the overlap rule of Gottesbueren et al. 2024, and seeds 4-5
  of the assignment): the second list is the candidate that most of the row's K nearest rows would
  probe while missing its home list. Recall of the real pairs at p = 150: 0.9868-0.9890 over K = 10
  or 32, three probe depths, and with the pseudo-query pushed out to a real query's distance;
  SOAR 0.9884. No gain: where a row's neighbours live says nothing the two residuals do not.
  (Rows do resemble queries: a query's true neighbours sit at squared distance 0.148 on the 128
  coordinates, a row's 10th and 32nd nearest rows at 0.133 and 0.155.)
- **Other rankings of who gets the copy** (`rank.py`, 16,000 lists, copies 1.10, 0.98): SOAR-4 loss
  ratio 20,016; d2-ratio x cos 20,102; SOAR 16 20,956; SOAR 1 21,943; cos alone 22,851; the chosen
  list's d2 ratio alone 26,767; the second-nearest list's d2 ratio (SPANN's closure test) 26,943;
  one copy 29,312. Distance ratio and direction are both needed, in about SOAR-4's proportion.
- **The hubness prior does not help either.** True neighbours are far from ordinary rows: 27% of
  them are in the tenth of rows nearest their centroid and 2.4% in the farthest tenth. But rows near
  their centroid are also the ones rarely missed (miss rate 0.7% against 6.3% by quartile at p=150),
  and weighting the ranking by |r|^2 either way costs 14-30%.
- **A third copy** (`copies3.py`, 64,000 lists): at equal storage, second copies for 25% of rows
  cost 12,069 at 0.98; 20% + third copies for 5%: 12,143; 15% + 10%: 12,608. At 1.5: 11,649 against
  11,854 (35% + 15%). Every row in three lists: 12,345. More than two lists per row never pays.
- **The distance to the nearest boundary** (`margin.py`): h_j = (d2_j - d2_1) / (2 |c_1 - c_j|) is
  the row's true distance to the bisector with list j, and under an isotropic query offset list j
  outranks the home list with probability Phi(-h_j / sigma). It is the spill tree's rule (overlap
  buffer of width tau around the split). Second list = smallest margin, rows by margin, 64,000
  lists, copies 1.25: 15,549 at 0.98 against SOAR's 12,069 (17,355 against 13,191 at 1.10). The
  smallest-margin list is the second-nearest for 73% of rows. What matters is not which list is
  most likely to outrank the home list but which is probed *when the home list is not*.
- **Residuals on all 768 coordinates** (`full.py`, 16,000 lists; centroids = list means on 768
  coordinates, same 16 candidates): the second list changes for 23% of rows, 84% of the top quarter
  by loss ratio is the same, and the cost is the same (18,325 against 18,574 at 0.98, copies 1.25;
  19,319 against 19,390 at 2.0). The 128 coordinates the lists are routed on are all the rule needs.

### 1.5 The published rules side by side ("all" reading, total at 0.95 / 0.98 / 0.99)

| Rule | 16,000 lists | 64,000 lists |
|---|---|---|
| one copy | 11,690 / 29,312 / 52,574 | 7,805 / 19,537 / 36,093 |
| second-nearest (DiskANN-style closure, "naive RA"), every row, 2.0 | 11,450 / 27,151 / 47,073 | 7,181 / 16,567 / 30,947 |
| SPANN closure, distance ratio <= 1 + eps, up to 8 lists, 1.25 | 12,843 / 32,990 / 60,836 | 7,939 / 19,098 / 34,086 |
| same, 2.0 | 15,004 / 38,474 / 78,353 | 10,003 / 23,631 / 44,441 |
| SPANN closure + RNG rule, 1.10 | 9,030 / 20,547 / 37,058 | 6,053 / 14,116 / 25,646 |
| SPANN closure + RNG rule, 1.25 | cannot exceed 1.15 | 5,621 / 12,136 / 22,718 |
| SOAR lam 1 (the paper's value), every row, 2.0 | 8,343 / 19,821 / 30,432 | 5,293 / 11,966 / 20,251 |
| SOAR lam 4, every row, 2.0 | 8,734 / 19,390 / 29,859 | 5,509 / 12,497 / 20,140 |
| AIR lam 0.5 (the paper's value), every row, 2.0 | 9,470 / 21,983 / 34,417 | |
| AIR, its own test for a copy, lam 0.5 / 1 / 2 / 4 (copies 1.23 / 1.44 / 1.68 / 1.86) | | 0.98: 14,222 / 12,714 / 11,513 / 12,279 |
| **SOAR lam 4, rows by loss ratio, 1.10** | 8,635 / 20,016 / 36,421 | 5,875 / 13,191 / 23,152 |
| **same, 1.25** | 8,093 / 18,574 / 31,193 | 5,393 / 12,069 / 20,951 |
| **same, 1.5** | 8,045 / 19,387 / 29,912 | 5,140 / 11,649 / 18,646 |
| same, 32 candidates, 1.25 / 1.5 | | 5,382 / 11,835 / 19,365 and 5,188 / 11,232 / 18,522 |
| same, 64 candidates, 1.5 | | 5,176 / 10,943 / 17,409 |

- SPANN's RNG rule, `skip list j if d(x, c_j) > d(c_s, c_j)` for a list s already taken, is
  `cos(r_s, r_j) <= |r_s| / (2 |r_j|)` [D]: a hard threshold on the angle SOAR penalises. With it,
  closure matches SOAR at equal copies and limits itself to 1.15-1.27 copies, which is where the
  curve of 1.1 flattens. Without it, closure is the worst rule measured: it piles up to 8 copies of
  the same rows into lists that fail together.
- AIR and SOAR are the same rule here once lam is 2-4: AIR's signed cosine has no anti-parallel
  candidates to prefer (the least parallel of 15 has cos 0.47 at the median). AIR's own test for
  who gets a copy works, but its published lam of 0.5 is too timid on this data.
- lam: 2, 4 and 8 cost the same (12,132 / 12,069 / 12,120 at 64,000 lists, copies 1.25); lam 4 also
  ranks the rows best (1.4). Candidates: 4 / 8 / 16 / 32 lists cost 13,281 / 12,688 / 12,069 /
  11,835 at 0.98 and 25,232 / 23,266 / 20,951 / 19,365 at 0.99; the chosen list is the row's 5th
  nearest at the median and beyond the 12th for a tenth of the rows.

### 1.6 Interaction with the list count ("all" reading, graph router, SOAR lam 4 by loss ratio)

| Lists | one copy, 0.98 | 1.05 | 1.10 | 1.25 | 1.5 | 2.0 | one copy, 0.99 | 1.25 | 1.5 | 2.0 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1,000 | 103,403 | 93,164 | 90,014 | 86,211 | 84,277 | 86,133 | 146,770 | 133,568 | 130,766 | 125,277 |
| 4,000 | 65,082 | 55,698 | 54,022 | 51,206 | 47,052 | 43,920 | 98,449 | 83,566 | 73,193 | 74,636 |
| 16,000 | 29,312 | | 20,016 | 18,574 | 19,387 | 19,390 | 52,574 | 31,193 | 29,912 | 29,859 |
| 32,000 | 25,336 | 20,468 | 18,872 | 18,026 | 16,910 | 17,226 | 43,591 | 32,591 | 28,227 | 27,848 |
| 64,000 | 19,537 | 14,189 | 13,191 | 12,069 | 11,649 | 12,497 | 36,093 | 20,951 | 18,646 | 20,140 |

- The relative gain at copies 1.25 grows from 17% to 38% at 0.98 and from 9% to 42% at 0.99 as the
  lists go from 1,000 to 64,000 rows. Coarse lists want more copies (2.0 is best at 4,000 lists),
  fine lists fewer.
- Read down a diagonal: 16,000 lists with copies 1.25 (18,574) = 64,000 lists with one copy
  (19,537); 4,000 lists with copies 2.0 (43,920) = 8,000 lists with one copy (42,910, note 16).
  A quarter more rows buys what four times the lists buy, where the lists cannot be made finer.
- Second-nearest spilling for every row costs 8% *more* than one copy at 1,000 and 4,000 lists
  (0.98), then 7%, 10% and 15% less at 16,000, 32,000 and 64,000: the "control that should lose"
  stops losing when a list is a handful of rows, but never catches the direction-aware rule.

### 1.7 Where the misses are (`conc.py`; all 10,000 true pairs, one copy, the setting for 0.98)

| first x% of rows by loss ratio | their second list: d2 ratio, cos (medians) | share of all pairs | share of the missed pairs | misses a copy rescues |
|---|---|---|---|---|
| 5% (64,000 lists) | 1.22, 0.28 | 8.2% | 33.7% | 32.7% |
| 10% | 1.26, 0.32 | 14.2% | 43.7% | 41.7% |
| 25% | 1.31, 0.38 | 30.9% | 61.8% | 56.3% |
| 50% | 1.36, 0.44 | 54.2% | 80.9% | 66.8% |
| 100% | 1.51, 0.50 | 100% | 100% | 74.4% |
| 5% / 25% / 100% (16,000 lists) | | 8.6 / 29.9 / 100% | 32.8 / 67.2 / 100% | 31.3 / 59.6 / 80.8% |

A row in the first twentieth is four times as likely to be the missed one, and a copy rescues it
97 times in 100. The last half of the rows holds a fifth of the misses and a copy rescues fewer
than half of them, while costing as many scanned rows as any other copy.

## 2. Before the restart: 1,000 lists, every float centroid compared [M]

Baseline 106,981 at 0.98 (57,880 at 0.95; 147,994 at 0.99). Residuals on the 128 leading
coordinates; the second list is the argmin of the rule's loss over the row's 10 nearest centroids.
"s" = cost at the target interpolated on all 1,000 queries. These runs were in one process that
loaded the hill once (the scorer's own `curves`); they are not in `log.tsv`.

All rows get a second copy (copies 2.0):

| Rule | 0.95 | 0.98 (s) | 0.99 (s) | lists at 0.98 |
|---|---|---|---|---|
| one copy (baseline) | 57,880 | 106,981 (104,810) | 147,994 (151,723) | 92 |
| second-nearest list (the control) | 58,266 | 118,589 | 173,763 | 49 |
| SOAR lam 0.5 | 45,215 | 95,058 | 140,154 | 40 |
| SOAR lam 1 | 42,381 | 87,135 (88,246) | 122,983 (129,598) | 37 |
| SOAR lam 4 | 41,727 | 83,865 (84,413) | 125,868 (127,327) | 36 |
| SOAR lam 8 | 41,641 | 81,585 (84,284) | 127,949 (129,017) | 35 |
| SOAR lam 16 | 41,612 | 81,552 (84,447) | 125,666 (128,976) | 35 |
| SOAR lam 64 | 41,586 | 83,676 (85,080) | 130,059 (130,497) | 36 |
| AIR lam 0.5 (the paper's value) | 45,622 | 95,816 | 145,750 | 40 |
| AIR lam 4 | 41,849 | 86,203 | 126,042 | 37 |

AIR with its own rule for who gets a copy (one copy when the primary list minimises the loss):

| lam | copies | 0.95 | 0.98 | 0.99 |
|---|---|---|---|---|
| 0.5 | 1.505 | 45,584 | 97,537 | 150,701 |
| 1 | 1.699 | 44,668 | 91,024 | 129,660 |
| 2 | 1.848 | 41,408 | 84,991 | 120,335 |
| 4 | 1.931 | 40,622 | 83,642 | 122,321 |

Which rows get the copy, second list by SOAR lam 4 (cost at 0.98, scorer (s)):

| Rows chosen by | copies 1.25 | copies 1.5 |
|---|---|---|
| lowest SOAR loss relative to the primary's | 92,293 (88,031) | 91,470 (88,628) |
| nearest to a boundary (d2 to 2nd / d2 to 1st) | 101,839 (97,657) | 96,004 (93,029) |
| same, second list = second-nearest | 111,813 (109,556) | 108,964 (106,528) |
| at random | 112,784 (111,411) | 112,500 (112,064) |
| farthest from their centroid | 117,013 | 114,133 |
| nearest to their centroid | 111,964 | 107,067 |
| farthest from a boundary | 127,490 | 128,816 |

Read at 1,000 lists:
- The control loses as published: second-nearest spilling costs 11% more than no spilling.
- A direction-aware second list wins 18-24% at 0.98 and 17% at 0.99 with every row copied. The
  published lam (SOAR 1, AIR 0.5) is too small here: the curve is flat from lam 4 to 16, i.e. the
  rule is close to "the least parallel of the 10 nearest centroids". SOAR's cos^2 and AIR's signed
  cos pick much the same list once lam is large.
- **The first quarter of the copies carries the whole gain**: copies 1.25 chosen by relative SOAR
  loss costs 88,031 (s), copies 2.0 costs 84,413. Who gets the copy matters as much as where it
  goes: random rows or boundary rows with a second-nearest copy gain nothing.
- Second-to-first centroid distance ratios are tiny: median d2 ratio 1.074 for the second list,
  1.30 for the tenth. Almost every row is "near a boundary" by SPANN's test, so that test alone
  cannot rank rows.

## 3. In the engine: size, duplicates, build, inserts

- **Size.** A copy is the row's 144-byte int8 code and its id, about 150 bytes: copies 1.25 add
  37 MB per million rows to a 144 MB level (plus note 16's 24 MB of centroids and graph at 64,000
  lists); 1.5 adds 75 MB. Store a list's copies as a run after its own rows, so the exact mode (one
  copy per Voronoi cell) can stop before them.
- **Duplicates.** Recognise a row seen twice where it would do harm: at the result heap, by id
  among the k entries held. A second sighting that is not in the heap is an ordinary row (proven
  out by the bound again, or scored again and rejected). 6-17% of scanned copies are second
  sightings (1.3), i.e. 1-3% of all scanned rows at copies 1.25, so neither a visited set, nor
  RAIRS's shared cells, nor ScaNN's 2x over-retrieval is needed, and `row_cost` stays 1.0.
- **Build.** One extra pass after the lists exist: each row's 16 (or 32) nearest centroids (the
  graph gives them for about 150-250 int8 comparisons; here an exhaustive pass, 15 s at 16,000
  lists and 60 s at 64,000), then 15 inner products from `r.r' = (|r|^2 + |r'|^2 - |c - c'|^2) / 2`,
  which needs centroid-to-centroid distances only, not the row again. Then one sort of the loss
  ratios for the budget, or a fixed threshold.
- **Insert.** Route the new row asking for 16 lists, store it in the nearest, compute the loss ratio
  of the best other list, and store a copy there if the ratio is under the threshold kept from the
  build (0.51 for copies 1.25 at 64,000 lists, 0.53 at 16,000; 0.63 for 1.5). Nothing is rebuilt.
  When a list is split (note 16's insert rule), its own rows are re-assigned between the two halves
  and a copy that lived in it goes to the half nearer its row.
- **Delete.** Both entries carry the row's id, so Postgres's bulk delete (a scan of the index with
  a per-id callback) removes both without a back-pointer.

## 4. Techniques considered

Vector search
- **SOAR** (Sun et al., NeurIPS 2023; ScaNN's `TWO_CENTER_ORTHOGONALITY_AMPLIFIED`) [V]: second list
  = argmin `|r'|^2 + lam |proj_r r'|^2`; derived for MIPS; lam 1 at 1M, 1.5 at 1B; gains 1.09-1.14x
  at 1M and 2-4x at 1B. Transfers: yes, it is the winner; lam 4 here, and it needs a rule for who
  gets the copy, which the paper does not have (every row is spilled).
- **RAIRS / AIR** (Yang and Chen, SIGMOD 2026) [V]: `|r'|^2 + lam r.r'`, lam 0.5, a row keeps one
  copy when its primary list minimises the loss; SEIL shared cells against repeated distance
  computations; strict 2-assignment beats 3 and 4. Transfers: the loss is equivalent to SOAR here at
  lam 2-4 (1.5); its self-selection is right in kind; SEIL is unnecessary (1.3); "two, not three"
  confirmed (1.4).
- **SPANN** closure and RNG rule (Chen et al., NeurIPS 2021) [V]: closure by distance ratio, up to 8
  replicas, RNG rule to diversify directions; eps 10.0 in their runs, which leaves the RNG rule as
  the only effective test. Transfers: closure alone loses; with the RNG rule it equals SOAR up to
  its ceiling of 1.15-1.27 copies (1.5). A parameter-free alternative to the loss-ratio threshold.
- **Naive redundant assignment** (second-nearest; OKM/OBKM in Gottesbueren et al.; DiskANN's
  overlapping partitions for merged builds [U, not re-read]) [V]: reported to lose at 1M. Measured:
  loses below 16,000 lists, gains up to 15% at 64,000.
- **Graph-partition overlap** (Gottesbueren, Dhulipala, Jayaram, Lacki, VLDB 2025) [V]: replicate a
  node into the shard holding the plurality of its k-NN-graph neighbours, greedily by cut edges
  removed, 20% replication at 40 shards; its argument is that the cut edges are exactly the recall
  lost when rows are their own queries. Transfers: no; measured as rows voting for a second list (1.4), it ties
  SOAR at many times the build cost.
- **LIRA** (Zeng et al., WWW 2025) [V]: a learned probing model picks the rows to duplicate (those
  with the largest predicted nprobe) and the partition (highest predicted probability). Transfers:
  the idea of ranking rows by predicted need, yes, in closed form; a model fitted on our train
  queries did not beat the closed form (1.4).
- **Spill trees** (Liu, Moore, Gray, Yang, NIPS 2004) [V]: rows within tau of a split plane go to
  both children, search is defeatist. Transfers: no; the nearest-boundary rule loses to SOAR by 29%
  at 64,000 lists (1.4). With one split plane the margin is the whole story; with 64,000 cells in
  128 dimensions every row is near dozens of boundaries.
- **Spill tree versus virtual spill tree** (Dasgupta and Sinha, COLT 2013) [V]: storing a row on
  both sides and routing a query to both sides have the *same* failure bound (proportional to
  Phi(q, data) / alpha); the first pays n^(1/(1 - lg(1 + 2 alpha))) space (n^1.16 at alpha 0.05), the
  second pays query time. Transfers as the frame for the whole question: copies and probes are
  duals. Our measurement adds what the worst-case bound cannot: with a direction-aware choice the
  data-side copy is cheaper than its query-side dual (25% more rows replace 55% of the probes).
- **Soft assignment of visual words** (Philbin et al. 2008; Jegou et al., multiple assignment on
  the query side only, to keep the index small) [U, known from before, not found by this session's
  searches]: the query-side dual again; it is what probing more lists already does.
- **Hierarchical soft clustering tree** (Choi, Lee, Yang 2015) [V]: assign to every cluster whose
  fuzzy-c-means membership exceeds 0.05. A distance-ratio rule; see fuzzy c-means below.

Locality-sensitive hashing and theory
- **Multi-probe LSH** (Lv et al., VLDB 2007 and the 2017 retrospective) [V]: probing neighbouring
  buckets replaces 14-18x of the hash tables at equal query time; whether to double the tables or
  the probes was left as an open question. Transfers: as the prior that probes are the
  cheap side; here a small number of copies is cheaper still.
- **Optimal time-space trade-offs** (Andoni, Laarhoven, Razenshteyn, Waingarten, SODA 2017) [V]:
  `c^2 sqrt(rho_q) + (c^2 - 1) sqrt(rho_u) >= sqrt(2 c^2 - 1)`, space n^(1 + rho_u), query n^rho_q;
  tight for hashing-based structures. Near rho_u = 0 the curve is steep in rho_u [D]: the first units
  of extra space buy the most query time, flattening after. Transfers: as the shape we measured
  (5% of copies: -27%; 25%: -38%; 100%: -36%), not as numbers.
- **Locality-sensitive filtering with asymmetric thresholds** (Becker et al., SODA 2016; Christiani
  2017; Laarhoven) [V]: a point is stored in every filter it passes at threshold t, a query visits
  those it passes at alpha^lam t; lam moves cost between insert and query. Transfers: the same dual,
  with the threshold on *each* (point, filter) pair rather than a fixed count per point, which is
  what ranking rows by loss ratio does.

Coding and information theory
- **Multiple description coding** (Vaishampayan's MDSQ; lattice MDVQ index assignment, Servetto,
  Vaishampayan, Sloane; Huang and Wu; Ostergaard et al.) [V, theses and abstracts]: two descriptions
  must each be good alone and *different* from each other: descriptions optimised separately land
  close together, share most of their information, and gain little when combined;
  the index assignment minimises the spread of the tuple subject to its centroid being the
  point. Transfers: this is SOAR's premise, decades earlier, and the reason second-nearest
  spilling fails. The MDC parameter (redundancy between side and central distortion) is our lam.
- **Error-correcting redundancy, list decoding, erasure-coded placement** [D, not searched in
  depth]: list decoding (return every codeword within a radius) is multi-probe; erasure coding
  spreads fragments that are useless alone, but a row must be whole where it is scanned, so k-of-n
  placement has no analogue. Not transferable.

Clustering with overlap
- **Fuzzy c-means and soft k-means posteriors** [V for the membership formula, `u_ij` proportional
  to `d_ij^(-2/(m-1))`]: membership is a function of distance ratios only. Transfers: no. Measured
  as "rows by the second-nearest list's d2 ratio" (26,943 against 20,016 at 16,000 lists, copies
  1.1) and as SPANN closure. In 128 dimensions the ratio is 1.04-1.9 for every row and says little.
- **Overlapping community detection** [U, not searched]: the plurality-of-neighbours rule above is
  its simplest member.

Databases and distributed systems
- **Replicated declustering** (Tosun, SAC 2004; Ferhatosmanoglu, Tosun, Ramachandran, PODS 2004;
  Frikken, ICDT 2005) [V abstracts]: with one copy any allocation is Omega(log N) from optimal for
  range queries; two copies placed by an orthogonal (periodic, shifted) allocation reach the
  optimum, an arbitrary b-bucket query in about sqrt(b) accesses; partial replication when space is
  limited. Transfers: the principle "the second copy goes where the first one's failures are not",
  again; their constructions need a grid.
- **Partial replication of hot items; hubness** (Radovanovic, Nanopoulos, Ivanovic, JMLR 2010) [V]:
  in high dimension a few rows are in many k-NN lists and many in none; hubs are close to their
  cluster centre. Transfers: the fact, strongly (27% of true neighbours in the tenth of rows nearest
  their centroid); the use, no: hot rows are the ones already found (1.4).
- **Covering designs** [D]: one would want every direction a query can come from covered by some
  list holding the row. The oracle row of 1.4 says 16 lists cover it (0.999 at p = 150) and 1.1
  says buying that coverage costs as much as it saves: flat from 1.25 to 3 copies.

## 5. For the other scouts

- **Routing.** Copies cut the lists probed by half or more, so `ef` and the graph's share fall with
  them (680 to 368 at 0.98, 64,000 lists). The router does not need to know about copies: second
  sightings are 10%. A row's 16-32 nearest centroids at build or insert are one small graph search.
- **Partition objective.** (a) What decides a miss is the angle between the query offset and the
  row's residual (correlation +0.68 with log rank of the home list), not the residual's length
  (+0.19); and |r|^2 barely falls with more lists (0.109 at 16,000, 0.091 at 64,000). An objective
  that only shortens residuals has little to work with. (b) At most about a quarter of the rows have a
  second centroid in a usable direction; a partition whose cells were less "all in one direction"
  would raise that. (c) Residuals on 768 coordinates lead to the same assignments as on 128 (1.4).
  (d) Any gain in lists probed from a new objective should be re-measured *with* copies 1.25: the
  two may not multiply, since both attack the same boundary loss.
- **Both.** At 16,000 lists (one page per list) copies 1.25 give 64,000-list costs. If the engine's
  price for a probe or a graph hop turns out high, coarse lists plus copies is the fallback.

## 6. Not done, and what I would try next

Not done: SOAR's rule at the 100k set's 2-8 rows per list (the SPANN regime, where SPANN itself
uses closure with 8 replicas); a per-query stopping rule that knows a list is mostly copies; the
1,000-list table of section 2 re-run with 16 candidates beyond the three scored rows; Jegou's and
Philbin's papers and DiskANN's partitioned build were not re-read. Two jobs were killed by the
launcher for memory and rewritten smaller (k-NN by matrix product; 64 candidates with 8-byte ids).

1. Price a copy in the engine: 37 bytes per row and 22% of scanned rows being copies, against
   two fifths fewer rows, half the probes and a third less routing.
2. Copies on top of the partition scout's best objective, and on the 100k set down to 4 rows per
   list, to see whether the gain survives where a list is a handful of rows.
3. A cheaper form of the copy: the copy could carry a shorter code than the home row (it only has
   to survive the first bound), which is the one way left to make 1.5-2 copies worth their bytes.
4. Order the lists a query probes using the copies: a list that is mostly copies of rows whose
   home lists are already probed is worth less; with 10% second sightings this is small.
5. 32 candidates as the default if the build can afford it (-7% at 0.99 on all queries).
