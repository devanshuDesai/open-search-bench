# Transferable ideas from mathematics and theory, for the bitbm25 kernel

Research notes, 2026-11-20. Scope: scan mathematics and theoretical computer science for ideas that
give an exact full-text kernel (64-row bitmap blocks, one bound byte per (term, block), exact BM25,
hosted by Postgres and analytics engines) a real, testable advantage, and reject decoration.

Confidence tags: **[V]** verified (I read the primary source or the local file and it says this, or
I measured it here with a read-only probe), **[L]** likely (secondary source or strong inference),
**[U]** unverified (from memory, not re-read), **[E]** my own estimate or derivation that still
needs the experiment.

Method. 18 Exa searches; primary texts for Fagin-Lotem-Naor, Fagin's overview (TA_Z), Vigna
(quasi-succinct), Ottaviano-Venturini (PEF), Pibiri (slicing), IO-Top-k, Tziavelis et al. (any-k),
Grand et al. (Lucene impacts), Mouratidis et al. (k-skyband), Konow et al. (inverted treaps),
Farina et al. (word self-indexes), Petri et al. and the NYU threshold papers, Bahri et al. (EVT),
Barbay-Kenyon, Graf-Lemire, the Ribbon paper, the Snowflake pruning paper and the Cursor / GitHub
Blackbird write-up. I read them through the search tool's extracted text (abstract plus the
sections the facts below come from), not always end to end; where I saw only an abstract the source
list says so. Local: `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` and the sibling notes in this
directory. No builds and no benchmarks. Read-only probes against the benchmark's oracle DuckDB
files (`nice 15`, 2 threads, at most 1 GB, each well under a minute; appendix A). The probes count
entries, blocks and bits; **none of them measures time**, and every time figure below is an
estimate.

Sibling notes already cover a lot of ground that theory touches (pruning.md, compression.md,
positions.md, reordering.md, bench-method.md, oltp.md, dictionary.md). I read them before ranking,
and say for every idea what is new relative to them. Where my measurements confirm, sharpen or
contradict a sibling note, section 2.3 says so explicitly.

---

## 1. Summary

1. **Most of the candidate list is decoration for this kernel.** Tropical algebra, GraphBLAS /
   SpMV formats, FFT matching, wavelet trees / compressed suffix arrays / r-index, grammar
   compression, ANS, fuse / ribbon filters, onion layers, space-filling curves and number-theoretic
   positional signatures either restate what the engine already does or lose to a simpler
   structure. Section 2.2 gives the reason and a source for each. Three areas pay: Fagin's
   threshold-algorithm theory (with its certificate / instance-optimality notions), dominance
   structure of the BM25 formula (it is a Moebius map in the length statistics), and the
   sampling self-similarity of top-k work.
2. **Own measurement: the kernel inspects 340 block entries for every block that any bound-based
   algorithm must open.** On 16 benchmark OR queries (2 to 4 terms, top-10, Wikipedia 4.64M rows):
   entries walked today 1,278,768; MaxScore essential lists under an oracle threshold 228,436
   (17.9%); a single threshold scan of one required term's bound bytes 53,063 (4.15%); the shortest
   certificate (min-plus optimum) 36,907 (2.9%); blocks that must be opened 3,764. [V]
3. **Those quantities scale differently with collection size.** Fitted on nested prefixes from 145K
   to 4.64M rows: entries walked N^1.03, essential lists N^0.80 (median 0.96), min-plus certificate
   N^0.39 (median 0.43), single-driver scan N^0.29, blocks that must be opened N^-0.01. So at 150M rows the
   per-block scoring work for top-10 is about what it is today, and everything that walks lists
   grows 28 to 32 times unless it is turned into a threshold scan. [V counts, E for the 150M reading]
4. **The top-k threshold of an OR query is almost always the threshold of its AND.** Running the
   conjunction first gave theta0 / theta = 1.000 on 16 of 16 queries; scoring each term's ten
   highest-bound blocks ("champions") gave a mean of 0.728 and reached 0.9 on 3 of 16. In Fagin's
   terms the conjunction is a "wild guess", exactly the move his optimality theorem has to exclude
   because it can beat the threshold algorithm. [V]
5. **Under average-length drift, bounds transform by a Moebius map, not by a scale factor.** With
   r = avgdl_now / avgdl_then >= 1 and K = k1 + 1, a stored bound x becomes at most
   K r x / (K + (r - 1) x). On 1.14M real (term, block) entries at r = 1.5 the kernel's current
   rule (multiply by r) is 46.7% above the true new maximum for the top 1% of blocks; the Moebius
   map is 1.4% above. Zero bytes, one 256-entry table per segment per query. [V, proved and checked]
6. **The k/N scaling collapse (bench-method.md) holds in natural row order, but only in aggregate.**
   Predicting workload totals at N from a prefix of N/8 or N/32 with k scaled down by the same
   factor is within 1.33x when the scaled k is at least 8 (median per-query error x1.11 to x1.13),
   and off by x1.8 to x1.9 per query at scaled k = 1. Extreme-value extrapolation of the threshold
   itself fails: median error 16.6%, range -39% to +30%, one catastrophic miss. [V]
7. **Independent confirmation of the size floor.** My occupancy model on the real df histogram gives
   7.60 bits per posting for docids on Wikipedia and 1.76 for tf (compression.md: 7.62 and 1.67),
   43.6 bits for the current layout (compression.md: 41.7 by a different method), and plain
   Elias-Fano at 8.11. The waste sits in terms with density between 1/4096 and 1/16: 62.6% of
   postings at 50.5 to 56.8 bits each against a floor of 6.4 to 11.1. [V]
8. **Prior art found for a sibling's "not found".** The low-bits positional prefilter of
   positions.md 4.4 exists in code search: GitHub's Project Blackbird, described by Cursor in March
   2026, stores per posting an 8-bit mask of positions mod 8 and tests adjacency by shifting one
   mask and AND-ing. Word-level use in a BM25 engine still appears to be new. [V]
9. **Six ideas, ranked** (section 3): (1) guess-and-certify OR: conjunction first, then a threshold
   scan of one required term's bound bytes, with a min-plus plan when no term is required; (2) a
   certificate scorecard in the harness (work divided by provable lower bounds); (3) the Moebius
   drift table; (4) the collapse ladder with corrected pass criteria; (5) whole-list Elias-Fano
   aligned to 64-row blocks with select-based seeks and a contiguous bound column; (6) K-skyband
   champion lists (defer).

---

## 2. Findings

### 2.1 Own measurements

All on `/Volumes/ExternalData/repos/open-search-bench/data/paradedb-wikipedia/oracle.duckdb`
(4,640,493 rows, 3,964,575 terms, 586,083,525 postings, ids 0..N-1 in corpus order, so block =
id // 64) and `data/msmarco-5000000/oracle.duckdb` (5,000,000 rows, 1,261,348 terms, 200,909,722
postings). BM25 with k1 = 1.2, b = 0.75, the kernel's idf, avgdl = 286.778 (Wikipedia). Bounds are
quantized exactly as the kernel does: ceil(tf_part / ((k1 + 1) / 255)) [V lib.rs:80-83].

#### 2.1.1 Information floor and layout model (from the df histogram only)

Model: rows in random order, so a term of density p = df / N puts Binomial(64, p) rows in each
block. "Floor" = log2 C(N, df) per term. "EF" = Elias-Fano, df * l + df + N / 2^l bits with
l = floor(log2(N / df)), or an N-bit bitmap if smaller. "EF6" = the same with l forced to at least
6, so that a bucket is a whole number of 64-row blocks. "Tiered" = Elias-Fano over occupied block
ids plus, per block, a 4-bit count and min(6c, 64) bits. "Best" = cheapest of EF6, tiered, bitmap,
per term. "Current" = 48 bits per single, 136 bits per multi plus 8 per row (this includes the tf
and bound bytes; the other columns are docids only).

| Wikipedia band (p = df/N) | terms | share of postings | floor | EF | EF6 | tiered | best | current |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| df <= 6 | 3,282,697 | 0.97% | 21.54 | 23.02 | 23.02 | 27.02 | 23.02 | 48.00 |
| p < 1/4096 | 652,951 | 7.19% | 15.99 | 16.55 | 16.55 | 20.52 | 16.55 | 48.14 |
| 1/4096 to 1/256 | 24,276 | 18.08% | 11.05 | 11.55 | 11.55 | 15.18 | 11.55 | 50.55 |
| 1/256 to 1/64 | 3,350 | 20.23% | 8.36 | 8.86 | 8.86 | 11.11 | 8.86 | 56.82 |
| 1/64 to 1/16 | 1,064 | 24.26% | 6.43 | 6.95 | 7.54 | 8.29 | 7.54 | 52.51 |
| 1/16 to 1/4 | 208 | 17.99% | 4.43 | 5.03 | 7.14 | 6.30 | 6.26 | 27.11 |
| p >= 1/4 | 29 | 11.29% | 1.78 | 2.03 | 7.03 | 2.19 | 2.03 | 12.32 |
| **all** | 3,964,575 | 100% | **7.60** | **8.11** | 9.20 | 10.12 | **8.48** | **43.56** |

(bits per posting) [V, model on the real histogram]

| | Wikipedia | MS MARCO 5M |
|---|---:|---:|
| model entries (singles / multis / rows in multis) | 319.0M (234.8M / 84.2M / 351.3M) | 115.6M (92.4M / 23.1M / 108.5M) |
| floor / EF / best / current, bits per posting | 7.60 / 8.11 / 8.48 / 43.56 | 7.80 / 8.29 / 8.54 / 42.05 |
| same in GiB | 0.519 / 0.554 / 0.579 / 2.972 | 0.182 / 0.194 / 0.200 / 0.984 |
| lexicon at 40.5 B per term; dl + ids at 12 B per row | 0.150; 0.052 | 0.048; 0.056 |
| model total for the current format | 3.17 GiB | 1.09 GiB |
| measured | 3.1 GB (brief); 3,082 MB (reordering.md) | brief says 2.2 GB; reordering.md 2.9 already argues that figure is stale |

The model reproduces the measured Wikipedia index within 3% (the corpus order has 7% fewer entries
than random, reordering.md 2.9). Tantivy's `.idx` file (docids + tf + skips) on the same corpus is
1,062,718,363 bytes = 14.5 bits per posting [V positions.md 2.2, local file sizes].

#### 2.1.2 Term frequencies, lengths, vocabulary growth

| | Wikipedia | MS MARCO 5M |
|---|---:|---:|
| tf = 1 / 2 / 3 / 4 | 68.82% / 14.89% / 5.71% / 2.93% | 74.27% / 17.10% / 4.38% / 2.30% |
| zero-order entropy of tf | 1.761 bits | 1.234 bits |
| tf >= 64 | 0.144% | 0.000% |
| length: mean; 1% / 10% / 50% / 90% / 99%; max | 286.8; 5 / 16 / 107 / 679 / 2,691; 44,543 | 57.6; 20 / 35 / 51 / 93 / 129; 289 |
| distinct terms at N, N/2, ..., N/64 (HyperLogLog) | 3.85M, 2.68M, 1.86M, 1.23M, 0.78M, 0.47M, 0.27M | 1.27M, 0.81M, 0.53M, 0.35M, 0.22M, 0.15M, 0.10M |
| Heaps exponent against rows: overall; per halving, largest first | 0.634; 0.52, 0.53, 0.60, 0.65, 0.75, 0.77 | 0.611; 0.65, 0.62, 0.59, 0.65, 0.60, 0.55 |

[V] The sketch is off by -3.0% and +1.0% against the exact vocabulary sizes, which is enough for an
exponent. Wikipedia prefixes are not homogeneous in length (88 postings per row in the first 72K
rows, 126 overall), so its slope against rows mixes two effects. Reading: vocabulary grows as
N^0.5 to N^0.65 here, so at 32 times the rows the lexicon is 6 to 10 times larger while postings
are 32 times larger: lexicon bytes per document fall to 0.19 to 0.30 of today's. [E]

#### 2.1.3 Scaling probe: collapse, exponents, extreme-value extrapolation

16 OR queries drawn from the benchmark's own `queries.jsonl` (5 with all terms under 1% density,
6 with a term between 1% and 10%, 5 with a term above 10%; 2 to 4 terms; 12.65M postings in all).
For every query: exact scores of all matching rows, per-(term, block) bound, and from those the
threshold theta_k, the number of *live* blocks (summed bound >= theta_k) and the MaxScore essential
entries under theta_k, for k = 1, 2, 4, ..., 1024 and for prefixes N, N/2, ..., N/32.

| id | terms | df | live blocks at N for k = 1, 4, 16, 64, 256, 1024 | rho (exponent in k at N) | exponent in N at k = 16 |
|---|---|---|---|---:|---:|
| or-280 | pocket pc | 11,629; 15,105 | 1, 5, 20, 155, 935, 1808 | 1.17 | -0.24 |
| or-206 | kidney transplant | 6,632; 2,823 | 1, 4, 17, 68, 306, 1127 | 1.02 | -0.01 |
| or-92 | clothing optional | 23,147; 9,606 | 1, 4, 35, 469, 887, 1842 | 1.18 | -0.03 |
| or-62 | danbury ct | 728; 4,640 | 1, 13, 30, 82, 255, 991 | 0.85 | 0.20 |
| or-263 | perfume bottles | 1,935; 5,316 | 1, 4, 21, 91, 314, 1062 | 1.00 | 0.03 |
| or-82 | international baseball | 355,434; 53,138 | 7, 135, 501, 1340, 6267, 17708 | 1.02 | -0.02 |
| or-288 | movie theatres | 81,546; 9,560 | 2, 9, 33, 177, 1028, 3435 | 1.13 | -0.24 |
| or-157 | little cars | 190,495; 38,039 | 13, 491, 938, 2543, 6924, 10007 | 0.78 | 0.37 |
| or-199 | table lamps | 61,981; 4,297 | 15, 89, 237, 372, 926, 1882 | 0.63 | 0.50 |
| or-281 | chicago public schools | 75,060; 333,615; 130,194 | 4, 15, 185, 1616, 9457, 21833 | 1.38 | -0.39 |
| or-14 | italian translation | 119,934; 35,408 | 18, 32, 218, 1012, 3178, 9938 | 0.99 | 0.03 |
| or-224 | law school rankings | 200,863; 474,769; 11,487 | 40, 155, 1553, 3502, 6213, 8212 | 0.78 | 0.56 |
| or-204 | term life insurance | 179,335; 511,666; 24,294 | 2, 12, 183, 1208, 3859, 9298 | 1.28 | -0.04 |
| or-228 | the progressive | 4,168,066; 31,486 | 1, 4, 18, 66, 275, 1000 | 0.99 | 0.00 |
| or-154 | the incredibles | 4,168,066; 162 | 1, 4, 17, 66, 1237, 1237 | 1.10 | -0.22 |
| or-98 | st petersburg high school | 340,746; 17,962; 476,424; 474,769 | 26, 246, 1939, 5640, 9496, 13117 | 0.85 | 0.55 |

[V] Aggregates:

- Mean rho = 1.009; mean exponent in N at k = 16 = 0.066; mean |exponent in N - (1 - rho)| = 0.114.
  The two exponents sum to about one, as bench-method.md 2.7 predicts and as Gallagher, Mackenzie
  and Moffat measured for times [L via bench-method.md].
- **Live blocks are proportional to k and roughly independent of N for these queries.** Live
  blocks per result at k = 16 range from 1.1 to 121 (median about 7): that constant is the
  looseness of summed block maxima, and it does not grow with the collection.
- theta at k = 16 grows as N^0.04 to N^0.20 (one degenerate query excluded); it is 1.15 to 1.95
  times larger at N than at N/32.
- Collapse test, workload totals of live blocks predicted from a prefix with k scaled down by the
  same factor, against the truth at N:

| prediction | scaled k | total predicted / actual | geometric-mean ratio | median per-query error |
|---|---:|---:|---:|---:|
| k = 64 from N/8 | 8 | 24,400 / 18,407 = 1.33 | 1.13 | x1.13 |
| k = 16 from N/8 | 2 | 6,968 / 5,945 = 1.17 | 0.84 | x1.28 |
| k = 8 from N/8 | 1 | 4,632 / 2,516 = 1.84 | 0.74 | x1.94 |
| k = 256 from N/32 | 8 | 68,736 / 51,557 = 1.33 | 1.10 | x1.11 |
| k = 64 from N/32 | 2 | 28,736 / 18,407 = 1.56 | 1.02 | x1.49 |
| k = 32 from N/32 | 1 | 18,336 / 11,183 = 1.64 | 1.13 | x1.83 |

- Extreme-value extrapolation. Fit a generalized Pareto distribution (method of moments) to the top
  200 scores of the N/32 prefix and read off the quantile at exceedance 10/N. Against the true
  theta between k = 8 and 16: errors of -38.8%, -29.4%, -28.9%, -19.0%, -14.1%, -10.8%, -10.6%,
  -4.4%, +0.6%, +5.4%, +10.6%, +16.6%, +17.0%, +30.0%, and -82.8% for "the incredibles" (a term
  with df = 162 has about five rows in the sample). Median absolute error 16.6%. Fitted shape
  parameters range from -0.49 to +0.49, i.e. the method cannot even decide whether the tail is
  bounded. The score of a multi-term query is a mixture over which terms are present, and the
  component that will own the top at 32 times the size is barely sampled. **Rejected.** [V]

#### 2.1.4 Certificates: how many entries must be looked at

Same 16 queries, top-10, oracle threshold. E = block entries of all query terms (what `or_blocks`
walks, lib.rs:455-480). "Essential" = entries of the MaxScore essential terms. "Min-plus" = the
shortest certificate defined in 2.4(b), optimized on a 64-step grid. "Driver" = entries of the
cheapest required term whose bound reaches its own threshold (2.4(c)). "Pass all" = blocks where
every required term passes its threshold. "Live" = blocks whose summed bound reaches theta.

| id | E | essential | min-plus | driver | pass all | live |
|---|---:|---:|---:|---:|---:|---:|
| or-280 pocket pc | 22,649 | 10,166 | 365 | 479 | 29 | 11 |
| or-206 kidney transplant | 8,748 | 2,726 | 244 | 409 | 62 | 10 |
| or-92 clothing optional | 26,612 | 8,116 | 660 | 1,403 | 125 | 15 |
| or-62 danbury ct | 4,985 | 700 | 518 | 563 | 81 | 24 |
| or-263 perfume bottles | 6,860 | 1,882 | 465 | 678 | 49 | 13 |
| or-82 international baseball | 100,561 | 31,069 | 3,735 | 6,651 | 3,189 | 282 |
| or-288 movie theatres | 52,939 | 8,693 | 297 | 348 | 119 | 23 |
| or-157 little cars | 88,306 | 26,913 | 6,763 | 8,473 | 4,950 | 680 |
| or-199 table lamps | 40,965 | 4,027 | 1,337 | 1,465 | 834 | 168 |
| or-281 chicago public schools | 164,465 | 42,075 | 7,085 | 14,609 | 4,149 | 90 |
| or-14 italian translation | 76,865 | 25,134 | 2,081 | 2,955 | 1,353 | 152 |
| or-224 law school rankings | 143,194 | 9,841 | 4,176 | 4,396 | 4,396 | 865 |
| or-204 term life insurance | 148,548 | 19,524 | 1,962 | 2,580 | 1,408 | 72 |
| or-228 the progressive | 95,012 | 22,504 | 14 | 13 | 13 | 13 |
| or-154 the incredibles | 72,669 | 161 | 11 | 10 | 10 | 10 |
| or-98 st petersburg high school | 225,390 | 14,905 | 7,194 | 8,031 | 8,031 | 1,336 |
| **total** | **1,278,768** | **228,436** | **36,907** | **53,063** | **28,798** | **3,764** |
| share of E | 100% | 17.9% | 2.9% | 4.15% | 2.25% | 0.29% |
| exponent in N (mean; median), prefixes 145K to 4.64M | 1.03; 1.02 | 0.80; 0.96 | 0.39; 0.43 | 0.29; 0.28 | not fitted | -0.01; -0.06 |

[V] At the oracle threshold at least one term was required in 16 of 16 queries, and every term was
required in 12 of 16. (The min-plus grid counts at least one entry per undescended list, which is
why it is 14 against the driver's 13 on or-228.)

#### 2.1.5 Threshold priming: champions against the conjunction

| primer | work | theta0 / theta: mean; min; share >= 0.9 |
|---|---|---|
| score every row of each term's 10 highest-bound blocks | 20 to 40 block scorings | 0.728; 0.571; 3 of 16 |
| 10th best exact score among rows that contain all query terms | one conjunction | 1.000; 1.000; 16 of 16 |
| same, rows that contain the two highest-idf terms | one 2-term conjunction | 1.000; 1.000; 16 of 16 |

[V] With the champion threshold the MaxScore partition equals the oracle's in 13 of 16 queries and
is much worse in 3 (essential share 0.584 against 0.256, 0.525 against 0.131, 0.374 against 0.066).
Rows containing all terms numbered 48 to 31,324 per query. Caveat, repeated in section 4: these are
2 to 4 term web-style queries. On the TIN benchmark's spans of 2 to 15 consecutive words the full
conjunction will often have fewer than k rows; the 2- or 3-term conjunction of the rarest words is
the fallback, and its quality on spans is not measured.

#### 2.1.6 Drift bounds, skylines, skybands

35 terms (those of the 16 queries), 1,135,621 (term, block) entries (367,953 single-row, 767,668
multi-row). "Ratio" = bound / true maximum tf_part of the block under the new average length; it
includes the byte's rounding up.

| drift r = avgdl_now / avgdl_then | all entries: linear (today) / Moebius / corner | top 1% of blocks per term: linear / Moebius / corner |
|---|---|---|
| 1.10 | 1.073 / 1.013 / 1.090 | 1.096 / 1.006 / 1.012 |
| 1.25 | 1.176 / 1.025 / 1.083 | 1.235 / 1.010 / 1.011 |
| 1.50 | 1.348 / 1.041 / 1.074 | 1.467 / 1.014 / 1.010 |
| 2.00 | 1.690 / 1.064 / 1.062 | 1.923 / 1.018 / 1.009 |

[V] "Linear" is `Stats::for_segment` (lib.rs:116-121). "Moebius" is the map of 2.4(d) applied to
the stored byte. "Corner" is tf_part(largest tf, shortest length) over the term's rows in the block,
which needs two stored numbers. All three were asserted safe on every entry at every r; the formula
was also checked on 2,000,000 random (k1, b, tf, dl, avgdl, r) tuples with r from 0.2 to 5.

- Pareto-optimal (tf, length) pairs per multi-row entry: 1 pair 34.8%, 2 pairs 39.4%, 3 pairs
  13.1%, 4 pairs 2.7%, 7 or more 9.3% (dominated by "the"); mean 2.32. This is what Lucene stores
  per block. [V]
- K-skyband of a whole term over (tf up, length down): for the 25 terms with df >= 10,000 the
  median size is 161 rows for K = 10 and 979 for K = 100; the largest is "the" with 931 and 7,790;
  "school" (df 474,769) needs 346 and 2,409. [V]

### 2.2 The candidate list, area by area

| area | verdict | reason, with source |
|---|---|---|
| Fagin's TA / NRA / CA, instance optimality | **use** | The kernel is NRA-style bound accumulation over full lists followed by best-first random access. TA is instance optimal among algorithms that make no "wild guesses" with ratio m + m(m-1) cR/cS; NRA has ratio m; a lucky wild guess can beat both (Example 6.3). TA_Z restricts sorted access to a subset Z of lists and uses the maximum grade for the rest, which is MaxScore's non-essential rule. [V Fagin-Lotem-Naor; V Fagin overview section 6] |
| Scheduling sorted accesses with histograms | **use, small** | IO-Top-k schedules batches of sorted accesses across lists as a knapsack over precomputed score histograms (KSR, KBA). Our analogue is the min-plus plan of 2.4(b) on 256-bin bound-byte histograms. [V Bast et al.] |
| Ranked enumeration / any-k | framing only | Any-k guarantees TT(k) = O(n + k log k) and logarithmic delay over selective dioids such as the tropical semiring. The kernel's `Cursor` is already such an algorithm with a linear first phase; nothing to build beyond making that phase sublinear. [V Tziavelis et al.] |
| Tropical / max-plus algebra | decoration, one exception | A block bound is a (max, +) quantity and hierarchical bounds are tropical products, but that restates the code. The one computation that is naturally min-plus is the certificate plan (2.4(b)). [E] |
| k-skyband, dominance | **use, small** | BM25's tf_part is increasing in tf and decreasing in length for every k1, b, avgdl, so maxima over a set lie on its 2-D skyline and top-K rows lie in its K-skyband (the K-skyband contains every record that can be in a top-K result under any monotone weighting). Lucene already stores the skyline per block for upper bounds. [V Grand et al.; V Mouratidis and Tang; V search-benchmark-game engine notes] |
| Onion layers / convex hulls | reject | They need a score linear in fixed per-row features. BM25 with unknown parameters is not; dominance is the right notion, and across terms the dimensions are chosen by the query, so nothing can be precomputed beyond one term. [V Mouratidis and Tang for the definitions; E for the transfer] |
| Elias-Fano, partitioned Elias-Fano | **use** (compression.md owns it) | At most 2 + ceil(log(u/n)) bits per element, expected constant-time skipping, better conjunctive / phrasal / proximity speed than gap codes. Partitioning: 7.53 to 4.10 bits per docid on Gov2 and 7.46 to 5.85 on ClueWeb09 in URL order. [V Vigna; V Ottaviano and Venturini] |
| Universe partitioning (Roaring, slicing) | already ours | Pibiri's slicing (2^16 chunks, 2^8 blocks, bitmaps or 8-bit arrays) is 7.6 to 10.6 times faster at AND than length-partitioned codecs and 1.3 to 2 bits per integer above the most compact ones. Our 64-row blocks are the same paradigm at a finer grain. [V Pibiri] |
| RRR / enumerative coding of masks | reject | log2 C(64, c) is 11.0, 15.3, 19.3 bits for c = 2, 3, 4 rows against 12, 18, 24 for 6-bit offsets: under 1.2 bits per posting saved, for a table- or loop-driven decode. [E arithmetic; RRR itself U] |
| Wavelet trees, compressed suffix arrays, FM / r-index | reject | Word-based self-indexes count phrase occurrences in O(m log n) independent of list length and beat block-addressed inverted indexes on phrases, but by the authors' own account they must fit in main memory and their access pattern does not suit secondary storage; they count occurrences rather than rows, and need document-listing structures for BM25 and COUNT(*). [V Farina et al.; positions.md 4.7 reaches the same verdict] |
| Inverted treaps / RMQ over bounds | reject for now | Treaps give ranked unions without a full walk: one-word queries 25 to 300 times faster than Block-Max, 2-word unions about 2 times, but 35 to 40% more space under quantized BM25 and slower beyond 3 terms. A SIMD threshold scan of a contiguous bound-byte column gives the same access pattern at about one byte per entry of traffic and no structure; add a 64-ary max tree only if lists above roughly 10M entries make that scan visible. [V Konow et al.; E for the alternative] |
| Grammar compression (Re-Pair) | reject | Gains come from repeated gap patterns in clustered or versioned collections; in near-random order there is nothing to factor, and construction is memory-hungry. [U, not re-read] |
| ANS / tANS | reject | The reference result is better compression than Packed / Simple / VByte codecs paid for with slower decoding. tf entropy here is 1.2 to 1.8 bits; a flag bit plus a nibble for tf > 1 costs about 2.1 and decodes with shifts. [V Moffat and Petri abstract; V 2.1.2; E] |
| Bloom / xor / binary fuse / ribbon filters | reject for postings | Fuse filters are within 13% (3-wise) or 8% (4-wise) of the log2(1/eps) bound; ribbon retrieval is within 1%. But membership is one-sided, so an exact engine still needs the term strings (prefix, fuzzy, regex need them anyway). Their place is the per-segment negative-lookup filter of dictionary.md idea 4. [V Graf and Lemire; V Ribbon paper] |
| Group testing, superimposed codes, BitFunnel | reject | Signature files lose to inverted lists once frequency, proximity and exact counts are required; bigram filters cost about as much as exact positions (positions.md 4.7). [L] |
| Sketches (HyperLogLog, KLL, Count-Min) | tooling only | COUNT must be exact by default. HyperLogLog was useful here as a measurement tool (2.1.2). A 256-bin histogram of bound bytes per term is the one "sketch" worth storing, and it is exact. [E] |
| Extreme-value theory, order statistics | reject | 2.1.3. It also cannot be made safe: an overestimate forces a re-run (Petri et al.). EVT has been used on IR scores for result-list truncation, not for pruning. [V own probe; V Petri et al.; V Bahri et al.] |
| Number-theoretic positional signatures (CRT, Golomb rulers, Sidon and difference sets) | reject | 2.4(e): shift-equivariance forces residues; more low bits dominate two coprime moduli; positions.md 4.4 already has the right construction. Prior art: Blackbird's locMask. [E argument; V Cursor write-up] |
| Bit-parallel automata (Shift-And, Myers, Hyyro) | owned by siblings | dictionary.md idea 3 (Levenshtein over the LCP array) and positions.md 4.5 (token-level span engine). Nothing to add. [L] |
| FFT / convolution matching | reject | Cross-correlating two position indicator vectors gives pair counts at all offsets, but rows are a few hundred positions long: shift, AND, popcount per offset is cheaper than any transform. [E] |
| GraphBLAS semirings, SpMV formats | decoration | Push / pull direction switching with masks is the essential / non-essential split; a HYB (dense plus sparse) matrix is pruning.md idea 4; SELL-C-sigma's "sort rows by length within a window" is reordering.md idea 2. Useful vocabulary for an analytics host, no new mechanism. [V Yang, Buluc, Owens for push / pull; SELL-C-sigma U] |
| Cache-oblivious layouts, fractional cascading | reject | Fractional cascading needs a fixed catalog graph; query-chosen term pairs have none. Select on Elias-Fano upper bits gives expected O(1) seeks instead. [E; V Vigna for constant-time skipping] |
| Space-filling curves, spectral ordering | owned by reordering.md | Row order is a hypergraph-partitioning problem for 64-row blocks; a Postgres host fixes the order anyway. [L] |
| Zone-map interval pruning (OLAP) | prior art to know | Snowflake initializes a top-k boundary before scanning from the k-th largest max of fully-matching partitions, and reports 77% average pruning for top-k. A count-based threshold from block maxima is therefore not new; it is also weaker than the conjunction here (0.73 against 1.00). [V Snowflake paper; V 2.1.5] |
| Adaptive set intersection | **use, as a metric** | Demaine, Lopez-Ortiz and Munro define the shortest proof of an intersection; Barbay and Kenyon give the matching lower bound Omega(delta sum log(n_i / delta)) in the alternation delta. That is the AND column of the scorecard (idea 2). [V abstracts and the Barbay-Kenyon ISAAC paper] |
| Zipf / Heaps occupancy models | **use** | 2.1.1, 2.1.2, 2.4(a). The textbook Heaps parameters (k = 44, b = 0.49 on RCV1) do not transfer; fit on our own prefixes. [V Manning et al. ch. 5; V 2.1.2] |

### 2.3 What these measurements say about sibling notes

- **bench-method.md, open question 1** ("does the k/N collapse hold in natural row order?"): yes
  for workload aggregates at scaled k >= 8 (within 1.33x, typical per-query error x1.11 to x1.13),
  no for individual queries at scaled k of 1 or 2 (x1.5 to x1.9). Its proposed pass criterion
  (agreement within 10% between points of equal k/N) will fail as written; restate it on totals
  and medians with scaled k >= 8. Its warning that top-1 at 4.64M emulates top-32 at 150M stands.
- **pruning.md idea 2** (16 champion rows per term): expect theta0 / theta near 0.6 to 0.75 on
  short queries, below the 0.9 that Petri et al. found necessary. The conjunction gives 1.000.
  pruning.md lists the conjunction as an optional second source; the data says make it the first.
- **pruning.md idea 1** ("required" terms): the rule there is presence only (candidates = AND of
  the required terms' block lists). Each required term also carries a *bound threshold*
  U_t - delta; filtering the driver's entries by it cut candidates by a factor of 21 on "pocket
  pc" (10,166 entries of the rarer term to 479) and to 4.15% of all entries overall.
- **oltp.md idea 2** (reference average length, linear factor capped at k1 + 1): the Moebius map is
  strictly tighter than the capped linear factor for every byte and every r, and leaves 1 to 2%
  looseness on the blocks that matter even at r = 2. Reference statistics are still worth having;
  they are no longer what keeps pruning alive.
- **compression.md**: floor confirmed independently (7.60 against 7.62 bits for docids). One
  interaction to settle: its idea 1 interleaves row bits, tf flags and bound codes per 128-posting
  chunk. Idea 1 below wants the bound bytes of a term **contiguous**, because the cheapest
  operation in the whole design is a SIMD compare over that column. Interleaving saves a page touch
  per scored block and destroys the scan.
- **positions.md 4.4 / 4.8** ("low-bits-first residue prefilter: not found"): found, in trigram code
  search (2.2, 2.4(e)). The word-level variant with cold high bits is still a fair "new
  combination"; the analysis there (more low bits beat two moduli) is correct.

### 2.4 Derivations

**(a) Occupancy and self-similarity.** If rows are exchangeable draws from one population, a term's
density, idf and the average length do not depend on N. Then (i) every (term, block) statistic is
Binomial(64, p): occupied fraction 1 - (1 - p)^64, single-row fraction 64 p (1 - p)^63, so bits per
posting per density band and the single / multi mix are independent of N and only the rare tail
(new vocabulary, N^beta) changes; (ii) the score S of a random row and the summed bound B of a
random block have fixed distributions F and G, theta_k(N) is the 1 - k/N quantile of F, and any
counter that sums a function of (block, theta) is N phi(k/N). If phi(u) is locally u^rho the
counter scales as k^rho N^(1 - rho). rho = 1 means the tails of G and F are equivalent up to a
constant c: live blocks = c k for every N. Measured: rho about 1.0, c between 1.1 and 121.
Validity ends where exchangeability ends: clustered row orders (BP) change G with N, and a
per-query realization at k = 1 is one draw from a heavy-tailed count.

**(b) Certificates and the min-plus plan.** Let U_t be term t's largest block bound (idf included)
and delta = sum_t U_t - theta the slack. For any vector d with 0 <= d_t <= U_t and
sum_t d_t >= delta, every block whose summed bound reaches theta contains, for at least one t, an
entry with bound >= U_t - d_t (otherwise its sum is below sum_t (U_t - d_t) <= theta; absent terms
count as bound 0, and d_t = U_t means "read all of t"; a term cannot descend further than that, so
descents beyond U_t must not be credited against the slack). So
X(d) = union over t of {entries of t with bound >= U_t - d_t} is a complete candidate set: a
*certificate*. Its size is sum_t H_t(d_t), where H_t(x) = number of entries of t with bound
>= U_t - x is a cumulative histogram of bound bytes. The shortest certificate is
min over d of sum_t H_t(d_t) subject to sum d_t = delta, i.e. the **min-plus convolution**
(H_1 * ... * H_m)(delta). With 256 byte levels this is O(m 256^2) at worst and O(m 32^2) on a
coarse grid. MaxScore is the special case where each d_t is 0 or U_t (read nothing or read
everything): it searches only the corners of the box that the min-plus plan searches entirely.
Measured: corners 228,436 entries, interior optimum 36,907. This is the top-k analogue of the
shortest proof of Demaine, Lopez-Ortiz and Munro, and the stopping depth of Fagin's TA under the
best split. [E derivation; V counts]

**(c) Required terms carry thresholds.** If U_t > delta then every qualifying row contains t with a
contribution of at least U_t - delta (the others can supply at most sum_{u != t} U_u). This holds
for all such t at once, so one of them can drive: scan only that term's bound bytes for values
>= U_t - delta, and verify each candidate block against the other required terms' thresholds and
then against the summed bound. The cheapest driver is argmin_t H_t(delta), known from the
histograms before anything is read. This is TA_Z with Z = {driver}, with sorted access emulated by
a threshold scan in block order. It is correct with a rising threshold: delta only shrinks, so the
scan threshold only rises, and every skipped entry is below the final threshold. Rounding: bound
bytes are rounded up when stored; round scan thresholds down, keep the existing strict comparison
and 1e-5 margin (lib.rs:529-533). [E derivation; V Fagin overview for TA_Z]

**(d) The Moebius drift map.** With K = k1 + 1, c0 = k1 (1 - b), c1 = k1 b / avgdl:
x = tf K / (tf + c0 + c1 dl). Replace avgdl by r avgdl and eliminate dl:

    x' = K r / ((r - 1)(1 + c0 / tf) + K / x).

For r >= 1 the term c0 / tf >= 0 only helps, so x' <= M_r(x) = K r x / (K + (r - 1) x), with
equality as tf grows (and for all tf when b = 1). M_r is increasing in x, so applying it to a
block's stored maximum bounds every row of the block; M_r(x) <= r x and M_r(x) <= K. Factor at
r = 1.5 by stored byte: 1.333 at 64, 1.222 at 116, 1.142 at 160, 1.077 at 200, 1.034 at 230, 1.007
at 250, against 1.5 for the linear rule: the bytes that decide pruning are the high ones. For a
single-row entry tf is stored, so the first formula is exact up to the byte's rounding. For r < 1
the worst case is the smallest feasible tf, tf_min = max(1, c0 x / (K - x)), giving
x' <= min(x, K r / (K / x - (1 - r)(1 + c0 / tf_min))): bounds can be *tightened* when the average
length shrinks, which the current max(1, ratio) rule never does. [E derivation; V numeric checks]

**(e) Why number theory does not buy a better positional signature.** A phrase test at offset o
must commute with shifting all positions: sig(P + o) has to be computable from sig(P). For bitmap
signatures the maps with that property are residue maps p -> p mod m and unions of them. Two
coprime moduli m1, m2 applied to one position carry exactly the information of p mod (m1 m2)
(Chinese remainder theorem), so they are "more low bits" in a costlier layout. Kept as two OR-ed
bitmaps of m1 + m2 bits per (term, row), the false-positive rate for n = tf_a tf_b position pairs
is about n^2 / (m1 m2) against n / (m1 + m2) for one bitmap: better only while n < 16 with
(31, 33) against 64, and in that regime storing the few low bits per occurrence is cheaper and
exact for short rows. Golomb rulers and Sidon sets make pairwise differences unique, which matters
when one signature must serve all terms of a document (superimposed coding); per-(term, row)
signatures do not need it. Prior art for the residue test itself: Blackbird's `locMask`, an 8-bit
mask per (trigram, document) posting whose bit i records an occurrence at a position congruent to i
mod 8, tested by shifting the second trigram's mask one bit and comparing with the first; a second
8-bit mask is a tiny Bloom filter of the following character. The write-up also names the failure
mode we would share: masks saturate. [E argument; V Cursor write-up]

**(f) Wild guesses.** Fagin, Lotem and Naor prove TA instance optimal only against algorithms that
never random-access an object they have not met under sorted access, and show the restriction is
necessary. An inverted index makes one family of wild guesses nearly free: rows that contain all
query terms. 2.1.5 says the guess is almost always lucky. The theory therefore predicts, and the
probe confirms, that conjunction-first can beat any pure bound-descent schedule. [V theorem; V probe]

---

## 3. Ideas for our kernel

Ranked by expected value. Each states what is new relative to the sibling notes. All experiments are
laptop-scale, start as counters, and name a kill criterion.

### Idea 1. Guess-and-certify OR: conjunction first, then a threshold scan of one required term

**Mechanism.**
1. Per term keep a 256-bin histogram of its bound bytes (1 KB for terms with enough entries; exact,
   mergeable by addition) and keep each term's bound bytes as one contiguous column.
2. Guess: run the exact conjunction of all query terms (of the two or three highest-idf terms if
   the query is long or the full conjunction has fewer than k rows) and take its k-th exact score
   as theta. Nothing is estimated: these are real, live, matching rows.
3. Certify: delta = sum U - theta. If some term has U_t > delta, pick the driver
   d = argmin_t H_t(delta) and compare its bound column against the byte for U_d - delta (rounded
   down) with SIMD, in block order. For each hit: fetch the other terms' entries in that block by
   forward gallop (or O(1) select / direct index), drop the block if another required term is below
   its own threshold or the summed bound is below theta, else score it through the existing exact
   path and raise theta, which raises the scan threshold in place.
4. If no term is required (long queries, weak guess): take the min-plus plan of 2.4(b) on coarse
   histograms, or fall back to the essential-list walk of pruning.md.

**Why it might beat the standard answer.** The standard answer (MaxScore, pruning.md idea 1) walks
every entry of the essential terms through an accumulator. Here the only pass that is linear in a
list is a byte compare, 16 to 64 entries per instruction with no writes; everything costlier is
done per candidate, and candidates are 4.15% of entries today and grow as N^0.29 against N^0.96
for essential entries (2.1.4). No per-query array proportional to the collection, no heap of
blocks, no windows.

**Prior art.** TA, TA_Z, CA (Fagin et al.); TA-Adapt (Bruno, Gravano, Marian, per Fagin's overview);
IO-Top-k's histogram scheduling; MaxScore's required clauses (Lucene 9.9, per pruning.md); "critical
result classes" and intersections as essential lists (Siedlaczek, Mallia, Suel, per pruning.md). I
did not find the bound threshold on required terms' block entries, the single-driver threshold
scan over a block-bound column, or the min-plus formulation published. IR dropped TA-style
processing because random access was expensive; what changes the arithmetic here is block
granularity, a byte column that SIMD can scan, and candidates that arrive in block order.

**Expected gain [E].** Counts are measured: 80K entries walked per query become one scan plus about
3.3K candidates and 235 scored blocks. Time is not measured. A cost model with 0.05 ns per scanned
byte, 8 to 20 ns per forward gallop, and today's block scoring cost says roughly 2 to 4 times
fewer nanoseconds than the current kernel at 4.64M rows, and 1.5 to 2.5 times fewer than a
well-built essential-list accumulator at 150M rows, widening with N. If seeks miss cache (80 to
100 ns) the advantage over the accumulator disappears at 150M; the experiment exists to find out.

**Smallest experiment.** (a) Counters in the lab tool for the benchmark's 297 OR queries and for
300 TIN-style spans: conjunction rows and theta0 / theta; number of required terms at theta0;
driver hits; blocks passing all thresholds; live blocks; the same at four prefix sizes. (b) A
microbenchmark of the scan plus gallop on real lists, with arrays allocated at 150M-row sizes.
Kill if on spans the guess reaches 0.9 theta on fewer than half the queries *and* the min-plus plan
is above half the essential entries; kill the timing claim if scan plus gallop is not at least
1.5 times faster than accumulate on the 150M-sized arrays.

**Extrapolation.** Counters extrapolate by their fitted exponents (driver 0.29, live about 0) and by
the collapse ladder of idea 4; per-operation costs come from arrays sized for 150M rows. On x86 the
scan widens to 64 bytes per compare with AVX-512; NEON does 16.

**Hostile reviewer.** "This is Fagin 2001, and IR abandoned it." Yes for the skeleton; answered
above, and only a timing run settles it. "Oracle thresholds." The conjunction reproduced the oracle
on 16 of 16, on web-style queries only. "Your queries are not the benchmark's spans." Correct, and
it is the first open question.

**Probability.** 0.6 that it is at least 3 times cheaper in counted work than essential lists on
the span workload; 0.4 that this becomes at least 1.5 times in time at 150M-scale arrays.

### Idea 2. A certificate scorecard: report work divided by a provable lower bound

**Mechanism.** For every query in the harness compute, with the final threshold, four reference
quantities and print the kernel's counters as multiples of them: (L1) live blocks: summed bound
>= theta; (L2) mask-aware live blocks: max over rows of the sum of bounds of the terms present in
that row >= theta; (L3) rows whose own summed bound reaches theta; (L4) the shortest certificate
(2.4(b)) for entries inspected. For AND, the alternation (partition certificate) of Barbay and
Kenyon for seeks. No algorithm that prunes only with the stored bounds and masks can open fewer
blocks than L2 or score fewer rows than L3 on every instance [E adversary argument].

**Why.** It converts "faster than Tantivy" into "within a factor c of what the stored information
permits", which is the claim a hostile reviewer cannot wave away, and it says where the remaining
factor lives. Today (2.1.4): entries / L4 = 34.6, entries / L1 = 340; MaxScore with an oracle would
still be at 6.2 and 61. It also separates two different failures: loose bounds (L1 far above k:
1.1 to 121 blocks per result here) from wasteful traversal (entries far above L4).

**Prior art.** Instance optimality (Fagin et al.) and adaptive analysis (Demaine et al.,
Barbay-Kenyon) as theory; I know of no search engine benchmark that reports these ratios.

**Expected gain.** No speed by itself. It ranks every other idea by measured headroom and gives the
adversarial reviews a fixed target.

**Smallest experiment.** One lab subcommand over existing indexes; a day. It is useful if the
ratios differ by more than 3 times across query strata (they do in 2.1.4: 1 to 121).

**Extrapolation.** Ratios are per-query and size-free; rerun at each prefix to see which close
with N.

**Hostile reviewer.** "Lower bounds against a restricted class." State the class in the report:
algorithms whose only pruning information is the stored bounds, masks and term statistics.

**Probability.** 0.9 that it changes at least one prioritization decision.

### Idea 3. Moebius drift table instead of a scale factor

**Mechanism.** Replace `unit * scale` (lib.rs:116-121, 327-331) by a 256-entry table per (segment,
query): entry B = M_r(B unit) from 2.4(d), with r = avgdl_now / avgdl_stored; for single-row
entries optionally the exact tf-aware form; for r < 1 the tightening form. No format change.

**Why.** In an LSM every flushed segment has its own average length; oltp.md 2.6 reports that a
segment below about 45% of the collection's average loses block discrimination under the linear
rule. Measured looseness on the top 1% of blocks: 9.6%, 23.5%, 46.7%, 92.3% (linear) against 0.6%,
1.0%, 1.4%, 1.8% (Moebius) at r = 1.1, 1.25, 1.5, 2.0.

**Prior art.** Lucene stores Pareto sets of (tf, norm) and recomputes; Tantivy stores one pair
chosen under segment statistics, which ParadeDB's own comment calls unsafe across segments
(paradedb.md); oltp.md proposes reference statistics plus a cap. A closed-form safe transform of a
single stored byte I did not find.

**Expected gain.** Pruning in heterogeneous segments at single-segment quality; nothing on a single
bulk-built segment. It also makes "bounds can tighten when avgdl shrinks" available.

**Smallest experiment.** oltp.md's E4 as designed (1M rows in 8 segments, random and length-sorted)
with three bound rules: linear, capped linear, Moebius. Report blocks scored and equality with the
exhaustive result. Kill if Moebius scores fewer than 5% fewer blocks than capped linear in the
length-sorted split. Add the 2M-tuple property test to the kernel's test suite.

**Extrapolation.** The ratio depends on r and the byte, not on N.

**Hostile reviewer.** "Runtime k1 / b too?" Not from this map; features.md idea 3(d) has a looser
bound for that, and the skyline (2.32 pairs per multi-row entry) is the exact answer if it is ever
needed.

**Probability.** 0.99 safe; 0.6 that it is measurable on realistic multi-segment collections.

### Idea 4. The collapse ladder, with pass criteria that survive contact with data

**Mechanism.** Keep bench-method.md idea 1 (W(N, k) = N g(k/N)) and change three things. (1) Judge
the collapse on workload totals and medians, not per query, and only for scaled k >= 8; per-query
points at scaled k of 1 or 2 are single draws. (2) Report every counter's exponent in N next to
1 - (its exponent in k); a mismatch above about 0.15 flags a counter that does not depend on the
threshold or a prefix that is not an exchangeable sample. (3) Do not extrapolate thresholds with
tail fits; extrapolate counters.

**Why.** It is the cheapest way to turn "unknown at 150M" into numbers with a stated error: totals
within 1.33x across a 32-fold size change on this corpus in natural order (2.1.3). It also yields
the planning fact of these notes: block scoring is flat in N, list walking is linear.

**Prior art.** Gallagher, Mackenzie, Moffat (exponents sum to one, times, random order); turbopuffer
(per bench-method.md). The natural-order counter test and the failure of extreme-value
extrapolation are measured here.

**Smallest experiment.** Already run for 16 queries; extend to the full query sets with the lab's
counters. Kill the method for a corpus if totals at scaled k >= 8 miss by more than 1.5x.

**Extrapolation.** Top-10 at 150M is scaled k = 0.31 on the 4.64M index, so g must still be
extended by 3.2x in its argument; average over hundreds of queries at k = 1 and fit over k = 1 to
1024.

**Probability.** 0.8 that aggregate forecasts stay within 1.5x on a second corpus.

### Idea 5. Whole-list Elias-Fano aligned to blocks, select-based seeks, contiguous bound column

**Mechanism.** A refinement of compression.md idea 1, not a competitor. For terms below about 1/16
density (71% of Wikipedia postings): one Elias-Fano sequence per term with
l = max(6, floor(log2(N / df))) low bits. A bucket of the upper-bits vector is then 2^(l-6) whole
blocks; the block of element i is (select1(i) - i) << (l - 6) | low_i >> 6 and its bit is
low_i & 63. A seek to block b is select0 on the upper bits with sampled hints: expected O(1)
elements examined, no chunk directory. Bound bytes and tf flags are separate columns in element
order. Denser terms keep masks.

**Why.** 7.5 to 16.6 bits per posting in the bands that cost 48 to 57 today, within 0.5 to 1.1
bits of the floor there (2.1.1; terms with df <= 6 belong inline in the lexicon, as dictionary.md
and compression.md propose); seeks stop being binary searches, which is what idea 1's candidate
verification and the AND path spend their time on; and the bound column stays scannable.

**Prior art.** Vigna 2013 (quasi-succinct indices), PISA. The delta is the floor on l, which makes
buckets block-aligned, and keeping the three columns separate.

**Expected gain [E].** Postings 43.6 to about 8.5 + 2.1 + 2.2 to 4.4 bits (docids, tf, 4- or 8-bit
bounds per entry): 12.8 to 15.0 bits per posting, Wikipedia index about 0.95 to 1.1 GiB against
3.1 GB and against Tantivy's 1.09 GiB of non-positional files (`.idx` plus `.term`);
compression.md projects the same range.

**Smallest experiment.** compression.md's E1 and E2 with one extra arm: whole-list EF6 plus select
against 128-posting chunks plus directory, for seek cost and for bytes. Kill the whole-list form if
its seeks are not faster than directory search plus chunk decode.

**Extrapolation.** l depends on density only, so bits per posting are N-free; select hints cost
about 1 to 2% of the list.

**Probability.** 0.85 for the size; 0.5 that whole-list beats chunked on seek time.

### Idea 6. K-skyband champion lists for single-term queries (defer)

**Mechanism.** Per frequent term store the K-skyband of its rows over (tf up, length down). Every
top-K row of a single-term query under *any* k1, b and average length is in it, so the query is
answered from 161 (K = 10, median) to a few thousand rows without touching the list; with d of the
stored rows deleted the answer is still certified for the top K - d.

**Why it might matter.** Latency for one-word queries on dense terms independent of list length
and immune to statistics drift, at about 1 KB per frequent term.

**Why it is last.** A threshold scan of the term's bound column plus its byte histogram (idea 1)
answers the same query in tens of microseconds even at 150M rows, with no extra structure; and as
a primer for multi-term queries, single-term champions are weak (2.1.5).

**Experiment.** Only if single-term p99 on dense terms shows up in a profile after idea 1.

**Probability.** 0.2 that it is ever worth building.

---

## 4. Open questions

1. **Spans.** On the TIN-style workload (2 to 15 consecutive words, stopwords included): how often
   does a conjunction (all terms, else the two or three rarest) reach 0.9 of the final threshold;
   how often is a term required; what are driver hits and the min-plus optimum? Everything in
   idea 1 was measured on 2 to 4 term web queries.
2. **Time, not counts.** What do a threshold scan, a forward gallop and a select-based seek cost on
   arrays sized for 150M rows, on the M4 and on the two cloud targets? The ranking of idea 1
   against an essential-list accumulator hinges on 8 to 20 ns against 80 to 100 ns per seek.
3. **Bound looseness by stratum.** Live blocks per result span 1.1 to 121. Which queries sit at the
   top, and is it the mask-aware bound (L2), smaller sub-block bounds for dense terms, or row order
   that closes it? The scorecard answers this.
4. **Does rho stay near 1 under a clustered row order?** Reordering tightens bounds (lower c) but
   may change the tail relation between block bounds and scores; the collapse argument does not
   cover it.
5. **Filters and deletes.** A selective host filter changes theta but not the bounds: delta grows,
   fewer terms are required, and the certificate lengthens. When should the filter drive instead?
6. **Many segments.** The guess can run on all segments first (largest first) to share one
   threshold; is that better than certifying segment by segment?
7. **Is there published prior art** for the bound threshold on required terms or for the min-plus
   certificate? Two targeted searches found none; absence of evidence only.
8. **Vocabulary at 150M Stack Exchange rows.** Heaps exponents here are 0.52 to 0.65 against rows;
   the benchmark corpus is a different text type and only a 92K-row sample is on this machine.

---

## 5. Sources

Primary sources read (verified unless marked):

- Fagin, Lotem, Naor. Optimal aggregation algorithms for middleware. PODS 2001 / JCSS 2003.
  https://www.wisdom.weizmann.ac.il/~naor/PAPERS/middle_agg.pdf
- Fagin. Combining fuzzy information: an overview (TA_Z, section 6). SIGMOD Record 2002.
  https://sigmodrecord.org/publications/sigmodRecord/0206/dbp-ronfagin.pdf
- Bast, Majumdar, Schenkel, Theobald, Weikum. IO-Top-k. VLDB 2006.
  https://www.vldb.org/conf/2006/p475-bast.pdf
- Tziavelis, Ajwani, Gatterbauer, Riedewald, Yang. Optimal algorithms for ranked enumeration of
  answers to full conjunctive queries. PVLDB 13(9), 2020.
  https://www.vldb.org/pvldb/vol13/p1582-tziavelis.pdf
- Vigna. Quasi-succinct indices. WSDM 2013. https://arxiv.org/abs/1206.4300
- Ottaviano, Venturini. Partitioned Elias-Fano indexes. SIGIR 2014.
  https://pages.di.unipi.it/rossano/assets/pdf/papers/SIGIR14.pdf
- Pibiri. Fast and compact set intersection through recursive universe partitioning. DCC 2021.
  https://pages.di.unipi.it/pibiri/papers/DCC21.pdf
- Grand, Muir, Ferenczi, Lin. From MAXSCORE to Block-Max WAND. ECIR 2020.
  https://pmc.ncbi.nlm.nih.gov/articles/PMC7148045/
- Search benchmark, the game: engine descriptions (Lucene stores the Pareto-optimal (freq, norm)
  pairs in skip data; Tantivy stores a single best pair per block, chosen under segment
  statistics). https://infino-ai.github.io/search-benchmark-game/
- Mouratidis, Tang. Exact processing of uncertain top-k queries in multi-criteria settings.
  PVLDB 11, 2018. http://www.vldb.org/pvldb/vol11/p866-mouratidis.pdf
- Mouratidis, Bakiras, Papadias. Continuous monitoring of top-k queries over sliding windows.
  SIGMOD 2006. https://sbakiras.github.io/papers/sigmod06.pdf
- Konow, Navarro, Clarke, Lopez-Ortiz. Inverted treaps. ACM TOIS 2017.
  https://users.dcc.uchile.cl/~gnavarro/ps/tois16.pdf
- Farina, Brisaboa, Navarro, Claude, Places, Rodriguez. Word-based self-indexes for natural
  language text. ACM TOIS 2012. https://users.dcc.uchile.cl/~gnavarro/ps/tois11.pdf
- Petri, Moffat, Mackenzie, Culpepper, Beck. Accelerated query processing via similarity score
  prediction. SIGIR 2019. https://jsc.github.io/publications/pm%2B19-sigir.pdf
- Mallia, Siedlaczek, Sun, Suel. A comparison of top-k threshold estimation techniques for
  disjunctive query processing. CIKM 2020.
  https://research.engineering.nyu.edu/~suel/papers/thresh-cikm20.pdf
- Beyond quantile methods: improved top-k threshold estimation for traditional and learned sparse
  indexes. arXiv 2412.10701. https://arxiv.org/html/2412.10701
- Bahri, Zheng, Tay, Metzler, Tomkins. Surprise: result list truncation via extreme value theory.
  https://arxiv.org/abs/2010.09797
- Demaine, Lopez-Ortiz, Munro. Adaptive set intersections, unions, and differences. SODA 2000
  (abstract). https://erikdemaine.org/papers/SODA2000/
- Barbay, Kenyon. Adaptive intersection and t-threshold problems. SODA 2002 (abstract)
  https://dl.acm.org/doi/10.5555/545381.545432 ; Deterministic algorithm for the t-threshold set
  problem. ISAAC 2003.
  https://barbay.cl/Publications/2003-ISAAC-DeterministicAlgorithmForTheTThresholdProblem-BarbayKenyon.pdf
- Moffat, Petri. ANS-based index compression. CIKM 2017 (abstract).
  https://doi.org/10.1145/3132847.3132888
- Graf, Lemire. Binary fuse filters: fast and smaller than xor filters. ACM JEA 2022.
  https://dl.acm.org/doi/10.1145/3510449
- Dietzfelbinger, Dillinger, Hubschle-Schneider, Sanders, Walzer. Ribbon: fast succinct static
  retrieval and approximate membership. JACM. https://dl.acm.org/doi/full/10.1145/3785417
- Yang, Buluc, Owens. Implementing push-pull efficiently in GraphBLAS. ICPP 2018.
  https://people.eecs.berkeley.edu/~aydin/pushpull_icpp2018.pdf
- Zimmerer et al. Pruning in Snowflake: working smarter, not harder. SIGMOD 2025.
  https://arxiv.org/html/2504.11540
- Marti. Fast regex search: indexing text for agent tools (Blackbird locMask / nextMask). Cursor,
  2026-03-23. https://cursor.com/blog/fast-regex-search
- Manning, Raghavan, Schutze. Introduction to Information Retrieval, chapter 5.
  https://nlp.stanford.edu/IR-book/pdf/05comp.pdf

Local:

- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (bounds 74-83, drift scale 116-121, OR walk
  455-480, best-first loop 520-547).
- `/Volumes/ExternalData/repos/open-search-bench/data/paradedb-wikipedia/oracle.duckdb`,
  `/Volumes/ExternalData/repos/open-search-bench/data/msmarco-5000000/oracle.duckdb`,
  `/Volumes/ExternalData/repos/open-search-bench/data/paradedb-wikipedia/queries.jsonl`.
- Sibling notes in this directory: pruning.md, compression.md, positions.md, reordering.md,
  bench-method.md, oltp.md, dictionary.md, features.md, paradedb.md, tin.md.

Not re-read, cited from memory or through a sibling note (treat as unverified here): Kane and
Tompa 2018; Siedlaczek, Mallia, Suel 2022; Gallagher, Mackenzie, Moffat 2025; Raman, Raman, Rao
(RRR); Claude and Navarro (Re-Pair inverted lists); Kreutzer et al. (SELL-C-sigma); Goodwin et al.
(BitFunnel); Bruno, Gravano, Marian 2002.

---

## Appendix A. How the probes were run

All probes open the oracle databases read-only (or attach them `READ_ONLY` to a throwaway database
in the session scratchpad, deleted afterwards) with `memory_limit` 512 MB to 1 GB, 2 threads,
`nice 15`. Runtime 0.5 to 15 s each. Nothing was built, and no engine was run.

- **A1, size model.** `SELECT df, count(*) FROM df GROUP BY df`; per distinct df the formulas of
  2.1.1 with log-gamma binomials; Binomial(64, df / N) for block occupancy.
- **A2, tf, lengths, vocabulary.** `SELECT least(tf, 64), count(*) FROM postings GROUP BY 1`;
  quantiles of `dl`; `approx_count_distinct(term) FILTER (id < N >> j)` for j = 0..6 in one scan.
- **A3, query selection.** OR queries with 2 to 5 distinct terms from `queries.jsonl`, stratified
  by the largest term density (below 1%, 1 to 10%, above 10%), sampled with seed 7 under a cap on
  total postings. The 16 ids are listed in 2.1.3.
- **A4, postings extract.** One join of `postings` with the 35 terms into a scratch table
  (id, term, w = idf x tf_part, ub = idf x ceil(tf_part x 255 / 2.2) x 2.2 / 255); a second with
  (id, term, tf, dl) for the drift and skyline probes.
- **A5, scaling.** Per query: `SELECT id, sum(w) GROUP BY id` (row scores) and
  `SELECT id // 64, term, max(ub) GROUP BY 1, 2` (block bounds). In numpy, for each prefix N >> j
  and each k: theta = k-th largest score among ids below the prefix; live = blocks below the prefix
  with summed bound >= theta; essential entries from the MaxScore partition (terms sorted by
  largest bound, longest prefix with sum < theta is non-essential). Exponents are least-squares
  slopes in log-log. Generalized Pareto fit by moments on the top 200 scores of the N/32 prefix:
  xi = (1 - mean^2 / var) / 2, sigma = mean (mean^2 / var + 1) / 2, quantile at exceedance 10/N.
- **A6, certificates.** Same arrays, top-10. Min-plus: descents on a 64-step grid of
  delta = sum U - theta, cost_t(g) = entries of t with ub >= U_t - g step (infinite when
  g step > U_t), convolved term by term. A first run without that cap gave the same totals at N and
  a mean exponent of 0.47 instead of 0.39; the capped run is the one reported.
  Driver: for terms with U_t > delta, entries with ub >= U_t - delta; minimum over such terms;
  "pass all" = blocks where every such term passes.
- **A7, priming.** Champions: all rows of each term's 10 highest-bound blocks, 10th best exact
  score. Conjunction: rows whose term count equals the query length (or 2 for the two highest-idf
  terms), 10th best exact OR score.
- **A8, drift, skyline, skyband.** Per term, per block: stored byte from the true maximum, true
  maximum under avgdl x r, the three bounds, with assertions that each is safe. Skyline size by a
  scan in (tf descending, length ascending) order. K-skyband by processing tf values in descending
  order while keeping the K shortest lengths seen at larger tf.
- **A9, formula check.** 2,000,000 random tuples, k1 in [0.1, 3], b in [0, 1], avgdl in [5, 2000],
  tf up to 1000, lognormal lengths, r in [0.2, 5]; no violation of 2.4(d) in either direction.
