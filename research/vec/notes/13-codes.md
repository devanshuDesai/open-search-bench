# 13 — The code: how to spend the first level's bytes on a certificate (scout c, 2026-11-28)

Baseline: **506.24 (cache) / 255.64 (ram)**; first level = 128 int8 + 16 bytes, 8.4% of rows survive it.
Best here: **`c_best` 440.60 / 222.04** (-13.0% / -13.1%), valid, train queries of cohere-100k.
Ideas are `lab/vec/ideas/c_*.py` (all thin configurations of `c_code.py`); scratch scripts are in
`lab/vec/scratch/c/`. "[hill]" = scored and logged; "[offline]" = my own evaluator or the hill's
`score()` called from a sweep script, same 100 train queries, not logged.

## 0. Answer to the brief's question

No: 128 coordinates x 8 bits + 16 bytes is not the best way to spend 144 bytes on a certificate.
The same price buys **16 coordinates at 8 bits + 160 at 4 bits + 4 bytes of numbers** (100 real
bytes, 132 priced), and 3.8% of rows survive instead of 8.4%. Three things make up the gain, in
order: the allocation (-31 / -8.5), the numbers (-12 / -12), the last level (-9 / -3). Everything
else I tried in the field moves survivors by 1-10% of themselves. The whole of the allocation gain
rests on what a nibble costs to scan: see section 6.

## 1. What the data says [offline]

Cohere-100k after centring and PCA:

| coordinate j | 1 | 16 | 32 | 64 | 128 | 192 | 256 | 384 | 512 |
|---|---|---|---|---|---|---|---|---|---|
| variance / first | 1 | 0.21 | 0.17 | 0.12 | 0.062 | 0.041 | 0.027 | 0.0041 | 0.0011 |
| energy up to j | 3.8% | 21.8% | 33.1% | 50.5% | 71.3% | 83.4% | 91.7% | 98.4% | 99.5% |

- Queries have the data's spectrum (query rms / data sigma is 0.93-1.14 at every j checked), so
  weighting by query energy or by data variance gives the same allocation here.
- Coordinates are close to Gaussian (kurtosis 3.14); a row's largest |z| over the first 256
  coordinates is 2.1 / 3.0 / 4.4 sigma at the 1st / 50th / 99th percentile.
- There is a cliff after coordinate 256: the 128 coordinates 257-384 hold 6.7% of the energy,
  the 64 before them 8.3%. Cheap low-bit codes for "many more coordinates" have little to grab.
- |B|^2 per row ranges 0.12-0.55 (median 0.30); mean threshold 0.329.
- At the layout kept, the mean slack of the inner-product bound is 0.0008 (int8 head) + 0.0163
  (nibble band) + 0.0528 (tail): the tail is still 76% of it.

## 2. The model that explains every result

With one stored norm per group g of coordinates, the slack is `sum_g |A_g| |e_g|`, where e is what
is not known (code error for coded groups, the whole coordinate for unread ones). If a group's
coordinates have relative error delta_g and the query has the data's spectrum, each term is about
`delta_g * E_g` (E_g = the group's energy), so

    slack / (|A||B|)  ~  sum_j delta(bits_j) * lambda_j / sum_j lambda_j          (*)

**The certifying objective is linear in delta; the MSE objective is linear in delta^2.**

- delta(b) for a Gaussian coordinate: 1 (unread), 0.60, 0.34, 0.19, 0.10, 0.05, 0.026, 0.013,
  0.0066 for b = 0..8. The next bit is worth 0.40, 0.26, 0.16, 0.088, 0.048, 0.024 ... times the
  coordinate's variance: it halves per bit (for MSE it quarters). So the right allocation is
  `bits_j = log2(lambda_j) + c`, one more bit per *doubling* of variance, twice as steep as reverse
  water-filling. That is why E02 found water-filling no better than uniform 4-bit.
- Going from 4 to 8 bits buys 0.09 * lambda_j; the same 4 bits on an unread coordinate buy
  0.90 * lambda_k. int8 is right only where the variance is 10x that of the first unread
  coordinate: the top 16-32 coordinates here, not 128.
- SAQ's plan-error model (note 06, section 4: `ERROR(Seg, B) = sum sigma_i^2 / (2^B pi)`) is this
  same linear model, reached from the expected absolute error of a product. So the allocation is
  not new; what is new is that it is the *certifying* one, that unread coordinates enter it with
  delta = 1, and that it has to be priced per kind of byte.
- Prices per coordinate on the hill: int8 1.0, nibble 0.7, bit 0.25. Slack removed per unit of
  price: 0 -> 4 bits 1.29 lambda, 0 -> 1 bit 1.6 lambda, 4 -> 8 bits 0.30 lambda. All the marginal
  options meet at the optimum, which is why sign bits, 2-bit codes and more nibbles all came out
  level (section 4).
- Predicted and measured agree: slack 0.293 -> 8.4% (i8 x 128), 0.25 -> 4.5% (i8 x 16 + nibble x 160),
  0.216 -> 2.3% (i8 x 32 + nibble x 160). Survivors fall by about e^-20 per unit of slack/(|A||B|).
- Mixed widths under ONE unweighted norm are a trap (6.1% survive instead of 4.5%):
  Cauchy-Schwarz is tight only when |A_j| is proportional to |e_j|. One norm per width fixes it;
  so does one *weighted* norm, `sqrt(sum_g |e_g|^2 / w_g^2)` against `sqrt(sum_g w_g^2 |A_g|^2)`
  with `w_g^2` about delta_g (3.98% against 3.97%, one byte less). The same reason explains why
  more norms per row buy nothing once the step is proportional to sigma (section 4).

## 3. Experiments on the hill [hill]

Every row is one change from the row named in "from". C1 = priced bytes of level 1.

| idea | from | change | C1 | survive L1 | fetched | cache | ram | verdict |
|---|---|---|---|---|---|---|---|---|
| baseline | | | 144 | 8.38% | 12.7 | 506.24 | 255.64 | |
| c_base3 | baseline | through `c_code`, last two levels merged | 144 | 8.38% | 12.7 | 506.32 | 255.81 | control: the library reproduces the baseline |
| c_meta4 | c_base3 | numbers 16 -> 4 bytes (seed 2) | 132 | 8.49% | 12.8 | 494.02 | 243.22 | **keep** (-12 / -12) |
| c_nib256 | c_meta4 | level 1 = 256 x 4 bits (seed 1, plain) | 183.2 | 1.02% | 17.0 | 470.87 | 262.84 | discard: wins cache, loses ram |
| c_mix | c_meta4 | level 1 = int8 x 16 + nibble x 160, a norm per width | 133 | 4.59% | 14.3 | 462.57 | 234.75 | **keep** (-31 / -8.5) |
| c_mix_scale | c_mix | one scale a row for the band (seed 3) | 134 | 4.04% | 15.1 | 458.00 | 232.69 | **keep** (-4.6 / -2.1) |
| c_mix_w | c_mix_scale | one weighted error norm instead of two | 133 | 4.06% | 15.1 | 457.36 | 231.89 | keep (a byte for nothing) |
| c_l2 | c_mix_w | level 2 stops at coordinate 256, not 384 (seed 7) | 133 | 4.06% | 15.1 | 453.74 | 227.61 | **keep** (-3.6 / -4.3) |
| c_final | c_l2 | last level reads a residual byte for each of [0, 256) | 133 | 4.06% | 10.3 | 444.45 | 224.34 | **keep** (-9.3 / -3.3); index about 778 -> 1,042 bytes a row |
| c_num4 | c_final | \|B\|^2 in 12 bits shares 2 bytes with the 4-bit scale index | 132 | 4.07% | 10.3 | 443.59 | 223.40 | keep (-0.9 / -0.9) |
| **c_best** | c_num4 | 32 band bytes split 5 + 3 bits instead of 4 + 4 | 132 | 3.81% | 10.4 | **440.60** | **222.04** | keep, small (-3.0 / -1.4) |
| c_tri | c_num4 | + triangle form of the head bound, larger of the two | 134 | 4.07% | 10.3 | 445.58 | 225.39 | **discard**: 4.068% -> 4.067%, and 2 bytes |
| c_wide | c_best | int8 x 32 + nibble x 160 (the cache optimum) | 148 | 2.00% | 10.4 | 434.58 | 227.80 | alternative: best cache, ram +5.8 |
| c_meta4_final | c_meta4 | the residual-byte last level on the baseline's codes | 132 | 8.49% | 10.2 | 489.22 | 241.59 | keep (-4.8 / -1.6): independent of the code |
| c_i8_144 | c_meta4_final | int8 only, 144 wide | 148 | 4.68% | 10.2 | 462.37 | 238.53 | hedge if nibbles are dearer than priced |
| c_i8_160 | c_meta4_final | int8 only, 160 wide | 164 | 2.59% | 10.2 | 454.75 | 244.45 | hedge, cache side |

Layout sweep with everything else as in `c_best` [offline, hill's scorer]:

| int8, band end | C1 | survive | cache | ram |
|---|---|---|---|---|
| 16, 176 (`c_best`) | 132 | 3.81% | 440.7 | 222.3 |
| 16, 184 | 137.6 | 3.00% | 436.5 | 223.4 |
| 24, 176 | 134.4 | 3.51% | 439.3 | 222.8 |
| 24, 184 | 140 | 2.75% | 435.8 | 224.3 |
| 24, 192 | 145.6 | 2.18% | 434.5 | 226.7 |
| 32, 176 | 136.8 | 3.25% | 438.2 | 223.5 |
| 32, 184 | 142.4 | 2.54% | 435.4 | 225.3 |
| 32, 192 (`c_wide`) | 148 | 2.00% | 434.7 | 228.0 |

The ram score is flat from C1 = 122 to 141 (224-226) and the cache score from 140 to 149
(434-436): the two regimes want first levels about 10 bytes apart, and every layout in the table
beats the baseline on both. `c_best` is the one whose code is exactly six 16-byte blocks. Since the
real scan's bar is looser than the hill's (13.8% survive the baseline's first level, not 8.4%), I
would lean one step wider (24, 184) in the engine.

What `c_best` is, in bytes a row:

- level 1, every row: int8 x 16, 80 bytes of nibbles (160 coordinates; 32 of the bytes are 5 + 3
  bits), 4 bytes of numbers (|B|^2 in 12 bits + 4-bit scale index; tail norm; merged error norm)
  = 100 bytes, priced 16 + 80 x 1.4 + 4 = 132.
- level 2, 3.8% of rows: the 80 low-nibble bytes (the 4-bit code is the high half of an 8-bit one),
  int8 of [176, 256), 4 numbers.
- level 3, 0.13% of rows: one residual byte for each of [0, 256), int8 of [256, 768), 3 numbers.
- whole index: 1024 code bytes + 17 of numbers (baseline 768 + 64). Without the residual bytes
  (`c_l2`): about 778 bytes a row, less than the baseline, at 453.7 / 227.6.

Inner loop of level 1 (NEON; AVX2 the same with vpdpbusd): per 16 bytes of int8, `load, sdot`; per
16 bytes of nibbles, `load, and 0x0f, ushr 4, sdot, sdot` (codes as odd integers 2c+1, the +1 a
constant per query; the 5 + 3 bytes use masks 0x07 / shift 3 and their own weights); one multiply by
the row's scale; three table lookups for the numbers (256 floats per query each, holding
2 |A_g| x table value, so the bound is a handful of scalar operations). Why the bound holds is in
`c_code.py`'s docstring: Cauchy-Schwarz per width group, errors measured at build against exactly
what is decoded, stored numbers rounded the safe way.

## 4. Things measured that did not pay [offline unless marked]

At int8 x 16 + nibble x 160 (4.51% reference, fixed step) or int8 x 24 + nibble x 160 with a row
scale (2.85% reference).

Provenance: the rows on step size, Lloyd-Max, scale grids, block norms, the one-number merge, the
4-bit tail norm, and the 6.1% "one unweighted norm" figure in section 2 were measured before the
machine went down on 2026-11-27; their scripts were in /tmp and are gone, and I did not re-run them.
The rest is reproducible: `extras.py` (orthogonal part, box and sphere, sign bits), `extras3.py`
(more nibbles, weight allowance, residuals), `sweep.py` (layouts, 5 + 3 splits), and the hill log.

| question | result | verdict |
|---|---|---|
| step of the 4-bit code: 0.29 / 0.31 / 0.335 / 0.36 / 0.39 sigma | 4.51 / 4.42 / 4.51 / 4.74 / 5.13% | flat at Max's MSE-optimal step; irrelevant once rows have a scale |
| Lloyd-Max (non-uniform) 16 levels, seed 6 | 4.51 -> 3.95%; with row scale 3.97 -> 3.55% | cuts the *certified* error too (-11%), but the scan needs a table lookup per 16 codes; worth -3.4 / -1.6 only if that is free |
| scale grid of 4 / 16 / 64 values; + least-squares rescale | 4.08 / 3.97 / 3.95 / 3.96% | 16 values (4 bits) is all it takes |
| nibble-band error as 2 / 4 / 8 block norms | 3.94 / 3.90 / 3.84% (from 3.97) | no: a byte each for 1% |
| tail as 2 / 4 / 8 block norms | 3.91 / 3.83 / 3.67% | no: 7 bytes for -7.6% |
| error and tail in ONE weighted number | 4.05% at the right weight, 4.9-5.2% a factor 2 off | fragile; not worth the byte |
| tail norm in 4 bits | 4.61% | no: a byte each, 12 bits for \|B\|^2 |
| triangle form of the head bound, max with ours [hill, c_tri] | 4.068 -> 4.067% | no: tighter only for rows nearer the query than the origin |
| error against the part of A orthogonal to the code (note 06, 8.3), exact \|D\|^2 and <D, e> | 2.847 -> 2.821% | no: for the rows level 1 decides, the code is nearly orthogonal to the query |
| box-and-sphere error term (error inside its cell box AND of known norm), seed 4 | 0.981 of the Cauchy-Schwarz term on average, 0.955 at best | no: 2% of a quarter of the slack |
| sign bits of [184, 256) with a gain per row (9 bytes x 2.0 + 2) | 1.250% at C1 = 160 | level with... |
| ...28 more nibble coordinates for the same price | 1.289% at C1 = 159.6 | ...so a third kind of loop buys nothing |
| head and band coded as residuals to the k-means list centre (316 lists), seed 5 | 2.85 -> 2.63%; band error -6% | level: +3.5 priced bytes a row at 316 rows per list (1.1 at 1,000) |
| + the tail norm of the residual (needs the whole centre per list) | 2.46%; residual tail = 0.978 of the tail | level at best: within-list energy is 0.50 in the head but 0.88 / 0.96 / 0.95 in band / [184,256) / tail |
| (5,3)-bit bytes: 0 / 16 / 32 / 48 / 64 / 80 of them | 2.92 / 2.81 / 2.75 / 2.75 / 2.79 / 2.86% | kept at 32, but it is 6% of survivors |

Numbers in 4 bytes: from exact numbers to (12-bit |B|^2, three bytes through 256-entry quantile
tables, rounded the safe way) costs 0.07 points of survivors (3.97 -> 4.04%). The coordinator's
PQR recipe (per-partition minimum and step) would recover part of that; a global table was enough.

## 5. Techniques surveyed

Read through search extracts of the primary sources (papers, specs, project docs), not cover to cover; the first
round's note 02 has the vector-search quantisers in more depth.

| technique | from | transfers? |
|---|---|---|
| Reverse water-filling, Lloyd-Max, transform coding | rate-distortion theory | Allocation: no, wrong objective (delta^2). Levels: yes for the error norm (-11%), but non-uniform levels need a lookup in the scan. |
| SAQ's plan error `sigma^2 / 2^B` and DP over segments | SAQ, SIGMOD 2026 | Yes: it is the linear model of section 2. A DP is not needed with two widths; a sweep is enough. |
| Prefix (embedded) codes: high bits are a valid coarser code | SAQ / CAQ; bit-plane coders (EZW, JPEG2000, ZFP) | Yes: level 1 reads high nibbles, level 2 the low ones. Limit found: an embedded refinement cannot repair a clipped coordinate, which is what pushed fetches to 15. |
| Per-vector scale (min/max), two-level residual LVQ-B1xB2 | LVQ, VLDB 2023 | Yes: one scale a row for the band, -11% survivors; the last level's residual byte is LVQ's second level with the step set by the row's largest residual. |
| Turbo LVQ's permuted layout (2 instructions to unpack 16 dimensions) | Intel SVS, 2024 | Not needed with sdot (the dot product takes bytes); see section 6 for a 4-instruction variant. |
| Code adjustment (coordinate descent on the cosine) | CAQ / extended RaBitQ | No for a certificate: with the error norm stored, round-to-nearest at the best scale is already the minimum; least-squares rescale added nothing. |
| Block floating point, shared exponent per block of 16 | DSP; MSFP-12, SmartBlock (DNN accelerators); AAC scale factors | Twice: (a) the row scale above; (b) on the *query's* int8 weights, a unit per 16 coordinates cuts the weight-rounding allowance the hill leaves out by 2.4x on the baseline (section 6). Per-block scales inside a row were not tried (a multiply per block). |
| Endpoints + low-bit indices, per-block mode, trits and quints (BISE: 1.6 and 2.33 bits a symbol) | texture codecs ASTC / BC7 | Endpoints + indices is LVQ. Fractional bits need a 243-entry decode, not a 16-entry shuffle: no. Per-block mode would be a per-list allocation: not tried. |
| Error-bounded compressors: SZ (predict + bins of the bound's width + Huffman), ZFP (block exponent + embedded planes, fixed-rate mode), cuSZp / SZx (fixed length per block from the block's largest residual) | HPC | Entropy coding and variable-length blocks break a fixed-stride scan. What transfers is cuSZp's rule "the width of a block is set by its largest value": that is the residual byte's row scale. ZFP's own docs rate its fixed-rate mode (the only one a scan could use) far worse per bit than fixed-accuracy. |
| ByteSlice / BitWeaving: codes sliced by byte or bit, most significant slice first, early stop | column stores, SIGMOD 2013 / 2015 | It is K06 and our levels. ByteSlice measured the chance of stopping after 4 bits at about 0 and after a byte at 0.88 (random codes): slices coarser than a bit, as here. |
| 4-bit fast scan: 16-entry tables in registers, 8-bit entries, 32 rows at a time | André et al. VLDB 2015; Faiss; ScaNN | Would make any 4 bits cost one lookup (2 x 2 bits, 4 x 1 bit, a 16-point VQ). André et al. already round tables to get *lower bounds*, so a certified table kernel has precedent. Not on the price list and its 8-bit entries add about half a unit of slack per nibble: next step, not scored. |
| Lattices (D4, E8), NestQuant | information theory | At most 0.65 dB (7% of delta) for E8 on a quarter of the slack: under 2% of slack. No. |
| Anisotropic (score-aware) loss | ScaNN | No: it protects the error along the row for near queries; the first level decides far rows, for which the code is orthogonal to the query (measured, section 4). |
| Dither; stochastic (unbiased) rounding; inner-product-aware quantisation (arXiv 2606.00289) | signal processing; 2026 theory | No: they trade a larger error norm for unbiasedness, and a certificate pays for the norm. |
| Posits, logarithmic numbers, 8-bit floats | number formats | For the row's numbers a log or quantile table per byte: yes (seed 2). For coordinates: no, they are Gaussian, not heavy-tailed (LVQ's authors report the same). |
| Entropy-constrained quantisation, tANS | coding | No: a 1-2 GB/s decoder in front of a 50-115 GB/s scan. |

## 6. What the hill does not see

- **The nibble price decides the allocation result.** Repricing `c_best` from its raw components
  with a nibble byte at p instead of 1.4: cache 407 (p = 1.0), 441 (1.4), 491 (2.0); ram 189, 222,
  272. Against the int8-only version of the same improvements (`c_meta4_final` 489.2 / 241.6, or
  `c_i8_144` 462.4 / 238.5), the mixed code stops winning at about p = 1.6 on both scores (ram: 222.0 + 83 (p - 1.4) against
  238.5; cache: `c_wide` 434.6 + 82 (p - 1.4) against `c_i8_160` 454.8).
  By instruction count a nibble *coordinate* costs 1.25 int8 coordinates with the usual unpack
  (5 instructions for 32 against 2 for 16), which would be p = 2.5 on a table in cache; the fitted
  1.4 says bytes matter even there. If timings move p, move the layout along the table in
  section 3, or fall back to `c_i8_144`: the numbers, the level sizes and the residual byte keep
  their -44 / -17 without any 4-bit code.
- **A 4-instruction nibble kernel** (not timed): `sdot(v, W1) + sdot(v >> 4, W2)` with
  `W1 = w_lo` and `W2 = w_hi - 16 w_lo` gives `sum w_lo lo + w_hi hi` without masking the low
  nibble. Then a nibble coordinate costs exactly an int8 coordinate in instructions and half in
  bytes. Price: W2 must fit int8, one bit of weight precision.
- **Weight rounding.** The baseline's level 1 with int8 query weights in one unit adds an allowance
  of 4.1% of its slack (Cauchy-Schwarz on the rounding error, mean over queries); a unit per 16
  coordinates (block floating point on the query side) makes it 1.7%. For int8 x 24 + nibble x 160
  it is 3.1% with a unit per segment, 2.0% per 16 coordinates: the mixed code is no worse off than
  the baseline on the term the hill leaves out.
- **Per-row work.** `c_best` adds one multiply (the scale) and replaces three float loads by three
  table lookups; the 5 + 3 bytes need their own masks. I have not timed any of it.

## 7. For the other scouts

- Bounds: the three tighter error terms I could think of or was handed (triangle maximum,
  orthogonal part of A, box and sphere) are each worth under 1-2% of survivors at 4 bits. The
  error term is not where the looseness is; the tail is 76% of the slack. Eight tail norms instead
  of one buy 7.6%.
- Bases: the allocation rule `bits_j = log2 lambda_j + c` holds in any basis; the cliff at 256 is
  what caps the code. A basis that moves energy forward shifts every number in this note.
- Group skipping: quantile tables make a byte-sized number as good as a float, so per-group
  minima/maxima of the row numbers are cheap to store.
- Probabilistic: a calibrated tail on top of `c_best`'s level 1 should stack (the code changes the
  head's bytes, not the tail's law); the weighted-norm trick applies to any mix of widths.

## 8. What I would try next

1. Time the nibble loop (plain and the 4-instruction form) at 100k and 1M: it fixes p, which fixes
   the layout. This is the largest uncertainty in the note.
2. A table kernel with entries rounded up (certified fast scan): 2 x 2 bits or 4 sign bits per
   lookup for coordinates 176-256. The linear model says about 25% more slack removed per byte at
   the margin than 4-bit codes; the 8-bit tables give some of it back.
3. Re-run the layout sweep with the real scan's bar (13.8% at the baseline) and at 1M rows; expect
   the optimum one or two steps wider.
4. Per-list scale and allocation for the band (ASTC's per-block mode): the head's within-list
   energy is half, so lists differ; rows of one list share a loop, so it costs nothing to scan.
5. Lloyd-Max levels if a `tbl` per 16 codes turns out cheap on the target CPU.
