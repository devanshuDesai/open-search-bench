# 19. The calibrated scan (approximate mode): how little can be read per row

Scout `k`, 2026-11-28. Hill: `lab/vec/hill.py <idea> --probes 64` on cohere-100k, train queries
(64 of 316 lists, 22,296 rows in play). Constraint: kept >= 0.998, every constant fitted in
`prepare` from the rows. Scores are (cache, ram) per row in play. Code: `lab/vec/ideas/k_lib.py`
(the rule and its calibration, 200 lines) and thin `k_*.py` files, one per configuration.

## 0. Result

| idea | cache | ram | kept | fetched | level 1 reads | alive after level 1 |
|---|---|---|---|---|---|---|
| proof bound (`baseline`) | 723.31 | 351.44 | 1.0000 | 12.6 | 144 B | 22.4% |
| `k_lam` (tail x 0.5, given) | 516.93 | 255.09 | 1.0000 | 12.6 | 144 B | 1.46% |
| `k_raw128` (128 int8, calibrated per level) | 483.62 | 235.90 | 1.0000 | 10.6 | 132 B | 1.15% |
| `k_i96` (best int8-only level 1) | 453.09 | 205.16 | 1.0000 | 10.6 | 101 B | 1.21% |
| **`k_b160`** (160 sign bits + 4 B) | **406.49** | **153.23** | 0.9990 | 10.5 | 24 B, priced 44 | 2.05% |
| `k_sk8` (8 int8 + 128 sign bits + 5 B) | 410.89 | 155.91 | 1.0000 | 10.5 | 29 B, priced 45 | 2.32% |
| `k_sketch` (16 int8 + 128 sign bits + 5 B) | 409.97 | 159.54 | 0.9990 | 10.5 | 37 B, priced 53 | 1.62% |
| `k_safe` (`k_b160` at alpha = 0.0005) | 416.27 | 158.03 | 0.9990 | 10.5 | 24 B, priced 44 | 2.80% |

`k_b160` = 284.0 (level 1 on every row: 240 per-row work + 44 bytes) + 26.0 (the 2.05% that
survive read int8 [0, 256)) + 1.7 (0.11% read the rest) + 94.8 (10.57 fetches; the floor is 89.7).
In ram prices: 104.0 + 12.7 + 0.9 + 35.6. Against `k_lam`: -21% and -40%.

On 400 held-out train queries (never the hill's 100, never a test query; `s6_heldout.py`, the
hill's own scorer, 4,000 neighbours): `k_b160` kept 0.9988 (5 lost), 413.27 / 156.43; `k_safe`
kept 0.9995 (2 lost), 425.25 / 162.29.

## 1. What the first level should be (the main finding)

In approximate mode the first level does not have to prove anything, so it should be built to
*estimate* `<a, r>` (a = query minus list centre, r = row minus list centre) as well as possible
per byte, with one calibrated slack for what it did not read. Measured:

1. **Sign bits beat int8 for estimating.** One sign bit of a rotated coordinate removes 64%
   (2/pi) of that coordinate's variance for 0.25 byte-equivalents; int8 removes all of it for
   1.0. Per unit of price a first sign bit buys 2.5x what an int8 coordinate buys, and upgrading
   a sign bit to int8 buys 0.5x. The proof needed 8 bits because a bound pays for the worst case
   of the code's error (sqrt(d) too large); an estimate pays for its standard deviation. Result:
   the same survivors for less than half the bytes (96 int8 -> 1.2% alive; 16 int8 + 128 bits,
   priced 48 -> 1.6%; 160 bits, priced 40 -> 2.1%; 64 int8 -> 5.2%).
2. **Work on residuals to the list centre.** Same bytes, 12 to 40% fewer survivors (more at narrow
   heads): the centre's part of the unread inner product is known per list for free
   (`k_raw128` -> `k_res128`: alive 1.15% -> 0.86%).
3. **The slack must be per row and cosine-shaped when the level is int8 only**:
   `z * 2|a_rem||r_rem|` beats the per-query standard deviation `m * sigma` of BSA / MRQ / SAQ by
   2x in survivors at the same kept (0.85% against 1.9% at 128 coordinates, `s1_facts.py`). With
   the sign block in front the two are level (`k_var`): little is left in the remainder.
4. **Predicting the remainder** (credit it with beta = 0.5 times the cosine seen so far) is worth
   40% fewer survivors for int8-only levels (0.86% -> 0.50% at 128) and nothing behind a sign
   block, where it does not pay for the byte it needs (`k_b160b` 409.41 / 155.17 with it,
   `k_b160` 406.49 / 153.23 without).

The frontier is flat: every layout between 40 and 60 byte-equivalents lands within 1% of the
same score (406 to 412 cache; ram prefers the 44-byte ones). What is left is the 240 (cache) /
60 (ram) of per-row work that no first level can avoid, the fetch of the answer (90 / 34), about
45 bytes, and 21 to 30 / 10 to 14 for survivors. Under this price list the first level is done;
the next gain has to come from the per-row work (section 5).

The kept-versus-cost curve is also flat: alpha = 0.005 / 0.002 / 0.001 / 0.0005 costs
400 / 406 / 410 / 415 (cache) at kept 0.994 / 0.998 / 0.999 / 1.000 on the hill (`k_sketch`'s layout). A margin is
cheap; a miss budget buys little.

## 2. Techniques considered

| technique | where from | transfers? |
|---|---|---|
| ADSampling's hypothesis test | Gao & Long, SIGMOD 2023 (arXiv 2303.09855) | The frame (reject "dis <= tau" from a partial distance) is ours. Its estimator (random rotation, scale by D/d) is worse than a PCA head, and its eps0 is "tuned empirically". Not used. |
| DADE | Deng et al., PVLDB 18(3) | PCA + an empirical significance level (0.1). Same frame; the threshold is not tied to a recall target. |
| BSA / DDC error quantiles and learned linear classifier | Yang et al., arXiv 2404.16322 | Closest prior rule to seed 1: slack = m * sigma with sigma^2 = 4 sum_{i>d} q_i^2 sigma_i^2, or a linear model whose intercept is binary-searched to hit a recall on training queries. Measured as `rawvar` / `resvar` / `k_var`: the per-row cosine form is 2x better without a sign block. Their intercept search is calibration without a finite-sample statement. |
| RaBitQ estimator and its eps0 interval | Gao & Long, SIGMOD 2024 (arXiv 2405.12497); RaBitQ Library docs | **Used**: the sign block is RaBitQ's code and gain on a PCA sub-block of the residual. Its interval (eps0 = 1.9; the library says "validate recall for the target workload", and its IVF centroid scan "prunes using twice the standard margin") is replaced by a fitted z. |
| Extended RaBitQ, SAQ (sign bits first, then extra bits; Chebyshev m * sigma per segment) | arXiv 2409.09913; arXiv 2509.12086 | The cascade shape is the same. Codes between 1 and 4 bits are not on the price list; at these prices the second step should jump straight to int8 (nibble heads tie, `s2_codes.py`). |
| MRQ: PCA, RaBitQ on the leading coordinates, Chebyshev on the rest, three stages | Yang et al., PVLDB 19(6) 2026 (arXiv 2411.06158) | **The closest published design: `k_b160` is MRQ's layout.** Differences here: residual to the list centre in the remainder too, a per-row cosine slack, a prediction of the remainder, an optional int8 head, and a conformal constant with a stated guarantee instead of m. The layout is therefore not new; the calibration, the measured frontier and the budget split are. |
| LVQ / LeanVec two-level rerank; GINGER's rerank sweep | arXiv 2312.16335; arXiv 2611.08306 | Rerank a fixed number of candidates (2k to 64k). Measured as the rank rule: 4x more survivors than the threshold rule at 128 coordinates (820 rows against 187). Not used. |
| FINGER, Tribase, Flash (abstracts only) | WWW 2023; SIGMOD 2025; SIGMOD 2025 | FINGER estimates angles between residuals to a graph node from sign projections: the same estimator as the sketch, in a graph. Tribase subdivides lists and prunes by triangle inequalities (lossless; a partition idea). Flash: PCA + 4-bit PQ with tables in SIMD registers and a batch layout: a kernel for which the price of a nibble and of per-row work would differ from the hill's. |
| "Calibrated, Certified Pruning" (note 06 section 7) | Zenodo 2026 | Reports the quantity calibrated here (tail cosines 0.03 to 0.43 for neighbours). On our data: median 0.20, 99.8th percentile 0.62 at 128 coordinates; on residuals 0.17 and 0.60. |
| Wald's SPRT, group-sequential designs, alpha spending | Wald 1945; Lan-DeMets 1983; S-MILP, arXiv 2605.03406 | The cascade is a 3-look one-sided group-sequential test. S-MILP finds that cost-optimal designs spend the error budget early; measured here too (E19: level 1 should get 90%). SPRT's accept side ("surely in") buys nothing: the answer is fetched anyway. |
| Soft cascade, Viola-Jones, cascade ranking | Bourdev & Brandt 2005; Viola & Jones 2001; Gallagher et al. 2019 | The soft cascade's "rejection distribution vector" (how many positives each stage may lose) is the miss-budget split. Used as the one-knob family in the calibration. |
| Bandits: BanditMIPS, BoundedME, successive halving | arXiv 2212.07551; arXiv 1812.06360 | Rows are arms, coordinates pulls. Their confidence radii are union bounds over n and d (sigma sqrt(2 log(4 n d^2 / delta) / d)): looser than the proof bound after PCA at d = 768. Successive halving is the rank rule: measured, loses, because the scan knows the threshold. Not used. |
| Conformal risk control (CRC) | Angelopoulos et al. 2024 (arXiv 2208.02814) | **Used** to set the constants: a monotone loss (share of the 10 nearest dismissed), one knob, a finite-sample correction. |
| ConANN, CRC for Annoy, HNSW with CRC / learn-then-test | PVLDB 19(1) 2025; KTH theses 2025-26; arXiv 2607.02338 | All calibrate *how far to search* (probes, ef, budget). None found that calibrates the per-row pruning slack inside the scan. Learn-then-test would give a high-probability statement instead of an expectation; not needed for one monotone knob. |
| Conformalized quantile regression (slack as a function of features) | Romano et al. 2019 | Tried as "z depends on how close the threshold is" (E14): no gain. The slack is already scaled per row by the row's remainder norm and per list by the query's. Per-list z: not tried (it needs about 1,000 calibration neighbours per list). |
| Group summaries with a calibrated radius (cosine-law list pruning, block-max pruning with a relaxed threshold) | arXiv 2606.29968; BMP in sparse retrieval | For the partition and skipping scouts. To beat one dense level a group stage must dismiss more than 72% of the rows in play at 99.9% kept, because a dense stage is charged for dead rows too and a sparse one costs 1000 a row. A centre-only summary of 16 rows explains too little of each row. Not tried. |

## 3. How the constants are calibrated, and what is promised

`k_lib._calibrate`, run inside `prepare`, from the rows alone (about 10 seconds at 100k rows):

1. Sample 8,000 rows as stand-in queries. For each, its exact 10 nearest other rows over the
   whole table (candidates on the decoded int8 codes, re-ranked on the raw rows) and their true
   distances; tau = the 10th. No probe count is assumed (the whole-table tau is the tightest).
2. For every (query, neighbour) pair and every level, the z that level would need to keep it.
3. First quarter of the sample: beta (least squares through the origin of the true inner product
   on the predicted remainder), and per level the sorted curve of "z needed".
4. One knob `lam`: level 1 uses its curve's quantile at 1 - 0.9 lam, each later level at
   1 - 0.05 lam. The cascade's loss is monotone in lam.
5. Remaining three quarters (n = 6,000): the largest lam such that the neighbours the *whole
   cascade* loses number at most 10 (alpha (n + 1) - 1) = 50 of 60,000 (alpha = 0.001).

Constants that are design choices, not fitted: z1 = 1 (the sign estimate's own slack, in units of
its standard deviation; E16 shows 0 costs 2 points), the shares 0.9 / 0.05 / 0.05, alpha.

Promise (conformal risk control): for a query exchangeable with the rows, the expected share of
its 10 nearest that the cascade dismisses is at most alpha. Marginal over queries, not per query;
an expectation, not a high-probability bound.

How it held, on 4,000 held-out neighbours (400 train queries the hill does not score):

| alpha | lost on calibration batch | lost on held-out queries |
|---|---|---|
| 0.002 (`k_a002`) | 0.183% (allowed) | 0.175% |
| 0.001 (`k_sketch`, `k_b160b`, `k_sk8`, `k_b160`) | 0.072 to 0.083% | 0.050%, 0.075%, 0.125%, 0.125% |
| 0.0005 (`k_a0005`, `k_safe`) | 0.027 to 0.033% | 0.050%, 0.050% |

The promise is tight: real queries lose what the rows said they would, within sampling noise.
That is the good news and the warning. kept >= 0.998 on 100 queries means at most 2 of 1,000
neighbours lost; at a true miss rate of 0.1% that fails 8% of the time, at 0.05% 1.4% of the
time. So alpha = 0.001 (`k_b160`) meets 0.998 on average with a factor 2 to spare, and
`k_safe` (alpha = 0.0005, +10 cache, +5 ram) is the one to confirm if every 100-query sample has
to pass.

What breaks it: queries that are not like the rows (a different encoder for queries, another
domain, adversarial queries), or rows inserted later from another distribution. Measured here:
rows and held-out queries need the same z to within noise (level 1, 128 int8 coordinates: 0.434
from rows, 0.436 from queries). The last level is the exception worth knowing: rows-as-queries
have a heavier tail there (largest z needed 0.52, against 0.20 on real queries), so a rule that
takes the *maximum* over rows is wasteful, and a quantile is right. A cheap production guard,
not built: fully score one dismissed row in 10^4 and count how many were neighbours; over many
queries that estimates the miss rate on live traffic and detects drift.

## 4. Experiments

Scratch jobs (`lab/vec/scratch/k/s*.py`; R = rows as queries, T = train queries 100 to 399, never
the 100 the hill scores; "s" = share of rows in play alive after level 1, rule fitted on R,
checked on T) and hill runs (cache / ram / kept). One change per run.

| # | experiment | result | verdict |
|---|---|---|---|
| E1 | `s1_facts`: int8 head of h coordinates, raw form, slack z * 2 abs(A_t) rho, z = 0.998 quantile on R | h = 32 / 64 / 96 / 128 / 192 / 256: s = 41.7 / 10.9 / 3.0 / 0.85 / 0.21 / 0.09%; kept on T 0.9980 to 0.9990 | rows calibrate queries; survivors fall 3x per 32 coordinates |
| E2 | same, residual to the list centre | s = 24.0 / 6.7 / 2.1 / 0.74 / 0.20 / 0.09% | keep (12 to 40% fewer) |
| E3 | same, slack = per-query sd (`rawvar`, `resvar`) | h = 128: 1.9% and 2.0%; with a per-row scale 0.72% | the per-row scale is what matters |
| E4 | same, rank rule (keep the m best by estimate) | h = 128: m = 820 (3.7%); h = 96: 8.9%; h = 64: 24% | discard: 4x the threshold rule |
| E5 | `s2_codes`: level 1 = (int8, nibble, sign-bit block) mixes, 26 designs | at kept 0.998: 96 int8 -> 1.78%; 128 nibbles (89.6) -> 0.82%; 32 int8 + 128 bits (64) -> 0.88%; 16 int8 + 128 bits (48) -> 1.49%; 384 bits (96) -> 0.22%; 768 bits (192) -> 0.25% | sign blocks win; bits past coordinate 400 buy nothing |
| E6 | `s3_small`: the small end, margins, beta | 32 to 56 byte-equivalents all within 3 points of each other; alpha 0.002 -> 0.001 costs 25 to 35% more survivors; beta 0.3 to 0.6 best, 1.0 worse | frontier flat; fit beta |
| E7 | `k_raw128`: 128 int8 + 4, raw form, beta = 0, calibrated per level (seed 1 alone) | 483.62 / 235.90 / 1.0000 | keep over `k_lam` (-33 / -19): 12 fewer bytes, 1.15% alive, 10.6 fetched |
| E8 | `k_res128`: + residual form | 479.25 / 233.80 / 1.0000 | keep |
| E9 | `k_i128`: + beta fitted (0.55), one more byte | 475.99 / 232.70 / 1.0000 | keep |
| E10 | `k_i96`, `k_i64`: narrower int8 heads (seed 2) | 453.09 / 205.16 / 1.0000 and 471.07* / 197.63* / 1.0000 | 96 is the best int8-only level; 64 wins on ram only |
| E11 | `k_sketch`: 16 int8 + 128 sign bits + 5 | 409.97 / 159.54 / 0.9990 | keep (-43 / -46 against `k_i96`) |
| E12 | layouts: `k_sk8`, `k_sk24`, `k_sk8_96`, `k_sk8_192`, `k_b192`, `k_b160b` | 410.89 / 155.91; 415.05* / 166.15*; 431.09* / 161.69*; 412.18* / 164.72*; 411.16* / 160.15*; 409.41 / 155.17 (kept 0.999 to 1.000) | flat between 40 and 60 byte-equivalents |
| E13 | `k_b160`: 160 sign bits + 4, no beta | **406.49 / 153.23 / 0.9990** | best on both, and the simplest |
| E14 | `s5_tight` (b): slack = (z0 + zc * cos_req) * w2 | at kept 0.999: zc = 0 / 0.2 / 0.4 -> s = 1.50 / 1.71 / 1.82% | discard |
| E15 | `k_var`: remainder slack as per-query sd (against `k_sp25`) | 413.91* / 161.51* / 1.0000 against 411.20* / 160.16* | level to slightly worse |
| E16 | `k_z0`: no slack term for the sign estimate (against `k_sp25`) | 413.50* / 161.29* / 1.0000 | keep z1 = 1 (2 points) |
| E17 | `k_beta0`: `k_sketch` without the remainder prediction (against `k_sp25`) | 411.30 / 159.73 / 0.9980 against 411.20* / 160.16* | level: behind a sign block beta only pays for its byte |
| E18 | `k_respca`: sketch in the residuals' own principal basis (against `k_sp25`) | 411.90* / 160.50* / 1.0000 | discard (level; one more rotation) |
| E19 | miss budget split, last level's share 5% / 25% / 50% (`k_sketch`, `k_sp25`, `k_sp50`) | 409.97 / 411.20* / 414.57* | level 1 gets 90% |
| E20 | last level's z: largest needed by any calibration neighbour + 10% -> a quantile | fetched 11.3 -> 10.5; about -8 / -3 | keep |
| E21 | `s5_tight` (a): rescale the decoded inner product by g = abs(r)^2 / <r, decoded r> at the last level | rows passing at kept 0.9997: 10.46 -> 10.46 | discard (int8's shrink is 0.004%) |
| E22 | alpha: `k_a005`, `k_a002`, `k_sketch`, `k_a0005` | 400.07* / 154.91* / 0.9940; 406.36* / 157.88* / 0.9980; 409.97 / 159.54 / 0.9990; 415.35* / 162.17* / 1.0000 | the curve is flat; take the margin |
| E23 | `k_safe`: `k_b160` at alpha = 0.0005 | 416.27 / 158.03 / 0.9990 | the margin's price: 10 / 5 |
| E24 | `s6_heldout`: the hill's scorer on 400 held-out train queries | sections 0 and 3 | calibration holds |

\* logged before the fifth per-row byte (REM / abs(r_hb), needed by beta) was charged; 1.00 has
been added to both logged scores here (level 1 is a dense stage, so one byte is exactly one
point). Rows E15 to E18 were run with the last level's share at 25% and are compared with
`k_sp25`, the same setting.

Journal of mistakes: the first version stored the per-row gain and remainder norm on an 8-bit
*log* grid whose lower end was a row with a zero (27% steps); it still scored 421 / 164 because
the calibration absorbed the noise, and 418 / 162 once fixed. The first scratch job that called
`prepare` standalone was killed at 2.6 GB; `prepare` now overwrites the rotated rows with their
decoded codes in place and works in 5,000-row chunks (one n x d float32 array at a time).

Answers to the seeds: (1) one lam per level, fitted, in residual form; one number for all levels
is wrong by construction (0.35 to 0.47 at level 1, 0.50 after 256 coordinates, 0.23 on the last
level's own scale); per list untested; as a function of head distance no gain. (2) Yes: 96 int8,
or better 24 to 37 bytes of mostly sign bits. (3) Yes, twice: the centre's tail (residual form)
and, for int8-only levels, beta. (4) No: the rank rule needs 4x the survivors. (5) 90% at level 1; later levels on a
quantile, never on the maximum. (6) Section 3.

## 5. What is not in the scores, and what I would try next

- **The hill hands every stage the true threshold from the first row.** A real scan's threshold
  starts loose. Same for every idea, so ranks hold, absolute costs are optimistic.
- **Level 1 is declared as one stage of mixed kind** (int8 at 1.0, sign bits at 2.0 a byte, 4
  per-row bytes at 1.0). If the bit pass had to be a separate sweep, add one DENSE (240 / 60);
  `k_b160` has no int8 head, so for it the question does not arise.
- **`valid=False` in the log is expected**: in approximate mode the stages are estimates, not
  bounds; `kept` is the check.
- **The per-row work is now the cost** (240 of 406 in cache prices), and it was fitted on a
  row-at-a-time int8 kernel. The sketch is a fixed 24 to 36 bytes a row with one decision each:
  the natural kernel is block-transposed (FastScan / PDX: 32 rows per SIMD lane, nibble lookups
  for the sign dot, one vector compare and a movemask per block). That is a kernel timing, not a
  hill run, and it is the next experiment. A cheaper half-step: two rows per record coded as sum
  and difference, where min(e1, e2) = |a|^2 + m - 2<a, r_mid> - |D - 2<a, delta>| needs one
  compare for the pair. On the hill's own rule (per-row work charged once per group) that would
  score about 286 / 123, but whether a pair really costs one row's work is exactly what the hill
  cannot say, so it is not claimed.
- **For exact mode** (other scouts): the sketch proves nothing, but 24 bytes a row order the rows
  well enough to find the 10 nearest before anything is proved; a scan that reads the sketch
  first would start with a tight threshold. Not measured.
- **For the probing scouts**: rows are honest stand-ins for queries on this dataset, so a
  conformal probe-count rule (ConANN) could be calibrated at build time with no query log; and
  the calibration here is probe-count-free, so one index serves any `probes`.
- Calibrate on a query log when there is one (same code, replace the sampled rows); recalibrate
  after bulk inserts; check at 1M rows, where tau is tighter relative to the lists.
- Per-list z (Mondrian conformal) and PQ / FastScan codes for the block (4 bits per 4
  coordinates: lower distortion than 4 sign bits, and 0.7 against 1.0 on the price list if a
  table lookup is priced like a nibble, which is a kernel question again).

## 6. Files

- `lab/vec/ideas/k_lib.py`: the rule, `prepare`, the calibration.
- Ideas (each a configuration of `k_lib`): `k_b160` (recommended), `k_safe`, `k_b160b`, `k_sketch`,
  `k_sk8`, `k_sk24`, `k_sk8_96`, `k_sk8_192`, `k_b192`, `k_i64`, `k_i96`, `k_i128`, `k_res128`,
  `k_raw128`, `k_var`, `k_z0`, `k_beta0`, `k_respca`, `k_sp25`, `k_sp50`, `k_a0005`, `k_a002`,
  `k_a005`.
- Scratch: `lab/vec/scratch/k/s1_facts.py`, `s2_codes.py`, `s3_small.py`, `s5_tight.py`,
  `s6_heldout.py` (outputs of jobs 2 and 3 in `s2_out.txt`, `s3_out.txt`; held-out runs are in
  `log.tsv` as `k_heldout`).
- Index size: the exact index plus 24 bytes a row (`k_b160`: 20 of sign bits, |r|^2 on 16 bits,
  gain and remainder norm on 8 bits each), plus per list the rotated centre.
