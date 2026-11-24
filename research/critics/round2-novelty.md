# Round 2, novelty / IR-research critic: the idea itself (C5), its safety, "exact BM25", and "state of the art" (C3)

Kernel: read-only tree `engine/` at 4441791. My scratch copy (a `git archive` of 4441791, not a
worktree, gitignored by `/engine-review-*/`): `engine-review-novelty/`. Tests and experiments
live there. Machine: Apple M4 laptop shared with other critics' jobs (load average 6-9 at start,
2026-11-21 03:06 PST); I prefer instruction counts and say how noisy any timing was.

Written as I go; each entry says what was run and what came out.

## Log

### 1. Prior art for each C5 element (literature checked 2026-11-21, primary sources read)

| C5 element | closest prior work | what differs in the kernel |
|---|---|---|
| bound of a term in a block from its largest tf there and a shortest length (no stored bound) | Macdonald, Ounis, Tonellotto, TOIS 2011 ("Upper-bound approximations for dynamic pruning": sigma = w(tf_max, dl = tf_max), safe for BM25 because tf_part rises in tf and falls in dl); Macdonald, Tonellotto, ICTIR 2017 ("Upper bound approximations for BlockMaxWand": the same per 128-posting block, from the block's tf_max, motivated exactly by stored bounds going stale under adds/deletes/parameter changes); Xapian `BM25Weight::get_maxpart` (evaluates at wdf_max and max(wdf_max, doclen_lower_bound), citing the TOIS paper) | the length coordinate is per 64-row *block* (one class byte per block shared by every term, `seg.rs:1548`), not per term or per database, and it is made tight by ordering rows by length. The kernel does not use dl >= tf (it could: `max(tf, EDGES[c])`) |
| rows ordered by length | Kane, Tompa, LSDS-IR 2014 ("Distribution by document size": partition by size, any order inside; measured on conjunctions only, ranking left as future work); BitFunnel (Goodwin et al., SIGIR 2017: shards by unique-term count); Hiemstra, SIGIR 2025 (score-fitted index: docids ordered by length so length is a function of docid); Lucene/Tantivy index sorting (any field) | used to make the per-block corner bound tight; a cheap static reordering in place of BP. Not new as an ordering; new (as far as I found) as the device that lets one shared byte per block replace per-(term, block) bound storage |
| a bound byte per block for terms in >= 1/4 of blocks; one byte per stretch for other Elias-Fano terms | docID-aligned block-max arrays: Dimopoulos, Nepomnyachiy, Suel (WSDM 2013, SIGIR 2013); BMP (Mallia, Suel, Tonellotto, SIGIR 2024: 8-bit per (term, docID block), dense arrays); per-posting-block maxima: Ding, Suel SIGIR 2011 (BMW), Lucene impacts (two skip levels) | dense/sparse split by occupancy is an engineering choice; bytes bake k1, b and the segment's avgdl (Lucene impacts store (freq, norm) pairs and do not) |
| ranked OR sums bounds per window of 4,096 blocks into u16 | Dimopoulos et al. 2013 (liveness bitset per window sized to cache); Mallia, Siedlaczek, Suel WSDM 2021 (live-block computation, SIMD, Table 6); Lucene `MaxScoreBulkScorer` (4,096-doc windows); SP (superblock-at-a-time accumulation) | none of substance; the window is per 4,096 *blocks* (262,144 rows) |
| seed the window's best 32 blocks while the heap fills | BMP (visit blocks best-first), Anytime ranking (Mackenzie et al. TOIS 2021), threshold seeding in infino and Shao et al. SIGIR 2021 (window navigation with probing) | a bounded best-first seed inside a block-order sweep; not BMP's global best-first order |
| 64 saturating u8 lanes per block, terms heaviest first, drop rows by tf | Dimopoulos 2013 posting bitsets; Siedlaczek, Mallia, Suel WSDM 2022 (critical result classes); Lucene `filterCompetitiveHits` / score-first conjunctions (Grand 2025); MaxScore ordering inside a block | a SIMD row-level presence-times-block-bound filter, plus a division-free tf test; an implementation of known filters, not a new pruning rule |
| ranked AND: rarest term leads, stretch skips, bound bytes as presence filter | Ding, Suel 2011 block-max AND; Lucene BlockMaxConjunction; Tantivy 0.27 block-max intersection; two-level impacts (Lucene 9.12) | none of substance |
| f64 sums, bounds up, thresholds down | Lucene `MathUtil.sumUpperBound`; ParadeDB `1 + (n+1) eps` padding; BMP integer ceil | none |

Reading: C5 is an engineering synthesis of published techniques. The one combination I could not find
published is "length-sorted rows inside a segment + a single per-block length class shared by all
terms + per-block tf_max read from the postings = parameter-free block bounds for every term that
keeps no bytes". It is the 2017 ICTIR approximation made tight by a 2014 ordering. A systems
reviewer would accept it as a design point, not as an algorithmic contribution.

### 2. Safety of the pruning arguments: read line by line, then attacked with a drift test (HELD UP)

Read: `seg.rs:74-86` (tf_part, bound byte = ceil(tf_part / ((k1+1)/255)), length classes),
`seg.rs:62-71` (EDGES: lower class edges, a block's class is its shortest row's), `seg.rs:931-972`
(per-block and per-stretch bytes, `top`), `seg.rs:1229` (inline terms' `top` computed on open, so not
0), `scan.rs:265-267` (bytes scaled by max(1, avgdl_now/avgdl_seg) * (1+1e-6)), `scan.rs:420-501`
(u16 window sums: byte units ceil(byte*mul/256) with mul = ceil(256 idf/top_idf (1+1e-6)); derived
units ceil(scale tf/(tf+norm_class)); need = floor(theta/(1+1e-5)/unit); saturating adds, saturated
= live), `scan.rs:507-584` (u8 lanes in 200ths of theta with (1+2e-5), clamp to [1,255], early exit
only when rest < 200 and no lane reaches 200 - rest), `scan.rs:591-617` (tf filter), `scan.rs:662-774`
(AND: stretch skip, block skip, rows filtered only by presence before exact scoring).

Arguments checked on paper:
- Drift: with r = avgdl_now/avgdl_seg >= 1, tf_part' = tf K/(tf + c0 + c1 dl / r) <= r * tf_part
  because tf + c0 <= r (tf + c0). With r < 1 every tf_part falls, so max(1, r) is safe.
- Class edges: EDGES[c] <= shortest row of the block <= every row; f32 rounding is monotone, so
  norm(edge) <= norm(dl). Bound and score multiply in different orders (`idf*K*tf` vs `idf*tf*K`),
  so a derived bound can sit about 1 ulp (~1.2e-7 relative) under the score; every comparison has a
  margin of at least 1e-6, so this is covered (the crate's own test allows 1e-6 too).
- tf filter: tf/(tf + norm_min) >= share is necessary for a row to reach theta (norm_min <= norm_row,
  `others` = other terms' block bounds >= their real contributions), and a row without the term
  scores <= others < theta/(1+1e-5)^2, so it cannot even tie.
- u8 lanes: a row reaching theta gets >= 200 (1+2e-5) units; clamping a term at 255 > 200 qualifies
  every row holding it, so clamping and saturation never drop a row.
- Ties: every skip is strict (`bound*(1+1e-5) < theta`, `acc >= floor(...)`, `lanes >= 200`), and the
  heap keeps the lower id on equal f32 scores.

Attack: `engine-review-novelty/tests/novelty_bounds.rs` (my file). Three segments built with very
different average lengths (6,000 rows of 1-8 words, avgdl 4.5, whose terms all keep bound bytes; 700
rows of 300-3,000 words, avgdl 1,663; 1,500 rows of 20-80), global avgdl 154, so segment A's bytes are
scaled by r = 34; params (1.2, 0.75), (1.2, 1), (1000, 1), (14, 1), (0, 1), (0.3, 0); row orders
Length/Added mixed per segment; ~12% of rows excluded at random; segments searched in three orders so
the heap carried in differs; ORs of 1-8 and 20-60 terms, ANDs, AND NOT, OR of ANDs with NOT, phrases
from real rows (alone and ANDed with a term); k = 1, 2, 7, 40. Checks: pruned == exhaustive bit for
bit, count == brute force, exhaustive top-k == f64 brute force (set up to 1e-5 near-ties, scores to
1e-5). Command:
`cd engine-review-novelty && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --release --features prof --test novelty_bounds -- --nocapture`
Output: `checked 25920 (query, k, segment order) cases, 25188 with a full heap, 312498 scores
compared ... test result: ok. 1 passed` (15 s). No bound too low found.

Side observation (efficiency, not safety): with r = 34 the pruned OR/tree path scored 2,395,002 blocks
and 67.8M rows against 2,444,748 and 77.5M exhaustive, i.e. drift of this size switches pruning
almost off. The linear factor is uncapped: a byte of 255 becomes 34 (k1+1) idf, although no tf_part
can exceed k1+1. `math.md` 2.4(d) already derived the tight Moebius map (and the trivial cap at k1+1);
neither is in 4441791. Only matters for collections whose segments differ a lot in average length.

### 3. Ablation: how much of the kernel's speed and size is the row order? (C2, C3, C5)

Built the same 1M Wikipedia rows in added (corpus) order with the official binary:
`THREADS=2 indexes/lab/lab-v5 build data/lab/paradedb-wikipedia.txt 1000000 engine-review-novelty/idx/wiki-1m.added.v5.idx added`
-> `1000000 docs 2 threads 78.9s 825.0 MB` (peak RSS 1.44 GB). The length-ordered `indexes/lab/wiki-1m.v5.idx` is 698.4 MB.
Then `indexes/lab/lab-v5 bench <idx> data/lab/paradedb-wikipedia.queries.tsv 3` on both (machine
loaded by a concurrent sort; wall times noisy, instruction counts are the comparison). Thousands of
instructions per query, added order / length order:

| workload | added | length | ratio |
|---|---:|---:|---:|
| or top-10 | 1,420 | 1,014 | 1.40 |
| or count | 967 | 855 | 1.13 |
| and top-10 | 1,159 | 910 | 1.27 |
| phrase top-10 | 2,702 | 2,287 | 1.18 |
| span-or top-10 | 4,942 | 4,185 | 1.18 |
| span-and top-10 | 1,127 | 967 | 1.17 |
| span-phr count | 12,189 | 12,041 | 1.01 |

(cycles for or top-10: 567k vs 336k, 1.69x; mean 0.142 vs 0.085 ms.) Both runs `exact` = true.
Reading: the row order is worth 1.2-1.4x of the ranked work and, on this corpus, the whole of C2's
size win (825 MB in corpus order vs Tantivy's 720 MB; 698 MB sorted). Against C3's Tantivy figure for
top-10 OR (69.8 ms per 302 queries = 231 us mean), the kernel without length order is at 142 us, i.e.
1.6x instead of 2.9x. Length order is not specific to this kernel: Tantivy and Lucene can sort an
index by any fast field. Whether Tantivy gains as much from it is the next entry.

### 4. Tantivy given the same row order: C2's size win disappears

Same first 1M lines, sorted by token count (stable, as the kernel's `Order::Length` does):
`head -n 1000000 data/lab/paradedb-wikipedia.txt | awk '{print NF "\t" $0}' | LC_ALL=C sort -s -n -k1,1 | cut -f2- > engine-review-novelty/idx/wiki-1m.bylen.txt`
(1,887,842,722 bytes, identical to the unsorted prefix). Then the baseline's own builder, unchanged:
`baselines/tantivy-native/target/release/tantivy-lab build engine-review-novelty/idx/wiki-1m.bylen.txt 1000000 engine-review-novelty/idx/tantivy-wiki-1m-bylen`
-> `1000000 docs add 19.5s total 42.2s 645.2 MB 1 segments` (peak RSS 1.9 GB).

| index, 1M Wikipedia, positions | corpus order | length order |
|---|---:|---:|
| kernel (lab-v5) | 825.0 MB (my build, `added`) | 698.4 MB (`indexes/lab/wiki-1m.v5.idx`) |
| Tantivy 0.27 (tantivy-lab) | 720 MB (`indexes/tantivy-native/wiki-1m`: .idx 248.1, .pos 446.8, .term 20.2) | 645.2 MB (.idx 224.7, .pos 395.3, .term 20.1) |

So at equal row order the kernel is 8% *larger* than Tantivy on Wikipedia 1M (698 vs 645 MB), as it
already is on MS MARCO 5M (C2: 719 vs 621). C2 compares a length-sorted kernel with a corpus-order
Tantivy; the 3% "win" is the reordering, which Tantivy gets too (10% smaller).

### 5. Tantivy given the same row order: the SPEED advantage holds (HELD UP)

`tantivy-lab bench <dir> data/lab/paradedb-wikipedia.queries.tsv 3` on the length-sorted Tantivy index
and on `indexes/tantivy-native/wiki-1m` (machine loaded; instruction counts compared). Thousands of
instructions per query (Tantivy sorted / Tantivy corpus order; kernel sorted / kernel corpus order
from entry 3):

| workload | Tantivy sorted | Tantivy corpus | kernel sorted | kernel corpus | Tantivy/kernel, both sorted | both corpus order |
|---|---:|---:|---:|---:|---:|---:|
| or top-10 | 3,275 | 3,783 | 1,014 | 1,420 | 3.23 | 2.66 |
| or count | 3,819 | 3,926 | 855 | 967 | 4.47 | 4.06 |
| and top-10 | 1,182 | 1,304 | 910 | 1,159 | 1.30 | 1.13 |
| phrase top-10 | 2,312 | 2,407 | 2,287 | 2,702 | 1.01 | 0.89 |
| span-or top-10 | 18,229 | 20,994 | 4,185 | 4,942 | 4.36 | 4.25 |
| span-and top-10 | 7,532 | 8,689 | 967 | 1,127 | 7.79 | 7.71 |

Tantivy gains 1.04-1.16x from length order, the kernel 1.17-1.40x, so the ranked-OR advantage over
upstream Tantivy is not an artefact of the row order: it is about the same or larger when both get
it. (Wall-clock p50 for or top-10: Tantivy 0.088 ms sorted, 0.093 corpus order; kernel 0.057.) The
size advantage, by contrast, is entirely the order (entry 4).

Not measured, and the baseline that matters for the stated goal: ParadeDB's own Tantivy fork
(`/Volumes/ExternalData/repos/_ext/tantivy`, bac3b26), which replaced block-max WAND by block-max
MAXSCORE for unions of >= 3 terms (`src/query/boolean_query/block_maxscore.rs`,
`should_use_block_maxscore`: >= 3 terms and >= 1 posting per 256 docs). That is exactly the span-OR
class where C3 shows its largest ranked wins (4.3x). I could not build it offline: it needs git
dependencies (`paradedb/fst`, `paradedb/superkmeans-rs`) that are not in the local cargo cache, and
fetching them is a download I was not cleared to make.

### 6. Pruned == exhaustive on every real query, k = 1..1000, both row orders (HELD UP)

The lab's `exact` column checks only the first 50 queries of each set at k = 10, against the
kernel's own exhaustive path. `engine-review-novelty/examples/novelty_exact.rs` checks all of them:
`engine-review-novelty/target/release/examples/novelty_exact indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.queries.tsv 1,10,100,1000`
and the same on my corpus-order build `engine-review-novelty/idx/wiki-1m.added.v5.idx` (where every
non-dense term's derived bound is loose, a different regime). Result on both: every set
(or/and/phrase 302 queries, span-or/span-and/span-phr 300) equal at every k, `mismatches: 0`
(44 s and 58 s). k = 1000 exercises low thresholds (297 of 302 ORs have 1000 hits).

### 7. The hot SIMD is aarch64-only; x86 builds run scalar fallbacks (C3 portability)

Every vector path is `#[cfg(target_arch = "aarch64")]` (`scan.rs:69-125` lanes, `:165-184`
add_bounds, `:193-206` next_reaching, `seg.rs:308-313` spread); other targets get scalar loops
(`scan.rs:127-151` adds a term to 64 lanes one set bit at a time). The published frontier numbers
are x86 (Ryzen 9800X3D, Sapphire Rapids), PlanetScale's benchmark ran on x86 i7i and Graviton4.
Proxy measured here: the same commit with those cfgs flipped so the fallbacks compile on the M4
(`engine-review-novelty/scalar/`, `sed` of the 9 cfg lines; LLVM may still auto-vectorize them),
`lab bench indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.queries.tsv 3`. Thousands of
instructions / cycles per query, fallbacks vs NEON:

| workload | fallbacks | NEON | cycles ratio |
|---|---|---|---:|
| or top-10 | 1,846 / 540 | 1,014 / 336 | 1.61 |
| or count | 1,143 / 339 | 855 / 172 | 1.97 |
| span-or top-10 | 7,377 / 2,251 | 4,185 / 1,654 | 1.36 |
| span-or count | 3,697 / 1,053 | 2,119 / 495 | 2.13 |
| and top-10 | 926 / 324 | 910 / 302 | 1.07 |

With the fallbacks, top-10 OR is 1.7x Tantivy's cycles (943k corpus order) instead of 2.8x. Tantivy's
own block decoding has SSE/AVX2 kernels on x86 and NEON on aarch64 (`bitpacking` 0.9.3 BitPacker4x
has a NEON module, checked), so it does not lose the same way. C3 says nothing about x86.

### 8. "State of the art"? The kernel against the published frontier, with Tantivy as the common anchor

No same-box frontier numbers exist (ParadeDB, Lucene, IResearch, infino, PISA were not run). The
fairest cross-machine reading I can make: every published Game run includes Tantivy, our baseline is
Tantivy 0.27 called the way the Game calls it, and the lab's or/and/phrase texts are the Game's
union/intersection/phrase texts (`sota-baselines.md` 2.2: 302 of 302). So compare *speedup over
Tantivy* per class. Game figures are per-query minima of 10 runs, averaged (C3 uses best of 3-5, then
totals: the same statistic). Sources: `sota-baselines.md` 2.3 (set B: Ryzen 9800X3D, 5.03M docs,
Tantivy 0.26; set C: GCP c3 Sapphire Rapids, Tantivy 0.27), C3 for the kernel (M4, 1M / 2M docs).

Speedup over Tantivy, mean (p50 in parentheses where known):

| class | kernel 1M | kernel 2M | Lucene 10.4 (B) | Lucene 10.4-BP (B) | IResearch 26.10 (C) | infino 0.11 (C) | Lucene 10.5-BP (C) |
|---|---|---|---|---|---|---|---|
| top-10 OR / union | 2.87 (1.67) | 3.38 | 2.56 (1.83) | 3.27 (2.31) | 4.40 (2.88) | 4.37 (2.55) | 2.94 (1.89) |
| top-10 AND / intersection | 1.15 (0.66) | 1.20 (0.67) | 2.02 (1.12) | 2.69 (1.55) | 1.85 (1.60) | 2.22 (1.68) | 1.31 (1.08) |
| count OR / union | 8.81 | 9.00 | 2.57 | 2.54 | 5.72 | 6.30 | 2.37 |
| count AND / intersection | 2.21 | 2.27 | 1.27 | 2.01 | 2.31 | 2.86 | 1.80 |
| count phrase | 0.91 | 0.91 | 0.64 | 0.84 | 1.42 | 1.23 | 0.78 |
| top-10 phrase (different scoring, entry 9) | 1.30 (0.86) | 1.61 | 1.01 | 1.63 | 1.87 | 2.27 | 1.35 |

Reading, with every caveat that cross-machine ratios deserve (N = 1-2M vs 5M, the kernel's ratio grows
with N: 2.87 -> 3.38 from 1M to 2M; corpus normalisation differs; M4 vs x86):
- ranked OR: between Lucene-BP and IResearch/infino at the mean, below all four at the median.
- ranked AND: behind every frontier engine, and slower than Tantivy itself at the median.
- union counts: ahead of everything published (9x vs <= 6.3x). The one class where "best" is plausible.
- conjunction counts: level with the best. Phrase counts: behind IResearch and infino.
So "significantly better speed" than the state of the art is not supported; "faster than upstream
Tantivy 0.27 on ORs and counts, on an M4" is. In absolute terms the kernel's 115 us mean top-10 OR at
2M docs (34.6 ms / 302) extrapolates (x2.0 to x2.3 for 2.5x the docs, Tantivy's own 1M->2M slope)
to roughly 230-260 us at 5M, against 242 (Lucene-BP, desktop) and ~170-180 (IResearch/infino, cloud
figures divided by the 1.75-1.9 desktop factor of `sota-baselines.md` 2.10): level, not ahead.

### 9. Top-10 phrase: the two engines rank by different functions, and only one of them can skip positions

Kernel: a phrase "narrows which rows match; it does not change how they score" (`query.rs:1-5`); the
ranked AND-with-phrases path scores a row by the bag of words first and reads positions only if the
row would enter the heap (`scan.rs:765-773`). Tantivy 0.27: `PhraseScorer::score` is BM25 of the
*phrase frequency* with the phrase terms' summed idf (`tantivy-0.27.0/src/query/phrase_query/phrase_scorer.rs:622-630`,
`phrase_query.rs:124` `Bm25Weight::for_terms`), and `PhraseWeight` has no `for_each_pruning`, so top-k
uses the default that scores every match (`src/query/weight.rs:155-164`); the phrase frequency needs
every candidate's positions anyway. The baseline README says "the work done is comparable, the
rankings are not identical". The work is not comparable; my instruction counts at 1M (entries 3, 5):

| | kernel top-10 | kernel count | Tantivy top-10 | Tantivy count |
|---|---:|---:|---:|---:|
| phrase, k-instr/query | 2,287 | 3,467 | 2,407 | 2,362 |

The kernel's ranked phrase does 34% less work than its own count because its scoring function lets it
skip position checks; Tantivy's cannot. When both must verify every candidate (count) Tantivy is
faster, as C3 itself reports (75 vs 68 ms at 1M, 139.6 vs 126.9 at 2M; my 2M run: 6,659k vs 4,550k
instructions). C3's top-10 phrase "wins" (53.9 vs 70.2; 80.3 vs 129.6; 268 vs 852 on MS MARCO) are a
property of the ranking function chosen, not of the engine. Lucene 10.5 does prune phrases with
impacts under phrase-frequency scoring (`sota-baselines.md` 2.9), so the fair comparison exists.

### 10. The ranked-OR first phase is linear in the collection (scaling gap for TIN-scale claims)

`ranked` (`scan.rs:437-459`) reads, for every window, every block byte of every dense query term and
decodes every posting of every other query term to form bounds, whatever the threshold: there is no
essential/non-essential split, and the per-stretch bytes that EF terms keep are used only by ANDs.
Measured with the `prof` build (`engine-review-novelty/target-prof/release/examples/lab phases <idx> data/lab/paradedb-wikipedia.queries.tsv`),
ms per query (bounds phase / block scoring), wiki 1M -> 2M:

| set | bounds 1M -> 2M | blocks 1M -> 2M | blocks scored |
|---|---|---|---|
| or | 0.016 -> 0.031 (N^0.95) | 0.063 -> 0.085 (N^0.43) | 562 -> 809 |
| span-or | 0.032 -> 0.063 (N^0.98) | 0.304 -> 0.482 (N^0.66) | 2,378 -> 3,876 |

Instruction counts agree (or top-10 1,014k -> 1,530k = N^0.59 overall; or count 855k -> 1,692k =
N^0.99). The bounds share of ranked-OR time rises from 19% to 26% between 1M and 2M; holding these
exponents, it is about 80% at 150M rows (the TIN benchmark size), ~2.3 ms per short OR, while the
work that a certificate needs grows as N^0.39-0.80 (`math.md` 2.1.4). Results at 1-2M documents
therefore understate the cost at the scale the goal names. (In the same 1M -> 2M range Tantivy's
or top-10 instructions grow N^0.78, so the kernel still extrapolates ahead of *Tantivy*; the point is
what a MaxScore-in-windows engine does at 150M, which nobody here has measured.)

### 11. Segmentation invariance (HELD UP)

`results_do_not_depend_on_segmentation` in `engine-review-novelty/tests/novelty_bounds.rs`: 7,100
rows as one length-ordered segment vs three segments (Length / Added / Length, avgdl 4.5 / ~1,650 /
50, b = 1), 400 random queries (ORs, long ORs, ANDs, NOTs, trees, phrases), k = 1, 10, 50: `1200 top-k
lists identical across segmentations`, counts equal. Scores use global statistics, so per-segment
bound bytes never leak into results.

### 12. "Exact BM25 with exact lengths": what it buys

- Effectiveness: nothing measurable. Kamphuis, de Vries, Boytsov, Lin (ECIR 2020, "Which BM25 do you
  mean?") ran Lucene's default (one-byte lossy lengths) against the same with exact lengths on
  Robust04, Core17, Core18: AP .2531/.2533, .2087/.2094, .2495/.2495; ANOVA and Tukey HSD find no
  significant difference between any of eight variants. Their argument for exact lengths is
  flexibility (swap k1, b or the model at query time), which this kernel gives up: k1 and b are baked
  into the bound bytes and segments with different k1/b are refused (`lib.rs:374-376`).
- Uniqueness: IResearch also stores exact lengths (`sota-baselines.md` 2.8).
- Definition: statistics count excluded/deleted rows until a merge drops them (`lib.rs:390-391`), so
  after `Collection::delete` the scores are not BM25 over the live rows, and a live row's score
  changes when a merge happens. "Exact" means "equal to this kernel's own exhaustive f32 scoring
  under Lucene-style statistics" (which held in every test above), not "equal to a SQL BM25 over the
  table".
- What it is worth: determinism and plan-independence (pruned == exhaustive, segmentation-invariant),
  which a database host needs if an index scan must return what the query defines. That is a real
  property; it is a correctness property, not a ranking-quality or speed one.

### 13. Smaller wording points

- "Best-first": the ranked scan is block order inside 4,096-block windows with a 32-block seed while
  the heap fills (`scan.rs:463-492`), not BMP's global best-first order, and the "resumable
  best-first Cursor" reruns top-k with k doubled (`lib.rs:240-274`; its own doc says reading n hits
  costs 2-4 top-n). A truly resumable cursor (kept candidate bands) was proposed in `pruning.md` 3.1
  and is not implemented.
- `dl >= tf` is not used in the derived bound (`scan.rs:408`): max(tf, EDGES[class]) would tighten
  short-row blocks for free (the Macdonald-Ounis-Tonellotto constraint).

## Summary of findings (most severe first)

1. major: "state of the art" / "significantly better speed" not supported; on the Tantivy-anchored
   scale the kernel is at or below Lucene-BP and IResearch/infino on ranked OR, behind all on ranked
   AND and phrase counts, ahead only on union counts (entry 8).
2. major: the baseline is upstream Tantivy, not ParadeDB's fork (block-max MAXSCORE for >= 3-term
   unions), which is the engine the goal names; the span-OR wins are exactly where they differ (entry 5).
3. major: C2's Wikipedia size win is the row order; at equal order the kernel is 8% larger (entry 4).
4. major: top-10 phrase compares different ranking functions; the kernel's win is the scoring choice
   letting it skip positions; with equal work (count) Tantivy is faster (entry 9).
5. major: all SIMD is aarch64-only; fallbacks cost 1.6x cycles on top-10 OR; the frontier and the
   TIN/ParadeDB benchmark are x86 (entry 7).
6. major: the ranked-OR bound phase is linear in N (exponent ~0.97) and grows from 19% to 26% of
   time between 1M and 2M; results at 1-5M do not speak for 150M (entry 10).
7. minor: C5 is a synthesis of published techniques; prior art must be cited, the novelty is the
   combination (entry 1).
8. minor: "exact BM25" is a determinism property, not an effectiveness one, and counts deleted rows
   (entry 12).
9. minor: drift scaling is linear and uncapped; at r = 34 pruning is nearly off (entry 2).
10. minor: "best-first" / "resumable" wording (entry 13).

Held up: every pruning-safety argument (paper check + 25,920 adversarial drift cases + all real
queries at k = 1..1000 in both row orders + segmentation invariance); the ranked-OR speed advantage
over upstream Tantivy survives giving Tantivy the same row order; Tantivy is not handicapped on
aarch64 (NEON bitpacking).

### 14. Addendum to entry 2: the drift cost, controlled

`drift_cost_controlled` (same test file, `--features prof`): segment A = 20,000 rows of 1-12 words
(avgdl ~6.5), queried alone, and then next to a segment of 2,000 rows x 1,500 words that holds none
of the query terms (so it adds no work of its own; global avgdl ~142, r ~22). 300 ORs of 2-5 terms,
top-10, pruned == exhaustive asserted each time (held). Blocks / rows scored: alone 46,744 / 19,066;
next to the long rows 83,286 / 910,290, i.e. 1.8x the blocks and 48x the rows. The row-level lane
filter collapses because A's bound bytes are multiplied by r ~22 with no cap at k1+1. Efficiency only;
matters for collections whose segments differ in average length (e.g. short rows appended to a corpus
of long ones). Fix: min(byte * unit, k1+1) at the least, or the Moebius map of `math.md` 2.4(d).

### 15. Addendum to entry 8: does the gap close at the Game's 5M documents?

My own runs (entries 3, 5 and the 2M benches above; wall times noisy, best of 3) give the median
ratios C3 does not list: top-10 OR p50 Tantivy/kernel 0.093/0.057 = 1.63 at 1M, 0.153/0.085 = 1.80
at 2M; top-10 AND 0.038/0.059 = 0.64 at 1M, 0.063/0.100 = 0.63 at 2M. Carrying the per-doubling growth
of the ratios to 5.03M (1.32 more doublings): OR mean 3.38 -> ~4.2 (IResearch 26.10 and infino: 4.4),
OR median 1.80 -> ~2.05 (IResearch 2.88, infino 2.55, Lucene 10.4-BP 2.31), AND median stays ~0.6
(every frontier engine >= 1.08). So at equal N the ranked-OR *mean* may reach the best published
engines, the median does not, and conjunctions remain behind. This is still a cross-machine estimate;
only a same-box run settles it.
