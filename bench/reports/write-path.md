# Write path: measurements

## G4: cheaper `analyze_row` (Task 6)

Goal: analyzed pending rows (`pending_analyzed = on`) cost little more per INSERT than raw ones,
with no output byte changed. Engine commit 2d42ecb on piece-wp-g4 (from 35000b7).

### How it was measured

- **Instructions per INSERT**: `gates/gate-wp/gate.sh g4` (backend_ab, I19), pg-head release
  build with the shipped features, sides `data-g4-off` and `data-g4-on`. Each repetition
  recreates the table and index (`max_mutable_segment_size = 64 MB`, `pending_analyzed = off|on`),
  inserts 200 warm-up rows, then 2,000 timed single-row INSERTs of `writepath_rows` text. The
  ".open" file (the same without the 2,000) is subtracted. Flushes must be 0 and pending rows
  2,200. Each side must fail the other side's file (the reversed check passed for all 17). REPS=5
  for the baseline and final runs, on fresh data directories; REPS=3 per cut.
- **Wall-clock**: `writepath.sh insert` (p50 µs) and `firstuse` (median µs), tuples
  `off|on,off,off,4`, each side run twice (order off, on, on, off). Measured at the baseline and
  the final build only.
- **Profiles**: macOS `sample` at 1 ms for 40 s, on one backend of a build with the shipped
  features plus `bitbm25/prof`. The backend runs 30 rounds of a fresh table and 15,000
  single-row INSERTs.
- **Keep rule**: a change stays only if it takes at least 2% off the on side's instructions per
  INSERT for `standard`, or for the worst analyzer. The worst is `ngram`: it has the highest
  on/off ratio at the baseline, 4.63.

### Changes

| change | standard on | ngram on | kept |
|---|---:|---:|---|
| baseline 35000b7 | 265,579 | 955,843 | |
| P: sort tokens by an 8-byte prefix key, not slice compares | 255,647 (-3.7%) | 671,628 (-29.7%) | yes |
| H: group tokens by term in a hash table, then sort only distinct terms (candidate 1) | 255,597 (-0.0%) | 604,388 (-10.0%) | yes |
| V: write varints straight into the buffer when 10 bytes fit (candidate 4) | 252,328 (-1.3%) | 583,047 (-3.5%) | yes |
| R: reserve each field's section bytes once (candidate 2, engine half) | 249,124 (-1.3%) | 575,452 (-1.3%) | no |
| (a): convert= preflight (carried item; changes only the off side) | 253,362 | 582,888 | yes (required) |
| K: build sort keys without a copy through a buffer (candidate 5) | 251,886 (-0.6%) | 571,548 (-1.9%) | no |
| G: group tokens as they are emitted, copying each term once (candidate 5) | 252,623 (-0.3%) | 575,108 (-1.3%) | no |
| S: sort distinct terms as integers (key, length, index) (candidate 5) | 252,740 (-0.2%) | 566,582 (-2.8%) | yes |

Each change is measured against the state just before it (P+H+V+(a) for K, G and S). Candidate 3,
borrowing token bytes from the value, can't apply to any shipped analyzer. All 17 shipped
analyzers fold case and accents, so no token is a slice of its value. A probe found 0 of 1,411
tokens aliasing their value, so candidate 3 was rejected without a build.

### Instructions per INSERT, before (35000b7) and after (2d42ecb)

| analyzer | off before | on before | on/off before | off after | on after | on/off after | on change | on - off before | on - off after | change |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| standard | 204,228 | 265,579 | 1.300 | 204,447 | 250,629 | 1.226 | -5.6% | 61,351 | 46,182 | -24.7% |
| whitespace | 204,331 | 256,745 | 1.257 | 204,699 | 241,503 | 1.180 | -5.9% | 52,414 | 36,804 | -29.8% |
| simple | 205,251 | 257,875 | 1.256 | 205,713 | 244,099 | 1.187 | -5.3% | 52,624 | 38,386 | -27.1% |
| literal | 206,082 | 228,935 | 1.111 | 206,886 | 227,364 | 1.099 | -0.7% | 22,853 | 20,478 | -10.4% |
| regex | 206,629 | 285,228 | 1.380 | 207,177 | 270,625 | 1.306 | -5.1% | 78,599 | 63,448 | -19.3% |
| source_code | 220,013 | 337,589 | 1.534 | 224,416 | 301,771 | 1.345 | -10.6% | 117,576 | 77,355 | -34.2% |
| chinese_compatible | 214,065 | 387,336 | 1.809 | 214,524 | 345,843 | 1.612 | -10.7% | 173,271 | 131,319 | -24.2% |
| ngram | 206,236 | 955,843 | 4.635 | 208,011 | 567,163 | 2.727 | -40.7% | 749,607 | 359,152 | -52.1% |
| edge_ngram | 204,223 | 330,145 | 1.617 | 205,734 | 284,977 | 1.385 | -13.7% | 125,922 | 79,243 | -37.1% |
| icu | 204,041 | 274,584 | 1.346 | 209,062 | 261,637 | 1.251 | -4.7% | 70,543 | 52,575 | -25.5% |
| jieba | 210,330 | 449,135 | 2.135 | 209,862 | 423,638 | 2.019 | -5.7% | 238,805 | 213,776 | -10.5% |
| jieba_search_off | 219,410 | 390,908 | 1.782 | 212,070 | 352,998 | 1.665 | -9.7% | 171,498 | 140,928 | -17.8% |
| chinese_compatible_t2s | 515,118 | 599,897 | 1.165 | 411,785 | 551,778 | 1.340 | -8.0% | 84,779 | 139,993 | +65.1% |
| jieba_s2twp | 736,760 | 777,670 | 1.056 | 515,179 | 765,879 | 1.487 | -1.5% | 40,910 | 250,700 | +512.8% |
| lindera_ja | 224,926 | 735,636 | 3.271 | 217,619 | 683,401 | 3.140 | -7.1% | 510,710 | 465,782 | -8.8% |
| lindera_ja_nfkc_reading | 1,036,319 | 1,115,135 | 1.076 | 1,033,760 | 1,066,172 | 1.031 | -4.4% | 78,816 | 32,412 | -58.9% |
| lindera_ko | 213,384 | 879,207 | 4.120 | 212,589 | 855,591 | 4.025 | -2.7% | 665,823 | 643,002 | -3.4% |

The off side has no code change here beyond `tokenized_len`'s match. Its moves (icu +2.5%,
source_code +2.0%, jieba_search_off -3.3%, lindera_ja -3.2%) are run-to-run spread: one build
measured twice on fresh data directories differs by up to 2.6%. See the follow-up below.

The two `convert=` analyzers show a higher on/off after the change, and a larger on - off,
because their off side got cheaper (item (a)). A raw INSERT used to tokenize the whole converted
row to check its positions. Now it converts the row and applies the tokenizer's own bound to the
converted bytes. `lindera_ja nfkc=on reading_form=on` still analyzes in full on the off side,
since a reading can be longer than its token and so has no bound.

### Wall-clock, before and after

Insert p50 (µs) and firstuse median (µs) are each the mean of that side's two calls. The
first column group is 35000b7, the "after" group 2d42ecb. The final run was noisy: when it
started, the machine had 33% memory free and 12.7 GB of swap in use (59% free and 7.7 GB at the
baseline). A side's two calls differ by up to 2x on firstuse (standard off: 701 and 357 µs) and
on some insert p50s (lindera_ja off: 97.7 and 44.1 µs). Only the large changes stand out from
that noise. ngram's insert p50 went from 96.2 to 68.9 µs (on/off 1.92 to 1.23), and the
convert= analyzers' off side got faster (jieba_s2twp insert p50 off 81.5 to 67.1 µs, firstuse
off 183 to 134 ms). jieba_s2twp's firstuse drop is code: the raw INSERT no longer tokenizes the
converted row with Jieba, so it no longer loads Jieba's dictionary. chinese_compatible_t2s's
firstuse rise (107.6 to 141.5 ms, on side 107.3 to 136.7) is that run's inflation: its INSERT
loads OpenCC before and after, and the quieter follow-up run reads 109.4 ms. The instruction
counts above are the measure of record.

| analyzer | insert p50 off | insert p50 on | on/off | after: off | on | on/off | firstuse off | firstuse on | on/off | after: off | on | on/off |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| standard | 50.8 | 56.1 | 1.105 | 48.4 | 51.2 | 1.059 | 308 | 313 | 1.018 | 529 | 475 | 0.897 |
| whitespace | 50.2 | 55.2 | 1.099 | 48.2 | 53.3 | 1.107 | 292 | 300 | 1.026 | 457 | 538 | 1.176 |
| simple | 49.7 | 54.8 | 1.102 | 47.9 | 53.4 | 1.116 | 299 | 313 | 1.045 | 473 | 537 | 1.134 |
| literal | 50.0 | 50.5 | 1.010 | 49.8 | 51.8 | 1.040 | 300 | 295 | 0.982 | 430 | 488 | 1.133 |
| regex | 48.3 | 56.1 | 1.160 | 51.1 | 54.7 | 1.070 | 505 | 578 | 1.144 | 704 | 810 | 1.150 |
| source_code | 48.6 | 59.7 | 1.229 | 44.6 | 55.2 | 1.237 | 299 | 315 | 1.052 | 418 | 499 | 1.194 |
| chinese_compatible | 49.7 | 60.1 | 1.207 | 45.1 | 57.0 | 1.265 | 296 | 325 | 1.098 | 464 | 628 | 1.354 |
| ngram | 50.0 | 96.2 | 1.922 | 56.0 | 68.9 | 1.232 | 303 | 373 | 1.232 | 446 | 501 | 1.123 |
| edge_ngram | 50.0 | 58.9 | 1.179 | 44.9 | 55.7 | 1.242 | 301 | 314 | 1.044 | 427 | 503 | 1.176 |
| icu | 49.8 | 55.5 | 1.114 | 49.3 | 58.3 | 1.182 | 299 | 317 | 1.060 | 432 | 511 | 1.182 |
| jieba | 49.3 | 64.9 | 1.317 | 50.0 | 70.7 | 1.414 | 302 | 77,183 | 255.733 | 443 | 84,099 | 189.866 |
| jieba_search_off | 49.8 | 60.5 | 1.216 | 50.1 | 61.9 | 1.235 | 299 | 77,368 | 258.514 | 429 | 85,100 | 198.451 |
| chinese_compatible_t2s | 64.7 | 73.1 | 1.131 | 63.9 | 71.3 | 1.117 | 107,550 | 107,295 | 0.998 | 141,486 | 136,713 | 0.966 |
| jieba_s2twp | 81.5 | 84.6 | 1.038 | 67.1 | 88.7 | 1.322 | 183,342 | 183,587 | 1.001 | 134,283 | 209,204 | 1.558 |
| lindera_ja | 50.9 | 76.9 | 1.509 | 70.9 | 76.6 | 1.080 | 552 | 761 | 1.379 | 766 | 1,039 | 1.357 |
| lindera_ja_nfkc_reading | 88.5 | 97.1 | 1.097 | 105.9 | 103.0 | 0.972 | 1,027 | 1,063 | 1.036 | 1,290 | 1,297 | 1.005 |
| lindera_ko | 43.6 | 78.9 | 1.809 | 46.6 | 84.0 | 1.801 | 46,400 | 46,741 | 1.007 | 50,730 | 50,212 | 0.990 |

### What is left (final profile)

`RowAnalyzer::encode`'s samples, split by whether a frame is `for_each_token` or one of its
callees (the analysis chain, the tokenizers' crates, `try_field_tokens`):

| analyzer | in the tokenizer and filters | outside | largest outside |
|---|---:|---:|---|
| standard | 40.8% | 59.2% | encode's own code 29.2% (hash grouping, the token copy, the encode loop), section-buffer growth 15.5%, sort 7.7%, varints 3.9%, prefix compare 2.5% |
| whitespace | 29.6% | 70.4% | encode's own code 37.9%, buffer growth 15.8%, sort 7.6%, varints 5.5%, prefix compare 2.8% |
| ngram | 25.0% | 75.0% | encode's own code 48.4% (of which grouping ~47%, the token copy and tokenizer call site ~30%), sort 13.3%, varints 6.2%, buffer growth 4.3%, prefix compare 2.5% |
| lindera_ko | 93.8% | 6.2% | encode's own code 3.2% |

The stop rule holds for `lindera_ko` only. For `standard`, `whitespace` and `ngram`, the
remaining functions outside the tokenizer each hold well over 2% of the on - off cost. But the
changes aimed at them each took less than 2% off instructions per INSERT, so the keep rule
dropped them: R (buffer growth) 1.3%, K (key building) 1.9%, G (grouping on the fly) 1.3%.

### Follow-up: analyze each row once (piece-wp)

The engine and extension changes are committed on piece-wp, after 5b956a6 (Task 6) and c493073.
The baseline "fu-base" is c493073. The final "fu-final" was built from a working tree on c493073
with nine files changed, taken to be the follow-up's commit (2c2c77d); no commit holds the tree
it was built from, so that can't be checked now. The changes:

1. **Analyze once.** Without `pending_analyzed`, a row whose text length doesn't bound its
   positions used to be analyzed in full to check it, then stored raw and analyzed again by every
   flush and query. It is now stored analyzed. If the analysis is refused, or its record would
   pass the body limit, the row is checked and stored raw as before. Each record is built in one
   pre-sized buffer, with no second body buffer and no copy. The section is written into one
   buffer per backend, which doesn't grow again from row to row.
2. **Read and flush.** An analyzed record is decoded twice, not three times: one validating pass
   that looks no term up, then the posting pass. The pass that counts new terms runs only when a
   segment nears its 2^32 - 1 distinct-term limit. `verify` keeps a whole-section check.
3. **The R, K and G cuts and Chain's buffers, measured as one bundle**: reserve per field, sort
   keys without a copy, grouping as tokens are emitted, and the filter chain's two term buffers
   reused per thread (each kept up to 4 KiB).
4. **`tokenized_len`** (the `convert=` preflight) sums the converted pieces' lengths, without
   building the per-character source map.

An index with `pending_analyzed = off` can now hold analyzed records, so flush every index
(VACUUM) before going back to an earlier release (pg/README.md).

#### How it was measured

g4 runs (fresh data directories, REPS=5) carry a run-to-run spread. The same build measured
twice differs by up to 2.6% on the off side and 2.8% on the on side. So each change was judged
by a direct A/B instead: two builds in one backend_ab run, ports 29710 and 29711, each on its own
data directory, with g4's own workload files. In the follow-up's runs the repetitions agreed
within 0.8% (their logs keep medians only), and a control the change can't reach moved 0.3% or
less. Fix round 1's logs keep every rep, and there one rep's B/A sat 2.4% above its run's (the
ratio of the two sides' medians). The first row has no control: standard off's INSERT writes a
raw record through `raw_entry`, which item 2 pre-sizes, so its -0.17% is the change's own effect.

| change (direct A/B, 2,000 INSERTs) | standard on | ngram on | lindera_ko on | standard off (control in rows 2 and 3) | other |
|---|---:|---:|---:|---:|---|
| 1 and 2: analyze once, pre-sized records, section buffer (fu-base vs A + 4) | -2.95% | -1.36% | -0.36% | -0.17% | lindera_ja nfkc_reading off +2.22% |
| 4: `tokenized_len` (final less 4 vs final) | | | | -0.31% | jieba_s2twp off -2.20%, chinese_compatible_t2s off -0.66% |
| 3: the bundle (A + 4 vs A + 4 + bundle at 64 KiB, build 2d88aa9d) | -0.23% | -3.16% | -0.20% | +0.02% | chinese_compatible_t2s off -0.29% |

The bundle stays because it takes 3.16% off ngram, the worst analyzer under the keep rule, and
changes no byte. At this baseline lindera_ko has the highest on/off (4.06, ngram 2.75). The
ruling kept ngram, and lindera_ko is shown as well. lindera_ja nfkc_reading's off side rises
2.2% because those rows, which have no length bound, are now encoded and stored at INSERT. The
flush and the query get that back:

| one statement over 2,200 pending rows | fu-base | fu-final | change |
|---|---:|---:|---:|
| standard on, read (`body ==> 'w'`) | 148,424,873 | 112,177,582 | -24.4% |
| standard on, flush (VACUUM) | 166,693,983 | 132,754,196 | -20.4% |
| ngram on, read | 980,609,295 | 702,755,328 | -28.3% |
| ngram on, flush | 1,007,065,054 | 731,239,418 | -27.4% |
| lindera_ja nfkc_reading off, read | 2,074,003,199 | 111,975,816 | -94.6% |
| lindera_ja nfkc_reading off, flush | 2,083,283,219 | 121,030,890 | -94.2% |
| standard off, read (raw rows) | 232,420,663 | 230,484,997 | -0.8% |
| standard off, flush (raw rows) | 244,920,285 | 241,853,002 | -1.3% |

The standard off rows (-0.8% and -1.3%) are within noise: no change reaches a raw row's read or
flush, so they show nothing either way.

#### Instructions per INSERT, 35000b7 (before Task 6) and fu-final

| analyzer | off before | on before | on/off before | off after | on after | on/off after | on change | on - off before | on - off after | change |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| standard | 204,228 | 265,579 | 1.300 | 203,269 | 244,454 | 1.203 | -8.0% | 61,351 | 41,185 | -32.9% |
| whitespace | 204,331 | 256,745 | 1.257 | 201,649 | 233,290 | 1.157 | -9.1% | 52,414 | 31,641 | -39.6% |
| simple | 205,251 | 257,875 | 1.256 | 201,826 | 234,500 | 1.162 | -9.1% | 52,624 | 32,674 | -37.9% |
| literal | 206,082 | 228,935 | 1.111 | 202,311 | 221,516 | 1.095 | -3.2% | 22,853 | 19,205 | -16.0% |
| regex | 206,629 | 285,228 | 1.380 | 203,562 | 263,128 | 1.293 | -7.7% | 78,599 | 59,566 | -24.2% |
| source_code | 220,013 | 337,589 | 1.534 | 215,709 | 284,983 | 1.321 | -15.6% | 117,576 | 69,274 | -41.1% |
| chinese_compatible | 214,065 | 387,336 | 1.809 | 207,022 | 329,659 | 1.592 | -14.9% | 173,271 | 122,637 | -29.2% |
| ngram | 206,236 | 955,843 | 4.635 | 202,434 | 539,604 | 2.666 | -43.5% | 749,607 | 337,170 | -55.0% |
| edge_ngram | 204,223 | 330,145 | 1.617 | 202,971 | 276,531 | 1.362 | -16.2% | 125,922 | 73,560 | -41.6% |
| icu | 204,041 | 274,584 | 1.346 | 202,358 | 252,230 | 1.246 | -8.1% | 70,543 | 49,872 | -29.3% |
| jieba | 210,330 | 449,135 | 2.135 | 206,161 | 412,955 | 2.003 | -8.1% | 238,805 | 206,794 | -13.4% |
| jieba_search_off | 219,410 | 390,908 | 1.782 | 207,893 | 346,545 | 1.667 | -11.3% | 171,498 | 138,652 | -19.2% |
| chinese_compatible_t2s | 515,118 | 599,897 | 1.165 | 398,882 | 539,252 | 1.352 | -10.1% | 84,779 | 140,370 | +65.6% |
| jieba_s2twp | 736,760 | 777,670 | 1.056 | 490,443 | 755,659 | 1.541 | -2.8% | 40,910 | 265,216 | +548.3% |
| lindera_ja | 224,926 | 735,636 | 3.271 | 218,207 | 673,386 | 3.086 | -8.5% | 510,710 | 455,179 | -10.9% |
| lindera_ja_nfkc_reading | 1,036,319 | 1,115,135 | 1.076 | 1,055,865 | 1,056,591 | 1.001 | -5.2% | 78,816 | 726 | -99.1% |
| lindera_ko | 213,384 | 879,207 | 4.120 | 210,844 | 850,246 | 4.033 | -3.3% | 665,823 | 639,402 | -4.0% |

Against fu-base, the on side drops 0.7% to 5.3% for every analyzer. These are separate g4 runs,
so each cell carries the spread above, and the direct A/Bs measure each change.

#### Wall-clock, 35000b7 and fu-final

This run was quieter than Task 6's final run: 46% memory free and 11.0 GB of swap. A side's two
calls agree within a few percent on first use. Insert p50 is still only a few µs wide, and
several on sides read under their off sides (simple: 38.9 vs 49.3 µs), so read only large moves
there.

| analyzer | insert p50 off | insert p50 on | on/off | after: off | on | on/off | firstuse off | firstuse on | on/off | after: off | on | on/off |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| standard | 50.8 | 56.1 | 1.105 | 44.4 | 54.4 | 1.225 | 308 | 313 | 1.018 | 300 | 314 | 1.046 |
| whitespace | 50.2 | 55.2 | 1.099 | 50.0 | 44.0 | 0.880 | 292 | 300 | 1.026 | 295 | 312 | 1.057 |
| simple | 49.7 | 54.8 | 1.102 | 49.3 | 38.9 | 0.789 | 299 | 313 | 1.045 | 290 | 302 | 1.039 |
| literal | 50.0 | 50.5 | 1.010 | 48.8 | 43.7 | 0.896 | 300 | 295 | 0.982 | 301 | 318 | 1.057 |
| regex | 48.3 | 56.1 | 1.160 | 49.0 | 47.4 | 0.967 | 505 | 578 | 1.144 | 535 | 593 | 1.108 |
| source_code | 48.6 | 59.7 | 1.229 | 51.1 | 49.0 | 0.959 | 299 | 315 | 1.052 | 315 | 313 | 0.995 |
| chinese_compatible | 49.7 | 60.1 | 1.207 | 42.5 | 49.3 | 1.159 | 296 | 325 | 1.098 | 308 | 324 | 1.051 |
| ngram | 50.0 | 96.2 | 1.922 | 49.4 | 61.7 | 1.250 | 303 | 373 | 1.232 | 299 | 333 | 1.115 |
| edge_ngram | 50.0 | 58.9 | 1.179 | 46.7 | 54.3 | 1.163 | 301 | 314 | 1.044 | 302 | 303 | 1.002 |
| icu | 49.8 | 55.5 | 1.114 | 41.7 | 53.0 | 1.270 | 299 | 317 | 1.060 | 308 | 323 | 1.046 |
| jieba | 49.3 | 64.9 | 1.317 | 49.3 | 63.3 | 1.284 | 302 | 77,183 | 255.733 | 302 | 79,902 | 264.593 |
| jieba_search_off | 49.8 | 60.5 | 1.216 | 50.7 | 60.0 | 1.183 | 299 | 77,368 | 258.514 | 304 | 78,196 | 257.240 |
| chinese_compatible_t2s | 64.7 | 73.1 | 1.131 | 62.2 | 70.3 | 1.130 | 107,550 | 107,295 | 0.998 | 109,416 | 108,933 | 0.996 |
| jieba_s2twp | 81.5 | 84.6 | 1.038 | 69.7 | 83.6 | 1.200 | 183,342 | 183,587 | 1.001 | 105,946 | 183,807 | 1.735 |
| lindera_ja | 50.9 | 76.9 | 1.509 | 50.9 | 76.3 | 1.500 | 552 | 761 | 1.379 | 565 | 757 | 1.339 |
| lindera_ja_nfkc_reading | 88.5 | 97.1 | 1.097 | 92.1 | 93.1 | 1.011 | 1,027 | 1,063 | 1.036 | 1,038 | 1,067 | 1.027 |
| lindera_ko | 43.6 | 78.9 | 1.809 | 51.3 | 76.7 | 1.495 | 46,400 | 46,741 | 1.007 | 46,179 | 47,115 | 1.020 |

- ngram's insert p50 on went from 96.2 to 61.7 µs (on/off 1.92 to 1.25), and lindera_ko's on/off
  from 1.81 to 1.50.
- First use is at the baseline for every analyzer except jieba_s2twp off, which went from 183
  to 106 ms. Its raw INSERT converts with OpenCC but no longer runs Jieba, so it now loads the
  same as chinese_compatible_t2s off (109 ms).

#### What is left (fu-final profile)

The split of `RowAnalyzer::encode`'s samples is now charged by the frame nearest the leaf. After
G, the grouping runs in the row's callback, which the compiler inlines into the tokenizer's
placement closure, and the old split counted that as the tokenizer's (`t6_sample.py --callback
analyzer.rs:458`).

| analyzer | in the tokenizer and filters | outside | largest outside |
|---|---:|---:|---|
| standard | 55.0% | 45.0% | grouping callback 20.1%, encode's own code 13.2%, sort 5.0%, table growth 3.3%, varints 2.9% |
| whitespace | 38.6% | 61.4% | grouping callback 24.8%, encode 20.1%, sort 8.7%, varints 3.6%, table growth 3.2% |
| ngram | 28.1% | 71.9% | grouping callback 32.1%, encode 17.3%, sort 14.0%, varints 4.2%, table growth 3.7% |
| lindera_ko | 94.3% | 5.7% | grouping callback 2.4%, encode 1.4% |

Under the same rule, Task 6's final reads 37.3% inside for standard, 26.2% for whitespace, 25.0%
for ngram and 93.4% for lindera_ko. The stop rule (every function outside the tokenizer under 2%
of the on - off cost, or at least 90% of that cost inside it) still fails for standard,
whitespace and ngram. lindera_ko meets it through the 90% branch: 94.3% lies inside. The shortfall
goes to the gate.

#### Fix round 1 (piece-wp 5794b66)

The review's fixes change two things on the write path, both measured in direct A/Bs (raw logs:
the workspace's ab-logs/, each with a header naming both builds):

- A raw row whose text doesn't bound its positions is analyzed once, even when it is refused or
  its analyzed record is too large for its body (it used to be tokenized a second time to check
  it). Ten refused lindera_ja nfkc_reading rows: -47.3% (test builds, 3 reps: 0.526, 0.528,
  0.529).
- Records are built in one per-backend buffer, with the section written in place, so no section
  is copied into its record. 2,000 INSERTs, fu-final vs 5794b66: lindera_ja nfkc_reading off
  +0.05% (3 reps), standard off -0.39% then +0.27% (3 and 5 reps), standard on +0.31% then -0.07%
  (3 and 5 reps). Standard off and on each changed sign between their two runs, so neither is a
  change; lindera_ja nfkc_reading off had one run, its three reps within 0.05% of 1.0. One rep's
  B/A sat 2.4% above its run's (standard on, second run).
