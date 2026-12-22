# Red team round 26 (2026-12-16)

A sub-agent read REPORT's objections table (REPORT.md:69-115) and its "Not done" list (REPORT.md:3021-3112),
the critics of rounds 21 to 25 (08-round25.md in full), JOURNAL P134 to P137, pg_proven's README in full, the
parts of src/*.rs the items below need (am.rs, store.rs, reindex.rs, rebuild.rs, lib.rs, sigbus.rs, the SQL in
sql/pg_proven--0.2.0--0.3.0.sql), the test list and docstrings of tests/once.py by search, tests/fuzz.py's
generator, lab/vec/conns.py, skewfilters.py and qdrant.sh, the kernel's build.rs (checkout 4f63c61; the pinned
revision 30cea3e is not on this disk), and in the Postgres 18.7 source the EXPLAIN hooks (explain.h) and the
overcommit advice (doc/src/sgml/runtime.sgml). It ran nothing: no server, no build, no test, no benchmark.
Every "predicted" result comes from reading code, not from a run. Line numbers are as of pg_proven 9b8e5a1
(clean tree) and open-search-bench 779abc7. Left out: the known open items the brief lists (round 24 A3, A4, A7;
round 23 A8, A11; round 25 A6, A7; recall undershoot at 2M and 4M; halfvec exact time; the partition merge
post-filter; no miri/ASan; no faiss/ScaNN; backup reads beside queries; managed services; maturity; no separate
machines; nothing past 10M), except where an item extends one and says so.

This round looked hardest at what earlier rounds covered least: failure under memory exhaustion, memory and CPU
outside Postgres's own limits, update-heavy tables, a cold start, schema change, whether the newest code has
passed the project's own differential tests, and what EXPLAIN tells a support engineer.

## A. Objections, ranked by harm in a sales cycle

### A1. "When our primary ran short of memory, your index crashed every session on the server, where pgvector would have failed one query." (outage; VERIFIED in code, trigger conditions PREDICTED)

**Severity:** HIGH. A recoverable out-of-memory ERROR becomes a crash restart of the whole cluster, on servers set
up as the Postgres manual advises; the migration's own `CREATE INDEX` is the largest trigger.
**Status:** VERIFIED in code (no global allocator, no allocation hook; most large allocations infallible).
**Testable here:** yes, on a throwaway cluster with an address-space limit; light CPU (wait for the timing runs).

**Buyer's words.** "We run strict overcommit, as the Postgres manual says, so that memory pressure fails a query
and not the server. Our first `CREATE INDEX USING proven` on a large table hit the limit. The log said 'memory
allocation of ... bytes failed', then 'terminated by signal 6: Aborted', then 'terminating any other active
server processes'. Every connection dropped and the primary ran crash recovery."

**What the docs and tests say.**
- The Postgres manual recommends `vm.overcommit_memory = 2` so that the OOM killer rarely runs
  (postgresql-18.7 doc/src/sgml/runtime.sgml:1379-1392). Under it, `malloc` returns NULL at the commit limit.
  Postgres's C code (and pgvector's, which uses palloc) then raises `ERROR: out of memory` in that session only.
- pg_proven's Rust code allocates through Rust's global allocator (the system malloc). The crate defines no
  `#[global_allocator]` and sets no allocation hook (a search of src/*.rs and Cargo.toml finds none; the toolchain
  is stable rustc 1.100.1 with no unstable features). Rust's default on a failed allocation is to print "memory
  allocation of N bytes failed" and abort the process. pgrx's `pg_guard` turns panics into ERRORs
  (Cargo.toml:30-33, `panic = "unwind"`), but an abort is not a panic. Postgres treats a backend killed by
  SIGABRT as a crash: it ends every session and runs crash recovery.
- The authors know the class. Three sites use fallible allocation: vacuum's dead list (am.rs:2770), the pass's
  rows (am.rs:5168; JOURNAL.md:7985 "A failed allocation for the pass's rows now leaves the scan as it was, where
  it would have aborted the backend") and the column order's rows (store.rs:691). The rest do not, among them
  the build's row ids, filter values and hashes (`BuildState`, am.rs:1741), the build's id order
  (`Vec::with_capacity(rows_in)`, am.rs:1622), "some 200 MB of buffers ... whatever the setting says"
  (README.md:1878-1880), the column order's value counts (`HashMap`, store.rs:668), each filter bitmap
  (`vec![0u64; words]`, am.rs:3986), the read of "every folded record into memory at once" when a node makes a
  folded cache again (README.md:1897), and the kernel's d x d matrices for the eigendecomposition (faer with
  rayon; an allocation failure on a rayon thread aborts the process too).
- The build ignores `maintenance_work_mem`: about 170 bytes a row plus about 200 MB (README.md:1876-1880), 290 MB
  at 1M rows and 4.6 GB peak at 10M (REPORT.md:89, 100). A DBA who sized `maintenance_work_mem` to stay under the
  commit limit is not protected.
- No test runs pg_proven under strict overcommit, `RLIMIT_AS`, or a failing allocator. The memory-limit tests
  (limits.py, qmem.py) use cgroups, whose OOM killer sends SIGKILL; that crashes Postgres with or without
  pg_proven, so they cannot see this difference.

**Gap.** Under default overcommit (and in Kubernetes, where the kubelet needs mode 1), memory exhaustion ends in
the OOM killer whatever the index, so pg_proven adds nothing there. Under strict overcommit, the setting a careful
DBA chooses for a dedicated server, pg_proven takes away the protection that setting buys: the first failed
allocation in its code restarts the cluster. Its allocations are also the ones most likely to fail first, since
they are sized by rows and dimensions and not by Postgres's memory settings. VectorChord (Rust, pgrx) has the same
class; pgvector, the incumbent the buyer leaves, does not.

**Test (under 10 minutes, a scratch cluster on its own port).** `shared_buffers = 128MB`, `max_connections = 10`.
Start the postmaster under `prlimit --as=L` (or with an `LD_PRELOAD` malloc shim that fails past N bytes, which
models strict overcommit more exactly). Bisect L so that `SELECT 1`, a sequential scan and a B-tree `CREATE INDEX`
at `maintenance_work_mem = 32MB` succeed. Session 2 opens a transaction and holds a row lock. Session 1 runs:
(a) `CREATE INDEX ... USING proven` on 50,000 rows of `halfvec(768)`; (b) on 200,000 rows with a tenant column
(2,000 values) in the index, `proven.filter_order_memory = '1GB'`, 8 exact searches with new tenants (the order's
`HashMap`); (c) `CREATE INDEX` on 12,000 rows of `vector(4096)` (eigendecomposition matrices). Control: the same
limit and table with a pgvector HNSW build at a `maintenance_work_mem` past the limit. Record the client's error,
the server log, and session 2's fate.
**Expected if pg_proven is right:** an ERROR in session 1 only; session 2 keeps its transaction.
**Predicted:** in at least one of (a) to (c), "memory allocation of N bytes failed", the backend ends on signal 6,
the postmaster restarts every session, session 2 gets "terminating connection because of crash of another server
process". HNSW: an ERROR, session 2 unharmed.
**Fix.** Fallible allocation (`try_reserve`, or a size check against a budget before allocating) with an ERROR on
failure, at every allocation sized by rows, dimensions or distinct values: the build's state and buffers, bitmaps,
the order's maps, the folded-record read, and a pre-check of d x d x 8 bytes before the eigendecomposition. Then
add (a) to (c) to once.py.

### A2. "Each pooled connection now keeps its own copy of your tenant column, and the copy stops being made at the sizes you sell." (memory and speed at scale; VERIFIED in code, sizes PREDICTED)

**Severity:** MEDIUM. Persistent private memory that grows with rows times connections, outside `work_mem`'s
lifetime; and round 25's fix for new tenants switches itself off above about 12M rows.
**Status:** VERIFIED in code.
**Testable here:** yes, at 1M rows; the 10M behaviour can be reproduced by lowering the budget.

**Buyer's words.** "Round 25 fixed new tenants behind PgBouncer by grouping the tenant column in each backend. We
have 200 server connections and 40M rows. Each backend that served tenants holds tens of MB for as long as it
lives, and on our biggest table the grouping never happens at all."

**What the docs and tests say.**
- A column order is 4 bytes a row and 12 a distinct value, made in each backend after 4 misses of its bitmap
  cache, held in that backend's memory for as long as it keeps the cache file mapped (store.rs:614-648,
  3331-3360). The budget is `proven.filter_order_memory`, 64 MB a backend by default (lib.rs:161, 361-364). The
  backend also keeps up to 8 bitmaps an index, 1 bit a row each, up to 64 MB a map (am.rs:3908-3950).
- Before it makes an order, the backend checks the order's largest size, `4n + 12(n/8 + 2)` bytes, about 5.5
  bytes a row (store.rs:644-646, 662). With the default budget that is about 12.2M rows for one column, fewer if
  the backend holds another order. Past it the order is not made and every new value reads the column whole, 8
  bytes a row: about 6 ms at 10M and 12 ms at 20M (store.rs:615, "0.6 ms at 1M rows, 6 ms at 10M").
- README.md:643-644 calls the budget "per backend as `work_mem`". `work_mem` is freed when the sort or hash
  ends; an order lives until the backend ends or the cache changes.
- Each fold writes a new cache file, so each backend makes its orders again after each fold (README.md:645-646),
  and the query that makes one pays for two passes and a hash of every row (at 10M, likely hundreds of ms; P137
  measured only at 1M).
- REPORT.md:74 still says "an idle backend holds 0.5 MB more of its own memory after searching", from conns.py on
  80bd2ee with no filter. No run measures backend memory under a tenant stream.

**Gap.** At 10M rows a backend that serves tenant filters holds about 40 MB of order (2,000 tenants) and up to
10 MB of bitmaps for its life: about 10 GB across 200 connections, on top of page tables (14-19 MB a backend at
10M, README.md:480-485). Past about 12M rows the order is never made, so a pool that serves a new tenant on each
query pays the pass again, the cost round 25 A2 measured and P137 fixed only at 1M. The order depends only on the
immutable cache file, so one copy per node (as the unfolded rows got in edd9374) would serve every backend.

**Test (under 10 minutes).** pg-fold's `cohere_1m_s` (tenantmix.py's table): pgbench, 64 connections, each query
a random tenant of 2,000, 60 s exact; then each backend's Anonymous memory from smaps_rollup (conns.py's method)
and the DEBUG1 "made the order ... in X ms" lines. Then `SET proven.filter_order_memory = '4MB'` (below 5.5 MB at
1M, as the default is below the order's size at about 12.2M rows) and tenantmix.py's "new tenant each query" form.
**Expected if pg_proven scales as sold:** under 1 MB of growth a backend; the 4 MB run as fast as the 64 MB run.
**Predicted:** about 5 MB a backend (4 MB order, about 1 MB of bitmaps), 64 backends about 320 MB, linear in rows;
at 4 MB the new-tenant median back near P137's before-fix 0.92 ms.
**Fix.** Make the orders once per node, at the fold or build, beside the cache (or inside it), mapped by every
backend; until then, say in REPORT and README how many rows the default covers and what a backend keeps.

### A3. "Our documents change status all day. Your index re-inserts every row we touch, and rebuilds itself several times a day." (cost and replica stalls; VERIFIED in code, rates PREDICTED)

**Severity:** MEDIUM. An update-heavy table drives full `REINDEX CONCURRENTLY` runs and standby cache rebuilds far
more often than the "4 times growth" rule suggests; never measured.
**Status:** VERIFIED in code (rebuild rule); rates predicted.
**Testable here:** yes, at 200,000 rows with a standby.

**Buyer's words.** "We filter on `status` and `updated_at`, so they are in your index. Every status change is a
non-HOT update, so a new entry in your index. At 10M rows and 1,000 updates a second your worker ran REINDEX
CONCURRENTLY every three hours, and each time our read replicas rebuilt the cache from the table."

**What the docs and tests say.**
- Every filter column is an index column, so Postgres never makes an update of it a HOT update; each such update
  is a proven insert (0.34 to 0.48 ms of CPU, REPORT.md:74, JOURNAL P134), 632 bytes of index pages until a
  rebuild (REPORT.md:96), and cache writes at the next fold (10 to 12 kB a row, REPORT.md:96). An update of a
  column in no index is also non-HOT when its heap page is full, as pages are after a load at the default
  fillfactor, more so with vectors kept in the row.
- The automatic rebuild also fires, for a format 5 index, "from which vacuum has removed as many rows since its
  build as the build had" (lib.rs:439-441; reindex.rs:64-67). Each non-HOT update leaves one dead version for
  vacuum to remove. So N updates (N = the build's rows) trigger a full REINDEX CONCURRENTLY, though no vector
  changed and no list grew.
- At 10M a REINDEX takes 1,060 s, a 15.4 GB temporary file and every core, with no cost limit (REPORT.md:89, 92).
  Each standby then makes its cache from the table, about 3 minutes at 10M (not measured there), with queries
  waiting at the default `proven.rebuild_wait` (REPORT.md:92; README.md:169-173: "at 10M the default could give
  minutes").
- Every write test changes vectors or whole rows: soak.py, robust.py, ops.py and powercut.py update `embedding`;
  churn.py deletes and inserts. No test or benchmark updates only a filter column, or measures the HOT share.
  The README does not say that filter columns turn off HOT updates.

**Gap.** For a table whose rows are touched once a day (status, last-seen, counters), proven rebuilds itself
about once a day per table size of updates, and at 1,000 updates a second on 10M rows about every 2.8 hours: about
2.5 hours of all cores and a 15.4 GB temporary file a day, plus a replica window each time. Qdrant's
`set_payload` does not touch its vector index. (HNSW pays more per update, but needs no rebuild.)

**Test (under 12 minutes).** 200,000 Cohere rows in `halfvec(768)` (TOAST), index `(embedding, tenant, status)`, a
streaming standby, autovacuum on. Four clients run `UPDATE docs SET status = (status + 1) % 5 WHERE id = <random>`
for 10 minutes (about 5 updates a row). Controls: the same with `status` not in the index; with fillfactor 90; and
HNSW plus a B-tree on `status`. Record updates a second, `n_tup_hot_upd` against `n_tup_upd`, automatic REINDEXes
(`proven_reindexes` and the log), the worker's CPU seconds, WAL bytes, bytes written to `pg_proven`, and on the
standby the seconds with no cache (`proven_table_reads`) and the p99 of 100 exact queries a second with a 500 ms
timeout.
**Expected if pg_proven handles updates well:** no REINDEX caused by updates that change no vector; standby p99
steady. **Predicted:** 0% HOT with `status` in the index; one automatic REINDEX per about 200,000 updates (about 5
in 10 minutes), each followed by a standby window of several seconds at 200,000 rows (minutes at 10M).
**Fix.** Do not count, toward the rule, removed versions whose vector hash equals a live version's (the pages
keep a keyed hash of each row's vector); or reuse removed records' page space in place instead of a rebuild.
Document that filter columns block HOT updates.

### A4. "The build you would ship has not passed your own check.sql or your fuzzer, and the fuzzer never generates most of your types." (exactness evidence gap; VERIFIED in journal and test code)

**Severity:** MEDIUM. Exactness is the product's identity; the newest code that decides which rows an exact
filtered search may return has only once.py's fixed cases behind it. No failure is predicted.
**Status:** VERIFIED.
**Testable here:** yes (check.sql about 5 minutes; the fuzzer 30 minutes; CPU-bound, so later).

**What the docs and tests say.**
- The last check.sql run is P132 (library a778dd5c, JOURNAL.md:11966-11971); the last fuzzer run is P135 on
  fa58dd7 (JOURNAL.md:12226). P136 and P137 report neither. Since then came round 23 to 25's code: column orders,
  a new source of the filter bitmap behind every exact filtered search (dfc9639, 6214385); the drain on expression
  and partial indexes; interrupts in the pass; the rebuild queue; three new planner prices. The release gate on
  08b1037 is once.py only (JOURNAL.md:12707-12708). REPORT.md:88 (RLS) rests on check.sql.
- fuzz.py's generator (tests/fuzz.py:195-251) makes `vector` and `halfvec` under L2, cosine and inner product: 6 of
  the 14 vector operator classes (am.rs:108-152). It never makes `sparsevec` (3 classes), `bit_hamming_ops`, or the
  4 set classes with `ORDER BY` or `==>`. Its filter columns are int, bigint, text, uuid, int[], float8 and
  numeric; never bool, date, timestamp, timestamptz, int2, float4, enum, or jsonb as a filter column (`meta` is in
  the table but not in `P["filters"]`).
- REPORT.md:83 says "L2, cosine and inner product (`<#>`), all exact" for every type, sets included.

**Gap.** A wrong row in the column-order path, or in a class the fuzzer never builds, would only be found by
once.py's and check.sql's fixed cases, and check.sql has not run on this code.

**Test.** On the commit to be released: check.sql with and without the preload library; then the fuzzer for 30
minutes, extended with sets of `vector(8)` (`ORDER BY <=>` and `==>`), sparsevec under all three metrics, bit,
and filter columns of bool, date, timestamp, timestamptz, int2, float4, an enum and jsonb; and with each case
asking at least 8 different filter values in one backend, so that orders are made (`ORDER_AFTER` = 4,
store.rs:633). **Pass:** 0 counts differing in check.sql; 0 wrong rows and 0 crashes in exact mode.
**Predicted:** no specific failure; the point is that the run does not exist.

### A5. "Your headline numbers are from a build twenty commits older than the one you ship, and three planner prices changed since your framework tests ran." (claims on the current build; VERIFIED in journal)

**Severity:** MEDIUM. A plan flip on a framework's SQL shape can cost 10 to 100 times (index plan against a
sequential scan), and nobody has checked the current pricing against the 31 cases.
**Status:** VERIFIED (dates and libraries); effect unknown.
**Testable here:** yes (P138 is planned; frameworks.py is on hand).

**What the docs and tests say.**
- The release scorecard (JOURNAL P134) and the many-writers run used libraries 11c76bd0 and c8d9b50e. REPORT.md:75
  calls P134's build "the release build". Since then: X42's bitmap path, the single reader after a restart, the
  rebuild queue, column orders, the pass price (dfc9639), the price of the table pages a post-filtered scan fetches
  (8fb1e24) and a partition's share of the LIMIT (08b1037).
- P137's own rerun saw the fixed tenant rise from 0.335 to 0.403 ms and called the run noisy; "the speed check in
  P138 measures the build against the release scorecard's build" (JOURNAL.md:12671-12673). P138 is not written.
- frameworks.py's 31 cases ran in full on 2faf662 and 64d3c57 (P94) and 16 of them on 956cb379 (P97). Its plans
  were not checked under the round 25 prices; once.py's plan tests passed (JOURNAL.md:12651), but they are not
  LangChain's, LlamaIndex's or Django's SQL.

**Test.** P138 as planned: conns.py at 1, 4, 8 and 64 clients, the old and new libraries in turn, ABAB, on one
host. Then frameworks.py, exact and at 0.95, on the current library, with each case's plan diffed against P94's.
**Pass:** medians within 5% of P134; every case the same plan or faster; 0 wrong rows.
**Predicted:** unknown. The new terms apply only under a known LIMIT with a post-filter, so most unfiltered cases
should not move; the JSONB post-filter and collection-join cases are the ones to watch.

### A6. "After we patched and rebooted the host, vector search answered nothing for most of a minute." (availability window; VERIFIED in code, times PREDICTED; extends round 24 A1)

**Severity:** MEDIUM. Every restart with a cold page cache (OS patching, VM resize, instance replacement)
holds each index's queries until one backend has read the whole cache file from disk.
**Status:** VERIFIED in code.
**Testable here:** yes, with a read-bandwidth cap on a cgroup to model cloud disks.

**What the docs and tests say.**
- After a restart the server's notes of sound files are gone. The first backend that maps a cache file reads it
  whole for its checksum; the others wait for its note as long as its progress moves (store.rs:3040-3056,
  3096-3140). This happens whatever `read_checks` says, though with read checks each search already checks every
  unit it reads (README.md:486-492).
- The read goes through the map with its default advice (store.rs:3083-3133); the whole-file check in `check_path`
  sets `MADV_SEQUENTIAL` (store.rs:3267), this one does not.
- Every timing of this read had the file in the page cache: 1.9 to 2.1 s at 10M (REPORT.md:86; README.md:268-271),
  785 ms for 64 backends on 608 MB after `pg_ctl restart` (JOURNAL P136). The 608 MB case out of the page cache
  took 260 to 380 ms on this machine's fast disk (README.md:370-372). Round 24 A1 named the cold case for its
  timeouts; 31a2782 made the read resumable, but the window itself was never measured.
- `proven.preload` starts the read at server start; it does not shorten it.

**Gap.** At 10M rows (7.1 GB) on cloud block storage at 125 to 250 MB/s, about 28 to 57 s per index before the
first answer, and longer if the map's fault-driven reads fall short of the disk's sequential rate. HNSW answers its
first query at once, reading only the pages it needs. A single-node deployment has no warm standby to switch to.

**Test (under 6 minutes).** pg-fold's `cohere_1m_s` (608 MB cache), `proven.preload` off, then on. Stop the server,
drop the cache file's pages (`posix_fadvise(DONTNEED)`), start it inside `systemd-run --scope -p
IOReadBandwidthMax=<device> 50M`. 8 clients with no timeout send exact queries for 30 s. Record the time to the
first answer, answers per second each second, and the log's "read it whole" line. Control: the HNSW index on the
same table. **Expected if the read is not a gate:** first answer within 1 s. **Predicted:** about 12 s (608 MB at
50 MB/s) with no answers, with preload too, then full speed; HNSW answers from the first second, slowly.
**Fix.** With read checks on, map the file at once and run the whole-file checksum in the background (the preload
launcher or a worker), as the daily `proven.verify_interval` check already does.

### A7. "Every new metadata field our product team adds means a new vector index." (schema change; VERIFIED in docs; round 21 item 8, never answered)

**Severity:** MEDIUM. A routine schema change costs a full index build and twice the cache on disk, or leaves the
new field as a post-filter.
**Status:** VERIFIED in docs. Round 21's item 8 (critics/04-round21.md:40-42) has no answer in P131 to P137 and is
not in the known list.
**Testable here:** yes, at 1M rows, against Qdrant 1.20.3.

**What the docs and tests say.**
- A filter column must be a column of the proven index (README.md:602-606). A field added later is checked by the
  executor after the scan: JSONB filters that keep 1% to 0.1% took 83 to 204 ms exact on Cohere 1M, against 25 to 34
  ms with no filter (README.md:1818-1821), and approximate scans rely on the planner's estimate.
- Making it an index column means `CREATE INDEX CONCURRENTLY` of a new index and dropping the old: 1,060 s, 4.6 GB of
  memory and a 15.4 GB temporary file at 10M (REPORT.md:89, 92), a second cache on disk, and a cache made from the
  table on each standby. No test in once.py, fuzz.py or check.sql builds a proven index with `CREATE INDEX
  CONCURRENTLY` under writes; only multinode.py's `preloadcic` uses it, for another purpose (multinode.py:1427-1467).
- A jsonb filter column in the index lets new keys be filtered by `@>` with no rebuild (README.md:678-700). It
  answers containment only, and its collisions cost heap reads (24 to 26 ms exact at 1%, JOURNAL P133).
- Qdrant adds a payload index to a live collection.

**Test (under 12 minutes).** `cohere_1m_s` with an index on `(embedding, tenant)`; add `lang int` (1% of rows).
(1) Exact and 0.95 searches under `lang = 3` as a post-filter: time and recall. (2) `CREATE INDEX CONCURRENTLY ...
(embedding, tenant, lang)` while 4 clients send 100 queries a second and one writer inserts: build time, free disk
at its lowest, query p99 during, exact checks against a sequential scan after; a standby's seconds until the new
index has a cache. (3) The same filter as `meta @> '{"lang": 3}'` with `meta jsonb` already in the index. (4) Qdrant:
`create_payload_index` on the same field under the same load. **Parity:** a new filterable field usable in the index
within minutes, without twice the disk. **Predicted:** (2) 60 to 150 s and one more cache plus a spool on disk at
1M, about 12 s of standby rebuild; (3) works with no rebuild, at JSONB's cost; (4) seconds.

### A8. "A reporting role with no grants pinned every core for minutes and pg_terminate_backend did nothing." (resource governance; VERIFIED in code and docs, times PREDICTED; extends round 25 A4 (b))

**Severity:** MEDIUM. CPU threads and memory outside Postgres's server-wide limits, and a build step that neither
a cancel nor `pg_terminate_backend` can stop; open to any role with the default TEMP privilege.
**Status:** VERIFIED in code.
**Testable here:** yes at 4,096 dimensions (about 15 s of eigendecomposition); CPU-heavy, so later.

**What the docs and tests say.**
- A build's threads are the index's `build_threads` option, else `max_parallel_maintenance_workers + 1`, capped
  only at the machine's cores (am.rs:3485-3492). The option takes 0 to 1024 (lib.rs:494-501), and
  `max_parallel_maintenance_workers` is a user setting. Postgres's own parallel builds are capped server-wide by
  `max_parallel_workers` and `max_worker_processes`; these threads are not.
- The kernel does the eigendecomposition in one call that reads no cancel flag (kernel build.rs:70-72, 877;
  README.md:1141-1146): "some 0.1 s at 768 dimensions, growing with the cube of the dimension". By that rule, about
  15 s at 4,096 and about 15 minutes at 16,000, the most `vector`, `halfvec`, `sparsevec` and `bit` columns take
  here. Its memory grows with the square: each 16,000 x 16,000 matrix of f64 is 2 GB (covariance,
  eigenvectors, the solver's work space: several GB in all, an estimate), outside
  `maintenance_work_mem`. `pg_terminate_backend` sets a flag the backend reads only after the call returns.
- Any role with TEMP (granted to PUBLIC by default) can create a temporary table and a proven index on it (round 25
  A4 (b), "not changed"). No test sends a cancel or a terminate during the eigendecomposition.

**Gap.** On a shared server (system of record and vector search on one Postgres), one user's `CREATE INDEX` takes
every core whatever the DBA set for parallel workers, and a wide build cannot be stopped short of SIGKILL, which
restarts every session. Several at once can exhaust memory (A1).

**Test (under 5 minutes).** Role R with CONNECT only. As R: a temporary table of 12,000 rows of `vector(4096)`; `SET
max_parallel_maintenance_workers = 64`; `CREATE INDEX ON t USING proven (v) WITH (build_threads = 64)`. Record
threads (`ps -L`), CPU, peak RSS, and the seconds from `pg_terminate_backend(pid)`, sent 1 s into "building
segment", to the backend's exit. Repeat with the superuser's `max_parallel_workers = 0`.
**Pass:** threads capped by a server-wide setting; exit within 1 s; memory bounded or the build refused.
**Predicted:** 4 threads (every core) in both runs; the terminate waits about 15 s; RSS several hundred MB over
`maintenance_work_mem` (4,096 x 4,096 f64 is 134 MB a matrix).
**Fix.** Cap threads by a SIGHUP setting (or by `max_parallel_workers`); refuse or warn above a dimension where the
eigendecomposition passes a few seconds; reject `build_threads` above that cap.

### A9. "Our RAG queries come from a query encoder. None of your recall or speed numbers used queries like ours." (unsupported; VERIFIED in docs; extends REPORT's drift row)

**Severity:** MEDIUM. The default recall target is calibrated on the rows; asymmetric query encoders make every RAG
deployment the "drift" case, where uncalibrated targets missed by up to 0.05.
**Status:** VERIFIED in docs.
**Testable here:** no. No dataset on hand has real asymmetric queries (Cohere, OpenAI, GloVe and SIFT use queries
from the rows' own distribution).

**What the docs and tests say.** "Queries are the datasets' own (same distribution as the rows)"
(REPORT.md:3976-3977, round 1's text), and that holds for every later round's datasets. `proven.recall` reads a table the build
measured with its own rows as queries (REPORT.md:101). Under synthetic drift, 0.95 found 0.903 before calibration
(REPORT.md:95, 101); calibration was "tested on one kind of drift ... not on a new embedding model's"
(README.md:1927-1933). Many RAG models (E5, BGE, Nomic, Cohere v3 with `input_type`) embed queries and passages
differently, and text-to-image search is farther still.

**Gap.** A buyer who sets `proven.recall = 0.95` and does not calibrate gets an unmeasured recall on the queries
that matter, and the speed-at-recall comparisons were all made on the easy distribution.

**Test (when a set is fetched).** 1M MS MARCO passages and 10,000 real queries with a query-prefixed encoder (or
LAION text-to-image). Recall@10 against brute force at targets 0.9, 0.95 and 0.99, uncalibrated and calibrated on
500 other queries; HNSW and VectorChord at matched recall; times. **Pass:** uncalibrated targets within 0.01 of
their value; speed ratios as on Cohere 1M. **Fix now:** README's quick start should tell RAG users to calibrate
(`calibrate_with`) before relying on a target.

### A10. "Our Rails tables use `timestamp`, and `created_at > now() - interval '7 days'` never reaches your index." (slow; VERIFIED in code, plan PREDICTED)

**Severity:** LOW. A common filter silently becomes a post-filter; exact answers stay exact.
**Status:** VERIFIED in code (operator classes); plan predicted.
**Testable here:** yes.

`date_ops`, `timestamp_ops` and `timestamptz_ops` are three separate operator families with no cross-type
operators (am.rs:179-184), unlike B-tree's one datetime family. `now()` is `timestamptz`, so `timestamp_col > now()
- interval '7 days'` and `date_col < now()` match no proven operator and go to the executor. Rails' default
`t.timestamps` is `timestamp without time zone`. README.md:603-606 names cross-type answers only for the integers,
and no test or check.sql case filters a date or timestamp column with `now()`. **Test:** 200,000 rows, `created
timestamp`, 1% within 7 days; EXPLAIN and exact times for `created > now() - interval '7 days'`, `created >
localtimestamp - interval '7 days'`, and a `timestamptz` column against `now()`. **Pass:** all three an Index Cond,
or the README names the form. **Predicted:** the first a Filter, and slow where it keeps few rows (the pass over
the table). **Fix:** one datetime family with cross-type operators, converting the bound in the scan with the
session's TimeZone, as B-tree does.

### A11. "EXPLAIN ANALYZE shows the same plan for a 0.4 ms query and a 2 s one, and nothing else." (supportability; VERIFIED in code)

**Severity:** LOW. A support engineer cannot see what a proven scan did; Postgres 18 offers the hook.
**Status:** VERIFIED in code. **Testable here:** yes.

A proven scan's cost varies by four orders of magnitude with what it did: lists read, rows scored, bitmap from the
cache, the column order or a pass, a pass over the table, a wait for a cache or for the first read. EXPLAIN shows
an Index Scan, "Index Searches" (on 18), times and buffers; "Rows Removed by Filter" does not count the rows the
pass checks (README.md:1774-1775), and the pass is "a plan choice, not listed" in `proven_table_reads`
(REPORT.md:93). Postgres 18 added `explain_per_node_hook` (postgresql-18.7 src/include/commands/explain.h:41-46;
contrib/pg_overexplain uses it); pg_proven does not set it (no match in src/). **Test:** EXPLAIN (ANALYZE, BUFFERS,
VERBOSE) of an unfiltered exact search, a post-filter that ends in a pass, and a new tenant through an order.
**Pass:** each shows lists, rows scored, bitmap source, pass yes or no. **Predicted:** the same lines but times and
buffers.

### A12. "On Kubernetes your RAM cache directory is refused, and the caches land on our data volume." (ops; VERIFIED in code, the volume's mode SPECULATIVE)

**Severity:** LOW. The fallback is safe and logged, but the README's RAM recipe is systemd-only.
**Status:** check VERIFIED in code; Kubernetes modes SPECULATIVE (check on the target cluster).
**Testable here:** yes, by making directories with those modes.

The cache directory and every directory above it must not be writable by group or others unless sticky
(store.rs:1966-1985; `mode & 0o022`). An `emptyDir` (also `medium: Memory`) is usually made 0777 without the
sticky bit, and volumes under `fsGroup` are group-writable (setgid 2775). Both fail the check, and the caches go to
`$PGDATA/pg_proven` on the persistent volume, which was sized without them; the WARNING comes once a backend, so a
pooler that cycles backends logs it many times. The README's recipe is a systemd `RuntimeDirectory`
(README.md:447-452). **Test:** `mkdir -m 0777` and `mkdir -m 2775` parents, `proven.cache_dir` under each, 200
short connections; record where the files go and how many WARNINGs. **Pass:** the README gives a Kubernetes recipe
(an init container's `chmod 0700`, or `fsGroupChangePolicy`), and the warning is rate-limited.

## Carried over

- **Round 21, item 8** (a new filter field needs a rebuild): never answered. A7.
- **Round 24, A1** (the first read after a restart under a timeout): fixed for progress; the window from a cold disk
  was never measured. A6.
- **Round 22, A3** (lifecycle events turn replicas into sequential scans): update-heavy tables make the automatic
  REINDEX, one such event, far more frequent. A3.
- **Round 23, A4 and round 25, A5** (inner-product refusals): `VACUUM FULL`, `CLUSTER`, a table-rewriting `ALTER
  TABLE`, `pg_repack` and a restore all build the index as a hand `REINDEX` does, so they set M to 1.1 times the
  longest row (README.md:594-596 names only "A `REINDEX` by hand"). A routine bloat fix can narrow M, and the next
  longer row is refused on the primary or stops a subscriber. LOW; name these in the README.
- **Round 25, A4 (b)** (temporary tables' caches): unchanged; A8 adds threads and the uncancellable step.

Checked and found no new item: privilege checks on `proven_fold` (MAINTAIN, am.rs:7506-7511),
`proven_set_calibration` (owner, am.rs:6858-6861), `proven_rebuild` and the info functions (SELECT on the table,
rebuild.rs:1033-1038, am.rs:6776-6784), `proven_files` (pg_monitor only); every plpgsql function pins `search_path
= pg_catalog, pg_temp` (sql/pg_proven--0.2.0--0.3.0.sql:110, 262, 402, 457); `proven.inject_fault` works only in a
server started with `PG_PROVEN_FAULTS=1`; the REINDEX worker passes `BGWORKER_BYPASS_ROLELOGINCHECK`, so a NOLOGIN
owner works (reindex.rs:460); cache writes go out 8 MB at a time with `sync_file_range` (store.rs:2458-2550), so a
fold does not queue every commit behind it; the SIGBUS handler hands faults outside cache maps to the action before
it (sigbus.rs:57-87); the column order gives the same bits as the pass for comparisons 1 to 5, since `Qual::new`
keeps only the loosest bound of an array (am.rs:3772-3789, 3962-4000); the pass evaluates `indexqualorig` then the
node's own quals in plan order, so row-security quals still come before non-leakproof ones (am.rs:5080); the daily
verify reads with `MADV_SEQUENTIAL` (store.rs:3267); the control file requires `vector`, so a dump restores in
order; the Qdrant build was the release profile with fat LTO (JOURNAL.md:6845-6851) and VectorChord was built with
residual quantization and spherical centroids (skewfilters.py:42-43).

## B. Overclaims

- **B1. README.md:643-644:** "within `proven.filter_order_memory` (64 MB by default, per backend as `work_mem`; 0
  turns it off)". An order lives as long as the backend keeps the cache mapped, not as long as one sort, and it is
  never made where its size passes the budget. *Corrected:* "within `proven.filter_order_memory` (64 MB by default),
  a budget for each backend's whole life, not for one operation as `work_mem` is: the backend keeps its orders until
  it ends or the cache changes (about 5.5 bytes a row a column at most: some 5 MB at 1M rows, 40 to 55 MB at 10M).
  An order larger than what is left of the budget is not made, so with the default a column of more than about 12
  million rows always takes the pass (round 26, A2)."
- **B2. REPORT.md:87:** "Since pg_proven 6214385 a backend groups such a column's rows by value once it has met 4
  values it did not keep (`proven.filter_order_memory`, 64 MB a backend by default), and a new tenant took 0.653
  ms". *Add:* "Each backend keeps its own order for its life (about 4 MB at 1M rows, 40 MB at 10M). With the default
  budget no order is made past about 12 million rows, where each new tenant still reads the column whole (about 6 ms
  at 10M); measured at 1M only (round 26, A2)."
- **B3. REPORT.md:74:** "an idle backend holds 0.5 MB more of its own memory after searching, VectorChord's 18 MB".
  Measured without filters on 80bd2ee, before column orders. *Corrected:* "an idle backend holds 0.5 MB more of its
  own memory after unfiltered searches (80bd2ee); one that has served filters on new values keeps its column
  orders and up to 8 bitmaps an index, about 5 MB at 1M rows and up to 64 MB at 10M (not measured; round 26, A2)."
- **B4. REPORT.md:86** ("The first connection after a restart verifies the cache file once: at 10M, 6.1 s with
  0.2.0's file (e4ddfba), 1.9 to 2.1 s with format 5 (c2d7438), and 0.36 s with `proven.preload`") and
  **README.md:268-271** (the same figures). All had the file in the page cache, and the 0.36 s came after preload
  had read it. *Add:* "with the file in the page cache. After a host restart the file comes from the disk: about its
  size over the disk's read rate (28 to 57 s for 7.1 GB at 125 to 250 MB/s; not measured), and queries on the index
  wait for that read, with `proven.preload` too, which only starts it at server start (round 26, A6)."
- **B5. REPORT.md:86** ("A cancel, `statement_timeout` or `pg_terminate_backend` stops CREATE INDEX within about
  0.2 s ..., but not during the eigendecomposition, which the kernel does not divide (about 0.1 s at 768
  dimensions, growing with the cube of the dimension)") and **README.md:1141-1146**. The sentence is true but hides
  the magnitude at the widths it accepts. *Add:* "by that rule about 15 s at 4,096 dimensions and about 15 minutes at
  16,000, the widest it takes, with d x d matrices of 8-byte floats in memory (2 GB each at 16,000; several GB in all, an estimate) outside
  `maintenance_work_mem`; meanwhile only SIGKILL, which restarts every session, ends the backend. Any role that can
  create a temporary table can start such a build (round 26, A8; not measured)."
- **B6. REPORT.md:75:** "On the release build (P134) it takes about 20 ms on a `vector` index and 40 to 46 ms on a
  `halfvec` index". *Corrected:* "On the build of P134 (library 11c76bd0, before rounds 23 to 25's changes; not yet
  timed on the build to be released, P138) it takes ...".
- **B7. REPORT.md:83:** "L2, cosine and inner product (`<#>`), all exact." and **REPORT.md:73** ("A differential
  fuzzer ... 31,165 exact checks gave no wrong row"). The fuzzer builds `vector` and `halfvec` only, and its latest
  run is P135 on fa58dd7. *Corrected (83):* "... all exact in once.py's and check.sql's cases; the differential
  fuzzer covers `vector` and `halfvec` only, not `sparsevec`, `bit` or sets of vectors (round 26, A4)." *Add (73):*
  "The latest fuzzer run is P135 (pg_proven fa58dd7); the code of rounds 23 to 25, column orders among it, has not
  been fuzzed, and check.sql last ran at a778dd5c (P132)."
- **B8. README.md:603-606:** "`int2`, `int4`, `int8`, `bool`, `date`, `timestamp` and `timestamptz` are kept as an
  int8 that orders as the type does, and their comparisons in WHERE (...; across int2, int4 and int8 too) are
  answered in the index." *Add:* "Comparisons across `date`, `timestamp` and `timestamptz` are not: `timestamp_col >
  now() - interval '7 days'` (now() is a timestamptz) goes to the executor. Write `localtimestamp`, or cast the bound
  to the column's type (round 26, A10)."
