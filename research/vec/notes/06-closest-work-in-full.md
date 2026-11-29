# 06 — The closest work, read in full (2026-11-27)

Adds to `02-quantization.md` and `03-pruning-and-guarantees.md`; nothing below repeats their
abstract-level summaries except where the full text corrects them. Tags: **[paper]** stated in the
source, **[code]** read in the source's repository, **[derived]** my own reasoning (not tested),
**[unread]** not read.

Our engine, as read in `engine/src/scan.rs` and `build.rs`, for reference: per level a row keeps
int8 codes with a per-coordinate step of 4 sigma_j / 127 and 16 bytes of numbers
(`l1 = sum|code|`, `err = |B_l - step*code_l|`, `rho = |B[hi..]|`, `half = |b|^2/2`). The scan
bounds `<A,B>` from above by `t*dot + (t/2)*l1 + |A_l|*err + |A_rest|*rho`; the bar is the k-th
smallest *upper* bound of fully read rows; the final bound uses unrounded weights, so its only
slack is `sum_l |A_l|*err_l` plus the guard. Lists are k-means on the leading 128 rotated
coordinates.

## 0. Findings that change something

1. **Cluster-level skipping with a certificate: no source does it at these dimensions, and three
   sources measured that it fails.** Chiang's "27 of 1024 clusters" counts where the ~1,000
   *fetched full vectors* live after every row's resident sketch has been scanned; it is not a skip
   rule (§6). PQR-Search tried partition summaries (spheres, boxes, PCA, cones) and reports that
   all failed; its only deterministic skip is a residual-norm window worth 0.90–1.04x on
   768–1024-d text (§3). A November 2026 Zenodo preprint ("Trigpoint", §7) is the nearest thing to
   our design and states that region certificates "prune almost nothing" on transformer
   embeddings.
2. **There is a closer prior work than any in notes 02/03**: Puello Fuentes & Namrud,
   "Calibrated, Certified Pruning for Partitioned Vector Search" (Zenodo, 10 and 20 Nov 2026). It
   has an int8 PCA head, per-level error and tail norms, a deterministic level bound with the
   quantisation error folded in, a certificate, and a Lean 4 proof. Its exact mode takes 83.8 ms
   per query at 1M x 1,536 on one thread, slower than a dense GEMM (41.6 ms). See §7.
3. **The price of determinism has a number.** PQR-Search answers exact-with-probability-0.99
   queries at 1.49 ms on 1.34M x 768 (one Zen 5 thread) from a 23-byte first-stage record. That is
   about 1.1 ms per million against our 4.3 ms, on different hardware and data.
4. **Our remaining headroom is in bytes read by the first pass, not in the final bound.** Only
   about 7 of the ~17 rows handed to the host are excess, so (c) has a hard ceiling; the first
   pass reads 144 MB per million rows.

## 1. Panorama (arXiv 2510.00566 v4, 2 Jul 2026)

Read: all of §1–§8. **[unread]** Appendix A (full proofs); every figure.

- **Bound [paper].** For orthogonal `T` and level ends `m_1 < ... < m_L = d`:
  `LB^l = |Tq|^2 + |Tx|^2 - 2( p^(0,l) + sqrt(R_q^(l,d) * R_x^(l,d)) ) <= |q-x|^2`, relaxed to
  `A^l - 2*eps*C^l`. Exact at `eps = 1`. Storage is `4(L+1)` bytes of cumulative tail energies per
  point.
- **Level placement [paper].** Equal-width levels `b = d/L`. On GIST, `L = 30` (width 32) gives
  16.6x over `L = 1`; `L = 120` falls to 8.4x. Width 16 beats width 15 by 1.22x because kernels
  are specialised for multiples of 8.
- **Batching [paper].** `B = 1024` vectors per batch, level-major layout. The bar is the previous
  batch's k-th distance. `B = 1024` is 6.6x over unbatched; `B = 8192` drops to 3.8x from
  staleness. Three kernels per level: dot products, mask against the bar, compaction to a dense
  index array. Level 1 skips the indirection.
- **Robin Hood rotation [paper].** It exists only for PQ. Sweep levels front to back; a level whose
  energy exceeds `kappa * mean` gets a Haar-random rotation over itself plus the shortest suffix
  that brings its expected energy down to the cap. Then an independent Haar rotation inside each
  level. It helps because PQ assumes equal variance per subvector while pruning wants
  front-loading; `kappa` trades the two (`kappa = 4` on Ada). For flat storage the paper says
  plain PCA prunes best.
- **Prop. 5.1 [paper].** With tail energy `E(m) ~ exp(-alpha*m/d)`, norms at most `R`, and
  concentrated distances: gap `<= 4R^2 * exp(-alpha*m/d)`, depth
  `rho ~ min{d, (d/alpha) * ln(4R^2/Delta)}` with `Delta = |q-x|^2 - d_k`, so
  `E[Cost] <~ c*N*d/alpha`.
- **Prop. 5.2 [paper].** With separate decay rates the remainder decays at
  `(alpha_q + alpha_x)/2`, so `E[Cost] <~ 2*c_ood*N*d/(alpha_q + alpha_x)`: at worst 2x slower.
  Measured on GIST: 25.1x / 19.2x / 12.1x over Faiss at relative contrast 3.00 / 1.70 / 1.35.
- **Numbers [paper].** One thread, Xeon Gold 5416S 2.0 GHz, AVX-512, k = 10, exhaustive IVFFlat,
  `eps = 1`: 18.7x on GIST/960 and 17.2x on Large/3072 over Faiss. Dimensions scanned: arXiv/768
  7.5%, Ada/1536 8.1%, Large/3072 6.1%. Wall-clock for arXiv/768 and Ada/1536 at `eps = 1` is only
  in Figure 5 **[unread]**.
- **IVF-PQ variant.** Per level it accumulates LUT sums for that level's sub-quantisers and reuses
  the same mask kernel. The main text gives no separate inequality. The reading consistent with
  "preserving the recall of the underlying index" is that it bounds the PQ (ADC) distance against
  the running k-th PQ distance, not the true distance **[derived; appendix unread]**.
- **Left open by the paper:** 8-bit tail energies and their effect on exactness.

For us: nothing to take from the rotation. 7.5% of 768 dimensions is about 58 dimensions per row
with fine levels, against our 128 for every row, which motivates experiment 1.

## 2. CertEx, Lychee, Zarc (arXiv 2610.21325, 2610.30697, 2611.29252)

Read: CertEx §1–§5 and Appendices A, C, F, G, H; Lychee all sections; Zarc §1–§6 and Appendices
A–G, I, J. **[unread]** CertEx Appendices D, E; Zarc Appendices H (figures), K–P; all figures.

- **Lifted projection [paper].** `l(x) = [V(x-c); |(I - V'V)(x-c)|]`, and
  `|l(q) - l(x)| <= |q - x|`. The proof is Pythagoras plus the reverse triangle inequality on the
  two residuals. This is our level bound with one level.
- **Survivor ball [paper].** A kept row satisfies
  `|q-x|^2 <= U^2 + eta + 4*rho(q)*rho(x)`. Survivors approach `k*s` for anchor stride `s`.
- **Rounding certificate [paper].** Four extra fp16 coordinates per row carry upper bounds on
  `|l(x)|` and on the rounding error, plus `a(x)/2` split into high and low parts. One dot product
  then returns a value that keeps every row within `U`. Accumulation error is bounded by
  `gamma = 16*L*2^-24` times the sum of absolute products; the measured error is 0.42–0.76% of
  that bound.
- **int8 variant [paper].** Per-row scale `s_x = max|z|/127`, and
  `<z_q, z_x> <= s_q*s_x*( <w_q,w_x> + |d_q|*|w_x| + |d_x|*(|w_q| + |d_q|) )`: Cauchy–Schwarz on
  both rounding vectors, as ours. At equal width it keeps more survivors: 327 to 452 on DINOv2 at
  `m = 635`, 178 to 641 on BIGANN-10M at `m = 123`.
- **Choosing m [paper].** Widths are large: 507 of 768 for CLIP-L, 635 of 768 for DINOv2-B (1 KB
  per row). Throughput is unimodal in `m` with a flat top: too narrow loses up to 5x, too wide
  5–35%. "Smallest width holding 95% of the variance" reaches at least 0.87 of the best. The best
  width shrinks as N grows (BIGANN: 123 up to 20M, 59 from 50M) and the variance rule breaks for
  out-of-distribution queries. Zarc tunes by running two small prefixes and extrapolating survivors
  with a power law.
- **Prune rate against width at 768-d [paper].** Lychee on DINOv2 with 200 probed lists (about
  280k rows): verified rows per query 90,008 at `m = 127`, 18,438 at `m = 255`, 151 at `m = 507`.
- **Thresholds [paper].** CertEx takes the k-th exact distance among the best of every s-th row.
  Zarc first screens the two nearest partitions (about 0.2% of rows) and verifies four candidates
  per requested neighbour; that leaves 3.8–5.0x fewer survivors on BIGANN. Then it still screens
  **all** rows.
- **Local projections [paper].** One PCA basis per partition around its centroid; the query is
  projected once per partition. Survivors on DINOv2 fall from 842k to 150k, and 2.4x on SIFT.
- **Ordered verification [paper].** Sort survivors by certified bound and stop when the next bound
  exceeds the current exact k-th distance. Lychee reads 151 of 2,410 survivors; Zarc 699 of 5,593.
- **Filters in Zarc [paper].** Either the predicate is applied to rows that pass the threshold,
  with the threshold taken from admitted anchors only; or a label-sorted copy of the rows is
  screened per label, so work shrinks with selectivity. One label per row.
- **Updates [paper].** New rows use the existing projection; the certificate maxima are raised
  before a search can see the rows.

None of the three skips a partition by a bound. Lychee skips unprobed lists and is approximate.

## 3. PQR-Search (arXiv 2611.07579 v2)

Read by a delegated reader from the PDF, pp. 1–50 and 56–66; I read §1–§2.2 myself. The arXiv HTML
is broken after Table 1. **[unread]** per-dataset pass rates (not in the paper); figures.

- **Test [paper].** With centroid `c`, `x = |o - c|`, `Phi = |q - c|`, unit residuals and
  `rho = <o,q>`: a row is within `r` iff `rho >= theta(r) = (x^2 + Phi^2 - r^2)/(2*x*Phi)`. Prune
  iff `rho_hat + f*kappa*eps0 < theta(r)`.
- **Error law [paper].** `rho_hat - rho = sqrt(1 - rho^2) * kappa * zeta`, with
  `P[zeta < -s] = (1/2) * P[Beta(1/2, (D-2)/2) > s^2/(D-1)]`. For exact search the budget is
  `delta/k` per true neighbour (union bound over k, not n). At D = 768, k = 10, delta = 0.01 that
  is `eps0 ~ 3.1–3.3`.
- **Radius [paper].** `r` is the k-th exact distance over all rows of the 2 nearest partitions
  (about 2,000 rows). Theorem 5: it may shrink whenever an exact distance is computed, as long as
  each `r` used is the maximum over some k distinct rows.
- **How scanning is shortened [paper].** Rows are sorted by `x` inside a partition; rows outside
  `|x - Phi| <= r` are dropped without reading codes, and a partition with an empty window is
  skipped. That is the only deterministic skip. Rows tested: 40–47% on SIFT, 70–80% on YFCC-10M.
  Time gain: 1.20–1.43x on SIFT, 0.90–1.04x elsewhere, including the 768–1024-d text sets.
- **Negative results, Appendix C.5 [paper].** Partition summaries (spheres, boxes, PCA, cones),
  certification with PQ centroids, and a subspace pigeonhole all failed. Block skipping, a dual
  128/256 first stage and a 4-bit prefilter gave 0.88–1.03x.
- **Lower bound, Theorem 8 [paper].** In a probe model where centroids, assignments and residual
  norms are free and each row's direction is hidden, a deterministic rule can leave at most `m`
  cells unprobed; for exact search, none.
- **Layout [paper].** Stage 1 is 23 bytes per row: a 128-bit prefix, three 8-bit coefficients
  (per-partition minimum rounded down, step rounded up) and `x`. Later stages read more bits of
  the same code.
- **Floating point, Appendix A.3 [paper].** Left side computed no smaller than exact, right side no
  larger, with every bound summed into one slack; distances that feed `r` are inflated by their
  fp32 bound; near-ties re-ranked in fp64. Cost at most 2%.
- **Updates and filters [paper].** Delta segment plus deletion bitmap; the guarantee holds at
  every time without splitting delta. A failure persists under a fixed rotation (0.87–0.88
  conditional probability) until a merge re-rotates. Filtered search marks non-qualifying rows in
  the bitmap; cost does not shrink with selectivity.
- **Numbers [paper].** Threadripper PRO 9975WX, AVX-512, one thread, exact mode at delta = 0.01:
  arxiv 1.34M x 768, 1.49 ms (k = 10) and 2.75 ms (k = 100); GIST 1.75 ms; msmarco 8.84M x 1024,
  8.86 ms. That is 48–73x over IndexFlatL2. Exact distances: median 0.17% of rows. Against HNSW32
  tuned to mean recall 0.99: 2.5x its latency (geometric mean); 3–11x slower on arxiv and agnews.
  18.3x faster than PDX-BOND; Tribase over all partitions is 0.74–1.41x Flat.
- **Price of determinism [derived by the reader].** The worst case of `zeta` is `sqrt(D-1)`, 27.7
  at D = 768, against 3.1–3.3: a deterministic 1-bit bound is 7–8x looser.

## 4. SAQ (arXiv 2509.12086)

Read: §3–§5. **[unread]** §1–§2 (covered in note 02); figures 8–12.

- **Bit allocation [paper].** Error model `ERROR(Seg, B) = (1/(2^B * pi)) * sum sigma_i^2`. A
  dynamic programme over (dimensions covered, bits used) appends one contiguous segment at a time;
  `O(D^2 * Q)`, under a second. Segments are multiples of 64 dimensions; the plan with the fewest
  segments within 0.1% of the minimum error is kept.
- **Code adjustment [paper].** Start from the uniform grid code; for `r` in 4–8 rounds, move each
  coordinate by one step if that raises `cos(code, vector)`. `O(r*D)`.
- **Prefix property [paper].** The top `b` bits of every B-bit coordinate form a valid code with
  step `Delta * 2^(B-b)`.
- **Multi-stage estimator [paper].** Segments in decreasing variance; an unread segment is bounded
  by `m * sqrt(sum q_i^2 * sigma_i^2)` (Chebyshev over the dataset's variances, `m = 4`). This is
  distributional, not per row, so it gives no certificate. It reads 1.9–4.0x fewer bits than
  E-RaBitQ's estimator.
- **Error against bits [paper].** Mean relative error at 4 bits: 0.09% on OpenAI-1536, 0.05% on
  GIST; E-RaBitQ is 2.5x and 5.4x worse. Error falls as `2^-B`.

For us **[derived]**: our allocation is 8 bits on every coordinate with a step proportional to
sigma, which is the uniform plan SAQ improves on. The prefix property is what makes a nibble-first
pass possible (experiment 2). Code adjustment has a deterministic use only if the code error is
bounded through the component of the query orthogonal to the code (experiment 3).

## 5. FEXIPRO and LEMP

Read by a delegated reader: FEXIPRO §1–§9 and Appendix A; LEMP in the TODS 2016 author draft.
**[unread]** the SIGMOD 2015 LEMP paper in full; all plots.

- **FEXIPRO integer bound [paper].**
  `q'p <= sum( floor(q_s)*floor(p_s) + |floor(q_s)| + |floor(p_s)| + 1 )` after scaling by
  `e/max`, `e = 100`. It is an L1-times-L-infinity rounding allowance, the same form as our
  `(t/2)*l1` term and looser than Cauchy–Schwarz on a stored error norm.
- **Incremental pruning [paper].** One check point at the smallest `w` holding 70% of the singular
  values; the paper says more check points cost more than they prune (d = 50).
- **Monotone reduction [paper].** A translation that makes coordinates non-negative, then
  Cauchy–Schwarz in the translated space. It is an extra upper-bound test, not an early stop
  **[derived by the reader]**: it equals a tail bound from a second pivot.
- **LEMP bucket rule [paper].** Buckets by norm; skip when `theta / (|q| * l_b) > 1`. No bucket
  rule uses direction.
- **At 768-d unit norm [derived].** Every `l_b = 1`, so the skip never fires. A coordinate
  interval from LEMP's COORD at threshold 0.8 and `|q_f| ~ 0.3` has half-width 0.57: vacuous. On
  GloVe-100 the paper's own top-1 run still verifies 44% of rows.

## 6. Chiang, "Exact Nearest-Neighbor Search with Composable Lower Bounds" (Zenodo 22682254 v2)

Read: the whole PDF text; `hybrid_search.py`, `ooc_bench.py`, `locality_stats.py`. **[unread]**
`diagnose.py`, `knn_bench.py`.

- **Bounds [paper].** PCA prefix distance (no tail term), and per point
  `|q - p| >= | |q - c(p)| - d_p |`. A per-cluster form `|q - c| - r_c` is stated.
- **What runs [code].** `query()` computes the ball bound for all N rows, then prefix distances on
  the survivors from a resident sketch holding the first `max(levels)` rotated coordinates of
  **every** row in fp32. Cluster radii are computed in `fit()` (`self.R`) and never read by
  `query()`; the out-of-core index does not load them.
- **The 27 of 1024 [code, paper].** `fetch()` counts
  `len(np.unique(assign[last_fetched]))`: the clusters containing the rows whose full vectors were
  read (probe, re-probe, finalists; about 1,014 rows). Uniform placement would touch about 644.
  It measures locality of the answer's neighbourhood, used to batch disk reads.
- **What the paper says about cluster skipping [paper].** "the cluster level bound alone is a weak
  block-skipper: on SIFT1M, 40–52% of clusters survive it". The per-point ball level was rejected
  on all four real datasets (survivors 50–99%; 92% on GIST; 99–100% at k = 100).
- **Numbers [paper].** i9-9900K, AVX2, NumPy. DBpedia ada-002 1M x 1536, k = 1: 12.8x fewer terms,
  6.0x over NumPy brute force, 0.64% finalists; k = 100: 0.8x. Cold reads: 318 ms against a 5.4 s
  scan.

**Answer.** It does not skip clusters by a bound, and it does not certify exactness without
touching other clusters' rows: the certificate is a per-row prefix bound evaluated on every row.

## 7. 2026 work that prunes at group level

- **Puello Fuentes & Namrud, "Calibrated, Certified Pruning for Partitioned Vector Search"**
  (Zenodo 10.5281/zenodo.24096815, v2 24386755). Read: §2–§3, parts of §5–§6 from a PDF text
  extraction that dropped most symbols. **[unread]** tables 2–5, 12–17 in full; appendices.
  - Bound: `l_h^2 = max(|q_h - xhat_h| - e_h(x), 0)^2 + (t_h(q) - t_h(x))^2 <= |q - x|^2`, with
    `e_h` the int8 error norm and `t_h` the tail norm, at `h` in {32, 128, 256}. Triangle
    inequality on the head, where ours uses Cauchy–Schwarz on the inner product.
  - Region corollary: a shard is skipped if the **minimum over its points** of the per-point bound
    exceeds the round-1 k-th distance. The coordinator computes that minimum from every point's
    sketch, so it is not a summary-based skip.
  - Measured: at 64 shards of 1M text points the exact second round still opens 28–34 more shards;
    at 4–16 shards of 75k it opens 95–99% of the rest. A union of 64 balls per shard gains 9% on
    ada-002 and nothing on GIST.
  - Their explanation: "a region summary can only bound the tail by its norm"; tail cosines are
    near 0 for random pairs and 0.03–0.43 for true neighbours.
  - Strict prune rate on 1M text-embedding-3-large at h = 32 / 128 / 256: 2.6% / 72.5% / 98.6%.
  - Exact mode, one thread, 16-CPU VM: 83.8 ms (text 1M, 11.9% of dimensions) and 28.2 ms
    (GIST1M); Panorama flat 94.3 and 34.8 ms; Faiss flat 41.6 and 27.2 ms.
- **CLIP, cosine-law list pruning** (arXiv 2606.29968). Read §3.2–§3.3 only. Cluster bound
  `lb_min = (1 - lambda^2) * |q - c|^2` with `lambda = cos(theta_min)`. `lambda` is set from the
  0.001 quantile of sampled angles, and the paper says this "may incur a slight loss in accuracy".
  Not certified. It removes 6.7–46.2% of already-probed lists. With `theta_min = 0` it is the
  triangle inequality.
- **Not read beyond the abstract [unread]:** KuroANN (arXiv 2611.32908, lower bounds for SSD reads
  in filtered search); TRIM (PACMMOD 2025, relaxed triangle bounds with PQ landmarks).

No 2026 source reports a certified group-level skip rate above zero on 768–1536-d text embeddings.

## 8. Mechanisms worth an experiment (ranked)

All on the 1M x 768 set with the existing queries. Expected gains are estimates, not measurements.

1. **Re-cut the first level, with 4-byte row numbers.** (a)
   - Why: Panorama averages about 58 of 768 dimensions; we read 128 plus 16 bytes of numbers for
     every row. PQR-Search stores its row coefficients in 8 bits each, rounded the safe way.
   - Experiment: offline, for prefix widths 16 to 128 in steps of 16, compute our bound against the
     final bar for 1,000 queries and record the pass rate `p(w)`. Pick the ladder minimising
     `(w1 + m) + p(w1)*(w2 - w1 + m) + ...` for `m` = 16 and 4 bytes.
   - Expected: numbers alone, 144 to 132 bytes (8%, near certain). A 64-wide first level pays if
     `p(64) <= 0.4`: about 1.3–1.5x fewer first-pass bytes. If `p(64) ~ 0.8`, nothing.
2. **Nibble-first pass over level 1.** (a)
   - Why: SAQ's prefix property. Four bits leave about 11–15% relative code error **[derived]**;
     1–2 bits are too loose for a deterministic bound (PQR: 7–8x).
   - Experiment: offline, split existing level-1 codes into high and low nibbles; bound the low
     nibble by Cauchy–Schwarz on a stored `|lo - 7.5|`; count rows dismissed from 64 bytes.
   - Expected: 1.3–1.8x fewer first-pass bytes if at most 15% pass. Needs a nibble kernel; no gain
     if the scan is compute-bound rather than bandwidth-bound.
3. **Tighter code-error term in the final bound.** (c)
   - Why **[derived]**: with `c_l = <chat_l, delta_l>` known at build,
     `<A_l, delta_l> <= est_l*c_l/|chat_l|^2 + sqrt(|A_l|^2 - est_l^2/|chat_l|^2) * sqrt(err_l^2 - c_l^2/|chat_l|^2)`.
     This replaces `|A_l|` by the part of `A_l` orthogonal to the code. The triangle form in §7 is
     a weaker relative of it.
   - Experiment: offline on the returned rows, recompute `lower`/`upper` and count rows with
     `lower <= k-th upper`. Also count rows with `lower <= exact d_k`, which is what ordered
     verification at the host would fetch.
   - Expected: 17 rows to 13–15. The ceiling is 10, so at most 7 rows are at stake.
4. **Oracle bar.** (a, c)
   - Why: Zarc, Lychee and PQR-Search all seed from exact distances; ours is the k-th upper bound.
   - Experiment: rerun the scan with the bar fixed at the exact k-th distance, and at the exact
     k-th among the two nearest lists. Compare level-1 pass rate with 3%.
   - Expected: 10–20% fewer level-1 survivors in distribution, more for hard queries. It bounds
     what any seeding scheme can give.
5. **List-level and numbers-only skips, measured once.** (b)
   - Experiment: per list store `max|B_H - c_H|`, `max rho`, `min half`; count lists whose bound
     clears the bar. Per row, count rows dismissed from a stored `|B_H - c_H|` without codes.
   - Expected: about 0 lists and at most 5% of rows. The value is a measured negative result of
     our own beside Chiang, PQR-Search and Trigpoint.
6. **List-relative tails, then local bases.** (a)
   - Why: PQR-Search's margin scales with the residual norms; Zarc's local projections cut
     survivors 5.6x on DINOv2.
   - Experiment: one pass computing, per list, the share of tail energy explained by the list's
     mean tail. If it is at least 0.2, store `|B_T - c_T|` and add one exact `<A_T, c_T>` per
     list. Local PCA per 16–64 coarse partitions only if that pays.
   - Expected: tail slack down 3–10%; pass rate 3% to about 2.5%. Low.

Not worth an experiment: Robin Hood shaping (PQ only); FEXIPRO's integer bound and monotone
reduction; LEMP's bucket rule; CLIP's cosine law (uncertified); deterministic 1-bit codes.

## 9. Reading coverage

| Source | Read | Not read |
|---|---|---|
| Panorama v4 | §1–§8 | Appendix A, figures |
| CertEx | §1–§5, App. A, C, F, G, H | App. D, E, figures |
| Lychee | all | figures |
| Zarc | §1–§6, App. A–G, I, J | App. H, K–P, figures |
| PQR-Search v2 | pp. 1–50, 56–66 (delegated; §1–§2.2 by me) | figures |
| SAQ | §3–§5 | §1–§2, figures |
| FEXIPRO | §1–§9, App. A (delegated) | plots, Tables 5–6 |
| LEMP | TODS 2016 draft (delegated) | SIGMOD 2015 paper in full |
| Chiang v2 | full PDF, three source files | `diagnose.py`, `knn_bench.py` |
| Puello Fuentes & Namrud | §2–§3, parts of §5–§6, symbols lost | most tables, appendices |
| CLIP 2606.29968 | §3.2–§3.3 | rest |
| KuroANN, TRIM | abstracts | everything else |
