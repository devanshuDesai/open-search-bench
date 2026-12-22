# Red team round 24 (2026-12-16)

A sub-agent read REPORT's objections table (REPORT.md:69-114), the critics of rounds 21 to 23, pg_proven's
README, the parts of src/*.rs the items below need (store.rs, am.rs, once.rs, fold.rs, rebuild.rs, lib.rs,
verified.rs), tests/once.py (by docstring, and X42 to X49 in full), the forms of tests/fuzz.py, the JOURNAL from
P128 on, and the Patroni rows of results/log.tsv. It ran nothing. Every "predicted" result below comes from
reading code, not from a run. The pg-once-a2 working tree changed while it read (am.rs, README.md and once.py
between 00:38 and 00:49 UTC, when round 23's A3 fix and X49 landed); line numbers are as of 00:49. Left out:
round 23's open items A8 and A11, A3 (its fix is in the tree; see "Carried over"), the items in flight (the
17.12 suite, the fuzzer and the power cuts on the newest build) and the two accepted limits (managed services,
maturity).

## A. Objections, ranked by harm in a sales cycle

### A1. "After a restart, our 10M-row index never answered again until a DBA logged in." (outage; VERIFIED in code)

**Buyer's words.** "Our services set `statement_timeout = '1s'`. After a minor-version restart every vector
query timed out, for an hour, until someone ran one query from psql with no timeout. A week later the OOM killer
took an unrelated backend, Postgres reinitialised, and it happened again."

**What the docs and tests say.**
- After a restart or a crash reinit, the first backend that maps a cache file reads it whole and checks its
  checksum before it answers (README.md:368-370; verified.rs:12-16). At Cohere 10M that took 1.9 to 2.1 s with
  the 7.1 GB file in the page cache (README.md:259-262). From disk it takes the file's size over the disk's rate.
- Round 23's fixes made that read answer a cancel and `statement_timeout` every 32 MB (store.rs:2923-2931;
  README.md:376-377; once.py X43), and made the other backends wait for one reader (store.rs:2809-2864,
  `Flight`; README.md:369-375; once.py X47).
- A cancelled read keeps nothing. The checksum's state is local to `checksum_ticked` (store.rs:2113-2134), the
  note is written only after a whole read that matches (store.rs:2931-2939), and "If the reader fails or is
  cancelled, the next waiter reads the file" from its first byte (README.md:373). A waiter answers
  `statement_timeout` too (README.md:372).
- Nothing else reads the file whole on a primary at rest: `proven.preload`'s check at server start is off by
  default (README.md:248-249), and a fold or rebuild notes only the new file it writes (README.md:355-358).
- X43 (c) and X47 run their last queries with no timeout (once.py:5273-5319, 9461-9583). No test runs queries
  whose timeout is shorter than the whole read.
- Also: a waiter that has waited `FLIGHT_WAIT` (10 s) reads the file itself, without the lock (store.rs:2825,
  2853-2854, 2919-2921; README.md:373-375). A read of 7.1 GB from cloud block storage (125 to 1,000 MB/s) takes 7
  to 57 s, so clients with no timeout each start their own whole read at 10 s: round 23's A2 again.

**Gap.** When the statement timeout is shorter than the whole read, no query ever finishes the read. Each query
reads from the start and is cancelled; every query on the index fails with 57014. It ends only when someone maps
the file with no timeout, or a fold writes a new file (at 10M, after 625,000 inserted rows: the fold line,
README.md:659-661; a VACUUM writes a mask over the same file, which does not help). Before X43 the read ignored
the timeout and finished. At 10M a timeout of 1 to 2 s is enough with the file in memory; with a cold page cache
(a host restart, a failover to a cold node) much longer timeouts are. At the 50M to 100M rows the sales case
implies, the warm read alone is 10 to 20 s.

**Test (under 6 minutes).** 300,000 Cohere rows in `halfvec(768)` (175 MB cache), `proven.preload = off`,
`log_min_messages = debug1`.
(a) Stop the server. Drop the cache file's pages (`os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)` on it).
Start the server inside `systemd-run --scope -p "IOReadBandwidthMax=<data device> 50M"`, so a whole read takes
about 3.5 s. From 8 threads, for 60 s, run exact queries with `SET statement_timeout = '1s'`. Count answers,
57014 errors and "read it whole and found it sound" lines. Then run one query with no timeout, and loop again
for 20 s. (Without cgroups: pg-fold's `cohere_1m_s`, 608 MB, read whole in 100 to 190 ms in memory,
README.md:360-362, with `statement_timeout = '80ms'`.)
(b) As X47's `herd`, but hold `proven_pause_whole_read` for 12 s, with 8 backends and no timeout. Count whole
reads in the log.
**Expected if pg_proven is right:** (a) one read finishes within a few seconds and later queries answer in about
20 ms; (b) one whole read. **Predicted:** (a) 0 answers in 60 s, every query 57014, no "found it sound" line;
after the one query with no timeout, every query answers. (b) 9 whole reads, 8 of them logged as "waited ...
and reads it whole itself".

### A2. "Our migration created the table, its index and the backfill in one transaction, and the server ran out of memory." (outage; VERIFIED in code, sizes predicted)

**Buyer's words.** "Django, Rails, Alembic and Flyway run each migration in one transaction. Ours created
`documents_v2` with its vector index and copied 5M rows into it. Our nightly refresh runs `TRUNCATE` and `COPY`
in one transaction. Right after the commit, a background process of yours took 15 GB and the OOM killer
restarted every session."

**What the docs and tests say.**
- An index created on an empty table, or truncated, has no segment. It keeps each row as 4-byte floats in its
  pages (about 3 KB a row at 768 d), and "each backend that searches the index reads all of them into its own
  memory" (README.md:1743-1748). README.md:730-732 bounds that at "about 30 MB an index below the fold line";
  am.rs:5343-5345 says "up to GROW_ROWS rows".
- The insert that brings the index to 10,000 rows hands the segment's build to the fold worker and goes on. It
  builds the segment itself only when no worker can start (am.rs:2255-2271). For folds there is a fallback at
  four times the line (am.rs:2234-2246); for an index with no segment there is none.
- The fold worker opens the index with `try_relation_open(..., RowExclusiveLock)` (fold.rs:256). Postgres's
  `index_create` locks a new index `AccessExclusiveLock`, and `TRUNCATE` locks the table's indexes so too, until
  the loading transaction ends. So the worker waits for the commit. Meanwhile it is RUNNING, and counts against
  `proven.max_fold_workers` (2 for the whole server; fold.rs:157-176).
- After the commit it runs `grow`, which reads the whole delta into one `Vec` (`store::records`,
  store.rs:3887-3892; am.rs:3544) and builds the segment from it in memory. Vacuum's cleanup does the same
  (am.rs:2678). A `CREATE INDEX` of the same rows holds about 170 bytes a row plus 200 MB (README.md:1770-1782).
- The delta those vectors filled "stays in the index's file, unused, until a REINDEX (the automatic rebuild runs
  one once the index has 40,000 rows)" (README.md:1795-1798). That assumes a segment made at 10,000 rows. A
  segment made from N rows is rebuilt for growth only at 4N (README.md:754-758).
- REPORT's "Created empty, then loaded" committed every 50,000 rows (REPORT.md:1348-1351). No test loads rows into
  an index created or truncated in the same transaction.

**Gap.** A backfill of N rows in one transaction leaves N raw vectors in the index pages and in WAL; then a fold
worker holds about N x (16 + 4d) bytes at once, and every search until the segment exists reads all N vectors
into its backend. At 5M rows of 768 d that is about 15.5 GB in one process: an OOM kill, which ends every
session (and, with A1, can leave the index timing out after the reinit). The dead vectors stay in the index file
until a REINDEX by hand. While one such load runs, one of the server's two fold workers is blocked; two such loads
stop background folds for every index on the server.

**Test (under 8 minutes).** `autovacuum = off`.
```sql
BEGIN;
CREATE TABLE m (id int PRIMARY KEY, v vector(384));
CREATE INDEX m_ix ON m USING proven (v vector_l2_ops);
INSERT INTO m SELECT i, (SELECT array_agg(sin(i * j + j))::vector FROM generate_series(1, 384) j)
FROM generate_series(1, 300000) i;
-- meanwhile, in another session: SELECT backend_type, wait_event_type, wait_event FROM pg_stat_activity;
COMMIT;
```
Sample `VmHWM` of the `proven fold` process every 50 ms until it exits. While it runs, run one exact query from a
new backend and read that backend's `VmHWM`. Record `pg_relation_size('m_ix')`, then again after `VACUUM m`.
Repeat with `TRUNCATE m` and the same `INSERT` in one transaction, on a table whose index has a segment. Control:
the same rows loaded first, then `CREATE INDEX`.
**Expected if pg_proven is right:** the worker's peak near the control build's; the index pages hold at most
about 10,000 rows' vectors; no worker waits during the load. **Predicted:** a `proven fold` process waits on a
relation lock for the whole insert; its peak is about 0.5 GB above its start (300,000 x 1,552 bytes), about
twice the control's; the query backend's peak also rises by about 0.5 GB; `m_ix` is about 0.47 GB, unchanged by
VACUUM, against about 5 MB after the control's build.

### A3. "Document permissions through a join made one user's search read the whole index." (slow; VERIFIED in code, plan choice SUSPECTED)

**Buyer's words.** "Our RAG app filters by `owner_id = $u OR id IN (SELECT doc_id FROM shares WHERE user_id =
$u)`. A user who can see a handful of documents waits 9 seconds on 1M rows. Qdrant and Elasticsearch apply that
filter inside the search."

**What the docs and tests say.**
- The pass over the table ("drain") is what stops a filter that keeps almost nothing from walking the whole
  index: 9.3 to 9.7 s before it, 1.8 to 2.2 s with it, on Cohere 1M (README.md:1623-1645).
- It reads only the scan node's own quals. `drain_threshold` returns 0 when the node has none (am.rs:5825) and
  when any qual holds a SubPlan, correlated or not (am.rs:5844; `has_subplan`, am.rs:5894-5905). A filter that
  Postgres applies above the scan (a join to an ACL table, a semi-join made of `IN` or `EXISTS`) is not a scan
  qual. An `IN (SELECT ...)` under `OR` cannot become a join, so Postgres keeps it as a hashed SubPlan in the
  scan's quals, and the drain does not run.
- README.md:1637-1638 names only "a correlated subquery", and says nothing of join filters.
- The scan sizes itself from the planner's estimate for "the outer side of a join or semi-join"
  (README.md:1206-1208). Postgres estimates an `OR` with a hashed SubPlan from a fixed share, so the plan expects
  many rows to pass and prices the ordered scan as cheap.
- pg_proven rewrites RLS policies of these forms only "when a proven index on the table holds the policy's
  column" (README.md:1298-1300). An ACL keyed by document id does not qualify unless `id` is a filter column.
- X15, X16, X19 and X49 test the drain with scan quals only. frameworks.py's joins to a collection table kept a
  large share of the rows. No test times a join or OR-subquery filter that keeps fewer rows than the LIMIT.

**Gap.** Per-document sharing, the most common enterprise RAG filter after the tenant, falls outside both the
index's filter columns and the drain. When it keeps fewer rows than the LIMIT, or they lie far from the query, an
exact scan hands out every row, each with a heap fetch: about 9 s at 1M (the figure from before the drain),
about 90 s at 10M.

**Test (under 8 minutes).** 200,000 Cohere rows in `docs (id int, owner int, embedding halfvec(768))`;
`shares (doc_id, user_id)` with a b-tree on `(user_id, doc_id)`. Users 1 to 99 own 2,000 rows each; user 42
owns 3 rows and has 2 shares, all among the 10% of rows farthest from the query. Index: `USING proven
(embedding halfvec_cosine_ops, owner)`. Exact, LIMIT 10, `client_min_messages = debug1`:
(1) `WHERE owner = 42 OR id IN (SELECT doc_id FROM shares WHERE user_id = 42)`;
(2) `WHERE id IN (SELECT doc_id FROM shares WHERE user_id = $1)`, prepared, `plan_cache_mode =
force_generic_plan`;
(3) `JOIN shares s ON s.doc_id = d.id WHERE s.user_id = $1`, generic;
(4) control: each with `enable_indexscan = off`.
Record each plan, its time, the `rows` of the index scan node in EXPLAIN ANALYZE, and whether the "pass over the
table" note appears.
**Expected if pg_proven is right:** each form within 2 times its control, or the planner takes the control's
plan. **Predicted:** (1) to (3) take the proven scan, hand out about 200,000 rows with no pass note, and take 1
to 2 s against about 0.1 s for the control.

### A4. "We moved the index to its own tablespace, and the data volume filled anyway." (ops, risk of outage; VERIFIED in code)

**Buyer's words.** "Our indexes live in a tablespace on a separate NVMe volume, and we size the data volume for
the tables and WAL. Your index put 97% of its bytes on the data volume. When we moved it with `SET TABLESPACE`
to free space, it first wrote a second copy on the volume that was full."

**What the docs and tests say.**
- Cache files go to `proven.cache_dir` (one setting for the server) or to `$PGDATA/pg_proven`, whatever the
  index's tablespace (store.rs:1810-1819, `roots`). The tablespace appears only in the file's name
  (store.rs:1962-1965).
- The pages hold about 16 bytes a built row, the cache some 600 (README.md:913-914). So `pg_tablespace_size` of
  the index's tablespace counts about 3% of the index.
- `ALTER INDEX ... SET TABLESPACE` gives the index a new file, and its old cache "is folded forward to the new
  name first" (README.md:130-133; once.rs:377-383): a whole new cache file, written beside the old one in the
  same directories. A fold needs room for its new cache beside the one it replaces (README.md:680-683). A worker
  whose fold-forward fails for want of room makes the cache from the table instead (README.md:134-137), which
  needs the same room.
- The README never says that the cache ignores the index's tablespace. X4 and X8 use
  `allow_in_place_tablespaces`, so their two tablespaces were one file system (once.py:2747-2751, 3281).

**Gap.** A DBA who uses tablespaces to place or size indexes gets neither. Moving a proven index off a data volume
that is nearly full, the usual first step, needs room for one more cache on that volume; without it the index has
no cache, and queries read the table, until room comes back.

**Test (under 5 minutes).** A data directory on one file system and a tablespace directory on another (a 1 GB
loop device or tmpfs). 300,000 Cohere rows (175 MB cache). `CREATE INDEX ... TABLESPACE side`; record
`pg_relation_size`, `pg_tablespace_size('side')`, `du` of both directories, and `proven_files()`. Then `ALTER
INDEX ... SET TABLESPACE pg_default` and back to `side`, with `du` of `$PGDATA/pg_proven` sampled every 100 ms
through the first query after each move. Last, fill the data volume to 100 MB free and move the index again.
**Expected if pg_proven is right:** the cache in `side`; a move changes only `side`'s usage. **Predicted:** about
175 MB in `$PGDATA/pg_proven` and about 5 MB in `side`; after each move the data volume holds two caches (about
350 MB) for a while; with 100 MB free, the fold-forward finds no room and the queries read the table.

### A5. "The same query works on the primary and fails on our read replicas." (wrong answer: an error; VERIFIED in code and README)

**Buyer's words.** "Some of our documents have `price: "n/a"`. On the primary, `WHERE (meta->>'price')::numeric
< 1 ORDER BY embedding <=> $1 LIMIT 10` returns 10 rows. Routed to a replica, the same query on the same data,
with the same plan, fails with 'invalid input syntax for type numeric'."

**What the docs and tests say.**
- On a primary the drain runs in a subtransaction. An error that a qual raises on a row the index scan would not
  have reached rolls the pass back, "and the scan goes on through the index" (README.md:1655-1660;
  am.rs:4746-4789).
- On a standby the drain runs without a subtransaction, so that a recovery conflict ends the query and not the
  session (round 23, A7). There "an error that a qual raises during the read ends the query"
  (README.md:1660-1665; am.rs:4734-4745).
- X48 tests recovery conflicts on a standby (once.py:9590-9673); X19 tests the rollback on a primary
  (once.py:7102). No test runs the same failing query on both nodes. REPORT's table does not mention it.

**Gap.** For one plan, the result depends on the node that runs it. Each node alone is defensible (a sequential
scan's plan fails on both), but a read-routing application sees the primary answer and the replicas fail.

**Test (under 4 minutes).** A primary and a hot standby. 30,000 rows of `vector(32)` with `meta jsonb`: `price`
a number on every row but one, `"n/a"`, which lies among the 1% farthest from the query; 10 rows with
`price < 1` between ranks 2,000 and 5,000 from the query. `CREATE INDEX ... USING proven (embedding
vector_cosine_ops)`. Run the query above, exact, on both nodes, with `client_min_messages = debug1`.
**Expected if pg_proven is right:** the same outcome on both nodes. **Predicted:** the primary returns the 10
rows after a DEBUG1 note that the pass met an error; the standby fails with SQLSTATE 22P02.

### A6. "After the upgrade, your rebuilds took every background worker, and our logical replication stopped." (ops; VERIFIED in code, effect SUSPECTED)

**Buyer's words.** "We have 100 partitions, logical replication to our warehouse, and pg_cron. After pg_upgrade,
your index started a rebuild worker for every partition at once. Our parallel queries ran on one core and our
subscription's apply worker could not restart until they finished."

**What the docs and tests say.**
- A node with no cache of a format 5 index makes one in a background worker, "one per index, started by the first
  index scan that needs it" (README.md:170-173); the planner starts it too (README.md:229-233). "Up to 64
  rebuilds wait or run at once on a server" (README.md:203-205). The code launches a dynamic background worker
  for each slot it claims (rebuild.rs:330-386), with no limit below 64 but `max_worker_processes`.
- Each runs `proven.rebuild_threads` threads (default `max_parallel_maintenance_workers + 1`; README.md:176-177).
- Fold workers are capped at `proven.max_fold_workers` (2), because "they share `max_worker_processes` with
  parallel query and replication" (fold.rs:19-22). Rebuilds have no such cap.
- `pg_upgrade` drops every format 5 cache (README.md:353-354); so do a restore past a REINDEX and a standby's
  replay of one. Round 22's item 3 covered how long queries read the table meanwhile, not this resource.

**Gap.** After an event that removes many caches, pg_proven takes every free background worker slot (8 by
default, less the logical replication launcher) until its rebuilds end, and runs 3 threads in each. Parallel
query, logical replication workers and other extensions' workers cannot start meanwhile.

**Test (under 6 minutes).** `max_worker_processes = 8`, `max_parallel_workers = 8`. A table of 16 partitions of
20,000 Cohere rows, each with a proven index, and a plain table of 1M rows. Stop the server, remove the cache
files (as R1 does), start. Run one ordered query on the partitioned table (it plans all 16 indexes). At once, in
another session: count `backend_type = 'proven rebuild'` in `pg_stat_activity`, and run `EXPLAIN (ANALYZE)
SELECT count(*) FROM big` with `max_parallel_workers_per_gather = 4`. Optional: a subscription from a second
node, disabled and enabled during the rebuilds.
**Expected if pg_proven is right:** rebuilds leave room (a cap, as for folds), and the count gets its workers.
**Predicted:** 7 rebuild workers (every free slot); "Workers Launched: 0"; the subscription's apply worker logs
"out of background worker slots" until the rebuilds end.

### A7. "At 10M rows and 300 connections, your index costs 5 GB of kernel memory that no setting bounds." (slow / ops: memory; SUSPECTED)

**Buyer's words.** "We run huge pages, so our HNSW index in shared buffers costs each backend a few kilobytes of
page tables. Your cache is a file mapped in 4 KiB pages into every backend."

**What the docs and tests say.**
- Each backend maps the cache file, and the kernel keeps a page-table entry for each 4 KiB page a backend
  touches; RSS and smaps_rollup do not count them (JOURNAL.md:5101-5104).
- At 1M rows (a 0.6 GB cache) proven's largest backend held 1.6 MB of page tables, 256 backends 415 MB;
  "proven's file mapping uses 4 KiB pages here", and huge pages for shared_buffers "would shrink HNSW's and
  VectorChord's" (JOURNAL.md:5107-5124). REPORT.md:74 gives only a backend's own memory (0.5 MB).
- 1.6 MB is what a map of the whole 0.6 GB file takes (about 150,000 entries of 8 bytes, plus upper levels), so a
  backend that ran for 30 s touched most of the file. An exact search reads a quarter of it each time
  (README.md:433-435).
- Nothing was measured above 1M, or with huge pages for the other engines.

**Gap.** Page tables grow with the part of the cache a backend has touched, not with its work. Scaled from 1M, a
pooled backend at Cohere 10M (7.1 GB) holds 14 to 19 MB; 300 backends 4 to 6 GB, outside every Postgres memory
setting. HNSW on `halfvec` (about 10 GB) in shared buffers with 2 MB huge pages needs about 40 KB a backend.

**Test (under 8 minutes).** conns.py (it reads VmPTE) with 64 connections, 60 s at `proven.recall = 0.95` and 60 s
exact, on 300,000 Cohere rows (175 MB cache) and on `cohere_1m_s` (608 MB). Report VmPTE per backend and in
total, and `FilePmdMapped` for the cache file in `/proc/<pid>/smaps`.
**Expected if pg_proven is right:** VmPTE per backend that does not grow with the cache (large folios mapped as
2 MB pages), or REPORT stating the cost and its scaling. **Predicted:** about 0.45 MB and 1.6 MB per backend,
linear in the cache's size, and `FilePmdMapped: 0 kB`.

## Carried over

- **Round 23, A2.** The single reader fixes concurrent reads only where every client waits as long as the read
  takes; with shorter timeouts it turns slow first queries into failed ones (A1).
- **Round 23, A3.** The working tree now drains expression and partial indexes (am.rs:5834-5838;
  README.md:1639-1644; once.py X49). It still does not drain in a plan with parallel workers anywhere, for an
  index of sets (am.rs:5836, 5848), or for filters above the scan (A3 here).
- **Round 22, C2.** No pgvector version check exists in src/ (a search for `extversion` and version strings finds
  none). Exactness still rests on pgvector 0.8.7's float4 arithmetic (README.md:55), unchecked at run time.

Checked and found no new item: the privilege checks of `proven_fold` (MAINTAIN), `proven_set_calibration`
(owner), `proven_files` (`pg_monitor`) and the SELECT check of the others (am.rs:6494-6512, 6558-6567,
7170-7178, 7201-7212); cache files and directories inherit the postmaster's umask (0600 or 0640); the advisory
key (objsubid 22102) cannot be taken from SQL, whose functions use 1 and 2; the drain and the table pass compute
an index's expression as the querying user, but the query itself names that expression, so no new privilege path
opens. One low note: `proven_verify` and `proven_check_cache` let any role with SELECT force a whole read of the
cache (amcheck's functions are for superusers unless granted).

## B. Overclaims

- **B1. REPORT.md:103** (row "We run Amazon RDS..."): "and Patroni 4.1.6 with etcd on two nodes in synchronous
  mode, under writers: a switchover, a killed leader, its rejoin and a failback lost no acknowledged write, and
  every node answered exactly after each, JOURNAL P135". The JOURNAL has no P135: it ends at P134
  (JOURNAL.md:12051), which names P135 only as a write-up to come (JOURNAL.md:12191). The runs are in log.tsv
  (lines 14835-14842): 100,000 rows (`cohere-100k`), library c8d9b50e; `rejoin_rewind` failed with
  `rewind_lines=0`, so pg_rewind did not run in the rejoin; the killed-leader act had `write_gap_s=19.8` and
  `query_gap_s=19.7`. *Corrected:* "and Patroni 4.1.6 with etcd, two nodes in synchronous mode, 100,000 rows,
  under writers (log.tsv, 2026-12-15; write-up pending): a switchover, a killed leader, its rejoin and a failback
  lost no acknowledged write, and every node answered exactly after each. The rejoin did not run pg_rewind, so
  pg_rewind under Patroni is not tested. After the kill, neither writes nor queries were served for about 20 s
  (Patroni's failover time, not the index)."
- **B2. REPORT.md:86** (row "It is hard to run"): "DROP INDEX, DROP TABLE, TRUNCATE and REINDEX give the cache
  file's disk back at commit." README.md:497-499: a backend that has the dropped index's cache mapped "lets go of
  it at the end of its next transaction: an idle session holds it until then" (README.md:921-924 says the same
  of folds). *Corrected:* "DROP INDEX, DROP TABLE, TRUNCATE and REINDEX remove the cache file at commit. Its disk
  comes back when no backend maps it: each backend lets go at the end of its next transaction, so an idle pooled
  connection keeps it (`proven_files()` lists it as `removed, still mapped`)."
- **B3. REPORT.md:86:** "Each backend that maps the file before then reads it whole too: they do not wait for each
  other, and concurrent first connections were not measured. Until round 23's fix that read did not answer a
  cancel or `statement_timeout`; it now does every 32 MB". README.md:369-375 and once.py X47 now have one reader
  and waiters, and the cancel has A1's cost. *Corrected:* "After a restart or a crash reinit, one backend reads
  each cache file whole while the others wait for it, up to 10 s; a waiter past 10 s reads it too (once.py X47).
  The read answers `statement_timeout`, and a cancelled read starts again from its first byte in the next
  backend: under a timeout shorter than the read (about 2 s at 10M in memory), no query finishes it until
  `proven.preload` (off by default) or a session with no timeout reads it (round 24, A1)."
- **B4. README.md:1637-1638:** the drain "does not read the table when a qual calls a volatile function or holds a
  correlated subquery". am.rs:5825 and am.rs:5844 refuse a scan with no quals of its own, and any qual with a
  SubPlan, correlated or not. *Corrected:* "...or holds a subquery that the executor runs as a SubPlan (a
  correlated subquery, or an `IN (SELECT ...)` under `OR`, which Postgres keeps as a hashed filter). A filter
  applied above the scan (a join, or a semi-join made of `IN` or `EXISTS`) is not the scan's, so the read never
  runs for it; such a filter that keeps fewer rows than the LIMIT makes the scan hand out every row."
- **B5. README.md:730-732** ("Before the first segment, an index keeps its rows as vectors, and each backend reads
  its own copy of them: about 3 KB a row at 768 dimensions, up to about 30 MB an index below the fold line") and
  **REPORT.md:92** (row "It slows down when the index is created before the data"), whose test committed every
  50,000 rows (REPORT.md:1348-1351). Neither holds for a load in the transaction that created or truncated the
  index (A2). *Corrected (README):* "...about 3 KB a row at 768 dimensions: about 30 MB while the index holds
  10,000 rows, but every row of a load made in the transaction that created or truncated the index, since the
  worker that builds the segment cannot open the index until that transaction commits." *Added to REPORT row 92:*
  "Tested with a commit every 50,000 rows. A load in the same transaction as the CREATE INDEX or TRUNCATE keeps
  every row as a vector until it commits, and the segment is then built from all of them in memory (round 24,
  A2; not measured)."
- **B6. REPORT.md:107** ("it reads the whole cache file from disk") and **README.md:381-382** ("'cache file'
  reads from disk the whole cache file"). `check_path` maps the file and checks the mapped bytes
  (store.rs:3049-3082): pages already in the page cache are checked as they are in memory, and only the others
  are read from the device. *Corrected:* "it reads the whole cache file through the page cache and checks its
  checksum (pages already in memory are not read again from the device)."
- **B7. REPORT.md:83** (limits column): "filter columns of `char(n)`, `interval`, `money`, enums, ranges and
  PostGIS types go to the executor (an enum can be kept in the index as an integer code column; ...)"; and
  **REPORT.md:87** (limits column): "Filter columns must be integers, booleans, dates, timestamps, `uuid` or
  `text` (the last two with `=` and `IN` only), or arrays (`@>` and `&&` only)." The README now has float4,
  float8, numeric, jsonb and enum filter columns (README.md:551-572, 608-610; once.py X29, X35, X46). These
  sentences understate, but a buyer who reads both documents finds them in conflict. *Corrected (83):* "filter
  columns of `char(n)`, `interval`, `money`, ranges and PostGIS types go to the executor; an enum column is a
  filter column for `=`, `IN` and `= ANY`, and `<>` and ranges on it go to the executor (once.py X46)."
  *Corrected (87):* "Filter columns must be integers, booleans, dates, timestamps, floats, `numeric` (no `<>`),
  `uuid`, `text` or enums (the last three with `=` and `IN` only), arrays (`@>` and `&&`) or `jsonb` (`@>`)."
  Update REPORT.md:102 ("The current build is untested on 17") and README.md:55-57 the same way once the 17.12
  suite run is written up.
- **B8. REPORT.md:90:** "A node that loses its cache makes it again from the table, byte for byte, in about 3
  minutes with the CPU otherwise idle". The 3 minutes come from P35 and P36, on early builds (JOURNAL.md:1894,
  5332), and "the 3 minutes at 10M were not measured again" (JOURNAL.md:5364-5365); REPORT.md:92 itself says
  "about 3 minutes (not measured)".
  *Corrected:* "...in about 3 minutes with the CPU otherwise idle (measured once, on an early build, P35; the 1M
  rebuild has since dropped from 13.6-15.6 s to 11.2-12.5 s, P73, and 10M was not run again)."
