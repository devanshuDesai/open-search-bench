# scale-out: shards and partitions, parallel scans, replicas, and an index larger than RAM

Agent: scale-out. Date: 2026-11-20. Scope: what the bitbm25 kernel (64-row bitmap blocks, exact
BM25, hosted by Postgres and analytics engines) needs so that results extrapolate beyond one core
and one node: exact ranked search over shards and partitions, the kernel API for it, intra-query
parallelism inside Postgres, behaviour when the index exceeds `shared_buffers` or RAM, and physical
replicas.

Tags on every claim: **[V]** verified (I read the primary source or the local file and it says
this), **[L]** likely (secondary source, or a stated inference from verified facts), **[U]**
unverified (estimate or assumption an experiment must confirm). "My arithmetic" marks derived
numbers. Nothing was built or benchmarked; kernel facts come from reading
`/Volumes/ExternalData/repos/bitbm25/src` at 39367f4, competitor code facts from
`/Volumes/ExternalData/repos/_ext/paradedb` (383176d) and `/Volumes/ExternalData/repos/_ext/tantivy`
(ParadeDB's fork, bac3b26).

Sibling notes this extends and does not repeat: `tin.md` 2.3, 2.4, 2.9 (TIN write path, memory,
numbers), `oltp.md` 3.6 to 3.8 (statistics under writes, WAL model, replication protocol),
`bench-method.md` 2.7 and 3.8 (scaling laws, tail formula, VM regimes), `olap.md` section 3
(primitives P2, P3, P7), `pruning.md` 2.3 (threshold priming). Where they already state something
I only point to it.

---

## 1. Summary

1. **Nobody in the Postgres search space scores exactly across partitions or shards, and the
   general-purpose engines make it opt-in.** TIN documents per-partition statistics ("ordering by
   score across partitions mixes scores from different subsets") and publishes nothing for Neki,
   whose router pushes `ORDER BY ... LIMIT` to every shard and merges. ParadeDB's Citus page shows
   only boolean search ordered by id; PgDog sorts whatever floats the shards return. Elasticsearch
   scores per shard unless `dfs_query_then_fetch` adds a statistics round trip; Solr defaults to
   `LocalStatsCache`; Vespa scores per content node unless a global significance model is supplied.
2. **Our kernel is one small API away from exact, bit-identical sharded top-k**, because statistics
   are already query-time inputs and bounds do not depend on N or df. `prepare` already sums
   rows, total length and df over the segments it is given (lib.rs:897-917). What is missing: an
   exported `stats()`, a `prepare` that accepts external statistics, a validated trust boundary
   (df <= rows, or the idf goes negative and the bound heap misorders), a score floor, and a
   residual bound in the result. Three determinism hazards must be closed: ties (solved: lower
   host id wins, which unlike Lucene, Tantivy and Quickwit survives merges), the logarithm (Rust
   documents `f64::ln` precision as non-deterministic across platforms and versions, and the kernel
   calls it once per term at lib.rs:113: ship idf as bits, never recompute it on a shard), and
   analyzer identity (not stored in the segment file today).
3. **Exact sharding through today's routers needs no router change** if statistics are additive SQL
   values: phase 1 is an ordinary cross-shard `SUM` over a statistics function, phase 2 passes the
   sums as a query parameter and orders by `(score DESC, id)`. Citus, PgDog and Neki all push down
   `ORDER BY ... LIMIT` and merge [V docs]; none needs to know what BM25 is [U until tried].
4. **Sharding CPU overhead is S^(1-a) when single-index cost grows as N^a.** With the measured
   exponents for pruned top-k (a = 0.62 to 0.86), 8 shards cost 1.34x to 2.2x the CPU of one index
   unless the threshold is shared; with our current OR accumulation (a = 1) sharding is free, which
   is a symptom of weak pruning, not a strength. Inside one node the kernel already carries the
   threshold from segment to segment, which is why "n segments on one box" (TIN, ParadeDB) does not
   pay this. Across nodes the literature's answer is a second wave with the first wave's threshold
   (Kim et al. 2016) and small per-partition k with revisits (Kane and Tompa 2018, Rojas et al.
   2013).
5. **Intra-query parallelism buys nothing for throughput when 8 clients occupy 8 vCPUs and can only
   help p99 if it is gated by predicted cost.** Measured: 4 to 5 ms to launch and shut down one
   Postgres parallel worker; on 2 cores with 2 clients a parallel plan ran 77-79 tps against
   140-147 serial. ParadeDB's planner forces serial for prunable top-k ("workers would only add
   overhead"). Bing halved its p99 (200 to 100 ms) by parallelizing only the 3.71% of queries
   predicted to be long, for +5% CPU; at saturation sequential won. Our OR cost is linear in block
   entries, which the lexicon gives before execution: a nearly free predictor.
6. **Out of RAM is where the current layout loses.** At 150M rows one term present in 10% of
   documents has an entry in every block: 30.5 MB of block ids, masks and bounds read before
   anything is scored (my arithmetic), against TIN's 31 MB per whole disjunction (default) and
   106 MB (full scoring). Postgres 18 asynchronous I/O does not cover index scans; the index
   prefetching patch targets Postgres 20 and prefetches heap blocks only; an index AM must issue
   its own read-ahead (read streams, or `PrefetchBuffer` as TIN and pgvector do). Contiguous
   per-term ranges are the property that makes read-ahead work; bytes proportional to work needs
   the bound directory first.
7. **Physical replicas**: WAL replay is one process at roughly 190 MB/s; a 50 GB end-of-build WAL
   pass is 4 to 13 minutes of replica lag, a 2 GB merge is a 10 to 30 s lag spike. Every engine
   requires `hot_standby_feedback`. With coordinator-supplied statistics any replica returns the
   same bits for the rows it has, which Elasticsearch explicitly cannot promise.
8. **Ranked ideas** (section 4): (1) statistics as an explicit, additive, validated query input
   with a total result order; (2) an out-of-core discipline: page census, logical and physical
   MB per query, extent-contiguous ranges with read-ahead, bound-first reads; (3) residual-bound
   certificates with a floor: budgeted two-wave shard search, exactness proven at the coordinator;
   (4) cost-gated parallel segments with an atomic threshold; (5) statistics epochs (one round
   trip, table-wide statistics under partition pruning); (6) a WAL budget for merges.

---

## 2. Findings

### 2.1 How systems obtain or skip global statistics

| System | Default | Global option | Notes | Tag |
|---|---|---|---|---|
| Elasticsearch | `query_then_fetch`: "each shard responsible for producing its own scores" | `dfs_query_then_fetch`: "an initial round trip to all involved shards, asking them for their index statistics relatively to the query", merged by the coordinator and sent with the query phase | "In most cases, this additional round trip should be very cheap"; expensive with very many terms or fuzzy queries because every term is looked up in every dictionary. Local statistics fail with custom routing, multiple indices, or too little data. The 2015 Definitive Guide advised against DFS in production ("having enough data will ensure that your term frequencies are well distributed"). | V (S1, S2, S3) |
| Solr | `LocalStatsCache` (local only) | `ExactStatsCache` (global per request), `ExactSharedStatsCache` (global statistics "reused for subsequent requests with the same terms"), `LRUStatsCache` (LRU of global statistics shared between requests) | A coordinator-side statistics cache has shipped since Solr 5. | V (S4) |
| Lucene | per `IndexSearcher` | `termStatistics` / `collectionStatistics` "can be overridden for example, to return a term's statistics across a distributed collection" | Statistics "may include statistics on deleted documents that have not yet been merged away". | V (S5) |
| Tantivy (ParadeDB fork) | `Searcher` | `trait Bm25StatisticsProvider { total_num_tokens, total_num_docs, doc_freq, doc_freqs, bm25_params }`, "e.g. cluster-wide counts in a distributed setting"; `Searcher::search_with_statistics_provider` | `total_num_docs` sums `max_doc`, so deleted documents count. | V (`_ext/tantivy/src/query/bm25.rs:11-60`, `core/searcher.rs:185-200`) |
| Vespa | per content node: N is "the total number of documents on the content node", n is taken per index and "the max value among the indexes is used", so "slight variations might occur" | Global significance model since 8.426.8: document frequency and count per term in the query (`{documentFrequency: {frequency: 13, count: 101}}`), in a searcher, or a model file in services.xml | Listed causes of non-deterministic ranking with local models: feeding, redistribution when nodes are added or removed, and grouped distribution. "The global model incurs no performance cost for indexing and querying." | V (S6, S7, S8) |
| Quickwit | BM25 is opt-in (`sort_by=_score`, needs fieldnorms); each split is an independent Tantivy index | none documented | Per-split statistics are an inference from the architecture. | V for the opt-in (S9); L for per-split statistics |
| Citus + ParadeDB | per-shard indexes (`articles_search_idx_102008`), "results are merged by the coordinator" | none documented | The page and the test (`citus_sharded_bm25_indexes`) only search with `ORDER BY id`; score ordering across shards is never shown. Citus pushes LIMIT to workers "wherever possible". | V (`_ext/paradedb/docs/reference/sharding/citus.mdx`, `tests/tests/citus_compatibility.rs:286`; S10); L that scores are shard-local |
| PgDog | sends the query to all shards, "buffering the data returned from all servers and sorting it in memory"; ORDER BY columns "must be part of the returned tuples"; sorting by a function is not supported, compute it in the SELECT list and `ORDER BY 1` | none | ParadeDB's limitations page points users at Citus or PgDog beyond a single primary. | V (S11, `_ext/paradedb/docs/concepts/limitations.mdx`) |
| Neki (PlanetScale) | router "sends each shard the query with its `ORDER BY` and a `LIMIT`, then merges the sorted streams"; `OFFSET n LIMIT k` asks every shard for n + k; `FETCH FIRST ... WITH TIES` unavailable across shards | none documented | Docs call Neki "Platform Preview"; the TIN launch post says TIN is GA "for all Postgres and Neki databases". The TIN pages I read (overview, scoring, limitations, operations) say nothing about shards. | V (S12, S13, S14, S15); U for how `tin.score` ranks across shards |
| TIN, partitioned tables | "BM25 scores are computed per partition (each partition has its own corpus statistics), so ordering by score across partitions mixes scores from different subsets" | none | Within one index: "The same row gets the same score however the query is executed"; statistics are "totaled across every segment your transaction can see". | V (S16, S17, S18) |
| Selective search (research) | global idf "shared with all shards in advance at partitioning time" | - | Static collections. | V (S19) |

When does it matter? Viles and French (SIGIR 1995): "Low dissemination is needed for random
document allocation, but higher levels are needed when documents are allocated based on content"
[V abstract, S20]. Postgres shards and partitions are almost never random: they are tenant keys
(Neki recommends `customer_id`, S13) and time ranges, i.e. content-correlated. So the regime where
local statistics are harmless is not the regime Postgres users are in. [L, inference]

### 2.2 Merging, ties and reproducibility

- Elasticsearch: "Scores are not reproducible" with replicas, because statistics include deleted
  documents and copies merge at different times; equal scores are ordered by "internal Lucene doc
  id", which "could be different across copies of the same shard". The workaround is a `preference`
  string so a user keeps hitting the same copies. [V S1]
- Quickwit: the tie-break is the document id = split id + Tantivy DocId, which "changes when splits
  undergo merges". [V S9]
- Tantivy / ParadeDB: ties are broken by `DocAddress` (segment ordinal, doc id), "consistent with
  the pruning logic in SharedThreshold, which also favors lower segment ordinals".
  [V `_ext/tantivy/src/lib.rs:334-348`]
- Lucene had a tie bug in exactly this place: the shared minimum score encoded `docBase` to break
  ties; with intra-segment concurrency "you may end up with topN results with higher docIds than
  expected, because the search early terminates before docs with same score and lower doc ids are
  seen" (fixed for 10.0 by encoding the doc id). [V S21]
- Our kernel: results are ordered by (score descending, host id ascending), `TopK::push` uses the
  same order, and pruning is strict (`ub * (1 + 1e-5) < threshold`), so a block that could hold a
  tie is never skipped. [V lib.rs:529-533, 1192-1224] The id is the host's u64 and survives merges
  ("ids outlive merges, row numbers don't", lib.rs:258).
- A row's score does not depend on which segment or shard holds it: `score()` uses only the term's
  idf, the stored tf, the row length and three f32 constants derived from (k1, b, avgdl), and a
  row's term scores are added in plan-term order (`for t in ts`, lib.rs:535). [V lib.rs:378-385,
  103-109]
- The one non-deterministic operation is the logarithm in `Stats::idf` (lib.rs:113). Rust's
  documentation for `f64::ln`: "The precision of this function is non-deterministic. This means it
  varies by platform, Rust version, and can even differ within the same execution from one
  invocation to the next." [V S22; I read the `ln` entry only] The f64 result is cast to f32, so a
  one-ulp difference changes the idf only when it straddles an f32 rounding boundary (about one in
  2^29 per term, my arithmetic), which is rare enough to pass every test and still break a
  "bit-identical" guarantee between an x86 primary and an ARM replica.

### 2.3 Threshold sharing: inside a node and across shards

Inside one process or one Postgres backend group:

- Lucene (LUCENE-8992, 2019): a `LongAccumulator` holds the maximum of the slices' minimum
  competitive scores; collectors check it "every 1024 documents". Hit counts stopped being
  reproducible across runs ("can report different total hits depending on which segments execute
  faster"); the top hits stay exact. [V S23]
- ParadeDB: `(score, segment_ord)` packed into an `AtomicU64` in dynamic shared memory, updated by
  compare-and-swap from Tantivy's collector; a spinlock variant for non-score sort keys.
  [V `_ext/paradedb/index_read/src/postgres/shared_threshold.rs`,
  `_ext/tantivy/src/collector/top_score_collector.rs:754-786`]
- Our kernel: `search` loops over segments with one `TopK`, so "the k-th score carries over, so
  later segments prune more" (lib.rs:767-768). Sequential, one thread.

Across shards:

- Elasticsearch shares a bound only for field sorts: since 7.6 shards are pre-sorted by the
  min/max of the primary sort field, since 7.7 the query phase rewrites a shard request to
  match-none "if the bottom sort value computed in prior shards is better than all values in the
  shard". Merging the bottom documents of 100,000 shards one by one took 21 ms in the author's
  microbenchmark. It only applies when total hits need not be exact. [V S24, S25] For `_score`
  there is no per-shard maximum to compare against, so nothing is shared. [L]
- `can_match` (pre-filter) runs by default when a request targets more than 128 shards, a
  read-only index, or sorts on an indexed field; it skips shards whose rewritten query cannot
  match (range filters against shard min/max). [V S2, S26]
- Kim, Callan, Culpepper, Moffat (ECIR 2016), ClueWeb09-B, 100 shards, k = 1000: WAND evaluates
  0.34 to 0.36 of the postings on random shards with private heaps (micro-average). Passing one
  heap and threshold from shard to shard: "Sharing the dynamic pruning thresholds has a large
  effect on the efficiency"; they propose a hybrid, "When a second wave of shards is activated,
  passing the maximum heap-entry threshold attained by the first-wave process would reduce the
  computational cost." Separate heaps give lower latency, a shared heap higher throughput. [V S27]
- Kane and Tompa (SIGIR 2018): BMW on GOV2 takes 5.29 ms at k = 10 and 17.03 ms at k = 1000
  (ClueWeb09b: 21.69 and 65.65), so "reranking systems with multiple partitions should use smaller
  k values in the partitions and ensure rank-safe results by revisiting a partition for more
  results as needed"; per-list k-th scores "could be calculated globally" for a partitioned index,
  "giving higher values". [V S28]
- Rojas, Gil-Costa, Marin (ICCS 2013): each of P nodes returns top-K/P + alpha with alpha set per
  query. [V abstract only, S29]

### 2.4 Distributed top-k literature: what transfers

- TPUT (Cao and Wang, PODC 2004) solves a different problem: an object's score is the sum of
  partial values held on m nodes. Three round trips: (1) every node sends its top k, the manager's
  k-th partial sum tau1 is a lower bound; (2) nodes send everything above tau1/m; (3) exact values
  for the surviving candidates. It "terminates in three round-trips regardless of data input" and
  cut traffic "by one to two orders of magnitude" against the Threshold Algorithm, which needed 4
  to 34 round trips on their traces. [V S30] KLEE and the Threshold Algorithm itself (Fagin, Lotem,
  Naor) are in the same family. [L, not re-read]
- Our case is horizontal: each row lives on one shard and its full score is computable there, given
  global statistics. Exactness needs no multi-round protocol: every shard's top k, merged, is the
  global top k. What transfers is the structure of the argument: (a) any k real scores give a
  lower bound on the k-th best; (b) each source can state an upper bound on everything it has not
  returned; (c) the answer is proven exact when every source's residual bound is below the k-th
  merged score. Block-max pruning gives (b) for free: the kernel pops blocks in descending bound
  order, so the bound of the block at which it stopped bounds every unreturned row
  (lib.rs:527-533). This is the Threshold Algorithm with one sorted stream per shard. [L, my
  mapping]
- How many of the global top k come from one of S random shards is Binomial(k, 1/S). For k = 10,
  S = 8 (my arithmetic): P(0) = 26.3%, P(>=4) = 2.75%, P(>=5) = 0.44%, P(>=6) = 0.05%. Asking each
  shard for 5 instead of 10 needs a revisit for at most about 3.5% of queries (union bound over 8
  shards); asking for 4, about 22%; asking for 3, most queries. With cost growing as k^c, c = 0.16
  to 0.32 for BMW (`bench-method.md` 2.7), 5 instead of 10 saves 10 to 20% per shard. For k = 1000,
  S = 8: mean 125, standard deviation 10.5, so 167 per shard covers four sigma and saves about
  (0.167)^0.25 = 36%.

### 2.5 CPU and latency of S shards when cost grows as N^a (my arithmetic)

Single index: W = c N^a. S independent shards of N/S rows: total CPU = S^(1-a) W, per-shard latency
= S^(-a) W. Exponents a for top-10 from Gallagher, Mackenzie, Moffat (BMW 0.62 to 0.86, MaxScore
0.75 to 0.98) and turbopuffer (0.44 to 0.92), both read by the bench-method agent.

| S | CPU factor, a = 0.62 | a = 0.75 | a = 0.86 | a = 1.0 | latency factor at a = 0.75 |
|---|---|---|---|---|---|
| 2 | 1.30 | 1.19 | 1.10 | 1.00 | 0.59 |
| 4 | 1.69 | 1.41 | 1.21 | 1.00 | 0.35 |
| 8 | 2.20 | 1.68 | 1.34 | 1.00 | 0.21 |
| 16 | 2.87 | 2.00 | 1.47 | 1.00 | 0.125 |
| 32 | 3.73 | 2.38 | 1.62 | 1.00 | 0.074 |
| 64 | 4.86 | 2.83 | 1.79 | 1.00 | 0.044 |

Readings:

- The overhead is the price of each shard converging to its own k-th score (the 1 - kS/N quantile
  of the score distribution) instead of the global one (1 - k/N). A shard that prunes with the
  global threshold from the start does the single-index work for its rows, so perfect sharing
  brings every column back to about 1.0. That is the ceiling for any threshold-sharing scheme and
  it can be measured with an oracle (E2).
- Our OR path today walks every block entry of every term (`or_blocks`, lib.rs:455-480): a = 1,
  factor 1.0. The better single-index pruning gets (superblock directory, essential lists in
  `pruning.md`), the more sharding costs and the more a shared threshold is worth. Decide the API
  now, build sharing when the measured factor exceeds about 1.2.
- Fixed costs are also multiplied by S: one statement, one plan (TIN "plans in about 0.55 ms over
  39 buffers" [L, `tin.md` 2.2]) and one lexicon lookup per term per shard.
- A statistics round trip doubles the fan-out. With independent shard latencies the chance that
  some call exceeds the shard p99 is 1 - 0.99^S = 7.7% for 8 shards and 1 - 0.99^(2S) = 14.9% with
  a DFS phase (formula from `bench-method.md` 2.7).

### 2.6 Tail latency in scatter-gather

- Elasticsearch defaults: adaptive replica selection since 7.0 (an adaptation of C3; with one
  node artificially loaded, p99 fell from 6,181 to 2,434 ms and throughput rose from 41 to 88
  queries/s); `max_concurrent_shard_requests` 5 per node; `allow_partial_search_results` true; no
  shard timeout by default. [V S2, S31, S32] Quickwit's Elasticsearch-compatible API also defaults
  `allow_partial_search_results` to true. [V S33]
- A partial result in these systems is a flag (`timed_out`, failed shard counts); nothing says how
  wrong the returned top k can be. [L]
- Neki: at least two replicas per production shard; for reads the router chooses a replica "again
  for each statement"; replicas within 30 s of lag preferred, above 15 minutes excluded; "the
  combined result can reflect slightly different points in time" because there is no cross-shard
  snapshot. [V S34]
- Dean and Barroso's hedged requests and the tail formula are in `bench-method.md` 2.7.

### 2.7 Intra-query parallelism inside Postgres

- Mechanisms exist for both paths: index AM callbacks `amestimateparallelscan`,
  `aminitparallelscan`, `amparallelrescan`, and custom-scan callbacks for estimating, initializing
  and re-initializing the DSM segment and initializing workers. ParadeDB implements both: the
  leader publishes the serialized query and the segment list in DSM, workers and leader check
  segments out of a shared pool, and a rescan may only reset the queue in the re-initialize
  callback (their issue 5024: resetting it elsewhere made "already-claimed segments get scanned
  twice"). [V `_ext/paradedb/index_read/src/postgres/parallel.rs`,
  `basescan/src/postgres/customscan/basescan/parallel.rs`]
- TIN: "a query can use one parallel worker per segment", segments are fixed at build ("one per
  core by default"), capped by `max_parallel_workers_per_gather` and `max_parallel_workers`; its
  cost model prices plans with the standard cost settings including `parallel_setup_cost`. [V S17]
  The public benchmark sets `max_parallel_workers = 8`, `max_parallel_workers_per_gather = 2`
  [V via `tin.md` 2.8].
- ParadeDB's decision tree starts with: "Prunable short-circuit -> serial only. Block-WAND keeps
  primarily score-DESC ordered top-k sublinear (#4664), so workers would only add overhead." Other
  shapes use a cost test (`work > (parallel_setup_cost + transfer) / (1 - 1/divisor)`) or a row
  heuristic with a minimum of rows per worker ("~300K default"). Default segment target:
  `max(4, max_parallel_workers_per_gather)`. [V `basescan/.../cost.rs:384-413`,
  `planner/src/postgres/customscan/parallel.rs:75-105, 230-275`,
  `docs/operate/performance-tuning/reads.mdx:113`]
- What a worker costs: "Launching one worker and shutting it down again took 4 to 5 ms"; the
  default `parallel_setup_cost = 1000` made a filtered count go parallel at about 11 ms of serial
  time; on a two-core machine the default two-worker plan gave 72-77 tps with one client against
  65-72 serial, and 77-79 tps with two clients against 140-147 serial. Tom Lane (2025): default
  costs are "over-optimistic and allow us to choose PQ when we shouldn't". [V S35] A Citus Con 2023
  talk on Postgres parallelism: starting a worker "might take a few milliseconds" on typical
  Linux, and Postgres has no thread or worker pool. [V for the statements, L that the speaker is
  Thomas Munro; S36]
- Web search evidence (Bing, Jeon et al., SIGIR 2014, 12 cores / 24 threads, top-4): fixed 3-way
  parallelism for every query raised CPU utilization from 28% to 58% at 400 QPS; predicting long
  queries (over 80 ms) and parallelizing only those touched 3.71% of queries, raised CPU from 28%
  to 33%, and held p99 at 100 ms instead of 200 ms up to 750 QPS; "at extremely high load (>800
  QPS), sequential execution has lower response time ... as there is no free core available".
  [V S37]
- Lucene 10: "Search concurrency is now decoupled from the index geometry" (any number of threads
  regardless of segment count). [V S38]

What this means for 8 clients on 8 vCPUs (TIN's protocol) [L, my analysis]: TIN's vCPU time per
query is 9.5 ms (conjunction), 15.6 ms (phrase), 33.9 ms (disjunction) with a p99 of 57 to 132 ms
(`tin.md` 2.10). Two workers cost about 9 to 10 ms to launch, the size of a whole average query.
Throughput cannot rise because there is no idle core; it falls by the launch cost times the
fraction of queries parallelized. A heavy query that gets two workers while seven other backends
run gets 3 of 10 runnable processes on 8 vCPUs, about 2.4 vCPU-equivalents, so its latency falls
by about 2.2x if the work splits evenly, while the others run 20% slower for that interval. If only
the heaviest 2 to 4% of queries are parallelized the throughput cost is 0.02 to 0.04 x 10 ms per
query, under 2% of mean CPU, and the p99 of those queries roughly halves. This is the Bing result
transplanted; it stands or falls with the predictor and must be measured (E4).

### 2.8 Index larger than shared_buffers or RAM

Postgres I/O facts:

- Postgres 18 AIO: "supported in PostgreSQL 18 include sequential scans, bitmap heap scans, and
  vacuum". Andres Freund: "plain index scans do not yet use AIO"; with direct I/O "if you ever have
  an index scan, it will be a lot slower than before"; AIO in 18 is reads only. [V S39, S40]
- Index prefetching (commitfest 4351, `amgetbatch`): status "PG20-3 ... Needs review" on
  2026-11-19; "Patches implementing index prefetching almost made it into Postgres 19"; it
  "prefetches table/heap blocks (not index blocks) using read stream"; speedups on uncached range
  scans of 2.6x to 33x. So even when it lands, reading an AM's own pages ahead stays the AM's job.
  [V S41, S42, S43]
- Read streams (`read_stream_begin_relation(flags, strategy, rel, forknum, callback, ...)`): a
  callback returns block numbers; the stream forms reads "of up to io_combine_limit", with a
  look-ahead distance that starts at one block ("When no I/O is necessary, there is no benefit in
  looking ahead more than one block. This is the default initial assumption") and grows when it
  has to wait for I/O. Core uses it on index relations in btree, GiST and SP-GiST vacuum
  (`oltp.md` 2.2). [V S44]
- Extension experience, pgvector: Thomas Munro's 2024 prototype "clearly speeds up cold HNSW
  searches to a degree controlled by effective_io_concurrency" but had to create and destroy
  streams in a loop because a reset loses the look-ahead distance. pgvector's own branch showed "a
  significant regression in performance with io_method = worker (the default for Postgres 18) on
  Linux when the data doesn't fit into shared buffers, and no difference" elsewhere (2025-10);
  "good results with Postgres 19 beta 1" when cold (2026-06); "better results prefetching buffers
  directly" (2026-09); merged 2026-10-24. [V S45, S46]
- TIN: "TIN reads index pages as sequentially as it can and returns matching rows in heap order
  within each segment"; "When [effective_io_concurrency] is positive, TIN issues readahead hints
  for some index reads. Keep it positive when the index is read from disk and 0 when the index fits
  in shared_buffers", where "the hints are pure overhead"; "Every read that misses the cache pays
  network latency, and a search over a cold index is many such reads." [V S17]
- ParadeDB issues `PrefetchBuffer` only for heap fetches and has no read-stream use.
  [V grep of `_ext/paradedb`, `index_read/src/postgres/heap.rs:2020`]

Device and library numbers:

- i7i.8xlarge instance store: 2 x 3,750 GB NVMe, 1,200,000 random read IOPS and 660,000 write IOPS
  (4 KiB, at queue-depth saturation); EBS on the same instance: 40,000 IOPS (16 KiB), 1,250 MB/s.
  [V S47]
- Lucene 10 `IndexInput#prefetch` (`madvise(MADV_WILLNEED)` under mmap): three 16-byte terms
  dictionary reads from a file that does not fit the page cache: P50 226 us sequential, 103 us
  prefetched (NIOFS), 220 to 87 us (mmap); when cached, prefetching added about 10 us per lookup
  with NIOFS and about 1 us with mmap. A 3-term disjunction over a 50 GB dictionary with 28 GB of
  page cache: P50 286 to 148 us, P99 532 to 368 us. So one cold NVMe read is about 75 to 100 us and
  the gain is the I/O depth. [V S48, S49, S50]
- mmap out of core (Crotty, Leis, Pavlo, CIDR 2022): random reads matched `fio` (about 900K
  reads/s) until the page cache filled after 27 s, dropped to near zero for about 5 s and
  recovered to about half; sequential scans over 10 SSDs were about 20x below `fio`; causes: page
  table contention, single-threaded eviction, TLB shootdowns. [L: the authors' page plus a
  section-referenced reading of the paper, S51] Our `Index::open` maps the file (lib.rs:620-625),
  which is right for analytics hosts with the index in memory and wrong as the only path for a
  larger-than-memory index.

The 32 GB launch protocol (the only public run where the index did not fit) [arithmetic on V
inputs]: index 50.7 GB, `shared_buffers` 24 GB, container 32 GB, so at most about 30 GB of index
(59%) can be in memory, less whatever the 85 GB heap takes. TIN ran 199 QPS at 65 MB per query,
i.e. 12.9 GB/s of logical page accesses. Eight backends doing synchronous 8 KB reads at 100 us can
read at most 8 x 10,000 x 8 KB = 640 MB/s, 5% of that. So at least 95% of TIN's page accesses were
cache hits, or its readahead hints kept many reads in flight; the hot set fitted. PlanetScale
reports only logical MB per query (`idx_blks_read + idx_blks_hit`, `tin.md` 2.4); nobody has
published physical bytes read per query. [L]

Our layout at 150M rows (my arithmetic from lib.rs; block = 64 rows, 2,343,750 blocks). A term
present in a fraction p of rows under random order touches a fraction 1 - (1 - p)^64 of blocks.
The OR accumulation reads 5 bytes per single (`s_rows`, `s_ub`) and 13 per multi (`m_blocks`,
`m_masks`, `m_ub`):

| p | blocks touched | singles | multis | bytes read before scoring | 8 KB pages |
|---|---|---|---|---|---|
| 10% | 99.9% | ~0 | 2.34M | 30.5 MB | 3,720 |
| 1% | 47.4% | 0.80M | 0.32M | 8.1 MB | 990 |
| 0.1% | 6.2% | 0.14M | 4.5K | 0.76 MB | 93 |

A disjunction with three terms above 10% reads about 90 MB before scoring a row, against TIN's
3,968 pages (31 MB) per disjunction in default mode and 106 MB with full scoring (`tin.md` 2.9).
Pinning 11,000 buffers at about 2,000 cycles each ([L], `tin.md` 2.10) is 7 ms at 3.2 GHz on top
of the work. Cold and sequential in 128 kB combined reads (the `io_combine_limit` default [L])
that is about 700 reads, 70 ms at depth 1 and 4 to 5 ms at depth 16; as random 8 KB reads it would
be over a second. The 10% figure is an assumption about the query log: Stack Exchange queries are
runs of consecutive words with no stopword removal (`tin.md` 2.8), so several such terms per query
is the normal case [U]. Two consequences:
contiguous per-term ranges are worth protecting, and the coarse bound directory (`tin.md` Idea 2,
`pruning.md`) is an I/O requirement as much as a CPU one.

Term lookup (my arithmetic for a 4M-term lexicon, 22 probes): a binary search over `lex_off` and
`lex_bytes` (lib.rs:285-296) touches two pages per probe, 44 page accesses per lookup, of which
about 24 are distinct (the last ten probes stay inside one page of each array); the upper ten
levels are about 2,000 distinct pages (16 MB) per segment that must stay hot. With 30 segments at
150M rows and 5 terms that is 6,600 page accesses per query for lookups alone, and it is where a
statistics phase would spend its time. The dictionary agent owns the fix (a sparse top level,
`oltp.md` 3.7); it is a precondition for cheap DFS.

### 2.9 Physical replicas and WAL

- TIN: "Changes to a TIN index are written to WAL under the same rule as built-in indexes"; "The
  last phase of an index build writes the whole index to WAL" (an "end-of-build WAL pass" that
  draws workers from `max_worker_processes`); `wal_compression = lz4 | zstd` recommended;
  `hot_standby_feedback = on` on every replica, otherwise queries overlapping maintenance are
  cancelled with SQLSTATE 40001 more often; "Results on a replica are always exact." [V S17, S16]
- ParadeDB: WAL shipping gives physical consistency only if multi-buffer structures change
  atomically, because "Postgres locks are not replayed on replica servers": the segment list is a
  copy-on-write linked list with an atomic head swap. Logical consistency needs
  `hot_standby_feedback` plus a replication slot, because "compaction can happen many times per
  minute, even per second". The community build refuses standbys ("replicas are not supported on
  community and require paradedb enterprise"). [V S52, S53,
  `_ext/paradedb/storage/src/postgres/storage/custom_rmgr.rs:34`]
- Neki: physical replication per shard; "WAL can be durable on a replica before that replica has
  replayed the change". [V S34]
- Replay speed: "WAL replay is one process doing one thing at a time" through Postgres 18. One
  measurement: 70 GB of pgbench WAL replayed in 372 s (188 MB/s). A third-party kit on a laptop
  class NVMe reports a replay ceiling of 195 MB/s (165 to 247) for insert WAL with the startup
  process at 90% of a core. With full-page images replay needs no reads ("the image replaces the
  page"); one test replayed 2.9 GB of FPI-heavy WAL in 45 s on a 2-vCPU VM (64 MB/s) once
  prefetching removed the I/O waits. [V S54, S55; L for the kit, S56]
- Arithmetic: a 50.7 GB index logged as page images is at least 50.7 GB of WAL before compression:
  4.4 minutes of replay at 190 MB/s, 13 minutes at 64 MB/s, during which the replica serves stale
  data. A merge that writes a 2 GB segment (TIN's `max_merged_segment_size` default) is a 10 to
  31 s replay burst. Steady updates are small by comparison: the `oltp.md` 3.7 model gives 1.8 to
  3.2 KB of WAL per update, 3 MB/s at 1,000 updates/s. So replica lag is governed by merge and
  build bursts, not by the update rate. [L]
- Default `max_standby_streaming_delay` is 30 s and `hot_standby_feedback` is off. [L, not re-read
  today]

### 2.10 Local facts about our kernel that matter here

All [V] from `/Volumes/ExternalData/repos/bitbm25/src`.

- `prepare` (lib.rs:887-921) looks every plan term up in every segment, sums df over segments,
  builds one `Stats` from summed rows and total length, and derives a per-segment `Stats` whose
  only difference is the bound scale `max(1, avgdl_all / avgdl_seg)`. Scores never use
  segment-local statistics. Multi-segment search is therefore already "exact across segments"; a
  shard is a segment set whose statistics were summed somewhere else.
- Statistics include left-out (deleted or filtered) rows (lib.rs:905-908), like Lucene, Tantivy
  and TIN.
- `prepare` returns "nothing can match" when all df are zero or, for AND, any df is zero. With
  external statistics that decision must stay local to the shard (presence in this shard), while
  idf uses the global df.
- `Stats::idf(df)` is `ln(1 + (n - df + 0.5) / (df + 0.5))`: positive only while df < n + 0.5. The
  block heap orders bounds by their bit patterns, "bounds are non-negative, so their bit patterns
  sort like their values" (lib.rs:522-526). Inconsistent external statistics (df > rows, for
  example a stale row count with a fresh df) would produce a negative idf and silently wrong
  pruning. This is a trust boundary.
- The analyzer "isn't stored in the file: pass the one the index was built with" (lib.rs:1265).
  Segments check that k1 and b agree (lib.rs:890); nothing checks that two shards tokenized alike.
- `Cursor` (lib.rs:773-806) restarts top-k with k doubled when the host needs more rows; there is
  no "continue after (score, id)" and no score floor.
- A trick that needs no kernel change: `top_k(&[(s0, ALL), .., (sj, &[]), .., (s7, ALL)], q, k)`
  with all-ones exclusion bitsets for the other shards returns shard j's top k under global
  statistics, because excluded rows still count toward statistics. It walks all eight shards'
  postings, so it is a correctness harness only.

---

## 3. The kernel API this needs (deliverable b)

Smallest surface I can defend; about 40 lines of change in `prepare`, `TopK` and `search_into`.

```rust
/// Statistics a query is scored with. Additive: sum rows, total_len and df over shards.
pub struct QueryStats {
    pub rows: u64,
    pub total_len: u64,
    pub df: Vec<u64>,        // one per Query::positive_terms(), in that order
    pub analyzer: u64,       // fingerprint; shards with a different one are refused
}
pub fn stats(segs: &[SegView], q: &Query) -> io::Result<QueryStats>;

/// What a shard scores with: QueryStats with the idf of each term fixed as f32 bits by whoever
/// summed them, so no shard ever calls ln.
pub struct Weights { /* rows, total_len, idf: Vec<f32> */ }
impl Weights { pub fn new(sum: &QueryStats, p: Params) -> io::Result<Weights>; } // validates

pub struct Hits {
    pub hits: Vec<(u64, f32)>,   // (score desc, id asc)
    pub residual: f32,           // every row not returned scores <= this; NEG_INFINITY if none left
}
pub fn top_k_with(
    segs: &[SegView], q: &Query, k: usize, w: &Weights,
    floor: Option<(f32, u64)>,   // return only rows ranked strictly better than this (score, id)
    budget: Option<u64>,         // stop after this many scored blocks; residual says what is left
) -> io::Result<Hits>;
```

Rules that make the merged list bit-identical to one node:

1. **One set of numbers.** `Weights::new` is called once per query (coordinator, or the single
   node); every shard receives the same f32 idf bits and the same (rows, total_len). c0 and c1 are
   IEEE divisions and multiplications and need no special care.
2. **Validation at the boundary.** Reject `df[i] > rows`, `rows == 0`, `total_len == 0`, a df
   vector of the wrong length, mismatched k1/b, a mismatched analyzer fingerprint. One check in
   `Weights::new` covers every caller.
3. **Total order.** Results are ordered by (score descending, id ascending) everywhere; ids must be
   unique across shards. Pruning stays strict, so ties are never dropped. With ctid-derived ids
   the order among exactly tied rows is physical and differs between deployments; a host that
   wants deployment-independent ties passes a logical key as the id.
4. **Per-shard k.** k per shard is always sufficient. Fewer (k' = k/S plus slack) is safe with a
   check: a shard that returned k' hits whose worst is still better than the merged k-th may hold
   more and is asked again with `floor` = merged k-th. Deep pages use keyset continuation, not
   offset + k (the same advice Neki gives for ordinary columns, S12); that needs the mirror
   parameter `after: (f32, u64)`, which also replaces the `Cursor`'s restart-with-2k.
5. **Statistics are a definition, not a snapshot.** The result is the exact top k of BM25 under
   the supplied numbers over the rows each shard can see. Bounds are safe for any valid numbers
   (idf is applied at query time; the average-length scale uses the supplied average). Nothing
   requires phase 1 and phase 2 to see the same manifest.
6. **Local skip, global weight.** A shard with no row for a term skips it; the idf still comes from
   the global df.

`floor` has a second customer: `WHERE score > x` is a benchmarked query shape (ParadeDB's Hacker
News set: "count, term AND score > 10", 777 vs 78 QPS against TIN, `tin.md` 2.9 table D).

SQL shape for sharded hosts [U]: `bm25_stats(index, query) -> (rows, total_len, df[])` as a
set-returning function, summed with an ordinary cross-shard aggregate, then
`SELECT id, score ... WHERE body @@@ bm25(query, stats => $1) ORDER BY score DESC, id LIMIT k`
(PgDog needs both sort columns in the select list). Every router in 2.1 already pushes that down
and merges. The untested part is making a router scatter the statistics call: routers route by
table, so the call has to reference the sharded table or use a per-router mechanism. For
partitioned tables on one node the custom scan should search all partitions as one collection
inside one backend and carry the threshold from partition to partition, instead of leaving it to
MergeAppend over independent scans.

---

## 4. Ideas for our kernel (ranked by expected value)

### Idea 1. Statistics as an explicit, additive, validated query input, with a total result order

**Mechanism.** Section 3: `stats()`, `Weights` built once (idf as bits), `top_k_with`, validation,
analyzer fingerprint, (score, id) order. No new data in the segment format.

**Expected gain.** A claim neither competitor makes: exact BM25 across partitions and shards,
identical to one index, where TIN documents the opposite. Replica-invariant and hedge-safe
results (any copy returns the same bits for the same rows), which Elasticsearch documents as
impossible without pinning a user to a copy. Cost: one cheap round trip (or none, Idea 5).

**Smallest experiment (E1).** Existing Wikipedia corpus, a 1M-document prefix to stay small.
Build one index and 8 shard indexes with the same global ids, shards by `id % 8` and, separately,
by contiguous id ranges. For the 302 benchmark queries as OR and AND, k in {10, 100, 1000}:
(a) per-shard top k under global statistics via the all-ones exclusion trick of 2.10, merged by
(score desc, id asc), compared to the single index on ids and on `f32::to_bits` of scores: must be
identical for every query; (b) per-shard top k under local statistics, merged by score: report
overlap@10 with the exact list for hash shards and for range shards, and the fraction of queries
whose top 10 changes. (b) is the number that says what TIN's partitions, ParadeDB on Citus and
Elasticsearch's default give up. Also report how often the k-th and (k+1)-th scores tie exactly.
No kernel change; a Rust test of about 60 lines.

**Extrapolation.** Exactness is an invariant, not a measurement: it holds at any N and S once the
test passes on adversarial inputs (shards with very different average lengths, a term absent from
some shards, ties across shards, empty shards). The cost of phase 1 is terms x segments lookups
and scales with the dictionary design, not with N.

**Risks / hostile reviewer.** "Statistics include dead rows, so a sharded and an unsharded
deployment never have the same numbers": true; the claim is identical results for identical
supplied statistics and visible rows, and it must be worded that way. "There is no cross-shard
snapshot": true (Neki says so); each shard answers for its own snapshot. "An x86 node and a
Graviton node will disagree in the last bit": not if idf travels as bits, and the test must run
the shard side under a different libm (Linux container) to prove it.

### Idea 2. Out-of-core discipline: page census, logical and physical MB per query, read-ahead over contiguous ranges, bound-first reads

**Mechanism.** (a) Make "distinct pages touched per query, by section" a tracked number, next to
PlanetScale's logical MB per query, and add the number nobody publishes: physical bytes read per
query at a given cache size. (b) Keep each term's entries in contiguous ranges inside each section
and write sections contiguously at build, so that a query's reads are a short list of block ranges
known right after the lexicon lookup. (c) In Postgres, feed those ranges to a read stream (or
`PrefetchBuffer` per range if streams misbehave on the deployed version; pgvector needed both
attempts); in mmap hosts call `madvise(WILLNEED)` on the ranges of all terms before touching any
(Lucene 10's pattern). Adaptive by construction: a read stream looks one block ahead until it
waits on I/O. (d) Read the coarse bound directory first and block entries only for surviving
superblocks, so bytes follow work.

**Expected gain.** Cold or out-of-RAM queries go from (pages x 100 us) to (pages x 100 us /
depth): up to about 10x at depth 16 for the I/O part, and syscalls fall 16x with 128 kB combining.
With (d), the 30 MB per dense term of 2.8 becomes a few pages of directory plus the visited
superblocks. Without (d) we read more than TIN's full-scoring mode at 150M rows.

**Smallest experiment (E3).** Linux VM (colima), index file on the VM's own disk, no kernel
change: a Rust example of about 100 lines that creates the mapping itself and hands it to
`Index::from_bytes`, so it can advise and inspect it. Census: for each query, evict the file
with `posix_fadvise(DONTNEED)` while it is unmapped (per file, so other agents' containers keep
their caches; do not use `drop_caches`), map it with `MADV_RANDOM` (no readahead, so residency
equals pages touched), run the query, then `mincore()` the mapping and count resident pages per
section using the header's section table (offset 56, 24 bytes per section, lib.rs:266-271).
Outputs: pages and MB per query per section, by query type; the union over the query log as a
fraction of the file (the hot set). Then steady state: container memory capped at 0.63x and 1.26x
the index size (`bench-method.md` 3.8), 2,000 queries, report `/proc/self/io` `read_bytes` per
query and major faults per query for default readahead, `MADV_RANDOM`, and `MADV_WILLNEED` on
each term's ranges (the ranges need a small accessor, or are approximated by a first cold pass).

**Extrapolation.** Page counts are deterministic functions of block entries, which are linear in
N for terms above about 5% and follow 1 - (1 - p)^64 below. Predict 150M from the census at two
or three corpus sizes and check the prediction against the table in 2.8. Physical bytes per query
at cache ratio 0.63 transfer as a ratio; milliseconds do not (the VM disk is virtual), so convert
with device numbers: 100 us per NVMe read, 1.2M IOPS ceiling on i7i.8xlarge, 40,000 IOPS on EBS.

**Risks.** 4 KB pages in the census against Postgres's 8 KB (report both by pairing pages);
`mincore` sees fault-around unless `MADV_RANDOM` is set; mmap behaviour is not shared-buffer
behaviour (pins, double buffering), so the Postgres host needs its own `pg_stat_io` numbers later.

### Idea 3. Residual-bound certificates and a floor: budgeted two-wave shard search with exactness proven at the coordinator

**Mechanism.** Every shard answer carries `residual`, the bound of the best block it did not
score. The coordinator merges, takes theta = the k-th merged (score, id), and knows the answer is
exact as soon as every shard's residual is below theta. Wave 1: all shards run with a small
budget (blocks scored) or a small k'. Shards whose residual is already below theta are done;
only the others get wave 2 with `floor = theta`, which starts them at the global threshold instead
of their own. A shard that is slow or lost can be dropped without losing exactness if its last
reported residual is below theta; otherwise the response says exactly how wrong it can be ("rows
from shard j may be missing; none scores above U"). This is the Threshold Algorithm with one
stream per shard, Kim et al.'s second wave, and Kane and Tompa's revisit rule, stated with a
tie-safe order.

**Expected gain.** Removes most of the S^(1-a) CPU factor of 2.5 for heavy queries (the ones that
set p99) at the price of one more round trip for a minority of shards; turns "partial results" from
a flag into a bound. Zero gain today (a = 1), and zero for cheap queries, which finish in wave 1.

**Smallest experiment (E2).** Needs the `top_k_with` patch on a scratch branch. Same shards as E1,
S in {2, 4, 8, 16}. Deterministic work counters (block entries walked, blocks scored, rows scored)
and CPU time for: A one index; B S segments in one call (carried threshold); C S independent calls
with global statistics; D as C with `floor` = the true global k-th (oracle: the ceiling of any
sharing scheme); E wave 1 with k' = 5 then wave 2 where needed. Report C/A (fit log(C/A)/log(S)
= 1 - a), D/A, E/A, and the fraction of shards needing wave 2 against the binomial prediction of
2.4. Kill rule: if D/A is within 10% of C/A at S = 8, sharing a threshold across nodes buys
nothing for this engine and only `residual` (for partial-result bounds) is kept.

**Extrapolation.** The exponent fitted over S at fixed N is the same exponent as over N at fixed
S if the data collapse of `bench-method.md` 2.7 holds; the predicted factor at 150M is S^(1-a)
with a measured on the pruning code that exists then. Rerun after each pruning change.

**Risks.** Eight shards on one laptop measure work, not stragglers; a wave is a statement, a plan
and a network hop in Postgres (about 1 ms [U]); routers will not run two waves by themselves, so
this needs a coordinator-side function or an application library.

### Idea 4. Cost-gated parallel segments with one atomic threshold; serial by default

**Mechanism.** The unit of parallel work is the segment (later a block range, `olap.md` P4), the
prepared query is immutable and shared (`olap.md` P3), each worker keeps a private heap and,
once that heap holds k rows, publishes its k-th score with `AtomicU32::fetch_max` on the f32 bits
(valid because scores are non-negative, the same property the block heap uses; a full private
heap makes the value a lower bound on the global k-th score). Workers prune strictly below the shared
value, so every worker returns a superset of its share of the global top k and the leader's merge
by (score, id) is deterministic whatever the timing; no (score, doc) encoding is needed, which is
where Lucene had its bug. The gate: `prepare` exports the query's block-entry count (the OR cost
is linear in it), and the host plans a parallel path only above a threshold of predicted work
that is several times the worker launch cost (4 to 5 ms each).

**Expected gain.** Mean and QPS: none, slightly negative. p99: about 2x lower for the gated
queries if cores are available, and still about 2x with 8 busy clients at under 2% throughput
cost if the gate admits 2 to 4% of queries (analysis in 2.7). Ungated, expect the 2-core result:
half the throughput.

**Smallest experiment (E4).** Rust thread harness on the kernel, no Postgres: 8 closed-loop client
threads; queries above a predicted-cost cutoff run on 3 threads over disjoint segment sets with the
shared atomic. Report p50, p99 and QPS for serial, parallelize-all and gated, plus work counters
(which are machine-independent; the M4's mixed cores make the timings indicative only,
`bench-method.md` 2.5). Add the launch cost analytically, then measure it in the Postgres host.
Kill rule: if gated p99 does not improve by at least 25% at equal QPS within noise, ship serial
only, as ParadeDB does for prunable top-k.

**Extrapolation.** The gate threshold scales with launch cost over per-entry cost on the target
CPU; the fraction of queries above it comes from the query log's block-entry distribution, which
scales linearly in N for dense terms. At 150M the heavy tail is heavier, so the gated share grows.

**Risks.** A cost predictor that ignores pruning overestimates; worker availability is not
guaranteed (`Workers Launched: 0`); TIN already parallelizes per segment, so this is parity.

### Idea 5. Statistics epochs: one round trip, and table-wide statistics under partition pruning

**Mechanism.** The coordinator (or the backend, for partitioned tables) caches `(rows, total_len)`
and per-term df under an epoch number, exactly Solr's `LRUStatsCache` and Vespa's global
significance model; queries carry the epoch's numbers; a miss falls back to phase 1. Because the
result is defined by the supplied numbers (section 3 rule 5), every shard and replica stays
mutually consistent under a stale epoch; only the distance to "current" statistics grows, and
that distance already exists in every Postgres engine through dead rows. For partitioned tables
this also fixes the meaning of scores under partition pruning: statistics are table-wide, so a
row's score does not depend on which partitions the WHERE clause removed.

**Expected gain.** Halves the fan-out (tail exposure 14.9% back to 7.7% at 8 shards, 2.5) and
removes terms x partitions lexicon lookups per query: with 100 daily partitions and 5 terms that
is 500 lookups, 22,000 page accesses at today's 44 per lookup (2.8).

**Smallest experiment.** Offline, on the 1M prefix: compute statistics from the first x% of
documents, x in {50, 80, 90, 95, 99, 99.9}, score the whole corpus with them, report overlap@10
with fresh statistics and the fraction of queries whose order changes. That gives a staleness
budget (how many percent of growth before an epoch must be refreshed).

**Extrapolation.** Under random arrival df/N and average length are stable, so the budget is a
property of the corpus drift, not of N; time-ordered corpora (Stack Exchange) need their own
curve.

**Risks.** "Exact" now means "exact under statistics as of epoch e", which must be printed with
the result or kept opt-in; default stays two-phase.

### Idea 6. A WAL budget for merges and builds

**Mechanism.** Treat replay speed as a capacity: cap merge output per unit time below the
replica's replay ceiling (a setting, default about 50 MB/s), keep the segment size cap (bursts
are bounded by the largest merge), log new segments as full page images in ascending block order
so replay needs no reads, and report WAL bytes per build, per merge and per update as first-class
benchmark columns.

**Expected gain.** Replica lag bounded by policy instead of by the largest merge: at 50 MB/s
against a 190 MB/s ceiling the replica never falls behind; unthrottled, a 2 GB merge is a 10 to
31 s lag spike and a build is minutes.

**Smallest experiment (E5).** Kernel-level proxy now: bytes written per commit and per merge by
`Collection` under a scripted insert / update mix, plus lz4 and zstd ratios on 8 KB chunks of
segment files (what `wal_compression` would see). Later in the host: `pg_current_wal_lsn()` deltas
around build, merge and 10,000 updates, and the same for ParadeDB in the existing Docker harness
as the number to beat.

**Extrapolation.** WAL per update follows the write-amplification model of `oltp.md` 3.7 and is
independent of N beyond log factors; build WAL is the index size.

**Risks.** Throttled merges mean more segments for longer and slower queries; it is a knob, not a
free win.

---

## 5. Experiments, in the order I would run them

| # | What | Kernel change | Machine | Output that extrapolates |
|---|---|---|---|---|
| E1 | 8 shards, global statistics, merged top k bit-identical to one index; local-statistics overlap for hash and range shards | none | macOS, 1M docs | pass/fail invariant; overlap@10 under local statistics |
| E3 | page census per query and section; physical bytes per query at cache ratio 0.63 and 1.26 | none | Linux VM | pages and MB per query (logical, physical), hot-set fraction |
| E2 | S in {2,4,8,16}: one index vs carried threshold vs independent vs oracle floor vs two waves | `top_k_with` (about 40 lines, scratch branch) | macOS | 1 - a from log(C/A)/log(S); ceiling of sharing D/A |
| E5 | bytes written per commit and merge; compressibility of 8 KB chunks | none | macOS | WAL bytes per update / merge / build before compression |
| E4 | 8 client threads, gated 3-way parallel heavy queries | atomic threshold, `Sync` plan | macOS (indicative) | p99 and QPS ratios; work counters |

None was run: other agents share the laptop and the task forbids builds and benchmarks.

---

## 6. What a hostile expert reviewer would say

1. "Exact across shards is Elasticsearch's DFS mode from 2012, and Solr has cached it since 5.0."
   Correct; the novelty is only relative to Postgres engines. Say "the first Postgres BM25 engine
   whose scores do not depend on partitioning", and only after E1 passes inside a Postgres host.
2. "Bit-identical to what? Your statistics count dead rows." The reference must be defined as the
   same supplied statistics and the same visible rows. A sharded cluster and a single node that
   vacuumed at different times differ, as do Elasticsearch copies.
3. "No cross-shard snapshot, so the merged list was never the top k of any database state." True
   for every sharded Postgres; say it.
4. "Ties." With ctid as the id, tie order is physical. Short documents with tf = 1 tie in large
   numbers, so this is not a corner case; E1 must report the tie rate at rank k.
5. "A = 1 means your shards are free only because your single index does not prune." Agreed; the
   table in 2.5 is the forecast for the day pruning improves, and E2 must be rerun then.
6. "Eight shards in one process on a laptop say nothing about tail latency." Agreed: E1 and E2
   produce invariants and work counts; no latency claim about clusters is legitimate from here
   (`bench-method.md` checklist F7).
7. "Your out-of-core story is mmap in a VM." The census gives page counts, which are properties of
   the layout; shared-buffer behaviour, double buffering and pin cost need the Postgres host and
   the real 32 GB protocol.
8. "Parallel query made things slower in every measurement you cite." Yes for ungated use; the
   only claim is for cost-gated heavy queries and it carries a kill rule.
9. "Reading 90 MB per disjunction at 150M rows disqualifies the design." It disqualifies the
   current OR accumulation out of core; that is finding 6 of the summary, not something to hide.

---

## 7. Open questions

1. How does TIN rank across Neki shards? Nothing is published. A two-shard Neki test with a term
   concentrated on one shard would show it in minutes if anyone has access.
2. Does ParadeDB score per partition and per Citus shard (inferred), or does anything gather
   statistics? I found no code that does; a targeted read of its partition path would settle it.
3. Real exponent a of our kernel after the pruning work, per query class; everything in 2.5
   depends on it.
4. Read streams or `PrefetchBuffer` for index pages on Postgres 18 with `io_method = worker`:
   pgvector saw a regression with streams there and ended on direct prefetching. Which one for
   sequential posting ranges, where combining should matter more than for HNSW?
5. How large is the hot set (pages touched by 99% of queries) as a fraction of the index, on
   Wikipedia and on Stack Exchange-like short documents? It decides whether a 0.6x-of-index memory
   budget is comfortable or fatal.
6. Is a logical tie-break key (primary key) worth 8 bytes per row, or is "ties are ordered by
   physical position" acceptable to users? TIN's docs discuss secondary sort keys after the score.
7. Where does the statistics cache live for partitioned tables: backend-local, shared memory, or
   the metapage? What invalidates an epoch?
8. Can the residual bound be made cheap for segments that were not started (needs a per-term
   maximum bound per segment, which is the root of the superblock directory)?
9. Replay speed for our WAL shape (page images in block order) on an i7i-class standby; the
   190 MB/s figure is for other workloads.
10. Quickwit: are BM25 statistics per split? I could not find a statement.
11. How does each router (Citus, PgDog, Neki) scatter a statistics function call that has no
    shard key, and can its result be summed by the router's own aggregate support? Section 3
    assumes yes.

---

## 8. Sources

Local code (read-only): `/Volumes/ExternalData/repos/bitbm25/src/{lib.rs,collection.rs,query.rs}`;
`/Volumes/ExternalData/repos/_ext/paradedb/` (`index_read/src/postgres/shared_threshold.rs`,
`index_read/src/postgres/parallel.rs`, `basescan/src/postgres/customscan/basescan/{parallel.rs,cost.rs}`,
`planner/src/postgres/customscan/parallel.rs`, `storage/src/postgres/storage/custom_rmgr.rs`,
`docs/reference/sharding/citus.mdx`, `docs/concepts/limitations.mdx`,
`docs/operate/performance-tuning/reads.mdx`, `tests/tests/citus_compatibility.rs`);
`/Volumes/ExternalData/repos/_ext/tantivy/src/{query/bm25.rs,core/searcher.rs,lib.rs,collector/top_score_collector.rs}`.

- S1 Elasticsearch, "Getting consistent scoring": https://www.elastic.co/docs/solutions/search/full-text/search-relevance/consistent-scoring
- S2 Elasticsearch search API (search_type, pre_filter_shard_size, max_concurrent_shard_requests, allow_partial_search_results, timeout, preference): https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-search
- S3 Elasticsearch: The Definitive Guide, "Relevance Is Broken!": https://github.com/elastic/elasticsearch-definitive-guide/blob/master/100_Full_Text_Search/35_Relevance_is_broken.asciidoc ; Z. Tong, "Understanding Query Then Fetch vs DFS Query Then Fetch" (2013): https://www.elastic.co/blog/understanding-query-then-fetch-vs-dfs-query-then-fetch
- S4 Solr Reference Guide, "Distributed Inverse Document Frequency (IDF)": https://solr.apache.org/guide/solr/latest/deployment-guide/solrcloud-distributed-requests.html
- S5 Lucene `IndexSearcher.termStatistics` / `collectionStatistics`, `CollectionStatistics`: https://lucene.apache.org/core/10_5_1/core/org/apache/lucene/search/IndexSearcher.html ; https://lucene.apache.org/core/9_9_0/core/org/apache/lucene/search/CollectionStatistics.html
- S6 Vespa, Significance Model: https://docs.vespa.ai/en/ranking/significance.html
- S7 Vespa, The BM25 rank feature: https://docs.vespa.ai/en/ranking/bm25.html
- S8 Vespa blog, "Announcing support for global significance models" (2024-10-18): https://blog.vespa.ai/global-significance/
- S9 Quickwit, Querying (scoring, document id): https://quickwit.io/docs/overview/concepts/querying ; Architecture: https://quickwit.io/docs/overview/architecture
- S10 Citus, Querying Distributed Tables, "Limit Pushdown": https://docs.citusdata.com/en/stable/develop/reference_sql.html
- S11 PgDog, Cross-shard SELECT: https://docs.pgdog.dev/features/sharding/cross-shard-queries/select/
- S12 PlanetScale, "Paginate and Sort Results Across Neki Shards Without Scanning Every Shard": https://planetscale.com/ref/paginate-and-sort-results-across-neki-shards-without-scanning-every-shard
- S13 PlanetScale Neki docs: query planning https://planetscale.com/docs/neki/query-planning ; when to shard https://planetscale.com/docs/neki/when-to-shard ; platform preview limitations https://planetscale.com/docs/neki/platform-preview-limitations ; query patterns https://raw.githubusercontent.com/planetscale/database-skills/main/skills/neki/references/query-patterns.md
- S14 PlanetScale, Horizontal sharding for Postgres (Neki in Platform Preview): https://planetscale.com/docs/postgres/sharding
- S15 PlanetScale, "Introducing TIN" (2026-09-16): https://planetscale.com/blog/introducing-tin
- S16 PlanetScale TIN, Limitations: https://planetscale.com/docs/postgres/search/reference/limitations
- S17 PlanetScale TIN, Operational guidance (memory, storage, parallel query, replicas, settings): https://planetscale.com/docs/postgres/search/operations ; overview: https://planetscale.com/docs/postgres/search
- S18 PlanetScale TIN, Scoring (visibility, statistics): https://planetscale.com/docs/postgres/search/scoring
- S19 Kulkarni and Callan, "Selective Search", TOIS 2015: https://www.cs.cmu.edu/~callan/Papers/tois15-akulkarni.pdf
- S20 Viles and French, "Dissemination of collection wide information in a distributed information retrieval system", SIGIR 1995: https://doi.org/10.1145/215206.215327
- S21 Lucene PR 13777, "Replace docBase with actual docId in MaxScoreAccumulator": https://github.com/apache/lucene/pull/13777
- S22 Rust std, `f64::ln`, "Unspecified precision": https://doc.rust-lang.org/std/primitive.f64.html#method.ln
- S23 LUCENE-8992, "Share minimum score across segment in concurrent search": https://github.com/apache/lucene-solr/pull/904
- S24 Elasticsearch PR 51852, "Shortcut query phase using the results of other shards" (7.7): https://github.com/elastic/elasticsearch/pull/51852
- S25 M. Sharipova, "Optimizing sort queries in Elasticsearch for faster results" (2021): https://www.elastic.co/blog/optimizing-sort-queries-in-elasticsearch-for-faster-results
- S26 Elasticsearch `CanMatchPreFilterSearchPhase.java`: https://github.com/elastic/elasticsearch/blob/7aa66526/server/src/main/java/org/elasticsearch/action/search/CanMatchPreFilterSearchPhase.java
- S27 Kim, Callan, Culpepper, Moffat, "Does Selective Search Benefit from WAND Optimization?", ECIR 2016: https://www.cs.cmu.edu/~callan/Papers/ecir16-yubink.pdf ; "Efficient distributed selective search", IRJ 2017: https://jsc.github.io/publications/kccm17-irj.pdf
- S28 Kane and Tompa, "Split-Lists and Initial Thresholds for WAND-based Search", SIGIR 2018: https://dl.acm.org/doi/pdf/10.1145/3209978.3210066
- S29 Rojas, Gil-Costa, Marin, "Distributing Efficiently the Block-Max WAND Algorithm", ICCS 2013: https://doi.org/10.1016/j.procs.2013.05.175 ; "Efficient Parallel Block-Max WAND Algorithm", Euro-Par 2013: https://doi.org/10.1007/978-3-642-40047-6_41
- S30 Cao and Wang, "Efficient Top-K Query Calculation in Distributed Networks", PODC 2004: https://dl.acm.org/doi/pdf/10.1145/1011767.1011798
- S31 L. Hinman, "Improving Response Latency in Elasticsearch with Adaptive Replica Selection" (2018): https://www.elastic.co/blog/improving-response-latency-in-elasticsearch-with-adaptive-replica-selection ; Suresh et al., C3, NSDI 2015: https://schmiste.github.io/c3-nsdi15.pdf
- S32 Elasticsearch, Search shard routing: https://www.elastic.co/docs/reference/elasticsearch/rest-apis/search-shard-routing
- S33 Quickwit, Elasticsearch compatible API: https://quickwit.io/docs/reference/es_compatible_api
- S34 PlanetScale Neki, Database replicas: https://planetscale.com/docs/neki/replicas
- S35 C. Pettus, "All Your GUCs in a Row: parallel_setup_cost and parallel_tuple_cost" (2026-10-09): https://thebuild.com/blog/all-your-gucs-in-a-row-parallel_setup_cost-and-parallel_tuple_cost/
- S36 T. Munro, "Parallelism in PostgreSQL 15", Citus Con 2023: https://www.youtube.com/watch?v=3v-cthowG10
- S37 Jeon et al., "Predictive Parallelization: Taming Tail Latencies in Web Search", SIGIR 2014: https://www.microsoft.com/en-us/research/wp-content/uploads/2016/02/samehe-2014sigir.predictive-parallelization.pdf
- S38 Lucene 10.0.0 release highlights: https://lucene.apache.org/core/corenews.html
- S39 PostgreSQL 18 release announcement and notes: https://www.postgresql.org/about/news/postgresql-18-released-3142/ ; https://www.postgresql.org/docs/current/release-18.html
- S40 Talking Postgres E31, Andres Freund on AIO (2025-09-19): https://talkingpostgres.com/episodes/what-went-wrong-what-went-right-with-aio-with-andres-freund/transcript
- S41 Commitfest 4351, Index Prefetching: https://commitfest.postgresql.org/patch/4351/
- S42 P. Geoghegan, "An overview of index prefetching", PGConf.EU 2026 slides: https://www.postgresql.eu/events/pgconfeu2026/sessions/session/8163/slides/925/overview-index-prefetching-eu.pdf
- S43 P. Geoghegan and T. Vondra, "Update on Index Prefetching", PGConf.dev 2026: https://speakerdeck.com/peterg/update-on-index-prefetching
- S44 PostgreSQL `read_stream.c` / `read_stream.h`: https://doxygen.postgresql.org/read__stream_8c_source.html ; https://doxygen.postgresql.org/read__stream_8h.html
- S45 T. Munro, "Trying out read streams in pgvector (an extension)" (2024-06-11): https://hackorum.dev/topics/49768
- S46 pgvector issue 906, "Plans to adopt PostgreSQL 18 parallel I/O for index page reads?": https://github.com/pgvector/pgvector/issues/906
- S47 AWS, Specifications for storage optimized instances (i7i instance store and EBS): https://docs.aws.amazon.com/ec2/latest/instancetypes/so.html ; https://aws.amazon.com/ec2/instance-types/i7i/
- S48 Lucene PR 13337, "Add IndexInput#prefetch": https://github.com/apache/lucene/pull/13337
- S49 Lucene PR 13359, "Use IndexInput#prefetch for terms dictionary lookups": https://github.com/apache/lucene/pull/13359 ; issue 13179: https://github.com/apache/lucene/issues/13179
- S50 A. Grand, "Apache Lucene 10 release highlights" (2024-10-14): https://www.elastic.co/search-labs/blog/apache-lucene-10-release-highlights
- S51 Crotty, Leis, Pavlo, "Are You Sure You Want to Use MMAP in Your Database Management System?", CIDR 2022: https://db.cs.cmu.edu/mmap-cidr2022/ ; section-referenced reading: https://aviavni.github.io/database-learning-path/topics/06-buffer-pool/reading-mmap-paper.html
- S52 S. Hood and M. Ying, "We Made Postgres Writes Faster, but it Broke Replication" (2025-06-30): https://www.paradedb.com/blog/lsm-trees-in-postgres
- S53 ParadeDB, High Availability: https://www.paradedb.com/docs/operate/deploy/self-hosted/high-availability
- S54 Cybertec, "End of the road for PostgreSQL streaming replication?": https://www.cybertec-postgresql.com/en/end-of-the-road-for-postgresql-streaming-replication/
- S55 C. Pettus, "All Your GUCs in a Row: recovery_prefetch" (2026-10-22): https://thebuild.com/blog/all-your-gucs-in-a-row-recovery_prefetch/
- S56 standby-replay-ceiling measurement kit: https://github.com/Manuelreyesbravo/standby-replay-ceiling

Not found: any statement of how TIN ranks across Neki shards; any published physical (as opposed
to logical) bytes read per query for TIN or ParadeDB; a Quickwit statement on the scope of BM25
statistics; the full text of Rojas et al. 2013 (abstract only).
