# Round 2: verification of the benchmark critic (round2-benchmark.md)

Verifier notes, appended as evidence comes in. Kernel binary indexes/lab/lab-v5 (commit 4441791),
Tantivy baseline baselines/tantivy-native/target/release/tantivy-lab, reviewer's variant
engine-review-b/r2/tantivy-lab2. B = /Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec.
Machine at start (2026-11-21 03:50): load average 4.1 / 7.3 / 8.0, swap 12.8 of 14.3 GB used,
other cargo/rustc jobs running. Wall times below are noisy; paired, alternated runs only.

## Log

### V0. The baseline changed under me (read this first)

`baselines/tantivy-native/src/main.rs` was edited at 03:53:33 and `target/release/tantivy-lab` rebuilt at
03:53:50, while my first paired run (03:53:08-03:54:47) was going (not by me: another session). The edit
is the reviewer's single-term fix: lines 81-89 now build a `TermQuery` when the deduplicated OR/AND has
one word. Only `the` (query 0 of the Wikipedia or and and sets) is affected; MS MARCO has no one-word
OR/AND. In my run, Tantivy processes started 03:53:17, 03:53:27, 03:53:44 used the old binary; those from
03:53:54 on used the new one. Everything else in main.rs is unchanged.

### V1. k = 10 / 100 / 1000 at 1M (finding benchmark-k10-only): CONFIRMED

Script $S/runA.sh (S = my scratchpad): for each K, kernel, Tantivy, Tantivy, kernel; 3 reps; per-query
dumps; `python3 -I engine-review-b/r2/tools/pair.py k.a,k.b t.a,t.b` (min per query over both runs).
Load average 5.3-6.7 during the run. T/K ratio of sums [95% bootstrap CI], geomean, Tantivy wins of 302:

| workload | k=10 | k=100 | k=1000 |
|---|---|---|---|
| or top | 2.80 [2.37, 3.27], geo 1.66, T 86 | 1.80 [1.57, 2.02], geo 1.35, T 83 | 1.35 [1.26, 1.45], geo 1.22, T 66 |
| and top | 1.11 [0.94, 1.35], geo 0.82, T 209 | 0.92 [0.79, 1.07], geo 0.81, T 207 | 0.88 [0.73, 1.05], geo 0.80, T 203 |
| phrase top | 1.25 [1.03, 1.61], geo 0.87, T 201 | 0.90 [0.76, 1.16], geo 0.69, T 247 | 0.78 [0.70, 0.92], geo 0.63, T 267 |
| span-or top | 4.09 | 3.07 | 2.08 |
| span-and top | 5.10 | 4.23 | 3.14 |
| span-phr top | 3.95 [1.85, 7.48] | 2.95 | 1.81 |

All kernel "exact" columns true at every k. These match the reviewer's table to within ~0.2 on every
cell but one (span-and top at k=100: 4.23 vs their 3.87). Caveat for k=100/1000: Tantivy's K=1000 runs and one of its two K=100 runs used the fixed
(TermQuery) binary, which only makes `the` faster for Tantivy; the reviewer's runs used the old one, so
my k=100/1000 AND/phrase numbers are if anything slightly more favourable to Tantivy than theirs.
Worst query for the kernel at k=100/1000 is `the` (or top 1.42 vs 0.31 ms at k=100; and top 5.18 vs
1.03 ms at k=1000). Kernel k=10 means reproduce C3: or top 24.6 ms total (claim 24.3), and 21.5 (21.4),
phrase 54.1 (53.9), span-or 103.4 (101.8); Tantivy (old binary) or 68.9 (69.8), and 24.0 (24.6).

### V2. Noise and distribution (finding benchmark-totals-hide-distribution-and-noise): CONFIRMED, one nuance

From the same run (old Tantivy binary at k=10): and top sum ratio 1.11 [0.94, 1.35] but geomean 0.82 and
Tantivy faster on 209/302 queries; phrase top 1.25 but geomean 0.87, Tantivy wins 201/302; phrase count
0.87 [0.80, 0.94], Tantivy wins 258/302. A/A in this session (same binary, back to back, pair.py run b vs
run a): Tantivy 0.95-1.02 on every workload; kernel 0.97-1.02 on 10 of 12 workloads but phrase count 0.90
[0.86, 0.95] and span-or top 0.76 [0.72, 0.80] (instructions 4182K vs 4170K per query, cycles 1643K vs
1373K: same work, 20% more cycles, i.e. contention). bench-method.md 3.3-3.4 does prescribe R = 10
shuffled passes, validity gates, an A/A within [0.98, 1.02], bootstrap CIs, geomeans, win counts and "do
not claim a time difference below 5%"; examples/lab.rs:150-191 and tantivy-lab do best-of-reps in file
order with none of it. Nuance: most workloads' A/A is within +-3-5%; the large swings hit single
workloads in single runs, so "the machine cannot resolve differences below ~20%" overstates it for
paired, repeated runs, but the claims' AND-top (1.11-1.15x) and count-phrase gaps are inside what I saw.

### V3. Stopword conjunctions (finding benchmark-stopword-conjunctions-missing): CONFIRMED, range slightly narrower at 5M

$S/runB.sh: `lab-v5 bench <idx> engine-review-b/r2/tools/dense-and2.tsv 5` vs `tantivy-lab bench`, order
K T T K, per-query min over both runs (04:00-04:01, load 6.4-7.3). Top-10 ms kernel/Tantivy:
- wiki-2m: `the of and` 8.31/0.91, `in the` 4.16/0.62, `and the` 2.22/0.38, `of the` 0.93/0.38, `what is
  the` 0.18/0.27, `how to` 0.26/0.11, `is a` 1.95/0.19, `it is` 0.43/0.20, `to be or not to be` 1.15/1.11.
  Total 19.6 vs 4.2 ms (4.7x slower; reviewer 5.1x). Instructions 58.7M vs 9.5M per query (reviewer
  59.0M vs 9.6M). Counts: 0.45 vs 51.6 ms total (kernel 115x faster).
- msm-5m: total 20.9 vs 10.85 ms (1.9x slower; reviewer 2.0x); `the of and` 11.5/3.5, but `to be or not
  to be` 1.75/3.72 (kernel faster). Instructions 47.7M vs 23.2M. Counts 153x faster in the kernel.
So the class is real and the claims' AND tables do not show it (the Wikipedia AND set has only `the` and
`to be or not to be` of this kind). Range: per query 0.7x to 10x slower at 2M, 0.5x to 3.3x at 5M; two
of the nine queries favour the kernel. "2-12x" holds for the 2-3-word all-stopword ANDs at 1M/2M; at 5M it
is 1.2-3.3x. bench-method.md 2.1 does record that all-common-word queries dominated the largest
latency gaps in the TIN/ParadeDB exchange, so calling this class decisive is supported by the repo's notes.

### V4. Phrase top-k compares two ranking functions (finding benchmark-phrase-topk-different-ranking): facts confirmed, verdict revised to PARTLY in V4b

Code: kernel query.rs:3-5 ("A phrase narrows which rows match; it does not change how they score");
Tantivy phrase_scorer.rs:622-630 scores `similarity_weight.score(fieldnorm_id, self.phrase_count)`; only
BooleanWeight (boolean_weight.rs:677) and TermWeight (term_weight.rs:118) override `for_each_pruning`,
so PhraseWeight uses weight.rs:155-164 (score every match). Measured (dense.tsv, 1M, K T T K, 3 reps),
phrase top-10 kernel/Tantivy ms: `of the` 0.86/151.1 (176x), `in the` 2.97/140.2, `to the` 0.44/112.7,
`the who` 2.00/34.9, `one of the most` 0.35/17.7, `at the end of the` 0.42/20.6. Same 22 queries as
counts (same semantics on both sides): kernel 869.0 vs Tantivy 769.3 ms (Tantivy 1.13x faster; reviewer
886.8 vs 750.8). The standard set at 1M: phrase top 1.25x, phrase count 0.87x (V1/V2). The baseline README
does disclose that "the rankings are not identical", but its "the work done is comparable" is false for
any phrase with a dense intersection. Wording nit: Tantivy's phrase score is not unprunable in principle
(phrase frequency <= min tf gives a bound); Tantivy 0.27 just does not prune it.
One-term stopwords (TermQuery on both sides, span-phr top): `the` 0.61/0.23, `is` 0.150/0.049, `of`
0.100/0.061, `and` 0.107/0.048, `was` 0.076/0.044, but `in` 0.053/0.052, `to` 0.050/0.059: kernel slower on
5 of 8, level on 2, faster on 1 (the reviewer's "slower on every one" is slightly overstated).

### V5. Span/long AND leads are over Tantivy 0.27's block-max intersection (finding benchmark-and-wins-over-tantivy-regression): CONFIRMED

$S/runC.sh, wiki-1m, order kernel, Tantivy pruned, Tantivy unpruned, unpruned, pruned, kernel, 3 reps;
both Tantivy variants are the reviewer's tantivy-lab2 with SINGLE=1, unpruned adds NOPRUNE=1 (BoostQuery
x1.0; BoostWeight does not override for_each_pruning, weight.rs:155-164, so it is the plain scored
intersection with the same scores). Ratio of sums:
- span-and top (300): pruned 127.5 ms, unpruned 68.3 ms (Tantivy's own pruning costs it 1.87x); kernel
  25.3 ms: lead 5.04x [4.46, 5.71] vs pruned, 2.70x [2.19, 3.28] vs unpruned (reviewer 5.31x / 2.78x).
- long spans (long.tsv, 100 spans of 20-60 words): pruned 229.0 ms, unpruned 14.7 ms (15.6x); kernel
  3.6 ms: 63x vs pruned, 4.05x [3.60, 4.52] vs unpruned (reviewer 50.7x / 3.70x).
- standard AND set: pruned is the better path (21.9 vs 31.3 ms), as the reviewer says.
Code agrees: block_wand_intersection.rs:51-80 seeks every secondary's skip reader per window and ends the
window at the smallest block end over all terms. The feature is new in 0.27.0 (CHANGELOG.md line 79,
under "Tantivy 0.27.0"). Caveat on framing: the pruned path is what any Tantivy user gets from TopDocs, so
measuring it is legitimate; the defect is presenting 5x / 37x-50x as kernel merit without saying a
one-line Tantivy workaround cuts them to 2.7x / 4x.

### V6. One-term queries as a one-clause BooleanQuery (finding benchmark-single-term-boolean-wrapper): CONFIRMED (and since fixed by the author)

Old main.rs:81-89 (as I read it at 03:50, before the edit in V0) wrapped every OR/AND, one word included,
in `BooleanQuery`. BooleanWeight has no `count` override, so Count goes through weight.rs:110-116 and
iterates the postings (docset.rs:215-223); TermWeight::count (term_weight.rs:57-66) reads doc_freq. My
old-binary runs (runA t10a/t10b): `the` or top 2.28-2.33 ms, or count 0.53-0.57 ms; the same word as a
TermQuery in the same processes (phrase set) 0.21-0.23 ms and 0.0018-0.0023 ms. New-binary runs: or top
`the` 0.22-0.35 ms, count 0.001-0.003 ms. Effect on the claim: top-10 AND at 1M with the fixed baseline
(runC, kernel vs tantivy-lab2 SINGLE=1): 22.2 vs 21.9 ms, ratio 0.98 [0.87, 1.12], geomean 0.77, Tantivy
faster on 218/302 queries. The claimed 21.4 vs 24.6 lead is gone. Kernel's own df shortcut is
lib.rs:209-211. Minor severity is right for counts (0.5 ms of 100 ms); for AND top it removes the lead.

### V7. Index size and row order (finding benchmark-size-is-row-order): CONFIRMED, with two small corrections

`lab-v5 stats` and `stat -f %z` over each Tantivy directory (MB = 1e6 bytes):
- totals: kernel 698.4 / 1,346.9 / 718.6 vs Tantivy 720.1 / 1,394.8 / 621.4 (wiki-1m / wiki-2m / msm-5m):
  C2's raw numbers are right to the byte (720,124,222; 1,394,783,840; 621,428,008 incl. meta files).
- non-position sections: kernel lexicon groups+lexicon+postings+lengths+ids = 299.8 / 573.3 / 449.7 vs
  Tantivy .term+.idx+.fieldnorm = 269.3 / 515.5 / 345.4, i.e. +11% / +11% / +30%. Postings alone 267.5
  vs 248.1 (1M) and 400.6 vs 324.9 (5M). The kernel's positions are smaller in insertion order (398.5 vs
  446.8, 773.6 vs 871.2) and that is the whole Wikipedia "win".
- the reviewer's length-sorted Tantivy (engine-review-b/r2/build/t-sorted-1m, meta.json: sort_by_field
  len Asc, max_doc 1,000,000, one segment): 628.3 MB total (.idx 216.5, .pos 386.6, .term 20.1, .store
  4.0, .fieldnorm 1.0, .fast 0.07); t-sorted-5m 592.6 MB (.idx 317.2, .pos 234.7).
Corrections: (a) a length-sorted Tantivy would need an id fast field to map back to the caller's ids,
which the kernel's 4 / 20 MB ids section pays for and t-sorted does not (~2.5 MB at 1M, ~14 MB at 5M
bitpacked); with it the kernel is ~11% larger at 1M and ~18% at 5M rather than 12% and 21-25%. (b)
"subtract Tantivy's empty store" is only fair if one also asks what the kernel's ids buy; both are ~4
bytes per doc. Neither changes the conclusion: with the same row order, Tantivy's encoding is smaller.
Speed with the same row order (runD, wiki-1m, k=10, kernel / sorted Tantivy / unsorted Tantivy,
order K S U U S K, 3 reps, fixed tantivy-lab): sorting makes Tantivy faster: or top 0.84x the time, and
top 0.82x, span-or top 0.85x, span-and top 0.88x, phrase top 0.94x, counts 0.94-1.01x (reviewer 7-12%,
mine 6-18%). Kernel vs sorted Tantivy: or top 2.35x [1.98, 2.73], and top 0.87x [0.78, 0.98] (Tantivy
faster, wins 222/302), phrase top 1.23x, phrase count 0.86x, span-or top 3.68x, span-or count 35x.

### V8. Missing baselines (finding benchmark-missing-baselines): PARTLY

True: only Tantivy was measured; Docker's daemon is down (`docker info`: "failed to connect to the docker
API at unix:///var/run/docker.sock"); PISA's local build failed on x86 intrinsics (sota-baselines.md 2.10);
the set-B numbers quoted (union top-10 792 / 242 / 372, union count 936 / 368 / 303, intersection 486 /
181 / 390, phrase 952 / 584 / 846) are exactly sota-baselines.md 2.3's.
Wrong: "No JDK is installed". `/usr/libexec/java_home -V` does fail, but Homebrew's keg-only openjdk@17
is installed and runs (`/opt/homebrew/opt/openjdk@17/bin/java -version`: OpenJDK 17.0.21.0.3). It cannot
run the Game's Lucene 10.x, which needs JDK 21 (Lucene 10.0.0 release notes: "Lucene 10.0 requires JDK 21
or newer"; GITHUB#12753), so the practical conclusion stands; Lucene 9.x would run on it.
Overstated: the cross-machine estimate. It uses set B (Tantivy 0.26). Set C in the same notes has
Tantivy 0.27, the version measured here, whose new block-max intersection (V5) narrows Tantivy's gap:
TOP_10 intersection Tantivy 486 vs Lucene-bp 371 (1.31x, not set B's 2.69x) and IResearch 262. With
the kernel about level with Tantivy on AND (V6), set C puts it ~1.25x behind Lucene-bp, not "2-3x".
For union top-10 set C gives Tantivy 1382 vs Lucene-bp 470 vs IResearch 314: the kernel's ~2.8x would be
~level with Lucene-bp and ~1.6x behind IResearch (set B said 1.2-1.7x ahead of IResearch). Different
corpus, queries and machines: these divisions are not evidence either way, and the finding's own sign
for IResearch flips with the choice of result set. The demand (run Lucene, or word every ratio "vs
Tantivy 0.27") is right.

### V9. "MS MARCO 5M (500 real queries)" (finding benchmark-msmarco-real-queries-label): CONFIRMED

bench/run.py:57 calls `generate(o, args.queries, args.seed, K, real)` for MS MARCO (`from_texts` only for
ParadeDB's fixed texts). bench/queries.py:45-48 samples real queries for `or` only; :51-56 builds `and`
from 2-3 distinct words of one random document; :57-66 builds `phrase` from 2-3 consecutive tokens of a
random document and resamples when it has more than MAX_PHRASE_MATCHES = 20,000 matches (:12). The lab
file (written by lab/export.py from that queries.jsonl) agrees: and 500 (254 two-word, 246 three-word),
phrase 500 (233 / 267), or 500 with mean 5.71 and max 16 words. The reviewer's own msm-real.tsv run says
the mislabel does not flatter the kernel, which I did not re-run.

### V10. Instructions across engines (finding benchmark-instructions-not-cross-engine): CONFIRMED (minor)

runA, k=10, same passes (k-instr / k-cycles per query): or top kernel 1013/330 (IPC 3.07) vs Tantivy
3781/926 (4.08): instructions 3.73x, cycles 2.81x, time 2.80x. and top 909/291 vs 1303/330: 1.43x, 1.13x,
1.11x. phrase count 3461/1105 vs 2357/892: 0.68x, 0.81x, 0.87x. span-and top 966/344 vs 8682/1727: 8.99x,
5.02x, 5.10x. Instruction counts are stable run to run (kernel or top 1013K both runs, span-or top
4182K vs 4170K; Tantivy identical), so C3's "stable metric" is right for same-engine A/B; as a
cross-engine ratio it overstates the kernel by up to 1.76x (span-and) and understates it on phrase count.
The headline C3 numbers are times, so this is a caution about interpretation, not a wrong number.

### V11. C4 build (finding benchmark-build-1m-not-reproduced): CONFIRMED; severity overstated (major, not critical)

$S/runE.sh, 04:08-04:12, load 5.0-9.0, outputs on the external volume (engine-review-b/v2build, deleted
after), order kernel, Tantivy default, Tantivy 4 threads, kernel; `/usr/bin/time -l`:

| build (1M Wikipedia) | wall s | user s | instructions | peak footprint |
|---|---:|---:|---:|---:|
| kernel THREADS=4, run a | 56.5 | 76.7 | 695.7 G | 1.38 GB |
| Tantivy `index.writer(1 GB)` = 8 threads | 26.7 | 50.8 | 354.8 G | 1.25 GB |
| Tantivy 4 threads (tantivy-lab2 TTHREADS=4) | 34.8 | 45.5 | 345.3 G | 1.24 GB |
| kernel THREADS=4, run b | 58.9 | 74.0 | 697.1 G | 1.30 GB |

The kernel is 2.1x slower than Tantivy's default and 1.6-1.7x slower than Tantivy at equal threads;
it uses 1.5-1.7x the CPU-seconds and 2.0x the instructions (instructions do not depend on load).
Together with the reviewer's two pairs that is four alternated pairs, all with Tantivy ahead on wall,
CPU and instructions; "1M in 43 s (Tantivy 46 s)" is not reproducible for commit 4441791. Tantivy's
writer uses min(available_parallelism = 10, MAX_NUM_THREAD = 8) = 8 threads (index.rs:757,
index_writer.rs:36), undisclosed in the claim. Byte-identity holds: my 4-thread 1M build `cmp`-equals
the shipped wiki-1m.v5.idx and the second 4-thread build; a 300K THREADS=1 build equals THREADS=4 (md5
66303f90ddc01bbb53d6a3d8c4962dd3 both; 26.8 s / 16.8 user s vs 12.6 s / 21.0 user s). Severity: C4
already concedes Tantivy is faster at 2M and 5M, and build speed is not the headline; a false 1M ordering
in a supporting claim is major, not critical.

### V12. Cold page cache (finding benchmark-cold-cache-lead-vanishes): CONFIRMED as measured; severity is a judgement call

To avoid evicting files other sessions are timing, I ran on private copies (engine-review-b/v2build:
cold-k.idx is `cmp`-identical to wiki-1m.v5.idx; cold-t is a `cmp`-checked copy of tantivy-native/wiki-1m).
$S/runF.sh: before every run `evict.py` on both copies (mincore: resident after = 0 every time; dd of the
kernel copy 0.294 s cold vs 0.041 s warm, so eviction is real), then `r2 first` or `SINGLE=1 FIRST=1
tantivy-lab2 bench`, order K T T K per file. Two runs were extreme outliers on the first read of each
fresh copy (kernel or-top pass 1 3,886 ms; Tantivy span: open 927 ms, first query 3,646 ms, pass 1 4,693
ms), which itself shows how noisy cold numbers are here; the other runs:
- or file: first query kernel 24.9 ms vs Tantivy 10.3 / 8.2 ms (open 0.24 vs 5.7 / 1.9 ms; with open
  25.1 vs 10.1-16.0 ms); or-top pass 1 413.9 vs 411.7 / 405.0 ms (a tie; warm pass 2 25.7 vs 69.4 / 70.4).
- span file: span-or top pass 1 785 / 775 vs 971 ms (1.24x; warm 4.2x); span-phr top pass 1 939 / 827
  vs 1,141 ms.
- pages resident after the run (16 KB): or file kernel 5,348-5,353 vs Tantivy 4,824 (+11%); span file
  21,007-21,153 vs 18,914-20,837.
These match the reviewer's table (380-394 vs 372-400 ms; first query 24 vs 9 ms; 5,353 vs 4,824 pages).
Judgement: every C3 number is warm-cache best-of-reps and the claims do not say so, which should be
fixed. But an I/O-bound first pass converging when both engines read similar bytes is expected, and the
public Game also reports warm numbers; "major" fits only if cold start is a stated use case. The first-
query gap (1.6-3x, open included) is the more relevant cold-start fact.

### V13. MS MARCO 5M at k = 10 / 100 / 1000 (rest of benchmark-k10-only): CONFIRMED

$S/runG.sh, one kernel/Tantivy pair per k (order k t, t k, k t), 3 reps, load 3.6-4.3, fixed tantivy-lab
(no one-word OR/AND in this file, so the fix does not matter). T/K ratio of sums, k = 10 / 100 / 1000:
or top 3.42 / 2.40 / 1.92 (reviewer 3.63 / 2.55 / 1.94); and top 0.93 [0.78, 1.08] / 0.89 / 0.80
(1.04 / 0.96 / 0.94); phrase top 3.39 / 2.06 / 1.21 (3.52 / 2.13 / 1.45); span-or top 3.09 / 2.38 / 2.10;
span-and top 6.68 / 5.62 / 4.59; span-phr top 4.01 / 3.05 / 2.10; counts unchanged (or 22.5x, phrase
1.21x). All 36 "exact" columns true. Worst AND queries are the synthetic set's stopword pairs: `of the
to` 24.5 / 44.2 / 59.7 ms vs Tantivy 6.4 / 9.2 / 13.4 ms; `a the` 4.4 / 16.6 / 39.1 vs 1.0 / 3.3 / 6.9
(reviewer: 44.9 vs 9.75 and 60.6 vs 14.1; 16.9 vs 3.3 and 40.4 vs 7.3). C3's own k=10 MS MARCO AND line
("209 vs 192, Tantivy faster in total; median 233 vs 282 us") reproduces: 208.5 vs 193.3, p50 232 vs 284.
The Game's default commands are TOP_10 TOP_100 TOP_1000 TOP_100_COUNT COUNT (sota-baselines.md 2.1), so
reporting k = 10 only is selective by the field's own convention.

### V4b. Correction to V4: I ran the reviewer's own suggested fix, and it refutes the finding's conclusion

V4 above confirmed the facts (different phrase scores; no phrase pruning in Tantivy). The finding's
inference, that the top-10 phrase leads are "produced by the cheaper ranking definition" and that only
count is like-for-like, does not survive the experiment the finding itself proposes. I copied the
reviewer's tantivy-lab2 to engine-review-b/v2-tantivy (package tantivy-lab3, built against the same
target dir in 17 s) and added PHRASEAND=1: a phrase becomes `BooleanQuery[(Must, TermQuery w) for each
distinct word, (Must, ConstScoreQuery(PhraseQuery, 0.0))]`, i.e. exactly the kernel's (and TIN's) phrase
semantics. Tantivy cannot prune that either: a non-term Must clause makes complex_scorer return
SpecializedScorer::Other, which for_each_pruning scores exhaustively (boolean_weight.rs:706-708).
$S/runH.sh, wiki-1m, k=10, order kernel, Tantivy native, Tantivy same-semantics, same, native, kernel,
3 reps (SINGLE=1 on both Tantivy runs). Ratio of sums T/K:

| workload | vs Tantivy native phrase score | vs Tantivy with the kernel's phrase score |
|---|---|---|
| phrase top (302) | 1.29 [1.07, 1.67] | 1.44 [1.19, 1.88] |
| span-phr top (300) | 4.05 [1.89, 7.69] | 4.34 [2.29, 7.60] |
| dense phrases top (22) | 2.95 | 2.56 |
| phrase count (302) | 0.90 [0.81, 0.96] | 0.98 [0.91, 1.04] |

Per query, same semantics on both sides: `of the` 0.80 vs 89.9 ms (112x), `in the` 2.87 vs 91.4, `to the`
0.44 vs 79.4, `the who` 1.93 vs 36.0, `one of the most` 0.35 vs 19.1. So the big phrase top-k ratios come
from the kernel pruning an AND-of-words-scored phrase, which Tantivy cannot do for either scoring; the
same-semantics comparison is like-for-like and the lead stands (1.4x on the standard set, 4.3x on spans).
What remains true: the two engines' phrase rankings differ and the claim should say "kernel phrase
semantics (score = sum of the words' BM25, as TIN)" next to the numbers; the baseline README discloses
this already. Revised verdict for benchmark-phrase-topk-different-ranking: PARTLY (labelling point true;
"up to 176x from semantics alone" and "count is the like-for-like comparison" refuted).

### V14. 2M with the fixed baseline (for the record)

One K T T K pair, wiki-2m / tantivy-native/wiki-full, k=10, 3 reps, fixed tantivy-lab, load 4.0-4.4:
or top 3.28x [2.76, 3.86] (claim 3.38x), or count 8.90x, and top 1.09x [0.95, 1.25] (claim 1.20x),
geomean 0.84, Tantivy faster on 209/302; phrase top 1.66x, phrase count 0.89x; span-or top 4.79x,
span-or count 36.9x, span-and top 4.87x, span-phr top 4.56x, span-phr count 1.06x. All "exact" true.

### Extra points the reviewer missed

1. The claims' Wikipedia AND (and one-word count) figures were measured with the old wrapper. With the
   fixed baseline, top-10 AND is level: 1M 0.98x [0.87, 1.12] (runC) and 1.06x [0.94, 1.20] (runD), 2M
   1.09x [0.95, 1.25]; against length-sorted Tantivy at 1M 0.87x [0.78, 0.98]. "Top-10 AND 21.4 vs 24.6"
   and "35.6 vs 42.7" should not be repeated.
2. The strongest Tantivy configuration available here (length-sorted, TermQuery for one word, and for
   long ANDs the unpruned intersection) cuts the kernel's 1M top-10 OR lead from 2.8x to 2.35x
   [1.98, 2.73] and span-and to ~2.7x; union counts (8-9x at 1M, 23x at 5M) are untouched.
3. The lab's "exact" column is not evidence for counts: examples/lab.rs:176 is `let exact = mode ==
   "count" || ...`, so every count row prints `true` without a check, and top rows check only the
   first 50 queries, pruned against the kernel's own exhaustive scorer. The reviewer lists the column as
   "held up" without saying so; C1's evidence for exact counts has to come from the unit tests.
4. The phrase same-semantics experiment (V4b): the kernel's pruned phrase top-k under TIN semantics is a
   real advantage (1.4x standard set, 4.3x spans, 112x on `of the`), the opposite of the reviewer's
   reading. It should be reported that way, labelled with the semantics.
5. MS MARCO's "Tantivy faster in total" on top-10 AND comes from one synthetic stopword query: `of the
   to` 24.5 vs 6.4 ms at k=10 is 18 ms of a 15 ms total deficit (208.5 vs 193.3 ms).
6. A JDK 17 is installed (Homebrew, keg-only); set C (Tantivy 0.27) rather than set B should be used for
   any cross-machine reading, and it narrows the AND gap to Lucene-bp to ~1.3x (V8).

### Verdicts

| finding | verdict |
|---|---|
| benchmark-build-1m-not-reproduced | confirmed (severity major, not critical) |
| benchmark-phrase-topk-different-ranking | partly (labelling true; "lead comes from the cheaper ranking" refuted by V4b) |
| benchmark-k10-only | confirmed (1M and 5M) |
| benchmark-size-is-row-order | confirmed (with an id field for sorted Tantivy: ~11% at 1M, ~18% at 5M) |
| benchmark-totals-hide-distribution-and-noise | confirmed (A/A mostly +-3-5%, single workloads 10-24%) |
| benchmark-stopword-conjunctions-missing | confirmed (4.7x total at 2M, 1.9x at 5M; 2 of 9 queries favour the kernel) |
| benchmark-and-wins-over-tantivy-regression | confirmed (2.70x and 4.05x vs the unpruned path) |
| benchmark-cold-cache-lead-vanishes | confirmed as measured; "major" is arguable |
| benchmark-missing-baselines | partly ("no JDK" false; estimates rest on set B) |
| benchmark-single-term-boolean-wrapper | confirmed; fixed by the author at 03:53; removes the AND lead |
| benchmark-msmarco-real-queries-label | confirmed |
| benchmark-instructions-not-cross-engine | confirmed (minor) |

Re-running: scripts are copied to engine-review-b/v2-tantivy/scripts (run with the scratchpad dir as
$1; runE/runF expect engine-review-b/v2build, which I deleted: for runF first copy wiki-1m.v5.idx to
v2build/cold-k.idx and tantivy-native/wiki-1m to v2build/cold-t). The same-semantics Tantivy is
engine-review-b/v2-tantivy (binary engine-review-b/r2/tantivy-lab2/target/release/tantivy-lab3, env
PHRASEAND=1 SINGLE=1). Pairing: engine-review-b/r2/tools/pair.py.
