# 02 — Vector quantization and compressed distance estimation (state of play, 2026-11-27)

Scope: quantizers and compressed-domain distance estimators for ANN over modern text
embeddings (768–3072 d; cosine / IP / L2), plus a prior-art check for a
"PCA + reverse-water-filling + embedded bit-plane stream + deterministic bounds" scheme.

Method: web search + reading of primary sources (arXiv, proceedings, official repos/docs).
Conventions used below:

- **[V]** = I read the primary source (abstract and/or the relevant section) in this session.
- **[U]** = unverified: from memory, or from a secondary source, or only a title/abstract
  snippet was seen. Treat as a lead, not a fact.
- "Mine:" = my own derivation/analysis, not taken from a source.
- All 2026 arXiv items were found by search and only partially read; several are
  single-author preprints with no independent replication (flagged where relevant).

---

## 0. Executive summary

1. **Quantizer to beat (late 2026).** Two reference points, not one:
   - *Data-oblivious, production standard:* **Extended RaBitQ** (SIGMOD 2025) as shipped in
     **RaBitQ-Library v0.9** (1–9 bit codes, FastScan batch kernel, AVX2/AVX-512/NEON). It has
     the strongest theory (unbiased estimator, sub-Gaussian tail, matches the Alon–Klartag
     lower bound) and is adopted or re-implemented in Faiss, Milvus, cuVS, Lucene/Elasticsearch
     (OSQ/BBQ is a close cousin), VectorChord, LanceDB, DiskANN, etc.
   - *Accuracy per bit on real embeddings:* **SAQ** (SIGMOD 2026) = PCA + dynamic-programming
     bit allocation over dimension segments + O(D) "code adjustment" encoder + multi-stage
     progressive estimator. Reported 2.5–5x lower relative error than E-RaBitQ at equal bits on
     high-d data, >80x faster encoding at 8–9 bits, and 2.1x (OpenAI-1536, B=3) to 14.6x
     (MSMARCO, B=3) the QPS of E-RaBitQ at 95% recall. Independent 2026 work (TieredQ blog, EZPQ
     from Pinecone) confirms the direction: **PCA + variance-aware bit allocation beats every
     random-rotation quantizer (EDEN, E-RaBitQ, TurboQuant) on reconstruction error for real
     embedding spectra.**
   - TurboQuant (Google, ICLR 2026) is *not* the thing to beat: symmetric re-evaluations by the
     RaBitQ authors, Elastic and Milvus/Zilliz found no advantage over RaBitQ/OSQ for CPU
     search. Its useful residue is the Lloyd–Max codebook and Google's follow-up **Nested
     TurboQuant** (GINGER, Nov 2026), a 4+k-bit successively-refinable code.

2. **Tightest known error bounds.**
   - *Probabilistic (over a random rotation, no data assumption):* RaBitQ,
     `|<ō,q>/<ō,o> − <o,q>| ≤ sqrt((1−<ō,o>²)/<ō,o>²) · ε0/sqrt(D−1)` w.p. ≥ `1 − 2·exp(−c0·ε0²)`
     (ε0 = 1.9 in practice). Extended RaBitQ: `B = Θ(log((1/D)·log(1/δ)/ε²))` bits/dim suffice
     for additive error ε w.p. 1−δ, matching the Alon–Klartag (FOCS 2017) lower bound;
     empirically ε < 2^(−B)·5.75/sqrt(D) w.p. > 99.9%.
   - *In expectation:* TurboQuant, MSE ≤ (√3·π/2)·4^(−b) vs. Shannon lower bound 4^(−b);
     IP error variance ≤ √3·π²·‖y‖²/d·4^(−b) vs. lower bound ‖y‖²/d·4^(−b).
   - *Information-theoretic for inner products:* Ordentlich–Polyanskiy, one-sided distortion
     ∝ 2^(−2R), two-sided Γ(R) with a phase transition at R* ≈ 0.906 bit/entry; achieved by
     nested lattices.
   - *Deterministic:* only the classical ones — per-dimension cell/interval bounds (VA-file)
     and Cauchy–Schwarz on stored residual/tail norms (Stepwise 2011, Panorama 2025, CertEx
     2026, bit-plane scan 2026). They are worst-case tight but (Mine) a factor
     ≈ sqrt(D)/ε0 (≈ 20x at D = 1536) wider than the probabilistic bound for an isotropic
     residual. No deterministic bound in the literature approaches the RaBitQ rate.

3. **Novelty check verdict.** Every *ingredient* of the proposed scheme has prior art, and
   2025–2026 work is converging on it fast; the *exact combination* was not found.
   Closest: **SAQ** (PCA + bit allocation + bit-prefix progressive codes + segment-wise
   multi-stage pruning, but Chebyshev/probabilistic bounds, no exact mode), **Panorama**
   (PCA + level-wise deterministic Cauchy–Schwarz lower bounds, exact at ε = 1, in Faiss, but
   refines along dimensions only and on float/PQ codes), **VA+-file** (KLT + greedy
   variance-driven bit allocation + deterministic cell bounds + exact kNN, but two-phase, no
   progressive stream), **Stepwise** (multi-resolution vertical storage + deterministic
   lower *and* upper bounds), and the **"bit-plane dispersion scan"** experiment (exact top-K
   by reading int8 bit planes MSB-first with stored per-plane residual norms + Cauchy–Schwarz
   — precisely the bound mechanism, but no PCA/allocation and it prunes poorly on isotropic
   data). Details and "what is unexplored" in §9.

---

## 1. Comparison table

Bits/dim are for the stored document code (side scalars excluded). "Prob." = holds with
high probability over the quantizer's internal randomness; "Det." = worst-case guarantee;
"None" = empirical only.

| Method (year, venue) | Bits/dim | Bound type | Key reported number | Code / primary link |
|---|---|---|---|---|
| PQ / OPQ (2011 / 2013) | 0.25–2 typical (M bytes) | None | baseline; OPQ_P = PCA + eigenvalue allocation | https://github.com/facebookresearch/faiss |
| Transform coding, Brandt (CVPR 2010) | variable per PCA dim, b_i ∝ log2 σ_i | None | 1 ns/point linear scan at 64-bit codes (8 threads, 2010 HW) [V] | https://iacl.ece.jhu.edu/proceedings/cvpr2010/papers/0557.pdf |
| VA-file / VA+-file (VLDB 1998 / CIKM 2000) | 4–8 uniform / variable after KLT | **Det.** (cell LB/UB), exact kNN | 2-phase scan; VA+ = KLT + greedy bit allocation + Lloyd [V] | https://www.vldb.org/conf/1998/p194.pdf ; https://dl.acm.org/doi/pdf/10.1145/354756.354820 |
| ScaNN anisotropic VQ (ICML 2020) + SOAR (NeurIPS 2023) | PQ-like, 4-bit FastScan | None | score-aware loss; SOAR spilled assignment [V abstracts] | https://github.com/google-research/google-research/tree/master/scann |
| LVQ (VLDB 2023) / LeanVec (TMLR 2024) | 4, 8, 4x8 two-level | None | LVQ: up to 20.7x throughput at 3x less memory vs. next best at billion scale; LeanVec up to 3.7x QPS over LVQ [V] | https://github.com/intel/ScalableVectorSearch (LVQ/LeanVec binaries closed-source [V]) |
| RaBitQ (SIGMOD 2024) | 1 | **Prob.** O(1/sqrt(D)), unbiased, optimal | `ε0 = 1.9` confidence interval drives re-rank decision [V] | https://github.com/gaoj0017/RaBitQ |
| Extended RaBitQ (SIGMOD 2025) / RaBitQ-Library | 1–9 | **Prob.**, asymptotically optimal in B | ε < 2^(−B)·5.75/sqrt(D) w.p. > 99.9% [V via SAQ paper] | https://github.com/VectorDB-NTU/RaBitQ-Library |
| OSQ / BBQ (Elastic, Lucene; 2024–2026) | 1, 2, 4, 7 (docs); 4-bit query | None | 1-bit docs + 14 B corrections; 10–40x faster kernels than TurboQuant on M2 Max (Elastic's own test) [V] | https://github.com/apache/lucene/pull/14078 ; https://github.com/elastic/osq_vs_turboquant |
| MRQ (PVLDB 19, 2026) | 1 bit on d < D PCA dims (≈ 1/3–1/6 bit per original dim) | **Prob.** (RaBitQ bound + Chebyshev on PCA tail) | 1/3 the bits and 2.6x lower latency than IVF-RaBitQ on OpenAI-1536 [V] | https://arxiv.org/abs/2411.06158 (repo [U]) |
| SAQ / CAQ (SIGMOD 2026) | 0.2–9 average, variable per segment | **Prob.** (Chebyshev per segment) + "never worse than RaBitQ" claim | avg rel. error at B=4 on OpenAI-1536: 0.09% vs. RaBitQ 2.5x, LVQ 9.3x, PQ 4.7x [V] | https://github.com/howarlii/SAQ |
| TurboQuant (ICLR 2026) | 1–4 (+QJL bit) | In expectation (MSE within 2.7x of Shannon) | disputed benchmarks; see §3.4 [V] | https://arxiv.org/abs/2504.19874 |
| Nested TurboQuant, GINGER (arXiv Nov 2026) | 4 + k (k = 6, 8) nested | None stated | "near float precision with 2.6x less memory"; 1.8x QPS over best competitor at 95% recall (authors' benchmark) [V abstract+§3] | https://github.com/google/ginger |
| EZPQ (arXiv Nov 2026, Pinecone/Google) | ≈ 0.5–4 | **Certificate** (instance lower bound under a Gaussian cost model, not a per-pair bound) | within 1% of model optimum at 2 bits/coord; lower MSE than EDEN/E-RaBitQ/TurboQuant [V abstract+intro] | https://arxiv.org/abs/2611.31579 ; vq-bench.com |
| TieredQ (blog, Nov 2026) | 0–12 per PCA dim | None | ties SAQ recall at 2–4 bits with 1.7–2.5x faster build (one dataset) [V] | https://seanpedersen.github.io/posts/tieredq/ |
| QINCo / QINCo2 (ICML 2024 / ICLR 2025) | 8–32 bytes per vector | None | QINCo2: −44% MSE at 16 B on BigANN [V abstract] | https://github.com/facebookresearch/Qinco |
| MRL truncation + binary/int8 rescoring (2022–2024) | 1 (binary) / 8 (int8), optionally on a prefix of dims | None | binary + float-query rescoring keeps ≈ 96% of NDCG@10 at 32x; 512-d binary keeps 90.8% at 64x (mxbai-embed-large) [V] | https://huggingface.co/blog/embedding-quantization |
| NestQuant (ICML 2025) | ≈ 3–4 | Expected distortion, near O&P bound for Gaussian data | LLM PTQ only; no ANN evaluation found [V] | https://arxiv.org/abs/2502.09720 |
| Panorama (arXiv 2025, v4 2026; in Faiss) | n/a (float or PQ codes; PCA-ordered levels) | **Det.** Cauchy–Schwarz LB, exact at ε = 1 | up to 28.9x end-to-end speedup [V] | https://arxiv.org/abs/2510.00566 |
| PDX-BOND (SIGMOD 2025) | n/a (float, vertical layout) | **Det.** (partial distance), exact | exact search 2.5x faster than Faiss on average; weak pruning on OpenAI-1536 [V] | https://github.com/cwida/PDX |
| CertEx / Lychee / Zarc (arXiv Oct–Nov 2026) | fp16 on m leading PCA dims + 1 residual norm | **Det.** incl. rounding certificate, exact kNN | 7.1–18x cuVS brute force on one H100 (single-author preprints) [V abstracts] | https://arxiv.org/abs/2610.21325 |
| Bit-plane dispersion scan (personal experiment, 2026) | 8 (int8), read plane by plane | **Det.** min(interval, Cauchy–Schwarz on stored per-plane residual norms), exact top-K | reads 0.42–0.45x of brute-force bytes on clustered data, 0.82–0.88x on isotropic Gaussian [V] | https://github.com/oaustegard/experiments/tree/main/bitplane-scan |
| Apache Paimon IVF-RQ (docs, 2026) | 1–8, stored MSB-first as bit planes | **Det.** reconstruction-error bound w.r.t. the full-code estimate (not the true distance) | two-stage: sign plane then remaining planes [V docs] | https://paimon.apache.org/docs/vector-index/ivf-rq.html |

---

## 2. The RaBitQ line

### 2.1 RaBitQ (Gao & Long, SIGMOD 2024) [V]

- **Idea.** Center on a centroid c (IVF cell), normalize the residual to a unit vector o, apply
  a random orthogonal rotation P, and take signs: the codebook is the rotated hypercube
  `{±1/sqrt(D)}^D`, so the code x̄_b is D bits. The quantized vector ō is the nearest codeword.
- **Estimator.** `<o,q> ≈ <ō,q>/<ō,o>` (unbiased; simply using `<ō,q>` as PQ does is provably
  biased). `<ō,o>` is a per-vector scalar stored at index time and concentrates around 0.8.
  Squared L2 distance follows from `‖o_r−q_r‖² = ‖o_r−c‖² + ‖q_r−c‖² − 2‖o_r−c‖‖q_r−c‖<o,q>`.
- **Error bound (Thm 3.2).**
  `P{ |<ō,q>/<ō,o> − <o,q>| > sqrt((1−<ō,o>²)/<ō,o>²) · ε0/sqrt(D−1) } ≤ 2·exp(−c0·ε0²)`.
  Additive, O(1/sqrt(D)) w.h.p., holds for *any* data (randomness is in P), and is sharp by
  Alon–Klartag for D-bit codes. Multiplicative only if vectors are "well normalized".
- **Use of the bound.** The confidence interval yields a per-candidate *lower bound* on the
  distance; a candidate is re-ranked with the raw vector only if its lower bound beats the
  current k-th best. ε0 = 1.9 by default. This is a probabilistic, not certified, filter.
- **Bits/dim:** 1 (+ 2–3 floats per vector). **Encoding cost:** one D×D rotation
  (O(D²), or O(D log D) with FHT-style rotations) + sign; trivially fast.
- **Numbers.** Paper claims a clear recall–QPS win over PQ/OPQ/LSQ at the same code size and
  robustness on datasets where PQ "fails disastrously" (e.g. MSong) [V abstract; exact figures U].
- Links: https://arxiv.org/abs/2405.12497 · https://github.com/gaoj0017/RaBitQ

### 2.2 Extended RaBitQ (Gao, Gou, Xu, Yang, Long, Wong; SIGMOD 2025) [V abstract, README, secondary restatements]

- **Idea.** Codebook = the B-bit integer grid `{−(2^B−1)/2 + u : u = 0..2^B−1}^D` *projected
  onto the unit sphere*, randomly rotated. Encoding picks the grid point with maximum cosine
  to the rotated unit vector (equivalently: choose a rescaling factor t, round `t·o'` to the
  grid). Estimator is unchanged: `<ō,q>/<ō,o>`, computed with plain unsigned-integer
  arithmetic on the code (no codebook lookup) plus stored per-vector factors.
- **Bound.** Inherits unbiasedness and the sub-Gaussian tail. Thm 3.2 (as restated in
  arXiv 2604.19528 [V]): additive error ≤ ε w.p. ≥ 1−δ needs
  `B = Θ(log((1/D)·log(1/δ)/ε²))` bits/dim when `(1/ε²)log(1/δ) ≥ D ≥ log(1/δ)` — the
  Alon–Klartag optimum; B grows as log log(1/δ). Empirical form quoted by SAQ [V]:
  ε < 2^(−B)·c/sqrt(D), c = 5.75, w.p. > 99.9%.
- **Progressive use.** The MSB of every dimension is exactly the 1-bit RaBitQ code. Search
  computes the 1-bit estimate with FastScan, applies the RaBitQ bound, and reads the
  remaining B−1 bits ("ex-code") only for survivors. Prefixes of 2..B−1 bits are *not* valid
  codes (SAQ's criticism), so there are exactly two resolution levels.
- **Bits/dim:** 1–9 in the library. **Encoding cost:** O(2^B · D log D) with the paper's
  pruned enumeration (SAQ measured 139.7 s vs. 3.9 s for SAQ on OpenAI-1536 at B = 8 [V]);
  the library has a faster constant-rescaling-factor mode [U].
- **Numbers.** README: "especially significant improvement in the setting from 2-bit to
  6-bit, which helps achieve high recall without reranking" [V]. The often-quoted
  "4/5/7 bits → 90/95/99% recall without re-ranking" is [U] (not re-read this session).
- Links: https://arxiv.org/abs/2409.09913 · https://dl.acm.org/doi/10.1145/3725413

### 2.3 RaBitQ-Library (v0.9.0 as of this note) [V README]

- Apache-2.0, C++ with Python wheels (`rabitqlib`), led by Yutong Gou with the RaBitQ authors.
- Indexes: IVF-RaBitQ (1–9-bit codes or raw re-rank; add/remove), HNSW-RaBitQ, SymphonyQG.
- Components usable standalone: `rabitqlib::core` (rotation, per-vector encode, query prep,
  estimation) and `rabitqlib::fastscan` (batch encode + LUT scoring over 32-vector layouts).
- Platforms: x86-64 needs AVX2/FMA, optionally AVX-512; **ARM64 uses NEON**; macOS 14+ ARM64
  wheels exist.
- Ecosystem list in the README: Milvus, Faiss, NVIDIA cuVS, Microsoft DiskANN, VSAG,
  **VectorChord (Postgres)**, CockroachDB, Elasticsearch, Lucene, turbopuffer, LanceDB,
  Databricks, ClickHouse, Qdrant, Weaviate, pg_pinecone.
- Related 2026 systems papers: GPU IVF-RaBitQ (arXiv 2602.23999), RaBitQ-SSD with split
  codes — leading D_m bits in memory, rest + ex-code on SSD (arXiv 2610.02652) [V snippets].
- Link: https://github.com/VectorDB-NTU/RaBitQ-Library

### 2.4 How FastScan is used with RaBitQ (incl. ARM NEON) [V: Faiss source + wiki, Lance PR, VectorChord wiki]

- **FastScan recap** (André et al. "Quicker ADC"; Faiss `IndexPQFastScan`, ScaNN): codes are
  4 bits per sub-quantizer, so each per-query lookup table has 16 one-byte entries and fits in
  a SIMD register; a byte-shuffle (`pshufb` / `_mm256_shuffle_epi8` / `_mm512_shuffle_epi8`
  on x86, **`vqtbl1q_u8` on NEON**) performs 16/32/64 table lookups per instruction with no
  memory access. Codes are stored transposed in **blocks of 32 vectors**; LUT entries are
  quantized to u8 and accumulated in u16.
- **Mapping RaBitQ onto it.** The D-bit sign code is cut into D/4 nibbles: "each FastScan
  sub-quantizer handles 4 RaBitQ dimensions" (`M = ceil(D/4)`, `nbits = 4`). For nibble m and
  value c ∈ 0..15 the LUT entry is the partial sum of the (rotated, scalar-quantized to `qb`
  bits) query coordinates selected by c: `LUT[m][c] = Σ_{j<4, bit j of c set} q'[4m+j]`
  (Faiss also has a "centered" XOR variant). Summing over m gives `<x̄_b, q̄>` for 32 vectors at
  once; per-vector factors stored *after* the packed block (`SignBitFactors` 8 B, or
  `SignBitFactorsWithError` 12 B for multi-bit) turn it into a distance estimate and an error
  bound.
- **Two-stage scan in Faiss `IndexRaBitQFastScan`** (nb_bits 1..9): for each of the 32
  results, compute the 1-bit adjusted distance, call
  `should_refine_candidate(dist_1bit, f_error, g_error, heap_top)`, and only then unpack the
  ex-code and compute the full multi-bit distance. Counters `n_1bit_evaluations` /
  `n_multibit_evaluations` expose the pruning rate.
- **Single-vector path** (graphs): quantize the query to 4 bits/dim, split into 4 bit planes,
  `<x̄_b, q̄_u> = Σ_j 2^j · popcount(x̄_b AND q̄_u^(j))`.
- **NEON specifics.** `vqtbl1q_u8` is a clean 16-byte table lookup (no per-128-bit-lane
  replication as with AVX2/AVX-512), and AArch64 has 32 128-bit registers. Lance PR #6537
  (merged 2026-04) measured **16x over scalar** for the 4-bit LUT kernel on an M4 Pro (32
  vectors, D = 1536: 3262 ns → 200 ns) and 10x end-to-end for batch distances. VectorChord
  ships `scan_a2` on `vqtbl1q_u8` next to AVX-512/AVX2/SSE, s390x and POWER kernels. Faiss's
  FastScan supports NEON via `simdlib`.
- **Pitfall to copy from that PR:** SIMD paths use wrapping u16 adds; with code_len ≥ 129
  bytes (D ≥ 1032 at 1 bit) the worst-case sum exceeds u16, so wide dimensions need periodic
  widening to u32 (not saturation) or LUT values kept small.

---

## 3. Other current quantizers

### 3.1 SAQ and CAQ (Li, Deng, Yan, Zhi, Cheng; SIGMOD 2026) [V]

- **CAQ (code adjustment).** After a random rotation, quantize each coordinate independently
  with B bits on a uniform grid (as LVQ), then run a coordinate-descent pass that nudges
  individual coordinates by ±Δ whenever that increases `cos(x̃, x)`. O(r·D) per vector vs.
  E-RaBitQ's O(2^B·D log D); same empirical error as E-RaBitQ. Estimator is RaBitQ's:
  `<o,q> ≈ <ō_a,q>/<ō_a,o>·‖o‖²`, with `<ō_a,q> = Δ<c̄_a,q> + q_sum·(−v_max + Δ/2)`.
- **Bit-prefix property.** The first b bits of every B-bit coordinate code,
  `c̄_s = floor(c̄_a / 2^(B−b))`, are a valid code with Δ' = Δ·2^(B−b), with "almost the same
  error as a native b-bit CAQ code". This enables 1 → 2 → … → B-bit progressive refinement
  (E-RaBitQ only supports the b = 1 prefix).
- **SAQ (dimension segmentation).** PCA-rotate; partition dimensions into contiguous
  segments; give segment `Seg` B_Seg bits/dim (possibly 0 = dropped); random-rotate *within*
  each segment and apply CAQ. Error model `ERROR(Seg,B) = (1/(2^B·π))·Σ_{i∈Seg} σ_i²`;
  a dynamic program minimizes total modelled error under a bit quota. Segment granularity
  ≥ 64 dims for SIMD. If the spectrum is flat the plan degenerates to one segment (= CAQ).
- **Multi-stage estimator.** Process segments in decreasing variance; for not-yet-read
  segments use `Est_v(Seg) = m·σ_Seg`, `σ_Seg² = Σ_{i∈Seg} q_i²·σ_i²`, justified by
  Chebyshev: `P(|<o_seg,q_seg>| ≥ m·σ_Seg) ≤ 1/m²`; prune when the bound exceeds the current
  k-th distance. m = 4 default. Note this bound uses *dataset* variances, not per-vector
  norms, so it is distributional and can be violated by outlier vectors.
- **Bits/dim:** 0.2–9 average. **Bound:** probabilistic. **Encoding:** O(D) after PCA.
- **Numbers.** Avg relative error at B = 4: SAQ 0.09% on OpenAI-1536 (E-RaBitQ 2.5x, LVQ 9.3x,
  PQ 4.7x worse); "to match 8-bit RaBitQ, SAQ needs 5–6 bits"; SAQ at B = 0.5 is more
  accurate than RaBitQ at B = 1; QPS at 95% recall, OpenAI-1536: B=2 1624 (RaBitQ cannot
  reach), B=3 2812 vs. 1338, B=5 3112 vs. 2329; MSMARCO B=3 3427 vs. 235; multi-stage
  estimator reads 1.9–4.0x fewer bits than E-RaBitQ's. On low-d DEEP the multi-stage
  overhead makes SAQ *slower* than RaBitQ (19407 vs. 27721 QPS at B = 5).
- Links: https://arxiv.org/abs/2509.12086 · https://github.com/howarlii/SAQ

### 3.2 MRQ — "minimized residual quantization" (Yang, Jing, Li, Wang; arXiv 2411.06158, PVLDB 19 as "Quantization Meets Projection") [V]

- **Idea.** PCA-rotate; split x = (x_d, x_r) into d leading and r = D−d residual dims; apply
  1-bit RaBitQ to the normalized x_d only; store ‖x_d−c‖ and ‖x_r‖; drop the cross term
  `−2<x_r,q_r>`:
  `dis' = ‖x_d−c‖² + ‖q_d−c‖² + ‖x_r‖² + ‖q_r‖² − 2‖x_d−c‖‖q_d−c‖·<x̄_b,q_b>/<x̄_b,x_b>`.
- **Bound.** RaBitQ's concentration bound for the quantized part plus Chebyshev for the
  dropped term with `Var(<x_r,q_r>) = Σ_{i>d} q_i²σ_i²`; the two are added. Probabilistic and
  distributional. Multi-stage: 1-bit estimate → exact on projected dims → exact full.
- **Numbers.** OpenAI-1536: first 512 PCA dims hold ≈ 90% of variance; 1/3 the bits and 2.6x
  lower latency than IVF-RaBitQ; OpenAI-3072: 1/6 the bits, 3.4x; GIST: 1/7, 2x.
- Link: https://arxiv.org/abs/2411.06158 (code repo [U])

### 3.3 OSQ / BBQ (Elastic; Lucene ≥ 10.2-ish, Elasticsearch 8.18/9.x) [V]

- **Idea.** "Optimized scalar quantization": subtract the segment/IVF centroid; per vector,
  initialize an interval [a,b] from the vector's mean/std (optimal for Gaussian components:
  ±0.798σ at 1 bit, ±1.493σ at 2, ±2.514σ at 4, ±3.611σ at 7), then coordinate-descend on
  (a,b) and the grid assignment to minimize the **anisotropic loss**
  `L = (1−λ)·(x·e)²/‖x‖² + λ·‖e‖²`, λ = 0.1 (ScaNN's insight applied per vector).
  Asymmetric: documents at 1 bit (or 2/4/7 for `bbq_disk`), query at 4 bits. Estimate is an
  integer dot product plus scalar corrections; 14 bytes of corrective data per vector.
- A block-diagonal orthogonal preconditioner (May 2025) replaces a full random rotation.
- **Bound:** none (empirical). **Encoding:** a few coordinate-descent rounds, O(D) each.
- **Numbers (Elastic's own, May 2026, M2 Max).** OSQ symmetric kernels 10–40x faster than
  TurboQuant's LUT decode; on mean-shifted embeddings 1-bit OSQ beats 4-bit TurboQuant on
  ranking; TurboQuant wins raw MSE.
- Lineage noted in the Lucene PR: LVQ (local intervals) + ScaNN (anisotropic loss) + RaBitQ
  (centering, asymmetric 1-bit/4-bit).
- Links: https://www.elastic.co/search-labs/blog/scalar-quantization-optimization ·
  https://www.elastic.co/search-labs/blog/elasticsearch-bbq-osq-vs-turbo ·
  https://github.com/apache/lucene/pull/14078

### 3.4 TurboQuant (Zandieh, Daliri, Hadian, Mirrokni; arXiv 2504.19874, ICLR 2026) [V]

- **Idea.** Normalize; random rotation makes each coordinate ≈ N(0, 1/d) (exactly a scaled
  Beta), nearly independent; quantize each coordinate with the precomputed **Lloyd–Max**
  codebook for that density (`Q_mse`). Because MSE-optimal quantizers bias inner products
  (factor 2/π at 1 bit), `Q_prod` spends b−1 bits on `Q_mse` and 1 bit on a QJL sign sketch
  of the residual to get an unbiased estimator.
- **Bounds (in expectation, worst-case input).**
  `D_mse ≤ (√3·π/2)·4^(−b)` (≈ 0.36, 0.117, 0.03, 0.009 for b = 1..4);
  `D_prod ≤ (√3·π²·‖y‖²/d)·4^(−b)` (≈ 1.57/d, 0.56/d, 0.18/d, 0.047/d);
  lower bounds `4^(−b)` and `‖y‖²/d·4^(−b)` (Shannon + Yao). Factor ≤ 2.7, ≈ 1.45 at b = 1.
- **Dispute.** The paper's indexing-time table (RaBitQ 2268 s vs. TurboQuant 0.0013 s at
  d = 1536) compared a single-core Python port of RaBitQ against TurboQuant on an A100 GPU;
  the RaBitQ authors' note (arXiv 2604.19528 [V]) argues (i) same structure — random rotation
  + per-coordinate scalar quantization — as RaBitQ (and EDEN/DRIVE before both); (ii) a
  variance bound only gives `B ~ log(1/δ)` via Chebyshev, exponentially worse in δ than
  RaBitQ's `log log(1/δ)`; (iii) under matched hardware TurboQuant is worse than RaBitQ in
  most IP-estimation / ANN / KV-cache settings and several reported numbers do not reproduce.
  Elastic and Zilliz report the same qualitatively. Non-uniform centroids force a table
  lookup per coordinate, which loses to uniform-grid integer SIMD on CPU.
- Derivatives in 2026: RSLM "Rotated Scaled Lloyd-Max" (arXiv 2608.30384: residual coding +
  global norm correction + block FWHT), IVF-TQ (arXiv 2605.17415), Qdrant "TQ+" [U],
  Nested TurboQuant (§3.5).

### 3.5 Nested TurboQuant (GINGER; Salwasser et al., Google; arXiv 2611.08306) [V abstract + §3]

- 4-bit Gaussian Lloyd–Max code for graph navigation; each of its intervals is split into 2^k
  sub-intervals with their own Lloyd–Max centroids → a (4+k)-bit code whose **4-bit prefix is
  itself a complete code**. Navigation array and refinement array are stored separately.
  Justification: "Gaussian sources are successively refinable (Equitz & Cover 1991)", so
  nesting is nearly free. Bias handled by a per-vector scale `s_b(x) = ‖x‖/(sqrt(1−D_b)·‖ỹ‖)`.
- Authors found plain two-stage residual quantization *worse* than interval-nested codebooks.
- No error bound stated. Open source: https://github.com/google/ginger

### 3.6 LVQ and LeanVec (Intel SVS) [V]

- **LVQ** (Aguerrebere et al., VLDB 2023): global mean-centering, then *per-vector* scalar
  quantization on [min_j x_j, max_j x_j] with B bits; two-level LVQ-B1xB2 quantizes the
  first-level residual with B2 more bits (first level for traversal, both for re-rank, e.g.
  LVQ4x8). A natural 2-level embedded code. No error bound.
- **LeanVec** (Tepper et al., TMLR 2024): `<q,x> ≈ <A·q, quant(B·x)>` with learned d×D
  projections (PCA for in-distribution, query-aware for OOD) + LVQ; secondary full-dimension
  LVQ vectors for re-rank.
- SAQ reports LVQ degrading sharply below 4 bits (9.3x SAQ's error at B = 4 on OpenAI-1536).
- The LVQ/LeanVec implementations in SVS are **closed-source, Intel-only binaries**; only
  the rest of SVS is open. GINGER re-implemented LVQ-4x8 and matched SVS recall.
- Links: https://arxiv.org/abs/2304.04759 · https://arxiv.org/abs/2312.16335 ·
  https://github.com/intel/ScalableVectorSearch

### 3.7 Anisotropic VQ / ScaNN / SOAR [V abstracts and theorems]

- **Score-aware loss** (Guo et al., ICML 2020): `ℓ(x,x̃,w) = E_q[w(<q,x>)·<q,x−x̃>²]`
  decomposes into `h_∥·‖r_∥‖² + h_⊥·‖r_⊥‖²` with `h_∥ ≥ h_⊥` for any weight emphasizing large
  inner products: penalize the residual component *parallel* to the datapoint more. For
  `w = 1[t ≥ T]`, `η/(d−1) → (T/‖x‖)²/(1−(T/‖x‖)²)`.
- **SOAR** (Sun et al., NeurIPS 2023): secondary ("spilled") IVF assignment chosen with loss
  `‖r'‖² + λ‖proj_r r'‖²`, so the second residual is orthogonal to the first.
- No distance error bounds. The anisotropic idea survives in OSQ (λ = 0.1) and is orthogonal
  to bit allocation — relevant if reverse water-filling is driven by MSE only.
- Links: https://arxiv.org/abs/1908.10396 ·
  https://proceedings.neurips.cc/paper_files/paper/2023/file/0973524e02a712af33325d0688ae6f49-Paper-Conference.pdf

### 3.8 PQ / OPQ / additive / neural codecs (brief)

- **PQ** (Jégou et al., TPAMI 2011): k-means per subvector; ADC via m table lookups. **OPQ**
  (Ge et al., CVPR 2013): learned rotation; the *parametric* solution is PCA + greedy
  "eigenvalue allocation" to balance per-subspace variance products, optimal for Gaussians
  — i.e. the PQ analogue of reverse water-filling. **Additive/residual** (RQ, AQ, LSQ): sums
  of codewords from M codebooks; RQ is a successive-refinement code by construction.
- **QINCo** (ICML 2024) / **QINCo2** (ICLR 2025): RQ where step m's codebook is produced by a
  network conditioned on the partial reconstruction. Best rate–distortion at 8–32 *bytes*
  per vector, but encode/decode cost is orders of magnitude above scalar schemes; only a
  re-ranking/storage codec for our purposes.
- **EZPQ** (Liberty, Padaki, Ingber; arXiv 2611.31579) [V]: proves SVD/PCA is the optimal
  PQ preconditioner for Gaussian data ("random rotations approximate the worst
  preconditioner"), introduces an "Extended Zador" cost estimator accurate at low rate, a
  global **equal-slope bit allocation** (reverse-water-filling-like) that yields an
  instance-specific *lower bound certificate*, and 1-d bin packing of allocations into
  unequal-width segments. Within 1% of the model optimum at ≤ 2 bits/coord, 3% at 4.
- **VQ-bench** (Padaki, Ingber, Liberty; arXiv 2608.11240) [V]: 7 composable primitives,
  25 quantizers re-expressed as pipelines, Rust implementation, results at vq-bench.com.
  Useful neutral harness for any new quantizer.
- **VAQ** (Paparrizos et al., ICDE 2022) [V]: PCA, variance-proportional bit allocation
  across unequal subspaces (MILP), subspaces ordered by importance, early abandoning over
  subspaces + triangle-inequality cluster skipping.

### 3.9 Matryoshka embeddings and binary / int8 rescoring pipelines

- **MRL** (Kusupati et al., NeurIPS 2022; https://arxiv.org/abs/2205.13147): train so every
  prefix of m dims is a usable embedding. "Funnel"/adaptive retrieval: shortlist with a short
  prefix, re-rank with progressively longer prefixes. [U for the paper's specific speedups.]
  Conceptually a *learned* energy-compacting transform; PCA does the same post hoc for
  non-MRL models (MRQ, Panorama, LeanVec rely on this).
- **Binary + rescoring** (HF/mixedbread blog, Mar 2024) [V]: sign-binarize, Hamming search for
  `rescore_multiplier·k`, re-score with the *float query* against binary docs (Yamada et al.
  2021). mxbai-embed-large-v1: binary 92.5% of float NDCG@10 without rescoring, 96.45% with;
  int8 97%; Cohere embed-english-v3 int8 100%, binary 94.6%; e5-base-v2 binary only 74.8%
  (dimension collapse) — binary quality is model-dependent. Three-tier demo: binary index in
  RAM (5.2 GB for 41M) → int8 on disk → float query rescoring.
- **Binary MRL** (mixedbread) [V]: 512-d binary (64 bytes) keeps 90.76% of 1024-d float.
- **Cohere** int8/binary embeddings (Mar 2024) and **Jina** binary embeddings (May 2024) [V
  titles/overview]: models trained to be quantization-robust; Jina v2-base-en loses ≈ 10%
  NDCG@10 at 1 bit without rescoring.
- These pipelines have no bounds and are strictly dominated, at equal bits, by
  RaBitQ/OSQ-style 1-bit codes with corrections; they matter as the "what users already do"
  baseline and because MRL-trained models have steeper spectra.

---

## 4. Lattice and information-theoretic approaches

### 4.1 Optimal quantization for matrix multiplication (Ordentlich & Polyanskiy; arXiv 2410.13780, IEEE T-IT 2025) [V]

- Setting: compress A and B independently at R bits/entry, estimate AᵀB. Exactly the
  two-sided ANN estimator problem; the one-sided case (only the database is quantized) is ADC.
- **Lower bounds for iid Gaussian matrices:** two-sided `E‖AᵀB − Ĉ‖²_F ≥ σ⁴·n·a·b·Γ(R)` with
  `Γ(R) = 2·2^(−2R) − 2^(−4R)` for R ≥ R* and linear time-sharing below, R* ≈ 0.906 solving
  `R = ½·log2(1 + 4R·ln 2)`; one-sided `≥ σ⁴·n·a·b·2^(−2R)`.
- **Achievability for arbitrary (non-random) matrices:** dithered **nested-lattice** quantizer
  with MMSE scaling; one-sided per-entry error
  `≤ C̃_ij²·(2^(−4R)+ε) + (‖ā_i‖²‖b̄_j‖²/n)·(2^(−2R) − 2^(−4R) + ε)`.
- **Phase transition:** below ≈ 0.906 bit/entry the optimal scheme *drops a fraction of
  coordinates* (JL-style sparsification) rather than quantizing all of them more coarsely.
  This is the information-theoretic counterpart of "0 bits for low-variance PCA dims"
  (reverse water-filling) and of MRQ/SAQ's B < 1 regime.
- Guarantees are in expectation over the dither, not per-pair deterministic.

### 4.2 NestQuant (Savkin, Porat, Ordentlich, Polyanskiy; ICML 2025) [V]

- Practical version: Hadamard rotation, L2 normalization, then blocks of 8 coordinates
  quantized with the **Gosset lattice E8** Voronoi code `Λ ∩ q·V_Λ` (rate log2 q bits/entry),
  with a *union of k scaled Voronoi codes* (β_1 < … < β_k) to avoid overload; E8 has NSM
  ≈ 0.0717 (≈ 1.2243·1/(2πe)) and a fast closest-point decoder. Dot products decode block by
  block. Evaluated on LLM weights/KV-cache (Llama-3-8B at 4 bits: ppl 6.6 vs. SpinQuant 7.3).
- **No ANN evaluation.** Gain over a scalar grid is the shaping/granular gain (at most
  1.53 dB ≈ 0.25 bit/dim asymptotically; E8 recovers ≈ 0.65 dB [U, standard figures]).
- Follow-up "High-rate nested-lattice quantized matrix multiplication with small lookup
  tables" (arXiv 2505.13164) [V]: an **M-layer hierarchical nested lattice** code,
  `x̂ = Σ_i q^i·x̂_i`, with one-sided decoding `yᵀx̂ = Σ_i q^i·L_y(b_i(x))` from a single small
  LUT — explicitly motivated by database/query search. This is a lattice-domain *layered*
  (successive-refinement-shaped) code with LUT scoring, i.e. FastScan-compatible in
  principle. Nobody appears to have built an ANN index on it.

### 4.3 Lattices in ANN proper

- Classic uses are for *hashing/bucketing*, not distance estimation: Leech-lattice LSH
  (Andoni & Indyk 2006), E8 LSH (Jégou et al. 2008), "Spreading vectors" catalyzer + lattice
  (Sablayrolles et al., ICLR 2019) [U, from memory]. 2026: OctEx (arXiv 2611.02556,
  single-author) rounds random projections to E8^b cells to index precomputed neighbor lists
  on GPUs [V abstract]; the Rust crate `embedvec` implements E8-quantized HNSW but decode is
  ≈ 11 µs/vector and slow [V docs snippet]; "LatticeMemory" reports E8 addressing failing on
  real retrieval [V README].
- LLM-compression lattice work (Leech-lattice VQ arXiv 2603.11021, GLVQ arXiv 2510.20984)
  shows the tooling exists. **No lattice-based compressed distance estimator competitive
  with RaBitQ/SAQ for ANN was found** — an open niche, bounded by the ≤ 0.25 bit/dim shaping
  gain and by the need for a SIMD-friendly decode.

### 4.4 Rate–distortion theory, reverse water-filling, transform coding

- **Reverse water-filling** (Gaussian vector source, MSE): in the eigenbasis with
  eigenvalues λ_i, `D_i = min(θ, λ_i)`, `R = Σ_i ½·log2(λ_i/D_i)`; components with λ_i ≤ θ
  get zero bits. Active components all end with the *same* distortion θ.
- **Transform coding for ANN** (Brandt, CVPR 2010) [V]: PCA, allocate `b_i ∝ log2 σ_i` by a
  greedy loop (give a bit to the component with largest remaining log-σ, subtract 1),
  dimensions with 0 bits are dropped, then per-component Lloyd–Max scalar quantizers; ADC via
  per-byte lookup tables. Explicitly notes "a principled method to select a subset of
  dimensions and simultaneously allocate bits". On SIFT 64-bit codes, residual mutual
  information between components is small.
- **VA+-file** (Ferhatosmanoglu, Tuncel, Agrawal, El Abbadi; CIKM 2000) [V]: the same recipe
  ten years earlier in the database literature — KLT, then "if σ_i² ≥ 4^k·σ_j² then
  b_i ≥ b_j + k": repeatedly give one bit to the dimension with largest d_i and set
  d_i ← d_i/4; then Lloyd per dimension — *and* keeps the VA-file's deterministic bounds.
- **OPQ_P eigenvalue allocation**, **VAQ**, **SAQ's DP**, **TieredQ's greedy 0–12 bits**,
  **EZPQ's equal-slope allocation**, `turboquant-pro`'s spectrum quantizer (mixed results:
  wins on 1024-d Wikipedia, loses on flat-spectrum GloVe-100 [V README]) are all integer
  approximations of reverse water-filling under different error models.
- **Caveat on PCA for *prefix-bit* retrieval:** `bitplane-ann` (Zenodo, June 2026) [V README]
  argues PCA "collapses early-bit partitions" for direct prefix-L1 retrieval (E5-small:
  Recall@8 64% with PCA vs. 99.6% with Hadamard at 8 bits) — a different objective (no
  bit allocation, equal bits on all dims) but a reminder that PCA without allocation is
  harmful: leading dims overflow a fixed grid and trailing dims waste bits.

### 4.5 Successive refinement / embedded codes

- **Theory.** A source is successively refinable if a single embedded code achieves R(D) at
  every prefix. Gaussian sources under MSE are (Equitz & Cover 1991) [V via GINGER];
  parallel Gaussian components under reverse water-filling inherit this component-wise
  [U — standard, not re-verified]. So an embedded code that lowers the water level θ over
  time loses nothing in principle.
- **Embedded scalar quantizers.** Bit-plane truncation of a uniform quantizer is embedded
  (successive-approximation quantization, the core of EZW/SPIHT/JPEG2000). Truncation yields
  a floor quantizer: reconstruct at the cell midpoint and carry the offset as a per-query
  constant (`c_r·Σq` in the bit-plane scan; `q_sum·(−v_max+Δ/2)` in CAQ).
- **Embedded codes already used for vectors:** RQ/additive stages; LVQ-B1xB2;
  E-RaBitQ (MSB plane + rest); CAQ (any bit prefix); NTQ (4-bit prefix + k);
  MRL (dimension prefix); hierarchical nested lattices (§4.2); "Embedded Voronoi codes for
  successive refinement lattice VQ" (IEEE, 2013) [U, title only]; MatQuant-style nested
  int8→int4→int2 for model weights [V via arXiv 2606.12876].
- **Not found:** zerotree/significance-map coding (EZW, SPIHT, EBCOT) applied to embedding
  vectors for search. Mine: zerotrees exploit cross-scale magnitude correlation of wavelet
  coefficients; PCA coefficients of embeddings are decorrelated with no such tree
  structure, so only the *ordering* idea (significance = variance remaining in plane p of
  dim i, `λ_i·4^(−p)`) transfers, not the zerotree entropy coder.

---

## 5. Deterministic-bound and exact-search prior art (needed for §9)

| Work | Transform | What is refined | Bound | Exact? | Quantized? |
|---|---|---|---|---|---|
| VA-file (Weber, Schek, Blott; VLDB 1998) [V] | none | nothing (one filter pass + exact phase 2) | per-dim cell → LB and UB on distance | yes | b_i bits/dim, equi-populated slices |
| VA+-file (CIKM 2000) [V] | KLT | same two phases | cell LB/UB, tighter via Lloyd | yes | variance-driven b_i |
| IQ-tree, A-tree, LPC-file (2000–2002) | none | per-page quantization level (cost model) | MBR + cell bounds | yes | yes [U, not re-read] |
| BOND (de Vries, Mamoulis, Nes, Kersten; SIGMOD 2002) [V] | none | dimensions, column at a time (vertical fragments) | best/worst-case partial-score bounds | yes | also run on 8-bit fragments; 3–5x faster filter than an equivalent VA-file scan |
| Stepwise (Kashyap & Karras; KDD 2011) [V] | Haar DWT (any multi-resolution transform) | resolution levels, vertical storage | `D_LB = D_k + Σp + Σq − 2·sqrt(Σp·Σq_e)`, `D_UB = … + 2·sqrt(Σp·Σq_o)` using stored tail energies and sign bitmaps | yes | no |
| DiVA (Tsatsanifos et al., Comput. J. 2015) [V] | none | bits: child nodes add next-most-significant bits per dimension | cell LB/UB | yes | hierarchical MSB-first bit prefixes |
| ADSampling (Gao & Long, SIGMOD 2023), DDC/BSA (Yang et al. 2024) | random / PCA rotation | dimensions | hypothesis test / learned error quantiles (prob.) | no | no [U beyond PDX's summary] |
| PDX-BOND (Kuffo, Krippner, Boncz; SIGMOD 2025) [V] | none | dimensions, query-aware order ("distance to means"), block-columnar | partial distance only | yes | no; "pruning power low on OpenAI/1536 and arXiv/768" |
| Panorama (Ramani, Schlomer, Nayar, Ranu, Patel, Karras; arXiv 2510.00566) [V] | PCA (+ variance shaping for PQ) | L dimension levels | `LB^ℓ = ‖q‖² + ‖x‖² − 2·(p^(0,ℓ) + sqrt(R_q^(ℓ,d)·R_x^(ℓ,d)))`; relaxed with ε ∈ [0,1] | yes at ε = 1 | IVFPQ variant bounds the PQ distance; in Faiss |
| CertEx / Lychee / Zarc (Zhao; arXiv 2610.21325, 2610.30697, 2611.29252) [V abstracts] | PCA | 2 levels: "lifted projection" `[Vᵀ(x−μ); ‖(I−VVᵀ)(x−μ)‖]` in fp16, then exact | `‖ℓ(q)−ℓ(x)‖ ≤ ‖q−x‖` + fp16 rounding certificate | yes | fp16 only |
| Bit-plane dispersion scan (Austegard, 2026) [V] | none | bit planes of int8, MSB first (schedule 3,1,1,1,1,1) | `|q·(e_r − c_r·1)| ≤ min(c_r·‖q‖₁, ‖q‖₂·R_r(x))`, R_r stored per vector per plane (7 floats), float32 guard band | yes (w.r.t. the int8 scores) | int8, popcount kernels |
| Paimon IVF-RQ (Apache, 2026 docs) [V] | deterministic FHT rotation | 2 levels: MSB sign plane, then remaining planes | "deterministic reconstruction-error bound", outward-rounded | exact only w.r.t. the full-code estimate | 1–8 bits, bit-plane storage |
| PQR-Search (Loh & Lee; arXiv 2611.07579) [V abstract] | random rotation | 1-bit codes of IVF residuals | exact error quantiles → `Pr[Recall(q) < τ] ≤ δ` per query | probabilistic | 1-bit |
| FaTRQ (arXiv 2601.09985) [V abstract] | — | coarse PQ → ternary residual codes in far memory | claims "provably outside the top-k" early stop, but the estimator is an unbiased/calibrated one | unclear | yes |

Supporting 2026 observations:
- **Errpedia** (arXiv 2611.22474) [V abstract]: every one of 20 "exact" kNN configurations
  returned a mathematically wrong top-10 on at least one query because of float rounding.
  Any "certified" claim needs explicit rounding guards (CertEx, Paimon and the bit-plane scan
  all add them).
- **"When does low-bit quantization preserve the decisions of vector search?"**
  (arXiv 2609.09854) [V abstract]: a comparison flips only when quantization noise crosses
  the specific margin; global fidelity metrics do not predict this (rank-fidelity 0.58 → 0.93
  under a random rotation with unchanged flip rate). Supports bound-driven, per-candidate
  refinement over uniform precision.

---

## 6. What 2026 changed (supersession check)

- **SAQ** supersedes E-RaBitQ on accuracy/bit and encode time for skewed spectra (peer
  reviewed, code available). E-RaBitQ remains the reference for data-oblivious, streaming and
  theory.
- **MRQ** published in PVLDB 19; subsumed in spirit by SAQ (0-bit segments).
- **TurboQuant**: accepted at ICLR 2026, heavily publicized (Mar 2026), then rebutted
  (arXiv 2604.19528; Elastic May 2026). Not superseding.
- **NTQ/GINGER** (Nov 2026): nested successively-refinable Lloyd–Max codes in a production
  Google graph library.
- **EZPQ + VQ-bench** (Pinecone, Jul/Nov 2026): theory that PCA/SVD preconditioning is
  optimal and random rotation near-worst for MSE; near-tight certificates for bit allocation.
- **RSLM, IVF-TQ, STLQ, AQR-HNSW, TieredQ**: incremental; none with new bound types.
- **Deterministic / certified search revival**: Panorama (in Faiss), CertEx/Lychee/Zarc,
  PQR-Search, Paimon IVF-RQ, bit-plane scan, Errpedia. Momentum is clearly toward
  bound-driven progressive refinement with guarantees.
- Searches for "binary quantization error bound", "progressive distance estimation",
  "RaBitQ 2026" surfaced nothing with a bound tighter than E-RaBitQ's.

---

## 7. Bounds: side-by-side

| Guarantee | Statement | Type |
|---|---|---|
| Alon–Klartag (FOCS 2017) | per-point sketch size for additive-ε inner products, tight up to constants; e.g. `Θ(n·k·log(2 + log n/(ε²k)))` bits for n points in R^k in the middle regime | lower + upper bound |
| RaBitQ | error ≤ `sqrt((1−<ō,o>²)/<ō,o>²)·ε0/sqrt(D−1)` w.p. `1−2e^(−c0ε0²)` | prob., per pair, data-independent |
| E-RaBitQ | `B = Θ(log((1/D)·log(1/δ)/ε²))`; empirically `2^(−B)·5.75/sqrt(D)` | prob., optimal |
| TurboQuant | `E‖x−x̂‖² ≤ 2.72·4^(−b)`; `Var(IP) ≤ 17.1·‖y‖²/d·4^(−b)` | expectation only |
| O&P one-sided | `≈ (‖a‖²‖b‖²/n)·2^(−2R)` for the "noise" term | expectation, optimal for Gaussian |
| MRQ / SAQ tail | `P(|<x_r,q_r>| ≥ m·σ) ≤ 1/m²`, `σ² = Σ q_i²σ_i²` | prob., *distributional* (dataset variances) |
| VA-file | `Σ_i min/max over cell interval of (q_i − x_i)²` | deterministic |
| Cauchy–Schwarz tail | `|<q_tail, x_tail>| ≤ ‖q_tail‖·‖x_tail‖` with stored `‖x_tail‖` | deterministic |
| Interval (no storage) | `|<q, x − x̂>| ≤ Σ_i |q_i|·Δ_i/2` | deterministic |

Mine — how loose is "deterministic" for a quantization residual?
- For 1-bit RaBitQ the exact error is `sqrt(1−<o,q>²)·<ō,e1>/<ō,o>` with e1 ⟂ o; the
  worst case is `|<ō,e1>| ≤ sqrt(1−<ō,o>²)`, giving a deterministic bound of
  `≈ 0.75·sqrt(1−<o,q>²)` at `<ō,o>` ≈ 0.8 — useless — versus the probabilistic
  0.75·1.9/sqrt(1535) ≈ 0.036 at D = 1536. Ratio = sqrt(D−1)/ε0 ≈ 20.6.
- In general, for a residual r = x − x̂ that is roughly isotropic in D_a active dimensions,
  `<q,r>` is typically `‖q_a‖‖r‖/sqrt(D_a)` while Cauchy–Schwarz allows `‖q_a‖‖r‖`.
  Reverse water-filling makes the residual *white* by design (equal distortion θ on every
  active component), which is exactly the regime where Cauchy–Schwarz is loosest relative to
  typical. The bit-plane scan saw this: on isotropic Gaussian data the first pass keeps 100%
  of candidates.
- Consequence: deterministic pruning works only when the *absolute* residual norm is small
  compared with the distance gap between a candidate and the current k-th neighbor.
  Dimension truncation after PCA satisfies this early for most candidates (Panorama);
  low-bit quantization of high-energy dimensions does not. A certified scheme should
  therefore (a) lean on energy compaction first, (b) use block-wise bounds
  `Σ_blocks ‖q_b‖·‖r_b‖` and the storage-free interval bound, taking the minimum, and
  (c) offer a probabilistic mode (RaBitQ-style ε0, or Panorama's ε) for the common case.

---

## 8. Design-relevant takeaways

- Uniform-grid integer codes (RaBitQ, CAQ, OSQ) beat non-uniform codebooks (TurboQuant, PQ)
  on CPU because scoring is `vpdpbusd`/popcount/`vqtbl` without gathers; NTQ only makes
  non-uniform work by keeping the 16-entry table in a register.
- Per-vector scalars are standard and cheap: norm, `<ō,o>` (or a rescale factor), an error
  factor. Adding a few residual norms per vector (4 B each) is in line with existing practice
  (Faiss stores 8–12 B, BBQ 14 B, the bit-plane scan 28 B).
- 32-vector transposed blocks + 4-bit LUT is the dominant scan layout; any progressive stream
  should make its *first* plane FastScan-compatible. Watch u16 overflow at D ≥ 1032.
- PCA is no longer exotic at index time: MRQ, SAQ, Panorama (Faiss), LeanVec, CertEx,
  TieredQ, EZPQ all require it. Drift/OOD-query sensitivity is the acknowledged cost
  (LeanVec-OOD, Panorama Prop. 5.2, TieredQ "Limits").
- SAQ's segment granularity (≥ 64 dims) and DP are driven by SIMD packing; variable bit
  widths per dimension complicate kernels (VAQ and TieredQ both report this).
- Text-embedding spectra: OpenAI-1536 needs ≈ 512 PCA dims for 90% variance (MRQ) —
  decay is real but not steep; expect meaningful but not dramatic gains from allocation
  (SAQ: 2.5–5x error reduction at equal bits).

---

## 9. Novelty check

**Scheme under consideration.** PCA rotation → per-dimension bit allocation by reverse
water-filling → code stored as an embedded/progressive stream ordered by (dimension,
bit-plane) significance → scan reads coarse planes first, maintains *deterministic*
lower/upper bounds on the true distance (stored per-level residual norms + Cauchy–Schwarz /
tail-norm bounds), reads finer planes only for undismissed candidates → supports exact
(certified) top-k as well as approximate search.

### 9.1 What exists, ingredient by ingredient

| Ingredient | Prior art |
|---|---|
| PCA/KLT + variance-driven integer bit allocation for search | VA+-file (2000), Brandt (2010), OPQ_P (2013), VAQ (2022), SAQ (2025), TieredQ (2026), EZPQ (2026) |
| 0 bits for low-variance dims / dimension dropping with a bound on the dropped part | Brandt, MRQ (Chebyshev), SAQ (Chebyshev), O&P theory, CertEx (deterministic residual norm) |
| Bit-prefix (embedded) codes for vectors | E-RaBitQ (1-bit prefix), CAQ/SAQ (any prefix), LVQ-4x8, NTQ (4-bit prefix), DiVA (MSB-first hierarchy), Paimon IVF-RQ (bit-plane storage), bit-plane scan |
| Coarse-first scan, finer data only for survivors | VA-file (2 phases), BOND/PDX (dimension-incremental), Stepwise, E-RaBitQ, SAQ multi-stage, Panorama, FaTRQ, RaBitQ-SSD |
| Deterministic lower *and* upper bounds, exact kNN | VA-file/VA+-file, BOND, Stepwise, DiVA, Panorama (LB), CertEx, bit-plane scan |
| Stored per-level residual norms + Cauchy–Schwarz | Stepwise (per-level tail energies), Panorama (per-level tail energies in PCA basis), CertEx (one residual norm), bit-plane scan (one norm per unread-plane count) |
| Rounding-safe certificates | CertEx, Paimon IVF-RQ, bit-plane scan; need shown by Errpedia |
| Successive-refinability argument for nested codes | NTQ/GINGER (cites Equitz–Cover) |

### 9.2 Closest prior art (ranked)

1. **SAQ** (SIGMOD 2026) — https://arxiv.org/abs/2509.12086. Same skeleton: PCA,
   variance-based bit allocation, bit-prefix-valid codes, multi-stage estimator that starts
   with high-variance segments and prunes against the running k-th distance, reading 1.9–4x
   fewer bits. Differences: bounds are Chebyshev over *dataset* variances (probabilistic and
   distributional, no per-vector certificate); refinement granularity is coarse (≥ 64-dim
   segments; per-segment random rotation destroys within-segment ordering); the bit-prefix
   and segment axes are not unified into one significance order; no exact mode; no upper
   bounds.
2. **Panorama** (arXiv 2510.00566, in Faiss) — PCA + level-major layout + monotonically
   tightening deterministic Cauchy–Schwarz lower bound from stored tail energies; exact at
   ε = 1; relaxed ε for speed; cost provably tied to spectral decay. Differences: refines
   along *dimensions only*; operates on float vectors (or bounds PQ-code distances after
   variance flattening — the opposite of bit allocation); it is a refinement stage, not a
   compressed representation; no bit planes, no rate allocation.
3. **VA+-file** (CIKM 2000) — https://dl.acm.org/doi/pdf/10.1145/354756.354820. KLT + greedy
   bit allocation (integer reverse water-filling) + Lloyd + deterministic per-cell LB/UB +
   exact kNN. The 26-year-old ancestor of "transform-coded codes with certified bounds".
   Differences: a single approximation level and a two-phase algorithm; interval bounds
   only (no norm/Cauchy–Schwarz tightening); designed for ≤ 64–128 d and disk I/O.
4. **Stepwise** (KDD 2011) — https://dl.acm.org/doi/10.1145/2020408.2020607. Multi-level,
   vertically stored transform coefficients, *double* (LB and UB) bounds tightened per level
   using stored partial energies; exact. Differences: Haar wavelets on time series, no
   quantization, no bit planes.
5. **Bit-plane dispersion scan** (2026, personal experiment) —
   https://github.com/oaustegard/experiments/tree/main/bitplane-scan. The bound mechanism of
   the proposal on the bit-plane axis: exact top-K, MSB-first planes, stored per-vector
   per-level centred-residual norms, min(interval, Cauchy–Schwarz), float guard band, prune
   when UB < K-th best LB. Differences: plain int8 with uniform 8 bits, no PCA, no allocation,
   no dimension ordering; not peer reviewed; found that pruning is weak on isotropic data and
   that the popcount kernel can be slower than brute-force `dot4I8`.
6. **Extended RaBitQ** and **Paimon IVF-RQ** — two-level MSB-plane-then-rest scans; the
   former with a probabilistic bound, the latter with a "deterministic reconstruction-error
   bound" relative to the full code.
7. **CertEx/Zarc/Lychee** (2026 preprints) — PCA lower-bounding projection + residual norm
   + rounding certificates → exact kNN at GPU scale; two levels, fp16, no quantization
   hierarchy.
8. **BOND / PDX-BOND**, **DiVA**, **VAQ**, **MRQ**, **NTQ**, **TieredQ ("fine tiers")** —
   each covers one or two ingredients.

### 9.3 What appears unexplored (as of 2026-11-27, to the extent searched)

- **A single embedded stream ordered jointly over (dimension, bit-plane).** All existing
  systems refine along one axis per stage: dimension prefixes (BOND, PDX, Stepwise,
  Panorama, MRQ) or bit prefixes (E-RaBitQ, CAQ, NTQ, bit-plane scan, Paimon). SAQ touches
  both but as two separate mechanisms with coarse segments. No source orders planes by
  significance `λ_i·4^(−p)` (the order in which reverse water-filling activates bits as the
  water level drops) and scans in that order. No EZW/SPIHT/JPEG2000-style treatment of
  embedding vectors for search was found at all.
- **Deterministic two-sided bounds on variable-rate transform-coded vectors with more than
  two levels.** VA+-file has the allocation and the determinism but one level; Panorama and
  Stepwise have many levels and determinism but no quantization; SAQ has levels and
  quantization but probabilistic bounds.
- **Certified exact top-k and approximate top-k from the same compressed stream** with a
  tunable knob (Panorama has the knob but not the compression; E-RaBitQ/SAQ have the
  compression but no exact mode).
- **Analysis of bound tightness vs. rate under reverse water-filling** (e.g. expected
  planes read as a function of spectrum and distance contrast). Panorama has such an
  analysis for dimension truncation only (Prop. 5.1).

### 9.4 Risks the prior art exposes

- **Looseness of deterministic bounds on white residuals** (§7): expect the bit-plane axis
  to prune far less than the dimension axis; the bit-plane scan's 0.82–0.88x on Gaussian data
  and PDX-BOND's weak pruning on OpenAI-1536 are the empirical warnings. A hybrid
  (deterministic certificate + RaBitQ-style probabilistic early exit) is likely necessary to
  be competitive in approximate mode.
- **Kernel cost of plane-at-a-time access**: popcount-per-plane does more ALU work than a
  byte dot product; variable bit widths complicate SIMD (VAQ, TieredQ, SAQ's 64-dim
  granularity). The first stage should be a FastScan-shaped 4-bit-LUT pass.
- **Random access after the first prune**: BOND and PDX stress that skipping pruned vectors
  too early costs more than it saves (PDX's WARMUP/PRUNE phases; Panorama's batched
  level-major layout).
- **PCA dependence**: training data, drift, OOD queries (query energy may sit in low-variance
  document dimensions, which hurts both the allocation and tail bounds; LeanVec-OOD and
  Panorama Prop. 5.2 address this).
- **Novelty is narrow and time-sensitive**: SAQ + Panorama together already cover most of
  the idea, both are in major code bases, and four independent 2026 efforts (NTQ, TieredQ,
  EZPQ, bit-plane scan) are one step away. A contribution claim should be framed as the
  *combination* (joint significance order + deterministic certificates on a
  water-filled code + exact/approximate from one stream), not as any single ingredient.

---

## 10. Source list (primary unless noted)

RaBitQ line
- RaBitQ: https://arxiv.org/abs/2405.12497 · https://github.com/gaoj0017/RaBitQ
- Extended RaBitQ: https://arxiv.org/abs/2409.09913 · https://dl.acm.org/doi/10.1145/3725413
- RaBitQ-Library: https://github.com/VectorDB-NTU/RaBitQ-Library
- Revisiting RaBitQ and TurboQuant: https://arxiv.org/abs/2604.19528
- Author statement (secondary): https://dev.to/gaoj0017/turboquant-and-rabitq-what-the-public-story-gets-wrong-1i00
- Faiss RaBitQ FastScan: https://github.com/facebookresearch/faiss/blob/d81584d5/faiss/IndexRaBitQFastScan.h
- Faiss FastScan wiki: https://github.com/facebookresearch/faiss/wiki/Fast-accumulation-of-PQ-and-AQ-codes-(FastScan)
- Lance NEON kernel: https://github.com/lance-format/lance/pull/6537
- GPU IVF-RaBitQ: https://arxiv.org/abs/2602.23999 · RaBitQ-SSD: https://arxiv.org/abs/2610.02652
- Alon & Klartag: https://ieee-focs.org/FOCS-2017-Papers/3464a639.pdf

Other quantizers
- SAQ: https://arxiv.org/abs/2509.12086 · https://github.com/howarlii/SAQ
- MRQ: https://arxiv.org/abs/2411.06158 · https://www.vldb.org/pvldb/vol19/p1240-yang.pdf
- TurboQuant: https://arxiv.org/abs/2504.19874
- GINGER / NTQ: https://arxiv.org/abs/2611.08306 · https://github.com/google/ginger
- OSQ: https://www.elastic.co/search-labs/blog/scalar-quantization-optimization ·
  https://www.elastic.co/search-labs/blog/optimized-scalar-quantization-elasticsearch ·
  https://www.elastic.co/search-labs/blog/elasticsearch-bbq-osq-vs-turbo ·
  https://github.com/apache/lucene/pull/14078 · https://github.com/elastic/osq_vs_turboquant
- LVQ: https://arxiv.org/abs/2304.04759 · LeanVec: https://arxiv.org/abs/2312.16335 ·
  https://github.com/intel/ScalableVectorSearch
- Anisotropic VQ: https://arxiv.org/abs/1908.10396 · SOAR:
  https://proceedings.neurips.cc/paper_files/paper/2023/file/0973524e02a712af33325d0688ae6f49-Paper-Conference.pdf
- QINCo: https://proceedings.mlr.press/v235/huijben24a.html · QINCo2:
  https://proceedings.iclr.cc/paper_files/paper/2025/hash/d470d6e007a19ff1666386562c77517c-Abstract-Conference.html ·
  https://github.com/facebookresearch/Qinco
- EZPQ: https://arxiv.org/abs/2611.31579 · VQ-bench: https://arxiv.org/abs/2608.11240
- RSLM: https://arxiv.org/abs/2608.30384 · IVF-TQ: https://arxiv.org/abs/2605.17415
- TieredQ (blog): https://seanpedersen.github.io/posts/tieredq/
- VAQ: https://www.paparrizos.org/papers/PaparrizosICDE22.pdf · https://github.com/thedatumorg/VAQ
- MRL: https://arxiv.org/abs/2205.13147
- Binary/int8 rescoring: https://huggingface.co/blog/embedding-quantization ·
  https://www.mixedbread.com/blog/binary-mrl · https://cohere.com/blog/int8-binary-embeddings ·
  https://jina.ai/news/binary-embeddings-all-the-ai-3125-of-the-fat/

Lattice / information theory
- Ordentlich & Polyanskiy: https://arxiv.org/abs/2410.13780
- NestQuant: https://arxiv.org/abs/2502.09720
- Hierarchical nested-lattice LUT decoding: https://arxiv.org/abs/2505.13164
- Brandt 2010: https://iacl.ece.jhu.edu/proceedings/cvpr2010/papers/0557.pdf
- Leech-lattice VQ (LLM): https://arxiv.org/abs/2603.11021 · OctEx: https://arxiv.org/abs/2611.02556

Deterministic bounds / exact search / progressive
- VA-file: https://www.vldb.org/conf/1998/p194.pdf
- VA+-file: https://dl.acm.org/doi/pdf/10.1145/354756.354820
- BOND: https://dl.acm.org/doi/10.1145/564691.564729 (pdf: https://www.cs.uoi.gr/~nikos/sigmod02.pdf)
- Stepwise: https://dl.acm.org/doi/10.1145/2020408.2020607 (pdf: https://www.cs.au.dk/~karras/p1334-kashyap.pdf)
- DiVA: http://www.cs.columbia.edu/~fotis/pubs/papers/diva-cj2015.pdf
- PDX: https://arxiv.org/abs/2503.04422 · https://github.com/cwida/PDX
- Panorama: https://arxiv.org/abs/2510.00566
- CertEx: https://arxiv.org/abs/2610.21325 · Lychee: https://arxiv.org/abs/2610.30697 ·
  Zarc: https://arxiv.org/abs/2611.29252
- PQR-Search: https://arxiv.org/abs/2611.07579
- FaTRQ: https://arxiv.org/abs/2601.09985
- Bit-plane dispersion scan: https://github.com/oaustegard/experiments/tree/main/bitplane-scan
- bitplane-ann: https://github.com/olanokhin/bitplane-ann
- Paimon IVF-RQ: https://paimon.apache.org/docs/vector-index/ivf-rq.html
- Errpedia: https://arxiv.org/abs/2611.22474
- Decision-level theory of low-bit search: https://arxiv.org/abs/2609.09854

Not verified / gaps
- Exact recall/QPS figures from the RaBitQ and E-RaBitQ experiment sections (only abstracts,
  theorems and README read).
- IQ-tree, A-tree, LPC-file details (cited via BOND's related-work section only).
- ADSampling / DDC internals (covered via PDX's summary; a sibling note on pruning should own these).
- MRQ code repository URL; NestQuant code URL; Lucene class names for OSQ.
- Qdrant's "TQ+" (seen only through the TieredQ blog).
- Shaping-gain figures in §4.2 and the vector-Gaussian successive-refinability statement in
  §4.5 are textbook facts recalled from memory.
- The CertEx/Lychee/Zarc/OctEx preprints share a single author and were posted within six
  weeks; no independent replication found.
