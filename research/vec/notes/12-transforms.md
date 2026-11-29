# 12. The basis and the centre (scout t)

Written incrementally; the last section says where it stands. Scripts: `lab/vec/scratch/t/`,
ideas: `lab/vec/ideas/t_*.py`. All numbers are Cohere 100k, k = 10, the hill's 100 train queries.

"Proxy" below means: float coordinates (no codes), share of rows whose first-level bound is at or
below the true 10th distance. The baseline's proxy is 61.5% / 24.5% / 7.50% for a head of
64 / 96 / 128 coordinates (the int8 baseline on the hill is 8.4% at 128).

## 1. What the tail is made of (measured before any idea)

- Queries and rows have the same distribution here. Query mean and data mean differ by
  |dq|^2 = 0.0007 (of a centred energy of 0.304); query energy per PCA coordinate over data energy
  is 1.0 +- 0.1 everywhere (correlation of log energies 0.9995); tail energy beyond 128 is 0.0874
  for rows and 0.0879 for queries. So there is nothing for a query-aware basis to find on this
  set: seeds 1, 5 and 6 are settled by this one measurement (ordering by query energy x data energy
  moves 1 coordinate of 128).
- Survivors are steep in the tail: 64 -> 96 -> 128 -> 160 -> 192 coordinates leave
  61% -> 24.5% -> 7.5% -> 2.2% -> 0.65%. Between 96 and 128 the tail energy falls 23% and
  survivors 3.3x: d ln(survivors) / d ln(tail energy) is about 4.4. **A transform that takes 10%
  off |A_rest| x rho takes a third off the survivors.**
- The rows that survive are not rows with long tails: their rho^2 is 0.87 of the mean. They are
  rows with a small margin. The cosine between query tail and row tail among survivors is 0.02,
  so the bound gives away the whole product |A_rest| x rho, and nothing but making that product
  smaller helps.
- Per query, survivors at 128 run from about 0 to 33% (median 4.7%, mean 7.5%, p90 16.7%), and
  correlate 0.70 with the query's own tail energy.

## 2. Proxy results

| transform | 64 | 96 | 128 | query-side cost |
|---|---|---|---|---|
| global PCA, data mean (baseline) | 61.5% | 24.5% | 7.50% | one 768x768 product |
| PCA of rows weighted |B|^-2 (and ^-1, ^-3, ^-4, ^-6, ^+1) | 61.6% | 24.4% | 7.39% (7.34-7.59) | same |
| k-means lists (16), rows centred on their list, global PCA | 61.3% | 24.5% | 7.5% | + one inner product per list |
| same, PCA of the residuals | 63.1% | 25.0% | 7.7% | same |
| local PCA per list, 4 / 16 / 64 / 256 lists | 64 / 60 / 53 / 37% | 26 / 24 / 20 / 11% | 7.4 / 6.9 / 5.6 / 2.7% | a 128x768 product per list |
| **balanced pair per list**, 4 / 16 / 64 / 256 lists | 54 / 46 / 35 / 15% | 20 / 16 / 11 / 3.8% | **6.0 / 4.75 / 3.2 / 1.06%** | a 128x768 product and a tail norm per list |
| global PCA, per list a centre + choice of 128 coordinates + diagonal tail weights, 16 / 64 / 256 / 1024 lists | 61 / 59 / 55 / 50% | 24 / 23 / 21 / 19% | 7.4 / 7.2 / 6.7 / 6.1% | a gather and a weighted norm per list |

Reading of it:

1. Centring rows on a list centre moves the tail only as far as the centre itself has a tail,
   and that grows as lists shrink (seed 3, global PCA basis, head 128): row tail energy 0.0874 ->
   0.0874 / 0.0861 / 0.0842 / 0.0813 and survivors 7.50% -> 7.5 / 7.27 / 6.88 / 6.37% at
   16 / 64 / 256 / 1024 lists; the dataset's own 316 lists give 0.0832 and 6.68% (the codes scout
   measured -8% with codes). The lists differ from each other inside the head; a centre of n rows
   carries roughly 1/n of the tail plus a little structure. The centre's inner product costs 768
   floats per list: 2.9 / 11.8 / 47 byte-equivalents a row at 64 / 256 / 1024 lists of 100k rows,
   always more than the survivors it removes are worth (0.23 / 0.62 / 1.13 points). With a list
   every 64 rows it is 72 a row. A PCA of the residuals instead of the data is slightly worse.
2. An orthogonal local basis shortens the rows' tails (0.087 -> 0.070 at 16 lists) and lengthens
   the query's by more (0.085 -> 0.111): the query is not from that list. Net -8% survivors.
3. The **balanced pair** is the right local transform. For any invertible M,
   <a, b> = <M a, M^-T b>, and the pair that minimises E|(M a)_rest|^2 x E|(M^-T b)_rest|^2 for a
   query covariance Sa and a row covariance Sb is, with Sb^1/2 Sa^1/2 = U S V',
   M = S^-1/2 U' Sb^1/2 and M^-T = S^-1/2 V' Sa^1/2: every coordinate i then carries energy s_i on
   both sides, and the optimal product of tails is (sum of the unread s_i)^2. This is balanced
   truncation from control theory (Moore 1981; the square-root method: SVD of the product of the
   two Gramians' factors, projections scaled by S^-1/2, both Gramians become diag(S), the small
   Hankel singular values are dropped). Its directions are those of LeanVec-Sphering (whiten the
   queries, SVD of the whitened data) and, per cluster, of GleanVec; what the bound adds is the
   scaling: for an approximation any scaling of the pair is the same, for Cauchy-Schwarz the
   balanced one is the optimum. It reduces to PCA exactly when Sa = Sb. So globally, with
   queries distributed as rows, **no M beats the PCA rotation** (seed 2 answered: not globally),
   and per list, where Sa is the global covariance and Sb the list's, it beats both the global and
   the local PCA by a wide margin.
4. That gain needs a rotation of the query per list. Diagonal weights and a per-list choice of
   coordinates in the shared PCA basis (the only per-list transform that costs no matrix product)
   keep a tenth of it: the lists' covariances are not diagonal in the global basis.
5. Part of the gain at 256 lists (390 rows each) is memorisation: 128 directions fitted to 390
   rows hold much of any 390 rows. That is legitimate for a bound (the rows are what is stored) but
   it is bought with query-side products, and in the limit of 129 rows per list it is brute force.
   The honest unit is survivors against query-side flops per row.

6. More of section 2's table, measured after the restart (same proxy, head of 128 in all):

| transform (16 classes unless said) | survivors | query-side floats per class |
|---|---|---|
| balanced pair, full (repeat with new classes) | 4.66% | 128x768 + a 640x768 tail |
| balanced head, tail = what the oblique head leaves, unweighted / diagonal weights | 5.14% / 4.89% | 2 x 128x768 |
| **orthonormal "mixed" head**: top eigenvectors of Sa/tail_a + Sb/tail_b, tail by Pythagoras | 5.20% | 128x768 |
| mixed head inside the first 384 PCA coordinates only | 5.29% | 128x384 |
| 64 global PCA coordinates + 64 mixed local ones from the slab [64, 320) | 5.92% | 64x256 |
| 96 global + 32 local from [96, 352) | 6.36% | 32x256 |
| same, 64 classes: full-384 / 64+64 / 96+32 | 4.11% / 4.91% / 5.46% | |
| 96+32, weight on the class side swept 0.3 / 0.5 / 0.7 / 0.9 (the stationary rule gives 6.39%) | 6.58 / 6.40 / 6.39 / 6.44% | |
| 96+32 from [96, 224), **classes chosen for the transform** (k-subspaces, 2 rounds), no centres | 6.15% (k-means classes: 6.60%) | 32x128 |
| same, 32 / 64 classes | 5.79% / 5.46% | 32x128 |
| 112+16 from [112, 176), 32 classes, k-subspaces | 6.25% | 16x64 |
| 120+8 from [120, 248), 256 classes, k-subspaces | 5.44% | 8x128 |
| tail slack as a sum over 2 / 4 / 6 / 20 / 80 blocks of tail coordinates (one norm per block and row) | 7.42 / 7.32 / 7.13 / 6.95 / 5.52% | none; bytes per row instead |

   - The orthonormal mixed head keeps most of the balanced pair's gain for one product per class
     and a free tail norm (Pythagoras). It is LeanVec's eigen-search form (eigenvectors of a
     combination of the two second moments) with the weights fixed by stationarity of the product
     of tails, 1/tail_a and 1/tail_b; the sweep confirms that weight is the optimum.
   - Class centres add nothing once the head is local (6.36% with, 6.39% without).
   - Choosing the classes for the transform instead of for space (each row to the class whose
     head leaves it the shortest tail, heads refitted; Kambhatla & Leen's reconstruction-distance
     partition, Dony & Haykin's subspace classifier) is worth another 7%, converges in two
     rounds, and costs the query nothing.
   - Every doubling of the query-side work buys about 0.3-0.4 points of survivors. At 100k rows
     that sets the best budget near 2 byte-equivalents per row (cost_ram) to 4-8 (cost_per_row).
   - Block norms of the tail do nothing useful: tail coordinates are Gaussian (kurtosis 3.17,
     head 3.12), every row has the same energy profile (overlap of profiles 0.995 at 4 blocks), so
     no rotation of the tail can make rows sparse in different places. This also rules out
     reading coordinates in a per-query order (PDX / BOND style).
7. **Gradient descent over rotations (seed 4) memorises its queries.** A head subspace trained
   on 400 train queries (Stiefel manifold inside the first 256 PCA coordinates, smooth survivor
   count, 120 steps): survivors of the training queries 7.4% -> 3.4%, of the hill's 100 queries
   (never seen) 7.5% -> 13.0%. The head absorbs the training queries' own tail directions. With
   pseudo-queries drawn from the table (4,000, then 20,000, fresh batches of 400, thresholds =
   their 10th nearest other row) nothing is memorised and nothing is gained: real queries go
   7.50% -> 7.67% and 7.50% -> 7.38%. The PCA head is, to within 2%, the optimum of the hill's
   own objective among single orthonormal heads.

## 3. Hill experiments

Baseline 506.24 / 255.64 (cost_per_row / cost_ram), 8.38% of rows outlast the first level. All runs valid
(no bound above the true distance). Layout as the baseline (int8, 16 bytes of numbers a level)
unless said; class heads read 24 bytes of numbers at level 2, whose codes are the global
coordinates [m0, 256).

| idea | what changed | cost_per_row | cost_ram | level-1 survivors | verdict |
|---|---|---|---|---|---|
| `t_check` | class code path, one class, no local head | 507.09 | 256.32 | 8.38% | reproduces the baseline (+8 bytes declared at level 2) |
| `t_wpca` | head from PCA with rows weighted by norm^-2 | 504.94 | 255.02 | 8.25% | level; not worth a second pass over the data |
| `t_centre` | query centred on the queries' mean, rows on the data mean | 506.50 | 255.73 | 8.40% | level (the two means coincide) |
| `t_qmix` | query-aware head from 400 held-back train queries (LeanVec eigen-search form) | 600.22 | 300.43 | 18.2% | **worse**: 400 queries in 768 dimensions give a rank-deficient second moment, and the head fits them |
| `t_learn` | head trained by gradient descent on survivors of 400 held-back train queries | 567.83 | 284.02 | 14.3% | **worse**: memorises its training queries (3.4% on them) |
| `t_c16_96_32` | 16 k-means classes with centres, head 96 global + 32 local from [96, 352) | 503.14 | 260.37 | 7.11% | class work 8.2 a row eats the gain |
| `t_k16_96_32` | 16 transform classes (k-subspaces), no centres, slab [96, 224) | 497.05 | 255.26 | 6.94% | wins on the first, level on the second |
| `t_k64_96_32` | same with 64 classes | 499.34 | 262.75 | 6.13% | class work 15.7 a row at 100k; at 1M rows the same classes cost 1.6: 485.2 / 248.6 |
| `t_k32_112_16` | 32 transform classes, head 112 global + 16 local from [112, 176) | 495.12 | 252.69 | 7.04% | **kept: wins on both** (class work 2.0 a row) |
| `t_k64_0_128` | 64 transform classes, fully local head (128 directions from the first 256) | 600.43 | 371.40 | 4.96% | scale test: class work 125.8 a row at 100k; without it 474.6 / 245.6, so it needs about 10M rows to beat the 96+32 head |
| `t_fixed144` | control: baseline with a first level of 144 for every query | 478.83 | 252.26 | 4.60% | the best single width for cost_ram |
| `t_fixed160` | control: first level of 160 for every query | 471.23 | 258.03 | 2.55% | the best single width for cost_per_row |
| **`t_width`** | **first-level width per query** (96/128/160/192) from the query's tail norm and norm | **466.72** | **246.42** | 3.64% (mean width 143) | **kept: best of this note; beats the best fixed width on each list at once** |
| `t_width16` | same with 8 cuts, every 16 from 96 to 208 | 468.62 | 245.03 | 4.15% (mean width 139) | a wash: the prediction, not the grid, is the limit |

The class work is charged as a group stage of float32 (m1 x |S| x 4 bytes per class at 1.5,
share = 1 / class size); it is the first number in each run's `raw`.

Not scored, on purpose: list-centre residuals (the codes scout measured them; the proxy in
section 2 agrees that the centre's inner product costs more than it removes), per-list diagonal weights (proxy gain 11% at 256 lists, less than its
bytes), block tail norms (proxy), the full balanced pair (two products per class; 100k rows
cannot pay for one).

### The width per query (`t_width`)

The one thing about the tail that is known before the scan starts is the query's half of it.
Survivors at a fixed 128 run from 0 to 33% across queries and follow the query's own tail energy
(correlation 0.70), so a single width is too wide for half the queries and too narrow for the
rest. The index keeps the tail norm and the merged error norm at four cuts; a log-linear model of
the survival rate on (log |A_rest|^2, log |A|^2), fitted per cut on the 400 train queries the hill
does not score (held-out R^2 0.6), picks each query's cut. In the float proxy it picks
96 / 128 / 160 / 192 for 4 / 53 / 40 / 3 of the hill's 100 queries; on the hill the mean width is 143.

| first level | cost_per_row | cost_ram |
|---|---|---|
| 128 for all (baseline) | 506.24 | 255.64 |
| 144 for all | 478.83 | 252.26 |
| 160 for all | 471.23 | 258.03 |
| per query, model on the query's tail (`t_width`) | **466.72** | **246.42** |
| per query, the best cut in hindsight (float proxy, levels 1-2 only: fixed 128 = 469.8 / 241.1, rule = 436.0 / 233.8) | 428.1 | 229.0 |

So the rule is worth 12 and 6 over the best single compromise (144), and the hindsight row says
a better predictor has as much again to give. The scan has a better predictor than any model of
the query: the survival rate it measures on its first lists. It should set the width from that
(the model here is the floor). The codes, the bound and the inner loop are the baseline's; the
layout change is that the first 192 coordinates of a list are stored as column groups
[0,96) [96,128) [128,160) [160,192), so a narrow query does not pull unread columns through the
cache. It is independent of the codes scout's changes (4-byte numbers, nibble band, residual
byte) and of the class heads below, and should stack with each: on `c_i8_144`'s numbers and last
level it would be about 450 / 233 (arithmetic from the difference between `c_i8_144` and
`t_fixed144`, not a run).

### Class-local heads (`t_k*`)

Index: one byte of class per list, K x m1 x |S| floats of heads; rows as the baseline. Scale
law, from the runs' `raw` (class work is the only term that depends on the table's size):

| rows | best measured configuration | cost_per_row | cost_ram |
|---|---|---|---|
| 100k | 32 classes, 112+16, slab 64 (`t_k32_112_16`) | 495.1 | 252.7 |
| 1M | 64 classes, 96+32, slab 128 (`t_k64_96_32`, class work / 10) | 485.2 | 248.6 |
| 10M | 64 classes, 128 local of 256 (`t_k64_0_128`, class work / 100) | 475.9 | 246.9 |

These are 2%, 4% and 6% of the first score and 1-3% of the second: real, small, and growing
with the table. The 1M and 10M rows are arithmetic on 100k runs: they assume the same classes
leave the same survivors on a larger table (a class of 15,000 rows is fitted less tightly than
one of 1,500, so expect a little less). With a list every 64 rows the classes must stay coarse (a class is thousands
of lists); a per-list rotation of even one direction costs 768 x 6 / 64 = 72 a row.

## 4. Techniques considered

Read in this session (Exa): LeanVec and GleanVec (arXiv 2312.16335, 2410.22347), Dony & Haykin,
Kambhatla & Leen, Effros et al. (abstracts and method sections), two texts on square-root
balanced truncation. Panorama and Zarc as summarised in note 06. The rest are cited from memory
and were not re-read; the search connector was rate-limited for part of the session.

Transform coding and signal processing
- **KLT optimality and its failure** (Effros, Feng, Zeger 2004: the KLT is not the best transform
  for non-Gaussian sources). Does not transfer: the tail coordinates here are Gaussian (kurtosis
  3.17), which is the case where the KLT *is* optimal; measured, no global rotation beats it.
- **Adaptive / switched transforms** (Dony & Haykin 1995, "optimally adaptive transform coding":
  classes with their own KLT and a subspace classifier; Kambhatla & Leen 1997, VQPCA with the
  reconstruction distance as the partition's distortion). Transfers: this is the class-local head,
  and their assignment rule (row to the class whose subspace leaves the least) is worth 7% of
  survivors over k-means classes. What they do not have is the query: for a bound the class
  transform must also keep the *query's* tail short, hence the mixed head.
- **Energy-compaction measures, sparse orthonormal transforms, mode-dependent transforms**
  (video coding). Do not transfer: they need blocks whose energy sits in different places for
  different inputs; the profile of tail energy over blocks is the same for every row (overlap
  0.995).
- **Lapped / fast structured transforms, butterfly factorisations** (Dao et al. 2019). Would make
  a class rotation cost |S| log |S| instead of m1 |S|; not tried (needs gradient training per
  class). Worth it only if class heads are adopted at scale.
- **Partial distance elimination and norm-pyramid bounds from VQ encoding** (Bei & Gray 1985;
  equal-average equal-variance search). The block-norm tail bound is their bound; measured, 4
  blocks buy 2% of survivors and 80 blocks 26% for 80 bytes. No.

Statistics and numerical linear algebra
- **Generalised eigenproblems of two covariances / balanced truncation** (Moore 1981). The closed
  form for the best non-orthogonal pair; equals PCA here globally, wins per class. Transfers as
  the theory; the practical form is the orthonormal mixed head.
- **CCA, PLS, Fukunaga-Koontz, common spatial patterns.** Same family (simultaneous
  diagonalisation of two second moments); balanced truncation is the member whose objective is
  the product of tails. Nothing further.
- **Whitening.** Whitening the query is LeanVec-Sphering's scaling; for a Cauchy-Schwarz tail
  the balanced scaling dominates it by construction.
- **Common principal components** (Flury 1984; joint diagonalisation). One basis in which every
  class's covariance is as diagonal as possible would let per-class *selection* of coordinates
  (a gather, no product) stand in for a class rotation. In the PCA basis selection keeps a tenth
  of the gain. Not tried: a Jacobi sweep over 768 dimensions and 256 matrices is minutes per
  sweep in numpy. The most interesting untested idea in this note.
- **Oblique projections.** Covered by the balanced pair: head = oblique projector, tail =
  what it leaves, with diagonal weights (4.89% against 4.66% for the full pair, 16 classes).

Learned transforms in vector search
- **OPQ** (Ge et al. 2013). Balances variance across subspaces for product quantisation: the
  opposite of front-loading. Does not transfer (Panorama says the same, note 06).
- **LeanVec / LeanVec-OOD / LeanVec-Sphering / GleanVec** (Tepper et al. 2023-24). Query-aware
  projections; GleanVec is the per-cluster version with eager per-cluster query projections. The
  directions transfer (see section 2); the query-awareness does not on this set (queries are
  distributed as rows), and fitted on 400 queries it is harmful (`t_qmix`, 600 / 300). LeanVec
  trains on 10^4 queries (13 x d at 768) and names d as the minimum; 400 is under it.
- **ScaNN's anisotropic loss** (Guo et al. 2020). Weights quantisation error along the query
  direction; it is about codes of read coordinates, not the unread tail. For the codes scout.
- **Matryoshka embeddings** (Kusupati et al. 2022). Front-loading done by the model; if the
  embedding model offers it, the "basis" is free and the tail is shorter than PCA's can be
  (PCA is linear). Outside what an index can do to given vectors; worth one measurement on a
  Matryoshka-trained set.
- **Panorama's learned Cayley / Robin Hood rotations** (note 06). For flat storage their paper
  says PCA prunes best; agreed, measured.
- **Optimisation on the Stiefel manifold** (seed 4). Done; it memorises a small query set and
  finds nothing with a large one.
- **PDX / BOND per-query dimension order.** Needs per-block tail norms; dead by the block-norm
  measurement. The useful per-query freedom is *how many* coordinates, not which.

Residual and local models
- **Residuals to a list centre** (IVF residuals; LOPQ; PQR-Search's residual margin). Tail moves
  1/n of itself for lists of n rows; never pays its inner product.
- **Local PCA / mixtures of PCA** (Kambhatla & Leen; Tipping & Bishop; Zarc's local
  projections). Orthogonal local PCA is the wrong objective for a bound (it lengthens the
  query's tail more than it shortens the rows'): 6.9% against 5.2% for the mixed head at the same
  cost, 16 classes.
- **Zarc / GleanVec at scale.** Their gains (5.6x fewer survivors on DINOv2) are consistent with
  what the balanced pair shows at 256 classes here (7x), and are paid for the same way.

## 5. Where it stands

Files: ideas `t_lib.py` (shared), `t_width.py`, `t_width16.py`, `t_fixed144.py`, `t_fixed160.py`,
`t_k32_112_16.py`, `t_k16_96_32.py`, `t_k64_96_32.py`, `t_k64_0_128.py`, `t_c16_96_32.py`,
`t_wpca.py`, `t_centre.py`, `t_qmix.py`, `t_learn.py`, `t_check.py`; proxies
`lab/vec/scratch/t/a07`-`a13` (the first six proxy scripts were lost with /tmp in the restart;
their numbers are in sections 1 and 2). In `log.tsv` the first `t_wpca` row has a cut note; the
row after `t_learn` repeats the run with the full one.

- Best of this note: `t_width`, **466.72 / 246.42** (baseline 506.24 / 255.64): baseline codes
  and bound, first-level width chosen per query from the query's own tail norm. Second:
  `t_k32_112_16`, 495.12 / 252.69: 32 transform classes with a 16-coordinate local head. The two
  are independent of each other and of the codes scout's changes.
- Answers to the seeds. (1) Query-aware basis: nothing to find, queries are distributed as
  rows; harmful when fitted on 400 queries. (2) Non-orthogonal pairs: the optimum is the balanced
  pair, which is the PCA rotation globally and a real gain per class. (3) Per-list centring: the
  tail moves by about 1/rows-per-list; never pays. (4) Gradient descent over rotations: PCA is
  already the optimum; small query sets are memorised. (5) The centre: the data mean. (6) Order
  of coordinates: PCA order. The transform that certifies the most at no query cost is the one
  already there; what was loose was using one width, and one head, for every query and row.
- What I would try next, in order: (a) set the width from the survival rate measured on the
  scan's first lists instead of from a model (the hindsight ceiling is another 8 / 5 below the
  rule in the proxy), and do it on the codes scout's nibble layout; (b) a common-principal-
  components basis so that class heads become a per-class choice of coordinates, with no product
  at all; (c) class heads on a 1M table, where their work is a tenth per row; (d) one measurement
  on a Matryoshka-trained embedding set.
- For the other scouts. Bounds: block norms of the tail and any per-query coordinate order are
  dead here (Gaussian tail, identical profiles). Codes: list residuals shorten code steps but
  the tail only by 1/n. Skipping: the classes that help the transform are not compact in space
  (k-subspaces), so they are useless as groups to skip. Probabilistic: a query's survival rate
  is predictable from the query alone with R^2 0.6 (log-linear in its tail energy and norm),
  which is a free prior for any per-query calibration.
- Caveats. Proxy numbers are float bounds at the true threshold; int8 survivors are about 1.12x
  the proxy. Class work is priced as float32 bytes at the hill's 1.5; a matrix-vector product on
  cache-resident data may be cheaper than a streamed byte, which would favour class heads. The
  width rule uses the hill's two price lists to weigh a byte against a survivor; with other
  prices the thresholds move, the mechanism does not. The real scan's bar is looser than the
  hill's threshold early on (13.8% outlast level one at 100k, not 8.4%), which shifts every
  width up and makes both kept ideas worth more than scored.
