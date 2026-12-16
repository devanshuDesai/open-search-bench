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
off 183 to 134 ms). The instruction counts above are the measure of record.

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
