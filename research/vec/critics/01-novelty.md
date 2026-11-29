# 01 — Novelty review (adversarial)

Reviewed 2026-11-27. Inputs: `research/vec/results/JOURNAL.md`, `engine/src/{lib,scan,build}.rs`,
`engine/pg/src/{am,store,lib}.rs`, notes 01–05 (novelty sections of 02 and 03 read in full).
Method: web search for 2024–2026 work, plus reading the scan source of every open Postgres vector
extension I could fetch. Prose from sources is paraphrased. **[unverified]** marks anything not
confirmed from a primary source in this session; **[source]** means I read the code.

## Verdicts at a glance

| # | Claim (short) | Verdict | What kills or narrows it |
|---|---|---|---|
| 1 | First Postgres index AM (and first production vector DB) with provably exact kNN faster than a scan | **Fails as worded; holds with narrowing** | Exact indexed kNN exists in Postgres since KNN-GiST (cube, PostGIS, mtree_gist); "provably" has no proof behind it; "exact" is relative to pgvector's float4 operator; measured only at 100k x 768 in Postgres |
| 2 | Uses `amcanorderbyop` + `xs_recheckorderby`; "no vector index for Postgres does this" | **Fails as worded; a narrower statement holds** | pg_turbovec sets `xs_recheckorderby = true` for vectors [source]; pg_pinecone's source discusses and rejects it; the protocol is GiST/PostGIS's since 9.5 |
| 3 | Certified bounds from quantized compact codes at 768–1536 d, rounding handled rigorously, new in practice | **Holds with substantial narrowing** | CertEx (fp16 PCA codes, rounding certificate, 768–4096 d, Oct 2026); VA+-file is not "low-dimensional" in the evidence; only 768 d was measured; "rigorous" rests on asserted constants |
| 4 | Exact filtered kNN inside a Postgres index, filter columns beside the codes | **Fails as worded; holds with narrowing** | pg_pinecone stores a filter column beside each RaBitQ code and is exact for narrow filters (Oct 2026); KNN-GiST + btree_gist; Faiss Panorama + IDSelector; Zarc |
| 5 | One compact code stream serves exact and approximate search | **Fails as a novelty claim** | Weber & Böhm 2000; Hydra 2019; CertEx + Lychee; IVF-Panorama; ClickHouse QBit; any IVF-Flat |

The single most damaging item the team's notes missed: **pg_turbovec**. It is a shipping Postgres
index AM whose index holds only compact codes and which sets `xs_recheckorderby = true` so the
executor recomputes exact distances. It falsifies the categorical sentence in claim 2 and shows the
"codes-only index + executor recheck" architecture is not new in Postgres. What it lacks is exactly
what the team has: a sound, finite lower bound (it advertises minus infinity and its candidate set is
approximate). Runner-up: **CertEx**, which removes most of claim 3's framing.

---

## Source audit: who sets `xs_recheckorderby`?

Default branches fetched 2026-11-27 and grepped.

| Extension | File (line) | `xs_recheckorderby` | Notes |
|---|---|---|---|
| pgvector | `src/hnswscan.c` (331–332), `src/ivfscan.c` (720–721) | false | never fills `xs_orderbyvals` |
| VectorChord | `src/index/vchordrq/am/mod.rs` (628–629), `src/index/vchordg/am/mod.rs` (434–435) | false | reranks inside the AM, lazily, in order of RaBitQ lower bounds |
| pgvectorscale | `pgvectorscale/src/access_method/scan.rs` (412); also tags 0.0.1, 0.0.2, 0.2.0, 0.4.0, 0.5.1, 0.7.0 | false | in-AM resort buffer; `xs_recheck = true` only for label quals |
| pg_vectorsearch (PRISM) | `src/pg/scan.c` (653–655) | false | fills `xs_orderbyvals[0]` with its own distance; learns LIMIT through an executor hook (`scan_bound.c`) |
| pg_pinecone | `pg_pinecone/src/local/scan.rs` (788), `src/am.rs` (2693) | false | module header weighs the reorder queue and rejects it because a RaBitQ estimate is not a sound lower bound |
| Lantern | `lantern_hnsw/src/hnsw/scan.c` (332–333) | false | |
| pg_embedding | `embedding.c` (368) | false | |
| pgvecto.rs | `src/index/am.rs` (372) | false | |
| PASE | `ivfflat/ivfflat_scan.c` (246–247), `hnsw/hnsw_scan.c` (115–116) | false | |
| **pg_turbovec** | `src/index/scan.rs` (v2.15.0, PGXN source) | **true** | advertises `-inf` as the ORDER BY value, so every tuple is queued and re-ranked at end of scan |
| contrib/cube (GiST) | `cube.c` `g_cube_distance` | n/a | leaf distances are exact, no recheck needed; `CUBE_MAX_DIM` = 100 |
| core GiST polygon/circle, PostGIS >= 2.2 | — | true (via opclass `distance` recheck) | the protocol's original users |
| ParadeDB | — | n/a | Custom Scan (`TopKScanExecState`), not an ordered index scan |
| AlloyDB ScaNN, Azure pg_diskann / HorizonDB, Lakebase, EDB, PolarDB | — | **[unverified]** closed source | |
| PostgreSQL-V, pg_sphere, pg_trgm | — | **[unverified]** not inspected | |

Sources: https://github.com/pgvector/pgvector/blob/master/src/hnswscan.c ·
https://github.com/tensorchord/VectorChord/blob/main/src/index/vchordrq/am/mod.rs ·
https://github.com/timescale/pgvectorscale/blob/main/pgvectorscale/src/access_method/scan.rs ·
https://github.com/timescale/pg_vectorsearch/blob/main/src/pg/scan.c ·
https://github.com/pinecone-io/pg_pinecone/blob/main/pg_pinecone/src/local/scan.rs ·
https://github.com/lanterndata/lantern/blob/main/lantern_hnsw/src/hnsw/scan.c ·
https://github.com/neondatabase/pg_embedding/blob/main/embedding.c ·
https://github.com/tensorchord/pgvecto.rs/blob/main/src/index/am.rs ·
https://github.com/alipay/PASE/blob/master/ivfflat/ivfflat_scan.c ·
https://api.pgxn.org/src/pg_turbovec/pg_turbovec-2.15.0/src/index/scan.rs ·
https://github.com/postgres/postgres/blob/master/contrib/cube/cubedata.h

---

## Claim 1 — "first index access method for Postgres (and any production vector database) that returns provably exact kNN faster than a scan"

**Verdict: fails as worded; a narrowed version holds.**

1. **Exact indexed kNN is old in Postgres.** KNN-GiST (9.1) gave ordered index scans; `contrib/cube`
   has supported `ORDER BY c <-> q` with exact leaf distances since 9.6 (version from memory), up
   to 100 dimensions (https://www.postgresql.org/docs/current/cube.html). PostGIS has returned true-distance kNN from
   an index through the executor recheck since 2.2 on PG 9.5
   (https://www.postgresonline.com/journal/archives/350-postgis-2.2-leveraging-power-of-postgresql-9.5.html).
   `mtree_gist` (2019) indexes int/float arrays under a metric and reports kNN well ahead of a
   sequential scan (https://github.com/ggombos/mtree, https://doi.org/10.1109/informatics47936.2019.9119265).
   These are opclasses on GiST rather than new AMs, and none is usable at 768 d, but the sentence as
   written says "first index ... for Postgres ... exact kNN faster than a scan" with no dimension
   qualifier. It needs one. Hiding behind the word "access method" would be a technicality.
2. **pgvector itself documents exact-through-an-index**: IVFFlat with `probes = lists` is exact, and
   the README says the planner then stops using the index because it is not faster. So the
   "faster than a scan" clause is doing all the work; say so.
3. **"Provably" is not earned.** There is no written proof. `scan.rs` has a header comment sketching
   the inequality chain and a `guard` term whose `4e-6` factor is asserted, not derived; `am.rs`
   asserts that pgvector's float4 sums are within `(dim + 8) / 2^24` relative. The evidence is a test
   suite (5 to 3,000 synthetic rows) plus equality with ground truth on Cohere queries. That is
   "bound-checked and tested", not "proven". The crate being named `proven` does not help.
4. **"Exact" means "same as Postgres's scan", not mathematically exact.** The bounds are widened to
   cover pgvector's float4 arithmetic, so the output matches `seqscan + sort` with the same
   operator. Errpedia (arXiv 2611.22474) reports that pgvector 0.8.7's own exact search returns a
   mathematically wrong top-10 on 359 of its 1,616 adversarial queries (my sum of its table row).
   The honest claim is equivalence to the sequential scan.
5. **"Any production vector database".** I also found none that prunes with deterministic bounds:
   exact modes in Qdrant, Vespa, Weaviate, Lucene/Elasticsearch, ClickHouse (QBit at full
   precision), pg_pinecone (below 10,000 rows) and pg_turbovec (flat) are brute force or
   approximate. But (a) Faiss ships exactly this (Panorama, `IndexIVFFlatPanorama` since 1.13.0,
   2025-11-11; flat, HNSW, refine and inner-product variants through 1.14.0), and excluding it
   because Faiss is a library is a definitional dodge; (b) the comparison is asymmetric: `engine/`
   is untracked, the journal calls the index read-only, the Postgres measurement is 100k rows on one
   laptop; (c) coverage gaps remain: Milvus/Knowhere, OpenSearch (which embeds Faiss), Oracle,
   SQL Server, Elasticsearch internals **[unverified]**.
6. **Vendors already claim the property, loosely.** PRISM's architecture doc says its RaBitQ bound
   guarantees no false negatives; VectorChord's reranker consumes candidates in lower-bound order
   and with all lists probed is exact with high probability
   (https://github.com/timescale/pg_vectorsearch/blob/main/docs/architecture.md,
   https://deepwiki.com/tensorchord/VectorChord/3.1.2-search-and-query-processing [secondary]).
   Those bounds are probabilistic, so the team's distinction (deterministic) is real, but a reader
   will ask for the head-to-head and the journal does not have it: vchordrq was run at 40/80/160 of
   316 lists, never at all lists.
7. **The probabilistic route is faster.** PQR-Search (arXiv 2611.07579) treats exact search as the
   `tau = 1` case of a per-query guarantee and reports about 26x over Faiss exhaustive in batch; a
   RaBitQ full scan with exact quantiles gets 12–20x. The kernel's 16x over Faiss flat at 1M buys
   determinism, not speed. Position it that way.

**Closest prior art.** Faiss Panorama (https://arxiv.org/abs/2510.00566,
https://github.com/facebookresearch/faiss/blob/d81584d5/faiss/impl/Panorama.h): same PCA basis,
same level-wise scan, same Cauchy–Schwarz tail bound, same nearest-list-first ordering, exact at
epsilon = 1. Differences: float32 levels (no compression), no rounding allowance (its own tests
tolerate a 1e-3 mismatch against `IndexFlat` because the two compute distances in different
orders), no upper bounds, not a database index. In Postgres the closest is pg_turbovec (below).

**Allowed wording.** "To our knowledge the first Postgres index for high-dimensional embedding
vectors (pgvector's `vector`, measured at 768 dimensions) that returns the same top-k as a
sequential scan at lower cost, using deterministic bounds rather than probabilistic ones. The
pruning rule is Faiss Panorama's; exact kNN indexes for low-dimensional types (cube, PostGIS) have
existed in Postgres for a decade." Drop "first of its kind". Replace "provably" with "bound-checked;
equal to brute force on every query tested" until a written error analysis exists. Replace "any
production vector database" with the list actually checked.

## Claim 2 — "uses Postgres's own protocol for lossy ordered index scans ... No vector index for Postgres does this; they all return approximate order with recheck off"

**Verdict: the categorical sentence is false; a narrower one holds.**

- **pg_turbovec** (PGXN, v2.16.4 on 2026-11-23; mirror https://codeberg.org/gregburd/pg_turbovec)
  is an index AM over 1–4-bit codes. Its `amgettuple` sets `xs_recheckorderby = true` on every
  tuple and writes `-inf` into `xs_orderbyvals`, so the executor fetches each heap row, recomputes
  the operator and re-sorts [source]. Docs describe this as the always-on reorder queue
  (https://pgxn.org/dist/pg_turbovec/docs/PRODUCTION.html). The source comment records that the
  author considered advertising a tighter bound and rejected it as pointless for a design that
  returns a fixed approximate candidate set. Its README is candid: "even this flat index is an
  approximate search". Difference from the team: no sound bound, no exactness; same flag, same
  "index holds no vectors" consequence.
- **pg_pinecone** (Apache-2.0, 0.10.0, 2026-10-17). The header of `local/scan.rs` is a design note
  on exactly this mechanism: the reorder queue is only correct if every reported value is a
  provable lower bound; a RaBitQ estimate is not; so they rescore inside the AM and leave the flag
  false. That note is the best independent statement of why the team's approach needs deterministic
  bounds, and it shows the idea was on the table and declined for lack of one. (The note names
  pgvectorscale as a precedent for the flag; the tags I checked do not support that.)
- **The protocol is GiST's.** The contract (distance never above the true value, set recheck,
  executor recomputes and reorders) is documented for GiST opclass `distance` functions
  (https://www.postgresql.org/docs/current/gist.html) and was added in 9.5 for PostGIS. Greg Burd's
  2026-10-07 pgsql-hackers patch documents it for AM authors
  (https://www.postgresql.org/message-id/179141165048.1715502.3430172911968169759%40burd.me).
  "Postgres's own protocol" is right; "nobody uses it for vectors" is not.
- Everyone else sets it false (table above). pgvector #359 discusses the executor recomputing
  ORDER BY values; I found no pgvector proposal to adopt the recheck **[unverified: not exhaustive]**.

**What survives.** Among Postgres vector indexes I could read, this is the only one whose ORDER BY
values are finite, sound lower bounds on the operator's result. That is what makes the executor's
output exactly ordered and lets the scan stop before reading everything.

**Costs the team inherits and should state.**
- *ctid projection bug.* Rows that pass through the reorder queue project an invalid `ctid` on
  stock PG 13–18 (https://www.postgresql.org/message-id/0498c10f-839b-4f68-9994-c29b454e55a4@app.fastmail.com).
  Any harness or user query doing `SELECT ctid ... ORDER BY ... LIMIT` is affected. Whether the fix
  was committed is **[unverified]**.
- *LIMIT blindness.* The executor may release a queued row only once the index has reported a
  bound at or above that row's distance, or the scan has ended. With `proven.k = 10` and `LIMIT 10`
  the ~17 returned bounds are all at or below the k-th upper bound, so the tenth row will often
  need the second, 4x search before it can be emitted. PRISM solves the same problem with an
  executor hook; pg_pinecone fixes the pool. **[unverified: from reading `am.rs`, not measured]** —
  worth a counter in the benchmark.
- Lossy ordering is not available to index-only scans, and every candidate costs a heap fetch,
  detoast and operator call.

**Allowed wording.** "The index uses the executor's lossy-ORDER-BY recheck (`xs_recheckorderby`),
which GiST and PostGIS have used since 9.5. One other Postgres vector index, pg_turbovec, sets the
same flag but advertises minus infinity and re-ranks an approximate candidate set; ours reports
true lower bounds, which is what makes the result exact. pgvector, VectorChord, pgvectorscale,
pg_vectorsearch, pg_pinecone, Lantern, pg_embedding, pgvecto.rs and PASE leave it off (source
checked 2026-11-27); closed-source systems could not be checked."

## Claim 3 — "certified bounds from quantized compact codes at 768–1536 dimensions, with rounding handled rigorously, are new in practice"

**Verdict: holds only after substantial narrowing.**

- **CertEx** (Zhao, arXiv 2610.21325, 2026-10-15; code https://github.com/hpdic/libcertex) is the
  same idea one scalar type over. It stores a half-precision PCA projection plus the residual norm
  per vector, bounds the rounding error of both operands with Cauchy–Schwarz on stored error norms
  (the same split as `scan.rs`'s `norm * err` term), adds an accumulation allowance for fp32, and
  proves no true neighbour is excluded. Evaluated on sixteen datasets including 768-d (CLIP-L,
  DINOv2-B, DataComp images and captions), 1024, 1152 and 4096 d. Its code is 2(m+5) bytes per
  vector, i.e. 1,024–1,280 bytes at 768 d, against the team's 843. Dismissing it as "fp16 on GPU"
  understates it: it is a reduced-precision code with a rigorous rounding certificate at embedding
  dimensionality, published six weeks ago. Real differences: int8 with integer dot products, several
  levels with early exit, both lower and upper bounds, CPU.
- **Zarc** (arXiv 2611.29252, 2026-11-22) extends CertEx to a billion vectors, cosine and inner
  product, filtered queries and updates, still exact.
- **"VA+-file is low-dimensional" is wrong on the evidence.** The Hydra study ran VA+file for exact
  search on series of length 128 to 16,384 and on Deep1B, and found it among the best
  (https://vldb.org/pvldb/vol12/p112-echihabi.pdf); the follow-up used it on Sift1B and Deep1B
  (http://www.vldb.org/pvldb/vol13/p403-echihabi.pdf). It is KLT/DFT plus scalar quantization with
  deterministic cell bounds, the direct ancestor. The accurate statement is "not shown on
  768–1536-d neural text embeddings, and its pruning on Deep1B was poor".
- **FEXIPRO** (SIGMOD 2017): SVD, integer-quantized upper bounds with explicit rounding slack,
  exact MIPS, at recommender dimensionality **[from note 03 and memory, not re-read]**.
- **Paimon IVF-RQ** (https://paimon.apache.org/docs/vector-index/ivf-rq.html): a sign-plane
  estimate with a deterministic error bound, f64 accumulation, f32 guards and outward rounding.
  Rounding is handled as carefully as the team's, in a shipping Apache project; but the bound is to
  the full-code estimate, not the true distance, and the index is approximate.
- **Bit-plane dispersion scan** (https://austegard.com/experiments/bitplane-scan/web/): exact
  top-K over int8 by bit planes with provable bounds and a float32 guard; exact with respect to the
  int8 scores, no PCA, a personal experiment.
- **Evidence gaps in the team's own claim.** (a) `log.tsv` contains only `cohere-100k` and
  `cohere-1m`: nothing at 1536 d was measured, so "768–1536" is unsupported. (b) "Rigorously" rests
  on constants asserted in comments (`4e-6`, `(dim + 8) / 2^24`, `4 * unit` for cosine) with no
  derivation. CertEx derives its accumulation constant from a cited analysis; PQR-Search has an
  appendix on floating-point soundness. (c) "Certified" suggests a certificate is emitted; the
  kernel returns bounds, the access method exposes none of them to the user.

**Allowed wording.** "Deterministic lower and upper distance bounds from multi-level int8 codes in
a PCA basis, with explicit allowances for weight rounding, code error, the unread tail, a
non-orthonormal basis and float arithmetic, on CPU, demonstrated on 768-dimensional text
embeddings. Closest prior work: CertEx (fp16, one level, GPU), VA+-file (KLT plus scalar
quantization), FEXIPRO (integer bounds for MIPS), Panorama (float levels, no rounding allowance).
We found no earlier CPU implementation that does this from int8 codes at this dimensionality."
Not allowed: "768–1536" before a 1536-d run; "rigorous" or "certified" before the error analysis is
written down.

## Claim 4 — "exact filtered kNN inside a Postgres index: filter columns stored beside the codes, quals evaluated to a bitmap, the bound-driven scan restricted to it"

**Verdict: fails as worded; holds with narrowing.**

- **pg_pinecone** (https://www.pinecone.io/blog/introducing-pg-pinecone/, 2026-10-27;
  https://docs.pinecone.io/guides/pg-pinecone/storage-engines) is a multicolumn Postgres AM
  (`amcanmulticol`, vector first, then one filter column) that stores the filter value beside each
  row's RaBitQ code (the record grows from 116 to 125 bytes) and skips blocks with no match. For
  filters estimated at 3% of rows or fewer it walks every list, collects the matching TIDs from the
  stored values and rescores all of them from the heap, so the answer is exact by construction;
  above that it is approximate. Equality only, one column (integer or text types). This is "exact
  filtered kNN inside a Postgres index with the filter column beside the codes", a month earlier.
  Note 01 does not mention it.
- **KNN-GiST + btree_gist**: a multicolumn GiST index on `(category, cube_or_geometry)` has
  answered `WHERE category = x ORDER BY v <-> q LIMIT k` exactly from one index since 9.1. Low
  dimension only.
- **pgvectorscale**: `diskann (embedding, labels smallint[])`, filter stored in the index,
  approximate. **pgvector #259** carries a 2023 design for `hnsw (embedding, category_id)`.
- **pg_turbovec**: a TID allowlist pushed into the scan kernel; approximate.
  **ParadeDB**: filter bitset checked before a vector is loaded, inside one index, approximate,
  via Custom Scan. **AlloyDB**: inline filtering consults a bitmap from a B-tree inside ScaNN
  (approximate); adaptive filtering falls back to exact kNN over the B-tree result, outside the
  vector index (https://docs.cloud.google.com/alloydb/docs/ai/adaptive-filtering).
  **Azure DiskANN**: exact scan below about 1% selectivity, per note 01.
  **VectorChord prefilter**: per-candidate heap check, approximate.
- **The mechanism exists outside Postgres.** Faiss Panorama's `progressive_filter_batch` takes an
  `IDSelector` and then prunes by bound: a bound-driven exact scan restricted to a selector. Zarc
  answers filtered queries exactly with certified bounds on GPU. PQR-Search covers filters with a
  probabilistic guarantee **[per note 03, not re-verified]**.
- **Other engines are exact under filters only by brute force over the filtered set**: Qdrant
  (below `full_scan_threshold`), Weaviate (flat-search cutoff), Vespa (below the approximate
  threshold), Lucene (exact fallback when the graph visit budget is exceeded). Verified in their
  docs. Milvus, turbopuffer, LanceDB, DuckDB VSS, ClickHouse, Oracle, SQL Server 2025, MariaDB and
  SingleStore are the same in my understanding **[unverified this session]**.
- **Evidence gap.** The journal has no filtered experiment. The only check is one kernel unit test
  (`a_filter_gives_the_top_k_of_the_rows_it_includes`). There is no Postgres-level number, no
  selectivity sweep, and the opclasses cover only int4/int8 with five comparisons (no text, arrays,
  IN lists, OR, IS NULL).

**What survives.** Exactness at any selectivity (pg_pinecone is exact only when the filter is
narrow), range predicates on several columns, and pruning by bounds instead of rescoring every
match.

**Allowed wording.** "Filter columns (int4/int8 comparisons) are stored in the index and applied
as a bitmap before the bound-driven scan, so filtered results equal a filtered sequential scan at
any selectivity. pg_pinecone already stores one equality filter column beside its codes and is
exact for narrow filters by brute-force rescoring; pgvectorscale stores labels. Ours differs in
staying exact for wide filters and ranges. Not yet benchmarked."

## Claim 5 — "one compact code stream serves exact and approximate search"

**Verdict: true as a description, fails as a novelty claim.**

- Weber & Böhm, "Trading Quality for Time with Nearest-Neighbor Search" (EDBT 2000,
  https://doi.org/10.1007/3-540-46439-5_2): approximate variants run on the same VA-file that
  serves exact search.
- Echihabi et al. 2019 (http://www.vldb.org/pvldb/vol13/p403-echihabi.pdf): exact indexes built on
  quantized summaries (VA+file, iSAX2+, DSTree) extended to approximate search by visiting only
  `nprobe` leaves; exact is the limiting case.
- **CertEx + Lychee** (same library, same screening rows): CertEx screens every vector and is
  exact; Lychee (arXiv 2610.30697) screens only the probed inverted lists and returns exactly the
  top-k of those lists. That is the team's "approximate = scan only the nearest lists" to the letter.
- `IndexIVFFlatPanorama`: `nprobe` and epsilon; exact at `nprobe = nlist`, epsilon = 1.
- ClickHouse QBit (https://clickhouse.com/docs/reference/data-types/qbit): one bit-plane stream,
  precision chosen per query, exact at full precision. No bounds or pruning.
- Any IVF-Flat (pgvector: `probes = lists` is exact); RaBitQ indexes with all lists probed are
  exact with high probability.

Note 02 §9.3 lists "certified exact and approximate top-k from the same compressed stream" as
unexplored. CertEx/Lychee contradict that unless fp16 PCA projections are ruled out as
"compressed", which would be special pleading.

**Allowed wording.** "The same codes serve both modes: scanning every list gives the exact answer;
scanning fewer gives the exact top-k of the lists scanned, as in Lychee and IVF-Panorama." No
"first", no "new".

---

## The named items: do they exist, and what do they really do?

| Item | Exists? | What it really is |
|---|---|---|
| PQR-Search, arXiv 2611.07579 | yes (Loh & Lee, 2026-11-05; extended version of an ICDE 2027 submission) | Per-query `Pr[Recall < tau] <= delta` over a secret random rotation; exact search is `tau = 1`. 1-bit codes of rotated IVF residuals, exact Beta quantiles, every vector tested. About 26x Faiss exhaustive in batch, 2.5x the latency of HNSW tuned to 0.99. Probabilistic, not deterministic; cannot use PCA. Filter support and `tau = 1` numbers **[unverified]** |
| Chiang, Zenodo 22682254 | yes (v2, 2026-09-09) | PCA-truncation cascade plus k-means ball bound, exact, float projections. SIFT1M, GIST1M, DBpedia-OpenAI-1M (1536 d), DEEP10M. 3.9–20.8x less work; wall-clock 2.6x (128 d) to 6.2x (960 d); loses in RAM at k = 100; out of core 7–17x over a disk scan. Single author, unreviewed, NumPy baselines |
| Panorama in Faiss | yes | `IndexIVFFlatPanorama` 1.13.0 (2025-11-11); `IndexFlatL2Panorama`, `IndexHNSWFlatPanorama` 1.13.1; `IndexRefinePanorama` 1.13.2; inner product 1.14.0 (2026-03-02). Float levels; accepts an `IDSelector`; tests tolerate small mismatches against `IndexFlat`, so it is exact in real arithmetic only |
| SOLO, arXiv 2610.02387 | yes (Chávez, 2026-10-01) | Inverted file over a random sample; "certified recall" is an identity for *expected* recall on the sampled query workload. Not per-query, not exact. Not a competitor for exactness |
| CertEx / Lychee / Zarc | yes (2610.21325, 2610.30697, 2611.29252; one author; `libcertex`) | fp16 PCA projection + residual norm + rounding certificate; exact kNN on GPU (CertEx), exact within probed lists (Lychee), billion-scale with filters and updates (Zarc). 768–4096 d covered |
| Paimon IVF-RQ | yes (docs, `apache/paimon-vector-index`) | Approximate IVF with 1–8-bit planes; sign-plane pass with a deterministic, outward-rounded bound relative to the full-code estimate. No raw vectors, no exact mode |
| ClickHouse QBit | yes (docs, blog) | Bit-plane storage of Int8/BFloat16/Float32/Float64 vectors; query picks how many planes to read. O(n), approximate below full precision, no bounds |
| pg_turbovec | yes (PGXN 2.16.4; note 01 cites v1.20.x, stale) | TurboQuant 2–4-bit or 1-bit sign codes, flat or IVF, `xs_recheckorderby = true` with `-inf`, TID allowlist. Approximate by its own account |
| Errpedia, arXiv 2611.22474 | yes | 1,616 adversarial queries (d = 128, k = 10); all 20 "exact" configurations fail at least one; pgvector 0.8.7 passes 1,257 of 1,616 (category-averaged 74.8%). Authors **[unverified]** (search metadata looked wrong) |
| Bit-plane dispersion scan | yes | WebGPU experiment, exact int8 top-K by bit planes |
| pg_pinecone | yes (Apache-2.0, 0.10.0) | IVF + RaBitQ AM with one in-index equality filter column; exact for narrow filters and for tables under 10,000 rows |
| PDXearch for DuckDB | yes (https://github.com/Noorts/PDXearch; MSc thesis, July 2026) | Experimental pre-filtered IVF with PDX dimension pruning, default u8 quantization, `n_probe = 0` probes everything. Whether its f32 full-probe mode is exact is **[unverified]** |

## What the team should cite or benchmark that the notes missed

Benchmark, same table and queries, in Postgres:
1. **VectorChord `vchordrq` with all lists probed** (and epsilon at its maximum): the existing
   "exact with high probability" configuration. The journal stops at 160 of 316 lists.
2. **pg_turbovec flat** (`lists = 0`, 4-bit) with a `search_k`/`oversample` sweep: the other
   codes-only index that relies on the executor recheck.
3. **pg_pinecone native**, unfiltered and with `filter_column`, at 1%, 3%, 10% and 50% selectivity.
4. **pgvector IVFFlat with `probes = lists`**, index forced: the trivial exact-through-an-index baseline.
5. **PRISM with `nprobe` = all lists**.
6. **Faiss `IndexIVFFlatPanorama` behind a PCA pre-transform at `nprobe = nlist`**: the journal
   compares only "Panorama flat, 16 levels"; the IVF variant is the one the paper reports as fastest.
7. **PQR-Search at `tau = 1`** with a small delta.
8. **A 1536-d corpus** (DBpedia-OpenAI-1M, as Chiang and pg_turbovec use), **k = 100**, **an
   out-of-distribution query set**, and **1M rows in Postgres**. Until then the claims are for
   Cohere 768 d, k = 10, 100k rows.

Cite: KNN-GiST recheck (PG 9.5) and the GiST distance contract; PostGIS 2.2; `contrib/cube`;
`mtree_gist`; Burd's two pgsql-hackers threads; pg_pinecone's design note on the reorder queue;
Weber & Böhm 2000; both Hydra papers; FEXIPRO; CertEx, Lychee, Zarc; Paimon IVF-RQ; Errpedia;
pgvector #259.

## Found while reading the code (outside novelty, passed on)

- The journal says inserts are refused; `am.rs` has a delta, vacuum and filter columns. Either the
  journal is stale or the code is ahead of what was measured. Claims should cite measured state.
- Searches read a memory-mapped cache file under `$PGDATA/pg_proven/`, not buffer-managed pages.
  That is a legitimate design (PostgreSQL-V does similar) but weakens "lives in the index's pages"
  as a selling point; say it plainly.
- `proven.recall` is calibrated on the index's own rows at build time: an empirical target, not a
  guarantee. Do not let it sit next to the word "proven" unqualified.

## Not verified

- Closed-source systems' recheck behaviour (AlloyDB, Azure pg_diskann/HorizonDB, Lakebase, EDB, PolarDB).
- PostgreSQL-V, pg_sphere, pg_trgm scan flags.
- Whether OpenSearch or Milvus expose Faiss Panorama.
- PQR-Search's filter support and `tau = 1` speedups; FEXIPRO details; Errpedia's author list.
- Exact-filtered semantics of Milvus, turbopuffer, LanceDB, DuckDB VSS, Oracle, SQL Server 2025,
  MariaDB, SingleStore (general knowledge, not re-fetched).
- Whether the `ctid` fix has been committed to PostgreSQL.
- pgvectorscale between tagged releases (pg_pinecone's note calls it a precedent for the recheck
  flag; seven tags from 0.0.1 to main say otherwise).
- My reading that `LIMIT k` with `proven.k = k` usually triggers a second search: from the code, not run.
