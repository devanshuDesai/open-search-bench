# 15. Certificates that can fail only like a hash collision

Scout `p`, 2026-11-27/28. Idea files `lab/vec/ideas/p_*.py`; exploration scripts
`lab/vec/scratch/p/` (`check.py`: the law and the quantiles; `grid.py`: many layouts and deltas in
one pass with the scorer's own cost formula). Scores are `cost_per_row / cost_ram` on the train
queries of `cohere-100k`; baseline **506.24 / 255.64**.

## 1. Answer first

- A rigorous second tier exists, with explicit constants, at any delta: section 2. It holds for any
  data and any query that does not depend on the index's random rotation.
- At delta = 2^-64 per (query, row) pair it is worth **440.16 / 232.05** (-13.1% / -9.2% on the
  baseline; -8.6% / -9.1% on the best deterministic layout of the same family, 481.4 / 255.4): an
  int8 head of 64 PCA coordinates, the signs of the next 256 coordinates after a Haar rotation of
  that block alone, Cauchy-Schwarz on the last 448, all in one dense pass of 152 byte-equivalents.
- The gain is modest because the bound's width grows like sqrt(ln(1/delta)): at 2^-64 it is 8.4
  standard deviations of the estimator's error (3.1 at PQR-Search's 0.01 a query). With the layout
  re-tuned for each level: 2^-32 gives 421.57 / 206.72, 0.01 a query 388.09 / 182.95, 2^-128
  460.85 / 250.32.
- What makes it work here is the layout, which is not RaBitQ's or PQR-Search's: keep the
  deterministic PCA head (a random rotation of everything throws the energy compaction away) and
  rotate only a block of the tail. The exact law of the error (PQR-Search's) matters as much: the
  sub-Gaussian form of the assignment's sketch leaves 2.3x more survivors at 2^-64.
- It does not belong in the second level (501 / 250), nor over the whole tail (534 / 336), nor over
  the whole vector without a head (545 / 309), nor as random projections (577 / 330): section 4.
- All of it assumes the head and the signs are read in one sweep at the scorer's prices (section 5).

## 2. The theorem

### 2.1 Statement

Let `m >= 4`, `o` and `u` any two unit vectors of `R^m` with `rho = <o, u>`, and `Q` a random
orthogonal `m x m` matrix distributed by Haar measure, independent of `(o, u)`. Let `x` be any unit
vector that is a function of `Q o` alone (and of coins independent of `Q`): the *code* of `o`. Put
`c = <x, Q o>` and assume `c > 0`. Define

    est = <x, Q u> / c,        kappa = sqrt(1 - c^2) / c.

**(a) Identity** (RaBitQ, Gao & Long 2024, eq. 12). `est = rho + sqrt(1 - rho^2) * kappa * U`, where
`U = <w, Q e>`, `e = (u - rho o) / sqrt(1 - rho^2)` and `w = (x - c Q o) / sqrt(1 - c^2)`.

**(b) Law.** Conditionally on `Q o` (hence on `x`, `c`, `w`), `U` is distributed as one coordinate of
a uniformly random point of the unit sphere of `R^(m-1)`: density
`f(v) = (1 - v^2)^((m-4)/2) / B(1/2, (m-2)/2)` on `[-1, 1]`, i.e. `U^2 ~ Beta(1/2, (m-2)/2)`. The law
does not depend on `o`, `u`, the code or `c`.

**(c) Tail, explicit.** For `0 < t < 1`,

    P[U <= -t] = P[U >= t] <= T_m(t) := (1 - t^2)^((m-2)/2) / ( t * (m-2) * B(1/2, (m-2)/2) ),

with `B(1/2, a) = Gamma(1/2) Gamma(a) / Gamma(a + 1/2)`. (Also `<= exp(-(m-1) t^2 / 2)`, the
classical cap bound, Ball 1997 Lemma 2.2; it is looser.)

**(d) Certificate.** Fix `delta` and let `t = t(m, delta)` be the root of `T_m(t) = delta`. With
probability at least `1 - delta` over `Q`,

    rho <= R(est, s) := ( est + s * sqrt(1 + s^2 - est^2) ) / (1 + s^2)   if est < 1,   else 1,
    s = t * kappa.

Consequently, for vectors `a, b` of any norm with `o = b/|b|`, `u = a/|a|`:
`<a, b> <= |a| |b| R(est, s)` except with probability `delta`.

**(e) Search.** If every probabilistic test of a (query, row) pair has failure probability at most
`delta`, a row is tested by `S` such stages, and rows are dropped only when a lower bound exceeds a
threshold that is never below the true k-th distance, then for every query that does not depend on
`Q` the scan returns the exact k nearest rows except with probability at most `k * S * delta`
(here `S = 1`, `k = 10`: `2^-60.7` at `delta = 2^-64`; `delta = 2^-67.4` buys `2^-64` a query and
raises `t` by about 2%).

Numbers (`check.py`; `t sqrt(m-1)` is the width in standard deviations of `U`; `R(0, s)` is the
slack left on a block whose true cosine is 0, as a share of Cauchy-Schwarz, for a sign code,
`kappa = 0.755`):

| m | delta | t (this note) | t (2 exp(-(m-1)t^2/2) = delta) | t sqrt(m-1) | R(0, s) |
|---|---|---|---|---|---|
| 128 | 2^-64 | 0.694 | 0.84 | 7.8 | 0.46 |
| 256 | 1e-3 | 0.194 | 0.24 | 3.1 | 0.145 |
| 256 | 2^-32 | 0.377 | 0.42 | 6.0 | 0.27 |
| 256 | 2^-64 | 0.527 | 0.59 | 8.4 | 0.37 |
| 256 | 2^-128 | 0.700 | 0.84 | 11.2 | 0.47 |
| 640 | 2^-64 | 0.348 | 0.38 | 8.8 | 0.25 |
| 768 | 2^-64 | 0.320 | 0.34 | 8.9 | 0.235 |

### 2.2 Proof

(a) Write `u = rho o + sqrt(1 - rho^2) e` with `e` a unit vector orthogonal to `o` (if `|rho| = 1`
then `est = rho` and there is nothing to prove). Then `<x, Q u> = rho c + sqrt(1 - rho^2) <x, Q e>`.
Since `Q e` is orthogonal to `Q o`, `<x, Q e> = <x - c Q o, Q e>`, and `|x - c Q o|^2 = 1 - c^2`.
Divide by `c`. (If `c = 1` the code is exact.)

(b) For every fixed orthogonal `G`, `G Q` has the law of `Q`, so the pair `(Q o, Q e)` is uniform on
the orthonormal 2-frames of `R^m` (the invariant law on a homogeneous space is unique). Hence given
`Q o = y`, the vector `Q e` is uniform on the unit sphere of the hyperplane `y^perp`, a sphere of
`R^(m-1)`. `w` is a unit vector of that hyperplane fixed by `y` and the code's own coins. The inner
product of a fixed unit vector with a uniform point of the sphere of `R^k` has density proportional
to `(1 - v^2)^((k-3)/2)`; put `k = m - 1`. That law is the same for every `y`, so `U` is independent
of `(Q o, x, c)`: one may condition on the stored `c`.

(c) On `[t, 1]`, `1 <= v/t`, so
`P[U >= t] <= (1/t) * integral_t^1 v f(v) dv = (1 - t^2)^((m-2)/2) / (t (m-2) B)`, the integral
being elementary. Symmetry of `f` gives the other side. `check.py` integrates `f` numerically: at
the `t` solving `T_m(t) = 2^-64` the exact tail is `2^-64.01` to `2^-64.02` for `m` from 64 to 768,
so nothing is lost; `log T_m` needs only `lgamma` and `log1p`, so it can be evaluated to 1e-12 in
double precision and no incomplete-beta routine has to be trusted at 1e-39.

(d) On `{U >= -t}`, by (a), `rho - s sqrt(1 - rho^2) <= est`. With `rho = cos(theta)`,
`theta in [0, pi]`, the left side is `sqrt(1 + s^2) cos(theta + alpha)`, `alpha = arctan s`, which
decreases on `[0, pi - alpha]`. The smallest admissible `theta` is
`max(0, arccos(est / sqrt(1 + s^2)) - alpha)`, whose cosine is `R(est, s)`. (`est < -sqrt(1+s^2)`
cannot happen on the event.) `R` increases in `est` and in `s`, so rounding either up is safe.

(e) A wrong answer needs a true neighbour `x_i` dropped, so some stage's bound for the pair
`(q, x_i)` above the threshold in force, which is at least the true k-th distance, which is at least
`|q - x_i|^2`: that stage's bound failed for that pair. Union over `k` neighbours and `S` stages
(the argument of ADSampling and PQR-Search: over the k neighbours, not over the n rows). The
threshold may depend on `Q` (PQR-Search, Theorem 5): only "never below the true k-th distance" is
used.

### 2.3 Where the constants come from, and what is prior art

- (a) and the fact that the error is one coordinate of a random direction: RaBitQ (arXiv
  2405.12497, Lemma 3.1, Theorem 3.2). The paper states the tail as `2 exp(-c0 eps0^2)` with `c0`
  "a constant" and uses `eps0 = 1.9` by experiment; Extended RaBitQ (2409.09913) and SAQ
  (2509.12086) restate it the same way. ADSampling (2303.09855, Lemma 3.1) has the same
  unspecified `c0`.
- (b) exactly, "for any code that is a function of the rotated vector", with Beta quantiles:
  PQR-Search (arXiv 2611.07579 v2, section 3.1 and appendix A.1), which also has (e) and the factor
  `sqrt(1 - rho^2)` in its test. So (a), (b), (e) are prior art; I re-derived them and checked (b)
  on 3M real pairs (variance `0.9992/(m-1)`, kurtosis 2.977 against 2.977, tail frequencies at
  1e-2..1e-6 within sampling error of the exact law).
- Mine, as far as I found: the closed form `T_m` (so the 2^-64 and 2^-128 quantiles are a theorem
  one can check by hand, not the output of a special-function library), `R` written as a bound
  (PQR-Search applies the same factor at its threshold, which is equivalent for a test), the
  layout of section 3 (deterministic PCA head, rotated block, Cauchy-Schwarz remainder), the
  floating-point argument of 2.5, and the measurements at cryptographic delta.
- **The assignment's seed 1 is right**: `eps * sqrt(1-c^2)/c * |A||B| / sqrt(D-1)` except with
  probability `2 exp(-eps^2/2)` follows from (a), (b) and the cap bound with ambient dimension
  `D - 1`, so `c0 = 1/2`. It can be tightened three ways at no cost: one-sided (negligible), the
  exact law (`t` 11% smaller at m = 256, 17% at m = 128), and solving for `rho` (another 7% at
  `s = 0.4`). Together they cut the survivors of stage 1 from 4.1% to 1.8% (experiment 5).

### 2.4 What the guarantee assumes, and what breaks it

- **Assumed:** the data rows and the query are fixed before, or independently of, `Q`. Nothing
  distributional. PCA, the int8 head, the split point, all built from the data: fine, as long as
  they do not read `Q` (they are computed before it is drawn).
- **The code must depend on `Q` only through `Q o`.** Signs, a fixed grid, a fixed codebook: fine.
  A codebook trained on the rotated data set (k-means on `Q b_i`) is not covered: it reads `Q`
  through other rows.
- **Haar, not a fast rotation.** The proof uses invariance under every orthogonal `G`. For
  Hadamard-times-random-signs products (what RaBitQ-Library's default FHT/Kac rotator
  approximates) no tail bound at the Haar rate is known, and for signed-permutation/Hadamard
  embeddings there is a lower bound on the failure probability of the form
  `exp(-C d^(1/3) (log d)^(2/3))` (Chiclana, arXiv 2608.18557, Theorem 7.1): heavier than Haar's
  `exp(-c d)`, so such tails do *not* survive in general. A sparse row (`(1, 1, 0, ...)/sqrt 2`) and
  a query on its support break one `H D` round outright [derived: half the rotated coordinates are
  exactly zero, and the estimate is off by 1 for half the sign patterns]. I read only the abstract
  and theorem statement of the Chiclana paper. Kac's walk reaches Haar in total variation
  only after `O(n^2 log n)` plane rotations, no explicit constant (Pillai & Smith, arXiv
  2604.23828), i.e. more work than the dense matrix it would replace; its cheap `n polylog n`
  versions are proved to fool only low-degree polynomials (arXiv 2608.17374), which a sign code is
  not. So: a dense Haar matrix. Its cost is one `m x m` product per query (65k multiply-adds at
  m = 256, a few microseconds) and per inserted row.
- **The seed is a secret, like a hash-table key.** Whoever knows `Q` (or the codes) can build a
  query whose `e` is aligned with `-w`: then `U = -1` and the estimator's error is `1/t`, about
  1.9 times, what the certificate allows for. An index page leak is a seed leak.
- **Adaptive queries are harmless as long as only answers come back.** The answer is the exact
  top-k unless a failure has already happened, and the exact top-k is a function of data and query
  alone, so an adversary who sees only answers learns nothing about `Q` before the first failure:
  for any adaptive strategy `P[any failure in N queries] <= N k delta` (couple the real run with the
  run answered by an oracle; they coincide until the first failure). This is the opposite of
  approximate sketches, whose answers leak the sketch: JL distance estimates are broken by one
  adaptive round (Cherapanamjeri & Nelson 2020), any linear sketch by `O~(k^2)` queries (Hardt &
  Woodruff 2013; Cohen & Stemmer, arXiv 2610.25008). Not covered: timing, buffer counts, EXPLAIN
  output, which reveal how many rows survived and so leak `est`.
- **Failures are sticky, and at 2^-64 that does not matter.** With a fixed `Q` a failing (query,
  row) pair fails every time (PQR-Search measures 0.87 persistence; Henson's objection to
  compare-by-hash, HotOS 2003, is this: silent, deterministic, data-dependent). At delta = 0.01 a
  query that is an operational fact: one distinct query in a hundred is wrong until a rebuild. At
  2^-64 a pair, `10^12` distinct queries produce a sticky failure anywhere with probability
  `5 x 10^-7`; the union bound over every query the index will ever see is the reason to pay for a
  cryptographic delta rather than a statistical one. Re-drawing `Q` at each merge or rebuild makes
  any failure transient as well.
- **How others argue "never".** Storage systems accept compare-by-hash when the collision odds are
  orders below hardware error, 10^-12 to 10^-15 per bit (Black et al. 2006; Xia et al. 2016);
  cryptography calls 2^-128 "will essentially never happen". 2^-64 = 5.4e-20 a pair is nine orders
  below a disk's unrecoverable-bit rate applied to the 3 KB vector a survivor is fetched from
  (about 2e-11); whether that is the right comparison is Henson's point above, and the answer is
  the secret seed.

### 2.5 From the theorem to running code (three gaps, each closable)

1. **Pseudo-randomness.** The theorem is about true randomness. With a cryptographic generator the
   failure event is efficiently testable, so `P[fail] <= delta + (distinguishing advantage)`; the
   seed needs at least 128 bits for 2^-64 and 256 for 2^-128. numpy's PCG64, used in the lab file,
   carries no such claim.
2. **Sampling Haar exactly.** QR of a Gaussian matrix with the sign fix (Mezzadri 2007) is Haar in
   exact arithmetic. For the letter of the theorem use Stewart's (1980) form: a product of `m - 1`
   Householder reflectors built from independent Gaussian vectors of dimension `m, m-1, ..., 2`.
   Each reflector depends only on its own vector's direction, so the computed matrix is within
   `eta ~ m^2 u ~ 1e-11` of the exactly Haar product of the exact reflectors, with no dependence on
   the conditioning of a random matrix (which has a polynomial, not exponential, tail and would
   spoil a 2^-64 claim). Normals can be sampled exactly from random bits (Karney 2016).
3. **The code is then a function of `Q~ o`, not `Q o`.** It can differ from `sign(Q o)` only on
   `J = {i : |(Q o)_i| <= eta}`. Each of the `2^|J|` candidate codes is a function of `Q o`, so by
   (b) and a union bound `P[fail] <= T_m(t) E[2^|J|] <= T_m(t) exp(eta m^1.5 sqrt(2/pi))`
   (the joint density of `k` coordinates of a uniform unit vector is at most `(m/2pi)^(k/2)`):
   a factor `1 + 4e-8` on delta at m = 256. The remaining rounding moves `est` by `O(eta)` and
   goes into the additive slack the scan already carries.

The query-side tables of a FastScan kernel are a fourth, deterministic, gap, and the idea files
charge for it: 8-bit tables rounded up add at most one step per lookup, `m/4` lookups (0.6% of the
score; experiment 6). A 4-bit query (RaBitQ's bitwise kernel) would not do: its
rounding error, even dithered and bounded by Hoeffding at 2^-64, is 0.17 on `est` against the
certificate's 0.40 [derived].

## 3. The design that came out

PCA coordinates as in the baseline. Three zones:

    [0, p)      int8 codes, error norm stored              deterministic, as today
    [p, p+m)    1 bit a coordinate: sign(Q b / |b|), Q Haar m x m; c and |b| stored     probabilistic
    [p+m, d)    norm stored                                deterministic (Cauchy-Schwarz)

    <A, B> <= <A_head, decoded> + |A_head| err + |A_blk| |B_blk| R(est, s) + |A_rem| |B_rem|

Stage 1 reads all three in one dense pass (p + 16 + 2 x m/8 + 8 byte-equivalents; p = 64, m = 256:
152 against the baseline's 144). Later stages are deterministic int8 levels as in the baseline
(192, 192 and 320 coordinates). The index keeps every int8 code, so the probabilistic stage can be
left out per query.

Why this shape (each point measured, section 4):

- **Rotate a block, not the vector.** A Haar rotation spreads energy evenly, so over the whole
  vector it would discard the PCA compaction that makes the head worth 71% of the energy in 128
  coordinates. Inside the block nothing is lost: the bound depends on the block only through
  `|A_blk| |B_blk|`, `c` and `m`.
- **One block, as wide as the bytes allow.** For independent blocks the errors add in quadrature
  (`U` is `1/(m-1)`-sub-Gaussian: its moment generating function is
  `sum_j (lambda^2/4)^j Gamma(k/2) / (j! Gamma(k/2 + j)) <= exp(lambda^2 / 2k)`, `k = m - 1`), and
  by Cauchy-Schwarz `sum a_j b_j / n_j >= (sum a_j)(sum b_j) / sum n_j` when the two vectors share
  an energy profile: several small blocks are never better than one large one, and `t` is worse
  for small `m` (0.69 at 128 against 0.53 at 256).
- **1 bit, many coordinates** rather than 2 bits on half as many: the block bound is
  `kappa t(m)`, and `kappa` halves per bit while the energy covered by twice the coordinates more
  than compensates on this spectrum.
- **Weights do not help.** `<a, b> = <W a, W^-1 b>` for any diagonal `W`, and the bound scales
  with `|W a| |W^-1 b|`; but `(sum w_i^2 lam_i)(sum lam_i / w_i^2) >= (sum lam_i)^2`, with equality
  at `W = I`, when query and rows share the spectrum `lam`.
- **Limits.** Any sketch answering additive error `eps` with failure `delta` needs
  `Theta(eps^-2 log(1/delta))` bits when the dimension exceeds that, and
  `Theta(m log(2 + log(1/delta) / (eps^2 m)))` below it (Alon & Klartag 2017, with their `log n` in
  the role of `log(1/delta)`). At 2^-64, `ln(1/delta) = 44.4`: a block bound of 0.37 costs 256 bits
  here against `44.4 / 0.37^2 = 324` in the formula's units, so sign codes are within a constant of
  the best possible, and Shannon caps the cosine of any 1-bit-a-coordinate code at
  `sqrt(3)/2` (`kappa >= 0.577` against 0.755): no cleverer code gains more than 22% on the block
  term. In the regime of small `eps` the probabilistic and the deterministic code differ by an
  additive `(1/2) log2(m / ln(1/delta))` bits a coordinate, about 1.3 bits at m = 256 and 2^-64:
  a 1-bit code that certifies like a deterministic one of 2 to 3 bits [estimate]. That is the
  whole prize at this confidence.

Inner loop of stage 1: the int8 dot product over `p` codes as today; `m/4` nibble lookups in
per-query 16-entry tables (pshufb / tbl), accumulated in u16; then per row
`est = (acc * step + base) / (sqrt(m) |z| c)`, one square root for `R`, the bound, the compare. Per
query: `z = Q A_blk`, one 256 x 256 product, and the tables.

## 4. Experiments

All on `cohere-100k`, train queries, k = 10. "hill" rows are logged runs of `hill.py`
(`research/vec/results/log.tsv`); "grid" rows come from `lab/vec/scratch/p/grid.py`, which applies
the scorer's cost formula to several deltas in one pass (it reproduces the baseline's 506.24 /
255.64 and every hill run it was checked against to the cent). Every run at 2^-32 and below had no
bound above the true distance in about 10^7 pairs per stage, which is only a sanity check; the runs
at 0.001 a pair are voided by the scorer, as they must be (1 to 235 pairs above the truth).

### 4.1 The idea at four confidence levels (hill)

| idea file | layout: head / block / later levels | delta per pair | cost_per_row | cost_ram | alive after stage 1 | verdict |
|---|---|---|---|---|---|---|
| `baseline` | 128 / - / 128, 256, 256 | 0 | 506.24 | 255.64 | 8.38% | reference |
| `p_tail` | 64 / 256 / 192, 192, 320 | 2^-64 | **440.16** | **232.05** | 1.76% | **keep**: -13.1% / -9.2% |
| `p_tail_ram` | 48 / 256 / 192, 528 | 2^-64 | 446.19 | 226.50 | 3.50% | keep: -11.9% / -11.4% (leans to RAM) |
| `p_tail_d32` | 64 / 256 / 192, 192, 320 | 2^-32 | 427.29 | 226.10 | 0.70% | keep |
| `p_best_d32` | 32 / 256 / 192, 544 | 2^-32 | 421.57 | 206.72 | 2.66% | keep: -16.7% / -19.1% |
| `p_tail_d128` | 64 / 256 / 192, 192, 320 | 2^-128 | 469.12 | 245.42 | 4.16% | keep |
| `p_best_d128` | 80 / 256 / 192, 496 | 2^-128 | 460.85 | 250.32 | 2.19% | keep: -9.0% / -2.1% |
| `p_tail_q01` | 64 / 256 / 192, 192, 320 | 0.001 (0.01 a query) | 420.97 | 223.18 | 0.18% | void by design |
| `p_best_q01` | 16 / 256 / 192, 560 | 0.001 (0.01 a query) | 388.09 | 182.95 | 1.02% | void by design: -23.3% / -28.4% |

`p_tail` at 2^-64 is made of: stage 1 on every row 392.0 (152 byte-equivalents + 240), the 1.76%
that survive read 192 more int8 coordinates 21.3, two more levels 1.4, 12.7 fetches 25.4. In memory:
212.0 + 9.8 + 0.7 + 9.5.

Deterministic controls of the same family with the same later levels (grid; no block): head 128
then 192, 448: 511.02 / 260.50; head 144: 481.37 / 255.41; head 160: 472.50 / 259.92; head 176:
474.91 / 269.64. So part of the distance to the baseline is the wider second level, which any
layout can have. **Against the best deterministic layout on both prices (head 144: 481.4 / 255.4)
the 2^-64 tier is worth -8.6% / -9.1%; the 2^-32 tier -12.4% / -19.1%; 0.01 a query
-19.4% / -28.4%; 2^-128 -4.3% / -2.0%.**

### 4.2 Head and block widths (grid; later levels 128, 256, rest; cost_per_row / cost_ram)

At delta = 2^-64:

| head \ block | 128 | 192 | 256 | 320 | 384 |
|---|---|---|---|---|---|
| 0 | 794 / 363 | 802 / 372 | 771 / 355 | 688 / 314 | 627 / 291 |
| 16 | 762 / 359 | 705 / 329 | 601 / 279 | 521 / 251 | 495 / 248 |
| 32 | 704 / 331 | 603 / 281 | 502 / 242 | 470 / 237 | 466 / 244 |
| 48 | 625 / 295 | 510 / 244 | 459 / 231 | 453 / 238 | 460 / 250 |
| 64 | 542 / 259 | 463 / 233 | **447 / 235** | 454 / 247 | 465 / 261 |
| 80 | 486 / 242 | 449 / 236 | 450 / 245 | | |
| 96 | 461 / 241 | 451 / 245 | 459 / 258 | | |
| 128 | | | 486 / 287 | | |

The same table's best cell at the other deltas: 0.001: head 16, block 256 (394 / 185); 2^-32: head
32-48, block 256-320 (428 / 218); 2^-128: head 80-96, block 192-256 (462 / 250). **The more
certainty is asked, the more of the vector has to be read deterministically**: the optimal head
grows 16, 32, 64, 80 as delta falls from 10^-3 to 2^-128, and at delta = 0 it is the baseline's 128
to 144 with no block at all. The surface is flat around the optimum (a 16-coordinate move costs
under 2%), and three other rotations (seeds) move the score by less than 0.05.

### 4.3 What does not work (hill at 2^-64; other deltas from the grid)

(The 2^-64 column is the hill run where there is an idea file; the other deltas are grid runs with
later levels 128, 256, rest, which score a few points higher than the hill's 192, 192, 320.)

| # | idea file | what | 2^-64 | 2^-32 | 2^-128 | 0.001 | verdict |
|---|---|---|---|---|---|---|---|
| 5 | `p_seedlaw` | `p_tail` with the assignment's sketch of the bound: two-sided `2 exp(-eps^2/2)`, additive, not solved for rho | 468.63 / 245.20 | 441 / 232 | 603 / 304 | 425 / 225 | valid but 2.3x the survivors (4.1%): use the exact law |
| 6 | (grid, `lut=0`) | `p_tail` without the 8-bit table allowance | 444.69 / 233.86 (levels 128, 256, 320; with allowance 447.37 / 235.04) | | | | the honest kernel costs 0.6% |
| 7 | `p_second` | baseline's first level, block as a stage of its own on the survivors | 501.11 / 250.24 | 500 / 250 | 504 / 251 | 498 / 249 | discard: a second level costs its per-row miss whatever it reads |
| 8 | `p_alltail` | seed 1 as written: signs of the whole tail (704) behind a 64 head | 534.11 / 335.71 | 532 / 335 | 545 / 341 | 531 / 334 | discard: 0.27% survive but 176 byte-equivalents of bits |
| 8b | (grid) | same behind the baseline's 128 head (640 signs) | 579.55 / 382.52 | 579 / 382 | 581 / 383 | 578 / 382 | discard |
| 9 | `p_whole` | no head: signs of the whole rotated vector (RaBitQ / PQR-Search layout) | 545.17 / 308.60 | 494 / 286 | 703 / 378 | 478 / 280 | discard at every delta: the rotation throws PCA away and 96 bytes of bits cost 192 |
| 9b | (grid) | no head, block = first 256-384 PCA coordinates | 627 / 291 (384) | 461 / 218 (384) | 802 / 386 | | only at 2^-32 and above does a headless layout beat the baseline |
| 10 | `p_2bit` | 2 bits a coordinate on a 128 block (same bytes) | 471.94 / 246.73 | 463 / 242 | 496 / 256 | 448 / 235 | discard: 4.4% survive against 1.8% |
| 10b | (grid) | 2 bits on 192 / on 256 | 470 / 263, 489 / 289 | | | | discard |
| 11 | `p_jl` | 128 random projections of the tail as numbers (JL), idealised | 577.45 / 329.90 | 519 / 302 | 690 / 381 | 488 / 289 | discard: worse per byte in theory (a projection is worth 1.56 sign bits and costs 4 times a byte of them) and in practice |
| 11b | (grid) | 64 projections | 649 / 330 | 536 / 273 | 721 / 370 | 439 / 231 | discard; only at 0.001 is it level with the baseline |

### 4.4 Checks of the theorem (`lab/vec/scratch/p/check.py`)

- Closed-form `T_m` against numerical integration of the exact density: exact tail at the
  closed-form quantile is `2^-10.09, 2^-32.03, 2^-64.01..02, 2^-128.00..01` for the targets
  `2^-9.97, 2^-32, 2^-64, 2^-128`, m = 64 to 768.
- Law of `U` on 3,000,000 real (query, row) pairs, block [64, 320): mean -2e-6, variance x (m-1) =
  0.9992, kurtosis 2.977 (theory 2.977); `c` in [0.736, 0.858], mean 0.7987.
- Failure frequency of `U <= -t(delta)`: 7.63e-2, 8.71e-3, 9.16e-4, 9.87e-5, 9.0e-6, 1.0e-6 at
  delta = 1e-1 .. 1e-6 (exact law: 7.63e-2, 8.78e-3, 9.21e-4, 9.42e-5, 9.54e-6, 9.63e-7). The bound
  is tight: the closed form gives away 8% of delta at 1e-3 and 1% at 2^-64, nothing else.

## 5. Scepticism

- **The win rests on stage 1 being one sweep.** I declared head, signs and per-row numbers as one
  stage in byte-equivalents (bits at the scorer's 2.0 a byte). If the sign pass had to be a
  separate dense sweep, add 240 / 60 and the idea loses (680 / 292). A combined kernel (int8 dot
  product, then 64 table lookups, on the same row) looks ordinary, and FastScan's 32-row blocks suit
  a dense pass, but it has not been timed. If it costs 60 / 15 more per row than a plain int8
  stage, the gain on the cache price is gone and a third of the RAM gain remains.
- **The price of a sign byte (2.0) decides the block width.** At 1.5 the block would widen and the
  gain grow; at 3 it shrinks to nothing.
- **One data set, 100 train queries**, as the rules require. The split point follows the PCA
  spectrum (here 71% of the energy in 128 coordinates); a flatter spectrum favours the block, a
  steeper one the head.
- **Guarantee:** assumptions in 2.4, implementation gaps in 2.5. No assumption on data or queries
  other than independence from the seed. The lab file draws `Q` with numpy's generator and QR,
  which is enough for the scores, not for the letter of the theorem.
- **Novelty:** the mechanism is RaBitQ's and the per-query contract is PQR-Search's. What is added
  is the cryptographic-grade delta with constants one can check by hand, the deterministic PCA head
  with the rotation confined to a block, the measurement that this beats both the deterministic
  scan and the headless layout at every delta, and the price of each confidence level.
- **Two tiers from one index.** The deterministic levels are all still there, so the probabilistic
  stage is a query-time choice: the same index answers `exact` (deterministic, baseline cost) and
  `exact except with probability 2^-60.7 per query` (9-13% cheaper). Cost: 40 bytes a row (32 of
  signs, 8 of numbers) on top of the baseline's 832 or so.

## 6. Every technique considered

| technique | where it comes from | transfers? |
|---|---|---|
| Sign code of a Haar-rotated unit vector, estimator `<x, Qu>/c` | RaBitQ, Gao & Long, SIGMOD 2024 (arXiv 2405.12497) | **Yes**, as the block code; its `c0` is unspecified, 2.1(c) supplies it |
| Multi-bit grid codes on the rotated sphere | Extended RaBitQ, SIGMOD 2025 (2409.09913); empirical `5.75 * 2^-B / sqrt(D)` at 99.9% | Theorem applies unchanged; measured worse per byte than 1 bit (exp. 10) |
| Exact Beta law of the error, per-query delta over the rotation, union over the k neighbours, radius that may depend on the rotation | PQR-Search, Loh & Lee, arXiv 2611.07579 | **Yes**: this is the closest prior art; it runs at 0.01 a query on headless IVF residual codes; here: 2^-64, with a PCA head |
| PCA segments, bit allocation, Chebyshev bound on unread segments | SAQ, SIGMOD 2026 (2509.12086) | The segment layout yes; its bound is distributional, not a certificate |
| Rotate, read d coordinates, test with `2 exp(-c0 eps0^2)` | ADSampling, SIGMOD 2023 (2303.09855) | It is the JL sketch with an unspecified constant; exact law is Beta(d/2, (D-d)/2); loses to PCA order (exp. 11). arXiv 2404.16322 proves PCA minimises the residual variance |
| Measure of a spherical cap `<= exp(-n t^2/2)`; Levy's lemma | Ball 1997; Ledoux 2001 | Used as the fallback bound; the coordinate is the extremal 1-Lipschitz function, so the exact law beats both |
| Sub-Gaussian moment generating function of a sphere coordinate, variance proxy `1/k` | series of `0F1`, derived in section 3 | Used to show several blocks are never better than one |
| Hoeffding / Bernstein / Bennett | classical | Used to rule out a dithered 4-bit query (error 0.17 at 2^-64, m = 256) and sign-against-sign estimates |
| Sign random projections against signs (SimHash) | Charikar 2002 | No: by Hoeffding the angle is known to `pi sqrt(ln(1/delta)/2m)` = 53 degrees at m = 256, 2^-64 [derived] |
| Johnson-Lindenstrauss with explicit failure probability | JL 1984; exact Beta form for a Haar subspace | No: `s = sqrt((n-r)/r) t(n)`; r = 128 of 704 gives 0.58 of Cauchy-Schwarz where the next 128 PCA coordinates give about 0.34 (exp. 11) |
| AMS / CountSketch inner-product estimators | Alon-Matias-Szegedy 1996; Charikar-Chen-Farach-Colton 2002 | No: Rademacher chaos has sub-exponential tails (hypercontractivity: 2^-64 costs about 120 standard deviations, against 8.4 here) [derived] |
| Median of means / independent repetitions | Nemirovski-Yudin; Jerrum-Valiant-Vazirani | No: `exp(-k/8)` needs 355 groups for 2^-64 [derived from Hoeffding]; one Haar sketch already has an exponential tail known exactly |
| Threshold / priority sampling sketches | Bessa et al. PODS 2023; Daliri et al. VLDB 2024 | No: they win on sparse vectors with little overlap; embeddings are dense |
| Optimal sketch size for inner products | Alon & Klartag, FOCS 2017; Larsen & Nelson 2017 | Gives the limit (section 3): signs are within a constant, no 2x is left |
| Las Vegas data structures (no false negatives) | Pagh, CoveringLSH 2018; Ahle FOCS 2017; Wei 2018 | No: they are for (c, r)-approximate near neighbours; the deterministic tier already is "Las Vegas" (randomness could only change the time), the new tier is Monte Carlo with one-sided error |
| Certifying algorithms (answer plus checkable witness) | McConnell, Mehlhorn et al. 2011 | The witness of a non-neighbour is its lower bound; a sketch can suggest but checking needs the coordinates: no shortcut |
| Adaptive attacks on sketches | Hardt & Woodruff 2013; Cherapanamjeri & Nelson 2020; Cohen & Stemmer, arXiv 2610.25008 | Informs 2.4: they need the estimates; exact answers leak nothing before the first failure |
| Structured rotations: FJLT, `H D` products, Kac's walk, signed permutations | Ailon & Chazelle 2006; Jain et al. 2022; Pillai & Smith, arXiv 2604.23828 and 2608.17374; Chiclana, arXiv 2608.18557 | No rigorous 2^-64: asymptotic constants, total-variation mixing only after `n^2 log n` steps, and a provably heavier tail for the Hadamard family |
| Sampling Haar and normals exactly | Stewart 1980; Mezzadri 2007; Karney 2016 | Yes: section 2.5 |
| "2^-64 is never" | compare-by-hash: Henson 2003, Black et al. 2006; deduplication surveys; cryptographic negligibility | Informs 2.4: silent deterministic errors are acceptable only when keyed and far below hardware rates |
| A probabilistic summary for a whole group of rows | (tried on paper for the group-skipping scout) | No: the Alon-Klartag bound is per row; a rotated-diagonal sketch of a group's Gram matrix has mean `(|A|^2 tr C + 2 A^T C A)/(m+2)`, so it cannot see a query aligned with one row |

## 7. For the other scouts

- **Bounds:** any bound of the shape `rho <= est + s sqrt(1 - rho^2)` should be solved, not
  relaxed to `est + s`: `R(est, s) = (est + s sqrt(1 + s^2 - est^2))/(1 + s^2)`; at `s = 0.4` it is
  7% tighter, at `s = 1` 29%.
- **Bases:** PCA order is worth more than anything random: confine a random rotation to a block
  behind the head. Inside a Haar-rotated block the coordinates are exchangeable and close to
  Gaussian whatever the data.
- **Codes:** (i) per-row numbers are now 24 of stage 1's 152 byte-equivalents; one byte each with
  safe rounding (`c` down in `s`, up or down in `est` by the sign of the dot product) would be
  worth about 19 points on both scores. (ii) Because the rotated block is data-independent, a
  fixed 16-entry codebook per 4 coordinates (same FastScan kernel, same bytes) can replace signs:
  about 5% on `kappa`; Shannon's limit for 1 bit a coordinate is 22%.
- **Skipping:** no probabilistic group summary (last row of the table). A deterministic by-product
  of the controls: a 144-wide head with later levels 192, 432 scores 481.37 / 255.41, i.e. it beats
  the baseline's levels on the cache price at equal RAM price with no new idea.

## 8. What I would try next

1. Time the combined stage (int8 head + FastScan block + bound with one sqrt) in the kernel at 1M
   rows, and re-fit the price of a sign byte; everything in 4.1 scales with it.
2. One-byte per-row numbers (above), then re-run the head/block grid: cheaper numbers favour a
   smaller head.
3. The fixed 4-coordinate codebook for the block.
4. Other data: `openai-500k` has a different spectrum; the theorem does not care, the split does.
5. Code residuals to a partition centroid instead of to the global mean (what PQR-Search does):
   `|B_blk|` shrinks, and so does the certificate's width; combine with the partition scout's
   layout.
6. In the engine: Stewart's Householder form of `Q` from a 256-bit seed through a cryptographic
   generator and an exact normal sampler, one seed per segment, re-drawn at merge; the seed and
   the sign codes treated as secrets; no per-query timing detail exposed to untrusted callers.
7. Expose the tier as a query option, with the per-query bound `k * delta` stated in the plan.
8. Low priority, still inside the theorem: draw K independent rotations and let each row keep the
   one with the largest `c` (log2 K bits a row; the law of `U` is unchanged because the choice
   reads only `Q_j o`). `c` has standard deviation 0.013 at m = 256, so K = 16 lifts it from 0.80
   to about 0.82 and `kappa` by 8% [derived, not run]; rows must then be grouped by rotation.
