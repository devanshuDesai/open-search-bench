# Vector lab journal

One entry per experiment: the hypothesis, what was measured, the verdict. Raw rows are in `log.tsv`.
All timings are one thread on a shared Apple M4 laptop; "exact" means the returned ids equal the
float64 ground truth for every query run.

## Where the surveys left us (2026-11-27)

Five literature notes are in `../notes/`. What they changed:

- Every Postgres vector index is approximate with unmeasured recall; "exact" always means a
  sequential scan. Nobody ships indexed exact kNN or a per-query certificate (01, 03).
- The exact-pruning core we had in mind (PCA basis, prefix + Cauchy-Schwarz tail bound, nearest
  lists first) is Faiss's Panorama. It works on float32 levels and reads 6-8% of coordinates (03).
- Certified bounds from *quantized compact codes* at embedding dimensionality were listed as open
  by two surveys independently (02, 03); so was one stream serving exact and approximate search.
- Bound-driven skipping of whole lists does not work at these dimensions (05); guarantees across
  lists have to be statistical.
- In Postgres the biggest unfilled gaps are filtered search and a recall you can ask for (01).

## E01: how much of a vector must be read to prove it is not a neighbour?

Hypothesis: after PCA, a prefix plus the tail-norm bound dismisses most rows once it holds about
half of the energy.

Cohere 100k, k=10, true k-th distance as threshold, float prefix of m coordinates. Rows still
undecided: m=64 60%, m=96 24%, m=128 7.5%, m=192 0.7%, m=256 0.09%. Without the rotation: 100%
until m=256, 13% at m=512. The mean vector alone is 70% of |x|^2, so centring is not optional.

Verdict: keep PCA + centring. "Half the energy" was optimistic: it takes 71-83% of the energy
(128-192 coordinates) because centred Cohere vectors have low contrast (typical distance^2 0.61
against a k-th distance^2 of 0.32).

## E02: how many bits does the proof need?

Hypothesis: a quantized prefix certifies as well as a float prefix at a fraction of the bits, and
reverse water-filling is the best allocation.

Same setup; rows undecided after B bits per row:

| bits | float32 prefix | 1-bit | 2-bit | 4-bit | 8-bit | water-filled |
|---|---|---|---|---|---|---|
| 512 | 99.0% | 91.2% | 30.7% | 21.0% | 61.7% | 26.7% |
| 1024 | 94.3% | 90.9% | 17.5% | 1.06% | 8.4% | 1.48% |
| 2048 | 60.2% | 90.9% | 16.7% | 0.23% | 0.11% | 0.11% |

Verdict: first half confirmed, second half refuted. int8 loses nothing against float32 (0.11% at
2048 bits against 0.09% for 8192 float bits). 1-bit codes certify nothing, as theory says. But the
MSE-optimal allocation is *not* the best certifier: the bound charges coded and uncoded coordinates
separately, and uniform 4-bit beat water-filling at 512 and 1024 bits.

## K01-K05: a compiled kernel (lab/vec/kernel)

int8 codes per level, per-row error norms, lists visited nearest first, survivors of the last
level scored exactly from the original vectors.

| step | Cohere 100k exact, median |
|---|---|
| K01 first version | 1.03 ms |
| K02 explicit NEON, no per-list sort | 0.93 ms |
| K03 level 0 batched per list, bounds vectorized across rows | 0.80 ms |
| K04 deeper levels packed per row + prefetch; wider level 0 (192) | 0.57 ms |
| K05 vectorized centroid ranking and exact distances, reused buffers | 0.455 ms |

Level layout matters in opposite directions at the two sizes: at 100k a wide first level (192) is
fastest because survivors cost random access; at 1M memory traffic dominates and 96-128 is best.

Baselines, same machine, same queries, one thread:

| | Cohere 100k | Cohere 1M |
|---|---|---|
| Faiss flat (exact) | 8.5 ms | 65.7 ms |
| Faiss Panorama flat, 16 levels (exact) | 2.05 ms | 16.9 ms |
| this kernel (exact, ids identical to ground truth) | 0.455 ms | 4.1 ms |
| Faiss HNSW M=32 at recall 0.985 / 0.995 | 0.66 / 2.19 ms | see below |
| this kernel, nearest lists only, recall 0.9875 / 0.998 | 0.20 / 0.46 ms | 0.84 ms (0.9895) / 1.27 ms (0.997) |

Verdict: keep. Exact search at 4x Faiss Panorama and 16x brute force on 1M.

## K06: nibble planes (read the high half of each code first)

Hypothesis: at 1M the scan is bound by memory traffic, so reading 4 bits a coordinate first and the
other 4 only for survivors is faster.

Cohere 1M, exact: int8 `128,128,256,256` reads 149 bytes a row, 4.09 ms. High/low nibbles
`h192,l192,192,384` read 115 bytes a row, 4.30 ms. A separate 4-bit code with its own cell size
(`d192,...`) prunes about the same as the high nibble and costs 96 more bytes a row of index.

Verdict: discard for now. 22% fewer bytes read, no faster: unpacking nibbles doubles the
instructions of the first level and the scan is not purely memory-bound on this CPU (2.6
instructions a cycle). Worth revisiting when the index does not fit in memory. The code stays in
the lab kernel.

## K07: the kernel never sees a full vector

Hypothesis: returning lower bounds and letting the host score the survivors costs few fetches.

The kernel keeps the k smallest *upper* bounds and returns every row whose lower bound is at or
below the k-th. First attempt: 141 rows returned for k=10. The allowance was dominated (65%) by
rounding the query's weights to int8, which the first level needs for speed and nobody else does.
Recomputing the estimate with unrounded weights for the rows that outlast every level: 17 rows
returned for k=10, at 100k and at 1M. Every returned lower bound was checked against the true
distance; the top-10 after scoring equals the ground truth for every query.

Verdict: keep. This is the shape Postgres's ordered index scans already support (an index may
return a lower bound of the ORDER BY value and ask for a recheck), so the index needs no copy of
the vectors.

## Baselines at 1M (Cohere, one thread)

| | recall@10 | median |
|---|---|---|
| Faiss HNSW M=32 (build 444 s on 8 threads) | 0.9765 / 0.993 / 0.997 / 0.998 | 0.34 / 0.64 / 1.23 / 2.41 ms |
| Faiss IVF4000 + RaBitQ FastScan + refine (build 80 s) | 0.943 / 0.9755 | 0.77 / 1.25 ms |
| this kernel, nearest lists only | 0.956 / 0.9895 / 0.997 | 0.65 / 0.84 / 1.27 ms |
| this kernel, exact | 1.000 | 4.1 ms |

HNSW is 2-3x faster below 0.99 recall, level at 0.997, and stops at 0.998. The kernel is ahead of
the IVF + RaBitQ recipe at every recall measured.

## P01: the engine as a library and as a Postgres index (engine/, engine/pg/)

The lab kernel became a crate (`proven`): its own build (PCA by eigendecomposition of a sampled
covariance, k-means on the leading 128 rotated coordinates, int8 level codes), a one-buffer segment
a host can store and map, and a search that returns bounds instead of vectors. The bound is now
rigorous rather than guarded by a constant: rotation in f64 against the basis as stored, the
basis's distance from orthonormal measured at build and charged per query, every stored number
rounded the safe way. Tests check, against brute force, that every returned bound contains the
true distance and that scoring the returned rows gives exactly the true top k (L2 and cosine, unit
and far-from-unit scales, a dimension that needs padding, 5 to 3,000 rows).

Cohere 1M from raw vectors: build 25 s on all cores (Faiss HNSW: 444 s; Faiss IVF-RaBitQ: 80 s),
843 bytes a row (raw vectors: 3,072), exact top-10 in about 5 ms with 17 rows handed to the host.

`pg_proven` is an index access method over pgvector's `vector` type. The segment is stored in the
index's pages (logged like any index) and mapped from a cache file for searching. A scan returns
ctids with *lower bounds* as inexact ORDER BY values (`xs_recheckorderby`), the protocol Postgres
already has for lossy nearest-neighbour indexes: the executor computes each row's distance with the
query's own operator and reorders. The index's bounds are widened by what pgvector's float4 sums can
be off by, so they hold for the value the executor computes.

Cohere 100k in Postgres 18, one client, same table and queries, recall against exact ground truth:

| | recall@10 | median | build | index |
|---|---|---|---|---|
| sequential scan | 1.000 | 89.7 ms | - | - |
| proven, all lists (exact) | 1.000 | 0.78 ms | 7 s | 82 MB |
| proven, 80 / 160 of 316 lists | 0.9895 / 0.998 | 0.47 / 0.64 ms | | |
| pgvector 0.8.7 HNSW m=16 efc=200, ef_search 80 / 160 / 320 / 1000 | 0.9765 / 0.989 / 0.996 / 0.998 | 0.99 / 1.80 / 3.11 / 7.6 ms | 113 s | 390 MB |
| VectorChord vchordrq lists=316, probes 40 / 80 / 160 (epsilon 1.9) | 0.9735 / 0.9865 / 0.994 | 0.44 / 0.70 / 1.22 ms | 9.5 s | 415 MB |

Verdict: keep. At this size the exact answer costs less than either competitor's 0.99. Not yet
measured at 1M, where the exact scan grows linearly and theirs do not. The index is read-only so
far: inserts are refused (an error, not a wrong answer).

## P02: Cohere 1M in Postgres

Same table, same 200 queries, one client, each engine's index prewarmed. The machine was under
memory pressure for all of this (other projects' jobs; swap in use), so the timings moved by 20-30%
between runs; the latest run of each is quoted.

| | recall@10 | median | build | index |
|---|---|---|---|---|
| sequential scan | 1.000 | 1,035 ms | - | - |
| proven, all lists (exact) | 1.000 | 5.7-6.9 ms | 41-49 s | 821 MB |
| proven, 40 / 80 / 160 of 1,000 lists | 0.9505 / 0.9825 / 0.996 | 0.64 / 0.94 / 1.28 ms | | |
| pgvector HNSW m=16 efc=200, ef_search 40 / 80 / 160 / 320 / 640 / 1000 | 0.942 / 0.9745 / 0.9865 / 0.994 / 0.997 / 0.998 | 0.79 / 1.33 / 2.35 / 4.25 / 7.8 / 11.5 ms | 616 s | 3,905 MB |
| VectorChord vchordrq lists=1000, probes 40 / 80 / 160 (epsilon 1.9) | 0.949 / 0.980 / 0.994 | 1.59 / 3.32 / 6.54 ms | 151 s | 4,081 MB |

Verdict: keep. The exact answer costs about what HNSW charges for 0.996 and VectorChord for
0.994. In the library (no Postgres) Faiss HNSW is 2-3x faster than this kernel below 0.99 recall;
inside Postgres the order reverses, because pgvector's HNSW pays the buffer manager per hop and
this index reads a mapped file. That is an advantage of the hosting, not of the algorithm.
VectorChord ran with its documented cosine recipe and lists = sqrt(n); its docs suggest 2,000
lists at this size, not tried yet.

## P03: filters answered in the index

Index columns after the vector (int4, int8; here two expressions, `id % 100` and `id % 10`) are
stored beside the codes; a scan turns their quals into a bitmap and the search considers only
those rows. `WHERE id % N = 7 ORDER BY embedding <=> $1 LIMIT 10` on Cohere 1M, ground truth by
brute force over the rows that pass:

| | 1 row in 100 passes | 1 in 10 |
|---|---|---|
| filter, then sort (no vector index) | 1.000, 49.8 ms | 1.000, 202.6 ms |
| proven (exact) | 1.000, 1.44 ms | 1.000, 3.68 ms |
| pgvector HNSW, iterative scan, ef_search 200 | 0.950, 13.9 ms | 0.955, 3.13 ms |
| VectorChord, prefilter, probes 80 / 320 | 0.915, 5.5 ms / 0.989, 13.3 ms | 0.964, 4.3 ms / 0.993, 10.6 ms |

Verdict: keep, with two cautions. The filter here is uncorrelated with the vectors, and the other
two engines have no way to index it, so this compares designs more than tuning. And pg_pinecone
(October 2026) does store a filter column beside its codes; it was not run.

## P04: a row's whole life

Rows added after the build go to a delta in the index's pages (generic WAL); scans score it
exactly and merge. Vacuum sets a bit per dead segment row and marks dead delta records, so a
reused ctid is never returned for its old row. `engine/pg/sql/check.sql` compares index scans with
sequential scans after build, inserts, updates, deletes, vacuum, inserts into freed space, and
reindex, for both operators, unfiltered and with two filters: 0 of about 120 queries differ at
every step.

## P05: asking for a recall

At build, 200 indexed rows are used as queries; for 1, 2, 4, ... lists the index records the share
of the true 10 nearest found (the truth coming from its own exact mode). `SET proven.recall = r`
searches the fewest lists that reached r. On Cohere 1M's test queries: asked 0.90 / 0.95 / 0.99,
got 0.9295 / 0.974 / 0.9975 at 0.60 / 0.79 / 1.71 ms.

Verdict: keep, described as what it is: a measurement on the index's own rows, not a guarantee.
Queries unlike the rows, and rows added later, can do worse.

## C01: what the novelty critic took away (critics/01-novelty.md)

- Exact indexed kNN exists in Postgres for low dimensions (cube, PostGIS, mtree_gist), and
  pgvector's IVFFlat with every list probed is exact through an index at about a scan's cost. The
  claim that survives: the same top k as a sequential scan, for high-dimensional embeddings, at a
  fraction of its cost, from deterministic bounds.
- The pruning inequality is Faiss Panorama's (and FEXIPRO's before it). New here: int8 codes
  rather than float levels, two-sided bounds, rounding handled, and the hosting.
- The executor's recheck of inexact ORDER BY values is GiST's protocol (PostGIS, since 9.5).
  pg_turbovec sets the same flag for vectors but reports minus infinity and reorders an approximate
  candidate set; pg_pinecone's source considers the mechanism and declines it for want of a sound
  lower bound. This index is the one that supplies the bound.
- pg_pinecone stores one equality filter column beside its codes and is exact for narrow filters
  by rescoring every match. What is left to claim: exact at any selectivity, ranges, several columns.
- "One stream for exact and approximate" is not new (VA-file era onwards).
- A real inefficiency it predicted from reading the code: the executor releases the k-th row only
  after the index reports a bound at or above its distance, so a candidate list that ends too soon
  forces a second, larger search. Fixed by returning one row that was ruled out, with the k-th
  upper bound as its lower bound.
- A Postgres quirk to document: rows that pass through the reorder queue project an invalid
  `ctid`, so `SELECT ctid ... ORDER BY ... LIMIT` cannot be trusted with any recheck-ordered index.

## C02: what the method critic found (critics/02-soundness-and-fairness.md)

It could not break the bound's algebra. It did find:

- **A wrong-order bug** (also caught by `check.sql` the moment it existed): the scan kept one row
  past the k-th bound to let the executor stop, and reported that row's own bound. Rows a later,
  larger search returns are clamped up to the last value handed out, so a row could be handed out
  above its true distance and Postgres raised "index returned tuples in wrong order". Fixed: the
  closing row is given the k-th upper bound itself, which every row left out exceeds.
  `tests/exact.rs` now replays the read-on protocol and checks every value handed out.
- **A crash hole in the delta:** a page added by an insert whose WAL record never made it stayed
  behind as a zero page and every later insert failed. Fixed: an existing block past the delta's
  length is reused.
- **"Rigorous" was too strong.** `rho` was computed by cancellation, `half.next_up()` was not an
  upper bound, and one asserted constant (4e-6) covered all the f32 arithmetic, with a pessimistic
  count of about that size. Fixed: tail norms are summed from the far end, the upper bound takes
  two steps up, the constant is derived (2.9e-6 for eight levels) and set to 1e-5.
- **No magnitude domain.** Fixed: a build refuses data whose spread is outside 1e-12..1e12, a query
  too far for f32 bounds gets every row back unbounded, cosine indexes refuse vectors whose length
  pgvector's float4 arithmetic cannot handle, and the L2 tolerance has an absolute part for
  float4 underflow.
- `check.sql` never checked that the index was used (it does now), and the recall table scored a
  cosine index by raw L2 (it uses the index's metric now).

On the benchmarks: quoted numbers were single runs on a laptop in swap, proven was re-measured
more often than its competitors, the 100k HNSW build was serial (TOAST makes the heap look too
small for parallel workers), VectorChord had half its suggested list count at 1M, the filter
benchmark gave proven its predicates as index columns and the others no partial index, and the
index is stored twice (pages and cache file). The runs after this entry use one method for every
engine (the query set once untimed, three timed passes, the middle one quoted with all three
medians), parallel builds, VectorChord at 2,000 lists, and a filter comparison on real columns
that adds pg_pinecone, a b-tree, and a partial HNSW index.

## P06: the comparison as it stands (REPORT.md has the tables)

One method for every engine (the query set once untimed, three timed passes, the middle median),
parallel builds, VectorChord at 2,000 lists, pg_pinecone 0.13 added.

- Cohere 1M: proven exact 4.78 ms; 0.9825 / 0.996 in 0.85 / 1.28 ms. HNSW 0.9865 / 0.994 in 2.47 /
  4.69 ms. VectorChord 0.9905 / 0.997 in 3.56 / 6.89 ms. pg_pinecone 0.945 as calibrated in 1.06 ms,
  0.992 in 3.22 ms.
- OpenAI 500k x 1536 d: proven exact 4.66 ms (12.8 ms before the closing row and the LIMIT hint);
  0.987 / 0.996 in 1.35 / 1.84 ms. HNSW 0.9825 / 0.995 in 1.71 / 5.40 ms. VectorChord 0.982 /
  0.9905 in 2.38 / 4.75 ms. Below 0.97 the other two are level or ahead.
- Filters on real columns, 1M: one row in 100, proven exact 0.63 ms, pg_pinecone exact 31.8 ms,
  b-tree and sort 29.8 ms, a partial HNSW index 0.996 in 0.76 ms. One in 10: 2.68 ms, 110 ms,
  202 ms, 0.986 in 1.55 ms.
- LIMIT 100: proven exact 6.79 ms; HNSW 0.9904 in 7.91 ms; VectorChord 0.9906 in 8.31 ms.
- A filter the index has no column for: proven exact 15.0 ms; HNSW iterative 0.974 in 2.99 ms.
  Its worst case.
- Eight clients: proven at 0.9825 serves 3,385 queries a second (3.1x one client), HNSW at 0.9865
  1,636 (5.0x), VectorChord at 0.9905 1,254 (4.5x).
- In the library the engine crate is exact in 4.30 ms on Cohere 1M and reaches 0.9825 / 0.996 in
  0.67 / 0.99 ms; Faiss HNSW reaches 0.9765 / 0.993 / 0.997 in 0.34 / 0.64 / 1.23 ms.

Verdict: the exact mode and the in-index filters are what this has that the others do not, and
both hold up at 1M. Everything else is an inverted-file index with a good code, helped by not
paying the buffer manager.

## C03: the report against its log (critics/03-report-check.md)

Every latency and recall in the report's tables matched a log row. What did not: a build range
that left out the slowest build (117 s), a filter comparison that mixed two runs, "serves the most
queries" at unequal recall, VectorChord's size taken from the wrong index, pruning counts from one
mode beside a count from another, test coverage described more widely than the tests reach (none
runs at 768 or 1,536 dimensions), and in-process numbers with no log row. All corrected in
REPORT.md and engine/README.md; the engine crate's in-process numbers are now in log.tsv.

# Round 2

## E03: do queries need different numbers of lists?

Hypothesis: stopping per query, on what the scan has found so far, reaches a mean recall with
fewer rows than a fixed number of lists. Replayed exactly from the ground truth and the partition
(Cohere 1M, 1,000 lists; thresholds set on 500 queries, scored on the other 500).

- One-feature rules (next centroid against the nearest; against the k-th distance found; the
  bisector distance of the next list against the k-th distance) all scan *more* rows than a fixed
  count at equal mean recall, 1.2x to 2.2x: they keep going on hard queries, which lifts the worst
  decile's recall and costs the mean.
- The rule that should be optimal for a mean (stop when the expected recall gain per row, from a
  table over lists-so-far and bisector ratio, drops below a common level): 0.83x to 1.06x of fixed.
- The bisector bound is a certificate (every row of a list is on its side of every bisector). It
  lets an exact search skip 0.00% of lists.

Verdict: discard adaptive stopping; about 10% at best. And whole lists cannot be skipped with this
proof at 768 dimensions: measured, not just argued.

## C04: does the hill's score track wall time? (the proxy has to earn its keep)

Hypothesis: byte-equivalents read per row rank designs the way the compiled kernel's time does.
Test: seven level layouts scored on the hill and timed in `provenlab` (100k and 1M Cohere).

| first level | hill v1 (bytes) | 100k ms | 1M ms |
|---|---|---|---|
| 128,128,256,256 (default) | 181.8 | 0.62 | 4.72 |
| 96,96,192,384 | 168.3 | 0.87 | 4.91 |
| 192,192,384 | | | 5.27 |
| 256,256,256 | 297.8 | 0.65 | 6.82 |
| 64,64,128,256,256 | 168.0 | 1.40 | 8.58 |
| 384,384 | 425.5 | 0.76 | 9.40 |
| 32,32,64,... | 181.5 | 1.87 | |
| 16,16,32,... | 197.1 | 1.88 | |

Refuted. Bytes alone said a 64-wide first level beats the default by 8%; it is 2.3x slower at
100k and 1.8x at 1M. Fitting the times: a stage costs per-row work that does not depend on its
width (about 2 ns when it sweeps every row, 7-12 ns when it runs only on survivors: a cache miss
and a mispredicted branch), and a byte costs 0.0086 ns when the table fits in cache (100k) and
0.020 ns when it does not (1M). So survivors are the expensive thing, and bytes matter 2.3x more
at 1M than at 100k.

The scorer was repriced before any scout ran: each stage is charged
min(all rows x (bytes + DENSE), alive rows x (bytes + SPARSE)), under two price lists: cache
(240 / 1000 / 200,000 a fetch) and ram (60 / 350 / 75,000). Baseline: 506.24 and 255.64. Against
the kernel's order the cache list misplaces one adjacent pair of seven, the ram list two of six
(one inside timing noise; the other because the kernel cannot yet run a second level densely).
Every run now logs its raw components, so scores can be re-priced without re-running.

Verdict: keep the two-list scorer; an idea counts when it wins on both. Side finding for the
kernel: about half the time at 100k is per-row work around the dot product, not the dot product.
Timings were taken on a loaded machine (single runs at 1M); the ranks are what was used.

## Second reading (notes 06, 07)

- Closer prior work than the first critics found: Puello Fuentes & Namrud, "Calibrated, Certified
  Pruning for Partitioned Vector Search" (Zenodo, Nov 2026): int8 PCA head, per-level error and
  tail norms, a deterministic bound, a Lean proof. Exact mode 83.8 ms at 1M x 1536 on one thread.
  The bound's shape is no longer ours to claim; the speed and the Postgres integration are.
- PQR-Search (arXiv 2611.07579): exact with probability 0.99 per query from 1-bit codes, 1.49 ms
  on 1.34M x 768 (one Zen 5 thread, AVX-512), union bound over the k neighbours rather than the n
  rows. The price of determinism measured by someone else: about 4x.
- Certified skipping of whole groups: three 2026 sources tried and failed at 768-1536 dimensions,
  and PQR-Search proves a deterministic exact rule must probe every cell in its model.
- Approximate mode: the readers' ranked list is more lists with int8 centroid ranking, a
  calibrated one-feature stop, direction-aware second assignment (SOAR/RAIRS), sorted rows with a
  calibrated window. None is measured on our data yet.

## E04: what does proving cost in approximate mode? (lab/vec/e04_calibrated_tail.py)

Seen first in the kernel: exact search costs 4.8 ns a row at 100k, but the first 64 lists cost
9.7 ns a row. Hypothesis: the rows of the nearest lists are the ones most like the query, so the
proof bound dismisses fewer of them, and survivors are what is expensive.

Confirmed. In the 64 nearest lists (22,000 rows) 22.4% survive the first level, against 8.4% over
the table. Scaling the tail term by lam (no longer a proof: `lam * |A_rest| * rho`):

| lam | alive after level 1 | true neighbours kept |
|---|---|---|
| 1.0 (proof) | 22.4% | 1.0000 |
| 0.8 | 9.4% | 1.0000 |
| 0.6 | 2.9% | 1.0000 |
| 0.5 | 1.4% | 1.0000 |
| 0.4 | 0.65% | 0.9980 |
| 0.3 | 0.28% | 0.9775 |

(200 train queries.) Tail cosines between a row and its own 10 neighbours: median 0.21, 99th
percentile 0.54, 99.9th 0.67; yet nothing is lost at 0.5, because a neighbour is dismissed only if
its tail is that aligned *and* its head left it near the threshold.

On the hill (`--probes 64`, cost per row in play, cache and ram): proof 723 and 351; lam = 0.5
(`ideas/k_lam.py`) 517 and 255, kept 1.0000 on train and on test queries.

Verdict: keep, as the approximate mode's scan. One index, two readings of the same bytes: lam = 1
proves, lam < 1 is calibrated. A fitted lam with a stated miss rate is the next step (scout
`k_`). Not new as an idea: the Zenodo preprint of note 06 calibrates the same quantity.

## The machine went down (2026-11-27 23:30) and what changed

Nine scouts ran their own scripts side by side, outside the two-at-a-time limit that only the
scorer enforced, on top of another project's benchmark (a Docker VM holding 8 GB resident and
15 GB compressed). Swap filled the system disk and the laptop restarted. No results were lost
(nothing had been scored yet); the scouts' scratch files in /tmp were.

Since then every lab process goes through `lab/vec/job.py`: two jobs machine-wide, each killed
over 2.5 GB or 10 minutes or when the system disk drops under 4 GB free, none started under 8 GB
free. The scorers route themselves through it. Scouts run three at a time.

## K08-K12: the kernel, counted in instructions (engine/src/scan.rs, lab driver `provenlab`)

Wall time on this machine now swings 2x with the other project's load, so the lab driver reports
instructions retired per query (`proc_pid_rusage`, deterministic to 0.1%) and three counters from
the kernel itself: rows swept, rows that outlasted the first level, rows that outlasted all.
Cohere 100k, 316 lists, k = 10, instructions per query in thousands:

| step | exact | 64 lists (recall 0.980) | 64 lists, tail 0.5 |
|---|---|---|---|
| start of day | 8,678 | 4,504 | |
| K08 calibrated tail (`search_with(.., tail)`): the unread part weighed at `tail` x worst case | | | 3,003 |
| K09 rotate the query in f32 (16 running sums, FMA), rounding paid for in the guard | 7,761 | 3,566 | 2,205 |
| K10 pruning bar cached; last pass in f32 SIMD; rotation four rows at a time (NEON) | 6,604 | 2,763 | 1,583 |
| K11 first level four rows at a time: dots folded to one vector, `ld4` of the row numbers, one compare | 5,546 | 2,602 | 1,280 |
| K12 second level for all of a list's survivors in one branch-free loop | 4,257 | 1,914 | 1,224 |

What the counters showed, in order of surprise:
- Before reading a row a query spent 1.9M instructions, 40% of an approximate search: the
  768 x 768 rotation in f64. Now 0.6M. (f32 rounding bound: sqrt(dp) * gamma(d/16 + 18) * |a|,
  1.1e-4 |a| at 768-d, added to the guard: the price is 0.2 more rows handed to the host per
  query, 17.9 -> 18.1 on the same 500 queries.)
- LLVM would not vectorize the blocked rotation written three different portable ways (one was
  5x slower than the plain loop). Written with NEON intrinsics it is 1.7x faster than the plain
  loop. Explicit SIMD where it matters; portable fallbacks elsewhere.
- A row that outlasts the first level cost 200 instructions against 35 for a row that does not;
  now 108 against 22. In exact search 13.8% of rows outlast it (the hill's oracle threshold says
  8.4%: the real bar is loose while the first lists are read), 34.6% in the 64 nearest lists.
- With tail = 0.5 only 5.4% outlast it in the nearest lists, recall is unchanged (0.9803 on 300
  queries, 0.9804 on 500), and a search of 64 lists costs 1.22M instructions against 4.50M this
  morning: 3.7x.

Tests: the engine's six pass natively and, cross-compiled, on x86-64 (baseline and AVX2 level)
under Rosetta. x86 runs the portable fallbacks; their speed is not measured (no x86 machine).
Wall time, for what it is worth under load: exact 0.48 ms (0.58 before), 64 lists 0.13 ms at
tail 0.5 (0.30 before).

Verdict: keep all five. Not yet in the Postgres extension; 1M-row timings wait for a quiet machine.

## S5 (scout): certificates that fail only like a hash collision (notes/15-probabilistic.md)

Hypothesis: a tail certified with probability 1 - 2^-64 per pair (signs of a randomly rotated
block of coordinates, RaBitQ-style, exact Beta law) is much cheaper than the worst-case tail.
Result on the hill: 440.2 / 232.1 against the baseline's 506.2 / 255.6, and against the best
deterministic layout of the same family (481.4 / 255.4) only 9% better. At 2^-32: 421.6 / 206.7;
at PQR-Search's 0.01 per query: 388.1 / 183.0.

Verdict: discard as a default. In this design the head is deterministic and int8, and the price of
proving the tail is about 10%, not the 4x PQR-Search pays against one-bit codes. Kept as a note:
rotate a block, never the whole vector; the exact Beta law, not the sub-Gaussian bound.

## A1 (scout): how many lists, and how to find them (notes/16-routing.md)

Hypothesis: with cheap routing the best partition is much finer than sqrt(n).
Result on the second hill (rows-equivalent at recall 0.95 / 0.98 / 0.99; baseline 57,880 /
106,981 / 147,994): 16,000 lists 10,247 / 28,094 / 48,667; 64,000 lists with a graph over int8
centres 7,749 / 19,410 / 36,086. Rows scanned fall as lists^-0.5 at 0.98 with no saturation.
Ranked by distance on the 128 leading coordinates alone, 98% of true neighbours are among the
nearest 58 rows of the million: everything scanned beyond that is cell-boundary loss.

Verdict: keep, at the conservative end (see K15: real prices for a probe and a comparison are
several times the hill's, so 64 rows a list, not 16; a graph router only if ranking shows up).

## K13-K17: short lists in the kernel (format PROVEN02)

| step | what | effect (instructions per query, thousands) |
|---|---|---|
| K13 | sweep several short lists per call; a run's last rows folded into its last group of four | 1,600 lists at 100k: 1,564 -> 1,538 at 256 lists |
| K14 | exact search: nearest eighth of the lists first to set the bar, the rest in stored order as one sweep | survivors unchanged (14,560 vs 14,453); meant for memory-bound tables, to be timed at 1M when the machine is quiet |
| K15 | a list for every 64 rows; centres as int8 codes read by the row kernel; two-level k-means, then Lloyd's steps with each row compared against the centres of the 24 nearest groups | below |
| K16 | list ranking as its own four-at-a-time sweep, lists chosen by threshold instead of sorting pairs | 1M, 512 lists: 2,813 -> 2,277 |
| K17 | exact range search (`within`): fixed bar, every list in stored order | tested against brute force |

Cohere 1M in the kernel now (15,623 lists, tail 0.5, 300 queries, a loaded machine):
recall 0.968 from 256 lists (20,200 rows, 1.79M instructions), 0.985 from 512 (40,000 rows,
2.25M), 0.995 from 1,024 (81,000 rows, 3.25M); exact 29.6M instructions, 3.65 ms. This morning's
kernel needed 81,000 rows for 0.9818 and about 11M instructions.

What the counts say about prices: a centre compared costs about as much as a row read (18-20
instructions), a list probed about 250 on top of its rows (11 rows' worth), a survivor 108. The
hill charged 0.75, 2 and nothing. At 16 rows a list the ranking alone would cost 1.2M
instructions per query, more than the rows; hence 64.

Ranking the lists with unrounded query weights instead of int8 ones changes nothing (0.9683 /
0.9847 against 0.9680 / 0.9847): the int8 router is not what limits recall.

Build memory: rows are now encoded straight into the segment's bytes, so the build holds one copy
of the index (it held two: 2.7 GB at 1M).

Verdict: keep. Still to do: time at 1M on a quiet machine; the routing screen or graph (ranking
is 0.5M of 2.25M instructions at 0.98); the Postgres side.

## S3, S6, A2 (scouts): codes, the calibrated scan, second copies (notes 13, 19, 17)

- **Codes** (exact search; hill 440.6 / 222.0 against 506.2 / 255.6, -13%). The certifying slack is
  linear in a coordinate's relative error where MSE is quadratic, so the right allocation is one
  bit per doubling of variance: int8 for the first 16-32 coordinates, 4 bits after. A row's four
  numbers fit in 4 bytes instead of 16 (-13 on both scores, on its own). A row-scaled last byte
  takes host fetches from 15.1 to 10.3, for 264 bytes a row. Nothing else on the code side moved
  survivors by more than 10% (triangle form, orthogonal-part bound, box-and-sphere, sign bits,
  list residuals): the tail is 76% of the slack. Verdict: keep the 4-byte row numbers and the
  allocation as the next exact-mode change; the mixed 4-bit level needs timing first (by
  instruction count a nibble byte costs 2.5 int8 bytes).
- **Calibrated scan** (approximate search; hill at 64 lists 406.5 / 153.2 against 516.9 / 255.1
  for tail 0.5 and 723.3 / 351.4 for the proof; kept 0.9990). A first level of 160 sign bits of
  the row's residual to its list centre, 24 bytes a row, then int8 for the 2% that survive. That
  layout is MRQ's (PVLDB 2026); what is new is the calibration: rows stand in for queries, and
  conformal risk control sets one knob so the whole cascade loses at most a stated share of
  neighbours (0.001 asked, 0.0005-0.00125 seen on held-out queries). Verdict: keep as the next
  approximate-mode change; it is a kernel stage of its own (bits, not int8).
- **Second copies** (rows-equivalent at 0.95 / 0.98 / 0.99, 16,000 lists): one copy 10,247 /
  28,094 / 48,667; a quarter of the rows also stored in a second list (SOAR's rule, the rows that
  gain most) 7,686 / 18,004 / 32,611. 5% of copies give most of it (-27% at 0.98). Only one
  scanned copy in ten is a second sighting. Verdict: keep, at 5-10% copies, stored apart from the
  lists so an exact search never reads them.

## P07: the rebuilt index in Postgres, 100k rows (pgbench.py, same hour, a loaded machine)

Cohere 100k, one client, LIMIT 10, 200 queries, median ms. Index: 1,561 lists, build 4.4 s, 84 MB.

| recall | proven | pgvector HNSW (m=16, efc=200) |
|---|---|---|
| ~0.94 | 0.9375 at 0.33 | 0.9455 at 0.58 |
| ~0.975 | 0.9775 at 0.39 | 0.9735 at 0.93 |
| ~0.99 | 0.9910 at 0.47 | 0.9870 at 1.61 |
| ~0.997 | 0.9975 at 0.68 | 0.9950 at 2.77; 0.9985 at 6.78 |
| exact | 1.0000 at 0.62 | sequential scan 97.4 |

A later run on a quieter machine gave 0.987 at 0.21 ms from 128 lists. A single query repeated
takes 0.10-0.13 ms end to end, so on varied queries most of the time is no longer the index: it is
the executor fetching and detoasting the 18 candidate rows. Fewer candidates (the codes scout's
last byte; or, in approximate mode, handing over only the k best by the centre of their bounds)
is now worth more in Postgres than a faster scan.

`engine/pg/sql/check.sql`: 0 of 114-120 queries differ at every step of a row's life, both operators.
The proven indexes on the 1M and OpenAI tables were dropped with the old format and are not
rebuilt yet; the 1M comparison waits for a quiet machine.

## Q01: TIN-like queries over vectors (`==>`, engine/pg/src/vquery.rs)

The user's idea: "Person A AND Person B" over embeddings. The model is a text index's with vectors
for words: a row holds a vector or a set (`vector[]`), a term is a named vector, and a row has the
term when one of its vectors is within the query's radius of it. Terms combine as in TIN (AND and
juxtaposition, OR, AND NOT, `[a, b]`, ALL OF, AT LEAST n OF); TIN's other constructs are refused
by name. `faces ==> vquery('alice AND bob', 'people', 0.4)`; `vquery_l2` for Euclidean radii (the
measure is in the type, so the planner can only pair a query with an index that measures the same
way). Sets also order by their nearest member: `ORDER BY faces <=> $1`.

Each term is an exact range search in the kernel (`within`); rows whose upper bound is inside the
radius are returned as sure and skip the heap check, the rest are checked by the same function a
sequential scan runs. Answered as an index scan or as a bitmap Postgres can combine with others.

Checked (`check.sql`): 20 queries x 2 measures on 4,000 photos of 1-4 faces, after build, after
inserts and deletes, after vacuum: 0 differ from the heap's answer. On Cohere 100k: `a OR b`
(282 rows) 4.9 ms against 515 ms sequentially; with `AND id % 10 = 7` 2.7 ms; a query matching
19,522 rows 153 ms against 406 ms; one matching 92% of the table 969 ms against 681 ms (the
planner cannot yet tell: the operator's selectivity is a constant).

Verdict: keep. Known ceilings (marked in the code): with an ORDER BY the query is only checked
row by row on the heap; no selectivity estimate; a query built from a lookup table is a STABLE
function, so a sequential scan re-evaluates it per row unless it is bound once.

## S2 (scout): the basis and the centre (notes/12-transforms.md)

Hypothesis: PCA of the data on the data mean is not the best transform for certifying.
Refuted, globally: queries are distributed as rows, and the best non-orthogonal pair (balanced
truncation, which contains weighted Cauchy-Schwarz) reduces to PCA. A rotation trained on 400
queries memorises them (3.4% survivors on them, 14.3% held out). A query-aware head, a separate
query centre, block tail norms, per-query coordinate order: nothing (the tail is Gaussian with the
same energy profile in every row). List centring shortens the tail by about 1/rows-per-list and
never pays for its inner product.

What did help: choosing the first level's width per query (96 to 192 coordinates) from the
query's own tail norm, 466.7 / 246.4 against 506.2 / 255.6; and a 16-coordinate head local to one
of 32 classes, 495.1 / 252.7 (the class work is charged per query, so it pays more on larger tables).

Verdict: discard new bases. Keep one idea for the kernel: a query whose tail is heavy should read
its second level for every row in the sweep rather than for survivors one list at a time (the
kernel already knows the share that survive after its first lists). With this the bounds scout's
seeds (weighted Cauchy-Schwarz, block tail norms, box-and-sphere, triangle form) are all answered
by the codes and bases scouts, in the negative; that scout is not restarted.

## K18: in approximate mode, hand the host only the rows worth a visit

P07 showed that in Postgres most of a query's time is the executor fetching candidate rows, 18 of
them for 10 results. In a search that already drops rows without proof, a candidate is kept only
if its bounds, narrowed to a share of their width around their centre, still overlap the k-th
row's; the result closes with a row that was dropped with proof, under its own true bound.

Cohere 100k, 256 lists, tail 0.5, 1,000 queries:

| share of the bounds' width | recall | rows handed to the host |
|---|---|---|
| 1 (all that overlap) | 0.9894 | 18.3 |
| 0.5 | 0.9894 | 14.1 |
| 0.2 | 0.9894 | 12.1 |
| 0.1 | 0.9888 | 11.6 |
| 0 (the k nearest centres) | 0.9804 | 11.0 |

Verdict: keep, at 0.25. Every value handed out is still a true lower bound of its row, so the
executor's ordering never breaks; exact searches are untouched. Not yet timed in Postgres (the
machine had 7 GB of system disk left; the launcher refused to start jobs).

## A3 (scout): what the partition should optimise (notes/18-partition-objective.md)

Hypothesis: k-means' objective (rows near their centre) is not what a query pays for.
Headroom, measured: a query's true top 10 sit in 4.5 k-means lists on average; a router that knew
which would read 402 rows at recall 0.98, where ranking by centre reads 25,327. Partitioning the
exact 10-nearest-neighbour graph with METIS (100k rows) cuts fewer edges (54% against 65%) and
costs 49% *more* rows: parts stop being round, and a centre no longer finds them. Moving rows to
the list most of their neighbours are in: nothing.

What worked: k-means on each row *averaged with the rows that count it among their 10 nearest*
(three Lloyd rounds starting from plain k-means; queries and inserts still go to the nearest
centre). Rows-equivalent at 0.95 / 0.98 / 0.99 with 16,129 lists: 6,361 / 20,907 / 40,398 against
k-means' 10,497 / about 29,500 / 48,250. It stacks with second copies: 5,956 / 14,112 / 26,451 at
1.25 copies. The side matters: averaging a row with the rows *it* wants makes things worse (hubs).
With 20% of rows inserted after the build, three quarters of the gain survives (100k rows).

Verdict: keep, with second copies, as the next change to the build. Both halve the rows read at
0.98; in the kernel rows are now about 40% of an approximate query at 1M (rotation and ranking
the lists are the rest), so expect about a fifth off the whole.

All nine scouts launched in round 2 are accounted for: five kept (routing, codes, calibrated scan,
second copies, partition objective), two discarded (probabilistic certificates, new bases), and
two (tighter inequalities, group skipping) answered in the negative by the others' side
experiments and the second reading rather than run to the end.

## K19: the partition objective in the engine (engine/src/build.rs)

A3's rule, built into `partition`: after k-means, each row's 10 nearest rows on the 128 leading
coordinates (looked for in the 32 lists nearest its own), each row replaced by its mean with the
rows that count it among theirs, three weighted Lloyd's steps, rows placed by that mean.

Cohere 100k, 1,561 lists, kernel, 1,000 queries (tail 0.5):

| lists read | recall before | recall after |
|---|---|---|
| 64 | 0.9238 to 0.9324 | 0.9364 |
| 128 | 0.9677 | 0.9708 |
| 256 | 0.9894 | 0.9899 |

In rows at equal recall: about 15-20% fewer at 0.95, about 5% fewer at 0.98, nothing at 0.99.
22% of rows end up in a list that is not their nearest centre's (the scout saw 25%). Build 2.9 s
-> 4.8 s. Comparing rows with every centre instead of 24 of 40 groups' changes nothing (0.9407 vs
0.9401 at 64 lists), and searching 64 lists for a row's neighbours instead of 32 adds 0.4% at 64
lists for 3 s more.

This is less than the scout measured: on its 100k lab it had 25% fewer rows at 0.98 and 0.99
too, and on 1M (the hill's reading, through a graph router) 27% at 0.98. The reference code and
mine do the same thing step for step, so the difference is in how the result is read, not yet
found. Verdict: keep provisionally (it never loses, and helps most where lists are few); to be
re-read on 1M in the kernel when the machine allows, and removed if it is flat there, since it
costs build time.

## P08: Postgres again at 100k, with K18 and K19 installed (pgbench.py, 500 queries, back to back)

`check.sql` passes on the installed build (17 steps, 0 differing, both operators, sets and ==>).
Cohere 100k, one client, LIMIT 10, median ms; pgvector HNSW's numbers are within 2% of P07's, so
the machine was in the same state.

| recall | proven | pgvector HNSW | ratio |
|---|---|---|---|
| ~0.88 | 0.8822 at 0.149 | 0.8870 at 0.381 | 2.6x |
| ~0.94 | 0.9364 at 0.162 | 0.9446 at 0.586 | 3.6x |
| ~0.97 | 0.9696 at 0.177 | 0.9750 at 0.947 | 5.3x |
| 0.9896 | 0.9896 at 0.196 | 0.9896 at 1.612 | 8.2x |
| ~0.997 | 0.9976 at 0.237 | 0.9952 at 2.785 | 11.7x |
| exact | 1.0000 at 0.610 | | |

Against P07 an hour earlier, proven went from 0.39 to 0.18 ms at 128 lists while HNSW did not
move: handing the executor 12 rows instead of 18 (K18) was worth more than anything done to the
scan, as the single-query floor measurement said it would be. Exact search (0.61 ms) is now
faster than HNSW at recall 0.975. Build 6.5 s, 84 MB.

## P09: what inserting does (lab/vec/scratch/main/inserts.py; Cohere 100k: 90,000 built, 10,000 inserted one by one)

| | proven | pgvector HNSW |
|---|---|---|
| build on 90,000 rows | 10.3 s | 93.8 s |
| insert, per row | 0.048 ms | 2.99 ms |
| query before the inserts | 0.25 ms | 1.57 ms |
| query after the inserts (recall 0.994 / 0.991) | **10.2 ms** | 1.63 ms |

Inserting is 60x cheaper here and then costs it all back: the 10,000 new rows sit in a log that
every query scores row by row, in float. A tenth more rows makes a query 40x slower. This is the
scorecard's worst row; nothing else in it is a loss. Next: encode a row when it is inserted and
file it under its list, so a scan reads it as it reads any other row.

## K20 / P10: rows are encoded when they are inserted

P09's loss, fixed. `Segment::encode` gives an added row what the build would have given it: its
int8 codes and numbers in the segment's basis, and the list whose centre is nearest. (The row is
rotated in f32, as a query is; what that rounding can move it by is added to each level's error
and tail norm, so the numbers still bound it from the right side.) The delta's records hold that
instead of the vector (880 bytes instead of 3,090 at 768 dimensions), each backend lays them out
as the segment lays out its rows (`Extra`), and the scan reads both stores list by list with one
bar, one heap and the same proof. An index built empty has no basis yet and keeps vectors, as
before. Engine test: rows added after the build are found exactly, by top-k and by radius, under
L2 and cosine, with a row twice as far out as anything built. `check.sql`: 17 steps, 0 differing.

Cohere 100k: 90,000 built, 10,000 inserted one by one.

| | proven | pgvector HNSW | |
|---|---|---|---|
| build on 90,000 rows | 5.6 s | 93.8 s | 17x |
| insert, per row | 0.083 ms | 2.99 ms | 36x |
| query before the inserts | 0.238 ms | 1.57 ms | |
| query after (recall 0.993 / 0.991) | 0.222 ms | 1.63 ms | 7.3x |

(An insert was 0.048 ms when it only logged the vector, and 0.58 ms with the build's f64
rotation.) Known ceiling, marked in the code: a backend lays the delta out afresh whenever it has
grown, so a workload that queries between single inserts pays for that each time.

## E05: can whole groups of rows be proven out? (lab/vec/e05_group_skip.py)

Tested directly instead of resting on the literature. Rows grouped by k-means on the 128 leading
coordinates; a group's summary is its centre there with a radius (140 bytes) or a per-coordinate
box (264 bytes), its largest tail norm and its smallest |row|^2; the bar is each query's true
10th-nearest distance, the best a scan could ever have. Cohere 100k, 200 queries:

| rows a group | summary | groups skipped | rows skipped | median bound / bar (1.0 would skip) |
|---|---|---|---|---|
| 16 | ball | 4.6% | 0.32% | -0.09 |
| 16 | box | 6.4% | 0.58% | -0.22 |
| 64 | ball | 0.6% | 0.01% | -0.40 |
| 64 | box | 0.9% | 0.02% | -1.00 |
| 256 | ball | 0.6% | 0.00% | -0.62 |
| 256 | box | 0.8% | 0.00% | -1.63 |

The typical group's bound is not even positive: its radius on the leading coordinates and its
worst tail together allow an inner product larger than any row has. The few groups skipped are
near-empty ones. Verdict: discard, now on our own numbers; an exact search at these dimensions
reads something of every row.

## B02: in-process, against Faiss, 100k rows (baselines.py and provenlab, same hour, one thread)

Cohere 100k x 768 d, 500 queries, median ms. Faiss HNSW M = 32, efConstruction = 200 (build
22.3 s); IVF-RaBitQ FastScan with refinement, 1,264 lists; Panorama (the exact method nearest
ours). proven: 1,561 lists, build 4.8 s.

| recall | proven kernel | Faiss HNSW | Faiss IVF-RaBitQ + refine | Faiss IVF-Panorama |
|---|---|---|---|---|
| ~0.88 | 0.8822 at 0.071 | 0.8602 at 0.099 | 0.8940 at 0.272 | 0.8476 at 0.164 |
| ~0.93 | 0.9364 at 0.077 | 0.9244 at 0.170 | 0.9448 at 0.461 | |
| ~0.97 | 0.9696 at 0.089 | 0.9642 at 0.295 | 0.9712 at 0.852 | 0.9604 at 0.363 |
| ~0.99 | 0.9896 at 0.115 | 0.9880 at 0.528 | 0.9800 at 0.864 | |
| ~0.997 | 0.9976 at 0.165 | 0.9946 at 0.957; 0.9976 at 1.802 | | 0.9958 at 0.953 |
| exact | 0.498 | | | Panorama flat 1.377; IVF-Panorama 2.633 |

At this size the kernel is 2-3x faster than Faiss's HNSW below 0.97 recall, 4.6x at 0.99 and
11x at 0.9976, and its exact search (0.50 ms) is faster than HNSW at 0.988 (0.53 ms). This is
100k rows: a graph's cost grows with the logarithm of the table and a scan's faster, and at 1M
the last kernel measurement (before K18 and K19, on a loaded machine) was level with Faiss HNSW
at 0.98-0.995 rather than ahead. The 1M rerun is the open question.

## K21: second copies in the engine (format PROVEN03)

A2's rule, built: the rows that SOAR's loss says a second list serves best are stored again
under that list, laid out as rows are; a search of some lists reads a list's copies after its
rows (a row met twice is kept once), a search of every list never reads them. A copy shares its
row's bits (filters, vacuum) by way of the row it is a copy of.

Cohere 100k, 1,561 lists, kernel, 1,000 queries, tail 0.5 (recall / rows read / thousand instructions):

| lists read | no copies | 5% | 10% | 25% |
|---|---|---|---|---|
| 64 | 0.9364 / 4,749 / 747 | 0.9414 / 5,039 / 775 | 0.9443 / 5,336 / 795 | 0.9524 / 6,239 / 825 |
| 128 | 0.9708 / 9,435 / 889 | 0.9738 / 10,007 / 931 | 0.9749 / 10,589 / 951 | 0.9797 / 12,367 / 1,011 |
| 256 | 0.9899 / 18,786 / 1,144 | 0.9915 / 19,906 / 1,212 | 0.9918 / 21,045 / 1,245 | 0.9937 / 24,530 / 1,346 |

At equal recall the copies save about 7-10% of the rows and none of the instructions: reading
more lists reaches the same recall for the same work, without the 5-25% of extra index. The scout
measured 27-36% fewer rows at 0.98 (1M rows, 16,000 lists, a graph router).

Verdict: built, off by default (`BuildOptions::copies = 0`). Two of the three partition ideas
from the second hill (this and K19) give a third or less in the kernel of what the hill showed;
the one that reproduced fully is the plain one, more and shorter lists. Being re-read on 1M.

## K22: the partition ideas on 1M rows, in the kernel

Cohere 1M, 15,623 lists, 500 queries, tail 0.5, in-process (recall / rows read / thousand
instructions / median ms on a loaded machine):

| lists read | K19 partition, no copies | K19 partition, 10% copies |
|---|---|---|
| 128 | 0.9444 / 10,479 / 1,496 / 0.151 | 0.9516 / 12,173 / 1,569 / 0.168 |
| 256 | 0.9672 / 20,736 / 1,775 / 0.196 | 0.9720 / 23,996 / 1,898 / 0.235 |
| 512 | 0.9836 / 41,051 / 2,309 / 0.321 | 0.9864 / 47,325 / 2,525 / 0.358 |
| 1,024 | 0.9938 / 81,070 / 3,341 / 0.509 | 0.9952 / 93,096 / 3,737 / 0.628 |

Before K19 (300 queries): 0.9680 from 256 lists, 0.9847 from 512. So on 1M the partition
objective does nothing, and at equal recall the copies save 2-3% of the instructions for 10%
more index. Neither of the two ideas that looked best on the second hill survives the kernel at
the size they were measured at. (The hill read both through a graph router whose cost falls with
the number of lists returned; the kernel ranks every centre whatever is read.)

Where the time goes at 1M (512 lists, 0.32 ms): 1.26M cycles for 2.31M instructions. A list read
costs about 1,750 cycles for its 64 rows, 27 a row for 22 instructions: the scan is waiting for
memory. The 512 lists are 4.7 MB scattered over 144 MB, and nothing tells the machine where the
scan goes next. So at this size the levers are bytes a row and telling the machine in advance,
not rows or instructions.

Against Faiss HNSW in-process on 1M (measured in round 1 on a quieter machine): 0.9765 at 0.34 ms,
0.993 at 0.64 ms. The kernel now: 0.9836 at 0.32 ms, 0.9938 at 0.51 ms.

## K23: 1M in the kernel: what was removed, what was added

Same 500 queries, same build otherwise (recall / rows read; build time):

| lists read | with K19's partition step | without it |
|---|---|---|
| 128 | 0.9444 / 10,479 | 0.9422 / 10,183 |
| 256 | 0.9672 / 20,736 | 0.9676 / 20,123 |
| 512 | 0.9836 / 41,051 | 0.9824 / 39,871 |
| 1,024 | 0.9938 / 81,070 | 0.9924 / 78,801 |
| build | 78.5 s | 32.1 s |

K19 is discarded and its code removed: a tenth of a point of recall for 3% more rows and a build
2.4x as long. (At 100k it had looked like 15-20% fewer rows at 0.95; part of that was the
two-level k-means catching up with flat k-means at low recall.)

Choosing the lists to read by a cut from a sample of the centres' scores, made exact among the
few that pass: 2,309k -> 2,180k instructions at 512 lists. Kept.

Reading ahead. Back to back on 1M (median ms at 256 / 512 / 1,024 lists):

| | 256 | 512 | 1,024 |
|---|---|---|---|
| no read-ahead | 0.193 | 0.308 | 0.493 |
| next batch's rows asked for, into the first-level cache | slower than none (0.228 / 0.362 / 0.647 in an earlier run) | | |
| the head of the run after next only, second-level cache | 0.191 | 0.288 | 0.480 |
| next batch's rows, second-level cache | 0.182 | 0.256 | 0.427 |

Kept: the last, for segments whose first level is over 32 MB (on 100k rows it only adds
instructions). 18% more instructions, 13-17% less time: at this size the scan waits for memory,
as the cycle counts said. The machine's own read-ahead does not catch on within runs of 64 rows.

Exact search on 1M (before the read-ahead, which it does not use): 3.97 ms, 31.1M instructions,
3.5% of rows past the first level, 17.5 rows to the host.

Cohere 1M in the kernel now, tail 0.5, a loaded machine: 0.9676 at 0.18 ms, 0.9824 at 0.26 ms,
0.9924 at 0.43 ms; build 32-41 s. Faiss HNSW in round 1 on a quieter machine: 0.9765 at 0.34 ms,
0.993 at 0.64 ms, 0.997 at 1.23 ms (not rerun: it needs 4 GB the machine does not have now).

## P11: the final build installed (format PROVEN03), 100k

`check.sql`: 17 steps, 0 differing. Cohere 100k, 500 queries, median ms: 0.8652 at 0.152,
0.9290 at 0.165, 0.9688 at 0.185, 0.9896 at 0.213, 0.9980 at 0.273, exact 0.617; build 4.2 s.
Without K19's partition step the low-recall points are 1-2 points lower than P08's at the same
number of lists (0.8822, 0.9364), the high ones unchanged: that step helped small tables at low
recall only, and was removed for doing nothing on 1M.

## K24: where a query's time goes on 1M rows (timers in the scan, then removed)

Cohere 1M, 512 of 15,623 lists, tail 0.5, mean of 500 queries, before any of the changes below
(0.29 ms a query):

| part | us | share |
|---|---|---|
| rotating the query (768 x 768, float32) | 28 | 10% |
| ranking 15,623 centres (2.25 MB of int8) | 22 | 8% |
| choosing the lists and ordering them | 30 | 10% |
| the rows (39,871 of them, first level and on) | 208 | 72% |

So at this size a third of a query is spent before a row is read, and a row costs 5.2 ns: 21
cycles for 28 instructions, which is a scan waiting for memory (144 bytes a row).

## K25: sketches. One sign bit a coordinate, read before the first level (kept)

Hypothesis (the calibrated-scan scout's, note 19, and MRQ's layout): in approximate mode the
first thing read for a row does not have to prove anything, so it should be the fewest bytes that
estimate the row's distance well, and one sign bit a coordinate does that better per byte than
int8.

Built: for every row, the signs of its 192 leading rotated coordinates taken about its list's
centre (as the scan decodes the centre), and four 16-bit numbers; sixteen rows to a 512-byte
block, the bits transposed so one `tbl` instruction looks up four coordinates for sixteen rows
(Faiss FastScan's and RaBitQ's layout). 32 bytes a row plus padding to whole blocks per list: the
index grows from 845 to 881 bytes a row. The estimate is
`<A, centre> - |centre|^2/2 + kappa <A, s> + base`: the first two are what ranking the lists
computed, `<A, s>` is 48 table lookups, and `base` holds everything about the row that no query
changes (which is why the query's tables are built once a query and not once a list, although
the signs are about each list's own centre). Rows whose estimate plus an allowance reaches the
bar have their first level read (asked for when found, read after the batch's sketches); the
rest of the scan is unchanged, and a search that proves never reads a sketch.

Two things had to be found out with a numpy replica (`lab/vec/scratch/main/sk_check.py`, 200
queries, 256 lists, the true bar):

1. **The scale has to be the unbiased one.** My first kappa was the regression of the offset on
   its signs (least error over all queries). It reads true neighbours low by 2.3 of its own
   standard deviations: for a query sitting where the row is, kappa <r, s> must be |r|^2, and the
   regression gives |r|^2 cos^2. With kappa = |r|^2 / |r|_1 (RaBitQ's choice) the neighbours'
   error is centred (+0.2 sd) and half as many rows pass at equal kept: 1.6% of rows at kept
   0.998 against 2.75% at 0.9957.
2. **Per-coordinate weights do not help** (1.86% against 1.61% passed at kept 0.998), so the
   sketch is plain signs. 128 bits pass twice as many rows (3.5%), 256 bits 20% fewer (1.29%).

The allowance. Two unknowns: the sketch's own error, sd = eps x (the query's distance from the
list's centre), and the inner product past coordinate 192, which for true neighbours is
0.19 +- 0.12 of its bound T. First rule: 1.5 sd + 0.5 T. A new test on 64-dimension data made me
look again: there the sketch covers every coordinate, T is zero, and 1.5 sd is all a row gets
(the test turned out not to lose anything to it, but the rule had no reason to be right there).
Final rule: `0.2 T + 2 sqrt(sd^2 + (0.125 T)^2)`, two deviations of the two errors together,
scaled by `tail` like the levels' rule. On 100k rows at 64 / 256 / 512 lists: 2.5 deviations lose
nothing and pass 871 / 1,391 / 1,620 rows a query; 2 lose 2 neighbours in 10,000 and pass
596 / 848 / 939; 1.5 lose 8 to 14 in 10,000 and pass 457 / 604 / 650.

Result, kernel, same binary with and without sketches, each query's best of 7 passes (the machine
was shared and single passes moved by 30%; `provenlab --passes 7`), median ms (kcycles):

| Cohere 1M, lists read | recall | first level only | sketches first |
|---|---|---|---|
| 128 | 0.9422 | 0.120 (509) | 0.104 (449) |
| 256 | 0.9676 | 0.160 (683) | 0.127 (556) |
| 512 | 0.9824 | 0.240 (1,009) | 0.165 (720) |
| 1,024 | 0.9924 | 0.392 (1,609) | 0.243 (1,047) |
| 2,048 | 0.9970 | 0.694 (2,800) | 0.397 (1,660) |

Recall is the same to four digits. On 100k rows it is a wash (0.065 / 0.073 / 0.084 / 0.102 /
0.132 ms at 32 to 512 lists against 0.065 / 0.073 / 0.084 / 0.103 / 0.138; recall lower by 0.0002
at three of the five points): the first level fits in cache there, and the sketch kernel costs as
many instructions a row as the int8 one (about 28: 15 for the lookups, 6 for the four numbers and
the comparison, the rest padding and per-list work). At 1M the sweep costs 1.8 ns a row against
5.2, and what is left of a 512-list query is: sketches 73 us, rotation 26, ranking centres 20,
choosing lists 14, later levels 20, the rows that pass 6.

Faiss HNSW on the same data (round 1, a quieter machine, one pass): 0.9765 at 0.34 ms, 0.993 at
0.64, 0.997 at 1.23. So at 1M the kernel is now 2 to 3 times faster than Faiss's HNSW at equal
recall, where a day ago it was level at 0.98.

Not done: sketches for rows added after the build and for second copies (they are read at the
first level); an x86 kernel (pshufb); the sweep is not used there.

## K26: tried beside it

| change | result | verdict |
|---|---|---|
| Choosing lists: one pass that keeps `order` in stored order, selection on bare integer keys, no sort but the seeds', the sampled cut up to a quarter of the lists | 30 -> 14 us at 512 lists, 49 -> 20 at 1,024 | kept |
| Ranking only the lists of the groups nearest the query (the two-level k-means' groups, enough to hold 4 lists per list read, at least an eighth of all) | recall 0.9174 / 0.9392 / 0.9532 / 0.9862 at 128 / 256 / 512 / 1,024 lists against 0.9420 / 0.9674 / 0.9824 / 0.9924; ranking 22 -> 11 us | discarded and removed: the nearest lists are not in the nearest groups (the same thing that kept whole lists from being ruled out) |
| Four running sums instead of one in the sketch kernel | no change: the kernel is bound by its instruction count, not by that chain | kept (harmless) |
| Batches of 256 / 2,048 / 8,192 rows instead of 512 | 770 / 765 / 901 kcycles against 717 at 512 lists | 512 stays |
| A half-float basis, widened on the fly (half the bytes to pull through the cache; micro-benchmark, not built) | rotation 23.9 -> 19.5 us at 768 d, 98 -> 79 at 1,536 | discarded: 4 us is not worth a certificate ten times looser (the stored basis would be orthonormal to 1e-3, not 1e-6) |
| Rotating 1, 2 or 8 rows of the basis at a time, or asking ahead for them | 31, 31, 28 us against 23 for four rows; no gain from asking ahead | four rows stay |
| Sketch of 256 bits | 2.4x fewer rows pass, recall lower by 0.001 at the same allowance, 8% more instructions | 192 stays (not settled: a noisy machine) |

## P12: sketches in Postgres (format PROVEN04), and the 1M comparison at last

The build no longer holds the vectors: `ambuild` writes them to a temporary file of Postgres's
(`OpenTemporaryFile`: its temporary tablespace, its `temp_file_limit`, removed at the end of the
transaction however it ends) and maps it for the engine, and the two extra copies of the finished
segment are gone (one made to align it, one to append the filter columns). A 1M x 768 build held
3.1 GB of vectors and up to three copies of a 0.9 GB segment; now it holds the segment once and
0.5 GB of leading coordinates. That is what let the 1M tables be indexed on this machine.

`check.sql`: 17 steps, 0 differing, three true checks.

Cohere 100k, 500 queries, median ms, same hour (pgvector 0.8.7 HNSW m 16, ef_construction 200):

| | recall in ms |
|---|---|
| proven, 32 / 64 / 128 / 256 / 512 / 1,024 lists | 0.8652 in 0.149, 0.9288 in 0.163, 0.9686 in 0.183, 0.9894 in 0.195, 0.9978 in 0.228, 0.9996 in 0.315 |
| proven, exact | 0.647 |
| HNSW, ef_search 20 / 40 / 80 / 160 / 320 / 640 / 1,000 | 0.8870 in 0.408, 0.9446 in 0.615, 0.9750 in 0.985, 0.9896 in 1.688, 0.9952 in 2.895, 0.9984 in 5.159, 0.9992 in 7.097 |

(P11, the build before: 0.9896 in 0.213, 0.9980 in 0.273.) Build 4.0 to 8.5 s over three builds,
87 MB.

Cohere 1M, one session, each index prewarmed, one untimed pass and the median of three timed
ones (pass medians within 3% of each other for every row but HNSW's first):

| | recall in ms |
|---|---|
| proven, 32 / 64 / 128 / 256 / 512 / 1,024 lists | 0.8502 in 0.175, 0.9030 in 0.183, 0.9410 in 0.202, 0.9674 in 0.253, 0.9826 in 0.292, 0.9926 in 0.381 |
| proven, exact | 3.56 |
| proven, `proven.recall` 0.90 / 0.95 / 0.99 asked | 0.9410 in 0.229, 0.9674 in 0.257, 0.9926 in 0.377 |
| pgvector HNSW, ef_search 10 / 20 / 40 / 80 / 160 / 320 / 640 / 1,000 | 0.8162 in 0.355, 0.8958 in 0.478, 0.9474 in 0.706, 0.9754 in 1.198, 0.9882 in 2.114, 0.9964 in 3.823, 0.9978 in 7.02, 0.9992 in 10.4 |
| VectorChord (2,000 lists, epsilon 1.9), probes 10 / 20 / 40 / 80 / 160 / 320 | 0.8200 in 0.350, 0.8862 in 0.523, 0.9344 in 0.877, 0.9664 in 1.684, 0.9868 in 2.982, 0.9954 in 5.837 |
| pg_pinecone, calibrated / 0.05 / 0.1 / 0.2 / 0.5 of the index | 0.9488 in 0.975, 0.9678 in 1.376, 0.9894 in 2.939, 0.9986 in 6.212, 1.0000 in 13.06 |

HNSW's numbers are a little better than round 1's on the same index (0.9745 in 1.33 then), so
the machine was not holding it back. proven's build: 146.8 s in Postgres (the kernel's part is
about 45 s; the rest is reading 1M toasted vectors), 858 MB. Its first run, before the others,
gave 0.186 / 0.204 / 0.225 / 0.252 / 0.294 / 0.400 ms and 3.56 exact.

Eight clients, 300 queries each: proven at 1,024 lists (recall 0.9947) 8,025 queries a second,
HNSW at ef_search 160 (0.9893) 1,999, proven exact 600.

The system disk went from 9 GB free to 6 during the 1M build and back to 7: a watchdog stood
ready to stop Postgres under 5.

OpenAI 500k x 1,536 d, same procedure (proven and VectorChord in one run; HNSW in that run and
again on its own):

| | recall in ms |
|---|---|
| proven, 32 / 64 / 128 / 256 / 512 / 1,024 lists | 0.8580 in 0.386, 0.9152 in 0.428, 0.9572 in 0.487, 0.9788 in 0.562, 0.9932 in 0.672, 0.9990 in 0.816 |
| proven, exact | 3.38 |
| VectorChord, probes 10 / 20 / 40 / 80 / 160 / 320 | 0.8502 in 0.335, 0.9054 in 0.449, 0.9438 in 0.689, 0.9702 in 1.172, 0.9832 in 2.110, 0.9912 in 4.141 |
| pgvector HNSW, ef_search 40 / 80 / 160, today (pass medians) | 0.9512 in 0.84-1.86, 0.9794 in 1.76-5.01, 0.9920 in 3.25-9.31 |
| pgvector HNSW, round 1 (a quieter machine) | 0.959 in 0.93, 0.9825 in 1.71, 0.992 in 2.63, 0.995 in 5.40 |

Build 103.5 s, 804 MB. HNSW's passes did not settle today in either run (its 3.9 GB index and the
table's pages share a 4 GB buffer pool, and the machine was short of memory): round 1's numbers
are the fair ones for it. Below recall 0.9 VectorChord is level with proven or a little ahead
(0.8502 in 0.335 ms against 0.8580 in 0.386): at 1,536 dimensions a proven query costs about
0.33 ms before it reads a row (rotating the query alone is 0.1 ms in the kernel, and the executor
detoasts a dozen 6 KB vectors to check the candidates). Above 0.94 proven is 1.4 to 6 times
faster than VectorChord and 2 to 6 times faster than HNSW's round-1 numbers.

x86-64 under Rosetta: 9 tests pass (the sketches are built and parsed there but not read).

## P13: what had not been remeasured with sketches (Cohere 1M unless said)

Filters, an expression of the row's id kept in the index (proven) or checked by the other
engines' own means (HNSW: iterative scan; VectorChord: prefilter), 200 queries:

| one row in 10 passes | recall in ms |
|---|---|
| proven, 256 / 512 / 1,024 / 2,048 / 4,096 lists | 0.9220 in 0.388, 0.9620 in 0.462, 0.9870 in 0.581, 0.9965 in 0.803, 0.9990 in 1.190 |
| proven, exact | 3.84 |
| pgvector HNSW, ef_search 40 / 200, iterative | 0.9245 in 1.73, 0.9565 in 2.92 |
| VectorChord, probes 20 / 80 / 320, prefilter | 0.8085 in 0.675, 0.9410 in 1.829, 0.9870 in 6.730 |

| one row in 100 passes | recall in ms |
|---|---|
| proven, 256 / 512 / 1,024 / 2,048 / 4,096 lists | 0.7515 in 0.336, 0.8565 in 0.352, 0.9385 in 0.389, 0.9810 in 0.447, 0.9975 in 0.526 |
| proven, exact | 0.90 |
| pgvector HNSW, ef_search 40 / 200, iterative (best of the two scan limits) | 0.9480 in 19.8, 0.9530 in 14.3 |
| VectorChord, probes 20 / 80 / 320, prefilter | 0.5865 in 1.215, 0.8355 in 2.612, 0.9670 in 7.348 |

A bug found on the way: with one row in 100 passing, 4,096 lists took 6.2 ms where exact took
1.1. The read-ahead (K-series) asked for every row of the next lists, 47 MB a query, when a
sparse filter reads a row or two of each. It is off under a sparse filter now; the numbers above
are after that.

LIMIT 100, 300 queries: proven 0.9215 in 0.912 ms, 0.9604 in 0.999, 0.9845 in 1.134, exact 6.06;
pgvector HNSW 0.9511 in 4.03 (passes 2.9 to 7.7), 0.9792 in 13.6, 0.9909 in 26.3.

Inserts, 10,000 rows one at a time into an index built on the rest:

| | build | a row | query after (256 lists / ef_search 160) |
|---|---|---|---|
| proven, 100k | 3.6 s | 0.086 ms | 0.9933 in 0.212 ms |
| pgvector HNSW, 100k | 95.6 s | 3.48 ms | 0.9917 in 1.950 ms |
| proven, 1M | 160.6 s | 0.133 ms | 0.9693 in 0.257 ms (0.9674 in 0.253 on a fresh build) |

HNSW on 990,000 rows was not built for this (ten minutes and several GB the machine did not
have); its 1M insert cost is not measured.

Eight clients on 100k rows at recall 0.990: proven 18,218 queries a second, HNSW 2,387.

## K27: an x86 kernel for the sketches, and their width chosen by the spectrum

The sketch sweep on pshufb (the same sixteen-entry table lookup), compiled into builds for
x86-64-v2 and up, with `fma` matching the plain code's rounding in that build. As x86-64-v3 under
Rosetta: the kernel keeps exactly the rows the plain loop keeps, and the guessing searches of the
test go through it. Nothing is timed there; Rosetta's timings would say nothing.

OpenAI's 1,536-dimension embeddings showed the sketch's width cannot be a constant. Variance past
a coordinate (a 50k-row sample):

| past coordinate | 128 | 192 | 256 | 384 | 512 | 768 | 1,024 | 1,280 |
|---|---|---|---|---|---|---|---|---|
| Cohere 768 | 28.7% | 16.5% | 8.3% | 1.6% | 0.5% | | | |
| OpenAI 1,536 | 42.5% | 31.7% | 24.4% | 15.3% | 10.0% | 4.1% | 1.5% | 0.4% |

With 192 bits on OpenAI 500k a third of the variance is out of the sketch's sight and its
allowance lets most rows through: 58% pass at 32 lists, 14% at 512. Kernel, best of 5:

| lists | 192 bits | 384 bits | 512 bits |
|---|---|---|---|
| 32 | 0.8586 in 0.209 ms | 0.8586 in 0.180 | 0.8582 in 0.171 |
| 128 | 0.9568 in 0.285 | 0.9568 in 0.210 | 0.9556 in 0.199 |
| 512 | 0.9932 in 0.407 | 0.9930 in 0.311 | 0.9914 in 0.293 |

Kept: the build takes the fewest coordinates (in 64s) that leave at most 18% of the variance
past them: 192 on Cohere (unchanged), 384 on OpenAI (56 bytes a row; the index grows from 1,665
to 1,692 bytes a row).

Also seen, not acted on: of the kernel's 0.138 ms before a row is read at 1,536 dimensions, 0.1
is rotating the query; and Cohere's last 256 coordinates hold 0.5% of the variance (OpenAI's
last 256, 0.4%). Not storing codes for them, and not rotating into them, would take 29% off
Cohere's index and a third off its rotation for bounds wider by about (0.04)^2; the certificate
for a basis that is not square needs writing first.

OpenAI 500k in Postgres with the 384-bit sketch (rebuilt: 139.5 s, 817 MB), VectorChord in the
same run:

| | recall in ms |
|---|---|
| proven, 32 / 64 / 128 / 256 / 512 / 1,024 lists | 0.8580 in 0.365, 0.9152 in 0.384, 0.9572 in 0.419, 0.9786 in 0.513, 0.9928 in 0.556, 0.9986 in 0.722 |
| proven, exact | 3.46 |
| VectorChord, probes 10 / 20 / 40 / 80 / 160 / 320 | 0.8502 in 0.356, 0.9054 in 0.496, 0.9438 in 0.786, 0.9702 in 1.351, 0.9832 in 2.220, 0.9912 in 4.343 |

(With 192 bits: 0.9572 in 0.487, 0.9932 in 0.672.) Level with VectorChord at 0.85, ahead from 0.9
up. Cohere 100k rerun on this build: 0.9894 in 0.187 ms, 0.9978 in 0.218, exact 0.626;
`check.sql` 17 steps, 0 differing.

Checked while writing up: scoring per-list residual sign codes from one table a query, with the
centre folded into numbers kept per row, is what the RaBitQ library does too (Faiss's
IndexIVFRaBitQFastScan builds a table for every list it probes). Not ours.

## P14: HNSW on OpenAI settled; TOAST measured; the machine at its limit

pgvector HNSW on OpenAI 500k, run first on a freshly started server, passes within 5% of each
other from ef_search 40 up:

| ef_search | 10 | 20 | 40 | 80 | 160 | 320 | 640 | 1,000 |
|---|---|---|---|---|---|---|---|---|
| recall | 0.8164 | 0.9010 | 0.9512 | 0.9794 | 0.9920 | 0.9960 | 0.9984 | 0.9988 |
| median ms | 0.442 | 0.542 | 0.892 | 1.396 | 2.297 | 4.400 | 7.465 | 10.683 |

Better than round 1's (0.9825 in 1.71, 0.992 in 2.63), so these replace them. proven on the same
table (P13/K27): 0.8580 in 0.365, 0.9152 in 0.384, 0.9572 in 0.419, 0.9786 in 0.513, 0.9928 in
0.556, 0.9986 in 0.722: ahead of HNSW at every point, by 2.1x at 0.95, 2.7x at 0.98, 4.1x at
0.992, 10x at 0.998.

What TOAST costs (`lab/vec/storage.py`): the executor checks a dozen candidates a query against
the heap, and a 768-float vector is TOASTed by default, so each check is a lookup in the TOAST
index and two chunk fetches. Cohere 100k copied into two fresh tables, each with only a proven
index, 500 queries, median of three passes:

| vector column | 32 lists (recall 0.8652) | 256 lists (0.9894) | exact |
|---|---|---|---|
| TOASTed (the default) | 0.154 ms | 0.192 ms | 0.596 ms |
| inline (`SET STORAGE PLAIN`) | 0.121 ms | 0.160 ms | 0.573 ms |

32 us a query, a fifth of an approximate query's time, for one ALTER TABLE before loading; the
table is no larger (390 MB against 400). pg_vectorsearch's README gives the same advice for the
same reason. Not measured at 1,536 dimensions, where a vector is four chunks and still fits a
page inline: that needs a 3 GB copy of the OpenAI table and a rebuild the machine had no room for.

Not run: pgvector's partial indexes and pg_pinecone's filter modes against the new build (they
need a proven index on the 1M table with real columns), and HNSW's insert cost on 1M (a
990,000-row HNSW build). The watchdog stopped Postgres at 4 GB free while the first of these was
building; the script then restarted the server for the next step without a watchdog (its loop
had exited), which I caught and stopped by hand. Every heavy job today has left about 1 GB more
in swap that does not come back while the other processes sit idle: the system disk went from
11 GB free to 5 over the day. Nothing heavy should run until that is freed.

A prior-art search on the system's claims is in the report ("What is new, and what is not"). It
found certified exclusion on GPUs (CertEx, Lychee, Zarc: October and November 2026) and a
Postgres competitor not yet measured (pg_vectorsearch).

## P15: inline storage at 1,536 dimensions (a 100k-row subset of OpenAI 500k)

`lab/vec/storage.py openai-500k 100000`, recall against the index's own exact search of the
subset, a 1 GB buffer pool (the machine had no room for more):

| vector column | 32 lists (recall 0.8954) | 256 lists (0.9918) | exact |
|---|---|---|---|
| TOASTed | 0.334 ms | 0.392 ms | 1.121 ms |
| inline | 0.293 ms | 0.342 ms | 1.074 ms |

41 to 50 us a query. On the 500k table that would put the 32-list point near 0.32 ms against
VectorChord's 0.356; not run there.

pg_vectorsearch: cloned to `/Volumes/ExternalData/repos/_ext/pg_vectorsearch` (commit b7cef3d)
and configured with meson; the install step was refused by the session's permission check,
rightly, since I had asked the user about it and not had an answer. Not built, not loaded.

## K28: no codes for coordinates that hold no variance (kept)

Hypothesis: Cohere's last 256 rotated coordinates hold 0.5% of the variance (K27's table). Coding
them costs a third of the index and a third of every query's rotation, to tighten bounds by
about (0.04)^2.

The certificate for a basis that is not square. With B the stored rows, y = B b and
b_out = b - B'y, the identity <a, b> = <B a, y> + <a, b_out> is exact for any B. If
|B B' - I| <= kappa then |b_out|^2 <= |b|^2 - (1 - kappa)|y|^2, the same for the query, and
|<a, b_out>| <= |a_out| |b_out| + kappa |B a| |y|. So a row's rho for each level takes in
|b_out|, the query's length past a level takes in |a_out| (with the f32 rotation's rounding
counted against what was seen), the final bounds get |a_out| times the last level's rho, and
kappa is now |I - B B'| over the stored rows (the same number as before when B is square). A row
encoded at insert time gets the same treatment. Nothing else in the scan changed.

The build leaves out trailing coordinates holding under 0.6% of the variance (`BuildOptions::rest`),
never inside the first level: Cohere keeps 512 of 768, three levels instead of four. Test: codes
for half the coordinates of the test data, both metrics, every bound holds and the search is
exact; the rest of the suite runs with the default cut. As x86-64 too.

Cohere 100k, kernel, best of 5:

| | all 768 coded | 512 coded |
|---|---|---|
| bytes a row | 902 | 622 |
| 32 / 128 / 512 lists, ms (recall 0.8652 / 0.9686 / 0.9978 both) | 0.064 / 0.084 / 0.130 | 0.053 / 0.072 / 0.119 |
| rows to the host, approximate | 12.3 | 13.1 |
| exact, ms | 0.431 | 0.432 |
| rows to the host, exact | 18.1 | 24.3 |

In Postgres (a 1 GB buffer pool): index 61 MB (was 87; HNSW 391), 0.8652 in 0.137 ms, 0.9288 in
0.147, 0.9686 in 0.157, 0.9894 in 0.177, 0.9978 in 0.205, 0.9996 in 0.287, exact 0.596 (was
0.150 / 0.160 / 0.171 / 0.187 / 0.218 / 0.312 and 0.626). `check.sql`: 17 steps, 0 differing.

Kept as the default. The cost is in exact search: six more rows a query for the executor to
check, which the shorter rotation pays for at 768 dimensions. Not rebuilt on the 1M or OpenAI
tables (no room on the machine today); indexes built before this are read correctly as they are.

## P16: the current build beside the others on 100k rows (what fits the machine)

Cohere 100k, one run, a 1 GB buffer pool (every index here is under 420 MB), 500 queries, median
of three timed passes, all within 3% of each other.

| | recall in ms |
|---|---|
| proven, 32 / 64 / 128 / 256 / 512 / 1,024 lists | 0.8652 in 0.130, 0.9288 in 0.138, 0.9686 in 0.151, 0.9894 in 0.167, 0.9978 in 0.196, 0.9996 in 0.248 |
| proven, exact | 0.590 |
| pgvector HNSW, ef_search 10 / 20 / 40 / 80 / 160 / 320 / 640 / 1,000 | 0.7980 in 0.264, 0.8870 in 0.361, 0.9446 in 0.537, 0.9750 in 0.877, 0.9896 in 1.527, 0.9952 in 2.608, 0.9984 in 4.632, 0.9992 in 6.462 |
| VectorChord, probes 10 / 20 / 40 / 80 / 160 / 320 | 0.8472 in 0.174, 0.9202 in 0.229, 0.9656 in 0.395, 0.9858 in 0.654, 0.9944 in 1.120, 0.9962 in 1.969 |

With a filter on a real column that one row in 100 passes (200 queries):

| | recall in ms |
|---|---|
| proven (the same index, the column in it), 512 / 1,024 lists / exact | 0.9660 in 0.129, 0.9965 in 0.142, 1.0000 in 0.160 |
| pgvector HNSW, a partial index built for this one value, ef_search 40 / 100 | 0.9990 in 0.137, 1.0000 in 0.190 |
| pg_pinecone, its filter column, default | 1.0000 in 3.307 |
| b-tree on the column, then sort | 1.0000 in 1.325 |

proven is ahead of HNSW and VectorChord at every recall measured. Under the filter it is level
with a partial HNSW index, which serves that one value and nothing else (a value per index), and
8 and 20 times faster than the two that, like it, serve any value. The 1M versions of the filter
comparison against the current build were not run (no room on the machine).

pg_vectorsearch's published 1M numbers (Tiger Data's announcement), for the record since it
could not be built here: index 280 MB, built in about 3 minutes; p50 3 ms at recall 0.95 and
9 ms at 0.99 on a 4 GiB, 2-vCPU instance; 9 and 15 ms on 2 GiB. Dataset and dimension not
stated; the table does not fit those machines' memory. Not comparable with a laptop that has
everything cached. Its index is smaller than ours (one bit a coordinate, the rest read from the
heap).

## P17: the 1M and OpenAI tables on the current build, and the 1M filter comparison

Run with a 1 GB buffer pool under `lab/vec/scratch/main/guarded.sh`, whose guard ends the script
if the system disk loses 400 MB or swap use grows by 400 MB. It never fired: free disk went from
5.7 to 6.6 GB over the four steps. So the day's swap growth came from the 4 GB buffer pool being
filled, not from the 1M jobs (a build now holds about 1.2 GB), and these runs were safe all along
with a smaller pool. proven reads its index through its own mapped file, so the pool's size does
not touch its numbers; the partial HNSW indexes (391 and 39 MB) and pg_pinecone's (130 MB) fit.

Cohere 1M, rebuilt: 92.7 s (was 146.8), 597 MB (was 858).

| lists | 32 | 64 | 128 | 256 | 512 | 1,024 | exact |
|---|---|---|---|---|---|---|---|
| recall | 0.8502 | 0.9030 | 0.9410 | 0.9674 | 0.9826 | 0.9926 | 1 |
| median ms | 0.169 | 0.179 | 0.208 | 0.250 | 0.297 | 0.378 | 3.71 |

Recall identical to the build with every coordinate coded, times within 3% of it (0.175 / 0.183 /
0.202 / 0.253 / 0.292 / 0.381, exact 3.56): at 1M the shorter rotation is a smaller share of a
query than at 100k, and exact search pays 4% for the extra rows it hands over.

Cohere 1M with a real filter column (table `cohere_1m_f`), 200 queries:

| one row in 10 passes | recall in ms |
|---|---|
| proven, 256 / 512 / 1,024 / 2,048 / 4,096 lists, exact | 0.9220 in 0.405, 0.9620 in 0.461, 0.9870 in 0.582, 0.9965 in 0.777, 0.9990 in 1.158, 1 in 3.61 |
| pgvector HNSW, a partial index for the one value (100k rows), ef_search 40 / 100 / 400 | 0.9570 in 0.618, 0.9860 in 1.192, 0.9985 in 3.559 |
| pg_pinecone, filter column | 1.0000 in 93.3 |
| b-tree, then sort | 1.0000 in 166.7 |

| one row in 100 passes | recall in ms |
|---|---|
| proven, 1,024 / 2,048 / 4,096 lists, exact | 0.9385 in 0.374, 0.9810 in 0.426, 0.9975 in 0.505, 1 in 0.990 |
| pgvector HNSW, a partial index for the one value (10k rows), ef_search 40 / 100 / 400 | 0.9775 in 0.350, 0.9950 in 0.613, 0.9995 in 1.785 |
| pg_pinecone, filter column | 1.0000 in 26.1 |
| b-tree, then sort | 1.0000 in 23.4 |

Against an index built for that one value: ahead at one in 10 (1.3x at 0.96, 2x at 0.987, 3x at
0.999), and about level at one in 100 (the partial index is 18% faster at recall 0.98, proven
faster from 0.995 up and exact in 0.99 ms where the partial index needs 1.79 for 0.9995).

OpenAI 500k, rebuilt: 83.0 s (was 139.5), 669 MB (was 817).

| lists | 32 | 64 | 128 | 256 | 512 | 1,024 | exact |
|---|---|---|---|---|---|---|---|
| recall | 0.8580 | 0.9152 | 0.9572 | 0.9788 | 0.9932 | 0.9988 | 1 |
| median ms | 0.331 | 0.351 | 0.376 | 0.414 | 0.493 | 0.644 | 3.54 |

10-19% faster than the build before (0.365 / 0.384 / 0.419 / 0.513 / 0.556 / 0.722): at 1,536
dimensions the rotation the cut removes is a large share of a query. The 32-list point is now
ahead of VectorChord's nearest (0.8502 in 0.356, measured earlier the same day with a 4 GB pool,
which its 4.1 GB index needs).

Still not measured: HNSW's insert cost on 1M (its build needs about 4 GB of memory at once).

The rest of the 1M table on the current build (same guard, 1 GB pool; free disk unchanged):
eight clients at 1,024 lists (recall 0.9947) 8,983 queries a second (8,025 on the build before;
HNSW 1,999 at 0.9893); LIMIT 100: 0.9215 in 0.847 ms, 0.9604 in 0.940, 0.9845 in 1.072, exact
5.81; 10,000 single-row inserts into an index built on 990,000 rows: 0.139 ms a row, and a
256-list query after them 0.283 ms at recall 0.9697 (0.264 before them).

## P18: OpenAI 500k, proven and VectorChord in one run (1 GB pool, guarded)

| | recall in ms (pass medians) |
|---|---|
| proven, 32 / 64 / 128 / 256 / 512 / 1,024 lists | 0.8580 in 0.331 (0.33 / 0.33 / 0.34), 0.9152 in 0.346, 0.9572 in 0.368, 0.9788 in 0.412, 0.9932 in 0.498, 0.9988 in 0.666 |
| VectorChord, probes 10 / 20 / 40 / 80 / 160 / 320 | 0.8502 in 0.442 (0.30 / 0.44 / 0.45), 0.9054 in 0.423, 0.9438 in 0.651, 0.9702 in 1.314, 0.9832 in 1.729, 0.9912 in 3.357 |

VectorChord was faster here than in the 4 GB session at 20 probes and up (0.496 / 0.786 / 1.351
/ 2.220 / 4.343 then) and slower at 10 (0.356 then), where its passes disagree. Taking its better
median at each setting (0.356, 0.423, 0.651, 1.172, 1.729, 3.357): at recall 0.85 the two are
within noise of each other (proven 0.331 at 0.8 points more recall; one VectorChord pass was
0.30), and proven is ahead from 0.9 up: 1.2x at 0.91, 1.8x at 0.95, 4.2x at 0.98, 6.7x at 0.992.
The other project's container was running on one core throughout.

Not run: HNSW's insert cost on 1M. A fair measurement needs its 3.9 GB index in a 4 GB buffer
pool, which is the configuration that grew swap, and the machine had about 5 GB reclaimable with
another session at work.

## P19: inline storage on the full OpenAI 500k table (partly measured)

`lab/vec/storage.py openai-500k`, 1 GB pool, guarded. The inline copy: 0.283 ms at 32 lists
(recall 0.8580), 0.380 at 256 (0.9788), exact 3.31. The original, TOASTed table an hour earlier
with the same pool: 0.331, 0.412, 3.48. So 48 and 32 us a query, in line with the 100k subset
(41-50), and at recall 0.858 the index on an inline table is at 0.283 ms where VectorChord's
medians were 0.356 and 0.442.

What is missing is the control. The TOASTed copy made in the same run read three times slower
than the original (0.93 ms at 32 lists, 6.2 exact): autovacuum was working through the freshly
loaded 4 GB table while it was timed. I added a VACUUM before timing and reran; that run was
ended by the guard when swap use grew 490 MB (another session was busy on the machine), so there
is no clean copy-against-copy pair at 500k. The copies were dropped.

## P20: skipping the executor's recheck for rows already in their place (discarded)

Hypothesis: every row the index returns carries proven bounds on both sides, and Postgres takes
`xs_recheckorderby` per row. A row whose bounds overlap no other returned row's is in its final
position whatever its exact distance is, so the executor need not compute it, which at 1,536
dimensions is a 6 KB TOAST fetch a row.

Built in the extension (bounds compared in the operator's units, rounded outwards; not for
sets or `==>`). `check.sql` passed all 17 steps with it. But counting in the kernel on Cohere
100k: 0.7 of the 13.2 rows a 256-list search returns qualify, and 0.7 of 24.3 in an exact
search. The bounds (about +-0.009 on the squared distance) are wider than the gaps between
neighbours, so nearly every interval overlaps another. No measurable change in query time.

Discarded and removed: under 3 us a query for a rule in the hand-off that would be easy to get
wrong later. It would pay only with bounds several times tighter (a finer last level), which
costs index bytes.

## P21: a second prior-art search, and pgvector IVFFlat on 100k

Three more searches (the executor's lossy-ordering protocol used by vector indexes; exact search
on CPUs from compressed codes; one index for exact and approximate). What they changed in the
report's account of what is ours:
- `proven.tail` is Panorama's epsilon (1 is the exact Cauchy-Schwarz bound, less prunes more).
- Choosing widths from the eigenvalue curve is in Chiang's September 2026 preprint.
- pg_turbovec already runs a quantized Postgres index with no vectors in it through
  `xs_recheckorderby`; it hands the executor minus infinity instead of a bound.
- pgvector's documentation confirms its exact search is never an index scan (with every list
  probed "the planner won't use the index").
What is left as not found: a proven-exact index scan in Postgres, estimate-then-prove in one
index, and boolean queries over vector sets.

pgvector IVFFlat (316 lists), Cohere 100k, 1 GB pool: 0.7356 in 0.405 ms, 0.8418 in 0.692,
0.9238 in 1.204, 0.9678 in 2.190 (passes within 3% for these four); 0.9912 in 3.99 and 0.9992
in 15.4 with passes that disagree. Index 392 MB, built in 9.7 s. The machine was disturbed from
about the fifth setting on: proven, run after it, read 0.39-0.72 ms where every other run that
day gave 0.13-0.25, so that run's proven rows are not used and IVFFlat's last two points are
not either. On its four clean points IVFFlat is slower than HNSW at equal recall and 14 times
slower than proven at 0.968 (0.151 ms).

## P22. HNSW's insert cost at 1M, tried again; two security fixes

After a restart the machine had 16 GB free and 1.5 GB of swap, so `inserts.py hnsw 10000
cohere-1m` was run with a 4 GB pool and 4 GB of maintenance memory under a guard. Swap grew 3 GB
during the build of the 990,000-row graph and the guard stopped it (disk 14.3 GB free). The
number is still not measured: the build does not fit beside the rest of what this laptop runs.

A review of the committed code found two faults, both fixed: the `vquery` parser recursed once per
parenthesis with no limit, so a query of 100,000 nested parentheses would overflow the backend's
stack (now an error past 64 levels); and `proven_recall` / `proven_prewarm` opened any index for
any caller (they now require SELECT on the index's table). `check.sql` checks both and passes.

## P23. pg_vectorsearch (PRISM) measured; a third prior-art search

Built from source (b7cef3d, release, native), installed in the benchmark Postgres, added to
`pgbench.py` as `prism` (`vec32_cosine_ops` on the pgvector column, `prism.nprobe` swept) and to
`storage.py`. One session each with proven, 1 GB pool, other work using 2-3 cores throughout.
Cohere 1M: build 55 s, 240 MB; 0.8620 in 0.306 ms, 0.9108 in 0.427, 0.9422 in 0.554 (auto),
0.9542 in 0.625, 0.9792 in 1.002, 0.9928 in 1.718, 0.9980 in 3.112, 0.9992 in 5.686. proven in
the same session: 0.8502 in 0.178, 0.9030 in 0.186, 0.9410 in 0.200, 0.9674 in 0.225, 0.9826 in
0.271, 0.9926 in 0.381, exact 4.435. So 1.7x at 0.85 to 4.5x at 0.993 in proven's favour; PRISM's
index is 2.5x smaller than proven's pages and its build 40% shorter. Cohere 100k: 400 lists, auto
nprobe 10, 24 MB in 2.7 s; inline storage takes PRISM from 0.266 to 0.165 ms at 0.91 and from
0.505 to 0.434 at 0.986 (proven 0.185 -> 0.148 at 0.989), so TOAST does not explain the gap.

The third search (exact index scan in Postgres; boolean queries over named vectors; certified
bounds under float32 bases) found SimSeQL (2012, "videos where Obama and Bush appear" as a join of
range queries) and Facebook Unicorn's `(nn :radius)` inside a boolean query language (2020): the
`==>` claim in REPORT.md is narrowed to a set column in Postgres with proved dismissal. Also new
to the notes: Errpedia (arXiv 2611.22474), which finds every tested "exact" k-NN library returns a
wrong top 10 on some float edge case; proven's exactness is the sequential scan's answer under
pgvector's own float4 arithmetic, not exact rational arithmetic, and has not been run on Errpedia.

## P24. pgvectorscale (StreamingDiskANN) measured

Built from source (3ae6fcc, pgrx 0.16.1 installed beside 0.20.1 under `XDG/pgrx-0.16`; macOS
needs `-C link-arg=-undefined -C link-arg=dynamic_lookup`), added to `pgbench.py` and
`storage.py` as `diskann`. Its parallel build at 100k gave recall 0.891 at the defaults against
0.954 built serially, so pgbench builds it serially. Cohere 1M, one session with proven: build
1,440 s, 651 MB; 0.9386 in 1.77 ms, 0.9708 in 3.00 (defaults), 0.9880 in 4.16, 0.9942 in 6.45,
0.9978 in 11.8, 0.9998 in 28.0. proven in the same session 0.9410 in 0.187 ... 0.9926 in 0.364,
exact 3.55: 9.5x at 0.94 to 17x at 0.994. Inline storage does not change it much; the graph walk
(about 4,000 buffer hits a query) is the cost. In memory it is slower than pgvector HNSW; the
larger-than-memory regime it was designed for is not tested here.

## P25. Live writes: rows added later are folded into the index; the build's memory

The question was what stops a team switching to proven from what they run. The first answer was
writes. Rows inserted after the build were encoded and filed under their lists (P10), but each
backend kept its own copy of every one of them and laid the whole copy out again whenever it had
grown, and only a REINDEX merged them into the segment. `lab/vec/livewrites.py` (index on the
first half of the rows, the second half inserted one at a time with a query after every 10, then
eight clients inserting at once) showed it on Cohere 100k: a query between inserts took 0.57 ms
with 6,800 rows added and 5.3 ms with 34,000, growing with the delta.

Now:

- `Segment::encode` also gives the row its sketch. `Extra` keeps the sketches. A scan reads any
  number of batches of added rows (`search_also` takes a slice).
- `Segment::fold` plans a segment with the same basis, steps, centres and lists: each list's
  rows that are kept, then each batch's. Its rows get sketches; nothing is encoded again, so every
  bound is the one the rows already had. Test: two batches, a fifth of the built rows and a
  quarter of the added ones left out, L2 and cosine: exact top 10 over the rows kept, every bound
  holds, the folded rows' sketches are read by a guessing search.
- In Postgres the cache file becomes the built segment with the delta's first `folded` bytes
  folded in and every row vacuum removed left out, named by (generation, folds). The pages stay
  as they were (built segment, dead bits, delta log), so a node without the cache makes it again
  from them. Vacuum folds whenever it removes rows (so no cache holds a removed row and backends
  no longer need the dead bits at all), and in its cleanup. An insert folds when the unfolded rows
  pass both 10,000 and a sixteenth of the folded ones (GIN's pending list is flushed the same
  way), and `proven_fold(regclass)` folds on demand (needs MAINTAIN). Folds take turns on a lock
  on block 0, as GIN's cleanup does. Each backend keeps the unfolded records in batches, each at
  most half the size of the one before, so it lays out only the newest rows again.
- `check.sql` adds an explicit fold, an insert that folds, and vacuum removing folded rows: 0
  differ at every step. A folded cache deleted from disk and made again from the pages answers as
  the sequential scan does (21 queries, with and without a filter column).

Cohere 100k (50,000 built, a query after every 10 inserts, 64 lists):

| delta | query between inserts, before | after |
|---|---|---|
| 6,800 | 0.567 ms | 0.268 ms |
| 13,600 | 1.782 | 0.352 |
| 20,400 | 3.019 | 0.392 |
| 27,200 | 4.280 | 0.367 |
| 34,000 | 5.312 | 0.395 |

Afterwards (no inserts between queries) 0.151 ms against 0.277 at recall 0.9597, exact 0.727
against 1.023. Eight clients insert 13,500 to 14,800 rows a second (16,400 before; a fold costs
the insert that does it about 0.1 s at this size). One run gave 2,770 rows a second; repeated with
less other load on the machine it gave 13,475, and a separate eight-client test 14,700.

Cohere 1M's first 400,000 rows (200,000 built, 184,000 inserted with a query after every 10, then
16,000 by eight clients; 256 lists): insert 0.10 ms, query between inserts 0.54 to 0.61 ms
throughout (p99 1.3 to 1.9 ms), eight clients 10,500 rows a second. The grown index against the
same rows indexed afresh (REINDEX, 36.8 s):

| lists | grown | reindexed |
|---|---|---|
| 128 | 0.9613 in 0.237 ms | 0.9440 in 0.191 ms |
| 256 | 0.9853 in 0.306 | 0.9727 in 0.240 |
| 512 | 0.9957 in 0.448 | 0.9920 in 0.309 |
| exact | 2.211 ms | 2.519 ms |

At equal recall the grown index is 7 to 8% slower (0.306 against about 0.285 ms at 0.985); its
lists hold twice the rows the build gave them, so the same number of lists finds more. Queries
between inserts take about twice what the same queries take afterwards; not separated here is how
much of that is the up to 25,000 unfolded rows (no sketches) and how much the inserts' effect on
the caches. The full 1M run (500,000 built, 484,000 inserted) was stopped twice by the guard
before its build finished: once for swap, once for the system disk, with swap at 9.3 GB and still
growing from other work after Postgres had stopped.

The build's memory. A Postgres backend's footprint counts the shared buffers it touches, so it
was measured outside Postgres (`lab/vec/kernel` `buildmem`, the vectors a read-only map as in the
extension, the footprint read every 50 ms). Cohere 100k: the build as it was peaked at 667 MB;
with the leading coordinates kept as int8 on the rows' steps (as the first level codes them;
they were f32 for the partition) and the assignment's score matrix held to about a million
floats (it was 4,096 rows by every candidate list, in each of up to ten threads), 390 MB; built
into a map of a file, as the extension now does, 287 MB. Cohere 1M into a file: 772 MB, of which
579 MB is the segment's own dirty pages in the file (which the system can write out rather than
swap); about 170 bytes a row and some 200 MB of buffers are the build's own. The old build was
not run on 1M (it would have pushed this machine into swap); by the same parts it holds the
segment (579 MB), the f32 coordinates (512 MB) and up to 490 MB of scores. The extension also no
longer keeps a hash map of rows by id (a sort, 4 bytes a row) and no longer copies the built
bytes into a second file. Recall is unchanged: the kernel on Cohere 100k at 64 / 128 / 256 / 512
lists gives 0.9258 / 0.9704 / 0.9896 / 0.9980 against 0.9288 / 0.9686 / 0.9894 / 0.9978 before,
with the same instructions a query (769 against 774 thousand at 64 lists, 1,339 against 1,334 at
256).

Postgres, old extension against new, alternately (old, new, old, new; Cohere 100k, 500 queries,
1 GB pool, the same loaded machine): at 64 / 128 / 256 / 512 lists 0.177 / 0.195 / 0.220 / 0.257
and 0.177 / 0.194 / 0.219 / 0.252 ms old, 0.176 / 0.196 / 0.218 / 0.260 and 0.181 / 0.200 /
0.222 / 0.257 ms new; exact 0.812 and 0.786 old, 0.811 and 0.800 new. No change beyond the runs'
own spread. All of them are 15 to 30% above the scorecard's (0.151 ms at 0.969 then), which was
measured with less other work on the machine.

## P26. A page-count model of an index that does not fit in memory (started)

The question: with the indexes on disk rather than in memory, does proven keep its lead? Rather
than download Cohere 10M (about 47 GB of training files), count the 8 KiB pages each query reads
on 1M rows and model a cache of a given size over them. The kernel gained a `pages` feature
(`touched()`: the bytes a search read; nothing at all without the feature, and the plain build's
instructions a query are unchanged: 765 thousand at 64 lists, 1,321 at 256, on Cohere 100k).
`provenlab --pages` writes them out; `lab/vec/pages.py` gets the other engines' pages from
Postgres's buffers (`pg_buffercache_evict_all` before each query, the buffers it filled after).

proven, Cohere 1M, pages a query: 613 at 64 lists (recall 0.907), 780 at 128 (0.945), 1,023 at
256 (0.969), 1,377 at 512 (0.986), 1,890 at 1,024 (0.994); about 275 of each are the list
centres. A 20-query trial of `pages.py` on Cohere 100k: HNSW about 1,000 index pages a query at
ef_search 40 (recall 0.98) and 8,800 at 640; pgvectorscale 2,300 to 7,000 index pages and 30 to
300 table pages for its rescoring; proven's table and TOAST pages about 40 a query. The 1M run of
the other engines was stopped three times by the guard while other work grew the laptop's swap by
3 GB in two minutes; the work moves to a cloud machine (`lab/vec/cloud/`).

## P27. proven and pg_proven move to their own repositories (2026-12-02)

The kernel (`engine/`) and its lab (`lab/vec/kernel/`) are now
[devanshuDesai/proven](https://github.com/devanshuDesai/proven) (`lab/` there), and the Postgres
extension (`engine/pg/`) is [devanshuDesai/pg_proven](https://github.com/devanshuDesai/pg_proven),
which takes the kernel as a Git dependency pinned to a revision. Both public, both with their
files' history (git filter-repo). This repository keeps the benchmarks against other indexes, the
datasets' preparation, the research and the cloud setup, which now clones both at pinned commits.
Checked: `proven`'s tests pass and its lab builds from the new repository; `pg_proven` built and
installed from its repository passes `sql/check.sql` (0 differing queries at every step). Paths in
the entries above are as they were.

The work also moved from the laptop to a cloud machine (2026-12-02): Ubuntu 24.04, x86-64, 4
cores, 15 GB, no swap. `lab/vec/cloud/setup.sh` had never run on Linux; four of its steps failed
and were fixed (commit 4ac59fa). ftp.postgresql.org and sh.rustup.rs were not reachable, so
Postgres now comes from GitHub's mirror of the release tag when the tarball cannot be fetched,
and rustup-init from static.rust-lang.org. The preinstalled Rust (1.97) was too old for cargo-pgrx
0.20.1 (it needs 1.99.1), so the step updates the stable toolchain. The engines were pinned by
7-digit hashes, which `git fetch` cannot fetch by name; they are now full hashes. And initdb
refuses to run as root, so `pg.sh`, as root, runs the server as a system user `vecbench`. The
dataset came from assets.zilliz.com, which the environment's network had to allow. Every step then
passed: Postgres 18.7, the four engines at the commits measured, pg_proven and the kernel's tests,
`provenlab-plain` and `provenlab-pages`, the Python environment, and both tables loaded (1M rows
in 39 s). pgvectorscale's serial build took 2,932 s here (1,440 s on the laptop). The container
restarted once, during that build; everything on disk survived, Postgres recovered from its WAL
(the table still had 1,000,000 rows), and only that build was lost and rerun.

## P26, continued: the page-count model, on the cloud machine (2026-12-03)

Counted on Cohere 1M, 1,000 queries a setting (not the 300 planned: the model trains on one half
and tests on the other, and 500 a half fill the cache better).

proven's segment pages (`provenlab-pages`, 15,627 lists, built in 46 s): 607, 771, 1,007, 1,355
and 1,863 a query at 64 to 1,024 lists (the laptop's 500 queries gave 613 to 1,890), recall
0.9036, 0.9438, 0.9697, 0.9858 and 0.9947. In Postgres (pg_proven) the same probes give 0.9037 to
0.9948, with 13 table pages and about 37 TOAST pages a query for its rescoring, and its metapage.
The segment is 74,224 pages (580 MB).

Postgres's engines (`lab/vec/pages.py`), index pages a query and recall:

| engine | settings | recall | index pages | table + TOAST pages |
|---|---|---|---|---|
| HNSW | ef_search 40 to 640 | 0.9384 to 0.9968 | 1,000 to 10,598 | 39 |
| VectorChord | probes 10 to 320 | 0.8199 to 0.9943 | 251 to 4,885 | 39 |
| PRISM | nprobe 10 to 160 | 0.8549 to 0.9948 | 127 to 1,714 | 133 to 181 |
| pgvectorscale | list 50/rescore 25 to 400/400 | 0.9379 to 0.9981 | 2,706 to 17,000 | 119 to 1,219 |

VectorChord's 320-list setting was added (`pages.py --only`) because 160 lists reached only
0.9867, short of the 0.99 comparison. Index sizes in pages: HNSW 499,961, VectorChord 526,345,
PRISM 30,788, pgvectorscale 83,336; table 6,384, TOAST 500,000, TOAST index 5,486.

`lab/vec/pagemodel.py`: a cache of C holds the pages the first 500 queries read most; the other
500 count their misses. Two problems found while writing it, both fixed:

1. 500 queries do not fill a cache of 1 GB or more for the list indexes (40 to 55%). Left empty
   ("strict"), every list index then misses 40 to 60 pages a query at 1 and 2 GB, mostly table
   and TOAST pages that a longer run would have cached. First fix tried: spread the unused budget
   evenly over all the engine's pages. That under-credits an index that would fit (proven at
   1 GB still missed 25 list pages a query, though its 580 MB segment fits), because the 4 GB of
   TOAST takes most of the share. Kept: give the unused budget to one kind of page at a time
   (index, table, TOAST index, TOAST), the kind whose pages the first half read most often first.
2. The first version held every page set as Python strings, and two runs at once were killed for
   memory. It now reads one setting at a time and holds pages as integers (3 GB at most).

Batched reads were first modelled for proven only. VectorChord and PRISM are list indexes too and
could do the same, so the model now gives all three that option; the graph walks stay synchronous.

Results (filled variant; `results/pagemodel/cohere-1m-filled.md`, and `-strict.md`), misses a
query at recall 0.95 for 0.25 / 0.5 / 1 / 2 GB: proven 125 / 52 / 16 / 12; HNSW 946 / 811 / 626 /
368; VectorChord 73 / 61 / 55 / 43; PRISM 102 / 41 / 36 / 25; pgvectorscale 1,832 / 669 / 39 /
29. At 0.99: proven 151 / 53 / 15 / 12; HNSW 3,602 / 2,992 / 2,173 / 1,126; VectorChord 72 / 61 /
55 / 43; PRISM 135 / 49 / 40 / 27; pgvectorscale 4,309 / 1,653 / 130 / 89.

So: proven keeps and widens its lead over HNSW at every cache size, and over pgvectorscale until
pgvectorscale's 651 MB graph fits. It does not keep it over the other list indexes in a cache
smaller than its segment: at 0.25 GB VectorChord and PRISM miss fewer pages, and at 0.5 GB PRISM
does. From 1 GB it misses the fewest, and what it still misses are the TOAST pages of the 13 rows
it rescores. With synchronous reads (80 µs each), the I/O wait at 0.5 GB is about 4 ms for
proven, PRISM and VectorChord alike, 3 to 20 times the processor time each needed in memory. The two
levers for proven: issue all its list reads at once (modelled: 0.2 to 0.7 ms on NVMe), and cut the
TOAST reads of its rescoring. Next: check the model under a real cap (a cgroup memory limit),
then a 10M dataset. The REPORT has the tables.

## P28. An adversarial review of the page-count model, and its fixes (2026-12-03)

An outside model (gpt-6.2-sol through the Codex CLI, reasoning effort xhigh) reviewed the P26 and
P27 work read-only: `pages.py`, `pagemodel.py`, the setup scripts and the REPORT section. It
recomputed the miss tables from the traces. Its verdict: the HNSW miss gap and proven's
small-cache advantage over pgvectorscale hold; the widening in real speed, the large-cache winner,
the proven-PRISM crossover and the batched latencies do not. A second review (Grok) was planned
but skipped: its sign-in did not complete from the cloud machine.

Findings confirmed, and what changed:

1. **The fill followed the sizes file, not the reads.** When the cache had spare room, the
   "ranked" fill counted training reads outside a cache that already held every training page, so
   every kind scored zero and the order was the file's (index, table, TOAST, TOAST index). This
   made proven the clear winner from 1 GB. Fixed: kinds are ranked by all training reads divided by
   the kind's size. The model now reports four caches (frozen, uniform, ranked, lru) side by side.
2. **"Every engine reads synchronously" was false.** pgvector HNSW on Postgres 18 uses
   `PrefetchBuffer`; VectorChord uses read streams by default (`vchordrq.io_search`,
   `io_rerank`); PRISM prefetches its list heads (`query_scan.c`) and reads the heap through a read
   stream. Postgres 18 itself runs `io_method=worker`. The serial time is now labelled an upper
   bound, and the batched time a lower bound that no engine reaches.
3. **Batched latency was idealized.** Its "centres" were pages every query touched, and both device
   profiles had the same latency times rate, so the network profile only scaled everything by
   6.25. Dropped the network profile. The step bound remains, labelled as a bound.
4. **Independent cache hits.** The chance that a step needs no read was hit**n, which assumes
   independent pages; with a fixed budget it is hypergeometric. Fixed (`all_cached`).
5. **Recall and cost on different queries.** Recall was on all 1,000 queries, misses on the second
   500. `pages.py` now logs `recall_test` on the counted half, and `--recall-only` measured it for
   the existing traces (a warm rerun; its overall recall equals the page runs' for all 26
   settings). HNSW is the most affected: ef_search 40 gives 0.931 on the second half and 0.946 on
   the first, so it needs more pages for the same recall than before.
6. **`at_recall` edge cases**: an exact match with one point returned None; duplicate recalls
   jumped; an engine with no recall crashed. Fixed. Each setting now uses its own query count.
7. **Silent splicing of reruns.** The loader unioned kernel lines for a query and accepted queries
   present in one source only. Now the last line of each query in each source wins, and proven's
   two sources must hold the same queries. `pages.py` rejects unknown engines, `--only` labels and
   out-of-range `--nq`.
8. **Page identity.** The buffer query now keeps the main fork only (`relforknumber = 0`) and logs
   the buffers `pg_buffercache_evict_all` could not evict (`skipped`).
9. **Report errors.** The HNSW/proven ratio was 7.58 to 140.65 (not 11 to 140); the list indexes
   fill 40 to 55% of 1 GB and 20 to 27% of 2 GB; PRISM's misses at 0.5 GB were mostly, not all,
   TOAST; the "6 to 20 times processor time" claim mixed laptop timings with cloud I/O (removed);
   capacities are GiB. The REPORT section is rewritten.
10. **Setup.** `pg.sh`: makes the `vecbench` user and opens the path to it only for init, start,
    stop and status; resolves a relative install path (it looped forever); `init` checks for
    `PG_VERSION` and refuses a half-made directory; new `status`; trust authentication documented.
    `setup.sh`: rustup-init from a private `mktemp -d`; Rust pinned to 1.100.1; `postgres` checks
    the build, the cluster and the preload line separately; no `a && b` chains that hide a failure
    from `set -e`; `load` starts the server only if it is down, and stops it after.

Not fixed, stated as limits in the REPORT: the buffer snapshot is not query-scoped (pinned or
prefetched pages count, pages replaced before the snapshot do not); proven's segment trace comes
from a standalone build, not pg_proven inside SQL; the cache is a model with no access order; no
real memory cap. Trust authentication on loopback stays: the benchmark's DSN uses it, and the
server listens only on localhost.

The model run again (`results/pagemodel/cohere-1m.md`; `cohere-1m-swap.md` trains on the second
half and counts the first). Misses a query at recall 0.97, frozen / uniform / ranked / lru:

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 134 / 134 / 134 / 183 | 53 / 53 / 53 / 54 | 47 / 41 / 12 / 34 | 47 / 29 / 8 / 34 |
| pgvector HNSW | 1,728 / 1,728 / 1,728 / 2,019 | 1,457 / 1,457 / 1,457 / 1,745 | 1,091 / 1,091 / 1,091 / 1,317 | 611 / 611 / 611 / 686 |
| VectorChord | 72 / 72 / 72 / 85 | 61 / 61 / 57 / 59 | 61 / 57 / 51 / 56 | 61 / 49 / 40 / 56 |
| PRISM | 118 / 118 / 118 / 186 | 48 / 47 / 45 / 47 | 48 / 41 / 37 / 42 | 48 / 28 / 25 / 42 |
| pgvectorscale | 2,461 / 2,461 / 2,461 / 2,906 | 894 / 894 / 894 / 1,230 | 53 / 52 / 51 / 51 | 53 / 37 / 37 / 50 |

Across all four caches, both splits and recall 0.95 to 0.99: HNSW misses 5 to 207 times proven's
pages; pgvectorscale 12 to 47 times at 0.25 and 0.5 GiB; VectorChord misses the fewest at
0.25 GiB and PRISM at 0.5 GiB (76 to 92% of proven's). From 1 GiB the list index with the fewest
misses depends on the cache: proven under ranked and lru, PRISM or pgvectorscale at some recalls
under frozen and uniform. The I/O bounds for the list indexes differ by 7 to 19 times, so they do
not rank them. Each model run takes about 14 minutes on the 4-core machine.

Next, unchanged: a real cap (a cgroup memory limit) with query-scoped I/O counts, then a 10M
dataset.

## P29. Round 3: x86, correctness under load, shards, and Cohere 10M (2026-12-03)

The question: do round 2's results hold on an x86 server, and what objections could a competitor
raise against proven? Agents audited the index for each objection, fixed what they found, and a
separate agent reviewed the fixes. The full results are in the REPORT under "Round 3".

- **x86.** proven now chooses VNNI, AVX2, SSSE3 or plain kernels at run time, bit for bit equal
  to the plain code. At equal recall on Cohere 1M, proven is 2.5 to 9.0 times faster than HNSW
  (3.3 to 8 on ARM). Exact search is 15.4 ms (3.7 on ARM): memory bandwidth.
- **Correctness.** `lab/vec/robust.py`, 14 tests, all pass on the final build: concurrent writes
  (664,585 inserts, 222,161 updates, 220,900 deletes, 4,530 checks, 0 differences), vacuum, kill
  without a checkpoint, an injected fault inside a fold, a damaged cache file, a replica and its
  promotion, dump and restore, partitions, tablespaces and dropped objects. The audits found five
  durability bugs. Each is fixed, and a test covers it.
- **Shards.** Four shards of 250k rows (`lab/vec/shards.py`): proven 0.9923 at 569 queries/s,
  HNSW 0.9900 at 170. Through postgres_fdw the merged answer is exact, but LIMIT is not pushed
  down, so a query takes 126 ms.
- **Filters.** Bitmaps with prefetch across lists: at 1 row in 10, 0.985 in 0.88 ms (was 3.00).
  At 1 row in 100, a partial HNSW index for that one value is still faster at middle recall.
- **Inserts.** One row into a 990k-row index: 0.447 ms for proven, 8.84 ms for HNSW.
- **Cohere 10M, kernel only.** `lab/vec/prepare10m.py` writes the set one parquet file at a time.
  Exact search 745 ms; 0.9927 recall in 55.6 ms at 4,096 probes; 0.955 in 16.2 ms at 1,024. Build
  1,309 s, 13.2 GB peak. Ranking 156k centres costs 1.9 ms before any list is read, and recall at
  a fixed probe count falls. This is where proven loses: past a few million rows per index, a
  graph is likely faster on approximate search. No competitor and no Postgres run at 10M (disk).

Next: Postgres and the competitors at 10M on a machine with more disk; a two-level centre search
for large list counts; `sparsevec`; upgrade scripts; cancel during the segment build.

## P30. Round 3, second half: 10M in Postgres, the closed gaps, and what is still open (2026-12-03)

The question: P29 left gaps a competitor could point at. Which of them close on this machine,
and what does proven still lose? The full results are in the REPORT under "Round 3".

- **Cohere 10M in Postgres** (`lab/vec/pg10m.py`, halfvec, 300 queries). Exact in 206 ms against
  6.1 s for a sequential scan. Against VectorChord: 2.3 to 4.8 times faster at every recall, half
  the build time. Against PRISM: level from 0.977 to 0.985 (0.9853 in 5.8 ms against 0.9827 in
  5.9 ms); PRISM is faster elsewhere (1.6 times near 0.99), its p95 is much lower, and its index is
  a sixth of proven's two copies. HNSW not run: about 24 GB of index, more than the disk left.
- **Why proven was slow at 10M.** Cohere 10M's first principal component has 7.5 times the spread
  of the second. One int8 scale per level made the rounding slack large, so the deeper levels
  pruned nothing (44,260 rows a query read to the end at probes 512). Two int8 weight sets for a
  dominant weight cut that to 283; with AVX-512/AVX2 row passes, exact went 977 → 530 → 206 ms
  and 0.9773 recall 8.65 → 3.96 ms. Results are bit-identical; 1M runs the old arithmetic. The
  levels now weigh the unread part at halfway from `tail` to 1, which keeps recall the same.
- **Filters, 1 row in 100, one index for every value.** proven exact in 1.69 ms; HNSW's iterative
  scan peaks at 0.952 in 46 ms; VectorChord's prefilter 0.965 in 18.8 ms. proven now also beats a
  partial HNSW index built for the one value (0.995 in 0.82 ms against 0.996 in 1.40 ms).
- **postgres_fdw.** `nearest(q, k)` sends LIMIT to each shard: 29.6 ms instead of 107, exact.
- **Types and operations.** `sparsevec`, `bit` (Hamming), version 0.2.0 with an upgrade script,
  cancel during the segment build, a spool at the column's precision, DROP frees the cache file
  at commit. Four reviews found twelve faults in these; one gave wrong rows (empty bit strings),
  and each is fixed with a test.

Next: the sketch's allowance for the hardest queries (proven's p95 at 10M); one stored copy of
the index; HNSW and DiskANN at 10M on a machine with more disk; the new kernels on ARM.

## P31. Round 3, closing the excuses: HNSW at 10M, recall that cannot stall (2026-12-04)

The question: which of P30's open points can we close, and what do the competitors still have?
The full results are in the REPORT under "Round 3".

- **pgvector HNSW at 10M.** On full halfvec vectors (m 16, `ef_construction` 64, 6 GB
  `maintenance_work_mem`, 3 workers) the graph filled memory at 2.9M rows after 16.6 minutes;
  then the build added 204 rows a second instead of 2,880. Cancelled at 3.06M rows: about 9.9 hours
  in all. The binary-quantized form with re-ranking built in 32 minutes (3.8 GB) and stops at
  0.9507 recall in 72.7 ms, because each candidate's re-rank is a random read of a table larger
  than memory. proven: 0.957 in about 3 ms, 0.9993 in 9 to 12 ms, exact in 0.2 s.
- **Recall that stalled.** A review found approximate recall at the default settings stuck at
  0.857 on `check.sql`'s data (rank 3 in 16 dimensions) from 8 of 93 lists to 92. The hedge kept a
  fixed share of each row's bounds, and on such data the truth lies anywhere in them. proven
  25ebfc0: each row keeps two standard deviations of its own code error; the default hedge is 0.4;
  tail and hedge move toward 1 by the cube of the share of lists read. Recall there is now 0.9955
  at 2 lists and 1.0 from 4. On Cohere 1M recall is unchanged and timings overlap within noise.
- **10M on the final build.** At every probe count and at every hedge from 0.25 to 0.5, recall
  equals the proof's over the same lists (0.9907 at 512 probes in 3.7 to 4.4 ms; 0.9993 at 2,048 in
  9.4 to 12.2 ms). The stall at 0.987 is gone.
- **Correctness.** All 15 tests of `lab/vec/robust.py` pass on pg_proven 92c8432, and `check.sql`
  passes with and without preload. Exact search returns the same bits as before.
- **ARM.** Under qemu, all kernel tests pass and NEON gives the plain loops' bits. Its speed on
  real ARM hardware with the new kernels is not measured.

What competitors still have: PRISM is ahead near 0.92 recall and level near 0.96, its p95 is lower
up to 0.993, and its index is a sixth of proven's two copies (2.4 GB against 14.4 GB at 10M).

Next: one stored copy of the index; the p95 at 10M; faster convergence on tightly clustered data;
timings on real ARM hardware.

## P32. The tail, the disk and the cold connection (2026-12-04)

The question: P31 left three things a competitor could still point at on Cohere 10M: p95 3 to 4
times the median, 14.4 GB of disk against PRISM's 2.4 GB, and a whole-file checksum before every new
connection's first answer. Which of them close, and at what price?

- **p95.** Time follows the rows that pass the sketch (correlation 0.99); slow queries pass 15 times
  as many. proven 9d70775 caps the share of them a search that guesses reads. A review found the cap
  lost recall on heavy-tailed rows, clusters of mixed sizes and log-normal lengths (0.995 to 0.950
  at 128 lists); 78ce534 stops capping once the levels cannot rank the rows, and f7d1000 judges that
  only after enough rows. Recall on every stress set is back to the uncapped build's, but a dense core with
  a halo, 0.001 to 0.003 lower. At 10M (six counterbalanced rounds) p95 at 0.9907 is 8.8 ms (was
  14.5 in another session) against PRISM's 15.8 at 0.992; PRISM is still lower near 0.92 and 0.96.
  Our first A/B ran the builds in a fixed order and wrongly showed the fix costing 14%.
- **Disk.** Pages and cache file both hold the codes, and the kernel needs a contiguous segment.
  `proven.cache_dir` on tmpfs stores the index once on disk and pins it in memory (rebuilt in 6.8 s
  after a reboot at 10M); `coded_dims = 384` gives 4.4 GB on disk at 10M but sends rows to a table
  that does not fit in memory (p95 47 ms at 0.99). The default is unchanged. A review found that two
  cache directories let an undone fold's file be reused (wrong answers after `pg_rewind`); fold files
  now carry a random number.
- **Cold connections.** The checksum is verified once per server run and recorded in named shared
  memory: a new connection's first query at 1M went from 120 to 27 ms; at 10M it takes 15 to 54 ms,
  and the first after a restart 6.1 s.
- All 15 correctness tests pass on the merged build; `check.sql` passes on Postgres 17.12 and 18.7,
  with and without preload.

Next: storing the index once by default; PRISM's p95 near 0.92; an index nearer PRISM's size.

## P33. Clustered data, and HNSW at 10M built in steps (2026-12-05)

The question: two items were still open. Recall on tight clusters stopped near 0.35 until nearly every
list was read. pgvector HNSW on full vectors at 10M had never finished. Can either close?

- **Clusters.** The guess weighs a row's unread part as if it could point any way; in a tight
  cluster it points along the query's (aligned 0.999 or more), so the first level dismissed most
  neighbours. proven 67029a5 raises the share by how far the list's centre leans toward the query:
  sqrt(cos² + share²). On 20k rows in 40 clusters, 16 of 312 lists now give 1.0 (was 0.35). On 39
  review sets the neighbours found rise from 711k to 927k, never below the old build at any setting.
- **Cost, and where it stops.** The first version cost 2.5 to 5 times on lists of two rows and 2 to
  5% at 384 d, with no recall gain at 384 d. A review found the cost; a second pass removed it and
  limited the change to rows of 128 dimensions or fewer, where all the gains were. At 384 and 768 d
  the results are f7d1000's bit for bit at the same speed. A list that holds two clusters still falls
  short of the proof (780 against 977); that needs a radius in the index format.
- **HNSW.** The single CREATE INDEX ran 5.9 hours to 6.48M rows (192 falling to 158 rows/s once
  the graph left memory) and died with every other process when the session's worker restarted. It
  left a 13 GB file that crash recovery does not remove. A second build runs in steps that survive a
  kill: CREATE INDEX on 2.8M rows in memory (959 s), then the rest in committed batches of 10,000 by
  four sessions. A VACUUM between rounds gives the old table's tail back; while the writers ran, it
  could not take the lock to truncate, and the disk nearly filled.

Next: HNSW's recall and latency at 10M when the build finishes; the robust suite on 04b7266.

## P34. HNSW at 10M finished; storing the index once (2026-12-06)

The question: what does pgvector HNSW on full vectors give at 10M once its build finishes, and can
proven's index be stored once (codes only in the cache) without losing exactness or availability?

- **HNSW at 10M.** The stepwise build finished: 720 batches, 10.9 hours from the first move to the
  swap, about 154 rows a second past the in-memory part. The index is 19.5 GB on a machine with 15
  GB of memory. Run alone: 0.871 recall in 1.46 ms (ef_search 40), 0.924 in 9.4, 0.950 in 17.5,
  0.963 in 35 and 0.972 in 131 ms (ef_search 800). A first run beside a test suite was within 10%,
  except ef_search 400 (44 ms). proven on the same machine: 0.966 in 2.3 to 2.7 ms, 0.991 in 4.1 to
  4.4. The gap is partly memory: HNSW's graph does not fit here, proven's index does. The index
  was then dropped to make room for the store-once builds.
- **Store once (pg_proven format 5).** The pages keep the model, each row's ctid and a keyed hash
  of its vector, the filter columns, dead bits and the delta; the codes live only in the cache. A
  node without a cache folds an older one forward, or a background worker makes it from the table
  (by hash along HOT chains). An adversarial review found two privilege escalations (index
  expressions run as the bootstrap superuser in the worker; the preload check ran under the
  database owner's search_path), a planner note that outlived its cache (queries failed with an
  ERROR; SET TABLESPACE deleted the cache), a lock held while the whole cache was written, a
  rebuild of a replaced build that kept reading, and a quadratic warning path. All six are fixed
  with tests that fail before the fix.
- **4-bit levels by default.** The kernel's `four_bit_tail` makes the last two levels one block
  and keeps half of it at 4 bits; on 768 dimensions that is the reviewed layout (128, 192, 192 at
  8, 8, 4 bits; 512 bytes a row against 608). pg_proven turns it on for format 5
  (`four_bit_levels`); format 4 keeps 0.2.0's int8 layout. `check_damage.sql` now makes a 4-bit
  cache again from the table, byte for byte, in all eight damage cases.

Next: the store-once index at 10M, 4-bit against int8 side by side; a rebuild from the table and
a restart with and without preload at 10M.

## P35. The store-once index at 10M, and 4-bit levels made opt-in (2026-12-06)

The question: what does storing the index once cost and save at 10M, and should 4-bit levels be
the default?

- **Size.** Format 5 at Cohere 10M: 158 MB of pages (16.6 bytes a row) and a 7.1 GB cache, 7.3 GB
  in all against format 4's 14.4 GB. With 4-bit levels: a 6.2 GB cache, 6.5 GB in all. Both built
  in about 755 s with 2.3 GB peak memory. The cluster's `wal_level = minimal` logs no index build,
  so the build's WAL is from the 300k test (4.0% of the cache).
- **4-bit levels in Postgres.** Same lists, so the same recall at every probe count, but 5% to 12%
  slower in median and 4% to 7% lower in throughput than int8 (two sweeps each, run one index
  after the other, since the disk holds one 15.4 GB build spool at a time). The cause is the
  executor's extra rows (about 6%), each a random read of a table that does not fit in memory; the
  kernel's lab, with rows in memory, saw no cost. 13% less cache is not worth that by default, so
  `four_bit_levels` is now off by default (pg_proven c2d7438).
- **Losing the cache.** With the cache deleted, the first query planned a sequential scan (exact;
  22.7 s, as it competed with the worker for the disk) and started the worker; index scans resumed
  189 s later, from a cache byte for byte the build's. With `proven.preload` on, the rebuild began
  at server start with no query and ended 172 s later.
- **Restarts.** With the cache present, the first query after a restart took 1.98 s (it reads and
  checks the whole file), the next 186 ms. pg_proven c2d7438's preload check now maps each cache
  at server start, so that read happens before the first query, and folds a standby's older cache
  forward between queries (once.py S2; it fails on the build before).
- **HNSW.** Rerun alone on the machine, within 10% of the first run except ef_search 400 (35 ms,
  not 44).

Next: the first query after a restart with c2d7438's preload at 10M; the full once.py and robust
suites on c2d7438.

## P36. Plans made before a cache was lost answer from the table (2026-12-06)

The question: a node with no cache prices the index out, so new plans take a sequential scan. A
plan made before (a prepared statement's generic plan) still starts an index scan, which failed
with an ERROR until the rebuild ended (about 3 minutes at 10M). Can it answer instead?

- **The change** (pg_proven 0ef1782). Once `proven.rebuild_wait` ends, the scan reads the table
  under its own MVCC snapshot, through the heap AM's `index_build_range_scan`: each visible row
  under its HOT chain root's ctid (its index entry's), past the index's predicate, with the index's
  expressions computed as the table's owner. Each row the filter quals keep is measured exactly, and
  the scan keeps what `search` keeps (the rows within the k-th upper bound, then the nearest row left
  out, at that bound). Scans with no ORDER BY get every row the quals keep, checked on the heap.
- **The old test hid a fault in itself.** once.py's Q2 added rows with a helper that runs ANALYZE,
  which invalidates cached plans; its ERROR came from a plan made again while the planner's note
  was stale, not from the plan made before. The new Q2 adds rows with a plain INSERT and checks with
  EXPLAIN EXECUTE that the cached index plans ran. It covers a filter column's qual, a LIMIT the
  planner did not know (a second pass), and HOT-updated rows among the nearest. Q3 does the same
  for an index of vector sets (==> as index and bitmap scans, and nearest by member).
- **Checks.** once.py 53 of 53; check.sql with and without the preload library (143 counts, all 0).
- **Cohere 10M.** With the rebuild held, three cached plans returned the exact top 10 in 22.6 to
  25.0 s each; the planner's parallel sequential scan took 10.0 s. Once let go, the rebuild ended
  238 s later and index scans resumed.
- **Restarts** (c2d7438, int8 index): without preload the first query read and checked the 7.1 GB
  file, 1.9 to 2.1 s; with `proven.preload`, the cache was noted 1.7 s after the start and the first
  query took 363 ms. A new connection's first query maps the cache into its process: 8 to 13 ms
  against 2 ms at 256 lists, about 170 ms more for an exact search.

Next: the kernel's four-mode suite on acd5560; robust.py on 0ef1782.

## P37. A review of the table pass, and its fixes (2026-12-06)

The question: does the pass over the table (P36) hold up against a reviewer who tries to break it?

- **Five faults found and fixed** (pg_proven 44ae8bd). once.py's new Q4 checks each one. All four
  of its checks fail on 0ef1782 and pass on 44ae8bd.
  - **Security.** The pass computed the index's expressions as the table's owner (as REINDEX
    does), but in the reader's session. A function with `SET search_path = public` searches the
    session's temporary schema first, so a reader with only SELECT could make the owner's function
    read the reader's temporary view, which ran the reader's code as the owner. Q4 saw 31 calls as
    the owner on 0ef1782 and none on 44ae8bd. The pass now computes expressions and the predicate
    as the user running the query, as Postgres does for that user's INSERT. The rebuild worker
    still runs them as the owner, in its own session.
  - **Memory.** A set index's rows were de-toasted into the query's memory context and kept until
    the query ended: 236 MB over 6 rescans of 10,000 sets of four 128-d vectors. Each row is now
    read in a context that is reset after it: 0 MB.
  - **Ties.** Rows within the k-th upper bound were sifted again on every push once there were
    2k + 1024 of them; rows that tie with that bound never leave. 60,000 tied rows: 3.2 s. The room
    now doubles with what a sifting keeps: 19 ms.
  - **ERRORs.** The table AM's functions are called through pointers, which pgrx does not guard,
    so an ERROR inside the pass (a cancel, an index expression's) jumped over the Rust frames: 62 MB
    leaked over 100 caught errors. They now run inside `pg_guard_ffi_boundary`, which turns the
    ERROR into a panic that unwinds them: 0.5 MB. CREATE INDEX's call gets the same fix.
  - **Rescans.** Each rescan of a nested loop's inner side waited `proven.rebuild_wait` again
    (6.3 s for 6 rescans at 1 s). A scan now waits once: 1.15 s.
  - Also: the first pass prepares for at least 1,000 rows, so a LIMIT the planner did not see takes
    one pass, not one for each factor of four; a historic snapshot keeps the old ERROR.
- **A test that tested nothing.** The first tie check used 60,000 identical rows. The build keeps
  such a table entirely in its pages (the kernel cannot make lists of identical rows), so there
  was no cache to lose, and the check passed on the faulty build too. The check now adds 30,000
  varied rows, confirms from the server's DEBUG1 line that the scan read the table, and fails on
  0ef1782 (3.2 s).
- **robust.py's cache test was outdated.** It deleted the cache and expected the next query to use
  the index, as format 4 did. Format 5 prices the index out and makes the cache in a worker. The
  test now expects a sequential scan first, then waits for the index (1.5 s at 100k), checks a
  damaged file, and kills a rebuild part way (no temporary file is left). On 0ef1782 the group
  stopped there, so replica and promote did not run; on 44ae8bd all 15 tests pass.
- **Checks on 44ae8bd.** once.py 57 of 57; check.sql with and without the preload library (0 of
  143 counts differ); robust.py 15 of 15.
- **Cohere 10M on 44ae8bd.** Three cached plans with the rebuild held: the exact top 10 in 22.3 to
  23.5 s (0ef1782: 22.6 to 25.0 s); the planner's parallel sequential scan took 9.0 s. Once let go,
  the rebuild ended 216 s later and index scans resumed.

## P38. A fast table pass, and proven when its cache is not all in memory (2026-12-06)

The questions: is the pass over the table (P36) as fast as the planner's own scan? And what does
proven need in memory at 10M, against PRISM?

- **A test that raced.** once.py's S2 (a standby folds its cache forward after the primary's
  folds) failed once in about ten runs: the folded file was in place before the log line the test
  waited for. The test now waits for that line (pg_proven 6853ff6).
- **The table pass** (pg_proven d17c0b2). It measured each row with a scalar loop. It now measures
  each row in one f64 pass of eight lanes (FMA where the CPU has it) and reads halves with F16C
  (checked at start against the table for all 65,536 halves). At 1M it took 0.87 s against 0.72 s
  for a one-process sequential scan. At 10M, taken in turn with the scan, three queries took 13.9,
  11.9 and 12.4 s against 11.1, 12.4 and 12.3 s (2.5 times the scan before). The earlier note that
  the planner's scan ran "in parallel" in 9.0 s was wrong: it ran in one process; with 3 workers
  it took 10.9 to 11.6 s, as the disk bounds both. once.py's Q6 checks the pass against a
  sequential scan under every distance, on vector and halfvec, at 768 and 100 dimensions.
- **Memory.** `memtight.py` holds memory in another process until 6, 4 or 3 GB are left. On
  d17c0b2, proven at 512 lists took 31, 81 and 136 ms (3.3 ms with all memory); PRISM 11.7, 13.3
  and 16.7 ms at 0.995. Per query at 6 GB: about 193 major faults and 20 MiB read. Each fault in a
  level past the first, read a row at a time, read a 128 KB read-ahead window.
  - `MADV_WILLNEED` on the probed lists' level 0 and sketches did not help (30.4 ms against 25.7
    at 6 GB, more read). Dropped.
  - `MADV_RANDOM` on the levels past the first and the ids (proven 02ac720 names them,
    `Segment::read_by_row`; pg_proven marks them when it maps a cache): at 6 GB, with the same
    200 queries warmed and timed, 0 faults a query and 3.35 ms.
  - Faults by address (`perf record -e major-faults -d`) at 4 GB, with random reads: 94% in the
    deeper levels, 3% in level 0 and the sketches. So each list's survivors are now handed to
    `MADV_WILLNEED` before the next level reads them (`Scratch::advise`, `proven.prefetch`): 58
    against 103 ms at 4 GB, 94 against 205 at 3 GB. It costs a system call a row (8.97 against
    2.87 ms with all memory), so `auto` asks only after a search with more than 128 major faults.
  - A fold reads every section of the old cache. With random reads, a fold at 10M of a cache
    evicted after it was checked took 72.6 s (1.46 million faults). The fold now marks the whole
    map `MADV_SEQUENTIAL` while it reads, then the deeper sections random again: 30.1 s.
  - memtight on the new build: 26.7 (10.3 in the second pass), 61.7 and 98.0 ms at 512 lists;
    1.2 to 3.5 times faster than d17c0b2 across settings and budgets, the same with all memory.
    At 6 GB proven is faster than PRISM at high recall (0.9963 in 9.4 to 11.9 ms against 0.9980
    in 20.5). At 4 and 3 GB PRISM is 1.9 to 5.9 times faster: its 2.4 GB index fits, proven's
    deeper levels do not.
- **A review of the change** (an agent reading the code) found six faults, none changing an
  answer, all fixed: whole-section reads under random advice (prewarm, a filter-only scan's ids,
  the vacuum and fold-forward verdicts) now hold the fold's sequential guard; the kernel no longer
  advises rows added since the fold (heap memory; kernel 1ecf4d9, its test now covers them);
  sections that meet are advised as one range (9 map regions, not 29); `auto` counts faults per
  cache; and since Linux 6.3 a map marked random loses its pages' recency at reclaim (documented).
- **`proven_prewarm` read nothing**, found while measuring the review's first fault: 0 bytes read
  at 10M, because its loop summed each byte times zero and the compiler dropped the reads. It now
  reads each page with `read_volatile`, under the sequential guard: 3.8 s for the whole 7.09 GiB
  file at 10M. once.py Q8 fails on the old loop (3% in memory after) and passes on the fix (100%).
- **Builds.** pg_proven 3a7d34b on proven 1ecf4d9: once.py 63 of 63; check.sql 0 of 138 counts
  differ, with and without the preload library; the kernel's 70 tests pass in the default,
  overflow-checked and baseline x86-64 builds.
- **Checks.** The kernel's tests pass (70), including a new one: advice changes no answer and names
  only bytes `read_by_row` gives, also with rows added since (it fails if level 0 or those rows
  are advised); all 70 pass in the default build, with overflow checks, and for baseline x86-64.
  once.py's new Q7: the deeper sections are mapped `rr`, the file's head is not, at most 9
  regions, also after a fold and a prewarm, and prefetch on returns what off returns.

Next: the write-up of round 3's open items; `four_bit_levels` under memory pressure.

## P39. The memory gap, the low-recall tail, a backup race, and a check that checked nothing (2026-12-06)

The questions (from the review of P38): can proven close the gap to PRISM at 4 and 3 GB? Why is
its 95th percentile higher near 0.92 and 0.96 recall? Is a base backup taken while folds run
safe? And does robust.py check what it says it does?

- **What a search reads, row by row** (Cohere 1M, kernel lab built with `pages`; 200 queries,
  1,000 lists, 160 read). `--rows FILE` writes, per query and level, the rows whose codes a search
  read; `layouts.py` counts the 4 KiB pages those rows take under other layouts of the same bytes.
  - Rows read a query: 2,507 at level 0, 1,769 at level 1, 173 at level 2 (192-bit sketch). 70%
    of the rows read at level 0 are read at level 1 too.
  - **Rows ordered within their lists** (kernel 39d94af, `BuildOptions::order`, on by default):
    each list's rows are stored in an order that keeps rows near each other in space near each
    other (a median split along the leading direction, found by three steps of power iteration,
    down to 16 rows). The same rows and answers; 12% to 20% fewer pages (1,692 to 1,484 a query).
  - Other layouts of the same bytes (one record a row for some or all levels) would cut pages by
    up to 34%, but each needs a new format. Not done.
  - Levels of 128, 128 and 256 coordinates at 8, 4 and 4 bits (more 4-bit codes than
    `four_bit_levels`, which keeps 128, 192 and 192 at 8, 8 and 4): 410 bytes a row against 602,
    but 3,317 / 2,647 / 558 rows read at the three levels against 2,507 / 1,769 / 173, and 27.6
    rows checked in the table against 14.6: 2,019 pages a query against 1,484. Smaller, but more
    reads. (`four_bit_levels` itself is measured at 10M below.)
  - **Sketch bits.** 256 against 192 at 160 lists: 441 rows past their sketches against 1,253, 787
    pages against 1,484, the same recall; median 0.79 to 0.82 ms against 0.64 to 0.69, p95 1.06
    to 1.09 against 1.25 to 1.31. At 40 lists 256 was faster in both (0.34 against 0.39 ms); at
    320 lists, 10% to 25% slower in median, faster in p95. 384: 217 rows past, 502 pages, slower.
- **`sketch_dims`** (pg_proven): a reloption for the sketch's length; 0 (the default) keeps the
  kernel's choice (192 on Cohere).
- **Cohere 10M, rebuilt with 256 bits and ordered rows** (31 min; cache 7,687,968,952 bytes, 7.2 GB as pg_size_pretty counts). Proven and
  PRISM alternated twice, all memory, 300 queries, 4 clients:

| recall | proven (lists) | median ms | p95 ms | PRISM (nprobe) | median ms | p95 ms |
|---|---|---|---|---|---|---|
| 0.913 / 0.917 | 128 | 1.31 to 1.42 | 2.76 to 2.91 | 40 | 1.67 to 1.68 | 2.23 to 2.26 |
| 0.964 / 0.955 | 256 | 1.87 to 1.98 | 4.48 to 4.68 | 80 | 2.72 to 2.77 | 3.78 to 3.95 |
| 0.982 / 0.982 | 384 | 2.43 to 2.44 | 5.82 to 6.23 | 160 | 4.91 to 5.15 | 6.74 to 6.77 |
| 0.994 / 0.995 | 768 | 3.79 to 4.01 | 9.72 to 10.08 | 320 | 9.72 to 9.73 | 12.41 to 12.96 |
| 0.9997 / 0.9987 | 2,048 | 8.12 to 8.27 | 16.5 to 17.7 | 1,280 | 37.2 | 46.6 |

  Against the build before (192 bits, rows in input order): 1.31 to 1.42 ms against 1.75 to 1.82
  at 0.913, 1.87 to 1.98 against 2.22 to 2.29 at 0.964; p95 at 2,048 lists 16.5 to 17.7 ms
  against 21.6 to 22.0. Below 0.97 recall PRISM's p95 is still 20% to 30% lower; proven's median
  is 15% to 30% lower.
- **The low-recall tail.** `tail.py` times 300 queries, then runs each again under EXPLAIN
  (ANALYZE, BUFFERS) with track_io_timing. Proven's slow queries are the same queries each time
  (timed against EXPLAIN ANALYZE, correlation 0.97 at 128 lists, 0.99 at 256; 0.96 between the
  two settings), and read nothing from disk. They are not PRISM's slow queries (correlation 0.56).
  - In the kernel lab (Cohere 1M, 4,000 lists, 256-bit sketch, share 0.5, `--perq`: each query's
    counts), the slowest 5% sweep as many rows as the rest but let 4 to 7 times more past their
    sketches (856 against 190 at 20 lists; 1,871 against 262 at 160), 2 to 4 times more outlast
    the first level, and 3 to 4 times more reach the last. A linear fit on those counts explains
    83% to 96% of the time. These are queries whose neighbours lie in a crowd at nearly the same
    distance: a bound rules out fewer rows. PRISM's work a query is nearly fixed.
  - A smaller share (`proven.tail`) weighs the unread part of a row less and drops more rows a
    list, most of them on those queries; the same recall then takes more lists. Lab, 1M, matched
    recall: at 0.95 to 0.96, 0.35 cut p95 by 10% to 15% at the same median; at 0.98 the gain was
    small.
  - Cohere 10M, all memory, alternated twice with PRISM (4 clients, 300 queries; this session ran
    about 15% slower than the last for both engines):

| recall | proven, share 0.5 | proven, share 0.35 | PRISM |
|---|---|---|---|
| ~0.91 | 128 lists: 1.70, p95 3.30 to 3.44 | 128 (0.909): 1.42 to 1.56, p95 2.63 to 2.93 | 40 (0.917): 1.83 to 2.07, p95 2.53 to 2.88 |
| ~0.96 | 256 (0.964): 2.20 to 2.38, p95 5.07 to 5.19 | 256 (0.960): 2.09 to 2.19, p95 4.11 to 4.20 | 80 (0.955): 2.99 to 3.09, p95 4.03 to 4.59 |
| ~0.98 | 384 (0.982): 2.93 to 2.95, p95 6.67 to 7.03 | 512 (0.984): 3.13 to 3.20, p95 4.73 to 5.55 | 160 (0.982): 5.72 to 5.82, p95 7.82 |
| ~0.994 | 768 (0.994): 4.61 to 4.80, p95 11.0 | 1,536 (0.994): 7.62, p95 10.3 to 11.3 | 320 (0.995): 11.2 to 11.3, p95 14.7 to 14.9 |

  (ms; median, then p95.) At a share of 0.35 proven's p95 matches PRISM's at 0.91 and 0.96 recall
  and its median is 20% to 30% lower; at 0.98 both are lower than PRISM's. The share cannot reach
  the top: 0.994 at 1,536 and 2,048 lists. Above about 0.98 the default, 0.5, is faster.
  `proven.recall` still chooses lists at 0.5 (its table was measured there), so the shorter tail
  needs `proven.probes` and `proven.tail` set by hand. README and the setting's text say so.
- **Memory** (memtight, each engine alone, 300 queries, the slower of two timed passes):
  - 256 bits and ordered rows: at 6 GB proven 19.2 ms (5.95 in the second pass), 5.25 and 8.63 ms
    at 512, 1,024 and 2,048 lists, against PRISM's 14.6, 19.6 and 37.9 at nprobe 320, 640 and
    1,280: proven faster at every setting. At 4 GB, 35.1, 42.9 and 50.1 against 16.9, 24.7 and
    49.9; at 3 GB, 66.6, 79.7 and 89.6 against 18.0, 35.6 and 60.6.
  - Faults by section at 4 GB (perf, `where2.py`): of 102 sampled a query, 39.5 in level 3's
    codes and 15.3 in its numbers, 23.2 in level 0, 10.9 in the ids, 7.1 in level 2. Level 1 had
    none: the search asks for it ahead. Level 3 was read a row at a time, each read waiting for
    the disk.
  - **Asking for level 3 ahead** (kernel 195e2d5): when advice is on, the search works out which
    of a list's survivors pass level 2 at the bar as it stands, and asks for those rows at level
    3 and for their ids before it reads any. The bar only rises, so this covers every row the
    loop then reads; the loop and the answer are unchanged. Faults a query fell from about 234 to
    56; at 4 GB, 31.7, 37.2 and 43.5 ms; at 3 GB, 58.3, 67.0 and 73.7 ms. At 4 GB proven at 2,048
    lists (0.9997) is faster than PRISM at 1,280 (0.9987): 43.5 against 49.9 ms. At lower recall
    PRISM is 1.5 to 1.9 times faster at 4 GB and 1.2 to 3.2 times at 3 GB, and its p95 is far
    lower (25 to 79 ms against 142 to 534).
  - What is left: a query at 4 GB reads 10 to 11 MiB, about the disk's throughput at that rate.
    The levels proven reads for most rows (sketch, level 0, level 1 and their numbers, 3.2 GB at
    10M) do not stay in 4 GB beside the table's pages; PRISM's whole index is 2.4 GB.
  - Tried and dropped: level 1 without random advice (26.5 and 27.1 ms against 25.7 with it, and
    31.7 against 31.7 before level 3 was asked for ahead: no change); asking for the table pages
    of the rows the executor may fetch (`PrefetchBuffer`, as a bitmap heap scan does): on fresh
    queries 30.8 and 31.5 ms with it against 27.3 and 28.0 without, 1.5 MiB more read a query. It
    asked for more pages than the executor reads.
- **The first level, read by row past the sketches** (kernel a2ef016; measured as build G1 before it was committed).
  `bytes.py` snapshots the page cache (mincore) of each section of the cache file and of the table
  before and after each of 100 fresh queries at 4 GB, 512 lists. On e7b9285 most of a query's
  10 to 12 MiB were read-ahead windows: with 256-bit sketches about two rows in a hundred of a
  probed list pass their sketches, and the fault on each such row's first level read 128 KiB
  around it, most of the list's first level, to use 128 bytes.
  - Change: past the sketches, a search that asks for rows ahead now asks for each row's first and
    second levels as the sketches let it through (nine in ten outlast the first), and for the
    lists it reads whole before it has a bar, as ranges. The kernel names the first level's
    sections (`Segment::first_level_past_sketches`, where rows have sketches), and pg_proven maps
    them for random reads only while its searches ask ahead (`Mapped::first_level_by_row`), so an
    exact search, or one in memory, keeps the system's read-ahead on lists it reads whole. Advice
    for a page asked for in one of the last eight calls is skipped (a list's rows in doubt share
    pages of numbers).
  - faults.py at 4 GB, 512 lists, alternated twice (warmed queries, then fresh): G1 21.5, 22.8,
    27.6 and 22.7 ms in median against e7b9285's 29.8, 29.1, 27.4 and 27.2; major faults 19 to 26
    a query in median against 53 to 73; p95 88 to 124 ms against 126 to 157. The bytes read
    stayed at 9 to 12 MiB a query.
  - Where those bytes go now (bytes.py, G1): about one page a row, 726 pages a query of level 0
    codes, 724 of level 1, 748 of level 2, 148 of level 3, 390 of the levels' numbers, 52 of the
    table and 32 of ids; 7 of sketches. Level 2's misses match level 1's though fewer rows reach
    it: its pages rarely stay in memory.
  - Tried and dropped (G2): while asking ahead, all levels mapped as normal (the system then
    keeps the pages searches use most, since it ignores use through a map marked random), with
    the advice still asking for exact pages: 25.1 and 22.6 ms against G1's 20.2 and 22.7, the
    same bytes. The rows a query needs are spread over too many pages for recency to help.
  - `proven.prefetch = on` against `auto` (4 GB, 1,024 lists, alternated twice): median 24.3 and
    24.4 against 23.5 and 22.5 ms; p95 160 and 174 against 179 and 192. Auto's lapses cost about
    10% of p95; the tail is the hard queries (below).
  - memtight with G1, both engines in the same session, run twice at 4 and 3 GB (300 queries;
    proven at 512, 1,024 and 2,048 lists, recall 0.988, 0.996 and 0.9997, and in the second run
    at 768 and 1,536 lists with a share of 0.35, recall 0.989 and 0.994; PRISM at nprobe 320,
    640 and 1,280, recall 0.995, 0.998 and 0.9987, and 160 in the second run, 0.982). Medians:

| memory | proven 512 / 1,024 / 2,048 | proven 768 / 1,536 at 0.35 | PRISM 160 / 320 / 640 / 1,280 |
|---|---|---|---|
| 6 GB | 7.1 / 7.7 / 11.9 | | - / 21.2 / 28.1 / 48.8 |
| 4 GB | 20.5, 23.0 / 26.0, 29.9 / 35.6, 34.2 | 15.1 / 17.0 | 5.2 / 17.9, 20.2 / 25.5, 39.8 / 47.7, 68.7 |
| 3 GB | 34.1, 34.7 / 40.6, 41.5 / 47.9, 45.7 | 16.9 / 21.2 | 8.3 / 19.0, 17.0 / 31.9, 32.9 / 61.5, 59.3 |

    p95 at 4 GB: proven 81 to 282 ms at share 0.5, 72 and 88 at 0.35; PRISM 7 to 91. At 3 GB:
    155 to 388, 89 and 109; PRISM 13 to 83. Against e7b9285 at 4 GB (31.7, 37.2, 43.5 ms) and
    3 GB (58.3, 67.0, 73.7). PRISM was slower in this session than in the last at 6 GB (14.6,
    19.6, 37.9 then) and moved by up to 1.6 times between the two runs at 4 GB: the disk, not
    the build.
  - Where that leaves the memory gap. At 6 GB proven is 3 to 4 times faster than PRISM. At 4 GB
    its median is lower than PRISM's from 0.994 recall up (17.0 ms at 0.994 against 17.9 to 20.2
    at 0.995; 34.2 to 35.6 at 0.9997 against 47.7 to 68.7 at 0.9987); near 0.98 PRISM is about 3
    times faster (5.2 ms at 0.982 against 15.1 at 0.989). At 3 GB PRISM is faster up to 0.998
    (31.9 to 32.9 ms) and only proven goes past its best (0.9997 in 45.7 to 47.9 ms). Proven's p95
    under memory pressure stays 2 to 10 times PRISM's. Its cache is 7.2 GB against PRISM's 2.4,
    and each row it reads past the sketches costs a page; a layout that kept a row's levels
    together (the 1M study: 31% fewer pages) is the next step, and needs a new format.
  - `proven.tail = 0.35` under memory pressure (faults.py at 4 GB, alternated twice): 768 lists
    (0.989) 14.3 and 14.4 ms, 5.1 to 5.3 MiB read a query, p95 84 to 88; against 512 lists at 0.5
    (0.988) 21.9 and 25.1 ms, 8.6 to 9.1 MiB, p95 112 to 114.
- **robust.py checked the index against itself.** Found by the agent that wrote `ops.py`: its
  sequential side left `enable_seqscan` off from the index side of the same transaction (SET
  LOCAL lasts to its end), and with every scan type disabled Postgres 18 takes the cheaper
  disabled path, the index scan. And psycopg prepares a statement it has run five times; the
  prepared plan then runs whatever the settings say. So the exact, concurrent-reader and cache
  checks compared the index with itself. The id-based checks (MVCC, replica, promote) were sound.
  Fixed: each side sets all three scan types, each has its own SQL text, connections never
  prepare automatically, and `check_sides` exits unless, in the check's own transaction, the
  index side plans a proven index scan and the other side a Seq Scan, in the order the check
  runs them.
- **A base backup could hold no cache** (found by the `ops.py` agent). pg_basebackup lists a
  directory, then copies its files. A fold between the two renamed its temporary file to the new
  cache and removed the old one, so the backup held the half-written temporary file (355 MB) and
  no cache; the restored node rebuilt it from the table. Fixed in pg_proven:
  - a file being written is named `pgsql_tmp<name>.<what>tmp.<pid>`; base backups skip files so
    named;
  - a fold keeps the file it replaced for `proven.replaced_cache_keep` (an hour by default; one
    such file an index, the one before goes at the next fold). Past that time the next fold, or
    the first backend to map the new cache, removes it. Only files named before the one in hand
    are removed (a backend that read the metapage just before a fold may meet the newer one).
  - check.sql's new `check_keep.sql`: a fold keeps the file it replaced, the next fold removes
    the one before, and a new backend past the time removes it; a cache being written is named
    `pgsql_tmp...`.
- **The ops agent's other results** (`lab/vec/ops.py`, Cohere 100k): point-in-time recovery to a
  restore point, an LSN and the end of the archive, row by row against the writers' log; logical
  replication to two subscribers; pgbouncer in transaction mode, with prepared statements and
  `SET LOCAL`; pg_upgrade from 17. All pass. A subscriber whose index was built before the initial
  copy has a model made from 10,000 rows and searches 1.7 times slower until a REINDEX.
- **Checks on the committed build** (pg_proven 3b33f4e, proven a2ef016): once.py 63 of 63;
  check.sql with and without preload, 0 in all 144 counts of queries that differ, and only the 7
  ERRORs it announces (on a build whose source differs only in `proven.tail`'s description); the
  kernel's 70 tests pass in the default, overflow-checked and baseline x86-64 builds; ops.py's 17
  results pass (PITR to a restore point, an LSN and the end of the archive; logical replication;
  pgbouncer; pg_upgrade from 17; the backup test). The end of the archive lies past a REINDEX
  CONCURRENTLY, so that restore makes the new build's cache from the table (1.3 s), as on 3a7d34b.
- **`four_bit_levels` with less memory** (pg_proven 3b33f4e; 10M, 256-bit sketches, ordered rows;
  built in about 24 min; cache 6,727,968,952 bytes against 7,687,968,952). memtight with PRISM in
  the same session: one run with all memory and at 6, 4 and 3 GB, a second at 4 and 3 GB. At 4 GB,
  512 / 1,024 / 2,048 lists: 21.3, 22.7 / 27.5, 30.2 / 32.4, 41.3 ms against the int8 index's
  20.5, 23.0 / 26.0, 29.9 / 35.6, 34.2; at a share of 0.35, 12.1, 13.9 and 16.0, 17.8 against 15.1
  and 17.0. At 3 GB, 31.5, 40.3 / 40.2, 41.9 / 48.7, 50.8 against 34.1, 34.7 / 40.6, 41.5 / 47.9,
  45.7. The p95 is the same (at 4 GB 83 to 274 ms; 54 to 91 at 0.35). 36% of the 4-bit files stayed
  in memory at 4 GB against 30% of the int8 ones: about the same bytes. So it saves 12% of the
  cache and no time; it stays off by default. PRISM moved by up to 1.8 times between runs (nprobe
  640 at 4 GB: 22.7 and 39.1 ms). With all memory (the int8 index built again on 3b33f4e, in 1,566 s,
  and PRISM run again beside it): int8 3.23 / 5.29 / 8.90 ms against 4-bit 3.35 / 5.59 / 9.32, and
  at 0.35 3.96 / 7.02 against 3.70 / 6.37; PRISM 5.00 / 11.50 / 20.32 / 36.75 against 4.92 / 11.65
  / 20.95 / 37.78 in the 4-bit session.
- **robust.py on 3b33f4e, the fixed harness: 14 of 14.** Two more faults of the harness showed on
  the way. The replica check counted exactly one cache file on the standby; it now allows the one
  a fold replaced (`proven.replaced_cache_keep`), which still fails a standby that keeps one per
  fold. And the new plan guard found proven by its index's name, which a partitioned index's
  partitions do not carry (`parts_0_embedding_idx`): it now checks each scanned index's access
  method. The concurrent test: 411,642 inserts, 137,567 updates and 136,724 deletes in 120 s, and
  the reader's 402 checks, each against a real sequential scan, 0 differ (the 4,530 checks of
  earlier runs compared the index with itself). robust.py's check_sql step runs pg_proven
  b26d97f's check.sql: the current one announces 7 deliberate ERRORs, and robust.py stops at an
  ERROR.
- **ops.py's backup test on 3b33f4e: pass.** Four base backups while a racer folded a 300k-row
  index about once a second (folds during the backups: 13, 38, 2 and 20). With caches in
  backups, each backup held 1 or 2 cache files and no temporary file; each restored node folded
  forward from the backup's file (6 to 18, 50 to 87, 123 to 124) in 0.7 to 1.0 s, without reading
  the table, and gave 0 differences. With `cache_in_backups = off`, the restored node made its
  cache from the table (6.0 s). Before the fix, a backup could hold only a 355 MB temporary file.
- **Not done.** A Citus cluster: the agent asked to set one up was stopped by the session's
  permission check before it started.

## P40. Row records, the first list's front, and several machines (2026-12-06)

The questions (from the review of P39): with 4 GB or less, is proven's p95 still 2 to 10 times
PRISM's, and is PRISM faster up to 0.998 recall at 3 GB? Does proven stay correct across machines,
beyond shards and restores?

- **Row records** (kernel aef3d3e, format `PROVEN06`; `BuildOptions::records`, on by default). In
  a segment whose rows have sketches, each row's numbers for every level (16 bytes each), then its
  codes for every level, lie in one record (rounded to 16 bytes). A row read past its sketch costs
  one page, not one page per level. Section entries still name each level's codes and numbers, as
  strided views. Copies keep sections; a fold and a model rebuild write records when the segment
  has sketches. The model's format is unchanged. pg_proven maps the record region for random reads
  while its searches ask ahead. Cohere 1M, 1,000 lists, 256-bit sketches: the same answers;
  row-data pages 30% to 38% fewer in the mean, 37% to 46% fewer at p95; the same speed in memory.
  The 10M cache is the same size (7,687,968,952 bytes).
- **Overflow** (kernel d708312). Found by the kernel tests with overflow checks on: a corrupt
  `PROVEN06` header could overflow the sums of widths, record length and offsets. They are now
  checked, and fail as a bad segment.
- **The first list's front** (kernel 7e385ec). Before a search has a bar, it read the first list's
  first level whole: in records, the whole list (about 113 pages a query at 1M, 160 at 10M, each a
  separate fault where the records are mapped for random reads). Now it first reads, to every
  level, the 2k rows (at least 16) its sketches allow most, then the rest of the list through its
  sketches with the bar those rows set. The shares the sketches may let through do not count the
  first list, as before. Lab, Cohere 1M, 200 queries, 40 to 320 lists: the same recall and the same
  answers (141, 168, 190 and 198 of 200 identical, as before); rows past the first level 1,633 to
  516 a query at 40 lists; pages a query in records 968 to 883 at 40 lists, 1,469 to 1,384 at 80:
  scattered pages 203 to 230, list scans 766 to 653. In memory, 0.48 to 0.44 ms at 40 lists, 0.66
  to 0.52 at 80, 1.59 to 1.44 at 320.
- Kernel tests: 71 pass in the default, overflow-checked and baseline x86-64 builds.
- **Several machines** (`lab/vec/multinode.py`, an agent wrote it; pg_proven 3b33f4e; Cohere 100k;
  every link through a TCP proxy that adds a delay and can cut the link). Synchronous standby
  (`remote_apply`): 2,867 writes read back through the standby's index, 0 failures; 540 exactness
  checks there during the writes, 0 differ (20 ms: 482 and 367, 0 failures). Two failovers under
  writes: 0 acknowledged writes lost, the new primary's rows equal the writers' log, and the old
  primary, rewound, answers exactly. An 80 s cut of a standby and its cascade while the primary
  folded and ran REINDEX CONCURRENTLY: 881 checks during the cut, 0 differ; 5,584 transactions, 0
  lost. Promotion during the standby's cache rebuild: 410 checks, 0 failures. Three shards: exact
  through postgres_fdw (84.7 ms median, which postgres_fdw spends) and from the client (7.84 ms,
  HNSW at 0.978 recall 8.21).
  - Fault: `proven.preload`'s check of a database was one transaction, and an index that CREATE
    INDEX CONCURRENTLY had not built yet raised an ERROR in it (no pages to read the metapage
    from). While such a build waited, a standby made no cache for its other indexes (none after
    60 s). Fixed in 41e5f23: an index with no pages is passed over, each index in a subtransaction.
    After: 1.5 s, as with no concurrent build.
  - Fault: a standby removed a dropped or rebuilt index's cache only when a backend that had it
    mapped committed afterwards. Fixed in 41e5f23: a sweep of the database's cache directory when
    a rebuild publishes, when a fold forward ends, at each preload check and at a backend's first
    cache. After: 0 old files after REINDEX, a restart, a fold and another build.
  - README: pg_rewind removes files in `pgsql_tmp` directories from the node it rewinds (so with
    `cache_in_backups = off` that node makes its caches from the table) and copies the other
    caches whole.
- **once.py S2 was timing-dependent.** It looked for one fold forward from fold 0 to fold 3 on a
  standby with preload. The launcher checks a database 1, 3, 7, 15 and 30 s after it starts; a
  check between the test's folds folds forward in two steps (0 to 2, then 2 to 3). It failed so
  on the old build too. It now accepts a chain from fold 0 to the current fold. On 41e5f23:
  once.py 62 of 63 before the fix, S2 passing three times after; check.sql gives the same counts
  as the build before, with and without the preload library. Then all of once.py: 63 of 63; and
  robust.py: 14 of 14, with the current check.sql (336 reader checks during 831,153 writes, 0
  differ).
- **The memory budgets were wrong** (found while a 3 GB run failed). The memory holder took
  `MemAvailable` (about 15 GiB) less the budget. But the shell that starts Postgres runs in a
  memory cgroup of 13.35 GiB, and the cgroup counts Postgres, its shared buffers and its page
  cache. So every budget since P38 gave Postgres about 1.65 GiB less than its label: "6 GB" about
  4.4 GiB, "4 GB" about 2.4 GiB, "3 GB" about 1.4 GiB. The residency agrees (proven's files 58%,
  32% and 18% of 7.1 GB in P38). Both engines had the same limit in each session, so the
  comparisons stand; the labels do not. At "3 GB" with fresh queries, PRISM's 2 GB of shared
  buffers did not fit in about 1.3 GiB, and the cgroup's OOM killer stopped the holder (dmesg:
  `CONSTRAINT_MEMCG`). The harness now takes the cgroup's limit less its use (less its file pages).
- **memtight.py timed the queries it warmed with.** `memfresh.py` restarts Postgres and drops the
  page cache for each engine and setting, warms with queries 0 to 299 and times 300 to 599 once.
  With the old labels ("4 GB", true about 2.3 GiB): proven's median 1.6 to 2.6 times lower than
  PRISM's, its p95 1.5 to 2.5 times higher. At true 4 GiB and 3 GiB (REPORT, "Fresh queries at true
  memory budgets"): proven's median 1.4 to 3.0 times lower at every recall; its p95 1.5 to 2.4
  times PRISM's. At 3 GiB, proven gives 0.997 in 19.4 ms, PRISM 0.998 in 37.3 ms.
- **Why the slow queries are slow** (`where3.py`, 1,024 lists, 4 GiB). Slowest 5%: 127.5 ms, 112
  ms on the CPU, 30.7 MiB read. Profile: 53% of the CPU in `madvise`, 25% in `iowrite16` (the
  virtio doorbell: one hypervisor exit a read, since each `madvise` call submits its own). A test
  of 20,000 cold pages: `madvise` a page, 157 ms system CPU; io_uring 64 a submit, 82 to 91 ms;
  the same wall time (317 to 332 ms: about 60,000 reads a second). So the slowest queries are bound
  by the pages they read; io_uring would only save CPU.
- **Longer sketches** (lab, Cohere 1M, 1,000 lists, records, 200 queries, 160 lists probed): rows
  past the sketch 559, 292 and 274 a query at 256, 384 and 512 bits; scattered pages 290, 168 and
  154 (p95 1,018, 546 and 481); list-scan pages 2,025, 2,659 and 3,348; median in memory 0.84,
  1.29 and 1.63 ms. 384 bits halve the rows read at random, at about 1.5 times the CPU in memory.
- **384-bit sketches at 10M** (`sketch_dims = 384`, 1,154 s; memfresh, true budgets). At 4 GiB:
  768 lists at a share of 0.35 (0.986) 8.31 ms, p95 18.9 (PRISM nprobe 160, 0.984: 13.0, p95 22.1);
  2,048 (0.998) 17.4, p95 45.3 (PRISM 640, 0.998: 31.0, p95 43.6); 3,072 at 0.6 (0.9993) 26.3, p95
  80.5 (PRISM 1,280: 54.4, p95 72.0). At 3 GiB the p95 is 10% to 18% above PRISM's. proven reads
  1.1 to 4.5 MiB a query from disk, PRISM 2.3 to 16.6 (PRISM's shared buffers hold 2 GB of its
  index, which the page cache then does not need to). With 384 bits at a share of 0.5, recall stops
  near 0.9987 (all memory, 2,048 and 4,096 lists alike); 0.6 gives 0.9997 at 2,048 lists in 13.6 ms,
  0.75 gives the same recall with 3 times the rows past their sketches (p95 153 ms at 4 GiB).
- **The near and far records** (a row's levels 0 and 1 in one record, levels 2 and 3 in another): an
  LRU replay of the lab's page streams (Cohere 1M, 1,000 queries, the second 500 counted) gave 0% to
  12% fewer misses than one record a row at caches of 20% to 70% of the file. Of the rows read at
  level 0, 99% go on to level 1 and 28% to level 2, so the near record is half the record. Not built.
- **384 against 256 bits with all memory** (the 256-bit index built again on the same build, 1,343 s;
  two runs each, PRISM in each session). 384 bits: median 20% to 65% higher, p95 6% to 38% lower,
  4-client throughput the same or up to 25% higher up to 0.996 recall (1,065 to 1,190 q/s at 0.981
  against 943 to 955). 256 bits at 0.9997: 7.83 to 8.32 ms, p95 19.6; 384 at a share of 0.6: 13.6,
  p95 18.5. PRISM's best (0.9987): 35.9 to 38.9 ms. The pg10m index is 256 bits again.

## P41. Writes under load: folds in a background worker, a copy per query, and PRISM's lost rows (2026-12-07)

The question (from the red-team list): is proven only fast when nothing writes? Three clients
insert, one row a transaction, while one client queries all the while (`lab/vec/writes.py`, x86,
4 cores, Cohere: 800k rows built, grown to 1M; fsync, synchronous commit and full page writes on).

- **Folds in a background worker** (pg_proven b67a903, `src/fold.rs`). The insert that brings the
  unfolded rows to the fold line (both 10,000 and a sixteenth of the folded rows) starts a dynamic
  background worker that folds, and goes on. The insert folds itself when
  `proven.background_fold` is off, for a temporary table, during binary upgrade, when no worker can
  start, or when the index's last worker failed in the last minute; at four times the line it
  waits for the fold lock. A table in the DSM registry holds one slot per fold under way (64);
  a slot left by a failed worker, or one that never started, goes to another index after its
  wait (71c8064). A fold also writes its cache file out as it fills, not in one burst at the end
  (in 73fc85b, 8 MB at a time, each piece on disk before the next; see below). Tests: check.sql (a worker folds; the same answers during and
  after; with the setting off, the insert folds), once.py W1 (three writers cross the line three
  times; three folds, all by workers; 61 checks during, 0 differ, primary and standby; a
  temporary table folds in the insert, with no worker). once.py 65/65.
- **A copy of the whole delta in every query that followed an insert** (fixed in 71c8064). The
  first run with the worker gave query p99 18.2 ms during inserts (VectorChord: 4.6 ms). The
  slow queries came in the seconds before each fold, as the unfolded rows grew. `delta_cost.py`
  (800k rows built, folds off, one insert before each query) showed it linear in the delta: 1.15,
  2.40, 3.45, 6.63, 12.0, 16.4 and 18.9 ms in median at 0, 5k, 10k, 20k, 30k, 40k and 48k unfolded
  rows; with no inserts, about 1 ms at every size. The cause: `store::live` cloned its `Rc` out of
  the backend's map, so `Rc::make_mut` saw two holders and copied the delta before adding the new
  rows. It now takes the entry out of the map first: 1.0 ms at every size. It still copies when a
  scan open in the backend holds the old delta; check.sql now holds a cursor open across inserts
  and queries in one transaction (its rows, and 240 queries after, as the sequential scan's).
- **At 1M, three writers, after the fix** (one run each, the same session):

  | engine | rows/s | insert p50 / p99 / max ms | over 100 ms / 1 s | query p50 / p99 / max ms during | recall after |
  |---|---|---|---|---|---|
  | proven (worker folds) | 3,006 | 0.85 / 2.1 / 622 | 40 / 0 | 0.90 / 1.7 / 51 | 0.9727 |
  | proven (insert folds) | 3,074 | 0.85 / 1.9 / 1,304 | 28 / 3 | 0.92 / 1.7 / 44 | 0.9727 |
  | VectorChord | 4,210 | 0.64 / 2.2 / 266 | 3 / 0 | 2.57 / 4.2 / 9 | 0.9617 |
  | HNSW | 876 | 3.28 / 6.6 / 140 | 15 / 0 | 3.21 / 5.1 / 26 | 0.9760 |
  | PRISM | (a writer failed) | 0.35 / 1.3 / 252 | 2 / 0 | 2.77 / 4.3 / 8 | not measured |

  proven's queries are the fastest during inserts; VectorChord inserts 40% more rows a second and
  has fewer slow inserts. proven's 40 slow inserts came in eight bursts: four within 2 s of a fold
  (21 inserts), one as the writers started, three elsewhere with no checkpoint in the window.
- **PRISM loses rows under concurrent inserts.** In `writes.py` one of PRISM's three writers
  failed in 2 of 2 runs, within its first 100 inserts: `unexpected data beyond EOF in block ...`
  (PostgreSQL's hint blames the kernel). The cause is in pg_vectorsearch (b7cef3d),
  `src/pg/bufstorage.c`: `pg_new_page` takes a new page with `ReadBufferExtended(P_NEW)` and no
  relation extension lock. Since PostgreSQL 16, `P_NEW` passes `EB_SKIP_EXTENSION_LOCK`, so two
  inserts can be handed the same block: PostgreSQL raises that error only when the first has
  already written the page; otherwise both use it. `prism_race.py` (100k built, 60,000 inserted,
  each inserted row then searched for by its own vector at nprobe 10,000, and looked for in the
  posting pages with `prism_tids_clusters`): one writer, 0 missed; three writers, 1,692 missed by
  the search and 13 gone from the pages, with no error; eight, 1,040 missed, 14 gone, and one
  insert failed (`buffer io ... is not owned by resource owner Portal`).
- **The same race test on the others** (`RACE_ENGINE`, one and eight writers): proven (exact) and
  VectorChord (all 2,000 lists) found all 60,000 inserted rows and the 1,000 built rows sampled.
  HNSW at ef_search 1,000 missed 11 and 7 inserted rows and 7 and 8 built ones, with one writer
  as with eight: misses of its graph, not of concurrency.
- **What the slow inserts wait on.** `writes.py` with `WRITES_SAMPLE=1` reads `pg_stat_activity`
  every 10 ms (wait event, query start). In a proven run with 39 inserts over 100 ms in 8 bursts,
  every sample of a slow insert taken after it had run 50 ms found it on the WAL: the `WALWrite`
  lock (5,663 samples of all inserts) or `WalSync` (4,634), not on any index lock or page. The
  bursts come at two kinds of times:
  - near folds: a fold writes a 770 MB cache file at 1M rows. 71c8064 asked the kernel every 50 ms
    to start writing all of the file that was dirty, so hundreds of MB sat in the disk's queue
    ahead of each commit's WAL fsync. 73fc85b (`store::write_out`) sweeps the file in 8 MB pieces
    with `sync_file_range(WAIT_BEFORE | WRITE | WAIT_AFTER)` while it fills, every 20 ms, and once
    more at the end. Inserts over 100 ms within a second of a fold: 21 (max 245 ms) in run A, 12
    (max 213 ms) in run B; 5 (max 171 ms) in one sampled run.
  - about every 30 s, for every engine: the kernel writes out what was dirtied 30 s before
    (`vm.dirty_expire_centisecs` 3000). HNSW's slow inserts came at 34.5, 65.2, 95.9, 126.6, 157.3
    and 188.3 s; VectorChord's at 35.5 s (run A) and 6.0 and 32.6 s (run B); proven's at 30-31,
    35-36 and 66-67 s, with the run's slowest insert (622 ms in A, 478 ms in B). We left the kernel
    settings at their defaults.
- **Run B** (pg_proven 73fc85b; proven, proven with the insert folding, VectorChord in one session):

  | engine | rows/s | insert p50 / p99 / max ms | over 100 ms / 1 s | query p50 / p99 / max ms during | recall after |
  |---|---|---|---|---|---|
  | proven (worker folds) | 2,679 | 0.98 / 2.5 / 478 | 23 / 0 | 1.11 / 2.2 / 269 | 0.9727 |
  | proven (insert folds) | 2,754 | 0.94 / 2.3 / 1,514 | 21 / 3 | 1.10 / 2.2 / 65 | 0.9727 |
  | VectorChord | 3,710 | 0.72 / 2.5 / 224 | 6 / 0 | 4.07 / 6.9 / 15 | 0.9670 |

  VectorChord's query median was 2.57 ms in run A and 4.07 in run B, and its insert rate 4,210
  and 3,710: this host varies by that much between sessions.
- **The insert-rate gap is CPU.** `lab/vec/insert_profile.py`: one client, one row a transaction,
  into the 800k index. `synchronous_commit` off: proven 0.41 to 0.46 ms a row, VectorChord 0.18.
  On: 0.69 to 0.70 and 0.51. perf on proven's backend (off): 20.6% in `rank_vnni` (ranking the
  15,623 centres to choose the new row's list) and 17% in `rotate_avx512` (the 768 by 768
  rotation). Not changed: a faster choice of list (say, ranking a coarse level of centres first)
  is a change to the proven crate and to which list a row goes to, and would need its own recall
  check.

## P42. A review of the background folds, and a fold that answers a cancel (2026-12-07)

An agent reviewed the fold worker of P41 (pg_proven 73fc85b) for faults a competitor's engineer
could find. It found seven kinds. pg_proven 7a7eedf fixes five, each with a part of once.py's W2,
and documents one; of the minor ones, two are fixed and three are left (below). A run of the full
suite on 7a7eedf then found an eighth fault, fixed in 027445c (with proven bfafce5).

- **SIGTERM.** The fold and rebuild workers kept the default SIGTERM handler for background
  workers (`bgworker_die`), which raises FATAL inside the signal handler. In a critical section (a
  WAL insert or flush) that is a PANIC and a restart of the whole server; in the allocator or under
  a spin lock, a worker that never exits. They now use Postgres's `die`, which sets a flag, and
  end at their next check for interrupts. They register their exit callback before they claim a
  slot in the registry.
- **Autovacuum cancelled.** In PostgreSQL 18 a page lock goes through the deadlock check (only the
  relation extension lock is exempt). A worker, or an insert at four times the line, that waited in
  the fold lock's queue behind autovacuum (whose cleanup folds) made autovacuum cancel itself after
  `deadlock_timeout`. The worker now only tries the lock (whoever holds it is folding); the insert
  tries it every 10 ms.
- **A write error lost.** `sync_file_range` with `WAIT_AFTER` takes a write error from the file,
  so the final `fsync` returned 0 and a fold could publish a cache file the disk never held. Each
  call's result is now checked, and the first error fails the file (fault point
  `cache_write_eio`).
- **No cap.** Each index could start a worker; they share `max_worker_processes` with parallel
  query and replication. `proven.max_fold_workers` (default 2) caps them on a server; an index that
  finds them busy waits for a later insert.
- **A thread that cannot start.** The writeback thread is optional (if it cannot start, the file
  is written after the fill), and every thread the extension starts begins with all signals
  blocked, so Postgres's handlers run on the backend's thread only.
- **Minor:** the slot timers use the monotonic clock; the slot spin backs off. Left: a slot is
  freed without checking the pid that holds it (only its own worker frees it); the writeback calls
  on tmpfs, where they do nothing; and `proven.inject_fault`, a session setting, does not reach a
  worker (W2 injects its faults in a fold by hand).
- **Documented, not changed:** a fold worker holds off `DROP DATABASE` (and `ALTER DATABASE
  RENAME`, `CREATE DATABASE ... TEMPLATE`) for up to 5 s, as a session does; `WITH (FORCE)` ends
  it.
- **The eighth: a fold did not look for interrupts while it wrote its cache file.** It writes the
  whole cache (770 MB at 1M rows, 7 GB at 10M), so a cancel, `statement_timeout`, a shutdown or
  `pg_terminate_backend` waited for the fold's end (about 30 s at 10M with the cache out of
  memory). W2's termination part showed it: of 8 workers, all 8 finished their folds and exited
  with code 0, and the 3 terminations arrived after each fold's work. proven bfafce5 adds
  `Fold::write_with`, which calls back every 8,192 rows and sketch lanes; pg_proven checks for
  interrupts there and in the filter columns' loop. A fold stopped while it writes changes nothing
  and removes its file (an ERROR unwinds through the writing; a FATAL removes it as the backend
  exits).

once.py W2 (one node; `log_min_messages = debug1`, `autovacuum_naptime = 1`, `deadlock_timeout =
100ms`, `proven.max_fold_workers = 1`):

| part | 73fc85b (before) | 7a7eedf | 027445c |
|---|---|---|---|
| (c) cache write fails (EIO) | fails: no fault point; the fold publishes | passes: the fold fails with "Input/output error", the old cache stays, exact, the next fold works | passes |
| (d) cap of 1, four tables at once | fails: 2 workers at once | passes: 1 at a time, all exact | passes |
| (a) workers terminated in their folds | passes (5 and 6 kills, no crash) | fails its own count: 3 kills, all after the fold's work (tables of 25k rows) | passes: 6 of 6 terminated workers stopped in their folds, gone in 0.02 to 0.03 s (tables of 100k rows) |
| (e) a fold by hand under `statement_timeout` | not run | not run | passes: an equal fold took 0.38 s; timed out at 0.19 s, the error came at 0.24 s; nothing moved on, no file left |
| (b) autovacuum every second, writers crossing the line | passes (0 cancelled) | passes (6 autovacuums, 0 cancelled) | passes (6 autovacuums, 0 cancelled) |

The old build passes (a) and (b) because both hazards depend on timing: a FATAL inside the
handler is harmless unless it lands in a critical section, and the autovacuum cancel needs the
worker to queue for the lock while autovacuum folds. Neither reproduced here; the fixes follow
from PostgreSQL's source (`bgworker.c`, `lock.c`).

The first W2 run on 027445c failed two parts, both in the test: (e) stopped 0.29 s into a 0.38 s
fold, 0.10 s after its timeout, against a bound of three quarters of the fold's time (an ERROR
also waits, as it unwinds, for the writeback thread's piece of 8 MB; `strace` of a 200k-row fold:
11 ms to plan, 210 ms to fill the file, 40 ms to write out the rest, 21 ms to checksum it, 189 ms
in `msync`); the bound is now half the fold's time plus 0.2 s. (b) counted 1 cancelled
autovacuum in a log read after the test's own `ALTER TABLE ... autovacuum_enabled = false`, which
waits for a running autovacuum and cancels it as any DDL does. The test now reads the log before
that and prints what a cancelled autovacuum blocked. The second run passed every part, (b) with 0
cancelled. (e) was not run on 7a7eedf; with no check in the writing, its fold would finish and
move on before the timeout's ERROR.

Tests:

- 7a7eedf: check.sql, 233 comparisons, 0 differ (the same output as 73fc85b's); once.py 69 of
  70 (the failure is (a) above).
- 027445c: check.sql, the same 233 comparisons and ERROR lines as 7a7eedf's; once.py 71 of 71.
- robust.py on 73fc85b: 12 of 15 pass; `approx` made 499 checks during 477,414 writes and 45
  folds, 0 invalid; `dump` ran out of disk (the test cluster and its dump filled it), and
  `partition`, `files` and `check_sql` did not run.
- proven bfafce5: the crate's tests, with a new one that `write_with` writes what `write` does and
  calls back once every 8,192 rows and sketch lanes.

## P43. OpenAI 500k on x86: 1,536 dimensions, LIMIT 100, and a plan the harness did not check (2026-12-07)

The question: do the OpenAI results from ARM (P13 to P19) hold on x86, at LIMIT 10 and at LIMIT
100? pg_proven 027445c (proven bfafce5), PostgreSQL 18.7. The VectorDBBench layout: 500k rows of
1,536 dimensions, cosine, the vector column TOASTed (the default), 500 queries (300 at LIMIT 100).
`openai_score.sh` (scratch) builds each engine's index, sweeps it with one client, with 8 clients
and at LIMIT 100, then drops it.

**The machine changed during the run.** The container restarted at 06:52, during PRISM's runs.
After the restart this machine reads memory about half as fast: proven's exact search took 13.7
ms before and 24.0 to 24.6 ms after, PRISM at 640 lists 12.5 ms before and 22.2 to 26.0 ms
after. I do not compare rows from before the restart with rows from after it. Every row in the
tables below is from after it, in one session (07:05 to 08:39).

LIMIT 10, one client, median ms (PRISM's second number is the run before the plan check, on the
same index: its medians move by up to 25% between runs):

| recall about | proven | PRISM | VectorChord | HNSW |
|---|---|---|---|---|
| 0.85 | 0.8592 in 1.095 | 0.8556 in 0.773 (0.936) | 0.8504 in 0.986 | 0.8152 in 1.053 |
| 0.91 | 0.9158 in 1.117 | 0.9180 in 1.046 (1.242) | 0.9108 in 1.266 | 0.8974 in 1.368 |
| 0.95 | 0.9528 in 1.104 | 0.9596 in 1.688 (1.540) | 0.9484 in 1.841 | 0.9486 in 2.259 |
| 0.98 | 0.9790 in 1.256 | 0.9812 in 1.986 (2.681) | 0.9714 in 3.494, 0.9834 in 6.015 | 0.9792 in 3.558 |
| 0.99 | 0.9914 in 1.525 | 0.9920 in 3.665 (4.130) | 0.9924 in 11.996 | 0.9918 in 6.462 |
| 0.996 | 0.9964 in 1.901 | 0.9964 in 6.884 (7.188) | | 0.9956 in 10.619 |
| 1 | exact in 24.6 | 1.0000 in 22.2 (26.0), 640 lists | | |

A sequential scan takes 2,659 ms. DiskANN (pgvectorscale, built in 1,623 s; not run at LIMIT
100): 0.8822 in 4.52 ms, 0.9406 in 6.86, 0.9732 in 9.32, 0.9878 in 12.18, 0.9904 in 16.55, 0.9964
in 23.89 and 0.9986 in 53.76; with 8 clients 1,181, 679, 505, 379, 295, 199 and 90 queries a
second. proven is 6.2 times faster near 0.94 and 10.9 times near 0.99, and serves 8.4 times its
queries a second there.

8 clients, queries a second:

| recall about | proven | PRISM | VectorChord | HNSW |
|---|---|---|---|---|
| 0.85 | 3,384 | 4,440 | 4,043 | 2,313 (0.815) |
| 0.91 | 3,350 | 3,287 | 2,937 | 1,824 (0.897) |
| 0.95 | 3,190 | 2,512 (0.960) | 2,134 | 1,608 |
| 0.98 | 2,872 | 1,885 | 1,435 (0.971), 851 (0.983) | 1,344 |
| 0.99 | 2,475 | 1,118 | 453 | 689 |
| 0.996 | 2,165 | 726 | | 379 |
| exact | 224 | 208 (640 lists, 1.0000) | | |

HNSW at 1,000 `ef_search`: 0.9988 in 29.1 ms, 142 queries a second with 8 clients. Builds: proven
71 s, PRISM 76 s, VectorChord 112 s, HNSW 532 s (503 s on ARM), DiskANN 1,623 s.

LIMIT 100, one client, recall of the true 100 nearest, median ms:

| proven | PRISM | VectorChord | HNSW |
|---|---|---|---|
| 0.7530 in 2.783 | 0.7451 in 4.152 | 0.7517 in 2.441 | 0.7944 in 4.815 (ef_search 80) |
| 0.8398 in 3.185 | 0.8518 in 5.220 | 0.8357 in 2.799 | 0.9632 in 6.946 (160) |
| 0.9045 in 3.468 | 0.9203 in 6.442 | 0.9005 in 3.224 | 0.9860 in 11.770 (320) |
| 0.9496 in 4.121 | 0.9633 in 7.600 | 0.9441 in 4.892 | 0.9952 in 21.731 (640) |
| 0.9778 in 4.356 | 0.9859 in 9.630 | 0.9715 in 7.835 | 0.9975 in 30.495 (1,000) |
| 0.9921 in 4.628 | 0.9953 in 12.921 | 0.9870 in 13.508 |  |
| exact in 31.6 | 0.9999 in 28.4 | | |

What holds from ARM:

- **Against HNSW**, proven is ahead at every recall, by about what it was on ARM: 2.0 times at
  0.95, 2.8 at 0.98, 4.2 at 0.992 and 5.6 at 0.996 (ARM: 2.1, 2.7, 4.1, and 10 at 0.998). With 8
  clients it gives 1.5 to 5.7 times HNSW's queries a second. At LIMIT 100, HNSW returns at most
  `ef_search` rows, so below 160 it cannot find 80% of the 100; from 160 up proven is 1.65 times
  faster at 0.963 and 2.6 times at 0.986.
- **Against VectorChord**, from 0.91 up, by about what it was on ARM: 1.1 times at 0.91, 1.7 at
  0.95, 2.8 to 4.5 at 0.97 to 0.98, 7.9 at 0.992 (ARM: 1.2, 1.8, 4.2, 6.7). With 8 clients: 1.5
  times its queries a second at 0.95, 5.5 at 0.99.
- **Against PRISM**, from 0.95 up: 1.3 to 1.5 times at 0.96, 1.6 to 2.1 at 0.98, 2.4 to 2.7 at
  0.992, 3.6 to 3.8 at 0.996 (the ranges are PRISM's two runs). With 8 clients: level at 0.91,
  1.3 times at 0.95, 2.2 at 0.99, 3.0 at 0.996.

Where proven loses:

- **Near 0.85 at LIMIT 10.** PRISM is 1.2 to 1.4 times faster (0.773 to 0.936 ms against 1.095),
  VectorChord 1.1 times. With 8 clients PRISM gives 1.31 times proven's queries, VectorChord 1.19.
  On ARM proven was level with VectorChord here (0.331 against 0.356 to 0.442 ms); PRISM was not
  run on OpenAI on ARM.
- **LIMIT 100 below 0.90.** VectorChord is 8% to 14% faster (2.441 against 2.783 ms at 0.75,
  3.224 against 3.468 at 0.90). From 0.94 up proven is ahead (1.2 times at 0.94, 1.8 at 0.97, 2.9
  at 0.987 to 0.992). proven is ahead of PRISM at every LIMIT 100 point (1.5 to 2.8 times).
- **`proven.recall` at LIMIT 100.** Its table is of the true 10 nearest. At LIMIT 100 the targets
  0.9, 0.95 and 0.99 found 0.84, 0.90 and 0.978 of the true 100. The pg_proven README now says so
  (920fcac).

Why proven is slower at low recall here. `perf` of the backend at 32 lists (before the restart,
0.86 ms a query): pg_proven 60% of samples, of which the query's rotation (`rotate_avx512`) is 30%;
Postgres 27% (the TOAST index lookups, buffer mapping and heap reads of the executor's check of
each candidate); kernel and libc 10%. One list costs 0.78 ms, 32 lists 0.86: the cost is nearly
all fixed. The rotation multiplies the query by the PCA basis, 1,280 coded coordinates by 1,536
f32 values, 7.9 MB a query, which this core reads from L3 at 27 GB/s: 0.28 ms. A C test of the
same product gave 27 GB/s from a file map, from anonymous memory, with huge pages and with
software prefetch 256 to 1,024 bytes ahead. PRISM rotates with a randomized Hadamard transform
(`fast_rotate.h`), which reads no matrix. Three things that did not help:

- A 16-bit basis. The bounds add `2 kappa |a| |b|` to every row's interval, where kappa is how far
  the stored basis is from orthonormal; at 16 bits kappa is at least 1e-3, as much as the gap
  between neighbours.
- `coded_dims = 768` (a 4.7 MB basis): no faster (1.048 ms at 32 lists against 0.915 to 1.027),
  as looser bounds send more TOASTed rows to the executor.
- `proven.hedge` 0.1, 0.25 and 0.4 at 16 to 128 lists: the same recall, the same time within noise.

A basis that is PCA for the leading coordinates and a fast transform for the rest would remove
most of the cost; that is a change to the kernel's design, not made here.

**A fault in the harness.** PRISM's 8-client run at 640 lists ran for 21 minutes: the planner
had chosen a parallel sequential scan with a sort, as PRISM's cost estimate grows with its list
count and the TOASTed table looks small (its heap is 3,248 pages, 25 MB). pgbench.py measured whatever
plan it got. Now every engine with an index runs with `enable_seqscan` off, in the one-client
sweep and in each throughput client, and the run stops unless EXPLAIN shows the engine's own
index (39f6ae2). No row published before is affected: no 8-client PRISM row at 640 lists exists,
and the one-client row at 640 lists (26 ms) is twice the 320-list time, as an index scan is.

ARM against x86 for the same engine and setting: proven at 32 lists is 2.6 times slower here
before the restart and 3.3 times after (0.331 ms on ARM, 0.870 and 1.095 here); VectorChord at 10
probes 2.2 times after it (0.442 -> 0.986).
Exact search, which reads the whole cache, is 4.2 times slower than on ARM before the restart
and 7.5 times after it. That points to memory speed, which was not measured on ARM.

## P44. 3,072 dimensions on x86: a synthetic lift, halfvec, a drifting host, and the rotation's share (2026-12-07)

The question: does proven hold at 3,072 dimensions, the size of OpenAI's text-embedding-3-large?
This lab's machine cannot reach a real 3,072-d set, so `lab/vec/lift.py` placed OpenAI 500k's
first 200,000 rows (and its queries) in 3,072 dimensions. Each vector is rotated into 1,536 of
the 3,072 directions; noise of 0.3 times its length is added in the other 1,536; then it is
normalized. The noise is 8% of each row's variance, spread evenly over 1,536 directions. The
ground truth was computed again, exactly, in 3,072 dimensions; the lift kept 0.892 of each
query's original top 10. This is a hard case for proven. Its default keeps codes for as many
coordinates as leave 0.6% of the variance past them; on this flat noise floor that is about
2,768, so the basis a query is rotated by is 2,768 by 3,072 floats, 34 MB (`proven_index_info`'s
`model_bytes`: 34,021,840). Real embeddings have a spectrum that falls off, and keep fewer.
pg_proven 027445c throughout.

**pgvector HNSW refuses `vector(3072)`:** "column cannot have more than 2000 dimensions for hnsw
index". It ran on `halfvec(3072)`, which it takes up to 4,000 dimensions.

### A host that drifts

The container restarted twice today (about 06:52 and 09:06). Within one session the host's speed
also drifted: a `sweep.py` pass at 09:04 found proven at 32 lists in 2.11 ms, against 2.37 ms in
`pgbench.py` at 08:42 and 2.73 ms in `sweep.py` after the restart, on the same index settings.
The harnesses agree with each other at one time: `sweep.py` on the index `pgbench.py` built gave
2.53 ms at 32 lists and 4.14 at 512, against `pgbench.py`'s 2.51 and 4.01 minutes before; a
plain index (no filter columns) gave 2.73 and 3.97. So engines timed one after another can differ
by 20% to 30% from the host alone, enough to turn a close result.

`lab/vec/turns.py` (f9f4c79) times several indexes in turn: each spec runs once a round (50
untimed queries, then 300 timed), the order turns by one each round, and the result is the
median of five rounds' medians. The tables below are from it, in one session after the second
restart. Each index was built by `pgbench.py` (`dims3072.sh`, `turns3072.sh`), sequential scans
off and each plan checked.

### Results, engines in turn

`vector(3072)`, LIMIT 10, 300 queries:

| recall | proven | PRISM | VectorChord |
|---|---|---|---|
| ~0.88 | 0.8797 in 2.51 ms | 0.8590 in 1.30 ms | 0.8947 in 1.48 ms |
| ~0.94 | 0.9377 in 2.72 ms | 0.9340 in 1.65 ms | 0.9457 in 2.26 ms |
| ~0.975 | 0.9703 in 2.86 ms | 0.9763 in 2.54 ms | 0.9780 in 4.04 ms |
| ~0.988 | 0.9873 in 3.21 ms | 0.9890 in 3.64 ms | 0.9897 in 7.70 ms |
| ~0.997 | 0.9980 in 4.03 ms | 0.9963 in 6.22 ms | |

`halfvec(3072)` (recall against the float32 truth, so no engine reaches 1.0):

| recall | proven | HNSW | VectorChord |
|---|---|---|---|
| ~0.89 | 0.8850 in 3.24 ms | 0.9127 in 2.19 ms | 0.8940 in 1.76 ms |
| ~0.95 | 0.9347 in 3.34 ms | 0.9583 in 3.02 ms | 0.9450 in 2.83 ms |
| ~0.97 | 0.9660 in 3.94 ms | | 0.9723 in 4.57 ms |
| ~0.984 | 0.9853 in 4.20 ms | 0.9837 in 4.65 ms | 0.9833 in 8.17 ms |
| ~0.995 | 0.9963 in 5.16 ms | 0.9933 in 8.03 ms | |

The host had slowed by the halfvec rounds (proven's and HNSW's halfvec builds took 30% to 55%
longer than in the session before): proven took 28% longer on `halfvec` than on `vector` here,
against 11% one after another. Compare within a table, not across them.

### Results, engines one after another (the session before the second restart)

These add 4 clients, the highest recalls, exact search, builds and sizes. Each engine was built,
swept and dropped in turn (`dims3072.sh`), so the host's drift applies.

| | proven | PRISM | VectorChord |
|---|---|---|---|
| ~0.9995 | 0.9993 in 5.22 ms | 0.9997 in 12.1 ms | (0.9947 in 31.3 ms at most) |
| all lists | exact (proven) in 40.7 ms | 1.0000 in 24.9 ms at 320 lists, 41.2 at 640 (not proven) | |
| 4 clients ~0.88 | 1,594 queries/s | 2,694 | 2,439 |
| 4 clients ~0.97 | 1,402 | 1,256 | 1,178 |
| 4 clients ~0.988 | 1,127 | 889 | 557 |
| 4 clients ~0.998 | 1,062 | 606 | |
| build | 98 s | 48 s | 29 s |
| index | 669 MB (38 MB of pages, a 631 MB cache file) | 167 MB | 3,233 MB |

| `halfvec(3072)` | proven | HNSW | VectorChord |
|---|---|---|---|
| ~0.999 | 0.9990 in 4.79 ms | 0.9993 in 28.3 ms | |
| all lists | 0.9997 in 37.1 ms (exact on halfvec) | | |
| 4 clients ~0.89 | 1,564 | 2,126 (0.909) | 3,077 |
| 4 clients ~0.984 | 1,303 | 986 | 991 |
| 4 clients ~0.995 | 1,072 | 627 (0.9937) | 535 (0.9887) |
| 4 clients ~0.999 | 939 | 145 | |
| build | 82 s | 232 s | 22 s |
| index | 38 MB of pages and a cache file of the same codes (631 MB on `vector`) | 1,562 MB | 1,667 MB |

A sequential scan takes 1,277 ms.

### What holds

From about 0.98 recall up proven is the fastest Postgres index at 3,072 d, as at 1,536 and 768.
In turn: 1.13 times PRISM at 0.988 and 1.54 at 0.997; 2.4 times VectorChord at 0.988, whose
recall stops near 0.995; on halfvec 1.11 times HNSW at 0.984 and 1.56 at 0.995, 1.95 times
VectorChord at 0.984. One after another: 2.3 times PRISM at 0.9995 and 5.9 times HNSW at 0.999.
With 4 clients it serves 1.3 to 6.5 times the others' queries from 0.98 up. Its stored index
(669 MB) is a fifth of VectorChord's, which keeps every vector, and under half of HNSW's on
`halfvec`; PRISM's is smaller (167 MB). It is the only one with
an exact mode; on this flat noise floor the proof reads deep into most rows (40.7 ms, a
sequential scan 1,277 ms), and PRISM reaches 1.0 on these 300 queries, without proof, in 24.9 ms.

### Where proven loses

Below about 0.95 recall all three others are faster, and by more than at 1,536 d: PRISM 1.9
times at 0.86 to 0.88 and 1.6 times at 0.93 to 0.94; VectorChord 1.7 and 1.2 times on `vector`,
1.8 and 1.2 times on `halfvec`; HNSW on `halfvec` 1.5 times at 0.89 to 0.91 (at higher recall)
and 1.1 times at 0.94 to 0.96. From 0.95 to 0.98 PRISM still is, by 1.13 times at 0.97 to 0.976.
With 4 clients PRISM serves 1.7 times proven's queries at 0.86 to 0.88, VectorChord on `halfvec`
2.0 times.

**Why.** `perf` of the backend at 32 lists (`qloop.py`, 15 s): `rotate_avx512`, the product of
the query and the 34 MB basis, is 48% of all samples. Reading pages from disk was another 10%
(the loop reached queries whose TOAST pages were cold after the restart); the scan's own work
is a few percent each (`dot_avx512` 2.7%, `Segment::scan` 2.4%, the sketch sweep 1.3%). Eight lists
cost about as much as 32 (2.23 against 2.73 ms in `sweep.py`): the cost is the fixed one. At 32
lists a query reads about 178 buffers, the heap and TOAST pages of about 30 rows the executor
checks.

**Fewer coded coordinates do not help.** `coded_dims` shrinks the basis but leaves more of each
row past its codes, so the bounds are looser and more rows go to the executor, each a 12 KB TOAST
read (`sweep.py`, 300 queries, one session; the recall at each list count is the same for all
three, as the lists choose the rows):

| lists | default (2,768; 34 MB) | `coded_dims = 2048` (26 MB) | `coded_dims = 1024` (13 MB) |
|---|---|---|---|
| 8 | 2.23 ms | 2.82 | 7.72 |
| 32 | 2.73 | 3.26 | 22.2 |
| 128 | 3.06 | 4.57 | 65.2 |
| 512 | 3.97 | 5.78 | 144 |
| build | 99 s | 91 s | 606 s |

(The 1,024 build is slow for the same reason: its recall measurement runs exact searches.) The
default's choice is the right one here; the fixed cost has to come from the rotation itself.
A sub-agent is testing an f16 copy of the basis for searches that need not prove (P45).

## P45. The basis in 16 bits: a faster rotation for searches that need not prove (2026-12-07)

The question: P44 found that at 3,072 dimensions the product of the query and the basis
(`rotate_avx512`) is 48% of a backend's samples at 32 lists. The basis is 2,768 by 3,072 floats,
34 MB, so it is read from the last-level cache at best, once a query. A search of some lists
already gives up rows. Can it read a copy of half the bytes?

**What changed.** A sub-agent wrote the kernel side; I reviewed it, added a switch, and put it in
Postgres.

- proven 9a1040a and c391e7f: `HalfBasis`, the basis rounded to f16 (to nearest, ties to even).
  A process makes it the first time an approximate search reads a segment, and keeps it beside
  the segment; the stored format does not change. It takes 55 ms at 3,072 dimensions, 12 ms at
  1,536 and 2.5 ms at 768, and 17 MB, 3.8 MB and 0.8 MB of the process's own memory.
- Two kernels widen each 16 entries to f32 as they load them (AVX-512, and AVX2 with F16C), then
  do the same sums in the same order as the f32 rotation. A test checks that they give the bits
  of a plain loop, and another that `half_of` matches the machine's own conversion on 600,000
  values, every midpoint included. ARM has no f16 kernel here and keeps the f32 basis.
- What the rounding does to the rotated query is not bounded the way f32 arithmetic is. The cheap
  worst-case bound, |E|_F |a|, is 1.1e-2 |a| at 3,072 dimensions: 16 times what the guard already
  charges for f32 rounding, and charged so it would widen every bound. The kernel instead treats
  each entry's rounding as it already treats a row's codes: independent, and uniform within half
  a spacing. The guard takes six standard deviations of a row's share of it, the unseen part of
  the query takes the expected length of E a plus six deviations, and `spread` adds its variance.
  Measured on 50 queries, |E a| was 1.96e-4 |a| at 3,072 dimensions, as the model says. The
  bounds of the rows an approximate search returns are therefore true at six standard deviations
  of that rounding, not proven. A search of every list, a search at a tail of 1, and a search
  within a radius use the stored f32 basis: their hits were hashed (id and both bounds) on 200
  queries at three sizes, and are bit for bit those of the build before.
- An int8 copy was tried and dropped: faster at 8 and 16 lists, slower from 128, with 20% to 33%
  more rows handed to the executor, and a test failed under it.
- proven 3276cb0: `Tail::half_basis`, so a host can turn it off. pg_proven 48d3351:
  `proven.half_basis` (on by default; a session can set it off).

**In the kernel alone** (`provenlab`, 1,000 queries, one thread, f32 and f16 alternated on one
saved segment, median of rounds): at 3,072 dimensions 1.25 to 1.60 times faster from 512 lists
down to 8 (32 lists: 1.732 to 1.131 ms); at 1,536, 1.10 to 1.37 times; at 768, 1.18 times at 8
lists, 1.0 to 1.1 from 32, and 0.95 at 512 (the f32 basis there is 1.5 MB, so there is little
to gain). Recall moved by at most 0.0001; the executor got 0.2 to 0.5 more rows a query.

**In Postgres, the same index with `proven.half_basis` on and off in turn** (`turns.py`, 300
queries, five rounds, OpenAI 500k lifted to 3,072 dimensions as in P44, `vector(3072)`):

| lists | recall (both) | f16 | f32 | speed-up |
|---|---|---|---|---|
| 32 | 0.8797 | 1.94 ms | 2.66 ms | 1.37 |
| 64 | 0.9377 | 2.27 | 2.90 | 1.28 |
| 128 | 0.9703 | 2.45 | 3.27 | 1.34 |
| 256 | 0.9873 | 2.79 | 3.39 | 1.22 |
| 512 | 0.9980 | 3.30 | 4.02 | 1.22 |

**Against PRISM and VectorChord, in turn** (a second run minutes later, f16 on; VectorChord
rebuilt for it, PRISM from the first):

| recall | proven | PRISM | VectorChord |
|---|---|---|---|
| ~0.88 | 0.8797 in 1.76 ms | 0.8710 in 1.45 ms | 0.9030 in 1.45 ms |
| ~0.94 | 0.9377 in 2.04 ms | 0.9410 in 1.73 ms | 0.9480 in 2.22 ms |
| ~0.975 | 0.9703 in 2.58 ms | 0.9767 in 2.63 ms | 0.9747 in 3.89 ms |
| ~0.99 | 0.9873 in 2.91 ms | 0.9920 in 3.91 ms | 0.9883 in 7.03 ms |
| ~0.997 | 0.9980 in 3.03 ms | 0.9973 in 6.17 ms | |

Against P44 (the f32 basis): PRISM's lead at 0.86 to 0.88 is 1.2 times here, from 1.9; at 0.94
it is 1.2 times, from 1.6. VectorChord's lead at 0.88 is 1.2 times at a higher recall (0.903),
from 1.7. From about 0.975 up proven ties PRISM or wins: at 0.998 it is faster than PRISM at
0.992. Below 0.97 it still loses to both by about 1.2 times. `halfvec` and 4 clients were not run
again; the HNSW comparison on `halfvec` stays as P44 measured it.

**Checks.** The kernel's tests pass, with a new one: with the switch on or off, a proof gives the
same hits, an approximate search's hits keep bounds that hold the true distance, and recall moves
by at most 1%. `check.sql` on the new build: 0 of 152 checks differ.

**The cost.** Each backend that searches an index approximately holds its own copy: 17 MB at
3,072 dimensions. With 200 connections that is 3.4 GB. `proven.half_basis = off` gives it back.
A copy in the cache file, shared by every backend, would not cost it, but changes the format; not
done.

## P46. Many tenants in one index: filters that keep one row in 1,000 and in 10,000 (2026-12-07)

The question: a SaaS product keeps every customer's rows in one table and asks for the nearest rows
of one customer. With 1,000 or 10,000 customers of equal size, a filter keeps one row in 1,000
(1,000 rows) or one in 10,000 (100 rows) of Cohere 1M. Earlier rounds (P03, P17, REPORT "Filtered
search") stopped at one in 100. Does each engine still answer, and how fast? (A partial HNSW index
for each tenant, the fastest answer at one in 100, would mean 1,000 or 10,000 indexes here; not
run.)

**Setup.** Cohere 1M (768 dimensions, `vector`), the filter `id % N = 7`, 200 queries, LIMIT 10,
recall against the exact top 10 of the kept rows. `pgbench.py --keep N` (`tenants.sh`), one engine
at a time, each index built, run at both filters and dropped. proven carries `(id % 10000)`,
`(id % 1000)`, `(id % 100)` and `(id % 10)` as filter columns (one index for every tenant
count). HNSW uses pgvector's iterative scan (`relaxed_order`), VectorChord its prefilter, PRISM
has no filter (the executor drops rows), and a b-tree on the tenant expression with a sort is the
exact baseline. pg_proven 48d3351.

| one row in | proven, exact | b-tree, then sort | sequential scan | HNSW, iterative | VectorChord, prefilter | PRISM |
|---|---|---|---|---|---|---|
| 1,000 | 1.0 in 1.83 ms | 1.0 in 4.82 ms | 1.0 in 56 ms | 0.98 in 227 ms (0.67 in 55 at 20,000 tuples) | 0.88 in 40 ms (320 of 2,000 lists) | 0.38 in 136 ms |
| 10,000 | 1.0 in 1.43 ms | 1.0 in 0.97 ms | 1.0 in 50 ms | 0.975 in 997 ms (0.20 in 62 at 20,000) | 0.52 in 128 ms | 0.04 in 78 to 210 ms |

(The b-tree and the sequential scan ran 20 queries, the others 200; HNSW's unlimited scan ran 20.)

**What held.** The index answered a tenant's query exactly, from its filter column, in under 2 ms
at both sizes: 2.6 times faster than the b-tree at 1,000 rows a tenant, 120 times faster than
HNSW at 0.98, and 22 times faster than VectorChord, which reached only 0.88. A graph or a list
index that does not hold the filter must walk past the other tenants' rows: HNSW's iterative scan
read up to a million tuples to reach 0.975 at one in 10,000, and PRISM, which hands rows to the
executor to drop, found almost none of the tenant's nearest rows.

**What did not hold, 1: `proven.recall` under a narrow filter.** The list count that
`proven.recall` picks came from a table the build measured with no filter. Under a filter the
10 nearest kept rows are farther out, among more lists. Recall of the kept 10 against the lists
read (`proven.probes`, `filtgrid.sh`, pg_proven 48d3351):

| lists | no filter | 1 in 10 | 1 in 100 | 1 in 1,000 | 1 in 10,000 |
|---|---|---|---|---|---|
| 16 | 0.797 | 0.593 | 0.263 | 0.070 | 0.011 |
| 64 | 0.904 | 0.781 | 0.492 | 0.181 | 0.039 |
| 256 | 0.972 | 0.918 | 0.752 | 0.430 | 0.129 |
| 1,024 | 0.998 | 0.985 | 0.940 | 0.766 | 0.336 |
| 4,096 | 1.0 | 0.999 | 0.995 | 0.969 | 0.728 |
| 8,192 | 1.0 | 1.0 | 1.0 | 0.998 | 0.927 |
| all 15,625 (exact), ms | 32.7 | 9.6 | 3.8 | 1.78 | 1.48 |

A target of 0.95 picked 256 lists: 0.97 with no filter, 0.43 at one row in 1,000, 0.13 at one in
10,000. The lists that reach a given recall grow as about (1/s)^a for a share s kept, with one a
for each target from one row in 10 to one in 10,000: a is about 0.65 for 0.8, 0.5 for 0.9 and
0.4 for 0.97. A fixed a would fit Cohere and maybe not data of another shape, so the index
measures it. The fix (pg_proven 6eee391): the build measures the table a second time under a
filter of its own that keeps one row in 100, picked by a hash (`proven_filtered_recall`); a scan
under quals that keep a share s reads p (1/s)^a lists, with a = log(P/p) / log(100) from the
counts p and P that reached the target in the two tables. The build's second table matched the
grid's column at one in 100 (512 lists: 0.861 against 0.862; 1,024: 0.933 against 0.940). It
costs the build about 9 s at 1M (REINDEX 88 s, against 79 s without it).

**What did not hold, 2: a search that runs dry.** A search of some lists under a narrow filter
can find fewer kept rows than its LIMIT (two lists of 64 rows hold about two rows that one in 100
keeps). The scan then searched the same lists again for more rows, and the query could return
fewer rows than its LIMIT. Now such a search reads four times as many lists, and so on, until it
has its rows (6eee391; `check.sql` checks both a search of two lists and one at a recall target).

**What did not hold, 3: tiny tenants.** At 100 rows a tenant, a b-tree on the tenant column and
a sort (0.97 ms) beat proven's exact search (1.43 ms). A profile of the backend: half the time in
`Segment::scan` itself (the walk of the filter bits list by list, a prefetch loop), about 10% in a
sort, 5% ranking all 15,625 list centres; scoring the 100 rows was a small part. A sub-agent
changed the kernel (proven 12d027e): under a filter that keeps fewer than one row in 8, a search
of every list finds the kept rows in one pass over the bitmap and ranks only the lists that hold
them (kernel benchmark, 1M synthetic rows: 1.11 ms to 89 us at one in 10,000, 1.49 to 0.42 ms at
one in 1,000). Searches of some lists read the same lists as before, bit for bit; searches of
every list return the same rows and bounds, but in 20% of them a different first row ruled out
(the row that closes the answer, lower bound = the 10th's, no upper bound). A search of some lists
still ranks every centre, so at one in 1,000 the exact search (0.60 ms) cost less than one at
target 0.95 (1.06 ms, 0.9885). pg_proven a85d625 then reads every list once the kept rows in the
lists a search would skip are no more than one for every 8 lists. Timed in turn with the b-tree
(`turns.py --where`, 200 queries, 5 rounds, `tenants3.sh`):

| one row in | proven, exact | proven, target 0.95 | b-tree, then sort |
|---|---|---|---|
| 1,000 | 1.0 in 0.72 ms | 1.0 in 0.65 ms | 4.38 ms |
| 10,000 | 1.0 in 0.48 ms | 1.0 in 0.48 ms | 0.70 ms |

(On the kernel alone, before a85d625: exact 0.60 and 0.43 ms, b-tree 4.39 and 0.82 ms.)

**The recall targets on the final build** (a85d625, `tenants2.sh`; one engine, not in turn):

| target | no filter | 1 in 10 | 1 in 100 | 1 in 1,000 | 1 in 10,000 |
|---|---|---|---|---|---|
| 0.8 | 0.859 in 0.67 ms | 0.855 in 0.77 | 0.862 in 0.79 | 1.0 in 0.89 | 1.0 in 0.46 |
| 0.9 | 0.945 in 0.64 | 0.938 in 0.92 | 0.940 in 0.94 | 1.0 in 0.74 | 1.0 in 0.56 |
| 0.95 | 0.972 in 0.83 | 0.970 in 1.42 | 0.978 in 1.36 | 1.0 in 0.81 | 1.0 in 0.55 |
| 0.99 | 0.998 in 0.97 | 0.996 in 2.02 | 0.995 in 1.61 | 1.0 in 0.79 | 1.0 in 0.54 |

Every target held at every filter. (An earlier run of the same table on 6eee391, while a kernel
build shared the four cores, gave the same recall in the first three columns and 0.65 to 1.60 ms:
the host's speed drifts by 20 to 30%, so compare times only within a table.)

**Tenants keyed by uuid or text.** A product's tenant column is often a `uuid` or `text`, and a
proven filter column took only integers, booleans, dates and timestamps. A second sub-agent added
`uuid`, `text` and `varchar` filter columns (pg_proven 03c6153): the index keeps a 64-bit hash of
each value, by the type's own extended hash function under the column's collation (so a
nondeterministic ICU collation works too), and answers `=`, `IN` and `= ANY` from it. A value that
only collides with the one asked for adds a row, and the executor's recheck of every filter qual
on the heap drops it; under `<>` a collision would drop a row unseen, so `<>` and ranges on these
columns go to the executor. `check.sql` tests real 64-bit collisions (found with Pollard's rho
for the fixed seed), the delta, a fold, a rebuild from the table, generic plans and a
case-insensitive ICU collation: 162 comparisons, 0 differ. On its own cluster (100k rows,
64 dimensions, 1,000 uuid tenants, another session's benchmark running): 0.24 ms with the uuid as
a filter column, 36.7 ms with the filter left to the executor (the scan walked 7,600 rows), 0.34 ms
for a b-tree on the uuid, then a sort.

**Not done.** HNSW, VectorChord and PRISM were not rerun on the final build: their numbers above
are from the same day, the same machine, run one at a time. No tenant sizes between one in 100 and
one in 1,000, or skewed tenants (one large customer among many small ones). The rule that reads
every list was tuned at 768 dimensions; at 3,072 a kept row costs more to score, so near its edge
it may read every list where some lists would cost less (the answer is exact either way).

## P47. Insert CPU: a row's list from 64 coordinates, and rows encoded 32 at a time (2026-12-07)

The question: with one row a transaction, VectorChord inserted 38% to 40% more rows a second than
proven (P41), and the gap was CPU in the insert. Where does an insert's CPU go, and how much of it
can go without giving anything up?

**Where it went.** One client, one row a transaction, `synchronous_commit` off, into the 800k-row
Cohere index (`insert_profile.py`, perf on the backend): 21% of proven's samples in ranking all
15,627 centres whole to choose the new row's list (2.25 MB of int8 codes read for each row), 17% in
the 768 by 768 rotation (2.36 MB of basis). The rest is Postgres's own work (parse, heap, WAL),
which VectorChord's insert pays too.

**A row's list from 64 coordinates (proven 96c9304, pg_proven 9c9dca9).** A centre's rank is
scale <w, code> - half. By Cauchy-Schwarz, the part past the first 64 coordinates is at most
scale |w_rest / s| |code_rest s| for any positive weights s (the code's steps here), so each centre
has an upper bound from its first 64 coordinates alone. The kernel keeps those coordinates laid
out for VNNI (1.25 MB at 15,627 lists), ranks whole the centre with the highest bound, and then
only the centres whose bound reaches that rank, less a margin a hundred times what f32 rounding
can move a rank or a bound. The list is the one that ranking every centre gives: on 20,000 of
Cohere's rows, the same lists (the same hash). A median of 6 centres passed the bar (99th
percentile 366). Encoding a row: 86 to 107 us against 124 to 153 before (`encodebench`, in turn).
In Postgres, in turn, three turns: 0.360 to 0.403 ms a row against 0.428 to 0.446, VectorChord
0.269 to 0.312. Three writers with a query running (`writes.py`, one run): 2,771 rows a second
against VectorChord's 3,336, a 20% gap. 48 coordinates were as fast; 32 slower (more centres pass).

**Many rows at once (proven 3113c4e, pg_proven 414e00f).** In a `COPY` into the same index the
rotation took 40% of the backend's samples and the 64-coordinate bounds 22%: each row read the
basis and the leading coordinates again. `Segment::encode_many` gives each row the same `Encoded`
as `encode`, bit for bit, and reads them once for all the rows: the rotation takes the basis four
rows (12 KB) at a time for every row, and the bounds take 32 blocks of centres (36 KB) at a time.
`encodebench`, 20,000 rows, in turn: 91 to 102 us a row alone, 53 to 61 in batches of 8, 45 to 58
in batches of 32. A kernel test compares `encode_many` with `encode`, bit for bit, in batches of 1
to 100, with and without `Lead`, under L2 and cosine, with rows that cannot be encoded among them.

pg_proven's `aminsert` now keeps the rows of an index with a segment waiting in the backend and
files them 32 at a time. The hard part is to give nothing up. A waiting row is filed:
- when the statement is done with the index (`aminsertcleanup`, Postgres 17 and later);
- before a query starts in that backend that names the row's table. An `AFTER ROW` trigger runs
  its queries before the statement closes its indexes, and a function called by an
  `INSERT ... SELECT` sees the rows the statement has added so far;
- before any query that may start parallel workers: a worker cannot see the leader's memory, and a
  query that names no table can still call a function that reads the index;
- before a scan of the index (`amrescan`), and before the SQL functions that read an index;
- before the transaction commits or is prepared.

A transaction or savepoint that aborts drops the rows it inserted. Three designs failed on the way:
- **Filing before every query.** A SQL function that is not inlined runs a query of its own. With
  `pg_temp.vec(i)` in an `INSERT ... SELECT`, every row was filed alone. The test's count of filed
  rows showed it: 178 in place of 161. Now only queries that name the table, or may start workers,
  file the rows.
- **Filing as a savepoint starts**, so that every waiting row belongs to the current
  subtransaction. An ERROR raised in `StartSubTransaction` is FATAL: a row that could not be
  encoded ended the session (found by the test below).
- **Filing with no way back.** Without that rule, a query inside a function's exception block can
  file the rows of the statement outside it. If one of them cannot be encoded, the handler catches
  the error, and the rows taken to be filed are lost. The statement then commits heap rows that the
  index never holds. Now an error puts the rows not yet filed back to wait (`Filing`'s `Drop`), and
  the statement fails when it files them itself, at the latest as it ends.

`check.sql` adds the following, with 77 rows a statement (two lots of 32 filed as they come, 13 waiting):
- an `AFTER ROW` trigger whose queries must find every row of the statement, and the row nearest
  each new row's vector must be that row itself;
- the same in a parallel worker (`debug_parallel_query`), through a `PARALLEL SAFE` function called
  by a query that names no table;
- a function called by `INSERT ... SELECT` that counts, through the index, the rows added before
  it: 0, 1, 2, and so on;
- statements that fail in savepoints, mid-statement and while encoding, and a function whose
  exception block rolls back for every seventh row. The delta must grow by 161 rows exactly;
- a row that cannot be encoded, waiting while a handler runs a query (the INSERT must fail);
- `COPY` with the trigger, an `UPDATE`, and a prepared transaction.

Five mutants were built: no put-back, no drop at a savepoint's abort, no filing before parallel
queries, none before queries and scans, and none at the statement's end. Each fails at least one
of these checks. The full suite: 164 of 164 comparisons with 0 differences, 45 `t`, and each of
the 9 errors after its "expected" line.

**Bulk loads** (`bulkload.py` and a scratch run that also timed 9c9dca9). The setup: 50,000 rows
into the 800k index, in turn with VectorChord, two turns each.
- `COPY`: 0.069 to 0.076 ms a row, against 0.122 to 0.124 before and VectorChord's 0.082 to 0.090.
- `INSERT ... SELECT`: 0.064 to 0.073, against 0.114 to 0.122 and VectorChord's 0.074 to 0.087.
- `INSERT` of 100 `VALUES`: 0.120 to 0.137, against 0.187 to 0.192 and 0.124 to 0.142 (even).
- After every load, 0 of 20 exact queries differed from a sequential scan.

One row a transaction: 0.336 to 0.352 ms against 0.331 to 0.339 before, 1% to 4% slower in both
turns. That is within the host's drift, but both turns moved the same way. VectorChord took 0.236
to 0.246 in the same turns.

**What is left.** A row inserted alone still costs proven about 40% more CPU than VectorChord. Most
of it is the rotation, which streams the 2.36 MB basis from cache for each row. At batch 32 the
profile is the arithmetic itself: the f64 rotation, and the VNNI bounds over 15,627 centres. A
cheaper rotation (a structured one, or one in 16 bits with its error counted in the bounds, as
`proven.half_basis` does for queries) would change what the codes prove, and was not tried. The
three-writer run was not repeated on the final build: rows inserted one per transaction gain
nothing from batching.

## P48. An index created before its data: a rebuild in the background (2026-12-07)

The question: an ORM or a migration creates the index on an empty table, and the rows come later.
A competitor's engineer could say that proven is fast only when the index is built after the
load. `grow.py` measured it for the three engines on Cohere 800k (pg_proven 414e00f): created
empty and loaded 50,000 rows a transaction, then the same rows built afresh.

**Before.** proven loaded in 51 s, but its index was 1.75 to 2.3 times as slow as one built after
the load (0.995 in 2.43 ms against 0.997 in 1.39). Its lists came from its first 10,000 rows: 156
lists for 800k rows. HNSW was as good either way but loaded in 3,030 s. VectorChord loaded in
407 s and was 63 to 170 times slower than after a build.

**How much growth costs.** With the rebuild off, an index built on 400k rows (2 times) or on 200k
(4 times) and loaded to 800k was as fast at equal recall as a fresh build: 0.972 in 0.71 ms
(probes 128) from 200k against 0.72 for the fresh build. Longer lists cost little until the
growth is large. `proven.recall = 0.95` overshot on the grown index (0.972 in 0.87 ms against 0.74);
its calibration comes from the build. So the default for the rebuild is 4 times the build's rows:
a load from empty to N rows ends with lists from N/4 or more, and the builds on the way cost at
most a third of the last.

**The design.** After a fold, if the index holds `proven.reindex_growth` times its build's rows,
the backend asks for a dynamic background worker (one at a time on a server, a slot table in
shared memory). The worker runs Postgres's own `REINDEX INDEX CONCURRENTLY` through
`ExecReindex`, so standbys replay it as they replay any REINDEX, and inserts and queries go on.
The REINDEX holds `ShareUpdateExclusiveLock` on the table for its whole length. A DDL statement
would wait behind it, so the worker sets `PROC_IS_AUTOVACUUM` in its `statusFlags`, as autovacuum's
workers do. A backend that waits `deadlock_timeout` for that lock then sends it a cancel
(`ProcSleep`). Before it starts, it checks that the disk has room for 1.25 times the cache, and
drops invalid `_ccnew`/`_ccold` indexes that an earlier try left.

**Two faults the tests found.**
- **A segfault.** once.py A2 makes a rebuild wait for a lock, then runs `ALTER TABLE`. The cancel
  worked, but the server crashed 1.0 s later. The core's backtrace was `deleteOneObject` <
  `performMultipleDeletions` < `RemoveRelations` < `drop_leftovers`. `DROP INDEX CONCURRENTLY`
  commits inside `index_drop`, and `RemoveRelations` keeps its list of objects in the current
  memory context. A backend runs statements in a portal's context, which survives that commit. The
  worker ran them in the transaction's context, which the commit reset. Each statement now runs
  in a context of its own, which is also `PortalContext`. `ReindexRelationConcurrently` puts its
  private context under `PortalContext`, so on an error that context is freed with ours.
- **A cancel with nothing to retry it.** In A3 the test's own `ANALYZE` at the end of a load
  cancelled the rebuild under way. The first design then waited an hour for a fold, but no fold
  came: the `VACUUM` that ends a load folds while the worker still holds its slot. Now the worker
  tries again by itself 1, 2 and 4 minutes later, and rereads the configuration on SIGHUP
  meanwhile. A2 checks that the retry a minute later rebuilds the index.

**After (pg_proven 8db0c8b).** Created empty and loaded to 800k with the default growth: rebuilt
at 43k rows (75 s, since the REINDEX added the 300k rows inserted meanwhile) and at 363k (61 s,
lists from 400k). It ends at 0.979 in 0.79 ms and 0.9993 in 1.02, against 0.972 in 0.68 and 0.997
in 0.89 for a build after the load. The load took 108 s instead of 51, and the last rebuild ended
36 s after it. once.py: 72 of 72 (F3 failed once with core files on, since writing a core delays a
PANIC's exit and its reconnect raced the restart; W2 failed once for lack of disk; both passed on
a rerun). `check.sql`: 160 comparisons, 0 differ.

### What holds
- A load into an index created empty ends 11 to 12% slower than a fresh build at equal recall
  (interpolated between probes: 0.972 in 0.75 ms against 0.68, 0.997 in 0.99 against 0.89), with
  no command from the user. HNSW's load is 28 times longer. VectorChord stays 63 to 170 times
  slower until a REINDEX.
- Rebuilds give way to DDL as autovacuum does. Answers stay exact during and after a rebuild, on
  the primary and a standby.

### Where proven loses
- Rebuilds take CPU from the load (108 s against 51) with no cost limit, and the disk holds two
  caches during each one.
- Rows added after a build take about 630 bytes a row of index pages (768 d) until the next build.
- `proven.recall`'s calibration comes from the build, so on a grown index it can choose more
  probes than it needs.

## P49. The rebuild worker against a hostile review, and queries during a rebuild (2026-12-07)

**Question.** P48 added a worker that rebuilds an outgrown index with `REINDEX INDEX
CONCURRENTLY`. Can it harm a production database: fail a user's transaction, stall it, or be
stopped by settings the DBA made for users? And what does a rebuild cost the queries that run
during it?

**Queries during a rebuild** (`lab/vec/rebuild_impact.py`, pg_proven 8db0c8b). Cohere 800k in a
table whose index was built on 200k rows, so it holds 4 times its build. Python clients query
without pause, with `proven.recall = 0.95`: 30 s before, then during the automatic rebuild,
then 30 s after; then the same rows reloaded and the same with `REINDEX INDEX CONCURRENTLY` by
hand.

| clients, build threads | q/s and p99 before | automatic rebuild | before, again | REINDEX by hand |
|---|---|---|---|---|
| 2, default | 2,472; 1.51 ms | 2,445; 2.37 ms (88 s) | 2,232; 1.63 ms | 2,195; 3.12 ms (98 s) |
| 4, default | 3,641; 3.55 ms | 3,807; 4.64 ms (140 s) | 3,809; 3.37 ms | 4,119; 4.42 ms (129 s) |
| 4, one | 3,912; 3.24 ms | 3,674; 3.26 ms (154 s) | 3,685; 3.51 ms | 3,849; 3.08 ms (150 s) |

Queries a second did not drop (4 Python clients on 4 cores are limited by the client). p99 rose
0.9 to 1.1 ms during the automatic rebuild and 1.0 to 1.5 ms during the same REINDEX by hand. With
`max_parallel_maintenance_workers = 0` the build used one core, took 10% longer, and p99 did not
move. Each rebuild, automatic or by hand, had one query of 0.5 to 0.7 s at the swap or just
after it. We did not find its cause.

**The review.** A sub-agent read `src/reindex.rs` against the Postgres 18 source and reported
eight findings. Two new tests reproduce the worst on 8db0c8b:
- **A4, a user's transaction as deadlock victim.** One transaction loads rows past the line,
  folds, waits 1.5 s, then runs `ANALYZE`. The worker, started at the fold, was waiting for that
  transaction (REINDEX CONCURRENTLY waits for every writer) while it held the table's
  `ShareUpdateExclusiveLock`; `ANALYZE` waited for that lock, and the user's own deadlock check
  failed the user's transaction: "deadlock detected". The autovacuum-style cancel does not help
  here, since Postgres sends it only when there is no cycle.
- **A5, the database's settings.** With `ALTER DATABASE ... SET lock_timeout = '50ms'`,
  `transaction_timeout = '300ms'` and `default_transaction_read_only = on`, the rebuild stopped
  on the lock timeout, the transaction timeout then ended the worker's connection, and an invalid
  `_ccnew` index was left on the table.

**The changes (pg_proven bfabb4a).**
- The worker starts when the transaction that folded commits (a transaction callback), so it
  never waits for that transaction.
- It takes `ShareUpdateExclusiveLock` on the table and the index for its session only when both
  are free, asking each second for up to 10 minutes; it never stands in a lock's queue. (Started
  from a vacuum, the old worker could queue behind that vacuum and cancel it.)
- A cycle with another session (B inserts a row and stays open, the REINDEX waits for B, B runs
  `ANALYZE`) is still possible. The worker's `deadlock_timeout` is 1 ms, and a repeating timeout
  calls Postgres's deadlock alert every 100 ms during its statements, so the worker's check finds
  the cycle before the user's (1 s) does, and the worker is the one that fails.
- It overrides the settings autovacuum overrides (`statement_timeout`, `transaction_timeout`,
  `idle_in_transaction_session_timeout`, `default_transaction_isolation`, `synchronous_commit`
  past `local`), sets `default_transaction_read_only` off and `lock_timeout` to 1 h, and turns
  off its own lock-wait log lines.
- Cancels act only inside a statement. A second cancel that came while the old worker logged the
  first ended it and left the leftover.
- Names are the catalog's bytes, not UTF-8; each step checks that the name still names its
  index, and that a leftover is still invalid before it is dropped. The leftovers are listed after
  the lock, with a fresh snapshot.
- `REINDEX` and `DROP INDEX` run through a portal and `ProcessUtility`, as a client's simple
  query does, so event triggers and utility hooks (pgaudit) see them. The first try of this
  failed with "cannot execute SQL without an outer snapshot or portal": an event trigger's
  PL/pgSQL needs a portal to take its snapshot from after REINDEX CONCURRENTLY's last commit.
- A try whose REINDEX stopped after the swap leaves the old index, now invalid, under the old
  OID. The next try now drops that leftover rather than finding nothing to do.
- One worker at a time: a worker that started late, beside a running one, gives way.

**After.** A4: both transactions committed; in the second case B's `ANALYZE`, `ALTER TABLE` and
`COMMIT` took 0.21 s, the worker logged "an automatic REINDEX stopped (deadlock detected)",
dropped its leftover and rebuilt the index a minute later; no deadlock error outside the worker.
A5: the index was rebuilt, no stop and no leftover, and the event trigger recorded `REINDEX`. A2
(an `ALTER TABLE` while the rebuild waits) still ends in 0.21 s.

**A second review (of bfabb4a).** A second sub-agent, told the same, found eight faults. We
checked each against the Postgres 18 source before we changed anything.
1. An abort releases session locks too (`ProcReleaseLocks(false)` releases all). So when the
   `DROP INDEX CONCURRENTLY` of one leftover failed, the worker had lost its hold on the table,
   and the drop of the next leftover waited in the table's lock queue, with later sessions behind
   it. Fixed: the worker stops at the first failed drop, checks with `LockHeldByMe` that it still
   holds the table before each drop, and takes each leftover's lock only when it is free.
2. A session that does not wait `deadlock_timeout` (`LOCK ... NOWAIT`, a `lock_timeout` or
   `statement_timeout` below it, as migration tools with lock retries set) fails against the
   rebuild, since Postgres sends the autovacuum-style cancel only at `deadlock_timeout`. Not
   changed: such a session fails the same way against autovacuum and a REINDEX by hand. The README
   and the GUC's text now say so, and no longer say "never".
3. `synchronous_commit` was overridden only when the server's value was past `local`. A database
   set to `on` made each of the REINDEX's commits wait for a synchronous standby while the worker
   held the table, and in that wait a cancel is only a warning (`SyncRepWaitForLSN`). Fixed:
   always `local`, or `off` when the server runs with `off`.
4. Each deadlock check takes all 16 lock-table partition locks. At one check each 100 ms, a wait
   of an hour behind a `pg_dump` made 36,000 of them. Fixed in part: one check each half
   `deadlock_timeout` (5 ms to 1 s), so 7,200 an hour at the default.
5. With `deadlock_timeout` below 100 ms, the user's check could run before the worker's, and the
   user's transaction failed. Fixed by the same change: the worker checks twice within any
   `deadlock_timeout`.
6. The worker ran as the bootstrap superuser, so only a superuser could cancel it
   (`pg_signal_backend` cannot signal a superuser's backend).
7. And event-trigger functions ran as that superuser when a table owner's load caused a rebuild.
   An owner of such a function could then run code as a superuser. Fixed (6 and 7): the worker
   connects as the table's owner, with `BGWORKER_BYPASS_ROLELOGINCHECK` so that a `NOLOGIN` owner
   works, and does not rebuild an index whose owner changed after the fold. Postgres 18 does not
   count background workers against a role's connection limit.
8. The first use of a named DSM segment in a server's run creates it, and that fails with "too
   many dynamic shared memory segments" when parallel queries hold every slot. The statement that
   needed it (a user's insert, for the first fold that outgrows its lists) then fails. The same
   holds for pg_proven's other three shared tables. Not changed; written in the README's "Not
   yet" (d8e3672). A fix needs a subtransaction, which a parallel worker may not start, or static
   shared memory, which needs `shared_preload_libraries`.

**After (c42c831).** A new test, A6: the table's owner is a `NOLOGIN` role; a login role in
`pg_signal_backend` cancels the waiting rebuild; the event trigger records the worker's
`DROP INDEX` and `REINDEX` as the owner; the worker rebuilds a minute later, 0 of 40 queries
differ. A1 to A6 pass. In A4, B's statements now take 0.59 s, not 0.21: the worker looks for the
cycle each 500 ms (half the default `deadlock_timeout`), not each 100 ms. That is still well
before B's own check at 1 s. The full suite on bfabb4a passed 75 of 76: W2 failed once on its
timing ("fold 0 -> 1 -> 1"), and passed its six checks when run again. On c42c831 the full suite
passed 77 of 77 in one run. `check.sql`
with the library preloaded: 0 of 160 counts differ.

## P50. What `proven.recall` finds, and a change we did not keep (2026-12-07)

**The question.** P48 noted that `proven.recall = 0.95` "overshot" on an index built on 200k rows
and loaded to 800k: 0.972 in 0.87 ms, against 0.74 for a fresh build. Is that the growth, and can
`proven.recall` search fewer lists?

**Not the growth.** In that run, `proven.probes = 128` found 0.9720 in 0.71 ms, and
`proven.recall = 0.95` found 0.9720 in 0.87 ms a second later. A scan whose lists `proven.recall`
chose runs at `MEASURED` (tail 0.5, hedge 0.4), the same as the session defaults, so the two were the
same search of the same 128 lists; the 0.16 ms is timing noise. The "overshoot" is in every index:
the build measures recall at 1, 2, 4, ... lists, and `proven.recall` takes the first count that
reached the target, up to twice what the table says the target needs. On a fresh build of Cohere
800k the table read 128:0.9465 and 256:0.968, so 0.95 searched 256 lists and found 0.972.

**The change we tried.** Read the count between the two measured counts, on a straight line in
log2 of the count (above a recall of 0.5 the curve bends below that line, so in the table the count
is enough). `lab/vec/recall_pick.py` compares the two picks on one index, in turns: the first count
as `proven.probes` (the same search), the other as `proven.recall` on a build with the change.

**800k** (fresh build, 12,500 lists, 300 queries, 3 rounds; recall the same each round, median ms):
0.8: 16 lists 0.773 0.62 ms / 14 lists 0.762 0.51; 0.85: 32, 0.844, 0.54 / 25, 0.819, 0.50; 0.9:
64, 0.900, 0.72 / 50, 0.881, 0.65; 0.93: 128, 0.946, 0.74 / 87, 0.923, 0.67; 0.95: 256, 0.972, 0.74 /
144, 0.951, 0.69; 0.97: 512, 0.985, 0.92 / 278, 0.974, 0.83; 0.98: 512, 0.985, 0.85 / 412, 0.983,
0.80; 0.99: 1024, 0.997, 1.11 / 711, 0.992, 1.03. From 0.95 the new pick landed on its target, 5% to
10% faster; below, it missed by up to 0.04.

**Why it misses.** The table is measured with the index's own rows as queries (each row's own
match set aside), and Cohere's query set is not drawn from the rows. Table against queries at 800k:
16 lists 0.814 / 0.773; 32: 0.8705 / 0.844; 64: 0.917 / 0.900; 128: 0.9465 / 0.946; 256: 0.968 /
0.972; 512 and 1024 within 0.002. The first-count rule's margin hides the gap where it is small.

**10M** (the `proven_sqrt_int8` index, 12,649 lists; its table 64:0.8845, 128:0.9405, 256:0.969,
512:0.9865, 1024:0.9985). Its 16 GB table does not fit in memory with the 7.2 GB cache, and this
disk served about 12 random reads a second, so the first try (300 queries, 3 rounds) was still
reading the rows the queries need after 35 minutes; we stopped it and ran 100 queries, 1 round:
0.93: 128 lists 0.900 2.25 ms / 113 lists 0.893 1.90; 0.95: 256, 0.955, 2.98 / 162, 0.911, 1.86;
0.97: 512, 0.982, 4.97 / 267, 0.961, 2.64; 0.99: 1024, 0.997, 7.47 / 627, 0.986, 4.91. At 10M the
table is optimistic further up (0.9405 at 128 lists, against 0.900 found; earlier sweeps of this
index found 0.913 on 300 queries), and the new pick missed every target, by up to 0.04, while 1.1 to
1.9 times faster.

**Decision.** Not kept: a recall setting that misses its target by 0.04 is worse than one that
spends up to twice the lists. pg_proven's source is unchanged; its README (b0a832d) now gives these
numbers, says the first count held every target from 0.95 up and that below 0.95 targets can miss
with no filter, and says to check a target against the exact answer (`proven.recall = 1`). It also
drops P48's wrong note. Under filters P46's results stand: the widening adds lists, and every
target from 0.8 to 0.99 held at 1 in 10 to 1 in 10,000.

### Where proven loses
- With no filter, `proven.recall` below 0.95 can miss its target on queries unlike the rows (10M:
  0.93 found 0.900; 800k: 0.8 found 0.773).
- The margin that holds 0.95 and up costs time: at 10M, 256 lists (2.98 ms) where the table says
  162 reach 0.95.

## P51. Few dimensions: SIFT 500k and GloVe 1M, and a fault in the harness (2026-12-07)

**The question.** Is proven fast only on LLM embeddings? Every set so far had 768 to 3,072
dimensions. SIFT (128-d image descriptors, Euclidean distance, whole-number values) and GloVe
(200-d word vectors, cosine) are the older ANN sets, and GloVe is known as hard for every index.
VectorDBBench has copies (`sift_small_500k`, `glove_medium_1m`); ann-benchmarks.com is blocked here.

**Harness.** `prepare.py` reads `train.parquet` where there is no `shuffle_train.parquet`, names
the metric (l2 for SIFT and GIST, else cos), and guards the normalization against a zero vector.
`pgbench.py` reads the metric: for l2 it orders by `<->` and builds with the `_l2_ops` classes
(VectorChord without `spherical_centroids`). `--keep` (the filtered sweeps) stops for l2. GloVe was
loaded as `halfvec` to save disk (2.7 GB free).

**How hard each set is.** The mean Euclidean distance from a query to a row, over the distance to
its 10th nearest neighbour (median of 200 queries; 50,000 rows sampled for the mean): SIFT 2.31,
Cohere 1M 1.49, GloVe 1.27 (10th percentile 1.94, 1.34 and 1.21).

**SIFT 500k** (500 queries; recall in median ms): proven 32 lists 0.848 in 0.31; 64, 0.930, 0.39;
128, 0.974, 0.41; 256, 0.987, 0.49; 512, 0.992, 0.55; 1,024, 0.993, 0.65; 2,048, 0.9936, 0.84;
exact 0.9986 in 10.1. HNSW ef 10 to 1,000: 0.786 in 0.58 up to 0.997 in 5.49 (ef 320; 640 and 1,000
add nothing). VectorChord probes 10 to 320: 0.764 in 0.48 up to 0.993 in 3.72. A sequential scan,
122 ms. Each HNSW and VectorChord setting is slower than a proven setting of equal or higher
recall, by 1.6 to 5.7 times; with 4 clients below 0.85 the three are within 10%.

**The default tail stops near 0.994 on SIFT.** At any list count proven's approximate search
found at most 0.9936 at `proven.tail = 0.5`. `proven.hedge = 1` adds little (512 lists: 0.9930
against 0.9922); `proven.tail = 1` is what lifts it: 512 lists 0.9978 in 1.94 ms, 1,024 lists
0.9986 in 2.92 ms, the exact search's own share (SIFT has tied distances at the 10th place, and
the truth names one of the tied rows; exact search found 0.9986 and the 20-query sequential scan
0.995). The build's table, on the index's own rows at tail 0.5, reads 1,024:0.995, 2,048:0.997 and
4,096:0.9985, so `proven.recall = 0.995` searched 1,024 lists and found 0.9930, a miss of 0.002;
`proven.recall = 0.999` found no count in the table and searched every list (exact: 0.9986 in 8.9
ms). Targets 0.9, 0.95 and 0.99 found 0.930, 0.974 and 0.992.

**GloVe 1M** (`halfvec`): proven 32 lists 0.585 in 0.46; 128, 0.719, 0.62; 512, 0.822, 0.89; 1,024,
0.869, 1.03; `proven.recall` 0.9, 0.95 and 0.99 searched 2,048, 4,096 and 8,192 lists and found
0.914 in 1.47, 0.955 in 2.13 and 0.9886 in 3.47 (the last a miss of 0.0014; the table read 0.9925);
exact 0.9996 in 81.5. HNSW ef 10 to 1,000: 0.421 in 0.75 up to 0.929 in 21.9. VectorChord probes 10
to 320: 0.694 in 1.65 up to 0.964 in 15.1. A sequential scan, 962 ms. Each HNSW setting is slower
than a proven setting of higher recall by 1.6 to 10 times, each VectorChord setting by 2.7 to 4.4;
with 4 clients, 1,881 queries a second at 0.955 against HNSW's 193 at 0.929, and 1,081 at 0.989
against VectorChord's 227 at 0.964. Exact search is 5 to 6 times slower than on Cohere 1M: in a set
whose neighbours stand out so little, the bounds drop fewer rows.

**Sizes and builds.** SIFT: proven 18.5 to 19.4 s, 17 MB of pages and a 117 MB cache file; HNSW
139.6 s, 385 MB; VectorChord 30.7 s, 349 MB. GloVe: proven 61.1 s, 34 MB and 319 MB; HNSW 408.2 s,
710 MB; VectorChord 38.4 s, 547 MB.

**A fault in `pgbench.py`.** The single-client loop ran each label's settings with `SET LOCAL` in
one transaction for all of an engine's labels, so a setting that one label set and a later label
did not set carried into the later one. The first SIFT run of `proven.tail` and `proven.hedge`
ran its labels in the order 256 hedge 0.6, 256 hedge 1, 256 tail 1 hedge 1, 512 hedge 0.6, ...,
so every label after the third ran at tail 1, and it seemed to show hedge 1 reaching 0.9978. The
4-client runs open fresh connections, so their numbers disagreed (7,253 queries a second for
"512 hedge 1", which a 1.81 ms median cannot give), and that is how we found it. Every other sweep
in `log.tsv` sets the same settings in each label (the `pg_run` labels were checked), so none was
affected. Each label now runs in a savepoint of its own (`pages.py` too), and the rows above are
from the rerun.

### Where proven loses
- GloVe's exact search, 81.5 ms (12 times faster than a sequential scan; the others have none).
- On SIFT the default tail stops near 0.994, and `proven.recall = 0.995` found 0.993. Above 0.993,
  `proven.tail = 1` must be set by hand.
- With 4 clients below 0.85 recall on SIFT, HNSW and VectorChord are within 10% of proven.

## P52. LIMIT 100 and LIMIT 1000 on GloVe 1M; a fourth red-team pass (2026-12-07)

**Large LIMIT.** `lab/vec/widetruth.py` computes the exact top k of a prepared set's queries for k
above the 100 that `prepare.py` keeps (the same method; GloVe's top 1,000 of 500 queries took 10 s,
and its top 10 equals `gt.i32` for all 500). `pgbench.py` reads `gt<k>.i32` when `--k` is above the
set's `gt_k`. GloVe 1M (`halfvec`), 200 queries, 4 clients. pgvector's HNSW returns at most
`ef_search` rows, and `ef_search` stops at 1,000, so its sweeps start at the LIMIT.

LIMIT 100 (recall of the true 100, median ms): proven 256 lists 0.672 in 1.56; 1,024, 0.790,
2.30; 2,048, 0.849, 3.04; 4,096, 0.913, 4.04; 8,192, 0.977, 7.34; exact 0.9995 in 90.1. HNSW ef 100
to 1,000: 0.649 in 3.53 up to 0.870 in 23.3. VectorChord probes 40 to 2,000: 0.748 in 8.98 up to
0.992 in 146 (every list). `proven.recall` 0.95 and 0.99 found 0.913 and 0.977 (targets are of the
top 10).

LIMIT 1000: proven 256 lists 0.504 in 8.94; 1,024, 0.658, 9.90; 2,048, 0.745, 14.0; 4,096, 0.843,
15.2; 8,192, 0.948, 23.7; exact 0.9997 in 96.1. HNSW ef 1,000: 0.745 in 26.9; with
`hnsw.iterative_scan = relaxed_order`, 100,000 tuples and `scan_mem_multiplier` 4, the same 0.745
in 29.3 (the first pass already returns 1,000 rows, so the scan never iterates). VectorChord
probes 40 to 2,000: 0.603 in 20.1 up to 0.992 in 319. With 4 clients at 0.948 proven serves 189
queries a second, VectorChord 28 at 0.950.

Exact search at LIMIT 1000 (96 ms) costs little more than at LIMIT 10 (81.5): most of its time is
spent proving rows out, and that work barely depends on the LIMIT.

**A fourth red-team pass** (an agent, reading only; it may not run anything while a benchmark
runs). It ranked the objections our evidence does not answer: (1) the code is weeks old and
reviews keep finding severe faults; (2) managed Postgres (RDS, Aurora) cannot install it; (3) a
REINDEX, pg_upgrade or restore leaves a standby without a cache, so its queries take sequential
scans until the cache is made again; (4) filters on JSONB, arrays, OR, and one huge tenant; (5) 100M
rows; (6) weak competitor settings (HNSW only at m 16, `ef_construction` 64 at 10M); (7) disk wear
from folds that rewrite the cache; (8) drift in queries and data. It also found five overclaims in
the objection table, which we checked and corrected:
- A. Rows "consistency" and "crash safe" said the cache is made from the index pages. In format 5
  it is made from the table's rows that the pages name (from the pages only with
  `codes_in_pages`).
- B. Row "newest Postgres" rests on a Postgres 17 run of pg_proven 9997edf, before format 5 and
  before the robust.py harness fix (3b33f4e). To be rerun on the current build (P53).
- C. Row "768 dimensions" said proven "ties PRISM" near 0.975 at 3,072 d and is "1.34 to 2.0 times
  PRISM" from 0.99. PRISM is a little ahead near 0.975 (0.9767 in 2.63 ms against 0.9703 in 2.58),
  and 1.34 paired proven's 0.9873 with PRISM's 0.9920. Now: proven's 0.9980 in 3.03 ms beats
  PRISM's 0.9920 in 3.91 (1.3 times) and 0.9973 in 6.17 (2.0 times).
- D. Row "10M" did not say that HNSW there was built with `ef_construction` 64 and did not fit in
  memory, nor that proven's `lists = 12649` was set by hand (the default was slower above 0.9 and
  was not rerun on the final build). Both are now in the row.
- E. Row "Apple silicon" said 2.5 to 9.0 times HNSW "at equal recall". In each pair HNSW's recall
  is 0.001 to 0.002 higher, and 9.0 paired proven's 0.9944 with HNSW's 0.9966. Now: 2.5 to 6.2 times
  at nearby recall, and 7.1 to 8.4 times at 0.9966 against proven's 0.998 in 1.09 to 1.29 ms (two
  later sessions; the scorecard's sweep had no proven point at or above 0.9966 short of exact).

### Where proven loses
- `proven.recall` targets the top 10: at LIMIT 100 and 1000 it finds less than its target.
- Large LIMITs on GloVe need many lists (8,192 of 15,625 for 0.95 of the top 1,000).

## P53. Postgres 17 again; array filter columns; a check that compared the index with itself (2026-12-08)

**Postgres 17.** The red team's point B was right in a stronger form: the build of the current
results did not compile on Postgres 17. The background workers (fold, rebuild, automatic
REINDEX) set their signal handlers with `pqsignal_be`, which only Postgres 18 has, and the
automatic REINDEX called `PortalRun` with 18's six arguments. pg_proven ded7431 calls `pqsignal`
on 17 and passes 17's `run_once`. On 17.12 with that build, `check.sql` passes with and without
`shared_preload_libraries`, and all 14 tests of `lab/vec/robust.py` pass with 0 differences. The
first robust run filled the disk twice: in the concurrent test (3 of 368,815 writes failed with
"No space left on device"; the fold worker and an automatic REINDEX each failed to write a cache
file, logged it and went on; the readers saw 0 differences) and in the dump test, which failed
when our own table load for the next experiment ran beside it. The dump, partition, files and
check tests passed when run again.

**Array filter columns** (red-team objection 4). pg_proven f1f18c4 adds an operator class
`array_ops` for any array whose element type has an extended hash function (`int4[]`, `text[]`,
`uuid[]`; a JSONB array through an IMMUTABLE expression). Each row's array is kept in the filter
column's int8 as a 64-bit signature: each non-NULL element sets two bits, picked by the element
type's own hash under the column's collation. `@>` keeps a row whose signature has every bit of
the asked elements; `&&` one with both bits of one asked element. A row that has the elements has
their bits, so no matching row is left out; a row whose bits come from other elements passes too,
and the executor's check of every returned row drops it, as for a hash collision of text. With
six elements a row sets at most 12 bits, so `@> ARRAY[x]` passes such a row falsely with a chance
of at most (12/64)^2, about 1 in 28. `=` and `<@` on arrays stay with the executor.

**The fault the first test run found.** The index answered `tags @> ARRAY[3]` with no rows. The
bitmap of the rows a set of quals keeps (`kept_bits`) matched on (comparison, number of values),
and its arm for `=` with a short list of values took any comparison, so `@>` kept only rows whose
signature equalled the asked mask. The arm now takes `=` only, and `@>` has its own.

**Why check.sql did not see it at first.** Each check compares the index scan with the same query
under `enable_indexscan = off`, meant as a sequential scan. For a filtered query the planner then
picked a bitmap scan of the same proven index, which builds its bitmap with the same `kept_bits`.
Both sides were wrong alike. Only `tags @> '{}'` differed: it keeps every row, so for its
reference the planner chose a true sequential scan. The checks with filters now also turn bitmap scans off. All the older filter
checks (integers, uuid, text, a nondeterministic collation, the hash-collision test, filtered bit
vectors) pass against the true sequential scan, so no older result rested on this blind spot.

**Also found:** `array_ops` is the DEFAULT class for `anyarray`, so `CREATE INDEX ... USING proven
(tags)` picked it for the first column, and the build read a NULL operator name, which would
crash the backend. Such an index is now refused with an error. `vector[]` and `halfvec[]` keep
their own default classes: an exact type match wins over `anyarray`.

`check.sql` (177 comparisons, 0 differ, with and without preloading) covers arrays through build,
2,000 inserts, a fold, updates, deletes and vacuum, a rebuild from the table, a generic plan's
parameter, a JSONB expression, NULL arrays, empty arrays and NULL elements.

## P54. Skewed tenants and tags; array filters under `proven.recall` (2026-12-08)

**The test** (`lab/vec/skewfilters.py`). Cohere 1M as halfvec, with 2,000 tenants of Zipf sizes
(exponent 1.1; the largest tenant holds 169,502 rows and the 1,000th holds 86) and an `int4[]` of
1 to 6 tags a row from 500 tags, tag t chosen with weight 1/t (tag 1 is on 41% of rows). Ten
filters: four tenants, three single tags, two tags with `@>`, four tags with `&&`, and a tenant with
a tag. Engines: one proven index on (embedding, tenant, tags); HNSW with its iterative scan
(ef_search 40 and 200, max_scan_tuples 20,000 and 1,000,000, relaxed order); VectorChord with its
prefilter at probes 20, 80 and 320 of 2,000 lists; a b-tree on the tenant and a GIN index on the
tags, then a sort. Each engine runs with the other engines' indexes dropped in a rolled-back
transaction. 100 queries a filter; truth is the exact float32 answer.

**The first run found a fault** (pg_proven f1f18c4, the build that added array filters). Exact
search was right everywhere. Under `proven.recall`, the tenants and the common tags met every
target, but tag 100 gave 0.771, 0.810 and 0.825 at targets 0.9, 0.95 and 0.99, and "any of tags
300 to 303" gave 0.164 to 0.168 in 107 to 132 ms, with up to 36 of 100 queries short of 10 rows. A
sub-agent's review had predicted it. A tag's 64-bit signature also passes rows whose other tags
happen to set the same two bits. The signatures of tags 300 to 303 kept 2,806 to 20,524 rows
each, against 1,778 to 1,865 rows that hold each tag. The search sized itself by the kept count (`widened`), so it read too few
lists, and it counted every kept row as a hit when it decided whether it had enough rows. The
short answers had a second cause: the scan reports, with each row, a lower bound on the distance
of every row after it. Rows that only collide raised that bound and were then dropped by the
executor, and a later, wider search had to skip the true matches it found nearer than the bound.

**The fix** (pg_proven ed52090). For each `@>` or `&&` qual, the scan estimates how many kept rows
only collide, and uses the share that truly match twice: `widened` counts only those rows, and a
search returns k divided by the share (at most 100 k) so that k rows survive the executor's check.
Three attempts, in order:

1. Uniform bits: a row with p bits set has a mask's b bits with probability C(64 - b, p - b) /
   C(64, p). On a check.sql table of dense signatures (24 tags a row, about 34 bits set), recall
   at 0.9 rose from 0.15 to 0.56. The estimate was 5,507 rows by chance against 6,240: the mask's
   two bits are set in 56% of rows, the mean bit in 53%. On the skew table the bits range from 2%
   to 50% of rows, because common tags set their bits everywhere.
2. Each bit's frequency: the chance is multiplied, for each mask bit, by that bit's frequency over
   the mean. The column's count of bits set a row and of rows a bit is set are read once a map.
   Crowd test: 6,238 by chance against 6,240, recall 0.995. But on a table of grouped tags (400
   groups of 6 tags; 2 to 4 groups a row), the estimate was 8% to 10.5% low for 4 of 8 rare tags,
   whose true matches were 400 among 6,000 to 12,000 kept rows: recall at 0.9 was 0.585 to 0.775.
   A tenth of the colliding rows is more than all the rows that match.
3. A margin: the scan takes a quarter more rows than the estimate to collide. Where they are then
   most of the kept rows, it reads every list. I also took the rows that match out of the bit counts
   before estimating, because a common tag's own rows make its bits look common (tag 1 seemed to
   collide in 245,000 rows; in truth 5,000). Done until it settled, this made grouped tags worse
   (recall 0.365 to 0.745): where a mask's bits are each in half the rows, taking t rows out lowers
   the estimate by about t, so each round doubled the error. ed52090 does it once, from the low
   estimate with the margin. Grouped tags then reach 1.0 at every rare tag, in about the exact time
   (1.0 to 2.1 ms against 1.1 to 1.7 ms). The commonest grouped tag also falls back to every list
   (1.08 ms, against 0.37 ms before the margin); two common tags together still take 0.27 ms.

check.sql now tests recall at 0.9 and 0.99 on the dense signatures (it was 0.15) and on grouped
tags, that `Rows Removed by Index Recheck` is above 0, and a domain over `int4[]` (the second fault
the review found: `get_element_type` refused a domain; `get_base_element_type` accepts it). Both
modes pass, 165 comparisons, 0 differ.

**Results on ed52090** (REPORT, "Skewed tenants and tags"). Every target held at every filter, no
query was short of its LIMIT, and proven was the fastest engine at every filter. Tag 100: 0.948,
0.989 and 0.997 in 0.90 to 1.42 ms. Any of tags 300 to 303: 0.999 in 7.6 to 8.5 ms (every list).
HNSW's best was 0.94 to 0.99 in 5.7 to 947 ms; its iterative scan is weakest on small tenants (the
1,000th: 0.943 in 947 ms, or 0.15 at 20,000 tuples). VectorChord's prefilter reached 0.518 to 0.985
at probes 320, in 13.7 to 224 ms.

**What remains.** On columns where most kept rows only collide, `proven.recall` buys nothing: the
search costs what exact search costs (8 ms for tags 300 to 303). Tags grouped more tightly than in
the test could beat the margin; exact search is not affected. Common tags lose some speed at a
target (tag 1 at 0.9: 0.83 ms against 0.70 ms) because the estimate stays cautious for them.

## P55. A standby under load after a REINDEX on the primary (2026-12-08)

The red team's objection: in format 5 a standby has no cache for an index that the primary
REINDEXed, so its queries fall back to sequential scans. `lab/vec/standby_reindex.py` measures
what a client of the standby sees. A primary and a streaming standby hold 300,000 Cohere rows
(halfvec). Four clients query the standby at a fixed total rate (LIMIT 10, `proven.recall` 0.95,
`statement_timeout` 1 s), each query timed from when it was due. After 20 s the primary runs
`REINDEX INDEX CONCURRENTLY` (20 to 21 s). pg_proven ed52090.

- **Format 5 with `proven.preload`, 100 queries a second** (two runs): the standby replayed the
  swap 20.4 and 21.4 s after the REINDEX began, and its new cache appeared 28.0 and 27.1 s
  later. In between, the planner chose parallel sequential scans (exact; 0.2 to 0.3 s each, by
  `pg_stat_activity` sampled every 0.5 s). Four clients cannot keep up with 100 queries a second
  at that cost, so queries queued: the wait from a query's due time rose to 24 s, and fell back to
  2 ms when the cache appeared. No query failed or timed out. I first read the wait as a backend
  stuck where `statement_timeout` could not reach it; the sampling showed every statement under
  0.3 s old.
- **Without preload:** the same (27.8 s). Preload gained nothing here: with or without it, the
  rebuild ran from about the swap on.
- **At 2 queries a second:** the cache appeared 4.2 s after the swap. Under load, the sequential
  scans' processes (each query with two parallel workers) take the CPU the rebuild's threads need,
  and the rebuild takes 6.5 times as long.
- **`codes_in_pages`:** the cache appeared 0.2 s after the swap; one second had a p99 of 477 ms,
  and 40 of 5,156 queries took over 50 ms.

Starting the standby's rebuild when it replays the end of the primary's build, not the swap,
would gain only the validation phase (about 1.5 s here): the rebuild needs the new build's basis
and row list, which the primary writes at the end of its build. A build that wrote those first
would let a standby encode beside the primary; it is not built. The pg_proven README (b6f0a0f) now
gives these numbers, and says to use `codes_in_pages`, or `proven.reindex_growth = 0` and a
REINDEX at a quiet hour, for standbys that serve many queries. The automatic REINDEX makes the same
gap on each standby.

## P56. A stronger HNSW graph on GloVe 1M (2026-12-08)

The red team's objection (round 4, item 6): HNSW ran only at m 16, so its ceiling of 0.929 on
GloVe 1M shows our settings, not HNSW. `pgbench.py` gains the engine `hnsw32` (m 32,
ef_construction 400: twice the links and twice the build effort). One session on pg-fold (pg_proven
ed52090), 200 queries, halfvec: the m 16 graph built again (358.3 s, 710 MB), the m 32 graph
(1,559.2 s, 871 MB), then each engine's sweep. A container restart stopped the first attempt during
the m 32 build; the m 16 index had committed, and the second attempt reused it and built m 32 from
the start.

- **HNSW m 32** found 0.5565 to 0.9665 for `ef_search` 10 to 1,000, in 0.94 to 42.9 ms: about twice
  the time of the m 16 graph at each `ef_search`, with more recall. Its best, 0.9665 in 42.9 ms,
  is above m 16's best (0.9235 in 16.7 ms) and below proven's 0.9855 in 3.17 ms.
- **At nearby recall** proven is 11 times faster near 0.91 (0.9085 in 1.24 ms; m 32 0.918 in
  13.6) and 16 times near 0.95 (0.947 in 1.71; m 32 0.952 in 27.0).
- **proven.recall** found 0.9085, 0.947 and 0.9855 for 0.9, 0.95 and 0.99 on these 200 queries:
  misses of 0.003 and 0.0045 at the two higher targets (on 500 queries in P51: 0.914, 0.955,
  0.9886).

The REPORT's "Few dimensions" section and a new objection row ("You tuned the competitors badly")
carry this. Not done: a stronger HNSW at Cohere 10M (ef_construction 64 took 11 hours there), and
any retuning of VectorChord.

## P57. Drift: rows and queries from another part of the space (2026-12-08)

The red team's objection (round 4, item 9): a learned partition (proven's lists, VectorChord's) is
fitted to the rows it was built on, so rows or queries from elsewhere go wrong, and a graph does
not have this problem. `lab/vec/drift.py`, Cohere 800k (the first 800k rows of Cohere 1M,
`halfvec`), one session on pg-fold (pg_proven ed52090), one client.

The split: each row is ranked along the rows' first principal component. Side A is the 400k rows
of lowest rank, side B the others. That is harsher than most real drift: side B is the half of the
data that differs most from side A. Of the first 500 queries, 240 lie on side B, and 94.3% of their
true 10 nearest are side-B rows. Recall is over those 500 queries, split by side; times are over
500 other queries, also split by side. Three phases for each engine:

1. **Side A only** (query drift): the table holds side A, and the index is built on it. Side B's
   queries come from outside the rows. Truth: the exact top 10 among side A.
2. **Built on side A, side B loaded** (data drift): side B inserted into the same index, 50,000
   rows a transaction (grow.py's CHUNK), in rank order (the rows furthest from side A last), then `VACUUM (PARALLEL 0)`.
   Truth: the exact top 10 among all 800k. proven does not rebuild by itself here
   (`proven.reindex_growth` is 4).
3. **Built on both sides**: the index dropped and made again on all 800k.

HNSW is m 16, ef_construction 200 (the scorecard's). VectorChord is writes.py's: 2,000 lists,
`rerank_in_table = true`, `build_threads = 4`, epsilon 1.9; the scorecard's has no
`rerank_in_table`. Its sweep stopped at probes 160, with side-B recall still rising. Each engine
ran in its own window, one run each.

**Phase 1, query drift.** Every engine finds less for side B's queries:

| Engine, setting | Side A recall | Side B recall | Side B median ms |
|---|---|---|---|
| proven `proven.recall` 0.9 | 0.905 | 0.833 | 0.65 |
| proven `proven.recall` 0.95 | 0.9485 | 0.903 | 0.75 |
| proven `proven.recall` 0.99 | 0.9935 | 0.983 | 1.03 |
| HNSW ef_search 40 | 0.920 | 0.7825 | 1.32 |
| HNSW ef_search 160 | 0.983 | 0.932 | 4.77 |
| HNSW ef_search 320 | 0.9915 | 0.969 | 7.61 |
| HNSW ef_search 640 | 0.9954 | 0.985 | 20.5 |
| VectorChord probes 40 | 0.892 | 0.800 | 1.19 |
| VectorChord probes 80 | 0.934 | 0.886 | 2.36 |
| VectorChord probes 160 | 0.971 | 0.935 | 3.75 |

A graph is not immune: HNSW at ef_search 40 loses more on side B (0.920 to 0.7825) than proven at
0.9 (0.905 to 0.833). On side B proven's 0.983 in 1.03 ms is 7 times faster than HNSW's 0.969 in
7.61 (ef_search 320). HNSW passes 0.983 only at ef_search 640 (0.985 in 20.5 ms); that point is
slower than the same setting on twice the rows (17.3 and 12.9 ms in phases 2 and 3), and a
pg_proven build may have shared the machine then, so we quote no ratio for it. The highest
VectorChord setting we ran, 0.935 in 3.75 ms, is below proven's 0.983 in 1.03. But `proven.recall` missed its targets on side B, and overall (0.870,
0.927 and 0.988 for 0.9, 0.95 and 0.99). P58 fixes that.

**Phase 2, data drift.**

| Engine | Load of 400k rows | Side B recall, median ms | Index after |
|---|---|---|---|
| proven `proven.recall` 0.9 / 0.95 / 0.99 | 23.5 s | 0.965 in 0.67, 0.9875 in 0.71, 0.9992 in 1.16 | 241 MB pages, 449 MB cache |
| HNSW ef_search 40 / 80 / 640 | 2,852.8 s | 0.970 in 1.89, 0.9854 in 2.48, 0.9958 in 17.3 | 1,562 MB |
| VectorChord probes 20 / 80 / 160 | 25.7 s | 0.897 in 2.59, 0.975 in 5.53, 0.986 in 10.15 | 159 MB |

The loaded rows did not hurt proven's recall: the targets held on both sides (side A 0.913, 0.9535
and 0.9938). HNSW took 121 times proven's wall time to load the rows (with other work on one core;
see below). proven's folds ran on other cores: 38 CPU seconds for its load against
VectorChord's 29. VectorChord kept its recall but
its searches for side-B queries (not side A's) were 1.5 to 1.8 times slower than after a rebuild (2.59 against 1.44 ms at
probes 20; 10.15 against 6.16 at 160): its side-A lists took the new rows. At side-B recall near
0.986, proven took 0.71 ms, HNSW 2.48 (3.5 times) and VectorChord 10.15 (14 times).

**Phase 3, rebuilt.** Builds of 800k: proven 51.4 s, VectorChord 112.4 s, HNSW 499.8 s. proven's
`proven.recall` missed 0.9 and 0.99 overall here (0.895 and 0.985; side A 0.855 and 0.976). At
0.99 the build's table was optimistic (512 lists: 0.991 in it, 0.986 on real queries); at 0.9 it
was right (64 lists: 0.902 in it, 0.903 on the calibration sample), but it keeps no margin, so the
other 500 queries found 0.895. P58 fixes both. At side-B recall 0.984 to 0.988, proven took 0.61
ms in this session (0.54 to 0.82 over three runs) and HNSW 2.71 (ef_search 80, 0.9875).

A caution on HNSW's load: pg_proven builds and `check.sql` runs (one core, `nice 19`) overlapped it,
so its 2,852.8 s may be a little high, and its `load_cpu_s` (3,690 s, which counts every core) is
not HNSW's alone. Its rate here was about 140 rows a second into a graph of 400k to 800k rows (in
P48 it loaded 800k rows into an empty index in 3,030 s, about 260 a second).

## P58. `proven_calibrate`: the recall table measured on real queries (2026-12-08)

The miss in P57 has one cause: `proven.recall` reads a table that the build measured with the
index's own rows as queries (up to 200), and real queries can lie elsewhere. First we tried to
predict a query's list count from what the search sees (`lab/vec/recall_features.py`, offline: an
IVF model of the index with k-means lists on side A, not proven's own; the distance to the nearest
centre, to the 10th, and their contrast). In that model the best feature raised side B at 0.95
from 0.879 to 0.921 and read more lists for every query: not enough. Side-B queries are not far
from the centres in a way the index can see; their neighbours are spread over more lists.

So pg_proven gains `proven_calibrate(index, queries, k)` (pg_proven 3c4083d, bf143b4). For each
query in the sample it runs the exact search, then a search of each count in the build's table (1,
2, 4, ... lists) as `proven.recall` searches them, and compares the rows. It stores the table in
the metapage, tied to the build's generation; `proven.recall` reads it in place of the build's,
under filter quals too, until the index is built again. Inserts and folds keep it; a rebuild, or
an empty array, clears it. It needs MAINTAIN on the table.

The first version stored the mean share. drift.py calibrated on the 500 timing queries (none of
the 500 whose recall it reports) after each phase, and swept again (`build=pg-cal`). Query drift
was fixed, but a target of 0.9 then missed by sampling error alone after the load and the rebuild
(0.894 and 0.895): the sample said 64 lists find 0.903, and on the other queries they found 0.894.
The second version (bf143b4) stores the mean less two standard errors of it, so that a target the
stored share reaches holds at about 97.5% confidence on other queries like the sample's.
Results (`build=pg-cal2`), overall recall for targets 0.9, 0.95 and 0.99:

| Phase | Build's table | Calibrated (bound) | Side B, calibrated |
|---|---|---|---|
| Side A only (query drift) | 0.870, 0.927, 0.988 | 0.927, 0.968, 0.9986 | 0.903, 0.958, 0.9975 |
| Side B loaded (data drift) | 0.938, 0.970, 0.9964 | 0.938, 0.970, 0.9964 | 0.965, 0.9875, 0.9992 |
| Rebuilt on both sides | 0.895, 0.965, 0.985 | 0.939, 0.965, 0.995 | 0.970, 0.984, 0.9975 |

On this one held-out set of 500 queries every target holds overall after calibration, and on side
B alone; the smallest margin is 0.003 (side B at 0.9: 0.9029 on 240 queries). One subgroup
misses: after the rebuild, side A alone found 0.948 at 0.95. The sample mixes both sides as the
queries do, so the promise is for that mix, not for each part of it. The bound is for the mean
over all queries like the sample's (about 97.5% confidence); another finite set of 500 falls
below it about 8% of the time (the difference of two means has √2 times the standard error). The calibration took 12.5 s on 400k rows and 20
to 21 s on 800k (500 queries, 13 or 14 counts each). Its cost is lists: up to twice the count, where the
build's table was optimistic (query drift: 256, 512 and 2048 lists for the three targets, not 128,
256 and 1024) and also where the margin takes a count below the target (after the rebuild at 0.9:
0.903 measured, 0.889 stored, so 128 lists, not 64). Under query drift at 0.99 the median rose 0.3
to 0.8 ms (pg-cal2: 1.39 against 1.00; pg-cal: 1.70 against 0.90) and the p95 1.0 to 1.6 ms.
Timing noise at the same list count reaches 0.3 ms between phases.

`check.sql` tests it: off-row queries (8,000 rows, 64 dimensions) where the build's table picks 8
lists for 0.9 and they find 0.867, and the calibrated table picks 16, which find all; each mean and
bound recomputed by hand; a cosine index; a filtered scan; fold, clear and REINDEX; one query
(every share 0, so an exact search); and the refusals. Both runs (with and without preload) pass,
0 of 173 comparisons differ. The 0.2.0 to 0.3.0 update now also drops two 0.2.0 functions that the
0.3.0 library lacks (`proven_pin_bench`, `proven_reencode_bench`): through the 0.2.0 binary, the
updated catalog equals a fresh install, 86 objects, function bodies included.

Not done: once.py on this build; a calibration that keeps a table per k (it measures one k, 10 by
default); and a calibration under filters (the widening's exponent still comes from the build's
filtered table).

## P59. A fifth review; `proven_calibrate` made safe to ship (2026-12-08)

A red-team sub-agent read P57, P58 and the REPORT's drift section against log.tsv. It found claims
that the data did not support, and we corrected them in place (09ea622):

- The HNSW comparison on side B is now at ef_search 320 (proven 7 times faster at 0.983), not at
  ef_search 640. That point was slower than the same setting on twice the rows, and a pg_proven
  build may have shared the machine then.
- HNSW's load time in phase 2 is an upper bound, for the same reason.
- Side B was loaded 50,000 rows a transaction, not 100,000.
- The VectorChord configuration is writes.py's (with `rerank_in_table`), not the scorecard's.
- The calibration bound holds at about 97.5% confidence for the mean over all queries like the
  sample's. Another finite set of 500 queries falls below it about 8% of the time.
- A rebuild clears a calibration, and the automatic rebuild runs without one.

A second sub-agent reviewed the code of `proven_calibrate` (pg_proven 3c4083d, bf143b4) as a
hostile reviewer would. pg_proven 4e4ee6d fixes what it found:

| Finding | Fix |
|---|---|
| `LOCK TABLE` in the function can deadlock with `CREATE INDEX CONCURRENTLY` or `REINDEX CONCURRENTLY`, and fails under REPEATABLE READ | No lock. The store refuses an index that is not valid, or that was built again during the calibration (the generation changed). |
| A count where every query found every neighbor stored 1.0 (the standard error is 0) | The stored share is the smaller of the mean less two standard errors and the Wilson lower bound (z 2) on all hits pooled. 30 queries that find all 10 now store 300/304. |
| The table did not record its k | k is stored, and `proven_calibration` returns it. |
| A role with MAINTAIN could change what every role's searches find | Only the table's owner may calibrate. |
| A `search_path` with look-alike functions could take over the calls | The function pins its `search_path` and qualifies each call with `@extschema@`. The test shadows `proven_calibration`, `proven_set_calibration`, `cardinality` and `<->`. |
| An index of sets failed with an unclear error | It is refused with a message that says why (its build measures no list counts). |
| Errors raised the generic SQLSTATE, so a test that expected one code stopped `check.sql` | Each error has its own SQLSTATE. |
| The reindex worker read the calibration before it held the index | It reads it after, and warns in the log when a rebuild clears one. |

`check.sql` passes with and without preload (the outputs differ only in timings and file names).
`ALTER EXTENSION pg_proven UPDATE` from 0.2.0 gives the same 86 objects as a fresh install,
function bodies included.

Four tests for the round's remaining objections are written but not yet run (30b18e9):

- `calsplits.py`: 20 random splits of the 1,000 drift queries, to measure how often a calibrated
  table misses its target on held-out queries, in place of the one split of P58.
- `corrfilters.py`: filters that depend on the vector (a k-means topic: the query's own, or a far
  one) and a numeric filter that no index holds.
- `reembed.py`: every row's vector replaced in place by a new model's (a fixed rotation, which
  keeps all distances, so any loss comes from an index trained on the old vectors).
- `conns.py`: 8 to 256 pgbench clients; queries a second, latency, and each backend's private and
  proportional memory.

## P60. Churn: rows deleted and replaced, before and after vacuum (2026-12-08)

The red team asked what happens when rows go as well as come: a catalogue that drops and adds
products each day, or a tenant that deletes all its documents at once. `lab/vec/churn.py` tests
this on Cohere (`halfvec`, 768 d, cosine):

- A table of 800,000 rows of Cohere 1M, with its index built and autovacuum off.
- Four rounds. Each round deletes 80,000 live rows and inserts 80,000 of the 200,000 rows not in
  the table, 1,000 of each a transaction, and then runs `VACUUM (PARALLEL 0)`.
- Two modes. `random` deletes rows picked at random. `region` deletes the 80,000 live rows
  nearest one live row: a hole in one part of the space, as when a topic or a tenant goes.
- Recall is over 300 queries, against the exact top 10 of the live rows; times are over 300
  other queries, one client. Each round is measured before vacuum (the dead rows still in the
  index) and after it. At the end the index is built again and measured.
- Costs per round: wall and CPU time of the deletes and inserts and of the vacuum, the whole
  disk's writes from `/proc/diskstats` (heap, WAL, index pages and cache files), and WAL.

The engines: proven (`proven.recall` 0.9, 0.95, 0.99 and 1, and `proven.probes` 64);
VectorChord as in writes.py (2,000 lists, `rerank_in_table`, epsilon 1.9; probes 20 to 160);
HNSW (m 16, ef_construction 200; `ef_search` 40 to 640); and no vector index, as the baseline.
Nothing else ran on the machine.

### Costs per round (both modes)

| Engine | Deletes and inserts | Vacuum | Disk written | WAL of the vacuum | Index |
|---|---|---|---|---|---|
| No vector index | 2.3 to 2.8 s | 0.4 to 0.7 s | 1.31 to 1.79 GB | 5 to 10 MB | |
| proven | 6.7 to 8.4 s | 1.6 to 3.1 s | 2.55 to 3.16 GB | 26 to 123 MB | pages 16 MB at the build, 207 MB after 4 rounds; cache 464 MB |
| VectorChord | 6.8 to 10.0 s | 1.4 to 3.6 s | 1.66 to 2.20 GB | 168 to 206 MB | 166 MB at the build and after |
| HNSW (round 1, random) | 626 s | 3,352 s | 34.8 GB | 13.5 GB | 1,562 MB at the build, 1,718 MB after |

- proven writes 1.2 to 1.4 GB a round more than the table alone. Two whole caches make 0.93 GB
  of it: one fold in a background worker during the inserts (80,000 rows pass the fold line of
  50,000) and one in the vacuum, which folds whenever it removes rows.
- VectorChord's index does not grow: its vacuum frees the dead rows' space for new rows.
  proven's pages grow 48 MB a round. Each inserted row adds a delta record of 632 bytes (at 768
  d), and vacuum marks a deleted row's record dead but does not free it. The vacuum's WAL grows
  with the pages (26, 50, 84 and 115 MB in random mode). See "Page growth" below.
- HNSW kept its recall, but one round took 626 s of deletes and inserts and a vacuum of 3,352 s
  that wrote 34.8 GB, 13.5 GB of it WAL. The job's two-hour limit stopped it in round 2. We did
  not run HNSW in region mode: one round would take more than an hour.

### Recall after vacuum

Every engine kept its recall. Over the 8 rounds proven found 0.896 to 0.903, 0.967 to 0.972 and
0.9947 to 0.9970 at `proven.recall` 0.9, 0.95 and 0.99, against 0.900, 0.972 and 0.997 on the
fresh build. (The build's table has no margin at 0.9, so a sample of 300 queries misses it by up
to 0.004, as in P57.) VectorChord at probes 160 found 0.979 to 0.984 (0.982 built). After the
index was built again at the end, proven found 0.907 to 0.909, 0.971 to 0.975 and 0.995 to
0.998.

### Recall before vacuum: two faults, found and fixed

The first runs (build pg-cal2, pg_proven bf143b4) found that `proven.recall` missed its targets
while deleted rows were still in the index, and badly near a hole:

| Build | Mode | 0.9 found | 0.95 found | 0.99 found | p95 at 0.99 |
|---|---|---|---|---|---|
| bf143b4 | random | 0.886 to 0.894 | 0.958 to 0.965 | 0.978 to 0.988 | 2.7 to 4.4 ms |
| bf143b4 | region | 0.794 to 0.850 | 0.847 to 0.913 | 0.868 to 0.932 | 15 to 1,368 ms |
| 0e17fc6 | random | 0.887 to 0.894 | 0.959 to 0.966 | 0.980 to 0.989 | 2.6 to 5.1 ms |
| 0e17fc6 | region | 0.895 to 0.903 | 0.956 to 0.962 | 0.976 to 0.982 | 31 to 76 ms |
| f418b6c | random | 0.894 to 0.900 | 0.969 to 0.972 | 0.991 to 0.996 | 2.3 to 3.8 ms |
| f418b6c | region | 0.904 to 0.911 | 0.964 to 0.971 | 0.985 to 0.988 | 29 to 77 ms |
| VectorChord, probes 160 | random | | | 0.981 to 0.984 | 7.6 to 10.8 ms |
| VectorChord, probes 160 | region | | | 0.979 to 0.985 | 8.5 to 9.4 ms |

The two faults:

1. Near a hole, a search handed out the dead rows first. Each raised the scan's order bound, so
   live rows nearer than a dead row's bound were dropped later, and the next searches grew k but
   read the same lists. In round 1 of region mode, a p95 of 1.25 to 1.37 s. pg_proven 0e17fc6
   reads `kill_prior_tuple`: a row the executor found dead to every transaction gives its order
   bound back (the executor never saw that row or its value). When at least 3 of the rows a
   search handed out were dead, and more than half of them, the scan searches again with four
   times the lists (at last every list) before it hands out another row. `check.sql` has a new
   test: 3,000 of 20,000 rows deleted around one row, 20 queries inside the hole, `proven.recall`
   0.9. The old build found 7 of the exact 200 nearest live rows; 0e17fc6 finds 200.
2. A search asked for k rows, so each dead row among them made the executor ask for one more,
   and the next search could not hand out rows nearer than those already handed out, which the
   first search's tail had dropped. pg_proven f418b6c reads the table's live and dead tuple
   counts from the cumulative statistics and asks the first search for k over the live share.

With both, every target held before vacuum in random mode at 0.95 and 0.99 (0.9 found 0.894 to
0.900, within a sample's error of the build's 0.900), and in region mode at every target.

What remains:
- Near a hole, queries still cost more before vacuum: at 0.99 a median of 1.1 to 2.8 ms and a p95
  of 29 to 77 ms, against VectorChord's 5.5 to 6.5 ms and 8.5 to 9.4 ms at probes 160 (0.979 to
  0.985). After vacuum, 1.1 to 1.7 ms.
- A standby sees neither `kill_prior_tuple` nor the primary's statistics, so it searches as the
  old build did until the primary's vacuum reaches it. We did not measure a standby under churn.
- Each vacuum that removes rows writes a whole cache (464 MB here, 7.1 GB at 10M), however few
  rows it removes.

### Page growth

proven's index pages grow 48 MB a round under churn, as VectorChord's do not. Each inserted row
adds a delta record of 632 bytes (768 d), and vacuum marks a removed row's record dead but does not
free it, so the pages hold the dead records until the index is built again. With the vacuum's WAL
(each round's deletes touch most delta pages) they would grow without bound. The automatic rebuild
counted every record as a row held, dead or alive, so it fired under churn only when the records
reached `proven.reindex_growth` times the build's rows: at the default 4, after 3 times the build's
rows were replaced (about 1.4 GB of pages at 800k, 17.7 GB at 10M).

We ran 12 rounds of random churn with pg_proven preloaded (so the worker can run) and
`proven.reindex_growth = 2`, on f418b6c:

| Round | Deletes and inserts | Vacuum | Disk written | WAL of the vacuum | Pages after vacuum |
|---|---|---|---|---|---|
| 1 | 9.7 s | 2.2 s | 2.55 GB | 26 MB | 63 MB |
| 5 | 8.2 s | 2.4 s | 3.22 GB | 146 MB | 254 MB |
| 9 | 8.0 s | 2.8 s | 3.48 GB | 249 MB | 445 MB |
| 10 (the rebuild) | 8.3 s | 4.1 s | 4.90 GB | 286 MB | 16 MB |
| 11 | 7.6 s | 2.0 s | 2.94 GB | 14 MB | 63 MB |
| 12 | 7.3 s | 2.6 s | 3.00 GB | 50 MB | 111 MB |

- After round 10's vacuum the index held 1.6M records, twice the build's 800k, and the worker
  rebuilt it with `REINDEX CONCURRENTLY` in 60.6 s, while the script's queries ran. Round 10's
  counters include the rebuild: 153.6 CPU seconds (the build's parallel workers) and about 1.4 GB
  more written than round 9.
- Queries during the rebuild kept their recall: 0.9957 at 0.99 (p95 1.34 ms). Over the 12 rounds,
  after vacuum, 0.9, 0.95 and 0.99 found 0.896 to 0.902, 0.963 to 0.973 and 0.9947 to 0.9977;
  before vacuum 0.894 to 0.900, 0.960 to 0.972 and 0.991 to 0.996.
- By round 7 the vacuum's WAL (202 MB) passed VectorChord's (168 to 206 MB a round), and by round
  9 proven wrote 3.48 GB a round against VectorChord's 1.66 to 2.20.

pg_proven 47583a6 adds a rule for a table whose rows are replaced: after a fold, a format 5
index that holds as many rows that vacuum removed since its build as the build had is rebuilt
too, at any `proven.reindex_growth` above 0. The metapage now stores the rows the cache holds,
which each fold that writes a cache sets, and counts the removed rows as the built rows and the
folded records, less the cached rows. (A metapage written before the field reads 0 there, and the
rule waits for a fold that writes a cache.) We called that count exact; it was not, where a fold
writes no cache or the table is emptied (P61). b3a0f16 counts the removed rows in the metapage. For the churn above the rule fires after round
10, as `proven.reindex_growth = 2` did, so the table shows the default's behavior; the pages then
hold at most about one build's worth of dead records (482 MB at 800k, 5.9 GB at 10M) before a
rebuild. once.py A7 tests it: 20,000 rows, 6,000 replaced a round with a vacuum; no rebuild after
3 rounds (18,000 removed), a rebuild after the 4th (24,000), pages from 16.2 MB back to 1.9 MB, and
0 of 60 exact queries differing from a sequential scan. `check.sql` passes with and without preload
(it now turns autovacuum off for two of its tables, whose fold counts an autovacuum could change).

What the rule does not change: a rebuild costs a build's CPU (about 150 CPU seconds at 800k) once
for each build's worth of rows replaced, and a manual `VACUUM` that waits for its lock cancels it
(the worker tries again 1, 2 and 4 minutes later); autovacuum does not.


## P61. A full disk and a memory limit on the build (2026-12-08)

The objections: a fold writes a whole new cache beside the old one, so proven needs room on the
disk for a second cache, and may stop writes or vacuum when the disk is nearly full; and its build
may need a large machine. `lab/vec/limits.py` tests both, against VectorChord.

### A full disk

Setup: a cluster whose data directory is on a tmpfs of 1,100 MB, its WAL on the real disk (a
separate WAL volume, as many servers have). A table of 200,000 rows of Cohere 1M (312 MB). A file
on the volume sets the room left. In the insert and vacuum steps, the script sets that file again
after each batch of 1,000 rows, so that 60 MB stay free and the table can always grow, while a
fold's new cache (more than 120 MB) cannot fit. 100 batches are inserted, 1,000 rows each, one a
transaction. Then 5,000 rows are deleted and the table vacuumed, still with 60 MB free. Then the
file is removed and the table vacuumed again. After each step, 20 queries by the index (every list)
are compared with a sequential scan.

| Step | pg_proven 47583a6 | pg_proven b3a0f16 | VectorChord |
|---|---|---|---|
| Build with 150 MB free | fails at once (the build's temporary file), nothing left behind | the same | builds (it needs 86 MB) |
| Build with room | 13.2 s; takes 410 MB at its peak, keeps 122 MB | 13.1 s, the same room | 39.8 s; 86 MB |
| Insert batches that failed, of 100 | 75 | 0 | 0 |
| VACUUM after the deletes | fails (XX000: the cache file could not be written) | fails at once, writing nothing: SQLSTATE 53100, "needs about 186 MB, and the disk has 60 MB free" | succeeds |
| `VACUUM (INDEX_CLEANUP OFF)` | succeeds | succeeds | (not needed) |
| With room again | VACUUM folds all in | the same | VACUUM succeeds |
| Exact answers that differ, of 20, at each step | 0 | 0 | (VectorChord's search of every list is not exact: 5 or 6 differ) |

On 47583a6, 73 of the 75 failed batches were inserts that folded themselves (the insert at four
times the fold line, or within a minute of a worker's failed fold) and wrote until the disk was
full. The other 2 failed to extend the table: a fold's partial file had taken the room. One fold
succeeded, because the script gave room back after each batch while the fold wrote; that is an
effect of the script, not of the build.

pg_proven b3a0f16 checks for room before a fold writes. It needs room in some cache directory for
the cache's bytes a row, times the rows the cache holds and the unfolded ones, and a sixteenth more.
Without room:
- an insert does not fold and goes on, and the server's log says so at most once a minute a
  backend;
- vacuum's cleanup fold, which only makes searches faster, is skipped, so the vacuum finishes;
- a worker, `proven_fold`, and a vacuum that removed rows fail at once with SQLSTATE 53100, before
  they write a byte, and the message gives the room needed. The hint names `VACUUM (INDEX_CLEANUP
  OFF)`, which vacuums the table without its indexes. Postgres's failsafe does the same by itself
  near transaction ID wraparound.
Searches read every unfolded row meanwhile, so they slow down as those grow (59 MB of unfolded
records after the 100,000 rows here).

What remains, honestly: a vacuum that removes rows needs room for a whole new cache (186 MB here,
about 7.1 GB at Cohere 10M), where VectorChord's and HNSW's vacuums need none. And a build needs room
for its spool and its cache (410 MB at its peak here, against VectorChord's 86 MB).

once.py D1 tests this on a 300 MB tmpfs: 50,000 rows inserted with 12 MB kept free, past four times
the fold line. On 47583a6, 40 of 50 inserts failed; on b3a0f16, none, and the rest holds as above.

### A review of the rule for replaced rows (47583a6)

A sub-agent reviewed 47583a6 and found three faults, all in how the removed rows were counted (the
built rows and the folded records, less the rows the cache holds):
- F1: a vacuum fold on a node with no cache file (none under its name, none in the history to
  fold forward from) set the cache's rows to 0, and the rule waited for a fold that writes a cache.
  A primary that lost its caches and serves no index queries (reads on standbys, no preload) never
  makes one, so its pages would grow to the old 4x bound again.
- F2: a table emptied by DELETE and vacuumed wrote a cache of 0 rows, which reads as "not counted".
- F3: after a downgrade to an older binary and back, a stale count could cause or skip one rebuild.
b3a0f16 counts the rows each fold removes in the metapage (`removed_since_build`), whether or not
a cache is written; a build and `adopt` set it to 0. That fixes F1 and F2. F3 can now only under-count
(an older binary's folds add nothing). once.py A8 is A7 on a node whose cache file was removed while
the server was down: on 47583a6 no rebuild came; on b3a0f16 the index is rebuilt after round 4 and
not after round 3. The review found the arithmetic, the metapage layout and the WAL logging sound.

### once.py

On 47583a6, 78 of 79 checks passed. W2 (e) failed: a fold by hand under `statement_timeout` at half
an equal fold's time ended before the timeout took effect, so it moved the fold on (both exact
checks found 0 of 20 different). The test now sets the timeout at a quarter of that time. On
b3a0f16: D1, A7, A8 and W2 pass, and `check.sql` gives the same output with and without preload.

### A memory limit on the build

The objection: proven's build needs a big machine. `limits.py memory` builds each index on the
writes cluster's `base` table (Cohere 1M as `halfvec`, 1,000,000 rows) with Postgres in a memory
cgroup (v1) of 2,048, 1,024, 512 and 384 MiB. The cgroup holds the postmaster, every backend and
the page cache they cause. `shared_buffers` is 128 MB and `maintenance_work_mem` half the limit (1 GB
with no limit). After the build, 100 queries measure recall against the exact top 10 (proven at
`proven.recall = 0.95`, VectorChord at probes 80). Build seconds, with recall:

| Limit | proven b3a0f16 | proven e273ed7 | VectorChord, defaults | VectorChord, 32 rows a list |
|---|---|---|---|---|
| none | 76.0 (0.969) | 62.2 (0.969) | 92.4 (0.962) | 25.6 to 26.7 (0.966) |
| 2,048 MiB | 80.7 | 67.0 | 103.8 (0.968) | 24.5 (0.978) |
| 1,024 MiB | 114.0 | 73.2 | killed by the OOM killer after 1.9 s | 24.6 to 27.6 (0.976 to 0.980) |
| 512 MiB | 414.2 | 90.1 | killed after 1.1 s | 25.3 to 25.6 (0.966 to 0.973) |
| 384 MiB | 645.4 | 105.7 | killed after 0.6 s | 24.4 to 28.1 (0.965 to 0.975) |

(proven's recall is 0.969 in every row. The VectorChord ranges are two sessions, b3a0f16's and
2931a58's.)

- VectorChord's default build reads a sample of 256 rows a list into memory (512,000 rows for its
  2,000 lists) and is killed under 1 GiB; the OOM kill restarts the whole server (crash recovery).
  With 32 rows a list (`sampling_factor = 32`, 64,000 rows) it builds in about 25 s at every limit,
  2.4 times faster than proven with no limit and 4 times faster at 384 MiB, at the same recall
  within its build-to-build spread (about 0.01). That is a loss: VectorChord's k-means on a small
  sample is cheaper than proven's on every row, and its build needs less memory (a peak of 262 to
  272 MB of anonymous memory, against proven's 283 to 302).
- proven never failed at b3a0f16, but it took 5.4 times as long at 512 MiB as with no limit, and
  8.5 times at 384 MiB.

Why, by phase (`/proc/PID/io` and the cgroup's `memory.stat` at 512 MiB):
- The recall measurement searched every list for each of its 200 queries, twice (once under its
  filter), to get their exact answers. Each search read the whole cache, which did not fit in the
  memory left: 8 million page faults and 50 GB read, 452 s of a 556 s build (measured with the
  queries already in parallel, before 2931a58).
- The encoding wrote each page of the new cache many times: 9 GB written for a 608 MB cache. It
  writes each row at its place, in list order, so it writes all over the cache at once; under the
  limit the system writes dirty pages out, and the next rows dirty them again.

The fixes:
- kernel e45f147: an argmin on vector lanes for the k-means assignment, and pass 1 rotates only the
  coordinates it keeps. The same bytes; the kernel's build of Cohere 1M from 51 to 54 s down to 39
  to 42 s.
- kernel 0a2e162: `BuildOptions::window`. The encoding goes over the rows once for each window of
  places and encodes the rows whose places fall in it. The same bytes for any window (a test builds
  with 2, 3, 7, 1,000 and n windows).
- kernel 5f3795b and dd09384: `nearest_rows`, the exact nearest rows of many queries in one pass
  over the rows (a GEMM a block at a time, the nearest k + 8 then ranked in f64): 1.8 s for 200
  queries on Cohere 1M, 2.0 s with the filter.
- pg_proven 2931a58: the measurement runs its queries in parallel on the build's threads (11.7 s to
  3.5 s with no limit), takes the exact answers from `nearest_rows`, and stops a query's ladder once
  a search finds all ten (a search of more lists reads the same lists and more). The recall tables
  of Cohere 1M are the same to the last digit as before, filtered and not. At 512 MiB the
  measurement takes 6 s, not 452. The encoding's window is `maintenance_work_mem`.
- pg_proven e273ed7: 2931a58 was killed by the OOM killer at 384 MiB, 45 s in, where b3a0f16 had
  finished. Its peak of anonymous memory was 351 MB, 146 MB of it in glibc's per-thread arenas:
  glibc raises its threshold for mapping a block of its own each time it frees one (up to 32 MB),
  so the build's buffers of a few MB stayed in the arenas once freed. b3a0f16 had peaked at 350 MB
  and finished by a few MB. e273ed7 fixes the threshold at 1 MB during a build: the peak is 286 MB,
  and the build finishes at every limit.

What did not work, measured at 512 MiB:
- Windows do not stop the rewriting. In 3 windows of 256 MB the encoding wrote 6.9 GB for the
  608 MB cache (9.1 GB in one); in 5 of 128 MB, 5.5 GB; in 10 of 64 MB, 4.3 GB but it read the
  rows 10 times, and it took as long (about 55 s, against 10 s with no limit). The system writes a
  window's dirty pages out while the window is still being written, so a page is written more than
  once whatever its size. A fix would encode the rows in their order into a file a window apiece,
  and then copy each window to its place in one go; not done.
- Marking the spooled rows as cold (`MADV_COLD`) once a pass has read them changed nothing (8.3 GB
  written); nor did reading them at random during the measurement (`MADV_RANDOM`; the cause was the
  cache, not the spool).

What remains:
- With no limit proven builds Cohere 1M in about 60 s, VectorChord with a small sample in 25.
  Most of proven's build is k-means: each of 7 rounds compares each row with about 3,000 centres
  (24 groups of lists) at 128 dimensions, about 2.7e12 multiply-adds in all. Bounds that skip rows
  that cannot move (Hamerly's) would cut most rounds after the first; they change the lists, so
  they need a test of recall. Not done.
- Under a limit, the encoding still writes its cache several times over (above), and before
  k-means the build reads the spool about 6 times (1.5 GB each: the checks, the mean, the
  covariance's sample, pass 1).
- proven's build needs about 290 MB of anonymous memory at 1M rows whatever
  `maintenance_work_mem` says (the rows' leading coordinates as int8, 128 MB, and the build's
  arrays and buffers); 384 MiB is about the least it builds in.

## P62. Two ways to cut the build's k-means, neither kept (2026-12-08)

P61 named the k-means as most of proven's build time, and Hamerly's bounds as a way to cut it. Kernel
proven dd09384, `examples/buildbench` on Cohere 1M (cosine, 4 threads, no other load). The
partition (k-means and the placings) takes 22 to 24 s of a 39 to 43 s build; the 7 placings
(each row against about 3,000 centres) take 2.3 to 2.8 s each, 17.5 s in all.

**Hamerly's bounds.** Each row keeps an upper bound on its distance to its list's centre and a
lower bound on its distance to every other centre it is compared with. After a round, the first
grows by its centre's move and the second shrinks by the largest move among those centres. A row is
not compared again while the bounds stay apart by more than the f32 scores' rounding (1e-4 of
(|x| + |c|)^2, about 13 times Higham's bound for 128 terms), so the lists and centres stay the same,
bit for bit. A test checked that on 40,000 clustered rows, a quarter of them repeats, at 1 and 4
threads; on Cohere 1M the segment's hash was the same (`cec41623ccb474cd`).

It passed over almost no rows: 0, 141, 425, 2,370, 2,313, 7,934 and 26,322 of 1,000,000 in the 7
placings. Among about 3,000 centres at 128 dimensions, the largest move of any of them in a round
is wider than the gap between a row's two nearest centres. The build took the same time (39.5 s
against 39.2 s, three runs each). P61's guess that the bounds "change the lists" was wrong too:
with the rounding allowed for, they cannot.

**Fewer centres a round.** After the first placing, compare each row only with the K centres
nearest its own list's centre (found among the lists its group is compared with); the last placing
stays whole. Recall@10 on Cohere's 1,000 queries (proven's own search, `tail` 0.5):

| K | build s | k-means objective | 4 lists | 16 | 64 | 128 | 256 |
|---|---|---|---|---|---|---|---|
| all (now) | 42.1, 42.7 | 0.112064 | 0.6506 | 0.8017 | 0.9040 | 0.9443 | 0.9703 |
| 32 | 32.0 | 0.113026 | 0.6381 | 0.7918 | 0.8977 | 0.9402 | 0.9685 |
| 64 | 33.8 | 0.112789 | 0.6412 | 0.7939 | 0.8994 | 0.9418 | 0.9690 |
| 128 | 36.7 | 0.112589 | 0.6447 | 0.7963 | 0.9008 | 0.9447 | 0.9714 |

A round with fewer centres placed 2% to 5% of the rows elsewhere than a whole placing would have.
The build is 13% to 25% faster and the lists are worse: recall falls by 0.003 to 0.012 below 128
lists. proven's lead is its search, so a faster build that costs recall at every list count is not
worth having. Not kept.

What remains: the build's k-means is as fast as this design allows. A faster build would need
fewer rows in the rounds (VectorChord trains on 32 rows a list), which also costs recall, or a
cheaper comparison (int8 products in place of f32).

## P63. Filters that go with the vector, and filters the index does not hold (2026-12-08)

A buyer's objection (round 5, D1): "your filter numbers use tenants drawn at random. Real filters go
with the vector (a product's category goes with its description), and some are on columns your
index cannot hold." `lab/vec/corrfilters.py` tests both on Cohere 1M (halfvec, cosine). Each row
gets a `topic`, the nearest of 100 k-means centres, and a `price`, uniform in [0, 100) and
independent of the vector. pg_proven holds `topic` in the index (`(embedding halfvec_cosine_ops,
topic)`); it cannot hold a numeric column, so `price` is the executor's. HNSW and VectorChord leave
every filter to the executor (or to VectorChord's prefilter). Filters, for 100 queries:

- **same topic**: the query's nearest centre's topic, about 1% of the rows, near the query;
- **far topic**: its 50th nearest centre's topic, about 1%, far from it;
- **price < 10** (10%) and **price < 1** (1%): in no vector index;
- **same topic and price < 10**, **far topic and price < 10**.

**Before (pg_proven e273ed7).** Two faults.

1. Under `price`, the scan prepared for 10 rows (the LIMIT). The executor kept about one, asked for
   more, and the scan searched again for four times as many, then again. A later search's rows whose
   bounds were below the value already handed out could not be handed out in order, so they were
   left out. At every target, `price < 10` found 0.17 to 0.18 of the true 10 in 1.6 to 1.9 s, and
   `price < 1` 0.025 to 0.027 in 1.4 to 1.8 s. With `same topic and price < 10`, 22 to 34 of the
   100 queries came back with fewer than 10 rows.
2. Under far topic, the lists nearest the query hold few of the topic's rows: at targets 0.9 and
   0.99, 0.331 and 0.828 of the true 10.

**The fixes.**

- pg_proven f5794f8: amcostestimate records, with the LIMIT, the planner's estimate of the share of
  the rows the scan hands out that the executor keeps (the table's rows after all its quals, over
  those after the index's own). The scan prepares for the LIMIT over that share, plus three standard
  deviations of the binomial count, and widens its lists for that share as it does for its own
  quals.
- Kernel fb6ccd3: under a filter, a search of some lists reads on, nearest list first, until the
  lists it reads hold as many kept rows as that many lists hold on average. That lifted far topic
  to 0.572 and 0.896 only: from far away, the centres rank the topic's lists poorly (0.98 needed
  half of the 15,625 lists).
- Kernel 93b09d4 and db402e2: under a sparse filter (under one row in 8 kept), where the nearest
  lists hold fewer kept rows than chance explains (three standard deviations below the mean, or
  half of it if that is more), the search reads every list. The kept rows are then scored one at a
  time, and the answer is exact. A filter that keeps rows at random falls below that bar about once
  in a thousand searches.

pg_proven 964a494 takes the kernel at db402e2. `sql/check.sql` gains a check for `price < 10` and
`price < 1` on a column the index does not hold (all 100 queries get 10 rows; at least 850 and 950
of the true 1,000 at 0.9 and 0.99; with the first search held to 10 rows it found 703). The kernel's
sparse-filter test now expects the lists so read, and that some searches read on (and some read
every list).

**What the fixes cost elsewhere.** Old (e273ed7) and new builds were swapped in and out of the same
server in turns, with the same 100 queries each time. This machine's speed drifts by up to 30% over
minutes (the old build's own median for one filter went from 1.7 to 2.3 ms between turns), so only
turns close together count.

- No filter: the same (0.74 and 0.75 ms at 0.9; 1.1 to 1.3 ms at 0.99 for both).
- Same topic and far topic, exact, eight turns of each build: medians 2.04 and 2.01 ms, 2.00 and
  2.02 ms. Same topic at 0.9 and 0.99: the same rows, and times within the drift.
- Skewed tenants and tags (`skewfilters.py`'s ten filters, which keep rows at random): the same
  recall on every filter at every target, to the third decimal, and no query short. One fault
  showed: on "any of tags 300 to 303", exact search took 12.4 ms against 10.0 ms (medians of five
  turns). The planner rounds the table's estimated rows to a whole number (7,512 of 1M), so the
  share of rows the executor keeps came out at 0.9998, not 1, and the first search prepared 22 rows,
  not 10. pg_proven afd8d10 counts every row as passing within a row of what the index's own quals
  keep. It also takes the margin from the binomial count itself: the fewest rows n with
  n p - 3 sqrt(n p (1 - p)) = LIMIT, which is 240 rows at LIMIT 10 and p = 0.1, 2,490 at 0.01, and
  12 at 0.99. (The old margin gave 215 rows at 0.1, where 10 pass in all but 3 scans in a thousand,
  not one; afd8d10's commit message gives 11 rows at 0.99, which is wrong.) After it, the two
  builds took 12.3 and 12.0 ms there, in turns.

**After (pg_proven afd8d10).** Found of the true 10, and median ms, 100 queries. HNSW (m 16,
ef_construction 200, iterative scan) and VectorChord (2,000 lists, prefilter) are from the D1 run on
the same table: of the settings run, the fastest that found 0.95, or the one that found the most
where none did. The prefilter engine is a b-tree and a sort (exact). No proven query came back
short.

| Filter | proven 0.9 | proven 0.99 | proven exact | HNSW | VectorChord | prefilter |
|---|---|---|---|---|---|---|
| same topic | 0.991, 2.02 | 1.000, 1.92 | 2.29 | 0.971, 7.4 | 0.978, 6.9 | 52.3 |
| far topic | 0.976, 2.00 | 0.973, 1.97 | 2.27 | 0.883, 261 | 0.473, 68.5 | 43.4 |
| price < 10 | 0.942, 2.35 | 0.995, 3.51 | 44.0 | 0.961, 6.2 | 0.988, 19.7 | 419 |
| price < 1 | 0.944, 13.3 | 0.998, 22.3 | 78.2 | 0.952, 29.4 | 0.976, 24.5 | 36.8 |
| same topic, price < 10 | 0.999, 3.12 | 1.000, 5.31 | 3.78 | 0.955, 7.8 | 0.951, 5.6 | 23.2 |
| far topic, price < 10 | 0.951, 4.94 | 0.979, 3.16 | 4.15 | 0.962, 827 | 0.362, 205 | 17.5 |

Exact search under `price` is faster too (`price < 10` 115 to 44 ms, `price < 1` 208 to 78 ms):
it prepares its rows in one search, not in a series. Against the best of HNSW and VectorChord on
each filter, proven at 0.9 finds more on four filters of six, in 0.56 to 0.006 of the time. On
`price < 10` and `price < 1` it finds 0.942 and 0.944 against HNSW's 0.961 and 0.952, in 2.35 and
13.3 ms against 6.2 and 29.4 ms; at 0.99 it finds more than either engine, in less time.

**What remains.**

- Far topic at 0.99 finds 0.973, short of its target. Those queries' nearest lists hold about as
  many kept rows as chance would leave them, so the search does not read every list, but the
  kept rows' lists still rank poorly from far away. This is P57's drift, inside one topic;
  `proven_calibrate` on such queries is the remedy there. HNSW reaches 0.883 here in 261 ms, and
  VectorChord 0.473 in 68 ms.
- The scan for `price` depends on the planner's estimate of the share that passes. Where the
  estimate is high (a skewed column without statistics), the scan searches again for more rows,
  and rows that come too late to hand out in order are left out. A saved plan keeps the estimate
  of the last plan this backend made for the index.

## P64. A review of the filter fixes: each scan takes its share from its own plan (2026-12-08)

A sub-agent read the code of P63's fixes (pg_proven f5794f8 to afd8d10, kernel fb6ccd3 to db402e2)
and ran nothing. Its findings, and what we did with each:

1. **The planner's figures reached the scan through one value a backend, not through the plan.**
   amcostestimate wrote the LIMIT and the share for the last path it costed for an index, and every
   later scan of that index read it. A saved plan (a generic plan, PL/pgSQL's static SQL, a
   driver's prepared statement after five runs) took the share of whatever query was planned last;
   in one statement with two scans of the index (UNION ALL, a CTE, a LATERAL subquery) the last
   planned set both; on a partitioned table only the last partition costed had its own.
   **Fixed.** amcostestimate now writes the share into the path's row estimate, in its fraction
   (the rows are a whole number; the fraction holds one of 1,001 steps from 1 down to a
   millionth, and EXPLAIN, which prints rows with no decimals, shows the same). The executor's start hook walks
   the plan: for each ordered scan of a proven index it takes the share from that scan's plan
   rows, the LIMIT and OFFSET of the Limit node above it (a constant or a statement parameter),
   and the share of rows kept by the quals and joins between them (a join counts for its outer
   side: its rows over the outer side's). The scan takes these at its first rescan, by the address
   of its ORDER BY keys, which the executor hands to every rescan of that scan.
   `tests/once.py` Q9 reads what each scan prepared (a DEBUG1 line) in each case: plain, `price <
   10`, OFFSET, a generic plan with another plan of the index made between its runs (with and
   without `price`), UNION ALL of the two, a partial index, a semi-join, and LATERAL. Each gets its
   own share and LIMIT. `sql/check.sql` gains three checks at `proven.recall` 0.99, 1,000 rows:
   a saved plan run after another plan of the index, one branch of a UNION ALL, and a partitioned
   table; each found 1,000 of the true 1,000 (the check asks for 950), with no query short. On
   afd8d10 the first of them fails: 500 of 1,000. (A CTE is not tested.)
2. **A partial index made the share far too small.** The planner drops a qual that the index's
   predicate implies from the index's quals, but not from the table's rows, so `WHERE tenant = 42`
   on an index `WHERE tenant = 42` counted as a filter that keeps one row in 100. **Fixed:** the
   index's own quals now include its predicate (`add_predicate_to_index_quals`). Q9 checks it.
3. **The share misses what the executor drops above the scan, and depends on estimates.**
   - Joins and semi-joins: **fixed** for the outer side of a join, as in 1. (Q9: semi-join 240 rows
     at LIMIT 10, share 0.1.)
   - `LIMIT $1`: **fixed** (the Limit node's count is evaluated when it is a parameter).
   - A generic plan estimates `price < $1` at one row in 3, whatever `$1` is; a table never
     analyzed has default estimates; the planner multiplies the shares of correlated quals. **Not
     fixed:** the scan prepares for what its plan estimates. Where the estimate is high it searches
     again for four times as many rows, and rows it can no longer hand out in order are left out.
     Where it is low it prepares more rows than it needs. The README says so.
   - Quals on columns the index does not hold that go with the vector get no read-on. **Not
     fixed.**
4. **The kernel's "fewer kept rows than chance explains" took the average list's size.** A query
   whose nearest lists are small read on under any filter, even one that keeps every row, and
   under a sparse filter could go to a search of every list. **Fixed** in kernel bb39729: the
   rows a random filter would leave are the rows in the lists asked for times the share kept, and
   the bar is three standard deviations of that count (the "or half" bar is gone). A random
   filter falls below it in about one search in 700. Reading on now selects the nearest lists in
   batches that double, not by sorting every list that holds kept rows. The search of every list
   so reached runs with no read-ahead, as other searches of every list do. `tests/exact.rs` now
   checks that at most one search in 50 under its random filters reads every list (bb39729's
   message says "as often as they read on", which is wrong).
5. **Low.** pg_proven's retry loop asked the kernel again with four times the lists after the
   search had found every kept row; it no longer does (`hits < kept rows`). `waited()` still counts
   the faults of the search of every list that a search of some lists turns into: not fixed.

**What the fixes do on Cohere 1M.** pg_proven afd8d10 (proven db402e2) and 497e7bf (proven
bb39729) were swapped in and out of the scorecard cluster in turns (old, new, new, old), with the
same 100 queries each time. Found of the true 10 at targets 0.9 and 0.99; times are the mean of
two medians of a build's two turns, in ms. No query of either build came back short.

| Filter | afd8d10 0.9 | new 0.9 | afd8d10 0.99 | new 0.99 |
|---|---|---|---|---|
| same topic | 0.991, 1.96 | 0.991, 1.85 | 1.000, 2.48 | 1.000, 2.56 |
| far topic | 0.976, 3.48 | 0.994, 3.06 | 0.973, 2.73 | 0.990, 3.35 |
| price < 10 | 0.942, 2.58 | 0.942, 2.62 | 0.995, 4.39 | 0.995, 4.94 |
| price < 1 | 0.944, 18.8 | 0.944, 16.2 | 0.998, 24.0 | 0.998, 23.0 |
| same topic, price < 10 | 0.999, 3.55 | 0.999, 3.85 | 1.000, 4.10 | 1.000, 4.29 |
| far topic, price < 10 | 0.951, 4.02 | 0.969, 3.49 | 0.979, 4.55 | 0.987, 4.15 |

A topic far from the query now meets its target at 0.99 (0.990, against 0.973). We did not measure
why. The likely cause: the lists nearest these queries hold more rows than the average list, so
counted by their own sizes they should hold more of the topic's rows than before, and the search
reads on further. Exact search took the same time on both builds (49 to 57 ms under `price < 10`,
80 to 85 ms under `price < 1`). The times differ by no more than this machine's drift between
turns (one build's own medians for one filter differ by up to 1.2 ms).

On `skewfilters.py`'s ten filters, which keep rows at random (tenants and tags of Zipf sizes), in
turns the same way, the new build found as much as afd8d10 in each of the 40 cases (ten filters,
four targets), and 0.001 to 0.003 more in five of them (tag 10 at 0.9: 0.937 against 0.935; tag
100 at 0.9: 0.951 against 0.948). No query came back short. The times were within the drift: the
slowest filter, "any of tags 300 to 303", took 12.9 to 15.5 ms on both.

`corrfilters.py run proven` on the new build (log.tsv, 24 rows; found of the true 10, and median
ms; no query short). Most of this run's times are above those of the turns just before it, for
the same build and filter, by up to 40% (same topic at 0.9: 2.50 ms, against 1.82 and 1.87), and
one is below (far topic at 0.9: 2.73 ms, against 2.98 and 3.14): this machine's speed drifts.

| Filter | 0.9 | 0.95 | 0.99 | exact |
|---|---|---|---|---|
| same topic | 0.991, 2.50 | 0.998, 2.72 | 1.000, 3.50 | 2.74 |
| far topic | 0.994, 2.73 | 0.985, 2.96 | 0.990, 4.65 | 3.18 |
| price < 10 | 0.942, 3.02 | 0.979, 3.80 | 0.995, 4.92 | 53.5 |
| price < 1 | 0.944, 16.0 | 0.979, 18.7 | 0.998, 22.3 | 86.6 |
| same topic, price < 10 | 0.999, 3.13 | 1.000, 4.56 | 1.000, 4.66 | 4.05 |
| far topic, price < 10 | 0.969, 4.24 | 0.971, 4.22 | 0.987, 4.66 | 3.52 |

Every target holds on every filter but one: far topic and `price < 10` at 0.99 found 0.987 (0.979
on afd8d10). Far topic finds more at 0.9 (0.994) than at 0.95 (0.985): the
lists a search reads on to depend on how many it was asked for, and we did not look further. Against
HNSW and VectorChord on the same table (P63's D1 run), far topic at 0.9 is now 0.994 in 2.7 ms,
against HNSW's 0.883 in 261 ms and VectorChord's 0.473 in 68.5 ms.

**What remains.**

- The scan prepares for what its plan estimates. A generic plan estimates `price < $1` at one row
  in 3, whatever `$1` is; a table never analyzed has default estimates; the planner multiplies the
  shares of correlated quals. Where the estimate is high, the scan searches again for four times
  as many rows, and rows it can no longer hand out in order are left out; where it is low, the
  first search prepares more rows than it needs.
- Quals on columns the index does not hold that go with the vector (a `price` that rises with a
  topic) get no read-on: the search reads its lists as for a random filter.
- A scan with no LIMIT the walk can reach (one below a sort, an aggregate or a join's inner side,
  or a LIMIT of an expression) prepares for 10 rows over its own share, and searches again for more
  as the executor asks.
- `waited()` counts the page faults of a search of every list that a search of some lists turns
  into.

On the final build (542204fb0adf, kernel from git at bb39729): `check.sql` with and without
`shared_preload_libraries` (0 of 175 comparisons differ, the 10 expected errors, the three new
checks 1,000 of 1,000) and Q9 pass. The full `tests/once.py` passed 82 of 82 on the build before it,
made from the same kernel source through a local path.

## P65. Many connections: 8 to 256 clients, and each backend's memory (2026-12-08)

A buyer's objection (round 5, D3): "your throughput tables stop at 8 clients on 4 cores. Our
application keeps a pool of hundreds of connections. An index that maps its data into each backend,
or keeps memory in each, may run such a server out of memory, or slow down under it."

**Setup.** `lab/vec/conns.py` on the scorecard cluster (`max_connections = 300`), table
`cohere_1m_s` (Cohere 1M as `halfvec`, which holds a proven, an HNSW and a VectorChord index; the
other indexes are marked invalid for each engine's run). Postgres's own `pgbench` (C, 4 threads,
`-M prepared`) holds 8, 64 or 256 connections for 30 s each; every query asks for the 10 nearest
rows to one of the 1,000 Cohere queries, picked at random. Each engine starts warm. Every 2 s the
script reads each backend's `/proc/<pid>/smaps_rollup`: its anonymous memory (its own heap: what
each further connection costs) and its proportional shares of shared memory and of mapped files.
Then one connection runs the 1,000 queries; its recall of the true 10 and its idle anonymous memory
are logged. Each engine runs at its scorecard setting for about 0.95 recall. conns.py now reads the
table's column type and casts the queries to it, and logs that recall (open-search-bench 457f1bb).

**First run** (pg_proven 542204fb0adf; queries a second, and p50 / p99 in ms):

| clients | proven, `proven.recall` 0.95 (found 0.9710) | HNSW, `ef_search` 80 (0.9679) | VectorChord, 40 probes (0.9319) |
|---|---|---|---|
| 8 | 6,990; 1.04 / 2.84 | 1,272; 5.66 / 16.3 | 1,579; 4.71 / 11.7 |
| 64 | 4,621; 12.5 / 34.0 | 1,212; 46.8 / 175 | 1,306; 44.5 / 125 |
| 256 | 4,433; 37.7 / 135 | 893; 156 / 3,021 | 1,032; 195 / 756 |
| a backend's own memory, idle after 1,000 queries | 7.5 MB (6.2 before) | 6.5 MB (6.2) | 24.3 MB (6.2) |

No transaction failed. proven served 3.8 to 5.5 times HNSW's queries a second, and 3.5 to 4.4
times VectorChord's (whose setting found less). But proven lost 34% from 8 to 64 clients, where
HNSW lost 5% and VectorChord 17%. At 256 clients HNSW's p99 was 3.0 s. (HNSW's memory sums at 256
clients are not reliable: no 2 s sample saw all its backends.)

**Why proven lost a third at 64 clients.** `perf` at 8 and 64 clients (`profconns.py`): one
function, `rotate_half_avx512`, rose from 0.054 to 0.142 ms of CPU a query, while the rest of the
query grew about 6%. The likely cause: that function rotates the query with each backend's own
16-bit copy of the basis (P45's `proven.half_basis`, on by default). At 768 dimensions the copy is 0.8 MB, in each
backend's own memory. With 64 backends on 4 cores, each core runs 16 of them in turn, and their
copies (13 MB a core) do not stay in the core's 2 MB L2 cache. The stored basis (1.5 MB in f32) is
one map of the cache file for all backends, so its lines stay in each core's cache whichever
backend runs. With `proven.half_basis` set off and on in turn (`abhalf.py`, 20 s each, the same
pgbench query):

| clients | on | off | off | on |
|---|---|---|---|---|
| 8 | 6,088 | 6,626 | 6,954 | 6,991 |
| 64 | 5,035 | 5,669 | 5,733 | 4,756 |

At 8 clients the two are about even; at 64, off serves 11% to 17% more in each pair of turns. At 768
dimensions the copy gained little even alone: 1.0 to 1.1 times from 32 lists in the kernel, 0.95
times at 512 lists (P45). At 1,536 dimensions it was 1.10 to 1.37 times faster, and at 3,072 1.22
to 1.37 times in Postgres, where the basis (7.9 MB and 34 MB) does not fit in a core's cache
anyway.

**What changed.** pg_proven 80bd2ee: `proven.half_basis` is now `auto` (the default), `on` or
`off`. `auto` makes the copy only above 1,024 dimensions. The build measures its recall table with
the same rule, so a search at `proven.recall` finds what the table says. The other spellings
Postgres takes for a boolean (`true`, `false`, `yes`, `no`, `1`, `0`) stay valid as hidden
values, so a configuration written for the old setting still loads. `check.sql` with and without
`shared_preload_libraries`: no query differs from the sequential scan, and the 10 errors are the
10 the script expects.

**Second run** (pg_proven 80bd2ee; proven only; about 30 minutes after the first run, so not in
turn with it):

| clients | proven | change from the first run |
|---|---|---|
| 8 | 6,895; 1.08 / 2.83 | -1% |
| 64 | 6,185; 9.05 / 30.1 | +34% |
| 256 | 5,520; 30.8 / 128 | +25% |
| a backend's own memory, idle | 6.7 MB (6.2 before), recall 0.9711 | -0.8 MB |

In turn on 80bd2ee, `auto` (no copy at 768 dimensions) and `on` (the copy, as before), 20 s each
in the order auto, on, on, auto, auto, on (queries a second):

| clients | auto | on | auto's lead in each pair of turns |
|---|---|---|---|
| 64 | 6,063, 6,783, 5,982 | 5,075, 5,589, 4,672 | 19%, 21%, 28% |
| 256 | 5,654, 5,464, 5,419 | 4,819, 4,910, 4,681 | 17%, 11%, 16% |

With the two settings in turn, `auto` served 11% to 28% more in each pair.

proven now loses 10% from 8 to 64 clients (HNSW 5%) and 20% from 8 to 256 (HNSW 30%). Against
HNSW's and VectorChord's first run (their indexes did not change), at 64 clients it serves 5.1
times HNSW's queries a second and 4.7 times VectorChord's; at 256, 6.2 and 5.3 times, with a p99
of 128 ms against 3.0 s and 756 ms.

**Memory.** A proven backend holds 6.7 MB of its own when idle, 0.5 MB more than a backend that
has not searched: 256 connections hold about 130 MB more for it. An HNSW backend holds 0.3 MB
more, a VectorChord backend 18 MB more (about 4.6 GB for 256 connections that have each
searched). proven's index lives in its cache file, mapped by every backend: the backends'
proportional shares of mapped files summed to about 590 MB at 64 and 256 clients, one copy, not
one a backend. At 256 clients the machine's available memory fell to 14.3 GB at its lowest with
proven, to 12.4 GB with HNSW and to 11.0 GB with VectorChord.

**What remains.** The machine has 4 cores, so at 64 and 256 clients most of each latency is time
in the run queue, not search time. A pooler (PgBouncer) in front was not tested. Above 1,024
dimensions each backend still makes its own 16-bit copy (3.8 MB at 1,536, 17 MB at 3,072), and the
same cache contention may cost queries a second there with many clients; not measured. A copy in
the cache file, shared by all backends, would remove both costs but changes the file's format.

## P66. Row-level security: tenant policies on a membership table (2026-12-08)

The objection: "a SaaS isolates its tenants with row-level security, not with a WHERE clause that
each query must remember. Postgres adds the policy to every query of a role that does not own the
table. Does the index still find the tenant's nearest rows, as fast, and never another tenant's?"

**The fault.** A common policy reads the tenants from a membership table:
`tenant_id IN (SELECT tenant_id FROM membership WHERE member = current_user)`, or the same as
`EXISTS (SELECT 1 FROM membership m WHERE m.tenant_id = t.tenant_id AND m.member = current_user)`.
Postgres applies a policy before the query's own quals, and does not turn a policy's subquery
into a join. So the subquery stays a filter above the index scan, and the planner takes it to
keep half the rows. `check.sql` on pg_proven 80bd2ee, a policy that keeps 1 row in 25: exact search
gave the owner's answer, but at `proven.recall = 0.9` the role found 138 of the 420 true rows, and
at 0.99 two of 42 queries returned fewer than 10 rows. The scan prepared for half the rows to
pass, and searched too few lists. When the executor asked for more rows, a later search handed out
only rows past the value the first search closed with, and that value was the closing row's own
bound, which can be far past the rows found (0.87 against 0.61 on the 64-d test rows). The rows
between were lost.

**First fix (pg_proven c1a53de).**
- The scan plans the share of an uncorrelated `col = ANY (SubPlan)` qual as a semi-join would:
  the subquery's estimated rows over the column's distinct values.
- When the executor wants more rows than planned, the scan lowers its share to at most LIMIT over
  the rows handed out, and widens its lists for that share.
- A search's closing value is at most the need-th smallest upper bound of the rows it found
  (`cap_closing`), so a later search still hands out every row past the last row handed out.

`check.sql`: 393 of 420 at 0.9 (404 after a fold), 417 of 420 at 0.99, no query short. With
80bd2ee and c1a53de swapped in turn on one server, two turns each, the `corrfilters.py` filters
(no filter, same topic, far topic, `price < 10`, `price < 1`, and the two pairs) found the same
recall to three places at 0.9 and 0.99, and no query came back short. The medians differed by up
to 40% in both directions between turns of the same build, this machine's drift.

**The benchmark** (`lab/vec/rls.py`). Table `cohere_1m_s` of `skewfilters.py`: Cohere 1M as
`halfvec(768)` with 2,000 tenants of Zipf sizes. Tenants 10 (1.3% of the rows,
13,387), 100 (0.1%, 1,071) and 1000 (86 rows). The same policy in four forms, each for its own
role:

| form | policy |
|---|---|
| setting | `tenant = NULLIF(current_setting('app.tenant', true), '')::int` |
| in | `tenant IN (SELECT m.tenant FROM rls_member m WHERE m.member = current_user)` |
| any | `tenant = ANY (ARRAY(SELECT m.tenant FROM rls_member m WHERE m.member = current_user))` |
| exists | `EXISTS (SELECT 1 FROM rls_member m WHERE m.tenant = cohere_1m_s.tenant AND m.member = current_user)` |

Each query asks for the 10 nearest rows the role can see, scored against the tenant's true 10.
100 queries; one untimed pass, then the median of three timed passes. `foreign` counts rows of
another tenant.

On c1a53de (proven only; the run was stopped after 17 rows), tenant 10:

| form | exact | 0.9 | 0.99 |
|---|---|---|---|
| setting | 2.41 ms | 0.948 in 0.81 ms | 0.998 in 1.65 ms |
| in | 156 ms | 0.998 in 107 ms | 1.000 in 150 ms |
| any | 2.19 ms | 0.948 in 1.02 ms | 0.998 in 1.58 ms |
| exists | 173 ms | 0.571 in 17.5 ms | 0.654 in 25.5 ms |

Tenant 100: setting 0.64 ms exact; in 225 ms exact, 0.952 in 169 ms at 0.9. No foreign row, no
short query. As a filter above the scan, the `in` and `exists` policies leave the index to hand
out every tenant's rows in order until 10 pass: tens of thousands of rows for a tenant of 1.3% or
0.1%. And the semi-join estimate is the average tenant's share (1 in 1,809), 24 times too low for
tenant 10. `exists` refers to the row, so it got no estimate, and the scan planned for half.

**Second fix (pg_proven ea1f302): rewrite the policy.** `x IN (S)` and `x = ANY (ARRAY(S))` give
the same result for every row, nulls included, and the second is an index condition: an
InitPlan computes the array once, and the index takes it as `tenant = ANY ($0)`. A planner hook
(`policy.rs`) rewrites each table's policy quals when a proven index on the table holds the
column as a filter column:
- `col IN (SELECT e FROM ...)`, uncorrelated and with no volatile function, becomes
  `col = ANY (ARRAY(SELECT e FROM ...))`.
- `EXISTS (SELECT ... FROM ... WHERE e = col AND rest)`, a plain subquery whose only reference to
  the row is that one equality, becomes `col = ANY (ARRAY(SELECT e FROM ... WHERE rest))`. EXISTS
  is never null, where the `= ANY` can be, so the rewrite applies only at the top of a policy or
  in a term of its ANDs and ORs, where null and false both reject the row.
- `proven.rewrite_policies` (on by default) turns the rewrite off.

`check.sql` adds an EXISTS policy, a null tenant in the membership table, and each form with the
rewrite off. Rewritten, both forms are index conditions; exact search equals the owner's
sequential scan before and after updates, inserts and a fold; 0.9 finds 393 of 420 (395 after the
fold) and 0.99 finds 420. With the rewrite off, they stay filters, exact search still equals the
scan, and `in` finds 382 of 420 at 0.9.

**On the rewrite** (pg_proven ea1f302, all 84 rows; proven, then HNSW, then VectorChord in one
session, each with only its own index; HNSW and VectorChord at the cheaper settings of
`skewfilters.py`). No engine returned a row of another tenant. Recall, and median ms:

| tenant | form | proven exact | proven 0.9 | proven 0.99 |
|---|---|---|---|---|
| 10 | setting | 2.20 | 0.948, 1.13 | 0.998, 2.22 |
| 10 | in | 1.59 | 0.948, 0.81 | 0.998, 2.12 |
| 10 | any | 2.02 | 0.948, 0.99 | 0.998, 1.56 |
| 10 | exists | 2.26 | 0.948, 0.98 | 0.998, 2.39 |
| 100 | each form | 0.55 to 0.70 | 1.0, 0.59 to 0.67 | 1.0, 0.56 to 0.67 |
| 1000 | each form | 0.38 to 0.50 | 1.0, 0.38 to 0.53 | 1.0, 0.37 to 0.54 |

| tenant | HNSW ef 40, max_scan 20,000 | HNSW ef 200 | VectorChord probes 20, prefilter | VectorChord probes 80 |
|---|---|---|---|---|
| 10 | 0.956, 21.5 to 25.1 | 0.962, 22.1 to 27.5 | 0.633, 4.4 to 5.5 | 0.853, 8.3 to 9.9 |
| 100 | 0.717, 54.6 to 58.3 | 0.725, 55.7 to 63.1 | 0.339, 19.0 to 23.4 (8 short) | 0.617, 31.2 to 39.3 |
| 1000 | 0.149, 67.1 to 86.1 (all short) | 0.157, 77.8 to 89.8 (all short) | 0.079, 22.3 to 25.8 (all short) | 0.206, 89.0 to 108.5 (all short) |

Each HNSW and VectorChord row is the range over the four forms; the recall was the same in each
form. Their scans apply the policy as a filter in every form, so the form does not matter to
them. At their best settings in `skewfilters.py` (HNSW with 1,000,000 tuples, VectorChord at 320
probes, no policy) they found 0.990 in 189 ms and 0.881 in 44.7 ms for tenant 100, and 0.943 in
947 ms and 0.518 in 224 ms for tenant 1000. Under every policy form, proven answers exactly in
0.38 to 2.26 ms, and at 0.9 finds 0.948 or more in 0.38 to 1.13 ms.

**What remains.**
- The rewrite takes only the two forms above, on a column a proven index holds. Any other
  policy (a join through a view, a function that checks one row at a time) stays a filter, and
  the scan plans its share as before: the semi-join estimate for an uncorrelated `IN`, half
  otherwise. A policy that calls a STABLE function returning the tenants
  (`tenant = ANY (my_tenants())`) needs no rewrite: Postgres makes it an index condition (not
  tested here).
- Without `shared_preload_libraries`, the library loads while Postgres plans the first query in a
  backend that uses a proven index, after the hook would have run, so that query is not
  rewritten. Its answer is still right; it is as slow as on c1a53de.
- With a b-tree on the tenant, Postgres could answer the `setting` and `any` forms for a small
  tenant through the b-tree, then a sort (0.44 ms for tenant 1000 in `skewfilters.py`). For the
  `in` and `exists` forms it cannot use the b-tree, since the policy stays a filter; proven's
  rewrite changes that for every index on the table.

**Review (pg_proven e86b671).** A sub-agent read `policy.rs` at ea1f302 and tried to make the
rewrite change a result, show a row of another tenant, or crash the backend. It found no such
case, and three faults, which e86b671 fixes:

1. The hook called the previous planner hook (`pg_stat_statements`, for example) without
   `pg_guard_ffi_boundary`, so an error in that hook crossed our Rust frames. pgrx requires the
   guard. The hook now has it.
2. The rewritten `tenant_id = ANY (ARRAY(SELECT ...))` stays in the plan where no index takes it,
   for example in a count by a sequential scan. There it compared each row with every element:
   for a role in 5,000 tenants, about 2,500 comparisons per row, where the `IN` it replaces did
   one hash lookup. The rewrite now gives the condition the operator's hash function, as
   Postgres does for a constant array. The executor builds the hash table at the first row from
   the subquery's array. An uncorrelated subquery gives the same array for the whole plan, and an
   `ARRAY(...)` is never null, so the table stays correct.
3. A rewritten `EXISTS` applies its other conditions to every membership row, not only to the
   rows of the tenant in question. A condition such as `100 / m.weight > 0` can then fail on a row
   of another tenant and stop the query. The rewrite now takes an `EXISTS` only when its subquery
   reads tables (or joins of tables) and no condition, output column, join condition or table
   policy in it applies a function that is not leakproof to a column (Postgres's
   `contain_leaked_vars`). Stock Postgres 18 has the same behavior: with the rewrite off, it
   planned our test `EXISTS` as a hashed `ANY` subquery and raised the same division by zero.

Also, a change to `proven.rewrite_policies` now clears the backend's saved plans, as `DISCARD
PLANS` does. Before, a prepared generic plan or a PL/pgSQL plan kept the old form.

`check.sql` adds an `EXISTS` policy that divides by a membership column (not rewritten; exact
search equals the owner's sequential scan), counts by a sequential scan under the `IN`, `EXISTS`
and leaky `EXISTS` policies (each equals the owner's count, with a null tenant in the membership
table), and a prepared generic plan that follows the setting off and on. With and without
`shared_preload_libraries`: no query differs from the owner's sequential scan, no check is false,
and only the 10 expected errors occur. The timings above are for ea1f302; e86b671 changes the
plan only for leaky `EXISTS` policies and for filters that no index takes.

## P67. Re-embedding in place: a new model's vectors written over the old (2026-12-08)

The objection: "an IVF index is trained on the vectors it was built from. When we move to a new
embedding model, we rewrite the column in place and keep the index. Does search stay fast and
correct while the migration runs, and after it?"

**The benchmark** (`lab/vec/reembed.py`). The first 200,000 rows of `writes.py`'s Cohere base,
as `halfvec(768)`. The new model is a fixed random rotation of the space: each row's new vector
is its old one rotated, and so is each query. A rotation keeps every distance, so an index built
on the new vectors should do as well as the old index on the old ones; a loss between comes from
an index trained on the old vectors. Real models differ by more than a rotation; this isolates
the stale index. Phases: built (old vectors, old queries); half re-embedded (every other id
given its new vector, 10,000 rows a transaction; new queries; truth is the exact top 10 of the
column as it is); all re-embedded (the other half too, then `VACUUM`); proven only, calibrated;
rebuilt (index dropped and made again). Recall on 500 queries, times on 500 others, one client.
pg_proven e86b671, on the 18.7 cluster `pg-fold`.

Median ms, with recall:

| engine, setting | built | half re-embedded | all re-embedded | rebuilt |
|---|---|---|---|---|
| proven `recall = 0.9` | 0.955 in 0.61 | 1.000 in 356 | 0.916 in 0.53 | 0.916 in 0.46 |
| proven `recall = 0.99` | 0.995 in 0.83 | 1.000 in 393 | 0.995 in 0.63 | 0.995 in 0.62 |
| proven `probes = 8` | 0.647 in 0.71 | 0.893 in 265 | 0.656 in 0.40 | 0.656 in 0.52 |
| VectorChord `probes = 40` | 0.908 in 1.38 | 0.835 in 80.2 | 0.843 in 145 | 0.911 in 0.86 |
| VectorChord `probes = 160` | 0.972 in 2.53 | 0.957 in 116 | 0.963 in 205 | 0.977 in 2.03 |
| HNSW `ef_search = 40` | 0.942 in 1.84 | 0.945 in 1.75 | 0.939 in 2.23 | 0.938 in 1.43 |
| HNSW `ef_search = 160` | 0.988 in 5.21 | 0.987 in 5.03 | 0.985 in 5.04 | 0.990 in 4.12 |

Time to write the new vectors: proven 6.3 s for the first half and 6.2 s for the second;
VectorChord 17.2 and 19.7 s; HNSW 583 and 744 s.

- **proven, half re-embedded: 265 to 393 ms**, about 450 times its built time. The fold files
  each new row under the nearest of the build's lists. The rotated rows are unlike the rows the
  lists were made from, and most of them go to a few lists, which grow to thousands of rows. A
  query like the new rows reads those lists whole: recall is high (1.000 at 0.9) and the time is
  that of a scan of tens of thousands of rows.
- **proven, all re-embedded:** the existing rule that rebuilds an index from which vacuum has
  removed as many rows as the build had fired after the `VACUUM` ("held 400000 rows, 2.0 times
  ... (200000 of them removed by vacuum since)"). The rebuilt index was as fast as the hand
  rebuild. So proven was slow only during the migration, but for all of it.
- **VectorChord** has no automatic rebuild. It stayed slow after the migration: 106 to 205 ms
  until the index was rebuilt by hand, then 0.65 to 2.03 ms.
- **HNSW** takes each new vector as an insert, and its search did not slow. Writing the vectors
  took 94 to 120 times as long as proven's (583 and 744 s against 6.3 and 6.2).

**Fix (pg_proven 347dfe5, kernel a5c93ca): rebuild when the rows a fold adds crowd a few
lists.** The kernel's `Segment::off` and `Fold::off` give the lists' offsets in the row order.
- At build, pg_proven notes `build_crowd`: the mean, over the build's rows, of the length of the
  list each is in (Σn²/Σn over the lists).
- A fold that adds at least 10,000 rows and a thirty-second of the cache's rows notes
  `fold_crowd`: the mean, over the rows it added, of the length of the list each went to, after
  the fold.
- The reindex worker rebuilds the index when `fold_crowd` is `proven.reindex_growth` times
  `build_crowd` or more (4 by default) and the rows added since the build are an eighth of the
  build's or more. When rows grow evenly over the lists, every list grows by the same factor, so
  this fires at about the growth the growth rule fires at. The eighth limits a load sorted by
  topic to one rebuild for each eighth of growth.
- `proven_index_info` gives both figures, and the server log line of the rebuild says the rows
  "went to lists N times as long as the build's".

Test A9 (`once.py`): 40,000 Cohere rows. 10,000 more rows like them went to lists 1.27 times as
long as the build's, and the index stayed. Then 10,000 rows rotated in place went to lists 16.4
times as long; the worker rebuilt the index (new oid, 50,000 built rows), and exact search
equals a sequential scan before, after and for rotated queries.

**`reembed.py` again, proven on pg_proven 347dfe5** (the same table, queries and phases). The
worker rebuilt the index twice during the migration. In the first half, after 30,000 rows had
their new vectors, the rows added since the build had gone to lists 50.6 times as long as the
build's (rebuilt in 13.7 s while the updates went on). In the second half, at 277,296 rows held,
they had gone to lists 12.9 times as long (13.9 s). Median ms, with recall:

| setting | built | half re-embedded | all re-embedded | rebuilt by hand |
|---|---|---|---|---|
| `recall = 0.9` | 0.955 in 0.59 | 0.945 in 2.11 | 0.961 in 1.14 | 0.916 in 0.46 |
| `recall = 0.99` | 0.995 in 1.03 | 0.9998 in 3.42 | 0.996 in 1.18 | 0.995 in 0.69 |
| `probes = 8` | 0.647 in 0.38 | 0.481 in 0.91 | 0.634 in 0.46 | 0.656 in 0.53 |
| `probes = 64` | 0.910 in 0.50 | 0.855 in 1.52 | 0.916 in 0.73 | 0.916 in 0.44 |
| `probes = 128` | 0.955 in 0.76 | 0.945 in 2.05 | 0.961 in 0.68 | 0.959 in 0.58 |

- Half re-embedded: 2.11 to 3.42 ms, against 356 to 393 ms on e86b671. That is still 3 to 4
  times the built index's time. The rows re-embedded after the first rebuild went to the new
  lists that rebuild made, and made them about 3 times as long: below the factor 4 of
  `proven.reindex_growth`, as for an index that has grown 3 times. HNSW took 1.75 to 13.9 ms in
  this phase, VectorChord 62.8 to 116 ms.
- The rule waits until the rows added since the build are an eighth of the build's: 25,000 here.
  Before that, queries like the new rows read long lists, as on e86b671. The eighth keeps a load
  sorted by topic from rebuilding at every fold; the cost is this window.
- All re-embedded: at equal lists, as fast as the hand rebuild (64 lists: 0.916 in 0.73 ms against
  0.44; 128: 0.961 in 0.68 against 0.58). The recall target overshot: `recall = 0.9` searched 128
  lists and found 0.961 in 1.14 ms, as the second rebuild measured its table with rows of which
  only part were re-embedded. `proven_calibrate` on 500 new queries brought it to 0.961 in 0.70
  ms.
- The updates took as long (6.2 and 6.3 s). The machine's CPU during them rose from 8.7 to 37.5
  and from 8.5 to 39.7 s, the two rebuilds' work. The fold wait after the first half rose from 2.0
  to 11.6 s, as it waits for the rebuild too.

**A load sorted by topic (`grow.py ORDER=topic`, pg_proven 347dfe5).** Does the new rule rebuild
an index again and again when rows arrive one topic at a time, as from one source or one customer
at a time? `grow.py` now takes `ORDER=topic`: the rows are grouped by the nearest of 32 k-means
centres (8,699 to 35,722 rows a topic) and loaded topic after topic, 50,000 rows a transaction.
Cohere 800k, `proven.reindex_growth` 4. One client, 300 queries; times are medians.

| load | rebuilds (rows held, rows built, crowding) | load s | fold wait s | 0.95 | 0.99 |
|---|---|---|---|---|---|
| A: 200k built, then 600k by topic | 1 (800k, 200k, 4.2) | 34.9 | 45.5 | 0.968 in 0.66 | 0.997 in 1.02 |
| B: as A, `reindex_growth = 0` | 0 | 33.3 | 4.0 | 0.972 in 0.93 | 0.997 in 1.38 |
| C: as A, by id | 1 (800k, 200k, 4.1) | 31.5 | 47.9 | 0.972 in 0.94 | 0.997 in 1.35 |
| D: empty, then 800k by topic | 3 (41,808, 10,000, 5.1; 306,784, 50,000, 21.8; 800k, 350,000, 5.3) | 52.8 | 68.2 | 0.969 in 0.66 | 0.996 in 1.36 |

The same index after `DROP INDEX` and `CREATE INDEX` took 0.63 to 0.94 ms at 0.95 and 1.02 to
1.31 ms at 0.99 in these four runs: the drift between runs is as large as the differences above.

- When the new rows are like the build's, loading them topic by topic does not crowd the lists
  more than loading them by id: each list gets its whole share of the later rows at once, so the
  lists that a topic's rows go to end at about the growth of the table. A rebuilt once, at 4.0
  times the build's rows, as C did.
- From an empty table, the build at 350,000 rows had seen only the first topics. The rows of the
  later topics went to lists 5.3 times as long as that build's, and the worker rebuilt the index
  at 2.3 times its rows, which the growth rule alone would not have done until 1.4M rows. The
  three rebuilds started with 1.15M rows held in all, 1.4 times the last one's. (Loaded by id on
  an earlier build, the same table was rebuilt twice, at 43k and 363k rows; README.)
- VectorChord in A's order (probes 20 to 160): 0.893 to 0.984 in 1.23 to 7.24 ms, against 0.878
  to 0.984 in 1.44 to 7.14 ms built after the load. Its lists come from a sample of the first
  200k, and the later rows were like them.
- Without the rule, B kept 363 MB of index pages (each added row a record) against 16 MB, and the
  lists 4 times as long. Its times were within the drift of the rebuilt index's.

**A WAL flush past the end of WAL (pg_proven 347dfe5).** `check.sql` with `shared_preload_libraries
= 'pg_proven'` failed once on the crowding build before this fix: `xlog flush request 0/1AEFE018 is
not satisfied --- flushed only to 0/1AEFE000`, in the first query after `ALTER INDEX ... SET
TABLESPACE`. That query takes the old cache over under the new file's name, and before it removes
the old file it flushes WAL to `GetXLogInsertRecPtr()`, the place the next record would start. When
the last record ends a WAL page, that place is after the next page's header, past all the WAL there
is, and `XLogFlush` raises an ERROR. The same flush runs after a rebuild from the table publishes
its cache. The fault is old (it came with the cache takeover) and depends on where WAL ends, about
one takeover in 1,000 (records end on 8-byte steps, on 8,192-byte pages). The fix flushes to
`GetXLogInsertEndRecPtr()`, the end of the WAL written. Test X8 pads WAL to the end of a page with
logical messages (`pg_logical_emit_message`), then takes the cache over: on the old build, 5 of 5
attempts failed with that ERROR; on the fix, 0 of 5, answers equal a sequential scan's, and one
cache file is left. `check.sql` passes with and without preload, and once.py passes all 82 tests (W2
failed once for want of disk while 3.3 GB of old check clusters were on it, and passed alone once
they were removed).

## P68. A calibration tested on 1,000 splits, a margin for skewed samples, and one kept through rebuilds (2026-12-08)

The objection: "a recall target calibrated on one sample held on one held-out set. How often does
it miss on another? And the background rebuild throws the calibration away, so the target is a
guess again after every rebuild."

**How often a calibrated table misses (`lab/vec/calsplits.py`).** drift.py's three phases on Cohere
800k (side A only; side B loaded into side A's index; rebuilt on both sides), with its 1,000
queries as one pool. For each query, the script measures the share of its true 10 nearest found at
each list count of the build's table, searched as `proven_calibrate` and `proven.recall` search.
The rest is arithmetic, done as pg_proven does it: for each of 1,000 random splits, the sample
gives the table `proven_calibrate` stores, `proven.recall` picks the first count that reaches the
target, and the held-out queries give the mean share found at that count. A miss is a held-out
mean below the target. The margin is meant to make a miss rare (about 2.5% of samples). Even a
bound exactly on the target misses at some rate by sampling alone, since the held-out set is a
sample too: 0.029, 0.037 and 0.079 for samples of 100, 200 and 500 of the 1,000. A check runs
`proven_calibrate` itself on one split and sweeps `proven.recall`: the stored table matched the
arithmetic to 3.5e-08, and the counts found matched at all three targets, in the first run and
the third. (The second ran on a cluster whose extension still had the function body of 347dfe5,
and differed by up to 6.6e-04: the skew term.)

Phase 2 studies an index that keeps its side-A lists, so `proven.reindex_growth` is 0 for it:
since pg_proven 347dfe5 the default rebuilds the index twice while side B loads.

Miss rates with the margin of pg_proven 347dfe5 (mean less two standard errors, or the Wilson
bound if lower), at targets 0.9 / 0.95 / 0.99:

| Sample | Side A only | Side B loaded | Rebuilt |
|---|---|---|---|
| 100 | 0.000 / 0.000 / 0.001 | **0.043** / 0.004 / 0.012 | **0.032** / 0.005 / 0.000 |
| 200 | 0.000 / 0.000 / 0.004 | 0.013 / 0.001 / 0.009 | 0.022 / 0.001 / 0.000 |
| 500 | 0.000 / 0.000 / 0.001 | 0.003 / 0.000 / 0.000 | 0.001 / 0.000 / 0.000 |

At 100 queries the bound missed 0.9 more often than a bound on the target would (0.043 and 0.032
against 0.029). The reason is skew: at the count that just reaches 0.9, most queries find 9 or 10
of 10 and a few find far fewer. A sample of 100 that holds few of those few has both a high mean
and a small standard error, so its bound sits too high; two standard errors assume a symmetric
spread.
The plain mean, the first version, missed 0.9 in 37% to 51% of splits once side B was in the
index (both runs). After the rebuild the build's table missed 0.9 in 57% to 79% of them and 0.99
in 99.5% to 100%.

**The fix (pg_proven 71b3ea6).** The margin grows with the skew of the sample to the low side, as
a Cornish-Fisher correction does: `2 + 1.5 max(0, -g) / sqrt(n)` standard errors, where `g` is the
sample's skewness. For a symmetric sample this is two standard errors as before. With fewer than
100 queries `proven_calibrate` raises a NOTICE that the margin can fall short of 97.5% confidence.
The second run (each run builds its indexes again):

| Sample | Side A only | Side B loaded | Rebuilt |
|---|---|---|---|
| 50 | 0.000 / 0.000 / 0.004 | 0.028 / 0.017 / 0.011 | 0.037 / 0.017 / 0.003 |
| 100 | 0.000 / 0.000 / 0.008 | 0.015 / 0.003 / 0.003 | 0.021 / 0.002 / 0.002 |
| 200 | 0.000 / 0.000 / 0.004 | 0.013 / 0.003 / 0.008 | 0.007 / 0.002 / 0.000 |
| 500 | 0.000 / 0.000 / 0.000 | 0.001 / 0.000 / 0.001 | 0.001 / 0.000 / 0.000 |

A third run, on the cluster with the extension made again, gave the same rates at every point.
From 100 queries up, every rate is at or below 2.5% and below the rate of a bound on the target.
At 50 queries, 0.9 missed in 3.7% of splits after the rebuild: that is what the NOTICE is for.
The median count chosen was the same in both runs at every point but one: after the rebuild, 100
queries at 0.95 chose 512 lists against 256 (median found 0.9851 against 0.9678).

A sample from one part of the space does not hold for another. A table from side A's queries,
applied to side B's, found 0.9014, 0.9562 and 0.9828 at 0.9, 0.95 and 0.99: the last target
missed. A table of 500 queries measured before the side-B load, kept through it,
never missed, but it searched 1,024 lists (the median) at every target, where a new sample chose
128 to 1,024.

**Keeping the calibration through rebuilds (pg_proven 1dc1296).** A rebuild, by hand or by the
worker, makes new lists, and the stored table no longer describes them, so REINDEX clears it. In
drift.py on 347dfe5, the side-B load set off two background rebuilds, and the build's table then
missed 0.9 and 0.99 (0.8952 and 0.9846) until `proven_calibrate` ran again. Now an index can name
its sample:

    ALTER INDEX items_ix SET (calibrate_with = 'SELECT q FROM public.samples ORDER BY id', calibrate_k = 10);
    SELECT * FROM proven_recalibrate('items_ix');

`proven_recalibrate` runs the query and calls `proven_calibrate` on its vectors. Only the table's
owner may call it, since it runs SQL stored on the index as its caller. The options are
reloptions, so REINDEX CONCURRENTLY and pg_dump keep them. After the worker rebuilds an index that
has `calibrate_with`, it connects as the table's owner and measures the table again, after it has
released its locks. Tests: `check.sql` (refused without the option, for a non-owner superuser and
for the maintainer role; equal to `proven_calibrate` on the same rows; cleared by REINDEX and
measured again; `calibrate_k`; kept by REINDEX CONCURRENTLY), once.py A10 (a worker rebuild after
10,000 rows are re-embedded: the new index measured again on 200 queries in 1.4 s, as the owner,
with no warning), and the upgrade from 0.2.0 (catalog equal to a fresh 0.3.0, 87 objects).

**End to end (drift.py, pg_proven 1dc1296, `CALIBRATE_WITH=1`).** Before the side-B load,
drift.py puts its 500 timing queries in a table and sets `calibrate_with = 'SELECT q FROM
drift_cal ORDER BY i'` on the index. The load then ran as in the 347dfe5 run: the worker rebuilt
the index at 593,235 rows (in 36.4 s) and at 800,000 (35.3 s), and after each rebuild it measured
the table again on the 500 queries (17.6 and 16.2 s). The inserts took 24.5 s, and the folds,
rebuilds and measures 96.6 s more (131 CPU seconds in all). The sweep after the load read the
worker's table, with no step by hand:

| `proven.recall` | Build's table (347dfe5 run) | Worker's table (1dc1296) | Side A / side B |
|---|---|---|---|
| 0.9 | 0.8952 | 0.9388, 0.62 ms | 0.9104 / 0.9696 |
| 0.95 | 0.9652 | 0.9652, 0.60 ms | 0.9481 / 0.9838 |
| 0.99 | 0.9846 | 0.9946, 1.00 ms | 0.9919 / 0.9975 |

(median ms for side A's queries.) drift.py then calibrated by hand on the same 500 queries: the
table it stored equalled the worker's at every count (largest difference 0). The recall table is
a function of the index and the sample, so this is the check that the worker measured the index
it left, with the sample it was given. Side A's queries alone missed 0.95 (0.9481), as in P58:
calibration holds the target for the mix of queries in the sample. Phases 1 and 3 matched the
347dfe5 run to the last digit of recall.

What is left: from a rebuild until its measure ends (about 17 s here), `proven.recall` reads the
build's table. A `REINDEX` by hand, or a restore that builds the index, needs a call to
`proven_recalibrate`. The sample is the user's to keep current.

**A review of `calibrate_with`, and the fixes (pg_proven 56e6926).** A sub-agent reviewed 1dc1296
before the PR update. It found these faults:

- The query ran with the `search_path` `"$user", public`. Postgres puts the session's `pg_temp`
  before that path for tables, so a temporary table could take the place of the sample table.
  The owner check compared `current_user` only, so a role that may not act as the owner could
  call `proven_recalibrate` from the owner's SECURITY DEFINER function, with its own temporary
  tables in place.
- The worker ran the query in an ordinary transaction. The query could write tables or change
  the session, and nothing limited its time.
- The worker held its rebuild slot while it measured, so no other index could be rebuilt then.
- The option took any text. A second statement, or a closing parenthesis, changed the SQL that
  `proven_recalibrate` builds around the query, and a trailing `--` comment hid the rest of it.
- A REINDEX that stopped after it swapped the new index in left that index unmeasured. The
  worker found the index again by its schema's name, not by the schema's OID and the table. Some
  skips logged nothing.

The fixes follow how Postgres runs index expressions in maintenance:

- `proven_recalibrate` sets the `search_path` to `pg_catalog, pg_temp`, so the query must name
  its tables with their schemas. It refuses a session whose user may not `SET ROLE` to the owner.
  It reads at most 10,000 rows.
- The option must parse as one `SELECT`, with no semicolon and no `INTO`. A newline ends the
  query before the closing parenthesis, so a trailing comment does no harm.
- The worker frees its slot, then measures in a read-only transaction and a security-restricted
  operation. `proven.recalibrate_timeout` (30 minutes by default) stops it.
- The worker looks the index up by name in the schema's OID, checks that it is still a valid
  proven index of the same table, and logs each skip with its reason. A REINDEX that stopped
  after its swap also gets the measure.
- The worker reads the stored count in a second statement, after the measure.

Tests on 56e6926: `check.sql` passes with and without the preload library (189 counts of
queries that differ from a sequential scan, all 0; the 10 errors the script announces). New
checks: an unqualified table name is not found; a second statement, a trailing semicolon, a
`DELETE ... RETURNING`, a `SELECT ... INTO` and an unbalanced parenthesis are refused at `ALTER
INDEX` and `CREATE INDEX`; 12,000 rows are refused; a trailing comment works; the owner's SECURITY
DEFINER function, called by another role, is refused. once.py A1 to A11 pass. A10 now measures
200 queries in 1.1 s. The new A11 gives three indexes queries that the worker must not run to
the end. The measurement stopped for each: an INSERT ("cannot execute INSERT in a read-only
transaction"), a change of role ("cannot set parameter "role" within security-restricted
operation"), and a 10 s sleep stopped at the 6 s timeout. No row was inserted. Each index kept the
build's table, and the log gave a warning. A second index was rebuilt while the first slept. The
0.2.0 to 0.3.0 update still gives the catalog of a fresh 0.3.0 (87 objects).

drift.py's run above used 1dc1296, with an unqualified table name. drift.py now names
`public.drift_cal`. The fix changes the context that the query runs in, not what is measured,
so the run was not repeated.

## P69. An hour of writes with a hot standby (2026-12-09)

The objection: short tests miss what goes wrong after hours of folds, vacuums, rebuilds and
replay. A cache can drift from the table, a standby can fall behind or answer wrongly, files can
pile up, and memory can grow. `lab/vec/soak.py` (written in an earlier round) tests this. It had
never run to its end: three faults stopped it before its first check (b1d699b). Its setup
connection registered the vector type before `CREATE EXTENSION`; the servers' user could not make
the standby's directory; and `pg_lsn - pg_lsn` is numeric, which has no `>>`. A 90 s run on
50,000 rows passed after the fixes.

**The run (pg_proven 56e6926, 200,000 rows of Cohere 1M, one hour).** A primary and a streaming
standby on this machine, each with 1 GB of shared buffers, pg_proven preloaded, `proven.preload`
on, `proven.replaced_cache_keep = 0`, autovacuum on with a 10 s naptime, `wal_keep_size` 512 MB
and `max_wal_size` 1 GB. Two writers changed about 310 rows a second (insert 50, delete 50 at
random, re-embed 25, a transaction at a time). One reader on each node searched at
`proven.recall` 0.95 with no pause. A checker ran every minute.

| | Primary | Standby |
|---|---|---|
| Checks of 10 exact queries against a sequential scan | 58, 0 differ | 58, 0 differ |
| Final check | 0 of 100 differ | 0 of 100 differ |
| Rows at the end | 384,820 | 384,820 |
| Queries by the reader | 3,592,368 | 3,484,594 |
| Median query time, first and last minute | 0.63, 1.10 ms | 0.63, 1.09 ms |
| p99, first and last minute | 1.62, 3.56 ms | 1.74, 3.11 ms |
| Recall at 0.95: 10-query checks (mean, lowest); final 100 | 0.963, 0.92; 0.983 | 0.956, 0.89; 0.975 |
| Largest backend memory, first, highest, last | 16, 38, 38 MB | 16, 55, 20 MB |
| Cache files at each check | 1 | 1 |
| ERRORs in the server log; client errors | 0; 0 | 0; 0 |

The standby's replay lag was 0 at every check. Autovacuum vacuumed the table 7 times. At 1,937 s
the worker rebuilt the index: it held 495,389 rows counted since the build, 218,196 of them
removed by vacuum, more than the build's 200,000. REINDEX CONCURRENTLY took 20.8 s, and the
index's pages went from 150 MB to 10 MB. No check before or after it found a difference, and the
standby served the new index without a restart. No invalid index was left.

What it does not show: days of writes, a crash during the run, or a failover (once.py and the
multi-machine tests cover those). The query time grew with the table (1.9 times the rows; the
index's pages grew to 150 MB before the rebuild). The primary's largest backend grew to 38 MB and
held there for the last 16 minutes; a longer run would show whether that is a ceiling.

## P70. Red-team round 6: assertions on, an amcheck for proven, and the objections a buyer can still raise (2026-12-09)

A sub-agent read the REPORT, the README, the code and the journal as a competitor's engineer
would, and listed the 15 strongest reasons left not to migrate, most damaging first, with ten
quotes in the REPORT that claim more than the evidence shows. It ran nothing. This round acts on
what one machine can test.

**What we cannot close here.** Managed services (RDS, Cloud SQL, Azure) do not ship pg_proven,
and it needs a superuser, `shared_preload_libraries` for some features, background workers and
files under the data directory. pg_proven is days old, most of its recent commits are on a draft
branch, and no production user runs it. Every review so far, security included, was by our own
sub-agents. The REPORT says all of this; this round adds nothing to change it. (Corrected in
P73: the REPORT did not say this until then.)

**The overclaims (open-search-bench ba79ca9).** Each quote now carries its condition:
- 64 and 256 connections: proven's rates there came from a run on its fixed build, not in turn
  with HNSW's and VectorChord's (whose indexes did not change). In turn with them, on the build
  before, proven served 4,621 queries a second at 64. VectorChord's setting found 0.932, not 0.97.
- x86, 7.1 to 8.4 times HNSW at 0.998: a ratio across sessions on a host that drifts by up to
  about 20%.
- 3,072 d: 200,000 rows of OpenAI 500k lifted with noise, not a real 3,072-d set.
- Scale-out: the four shards ran on one 4-core machine, so 3.3 times HNSW is throughput on one
  machine. The tests across simulated machines used Cohere 100k; 10M across machines is untested.
- Row-level security: for the smallest tenant (86 rows), a b-tree on the tenant column, then a
  sort, answers in 0.44 ms against proven's 0.38. For small tenants the competition is a b-tree.
- 10M: VectorChord was measured earlier the same day, with 10,000 lists, and not rebuilt; shards
  of 250k rows are a design, since we sharded at most 1M rows in all.
- Memory: the median lead holds with the default sketches (1.4 to 3.0 times PRISM's), but the p95
  needs `sketch_dims = 384`, a build option; one client, 300 queries a setting.
- Drift: HNSW's load time ran while other work used a core.

**User-named lists and the automatic rebuild (item 3).** The rebuild worker passed over every
index whose `lists` the user named. The 10M results use `lists = 12649`, so at that setting no
rebuild ran for removed rows or crowded lists either: the pages would grow 632 bytes for each
inserted row until a REINDEX by hand, and re-embedded rows would crowd a few lists, as in P67
before its fix. pg_proven 7e183f1 keeps only the growth rule off for such an index (a rebuild keeps
the user's number of lists, so growth alone gives it nothing). The rule for removed rows applies,
and so does the rule for crowded lists, measured past what the index's growth explains (a review
sub-agent found that list lengths grow with the rows, so the plain rule would rebuild a named
index at each doubling for nothing). The rebuild keeps `lists`. once.py A3 checks both halves:
growth from 20,000 to 50,000 rows starts no rebuild of the named index, and after 25,000 of its
rows are deleted and vacuumed, the worker rebuilds it, `lists=50` kept, and 0 of 20 exact queries
differ. A9 (re-embedded rows) still passes: 16.4 times crowded, rebuilt; 1.27 times, not.

**Assertions on (items 2 and 12).** Postgres 18.7 built with `--enable-cassert --enable-debug`
(`/root/vecbench/pg-cassert`), pgvector and pg_proven built against it. `check.sql` with and
without the library preloaded: no assertion failure, all counts of queries that differ from a
sequential scan are 0, and the 20 errors are the 20 the script expects (the same list as on the
release build). once.py, all 57 tests, on the same build: 87 of 88 checks passed in the first run.
The one that failed is F4's check that today's layout (`codes_in_pages`) makes VACUUM wait for the
copy of the cache from the pages: VACUUM completed in 0.5 s. The test started the query's thread,
slept 0.1 s, then ran VACUUM; with assertions on, a new backend starts slower, and the query did
not yet hold the fold lock. F4 alone passed. pg_proven 0c826cf makes F4 wait until the query holds
that lock (in pg_locks), and F4 passes on both builds: VACUUM times out on the lock in 0.2 s. No
check failed for a crash. The nodes' logs were removed with the nodes, so we did not search them
for assertion failures; a failed assertion ends its process, the postmaster then ends every
backend, and a test with a connection open would have failed.

**An amcheck for proven (item 7).** `proven_verify(index, queries => 100, k => 10)` checks an index
without changing it. 'cache file' reads, from disk, the whole cache file the metapage names, and
checks its trailer and checksum. A server reads each file whole once, when a backend first maps
it, and then trusts it; so bytes that change under the file system later (bad media or memory)
were found by nothing before. 'exact answers' uses rows of the table as queries; through this
backend's own map, the index's exact top k must have the same distances as a sequential scan's,
in one statement and so in one snapshot. A row is its own nearest, so a damaged code of a row
fails the query made of its vector.

A review sub-agent read the first version and found seven faults; all are fixed:
- Security: the queries compute the index's expression and predicate, which can call functions
  of the table's owner, as the caller. A table owner could so take a superuser's rights when the
  superuser verified the index. Now only the owner may run the answers check on an index whose
  first key is an expression or that has a predicate. `proven_calibrate` had the same hole (it
  let a superuser or a member of the owner's role through) and has the same rule now.
- The cache check went through the backend's map, so in a new backend the open path found the
  damage, removed the file and made a new one, and the check then reported "no cache" or a sound
  new file. It now reads the file from disk and changes nothing.
- A cast to `bit` without a length cut bit queries to one bit; zero vectors under cosine and NULLs
  counted as differences; "not checked" came back as false; an error in a search lost the cache
  row; a damaged cache was searched. All fixed, with tests in check.sql for each (an expression
  and partial index as owner and not, NULLs and zero vectors with every row as a query, k = 1000
  past the rows, bit vectors under Hamming distance).

once.py V1 damages 1 MiB in the middle of a 13 MB cache file through a second mapping and puts its
modification time back. proven_verify finds it in the backend that has the file mapped and in a
new one, and leaves the file. A new backend that searches finds the damage when it maps the file,
removes it and makes the cache again; 0 of 40 queries differ. But the backend that mapped the file
before keeps its map until the next fold: there, 41 to 43 of 100 exact queries were wrong, and
proven_verify's answers check said so, until REINDEX INDEX CONCURRENTLY. Postgres's page checksums
do not cover the cache file, so the README now says to run proven_verify on a schedule, as one
runs amcheck.

**SERIALIZABLE (item 5; lab/vec/serial.py).** proven sets `ampredlocks` off, as pgvector's HNSW
does, so under SERIALIZABLE Postgres locks the whole index for each scan, and an insert conflicts
with every search beside it. The test: 100,000 rows of Cohere 1M, 8 clients for 60 s, each
transaction the 10 nearest rows to a new vector, then an INSERT of it, then COMMIT ("is there a near
duplicate? if not, add it"). A transaction that fails with SQLSTATE 40001 is counted, not retried.

| index | level | commits/s | 40001 share of attempts | p50 ms | p99 ms |
|---|---|---|---|---|---|
| proven (recall 0.95) | SERIALIZABLE | 221 | 0.693 | 8.89 | 18.35 |
| HNSW (ef_search 40) | SERIALIZABLE | 260 | 0.689 | 6.90 | 19.51 |
| none (sequential scan) | SERIALIZABLE | 12 | 0.857 | 87.06 | 118.93 |
| proven | READ COMMITTED | 783 | 0 | 9.58 | 21.84 |
| HNSW | READ COMMITTED | 661 | 0 | 11.23 | 26.98 |
| none | READ COMMITTED | 83 | 0 | 96.23 | 143.71 |

SERIALIZABLE works with proven: no other errors, and the same share of serialization failures as
HNSW (0.693 against 0.689). It costs what it costs HNSW: about 7 of 10 such transactions fail at 8
clients, and a client must retry them. proven commits 15% fewer than HNSW there, and 18% more at
READ COMMITTED. Predicate locks on the lists a scan reads would cut the failures for both; they
are not done (a list's bounds would have to cover the rows not yet folded).

**Incremental backup (item 6; once.py B4).** Postgres 17's `pg_basebackup --incremental` copies
only changed blocks of relation files. proven's cache files are not relation files, so it copies
each one whole. B4: a full backup of 20,000 rows; then 600 rows inserted in two folds, 1,000 rows
deleted and vacuumed; then an incremental backup on the full one's manifest, and
`pg_combinebackup`. The restored node holds the primary's 19,600 rows, the index at the
primary's fold (3 of 3), the cache as backed up, and 0 of 40 exact queries differ. The cost: the
full backup was 85 MB and the incremental 77 MB, of which 26 MB are the two cache files it holds
(13 and 12.5 MB). An index's cache is copied whole into each incremental backup after a fold.

**Generic plans (item 4; corrfilters.py --generic).** A prepared statement gets a generic plan
after five runs if that plan costs no more than the custom ones, and a PL/pgSQL function's queries
do the same. A generic plan has `$1` where a qual has its value, so the planner guesses the share
`price < $1` keeps: one row in 3. proven sizes its first search by that share. The test: Cohere 1M
in 100 topics, 100 queries, statements prepared on the server as drivers prepare them.

Before the fix, with the plan forced generic, at proven.recall 0.9 / 0.95 / 0.99:

| filter | generic | custom |
|---|---|---|
| price < 1 (1 row in 100) | 0.569 / 0.615 / 0.655 | 0.944 / 0.979 / 0.998 |
| price < 10 (1 row in 10) | 0.783 / 0.815 / 0.839 | 0.942 / 0.979 / 0.995 |
| same topic and price < 10 | 0.847 / 0.846 / 0.860 | 0.999 / 1.000 / 1.000 |

The scan did not know how few rows the qual kept. Each time the executor asked for more rows, it
searched more lists, and rows nearer than those it had handed out could not be handed out in
order any more. Exact mode stayed exact.

The fix (pg_proven 239a97b) has two parts. First, a path whose executor quals hold a `$n` is
priced as if they kept one row, so its LIMIT reads all the rows the scan can hand out. The generic
plan then costs more than the custom plans, and in auto mode (the default) the plan cache keeps
making custom plans. Second, when the executor starts a scan whose quals hold a `$n` (a plan
forced generic), every search of that scan reads every list. Each row it leaves out is then left
out with proof, so a later search for four times as many rows hands out every nearer row. The
answers are exact, at the cost of exact search. The first version of the fix sized that search
for one kept row in the whole index: exact, but 350 to 400 ms. Starting from the planner's guess
instead cut that to the numbers below.

| filter | auto (prepared, default) | forced generic | custom |
|---|---|---|---|
| price < 10 | 0.942 / 0.979 / 0.995, 1.9 / 2.3 / 3.1 ms | 1.0, 45 / 51 / 47 ms | 0.942 / 0.979 / 0.995, 2.2 / 2.7 / 3.4 ms |
| price < 1 | 0.944 / 0.979 / 0.998, 9.4 / 9.8 / 11.2 ms | 1.0, 121 / 122 / 111 ms | same recall, 12.3 / 13.5 / 14.6 ms |
| same topic and price < 10 | 0.999 / 1.0 / 1.0, 2.0 / 2.4 / 2.5 ms | 1.0, 17 / 17 / 15 ms | same recall, 2.4 / 2.7 / 2.9 ms |
| far topic and price < 10 | 0.969 / 0.971 / 0.987, 2.5 / 2.5 / 2.6 ms | 1.0, 15 / 14 / 14 ms | same recall, 2.8 / 3.0 / 2.6 ms |

Medians; all runs in one hour on the same build. In auto mode the recall is the custom plans'
recall to the third decimal place. With the plan forced generic, recall is 1.0 at 5 to 20 times
the custom plans' time. For the topic filters, the forced generic plan does not use the ordered
scan: priced as reading all rows, it costs more than a bitmap scan of the index for the topic,
then a sort, which is also exact. check.sql checks that 8 runs of a prepared statement still get
custom plans, and that a plan forced generic through the index finds the exact 10 rows of 20
queries.

**Page tables at many connections (item 8; conns.py now reads VmPTE).** Each backend maps proven's
cache file, and the kernel keeps a page-table entry for each 4 KiB page a process touches.
smaps_rollup does not count these, so P65 did not either. conns.py now reads VmPTE from
/proc/<pid>/status. Same setup as P65: `cohere_1m_s` (halfvec, all three indexes), pgbench, 30 s
for each count, proven.recall 0.95, HNSW ef_search 80, VectorChord probes 40.

| engine (recall) | clients | q/s | p99 ms | page tables, largest backend | page tables, all backends |
|---|---|---|---|---|---|
| proven (0.971) | 8 | 7,676 | 2.1 | 1.6 MB | 13 MB |
| | 64 | 7,474 | 22.4 | 1.6 MB | 104 MB |
| | 256 | 6,577 | 118.9 | 1.6 MB | 415 MB |
| HNSW (0.968) | 8 | 2,085 | 8.4 | 4.3 MB | 35 MB |
| | 64 | 1,971 | 107.4 | 4.3 MB | 277 MB |
| | 256 | 1,602 | 589.6 | 4.3 MB | 447 MB |
| VectorChord (0.932) | 8 | 2,523 | 6.4 | 4.0 MB | 32 MB |
| | 64 | 2,209 | 80.5 | 4.0 MB | 257 MB |
| | 256 | 1,733 | 526.1 | 4.0 MB | 626 MB |

A backend's page tables cover what it touches of shared_buffers as well as of mapped files.
HNSW's and VectorChord's backends read their 1.9 and 1.8 GB indexes through shared_buffers;
proven's read a 0.6 GB cache file. So proven's page tables are the smallest per backend, and at
256 connections all three cost 0.4 to 0.6 GB. Huge pages for shared_buffers (not set here) would
shrink HNSW's and VectorChord's; proven's file mapping uses 4 KiB pages here. proven served 3.7 to
4.1 times HNSW's queries a second at each count, at higher recall, with no failed queries.

**The kernel against Faiss in one process (item 9).** The REPORT's only in-process comparison set
the kernel's best of seven passes on the M4 against Faiss HNSW from round 1, one pass, another
day. Here both ran on this x86 machine within 30 minutes, one thread, Cohere 1M, 200 queries, each
query's best of seven passes: `provenlab` at the kernel pg_proven uses (a5c93ca; lab binary at proven
f7f9786, which adds `--half-basis`, off at 768 d as in pg_proven), and Faiss
`IndexHNSWFlat(M = 32, efConstruction = 200)`, built in 435 s on 4 threads
(`baselines.py --passes 7`).

| lists read | recall | proven, tail 1 | proven, tail 0.5 (pg_proven's default) |
|---|---|---|---|
| 64 | 0.9050 | | 0.245 |
| 128 | 0.9455 | 0.541 | 0.265 |
| 256 | 0.9715 | 0.892 | 0.299 |
| 512 | 0.9900 | 1.502 | 0.370 |
| 1,024 | 0.9980 | 2.622 | 0.512 |
| 2,048 | 0.9995 | 4.013 | 0.694 |
| every list | 1 | 21.4 | |

| Faiss HNSW efSearch | recall | ms |
|---|---|---|
| 16 | 0.8725 | 0.244 |
| 32 | 0.9450 | 0.395 |
| 64 | 0.9765 | 0.565 |
| 128 | 0.9930 | 1.023 |
| 256 | 0.9970 | 2.100 |
| 512 | 0.9980 | 3.815 |

Medians in ms. At tail 1 (each list read to the end of its proof), the kernel is slower than Faiss
HNSW below 0.998: 0.541 against 0.395 ms at 0.945, and about 1.5 against 0.95 ms at 0.99. It is
faster from 0.998 (2.6 against 3.8 ms), and Faiss's HNSW does not reach 0.9995. At tail 0.5, which
pg_proven searches with, the kernel found the same recall at each list count on these queries, and
is faster than Faiss at every recall: 1.5 times at 0.945, about 2.5 times at 0.99, 7.4 times at
0.998. The REPORT's round-2 line ("2 to 3 times faster across the range") came from the M4 and an
unequal rule; on x86 by one rule, the kernel's lead depends on the tail, and at the setting
pg_proven ships it holds at every recall measured.

## P71. A damaged cache file: found by one backend, dropped by all; and a check on a schedule (2026-12-09)

P70 left a gap that HNSW in Postgres does not have. A backend reads a cache file whole once, when
it first maps it, and then trusts its map; a new backend maps a file this server noted sound
without reading it. So bytes that change under the file system later (bad media, a fault below it,
a write to the device) were searched until the next fold. In once.py V1, after 1 MiB of a 13 MB
file was damaged, 41 to 43 of 100 exact queries were wrong in a backend that had mapped the file,
until a REINDEX. Postgres, with data checksums on, checks a page each time it reads it into
shared_buffers.

**One backend's find reaches all (pg_proven 1508b4b).** A backend that finds a file damaged, by
proven_verify's read of it whole or by its own read when it maps it, now forgets this server's
note of the file and adds one to a count in shared memory (a segment of the DSM registry, so
`shared_preload_libraries` is not needed). Every backend reads that count, one atomic read, before
it uses a map it holds, and drops all its maps and deltas when it changed. Its next search maps
each file again: a file the server noted sound without reading it, and the damaged one whole,
which finds the damage, removes the file and has the cache made again from the table, as after a
lost cache file (searches read the table meanwhile). proven_verify still makes and removes no
file.

once.py V1 now checks both ways in. Round 1: proven_verify finds the damage; the backend that had
the file mapped then finds 0 of 100 exact queries differ (before: 41 to 43). Round 2: the new file
is damaged the same way, and only a new backend's search finds it; the first backend's next check
finds 0 of 100 differ again. V1 passes on the release build and on the build with assertions.
check.sql passes on both with the library preloaded and on the release build without (exit 0, the
20 expected errors); its damage cases drop maps 9 times, with no crash. The update from 0.2.0
gives the catalog of a fresh install (89 objects). The full once.py passes on the release build: 57
tests, 88 of 88 checks.

**A check on a schedule (pg_proven 2dd95bb).** Damage is still found only by a read of the file
whole. With `proven.preload` on, each database's check now reads every cache file whole once each
`proven.verify_interval` (a day by default; 0 never), as proven_verify does, and counts a file that
fails as damaged; the check's own map of it then removes it and starts its rebuild. Not at startup:
a restart forgets which files the server found sound, so the first map of each reads it whole
anyway.

once.py V2 sets the interval to 2 s and runs no query after the damage. The first version found
the damaged file in 2 s and removed it, but no rebuild started for 180 s: the check asks
`cache_ready`, which trusted the node's note that it had the cache. A scan that finds no cache
forgets that note and asks for the rebuild; the check now does the same (`rebuild::lost`). Then:
found 2.0 s after the damage, made again 1 s later, and the backend that had the file mapped
dropped its maps and found 0 of 40 exact queries differ. Set to 0 and reloaded, no check ran for
8 s. V1, V2 and the preload tests S1, S2 and X2 pass on both builds.

What is left: between the damage and the next read of the whole file, searches can return wrong
rows. Postgres checks a heap or HNSW page each time it reads it from disk into shared_buffers; a
cache page that the system evicts and reads again from damaged media is not checked until the next
read of the whole file. The interval bounds that window, at the cost of reading each file whole
once an interval (1 to 2 s for 7.1 GB in memory, and the disk reads of the pages that are not).

## P72. SERIALIZABLE with locks per list, and rows a search cannot see (2026-12-09)

REPORT's objection row "It fails under SERIALIZABLE" stood on P70: proven, as pgvector's HNSW, took
no predicate locks of its own (`ampredlocks` false), so Postgres locked the whole index for each
scan, and each insert conflicted with each serializable search beside it. In `lab/vec/serial.py`
(100,000 Cohere rows, 8 clients for 60 s, each transaction the 10 nearest rows to a new vector,
an INSERT of it and COMMIT, a failure not retried), 69% of proven's transactions failed with
SQLSTATE 40001, and 69% of HNSW's.

**Locks per list (pg_proven 5a5da97).** proven now takes its own locks (`src/serial.rs`):

- A search of some lists, with an ORDER BY and no filter the index holds, locks the lists its
  answer depends on (`Scratch::lists_used` in the kernel: those it read, and those it passed over
  because they held no row) as "pages" of the index, and one target more, `ELSEWHERE`, for rows
  farther from the mean than the built rows (`Model::bmax`).
- An insert checks the lock of its row's list, and `ELSEWHERE` when the row is farther out.
- Postgres turns a transaction's page locks on one relation into a lock of the whole relation
  past `max_pred_locks_per_relation` (by default half of `max_pred_locks_per_transaction`, less 1:
  31). Above 1,024 lists the lists form about sqrt(lists) groups of consecutive list numbers
  (corrected in P78: "lists near each other" said more than the code does). A search whose lists would pass the limit locks their groups instead, if fewer, and an
  insert checks both its list and its group.
- A search learns which lists it reads only as it reads them, so it locks them after; it read the
  delta (rows filed since the last fold) before. A row filed in between was checked before the
  lock was there, so the scan takes each row filed since its read, in what it locked, as a row it
  read and could not see (a conflict out with the row's inserting transaction, mapped to its top
  transaction).
- Every other scan locks the whole index, as Postgres would: an exact search, one under a filter
  the index holds, one with no ORDER BY, and one on a node with no cache.

Tests (`tests/once.py`, 20,000 Cohere rows):

| test | what | result |
|---|---|---|
| Z1 | 256 lists, a search of 8 | 9 page locks, no relation lock; writers far apart both commit (they share only `ELSEWHERE`); write skew: one fails; exact searches lock the index, and far-apart writers then fail one; after, 0 of 20 exact queries differ |
| Z2 | a search paused between its read and its locks (test hook); 20 rows filed meanwhile into its lists | T1 fails with 40001, T2 commits; the same with the rows filed under a SAVEPOINT |
| Z3 | insert-if-absent: 8 clients, 25 transactions each, a pool of 40 vectors | no duplicates in the 200 transactions; 6 retries (3%) with searches of 8 lists, 160 (44%) with exact searches; READ COMMITTED: 3 duplicates. On the assertion build: 11 (5%), 151 (43%) and 7 |
| Z4 | 2,000 lists, `max_pred_locks_per_relation = 40` | 8 lists: 9 page locks; 48 lists: 16 (their groups), no relation lock; far apart: both commit; write skew between a group lock and a list lock: one fails |
| Z5 | a check of filed rows cut short by 40001 in a function's EXCEPTION block | the transaction fails at COMMIT; the control (nothing fails) commits |

Each mutation fails a test: no conflict out for rows filed in the window (Z2: both commit); a
subtransaction's xid not mapped to its top transaction (Z2's SAVEPOINT case: both commit); no
check at commit after a cut-short check (Z5: T1 commits).

**serial.py, first runs.** With locks per group above 1,024 lists (the first version), proven
committed 414 transactions a second at `PRED_LOCKS = 256` and 48.9% failed; HNSW 209 and 67.6%.
A diagnosis (`whyfail.py`, 20 s, the same load) found 57% failed, no search held a relation lock,
and most failures were "Canceled on identification as a pivot, during write" (5,853 of 8,039).
Groups were the cause: 100,000 rows have more than 1,024 lists, and at `proven.recall = 0.95` a
search reads more than 127 of them, so it locked groups, about 60% of the index. Now a search locks
its lists, and groups only when the lists would pass the limit.

**serial.py now** (pg_proven 5a5da97, 100,000 rows, 8 clients, 60 s each; Postgres's own default
for `max_pred_locks_per_transaction` is 64):

| engine | level | max_pred_locks_per_transaction | per relation | commits/s | failed | p50 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| proven | SERIALIZABLE | 64 | 511 | 1,176 | 8.9% | 5.06 | 16.16 |
| proven | SERIALIZABLE | 1,024 | (511) | 1,008 | 8.9% | 5.79 | 19.78 |
| proven | SERIALIZABLE | 256 | (127) | 462 | 49.3% | 7.66 | 17.77 |
| proven | SERIALIZABLE | 64 | (31) | 511 | 50.7% | 6.59 | 17.28 |
| HNSW | SERIALIZABLE | 1,024 | (511) | 232 | 67.9% | 8.38 | 20.91 |
| proven | READ COMMITTED | — | — | 842 | — | 8.87 | 18.61 |
| HNSW | READ COMMITTED | — | — | 622 | — | 12.07 | 25.93 |

(Brackets: the default the first column gives.) So the setting that counts is
`max_pred_locks_per_relation`, which a reload sets: with it at 511, proven's searches lock lists,
and 1 transaction in 11 fails, against 2 in 3 for HNSW, which locks the whole index whatever the
setting. No other errors: the shared pool (64 times `max_connections`, 40) held 8 clients' locks.
proven's SERIALIZABLE runs committed more a second than its READ COMMITTED run; I have not found
why. proven at READ COMMITTED gave 783 to 884 a second over three runs (P70 and this round), so
the spread between runs is large.

**Rows a search cannot see (pg_proven 5a5da97).** A search of some lists drops rows without proof.
If some of the rows it keeps nearest are not visible to the query (rolled back, not yet committed,
deleted or updated and not yet vacuumed), a row it dropped against them can be the nearest visible
one, and the search then closes past it. In once.py H1 (20,000 rows, a search of 8 lists, LIMIT 1,
20 query vectors a case), a vector's committed row was missed past a copy rolled back (4 of 20),
past its own old version under an older snapshot (4), on a standby past a copy rolled back (6),
and past a copy not yet committed (6). A search of some lists now checks that the rows it keeps
nearest are visible (the visibility map first, then the table, as the executor will), and if some
are not, keeps one more row for each and checks again (four times at most). Now none is missed in
any case, nor past 12 copies rolled back. On 100,000 rows at `proven.recall = 0.95` and LIMIT 10,
three runs could not tell the cost: 259 to 274 µs a query, against 265 to 268 before.

**The review.** A sub-agent reviewed the two changes and found six things:

1. The search widened by the visible rows it lacked, not by the rows it could not see. Changed.
   No test tells the two apart: the kernel returns every row whose lower bound is within the
   closing bound, so exact copies come back together. H1 with 12 copies passes with both rules.
2. The check costs a table lookup for each row it checks. Kept: the cost above is within noise.
3. A cache made by an earlier 0.3.0 development build may hold a smaller `bmax` than the rows
   folded since; an insert would then skip `ELSEWHERE`. 0.3.0 is not released; after an upgrade
   from a development build, REINDEX.
4. An error between filing rows and checking them, caught by a savepoint or an EXCEPTION block,
   left rows of the outer statement in the index unchecked, and Postgres keeps no record of a
   conflict that it reported with an error. Such a transaction now fails at COMMIT (Z5).
5. For an index of sets, the check counted members, not rows. It now counts each row once, at its
   nearest member.
6. A scan raised 40001 when the index was rebuilt during it, even in a transaction that needs no
   check (READ ONLY DEFERRABLE). It now asks Postgres first
   (`CheckForSerializableConflictOutNeeded`). No test reaches this path: a rebuild under an open
   scan waits for the scan's lock.

**Checks.** H1 and Z1 to Z5 pass on the release build and on Postgres 18.7 built with
`--enable-cassert --enable-debug`. check.sql passes on both builds, with and without
`shared_preload_libraries` (exit 0, the 20 expected errors). The full once.py passes on the release
build: 64 tests, 95 of 95 checks. The kernel's 85 tests pass on proven 5949bc0 (1 ignored), with
`tests/lists_used.rs`: rows added to lists a search did not name, no farther out than the
segment's rows, change nothing it returns, bit for bit.

What is left: at the Postgres defaults, half of serial.py's transactions still fail, because a
search at recall 0.95 reads more lists than 31 page locks allow, and pg_proven cannot raise the
setting itself; the README says to set `max_pred_locks_per_relation` to about 512. With many
serializable clients at once, the shared pool needs `max_pred_locks_per_transaction` raised too
(a restart). A filtered or exact search still locks the whole index, as HNSW's every search does.

## P73. A faster rebuild of a lost cache, and red-team round 7 (2026-12-09)

**The question.** A node with no cache of a format 5 index (a restore, a standby past a REINDEX,
a lost disk) answers with exact sequential scans while a worker makes the cache from the table:
about 3 minutes at 10M (P35, P36). Where does that time go, and how much of it can we cut?

**The measurement.** A new 1M Cohere cluster (`halfvec(768)`, 4 cores, shared_buffers 4 GB); the
cache file deleted with the server down, then `SELECT proven_rebuild(...)`. The rebuild's log line
now gives the seconds of each phase. pg_proven 5a5da97 took 13.6 to 15.6 s with the table in the
page cache (14.3 to 14.8 s with it dropped): 6 to 7 s reading the table and 6 to 7 s more waiting
for the encoding, then about 1 s to finish and write. A profile (perf, 199 Hz, call graphs) showed
the CPU idle 37% of the time:
- The reading thread spent 2.1 s of its 6.5 s on page faults: each chunk read into a new 32 MiB
  buffer, which the encoding thread then freed.
- The encoding thread spent 3.5 s in serial code. Most of it was two sums of squares a row (in
  `block` and in `Coder::add`): chains of f64 additions in a fixed order, which the compiler may
  not vectorize. The other 3 threads were busy 40% of the time.
- The f64 rotation (faer's GEMM, AVX-512) took about 14 core-seconds, near the CPU's peak.
- With the table not in the page cache, the read went one 8 kB block at a time, at about 150
  MB/s. The disk reads 358 MB/s in sequence with the kernel's read-ahead.

**The changes.**
- proven baa9a2c: `block` and the norms run rows on several threads, each row's arithmetic
  unchanged; `Coder` keeps its buffers between calls; `block` does not zero a buffer it then
  writes in full.
- pg_proven: two chunk buffers, used in turn; the table is read through a read stream (Postgres
  17 and later) over each chunk's blocks, so each block is pinned once for its rows and read
  ahead; and the phase times in the log line.

**The result.** 11.2 to 12.5 s with the table in the page cache, 11.7 to 12.4 s without: about
20% less with it in memory, and 15% to 20% less without. Reading the table dropped to 4.2 to
5.2 s, and from 10.0 to 5.2 s with the page cache dropped. The encoding now sets the time: about
10 s at 1M on 4 cores, most of it the f64 rotation, which must give the build's bytes. Three
encoding threads (12.8 and 11.4 s) and five (11.5 to 12.8 s) were no better than four.

**Not done.**
- 10M: the disk here (about 6 GB free) has no room for a second 10M index, so the 3 minutes at
  10M were not measured again.
- The rows' bytes are still copied into the cache file on one thread (about 1.5 s at 1M,
  page faults included); splitting that across threads needs unsafe writes in the kernel.
- A rebuild cannot be faster than the encoding without a cheaper rotation, which would change
  the cache format. `codes_in_pages` remains the answer for standbys that serve many queries.

**Checks.** The kernel's 85 tests pass on baa9a2c. once.py P5, P6 and R1 to R9 (19 checks) pass
on the release build and on a build with assertions on (Postgres's `--enable-cassert`): R1, R2,
R3, R7 and R7b find the build's bytes after the rebuild, and R5, R6 and R9 run the rebuild on a
standby during a ctid reuse, a truncation and recovery conflicts.

**Red-team round 7.** A sub-agent read the REPORT, the README and the code, as a competitor
would, and ran nothing. It found these overclaims, now corrected:
- SERIALIZABLE (REPORT row 96, README): the row set proven's best run (1,176 commits a second,
  `max_pred_locks_per_relation = 511`) against HNSW from another run. The pair run one after the
  other with the same settings is 1,008 against 232. The failure shares (8.9% against 67.9%) hold.
  Both documents said each transaction inserts the vector it searched for. serial.py searches one
  of the last 10,000 rows of the data and inserts another new row. The row now says that exact and
  filtered searches lock the whole index (Z3: 43% to 45% retried), that HNSW ran at `ef_search`
  40 and neither engine's recall was measured, that only 100,000 rows at recall 0.95 were tested
  (at 1M, recall 0.99 reads more than 511 lists), that the shared pool needs a restart, and that
  SERIALIZABLE committed more transactions than READ COMMITTED for a reason we have not found.
- Row 71 ("gives up consistency") had an empty "falls short" cell, but every check in it is of
  exact search. Approximate search missed committed rows behind invisible copies until P72, and
  robust.py could not have found a missed row.
- Row 79 ("crash safe") had an empty cell too: Postgres's checksums do not cover the cache file.
- Rows 84 and 85 set HNSW on full vectors (19.5 GB, read from disk) against proven on `halfvec`.
  On `halfvec` HNSW would be about 10 GB (our estimate; not built).
- P70 said "The REPORT says all of this" of the facts that pg_proven is days old, unreleased,
  reviewed only by our own agents, with no production user. The REPORT did not say it. Its
  "Not done" list now does, with managed services (the control file says `superuser = true`),
  runs longer than one hour, backup tools other than pg_basebackup, Postgres 16, hybrid and large
  sparse search, and benchmarks against dedicated vector databases.
- The README's first example said `proven.recall = 0.95` gives "about 95% of the true nearest".
  That is a target for the top 10 on queries like the rows: at 10M a target of 0.93 found 0.900,
  and at LIMIT 100 on OpenAI 500k a target of 0.95 found 0.90.

Its ten objections, most damaging first: no managed cloud; maturity (each review round found a
wrong answer or a privilege fault); replicas on sequential scans after a cache loss; disk and
write amplification (each fold rewrites the cache); no scale past 10M and no real cluster; filter
columns fixed at CREATE INDEX, no ranges on numeric columns in the index, no hybrid search;
about 20 settings, `proven.tail` set by hand; backups and HA tested narrowly; memory (7.3 GB
against PRISM's 2.4 GB at 10M); SERIALIZABLE and ingest (10,000 to 15,000 rows a second with 8
clients). This entry acts on the third; the first two cannot be closed on this machine.

## P74. A standby under load after a REINDEX: queries that wait for the cache (2026-12-09)

**The question.** Red-team round 7: a replica on sequential scans after a cache loss. P73 made
the rebuild about 20% faster on an idle CPU. Does a standby under load gain as much?

**Before and after P73.** `lab/vec/standby_reindex.py` as in P55 (a primary and a streaming
standby of 300,000 Cohere rows, 4 cores; 4 clients query the standby at 100 a second in all with
a 1 s `statement_timeout`; after 20 s the primary runs `REINDEX INDEX CONCURRENTLY`). One
Postgres install, its pg_proven library swapped between runs, old and new in turn: pg_proven
5a5da97 on proven 5949bc0, and a72aaa0 on baa9a2c. From the standby's replay of the swap to its
new cache: old 30.6 and 30.5 s with `proven.preload` (31.6 s without); new 27.4 and 29.4 s
(30.2 s without). 30 to 34 seconds had a p99 over 50 ms in each run. The faster code gained 5%
to 10%.

The standby's log line (added in P73) gave the reason: the rebuild took 29.5 to 31.7 s, 9.6 to
9.7 s reading the table and 19 to 20 s waiting for the encoding, against about 3.5 s on an idle
CPU. Each query was a parallel sequential scan with two workers: 12 processes on 4 cores beside
the rebuild's threads. The clients' queue grew while the scans held the CPU, and a query due at
the start of the gap waited up to 26 s.

**The change** (pg_proven e031cca). `proven.rebuild_wait` (default 0) already made an index scan
that found no cache wait for the rebuild, then read the table; but the planner priced the index
out on a node with no cache, so only plans made before (generic plans) used it. Now, with
`rebuild_wait` above 0 and a rebuild of the index's build starting or under way, the planner
keeps the index: new queries wait for the cache, and the waits use no CPU. After a failed
rebuild the planner prices the index out again. once.py Q1b (new): at 0 a sequential scan; above
0 the index, whose scan waits (still waiting 1.5 s in, while the rebuild is held) and returns a
sequential scan's rows; after a cancelled rebuild, a sequential scan. Q1 to Q9, R4, P5 and P6
pass.

**The result.** The same standby with `proven.rebuild_wait = '30s'`:

| `statement_timeout` | cache ready after the swap | rebuild | seconds with p99 over 50 ms | queries over 50 ms | timed out |
|---|---|---|---|---|---|
| 1 s (two runs) | 3.6 and 3.2 s | 3.6 and 3.3 s | 5 and 5 | 366 and 334 of about 5,300 | 12 and 12 |
| 30 s (two runs) | 3.2 and 3.4 s | 3.3 and 3.5 s | 4 and 5 | 340 and 370 of about 5,200 | 0 |
| control: `rebuild_wait = 0`, 1 s | 29.4 s | 29.6 s | 31 | 3,028 of 7,710 | 0 |

The gap fell from about 30 s to about 3.5 s, and the queries over 50 ms from about 3,000 to about
350. With a 1 s timeout, the 4 clients' waits that passed 1 s timed out (12 in each run); with
30 s, none did.

**Why it is not the default.** A wait is worse for a lightly loaded node: a sequential scan of
300,000 rows takes 0.2 to 0.3 s, and at 10M a rebuild takes minutes, so a query that waits up to
`rebuild_wait` and then reads the table in one process answers later than a parallel sequential
scan would. The README now tells operators of standbys that serve many queries to set it (beside
`codes_in_pages` and `proven.reindex_growth = 0`).

**Not done.**
- 10M: not measured (disk). There a wait of 30 s would end before the rebuild, and each query
  would then read the table in one process.
- A limit on the number of table passes at once (so that a node under load serves some queries
  from the table and still leaves CPU to the rebuild) is not built.
- The automatic REINDEX takes the same path on each standby; not measured on its own.

## P75. SERIALIZABLE at 300,000 rows with recall measured, and the groups a search locks (2026-12-09)

**The question.** P72 measured SERIALIZABLE on 100,000 rows at recall 0.95 and did not measure the
recall of either engine. HNSW at its default `ef_search` finds fewer of the true neighbours, so a
fair match needs a higher `ef_search`, and a buyer at recall 0.99 needs proven to read more lists.
Does proven still fail fewer transactions at more rows, at a matched recall, and at 0.99?

**The run.** `lab/vec/serial.py` as in P72 (8 clients for 60 s; each transaction the 10 nearest
rows to one of the last 10,000 rows of Cohere 1M, an INSERT of another new row, and COMMIT; a
failed transaction not retried), on 300,000 rows (4,687 lists), with two additions: recall@10
after each run (200 queries against a sequential scan of the table as it then was), and, before
each SERIALIZABLE run, what 50 searches lock, each in a transaction of its own (pg_locks): list
locks, group locks, a lock of the whole index, and the share of the lists those cover. One
install, pg_proven e031cca and then 248a4e0. "Pool" is `max_pred_locks_per_transaction`; Postgres
lets a transaction hold half of it, less 1, page locks on one relation before it locks the whole
relation.

| Build | Index and setting | Pool | Recall@10 | SERIALIZABLE commits/s | Failed (40001) | Locks a search: lists, groups, whole index | Lists covered | READ COMMITTED commits/s |
|---|---|---|---|---|---|---|---|---|
| e031cca | proven, recall 0.95 | 64, per relation 511 | 0.983 | 865 | 5.1%, and 81 "out of shared memory" | | | 1,038 |
| e031cca | HNSW, `ef_search` 40 | 64, per relation 511 | 0.912 | 183 | 68.0% | whole index | 100% | 490 |
| e031cca | proven, recall 0.95 | 1,024 | 0.983 | 833 | 4.9% | 256, 0, none (10 s run) | 5.5% | 990 |
| e031cca | proven, recall 0.99 | 1,024 | 0.994 | 357 | 58.3% | 0.7, 50.7, none (10 s run) | 74.7% | 881 |
| e031cca | HNSW, `ef_search` 200 | 1,024 | 0.972 | 78 | 80.7% | whole index | 100% | 338 |
| e031cca | proven, recall 0.95 | 64 (Postgres's default) | 0.982 | 304 | 61.7% | 0.1, 3.6, 86% of searches | 91.3% | |
| 248a4e0 | proven, recall 0.99 | 1,024 | 0.995 | 609 | 16.2% | 461.6, 1.0, none | 10.9% | 911 |
| 248a4e0 | proven, recall 0.99 | 2,048 | 0.995 | 585 | 15.9% | 512, 0, none | 10.9% | |
| 248a4e0 | proven, recall 0.95 | 1,024 | 0.982 | 951 | 5.3% | 256, 0, none | 5.5% | |

serial.py counted locks from the pool-64 run on. For e031cca at a pool of 1,024 the lock counts
come from two runs of 10 s each (789 and 351 commits a second, 5.1% and 58.2% failed). The two
runs at recall 0.95 (833 and 951) differ by 14%. (Corrected in P78: they are not two runs of one
build. 833 is e031cca and 951 is 248a4e0, one run each; the two builds search the same way at
0.95, but the 14% is not a measure of the noise between runs of one build. P78 measures that.)

**What went wrong at 0.99.** `proven.recall = 0.99` reads 512 lists on each search, and the limit
leaves room for 510 (511, less the lock for rows farther out than the built rows). Past 1,024
lists, the lists form about the square root of their count in groups of consecutive list numbers (68 groups of
about 69 here), and a search over the limit locked the group of every list it read: 50.7 groups,
three quarters of the index. An insert into any covered list conflicts with the search, so most
transactions failed.

**The change** (pg_proven 248a4e0). `pages_to_lock` in serial.rs locks a group in place of its
lists only for as few groups as bring the locks under the limit, choosing first the groups whose
lock covers the fewest lists past those read for each lock it saves (the groups the search read
most of). Where even every group's lock would pass the limit, Postgres locks the whole index, as
before. once.py Z4 now checks the mix (a search of 48 lists under a limit of 40: 37 locks, of
lists and of groups); Z1 to Z5 pass.

**The result.** At recall 0.99 a search now locks one group and 462 lists, 10.9% of the index;
609 commits a second and 16.2% failed, against 357 and 58.3%. A pool of 2,048, under which a
search locks its 512 lists and no group, gave the same (585, 15.9%): with this change a pool of
1,024 is enough. At a matched recall proven commits more and fails less: at 0.982 proven
committed 833 to 951 a second with about 5% failed, against HNSW's 78 a second with 80.7% failed
at 0.972. The locks cost search time: under SERIALIZABLE the median search took 3.4 to 3.9 ms at
recall 0.95 (256 locks) and 5.6 ms at 0.99 (463), against 3.0 and 3.6 ms at READ COMMITTED.

**The README's advice was wrong.** It said to set `max_pred_locks_per_relation` to about 512 (a
reload). That alone, with the default pool, gave 81 "out of shared memory" errors in about 54,700
transactions at 300,000 rows with 8 clients: the pool is shared, `max_pred_locks_per_transaction`
times `max_connections` entries. The README now says to set `max_pred_locks_per_transaction` to
1,024 (a restart). At the defaults proven still committed more than HNSW (304 a second against
183), but 86% of its searches locked the whole index.

**P72's puzzle.** At 100,000 rows proven committed more a second under SERIALIZABLE than under
READ COMMITTED. At 300,000 rows READ COMMITTED was the higher in each pair (990 against 833, 911
against 609), as expected. We did not look further.

**Not done.**
- 1,000,000 rows (15,625 lists): not measured (disk: the 300,000-row cluster took 2.2 GB, and 3.5
  GB were free). There recall 0.99 reads more lists, and a search locks more groups.
- More than 8 clients, searches under filters, and clients that retry.
- The cost of the locks themselves (2 to 5 µs each here, from the medians above) is not reduced.

## P76. SERIALIZABLE in 100 tenants: a search under = or IN locks its values (2026-12-09)

**The question.** Many buyers keep all tenants in one table and run each search under `WHERE
tenant = t`. Under SERIALIZABLE, pg_proven locked the whole index for every search under a filter
the index holds (P75). Then an insert into any tenant conflicts with each search in every other
tenant, as with HNSW.

**The run.** `lab/vec/serial.py` with `TENANTS=100`: 300,000 rows of Cohere 1M and a column
`tenant`, the row's id mod 100 (100 tenants of 3,000 rows). 8 clients for 60 s. Each transaction
picks a tenant t at random, searches the 10 nearest rows under `WHERE tenant = t`, inserts a new
row into tenant t, and commits. A failed transaction is not retried. Recall@10 is measured after
each run against a sequential scan under the same filter. `max_pred_locks_per_transaction =
1024`. proven: `CREATE INDEX ... USING proven (embedding halfvec_cosine_ops, tenant)`,
`proven.recall = 0.95`. HNSW: one index on the vectors, `ef_search = 40`, `hnsw.iterative_scan =
relaxed_order` (without it, a filter of 1 in 100 returns fewer than 10 rows). "b-tree": a b-tree
on `tenant` and no vector index; the planner reads the tenant's 3,000 rows with a bitmap scan and
sorts them by distance (exact). One install: pg_proven f2a099e, and 248a4e0 for the row before
the change.

| Build | Index and setting | Recall@10 | SERIALIZABLE commits/s | Failed (40001) | Median search, ms | A search locks | READ COMMITTED commits/s | Median search, ms |
|---|---|---|---|---|---|---|---|---|
| f2a099e | proven, recall 0.95 | 0.976 | 911 | 3.1% | 3.73 | 1 value | 1,025 | 3.38 |
| 4ce2ed3 | proven, recall 0.95 | 0.973 | 878 | 3.2% | 3.97 | 1 value, and rows farther out | | |
| 248a4e0 | proven, recall 0.95 | 0.974 | 208 | 76.0% | 3.38 | the whole index | | |
| f2a099e | HNSW, `ef_search` 40, relaxed_order | 0.938 | 22 | 84.2% | 32.2 | the whole index | 130 | 47.0 |
| f2a099e | b-tree on `tenant`, sort (exact) | 1.000 | 122 | 78.0% | 7.77 | the table | 553 | 10.1 |

"A search locks" is from pg_locks for 50 searches, each in a transaction of its own. The b-tree's
own index took 3.4 page locks a search; the bitmap heap scan locks each of the tenant's 3,000 rows,
which lie on about as many pages, and past 511 pages Postgres locks the whole table.

**The change** (pg_proven f2a099e). Under SERIALIZABLE, a search with an ORDER BY under `=`, `IN`
or `= ANY` on a filter column the index holds (an integer, date, timestamp, boolean, uuid or text
column) locks one target for each value, before it reads, and no lists. A target is a page number
from 2^31 on, from a hash of the column and the value (2^30 numbers; pg_locks shows them as int4
from -2^31 to -2^30). An insert, when it files its row, checks the target of each filter value its
row holds, with its list's target and the whole index as before. Under keys on two columns, a
search locks the values of the key with fewer. A search under a range, an array column, `IS NULL`,
or an `IN` of more values than the limit (511 at a pool of 1,024) locks the whole index, as
before.

Why this misses no conflict: each row a search under `tenant = t` can return has tenant t, so a
row of another tenant cannot change its answer. A row of tenant t filed after the search took its
lock finds the lock when the insert checks it. A row filed before is in the index when the search
reads it, and the search reads it under its snapshot as any other row. Two values that share a
target give an extra conflict, never a missed one. once.py Z6 (new): (a) `cat = 3` takes one value
lock and nothing else; (b) `cat IN (3, 4)` takes two; (c) `cat < 5` locks the whole index; (d)
writers in their own tenants both commit; (e) two in one tenant: one fails; (f) write skew across
two tenants, each inserting into the other's: one fails; (g) the same for an index created empty,
which keeps its rows as vectors.

**The result.** proven committed 4.4 times as many transactions as before the change (911 a
second against 208; 878 on 4ce2ed3, below), and the failed share went from 76.0% to 3.1%. Two transactions in one tenant
at once can each change what the other searched, so SERIALIZABLE must fail one of them, whatever
the index; we did not count how many of the 3.1% were such pairs. HNSW committed 22 a second: each
of its searches locks the whole index, and at 1 in 100 its search under the filter took a median
32 ms. The exact b-tree plan locks the whole table. The value locks cost search time: a median of
3.73 ms against 3.38 ms at READ COMMITTED (10%).

**The review, and a fix** (pg_proven 4ce2ed3). A sub-agent read f2a099e and the kernel for missed
conflicts and found one. A search of some lists (here, every search at recall 0.95) depends on
rows of any value in two ways. The kernel ranks a list that holds no row past every other, so a
row added to such a list moves it among the nearest and changes the share of lists read. And every
bound uses the largest |row - mean| among the rows read, so a row farther out than every built row
moves every bound. The list path locks for both (the empty lists in `lists_used`, and `ELSEWHERE`);
f2a099e's value path did not. 4ce2ed3 locks them after the search reads: the lists with no row in
the segment (a superset of the kernel's empty lists, read from `Segment::off`) and `ELSEWHERE`, with
rows filed in between taken as read through the scan's mark, as the list path does. An exact search
needs neither. once.py Z6 gained two cases. (h): two writers, each searching its own tenant over 8
lists and inserting into it a row opposite the rows' mean direction, farther out than every built
row. On f2a099e both committed; on 4ce2ed3 one fails. (i): the same with exact searches; both
commit on each build. Z1 to Z6 pass on 4ce2ed3. Earlier, f2a099e passed 33 once.py checks (formats,
P1 to P5, Q1, Q3, Q4, Q6, A1, A7, A9, W1, H1, Z1 to Z6) with none failed.

The table's 4ce2ed3 row: each search held 2 locks, its value and `ELSEWHERE` (no list was empty).
878 commits a second and 3.2% failed, against f2a099e's 911 and 3.1%: within the 14% we saw
between two runs at recall 0.95 in P75. (Corrected in P78: those were two builds, one run each.
The READ COMMITTED figure in the table, 1,025, is f2a099e's run; 4ce2ed3 had no READ COMMITTED
run.)

**What the locks do not cover.** The kernel's largest |row - mean| and its test for an empty list
count every row in the index, the segment's and those added, whether the search can see them or
not. So a row of a transaction that had not committed when the search began, farther out than
every other or alone in its list, can change what a search of some lists returns, and no conflict
is recorded for it (a conflict out would order the search before the writer, but the search has
counted the row). Locks cannot cover this: the search read it before the writer committed. The
list path has the same property, and so does an HNSW search, which walks the graph through rows it
cannot see. An exact search does not depend on such rows. The README says so.

**Not done.**
- Skewed tenants (a large tenant's transactions meet each other more often), more than 8 clients,
  clients that retry, and 1,000,000 rows.
- Ranges and array filters still lock the whole index.
- A filter on a column the index does not hold: the table's own locks then decide.

## P77. SERIALIZABLE: tenants of unequal size, retries, 32 clients, and 850,000 rows (2026-12-09)

**The question.** P76 measured 100 tenants of one size, 8 clients, no retries, 300,000 rows. A
buyer's own load differs: a few large tenants get most of the traffic, the application retries a
transaction that fails, there are more clients, and there are more rows. Does proven's lead hold?

**The runs.** `lab/vec/serial.py` as in P76 (pg_proven 4ce2ed3, `max_pred_locks_per_transaction =
1024`, 60 s a run, proven at `proven.recall = 0.95`, HNSW at `ef_search` 40 with
`relaxed_order`), with three new settings. `SKEW=1`: tenant t has weight 1 / (t + 1), for its rows
(drawn with a fixed seed) and for the transactions alike; the largest tenant holds about 19% of
the rows and gets 19% of the transactions, the smallest 0.2%. `RETRY=1`: a transaction that fails
with 40001 runs again (the same query, tenant and new row) until it commits; commits/s then counts
transactions finished, and the p99 runs from the first attempt to the COMMIT. `CLIENTS=32`, on
this machine's 4 CPUs. And, with no tenants, 850,000 rows (13,281 lists) under `WAL_MINIMAL=1`
(`wal_level = minimal`; the CREATE TABLE and its COPY in one transaction, so the load wrote no
WAL): 1,000,000 rows with their WAL did not fit on the disk, and 850,000 leave 140,000 unused
vectors for the inserts. The lowest free disk during the 850,000-row runs was 1.5 GB.

| Case | Index | Recall@10 | SER commits/s | Failed (40001) | Retries a commit | Median search, ms | p99 ms | RC commits/s |
|---|---|---|---|---|---|---|---|---|
| 100 tenants, skew 1 | proven | 0.980 | 753 | 14.2% | | 4.01 | 22 | 925 |
| | HNSW | 0.906 | 44 | 72.1% | | 7.81 | 59 | 152 |
| | b-tree, exact | 1.000 | 44 | 63.2% | | 8.97 | 76 | 118 |
| skew 1, retried | proven | 0.983 | 616 | 22.5% | 0.29 | 3.63 | 49 | |
| | HNSW | 0.908 | 20 | 78.0% | 3.5 | 27.9 | 5,842 | |
| | b-tree, exact | 1.000 | 19 | 69.3% | 2.3 | 26.3 | 8,789 | |
| 100 tenants, 32 clients | proven | 0.972 | 510 | 8.7% | | 24.5 | 110 | 561 |
| | HNSW | 0.935 | 7 | 94.7% | | 101 | 264 | 118 |
| 850,000 rows, no tenants | proven, recall 0.95 | 0.973 | 911 | 1.0% | | 3.76 | 22 | 1,199 |
| | proven, recall 0.99 | 0.994 | 472 | 20.5% | | 7.33 | 30 | |

The median search and the p99 are of committed transactions. Under SERIALIZABLE a long search is
more likely to meet a conflict, so for HNSW and the b-tree the committed transactions are the
faster ones: HNSW's median search was 7.81 ms under SERIALIZABLE and 24.4 ms at READ COMMITTED
(skew 1, no retries).

**What we see.**
- Skew makes transactions meet in the large tenants, and more must fail whatever the index:
  proven's failed share went from 3.2% (P76) to 14.2%. It still committed 17 times as many
  transactions a second as HNSW and the b-tree (753 against 44 each). (Added in P78: that ratio
  mixes the speed of each engine with the cost of its locks. The share of READ COMMITTED's
  commits that SERIALIZABLE kept separates the two: proven 81%, HNSW 29%, the b-tree 37%.)
- With retries, each of proven's finished transactions took 0.29 retries on average, and its p99
  was 49 ms. HNSW took 3.5 retries a transaction and the b-tree 2.3, with p99s of 5.8 s and 8.8
  s: 31 and 32 times fewer transactions finished a second than proven's 616. (Added in P78: a
  failed transaction ran again at once, with no wait, and the transactions still retrying at the
  stop are not in the p99, so the p99s of HNSW and the b-tree are lower bounds.)
- With 32 clients on 4 CPUs every engine ran slower than with 8, at READ COMMITTED as well (proven
  561 against 1,025; HNSW 118 against 130): the CPUs were full. Under SERIALIZABLE proven failed
  8.7% (3.2% with 8 clients) and HNSW 94.7%; proven committed 73 times as many (510 against 7).
  (Added in P78: as a share of READ COMMITTED, proven kept 91% and HNSW 6%.)
- At 850,000 rows and recall 0.95 a search locked 256 lists, 1.9% of the index, and only 1.0% of
  transactions failed, fewer than at 300,000 rows (about 5%, P75): the same 256 lists are a smaller
  share of more lists. At 0.99 a search reads more lists than the limit of 511 leaves room for: it
  locked 484.5 lists and 13 groups (498.5 locks), about 14.6% of the index, and no search locked
  the whole index (each transaction ran one search; corrected in P78, which also counts a
  transaction's locks across its searches). These runs had `wal_level = minimal` and one run
  each: READ COMMITTED committed 1,199 a second, against 990 on 300,000 rows, so they are not
  directly comparable with P75.
  472 commits a second and 20.5% failed, against 609 and 16.2% at 300,000 rows. The search took a
  median 7.33 ms. HNSW was not run at 850,000 rows (its index did not fit on the disk beside the
  table); each of its scans locks the whole index whatever the size.

**Not done.**
- HNSW at 850,000 rows; 1,000,000 rows (disk).
- READ COMMITTED at recall 0.99 on 850,000 rows.
- Retries without skew, and retries with 32 clients.

## P78. SERIALIZABLE, red-team round 8: a conflict that HNSW, IVFFlat and VectorChord miss, insert-if-absent under load, and dead copies that widened proven's search (2026-12-09)

**The question.** A sub-agent read P75 to P77, `lab/vec/serial.py`, pg_proven's `serial.rs` and
the README as a buyer's engineer would (round 8). Its objections: (1) a search counted its page
locks alone, but Postgres counts them per transaction, so a transaction of several searches can
pass the limit and lock the whole index, unseen; (2) P75's two results at recall 0.95 (833 and
951) were two builds, not two runs, so they do not measure the noise between runs; (3) the ratio
of proven's commits to HNSW's mixes the engine's speed with the cost of its locks; (4) the retry
p99s leave out the transactions still retrying at the stop; (5) the load had one search and one
insert a transaction, no reads alone, and no insert-if-absent, the case SERIALIZABLE exists for.
This entry answers them, and reports a fault in Postgres that the insert-if-absent load found. A
second sub-agent then reviewed that fault against the sources of Postgres 18.7, pgvector and
VectorChord. It found the mechanism right, and no other path that records the missing conflict.
It asked for four changes: a control hold, a check of each hold point, a count of the load's
duplicates that tells transactions that ran together from searches that missed, and naming the
fault as Postgres's, not the indexes'. All four are done below.

**Corrections (pg_proven 54bc2c9; README 3eeb606, e0cb4c6, 1e1f1ce).** A transaction now counts its page locks on
an index across all its scans (a set per transaction in `serial.rs`): a search that would pass
the limit locks its groups, or the whole index, as one search alone did. When a search must lock
the whole index, pg_proven writes one WARNING a transaction, which names the index and
`max_pred_locks_per_transaction`. `tests/once.py` Z4 (e) and (f) test both. P75 to P77 are
amended in place: the two results are two builds, the share of READ COMMITTED's commits that
SERIALIZABLE kept is added beside each ratio, and the retry p99s are lower bounds.

**Indexes with no predicate locks of their own miss a conflict.** An index access method that
sets `ampredlocks` to false (pgvector's HNSW and IVFFlat, VectorChord's vchordrq) gets its
serializable checks from Postgres: each scan locks the whole index (`PredicateLockRelation`, at
`index_beginscan`), and each insert checks for such locks in `index_insert`
(`src/backend/access/index/indexam.c`). The check runs BEFORE `aminsert` stores the new entry. A
search that starts after the check and before the entry is stored neither sees the entry (so it
records no conflict out) nor is seen by the check (so the insert records no conflict in). Two
insert-if-absent transactions can then both find the vector absent, both insert it, and both
commit: a result no serial order gives.

`lab/vec/ssi_hold.py` makes the window wide with gdb. T1 and T2 are SERIALIZABLE. T1 searches for
a vector not in the table (the 10 nearest rows), then inserts it; gdb holds T1's backend inside
its INSERT. T2 searches for the vector and inserts it if absent, either while T1 is held or after
T1 goes on; then T1 commits, then T2. The hold points: for HNSW, at `hnswinsert`; for HNSW,
IVFFlat and VectorChord, at the first buffer read after the INSERT's third conflict check (the
heap's, the primary key's, then Postgres's own for the index), inside the index's insert; and,
as a control, at the index's `index_insert` before Postgres's check. For proven, at its
`aminsert` (before it files the row) and at its own check (after it filed the row). gdb logs the
backtrace of the first trial of each hold, so each hold point is checked: for example
`ReadBufferExtended > HnswGetMetaPageInfo > HnswInsertTupleOnDisk > hnswinsert`, and
`CheckForSerializableConflictIn > ... > pg_proven::am::file`. 20,000 rows of Cohere 1M, no filter,
an index scan in each plan (checked with EXPLAIN; IVFFlat at 1 probe so that the planner uses it
on a small table); Postgres 18.7, pgvector 0.8.7, VectorChord 0768657 (extversion 0.0.0, a
development build); pg_proven 200fb4f.

| Index | Where T1 is held | Trials | T2 saw T1's row | Both committed (2 rows) |
|---|---|---|---|---|
| HNSW | `hnswinsert` | 6 | 0 | 6 |
| HNSW | inside the index's insert | 6 | 0 | 6 |
| IVFFlat | inside the index's insert | 6 | 0 | 6 |
| VectorChord | inside the index's insert | 6 | 0 | 6 |
| HNSW, IVFFlat, VectorChord | control: before Postgres's check | 18 | 0 | 0 |
| proven | its `aminsert`, before it files the row | 6 | 0 | 0 |
| proven | its own check, after it filed the row | 6 | 0 | 0 |

(Each row: half the trials with T2's insert while T1 is held, half after T1 goes on. The same
results came on pg_proven 54bc2c9 without the control.) Held after Postgres's check, both
transactions committed and the vector had two rows in all 24 trials. Held before it, one failed
with 40001 in all 18: the window between the check and the store is the cause. On proven, one
failed in all 12. The schedule is forced: these trials show that the fault exists, not how often
it occurs; the next section measures that.

The fault is in Postgres. Each index method that sets `ampredlocks` to false has it, in Postgres
itself too: SP-GiST, BRIN and `contrib/bloom` (not tested here), and VectorChord's graph index
vchordg (not tested). pg_proven takes its own predicate locks and checks them after it files the
row. A search that took its locks before that check is found by it. A search that takes its
locks after it either read the row, or reads again the rows filed since it began and records a
conflict with each one in a list it locked (`tests/once.py` Z2). The fix for the others is small:
Postgres could check again after the index's insert returns, or such an index could repeat the
check at the end of its insert (`CheckForSerializableConflictIn(index, NULL,
InvalidBlockNumber)`, for HNSW after the new element is linked into the graph). Neither needs
locks of the index's own. We have not reported it to the Postgres or pgvector projects.

**Insert-if-absent under load (sets M and N).** `lab/vec/serial.py MODE=absent` (pg_proven
54bc2c9, 300,000 rows, 8 clients, 60 s, `max_pred_locks_per_transaction = 1024`, `RETRY=1`, a
fresh table each run, 2 runs). A shared queue hands each new vector to two clients in a row, as a
queue that delivers a message at least once does. Each client searches the vector's tenant for
it and inserts it if no row is nearer than a cosine distance of 0.001, then commits. After each
run: duplicates (rows past the first for a vector), and for each duplicate whether a search run
alone finds a copy. In set N, each INSERT also returned its transaction's id and snapshot, and a
duplicate counts as a serialization anomaly when neither of the two transactions' snapshots saw
the other commit and a search alone finds the copy (`dup_ssi`). (Under SERIALIZABLE the snapshot is
the transaction's, taken at its search; at READ COMMITTED it is the INSERT's own, so the split
there is only a lower bound.) Set M was run before that field existed; its duplicates are counted
by the search alone only. Each index at the setting of P75 to P77: proven at `proven.recall =
0.95`, HNSW at `ef_search` 40 (with a filter, `relaxed_order`), IVFFlat at 10 probes, VectorChord
at 20 probes.

| Set | Index | Recall@10 | SER commits/s | SER duplicates (anomalies) | Retries a commit | RC commits/s | RC duplicates |
|---|---|---|---|---|---|---|---|
| M, no tenants | proven | 0.982 | 586, 597 | 0, 0 | 0.47, 0.49 | 852, 784 | 23,647, 21,676 |
| | HNSW | 0.908 | 333, 371 | 959, 1,039 | 1.22, 1.22 | 621, 632 | 18,209, 18,508 |
| | IVFFlat | 0.904 | 184, 179 | 0, 1 | 1.20, 1.26 | 421, 383 | 12,451, 11,384 |
| | VectorChord | 0.914 | 449, 425 | 34, 31 | 1.15, 1.12 | 1,032, 894 | 28,763, 24,865 |
| O, no tenants (pg_proven 200fb4f) | HNSW | 0.906 | 369, 372 | 1,027, 947 (994, 905) | 1.20, 1.21 | | |
| | IVFFlat | 0.904 | 162, 159 | 0, 0 | 1.25, 1.35 | | |
| | VectorChord | 0.911 | 430, 447 | 38, 37 (38, 37) | 1.15, 1.16 | | |
| N, 100 tenants | proven, `tenant` in the index | 0.971 | 653, 654 | 0, 0 | 0.47, 0.47 | 869, 761 | 24,131, 21,205 |
| | HNSW, a partition a tenant | 0.980 | 679, 628 | 2,845, 2,816 (2,701, 2,668) | 0.43, 0.43 | 631, 644 | 18,424, 18,835 |
| | exact scan, a partition a tenant | 1.000 | 548, 551 | 0, 0 | 0.48, 0.48 | 713, 689 | 19,999, 19,357 |
| | HNSW, `tenant` filter | 0.937 | 42, 41 | 9, 14 (7, 13) | 1.87, 1.89 | 130, 133 | 3,892, 3,983 |

(Set O ran HNSW, IVFFlat and VectorChord again under SERIALIZABLE only, to count their anomalies;
its proven runs are in the next section. IVFFlat's commits fell from 184 and 179 to 162 and 159
between sets M and O with nothing changed for it: noise of 10% to 15% between runs.)

What we see:
- At READ COMMITTED every index made duplicates: 92% to 99.8% of the vectors got two rows, as
  expected, since nothing stops two transactions from both finding a vector absent.
- Under SERIALIZABLE, proven and the exact scan made none in 8 runs (proven 6, in sets M, N and O;
  the exact scan 2). HNSW made duplicates in every
  run: about 1,000 a minute on one table (8% of the rows it inserted), and about 2,800 a minute
  on partitions (12%). In sets N and O, 95% of HNSW's duplicates came from two transactions whose
  snapshots did not see each other and which both committed; the rest came from a search that
  missed a copy committed before it began. VectorChord made 31 to 38 a minute, all of them from
  transactions that ran together; IVFFlat 1 in 4 runs. Their window is a list choice and a page
  write; HNSW's is a walk of the graph. No serial order of the transactions gives these rows.
- HNSW on partitions committed as many transactions a second as proven under SERIALIZABLE (679 and
  628, against 653 and 654). Its speed comes with the duplicates. Under SERIALIZABLE, the second
  of two transactions that meet fails, runs again and finds the copy, and a find costs less than
  an insert, so for HNSW on partitions SERIALIZABLE committed more a second than READ COMMITTED.
- VectorChord committed more transactions a second than proven at READ COMMITTED (1,032 and 894,
  against 852 and 784), at lower recall (0.914 against 0.982). Under SERIALIZABLE proven committed
  more (586 and 597, against 449 and 425).
- In set M, 7 and 5 of proven's transactions were still retrying when the run stopped, one for
  24 s. The next section finds why.

**Dead copies widened proven's search (pg_proven 200fb4f).** A transaction that fails with
40001 and runs again leaves a dead copy of its vector in the index for each failed attempt: the
copies of one vector lie at one bound, in one list. When the executor finds that a row it was
handed is dead to every transaction (`kill_prior_tuple`), pg_proven counts it; a search whose rows
were mostly dead (3 or more, and more than half) searched again with four times the lists, then
every list. This is for rows deleted together, whose live neighbours lie in other lists. But a
search for a vector with dead copies met 3 copies at once, widened, met 3 more, and widened
again, until it read every list: under SERIALIZABLE it then locked the whole index, met more
conflicts, failed, and left one more copy. In set M, 7 and 5 transactions were still retrying at
the stop, one for 24 s. Now a dead row counts only if its bound differs from that of the dead row
counted last, so the copies of one vector count once; rows deleted together count as before.
`tests/once.py` Z7 inserts a vector and rolls it back 12 times, then searches for it under
SERIALIZABLE: the old build (54bc2c9) locked the whole index, the new one 9 pages. In both, two
transactions that insert it if absent ended with one 40001 and one row. Z1 to Z7, H1, R3, R4, A7
and F4 pass on 200fb4f. The full `tests/once.py` (67 tests) on 200fb4f: 95 checks passed; W2
failed in that run because the disk was full ("No space left on device" while a build wrote its
temporary file), and its 6 checks passed when it ran alone with 5.5 GB free.

Set O reran proven as in set M on 200fb4f:

| Build | SER commits/s | Failed (40001) | Retrying at the stop (longest) | p99 ms | RC commits/s |
|---|---|---|---|---|---|
| 54bc2c9 | 586, 597 | 32.0%, 32.7% | 7 (24,393 ms), 5 (13,730 ms) | 34.0, 33.8 | 852, 784 |
| 200fb4f | 610, 647 | 32.6%, 32.7% | 3 (10 ms), 4 (46 ms) | 34.8, 33.7 | 1,033, 835 |

No transaction waited more than 46 ms at the stop. About a third of attempts still fail: each
vector goes to two clients in a row, and when the two run together one of them must fail; it then
runs again and finds the copy. The fix does not touch READ COMMITTED (no transaction aborts there,
so there are no dead copies): its four runs, 784 to 1,033 a second, show how much runs of one
setting differ on this machine (24% between the lowest and the highest). That answers objection
(2): differences of less than about a quarter between single runs here are not evidence.

**Not done.**
- Reads alone in the mix, and several searches a transaction, under load (`serial.py READ_SHARE`
  and `SEARCHES` exist; only 20,000-row trials have run).
- Insert-if-absent at recall 0.99, with 32 or 64 clients, or with skewed tenants.
- SP-GiST, BRIN, `contrib/bloom` and vchordg: they have the same window in the code, but no trial
  here. The fault is not reported to the Postgres, pgvector or VectorChord projects.
- A rebuild (REINDEX, or pg_proven's automatic one) beside serializable writers.

## P79. SERIALIZABLE: reads alone in the mix, several searches a transaction, and insert-if-absent at recall 0.99 with 32 clients (2026-12-09)

**The question.** P78's "Not done" list named loads that round 8 asked for and that had run only
on 20,000 rows: transactions that only search, transactions that search more than once, and
insert-if-absent at recall 0.99 with more clients than CPUs. Set P runs them on 300,000 rows.

**Setup.** `lab/vec/serial.py`, pg_proven 200fb4f, Postgres 18.7, 300,000 Cohere rows, 4 CPUs, 8
clients (32 in P3) for 60 s, `max_pred_locks_per_transaction = 1024` (2048 in P4), a fresh table
and index for each run, 2 runs. proven at `proven.recall = 0.95` (0.99 in P3), HNSW at
`ef_search` 40 (200 in P3). Failed transactions were not retried, except in P3 (insert-if-absent,
retried until commit). Rates are per second; "writes" are transactions with an INSERT.

| Part | Index | Level | Writes/s | Writes failed | Reads/s | Reads failed | Recall@10 | p99 ms |
|---|---|---|---|---|---|---|---|---|
| P1: half the transactions only search | proven | SERIALIZABLE | 507, 515 | 2.9%, 2.7% | 513, 521 | 0.1%, 0.2% | 0.983 | 21.8, 21.0 |
| | proven | READ COMMITTED | 470, 453 | | 466, 451 | | 0.983 | 21.5, 21.2 |
| | HNSW | SERIALIZABLE | 177, 168 | 59.5%, 59.8% | 428, 406 | 0, 0 | 0.906 to 0.910 | 24.6, 26.6 |
| | HNSW | READ COMMITTED | 392, 409 | | 388, 406 | | 0.907 to 0.914 | 30.5, 29.4 |
| P2: three searches, then an insert | proven | SERIALIZABLE | 198, 251 | 49.6%, 50.0% | | | 0.981 to 0.984 | 42.6, 31.7 |
| | proven | READ COMMITTED | 495, 595 | | | | 0.983 | 39.0, 28.4 |
| | HNSW | SERIALIZABLE | 75, 76 | 82.1%, 82.2% | | | 0.909 to 0.914 | 32.2, 33.3 |
| | HNSW | READ COMMITTED | 338, 343 | | | | 0.912 | 45.8, 43.2 |
| P4: P2 with a pool of 2048 | proven | SERIALIZABLE | 321, 308 | 22.2%, 22.7% | | | 0.982 to 0.983 | 37.2, 39.0 |

What we see in P1 and P2:
- With half the transactions only searching, proven under SERIALIZABLE lost 2.7% to 2.9% of its
  writes and 0.1% to 0.2% of its reads, and committed as many a second as at READ COMMITTED (more,
  within the 24% that runs of one setting differ here: P78). HNSW, which locks the whole index for
  each scan, lost 60% of its writes; none of its reads failed. Its reads were not slowed: under
  SERIALIZABLE its writers failed early, and its reads committed as many a second as at READ
  COMMITTED or more (428 and 406, against 388 and 406).
- Three searches a transaction cost proven half its transactions at the README's setting (1024).
  A search at recall 0.95 takes 257 page locks (256 lists and the lock for rows farther out than
  every row), and a transaction may hold 511 on one index: the first search fits, the second fits
  with a few group locks, and the third has no room even for groups. It then locks the whole index,
  and pg_proven logs its WARNING (P78's 54bc2c9). Postgres can promote page locks only to a lock of
  the whole relation, so a later search cannot give back the list locks of an earlier one. (The
  lock counts that `serial.py` logs come from transactions of one search, so they show 256 lists
  and no lock of the whole index in P2 as well.) HNSW lost 82%.
- With a pool of 2048 (1,023 page locks on one index), no search locked the whole index and no
  WARNING was logged: 321 and 308 a second with 22% failed, about 59% of READ COMMITTED's commits.
  The rest of the failures are true conflicts: each transaction locks three searches' lists.
- The pool costs shared memory: `postgres -C shared_memory_size` with 100 connections and 128 MB of
  shared buffers gives 150 MB at 64, 183 at 1024, 217 at 2048 and 287 at 4096; about 34 MB for each
  1024. The README now says to allow about two locks a list for every search of one index in a
  transaction.

**Insert-if-absent at recall 0.99 with 32 clients (P3).** As set O (P78; each vector handed to two
clients in a row, retries until commit), with 32 clients on 4 CPUs and `RECALL=0.99`, `EF=200`:

| Index | Recall@10 | Commits/s | Failed (40001) | Retries a commit | p99 ms | Retrying at the stop (longest) | Duplicates (anomalies) |
|---|---|---|---|---|---|---|---|
| proven | 0.9945 | 358, 339 | 41.0%, 40.9% | 0.70, 0.69 | 254, 272 | 11 (143 ms), 14 (180 ms) | 0, 0 |
| HNSW | 0.973, 0.975 | 99, 94 | 81.7%, 82.0% | 4.46, 4.56 | 2,012, 2,354 | 30 (2,395 ms), 29 (1,432 ms) | 38, 38 (38, 37) |

proven's searches each locked 462 lists and one group (10.9% of the lists), never the whole
index. HNSW made duplicates here too: 38 in each run, all but one from two transactions that ran
together (P78's fault in Postgres). With 32 clients the duplicates were fewer than with 8 (about
1,000 a minute in set O) because HNSW committed less: most of its transactions failed and ran
again, and a retried search finds the copy.

**A rebuild beside serializable writers (pg_proven e68bf6e: `tests/once.py` Z8).** During REINDEX
CONCURRENTLY a search reads the index that is valid when it plans, and an insert files its row in
both indexes until Postgres marks the old one dead; Postgres then moves the old index's predicate
locks to the table (`TransferPredicateLocksToHeapRelation` in `index_concurrently_set_dead`,
`src/backend/catalog/index.c`). Z8 makes the two indexes meet: T0 (REPEATABLE READ) holds a
snapshot, so REINDEX waits after it has validated the new index ("waiting for old snapshots"). T1
(SERIALIZABLE) searches for a vector not in the table there, on the old index (9 page locks). T0
commits; REINDEX swaps the indexes and waits for T1 ("waiting for readers before marking dead").
T2 searches for the vector on the new index (9 page locks), inserts it and commits; T1 inserts it.
T1 failed with 40001, the vector had one row, and REINDEX finished with one index, in 4 runs of 4.
pg_proven's automatic rebuild runs REINDEX CONCURRENTLY, so it takes the same path; it was not
tested under load.

**Insert-if-absent with skewed tenants, and with 64 clients (set Q, pg_proven e68bf6e).** As set O,
recall 0.95, retries until commit, 2 runs. Q1: 100 tenants of unequal size (weight 1 / (t + 1), as
P77), 8 clients, proven with the tenant in the index against HNSW with one partition a tenant. Q2:
no tenants, 64 clients on 4 CPUs, proven against HNSW at `ef_search` 40.

| Set | Index | Recall@10 | Commits/s | Failed (40001) | Retries a commit | p99 ms | Retrying at the stop (longest) | Duplicates (anomalies) |
|---|---|---|---|---|---|---|---|---|
| Q1 | proven, `tenant` in the index | 0.980 | 568, 683 | 33.3%, 33.8% | 0.50, 0.51 | 37.5, 34.0 | 3 (37 ms), 2 (23 ms) | 0, 0 |
| | HNSW, a partition a tenant | 0.993 | 595, 573 | 32.7%, 32.5% | 0.49, 0.48 | 34.8, 35.6 | 3 (19 ms), 4 (25 ms) | 2,125, 2,077 (1,991, 1,956) |
| Q2 | proven | 0.982 | 349, 352 | 38.6%, 39.1% | 0.63, 0.64 | 475, 474 | 31 (473 ms), 31 (373 ms) | 0, 0 |
| | HNSW | 0.911, 0.907 | 88, 90 | 83.4%, 83.3% | 5.04, 5.00 | 3,622, 3,719 | 54 (4,894 ms), 58 (3,151 ms) | 11, 9 (11, 6) |

- With skewed tenants, HNSW on partitions committed as many transactions a second as proven, at a
  higher recall (0.993 against 0.980: a small graph a tenant), and made about 2,100 duplicates a
  minute, 94% of them from two transactions that ran together. proven locked one value a search
  (its tenant) and made none.
- With 64 clients on 4 CPUs, proven committed about 4 times as many transactions a second as HNSW,
  at a higher recall, with an eighth of the retries, and no duplicates. 64 clients share 4 CPUs:
  proven's p99 was 475 ms, HNSW's 3.6 s with 5 retries a commit.

**Not done.**
- SP-GiST, BRIN, `contrib/bloom` and vchordg (P78): not tested, not reported upstream.

## P80. Red-team round 9: a fold that sealed damaged bytes, hidden rows past the widening cap, a format 4 index under SERIALIZABLE, and ten claims narrowed (2026-12-09)

**The question.** Round 9 gave sub-agents the code and the reports, and asked for the strongest
objections a buyer could still raise: claims the data does not hold, and faults argued from the
code. We checked each one. Four were faults in pg_proven; ten were claims that said more than the
data.

**R1: a fold sealed damaged bytes under a new checksum (fixed, pg_proven 181abd9).** A backend maps
a cache file once, and maps a file the server noted as sound without reading it (P71). A fold
copies the mapped cache it folds from into the next fold's file and seals that file with a new
checksum, and it did not check the source. So bytes damaged under the file system after the map
went into the next file, and every later check passed them. once.py V3 shows it: a backend maps
the cache (a search), 500 rows go in, 1 MiB in the middle of the 13 MB file is inverted (its
modification time put back), and `proven_fold` runs in that backend. On 181abd9's parent the fold
succeeded, the new file passed its checksum, and `proven_verify` found 41 of 100 exact answers
wrong (2 of 40 queries differed in new backends). Now `write_fold` reads its source whole and
checks the trailer's checksum first (`Mapped::sound`); a source that fails is removed and counted
as damaged, and the fold fails with an error. V3: the fold refused, the file was removed, 0 of 40
queries differed, the next fold folded the 500 rows, and `proven_verify` found the cache sound
with 0 of 100 answers wrong. Cost: one more read of the cache a fold. The checksum reads 5.06 GB/s
from memory here (1 GiB, best of 5), so about 1.4 s for Cohere 10M's 7.1 GB cache, against about
30 s for the fold with the cache out of memory (P38); our estimate, not timed in a fold.

**R2: hidden rows past the widening cap (fixed, 181abd9).** A search of some lists checks that the
rows it keeps nearest are visible, and keeps one more row for each it cannot see (P72). It did so
four times at most, to k * 100 rows. once.py H2 (f): a second transaction inserts 1,000 copies of
the query and stays open, then a committed copy goes in; a search of 8 lists with LIMIT 1 missed
the committed copy in 1 of 10 queries. The first search kept 16 of the 1,001 tied rows, and later
searches drop rows whose bound is below a value already handed out. The search now widens until
enough rows are visible, at last to every row of its lists and then of more lists. H2: (f) 0 of
10 missed; (g) 1,000 rows near the query in an open transaction and (h) 1,000 near rows deleted
under an older snapshot changed no LIMIT 10 answer at the defaults, before or after. H1 passes. A
search with no hidden rows does the same work as before.

**R3: no directory sync after a rename (changed, not testable here).** A cache file was synced
before its rename, but not its directory after, so an OS crash could lose the name. Since 181abd9
`TempFile::publish` and `name_cache` sync the directory, as Postgres's `durable_rename` does (best
effort: a failure is logged). A lost name costs a fold forward or a rebuild from the table, not a
wrong answer. No test here crashes the OS or cuts the power.

**R4: a format 4 index under SERIALIZABLE (fixed, pg_proven 4cf1a30).** Under SERIALIZABLE an
insert checks the lock of its row's list, and also the target for rows farther out when its row
lies farther out than every built row (P75). A format 5 index takes that bound from its model. A
format 4 index (`codes_in_pages`) keeps no model apart, so its inserts had no bound and checked the
target for rows farther out for every row. Each search of some lists locks that target, so each
insert conflicted with each search beside it. once.py Z9 (Z1 on a format 4 index): two writers far
apart gave ['commit', '40001']. Now an insert into a format 4 index reads the bound from the
header of the built segment in the pages (word 17), once per backend per build, if the header
counts the build's rows. Z9: both writers commit; Z1 to Z8 pass. `lab/vec/serial.py` (300,000
rows, 8 clients, 60 s, `proven.recall = 0.95`, a pool of 1024), the two builds in turn (new, old,
new, old): 4cf1a30 committed 852 and 835 a second with 5.2% failed; 181abd9 267 and 287 with
65.6% and 65.5% failed. Recall was 0.982 to 0.983, and each search held 257 page locks and no
lock of the whole index. A format 5 index gave 833 and 4.9% (P75). At READ COMMITTED the builds
ran in both orders: old first, 892 (old) and 783 (new); new first, 850 (new) and 784 (old). The
second run of each pair was the slower, so the build makes no difference there beyond the spread
between runs. The first run on 4cf1a30, not in turn, gave 193 a second with p99 620 ms under
SERIALIZABLE (5.0% failed), and 732 at READ COMMITTED; every phase of both was slower, and a run of
the old build minutes before gave 306 and 1,122. We did not find the cause. No run in turn
repeated it, and log.tsv keeps it.

**Ten claims narrowed** (REPORT a10aed6, pg_proven README 40648e7):
- README opening: "did on every query tested" now says "on the current build with a sound cache
  file", and names the earlier builds' wrong rows (`@>` filters, P53; a crash between a fold's two
  writes; a damaged cache, P71 and this entry).
- "Concurrency" (REPORT): the 64- and 256-connection figures mixed sessions. They now come from one
  run of the three engines in turn (log.tsv rows 6152 to 6163): proven 7,474 and 6,577 queries/s,
  HNSW 1,971 and 1,602, VectorChord 2,209 and 1,733 (recall 0.971, 0.968, 0.932); p99 at 256: 119,
  590 and 526 ms.
- "Crash safe": the tests stop Postgres (a kill, or `pg_ctl -m immediate` 20 s into writes) and
  keep the OS page cache. An OS crash or a power loss was not tested.
- "Damaged index": the verify interval bounds the window only since a fold stopped sealing damaged
  bytes (R1). The tests damage the file through a second mapping, which changes its ctime; damage
  below the file system that leaves the metadata as it was was not tested.
- "Index too big": the 3-minute rebuild at 10M was measured with the CPU otherwise idle; under
  query load at 300,000 rows it took 30 s against 3.5 s idle (P74); not measured under load at 10M.
- "Disk fills": VectorChord at `probes` of every list and `epsilon` 4 differed in 5 of 20 queries
  right after its build, before the disk filled: it is not exact at those settings.
- The ampredlocks paragraph: the missed conflict was seen with HNSW, IVFFlat and vchordrq, and is
  inferred from the code for SP-GiST, BRIN, bloom and vchordg.
- "Room for many such searches": a pool of 1024 has room for one search at recall 0.95 a
  transaction on one index (257 locks of 511); three need 2048 (P79).
- "SERIALIZABLE": the HNSW run at 183 commits/s and 68.0% failed had Postgres's default pool of 64
  (log.tsv 6199), and was not rerun at 1024 with that mix.

**The suite.** `tests/once.py` on 181abd9: 98 checks passed and W2 failed, as the disk was full
(ENOSPC while it wrote a build's temporary file); with a stopped cluster removed, W2 alone passed
its 6 checks. On 4cf1a30, the whole suite at once: 71 tests, 103 checks, all passed, Z9 among them.

**Not done.** No test crashes the OS or cuts the power, so R3 is untested. R1's cost at 10M is an
estimate from the checksum's speed in memory, not a timed fold. Damage below the file system that
leaves the file's metadata as it was is not tested; this host has loop devices, so it can be. The
format 4 runs are at 300,000 rows only. From the round's list, these remain: serializable load
with writes near the searched vector and with REINDEX CONCURRENTLY during the run; the 1M
scorecard, robust.py and once.py on one pinned commit; five interleaved repeats; the bytes folds
write in 30 minutes of steady writes at 800,000 rows; a standby's REINDEX at 500,000 rows under
load; pg_upgrade and a downgrade across two commits. Not possible here: 10M under load (disk),
Postgres 16 (this host has 18.7 only), a power loss, outside review.

## P81. SERIALIZABLE with writes beside the search, and a REINDEX CONCURRENTLY under the load (2026-12-09)

**The question.** Round 9 (P80) said that `lab/vec/serial.py` favours per-list locks. Each
transaction inserts a row unrelated to its search, so the row seldom lands in a list that another
search read. It also said that no test ran a rebuild beside serializable writers.

**Writes beside the search.** `MODE=near`: each transaction's new row is its own query plus a
random vector a tenth of the query's length (a cosine distance of about 0.005). The row then lands
where its own search read, and where searches for nearby queries read. 300,000 Cohere rows, 8
clients, 60 s, a pool of 1024, pg_proven 4cf1a30, one run of each:

| Index | Recall@10 | SERIALIZABLE: commits/s | Failed (40001) | READ COMMITTED: commits/s |
|---|---|---|---|---|
| proven, `proven.recall = 0.95` | 0.993 | 632 | 8.5% | 621 |
| HNSW, `ef_search = 40` | 0.949, 0.972 | 194 | 69.4% | 547 |

- proven's failed share rose from about 5% with unrelated rows (P75, P80) to 8.5%. Its commits a
  second fell at both levels: to 632 under SERIALIZABLE (833 to 951 with unrelated rows) and to
  621 at READ COMMITTED (990). So the fall is the cost of the rows, not of the locks. The rows
  crowd the lists that the queries read: the median insert took 2.8 and 3.9 ms (1.5 to 1.8 ms with
  unrelated rows), and the median search 4.8 and 5.2 ms (3.4 to 4.2).
- HNSW failed as often as with unrelated rows (68.0%, P75): it locks the whole index for each
  search either way. SERIALIZABLE kept 35% of its READ COMMITTED commits.
- READ COMMITTED ran second, and the second run of a pair was the slower one in P80, so proven's
  621 against 632 does not show that SERIALIZABLE costs nothing here.
- Recall is measured after each run against a sequential scan of the table as it then is. The
  recall's queries come from the same 10,000 query vectors as the transactions', so rows were
  inserted near them; this raised proven's recall to 0.993 (0.982 with unrelated rows). HNSW's
  recall after its two runs differed (0.949 and 0.972).

**A REINDEX CONCURRENTLY under the load.** `REINDEX_AT=20`: 20 s into a 90-s run of plain mode, a
separate connection runs `REINDEX INDEX CONCURRENTLY` on the index, with the
`maintenance_work_mem` of the index's own build (2 GB for HNSW).
- proven: 741 commits a second, 4.9% failed, no other error, p99 24 ms. The REINDEX took 41.4 s
  (the build took 18 s with nothing else running) and ended within the run.
- HNSW: 145 a second, 65.6% failed, no other error. The REINDEX took 189.5 s (98 s for the build)
  and ended after the clients stopped. A first run without the memory setting took 444 s: a fault
  of the harness, fixed; log.tsv keeps both rows.
- That an insert-if-absent cannot make two rows across the swap is `tests/once.py` Z8 (P78).

**Not done.** One run of each. pg_proven's automatic rebuild beside serializable writers (it runs
the same REINDEX CONCURRENTLY from a worker). Writes beside the search with tenants, at recall
0.99, or for VectorChord and IVFFlat.

## P82. The pinned build 4cf1a30: the 1M scorecard, and upgrades and downgrades across builds (2026-12-09)

**The question.** Round 9 (P80) said that the headline numbers come from builds older than the
one under review, and that nothing shows an index surviving a change of build in either
direction. This entry measures pg_proven 4cf1a30, the build P80 and P81 tested.

**Cohere 1M, proven alone.** In pg-fold, its index rebuilt by 4cf1a30 (REINDEX, 184 s). The
other engines' Cohere 1M indexes were dropped from this cluster earlier to make room on the disk.
A new HNSW index on the `vector` column needs about 3 GB more than the 5.5 GB free can safely
give: set T began that build by accident (`pgbench.py` builds a missing index) and was stopped
before it wrote any row. The sweep matches the one of 2026-12-03 within run-to-run noise: recall
is 0.0004 higher at each setting, and the medians move both ways (`proven.recall = 0.99`: 0.9948
in 1.45 ms, against 0.9944 in 1.49 ms then).

**8 clients, two builds in turn.** One 8-client measurement runs 300 queries a client, under a
second, and the first gave 2,707 queries/s against the headline's 3,248. Set T3 installed
4cf1a30 and 181abd9 (the last code before R4) in turn, ABBAAB, five runs at `probes = 1024` each
time, on the same index:

| Block | Build | Mean queries/s | Range |
|---|---|---|---|
| 1 | 4cf1a30 | 2,618 | 2,455 to 2,849 |
| 2 | 181abd9 | 2,665 | 2,558 to 2,850 |
| 3 | 181abd9 | 2,806 | 2,656 to 3,017 |
| 4 | 4cf1a30 | 2,743 | 2,518 to 2,949 |
| 5 | 4cf1a30 | 3,228 | 3,010 to 3,335 |
| 6 | 181abd9 | 3,230 | 2,952 to 3,454 |

- Over 15 runs each: 2,863 (4cf1a30) and 2,900 (181abd9), a difference of 1.3%. Within a pair
  the two builds differ by 2% at most; from the first block to the last, both rose by 23%. The
  machine's speed changed during the 4 minutes, and the build did not.
- In the last two blocks both builds reach the headline (3,248). HNSW's 839 was not measured
  again.
- Each install also ran GloVe 1M at `proven.recall = 0.99` once: 4.49, 4.46, 4.30, 4.41, 3.87 and
  3.77 ms in the order above. The builds are even, and the times fall with the machine's.

**GloVe 1M, three engines in turn.** On `glove_1m_h` (`halfvec`), where all three indexes exist,
the proven index rebuilt by 4cf1a30 (52 s), 500 queries:

| Recall | proven | HNSW | VectorChord |
|---|---|---|---|
| ~0.87 | 0.8686 in 1.50 ms | 0.8690 in 10.2 ms | 0.8852 in 7.81 ms |
| ~0.91 to 0.93 | 0.9136 in 1.86 ms | 0.9100 in 18.8 ms | 0.9278 in 11.9 ms |
| ~0.95 to 0.96 | 0.9542 in 2.96 ms | not reached (0.9296 in 29.3 ms) | 0.9640 in 20.6 ms |
| ~0.99 | 0.9882 in 5.34 ms | not reached | not reached |

- Each engine was slower than on 2026-12-07 at the same settings: HNSW by 1.30 to 1.34 times,
  VectorChord by 1.27 to 1.36, proven by 1.27 to 1.54. HNSW and VectorChord did not change, so
  the machine was slower. proven's ratio to HNSW was 6.8 times at 0.87 (7.6 then) and 10.1 at
  0.91 (9.8 then).
- proven's 5.34 ms at 0.99 is its largest slowdown. In set T3 a few minutes later the same
  setting took 3.77 to 4.49 ms on both builds.

**Upgrades and downgrades across builds.** `lab/vec/compat.py` copies one Postgres 18 install
twice and puts pg_proven b3a0f16 (2026-12-08) in one copy and 4cf1a30 in the other, 46 commits
apart. One cluster then runs under each in turn:
- P0, b3a0f16: indexes on a5 (`vector`, format 5) and a4 (`halfvec`, format 4,
  `codes_in_pages = true`), filter column `t`.
- P1, 4cf1a30 (a library swap): a5 and a4 read; indexes on b5 and b4 built.
- P2, b3a0f16 again (a downgrade): all four read.
- P3: `pg_upgrade --link` from P2's cluster to a new cluster under 4cf1a30.

Each table starts with 50,000 rows of Cohere 1M and gets 3,000 more in each phase (100 a
statement), then `proven_fold`. Before and after the inserts, 20 queries with and without
`WHERE t = 3`: the index's top 10 at `proven.recall = 1` against a sequential scan's, by
distance, and recall at 0.95.

- In all 4 phases, every index's 40 exact searches matched the sequential scan, before and after
  the inserts and fold: 0 differences in 28 checks of 40 (14 index-phases, before and after). No
  server log had a crash. No index needed a REINDEX. Recall at 0.95 was 0.9625 to 0.9775
  throughout.
- `pg_upgrade` does not carry the cache files. A format 4 index makes its file from its pages at
  its first search. A format 5 index makes it from the table in a background worker, and the
  planner leaves the index out until then: 2 of the first 80 searches of a5 and of b5 were
  planned without it, and their answers, from the table, were exact. A first run of the test
  stopped at such a plan; the check now counts those plans and compares their answers.
- `proven_verify` failed in P1 and P3: `function proven_check_cache(regclass) does not exist`. A
  library swap does not change the catalog, and both builds say 0.3.0, so `ALTER EXTENSION
  pg_proven UPDATE` has nothing to do. The real b3a0f16 catalog had neither function
  (`proven_verify` came in 7e183f1, `proven_check_cache` in 2dd95bb, `proven_recalibrate` also
  after b3a0f16). The test's old catalog is the 4cf1a30 SQL less the one C function that b3a0f16
  lacks, so it has 4cf1a30's `proven_verify`, which calls the missing function. The true symptom
  would be that `proven_verify` does not exist. Either way, functions added within one version
  reach a database only by a new version with an update script. 0.3.0 is not released (`main` is
  at 0.2.0), so a release of it fixes this; the README now says so.

**robust.py on 4cf1a30.** Every test passed on Cohere 100k (pg-sb, Postgres 18.7). The first run
used 120 s of writers, as before, and passed `setup`, `exact`, `mvcc` and `concurrent`: 397,241
inserts, 132,759 updates and 131,971 deletes, 0 errors, 0 differences in 292 reader checks, after
the writers and after VACUUM. With 120 s of writers, `approx` and then `replica` (a copy of the
primary) would not fit on the disk, so the rest ran with `ROBUST_LOAD_S=40`, a new setting for the
writers' time:

- `approx`: 93,414 inserts, 31,169 updates and 30,769 deletes in 40 s, 12 folds; 0 invalid rows
  in 645 checks; recall 0.9935 before, 0.9914 during and 0.9880 after the writers.
- `crash` (the server killed during inserts), the three `cache` tests (cache file deleted, 64 KiB
  of it zeroed, a fold killed), `replica` (before and after two folds on the primary), `promote`,
  `dump` (restore 39.7 s), `partition` (4 partitions, Merge Append), `files` and `checksql`: 0
  differences from a sequential scan in each.

The disk filled during the first `dump`: `pg_restore` made a second copy of the table beside the
primary and the stopped standby. A parallel worker of the primary-key build hit a PANIC when it
could not write WAL, and the server restarted. We removed the standby's copy, capped the test
server's WAL at 512 MB, and ran `dump`, `partition`, `files` and `checksql` again, in two steps.
This was the test's disk, not pg_proven.

**A Postgres 18 fault the run found.** After that PANIC, robust.py asked for a fast shutdown 88 ms
after the postmaster began its crash restart. The postmaster never exited: it stayed in
`PM_WAIT_BACKENDS` with `FatalError` set, with only the checkpointer and three I/O workers left.
The cause is in the postmaster. With `FatalError` set, that state waits for the checkpointer and
I/O workers to exit, and the fast shutdown sends them SIGTERM, which both ignore
(`checkpointer.c`, `method_worker.c`). `FatalError` is cleared when the startup process signals
that redo started, but the postmaster ignores that signal once a shutdown is requested. So a fast
shutdown sent between "all server processes terminated; reinitializing" and "redo starts" (about
300 ms here) never ends; `pg_ctl stop -m fast` times out, and only `-m immediate` stops the
server. `lab/vec/pg18-shutdown-hang.sh` reproduces it on Postgres 18.7 with no extension: 3 runs of
3 hung, and 1 more with `io_method = sync` (then the checkpointer alone is left). A fast shutdown
sent after "redo starts" ended in 3 s. A tool that stops a server soon after it crashes (a
failover manager, a service manager) can hit this window. It affects every index type equally. We
did not report it upstream.

**Not done.** HNSW, VectorChord and PRISM on Cohere 1M with 4cf1a30 (their indexes are not on
this disk). `inserts.py` on Cohere 1M (it copies the 1M table). A primary and a standby on
different builds at once. A downgrade to the 0.2.0 library (the README says a format 5 index
stops with an ERROR that says to REINDEX it). One run of compat.py at 50,000 rows.

## P83. Damage below the file system: cache files and an HNSW index on a damaged device (2026-12-09)

**The question.** REPORT row 99 said that damage below the file system had not been tested: bytes
that change on the device while the file's times, size and inode stay as they were (bad media, a
lost or misdirected write, a fault in a layer below). pg_proven checks a cache file whole when a
server first maps it, then trusts any file with the same device, inode, size, times and checksum.
Postgres checks each index page against its data checksum when the page is read into
shared_buffers. What does each return when the device changes under it?

**Method.** `lab/vec/below.py`, on pg-sb (Postgres 18.7, pg_proven 4cf1a30, data checksums on, as
`initdb` makes them in 18). An ext4 file system on a loop device holds `proven.cache_dir` and a
tablespace. Three tables of 50,000 rows of Cohere (768 dimensions, cosine): `p5` with a proven
index (format 5), `p4` with one with `codes_in_pages = true` (format 4), and `h` with an HNSW index
(m 16, ef_construction 64) in the tablespace. The test finds an index's file (the cache file
`proven_check_cache` names, or the HNSW relation file), maps its middle 1 MiB to device blocks
(`filefrag`), checks that the device holds the file's bytes there, and inverts them through
`/dev/loop0`. The file's inode, size, mtime and ctime were the same before and after, each time.
Each check runs 220 searches (20 dataset queries and 200 rows' own vectors, top 10) by the index
and by a sequential scan in one snapshot, at `proven.recall = 1` or `hnsw.ef_search = 400`, and
counts the searches whose answers differ, those that raised an error, and those not planned on the
index.

- **live** (proven only): the server runs; no backend maps the file (checked in `/proc/*/maps`);
  the page cache is dropped, so the next read of the file gets the device's bytes (checked through
  the file).
- **restart**: the server is stopped, the device damaged, the file system mounted again, the
  server started.

| index | case | step | differ (of 220) | errors | not by index |
|---|---|---|---|---|---|
| p5 | - | before damage | 0 | 0 | 0 |
| p4 | - | before damage | 0 | 0 | 0 |
| HNSW | - | before damage | 6 | 0 | 0 |
| p5 | live | after damage | **43** | 0 | 0 |
| p5 | live | after `proven_verify` | 0 | 0 | 0 |
| p4 | live | after damage | **43** | 0 | 0 |
| p4 | live | after `proven_verify` | 0 | 0 | 0 |
| p5 | restart | first searches | 0 | 0 | 0 |
| p4 | restart | first searches | 0 | 0 | 0 |
| HNSW | restart | first searches | 0 | **220** | 0 |

- With the server running, both proven indexes returned wrong rows for 43 of 220 exact searches,
  with no error and no log line. The server had noted each file as sound, its metadata did not
  change, and the backends that mapped it again trusted it. This is the window REPORT row 99
  names, now measured.
- `proven_verify` found the damage in under 0.1 s (`cache file` false). The next search removed
  the file and had the cache made again; the check after that gave 0 differences (one check of
  about 60 s for p4, two for p5).
- After a restart, a new server reads each file whole at its first map: the first search found the
  damage, removed the file and had it made again from the table, and answered from the table
  meanwhile. 0 of 220 differed, for both formats.
- HNSW is approximate (6 of 220 differ before any damage, at ef_search 400). After the restart,
  every one of its 220 searches failed: `invalid page in block 12508 of relation ...`. Data
  checksums turned the damage into errors, not wrong rows; the index stays unusable until a
  REINDEX. HNSW was not tested live: its pages stay in shared_buffers until evicted, and only then
  are read and checked again.

**A cheap fix that does not work.** A backend could check each unit of the cache (a list's sketch,
a row's codes) at its first use and trust it until its process takes a page fault: a page evicted
from the page cache is unmapped from every process, so its next use faults. On Cohere 1M (pg-fold),
one warm backend's page faults per search, from `/proc/<pid>/stat`: at recall 0.95, all 300
searches took minor faults (median 60, at most 115) and 1 a major fault; at recall 1, 291 of 300
(median 6). A backend keeps mapping pages it had not touched before, so every search would check
everything. And another process (a base backup's read, the kernel's read-ahead for another
backend) can bring a page back from the device without a fault in this one. Linux fs-verity checks
each page as it comes from the device, but needs the file system's support (this kernel has
`CONFIG_FS_VERITY` unset), and a failed page reaches a mapped reader as SIGBUS.

**Next.** A check of every unit a search reads, against checksums stored in the cache, at each
read: what Postgres does for a page read into shared_buffers, and also for bytes read from memory.
A sub-agent is measuring its cost in the kernel (proven, branch `read-checks` from the commit
pg_proven pins) on Cohere 1M.

**Not done.** HNSW with data checksums off (Postgres 17 and earlier make clusters without them
unless `initdb -k`). VectorChord. Damage to the table's heap, which data checksums cover for every
index alike.

## P84. Read checks: each unit a search reads is checked as it is read (2026-12-10)

**The question.** P83 found that damage below the file system, while the server runs, gave wrong
rows with no error: 43 of 220 exact searches, for both formats. Postgres checks an index page
each time the page comes into shared_buffers. Can pg_proven check what each search reads, at
each read, and at what cost?

**What is checked.** The kernel (proven, PR branch, now at 6a8c8c5) stores a checksum for each
unit of the cache, in a new layout, PROVEN07:
- each row's codes at each level, and the copies of rows;
- each list's sketch blocks and its offsets;
- the centres, the model (mean, steps, basis), and the ids.

A unit's sum h is Σ m_p·s_p mod 2^64 over its 32-bit words. Here s_p = lo + 45·hi, from the
word's signed 16-bit halves (what `vpdpwssd` and `vpmaddwd` compute), and the m_p are distinct
primes between 2^30 and 2^31. A group of units read together (a list's rows at one level, its
sketch blocks, the centres) is checked by A = Σ h_u and B = Σ u·h_u, where u is the unit's place.
The scan kernels add the sums from the registers their loads filled, with 32-bit accumulators for
32 units at a time, and check them before what they read decides anything. Sketch blocks are
summed right after their sweep, while still in the CPU cache. A list's offsets are checked once
a search.

What the sums catch:
- every 1- and 2-bit error in a group;
- 1 to 4 flips within one word;
- the same or opposite flips at one place of two rows;
- two rows swapped, unless the rows differ only in words whose lanes are equal (then the swap
  is always missed).

Random damage over two or more words is missed about 1 time in 2^43 or less. A word replaced by
random bits keeps its lane about 1 time in 2^21.5. For comparison, a Postgres page checksum has 16
bits. CRCs were the first design: they cost 29% to 64% at 64 to 256 lists and 116% exact, so the
sums replaced them.

**What pg_proven does on damage** (commits d20a984, 6c2544f, 461b776, 9ed966d):
- An ordered search, a `==>` query and a filter-only bitmap scan that read damaged bytes write a
  WARNING ("proven: a search of the index's cache read damaged bytes (...): the query reads the
  table instead, and the cache is made again"), remove the file, and answer from the table under
  the scan's snapshot.
- A filter-only scan (filter quals and no `==>` query) reads every row's id. It checks the whole
  ids section first.
- An insert into a format 4 index encodes with a copy of the model, checked after the copy.
- A build checks the cache it has just written.
- `WITH (read_checks = false)` builds the earlier layout, PROVEN06, with no per-read checks and no
  per-read cost. Earlier builds can read it. The cache is still checked whole when a server maps
  it, and by `proven_verify`. Folds keep the build's choice.

**Reviews found one defect in the kernel and one in the column checks.** A sub-agent reviewed
the kernel change for memory safety, overflow, false alarms, missed damage and the proofs:
- Overflow: the largest 32-bit sum is about 2^29.6, below 2^31, safe up to 52 units a chunk.
- False alarms: 222 fuzzed searches on each of 7 shapes gave answers bit for bit the same as the
  CRC build's, with no damage reported.
- Missed damage: 2,800 one-bit flips, 0 wrong answers.
- **The defect:** the cheaper sums changed what kind 2 means and kept its number. A cache from the
  earlier development build still loaded; every search of good bytes reported damage, and
  `reseal` wrote past one section into the next. The kernel now writes kind 3, refuses kinds 1
  and 2 with an error that says to REINDEX, and checks that each check section fits its room
  before it writes any. Kinds 1 and 2 were never released.
- A second review, of the column checks, found that the first fix for the old layout (an ERROR
  that says to REINDEX) also fired on INSERT and VACUUM, and made a format 5 node without a cache
  read the whole table again every few minutes; that a zeroed range covering a column and its
  sums passed; and that damaged column bytes in the pages made a loop of remakes. All three were
  fixed (pg_proven 81f7ac3) and are tested by V9 to V11.

**Tests.** The full once.py suite on pg_proven 81f7ac3 (proven 8b0b3f7): 109 of 110 tests pass.
W2 failed because the disk filled: its part (e) made two tables of 200,000 rows while the ten
tables of its earlier parts were still there, with 3.5 GB free. pg_proven b7f9d90 drops those
tables before part (e). W2 then passed 6 of 6, with 2.7 GB free at the lowest. The first checks of
this entry ran on 9ed966d, 19 of 19: V1 to V8, R1, formats, F1, F4 and Z9.
- V4 to V6: damage in a mapped cache, then searches (formats 5 and 4), a format 4 insert, and
  `==>` queries, from the backend that mapped the file before the damage. Each warns, removes the
  file and answers right.
- V7: the magic after a build and a fold, for read_checks off, on and the default.
- V8: 512 ids each get one bit flipped, so each still names a row a page away. For formats 5 and
  4, a filter-only count warns and is right. The control, `read_checks = false`, counts 1,956 of
  2,000 rows with no warning; a new backend counts 2,000.

Kernel tests on 6a8c8c5: lib 32, exact 23 (1 ignored), four 7, lists_used 1, model 6, review 8,
review_four 22; all pass. On the final build (pg_proven 97e4fb5 on proven 6a8c8c5), 30 targeted
once.py tests pass: V1 to V11, the formats, R1, F1, F4, Z6, Z9, Q2, P6 and both X3 tests.

**The cost.** On Cohere 1M (768 dimensions, cosine), pg-fold (4 cores, 15 GB), on the final
build: pg_proven 97e4fb5 on proven 6a8c8c5.

In the kernel alone, alternated in one process, the checks add 13% to 15% to a search with no
filter: about 0.04 ms at 64 lists and 5.8 ms exact.

In Postgres, `lab/vec/readcost.py` builds the same index twice, `cohere_1m_proven_rc0` with
`read_checks = false` and `_rc1` with the default, and runs 3 rounds in ABBA and BAAB order. One
client, 6 runs a setting, plans checked:

| setting | read_checks off | on | change: median of runs (mean) | recall (both) |
|---|---|---|---|---|
| exact | 41.76 ms | 48.37 ms | +15.8% (+15.1%) | 1.0 |
| 64 lists | 1.019 ms | 1.005 ms | −1.4% (+1.7%) | 0.904 |
| 256 lists | 1.149 ms | 1.169 ms | +1.7% (+4.1%) | 0.9715 |
| recall 0.95 | 1.163 ms | 1.172 ms | +0.8% (−0.9%) | 0.9715 |

`lab/vec/readcost_alt.py` alternates the two indexes 10 times each: 64 lists 0.952 → 0.992 ms
(+4.2%), recall 0.95 1.130 → 1.208 ms (+6.9%). So an approximate search with no filter pays about
0.02 to 0.08 ms for its checks, as in the kernel alone: 2% to 7% of a 1-ms search, less than runs
differ by. An exact search pays about 6.5 ms, 15%.

The exact search itself, 41.8 ms without checks, took 13.0 to 15.4 ms on 2026-12-03. The read
checks do not cause that: rc0 has none. A layout the kernel adopted on 2026-12-06 does (P85).

The first measurement, on the build before (pg_proven 32c62a3, proven 8b0b3f7), gave +9.3%
exact, +22% at 64 lists, +10.7% at 256 lists and +14.7% at recall 0.95. The kernel's checks
without a filter did not change between the two builds, and 22% of 0.89 ms is 0.20 ms, four times
the kernel's own cost. So we take that +22% as variation between runs; the table above replaces
it. At 8 clients on 4 cores, on the build before, the throughput was 3% to 23% lower with checks,
but the build without checks alone ranged from 2,813 to 3,608 queries a second between runs, so
those numbers are noise-bound.

A check of these numbers went wrong first, and the error is worth stating. `lab/vec/readcost_alt.py`
first alternated the two indexes 20 times at 64 lists and at recall 0.95, and found no cost
(+0.3% to +0.4%). A `perf` profile of the same runs found the same functions in the same shares.
But the table also holds `cohere_1m_proven`, pgbench.py's index without read checks, and neither
script checked its plans: the planner read that index in both arms. Its cache also went missing
during those runs, for a reason found below. readcost_alt.py now drops the third index in each run
and stops unless the plan reads the index under test.

The cache is 4.1% larger (633 MB against 608 MB). The index in pages is 35 MB for both. Build
times on the final build: 89.1 s for rc0 (built first) and 72.0 s for rc1.

**A bug the cost runs found: a rolled-back DROP lost the index's cache.** During the runs, the
cache of `_rc1` was made again from the table three times, and `cohere_1m_proven`'s file was
removed, with no warning. Each script began a transaction, dropped the other index, searched, and
rolled back. A backend's first map of a cache sweeps the caches of indexes that are gone, and the
sweep took the transaction's own uncommitted DROP as the index gone: the catalog lookup sees the
DROP, and the lock check after it succeeds, because the transaction holds the lock. So it removed
the file; after the rollback, the index had no cache. A format 5 index then served sequential
scans until a background worker made its cache again from the table (19 to 59 s at 1M rows
here). The answers stayed right. A migration that drops or reindexes an index and then rolls back
hits this, as does a TRUNCATE in a transaction that rolls back. pg_proven 33ab5c0 keeps a file
whose index the backend holds in ACCESS EXCLUSIVE mode (what DROP INDEX, REINDEX, TRUNCATE and SET
TABLESPACE take), except while the transaction commits. once.py X3: before the fix, each of the
three statements lost the file, caused 2 rebuilds and sequential scans; after it, the file stays,
no rebuild follows, every search takes the index, and a committed DROP still removes the file.

**Upgrades.** An earlier build that reads a PROVEN07 cache stops each search with an ERROR ("not a
proven segment, or one from another format version"). It does not crash and gives no wrong rows
(mixed.py). So upgrade standbys before the primary, or build with `read_checks = false` until all
servers run this build.

**Damage below the file system, again.** `lab/vec/below.py` as in P83, on pg-sb with pg_proven
97e4fb5, data checksums on; 1 MiB inverted on the device in the middle of each file, with the
file's inode, size and times unchanged. Searches that differ from a sequential scan in the same
snapshot, of 220:

| index | case | step | differ | errors | not by index | P83, before read checks |
|---|---|---|---|---|---|---|
| p5 | - | before damage | 0 | 0 | 0 | 0 |
| p4 | - | before damage | 0 | 0 | 0 | 0 |
| HNSW | - | before damage | 6 | 0 | 0 | 6 |
| p5 | live | after damage | **0** | 0 | 1 | **43** |
| p5 | live | after `proven_verify` | 0 | 0 | 0 | 0 |
| p4 | live | after damage | **0** | 0 | 0 | **43** |
| p4 | live | after `proven_verify` | 0 | 0 | 0 | 0 |
| p5 | restart | first searches | 0 | 0 | 1 | 0 |
| p4 | restart | first searches | 0 | 0 | 0 | 0 |
| HNSW | restart | first searches | 0 | 220 | 0 | 0 differ, 220 errors |

- With the server running, the first search that read the damaged bytes of each index found
  them: "row 26222 at level 0 does not match its checksum". It wrote the WARNING, removed the
  file and answered from the table. The server log has these two warnings and no others from
  proven. For p5, one search was then planned without the index while its cache was made again.
- `proven_verify` then found the file sound: it was the one made again.
- After a restart, as in P83, a server's first map read each file whole and found the damage.
- HNSW failed all 220 searches after the restart (`invalid page in block 12562`), as in P83.
- The server log has no crash lines.

**Filter columns.** The cache also holds each filter column's values (8 bytes a row) and NULL
bits, after the segment. The kernel's sums did not cover them. A damaged value can only drop a
matching row, never add one: the executor checks each returned row against the query's filter.
But a dropped row is a wrong answer. A second sub-agent added checks for them (pg_proven
1798ec6 and 32c62a3):
- A PROVEN07 cache ends its columns with two 128-byte sums for each column: one of its values
  and one of its NULL bits. Each sum adds eight 32-bit lanes exactly, plus a Fletcher sum of
  those (mod 2^64) over each 32 bytes. Each lane starts from an odd seed made from the column, the
  section and the row count, so zeroed data with its zeroed sums does not pass. It catches every
  1- and 2-bit error, any change confined to two 32-bit words, and two values swapped. A PROVEN06
  cache keeps its layout byte for byte.
- Every pass that reads a column from the map adds what it reads to the sum in the same pass,
  and checks it before it uses the result: the filter bits (AVX2 and plain), the count of
  matching rows for several quals, and an array column's signatures. A fold checks each column
  whole before and after it copies the values. Bits a backend has already computed and keeps
  in its own memory are not checked again.
- On a mismatch the scan warns, removes the file and reads the table, as for other damage.
- Builds 798c198 to 9ed966d (never released) wrote PROVEN07 caches with no column sums, in their
  files and in their pages. The metapage tells those builds apart (their built bytes end with the
  columns), and this build reads their columns without checks, as in a PROVEN06 cache; the kernel
  still checks the rest. A REINDEX gives them sums.
- The column bytes in the index's pages (from which a cache is made again) are checked against
  the build's sums before the cache is used. On a mismatch, a scan or insert of a format 4 index
  gets an ERROR that says the pages are damaged and to REINDEX; VACUUM still runs.

once.py V9 damages the `cat` column under a mapped cache: 398 values changed from 3 to 2, or
4,096 NULL bits set. For formats 5 and 4, a bitmap scan, ordered searches and `==>` queries
from the backend that mapped the file all gave right answers, warned and removed the file. The
control (`read_checks = false`) counted 1,602 of 2,000 rows, and 16 of 20 ordered searches and
8 of 12 `==>` queries differed, with no warning. A zeroed case (a column's values, NULL bits and
sums all zeroed) is caught too; its control counted 0 rows and 20 of 20 searches differed. V10
reads an index of the old layout right after inserts, a fold, deletes with VACUUM and a lost
cache, with no warning. V11 damages the sums the build writes: the first scan warns and answers
right; then format 4 gets the damaged-pages ERROR, format 5 answers from the table, and VACUUM
runs; after a REINDEX both answer by the index.

In a standalone test of the same code on one column of 1M rows, the sum added 0.11 ms (20%) to
an AVX2 pass with the column in the CPU cache and 0.33 ms (30%) with it out. A backend keeps the
bits of its 8 latest sets of quals, so a query whose filter repeats one of them pays nothing.

**Under filters.** In the kernel alone the checks first cost more under a filter. A `perf` profile
of the 1-in-10 case in Postgres, on the build before (2,000 queries a side), put the extra time in
three places: the kernel's checks outside its fused scans (`check::hard3`, a CRC of each list's
offsets, with `dir_unit`, `unit2go` and `read_rows`: about 0.25 ms a query), the fused scans
themselves (about 0.28 ms), and the column sums in pg_proven's filter pass (about 0.11 ms). A
sub-agent cut the kernel's part (proven 6a8c8c5):
- A search under a filter that reads no sketch block checks no list's offsets one by one. The
  offsets section is covered whole by one CRC, checked once a search.
- CRC-32C folds 4 lanes at a time with VPCLMULQDQ for 256 bytes or more.
- A list's copies' offsets are read and checked only when the list has copies.
- An exact search under a filter ranks every centre with the summing kernel when at least 1
  list in 4 holds a kept row.
- The basis is checked 16 rows at a time and rotated while those rows are still in the CPU
  cache.

| kernel alone, filter and setting | before | after |
|---|---|---|
| 1 in 10, recall 0.95 | +17.2% | +6.8% |
| 1 in 10, exact | +31.8% | +21.3% |
| 1 in 100, recall 0.95 | +17.8% | +7.8% |
| 1 in 100, exact | +37.3% | +13.8% |

A review of the five commits found no defect. The CRC folding is tested against a plain CRC at
many lengths, offsets and paths. A new test damages the offsets under a filter and checks that
the search reports it.

In Postgres, `lab/vec/readcost_filt.py` runs the same two indexes, with filter columns
`(id % 100)` and `(id % 10)`, and a filter value drawn at random for each query. Plans checked;
ABBA × 5; 1,000 queries a run (200 for exact). We ran it twice, once with rc0 first in each
block and once with rc1 first (`--first rc1`). Medians of the 20 runs of each index:

| filter, setting | read_checks off | on | change (rc1 first; rc0 first) | recall (both) |
|---|---|---|---|---|
| 1 in 100, recall 0.95 | 2.389 ms | 2.673 ms | +11.9% (+13.0%; +11.3%) | 0.9793 |
| 1 in 10, recall 0.95 | 2.387 ms | 2.655 ms | +11.2% (+10.9%; +11.8%) | 0.9729 |
| 1 in 100, exact | 3.588 ms | 4.421 ms | +23.2% (+21.3%; +23.5%) | 1.0 |

The change for each run of the script is of its means, without the rc0-first run's first block
(see below). On the build before, the same script gave +16.5% and +19.8%, +16.6% and +15.7%, and
+27.9% and +33.7%. So the checks under a filter now cost about 0.27 ms an approximate search and
0.83 ms an exact one. The kernel alone pays about 0.05 ms and 0.21 ms of that.

The rest, about 0.2 ms an approximate search and 0.6 ms an exact one, is spent in Postgres, and
we have not yet placed it. The column sums are not most of it. A backend keeps the filter bits of
its 8 latest sets of quals, so at 1 in 10 about 8 queries in 10 reuse their bits and sum nothing,
and at 1 in 100 about 9 in 10 compute them again; yet the two cost the same.

**Two runs did not count.**
- The first run on the final build ran while a background worker made the cache of the table's
  third index, `cohere_1m_proven`, again from the table. That took 656 s, of which 644 s reading
  the table; on an idle server it took 31.0 s and 17.6 s. Each timed run holds an ACCESS
  EXCLUSIVE lock on the table (from the DROP INDEX it rolls back), and the rebuild reads the table
  in about 92 short transactions, so it could read only between runs. It ended right after the
  last run. We infer this from the times; we did not trace the locks. A rebuild under such a lock
  waits, as any reader of the table does; this is a cost of the benchmark's method, not of the
  product. The run's 108 rows in log.tsv are labeled VOID, and are not used.
- In the next run (rc0 first in each block), the first run of each case, an rc0 run, took 12.6,
  10.0 and 8.8 ms, against 2.2 to 2.6 ms (3.3 to 3.9 ms exact) for rc0's later runs. No
  autovacuum ran then, and the server log is empty for those minutes. On a fresh server, six
  first runs took 2.1 to 2.8 ms (`blk0.py`). So we ran the script again with rc1 first, and give
  each run's change without the block of that slow run. The medians in the table use all 20 runs
  of each index; one slow run does not move a median.

**Not done.** Where the rest of the checks' cost under a filter goes in Postgres. Exact search's
slowdown since 2026-12-03, which the read checks did not cause (P85). HNSW with data checksums off
(Postgres 17 and earlier make clusters without them unless `initdb -k`). VectorChord. Damage to
the table's heap, which data checksums cover for every index alike.

## P85. Exact search on Cohere 1M doubled in time on 2026-12-06: the row-record layout (2026-12-10)

**The question.** P84 measured read checks against an exact search of 41.8 ms on Cohere 1M. The
scorecard gives 15.4 ms (2026-12-03), and 13.0 ms on build 2b958f4 the same evening. Read checks
do not explain this: the 41.8 ms index has none. What made exact search slower, and when?

**The times in Postgres.** Each row is `pgbench.py`'s exact search (`probes = 0`, LIMIT 10) on
Cohere 1M in `log.tsv`, one client, the median of three passes:

| date | build | queries | median |
|---|---|---|---|
| 2026-12-03 13:46 | scorecard | 500 | 15.4 ms |
| 2026-12-03 22:57 | 2b958f4 | 200 | 13.0 ms |
| 2026-12-07 12:21 | | 200 | 32.7 ms |
| 2026-12-09 21:02 | 4cf1a30 (P82) | 500 | 32.9 ms |
| 2026-12-10 11:36 | 97e4fb5, read checks off (P84) | 200 | 39.7 to 42.0 ms |
| 2026-12-10 11:36 | 97e4fb5, read checks on (P84) | 200 | 45.2 to 47.6 ms |

P82 said that the sweep on 4cf1a30 "matches the one of 2026-12-03 within run-to-run noise". That
is true of the approximate settings, whose medians on 2026-12-03 alone differ by up to 47%
between two sweeps (`proven.recall = 0.99`: 1.49 ms at 11:41, 1.02 ms at 13:46). It is not true
of the exact search: 32.9 ms against 15.4 ms, 2.1 times. P82 did not mention that row. We should
have seen it.

**The kernel alone.** `provenlab` searches Cohere 1M in one process, with no Postgres. Exact search
(no list limit, `--tail 1`), 200 queries, the median of 3 passes, on each kernel we kept:

| kernel | date | layout | median |
|---|---|---|---|
| lab of 2026-12-03 | 2026-12-03 | sections | 11.5 ms |
| 195e2d5 | 2026-12-06 16:18 | sections | 14.3 ms |
| a5c93ca | 2026-12-09 | records | 30.8 ms |
| a5c93ca, `--records 0` | 2026-12-09 | sections | 10.7 ms |
| a5c93ca, `--records 1` | 2026-12-09 | records | 26.9 ms |

Each search reads the same rows (1,000,000 at the first level; 39,666 go on to later levels). The
build option alone moves the time 2.5 times.

**The cause.** Kernel commit aef3d3e (2026-12-06 20:28) stores each row's codes for every level
side by side, in one record (608 bytes a row, 633 with read checks), where rows have sketches.
Before it, each level had its own section, and the first level of consecutive rows lay end to end.
The record helps a search under memory pressure: a row's later levels come in one page read
(P40). But an exact search sweeps the first level of every row. In records, each row's first
level (about 144 bytes) lies inside its 608-byte record, so the sweep moves cache lines it does
not use. A `perf` profile
puts 77% of the exact search's time in `scan::first_level` with sections, and 89% with records.

aef3d3e's message, and P40, say that the times in memory are the same. Both measured 40 to 320
lists. A search of few lists reads few rows, and their first levels are a small part of its time.

**When the layout matters.** We built Cohere 1M once in each layout with kernel a5c93ca, saved
both, and searched them in turn (ABBA, two rounds, 200 queries, the median of 3 passes). The
ranges are of the 4 runs a side; recall was the same in each pair, and so were the rows found
(`identical`):

| search | sections | records | records / sections (medians) |
|---|---|---|---|
| tail 0.5, 64 lists | 0.22 to 0.43 ms | 0.21 to 0.32 ms | 0.94 |
| tail 0.5, 256 lists | 0.27 to 0.44 ms | 0.28 to 0.42 ms | 0.96 |
| tail 0.5, 1024 lists | 0.47 to 0.56 ms | 0.45 to 0.57 ms | 0.99 |
| tail 0.5, 4096 lists | 1.18 to 1.28 ms | 1.39 to 1.54 ms | 1.16 |
| tail 0.5, exact | 11.6 to 16.0 ms | 25.2 to 28.5 ms | 2.11 |
| tail 1, 256 lists | 0.69 to 0.94 ms | 1.01 to 1.14 ms | 1.49 |
| tail 1, 1024 lists | 1.68 to 2.24 ms | 2.66 to 2.86 ms | 1.43 |
| tail 1, exact | 11.3 to 13.1 ms | 25.6 to 27.2 ms | 2.13 |

At pg_proven's tail (0.5) and up to 1024 lists, which covers the scorecard's approximate rows, the
two layouts give the same times. Records cost more as a search reads more rows at the first
level: 16% at 4096 lists, and 2.1 times for an exact search. At tail 1 they cost 43% to 49%
already at 256 lists.

**A prefetch does not fix it.** We had the first-level sweep in records ask for the row 16 ahead
(kernel 6a8c8c5, `first_level_with`). Exact search in records took 28.4 to 31.9 ms against 30.5 to
37.4 ms without it, within the runs' range; in sections, 14.3 to 16.8 ms against 17.4 to 17.8 ms.
The sweep in records is limited by memory bandwidth, not by waiting for each line. We did not keep
the change.

**What else it touches.** Any search that sweeps many rows' first levels: exact search, and
searches of many lists at a high tail. Times measured before 2026-12-06 for such searches (the
REPORT scorecard's exact row; the 10M exact search, last measured on the morning of 2026-12-06)
describe the sections layout, not the current build. Searches under memory pressure gain from records (P40).

**Next.** A layout with each row's first level in its own section, as before aef3d3e, and its
later levels in records, as since: the sweep then reads the first level end to end, and a row
read past its sketch still costs one page for its later levels. The read checks must stay where
rows lie in records, and the answers must not change.

## P86. The first level twice: exact search back to 15 ms, with read checks (2026-12-10)

**The change.** P85 found that row records (kernel aef3d3e) made exact search 2.1 times slower:
the sweep of every row's first level read it from inside 608-byte records. A sub-agent changed
the kernel's layout (kernel 762872f). Each row keeps every level in its record, as since
aef3d3e. Each row's first level (its codes and its numbers) is also stored a second time, the
rows side by side, in two sections of its own. A sweep of whole lists reads that copy: an exact
search, one that proves, `within`, and a list read before there is a bar. A row read past its
sketch reads its record, so it still costs one page under memory pressure. The answers are the
same, bit for bit. One checksum covers both copies of a row's first level. The format is
`PROVEN08`, or `PROVEN09` with read checks. This build reads `PROVEN06` and `PROVEN07` caches as
they are, and a fold, a REINDEX or a cache made again writes the new layout.

An earlier attempt (dc7e467) kept the first level only in its own sections and the later levels
in records. Exact search gained, but at pg_proven's tail (0.5) a search under memory pressure
read 57% to 68% more pages, so we did not keep it.

**A review found a gap in the read checks.** A second sub-agent reviewed 762872f. A sweep read
and checked each row's first level in its own sections, but then bounded a row that went past
every level (`bounds`, `spread`, `touch_row`, `first_of`) with the record's copy, which no check
had covered. A damaged byte there could change a row's bounds or drop the row, with no damage
reported. Kernel 593f720 bounds such a row with the copy its batch read and checked. A new test
damages the record's first level of the query's own row (codes, error, half norm, and rho on one
level) on segments of several levels and of one: 42 sweep cases failed on 762872f, and none
fail on 593f720. A search that reads the record (a sparse filter) reports that damage. The
review found no other fault in the build, fold, remake, reseal, offsets or bounds. The kernel's
tests: 103 passed, 0 failed, 1 ignored.

**The kernel alone.** In one process (no Postgres), Cohere 1M, 15,627 lists, read checks on,
PROVEN09 against PROVEN07 searched in turn, median round of 16: an exact search takes 0.42 of
the time on 762872f and 0.45 to 0.52 on 593f720 (the two were the same in runs side by side);
at a tail of 1, 256 and 1,024 lists take 0.83 to 0.86 and 0.70 to 0.76 of the time; at a tail
of 0.5, 64 to 4,096 lists take 0.98 to 1.01. The rows found are identical. Not all in memory
(1,000 lists, 256-bit sketches, 40 to 320 lists), a search at a tail of 0.5 reads the same
4 KiB pages of row data as with PROVEN07, and one at a tail of 1 reads 0.53 to 0.86 times as
many. A build took 30.1 s against 32.1 s, a fold 0.41 s against 0.39 s.

**The cost in bytes.** 144 bytes a row. On Cohere 1M, `cohere_1m_proven_rc0` (two filter
columns, no read checks) went from 624,286,920 bytes (PROVEN06) to 768,286,984 (PROVEN08), and
`cohere_1m_proven` (four filter columns) from 640,536,920 (PROVEN06) to 809,538,328 (PROVEN09:
144 bytes a row for the copy and 25 for the read checks). Without filter columns a row takes
752 bytes (777 with read checks), against 608 (633) before.

**In Postgres.** pg_proven 163ecbd, built on kernel 593f720, on pg-fold (Cohere 1M, `vector`,
cosine, 15,627 lists, 4 cores). REINDEX took 137 s for `cohere_1m_proven`, the first to read
the table after the server started, and 48 s for `cohere_1m_proven_rc0`; we did not find out
why the first took 2.9 times as long. The 1M build has taken 65 to 150 s before.

`pgbench.py`'s sweep, 500 queries, one client, the median of three passes (median / p95):

| setting | 2026-12-03 scorecard | 4cf1a30 (P82, records) | 163ecbd (PROVEN09) |
|---|---|---|---|
| exact | 15.4 / 21.7 ms | 32.9 / 44.8 ms | 15.8 / 29.2 ms |
| 64 lists | 0.799 / 1.06 ms | 0.732 / 1.05 ms | 0.750 / 0.95 ms |
| 256 lists | 0.898 / 1.28 ms | 0.934 / 1.41 ms | 0.870 / 1.24 ms |
| 1,024 lists | 1.181 / 1.73 ms | 1.240 / 1.94 ms | 1.048 / 1.58 ms |
| `proven.recall = 0.95` | 0.730 / 1.08 ms | 0.859 / 1.39 ms | 0.739 / 1.23 ms |
| `proven.recall = 0.99` | 1.017 / 1.58 ms | 1.450 / 2.33 ms | 0.921 / 1.38 ms |

Recall at each setting is that of 4cf1a30 (0.9074, 0.9696, 0.9948, 0.9696, 0.9948). The 2026-12-03
index had no read checks; this one has them. The exact search's p95 is 29.2 ms against 21.7 ms
on 2026-12-03; we have not looked into why.

Searched in turn (`readcost.py --pair`, ABBA, three rounds, 200 queries, the median of three
passes; ranges of the 6 runs a side). The same model in each pair, and the same recall at each
setting:

| search | PROVEN07 (`_rc1`, 97e4fb5) | PROVEN09 (`cohere_1m_proven`) | ratio of medians |
|---|---|---|---|
| exact | 27.6 to 36.9 ms (29.6) | 13.2 to 18.0 ms (15.3) | 0.52 |
| 64 lists, 0.904 | 0.524 to 0.719 ms (0.560) | 0.498 to 0.637 ms (0.508) | 0.91 |
| 256 lists, 0.9715 | 0.574 to 0.825 ms (0.653) | 0.589 to 0.691 ms (0.597) | 0.91 |
| `proven.recall = 0.95`, 0.9715 | 0.621 to 0.849 ms (0.664) | 0.611 to 0.732 ms (0.643) | 0.97 |

Read checks in the new layout, in turn the same way (PROVEN08 against PROVEN09):

| search | PROVEN08 (`_rc0`) | PROVEN09 | ratio of medians |
|---|---|---|---|
| exact | 12.9 to 16.4 ms (14.6) | 12.8 to 16.4 ms (14.5) | 0.99 |
| 64 lists | 0.475 to 0.708 ms (0.623) | 0.520 to 0.747 ms (0.571) | 0.92 |
| 256 lists | 0.614 to 0.771 ms (0.692) | 0.582 to 0.853 ms (0.618) | 0.89 |
| `proven.recall = 0.95` | 0.554 to 0.810 ms (0.703) | 0.619 to 0.878 ms (0.706) | 1.00 |

In P84 (PROVEN06 against PROVEN07) read checks made an exact search 15% slower. In the new
layout the exact search reads the first level from its dense copy, and these runs show no cost.
The approximate searches' ranges overlap in both tables.

Under a filter on a column the index holds (`readcost_filt.py --pair`, three blocks, the median
of 6 runs a side):

| search | PROVEN07 | PROVEN09 |
|---|---|---|
| 1 row in 100, exact | 2.49 to 3.24 ms (2.59) | 2.49 to 2.72 ms (2.56) |
| 1 in 100, `proven.recall = 0.95` (0.9793) | 1.60 to 2.62 ms (1.67) | 1.59 to 1.99 ms (1.60) |
| 1 in 10, `proven.recall = 0.95` (0.9729) | 1.27 to 1.97 ms (1.62) | 1.29 to 1.74 ms (1.52) |

Read checks under a filter, in turn the same way (PROVEN08 against PROVEN09, the session after):

| search | PROVEN08 (`_rc0`) | PROVEN09 | ratio of medians |
|---|---|---|---|
| 1 in 100, exact | 2.01 to 2.57 ms (2.56) | 2.78 to 3.16 ms (2.92) | 1.14 |
| 1 in 100, `proven.recall = 0.95` | 1.30 to 1.86 ms (1.63) | 1.58 to 1.95 ms (1.62) | 0.99 |
| 1 in 10, `proven.recall = 0.95` | 1.15 to 1.33 ms (1.24) | 1.33 to 1.52 ms (1.39) | 1.12 |

So under a filter read checks still cost up to 14% (0.15 to 0.37 ms), as in P84 (11% to 23%).
The same PROVEN09 index's exact search took 2.56 ms in the session before and 2.92 ms in this
one: between sessions the times move by as much as the cost. The PROVEN08 index holds two
filter columns, the PROVEN09 one four; a search reads only the column it filters on.

The first run of the paired part failed on a fault in `readcost.py`'s new `--pair`: in the
benchmark database (SQL_ASCII) index names arrive as bytes, and `DROP INDEX b'...'` failed. The
fix (eebdc47) decodes them; the tables above are from the run after it.

**Tests on the new layout.**
- once.py, the whole suite on 1607f70 (kernel 762872f): 111 of 112 passed. W2 failed for lack
  of disk ("could not extend file"); after we freed 400 MB, W2 alone passed (6 of 6). V7, V9 and
  V10 check the new magic numbers.
- once.py Q7, V1 to V11 and R6 on 163ecbd (kernel 593f720): 13 of 13 passed.
- check.sql with check_damage.sql, on a fresh cluster with `proven.preload`: passed (exit 0,
  162 s), with damage passes on PROVEN09 segments whose last level has 4 and 8 bits. To get there
  we raised one limit: check.sql required a cache with 4-bit levels to be under 0.95 of the 8-bit
  one's size; with the first level twice the ratio is 0.9504 (on that test's table, 4-bit levels
  save about 16 bytes a row), and the limit is now 0.96 (45f65ca). psql stops at the first error,
  so check_damage.sql had not run since read checks became the default.
- below.py (P83) on 163ecbd: 1 MiB of a cache file damaged on the device under a running server,
  and before a restart: formats 5 and 4 gave 0 of 220 searches wrong rows in each case, and
  HNSW's 220 searches stopped with a page checksum error. No crash.

**Upgrade and downgrade.** `compat.py` (P82), old 97e4fb5 (kernel 6a8c8c5) against new 163ecbd,
50,000 Cohere rows a table, formats 5 and 4 (`vector` and `halfvec`), 40 searches a check. We
added a phase, P2r: REINDEX under the old build after a downgrade.
- P0, old: a5 and a4 built; 0 of 40 differ from a sequential scan, before and after 3,000 inserts
  and a fold.
- P1, new (a binary upgrade): a5 and a4 read as they were; b5 and b4 built by the new build; 0 of
  40 differ, before and after inserts and a fold; `proven_verify` passes.
- P2, old again (a downgrade): every search and every insert, on all four tables, stopped with
  the ERROR "not a proven segment, or one from another format version". a5 and a4 too: P1's
  fold had written their caches in the new layout. The tables took no rows. No crash and no
  wrong rows.
- P2r, old: REINDEX of each index (2.5 to 2.6 s at 53,000 to 56,000 rows); then 0 of 40 differ,
  before and after inserts and a fold.
- P3, `pg_upgrade --link` to the new build: exit 0; 0 of 40 differ, before and after inserts and
  a fold; `proven_verify` passes.
No phase had a crash line in the server's log. So after a downgrade, the table takes no inserts
until each proven index on it is made again by REINDEX.

**What changes for users.** Exact search on Cohere 1M is back to its time before records, with
read checks on. Approximate searches are no slower. A cache takes 144 bytes a row more (777
against 633 with read checks). Earlier builds cannot read the new layout, so standbys must be
upgraded before the primary, and going back to an earlier build needs a REINDEX of each proven
index under it.

## P87. Against Qdrant 1.20.3 on Cohere 1M (2026-12-10)

**The question.** Until now every comparison was with other Postgres indexes, and the report
listed "any benchmark against a dedicated vector database" as not done. A team that runs a
vector database will ask how proven compares with theirs. We chose Qdrant: it is written in
Rust, holds filters in its graph, and is widely used. We ran its latest release on the same
machine, rows and queries as proven.

**Setup.**

- Qdrant v1.20.3, built from its release tag (commit 0e7061a7) with its release profile (fat
  LTO, one codegen unit) and the `stacktrace` feature, by Rust 1.100.1 (its image uses
  1.100.0). The proxy here does not serve GitHub release files, Docker Hub refused us for its
  rate limit, and quay.io is not allowed, so we could not use Qdrant's own binary. Its image
  links with mold; we linked with lld, with `--allow-shlib-undefined` for libunwind-ptrace,
  whose undefined symbols the loader resolves. Both builds are for generic x86-64: Qdrant's
  Dockerfile sets no target CPU by default, and proven picks its kernels at run time.
- The server listens on loopback with telemetry off. Its storage is on tmpfs (`/dev/shm`),
  since the disk had about 4 GB free; Qdrant keeps vectors in memory by default in any case.
- Collections: cosine; Qdrant's defaults for the graph (m 16, ef_construct 100) and for the
  optimizer. The payload `m100 = id % 100` and `m10 = id % 10` is indexed as integers before
  any point is loaded, so the graph holds the filter (Qdrant's filterable HNSW). Points go in
  1,000 at a time. "int8" adds scalar quantization (quantile 0.99, `always_ram`), the setting
  Qdrant's documentation gives for speed, searched with rescoring at oversampling 1 and 2.
- Segments: by default Qdrant chose 4 segments on 4 cores, its setting for low latency, and
  searches them in parallel. Its documentation gives `default_segment_number: 2` with a large
  `max_segment_size` for throughput; with that, the optimizer merged every point into one
  indexed segment (plus an empty one for new points). We ran both.
- proven: pg_proven 163ecbd (kernel 593f720), the P86 index `cohere_1m_proven` (PROVEN09, read
  checks on, filter columns `id % 10000`, `id % 1000`, `id % 100`, `id % 10`), on pg-fold
  (Postgres 18.7, `shared_buffers` 4 GB), prewarmed with `proven_prewarm`. Qdrant was stopped
  while Postgres ran, and Postgres while Qdrant ran.
- The same 500 queries, LIMIT 10, recall against the exact top 10 (under the filter, of the rows
  that pass). One client: the query set once untimed, then three timed passes; the middle pass
  is logged. Qdrant is called through gRPC with each request message built before the clock
  starts (`qdrantbench.py`); proven through psycopg with a prepared statement and binary results
  (`pgbench.py`). Both times include the loopback round trip. Qdrant also reports its own time
  for each query, given below as "in server".
- Throughput: 8 client processes on the same 4 cores, each running the 500 queries once. The
  Python gRPC client costs 0.24 to 0.74 ms of CPU a query, psycopg 0.08 to 0.12 ms, so queries
  a second favour proven. We therefore also give each server's CPU a query, from /proc: each
  Postgres backend, and every thread of the Qdrant process. That cost does not depend on the
  client.
- Runs: qdrantbench.py 9c205db for the default segments, ceca2d7 for one segment, and pgbench.py
  9c205db, all in the evening of 2026-12-10. An earlier run, before the CPU columns, gave the
  same latencies within 7%.

**Without a filter** (Qdrant's rows nearest in recall to proven's):

| engine, setting | recall | median, 1 client | in server | queries/s, 8 clients | server CPU a query |
|---|---|---|---|---|---|
| proven, 128 lists | 0.9450 | 0.80 ms | | 4,868 | 0.63 ms |
| proven, `proven.recall = 0.95` | 0.9696 | 0.81 ms | | 4,122 | 0.76 ms |
| proven, 512 lists | 0.9860 | 0.97 ms | | 3,869 | 0.84 ms |
| proven, `proven.recall = 0.99` | 0.9948 | 0.97 ms | | 3,542 | 0.96 ms |
| proven, exact | 1.0 | 15.9 ms | | 265 | 14.4 ms |
| Qdrant float32, 4 segments, ef 64 | 0.9756 | 2.03 ms | 1.41 ms | 1,201 | 2.90 ms |
| Qdrant float32, 4 segments, ef 128 | 0.9898 | 3.03 ms | 2.48 ms | 632 | 5.72 ms |
| Qdrant float32, 4 segments, ef 256 | 0.9952 | 5.41 ms | 4.70 ms | 298 | 12.5 ms |
| Qdrant float32, 4 segments, exact | 1.0 | 115 ms | 114 ms | | |
| Qdrant int8, 4 segments, ef 64, oversampling 1 | 0.9712 | 1.12 ms | 0.62 ms | 2,288 | 1.26 ms |
| Qdrant int8, 4 segments, ef 128, oversampling 2 | 0.9878 | 1.63 ms | 1.06 ms | 1,273 | 2.60 ms |
| Qdrant int8, 4 segments, ef 256, oversampling 1 | 0.9958 | 2.83 ms | 2.12 ms | 787 | 4.47 ms |
| Qdrant int8, 1 segment, ef 16 | 0.8212 | 0.74 ms | 0.33 ms | 5,456 | 0.33 ms |
| Qdrant int8, 1 segment, ef 64, oversampling 2 | 0.9594 | 1.20 ms | 0.68 ms | 3,035 | 0.76 ms |
| Qdrant int8, 1 segment, ef 128, oversampling 2 | 0.9814 | 1.91 ms | 1.29 ms | 2,250 | 1.17 ms |
| Qdrant int8, 1 segment, ef 256, oversampling 2 | 0.9898 | 2.16 ms | 1.68 ms | 1,551 | 1.98 ms |
| Qdrant int8, 1 segment, ef 512, oversampling 2 | 0.9956 | 4.46 ms | 3.81 ms | 1,095 | 2.98 ms |
| Qdrant int8, 1 segment, exact | 1.0 | 316 ms | 315 ms | | |
| Qdrant float32, 1 segment, ef 64 | 0.9630 | 2.17 ms | 1.52 ms | 2,209 | 1.23 ms |
| Qdrant float32, 1 segment, ef 128 | 0.9796 | 2.71 ms | 2.19 ms | 1,337 | 2.33 ms |
| Qdrant float32, 1 segment, ef 256 | 0.9930 | 4.69 ms | 4.14 ms | 866 | 3.83 ms |
| Qdrant float32, 1 segment, exact | 1.0 | 266 ms | 265 ms | | |

**With the filter `id % 100 = 7`** (one row in 100 passes):

| engine, setting | recall | median, 1 client | in server | queries/s, 8 clients | server CPU a query |
|---|---|---|---|---|---|
| proven, 2,048 lists | 0.9748 | 1.31 ms | | 3,846 | 0.88 ms |
| proven, 4,096 lists | 0.9946 | 1.68 ms | | 2,880 | 1.22 ms |
| proven, exact | 1.0 | 2.18 ms | | 1,925 | 1.86 ms |
| Qdrant float32, 4 segments, ef 32 | 0.9852 | 1.25 ms | 0.78 ms | 2,050 | 1.37 ms |
| Qdrant float32, 4 segments, ef 64 | 0.9952 | 1.93 ms | 1.20 ms | 1,386 | 2.21 ms |
| Qdrant float32, 4 segments, exact | 0.9998 | 1.90 ms | 1.22 ms | | |
| Qdrant int8, 4 segments, ef 64, oversampling 2 | 0.9962 | 1.00 ms | 0.54 ms | 2,191 | 1.22 ms |
| Qdrant int8, 4 segments, exact | 0.9998 | 1.63 ms | 1.14 ms | | |
| Qdrant int8, 1 segment, ef 64, oversampling 2 | 0.9808 | 1.34 ms | 0.73 ms | 3,548 | 0.58 ms |
| Qdrant int8, 1 segment, ef 128, oversampling 2 | 0.9926 | 1.02 ms | 0.63 ms | 3,143 | 0.75 ms |
| Qdrant int8, 1 segment, ef 256, oversampling 2 | 0.9974 | 1.73 ms | 1.22 ms | 2,049 | 1.30 ms |
| Qdrant int8, 1 segment, exact | 0.9998 | 2.38 ms | 1.90 ms | | |
| Qdrant float32, 1 segment, ef 64 | 0.9724 | 1.52 ms | 0.88 ms | 3,551 | 0.69 ms |
| Qdrant float32, 1 segment, ef 128 | 0.9900 | 1.40 ms | 0.90 ms | 1,985 | 1.40 ms |
| Qdrant float32, 1 segment, exact | 0.9998 | 3.45 ms | 2.85 ms | | |

**Load and memory.**

| | load, s | ready (every point indexed), s | resident memory after load | after the runs | storage |
|---|---|---|---|---|---|
| Qdrant float32, 4 segments | 32.9, 33.3 | 842, 826 | 3.7, 3.6 GB | 3.4, 6.3 GB | 3.4 GB |
| Qdrant int8, 4 segments | 34.4, 33.6 | 405, 392 | 6.6, 4.5 GB | 4.1, 7.0 GB | 5.2, 4.2 GB |
| Qdrant int8, 1 segment | 37.0 | 632 | 5.6 GB | 7.0 GB | 4.1 GB |
| Qdrant float32, 1 segment | 35.0 | 1,419 | 4.0 GB | 6.3 GB | 3.4 GB |

proven's build of the same index took 48 to 137 s in P86 (REINDEX; 62 s in "A full disk and a
memory limit"), 3 to 30 times less than Qdrant's time to index. Its cache file is 810 MB, mapped
and shared by every backend, and its pages 53 MB; the table is 4.2 GB, read through Postgres's
4 GB of shared buffers and the page cache. Qdrant's resident memory varies by up to 2.9 GB between runs of the same
collection, so we do not compare memory more closely than this: both need a few GB at 1M rows.

**What this shows.**

- Without a filter, from about 0.98 recall up, proven costs less CPU a query than every Qdrant
  setting we ran: 1.4 times less than Qdrant's best (int8 in one segment) near 0.98 (0.84 against
  1.17 ms), 2 times less near 0.99, 3.1 times less near 0.995 (0.96 against 2.98 ms), and 13 times
  less than Qdrant's defaults with float32 near 0.995. With 8 clients it serves 1.7 to 12 times
  Qdrant's queries a second there. Its one-client median is lower at every recall above 0.95.
- Near 0.96 the two cost about the same CPU (0.70 to 0.76 ms). Below 0.9, Qdrant int8 in one
  segment costs less: 0.33 ms at 0.821 against proven's 0.56 ms at 0.862.
- Exact search: proven 15.9 ms, Qdrant 104 to 316 ms (its exact scan reads every vector; in one
  segment it uses one core).
- With the filter, Qdrant wins. Tuned for throughput, it reaches 0.9926 at 0.75 ms of CPU and
  1.02 ms for one client; proven needs 1.22 ms of CPU and 1.68 ms for 0.9946. Near 0.973, float32
  in one segment costs 0.69 ms against proven's 0.88 ms. With its default
  segments Qdrant costs the same CPU as proven (1.22 ms at 0.996), but answers a lone query
  faster (1.00 against 1.68 ms), since it searches its 4 segments at once. Its exact search under
  the filter (1.63 ms with 4 segments) is also faster than proven's (2.18 ms). Qdrant's graph
  holds the filter, so a search under it visits mostly rows that pass; proven reads lists that
  hold few such rows (4,096 of 15,627 lists for 0.995 here). We are working on this (next entry).
- Qdrant's ACORN option, meant for filters its graph does not hold, cost 5.7 to 36 ms of CPU a
  query here. With float32 it found more than the plain search at the same ef (0.9958 against
  0.9724 at ef 64, in one segment); with int8 its recall stopped at 0.90 to 0.91, as without
  rescoring.
- With int8 in one segment, oversampling 1 gave the recall of a search without rescoring (0.8954
  at ef 64, as with no quantization option); with 4 segments it rescored (0.9712). We did not
  find out why; the table above uses oversampling 2 for one segment.
- Indexing: Qdrant took 6.5 to 24 minutes to index 1M points on 4 cores (one segment took
  longest), proven 48 to 150 s to build.

**What this does not show.** One machine with 4 cores, one data set, 1M rows, LIMIT 10. Qdrant's
own builders did not tune it; we used its documented settings for speed and for throughput, and
not, for example, a larger `m` or binary quantization. Qdrant's distributed mode (shards and
replicas across machines), its on-disk vectors, and its updates under load were not measured.
Nor were the things Postgres gives and Qdrant does not (transactions, joins, SQL filters on any
column); those are in the earlier entries.

**Faults in our own harness.** The 8-client runs failed twice before they worked: protobuf
request classes do not pickle (0eb5657), and a client process that dropped its Qdrant client
object closed its own channel (b1425ac). With one segment, the load waited for ever: Qdrant's
merge first found too little free space while the last indexing step still held its files,
merged 5 s later, and kept the first error in the collection's status (red). Ready now means
every point indexed and no optimization running for 60 s (ceca2d7).

## P88. Under sparse filters: kept rows read, not lists; Qdrant again after a restart (2026-12-10 to 2026-12-11)

**The question.** P87 found one place where Qdrant 1.20.3 beat proven: under a filter that keeps one row in
100, Qdrant's best setting (int8, one segment) used 0.75 ms of server CPU a query at recall 0.9926, and
proven 1.22 ms at 0.9946. Can proven close that gap?

**The profile (kernel 593f720).** In the kernel alone, an exact search under the filter spent about 40% of
its time on bookkeeping: ranking all 15,627 centres, finding each kept row's list, seeds, batches and the
filter bits. That cost as much as reading the rows. A search of 4,096 lists spent 15% in a loop that
waited on memory, 9% ranking centres and 6.5% counting kept rows list by list.

**The change (proven `092b5a6`, pinned in pg_proven `46d43f0`).** When a filter keeps fewer than one row
in 8, the kernel reads the first level of each kept row in storage order (all of them for an exact search,
or those of the lists the search reads), then takes rows to later levels most promising first, in blocks
that double, with the rest in 64 buckets by bound. It stops when no row left can pass the bar. An exact
search under such a filter no longer ranks centres or reads list offsets. The cache format is unchanged.
A sub-agent wrote it; the kernel's 103 tests pass; every row and bound is the same in all 500 queries of
each case.

Kernel alone (Cohere 1M, 500 queries, old and new in turn, 5 rounds, median time new/old): 1 in 100 exact
0.58, 1,024 lists 0.69, 2,048 lists 0.60, 4,096 lists 0.54; 1 in 10 exact 0.73; 1 in 1,000 exact 0.54;
1 in 10,000 exact 0.37; no filter 1.00.

**In Postgres** (pg-fold, the same index, the two libraries in turn: old, new, new, old; 500 queries;
server CPU per query from /proc with 8 clients):

Old is pg_proven `163ecbd` (kernel 593f720), new is `46d43f0` (kernel 092b5a6). Each cell gives the two runs of a build. `probes=N` reads N lists, `probes=0` is an exact search, and `recall=x` sets proven.recall.

| filter | setting | recall | 1 client ms, old | new | 8 clients q/s, old | new | server CPU ms, old | new | CPU new/old |
|---|---|---|---|---|---|---|---|---|---|
| 1 in 100 | probes=0 | 1.0000 | 1.591/1.497 | 1.364/1.226 | 2359/2047 | 3061/2482 | 1.498/1.742 | 1.097/1.435 | 0.78 |
| 1 in 100 | probes=1024 | 0.9320 | 0.708/0.688 | 0.918/0.822 | 3354/3963 | 4356/4609 | 0.983/0.802 | 0.713/0.667 | 0.77 |
| 1 in 100 | probes=2048 | 0.9748 | 0.964/0.855 | 0.814/0.952 | 2986/3286 | 4356/3965 | 1.152/1.022 | 0.745/0.807 | 0.71 |
| 1 in 100 | probes=256 | 0.7510 | 0.568/0.546 | 0.809/0.747 | 5144/4211 | 4914/5011 | 0.610/0.723 | 0.608/0.610 | 0.91 |
| 1 in 100 | probes=4096 | 0.9946 | 1.323/1.587 | 0.969/1.162 | 2552/2543 | 3553/3667 | 1.300/1.355 | 0.917/0.922 | 0.69 |
| 1 in 100 | probes=512 | 0.8550 | 0.652/0.634 | 0.848/0.780 | 4274/4555 | 5109/4652 | 0.718/0.698 | 0.575/0.660 | 0.87 |
| 1 in 1 | probes=0 | 1.0000 | 17.462/13.196 | 15.682/12.725 | 266/246 | 267/264 | 14.440/15.505 | 14.527/14.570 | 0.97 |
| 1 in 1 | probes=1024 | 0.9948 | 0.869/1.147 | 0.863/1.140 | 3315/3493 | 3823/3591 | 0.988/0.955 | 0.875/0.922 | 0.92 |
| 1 in 1 | probes=128 | 0.9450 | 0.629/0.650 | 0.557/0.563 | 5017/4454 | 5254/4954 | 0.605/0.662 | 0.603/0.620 | 0.97 |
| 1 in 1 | probes=256 | 0.9696 | 0.704/0.757 | 0.775/0.587 | 5220/4544 | 4779/4689 | 0.593/0.705 | 0.640/0.670 | 1.01 |
| 1 in 1 | probes=32 | 0.8620 | 0.501/0.502 | 0.601/0.504 | 5416/4750 | 5757/5530 | 0.542/0.640 | 0.510/0.540 | 0.89 |
| 1 in 1 | probes=512 | 0.9860 | 0.698/0.932 | 0.694/0.692 | 4198/4117 | 4550/4449 | 0.762/0.797 | 0.720/0.733 | 0.93 |
| 1 in 1 | probes=64 | 0.9074 | 0.526/0.719 | 0.535/0.555 | 5200/4655 | 5997/5333 | 0.573/0.650 | 0.515/0.568 | 0.89 |
| 1 in 1 | recall=0.9 | 0.9450 | 0.548/0.738 | 0.712/0.538 | 4988/4721 | 5540/4843 | 0.605/0.655 | 0.560/0.637 | 0.95 |
| 1 in 1 | recall=0.95 | 0.9696 | 0.651/0.823 | 0.771/0.592 | 4531/4069 | 5229/4595 | 0.672/0.790 | 0.603/0.652 | 0.86 |
| 1 in 1 | recall=0.99 | 0.9948 | 1.022/1.152 | 1.133/1.110 | 3223/3325 | 3565/3672 | 1.022/1.000 | 0.902/0.902 | 0.89 |

At 4,096 lists, server CPU fell to 0.69 of the old build's, and 8 clients served 3,553 and 3,667 queries/s
against 2,552 and 2,543.

**An independent review found one fault.** A second sub-agent, given the code and not our conclusions,
checked the new path for wrong rows, panics and read-check gaps. When no row was ruled out on the way, the
new path chose its closing row (the row ruled out with proof, with no upper bound) from the least promising
rows by their first-level bound alone, so it could choose a row it had already returned with bounds: the
same id twice. A test built for it (`the_closing_row_is_not_a_row_returned_with_bounds`) found 12 such
searches on the new path and none on the old. The fix keeps the rows found by (store, row) and leaves them
out. pg_proven already skips an id it has handed out, so no SQL answer showed it. A second test runs each
search both ways: 19,740 exact searches over 7 segment layouts, filters of 1 in 9, 20 and 300, one row, no
rows, and k from 1 to the kept rows + 3, gave bit-identical rows and bounds; narrow searches found 137,223
of 376,404 true neighbours against the old path's 137,220. The reviewer found the stop rule sound with
bucketed bounds, every byte the new path uses checked before use, and no read of list offsets or centres in
an exact search under a sparse filter.

Tests on `46d43f0` (pg-F): once.py 27 of 27, all that read the changed code: read checks V1 to V11 (V2,
V3 included), SERIALIZABLE Z1 to Z9 (locks per list, per group and per filter value), hidden copies H1 and
H2, and the table pass Q4 and Q6.

**A puzzle we did not resolve.** In pgbench.py's one-client runs, the new build was slower at 256 to
1,024 lists (0.75 to 0.92 ms against 0.55 to 0.71). A direct test with one backend, outside pgbench.py's
transaction, found the new build as fast or faster at every setting (256 lists 0.56 to 0.77 against 0.71 to
0.83 ms; 1,024 lists 0.63 to 0.69 against 0.88 to 0.89). Runs on this machine differ by about 0.15 ms at
that setting, and the order of the settings changed which backend was faster, so we read it as noise, not
as a cost of the change. The settings a host uses under a filter (2,048 lists and up, and exact) were faster
in every run.

**Where the rest of the time goes (perf, one backend, 256 lists).** proven's search 54%; the executor's
recheck of each returned row 22% (it computes the true distance from the table's vector, which is stored in
TOAST, so each row costs a TOAST index lookup and two chunk reads); the heap fetch 13%; page faults 14.5% of
the whole, most of them a new backend's first touch of shared buffers. Inside the search: ranking centres
10%, the basis's read check 9% (its AVX-512 CRC is limited by reading the 1 to 2 MB basis, which the rotation
reads too).

**Huge pages and pooled connections did not help measurably.** With `huge_pages = on` (2,126 pages of 2 MB)
and with each connection warmed by 500 queries instead of 10 (`pgbench.py --warm`), in turn (off, on, on,
off), server CPU at 4,096 lists was 0.77 to 1.00 ms in every case; the medians ranged from 0.83 to 0.93,
inside the spread between rounds (about 12%).

**A rule for very selective filters (proven `5ca07d6`, pg_proven `a89ea30`).** In the kernel alone, a
search of some lists under a filter of 1 in 1,000 or 1 in 10,000 ranked all 15,627 centres and read the
lists it chose, and most of those lists held no kept row: recall was 0.37 to 0.97 at 256 to 4,096 lists. A
sub-agent gave the kernel a rule: before it searches, it compares the cost of reading the first level of
every kept row with the cost of ranking the centres and reading the lists, and it reads every kept row
when that costs less. The answer is then exact. The rule is not used with read advice, copies, leaning
lists or a radius search. In the kernel alone (5 rounds, old and new in turn), the time fell to 0.32 to
0.46 of the old at 1 in 1,000 and to 0.30 to 0.38 at 1 in 10,000, and recall rose to 1.0. At 1 in 10 and
1 in 100 the answers and times did not change. GloVe 1M gave the same result. The kernel's tests: 106
pass, 1 ignored; the review's two tests are in the same commit.

**In Postgres the rule changed nothing.** pg_proven already turns a search of some lists into an exact one
where few rows are kept (`every_list_if_cheaper`), so recall was 1.0 at every setting for both builds.
Old `46d43f0` and new `a89ea30` in turn (old, new, new, old), 500 queries, server CPU with 8 clients:

| filter | setting | recall | 1 client ms, old | new | 8 clients q/s, old | new | server CPU ms, old | new | CPU new/old |
|---|---|---|---|---|---|---|---|---|---|
| 1 in 10000 | probes=0 | 1.0000 | 0.582/0.618 | 0.568/0.602 | 6841/6733 | 6327/6700 | 0.417/0.430 | 0.457/0.432 | 1.05 |
| 1 in 10000 | probes=256 | 1.0000 | 0.535/0.620 | 0.579/0.606 | 6193/6473 | 6872/6249 | 0.427/0.430 | 0.425/0.462 | 1.04 |
| 1 in 10000 | probes=4096 | 1.0000 | 0.557/0.579 | 0.567/0.567 | 6165/6452 | 6044/6311 | 0.420/0.425 | 0.427/0.440 | 1.03 |
| 1 in 1000 | probes=0 | 1.0000 | 0.767/0.770 | 0.772/0.788 | 5407/5299 | 5396/4925 | 0.577/0.565 | 0.578/0.588 | 1.02 |
| 1 in 1000 | probes=256 | 1.0000 | 0.768/0.733 | 0.773/0.734 | 5161/5264 | 5216/5327 | 0.565/0.575 | 0.570/0.575 | 1.00 |
| 1 in 1000 | probes=4096 | 1.0000 | 0.807/0.760 | 0.773/0.741 | 5445/5286 | 5244/5317 | 0.562/0.583 | 0.585/0.565 | 1.00 |
| 1 in 100 | probes=0 | 1.0000 | 1.831/1.725 | 1.717/1.773 | 2380/2350 | 2665/2469 | 1.438/1.465 | 1.305/1.397 | 0.93 |
| 1 in 100 | probes=4096 | 0.9946 | 1.568/1.542 | 1.431/1.476 | 3024/3104 | 3135/2978 | 1.127/1.095 | 1.097/1.145 | 1.01 |

**The machine changed between these runs.** The VM restarted between the first table and this one (its
kernel went from 6.18.44-fc-v1478 to v1523), and has been slower since: the same search at 1 in 100 and
4,096 lists cost 1.10 to 1.15 ms of server CPU after the restart, against 0.92 before. We compare only runs
made on the same side of the restart.

**Where a small tenant's time goes (perf, one backend, pg_proven `a89ea30`).** Under a filter of 1 in
10,000 an exact search used 0.41 to 0.46 ms of CPU in one backend. Of that: the check of the rotation
basis (`check::folded`, the CRC of the shared 1.5 MB basis, fused with the rotation) 12.7%; `push_set`,
which turns the kept-row bitset into row numbers, 12.2%; the rotation 4.5%; the reading of the kept
rows 6.3%; pg_proven's own code 2.9%. Postgres used 37.4% (its hash tables 4%, the B-tree compare for
the TOAST recheck 3.2%, locks, buffer pins and heap reads), the Linux kernel 10.9% and libc 4.9%.

The basis check reads 1.5 MB from memory for each query, and it is already fused with the rotation.
To remove it, each backend would need a private copy of the basis, which P65 rejected: 64 clients lost
11 to 17% of throughput to cache pressure. We keep the check.

**`push_set` skips empty words (proven `5f8ff3b`, pg_proven `ddf301d`).** `push_set` read the bitset one
64-bit word at a time, and under 1 in 10,000 almost every word is empty. It now reads 8 words at a time
and passes over 8 empty words at once. A new test compares it with a bit-by-bit pass at densities from
no bits to all bits, with a run of 20 empty words, fixed ranges and 200 random ranges. The kernel's
tests: 107 pass, 1 ignored. In Postgres (pg-fold, old `a89ea30` and new `ddf301d` in turn: old, new,
new, old; 500 queries; server CPU with 8 clients):

| filter | setting | recall | 1 client ms, old | new | 8 clients q/s, old | new | server CPU ms, old | new | CPU new/old |
|---|---|---|---|---|---|---|---|---|---|
| 1 in 10000 | probes=0 | 1.0000 | 0.531/0.506 | 0.477/0.454 | 6378/5987 | 6802/7479 | 0.420/0.425 | 0.365/0.365 | 0.86 |
| 1 in 10000 | probes=256 | 1.0000 | 0.521/0.523 | 0.519/0.459 | 6823/6705 | 6942/7240 | 0.430/0.407 | 0.383/0.375 | 0.91 |
| 1 in 10000 | probes=4096 | 1.0000 | 0.468/0.537 | 0.445/0.446 | 5925/5758 | 7702/7228 | 0.438/0.440 | 0.357/0.365 | 0.82 |
| 1 in 1000 | probes=0 | 1.0000 | 0.681/0.761 | 0.678/0.639 | 5266/5037 | 5101/5432 | 0.573/0.575 | 0.532/0.545 | 0.94 |
| 1 in 1000 | probes=256 | 1.0000 | 0.699/0.739 | 0.686/0.663 | 5542/5370 | 5611/5091 | 0.560/0.570 | 0.540/0.545 | 0.96 |
| 1 in 1000 | probes=4096 | 1.0000 | 0.691/0.703 | 0.634/0.653 | 5573/5337 | 5428/5294 | 0.560/0.570 | 0.527/0.535 | 0.94 |
| 1 in 100 | probes=0 | 1.0000 | 1.606/1.607 | 1.668/1.664 | 2594/2581 | 2637/2686 | 1.342/1.337 | 1.320/1.310 | 0.98 |
| 1 in 100 | probes=2048 | 0.9748 | 1.116/1.222 | 1.139/1.122 | 3415/3396 | 3398/3579 | 0.970/0.985 | 0.955/0.935 | 0.97 |
| 1 in 100 | probes=4096 | 0.9946 | 1.366/1.403 | 1.372/1.292 | 2977/2945 | 3080/3063 | 1.125/1.157 | 1.080/1.100 | 0.96 |

Under 1 in 10,000 the server CPU fell by 7 to 18% at every setting; under 1 in 1,000 by about 5%;
under 1 in 100 by 2 to 4%, inside the spread between rounds. The full test suite of pg_proven on
`ddf301d` (once.py, 34 minutes): 106 checks passed and 3 tests failed, each because the disk filled
(18 MB free: W2 could not write a build's temporary file, A3 refused a fold for want of room, and A1's
server stopped). Run again alone with 2.5 to 4.4 GB free, all three passed (W2 6 of 6, A1, A3). On
this machine the disk, not the code, limits a full run.

**Against Qdrant, on the machine as it is now.** After the restart we ran Qdrant 1.20.3 again (int8, one
segment: its fastest setting under the filter in P87; 500 queries, 8 clients; each filter twice, in
the order 100, 1,000, 10,000, 10,000, 1,000, 100). We loaded every point with all four filter fields
indexed (m10000, m1000, m100 and m10, as the Postgres table has them), and then once more with only
P87's two fields (m100 and m10, filter 1 in 100 only), because Qdrant's search under 1 in 100 cost more
with four fields indexed. Qdrant's best rows near each recall, against proven
(pg_proven `ddf301d`, kernel `5f8ff3b`, from the table above):

| filter | system, setting | recall | server CPU ms | client CPU ms | 1 client ms | 8 clients q/s |
|---|---|---|---|---|---|---|
| 1 in 10,000 | proven, exact | 1.0000 | 0.365/0.365 | 0.12 | 0.477/0.454 | 6,802/7,479 |
| 1 in 10,000 | Qdrant, ef 128, oversampling 2 | 1.0000 | 0.312/0.322 | 0.33 | 0.815/0.807 | 4,586/5,015 |
| 1 in 10,000 | Qdrant, no rescoring | 0.9518 | 0.28 to 0.33 | 0.33 | 0.75 to 0.93 | 4,082 to 5,141 |
| 1 in 1,000 | proven, exact | 1.0000 | 0.532/0.545 | 0.12 | 0.678/0.639 | 5,101/5,432 |
| 1 in 1,000 | Qdrant, ef 128, oversampling 2 | 0.9998 | 0.505/0.447 | 0.35 to 0.39 | 1.065/1.090 | 3,347/3,968 |
| 1 in 1,000 | Qdrant, no rescoring | 0.9292 | 0.43 to 0.55 | 0.35 | 0.99 to 1.17 | 3,192 to 4,178 |
| 1 in 100 | proven, 2,048 lists | 0.9748 | 0.955/0.935 | 0.12 | 1.139/1.122 | 3,398/3,579 |
| 1 in 100 | proven, 4,096 lists | 0.9946 | 1.080/1.100 | 0.12 | 1.372/1.292 | 3,080/3,063 |
| 1 in 100 | proven, exact | 1.0000 | 1.320/1.310 | 0.12 | 1.668/1.664 | 2,637/2,686 |
| 1 in 100 | Qdrant (2 fields), ef 64, oversampling 2 | 0.9800 | 0.782/0.712 | 0.36 to 0.39 | 1.515/1.348 | 2,713/2,844 |
| 1 in 100 | Qdrant (2 fields), ef 128, oversampling 2 | 0.9924 | 1.043/1.015 | 0.39 | 1.854/1.779 | 2,256/2,327 |
| 1 in 100 | Qdrant (2 fields), ef 256, oversampling 2 | 0.9964 | 1.580/1.450 | 0.39 to 0.44 | 2.595/2.391 | 1,612/1,864 |
| 1 in 100 | Qdrant (2 fields), ef 512, oversampling 2 | 0.9976 | 2.350/2.197 | 0.40 to 0.49 | 3.576/3.056 | 1,224/1,375 |
| 1 in 100 | Qdrant (2 fields), exact | 0.9998 | not run | | 3.468/3.680 | not run |
| 1 in 100 | Qdrant (4 fields), ef 128, oversampling 2 | 0.9896 | 1.347/1.362 | 0.40 | 2.634/2.553 | 1,866/1,892 |

Two numbers in a cell are the two passes. The 8 clients, the server and Qdrant's or psycopg's client
code share the same 4 cores. "Client CPU" is the CPU that the Python client process used per query:
Qdrant's client is `qdrant-client` over gRPC, and proven's is psycopg. A client in a compiled language
would use less CPU, so the server CPU column is the fair measure of the two servers.

Under 1 in 1,000 and 1 in 10,000 Qdrant scans the kept points through its payload index at every
setting (the graph is not used: 1,000 and 100 points are below its full-scan threshold), so `hnsw_ef`
does not change the answer; without rescoring, its int8 scores give 0.93 and 0.95 recall, and with
oversampling 2 (rescoring with the float vectors) 0.9998 and 1.0.

**What this shows.** On server CPU per query at the same recall, Qdrant still uses less up to a recall
of about 0.993, but the gap is now small. Above that, proven uses less:

- 1 in 10,000: Qdrant 0.31 to 0.32 ms, proven 0.365 ms (Qdrant uses about 13% less). Both give 1.0.
- 1 in 1,000: Qdrant 0.45 to 0.51 ms, proven 0.53 to 0.55 ms (Qdrant uses about 5 to 15% less).
- 1 in 100, near 0.99: Qdrant 1.02 to 1.04 ms at 0.9924 with two fields indexed, proven 1.08 to 1.10 ms
  at 0.9946 (Qdrant uses about 5% less, at lower recall). With all four fields indexed, Qdrant uses
  1.35 ms at 0.9896, about 25% more than proven.
- 1 in 100, at 0.995 and above: proven wins. Its exact search (recall 1.0) uses 1.31 ms; Qdrant uses
  1.45 to 1.58 ms for 0.9964 and 2.2 to 2.35 ms for 0.9976.
- 1 in 100, near 0.98: Qdrant wins clearly. It uses 0.71 to 0.78 ms for 0.9800; proven uses 0.94 to
  0.96 ms for 0.9748. This is the largest loss that remains.

On the measures that a user sees, proven wins under every filter on this machine: one client waits
0.45 to 0.48 ms against 0.81 ms (1 in 10,000), 0.64 to 0.68 against 1.07 to 1.09 (1 in 1,000) and 1.29
to 1.37 against 1.78 to 1.85 (1 in 100, near 0.99), and 8 clients get 30 to 60% more queries a second.
Part of this is the Python gRPC client, which uses about 0.35 ms of CPU per query against psycopg's
0.12 ms on the shared cores. With a faster client, Qdrant's latency would come closer to proven's.

Three more facts:

- Qdrant needs rescoring with the float vectors (oversampling 2) for full recall under the selective
  filters. Without it, its int8 scores give 0.93 (1 in 1,000) and 0.95 (1 in 10,000). proven gives
  1.0 at every setting there, because pg_proven reads every kept row when few rows are kept.
- Qdrant's exact search under 1 in 100, with one segment, took 3.5 to 3.7 ms for one client,
  against proven's 1.66. With 4 segments, before the restart, it took 1.63 ms; we did not run that again.
- Qdrant's ACORN option (`acorn`) did not help under 1 in 100: it used 8 to 30 ms of CPU per query and
  gave 0.91 recall without rescoring.
- Qdrant's storage was 8.2 to 8.6 GB right after the load and fell to 4.1 to 4.35 GB after its optimizer
  merged the segments; its resident memory fell from 12.2 GB to 4.3 GB. The load of 1M points with four
  indexed fields took 1,223 s until the collection was ready.

## P89. Under 1 in 100: the search buffers kept from query to query (2026-12-11)

**The question.** After P88, Qdrant still used less server CPU under a filter that keeps one row in 100.
Near recall 0.98 the gap was about 20%: Qdrant 0.71 to 0.78 ms a query at 0.9800, proven (pg_proven
`ddf301d`) 0.94 to 0.96 ms at 0.9748 with 2,048 lists. Where does proven's time go?

**The profile.** One backend, 500 queries at 2,048 lists under the filter, perf with DWARF call stacks
(the library has no frame pointers, so frame-pointer stacks are broken). Of 1.16 ms a query under perf:
reading the kept rows' first level (`scan_kept`) 9.8%, ranking all 15,627 centres (`rank_vnni`) 8.4%,
read checks 6%, later levels 4.8%, `first_rows` 4.4%, the scan's own code 4.1% plus about 7% for
reading on past the lists asked for (a partial sort over about 13,500 lists, and rebuilding the list
of lists), and counting the kept rows of each list (`push_set`) 3.7%. Postgres took 22%, the Linux
kernel 13% and libc 5%.

**Page faults.** We then counted a backend's minor page faults (from /proc) in blocks of 500 queries.
Under the filter, a new backend took 62.9 faults a query in its first block and none after. But a
backend that had first run queries with no filter and under 1 in 10,000 took 35.4 faults a query under
1 in 100, block after block, and 0.96 to 1.04 ms of CPU against 0.92 to 0.96. perf, counting page
faults with call stacks, put 94% of them in the scan's writes into its list of the lists it reads, which
grows to every list (250 KB at 15,627 lists) when the search reads on, and 6% in malloc as it grew.

**A first fix that did not work (proven `6f57320`, pg_proven `195ed1c`).** The kernel kept that list in
its search buffers (`Scratch`) instead of making it anew in each search. Old and new in turn (old, new,
new, old; 8 clients) moved server CPU by 0% to 4% under 1 in 100, within the spread between runs. A
count showed why: a new backend now took 52 faults a query in every block, and perf put a third of them
in the list's growth (realloc) again. pg_proven made a new `Scratch` for each index scan, that is, for
each query, so every buffer in it was made and freed by each query. Which of them the system took back,
and faulted in again, depended on what malloc had done before.

**The fix (pg_proven `1a8a10c`, proven `57751f3`).** pg_proven keeps one spare `Scratch` in each
backend. When a scan ends (`amendscan`), it gives its buffers back, and the next scan takes them, with
the counts it sums set to zero. It keeps them only if they hold at most 8 MB: a search of every list of
a large index can leave them larger (the kernel's new `Scratch::bytes` says how much they hold). A scan
that ends in an error frees its own. A new kernel test searches two segments with different list
counts, under no filter, 1 in 3 and 1 in 100, at several list counts and k, with one `Scratch` kept
throughout, and checks every answer against that of a new `Scratch`: rows and bounds are the same. The
kernel's 108 tests pass.

Faults in one backend, blocks of 500 queries: under 1 in 100 at 2,048 lists, 47.4 a query in the first
block, then 0; after queries with no filter and under 1 in 10,000, still 0 (35.4 before). CPU in that
backend was 0.82 to 0.90 ms a query, against 0.92 to 1.04 ms.

**Correctness.** pg_proven's once.py on `1a8a10c`: 108 checks passed. W2 (fold workers) failed when the
disk filled during the run (219 MB free) and passed 6 of 6 when run again alone with room, as on
`ddf301d` in P88.

**In Postgres** (pg-fold, the same index; old is pg_proven `ddf301d`, new is `1a8a10c`; in turn old,
new, new, old; 500 queries; server CPU per query from /proc with 8 clients). Each cell gives the two
runs of a build:

| filter | setting | recall | 1 client ms, old | new | 8 clients q/s, old | new | server CPU ms, old | new | CPU new/old |
|---|---|---|---|---|---|---|---|---|---|
| 1 in 10000 | probes=0 | 1.0000 | 0.495/0.483 | 0.435/0.472 | 7699/7203 | 7617/6457 | 0.362/0.365 | 0.357/0.405 | 1.05 |
| 1 in 10000 | probes=1024 | 1.0000 | 0.434/0.495 | 0.482/0.418 | 7459/6738 | 6793/7078 | 0.378/0.375 | 0.365/0.367 | 0.97 |
| 1 in 10000 | probes=2048 | 1.0000 | 0.467/0.464 | 0.430/0.424 | 7330/7486 | 6760/6756 | 0.365/0.370 | 0.375/0.383 | 1.03 |
| 1 in 10000 | probes=256 | 1.0000 | 0.425/0.473 | 0.491/0.463 | 6309/7250 | 7325/7339 | 0.410/0.357 | 0.347/0.378 | 0.95 |
| 1 in 10000 | probes=4096 | 1.0000 | 0.471/0.499 | 0.396/0.466 | 6952/6826 | 6771/7715 | 0.375/0.388 | 0.360/0.362 | 0.95 |
| 1 in 10000 | probes=512 | 1.0000 | 0.449/0.422 | 0.470/0.421 | 6445/7052 | 7563/6721 | 0.438/0.365 | 0.378/0.367 | 0.93 |
| 1 in 100 | probes=0 | 1.0000 | 1.540/1.532 | 1.375/1.442 | 2706/2730 | 2687/2645 | 1.262/1.285 | 1.275/1.270 | 1.00 |
| 1 in 100 | probes=1024 | 0.9320 | 0.969/1.000 | 0.828/0.874 | 3971/3885 | 4150/4005 | 0.827/0.820 | 0.762/0.752 | 0.92 |
| 1 in 100 | probes=2048 | 0.9748 | 1.067/1.135 | 0.960/0.989 | 3486/3286 | 3863/3863 | 0.932/0.995 | 0.837/0.838 | 0.87 |
| 1 in 100 | probes=256 | 0.7510 | 0.832/0.880 | 0.696/0.779 | 4545/4853 | 4782/5013 | 0.720/0.667 | 0.645/0.630 | 0.92 |
| 1 in 100 | probes=4096 | 0.9946 | 1.328/1.358 | 1.133/1.132 | 3120/3262 | 3511/3480 | 1.083/1.070 | 0.968/0.968 | 0.90 |
| 1 in 100 | probes=512 | 0.8550 | 0.883/0.923 | 0.769/0.819 | 4149/4286 | 4727/4619 | 0.762/0.730 | 0.682/0.680 | 0.91 |
| 1 in 1 | probes=0 | 1.0000 | 21.327/20.748 | 20.848/20.690 | 260/266 | 233/268 | 14.852/14.560 | 16.457/14.547 | 1.05 |
| 1 in 1 | probes=1024 | 0.9948 | 1.212/1.329 | 1.318/1.212 | 2992/3080 | 3070/2988 | 1.147/1.117 | 1.120/1.137 | 1.00 |
| 1 in 1 | probes=128 | 0.9450 | 0.840/0.864 | 0.827/0.864 | 4311/4259 | 4351/4513 | 0.730/0.752 | 0.708/0.720 | 0.96 |
| 1 in 1 | probes=256 | 0.9696 | 0.911/0.977 | 0.919/0.940 | 4076/3994 | 3883/3998 | 0.807/0.812 | 0.830/0.833 | 1.03 |
| 1 in 1 | probes=32 | 0.8620 | 0.706/0.748 | 0.714/0.775 | 4880/4749 | 4788/4719 | 0.650/0.663 | 0.660/0.667 | 1.01 |
| 1 in 1 | probes=512 | 0.9860 | 1.023/1.158 | 1.097/1.062 | 3515/3500 | 3455/3612 | 0.943/0.927 | 0.978/0.912 | 1.01 |
| 1 in 1 | probes=64 | 0.9074 | 0.765/0.800 | 0.746/0.810 | 4501/4703 | 4609/4609 | 0.715/0.688 | 0.680/0.667 | 0.96 |
| 1 in 1 | recall=0.9 | 0.9450 | 0.784/0.879 | 0.838/0.865 | 4368/4225 | 4244/4341 | 0.735/0.742 | 0.730/0.752 | 1.00 |
| 1 in 1 | recall=0.95 | 0.9696 | 0.830/0.937 | 0.910/0.900 | 3883/4020 | 4131/4434 | 0.825/0.807 | 0.807/0.760 | 0.96 |
| 1 in 1 | recall=0.99 | 0.9948 | 1.276/1.295 | 1.263/1.275 | 3072/2936 | 2952/3027 | 1.117/1.135 | 1.160/1.123 | 1.01 |

Under 1 in 100, every setting that reads some lists used 8% to 13% less server CPU: at 2,048 lists
0.837 and 0.838 ms against 0.932 and 0.995, and at 4,096 lists 0.968 against 1.083 and 1.070. One
client waited 10% to 16% less, and 8 clients got 4% to 13% more queries a second. Exact search under the
filter did not change; it reads no list of lists. Under 1 in 10,000 and with no filter, the changes lie
within the spread between runs of one build, as expected: there, a backend faulted only while it was
new.

**Against Qdrant.** Qdrant's numbers are those of P88's rerun after the restart, on this machine; they
were not run in turn with these.

| filter, recall | proven `1a8a10c` | Qdrant 1.20.3, int8, one segment |
|---|---|---|
| 1 in 100, ~0.98 | 0.9748 (2,048 lists): CPU 0.837 to 0.838 ms, 0.96 to 0.99 ms, 3,863 q/s | 0.9800 (ef 64, oversampling 2): CPU 0.71 to 0.78 ms, 1.35 to 1.52 ms, 2,713 to 2,844 q/s |
| 1 in 100, ~0.99 | 0.9946 (4,096 lists): CPU 0.968 ms, 1.13 ms, 3,480 to 3,511 q/s | 0.9924 (ef 128, oversampling 2): CPU 1.02 to 1.04 ms, 1.78 to 1.85 ms, 2,256 to 2,327 q/s |

Near 0.99 under 1 in 100, proven now uses 5% to 7% less server CPU than Qdrant and finds more of the
true neighbours (0.9946 against 0.9924); in P88 it used 5% more. Near 0.98, Qdrant still uses 7% to 15%
less, at a higher recall (0.9800 against 0.9748). Under 1 in 10,000 and 1 in 1,000, nothing changed:
Qdrant uses 13% and 5% to 15% less.

**What this shows.**

- Memory that each query makes and frees can cost as much as a step of the search: here 8% to 13% of
  the server CPU under a sparse filter. Count page faults in a backend that has run other queries, not
  only in a new one: a new backend hid them.
- The first fix measured as noise, and a fault count showed why before we wrote it up as a gain or a
  loss. A change made to cut a cost needs a measure of that cost, not only of the time.
- The spare buffers stay in each backend that has run a search, at most 8 MB. In the fault counts, a
  backend's resident private memory after 2,000 to 8,000 searches was 7.4 to 7.9 MB with the spare and
  7.1 to 7.7 MB with the two builds before it.

## P90. Vectors kept in the row: no TOAST read for each row returned; Qdrant again, in turn (2026-12-11)

**The question.** After P89, a flat profile of one backend under 1 in 100 at 2,048 lists put 64% of
the CPU in pg_proven and the kernel, and 24% in Postgres. EXPLAIN showed that the index hands
exactly 10 rows to the executor (median, p90 and maximum), with 122 buffers a query (median; p90
142). For each row it returns, Postgres computes `embedding <=> $1`: the executor checks the order
of rows from an ordering index, and the expression is in the query's target list. pgvector's
`vector` type has storage EXTERNAL, so a 768-d vector (3,076 bytes, more than about 2 kB) is kept
out of line in the table's TOAST relation. Each returned row then costs a TOAST index lookup and a
TOAST page: about 5 buffers a row (the heap page 1, the TOAST B-tree about 3, the TOAST page 1).
One backend, 2,000 queries, each reading 10 random rows that pass the filter, by ctid: ids only took
0.035 to 0.040 ms; ids and distances took 0.115 to 0.190 ms, and 50 buffers. That is 9% to 18% of
proven's 0.84 ms. The cost is Postgres's, not the index's: every index that returns rows ordered by
distance pays it, HNSW and VectorChord too. (Checked afterwards on a 20,000-row copy, `recheck2.sql`
and `recheck3.sql`. HNSW and vchordrq scans set `xs_recheckorderby = false` and give exact distances,
so the executor does not reorder their rows. But the plan keeps the ORDER BY expression as a hidden
column, and EXPLAIN VERBOSE lists `(embedding <=> '...'::vector)` in the scan's output: the scan
computes it from the table row for each row it returns. In pg_statio counts over 20 queries (200
rows returned), HNSW and VectorChord each read 200 TOAST pages and 400 TOAST index pages: the vector
once a row. proven read 540 and 1,080: the executor reads each row proven hands out to put the rows
in order, and the scan reads each returned row again for the hidden column. With exact search on
20,000 rows, proven handed out about 17 rows a query. So with TOAST, proven pays this cost about
twice; P91 removes the second read.)

**The change.** No code: a column setting, `ALTER TABLE ... ALTER COLUMN embedding SET STORAGE
PLAIN`, before the rows are written (it applies to rows written after it). The row then holds the
vector, 2 rows a page. pgbench.py's new `--storage plain` copies a loaded table into `<table>_p` with
that setting, in row order, in one transaction (no WAL under `wal_level = minimal`): 33 s for
Cohere 1M. The table is 3,906 MB of heap and no TOAST, against 50 MB of heap, 3,906 MB of TOAST and
a 42 MB TOAST index (4,000 MB without its indexes): both hold 2 vectors a page. The same proven index on it, (embedding, id % 10000, id % 1000,
id % 100, id % 10), built in 57 s and is the same size, 51 MB of pages and an 810 MB cache file.

A limit: a row must fit in a page (about 8,160 bytes), so this holds a `vector` of up to about 2,000
dimensions, or a `halfvec` of up to about 4,000. A 3,072-d `vector` (12,292 bytes) has to stay in
TOAST; as a `halfvec` (6,148 bytes) it fits.

**TOAST against in the row** (pg_proven `1a8a10c` on pg-fold; the same index on each table; in turn
TOAST, in row, in row, TOAST; 500 queries; server CPU per query from /proc with 8 clients; each cell
gives the two runs):

| filter | setting | recall | 1 client ms, TOAST | in row | 8 clients q/s, TOAST | in row | server CPU ms, TOAST | in row | CPU in row/TOAST |
|---|---|---|---|---|---|---|---|---|---|
| 1 in 10000 | probes=0 | 1.0000 | 0.477/0.551 | 0.387/0.381 | 6580/7588 | 9047/9068 | 0.383/0.367 | 0.273/0.272 | 0.73 |
| 1 in 10000 | probes=1024 | 1.0000 | 0.509/0.480 | 0.285/0.361 | 7102/6697 | 8018/8014 | 0.378/0.372 | 0.280/0.277 | 0.74 |
| 1 in 10000 | probes=2048 | 1.0000 | 0.503/0.492 | 0.351/0.409 | 7363/6940 | 9115/8707 | 0.372/0.388 | 0.265/0.272 | 0.71 |
| 1 in 10000 | probes=256 | 1.0000 | 0.493/0.492 | 0.349/0.359 | 6901/6638 | 8915/8467 | 0.397/0.372 | 0.277/0.275 | 0.72 |
| 1 in 10000 | probes=4096 | 1.0000 | 0.505/0.476 | 0.354/0.382 | 6680/6736 | 8640/8142 | 0.372/0.372 | 0.268/0.275 | 0.73 |
| 1 in 10000 | probes=512 | 1.0000 | 0.473/0.478 | 0.347/0.391 | 6164/6860 | 9409/8292 | 0.405/0.388 | 0.268/0.295 | 0.71 |
| 1 in 1000 | probes=0 | 1.0000 | 0.710/0.668 | 0.573/0.552 | 5132/5812 | 6705/6221 | 0.550/0.522 | 0.422/0.438 | 0.80 |
| 1 in 1000 | probes=1024 | 1.0000 | 0.675/0.690 | 0.615/0.566 | 4934/5502 | 5927/6707 | 0.555/0.527 | 0.445/0.443 | 0.82 |
| 1 in 1000 | probes=2048 | 1.0000 | 0.673/0.679 | 0.583/0.584 | 5303/5597 | 6346/7022 | 0.532/0.555 | 0.427/0.412 | 0.77 |
| 1 in 1000 | probes=256 | 1.0000 | 0.687/0.682 | 0.577/0.517 | 5211/5834 | 6294/6430 | 0.545/0.530 | 0.432/0.432 | 0.80 |
| 1 in 1000 | probes=4096 | 1.0000 | 0.754/0.672 | 0.574/0.583 | 5625/5822 | 6594/6748 | 0.530/0.530 | 0.438/0.427 | 0.82 |
| 1 in 1000 | probes=512 | 1.0000 | 0.651/0.713 | 0.589/0.539 | 5424/5443 | 6529/6743 | 0.515/0.518 | 0.407/0.432 | 0.81 |
| 1 in 100 | probes=0 | 1.0000 | 1.479/1.501 | 1.293/1.396 | 2798/2654 | 2908/2879 | 1.248/1.315 | 1.152/1.147 | 0.90 |
| 1 in 100 | probes=1024 | 0.9320 | 0.875/0.975 | 0.807/0.801 | 4473/4054 | 5049/4547 | 0.708/0.765 | 0.615/0.670 | 0.87 |
| 1 in 100 | probes=2048 | 0.9748 | 1.040/1.034 | 0.877/0.985 | 4104/3670 | 4469/4448 | 0.828/0.865 | 0.695/0.718 | 0.83 |
| 1 in 100 | probes=256 | 0.7510 | 0.810/0.802 | 0.633/0.739 | 4770/4562 | 5313/4978 | 0.670/0.660 | 0.545/0.587 | 0.85 |
| 1 in 100 | probes=4096 | 0.9946 | 1.139/1.273 | 1.013/1.066 | 3115/3331 | 3804/3642 | 1.005/1.020 | 0.868/0.882 | 0.86 |
| 1 in 100 | probes=512 | 0.8550 | 0.838/0.850 | 0.696/0.715 | 4844/4272 | 5189/5174 | 0.667/0.720 | 0.565/0.593 | 0.83 |
| 1 in 1 | probes=0 | 1.0000 | 21.018/21.517 | 20.894/21.465 | 234/256 | 238/243 | 16.463/15.223 | 16.035/15.815 | 1.01 |
| 1 in 1 | probes=1024 | 0.9948 | 1.348/1.337 | 1.136/1.183 | 2845/3179 | 3009/3033 | 1.177/1.110 | 1.095/1.085 | 0.95 |
| 1 in 1 | probes=128 | 0.9450 | 1.048/0.867 | 0.716/0.724 | 4160/4463 | 4813/4742 | 0.753/0.742 | 0.647/0.645 | 0.86 |
| 1 in 1 | probes=256 | 0.9696 | 1.080/0.968 | 0.816/0.790 | 3641/3932 | 4483/4402 | 0.890/0.840 | 0.685/0.728 | 0.82 |
| 1 in 1 | probes=32 | 0.8620 | 0.769/0.811 | 0.627/0.643 | 4450/4873 | 5166/5465 | 0.690/0.655 | 0.545/0.573 | 0.83 |
| 1 in 1 | probes=512 | 0.9860 | 1.189/1.130 | 0.941/1.086 | 3474/3563 | 3573/4068 | 0.942/0.960 | 0.900/0.823 | 0.91 |
| 1 in 1 | probes=64 | 0.9074 | 0.817/0.894 | 0.692/0.655 | 4033/4495 | 5053/5148 | 0.732/0.708 | 0.598/0.583 | 0.82 |
| 1 in 1 | recall=0.9 | 0.9450 | 0.949/0.880 | 0.739/0.794 | 4507/4374 | 4531/4732 | 0.728/0.738 | 0.665/0.645 | 0.89 |
| 1 in 1 | recall=0.95 | 0.9696 | 1.097/0.927 | 0.815/0.861 | 4065/3737 | 4515/4272 | 0.802/0.843 | 0.705/0.748 | 0.88 |
| 1 in 1 | recall=0.99 | 0.9948 | 1.393/1.324 | 1.165/1.211 | 3013/2794 | 2982/3199 | 1.140/1.200 | 1.123/1.068 | 0.94 |

With the vectors in the row, server CPU fell under every filter and at every setting: by 26% to 29%
under 1 in 10,000 (0.265 to 0.295 ms against 0.367 to 0.405), 18% to 23% under 1 in 1,000 (0.407 to
0.445 against 0.515 to 0.555), 13% to 17% under 1 in 100 at the settings that read lists (at 2,048
lists 0.695 to 0.718 against 0.828 to 0.865; at 4,096 lists 0.868 to 0.882 against 1.005 to 1.020)
and 10% for its exact search, and 5% to 18% with no filter (near 0.97, 0.685 to 0.748 against 0.80
to 0.89; near 0.995, 6%). One client waited about 0.1 to 0.2 ms less. 8 clients got up to 40% more
queries a second under 1 in 10,000, and about the same near 0.995 with no filter. Recall did not change: the index and the
queries are the same. An exact scan of every row with no filter (15 to 16 ms of CPU) did not change:
it returns 10 rows too, and the scan of a million rows takes the time.

**Against Qdrant, in turn.** P88's Qdrant numbers were from another run. So we ran both again, in
turn on one machine state: Qdrant 1.20.3 with int8 in 2 segments (`default_segment_number` 2, which
gave one indexed segment and one empty one; its fastest setting in P87 and P88, where P87 calls it
"one segment"), then proven on the in-row table, then proven, then Qdrant; 500 queries, 8 clients. Qdrant
stayed up while proven ran: its CPU time did not move over any proven block. (Added after an audit:
the load of the four-index collection ended with status red, `optimizer=error='... Not enough space
available for optimization, needed: 8.41 GiB, available: 8.23 GiB'` (log.tsv, 05:37:52). All 1,000,000
vectors were indexed, in 2 segments, before the error; without rescoring it gave 0.9256 under 1 in
1,000 (P91's clean load: 0.9284) and with rescoring 1.0, so we keep the figures. We did not repeat the
load with room for the optimizer.) For 1 in 1,000 and
1 in 10,000, Qdrant's collection indexed all four filter fields (as P88's qrunD); for 1 in 100, only
m100 and m10 (as P88's qrunE, its best setting there). Each Qdrant load builds a new graph, so its
recall at a setting differs from P88's (0.9854 at ef 64 with oversampling 2, against 0.9800). Server
CPU a query; each cell gives the two runs:

| filter, recall | proven, vectors in the row | Qdrant 1.20.3, int8, 2 segments |
|---|---|---|
| 1 in 10,000, 1.0 | 1.0 (every setting): CPU 0.265 to 0.295 ms; one client 0.36 to 0.42 ms; 7,781 to 9,649 q/s | 1.0 (ef 64 to 512, oversampling 2): CPU 0.305 to 0.350 ms; 0.80 to 1.17 ms; 4,419 to 5,119 q/s |
| 1 in 1,000, 1.0 | 1.0 (every setting): CPU 0.415 to 0.490 ms; 0.53 to 0.58 ms; 5,396 to 6,750 q/s | 1.0 (ef 64 to 512, oversampling 2): CPU 0.472 to 0.513 ms; 0.97 to 1.21 ms; 3,639 to 3,958 q/s |
| 1 in 100, lowest | 0.9320 (1,024 lists): CPU 0.655 to 0.700 ms; 0.82 to 0.85 ms; 4,429 to 4,929 q/s | 0.8268 (ef 16): CPU 0.570 to 0.585 ms; 1.36 to 1.46 ms; 3,294 to 3,334 q/s |
| 1 in 100, ~0.985 | 0.9830 (2,560 lists): CPU 0.833 to 0.835 ms; 1.02 to 1.06 ms; 3,823 to 3,932 q/s | 0.9854 (ef 64, oversampling 2): CPU 0.832 to 0.928 ms; 1.87 to 2.18 ms; 2,294 to 2,553 q/s |
| 1 in 100, ~0.995 | 0.9946 (4,096 lists): CPU 0.910 to 0.983 ms; 1.12 to 1.14 ms; 3,429 to 3,650 q/s | 0.9960 (ef 128, oversampling 2): CPU 1.150 to 1.265 ms; 2.42 to 2.45 ms; 1,940 to 1,989 q/s |
| none, ~0.86 | 0.8620 (32 lists): CPU 0.587 to 0.613 ms; 0.68 to 0.70 ms; 4,679 to 4,946 q/s | 0.8700 (ef 32): CPU 0.758 to 0.770 ms; 1.62 to 1.82 ms; 2,621 to 2,719 q/s; 0.8086 (ef 16): 0.558 to 0.630 ms |
| none, ~0.97 | 0.9696 (256 lists): CPU 0.848 to 0.865 ms; 0.87 to 0.88 ms; 3,712 to 3,731 q/s | 0.9656 (ef 64, oversampling 2): CPU 0.910 to 0.988 ms; 2.02 to 2.25 ms; 2,351 to 2,375 q/s |
| none, ~0.985 | 0.9860 (512 lists): CPU 0.912 to 1.005 ms; 1.06 to 1.08 ms; 3,275 to 3,555 q/s | 0.9844 (ef 128, oversampling 2): CPU 1.378 to 1.400 ms; 2.52 to 2.63 ms; 1,770 to 1,911 q/s |
| none, ~0.995 | 0.9948 (1,024 lists): CPU 1.098 to 1.305 ms; 1.45 to 1.47 ms; 2,566 to 3,068 q/s | 0.9958 (ef 512, oversampling 2): CPU 4.267 to 4.652 ms; 6.46 to 6.77 ms; 681 to 754 q/s (0.9920 at ef 256: 2.155 to 2.600 ms) |
| none, exact | 1.0: CPU 18.7 to 18.9 ms; 24.2 to 26.0 ms; 202 to 207 q/s | 1.0: 329 to 339 ms (one client) |

With no filter, the same in turn (qrunG), on P87's collection (payload m100 and m10): the rows marked
"none" above.

Under 1 in 10,000, proven used 15% less server CPU than Qdrant at recall 1.0 (means 0.279 against
0.327 ms; the ranges do not overlap). Under 1 in 1,000, it used 8% less (0.443 against 0.483 ms); the
ranges overlap, as proven's slowest cell, 0.490, is above Qdrant's fastest, 0.472. Each of the two
rounds gave the same order. Under 1 in 100, near 0.985 the two were even (0.9830 at 0.833 to 0.835 ms, against
0.9854 at 0.832 to 0.928); near 0.995, proven used 15% to 28% less (0.9946 at 0.910 to 0.983, against
0.9960 at 1.150 to 1.265). Below 0.93, Qdrant used less: 0.8268 at 0.570 to 0.585 ms, and proven's
settings in this run started at 0.9320 (0.655 to 0.700 ms); in the run against TOAST, 512 lists gave
0.8550 at 0.565 to 0.593 ms. With no filter, proven used less at every recall: 5% to 14% less near
0.97, 27% to 35% less near 0.985, 3.3 to 4.2 times less near 0.995, and near 0.86 0.59 to 0.61 ms
against 0.76 to 0.77 for Qdrant at 0.8700. One client waited 37% to 78% less, and 8 clients got 50%
to 350% more queries a second; part of that is the client (P88: Qdrant's Python gRPC client uses about 0.35 ms
of CPU a query on the same cores, psycopg 0.12 ms).

proven's CPU in these runs was above its in-row CPU in the TOAST comparison an hour before: 5% to 12% under
1 in 100 (at 2,048 lists 0.765 to 0.808 ms against 0.695 to 0.718) and up to 20% with no filter
(0.848 to 0.865 against 0.685 to 0.728 near 0.97). While proven ran, Qdrant held 4 to 7 GB of memory
(idle); while Qdrant ran, Postgres was stopped. The rows above are as measured, not corrected.

**What it costs** (`costplain.py`; pg-fold; each table with its one proven index):

- Disk: none. Without its indexes the table takes about 3,906 MB against 4,000 (50 MB of heap, 3,906
  MB of TOAST and a 42 MB TOAST index; `sizes.sh`).
- A query that reads no vector, a parallel sequential scan (`SELECT count(*) ... WHERE id % 1000 =
  7`): 526 to 532 ms, against 22 to 30 ms. It reads 3.9 GB of pages, not 49 MB.
- An update of a column no index reads (a `note` column added for the test), 1,000 rows, the same
  rows twice, rolled back: 3,966 WAL bytes a row against 901, 4.4 times as many. The heap pages are
  full in both tables, so each new row version goes to another page and the index gets a new entry;
  in the row, that version carries its 3 kB vector. Right after a checkpoint, full-page images
  dominate both: 10,266 against 9,133 bytes a row.

**A build's temporary file and `temp_tablespaces`.** The first build of the in-row copy failed with
"could not write the build's temporary file: No space left on device": the disk had 2.2 GB free, and
the build writes its rows (3 GB at 1M of 768 floats) to a temporary file. Setting `temp_tablespaces`
to a tablespace in /dev/shm did not help: the file still went to `base/pgsql_tmp`. Postgres's
`OpenTemporaryFile` only uses the tablespaces that `PrepareTempTablespaces` has read for the
transaction, and pg_proven did not call it (Postgres's sorts and hash joins do). An administrator
who points `temp_tablespaces` at a large volume would have seen the build fill the data volume
instead. pg_proven aa67f3d calls `PrepareTempTablespaces` before it opens the file. Test X9 in
once.py builds a 5,000-row index twice, with `temp_tablespaces` set to an in-place tablespace and
unset, and reads the file's path from `log_temp_files`. On the old build (1a8a10c) it failed: both
files were in `base/pgsql_tmp`. On aa67f3d it passes: the first file is in
`pg_tblspc/16915/.../pgsql_tmp`, the second in `base/pgsql_tmp`. R1, X5 and X6 (rebuilds) pass too.

**What this shows.**

- Part of the gap to Qdrant under sparse filters was not the index: it was Postgres reading 10
  vectors back out of TOAST to compute their distances. In Qdrant the vectors are in memory next to
  the graph. With the vectors in the row, proven uses less server CPU than Qdrant under 1 in 10,000
  and 1 in 1,000 (at recall 1.0), the same near 0.985 under 1 in 100, and less near 0.995.
- Qdrant still uses less below about 0.93 recall under 1 in 100 (0.8268 at 0.57 to 0.59 ms; proven's
  least is 0.9320 at 0.66 to 0.70 ms).
- The setting is a trade, not a free gain: see the costs above. A table whose other columns are
  scanned or updated often can keep its vectors in a table of their own with STORAGE PLAIN (id,
  embedding, and the columns that searches filter on, since an index holds columns of one table),
  joined by id.
- Each Qdrant load gave a different graph and a different recall at the same setting; a comparison
  between two products needs each load measured, not one load's numbers reused.

## P91. One read of each returned row's vector; dead rows kept out of a fold when VACUUM skips the indexes (2026-12-11)

**The question.** P90 found that with the vectors in TOAST, proven read each returned row's vector
twice. The executor reads it once, to compute the distance and put the rows in order, because proven
hands out lower bounds. The scan reads it again, for the hidden ORDER BY column of the result. HNSW
and VectorChord read it once. Can the second read go?

**The change** (pg_proven, the planner hook in `policy.rs`). In `SELECT id ... ORDER BY embedding <=>
$1 LIMIT 10`, the plan keeps `embedding <=> $1` as a hidden (resjunk) column. Nothing above the
LIMIT reads it: Postgres's junk filter drops it from the result. The executor's reorder computes the
distance from its own copy of the expression (`indexorderbyorig`), not from the scan's target list.
So when the finished plan is a Limit (not `WITH TIES`) straight over a proven Index Scan with one
ORDER BY expression, and a hidden column of the Limit is exactly that expression and no visible
column reads it, the hook puts a typed null in the scan's target list there. Every other plan is left
as it was: a visible distance, `WITH TIES` (it compares that column), `FOR UPDATE` (a LockRows between),
a Gather, a Merge Append, a sort, a subquery. EXPLAIN VERBOSE shows the null. `proven.skip_unread_distance` (on by default; each user can set it) turns it
off, and a change of it makes the backend's saved plans again, as DISCARD PLANS does.

**Test X10** (once.py; 3,000 rows of `vector(768)`, kept in TOAST; index `(embedding vector_cosine_ops,
cat)`):

- EXPLAIN VERBOSE gives `NULL::double precision` in the scan's output with the setting on, and `<=>`
  with it off.
- 20 queries, and 20 more with `cat = 3` and `OFFSET 2`, give a sequential scan's rows in its order.
- The 20 queries read 999 TOAST pages (table and index) with the setting on, and 1,599 with it off:
  600 fewer, 3 pages for each of the 200 rows returned.
- A visible distance, `WITH TIES` and `FOR UPDATE` keep `<=>` in the scan's output, and the visible
  distances equal a sequential scan's.
- A prepared statement's generic plan gives a sequential scan's rows, and a change of the setting
  makes the plan again.

**At 1M** (`skiprun.sh`; pg_proven 122ffc2b on pg-fold; `cohere_1m` with its vectors in TOAST; index
`cohere_1m_proven`; on and off in turn at each setting, in two passes, the second with off first;
500 queries; server CPU a query with 8 clients, each cell giving the two passes):

| filter, setting | recall | server CPU ms, on | off | one client ms, on | off |
|---|---|---|---|---|---|
| 1 in 10,000, exact | 1.0000 | 0.335 / 0.338 | 0.367 / 0.342 | 0.445 / 0.427 | 0.477 / 0.434 |
| 1 in 10,000, 1,024 lists | 1.0000 | 0.333 / 0.337 | 0.372 / 0.342 | 0.432 / 0.414 | 0.466 / 0.438 |
| 1 in 1,000, exact | 1.0000 | 0.485 / 0.520 | 0.522 / 0.520 | 0.628 / 0.604 | 0.670 / 0.637 |
| 1 in 1,000, 1,024 lists | 1.0000 | 0.508 / 0.490 | 0.532 / 0.527 | 0.640 / 0.634 | 0.711 / 0.667 |
| 1 in 100, 1,024 lists | 0.9320 | 0.750 / 0.735 | 0.742 / 0.750 | 0.904 / 0.912 | 0.937 / 0.931 |
| 1 in 100, 2,048 lists | 0.9748 | 0.825 / 0.810 | 0.853 / 0.858 | 1.036 / 1.009 | 1.062 / 1.018 |
| 1 in 100, 4,096 lists | 0.9946 | 1.002 / 0.965 | 0.992 / 0.988 | 1.166 / 1.129 | 1.205 / 1.087 |
| none, 32 lists | 0.8620 | 0.625 / 0.635 | 0.673 / 0.655 | 0.711 / 0.734 | 0.744 / 0.756 |
| none, 256 lists | 0.9696 | 0.802 / 0.745 | 0.867 / 0.843 | 0.870 / 0.886 | 0.906 / 0.921 |
| none, 1,024 lists | 0.9948 | 1.192 / 1.142 | 1.190 / 1.280 | 1.343 / 1.331 | 1.335 / 1.371 |

In each pass, the mean of the ten cells fell 4.5% (0.954 and 0.955 of off). The setting was lower in
16 of 20 cells, equal in 1, and higher in 3, by 0.010 ms at most. Under 1 in 10,000 and 1 in 1,000
the saving was about 0.02 ms a query: 10 TOAST reads of about 2 µs. The two passes of one cell differ
by up to 0.09 ms (no filter, 1,024 lists, off: 1.190 and 1.280), more than the effect, so one cell
alone proves nothing. Under 1 in 100 the setting saved 0.5% to 4% by cell, inside that spread. One client waited 0.01 to
0.07 ms less in most cells. Recall did not change.

**In the row, again.** P90 compared the in-row table with the TOAST table on 1a8a10c, which read
twice. Its in-row figures (0.265 to 0.295 ms under 1 in 10,000, 0.407 to 0.445 under 1 in 1,000,
0.695 to 0.718 under 1 in 100 at 2,048 lists, 0.685 to 0.728 with no filter at 256 lists) are 8% to 16%
below TOAST with the setting on in this run. That compares runs an hour apart, not in turn, and P90
saw proven's CPU move 5% to 20% between such runs. The in-row copy was dropped for disk room, so it
was not run again in turn.

**A false start: dead rows in the cache.** The first run of the A/B gave 0.82 ms of server CPU under 1
in 10,000 (P90: 0.37), 2.1 ms for the exact search under 1 in 1,000, and recall 0.8306 at 1,024 lists
under 1 in 1,000 (P90: 1.0). The search's debug line (now with the rows kept) said `6000 of 1005000
rows kept` for the tenant of 1 in 1,000, which holds 1,000 rows. P90's cost test (`costplain.py`) had
updated that tenant's 1,000 rows in transactions it rolled back, in several runs: 5,000 dead row
versions, with the same vectors as the live rows. VACUUM found them on 35 of the table's 6,404 pages
(0.55%). Under 2%, Postgres skips index vacuuming: it calls no `ambulkdelete`, and leaves the rows'
line pointers dead (LP_DEAD) in the table. pg_proven's cleanup call (`amvacuumcleanup`) still folded
the delta, with no verdict, so the dead rows went into the cache. The filter then counted them as
kept, 6 rows for each live one. Each true neighbour had 5 dead copies at its own distance, and the
executor fetched each copy from the table to drop it. Under 1 in 1,000, the larger count also moved
the search from exact to 1,024 lists, hence the recall. `VACUUM (INDEX_CLEANUP ON)` forced index
vacuuming ("5000 dead item identifiers removed", 10 s), and the A/B above ran after it.

Server CPU a query in that run, against the clean run (setting on):

| filter, setting | with 5,000 dead copies | clean |
|---|---|---|
| 1 in 10,000, exact and 1,024 lists | 0.818 to 0.823 ms | 0.333 to 0.338 |
| 1 in 1,000, exact | 2.085 | 0.485 to 0.520 |
| 1 in 1,000, 1,024 lists | 3.260 (recall 0.8306) | 0.490 to 0.508 (1.0) |
| 1 in 100, 1,024 lists | 1.623 (recall 0.9420) | 0.735 to 0.750 (0.9320) |
| none, 1,024 lists | 1.182 | 1.142 to 1.192 |

Any Postgres index keeps such entries until a VACUUM vacuums the indexes, and HNSW's search skips
them at the cost of a table fetch each. For proven they also changed how a filtered search was
planned. A load that rolls back, or a batch that deletes part of a tenant, on under 2% of a large
table's pages, would leave them in place until the dead rows grow past 2%.

**The fix** (pg_proven, `amvacuumcleanup`). When it folds and no `ambulkdelete` ran in this VACUUM, it
first lists the table's LP_DEAD line pointers, reading only the pages that the visibility map does not
mark all-visible (Postgres never marks a page with LP_DEAD items all-visible). The fold leaves those
rows out, as it does for `ambulkdelete`'s verdict, and marks them in the index's pages. This is safe:
a dead line pointer comes from a pruning, which WAL-logged its own conflict horizon, so a standby has
cancelled the queries that could see the row before it replays the marks; and Postgres does not use
the line pointer again before a VACUUM that vacuums the indexes, which names the same ctid to the
index. A fold that the cleanup would not make (nothing unfolded) is still not made: dead rows that
were folded before stay until such a VACUUM, as in other indexes.

**Test X11** (once.py; 40,000 rows of `halfvec(32)`, about 540 pages; index `(embedding, cat)`;
autovacuum off). An INSERT of 300 rows of `cat = 3`, rolled back, then `VACUUM (VERBOSE)`: Postgres
says the index scan was bypassed. Postgres reports the index's rows at DEBUG2.

- On the old build (122ffc2b) the index then held 40,300 rows, and a search under `cat = 3`
  counted 4,300 rows kept of 40,300. On the new build (pg_proven 2512a00, library fc0f5af6), 40,000 and 4,000
  of 40,000.
- 20 searches under `cat = 3` give a sequential scan's rows on both builds: the executor drops the
  dead rows. The cost is in the count and the table fetches, not in the answers.
- A later `VACUUM (INDEX_CLEANUP ON)` names the same 300 ctids to the index: it still holds 40,000
  rows, and searches are exact.
- A committed DELETE of 60 rows that the cache holds (on the first 8 pages), and one row inserted so
  that the cleanup folds: the bypassed VACUUM leaves them out too (39,941 rows), and searches are
  exact.

**At 1M** (`dead1m.sh`; 2512a00 on pg-fold). Five updates of the tenant's 1,000 rows, each rolled
back, gave 5,000 dead rows again. Before VACUUM, the search counted 1,000 of 1,000,000 rows kept: a
fold had not yet taken the new records. `VACUUM (VERBOSE)` bypassed the index scan ("35 pages from
table (0.55% of total) have 5000 dead item identifiers") and took 7.4 s, folding all three proven
indexes of the table. After it, the search counted 1,000 of 1,000,000, where the old build had
counted 6,000 of 1,005,000. Server CPU a query with 8 clients, with the dead rows still in the table:

| filter, setting | after the bypassed VACUUM, 2512a00 | the same state on the old build | clean |
|---|---|---|---|
| 1 in 10,000, exact / 1,024 lists | 0.365 / 0.383 ms (1.0) | 0.818 / 0.823 (1.0) | 0.333 to 0.338 |
| 1 in 1,000, exact / 1,024 lists | 0.545 / 0.512 (1.0) | 2.085 / 3.260 (1.0 / 0.8306) | 0.485 to 0.520 / 0.490 to 0.508 |
| 1 in 100, 1,024 / 2,048 lists | 0.742 / 0.855 (0.9320 / 0.9748) | 1.623 / 1.895 (0.9420 / 0.9778) | 0.735 to 0.750 / 0.810 to 0.825 |

The new build's figures are within the spread of the clean run, or up to 13% above it, as runs
minutes apart differ here. A `VACUUM (INDEX_CLEANUP ON)` afterwards removed the 5,000 dead line
pointers in 63 ms: each index already had those rows out, so no new cache was written. In the false
start, the same VACUUM took 10.2 s, as each index wrote a new cache.

**Qdrant again, in turn, with the vectors in TOAST** (`qrunH.sh`; pg_proven 2512a00, library
fc0f5af6, on `cohere_1m` as pgvector stores it by default). The run repeats P90's in-turn run with
the vectors in TOAST: Qdrant 1.20.3, int8, 2 segments (as in P90: one indexed, one empty); 500 queries; 8 clients for server CPU and
queries a second, 1 client for latency. In each part, Qdrant ran, then proven twice, then Qdrant
(the Qdrant server used no CPU while proven ran). Part A used the collection with four payload
indexes (1 in 1,000 and 1 in 10,000); part B the collection with two (1 in 100 and no filter).
`pgbench.py` stops a run whose plan does not read the index. Server CPU a query, both runs of each:

| filter | proven | Qdrant |
|---|---|---|
| 1 in 10,000 | 1.0 at 0.355 to 0.405 ms at every setting (median 0.364) | 1.0 with rescoring at 0.322 to 0.387 (median 0.347); 0.9528 without it at 0.295 to 0.435 |
| 1 in 1,000 | 1.0 at 0.530 to 0.603 at every setting (median 0.549) | 1.0 with rescoring at 0.508 to 0.590 (median 0.527); 0.9284 without it at 0.503 to 0.612 |
| 1 in 100 | 0.9320 at 0.80 / 0.87; 0.9748 at 0.88 / 0.96; 0.9830 at 0.93 / 1.03; 0.9888 at 0.99 / 0.96; 0.9946 at 1.04 / 1.05 | 0.8298 at 0.54 / 0.56; 0.8976 at 0.80 / 0.87; 0.9812 at 0.80 / 0.85; 0.9922 at 1.10 / 1.27; 0.9952 at 1.68 / 1.83; 0.9954 at 2.71 / 3.38 |
| none | 0.8620 at 0.65 / 0.73; 0.9450 at 0.80 / 0.77; 0.9696 at 0.86 / 0.86; 0.9860 at 0.98 / 0.97; 0.9948 at 1.32 / 1.19 | 0.8634 at 0.68 / 0.66; 0.9566 at 0.97 / 1.05; 0.9804 at 1.47 / 1.44; 0.9892 at 2.28 / 2.71; 0.9932 at 4.46 / 4.10 |

What changed from the TOAST runs of P88 and P89 (pg_proven ddf301d and 1a8a10c, which read each
returned vector twice; different runs, so compare with care): under 1 in 10,000 Qdrant cost 13% less then, and 5%
less now in the medians, with ranges that overlap; under 1 in 1,000, 5% to 15% then, 4% now, with
ranges that overlap. Under 1 in 100 near 0.98, Qdrant still costs 14% to 17% less (0.9812 at 0.80
to 0.85 ms, against 0.9830 at 0.93 to 1.03, or 0.9748 at 0.88 to 0.96); both engines ran slower in
this run than in P88's (Qdrant's 0.98 then cost 0.71 to 0.78). Near 0.99 and above, proven costs less:
0.9946 at 1.04 to 1.05 against Qdrant's 0.9922 at 1.10 to 1.27, and 0.9952 at 1.68 to 1.83. Without
a filter the two are even near 0.86, and proven costs less above it: 1.5 times less near 0.98, and
3.1 to 3.7 times less near 0.99.

For a client, proven was faster under every filter: one client waited 0.45 to 0.55 ms against 0.88
to 1.37 under 1 in 10,000, and 0.69 to 0.83 against 1.22 to 1.44 under 1 in 1,000; 8 clients got
6,179 to 7,405 queries a second against 3,179 to 4,874, and 4,784 to 5,646 against 2,789 to 3,654.
Part of that is the client: Qdrant's Python gRPC client uses more CPU a query than psycopg (P88).

**Losses left.** With the vectors in TOAST, Qdrant costs up to 5% less server CPU under 1 in 1,000
and 1 in 10,000 (within the spread between runs), 14% to 17% less under 1 in 100 near 0.98, and less
under 1 in 100 below about 0.93. With the vectors in the row (P90), proven costs less under the two
selective filters, the two are even under 1 in 100 near 0.985, and Qdrant costs less there below
about 0.93.

## P92. Bytes written under steady writes; a VACUUM that skips the indexes with nothing unfolded (2026-12-11)

**The question.** Red-team round 9: "Each fold rewrites the whole cache, so under steady writes
proven wears out SSDs and floods WAL archives." P90's row 90 measured a churn round (80,000 rows
deleted and inserted, then a vacuum), not a steady load. `lab/vec/wear.py` (new) measures the bytes
a cluster writes in 30 minutes of steady writes, per engine.

**Method.** One cluster on /dev/shm (pg-sb, Postgres 18.7, pg_proven 2512a00, library fc0f5af6):
`fsync`, `synchronous_commit` and `full_page_writes` on, `wal_level = replica`, `checkpoint_timeout`
5 min, `max_wal_size` 4 GB, `shared_buffers` 1 GB, `proven.replaced_cache_keep = 0`. Per engine: 800,000
rows of Cohere 1M (halfvec, in the row) in `w (id int PRIMARY KEY, embedding halfvec)` with
autovacuum off; the index; VACUUM and CHECKPOINT. Then 4 writers, one row a transaction, insert 100
rows and delete 100 random live rows a second for 30 minutes, and `VACUUM w` runs every 10 minutes;
at the end one more VACUUM and a CHECKPOINT. Counted from before the writes to after the last
checkpoint: WAL bytes (`pg_stat_wal`), relation pages written and extended (`pg_stat_io`), and the
cache files pg_proven writes (their sizes, polled every 0.05 s, as `pg_stat_io` does not see them).
/dev/shm has no device counter, so device-level writes (the file system's own) are not measured.

**Results** (one run each, the same seeds, so the same rows are inserted and deleted):

| | proven | the table alone |
|---|---|---|
| rows inserted / deleted | 180,000 / 180,000 | 180,000 / 180,000 |
| folds (whole cache written) | 8, 4,856 MB (607 MB each) | |
| WAL | 3,655 MB (468,889 full-page images) | 3,424 MB (441,247) |
| relation pages written / extended | 3,097 / 206 MB | 2,787 / 98 MB |
| total | 11,608 MB | 6,211 MB |
| bytes a row changed (insert or delete) | 33,811 | 18,092 |
| the 3 VACUUMs | 3.0, 3.7, 2.9 s | 1.0, 1.2, 1.8 s |
| index pages before / after | 33 / 145 MB | 17 / 21 MB (the primary key) |

proven wrote 5.4 GB more than the table alone, 1.87 times its total; 4.9 GB of that is the 8 folds.
Its WAL was 7% more and its page writes 11% more (the delta records, which grew the index pages from
33 to 145 MB). The writers kept their rate throughout (no second behind, no error).

**Why 8 folds.** A fold runs when the unfolded rows pass 1/16 of the folded rows (50,000 here) and
at each vacuum that removes rows: 180,000 inserts made 3 or 4 folds, and the 4 vacuums the rest. So
the cost has two parts. Inserts cost about 16 times the cache's bytes a row (607 MB / 50,000 = 12 kB
a row inserted), at any table size, as the line grows with the table. Each vacuum that removes rows
costs one whole cache: at 10M, 7.1 GB. With autovacuum's default scale factor (0.2), a 10M table is
vacuumed after 2M dead rows, 3.5 kB a deleted row; with the 10-minute vacuums here, 607 MB each.

**A VACUUM that skips the indexes with nothing unfolded.** An audit of P91's fix (pg_proven
`2512a00`) found a gap. A VACUUM that finds dead rows on under 2% of the table's pages skips index
vacuuming, and pg_proven then folded only when it had new rows to fold. With nothing unfolded, the
cache kept rows that a fold took before they died, until a vacuum of the indexes. Searches dropped
those rows as they drop any dead row, so answers stayed right, but the cache stayed larger.
pg_proven `315b363` folds them out at that VACUUM also with nothing unfolded. It reads the table's
dead line pointers once a vacuum for all the table's proven indexes, at vacuum's cost limit. A later
VACUUM that finds the same dead line pointers writes nothing. If it cannot get the memory for the
list, it warns and keeps the rows, as before. The VACUUM now also reports the index's page count,
which `pg_class` showed as 0. once.py X11 has a new step for this: with nothing unfolded, 30 more folded
rows are deleted, a bypassed VACUUM leaves 39,911 rows in the index, searches stay exact, and a
second VACUUM writes no new cache. On `2512a00` that step fails: the index still holds 39,941
rows, the 30 dead ones with them, and `pg_class` shows 0 pages. On `315b363` it passes, and the full
suite passes (126 checks).

HNSW and VectorChord under the same load: to follow in this entry.

## P93. A bound on the distance, and windows over the scan: Supabase's two search functions (2026-12-11)

**The objection.** Supabase's documentation gives two SQL functions for vector search, and many
applications copy them as they are. A red-team agent asked whether pg_proven runs them as fast as
the plain `ORDER BY ... LIMIT` form that our benchmarks use. It did not.

- `match_documents` keeps the rows whose similarity passes a threshold:
  `WHERE embedding <=> q < 1 - match_threshold ORDER BY embedding <=> q LIMIT least(match_count, 200)`.
  When fewer rows than the LIMIT pass, the scan cannot know that no more will. It hands out rows
  past the threshold, the executor drops them, and the scan continues to the end of the table.
- `hybrid_search` fuses a full-text list and a vector list by reciprocal rank. Each list numbers
  its rows with a window, `row_number() OVER (ORDER BY embedding <#> q) AS rank_ix ... ORDER BY
  rank_ix LIMIT least(match_count, 30) * 2`. Postgres does not know that the window's numbers come
  out in order, so it sorts them: the sort reads every row of the window, and the scan hands out
  every row of the table.

`lab/vec/threshold.py` and `lab/vec/window.py` measure both on Cohere 1M in pg-fold (pg_proven,
one client, plans checked). Each threshold lies between two exact distances of the query, so that
0, 3, 10 or 50 rows pass. The LIMIT is 10 for thresholds and 60 for windows.

**Thresholds, before.** On pg_proven `315b363` (library a8fc0805), with 10 queries and a cap of
60 s a cell: when 0 or 3 rows pass, an exact search took 19 to 32 s, and a search of 1,024 lists
took 6.5 to 7.1 s. The cap stopped those cells after 2 to 9 queries. When 10 or more rows pass,
the LIMIT ends the scan: 28 to 30 ms exact, 2.4 to 2.7 ms at 1,024 lists.

**The fix (pg_proven `26c44d2`).** When the scan starts, it reads a bound on its ORDER BY distance
`d` from the quals the executor checks on its rows: `d < t`, `d <= t`, `t > d`, `t >= d`, or a
similarity, `c - d > s`, as `d < c - s`. The values `t`, `c` and `s` must be constants or
parameters of the statement, or `+`, `-` and casts of them. The scan reads each constant and
parameter as the executor does, and does the arithmetic itself, so a bound that the executor
could not compute (an overflow, a NULL) gives no bound and no new error. A parameter bound twice
(`$1` in the WHERE and `$3` in the ORDER BY, as drivers number them) counts as the same vector
when the two values are equal. An exact scan ends at its first row past the bound. A scan of some
of the lists hands out that row, and ends at the next call unless the executor found that row
dead. Then the scan goes on, so that the widening for dead rows still works. These quals no longer
make a generic plan search every list: they drop no row that the scan would not drop itself.

once.py X12 checks this on 20,000 rows in custom and generic plans, with `match_documents` as a
SQL function, an `EXECUTE`, a lateral subquery, and 1,417 deleted rows near the queries. All 165
searches give a sequential scan's rows. Custom and generic plans each end at the bound 60 times,
after 6 rows handed out.

**Thresholds, after.** On `26c44d2` (library b1118b83), 50 queries, cap 30 s. Median ms; `lt` is
`d < t`, `sim` is `1 - d > s`, `fn` is the SQL function:

| setting | form | 0 pass | 3 pass | 10 pass | 50 pass |
|---|---|---|---|---|---|
| exact, before | lt | 32,311 | 19,574 | 30.0 | 29.9 |
| exact, after | lt | 34.1 | 33.8 | 32.2 | 31.4 |
| exact, before | fn | 19,301 | 23,328 | 28.5 | 29.8 |
| exact, after | fn | 31.8 | 30.9 | 32.9 | 29.6 |
| exact, after | sim | 30.8 | 32.2 | 31.6 | 32.4 |
| 1,024 lists, before | lt | 7,105 | 6,932 | 2.60 | 2.73 |
| 1,024 lists, after | lt | 2.34 | 2.42 | 2.27 | 2.23 |
| 1,024 lists, before | fn | 6,612 | 6,493 | 2.59 | 2.39 |
| 1,024 lists, after | fn | 2.18 | 2.40 | 2.65 | 2.75 |
| 1,024 lists, after | sim | 2.12 | 2.37 | 2.33 | 2.38 |

Exact searches returned the rows that pass, recall 1.0, in every cell. At 1,024 lists, 10 and 50
passing gave recall 0.998 (one query of 50 returned 9 of the 10 rows that pass): the approximate
recall of those lists, the same as without a bound. One exact cell had a p99 of 385 ms (lt, 0
pass); the others had 56 to 65 ms.

The first run after the fix used thresholds in the wrong units: gt.f64 holds squared L2 distances,
twice the cosine distance for these unit vectors. We dropped its 16 rows before any commit and fixed
threshold.py. HNSW and VectorChord were not compared: pg-fold holds no index of theirs, and a 1M
HNSW build needs disk that this machine does not have free.

**Windows.** Reciprocal rank fusion in SQL numbers each list's rows with a window. `window.py`
runs three forms with LIMIT 60: `plain` (`ORDER BY embedding <=> q`), `dist` (`rank() OVER (ORDER
BY d)`, ordered by the distance), and `rank` (Supabase's `row_number() OVER (ORDER BY d) AS rank_ix
... ORDER BY rank_ix`).

- In the `dist` form the plan is Limit → WindowAgg → Index Scan. pg_proven `26c44d2` passes the
  LIMIT through the window to the scan (once.py X13). Before, the scan did not know the LIMIT: its
  first search prepared rows for 10, and it searched again for more. `proven.k = 10` (the setting
  `exact,k=10` below) prepares that same first search: 74 to 86 ms, against 31 to 33 ms.
- In the `rank` form the plan is Limit → Sort → WindowAgg → Index Scan. On `26c44d2` (library
  b1118b83) it took 35.0 s exact and 16.2 s at 1,024 lists, where recall at 60 fell to 0.77. With no
  LIMIT known, the first search prepares rows for 10. A later search of the same lists finds rows
  nearer than some already handed out, and cannot hand them out in order. That loss remains for any
  approximate scan with no LIMIT it can see, such as a cursor read in batches; REPORT lists it.

**The fix (pg_proven `eb5d203`).** After Postgres plans a query, pg_proven's planner hook takes such a
sort out of the plan where it changes no order. A window hands out its rows in the order it reads
them and numbers them in that order: with no PARTITION BY, `row_number()` goes up by one each row,
and `rank()` and `dense_rank()` never go down. So the hook takes out a sort under a LIMIT whose
first key is `row_number()` (or whose only key is `rank()` or `dense_rank()`), ascending, of the
window directly below it, with no PARTITION BY, over a proven index scan, and whose columns are the
window's. A scrollable cursor keeps the sort, because it reads backward. The scan also reads a
LIMIT of integer arithmetic, `least` and `greatest` over constants and parameters (Supabase's
`least(match_count, 30) * 2`), and does the arithmetic itself. `proven.skip_rank_sort = off`
turns the change off.

| setting | plain | dist | rank, before | rank, after |
|---|---|---|---|---|
| exact | 33.4 ms | 31.6 ms | 35,003 ms | 32.1 ms |
| 1,024 lists | 2.71 ms, 0.9925 | 2.97 ms, 0.9925 | 16,188 ms, 0.7708 | 3.31 ms, 0.9925 |
| exact, k=10 | 76.5 ms | 74.3 ms | 21,788 ms | 78.8 ms |

Medians of 20 queries (before: 2 to 4 queries, the 60 s cap). After: library a221f05e, a build of
`eb5d203` before the review below; the review's changes do not touch the search (a LIMIT is read
only above a scan of ours, one more integer cast, comments and tests). The plain and dist columns
are from the same run. Recall is of the true 60 nearest; exact cells all had 1.0. The
plain form's p99 of 381 ms is the run's first query, which mapped the cache.

**The first query of a connection.** X14 found a gap that the earlier changes to the finished plan
(P91's null for an unread distance) had too. Without `shared_preload_libraries`, a backend loads
pg_proven while Postgres plans the first query that uses a proven index, after the moment the
planner hook would have run. That plan kept its sort: a client that opens a connection for each
query would have waited 35 s for each hybrid search. Now, when the library loads inside a
transaction, the backend's saved plans are made again at their next use, as after `DISCARD
PLANS`, and for the rest of that transaction the executor makes the hook's changes to each plan it
starts. The policy rewrite for row-level security changes the query before it is planned, and the
first query of a cold connection still goes without it: right rows, more slowly.

once.py X14 checks, on 20,000 rows:

- 10 searches in each of 15 cases give a sequential scan's rows. The cases are custom and generic
  plans, Supabase's `hybrid_search` itself, WITH TIES, LATERAL with a LIMIT that depends on the
  outer row, an InitPlan, and the forms that keep the sort.
- The sort goes where it changes no order. It stays for DESC, for `rank()` with a second key, and
  with the setting off.
- The LIMIT `least(n, 30) * 2` reaches the scan in custom and generic plans.
- In cold connections, the first plan has no sort, a generic plan made as the library loads reaches
  the scan with its LIMIT, and the hidden distance is a null.
- A scrollable cursor keeps the sort and fetches backward. A cursor declared without SCROLL cannot
  fetch backward any more: Postgres allows that only where the plan can, as its manual says.

A review by a separate agent of the rewrite, the LIMIT arithmetic and X14 found no wrong result.
It noted that rows of equal `rank()` that cross the LIMIT may differ from the ones the sort kept
(SQL leaves their order open), that the check of the PARTITION BY guard cannot fail through SQL (a
PARTITION BY window always reads a sort), and that a LIMIT with an `int4` parameter was now read
at the start of every query. The scan now reads a LIMIT only when one of its scans is below it.

The full once.py suite on `eb5d203` passes: 139 checks, none failed.

## P94. The queries that Python frameworks send; a filter that keeps almost nothing (2026-12-11)

**The objection.** Benchmarks run the plain `ORDER BY embedding <=> q LIMIT k`. Applications run
what their framework writes: a join to a collection table, JSONB metadata filters in several
forms, server-side binds that become generic plans, literals, a similarity sorted descending, rows
stored before they were embedded. A buyer can ask whether pg_proven is still fast, and still
exact, on those queries.

**The forms.** A sub-agent read the current releases of five packages from PyPI and wrote down the
SQL each one sends: LangChain (`langchain-postgres` 0.0.19, both its PGVector and its
PGVectorStore), LlamaIndex (`llama-index-vector-stores-postgres` 0.10.0), Supabase's `vecs`
0.4.5, Haystack (`pgvector-haystack` 8.2.3), and Django and SQLAlchemy (`pgvector-python` 0.5.1).
None wraps the ORDER BY in a CTE or a window; hybrid search and score thresholds are applied in
Python. The forms differ in their filters, joins, binds and sort keys.

`lab/vec/frameworks.py` loads Cohere 1M as `halfvec(768)` into one table with framework-style JSONB
metadata (a category, a tenant, a year, a language, tags, and a key that 10 rows have), a
collection id for LangChain (four collections: 90%, 9%, 0.9% and 0.1% of the rows), a GIN index
(`jsonb_path_ops`) for vecs, and six more rows with category 5000, three of them with no embedding.
It runs 31 cases as each framework sends them: server-side binds (and the same statements under
`plan_cache_mode = force_generic_plan`), or literals. Each query is compared with the same query
planned with no index scans, distance by distance with ties allowed. The cluster runs from
`/dev/shm` (shared_buffers 1 GB; the table is 1,975 MB), one client, 10 queries a case, at most
60 s a case.

**Before (pg_proven `eb5d203`, library from `build=eb5d203` in log.tsv).** Every case but one gave
the reference's rows. Medians, proven against the reference plan (a parallel sequential scan, or
the GIN bitmap for vecs):

| case | proven | reference |
|---|---|---|
| LangChain, collection of 90% / 0.1% | 26 / 159 ms | 456 / 256 ms |
| LangChain, tenant 0.1% (jsonb_path_match) | 204 ms | 390 ms |
| LangChain, a tenant no row has | 9,717 ms | 385 ms |
| LangChain, a category no row of the collection has | 9,308 ms | 504 ms |
| LangChain PGVectorStore, year 4% (bind) | 75 ms | 449 ms |
| LangChain PGVectorStore, year 4% (forced generic plan) | 428 ms (sequential scan) | 449 ms |
| LlamaIndex, plain / category 1% / tenant IN 0.2% | 34 / 83 / 151 ms | 470 / 369 / 361 ms |
| vecs, `@>` category 1% | 78 ms | 15 ms (GIN) |
| vecs, `@>` language 25% / `= '"de"'` 25% | 52 / 80 ms | 224 / 545 ms |
| Haystack, category 1% | 90 ms | 475 ms |
| Haystack, category 5000 (3 of 6 rows have no embedding) | 9,387 ms, 3 rows | 482 ms, 6 rows |
| Django, plain / similarity DESC | 25 / 464 ms (sequential scan) | 480 / 478 ms |

Four findings:

1. *A filter that keeps almost nothing.* When no row or a few rows pass a filter the index does not
   hold, the scan handed out every row of the index in distance order. Each costs a random read of
   the table and the exact distance, about 9.4 µs, half of them reads that miss shared buffers: 9.3
   to 9.7 s, against 0.4 to 0.5 s for a parallel sequential scan. Postgres prices
   `jsonb_path_match` and `(meta->>'k')::numeric = v` at fixed shares (a third, and 0.5%), so
   it plans the index scan whatever the value.
2. *Rows with no embedding.* Haystack stores a document before it is embedded. The index does not
   hold NULL vectors (as pgvector's indexes do not), so where fewer rows than the LIMIT have both
   the category and an embedding, proven returns those (3) and the sequential scan also returns
   the NULLs, last (6). README already says this; it does not change.
3. *A selective filter with an index of its own.* vecs filters with `@>` under a GIN index. At 1%,
   the GIN bitmap and a sort take 15 ms, an exact proven scan 78 ms, and Postgres picks proven.
4. *Forms no index serves.* `ORDER BY 1 - (embedding <=> q) DESC` (a Django annotation sorted
   descending) reads the table, as with any Postgres vector index. A statement forced to a generic
   plan, with its filter as a parameter, reads the table too: P80 priced such plans as if their
   filter kept one row, so that Postgres's plan cache keeps the custom plans. Under the default
   `plan_cache_mode` the custom plans ran (75 ms).

**The fix for 1 (pg_proven `b237b85`).** Once an ordered scan has handed out a 32nd of the table's
rows (at least 1,000) and the plan still wants more, it reads the table once. It checks the scan's
index quals and filter on each row, in the scan's own expression context; computes the exact
distance of the rows that pass with the ORDER BY operator; maps heap-only tuples to the root of
their chain; leaves out the rows it handed out before; and hands out the rest sorted by distance.
With a LIMIT, it first estimates the rows still to read at the rate seen so far, and reads on
through the index while that is under a tenth of the table. It does not read the table when a
qual calls a volatile function or holds a subquery, the index has a predicate or holds sets, the
snapshot is not an MVCC snapshot, the table is not a heap table, or the scan runs in parallel mode.

once.py X15 checks it on 20,000 rows with heap-only tuples, a NULL vector and a zero vector: an
absent value, a rare value, a rare value under LIMIT 30, a 2% filter under LIMIT 100, LATERAL, a
generic plan, a cursor read to its end, a volatile qual and a partial index. All 90 searches give
a sequential scan's rows. The scan reads the table in the forms where it should (10 of 10
queries; 29 times in the LATERAL form) and not with the volatile qual or the partial index. X10,
X12, X13 and X14 still pass (21 checks).

**After (library 347f7dfb).** The two LangChain cases took 1.9 to 2.2 s (from 9.3 to 9.7), and the
Haystack case 1.8 s (from 9.4). The other cases changed by less than the run-to-run spread. Of
the 1.85 s, handing out 31,250 rows takes about 0.3 s and the pass over the table about 1.5 s; the
same query as a sequential scan in one process took 1.27 s, and with two workers 0.48 s. An index
scan cannot use parallel workers, so the drain stays about four times slower than Postgres's
parallel plan in this case. pgvector 0.8.7's HNSW would return no rows here quickly, which is
right only when no row passes. Where three rows pass, it returns those among its first
`hnsw.ef_search` candidates, or, with iterative scans on, those among the first
`hnsw.max_scan_tuples` rows it visits (20,000 by default).

**Review (pg_proven `af9d12c`).** A sub-agent read `b237b85` and found these faults:

1. A vector copied out of TOAST for its distance stayed in the query's memory until the query
   ended.
2. A qual could raise an error on a row that the index path never reached: a cast of a bad value,
   or any qual on a row with no vector. Such a query failed where it ran before.
3. `contain_volatile_functions` does not enter subqueries, so a volatile function in a correlated
   subquery did not stop the pass.
4. A plan entry for a scan that never began (a UNION ALL branch after its LIMIT was met) stayed in
   the backend. A later scan whose keys came to lie at the same address could take it.
5. Under a UNION ALL, the rows of the branches before counted as rows of the scan, which skewed
   its estimate of the rows still to read.

`af9d12c` fixes all five. The pass computes each distance in a memory context that it resets for
each row. It skips rows with no vector before it checks the quals. It runs in a subtransaction:
a data error (class 22) rolls the pass back, and the scan goes on through the index, so no query
fails that did not fail before. Other errors, such as a cancel, end the query. A subquery in the
quals, or parallel mode (where Postgres allows no subtransaction), stops the pass. Plan entries go
when the query's memory goes, and the estimate counts only the rows through the LIMIT since the
scan began. The rows of the pass are also handed out with no recheck, and HOT roots are read once
for each page.

once.py X16 adds 19 forms on 20,000 rows with HOT chains pruned by VACUUM, 30 rows inserted after
the build and 16 deleted before the searches: OFFSET, WITH TIES, a UNION ALL under the LIMIT (and
one whose LIMIT the first branch meets), a distance bound, L2, inner product, three subquery forms,
a bad cast on a row with no vector and on the row farthest from the query, a cursor fetched in
parts, a parallel worker, a guessed search, a partial index and 4,000 `vector(768)` rows in TOAST.
All give a sequential scan's rows, with no error. The pass ran in each form where it should, and
not for a 5% filter under LIMIT 100, a subquery, a parallel worker or a partial index. With the
bad cast on the farthest row, it rolled back in each of the 4 searches where the same search
without that row ran it. X10 and X12 to X16 pass (21 checks).

**Red team, round 11 (pg_proven `2faf662`).** A second sub-agent read `af9d12c` and found one more
fault. An uncorrelated subquery in the quals (an InitPlan, such as `meta->>'y' = (SELECT y FROM ys
WHERE id = 1)`) runs at its first use. When a cheaper qual rejected every row the index path handed
out, the pass ran the subquery first, inside its subtransaction, which then owned the subquery's
index scan. X16 "InitPlan, late" puts the only row that passes the cheaper qual farthest from the
query. On `af9d12c` all 10 searches failed: Postgres warned "resource was not closed: relation
ys_pkey" as the subtransaction ended, and the query failed with "relcache reference ... is not
owned by resource owner Portal". No search returned wrong rows. The pass now waits while a
parameter of the node still has its InitPlan pending; then all 10 searches give a sequential
scan's rows with no warning, and with the InitPlan's qual first, the pass runs as before. A failed
allocation for the pass's rows now leaves the scan as it was, where it would have aborted the
backend. The full once.py suite passed on `af9d12c` (143 checks), and X15 and X16 on `2faf662`.

Limits that stay, in README: the rows of the pass are sorted in memory, 16 bytes each, outside
`work_mem`. The estimate takes a row of the pass to cost a tenth of a row handed out, which is low
for a qual that costs more than reading the row. In a guessed search, rows nearer than the last row
handed out stay out. EXPLAIN's "Rows Removed by Filter" does not count the rows the pass checks.

**Collections as filter columns.** LangChain filters every query by its collection. With
`collection_id` as a filter column of the index (`--index coll`), the 0.1% collection took 1.7 ms
(from 140), 0.9% 2.7 ms (from 72), 9% 12 ms (from 49), and 90% 27 ms (as before); all gave the
reference's rows. The category that no row of the 0.1% collection has took 11 ms: the index
answers the collection, so the scan hands out only that collection's 1,000 rows.

**Finding 3: GIN against proven (`lab/vec/gincost.py`).** `meta @> '{...}'` filters, LIMIT 10,
medians of 8 queries, on the index with `collection_id` (the plain index gave the same within 8%):

| filter keeps | proven exact | proven, 128 lists | GIN + sort | Postgres picks |
|---|---|---|---|---|
| 10 rows | 2,167 ms | 2,505 ms | 0.9 ms | GIN |
| 0.1% | 563 ms | 719 ms | 1.5 ms | GIN |
| 1% | 73 ms | 9.8 ms | 16 ms | proven |
| 4% | 46 ms | 3.7 ms | 61 ms | proven |
| 25% | 39 ms | 2.4 ms | 252 ms | proven |

An exact scan loses to the GIN plan from about 3% down, and Postgres still picks it at 1%, with
`random_page_cost` at 4 or 1.1. A search of 128 lists wins from 1% up. No pricing of the scan
fixes this alone. Postgres prices the GIN plan at 34,145 and a parallel sequential scan of the
table at about 261,000, against real times of 16 ms and 480 ms: with `random_page_cost` at 4 on
data in memory, its random reads cost 13 times as much per millisecond as its sequential ones.
Priced to match the GIN plan, an exact scan would lose to the sequential scan where it is 2.5
times faster (LlamaIndex's tenant IN, 0.2%: 151 against 361 ms). README now says when to turn
index scans off for such a query, or to give the column to the index.

**Recall at `proven.recall` below 1 (pg_proven `35a9235` and `64d3c57`, library 1d14294a).** With `--set "SET
proven.recall = 0.99"` (and 0.95, 0.9), frameworks.py measures the share of the reference's rows
that each case finds, in place of requiring all of them. On `2faf662` (library e3ca240e), four
cases at 0.99, and three at 0.95 and at 0.9, found less than the target less 0.02. All of them
filter rows on a JSONB key the index does not hold. Share found and median time, before and after:

| case | 0.99 | 0.95 | 0.9 |
|---|---|---|---|
| LangChain, tenant 0.1% (jsonb_path_match) | 0.825 → 1.000; 66 → 90 ms | 0.825 → 1.000; 64 → 63 ms | 0.700 → 1.000; 41 → 71 ms |
| LangChain PGVectorStore, tenants `= ANY` 0.3% | 0.900 → 1.000; 40 → 53 ms | 0.875 → 0.975; 30 → 44 ms | 0.825 → 0.900; 25 → 42 ms |
| LlamaIndex, tenant IN 0.2% | 0.790 → 1.000; 94 → 102 ms | 0.770 → 0.960; 97 → 99 ms | 0.760 → 0.900; 77 → 73 ms |
| Haystack, language IS DISTINCT FROM (75%) | 0.940 → 1.000; 5.1 → 5.0 ms | 0.940 → 1.000; 4.6 → 5.2 ms | 0.940 → 1.000; 3.5 → 3.5 ms |

*The cause.* A trace with DEBUG1 notices (one case, the missed rows' distance ranks) showed it. A
search's lists find the nearest rows that pass only as far out as the LIMIT over the planned
share. The first search hands out about 2.5 times that many rows, and the kernel returns more
beyond them. A later search drops the rows nearer than the last row handed out, because the
executor has passed them. So when the filter keeps fewer rows than planned, a row that passes,
lies in a list the first search did not read, and is nearer than the last row handed out, is lost
for good. LlamaIndex's tenant IN at 0.95: the first search read 2,044 of 15,622 lists and handed
out about 3,250 rows; the rows it missed lay at distance ranks 3,300 to 4,900. Haystack's IS
DISTINCT FROM at 0.99: the search planned 10 rows and handed out 11 to 14, and the rows it missed
lay at ranks 10 to 13. A first try that only widened the later searches gave the same shares as
`2faf662` in every case.

*The fix.* Once the rows handed out pass the reach of the search's lists (the LIMIT over the share
for the first search, the rows it hands out for a later one), and after each 16th of that reach
again, the scan counts the rows that came through the LIMIT. It counts them against the rows the
executor has seen: the rows handed out, less the rows still in the executor's reorder queue. If a
binomial count at the share (taken as at most 0.9999) gives so few with a chance below one in
1,000, the scan stops handing out that search's rows, and the next search reads more lists. The
check is off in an exact scan and when `proven.probes` names the list count. Two earlier tries
missed: one took the rows with an upper bound past the last row handed out as held (about half of
them), and still missed LlamaIndex's q2 and Haystack's q0 to q2; one took the share as at most
0.999, and missed one failure in 8 rows (chance 0.008).

*The review (pg_proven `64d3c57`).* A sub-agent read `35a9235` and found two faults. First, a search
that came back with fewer rows than it needed widens itself, at last to every list, after the
scan set the reach of the lists it began with; the test could then fire on such a search, skip
its rows and, when the search held every row, end the scan with rows missing. once.py X17 (a)
builds that case: 4,000 rows, a partial index (so the scan never reads the table), a JSONB filter
the planner takes to keep 0.5% that keeps 8 rows, all between the 3,200th and the 3,990th nearest,
LIMIT 10 at 0.95. Second, the executor drops rows its snapshot does not see before its quals, and
the test counted them as rows the filter dropped: with one dead copy among the first 10 rows of a
plain LIMIT 10, it searched again. X17 (b) updates the 3 rows nearest each query (the old
versions dead, not vacuumed) and counts the searches again. The test now never runs once a search
has read every list, holds every row, or reads the table; when it says short, it counts the rows
handed out that the snapshot does not see on the table and leaves them out before it decides; and
it checks after each 16th more rows handed out, so that counting the executor's queue costs
little. The share now includes the estimated share of rows that pass an array qual's signature
only by chance. On `64d3c57` the framework cases found the same shares as on `35a9235` at every
target, in the same or less time (LangChain's 0.1% tenant at 0.95: 107 → 63 ms), and check.sql
and X10 to X16 pass. X17 (a) passes on both libraries. On d1637ac2 the first search of its case also read every list (its DEBUG1 line says 0 lists), so the case guards against the first fault but does not show it. X17 (b) shows the second fault: on d1637ac2 all 10 searches searched again for the dead copies, and on 1d14294a none did. Both libraries miss 2 of the 30 nearest rows, as the same searches do before the updates (an approximate search at 0.95). The full once.py suite on 1d14294a passed 144 of 145 checks. The one that failed was X17 (b) in its first form, which required all 30 nearest rows; the form with the control passes.

The other cases changed by less than the run-to-run spread, except vecs's `@>` category at 1%,
29 → 18 ms at 0.95, and vecs's `@>` language, 1.000 → 0.960 at 0.95 (above 0.93). The cases where
the filter keeps no row or 3 rows still take 2.0 to 2.3 s. check.sql passes in full: its check of
the 300 or 304 list counts had failed the same way on `2faf662` (no count found all 10 for all 30
queries), and `c66c0b7` corrects it. The full once.py suite passes on `35a9235` (143 checks).

**Where the drain costs most (`lab/vec/cliff.py`, library d1637ac2).** A filter that keeps exactly
one row (`id + 0 = x`, which no index serves), LIMIT 1, with the row that passes at a chosen rank
in distance order: 3 queries, 3 runs each, medians. The parallel plan (enable_indexscan off) is
the reference.

| rank of the row that passes | proven | table pass ran | parallel plan |
|---|---|---|---|
| 5,000 | 172 ms | 0 of 9 | 286 ms |
| 15,000 | 362 ms | 0 of 9 | 307 ms |
| 25,000 | 1,282 ms | 9 of 9 | 319 ms |
| 30,000 to 990,000 | 1,182 to 1,261 ms | 9 of 9 | 285 to 310 ms |

With EXPLAIN (ANALYZE, BUFFERS), every read was a shared-buffer hit (7,103 at rank 5,000, 20,628 at
rank 15,000), and ranks 100 and 1,000 took 62 to 69 ms. So the time before the pass goes mostly
to the exact searches: the first prepares 2,188 rows (62 ms), and each later search four times
as many (about 100 ms, then about 200 ms). At rank 25,000 the scan handed out 31,250 rows (rows
the executor still held to sort count as handed out) and then read the table. The pass kept no
row, because the row that passes was among those handed out. An exact scan under such a filter
is slower than the parallel plan once the row that passes lies past about the nearest 1% of the
table, and at most about four times slower once the pass runs. An index scan cannot use parallel
workers, and the pass alone costs about what a sequential scan costs in one process.

**Against HNSW and VectorChord on the same SQL.** On the same cluster and table, one index at a
time (frameworks.py `--index`; the proven index dropped while the other ran):

- pgvector's HNSW as a framework creates it: m 16, ef_construction 64. Build 249.7 s, 1,952 MB.
- VectorChord's vchordrq as `pgbench.py` builds it for 1M rows: 2,000 lists, residual
  quantization. Build 97.6 s, 1,763 MB.

HNSW ran with `hnsw.iterative_scan = relaxed_order` (pgvector 0.8's filtered setting) and
`ef_search` 40 or 200; a third run added `hnsw.max_scan_tuples = 1000000`. VectorChord ran with
`probes` 80 or 320, `epsilon` 1.9 and `prefilter` on. proven ran at `proven.recall` 0.95 on
library 1d14294a, with no statistics and with statistics on the JSONB expressions (below). Each
cell gives the share of the reference's rows found (left out at 1.000) and the median time, for
the first mode of each case. The reference column is the plan with no index scans.

| case | mode | proven 0.95 | proven 0.95 stats | HNSW ef40 | HNSW ef200 | VChord p80 | VChord p320 | reference |
|---|---|---|---|---|---|---|---|---|
| lc1 c0 | bind | 1.9 ms | 1.8 ms | 10 ms | 25 ms | 0.975 / 12 ms | 0.975 / 27 ms | 488 ms |
| lc1 c1 | bind | 4.6 ms | 5.0 ms | 0.950 / 11 ms | 25 ms | 8.6 ms | 24 ms | 296 ms |
| lc1 c2 | bind | 0.975 / 19 ms | 0.975 / 21 ms | 0.825 / 56 ms | 0.875 / 53 ms | 0.925 / 26 ms | 0.975 / 42 ms | 286 ms |
| lc1 c3 | bind | 110 ms | 0.975 / 89 ms | 0.925 / 91 ms | 0.925 / 119 ms | 0.800 / 91 ms | 0.950 / 110 ms | 268 ms |
| lc1 c0 tenant (jsonpath, 0.1%) | bind | 63 ms | 62 ms | 0.925 / 81 ms | 0.925 / 114 ms | 0.700 / 44 ms | 0.950 / 77 ms | 432 ms |
| lc1 c0 tenant absent (jsonpath) | bind | 1840 ms | 1885 ms | 188 ms | 224 ms | 214 ms | 955 ms | 435 ms |
| lc1 c3 cat (jsonpath) | bind | 1913 ms | 2156 ms | 188 ms | 230 ms | 239 ms | 982 ms | 507 ms |
| lc1 c0 lang (jsonpath, 25%) | bind | 2.9 ms | 3.9 ms | 0.975 / 5.5 ms | 23 ms | 0.975 / 12 ms | 34 ms | 539 ms |
| lc1 c0 cat IN (2%) | bind | 15 ms | 17 ms | 0.950 / 18 ms | 0.950 / 16 ms | 0.925 / 21 ms | 33 ms | 455 ms |
| lc1 c0 mmr k=20 | bind | 0.975 / 3.4 ms | 0.975 / 4.6 ms | 0.975 / 4.2 ms | 0.995 / 14 ms | 0.970 / 11 ms | 0.995 / 25 ms | 526 ms |
| lc2 year (4%) | bind | 21 ms | 7.4 ms | 0.975 / 9.3 ms | 0.975 / 12 ms | 0.950 / 13 ms | 24 ms | 441 ms |
| lc2 tenants ANY (0.3%) | bind | 0.975 / 44 ms | 0.975 / 40 ms | 0.875 / 90 ms | 0.900 / 99 ms | 0.875 / 51 ms | 68 ms | 425 ms |
| lc2 lang (25%) | bind | 24 ms | 3.0 ms | 0.975 / 3.1 ms | 14 ms | 0.975 / 11 ms | 22 ms | 447 ms |
| li plain | literal | 2.1 ms | 2.0 ms | 0.990 / 3.1 ms | 9.9 ms | 0.990 / 11 ms | 22 ms | 470 ms |
| li cat float (1%) | literal | 37 ms | 0.970 / 26 ms | 0.950 / 72 ms | 0.940 / 77 ms | 0.850 / 28 ms | 0.960 / 46 ms | 362 ms |
| li tenant IN (0.2%) | literal | 0.960 / 99 ms | 0.990 / 78 ms | 0.800 / 120 ms | 0.800 / 131 ms | 0.730 / 75 ms | 0.930 / 82 ms | 345 ms |
| li tags contains (2%) | literal | 0.980 / 21 ms | 0.980 / 27 ms | 0.940 / 28 ms | 0.940 / 38 ms | 0.930 / 19 ms | 31 ms | 424 ms |
| li lang (25%) | literal | 28 ms | 0.990 / 3.6 ms | 0.970 / 3.6 ms | 0.980 / 10 ms | 0.980 / 11 ms | 25 ms | 457 ms |
| li mmr k=40 | literal | 0.965 / 4.7 ms | 0.965 / 4.4 ms | 0.938 / 5.0 ms | 0.990 / 11 ms | 0.968 / 13 ms | 0.998 / 29 ms | 506 ms |
| li async cat (1%) | bind | 37 ms | 0.970 / 26 ms | 0.950 / 79 ms | 0.940 / 75 ms | 0.850 / 23 ms | 0.960 / 42 ms | 407 ms |
| vecs cat @> (1%) | literal | 16 ms | 15 ms | 13 ms | 14 ms | 0.850 / 14 ms | 0.960 / 25 ms | 15 ms |
| vecs lang @> (25%) | literal | 0.960 / 4.7 ms | 6.5 ms | 0.920 / 3.7 ms | 0.970 / 9.9 ms | 0.950 / 7.7 ms | 17 ms | 426 ms |
| vecs rare @> (10 rows) | literal | 0.7 ms | 1.0 ms | 0.8 ms | 0.9 ms | 0.020 / 213 ms (0.2 of 10 rows) | 0.090 / 952 ms (0.9 of 10 rows) | 1 ms |
| vecs lang = (25%) | literal | 27 ms | 0.980 / 4.0 ms | 0.960 / 5.4 ms | 8.8 ms | 0.950 / 16 ms | 0.990 / 30 ms | 470 ms |
| vecs year > (16%) | literal | 0.970 / 3.9 ms | 0.970 / 4.7 ms | 0.930 / 5.8 ms | 0.960 / 9.5 ms | 0.930 / 12 ms | 0.980 / 27 ms | 418 ms |
| hs cat (1%) | bind | 38 ms | 0.970 / 36 ms | 0.950 / 84 ms | 0.940 / 71 ms | 0.850 / 30 ms | 0.960 / 64 ms | 393 ms |
| hs cat 5000 (3 of 6 rows NULL) | bind | 1917 ms (3 of 6 rows) | 506 ms | 0.000 / 204 ms (0 of 6 rows) | 0.000 / 199 ms (0 of 6 rows) | 0.033 / 220 ms (0.1 of 6 rows) | 0.133 / 988 ms (0.4 of 6 rows) | 381 ms |
| hs lang IS DISTINCT FROM (75%) | bind | 5.2 ms | 3.5 ms | 0.980 / 5.3 ms | 19 ms | 0.990 / 12 ms | 30 ms | 654 ms |
| dj plain | literal | 1.9 ms | 1.4 ms | 3.3 ms | 9.8 ms | 9.0 ms | 26 ms | 513 ms |
| dj alias | literal | 2.3 ms | 1.8 ms | 3.3 ms | 12 ms | 9.4 ms | 29 ms | 538 ms |
| dj bound 0.5 | literal | 3.0 ms | 3.0 ms | 3.5 ms | 11 ms | 9.1 ms | 27 ms | 583 ms |
| dj similarity DESC | literal | 494 ms | 404 ms | 457 ms | 438 ms | 1505 ms | 1549 ms | 538 ms |
| sa bind | bind | 2.0 ms | 1.7 ms | 6.8 ms | 24 ms | 10.0 ms | 26 ms | 491 ms |

A case counts as a win when one index finds at least the other's share less 0.005 in less than
0.9 times its time, or a share at least 0.02 higher:

| proven | against | proven wins | proven loses | within 10% |
|---|---|---|---|---|
| 0.95 | HNSW, ef_search 40 | 29 | 3 | 1 |
| 0.95 | VectorChord, 80 probes | 31 | 2 | 0 |
| 0.99 | HNSW, ef_search 200 | 28 | 4 | 1 |
| 0.99 | VectorChord, 320 probes | 26 | 3 | 4 |
| 0.99 | HNSW, ef_search 200, max_scan_tuples 1,000,000 | 26 | 4 | 3 |

Where HNSW and VectorChord lose, they mostly lose rows. Under the tenant filters (0.1 to 0.3% of
rows), HNSW finds 0.80 to 0.925 of the true rows in 81 to 131 ms, and VectorChord with 320 probes
0.93 to 1.000 in 68 to 82 ms; proven at 0.95 finds 0.960 to 1.000 in 44 to 99 ms. Under vecs's
`@>` on a key that 10 rows have, VectorChord finds 0.02 to 0.09 of them in 213 to 952 ms (the GIN
plan takes 1 ms, and Postgres picks it with HNSW and with proven).

proven loses in two kinds of case:

1. *Filters that keep no row* (LangChain's tenant that no row has, and a category that no row
   of the collection has, both by `jsonb_path_match`). proven takes 1.84 to 1.91 s; HNSW 188 to
   230 ms; VectorChord 214 ms with 80 probes and 955 to 982 ms with 320; the parallel plan 0.39
   to 0.51 s. HNSW is fast here because its iterative scan stops: after `max_scan_tuples` rows
   (20,000 by default) or when it fills its memory (`hnsw.scan_mem_multiplier`), it returns what
   it has. Its answer of no rows is right only because no row passes. In Haystack's category
   5000, where 3 rows with embeddings pass, HNSW returns none of them in 199 to 211 ms, also with
   `max_scan_tuples` at 1,000,000, and VectorChord 0.1 to 0.4 of them in 220 to 988 ms. proven
   returns all 3 in 1.9 s, by an exact scan that ends in a pass over the table in one process.
   (The 3 rows with no embedding are in no vector index; the parallel plan returns them last.)
2. *JSONB filters that keep a large share, with no statistics.* `meta->>'lang' = 'ja'` keeps
   25% of the rows. Postgres has no statistics on the expression and takes 0.5% (its default for
   an equality), and proven sizes its search for that share: about 50 times as many lists as 25%
   needs. LangChain's PGVectorStore language filter: proven 24 ms, HNSW 3.1 ms; LlamaIndex's:
   28 against 3.6 ms; vecs's `=`: 27 against 5.4 ms; PGVectorStore's year (4%): 21 against
   9.3 ms. HNSW's iterative scan does not use the estimate.

*Statistics on the expressions.* `frameworks.py stats` makes one statistics object a filtered
JSONB expression (`CREATE STATISTICS docs_meta_0 ON (meta->>'lang') FROM docs`, ten in all; Postgres
14 and later), then `ANALYZE docs`. Postgres then estimates each filter's share from the rows.
At 0.95, with statistics:

| case | proven 0.95 | with statistics | HNSW, ef_search 40 |
|---|---|---|---|
| PGVectorStore language (25%) | 24 ms | 3.0 ms | 0.975 / 3.1 ms |
| LlamaIndex language (25%) | 28 ms | 0.990 / 3.6 ms | 0.970 / 3.6 ms |
| vecs language `=` (25%) | 27 ms | 0.980 / 4.0 ms | 0.960 / 5.4 ms |
| PGVectorStore year (4%) | 21 ms | 7.4 ms | 0.975 / 9.3 ms |
| LlamaIndex tenant IN (0.2%) | 0.960 / 99 ms | 0.990 / 78 ms | 0.800 / 120 ms |
| Haystack category 5000 (3 of 6 rows pass) | 1,917 ms | 506 ms | 0 of 6 rows / 204 ms |

With statistics, Postgres picks the parallel plan for Haystack's category 5000 (506 ms), as it
should. Three cells lose a little share and stay above the target: LlamaIndex's category as a
float, 1.000 → 0.970; Haystack's category, 1.000 → 0.970; LangChain's smallest collection,
1.000 → 0.975. The filters that keep no row take as long as before: `jsonb_path_match` is a
function call, not an expression the statistics cover. README now advises statistics on each
JSONB expression an application filters by, or the key as a filter column of the index.

**Plans forced generic (pg_proven `b468b9d` and `7c2a81b`, library d8a7cda8).** Under
`plan_cache_mode = force_generic_plan`, four cases bind their filter's value and the LIMIT as
parameters (LangChain's PGVectorStore year, tenants and language; LlamaIndex's async category).
proven's index then lost to a parallel sequential scan, 364 to 447 ms, where HNSW at `ef_search` 40
took 3.0 to 37 ms (0.875 to 0.975 of the rows) and VectorChord at 320 probes 16 to 26 ms (0.96 to
1.000). The cause was P70's fix for generic plans. A plan whose filter holds a parameter was priced
as if the filter kept one row, so that in auto mode the plan cache keeps making plans for the
values; and a scan with a guessed share read every list, because a search sized by the guess lost
rows for good. Forced, the price made the planner take the sequential scan even where the exact
scan would take 39 to 73 ms.

The share test (`64d3c57`) now catches a search whose rows pass less often than its share says, so
the guess need only size the first search. `b468b9d` prices a plan forced generic from the guess
and lets the share test replace the search of every list. A sub-agent reviewed it and found:

- *Certain:* where the share test cannot run, a guessed search now lost rows for good: no LIMIT
  in reach of the scan (an Incremental Sort above it for `ORDER BY embedding <=> $1, id`, a cursor,
  `LIMIT (SELECT ...)`), or `proven.probes` set. `7c2a81b` reads every list again there.
- *Likely:* a value far rarer than the guess, where a B-tree on the column served the old plan in
  about 1 ms, would now take the proven scan and its exact searches. `7c2a81b` prices the plan at a
  tenth of the guessed share.
- *Possible:* the setting is read when the plan is made, and Postgres keeps a saved plan when it
  changes; `EXPLAIN (GENERIC_PLAN)` and SPI's CURSOR_OPT_GENERIC_PLAN make generic plans the
  setting does not name. `7c2a81b` prices those as forced (the planner hook records the option);
  the saved-plan cases are documented.
- *Certain:* check.sql's case passed with or without the share test. once.py X18 now tests the
  mechanism: 20,000 rows, `price < $2` at 0.95, forced generic. A value that keeps 1% found 0.985 of
  the true rows, and every one of its 20 queries searched again, wider; 30% found 0.945; the first
  search read 90 lists, not all. Ordered by distance and then id (an Incremental Sort), and with
  `proven.probes` set, each search read every list and all 20 queries gave the exact rows. In auto
  mode, 8 runs still got plans for the values.

On d8a7cda8, against 1d14294a (medians, share found):

| case, forced generic | 0.99 | 0.95 | 0.9 |
|---|---|---|---|
| PGVectorStore year (4%) | 420 → 25 ms | 434 → 22 ms | 447 → 17 ms |
| PGVectorStore tenants `= ANY` (0.3%) | 392 → 64 ms | 1.000 → 0.975; 406 → 56 ms | 1.000 → 0.950; 396 → 45 ms |
| PGVectorStore language (25%) | 408 → 26 ms | 439 → 20 ms | 424 → 18 ms |
| LlamaIndex async category (1%) | 364 → 40 ms | 404 → 34 ms | 1.000 → 0.940; 393 → 29 ms |

No case found less than the target less 0.02 at any target, and the same queries with values in
the SQL took the same time as before. One case changed plan between the runs: vecs's `@>` category
at 1%, a GIN bitmap scan (13 to 16 ms) before and a proven scan after (20 to 34 ms; 0.910 at 0.9).
Both libraries plan it the same on the same statistics: the ANALYZE after the statistics run took a
new sample, and Postgres now estimates 2% for the filter. check.sql passes (199 s, no false line),
and the full once.py suite passes (148 checks).

The correlated-filter cases (P63) show the same change on a million rows. pg-fold's cohere 1M
table, a proven index only, forced generic, medians of 100 queries:

| filter, forced generic | 1d14294a, every target | d8a7cda8 at 0.9 / 0.95 / 0.99 |
|---|---|---|
| `price < 10` (10%) | exact, 56 to 58 ms | 0.932 / 0.973 / 0.995 in 3.7 / 4.4 / 6.2 ms |
| `price < 1` (1%) | exact, 152 to 155 ms | 0.937 / 0.983 / 0.997 in 30 / 35 / 42 ms |
| same topic and `price < 10` | exact, 21 to 22 ms | 0.997 / 1.000 / 1.000 in 4.2 to 4.4 ms |
| far topic and `price < 10` | exact, 19 to 20 ms | 0.995 / 0.998 / 0.991 in 4.1 to 4.8 ms |

The exact setting took the same time on both libraries (57 and 157 ms). In auto mode both
libraries gave the same results: `price < 1` found 0.944 / 0.979 / 0.998 in 12 to 17 ms, and
`price < 10` found 0.942 / 0.979 / 0.995 in 2.3 to 3.6 ms. At 1%, a plan forced generic is now about 2.5 times
slower than a custom plan, not 9 to 13 times, and finds the target. No query came up short.

## P95. One partition per tenant: proven against an HNSW index on each partition (2026-12-12)

**The question.** Many applications keep each tenant in a partition of its own
(`PARTITION BY LIST (tenant)`), and Postgres gives each partition its own index. Two objections
meet here. Round 11: a search across tenants reads every partition through a Merge Append, which
starts each partition's index scan, so an index with a high fixed cost a scan loses. Round 12: the
multi-tenant comparisons (P52, P67) set proven against one HNSW index over all tenants, not against
an HNSW index on each tenant's partition, which is how HNSW users keep tenants apart.

**Method.** `lab/vec/partitions.py` (new): the 1M rows of frameworks.py's `docs` that have a vector
(Cohere 1M, `halfvec(768)`), in 100 partitions, the tenant being the row's id mod 100 (10,000 rows a
partition). One index at a time on the partitioned table, so each partition has its own: proven
with its defaults, or HNSW with pgvector's defaults (m 16, `ef_construction` 64). Cases: one tenant
(as a literal, as a server-side bind, and as a generic plan, where Postgres prunes at run time),
three tenants by `IN`, and all tenants at LIMIT 10 and LIMIT 100. 20 queries a case, one client;
each query is compared with the same query planned with no index scans, distance by distance with
ties allowed, and each plan is checked for the partitions it reads. The fw cluster on /dev/shm
(pg-F, Postgres 18.7), pg_proven `7c2a81b` (library d8a7cda8). Two runs: shared_buffers 1 GB,
each index once; then 3 GB, each index built once and each setting run twice (a and b). The table is
1,566 MB.

The first HNSW builds stopped at the harness's 120 s `statement_timeout`; partitions.py now sets it
to 0 for the build.

**Results at 3 GB** (medians in ms, recall in parentheses; the ranges cover the three forms of one
tenant and the two runs):

| case | proven 0.95 | proven 0.99 | proven exact | HNSW `ef_search` 40 | HNSW `ef_search` 200 | no index |
|---|---|---|---|---|---|---|
| one tenant | 0.76 to 0.87 (0.950) | 0.82 to 0.86 (0.995) | 1.07 to 1.19 | 1.51 to 2.00 (0.960) | 2.97 to 3.30 (0.990) | 4.6 to 9.2 |
| three tenants, `IN` | 1.65 to 1.74 (0.970) | 1.79 (0.990) | 2.20 | 4.18 to 4.40 (0.995) | 11.65 (1.000) | 21.8 to 23.3 |
| all tenants | 46.1 to 46.3 (0.995) | 56.2 (1.000) | 91.8 | 188 to 197 (0.975) | 442 (1.000) | 280 to 302 |
| all tenants, LIMIT 100 | 74.8 to 76.3 (0.986) | 88.8 (0.997) | 126.7 | 197 to 200 (0.983) | 475 (0.999) | 274 to 302 |

Builds: proven 63.7 s and 166 MB of index pages (the harness did not count its cache files, which
are not relation pages); HNSW 142.3 s and 1,953 MB.

**Results at 1 GB** (one run): one tenant, proven 0.88 to 1.17 ms at 0.95 and 1.18 to 1.39 exact,
HNSW 2.0 to 2.1 ms at 0.96 and 3.0 to 3.8 at 0.99; three tenants, proven 1.96 ms (0.970), HNSW 5.6
(0.995); all tenants, proven 49 ms (0.995) and 97 exact, HNSW 294 ms (0.990) and 1,023 (1.000); all
tenants at LIMIT 100, proven 75 ms (0.986) and 139 exact, HNSW 281 (0.985) and 1,067 (0.998). The
plan with no index took 530 to 613 ms across all tenants. HNSW's 100 indexes (1,953 MB) do not fit in
1 GB of shared buffers. Builds: proven 65 to 71 s, HNSW 154 s.

**What it shows.** In one tenant's partition, proven at 0.99 took 0.82 to 0.86 ms, against 2.97 to
3.30 ms for HNSW at 0.99; at the lowest settings, 0.76 to 0.87 ms against 1.51 to 2.00. Across all
100 partitions the Merge Append starts 100 scans: proven's exact search (92 ms) took less than
HNSW at `ef_search` 40 (188 to 197 ms, 0.975) and than the plan with no index (280 to 302 ms).
HNSW at 200 took longer than the plan with no index there. The loss: across three tenants HNSW at
its lowest setting found more of the true rows (0.995 against proven's 0.970 at 0.95, which met its
target); proven at 0.99 found 0.990 in 1.79 ms against HNSW's 0.995 in 4.2 to 4.4.

**The share test under a Merge Append.** Round 12 found that each partition's scan reads the LIMIT's
position, which counts rows from every partition, as its own rows: under a filter the planner
overestimates, the share test could fire late. once.py X21 tests it: 100,000 rows in 8 hash
partitions and in one table, `proven.recall` 0.95, LIMIT 10, 20 queries, two JSONB filters the
planner takes at 0.5% and 1% where 12 rows and 0.2% pass. The partitioned table found 1.0 and 0.99 of
the true rows, against 0.98 and 0.965 for the one table, on the library before and after round 12.
The extra count is at most the LIMIT less one row, and each partition's scan searches for the whole
LIMIT on its own, so each searches more than one table's scan would. We did not change the count.

**Not measured.** 1,000 partitions (tenants of 1,000 rows; measured in P98), skewed tenant sizes on
partitions, concurrent clients, and VectorChord on partitions.

## P96. Round 12: a review's faults, a differential fuzzer, and what both found (2026-12-13)

**The question.** Round 12's code (pg_proven `4dfc39c`, then `250adba`) changed four things: the table pass of an
exact scan rolls back on errors and reads the table for array filters whose signatures pass almost
every row (X19); a plan forced generic keeps the price of one row where a B-tree serves the filter
(X20); the share test counts each partition's rows on its own (X21); and a failed read under a
cache file's map (SIGBUS) no longer ends every session (X22). Two checks ran against it: an
independent code review of the diff, and a differential fuzzer (`tests/fuzz.py`, new) written by
a sub-agent, which compares each query on the proven index with the same query planned with no
index scans, in the same snapshot.

**The review** found 13 faults. Fixed:

- A fold that read zeros under a failed map could seal them into the new cache file; the fold now
  checks the map before it seals, and gives up as for damage.
- A map that failed while it was checked at load raised an ERROR on every later use; it is now
  taken for damaged and made again.
- The worker threads of a build or fold blocked SIGBUS, so a failed read there killed the
  process; they now leave SIGBUS, SIGSEGV and SIGILL unblocked (not SIGFPE: Postgres's handler
  for it raises an ERROR, which from a worker thread would jump into the backend's stack; a second
  review found this).
- An error code that pgrx does not know (a custom `RAISE ... USING ERRCODE`) arrived as XX000,
  which the pass took to end the query. The rule is now PL/pgSQL's: a cancel or statement timeout,
  a shutdown, a lock timeout and a failed ASSERT end the query; every other error rolls back the
  pass.
- A lock timeout inside the pass could hide a cancel; it now ends the query.
- The second read of the matching rows did not check the map.
- The handler marked a map failed after it mapped the zero page, so a read in between could see
  zeros on a map not yet marked; it now marks first. A machine check's notice for a page no access
  waits on (BUS_MCEERR_AO) outside every map is now raised again, as before pg_proven handled
  SIGBUS.
- The B-tree rule fired for range quals, BRIN and bloom indexes, and columns with few even
  tenants, where the plan through the other index can cost more than the proven scan for every
  value; and it ignored collation, commutators and `ALL`. It now fires only for a B-tree or hash
  equality (`=`, `= ANY`) with the qual's collation, and only where the column's statistics hold
  values far rarer than the planner's guess (the rarest share known under a tenth of it) and no
  value holds more than a tenth of the rows (a second review: four large tenants and many tiny ones
  met the first rule, and the large ones cost more through the B-tree). X20 still takes the B-tree
  for its value of 10 rows in 20,000.
- `proven.inject_fault` worked in any server; it now needs `PG_PROVEN_FAULTS=1` in the server's
  environment.

Documented, not changed: on a standby, a recovery conflict during the pass ends the session
(Postgres raises it as FATAL inside a subtransaction). Not changed: `model_of_cache` (format 4).

**The fuzzer.** Tables made from a seed: L2, cosine and inner product; `vector` and `halfvec`
(also through an expression index); 3 to 96 dimensions; 2,000 to 30,000 rows in 1 to 40
clusters; NULL, zero, repeated and scaled vectors; filter columns of each type the index holds
(`int`, `bigint`, `text`, `uuid`, `int[]`) and some it does not (`jsonb`, `text` with `LIKE`);
partial indexes; deletes and updates not yet vacuumed. Queries in 12 forms (plain, OFFSET, a bound
on the distance, ORDER BY distance and id, WITH TIES, LATERAL, subqueries, windows, cursors,
prepared statements in auto and forced generic mode, ids only) at three isolation levels, in exact mode and in approximate modes (`proven.recall` 0.5 and
0.9; `proven.probes` 1 to 8 with or without `proven.tail`, `proven.hedge` and `proven.k`). Exact
mode must give the same rows (distances compared rank by rank, ties allowed). Approximate mode
must give visible rows that pass the WHERE clause, once each, in ascending distance, and as many as
the reference.

Seed 3 (195 cases, 9.5 min) on library cf20d3bb: exact mode gave no wrong row and no wrong count.
Four faults:

| | fault | cases | now |
|---|---|---|---|
| K3 | "index returned tuples in wrong order" (an ERROR) under `proven.probes` at `proven.tail` 1 | 16 checks, 8 query forms, all three metrics | fixed |
| K4 | an approximate scan under a LIMIT returned fewer rows than pass: 85 of 300 (every row tied), 3 of 20, 204 of 207, 297 of 300 | 10 | fixed for rows at least as far as the last row handed out |
| K1 | a cursor read to its end at `proven.probes` 1 returned 1,745 of 2,000 rows | 2 | 1,930 of 2,000 |
| K2 | a cosine query vector longer than 1e15 or shorter than 1e-15 raises an error where a sequential scan answers | 2 | documented |

*K3.* A search of some lists drops the rows of the lists it does not read without proof, but at
`proven.tail` 1 the scan took its rows as proven. A later, wider search (after dead rows, or for a
LIMIT the first search did not cover) then handed out rows nearer than the last value handed out,
under that value, and the executor's recheck raised the error. A search of some lists now counts
as one that drops rows without proof, whatever the tail.

*K4.* A row new to a later search whose lower bound lay below the last value handed out was always
left out, though most such rows lie farther: the bounds are loose. Now a row whose upper bound is
below that value is left out (it is nearer: a row the earlier searches missed), and any other is
checked against the distance the executor computes, read from the table under the scan's snapshot;
a row at least as far goes out. The distance is the plan's own ORDER BY expression, evaluated on
the row as the executor's recheck evaluates it, so the check holds for an index on an expression
and over sets of vectors too. (The first version called the operator through the scan key; that
cannot compute an expression, and a second review found that it read a `halfvec` query against a
set index as a `vector` and raised an error. X24 holds both.) Rows the earlier searches
missed still cannot come back in order, so an approximate scan can still return fewer rows than
its LIMIT where a later search finds rows nearer than those handed out: that is a loss of recall.

*K1.* A later search under `proven.probes` (or without a filter, or with no LIMIT in reach) read the
same lists for four times the rows, and handed out their farther rows first. It now reads four
times the lists for four times the rows (not where most rows handed out were dead: those searches
widen for the dead rows already, and the second review found that both widenings together read 16
times the lists).

*K2.* pgvector computes cosine distance from float4 sums of squares; near those lengths they lose
their accuracy, and the index's bounds would not hold against them. The limit is now in the README.
An insert of such a vector is refused, as before.

once.py X23 (new) holds the three fixes: 40 queries of K3's case raise no error (4 of 40 before);
a LIMIT 300 of tied rows returns 300 at `proven.probes` 5 and at `proven.recall` 0.5 (85 and 215
before); a cursor read to its end at `proven.probes` 1 returns 1,930 of 2,000 rows, all distinct.

once.py X24 (new): later searches over an index of `halfvec(8)[]` sets under a filter the index
does not hold raise no error and return 10 rows in order; and X23's tied rows on an index on an
expression (`(embedding::halfvec(16))`) return 300 of 300.

**The fuzzer's own faults.** Four classes it saved were the index working as the README states,
or the fuzzer's own error.

- K2 is now an allowance (A2: counted, not saved).
- Under a zero query every cosine distance is NaN, so the rows the index holds come out at NaN.
  The fuzzer took them for rows it may leave out (NULL or zero vectors) and failed the count. It
  now counts them against the reference's NaN rows.
- A serializable cursor over an index created empty failed with 40001 when a fold gave the index
  its first segment while the cursor read it (seed 5). That is a serialization failure, and a retry
  passes. It is now in the README and an allowance (A3).
- A statement prepared in auto mode shows its plan at the plan cache's fifth call and runs at the
  sixth, where Postgres first weighs the generic plan. Seed 6 judged two such runs by the exact rule
  because their EXPLAIN showed a proven bitmap scan, but they ran as ordered approximate scans. The
  fuzzer now judges such a run by its mode (pg_proven `3a96942`).

**Checks on library 956cb379 (pg_proven `250adba`).** `sql/check.sql` exit 0 in 189 s, no false line; `tests/once.py`, all tests, 156 of 156 checks in one run (2,016 s), X23 and X24 included. On 5d5fb9dc (before the second review's fixes) 154 of 154. On 5d5fb9dc, X24's expression case returned 201 rows at `proven.probes` 5 and 173 at `proven.recall` 0.5, of 300; its sets case passed. Fuzzer: seeds 4 and 5 on 5d5fb9dc and seed 6 on 956cb379: 588 tables and 23,124 exact checks, with no
wrong row and no wrong count beyond the allowances. Over seeds 3 to 6: 783 tables and 31,165 exact
checks. Seed 6 alone: 193 tables; 7,672 exact checks, 0 fails (2 allowed); 6,110 approximate
checks, 14 fails: 12 short counts of the known classes (K1 4, K4 8) and the 2 prep_auto runs
above.

**What it shows.** Exact mode gave the reference's rows in every check the fuzzer made: 31,165
checks over 783 tables, at three isolation levels and in 12 query forms. The faults it found were in
approximate mode: an ERROR (K3, fixed) and short results (K4 and K1, made rarer). A short result
that remains is a loss of recall. pgvector's HNSW under `hnsw.iterative_scan = strict_order` has the
same limit: it skips a row nearer than the last row it returned (`hnswscan.c`), so it too can
return fewer rows than its LIMIT. The review and the fuzzer each found faults the other missed, and
the second review found faults in the first round's fixes. X23 and X24 now hold those fixes in the
suite.

## P97. Framework queries at 200 a case, with intervals; VectorChord's one tenant win, and later searches sized from the share kept (2026-12-13)

**The objection.** P94 compared proven, HNSW and VectorChord on the SQL that Python frameworks
send, with 10 queries a case. A buyer can say that 10 queries prove nothing about a share of rows
found, that P94 ran only the settings that suit proven, and that it never asked why VectorChord
is close under the tenant filters.

**The run.** The 16 tenant, category, language and year cases of P94 (12 queries; binds also as
generic plans), 200 queries a case, the same reference rows for every index (`fw-refs200.json`),
Cohere 1M as `halfvec(768)` from `/dev/shm`, shared_buffers 1 GB, one client, pg_proven library
956cb379. Each cell gives the share of the true rows found and the median time; `log.tsv` also
holds a 95% interval for each share (a bootstrap over the queries). proven runs at `proven.recall` 0.8, 0.85, 0.9, 0.95 and
0.99; HNSW (pgvector 0.8.7, `iterative_scan = relaxed_order`) at `ef_search` 40 and 200; VectorChord
(the unreleased commit of REPORT, `vchordrq.prefilter = on`, `epsilon` 1.9) at 80 and 320 probes. Each is run twice: with no
statistics on the JSONB expressions, as frameworks leave them, and with the statistics README
advises (`frameworks.py stats`).

**proven meets every target.** The lowest share found in any case: 0.930 at 0.9, 0.970 at 0.95,
0.992 at 0.99 (interval 0.987 to 0.996).

No statistics (share found / median ms):

| case | mode | proven 0.8 | 0.9 | 0.95 | 0.99 | HNSW ef 40 | ef 200 | VC 80 | VC 320 |
|---|---|---|---|---|---|---|---|---|---|
| hs cat (1%) | bind | 0.914 / 19.9 | 0.966 / 26.9 | 0.991 / 31.9 | 0.998 / 36.2 | 0.938 / 60.4 | 0.942 / 66.2 | 0.860 / 26.9 | 0.971 / 38.1 |
| hs lang IS DISTINCT FROM (75%) | bind |  | 0.948 / 3.4 | 0.970 / 3.6 | 0.996 / 4.5 | 0.912 / 4.4 | 0.976 / 12.9 | 0.957 / 6.5 | 0.990 / 16.6 |
| lc1 c0 cat IN (2%) | bind | 0.948 / 8.9 | 0.981 / 11.9 | 0.994 / 13.9 | 1.000 / 17.0 | 0.915 / 15.3 | 0.935 / 18.4 | 0.920 / 9.8 | 0.981 / 20.9 |
| lc1 c0 cat IN (2%) | generic | 0.983 / 21.9 | 0.993 / 26.1 | 1.000 / 33.4 | 1.000 / 37.9 | 0.915 / 15.6 | 0.935 / 18.5 | 0.920 / 8.9 | 0.981 / 19.2 |
| lc1 c0 tenant (jsonpath, 0.1%) | bind | 0.956 / 86.5 | 0.985 / 92.1 | 0.995 / 113.0 | 0.998 / 126.2 | 0.844 / 107.4 | 0.848 / 101.9 | 0.701 / 43.2 | 0.944 / 65.3 |
| lc1 c0 tenant (jsonpath, 0.1%) | generic | 0.963 / 83.9 | 0.985 / 93.1 | 0.995 / 112.0 | 0.998 / 129.0 | 0.844 / 99.5 | 0.848 / 103.8 | 0.701 / 41.6 | 0.944 / 61.9 |
| lc2 tenants ANY (0.3%) | bind | 0.907 / 30.3 | 0.959 / 36.1 | 0.986 / 41.5 | 0.998 / 47.4 | 0.917 / 67.0 | 0.920 / 72.2 | 0.841 / 20.4 | 0.966 / 32.8 |
| lc2 tenants ANY (0.3%) | generic | 0.938 / 36.6 | 0.974 / 42.2 | 0.995 / 49.6 | 0.999 / 59.1 | 0.917 / 67.1 | 0.920 / 70.6 | 0.841 / 20.0 | 0.966 / 32.5 |
| lc2 year (4%) | bind | 0.968 / 12.6 | 0.985 / 16.4 | 0.998 / 19.7 | 0.999 / 23.8 | 0.915 / 8.7 | 0.949 / 13.4 | 0.934 / 7.3 | 0.983 / 17.7 |
| lc2 year (4%) | generic | 0.968 / 12.2 | 0.985 / 15.6 | 0.998 / 19.8 | 0.999 / 22.9 | 0.915 / 8.9 | 0.949 / 13.3 | 0.934 / 5.1 | 0.983 / 15.2 |
| li cat float (1%) | literal | 0.914 / 20.3 | 0.966 / 27.2 | 0.991 / 30.6 | 0.998 / 36.5 | 0.938 / 60.0 | 0.942 / 63.8 | 0.860 / 25.4 | 0.971 / 36.8 |
| li lang (25%) | literal | 0.987 / 15.7 | 0.993 / 21.2 | 0.998 / 25.6 | 1.000 / 30.8 | 0.896 / 4.7 | 0.968 / 13.1 | 0.965 / 6.3 | 0.989 / 16.1 |
| li tags contains (2%) | literal | 0.899 / 11.5 | 0.952 / 16.2 | 0.985 / 17.6 | 0.997 / 22.3 | 0.926 / 31.8 | 0.935 / 36.0 | 0.895 / 15.9 | 0.978 / 27.4 |
| li tenant IN (0.2%) | literal | 0.878 / 66.7 | 0.940 / 77.2 | 0.988 / 87.5 | 0.997 / 100.2 | 0.808 / 105.8 | 0.814 / 109.3 | 0.687 / 54.2 | 0.921 / 81.0 |
| vecs lang @> (25%) | literal |  | 0.964 / 4.5 | 0.980 / 5.4 | 0.996 / 7.5 | 0.892 / 4.9 | 0.973 / 12.7 | 0.953 / 5.7 | 0.989 / 16.4 |
| vecs year > (16%) | literal |  | 0.930 / 3.4 | 0.970 / 3.7 | 0.992 / 5.1 | 0.911 / 6.6 | 0.964 / 13.1 | 0.952 / 6.0 | 0.988 / 16.1 |

With statistics:

| case | mode | proven 0.8 | 0.9 | 0.95 | 0.99 | HNSW ef 40 | ef 200 | VC 80 | VC 320 |
|---|---|---|---|---|---|---|---|---|---|
| hs cat (1%) | bind | 0.868 / 14.7 | 0.938 / 17.3 | 0.984 / 21.3 | 0.997 / 25.0 | 0.936 / 63.5 | 0.940 / 66.1 | 0.855 / 26.3 | 0.969 / 39.0 |
| hs lang IS DISTINCT FROM (75%) | bind | 0.846 / 1.9 | 0.941 / 2.0 | 0.963 / 2.2 | 0.995 / 2.5 | 0.922 / 4.4 | 0.978 / 12.8 | 0.960 / 6.4 | 0.992 / 16.3 |
| lc1 c0 cat IN (2%) | bind | 0.909 / 7.5 | 0.969 / 6.9 | 0.993 / 8.7 | 1.000 / 10.9 | 0.921 / 15.9 | 0.938 / 21.9 | 0.910 / 11.1 | 0.983 / 20.2 |
| lc1 c0 cat IN (2%) | generic | 0.966 / 12.9 | 0.989 / 15.5 | 0.998 / 19.4 | 1.000 / 23.7 | 0.921 / 16.3 | 0.938 / 18.7 | 0.910 / 9.1 | 0.983 / 19.7 |
| lc1 c0 tenant (jsonpath, 0.1%) | bind | 0.956 / 84.2 | 0.985 / 90.0 | 0.995 / 108.8 | 0.998 / 126.9 | 0.839 / 106.5 | 0.845 / 105.4 | 0.699 / 44.7 | 0.925 / 62.9 |
| lc1 c0 tenant (jsonpath, 0.1%) | generic | 0.963 / 85.4 | 0.985 / 91.7 | 0.995 / 114.8 | 0.998 / 127.1 | 0.839 / 103.3 | 0.845 / 105.8 | 0.699 / 47.1 | 0.925 / 61.8 |
| lc2 tenants ANY (0.3%) | bind | 0.939 / 24.9 | 0.971 / 29.0 | 0.993 / 35.0 | 1.000 / 41.3 | 0.917 / 69.8 | 0.922 / 72.3 | 0.821 / 20.8 | 0.959 / 32.6 |
| lc2 tenants ANY (0.3%) | generic | 0.886 / 13.8 | 0.958 / 16.6 | 0.985 / 20.9 | 0.998 / 24.3 | 0.917 / 68.0 | 0.922 / 71.9 | 0.821 / 19.5 | 0.959 / 32.1 |
| lc2 year (4%) | bind | 0.896 / 3.6 | 0.953 / 4.2 | 0.980 / 5.3 | 0.998 / 6.5 | 0.914 / 8.9 | 0.950 / 13.3 | 0.922 / 7.8 | 0.981 / 18.3 |
| lc2 year (4%) | generic | 0.896 / 3.3 | 0.953 / 4.1 | 0.980 / 5.0 | 0.998 / 6.5 | 0.914 / 8.8 | 0.950 / 13.4 | 0.922 / 5.0 | 0.981 / 15.6 |
| li cat float (1%) | literal | 0.868 / 14.9 | 0.938 / 17.1 | 0.984 / 20.9 | 0.997 / 25.0 | 0.936 / 59.8 | 0.940 / 65.5 | 0.855 / 25.9 | 0.969 / 37.6 |
| li lang (25%) | literal | 0.865 / 1.8 | 0.949 / 2.2 | 0.974 / 2.5 | 0.994 / 3.2 | 0.904 / 5.0 | 0.970 / 12.5 | 0.955 / 6.2 | 0.990 / 15.9 |
| li tags contains (2%) | literal | 0.899 / 11.8 | 0.952 / 13.6 | 0.985 / 17.1 | 0.997 / 20.8 | 0.928 / 33.0 | 0.938 / 36.5 | 0.879 / 16.6 | 0.977 / 27.3 |
| li tenant IN (0.2%) | literal | 0.871 / 60.2 | 0.934 / 67.3 | 0.986 / 77.2 | 0.997 / 85.2 | 0.801 / 112.2 | 0.807 / 113.0 | 0.697 / 52.0 | 0.917 / 78.0 |
| vecs lang @> (25%) | literal | 0.849 / 2.0 | 0.940 / 2.3 | 0.967 / 2.5 | 0.991 / 3.3 | 0.904 / 4.8 | 0.973 / 12.6 | 0.954 / 5.6 | 0.987 / 16.2 |
| vecs year > (16%) | literal | 0.852 / 2.3 | 0.934 / 2.8 | 0.971 / 3.1 | 0.994 / 4.0 | 0.914 / 6.7 | 0.965 / 13.3 | 0.944 / 6.0 | 0.983 / 16.1 |

**Two ways to count.** P94's rule: one index wins a case where it finds at least the other's share
less 0.005 in less than 0.9 times the time, or a share 0.02 higher. A Pareto count is stricter for
proven: a point of HNSW or VectorChord counts as beaten only if some proven setting finds at least
its share less 0.005 in no more time.

| against | P94 rule (proven 0.95 / 0.99) | Pareto, no statistics | Pareto, statistics |
|---|---|---|---|
| HNSW, `ef_search` 40 and 200 | 16 of 16 at both; proven's interval above HNSW's in every case | 24 of 32 points (26 with targets 0.8 and 0.85) | 32 of 32 |
| VectorChord, 80 probes | 16 of 16 | 17 of 32 points, with the lower targets | 25 of 32 |
| VectorChord, 320 probes | 12 wins, 4 within 10% | (counted with 80 probes) | (counted with 80 probes) |

Where HNSW keeps a point, it is a filter that keeps a large share with no statistics: Postgres
takes 0.5% for `meta->>'lang' = 'ja'` (25%), and proven searches about 50 times the lists it needs
(P94). With statistics, every HNSW point is beaten: the language filter at 25% (LlamaIndex), proven
0.949 in 2.2 ms and 0.974 in 2.5 ms against HNSW's 0.904 in 5.0 ms and 0.970 in 12.5 ms; the year
filter at 4%, proven 0.953 in 4.2 ms against 0.950 in 13.3 ms.

**Where VectorChord keeps points (with statistics).** Seven points of 32:

- LangChain's tenant by `jsonb_path_match` (0.1%), bind and generic, at both probe counts:
  VectorChord 0.699 in 45 ms and 0.925 in 62 ms; proven's fastest is 0.956 in 84 ms.
- LangChain PGVectorStore's tenants `= ANY` (0.3%), bind, 80 probes: 0.821 in 20.8 ms; proven
  0.939 in 24.9 ms.
- LlamaIndex's tenant `IN` (0.2%), 80 probes: 0.697 in 52 ms; proven 0.871 in 60 ms.
- LangChain's category `IN` (2%), generic, 80 probes: 0.910 in 9.1 ms; proven 0.966 in 12.9 ms.

In all but the first, VectorChord trades share for time at 80 probes, below the lowest share
proven gives at 0.8. The first is a real loss: VectorChord at 320 probes finds 0.925 in 62 ms, and
proven needs 84 ms at any target.

**Why.** EXPLAIN (ANALYZE, BUFFERS), 30 queries, no statistics, medians:

| index | rows the filter removed | query |
|---|---|---|
| proven 0.85 / 0.9 / 0.95 | 4,037 / 4,030 / 4,127 | 87 / 88 / 102 ms |
| VectorChord 80 / 320 probes | 0 / 0 (checked inside the index) | 60 / 77 ms |
| HNSW, `ef_search` 200 | 3,955 | 108 ms |

VectorChord's prefilter checks the filter on each candidate before it ranks it, so the executor
removes nothing. proven and HNSW hand out about 4,000 rows to find the 4 that pass.

The rows themselves are not the cost. proven at 0.9, 20 queries, medians: handing out 4,000 rows
from the index with no filter, 15.7 ms; with the filter applied above, 17.8 ms; the same 4,000
rows fetched by id with the filter, 14.9 ms. The real query took 96 ms (minimum 27 ms).

The search log (`client_min_messages = debug1`) shows where the rest goes. Postgres has no
estimate for `jsonb_path_match` and guesses that it keeps 30%. proven's first search prepares 44
rows from 221 of 15,622 lists. The share test (`64d3c57`) sees that the rows pass far less often,
and each later search hands out four times the rows: 176 rows from 707 lists, 704 from 1,322,
2,816 from 2,473, then 11,264 from 4,624. Four or five searches; each reads the lists the one
before read, and the last one is sized for nearly three times the rows the LIMIT needs.

**What one search costs.** An unfiltered query that makes one search of the sizes the tenant query
used, 20 queries each, medians (`fwcost.py`):

| rows prepared | lists read | one search, one row handed out | all rows handed out, with meta |
|---:|---:|---:|---:|
| 44 | 221 | 1.4 ms | 2.0 ms |
| 320 | 926 | 3.7 ms | 8.3 ms |
| 1,259 | 1,719 | 9.2 ms | 25.2 ms |
| 2,816 | 2,473 | 16.8 ms | 45.9 ms |
| 3,488 | 2,723 | 19.4 ms | 50.5 ms |
| 6,976 | 3,725 | 33.3 ms | 101.9 ms |
| 11,264 | 4,624 | 50.2 ms | 167.0 ms |

About 0.6 ms, plus 3.2 µs for each row prepared, plus 3.1 µs for each list read; each row handed
out with its meta adds about 10 µs. A later search prepares its rows again and reads again the
lists the one before read. At four times each, the searches before the last cost a third of the
last, and the last can be sized for up to four times the rows it needs.

**The change (pg_proven `1410630`, `7dee46b`).** Where fewer rows than the LIMIT came through and
they kept less than half the share the last search was sized for, the next search is sized for the
share they kept: 1.5 times the LIMIT at that share (half a row counted where none came), from twice
to 16 times the rows of the last search. After a first search through which no row came, the share
test shows only that the share is below about a third of the plan's; then the next search grows to
at most four times the rows, or 1,024. A first form with twice the LIMIT and no such cap
(`1410630`) sized LlamaIndex's tenant `IN` (0.2%, guessed at 1%) from 2,478 rows to 27,480 in a
quarter of its queries (172 ms), and made that case 9 to 16% slower; the cap removed the loss.

LangChain's tenant query at 0.9, eight queries: before, 44 rows, then 176, 704, 2,816 and 11,264;
now 44 rows, then 240 to 264, 648 to 2,268, and 2,216 to 6,017 (four searches in seven queries,
five in one), 52 to 89 ms after the first query.

**Results.** 200 queries a case, no statistics, medians; before = `956cb379`, after = `5c9e81a4`
(`7dee46b`; run 1 on `cce0b7e3`, the same code), two runs with the settings in opposite order (share
found / ms). vecs's share differs between runs: Postgres estimates its `@>` from the column's
statistics, which each `ANALYZE` samples anew.

| case | mode | target | before | after, run 1 | after, run 2 | after / before |
|---|---|---|---|---|---|---|
| LangChain tenant, `jsonb_path_match` (0.1%) | bind | 0.8 | 0.956 / 86.5 | 0.953 / 66.2 | 0.953 / 64.1 | 0.75 |
| LangChain tenant, `jsonb_path_match` (0.1%) | bind | 0.9 | 0.985 / 92.1 | 0.974 / 71.1 | 0.974 / 72.2 | 0.78 |
| LangChain tenant, `jsonb_path_match` (0.1%) | bind | 0.95 | 0.995 / 113.0 | 0.996 / 84.3 | 0.996 / 84.5 | 0.75 |
| LangChain tenant, `jsonb_path_match` (0.1%) | bind | 0.99 | 0.998 / 126.2 | 0.996 / 94.7 | 0.996 / 97.8 | 0.76 |
| LangChain tenant, `jsonb_path_match` (0.1%) | generic | 0.8 | 0.963 / 83.9 | 0.940 / 61.2 | 0.940 / 62.2 | 0.74 |
| LangChain tenant, `jsonb_path_match` (0.1%) | generic | 0.9 | 0.985 / 93.1 | 0.971 / 66.0 | 0.971 / 68.9 | 0.72 |
| LangChain tenant, `jsonb_path_match` (0.1%) | generic | 0.95 | 0.995 / 112.0 | 0.989 / 80.8 | 0.989 / 80.6 | 0.72 |
| LangChain tenant, `jsonb_path_match` (0.1%) | generic | 0.99 | 0.998 / 129.0 | 0.994 / 91.7 | 0.994 / 91.3 | 0.71 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | bind | 0.8 | 0.907 / 30.3 | 0.906 / 26.1 | 0.906 / 26.9 | 0.87 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | bind | 0.9 | 0.959 / 36.1 | 0.956 / 31.1 | 0.956 / 29.9 | 0.85 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | bind | 0.95 | 0.986 / 41.5 | 0.985 / 37.7 | 0.985 / 35.8 | 0.89 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | bind | 0.99 | 0.998 / 47.4 | 0.998 / 45.2 | 0.998 / 42.6 | 0.93 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | generic | 0.8 | 0.938 / 36.6 | 0.926 / 30.5 | 0.926 / 31.4 | 0.84 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | generic | 0.9 | 0.974 / 42.2 | 0.963 / 34.5 | 0.963 / 35.9 | 0.83 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | generic | 0.95 | 0.995 / 49.6 | 0.988 / 42.0 | 0.988 / 39.8 | 0.82 |
| LangChain PGVectorStore tenants `= ANY` (0.3%) | generic | 0.99 | 0.999 / 59.1 | 0.993 / 51.1 | 0.993 / 48.8 | 0.85 |
| LlamaIndex tenant `IN` (0.2%) | literal | 0.8 | 0.878 / 66.7 | 0.863 / 73.2 | 0.863 / 68.0 | 1.06 |
| LlamaIndex tenant `IN` (0.2%) | literal | 0.9 | 0.940 / 77.2 | 0.934 / 77.3 | 0.934 / 76.2 | 0.99 |
| LlamaIndex tenant `IN` (0.2%) | literal | 0.95 | 0.988 / 87.5 | 0.984 / 88.3 | 0.984 / 88.0 | 1.01 |
| LlamaIndex tenant `IN` (0.2%) | literal | 0.99 | 0.997 / 100.2 | 0.997 / 99.3 | 0.997 / 100.6 | 1.00 |
| vecs language `@>` (25%) | literal | 0.9 | 0.964 / 4.5 | 0.951 / 3.9 | 0.960 / 4.2 | 0.89 |
| vecs language `@>` (25%) | literal | 0.95 | 0.980 / 5.4 | 0.975 / 4.4 | 0.979 / 5.0 | 0.87 |
| vecs language `@>` (25%) | literal | 0.99 | 0.996 / 7.5 | 0.993 / 5.5 | 0.995 / 6.2 | 0.78 |

The cases that do not search again (category, year and language filters) took 0 to 15% longer
in the runs after than in the runs before, most at 0.8. The two libraries back to back, twice each,
at 0.8 on those cases took the same time (old 9.8 to 26.8 ms, new 10.8 to 24.6 ms, the order
changing from case to case); the rows before came from an earlier index build. In the same back to
back runs, LangChain's tenant query took 89.8 and 97.4 ms on the old library and 71.5 and 72.5 ms on
the new one (bind), 88.1 and 95.1 against 62.4 and 62.9 ms (generic).

With statistics (`frameworks.py stats`; each run samples anew, so a share found can differ by
0.01 to 0.02 between runs), LangChain's tenant query takes 0.71 to 0.83 times its time before at
every target; the other five tenant and category cases change by -9 to +23%, with the share each
finds.

**VectorChord again, back to back.** One server start: VectorChord's index built anew and run at
80 and 320 probes, then proven's index built anew and run (`5c9e81a4`), on the six cases where
VectorChord came closest, no statistics, 200 queries a case (share found / median ms):

| case | mode | proven 0.8 | 0.9 | 0.95 | 0.99 | VectorChord 80 | 320 |
|---|---|---|---|---|---|---|---|
| lc1 c0 tenant (jsonpath, 0.1%) | bind | 0.953 / 61.9 | 0.974 / 68.4 | 0.996 / 81.0 | 0.996 / 92.9 | 0.724 / 45.4 | 0.929 / 67.0 |
| lc1 c0 tenant (jsonpath, 0.1%) | generic | 0.940 / 57.8 | 0.971 / 65.3 | 0.989 / 78.6 | 0.994 / 90.4 | 0.724 / 44.0 | 0.929 / 68.0 |
| li tenant IN (0.2%) | literal | 0.863 / 69.3 | 0.934 / 74.7 | 0.984 / 87.4 | 0.997 / 98.7 | 0.695 / 55.9 | 0.924 / 82.2 |
| lc2 tenants ANY (0.3%) | bind | 0.906 / 25.2 | 0.956 / 28.4 | 0.985 / 35.0 | 0.998 / 40.3 | 0.812 / 22.6 | 0.971 / 32.8 |
| lc2 tenants ANY (0.3%) | generic | 0.926 / 27.9 | 0.963 / 32.3 | 0.988 / 37.4 | 0.993 / 45.5 | 0.812 / 22.5 | 0.971 / 32.4 |
| lc1 c0 cat IN (2%) | bind | 0.948 / 9.2 | 0.981 / 10.8 | 0.994 / 14.0 | 1.000 / 16.9 | 0.914 / 10.2 | 0.985 / 21.3 |
| lc1 c0 cat IN (2%) | generic | 0.983 / 22.4 | 0.993 / 26.4 | 1.000 / 32.8 | 1.000 / 38.6 | 0.914 / 9.3 | 0.985 / 19.9 |
| hs cat (1%) | bind | 0.914 / 23.9 | 0.966 / 27.4 | 0.991 / 31.3 | 0.998 / 38.0 | 0.859 / 27.1 | 0.974 / 39.8 |
| li cat float (1%) | literal | 0.914 / 21.3 | 0.966 / 24.8 | 0.991 / 30.2 | 0.998 / 35.1 | 0.859 / 25.9 | 0.974 / 37.7 |

- LangChain's tenant query, the loss above: proven at 0.8 finds 0.953 in 61.9 ms (bind) and 0.940
  in 57.8 ms (generic); VectorChord at 320 probes finds 0.929 in 67.0 and 68.0 ms. By P94's rule
  proven wins both: a share 0.024 higher (bind), and 0.011 higher in 0.85 times the time
  (generic).
- LlamaIndex's tenant `IN`: proven at 0.9 finds 0.934 in 74.7 ms, VectorChord at 320 probes 0.924
  in 82.2 ms (0.91 times the time, so not a win by the rule, but no Pareto point for VectorChord).
- LangChain PGVectorStore's tenants `= ANY`: no win either way. VectorChord at 320 probes finds 0.971
  in 32.8 ms (bind); proven finds 0.985 in 35.0 ms at 0.95 and 0.956 in 28.4 ms at 0.9.
- At 80 probes VectorChord finds 0.70 to 0.91 of the rows, less than proven finds at its lowest
  target here (0.86 to 0.98 at 0.8). proven offers no point that low, so none of those is matched.
- LangChain's category filter under a forced generic plan: VectorChord wins (0.914 in 9.3 ms and
  0.985 in 19.9 ms, against proven's 0.983 in 22.4 ms). Its cause is below.
- VectorChord's shares moved by up to 0.029 between its two builds (LangChain tenant at 320 probes:
  0.944, then 0.929); proven's were the same to three places after its rebuild.

**A forced generic plan of a common collection.** LangChain's category filter under a forced
generic plan took 1.7 to 2.5 times the time of the plans made for the values, and found more
(0.983 at 0.8, against 0.948). The search log shows why: the plan for the values prepares 1,770
rows from 1,075 lists (a share of 0.009), the generic plan 6,420 rows from 1,919 lists (0.0025).
Postgres guesses `collection_id = $2` keeps a quarter of the rows (one of four collections); the
collection holds 90%. The plan cache in auto mode, the default, keeps the plans for the values for
this statement: with its LIMIT a parameter, the generic plan costs 200 times more (102,326 against
510). README says so.

**Checks on library 5c9e81a4 (pg_proven `7dee46b`).** `tests/once.py`, all tests: 156 of 156 checks in one run
(about 37 minutes).

## P98. 1,000 partitions of 1,000 rows (2026-12-13)

**The question.** P95 left 1,000 partitions unmeasured. With 1,000 rows in a partition an index
has little to save, and a fixed cost for each scan shows across all tenants, where the Merge Append
starts 1,000 scans.

**Method.** `lab/vec/partitions.py` with 1,000 partitions (the tenant is the row's id mod 1,000, so
1,000 rows a partition), the pg-sb cluster (Postgres 18.7) at shared_buffers 3 GB, pg_proven
library 956cb379, 20 queries a case. First HNSW on each partition (m 16, `ef_construction` 64), at
`ef_search` 40 twice and 200 once; then proven on each partition, at `proven.recall` 0.95 twice,
0.99, and exact. The first run of each, which builds the 1,000 indexes, took 4.0 minutes (HNSW) and
4.3 minutes (proven), against 1.1 minutes for a run with the indexes built.

**Postgres never uses HNSW here.** At both `ef_search` settings it reads each 1,000-row partition
by a sequential scan and sorts (the harness flags each such plan). So the HNSW column is the plan
with no index.

Medians in ms (share found in parentheses where it is below 1.000):

| case | no index (HNSW not chosen) | proven 0.95 | proven 0.99 | proven exact |
|---|---|---|---|---|
| one tenant, literal | 0.66 to 0.82 | 0.67 to 0.77 (0.985) | 0.67 | 0.60 |
| one tenant, bind | 0.96 to 1.07 | 0.77 to 0.78 (0.985) | 0.88 | 0.79 |
| one tenant, generic | 20.4 to 22.1 | 0.97 to 1.08 (0.985) | 1.28 | 1.10 |
| three tenants, `IN` | 1.68 to 1.83 | 1.19 to 1.41 (0.985) | 1.11 | 1.11 |
| all tenants | 378 to 381 | 324 to 333 | 348 | 348 |
| all tenants, LIMIT 100 | 373 to 385 | 467 to 468 (0.998) | 450 | 457 |

**What it shows.** For one or three tenants, proven took no longer than the scan of the
partitions, and less under binds and generic plans: under a forced generic plan, 1.0 to 1.3 ms
against 20 to 22 ms. Across all 1,000 partitions, proven's 1,000 scans took 324 to 348 ms against
378 to 381 ms. The loss: all tenants at LIMIT 100 took 450 to 468 ms against 373 to 385 ms, 1.2
times as long, as each of the 1,000 scans prepares for 100 rows from a partition of 1,000. At this
size a tenant's partition gains little from any vector index: the sequential scan of one partition
takes under 1 ms.

## P99. Against Qdrant set up for multitenancy (2026-12-13)

**The question.** A review (round 12, objection 7) held that P87 to P91 ran Qdrant with a payload
index on the tenant field but not as Qdrant's multitenancy guide says, and that the guide's setup
might close proven's lead under selective filters. The guide: a keyword payload index on the
tenant field with `is_tenant = true`, a graph per tenant (`payload_m` 16) and none over all points
(`m` 0).

**Method.** `lab/vec/qdrantbench.py load --tenant`: Qdrant 1.20.3, int8 scalar quantization (always
in RAM), 2 segments as in P88 to P91, one collection a filter (field `m100`, `m1000` or `m10000`,
the row's id mod N as a keyword). proven: pg-fold (Postgres 18.7, vectors in TOAST, pgvector's
default), pg_proven library 5c9e81a4, its index with the four filter columns. Each system 500
queries, one client for the latency, then 8 clients for the queries a second and the server's CPU
a query. Each filter in turn: Qdrant, proven, proven, Qdrant (ABBA), Qdrant idle while proven ran
(its CPU time did not move in any proven block). Scripts: `qrunI.sh` and `qrunJ.sh` (scratch);
rows in log.tsv from 2026-12-13T05:47 to 06:14.

**The first load of the 1-in-1,000 collection was killed.** Qdrant's storage was on a tmpfs, which
counts against the machine's 16 GB memory limit, and it reached 15.8 GB while Qdrant indexed
segments during the upload (the 1-in-100 load peaked at 7.8 GB). `--bulk` turns indexing off for
the upload and back to the server's default after it, as Qdrant advises for bulk loads; storage
then peaked at 5.5 GB (1 in 1,000) and 7.0 GB (1 in 10,000), and each collection was ready 70 s
after the upload began. The collections are the same once indexed: 2 segments, every vector
indexed, status green.

**Results.** Ranges are over the two passes of each system. Server CPU is a query's CPU in the
server process under 8 clients.

| filter | Qdrant (tenant setup) | proven |
|---|---|---|
| 1 in 10,000 | 1.0 (oversampling 2): 1.03 to 1.22 ms, 4,075 to 4,692 q/s, CPU 0.33 to 0.37 ms | 1.0 (exact at every setting): 0.51 to 0.62 ms, 6,258 to 7,328 q/s, CPU 0.35 to 0.41 ms |
| 1 in 1,000 | 0.9998 (oversampling 2): 1.18 to 1.38 ms, 3,208 to 4,310 q/s, CPU 0.38 to 0.48 ms | 1.0 (exact at every setting): 0.86 to 1.03 ms, 4,206 to 5,426 q/s, CPU 0.55 to 0.73 ms |
| 1 in 100, ~0.97 | 0.9654 (ef 64, oversampling 2): 1.31 to 1.47 ms, 3,078 to 3,363 q/s, CPU 0.53 to 0.63 ms | 0.9748 (2,048 lists): 1.03 to 1.20 ms, 3,404 to 3,938 q/s, CPU 0.84 to 0.96 ms |
| 1 in 100, ~0.983 | 0.9822 (ef 128, oversampling 2): 1.63 to 1.74 ms, 2,666 to 2,987 q/s, CPU 0.66 to 0.69 ms | 0.9830 (2,560 lists): 1.21 to 1.26 ms, 3,651 to 3,688 q/s, CPU 0.91 ms |
| 1 in 100, ~0.99 | 0.9902 (ef 256, oversampling 2): 1.71 to 1.73 ms, 2,450 to 2,495 q/s, CPU 0.79 to 0.84 ms | 0.9888 (3,072 lists): 1.35 to 1.39 ms, 3,412 to 3,566 q/s, CPU 0.91 to 0.97 ms |
| 1 in 100, ~0.993 and up | 0.9926 (ef 512, oversampling 2): 1.91 to 2.11 ms, 1,791 to 1,932 q/s, CPU 1.14 to 1.31 ms | 0.9946 (4,096 lists): 1.39 to 1.40 ms, 3,140 to 3,226 q/s, CPU 1.05 to 1.07 ms |

Without rescoring (oversampling 1), Qdrant's int8 scores gave 0.926 under 1 in 1,000 and 0.950
under 1 in 10,000 at every `ef`, and 0.889 to 0.906 under 1 in 100. Under 1 in 100 its lowest
setting gave 0.8048 at 0.42 to 0.46 ms of CPU, below proven's lowest (0.9320 at 0.79 to 0.85 ms).

**What it shows.**
- One client waits less with proven at every filter and recall: 0.51 to 0.62 ms against 1.03 to
  1.22 under 1 in 10,000, and 1.21 to 1.26 against 1.63 to 1.74 under 1 in 100 near 0.983. With 8
  clients on the machine's 4 cores, proven served 14% to 71% more queries a second (means of the
  two passes, against the Qdrant row beside it; 46% under 1 in 10,000 against Qdrant's best).
- **Server CPU: the tenant setup is Qdrant's best yet, and it now costs less than proven under 1
  in 1,000 and under 1 in 100 up to about 0.99.** Under 1 in 1,000, 0.38 to 0.48 ms against 0.55
  to 0.73 (about 30% less); under 1 in 100 near 0.983, 0.66 to 0.69 against 0.91 (26% less); near
  0.99, 13% less. Under 1 in 10,000 the ranges nearly meet (0.33 to 0.37 against 0.35 to 0.41).
  From about 0.993 up, proven costs 7% to 19% less, at higher recall. Against P91 (Qdrant's earlier
  setup, the same table in TOAST), the tenant setup cut Qdrant's CPU by about a fifth under 1 in
  1,000 (0.527 there) and near 0.98 under 1 in 100 (0.80 to 0.85 there).
- So proven's lead in latency and queries a second comes from the client side: Qdrant's Python
  gRPC client spent 0.35 to 0.48 ms of CPU a query against psycopg's 0.12 to 0.16 (P90 found the
  same). On a separate client machine, the server CPU above is what would bound each system's
  queries a second.

**Where proven's server CPU goes.** Stack samples (gdb, 300 a filter, of one backend running the
benchmark's query in a loop; samples that waited for the client left out), on the same build:

| share of the backend's CPU | 1 in 1,000 (208 samples) | 1 in 10,000 (204 samples) |
|---|---|---|
| the kernel's search, all | 44% | 44% |
| of it: reading the kept rows' first level and bounds | 27% | 13% |
| of it: read checks (CRC of the basis each query; row checks) | 15% | 20% |
| rotating the query | 2% | 8% |
| the executor's exact distances (vectors read from TOAST) | 16% | 19% |
| sending the result (`send`) | 10% | 16% |
| heap fetches, rescan, planner and executor start | the rest | the rest |

- The read checks cost about 0.05 to 0.06 ms a query in the basis alone: a search checks the
  basis's CRC as it rotates the query with it (512 rows of 768 floats, 1.5 MB), at every filter. Qdrant's
  vector storage, quantized vectors and graph code hold no such check (its source's matches for
  crc32, checksum and xxhash are in its id tracker logs and two payload index files). So part of
  the gap is work proven does that Qdrant does not: a check of every cache read against damage
  below the file system (P84).
- We weighed two ways to check the basis once instead of each query, and built neither: a checked
  copy in each backend (P65 found that the f16 copies cost 11% to 17% of queries a second at 64
  clients: each pushes the others out of the processor's cache), and locking the mapped basis in memory
  (`mlock`) and trusting it once checked. Locked pages are never read again from the device, but a
  write through the page cache (once.py V4 to V6 damage the file so) still changes them. A check
  fused into the rotation would cost about what the CRC does. Not done.
- The rows read from TOAST (16% to 19%) are the executor's: it computes each returned row's exact
  distance from the table's vector (about 11 rows a query; the scan hands out lower bounds). With
  the vectors kept in the row, P90 measured 15% less CPU under 1 in 10,000 and 8% less under 1 in
  1,000.
- Each search with no list left out calls `getrusage` once for nothing (about 3%): its page-fault
  count is used only by searches of some lists. A one-line fix, not yet built.

**Not done.** Qdrant with its vectors on disk (here int8 in RAM, float vectors for rescoring on
mmap in a tmpfs), a compiled Qdrant client, more cores, other data.

## P100. VectorChord with `rerank_in_table`, at 2,000 and 4,000 lists, in turn with proven (2026-12-13)

**The question.** Round 12's review (objection 12) noted that four of our runs (writes.py,
churn.py, drift.py and pg10m.py) built VectorChord with `rerank_in_table = true`. With this
option, VectorChord keeps only codes in its index, and it reads each candidate's full vector from
the table to rerank it. The scorecard's VectorChord keeps the full vectors in its index. Did the
option make VectorChord slower than its best? Do 4,000 lists (twice the scorecard's) close the gap
to proven?

**Method.** pg-fold: Postgres 18.7, pg_proven library 5c9e81a4, Cohere 1M as `vector(768)` in
TOAST. 200 queries, one client, three timed passes a setting; each cell is a median of the pass
medians. Pass 1: proven, then VectorChord at 2,000 lists. Pass 2: the reverse order. Pass 3:
VectorChord at 4,000 lists, then proven. VectorChord: residual quantization, spherical centroids,
epsilon 1.9, probes 10 to 320. The 2,000-list build took 156 s (198 MB), the 4,000-list build
263 s (260 MB).

We did not run VectorChord without `rerank_in_table` in turn. No such index remained, and its
build needs about 3 GB more disk than the 5.5 GB that was free. Its rows from 2026-12-03 stand in
for it: the same machine and table, 2,000 lists, 500 queries, a different day.

| proven `proven.probes` | Recall | Median ms, passes 1 / 2 / 3 |
|---|---|---|
| 32 | 0.8590 | 0.85 / 0.92 / 0.82 |
| 64 | 0.9040 | 0.91 / 0.90 / 0.90 |
| 128 | 0.9450 | 1.04 / 0.98 / 0.95 |
| 256 | 0.9715 | 1.13 / 1.07 / 1.02 |
| 512 | 0.9895 | 1.27 / 1.21 / 1.16 |
| 1,024 | 0.9980 | 1.70 / 1.46 / 1.45 |
| exact (0) | 1.0000 | 23.6 / 22.8 / 22.2 |

`proven.recall` 0.9, 0.95 and 0.99 picked 128, 256 and 1,024 lists (0.9450, 0.9715, 0.9980).

| VectorChord probes | 2,000 lists, `rerank_in_table`: recall, ms (passes 1 / 2) | 4,000 lists, `rerank_in_table` | 2,000 lists, vectors in the index (2026-12-03) |
|---|---|---|---|
| 10 | 0.8140, 1.26 / 1.38 | 0.8075, 1.14 | 0.8154, 0.90 |
| 20 | 0.8845, 1.79 / 1.91 | 0.8685, 1.64 | 0.8856, 1.60 |
| 40 | 0.9360, 2.88 / 2.88 | 0.9220, 2.24 | 0.9342, 2.23 |
| 80 | 0.9670, 4.74 / 4.73 | 0.9520, 3.49 | 0.9684, 3.28 |
| 160 | 0.9895, 9.01 / 8.81 | 0.9845, 5.62 | 0.9862, 7.31 (6.0 to 8.2 in three reruns) |
| 320 | 0.9970, 17.1 / 16.6 | 0.9945, 10.2 | 0.9932, 11.4 |

What it shows:
- This run cannot show what `rerank_in_table` costs. At the same probes, VectorChord took 1.1 to
  1.5 times as long as the index that holds the vectors did on 12-03. But proven also took 1.2 to
  1.5 times as long as on 12-03 (0.9715 in 1.02 to 1.13 ms against 0.9692 in 0.90; exact 22 to
  24 ms against 15.4): the host has been slower since its restart (P88), and proven's build
  changed. Each engine's time as a multiple of proven's at the nearest recall, on its own day:
  1.78, 2.01, 3.05, 3.66, 7.92 and 9.67 on 12-03 (probes 10 to 320); 1.37 to 1.69, 1.96 to 2.13,
  2.78 to 3.05, 4.17 to 4.67, 6.96 to 7.80 and 9.8 to 11.8 today. The quotient is 0.8 to 1.3.
  (A review, round 13, found this.)
- 4,000 lists help VectorChord above 0.95. Each list holds half as many rows, so a probe count
  gives lower recall in less time: 0.9845 in 5.6 ms, against 0.9895 in 8.8 to 9.0 ms at 2,000
  lists; 0.9945 in 10.2 ms, against 0.997 in 16.6 to 17.1 ms.
- proven is faster at every recall, against every VectorChord index here:
  - near 0.99: 0.9895 in 1.16 to 1.27 ms, against 8.8 to 9.0 ms at 2,000 lists (6.9 to 7.8
    times), and against 0.9845 in 5.6 ms at 4,000 lists (4.4 to 4.9 times, at lower recall);
  - near 0.97: 0.9715 in 1.02 to 1.13 ms, against 0.967 in 4.7 ms (4.2 to 4.7 times);
  - near 0.94: 0.9450 in 0.95 to 1.04 ms, against 0.936 in 2.9 ms (2.8 to 3.1 times);
  - at the bottom of both sweeps: proven's 0.859 in 0.82 to 0.92 ms, against VectorChord's 0.8075
    to 0.814 in 1.14 to 1.38 ms.
- The four runs that used `rerank_in_table`: if VectorChord's reads were 1.5 times faster in them,
  no comparison changes sides. Drift, side B: proven 0.983 in 1.03 ms, VectorChord 0.935 in
  3.75 ms. Churn, random deletes, p95: proven 2.3 to 3.8 ms, VectorChord 7.6 to 10.8 ms
  (VectorChord already had the better p95 in the region case: 8.5 to 9.4 ms against 29 to 77).
  Writes: query median 0.90 to 1.11 ms against 2.57 to 4.07. Cohere 10M: proven was 2.7 to 17
  times faster.
- The option also makes VectorChord's index smaller (198 MB at 2,000 lists), and each insert
  writes less to it. Its insert rates in writes.py may be higher with the option than without.

**Not done.** VectorChord without `rerank_in_table` in turn with proven (disk), more lists than
4,000, a smaller epsilon, and more clients.

## P101. Two small cuts in proven's fixed cost a query (2026-12-13)

pg_proven d96aeae (library 80d68612) makes two changes from P99's profile:
- A search that reads every list no longer calls `getrusage` before and after. It cannot wait on a
  cache fault worth reporting.
- The cache of filter bitsets keeps how many bits each bitset sets. A rescan with a cached filter
  no longer counts 15,625 words again.

Backend CPU a query on cohere_1m (pg-fold, 5,000 queries a case). The blocks ran old, new, new,
old; each value is the mean of two blocks:

| Case | 5c9e81a4 (ms) | 80d68612 (ms) | Change |
|---|---|---|---|
| 1 in 10,000, probes 0 | 0.370 | 0.361 | -2% |
| 1 in 10,000, probes 1024 | 0.375 | 0.360 | -4% |
| 1 in 1,000, probes 0 | 0.594 | 0.551 | -7% |
| 1 in 1,000, probes 1024 | 0.582 | 0.539 | -7% |
| 1 in 100, probes 0 | 1.499 | 1.430 | -5% |
| 1 in 100, probes 1024 | 0.810 | 0.784 | -3% |
| No filter, probes 1024 | 1.340 | 1.304 | -3% |

The two blocks of one library differ by up to 0.06 ms at 1 in 100, probes 0, so only the cuts at
1 in 1,000 are clearly larger than the noise. once.py passed 156 of 156 on this build.

## P102. Round 13: recall targets at LIMIT 100, file-copy backups, a standby at 500k, contention, near-duplicates and a rollback drill (2026-12-13)

A red-team round (13) gave eight objections. This entry tests six of them on x86. P103 gives the
cause of the two faults this entry found, and the fix for one of them (the near-copies).

### 1. `proven.recall` at LIMIT 20, 50 and 100

`proven.recall` picks the smallest list count whose build-time recall reaches the target. The
build measured recall of the true 10 only. Under a larger LIMIT, the same list count finds a smaller
share of the true k. pgbench on cohere_1m (pg-fold, 1M rows, 15,627 lists, the plan forced to
cohere_1m_proven, 200 queries), library 80d68612:

| LIMIT | Target 0.9 | Target 0.95 | Target 0.99 |
|---|---|---|---|
| 10 | 0.945 | 0.9715 | 0.998 |
| 20 | 0.926 | 0.9597 | 0.995 |
| 50 | **0.8977** | **0.9423** | **0.9893** |
| 100 | **0.8672** | **0.9239** | **0.9849** |

Bold values miss the target. At LIMIT 100, 128 lists find 0.867 of the true 100, 256 find 0.924
and 1,024 find 0.985.

pg_proven now measures a second table at build: the share of the true 100 that each list count
finds, from the same up to 200 query rows, when the index has 1,000 rows or more. When the plan
knows a LIMIT above 10, the scan reads a table between the two, linear in ln(LIMIT): the top-10
table at 10, the top-100 table at 100, and the same slope up to 1,000. A LIMIT of 10 or less, a
LIMIT the plan does not know, and an index built before this change use the top-10 table. A
calibrated table (`proven_calibrate`) is used as measured. The metapage stores the build
generation beside the new table, so an older library that rewrites the metapage cannot leave a
stale table.

On library 70e983b2 (cohere_1m_proven rebuilt in 85.0 s), recall and median latency:

| LIMIT | Target 0.9 | Target 0.95 | Target 0.99 | Exact |
|---|---|---|---|---|
| 10 | 0.945, 1.03 ms | 0.9715, 1.07 ms | 0.998, 1.47 ms | 23.9 ms |
| 20 | 0.926, 1.21 ms | 0.9828, 1.58 ms | 0.995, 1.78 ms | 26.2 ms |
| 50 | 0.9423, 1.97 ms | 0.9733, 2.23 ms | 0.997, 2.99 ms | 31.0 ms |
| 100 | 0.9239, 2.95 ms | 0.9624, 3.37 ms | 0.9956, 4.42 ms | 35.9 ms |

Every target holds at every LIMIT. LIMIT 10 is unchanged. At LIMIT 20 the target 0.95 now
overshoots: 0.983 in 1.58 ms, against 0.960 in 1.27 ms before. The interpolation steps up to the
next list count at LIMIT 20, and a list count is a power of two.

GloVe 1M (200 d, cosine, `halfvec`, 15,625 lists), the set where a large LIMIT is hardest, with
`glove_1m_h_proven` rebuilt under 70e983b2 (64.9 s) and the exact top 1,000 from widetruth.py
(200 queries):

| LIMIT | Target 0.9 | Target 0.95 | Target 0.99 | Exact |
|---|---|---|---|---|
| 10 | 0.908, 2.48 ms | **0.947**, 4.91 ms | **0.985**, 7.57 ms | 113 ms |
| 100 | 0.913, 8.13 ms | 0.976, 13.4 ms | 0.9995, 120 ms | 122 ms |
| 1000 | 0.948, 36.6 ms | **0.948**, 35.9 ms | 0.9997, 131 ms | 142 ms |

On c42c831 (P52) the targets 0.95 and 0.99 found 0.913 and 0.977 of the true 100, and 0.843 and
0.948 of the true 1,000. Now LIMIT 100 meets each target, and LIMIT 1000 misses 0.95 by 0.002 (the
reading past 100 is an extrapolation). At LIMIT 10 the misses are as before (0.9470 and 0.9855 on
2026-12-08): GloVe's build-time table is made with rows of the index as queries, and GloVe's
queries are harder than its rows. At 0.99 under LIMIT 100 and 1000 the table has no list count
below every list that reaches the target, so the scan reads every list: 120 ms against 122 ms for
the exact search.

**These GloVe times are slower than on c42c831**, by 1.4 times for the exact search (113 ms against
79) and 1.6 to 2.1 times at a fixed list count (512 lists at LIMIT 10: 1.76 ms against 0.83 on
2026-12-08 and 1.11 on 4cf1a30). Cohere 1M did not slow down over the same builds (512 lists: 1.21
ms today, 1.06 to 1.22 ms on 2026-12-11). JOURNAL P103 section 3 gives the cause.

### 2. File-copy backups (pg_basebackup is not the only backup tool)

ops.py `filecopy` (pg-sb, library 80d68612, 300,000 rows, build 20.2 s) copies the data directory
by hand between `pg_backup_start` and `pg_backup_stop`, as pgBackRest and Barman do, while a racer
process inserts and folds. Four copies, at no limit and at 80, 25 and 40 MiB/s; the last with
`proven.cache_in_backups = off`. Folds ran during the copies (2, 7, 26 and 18 of them). Each copy
started, replayed its WAL and gave the same rows for every query as the table (mismatched 0). The
primary had mismatched 0 before and after.

| Copy | Rate | Cache files in the copy | First plan | Index ready |
|---|---|---|---|---|
| 0 | unlimited | 2, older than the WAL | index (first query 1.61 s) | 0.0 s |
| 1 | 80 MiB/s | 0 | seq scan | 8.0 s |
| 2 | 25 MiB/s | 0 | seq scan | 8.2 s |
| 3 | 40 MiB/s, cache_in_backups off | 0 | seq scan | 7.5 s |

A copy without a usable cache file rebuilds it from the table (2 rebuilds) and plans a seq scan
until then. The first query is never wrong.

### 3. Standby REINDEX at 500,000 rows

standby_reindex.py (library 80d68612): REINDEX on the primary while 4 clients send 100 queries a
second to a streaming standby. A bad second has a p99 over 50 ms.

| Variant | REINDEX | New cache ready | Bad seconds | Timeouts | Queries over 50 ms |
|---|---|---|---|---|---|
| preload, rebuild_wait 0 | 31.7 s | 79.3 s | 50 | 0 | 4,901 |
| preload, rebuild_wait 30s | 35.0 s | 41.6 s | 9 | 28 (1 s timeout) | 728 |
| codes_in_pages | 32.0 s | 33.7 s | 2 | 0 | 91 |

At 300,000 rows (P74) the same variants gave 31, 5 and 1 bad seconds. The window grows with the
row count when the standby rebuilds its cache from the table. With `codes_in_pages` the standby
builds its cache from WAL and the window stays at 1 to 2 seconds.

### 4. Every index warm in shared_buffers, and a load on memory bandwidth

Two objections. First, the scorecard's HNSW and VectorChord indexes did not fit in
shared_buffers, so they read pages from the page cache. Second, a scan of codes is bound by memory
bandwidth, so in a busy server it slows down more than a graph does.

contend.py (`lab/vec/contend.py`) uses one table, `cohere_1m_s` (Cohere 1M as halfvec(768) in the
row), with HNSW (m 16, ef_construction 200, 1.9 GB), VectorChord (2,000 lists, 1.7 GB) and proven.
All three fit in pg-fold's 4 GB of shared_buffers. For each engine the others are marked invalid,
the table and index are prewarmed, and EXPLAIN (ANALYZE, BUFFERS) over 20 queries must show no
shared block read from outside shared_buffers. Two clients send queries for 20 s alone, then
beside two processes that copy a 512 MB array into another without end, then alone again.

| Engine, setting | Recall | Alone, median (ms) | Loaded, median (ms) | Growth | p95 growth |
|---|---|---|---|---|---|
| proven, probes 512 | 0.9885 | 1.13 | 0.99 | 0.87 | 0.88 |
| proven, exact | 0.9995 | 37.7 | 37.8 | 1.00 | 0.97 |
| HNSW, ef_search 160 | 0.9850 | 5.54 | 5.47 | 0.99 | 0.99 |
| HNSW, ef_search 320 | 0.9925 | 9.95 | 9.93 | 1.00 | 1.02 |
| VectorChord, probes 160 | 0.9845 | 9.46 | 9.11 | 0.96 | 0.93 |

"Alone" is the mean of the two alone phases. With every page in shared_buffers (HNSW read 68,693
shared blocks for 20 queries at ef_search 160, all hits), HNSW at 0.985 takes 4.9 times proven's
time at 0.9885. The copy load slowed no engine. proven became faster under it (0.87); we do not
know why, and do not claim it as a gain.

How much load was that? `lab/vec/bw.py` runs 1 to 4 of the same copy processes at once, alone
on the machine, for 8 s each, and reports the bytes each reads and writes a second:

| Copy processes | Each (GB/s) | Together (GB/s) |
|---|---|---|
| 1 | 19.9 | 19.9 |
| 2 | 19.7, 19.1 | 38.8 |
| 3 | 18.8, 19.3, 18.1 | 56.2 |
| 4 | 17.7, 18.0, 17.6, 17.8 | 71.2 |

So the two copy processes of contend.py drew about 39 GB/s, about half of the 71 GB/s that this
VM's 4 cores can draw. That load slowed no engine. We cannot saturate the memory bus here without
taking the cores the queries need, so a server whose bus is saturated by other work is not
measured.

### 5. Near-duplicates at 768 d

The objection: real corpora hold many near-copies of one text (boilerplate, quoted mail, versions
of one page), and an index built on cleaner data breaks on them. `lab/vec/neardup.py` (pg-fold,
library 70e983b2) makes a table `nd` of 138,000 rows: the first 100,000 rows of Cohere 1M, and
2,000 groups of 19 copies of base rows picked at random, each copy the row plus Gaussian noise of
0.01 times its length over sqrt(768) (cosine distance between copies about 5e-5). One proven index (defaults; built in 9.7 s) and one HNSW (m 16, ef_construction
200; built in 276.7 s). Two sets of 200 queries: Cohere's queries ("random"), and rows of the groups plus noise of 0.05
("group"; their true 10 are 10 of one group's 20 rows, with a median spread from the 1st to the
10th distance of 4.75e-05). The truth is a sequential scan's top 10 in the same database, with
pgvector's arithmetic. "With ties" counts a returned row as right when its distance is at most
1e-6 past the true 10th's (float4 rounding of a 768-term sum is of that order). "Differ" counts
the queries whose 10 rows are not the scan's 10 in its order.

| Engine, setting | Random: recall, median | Group: recall (with ties), median | Differ (random / group) |
|---|---|---|---|
| proven, exact | 1.0000, 4.13 ms | 1.0000, 2.38 ms | 0 / 0 |
| proven, recall 0.9 | 1.0000, 2.93 ms | 1.0000, 5.22 ms | 0 / 0 |
| proven, recall 0.95 | 1.0000, 3.10 ms | 1.0000, 6.12 ms | 0 / 0 |
| proven, recall 0.99 | 1.0000, 3.31 ms | 1.0000, 6.31 ms | 0 / 0 |
| HNSW, ef_search 40 | 0.9085, 2.22 ms | 0.9930 (0.9950), 1.52 ms | 79 / 19 |
| HNSW, ef_search 100 | 0.9715, 3.36 ms | 0.9980 (1.0000), 2.90 ms | 37 / 18 |
| HNSW, ef_search 200 | 0.9900, 5.55 ms | 0.9985 (1.0000), 5.55 ms | 18 / 17 |
| HNSW, ef_search 400 | 0.9960, 10.6 ms | 0.9980 (1.0000), 10.1 ms | 7 / 17 |

proven's exact search gave the true 10 for every query, in 4.13 ms (random) and 2.38 ms (group).
HNSW did not reach 1.0 on random queries at any setting; at its 0.990 it took 5.55 ms. On group
queries it found the true rows up to ties (1.0000 with ties from ef_search 100), but 17 to 19 of
200 queries differ from the sequential scan at every setting: among near-equal distances it
returns a different row than the scan's order. proven's index is 4 MiB of pages (its codes are in
the cache file) against HNSW's 539 MiB, and built in 9.7 s against 276.7 s.

**A fault.** On group queries proven's approximate settings took 5.22 to 6.31 ms, against 2.38 ms
for its exact search. An approximate search should not cost more than the exact one. JOURNAL P103
section 2 gives the cause and the fix.

### 6. Rolling back the library under writes

The objection: "If an upgrade goes wrong, we cannot go back without downtime." `lab/vec/rollback.py`
(pg-sb, 50,000 rows a table) swaps pg_proven libraries in one cluster while a writer runs:
70e983b2 (this round's), 80d68612 (d96aeae, the build before), 70e983b2, dedec913 (46d43f0, 36
commits earlier), 70e983b2; 30 s of writes under each. Each swap is a fast stop and a start. The
writer inserts, updates (vector and filter column) and deletes, one statement a transaction, on
`w5` (vector, format 5) and `w4` (halfvec, format 4) in turn. After each phase, for each table
in one REPEATABLE READ snapshot, 40 queries with and without a filter compare the index's top 10
at `proven.recall = 1` with a sequential scan's, and measure recall at 0.95.

Two runs (the first one's gap measure was wrong, see below):

| | Run 1 | Run 2 |
|---|---|---|
| checks (5 phases x 2 tables) with a row that differs | 0 of 10 | 0 of 10 |
| searches planned without the index | 0 | 0 |
| server crashes | 0 | 0 |
| recall at 0.95 | 0.9625 to 0.9825 | 0.9625 to 0.9850 |
| writes / failed | 148,138 / 17 | 153,303 / 16 |
| failures not about the connection | 0 | 0 |
| restart per swap | 0.42 to 0.52 s | 0.42 to 0.52 s |
| longest time with no write succeeding, per swap | (not valid) | 0.38 to 0.57 s |

All four builds share one cache layout, so no step is needed between them. The first run's gap
measure was wrong: it read 0.00 s, less than the restart itself. Its error windows (120 s after
each start) also overlapped, so each swap's error count included the next swap's. `rollback.py`
now gives each swap a window from 1 s before its stop to 30 s after its start (or to the next
stop), and takes the longest gap between successful writes in it, with the window's ends as
bounds.

To roll back past a change of layout (762872f, P86), REINDEX each proven index under the older
build. A plain REINDEX blocks writes to its table (85 s on Cohere 1M here). To keep writes going,
drop the index before the swap and make it again with CREATE INDEX CONCURRENTLY after it.

## P103. Round 14: Weaviate, row count, OLTP and bytes written; the near-copy fault fixed and the GloVe slowdown explained (2026-12-13)

### 1. Weaviate 1.41.3 on Cohere 1M

The objection: "You compared against Qdrant only. Weaviate is the other dedicated database our
buyers run." `lab/vec/weaviatebench.py` loads Cohere 1M into Weaviate 1.41.3 (the release binary,
telemetry off, no modules; `lab/vec/weaviate.sh`) through the official client's gRPC batch, with
Weaviate's defaults: HNSW with maxConnections 32 and efConstruction 128, no compression, cosine
distance. Each object has the filter properties m100 and m10, as pgbench.py's tables. Weaviate
binds its gRPC port and its cluster port on every interface and no setting changes that, so the
server and the client ran together in a network namespace with only loopback
(`lab/vec/loonly.sh`). Queries go to the server's gRPC stub with each request built before the
clock starts. Weaviate also reports the time it spent on each query (`took`), logged as the
server median. 500 queries, an untimed pass, the middle of three timed passes, then 8 client
processes at once.

**A fault in our harness.** The first run sent ef with each query (`vector_index_params`).
Weaviate 1.41.3 ignored it: recall was 0.9808 at every ef from 16 to 1,024, and latency was flat.
Those rows (build `weaviate-1.41.3`, settings `ef=16` to `ef=1024`) measured Weaviate's dynamic ef
(about 100), not the ef in their label. The second run sets ef, the filter strategy and the flat
search cutoff on the collection (a schema update), reads them back from `/v1/schema`, and stops if
they do not match (build `weaviate-1.41.3-cfg`).

The load took 634.5 s (674.7 s in the first run). Weaviate's resident memory after the load was
6,573 MiB, with a high-water mark of 9,270 MiB, and 3,843 MiB of data on disk (first run: 6,540,
8,982 and 3,846).

proven ran in turn on the same machine the same day (pg-fold, cohere_1m_proven, library 70e983b2,
`pgbench.py --nq 500 --clients 8`).

**No filter** (recall of the true 10; median ms from one client; queries a second and server CPU
per query from 8 clients):

| recall | proven | Weaviate |
|---|---|---|
| ~0.86 | 0.8620 in 0.91 (32 lists); 4,384/s, 0.69 ms CPU | 0.8664 in 1.72 (server 0.99; ef 16); 2,727/s, 0.94 ms |
| ~0.93 to 0.945 | 0.9450 in 1.06 (128); 3,719/s, 0.83 ms | 0.9314 in 2.05 (1.28; ef 32); 2,654/s, 1.06 ms |
| ~0.97 | 0.9696 in 1.16 (256); 3,668/s, 0.89 ms | 0.9716 in 2.66 (1.87; ef 64); 1,918/s, 1.60 ms |
| ~0.985 | 0.9860 in 1.34 (512); 3,350/s, 0.97 ms | 0.9838 in 3.94 (3.07; ef 128); 1,110/s, 3.00 ms |
| ~0.994 | 0.9948 in 1.51 (1,024); 2,773/s, 1.25 ms | 0.9934 in 6.51 (5.51; ef 256); 631/s, 5.54 ms |
| ~0.998 to 1 | 1.0000 in 23.6 (exact); 232/s, 16.5 ms | 0.9978 in 11.4 (10.2; ef 512); 392/s, 9.27 ms; 0.9994 in 20.7 (19.3; ef 1,024); 199/s, 18.3 ms |

From 0.86 to 0.994 recall proven is faster at each point: 1.9 to 4.3 times by the client's clock,
and below Weaviate's own server time at each. With 8 clients it serves 1.4 to 4.4 times the
queries a second, and uses 1.3 to 4.4 times less server CPU a query. The Weaviate client used
0.39 to 0.79 ms of CPU a query on the same four cores against psycopg's 0.12 to 0.13, which lowers
Weaviate's throughput here; the server CPU per query does not depend on it.

**Where Weaviate wins.** proven's sweep has no point between 0.9948 (1.51 ms) and its exact search
(23.6 ms). Weaviate's 0.9978 in 11.4 ms and 0.9994 in 20.7 ms lie in that gap, and are faster than
proven's exact search. On library 70e983b2, `proven.recall = 0.99` found 0.998 in 1.47 ms in the
LIMIT run (P102 section 1), but that run was not in turn with Weaviate.

**A filter that keeps 1 row in 100** (m100, 10,000 objects; recall against the exact nearest of the
rows that pass):

| setting | recall | median ms (server) | queries a second, 8 clients | server CPU ms |
|---|---|---|---|---|
| proven exact (`proven.recall = 1`) | 1.0000 | 1.77 | 2,493 | 1.39 |
| proven, 2,048 lists | 0.9748 | 1.21 | 3,606 | 0.88 |
| proven, 4,096 lists | 0.9946 | 1.47 | 3,279 | 1.02 |
| Weaviate default (flat search: fewer than 40,000 objects pass) | 1.0000 | 10.5 (9.38) | 497 | 7.07 |
| Weaviate ACORN, ef 32 to 512, cutoff 1,000 | 0.4694 to 0.7482 | 6.34 to 40.6 | 719 to 101 | 4.83 to 37.3 |
| Weaviate sweeping, ef 32 to 512, cutoff 1,000 | 0.9898 to 1.0000 | 46.4 to 397 | 86 to 10 | 44.1 to 378 |
| Weaviate PathSeer, ef 32 / 64 / 128 / 256 / 512, cutoff 1,000 | 0.8602 / 0.9416 / 0.9748 / 0.9924 / 0.9988 | 7.38 / 14.3 / 27.9 / 55.8 / 115 | 567 / 284 / 144 / 67 / 36 | 6.24 to 106 |

With its defaults Weaviate searches such a filter by brute force over the objects that pass, and
returns the exact answer in 10.5 ms. proven's exact answer takes 1.77 ms (5.9 times less), and with
8 clients it serves 5.0 times the queries a second. With the cutoff lowered so that the graph is
searched, ACORN missed a quarter to a half of the true 10 at every ef, sweeping reached 0.99 only at 46
ms or more, and PathSeer, the best of the three, took 27.9 ms for the 0.9748 that proven finds in
1.21 ms (23 times), and 55.8 ms for 0.9924 against proven's 0.9946 in 1.47 ms (38 times).

### 2. Approximate search slower than exact near groups of near-copies (P102 section 5)

In P102's near-duplicate set (138,000 rows: Cohere's first 100,000, then 2,000 groups of 19 noisy
copies), proven's approximate settings took 5.2 to 6.3 ms on queries near a group, against 2.4 ms
for its exact search. `nddiag.py` (scratch, not logged) rebuilt the set and timed 60 queries of
each kind per setting (library 70e983b2):

| setting | random queries | group queries |
|---|---|---|
| exact | 4.66 ms | 2.08 ms |
| recall 0.9 / 0.95 / 0.99 | 2.81 / 2.98 / 3.15 ms | 6.27 / 6.45 / 7.16 ms |
| the same at `proven.tail = 1` | 3.12 / 3.08 / 3.02 ms | 5.75 / 6.52 / 6.80 ms |
| recall 0.95, `proven.k = 40` | 4.12 ms | 3.14 ms |

The scan handed out the same rows in each setting (19.1 a query for random queries, 21.0 for group
queries). `proven.tail = 1`, where every row dropped is dropped with proof, did not help; a first
search sized for 40 rows did. The cause: a search of some lists closes its result with a row ruled
out with proof that it met on the way, at its first level or later. Near a group the sketches
dismiss every other row of the lists read, and a row dismissed by its sketch was never offered as
the closing row. With no closing row the executor cannot release the rows it holds (it needs a
bound past the 10th distance), so pg_proven searches again, with four times the rows and wider
lists. A search of every list needs no closing row: pg_proven then knows it has every row. With
40 rows asked, the first search meets rows outside the group, and one of them closes it.

The fix (kernel, `scan_checked_in`): when a search of some lists ends with no closing row, it
checks up to 16 rows that it did not return, from the lists it read (the farthest first, and not
a list whose centre leans), each whole, and closes with the first whose lower bound from every
level is past the k-th upper bound. A test of 30 groups of 19 copies (160 d, 6,000 rows) searched
at 1, 2, 4 and 8 lists: before the fix, 48 of 120 searches at `proven.tail` 0.5 returned no
closing row; with the first level alone as the test, 6 of 120; with the full bound, 0 of 240 (at `proven.tail`
0.5 and 1). The kernel's 41 library tests pass (proven cb7afa8).

In Postgres (pg_proven 8e9affdf, the same code on kernel cb7afa8), `neardup.py` again, against
P102's run on 70e983b2. Median ms, 200 queries each; recall 1.0000 and no query that differs
from the sequential scan, in every row:

| proven setting | random, before | random, after | group, before | group, after |
|---|---|---|---|---|
| exact | 4.13 | 6.35 | 2.38 | 2.63 |
| recall 0.9 | 2.93 | 4.10 | 5.22 | 1.71 |
| recall 0.95 | 3.10 | 3.54 | 6.12 | 1.93 |
| recall 0.99 | 3.31 | 3.45 | 6.31 | 1.78 |

Queries near a group now take less time at each recall target than the exact search, and a
third of their time before. The machine ran slower in the second run than in the first: HNSW,
which the change does not touch, took 14 to 23% longer at each `ef_search` (2.54 against 2.22
ms at 40, 6.82 against 5.55 at 200) and 325 s against 277 s to build, and proven's exact search,
which the change does not reach (a search of every list needs no closing row), took 10% and 54%
longer. So the random queries' times in the two runs do not compare; against the exact search
of their own run they took 0.54 to 0.65 of its time after the change, and 0.71 to 0.80 before.
`nddiag.py` on 8e9affdf gave the same picture: group queries 1.65 to 2.15 ms at the targets
(with and without `proven.tail = 1`), exact 2.84 ms; rows handed out the same as before (19.1
and 21.0 a query).

`tests/once.py` on pg-F with 8e9affdf: 156 checks pass, none fail. The first run filled the disk
in W2 (its two clusters grew to 3.8 GB, with 3.9 GB free), after 85 checks before W2 had passed;
the 49 tests from W2 on ran again with 4.4 GB free, and their 71 checks pass. pg_proven baa6c55
pins kernel cb7afa8.

### 3. GloVe 1M slower than on c42c831 (P102 section 1)

P102 found GloVe 1M 1.4 times slower for the exact search than on c42c831 (2026-12-08), and 1.6
to 2.1 times slower at a fixed list count. Cohere 1M did not slow down. `globab.sh` (scratch)
measured GloVe 1M in Postgres (pg-fold, LIMIT 10, 200 queries, three passes a setting): the
current index with `read_checks` off (the PROVEN06 layout, P84) and then on (each a REINDEX), then the libraries 46d43f0
(dedec913, 36 commits earlier) and 70e983b2 (this round's), each with a REINDEX. Median ms:

| setting | 70e983b2, checks off | checks on | 46d43f0 | 70e983b2 again | c42c831 (2026-12-08) |
|---|---|---|---|---|---|
| exact | 89.6 | 119.0 | 116.4 | 130.9 | 79 |
| 32 lists | 0.78 | 0.85 | 0.81 | 0.95 | |
| 256 lists | 1.05 | 1.25 | 1.41 | 1.39 | |
| 512 lists | 1.27 | 1.62 | 1.73 | 1.51 | 0.83 |
| 1,024 lists | 1.51 | 2.18 | 2.62 | 2.00 | |
| recall 0.9 | 2.08 | 2.85 | 2.91 | 2.55 | |
| recall 0.95 | 3.17 | 4.46 | 4.15 | 3.90 | |
| recall 0.99 | 5.36 | 7.71 | 7.92 | 7.83 | |

Recall is the same in every column (0.9995 exact; 0.9080, 0.9470 and 0.9850 at the targets).
The two runs of 70e983b2 with checks on differ by up to 15% (the exact search's three passes
were 117.9, 130.9 and 132.5 ms), so differences below that are noise. Two results:

1. No pg_proven commit of the last 36 caused the slowdown: 46d43f0 is as slow as 70e983b2.
2. The read checks of P84 (each cache unit checked on every read) cost 25 to 44% on GloVe: 89.6
   against 119.0 ms exact, 1.27 against 1.62 ms at 512 lists, 5.36 against 7.71 ms at 0.99.
   With checks off, 1.27 against c42c831's 0.83 ms at 512 lists is still left.

A sub-agent then timed the kernel's commits in one process: GloVe 1M, each commit's binary on a
segment built by that commit's code, k 10, one pass. "Off" is the same bytes read without checks.
Median ms:

| kernel | bytes a row | exact, checks on/off | 512 lists | 1,024 lists | 2,048 lists |
|---|---|---|---|---|---|
| 3113c4e | 318.6 | 87.0 (no checks) | 0.68 | 0.98 | 1.44 |
| baa9a2c | the same bytes | 90.1 | 0.68 | 1.05 | 1.54 |
| 893f6de | 351.6 | 123.5/99.5 | 0.95/0.78 | 1.28/1.00 | 2.14/1.51 |
| 762872f | 399.6 | 117.0/83.4 | 1.21/0.83 | 1.39/1.00 | 2.30/1.61 |
| 57751f3 | the same bytes | 124.1/92.5 | 1.02/0.73 | 1.44/1.04 | 2.04/1.54 |
| 57751f3 + 589d8cb | the same bytes | 102.1 | 0.81 | 1.22 | 1.92 |

3. In the kernel, only the read checks slowed GloVe down. They start at 893f6de. With checks
   off, 57751f3 is within about 6% of 3113c4e (3113c4e and baa9a2c build the same bytes, checked
   with `cmp`). The step from 79 to 99 ms exact that P102 put at baa9a2c does not show in one
   process, and neither does most of the gap that Postgres shows with checks off (1.27 against
   0.83 ms at 512 lists). That part is not found; it is probably in pg_proven or in the state of
   the machine, which ran slower this round (section 2).
4. GloVe slowed down and Cohere did not because of the first level. GloVe's has 32 coordinates,
   and 95% of its rows get past it (9% on Cohere). Those rows went on through the third and
   fourth levels one at a time, and the kernel checked each row's level by itself: a whole sum,
   a horizontal add and a compare, and at the last level a random read of the row's id only for
   the check. Without those checks alone (a build for measurement only), exact search took 87.9
   against 101.6 ms; with all checks off, 77.9.

A change tried, and not kept: kernel 589d8cb (on push-rc as 247aabc). With sums and a bar, it
read the levels past the second ahead, a level at a time, for every row that may read them at the
bar as it stands (the bar only rises). The kernel added each row's sums as it read it (at the last
level the id as one more vector) and checked each level as one stream before anything was computed
from it. The loop then kept and dropped rows from the same numbers with the same arithmetic, so it
returned the same rows; rows read ahead that the loop then skipped were checked too.

In one process on the same segment, timed in turns, against 57751f3: exact search 13% less time,
512 lists 14%, 1,024 lists 3% (k 10) and 17% (k 100), 2,048 lists 8%, with the same ids and bounds
in every case; Cohere (a 250,000-row subset) did not change (ratios 0.997 to 1.05). The kernel
suite on 247aabc passed (109 tests, 1 ignored), with a new test that the read-ahead gives the same
dot products and sums as the plain code at every level width.

In Postgres it gave no gain. `r18b.sh` (scratch) ran library 7b21e947 (pg_proven 80401a5, kernel
247aabc) and 8e9affdf (kernel cb7afa8) in turn, three rounds each, on pg-fold: GloVe 1M at LIMIT
10 and 100 (200 queries) and Cohere 1M at LIMIT 10 (500 queries), plans checked. Recall was the
same for both builds in every row. Median of the three rounds' medians, ms:

| set, LIMIT | setting | 8e9affdf | 7b21e947 | new/old |
|---|---|---|---|---|
| GloVe, 10 | exact | 106 (103 to 114) | 102 (101 to 115) | 0.97 |
| GloVe, 10 | 32 lists | 0.677 | 0.743 | 1.10 |
| GloVe, 10 | 128 lists | 0.928 | 0.992 | 1.07 |
| GloVe, 10 | 512 lists | 1.34 | 1.38 | 1.03 |
| GloVe, 10 | 1,024 lists | 1.76 | 1.86 | 1.05 |
| GloVe, 10 | recall 0.9 / 0.95 / 0.99 | 2.30 / 3.64 / 6.57 | 2.50 / 3.64 / 6.84 | 1.09 / 1.00 / 1.04 |
| GloVe, 100 | exact | 118 | 119 | 1.01 |
| GloVe, 100 | 512 lists | 2.71 | 2.97 | 1.09 |
| GloVe, 100 | recall 0.9 / 0.95 | 7.01 / 11.9 | 7.63 / 12.5 | 1.09 / 1.05 |
| Cohere, 10 | exact | 27.0 | 28.1 | 1.04 |
| Cohere, 10 | 32 to 1,024 lists, targets | | | 0.88 to 1.08 |

The rounds of one build differ by up to 35% at 32 lists and 10% for the exact search, so no
single row here is a clear change; but no GloVe row is faster, as in one process. We did not find
why. The kernel branch reverts the change (49d17c4), and pg_proven 5158923 pins cb7afa8 again,
which builds library 8e9affdf.

So the state of GloVe 1M on the current build: with read checks on (the default) proven takes
102 to 106 ms for the exact search, 1.34 ms at 512 lists (0.819) and 3.64 ms at 0.95 (0.9465);
on c42c831 (2026-12-08, no checks) it took 81.5 ms, 0.89 ms and 2.13 ms. `read_checks = false`
(the layout of P84's PROVEN06, which checks only the file's checksum at load) takes 89.6 ms, 1.27
ms and 3.17 ms (the first table). The REPORT's GloVe rows were measured on c42c831 and now say so
with these times.

### 4. Time against row count, with both indexes in memory (125,000 to 1M rows)

The objection: "An IVF index reads more lists as rows grow; a graph's search grows about with the
logarithm of the rows. Past 10M a graph wins. Your 10M HNSW was read from disk, so that
comparison does not count." `lab/vec/scaling.py` (pg-fold, pg_proven 8e9affdf) measures both in
memory on the first 125,000, 250,000, 500,000 and 1,000,000 rows of Cohere 1M (`halfvec(768)`,
in the row): HNSW with m 16 and ef_construction 200, proven with default options, the other
indexes of each table marked invalid, the table and index prewarmed, plans checked. One client,
200 queries, three timed passes a setting; recall against the exact 10 of the table's own rows.

Builds:

| rows | HNSW build | HNSW index | proven build | proven index (pages) |
|---|---|---|---|---|
| 125,000 | 60.2 s | 244 MB | 8.5 s | 4 MB |
| 250,000 | 161.8 s | 488 MB | 15.9 s | 6 MB |
| 500,000 | 327.1 s | 977 MB | 26.6 s | 11 MB |
| 1,000,000 | (built earlier) | 1,953 MB | (built earlier) | 35 MB |

Median ms at a fixed recall, interpolated on each engine's curve (log of time, linear in recall,
between the two settings that bracket the target, on the fastest-for-its-recall points):

| recall | engine | 125k | 250k | 500k | 1M | 1M / 125k | exponent b in time = a·rows^b |
|---|---|---|---|---|---|---|---|
| 0.95 | HNSW | 2.43 | 3.02 | 2.44 | 2.57 | 1.06 | −0.01 |
| 0.95 | proven | 1.15 | 1.09 | 1.14 | 1.09 | 0.95 | −0.01 |
| 0.98 | HNSW | 4.25 | 5.06 | 4.49 | 5.02 | 1.18 | 0.06 |
| 0.98 | proven | 1.25 | 1.19 | 1.29 | 1.13 | 0.90 | −0.03 |
| 0.99 | HNSW | 6.53 | 7.82 | 7.38 | 8.87 | 1.36 | 0.12 |
| 0.99 | proven | 1.25 | 1.27 | 1.39 | 1.27 | 1.01 | 0.02 |

proven was 2.1 to 2.8 times faster at 0.95, 3.4 to 4.4 times at 0.98, and 5.2 to 7.0 times at
0.99, at every size. Between 125,000 and 1M rows the gap at 0.98 and 0.99 widened. The measured
settings (with no interpolation) agree: at 1M, HNSW reached 0.9925 at `ef_search` 320 in 10.85 ms
and 0.9955 at 640 in 19.45 ms; proven reached 0.9955 at `proven.recall = 0.99` in 1.45 ms and
0.9990 at 0.995 in 1.91 ms. At each size HNSW's best was 0.9955 to 0.9970 at `ef_search` 640, and
proven's 0.9970 to 0.9990.

Why proven's time stays flat here: at these sizes most of its time is a fixed cost a query (its
lowest setting, `proven.recall = 0.85`, took 0.98 to 1.10 ms at every size), and the work that
grows with the lists read is small beside it. Two limits: the curve
stops at 1M (the 10M HNSW in REPORT did not fit in memory, and we did not build one that does,
on a larger machine), and the recall grid is coarse (HNSW's `ef_search` doubles; proven's targets
overshoot), so the interpolated times carry an error of a few tenths of a ms. The fit's exponent
is a summary of four points, not a law.

### 5. OLTP on the same server while an index rebuilds

The objection: "The vector index shares the server with the system of record, and its rebuilds
have no cost limit." `lab/vec/oltp.py` (pg-fold, pg_proven 8e9affdf) runs pgbench's TPC-B-like
load (scale 20, in a database of its own, 4 clients and 2 threads on the 4 cores, 5 s progress
reports). 60 s into the load it rebuilds one index with REINDEX INDEX CONCURRENTLY, as pg_proven's
automatic rebuild does, and the load runs on for 60 s after the rebuild. A control run has no
rebuild (180 s). Both builds use the server's max_parallel_maintenance_workers (6) and
maintenance_work_mem (2 GB); pg_proven sizes its build threads from the same setting, at most the
4 cores.

The first run filled the disk: pgbench's WAL grew under max_wal_size = 16 GB beside the rebuild's
copy of the index, and the run was stopped by hand with 450 MB free (its control row is in the
log). The second run set max_wal_size to 1 GB for the run (ALTER SYSTEM, reset after) and dropped
`cohere_1m_c` (corrfilters.py makes it again).

| run | rebuild | before | during | after | latency before / during |
|---|---|---|---|---|---|
| no rebuild (control) | — | 5,309 | 5,702 | 5,911 | 0.75 / 0.70 ms |
| proven, `cohere_1m_proven` (51 MB of pages) | 178.9 s | 6,116 | 4,939 (−19%) | 5,108 | 0.65 / 0.85 ms |
| HNSW, `cohere_1m_s_hnsw` (1,953 MB) | 1,058.7 s | 5,934 | 2,084 (−65%) | 6,683 | 0.68 / 2.11 ms |

(transactions a second; "before" from 10 s to the rebuild's start, "after" the 60 s after its end.)
Counted as transactions not done while the rebuild ran, against the rate before: HNSW about 4.1
million, proven about 0.2 million. The first run's proven rebuild, under max_wal_size 16 GB, took
252.5 s.

Limits. One run each, and with no rebuild the rate varied by up to 11% over the same windows; after
proven's rebuild it stayed 16% below its rate before, and we did not find why (the HNSW run's
"after" was 13% above its "before"). A build held to fewer workers would slow the load less and
take longer: not measured.

### 6. Bytes written under steady writes: HNSW, VectorChord and proven again (P92 continued)

The objection (red team, round 9): "Each fold writes the whole cache again, so under steady writes
proven wears out SSDs and floods WAL archives." P92 measured proven and the table alone. This
section adds HNSW and VectorChord under the same load, and proven again on this round's build.
`lab/vec/wear.py` (pg-sb, one cluster on /dev/shm): 800,000 rows of Cohere 1M as `halfvec`, 4
writers that insert 100 rows and delete 100 random live rows a second for 30 minutes, one row a
transaction; `VACUUM w` every 10 minutes and once at the end, then a CHECKPOINT. `fsync`,
`synchronous_commit` and `full_page_writes` on, `checkpoint_timeout` 5 min, `max_wal_size` 4 GB,
`shared_buffers` 1 GB, autovacuum off for the table. HNSW has m 16 and ef_construction 64;
VectorChord has 2,000 lists, residual quantization and `rerank_in_table`. The same seeds give
each engine the same rows inserted and deleted.

| | proven (P92, fc0f5af6) | proven (8e9affdf) | HNSW | VectorChord | table alone (P92) |
|---|---|---|---|---|---|
| index build | 40.6 s | 48.8 s | 209.4 s | 133.5 s | |
| VACUUMs | 3: 3.0, 3.7, 2.9 s | 3: 5.0, 5.1, 5.3 s | 2: 1,968 s, 3,463 s | 3: 2.4, 2.2, 2.8 s | 3: 1.0, 1.2, 1.8 s |
| WAL (full-page images) | 3,655 MB (468,889) | 3,654 MB (468,695) | 50,296 MB (6,910,063) | 4,418 MB (599,161) | 3,424 MB (441,247) |
| relation pages written | 3,097 MB | 3,097 MB | 79,351 MB | 3,476 MB | 2,787 MB |
| relations extended | 206 MB | 206 MB | 637 MB | 98 MB | 98 MB |
| cache files written (folds) | 4,856 MB (8) | 4,856 MB (8) | | | |
| total | 11,608 MB | 11,607 MB | 129,647 MB | 7,894 MB | 6,211 MB |
| bytes a row changed (360,000) | 33,811 | 33,809 | 377,624 | 22,994 | 18,092 |
| above the table alone | 5,397 MB | 5,396 MB | 123,436 MB | 1,683 MB | |
| table, before and after | 1,250, 1,345 MB | 1,250, 1,345 MB | 1,250, 1,532 MB | 1,250, 1,344 MB | 1,250, 1,344 MB |
| index, before and after | 33, 145 MB of pages; 593 MB cache | the same | 1,580, 1,935 MB | 183, 187 MB | |
| first write to last VACUUM | 1,805 s | 1,808 s | 6,034 s | 1,805 s | 1,804 s |

HNSW's VACUUMs could not keep up. The first, due at 10 minutes, took 1,968 s (33 minutes) at 100%
of one core, in the HNSW index's phase; so the second did not start before the writes ended, and
the last took 3,463 s (58 minutes) for 120,000 dead rows. pgvector repairs the graph around each
deleted row. Meanwhile dead rows piled up: the table grew from 1,250 to 1,532 MB and the index from
1,580 to 1,935 MB. The writers kept their rate (no second behind, no error). The bytes: 50 GB of
WAL, 6.9 million of them full-page images, as each repair touches pages again after each
checkpoint, and 79 GB of relation pages written. The index is larger than shared_buffers (1 GB),
so part of those page writes are evictions; a server with more shared_buffers would write fewer
pages, but not less WAL. The WAL alone is 4.3 times all that proven wrote in P92.

VectorChord writes the least of the three indexes: 1,683 MB above the table alone, against
proven's 5,396 MB. proven's WAL and page writes together (6,957 MB) are less than VectorChord's
(7,992 MB). The difference is the cache files: each of proven's 8 folds writes the whole cache
anew (607 MB on average; the cache was 593 MB at the start and the end). Three of them are the VACUUMs': a VACUUM that removes rows writes a new cache,
because once it ends, the ctid of a removed row may be given to a new row while the old cache
still names it. The other five came when the unfolded rows reached the fold line (a sixteenth
of the cache's rows: 50,000 here). So, under this load, proven writes 1.47 times VectorChord's
bytes and an eleventh of HNSW's. Per row changed: proven 33.8 KB, VectorChord
23.0 KB, HNSW 377.6 KB, the table alone 18.1 KB.

proven on this round's build wrote the same bytes as on fc0f5af6, to within 1 MB. Its VACUUMs
took 5.0 to 5.3 s against 3.0 to 3.7 s. We think the cause is the read checks (P84), which check
each cache unit as a fold reads the old cache; we did not profile it.

What would narrow the gap, not done: a VACUUM could leave the cache as it is and
mark the removed rows in the pages (it writes a bit a row there already), with every search
skipping marked rows until the next fold drops them. That would have saved the three VACUUM
folds here (about 1.8 GB, which would bring proven to about 9.8 GB, still above VectorChord). Each
search would then read the marks, and a ctid given to a new row while the cache still names
it, the case the rewrite exists for, would rest on that read. The five folds for inserts are
the cost of keeping one cache in list order; writing only the new rows would need a second
segment that searches also read.

## P104. Round 15: 1M, 2M and 4M rows of Cohere 10M (2026-12-13)

The objection: "Past 1M rows you are an IVF index: your cost grows like the square root of the
rows, and a graph's like their logarithm. P103 stops at 1M." `lab/vec/scale10m.py` builds a
partial index on the first N rows of pg10m's `items` (Cohere 10M as `halfvec(768)`; `WHERE id < N`,
and each query carries the same predicate) for N = 1M, 2M and 4M, one index at a time, on
library 8e9affdf. Two proven settings: its default lists (one per 64 rows) and 4·√N lists (the
setting of REPORT's 10M table). HNSW (m 16, ef_construction 200) ran at 1M only: its 2M index
(about 3.9 GB) does not fit shared_buffers (2 GB) on this machine, and its 4M index does not fit
the disk. The index and the table blocks of the first N rows were prewarmed, plans checked; one
client, 200 queries, three timed passes a setting, the middle one logged.

**The truth, and a fault in the first check.** The truth for N is proven's exact search, checked
against a scan of every row with id < N on 5 queries. The heap of `items` is not in id order:
1.0% of the rows with id < 1M and 1.5% of those < 2M lie outside the block range that holds the
rest. The first check scanned only that range, and at 2M it reported 1 query of 5 that differed:
the scan had missed the true neighbour, not proven. The script now keeps a map of the ctid of each
row with id < 4M (one sequential pass) and reads the rows outside the range by TID. With it, every
check read all N rows and found 0 queries that differ at 1M, 2M and 4M.

Builds (proven with its spool on /dev/shm, see the script's header):

| rows | engine | lists | build | index pages | cache file | memory above idle, peak |
|---|---|---|---|---|---|---|
| 1M | proven | 15,625 | 81.8 s | 20 MB | 901 MB | 2,145 MB |
| 1M | proven 4·√N | 4,000 | 71.3 s | 18 MB | (not logged) | 1,797 MB |
| 1M | HNSW | — | 714.2 s | 1,953 MB | — | 6,865 MB |
| 2M | proven | 31,250 | 197.9 s | 38 MB | 1,801 MB | 3,422 MB |
| 2M | proven 4·√N | 5,657 | 161.1 s | 33 MB | 1,789 MB | 3,446 MB |
| 4M | proven | 62,500 | 532.5 s | 74 MB | 3,600 MB | 6,908 MB |
| 4M | proven 4·√N | 8,000 | 359.8 s | 65 MB | 3,576 MB | 6,853 MB |

The cache takes about 900 MB a million rows, on the disk and in memory.

Recall and median ms at each `proven.recall` target (p95 in brackets for 0.99):

| target | proven 1M | proven 2M | proven 4M | 4·√N 1M | 4·√N 2M | 4·√N 4M |
|---|---|---|---|---|---|---|
| 0.85 | 0.8440, 1.89 | 0.8015, 2.21 | 0.7930, 1.94 | 0.8550, 1.68 | 0.8505, 2.03 | 0.8445, 2.09 |
| 0.9 | 0.9115, 2.19 | 0.8840, 2.22 | 0.8630, 2.34 | 0.8550, 1.76 | 0.9245, 2.65 | 0.9115, 2.90 |
| 0.95 | 0.9575, 2.78 | 0.9405, 2.97 | 0.9215, 3.01 | 0.9310, 2.11 | 0.9245, 2.55 | 0.9115, 2.95 |
| 0.97 | 0.9575, 2.55 | 0.9770, 3.86 | 0.9675, 3.81 | 0.9740, 2.95 | 0.9675, 3.76 | 0.9575, 4.01 |
| 0.99 | 0.9870, 3.54 (5.44) | 0.9770, 4.31 (7.03) | 0.9885, 5.45 (8.57) | 0.9930, 4.09 (6.31) | 0.9890, 5.45 (9.20) | 0.9865, 5.60 (10.6) |
| 0.995 | 0.9965, 5.28 | 0.9940, 5.30 | 0.9885, 5.32 | 0.9930, 4.11 | 0.9890, 5.28 | 0.9865, 5.45 |

HNSW at 1M: 0.8205 in 1.79 ms (`ef_search` 20), 0.9410 in 4.57 (80), 0.9670 in 7.50 (160),
0.9825 in 12.0 (320), 0.9900 in 22.0 (640), 0.9910 in 32.0 (1,000). The queries of this set are
harder than Cohere 1M's: at the same `ef_search` HNSW took about the same time as in P103 section
4 (12.0 against 10.85 ms at 320) but found less (0.9825 against 0.9925).

What this shows:

- **Time against rows.** At about 0.99, proven's default index took 3.54 ms at 1M and 5.45 ms at
  4M: 1.5 times the time for 4 times the rows (a square root would be 2 times). The 4·√N index
  took 4.09 and 5.60 ms (1.4 times). At 1M, HNSW took 22.0 ms for 0.990, 6.2 times proven's 3.54
  ms for 0.987.
- **Where proven loses.** `proven.recall` undershoots more as the rows grow. Its table of
  recall against lists is measured at build time; at 1M the target 0.99 found 0.987, at 2M 0.977,
  at 4M 0.9885; the target 0.85 found 0.844, 0.802 and 0.793. Several targets give the same
  lists (the same recall in two rows of a column), because the table is coarse. A user who needs
  0.99 at 2M rows must set 0.995. This is a fault to fix, not a property of IVF; it is open.
  (P110: with `proven_calibrate` on 500 queries every target holds at 4M, and at 2M all but 0.9
  and 0.95.)
- **Fixed cost on this set.** proven's lowest setting took 1.7 to 2.2 ms here, against 0.98 to
  1.10 ms on Cohere 1M (P103 section 4); HNSW's lowest took the same on both. We did not find the
  cause. Two things differ: the queries, and the table (10M rows, its blocks prewarmed into the OS
  cache, not into shared_buffers).
- **Not measured.** HNSW past 1M (memory and disk), and proven at 10M on this build. REPORT's
  10M row (build once-cf0b5e8, fixed lists, not `proven.recall`) found 0.9883 in 3.47 ms at 512
  of 12,649 lists; it is not comparable with the rows above.

## P105. Round 15: a vacuum writes a mask, not a whole cache (2026-12-13)

The objection (red team, round 15, objection 5): "Each vacuum that removes rows writes the whole
cache again. Under steady writes, that is a large part of proven's extra bytes (P103: 3 of the 8
folds). And on a disk with less room than one cache, VACUUM fails with SQLSTATE 53100, so
autovacuum fails again at each run, and the table's dead rows stay until someone runs
`VACUUM (INDEX_CLEANUP OFF)` by hand."

P103 named the remedy and did not build it. pg_proven now has it (commits 169348f, d2aa3cb,
4d99f5a and 83ba0cd; kernel 4f63c61).

### What changed

- A vacuum that removed rows writes a mask in place of a cache file: one bit for each row of the
  cache file, set for the rows that stay (125 KB at 1M rows, 1.25 MB at 10M). It does so when the
  rows it keeps are at least three quarters of the cache file's rows, fewer than 64 masks came in a
  row, and the unfolded rows are under the fold line. It also writes a mask, whatever it removed,
  when no cache directory has room for a whole cache, up to 126 masks in a row.
- The mask has the name that the new fold's cache file would have, with `.mask` for `.seg`. Its
  trailer holds the fold, the nonce and the row counts of the mask and of the cache file under it,
  the checksum of that cache file, and its own checksum. A node uses a mask only over the file
  whose checksum it holds.
- Before it writes a mask, the vacuum checks the cache file under it (the row ids of a checked
  cache, or the checksum of an older one). If the file is damaged, the vacuum stops with an error
  and the cache is made again.
- The vacuum moves the metapage to the new fold and flushes its WAL. Only then does it remove the
  masks of earlier folds.
- Searches pass over the rows the mask clears, and size themselves on the live rows.
- A node that has the cache file but not the mask (a standby, or a node that lost the mask) makes
  the mask from the index's pages.
- Kernel 4f63c61: a filter that keeps at least one row in eight now names the lists it read, as an
  unfiltered search does. A mask acts as such a filter, so a SERIALIZABLE search still takes its
  predicate locks per list, not on the whole index. The commit also has four fixes from a review
  of the kernel's unsafe code (assertions on shapes and lengths that a damaged file could break).
- pg_proven d2aa3cb has the pg_proven fixes from the same review: damaged datums, metapage column
  counts, a SIGBUS on the build spool, a row limit, and errors in the walk of a plan.

### Tests

`tests/once.py` M1 (new, 7 checks): a VACUUM that removes 5,000 of 40,000 rows writes a mask of
2,584 bytes, and the fold moves from 0 to 1; `proven_check_cache` finds the cache file and the mask
sound; 4,000 inserted rows take ctids of removed rows, and exact searches find them and only them;
a SERIALIZABLE search holds no lock on the whole index before or after; a restart reads the mask; a
node whose mask was removed makes it again; a second VACUUM writes a second mask and removes the
first; `proven_fold` then writes a whole cache; a standby makes its own mask from the pages and
answers as the primary does.

D1 changed: on a 300 MB tmpfs with 12 MB free, VACUUM used to fail with SQLSTATE 53100. It now
writes one mask (under 64 KB), moves the fold on, and exact searches follow.

The full suite on library b2854436 (pg_proven 4d99f5a): 161 of 163 checks passed. The two that
failed were D1 (it expected the old error) and X11 (a debug message counted the cache file's rows,
removed rows included, in place of the live rows). Both are fixed in pg_proven 83ba0cd (library
bdf461ec), where X11, D1 and M1 pass (15 of 15 checks).

### Bytes written under steady writes

`lab/vec/wear.py` with P103's settings (pg-sb, one cluster on /dev/shm): 800,000 rows of Cohere
1M as `halfvec`; 4 writers insert 100 rows and delete 100 random live rows a second for 30
minutes, one row a transaction; `VACUUM w` every 10 minutes and once at the end, then a
CHECKPOINT. `fsync`, `synchronous_commit` and `full_page_writes` on. The same seeds give each run
the same rows inserted and deleted. The other columns are P103's.

| | proven (library 8e9affdf, P103) | proven with masks (library bdf461ec) | VectorChord (P103) | HNSW (P103) | table alone (P92) |
|---|---|---|---|---|---|
| VACUUMs | 3: 5.0, 5.1, 5.3 s | 3: 1.4, 1.5, 1.9 s | 3: 2.4, 2.2, 2.8 s | 2: 1,968 s, 3,463 s | 3: 1.0, 1.2, 1.8 s |
| WAL (full-page images) | 3,654 MB (468,695) | 3,653 MB (468,564) | 4,418 MB (599,161) | 50,296 MB (6,910,063) | 3,424 MB (441,247) |
| relation pages written | 3,097 MB | 3,096 MB | 3,476 MB | 79,351 MB | 2,787 MB |
| relations extended | 206 MB | 205 MB | 98 MB | 637 MB | 98 MB |
| cache files written | 4,856 MB (8 whole caches) | 1,874 MB (3 whole caches, 3 masks) | | | |
| total | 11,607 MB | 8,624 MB | 7,894 MB | 129,647 MB | 6,211 MB |
| bytes a row changed (360,000) | 33,809 | 25,119 | 22,994 | 377,624 | 18,092 |
| above the table alone | 5,396 MB | 2,413 MB | 1,683 MB | 123,436 MB | |
| cache at the start and the end | 593, 593 MB | 593, 619 MB | | | |

Each VACUUM wrote a mask in place of a whole cache. The run also wrote fewer whole caches for
inserts: 3, where P103 counted 5. 180,000 inserts at a fold line of 50,000 rows explain 3. We did
not log the cause of each fold in either run, so we cannot say why P103 had 2 more. The cluster with proven now writes 8.6 GB, 26% less than
before, and 1.09 times VectorChord's 7.9 GB (it was 1.47 times). Above the table alone, proven
writes 2.4 GB against VectorChord's 1.7 GB. proven's WAL and page writes alone (6.7 GB) are still
less than VectorChord's (8.0 GB); the difference is the 3 folds for inserts. The VACUUMs took 1.4
to 1.9 s, against 5.0 to 5.3 s: a mask is a pass over the dead rows and a 100 KB file, not a 600
MB file.

The cache at the end is 619 MB, not 593: the cache file under a mask still holds the rows it
clears until the next whole fold, which drops them.

The index build took 63.0 s against 48.8 s in P103. Other work ran on the machine during this
build (a search through a large file), so we do not count this as a change. In the disk test
below, the same build made 200,000 rows' index in 9.2 s (13.1 s on b3a0f16).

### Autovacuum on a disk with less room than one cache

`lab/vec/limits.py disk` (P61's setup): the data directory on a tmpfs of 1,100 MB, the WAL on the
real disk, 200,000 rows of Cohere 1M, then 100,000 rows inserted with 60 MB kept free, then
5,000 rows deleted and `VACUUM` with 60 MB free. A new step follows: three rounds, each a DELETE
of 5,000 other rows, then autovacuum turned on for the table (naptime 5 s, threshold 1,000 rows)
for up to 120 s, still with 60 MB free. Then the room is given back. After each step, 20 queries
that search every list are compared with a sequential scan. The same script ran on round 14's library
(8e9affdf, the md5 of the .so) and on that of pg_proven 83ba0cd (bdf461ec), one after the other.

| Step | library 8e9affdf (round 14, before) | library bdf461ec (pg_proven 83ba0cd, masks) |
|---|---|---|
| Build with 150 MB free | fails at once, leaves nothing | the same |
| Build with room | 9.3 s, 442 MB at its peak, 155 MB kept | 9.2 s, the same room |
| Insert batches that failed, of 100 | 0 | 0 |
| `VACUUM` after the deletes | fails at once: SQLSTATE 53100, "needs about 238 MB, and the disk has 60 MB free"; `VACUUM (INDEX_CLEANUP OFF)` then succeeds | succeeds in 0.4 s, with a mask |
| Autovacuum, round 1 | 24 runs in 120 s, each fails with the same error; 10,000 dead rows left | runs once, succeeds; no dead rows left after 6 s |
| Autovacuum, round 2 | 24 failures; 15,000 dead rows | succeeds after 7 s; no dead rows |
| Autovacuum, round 3 | 24 failures; 20,000 dead rows | succeeds after 8 s; no dead rows |
| Masks on the disk after each round | none | one (each vacuum removes the one before) |
| With room again | `VACUUM` succeeds | `VACUUM` succeeds; the next fold writes a whole cache |
| Exact answers that differ from the scan, of 20, at each step | 0 | 0 |

Before the mask, autovacuum could not vacuum the table while the disk had less room than one
cache. It failed every 5 s, and the dead rows grew by 5,000 a round. A server in that state needs
someone to run `VACUUM (INDEX_CLEANUP OFF)` by hand, or Postgres's failsafe near wraparound. With
the mask, the vacuum needs a 25 KB file at 200,000 rows, so autovacuum works as it does on a table
with no proven index.

What remains:
- A build still needs room for its spool and its cache (442 MB at its peak here).
- Inserts still do not fold while the disk has no room for a whole cache: searches read every
  unfolded row (59 MB of them here) until room comes back.
- With no room for a whole cache, a vacuum writes masks over the same cache file whatever it
  removed, up to 126 in a row (the metapage's history must still name the file). The vacuum
  after that needs room for a whole cache, as before, and fails with SQLSTATE 53100 without it.
  At one VACUUM an hour, that is about 5 days on a full disk.
- While masks clear rows, the cache file keeps those rows, and searches pass over them. A search
  costs more as they grow; with room, a vacuum writes a whole cache once a quarter of the rows are
  gone. With no room, nothing bounds that share but the 126 masks. P109 times searches under
  masks: with 25% of the rows cleared, exact searches took 29% longer than after a whole fold.

## P106. Round 15: Qdrant with a larger graph, in turn with proven (2026-12-13)

The objection: "You beat Qdrant at its defaults (m 16, `ef_construct` 100). Teams that run Qdrant
in production raise both." So we built Qdrant's graph at m 32 and `ef_construct` 256, and ran it in
turn with proven on the same machine, rows and queries.

**Method.** Scratch script `qrunK.sh`; rows in log.tsv from 2026-12-13T22:03 to 22:40.
- Qdrant 1.20.3 (P87's build), storage on /dev/shm, loopback only, telemetry off. Collection
  `cohere_1m_int8_m32`: cosine, m 32, `ef_construct` 256, int8 scalar quantization (`always_ram`),
  2 segments (its throughput setting), the `m100` payload field indexed before the load. Searched
  at `hnsw_ef` 16 to 1,024, with no rescoring and with rescoring at oversampling 1 and 2, and
  with ACORN under the filter.
- proven: pg-fold (Postgres 18.7, vectors in TOAST, pgvector's default), library bdf461ec
  (pg_proven 83ba0cd, the mask build), the same index as P99. Settings: 32 to 1,024 lists and
  `proven.recall` 0.9, 0.95 and 0.99 with no filter; 1,024 to 4,096 lists under 1 in 100.
- 500 queries, LIMIT 10. One client for the latency (three timed passes, the middle one logged),
  then 8 clients for queries a second and the server's CPU a query. Order: Qdrant, proven,
  proven, Qdrant. Postgres was stopped while Qdrant ran. Qdrant's CPU time did not move while
  proven ran (4359 to 4360 s, then 4360 to 4360 s).

**Load.** The upload took 51.5 s. Every point was indexed 1,131 s after the upload began (19
minutes; P87's int8 collection on the default graph took 392 to 632 s, and proven's build of its
index takes 48 to 150 s). After the load, Qdrant held 11.7 GB resident and 8.1 GB of storage on
the tmpfs, with 4.9 GB of memory left on the machine; after the runs, 7.0 GB and 4.1 GB.

**Results.** Ranges are over the two passes of each system. CPU is the server's CPU a query with
8 clients. Qdrant's rows use oversampling 2 unless the row says otherwise.

| filter, recall | proven | Qdrant, m 32, `ef_construct` 256 |
|---|---|---|
| none, ~0.85 | 0.8620 (32 lists): CPU 0.64 to 0.70 ms; 0.77 to 0.82 ms; 4,415 to 4,862 q/s | 0.8408 (ef 16, no rescoring): CPU 0.64 to 0.66 ms; 1.52 to 1.64 ms; 3,168 to 3,294 q/s |
| none, ~0.98 | 0.9860 (512 lists): CPU 0.94 to 0.98 ms; 1.14 to 1.22 ms; 3,416 to 3,540 q/s | 0.9772 (ef 64): CPU 1.19 to 1.28 ms; 2.42 to 2.80 ms; 2,005 to 2,078 q/s |
| none, ~0.99 | 0.9948 (1,024 lists): CPU 1.15 to 1.21 ms; 1.43 to 1.45 ms; 2,865 to 3,047 q/s | 0.9910 (ef 128): CPU 1.91 to 2.01 ms; 3.33 to 3.66 ms; 1,411 to 1,512 q/s |
| none, ~0.995 | 0.9948 (1,024 lists, as above) | 0.9954 (ef 256): CPU 3.30 to 3.59 ms; 5.01 to 5.74 ms; 908 to 1,002 q/s |
| none, above 0.995 | not run | 0.9966 (ef 512): CPU 6.12 to 6.78 ms; 8.84 to 9.53 ms; 512 to 585 q/s |
| none, exact | 1.0: CPU 15.0 to 17.2 ms; 20.9 to 22.0 ms; 226 to 257 q/s | 1.0: 304 to 308 ms (one client) |
| 1 in 100, ~0.87 to 0.93 | 0.9320 (1,024 lists): CPU 0.75 to 0.76 ms; 0.97 ms; 4,140 to 4,468 q/s | 0.8676 (ef 16, no rescoring): CPU 0.59 to 0.62 ms; 1.34 to 1.39 ms; 3,385 to 3,511 q/s |
| 1 in 100, ~0.975 | 0.9748 (2,048 lists): CPU 0.84 ms; 1.08 to 1.09 ms; 3,925 to 4,005 q/s | none: no setting gave between 0.911 and 0.995 |
| 1 in 100, ~0.995 | 0.9946 (4,096 lists): CPU 1.00 to 1.04 ms; 1.21 to 1.25 ms; 3,197 to 3,315 q/s | 0.9952 (ef 64): CPU 0.99 to 1.00 ms; 1.90 to 1.93 ms; 2,365 to 2,377 q/s |
| 1 in 100, ~0.998 | not run | 0.9978 (ef 128): CPU 1.43 to 1.50 ms; 2.39 to 2.50 ms; 1,709 to 1,870 q/s |

`proven.recall` 0.9, 0.95 and 0.99 gave 0.9450, 0.9696 and 0.9948 with no filter: each met its
target. Without rescoring, Qdrant's int8 scores stopped at 0.9196 with no filter (ef 1,024, 15.7
to 16.7 ms) and at 0.9108 under 1 in 100, at every `ef`; rescoring at oversampling 1 only
reorders the same 10 points, so it gave the same recall. ACORN under 1 in 100 gave 0.9106 to
0.9108 at 20 to 53 ms. Qdrant's exact search under 1 in 100 gave 0.9998 at 3.93 to 4.10 ms; we
did not run proven's exact search under that filter in this run.

**What it shows.**
- **With no filter, proven still costs less server CPU from about 0.98 up, at higher recall.**
  Near 0.98, 18% to 27% less (0.9860 against 0.9772). Near 0.99, 1.6 to 1.7 times less (0.9948
  against 0.9910). Against Qdrant's 0.9954, 2.7 to 3.1 times less. Near 0.85 the two cost the
  same (0.64 to 0.70 ms against 0.64 to 0.66), with proven at 0.862 against 0.841. One client
  waits 2.3 to 2.5 times less near 0.99, and 8 clients get 1.9 to 2.2 times the queries a second.
- **The larger graph helped Qdrant.** Against its default graph in P90 (different runs, so
  compare with care), near 0.995 its CPU fell by about a fifth: 3.30 to 3.59 ms at 0.9954,
  against 4.27 to 4.65 ms at 0.9958. So proven's lead there fell from 3.3 to 4.2 times to 2.7 to
  3.1 times.
- **Under 1 in 100 near 0.995, the two cost the same server CPU.** Qdrant used 0.99 to 1.00 ms at
  0.9952, proven 1.00 to 1.04 ms at 0.9946: Qdrant costs 1% to 5% less. Against Qdrant's tenant
  setup in P99 (0.9926 at 1.14 to 1.31 ms), the larger graph gives more recall for less CPU. One
  client still waits 35% less with proven (1.21 to 1.25 ms against 1.90 to 1.93), and 8 clients
  get 35% to 40% more queries a second; on this machine that lead comes from the client side
  (below).
- **Loss: under 1 in 100, Qdrant reached 0.9978 at 1.43 to 1.50 ms of CPU, and we did not run
  proven above 0.9946 in this run.** Under 1 in 100 below 0.93, Qdrant without rescoring costs
  less (0.8676 at 0.59 to 0.62 ms, against proven's lowest setting here, 0.9320 at 0.75 to 0.76),
  as in P90 and P91.
- **The client.** The 8 clients share the server's 4 cores. Qdrant's Python gRPC client used 0.39
  to 0.73 ms of CPU a query, psycopg 0.12 to 0.17. On a separate client machine, the server CPU
  above is what would bound each system's queries a second. A compiled Qdrant client was not
  tested.
- **Build and memory.** Qdrant took 19 minutes to index the larger graph, 8 to 24 times proven's
  build. Qdrant's resident memory varies by GBs between runs of the same collection (P87), so we
  do not compare memory more closely than that.

**Not done.** proven under 1 in 100 above 4,096 lists, and its exact search there, in turn with
this collection (P109 ran them the next night, not in turn: 1.0000 at 1.20 to 1.24 ms of CPU). Qdrant at m 48 or 64, with its vectors on disk, in distributed mode, or with a
compiled client. More cores, other data.

## P107. Round 16: a review of what is left, and six claims checked (2026-12-13)

A sub-agent read REPORT, the README and the journal (no runs) and named the objections a buyer of a
competing database would still raise, and the claims our evidence does not carry. We checked each
claim against the journal before changing anything.

**Claims checked.**

| Claim (REPORT) | Finding | Done |
|---|---|---|
| Round 3: "Nothing else ran during the timings." | True for most tables, but the x86 kernel table says it was taken while builds ran, and some later timings (P92's HNSW, P105's build) ran beside other work | Reworded: each table that ran beside other work says so |
| The Qdrant row led with "1.4 to 3.1 times less server CPU ... than the fastest of the four Qdrant setups" | All four used Qdrant's default graph. Against the larger graph (P106), proven costs 18% to 27% less near 0.98 | The row now leads with the strongest setup |
| Near-duplicates: "proven's index is 4 MiB of pages against 539 MiB" | P102 says the codes are in the cache file; the REPORT row left that out. HNSW's differing rows were differences among near-equal distances (P102 says so) | The row names the cache file and calls HNSW's differences ties |
| "Exact search now reads about 7 GB/s. That is this machine's memory bandwidth for one thread" | P102's `bw.py`: one copy process moves 19.9 GB/s (reads and writes), so one thread reads about 10 GB/s; exact search is at about 70% of that | Reworded: some gain is left, not twice |
| The recall and scale rows did not cite P104 | True: P104's undershoot at 2M and 4M rows (0.99 found 0.977 at 2M; 0.85 found 0.793 at 4M) was in no REPORT row | Both rows now cite it, as an open fault |
| "postgres_fdw still queries shards one after another" is a setup fault (log: `async_append=False`) | Partly. REPORT already gives the cause: the Limit node above each foreign scan rules out an async Append. But shards.py's comment said the four run at once | Comment corrected; a way to run them at once inside Postgres is on the list below |

**Objections still open**, ranked by the review, with what we plan:

1. "Without your Python client, Qdrant ties you on filtered search." (Done: P118.) Under 1 in 100 near 0.995 the two
   cost the same server CPU (P106), and Qdrant's tenant setup costs less under 1 in 1,000 (P99). Every
   queries-a-second figure had the clients on the server's 4 cores. Plan: `srvonly.sh` (written, not
   run): servers on cores 0 to 2, a compiled client on core 3 (C with libpq; Rust with Qdrant's gRPC
   crate), each reading the server's CPU at the moments its clock starts and stops.
2. "Your index wants about 0.9 GB of RAM per million vectors; Qdrant with binary quantization keeps a
   tenth." Every Qdrant run kept its storage in memory. Plan: Qdrant with vectors on disk and binary
   quantization against proven, both under a memory limit.
3. "The build you would ship has never run for long." The one-hour soak predates the read checks,
   the current cache layout and masks. Plan: a long soak on the mask build with a standby, autovacuum
   writing masks, and rebuilds. (Done: P111.)
4. "The recall setting misses its target as the table grows" (P104). Plan: `proven_calibrate` at 2M
   and 4M (queued; the first try failed on a catalog made before the function joined version 0.3.0),
   then a finer build-time table if calibration is the only fix. (Done: P110.)
5. "Your headline rows come from builds you no longer ship." The scorecard and the 10M tables
   predate the read checks. Plan: one pinned build, one session, in turn.
6. "The cache and mask files are outside the WAL: show a power cut." (Done: P116.) Every crash test kept the page
   cache. Plan: only if a write-dropping layer (FUSE or dm-log-writes) works in this container.
7. "You never timed the keyword half of hybrid search." Plan: reciprocal rank fusion in one SQL
   statement against Weaviate's hybrid search on the same text and vectors.
8. "Your harness has set competitors up wrong before." Weaviate's ACORN found 0.47 to 0.75 under an
   uncorrelated 1% filter and we did not find why (P103). Plan: compare its results with its own flat
   search on the same filter, query by query. (Done: P113. Our truth matches its flat search on every query; ACORN
   reaches 0.81 at most.)

## P108. Round 16: OLTP beside a rebuild, three rounds, and a disk that filled (2026-12-14)

P103 section 5 ran pgbench's TPC-B-like load beside one REINDEX INDEX CONCURRENTLY of each index,
one run each. With no rebuild, its rate varied by up to 11%, and after proven's rebuild the rate
stayed 16% below its rate before. This round runs the same test three times on the masks build
(pg_proven bdf461ec, pg-fold), in turn: rounds 1 and 3 run proven, then HNSW, then the control;
round 2 runs HNSW first. Each run is as in P103: scale 20, 4 clients and 2 threads on the 4 cores,
the rebuild 60 s into the load, and 60 s of load after it.

**The disk filled on the first try.** `oltp.py` did not set max_wal_size itself; round 14 set it to
1 GB by hand. pg-fold's postgresql.conf has max_wal_size = 16 GB and checkpoint_timeout = 30 min,
and round 1 ran at those settings (the rows have no `max_wal_size` field). In round 2, 17 minutes
into HNSW's rebuild, pg_wal held 5.5 GB and the disk filled:

1. The REINDEX failed with "could not extend file". It left an invalid index,
   `cohere_1m_s_hnsw_ccnew`, of 787 MB.
2. The WAL writer could not write a new segment, and the server stopped with a PANIC.
3. The first crash recovery failed in the same way, so round 2's proven run and round 3 could not
   connect.

To recover, we deleted two build directories of our own (2.8 GB), started the server (redo took
57 s), and dropped the invalid index with DROP INDEX CONCURRENTLY. pg_wal still held 351 segments
recycled for later use. With max_wal_size at 1 GB, 380 WAL switches with a CHECKPOINT every 40 made
Postgres remove them: pg_wal went from 5.5 GB to 1.1 GB, and the disk had 8.0 GB free. Every index
on `cohere_1m` was valid after the recovery. `oltp.py` now sets max_wal_size for the run (1 GB, or
`MAX_WAL`) with ALTER SYSTEM, resets it after, and runs a CHECKPOINT before each run (open-search-bench
3766b33). The log rows now carry `max_wal_size`.

A failed REINDEX CONCURRENTLY of HNSW leaves its partial copy behind, and the disk keeps it until
someone drops it. pg_proven's automatic rebuild drops such a copy with DROP INDEX CONCURRENTLY,
and before each try it checks that the file system holds room for a second cache (pg_proven
`src/reindex.rs`). HNSW has no automatic rebuild, so for HNSW this is a step for the operator.

**Results at max_wal_size = 1 GB** (transactions a second; "before" is from 10 s to the rebuild's
start, "after" the 60 s after its end):

| round | run | rebuild | before | during | after | during / before | latency before / during |
|---|---|---|---|---|---|---|---|
| 1 | proven | 140.4 s | 6,486 | 5,860 | 6,477 | 0.90 | 0.61 / 0.70 ms |
| 1 | HNSW | 991.7 s | 6,612 | 2,375 | 6,470 | 0.36 | 0.60 / 1.86 ms |
| 1 | control | — | 6,668 | 6,663 | 6,766 | 1.00 | 0.60 / 0.60 ms |
| 2 | HNSW | 956.3 s | 6,726 | 2,316 | 6,817 | 0.34 | 0.59 / 1.90 ms |
| 2 | proven | 132.8 s | 6,745 | 5,980 | 6,845 | 0.89 | 0.59 / 0.69 ms |
| 2 | control | — | 6,599 | 6,515 | 6,391 | 0.99 | 0.60 / 0.61 ms |
| 3 | proven | 143.2 s | 6,427 | 6,131 | 6,813 | 0.95 | 0.62 / 0.68 ms |
| 3 | HNSW | 951.9 s | 6,824 | 2,422 | 6,718 | 0.35 | 0.58 / 1.86 ms |
| 3 | control | — | 6,790 | 6,787 | 6,785 | 1.00 | 0.59 / 0.59 ms |

- proven's rebuild took 133 to 143 s, and the load kept 89% to 95% of its rate during it.
- HNSW's rebuild took 952 to 992 s, and the load kept 34% to 36% of its rate. Its latency was
  three times as high.
- Counted as transactions not done during the rebuild, against the rate before it: proven 42,000 to
  102,000, HNSW 4.19 to 4.22 million. HNSW's rebuild cost 41 to 99 times as many transactions.
- With no rebuild, the rate varied by at most 3.2% over the same windows (round 2: "after" 6,391
  against 6,599).
- After proven's rebuild the rate was 0.999, 1.015 and 1.060 of its rate before. Round 14's 16% drop
  after the rebuild did not occur again.

Round 1 at max_wal_size = 16 GB, before the disk filled: proven rebuilt in 143.4 s, and the load ran
at 6,066 transactions a second during the rebuild against 5,815 before (1.04). HNSW rebuilt in
1,006.3 s at 2,305 against 6,340 (0.36). The control kept 0.97.

Against round 14 (pg_proven 8e9affdf, one run): proven's rebuild took 178.9 s and kept 0.81 of the
rate, and HNSW kept 0.35. HNSW's figure repeats. proven's rebuild is 20% to 26% shorter and slows
the load less on bdf461ec. We did not find why: the builds differ, and round 14 had one run.

Limits. One machine with 4 cores, which the load and the build share. Both builds used
max_parallel_maintenance_workers (6) and maintenance_work_mem (2 GB). A build held to fewer workers
would slow the load less and take longer: not measured.

## P109. Round 16: searches under a mask, and proven under 1 in 100 above 4,096 lists (2026-12-14)

### 1. Searches under a mask against a whole fold (P105 continued)

The objection: "A vacuum that writes a mask leaves the removed rows in the cache file, and every
search passes over them until a whole fold drops them." P105 did not time this. `lab/vec/masks.py`
(pg-sb, library bdf461ec, a throwaway cluster on /dev/shm) builds two tables of the first 300,000
rows of Cohere 1M as halfvec, each with a proven index. It deletes the same rows from both (10% or
25%), then runs VACUUM, which writes a mask on each. One new row then goes into both. `proven_fold`
on the "b" table folds it, which writes a whole cache of the live rows. The "a" table keeps its
mask and holds the new row unfolded. Both tables' exact searches give the same ids for all 300
queries. Three rounds, in turn (a then b, then b then a), 300 queries, one client.

The first run of this script (2026-12-13 22:40) had no new row, so `proven_fold` folded nothing and
both tables kept a mask. Its rows in log.tsv compare a mask with a mask and do not answer the
question. The script now inserts the row first (open-search-bench 851c4e8), and this run's setup
rows show a `.mask` file on "a" and a `.seg` file on "b".

Median ms over the three rounds (lowest / middle / highest), recall:

| rows cleared | setting | under a mask | after a whole fold | mask / whole (middle) |
|---|---|---|---|---|
| 10% | `proven.recall` 0.9 | 0.99 / 1.06 / 1.20 (0.9487) | 0.98 / 1.05 / 1.16 (0.9480) | 1.01 |
| 10% | 0.95 | 1.00 / 1.03 / 1.12 (0.9777) | 0.94 / 0.97 / 1.03 (0.9777) | 1.06 |
| 10% | 0.99 | 1.19 / 1.20 / 1.24 (0.9920) | 1.09 / 1.12 / 1.14 (0.9920) | 1.07 |
| 10% | exact | 5.71 / 5.84 / 5.88 | 5.01 / 5.03 / 5.26 | 1.16 |
| 25% | 0.9 | 0.95 / 1.04 / 1.05 (0.9443) | 0.90 / 0.99 / 1.03 (0.9440) | 1.05 |
| 25% | 0.95 | 0.99 / 1.07 / 1.07 (0.9740) | 1.03 / 1.05 / 1.12 (0.9740) | 1.02 |
| 25% | 0.99 | 1.21 / 1.26 / 1.29 (0.9910) | 1.13 / 1.14 / 1.18 (0.9910) | 1.11 |
| 25% | exact | 5.78 / 6.06 / 6.12 | 4.68 / 4.69 / 5.08 | 1.29 |

- Approximate searches under a mask find the same recall as after a whole fold, and cost 1% to 11%
  more time. The ranges of the two sides overlap at 0.9 and 0.95.
- Exact searches cost 16% more with 10% of the rows cleared, and 29% more with 25%. An exact
  search reads every row of the cache file, and the cleared rows are still in it: 300,000 rows
  against 270,000 or 225,000. The ratio of rows is 1.11 and 1.33; the time ratio is close to it.
- With room on the disk, a vacuum writes a whole cache once a quarter of the rows are cleared
  (P105), so 25% is near the most that a mask clears in normal use. With no room, masks go on up
  to 126 in a row, and nothing else bounds the share.
- The "a" side also holds one unfolded row, which each search reads from the index pages. That
  adds a little to its time; we did not separate it.

Limits. 300,000 rows; one client; one machine. Searches under a filter were not timed under a
mask.

### 2. proven under 1 in 100 above 4,096 lists (P106 continued)

P106 left two rows "not run": proven under the filter 1 in 100 above 0.9946, and its exact search
there. Scratch script `qrunK2.sh` ran them on the same table, index and library as P106 (pg-fold,
vectors in TOAST, bdf461ec): 500 queries, one client for latency (three timed passes, the middle
one logged), then 8 clients for queries a second and the server's CPU a query. Two passes.
Qdrant's collection from P106 was gone, so this did not run in turn with Qdrant. Its figures below
are P106's, from the night before on the same machine.

| setting (1 in 100) | recall | server CPU a query (8 clients) | one client, median | q/s (8 clients) |
|---|---|---|---|---|
| 4,096 lists | 0.9946 | 0.975 to 0.980 ms | 1.18 to 1.27 ms | 3,375 to 3,407 |
| 6,144 lists | 1.0000 | 1.232 to 1.235 ms | 1.43 to 1.44 ms | 2,678 to 2,841 |
| 8,192 lists | 1.0000 | 1.198 to 1.205 ms | 1.43 to 1.48 ms | 2,847 to 2,928 |
| exact (`proven.probes = 0`) | 1.0000 | 1.400 to 1.417 ms | 1.68 to 1.75 ms | 2,435 to 2,444 |
| `proven.recall = 0.99` | 0.9946 | 1.020 to 1.028 ms | 1.23 to 1.25 ms | 3,217 to 3,254 |
| Qdrant m 32, ef 128 (P106) | 0.9978 | 1.43 to 1.50 ms | 2.39 to 2.50 ms | 1,709 to 1,870 |
| Qdrant exact (P106) | 0.9998 | — | 3.93 to 4.10 ms | — |

- **P106's loss is closed.** Under 1 in 100, proven finds all of the true 10 (1.0000) at 1.20 to
  1.24 ms of server CPU, against Qdrant's 0.9978 at 1.43 to 1.50 ms: 14% to 20% less CPU, at
  higher recall.
- proven's exact search under the filter costs 1.40 to 1.42 ms of CPU, about what Qdrant's ef 128
  costs at 0.9978. One client waits 1.68 to 1.75 ms, against 3.93 to 4.10 ms for Qdrant's exact
  search (0.9998).
- At 4,096 lists the CPU was 0.975 to 0.980 ms, against 1.00 to 1.04 in P106: runs of one setting
  differ by a few per cent on this machine.

Limits. Not in turn with Qdrant. The clients share the server's 4 cores, and Qdrant's Python
client costs more CPU than psycopg (P106); the server CPU figures do not include the clients.

## P110. Round 16: `proven_calibrate` at 2M and 4M rows (2026-12-14)

P104 found that `proven.recall` undershoots its target more as the rows grow, because the build
measures its table of recall against lists with its own rows as queries: at 4M the target 0.85
found 0.793 and 0.99 found 0.9885. The documented remedy is `proven_calibrate` on a sample of real
queries. This round runs it. `scale10m.py` with `CALIBRATE=500` (pg-sb, pg10m, library bdf461ec)
built the same partial indexes as P104, ran `proven_calibrate` on queries 200 to 699 of Cohere
10M's query set, and timed queries 0 to 199 as P104 did (one client, three timed passes, the middle
one logged). The calibration took 76 s at 2M and 130 s at 4M.

The build is deterministic: at each list count P104's build (8e9affdf) and this one found the same
recall on the timed queries. So the lists below for P104 are found from the equal recall, and the
lists for the calibrated rows from the stored table (the first count whose stored share reaches the
target).

**2M rows.** Stored table (the mean share less the margin): 128 lists 0.8361, 256 0.9064, 512 0.9523,
1,024 0.9797, 2,048 0.9923, 4,096 0.9973.

| target | build's table (P104): found, ms | calibrated: lists, found, ms |
|---|---|---|
| 0.85 | 0.8015, 2.21 | 256, 0.8840, 2.18 |
| 0.9 | 0.8840, 2.22 | 256, 0.8840, 2.24 |
| 0.95 | 0.9405, 2.97 | 512, 0.9405, 2.75 |
| 0.97 | 0.9770, 3.86 | 1,024, 0.9770, 3.61 |
| 0.98 | 0.9770, 4.09 | 2,048, 0.9940, 5.52 |
| 0.99 | 0.9770, 4.31 | 2,048, 0.9940, 5.49 |
| 0.995 | 0.9940, 5.30 | 4,096, 0.9990, 7.12 |

**4M rows.** Stored table: 128 lists 0.8289, 256 0.8893, 512 0.9394, 1,024 0.9668, 2,048 0.9873,
4,096 0.9942, 8,192 0.9985.

| target | build's table (P104): found, ms | calibrated: lists, found, ms |
|---|---|---|
| 0.85 | 0.7930, 1.94 | 256, 0.8630, 2.27 |
| 0.9 | 0.8630, 2.34 | 512, 0.9215, 2.81 |
| 0.95 | 0.9215, 3.01 | 1,024, 0.9675, 3.81 |
| 0.97 | 0.9675, 3.81 | 2,048, 0.9885, 5.38 |
| 0.98 | 0.9675, 3.87 | 2,048, 0.9885, 5.44 |
| 0.99 | 0.9885, 5.45 | 4,096, 0.9960, 7.26 |
| 0.995 | 0.9885, 5.32 | 8,192, 0.9990, 10.40 |

What this shows:

- **At 4M every target holds.** Calibrated, each target from 0.85 to 0.995 found at least its
  value (0.863 to 0.999). With the build's table, every target missed.
- **At 2M two targets still miss.** 0.85 and 0.97 to 0.995 hold; 0.9 found 0.884 and 0.95 found
  0.9405. Calibration fixed the misses at 0.85, 0.98, 0.99 and 0.995 (0.802, 0.977, 0.977 and
  0.994 before), and not those at 0.9 and 0.95.
- **The gap is at few lists.** At 256 and 512 lists the timed queries found 0.012 to 0.026 less
  than the stored share, at both sizes (2M: 0.884 against 0.906, 0.9405 against 0.952; 4M: 0.863
  against 0.889, 0.9215 against 0.939). From 1,024 lists the two agree within 0.003. The stored
  share is a lower bound at about 97.5% confidence for the mean over queries like the sample's;
  the 200 timed queries are a sample too, with a standard error near 0.01 at these counts. A gap
  of 0.02 to 0.03 below the bound at two sizes is more than that error explains if the two
  samples come from one population.
- **Do the samples differ?** On the 10M truth (`gt.f64`), the timed queries lie slightly farther
  from their nearest rows than the calibration queries: mean distance to the nearest 0.206
  against 0.196, local intrinsic dimension (100 nearest) 15.4 against 14.7. A permutation test
  over the first 700 queries gives p = 0.10 and 0.23: suggestive, not proof. `lab/vec/calgap.py`
  (written, queued) settles it on one build: it measures the timed queries at fixed lists, and
  runs `proven_calibrate` on queries 0-199, 200-699 and 700-999. If the calibration's mean on
  queries 0-199 equals their recall at each count, the measure is right and the samples differ.
  (Answered: P112. The samples differ.)
- **The cost of holding a target.** The table doubles the lists at each step, so a target just
  above a step pays for the next one. At 4M, 0.99 now costs 7.26 ms and finds 0.996 (5.45 ms for
  0.9885 before); 0.995 costs 10.4 ms for 0.999 (5.32 ms for 0.9885). At 2M, 0.99 costs 5.49 ms
  for 0.994 (4.31 ms for 0.977). For comparison, HNSW at 1M took 22.0 ms for 0.990 on these
  queries (P104). Finer steps (for example 1.5 times the lists) would let a target stop nearer
  its value; not done.

Limits. One machine, one client, 200 timed queries and one sample of 500. The build's table is
still optimistic past 1M rows on this data: a user who has no sample of real queries gets P104's
misses. HNSW was not measured past 1M (P104).

## P111. Round 16: four hours of writes on the mask build, with a hot standby (2026-12-14)

The objection (P107, item 3): "The build you would ship has never run for long. The one-hour soak
predates the read checks, the current cache layout and masks."

`lab/vec/soak.py` ran for four hours on pg-sb (Postgres 18.7) with pg_proven library bdf461ec, the
mask build (P105). Settings: `SOAK_S=14400 CHECK_S=120 RATE=150`, `wal_keep_size` and
`max_wal_size` 1 GB, `shared_buffers` 1 GB. The other settings are the one-hour soak's (REPORT,
"An hour of writes with a hot standby"):

- A primary and a streaming standby on this machine, with `hot_standby_feedback` on, pg_proven
  preloaded with `proven.preload`, `proven.replaced_cache_keep = 0`, and autovacuum on with a 10 s
  naptime.
- The table `s (id int, embedding halfvec(768))` with a proven index (`halfvec_cosine_ops`). It
  started with 200,000 rows of Cohere 1M.
- Two writers. Each transaction inserts 50 new rows, deletes 50 at random and gives 25 a new
  vector, with pauses that hold the total near 150 rows a second. New vectors come from the rows
  of Cohere 1M past 200,000, each used once. When all 800,000 were used, about 2.5 hours in, the
  writers used the same rows again with noise added (standard deviation 0.004 a coordinate), so
  that no two rows are alike. The run used 1,302,600 new vectors.
- One reader on each node, at `proven.recall` 0.95, with no pause.
- Every 2 minutes, on each node in one REPEATABLE READ snapshot: 10 queries by the index searching
  every list, compared with a sequential scan, then the same 10 at 0.95, scored against the exact
  10. At the end, the same on 100 other queries.

| | primary | standby |
|---|---|---|
| checks | 116 | 116 |
| queries where the exact index scan differed from the sequential scan | 0 of 1,160 | 0 of 1,160 |
| final 100 queries: differed | 0 | 0 |
| index in the plan | at every check | at every check |
| reader queries | 10.1 million | 8.6 million |
| recall at 0.95, mean of the checks (lowest check) | 0.954 (0.84) | 0.954 (0.84) |
| checks below 0.95 | 37 of 116 | 38 of 116 |
| recall at 0.95, final 100 queries | 0.966 | 0.966 |
| largest backend memory, peak (at the end) | 144 MB (66) | 72 MB (43) |
| cache files | 1 at every check | 1 at every check |

The rows went from 200,185 to 631,798, with 2,171,000 rows changed (154 a second, median), and the
table from 329 MB to 1,084 MB. The standby's replay lag was 0 MB at every check. There were no
server errors, panics or client errors. Neither server log holds an ERROR, a WARNING or a PANIC.
The only FATAL line is the standby's WAL receiver at the shutdown. Autovacuum ran 12 times. A mask
was in place at 3 of the checks, and a later fold replaced each one with a whole cache. No invalid
index was left at the end.

The worker rebuilt the index twice, with no step by hand:

- 04:24:43 (about 3,750 s in). The index held 495,315 rows, 2.5 times the 200,000 that its lists
  were made from (vacuum had removed 218,754 of them). REINDEX CONCURRENTLY took 26.0 s.
- 06:45:29 (about 12,200 s in). The index held 894,213 rows, 3.2 times the 275,652 (vacuum had
  removed 342,239). REINDEX CONCURRENTLY took 72.5 s.

Neither node gave a wrong answer before, during or after a rebuild. The standby replayed both.

Latency by hour. Each cell gives the median, over the hour's checks, of each check's median and
p99, then the highest p99 of the hour, in ms. Hour 4 is one check.

| hour | primary: median, p99, highest p99 | standby: median, p99, highest p99 | recall (both) |
|---|---|---|---|
| 0 | 1.10, 3.85, 5.01 | 1.31, 4.72, 6.03 | 0.957 |
| 1 | 1.17, 3.89, 5.27 | 1.33, 4.67, 6.61 | 0.938 |
| 2 | 1.20, 3.68, 5.41 | 1.37, 4.58, 6.89 | 0.958 |
| 3 | 1.46, 5.64, 7.89 | 1.73, 6.47, 8.87 | 0.963 |
| 4 | 1.50, 4.11, 4.11 | 1.55, 4.81, 4.81 | 1.000 |

What this shows:

- **No wrong answers in four hours.** On each node, 1,160 exact comparisons at the checks and 100
  at the end gave 0 differences. This includes two automatic rebuilds, 12 autovacuums, masks, and
  folds that replaced the masks.
- **Recall held on average, with a wide spread between checks.** The mean over 1,160 queries a node
  was 0.954 for the target 0.95, and the final 100 queries found 0.966. A check has only 10
  queries, so one check moves by several points: 37 and 38 of the 116 checks were below 0.95, the
  lowest 0.84. Hour 1 averaged 0.938. The low checks are scattered through the run and do not
  cluster at the rebuilds.
- **Loss: the time rose as the table grew.** The primary's median went from about 1.1 ms in the
  first hour to 1.5 ms in the last, as the live rows grew 3.2 times. Its highest p99 was 7.89 ms
  (the standby's 8.87 ms) near the end of hour 3, before the 12th autovacuum. One reader with no
  pause did 111,601 queries in the first 2-minute check and 77,155 in the last on the primary
  (31% fewer). On the standby it did 105,116 and 71,687 (32% fewer).
- **The time rose between autovacuums and fell after most of them, most on the standby.** In the
  check where an autovacuum ran, the standby's median fell by 0.32 to 0.57 ms after 9 of the 12
  (for example from 1.50 to 1.03 ms), and by 0.05 ms or less after the other 3. The primary's
  median fell by 0.07 to 0.18 ms after 8 of the 12, and did not fall after the other 4.
  One explanation is the dead rows that searches pass over until a vacuum removes them. At the
  default `autovacuum_vacuum_scale_factor` (0.2), dead rows can grow to a fifth of the table before
  autovacuum starts. We did not test a lower scale factor. We did not run HNSW or VectorChord in
  the same soak, so we cannot say how much of the rise is particular to proven.
- **Against the one-hour soak** (pg_proven 56e6926): the same result for correctness, on the build
  we would ship. This run is four times as long, at half the write rate (154 rows a second against
  310), with two rebuilds and masks. The one-hour soak's median rose from 0.63 to 1.10 ms as its
  table grew 1.9 times.

Limits. One machine. The primary, the standby, the writers and the readers share 4 cores, and
there is no network between the nodes. One reader a node. 10-query checks. Four hours, not days.
No soak of HNSW or VectorChord to compare. The noise phase of the last 1.5 hours makes new vectors
that lie near earlier ones. Logs: `research/vec/results/log.tsv` (rows `soak`, build `pg-sb`, from
2026-12-14T03:24).

## P112. Round 16: why calibrated targets missed at 2M rows (P110 continued) (2026-12-14)

P110 left one question. At 256 and 512 lists, the 200 timed queries (queries 0 to 199 of Cohere
10M's query set) found 0.012 to 0.026 less than the lower bound that `proven_calibrate` stored from
500 other queries (200 to 699). Either the samples differ, or `proven_calibrate` measures something
other than what the searches find. `lab/vec/calgap.py` (pg-sb, pg10m, library bdf461ec) built the
same partial index at 2M rows (381.5 s; the build is deterministic, so it is P110's index). On that
one build it searched the timed queries at fixed list counts and counted the true 10 found, and it
ran `proven_calibrate` on three disjoint samples. Nothing was timed.

Recall of the true 10, mean over each sample, at each list count (the stored lower bound in
brackets):

| lists | timed queries 0-199, searched | `proven_calibrate` on 0-199 | on 200-699 (P110's sample) | on 700-999 |
|---|---|---|---|---|
| 64 | 0.7190 | 0.7190 (0.6825) | 0.7770 (0.7549) | 0.7517 (0.7204) |
| 128 | 0.8015 | 0.8015 (0.7694) | 0.8546 (0.8361) | 0.8373 (0.8119) |
| 256 | 0.8840 | 0.8840 (0.8593) | 0.9198 (0.9064) | 0.9053 (0.8860) |
| 512 | 0.9405 | 0.9405 (0.9229) | 0.9614 (0.9523) | 0.9477 (0.9333) |
| 1,024 | 0.9770 | 0.9770 (0.9669) | 0.9848 (0.9797) | 0.9757 (0.9666) |
| 2,048 | 0.9940 | 0.9940 (0.9890) | 0.9950 (0.9923) | 0.9933 (0.9895) |
| 4,096 | 0.9990 | 0.9990 (0.9963) | 0.9988 (0.9973) | 0.9990 (0.9970) |
| 8,192 | 1.0000 | 1.0000 (0.9980) | 0.9996 (0.9985) | 1.0000 (0.9987) |

What this shows:

- **The measure is right.** On the timed queries, `proven_calibrate`'s mean equals the recall the
  searches found at every list count, to four decimals. It measures what a search finds.
- **The samples differ.** Queries 0 to 199 are harder at few lists than both other samples. At 256
  lists they found 0.0358 less than queries 200 to 699, and at 512 lists 0.0209 less. With the
  per-query spread of the timed queries (standard deviation 0.160 at 256 lists, 0.109 at 512), that
  is 2.7 and 2.3 standard errors of the difference. Against queries 700 to 999 the gap is 0.0213
  and 0.0072 (1.5 and 0.6 standard errors). From 1,024 lists all three samples agree within 0.01.
- **What the stored bound promises.** The bound is a lower bound, at about 97.5% confidence, for
  the mean over queries like the calibration sample. It does not bound the mean of another fixed
  set of queries. At 256 lists a set of 200 queries varies by about 0.02 (two standard errors)
  around the population mean by chance alone, and these 200 lie further below it than that. The
  P110 misses at 2M (0.9 found 0.884, 0.95 found 0.9405) come from a calibration sample easier
  than the timed one. P110 found, from the distances, the same direction: the timed queries lie
  slightly farther from their nearest rows.
- **The sample decides the outcome near a step.** Calibrated on queries 700 to 999, the stored
  bounds (0.8860 at 256 lists, 0.9333 at 512, 0.9666 at 1,024) would have chosen 512 lists for 0.9
  and 1,024 for 0.95. The timed queries would have found 0.9405 and 0.9770, and both targets would
  have held. Calibrated on the timed queries themselves, the choice is the same.

No code changes. Advice for users, now in REPORT: calibrate on a sample that looks like the
queries the index will serve, and expect a small set of queries to vary by about 0.02 around the
target at few lists. Limits: one build at 2M rows, three samples from one query set.

## P113. Round 16: why Weaviate's ACORN missed under a 1% filter (P107 item 8) (2026-12-14)

The objection: "Your harness has set competitors up wrong before." In P103 Weaviate 1.41.3's ACORN
found 0.47 to 0.75 of the true 10 under a filter that keeps 1 row in 100, and we did not find why.
If our filter, our truth or our collection were wrong, that gap would be ours, not Weaviate's.

`weaviatebench.py acorn` (`weavacorn.sh`, in a loopback-only namespace) loaded Cohere 1M again with
Weaviate's defaults (HNSW, maxConnections 32, efConstruction 128, no compression; load 814 s), then
ran 200 queries per setting under the same filters as P103: 1 in 100 (10,000 objects pass) and
1 in 10 (100,000 pass). The truth is the exact 10 nearest of the rows that pass, from our own
scan. Settings, in this order: Weaviate's own flat search over every object that passes (the
cutoff set to twice their number), then ACORN, sweeping and PathSeer at ef 32, 64, 512 and 2,048
(their order turned at each ef), then ACORN at ef 20,000. Graph settings use cutoff 1,000, as in
P103. One run, one client; median and p95 by the client's clock.

**1 in 100:**

| setting | recall | queries with all 10 | queries with 5 or fewer | median ms | p95 ms |
|---|---|---|---|---|---|
| flat (Weaviate's exact search) | 1.0000 | 1.000 | 0.000 | 11.2 | 13.7 |
| ACORN ef 32 / 64 / 512 / 2,048 | 0.4645 / 0.5570 / 0.7505 / 0.7945 | 0.005 to 0.135 | 0.675 to 0.085 | 6.5 / 9.5 / 39.1 / 96.9 | 8.6 to 116 |
| ACORN ef 20,000 | 0.8055 | 0.155 | 0.070 | 156 | 179 |
| sweeping ef 32 / 64 / 512 / 2,048 | 0.9915 / 0.9985 / 1.0000 / 1.0000 | 0.930 to 1.000 | 0.000 | 56.2 / 98.8 / 486 / 1,200 | 79 to 1,346 |
| PathSeer ef 32 / 64 / 512 / 2,048 | 0.8655 / 0.9490 / 0.9995 / 1.0000 | 0.335 to 1.000 | 0.045 to 0.000 | 9.6 / 16.7 / 123 / 556 | 13 to 643 |

**1 in 10:**

| setting | recall | queries with all 10 | median ms |
|---|---|---|---|
| flat (Weaviate's exact search) | 1.0000 | 1.000 | 76.2 |
| ACORN ef 32 / 64 / 512 / 2,048 / 20,000 | 0.8410 / 0.8920 / 0.9605 / 0.9735 / 0.9800 | 0.295 to 0.825 | 6.3 / 8.5 / 33.9 / 82.9 / 359 |
| sweeping ef 32 / 64 / 512 / 2,048 | 0.9765 / 0.9880 / 0.9990 / 1.0000 | 0.825 to 1.000 | 10.9 / 15.4 / 85.1 / 255 |
| PathSeer ef 32 / 64 / 512 / 2,048 | 0.8850 / 0.9495 / 0.9980 / 0.9995 | 0.565 to 0.995 | 3.9 / 6.1 / 31.5 / 122 |

What this shows:

- **Our filter and truth are right.** Weaviate's own exact search under the same filter returned
  exactly our 10 on every one of the 200 queries, at both filters. Every setting returned 10 rows
  for every query. So the filter that Weaviate applies is the one our truth assumes.
- **ACORN cannot reach about a fifth of the true neighbours under 1 in 100.** At ef 20,000 the
  result heap never fills (only 10,000 objects pass), so the search walks every allowed object it
  can reach from where it starts. It still found 0.8055, and 7% of the queries found 5 or fewer.
  More ef does not close that gap; it is a limit of the walk under this filter on this graph, not
  a setting we left too low.
- **The result repeats P103.** ACORN at ef 32 and 512 found 0.4645 and 0.7505 (P103: 0.4694 and
  0.7482); PathSeer at ef 64 and 512 found 0.9490 and 0.9995 (P103: 0.9416 and 0.9988).
- **The other two strategies reach 0.99, slowly.** Under 1 in 100, sweeping took 56 ms for 0.9915
  and PathSeer 123 ms for 0.9995. In P103, proven found 0.9946 in 1.47 ms and its exact answer in
  1.77 ms under the same filter (in turn with Weaviate that day; not rerun here).
- **A weaker filter helps ACORN.** Under 1 in 10, ACORN found 0.96 at ef 512 (33.9 ms) and 0.98
  at ef 20,000; PathSeer found 0.9980 at ef 512 in 31.5 ms.

The P103 comparison stands as written: with its defaults Weaviate searches a 1% filter by brute
force and is exact (10.5 ms there, 11.2 ms here), and its graph strategies trade recall or time.
The weaviatebench `--quant none` fault fixed in 9993713 changed no row: Weaviate 1.41.3 compresses
nothing by default, and the collection's config again showed no compression. Limits: one load,
one client, 200 queries, Weaviate's default graph settings; maxConnections or efConstruction above
its defaults may connect the allowed objects better, and we did not try them.

## P114. Round 16: packet loss, a silent partition, and a standby 227 folds behind (2026-12-14)

REPORT's "Several machines" section listed what its tests left out: packet loss, links that drop
packets without a reset, 20 ms links for failover and partition, and a standby more than 128 folds
behind. multinode.py's proxy (P47) adds delay and cuts a link by closing its connections, so each
end hears of the cut at once. `lab/vec/netfault.py` runs multinode's tests inside `loonly.sh` (a
network namespace with only loopback; Postgres still on 127.0.0.1) and adds nft rules at the input
hook on the proxies' ports, so that the sending side never learns of a drop. It refuses to run
where any device other than loopback exists. Cohere 100k, pg_proven library bdf461ec (the mask
build) on pg-sb, fsync on, `proven.preload` on, one run.

**1% packet loss in each direction on every proxied link** (clients, replication, pg_basebackup
and pg_rewind): 5,064 of 501,322 packets dropped (1.01%). Rows `test=lossy_*`.

| test | links | result |
|---|---|---|
| synchronous standby (remote_apply), each write read back on the standby through the index | 2 ms one way | 1,586 writes, 0 read-back failures; 317 exactness checks during, 0 mismatched; 100 after, 0; same rows |
| the same | 20 ms one way | 409 writes, 0 failures; 291 checks, 0 mismatched; same rows. Write median 86.6 ms, read p95 256 ms |
| failover A to B under two writers, then A rewound (cache files copied by pg_rewind) | 20 ms | 0 of the acknowledged writes lost (1,128 transactions; 2 unsure, neither committed); rows as expected; 100 checks, 0 mismatched; rewind 2.9 s; same rows after more writes |
| failover B to A, `cache_in_backups = off` | 20 ms | 0 lost (1,181 transactions); rows as expected; 0 mismatched; the rewound node made its cache from the table (2) and answered exactly |
| partition: standby cut (reset) for 81 s while the primary folded and ran REINDEX CONCURRENTLY; then a cascading standby cut for 20 s | 20 ms | 531 checks on the standby during, 0 mismatched; after: 0 of 100 on each standby; same rows; 0 acknowledged writes lost (921 transactions) |

**A silent partition** (`blackhole`; 2 ms links, no loss): the asynchronous standby's replication
link dropped every packet in both directions for 75 s, with no reset, while a writer on the primary
folded about 3 times a second. The primary went from fold 37 to fold 264: 227 folds, past the 128 in
the metapage's history, so the standby's cache (fold 37) could not be folded forward from the
history alone. TCP backed off and sent only 29 packets into the drop. The standby's WAL receiver
ended at wal_receiver_timeout (1 min); at the heal no receiver was running. Its log has one network
line, and no ERROR or WARNING besides it.

- During the cut: 540 exactness checks on the standby, 0 mismatched (8 planned no index scan and
  were not counted).
- After the heal: the standby replayed to the primary's position in 4.3 s, held the same 100,588
  rows, and gave 0 mismatched answers of 100. It made its cache from the table once and folded it
  forward 66 times as the rest of the WAL came in (the last 20, the ones the run printed, took 0.2 to
  0.6 s each, without reading the table; the run removed the log, so the first ones' times are lost).
- The primary held every acknowledged write: 1,560 transactions, 0 lost, rows as expected.

What this adds: the multi-machine results of P47 and P79 hold with 1% of the packets lost and with
20 ms links for failover and partition, and a standby that misses more than 128 folds behind a silent
partition answers exactly throughout and after. Limits: one run of each; 100k rows; loopback with a
userspace proxy, not real machines; loss is random and independent per packet (no bursts); nft
policing for bandwidth limits, a cache directory outside PGDATA, shards over 20 ms links and 10M rows
across machines were not tested.

## P115. Round 17: a red team's review, four corrections, and a build without the spool (design) (2026-12-14)

A sub-agent read REPORT, README and the code as a buyer's engineer would, and ranked what is left.
Two objections outrank the rest, and no test settles them: managed services cannot install the
extension (REPORT, "It runs only on the newest Postgres" and "managed" rows), and maturity (the
history starts on 2026-12-02, the builds are on draft branches, and every review was in-house).
The ranked objections, and what this round did with each:

| # | objection | done |
|---|---|---|
| 1 | The automatic REINDEX checks room for 1.25 caches, not for the build's temporary file of every row (15.4 GB at 10M halfvec rows), so it can fill the disk | Fixed in pg_proven (the worker counts the file, on its own file system or the cache's, and `temp_file_limit`); tested by `lab/vec/roomtest.py` (P117: the old library started REINDEXes that failed, the new one waited for room) |
| 2 | After a failover, restore or automatic REINDEX at defaults, queries run as full scans for minutes | Test script being written (`gaptest.py`) |
| 3 | The build one would ship never ran at 10M with default lists | Not testable here: see below |
| 4 | Recall is a mean; nothing shows which queries find 5 of 10 | `lab/vec/recalldist.py` queued (per-query spread); a per-scan certificate needs the kernel to return a bound for the lists it did not read, which it does not |
| 5 | Zero-match JSONB filters take 1.8 to 1.9 s; Postgres picks proven over GIN at 1% | Not changed: see below |
| 6 | Hundreds of partitions under writes: folds, workers, DSM slots | Test script being written (`partwrites.py`) |
| 7 | Fold write volume at 2M rows | Not run: it needs 1.8M rows of the kept 10M table rewritten, or a 2M copy (about 5 GB with its WAL) on a disk with 7.9 GB free |
| 8 | faiss IVF with refine and ScaNN at kernel level | Test script being written (`ivfbench.py`) |

**Corrections.** REPORT's x86 row said exact search reads at "this machine's memory bandwidth
for one thread"; P102 measured about 10 GB/s for one thread, so it now says 70% of that, as the
section text already did. The "created empty" row said a rebuild holds two caches; it also holds
the temporary file. The Postgres 17 row called 56e6926 "the current build"; it is from
2026-12-09, and no later build was compiled on 17. The assertions row did not say which builds ran
with assertions on: only P70's and 0c826cf. pg_proven's README recall paragraph quoted 10M figures
from an older build as evidence that the margin holds; it now gives P104's misses at 1M to 4M and
P110 and P112's account of them.

**Objection 3: a build without the spool** (a sub-agent's reading of am.rs, rebuild.rs and kernel
4f63c61; nothing run). A build scans the table once into the spool, then reads the spool 7 times
in full (three passes of checks before the kernel runs, the mean, the leading coordinates, the
encoding, and the true neighbours for the recall table), plus about 100,000 strided rows and up to
about 400,000 random rows (the recall ladder scores every row each search returns). The kernel
reads rows from its own threads, and only the backend's thread may read the heap, so a build from
the table needs a feeder: the kernel posts row requests and the backend reads them by TID, as the
rebuild worker already does (`rebuild::read_chunk`: a read stream, `heap_hot_search_buffer`, and
the row's vector hash to pick the right member of a HOT chain). Rows that were recently dead at the
scan can be pruned between passes, so those few would still be spooled; expression and set indexes
would keep the spool. Its guess at 10M: 15.4 GB of disk saved, the reading time 380 to 730 s
down to 230 to 330 s; at 1M, where the spool sits in page cache, 8 to 15 s slower on a 60 s build.
Two smaller cuts help the spool path as well: take the checks from statistics gathered during the
scan (three passes fewer), and count a recall step as the truths among the rows returned rather
than rescoring each returned row (we checked this against `measure_recall`: every truth among
the rows returned outranks every other row there, so the count is the same apart from exact ties).
Not built: the gain we could measure here is 1 to 2 s at 1M, and a default build at 10M does not
fit this disk with or without the spool (7.1 GB of cache and 158 MB of pages, P35, against 7.9 GB
free).

**Objection 5.** An exact index cannot stop early when no row passes; it proves the answer is empty
by reading every candidate, and the table pass of the drain (P94) runs in the scan's one process.
Postgres's parallel plan took 0.39 to 0.51 s; HNSW returned no rows in about 0.2 s, and where 3
rows passed it returned none of them (P94). Pricing proven's scan by the share its post-filter keeps
would change the planner's choice in the cases that P94 tuned (generic plans, B-tree plans), so it is left for a round
with time to rerun those. The README's advice stands: give the column to the index as a filter
column, or turn the index scan off for such a query.

## P116. Round 17: power cuts, 40 of them, under writes, folds and REINDEX (P107 item 6) (2026-12-14)

The objection: proven's cache and mask files are outside the WAL, and every crash test kept the
OS page cache, so none showed what a power cut does. `lab/vec/cutfs.py` is a FUSE file system that
holds each written page in memory until its file is synced; at a cut it drops every held page, or
keeps each with probability 0.5 (torn writes), and in strict mode it also undoes each create,
rename and unlink that no fsync of its directory made durable. `lab/vec/powercut.py` puts a
cluster's data directory on it (Postgres 18.7, pg_proven bdf461ec, data checksums, `fsync`,
`synchronous_commit` and `full_page_writes` on) with 20,000 rows of Cohere 1M as halfvec(768) and
a proven index. In each cycle two writers insert, delete and re-embed rows, a reader searches at
`proven.recall` 0.9, and a maintainer runs VACUUM (which writes masks), `proven_fold`, CHECKPOINT,
ANALYZE and REINDEX INDEX CONCURRENTLY. After 2 to 20 s the test kills every server process and
cuts, mounts the layer again with nothing held, starts the server, and checks the result.

| arm (kept pages, mode) | cycles | transactions | pages dropped | torn files | directory changes undone | cache pages dropped | recovered, exact, verified |
|---|---|---|---|---|---|---|---|
| none, lenient | 10 | 6,533 | 68,291 | 0 | 0 | 8,784 | 10 of 10 |
| half, lenient | 10 | 8,027 | 38,926 | 68 | 0 | 9,200 | 10 of 10 |
| none, strict | 10 | 5,832 | 99,401 | 0 | 89 | 7,578 | 10 of 10 |
| half, strict | 10 | 7,419 | 67,121 | 78 | 101 | 9,112 | 10 of 10 |
| control: `fsync = off` | 1 | 810 | 73,894 | 0 | 0 | 0 | did not recover |

Over the 40 cycles with `fsync` on: 27,811 transactions changed 1,390,550 rows, and 83,538
searches ran. The cuts dropped 273,739 pages: 238,941 of relation files, 34,674 of cache files (in
15 cycles) and 32 of WAL. The maintainer finished 55 VACUUMs, 47 folds, 26 checkpoints, 11
ANALYZEs and 4 REINDEXes; 23 cycles were cut while a REINDEX CONCURRENTLY ran.

- Every cycle recovered from the WAL in at most 5.8 s, with no ERROR or PANIC in the server log.
- No committed change was lost: 0 rows missing, 0 rows with the wrong source vector, 0 deleted
  rows back, 0 rows that were never committed. (A row whose COMMIT got no answer before the kill is
  not checked either way; 250 rows were in that state by the end.)
- 30 exact searches by the index (`proven.recall` = 1) gave the same 10 distances as a sequential
  scan in the same snapshot, in every cycle: 0 differences. The plan used the index in every cycle.
- `proven_verify` found the cache file sound and its exact answers right in every cycle.
- A cut REINDEX CONCURRENTLY left an invalid index in 23 cycles, as it does for any index type in
  Postgres; the test dropped it (`DROP INDEX CONCURRENTLY`), and the valid index stayed in use.
- The control turned `fsync` off: the cut lost 45,632 WAL pages and the server did not start
  (PANIC). This shows that the layer does drop what Postgres does not sync, so the 40 clean cycles
  are not a layer that keeps everything.

**What the test does not cover.** The layer treats an fsync as durable at once: it does not model
a disk that acknowledges a flush and then loses it (a volatile write cache without flushes). It
applies a truncation at once, so it never loses one. Its pages are 4 KB. The table is 20,000 rows,
so each cache file is small; no test cut a 1M-row index, whose rebuild writes for about a minute. The checks ran on one library, bdf461ec; the
build with the room check and the rebuild-slot fix (07fb115d) does not change how files are written
or synced.

## P117. Round 17: the automatic REINDEX counts its temporary file (P115 objection 1) (2026-12-14)

pg_proven 1ca1f71 (library 07fb115d) makes the rebuild worker check for room for everything a
REINDEX writes: the second cache, and the temporary file of every row that the build reads from
(2 bytes a dimension for `halfvec`, 4 for `vector`), on the file system that holds it
(`temp_tablespaces`, or the data directory), and under `temp_file_limit`. Before, it checked for
1.25 caches only. `lab/vec/roomtest.py` makes three cases in which the disk has room for the cache
but not for the temporary file. It loads 10,000 rows of random 768-d `halfvec`, builds the index,
and adds 35,000 more, so that the index outgrows its lists (cache 49 MB, temporary file 65 MB; the
old check asks for 61 MB, the new one for 131 MB). A side session inserts a row every 20 ms
throughout. Then the script gives the room back and waits for the worker's next try.

| case | library | first try | free space at least | after room came back |
|---|---|---|---|---|
| shared: data on a tmpfs with 90 MB free | bdf461ec (old) | REINDEX started, failed after 2.5 s: ENOSPC writing a cache file | 16 MB | rebuilt after 66 s |
| | 07fb115d (new) | refused: "the disk has 82 MB free, not the 133 MB a REINDEX would need" | 38 MB | rebuilt after 66 s |
| temp: `temp_tablespaces` on a 32 MB tmpfs | old | REINDEX started, failed: ENOSPC writing the temporary file | 6 MB | rebuilt after 66 s |
| | new | refused: "temp_tablespaces' disk has 32 MB free, not the 70 MB ..." | 32 MB | rebuilt after 66 s |
| limit: `temp_file_limit` 32 MB | old | REINDEX started, failed: over `temp_file_limit` | (5,965 MB of 6,123) | rebuilt after 68 s |
| | new | refused: "a REINDEX would write a 70 MB temporary file, over temp_file_limit (32 MB)" | (5,982 MB) | rebuilt after 66 s |

In every case the side session's 3,000 to 3,400 inserts succeeded, no process crashed, and no
PANIC was logged. The old library's failures here were clean: Postgres removed the temporary file
and the half-written cache, and the worker tried again a minute later. The danger is the margin:
the old library brought the shared disk down to 16 MB free, and the WAL shares that disk. At 10M
`halfvec` rows the temporary file is 15.4 GB, so a disk sized for 1.25 caches would fill. The new
library leaves the room alone and says why in the log. With it, free space on the shared disk still
fell to 38 MB of 90 before room came back; the test does not log what took it (the side inserts'
rows and WAL, and perhaps a fold, which writes a new cache beside the old).

The first run of this test (batch at 10:59) failed in the test itself: `proven_index_info` gives the
cache file's name only, the script read its size as 0, and the setup's own fold then hit a full disk.
The rerun finds the file under `pg_proven/<database>/`.

## P118. Round 17: server against server with compiled clients, and four shards queried at once (P107 objections 1 and 8) (2026-12-14)

**Server only** (`lab/vec/srvonly.sh`, library bdf461ec on pg-fold, Qdrant 1.20.3). The objection:
"take out your Python client and Qdrant ties you". Both servers ran on cores 0 to 2 (`taskset`),
and the clients on core 3: a C client with libpq and pgvector's binary form, and a Rust client with
Qdrant's gRPC crate. Each client reads the server's CPU from /proc when its clock starts and
stops. Qdrant's collection is P106's stronger graph (m 32, ef_construct 256, int8 quantization,
rescoring), in 2 segments (Qdrant's layout for throughput), loaded once. The order was Qdrant,
proven, proven, Qdrant; Qdrant's server stayed up, idle, during the proven blocks (it used 0 s of
CPU over them). proven ran at fixed `proven.probes`. 500 queries of Cohere 1M, k = 10; latency from
1 client, throughput from 8. Each cell gives the two runs.

| no filter | recall | p50 ms | p95 ms | queries a second | server CPU ms a query |
|---|---|---|---|---|---|
| proven, 512 lists | 0.986 | 1.19, 1.39 | 1.98, 2.28 | 2,421, 2,288 | 1.20, 1.28 |
| Qdrant, ef 64 | 0.981 | 3.36, 2.93 | 7.92, 4.19 | 1,554, 1,536 | 1.70, 1.69 |
| proven, 1,024 lists | 0.995 | 1.67, 1.71 | 2.79, 2.67 | 1,955, 1,933 | 1.48, 1.47 |
| Qdrant, ef 128 | 0.993 | 4.99, 4.80 | 12.14, 6.85 | 910, 892 | 3.00, 2.99 |
| proven, 2,048 lists | 0.998 | 2.14, 2.66 | 3.44, 4.43 | 1,429, 1,289 | 2.04, 2.24 |
| Qdrant, ef 512 | 0.997 | 12.16, 13.32 | 16.69, 17.82 | 362, 299 | 8.09, 9.82 |
| Qdrant, ef 16 (its fastest) | 0.845 | 1.63, 1.64 | 2.20, 2.55 | 3,146, 3,676 | 0.84, 0.71 |

| 1 row in 100 passes | recall | p50 ms | p95 ms | queries a second | server CPU ms a query |
|---|---|---|---|---|---|
| proven, 4,096 lists | 0.995 | 1.27, 1.67 | 1.90, 2.09 | 2,284, 2,262 | 1.27, 1.29 |
| Qdrant, ef 64 | 0.993 | 2.17, 2.29 | 3.29, 3.15 | 2,197, 1,895 | 1.18, 1.38 |
| proven, 6,144 lists | 1.000 | 1.86, 1.69 | 2.49, 2.38 | 1,810, 2,023 | 1.59, 1.45 |
| Qdrant, ef 128 | 0.997 | 2.96, 3.25 | 3.82, 4.27 | 1,526, 1,409 | 1.73, 1.87 |

Without the Python client, proven still leads at every recall above 0.98 with no filter: 1.5 to 4.8
times the queries a second and 1.3 to 4.8 times less server CPU a query. Under 1 in 100 near 0.995
the two are even on server CPU (1.18 to 1.38 against 1.27 to 1.29 ms), and proven's lead is in
latency (p50 1.27 to 1.67 against 2.17 to 2.29 ms) and 3% to 21% in queries a second. Qdrant's
fastest setting gives more queries a second than any proven setting run here, at recall 0.845.

Qdrant again in its own segment count (5 segments, its layout for low latency): with no filter it
was slower at every recall (0.986 at 3.48 ms and 624 queries a second); under 1 in 100 it found
0.9998 from ef 64 up at a p50 of 1.70 to 1.84 ms, 1,371 to 1,492 queries a second and 1.89 to 2.09 ms
of server CPU a query, against proven's 1.000 at 1.69 to 1.86 ms, 1,810 to 2,023 a second and 1.45 to
1.59 ms. This collection's load waited 70 minutes on a last small segment that Qdrant never indexed
(below its `indexing_threshold`) until we lowered the threshold by hand, so its `ready_s` is not a
load time; the searches ran after it was indexed. The C client spent 0.04 ms of CPU a query, the
Rust gRPC client 0.09 to 0.28 ms.

**Four shards queried at once inside Postgres** (`lab/vec/shards.py fdw`, pg-sb, library bdf461ec).
Cohere 1M split by id % 4 over four Postgres clusters on this machine, each with a proven index, and a
coordinator. 100 queries, exact search; every way gave the exact global top 10 (0 mismatches).

| way | p50 ms | p95 ms |
|---|---|---|
| plain query on a partitioned table of foreign tables | 185.4 | 263.9 |
| `nearest(q, k)`: postgres_fdw with the LIMIT sent to each shard, one shard after another | 46.3 | 68.6 |
| `nearest_seq(q, k)`: dblink, one shard after another (the control) | 39.5 | 60.3 |
| `nearest_par(q, k)`: dblink's asynchronous calls, the four shards at once | 10.2 | 16.3 |

dblink ships with Postgres (contrib), so a coordinator can ask its shards at once with no extension
beyond it: 3.9 times faster than the same calls one after another. The four shards share this
machine's 4 cores, so this shows the coordinator's side, not what four machines would give. The same
two postgres_fdw ways took 106.8 and 29.6 ms on 2026-12-03 on an older library; we did not find why
today's run is slower; the dblink pair ran in the same minute as the postgres_fdw pair, so their
comparison stands.

## P119. Round 17: the gap after a failover at defaults, and two fixes (P115 objection 2) (2026-12-14)

P115's second objection: after a failover, a restore or an automatic REINDEX at default settings,
queries run as full scans for minutes. `lab/vec/gaptest.py` measures it. A primary builds a proven
index on 250,000 Cohere rows (halfvec(768)), streams to a standby, and takes 250,000 more rows,
which start the automatic REINDEX (P59). Once the standby has replayed it, the test stops the
primary and promotes the standby (or, in `restore_nocache`, starts a base backup taken without
cache files). From the promote, 100 clients send 100 queries a second, open loop, each with
`statement_timeout = 500ms`, until 60 s after the first index scan (at most 300 s). The test logs
latency from the time a query was due, and "bad seconds": seconds with a timeout or a p99 over
50 ms. 4 cores, pg-sb (Postgres 18.7).

**Old library (bdf461ec).** The rebuild from the table took 9.7 s when the queries waited for it
(`wait30`), and 86 to 104 s when every query read the table itself:

| variant | first index scan (s) | rebuild (s) | answered / sent | timeouts | p50 before (ms) | p50 / p99 after (ms) | bad seconds |
|---|---|---|---|---|---|---|---|
| default | 104.5 | 104.4 | 6,013 / 16,452 | 10,439 | 516.9 | 20.9 / 230.7 | 111 |
| preload | 88.6 | 90.2 | 6,037 / 14,854 | 8,817 | 519.1 | 16.6 / 223.4 | 93 |
| wait30 | 1.3 | 9.7 | 5,067 / 6,126 | 1,059 | 501.7 | 22.4 / 979.3 | 18 |
| codes_in_pages | 1.3 | (none) | 0 / 6,126 | 6,126 | 502.8 | 502.6 / 505.2 | 62 |
| restore_nocache | 87.3 | 86.5 | 6,053 / 14,727 | 8,674 | 511.9 | 16.2 / 41.6 | 90 |

(In `wait30` and `codes_in_pages` the first "index scan" is a scan that started to wait.
`preload` started its rebuild 2.3 s before the promote, from the replayed REINDEX, and still took
90 s: the queries' table passes took the CPU after the promote.)

Two findings:

1. **The table passes starve the rebuild.** A sequential scan of 500,000 rows takes about 0.4 s
   of one core; 100 a second need 40 cores. The four cores went to the scans, which mostly timed
   out, and the worker got a fraction of one. P74 listed "a limit on the number of table passes at
   once" as not built.
2. **`codes_in_pages` never answered.** A format 4 index makes its cache from its pages, and the
   querying backend did that work itself, under the fold lock. Each query's 500 ms timeout ended
   the work, and the next query started it again: 0 of 6,126 queries answered in 61 s. Any
   `statement_timeout` shorter than the making (about a minute at 10M rows) would do the same,
   forever. This is a defect in the layout the README recommended for standbys that serve many
   queries.

**Fixes (pg_proven 04063af, then c39e4ef after a review; library fb1eb542).**

1. `proven.rebuild_wait` now defaults to -1. At -1 the planner keeps the index while the worker
   runs, and a scan reads the table only if fewer than `proven.rebuild_passes` scans of that index
   (new, default 1) read it on the node; the others wait for the cache or a free pass. With no
   rebuild under way (none could start, or the last failed) a scan reads the table at once, as
   before. 0 and above keep their meaning.
2. A format 4 scan with no cache file asks the rebuild worker to make it and waits; a timeout ends
   the scan's wait, not the work.

A sub-agent reviewed 04063af and found faults; c39e4ef fixes them:

- A scan held its pass to its end, so a cursor left open after its FETCH, or a query that went on
  after its index scan, blocked every other scan of the index. Now a scan holds its pass only
  while it reads the table.
- A UNION ALL of two scans of one index waited for the pass its own backend held, until the
  rebuild ended. Passes of one lock group (a query's leader and its parallel workers) no longer
  count against each other.
- A scan waited for the worker on a latch, which the deadlock detector does not see. If the
  worker's lock queued behind the scan's own transaction (a LOCK TABLE in it, or an ALTER TABLE
  queued behind it), the scan waited until its statement_timeout. Now a scan stops waiting once
  the worker has waited for a lock for 1 s: it reads the table, or makes the format 4 cache
  itself.
- A slot left in STARTING by a worker that never ran was not reclaimed while scans waited; a
  format 4 cache the worker could not publish (a rebuild during a standby's replay of a fold)
  made each query start the worker again. Both are fixed.

once.py on fb1eb542: Q1, Q1b, Q1c, Q1d, Q1e and Q2, 14 checks, all pass. Q1c checks one pass at a
time (a test hook holds a scan in its read), a cursor left open that holds none, a third scan
that ends at its statement_timeout, a pass given back when its backend is terminated, and a
failed rebuild. Q1d: a 100 ms timeout against a cache that takes 0.2 s: one timeout, then
answers. Q1e: a UNION ALL of two scans of one index answers in 0.21 s while the rebuild is held;
a format 4 scan behind a queued ALTER TABLE answers in 1.83 s, and one inside `LOCK TABLE ...
ACCESS EXCLUSIVE` in 1.30 s, each with a sequential scan's rows. On bc350bc0 (04063af) all three
Q1e checks fail: each query ran until its statement_timeout (20 s, 30 s, 30 s).

**New library (fb1eb542).** The same test, `lab/vec/gaptest.py` in pg-room-new (Postgres 18.7), one
run of each variant (`wait30` left out: -1 is now the default):

| variant | first index scan (s) | rebuild (s) | answered / sent | timeouts | p50 before (ms) | p50 / p99 after (ms) | bad seconds |
|---|---|---|---|---|---|---|---|
| default | 1.3 | 8.3 | 5,306 / 6,126 | 820 | 501.8 | 13.6 / 502.6 | 10 |
| preload | 1.3 | 8.3 | 5,469 / 6,126 | 657 | 501.4 | 14.9 / 502.3 | 9 |
| codes_in_pages | 1.3 | (none) | 6,036 / 6,128 | 92 | 501.1 | 14.0 / 33.7 | 2 |
| restore_nocache | 1.3 | 8.9 | 5,224 / 6,126 | 902 | 501.1 | 14.4 / 502.8 | 10 |

(The first "index scan" is now a scan that started to wait, in every variant. `preload` started
its rebuild 1.7 s before the promote, from the replayed REINDEX.)

- **The rebuild no longer starves.** It took 8.3 s at defaults, against 104.4 s on the old library
  and 9.7 s for the old `wait30`. One scan at a time read the table; the others waited and left
  the CPU to the worker. The bad seconds fell from 111 to 10 (default), from 93 to 9 (preload)
  and from 90 to 10 (restore_nocache, a rebuild of 8.9 s against 86.5 s).
- **The queries that waited still timed out.** Each had a 500 ms `statement_timeout` and the
  cache took 8.3 s, so the queries due in those seconds ended at their timeout: 694 at defaults
  after the first index scan. In 5-second bins at defaults: 4 of 499 answered in the first 5 s,
  175 of 500 in the next, then 500 of 500 in every bin, p99 26 to 34 ms. A client with a timeout
  longer than the rebuild gets the index's answer when the cache is there; one with a shorter
  timeout gets an error, where the old library gave it a slow exact answer or, under this load,
  the same error.
- **`codes_in_pages` answers.** 6,036 of 6,128 queries, against 0 of 6,126. The format 4 cache
  came from the worker 1.0 s after the promote (the last timeout), and the timed-out scans did
  not start the work again.

**What this does not fix.**

- **A wait as long as the rebuild.** Queries due while the cache is made wait for it, or end at
  their timeout. Here that was 8 to 9 s at 500,000 rows. At 10M rows the rebuild takes about 3
  minutes (REPORT; not measured with this library), so clients wait that long or fail. A standby
  that must answer at once still needs `codes_in_pages = true` (2 bad seconds here, at twice the
  disk).
- **One slow exact answer at a time.** With `proven.rebuild_passes` at 1, one scan reads the
  table (0.4 s of a core at 500,000 rows, 9 to 12 s at 10M by REPORT) and the rest wait. More passes answer
  more queries from the table and slow the rebuild.
- **A fault the logs showed.** In every variant with a rebuild, the server log's last lines were
  eight to sixteen rebuild workers started within 50 ms, each of which found the cache made and
  ended. A scan that waited at -1 called the rebuild's start again each time it looked; once the
  rebuild was done, that started a new worker instead of reading the new cache, and the scan went
  on waiting for a table pass or its timeout. Here every query had a 500 ms timeout, which ended
  each such wait; the workers were not counted. A client with no timeout waits for a table pass,
  one scan at a time, after the cache is there, and starts workers all the while. Fixed in pg_proven 07d0ad0 (a waiting scan looks for the
  cache first when the rebuild is done); once.py Q1f holds two scans behind a held table pass,
  ends the rebuild, and checks that both return the cache's rows within 5 s while the pass is
  still held and that no rebuild starts after. On fb1eb542 neither scan returned within 30 s, and
  13,918 rebuild workers started after the cache was made; on the fixed build both returned at
  once and none started.
- Measured at 500,000 rows only, one run each, 4 cores.

## P120. Round 17: how many queries find half their neighbours, at equal mean recall (P115 objection 4) (2026-12-14)

P115's fourth objection: recall is a mean. A mean of 0.95 can hide queries that find 5 of their
10 nearest rows or fewer, and a buyer's worst queries are the ones their users see. Two scripts
measure the spread of recall@10 over Cohere 1M's first 1,000 queries, against the dataset's true
top 10 (`gt.i32`). Nothing is timed.

- `lab/vec/recalldist.py` runs proven in Postgres (the benchmark cluster, table `cohere_1m`,
  index `cohere_1m_proven`, library bdf461ec) at its default and at `proven.recall` 0.85 to 0.995.
  At the default, exact search, every query found 10 of 10.
- `lab/vec/recallspread.py` builds the rivals with Faiss 1.16.1, in memory, because the
  benchmark cluster has no HNSW index on Cohere 1M: HNSW with M 16 and efConstruction 100
  (Qdrant's defaults; built in 269 s), HNSW with M 32 and efConstruction 200 (622 s), and plain
  IVF with 4,000 lists and no quantization (731 s). It runs HNSW at efSearch 10 to 640 and IVF at
  nprobe 4 to 256, and summarizes each run with the same function as recalldist.py.

Both log experiment `recalldist`. Each row gives the mean, the share of queries at 0.5 or below,
at 0.8 or below, and below 1, the 1st percentile, and the worst query. The settings below are the
pairs nearest in mean (Faiss settings are chosen from the sweep to match proven's means):

| Mean near | Engine, setting | Mean | ≤ 0.5 | ≤ 0.8 | < 1 | 1st pct | Worst |
|---|---|---|---|---|---|---|---|
| 0.90 | proven, `proven.recall` 0.85 | 0.9041 | 4.9% | 22.8% | 41.8% | 0.3 | 0.1 |
| | HNSW M16, ef 48 | 0.9027 | 7.9% | 17.9% | 31.8% | 0.0 | 0.0 |
| | IVF, nprobe 32 | 0.9092 | 4.9% | 21.5% | 39.6% | 0.3 | 0.2 |
| 0.94 | proven 0.9 | 0.9443 | 1.5% | 13.2% | 29.5% | 0.5 | 0.2 |
| | HNSW M16, ef 100 | 0.9401 | 3.9% | 12.1% | 23.5% | 0.3 | 0.0 |
| | HNSW M32, ef 32 | 0.9389 | 4.0% | 11.9% | 24.9% | 0.3 | 0.0 |
| | IVF, nprobe 48 | 0.9357 | 2.2% | 15.6% | 32.2% | 0.4 | 0.2 |
| 0.97 | proven 0.95 | 0.9703 | 0.1% | 6.9% | 18.9% | 0.7 | 0.4 |
| | HNSW M16, ef 256 | 0.9703 | 1.1% | 6.3% | 16.0% | 0.5 | 0.3 |
| | HNSW M32, ef 64 | 0.9711 | 1.8% | 6.1% | 13.9% | 0.4 | 0.2 |
| | IVF, nprobe 128 | 0.9727 | 0.4% | 6.2% | 17.4% | 0.7 | 0.4 |
| 0.986 | proven 0.97 | 0.9864 | 0.1% | 2.2% | 10.5% | 0.8 | 0.5 |
| | HNSW M32, ef 160 | 0.9877 | 0.7% | 2.2% | 6.3% | 0.6 | 0.3 |
| | IVF, nprobe 256 | 0.9885 | 0 | 2.1% | 8.7% | 0.8 | 0.6 |
| 0.995 | proven 0.99 | 0.9953 | 0 | 0.7% | 3.8% | 0.9 | 0.6 |
| | HNSW M32, ef 400 | 0.9951 | 0.2% | 0.8% | 3.3% | 0.9 | 0.5 |
| 0.998 | proven 0.995 | 0.9985 | 0 | 0.1% | 1.4% | 0.9 | 0.8 |
| | HNSW M32, ef 640 | 0.9972 | 0 | 0.4% | 2.3% | 0.9 | 0.7 |

What this shows:

1. **Queries that find half or less.** At each mean up to 0.986, proven has fewer of them than
   either HNSW graph: 49 queries in 1,000 against 79 at 0.90, 15 against 39 and 40 at 0.94, 1
   against 11 and 18 at 0.97, and 1 against 7 at 0.986. Above 0.99 neither has many (0 to 2
   queries in 1,000). Counts of 1 to 18 are small; the ratios at 0.97 and 0.986 are rough.
2. **The worst query.** proven's worst query is never 0. HNSW's worst query found 0 of 10 at
   every M16 setting up to ef 160 (mean 0.9610) and every M32 setting up to ef 48 (mean 0.9615).
   proven's worst query is better than HNSW's at every matched mean in the table, by 0.1 to 0.2.
3. **Queries that miss one row.** proven has more queries below 1 than HNSW at the same mean:
   41.8% against 31.8% at 0.90, 18.9% against 14 to 16% at 0.97, 10.5% against 6.3% at 0.986.
   HNSW misses fewer queries but misses them by more; proven misses more queries by one or two
   rows. Plain IVF spreads its misses as proven does, which is what an IVF index should do: a
   true neighbour is missed when it sits in a list next to the ones searched.
4. **proven against plain IVF.** At 0.94 and 0.97 proven has fewer queries at 0.5 or below
   (1.5% against 2.2%; 0.1% against 0.4%); at 0.986 IVF has none and proven has one query. Their
   worst queries are within 0.1 of each other. proven's misses have the shape of a plain IVF
   index's misses.
5. **The target holds for the mean.** Each `proven.recall` target found more than it asked for on
   this table: 0.85 found 0.904, 0.9 found 0.944, 0.95 found 0.970, 0.97 found 0.986, 0.99 found
   0.9953, and 0.995 found 0.9985. The target is for the mean over queries; no setting bounds a
   single query. P112's bound is the same: for the mean over queries like the sample.

**Limits.** HNSW here is Faiss's, in memory, with float32 vectors; pgvector's HNSW (M 16,
efConstruction 64 by default) and Qdrant's (M 16, efConstruction 100) are other builds of the same
graph and can spread their misses differently. The comparison is at equal mean recall, not equal
time. One dataset and LIMIT 10 only. The 1st percentile has a step of 0.1, so two engines with the
same 1st percentile can still differ.

**What is not done.** A per-query guarantee needs the kernel to return a bound on the distance of
the rows in the lists it did not read, so a scan could tell when its own answer may be short. The
kernel does not return one. For a query that must be right, exact search (`proven.recall = 1`,
the default) is the answer, and REPORT's scorecard times it.

Commits: open-search-bench 37b076f and a6f91ca (the scripts), bcc1baf (the log rows).

## P121. Round 18: rows of any width in an index created empty, and its first segment built by a worker (2026-12-14)

An index with no segment yet (created empty, after TRUNCATE, or a partition created empty) keeps
its rows as 4-byte floats in its delta pages. Each delta record had to fit in the three pages that
one generic WAL record may change beside the metapage. So such an index refused rows of more than
4,078 dimensions, although a built index takes them. And the insert that brought the index to
10,000 rows built the first segment itself: about 20 s at 4,096 dimensions, inside one user's
INSERT.

pg_proven `a23c8f2` changes three things:

1. **Wide records.** `store::append` writes a record longer than three pages in several WAL
   records, four pages each. The last WAL record also writes the metapage's new length, so a row
   counts only when all of its pages are written. Two fault points sit between the WAL records:
   `append_before_metapage` (an ERROR) and `append_crash_before_metapage` (a PANIC).
2. **The first segment in a worker.** The insert that brings an index with no segment to 10,000
   rows asks a fold worker to build the segment, as inserts already ask for folds. With no free
   worker, a backend builds the segment itself only up to 2,048 dimensions; a wider index waits
   for VACUUM. A build that fails (the kernel refuses the rows) or that an ERROR or a cancel stops
   waits for twice the rows, and the worker's slot rests for 60 s.
3. **A naming race.** The new test found it. The worker wrote the metapage before it named the
   segment's cache file. A backend that read the metapage in that window found no cache file, so
   the planner priced the index out and a rebuild started. The worker now names the file first.

once.py X12 (library 3fd91a9f) checks this. 9 of 9 cases pass (X12's six, A1 and P6):

| Case | Result |
|---|---|
| halfvec(4096), built on 10,000 rows | CREATE INDEX 21.4 s; 0 differ after the build, inserts and VACUUM |
| vector(4096), built on 10,000 rows | CREATE INDEX 22.0 s; 0 differ at each step |
| halfvec(4096), created empty | no segment at 2,000 rows; the 10,000th row's insert took 0.00 s; the worker's segment was there 23 s after the load; 0 differ; rows taken after TRUNCATE |
| vector(4096), created empty | the 10,000th row's insert took 0.00 s; the worker's segment after 22 s; 0 differ |
| vector(16000) with a filter column, format 5, created empty | record 64,032 bytes; 0 differ on the primary and on a standby; after the injected ERROR and PANIC, the delta grew by exactly the 100 records that committed |
| the same, `codes_in_pages` (format 4) | record 64,024 bytes; the same results |
| A1, P6 | pass (a worker's rebuild while three writers load; an empty index adopts a segment) |

In each case no plan used a sequential scan, and no rebuild found the cache file already there.
Before the naming fix (library 9b638a79), both created-empty cases failed on plans only: their
answers were exact.

**What this does not fix.**
- Until the first segment exists, every backend that searches the index holds its own copy of
  the delta: up to 10,000 rows × 64 KB = 640 MB a backend at 16,000 dimensions. P122 bounds the
  copies of rows filed after a segment, not these.
- A row the kernel refuses (for example, a width it does not take) stays in the delta, and the
  next build waits for twice the rows. Nothing bounds how many such rows can collect.
- The build time at 16,000 dimensions was not measured.
- sparsevec above 16,000 dimensions is still refused.

Commit: pg_proven a23c8f2.

## P122. Round 18: one copy of the unfolded rows for the node, not one for each backend (2026-12-14)

partwrites.py (P107 objection 5) ran 100 partitions of 10,000 rows, one proven index each, on
library fb1eb542. Phase 1 wrote 241,150 rows in 30 s (the writers stop when the disk has 1.5 GB
free) and no partition folded, so each index had about 2,400 unfolded rows. In phase 3, 64
connections each ran 3 queries across all tenants. The kernel's OOM killer stopped the server
(`io worker ... was terminated by signal 9`), and all 64 connections failed.

The cause: a search reads every unfolded row in the kernel's encoded layout (`Extra`). Each
backend laid out its own copy of each index's unfolded rows, about 2,000 bytes a row at 768
dimensions. A query across 100 partitions of 2,400 unfolded rows each held about 480 MB in each
backend; 64 backends need about 30 GB. The fold line is 10,000 rows (rows / 16 for large indexes),
so one index can hold 20 MB a backend, and an index of 10M rows 1.26 GB a backend.

**The change.** The node now lays out each row once, in files that every backend maps.

1. **Blocks.** The unfolded rows are cut into blocks of 64 rows times a power of two, each
   aligned to its size, largest first (9,000 rows: 8,192, 512 and 256, then 40 rows). A backend
   keeps the last 63 rows or fewer itself. As rows come, two blocks of one size give way to one of
   twice the size, so a search reads at most about log2(rows / 64) + 2 batches.
2. **Files.** The first backend that needs a block writes it to
   `pg_proven/pgsql_tmp/<db>/<cache file>.t<timeline>.r<first>_<end>.run` (backups skip
   `pgsql_tmp`). It writes a temporary file and renames it. On a primary it first flushes the WAL
   of the block's rows. A lock file lets one backend lay out a block while the others wait for it,
   with no time limit (a wait answers a cancel and `statement_timeout`). The next fold removes the
   old files, DROP INDEX removes the index's, and a node removes the files of a timeline it has
   left.
3. **Checks.** A backend reads a file whole (CRC-32C) when it first maps it. After that, the
   kernel checks each unit a search reads (a CRC-32C for each row at each level, and one for each
   section it reads whole), as it does for the cache; a row's id is in its last unit. A scan that
   reads what the kernel does not check, the rows' heads (their filter values) and their order,
   first checks a second checksum over them: a scan under a filter, and an unordered scan, which
   reads the ids from the heads. A plain ordered search reads neither. A failed check, or a SIGBUS from a file cut short, makes the
   query read the table (or the file made again), with a WARNING; the file is removed and made
   again from the index's pages.
4. **The kernel** (proven 30cea3e) writes an `Extra` as bytes and reads it back without a copy
   (`Extra::write_to`, `Extra::from_bytes`), and reports a failed unit check as
   `Damage::Added` or `Damage::AddedSection`.

A sub-agent reviewed the first version. Its findings and what changed:

| Finding | Change |
|---|---|
| After the first read, nothing checked the heads, the header words or the rows' order | a checksum over them (`heads_sum`), checked on every scan |
| The writer held a second copy of a block while it wrote | the writer streams the layout to the file |
| Many backends laid out the same new block at once | a lock per block |
| The unordered (bitmap) scan did not check for SIGBUS | it checks, and reads the table on a failure |
| X25 did not damage the heads | case (i) |

A second sub-agent reviewed the next version. It found no common path that returns wrong rows.
Its findings and what changed:

| Finding | Change |
|---|---|
| A waiter gave up after 5 s and laid out the block itself: on a loaded node, 64 waiters could each hold a copy again | waiters wait with no limit, with naps of 2 to 50 ms, and answer a cancel; a backend takes one such lock at a time and holds no server lock meanwhile, so no wait closes a cycle |
| A fold that writes its "removed" marks and fails before the metapage leaves copies named by the old fold; on a node with no cache file the retry found nothing to remove and kept the fold. The reviewer feared wrong rows once the heap reuses the rows' places | the retry counts the marked records past the fold and moves the fold on (once.py X26 (a), which fails on the build before). No wrong rows were possible: X26 (b), with 60 new rows in the removed rows' places and the stale copies held, answers exactly on the build before too, since the executor checks each row's real distance and quals against the table and a scan returns a row once. The stale copies cost an approximate search candidates until the next fold. The gap was older than the run files: a backend's own copy had it too |
| A backend that read the metapage before a fold could remove the new fold's files and the locks their writers held | a node removes only the files of its own or earlier folds; a block's lock file stays until the next fold |
| A backend that found a file damaged removed it by name, which could remove a sound file that another backend had just put in its place | it removes the file only if the name still has the inode it read |
| A failure to write a file went to the log at DEBUG1 only, and the checksum of a large file could not be cancelled | a LOG line, once a minute at most in a backend; the checksum answers a cancel; the writer notes the file sound, so the next backend does not read it whole again |
| A process notes at most 4,096 maps for SIGBUS | 32,768 (about 3,000 partitions with ten blocks each) |
| The heads' checksum ran on every scan: at 5.8 GB/s (timed), 0.3 ms at 1M rows' fold line and 3.3 ms at 10M's, against a query of about 1 ms at 1M | only a scan that reads the heads checks them; a plain ordered search pays nothing |

A third sub-agent reviewed those changes. It found the lock wait and the file writes sound, and:

| Finding | Change |
|---|---|
| The retry's new rule moved the fold at every VACUUM of an index with no segment (its `folded` stays 0, so every removed record counts), and of a format 4 index with damaged pages | the rule applies only where the move also moves `folded` past the records: format 5 with a segment, so once |
| A mask fold that a standby replays (`once::mask_forward`), or one whose mask file could not be written, removed no files of unfolded rows: each such set (about 1.2 GB at the 10M fold line) stayed until a fold wrote a cache file | the first file a backend writes under a fold's name removes the earlier folds' files (once.py X27) |
| The header word that says a block holds removed rows was read unchecked when a backend mapped a file this server had noted sound; a flip from 1 to 0 would let a plain ordered scan hand out a removed row's id (`u64::MAX`), an ERROR at the heap | the header has its own checksum, checked at every map |
| The whole-file checksum at first map did not answer a cancel | it does |
| Stale copies survive in other cases (dead bits on built rows; a standby's cache made before the marks) | not changed: as X26 (b) shows, they give no wrong rows |
| The kernel hands out the closing row of a search (the nearest row left out) with an id whose unit it did not read | not changed (the segment's own closing rows are the same). At worst an ERROR ("index returned tuples in wrong order") or a row the executor checks against the table and the scan returns once |

**Results.**

once.py on the final build (pg_proven edd9374, library efdf5836). X25: 9 of 9 cases pass.

| Case | Result |
|---|---|
| (a) 9,000 rows filed 1,000 at a time | files for 8,192, 512 and 256 rows, none left over |
| (b) 8 new backends, 10 searches each | anonymous memory grew 0.4 MB each, the same as over the index folded (about 18 MB each before) |
| (c) index plans, unfiltered and under `cat = 3` | 0 of 20 queries differ from a sequential scan |
| (d) one byte in 4,096 of the largest file changed in place | the backend that mapped it warned, answered exactly, and a new backend made the file again |
| (e) a file cut to half its length under a backend | SIGBUS caught, a warning, exact answers, the file made again |
| (i) the heads of a file changed in place, twice | a count (bitmap scan) and a search each warned, made the file again and answered exactly |
| (f), (h) a fold, DROP INDEX | the files go |
| (g) a standby from pg_basebackup, then promoted | no files copied; the standby made its own on timeline 1 and answered exactly; promoted, it named new files by timeline 2 and removed those of timeline 1 |

X26 and X27, new:

| Case | Result |
|---|---|
| X26 (a) 500 rows deleted, the fold's first VACUUM fails after its marks (`proven.inject_fault = 'fold_before_metapage'`), no cache file on the node | the retry moves the fold (0, 0, then 1); on 7eaaa40a it did not (0, 0, 0) |
| X26 (b) 60 new rows in the deleted rows' places, searched by the deleted rows' vectors | 0 of 20 differ, for a backend that searched before and for a new one; the same on 7eaaa40a |
| X27 (a) a VACUUM on the primary removes 1,000 of 20,000 built rows, with 2,000 unfolded | the fold moves by a mask; the cache file stays |
| X27 (b) the standby's files of unfolded rows | before, 5 files of the old fold; after, 5 files of the new fold and none of the old. On the library before this fix (4861c48e), 10 files of the two folds: (b) fails there, (a) and (c) pass |
| X27 (c) the standby's exact answers by index plans | 0 differ before and after |

The kernel's tests pass: 115 run, 1 ignored (as before). Kernel timing (x86, 50,000 rows, best
of 7): an `Extra` built in memory costs the same as before (201 to 210 µs a query at 16 probes,
against 224 to 233 µs on the base commit). An `Extra` read from bytes costs more than one built in
memory, for its unit checks: 8% at 16 probes, 16% at 64 probes, 24% when a search reads every row.
Only the unfolded rows pay this, at most 1 row in 16 at the fold line.

The whole once.py suite on 7eaaa40a (the first version, before the second and third reviews):
182 of 183 checks. The one failure, W2's "fold workers terminated" check, ran out of disk. On the
final build, X25, X26, X27, X22, M1, F1, F4 and W2: 31 of 32; the same W2 check ran out of disk
again. W2 alone: 6 of 6. A sampler every 3 s found the disk at its lowest with 529 MB free; the
test's node then held 3.46 GB, of which its files of unfolded rows were 29 MB. W2 ran out of disk
in full runs before this change too (pg_proven `200fb4f`, `347dfe5`, `80bd2ee`).

The partwrites run at the shape above (100 partitions, 241,150 rows written, 64 connections) waits
for disk behind the runs on whitened Cohere 500k (`lab/vec/flat.sh`, not yet written up); its result will follow in its own entry.

**What this does not fix.**
- An index with no segment yet keeps its rows as vectors, and each backend still holds them (P121).
- The backend that writes a block holds its layout once: about 2 KB a row for the largest block
  (about 1 GB at 10M rows' fold line).
- A file found damaged as a backend maps it gives a line in the server's log, not a WARNING.
- The kernel checks a file's offsets, order and given only as it loads the bytes; a fold plans
  from offsets it does not check again. pg_proven checks the order on each scan.
- The SIGBUS handler watches 32,768 maps; past about 3,000 partitions with many blocks each, a
  backend may hold more maps than it watches. A backend keeps its maps while idle.
- After a mask fold, a VACUUM on a node with no cache file moves the fold when it need not (each
  backend then reads the unfolded rows again).
- The kernel does not check the id of a search's closing row (the nearest row left out) before it
  hands it out, in the cache as in the files of unfolded rows; a damaged id there gives an ERROR
  or a row the executor checks against the table, not a wrong answer.
- A filtered scan checks the heads at 5.8 GB/s: 0.3 ms at 1M rows' fold line, 3.3 ms at 10M's.
- A node restored to a point in time keeps its timeline number until it is promoted; with
  `proven.cache_dir` on a disk the restore did not reset, it could meet run files of the timeline
  before the restore. (Their names also hold the cache's generation and fold.)
- Two nodes that share one `proven.cache_dir` and give their indexes the same names would share
  run files. (The cache files have the same limit.)

Commits: proven 30cea3e, pg_proven edd9374.

## P123. Round 16: memory per vector, proven against Qdrant with its vectors on disk and binary quantization (P107 objection 2) (2026-12-14)

P107's second objection: "Your index wants about 0.9 GB of RAM per million vectors; Qdrant with
binary quantization keeps a tenth." Every earlier Qdrant run kept its storage in memory.
`lab/vec/qmem.py` puts each server in a memory cgroup of the same size and times it there.

- **Rows and queries.** Cohere 1M (768 d), LIMIT 10, 300 untimed queries to warm the server and
  300 timed queries from one client outside the cgroup. Recall is against the data set's true 10.
- **The budget.** The cgroup limit holds the server's processes, their shared memory and the page
  cache they read in. The machine has no swap. Before each start, the script empties the cgroup
  and drops the page cache.
- **proven.** pg-fold, table `cohere_1m_s` (halfvec in the row, 1,562 MB), its proven index
  (a 595 MB cache file and 35 MB of index pages), library bdf461ec, shared_buffers 128 MB. The
  table's other indexes are marked invalid for the run.
- **Qdrant 1.20.3.** Qdrant's settings for low memory: vectors on disk as float16, the graph on
  disk (m 16, `ef_construct` 100), binary quantization kept in memory (`always_ram`), two
  segments, rescoring from the vectors on disk, `hnsw_ef` 64 to 512 and oversampling 2 to 16.
  Two collections: 2-bit codes (`two_bits`, 192 bytes a vector; 1,780 MB on disk) and 1-bit codes
  (`one_bit`, 96 bytes a vector; 1,693 MB), each with the query as 8-bit scalars
  (`query_encoding scalar8bits`). The 2-bit collection ran with memory-mapped reads and with
  io_uring (`async_scorer`); the 1-bit collection with io_uring only.

At each budget: proven at three settings, and Qdrant's fastest setting from about 0.964 up (any
collection, either read mode) and its highest recall. Median ms, p95 in brackets:

| Budget | proven 0.9690 | proven 0.9943 | proven 0.9980 | Qdrant fastest from 0.964 | Qdrant 0.9767 (1-bit, ef 512, os 16) |
|---|---|---|---|---|---|
| 2,048 MiB | 2.24 (3.5) | 2.37 (3.7) | 2.89 (4.2) | 7.47 (12.0), 0.9677, 2-bit, mmap | 13.5 (19.3) |
| 1,024 MiB | 2.10 (3.3) | 3.39 (5.5) | 3.10 (4.6) | 7.00 (10.7), 0.9643, 2-bit, mmap | 17.1 (31.5) |
| 512 MiB | 3.69 (7.3) | 5.04 (15.2) | 5.53 (19.6) | 8.46 (12.9), 0.9717, 1-bit | 11.0 (16.8) |
| 384 MiB | 4.66 (9.4) | 5.86 (16.9) | 6.31 (21.8) | 7.71 (12.3), 0.9717, 1-bit | 9.65 (14.0) |
| 256 MiB | 9.32 (31.5) | 19.3 (67.1) | 24.5 (105) | 10.2 (17.7), 0.9717, 1-bit | 13.1 (20.2) |

The proven columns are `proven.recall` 0.95 and 0.99 and 2,048 lists set by hand. At 256 MiB,
about 268 bytes a vector, proven found 0.969 in 9.3 ms and 0.994 in 19.3 ms.

What the table shows:

- **Near 0.97.** From 384 MiB up, proven is faster: 3.3 times at 2,048 and 1,024 MiB (2.7 to
  3.1 times at 2,048 MiB in the repeat below), 2.3 times at 512 and 1.65 times at 384. At 256 MiB the medians are even (9.32 ms at 0.9690 against 10.2 at
  0.9717), and Qdrant's p95 is lower (17.7 ms against 31.5).
- **Above 0.977.** No Qdrant setting in the grid found more than 0.9767. proven found 0.9943 at
  every budget, in less time than Qdrant's 0.9767 from 384 MiB up. At 256 MiB, proven's 0.9943
  took 19.3 ms (p95 67), against Qdrant's 0.9767 in 13.1 (p95 20.2).
- **2-bit codes at 256 MiB.** Qdrant did not start: the OOM killer stopped it each time while it
  loaded the collection (12 tries, both read modes).
- **Reads.** With the cache in memory (1,024 MiB up), proven read 0.11 MiB a query from storage.
  At 256 MiB it read 0.87 to 1.6 MiB. Qdrant read 0.11 to 0.7 MiB at 1,024 MiB up and 0.4 to
  1.1 MiB at 256 MiB.
- **Exact search** (proven's default) needs its cache in memory. At 2,048 and 1,024 MiB it took
  40 to 41 ms; at 512 MiB and below, 2.3 to 5.9 s (each row stopped at the time cap). Qdrant's
  exact mode reads every vector and was not run here.

Results that went against proven, or that we cannot explain:

- At 256 MiB, Qdrant's 1-bit collection had the lower p95 at every recall the two share, and it
  was faster below about 0.95: 0.9480 in 7.90 ms against proven's 0.9353 in 12.6.
- proven's first setting at 2,048 MiB (`proven.recall` 0.9, recall 0.9353) took 136.6 ms in
  median (p95 852), against 2.10 ms at 1,024 MiB. A repeat at 2,048 MiB ran each setting twice.
  The same setting took 7.17 ms (p95 56.5) on the first pass and 2.22 ms (p95 4.9) on the second.
  The first-pass row is not clean: a second qmem.py run, queued earlier and forgotten, started
  at the same time. It emptied the same cgroup and dropped the page cache, then failed to start
  its own Postgres (16:56:34, before the repeat's first row at 16:57:15). The cause of the 136.6
  ms is open, and a clean repeat is queued. The repeat's later settings started after that run
  had stopped. They took 9% to 28% more than the first run's: 2.44 and 2.72 ms at 0.9690, 2.91
  and 3.04 ms at 0.9943, 3.42 and 3.74 ms at 0.9980. Against these, proven is 2.7 to 3.1 times
  faster than Qdrant near 0.97 at 2,048 MiB.
- Qdrant's io_uring reads were slower at 2,048 MiB than at 1,024 MiB and below: the 2-bit
  collection took 11.5 to 43.1 ms at 2,048 MiB against 3.9 to 13.9 ms at 1,024. We did not find
  why. The table uses the faster read mode at each budget.

Not run, or not like for like:

- Qdrant's `inline_storage` (copies of the vectors and codes in the graph file, for fewer random
  reads). Its optimizer needs 7.59 GiB of free disk for this collection, and the machine had
  1.87 GiB. We stopped the load by hand and dropped the collection.
- The grid stops at `hnsw_ef` 512 and oversampling 16. A larger oversampling may find more than
  0.9767 at a higher cost.
- Disk: proven needs its table (1,562 MB with the vectors in the row) and its index (630 MB);
  Qdrant 1.7 to 1.8 GB. proven's table also holds the rows' other columns.
- One client, one machine (4 cores, a virtual disk), one data set. The cgroup counts Postgres's
  shared buffers (huge pages off) and the page cache, and Qdrant's anonymous memory and page cache.

## P124. Round 18: the red team's last objections, eleven corrections, and a limit on the unfolded rows a backend keeps (2026-12-14)

**The review.** A sub-agent read REPORT, this journal and pg_proven's README as an engineer at a
buyer would, and listed overclaims and the strongest objections left. I checked each finding
against the entries it cites. All held. Commit `8daa229` corrected REPORT:

| Row | Correction |
|---|---|
| 84 (crash safety) | The power cuts ran before the files of unfolded rows existed (P122); the cache pages were dropped in 15 of the 40 cycles, not in each. |
| 86 (operations) | A cancel of CREATE INDEX does not apply during the eigendecomposition. Format 5 stores the codes once by default. |
| 89 (recall) | The timed queries were harder than the calibration sample: 0.884 and 0.9405 (P112). |
| 91 (memory) | PRISM is no longer called the only rival measured under a limit. The Qdrant grid's bounds are stated; Qdrant's int8 codes were not run; Qdrant's wins at 256 and 384 MiB and its 136.6 ms row are listed. |
| 92 (standby) | P117's cases stated exactly (16 and 6 MB; one at `temp_file_limit`; 38 MB of 90). The standby gap rewritten for `rebuild_wait = -1`: 8.3 s, 10 bad seconds; `codes_in_pages` 2 s and 92 of 6,128 timeouts; about 3 minutes at 10M, not measured. |
| 93 (rebuilds) | The counts are per rebuild; proven rebuilds at 4 times growth. |
| 101 (per-query recall) | Which HNSW graph met each mean; the counts are small. |
| Gap section | 8.3 s was measured on library fb1eb542, before pg_proven `07d0ad0`; gaptest was not run again. |

**Objections left, as the reviewer ranked them.**
1. Replicas start cold after a failover (P117, P118).
2. No run past 10M rows.
3. The headline numbers come from older builds. A scorecard on the release build, proven and
   HNSW in turn at 1 and 8 clients, is still to run (the release gate, below).
4. RAM per vector: Qdrant with int8 codes in RAM and the originals on disk was not run.
5. Small tenants in partitions created empty: each backend held every index's unfolded vectors,
   with no limit. **Fixed below.**
6. No float, numeric or JSON number filter columns. (Fixed in P125.)
7. Recall targets need a calibration for each data set.
8. No sharding or failover tooling of its own.

It could not test two more: managed Postgres services cannot install pg_proven, and the code is
young.

**The fix for objection 5: `proven.delta_memory`.** Before its first segment (fewer rows than the
fold line, 10,000), an index keeps its rows as vectors, and each backend reads its own copy of
them: 3,096 bytes a row at 768 dimensions, up to about 30 MB an index. A backend kept every
index's copy until it ended. A backend that searched 100 partitions created empty could so hold
3 GB. Now a backend keeps at most `proven.delta_memory` (default 64 MB) of the copies of the
indexes it is not searching. Past the limit it lets go of those it searched least lately; it reads
them again from the index's pages at their next search. The index searched last always stays. A
scan holds what it reads until it ends, so a query over many partitions at once (a MergeAppend of
their index scans) still holds each one's rows while it runs, and the limit does not let go of a
delta that a scan open in the backend holds. At the end of each transaction the backend lets go of
what passes the limit, and gives its free heap back to the system. Between queries, the same limit
keeps a backend's maps of files of unfolded rows (P122) to 16,384, half of what the SIGBUS handler
watches.

once.py X28: 40 range partitions of 2,000 Cohere rows each, the index created on the empty parent.
Each backend runs one ordered search on each partition (two passes where stated); growth is of
its anonymous memory (RssAnon) after a first search.

| Case | Result |
|---|---|
| (a) the partitions' indexes | 0 built rows each; 6,192,000 bytes unfolded each |
| (b) growth, no limit (`'1GB'`) | 230.8 MB after one pass |
| (b) growth, default (64 MB) | 65.3 MB, then 59.4 MB after a second pass |
| (b) growth, `'16MB'` | 18.0 MB, then 18.0 MB |
| (c) at `'16MB'`, 6 partitions, 5 queries each, before and after 100 rows refiled in 3 of them by another backend | 0 differ from a sequential scan |
| (d) a cursor on one partition, open while the same backend searches the other 39 | the sequential scan's 50 rows |
| (e) an ordered query over the parent (40 index scans open at once) at `'16MB'` | 0 of 5 differ |
| (f) a LATERAL join of 4 queries over the parent (each of the 40 scans rescanned for each query): pages read, first and second run | `'1GB'`: 30,995 and 518; `'16MB'`: 30,233 and 30,989; exact |
| (f) growth at `'16MB'` after the two runs | 7.1 MB |

The rows are from the final library, 8adacf50 (X28 and X29: 10 of 10 checks). The first version
(f338b16a) grew 12.1 MB at `'16MB'` in (b), and 59.4 then 65.3 MB at the default. On f338b16a, X25,
X26 and X27 pass (18 of 18 checks); on 46272333 (the review's fixes, before `malloc_trim`) too,
with 23 of 24 checks in all: the failure was (f)'s growth, below. The first run's X28 (a) failed on the test, not the code: an index
created empty names a cache file in its metapage before it has a segment. The check now reads the
built rows.

**A review of the limit.** A sub-agent reviewed the first version (with P125's change). It found
no wrong answer and no memory-safety fault, and these faults in the limit:
- The limit could let go of a delta that a scan open in the same backend held. That freed nothing
  until the scan ended, and the scan's next rescan read the whole delta again from the index's
  pages: a LATERAL join over 40 partitions would read each partition's rows again for each outer
  row. The limit now skips a delta that an open scan holds. In (f), a backend at `'16MB'` read
  30,233 pages for 4 outer rows, about what one at `'1GB'` read (30,995); with the fault it would
  have read each delta four times.
- Each search added up the size of every delta kept: the cost grew with the square of the
  partitions searched. The sums are now kept as each delta is put back. Its table of when each
  index was searched only grew; it now holds only the indexes kept.
- An idle backend held what passed the limit until its next search. It now lets go of it at the
  end of each transaction.
- Smaller: the README's sentence on maps holds only between queries; the setting had no comment;
  the lists of an IN list's elements stayed in the query's memory at each rescan (now freed).

The first run of (f) found one more fault: after the transaction the backend's memory stayed 235
MB above its start, though it had let go of 39 of the 40 deltas (the second run read them again).
glibc kept the freed blocks: once it has freed a block of a few MB that it mapped, it takes later
blocks of that size from its heap, and a freed block in the middle of the heap stays. Now a
transaction's end that lets go of 4 MB or more calls `malloc_trim`: on 8adacf50 the backend was
7.1 MB larger after the two runs.

**What this does not fix.**
- A query over many partitions at once holds all their rows while it runs (240 MB for the 40
  above). `proven.delta_memory` limits only what a backend keeps between queries.
- `malloc_trim` is glibc's; on another C library the free heap may stay with the backend.
- A backend with 64 MB kept and many partitions reads an evicted index's rows again at its next
  search: about 6 MB from the index's pages for 2,000 rows. Raise the limit where one backend
  serves many small tenants in turn.

**Hardware CRC-32C (P122's open point).** Postgres's own CRC-32C (`pg_comp_crc32c`, AVX-512 on
this machine) checksums 41.9 GB/s at 200 KB, 38.0 at 1.75 MB, 24.6 at 17.5 MB and 9.2 at 175 MB;
the 4-lane mix the run files use, 10.5, 10.4, 8.5 and 4.4 GB/s. It would save about 0.2 ms a
filtered scan at 1M rows' fold line and about 1.8 ms at 10M's, for a 32-bit checksum in place of a
64-bit one. Not changed.

Commits: pg_proven `b06025b` (with P125's change).

## P125. Round 18: float, numeric and JSON number filter columns (P124 objection 6) (2026-12-14)

**The gap.** A filter column had to be an integer, a boolean, a date, a timestamp, uuid, text or
an array. A float or numeric column had no operator class for proven, so `WHERE price < 50` or
`WHERE score >= 0.8` could not go in the index: the scan read rows in distance order and left the
filter to the executor. That is exact, but under a selective filter it reads many rows the filter
drops, and an approximate search does not know the filter's share when it picks its lists.
Qdrant and Weaviate filter float payloads in the index.

**The change (pg_proven, `float_ops` and `numeric_ops`).**
- `float4` and `float8` are kept as an int8 in the order Postgres compares them. A positive
  value's bits already order as the value; a negative value's bits, with all but the sign
  flipped, order as the value and below every positive one. -0 is kept as 0, which Postgres
  takes as equal; every NaN as one value above Infinity, as Postgres takes NaNs as equal to each
  other and greater than every other value. All six comparisons, IN lists and `= ANY(array)` are
  answered in the index, across float4 and float8 too (one operator family). The keys are exact,
  so nothing changes in how the index answers.
- `numeric` is kept as the int8 of its nearest float8 (Postgres's own conversion for its
  statistics, which rounds correctly and gives an infinity past float8's range). That keeps the
  order, but two values that differ past about 15 significant digits can share a key. So the
  index answers `<` as `<=` and `>` as `>=` on the keys, and the executor's check, which reads
  every row the scan returns under quals, drops the rows that only tied. On `numeric(p, s)` with
  p at most 15 and s from 0 to p, two values share a key only if they are equal, and a bound that
  prints back as itself from its nearest float8 with 15 digits is such a value: there `<` and `>`
  are answered as asked. `<>` on numeric is left to the executor (the index would drop unseen a
  row that matches but shares the bound's key).
- A JSONB number becomes a filter column through an expression: `((doc->>'price')::float8)`.
- The fresh install and the 0.2.0 to 0.3.0 update add the same operator classes.

**Tests (library 3d145fde; X29 again on 8adacf50, the commit's).** once.py X29: 20,000 Cohere rows with a float8 column (NaN, -0, 0,
both infinities, NULL, 5e-324 and 1.7e308 among them), a float4 column, a plain numeric column (a
third of the rows at 1.00000000000000000003, values 1e-20 apart, NaN and both infinities), a
numeric(10,2) column (a third at 50.00) and a JSONB number, each a filter column (the last by
an expression).

| Case | Result |
|---|---|
| (a) the comparisons on each of the five columns | index conditions, no executor filter |
| (b) 30 filters (among them `x8 = 0` for -0 and 0, `x8 = 'NaN'`, `x8 < 'NaN'`, float4 against float8 constants, `n < 1.00000000000000000003` with a third of the rows tied by key, `n2 < 50` with a third at the bound, IN lists, two columns at once), 5 queries each | every top 10 by index plans is the sequential scan's |
| (c) the same after 2,000 rows more inserted and folded | the same |
| (d) mean recall at `proven.recall = 0.95` | 0.9525 under a float8 range, 0.9825 under `n2 < 50`, 0.985 under `n <` the tied bound |

The SQL fuzzer (tests/fuzz.py) now has a float8, a numeric(10,2) and a plain numeric column,
as filter columns and in WHERE, prepared statements and updates. Seed 190, 12 minutes, on
3d145fde: 181 tables, 78 of them with a new column in the index (the float8 column in 39, the
numeric(10,2) in 39, the plain numeric in 33).

| Mode | Checks | Wrong | Notes |
|---|---|---|---|
| exact (the defaults) | 6,526 | 0 | 6 allowed (A2, A3) |
| `proven.recall` below 1 | 3,021 | 0 | mean recall measured, not judged |
| exact (`proven.recall = 1` set) | 597 | 0 | |
| `proven.probes` 1 to 5 | 2,791 | 15 short | 14 of the known classes K1 and K4 (P96); 1 `LIMIT 10 WITH TIES` |

All 15 are short results at a fixed number of lists: a row that a narrow search did not read is
left out. Each row returned was right and in order. The `WITH TIES` case (`proven.probes` 1, no
new column in it) returned 8 rows of 9. That is K4 again; the fuzzer's classifier only matched
K4's "row count" message, and it now matches this one too. Two checks raised the same error on
both sides: the fuzzer wrote a distance bound past float8's range as `inf`, which is not SQL. It
now writes `'Infinity'::float8`.

P3 (an index of 0.2.0 read after `ALTER EXTENSION pg_proven UPDATE`), V9 (damaged filter values),
Z6 (serializable locks on filter values) and X25 pass on the same build. A second fuzz run (seed
191, 6 minutes, on 46272333, with P124's review fixes): 97 tables, 41 with a new column in the
index; 3,862 exact checks, 0 wrong; 11 short results, all K1 or K4, in `proven.probes` and
`proven.recall` 0.5 modes. Over both runs, 10,985 exact checks, 0 wrong (the commit message says
10,388: an error of addition).

**Review.** The sub-agent that reviewed P124's limit read this change too. It found no wrong
answer. It checked: the key's order, NaN and -0 against Postgres's float comparisons; the
cross-type operators; that a numeric key never orders two values the wrong way, and the typmod
decoding; that every path that reads a filter value (the cache's sums, the delta's records, the
table pass) uses the loosened comparison; that the executor rechecks on each path; IN and ANY lists
with NULLs; the serializable lock on each value; and that the fresh install and the update script
make the same classes. Its one point here, a leak of an IN list's element lists at each rescan, is
fixed (P124).

**What this does not do.**
- An approximate search counts a numeric row that only tied the bound as kept when it picks its
  lists (a plain numeric column, or a bound of more than 15 digits); in (d), with a third of the
  rows tied, recall stayed at 0.985.
- `char(n)`, `interval` and `money` columns still cannot be filter columns.
- NaN is one value: `x8 = 'NaN'` finds every NaN, as Postgres does.

Commits: pg_proven `b06025b` (with P124's limit).

## P126. Round 15: a flat spectrum, proven against HNSW and VectorChord (objection "fast only on LLM embeddings") (2026-12-14)

**The objection.** proven codes each vector on the principal axes of the rows, and spends its bits on the axes
with the most variance. Embeddings from language models put much of their variance in few axes. A reviewer
argued that proven is fast only because of that, and that on vectors whose variance is spread evenly a graph
index (HNSW) wins.

**The data.** `lab/vec/whiten.py` makes two sets from the first 500,000 rows of Cohere 1M (the rows are
shuffled at the source, so a prefix is a fair sample), with the same 1,000 queries put through the same map:
- `cohere-500k-white`: each row less the mean, turned onto the principal axes, each axis scaled to the same
  variance, then unit length again. No embedding model makes vectors like this: it is the worst case.
- `cohere-500k-half`: the same with each axis scaled by 1 / sqrt(variance) ** 0.5, half way.
- `cohere-500k`: the rows as they are, the control.

`lab/vec/spectrum.py` measures how each set spreads its variance (100,000 rows, unit length for cosine): the
share in the leading 64 axes, the participation ratio (the "effective number of axes", (sum of
eigenvalues)^2 / sum of their squares), and the axes that hold 50% and 90%. Contrast is the median distance
to the 10th nearest row over the median distance to a random row (200 queries): near 1, every row is about
as far as any other.

| Set | d | Share in 64 axes | Effective axes | Axes for 50% / 90% | Contrast |
|---|---|---|---|---|---|
| SIFT 500k | 128 | 0.934 | 8.4 | 5 / 51 | 0.177 |
| Cohere 1M (and its 500k prefix) | 768 | 0.504 | 149.7 | 64 / 241 | 0.454 |
| GloVe 1M | 200 | 0.429 | 172.8 | 79 / 172 | 0.617 |
| Cohere 500k, half whitened | 768 | 0.288 | 370.1 | 138 / 414 | 0.609 |
| Cohere 500k, whitened | 768 | 0.097 | (not run: the file was removed after its run) | | 0.700 |

(whiten.py's own numbers for the whitened set: 0.097, 0.190 and 0.369 of the variance in the leading 64, 128
and 256 axes.) The half-whitened set spreads its variance more evenly than any real set we ran.

**The run.** `lab/vec/flat.sh` on pg-fold, library bdf461ec, one table and one index at a time, through
bench.sh: pgbench.py's settings for proven (lists searched, `proven.probes`, from 32 to every list, and the
targets `proven.recall` 0.9, 0.95 and 0.99), HNSW at m 16 (ef_construction 200) and m 32 (400), and
VectorChord with probes taken up to all of its 2,000 lists (`vchordrq_deep`). 200 queries, k = 10, one client,
median of three timed passes after a warm pass. The ground truth is exact.

Half whitened (ms is the median):

| Recall near | proven | HNSW m 16 | HNSW m 32 | VectorChord |
|---|---|---|---|---|
| 0.91 | 0.911 in 1.24 (128 lists) | 0.8945 in 2.19 | 0.918 in 2.87 | 0.9235 in 3.26 |
| 0.945 | 0.944 in 1.39 (256) | 0.943 in 2.88 | | 0.953 in 5.34 |
| 0.965 to 0.97 | 0.9645 in 1.75 (512) | 0.971 in 4.55 | 0.967 in 4.40 | 0.974 in 9.66 |
| 0.986 to 0.989 | 0.9855 in 2.20 (1,024) | 0.989 in 8.52 | 0.9875 in 7.62 | 0.9865 in 17.8 |
| 0.995 to 0.9975 | 0.9965 in 2.88 (`recall = 0.99`) | 0.9975 in 24.8 | 0.9975 in 13.0 | 0.995 in 27.8 |
| exact | 49.6 (sequential scan 1,565) | | 1.000 in 43.7 | 0.9985 in 52.5 |
| build | 37.9 s | 485 s | 1,572 s | 51.6 s |

proven is the fastest at each recall: 2.5 times HNSW m 32 near 0.967, 3.5 times near 0.987, 4.5 times near
0.997. Its exact search (49.6 ms) is 3.3 times its time on the plain rows (15.1 ms).

Whitened:

| Recall near | proven | HNSW m 16 | HNSW m 32 | VectorChord |
|---|---|---|---|---|
| 0.82 | 0.8225 in 4.77 (1,024 lists) | 0.857 in 2.25 | 0.84 in 2.53 | 0.8265 in 2.32 |
| 0.92 | 0.9165 in 8.06 (`recall = 0.9`) | 0.922 in 3.00 | 0.9235 in 3.50 | 0.9245 in 7.39 |
| 0.98 | 0.9775 in 11.4 (`recall = 0.95`) | 0.981 in 8.66 | 0.981 in 9.06 | 0.980 in 32.2 |
| 0.99 to 1 | 1.000 in 107.6 (`recall = 0.99`: every list) | 0.9945 in 15.5 | 0.9925 in 15.6 | 0.9955 in 59.6 |
| exact | 108.5 (sequential scan 1,739) | 0.9985 in 41.8 | 1.000 in 84.4 | |
| build | 52.0 s | 582 s | 2,302 s | 56.5 s |

Here HNSW wins: 2.7 times proven near 0.92, 1.3 times near 0.98, and from 0.99 up proven searched every
list (its exact search, 107.6 ms) where HNSW m 16 found 0.9945 in 15.5. VectorChord is slower than HNSW
throughout, and slower than proven near 0.98 (32.2 ms against 11.4).

Plain rows (the control): proven 0.951 in 1.23 ms, 0.977 in 1.36, 0.9965 in 2.01; HNSW m 16 0.9745 in 4.74 and
0.9955 in 14.4; HNSW m 32 0.975 in 4.27 and 0.997 in 12.7; VectorChord 0.985 in 6.02 and 0.9935 in 11.4.

**What this shows.** The objection holds at the extreme and fails before it. proven's lead shrinks as the
variance spreads: about 7 times HNSW near 0.997 on the plain rows, 4.5 times on the half-whitened rows, and a
loss on the whitened rows, where every axis has the same variance and the rows stand out little from each
other (contrast 0.700, against 0.454 for the plain rows). On the sets we measured, effective axes (the
participation ratio) placed the result better than the share in the leading 64 axes did: proven won on
SIFT (8 effective axes), Cohere (150), GloVe (173) and the half-whitened rows (370 of 768), and lost on the
whitened rows (all 768 equal). This is five points, not a law. No real embedding set we know of is as flat
as the whitened one; a user can run spectrum.py on their own rows to see where they fall.

**The recall target missed.** On the half-whitened rows `proven.recall = 0.95` found 0.944, under its target.
That target reads the build's recall table, measured on the index's own rows, which is not a bound for other
queries (pg_proven README, "Recall"). The answer there is `proven_calibrate` on a sample of real queries:
`lab/vec/flatcal.sh` calibrates each set's index on queries 200 to 699 and times queries 0 to 199 against
the stored table. It is queued; its results go below. On the whitened rows the targets overshot (0.9 found
0.9165, 0.95 found 0.9775) and so cost time: 0.95 searched 11.4 ms where 0.9775 by HNSW took 8.66.

**Caveats.** One machine, one client, 200 queries. The three sets ran in one run of flat.sh (19:29 to
22:24); spectrum.py and the pg_proven build that ran in that time ran between timed steps (work.sh), not
beside them.


## P127. Round 18: a standby's fold-forward in a rebuild worker (P124 objection 1), and partitions under writes again (P122) (2026-12-14)

**The fault.** A standby replays the primary's folds as WAL, but its cache file (format 5, not
WAL-logged) stays at the fold it last made. Its next scan folds that cache forward: it reads the old
file, adds the rows folded since, and writes a new file (`once::forward`). Before this change the
scan did that work in its own backend. Under a `statement_timeout` shorter than the fold-forward,
each query lost its work at its timeout and the next query began again. This is the livelock P119
fixed for a cache made from the table, here on the fold-forward path. The preload launcher checked a
standby's databases every five minutes, so on an idle standby the cache could stay behind for up to
five minutes after a fold.

**The change (pg_proven `d0c9669`).**
1. **The scan hands its fold-forward to a rebuild worker and waits for it.** A cancel or a timeout
   then ends only the wait; the worker goes on, and the next query finds its file. The worker shows
   a new phase, "folding forward", in `proven_rebuild_status`.
2. **A failed fold-forward.** If the worker finds no file to fold from (a file that fails its
   checksum) or its fold-forward fails, it reads the table, as for a missing cache. The scan does
   not wait for that whole rebuild: it goes to the path for a missing cache (`proven.rebuild_wait`).
3. **A fold replayed meanwhile.** If the worker ends one fold behind (the standby replayed another
   fold while it worked), the scan starts it again, up to 8 times, then folds forward itself.
4. **No worker free.** With no background worker slot free, the scan waits up to 10 s for one,
   then folds forward itself. The path for format 4 caches (P119) waits the same way.
5. **Preload.** On a standby the launcher checks every database every 30 s (5 minutes on a
   primary), and a check also hands the fold-forward to a rebuild worker.

A sub-agent reviewed the first version (no compile) and found three faults, all fixed above before
the tests: the scan waited for a whole table rebuild after a failed fold-forward (item 2); with no
worker free it fell back to folding forward in the backend at once (item 4); a worker that ended a
fold behind made the scan fall back (item 3). It also found that the preload check folded forward
in its own process (item 5).

**Tests (once.py X30, library `4b3224f2`, all pass).** A fault (`fold_forward_slow`) makes each
fold-forward take 3 s more.

| Case | What it checks | Result |
|---|---|---|
| X30 (a) | 1 s `statement_timeout`, 3 s fold-forward | first answer after 3.2 s and 3 timeouts; the fold-forward ran in worker 24275, not the querying backend 24274; 0 of 23 queries differ from a sequential scan |
| X30 (c) | no worker free at the first try (`no_worker_once`) | the miss logged; answered in 1.1 s; a worker folded forward |
| X30 (d) | the worker's fold-forward fails (`fold_forward_fail`), its table read held | answered in 0.1 s from the table while the rebuild was held; then the cache made from the table; 0 of 20 differ |
| X30 (e) | a fold replayed during a 3 s fold-forward | answered in 6.3 s: one worker folded forward to fold 4, a second to fold 5; 0 differ |
| X30 (b) | preload on, an idle standby, a fold replayed | the fold-forward logged 1.8 s after the replay; 0 of 20 differ |

With X30 the run covered F1, S1, S2, Q1, Q1b to Q1f, B2, X4 and X27: 26 checks passed, 0 failed.

**What this does not fix.**
- Replay can cancel the worker. A rebuild worker holds a snapshot and AccessShareLock on the table;
  a replayed conflict (a VACUUM's cleanup, an ACCESS EXCLUSIVE lock) cancels it after
  `max_standby_streaming_delay` (30 s by default), as it cancels queries, and the worker starts the
  fold-forward again. A standby with heavy cleanup on the primary and a fold-forward longer than that
  delay could fail to finish one. We did not run that case here (P128 removes the snapshot).
- A standby under steady writes stalls at each fold for the length of a fold-forward (P128).
- The fold-forward still writes a whole new cache file: about 7 GB at 10M rows.
- With preload off, an idle standby still folds forward only at its first scan after a fold.

**Failover in normal running (P124 objection 1; `lab/vec/gaptest.py`, variants steady,
steady_preload and steady_hnsw).** Each variant starts from nothing. A primary of 250,000 rows of
Cohere 1M (halfvec) builds its index, and a hot standby streams from it. The primary then inserts
250,000 rows more (12 folds for proven). The standby, which served no queries, is promoted, and from
the promote 100 clients send 100 queries a second with a 500 ms timeout, for 61 s.
`proven.reindex_growth` is 0, so no automatic REINDEX runs: this is a failover in normal running.
The comparison is pgvector's HNSW (m 16, ef_construction 64, the defaults).

| Variant | Library | Answered of 6,126 | Timeouts | Bad seconds | Last timeout | After the first scan: p50, p99 |
|---|---|---|---|---|---|---|
| proven | `8adacf50` (before `d0c9669`) | 0 | 6,126 | 62 | 61.3 s | all timed out |
| proven, preload on | `8adacf50` | 5,409 | 717 | 8 | 7.2 s | 13.7, 528.0 ms |
| proven | `4b3224f2` (`d0c9669`) | 6,004 | 122 | 2 | 1.3 s | 14.1, 46.7 ms |
| proven, preload on | `4b3224f2` | 6,009 | 117 | 3 | 1.2 s | 14.9, 38.7 ms |
| HNSW | pgvector | 6,126 | 0 | 1 | none | 5.9, 10.1 ms |

A bad second has a timeout or a p99 over 50 ms. On the old library the promoted node's scans folded
the cache forward in their own backends: each lost its work at its 500 ms timeout, and no query
answered in the 61 s. On `4b3224f2` the queries time out only while the worker folds forward, about
1.2 s at 500,000 rows. That is still a gap, and HNSW has none: its graph is in WAL-logged pages.
(HNSW's inserts on the primary took 1,744 s for the 250,000 rows, proven's 18 to 19 s.) P128 closes
the gap.

**Partitions under writes again (P122's run, library `4b3224f2`).** P122's change (one copy of the
unfolded rows for the node) was meant to fix the run that stopped the server there: 100 partitions
of 10,000 rows, 241,150 rows written in 30 s, then 64 connections each querying all tenants. The
same run (`lab/vec/partwrites.py`, `PARTW_MAX_INSERT=241150`), 6.3 minutes:

| Phase | P122's run (library `fb1eb542`) | This run (library `4b3224f2`) |
|---|---|---|
| writes | 241,150 rows in 30 s; queries across all tenants p50 222 ms, p99 448 ms; one tenant p50 3.3 ms; 0 folds, no autovacuum run | 241,150 rows in 29 s (8,208 a second); write p50 39.6 ms, p99 158.9 ms; queries across all tenants p50 298 ms, p99 873 ms; one tenant p50 6.0 ms, p99 33.7 ms; 26 folds, 28 autovacuum runs; 10 of 10 exact; no errors |
| restore, no caches | every partition's index used after 28.1 s; p99 1,977 ms; 27 timeouts of 130 | every partition's index used after 26.6 s; p99 1,936 ms; 14 timeouts of 126; at most 7 rebuild workers; 4 waits for a worker slot |
| 64 connections | all 64 failed: the OOM killer stopped the server | 64 of 64 answered; query p50 1,940 ms, p99 4,812 ms; per backend RSS 964 MB, of which 11.9 MB its own (anonymous); PSS 30.9 MB |
| parallel queries | not reached | 1,890 parallel queries, no errors; at most 71 DSM segments of 744; 299 queries across all tenants in fresh connections, p50 198 ms, p99 13,071 ms (each round restarts the server and removes 3 partitions' caches) |

The queries during the writes were slower in this run than in P122's: 298 against 222 ms in
median across all tenants, 873 against 448 ms at p99, and 6.0 against 3.3 ms for one tenant. This
run had 26 folds and 28 autovacuum runs during the writes; P122's had none. We do not yet know
whether the library or the run made the difference: an A/B of the writes phase, the two libraries
in turn, twice each, is queued.

RSS counts every page of the shared cache files that a backend has mapped; PSS divides each page
among the processes that map it, so PSS is the backend's fair share. The 64 connections ran 192
queries across 100 partitions on 4 cores: 16 connections a core, so their latencies include the
queue for the cores. The p99 of 13 s in the parallel phase is the first query in a
fresh connection after a restart with 3 caches removed: it waits for those caches (at most 7 rebuild
workers, 11 waits for a slot) while 16 clients hold the parallel workers.

Commits: pg_proven `d0c9669`.

## P128. Round 19: a standby searches a view of its older cache while the cache is folded forward (red team B1, C1 to C3), and eight corrections (2026-12-14 and 15)

**The red team.** A sub-agent read P127, the README and the code (brief in the scratchpad,
`redteam19-brief.md`). It found eight overclaims (A1 to A8, corrected below), eight objections a
buyer would raise (B1 to B8), and three risks in the code (C1 to C3). The strongest objection was
B1: "a standby stalls after every fold". With P127's change a standby's scan waits while a worker
folds its cache forward, and a standby under steady writes on the primary replays a fold every
twenty seconds or so.

**B1 measured (`lab/vec/followtest.py`, library `4b3224f2`).** A primary of 250,000 rows (Cohere
1M, halfvec) builds its index; a hot standby answers one query, then 100 clients send it 100 queries
a second with a 500 ms timeout, while the primary inserts 1,000 rows a second in COPYs of 100, for
300 s. A bad second has a timeout, an error or a p99 over 50 ms.

| Variant | Folds | Answered of 33,000 | Timeouts | Bad seconds | In a fold-forward | Fold-forwards: total, longest |
|---|---|---|---|---|---|---|
| proven | 13 | 31,392 | 1,608 | 45 of 330 | 38 | 19.4 s, 2.5 s |
| proven, preload on | 13 | 31,473 | 1,527 | 45 of 330 | 37 | 18.5 s, 2.6 s |
| HNSW (pgvector) | 0 | 33,000 | 0 | 10 of 330 | none | none |

The HNSW primary did not keep up with the writes: it inserted 43,000 rows in the 300 s (143 a
second, COPY p50 689 ms), against 300,000 for proven (COPY p50 9.7 ms, p99 62.7 ms). So its standby
had a seventh of the new rows to replay. Its p50 was 5.2 ms and p99 10.6 ms, against 15.6 and 504
ms for proven. Of proven's 45 bad seconds, 38 came while a worker folded the standby's cache
forward: the scans waited for it. That is the stall B1 named.

**The change (pg_proven `dff479d`, then `7f1ce86`).**
1. **A view.** A scan that finds no cache file of the current fold, but an older file of the same
   build in the metapage's fold history, searches that file as it is (`once::overlay`). A bit mask
   leaves out the rows removed since: a built row whose dead bit is set, or a folded record marked
   gone. The records past the file's fold line are searched as unfolded rows, as they would be past
   any cache. Those are the rows the folded cache would hold (`fold_forward` makes it from the same
   pages), so the scan returns what a scan of that cache would. The scan still asks for the worker,
   and takes the folded cache once it is there.
2. **The worker makes the mask.** Before it writes the new cache, the worker makes the view's mask
   and writes it beside the cache files under the view's own name. It reads the older file's row ids
   once and each index page once, so the mask costs a small part of the fold-forward. Scans read the
   mask. The next fold's cache or mask removes it.
3. **A scan makes a mask only when it is cheap and safe.** A scan that finds no mask makes one
   itself only if the index holds at most 2,000,000 rows and this server has already checksummed
   the older file whole. One backend makes it under a lock file; the others wait and then read it.
   Otherwise the scan waits for the worker, as before. So a scan never checksums a cache, and never
   reads the pages of a large index.
4. **Its own name.** A view has a fold number of its own (the fold with bit 62 set) and a nonce of
   its own, so its unfolded rows' files and its per-backend state are never taken for those of the
   fold's own cache. The cleanup of run files now compares the real folds: before, a view's run files
   would have outlived every later fold, and a view's first run file would have removed the fold's
   own.
5. **Smaller blocks.** A block of unfolded rows now holds at most 65,536 rows. One backend lays out a
   block while the others wait for it, and a cancel ends its work; at 524,288 rows that took seconds.
6. **No snapshot and no table lock in the fold-forward (C2).** The worker drops its snapshot, and
   the catalog's, while it folds forward: it reads only the index's pages and files. It also lets go
   of its lock on the table for that time, and it runs in READ COMMITTED whatever the server's
   default. Replay of a cleanup on the table, or of a VACUUM that cuts pages off the table's end, then
   no longer waits on the worker or cancels it after `max_standby_streaming_delay`.
7. **C3.** A worker that ends between the scan's request and its look at the slot is now seen as
   done: the scan takes its file, or starts it again. Before, it fell back to folding forward itself.
8. **C1.** The preload check still folds forward in its own worker process when no rebuild worker
   can start; queries no longer wait on it, since they search the view.
9. **Tests.** `proven.inject_fault` takes a list; a new point, `no_overlay`, turns the view off.

**A review.** A second sub-agent reviewed the first version of the change, in which each scan
made the mask. It found four problems:
1. High: every backend that came before the worker could make the mask itself. On a large index that
   is a read of every index page and a checksum of the whole cache, in each such backend. Items 2
   and 3 answer it.
2. Medium: the worker kept its lock on the table, and, when the server's default isolation is
   REPEATABLE READ, its transaction snapshot. Replay could still wait on it and cancel it. Item 6
   answers it.
3. Low to medium: a view lays out its unfolded rows again at each fold. The README now says so.
4. Low: the smaller blocks of item 5 may cost speed on a primary. Not yet measured.

It also named tests that were missing: a filtered search of the view, rows deleted inside the older
file and past it, new rows on freed ctids, many backends that arrive before the mask, and a VACUUM
that cuts the table. X31 now has them.

**A second review (of pg_proven `dff479d`).** A third sub-agent read the revised change, and only
read it. It found no path where a view returns wrong rows. It found seven faults of cost, cleanup
and availability, all fixed in `7f1ce86`:
1. Medium: where the folds since the file only removed rows and the mask could not be written (a full
   disk), each scan of each backend started the worker again and made the mask again. The backend
   now keeps that mask as the fold's cache, as it keeps one read from a file.
2. Low to medium: a scan cancelled while it made a mask left its lock file, and nothing removed it
   on a standby. The cleanup that removes a fold's older masks now removes those lock files too.
3. Low: `make_view` removed its lock file before it unlocked. A backend that came then could lock a
   new file of that name while another still waited on the old one, and two could make the mask.
   The lock file now stays until that cleanup.
4. Low: two backends with views of one fold over different files removed each other's delta files.
   A view now leaves the files of its own fold alone.
5. Low: the note that this server read a file whole (which a scan needs before it searches a view
   of it) sits in a table of 4,096 files and can give way to another's. The worker now notes the
   file again after it makes the view's mask, and the README says what happens past 4,096 files. A
   scan no longer makes a view over a file of the format without checks on each read: checking its
   ids would read it whole.
6. Low: a view's mask did not depend on the timeline. A node rewound onto another timeline, with
   `proven.cache_dir` outside its data directory, could read a mask made from changes it no longer
   has. The view's nonce now includes the timeline. (A fold's own mask, as before this change, still
   does not: that gap is older than this round.)
7. Low: after `SET TABLESPACE`, a file of the old file name could use up the worker's one view.
   The worker now counts a view only when it made one.

**Tests (once.py).** On library `75ad8b4c` (pg_proven `dff479d`) the whole suite passed: 109 tests,
212 checks. A container restart stopped the first run after 26 tests; the other 83 ran again on
the same library. X31 is new in this round:
- (a) An index of 20,000 rows; the standby folds its cache forward once, so its file holds 1,500
  folded records too. The primary then adds 2,820 rows and folds four times, while the standby's
  worker is held (its fold-forward fails by an injected fault). Rows near the queries were deleted
  inside the file (95 built rows, 56 records) and past it (37 + 37), VACUUMs freed their ctids, and
  20 copies of the query vectors and 188 other rows took freed ctids. The view (21,349 of the file's
  rows alive, 2,820 records past it) answered 20 unfiltered and 10 filtered (`cat = 3`) queries as
  the sequential scan did, by index plans.
- (b) Three more backends searched the view by index plans, with 0 of 5 differing each, and made
  no mask of their own.
- (c) After one more fold replayed, the next scan made a view at the new fold: 0 of 20 differ.
- (d) Under a 3 s fold-forward and a 1 s `statement_timeout`, one backend sent 4,338 queries in
  6 s: every one answered, the first in 0.012 s. The worker, not the querying backend, folded
  forward; then scans took its cache, and no view files were left.
- (e) A replayed cleanup on the table cancelled a standby session that held a snapshot, and not
  the worker folding forward.
- (f) A VACUUM that cut the table from 5,327 to 4,662 pages, replayed while the worker folded
  forward under a 3 s delay, did not cancel the worker: 0 of 10 differ after.

On library `4cf92ac7` (pg_proven `7f1ce86`, the fixes of the second review), X31 (a) to (f), X30
(a) to (e), F1, F2, F3, F5, X25 (a) to (i), X27, X28 (a) to (f), S2, B2 and W2 passed: 43 checks.
The rest of the suite was not run again on it; the fixes change only the view's cleanup, its lock,
its nonce and when a backend keeps it.

**B1 again, on library `75ad8b4c` (pg_proven `dff479d`).** The same test, after the change:

| Variant | Library | Answered of 33,000 | Timeouts | p50 / p99 ms | Bad seconds | In a fold-forward | Fold-forwards: total, longest |
|---|---|---|---|---|---|---|---|
| proven | 4b3224f2 | 31,392 | 1,608 | 15.6 / 504 | 45 of 330 | 38 | 19.4 s, 2.5 s |
| proven | 75ad8b4c | 33,000 | 0 | 11.5 / 38.3 | 19 of 330 | 18 | 11.7 s, 1.8 s |
| proven, preload on | 4b3224f2 | 31,473 | 1,527 | 15.7 / 503 | 45 of 330 | 37 | 18.5 s, 2.6 s |
| proven, preload on | 75ad8b4c | 33,000 | 0 | 10.7 / 37.2 | 16 of 330 | 15 | 11.3 s, 1.4 s |
| HNSW (pgvector) | 4b3224f2 | 33,000 | 0 | 5.2 / 10.6 | 10 of 330 | none | none |

Both primaries made 13 folds and inserted all 300,000 rows (COPY p50 7.0 and 6.9 ms). No query timed
out, and the p99 fell from 504 to 38 ms. The bad seconds left are seconds whose p99 passed 50 ms,
almost all while the worker folded forward: the worker takes one of the four cores, and the scans
search the records past the older file as unfolded rows. HNSW still had fewer bad seconds (10) and a
lower p99, but its primary took a seventh of the writes.

**Failover in normal running, again (`gaptest.py steady`, library `75ad8b4c`).** As in P127: 500,000
rows, the standby replays 250,000 inserts and their folds and serves no queries, then is promoted;
100 clients send 100 queries a second with a 500 ms timeout from the promotion, for 61 s.

| Variant | Library | Answered of 6,126 | Timeouts | Last timeout | p50 / p99 after the first index scan |
|---|---|---|---|---|---|
| steady | 4b3224f2 | 6,004 | 122 | 1.3 s | 14.1 / 46.7 ms |
| steady | 75ad8b4c | 6,076 | 50 | 0.6 s | 10.7 / 27.9 ms |
| steady, preload on | 4b3224f2 | 6,009 | 117 | 1.2 s | 14.9 / 38.7 ms |
| steady, preload on | 75ad8b4c | 6,126 | 0 | none | 11.0 / 27.9 ms |

The new primary's scans now search a view while its worker folds the cache forward. With
`proven.preload` on, the node had folded forward before the promotion, and every query answered.

**Corrections (A1 to A8).**
- A1. The README said the full test suite runs on each build. It did not: the last full once.py ran
  on `7eaaa40a` (P122), and check.sql last ran on `956cb379` (P96). The README now says which suites ran where is in this
  journal, and that a commit can be newer than the last full run.
- A2. REPORT gave proven's exact search on Cohere 1M as 13.0 to 15.9 ms. On the builds of 2026-12-13
  it took 20.9 to 30.0 ms in medians (log.tsv). REPORT now gives both; the cause is not found.
- A3. REPORT's 10M speeds used `lists = 12649` set by hand, on builds up to 2026-12-07. REPORT now
  says so, and that 10M was not run again on the current build.
- A4. P127's partitions table left out P122's query latencies during the writes. They are added:
  this run was slower (298 against 222 ms in median across all tenants), with 26 folds and 28
  autovacuum runs where P122's had none. An A/B of the two libraries in turn is below.
- A5. REPORT said proven was faster than Qdrant on disk "even at 256 MiB". The medians were equal
  there (9.32 against 10.2 ms at nearly the same recall); REPORT now says so.
- A6. The README said a standby's replay cancels the worker and the worker starts again. That was
  not tested; it is now changed (item 5) and tested (X31 (e)).
- A7. The README said the preload check does not wait for the fold-forward. With no worker free it
  folds forward itself; the README now says so.
- A8. REPORT's headline of 3,248 queries a second at 8 clients was one run; 15 later runs on the
  pinned build averaged 2,863 and 2,900 (P82). REPORT now says so where it gives the figure.

**A4, the A/B.** `partwrites.py`'s writes phase in P122's shape (100 partitions of 10,000 rows, 8
writers, 241,150 rows inserted), P122's library (`fb1eb542`) and P127's (`4b3224f2`) in turn, twice
each, on 2026-12-15. Times in ms.

| Library | Round | Insert time | Write p50 / p99 | All tenants p50 / p99 | One tenant p50 / p99 | Folds |
|---|---|---|---|---|---|---|
| fb1eb542 | 1 | 21 s | 29.1 / 99.8 | 221.7 / 324.8 | 4.40 / 25.5 | 0 |
| 4b3224f2 | 1 | 19 s | 27.0 / 69.0 | 225.6 / 331.9 | 5.33 / 29.3 | 0 |
| fb1eb542 | 2 | 19 s | 27.2 / 77.6 | 207.9 / 347.3 | 4.18 / 21.2 | 0 |
| 4b3224f2 | 2 | 18 s | 25.5 / 60.5 | 211.4 / 337.9 | 4.56 / 24.8 | 31 |

The two libraries differ by 4 ms in the median across all tenants (under 2%), less than the 14 ms
between two rounds of one library. Every run answered its 10 checks exactly. So the libraries do not
explain P127's 298 ms against P122's 222. This A/B did not reproduce that slower run, and its cause
is not found. (A container restart stopped the first try at round 2; that round ran again in full.)

**Objections not yet acted on.** B2 (no run past 10M rows), B4 (Qdrant's int8 codes under the memory
limits: queued), B5 (disk headroom: a fold-forward writes a whole cache, 7 GB at 10M), B6 (maturity:
one machine, one team), B7 (Citus: not reachable here), B8 (filters that keep few rows on a column
the index was not given). B3 (stale numbers) is A2, A3 and A8. Also not measured: whether the smaller blocks of
unfolded rows (item 5) slow a primary's searches. A primary holds more than 65,536 unfolded rows only
above about 1M rows (its fold line is a sixteenth of the rows), so that needs a larger run.

Commits: pg_proven `dff479d`, `7f1ce86`; open-search-bench `185eb19`, `8632b2e` (flatcal).

## P129. Round 20: a new host, a same-host A/B, the red team on P128, three faults fixed (C1 to C3), and flatcal calibrated (2026-12-15)

**A new host.** A container restart at 00:42 moved this work to another host (kernel build
`6.18.44-fc-v1782` against `-v1607`; both report a 4-core Intel Xeon at 2.30 GHz). flatcal ran the
same library (`bdf461ec`) there up to 1.8 times faster than the night before: on the half-whitened
set at `proven.recall = 0.9`, 0.676 ms against 1.214 ms in median. Every run of library `75ad8b4c`
in P128 came after the restart; every run of `4b3224f2` came before it. So P128's millisecond gains
mixed the library with the host.

**The same-host A/B (`chain18.sh`).** On the new host, in turn:

| Test | Library | Answered | Timeouts | p50 / p99 ms | Bad seconds (in a fold-forward) |
|---|---|---|---|---|---|
| followtest proven | 4b3224f2 | 32,311 of 33,000 | 689 | 10.0 / 501 | 26 (24) |
| followtest proven | 75ad8b4c, run 1 (P128) | 33,000 | 0 | 11.5 / 38.3 | 19 (18) |
| followtest proven | 75ad8b4c, run 2 | 33,000 | 0 | 10.4 / 55.0 | 21 (17) |
| gaptest steady | 4b3224f2 | 6,017 of 6,126 | 109 (last at 1.2 s) | 10.0 / 30.2 after the first index scan | 2 |
| gaptest steady | 75ad8b4c (P128) | 6,076 of 6,126 | 50 (last at 0.6 s) | 10.7 / 27.9 after the first index scan | 2 |

The view takes away the timeouts: 689 to 0 on the standby, 109 to 50 after a failover. It does not
make the searches faster: the p50 is the same within the runs' spread. On the first host the old
library timed out 1,608 times; the new host times it out less, and its p99 still sits at the
timeout. REPORT now gives the same-host numbers.

**The red team (round 20).** A sub-agent read REPORT, P127, P128, the README and the code, and only
read them. Brief: `redteam20-brief.md` in the scratchpad. It found no path to a wrong row.

Overclaims, all corrected:
- A1. The standby row and paragraphs did not say: one run of each; up to 550,000 rows, with
  fold-forwards of at most 1.8 s; exact searches only; answers timed but not checked against a
  scan; not run on the newest commit; and that above `proven.view_rows_max` a fold replayed during a
  fold-forward makes scans wait. REPORT now says each.
- A2. "All 6,126 with `proven.preload` on" used no view: the node had folded forward before the
  promotion. It was one run, the p99 before the first index scan was 441 ms against a 500 ms
  timeout, and gaptest writes nothing to the new primary. REPORT now says so.
- A3. P128 said the fixes of `7f1ce86` "change only the view's cleanup, its lock, its nonce and when
  a backend keeps it". They also stop scans from making a view over a file without per-read checks,
  and put the timeline in the view's nonce (since taken out again, C1 below).
- A4. P128 said "a scan never checksums a cache". The worker does: where this server has not read
  the older file whole, `forward` reads it for its checksum before it makes the view, and queries
  wait for that (7 GB at 10M). Scans also still fold forward themselves in the cases
  `forward_for_scan` lists (no worker for 10 s, a blocked worker, 8 restarts). The README now says so.
- A5. REPORT said steady writes at 10M hold "about 14.4 GB for that hour". While a fold writes within
  `proven.replaced_cache_keep`, the disk holds three caches: about 21.6 GB at 10M, from the code,
  not measured. REPORT now says so.
- A6. P128 said "the libraries do not explain P127's 298 ms". Three of the four A/B rounds had no
  folds, and P127's run had 26: the A/B shows only that the slower run was not reproduced.
- A7. P128 put the bad seconds left down to the worker's core and the records past the file. No run
  separates those causes; it is a guess.
- A8. REPORT set HNSW's lower p99 aside for its 143 inserts a second. That writer was one COPY
  session on a machine shared with the standby and 100 clients (it took 876 rows a second in
  `writes.py`), and HNSW searched at `ef_search` 40, an approximate search, against proven's exact
  search. REPORT now says both.
- A9. The README's "every query on a standby of about 25,000 rows answered" was one backend's 4,338
  queries; "the view returns the rows the folded cache would" was tested with exact searches only.
  The README now says so.

Faults in the code (C1 to C3), fixed in pg_proven `67d100f`:
- C1. `7f1ce86` mixed the timeline into a view's nonce. After a promotion the worker's mask no
  longer matched, and on an index above `proven.view_rows_max` every scan waited for the whole
  fold-forward: the stall of P128, at the moment of a failover. The nonce no longer takes the
  timeline. Instead a view's mask named before the server started is not used: pg_rewind, the one
  way a node comes back with pages that lack changes a mask was made from, needs the server stopped.
- C2. A fold that only removed rows, on an index above `proven.view_rows_max`, with a mask that
  cannot be written: each query started the worker again, up to 8 times, and each worker read every
  row id again. Now a scan whose worker ends twice at the same fold with nothing it can map makes
  the cache itself.
- C3. A fold-forward's cleanup removed every mask named before its file, among them a scan's view
  mask for a fold replayed during the fold-forward (and that mask's lock file, which brought back
  two makers of one mask). The cleanup now removes only masks of its own fold and earlier ones.
- C4 (not changed). `overlay` checks the note that this server read a file whole, then maps it; a
  note evicted between the two makes that one scan read the whole file. It is rare, and it costs
  time, not answers.

For tests: `proven.view_rows_max` (2,000,000 by default; 0: scans never make a view's mask, the path
of an index over 2 million rows) is now a setting, and `mask_write_fail` a fault point. once.py X32
tests C1 to C3: (a) a promotion during a 3 s fold-forward at `view_rows_max = 0`, then a new
backend's query under a 1 s timeout; (b) a later fold's view mask kept when the earlier fold's
cache is published; (c) a removal-only fold with an unwritable mask, its mask made at most 3 times
for one backend's queries.

On library `94d738d2` (pg_proven `67d100f`): X32 (a) to (c), X31 (a) to (f), X30 (a) to (e), X27,
X25 (a) to (i), F1, F2, F3, F5, S2 and B2 passed, 34 checks. In X32 (a) the first query on the
standby answered in 0.112 s and, after the promotion, a new backend's in 0.012 s, with no view made
by a scan; in (b) the later fold's mask was there before and after the earlier fold's cache; in (c)
the mask was made 3 times, none written, and 10 queries of one backend were exact. The rest of the
suite was not run again on this commit.

**followtest, extended (round 20, B1 to B3).** A checker asks the standby one query every 2 s by the
index and by a sequential scan in one REPEATABLE READ snapshot (exact: distances compared; at
`proven.recall` below 1: recall). A sampler logs the largest size of each node's `pg_proven`
directory. Two variants: `proven_large` (`proven.view_rows_max = 0` on the standby) and
`proven_recall` (`proven.recall = 0.95`).

On library `94d738d2` (pg_proven `67d100f`), new host:

| Variant | Checker | Answered of 33,000 | Timeouts | p50 / p99 ms | Bad seconds (in a fold-forward) | Checks |
|---|---|---|---|---|---|---|
| proven | on | 32,996 | 4 | 11.3 / 61.1 | 48 (23) | 165, 0 differ |
| proven_large | on | 33,000 | 0 | 11.5 / 66.9 | 57 (25) | 165, 0 differ |
| proven_recall | on | 32,996 | 4 | 1.7 / 9.7 | 15 (14) | 165, mean recall 0.960, lowest 0.40 |
| proven | off | 33,000 | 0 | 9.4 / 36.0 | 18 (17) | none |

- The checker found no wrong answer: 330 exact checks, over views and folded caches alike, and 0
  differ. At `proven.recall = 0.95` the mean recall was 0.960; one query found 4 of its 10 (the
  spread of recall across queries, P120).
- With the checker on, the bad seconds were two to three times as many, and two variants had 4
  timeouts each, all 8 within 3 s of the end of a fold-forward. The checker runs a sequential scan
  of 250,000 to 550,000 rows every 2 s on the 4 cores the two nodes and 100 clients share. Without
  it, the same build had no timeout and 18 bad seconds. The two causes were not separated further.
- `proven_large`, the path of an index over 2 million rows (scans wait for the worker's mask), had
  no timeout.
- Views: 13 made, all by a scan before the worker came to it, in 0.11 s on average and at most
  0.18 s. The last was over 508,300 rows of its file and 32,600 records past it.
- The `pg_proven` directories peaked at 1,126 to 1,168 MB on each node: about three caches of the
  final size (540,000 rows at REPORT's 7.2 GB for 10M), as A5 says.

**Failover under writes (round 20, objection 4).** `gaptest.py steady` with `GAP_WRITES=1000`,
library `94d738d2`: the new primary took 61,300 rows at 1,001 a second from the promotion on (COPY
p50 6.7 ms, p99 39.4 ms, no error) and folded once, while its own cache was being folded forward.
It answered 6,097 of 6,126 queries; the 29 timeouts all came in the first 0.3 s; after the first
index scan, p50 was 11.8 ms and p99 31.8 ms. Without writes, the same build answered 6,107, with 19
timeouts in the first 0.2 s and a p99 of 25.8 ms.

**Objections left (round 20).** B1 in part: the fold-forwards here took at most 1.9 s, so a 30 s
fold-forward under load (as at a few million rows) is not measured; `proven_large` ran the path at
550,000 rows. B5, a standby with more cache and delta files than its table of 4,096 notes (1,000
partitions): not run. B6, a primary with more than 65,536 unfolded rows: not run. B7, a selective
filter on a key with its own GIN index (vecs's `@>` at 1%: GIN 13 to 16 ms, proven 20 to 34 ms, and
Postgres picks proven when it estimates 2%): not changed. B8: maturity, past 10M, Citus: as before.

**flatcal, calibrated (P126 again).** The run of 2026-12-14 never calibrated: `flatcal.py` did not
register pgvector's type with psycopg, so `proven_calibrate` failed in each set, and the rows labeled
`cal_recall` timed the built-in table. They were removed from log.tsv, the script fixed, and
`flatcal.sh` now skips the calibrated run when the calibration fails. Run again on the new host
(library `bdf461ec`, queries 200 to 699 for the calibration, 0 to 199 timed):

| Set | Target | Built-in table: recall, median | Calibrated: recall, median |
|---|---|---|---|
| half-whitened | 0.90 | 0.9110, 0.68 ms | 0.9110, 0.65 ms |
| half-whitened | 0.95 | 0.9440, 0.74 ms | 0.9645, 0.97 ms |
| half-whitened | 0.99 | 0.9965, 1.51 ms | 0.9965, 2.24 ms |
| whitened | 0.90 | 0.9165, 4.63 ms | 0.9165, 4.79 ms |
| whitened | 0.95 | 0.9775, 7.85 ms | 0.9775, 8.68 ms |
| whitened | 0.99 | 1.0000, 81.5 ms | 1.0000, 84.1 ms |
| Cohere 500k | 0.90 | 0.9510, 0.86 ms | 0.9510, 0.87 ms |
| Cohere 500k | 0.95 | 0.9770, 0.71 ms | 0.9770, 0.74 ms |
| Cohere 500k | 0.99 | 0.9965, 0.86 ms | 0.9965, 1.11 ms |

The calibration mends the one miss of P126 (0.944 at a target of 0.95 on the half-whitened set, now
0.9645). Elsewhere it picks the same list count, or more lists at the same recall: at 0.99 on the
half-whitened set and on Cohere 500k, 1.5 and 1.3 times the time for no recall gained (its margin,
the mean less two standard errors, P68).

Commits: pg_proven `67d100f`; open-search-bench `63939db`, `3e77e31`, `e7d1a1a`.

## P130. A view worker for large indexes, check.sql brought up to date, and the release gate on pg_proven c8038b8 (2026-12-15)

**The gap left in B1.** On an index above `proven.view_rows_max` (2 million rows), scans may not make
a view's mask: at 10M rows that reads every record's page and sorts 10M ids, too much for a scan
under a timeout. Only the rebuild worker made it, before its fold-forward. So a fold replayed while
that worker folded forward to the fold before (a fold-forward takes seconds at 10M; the primary
folds every sixteenth of the rows) left every scan waiting for the whole fold-forward, and then for
the next one. P129 listed it as not measured.

**The change (pg_proven `c8038b8`).** A scan that finds the rebuild worker folding forward, and
passed over the older file only for the index's size, starts a view worker for its fold, once per
fold (a new field of the shared slot, `view_fold`; the shared table is renamed, so a server must
restart to load this library, as for any library change). The view worker opens the index, lets
go of the table's lock and its snapshots (as the rebuild worker does while it folds forward, P128),
makes the fold's mask as a scan would but whatever the index's size, notes the older file as read
whole, and ends. One process at a time makes a mask, under the mask's lock file. The scans take the
mask as soon as it is written, and the rebuild worker's fold-forward goes on.

once.py X32 (d): at `proven.view_rows_max = 0` (the path of a large index), a fold replayed during a
3 s fold-forward. A view worker made the mask; a new backend's query answered in 0.109 s under a
1 s `statement_timeout`; queries went on until the cache was folded forward; exact after. The
first run of (d) failed for the test's own fault: it waited for the fold-forward without sending
queries, and a standby folds forward when a scan asks (or at `proven.preload`'s 30 s check). The
test now queries while it waits. How long a view worker takes at 10M was not measured (at 540,000
rows a scan made a view in 0.11 s, P129).

**check.sql.** It had not run since library `956cb379` (P96); round 19's correction A1 said so. On
`94d738d2` it stopped at the first of several stale expectations; five runs later it passes. None
was a fault in the code:
- The first segment of an index built empty comes from a background worker since `a23c8f2` (P121),
  not from the insert that brings it to 10,000 rows. A helper, `pg_temp.await_segment`, waits for
  it up to 60 s (five checks).
- After a build the kernel refused (every row alike), that worker rests a minute and tries again at
  twice the rows. The check's inserts end within the minute; it now calls `proven_fold`, which makes
  the segment at once, as the README says.
- Inside a transaction that truncated the table or created it, the worker waits for the commit's
  lock. Two checks of the files a transaction leaves now call `proven_fold` in the transaction.
- Since `d0c9669`, a worker may start to fold a moved index's cache forward to its new file name.
  "No move read the table" compared the worker's start time; it now also accepts a run that read no
  row (`rows_done = 0`).

Result on library `5e57717f` (pg_proven `c8038b8`): exit 0, 188 comparisons with a sequential scan
and 0 differing, 63 checks true, and the 10 announced errors.

**The whole once.py suite** passed on `94d738d2` (pg_proven `67d100f`, P129's fixes): 215 checks; P129
said it had not been run again, and it now has. On `5e57717f` (`c8038b8`): 216 checks, 0 failed.
With check.sql, that is the release gate (#183) on `c8038b8`. That library is now in pg-F, pg-fold
and pg-sb.

Commits: pg_proven `c8038b8`.

## P131. Memory budgets on one host: Qdrant with int8 and 1-bit codes, and proven (round 18, objection 4) (2026-12-15)

Round 18's objection 4: "Qdrant with int8 codes in RAM and the originals on disk was not run." P123
ran Qdrant's 1-bit and 2-bit codes only, and on the host before the 00:42 restart, which was up to
1.8 times slower. This entry runs both kinds of Qdrant collection and proven on the present host,
in turn, and its numbers replace P123's.

**Setup.** As P123: Cohere 1M (768 d), LIMIT 10, one client, 300 warm queries and 300 timed ones,
each server in a memory cgroup of the budget's size, the page cache dropped before each start.
- proven: pg-fold, table `cohere_1m_s` (halfvec in the row), its proven index (a 595 MB cache file),
  library `5e57717f` (pg_proven c8038b8), shared_buffers 128 MB. Runs 06:45 to 07:00 (chain24),
  09:19 (2,048 MiB again, chain28) and 09:30 (384 MiB, chain29).
- Qdrant 1.20.3, vectors on disk as float16, graph on disk (m 16, `ef_construct` 100), rescoring
  from the vectors on disk, two segments.
  - `int8`: scalar quantization to 8 bits (quantile 0.99) in memory (`always_ram`; 768 bytes a
    vector, 732 MiB in all), `hnsw_ef` 64 to 512, oversampling 1 to 4. 08:50 to 09:04.
  - `int8_disk`: the same codes read through the page cache (`always_ram` false). 09:41 to 10:09.
  - `one_bit_s8`: P123's 1-bit codes with the query as 8-bit scalars, `hnsw_ef` 64 to 512,
    oversampling 2 to 16, with io_uring (as P123) and with memory maps. 09:23 to 09:30.

Median ms, p95 in brackets, near recall 0.97 and above:

| Budget | proven 0.9690 | proven 0.9943 | Qdrant int8 0.9730 | Qdrant int8, codes on disk, 0.9690 | Qdrant 1-bit 0.9753 (io_uring / mmap) | Qdrant 1-bit 0.9610 |
|---|---|---|---|---|---|---|
| 2,048 MiB | 1.94 (2.99); 1.87 (2.41) | 2.33 (3.54); 2.42 (3.33) | 2.21 (2.85) | not run | 3.99 (5.80) / not run | 2.87 (3.65) |
| 1,024 MiB | 1.88 (2.77) | 1.99 (2.67) | 2.34 (2.88) | 4.15 (5.67) | 3.91 (5.59) / not run | 3.16 (4.00) |
| 512 MiB | 3.48 (7.43) | 3.90 (12.1) | did not start | 85.7 (114) | 4.85 (8.15) / 3.44 (6.19) | 2.89 (3.57) |
| 384 MiB | 3.98 (8.33) | 4.79 (14.9) | did not start | 136 (187) | 4.51 (6.09) / 4.16 (6.43) | 3.31 (4.67) |
| 256 MiB | 4.54 (11.0) | 5.82 (18.9) | did not start | 161 (229) | 8.06 (10.0) / 12.2 (19.1) | 5.52 (7.59) |

The proven columns are `proven.recall` 0.95 and 0.99; at 2,048 MiB the two runs are both given.
The int8 column is `hnsw_ef` 256 at oversampling 2; the 1-bit columns are `hnsw_ef` 256 at
oversampling 16 and 8 (io_uring; the mmap run at 512 MiB and below only).

What the table shows:

- **2,048 and 1,024 MiB, near 0.97.** proven found 0.9690 in 1.9 ms; Qdrant with int8 codes in
  memory 0.9730 in 2.2 to 2.3 ms (proven's median 12% to 20% lower at a recall 0.004 lower; p95s
  within 10%); with 1-bit codes 0.9753 in 3.9 to 4.0 ms; with int8 codes on disk 0.9690 in 4.15 ms.
- **512 and 384 MiB, near 0.97.** Even in median against 1-bit codes: 3.48 and 3.98 ms for proven
  at 0.9690, 3.44 and 4.16 for Qdrant at 0.9753 (memory maps). Qdrant's p95 is lower (6.2 and 6.4
  against 7.4 and 8.3).
- **256 MiB, near 0.97.** proven 4.54 ms (p95 11.0), Qdrant 1-bit 8.06 (p95 10.0) at 0.9753, or
  5.52 (p95 7.6) at 0.9610.
- **int8 codes under 1 GiB.** With the codes in memory Qdrant did not start at 512 or 256 MiB: the
  OOM killer stopped it at each of the 12 starts (6 settings at each budget); its codes alone are
  732 MiB. With the codes on disk it starts, and reads 2 to 25 MiB a query: 30 to 330 ms.
- **Above 0.98.** No Qdrant setting found more than 0.9840 (int8 in memory, from 1,024 MiB:
  `hnsw_ef` 512, oversampling 4, 3.02 ms at 2,048 MiB and 4.49 at 1,024), 0.9810 (1-bit) or
  0.9800 (int8 on disk). proven found 0.9943 at every budget in 2.0 to 5.8 ms, and 0.9980 (2,048
  lists) in 2.1 to 7.7 ms.
- **Memory used.** At 2,048 MiB the cgroup's peak was 1,652 MiB for Qdrant int8 (850 to 876 MiB of
  it the server's own memory), 478 to 868 MiB for Qdrant 1-bit, and 789 to 794 MiB for proven
  (Postgres's processes 10 MiB, its shared buffers 82 MiB, the rest page cache).

Results that went against proven:

- At 512 and 384 MiB Qdrant's 1-bit collection is as fast in median near 0.97, with a lower p95.
- Between the grid's settings: at 512 and 384 MiB Qdrant gives 0.9610 in 2.9 and 3.3 ms, where
  proven gives 0.9353 in 2.6 and 3.4 ms (proven's grid has no setting between 0.9353 and 0.9690);
  and Qdrant has 0.8327 in 1.7 to 2.3 ms at every budget from 384 MiB up.
- At 2,048 and 1,024 MiB, int8 in memory is within 12% to 20% of proven near 0.97.

**Against P123.** On the old host Qdrant 1-bit took 7.7 to 13.5 ms near 0.97, here 3.4 to 8.1;
proven took 2.1 to 9.3 ms there, here 1.9 to 4.5. Both changed with the host, so P123's ratios
(proven 2.3 to 3.3 times faster from 512 MiB up, even at 256 MiB) no longer hold: about 2 times at
1 to 2 GiB, even at 384 and 512 MiB, 1.8 times at 256 MiB. REPORT now gives these.

**proven's slow first setting.** chain24's first setting at 2,048 MiB (`proven.recall` 0.9) took
272 ms in median (p95 1,442): `du` commands I ran by hand over two large directory trees read from
the same disk then (the disk read 2.1 MiB a query against the server's own 0.11). Run again alone
(chain28), it took 1.98 ms (p95 2.96). P123's 136.6 ms for the same setting also ran beside other
disk work (a second qmem.py run). The cause was the other work, not the setting.

**Qdrant's loads.** The first int8 load (chain24) ended red: Qdrant's merge optimizer needs free
disk for the merged segment, and found 2.74 GiB against 4.41 needed. After 1.6 GB of throwaway data
was removed, the second load's first merge failed the same check (3.99 GiB, while the upload's
write-ahead log still took space); Qdrant tried the merge again 5 s later, found 5.58 GiB, and
finished at 07:03:53. The collection stayed red with the first error for 105 minutes, until an empty
optimizer update (`PATCH /collections/NAME` with `{"optimizers_config": {}}`) cleared it: Qdrant
1.20.3 clears an optimizer's error only when it recreates its optimizers
(`local_shard/updaters.rs`). The load's row gives `ready_s` 6,571; the upload took 53 s and the
build ended about 3.5 minutes after the start. qmem.py's `q_settle` now sends that update to a red
collection with no optimization running, at most once a minute. The `int8_disk` load hit the same
check twice and went on by itself (`ready_s` 268).

Not run, or not like for like: one client (a run with 4 and 8 clients is queued: round 21,
objection 3); Qdrant's `inline_storage` (its optimizer needs 7.6 GiB of free disk); oversampling
past 16; one data set, 4 cores, a virtual disk.

Commits: open-search-bench `78d86b1` (int8_disk, the red-status fix), `231adc0` and later (rows).

## P132. Round 20's B5 to B7 and round 21's first answers: 65,536 notes, jsonb filter columns, a second-order float allowance (2026-12-15)

**B6: more than 65,536 unfolded rows (once.py X33).** The fold line is a sixteenth of the built rows
(at least 10,000), so past 1,048,576 built rows an index holds more than 65,536 unfolded rows
before each fold (625,000 at 10M). X33 builds 2,200,000 rows of 8 dimensions (fold line 137,500)
with a standby, then files 135,000 rows. On both libraries (`5e57717f` and the new build): no fold
ran; the primary's files of unfolded rows tiled the 134,976 rows of whole 64-row groups as blocks of
64 to 2,048 rows and two of 65,536, none larger; 20 queries (10 near unfolded rows) answered as the
sequential scan, unfiltered and under `cat = 3`; a second backend mapped the same files; the
standby answered exactly from files of its own; 3,000 rows more brought a fold in 1.5 s, both nodes
stayed exact, and no earlier fold's file was left. B6 was a gap in the tests, not a fault.

**B5: more files than the table of notes (once.py X34).** A backend maps a cache file or a file of
unfolded rows without reading it whole only if the server noted it sound, and a standby makes a view
only over a noted file. The table held 4,096 notes in groups of 8 chosen by a file's inode. X34
makes 1,000 range partitions of 600 built and 960 unfolded rows (a cache file and 4 files of
unfolded rows each: 5,000 files a node) with a standby, then has 5 new backends in turn run one
query over the parent at DEBUG1 and counts the files each reads whole.
- On `5e57717f`: each new backend read 414 to 421 cache files whole on the standby and 357 to 373
  on the primary, every time (that library logs only cache files; it read its files of unfolded rows
  whole too, uncounted).
- The change (pg_proven `110d995`): 65,536 notes (4 MB of shared memory; the table is renamed, so a
  server restarts to load the library), and a DEBUG1 line when a file of unfolded rows is read whole.
  With 8,192 groups, about one group in 1,000 has more than 8 of 20,000 files.
- On the new builds (`5059b5ec`, `60f5b648`, `a778dd5c`): 0 files read whole by each of the 5
  backends, on both nodes.

**The timing of the two libraries (X33, three runs of each in turn).** A warm backend's 60 queries
with 135,000 rows unfolded: medians 62.9, 76.3 and 71.1 ms on `5e57717f`, 68.4, 73.8 and 67.2 on the
new build. After the fold: 65.2, 58.0, 55.8 against 64.1, 71.7 and once 118.2 ms. chain31's single
pair (54.0 against 76.6 ms) was noise. The 118 ms was one run: three more on `a778dd5c` gave 63.4 to 76.3 ms with the rows unfolded and 59.4, 65.8 and 83.5 ms after the fold.

**B7: the planner and a selective JSONB filter (`lab/vec/ginest.py`).** Round 20 took the plan flip
of P94 (GIN plan at an estimate of 1%, proven scan at 2%) to come from `@>`'s estimate moving in
steps of about 1%. On the frameworks table (Cohere 1M, vecs's `meta @> '{"cat": 3}'`, 1%), library
`5e57717f`, five ANALYZE runs at each statistics target: at 100 the estimate was 1.01% three times
and 2.02% twice, at 1,000 it was 0.90% to 1.00%; the planner chose the proven scan every time
(59 to 83 ms a query). Forced, the GIN bitmap and a sort took 11.7 ms, the exact proven scan 70.6 ms
and the proven scan at `proven.recall` 0.95 17.5 ms (recall 0.975). So the estimate is not the
cause and a higher statistics target does not help: Postgres prices the GIN plan's random reads
at `random_page_cost` (P94), and proven's exact scan is priced lower than the GIN plan whatever the
estimate. The README's advice stands (give the column to the index, or turn index scans off for
the query); the next item gives JSONB to the index.

**jsonb filter columns (pg_proven `ea3dca4`, round 21).** vecs and Supabase's `match_documents`
filter metadata with `@>` on a jsonb column. (LangChain's PGVector store uses `jsonb_path_match` and
`->>`, which this does not cover.) A new operator class, `jsonb_ops`, makes a jsonb column a filter
column: each row keeps a 64-bit signature in which each scalar of its value (a key's value or an
array's element) sets two bits, chosen by the hash of the keys on its path and its own value, as
GIN's `jsonb_path_ops` hashes them (`JsonbHashScalarValue`: strings by their bytes, equal numerics
alike, so `7` and `7.0` set the same bits; arrays add nothing to the path). If a value contains
another, every scalar of the other lies on the same keys in it, so its signature has every bit of
the other's: the index never drops a row that matches. Rows whose bits only collide pass, and the
executor's check drops them (by the arithmetic of 2 bits in 64, about one in 50 for a one-scalar
query against rows of 5 scalars). The array columns' code (estimates of the rows that only collide,
the sparse-filter scan, the executor's check) serves it. The same index answers `<@` with the
column on the right and `meta @> ANY(array)`: for ANY, the index is handed the array, so it takes
one signature for each element and adds their chances. (A review found that the first build raised
an ERROR for `@> ANY`; the fix and its test are in the commit.) The 0.2.0 to 0.3.0 update script
adds the class.
- once.py X35: 22,000 rows of 16 dimensions with metadata in the shapes frameworks write and some
  they do not (NULL, `{}`, top-level arrays and scalars, 8 kB values kept in TOAST, arrays of
  objects, arrays of arrays), and a proven index on (embedding, meta). 27 filters: one key; two
  keys; nested keys; array elements; a number as 7, 7.0 and 7.00; true; JSON null; `{}`; a key no
  row has; a scalar where the rows hold an array; a top-level array and scalar; objects inside
  arrays; arrays inside arrays; the 8 kB value; `<@`; `@> ANY`; two `@>` joined by AND. Each with
  4 queries: 0 of 108 answers differed from the sequential scan, each by an index plan with the
  filter in its Index Cond, and the index read to the end returned every row that matches. The same
  with 2,000 rows unfolded and after `proven_fold`. At `proven.recall` 0.9 under the 1% category,
  1.000 of the true 10 over 20 queries. In a generic plan with the filter as a parameter (3 filters
  and NULL), the filter stays in the Index Cond as `$1` and 0 of 16 answers differed. An index on
  (embedding, (meta->'nested')) answers `meta->'nested' @> ...` the same way.
- once.py P3 now also checks that after `ALTER EXTENSION pg_proven UPDATE` from 0.2.0 the proven
  operator classes, their defaults and operators are those of a fresh install (jsonb_ops among
  them): they are.
- On the frameworks table (Cohere 1M, 50 queries a case, pg_proven `a778dd5c`), with the proven index on (embedding, meta) against the embedding alone: vecs's `@>` at 1% took 26.9 ms exact (84.3 ms; GIN and a sort 15.9 ms), and at 25% 28.0 ms (34.1 ms), with recall at `proven.recall` 0.95 0.978 (0.962). But vecs's filter that 10 rows match (`{"rare": 1}`) took the proven scan, 125 ms, where GIN and a sort took 0.4 ms: P133 has the cause and the fix.

**C1 (round 21): the float allowance at high dimensions.** A bound must allow for what pgvector's
float4 sums can be off by. It allowed (d + 8) u (u = 2^-24), the first-order term. A sum of k terms
is within gamma(k) = k u / (1 - k u) of its magnitude (Higham 3.1); the difference, about (k u)^2,
passes the 8 spare terms' 8 u above about 11,600 dimensions (pgvector takes up to 16,000). The
allowance is now gamma(d + 8) (pg_proven `ed7f504`): at 768 d it is 0.005% wider, at 16,000 d 0.1%.
fuzz.py takes `FUZZ_DIMS`; 60 minutes at 768, 1,536, 3,072, 4,000, 8,000 and 16,000 dimensions on
`60f5b648` (which has the new allowance) made 1,374 checks and 2,151 comparisons with the
sequential scan. It found no new failure class. Its 2 saved failures are the known class K4 (under
`proven.probes`, a LIMIT query can return fewer rows than qualify, as IVFFlat's can).

**README (round 21, objections 4 and 6; pg_proven `ef885dc`).** `proven.recall` can be set per
role, database or server (`ALTER ROLE app SET proven.recall = 0.95`), and its default is exact,
which an application moved from pgvector pays for until it sets it. A new paragraph, "Data at
rest, and what a delete leaves": the cache, mask and run files are outside the storage manager, so
storage-manager encryption (pg_tde, EDB TDE) does not cover them (encrypt the file system, or put
`proven.cache_dir` on an encrypted volume); a deleted row's codes stay in the cache until a whole
cache is written, in a replaced file for an hour, in run files until the next fold, and in the
pages until a rebuild; REINDEX CONCURRENTLY removes them.

**The whole once.py suite** on `60f5b648`: 230 of 231 checks passed. The one failure was X35 (e)'s
test, which bound a parameter in a utility statement that Postgres cannot type; the test now
writes the values into the EXECUTE text, and X35 passes in full on `a778dd5c` (X35 (a)'s check that
the 8 kB value is in TOAST was also wrong and now uses `pg_column_toast_chunk_id`). check.sql on
`a778dd5c`: exit 0 in 282 s, no check false. The whole suite on the final build is in chain37's run (P133).

Commits: pg_proven `110d995`, `ed7f504`, `ea3dca4`, `ef885dc`; open-search-bench `5d48e33`, `272edc6`, `c693016` and the log rows.

## P133. Round 21 continued: many clients under a memory limit, open scans' memory, the price of rows that only collide, and a Postgres bug (2026-12-15)

**Objection 3: memory-budget results with 4 and 8 clients (`lab/vec/qmem.py`, CLIENTS).** Each server in a memory
cgroup with the page cache dropped, as in P131; pg_proven `2b821a03` against Qdrant 1.20.3 with 1-bit quantization
on disk (io_uring) and with int8 codes in RAM. 30 s a point, after 300 warm-up queries.

| budget | clients | proven at recall 0.969 | Qdrant near it | proven at 0.994 | Qdrant at 0.980 |
|---|---|---|---|---|---|
| 1,024 MiB | 4 | 4,954 qps, p95 1.16 ms | int8 0.968: 1,494 qps, 4.43 ms; 1-bit 0.973: 1,292 qps, 5.12 ms | 3,760 qps, 1.56 ms | int8 987 qps, 6.61 ms |
| 1,024 MiB | 8 | 4,805 qps, 2.63 ms | int8 0.968: 1,757 qps, 7.76 ms; 1-bit 0.973: 1,710 qps, 7.90 ms | 3,123 qps, 4.12 ms | int8 1,192 qps, 10.87 ms |
| 512 MiB | 4 | 4,654 qps, 1.24 ms | 1-bit 0.973: 1,236 qps, 5.47 ms | 3,281 qps, 1.89 ms | 1-bit 946 qps, 7.03 ms |
| 512 MiB | 8 | 4,670 qps, 2.87 ms | 1-bit 0.973: 1,605 qps, 8.68 ms | 3,482 qps, 3.67 ms | 1-bit 1,198 qps, 10.75 ms |
| 384 MiB | 4 | 1,105 qps, p95 10.3, p99 20.4 ms | 1-bit 0.973: 577 qps, 10.2 / 11.7 ms; 0.959: 1,412 qps, 5.1 / 6.4 ms | 600 qps, 19.0 / 29.3 ms | 1-bit 571 qps, 10.6 / 12.7 ms |
| 384 MiB | 8 | 1,290 qps, 17.7 / 36.7 ms | 1-bit 0.973: 883 qps, 14.7 / 18.1 ms; 0.959: 1,755 qps, 7.9 / 10.1 ms | 837 qps, 27.5 / 49.7 ms | 1-bit 866 qps, 15.2 / 18.9 ms |

At 1,024 and 512 MiB the single-client result holds with 4 and 8 clients: proven serves 2.7 to 3.8 times the
queries a second at the same recall or more, with a third of the p95, and 0.994 where Qdrant tops out at 0.980.
int8 in RAM did not start below 1,024 MiB (P131). At 384 MiB it does not hold: proven still serves more queries
near 0.97 (1.3 to 1.9 times), but its p95 and p99 are up to twice Qdrant's, and Qdrant's setting at 0.959 serves
more than proven's lowest point (0.969). Exact search under the limit is not usable: 1.7 to 2.7 queries a second
at 512 MiB and 0.8 to 1.6 at 384 (108 and 100 at 1,024).

**C2 (round 21): not a fault.** The red team took the table pass (`drain`) to hand out proven's f64 distance with
`xs_recheckorderby` off, so that near-ties could come out in f64 order. It hands out the ORDER BY operator's own
value (`FunctionCall2Coll` on the scan key's function, `ScanState::pass`): pgvector's float4 distance.

**C3 (round 21): memory of a query over many partitions whose indexes have no segment.** An index created empty
keeps its rows as vectors in each backend's own memory until 10,000 rows (about 3 KB a row at 768 dimensions), and a
scan held them until it ended. A MergeAppend opens a scan of every partition at once, so `proven.delta_memory` held
only between queries. A scan now measures its rows when it is rescanned, keeps their bounds (24 bytes a row), and
lets go of the vectors, which the limit then frees (pg_proven `12a2922`). A first version measured at the first
search; a review found that a rescan of a MergeAppend whose scans' parameters did not change (a LATERAL join whose
outer rows give only the LIMIT) rescans every partition's scan before any searches, so it measures in `amrescan`.
once.py X36, 100 partitions of 2,000 rows of 768 dimensions, a new backend's ordered query over the parent:

| | before (`a778dd5c`) | after |
|---|---|---|
| rise while it runs, default limit (64 MB) | 596.5 MB | 79.9 MB |
| at `'16MB'` | 598.9 MB | 33.7 MB |
| a LATERAL join of 3 queries, default limit | 599.4 MB | 82.2 MB |

Every answer stayed the sequential scan's, and X36 (f) checks later searches at `proven.k = 1` (300 rows, and all
2,000 through a cursor). The cost: a LATERAL join that rescans each partition reads again, at each rescan, the
rows the limit let go of. X28 (f), 40 partitions at `'16MB'`, 4 queries: 3.95 times the index pages of a backend
at `'1GB'`, and the backend rose 0 MB while it ran (it held 247 MB before).

**The price of rows that only collide (round 21 follow-up).** frameworks.py with `meta` in the proven index
(pg_proven `a778dd5c`, P132) found the planner taking the proven scan for vecs's `meta @> '{"rare": 1}'`, which 10 of
Cohere 1M's rows match: 125 ms, where GIN and a sort took 0.4 ms. The scan was priced as reading the rows that
match; but rows whose signatures only collide pass it too (a few percent of the table for a one-scalar filter), and
the executor reads, checks and drops each. The planner now prices them (`chance_priced`, pg_proven `7fb32da`): from the cache's bit counts (`true_share`'s estimate, from a cache this backend has mapped; the planner
maps nothing) and the planner's own estimate of the rows that match, as heap pages an index scan reads. once.py X37
(50,000 rows, 6 scalars each, a GIN index beside the proven one): once the backend has mapped the cache, a filter
10 rows match is planned through GIN, one a quarter of the rows match through proven, both answering as the
sequential scan. A new backend's first plan is priced without it and still takes the proven scan. On the frameworks
table (library `11c76bd0`, a GIN `jsonb_path_ops` index beside the proven index on (embedding, meta)): the rare filter took 0.69 ms at the median exact and 0.52 ms at 0.95 (GIN's plan: 0.6 ms), but 218 ms at most, the first query of a new backend; `@>` at 1% kept the proven scan, 26.1 ms exact (GIN and a sort 13.4 ms) and 38.5 ms at 0.95 (24.2 ms in the run on `a778dd5c`, a change these plans do not explain and a second run did not check); at 25%, 30.8 ms exact and 2.5 ms at 0.95 (recall 0.974). The first plan's price is the gap left: a prior for a backend that has not mapped the cache is next.

**A Postgres 18.7 bug that X36 met.** X36 (e)'s reference (the same LATERAL join with index scans off) returned
wrong rows. Postgres planned it as Limit over Gather Merge over Sort over a Parallel Append, rescanned for each
outer row with that row's LIMIT. The rows the proven scan returned were the exact ones (they equal a plain
`ORDER BY ... LIMIT 20` by sequential scan and a numpy computation over the stored values); the reference left out
rows that were nearer than those it returned, and different ones on each run. With no extension loaded, a
partitioned table of 200,000 random floats, `SELECT ... FROM (VALUES (5), (10), (20), (50)) v(k) CROSS JOIN LATERAL
(SELECT id FROM p ORDER BY x LIMIT v.k)` with two parallel workers left out 1 of 20 rows and 18 of 50; with
`max_parallel_workers_per_gather = 0`, none. (It looks as if the workers keep the row bound of the first run while
the leader takes each new one.) The tests now compute such references without parallel workers. Not reported
upstream from here.

**Objection 6, the workers' role.** The red team took the rebuild worker to connect as the bootstrap superuser.
The worker that runs `REINDEX CONCURRENTLY` connects as the table's owner (`reindex.rs`), and the rebuild worker
runs user code (index expressions, `calibrate_with`) as the table's owner in a security-restricted operation with a
restricted search_path (`rebuild.rs`); the fold and preload workers run no user code. The README says so (Build,
Automatic rebuilds, proven_recalibrate).

Commits: pg_proven `12a2922`, `7fb32da`, `3213ca9`; open-search-bench `202b735` (ops.py incremental, not yet run) and the log rows.

## P134. Round 22, the release build's scorecard, two 4-hour soaks, incremental backups and many writers (2026-12-15)

**Round 22 (`research/vec/critics/05-round22.md`).** A red-team agent read the REPORT, the README and this
journal and ranked what a buyer would still say. What was done with each:

- B1 to B5, overclaims: fixed in the README (pg_proven `fb54750`: tested on Postgres 18.7; 17 last at `56e6926`;
  pgvector 0.8.x) and the REPORT (open-search-bench `af8cdf1`: the 10M HNSW result is one graph; proven was tuned
  by hand at 10M and under memory budgets too; no test adds machines; Kubernetes, Barman and pgBackRest not
  tested, and incremental backups queued, not run).
- C5, mixed CPU fleets: answered from the code. The kernel's `fma()` is fused only in a build with the `fma`
  target feature, and our builds use the default x86-64 target. The SIMD paths add in `dot_f32`'s order. So one
  build makes the same cache bytes on any x86 CPU (README, pg_proven `13f4232`). Not run on two CPUs.
- C4, `cache_dir` across pg_rewind and PITR: once.py F2 already runs pg_rewind with `cache_dir` set, and masks
  are named with a nonce, so a rewound node cannot take another timeline's mask for its own. PITR with
  `cache_dir` is not tested.
- C3, approximate answers within one snapshot: documented (README: page approximate results by keyset over an
  exact sort, or run them at `proven.recall = 1`; pg_proven `c81b675`).
- A6, monitoring: `proven_files()` (below).
- A9, the maintenance window: README recipe with `proven.reindex_growth = 0` (pg_proven `c81b675`).
- A3, A8 and C1 at 4M or 10M rows: not possible on this machine's free disk (7.5 GB).

**The release build's scorecard (round 21, objections 1 and 4: "no numbers on the build you would ship"; "exact
does not scale").** conns.py on pg-fold's `cohere_1m_s` (halfvec, 1M rows, one table with a proven, an HNSW and a
VectorChord index), pg_proven `11c76bd0`, Postgres's pgbench with 1, 4, 8 and 64 clients, 30 s a point, the three
engines in turn. Recall of the true 10 measured on 1,000 queries at each setting.

| setting (recall) | 1 client | 4 | 8 | 64 (p99) |
|---|---|---|---|---|
| proven 0.95 (0.971) | 1,273 qps | 5,852 | 5,317 | 4,746 (34 ms) |
| HNSW ef_search 80 (0.967) | 298 | 1,251 | 1,204 | 935 (248 ms) |
| VectorChord 40 probes (0.932) | 369 | 1,753 | 1,506 | 1,277 (129 ms) |
| proven 0.99 (0.995) | 932 | 3,934 | 3,699 | 3,041 (53 ms) |
| HNSW ef_search 300 (0.991) | 105 | 441 | 442 | 383 (419 ms) |
| VectorChord 120 probes (0.979) | 148 | 595 | 525 | 510 (248 ms) |
| proven exact (0.9997) | 22 | 80 | 85 | 88 (1,300 ms) |

On the build we would ship, proven serves 4.3 to 5.1 times HNSW's queries a second near 0.97 and 7.9 to 8.9 times
near 0.99, with a lower p99 at every client count. Exact search does not scale with clients: 22 queries a second
alone, 88 at most, a p99 of 1.3 s at 64. That is the cost of reading every list, and why the README's advice for
a service is a recall target. (The exact median, 43.5 ms here on halfvec, has been 40 to 46 ms since 12-14; a
quick check gave 20 ms on the float4 index `cohere_1m_proven`. Task 205: not yet explained.)

**The 4-hour soak filled the disk (round 21, objection 2).** soak.py on pg-sb (library `11c76bd0`): a primary and a
streaming standby, 200,000 rows to start, 150 rows changed a second (inserts, deletes, updates), autovacuum on, 10
exact queries checked on each node every 120 s and readers on both all the while. It kept `wal_keep_size` and
`max_wal_size` at 2 GB on each node (the script's default), and the disk filled at 1.6 hours (7.5 GB free at the
start). Up to then:

| | primary | standby |
|---|---|---|
| checks against exact (10 queries each) | 47, 0 differ | 47, 0 differ |
| queries served by the readers | 5.0 million | 4.1 million |
| median latency (median of checks; worst check) | 0.97 ms; 1.07 | 1.19 ms; 1.50 |
| worst p99 of a check | 4.6 ms | 6.2 ms |
| recall at `proven.recall` 0.95 (mean; worst check of 10 queries) | 0.949; 0.85 | 0.949; 0.84 |
| most memory of its own a backend held | 14 MB | 121 MB |

32 folds; 0 client errors; 0 panics until the disk was full. Then, in order: the standby's fold-forward failed
with "No space left on device" (twice) and the standby kept answering from the cache it had (0 differ); the primary's fold worker refused to
write a cache it had no room for ("it needs about 307 MB, and the disk has 280 MB free"); and Postgres's WAL writer
stopped the primary with a PANIC on a full `pg_wal`, as Postgres does. soak.py now ends the soak early, with a line
that says so, below `MIN_FREE_MB` (open-search-bench `1bb4868`).

**The soak again, 4 hours to the end (soak43).** The same script on library `c8d9b50e` (pg_proven `fa58dd7`: the
scorecard's build with the planner's prior and `proven_files()`), with `wal_keep_size`
128 MB, `max_wal_size` 384 MB, 150,000 rows to start and 120 rows changed a second. It ran the full 4 hours
(14,436 s) and did not stop early. Free disk went from 5.9 GB to 3.6 GB at its lowest and stayed above 3.5 GB.

| | primary | standby |
|---|---|---|
| checks against exact (10 queries each) | 117, 0 differ | 117, 0 differ |
| queries served by the readers | 12.0 million | 10.1 million |
| median latency (median of checks; worst check) | 1.03 ms; 1.25 | 1.21 ms; 1.64 |
| worst p99 of a check | 5.3 ms | 6.7 ms |
| recall at `proven.recall` 0.95 (mean; worst check of 10 queries) | 0.961; 0.87 | 0.961; 0.87 |
| most memory of its own a backend held | 14 MB | 19 MB |
| panics; errors in the server log | 0; 1 | 0; 0 |

1,732,875 rows changed; the table grew to 498,351 rows. 59 folds, and the rebuild worker rebuilt the index twice
when it outgrew its lists (at 1.05 h, 143 MB of index pages; at 3.3 h, 289 MB). Replication lag at each check: 0
MB. At the end, 100 exact queries on each node: 0 differ, recall 0.966 on both, no invalid index. The one error
was "deadlock detected" between the soak's two writers at its second minute: each deletes and updates rows it
picks at random, so two can lock the same rows in opposite order. Postgres cancelled one transaction, and the
writer rolled it back and went on. That is the workload's fault, not the index's. Limits: one machine with 4 cores; 4
hours, not days; 10 queries a check at 0.95 (27 and 28 of the 117 checks below 0.95 on the primary and the standby, lowest 0.87); no HNSW or VectorChord
soak to compare.

**A new backend's first plan for a rare jsonb filter (P133's gap).** Where a backend has not mapped the cache, the
planner has no bit counts and priced the rows that only collide at 0. It now uses a prior: each row's signature
with 10 of its 64 bits set, each bit as common as any other, so 2.2% of the rows pass a mask of 2 bits by chance
and 0.03% one of 4 (`chance_prior`, pg_proven `ec87bd3`). once.py X37 (a) now requires that a new backend's first
plan for the rare filter is not the proven scan; it passes, with X35, X19, X36 and P3/P4. frameworks.py on the
same table, library `c8d9b50e`: `meta @> '{"rare": 1}'` took GIN at 0.52 ms median and 0.8 ms at most, the first
query of each new backend included (218 ms before). The 1% and 25% filters kept the proven scan: 24.1 ms and
25.0 ms exact, 21.5 ms and 2.2 ms at 0.95 (GIN and a sort: 12.1 ms for the 1% filter).

**Monitoring the files (round 22, A6).** `proven_files()` lists every file pg_proven keeps for the current
database's indexes: oid, kind, bytes, whether the index still has it, and the path (relative to the data
directory, or absolute under `proven.cache_dir`). Only `pg_monitor` and superusers may run it (pg_proven
`fa58dd7`, README `47baec1`). once.py X38: the listing equals the files on disk; after DROP INDEX no file of the
dropped index is listed as kept; a role without `pg_monitor` is refused. A first run failed X38 (a): the test
compared absolute paths with the function's relative ones. The fix was in the test.

**Incremental backups and PITR across folds (round 21, objection 9; ops.py `incremental`, library `11c76bd0`).**
Ubuntu's pgBackRest (2.50) predates Postgres 18, so this uses Postgres's own `pg_basebackup --incremental` and
`pg_combinebackup`, with `summarize_wal` on. 100,000 rows of Cohere; a full backup and two incremental ones, each
taken while three writers insert, update and delete, a fold every 2 s and a VACUUM every 8 s (7, 7 and 10 folds
during the three backups; 49,425 transactions, 0 errors). The incremental backups took 128 and 221 MiB against
the full backup's 582 MiB: an incremental backup copies each cache file whole, as it is not a relation file.
pg_combinebackup took 0.5 and 0.6 s. Each restore was checked row by row against the writers' logs, exact, and
then took writes on its new timeline:

| restore | rows | missing / extra | cache on the restored node |
|---|---|---|---|
| chain to the first incremental, restore point between the two | 118,327 | 0 / 0 | fold 9 from the backup, folded forward to fold 23 in 1.0 s, table not read |
| chain to the second, restore point after it | 124,253 | 0 / 0 | fold 23 folded forward to 41 in 0.8 s |
| LSN 5 s after a REINDEX CONCURRENTLY | 126,640 | 0 / 0 | no cache of the new build in the backup: made from the table in 2.2 s; the first query (0.23 s) read the table |
| end of the archive | 126,640 | 0 / 0 | the same, then folded |

All 5 pass. Barman and pgBackRest themselves were not tested.

**Many writers (round 21, objection 11: "your index has one write lock").** writes.py on pg-sb (library `c8d9b50e`):
200,000 Cohere rows, then 90 s of inserts, one row a transaction, from 1, 4, 8 and 16 writers while one client
queries; proven and VectorChord in turn; each insert's wait event sampled every 10 ms.

| writers | proven rows/s | VectorChord rows/s | proven insert p99 / max | VectorChord p99 / max | proven query p50 / p99 during | VectorChord |
|---|---|---|---|---|---|---|
| 1 | 1,893 | 2,402 | 1.43 / 120 ms | 1.17 / 40 ms | 1.04 / 2.3 ms | 2.11 / 4.0 ms |
| 4 | 3,856 | 5,112 | 3.42 / 348 ms | 2.44 / 82 ms | | |
| 8 | 4,723 | 6,129 | 5.09 / 472 ms | 3.73 / 125 ms | | |
| 16 | 5,019 | 7,363 | 10.35 / 303 ms | 6.10 / 160 ms | 3.06 / 13.1 ms (max 254) | 4.60 / 10.2 ms (max 23) |

Where the inserts waited (share of samples, 16 writers): proven on Postgres's WAL write lock (`LWLock:WALWrite`)
65%, CPU 17%, WAL fsync 9%, page content locks (`LWLock:BufferContent`) 5%; VectorChord 63%, 21%, 11% and less
than 1%. At 4 and 8 writers the shares are alike. So no lock of the index holds the writers back: both wait on
the WAL, and proven's rate grows 2.7 times from 1 to 16 writers (VectorChord 3.1 times). But VectorChord inserts
27% to 47% more rows a second, with fewer slow inserts (16 over 100 ms at 16 writers against proven's 64). At
one writer, where nothing contends, the gap is CPU per insert (median 0.48 ms against 0.37). proven's queries
during the inserts had a lower median at every count, and a higher p99 and maximum at 16 writers.

Not yet run on this build, and written up in P135: the power-cut test, the whole once.py suite, the fuzzer,
Patroni, and Postgres 17.

Commits: pg_proven `fb54750`, `13f4232`, `c81b675`, `ec87bd3`, `fa58dd7`, `47baec1`, `cc9c6fe`; open-search-bench
`af8cdf1` (round 22's report), `1bb4868` (soak.py's disk guard), `d80fa50` (patroni.py, not yet run) and the log
rows.

## P135. Power cuts, the suite and the fuzzer on fa58dd7; round 23's fixes; Patroni; Postgres 17 again (2026-12-15 and 16)

**40 power cuts (powercut43; `lab/vec/powercut.py`, library `c8d9b50e`, pg_proven `fa58dd7`).** The method is
P108's: the data directory on a FUSE layer that keeps written data in memory until its file is synced; two
writers, a maintainer (VACUUM, fold, CHECKPOINT, ANALYZE, now and then REINDEX CONCURRENTLY) and a reader; every
server process killed at a random moment from 2 to 20 s; then the layer drops what was not synced (all of it,
or half at random; in strict mode it also undoes directory changes no fsync made durable), and the server
recovers from the WAL. 40 cycles with fsync on, 10 of each mode:

| | 40 cycles, fsync on |
|---|---|
| transactions committed; rows changed | 31,666; 1,583,300 |
| pages dropped at the cuts (of them, cache and mask pages) | 768,989 (174,404, in 33 cycles) |
| committed changes lost; rows back that never committed | 0; 0 |
| exact queries after recovery that differ (30 a cycle) | 0 |
| `proven_verify` (cache file sound, exact answers right) | 40 of 40 |
| PANIC or ERROR in the log after the restart | 0 |
| recovery time, median; most | 4.0 s; 24.5 s |

In 6 cycles a backend found a cache file damaged by the cut (its checksum failed), dropped it and went on
from the pages and the table, as the README says. In 18 cycles a REINDEX CONCURRENTLY cut short left an
invalid index, as it does for any index type; the script drops it. The control cycle, with fsync off, lost
38,710 WAL pages and Postgres did not start again ("could not read file pg_logical/replorigin_checkpoint"): the
layer drops what Postgres did not sync, so the 40 passes are not because nothing was lost.

**The whole suite (testall5).** `tests/once.py`, all 116 tests, on the same library: 244 checks passed, 0
failed, in 45 minutes.

**The fuzzer, 30 minutes (fuzz-t5, seed 2112152).** 709 tables. Exact mode: 27,772 checks, 1 flagged and 0 wrong.
The one flagged was the fuzzer's own error. A `WITH TIES` query under a zero query vector (cosine: every distance
NaN) gave 63 rows through the index and 65 by the sequential scan; the judge compared the index's rows with the
first 63 of the oracle's, in the oracle's order, and the oracle had put two rows with zero vectors, which the index
does not hold (README), among them. Replayed on its own cluster: the two rows have norm 0, and the index's 63 rows
are the oracle's 65 less those two. The judge now compares rows of NaN distance as a subset (`tests/fuzz.py`).
Approximate modes: 32 short results at a fixed number of lists or at `proven.recall` 0.9, all of the known classes
K1 and K4 (P96: a row in a list the search did not read is left out; each row returned was right and in order).

**Red team round 23 (`research/vec/critics/06-round23.md`).** A sub-agent read REPORT, the README, once.py's 116
test docstrings, the fuzzer and the Postgres 18.7 source, as a competitor's sales engineer, for objections no
round had raised. It ran nothing. Its first item was a wrong answer, and it was right.

*A1: a count or DELETE by a filter column alone skipped rows (fixed).* Without an ORDER BY by distance the index
answers only a `==>` query on its first column; amcostestimate prices any other such path at 1e12 and, on
Postgres 18, marks it disabled twice. But Postgres 18.7's `cost_bitmap_heap_scan` sets a bitmap heap path's
disabled count from `enable_bitmapscan` alone (costsize.c:1112), dropping its index path's. So with
`enable_seqscan = off`, which pgvector's notes suggest for checking index use and which our own tests set, the
proven bitmap beat the disabled sequential scan at any cost, for a query whose only indexable quals are on filter
columns. Its bitmap held only the rows the index has, and the index does not hold rows with a NULL vector or,
under cosine, a zero vector. On the old library (c8d9b50e) once.py X42 counted 312 of a tenant's 400 rows
through the index: the 88 missing were its 57 NULL and 31 zero vectors, the number the red team predicted from
the code. A `DELETE ... WHERE tenant = 3`, or a foreign key's `ON DELETE CASCADE`, would leave them behind. Now a
scan with no ORDER BY and no `==>` query hands the executor every page of the table, lossy, and the executor
checks each row, as a sequential scan would; under SERIALIZABLE it also locks the table. It still reads and checks
its own rows first, so damage to them is found as before. An index scan in that state raises an error rather than
leave rows out (it is never planned). X42 on the new build: the count, the DELETE and the cascade (its query seen
through the index by auto_explain) all match a sequential scan; two serializable transactions that count one tenant
each and insert a NULL-vector row into the other's cannot both commit; a partial index scanned with no key and an
index with no row count right. V8 and V9 changed with it: without read checks, their bitmap count is now right too.
A partial index's scan with no key also gave Rust a slice from a NULL pointer (`keyData`); that is guarded.

*A2: after a restart, each backend that maps a cache reads it whole, and that read did not answer a cancel.* Every
other whole-file read checked for interrupts every 32 MB; this one did not. It does now (X43: a query with
`statement_timeout` 300 ms held in that read is cancelled at 0.31 s, and `pg_cancel_backend` cancels another at
once; on the old library neither happened). Backends that map the file at the same time still each read it: the
README says so; not merged into one read yet.

*A5: idle connections keep removed cache files on disk, unseen.* A backend lets go of an index's replaced cache at
its next search of that index. `proven_files()` now lists each removed file a process of the server still maps, as
`removed, still mapped`, with the processes (X45). The README says a pooler's idle timeout or
`idle_session_timeout` bounds it.

*A6: a binary-compatible ALTER COLUMN TYPE on a filter column (fixed).* Postgres drops the index and makes it again
under a new oid that keeps the old file and skips the build. Caches are named by oid, so X44 found both nodes making
the cache again from the table (exact, but a table pass on every node: minutes at 10M rows). Now a cache of a gone
oid stays while a proven index has its tablespace and file number, and the new index folds it forward to its own
name and removes it, as it already did for a file from before SET TABLESPACE; the random build number keeps a cache
of another build from being taken. X44 now requires it: both nodes fold forward, neither reads the table, exact.
X3, X4, X38, X45, F2, F4, P1, P2, P5, R1 and X25 pass with it.

*A10: the fuzzer asked only ordered queries.* It has two more forms, `filter_only` (count and sum of ids by the filter
columns alone) and `filter_dml` (a DELETE by them in a savepoint, rolled back), compared exactly in every mode.

*A3, A4, A9, A11 and the overclaims.* REPORT now says where the pass over the table does not run (expression and
partial indexes, parallel plans), that an inner-product index refuses longer rows (also during the REINDEX that
fixes it), that enums, ranges and PostGIS types go to the executor, and corrects four overclaims (B1 the writers'
wait events, B2 exact search on the release build, B3 errors after an empty index grows, B5). The README says an
ordered scan with a NULL query vector returns no rows, where a sequential scan and pgvector's HNSW return rows
with a NULL distance (A11, not changed). A7 (a recovery conflict during the table pass on a standby ends the
session) and A8 (the automatic REINDEX against migrations with a short `lock_timeout`) are documented, not tested.

**The build with these fixes and round 22's (chain45).** 19 of 20 passed: X42 to X45, V4, V6, V8 to V11, X38, P3,
P4, A10, A11. X39 failed at its first call: `proven_measure_recall` took `target real`, and Postgres has no implicit
cast from the `double precision` a client such as psycopg sends for a float, so the call found no function. A user
calling it from Python would have met the same error. It now takes `float8` (compared as `real`, `proven.recall`'s
type).


**Recall measured online (round 22, A7: "nothing measures recall online"): `proven_measure_recall`.** A new
plpgsql function. It takes an index, a target and an array of queries (a sample of the application's own). For
each query it runs the exact search and the search at the target. It returns the mean share of the true k nearest
found, a lower bound at about 97.5% confidence (proven_calibrate's margin), the worst query's share, the number of
queries below the target, and the mean time of each search. It stores nothing. It is meant for a pg_cron job that
writes into a table, so that a recall objective has a number to alert on.

A sub-agent reviewed the function before it was built, as a competitor's engineer would. It found one serious fault
and several small ones. All were fixed before the first build:

- Serious: the function ran an index's expression and predicate, and the table's row security policies, with the
  caller's rights. A tenant who owns a table could put a function in an index expression, and a superuser's pg_cron
  job would then run it as superuser (the class of CVE-2022-1552). proven_calibrate already refused this; the new
  function did not. Now only the table's owner may measure an index on an expression or with a predicate, and a
  role without BYPASSRLS may not measure an index on a table with row security unless it owns the table.
- The bound left out calibrate's skew term. For 30 queries, 27 at 1.0 and 3 at 0.5, it gave 0.894 where
  calibrate's margin gives 0.874. Now it uses the same formula, with a NOTICE below 100 queries.
- A row at the same distance as the k-th true row, but another row, counted as a miss (a tie; with Hamming distances,
  almost every query has one). The two searches also took separate snapshots under READ COMMITTED, so a row updated
  or inserted between them counted as a miss. Now a returned row counts as found if it is one of the true nearest or
  if it is as near as the k-th of them. The README asks for a REPEATABLE READ transaction.
- `below` compared a float8 share with a real target: 8 of 10 counted as below 0.8. Now both are real.
- No `ONLY`: on a table with inheritance children, the query read the children too. proven_calibrate had the same
  fault. Both now read `FROM ONLY`.
- A NULL first query broke the plan check; NULL queries are now skipped (in proven_calibrate too, where a NULL query
  returned any 10 rows and counted them).
- `SET proven.k = 0` in the function's header; an index of vector sets is refused, as in calibrate.
- `proven_files()`: a read error on a directory gave no rows and no warning (now a warning), and a running build's
  temporary file showed `kept = false`, which the README says means "the next sweep removes it" (now `kept` says
  whether the process writing it still runs).
- Not changed: the planner's prior assumes 10 bits a row. Where rows set fewer bits (one tag sets 2), it prices too
  many collisions, and a new backend can choose GIN and a sort where the proven scan would be faster, until a scan
  maps the cache. The README now says so.

X39 tests the function: its mean equals the test's own count, target 1 gives 1, it refuses bad input, it still
equals the test's count after 8,000 inserts, and the refusals of the review's first fault hold for a non-owner
superuser and a role without BYPASSRLS, while the owner and a superuser (on row security) may measure. On the build of chain45b all five parts
pass: the mean 0.9217 equals the test's own count, the bound 0.8825, worst query 0.40, 10 of 60 queries below 0.9.
(chain45's first run failed at its first call: see above.)


**Right to erasure (round 22, A5: "a deleted row's codes stay in your files"): `proven.erase_removed`.** By
default, VACUUM writes a mask that hides removed rows (a few hundred KB, not the whole cache), so their codes
stay in the cache file until a fold writes it anew; the file a fold replaced stays for an hour; and a removed row
that was added after the build keeps its record in the index pages until a REINDEX. A new setting, off by default
and set on every node, makes VACUUM take them out at once: it writes the whole cache without the removed rows (a
mask only where there is no room for a whole cache, with a warning), removes the file it replaced at once, and
zeroes the removed records in the pages after their ctids, those of rows removed earlier included (a generic WAL
record, which standbys replay). A standby with the setting folds forward to a whole file, not a mask. What stays:
a built row's ctid, the keyed hash of its vector and its filter values in the pages until a REINDEX (format 5 keeps
no codes there); old page images in WAL and backups; the blocks of removed files until the file system reuses them;
and the table's own dead tuples. The cost: each VACUUM that removes rows writes the whole cache, as a fold does.

X40 tests it on a primary and a standby: 20,000 rows built under an index with a bigint filter column of random
values, 2,000 added after; the index's files and pages searched for each row's value as 8 bytes. With the setting
off, the 600 removed rows' values are found (so the test can see them); with it on, after two more deletes, none
of the 1,200 values is in either node's files and none of the later rows' values is in either node's pages, each
node keeps one cache file and no mask, live rows' values are still found, and both answer exactly. A part (g) does
the same for an index built empty, whose pages hold its rows as vectors. On the erase build all
seven parts pass: with the setting off 600 of 600 removed rows' values are found; with it on 0 in either node's
files and pages, one cache file and no mask on each node, 50 and 50 live rows found, exact; and the same for an
index built empty. Its first two runs failed in the test, not in the index: once a temporary file vanished between
the test's listing and its read, and twice the standby lost the WAL segment it was streaming when the test
checkpointed right after a VACUUM (no slot, `wal_keep_size` 0; the setting was still off). The test now passes over
vanished files and keeps 512 MB of WAL.

A sub-agent reviewed the change before it was built. What it found, and what was done:

- With the setting on and the disk short, a VACUUM that removed no indexed rows (only rows with a NULL vector, or
  rows outside a partial index) took the whole-cache path to clear an old mask, found no room, and failed with a
  disk-full error, at every autovacuum. Fixed: that path is taken only where there is room.
- Indexes built empty were left out of the zeroing (their records hold vectors), and the README did not say so.
  Every reader checks for a removed record before it reads the rest, so they are now zeroed too. An index built
  empty that later grew a segment leaves its first rows' pages unused, with the vectors in them, until a REINDEX:
  the README now says so.
- On a standby, scans took the mask over the older file through the path that accepts masks, and asked the rebuild
  worker for a whole file only when they found no cache. If no worker slot was free, the older file stayed for the
  whole fold, and backends that had mapped the mask kept it after the whole file came. Fixed: a backend that finds
  such a mask asks the worker once a fold, and drops the mask once the fold's own file exists.
- The README promised a mask on no room in every case. A `codes_in_pages` index, or one with many masks in a row,
  fails the VACUUM instead; and with no replaced file kept, a base backup taken across such a VACUUM may hold no
  cache. The README now says both.
- After a damaged source file, the standby's fallback masked the damaged file. Fixed: the fallback skips that case.
- A comment said a reader never sees a zeroed record that is not marked removed. A reader that reads a record across
  two pages can; the row is dead to every snapshot that reads it, so no wrong rows come of it. The comment is fixed.
- X40 searches only the 8-byte filter values, not the codes or vectors around them, which the same zeroing covers.
  Part (c) does not reach the new standby branch (the fold moved past unfolded rows, so the standby writes a whole
  file anyway); part (f) does. The docstring says so.

**PITR with `proven.cache_dir` (round 22, C4).** A cache in `cache_dir` is outside the data directory, so a base
backup holds none, and a restore in place (the same data directory, so the same cluster directory under
`cache_dir`) finds the files the old timeline made after the restore point. once.py X41: a base backup; a fold;
a named restore point; then on the old timeline a VACUUM that removes 2,000 rows (a mask), another fold (a file of
fold 3, kept with the file of fold 1 for `proven.replaced_cache_keep`), and a REINDEX CONCURRENTLY of a second
index; the restore in place to the restore point. The restored node took the index's cache from its own fold-1
file, at the restore point's nonce, with no table read, used neither later file, was exact, and found through the
index, by their own vectors, the rows deleted after the restore point. On its new timeline a VACUUM and a fold that
reached fold numbers 2 and 3 drew other nonces than the old timeline's, and a REINDEX CONCURRENTLY of the second
index got the same oid as the old timeline's REINDEX (the oid counter was back) but another build number; exact
after each. The first runs of X41 failed in the test: its stop of the node did not check pg_ctl's result, and the
restored directory held the old socket's lock file, copied by the backup; and the first version's REINDEX of the
same index had removed the later files it meant to leave. All three are fixed in the test.

**Patroni (round 22, A1; `lab/vec/patroni.py`, library `c8d9b50e`).** Patroni 4.1.6 with one etcd 3.5.17, two Postgres
18.7 nodes on loopback addresses, `synchronous_mode` on, `use_pg_rewind`, ttl 20 s; 100,000 Cohere rows with a proven
index; writers inserting, updating and deleting, and readers on both nodes, through each act. Each act was checked
row by row against the writers' log of acknowledged commits, and with exact queries on every node.

| act | leader after | writes and queries stopped for | transactions | acknowledged and lost | exact after (new leader; the other node) |
|---|---|---|---|---|---|
| `patronictl switchover` | in 0.0 s | 2.9 s; 2.4 s | 2,688 | 0 | 100 of 100; 50 of 50 |
| leader killed (Patroni and postmaster, SIGKILL) | in 19.5 s (the ttl) | 19.8 s; 19.7 s | 3,463 | 0 | 100 of 100 |
| the killed node started again | follows in 4.0 s | | | | 50 of 50, same rows |
| failback (`switchover` back) | in 0.0 s | 3.2 s; 2.5 s | 2,673 | 0 | 100 of 100; 50 of 50 |

After each act the first answers on the new leader took 4 to 16 ms, and none over 50 ms. The nodes folded their
caches forward from the WAL ("without reading the table") and no node read the table to make a cache. The killed
leader rejoined without pg_rewind: in synchronous mode it had no WAL the new leader lacked, so Patroni did not rewind
it. The script expected a rewind and counted that as a failure; it now records whether one ran (once.py F2 runs
pg_rewind with proven caches). Making the replica took 347 s: Patroni's log shows its pg_basebackup running
for 342 s, for about 400 MB over loopback. That is most likely the backup waiting for a spread checkpoint, the
default (not checked); `checkpoint: fast` in Patroni's basebackup options would avoid it. One machine, two nodes,
loopback addresses; no Kubernetes operator.

**The gate on the combined code (chain52, pg_proven 94c3c74: round 23's fixes, measure_recall, erase_removed, the A6
takeover, the Postgres 17 build fix).** The whole `tests/once.py` on Postgres 18.7, now 122 tests: 263 checks
passed, 0 failed, in 51 minutes. That library (`6a5b42ff`) was installed in every Postgres build of the benchmarks.

**Postgres 17 (round 22, B1).** The README said that the code was tested on 18.7 and last tested on 17 at 56e6926.
Building the current code for 17.12 failed: `vacuum_delay_point` takes an argument only since Postgres 18, and the
pass over the table's dead line pointers gave it one. The call now depends on the version (pg_proven `94c3c74`).
The whole `tests/once.py` on 17.12 then gave 244 checks passed and 11 failed. None of the 11 was a wrong answer
from the index:

- P3/P4 starts the old 0.2.0 library, which was built for Postgres 18 only, so the node did not start. The test
  runner then destroyed every node, including the shared "big" node that P5, F4 and B1 use, but `big()` still
  returned the destroyed node. P5, F4 and B1 failed with "connection refused". Rerun alone on 17, P1/P2, P5, F4
  and B1 pass (11 checks, 0 failed). Now P3/P4 prints a SKIP line when the old library and the server differ in
  major version, and the runner makes the shared node again after a test raises.
- V8, V9, V10, V11 and X25 (i) read a damaged cache through a filter-only bitmap scan (a count `WHERE cat = 3`
  with no ORDER BY). On Postgres 17 the planner never takes that scan. Its path costs 1e12, more than a disabled
  sequential scan (1e10). Postgres 18 counts disabled nodes before cost, so the scan is reachable there (round 23,
  A1). The counts on 17 were right; only the plan checks failed. On 17 these tests now check the counts' answers
  and that the plan is not the index's, and they find the damage by exact searches through the index. On 17, V9's
  checked cases all warn and answer right (0 of 20 differ), and its controls without read checks give 16, 16 and
  20 of 20 searches wrong, and 8 of 12 `==>` queries wrong. So the damage reaches those scans.
- X16's two `UNION ALL` forms (`SELECT * FROM ((pinned rows) UNION ALL (nearest under a rare filter)) u LIMIT n`)
  differed from the sequential scan in 10 of 10 searches, and their pass over the table did not run. On 17, with
  `enable_seqscan = off`, the planner puts these forms under a Gather with a Parallel Append, and the Parallel
  Append returned the index branch's rows first. A `UNION ALL` with no ORDER BY sets no order between its branches,
  so both orders are right. A parallel worker ran the index branch, and the pass never runs in a worker. The forms
  now run with `max_parallel_workers_per_gather = 0`. A new form runs the same query under a Parallel Append on
  purpose and checks each branch: the index branch's rows are the first rows of the sequential scan, in order, the
  other rows are the first pinned rows, there are 8 rows in all, and no pass runs. X16 passes on 17.12 and 18.7,
  and both reach the Parallel Append plan.

**The whole suite on 17.12 at ffeab06**, with these test changes and enum filter columns: 260 checks passed, 0
failed, 1 skipped (P3/P4), in 42 minutes, library `647d9dd6` built with `--features pg17`. The README's install
section and REPORT's "It runs only on the newest Postgres" row now say so.

**Enum filter columns (round 23, A9; pg_proven `a1b44d7`).** An enum column can now be a filter column. The
operator class `enum_ops` is the default for `anyenum`. The scan hashes each label with the type's extended hash
function, as it does for `uuid` and `text`, so `=`, `IN` and `= ANY` become index conditions; `<>`, ranges and
`IS NULL` stay with the executor. once.py X46 checks five forms of WHERE against a sequential scan, after updates
and after `ALTER TYPE ... ADD VALUE`: 20 searches each, 0 differ, and the first three are index conditions. P3/P4
(the operator classes after `ALTER EXTENSION UPDATE` equal a fresh install's), X35 and X42 pass with it (12 checks,
0 failed).

**The gate on ffeab06 (round 23's fixes, enum filter columns, the Postgres 17 test changes).** The whole
`tests/once.py` on Postgres 18.7, 123 tests: 264 checks passed, 0 failed, in 48 minutes. That library
(`11c88f9b`) is now installed in every Postgres build of the benchmarks.

Commits: pg_proven `ad27898` (round 23's A1, A2, A5, measure_recall, fuzzer forms), `7904d6f` (erase_removed, X40,
X41), `df5e360` (A6), `94c3c74` (Postgres 17 build), `ba410b3` (X16), `005e30f` (V8 to V11, X25 on 17), `a1b44d7`
(enum filter columns), `ffeab06` (P3/P4 skip, the shared node); open-search-bench `c59c2bf`, `672b84a`, `f85a7d0`,
`311f6c5`, `444cbcc`, `0741339` and the log rows.

## P136. Red team round 24, and the rest of round 23: first reads after a restart, one-transaction loads, standby conflicts, drains for every index shape, rebuild workers (2026-12-16)

**Red team round 24 (`research/vec/critics/07-round24.md`).** A sub-agent read the README, the code, once.py,
REPORT and rounds 21 to 23, ran nothing, and ranked seven objections by harm. Three were outages or wrong results
that it found in the code: A1, round 23's own fix for the first read made it stoppable but kept nothing of a
cancelled read, so under a `statement_timeout` shorter than the read (about 2 s at 10M rows) no query after a
restart could finish it; A2, a load in the transaction that created or truncated the index left every row as a
vector, and the fold worker then held all of them to make the segment (15.5 GB at 5M rows of 768 dimensions); A5,
my first fix for round 23's A7 ran the standby's pass without a subtransaction, so a qual's error ended a query on
a standby that the primary answered. It also listed eight overclaims, now corrected in REPORT and the README
(below). This entry records the fixes for those three, for A6 (rebuild workers took every background worker slot),
and for round 23's A2, A3 and A7, all in pg_proven branch `a2`.

**What changed, and the test of each (once.py on Postgres 18.7, library `ecef7904`; "before" is the same test on
the gate's library `11c88f9b`).**

| | before | after |
|---|---|---|
| X47, round 23 A2: 12 backends search at once after a restart, the first reader held at its first tick | each read the cache file whole: 12 reads, 0 waits | 1 read, 11 waited for its note; a waiter with `statement_timeout` 300 ms cancelled in 0.30 s; the reader cancelled, a waiter took its place; the same after a SIGKILL reinit (1 read, 7 waits); all exact |
| X48, round 23 A7 and round 24 A5: a standby with `hot_standby_feedback` off and `max_standby_streaming_delay` 0, 40 s of searches that drain while the primary updates and vacuums | 107 connections lost to recovery conflicts (FATAL inside the pass's subtransaction), 6 queries cancelled | 0 lost, 119 cancelled (the control, a sequential scan: 0 lost, 146 cancelled); a qual's error on the farthest row gives the primary's 5 rows on the standby too |
| X49, round 23 A3: drains on an index on `(e::halfvec(32))` and a partial index `WHERE coll = 3` | 0 passes: both shapes handed out every row | 10 passes in each of the four cases (two shapes, under a filter that keeps no row and one that keeps 3 or 6); the partial index gave rows of its own collection only, though the filter alone keeps 3 of another; all as a sequential scan |
| X50, round 24 A1: a 75 MB cache, the first reader held at its second tick (32 MB) | a read had no progress to keep: a cancelled read started again from its first byte (the test's hold, at the second tick, does not exist there) | the reader cancelled, the waiter went on from its 32 MB, 1 whole read; a waiter that saw no progress for 10.0 s read the file itself, from the same 32 MB; all exact |
| X51, round 24 A2: 60,000 rows of 384 dimensions loaded in the transaction that created the index (89 MB of vectors), and again after `TRUNCATE` in one transaction | each searching backend grew by 89.9 MB (it read every vector), the fold worker made the segment from all the vectors in memory, and the index file stayed at 91 MB | searches read the table (the backend grew 0.6 MB), the rebuild worker rebuilt the index in 2.2 s at the commit, its file from 89 MB to 1 MB, no segment made from the vectors; exact |
| X52, round 24 A6: 6 indexes whose caches were removed while the server was down | 3 rebuild workers at once on these small indexes (one an index, up to every free slot) | at most 2 rebuild workers at once (`proven.max_rebuild_workers`), all 6 caches back in 0.9 s, exact |

**How each works.**

- *One reader at a time, and a read that keeps its progress (round 23 A2, round 24 A1).* After a restart the
  shared notes of sound cache files are gone. The first backend that maps a file now takes an advisory lock on
  its device and inode (in `pg_locks`: locktype advisory, objsubid 20566) while it reads the file whole. The
  others poll every 10 ms, answering a cancel and `statement_timeout`, until the file is noted; then they map it
  without reading it. The checksum is four 64-bit lanes over 32-byte chunks, so the lanes after n chunks depend
  only on the file's first n chunks: every 32 MB the reader keeps the chunk count and the lanes in shared memory,
  under the file's identity (device, inode, size, times, checksum, name). A reader that is cancelled leaves them,
  and the next reader goes on from there. A waiter waits as long as that progress moves, and reads the file
  itself only after 10 s without progress (a fixed 10 s cap, as first written, would have sent every waiter to
  the disk where a cold read takes longer).
- *Interrupts during the pass (round 23 A7, round 24 A5).* Postgres ends the session, not the query, for a
  recovery conflict taken inside a subtransaction. The pass over the table now holds interrupts off inside its
  subtransaction and looks for one every 1,024 rows; when one has come it leaves the subtransaction, and the
  interrupt is taken outside it: a cancel, a timeout or a recovery conflict ends the query as it would without
  the pass. A qual's error is still rolled back, on a primary and on a standby alike.
- *Drains for an index on an expression and a partial index (round 23 A3).* The pass makes each row's indexed
  value with the index's expression, and checks each row against the index's predicate, which the plan's quals
  leave out where they imply it. Only an index of sets is left out.
- *One-transaction loads (round 24 A2).* An index with no segment whose vectors pass both `maintenance_work_mem`
  and 4 x 10,000 rows is too big to make a segment from in memory. The inserting backend asks the rebuild worker
  for it at commit; the worker runs `REINDEX CONCURRENTLY`, which spools as `CREATE INDEX` does. Until then a
  scan reads the table rather than every vector.
- *Rebuild workers (round 24 A6).* `proven.max_rebuild_workers` (default 2) caps the rebuilds that start or run
  at once, as `proven.max_fold_workers` does for folds. An index past the cap is read from the table, and its next
  scan asks again.

**A pool that reconnects at once after a restart (`lab/vec/herd.py`, pg-fold's `cohere_1m_s`: Cohere 1M as
halfvec, a 608 MB cache; its HNSW and VectorChord indexes marked invalid for the run; `proven.preload` off).**
N backends connect, then all run one exact search at the same moment right after `pg_ctl restart`.

| | library | median first search | slowest | whole reads in the log | waited |
|---|---|---|---|---|---|
| 64 backends | 11c88f9b (before) | 26.1 s | 26.2 s | 64 | 0 |
| 16 backends | 11c88f9b (before) | 413 ms | 451 ms | 16 | 0 |
| 64 backends | ecef7904 (after) | 785 ms | 948 ms | 1 | 63 |
| 16 backends | ecef7904 (after) | 275 ms | 342 ms | 1 | 15 |

Before, 64 backends each read the 608 MB file whole at once, and every one of them answered after about 26 s: 64
whole reads of a file that fits in the page cache cost each backend its own page faults over the whole map. After,
one backend read the file and 63 waited for its note: all 64 answered within 0.95 s, 33 times sooner at the
median. With 16 backends the gain is smaller (413 to 275 ms), as 16 reads still fit the 4 cores. (herd.py counted
the waiters' notes as reads at first; the counts above are of the reads alone.)

**The gate on 31a2782 (Postgres 18.7, the whole `tests/once.py`, 129 tests).** 269 checks passed and 1 failed:
X17, a test of the share check on a partial index, which it used because a partial index never read the table.
With round 23's A3 fix it drains, so the search took the pass and never read every list (its answers were right:
0 rows short, 0 other rows). X17's query now carries `random() < 2`, which is always true and volatile, so the
scan stays on the lists, and it passes again on 18.7 and 17.12. The whole suite on 17.12 at 31a2782: 266 checks passed, 0 failed, P3/P4 skipped. Library `ecef7904` is
installed in every Postgres build of the benchmarks.

**Overclaims corrected (round 24, B1 to B8).** REPORT: the Patroni run was at 100,000 rows, its rejoin needed no
pg_rewind, and the killed leader left about 20 s without writes; a dropped cache's disk comes back when no backend
maps it, not at commit; `proven_verify` reads through the page cache; the filter types include floats, `numeric`,
enums and `jsonb`; the 3-minute rebuild at 10M was measured once, on an early build. README: the drain's limits
(a SubPlan in the quals, a filter above the scan in a join or semi-join); what an index keeps as vectors before
its first segment; cache files ignore the index's tablespace (A4); page tables grow with the part of the cache a
backend touches (A7: 1.6 MB a backend at 1M, P70; about 14 to 19 MB at 10M, scaled).

**Still open.** Round 24 A3: a permission filter through a join, or an `IN (SELECT ...)` the executor keeps as a
SubPlan, is not the scan's, so the pass never runs for it, and such a filter that keeps fewer rows than the LIMIT
makes the scan hand out every row (documented; not measured). A4 (the cache in the index's tablespace) and A7
(huge pages for the cache map) are design limits, documented. Round 23 A8 (the automatic REINDEX against a
migration's short `lock_timeout`) and A11 (a NULL query vector returns no row through the index under a generic
plan) are documented and not fixed.

Commits: pg_proven `31a2782` (the fixes, X47 to X52), `1793b00` (X17); open-search-bench `0741339` (round 24's
critique, REPORT corrections, herd.py), the herd.py fixes and the log rows.

## P137. Red team round 25: the rebuild queue, cache_dir ownership, a pgvector check, inner-product room after a rebuild, a view of scans that read the table, and tenants that change on every query (2026-12-16)

Round 25's critique is `research/vec/critics/08-round25.md`: eight objections (A1 to A8) and seven overclaims (B1
to B7). This entry covers the fixes in pg_proven branch c2 (from `1793b00`), the tests that check them, and the
two measurements the critique asked for.

**Fixes (pg_proven c2).**
- *A rebuild queue (A1).* One automatic REINDEX runs at a time on a server. A request that found the worker busy
  was dropped, and nothing asked again for an index with nothing more written: a partitioned table loaded in one
  statement had one partition's index rebuilt, and the other partitions read their tables at every search. Now
  such a request takes a free slot as `queued` (of 16; 64 since the review below), and the worker starts the oldest
  queued one as it ends.
  A scan that reads the table because its index is too big to grow also asks again, at its transaction's end.
  `tests/once.py` X54: 4 partitions of 45,000 rows of 384 dimensions, tables, index and one INSERT in one
  transaction: all 4 indexes rebuilt within 11.9 s, searches exact before and after.
- *A monitoring query that failed during a rebuild (found by X54).* `REINDEX CONCURRENTLY`, the worker's too,
  makes the new index (`_ccnew`) in the catalog first and builds it in a later transaction; its file is empty
  meanwhile. `proven_index_info` read that index's metapage past the end of the file and raised "could not read
  blocks 0..0". A query over every proven index of the catalog, as a dashboard runs, failed whenever a rebuild
  ran, and so did one that met a partitioned table's index (no storage). Now `proven_index_info` gives format 0
  and zeros for an index with no pages, and the other functions name the index as "not built yet".
- *cache_dir ownership (A4).* `proven.cache_dir` is used only if this cluster's directory under it is owned by the
  server's OS user, not writable by other users, and under a parent that other users cannot write or that is
  sticky (`/dev/shm`, `/tmp`). Otherwise the server warns once a backend and keeps the cache files in
  `$PGDATA/pg_proven`. Before, another login that made the directory first (its name is predictable) could delete
  the cache files, put others in their place or plant links. The README's example is now a systemd
  `RuntimeDirectory` of mode 0700. X55.
- *A pgvector version check (round 22, C2).* `CREATE INDEX` warns, once a backend, when the installed pgvector is
  not of the series the tests ran (0.8.x), and names `proven_verify` to check the index. X53.
- *Inner-product room after a rebuild (A5).* An inner-product index admits rows up to M long. The worker's REINDEX
  set M from the rows then (1.1 times the longest), so a row the old index admitted (2 times, for an index given its
  segment by an insert) could be refused after it, and a refused row stops a logical replication subscriber. Now
  the worker's build keeps at least the old M, and an index with no segment gets the room an insert's segment gets
  (2 times the longest). X56.
- *A view of indexes that do not answer from themselves (A8).* `proven_table_reads` lists the current database's
  indexes in either state on this node: with no cache yet, the planner prices the index out and queries take other
  plans (often a sequential scan; a scan planned before reads the table); with too many rows kept as vectors, its
  scans read the table while EXPLAIN still shows an Index Scan. Each row has the reason, since when, when last, and
  how often a plan or scan met it. A scan that answers from the index takes it off. `proven_reindexes` lists the
  automatic REINDEXes: queued, starting, running, or failed with the time of the next try. X57 (the cache's rebuild
  held by a pause file: listed; let go: off), X51 (15 scans listed after a one-transaction load; off after the
  rebuild), X54 (`queued` and `running` seen). The first version noted only scans that read the table, and X57 found
  it listed nothing after a restart: the planner had priced the index out, so no scan ran.

**A new tenant on every query, and OR filters (A2, A3; `lab/vec/tenantmix.py`, pg-fold's `cohere_1m_s`: Cohere 1M
as halfvec(768), 2,000 tenants, tenants 1,000 to 2,000 holding 40 to 86 rows; one proven index on (embedding,
tenant, tags), a B-tree on tenant and a GIN index on tags beside it; 2,000 exact searches a form from one
connection, LIMIT 10; library ecef7904, before this round's fixes).**

| form | median | p95 | plan |
|---|---|---|---|
| tenant 1500 on every query | 0.335 ms | 0.461 | proven |
| tenants 1001 to 1009 in turn (one more than a backend keeps) | 0.664 ms | 0.941 | proven |
| a new tenant on each query | 0.924 ms | 1.231 | proven |
| a new tenant and tag on each query | 2.571 ms | 3.211 | B-tree and GIN, sort |
| a new tenant, through the B-tree and a sort (proven hidden) | 0.294 ms | 1.010 | B-tree |
| tenant = 1500 OR tenant = 1600 | 0.341 ms | 0.446 | proven (`= ANY`) |
| tenant = 1500 OR tags @> {450} (1,283 rows) | 120.5 ms | 150.5 | proven, reading on through about 6,000 rows |
| the same as a UNION ALL of two searches | 1.692 ms | 2.190 | proven, twice |
| the same through the B-tree and GIN (proven hidden) | 1.500 ms | 1.849 | BitmapOr, sort |

All exact (30 queries a form against a sequential scan). The critic was right, and more than predicted: a tenant
the backend has not seen cost 0.59 ms at 1M rows, the pass over the 8-byte filter column, so a pool that serves a
new tenant on each query ran proven 3 times slower than the B-tree plan for small tenants; and an OR across two
columns, which 1,283 rows pass (tag 450 is on 1,225), was planned through the proven index, which read on through
about 6,000 rows it then dropped, each fetched from the table: 80 times slower than the BitmapOr the planner passed
over.

- *Column orders (A2).* Once a backend's scans of a cache have met 4 sets of filter values not in its bitmap cache
  on a column with at most one distinct value for 8 rows, the backend groups that column's rows by value (4 bytes
  a row and 12 a value, within `proven.filter_order_memory`, 64 MB a backend by default; made from passes whose
  sums checked before and after); a
  comparison other than `<>` that keeps at most one row in 8 then takes its rows from the runs, with no pass. X58:
  56 forms (new tenants, IN lists, ranges, two columns, NULLs, a mask) exact against a sequential scan; V8 and V9
  (damaged column bytes) still caught.
- *The scan's reads priced (A3).* A filter the executor checks on the rows an ordered scan hands out makes the scan
  fetch from the table each row it drops, about a page each, and one that keeps almost none ends in a pass over the
  table. The first version priced only the pass, where the scan would hand out a tenth of the table to reach the
  LIMIT. X59 (b), an OR that 20 of 50,000 rows pass, then planned the BitmapOr; but the Cohere 1M OR above did not
  change plan, as its scan hands out about 6,000 rows, under the tenth. The rows it reads were priced as Postgres
  prices them: the table pages of every row the index can hand out (about every page of the table once, with
  effective_cache_size), of which the LIMIT takes its share by rows, 1,311 pages where the 6,500 rows it takes are on
  about 6,450. Now the pages short of that are added, at Postgres's price of a page read at random, for an
  unparameterized path under a known LIMIT. X59 (d): an OR that about 200 of 50,000 rows pass (2,500 rows fetched, no
  pass) plans the BitmapOr; it planned the proven scan on the library before (5c7c12cb). The drain and plan tests (X13,
  X15 to X21, X23, X24, X29, X35, X37, X42, X46, X49, Q4, Q9, V8) pass unchanged. The review below found two faults in this term; 08b1037 fixes them.

**After the fixes (pg_proven 08b1037, library 1175df81; the same run as the table above).**

| form | before (ecef7904) | after | plan after |
|---|---|---|---|
| tenant 1500 on every query | 0.335 ms | 0.403 ms | proven |
| tenants 1001 to 1009 in turn | 0.664 ms | 0.485 ms | proven |
| a new tenant on each query | 0.924 ms | 0.653 ms | proven, from the column's runs |
| a new tenant and tag on each query | 2.571 ms | 3.078 ms | B-tree and GIN, sort |
| a new tenant, through the B-tree and a sort | 0.294 ms | 0.532 ms | B-tree |
| tenant = 1500 OR tenant = 1600 | 0.341 ms | 0.448 ms | proven (`= ANY`) |
| tenant = 1500 OR tags @> {450} | 120.5 ms | 1.578 ms | BitmapOr, sort |
| the same as a UNION ALL of two searches | 1.692 ms | 1.928 ms | proven, twice |
| the same through the B-tree and GIN | 1.500 ms | 1.807 ms | BitmapOr, sort |

All exact (30 queries a form). The OR across two columns now plans the BitmapOr: 76 times faster, and no rewrite
is needed. A new tenant on each query costs 0.25 ms over a tenant the backend keeps (0.59 ms before). It is still
0.12 ms slower than the B-tree plan's time in the earlier run (0.294 ms), but faster than the B-tree plan in this
run. This run was noisy: the B-tree plan, which does not touch the proven index, took 0.532 ms against 0.294 ms
before. So the rise of the fixed tenant (0.335 to 0.403 ms) and of the other forms by 0.1 to 0.5 ms is within this
run's noise, and the speed check in P138 measures the build against the release scorecard's build on one host.

**A review of the price (a sub-agent read 8fb1e24; pg_proven 08b1037 fixes the first two items).**
- *Partitions (high).* A partition's path took the whole LIMIT, as Postgres gives every child the parent's
  `limit_tuples`. A Merge Append of 16 partitions under LIMIT 100 was charged 16 times the fetches it makes, and the
  planner took a sequential scan of every partition where the merge reads about 100 rows' pages. Now a partition is
  priced for its share, about L times its rows over the parent's, plus one, as the Merge Append takes it. X61:
  16 hash partitions of 20,000 rows (vector(32) and a 992-byte column, 53,338 pages), a filter on `id % 60` that
  no index holds, LIMIT 100: a Merge Append of the proven scans, exact. It planned a sequential scan on 8fb1e24.
- *Joins (medium to low).* Under a join the LIMIT is not this scan's, and the term charged the scan for rows the
  join may never ask for. Now the term applies only when the scan's relation is the whole query (its top parent's
  relids equal the query's) and the path is not parameterized.
- *Not fixed (low; a known limit).* Where the scan will not drain (volatile quals, a SubPlan, a table that is not
  heap, a parallel scan, a set-returning index), the price still assumes a pass at a tenth of the table. The plan
  then leans to other paths there. No test found a slower plan from it.

**Partitions on real rows (`lab/vec/partlimit.py`: Cohere 1M's rows as halfvec(768) in 16 hash partitions, 200,006
pages, a proven index on each, `g = id % 60` in no index; `WHERE g = 3 ORDER BY embedding <=> q LIMIT k`; 8 timed
queries a plan, so the times are rough).**

| LIMIT | plan chosen, 1175df81 (price) | its time | proven merge forced | parallel sequential scan | serial sequential scan |
|---|---|---|---|---|---|
| 10 | merge of the proven scans (6,370) | 151.2 ms | 147.7 ms | 155.9 ms | 129.9 ms |
| 100 | merge of the proven scans (27,768) | 293.8 ms | 275.5 ms | 259.9 ms | 258.4 ms |

The rows were exact. On 5c7c12cb, the last gated library before the price changes, both LIMITs planned the merge
(price 550 and 85,368). On 8fb1e24 (no share yet), LIMIT 100 planned the parallel sequential scan (the merge was
priced 241,457). So against the last gated library, no plan changed. But the fix to the review's high item moved
LIMIT 100 back to the merge, which is 8% to 14% slower than a sequential scan here. X61 shows the same: 101.6 ms
against 88.6 ms in the Postgres 18 gate (85 against 79 ms when it was written). The share is right on paper; the
merge's real cost is higher than its price, about 8 times against the sequential scan's price per millisecond.
Where it goes is not yet known (16 exact searches and their first rows, or the fetches of 768-dimension rows).
Task 218. A filter that the index holds, or a B-tree on the column, avoids both plans; that was not timed here.

**The gate.** Whole `tests/once.py` on pg_proven 08b1037: Postgres 18.7, 280 passed, 0 failed; Postgres 17.12,
275 passed, 0 failed, 1 skipped (P3/P4 across Postgres versions).

**A review of the new code (a sub-agent read d4912f2 and dfc9639; pg_proven 6214385 fixes what it found).** It
confirmed that the column orders give exactly the rows the column passes give (NULLs, IN lists, range bounds,
several quals, masks) and that the damage checks hold. It found:
- *cache_dir:* the parent's owner was not checked. Another user who made a sticky directory first could rename
  the cluster's directory in it, as its owner. Now every directory above `proven.cache_dir`, up to `/`, must
  belong to the server's user or root and be writable by no other user unless it is sticky (X55 (d)).
- *The queue:* a queued index could be left in a second slot and started again and again, a worker that could
  not be registered or ended abnormally dropped the queue, and past 15 requests they were dropped. Now the queued
  slot itself starts, one slot an index, a worker that exits abnormally hands on, one that cannot start stays
  queued, and the queue holds 63 (X60: 20 partitions loaded in one statement, the first worker terminated: the
  other 19 rebuilt in 10 s, none twice).
- *Column order memory:* bounded per backend by a setting, `proven.filter_order_memory` (64 MB by default; 256 MB
  fixed before), counted at its largest size before it is made; at most 2^20 distinct values; interrupts checked
  while it is made; a failed allocation leaves the column to its passes.
- *The pass price:* it treated an unknown LIMIT (a generic plan's `LIMIT $1`, a subquery) as none, and so priced a
  pass for any post-filter there. Now only a known LIMIT, and the rows the scan can hand out are capped by those
  its index quals keep.
- Smaller: a race that could leave `proven_table_reads` listing an index after it answered; an ERROR, not "no
  index", when a monitoring query met a table dropped meanwhile; two doc comments on the wrong items.

**Overclaims corrected (B1 to B7).** README: only comparisons joined by AND are answered in the index; OR, IS
NULL and expressions go to the executor, with a UNION ALL of one ordered search a branch as the way to keep each
term in the index (B3). The cache_dir example (B5). M after an automatic REINDEX (B6). REPORT: row 87's tenant
stream, row 83 (no MaxSim), row 112 (hybrid relevance not measured), row 92 (the queue).

## P138. Red team rounds 26 and 27: an allocation failure crashed the server (fixed); build threads capped; round 27 finds no HIGH item; the speed check against the release build; filter-column updates (2026-12-16)

Round 26's critique is `research/vec/critics/09-round26.md`: twelve objections (A1 to A12) and eight overclaims
(B1 to B8). One objection is HIGH (A1). The sub-agent read code and documents only; it ran nothing. This entry
covers the fix for A1, the runs that A4 and A5 asked for, the measurement for A3, the fix for A8, and the corrections
for B1 to B8; then red team round 27 on the result, its fixes, and the gate on pg_proven `3ecc058`.

**The speed check (A5; task 217).** Round 26 said that the headline numbers came from the release scorecard's
build (11c76bd0, P134), twenty commits before the build to ship. `lab/vec/conns.py` ran on pg-fold's `cohere_1m_s`
(Cohere 1M as halfvec(768)) in turn on one host: the new library (1175df81, pg_proven 08b1037), then 11c76bd0,
then the new library again. Each cell is 30 s at a fixed client count, queries per second.

| engine, setting | recall | clients 1 | 4 | 8 | 64 |
|---|---|---|---|---|---|
| proven 0.95, new (first) | 0.9711 | 1,544 | 7,418 | 6,660 | 5,486 |
| proven 0.95, 11c76bd0 | 0.9711 | 1,519 | 7,146 | 6,213 | 6,299 |
| proven 0.95, new (second) | 0.9711 | 1,434 | 7,224 | 6,370 | 5,621 |
| proven 0.99, new (first) | 0.9945 | 950 | 4,522 | 4,400 | 3,855 |
| proven 0.99, 11c76bd0 | 0.9945 | 1,027 | 4,496 | 4,357 | 3,840 |
| proven 0.99, new (second) | 0.9945 | 1,089 | 4,503 | 4,253 | 4,219 |
| proven exact, new (first) | 0.9997 | 26 | 104 | 104 | 106 |
| proven exact, 11c76bd0 | 0.9997 | 27 | 104 | 109 | 112 |
| proven exact, new (second) | 0.9997 | 29 | 128 | 134 | 135 |
| HNSW ef_search 80 | 0.9674 | 374 | 1,521 | 1,571 | 1,489 |
| HNSW ef_search 300 | 0.9911 | 128 | 488 | 510 | 444 |
| VectorChord probes 40 | 0.9319 | 430 | 1,979 | 1,900 | 1,453 |
| VectorChord probes 120 | 0.9789 | 166 | 689 | 558 | 507 |

The two builds give the same recall. The new build is faster at 1, 4 and 8 clients in most cells and slower at
64 clients at 0.95 (5,486 and 5,621 against 6,299). The two runs of the new build differ by as much as the builds
do, so this is noise, not a regression. Against HNSW at about 0.97, proven serves 3.8 to 4.7 times the queries a
second; against HNSW at about 0.99, 8.3 to 9.5 times. P134 measured 5,852 q/s at 4 clients for proven 0.95 on
11c76bd0; this host gave 7,146 to 7,418 today, so absolute rates move between runs. Compare rows of one run only.

**The planner's price for post-filters, swept (`lab/vec/pricesweep.py`, pg-fold's `cohere_1m_s`).** Round 25
added a price for the table pages that an ordered scan fetches under a filter it cannot check (8fb1e24, 08b1037).
The sweep asks, for filters that keep 0.01% to 10% of the rows, which plan the planner takes, and times each plan
it could take (8 queries a plan, LIMIT 10, exact). "ser" filters are on a column with statistics (`id` hashed to
a serial range); "uns" filters are expressions Postgres cannot estimate (it guesses one row in 3).

| filter | rows | plan before (5c7c12cb) | plan after (1175df81) | proven scan | other plan | best |
|---|---|---|---|---|---|---|
| ser 0.01% | 100 | bitmap | bitmap | 863 ms | 0.4 ms | other |
| ser 0.10% | 1,000 | bitmap | bitmap | 155 ms | 1.2 ms | other |
| ser 0.30% | 3,000 | proven | bitmap | 104 ms | 3.1 ms | other |
| ser 1% | 10,000 | proven | proven | 73 ms | 72 ms | tie |
| ser 3% | 30,000 | proven | proven | 56 ms | 59 ms | proven |
| ser 10% | 100,000 | proven | proven | 45 ms | 45 ms | tie |
| uns 0.10% | 1,000 | proven | proven | 228 ms | 203 ms (seq) | other, by 12% |
| uns 1% | 10,000 | proven | proven | 109 ms | 111 ms (seq) | tie |
| uns 10% | 100,000 | proven | proven | 62 ms | 59 ms (seq) | tie |

(`random_page_cost` 4. At 1.1 the plans after are the same, with the B-tree in place of the bitmap at 0.01% to
0.3%.) The new price fixes the one wrong choice the old one made: at 0.3% the planner now takes the bitmap plan,
3.1 ms against 104 ms. Where it takes the proven scan, that scan is within 12% of the best plan. The filters
Postgres cannot estimate stay on the proven scan, which is as fast as a sequential scan from 1% up and 12% slower
at 0.1%.

**A1 (HIGH): an allocation failure crashed the server. Reproduced, found, fixed.**
- *Reproduction (`lab/vec/oomrepro.py`, library 1175df81).* A scratch cluster restarted under `prlimit --as` at
  1,200, 800 and 600 MB. Every proven `CREATE INDEX` on 50,000 rows of halfvec(768) ended the same way: "memory
  allocation of 1056964608 bytes failed", the backend killed by signal 6, and the postmaster ending every session
  for crash recovery. A second session's open transaction was lost. An HNSW build at `maintenance_work_mem = 2GB`
  under the same limits ended in its own ERROR, and the second session kept its transaction.
- *Cause.* gdb put the failed allocation in `private-gemm-x86` 0.1.22, faer's matrix product for x86. Each thread
  that multiplies keeps a buffer of twice the last-level cache size. This VM reports an L3 cache of 504 MiB, so the
  buffer was 1,008 MiB a thread. The rows of the build do not need it: the build's resident memory (VmHWM) grew by
  247 MB, but its address space (VmPeak) grew by 1.6 GB with one thread and 3.7 GB with three. Under
  `vm.overcommit_memory = 2`, the setting the Postgres manual advises, that address space counts against the commit
  limit. Rust aborts the process when an allocation fails, and Postgres takes an aborted backend for a crash.
  `std::alloc::set_alloc_error_hook`, which could turn the abort into an ERROR, is still unstable in rustc 1.100.1.
- *Fix (pg_proven c2).*
  1. A vendored copy of private-gemm-x86 0.1.22 (MIT) with one change: the cache size that sets the buffer is
     capped at the larger of 16 MiB and 4 times L2. The buffer is then 32 MiB a thread here. Cargo's
     `[patch.crates-io]` takes it.
  2. Before a build, and before a node makes its cache again from the table, pg_proven estimates the memory the
     work needs (rows, dimensions, filter columns, threads) and compares it with the room left under the two limits
     that make an allocation fail: the commit limit under strict overcommit (`CommitLimit - Committed_AS`), and
     `RLIMIT_AS`. If the full thread count does not fit, it uses fewer threads and says so in a NOTICE. If one
     thread does not fit, it raises ERROR 53200 ("out of memory") and starts nothing. Under the default
     overcommit with no `RLIMIT_AS`, nothing changes.
  3. The arrays that grow with rows (the build's row ids, hashes and filter values; the read of every folded record
     when a node makes its cache again; a column order's maps; a filter bitmap from an order) now reserve with
     `try_reserve`. A failure raises ERROR 53200, or leaves the column order unmade, where the scan has a slower
     path.
  4. A fault point, `commit_room_small`, makes the check see 450 MB left under a commit limit.
- *After the fix.* The build's address space grew by 0.6 to 1.6 GB, not 1.6 to 4.6 GB; its resident memory and its
  time did not change:

  | build | threads | VmPeak growth before / after | time before / after |
  |---|---|---|---|
  | 50,000 x 768 | 1 | +1,611 / +635 MB | 12.0 / 12.1 s |
  | 300,000 x 768 | 1 | +2,255 / +1,298 MB | 69.5 / 70.5 s |
  | 12,000 x 4,096 | 1 | +2,422 / +1,446 MB | 62.2 / 68.5 s |
  | 50,000 x 768 | 3 | +3,735 / +831 MB | 5.0 / 4.4 s |
  | 300,000 x 768 | 3 | +4,380 / +1,524 MB | 29.4 / 27.4 s |
  | 12,000 x 4,096 | 3 | +4,570 / +1,642 MB | 24.2 / 22.9 s |

  With the cap alone (library f9be7096), the 50,000-row builds passed at 800 and 1,200 MB, but the 4,096-dimension
  build still crashed at 1,200 MB (a 407 MB allocation), and at 600 MB the 32 MiB buffer itself failed. With the
  whole fix (library f49fec4b), no case crashed: the builds that fit passed, the others ended in ERROR 53200, and
  the second session kept its transaction. The estimate can be up to 15% high: at an 800 MB limit it refused a
  50,000-row build ("needs about 558 MB, 517 left") that the cap alone let pass.
- *Test.* `tests/once.py` X62 starts a node under `prlimit --as` at limits relative to the backend's address space
  and checks: (a) a build of 20,000 x 768 that fits passes and is exact; (b) under a tight limit, 53200; (c) a build
  of 3,000 x 4,096 that does not fit, 53200; (d) under `commit_room_small`, the 768-dimension build passes with
  fewer threads and a NOTICE, and the 4,096-dimension build gives 53200; (e) new tenants under
  `filter_order_memory = 1GB`, exact. Each step checks the log for "terminated by signal" and that a second session
  still answers. X62 passes on f49fec4b on Postgres 18 and 17. On 1175df81 it fails, with three crash restarts.
- *What is left.* A small allocation (a few kB) that fails in Rust code still aborts the backend. Most of pg_proven's
  memory comes from Postgres's `palloc` (which raises ERROR) or from the arrays above, so such a failure needs a
  server already at its limit. The OOM killer (default overcommit, cgroup limits, Kubernetes) sends SIGKILL, which
  crashes Postgres whatever the index; the fix does not change that.

**A4: check.sql and the fuzzer on the current code.**
- *check.sql.* Its first run in the gate chain stopped at a step that wants the index for
  `tags && ARRAY[1, 2] AND id % 2 = 0`. The planner took a sequential scan and sort. Postgres guesses that
  `id % 2 = 0` keeps 0.5% of the rows (its default for an expression); it keeps half. So it took 13 of 12,000 rows to
  pass, and with round 25's price for the table pages under a post-filter, a sequential scan is the safe plan for 13
  rows. The index plan was faster here: 2.1 ms against 4.4 ms (1,142 rows pass). The plan follows the estimate, and
  check.sql's step checks which conditions the index takes, not the plan. Two of its functions now keep the
  sequential scan out of the index side (`tag_cond` also keeps the bitmap scan out, so that the index is the l2
  one). The README's "Not yet" list now names this case: with `CREATE STATISTICS` on `(id % 2)` the planner takes
  the index, 1.7 ms against 4.2 ms for the sequential scan and sort on a copy of the table.
  The gate chain's runner was also wrong: it did not preload pg_proven and did not start the server with
  `PG_PROVEN_FAULTS=1`, so a step that injects a fault ran without it, and a later step found the files of a fault
  that had not happened. The runner of the earlier passing runs (P132) did both. With the runner fixed, check.sql
  passed on Postgres 18 (library f49fec4b): exit 0, no false line, no PANIC, every ERROR one that it expects.
  It passed the same way on Postgres 17 (library 29493573), and on Postgres 18 without the preload library.
- *The fuzzer (`tests/fuzz.py`, 30 minutes, seed 2612161, library f49fec4b).* 264 cases (3 to 96 dimensions, 2,000 to 30,000 rows), 18,797 checks and 26,151
  comparisons against a sequential scan; in exact mode, 10,408 checks and 14,515 comparisons, 0 wrong. The 9
  failures are all of the two known approximate classes: K4 (6), an approximate scan under a LIMIT that returns
  fewer rows than pass, and K1 (3), the same with no LIMIT reaching the scan (a cursor, an `ORDER BY id`). In both, a
  search of some lists leaves out rows in lists it did not read; every row it returned was right and in order
  (P96). No new class. The fuzzer still makes only `vector` and `halfvec` under the three metrics, and its filter
  columns are int, bigint, text, uuid, int[], float8 and numeric (B7; REPORT row 83 now says so).

**The gate for A1 (library f49fec4b, pg_proven `e11fa84`).** `tests/once.py` on Postgres 18: 280 passed, 1 failed;
on Postgres 17: 275 passed, 1 failed, 1 skipped (P3 and P4 across versions). The failure on both was W2's
"fold workers terminated at random points": inserts failed with "No space left on device". The disk had 1.1 GB
less free than at the last gate, because a scratch cluster from the reproduction above (1.2 GB) was still on it.
With it removed, W2 passed on both: 6 of 6 checks on each.

**A3: updates that change only a filter column (`lab/vec/updates.py`, pg-sb, library f49fec4b).** A primary with
the first 200,000 rows of Cohere 1M as halfvec(768) in docs(id, tenant, status, embedding), a streaming hot standby,
and for 600 s: four clients on the primary run `UPDATE docs SET status = (status + 1) % 5 WHERE id = <random>`, while
100 queries a second go to the standby (500 ms `statement_timeout`; gaptest.py's setup, with
`proven.reindex_growth` 2). Three variants: `status` in the proven index (proven_in), `status` in no index
(proven_out), and HNSW with a B-tree on (tenant, status). A "bad second" has a timeout or a p99 over 50 ms.

*First run: closed loop (each client sends its next update as the last ends).*

| variant | updates/s | HOT | automatic REINDEXes | WAL an update | standby: s reading the table | bad s | p50 | p99 | timeouts |
|---|---|---|---|---|---|---|---|---|---|
| proven_in | 1,867 | 0% | 5 (34 to 44 s each) | 15,743 B | 26 | 457 | 25.6 ms | 503.5 ms | 2,369 |
| proven_out | 3,061 | 80% | 1 (26 s) | 12,065 B | 6 | 71 | 13.2 ms | 500.8 ms | 673 |
| HNSW | 598 | 0% | 0 | 29,835 B | 0 | 9 | 6.0 ms | 17.6 ms | 0 |

The critic's prediction holds: with `status` in the index no update is HOT, and the rule that rebuilds an index once
vacuum has removed as many rows as its build had ran 5 REINDEX CONCURRENTLYs in 10 minutes (1.1M updates on 200,000
rows; at 10M rows and 1,000 updates a second it would be one every 2.8 hours). Keeping `status` out of the index
made 80% of the updates HOT and left one REINDEX. But this run does not compare the engines fairly: the primary ran
3 to 5 times as many updates for proven (an HNSW insert costs more, so its clients ran slower), on the same 4 cores
as the standby, and the standby's proven queries were exact while HNSW's were approximate (`ef_search` 40). So the run was repeated:

*Second run: 500 updates a second in all, paced across the four clients (under HNSW's closed-loop 598), and the
standby's proven queries at `proven.recall` 0.95 (HNSW at `ef_search` 40, as gaptest.py runs it).*

| variant | updates/s | HOT | automatic REINDEXes | WAL an update | standby: s reading the table | bad s | p50 | p99 | timeouts |
|---|---|---|---|---|---|---|---|---|---|
| proven_in | 500 | 0% | 1 (14 s) | 21,018 B | 6 | 27 | 2.4 ms | 78.9 ms | 469 |
| proven_out | 500 | 62% | 0 | 18,460 B | 0 | 9 | 1.9 ms | 5.7 ms | 0 |
| HNSW | 500 | 0% | 0 | 32,245 B | 0 | 8 | 5.0 ms | 16.1 ms | 0 |

At one update rate, a proven index that does not hold the updated column served the standby's queries in 1.9 ms
at the median and 5.7 ms at p99, against HNSW's 5.0 and 16.1 ms, with no timeout, and wrote 43% less WAL an
update. With the column in the index, 300,000 updates of 200,000 rows set off one automatic REINDEX: the standby
then made its cache again from the table for 6 s, and 469 queries (0.8%) passed the 500 ms timeout. That is the
cost the critic named, measured: a filter column that changes often belongs out of the index (a B-tree beside it
serves the filter), or the rebuild's trigger needs raising (`proven.reindex_growth`; its rule on removed rows is
not separately settable). Not changed in code this round. HNSW's recall at `ef_search` 40 was not measured here.

**Overclaims corrected (B1 to B8).** In pg_proven's README and in REPORT:
- B1: `proven.filter_order_memory` is a budget for the backend's life, about 5.5 bytes a row a column; with the
  default 64 MB, no order is made past about 12M rows (README; REPORT row 87).
- B2: REPORT row 87 gave the order's memory as per backend "as `work_mem`"; it lives until the backend ends or the
  cache changes.
- B3: REPORT row 74 ("an idle backend holds 0.5 MB more") was measured with no filter; it now says so.
- B4: the first-query times after a restart had the cache file in the page cache; a cold read of 7.1 GB takes
  about 28 to 57 s at this disk's rates, not measured.
- B5: the eigendecomposition reads no stop flag, holds 7 d x d matrices of f64, and any role that can make a TEMP
  table can start it (the README first said about 15 s at 4,096 dimensions by the cube rule; measured, about 2.5 s on 4
  threads, so about 2.5 minutes at 16,000; see A8 below).
- B6: REPORT row 75's build figures name their build (P134; P138: 26 to 29 exact q/s, about 35 to 38 ms).
- B7: the fuzzer covers vector and halfvec only.
- B8: date, timestamp and timestamptz are not compared across types in the index.

**A8: build threads and a termination during the build (pg_proven c2, after e11fa84).** A build's threads were its
index's `build_threads`, else `max_parallel_maintenance_workers + 1`, held only to the machine's cores, so a session
could take every core whatever the server's settings. And a build waited for the kernel's step under way before it
acted on `pg_terminate_backend`, so during the eigendecomposition (round 26 put it at about 15 s at 4,096
dimensions; it is about 2.5 s here, see below) the termination did nothing. Now a build and a cache's rebuild take no more than `max_parallel_workers + 1`
and `proven.max_build_threads` (new; set only in the server's configuration; 0, the default, leaves the machine's
cores), and a termination is raised a second after it comes, the backend exiting with its threads. A cancel still
waits for the step, which may borrow from the backend's stack. `tests/once.py` X63 measures the cores the backend
used (its CPU time over the statement's): `build_threads = 64` under a session's
`max_parallel_maintenance_workers = 3`, 3.74 cores of 4; the same with `proven.max_build_threads = 1` in the
server's configuration, 0.99 (and a session's `SET` of it is refused, 55P02); with a session's
`max_parallel_workers = 0`, 1.00. Counting threads misled at first: rayon leaves an idle pool beside the build's
during the recall measurement, so the backend had 7 threads under the cap of 1, of which one worked (gdb).
For the termination, a new fault point, `build_step_slow`, holds the build's thread 20 s in a step that reads no
stop flag: the backend was gone 6.0 s after `pg_terminate_backend` (one second, then up to five for the threads),
with no crash and no file left; a cancel at the same point ended the statement after 19.0 s, as documented. On a
real build of 3,000 rows of `vector(4096)` the eigendecomposition took about 2.5 s here (4 threads), not the 15 s
round 26 estimated, so a termination sent into it ended in 1.0 to 2.1 s on the old library and 1.1 to 2.6 s on the
new one: the change matters past about 6 s, at about 7,000 dimensions and up (about 2.5 minutes at 16,000 by the
cube rule).

**Red team round 27** (`research/vec/critics/10-round27.md`, read-only, nothing run) found **no HIGH item**: seven
objections (MEDIUM A1 to A3, LOW A4 to A7, and smaller notes) and seven overclaims (B1 to B7). By the bar agreed
with the user, the goal's red-team loop is met: a fresh round found no new HIGH objection that this machine can
test. This round's items:
- *A1 (MEDIUM): the same failure class on a standby.* Round 26's fix covered the build and the cache's rebuild. A
  node that has a cache file and not its mask (a standby after each VACUUM on the primary that removes rows) makes
  the mask from the index's pages, and that read's arrays (8 to 16 bytes a row each; once.rs `built_ids`,
  `alive_of`, store.rs `record_words`, `keep_bits`) aborted the process where refused; so did a standby's view and
  fold-forward, which read the same way, and a rebuild's chunk buffer. Now they are allocated so that a failure is
  ERROR 53200. A new fault point, `row_arrays_fail`, makes them fail; X64 (a node that lost its mask, the fault set
  for the whole server, as the rebuild worker that a scan asks makes the mask): the ERROR logged for "the built rows'
  ids", the clients' searches ended with 53200, no crash, a second session's open transaction answered; without the
  fault the mask was made again in 0.2 s and 20 searches were exact. Not fixed: the memory check reserves nothing, so two builds or rebuilds that start together each see the whole room (README says so).
- *A2 (MEDIUM): preload never saw a database outside `base/`.* A database made in or moved to another tablespace has
  its directory only under `pg_tblspc/<oid>/PG_<major>_<catalog version>/`, and the launcher read only `base/`: no
  caches made ahead on a standby, no fold-forward, no daily verification there, and nothing said so. Now the
  launcher reads both and takes each database's latest time. X65 (an in-place tablespace): after a restart the check
  read and noted the cache of the database in that tablespace, as of the one under `base/`, and its searches were
  exact; on the library before (f49fec4b) the check never ran there (noted: false, 40 s).
- *A3 (MEDIUM, not fixed): preload's background cost.* Any file made in a database's directory, a temporary table's
  too, schedules checks, and checks are the one pg_proven worker with no cap; the daily verification has no I/O limit
  and holds the index's lock for its read. The README now says what a check reads and holds.
- *A4 (LOW, documented): the systemd recipe for a RAM cache directory* lost the caches at every restart of the
  service; the README now adds `RuntimeDirectoryPreserve=yes`.
- *A5 to A7 and the notes (LOW, open):* write maps unguarded against SIGBUS on btrfs and ZFS (no such file system
  here); the pgvector check reads the SQL version, not the library (the README now says to run `proven_verify` after
  upgrading pgvector); a reload that changes `proven.cache_dir` hides every cache; the rebuild's wall clock; preload
  checks of databases that allow no connections; the fuzzer never builds `read_checks = false`; `proven_rebuilds`
  shows every database's rebuilds to any role.
- *Overclaims B1 to B7, corrected:* the README's heading "Out of memory is an ERROR, not a crash" (now: an ERROR where
  an allocation is sized by rows, with what is left); what a preload check covers and how long it takes; the systemd
  recipe; the pgvector warning; and REPORT row 87's "the catalog then equals a fresh install" (now: what once.py P3
  compares).

**The gate (library 6b14f2d5, pg_proven `3ecc058`: A8 and round 27's A1 and A2).** `tests/once.py` on Postgres
18.7: 282 passed, 2 failed. Both failures were faults of the tests, and both tests are now fixed:
- *X60* (20 partitions, the first rebuild worker terminated) raised IndexError after 12 s. Its helper looked each
  index up by name every second while 19 rebuilds swapped and dropped indexes. `proven_index_info` gives no row for
  an index dropped after its name was looked up, as its comment says, and the helper took row 0 of none. The test
  now counts built partitions from the oids of one catalog snapshot, as a monitoring query would. In 8 reruns (5
  on 18, 3 on 17), 19 partitions were rebuilt in 10 to 12 s, none twice, and 0 of 5 searches differed.
- *X37 (c)*: for a filter that 10 of 50,000 rows match, the plan chosen (the GIN index's bitmap and a sort) took
  0.95 ms and the proven scan forced took 0.85 ms; the test allowed 10%. It timed one plan's 20 runs and then the
  other's. It now times them in turn, 40 pairs. In 8 runs the chosen plan took 0.65 to 1.12 times the forced
  scan's time, less in 7, and one run still went past 10% (1.16 against 1.04 ms). At about 1 ms the two are equal
  within this machine's noise, so the test now allows 25% and says why. The fault it guards against took 218 ms
  (P134).

On Postgres 17.12: 279 passed, 0 failed, 1 skipped (P3 and P4: the 0.2.0 binary is built for 18). The library is
installed in pg-F, pg-fold, pg-sb and pg-T.

**Open after this round.** A2 (one column order per node, not per backend), A6 (a cold restart's read of the
cache file), A7 (a new filter column needs a new index), A8 (in part: a cancel, not a termination, still
waits for the kernel's step under way), A9 (queries from an asymmetric encoder; no such data here), A10 (a
`timestamp` column compared with `now()`, a `timestamptz`, is a post-filter), A11 (EXPLAIN shows no proven
details), A12 (`cache_dir` refused on a Kubernetes volume with a group-writable parent); task 218 (the merge of
partitioned proven scans is 8 to 14% slower than a sequential scan).

Commits: pg_proven `e11fa84` (A1, X62, check.sql), `3ecc058` (A8, round 27's A1 and A2, X63 to X65, the X37 (c) and
X60 test fixes); open-search-bench: the round 26 and 27 critiques, `lab/vec/updates.py`, `lab/vec/pricesweep.py`,
`lab/vec/oomrepro.py`, REPORT's rows on the fuzzer, out of memory, the build and upgrade path, and filter-column updates; this entry.

## P139. Round 28: preload checks capped and paced, cache_dir kept until a restart, EXPLAIN lines; the red team's review of them (2026-12-16)

**The whole suite on `3ecc058`, once more.** P138's gate on Postgres 18 had two test faults, and their fixes (X37 (c)
timed in turn with a 25% margin, X60 by catalog oids) were rerun alone. `tests/once.py` whole on library 6b14f2d5
(pg_proven `3ecc058`): 284 passed, 0 failed.

**What round 28 changes (pg_proven `78e9f0f`).** The open items of rounds 26 and 27 that code on this machine
can close:
- *Preload checks (round 27, A3, MEDIUM).*
  - A check is started by a change in a database's main relation files (names all digits), not by the directory's
    modification time, so temporary tables, new segments and forks start none. The launcher lists a directory again
    only when its time changed.
  - `proven.max_check_workers` (default 2) caps checks over all databases.
  - The periodic checks and the daily verifications come due at each database's own point in the interval.
  - One check verifies at a time.
  - A check waits at most a second for an index's lock (`lock_timeout`).
  - The verification finds each file under the index's lock (`store::check_plan`), lets the lock go, pops pgrx's
    snapshot and the catalog snapshot, and reads the file (`store::check_planned`) at no more than
    `proven.verify_io_limit` a second (64 MB by default) over the whole check.
  - A database with `datallowconn = false` is passed over (connected with `BGWORKER_BYPASS_ALLOWCONN`, then asked).
- *`proven.cache_dir` (round 27, A7).*
  - Postgres refuses a postmaster-only setting from a library that is not in `shared_preload_libraries` (it is a
    FATAL), so the setting stays reloadable.
  - Instead, the first process to use it after a start writes its value to `pg_proven/cache_dir.<postmaster pid>.<start
    time>`, and every process takes the value from there until the next restart; the log says so once a minute.
  - The refusal's WARNING comes once a minute on the node, not once a backend (round 26, A12).
  - The README gives a Kubernetes recipe.
- *EXPLAIN ANALYZE (round 26, A11; Postgres 18's `explain_per_node_hook`).* A proven Index Scan adds `Proven Searches`,
  `Proven Lists Read`, `Proven Lists`, `Proven Exact`, `Proven Table Searches` and `Proven Table Passes`, summed over
  its loops. Not shown: waits for the cache, page faults, bitmap scans, parallel workers, Postgres 17.
- *Round 27's notes.*
  - The rebuild worker's timers run on the monotonic clock. The shared-memory segment is renamed "pg_proven rebuilds 5",
    so a library swapped in without a restart does not read the old one's wall-clock times.
  - `proven_rebuilds_info()` and `proven_reindexes_info()` show other databases' rows only to members of `pg_monitor`.
  - The fuzzer builds `read_checks = false` too.

**Red team round 28** (`research/vec/critics/11-round28.md`; read-only, run on the uncommitted tree) found one HIGH item
in these changes, before any of them was built:
- *A1 (HIGH): the paced verification still held a snapshot.* pgrx's `BackgroundWorker::transaction` pushes one
  (bgworkers.rs:284-291). Paced to two minutes a 7.1 GB file, it would have kept `CREATE INDEX CONCURRENTLY` waiting
  and VACUUM from removing rows, and been a recovery conflict on a standby every day. Now the check pops it, as the
  rebuild worker does (rebuild.rs:477-478), with read committed set for the worker.
- *Two MEDIUM items.*
  - Pacing came in 32 MiB steps with a budget a file, so small files were read at full speed. Now there is one budget
    over the check, paced at each file's end too.
  - Two slow checks could hold the cap for every database, and a check waited on an index's lock with no limit. Now one
    verification runs at a time, and a check takes a lock with a 1 s `lock_timeout`.
- *LOW items.*
  - The functions under the views were not filtered (now they are).
  - The shared-memory name had not changed with the clock (now it has).
  - A base file swept between the two steps gave a false checksum warning (now it is not damage).
  - The changed-`cache_dir` warning went to every new backend's client (now a LOG once a minute).
  - Left-over temporary marker files stayed (now removed).
  - Still documented, not fixed: TRUNCATE, `CREATE TABLE AS`, `VACUUM FULL`, `CLUSTER`, a plain `REFRESH MATERIALIZED
    VIEW` and any `CREATE INDEX` still schedule checks; an invalid database still fails its connection; a crash
    restart keeps the `cache_dir` value.
- *The tree did not compile* (a tuple's arity in preload.rs), and the README stated X66 and X67 results before they
  ran. Both are corrected: the README now says what each test checks, and the results below are the tests' own.
- *Seven overclaims* in the README, corrected.

**A regression the related tests caught before any commit.** The first build of round 28 (library 62b51a51) failed S1
and S2: on a standby every check ended with "cannot assign TransactionIds during recovery".
- The new `datallowconn` query used pgrx's `Spi::get_one`, which runs as an `update`. The check's other query had
  always used `select` for this reason.
- The query is now a `select`. In the rerun (library 15b217fd), S1 had the cache of a REINDEXed index on the standby
  7.6 s after the REINDEX began (rebuild 1.0 s), and S2 noted the cache at start and folded it forward from fold 0
  to 3.
- Three test faults of mine failed in that first run too:
  - X66 counted one check during the temporary tables: a startup check had queued behind three paced verifications at
    the cap of 1. The test now waits for the queue to empty first.
  - X67 read the `proven_rebuilds` view as a plain role, but the view is granted to no role but its owner. The test
    now reads the function under it, which is PUBLIC's.
  - X68 compared psycopg's parsed JSON as text.

**The new tests (library 15b217fd, Postgres 18).**
- *X66* (four databases, one with `datallowconn = false`, `proven.max_check_workers = 1`, verification every 6 s at
  1 MB/s):
  - never more than one check at once;
  - a 7.4 MB file's verification lasted 7.3 s (7.4 s at the rate);
  - a `DROP INDEX` of that index (2 s `lock_timeout`, rolled back) got its lock during the read;
  - `backend_xmin` was null while the check read;
  - no FATAL for the database that allows no connections;
  - 15 s of temporary tables from two clients started no check, and a new proven index started one within 5 s;
  - searches exact.
- *X67*:
  - after `ALTER SYSTEM SET proven.cache_dir` and a reload, the cache stayed in the old directory with no rebuild and
    exact searches, and the log said so; after a restart it was made in the new one;
  - a refused directory: 30 new backends logged the WARNING once;
  - from another database, a role without `pg_monitor` saw 0 of this database's rebuild rows and 0 other databases'
    automatic REINDEX rows; a `pg_monitor` member saw 1.
- *X68*:
  - an exact search: 1 search, 64 lists of 64, exact true;
  - `proven.probes = 2`: 2 lists, exact false;
  - a post-filter that keeps nothing: 1 pass over the table;
  - the same keys in JSON; plain EXPLAIN adds nothing.
- *The related tests*, all passed: X65, X55, X41, V2, X2, S1, S2, X15, X60, P3 and P4.

**The gate (library 15b217fd, pg_proven `78e9f0f`).**
- `tests/once.py` whole on Postgres 18: 287 passed, 0 failed.
- On Postgres 17: 281 passed, 0 failed, 2 skipped (P3 and P4 need the 0.2.0 binary, which is built for 18; X68 needs
  Postgres 18's hook).
- `tests/fuzz.py`, 15 minutes, 109 cases (seed 50640), with `read_checks = false` among the options:
  - 5,791 comparisons in exact mode, 0 wrong.
  - 15,381 comparisons in approximate mode. Five came back short: K4 three times (6 of 10 rows, 16 of 33, 204 of 207)
    and K1 twice (53 of 76, 101 of 102), the known classes of P96. Five others raised the cosine norm ERROR of class
    A2, which the README allows.
  - The five saved short results, replayed three times each on the build before (library 6b14f2d5, `3ecc058`), give
    the same counts. So round 28 did not cause them.
- Installed in pg-F, pg-fold, pg-sb and pg-T, with the extension's SQL files. A database that already has 0.3.0 keeps
  its old `proven_rebuilds` view; the function under it filters all the same.

**Still open.**
- Round 26's A2 (one column order per backend, not per node), A6 (a cold restart reads the cache file before the first
  answer), A7 (a new filter column needs a new index) and A9 (asymmetric query encoders, no such data here).
- Round 27's A5 (write maps unguarded against SIGBUS on btrfs and ZFS) and A6 (the pgvector check reads extversion).
- Round 28's leftovers above.
- Task 218 (the merge of partitioned proven scans, 8 to 14% slower than a sequential scan).
- Out of reach here: managed Postgres services, more than one real machine, more than 10M rows, Citus.

Commits: pg_proven `78e9f0f` (round 28: preload checks, `cache_dir`, EXPLAIN ANALYZE, round 27's notes, X66 to X68);
open-search-bench `15591e7` (the round 28 critique), REPORT's rows on running it and on damage, the `cache_dir` note, and
this entry.

## P140. Task 218: the price of the rows a scan hands out; red team round 29 (2026-12-16)

**The question.** P137 found that a MergeAppend of the proven scans of 16 partitions, under a filter the index does
not hold (`g = 3`, 1 row in 60) and LIMIT 100, took 8% to 14% longer than a sequential scan, yet was priced 8 times
lower. Where does the time go?

**Where it goes (`lab/vec/partlimit.py`, pg-fold, Cohere 1M as halfvec(768) in 16 hash partitions of 62,500 rows).**
- The new EXPLAIN ANALYZE lines (P139) show one search a partition, reading every list (about 976 of 976), exact.
  Each partition's first row took 8 to 20 ms, so the merge returned its first row after 180 to 250 ms.
- One partition alone (EXPLAIN ANALYZE, warm): with no filter, LIMIT 10 took 1.4 to 2.4 ms and LIMIT 100 took 5.7 to
  7.9 ms. Under `g = 3`, LIMIT 2 (about 190 rows handed out) took 4.4 to 7.3 ms, and LIMIT 10 (about 700 rows) took
  13.5 to 22.7 ms. So the time grows with the rows the scan hands out: about 18 to 30 us a row.
- `perf` cannot record on this kernel. Sixty stack samples with gdb during the merge at LIMIT 100 put 49 in the
  proven search (first level, read checks, sorting the candidates, deeper levels) and 9 in heap fetches.
- The unpartitioned sweep shows the same cost (P137's numbers at LIMIT 10): 45 ms at 10% (100 rows handed out) and
  73 ms at 1% (1,000 rows), so each of those rows cost about 31 us. At LIMIT 100 (below), the rows past the first
  1,000 cost 6.3 to 8.7 us each.

**The price.** amcostestimate priced those rows only for their table pages: a page a row at `random_page_cost`.
- That is close to right for the rows past a search's first 1,000 at `random_page_cost` 4, but not at 1.1. It is
  far too low for a search's first rows, which make the search refine more candidates.
- So the merge at LIMIT 100 was priced 27,334 for 255 to 276 ms, and the sequential scans 206,546 (parallel) and
  213,275 (serial) for 258 to 282 ms.
- Worse, the sweep at LIMIT 100 found misplans of up to 5 times. The run used `lab/vec/pricesweep.py`, now with
  `--limit` and a third filter kind, "stats": an expression that Postgres has statistics for (CREATE STATISTICS)
  and that no index serves, so the other plan is a sequential scan.

| filter, LIMIT, random_page_cost | before (15b217fd): plan, ms | proven forced, ms | other plan, ms |
|---|---|---|---|
| stats 0.1%, 100, 1.1 | proven, 756 | 667 | seq, 149 |
| stats 0.3%, 100, 4 | proven, 253 | 255 | seq, 262 |
| served 1%, 10, 4 | proven (P137) | 67 to 73 | bitmap, 15 to 17 |

**The change (pg_proven c2; library 014bc9b4, then with round 29 below 1f17e1d5).** In the branch that prices the rows a scan hands out under such a
filter (not under a join, not a parameterized path), the work of those rows is added to the price, before the
first row:
- 6.5 us for each row handed out, plus 0.027 us a dimension for each of the first 1,000 (27 us at 768 dimensions);
- 0.016 us for each row of the index, for the search of every list;
- converted at 1.3 us a sequential page, the time of a page read from the OS cache on this machine.

**After (library 014bc9b4; `pricesweep.py --nq 6`, LIMIT 100 and 10, at `random_page_cost` 4 and 1.1).** In every
row the planner took the faster plan or one within this machine's noise (about 10%). The misplans above:

| filter, LIMIT, random_page_cost | after: plan, ms | proven forced, ms | other plan, ms |
|---|---|---|---|
| stats 0.1%, 100, 1.1 | seq, 140 | 635 | seq, 135 |
| stats 0.3%, 100, 4 | seq, 190 | 249 | seq, 211 |
| stats 0.3%, 100, 1.1 | seq, 143 | 272 | seq, 148 |
| served 1%, 10, 4 | bitmap, 14.7 | 66.6 | bitmap, 15.9 |
| served 1%, 10, 1.1 | bitmap, 16.8 | 72.6 | bitmap, 17.2 |

Where the plan stayed the proven scan, the two plans were within noise: stats 1% to 10% at LIMIT 100 (119.6 to
133.5 ms against 133.9 to 142.5 ms for the sequential scan at 1%), served 3% and 10%. The filters Postgres cannot
estimate ("unserved") keep the proven scan: their guessed share (a third) makes few rows to price.

**Partitions (task 218), after.** The merge at LIMIT 100 is priced 184,238 against 206,546 for the parallel
sequential scan, and still chosen. In 12 timed queries a plan it took 254.6 ms, against 267.2 ms for the parallel
sequential scan and 281.9 ms for the serial one. At LIMIT 10 the merge (priced 51,014) took 127.2 ms, against 120.9
and 122.4 ms. In a 90-query run under gdb's sampler (warm), the merge took 248 ms at the median. So the 8% to 14% of
P137 (8 queries a plan) was mostly noise: the plans are within 5% of each other, and now so are their prices.

**Tests.**
- X61 checked that LIMIT 100 took the merge. Under the honest price either plan may be chosen there: its own times
  were 85 to 102 ms for the merge against 79 to 89 ms for the parallel sequential scan. It now checks the share at
  LIMIT 10, where a whole-LIMIT price would still lose the merge, and logs LIMIT 100's plan and times; both exact.
- X69 (new) is the first misplan at test size: 200,000 Cohere rows as halfvec(768), a filter with statistics that
  keeps 0.6%, LIMIT 100, `random_page_cost` 1.1. The planner must not take the proven scan, its plan must be faster
  than the proven scan forced, and its rows must be exact.
- On library 014bc9b4: 45 of 46 plan-sensitive tests passed (X13 to X21, X29, X35, X37, X42, X46, X49, X58, X59, X61,
  H2, Q4). X69 failed on a fault of its own (a `%` in a query with parameters); fixed, it passed on 1f17e1d5: the
  plan a parallel sequential scan, 55.9 ms, against 134.1 ms for the proven scan forced. On the round 28 library
  (15b217fd) it fails: the plan is the proven scan, 168.5 ms.
- X61 on 1f17e1d5: LIMIT 10 the merge, 31.4 ms, against 79.8 ms with index scans off; LIMIT 100 the sequential scan,
  72.8 ms, against 76.9 ms.

**Limits.** The constants come from one 4-core x86 machine and from Cohere's 768-dimension rows; other dimensions
were checked only at 32 (X61). The work is priced only where the old price already priced the pages: not under a
join or for a parameterized path, where the LIMIT does not bound the scan.

**Red team round 29** (`research/vec/critics/12-round29.md`; a read-only sub-agent on pg_proven 78e9f0f) found no
HIGH item. By the bar agreed for this work, a fresh round that finds no new HIGH objection this machine can test, the
red-team loop is done. It found three MEDIUM items, all in pg_proven's background workers, and all now fixed:
- *A1: the preload check ignored SIGTERM.* It kept pgrx's handler, which only sets a flag, and its reads looked only
  at Postgres's interrupts. `pg_terminate_backend` returned true and the check went on; a fast shutdown waited for its
  whole startup read. Now SIGTERM is Postgres's `die`, as in the other workers, so the check ends at its next 32 MB.
  The read ticks also exit when the postmaster has died.
- *A2: a database's or role's timeouts reached the workers.* `ALTER DATABASE ... SET transaction_timeout` applies to
  a worker's connection too, and only the REINDEX worker overrode it. A verification longer than the timeout was
  ended every time, and the fold, rebuild and view workers were exposed too. Now every worker overrides the timeouts,
  as autovacuum does (`worker_settings`).
- *A3: the startup read and the check's own fold-forward held a snapshot,* the half of round 28's A1 that was left: on
  a standby, a recovery conflict. Now the check pops its snapshot for the whole per-index loop, and lets go of the
  catalog snapshot before any read of a file. The first build of this fix let it go too late: `forward_in_worker`
  maps a cache it finds, and that map is the first whole read. X70 caught it (`backend_xmin` 758).
- *LOW items fixed:* a verification is no longer queued while another database verifies (one check a second started
  meanwhile, A5); the monitoring views are granted to `pg_monitor`.
- *Documented:* the connection a check holds while it reads (DROP DATABASE fails meanwhile, A4); the sum of the
  workers' caps, 10 at the defaults against Postgres's default `max_worker_processes` of 8 (A6); pacing in 32 MB
  steps; and corrections to the module comment, the README and REPORT rows 73, 86 and 110 (B1 to B5).

**The new tests.**
- *X70* holds a check's startup read (`proven_pause_whole_read`). On 1f17e1d5: `backend_xmin` null,
  `pg_terminate_backend` ended the check in 0.1 s, a later check was held, and a fast shutdown ended in 0.1 s. On the
  round 28 library: `backend_xmin` 758, the terminate did not end it in 3 s, and the fast shutdown did not end in 15 s.
- *X71* sets `transaction_timeout` on the database: 300 ms during a verification at 1 MB a second, 50 ms during a fold
  worker's fold and a rebuild after the cache was removed. On 1f17e1d5: the `verify:` line came, the fold and the
  rebuild finished, and the log shows no transaction timeout. On the round 28 library: no `verify:` line, and 12
  FATALs "terminating connection due to transaction timeout".
- Related tests on 1f17e1d5 (before the last fix, on bd1cb5cc): X66, X67, X68, V2, S1, S2, X31, A5, W1, W2, Q1, Q1b,
  Q1f, Q1d, X61, P3, P4, X2 and X65 passed; S2 and X2 again on 1f17e1d5.

**The gate (library 1f17e1d5, pg_proven `965b022`).** The whole once.py on Postgres 18 passed 290 of 290. On Postgres 17, 283 passed, X21 failed, and 2 were skipped: P3
and P4 as one (they need a 0.2.0 binary built for 17), and X68 (it needs Postgres 18's EXPLAIN hook). `sql/check.sql` stopped at its
tenant check on both versions. The fuzzer ran 15 minutes on 149 tables: no wrong exact row, and 3 short approximate
results, all of the known class K1 (a cursor with no LIMIT under `proven.probes`).

Both failures were in the tests' plan checks, not in the rows returned, and both came from the new price:
- check.sql's `tenant_cond` checks which equalities the index takes as conditions, and it required the index's plan.
  On 12,000 rows, the post-filter `org = 'org 12' AND id % 2 = 0` (Postgres guesses that `id % 2 = 0` keeps 0.5%)
  now makes a sequential scan and sort the planner's choice. The function now forces the ordered scan, as
  `tag_cond` already did.
- X21 tests the share test under a MergeAppend of eight partitions' scans. On Postgres 17 the planner now takes a
  Gather Merge over a Parallel Append of the same eight scans, each of which drains its partition. Over 20 queries,
  the "planted" filter took 46.0 ms a query that way, against 45.7 ms for the forced MergeAppend and 45.4 ms for a
  sequential scan; the "tenants" filter took 54.3 ms, against 65.3 and 59.6 ms. So that choice is as fast or faster.
  X21 now turns sorts off, so that it tests the MergeAppend. Postgres 18 took the MergeAppend without that.
  (Postgres prices the sequential scan here at 3,143, a ninth of the MergeAppend's 28,234, though both take 45 ms:
  it counts `meta->>'t'` on each row as one operator call.)

Once its tenant check passed, check.sql stopped at two more places:
- Its `proven.cache_dir` section set the directory with `ALTER SYSTEM` and a reload. Since pg_proven `78e9f0f`
  (round 28; once.py X67) the directory a server started with holds until it restarts, so that section failed on
  `78e9f0f` too; round 28's gate did not run check.sql. check.sql, which cannot restart its server, now checks that a reload changes nothing: a build and a fold still write to
  pg_proven, nothing is made in the new directory, and searches are exact. The rest moved to a new once.py test,
  X72, which restarts the server: a cache made before is found; a build writes to cache_dir, under one directory
  for the cluster; a fold moves a cache there and removes the old one; DROP INDEX removes it; a directory that
  cannot be made sends builds and folds to pg_proven; and a fold's file (a VACUUM's mask) left in cache_dir by an
  undone fold is not taken after the fold is done again in pg_proven. On a restart that moves the directory, an
  index whose cache was in the old one has none until the first search's rebuild from the table makes it again.
  In X72's first version, a fold made before that rebuild wrote no cache file; X72 now waits for the rebuild.
- Its plan cache check (a prepared statement with `id < $2`, 8,000 rows) required the index's custom plan after 8
  runs. Now a sequential scan and sort costs less than that plan too, so the plan cache took a generic sequential
  plan. The check now turns sequential scans off for that step, so that it tests the plan cache's choice between
  the index's plans, as the steps after it already did.

After these fixes, on the same library: X21 and X72 passed on Postgres 17 and 18, and check.sql ran to its end on
Postgres 18, with and without the preload library, and on 17 (189 steps each, no query differing). So once.py passes
291 checks on Postgres 18; on 17, 285 pass and 2 are skipped. The library and SQL files are installed in pg-F,
pg-fold, pg-sb and pg-T.

**Still open.**
- Round 26's A2, A6, A7 and A9; round 27's A5 and A6; round 28's leftovers (TRUNCATE-like statements start checks;
  an invalid database fails a check's connection; a crash restart keeps the `cache_dir` value); round 29's A4 and A6,
  documented.
- The fuzzer's approximate classes K1 and K4.
- Out of reach here: managed Postgres services, more than one real machine, more than 10M rows, Citus.

Commits: pg_proven `965b022` (task 218's price; round 29's A1, A2, A3 and A5 and the grants; once.py X69 to X72;
check.sql brought up to date); open-search-bench `8cb7cf1` (the round 29 critique; `pricesweep.py`'s "stats" kind),
REPORT rows 73, 86, 89 and 110, and this entry.
