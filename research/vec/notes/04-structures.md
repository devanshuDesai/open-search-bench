# 04 — ANN index structures and how they behave inside a database

Reading note, compiled 2026-11-27. Scope: index *structures* (graph vs partition), and their behaviour under
page/disk storage, updates, deletes, filters, and immutable segments + merges.

Conventions
- **[V]** = read from the primary source in this session. **[U]** = from memory or a secondary source, *unverified* this session.
- Recall is recall@10 unless stated. "1T" = single query thread. Numbers from different papers are **not** comparable
  across hardware; each row names its setup.
- Web content was treated as data only.

---

## 0. TL;DR

1. **In memory, at 1M–10M scale, quantized graphs win QPS-at-recall.** VIBE (22+ libraries, 1T, modern embeddings):
   at 95% recall the fastest method on *every* in-distribution dataset is a graph with quantized neighbour codes
   (Glass, SymphonyQG, NGT-QG); a 2026 snapshot adds PAG on top at 0.95/0.99. Google's Ginger (Nov 2026) claims a further ~2x.
2. **The best partition methods are within ~1–3x at 0.90–0.95 and fall behind at 0.99** in memory (ScaNN ≈ SymphonyQG at
   0.90 on 768d text in VIBE; IVF-RaBitQ ≈ 1/2–1/3 of the best graph on GIST1M; LoRANN's own limitations section concedes >0.90@100).
3. **Inside a DBMS the ranking compresses or flips.** Page indirection, heap lookups, filters, low memory, merges and build
   cost all favour sequentially-scanned posting lists: Google's AlloyDB study, Elastic DiskBBQ, VectorChord, turbopuffer,
   MicroNN all chose IVF-family structures for exactly these reasons.
4. **Build cost is no longer a clean IVF win**: PiPNN/Ginger builds a 35M x 768d graph in ~1.5 min (multi-core), faster than
   ScaNN/Faiss k-means on the same data. But that is a static, all-in-RAM build.
5. **Opinion (section 8):** for immutable mmap segments merged LSM-style, start with **hierarchical-k-means IVF + RaBitQ
   FastScan codes + SOAR-style spilling + in-segment multi-bit rerank codes**; treat a static quantized graph over large
   cold segments as a later, measured upgrade.

---

## 1. Graph family

| Method | Core idea | Reported numbers | Links |
|---|---|---|---|
| **HNSW** (2016/2018) | Multi-layer navigable small-world graph; greedy beam search (`ef`), RNG-style neighbour heuristic, incremental insert. | Baseline everywhere. On dbpedia-openai-1M (1536d), pgvector HNSW: 588 QPS @0.953, 287 QPS @0.990, build 2730–8224 s; halfvec 662 / 321 QPS (ann-benchmarks harness, 1 session, 48-core Hetzner) [V]. | [paper](https://arxiv.org/abs/1603.09320), [hnswlib](https://github.com/nmslib/hnswlib), [Small Datum numbers](http://smalldatum.blogspot.com/2025/02/vector-indexes-mariadb-pgvector-large.html) |
| **NSG** (VLDB'19) | Approximates the Monotonic RNG: one flat graph, single entry (medoid), built from a kNN graph. Static. | Lower degree/memory than HNSW at same recall [U]. | [paper](https://arxiv.org/abs/1707.00143) |
| **Vamana / DiskANN** (NeurIPS'19) | Flat graph with alpha-relaxed RNG pruning (long edges, low diameter); on SSD: PQ codes in RAM steer the search, full vectors + adjacency co-located in 4 KB blocks, beam of parallel reads. | 1B points on 64 GB RAM, ~5k QPS, <3 ms at 95% 1-recall@1 [U]. Billion-scale rebuild: 1100 GB/32 cores/2 days or 64 GB/16 cores/5 days (SPFresh slides) [V]. | [paper](https://papers.nips.cc/paper/2019/hash/09853c7fb1d3f8ee67a61b6bf4a7f8e6-Abstract.html), [code](https://github.com/microsoft/DiskANN) |
| **FreshDiskANN** (2021) | In-memory delta graph + tombstones + periodic StreamingMerge into the on-disk graph (out-of-place). | Under concurrent insert/search, P50 latency fluctuates 2.44x during merges (measured by OdinANN) [V]. | [paper](https://arxiv.org/abs/2105.09613) |
| **SymphonyQG** (SIGMOD'25) | Each vertex row stores `[raw vector][1-bit RaBitQ codes of all neighbours + factors][neighbour ids]`; neighbours scored 32-at-a-time with FastScan; no separate rerank pass (visited vertices are scored exactly as they are popped); degree padded to multiples of 32. | 1T search: 1.5–4.5x QPS over best baseline and 3.5–17x over hnswlib at 95% recall (k=10) [V]. Build (96 threads): GIST1M 2.6 min (hnswlib 3.3, NGT-QG 27.3); Deep-100M 51 min [V]. **Memory is the price**: GIST1M 12.5 GiB (hnswlib 4.2; raw 3.6); Deep-100M 140 GiB (hnswlib 59) [V]. Ginger measures it at 7.4x the raw vector size on high-d data [V]. No incremental add/remove [V]. | [paper](https://arxiv.org/abs/2411.12229), [code](https://github.com/gouyt13/SymphonyQG), [RaBitQ-Library](https://vectordb-ntu.github.io/RaBitQ-Library/index/qg/) |
| **Glass** (Zilliz) | Engineering-first HNSW/NSG: scalar-quantized (SQ8/SQ4) traversal + full-precision refine, prefetch, tuned layout. | VIBE: with SymphonyQG the top implementation; fastest at 95% on 4/12 datasets in v1 [V]. Less robust on hard queries (81–83% recall on the 100 hardest vs ~100% on easiest) [V]. SQ4 config collapses on OOD LAION (0.37 max recall) while SQ8 reaches 0.999 [V, secondary]. | repo: zilliztech/pyglass [U] |
| **NGT-QG** | Predecessor of SymphonyQG: PQ FastScan over neighbour codes + rerank. | Fastest on 2/12 VIBE datasets at 95%; build 8x+ slower than SymQG; fails (<80% recall) where PQ fails (MSong) [V]. | [NGT](https://github.com/yahoojapan/NGT) |
| **PAG** (ICML'26) | Projection-Augmented Graph: projection-based statistical tests decide which exact distance computations to skip; supports online inserts. | "Up to 5x faster than HNSW" [V]; on a 2026-10 VIBE snapshot ranks 1st by averaged normalized QPS at min-recall 0.95 and 0.99 (k=100) [V, secondary re-computation]. | [paper](https://arxiv.org/abs/2603.06660), [code](https://github.com/KejingLu-810/PAG) |
| **Ginger** (Google, Nov 2026) | PiPNN graph build + Nested TurboQuant (4-bit navigation prefix of a 12-bit code that is also the rerank code) + compressed, reordered adjacency (AdaptiveGap). | At 95% 10@10: 1.8x mean over each dataset's fastest competitor, 2.0x for d>=768, up to 2.7x on Wiki-Cohere (35M x 768); AUC 2.4x over SymphonyQG, 10.3x over ScaNN, 11.7x over Faiss-IVF [V]. Index ~43% of raw vector size (12-bit) [V]. **Build**: Wiki-Cohere 35M x 768 in 1m34s total (hnswlib 18m37s, SymQG 7m33s, ScaNN 3m06s, Faiss 3m52s); MS-MARCO 101M x 768 in 5m29s (hnswlib 1h03m, ScaNN 13m35s, Faiss 9m47s) [V; thread count not captured — throughput is multi-threaded]. | [paper](https://arxiv.org/abs/2611.08306), [code](https://github.com/google/ginger) |
| **CAGRA** (GPU) | Fixed-degree graph from NN-Descent + rank-based pruning, massively batched GPU search. | Brief: GPU IVF-RaBitQ reports 1.8x / 2.2x / 3.3x higher QPS than CAGRA at 0.90 / 0.95 / 0.99 and 7.7x faster builds — in the *batched* regime clusters beat graphs [V]. | [CAGRA](https://arxiv.org/abs/2308.15136) [U], [GPU IVF-RaBitQ](https://arxiv.org/abs/2602.23999) |
| **RoarGraph** (VLDB'24) | Build under query-distribution guidance: query-base bipartite graph, projected onto base nodes, then connectivity enhancement. Needs a training query sample + its ground truth. | 1.84x / 2.58x / 3.56x over best graph at recall>=0.9 on Text-to-Image / LAION / WebVid [V]. VIBE: on OOD text/image sets, general-purpose quantized graphs (Glass, NGT-QG, SymQG) *still beat* RoarGraph at high recall [V]. | [paper](https://www.vldb.org/pvldb/vol17/p2735-chen.pdf) |
| **OOD-DiskANN** (2022) | RobustVamana: insert a ~1% query sample as navigation-only nodes, cross-link base points that co-occur as a query's neighbours. | Up to 40% lower mean latency on OOD queries at equal memory [V]. | [paper](https://arxiv.org/abs/2211.12850) |
| **Flash** (SIGMOD'25) | Build-time-only compact codes for HNSW: PCA + PQ sized so distance tables sit in SIMD registers; neighbour codes stored with ids. | 10.4–22.9x faster HNSW construction at equal or better search (8 datasets, 10M–1B) [V]. | [paper](https://arxiv.org/abs/2502.18113), [code](https://github.com/ZJU-DAILY/HNSW-Flash) |

### 1.1 Page-aware disk graphs

| Method | Core idea | Reported numbers | Links |
|---|---|---|---|
| **Starling** (SIGMOD'24) | Per-segment design: in-memory navigation graph + block shuffling so a node shares a block with its neighbours; block search uses everything in a fetched page. | 2 GB RAM / 10 GB disk segment holds 33M x 128d, >0.9 recall@10 under 1 ms; 43.9x throughput vs prior art [V]. | [paper](https://dl.acm.org/doi/10.1145/3639269) |
| **PipeANN** (OSDI'25) | Break best-first search's strict compute-then-I/O ordering: pipeline I/O speculatively. | 1B: 0.719 ms (SIFT) / 0.578 ms (SPACEV) at 0.9 recall; 35% of DiskANN latency; 1.14–2.02x in-memory Vamana latency [V]. | [paper](https://www.usenix.org/system/files/osdi25-guo.pdf), [code](https://github.com/thustorage/PipeANN) |
| **OdinANN** (FAST'26) | Direct in-place insert into the on-disk graph (no delta + merge); approximate concurrency control. | P50 fluctuation 1.07x (DiskANN 2.44x). vs **SPFresh**: ~52% lower P50, ~2x throughput, ~15% higher accuracy; **41 pages/query vs 198** for SPFresh. 1B: 5000 search QPS + 1100 insert QPS. SPFresh uses less RAM (52 vs 84 GB) [V]. | [paper](https://www.usenix.org/system/files/fast26-guo.pdf) |
| **PageANN** (2025) | Graph *node = SSD page*: cluster similar vectors into a page-node, store representatives + topology, shorten I/O paths. | SIFT100M @0.9, 16 threads, 30% memory: PageANN 2749 QPS / 5.8 ms / 85 I/Os; DiskANN 1100 / 14.5 ms / 187; Starling 1247; PipeANN 632; **SPANN 383 QPS / 20.9 ms / 300 I/Os** [V]. | [paper](https://arxiv.org/abs/2509.25487) |
| **BAMG** (2025) | Block-aware monotonic RNG: edge pruning considers the block layout so I/O paths are monotone; vectors decoupled from graph; block-first search. | Up to 2.1x throughput, 52% fewer reads vs SOTA [V]. | [paper](https://arxiv.org/abs/2509.03226) |
| **Evaluation** (2026) | 8 disk-graph methods, 8 datasets incl. OpenAI-1536/3072. | At 0.95: PageANN wins low-d; **PipeANN wins high-d** (+40.5% on GIST, +15.6% on OpenAI). In-memory baseline is 1.4–4.5x faster than any disk method. At 1536d a 4–8 KB page holds one node, so "pack neighbours in a page" stops working [V]. | [paper](https://arxiv.org/abs/2603.01779) |

Also seen, not read in depth: LAANN (I/O-aware look-ahead, [2606.02784](https://arxiv.org/abs/2606.02784)), TriVS ([2611.29948](https://arxiv.org/abs/2611.29948)), AiSAQ, Gorgeous, DGAI [U].

**Takeaway for our design.** Every disk-graph trick is about fighting one-random-read-per-hop. At 768–1536d a vector
is 3–6 KB, so one hop is at least one page, and neighbour co-location buys little. A partition index reads a few long
sequential runs instead.

### 1.2 Numbers to beat (in-memory, single thread)

Exact 1T QPS at recall@10 = 0.95 / 0.99 on Cohere-768-1M and dbpedia-OpenAI-1536-1M was **not found in tabular form**;
VIBE and ann-benchmarks publish it only as interactive plots. The raw VIBE parquet files live in
[vector-index-bench.github.io](https://github.com/vector-index-bench/vector-index-bench.github.io) and should be pulled
for exact figures. Closest verified points:

| Source / setup | Dataset | Method | Recall | QPS (1T) |
|---|---|---|---|---|
| VIBE v1, Xeon Gold 6230 (2019, AVX-512), **k=100** | arxiv-nomic-768 (1.34M), gooaq-distilroberta-768, codesearchnet-jina-768 | SymphonyQG | >=0.90 | >=3200 |
| same | same | ScaNN | >=0.90 | "roughly the same" |
| same | arxiv / gooaq / codesearchnet | LoRANN | >=0.90 | >1600 / >1600 / 885 |
| RaBitQ-Library 0.8.2, Xeon Gold 6418H, k=10, incl. Python call | GIST1M (960d) | SymphonyQG 4-bit | 0.9045 | 3070 (4.39 GiB) |
| same | GIST1M | HNSW-RaBitQ 5-bit | 0.9267 | 2027 (0.72 GiB) |
| same | GIST1M | IVF-RaBitQ 5-bit, 4096 lists, nprobe=128 | 0.9328 | 976 (0.60 GiB) |
| ann-benchmarks harness, 1 session, in Postgres | dbpedia-openai-1M (1536d) | pgvector HNSW / halfvec | 0.953 / 0.957 | 588 / 662 |
| same | same | pgvector HNSW / halfvec | 0.990 | 287 / 321 |
| same | same | MariaDB HNSW (int16 vectors) | 0.965 / 0.992 | 1433 / 731 |
| ann-benchmarks harness | dbpedia-openai-500k | Qdrant (scalar quant.) | 0.950 / 0.990 | 1060 / 764 |

Sources: [VIBE](https://arxiv.org/abs/2505.17810), [RaBitQ-Library benchmarks](https://vectordb-ntu.github.io/RaBitQ-Library/benchmarks/bench/),
[Small Datum 1M](http://smalldatum.blogspot.com/2025/02/vector-indexes-mariadb-pgvector-large.html),
[Small Datum 500k](http://smalldatum.blogspot.com/2025/02/vector-indexes-large-server-dbpedia.html). All [V].

**Estimate [U, my extrapolation, not a measurement]:** best library-level 1T throughput on 1M x 768–1536d text
embeddings is roughly **3–6k QPS at recall@10 = 0.95 and 1–2.5k QPS at 0.99** on a current AVX-512 core
(SymphonyQG/Glass/PAG class; Ginger claims ~2x above that). The best *in-Postgres* number found is an order of magnitude
lower (≈0.6k @0.95, ≈0.3k @0.99 on 1536d). A realistic target: **>=2k QPS @0.95 and >=1k @0.99, 1T, 1M x 1536d, in Postgres**.

ann-benchmarks itself now says it is no longer actively maintained and points to VIBE [V].
Big-ANN NeurIPS'23 (10M-scale, 8 vCPU, all threads, QPS at >=0.9): OOD track won by MysteryANN/RoarANN 22.6k and PyANNS
22.3k (graphs; DiskANN baseline 4.1k); filter track won by ParlayANN 37.9k with an index *keyed by tag* (IVF-style), 11x
the baseline; streaming track (corrected scoring) won by PyANNS = DiskANN + SQ8; sparse track won by graph methods
(PyANNS, GrassRMA) [V] — [results paper](https://doi.org/10.52202/085713-2303),
[leaderboard](https://github.com/harsha-simhadri/big-ann-benchmarks/blob/main/neurips23/leaderboard.md).

---

## 2. Partition family

| Method | Core idea | Reported numbers | Links |
|---|---|---|---|
| **IVF-Flat / IVF-PQ** | k-means cells; probe `nprobe` nearest; scan flat or PQ codes (4-bit FastScan), optional rerank. | Faiss IVF-PQfs+RFlat on dbpedia-1536 1M: 115 s build (48 thr), 6.13 GiB [V]. | [Faiss](https://github.com/facebookresearch/faiss) |
| **IVF + RaBitQ** | 1 bit/dim code of the *residual to the centroid* after random rotation, unbiased estimator with an error bound; FastScan over 32 codes; bound decides which candidates need extra bits / rerank. Extended RaBitQ adds 2–8 "ex" bits per dim. | dbpedia-1536 1M, 4096 lists, 48 threads: **17.6 s total build, 0.95 GiB (1+4 bits, no raw vectors)**; raw-vector variant 18.5 s / 5.95 GiB [V]. GIST1M: 976 QPS @0.933 1T [V]. HNSW still beats IVF-RaBitQ and IVF-MRQ on OpenAI-1536/3072 "due to scanning fewer vectors", while IVF-MRQ is 5.85x faster than HNSW on GIST at high recall [V]. | [library](https://github.com/VectorDB-NTU/RaBitQ-Library), [IVF bench](https://vectordb-ntu.github.io/RaBitQ-Library/benchmarks/ivf/), [MRQ](https://arxiv.org/abs/2411.06158) |
| **ScaNN** | Tree (k-means, optionally multi-level) + anisotropic (score-aware) quantization + AVX FastScan + rerank. | ≈ SymphonyQG at 0.90@100 on 768d text in VIBE [V]; degrades below plain IVF on strongly OOD workloads because the corpus-trained quantizer distorts query scores [V]. | [code](https://github.com/google-research/google-research/tree/master/scann) |
| **SOAR** (NeurIPS'23) | Spill each vector to a 2nd cell chosen by loss `||r'||^2 + lambda * ||proj_r r'||^2`: prefer a second residual *orthogonal* to the first, so the two assignments fail on different queries. | Points to scan at 95% R@100: SPACEV-1B 69,050 -> 20,550 (3.36x), Turing-1B 145,900 -> 33,800 (4.32x), Glove-1M 1.14x. Naive spilling gains far less. Memory +7.7% (Glove) to +17% (1B). Gain **grows with dataset size** [V]. | [paper](https://proceedings.neurips.cc/paper_files/paper/2023/file/0973524e02a712af33325d0688ae6f49-Paper-Conference.pdf), [blog](https://research.google/blog/soar-new-algorithms-for-even-faster-vector-search-with-scann/) |
| **RAIRS** (SIGMOD'26) | SOAR-like redundant assignment for *Euclidean* (AIR metric uses distance and direction) + SEIL list layout with shared cells so a doubly-assigned vector is scored once. | Up to 1.33x over IVF-PQ FastScan + refine [V]. | [paper](https://dl.acm.org/doi/abs/10.1145/3786687) |
| **SPANN** (NeurIPS'21) | Centroids in RAM (graph/tree over them), posting lists on SSD; hierarchical *balanced* clustering bounds list length; closure assignment replicates boundary vectors (up to 8x); query-aware pruning of far lists. | 1B on ~32 GB RAM, ~1 ms at 90% recall@1 [U]. Rebuild 260 GB / 45 cores / 4 days at 1B [V]. As a disk baseline it does 300 I/Os/query vs 85–187 for graphs (PageANN table) [V]. | [paper](https://arxiv.org/abs/2111.08566), [SPTAG](https://github.com/microsoft/SPTAG) |
| **SPFresh** (SOSP'23) | In-place updates for SPANN via **LIRE**: split oversized / merge undersized postings, then *reassign only boundary vectors* that violate nearest-partition-assignment; cascades provably converge. | 1B with 1%/day churn: 2.41x lower P99.9 than global-rebuild baselines, ~1% of the DRAM and <10% of the cores at peak, +10 GB DRAM for updates [V]. Recall lower than graphs under churn (75.5% vs LSM-VEC 88.4% in LSM-VEC's test) [V]. | [paper](https://dl.acm.org/doi/10.1145/3600006.3613166), [code](https://github.com/SPFresh/SPFresh) |
| **Quake** (OSDI'25) | Multi-level IVF maintained by a **cost model** `sum(access_freq * scan_latency(size))`: split hot/large, merge cold/small, add/remove levels. **APS** picks per-query `nprobe` from a geometric recall estimate (query-ball / half-space cap volumes, incomplete beta function, precomputed). NUMA-aware intra-query parallelism. | Dynamic workloads: 1.5–38x lower query latency and 4.5–126x lower update latency than HNSW, DiskANN, SVS, ScaNN; APS optimizations −29% latency on SIFT1M [V]. | [paper](https://www.usenix.org/system/files/osdi25-mohoney.pdf) |
| **MicroNN** (Apple, SIGMOD'25) | IVF stored as clustered rows *in SQLite*; mini-batch k-means in bounded memory; **delta-store = one reserved partition scanned by every query**; flush = assign to nearest centroid + update centroid; full rebuild when average partition size exceeds a growth threshold; snapshot-isolated readers, serialized writers, WAL; hybrid filters via SQL. | <7 ms top-100 at 90% recall on a 1M benchmark with ≈10 MB RAM; warm-cache latency ≈ in-memory with ~100x less memory [V]. | [paper](https://arxiv.org/abs/2504.05573) |
| **turbopuffer ANN v3** | SPFresh-style centroid **tree** (branching ~100) on object storage; RaBitQ 1-bit codes; upper levels fit in L3, quantized leaves in DRAM, full vectors on NVMe; <1% of scanned vectors are reranked. Tree height bounds cold round-trips. | 100B x 1024d (200 TiB f16), p99 200 ms at >1k QPS; ~500 leaf clusters of ~100 vectors probed per machine; system became **CPU-bound** after quantization (1k QPS vs 10k theoretical) [V]. Cached 1M namespace: p50 14 ms; cold 874 ms [V]. | [blog](https://turbopuffer.com/blog/ann-v3), [architecture](https://turbopuffer.com/docs/architecture) |
| **LSM-VEC** (2025) | HNSW whose bottom layer lives in an LSM-tree (graph-aware RocksDB fork); upper layers in RAM; sampling-based neighbour selection; reorder during compaction. | SIFT100M: recall 88.4% vs SPFresh 75.5% / DiskANN 82.0% under balanced churn; update 4.9 ms vs 6.1 / 12.5; −66% memory [V]. Only tested at 128d. | [paper](https://arxiv.org/abs/2505.17152), [code](https://github.com/NTU-Siqiang-Group/LSM-Vec) |
| **LoRANN** (NeurIPS'24) | Per cluster, replace PQ scoring with **reduced-rank regression**: `scores ≈ (x^T A) B`, rank 32, 8-bit quantized A/B, global PCA projection first; supervised on a query sample (or the corpus). | Beats IVF-PQ at equal bytes (RRR at ~16 B/vec > PQ at ~64 B/vec). Fastest on 1/12 VIBE datasets at 95%; best class on extreme-OOD attention workloads. Authors' limitation: above 90% recall@100 "graph methods are usually more efficient"; bad for d<100 [V]. | [paper](https://proceedings.neurips.cc/paper_files/paper/2024/hash/b939da3932e88ded5e9b08026e35069d-Abstract-Conference.html), [code](https://github.com/ejaasaari/lorann) |
| **SuCo** (SIGMOD'25) | Subspace-collision score with guarantees; clustering-based lightweight index per subspace. | 1–2 orders faster than other *guaranteed* methods with <=1/10 the memory; "top performance on hard datasets" [V, abstract only]. | [paper](https://dl.acm.org/doi/abs/10.1145/3709729) |
| **HAKES** (VLDB'25) | Explicit filter-and-refine: learned dimensionality reduction (to d/4–d/8) + IVF + PQ for the filter stage, full vectors for refine; separate *search* vs *insert* parameter sets so learned params can change without rewriting data; early termination; tombstone deletes + compaction. | Beats 12 indexes incl. LVQ graphs in the high-recall region on deep embeddings; up to 16x throughput vs 3 distributed DBs under read-write load [V]. | [paper](https://arxiv.org/abs/2505.12524), [code](https://github.com/nusdbsystem/HAKES-Search) |
| **CwA** (Meta, 2026) | Jointly learn a *balanced* partition (auction algorithm) and a query probing function. | Up to 4.7x over k-means IVF on OOD (LAION); 10M / 65,536 cells @0.8: IVF 2514, IVF-HNSW 6271, CwA-HNSW 9954 QPS (Deep10M). Training 1–2 orders slower than k-means [V]. | [paper](https://arxiv.org/abs/2607.13728) |
| **Elastic DiskBBQ** (2025) | Hierarchical k-means, at most 2 centroid layers probed, BBQ (RaBitQ-family) codes, **SOAR spilling**, bulk off-heap scoring. | 1M vectors in RAM: HNSW-BBQ 1,054 s index / ~3.4 ms / 92% vs DiskBBQ 94 s / ~4.0 ms / 91% (**10x faster indexing, ~18% slower query**). At 150 MB RAM: 12 ms vs 290 ms. Vendor says HNSW still better at 99%+ recall [V]. | [intro](https://www.elastic.co/search-labs/blog/diskbbq-elasticsearch-introduction), [low-memory bench](https://www.elastic.co/search-labs/blog/elasticsearch-latency-low-memory-diskbbq-hnswbbq-benchmark) |
| **VectorChord** (Postgres) | IVF + RaBitQ in Postgres pages; 2-level lists (e.g. `[400, 160000]`); rerank from heap/index. | LAION-100M x 768: **18–20 min build on 16 vCPU, 12 GB RAM**, 94.9% recall at 120 QPS (vs 95.6% with GPU k-means); pgvector HNSW ~40–50+ h and ~200 GB. 1T on a 4-vCPU/32 GB box (index >> RAM): 16.2 QPS @0.95 top-10 [V]. | [build blog](https://blog.vectorchord.ai/how-we-made-100m-vector-indexing-in-20-minutes-possible-on-postgresql), [benchmarks](https://docs.vectorchord.ai/vectorchord/benchmark/performance.html) |

**Any 2026 partition method beating graphs on high-d embeddings?** Not on CPU, single-query, in memory. Evidence
against: VIBE (graphs first at 0.95 on every dataset), Ginger (IVF libraries ~10x behind on AUC, though that is Google
benchmarking its own ScaNN with multi-threaded throughput), LoRANN's and DiskBBQ's own caveats. Evidence *for* partitions:
GPU/batched search (IVF-RaBitQ > CAGRA), filtered search inside Postgres (section 4), low-memory and disk-resident
settings (DiskBBQ, MicroNN, turbopuffer), dynamic workloads (Quake), build cost and index size.

**Graph vs partition at 0.95 / 0.99 on 768–1536d, summarised**

| Setting | Ratio best-graph : best-partition | Evidence |
|---|---|---|
| In memory, 1M, 1T, recall ~0.90–0.93 | ~1x (ScaNN vs SymQG, k=100) to ~3x (SymQG vs IVF-RaBitQ, GIST) | VIBE; RaBitQ-Library [V] |
| In memory, 0.95 | ~1.5–3x in favour of graphs [U, read off curves/claims] | VIBE fig. 1/3; MRQ [V qualitatively] |
| In memory, 0.99 | gap widens (IVF needs many probes); likely 3x+ [U] | LoRANN limitation; Elastic statement [V qualitatively] |
| SSD, low RAM, 100M–1B, low-d | graphs ~2–7x (41 vs 198 pages; 2749 vs 383 QPS) | OdinANN, PageANN [V] — baseline is SPANN/SPFresh *without* RaBitQ-style in-RAM codes |
| SSD, low RAM, quantized codes in RAM, full vectors on disk | no clean head-to-head found [U] | turbopuffer / DiskBBQ show it works; nobody benchmarked it against PipeANN at 1536d |
| In Postgres with filters | partitions (ScaNN) often win | AlloyDB study [V] |

---

## 3. Training centroids at scale and routing to them

Techniques (all [V] unless marked):
- **Sampling.** Faiss/RaBitQ-Library default: at most 256 training points per centroid, 10 iterations. VectorChord
  `sampling_factor = 64`. MicroNN: mini-batch k-means (Sculley) in bounded memory.
- **Hierarchical (two-stage) k-means.** Cluster a sample into sqrt(c) coarse cells, then k-means inside each. Cost drops
  from O(f c^2 d l) to O(f c^1.5 d l): ~400x for c = 160,000. Used by VectorChord, DiskBBQ, SPANN (balanced), turbopuffer
  (branching 100), ScaNN multi-level.
- **Dimension reduction for clustering only.** VectorChord projects 768 -> 100 dims with a Johnson–Lindenstrauss matrix,
  clusters there, then recovers full-d centroids by one more assignment pass: 135 GB -> 23 GB, ~7x less compute.
- **Pruned assignment.** SuperKMeans: random rotation + partial GEMM on the first d' dims + ADSampling/PDX progressive
  pruning of the rest. 1.5–4.8x over Faiss k-means at <=0.05% objective delta; gain grows with d and k; *slower* for k=128
  at d>=2048. Merged into Faiss as `faiss::SuperKMeans`.
- **ANN-accelerated assignment.** QGKMeans (RaBitQ-Library / RemoteANN): rebuild a SymphonyQG graph over centroids each
  iteration and query it; 1.4x (SIFT) to 5.5x (Cohere) over the fastest baseline. VectorChord builds an IVF over the
  centroids for the insert phase.
- **Spherical k-means** for cosine/IP (VectorChord `spherical_centroids`, RaBitQ-Library for IP).
- **Balance.** SPANN bounds posting length by recursive balanced splitting; hierarchical SuperKMeans explores 21% fewer
  vectors at a fixed probe fraction than flat k-means; CwA balances by construction.

Build cost data points:

| Scale | Method | Time | Hardware |
|---|---|---|---|
| 1M x 1536 | IVF-RaBitQ, 4096 lists | 6.8 s train + 10.8 s encode | 48 threads [V] |
| 1M x 1536 | Faiss OPQ + IVF-PQfs | 1428 s (OPQ training dominates) | 48 threads [V] |
| 10M x 1024, 40k lists | Faiss IVF / SuperKMeans / hierarchical SuperKMeans | 2113 s / 696 s / **68 s** (recall@100 at 3% probe: 0.956 / 0.955 / 0.937) | 32-core Zen 5 [V] |
| 35M x 768 | ScaNN / Faiss IVF / Ginger graph / hnswlib | 3m06 / 3m52 / 1m34 / 18m37 | Ginger paper [V] |
| 100M x 768 | VectorChord in Postgres | ~8 min k-means + ~12 min insert | 16 vCPU, 12 GB [V] |
| 101M x 768 | ScaNN / Faiss IVF / Ginger graph / hnswlib | 13m35 / 9m47 / 5m29 / 1h03m | Ginger paper [V] |
| 100M x 96–100 | SymphonyQG / hnswlib | 51–93 min / 48–60 min | 96 threads [V] |
| 1B | DiskANN / SPANN full rebuild | 2–5 days / 4 days | SPFresh slides [V] |

Centroid lookup: flat scan is fine to ~10k centroids (4096 x 1536 floats = 25 MB, one GEMV). Beyond that: HNSW over
centroids (Faiss IVF-HNSW: 2514 -> 6271 QPS at 10M / 65k cells [V]); SPTAG tree+graph (SPANN); 2-level probe (DiskBBQ,
VectorChord, Quake with a 99% recall target for upper levels); quantized centroids in L3 (turbopuffer).

Rule of thumb for list count: ~sqrt(n) to n/256 lists at 1M–10M (4k–40k), 2-level `[~sqrt(c), c]` with c ≈ n/600 at
100M (VectorChord uses 160k for 100M); turbopuffer goes as small as ~100 vectors per leaf.

---

## 4. Filtered and hybrid search

Method sketches ([U] unless marked — recalled, checked only against the surveys below):
- **Filtered-DiskANN** (WWW'23): label-aware Vamana (FilteredVamana / StitchedVamana); equality labels only.
- **ACORN** (SIGMOD'24): predicate-agnostic HNSW with gamma-times denser neighbour lists and 2-hop expansion over the
  predicate-induced subgraph.
- **SeRF** (SIGMOD'24): "segment graph" compressing the HNSWs of all prefixes for range filters.
  **iRangeGraph** (SIGMOD'25): segment tree of elemental graphs, range-specific graph improvised at query time.
- **UNG** (SIGMOD'25): label-navigating graph over label sets, search touches only qualifying vectors.
- **SIEVE** (VLDB'25): a collection of sub-indexes chosen from the observed filter workload.
- **CAPS** (2023): IVF-style partitions, each with an attribute-frequency tree. **Curator** (2024): shared clustering
  tree with per-tenant shortlists for low-selectivity multi-tenant search.

What the evidence says [V]:
- SIGMOD'26 experimental study ([2508.16263](https://arxiv.org/abs/2508.16263), read via a
  [detailed secondary summary](https://aviavni.github.io/database-learning-path/topics/14-vector-search/reading-filtered-ann-survey.html)),
  QPS at 90% recall, 1T: at >=50% passing, plain HNSW + post-filter is competitive; at 1–10% the range-specialised graphs
  win; at **0.1% graphs "often fail"** to reach 90% at all (HNSW post-filter, ACORN, SeRF, DSG) while **IVF-PQ
  "consistently handles 0.1%"** and Milvus survives by partition + scan. The authors' reason: HNSW search is monotone and
  gets stuck in a region with no matches; an IVF scan visits whole cells regardless. Per-edge predicate checks are a real
  cost (DSG does fewer distance computations than SeRF yet is slower).
- **In Postgres the calculus shifts further** — Google, "An In-Depth Study of Filter-Agnostic Vector Search on a
  PostgreSQL Database System" ([2603.23710](https://arxiv.org/abs/2603.23710), PACMMOD 2026): most query time is page
  access and data handling, not distance math. A graph node gives you index TIDs; the filter columns sit in the heap, so
  each filtered candidate costs an index page plus a heap page; ACORN/NaviX 2-hop expansion costs up to 1 + M + M^2 page
  accesses. pgvector's one-node-per-page limit caps `(Lmax + 2) * M * ptr <= page`, so ACORN-gamma cannot simply raise M.
  They had to add an in-memory indextid -> heaptid map to make graphs viable. ScaNN reads a leaf's heap TIDs, probes a
  bitmap, then scores: far fewer moving parts, and it frequently wins.
- **pgvector 0.8 iterative scan**: resumes the HNSW/IVFFlat scan when the filter starves the LIMIT (`strict_order` /
  `relaxed_order`), bounded by `hnsw.max_scan_tuples` (20,000) and `ivfflat.max_probes`. It fixes under-filled results,
  not cost: it is post-filtering in a loop [V] ([release](https://www.postgresql.org/about/news/pgvector-080-released-2952/)).
- Other benchmarks: [2509.07789](https://arxiv.org/abs/2509.07789), [fanns-benchmark](https://github.com/spcl/fanns-benchmark),
  [VLDB'25 tutorial paper](https://www.vldb.org/pvldb/vol18/p5488-caminal.pdf).

**IVF + filters is mechanically simple:** intersect the posting list with a bitmap *before* scoring (the deleted-rows
bitmap is the same operation). Cost is proportional to codes scanned, not to graph connectivity; selectivity only changes
how many lists to probe, and below some selectivity the planner should switch to exact scan over the bitmap.

**BM25 + vector inside one index, pruned jointly.** Thin and mostly not CPU/segment-shaped:
- **Allan-Poe** ([2511.00855](https://arxiv.org/abs/2511.00855)): one GPU graph (CAGRA base) over the concatenation
  `[dense | learned sparse | lexical sparse]`; weighted hybrid score = MIPS on the scaled concatenation, so query-time
  weights need no rebuild; adds keyword edges. 1.5–186x throughput over baselines [V].
- **UniGraph** ([2611.20758](https://arxiv.org/abs/2611.20758), Nov 2026): unified dynamic graph for dense+sparse with a
  bound-based skip on the hybrid distance [V, snippet only].
- **OneSparse** (Microsoft): posting lists of the inverted index and of the vector index re-sorted by doc id so both can
  be skipped together while scanning [V, snippet only]. This is the closest thing to WAND-style joint pruning with an
  IVF-shaped vector index.
- Zhang et al. ([2410.20381](https://arxiv.org/abs/2410.20381)): graph ANN over hybrid dense-sparse vectors.
- No production system was found that prunes a BM25 block-max upper bound and a quantized vector distance bound in one
  traversal on CPU. Everyone else retrieves twice and fuses (RRF / weighted). **Open.**

---

## 5. Updates in immutable-segment designs

**Lucene / Elasticsearch HNSW** [V] ([merge blog](https://www.elastic.co/search-labs/blog/hnsw-graphs-speed-up-merging),
[PR 14331](https://github.com/apache/lucene/pull/14331)):
- One HNSW per segment; a query searches every segment. Tiered merges of ~10 similar-size segments give write
  amplification ≈ `1 + 0.9 * log10(n / n0)` graph insertions per vector — single digits, but each one is a full graph
  search, and merge time is linear in it.
- Before ES 8.8 a merge rebuilt the graph from empty. 8.8 reuses the largest segment's graph *if it has no deletes*
  (>40% less merge time). Lucene 10.2 inserts only a covering "join set" of the smaller graph normally and seeds the
  rest from their already-placed neighbours with `efConstruction = 3M`: index 1.28x, force-merge 1.72x faster (int8);
  theoretical ceiling ~5x.
- Absolute cost: force-merging 1M x 768–1024d costs 240–650 s (int8) vs 120–210 s to index it initially. Merges are not
  parallel within a merge.
- Deletes: tombstoned nodes stay in the graph and are skipped at collection; a graph with deletes cannot be reused as
  the merge seed.
- Elastic's response was a second structure: **DiskBBQ** (IVF), 10x faster to index; merges now **warm-start k-means from
  the prior segments' centroids** instead of clustering from scratch ([PR 145863](https://github.com/elastic/elasticsearch/pull/145863)).

**Milvus / Qdrant** [U]: Milvus keeps growing (brute-force/interim index) and sealed segments, compaction merges sealed
segments and the index is rebuilt for the result; Qdrant's optimizer merges segments and rebuilds HNSW for the merged
segment. Both pay rebuild-on-merge; neither detail was re-verified.

**PostgreSQL-V 2.0** [V]: memtable in shared memory (raw vectors, scanned by the backend) -> sealed -> immutable segment
= `{native index, TID array, deletion bitmap}`, merged LSM-style, searched in parallel by a dedicated process. This is
almost exactly the shape described in the task.

**How IVF segments merge cheaply**
1. *Same centroid set in both segments* (centroids are global or inherited): merge = concatenate posting lists per cell
   and drop tombstoned rows. No distance computations.
2. *Different centroid sets*: adopt the larger segment's centroids and reassign only the smaller segment's vectors:
   n_small centroid lookups (accelerated by a centroid graph or 2-level tree), plus re-encoding residual codes (RaBitQ
   codes are relative to the centroid, so they must be recomputed; ~10 s per 1M x 1536d on 48 threads). SOAR secondary
   assignment is recomputed in the same pass.
3. *Repair instead of retrain*: split oversized lists with 2-means and re-check only boundary vectors (LIRE); merge
   undersized ones; add a level when the centroid scan dominates (Quake).

**When to retrain** (signals used in the literature) [V]:
- Mean list size grows past a threshold -> full rebuild (MicroNN).
- Cost model: `sum(access_frequency * scan_latency(list_size))` rises; split/merge the worst contributors (Quake).
- List length exceeds a hard limit -> split + boundary reassign (SPFresh). Static centroids "do not represent dynamic
  datasets well, accuracy drops".
- Embedding-model change or data size crossing a threshold (HAKES).
- Practical default for an LSM: retrain when a merge output is more than ~2–4x the size the centroids were trained for,
  otherwise inherit [U, my suggestion]. Hierarchical k-means makes retraining a 100M segment a ~10-minute job.

---

## 6. Vector search inside an RDBMS

**ICDE 2024, Zhang, Liu, Wang — "Are There Fundamental Limitations…? A Case Study of PostgreSQL"** [V]
([paper](https://cs.purdue.edu/homes/csjgwang/pubs/ICDE24_VecDB.pdf), [code](https://github.com/YunanZzz/VecDB-ICDE24)).
PASE vs Faiss, same index type and parameters, index in memory:

| | Build | Size | Search |
|---|---|---|---|
| IVF-Flat | PASE 35–85x slower | ~equal | 2.0–3.4x slower |
| IVF-PQ | 6.5–20x slower | ~equal | 3.9–11.2x slower |
| HNSW | 1.6–8.7x slower | 2.9–13.3x larger | 2.2–7.3x slower |

Root causes: RC1 no SGEMM/BLAS batching in assignment (explains nearly all of the IVF build gap); RC2 buffer-manager
page indirection on every tuple access even when cached (the HNSW search gap; distance time itself is equal); RC3 no
intra-query parallelism, global locked heap; RC4 page-structured layout wastes space (one adjacency list per page, 24-byte
neighbour tuples); RC5 k-means quality; RC6 top-k heap of size n instead of k; RC7 naive PQ precomputed tables.
Verdict: **no fundamental limitation, all implementation**, and RC2/RC4 are the ones tied to the page model.

Follow-ups [V]:
- **PostgreSQL-V** (CIDR'26, [paper](https://vldb.org/cidrdb/papers/2026/p2-liu.pdf),
  [code](https://github.com/purduedb/PostgreSQL-V)): index decoupled from the buffer pool, still an `IndexAmRoutine`;
  native library inside; LSM memtable + immutable segments. Crash consistency via **status pages** — ordinary WAL-logged
  Postgres pages holding `<VID, TID>` per live entry — which act as the source of truth to repair the unlogged index after
  a crash. Up to **8.9x over pgvector**, on par with specialised systems. v1 limits: single connection, recovery time
  linear in index size, no replication.
- **PostgreSQL-V 2.0** ([2608.15994](https://arxiv.org/abs/2608.15994)): a Vector Index Service Process owns all segments
  in its private memory; backends talk to it over a shared ring buffer; thread pool gives inter- and intra-query
  parallelism; memtables in static shared memory are scanned by the backend concurrently.
- **Calico** (Zhou, Hu, Pavlo, Stonebraker, [2604.00423](http://arxiv.org/abs/2604.00423)): replace the buffer-table hash
  with array translation, optimistic (pin-free) reads, group prefetch. pgvector HNSW on SIFT10M, 32 GB pool: 1370 QPS
  baseline vs Faiss 3571 (a 2.6x gap); +array translation 1.52x, +optimistic reads 2.52x, +prefetch 3.84x. With a 2 GB
  pool, prefetch alone gives 5.8–6.6x.
- **Turbocharging Vector Databases using Modern SSDs** (VLDB'25, [paper](https://www.vldb.org/pvldb/vol18/p4710-do.pdf)):
  io_uring parallel reads + locality-aware insertion order + co-location in pgvector: up to 11.1x QPS, 3.23x cache hit
  ratio, −98.4% build time.
- **Google AlloyDB study** (section 4): Table 1 there is the best one-page statement of the library-vs-system gap
  (6-byte TIDs instead of pointers, tuple headers, scattered page access per hop, index -> heap double lookup for
  filters, one query per connection).
- Small Datum (2025): on dbpedia-openai, MariaDB's HNSW gets 2.1–2.7x pgvector's QPS at equal recall [V].

Designs that avoid the overhead: (a) mmap/own-memory index outside shared buffers with a small WAL-logged manifest
(PostgreSQL-V); (b) a service process or shared memory so the index is built once, not per backend (PostgreSQL-V 2.0);
(c) keep pages but batch and prefetch (Calico, io_uring work); (d) change the structure so the page model stops hurting:
IVF posting lists are sequential page runs, which is why VectorChord and AlloyDB ScaNN stay inside the page model and
still perform.

---

## 7. What "database setting" does to each family

| Concern | Graph (HNSW / Vamana / QG) | Partition (IVF + quantized lists) |
|---|---|---|
| Access pattern | 1 random page per hop; at 1536d one node per page | few long sequential runs; readahead and mmap friendly |
| In-RAM 1T QPS at 0.95 / 0.99 | best | ~1.5–3x lower / worse |
| Index size | adjacency 100–260 B/vec plus codes; SymQG up to 7.4x raw | 1 bit/dim + ~8–16 B/vec; 0.95 GiB for 1M x 1536 with 5-bit codes |
| Build | minutes–hours (HNSW); PiPNN-class now minutes | seconds–minutes; bounded memory |
| Insert | graph search per insert; contention | append to a list |
| Delete | tombstones degrade connectivity; consolidation needed | bitmap test in the scan loop; compaction is a filter-copy |
| Segment merge | rebuild or seeded re-insert; 1.3–1.7x helped, still dominant | concatenate (shared centroids) or reassign small side |
| Filters | fail at ~0.1% selectivity; per-edge checks; heap indirection | bitmap pre-filter per list; degrade to scan gracefully |
| Low memory | latency cliff (290 ms vs 12 ms at 150 MB) | graceful |
| OOD queries | needs query-aware build (RoarGraph) or is merely robust (SymQG) | partition + quantizer both corpus-trained; needs SOAR / learned probing |
| Many segments | each segment costs O(log n) hops: cheap fan-out | each segment costs a centroid scan + probes: fan-out hurts more |

---

## 8. Opinion: structure for immutable, checksummed, mmap'd, LSM-merged segments over a Postgres heap

**Pick IVF + RaBitQ. Skip the graph until a measurement demands it.**

Recipe, with the source of each choice:
1. **Partition**: hierarchical (2-level) spherical k-means, trained on a sample (64–256 points per centroid) after JL
   projection to ~100 dims; ~n/256 … n/600 lists (4k at 1M, 40k at 10M, 160k at 100M) (VectorChord, SuperKMeans).
2. **Routing**: flat SIMD scan of centroids up to ~10k; above that a 2-level probe over quantized centroids
   (DiskBBQ/VectorChord/turbopuffer). A graph over centroids is optional.
3. **Lists**: 1-bit RaBitQ residual codes in FastScan blocks of 32, row ids and factors alongside, plus 4–8 ex-bits per
   dim stored separately *in the segment* so most reranking never touches the heap (Extended RaBitQ; turbopuffer reranks
   <1% from full precision).
4. **Spilling**: SOAR-style second assignment (orthogonality-amplified for IP/cosine; RAIRS AIR for L2), deduplicated at
   scan time. Cost ~+8–17% size; the gain grows with segment size, so apply it to large segments first.
5. **Probing**: per-query adaptive `nprobe` (Quake APS-style estimate, tightened with RaBitQ error bounds) rather than a
   fixed GUC.
6. **Deletes and filters**: one bitmap AND in the list scan, before scoring.
7. **Merges**: inherit the larger segment's centroids, reassign and re-encode the smaller side; retrain on size-ratio or
   imbalance triggers (section 5).
8. **Memory model**: segments outside shared buffers, mmap'd, with a small WAL-logged manifest/status relation as source
   of truth (PostgreSQL-V).

Why this and not a graph, on the three requested axes:
- **QPS at recall**: concedes ~1.5–3x to SymphonyQG/Glass/PAG-class graphs in RAM at 1M and 0.95, more at 0.99. The gap
  narrows or reverses with filters, tombstones, cold cache, and index-larger-than-RAM, which is the normal state of a
  database. It should still clear pgvector HNSW by a wide margin (VectorChord and DiskBBQ already do or tie).
- **Build time**: seconds per million, ~20 min per 100M on 16 cores with 12 GB. HNSW in Postgres is ~40–50 h. And every
  LSM merge is a rebuild for a graph but a concatenate/reassign for IVF.
- **Index size**: ~1 GiB per 1M x 1536d with 5-bit codes (16% of raw), vs raw + adjacency for a graph.

The honest counter-argument: **immutability removes the graph's worst problem (in-place updates), and PiPNN/Ginger removes
its second-worst (build time)**. A static quantized graph built at merge time over large, cold segments is the
highest-QPS design on paper. It is not the first thing to build because (a) it needs the whole segment's codes resident
to be fast, (b) at 1536d its adjacency + per-edge codes cost far more bytes, (c) filters and tombstones hurt it,
(d) no evidence yet for PiPNN-quality builds under bounded memory. Revisit when the IVF path is measured and the gap at
0.99 on large hot segments matters. Upgrade path: add a graph *over the same RaBitQ codes* for segments above a size
threshold; nothing in the segment format above prevents it.

### Open problems

1. **High-recall tail of IVF** (0.99): probes grow fast. Which of SOAR, RAIRS, learned probing (CwA), LoRANN-style
   scoring, and bound-driven early termination compose, and how close to graphs do they get at 1M–10M x 1536d? No paper
   stacks them.
2. **Multi-segment fan-out**: IVF pays a centroid scan per segment. Shared/global centroids across segments make merges
   free and allow one routing step for all segments, but drift. Per-segment centroids fit the data but multiply routing
   cost. Unstudied in the literature found.
3. **Recall-calibrated adaptive probing** on quantized codes (APS assumes uniform density and exact distances).
4. **Rerank I/O against a Postgres heap**: 1536d float4 vectors are TOASTed; each rerank candidate is a heap + TOAST
   fetch. How many ex-bits make heap rerank unnecessary at 0.99?
5. **Filter-aware planning**: selectivity and filter–vector correlation decide between bitmap-prefiltered IVF, iterative
   probing, and exact scan; needs filter columns or bitmaps reachable without the heap (AlloyDB's double-lookup problem).
6. **OOD queries** (text -> image, query vs passage encoders): corpus-trained partitions and quantizers degrade; fixes
   need a query sample (RoarGraph, LoRANN, CwA, OOD-DiskANN). How to obtain and refresh one inside a database?
7. **Joint BM25 + vector pruning** in one segment on CPU: only OneSparse-style doc-id-aligned lists and GPU/graph
   prototypes exist.
8. **MVCC and crash consistency** for an out-of-buffer index: visibility checks per candidate, status-page-style
   manifests, recovery time proportional to delta not index size, replication.
9. **Graph-on-large-segments**: bounded-memory PiPNN-class build, page-aware layout when one node is one page, and
   connectivity under a growing delete bitmap.
10. **Benchmark gap**: no public table of 1T QPS at recall@10 = 0.95/0.99 on Cohere-768-1M / OpenAI-1536-1M across
    SymphonyQG, Glass, PAG, Ginger, ScaNN+SOAR, IVF-RaBitQ on one machine. We should produce it (VIBE parquet is a start).

---

## 9. Verification ledger

Not verified this session (treat as [U]): DiskANN and SPANN headline numbers; NSG, FreshDiskANN, CAGRA, Glass internals
and repo URL; Filtered-DiskANN / ACORN / SeRF / iRangeGraph / UNG / SIEVE / CAPS / Curator mechanism sketches (only their
relative behaviour was checked via the 2026 study's secondary summary); Milvus and Qdrant segment/merge behaviour; Quake
code URL; the 0.95/0.99 QPS *estimates* in section 1.2 and the ratio rows marked [U] in section 2; the retrain-threshold
suggestion in section 5. Ginger build/throughput numbers are verified as reported but its thread count was not captured.
The VIBE "PAG first at 0.95/0.99" ranking comes from a third-party re-computation of the published results, not from the
VIBE paper.
