# bench-method: benchmark methodology, extrapolation and profiling

Research notes, 2026-11-20. Question: how do we measure this project so that the numbers survive
hostile review, what can a shared 16 GB Apple M4 tell us about 150M documents on AWS i7i / i8g, and
which claims are legitimate?

Tags on every factual claim: **[V]** verified (I read the primary source, or read / measured it on
this machine), **[L]** likely (secondary source, or an inference that is stated as such),
**[U]** unverified. Sources are paraphrased, not quoted; follow the links for the wording.

Disclosure: no project build and no engine benchmark was run. I ran three sub-second probes to
verify which counters an unprivileged process can read here (a 0.5 s Python loop, six 30 ms loops,
and a 15-line C calibration loop compiled into the session scratchpad), plus read-only `sysctl`,
`vm_stat`, `pmset`, `colima list`, and an offline analysis of the JSONL files already in
`/Volumes/ExternalData/repos/open-search-bench/results/`.

Deliverables are sections 3 (measurement protocol), 4 (claims we can and cannot make) and 5 (the
hostile reviewer's checklist). Ideas for the kernel are section 6.

---

## 1. Summary

1. **Every recent search-benchmark dispute was lost on workload and configuration, not on timing
   error.** TIN's launch numbers were attacked for (a) a default scoring mode that is not BM25
   (dense-term elision changed 47.8% of top-10 lists, 88.2% for disjunctions), (b) a synthetic query
   trace of corpus substrings that contains two-word stopword queries, (c) a competitor run through
   an unqualified query that searched two fields, (d) being closed source. With exact scoring on
   both sides TIN's mixed throughput fell from 114.4 to 35.5 QPS against ParadeDB's 81.9. [V]
2. **Our headline numbers have the same weak points today.** They come from one results file, one
   timed pass, 302 Wikipedia queries of mean length 2.5 terms, a kernel run in-process against
   ParadeDB run through a VM plus TCP plus psycopg, no commit hash in the result rows, and a QPS
   figure whose denominator includes result verification. Back-to-back runs that are very likely the
   same code differ by 1.6x to 2.7x in QPS. [V for each fact, L for "same code"]
3. **This machine can produce three kinds of evidence of very different strength.** Deterministic
   work counters (exact, machine independent), instructions retired (repeatable to 0.008% here,
   readable without root, transferable to Graviton for the same aarch64 binary), and wall time
   (3% to 33% spread even in a 30 ms loop, 2x under contention). Claims must be built on the first
   two and use the third only as a paired ratio. [V, local measurements]
4. **The kernel has per-query costs that are exactly linear in N and invisible at 4.64M docs.**
   `or_blocks` allocates and scans 12 bytes per 64-row block per OR query: 0.83 MiB at 4.64M docs,
   26.8 MiB at 150M, which is above the 2 MiB private L2 of both target CPUs but far below the M4's
   16 MiB L2. The laptop is in a different cache regime from the target for this structure. [V source
   + arithmetic]
5. **Scaling laws are published and usable.** Pruned BM25 top-k time grows as N^0.62..0.98 at fixed
   k and k^0.08..0.32 at fixed N, and the two exponents sum to about one (Gallagher, Mackenzie,
   Moffat 2025); turbopuffer measured N^0.44..0.92 from 1M to 200M docs with the same sum (0.90 to
   1.14). The sum law means work per document depends on k/N only, so top-10 at 150M can be emulated
   at 4.64M with k = 1 as a conservative bound, and the extrapolation distance drops from 32x in N
   to 3.2x in k/N. [V for the exponents, L for the emulation, which is my inference]
6. **Cross-architecture extrapolation is not defensible.** The x86/ARM throughput ratio of one
   engine (TIN, mixed workload) moved from 0.81 in v1.0.2 to 1.56 in v1.0.6. [V]
7. **Legitimate laptop claims are narrow:** exactness, index size, work counters and their fitted
   exponents, instructions per query for aarch64, and paired single-thread ratios against engines
   measured in the same process on the same machine. Anything about 150M documents, 8 vCPUs,
   AVX-512, out-of-RAM behaviour, Postgres-hosted latency or "faster than TIN" is a forecast until
   one cloud run is done.

---

## 2. Findings

### 2.1 The 2026 TIN / ParadeDB dispute: what was published, what was attacked

**Launch post, 2026-09-16** (https://planetscale.com/blog/introducing-tin) [V]:

- Corpus: Stack Exchange questions and answers, 85 GB, 150M documents. The corpus has no query
  log, so the authors sampled substrings of 2 to 15 terms from it and ran each as conjunction,
  disjunction and phrase: 3,762 queries (an erratum of 2026-09-20 corrects an earlier 1,719).
- Environment: AWS i7i.8xlarge; Postgres 18.6 in a container capped at 8 vCPUs and 32 GB;
  `shared_buffers` 24 GB, `maintenance_work_mem` 24 GB, `max_parallel_workers` 8; the load
  generator on the same instance; a fork of ParadeDB's benchmarker that adds a pre-warm step and
  counters for bytes read and WAL written.
- Versions: TIN 1.0.2, ParadeDB 0.25.2, pg_textsearch 1.4.0, GIN in Postgres 18.6.
- Build: TIN 8m10s / 50.7 GB / 32 GB RAM; ParadeDB 19m20s / 52.1 GB / 64 GB; pg_textsearch 26m49s /
  41.5 GB / 128 GB; GIN 2h09m04s / 28.0 GB / 64 GB. The other three could not build inside 32 GB,
  so memory was raised for their builds only.
- Results (QPS / p99 / MB per query): mixed top-10 TIN 199 / 256 ms / 65 vs ParadeDB 7.9 / 6,765 ms /
  582; disjunction TIN 148 / 324 ms / 48 vs ParadeDB 17 / 2,385 ms / 303 vs pg_textsearch 3.5 /
  8,646 ms / 11,639; COUNT mixed TIN 179 / 438 ms / 97 vs ParadeDB 10 / 2,704 ms / 544; Wikipedia
  COUNT disjunction TIN 10,260 QPS vs ParadeDB 291 vs GIN 1.4.
- With a writer aiming at 1,000 updates per second for ten minutes TIN completed 270,279 updates,
  ParadeDB 185,584, pg_textsearch 735. My arithmetic: the offered load was 600,000; the best engine
  achieved 450 per second, 45% of it, and the post does not point that out.

**ParadeDB reply, part I, 2026-10-01** (https://www.paradedb.com/blog/opening-a-closed-tin) [V]:

- ParadeDB calls the benchmark fair apart from two anomalies that favoured TIN.
- Anomaly 1, unqualified queries: the harness used ParadeDB's query-string operator `@@@` without
  a field name, which searches every indexed text field, here both `id` and `body`, while TIN
  searched one column.
- Anomaly 2, dense-term elision: by default TIN leaves terms found in more than 10% of documents
  out of the score (`dense_ratio`). Compared with TIN's own exact mode, 47.8% of queries had at
  least one top-10 result that exact scoring would not return, 6.4% had none of the ten right; by
  style 39.9% (conjunction), 88.2% (disjunction), 13.8% (phrase).
- The trace: substring sampling yields queries made entirely of common words, and those queries
  dominated the list of largest latency gaps.
- Equal-scoring table, 150M docs, 8 clients, five-minute runs: mixed ParadeDB 81.9 QPS (p99 465.6
  ms), ParadeDB with stopwords 161.9, TIN `dense_ratio=2` 35.5 (p99 2,290 ms), TIN default 114.4.
- Their own caveats: TIN had to be run on PlanetScale's cloud because it is closed, and the two
  systems differed by about 1 ms of network latency.
- They do not claim that elided rankings are worse; deciding that needs relevance judgments, which
  the benchmark lacks.

**TIN v1.0.6 rerun** (https://planetscale.com/blog/tin-v106) [V]: same corpus, 1,254 query texts x
3 styles, container now 8 vCPU / 64 GB with CPU pinning, ParadeDB 0.26.0 with its native operators,
both scoring modes shown, both architectures shown. QPS / p99 / MB per query:

| Top-10 workload | Engine | x86-64 i7i | ARM64 i8g | x86/ARM QPS (mine) |
|---|---|---|---|---:|
| conjunction | TIN | 842 / 57 ms / 21 | 594 / 94 ms / 21 | 1.42 |
| | TIN_FULL | 501 / 117 ms / 34 | 336 / 195 ms / 34 | 1.49 |
| | ParadeDB | 169 / 253 ms / 44 | 142 / 278 ms / 43 | 1.19 |
| disjunction | TIN | 236 / 132 ms / 31 | 143 / 243 ms / 31 | 1.65 |
| | TIN_FULL | 85 / 331 ms / 106 | 58 / 548 ms / 106 | 1.47 |
| | ParadeDB | 65 / 532 ms / 128 | 45 / 684 ms / 126 | 1.44 |
| phrase | TIN | 514 / 120 ms / 28 | 381 / 202 ms / 28 | 1.35 |
| | TIN_FULL | 386 / 157 ms / 37 | 284 / 246 ms / 37 | 1.36 |
| | ParadeDB | 166 / 327 ms / 73 | 122 / 415 ms / 72 | 1.36 |
| mixed | TIN | 413 / 119 ms / 27 | 265 / 218 ms / 27 | 1.56 |
| | TIN_FULL | 180 / 275 ms / 59 | 125 / 444 ms / 59 | 1.44 |
| | TIN v1.0.2 | 110 / 643 ms / 64 | 135 / 435 ms / 63 | **0.81** |
| | TIN_FULL v1.0.2 | 36 / 2150 ms / 128 | 44 / 1743 ms / 130 | **0.82** |
| | ParadeDB | 98 / 442 ms / 81 | 79 / 548 ms / 80 | 1.24 |

What follows from this table for us:

- **The same engine's x86/ARM ratio moved from 0.81 to 1.56 between two releases** (mixed
  workload), and differs between engines on the same day (1.19 to 1.65). No constant converts
  NEON-laptop numbers into AVX-512-Xeon numbers. PlanetScale attributes the x86 lead to AVX-512's
  wider registers. [V table; the conclusion is mine]
- PlanetScale asks everyone who benchmarks to disclose the exact instance type or CPU model. [V]
- PlanetScale itself describes the scenario (static table, index built in one shot, fresh VACUUM)
  as close to a best case for any text index. [V]

**ParadeDB reply, part II, 2026-10-13**
(https://www.paradedb.com/blog/opening-a-closed-tin-part-2) [V]:

- Client placement changed a result by 2.5x to 5x. Through k6 over the network TIN's COUNT p50 was
  3.6 ms against ParadeDB's 1.6 ms, and TIN reached about 2,000 QPS on a workload for which its
  launch post showed about 10,000. ParadeDB attributes the gap to network time and switched to a
  server-side PL/pgSQL harness (TIN disjunction COUNT then 5,081 QPS).
- Workload choice flips the ranking: filtered count 777 vs 78 QPS, filtered top-k 820 vs 71, top-k
  sorted by time 378 vs 17, all in ParadeDB's favour. Their stated moral: the chosen workload
  decides the story, and no benchmark designed by a product's own team establishes a fastest engine.

**The query sets, measured from the local copies** in
`/Volumes/ExternalData/repos/_ext/paradedb-benchmarker-cfg/` [V]:

| | stackexchange/k6/queries.json | wikipedia/k6/queries.json |
|---|---|---|
| query texts | 1,254 (x3 styles = 3,762) | 302 (x3) |
| terms per query | min 1, median 8, mean 8.42, max 15 | min 1, median 2, mean 2.5, max 21 |
| length distribution | 75 to 102 texts in each bucket 2..15, 7 one-term | 198 two-term, 83 three-term, 13 four-term, 1 one-term |
| contain a stopword (47-word list) | 88.6% | not computed |
| consist only of stopwords | 13 (1.0%), for example `is it`, `to a`, `how to`, `there is` | 1 (`the`) |
| non-ASCII | 15 (the set also contains Spanish text and HTML attribute fragments) | 0 |

The Stack Exchange run configuration (`stackexchange/k6/search.js`, `docker-compose.yml`,
`paradedb/post.sql`) [V]: `ramping-vus` with `VUS=8` (closed loop), `WARMUP_SECONDS=10`,
`DURATION_SECONDS=60`, `TOP_K=10`, queries taken in sequence (`iterationInTest % queries.length`),
`cpuset 0-7`, 64 GB, `shared_buffers=24GB`, `autovacuum=off`,
`max_parallel_workers_per_gather=2`, index
`bm25 ((body::pdb.unicode_words('pnorms=true'))) WITH (target_segment_count=8, partition_by='ctid')`
followed by `VACUUM (ANALYZE)` and `CHECKPOINT`. ParadeDB's Hacker News cut-down workload uses 40
hand-picked single terms with stopword removal and stemming switched on
(`hn_cutdown/paradedb/post.sql`, `k6/search_terms.json`), i.e. a different analyzer from the Stack
Exchange one. [V]

Consequences I derive from that configuration [L, arithmetic]:

- A time-boxed closed loop gives different engines different query subsets. At the default 60 s, an
  engine doing 7.9 QPS executes 474 of 3,762 queries (12.6%); one doing 199 QPS executes the list
  3.2 times. Published runs were 5 or 10 minutes, where the slowest engine covers 63% to 126% of the
  list. Fixed work (every query R times) removes the problem.
- "8 vCPU" is 4 physical cores on i7i if sibling threads are pinned and 8 cores on i8g, because i7i
  has 2 threads per core and i8g has 1 (AWS instance-type tables). [V for the topology; which CPUs
  were pinned is not stated anywhere, see also `research/notes/tin.md` section 2.10]

**What PlanetScale holds others to** [V]: since 2026-05-05 their acceptable-use policy permits
publishing benchmarks of their service if the method is fair and transparent, everything needed to
replicate is disclosed, and PlanetScale gets the reciprocal right
(https://planetscale.com/blog/transparency-in-benchmarking). Their guide
(https://planetscale.com/blog/on-benchmarking) explains coordinated omission, asks for error bars or
full time series, tells the reader to check that the load generator is not the bottleneck, lists a
percentage difference without variance and measuring before steady state among common mistakes, and
calls it misleading to run your product on a newer CPU generation than the competitor's. A reply to
us would cite these rules.

Community reaction, collected in `research/notes/tin.md` section 2.11 [V there]: closed source,
nobody can rerun it, default scoring is not BM25, unrealistic trace, the MB-per-query metric counts
logical buffer accesses including cache hits (`idx_blks_read + idx_blks_hit`), and suspicion that
the new Postgres search engines were written by AI coding tools. The last one is aimed at projects
exactly like ours.

### 2.2 Other disputes and the canonical pitfall lists

**Elasticsearch vs OpenSearch** [V]:

- Elastic, 2023-08-08 (https://www.elastic.co/blog/elasticsearch-opensearch-performance-gap):
  claims Elasticsearch 8.7 is 40% to 140% faster than OpenSearch 2.7. 35 query types, 387,000
  requests; each type run 100 times after 100 warm-ups, the whole repeated 50 times; p90 compared
  with a t-test; repository published.
- Independent reproduction by Anton Hagerstrand, 2024-01-15
  (https://blunders.io/posts/es-benchmark-3-latency): some benchmark queries matched no documents or
  could not be reproduced; most aggregation requests were probably answered from the shard request
  cache (the setting that disables it sat in a file the published procedure never used); for the
  fast queries network latency probably outweighed execution time. His conclusion is that the
  benchmark supports no conclusion about relative performance. Statistical rigour (50 repetitions,
  a t-test) did not rescue a benchmark whose workload was broken.
- Trail of Bits for AWS, 2025-03-06
  (https://blog.trailofbits.com/2025/03/06/benchmarking-opensearch-and-elasticsearch/): OpenSearch
  2.17.1 is 1.6x faster than Elasticsearch 8.15.4 on Big5 by geometric mean, yet in the same table
  it is 2.42x slower on text queries and 16.55x faster on date histograms. Method: fresh instances
  daily for 15 days, five runs each with the first discarded, median of p90 service times, p-value
  0.05 and statistical power 90%. Outliers were kept: max/median up to 1,412x for one OpenSearch
  task and 43x for one Elasticsearch task; 11 and 19 of 98 tasks had a run more than twice the
  median. Lessons: an aggregate hides category reversals, and day-to-day outliers only show up
  across many independent sessions.

**Raasveldt, Holanda, Gubner, Muehleisen, DBTest 2018**
(https://hannes.muehleisen.org/publications/DBTEST2018-performance-testing.pdf) [V]. Pitfalls:
non-reproducibility; failure to optimise the competitor (compilation flags, configuration); apples
vs oranges, whose main form is a small standalone program compared with a full DBMS, with the
warning that an algorithm usually slows down once it is integrated; overly specific tuning; cold vs
hot runs; cold vs warm runs (restarting a server does not empty the OS cache); ignoring
preprocessing time; incorrect code that is fast because a bug makes it touch less data. They report
medians with non-parametric 95% intervals. Their checklist: benchmark covers the evaluation space;
hardware, parameters, versions, source, data, schema and queries available; compilation flags and
system parameters; similar functionality and equivalent workload; different data and various
workloads; cold and hot separated; equal preprocessing; results verified on several data sets
including corner cases; several runs, standard deviation checked, robust metrics. They cite a
study in which one SQLite setting changed throughput 28-fold.

**Heiser, Systems Benchmarking Crimes** (https://gernot-heiser.org/benchmarking-crimes.html) [V]:
A selective benchmarking (A1 not evaluating degradation, with the requirement to show both that the
target case improves and that nothing else gets significantly worse; A2 subsetting; A3 selective
data set); B improper handling of results (B1 microbenchmarks standing in for overall performance,
B2 throughput without CPU load, B3 downplaying overheads and choosing the wrong reference point,
B4 no significance, B5 arithmetic mean of normalised scores); C wrong benchmarks (C1 simplified
simulated system, C2 inappropriate benchmarks, C3 same data for calibration and validation);
D improper comparison (D1 no proper baseline, D2 only against yourself, D3 unfair benchmarking of
competitors, D4 not comparing against the state of the art); E missing information (E1 platform,
E2 sub-benchmark results, E3 relative numbers only). Best practice from the same page: verify the
data of every run, repeat a point immediately and again later, reverse the order of measurements,
avoid using only powers of two, remove loop overhead with a no-op variant.

**Hoefler and Belli, SC 2015, twelve rules**
(https://htor.ethz.ch/publications/img/hoefler-scientific-benchmarking.pdf) [V]: no ratios without
the absolute base (1); justify subsets (2); arithmetic mean for costs, harmonic for rates (3);
avoid summarising ratios, geometric mean only as a last resort (4); confidence intervals for
nondeterministic data (5); do not assume normality (6); compare with non-overlapping intervals or
ANOVA (7); consider percentiles instead of central tendency (8); document all factors (9); state
measurement and summarisation technique (10); show upper performance bounds (11); plot enough to
interpret (12). Of 39 surveyed papers reporting speedups, 15 gave no absolute base.

**Kalibera and Jones, ISMM 2013** (https://kar.kent.ac.uk/33611/) [V]: of 122 papers surveyed, 90
evaluated execution time and 71 reported no measure of variation; repeat at the level where
variation arises (build, execution, iteration) and report an effect-size confidence interval for
the ratio.

**Mytkowicz et al., ASPLOS 2009** [V]: changing the size of an unused environment variable changed
a small program's run time often by about a third and once by almost 300%; none of 133 surveyed
papers handled such measurement bias; the remedies are randomising the setup and causal analysis.

**Chen and Revels, 2016** (https://arxiv.org/abs/1608.04295) [V]: timing samples are not i.i.d.
and are often bimodal; environmental disturbances can only add time, so the minimum estimates the
undisturbed run time; repeating a benchmark more often does not by itself remove the bias.

### 2.3 How the reference benchmarks in this field measure

| Benchmark | Corpus and queries | Procedure | Reports | Known gaps |
|---|---|---|---|---|
| search-benchmark-game [V] README + Makefile | English Wikipedia, stemming off; AOL-derived queries with at least 2 terms and at least 1 phrase hit, run as intersection, union, phrase; modes COUNT, TOP_10, TOP_100, TOP_1000, TOP_100_COUNT | single thread; `WARMUP_TIME ?= 60`, `NUM_ITER ?= 10`; the best of the runs is kept; Lucene query cache disabled | per-query time, avg, p50, p95, p99 | Adrien Grand's analysis (https://jpountz.github.io/2025/05/12/analysis-of-Search-Benchmark-the-Game.html): read-only data, no deletions, single field, everything in the page cache, about 6M docs so scaling to 10x or 100x is untested, no index size or indexing time (so an engine can buy search speed with either and still look better), results published from a c7i with AVX-512, COUNT of little practical use |
| PISA `queries` [V] `/Volumes/ExternalData/repos/_ext/pisa/tools/queries.cpp` | any | default `runs = 3`, run 0 untimed; per query aggregate none / min / mean / median / max across runs, then mean, q50, q90, q95, q99 across queries; microseconds | JSON per aggregation | single thread, in memory |
| luceneutil [V] README, ApacheCon 2022 slides | `wikimediumall`, more than 33M docs, which the README says is needed before drawing conclusions | default 20 JVM iterations x 20 repetitions; baseline vs candidate in the same run | QPS with stddev, percent-difference range and p-value per task | McCandless's own limitations slide: no capacity (red-line QPS) test, no open-loop test so tail latencies suffer from coordinated omission, hardware upgrades produce misleading jumps, segment structure adds noise |
| ClickBench [V] README | 99,997,497-row table, 43 queries | each query three times; cold run and hot runs reported separately; a restart is required for a true cold run; result caches disabled | all three times | admits that few repetitions leave variability; tuned results listed separately; partial results must still be published |
| BMP paper (SIGIR 2024) [V] | MS MARCO passage, dev queries | in memory, single thread, dual 2.8 GHz Xeon, 512 GiB, BP-reordered index | mean response time, index size | block-max index space is a headline cost |
| Dyno (Li, Mackenzie, SIGIR 2023) [V] | MS MARCO, TREC DL 2019 | two runs per configuration: timing with no instrumentation (mean of three), then an instrumented run counting documents, postings and block decodes | latency plus counters | shows postings scored is a poor latency proxy: for one query MaxScore scored 81,000 postings, more than twice WAND's, and was over four times faster because WAND decoded 4x and 7x more blocks |
| TREC 2006 Terabyte efficiency task [V] | GOV2, 426 GB, 25M docs; 100,000 queries from a search-engine log in 4 streams | each query required at least 20 Boolean-OR matches in GOV2 | latency and throughput, raw, CPU-normalised and cost-normalised | the 2005 set of 50,000 queries matched GOV2 poorly and was therefore processed much faster than the ad hoc topics; the organisers found neither normalisation satisfying and asked groups to run a reference open-source engine to normalise hardware |
| ParadeDB benchmarker [V] README, blogs | any; ships Stack Exchange, Wikipedia, HN, Stack Overflow | k6 `constant-vus` / `ramping-vus` (closed) or `constant-arrival-rate` (open); phases run sequentially | QPS, p50, p90, p95, p99, time series, container CPU and memory | their own demonstration: one query shape gave a 10% gap, a 29x throughput gap and a 47x p99 gap depending on term mix and loop model (https://www.paradedb.com/blog/benchmarker-iteration) |

Two conventions to copy: (1) PISA and search-benchmark-game take a per-query statistic across runs
first and percentiles across queries second; (2) Dyno and luceneutil keep the timing build free of
instrumentation and pair the two candidates inside one session.

### 2.4 Corpora and query logs, and what each stresses

| Resource | Size [V unless marked] | Queries | Stresses | Trap |
|---|---|---|---|---|
| MS MARCO passage v1 | 8,841,823 passages (2.9 GB), about 56 words each [L] | 1,010,916 real Bing questions; dev small 6,980; about 6 words [L] | short documents, natural-language questions with stop words, enough queries for p99 | passages are short, so singles dominate our index (2.2 GB vs Tantivy 0.6 GB in the brief) |
| MS MARCO passage v2 | **138,364,198 passages**, 20.3 GB tar | train 277,144; dev1 3,903; dev2 4,281; TREC DL 2021 / 2022 / 2023: 477 / 500 / 700 | the only public corpus at TIN's scale that comes with a real query log | 119,582,876 after de-duplication, so near-duplicates exist |
| ORCAS | 18,823,602 clicks, 10,405,342 distinct queries, 1.4M documents | real Bing queries; three quarters have at most 3 non-stopword tokens (Chen et al., ECIR 2022) [L] | short navigational queries, repeat-query skew | documents are MS MARCO documents, not passages |
| AOL 2006 | 36,389,567 query instances, 10,154,742 unique, 657,426 users, 3 months | itself | real head/tail query frequency, caching studies | privacy history; queries do not match an arbitrary corpus |
| TREC Terabyte efficiency | GOV2 25M docs | 50,000 (2005), 100,000 (2006) | the academic standard for pruning papers | licensed corpus |
| Wikipedia (search-benchmark-game export) | ours 4,640,493 docs, 287 tokens per doc, 3.96M terms (brief) | 302 AOL-derived texts in the ParadeDB copy, mean 2.5 terms | long documents, 2 to 3 term queries, friendly to pruning | too few queries for tail percentiles; one stopword query |
| Stack Exchange 150M (PlanetScale / ParadeDB) | 84.5 GB, 150M posts, about 563 bytes per post [L via tin.md] | 1,254 corpus substrings, mean 8.42 terms | stopword-heavy long queries, dense postings, HTML and code noise | not a query log; rewards skipping common terms |
| Hacker News 28.7M (ParadeDB) | 28.7M items | combinations of words from a hand-made list (40 terms in the 1M cut-down config) | short text plus metadata columns for filters and sorts | ParadeDB's own footnote concedes that a hand-made word list is also not a real query log |

Rule drawn from TREC 2005 and from the TIN dispute: a query set must be characterised before it is
used (length histogram, document-frequency band of each term, share of all-stopword queries, share
of zero-hit queries, match counts), and results must be reported per stratum, because both
queries that barely match and queries made of stop words swing results by multiples.

### 2.5 This machine: what it is, how noisy it is, what can be read without root

All [V], read on 2026-11-20.

**Hardware and state.** Mac mini (Mac16,10), Apple M4, 4 performance + 6 efficiency cores, 16 GB,
macOS 26.6.2, AC power, low power mode off, SIP enabled. P cores: L1d 128 KiB, L1i 192 KiB, L2
16 MiB shared by 4. E cores: L1d 64 KiB, L1i 128 KiB, L2 4 MiB shared by 6. No L3.
`hw.pagesize` 16384, `hw.cachelinesize` 128. `hw.optional.arm.FEAT_SME` and `FEAT_SME2` are 1 (so
"NEON only" in the brief is not strictly true: there is no SVE, but SME2 streaming mode exists).
Load average 5.3 to 6.6 with other processes at 124% and 109% CPU, swap 7.5 GB of 9.2 GB in use,
1.9M pages in the compressor. The data volume is an external PCIe SSD (APFS). Apple quotes 120 GB/s
memory bandwidth for the M4 [L, Wikipedia citing Apple].

**Targets** [V unless marked]: i7i.8xlarge is 32 vCPU = 16 Emerald Rapids cores x 2 threads, 256
GiB, all-core turbo 3.2 GHz, AVX-512; i8g.8xlarge is 32 vCPU = 32 Graviton4 (Neoverse V2) cores,
no SMT, 2.8 GHz, 64 KiB L1d, 2 MiB L2 per core, 36 MiB shared L3, 64-byte lines, 12 x DDR5-5600 per
socket, SVE2 at 128 bits. Emerald Rapids cores have 48 KiB L1d and 2 MiB L2 per core [L, not read
from an Intel source]. Linux on both uses 4 KiB base pages by default [L].

| | M4 P core | M4 E core | Graviton4 | Emerald Rapids |
|---|---|---|---|---|
| L1d | 128 KiB | 64 KiB | 64 KiB | 48 KiB [L] |
| private L2 | none (16 MiB shared by 4) | none (4 MiB shared by 6) | 2 MiB | 2 MiB [L] |
| L3 | none | none | 36 MiB shared | large, shared [L] |
| page size | 16 KiB | 16 KiB | 4 KiB [L] | 4 KiB |
| SIMD | NEON, SME2 | NEON | NEON, SVE2-128 | AVX-512 |
| measured clock here | 3.9 to 4.2 GHz | 2.2 to 2.5 GHz | 2.8 GHz nominal | 3.2 GHz all-core |

The E cores, not the P cores, are the closest thing on this machine to the targets' cache sizes.

**Counters an unprivileged process can read.** `proc_pid_rusage(pid, RUSAGE_INFO_V6)` returns
instructions, cycles, the P-core share of both, page-ins, disk bytes read, physical footprint and
energy; `/usr/bin/time -l` prints the first two and the peak footprint. No root, no entitlement.
Probe results:

| Probe | wall | instructions | cycles | P share |
|---|---|---|---|---|
| 2M-iteration Python loop, default QoS, 6 repeats | 28.7 to 29.5 ms (3.0% spread) | 933.945M to 934.017M (**0.008%** spread) | 115.4M to 117.7M (2.0%) | 1.000 |
| same under `taskpolicy -c utility` | 28.8 to 38.3 ms (33%) | 0.015% spread | 1.6% | 0.999 to 1.000 |
| same under `taskpolicy -b` | 102 to 123 ms (20%) | 934.8M to 936.1M (0.14%) | 248.0M to 250.0M (0.8%) | **0.000** |
| 0.5 s Python loop while other processes were busy | 509 ms | 6.68G | 1.00G | **0.707** |
| C loop, exactly 4 instructions x 500M iterations | 0.25 s (0.53 s first run) | 2.0112G to 2.0128G (expected 2.000G plus about 11M of process start) | 1.005G | n/a |
| same C loop under `taskpolicy -b` | 0.46 s | 2.019G | 1.022G | n/a |

Conclusions: instruction counts are exact to 4 significant digits and equal across core types to
within 0.25%; `taskpolicy -b` reliably confines a process to E cores, where the same work took
1.85x (integer loop) to about 3.6x (CPython loop) longer; under load a default-QoS process silently
loses 29% of its cycles to E cores, which the P share exposes; wall time alone would have reported
a 33% outlier with no explanation.

The load-bearing part of the probe (field order of `rusage_info_v6` after the 16-byte uuid; times
are Mach ticks, multiply by 125/3 for nanoseconds on Apple Silicon):

```python
import ctypes, os
_libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
_F = {"user": 0, "sys": 1, "pageins": 4, "phys_footprint": 7, "diskio_bytesread": 16,
      "max_phys_footprint": 28, "instructions": 29, "cycles": 30, "runnable": 34,
      "p_instructions": 38, "p_cycles": 39, "energy_nj": 40}
def rusage():
    buf = (ctypes.c_uint64 * 64)()
    assert _libc.proc_pid_rusage(os.getpid(), 6, ctypes.byref(buf)) == 0
    return {k: buf[2 + i] for k, i in _F.items()}
```

**Profilers** (present: `xctrace` with Xcode, `sample`, `dtrace`, `powermetrics`, `taskpolicy`,
`hyperfine`, `docker`, `colima`, `limactl`; absent: `samply`, `valgrind`):

| Tool | Root? | Gives | Limits |
|---|---|---|---|
| `proc_pid_rusage`, `/usr/bin/time -l` | no [V] | instructions, cycles, P/E split, page-ins, footprint, energy | whole process, no cache or branch events |
| samply | no for a binary you built or a locally signed one; `samply setup` once to attach by pid [V README] | 1 kHz stacks, on- and off-CPU, Firefox Profiler | cannot profile SIP-protected system binaries such as the system Python; use the uv or Homebrew Python |
| `sample <pid>` | no for own processes [L] | text call trees | coarse |
| `xctrace record --template "CPU Counters"` | no, needs full Xcode [L, two independent write-ups] | top-down bottleneck split, sampled PMC values | exported counters are unlabelled; absolute counts from the CLI disagree by 2x to 4x; about 16% overhead (https://tahrioui.de/blog/no-ebpf-for-macos) |
| kperf / kpc raw PMU events, `/usr/share/kpep` catalogue (56 plists here) | yes [L; XNU's kpc code and two tool authors] | cache-miss, TLB and branch events | root or the kperf entitlement |
| dtrace, powermetrics | yes [L] | | SIP also restricts dtrace |
| `perf` in a Linux VM (Docker Desktop, Colima, Lima) | n/a | software events only: task-clock, page-faults, major-faults, context switches | hardware events are reported as not supported: Apple's PMU is proprietary and is not passed to guests (Asahi wiki) [V]; the Swift server guide documents the same for Docker on Mac [V] |
| cachegrind / callgrind in a native `linux/arm64` container | no | instruction counts and simulated I1 / D1 / LL misses for any cache geometry you configure, deterministic | 20x to 100x slower; Docker needs `--security-opt seccomp=unconfined` for `setarch -R` [L martinhicks.dev]; one tool vendor reports an arm64 instruction-count bug in upstream Valgrind [L hotpath.rs], so calibrate with the 4-instruction loop first; no prefetcher or TLB model |
| Valgrind on macOS arm64 | | | upstream supports macOS only up to 13 and only on amd64 [V valgrind.org]; a fork runs on macOS 26 arm64 but its author measures it about 3x slower than on macOS 14 [V its issue tracker] |

On EC2, full PMU access needs a whole socket (24xlarge, 48xlarge or metal in the 7i and 8g
generations); smaller sizes have basic support, and Graviton4 exposes only 2 of 6 general-purpose
counters on small sizes [V AWS Graviton performance runbook, aperf docs].

**Scheduling facts that shape the protocol** [V Howard Oakley's measurements, plus the probes
above]: QoS decides the core type; background QoS runs only on E cores; higher QoS prefers P cores
but spills to E cores when P cores are busy; `taskpolicy -b` can demote but nothing can promote or
pin; there is no affinity API; VM vCPU threads get high QoS. Consequences: (1) with more than 4
client threads some run on E cores, so "8 clients" on this machine is not 8 of anything; (2) the
only defence against spill is to measure it and discard the pass.

**Cold cache.** `purge(8)` exists to approximate a cold disk cache, but it empties the cache for
every process on a machine shared with other agents and needs root in practice [L]. Cold-cache
numbers therefore belong in a Linux VM or on the cloud node, where `drop_caches` and cgroup memory
limits exist.

### 2.6 Statistical practice that applies here

- **Order statistics for tail percentiles** (binomial, normal approximation, my arithmetic). The
  95% interval for the p-quantile of n samples covers ranks `n p +- 1.96 sqrt(n p (1 - p))`. The
  upper rank falls inside the sample only if `n >= 3.84 p / (1 - p)`: 73 for p95, **381 for p99**,
  3,836 for p99.9. With 302 queries p99 has no finite upper confidence bound; with 500 it is
  between the 10th-worst and the worst query; with MS MARCO's 6,980 dev queries it is ranks 6,894
  to 6,927. The sample maximum is a one-sided 95% upper bound for p99 only from n = 299.
- **Per-query estimator.** Disturbances are additive and positive (Chen and Revels), instruction
  counts confirm the work is constant, so the per-query minimum over R passes estimates undisturbed
  service time; the per-query median is the robust alternative; raw samples are kept for the
  distribution. PISA exposes exactly these choices.
- **Comparison.** Pair by query: `r_q = t_q(A) / t_q(B)`. Report the ratio of sums (the throughput
  ratio on that query mix), the geometric mean of `r_q`, the count of queries where each side wins,
  and a 95% bootstrap interval from 10,000 resamples of queries (Hoefler and Belli rules 4, 5, 7;
  Kalibera and Jones's effect-size interval). Never a bare percentage (PlanetScale's own rule).
- **A/A test.** The same engine against itself in the same session must give a ratio interval that
  contains 1 and is narrower than +-2%; otherwise the session measures the machine, not the code.
- **Order effects.** Alternate engines (ABBA) and shuffle query order per pass with a fixed seed
  (Mytkowicz: setup randomisation; Heiser: reverse the order of measurements).
- **Open vs closed loops** (Schroeder, Wierman, Harchol-Balter, NSDI 2006) [V]: at equal load a
  closed system shows much lower response times than an open one, by orders of magnitude at high
  load, and a closed system approaches open behaviour only slowly as clients are added. Coordinated
  omission (Tene, wrk2 README) [V]: a generator that waits for each response stops sampling exactly
  while the server is slow; the fix is to time each request from the instant it was scheduled to be
  sent. Illustration [L, loadtester.org]: a 1 ms server that freezes for 3 s once a minute shows a
  p99 of 1 ms in a closed loop and about 2,400 ms against the schedule. For an in-process kernel a
  closed loop measures service time, which is a legitimate quantity if it is called that; response
  time under load needs an open loop at stated fractions of saturation, and that matters as soon as
  merges, deletes or a host database can stall queries.
- **Aggregates.** Arithmetic mean of times and harmonic mean of rates for one query mix; geometric
  mean only across heterogeneous workloads, always with the per-workload table (Heiser B5, E2;
  Trail of Bits shows why).

### 2.7 Scaling laws and what they allow

**Vocabulary and postings** [V IIR chapter 5]: Heaps' law `M = k T^b` with typical k between 30 and
100 and b near 0.5 (RCV1 fit: k = 44, b = 0.49); Zipf's law, collection frequency proportional to
1/rank; the 30 most common words make up about 30% of tokens. The RCV1 parameters do not transfer:
they predict 1.30M terms for our 1.33G-token Wikipedia corpus, which has 3.96M [arithmetic]. Fit b
on our own prefixes. Under random sampling a term's document frequency grows linearly with N, IDF
and average length stay constant, and the lexicon grows as T^b, so term lookup cost grows as log M.

**Block entries for our layout** [V source, arithmetic]. A term present in a fraction p of documents
occupies a fraction `1 - (1 - p)^64` of 64-row blocks under random row order: 6.2% at p = 0.1%,
47% at p = 1%, 96% at p = 5%, 99.9% at p = 10%. Every term above about 5% document frequency has
one entry in nearly every block, so the bound-accumulation phase costs N/64 entries per such term,
exactly linear in N. Row order matters: natural order clusters topics inside blocks, random order
is the worst case.

**Pruned top-k time** [V]:

- Gallagher, Mackenzie, Moffat, "Empirical Asymptotic Growth of Dynamic Pruning Mechanisms",
  SIGIR-AP 2025 (https://jmmackenzie.io/pdf/gmm25-sigirap.pdf). PISA, random document order,
  nested random prefixes from 10^5 documents upward, 1,000 queries for each length 1 to 5 built
  from non-stopword terms of one document, k in {10, 100, 1000, 10000}, 6.24M query executions,
  model `t = c0 + c1 N^a l^b k^c`. BM25 exponents (a on N, c on k), extracted from the PDF table;
  the Gov2 BMW row is confirmed by the paper's worked example (23.6 ms predicted, 24.3 ms measured
  at N = 2.5e7, k = 10, 3 terms):

  | | MS MARCO v1 (8.8M) | Gov2 (25.1M) | CC-News (43.5M) |
  |---|---|---|---|
  | exhaustive OR | a 1.01, c 0.05 | a 1.01, c 0.01 | a 1.00, c 0.00 |
  | MaxScore | a 0.75, c 0.24 | a 0.98, c 0.13 | a 0.89, c 0.09 |
  | WAND | a 0.67, c 0.30 | a 0.97, c 0.12 | a 0.89, c 0.08 |
  | BMW | a 0.62, c 0.32 | a 0.86, c 0.16 | a 0.64, c 0.25 |

  The authors observe that the exponents on N and k sum to about one in every configuration, warn
  that MS MARCO may be too small to show limiting behaviour, and list as limitations random order
  only and a single codec.
- turbopuffer, Adrien Grand, 2026-01-07 (https://turbopuffer.com/blog/bm25-latency-musings): 200M
  Common Crawl documents, single thread, vectorized MAXSCORE, index in RAM, latency fitted as
  `C n^K` from 1M to 200M: K = 0.44, 0.75, 0.70, 0.65, 0.63, 0.84, 0.92 for seven nested queries of
  1 to 14 terms (the last contains a stopword); against top_k: 0.46, 0.19, 0.31, 0.26, 0.29, 0.21,
  0.22. Sums per query: 0.90, 0.94, 1.01, 0.91, 0.92, 1.05, 1.14 [my arithmetic]. His finding:
  longer queries scale closer to linearly with document count.
- Dean and Barroso, "The Tail at Scale", CACM 2013 [V]: if one request in a hundred takes a second
  on each of 100 leaves, 63% of fan-out requests take more than a second; in a measured Google
  service the p99 for one leaf was 10 ms and for all leaves 140 ms; a hedged request sent after
  10 ms cut a 99.9th percentile from 1,800 ms to 74 ms for 2% more requests; a given leaf holds the
  best result for a query less than once in a thousand queries.

**Why the exponents sum to one, and what that buys** [L, my inference]. Under random sampling the
score distribution F of a fixed query does not depend on N. The top-k threshold is the
`1 - k/N` quantile of F. Work that depends on the threshold therefore depends on N only through
k/N, and per-document work is a function `g(k/N)`: `W(N, k) = N g(k/N)`. If g is a power law
`x^c` then `W ~ N^(1-c) k^c`, exponents summing to one, which is what both studies measured.
Consequences:

1. **Quantile-matched downscaling.** Top-10 on 150M documents has the pruning selectivity of
   top-0.31 on 4.64M. Top-1 on 4.64M corresponds to top-32 on 150M, a lower threshold and therefore
   more work per document: `W(150M, 10) <= 32.3 x W(4.64M, 1)` for threshold-dependent work, with no
   extrapolation at all. The usual run (k = 10 at 4.64M) corresponds to top-323 at 150M and
   overstates large-scale work further.
2. **Shorter extrapolation.** Measuring g at k = 1, 2, 4, ... on the largest index we can build
   reaches k/N = 2.2e-7; the target is 6.7e-8, a factor 3.2 away instead of 32.
3. **A falsifiable check at laptop scale.** Points (N, k) and (N/2, k/2) must give the same work
   per document. Plot W/N against k/N for all N in the ladder: the curves must collapse onto one
   (the finite-size-scaling test from statistical physics). If they do not, the corpus prefixes are
   not exchangeable samples (ordering, topic drift) or a phase does not depend on the threshold.
4. **Sharding.** With S shards each shard holds N/S documents: total CPU is `S (N/S)^a =
   S^(1-a) N^a`, so with a = 0.7 eight shards cost 1.87x the CPU for 4.3x lower latency; with a = 1
   (our OR accumulation today) sharding costs nothing extra. A shard that prunes on its own
   threshold behaves like top-(k S) on the whole collection; sharing the running threshold across
   shards removes that loss.

**Tail amplification for scatter-gather** [arithmetic on Dean and Barroso's formula]:
`P(some shard exceeds its p99) = 1 - 0.99^S` = 7.7% (S = 8), 27.5% (S = 32), 63.4% (S = 100). The
coordinator's p99 equals the shard's `0.99^(1/S)` quantile: p99.87 for 8 shards, which needs about
3,800 samples to bound (2.6).

**Cache and memory regimes for our structures** [V `bitbm25/src/lib.rs` at 39367f4, arithmetic]:

| Structure | Bytes | at 4.64M docs | at 150M docs | Crosses |
|---|---|---|---|---|
| OR scratch `ub` + `mask` (lib.rs:458-459) | 12 per block | 0.83 MiB | 26.8 MiB | a 2 MiB L2 at 11.2M docs; the M4's 16 MiB L2 at 89M |
| touched-block list, then heap, for a query with a dense term (lib.rs:461, 525) | 16 per block, 32 if the heap is not built in place | 1.1 to 2.2 MiB | 35.8 to 71.5 MiB | same |
| one dense term's multi entries (block id, mask, tf offset, bound) | 17 per block | 1.2 MiB | 38.0 MiB | L2 at 7.9M docs |
| `dl` + `ids` | 12 per row | 53 MiB | 1.68 GiB | L2 already; DRAM at any realistic size |
| whole index | 668 bytes per Wikipedia doc today | 3.1 GB | about 100 GB for Wikipedia-length docs; roughly 35 to 45 GB for Stack Exchange-length docs [L] | 24 GB `shared_buffers`, possibly 64 GB RAM |

So at 4.64M documents every per-query structure sits in L2 on the M4 and would sit in L2 on the
targets too; at 150M the targets are in an L3 / DRAM regime for the same structures while the M4's
shared 16 MiB L2 would still hold part of them. A power law fitted at up to 5M documents cannot see
this change. Illustration, not a claim: a 150M-document OR query containing one dense term
allocates and passes over roughly 60 to 100 MiB before scoring anything; at 10 GB/s that is 6 to
10 ms per query per core, a ceiling of 100 to 170 QPS per core regardless of pruning.

**Laptop to cloud conversion.** The only data point I found is a third-party TIN clone's
self-report, relayed in `research/notes/tin.md`: its i7i.8xlarge ran the mixed workload at 0.75 to
0.81 of the same build's Apple-laptop figure, with 1.45 to 1.68 instructions per cycle per
hyperthread against 3.7 to 4.1 on an M4 Max core. [L, secondary, not re-read by me] Combined with
the 0.81 to 1.65 spread in 2.1 this says: expect a cloud vCPU to be meaningfully slower than an M4
P core, by a factor that depends on the code.

### 2.8 Audit of this repository's harness and results

Files: `bench/run.py`, `bench/queries.py`, `bench/engines/*.py` in this worktree; results in
`/Volumes/ExternalData/repos/open-search-bench/results/` (31 files, 396 rows). All [V] unless
marked.

What is already right: one normalisation for every engine; two independent oracles (NumPy and
DuckDB SQL) with a test that they agree; a correctness column that honours ties; a `null` engine
that measures the harness floor; OR queries drawn across document-frequency bands, deliberately
including terms in more than 10% of documents; ParadeDB indexed with its own benchmark's settings
(`pnorms=true`, `target_segment_count=8`, `partition_by='ctid'`, VACUUM, CHECKPOINT); a README that
already says publishable numbers need a dedicated Linux machine.

Defects, in the order a reviewer would find them:

1. **No provenance.** A row holds `machine` (a platform string), `python`, `docs`, `engine`,
   `version`. The version of the kernel is the constant `bitbm25 0.1.0 (in-memory)` across runs
   whose index size on the same corpus went 7,129 -> 6,294 -> 2,966 -> 3,082 -> 3,117 MB and whose
   top-10 OR throughput went 1,375 -> 548 -> 594 -> 1,075 -> 1,433 QPS. No commit hash of the
   harness or the kernel, no build flags, no CPU model, no memory state.
2. **The headline is one pass.** `run_workload` does `warmup` untimed passes (default 1) and one
   timed pass in a fixed order. No repetition, no variance.
3. **QPS includes verification.** `wall` (run.py:94-100) spans the loop in which `timed()` calls
   `correctness(...)` after each query (run.py:91); `qps = len(done) / wall` (run.py:111). The bias
   is against fast engines and is largest for count queries (0.24 ms per query).
4. **The noise floor is larger than most effects we would report.** Three runs on MS MARCO 5M within
   two minutes with an identical 1,932 MB index gave top-10 OR 313.7 / 285.6 / 192.0 QPS and top-10
   AND 928 / 944 / 401; the next three (1,026 MB) gave 190.5 / 224.0 / 112.9 and 775 / 719 / 292.
   Index builds in the slow runs took 147 s and 69 s against 40 to 51 s, which points at contention.
   [V numbers; L that the code was identical within each trio]
5. **Tail percentiles are not estimable.** 302 or 500 queries per workload; `np.percentile(a, 99)`
   over one pass. Observed top-10 OR p99 on Wikipedia across runs: 1.92, 3.14, 3.33, 10.14, 12.05
   ms.
6. **Apples and oranges.** bitbm25 and Tantivy run in the Python process; ParadeDB runs behind
   psycopg, TCP, a Colima VM (profile `osb`: 8 vCPU, 8 GiB) and the Postgres executor, with
   `shared_buffers=2GB` against a 5.1 GB index. There is no `SELECT 1` floor, no server-side timing,
   no check that the timed pass did zero reads. [V configuration; L that this VM size was in effect
   on 2026-11-16]
7. **CPU cost is not reported.** `max_parallel_workers_per_gather` may give a ParadeDB query more
   than one core; latency alone hides that (Heiser B2).
8. **Exactness is checked as a set.** `len(set(got) & set(q["acceptable"])) / want` (run.py:73): a
   correct set in the wrong order scores 1.0. The statement that Tantivy and ParadeDB score 0.96
   because they quantize lengths is an attribution that no experiment has tested.
9. **Selective workload.** The published comparison uses the 302 short Wikipedia queries. The
   TIN-style spans exist only in `lab/export.py`. bitbm25 has no phrase queries, so the comparison
   table has a column the kernel cannot enter.
10. **Best-case index.** One bulk-built immutable segment, no deletes, no merges in progress;
    Tantivy has 7 segments in the same table.
11. **Clients.** `--clients 8` on a 4P + 6E machine; closed loop only.
12. **Scale.** At most 5M documents, everything in RAM; the kernel reports heap footprint where the
    other engines report file sizes.

---

## 3. Deliverable 1: measurement protocol for this harness

Design rule: every published number is either a deterministic count, or a paired ratio with an
interval taken in a session that passed an A/A test. The changes below are small; none needs a new
dependency.

### 3.1 Provenance (every row)

- Git commit and dirty flag of the harness and of each engine built from source; for bitbm25 a
  build string from the binding (commit, rustc version, target features, cargo features). A dirty
  tree may be measured but not published.
- `machdep.cpu.brand_string`, `hw.model`, core counts and cache sizes per perf level, `hw.memsize`,
  `hw.pagesize`, OS build; power source and low-power mode.
- State at start and end of each workload: load average, `vm.swapusage`,
  `kern.memorystatus_vm_pressure_level`.
- For Postgres engines: image digest, VM CPU count and memory, every setting that differs from the
  default, `pg_relation_size`, and `pg_stat_io` / `pg_statio_user_indexes` deltas across the timed
  passes.
- Query-set fingerprint (SHA-256 of the query file) and its characterisation: length histogram,
  document-frequency band per term, counts of all-stopword and zero-hit queries.

### 3.2 Index build, separately

- `bench build` in its own process: wall time, CPU seconds, peak physical footprint
  (`max_phys_footprint`), bytes on disk per section, segment count. The measuring process only
  opens a finished index.
- Report the single-segment and the engine-default segment layout for engines that have both.

### 3.3 Timed service-time measurement (one client)

1. Fresh process per (engine, workload). Open the index, run W = 2 untimed passes over the query
   set; verify results against the oracle here, never inside a timed pass.
2. R = 10 timed passes. Pass i uses the shuffle `Random(i)`, the same for every engine. Per query
   and pass store latency in ns; store nothing else in the loop.
3. Around every pass take `rusage()`. A pass is valid if: P-cycle share >= 0.98; page-ins = 0;
   (wall - user - sys) / wall <= 0.02; instructions within 0.5% of the median pass. Invalid passes
   are repeated up to 2R in total and their number is reported. If fewer than R valid passes are
   obtained the workload is reported as not measurable in this session.
4. Per query: minimum and median over valid passes. Report mean, p50, p95 over queries of the
   per-query median, and p99 only when the workload has at least 381 queries (1,000 preferred);
   also the pooled distribution over all executions with its maximum. Serial throughput is
   `n / sum_q median_q`.
5. Instructions per query = (pass instructions - null-engine pass instructions) / n. This number
   goes in every table next to the time.
6. A second complete session on E cores (`taskpolicy -b`) for the kernel and for Tantivy. It is
   labelled as such and used only to check that ratios hold on a core with a 64 KiB L1d and a small
   shared L2.

### 3.4 Comparisons

- Alternate processes A, B, B, A, ... for at least 3 rounds within one session; pool valid passes
  per engine.
- First an A/A run of the baseline engine. Accept the session only if the ratio interval contains 1
  and lies within [0.98, 1.02].
- Report per workload: both absolute figures; ratio of sums and geometric mean of per-query ratios,
  each with a 95% bootstrap interval (10,000 resamples of queries); the number of queries each side
  wins; the ten queries where we lose by the most. Do not claim a time difference below 5%.
- Equal correctness or both columns: an engine below 1.000 exactness is shown with its exactness
  beside every speed figure, and, if it has an exact mode, in that mode too.
- Engines behind a server are compared with their round-trip floor (`SELECT 1` with the same
  client) and server-side execution time alongside the client-observed time, CPU seconds per query
  from the container's cgroup, and a statement of whether any timed pass read from disk.

### 3.5 Concurrency

- Clients in {1, 2, 4} only. The P-cycle share is reported per run and a run below 0.95 is
  discarded. No run on this machine is described as "N vCPU".
- Saturation throughput from the closed loop. Then an open loop at 50% and 80% of it for at least
  30 s each: arrivals on a fixed schedule, latency measured from the scheduled start, late starts
  counted and reported.
- When writers, deletes or merges are active only the open-loop numbers are reported, together with
  achieved versus offered write rate.

### 3.6 Work metrics (machine independent)

- A `stats` cargo feature in the kernel, off in the timing build, that returns per query: blocks
  in the segment (scratch bytes = 12 x blocks), block entries accumulated (singles and multis
  separately), blocks touched, blocks popped, seek calls and binary-search steps, rows scored,
  postings scored, top-k pushes, bytes read per array, distinct 64-byte lines and distinct 4 KiB and
  8 KiB pages touched. The instrumented and the timing build must return identical results.
- Logical megabytes per query in TIN's sense (total accesses x 8 KiB) and distinct megabytes per
  query, both, because TIN's published figure counts repeated hits.
- For Postgres engines the equivalent from `pg_statio_user_indexes`.

### 3.7 Scale ladder and forecast

- One seeded random permutation of the corpus; nested prefixes N in {0.29, 0.58, 1.16, 2.32, 4.64}M.
  A second ladder in natural order, reported separately, because 64-row blocks follow row position.
- One query set for all sizes, every query matching at least once in the smallest prefix.
- For each query stratum fit `log W = alpha + a log N` on each counter; report a with a bootstrap
  interval; fit on four sizes and predict the fifth (accept if counters are within 5% and time
  within 15%); test curvature with a quadratic term and report both forecasts if it is significant.
- k ladder at the largest N, k in {1, 2, 4, ..., 320}: fit c, check a + c within 0.15 of 1, and plot
  W/N against k/N for the whole grid.
- Forecast for 150M = exact linear terms (scratch, entries) + `N g(k/N)` for threshold-dependent
  work, using k = 1 at 4.64M as the stated conservative bound, + per-operation costs measured on
  arrays allocated at 150M-row sizes (the pruning notes propose the same microbenchmarks).
  Uncertainty: an exponent error of 0.02 becomes +-15% at 32x, 0.05 becomes a factor of 1.4.
- The forecast is committed to the repository before any cloud run, and the cloud run is reported
  against it whatever the outcome.

### 3.8 Regimes the M4 cannot reach natively

- Out of RAM and cold cache: a Linux VM with a cgroup limit of 0.63x and 1.26x the index size (the
  ratios of 32 GB and 64 GB to TIN's 50.7 GB index), `drop_caches` between runs; report major
  faults per query and bytes read per query (`io.stat`), not milliseconds.
- Target cache geometry: cachegrind in a native arm64 Linux container with `--D1=65536,4,64` and
  `--LL=2097152,8,64` (Graviton4 L1d and L2, from the sysfs output Arm publishes), then a
  power-of-two stand-in for its 36 MiB L3 such as `--LL=33554432,16,64` [L: cachegrind wants a
  power-of-two set count]; report D1 and LL misses per query at each ladder size. Calibrate its
  instruction counter on the 4-instruction loop first.
- 4 KiB pages: the distinct-pages counter of 3.6, and the VM.

### 3.9 Profiling

- CPU profile of the kernel: `samply record` on the uv Python (not the system one) or on a small
  Rust driver, timing build with frame pointers, 1 to 4 kHz.
- Bottleneck class: `xctrace` CPU Counters for ratios only, never absolute counts.
- Every optimisation is accepted on counters and instructions first, on the paired time ratio
  second.

### 3.10 Minimum changes to `bench/run.py` (smallest diff that implements the above)

1. `env`: add the provenance fields (about 15 lines, `subprocess.check_output` on `git` and
   `sysctl`).
2. `run_workload`: move `correctness` to the warm-up pass; loop R passes with per-pass shuffles;
   keep an `n x R` array; call `rusage()` around each pass; compute the gates.
3. Row: add per-query min / median arrays (or write them to a sidecar `.npy`), instructions per
   query, P share, discarded passes, footprint.
4. `report`: the paired ratio with a bootstrap interval against a named baseline (NumPy only).
5. New subcommands `build` and `ladder` that call the existing functions over prefixes.
6. Kernel: the `stats` feature and one binding function returning the counters.

---

## 4. Deliverable 2: claims we can and cannot make from laptop-scale runs

### 4.1 Legitimate, once the protocol is followed

| # | Claim form | Why it holds | Scope that must be stated |
|---|---|---|---|
| 1 | Top-k results equal exhaustive BM25 (same documents, same order up to ties, scores within float tolerance) for Q queries on corpora X and Y, checked against two independent implementations. | deterministic, machine independent, rerunnable | the tokenisation is the benchmark's, k1 and b fixed; the order check must be added first |
| 2 | Engine E returns a fraction e of the exact top 10 on this query set. | same | a different but standard BM25 variant is not an error; say what differs only after the attribution test (run the oracle with E's norm quantisation and show E reaches 1.000) |
| 3 | The index is S bytes for corpus X (per section), built in C CPU-seconds with peak footprint F. | bytes are machine independent | CPU-seconds are for this machine; state whether positions are stored |
| 4 | A query of stratum s touches W block entries, pops P blocks, scores R rows and reads B distinct bytes at N documents; these grow as N^a with a in [lo, hi] between 0.29M and 4.64M. | exact counters, fitted exponents with intervals and a held-out check | the corpus, the row order, the query set |
| 5 | The kernel executes I instructions per query on aarch64. | repeatable to 0.01% here; the same binary executes the same instructions on any aarch64 core if the code path is not feature-dispatched | not valid for x86; state target features |
| 6 | On an Apple M4 P core, single thread, index in memory, at N documents, the kernel's service time is r times Tantivy's [interval] on workload w, both called in-process through Python, same queries, exactness shown for both. | paired, interleaved, A/A-validated | every qualifier in the sentence is part of the claim |
| 7 | The same ratio on E cores (64 KiB L1d, 4 MiB shared L2) is r'. | a second microarchitecture on the same machine | E cores are not Graviton cores |
| 8 | Forecast: at 150M documents of this distribution the kernel will need between x and y of [counter] per query; time forecast t under the stated cost model. | a registered, falsifiable prediction | must be labelled a forecast and carry its assumptions |

### 4.2 Not legitimate from this machine

| # | Claim | Why not |
|---|---|---|
| 1 | Any QPS or latency "on i7i / i8g", or "on 8 vCPU" | different ISA, cache hierarchy, page size, SMT; one engine's x86/ARM ratio moved from 0.81 to 1.56 between releases |
| 2 | "Faster than TIN" in any form | TIN is closed source and runs only on PlanetScale; we have never executed it; their numbers are 8 clients on 8 vCPUs at 150M documents, ours are 1 thread at 4.64M |
| 3 | A table that places our laptop numbers beside their published numbers | different machine, scale, query set, client model: Heiser D3, PlanetScale's own guide |
| 4 | Absolute performance at 150M documents | 32x beyond the data; cache-regime change for every per-query structure (2.7); index larger than `shared_buffers` |
| 5 | Multi-core scaling | 4 P cores sharing one L2, cluster frequency that drops with load, E-core spill, other processes' load; no affinity |
| 6 | p99 or worse under load, in production terms | closed loop, 302 to 500 queries, a noise floor of 2x; tails here are dominated by the machine |
| 7 | Out-of-RAM, cold-start or NVMe behaviour | external SSD, APFS, unified buffer cache, 16 KiB pages, no safe way to drop caches |
| 8 | Latency of the eventual Postgres extension, or a fair "versus ParadeDB" | the kernel in-process has no buffer manager, MVCC visibility, WAL or executor; ParadeDB carries all of them plus a VM and a socket in our setup (Raasveldt, apples vs oranges) |
| 9 | AVX-512 or SVE2 benefit | neither exists on the M4 |
| 10 | Update, delete or merge performance, concurrent writers | not measured; competitor benchmarks include it |
| 11 | "Significantly better memory / index size" | today it is the opposite: 3.1 GB without positions against Tantivy's 2.9 GB with positions on Wikipedia |
| 12 | "Exact BM25 is better retrieval" | exactness is a property of the computation; relevance needs judged queries (MS MARCO dev, TREC DL), which we have not scored |
| 13 | Feature parity | no phrase, proximity, fuzzy, prefix, multi-field, facets or highlighting yet |

### 4.3 Wording

Allowed template: On [machine], [N] documents, [corpus], [query set, Q queries, mean length], one
thread, index in memory: [A] [x] ms mean, [B] [y] ms mean, ratio [r] (95% CI [a, b]); exactness A
1.000, B 0.96x; [I_A] vs [I_B] instructions per query; index [S_A] vs [S_B]. Followed by the table
of workloads where we lose.

Not allowed: "N times faster than ParadeDB / TIN", "SOTA", "scales to 150M", any ratio without both
absolute values, any number without a commit.

---

## 5. Deliverable 3: the checklist a hostile reviewer would apply

Status of this repository today in the last column (2.8 gives the evidence).

**A. Can I rerun it?**

| # | Question | Precedent | Today |
|---|---|---|---|
| A1 | Is the engine's source public, and is the measured commit named? | Raasveldt; criticism of TIN | kernel in a separate repo; no commit in any row: FAIL |
| A2 | Are data, queries and ground truth downloadable with one command? | ClickBench, search-benchmark-game | yes for the harness: PASS |
| A3 | Are hardware (CPU model, cores, caches, RAM), OS, compiler and flags stated? | Heiser E1, PlanetScale v1.0.6 | platform string only: FAIL |
| A4 | Is every competitor's version and configuration listed, with differences from defaults? | Heiser D3, Raasveldt | version yes, settings and VM size no: PARTIAL |
| A5 | Does a second independent party get the same numbers? | Trail of Bits, blunders.io | not attempted |

**B. Is the comparison like for like?**

| # | Question | Precedent | Today |
|---|---|---|---|
| B1 | Do all engines compute the same thing (same fields, same scoring mode)? | unqualified `@@@`; dense-term elision | same tokens: PASS; scoring variants exposed by the exactness column: PASS |
| B2 | Is a library being compared with a server, or a kernel with a database? | Raasveldt | yes, bitbm25 in-process vs ParadeDB through VM and TCP: FAIL |
| B3 | Is the client, the network or a VM in the measured path, and equal for all? | ParadeDB part II (2,000 vs 10,000 QPS); blunders.io | unequal, no floor measured: FAIL |
| B4 | Same CPU resources per engine, counted in physical cores, with CPU seconds per query? | Heiser B2; 8 vCPU = 4 or 8 cores | not reported: FAIL |
| B5 | Was the competitor tuned as its authors recommend (segments, prewarm, memory)? | Heiser D3 | index DDL yes; 2 GB `shared_buffers`, 8 GiB VM, no prewarm: PARTIAL |
| B6 | Same segment count, same deletes, same index state? | McCandless; Grand | 1 segment vs 7, no deletes: FAIL |
| B7 | Is index size compared like for like (positions, stored fields, in-memory vs on disk)? | Grand on trading size for speed | sizes reported; kernel has no positions and is larger: must be in every table |

**C. Is the workload honest?**

| # | Question | Precedent | Today |
|---|---|---|---|
| C1 | Where do the queries come from: a real log, corpus substrings, or a hand-picked list? | TIN trace; HN word list | Wikipedia AOL-derived, MS MARCO real, synthetic bands: PASS, if stated |
| C2 | Query-length and term-frequency distribution published? Results per stratum? | TREC 2005 mismatch | not published: FAIL |
| C3 | Are long, stopword-heavy queries included (the published competitor workload has mean 8.4 terms)? | TIN trace | only in `lab/`: FAIL |
| C4 | Zero-hit and cache-served queries excluded or reported? | blunders.io | zero-hit excluded for generated sets: PASS |
| C5 | Does the suite include workloads where we lose or cannot run (phrase, filters, sort by field, facets, updates)? | Heiser A1; ParadeDB part II | phrase unsupported and shown as such; others absent: PARTIAL |
| C6 | More than one corpus, including one at the claimed scale? | Raasveldt; Grand on 6M docs | two corpora, at most 5M: FAIL for 150M |
| C7 | Deletes, updates and merges in progress? | PlanetScale's own best-case caveat | no: FAIL |
| C8 | Is row order disclosed (natural, random, reordered), given that blocks follow row position? | BMP and PISA use BP order; Gallagher uses random | not disclosed: FAIL |

**D. Are the results correct?**

| # | Question | Precedent | Today |
|---|---|---|---|
| D1 | Is every reported run verified against an exhaustive reference? | Raasveldt; Heiser best practice | yes: PASS |
| D2 | Order and scores, not only the set? | exactness claims | set only: FAIL |
| D3 | Is the reference independent of the engine under test? | | two oracles: PASS |
| D4 | If an engine is inexact, is the cause demonstrated? | ParadeDB stated its definition of the true top 10 | asserted, not tested: FAIL |
| D5 | Are instrumented and timing builds shown to return identical results? | Dyno | no instrumented build yet |

**E. Are the statistics sound?**

| # | Question | Precedent | Today |
|---|---|---|---|
| E1 | More than one run; variance or an interval on every figure? | Heiser B4, Hoefler 5, Kalibera | one pass: FAIL |
| E2 | Does an A/A comparison return 1? | | not done |
| E3 | Enough samples for the percentile shown (381 for p99)? | 2.6 | 302 and 500: FAIL |
| E4 | Is throughput computed from measured service time, excluding harness work? | | includes verification: FAIL |
| E5 | Warm-up to steady state shown; cold and hot reported separately? | Raasveldt; ClickBench | one warm pass, hot only: PARTIAL |
| E6 | Closed or open loop stated; coordinated omission addressed; achieved vs offered rate shown? | PlanetScale guide; McCandless | closed, unstated: FAIL |
| E7 | Absolute values with every ratio; per-workload table with every aggregate; right mean? | Heiser E3, E2, B5; Hoefler 1, 3, 4 | per-workload table: PASS |
| E8 | Were runs dropped, and by what rule? | Trail of Bits kept outliers and said so | no rule |

**F. Does it extrapolate?**

| # | Question | Precedent | Today |
|---|---|---|---|
| F1 | Are large-scale claims measured or modelled? If modelled, validated on held-out sizes? | Heiser C3 | not modelled |
| F2 | Is latency of a rare-term query flat in N? (A rising line exposes a per-query O(N) cost.) | 2.7 | not measured; the code says it rises |
| F3 | Do working sets fit the same cache level at the measured and the claimed scale? | Heiser E1 | no |
| F4 | Is the index larger than RAM at the claimed scale, and was that regime measured? | TIN: 32 GB RAM, 50.7 GB index | no |
| F5 | Is multi-core scaling measured on identical cores up to the claimed count? | Heiser A3 | no |
| F6 | Different ISA between measurement and claim? | 0.81 -> 1.56 | yes |
| F7 | For sharding: shard-level tail at the 0.99^(1/S) quantile, threshold sharing, global statistics? | Dean and Barroso | not addressed |

**G. Presentation**

| # | Question | Precedent |
|---|---|---|
| G1 | Does the text claim more than the tables show ("SOTA", "N times faster")? | TIN's blanket 8x claim was contested within two weeks |
| G2 | Are the cases where the competitor wins in the same document? | Heiser A1 |
| G3 | Is every optimisation that changes results (stop words, elision, quantisation, approximate top-k) off by default in comparisons, or shown both ways? | TIN vs TIN_FULL |
| G4 | Are corrections dated and kept? | TIN erratum |

---

## 6. Ideas for our kernel

Each: mechanism, expected gain, smallest laptop-scale experiment, how the result extrapolates.

### Idea 1. Quantile-matched downscaling and a data-collapse ladder

- **Mechanism.** Use `W(N, k) = N g(k/N)` (2.7). Emulate top-10 at 150M with top-1 at 4.64M as a
  stated upper bound on threshold-dependent work; measure g over a grid of N and k; verify the
  collapse of W/N against k/N; extrapolate g by 3.2x in its argument instead of time by 32x in N.
  Linear phases (scratch, entries) are extrapolated exactly from counters.
- **Expected gain.** Turns "unknown behaviour at 150M" into a bound that needs no model and a
  forecast whose extrapolation distance is one tenth of the naive one. It also tells us which
  queries stay expensive at scale (those whose g is flat, i.e. dominated by linear phases), which
  is where engineering effort should go.
- **Smallest experiment.** No kernel change beyond the counters of idea 2 (or time alone at first):
  prefixes 0.29M to 4.64M x k in {1, 2, 4, 8, 16, 32}, the 302 Wikipedia queries and 300 TIN-style
  spans. Pass if points with equal k/N agree within 10% in blocks popped and rows scored per
  document. Kill if they disagree in random order; if they agree in random order but not in natural
  order, the method is valid only for shuffled corpora and that becomes a stated limit.
- **Extrapolation.** Direct: the 150M forecast and the conservative bound, per query stratum, with
  the interval from the fitted exponent. Validated later by one cloud run at two sizes.

### Idea 2. Deterministic work counters, a per-machine cost model, and megabytes per query

- **Mechanism.** The `stats` feature of 3.6; a non-negative least-squares fit of per-query time on
  counters for each machine and cache regime; megabytes per query in TIN's definition and as
  distinct bytes.
- **Expected gain.** Noise-free A/B decisions (counters differ or they do not); an immediate map of
  where a query's time goes; a cloud forecast that needs only a ten-minute calibration run on the
  target; a number directly comparable with the competitors' published 21 to 128 MB per query on the
  same query texts, which is the only like-for-like comparison with a closed-source engine available
  to us. It will also show the O(N) scratch phase as a constant term per query.
- **Smallest experiment.** Add counters; run the ladder; fit; predict the 4.64M per-query times from
  a model fitted at 2.32M and below. Pass if median absolute error is under 15% and the cost
  coefficients are stable across N; coefficients that rise with N locate a cache effect.
- **Extrapolation.** Counters scale by fitted exponents; coefficients are re-measured on the target
  or on arrays allocated at 150M-row sizes.

### Idea 3. Gated, paired timing with the counters macOS gives away

- **Mechanism.** The protocol of 3.3 and 3.4: P-share, page-in, descheduling and instruction-count
  gates from `proc_pid_rusage`; per-query minimum over shuffled passes; process-level ABBA; A/A
  acceptance; bootstrap interval on the paired ratio; instructions per query in every row.
- **Expected gain.** Brings run-to-run spread from the observed 1.6x to 2.7x down to a few percent
  for ratios, on a machine that will stay shared. Removes the QPS bias from verification.
- **Smallest experiment.** A/A of bitbm25 against itself on MS MARCO 5M (6,980 real queries would be
  better than the current 500): the ratio interval must sit inside [0.98, 1.02] in three sessions
  on different days. Then rerun the Tantivy comparison and see how far the published ratios move.
- **Extrapolation.** None for absolute time, by design. Instruction counts carry to Graviton for
  the same binary.

### Idea 4. Emulate the target's regimes instead of its speed

- **Mechanism.** Four cheap substitutes: (a) arrays allocated at 150M-row sizes for every per-query
  structure, driven by real entry streams, to measure per-operation cost outside L2; (b) the E-core
  session as a small-cache, narrower core; (c) cachegrind with Graviton4 and Emerald Rapids cache
  geometry in an arm64 Linux container; (d) a Linux VM with cgroup memory at 0.63x and 1.26x the
  index for fault and I/O counts with 4 KiB pages.
- **Expected gain.** Finds, before any cloud spend, the structures that fall out of L2 at scale (the
  OR scratch and the touched-block heap are already known), and gives the out-of-core page counts
  that decide whether the on-disk layout is acceptable.
- **Smallest experiment.** (a) alone: time `add_term_blocks` plus the scan with `n_blocks` forced to
  2,343,750 and block ids spread across that range, against the same entry stream at 72,508 blocks.
  A ratio above 2 per entry confirms the regime change and prices it.
- **Extrapolation.** Per-operation costs feed the model of idea 2; LL-miss counts per query under
  the target geometry are the transferable quantity.

### Idea 5. A claims ledger enforced by the report command

- **Mechanism.** `bench report` prints a comparison only if both sides come from one session with
  commits recorded, gates passed, A/A accepted and exactness shown; it always prints the workloads
  where we lose and the unsupported ones; it emits the sentence template of 4.3. Add the order and
  score check and the attribution test for inexact engines.
- **Expected gain.** Makes the "AI slop" criticism checkable: every number in the README is
  reproducible from a named commit and carries its interval and its losing cases.
- **Smallest experiment.** Regenerate the README table through it and count how many current cells
  survive.
- **Extrapolation.** Not applicable.

### Idea 6. One pre-registered cloud run, normalised by a reference engine

- **Mechanism.** After ideas 1 and 2 produce a forecast, run once on i7i.8xlarge and i8g.8xlarge
  (list price about 3 USD per hour each [L]): MS MARCO v2 passages (138M, real queries) and the
  Stack Exchange 150M corpus with the 1,254 published query texts, at two sizes (for example 20M and
  full), with Tantivy and ParadeDB on the same node as reference engines, 8 pinned physical cores
  stated as such, open- and closed-loop, server-side and client-side timing.
- **Expected gain.** The only evidence that converts section 4.2 items 1, 4, 5 and 7 into claims;
  and a published forecast-versus-outcome table, which few vendor benchmarks have.
- **Smallest experiment.** The 20M size alone on one instance type, a few hours.
- **Extrapolation.** It is the validation of the extrapolation.

---

## 7. Open questions

1. Does the k/N collapse hold for corpora in natural row order, where 64-row blocks are topically
   clustered, or only for shuffled ones? Which order will the Postgres heap actually present?
2. What produces the 0.96 exactness of Tantivy and ParadeDB: length quantisation alone, or also
   per-segment statistics or tie order? (Attribution test, 4.1 row 2.)
3. Is there an unprivileged per-thread instruction counter on macOS? `proc_pid_rusage` is per
   process, which is enough for one client and not for attributing work among client threads. [U]
4. Is cachegrind's arm64 instruction count trustworthy, given one report of an upstream bug? The
   4-instruction calibration loop will answer it.
5. Did ParadeDB's timed passes in our 2026-11-16 run read from disk, given a 5.1 GB index, 2 GB
   `shared_buffers` and an 8 GiB VM?
6. How are the 8 pinned vCPUs chosen in PlanetScale's v1.0.6 run on i7i (4 cores with their
   siblings, or 8 cores)? The answer changes TIN's per-core cost by up to 2x.
7. Can we benchmark TIN at all? Only on PlanetScale's cloud under their policy, with full disclosure
   and the reciprocal right. Who pays for an M-640 database and is it worth it before parity?
8. Budget and approval for the cloud validation run (idea 6).
9. Does the M4's SME2 change what the SIMD agents should assume about "NEON only"? [U]
10. Is the Stack Exchange 150M CSV obtainable without ParadeDB's AWS profile? `tin.md` says the
    PlanetScale fork ships it as Git LFS parts.
11. Should retrieval quality (MRR@10 on MS MARCO dev, nDCG@10 on TREC DL) be reported next to
    exactness, to answer in advance the objection that exact is not better?

---

## 8. Sources

Primary, read for this note:

- PlanetScale, "Introducing TIN", 2026-09-16: https://planetscale.com/blog/introducing-tin
- PlanetScale, "TIN v1.0.6": https://planetscale.com/blog/tin-v106
- PlanetScale, "On benchmarking": https://planetscale.com/blog/on-benchmarking
- PlanetScale, "Transparency in benchmarking", 2026-05-05:
  https://planetscale.com/blog/transparency-in-benchmarking
- ParadeDB, "PlanetScale Released Text Search and We Have a Lot to Say (Part I)", 2026-10-01:
  https://www.paradedb.com/blog/opening-a-closed-tin
- ParadeDB, "Making COUNTs and the Rest of Search Really Fast (Part II)", 2026-10-13:
  https://www.paradedb.com/blog/opening-a-closed-tin-part-2
- ParadeDB, "Same Query, Three Results", 2026-06-02: https://www.paradedb.com/blog/benchmarker-iteration
- ParadeDB benchmarker README: https://github.com/paradedb/benchmarker/blob/main/README.md
- Local benchmarker configuration: `/Volumes/ExternalData/repos/_ext/paradedb-benchmarker-cfg/`
- Raasveldt, Holanda, Gubner, Muehleisen, DBTest 2018:
  https://hannes.muehleisen.org/publications/DBTEST2018-performance-testing.pdf
- Heiser, Systems Benchmarking Crimes: https://gernot-heiser.org/benchmarking-crimes.html
- Hoefler, Belli, SC 2015: https://htor.ethz.ch/publications/img/hoefler-scientific-benchmarking.pdf
- Kalibera, Jones, ISMM 2013: https://kar.kent.ac.uk/33611/
- Mytkowicz, Diwan, Hauswirth, Sweeney, ASPLOS 2009:
  https://users.cs.northwestern.edu/~robby/courses/322-2013-spring/mytkowicz-wrong-data.pdf
- Chen, Revels, "Robust benchmarking in noisy environments": https://arxiv.org/abs/1608.04295
- Schroeder, Wierman, Harchol-Balter, NSDI 2006:
  https://www.usenix.org/legacy/event/nsdi06/tech/full_papers/schroeder/schroeder_html/
- Tene, wrk2 README: https://github.com/giltene/wrk2
- Dean, Barroso, "The Tail at Scale": https://cacm.acm.org/research/the-tail-at-scale/
- Elastic, 2023: https://www.elastic.co/blog/elasticsearch-opensearch-performance-gap
- Hagerstrand, "Elasticsearch Benchmarking, Part 3": https://blunders.io/posts/es-benchmark-3-latency
- Trail of Bits, 2025: https://blog.trailofbits.com/2025/03/06/benchmarking-opensearch-and-elasticsearch/
- search-benchmark-game README and Makefile: https://github.com/quickwit-oss/search-benchmark-game
- Grand, "An analysis of Search Benchmark, the Game":
  https://jpountz.github.io/2025/05/12/analysis-of-Search-Benchmark-the-Game.html
- PISA `tools/queries.cpp`: `/Volumes/ExternalData/repos/_ext/pisa/tools/queries.cpp`
- luceneutil README: https://github.com/mikemccand/luceneutil ; McCandless, ApacheCon 2022 slides:
  https://apachecon.com/acna2022/slides/04_McCandless_Learning_from_11+.pdf
- ClickBench README: https://github.com/ClickHouse/ClickBench
- Mallia, Suel, Tonellotto, SIGIR 2024: https://arxiv.org/abs/2405.01117
- Li, Mackenzie, SIGIR 2023: https://jmmackenzie.io/pdf/lm23-sigir.pdf
- Gallagher, Mackenzie, Moffat, SIGIR-AP 2025: https://jmmackenzie.io/pdf/gmm25-sigirap.pdf
- Grand, turbopuffer, 2026-01-07: https://turbopuffer.com/blog/bm25-latency-musings
- Manning, Raghavan, Schuetze, IIR chapter 5: https://nlp.stanford.edu/IR-book/pdf/05comp.pdf
- TREC 2006 Terabyte Track overview: https://trec.nist.gov/pubs/trec15/papers/TERA06.OVERVIEW.pdf
- MS MARCO datasets: https://microsoft.github.io/msmarco/Datasets.html ;
  TREC DL 2023 guidelines: https://microsoft.github.io/msmarco/TREC-Deep-Learning.html ;
  ORCAS: https://microsoft.github.io/msmarco/ORCAS.html ;
  ir_datasets: https://ir-datasets.com/msmarco-passage-v2.html
- AOL log size: Reimer et al., "The Archive Query Log", table 2: https://arxiv.org/abs/2304.00413
- AWS instance tables: https://docs.aws.amazon.com/ec2/latest/instancetypes/so.html ;
  https://aws.amazon.com/ec2/instance-types/i7i/ ; https://aws.amazon.com/ec2/instance-types/i8g/
- Graviton4: https://github.com/aws/aws-graviton-getting-started ;
  https://learn.arm.com/learning-paths/servers-and-cloud-computing/memory-subsystem/cache-hierarchy/ ;
  PMU availability: https://aws.github.io/graviton/perfrunbook/debug_hw_perf.html ;
  https://github.com/aws/aperf/blob/main/docs/PMU.md
- Asahi wiki, perf on M1: https://leo3418.github.io/asahi-wiki-build/perf-on-m1-systems/
- swift-server guides, perf in Docker for Mac:
  https://github.com/swift-server/guides/blob/main/docs/linux-perf.md
- samply README: https://github.com/mstange/samply
- Valgrind platforms and 3.28 news: https://valgrind.org/info/platforms.html ;
  https://valgrind.org/docs/manual/dist.news.html ; fork: https://github.com/LouisBrunner/valgrind-macos
- Oakley, core types and QoS: https://eclecticlight.co/2024/12/17/tune-for-performance-core-types/ ;
  https://eclecticlight.co/2026/02/17/in-the-background-putting-threads-to-work/
- Local: `bench/run.py`, `bench/queries.py`, `bench/engines/*.py`, `lab/export.py` (this worktree);
  `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` at 39367f4;
  `/Volumes/ExternalData/repos/open-search-bench/results/*.jsonl`; `sysctl`, `vm_stat`, `pmset`,
  `colima list`, `man purge`, `man taskpolicy` on this machine.

Secondary, tagged [L] where used:

- Tahrioui, "Reading Apple Silicon's performance counters without root":
  https://tahrioui.de/blog/no-ebpf-for-macos
- Hicks, "Running iai-callgrind on Apple Silicon":
  https://martinhicks.dev/articles/running-iai-callgrind-on-apple-silicon
- hotpath.rs, Callgrind notes: https://hotpath.rs/callgrind
- loadtester.org, coordinated omission worked example: https://loadtester.org/coordinated-omission
- Wikipedia, Apple M4 (memory bandwidth): https://en.wikipedia.org/wiki/Apple_M4
- Chen et al., ECIR 2022 (ORCAS query lengths): https://marc.najork.org/papers/ecir2022.pdf
- `research/notes/tin.md` and `research/notes/pruning.md` in this worktree (sibling agents), for the
  MB/query formula, the third-party clone's laptop-to-cloud ratios, and community criticism.
