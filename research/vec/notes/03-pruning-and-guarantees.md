# 03 — Distance-computation pruning and search with guarantees

Reading note, compiled 2026-11-27 from primary sources (papers, official repos, vendor docs).
Conventions: `q` query, `x` data vector, `D` full dimension, `d`/`m` prefix length, `τ` (or `d_k`) the
current k-th best distance, `N` corpus size. "Exact" means provably identical to brute force (up to ties);
"probabilistic" means a stated failure probability; "empirical" means no guarantee.
Anything tagged **[unverified]** was not confirmed from a primary source in this session.
Items tagged **[derived]** are my own arithmetic on published numbers.

## 0. TL;DR

1. **The pruning core we are considering is known.** "Orthogonal (PCA) rotation, scan a prefix, bound the
   tail with Cauchy–Schwarz on stored tail norms, prune against the running k-th distance, visit clusters
   nearest-first so the threshold tightens early" is exactly **Panorama** at `ε = 1` (upstream in Faiss
   since Oct 2025), and is the same inequality as **FEXIPRO** (SIGMOD 2017, exact MIPS) and the
   INCR bound of **LEMP** (SIGMOD 2015). Adding a triangle-inequality cluster/ball bound is **Tribase**
   (SIGMOD 2025) and a Sept-2026 Zenodo preprint (Chiang). The filter-and-refine correctness argument is
   GEMINI (1994) / Seidl–Kriegel (SIGMOD 1998) / VA+-file (CIKM 2000).
2. **Realistic exact speedups on 768–3072-d text embeddings:** deterministic PCA-prefix pruning touches
   ~6–8% of coordinates under an IVF-ordered exhaustive scan (Panorama Table 3: arXiv/768 7.5%, Ada/1536
   8.1%, Large/3072 6.1%), i.e. roughly **10–17x over a single-thread SIMD scan**. Without a transform
   (PDX-BOND on raw vectors) it is only ~2x (36–50% of coordinates). Probabilistic "exact with
   probability 1−δ" using 1-bit codes reaches **20–60x** (PQR-Search, Nov 2026). All remain O(N).
3. **Guarantee landscape:** conformal methods (ConANN) give only a *marginal* (average-over-queries)
   guarantee and break under query drift; learned predictors (LAET, DARTH, DARTH+) are empirical or
   quantile-calibrated; **PQR-Search** gives a per-query `Pr[Recall(q) < τ] ≤ δ` over index-internal
   randomness; only bound-based filter-and-refine gives a deterministic guarantee.
4. **Novelty verdict:** no production vector database or Postgres extension I checked offers *indexed*
   exact kNN or a per-query certificate; every "exact" mode is a brute-force scan. The algorithmic core is
   prior art; what is open is (a) the system contract inside Postgres, (b) *deterministic* bounds from
   *quantized* compact codes at embedding dimensionality with floating-point soundness, and (c) a
   per-query deterministic certificate in approximate mode. See section 8.

## 0.1 Corrections to the brief

- **DDC is not by the ADSampling authors.** DDC ("Effective and General Distance Computation for
  Approximate Nearest Neighbor Search", ICDE 2025) is by Yang, Li, Jin, Zhong, Wang, Shen, Jia, Wang
  (HKUST-GZ / Ant). **BSA is the same paper**: arXiv 2404.16322 v1 was titled "Bridging Speed and
  Accuracy to Approximate K-Nearest Neighbor Search" (dblp lists both under that arXiv id).
- The **DCO benchmark** is Zheng et al., "Distance Comparison Operations Are Not Silver Bullets in Vector
  Similarity Search" (ICDE 2026, arXiv 2604.02801). A separate **DCO survey** is Wang et al., EDBT 2026.
- **DARTH** appeared in PACMMOD 3(4), Sept 2025, i.e. SIGMOD **2026** (its repo says so), not SIGMOD 2025.
- **Panorama**: the current arXiv version uses closed-form **PCA plus a "Robin Hood" spectrum-shaping
  rotation**; the v1 preprint used a learned Cayley-parameterised orthogonal transform trained with an
  energy-compaction loss. The repo's bibtex says PVLDB 2026 (volume field looks wrong) **[venue unverified]**.
- **Tao** is "Tao: A Learning Framework for Adaptive Nearest Neighbor Search using Static Features Only"
  (arXiv 2110.00696), unrelated to SPANN.

---

## 1. Pruning / early-abandoning of distance computations

### 1.1 Three families

| Family | Test | Exact? | Representative |
|---|---|---|---|
| Deterministic lower bound | prune if `LB(q,x) > τ` where `LB ≤ dist` always | yes | partial distance, PDX-BOND, Panorama ε=1, FEXIPRO, LEMP, Tribase, VA-file, ball/cone trees |
| Probabilistic test | prune if estimate exceeds `τ` by a margin sized for failure prob δ | w.p. 1−δ | ADSampling, DADE, DDC-res, BanditMIPS, PEOs, RaBitQ/PQR |
| Learned/heuristic | classifier or regression says "far" | no | DDC-pca/opq, FINGER |

Orthogonal to all three is **layout** (PDX): whether the test can be evaluated without wrecking SIMD.

### 1.2 Summary table

| Method | Mechanism (actual test) | Reported speedup (dataset, dim) | Exact? | Links |
|---|---|---|---|---|
| Partial distance / early abandon | accumulate `Σ_{i≤d}(q_i−x_i)²`; stop when `> τ²` | commonly loses to SIMD full scan on horizontal layout (PDX §3; DCO benchmark "PDScanning") | yes | classic; see PDX |
| ADSampling (SIGMOD 2023) | random orthogonal rotation; `dis' = sqrt(D/d)·‖(P(x−q))[1..d]‖`; reject `H0: dis ≤ τ` if `dis' > (1+ε0/√d)·τ`, else add Δd dims | up to 2.65x on HNSW, 5.58x on IVF; saves up to 75.3% / 89.2% of evaluated dims on GIST/960; linear scan needs avg 55 of 960 dims for >99.9% recall | prob.: fail ≤ `exp(−c0·ε0² + log D)` per DCO, `c0` unspecified | [arXiv](https://arxiv.org/abs/2303.09855), [code](https://github.com/gaoj0017/ADSampling/) |
| DADE (PVLDB 18, 2025) | PCA rotation; unbiased estimator `dis'² = (Σ_{k≤D}λ_k / Σ_{k≤d}λ_k)·‖W_dᵀ(x−q)‖²`; reject if `dis' > (1+ε_d)·τ`, `ε_d` calibrated empirically so `P(dis'/dis−1 > ε_d) = P_s` | up to 1.8x over full scan on HNSW with SIMD (DCO benchmark) | prob. w.r.t. *data distribution*: fail ≤ `⌊(D−1)/Δd⌋·P_s` | [arXiv](https://arxiv.org/abs/2411.17229), [PVLDB](https://www.vldb.org/pvldb/vol18/p812-zheng.pdf), [code](https://github.com/Ur-Eine/DADE) |
| DDC-res (= BSA; ICDE 2025) | PCA rotation; `dis² = C1 − C2 − C3`, `C1=‖x‖²+‖q‖²`, `C2=2⟨x_d,q_d⟩`; model residual term as `N(0,σ²)`, `σ = sqrt(4·Σ_{i>d} q_i²·σ_i²)`; prune if `C1 − C2 − m·σ > τ` | 1.6–2.1x over ADSampling (v1 abstract); 2x over HNSW, 1.45x over ADSampling on TINY80M | prob. (Gaussian quantile `m`) | [arXiv](https://arxiv.org/abs/2404.16322), [code](https://github.com/mingyu-hkustgz/Res-Infer) |
| DDC-pca / DDC-opq | logistic-regression classifier on (approx dist, τ [, residual norm]) decides prune | up to 2.1x (pca) / 1.6x (opq) on HNSW+SIMD (DCO benchmark) | no; degrades on OOD queries | same |
| FINGER (WWW 2023) | per-edge: decompose `q`, neighbour `d` into projection on centre `c` plus residual; estimate `cos(q_res, d_res)` with SVD-learned low-rank sign projections plus mean/variance matching | 20–60% faster than HNSW (FashionMNIST/784, GIST/960, 96–128-d sets) | no | [arXiv](https://arxiv.org/abs/2206.11408) |
| PDX + PDXearch (SIGMOD 2025) | columnar blocks; dimension-at-a-time over many vectors; WARMUP then PRUNE once ~75% of block is pruned | linear scan kernel avg 40% faster than SIMD horizontal; PDX-ADSampling 2–7x over SIMD scans; 4.3x (OpenAI/1536), 3.1x (arXiv/768) over FAISS IVF_FLAT; blog: 7.2x at 0.99 recall on OpenAI/1536 | layout only; inherits pruner | [arXiv](https://arxiv.org/html/2503.04422), [CWI PDF](https://ir.cwi.nl/pub/35044/35044.pdf), [code](https://github.com/cwida/PDX/), [blog](https://www.lkuffo.com/vertical-vector-similarity-search-pdx/) |
| PDX-BOND | partial L2 on raw vectors, dimensions visited in order of `|q_i − mean_i|` (zones for sequential access) | exact search avg 2.5x over FAISS, 3.7x over USearch, 4.0x over Milvus; up to 7.6x on MSong/420; weakest on OpenAI/1536 and arXiv/768 | **yes** | same |
| Panorama (2025–26) | orthogonal `T` (PCA + shaping); `LB^ℓ = ‖q‖² + ‖x‖² − 2(p^{(0,ℓ)} + sqrt(R_q^{(ℓ,D)}·R_x^{(ℓ,D)}))`; prune if `LB^ℓ > τ²`; relaxed `A^ℓ − 2ε·C^ℓ` | exhaustive IVFFlat, ε=1: 3.2x Deep/96, 5.7x SIFT/128, 18.7x GIST/960, 17.2x Large/3072 over Faiss; up to 28.9x end-to-end | **yes at ε=1** (over scanned candidates) | [arXiv](https://arxiv.org/abs/2510.00566), [code](https://github.com/fasttrack-nn/panorama), [Faiss commit](https://github.com/facebookresearch/faiss/commit/f983e3ab69c46ecb7728395613ace22729bbd4a8) |
| Tribase (SIGMOD 2025) | triangle inequality inside IVF lists: centre-distance, sub-NN distance, sub-NN angle | up to 10x over Faiss IVF; pruning ratio up to 99.4%; avg 3.11x at recall-preserving setting; memory ≤1.76x avg | **yes** ("lossless" vs IVFFlat at same nprobe) | [PDF](https://madsys.cs.tsinghua.edu.cn/publication/tribase-a-vector-data-query-engine-for-reliable-and-lossless-pruning-compression-using-triangle-inequalities/SIGMOD25-xu.pdf), [code](https://github.com/xuqianmamba/Tribase) |
| BanditMIPS (ICML 2024) | best-arm identification over coordinates; eliminate atom `i` when `μ̂_i + C < max μ̂ − C`, `C = σ·sqrt(2·log(4n·d_used²/δ)/(d_used+1))` | 20x over next best on MovieLens (n=4,000, d=6,000), same answer | w.p. 1−δ | [arXiv](https://arxiv.org/html/2212.07551), [PMLR](https://proceedings.mlr.press/v235/tiwari24a.html), [code](https://github.com/ThrunGroup/BanditMIPS) |
| LEMP (SIGMOD 2015, TODS 2016) | bucket by norm; local cosine threshold `θ_b(q)=θ/(‖q‖·l_b)`, skip bucket if `>1`; INCR: `q̄ᵀp̄ ≤ q̄_Fᵀp̄_F + sqrt(1−‖q̄_F‖²)·sqrt(1−‖p̄_F‖²)` | see MAXIMUS comparison below | **yes** | [PDF](https://dl.acm.org/doi/pdf/10.1145/2723372.2747647), [code](https://github.com/uma-pi1/LEMP) |
| FEXIPRO (SIGMOD 2017) | thin SVD so leading coords dominate; `q̄ᵀp̄ ≤ q̄_ℓᵀp̄_ℓ + ‖q̄_h‖·‖p̄_h‖`; scaled integer upper bound; positivity reduction | reported large gains over LEMP; not reproduced by MAXIMUS authors | **yes** | [PDF](https://lihui.info/doc/SIGMOD17.pdf), [code](https://github.com/stanford-futuredata/FEXIPRO-orig) |
| Ball / cone tree MIPS (KDD 2012) | `max_{p∈Ball(p0,R)} ⟨q,p⟩ ≤ ⟨q,p0⟩ + R·‖q‖`; cone–ball: `‖p0‖·cos({|φ|−ω}+) + R` | branch-and-bound, low/mid dimension | **yes** | [PDF](https://rithram.github.io/research/papers/2012/RG_KDD12.pdf) |
| VA-file (VLDB 1998) / VA+-file (CIKM 2000) | per-dim scalar-quantised cell gives lower and upper distance bounds; phase 1 scan codes, phase 2 visit by ascending LB until `LB > τ` | VA+file among best exact methods in the Hydra study | **yes** | [VA-file](https://www.vldb.org/conf/1998/p194.pdf), [VA+](https://dl.acm.org/doi/pdf/10.1145/354756.354820) |
| BOND (SIGMOD 2002) | vertically decomposed scan with bounds on unseen dimensions, dims ordered by query magnitude | superseded by PDX-BOND | **yes** | via PDX paper |

### 1.3 Notes per method

**ADSampling.** The guarantee is per comparison and one-sided: a far object is never wrongly *accepted*;
a near object is wrongly rejected with probability at most `exp(−c0·ε0² + log D)`. Expected sampled
dimensions for a negative object with gap `α = (dis−τ)/τ` are `O(min(D, α⁻²·log(D/δ)))` (Theorem 3.4).
The constant `c0` is not given a value, which PQR-Search later points out makes the bound unusable as a
stated contract. On a horizontal layout its branchy loop can lose to a straight SIMD scan (PDX §3).

**DADE vs DDC-res vs Panorama — same rotation, three different slack terms.** After a PCA rotation,
`‖q−x‖² = A_d − 2⟨q_tail, x_tail⟩` with `A_d` known from the prefix and stored norms. The three methods
differ only in how they bound the unknown tail inner product:

- Panorama / FEXIPRO / LEMP-INCR: worst case, `|⟨q_t,x_t⟩| ≤ ‖q_t‖·‖x_t‖` (needs per-vector tail norms). Deterministic.
- DDC-res: `m·σ` with `σ² = 4·Σ_{i>d} q_i²·σ_i²` (needs only per-dimension data variances). Probabilistic.
- DADE: multiplicative rescaling by the eigenvalue ratio plus an empirically calibrated `ε_d`. Probabilistic over the data distribution.

Cauchy–Schwarz is loose by roughly the square root of the effective tail dimension when tails are
uncorrelated **[derived]**, which is why Panorama exposes `ε < 1` and reports that the relaxed mode is
faster "at any recall target".

**DCO benchmark (ICDE 2026) — the sober view.** Eight DCO methods re-implemented in one framework:
- With SIMD enabled, the advantage over full scan shrinks from 2.0–4.4x to **1.2–3.8x on IVF** and from
  1.9–3.1x to **1.1–2.1x on HNSW**.
- In only 4 of 14 sub-figures do the hypothesis-testing and classifier methods consistently beat full scan.
- On low-dimensional data (Deep/96) and ultra-high-dimensional data (the `O(D²)` query rotation
  dominates) they are slower than full scan, by up to 8–42% and 77–79% respectively.
- **OOD queries (LAION, Text2Image): the dimension-pruning ratio of most methods drops by over 60%**, and
  no state-of-the-art method consistently beats full scan on multimodal datasets.
Source: [arXiv 2604.02801](https://arxiv.org/html/2604.02801). Default SIMD there is SSE, single thread.

**PDX.** The key engineering result: pruning decisions must be taken per block in a loop separate from
the distance loop, and break-off should start only once most of a block is pruned, because pruning
turns sequential access into gathers. "Once pruning starts, it prunes exponentially fast." A dual
(vertical prefix + horizontal remainder) layout is used in the repo. Exhaustive search with an IVF
ordering is reported "up to 13x" (blog) and "up to 30x" (README) faster — those figures use
ADSampling, so they are probabilistic, not exact.

**Panorama.** Details that matter for us:
- Soundness: any orthogonal `T` preserves the decomposition, so `ε = 1` never prunes a true top-k member
  *of the candidate set*. Exhaustive (`nprobe = nlist`) therefore yields exact kNN.
- PCA is optimal at every prefix simultaneously (Ky Fan / Schur–Horn): the most energy any orthogonal
  transform can put in the first `m` coordinates is `Σ_{j≤m} λ_j`.
- Cost model: tail energy `E(m) ≈ exp(−α·m/D)`; expected coordinate evaluations `≲ c·N·D/α`.
- Fraction of dimensions scanned at exhaustive IVF probe (their Table 3):

  | Dataset | α | 1/α | Panorama | PDX-BOND |
  |---|---|---|---|---|
  | Deep/96 | 3.6 | 28.1% | 25.6% | 39.0% |
  | SIFT/128 | 6.9 | 14.6% | 12.7% | 38.8% |
  | arXiv/768 | 8.3 | 12.1% | 7.5% | 46.5% |
  | GIST/960 | 26.6 | 3.8% | 4.1% | 45.5% |
  | Ada/1536 (ada-002) | 10.3 | 9.7% | 8.1% | 49.8% |
  | Large/3072 (3-large) | 12.2 | 8.2% | 6.1% | 36.2% |

  The table sits in the `ε = 1` exhaustive-search section; the caption does not restate ε **[ε for this table unverified]**.
- PCA concentration breaks PQ's equal-variance assumption; they fix it by capping per-level energy
  ("Robin Hood" rotation) and isotropising within levels. Relevant if we mix prefix bounds with PQ-style codes.
- Setup: single thread, Xeon Gold 5416S, AVX-512, k=10, PCA transform time included.
- Upstream Faiss classes: `IndexFlatL2Panorama`, `IndexIVFFlatPanorama`, `IndexRefinePanorama`, plus an
  HNSW variant; factory strings `IVF256,FlatPanorama8`, `HNSW32_FlatPanorama12`,
  `RefinePanorama(PQ25x12)`. L2 only; overhead
  `(n_levels+1)` floats per vector; recommended 8–32 levels at ≥1024 dims
  ([index factory wiki](https://github.com/facebookresearch/faiss/wiki/The-index-factory/)).

**Tribase.** Three independent modules: (1) centre-distance: with stored `d(x,c)` and computed `d(q,c)`,
prune if `|d(q,c) − d(x,c)| > τ`; (2) sub-NN distance: each vector stores its distance to a designated
nearby vector, giving a second triangle bound once that neighbour's distance is known; (3) sub-NN angle:
residuals relative to the centroid plus the cosine rule and the triangle inequality on angles.
Formulas (2)–(3) are paraphrased from the paper's prose **[exact form unverified]**. Its evaluation
table is dominated by ≤784-d classical sets (SIFT, Msong/420, Nuswide/500, Fashion/784, Deep1B, SpaceV1B);
I saw no 768–1536-d text-embedding result **[unverified on embeddings]**. Chiang (below) measures the
plain centroid ball bound as a weak block-skipper on SIFT1M: 40–52% of clusters survive.

**BanditMIPS.** Dimension-independence holds only when the per-coordinate gap `Δ` does not shrink with
`d`. The paper itself notes the worst case is `O(d)` per atom when atoms are symmetric around `q`. For
unit-norm embeddings the normalised mean `⟨q,x⟩/d` is at most `1/d`, so gaps scale like `1/d` and the
`1/Δ²` sample complexity exceeds `d` **[derived]** — not a fit for dense embeddings without a rotation,
at which point it becomes ADSampling.

**Exact MIPS from recommender systems.**
- LEMP and FEXIPRO are sequential-scan frameworks, not trees. FEXIPRO's combined test is
  `q̄ᵀp̄ ≤ Σ_{s≤w}(⌊q̂_s⌋·⌊p̂_s⌋ + |⌊q̂_s⌋| + |⌊p̂_s⌋| + 1) + ‖q̂_h‖·‖p̂_h‖` — an *integer* prefix bound plus
  a Cauchy–Schwarz tail, i.e. a deterministic bound from a quantized code. `w` is the smallest prefix whose
  singular values sum to `ρ = 0.7` of the total. This is the closest classical analogue of "compact code
  prefix + tail norm".
- **MAXIMUS / OPTIMUS** ([arXiv 1706.01449](https://arxiv.org/html/1706.01449v3), ICDE 2019): on 92
  model/top-K combinations, blocked matrix multiply (BLAS) was fastest in 53, MAXIMUS in 28, LEMP in 11.
  MAXIMUS is 2.7x faster than BMM on average, up to 43.4x, but BMM is up to 18.7x faster than MAXIMUS.
  FEXIPRO was >10x slower than MAXIMUS in their runs. Conclusion: an optimizer should choose between
  index and brute force per workload. Dimensions there are tens to low hundreds.

**Classic lineage.**
- **VA-file**: scan compact per-dimension cell codes, derive lower and upper bounds, then visit real
  vectors in ascending lower-bound order and stop when the next lower bound exceeds the k-th exact
  distance. **VA+-file** adds KLT (PCA) decorrelation, non-uniform bit allocation by component variance,
  and per-dimension Lloyd quantizers. This *is* "PCA + compact codes + deterministic bounds + exact kNN".
- **Seidl & Kriegel, "Optimal Multi-Step k-Nearest Neighbor Search" (SIGMOD 1998)**
  ([PDF](https://dl.acm.org/doi/pdf/10.1145/276305.276319)): with a lower-bounding filter distance,
  ranking candidates by filter distance and stopping when it exceeds the current k-th exact distance is
  correct and *r-optimal* — it refines exactly `{x : LB(q,x) ≤ d_k}`, and no correct algorithm using
  that filter refines fewer. This is the fundamental floor on full-vector fetches for any bound we design.
- **Lernaean Hydra** (PVLDB 2018, [PDF](https://vldb.org/pvldb/vol12/p112-echihabi.pdf)): ten exact
  methods compared; VA+file and DSTree are best overall, but on **Deep1B (96-d embeddings) the optimised
  serial scan (UCR Suite) wins on exact and hard queries "due to the very low pruning ratio"**. A direct
  warning that exact indexes can degenerate to scans on embedding data.
- Weber et al.'s claim that partitioning indexes fall behind a sequential scan beyond roughly ten
  dimensions is from memory **[unverified this session]**.
- Kashyap & Karras 2011 (vertically stored time series, cited by Panorama for the accretive bound) **[unverified this session]**.

---

## 2. Search with guarantees

### 2.1 Taxonomy

PQR-Search (Loh & Lee, [arXiv 2611.07579](https://arxiv.org/abs/2611.07579)) proposes levels that are
useful for positioning:

| Level | Meaning | Examples |
|---|---|---|
| L0 | empirical tuning, no guarantee for a new query | fixed `nprobe`/`ef_search`; LAET, DARTH, Quake APS |
| L1 | marginal: expected risk over query distribution *and* calibration draw | ConANN (CRC) |
| L2 | high-probability over the calibration set, still averaged over queries | Learn-then-Test style (CTR) |
| L3 | per query, probability over the algorithm's internal randomness | PQR-Search; PUFFINN; (k=1 only) SRS, Confirmation Sampling |
| L4 | deterministic | exhaustive scan; any sound filter-and-refine |

Our proposal targets **L4 at lower cost than exhaustive**, which is the cell PQR-Search explicitly leaves
to brute force.

### 2.2 Methods

| Method | What is controlled | Mechanism | Guarantee type | Reported result | Links |
|---|---|---|---|---|---|
| LAET (SIGMOD 2020) | amount of search per query | GBDT on query + intermediate results predicts needed work; multiplier hyper-parameter | none (L0) | up to 7.1x lower latency at equal accuracy | [ACM](https://dl.acm.org/doi/10.1145/3318464.3380600) |
| Tao (2021) | termination condition | regress query→LID→search budget from static features only | none | — | [arXiv](https://arxiv.org/abs/2110.00696) |
| SPANN pruning (NeurIPS 2021) | posting lists read | read list `j` iff `Dist(q,c_j) ≤ (1+ε)·Dist(q,c_1)` | none | later work (Helmsman, OSDI 2026) shows it over- and undershoots per query | [PDF](https://proceedings.neurips.cc/paper_files/paper/2021/file/299dc35e747eb77177d9cea10a802da2-Paper.pdf) |
| Auncel (NSDI 2023) | error `1 − j*/k` | upper-bounds a "scaling factor" from sphere/bisector-cap geometry assuming locally uniform density | heuristic bound (assumption-based) | up to 10x lower latency at ≤10% error; Quake finds it overshoots recall by up to 8.1 pp | [PDF](https://www.usenix.org/system/files/nsdi23-zhang-zili.pdf), [code](https://github.com/pkusys/Auncel) |
| Quake APS (OSDI 2025) | recall target per query | `p_i = Vol(B(q,ρ)∩P_i)/Vol(B(q,ρ))`, partition approximated by a half-space so the cap volume is a regularised incomplete beta; scan until `Σp_i ≥ target` | none (uniform-density model) | SIFT1M target 90% → 91.2% recall at 0.48 ms; within 30% of oracle latency; no offline tuning | [PDF](https://www.usenix.org/system/files/osdi25-mohoney.pdf) |
| DARTH (SIGMOD 2026) | declared recall target | GBDT recall predictor on search-progress and distance-distribution features, invoked at adaptive intervals | none (assumes target attainable) | up to 14.6x (avg 6.8x) on HNSW, up to 41.8x (avg 13.6x) on IVF vs no early termination | [arXiv](https://arxiv.org/abs/2505.19001), [code](https://github.com/MChatzakis/DARTH) |
| DARTH+ (preprint 2026) | recall target with probability | adds a quantile-regression model giving a lower recall quantile; stops when the quantile exceeds target | empirical quantile; deviates 0.2% from set value on average | up to 15x / 50x | [HAL](https://hal.science/hal-05566027) |
| ConANN (PVLDB 19, 2025) | expected FNR ≤ α | Conformal Risk Control; non-conformity = k-th distance after each probe with RAPS-style regularisation; threshold calibrated offline with exact ground truth | **L1, distribution-free** | FNR within 0.03 pp of target; up to 62.8% fewer probes; <1.97 ms overhead | [PDF](https://www.vldb.org/pvldb/vol19/p29-horchidan.pdf), [code](https://github.com/soniahorchidan/conann) |
| CTR (2026) | `Pr[Recall ≥ τ]` over the workload | calibrated acceptance rule on HNSW trace; rejected queries get a stretch-bounded recovery search; exact scan if recovery cannot be certified; Learn-then-Test | L2 population guarantee | up to 100M vectors | [arXiv](https://arxiv.org/html/2607.02338) |
| PEOs (ICML 2024) | which graph neighbours get an exact distance | `(δ, 1−ε)`-routing: any neighbour with `dist < δ` passes the test w.p. ≥ 1−ε | probabilistic per test (asymptotic in `m`) | — | [arXiv](https://arxiv.org/html/2402.11354) |
| δ-EMG (2025) | approximation ratio | graph with a monotonic path into the `δ`-neighbourhood of any query; top-1 result satisfies `d(q,r) ≤ d(q,v₁)/δ` | deterministic ratio for the ideal graph; k-NN bound conditional on finding a local optimum; practical δ-EMQG relaxes it | α>2 finds a local optimum >95% of the time | [arXiv](https://arxiv.org/html/2511.16921) |
| Certified Cosine (2019) | exactness of 1-NN | exact kNN graph; shrink the "unchecked region" until empty, yielding a certificate; otherwise fall back | **deterministic certificate when it succeeds** | comparable to ANN speed when certificates form | [arXiv](https://arxiv.org/abs/1910.02478) |
| SOLO (Oct 2026) | expected recall, predicted | IVF over a random sample; recall equals a set-intersection "coverage" computable from stored integers plus one brute-force pass on sample queries | identity for *expected* recall on the sampled workload; explicitly not per-query | matches served recall to 1e-4, incl. MS MARCO 768-d at 1e8 with OOD queries | [arXiv](https://arxiv.org/abs/2610.02387) |
| **PQR-Search (Nov 2026)** | `Pr[Recall(q) < τ] ≤ δ` per query, and `E[Recall(q)] ≥ τ` | random rotation + 1-bit codes of IVF residuals; tests **every** vector (unvisited partitions too) against a shrinking radius using exact Beta quantiles of the code error; re-ranks survivors | **L3**, valid for OOD queries, under updates and filters | 22.9x (single) / 26.4x (batch) over FAISS exhaustive; 2.5x the latency of HNSW tuned to avg 0.99; 18.3x faster than PDX-BOND; 27–76x faster than PUFFINN | [arXiv](https://arxiv.org/abs/2611.07579), [code](https://github.com/suanlab/pqr-search) |

CTR is the method PQR-Search cites as "[r11]"; I matched it by name and description **[match unverified]**.

### 2.3 What the evidence says about each approach

**Conformal prediction.** ConANN is the cleanest result but its own limitations section is decisive for us:
- The guarantee is marginal. "Achieving conditional coverage (i.e., for each query) without assumptions on
  the data distribution, or with finite calibration data, is provably impossible."
- It assumes exchangeability of calibration and test queries. Under a simulated power-law skew, a 10%
  target FNR became an observed 22%.
- Calibrating at one `k` and querying at another voids the guarantee.
- It needs exact ground truth for the calibration set and re-calibration after index changes.

**Average recall hides per-query failure.** PQR-Search's measurements (their Fig. 1):
- Indexes tuned to average recall 0.99 left 5.0–19.2% of in-distribution queries below 0.99 at k=100.
- With data vectors used for tuning and real queries served (text→image, real questions), 51.4–99.6% of
  queries fell below 0.99; IVF-Flat on LAION dropped to average recall 0.37 at k=10.
- After five rounds of 10% insert/delete on a tuned index, the below-0.99 fraction rose from 13.5% to 22.3%
  (IVF-Flat) and from 7.9% to 17.5% even for Quake.
- A top-5-tag aggregate over results differed from the exact answer for up to 27% of queries.

**Lower bounds on the price of a per-query guarantee** (PQR-Search, Theorems 7–9, stated in the abstract
of the extended version; I did not read the proofs **[details unverified]**): in a probe model a
probabilistic per-query guarantee must probe at least a `1 − δ^{1/(m+1)}` fraction of hidden cells in
expectation, and **a deterministic rule must probe all but `m` of them** (`m` = allowed misses). Under
randomized SETH no polynomial-preprocessing structure gives such guarantees in `n^{1−ε}` query time on
worst-case inputs with `D = ω(log n)`. Practical reading: a deterministic certificate requires *some*
evidence about every unvisited vector or cell; graph traversal cannot supply it ("re-ranking an HNSW
result removes false neighbours but cannot reveal missed ones").

**Recommended stack for our index.**
1. *Exact mode (L4)*: sound lower bounds over all vectors, refine in ascending-bound order. Certificate is trivial.
2. *Approximate mode with a deterministic certificate*: after stopping, let `L` be the minimum lower
   bound over everything not refined. Every returned result with exact distance `≤ L` is provably a true
   neighbour, so `recall ≥ j/k` where `j` counts them. This is free once bounds exist, and is the
   Seidl–Kriegel / incremental-ranking argument run in reverse.
3. *Honest caveat*: if unvisited clusters are bounded only by `d(q,c) − r_c`, `L` will usually be below
   the nearest result on embedding data and `j` will often be 0 (Chiang: 40–52% of clusters survive the
   ball bound even on SIFT; Hydra: Deep1B pruning is poor). A useful certificate needs per-vector code
   bounds over the whole corpus, at which point exact mode costs little more.
4. *Optional L3 fallback*: PQR-style random rotation with exact quantiles for a `(τ, δ)` contract when
   the deterministic bounds are too loose (OOD queries, flat spectra).
5. *Do not rely on* conformal calibration as the headline guarantee inside a database with updates.

---

## 3. Fastest known exact kNN on embedding-like data (768–1536 d)

All figures are in-RAM, single query stream unless noted; all are still linear in `N`.

| Approach | Exactness | Result on high-d embeddings | Baseline | Source |
|---|---|---|---|---|
| PDX linear scan (columnar kernel) | exact | avg 40% faster; 34% on OpenAI/1536 (Graviton4) | FAISS / SimSIMD kernels | PDX paper, blog |
| PDX-BOND, raw vectors | exact | avg 2.5x; scans 46.5% (arXiv/768) and 49.8% (Ada/1536) of coordinates | FAISS flat | PDX; Panorama Table 3 |
| Panorama ε=1, IVFFlat, `nprobe=nlist` | exact | scans 7.5% / 8.1% / 6.1% of coordinates on arXiv/768, Ada/1536, Large/3072; 17.2x on Large/3072, 18.7x on GIST/960; 7.6x faster than PDX-BOND on Ada | Faiss IVFFlat exhaustive, 1 thread, AVX-512 | Panorama §7.2 |
| PCA cascade + k-means ball bound (Chiang 2026) | exact, verified per query | DBpedia-OpenAI 1M×1536: 18.5x fewer coordinate terms, 8.2x wall-clock for 1-NN | NumPy brute force (weak) | [Zenodo](https://zenodo.org/records/22682254), [code](https://github.com/taiwuchiang-gmail/hierarchical-pca-search) |
| ADSampling linear scan | prob. | avg 55 of 960 dims (5.7%) on GIST for >99.9% recall | — | ADSampling §3 |
| RaBitQ full scan with exact quantiles | prob. `(τ,δ)` | 12.1–20.5x (geo-mean per metric) | FAISS exhaustive | PQR-Search |
| PQR-Search | prob. `(τ,δ)` | 22.9x single / 26.4x batch geo-mean over 52 settings; 40.4–62.6x at 768–1024 d with fixed first-stage code length | FAISS exhaustive | PQR-Search |

Which `τ` the 22.9x corresponds to (whether `τ = 1`) is not stated in the part I read **[unverified]**.

Caveats on the Chiang preprint: self-archived, single author, not peer reviewed; baselines are NumPy
brute force — on SIFT1M its cascade (61 ms/query) is *slower* than single-thread FAISS flat (29.3 ms) and
far slower than FAISS batch-100 (5.9 ms). The abstract (v2: 3.9–20.8x less work, wall-clock 2.6x at 128 d
to 6.2x at 960 d, "loses in RAM at k=100") and the repo README (5.4–26.9x, 7.9–8.2x at 960–1536 d,
"still wins at k=100, 1.2–5.9x") disagree; the README appears newer **[which is current unverified]**.
Useful findings regardless:
- Fixed prefix widths (8,16,32,64) leave 68% of candidates alive on 1536-d ada-002; widths must be placed
  at cumulative-variance targets (they use 30/50/70/85%).
- "Maximum of valid lower bounds is a valid lower bound" — bound families compose.
- Out of core, the fetch set concentrates in 27 of 1024 clusters on the OpenAI data; exact queries with
  `O_DIRECT` reads were 7–17x faster than a full disk scan with 40–730x fewer bytes read.
- Gains shrink as `k` grows because the pruning radius grows.
- A subtle exactness bug: the k-th order statistic must be taken over *distinct* evaluated points.

**Honest ceiling.**
- Deterministic exact kNN on text embeddings: about **an order of magnitude** fewer coordinate
  evaluations than a scan (6–8% touched), translating to roughly 10–17x against a single-thread SIMD
  scan when the layout is right. Raw-vector pruning without a transform is ~2x.
- The gap narrows against batched BLAS or GPU brute force (MAXIMUS: BMM fastest in 53 of 92 cases;
  Chiang: FAISS batch-100 was 28x a NumPy scan).
- It depends on the spectrum (`cost ∝ 1/α`), on `k`, and on the query: for OOD queries bounds stay
  *valid* but pruning power collapses (DCO benchmark: >60% drop in pruning ratio).
- Against tuned HNSW it still loses on latency: PQR-Search, with far cheaper 1-bit tests, is 2.5x slower
  than HNSW tuned to average recall 0.99. A deterministic method will be slower than that.
- No method changes the asymptotics: every exact or guaranteed method above touches a summary of every vector.

---

## 4. Recall estimation without ground truth, and what production systems do

| System | Mechanism | Source |
|---|---|---|
| turbopuffer | samples **1% of live queries**, runs ANN and exhaustive, monitors recall@10 against thresholds; `POST /v1/namespaces/:ns/_debug/recall` picks `num` stored vectors and compares ANN vs exhaustive | [blog](https://turbopuffer.com/blog/continuous-recall), [docs](https://turbopuffer.com/docs/recall) |
| Qdrant | `search_params.exact = true` forces exact scan; Web UI "ANN Recall" tab; advice to run in CI on 20–50 queries | [docs](https://qdrant.tech/documentation/tutorials-search-engineering/ann-recall/) |
| pgvector | README: compare against exact by `SET LOCAL enable_indexscan = off` in a transaction | [README](https://github.com/pgvector/pgvector/) |
| AlloyDB | `evaluate_query_recall(query, config_json, index_methods)` returns recall plus ANN and ground-truth execution times | [docs](https://docs.cloud.google.com/alloydb/omni/kubernetes/current/docs/ai/measure-vector-query-recall) |
| VectorChord | `vchordrq_evaluate_query_recall(query, exact_search => true)`; default "ground truth" is another index scan with larger probes/epsilon | [docs](https://docs.vectorchord.ai/vectorchord/usage/measure-recall.html) |
| Oracle AI Vector Search | `TARGET ACCURACY` clause and an index accuracy report (as cited by PQR-Search) | **[unverified here]** |
| Pinecone, Weaviate, Elasticsearch | no built-in per-query recall signal that I confirmed; practice is offline brute-force comparison | **[unverified]** |

Common theme: **every production approach is "re-run the query exactly on a sample"**. None estimates
recall from the index alone, and none attaches a per-query bound to a result.

Pitfalls documented by the vendors themselves:
- Recall of 1.0 can mean the planner silently used an exact scan (Qdrant docs; AlloyDB prints a NOTICE).
- Queries drawn from stored rows overstate recall (a pgvector tutorial measured 0.94 vs 0.57 held-out at low `ef_search`).
- Ties at rank k: count a result correct if its distance is ≤ the exact k-th distance (PQR-Search follows SPANN in this).
- Filtered queries need their own ground truth; recall varies sharply by filter value.

Estimators that need no ground truth at query time:
- Quake APS geometric model (uniform density inside the query ball; no guarantee).
- Learned predictors (DARTH/DARTH+, LAET) — need training queries with ground truth.
- SOLO coverage identity — needs one brute-force pass on sample queries, then predicts every configuration.
- **Bound-based certificate (ours)**: `recall ≥ j/k` deterministically, no ground truth, no calibration.

---

## 5. What real embedding datasets look like

### 5.1 PCA energy spectrum

Measured or model-derived fractions of variance in the leading principal components:

| Dataset / model | Dim | Top-64 | Top-128 | Top-256 | Top-512 | Basis |
|---|---|---|---|---|---|---|
| OpenAI ada-002 | 1536 | ~35% | ~58% | ~82% | ~97% | **[derived]** from Panorama's fitted `E(m)=exp(−10.3·m/D)` |
| OpenAI text-embedding-3-large | 3072 | ~22% | ~40% | ~64% | ~87% | **[derived]**, α = 12.2 |
| arXiv text embeddings | 768 | ~50% | ~75% | ~94% | — | **[derived]**, α = 8.3 |
| GIST | 960 | — | — | — | — | measured: 48% in top 8, 67% in top 32, 95% needs 303 dims (Chiang; DDC) |
| SIFT | 128 | — | — | — | — | measured: 58.5% in top 8, 82% in top 32 (Chiang; DDC) |
| GloVe / Word2Vec | 200–300 | — | — | — | — | measured: top-32 holds only 18% / 36% (DDC) |

Reliability of the derived rows: Panorama reports mean absolute fit error below 0.04, but the exponential
model overstates tail collapse — for GIST it predicts ~59% in the top 32 and >99.9% in the top 303, versus
the measured 67% and 95%. Treat the top-512 column as optimistic. Two tutorial snippets claim 256
components retain ~91% and 512 retain ~98.7% of ada-002/OpenAI variance; neither cites data
**[unverified, likely illustrative]**. The Faiss Panorama commit message says its transforms "concentrate
over 90% of signal energy into the first half of dimensions".

**Cohere embed v3: I found no published PCA spectrum [not found].** Measure it ourselves.

Retrieval-quality proxy (not variance) — PCA-reduced embeddings, share of full-dimension nDCG@10
retained, mean over eight BEIR sets ([Castillo, Aug 2026](https://dylancastillo.co/posts/matryoshka-vs-pca), a blog):

| Dims | ada-002 PCA | 3-small PCA | 3-small MRL truncation |
|---|---|---|---|
| 512 | 99% | 97% | 98% |
| 256 | 96% | 95% | 94% |
| 128 | 89% | 90% | 86% |
| 64 | 78% | 82% | 71% |
| 32 | 59% | 65% | 46% |

Implication: Matryoshka training does not make the *prefix in native coordinates* the best low-rank
basis; PCA still wins below 256 dims. Prefix bounds should be computed in the PCA basis even for MRL models.

Design consequence **[derived]**: for unit vectors the Cauchy–Schwarz slack on squared distance is about
`2·sqrt(E_q(m)·E_x(m))`, so a candidate is pruned once the tail energy fraction falls below roughly half
the gap `dist² − d_k²`. With gaps of a few tenths, that needs `E(m)` around 0.1–0.2, i.e. ~15% of ada-002
dimensions for a typical far candidate — consistent with Panorama's measured 8% average under IVF ordering.

### 5.2 Local intrinsic dimensionality

| Dataset | Dim | LID | Source |
|---|---|---|---|
| SIFT | 128 | 19.2 / 19.1 | [Maghrebi et al. 2026](https://arxiv.org/abs/2609.02143) at 1M; [Lu et al. 2026](https://doi.org/10.1145/3802011) sift10M |
| DEEP | 96 | 20.7 | Maghrebi et al. |
| SpaceV | 100 | 29.2 | Maghrebi et al. |
| Wiki (MPNet) | 768 | 30.1 | Maghrebi et al. |
| GloVe | 100 | 32.4 | Maghrebi et al. |
| OpenAI ada-002 (openai5M) | 1536 | 33.3 | Lu et al. |
| Cohere (cohere10M) | 768 | 38.6 | Lu et al. |
| GIST | 960 | 42.5 | Maghrebi et al. |
| OpenAI ada-002 (OpenAI-ArXiv, 1M) | 1536 | 46.5 | Maghrebi et al. |
| Text2Image (OOD queries) | 200 | 52.5 | Lu et al. |
| Uniform on S⁶³ | 64 | 40.2 | Maghrebi et al. |

All use the Levina–Bickel MLE on kNN distances. LID grows roughly with `log N`, so compare only at
matched scale; the two ada-002 figures differ in corpus, size and probably `k`. Takeaway: modern text
embeddings sit at LID ~30–50 — about as hard as GIST and harder than SIFT/DEEP, despite 768–1536 ambient
dimensions. TwoNN studies of prompt-based embedding models likewise find intrinsic dimension far below
ambient ([Tsukagoshi & Sasano, ACL Findings 2025](https://doi.org/10.18653/v1/2025.findings-acl.1330)),
and retrieval-oriented embeddings are *more* isotropic than classification-oriented ones — bad news for
spectral pruning on retrieval workloads specifically.

### 5.3 Relative contrast

VIBE ([arXiv 2505.17810](https://arxiv.org/html/2505.17810v2)) uses `RC_k = mean distance / k-th NN
distance` as its difficulty measure and reports that image-embedding sets span a wider RC range than
text-embedding sets. It gives distributions as a figure; **I found no numeric RC table for ada-002,
text-embedding-3 or Cohere v3 [not found]**. Measure on our corpora.

### 5.4 Hubness

"Through the Lens of Hubness" ([PACMMOD 2026](https://dl.acm.org/doi/pdf/10.1145/3802120)) measures
k-occurrence (kNN-graph in-degree) skewness: roughly symmetric on SIFT, strongly right-skewed on GIST
(2.15 after trimming the 3% extremes) and LAION. HNSW/NSG-style pruning reduces GIST skew to 0.98 / 0.81.
**No numbers for OpenAI/Cohere text embeddings found [not found].**

### 5.5 Query-vs-corpus shift (OOD)

- RoarGraph ([PVLDB 17](https://www.vldb.org/pvldb/vol17/p2735-chen.pdf)), on Text-to-Image, LAION, WebVid:
  cross-modal queries are 10–100x farther from the base distribution in Mahalanobis distance;
  Wasserstein distance to the corpus is 1.67x, 1.89x, 2.89x that between two corpus samples; OOD queries
  are 2.1x, 5.3x, 11.3x farther from their nearest neighbour (median) than in-distribution queries; and
  the 100 nearest neighbours of an OOD query are 1.29x, 1.45x, 2.11x more spread out.
- OOD-DiskANN ([arXiv 2211.12850](https://arxiv.org/html/2211.12850v2)): at fixed recall, latency is an
  order of magnitude or more worse for OOD queries.
- VIBE treats *text* retrieval with asymmetric query prompts (HotpotQA with a query-only instruction) as
  OOD; general-purpose indexes degrade markedly there too. So ordinary RAG workloads are mildly OOD.
- PQR-Search and the DCO benchmark numbers in sections 1.3 and 2.3 quantify the impact on recall and pruning.

Why it matters for bounds: OOD queries have larger nearest-neighbour distances (looser `d_k`), smaller
relative gaps, and their energy need not follow the corpus PCA spectrum (large `‖q_tail‖`). Deterministic
bounds remain correct; they just stop pruning. Our cost model must take the *query's* tail energy as an input.

---

## 6. Design implications for the proposed index

1. **Use the PCA basis and store cumulative tail norms per level** (Panorama: `n_levels+1` floats per
   vector; 8–32 levels at ≥1024 d). Place level boundaries at cumulative-variance targets, not fixed widths.
2. **Batch the prune test** per block, separate from the distance loop; start skipping only when most of
   a block is dead (PDX). In Postgres this maps naturally onto page-sized columnar blocks.
3. **Compose bounds with `max`**: PCA-prefix/tail bound, centroid triangle bound, and any quantized-code
   bound. Expect the cluster ball bound to contribute little on embeddings; its value is ordering and I/O locality.
4. **Cluster-ordered scan is what makes the threshold tight early** (Panorama exhaustive IVF; PDX START
   phase). Order matters more than the bound family.
5. **Quantized prefix codes need explicit rounding slack.** FEXIPRO's integer bound adds
   `|⌊q⌋|+|⌊p⌋|+1` per coordinate; VA-file uses cell edges. Budget this, and floating-point error, into the
   bound — PQR-Search devotes an appendix to floating-point soundness.
6. **Expose an `ε` knob** like Panorama's (`A − 2ε·C`) so one code path serves exact (`ε=1`) and approximate modes.
7. **Cost-based fallback**: when the per-query estimate says pruning will not pay (flat spectrum, OOD
   query, large `k`), plan a plain scan (MAXIMUS/OPTIMUS lesson; Chiang's "POOR" verdict).
8. **Report the certificate as data**: number of provably-correct results `j`, the minimum unrefined
   lower bound, and whether the scan was complete.

---

## 7. Novelty check

**Question:** does any vector database or Postgres extension offer certified/exact *indexed* kNN, or
certified recall?

**What I found.**

| System / paper | Exact indexed kNN? | Per-query certificate or bound? |
|---|---|---|
| pgvector | no — "by default performs exact nearest neighbor search" = sequential scan; indexes are approximate | no |
| VectorChord | no — `vchordrq.epsilon` tunes how conservative RaBitQ lower bounds are for rerank selection; probabilistic, within probed lists only | no; recall measured by re-running |
| AlloyDB ScaNN, pgvectorscale | no | no; AlloyDB has a recall-evaluation function |
| Qdrant, turbopuffer | no — exact = brute force | no; sampling-based measurement |
| Faiss | **yes in effect**: `IndexFlatL2Panorama`, or `IndexIVFFlatPanorama` with `nprobe = nlist`, ε=1. Yet the wiki still says "the only index that can guarantee exact results is IndexFlatL2 or IndexFlatIP" | no certificate output |
| PDX (CWI library) | yes — PDX-BOND | no |
| Tribase (research engine) | lossless relative to IVFFlat | no |
| Chiang 2026 preprint | yes — PCA cascade + ball bound, in RAM and out of core | exactness verified in tests, no runtime certificate API |
| PQR-Search (research, Nov 2026) | probabilistic exact at `τ=1` | **yes, probabilistic `(τ,δ)` per query, stated before execution** |
| Certified Cosine (2019) | exact 1-NN when certificate forms | **yes, deterministic, 1-NN, cosine, kNN-graph** |
| SOLO (2026) | no | "certified recall" = predicted *expected* recall, not per query |
| ConANN / CTR | no | distribution-level only |

I did not exhaustively check Milvus, Weaviate, Pinecone, Elasticsearch, Vespa, Oracle or SQL Server
documentation **[coverage gap]**; PQR-Search's survey of DBMS vector operators states that they "only
let users specify a target accuracy or search parameters and give no guarantee on the result of an
individual query".

**Closest prior art, ranked.**
1. **Panorama** — same bound, same PCA basis, same level-wise progressive scan, IVF-ordered, exact at
   `ε=1`, shipped in Faiss. Differences from our plan: full-precision level storage rather than compact
   codes; no certificate; not a database access method; L2 only.
2. **PQR-Search** — same *contract ambition* (per-query guarantee as a DB operator, updates, filters,
   floating-point soundness), using compact 1-bit codes over every vector. Difference: probabilistic,
   depends on a secret random rotation; cannot use PCA because the guarantee needs a data-independent rotation.
3. **Chiang 2026** — same composition (PCA prefix + k-means triangle bound), exact, with an out-of-core
   two-tier layout and a self-configuring diagnostic. Unreviewed, Python/NumPy.
4. **FEXIPRO / LEMP** — SVD + integer (quantized) prefix bound + Cauchy–Schwarz tail, exact, for MIPS at recsys dimensions.
5. **VA+-file** with **Seidl–Kriegel** — KLT + scalar-quantized codes with deterministic bounds, exact, optimal refinement order.
6. **Tribase**, **PDX-BOND**, **Certified Cosine** — respectively triangle-inequality IVF pruning, raw-vector exact pruning, and the only deterministic certificate I found.

**Verdict.**
- *Not novel*: exact kNN via PCA-prefix + tail-norm lower bounds with cluster-ordered threshold
  tightening. Claiming this as an algorithmic contribution would be wrong.
- *Apparently open* (I found no instance):
  - an index access method in Postgres, or any production vector database, that returns provably exact
    top-k faster than a scan;
  - **deterministic** lower bounds from **quantized compact codes** at 768–3072 d (modern work uses
    either full-precision prefixes or probabilistic code bounds; the deterministic-code line stops at
    VA+-file/FEXIPRO-era dimensions);
  - a **per-query deterministic certificate in approximate mode** ("first `j` results are provably the
    true nearest", `recall ≥ j/k`) exposed to the caller;
  - handling of MVCC visibility, updates and filters under a deterministic guarantee (PQR-Search does
    updates and filters, probabilistically).
- *Risk*: the area is moving fast — Panorama (Oct 2025 → Faiss), Chiang (Sept 2026), SOLO (Oct 2026),
  PQR-Search (Nov 2026, under review at ICDE 2027). Position the work as a system/contract contribution
  and benchmark directly against Panorama ε=1 and PQR-Search.

---

## 8. Open items to verify or measure ourselves

- PCA spectra, LID, relative contrast and hubness for Cohere embed v3 and text-embedding-3 on our corpora.
- Panorama Table 3's ε setting, and its exact wall-clock speedups on Ada/1536 and arXiv/768 (only Large/3072 and GIST were quoted in the text I read).
- PQR-Search's speedups at `τ = 1` specifically, and the exact statement of its probe-model lower bounds.
- Tribase's angle-bound formulas and any result on ≥768-d text embeddings.
- Which of the Chiang preprint's two sets of numbers is current.
- Oracle `TARGET ACCURACY` semantics; Milvus/Weaviate/Pinecone/Elastic/Vespa exact-mode and recall tooling.
- Weber et al. (VA-file) dimensionality claim; Kashyap & Karras 2011; Hjaltason & Samet incremental NN (cited from memory only).
- How much pruning survives genuinely OOD queries (asymmetric-prompt text retrieval) for a deterministic PCA bound — no paper reports this for exact methods.
