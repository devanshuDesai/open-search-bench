# 05 — Cross-domain idea scouting for a bound-driven vector kernel

Date: 2026-11-27. Scope: techniques from outside mainstream ANN (column stores, source coding, IR,
statistics, coding theory, numerical linear algebra, metric indexing, hardware) and whether they have
already been applied to nearest-neighbour search on 768–3072-d cosine/IP embeddings.

Conventions: numbers are the papers' own claims unless stated. **[unverified]** = recalled from
memory or not confirmed against a primary source in this session. "Not found" = searched, nothing
turned up; absence is not proof.

---

## 0. The one fact that shapes everything: deterministic bounds are ~sqrt(D) looser than typical error

For a unit query `q` and a stored approximation `x̂` of `x` with residual `e = x - x̂`:

- Certified (Cauchy–Schwarz): `|<q,x> - <q,x̂>| <= ||q||·||e||`.
- Typical (random direction, what RaBitQ-style bounds exploit): `|<q,e>| ~ ||q||·||e|| / sqrt(D)`.

At D = 768–1536 the certified bound is roughly 28–39x looser than the typical error (my arithmetic,
not from a paper). Consequences:

1. BM25-style *exact* early stopping does not transfer for free. Sparse non-negative queries with a
   few terms make block-max bounds tight; a dense 1000-d query makes every worst-case bound loose.
   Even in sparse retrieval, the exact abc index still visits 626 of 1,080 blocks at k=10 when
   queries have ~44 terms ([abc index preprint](https://pages.di.unipi.it/rossano/assets/pdf/papers/PREPRINT26d.pdf)).
2. Certified pruning still works **per row inside a scan**, provided `||e||` is made small cheaply
   (PCA energy compaction, or 3–4 bits/dim). Evidence: Panorama, CertEx, Tribase, PDX-BOND, FEXIPRO
   below. All report most work pruned with zero recall loss.
3. Certified pruning **across clusters** is weak. Tribase's lossless triangle-inequality pruning
   averages 3.11x over Faiss IVFFlat at recall = 1 (up to 10x). Cross-cluster stopping is where a
   statistical guarantee (conformal) earns its place.

Rule of thumb from the RaBitQ family's reported `<ō,o>` values **[unverified, my estimate]**: relative
residual norm is about 0.6 at 1 bit/dim, ~0.34 at 2, ~0.18 at 3, ~0.09 at 4. So a certified ±0.1
cosine interval costs about 4 bits/dim where a probabilistic one costs 1 bit/dim. Variance-aware bit
allocation after PCA should lower this; measuring that is the cheapest experiment in this note.

---

## 1. Column-store scan techniques

**Idea.** BitWeaving ([Li & Patel, SIGMOD 2013](https://khoury.northeastern.edu/home/pandey/courses/cs7270/fall25/papers/vector/li-sigmod2013.pdf))
stores codes bit-plane-major (VBP) or packed horizontally (HBP) and evaluates predicates on a machine
word of codes at once; with MSB-first planes a comparison is usually decided after a few bits (for a
full 64-code segment, ~12 bits decide almost always; at 10% fill, 8 bits decide 97.5%). ByteSlice
does the same at byte granularity **[unverified]**. Bit-sliced indexes (O'Neil & Quass) add bit-sliced
arithmetic: SUM of two BSIs via XOR/AND/majority per slice, and top-k directly on slices
([BSI arithmetic](https://dl.acm.org/doi/pdf/10.1145/375663.375669)).

**Prior ANN/kNN applications.**

- Guzun & Canahuate: BSI top-k "one order of magnitude faster" than the Sequential Top-k Algorithm,
  index 60x smaller than sorted lists ([TLDKS 2014](https://link.springer.com/chapter/10.1007/978-3-662-45714-6_2));
  kNN over BSI with Manhattan/Hamming and query-dependent equi-depth quantization (QED), distributed
  ([PMC5946695](https://pmc.ncbi.nlm.nih.gov/articles/PMC5946695/), [PMC7453591](https://pmc.ncbi.nlm.nih.gov/articles/PMC7453591/)).
  Baselines are sequential scan and Spark-era systems, not SIMD ANN. No cosine/IP, no 768-d embeddings.
- **ANSMET** ([ISCA 2025](https://dl.acm.org/doi/10.1145/3695053.3731013)) is the closest thing to
  "distance < threshold as an MSB-first predicate": partial-dimension *and* partial-bit lower bounds
  with a sampled per-dataset bit-fetch schedule, lossless. But it is near-memory hardware: 5.26x from
  NDP plus 1.52x from hybrid early termination. Dimension-only early termination gave 5.9% and fails
  for IP because unfetched dims can be negative. Useful observation: top bits are low-entropy, most
  terminations happen in the middle bits.
- **BitNN** ([ISCA 2024](https://dl.acm.org/doi/abs/10.1109/ISCA59077.2024.00095)): bit-serial kNN
  with early termination for 3-d point clouds, up to 6.6x, hardware.
- **ClickHouse QBit** ([blog](https://clickhouse.com/blog/qbit-vector-search), [PR 87922](https://github.com/ClickHouse/ClickHouse/pull/87922)):
  float bit-planes stored as separate columns, precision chosen at query time. It un-transposes then
  calls a normal distance kernel: no bit-sliced arithmetic, no bounds, O(n). A third-party test on
  128-d data: 16 planes = 1.43x faster, 56% of I/O, same recall; 32 planes is 21% *slower* than plain
  arrays ([notes](https://clickhouse.litkhai.dev/en/articles/feature/clickhouse-26-2-qbit/)).
- **PDX** ([SIGMOD 2025](https://arxiv.org/html/2503.04422)): dimension-major blocks of 64 vectors,
  the PAX analogue. ~40% faster than horizontal SIMD kernels with auto-vectorized scalar code;
  restores ADSampling/BSA to 2–7x; 5.3x over Faiss IVF_FLAT on high-d; PDX-BOND is exact. Later
  layout: first 25% of dims vertical, rest in 64-dim sub-vectors; 8-bit variant grouped by 4 dims for
  SDOT/VPDPBUSD; 1-bit variant by bytes; two-level IVF gives 2–13x over Faiss, sub-ms on 1M x 1536-d
  ([blog](https://www.lkuffo.com/sub-milisecond-similarity-search-with-pdx/)). The query rotation
  became their bottleneck.
- RaBitQ computes the 1-bit inner product against a 4-bit query as weighted popcounts per query
  bit-plane; GPU IVF-RaBitQ calls it "bitwise decomposition" ([PVLDB 19](https://www.vldb.org/pvldb/vol19/p3454-shi.pdf)).
  Pelorus uses a 3-to-2 carry-save AVX2 kernel on 2-bit sign-magnitude planes ([arXiv 2611.22159](https://arxiv.org/abs/2611.22159)).
  That is bit-slicing along the query/precision axis per vector, not across rows.

**Has anyone evaluated "distance < threshold" as a bit-sliced predicate over quantized vectors in
software?** Not found for CPU embeddings search. Only ANSMET/BitNN (hardware) and Guzun (L1/Hamming, old baselines).

**Assessment.** Pure BSI arithmetic is the wrong tool for a weighted sum over 1000 dims: each
(dim, bit) plane needs a multi-bit add into a bit-sliced accumulator, roughly 150 word-ops per row at
D=1024, B=4 versus ~16 register ops per row for 1-bit FastScan (my estimate). What transfers is the
**layout and the early-pruning schedule**, not the adders: store code bit-planes MSB-first, compute
each plane with an in-register LUT, stop when the bound decides.

**New combination.** Plane-major codes where plane `p` is a 1-bit-per-dim code grouped 4 dims per
nibble. For uniform offset-binary codes the per-nibble LUT for plane `p` is the plane-0 LUT scaled by
`2^-p`, so one set of D/4 16-entry tables serves all planes. Cost per plane = one 1-bit FastScan pass;
full 4-bit precision costs the same as a per-coordinate 4-bit LUT scan, but most rows stop after
plane 1–2. I did not find this shared-LUT, plane-progressive kernel published **[novelty unverified]**.

---

## 2. Embedded / progressive coding

**Idea.** EZW, SPIHT and JPEG2000 emit bit-planes of transform coefficients most-significant first so
any prefix decodes to the best reconstruction at that rate; successive-refinement theory says a
Gaussian source loses nothing by being coded in stages; reverse water-filling gives component `i`
rate `max(0, ½·log2(σ_i²/θ))`, i.e. zero bits below the water level.

**Prior ANN applications.**

- Transform coding for ANN is old: PCA then `b_i ∝ log2 σ_i`, dropping zero-bit components
  ([Brandt, CVPR 2010](https://iacl.ece.jhu.edu/proceedings/cvpr2010/papers/0557.pdf);
  [Optimized TC, BMVC 2014](https://bmva-archive.org.uk/bmvc/2014/files/paper001.pdf)).
- **SAQ** ([SIGMOD 2026, arXiv 2509.12086](https://arxiv.org/html/2509.12086)): PCA, then dynamic
  programming over 64-dim segments to allocate bits by variance (error model `∝ 2^-B · Σσ_i²`); its
  CAQ codes have the **prefix property** (first `b` of `B` bits is a valid `b`-bit code, error close
  to a native `b`-bit code), enabling 1 → 2 → 8-bit refinement; a multi-stage estimator prunes with a
  Chebyshev bound on unscanned segments; "average bit access smaller than the dimension". Shipped in
  VSAG ([docs](https://vsag.io/docs/en/quantization/saq.html)). Bounds are probabilistic.
- Extended RaBitQ: only the 1-bit prefix is a valid code; 1-bit bound then full ex-code (as described
  in the SAQ paper). RaBitQ-SSD keeps a code prefix in memory ([arXiv 2610.02652](https://arxiv.org/html/2610.02652)).
- **TieredQ** ([blog, Nov 2026](https://seanpedersen.github.io/posts/tieredq/)): PCA + greedy 0–12
  bits/dim; 36–52% less storage than RaBitQ / Qdrant TurboQuant at Recall@10 = 0.95 on OpenAI-1536,
  Gemini-768, MS MARCO-1024; not always faster. Single-author blog, flat search only.
- **Panorama** (§6) is successive refinement along the dimension axis.
- Matryoshka embeddings / AdANNS are the learned analogue (prefix dims) **[unverified]**; CSR (§3)
  argues sparse codes beat Matryoshka truncation.
- EZW/SPIHT zerotrees, JPEG2000 context coding: not found applied to similarity search.

**Assessment.** High promise, partly harvested (SAQ, TieredQ). The zerotree idea (one symbol saying
"this whole subtree is insignificant at this plane") maps to "this 64-dim tail segment is all-zero at
this plane for this 64-row block", which is free compression and a free skip after water-filling.
The unharvested part is combining embedded codes with **certified** bounds and a plane-major layout.

**New combination.** Store, per row and per refinement level, the exact residual norm `ρ_b(x)`
(rounded up to a byte). Then `<q,x> ∈ <q,x̂_b> ± ||q||·ρ_b(x)` is a deterministic interval that
tightens per plane: an embedded code with a built-in certificate.

---

## 3. IR dynamic pruning carried to dense vectors

**Idea.** WAND/MaxScore keep per-term score upper bounds and skip documents that cannot beat the
k-th score; block-max variants keep per-block maxima; BMP ([arXiv 2405.01117](https://arxiv.org/html/2405.01117))
sums block maxima for all blocks, visits blocks in decreasing bound order and stops safely, with an
`α` knob for approximate stopping.

**Prior art on dense or general vectors.**

- [Bruch et al., "Bridging Dense and Sparse MIPS" (TOIS 2024)](https://dl.acm.org/doi/10.1145/3665324):
  WAND/MaxScore need non-negativity, sparse queries and Zipfian lists; on general real-valued vectors
  coordinate bounds go uniform and pruning dies. Their reframing: **IVF clustering is dynamic
  pruning**. A clustered inverted index reached top-10 accuracy 0.94 scanning ~10% of postings on SPLADE.
- **FEXIPRO** ([SIGMOD 2017](https://lihui.info/doc/SIGMOD17.pdf)) is MaxScore for dense exact MIPS:
  SVD so leading dims carry most of the product, an integer-arithmetic upper bound, incremental
  pruning with Cauchy–Schwarz on the tail, and a reduction to non-negative values. Built for
  recommender factors (tens to hundreds of dims). Speedup figures not re-read **[unverified]**.
- **Seismic** ([SIGIR 2024](https://ceur-ws.org/Vol-3802/paper17.pdf)): inverted lists statically
  pruned, split into geometrically coherent blocks, each with a per-coordinate-max summary quantized
  to a byte; block entered if summary score > heap_factor x threshold. 2.6–21.6x faster than the
  BigANN-2023 sparse-track winners; ~2,198 docs evaluated vs ~40,000 for a graph at 97% accuracy.
  A 2026 variant replaces summaries with a medoid, giving up the upper bound ([arXiv 2610.12300](https://arxiv.org/abs/2610.12300)).
- **SINDI** ([arXiv 2509.08395](https://arxiv.org/abs/2509.08395), in VSAG): value-storing inverted
  lists, SIMD batched products, no forward-index random access; 4.2–26.4x single-thread QPS over
  Seismic and PyANNS at Recall@50 > 99% on MS MARCO. kANNolo is the same group's HNSW engine
  ([SISAP 2026](https://link.springer.com/chapter/10.1007/978-3-032-42224-8_36)).
- **abc index** (2026 preprint): exact learned-sparse retrieval with BMP-order blocks of 8,192 docs,
  byte maxima per 1,024-doc sub-block, MaxScore redone per block; the per-block split gives 3.0x over
  block pruning alone. Closest relative of the team's BM25 kernel.
- **Dense → sparse.** CSR ([ICML 2025](https://arxiv.org/html/2503.01776)): TopK sparse autoencoder
  plus contrastive loss on frozen embeddings, k = 8–256 active of h = 4d (16,384 in timing runs);
  "61x speedup at matched performance" vs 4096-d NV-Embed-V2, but that is **GPU sparse matmul time**,
  not an index, and not recall of the dense neighbours. CL-SR ([arXiv 2506.00041](https://arxiv.org/abs/2506.00041)):
  SAE latents in an inverted index, MS MARCO MRR@10 0.343–0.368 with 23–65 latents/passage. SSR
  ([arXiv 2605.30120](https://arxiv.org/abs/2605.30120)): SAE codes for multi-vector retrieval with
  block upper bounds, sub-20 ms. Negative data point: [Lin & Teofili 2023](https://arxiv.org/abs/2312.01556)
  found inverted-index search of dense representations (LSH "fake words") impractically slow vs HNSW.
- A head-to-head of "SAE codes + Seismic-class engine" vs "HNSW/IVF on the original dense vectors"
  measured by recall of the true dense neighbours: not found.

**Assessment.** Block-max in raw coordinates is hopeless at 768-d (a per-dim bounding box over 64
rows is looser than Cauchy–Schwarz once more than a handful of dims are involved). The transferable
pieces are (a) MaxScore's essential/non-essential split = PCA head vs tail, already Panorama/FEXIPRO;
(b) BMP's bound-ordered visiting with an `α` slack = IVF probing with a calibrated stopping rule;
(c) dense → sparse so the existing BM25 kernel can be reused.

**New combination.** Non-negative TopK-SAE codes satisfy exactly the assumptions block-max needs.
Feed them to the existing BM25 block-max kernel as a first stage, then certified dense re-rank.
Back-of-envelope: k = 32, h = 16,384 gives posting lists of N/512; 32 query latents touch ~N/16
postings before pruning, so it must prune hard to beat an IVF probing 1–2% of rows with 1-bit codes.

---

## 4. Statistics: sequential tests, bandits, conformal

**Idea.** Treat each candidate as a hypothesis "distance <= threshold" and sample coordinates until
it can be rejected; or treat candidates as bandit arms; or calibrate a stopping rule on held-out
queries so recall is guaranteed without distributional assumptions.

**Prior art.**

- **ADSampling** (random rotation, test every Δd dims with fixed ε0), **BSA** (PCA + learned error
  quantiles), **DADE** ([PVLDB 18(3)](https://www.vldb.org/pvldb/vol18/p812-zheng.pdf): PCA, unbiased
  estimator, empirical-quantile test at significance ~0.1), **DDC** (linear classifiers per (k, d))
  — summarized in [arXiv 2604.02801](https://www.arxiv.org/pdf/2604.02801). PDX reports ADSampling
  prunes 96% of dimension values on GIST and that on horizontal layouts these methods can *lose* to
  plain SIMD scans. None applies an anytime-valid correction across the repeated tests; ε0 is tuned.
- **BanditMIPS** ([ICML 2024, PMLR 235](https://proceedings.mlr.press/v235/tiwari24a.html)):
  successive elimination with union-bound confidence intervals, complexity O(1) in d under a
  gap assumption, worst case O(d) when gaps shrink with d (i.i.d. coordinates). My arithmetic for
  normalized embeddings after rotation: per-coordinate SNR equals the cosine gap, so the bound needs
  ~`16·log(n/δ)/gap²` ≈ 2,500 coordinates at gap 0.3 — more than d. Rigorous bandit CIs do not pay at
  d ≈ 1000; BoundedME not re-read **[unverified]**.
- **ConANN** ([PVLDB 19(1), 2025](https://www.vldb.org/pvldb/vol19/p29-horchidan.pdf)): conformal
  risk control picks the number of IVF clusters per query; worst-case FNR deviation within 0.03
  percentage points of target, sometimes fewer probes than fixed nprobe, integrated in Faiss.
  Guarantee is marginal over queries, not per query, and assumes calibration queries are exchangeable
  with production queries. DARTH/DARTH+ and Quake give learned or geometric recall targets
  ([list](https://github.com/MChatzakis/ann-declarative-recall-papers)).
- Conformal calibration of the *intra-scan* pruning slack (ADSampling ε0, Panorama ε, Seismic
  heap_factor, BMP α): not found. BSA's learned quantiles and DDC's classifiers are close in spirit.

**Assessment.** Sequential tests are already the mainstream of "distance comparison operations".
The under-used piece is conformal risk control as the principled way to set every hand-tuned slack.

**New combination.** Certified bounds inside each scanned list; one conformally calibrated scalar for
the cross-list stopping rule, using the geometric quantity an IR engine would use — (k-th score so
far) / (optimistic score of the next cluster) — as the conformity score.

---

## 5. Coding theory and lattices

| Technique | Idea | ANN prior art and numbers | Promise at 768–1536-d, 1 core |
|---|---|---|---|
| Nested lattices (E8/Gosset, Voronoi codes) | Quantize 8-d blocks to a lattice, store the coset mod qΛ; shaping gain over cubes | [NestQuant, ICML 2025](https://proceedings.mlr.press/v267/savkin25a.html): 4-bit Llama-3-8B perplexity 6.6 vs 7.3 (SpinQuant); E8 normalized second moment 0.0717 vs 0.0833 cubic ([thesis](https://people.lids.mit.edu/yp/homepage/data/theses/2025_MEng_Savkin.pdf)). [Kaplan & Ordentlich 2025](https://arxiv.org/abs/2505.13164): M-layer hierarchical nested lattice with LUT inner products of size `2^(2dR/M)`, names ANN as a use case, no ANN experiments. [Ordentlich & Polyanskiy](https://arxiv.org/html/2410.13780v3): optimal for inner-product distortion. An [E8 Rust crate](https://docs.rs/embedvec/latest/src/embedvec/e8.rs.html) exists; no benchmarks found. | Modest: E8 buys ≤0.65 dB (~14% MSE, ~7% in `||e||`). Interesting because layers are an embedded code decodable by small LUTs. |
| Spherical codes, cross-polytope LSH | Partition the sphere with structured codes; FHT makes hashing fast | [Laarhoven 2019](https://arxiv.org/abs/1907.04628) (theory); FALCONN; [Falconn++ (NeurIPS 2022)](https://proceedings.neurips.cc/paper_files/paper/2022/hash/ca2963d1cfb25e93362e86fb427a9524-Abstract-Conference.html) "competitive with HNSW" at high recall, authors note little engineering | Low. Hash-table candidate generation is not bound-driven; random access. |
| Polar codes | List decoding as multi-probe in a high-dim Hamming latent space | [PCNN, ICLR 2023](https://iclr.cc/virtual/2023/poster/11856): beats classic hash clustering with one table; no comparison to graphs in the abstract | Low–medium, only as a cluster-selection trick |
| Group testing | Random groups + distance-sensitive Bloom filters; intersect positive groups | [FLINNG, NeurIPS 2021](https://proceedings.neurips.cc/paper_files/paper/2021/file/5248e5118c84beea359b6ea385393661-Paper.pdf): up to 10x query speedup vs HNSW/Faiss on very high-dim tasks; authors state it needs neighbours above a high similarity threshold | Low for top-k on text embeddings |
| Bloom/fly hashing | Sparse expansive binary codes | [BioHash, ICML 2020](https://proceedings.mlr.press/v119/ryali20a.html); BioVSS not confirmed **[unverified]** | Low; sparse expansion is better served by SAE codes (§3) |
| Multi-index hashing | Pigeonhole over code substrings gives exact Hamming kNN | [Norouzi et al.](https://github.com/norouzi/mih/): sublinear for uniform 64–256-bit codes; degrades on non-uniform codes and long codes with large radius, where it loses to linear scan ([DOMIH](https://doi.org/10.3837/tiis.2015.07.015)) | Low. A 768+ bit sign code needs a radius in the hundreds; popcount scan wins. |
| LDPC | — | Not found for ANN | — |

**New combination.** Use D4 (q = 2, 16 codewords per 4 dims) or E8 nested-lattice *layers* as the
planes of §1: each layer is a FastScan-native symbol, successive layers refine, and the shaping gain
shrinks `||e||`, which directly tightens certified bounds at equal bits. Expected gain is small
(0.37 dB for D4, 0.65 dB for E8); it is the most speculative item here.

---

## 6. Numerical linear algebra / signal processing

- **Fast rotations.** RaBitQ-Library's default rotator is 4 rounds of random signs + FHT, with a
  fixed-angle Givens ("Kac walk") step for non-power-of-two dims: O(D log D) time, 4D bits of state
  ([docs](https://vectordb-ntu.github.io/RaBitQ-Library/rabitq/rotator/)). Adopted by Lance
  ([PR 6024](https://github.com/lance-format/lance/pull/6024): "query 93% faster, indexing 5.4x
  faster", no recall loss, their claim), Zvec, GPU IVF-RaBitQ. Data-oblivious, so no energy compaction.
- **Energy compaction.** [Panorama (arXiv 2510.00566)](https://arxiv.org/abs/2510.00566): learned
  orthogonal transform (Cayley map, PCA warm start) trained so tail energy decays exponentially;
  level-wise Cauchy–Schwarz bounds; exact at ε = 1. Processes ~8% of features on OpenAI Ada-1536 and
  Large-3072; IVFFlat 2–40x, IVFPQ 2–30x, HNSW up to 4x; merged in Faiss as IndexIVFFlatPanorama.
  They state DCT and Haar wavelets give limited compaction on embeddings, since coordinates have no
  locality. So "wavelets over PCA-ordered coordinates" has no basis: after PCA, coordinates are
  decorrelated and ordered, and there is nothing left for a wavelet to exploit.
- **Reduced-rank regression.** [LoRANN (NeurIPS 2024)](https://proceedings.neurips.cc/paper_files/paper/2024/file/b939da3932e88ded5e9b08026e35069d-Paper-Conference.pdf):
  per-cluster rank-32 regression of exact inner products, 8-bit, two small matrix products; beats
  IVF-PQ at 4–8x less memory, competitive with graphs below ~90% recall@100. No bounds.
- **Data-oblivious scalar quantization.** [TurboQuant (ICLR 2026)](https://proceedings.iclr.cc/paper_files/paper/2026/file/5c802ef38ab6e366c2ea06eee554c088-Paper-Conference.pdf)
  claims distortion within ~2.7x of the lower bound; the RaBitQ authors dispute the comparison and
  measure RaBitQ ahead ([arXiv 2604.19528](https://arxiv.org/abs/2604.19528)).
- Randomized SVD / streaming PCA: standard for fitting the transform; tensor sketches for ANN: not searched in depth.

**Assessment.** High promise and mostly known. The gap is cost: a dense D x D PCA rotation is ~2.4M
multiply-adds per query at D = 1536, which PDX already found to dominate sub-millisecond queries.

**New combination.** Dense PCA only for the head (`m x D`, m ≈ 128–256), FHT/Kac on the orthogonal
complement: O(mD + D log D). Head gets water-filled bits and exact-ish coordinates; tail gets a norm
(for Cauchy–Schwarz) and optionally 1-bit codes whose error really is isotropic. MRQ is reportedly
close to this (PCA head + RaBitQ + residual norms) **[unverified]**.

---

## 7. Geometry / metric indexing

- **Pivots and triangle inequality.** Useless raw in high-d (distance concentration).
  [TRIM (arXiv 2508.17828)](https://arxiv.org/abs/2508.17828) uses optimized landmarks and a
  *relaxed* bound: up to +90% on graphs, +200% on quantization methods, 99% pruning ratio — approximate.
  [Tribase (SIGMOD 2025)](https://madsys.cs.tsinghua.edu.cn/publication/tribase-a-vector-data-query-engine-for-reliable-and-lossless-pruning-compression-using-triangle-inequalities/SIGMOD25-xu.pdf)
  is lossless: centre-distance, sub-cluster-neighbour distance and angle (cosine-rule) pruning inside
  IVF; up to 10x, 99.4% pruning ratio, 3.11x average at recall = 1, <= 1.76x memory.
- **Exact cluster bounds.** [Ramaswamy & Rose](https://scl.ece.ucsb.edu/sites/scl.ece.ucsb.edu/files/publications/b10_1_0.pdf):
  separating-hyperplane (Voronoi) lower bounds, clusters visited in bound order, guaranteed exact;
  up to 100x fewer random I/Os than VA-file — on pre-embedding-era data.
- **Certified exclusion.** [CertEx (arXiv 2610.21325)](https://arxiv.org/abs/2610.21325): keep m PCA
  coordinates plus the residual norm as an (m+1)-th coordinate, which lower-bounds distance; store in
  fp16 with four certificate coordinates that absorb rounding; threshold from sampled anchors; exact
  for every query at 7.1–18.0x the fastest cuVS exhaustive search on one H100. [Lychee](https://arxiv.org/abs/2610.30697)
  applies it to probed IVF lists; [Zarc](https://arxiv.org/abs/2611.29252) answers 10,000 exact
  queries over 1B vectors in 1.1 s on four H100s. All GPU, single author, Oct–Nov 2026 preprints. **This is
  the nearest existing design to "the vector analogue of an exact BM25 kernel"; no CPU version found.**
- **Space-filling curves, learned indexes.** [HD-Index](http://www.vldb.org/pvldb/vol11/p906-arora.pdf)
  (Hilbert keys + reference distances + Ptolemaic bounds) is 100–3000x slower than HNSW in its own
  table. [LIMS](https://arxiv.org/abs/2204.10028) is exact but low-dim; a [VLDBJ 2025 survey](https://link.springer.com/article/10.1007/s00778-024-00893-6)
  finds learned multi-dimensional indexes do not beat classical ones for kNN, least of all in high
  dimensions. LIDER not re-read **[unverified]**.
- **Hyperbolic.** Pelorus (above) is for natively hyperbolic embeddings; not relevant to cosine text embeddings.

**Assessment.** Pivot tables, permutation indexes, M-trees, curves and learned indexes: low promise.
Residual-norm lifting (CertEx/Panorama/FEXIPRO) is the geometric tool that survives high dimension.
Spherical-cap/Voronoi cluster bounds are valid but too loose to stop early; use them to *order*
clusters and as a conformity score (§4).

---

## 8. Systems / hardware

- **In-register lookup.** Quick ADC: 4–6x over cache-resident ADC ([repo](https://github.com/technicolor-research/quick-adc));
  Bolt/MADDNESS same primitive **[numbers unverified]**. NEON: two `vqtbl1q_u8` emulate one AVX2
  `pshufb`, 10x over naive PQ on Graviton2 ([arXiv 2203.02505](https://arxiv.org/abs/2203.02505));
  Lance's NEON 4-bit LUT kernel is 16x over scalar on an M4 Pro, 200 ns per 32 x 1536-d
  ([PR 6537](https://github.com/lance-format/lance/pull/6537)).
- **Apple Silicon features** ([sysreg tables](https://github.com/lelegard/arm-cpusysregs/blob/main/docs/apple-m1-features.md)):
  DotProd on all M-series; BF16 and I8MM absent on M1, present on M2/M3; SME and SME2 arrive with M4
  (512-bit streaming vector length); no non-streaming SVE on M4. I8MM on M4 is reported inconsistently
  (that table says no; an [M4 Pro sysctl dump](https://qiita.com/zacky1972/items/69fd802fd41ae4d7d469)
  says yes) — check `sysctl hw.optional.arm` on the target machine.
- **SME caveats.** On an M4 P-core: NEON FMLA 107 GFLOPS, streaming-SVE FMLA only 31, SME outer
  product 2008 ([Hello SME](https://tnzr.org/sme/micro.html)). So SME helps batched many-vs-many
  kernels (binary outer-product Hamming ~10x a NEON kernel per [NumKong](https://ashvardanian.com/posts/numkong/)),
  not one-query scans; entering/leaving streaming mode is not free and NEON code cannot be mixed in.
  Default to NEON `tbl` + SDOT/UDOT.
- **Layouts.** PDX: 64 vectors per block is best on NEON, AVX2 and AVX-512.
- **Cache behaviour.** HNSW construction shows ~19–26% L1 miss rates, cut to ~5–8% by compact codes
  ([Flash](https://arxiv.org/abs/2502.18113)); a B+-tree-of-leaves layout cut L1 misses 19% for +21%
  QPS ([B+ANN](https://arxiv.org/html/2511.15557)). Scans are bandwidth-bound and hardware-prefetch
  friendly, which is the structural advantage of a segment/scan kernel on one core.
- **JIT.** No paper or system found that JIT-compiles distance or ADC kernels **[absence unverified]**.
  PostgreSQL's LLVM JIT covers expression evaluation and tuple deforming, not index access methods
  **[unverified]**. LUT kernels are data-specialized already (the tables are the "compiled query").
  Low priority.

---

## 9. Other 2025–2026 findings

- CertEx / Lychee / Zarc (§7): certified exact search by low-precision proofs. Most relevant surprise.
- Panorama in Faiss (§6); SAQ in VSAG (§2); SINDI in VSAG (§3): the bound-driven and
  variance-aware ideas are moving into libraries now.
- [QuIVer](https://arxiv.deeppaper.ai/papers/2605.02171v2): graph built and navigated entirely in a
  2-bit sign-magnitude space, 2.5–4.9x multi-threaded throughput over DiskANN/hnswlib/Faiss-HNSW on
  Cohere-1M at matched recall; works only on "cosine-native, low effective dimensionality" data.
- [ByteX (arXiv 2608.30607)](http://arxiv.org/pdf/2608.30607): symmetric RaBitQ so construction and
  merge never touch raw vectors; IVF for medium segments, graph for large; 1-bit popcount stage then
  FastScan refinement. A production segment architecture worth reading for the merge story.
- [Spherical transform for MIPS graphs (2026)](https://doi.org/10.1145/3799682.3839984): HNSW fails
  on attention-derived embeddings until data are mapped to the unit sphere — a reminder that
  cosine-normalized input should be a stated assumption of the kernel.
- Physics/biology-inspired: [Mycelium-Index](https://arxiv.org/abs/2604.11274) reports that every
  geometric repair heuristic failed in high-d and only topological ones worked (SIFT-1M only).
  [Holo-NN](https://arxiv.org/abs/2610.33224) (compressive sensing) targets private search, not CPU speed.
  Nothing topological or algebraic with a verified CPU win found.

---

## Ranked shortlist: 5 under-explored combinations

### 1. Certified progressive bit-plane scan

BitWeaving/V layout x embedded codes x FastScan x Cauchy–Schwarz certificates.

- **What.** PCA-ordered, variance-allocated uniform codes with the prefix property, stored
  plane-major in 32/64-row blocks, 4 dims per nibble. One shared set of 16-entry LUTs scores every
  plane via `tbl`/`pshufb` (plane `p` scaled by `2^-p`). Per row and level, a byte holding the
  rounded-up residual norm. Prune when `score_b + ||q||·ρ_b < θ`; skip the block's remaining planes
  when all rows are pruned; survivors get exact re-rank. LUT rounding gets its own certificate term,
  as CertEx does for fp16.
- **Why it might win.** Exact results over whatever is scanned, with precision as a scan-depth knob;
  purely sequential, mmap-friendly, NEON-native. Swapping the bound term for `ε·ρ/sqrt(D)` gives the
  probabilistic 1-bit mode from the same kernel.
- **Cheapest test.** Offline, NumPy, 100k–1M real embeddings, no kernel: for average budgets of
  1/2/3/4 bits/dim compute `ρ_b(x)` and, using the true k-th score per query, the fraction of rows
  excluded by the certified bound vs a RaBitQ-style bound, and mean planes read per row. If certified
  exclusion needs > ~3 planes on average, keep only the probabilistic mode.
- **Closest prior art.** ANSMET (hardware, lossless partial-bit), SAQ/CAQ and Extended RaBitQ
  (probabilistic), CertEx/Lychee (certified, PCA-only, GPU), ClickHouse QBit (bit-plane storage, no
  bounds), FEXIPRO (integer bound), PDX (layout).

### 2. Certified within lists, conformal across lists

- **What.** Rows that are scanned are pruned only by certified bounds; the decision to stop visiting
  further clusters/segments uses one threshold calibrated by conformal risk control on the ratio
  (current k-th score) / (optimistic bound of the next cluster) — the IR `α` / heap_factor, calibrated
  instead of hand-tuned.
- **Why.** Cross-cluster geometric bounds are too loose to stop exactly (Tribase: 3.11x at recall 1),
  but they rank clusters well. This yields a precise contract: exact over the visited set, plus a
  distribution-free marginal recall guarantee for the unvisited set. Note the guarantee is marginal
  and needs calibration queries exchangeable with production ones.
- **Cheapest test.** On any existing IVF over one corpus, log per query the cluster-rank trajectory of
  the k-th score and centroid scores; calibrate on ~1–2k queries; measure held-out FNR vs target and
  clusters probed vs fixed nprobe and vs ConANN's score.
- **Closest prior art.** ConANN, DARTH/DARTH+, Quake, BMP `α`, Seismic heap_factor, Lychee.

### 3. PCA-head + FHT/Kac-tail transform with water-filled bits

- **What.** Dense PCA for the top m ≈ 128–256 directions, structured random rotation on the
  complement; bits allocated by variance (zero bits below the water level); the tail carries only a
  norm for the certified bound, or 1-bit codes. Per 64-row block, store the max tail norm per level
  for a one-compare block skip (the block-max analogue).
- **Why.** Removes the O(D²) query rotation PDX identified as its bottleneck while keeping most of
  Panorama's compaction; variance-aware allocation is where TieredQ's 36–52% storage saving and SAQ's
  gains come from; smaller `||e||` at equal bits directly tightens idea 1.
- **Cheapest test.** Offline: PCA spectrum and tail-energy curves for 2–3 embedding models; Panorama
  pruning depth for m in {64, 128, 256} + FHT tail vs full PCA; time both rotations.
- **Closest prior art.** Panorama, SAQ, TieredQ, MRQ, FEXIPRO, DADE/BSA, Brandt 2010, RaBitQ FhtKac.

### 4. SAE sparse codes of dense embeddings through the existing BM25 block-max kernel

- **What.** Train a TopK sparse autoencoder (k ≈ 32, h ≈ 4–16x d) per embedding model; index the
  non-negative codes with the existing exact BM25 kernel; certified dense re-rank of the candidates.
- **Why.** Reuses built infrastructure; non-negative sparse codes satisfy block-max assumptions that
  raw dense vectors violate; Seismic/SINDI show how fast sparse MIPS gets; hybrid lexical+semantic
  queries would share one kernel.
- **Risks.** Recall of the *dense* top-k through SAE codes is unmeasured in the literature; needs
  training per model; ~N/16 postings touched before pruning; Lin & Teofili's negative result.
- **Cheapest test.** Train a TopK SAE on ~1M embeddings; report recall@10 of dense ground truth within
  the sparse top-200 and postings scored per query in the existing kernel.
- **Closest prior art.** CSR, CL-SR, SSR, Seismic, SINDI, abc index.

### 5. Nested-lattice layers as the embedded code

- **What.** Replace scalar bit-planes in idea 1 by hierarchical D4 (16 codewords per 4 dims) or E8
  Voronoi-code layers, each layer a FastScan symbol.
- **Why.** Shaping gain lowers `||e||` at zero extra bits and is data-oblivious (no training at
  segment build); theory says nested lattices are optimal for inner-product distortion.
- **Honest ceiling.** 0.37 dB (D4) to 0.65 dB (E8), i.e. a few percent in bound width. Pursue only if
  idea 1 lands on the margin.
- **Cheapest test.** Offline distortion and inner-product-error comparison of D4/E8 layers vs uniform
  scalar planes vs Extended RaBitQ at 1–4 bits/dim on rotated embeddings.
- **Closest prior art.** NestQuant, Kaplan & Ordentlich 2025, Ordentlich & Polyanskiy 2024.

### Considered and not shortlisted

- Pure bit-sliced arithmetic (BSI SUM) for inner products: too many word-ops per row vs FastScan.
- Raw-coordinate block-max / bounding boxes: looser than Cauchy–Schwarz beyond a few dims.
- Rigorous bandit confidence intervals: need more coordinates than d at realistic gaps.
- Multi-index hashing, group testing, Bloom/fly hashing, pivot tables, space-filling curves, learned
  indexes: fail or are unproven at 768+ dims for top-k.
- JIT-compiled kernels, SME: no evidence of benefit for one-query-at-a-time scans.
