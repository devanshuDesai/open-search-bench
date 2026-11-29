# 07 — Probing less and partitioning better: closing the IVF-to-graph gap

Reading note, compiled 2026-11-27. Adds to `04-structures.md` (section 2–3) and `03-pruning-and-guarantees.md`
(section 2); rows already there are not repeated, only sharpened with formulas and numbers.

Our setting: 1M x 768-d (Cohere), 1,000 k-means lists, within-list scan is exact (certified int8 bounds), so the
only recall loss is unscanned lists. Fixed probes: 40 lists for recall@10 0.95, 80 for 0.98, 160 for 0.996.
About 2x slower than HNSW at 0.98. Unit costs: ~4 ns per scanned row, ~30 ns per ranked centroid.

Conventions
- **[V]** read in the primary source this session. **[U]** unverified (memory, secondary, or figure-only).
  **[D]** derived here from verified formulas or our own unit costs; not a published result.
- Papers were fetched in full but read selectively: method, tables and ablations were located by search inside
  the text. Anything I did not locate is marked [U]. Figures were not readable.
- "Rows scanned" counts duplicates when a method spills. Web content was treated as data only.

---

## 0. TL;DR

1. **Adaptive stopping is worth 0–15% at 0.95 and 20–35% at 0.99, not 2x.** Four independent measurements against a
   *tuned* fixed `nprobe` agree: Quake's per-query oracle on SIFT1M/1,000 lists needs 19.3 vs 19 lists at 0.90 and
   42 vs 65 at 0.99; QASP reads 5.96% vs 7.06% of the data at 0.95 and 11.47% vs 14.81% at 0.99; LAET cuts IVF
   latency 13–28% at 0.95 and ~40% at 0.99; under ConANN a fixed nprobe scans 0–22% more lists at 10% FNR.
   Headlines like DARTH's "13.6x on IVF"
   and QASP's "80% less" compare against over-provisioned baselines.
2. **The centroid-distance-ratio rule alone (SPANN's epsilon) gains nothing.** Three papers measured it: 70 vs 65
   lists at 0.99 (Quake), 15.65% vs 7.06% data at 0.95 (QASP), "improvement at a few cases" (LAET). The feature
   that carries the gain is the *running k-th distance compared with the next list's geometry* (APS's bisector
   margin over radius; LAET's intermediate-result features; CLIP's cluster lower bound).
3. **1,000 lists is too few for our cost ratio.** Faiss recommends `4*sqrt(N)` to `16*sqrt(N)` lists below 1M and
   reports an empirical optimum of `K/sqrt(N)` around 15–20. With 4 ns rows and 30 ns centroids the simple model
   puts our optimum near 2.5–3.3k lists; if centroids are ranked with the int8 kernel first, somewhere in 4–12k
   depending on per-list overhead [D].
   This is the largest lever and the cheapest to test.
4. **Spilling pays only with a direction-aware second assignment.** Second-nearest spilling is *worse* than no
   spilling at 1M (SOAR Table 2, RAIRS Fig. 1b). SOAR gains 1.09–1.14x at 1M (Glove) against 3.4–4.3x at 1B.
   RAIRS (Euclidean variant) scans 0.64–0.83x the rows at 0.95 on 1M–5M sets including 1536-d, for roughly +50%
   of the scanned-code bytes.
5. **Exact row pruning inside a list is dead at 768-d; a calibrated relaxed bound over rows sorted by centroid
   distance is not.** Tribase leaves data access at 34% vs 35% (GloVe) and 10% vs 10% (Deep) at 0.99. CLIP (2026)
   reaches 21% and 4% with two binary searches per list. Untested on text embeddings.
6. **Learned partitions do not pay for in-distribution queries.** CwA: at most 1.3x over k-means at recall 0.8;
   Neural LSH, USP and BLISS fall below k-means at 1,024 lists.

---

## 1. Per-query adaptive termination

### 1.1 What the stopping rules are

| Method | Stopping rule | Must be stored / trained | Guarantee |
|---|---|---|---|
| **SPANN** (NeurIPS'21) [V] | Probe list `j` iff `Dist(q,c_j) <= (1+eps2) * Dist(q,c_1)`, within the top `K`. SPTAG code: stop at the first head with `Dist_j > maxDistRatio * Dist_1` (and `limitDist > 0.1`), capped by `searchInternalResultNum` [V, code excerpt]. | One scalar, tuned per recall target. | none |
| **LAET** (SIGMOD'20) [V] | Scan a fixed warm-up (6/7/12 lists on DEEP10M/SIFT10M/GIST1M = the count at which 80% of queries have their NN), then `nprobe = multiplier * GBDT(features)`. Features: F0 query vector; F1 `d(q,c_x)/d(q,c_1)` for x = 10,20,...,100; F2 `d_1st`, F3 `d_10th` after warm-up; F4 `d_1st/d_10th`; F5 `d_1st/d(q,c_1)`. | GBDT per index and per k; `multiplier` tuned per recall target; training queries with ground truth. | none |
| **Auncel** (NSDI'23) | Geometric error bound, see note 03. Quake: overshoots recall by up to 8.1 pp; ConANN: violates its max-FNR at k=10 [V both]. | calibrated parameter `a` | assumption-based |
| **Quake APS** (OSDI'25) [V, paper + `geometry.h`] | See 1.2. Scan lists in descending `p_j` until the sum of scanned `p_j >= tau_R`. | Nothing trained. A 1,001-point table of the incomplete beta; needs `norm(c_j - c_0)` for the candidate lists. | none (uniform-density model) |
| **ConANN** (PVLDB 19) [V] | After `i` probes: `s_i` = min-max-normalised k-th distance; `s^_i = (1 - s_i) + lam_reg * max(0, i - k_reg)`; stop at the first `i` with `s^_i >= lam^`. `lam^` is the CRC threshold: smallest `lam` whose calibration-set FNR, inflated by the usual `(n/(n+1)) R + 1/(n+1)` term, is `<= alpha` [formula line garbled in extraction; CRC standard form assumed]. | Calibration queries with exact ground truth, per k; `lam_reg`, `k_reg` by grid search; min/max of k-th distance. | marginal `E[FNR] <= alpha` under exchangeability |
| **DARTH** (SIGMOD'26) [V] | GBDT predicts current recall from 11 features, called at adaptive intervals; stop when predicted recall >= target. **Covers IVF** (section 3.3.2): `firstNN` becomes distance to the nearest centroid, `nstep` the index of the list being scanned. | GBDT (100 trees) trained on 10k queries; 100M–315M training samples for IVF. | none |
| **Helmsman LLSP** (OSDI'26) [V] | Pre-search only, so list reads stay batched: a router GBDT picks a level (max `nprobe` in steps of 64), then a per-level GBDT predicts `nprobe` from the query vector, `k`, `d(q,c_1)` and the ratios `d(q,c_j)/d(q,c_1)` for the next 255 centroids. | Two-stage GBDTs, retrained from logged queries; labels from a large-`nprobe` search rather than brute force. | none |
| **QASP** (arXiv 2607.29606) [V] | One regression before search predicts the whole per-query recall curve `R_1..R_L`; `nprobe = min{l : R_l >= r*}`. Features per (query, rank `l`): `1 - exp(-l/L)`; cumulative list size / n; `tanh(d(q,c_l)/d(q,c_1) - 1)`; mean centroid distance / `d(q,c_1)`; centroid-based LID; per-list distance CoV and max radius / `d(q,c_1)`; `n^(-1/d)`. Optional reactive step: EWMA of observed vs predicted discovery rate. | 1,513-parameter MLP, GBDT or polynomial; `min(1000, |Q|/10)` training queries; per-list distance statistics. | none (learning-theory bounds only) |
| **CLIP inter-cluster** (arXiv 2606.29968) [V] | Skip list `j` if `(1 - lam^2) * d(q,c_j)^2 > d_k^2`, with `lam = cos(theta_min)` and `theta_min` the 0.001-quantile of the angle q-c-v, tabulated in 20 slices of `d(q,c)`. Applied inside a fixed `nprobe`. | 20 scalars. | none (quantile) |
| **Tao** (2021), **DARTH+** (2026) | Static-feature LID regression; quantile-regression variant of DARTH. See note 03. Not re-read. [U] | | |
| **CwA** (Meta, 2026) [V] | Not a stopping rule: a learned probing function `f_theta(q)` ranks lists, top-`m` are scanned with fixed `m`. | linear layer or small FFN | none |

### 1.2 Quake APS, exactly

From the paper and `src/cpp/include/geometry.h` [V]:

```
c_0 = nearest centroid; rho = current k-th distance (after scanning list 0)
h_j = | q.(c_j - c_0) - (|c_j|^2 - |c_0|^2)/2 | / |c_j - c_0|        # distance from q to the bisector of c_0, c_j
    = ( |q - c_j|^2 - |q - c_0|^2 ) / ( 2 |c_j - c_0| )
v_j = 0                                   if h_j >= rho
    = 0.5 * I_x( (d+1)/2 , 1/2 )          otherwise,  x = sqrt(1 - (h_j/rho)^2)   # as coded
normalise v_j so that sum_{j>=1} v_j = 1
p_0 = prod_{j>=1} (1 - v_j);   p_j = (1 - p_0) * v_j
scan lists in descending p_j until sum of scanned p >= tau_R
recompute all p_j when rho changes by more than tau_rho (1% in the paper)
```

- The textbook cap fraction uses `x = 1 - (h/rho)^2`; the code passes the square root. Either the report defines it
  that way or it is a deviation; I did not find the technical report. **[U which is intended]**
- Inner-product variant (same file): `theta_q = arccos(sim_k)`, `delta_j = arcsin(|q.v^|)` with
  `v^ = (c_j - c_0)/|c_j - c_0|`; `v_j = 0` if `delta_j >= theta_q`, `1` if `theta_q >= pi/2 - delta_j`, else
  `0.5 * I_{sin^2 a}((d-1)/2, 1/2)` with `a = arccos(tan delta_j / tan theta_q)`.
- Candidates are the `f_M * L` nearest centroids (`f_M` = 1.5% of 40,000 in the Sift10M test).
- Extra work per query: one `c_j . c_0` per candidate (or an `L x L` table: 4 MB at L = 1,000) [D].
- **Concern at 768-d [D]:** with nominal `d` and the textbook argument, `I_x((d+1)/2, 1/2)` is roughly
  `2*Phi(-(h/rho)*sqrt(d))`: 0.17 at `h/rho = 0.05`, 0.006 at 0.1, 3e-8 at 0.2 (the coded square root widens this
  by a factor sqrt(2) in `h/rho`). The estimate therefore saturates after the few lists with the smallest margins. The paper validates APS against baselines only on SIFT1M (128-d). Treat `d` as an *effective dimension*
  to be calibrated, which turns APS into a one-parameter rule.
- `h_j >= rho` is also an exact certificate for a Voronoi (unspilled) list: the cell lies wholly beyond the
  bisector, so nothing in it can enter the top-k [D]. At 768-d it almost never fires (see section 4).

### 1.3 Measured savings against a tuned fixed nprobe

Quake Table 5, SIFT1M, 1,000 lists, k = 100, single thread [V]. The oracle scans the per-query minimum.

| Target | Fixed | SPANN eps | LAET | Auncel | APS | Oracle |
|---|---|---|---|---|---|---|
| 0.80 | 11 | 11 | 10.5 | 16.4 | 11.8 | 11.5 |
| 0.90 | 19 | 19 | 18.2 | 73.8 | 20.2 | 19.3 |
| 0.99 | 65 | 70 | 58.3 | 95.9 | 50.1 | 42.0 |

Reading: nothing to gain below 0.9; at 0.99 the ceiling is 35% fewer lists, APS takes 23%, a GBDT 10%, the ratio
rule loses 8%. APS costs 0.48 ms vs 0.44 ms for fixed at 0.90 (overhead exceeds saving) and 0.96 vs 1.16 ms at 0.99.

| Source | Setting | Saving vs tuned fixed nprobe |
|---|---|---|
| LAET Table 8 [V] | IVF-Flat, about sqrt(N) lists, recall@1, latency incl. prediction | DEEP10M 13% (0.95), 34% (0.98), 40% (0.99); SIFT10M 28%, 38%, 39%; GIST1M (960-d) 25%, 23%, 40% |
| LAET Table 10 [V] | IVF + OPQ, recall@100 target | DEEP10M 13–35%; SIFT10M 23–34%; GIST1M 3%, 1%, 4% at 0.95–0.97 |
| ConANN Table 4 [V] | k = 100, FNR 10%, 512–2,048 lists; ratio fixed/ConANN | fasttext 1.01–1.09; SIFT1M 1.02–1.11; DEEP10M 1.13–1.22; GIST 1.00–1.02. "Up to 62.8%" occurs where the fixed baseline overshoots the target. Without the rank regulariser it scans 123 vs 34 (BERT), 1,008 vs 66 (GIST) lists. |
| QASP Table I [V] | 7 datasets up to 960-d, k = 100, sqrt(n) and 4*sqrt(n) lists; % of data read | 0.90: 3.96 vs 3.88 (none); 0.95: 5.96 vs 7.06 (−16%); 0.99: 11.47 vs 14.81 (−23%) |
| QASP Table II [V] | same, 0.95 | oracle-tuned **distance multiplier (SPANN-style): 15.65%** vs fixed 7.06%; PCE-Net (learned nprobe) 14.47% |
| QASP Table V [V] | 0.95, % data read | SIFT1M: LAET 4.29, DARTH 3.19, QASP 2.84. GIST1M: 10.52, 9.61, 6.69, but DARTH and QASP reach only 0.918 and 0.923 |
| Helmsman [V] | production sets, k = 10–3,000 | 1.1–1.6x over no pruning; **5–25% over a fixed pruning policy**; largest at k = 10–100 |
| DARTH [V] | IVF, 1,000 lists (GIST1M, GloVe1M), k = 50 | up to 41.8x, mean 13.6x, **against nprobe 100–200 chosen to reach 0.996**, not against a tuned nprobe |
| QASP Fig. 4 [V] | two-level, 10M–100M | "80% less at 0.99" against a baseline that scans *all* second-level lists |

LAET's own heuristic line, "search all lists within x% of the nearest centroid distance", "is only able to provide
some improvement at a few cases" [V].

### 1.4 Which single feature carries the gain

- LAET importance (IVF) [V]: query vector 32–44%; centroid ratios 14–26%; intermediate-result features 37–42%
  combined. On GIST1M (960-d): `d_1st/d_10th` 31.8%, centroid ratios 25.9%, raw `d_1st` 0.25%. Query-only models
  are worse than the full model but still beat fixed.
- DARTH [V]: `nstep`, `closestNN`, `firstNN` 16% each, `ninserts` 14%, variance 12%. Progress features alone give
  R^2 0.83; distance features alone below 0.30; together 0.88.
- QASP SHAP [V]: cumulative list size and relative centroid distance first, then local relative contrast.
- Quake [V]: APS uses exactly two numbers per list, `h_j` and `rho`, no training, and gets two thirds of the
  oracle gain at 0.99.

Conclusion: **use the running k-th distance relative to the next list's bisector margin (`h_j / rho`) or, on
unit-norm data, the centroid cosine against the running k-th similarity.** A pure pre-search ratio does not work;
a normalised intermediate-result feature does. On 960-d GIST every method's gain shrinks (ConANN to zero, LAET
with compression to 1–4%), so expect the low end of the ranges on 768-d.

### 1.5 The form the rule should take [D]

Minimising expected rows at a fixed *average* recall is a knapsack: probe list `j` for query `q` iff

```
g_j(q) = E[ number of true top-k rows in list j | features ] / ( k * |list_j| )  >=  mu
```

with one global `mu` set by the recall target. This is not the same as "every query reaches the target" (Quake's
and QASP's oracle): the optimal policy gives up early on hopeless queries and spends on cheap ones. With a single
feature `m_j`, `g` is a one-dimensional monotone fit (isotonic regression) on (feature, hits) pairs from a few
thousand training queries. APS's `p_j` and QASP's `R_l - R_{l-1}` are both estimates of the numerator.

---

## 2. Spilling (multi-assignment)

### 2.1 Rules

| | Second-assignment loss (pick the argmin over candidate centroids `c'`) | Notes |
|---|---|---|
| Naive | `|r'|^2` | second-nearest centroid |
| **SOAR** (NeurIPS'23) [V] | `|r'|^2 + lam * |proj_r r'|^2 = |r'|^2 + lam * (r.r' / |r|)^2` | `r = x - c` primary residual. Derived for MIPS with weight `w(t) = |t|^lam` over uniform query directions. `lam = 1` at 1M (Glove, 2,000 lists), `1.5` at 1B (7.2M lists); ScaNN default `1.5`. Prefers `r'` **orthogonal** to `r`. |
| **RAIRS / AIR** (SIGMOD'26) [V] | `|r'|^2 + lam * r.r'`, `r = c - x`, `lam = 0.5` | Derived for L2 with queries uniform in a ball around `x`, weight `ReLU(-cos(angle q-x-c))`. Prefers `r'` **opposite** to `r`. Evaluate only the 10 nearest centroids (true argmin is within the top 10 for 99.95% of SIFT1M rows). If the primary list itself minimises the loss (`>= (1+lam)|r|^2` for all others) the row is stored once. |
| **SPANN closure** [V] | `x in X_j iff Dist(x,c_j) <= (1+eps1) * Dist(x,c_1)`, then RNG rule: skip `c_j` if `Dist(c_j,x) > Dist(c_{j-1},c_j)`; up to 8 replicas | Regime of tiny lists (centroids = 16% of points); RNG diversifies directions. |

SOAR's motivation, useful beyond spilling [V]: a neighbour is hard to find when `<q, r>` is large, and that is
driven by `cos(angle(q, r))` far more than by `|r|`. On Glove-1M, second-nearest spilling and two independently
trained k-means both leave the two angles correlated, so both copies fail on the same queries.

### 2.2 Query-time duplicates

- ScaNN [V, builder source]: `database_spilling { spilling_type: TWO_CENTER_ORTHOGONALITY_AMPLIFIED,
  orthogonality_amplification_lambda, overretrieve_factor }`, default over-retrieve 2.0: take up to 2x candidates
  from the scoring stage, then deduplicate before rescoring. SOAR requires `dot_product`. Not in the public docs.
- RAIRS SEIL [V]: rows assigned to lists `(i, j)` form a cell; cells with at least 32 rows (about half of all rows)
  are stored once and referenced from the other list. A per-query visited-list set skips a referenced cell whose
  owner list was already scanned; leftover rows carry the other list id in their vector id and are dropped after
  scoring if that list was visited. SEIL cuts distance computations 4.1–12.0% and memory 6.4–42.5%.
- For us [D]: store the other list id (2 bytes) with each spilled row and test a 1,000-bit visited bitmap before
  the heap insert. No hash set needed.

### 2.3 Measured gain at 1M–10M

SOAR Table 2, Glove-1M (100-d), 2,000 lists, recall@100, points scanned [V]:

| Recall | No spill | Second-nearest spill | SOAR | SOAR gain |
|---|---|---|---|---|
| 0.80 | 19,983 | 21,126 | 18,352 | 1.09x |
| 0.90 | 59,063 | 61,392 | 52,292 | 1.13x |
| 0.95 | 127,819 | 135,612 | 112,488 | 1.14x |

Same table at 1B: 2.06x–3.36x (SPACEV), 2.39x–4.32x (Turing) at 0.90–0.95. Fig. 10 (DEEP samples, 400 rows per
list): the gain grows with dataset size and with the recall target; values are figure-only **[U]**.

RAIRS, IVF-PQ FastScan + refine, `nlist` 1,024 (SIFT1M, MSong 420-d, GIST 960-d) and 2,048 (OpenAI 1536-d, 5M),
k = 10 at recall 0.95 [V]:

| vs | Throughput | Distance computations |
|---|---|---|
| single assignment | 1.07–1.33x | 0.64–0.83x |
| second-nearest spill | 1.11–1.32x | 0.62–0.78x |
| SOAR loss used for L2 | 1.01–1.23x | 0.73–0.99x |

- `nprobe` at equal recall drops to 48–53% of single assignment (42–47% when every row is spilled).
- SOAR-for-L2 picks the same second list as AIR for 91–95% of rows on the 1M sets, 72% on SIFT1B; on OpenAI-1536
  at recall 10@10 the two are comparable.

### 2.4 Negative results

- Second-nearest spilling scans 5–6% **more** rows than no spilling on Glove-1M (table above) and "can hardly
  improve" on SIFT1M; it is worse than single assignment for top-10 on GIST [V].
- More than two assignments does not help: strict 2-assignment beats 3 and 4 on SIFT1M [V].
- Forcing a second copy for every row is worse than skipping rows whose primary list minimises the loss, on
  MSong, GIST and OpenAI [V].
- Gain is small at small scale and coarse partitions: 1.09–1.14x at 1M with 2,000 lists [V].

### 2.5 Index-size cost

- ScaNN duplicates only the PQ code: `4 + d/(2s)` bytes per row, i.e. +1/(2s+1) of an int8 index or +1/(8s+1) of
  a float32 index; measured +7.7% (Glove-1M), +16.8–17.3% (1B) [V].
- RAIRS, IVF-PQ module only: SIFT1M 38.2 -> 56.3 MB, GIST 240.6 -> 358.7 MB, OpenAI 1.83 -> 2.53 GB (+38% to
  +49%); naive spilling doubles it. Against the full-vector refine store that is +1.2–3.7% [V].
- **For us [D]:** the scanned code *is* the int8 vector (768 B/row), so spilling costs +40–100% of the code store
  unless the first-stage scan moves to a smaller code. Rows scanned at equal recall is the only honest metric.
  The primary copy still lives in its Voronoi cell, so exact mode is unaffected.

---

## 3. Partition quality

### 3.1 How many lists

Faiss paper, eq. 18 [V]: with exhaustive centroid search, equal-size lists and equal unit costs,
`N_dist = K + P*N/K`, minimum at `K = sqrt(P*N)`. It is "a rough approximation" because `P` must grow with `K` at
fixed accuracy, lists are unbalanced, and the coarse quantizer need not be exhaustive. Measured on BigANN at
recall@1 0.9 the optimum sits at `K/sqrt(N)` about 15–20. Search time at the best `K` scales as `N^a` with
`a` = 0.29 / 0.30 / 0.34 / 0.45 at recall 0.5 / 0.75 / 0.9 / 0.99.

Guidelines [V]: Faiss "below 1M vectors: K = 4*sqrt(N) to 16*sqrt(N)"; 1M–10M `IVF65536_HNSW32`. ScaNN:
`num_leaves` about `sqrt(n)`. SPANN: centroids = 16% of the points, more does not help. turbopuffer: about 100
rows per leaf (note 04).

Our costs [D]. Let `P(L) = P0 * (L/L0)^b` be the probes needed at fixed recall, `c_c`, `c_r`, `c_l` the cost per
centroid, per row and per probed list:

```
T(L) = c_c * L + P(L) * ( c_l + c_r * n / L )
L*   = [ c_r * n * P0 * (1-b) / ( c_c * L0^b ) ]^(1/(2-b))          (taking c_l = 0)
```

At 0.98 (`P0 = 80`, `L0 = 1000`, 350 us today = 30 us centroids + 320 us rows):

| Centroid cost | b | L* | Rows scanned | Time |
|---|---|---|---|---|
| 30 ns | 0.3 | 3,260 | 35k | 238 us (−32%) |
| 30 ns | 0.5 | 3,050 | 46k | 275 us (−21%) |
| 30 ns | 0.7 | 2,450 | 61k | 318 us (−9%) |
| 4 ns int8 pass + exact re-rank of 2P | 0.5 | 11,700 | 23k | about 157 us (−55%) |
| 4 ns int8 pass + exact re-rank of 2P | 0.7 | 11,500 | 38k | about 227 us (−35%) |

`b` is **unmeasured** on our data; the last two rows ignore `c_l`, and at about 86 rows per list a 150 ns per-list
overhead adds roughly 40%, which pulls the real optimum down to perhaps 4–8k. ScaNN already ranks centroids in
int8 (`quantize_centroids` gives `query_tokenization_type: FIXED_POINT_INT8`) [V].

### 3.2 Two-level routing

Quake Table 6, SIFT10M, 40,000 lists [V]: a flat centroid scan costs 4.85 ms of 6.9–10.3 ms. A 500-list upper
level probed to a 0.99 recall target cuts it to 2.6 ms; total 7.86 -> 5.08 ms at 0.90 and 10.3 -> 7.74 ms at 0.99.
An upper-level target of 0.80 drops end-to-end recall 0.91 -> 0.84, so the upper level must be probed generously.
CwA Table 2 [V]: 10M / 65,536 lists, HNSW over centroids 2,514 -> 6,271 QPS. At 1M with at most about 10k lists a
flat int8 pass is simpler and sufficient [D].

### 3.3 Ranking the lists (routing score)

- Standard vs spherical k-means, MS MARCO 8.8M, `L = sqrt(m)`, top-1 accuracy when probing 1% of lists
  (Vecchiato et al., SIGIR'24) [V]:

| Embedding (768-d) | Standard | Spherical | Learned linear router on spherical |
|---|---|---|---|
| TAS-B (unnormalised) | 0.835 | 0.915 | 0.933 |
| Contriever (unnormalised) | 0.895 | 0.938 | 0.946 |
| all-mpnet-base-v2 (normalised) | 0.952 | 0.958 | 0.966 |
| all-distilroberta-v1 (normalised) | 0.955 | 0.960 | 0.966 |

  (Normalisation status is from the model cards, not the paper [U].) Spherical matters when norms vary and has
  almost no effect on unit-norm vectors. The learned router is one
  `L x d` matrix trained with cross-entropy on (query, list holding the NN); the authors note smaller gains at
  768-d than at 384-d (MiniLM: 0.869 -> 0.938).
- Faiss [V]: on Contriever-1M (MIPS) spherical k-means lowers the imbalance factor more than IP assignment does.
- **Optimist** (Bruch et al., arXiv 2405.12207) [V]: rank lists by an optimistic estimate of the best row,
  `theta_i = <q, mu_i> + sqrt( (1+delta)/(1-delta) * q^T Sigma_i q )`, `delta = 0.8`, `Sigma_i` = diagonal plus a
  rank-`t` sketch (`t+2` vectors per list). Rows scanned vs ranking by `<q, mu_i>/|mu_i|`, top-100, spherical
  k-means, `sqrt(m)` lists:

| Dataset | at 0.90 | at 0.95 |
|---|---|---|
| NQ-Ada2 (1536-d) | −18% | −20% |
| MS MARCO MiniLM (384-d) | −22% | −7.7% |
| Text2Image | −23% | −22% |
| Music (varying norms) | −38% | −54% |
| GloVe | −11% | −5.5% |
| DeepImage (96-d PCA) | +9% | +10% |

  Ranking by the normalised mean already beats the raw mean and the ScaNN centroid score on all but Music.
  Cost [D]: `t+2` vectors per list multiplies routing time by about 10 at `t = 8`, which at 30 ns per centroid
  costs as much as the scan it saves; usable only as a re-rank of the top few hundred lists, or in the scalar
  form `<q,mu_i> + beta * sigma_i`.

### 3.4 Balance

- Faiss [V]: imbalance factor `IF = L * sum(n_i^2) / n^2`; expected distance computations scale with it.
- SPANN ablation, SIFT1M [V]: hierarchical *balanced* clustering beats hierarchical k-means and random centroids
  at recall@1 and @10 (figure only, no numbers).
- SuperKMeans (note 04): hierarchical balanced lists touch 21% fewer vectors at a fixed probe fraction but recall
  at that fraction is 0.937 vs 0.956, so the net is unclear.
- CwA [V]: "vanilla k-means is typically fairly balanced"; it enforces balance by an auction for latency variance.
- Verdict [D]: compute `IF` first. Below about 1.2 there is nothing to win.

### 3.5 Learned partitions

CwA Table 1, 1M vectors, QPS at recall@10 = 0.8 [V]:

| | Deep1M 1,024 lists | SIFT1M 1,024 | TextToImage1M 1,024 (OOD) | LAION1M 1,024 (OOD) |
|---|---|---|---|---|
| k-means | 9,161 | 5,274 | 3,592 | 811 |
| Neural LSH | 8,279 | 4,937 | 1,766 | 87 |
| USP | 6,058 | 1,637 | 764 | — |
| BLISS | 3,285 | 886 | 550 | 66 |
| CwA (linear) | 11,664 | 6,151 | 6,615 | 3,210 |

In distribution: 1.17–1.27x for CwA, below 1x for the others. Out of distribution: 1.8–4x. Only recall 0.8 is
reported; training is one to two orders slower than k-means. Nothing at 0.95–0.99 or at 768-d.

### 3.6 PCA-reduced clustering, boundary-aware assignment

- Clustering in reduced dimension: only the VectorChord data point in note 04 (768 -> 100 by random projection,
  0.949 vs 0.956 recall at equal QPS). Nothing new found.
- "Boundary-aware" assignment in the literature is spilling: SPANN closure, SOAR, AIR (section 2). SPFresh's
  reassignment of boundary rows after splits is in note 04.

### 3.7 How close can a partition index get to a graph at 0.95–0.99

Nothing new that overturns note 04. Two additions: RAIRS Fig. 7a has IVF-PQ FastScan + refine and RAIRS ahead of
Faiss HNSW on all five sets including OpenAI-1536 5M, but with batched multi-threaded queries [V]. CLIP Table 1
shows what plain IVF pays at 0.99 with 4,096 lists: 500 lists / 35% of rows on GloVe, 400 lists / 10% on Deep [V].

---

## 4. Ordering or pruning rows inside a list

| Method | Rule | Per-list cost | Measured |
|---|---|---|---|
| **Tribase** (SIGMOD'25) | exact triangle bounds per row (note 03) | O(rows), plus per-row metadata | At 0.99, 4,096 lists: data access 34% vs 35% (GloVe), 10% vs 10% (Deep), i.e. nothing (CLIP Table 1). TRIM reports over 100x lower pruning ratio than its relaxed bound [V both, competitor-measured]. |
| **TRIM** (SIGMOD'26) [V] | `g = (G(l,q) - G(l,x))^2 + 2*gamma*G(l,q)*G(l,x)`, landmark `l` = the row's PQ reconstruction, `gamma` a quantile of `1 - cos(theta)` | O(rows) table lookups | IVFPQ at 0.95, k = 10: +142%, +88%, +25%, +9% QPS on four sets. It corrects PQ estimates; not applicable once codes give certified bounds. |
| **CLIP** (arXiv 2606.29968) [V] | Sort rows by `x = d(c,v)`. Lower bound `lb(x) = x^2 - 2*lam*d(q,c)*x + d(q,c)^2`. Scan only rows with `x` between the roots of `lb(x) = d_k^2`: `x = lam*d(q,c) +/- sqrt(d_k^2 - (1-lam^2)*d(q,c)^2)`. Skip the list if the discriminant is negative. | 2 binary searches; 4 bytes per row | At 0.99: GloVe 500 -> 441 lists, 35% -> 21% rows; Deep 400 -> 215 lists, 10% -> 4% rows. Distance computations 0.75x (0.48–0.87x) of the best baseline at the largest `nprobe`. QPS +23% SIFT, +47% GloVe, +21% Deep, +12% Tiny, +6% MSong, **+29% GIST (960-d)**. Lists pruned 6.7–49.2%. Intra-list pruning alone: +5–29% QPS. No dataset above 960-d and no text embeddings. |
| iDistance (2005) | sorted by centroid distance, exact triangle window | | CLIP's stated predecessor; "bounds approach 0" in high dimension [U] |
| SPANN / SPFresh | posting length bounded by splitting, not truncation; a `SearchPostingPageLimit` caps pages read per posting at search | | semantics and row order not verified [U] |

Why exact bounds fail and relaxed ones can work [D]. On unit vectors with `s = <q, c^>`, `t = <v, c^>` and `psi`
the angle between the two residual directions around `c^`:

```
<q, v> = s*t + sqrt(1-s^2) * sqrt(1-t^2) * cos(psi)
```

The exact bound sets `cos(psi) = 1` (the cone or triangle bound) and prunes only when the two polar angles differ
by more than the neighbour angle. With typical values (`t` about 0.65, `s` 0.5–0.77, k-th similarity 0.75) the
polar angles are 40–60 degrees apart from nothing, so it never fires. The relaxed bound replaces 1 by a calibrated
`lam`. CLIP calibrates `lam` as a 0.001-quantile over **all** (query, row) pairs; true neighbours are exactly the
small-angle tail (SOAR's observation), so the recall loss concentrates on them. Calibrate on (query, true
neighbour) pairs instead: `lam` = the 0.99-quantile of `cos(psi)` among true top-k rows that sit in a non-nearest
list. Then at most 1% of such neighbours are lost by construction.

Because a per-row test costs about as much as our 4 ns scan, only range pruning over sorted rows (two binary
searches, or block min/max) can pay.

---

## 5. Worth an experiment (ranked)

All experiments are offline on the 1M x 768-d set with 1,000 queries plus ground truth: centroids, assignments,
list sizes and exact top-10. No index changes are needed to decide. Expected reductions are in rows scanned at
equal recall@10; ranges marked [D] are extrapolations from other datasets and are **unverified** on 768-d text.

**0. Measure the headroom first (one script, decides the rest).**
- Per query, the rank of the list holding each true top-10 row gives the recall-vs-rows curve, the per-query
  oracle, and the knapsack oracle of section 1.5. Also `IF = L*sum(n_i^2)/n^2`, and `b` from re-clustering at
  L = 2,000 / 4,000 / 8,000.
- Expected: oracle about 0–10% below fixed at 0.95 and 25–40% at 0.99 [D from Quake, QASP, LAET].

**1. More lists, cheaper centroid ranking.**
- Rule: `L` = 4,000 (then 8,000); rank centroids with the int8 kernel, re-rank the best `2P` exactly.
- Experiment: the `b` fit from step 0 into `T(L) = c_c*L + P(L)*(c_l + c_r*n/L)`; then one real build at the
  predicted optimum.
- Expected rows: `1 - (L0/L)^(1-b)`, i.e. −35% to −50% at 0.95 and −25% to −45% at 0.99 for L = 4,000 [D, `b`
  unmeasured]. Time: −10% to −30% with 30 ns centroids, up to −35% to −55% with the int8 pass.

**2. One-feature calibrated stop.**
- Rule: after scanning the nearest list, for each next list compute
  `m_j = (d(q,c_j)^2 - d(q,c_1)^2) / (2*|c_j - c_1|*rho_k)` with `rho_k` the running k-th distance. Fit `g(m)` by
  isotonic regression of (true top-10 rows in list j)/10 on `m`. Scan while `g(m_j)/|list_j| >= mu`. Compare
  against the same fit on rank alone (= fixed nprobe), on `d(q,c_j)/d(q,c_1)` (SPANN), and against APS with an
  effective dimension fitted in place of 768.
- Experiment: replay the 1,000 queries in list order, 5-fold over queries.
- Expected: 0% to −15% at 0.95, −20% to −35% at 0.99 [V range on other sets; 960-d results sit at the low end].

**3. Direction-aware spilling.**
- Rule: for each row take its 10 nearest centroids and add a second copy at
  `argmin |r'|^2 + lam*(r.r'/|r|)^2` (SOAR, `lam = 1`) or `argmin |r'|^2 + 0.5*r.r'` with `r = c - x` (AIR); keep
  one copy when the primary list is the argmin. Deduplicate with the other-list id and a visited bitmap.
- Experiment: count a neighbour as found when either list is in the scanned prefix; cost = sum of spilled list
  sizes. Include second-nearest spilling as the control that should lose.
- Expected: −15% to −35% at 0.95 [V: 0.64–0.83x on 1M–5M incl. 1536-d; SOAR Glove-1M only −12%]; −20% to −40% at
  0.99 [D]. Cost: +40% to +100% of int8 code bytes.

**4. Sorted rows with a neighbour-calibrated window.**
- Rule: store each list sorted by `t = <v, c^>`. With `s = <q, c^_j>` and running k-th similarity `tau`, scan
  only rows where `s*t + sqrt(1-s^2)*sqrt(1-t^2)*lam >= tau`; skip the list when `s^2 + lam^2*(1-s^2) < tau^2`.
  `lam` = 0.99-quantile of `cos(psi)` over (query, true top-10 row in a non-nearest list).
- Experiment: histogram `cos(psi)` for true neighbours vs all rows; then count surviving rows per probed list.
- Expected: −10% to −30% at 0.95, −20% to −40% at 0.99 [D from CLIP on sets up to 960-d]. Loses up to 1% of
  non-home neighbours by construction. Dead if the two histograms overlap.

**5. Routing score.**
- Rule: rank lists by `<q,c>/|c|`, by L2, by raw `<q,c>`, and by `<q,c> + beta*sigma_c` with `sigma_c` the
  per-list residual standard deviation along a few principal directions.
- Experiment: recall-vs-rows curve per score from the same data.
- Expected: 0% to −10% on unit-norm vectors, up to −20% [V: NQ-Ada2 1536-d at 0.95].

**Not worth an experiment:** SPANN's epsilon rule alone; exact triangle or cone pruning of rows; second-nearest
spilling; three or more assignments; learned partitions for in-distribution queries; conformal calibration as the
stopping rule (0–20%, needs exchangeable calibration queries, see note 03).

Stacking [D]: steps 1–3 multiply to roughly 0.3–0.5x rows at 0.98, i.e. the 2x gap to HNSW is plausibly closable
but only if `b` is at most about 0.6 and spilling behaves as on RAIRS's sets.

---

## 6. Verification ledger

Read this session [V]: Quake (arXiv 2506.03437 sections 2.3, 5, 7.6–7.7 and `geometry.h`); SPANN (arXiv
2111.08566 sections 3.2, 4.2.3); LAET (author PDF, sections 3–5, Tables 2, 3, 8, 10); ConANN (PVLDB 19, sections
4–6); DARTH (arXiv 2505.19001 sections 3.1, 3.3.2, 4.1.3–4, 4.2.10); QASP (arXiv 2607.29606 sections II, III, VI);
Helmsman (OSDI'26, section 4.3 excerpts); CLIP (arXiv 2606.29968 sections 1, 3, 6); TRIM (arXiv 2508.17828
sections 3, 6 excerpts); SOAR (arXiv 2404.00774 sections 3, 5, appendix A); RAIRS (arXiv 2601.07183 sections 4–6);
ScaNN builder source and `algorithms.md`; Faiss paper (arXiv 2401.08281 section on IVF) and wiki guidelines;
Vecchiato et al. (arXiv 2404.11731, whole); Optimist (arXiv 2405.12207 sections 1–3); CwA (arXiv 2607.13728
sections 3–5).

Not verified [U]: Quake's technical report (cap formula taken from code; inner-product derivation unread); SOAR
Fig. 10 values; SPANN Fig. 9–12 values; Tribase's own high-dimension numbers (only as re-measured by CLIP and
TRIM); DARTH+ and Tao (carried from note 03); SPTAG `SearchPostingPageLimit` semantics; the ConANN threshold
formula line; the four dataset names behind TRIM's IVFPQ gains; any result for these methods on Cohere 768-d.

Derived here [D]: the cost model and optimum list counts; the knapsack form of the stopping rule; the spherical
relaxed-window rule and its calibration on true neighbours; the 768-d sharpness estimate for APS; all "expected"
ranges in section 5.
