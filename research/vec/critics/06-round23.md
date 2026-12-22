# Red team round 23 (2026-12-15)

*What is being done with each item (JOURNAL P135):* A1 confirmed in Postgres 18.7's planner source; a fix is under
test (a scan with no ORDER BY and no `==>` query hands the executor every page; once.py X42; V8 and V9 change with
it). A2: a change under test makes the first map's whole read answer a cancel and `statement_timeout` (X43);
concurrent first reads are documented, not merged into one. A5: a change under test makes `proven_files()` list
removed files a process still maps (X45). A6: a test is queued (X44). A10: two fuzzer forms with no ORDER BY by
distance are queued. A3, A4, A9 and overclaims B1 to B3 and B5 went into REPORT. A7, A8 and A11 are open.

A sub-agent read REPORT's objections table (REPORT.md:69-114), the critics of rounds 1 to 22, pg_proven's
README, tests/once.py (116 tests, by docstring), tests/fuzz.py, sql/check.sql, the JOURNAL from P128 on, and
the parts of src/*.rs and of the Postgres 18.7 source under /root/vecbench/src that the items below need. It
ran nothing. Every "predicted" result below comes from reading code, not from a run. Items in flight
(erase_removed, proven_measure_recall, Patroni, Postgres 17, PITR with cache_dir, the power-cut, suite and
fuzzer runs on the newest build) and the two accepted limits (managed services, maturity) are left out.

## A. Objections, ranked by harm in a sales cycle

### A1. "A plain `DELETE FROM docs WHERE tenant_id = 7` left rows behind." (wrong answer)

**Buyer's words.** "We set `enable_seqscan = off`, as pgvector's troubleshooting notes say to, so the planner
uses the vector index. With your index, a count by tenant comes back short, and our tenant-erasure job
leaves the tenant's not-yet-embedded documents in the table."

**What the docs and tests say.**
- NULL vectors, and zero vectors under cosine, are not indexed (README.md:17-19; am.rs:1101-1102 and
  am.rs:1113-1116 in the build; am.rs:1825 in inserts). The README states the effect only for an ordered
  scan whose LIMIT exceeds the indexed rows (README.md:17-19).
- The index answers a scan with no ORDER BY by bitmap: `amgetbitmap` (am.rs:47, am.rs:6362-6374) returns
  the indexed rows that may pass the filter quals (am.rs:5714-5716). pgvector's HNSW and IVFFlat have no
  `amgetbitmap`, so they never answer a query that has no ORDER BY.
- amcostestimate means to keep such paths out: "Without an ORDER BY the index answers a ==> query on its
  first column, and nothing else" (am.rs:2770). It prices them at 1e12 and, on Postgres 18, sets the index
  path's `disabled_nodes = 2` (am.rs:2769-2779).
- Postgres 18.7's `cost_bitmap_heap_scan` sets the bitmap heap path's `disabled_nodes` from
  `enable_bitmapscan` alone and drops the index path's count
  (/root/vecbench/src/postgresql-18.7/src/backend/optimizer/path/costsize.c:1112). With `enable_seqscan =
  off`, the sequential scan has one disabled node and the proven bitmap path has none, so the bitmap path
  wins at any cost. once.py V8 relies on exactly this: with `enable_seqscan = off` it requires "Bitmap Index
  Scan on items_ix" for `SELECT count(*), sum(id) FROM items WHERE cat = 3` (once.py:4680-4691, 4712).
- V8 and V9 load their tables with `load()`, which writes no NULL and no zero vector (once.py:199-213).
  The fuzzer has NULL and zero vectors (fuzz.py:150-151) and runs half its index queries with
  `enable_seqscan = off` (fuzz.py:1021-1022), but every query it makes has an ORDER BY by distance
  (fuzz.py:299-311, 314-324, 938-939). No test runs a filter-only query over NULL or zero vectors.
- The project's own tests use `enable_seqscan = off` to force the index (once.py:226-227; check.sql:53).

**Gap.** Suspected code fault on Postgres 18: any SELECT, UPDATE, DELETE or foreign-key cascade whose only
indexable quals are on proven filter columns, in a session with `enable_seqscan = off` and no other index on
those columns, reads through the proven bitmap and skips every row whose vector is NULL (or zero, under
cosine). An `ON DELETE CASCADE` foreign key on such a column would then leave orphans that violate the
constraint. Postgres 17 is not affected: there the path costs 1e12 against the disabled sequential scan's
1e10 (README.md:67-69).

**Test (under 2 minutes).** Postgres 18.7, current build:
```sql
CREATE TABLE docset (id int PRIMARY KEY);
INSERT INTO docset SELECT generate_series(0, 49);
CREATE TABLE docs (id int PRIMARY KEY, tenant int REFERENCES docset ON DELETE CASCADE, embedding vector(64));
INSERT INTO docs SELECT i, i % 50,
  CASE WHEN i % 7 = 0 THEN NULL
       WHEN i % 11 = 0 THEN array_fill(0::real, ARRAY[64])::vector
       ELSE (SELECT array_agg(sin(i * j + j))::vector FROM generate_series(1, 64) j) END
FROM generate_series(1, 20000) i;
CREATE INDEX docs_ix ON docs USING proven (embedding vector_cosine_ops, tenant);  -- no other index on tenant
ANALYZE docs;
SELECT count(*) FROM docs WHERE tenant = 0;                     -- reference, sequential scan
BEGIN;
SET LOCAL enable_seqscan = off;
EXPLAIN SELECT count(*) FROM docs WHERE tenant = 0;             -- look for Bitmap Index Scan on docs_ix
SELECT count(*) FROM docs WHERE tenant = 0;
DELETE FROM docs WHERE tenant = 0;
SET LOCAL enable_seqscan = on; SET LOCAL enable_bitmapscan = off; SET LOCAL enable_indexscan = off;
SELECT count(*) FROM docs WHERE tenant = 0;                     -- rows the DELETE left
ROLLBACK;
-- the cascade, in a new session (the RI query is planned at its first use):
BEGIN; SET LOCAL enable_seqscan = off; DELETE FROM docset WHERE id = 3;
SET LOCAL enable_seqscan = on; SELECT count(*) FROM docs WHERE tenant = 3; ROLLBACK;
```
**Expected if pg_proven is right:** the two counts are equal; the DELETE leaves 0 rows; the cascade leaves 0
rows. **Predicted:** the index plan's count is short by the tenant's NULL and zero-vector rows (88 of 400:
57 NULL, 31 zero), and the DELETE and the cascade leave those rows.

### A2. "After a restart, every pooled connection re-reads your whole index before it answers." (slow / availability)

**Buyer's words.** "Any restart, or a crash of one backend (an OOM kill), reconnects our pool of 100
connections at once. Each one reads the whole 7 GB cache before its first answer, our statement timeouts do
not stop it, and with less memory than the cache each one reads it from disk."

**What the docs and tests say.**
- The note that a file is sound lives in shared memory, so "a restart, and the reinitialisation after a
  backend crashes, start from nothing, and each file is read whole once more" (verified.rs:12-16;
  README.md:347-355).
- The first map reads the file whole in `map_cache` with `checksum`, which checks for no interrupt
  (store.rs:2757-2772, store.rs:2108-2110). The other whole-file reads tick `check_for_interrupts`
  (store.rs:2912, store.rs:3009). Nothing makes a second backend wait for the first: `find` calls
  `open_named`, which calls `map_cache`, with no lock (once.rs:351-356, once.rs:422-450).
- REPORT.md:86 times one first connection (1.9 to 2.1 s at 10M; 0.36 s with `proven.preload`) and says
  "later ones take 15 to 54 ms". `proven.preload` is off by default (README.md:240), and its launcher maps
  caches at server start while clients connect (README.md:250-254). The memory-budget runs timed one client
  after a warm-up (README.md:286-289; REPORT.md:91).

**Gap.** No test of concurrent first connections after a restart or a crash reinit. Predicted: N backends
read N copies (CPU, and disk where the cache does not fit in memory), and each read overruns
`statement_timeout` and ignores `pg_cancel_backend`.

**Test (under 8 minutes).** A 1M-row `halfvec(768)` table with a proven index (pg-fold's `cohere_1m_s`,
JOURNAL.md:12073-12074; 608 MB cache), or 300,000 Cohere rows (175 MB cache, README.md:88-89).
`log_min_messages = debug1`, `proven.preload = off`.
1. `pg_ctl restart -m fast`. Open 64 connections at once (threads). Each runs `SET statement_timeout =
   '100ms'` and one exact `SELECT id ... ORDER BY embedding <=> $1 LIMIT 10`. Record each latency and error.
   Count "read it whole and found it sound" lines in the log since the restart.
2. Repeat with `kill -9` of one idle backend in place of the restart (a crash reinit).
3. Repeat step 1 with the server in a memory cgroup smaller than the cache plus shared buffers
   (`systemd-run --scope -p MemoryMax=768M`, shared_buffers 128 MB, the 1M table), 16 connections; read
   `io.stat` rbytes of the cgroup.

**Expected if pg_proven is right:** one whole read in the log; every query answers or is cancelled within
about 100 ms plus one 32 MB tick; in step 3 about one cache size read from disk. **Predicted:** up to 64
whole reads; first-query latencies near 64 x 0.15 s / 4 cores, about 2.4 s at 1M (about 30 s at 10M);
timeouts overrun by seconds; in step 3 up to 16 x 0.6 GB read.

### A3. "Your fix for filters that match nothing is off for the index shapes pgvector told us to use." (slow)

**Buyer's words.** "We index `embedding::halfvec(768)` and keep one partial index per collection, both as
pgvector's docs advise. A metadata filter that matches nothing takes 9 seconds on 1M rows, five times our
parallel sequential scan."

**What the docs and tests say.**
- The pass over the table ("drain") is what turns a filter that keeps almost nothing from 9.3 to 9.7 s into
  1.8 to 2.2 s on Cohere 1M (README.md:1577-1582, 1594-1595). It does not run when the index "has a
  predicate, holds sets or indexes an expression (`(embedding::halfvec(768))`), the table is not a heap
  table, or the query runs in parallel mode (a plan with parallel workers anywhere in it)"
  (README.md:1590-1593; am.rs:5753, am.rs:5756, am.rs:5768-5770).
- REPORT.md:114 gives "Filters that keep no row take 1.8 to 1.9 s" with no such condition. frameworks.py
  ran on a `halfvec(768)` column, not on an expression index (REPORT.md:114).
- once.py X16 checks that "A partial index never drains" for correctness (once.py:6402); nothing times it.

**Gap.** No timing of a selective executor filter on an expression index, a partial index, or a query whose
plan holds a Gather. Predicted: such a scan hands out every row, as before the drain existed.

**Test (under 8 minutes).** 200,000 Cohere rows as `vector(768)` with `meta jsonb` = `{"k": id % 1000}`.
Build, one at a time: (a) `USING proven (embedding vector_cosine_ops)`; (b) `USING proven
((embedding::halfvec(768)) halfvec_cosine_ops)`; (c) `USING proven (embedding vector_cosine_ops) WHERE id >=
0`. For each, 10 queries, exact: `WHERE meta->>'k' = 'none'` (0 rows) and `WHERE meta->>'k' = '7' AND id <
3000` (3 rows), `ORDER BY` the index's own distance expression (`AND id >= 0` for c), `LIMIT 10`. Reference:
the same with `enable_indexscan = off` (parallel sequential scan and sort).
**Expected if pg_proven is right:** (b) and (c) within 1.5 times (a), and no slower than the reference.
**Predicted:** (b) and (c) about 4 to 5 times (a) and several times the reference (README.md:1579-1582 scaled
to 200,000 rows).

### A4. "Our inner-product index starts rejecting INSERTs when our data drifts." (unsupported: write outage)

**Buyer's words.** "Our two-tower item embeddings are not normalized, and popular items get longer vectors.
pgvector and Qdrant take any norm. Your index throws errors into our INSERTs, and the fix is a REINDEX."

**What the docs and tests say.**
- Under inner product the index admits rows up to M, the longest row at build times `norm_headroom` (1.1),
  or 2 for an index given its segment by an insert; "An insert is refused, with an error, exactly when the
  index has a segment and the row is longer than M" (README.md:524-530; README.md:1689-1690;
  am.rs:2051-2058). check.sql:215-260 tests the refusal.
- REPORT.md:83 answers "It works only with limited data types" with "L2, cosine and inner product (`<#>`),
  all exact" and does not mention the refusal. REPORT.md:2949-2951 does.

**Gap.** A design limit absent from the objections table, with no test of its blast radius: during REINDEX
CONCURRENTLY an insert files its row in both indexes (README.md:1448-1450), so the old index still refuses
it; a `COPY` with one long row fails whole; the automatic rebuild never fires for it.

**Test (under 5 minutes).** 20,000 rows of `vector(64)` with norms spread from 0.5 to 1.0; `CREATE INDEX ...
USING proven (v vector_ip_ops)`; L = `SELECT max(sqrt(-(v <#> v)))`. (1) Insert one row of length 1.15 L.
(2) In a second session start `REINDEX INDEX CONCURRENTLY`; retry the insert every 100 ms; record failures
until the swap. (3) After the swap insert a row of 1.3 L. (4) `COPY` 10,000 rows, one of length 1.15 L.
Control: the same on pgvector HNSW `vector_ip_ops`.
**Expected per the README (the gap to quantify):** (1) fails with SQLSTATE 22003 and a HINT to REINDEX; (2)
fails until the swap; (3) fails again; (4) loads nothing. HNSW: no failure. Report the seconds of refused
writes.

### A5. "Idle connections fill our disk with deleted index files you cannot see." (ops / disk)

**Buyer's words.** "Our pools keep connections idle for minutes. Each one holds the cache file of the fold it
last searched, after you deleted it. At 10M rows that is 7 GB each. `du` and your `proven_files()` show
nothing; `df` fills up."

**What the docs and tests say.**
- A backend replaces its map of an index's cache when it next uses the index and sees a new fold
  (store.rs:1552-1554). A fold unlinks the replaced file after `proven.replaced_cache_keep` (README.md:331-
  335). For a dropped index the README says "an idle session holds it until then" (README.md:480-481); it
  says nothing about folds. No timer or signal releases maps in idle backends (the only timeouts are in
  reindex.rs:363, 711, 1041).
- `proven_files()` lists files in the directories (README.md:872-880), so it cannot see deleted files that
  are still mapped. REPORT.md:90 sizes the disk at 2 to 3 caches. The soaks kept their readers busy (JOURNAL
  P111; JOURNAL.md:12114-12136), so every backend remapped at once.

**Gap.** No test with idle backends across folds. Predicted: each idle backend pins one stale cache.

**Test (under 6 minutes).** 300,000 rows (175 MB cache), `proven.replaced_cache_keep = 0`. Open 6
connections. For i in 0..5: insert 20,000 rows, `SELECT proven_fold('t_ix')`, then connection i runs one
query and stays idle. Then: `df` on the data volume; for each backend, the sizes of `(deleted)` entries in
`/proc/<pid>/map_files`; `SELECT sum(bytes) FROM proven_files()`.
**Expected if pg_proven is right:** deleted-but-mapped bytes at most one cache, or released within a stated
time. **Predicted:** about 5 stale caches pinned (about 1 GB here; 35 GB at 10M) until each connection runs a
query or ends.

### A6. "A routine column-widening migration turned every replica into sequential scans." (slow / untested)

**Buyer's words.** "We ran `ALTER TABLE docs ALTER COLUMN tenant_key TYPE varchar(64)`. Postgres kept the
index's storage, yet every node dropped your cache and served sequential scans until it rebuilt."

**What the docs and tests say.**
- A cache is named by the index's OID and file number (README.md:490-495; store.rs:1969). A binary-coercible
  type change (varchar(36) to varchar(64), numeric(10,2) to numeric(12,2), varchar to text) makes Postgres
  drop the index and create a new one with a new OID that reuses the old file number, and skip the build.
  So the new index has the old pages and no cache of its name.
- The README lists the commands that give an index a new file (README.md:470-475) and guesses at pg_repack's
  case (README.md:490-495). It does not mention ALTER COLUMN TYPE. A node with no cache prices the index out
  and serves sequential scans until a worker makes the cache from the table (README.md:162-164, 221-225).
- No test: the only ALTER COLUMN in once.py and check.sql is SET STORAGE (once.py:719; check.sql:985).

**Gap.** An unrun code path (new OID, old pages, no `ambuild`) on every node, and an undocumented
sequential-scan window: about 4 s idle at 300,000 rows, 27 to 32 s under load (README.md:148-151), about 3
minutes at 10M (README.md:328-329).

**Test (under 6 minutes).** A primary and a standby; 300,000 Cohere rows with `tag varchar(36)` and `price
numeric(10,2)`; `CREATE INDEX t_ix ON t USING proven (embedding halfvec_cosine_ops, tag, price)`. Note
`oid, relfilenode` of t_ix. With 50 exact queries a second on each node (`statement_timeout = '500ms'`, plans
logged): `ALTER TABLE t ALTER COLUMN tag TYPE varchar(64)`; note `oid, relfilenode` again; record seconds of
sequential-scan plans and timeouts on each node, `proven_rebuilds`, and `proven_files()` (orphans). Repeat with
`price TYPE numeric(12,2)`. Then 100 exact queries filtered on tag and price against a sequential scan in one
snapshot, on both nodes.
**Expected if pg_proven is right:** the cache is kept or taken over without a table read; no sequential-scan
plan and no timeout; 0 differ; no orphan file. **Predicted:** a new OID with the same file number; each node
rebuilds from the table with sequential scans meanwhile; 0 differ.

### A7. "On our read replicas your index turns query cancels into dropped connections." (availability)

**Buyer's words.** "Our replicas run with `hot_standby_feedback = off`, as most do. When vacuum on the primary
conflicts with a query that hits your filter rescue, Postgres ends the whole session, not the query."

**What the docs and tests say.** The drain runs in a subtransaction; "On a standby, a recovery conflict during
the read ends the session, not the query (Postgres raises it as FATAL inside a subtransaction)"
(README.md:1606, 1611-1613). once.py R9 tests recovery conflicts for the rebuild worker (once.py:793), not for
a query's drain. Nothing in REPORT's table mentions it.

**Gap.** A documented change of Postgres's failure mode on replicas, never measured.

**Test (under 6 minutes).** A primary and a hot standby, `hot_standby_feedback = off`,
`max_standby_streaming_delay = 0`; 200,000 rows with `meta jsonb`. On the standby, one connection loops
`SELECT id FROM t WHERE meta->>'k' = 'none' ORDER BY embedding <=> $1 LIMIT 10` (a drain). On the primary,
every 2 s: delete 500 random rows and `VACUUM t`. Run 3 minutes. Count, on the standby, ERRORs with SQLSTATE
40001 (session alive) and lost connections. Control: the same query with `enable_indexscan = off`.
**Expected if pg_proven is right:** every conflict cancels the query and the session stays. **Predicted:**
some conflicts end the session.

### A8. "Your automatic REINDEX breaks our migration tooling and starves autovacuum." (ops)

**Buyer's words.** "Our migrations run with `lock_timeout = '500ms'`, and we have the odd idle-in-transaction
session. Your background REINDEX CONCURRENTLY makes the migrations fail, and while it waits on an old
snapshot it holds the table, so autovacuum skips it."

**What the docs and tests say.** The worker yields to a session that waits `deadlock_timeout` for its lock;
"a session that does not wait that long (`NOWAIT`, or a `lock_timeout` below `deadlock_timeout`) fails
instead" (README.md:799-803). It waits up to an hour for any one lock (README.md:811); "While it holds the
table, autovacuum passes over that table" (README.md:815-816); it retries 1, 2 and 4 minutes later, then
hourly (README.md:818-821). once.py A2 and A4 test yielding and deadlocks (once.py:3700, 3841); no test holds
an old snapshot through the rebuild's wait or runs a migration with a short lock_timeout.

**Gap.** The worker's waits inside REINDEX CONCURRENTLY (for older snapshots) hold ShareUpdateExclusiveLock on
the table for up to an hour each, untested.

**Test (under 8 minutes).** 200,000 rows, `proven.reindex_growth = 2`, `deadlock_timeout = 1s`,
`autovacuum_naptime = 10s`, `log_autovacuum_min_duration = 0`. Session X: `BEGIN ISOLATION LEVEL REPEATABLE
READ; SELECT 1 FROM t LIMIT 1;` then idle. Load 200,000 more rows so the worker starts. Then: (1) delete
50,000 rows and watch `last_autovacuum` and the log for 5 minutes; (2) `SET lock_timeout = '500ms'; ALTER
TABLE t ADD COLUMN c int;` (3) the same with `'2s'`.
**Expected if pg_proven is right:** autovacuum runs on t; both migrations succeed. **Predicted:** autovacuum
skips t while X stays open; (2) fails with a lock timeout; (3) succeeds by cancelling the worker.

### A9. "Our filters are enums and geography." (unsupported)

**Buyer's words.** "Status, type and region are Postgres enums, and half our searches are 'near me'. Qdrant and
Weaviate filter geo inside the search. You cannot index either."

**What the docs and tests say.** The filter classes cover integers, bool, date, timestamp, timestamptz, float,
numeric, uuid, text, arrays and jsonb (am.rs:154-228). README.md:1760-1762 leaves "anything that orders neither
as an int8 nor as a float8 and is not uuid, text or an array" to the executor; REPORT.md:83 names only
`char(n)`, `interval` and `money`. An enum orders by a float4 sort order; it has no class. No test or
measurement uses enums, ranges or PostGIS.

**Gap.** Common enterprise filter types missing from the docs' list; geo filters fall to the executor and,
when selective, to the drain or its absence (A3).

**Test (under 6 minutes).** `CREATE TYPE st AS ENUM ('draft', 'published', 'archived')`; 200,000 rows with
`status st` (0.5% published) and `loc point`. (1) `CREATE INDEX ON e USING proven (embedding vector_cosine_ops,
status)`. (2) If refused, index `(status::text)` and `EXPLAIN` `WHERE status = 'published' ORDER BY ...
LIMIT 10`: is the filter in Index Cond? (3) Time exact and `proven.recall = 0.95` against an `int4` status
code in the index; (4) time `WHERE loc <@ circle '((0,0),r)'` keeping 0.1%.
**Expected if supported:** (1) succeeds, the filter is in Index Cond, times near the int4 code's.
**Predicted:** (1) fails with "no default operator class"; (2) the filter stays in the executor; (3) and (4)
several times slower than the int4 filter.

### A10. "Your fuzzer only ever asks one kind of question." (overclaim / test gap)

**Buyer's words.** "Your consistency answer leans on 31,165 fuzzer checks. Every one is a single-table SELECT
ordered by distance. It never asks a filter-only query, an UPDATE or DELETE, a partitioned table or a join,
and it missed A1."

**What the docs and tests say.** REPORT.md:73 cites the fuzzer for "It is fast only because it gives up
consistency". Its forms all order by distance (fuzz.py:938-939, 299-311, 314-324); its schema is one plain
table (fuzz.py:262-270); its filter columns leave out date, timestamp, timestamptz, bool, float4 and jsonb
(fuzz.py:217; `meta` is queried but never a filter column); its cursors fetch forward and ABSOLUTE only
(fuzz.py:405-417).

**Gap.** The evidence for exactness covers ordered reads only.

**Test (8 minutes of fuzzing).** Add three forms to fuzz.py: `filter_only` (`SELECT id FROM t WHERE <conds>`
and `SELECT count(*)`, which with the existing `noseq` mode will take the proven bitmap); `dml` (`DELETE FROM t
WHERE id IN (SELECT id FROM t WHERE <conds> ORDER BY d LIMIT n) RETURNING id`, run and rolled back, compared
with the oracle's); `partitioned` (t as 4 hash partitions by id). Add date, timestamptz and jsonb to the filter
pool. Run `python -I tests/fuzz.py run --minutes 8`.
**Expected if pg_proven is right:** 0 failures. **Predicted:** failures in `filter_only` and `dml` under
`noseq` where NULL or zero vectors pass the filter (A1's class); none elsewhere.

### A11. "A missing query vector returns nothing through your index." (wrong answer, low harm)

**Buyer's words.** "When our embedding call fails we pass NULL. A sequential scan returns 10 rows; your index,
through a prepared statement, returns none."

**What the docs and tests say.** "ordering by distance to NULL: no row has one" returns before any row
(am.rs:5520-5522). A literal NULL is folded away by the planner, so only a generic plan with `$1` reaches the
scan. The fuzzer never makes a NULL query (fuzz.py:885-911); the README does not mention it.

**Gap.** A difference from the sequential scan under generic plans (PL/pgSQL functions, the sixth execution of
a prepared statement), undocumented and untested.

**Test (under 1 minute).**
```sql
SET plan_cache_mode = force_generic_plan;
PREPARE p(vector) AS SELECT id FROM docs ORDER BY embedding <=> $1 LIMIT 10;
EXPLAIN EXECUTE p(NULL);  EXECUTE p(NULL);
SET enable_indexscan = off; SET enable_bitmapscan = off; EXECUTE p(NULL);
```
**Expected if pg_proven is right:** 10 rows both ways (distances NULL, any rows). **Predicted:** 0 rows with
the index, 10 without.

## B. Overclaims

- **B1. REPORT.md:74** (row "It gives up concurrency"): "no lock of the index holds the writers back." The
  same sentence reports 5% of insert samples waiting on page content locks against VectorChord's under 1%
  (JOURNAL.md:12183-12186), the run did not record which buffers, and the README says "Concurrent inserts take
  turns on the metapage" (README.md:1731). *Corrected:* "At 16 writers, 65% of proven's insert samples waited
  on the WAL write lock and 5% on buffer content locks (VectorChord: under 1%). We did not record which
  buffers; inserts take turns on the index's metapage."
- **B2. REPORT.md:75** (row "It is fast only on Apple silicon"): "exact search now takes 18.7 to 18.9 ms of CPU
  and 22 to 30 ms a query ... a tie at best" with HNSW. On the release build, exact search on the `halfvec`
  index took a 43.5 ms median, 40 to 46 ms since 12-14, and 20 ms in a quick check on the `vector` index, cause
  unknown (JOURNAL.md:12085, 12090-12091). *Corrected:* "On the release build, exact search takes about 20 ms
  on a `vector` index and 40 to 46 ms on a `halfvec` index of the same rows (P134; the difference is not
  explained): slower than HNSW's 19.2 ms for 0.998."
- **B3. REPORT.md:2955-2958:** an index built empty "never raises an error into INSERT, VACUUM or CREATE
  INDEX." check.sql:251-260 tests that such an index, once grown, "refuses a longer one" with an ERROR, and
  README.md:20-22 and README.md:528-530 list other insert errors. *Corrected:* "Giving an empty index its
  segment never raises an error into the INSERT or VACUUM that does it. Later inserts can still fail: under
  inner product a row longer than M, under cosine a vector shorter than 1e-15 or longer than 1e15."
- **B4. README.md:17-19 and README.md:551-553:** the NULL and zero-vector caveat names only "a LIMIT larger
  than the indexed rows", and "so a filtered query is exact too" has no exception. A filter-only bitmap scan
  skips those rows (A1). *Corrected:* "NULL vectors, and zero vectors under cosine, are not indexed. An
  ordered scan whose LIMIT exceeds the indexed rows returns fewer rows, and a scan the planner runs through
  the index without an ORDER BY by distance (a bitmap scan on a filter column, which Postgres 18 can choose
  when enable_seqscan is off) leaves those rows out."
- **B5. REPORT.md:114** (limits column): "Filters that keep no row take 1.8 to 1.9 s ... by an exact scan that
  ends in a pass over the table in one process." The pass does not run for expression or partial indexes,
  non-heap tables, or plans with parallel workers (README.md:1590-1593; am.rs:5753-5770). *Corrected:* add
  "on an index of the column itself. On an expression index (pgvector's halfvec pattern), a partial index, or
  in a plan with a Gather, the pass does not run and the scan hands out every row: 9.3 to 9.7 s at 1M before
  the pass existed (README, 'A filter that keeps almost nothing')."
- **B6. REPORT.md:86** (row "It is hard to run"): "The first connection after a restart verifies the cache
  file once ... later ones take 15 to 54 ms." Every backend that maps the file before one has finished reading
  it reads it whole too, and that read does not answer a cancel or `statement_timeout` (verified.rs:12-16;
  store.rs:2766). *Corrected:* "After a restart or a crash reinit, each backend that maps a cache before the
  server has noted it reads it whole, without answering a cancel; once one backend has noted it, later ones
  take 15 to 54 ms. Concurrent first connections were not measured."
