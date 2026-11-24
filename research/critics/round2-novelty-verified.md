# Round 2, novelty critic: independent verification

Verifier's notes on `round2-novelty.md` (10 findings). Kernel `engine/` at 4441791 (read-only).
Compiles, if any, in `engine-review-c/` (shared scratch worktree of 4441791; another critic's
instrumentation there is behind the `count` / `scalar` features and does not change query paths
without them) with a separate `CARGO_TARGET_DIR`. Machine: Apple M4, 16 GB, shared; load average
7.4-7.8 at start (2026-11-21 03:32 PST). Instruction counts preferred over wall time.

Written as I go. Verdicts: confirmed / partly / refuted / cannot_check.

## Log

### 0. The reviewer's scratch trees are what they say
- `engine-review-novelty/src` and `Cargo.toml` are identical to `engine/` (4441791); it adds only
  `tests/novelty_bounds.rs` and `examples/novelty_exact.rs`.
- `engine-review-novelty/scalar/src` differs from 4441791 only in the 9 `cfg(target_arch)` lines
  (`scan.rs` 69, 72, 127, 130, 165, 185, 193; `seg.rs` 308, 314), flipped to `any()` / `all()`.
- File sizes the reviewer quotes match the files on disk: `indexes/lab/wiki-1m.v5.idx` 698,376,832;
  `engine-review-novelty/idx/wiki-1m.added.v5.idx` 825,048,920; Tantivy corpus order
  (`indexes/tantivy-native/wiki-1m`) 720,123,432 bytes in data files (.idx 248,101,103, .pos
  446,846,727, .term 20,151,171, .store 4,024,180, .fieldnorm 1,000,105); Tantivy length order
  (`engine-review-novelty/idx/tantivy-wiki-1m-bylen`) 645,167,607 (.idx 224,718,639, .pos 395,311,917,
  .term 20,112,643, .store 4,024,118, .fieldnorm 1,000,104).

### 1. novelty-size-is-row-order: CONFIRMED (one sub-claim softened, one cause added)
- The sorted corpus the reviewer fed Tantivy is what it should be:
  `LC_ALL=C awk '{if (NF<p) bad++; p=NF; s+=NF} END{print NR, bad, s}' engine-review-novelty/idx/wiki-1m.bylen.txt`
  -> `1000000 lines; 0 descents; tokens 319247745`, the kernel index's own token count
  (`lab-v5 stats indexes/lab/wiki-1m.v5.idx`: `tokens 319247745`). The kernel sorts the same way
  (`seg.rs:1739` stable `sort_by_key(dl)`, whitespace analyzer in `examples/lab.rs:29`).
- Both Tantivy indexes are one segment of 1,000,000 docs with the same schema (`meta.json`: positions,
  fieldnorms, tokenizer `ws`, nothing stored or fast). Sizes as in entry 0: 645.2 MB length order,
  720.1 MB corpus order. Kernel: 698.4 MB length order, 825.0 MB corpus order. At equal order the
  kernel is 8.2% larger (length) and 14.6% larger (corpus). C2's 698 vs 720 compares unequal orders.
- Where the 53 MB go (my addition): `lab-v5 stats` gives positions 398.5 MB vs Tantivy .pos 395.3
  (+0.8%), lexicon 26.3 vs .term 20.1, and postings 267.5 MB vs .idx 224.7, of which **49.5 MB are
  bound bytes** (3,164 dense terms). Without them the kernel's rows+tfs (218 MB) are smaller than
  Tantivy's .idx (which includes its skip/block-max data). So the format's rows, tfs and positions are
  level with Tantivy's at equal order; the bound bytes are the difference.
- "Tantivy can also apply length order through index sorting": true for 0.27
  (`tantivy-0.27.0/src/lib.rs:232` exports `IndexSortByField`); the reviewer instead pre-sorted the
  input, which is equivalent for a one-shot build.

### 2. novelty-phrase-different-function: PARTLY (facts confirmed; the attribution is overstated)
Re-ran both benches, 3 reps, back to back (load 7.4-8.4):
`indexes/lab/lab-v5 bench indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.queries.tsv 3` and
`baselines/tantivy-native/target/release/tantivy-lab bench indexes/tantivy-native/wiki-1m data/lab/paradedb-wikipedia.queries.tsv 3`,
same at 2M (`wiki-2m.v5.idx`, `tantivy-native/wiki-full`, max_doc 2,000,000). Instructions reproduce
the reviewer's to within 0.5%. Thousands of instructions / cycles per query:

| | kernel top-10 | kernel count | Tantivy top-10 | Tantivy count |
|---|---:|---:|---:|---:|
| phrase 1M | 2,283 / 774 | 3,459 / 1,091 | 2,408 / 1,010 | 2,358 / 953 |
| phrase 2M | 3,374 / 1,079 | 6,647 / 1,897 | 4,627 / 1,981 | 4,546 / 1,863 |

Code read: `query.rs:1-5` (a phrase filters, scores as its words); `scan.rs:765-773` (score first,
positions only if `top.takes`); Tantivy 0.27 `phrase_scorer.rs:620-630` (`similarity_weight.score(fieldnorm_id, phrase_count)`),
`phrase_query.rs:124` (`Bm25Weight::for_terms`, which sums the terms' idf, `bm25.rs:121-124`), no
`for_each_pruning` in `src/query/phrase_query/`, so `weight.rs:155-164`'s default scores every match.
Baseline README line 22-24 does say "the work done is comparable". So: different ranking functions
(confirmed), unequal work (confirmed: kernel top-10 does 34% (1M) / 49% (2M) less than its own count;
Tantivy's top-10 equals its count), and at equal work (count) Tantivy needs 1.47x (1M) / 1.46x (2M)
fewer instructions (confirmed).
Overstated: "only the kernel's function lets it skip positions" and "the wins come from the scoring
choice, not from the engine". Phrase-frequency scoring also admits a bound without positions
(pf <= min tf of the words), which is how Lucene prunes phrases (the reviewer cites it). Tantivy 0.27
reads every candidate's positions because it implements no phrase pruning at all, which is an engine
property. The gap is both: the kernel's semantics (score known before positions, the TIN convention
per the baseline README) and Tantivy's missing phrase pruning. Also, at 1M the top-10 phrase "win" is
only 5% in instructions (cycles 1.30x); it is 1.37x in instructions at 2M.

### 3. The reviewer's adversarial tests, recompiled here: HELD UP (all reproduce exactly)
Copied `engine-review-novelty/tests/novelty_bounds.rs` to `engine-review-c/tests/verify_novelty.rs`
(plus two control tests of mine, below) and ran
`cd engine-review-c && CARGO_HOME=/Volumes/ExternalData/XDG/cargo CARGO_TARGET_DIR=$PWD/target-vn cargo test --offline --release --features prof --test verify_novelty -- --nocapture --test-threads=1`
(4 passed, 16.9 s). Output, identical to the reviewer's: `checked 25920 (query, k, segment order)
cases, 25188 with a full heap, 312498 scores compared`, `OR/tree path ... pruned [2395002, 67845438],
exhaustive [2444748, 77478924]`; `1200 top-k lists identical across segmentations`;
`drift_cost_controlled`: `alone [46744, 19066], next to long rows [83286, 910290]`. I read the test:
the brute force is an independent f64 BM25 with the kernel's documented statistics (excluded rows
counted), the phrase oracle is a token-window match, ids are scattered so ties cross segments.

### 4. novelty-drift-uncapped: CONFIRMED, and the cost is larger than stated
`scan.rs:265-267`: `unit = (k1+1)/255 * max(1, avgdl/seg_avgdl) * (1+1e-6)`, linear, no cap; it feeds
dense terms' block bounds (`scan.rs:404`, `:557`), the window accumulator unit (`:425`) and the AND
stretch/block bounds (`:677`, `:731`). The reviewer's 48x rows was A alone vs A next to long rows,
which also changes the scoring function (avgdl 6.5 -> 142), so on its own it cannot separate drift
from a flatter score distribution. Control (`verify_drift_control`): the same rows as ONE segment,
same statistics and bit-identical answers (asserted), bound bytes computed under the global avgdl (r = 1):
`pruned: alone [46744, 19066], two segments (r ~ 22) [83286, 910290], one combined segment (r = 1) [46606, 24699]`;
exhaustive is `[83292, 922918]` in every layout. The flatter distribution costs only 1.3x rows
(24,699 vs 19,066); the scaling costs the rest, so the reviewer's attribution is right. The drifted
layout scores 99.99% of the blocks and 98.6% of the rows exhaustive scoring does: pruning is off. Sweep (`verify_drift_sweep`, same control, long rows of 12..1500 words), blocks / rows
scored, two segments vs one:

| r | two segments | one segment | rows ratio |
|---:|---:|---:|---:|
| 1.08 | 49,992 / 24,155 | 47,343 / 19,454 | 1.24 |
| 1.33 | 57,755 / 48,205 | 48,431 / 20,167 | 2.39 |
| 2.31 | 73,217 / 177,967 | 48,731 / 21,291 | 8.4 |
| 5.10 | 79,451 / 446,880 | 47,632 / 21,807 | 20.5 |
| 21.88 | 83,286 / 910,290 | 46,606 / 24,699 | 36.9 |

Results stay exact throughout. "Only matters for segments that differ a lot" is too mild: r = 1.33
already scores 2.4x the rows. It needs a segment whose average length is well below the
collection's (e.g. a batch of short rows appended to long ones); segments drawn from one distribution
have r within a few percent of 1.

### 5. novelty-neon-only: CONFIRMED (facts and direction; magnitude noisy; it is a scope caveat on C3)
- `grep -n target_arch engine/src/*.rs`: exactly the 9 cfg lines; the non-aarch64 `Lanes::add`
  (`scan.rs:136-142`) adds a term one set bit at a time; `add_bounds` and `next_reaching` fall back to
  plain loops; `spread` (`seg.rs:314-322`) to a bit loop. No x86 intrinsics or runtime detection anywhere.
- My own builds, not the reviewer's sed: `engine-review-c` has a `scalar` feature (another critic's)
  that flips the same 9 cfgs. Built `--features scalar` and a plain build of the same tree
  (`CARGO_TARGET_DIR=target-vn-scalar` / `target-vn-neon`, `--example lab`); `otool -tv | grep -c
  'uqadd.16b|tbl.|cmtst.16b'`: 0 vs 21, so the flip took. Alternating runs, 1M, 3 reps each, load 9-10,
  thousands of instructions / cycles per query (NEON run 1, scalar run 1, NEON run 2, scalar run 2):
  or top 1,016/353, 1,851/514, 1,030/391, 1,863/528; or count 855/174, 1,146/308, 856/182, 1,143/303;
  span-or top 4,187/1,475, 7,390/2,159, 4,244/1,595, 7,371/2,016; span-or count 2,115/431, 3,697/1,018,
  2,126/468, 3,698/1,019; and top 912/306, 927/310, 921/387, 926/291. Cycle ratios scalar/NEON: or top
  1.40 (reviewer 1.61), or count 1.72 (1.97), span-or top 1.36 (1.36), span-or count 2.27 (2.13); AND and
  phrases unaffected. Instructions reproduce the reviewer's within 1%.
- Caveats: C3 is explicitly "on this Apple M4 laptop", so this limits how far C3 can be read, it does
  not contradict it; the M4 running the fallbacks is only a proxy for x86 (LLVM auto-vectorization
  differs per target). PlanetScale's own runs include Graviton4 (aarch64), where the NEON paths apply.
  Tantivy's bitpacking 0.9.3 has NEON (`bitpacker4x.rs:81-82`) and SSE3/AVX2 paths, as stated.

### 6. novelty-linear-first-phase: PARTLY (mechanism confirmed exactly; the 150M extrapolation is fragile)
- Code: `scan.rs:437-459` runs, for every 4,096-block window and every scoring term, `add_bounds` over
  all the window's bound bytes (dense terms) or `for_each_bounded` (`seg.rs:595-635`), which decodes
  every posting and tf in the window (other terms), before and regardless of the threshold. Stretch
  bytes (`bound_over`, `stretches`) are used only in `all()` / `lead_block` (ANDs). Confirmed.
- Exact work counters (the `count` feature in `engine-review-c`, tool `examples/sys.rs perq`, built
  `CARGO_TARGET_DIR=target-vn-count --features count --example sys`), means per query over a 4-point
  ladder (250k and 500k indexes in `engine-review-c/idx/`, 1M and 2M in `indexes/lab/`), log-log fit:
  or top-10: bound bytes read 5,563 -> 47,185 (N^1.02), accumulators N^1.00, postings decoded in the
  first phase 500 -> 3,724 (N^0.97), blocks scored 198 -> 809 (N^0.67; 0.52 for 1M->2M), rows scored
  N^0.21, instructions 454k -> 1,563k (N^0.59). span-or top-10: bytes N^1.00, postings N^0.94, blocks
  N^0.86, instructions N^0.73.
- Wall-time phases (`target-vn/release/examples/lab phases`, prof build, best of 5): or bounds
  0.005 / 0.009 / 0.020 / 0.035 ms, blocks 0.030 / 0.051 / 0.074 / 0.094 ms (share of bounds 14%, 15%,
  21%, 27%); span-or bounds 0.010 / 0.020 / 0.039 / 0.078, blocks 0.106 / 0.214 / 0.362 / 0.574
  (share 9-12%).
- The reviewer's "about 80% (~2.3 ms) at 150M" uses a block-scoring exponent of 0.43 from two noisy
  wall-time points. Over four points the block phase grows N^0.55 (wall) or N^0.52-0.67 (blocks
  scored, exact); carried to 150M that puts the first phase at roughly 55-70% of a short OR (about
  2.1 ms of ~3-4 ms), and about 25% of a span-OR. Direction right, figure fragile. The cited
  "count-OR instructions N^0.99" is not evidence for the ranked first phase: counts take another
  path (`matches`) that is linear in every engine (Tantivy's count OR: 3,925k -> 7,857k, N^1.00).
  C3 makes no claim beyond 5M, so "major" overstates it.

### 7. novelty-sota-not-supported: PARTLY (arithmetic right, conclusion broadly right, placement overstated)
- Every ratio in the reviewer's table recomputes from C3 and `sota-baselines.md` 2.3 (e.g. union TOP_10
  set C: Tantivy 1382 / 551 vs IResearch 314 / 191 = 4.40 / 2.88; infino 316 / 216 = 4.37 / 2.55; set B
  Lucene-BP 242 / 134 vs Tantivy 792 / 310 = 3.27 / 2.31; intersection set C Lucene 10.5-BP 371 / 244 vs
  486 / 263 = 1.31 / 1.08). I did not re-derive sets B and C from the raw results.json files.
- The lab's or/and/phrase sets are one list of texts (302 shared by or and and, 300 by phrase; 198
  two-term, 83 three-term, 20 longer, 1 single term), i.e. the Game's union texts plus `the`, as the
  notes say.
- The kernel's medians are noisier than the reviewer allows. A 3-rep run of mine gave a 2M top-10 OR
  median ratio of 0.199 / 0.076 = 2.62 where the reviewer's 3-rep run gave 1.80, and mean ratios of 4.3
  vs 2.7. So I ran or+and only, 10 reps, alternating kernel / Tantivy twice at 1M and 2M
  (`DUMP` per query, `$S/orand.tsv`, load 9-10). Best-of-10 results, kernel vs Tantivy:
  1M or top mean 0.080-0.082 vs 0.227-0.234 ms (2.8-2.9x), p50 0.053-0.054 vs 0.088-0.091 (1.63-1.69x);
  2M or top mean 0.120 vs 0.388-0.397 (3.2-3.3x), p50 0.077 vs 0.153-0.160 (1.99-2.08x);
  1M and top mean 1.13-1.17x, p50 0.64-0.67x; 2M and top mean 1.13-1.18x, p50 0.62-0.65x.
  Instructions (stable): or top 3.73x (1M), 4.25x (2M); and top 1.43x, 1.47x.
- So: ranked OR at 2M sits between Lucene 10.4 / 10.5-BP (1.83-1.89 median, 2.56-2.94 mean) and
  Lucene 10.4-BP / infino / IResearch (2.31-2.88 median, 3.27-4.40 mean). "Clearly below at the median"
  holds at 1M, not at 2M; carrying the 1M->2M growth (1.66 -> 2.03) to 5.03M gives a median of about
  2.5-2.6, not the reviewer's 2.05 (an extrapolation either way). Conjunctions: behind every set-C engine at the median and below Tantivy itself (robust).
  Phrase counts: behind IResearch and infino, level with Lucene (0.64-0.84), so "behind all of them on
  phrase counts" is wrong. Union counts: ahead (8.4-9.2x wall here; 4.6x in instructions).
- Biases the reviewer did not state: set B's Tantivy is 0.26, without the block-max AND that 0.27
  added, which inflates set-B intersection ratios against the kernel's (vs 0.27); the Game's times
  include parsing and a pipe round trip (3-6 us desktop, 16-26 us cloud), which shrinks every Game
  ratio relative to in-process timing and so favours the kernel here. Net: the comparison cannot
  rank the kernel against the frontier within a factor of about 1.3.
- Target: no C1-C7 claim says "state of the art"; C7 disclaims beating TIN. The point stands against
  reading C3 as "significantly faster than the field", and the ParadeDB-specific half is finding 8.

### 8. novelty-baseline-not-paradedb: CONFIRMED
- `/Volumes/ExternalData/repos/_ext/tantivy` is at bac3b26, the exact rev pg_search pins
  (`_ext/paradedb/Cargo.toml:92`). `block_maxscore.rs:11-23` (`should_use_block_maxscore`: >= 3
  scorers, >= 256 postings summed, postings * 256 >= max_doc) and `boolean_weight.rs:1158-1165` (union
  top-k takes it before falling back to `BlockWandUnionScorer`) read as quoted.
- ParadeDB's claim is real and as narrow as quoted: its blog "PlanetScale Released Text Search and We
  Have a Lot to Say (Part I)" (2026-10-01) reports, for one 10-term OR on its 28.7M-row HN set, p50
  down about 6x and p95 about 8x from adding the MaxScore path.
- Offline build: the fork's `Cargo.toml:29,101` (and `sstable/Cargo.toml:17`) pull `paradedb/fst` and
  `paradedb/superkmeans-rs` from git, and `/Volumes/ExternalData/XDG/cargo/git/checkouts/` is empty,
  so it cannot build offline, as stated. Span-OR queries with >= 3 distinct words (most of them;
  they contain common words) and the 103 or-set queries with >= 3 terms qualify for the fork's
  MaxScore path once their postings reach max_doc / 256; how fast it is there is
  unmeasured. A native build of the fork measures the engine, not pg_search (which adds Postgres
  buffer and visibility costs), so both runs are missing for the goal as worded.

### 9. novelty-prior-art: CONFIRMED (for the sources I could read; C5 does not itself claim novelty)
- Macdonald & Tonellotto, ICTIR 2017 (doi 10.1145/3121050.3121094; eprints.gla.ac.uk/145572): the
  abstract says BMW "relies on recording the upper bound ... for each block", which is
  "disadvantageous ... when an index must be updated", and studies approximate block bounds instead.
  I could not fetch the full text, so the exact per-block formula (w at the block's tf_max) is the
  reviewer's reading, consistent with the TOIS 2011 approximation it extends.
- Xapian `bm25weight.cc` `get_maxpart()` (read from the master source): evaluates at wdf_max and
  `max(wdf_max, get_doclength_lower_bound())`, citing Macdonald, Tonellotto, Ounis TOIS 2011. That bound
  is per term over the database, not per block, as the reviewer's table says.
- Hiemstra, SIGIR 2025, "Score-Fitted Indexes and Constant Length Indexes": reorders docids by length
  so length is approximated from the docid. BMP (Mallia, Suel, Tonellotto, SIGIR 2024, arXiv
  2405.01117): per-(term, block) maxima summed per block, blocks visited best-first. ParadeDB's fork pads
  bounds by `1 + n * EPSILON` (`block_maxscore.rs`). Not checked: Kane & Tompa 2014, BitFunnel, Siedlaczek
  et al. 2022.
- The "dl >= tf" point holds and the fix is safe: with E the block's class edge and
  g(t) = tf_part(t, max(t, E)), g rises in t (on t >= E its slope has the sign of k1 (1 - b) >= 0), and
  every row has dl >= max(tf, E), so tf_part(tf, dl) <= g(tf) <= g(tf_max). It only tightens blocks
  where tf_max exceeds the class edge, i.e. very short rows. `scan.rs:408` and `:449-453` use the edge
  alone. C5 is phrased as a design description, not as new; the finding applies if it is presented
  as new.

### 10. novelty-exact-meaning: CONFIRMED (minor; it corrects a framing no claim makes)
- Kamphuis, de Vries, Boytsov, Lin, ECIR 2020 (PMC7148026), Table 2: Lucene default vs accurate AP
  .2531 / .2533 (Robust04), .2087 / .2094 (Core17), .2495 / .2495 (Core18); "Both an ANOVA and Tukey's
  HSD show no significant differences between any variant"; and the benefit they name for exact
  lengths is that ranking functions could "be swapped at query time more easily". All as quoted.
- k1 and b are fixed per index (`lib.rs:44-45`, refused when mixed `lib.rs:374-376`, baked into bound
  bytes `seg.rs:78-81`); excluded rows count toward n, df and avgdl until a merge (`lib.rs:193-194`,
  `:390-391`, "as in Lucene"). C1 claims plan-independence (pruned == exhaustive), not effectiveness,
  and C7 disclaims per-query k1/b, so this is framing advice rather than a refutation of anything.

### 11. novelty-best-first-wording: REFUTED (the facts are right; the wording it attacks is accurate)
- C5 says "seed the best blocks": `scan.rs:463-484` scores each window's best 32 blocks by summed
  bound while the heap fills. That is exactly what C5 says; C5 never claims BMP's global order.
- C6 says "a resumable best-first Cursor": `lib.rs:240-274` yields matches in score order ("Matches best
  first, for as long as the caller asks") and can be read further at any point; its doc states that
  it reruns top-k with k doubled and that n hits cost 2-4 top-n. "Best-first" there is the output order,
  not a traversal order, and "resumable" is true of the API. At most, adding "re-running" would spare
  a reader the inference; nothing in the claim is false.

### 12. Phrase verdict, one more reason the attribution fails
Under phrase-frequency scoring a row's score is idf_sum * tf_part(pf, dl) with pf <= min_i tf_i, and
for most candidates min tf = 1, so the position-free bound idf_sum * tf_part(min tf, dl) equals the
exact score of every matching row with pf = 1. A pf-scoring engine that prunes can therefore skip
positions for nearly the same rows the kernel skips. What Tantivy 0.27 lacks is phrase pruning, not a
scoring function that permits it.

## Summary of verdicts

| finding | verdict | one line |
|---|---|---|
| novelty-sota-not-supported | partly | ratios recompute; no same-box data; but 10-rep runs put 2M ranked-OR median at ~2.0x (between Lucene and Lucene-BP/infino/IResearch), phrase counts level with Lucene, set-B AND ratios are vs Tantivy 0.26; no claim says SOTA |
| novelty-size-is-row-order | confirmed | sorted corpus verified (1M lines, 0 descents, same 319,247,745 tokens); 645.2 vs 698.4 MB; the gap is the 49.5 MB of bound bytes |
| novelty-phrase-different-function | partly | different functions and unequal work confirmed (instructions reproduce to 0.5%); Tantivy faster at count (1.46-1.47x fewer instructions); "wins come from the scoring choice" wrong: Tantivy 0.27 has no phrase pruning, and pf-scoring admits a near-exact position-free bound |
| novelty-baseline-not-paradedb | confirmed | fork at the rev pg_search pins; MaxScore path as quoted; ParadeDB's ~6x p50 claim is real (one 10-term HN query); offline build blocked by 2 git deps |
| novelty-neon-only | confirmed | 9 cfg lines; my own scalar build: 1.40x cycles on top-10 OR (reviewer 1.61), 1.72x count OR, 2.27x span-OR count; a scope caveat, C3 says M4 |
| novelty-linear-first-phase | partly | exact counters: first-phase bytes N^1.00, postings N^0.97, blocks scored N^0.52-0.67; the 80% at 150M rests on a 0.43 exponent from two noisy points (4-point ladder gives ~55-70%); count-OR evidence is a different path |
| novelty-prior-art | confirmed | ICTIR 2017 abstract, Xapian get_maxpart (citing TOIS 2011), Hiemstra SIGIR 2025, BMP read; dl >= tf tightening proven safe |
| novelty-exact-meaning | confirmed | Kamphuis Table 2 and quotes exact; minor framing, no claim says effectiveness |
| novelty-drift-uncapped | confirmed | reproduced exactly; my one-segment control (same scores, r = 1) shows the cause is the scaling and that pruning is ~fully off at r = 22; r = 1.33 already 2.4x rows; worse than "minor" suggests for heterogeneous segments |
| novelty-best-first-wording | refuted | C5's "seed the best blocks" is what the code does; C6's "best-first" is output order and the Cursor is resumable as an API, with its rerun cost documented |

Extras the reviewer missed: (1) the crate docs (`lib.rs:5-11`) say "No score bounds are stored" and
"nothing stored goes stale", while 3,164 terms keep 49.5 MB of bound bytes (1M Wikipedia) baked
under the segment's avgdl, k1 and b, the very staleness `scan.rs:265-267` patches; (2) at equal row
order the format's rows, tfs and positions are level with Tantivy's, and the bound bytes are the whole
size gap (a real cost of C5, worth stating in C2); (3) wall-clock ratios on this machine move by 1.5x
between 3-rep runs (2M top-10 OR median ratio 1.80 vs 2.62; mean 2.7 vs 4.3, Tantivy's IPC 3.3 vs 4.2),
so C3's 3-5-rep wall figures and the reviewer's medians carry that error; instruction ratios (top-10
OR 3.73x at 1M, 4.25x at 2M) are the stable statement.
