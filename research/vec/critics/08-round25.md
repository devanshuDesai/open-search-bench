# Red team round 25 (2026-12-16)

A sub-agent read REPORT's objections table (REPORT.md:69-114) and its "Not done" list, the critics of rounds 21
to 24, pg_proven's README, the parts of src/*.rs the items below need (am.rs, reindex.rs, rebuild.rs, store.rs,
policy.rs, fold.rs, lib.rs), the docstrings of tests/once.py (X51 and X52 in full), tests/fuzz.py and
sql/check.sql by search, lab/vec/skewfilters.py, rls.py and hybrid.py, JOURNAL P107, P135 and P136, and the
Postgres 18.7 source for the planner's index matching and the relfilenumber map. It ran nothing. Every
"predicted" result below comes from reading code, not from a run. Line numbers are as of pg_proven 1793b00 with
the working tree of 02:24 UTC (README.md, src/) and 03:19 UTC (tests/once.py). Left out: the known open items
(round 24 A3, A4, A7; round 23 A8, A11; round 22 C2), except where an item below extends one and says so, and
the two accepted limits (managed services, maturity).

This round looked hardest at what earlier rounds covered least: feature parity with dedicated vector databases,
filters as applications write them, the migration path, security of the files outside the data directory, and
what a DBA can see.

## A. Objections, ranked by harm in a sales cycle

### A1. "We loaded our partitioned table in one statement. Most partitions' vector queries became full table reads, and stayed that way." (slow, near outage at scale; VERIFIED in code, timings predicted)

**Buyer's words.** "Our nightly ETL and our migration load a month's partition, or several tables, in one
transaction. Your docs say the index is rebuilt at the commit. One partition was. The other eleven answered every
vector query by reading the whole partition in one process, for days, and EXPLAIN still said Index Scan."

**What the docs and tests say.**
- An index created empty, or truncated, in the loading transaction keeps every row as a vector until the commit.
  Past `maintenance_work_mem` and 4 x 10,000 rows it is "too big to grow" (am.rs:3472-3485). The insert asks for
  a rebuild at each 1,024-row step (am.rs:2255-2266). README.md:759-761: "the rebuild worker rebuilds the index
  at the commit"; REPORT.md:92 says the same.
- That rebuild is the automatic REINDEX worker of reindex.rs, not the cache rebuild worker that
  `proven.max_rebuild_workers` caps. "One such worker runs at a time on a server" (reindex.rs:34-35). At commit,
  `at_end` calls `start` for each index the transaction asked for (reindex.rs:257-262). `start` returns and does
  nothing when any worker on the server is running or starting (reindex.rs:272-282). There is no queue, and the
  dropped request is not logged.
- So within one commit the first index gets the worker and every other index is dropped. A new request comes
  only from more inserts into that index (at its next 1,024-row step), from a vacuum's cleanup (am.rs:2682-2684,
  3530-3532) or from `proven_fold`. Autovacuum's insert threshold vacuums a freshly loaded partition once. If a
  REINDEX runs anywhere on the server when that vacuum commits, the request is dropped again, and autovacuum does
  not come back until 20% more rows arrive. A partition of past data never gets them.
- A transaction that ends with PREPARE TRANSACTION drops its requests outright: "A transaction that prepares for
  two-phase commit drops them ... and a later fold asks again" (reindex.rs:247-249, 254-258). An index with no
  segment has no fold. Citus commits multi-shard writes with two-phase commit, and XA transaction managers do
  the same. (REPORT.md:85 names Citus as the sharding route, untested.)
- Until it is rebuilt, each scan "reads the table" (am.rs:5788-5803), a pass in one process: 0.87 s a million
  rows (README.md:222-224), so about 9 s at 10M rows. Unlike an index whose cache is missing, this index is not
  priced out: `cache_ready` returns true for an index with no segment (rebuild.rs:236-240; am.rs:2776-2793). The
  planner keeps the index plan, never a parallel sequential scan; X51 checks for exactly that plan during this
  phase (once.py:9837-9894). The pass is not capped by `proven.rebuild_passes` either (compare the no-cache path,
  am.rs:5749-5783), so every concurrent query reads the whole table. Under SERIALIZABLE it locks the whole index
  (am.rs:5793-5795).
- The worker is held busy by any one large REINDEX CONCURRENTLY (1,060 s at 10M, REPORT.md:89) and by its waits
  for older snapshots, up to an hour for each (reindex.rs:42).
- X51 loads one table, commits normally, and has nothing else running. No test loads two indexes in one
  transaction, ends a load with PREPARE, or loads while a REINDEX runs.

**Gap.** A bulk load into N partitions or N tables in one transaction, as ETL jobs, migration tools, `COPY
parent` and logical replication's table sync run it, leaves N-1 of them with no segment. Each query on those is a
sequential scan in one process, with the index's plan, and nothing tells the DBA (A8). The same happens to any
such index whose request meets a busy worker.

**Test (under 9 minutes).** Postgres 18.7 at defaults (`maintenance_work_mem` 64 MB), `log_min_messages = debug1`.
(a) `autovacuum = off`. `CREATE TABLE docs (id int, v vector(384)) PARTITION BY HASH (id)` with 6 partitions;
`CREATE INDEX ON docs USING proven (v vector_l2_ops)`. In one transaction, insert 270,000 rows with X51's
generator (45,000 a partition, 70 MB of vectors each), then COMMIT. For 5 minutes, every 5 s: the count of
`proven reindex` workers in `pg_stat_activity`, and `built_rows` of each partition's index (`proven_index_info`).
Then 10 exact queries on each partition with `client_min_messages = debug1`: the plan, the time, the "keeps too
many rows as vectors" note and `pg_stat_user_tables.seq_scan`. Then 8 concurrent exact queries on one partition
that has no segment.
(b) X51's single-table load, ending in `PREPARE TRANSACTION 'p'; COMMIT PREPARED 'p'` (`max_prepared_transactions
= 2`), autovacuum off.
(c) (a) again with autovacuum on and `autovacuum_naptime = 10s`.
(d) Session X: `BEGIN ISOLATION LEVEL REPEATABLE READ; SELECT count(*) FROM a;`, then idle. With
`proven.reindex_growth = 2`, grow table `a` past twice its build so the worker starts (its REINDEX then waits for
X's snapshot). Run X51's load on table `b`. Wait 3 minutes, end X, wait 3 more.
**Expected if pg_proven is right:** every loaded index has a segment within minutes, or its queries take the
parallel sequential scan meanwhile. **Predicted:** (a) one worker; one partition rebuilt; five stay at
`built_rows = 0` for the whole run, each of their queries shows "Index Scan" with the DEBUG1 note and one more
`seq_scan`, and the 8 concurrent queries each read the whole partition. (b) no worker at all; the index has no
segment at the end. (c) two to four of six rebuilt, the rest still without a segment at 8 minutes. (d) `b` is
never rebuilt, also after X ends.

### A2. "Your tenant numbers come from one tenant asked 200 times. Our 10,000 tenants each ask once." (slow, overclaim; VERIFIED in docs and scripts, the cost past 1M scaled)

**Buyer's words.** "Each request in our SaaS carries its own tenant id, and most also filter `created_at > now() -
interval '30 days'`. Behind PgBouncer every backend serves every tenant. Your sub-millisecond tenant search
assumes the backend has seen that tenant a moment ago."

**What the docs and tests say.**
- Filter columns are kept as 8 bytes a row. A filter becomes a bitmap of rows. "A backend keeps the bitmaps of
  its last eight sets of filter values, so a filter it has seen does not read the columns, 8 bytes a row each,
  again" (README.md:597-601).
- "A filter value that a backend has not seen yet still costs about 0.35 ms for its bitmap. The 8-bytes-a-row
  column format causes that cost. A narrower format would need a REINDEX" (REPORT.md:898-899). That is at 1M
  rows, for one column.
- Every filter timing in REPORT asks one value for all its queries: "The filter is `id % N = 7`, on 200 queries"
  (REPORT.md:834, 904-905); skewfilters.py fixes `tenant = 1000`, `tags @> ARRAY[1]` and the others for all 100
  queries (lab/vec/skewfilters.py:58-67); rls.py uses three fixed tenants. After the first query, every timed
  query found its bitmap in the cache.
- REPORT's headline: "with 100 rows a tenant, 0.48 ms against the b-tree's 0.70" (REPORT.md:87), and "for small
  tenants the competition is a b-tree, not a vector index" (REPORT.md:88).

**Gap.** Where each query brings a new tenant, or a new time window (`now()` changes every transaction, so a
sliding window never repeats), each query reads 8 bytes a row of each filtered column. At 1M that is about
0.35 ms a column: proven's 100-row tenant becomes about 0.83 ms, and the b-tree's 0.70 ms wins. The cost grows
with the rows: about 3.5 ms a column at 10M and 35 ms at 100M, where a b-tree plan for a small tenant stays near
1 ms. Qdrant's tenant index does not read every point's payload for each query.

**Test (under 8 minutes).** 300,000 Cohere rows in `halfvec(768)` (once.py's `big()` shape), with `tenant int =
id % 10000` (30 rows each), `created date` spread over three years and `tags int[]`. One index `USING proven
(embedding halfvec_cosine_ops, tenant, created, tags)`; a copy of the table with only a b-tree on `tenant` as the
control. From one connection, 2,000 exact queries, LIMIT 10: (a) `tenant = 7` each time; (b) a random tenant each
time; (c) as (b), and `created > current_date - $d` with d random from 1 to 365; (d) nine tenants in turn (one
more than the cache holds). Median and p95 of each. Repeat (a) and (b) on the first 100,000 and 200,000 rows to
fit the slope.
**Expected if REPORT's numbers hold for real traffic:** (b), (c) and (d) within 10% of (a). **Predicted:** (b) and
(d) about 0.1 ms above (a), (c) about 0.2 ms above, each difference linear in the rows (0.35 ms a million rows a
column); the b-tree control near 0.5 ms and flat in the rows.

### A3. "Our document permission is `owner_id = $u OR team_id = ANY($teams) OR is_public`. With you it takes two seconds a million rows." (slow; VERIFIED in code, times predicted)

**Buyer's words.** "Qdrant's `should` and Elasticsearch's `bool.should` filter inside the search. Every ACL we
have is an OR across columns, our work queue is `WHERE processed_at IS NULL`, and our ORM writes booleans bare."

**What the docs and tests say.**
- The index answers comparisons on single filter columns, combined with AND (README.md:576-603). The access
  method sets `amsearcharray` but not `amsearchnulls` (am.rs:25-32). Postgres matches an OR to an index column
  only when it can make it `= ANY` on that one column (Postgres 18.7 indxpath.c:3287-3297), and an `IS NULL`
  only for an access method with `amsearchnulls` (indxpath.c:2763). So an OR across columns, `IS [NOT] NULL`, a
  bare boolean, `NOT IN`, and `<>` on hashed columns stay filters above the index. README.md:602 names the last
  three; it never mentions OR or `IS NULL`.
- A filter the index does not hold is checked on each row the scan hands out. When it keeps almost nothing, the
  scan ends in a pass over the table: 1.8 to 2.2 s on Cohere 1M (README.md:1678-1680), against 0.48 to 0.72 ms
  for a filter the index holds (REPORT.md:87). JSONB filters that keep 1% to 0.1% took 83 to 204 ms
  (README.md:1749-1752).
- No test or benchmark times an OR across filter columns or an `IS NULL` on one; frameworks.py and fuzz.py have
  no OR filter.
- Round 24's A3 covered an OR with a subquery, where the pass does not run at all. Here it runs; the cost is the
  pass itself.

**Gap.** A selective OR across two columns that the index holds is 100 to 3,000 times slower than either half
alone, and grows with the table: about 20 s at 10M for a user who can see few documents. A UNION ALL of one
ordered query per OR term, merged by distance, keeps each term in the index, but the README does not say so.

**Test (under 6 minutes).** 200,000 Cohere rows in `halfvec(768)` with `owner int`, `team int`, `is_public bool`
and `processed_at timestamptz`: owner 1 owns 20 rows, team 7 has 20, 20 rows are public and 20 have no
`processed_at`, all placed at random. Index `USING proven (embedding halfvec_cosine_ops, owner, team, is_public,
processed_at)`. 20 exact queries of each form, LIMIT 10, and EXPLAIN ANALYZE once: (1) `owner = 1`; (2) `owner =
1 OR team = 7`; (3) `owner = 1 OR is_public = true`; (4) `processed_at IS NULL`; (5) form (2) as `(SELECT ...
WHERE owner = 1 ORDER BY d LIMIT 10) UNION ALL (SELECT ... WHERE team = 7 ORDER BY d LIMIT 10) ORDER BY d LIMIT
10`; (6) form (2) at `proven.recall = 0.95`, with its recall.
**Expected if pg_proven matched Qdrant here:** (2) to (4) within 3 times (1). **Predicted:** (1) and (5) take 0.5
to 1 ms; (2) to (4) show the condition under "Filter", not "Index Cond", and take 0.3 to 0.5 s each (the pass
over the table); all exact.

### A4. "Our security review found your cache files outside every control we use: ownership, quotas and temp limits." (security; VERIFIED in code)

**Buyer's words.** "We set `proven.cache_dir = '/dev/shm/pg_proven'` as your README shows. After a reboot another
login on the host made that directory first, and could then delete or swap our cache files. Separately, a
reporting role with only CONNECT filled our data volume with temporary tables' vector indexes, though our
`temp_tablespaces` live on another disk."

**What the docs and tests say.**
- The README's example is `proven.cache_dir = '/dev/shm/pg_proven'` (README.md:445-448; the GUC's own text says
  "/dev/shm, say", lib.rs:259-266). /dev/shm is writable by every user and is empty after each boot. The server
  uses `<cache_dir>/<system identifier>-<hash of the data directory's path>` (store.rs:1810-1814, 1949-1955) and
  makes missing directories with `create_dir_all` (store.rs:1045, 2278, 2408, 3483). It checks neither the owner
  nor the mode of a directory that exists. README.md:455-457 says the server makes the directory "for its own OS
  user only", which holds only when the server is the one that makes it.
- Cache and temporary files are opened with create and truncate, without O_EXCL or O_NOFOLLOW (store.rs:1055,
  2033, 2279, 2409); lock files with create, also following symlinks (store.rs:861). Temporary names are predictable: `pgsql_tmp<cache name>.<kind>tmp.<pid>`
  (store.rs:2175-2185), and a cache made again from the table takes the name of the one it replaces. The system
  identifier is readable by any role: Postgres 18.7 does not revoke `pg_control_system()` from PUBLIC.
- The sweep runs `remove_dir_all` on every entry of a root whose name is a number that is not a database of this
  cluster (store.rs:2675-2681).
- A cache's checksum is unkeyed sums of 32-bit lanes (README.md:494-499). It finds damage, not a crafted file.
- Any role with the default TEMP privilege can create a temporary table and a proven index on it: Postgres
  checks no privilege on access methods or operator classes, and CREATE in the session's temporary schema
  follows TEMP. The cache goes to `cache_dir` or `$PGDATA/pg_proven` whatever `temp_tablespaces` says
  (store.rs:1810-1819; README.md:438-441). `temp_file_limit` counts the build's spool, not the cache.
- X41 and the other `cache_dir` tests use directories the test makes for the server's user. No test uses a
  directory another user owns, or a temporary table's index made by a role without CREATE.

**Gap.** On a host with other logins (a shared database host, a CI runner, a sidecar in the pod), a user who wins
the race after a reboot owns the cache's parent directory. That user can delete caches (each node then rebuilds
from the table), replace them with crafted files that pass the checksum (wrong rows from an exact search), or
plant symlinks at the temporary names so that the server truncates and overwrites a file it can write, such as a
relation file. Postgres refuses a data directory with the wrong owner or mode for this reason. Separately, any
role that can connect can put cache files on the data volume, or in RAM, outside `temp_tablespaces` and
`temp_file_limit`.

**Test (under 6 minutes).** (a) As root, `runuser -u nobody -- mkdir -m 0777 /dev/shm/pgp_t`. A node with
`proven.cache_dir = '/dev/shm/pgp_t'`; build a 20,000-row index. As nobody: list the directory; rename the
cluster's directory and make a 0777 one under its name; remove the cache file in it; for pids from the current
maximum to 3,000 above it, plant symlinks to a canary file owned by the server's user at the temporary names
`TempFile::new` makes for that cache (store.rs:2181-2182); run an exact query. (b) `CREATE ROLE r LOGIN` with no
grant but CONNECT, and `temp_tablespaces` on another directory. As r, three times: a temporary table of 100,000
`vector(768)` rows and a proven index on it. Record `du` of `$PGDATA/pg_proven` and of the temp tablespace.
**Expected if pg_proven is right:** the server does not use a cache directory it does not own or that others can
write, says so in the log, and falls back to `$PGDATA/pg_proven`; a temporary table's cache follows
`temp_tablespaces` or counts against a limit. **Predicted:** (a) the server writes into nobody's directory, nobody
removes and renames its files, and the rebuild truncates the canary. (b) about 3 x 70 MB in `$PGDATA/pg_proven`
while the session lives, and only index pages in the temp tablespace.

### A5. "We moved off RDS by logical replication. One vector your index refused stopped the subscription, and RDS's disk filled with WAL." (outage on the source; refusal VERIFIED in code, replication effect SUSPECTED)

**Buyer's words.** "We cannot install you on RDS, so we replicate into a self-hosted node. Our recommender's item
vectors are not normalized. Two days in, the subscriber refused one row, stopped applying, and the slot on RDS
kept every WAL file after it."

**What the docs and tests say.**
- Logical replication is how a team on a managed service, which cannot install pg_proven (REPORT.md:103), moves
  to self-hosted Postgres without downtime.
- An insert into an inner-product index is refused when the row is longer than M, and under cosine when its
  length is below 1e-15 or above 1e15 (am.rs:816-822, 1866-1879, 2069-2075). The HINT says "REINDEX it, which
  admits the rows it then holds". On a subscriber the refused row is not in the table, so a REINDEX admits it only
  if it is at most 1.1 times the longest row held.
- M is the longest row times 2 when an index created empty gets its segment from an insert or vacuum, but times
  `norm_headroom` (1.1) for CREATE INDEX and REINDEX (README.md:567-571; am.rs:1733 against 3494 and 3581). The
  automatic REINDEX at 4 times growth, and since 31a2782 the rebuild after a load in the creating transaction
  (A1), are REINDEXes. So an index that admitted rows twice as long as its first rows admits only 1.1 times the
  longest row after a rebuild that no one ran by hand. A subscriber whose schema was loaded before the initial
  copy takes this path at its first rebuild.
- Logical replication was tested once: `ops.py`, Cohere 100k, two subscribers, cosine, on 3b33f4e and 1dc1296
  (REPORT.md:2682-2693), before 31a2782 changed how a table sync's index gets its segment. Round 23's A4 covered
  refusals on a primary (documented, not fixed), not on a subscriber.

**Gap.** An apply worker that meets an ERROR exits and retries the same transaction every few seconds. Nothing
after it is applied, and the publisher's slot keeps every WAL segment from then on (`max_slot_wal_keep_size` is
unlimited by default). One row a little longer than the subscriber's M stops the migration and puts the source at
risk of a full disk. pgvector's HNSW on the source takes any length.

**Test (under 6 minutes).** A publisher with no vector index (standing in for RDS) and a subscriber on loopback.
50,000 rows of `vector(64)` with norms from 0.5 to 1.0. On the subscriber, `maintenance_work_mem = '8MB'` and the
schema with `USING proven (v vector_ip_ops)` made before `CREATE SUBSCRIPTION`. After the sync and the
subscriber's automatic rebuild (watch for its log line): (1) on the publisher insert rows of 1.05, 1.3 and 1.8
times the longest, then 1,000 ordinary rows; (2) for 2 minutes, while pgbench writes to another table on the
publisher, watch the subscriber's log, `pg_stat_subscription_stats.apply_error_count`, its row count, and on the
publisher `pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)` for the slot; (3) `REINDEX INDEX` on the
subscriber; (4) `ALTER INDEX ... SET (norm_headroom = 3)` and REINDEX. Control: the same subscriber with HNSW.
**Expected if pg_proven is right:** the subscription keeps applying, or the README tells a migrating team to set
the headroom before it starts. **Predicted:** the 1.05 row applies; the 1.3 row stops apply with SQLSTATE 22003
every few seconds; the 1,000 rows never arrive; the slot's retained WAL grows with the publisher's writes; (3)
does not help; (4) does. HNSW: no error.

### A6. "Our RAG stack is BM25 plus dense vectors. You never measured the keyword half, or whether the fused list finds the right documents." (unsupported, evidence missing; VERIFIED in docs and scripts; round 21's item 5, still incomplete)

**Buyer's words.** "Elasticsearch, Weaviate, Qdrant, Milvus and Pinecone give us BM25 or sparse vectors next to
dense ones, and we judge them by nDCG on our own queries. Your hybrid row times only the vector side."

**What the docs and tests say.**
- REPORT's hybrid row times only the vector half of Supabase's `hybrid_search` (32.1 ms exact, 3.31 ms at 1,024
  lists) and says the keyword side is Postgres's full-text search, "which does not score by BM25. We did not time
  the keyword side, and we did not compare against a database with BM25 built in" (REPORT.md:112). "Not done"
  lists "hybrid search with BM25, and sparse vectors of more than 16,000 dimensions" (REPORT.md:3079-3080).
- The plan to time it dates from round 16 (JOURNAL.md:9827-9828, P107 objection 7) and round 21's item 5.
  lab/vec/hybrid.py was written for it, but results/log.tsv has no row from it (no `kw_or` or `hy_or` mode). By
  design it cannot measure relevance: "The words have no tie to the vectors, so the fused lists measure cost, not
  relevance" (lab/vec/hybrid.py:5-10).
- `ts_rank_cd` scores every row the text query matches. Postgres has no top-k pruning for it (no WAND or block-max),
  so a query with common words ranks a large share of the table before the LIMIT.
- A `sparsevec` row is stored densely and more than 16,000 dimensions are refused (README.md:544-552); SPLADE's
  vocabulary has 30,522 terms. REPORT.md:83 suggests an HNSW index on the sparse column instead.
- No BM25 extension for Postgres (ParadeDB's pg_search, VectorChord-bm25) is named or tested beside proven.

**Gap.** The buyer's whole retrieval path (BM25 or SPLADE, dense, fusion) has no number for the keyword half's
speed and none for quality (nDCG@10 or recall@k on a judged set). This machine has no judged corpus, so the
quality half cannot run here until one is fetched. That absence is itself the gap in the sales case.

**Test (under 8 minutes, speed only).** hybrid.py's Postgres modes on its 20,000-row smoke set, then on 200,000
rows: `kw_or` and `hy_or` with two words of document frequency near 1%, and two near 20%. Median times, and the
rows `ts_rank_cd` scored (EXPLAIN ANALYZE).
**Expected for parity:** a keyword top 10 in a few milliseconds at any table size, as a BM25 engine with block-max
pruning gives. **Predicted:** time linear in the rows the words match: 40 to 150 ms at 200,000 rows for the 20%
words, so seconds at 10M; the fused query at least as long.

### A7. "We use ColBERT and ColPali. Your sets of vectors rank by one query vector; we need MaxSim over 32 query tokens." (unsupported; VERIFIED in docs)

**Buyer's words.** "Late interaction is how we search scanned documents. Qdrant, Weaviate, LanceDB, Elasticsearch
and VectorChord in Postgres score a document by the sum, over the query's token vectors, of each one's best match
among the document's vectors."

**What the docs and tests say.**
- A `vector[]` column is indexed member by member. `ORDER BY faces <=> $1` orders "by each photo's nearest face"
  to one query vector (README.md:46-50, 1708-1718). `==>` answers boolean predicates over named vectors within a
  radius (README.md:1709-1718).
- REPORT itself says: "Multi-vector support elsewhere is an aggregate score (MaxSim), not a predicate"
  (REPORT.md:3381-3382). REPORT.md:83 lists "arrays of `vector` and `halfvec`" among supported types with no
  caveat.
- No operator or function computes a MaxSim score, through the index or not, and no test uses one. (Which
  competitors support it is outside knowledge, not checked in this repository.)

**Gap.** Late-interaction retrieval runs only as user SQL over `unnest` with a sequential scan, or as a candidate
search per query token that the user builds and tunes, with no recall setting and no bound.

**Test (under 6 minutes).** 10,000 rows of `toks vector(128)[]`, 64 members each (Cohere rows cut to 128
dimensions, plus noise), with a proven set index; 50 queries of 32 vectors. (1) Look for an operator that orders
by MaxSim. (2) Exact MaxSim in SQL: `unnest` both arrays, `max(-(t <#> q))` per query token, `sum` per row,
`ORDER BY` it `DESC LIMIT 10`. (3) Candidates from 32 ordered set searches (LIMIT 100 each), reranked by (2).
Time of each, and recall@10 of (3) against (2).
**Expected for parity:** (1) exists and answers through the index in milliseconds. **Predicted:** no operator; (2)
reads every row (about 20 million dot products), tens of seconds; (3) tens to hundreds of ms, recall below 1, and
no setting that bounds it.

### A8. "Nothing we can alert on tells us that your index is answering by reading the table." (ops; VERIFIED in code)

**Buyer's words.** "We run 400 vector indexes across our fleet. After A1's load, our dashboards showed slow
queries and nothing else. We need a view that says which index is degraded, why and since when."

**What the docs and tests say.**
- The scan reads the table in three cases: no cache on this node (am.rs:5749-5783), an index too big to grow
  (am.rs:5788-5803), and the pass that ends a selective filter (README.md:1654-1706). Each notes it only at
  DEBUG1 (am.rs:5776, 5797, 5034). EXPLAIN shows an Index Scan; X51 asserts it.
- `proven_rebuilds` lists cache rebuilds only (sql/pg_proven--0.2.0--0.3.0.sql:34-45). The automatic REINDEX
  worker's 16 slots, their failed state and the one-hour wait after a fourth failure (reindex.rs:83-113, 380-391)
  have no SQL view. A request dropped because the worker was busy leaves no trace (reindex.rs:280-282).
- What does show it: `pg_stat_user_tables.seq_scan` rises with each pass (it is started as a sequential scan,
  am.rs:4372, 4960), mixed with real sequential scans; `proven_index_info().built_rows = 0` for an index with no
  segment, for a DBA who knows to look; and the workers' own log lines.
- The README's alerting advice covers disk (`proven_files()`, README.md:956-957) and recall
  (`proven_measure_recall`, README.md:1191), not degraded plans.

**Gap.** A fleet cannot tell which indexes serve table passes, why (no cache, rebuilding, no segment, REINDEX
dropped or failed), or for how long. pg_stat_statements shows the slow query, not that the vector index is the
cause. HNSW has none of these states: a valid HNSW index always answers from itself.

**Test (under 3 minutes, after A1 (a)).** With `log_min_messages = warning` (the default), list every signal a DBA
has for the five partitions with no segment: the log, `pg_stat_activity`, `proven_rebuilds`,
`pg_stat_user_indexes`, `pg_stat_user_tables`, `proven_index_info`, `proven_files()`, and EXPLAIN (ANALYZE,
BUFFERS).
**Expected if pg_proven is right:** one documented query lists each index answered from the table, the reason and
the start time. **Predicted:** no log line; `proven_rebuilds` empty; `idx_scan` and `seq_scan` both rise for those
partitions; EXPLAIN shows "Index Scan" with heap buffer reads equal to each partition's size.

## Carried over

- **Round 24, A3.** Still documented, not fixed. A3 here is the plain OR, where the pass runs but the index cannot
  use the filter.
- **Round 23, A4.** Inner-product refusals are documented, not fixed. Since 31a2782 more indexes reach their
  first segment by REINDEX (headroom 1.1) instead of by `grow` (headroom 2), and the automatic REINDEX narrows a
  grown index's margin the same way (am.rs:1733, 3581): see A5 and B6.
- **Round 21, item 5 (hybrid search).** Incomplete: A6.
- **Round 22, C2.** No pgvector version check exists in src/ (a search for `extversion` finds none).
- **Scale (round 21's accepted limit, round 22's items 4 and 8 and B3).** Unchanged: every comparison against a
  dedicated vector database is at 1M rows on one 4-core host; 10M was run against Postgres indexes only, with
  lists set by hand, on builds up to 2026-12-07; the current build never ran at 10M; sharding covered 1M rows in
  all. A1 and A2 are costs that grow with the rows and that no 1M run shows.

Checked and found no new item: GUC contexts (`cache_dir`, `erase_removed`, `replaced_cache_keep`,
`cache_in_backups`, `reindex_growth` and the worker caps are SIGHUP; `recalibrate_timeout` and `inject_fault`
SUSET; `preload` postmaster; the USERSET ones, `background_fold` and `delta_memory` among them, change only the
session's own work and memory, as `work_mem` does; lib.rs:201-462). The policy rewrite stays inside
`securityQuals` (policy.rs:395-397), so Postgres's leakproof ordering holds. The rebuild worker computes index
expressions as the table's owner under SECURITY_RESTRICTED_OPERATION and a restricted search_path
(rebuild.rs:1912-1939); the REINDEX worker connects as the owner (reindex.rs:365). Waiting rows are filed at
PRE_PREPARE and dropped by subtransaction order on rollback, which is right for nested savepoints released and
then rolled back (am.rs:2555-2590). ON CONFLICT goes through `aminsert` as an insert does, and a super-deleted
tuple is dead to every snapshot and to the rebuild; untested (once.py, check.sql and fuzz.py have no ON CONFLICT),
but no new path found. A temporary index's file number may equal a permanent one's, but cache names carry the
index OID and `RelidByRelfilenumber` skips temporary relations (Postgres 18.7 relfilenumbermap.c), so no cache is
taken by the wrong index.

One low note, SUSPECTED: a crash resets an unlogged table's index to its init fork with the same file number. The
sweep keeps any file whose index OID, tablespace and file number match the catalog, whatever its build number
(store.rs:2548-2560, 2574-2577), so the cache from before the crash stays on disk, listed as kept by
`proven_files()`, until the index gets a new file number. Unlogged tables are a common home for semantic caches.
Test: an unlogged table of 20,000 rows with a proven index; `kill -9` the postmaster; restart; insert 20,000 rows;
`VACUUM`; list `proven_files()`. Predicted: two cache files of the index, both kept.

## B. Overclaims

- **B1. README.md:759-761** ("Past maintenance_work_mem and 4 x 10,000 rows ..., scans read the table instead of
  the vectors, and the rebuild worker rebuilds the index at the commit") and **REPORT.md:92** ("Since pg_proven
  31a2782 such an index is rebuilt by the rebuild worker at the commit, and searches read the table meanwhile").
  The worker is the automatic REINDEX worker, one per server, and a request that finds it busy is dropped
  (reindex.rs:34-35, 272-282); PREPARE drops requests (reindex.rs:247-258); X51 ran one table with nothing else
  running. *Corrected (README):* "...scans read the table instead of the vectors, each in one process and through
  the index's own plan. At the commit the transaction asks the automatic REINDEX worker to rebuild the index. One
  such worker runs at a time on the server, and a request that finds it busy is dropped: of several indexes
  loaded in one transaction (partitions, say) the first is rebuilt; a transaction that ends with PREPARE
  TRANSACTION asks for none; an index whose request was dropped waits for its next insert batch or vacuum to ask
  again. Until then each of its queries reads the table (round 25, A1)." *Corrected (REPORT.md:92):* "Since pg_proven 31a2782
  such an index is rebuilt by REINDEX CONCURRENTLY at the commit when the server's one automatic REINDEX worker
  is free, and searches read the table meanwhile (X51: one table, nothing else running). A load that fills several
  indexes, or ends with PREPARE TRANSACTION, or commits while that worker is busy, leaves the others without a
  segment until a later insert batch or vacuum asks while it is free (round 25, A1; not measured)."
- **B2. REPORT.md:87** ("with 1,000 rows a tenant proven answers exactly in 0.65 to 0.72 ms ...; with 100 rows a
  tenant, 0.48 ms against the b-tree's 0.70"), with REPORT.md:834 and 904-905, and the RLS row (REPORT.md:88).
  Each timing asked one filter value for all its queries, so the backend's cached bitmap served every query after
  the first; a new value costs about 0.35 ms a column at 1M (REPORT.md:898). *Corrected (87):* "...with 100 rows
  a tenant, 0.48 ms with the tenant's bitmap already built in that backend, and about 0.83 ms where it is not, as
  in a stream of queries from many tenants (a new filter value reads 8 bytes a row of each filtered column: about
  0.35 ms a column at 1M rows, growing with the rows), against the b-tree's 0.70. Each timing asked one tenant for
  all its queries; a stream of tenants was not measured (round 25, A2)."
- **B3. README.md:597-599:** "The comparisons answered in the index become a bitmap of rows, and the search only
  considers those rows, so a filtered query is exact too and costs less the fewer rows pass." That holds only for
  an AND of the listed comparisons (am.rs:25-32; indxpath.c:2763, 3287-3297). *Corrected:* add "Only an AND of
  such comparisons is answered in the index. An OR across columns, `IS NULL` and `IS NOT NULL`, a bare boolean,
  `NOT IN`, and `<>` or ranges on hashed columns are checked on each row the scan hands out, and where they keep
  few rows the scan ends in a pass over the table (about 2 s a million rows). For an OR, a UNION ALL of one
  ordered query per term, merged by distance, keeps each term in the index (round 25, A3)."
- **B4. REPORT.md:83:** "`vector`, `halfvec`, `sparsevec` ... and `bit` ..., and arrays of `vector` and
  `halfvec`." A buyer reads arrays of vectors as multi-vector support. *Corrected:* "...and arrays of `vector`
  and `halfvec`, each row ordered by its nearest member to one query vector or matched by `==>` predicates; there
  is no MaxSim (late interaction) score over several query vectors, which ColBERT and ColPali need (round 25,
  A7)."
- **B5. README.md:455-457:** "(the server makes the directory if it is missing, for its own OS user only:
  clusters run by other users need directories of their own)", beside the example `'/dev/shm/pg_proven'`
  (README.md:447). The server uses an existing directory whoever owns it (store.rs:1810-1814, 2406-2411).
  *Corrected:* "(the server makes a missing directory with its own user's mode, but it uses one that exists
  whoever owns it and whatever its mode. Make the directory yourself, owned by the server's user, mode 0700, at
  each boot for a RAM file system (a systemd `RuntimeDirectory`, say), and never directly under a directory other
  users can write; round 25, A4)." Change the example to such a directory.
- **B6. README.md:567-571:** "M is set ... by `CREATE INDEX` or `REINDEX`, the longest row then in the table
  times `norm_headroom` ... default 1.1 ...; by the insert or vacuum that gives an index built empty its segment
  ..., the longest of its rows then times the larger of `norm_headroom` and 2". Correct, but it does not say that
  the automatic REINDEX and, since 31a2782, the rebuild after a one-transaction load are REINDEXes. *Added:* "The
  automatic rebuild at 4 times growth, and the rebuild after a load in the transaction that created the index,
  are REINDEXes: they set M to 1.1 times the longest row, so an index given its segment with room for rows twice
  as long can refuse, after a rebuild no one ran by hand, a row it would have admitted before. On a logical
  replication subscriber a refused row stops the subscription (round 25, A5)."
- **B7. REPORT.md:112** (row "Hybrid search ... sorts the whole table"). Its middle column answers only the
  window's sort; the keyword half and relevance are in the limits column, and lab/vec/hybrid.py, written to time
  the keyword half, has not run and measures cost on synthetic text. *Added first in the middle column:* "Only the
  vector half of hybrid search was measured. The keyword half (Postgres full-text search, which is not BM25) was
  not timed, and the relevance of the fused list was never measured: lab/vec/hybrid.py, written for this in round
  16, has not run and uses synthetic text with no judged queries (round 25, A6)."
