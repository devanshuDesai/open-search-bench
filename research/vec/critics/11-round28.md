# Red team round 28 (2026-12-16)

A sub-agent read round 27's critique in full (10-round27.md), the headings of rounds 21 to 26, JOURNAL P138, REPORT's
objections table (REPORT.md:71-117) and its "Not done" list near the verification (REPORT.md:3050-3070), and the
uncommitted diff of pg_proven (`git diff` on top of 3ecc058): preload.rs in full, the store.rs changes
(`active_cache_dir`, `run_marker`, the rate-limited warning, `check_plan` / `check_planned` / `check_path`,
`checksum_from`, `run_path`), rebuild.rs's clock, slots and `proven_rebuilds_info`, the am.rs counters and EXPLAIN
hook, lib.rs's two settings, the upgrade script, once.py X66 to X68 and the fuzzer change. To check behaviour it
read pgrx 0.20.1 (`src/bgworkers.rs`) and Postgres 18.7's source (postmaster.c, bgworker.c, postinit.c,
postgres.c, indexcmds.c, procarray.c). It ran nothing: no build, no server, no test. It looked at file times and
grepped the installed libraries for strings, read-only. Every "predicted" result comes from reading code. Line
numbers are those of the working tree as it stood at 18:03 UTC. For open-search-bench they are as of 027dd63.

Left out: everything the brief lists as known, and round 26/27's open items, except where an item below extends
one and says so.

## Before anything else: the tree does not build, and no build has the new code

- preload.rs:286 returns `(0, 0, 0, 0, 0)` from the closure that ends at preload.rs:320 with
  `(started, read, forwarded)`. preload.rs:322 then destructures three values. The two returns have different
  tuple types, so rustc stops with E0308. Before the diff, both returns had five fields.
- No library on this machine contains the new code:
  - The newest libraries are from 15:43 (Postgres 18) and 16:48 (Postgres 17). The 17:45 copies in pg-F, pg-T,
    pg-fold and pg-sb are the 15:43 library. The source edits are from 17:56 to 18:03.
  - `grep -c` on /root/vecbench/pg-T/lib/postgresql/pg_proven.so finds none of these strings:
    `proven.max_check_workers`, `proven.verify_io_limit`, `Proven Searches`, `cache_dir_warned`,
    `caches stay in`.
- So X66, X67 and X68 have not run. The README already states their results (B1), and two of those results
  contradict the code (A1, A2).

This is not a sales objection. It blocks the commit.

## A. Objections, ranked by harm in a sales cycle

**One HIGH item (A1).** The fix for round 27 A3 says that the daily verification holds no snapshot. It holds one,
and the new pacing makes it hold that snapshot 50 to 100 times longer than before. Two MEDIUM items (A2, A3) are
also in the newest changes. The rest are LOW.

### A1. "Your 'lock-free, snapshot-free' daily integrity check holds a snapshot for minutes. Our CREATE INDEX CONCURRENTLY hung, VACUUM fell behind, and on the replicas it stalled replay for 30 s, then got killed. So the check never finishes where we need it." (claim collapses; replica lag; VERIFIED in code, effects PREDICTED)

**Severity:** HIGH. Three places say there is no snapshot: the README, the setting's description and the code
comment. One query on `pg_stat_activity` disproves all three. The effects are concrete:
- DDL waits;
- VACUUM's horizon is held back;
- on a standby, replay stalls for up to `max_standby_streaming_delay`, then the check is killed.

This is a regression from the committed code. There the read took 1 to 2 s from memory. Now it takes about 2
minutes per 7.1 GB file.

**Status:** VERIFIED in code (pgrx takes the snapshot; Postgres sets the xmin). The effects are PREDICTED from
Postgres's source.
**Testable here:** yes.

**What the docs and code say.**
- The paced read runs inside `BackgroundWorker::transaction` (preload.rs:258-274).
- pgrx's `transaction` does `StartTransactionCommand(); PushActiveSnapshot(GetTransactionSnapshot());` before the
  body, and pops the snapshot only after it (pgrx-0.20.1/src/bgworkers.rs:284-291). `GetSnapshotData` sets
  `MyProc->xmin` when it is unset. So the check's `backend_xmin` stays set while it reads every planned file of
  the database, one after another, in that one transaction.
- The claims:
  - preload.rs:234-236: "holding no lock and no snapshot (a transaction that runs no query takes none)";
  - lib.rs:452: "holds neither the index's lock nor a snapshot while it reads, so it neither delays DDL nor holds
    back VACUUM";
  - README.md:304-305: "with no lock and no snapshot held";
  - README.md:310-312: in X66 "the check's `backend_xmin` was null".
- How long the snapshot is held:
  - lib.rs:452 itself gives about two minutes for a 7.1 GB file at the default 64 MB/s;
  - a database whose caches total 100 GB holds it for about 26 minutes;
  - before the diff, README.md:309 gave 1 to 2 s from memory.
- What a snapshot held that long does (Postgres 18.7):
  - `CREATE INDEX CONCURRENTLY` and `REINDEX ... CONCURRENTLY` wait for older snapshots in the same database
    (indexcmds.c:444 calls `GetCurrentVirtualXIDs(limitXmin, true, false, ...)`, with allDbs false). They sit
    in phase "waiting for old snapshots" until the verification ends. That includes pg_proven's own automatic
    REINDEX CONCURRENTLY. So the check does delay DDL.
  - VACUUM in that database cannot remove rows deleted after the snapshot was taken, for the whole read.
  - On a hot standby with `hot_standby_feedback` off (the default), cleanup replayed from the primary conflicts
    with the check's xmin:
    - The startup process waits `max_standby_streaming_delay` (30 s by default), then signals the check.
    - The read runs inside `in_subtransaction` (preload.rs:264). A snapshot conflict inside a subtransaction
      becomes FATAL (postgres.c:3185-3186). README.md:1836-1837 already describes this for queries.
    - So replay stalls up to 30 s, and then the check dies.
    - The launcher marked the verification done when the check started (preload.rs:195-197). The next try comes
      a day later and meets the same conflict.
    - With `synchronous_commit = remote_apply`, the primary's commits wait out the stall.
  - With `hot_standby_feedback` on, the standby's xmin reaches the primary, and the primary's VACUUM is held back
    for the length of the standby's verification.
- The team solved this hazard once already. The fold-forward worker pops its active snapshot and invalidates the
  catalog snapshot before its long work (rebuild.rs:477-478). README.md:144-146 says so, and X31 (e) and (f) test
  it. The new verification does not do this.
- Two REPORT rows depend on this check:
  - REPORT.md:86 and REPORT.md:110 name it as the whole-file check;
  - an index built `WITH (read_checks = false)` has no other check between restarts.
  On a busy standby with large caches it would never complete.
- The startup read (preload.rs:276-330) also maps each unnoted cache whole, with the index open and a snapshot
  pushed. That takes 1.9 to 2.1 s from memory and 28 to 57 s cold at 10M (README.md:286-290). This is older
  code, but the README no longer says what the startup read holds (B5).

**Gap.** The fix moved the cost from locks to a snapshot and made that cost about 60 times longer. On replicas,
where read traffic lives, the verification can never finish.

**Test (about 12 minutes).**
- (a) Primary only:
  1. Set `proven.preload = on`, `proven.verify_interval = 20s` and `log_min_messages = debug1`.
  2. Load 400,000 rows of `vector(256)` as once.py's `load()` does, and build a proven index. Read the cache's
     size from `proven_files()`, and set `proven.verify_io_limit` to that size in MB divided by 60, so the read
     lasts at least 60 s. The file must be over 32 MiB because of A2.
  3. Wait until a `proven preload check` has been in `pg_stat_activity` for more than 2 s. Then sample its
     `backend_xmin` every 0.5 s.
  4. In the same database:
     - run `CREATE INDEX CONCURRENTLY ON t2 (id)` on a 1,000-row table, and poll
       `pg_stat_progress_create_index.phase`;
     - run `UPDATE t2 SET v = v + 1`, then `VACUUM (VERBOSE) t2`.
- (b) Standby:
  1. Set up a primary and a streaming standby. Turn preload on for the standby, with the same interval and limit.
     Leave `max_standby_streaming_delay` at its default.
  2. On the primary, run `pgbench -c 2 -T 150` in the same database.
  3. On the standby, record `now() - pg_last_xact_replay_timestamp()` every second, and read its log.

**Expected if pg_proven is right:**
- `backend_xmin` is null;
- the CIC finishes in about 1 s;
- VACUUM removes every dead row;
- the standby's replay lag stays under 1 s;
- the standby logs a `proven: verify:` line.

**Predicted:**
- `backend_xmin` is set for the whole read;
- the CIC stays in "waiting for old snapshots" until the check ends;
- VACUUM reports dead rows that are not yet removable;
- on the standby, replay lag climbs to about 30 s;
- then the log shows FATAL "terminating connection due to conflict with recovery" for the check, and no
  `verify:` line.

**Fix.**
- Read with no snapshot. Either:
  - start the transaction with `StartTransactionCommand()` and push no snapshot (a subtransaction needs a
    transaction, not a snapshot); or
  - pop the snapshot and call `InvalidateCatalogSnapshot()` before reading, as rebuild.rs:477-478 does.
- Advance `verify_at` only after the verification finishes.
- Apply the same treatment to the startup read, or bound it on standbys.
- Add a CIC case and a standby-under-writes case to X66.

### A2. "We set `proven.verify_io_limit` to 16 MB/s. At 3 a.m. it read our partition caches at full disk speed anyway." (resource control that does not control; VERIFIED in code)

**Severity:** MEDIUM. The new setting is the fix's answer to "the daily read has no I/O limit" (round 27 A3).
It paces only past each file's first 32 MiB. It does nothing for files smaller than that, which is the
partitioned layout the rest of the project recommends. X66, as written, cannot pass.
**Status:** VERIFIED in code.
**Testable here:** yes.

**What the docs and code say.**
- The read paces through `checksum_ticked`'s tick:
  - `checksum_from` calls the tick at chunk 0 and then every 2^20 chunks of 32 bytes, that is every 32 MiB
    (store.rs:2378-2386);
  - `check_path`'s tick calls `pace(read)` first and then adds 32 MiB (store.rs:3394-3402), so the first call
    passes 0;
  - `pace_to` sleeps only until `read / limit` seconds have passed (preload.rs:361-371).
- The budget starts again for each file: `start = Instant::now()` sits inside the per-file loop (preload.rs:261).
- Results:
  - A file under 32 MiB is read at full speed.
  - Each file's first 32 MiB, and its tail past the last 32 MiB mark, are unpaced.
  - Any number of files under 32 MiB are not paced at all. Cohere 10M in 512 partitions is about 14 MB of cache a
    partition, so all 7.1 GB would be read at disk speed.
- X66 uses a file "of several MB" at 1 MB/s (once.py:10887-10920). That file is read in milliseconds. So these
  assertions cannot all hold (once.py:10962):
  - `longest >= 0.5 * expect`;
  - `len(xmins) > 0`, which needs a check of `postgres` seen for more than 1 s (once.py:10913);
  - `dropped is True`.
  README.md:310-312 nonetheless reports that they held.
- README.md:306-307 says the limit is "read on reload". But:
  - the check worker attaches only a SIGTERM handler (preload.rs:218);
  - a background worker ignores SIGHUP by default.
  So a running verification never sees a new value, and with A3 it can run for tens of minutes.

**Gap.** The control works only for files larger than 32 MiB, one file at a time. A DBA who lowers it while a
verification hurts latency sees no change.

**Test (about 10 minutes).**
1. Set `verify_interval = 5s`, `verify_io_limit = 1` and `log_min_messages = debug1`. Build three indexes:
   - (i) X66's index, 30,000 rows of `halfvec(96)`;
   - (ii) 8 partitions of 40,000 rows of `vector(128)`, about 10 to 15 MB of cache each;
   - (iii) one index with a cache of about 45 MB.
2. Time each verification, from "starting background worker process ... proven preload check" to its
   `proven: verify:` line.
3. During (iii), set `verify_io_limit = 0` and reload.

**Expected if pg_proven is right:**
- (i) about its size in MB, in seconds;
- (ii) about the total MB, in seconds;
- (iii) about 45 s, and faster after the reload.

**Predicted:**
- (i) and (ii) finish in under 1 s;
- (iii) takes about 32 s, because its last 13 MB is unpaced;
- the reload changes nothing in the running check;
- X66 fails.

**Fix.**
- Keep one budget per check: set `start` once, and count bytes across files.
- Pace before each chunk with the bytes about to be read (`pace(read + chunk)`), in steps of 1 to 4 MiB.
- Install a SIGHUP handler in the check and re-read the limit.
- Give X66 several small files, or one file larger than the step.

### A3. "Once a day your preload service stops for every database on the node. Two long checks take both slots, and a REINDEX in two databases blocks it for as long as the REINDEX runs." (availability, failover readiness; VERIFIED in code, durations PREDICTED; extends round 27 A3)

**Severity:** MEDIUM. Before the cap, one database's slow check did not hold up the others. With the cap at its
default of 2, two slow checks stop every check on the node:
- no rebuild is started ahead of queries;
- no fold-forward runs on an idle standby;
- after a replayed REINDEX, no cache is made before the first query.

The window comes every day, at the same second for every database.
**Status:** VERIFIED in code; durations PREDICTED.
**Testable here:** yes.

**What the docs and code say.**
- The cap counts every running check (preload.rs:183-186) and defaults to 2 (lib.rs:441-447). A database has one
  check at a time (preload.rs:188-189).
- A check can take a long time in three ways:
  - A verification reads every cache of its database in turn, at `verify_io_limit` (about 2 minutes per 7.1 GB at
    64 MB/s, by lib.rs:452). Only then does it start the database's normal check (preload.rs:276).
  - When no worker is free, a check folds forward itself (README.md:292-294). At 10M rows that writes about 7 GB.
  - A check waits on each index's AccessShareLock with no timeout (`try_index_open`, preload.rs:244 and 284).
    Examples:
    - a non-concurrent `REINDEX INDEX`, which takes AccessExclusiveLock on the index (about 25 minutes at 10M, by
      README's 150 s per 1M);
    - on a standby, the same REINDEX replayed.
    A REINDEX makes a new main file, so it schedules the very check that then blocks on it (preload.rs:155-157).
- Verifications are not staggered:
  - every database's `verify_at` is set to the same `now + every` in the launcher's first loop (preload.rs:170);
  - each is moved forward from its own start time (preload.rs:196);
  - only `periodic_at` got the stagger (preload.rs:158).
  So all databases' verifications come due in the same second each day. With the cap at 2 they then run two at a
  time, back to back. A node with 200 GB of caches takes about 26 minutes at the default rate.
- While two such checks run:
  - other databases get no check;
  - a database's own normal check waits for its verification;
  - README.md:283-285 ("the cache of an index REINDEXed on the primary was there 1.6 s after the REINDEX returned,
    with no query") does not hold.
- The 30 s period on standbys exists to keep an idle standby ready for promotion (preload.rs:13-16). During the
  window it is not kept ready.

**Gap.** The cap is right, as round 27 A3 asked. It needs guards so that one slow database cannot stall the node.

**Test (about 12 minutes).**
1. Turn preload on with the default cap, `verify_interval = 60s`, `verify_io_limit = 2` and
   `log_min_messages = debug1`.
2. Create databases d1 and d2, each with a proven index of 300,000 rows of `vector(256)` (about 50 s or more to
   verify each). Create d3 with a small index.
3. Restart.
4. (a) At 60 s both verifications start. At 62 s, create a table in d3 (a new main file). Record when d3's next
   check starts.
5. (b) Afterwards, in d1 and in d2 run `BEGIN; REINDEX INDEX ix;` and leave both transactions open. Then
   `CREATE TABLE x (i int)` in d3, wait 60 s, count d3's checks, and commit both REINDEXes.

**Expected if pg_proven is right:** d3 is checked within about 1 s in both cases.

**Predicted:**
- (a) d3's check does not start until d1's or d2's verification ends. The `verify:` lines of all three databases
  come due in the same second.
- (b) no check of d3 starts until one of the REINDEXes commits.

**Fix.**
- Stagger `verify_at` as `periodic_at` is.
- Give verifications a budget of their own: a separate cap, or let a database's normal check run beside its
  verification.
- Take index locks with `ConditionalLockRelationOid`, or with a short `lock_timeout`, and pass a locked index
  over, so that a lock wait never holds a slot.
- Consider keeping one slot for checks that do not verify.

### A4. "Your fix hides other databases' rebuilds in the view, but any role reads them from the function under it." (information disclosure; VERIFIED in code)

**Severity:** LOW. The function exposes, to any role:
- other databases' index oids;
- the pids of their rebuild workers;
- their states;
- `rows_total`, which is the row count of a table in another database.

That is minor, but it is the exact item round 27 raised, and the fix does not close it.
**Status:** VERIFIED in code.
**Testable here:** yes.

**What the docs and code say.**
- The view now filters (rebuild.rs:1084-1088; sql/pg_proven--0.2.0--0.3.0.sql:44-47).
- `proven_rebuilds_info()` checks nothing (rebuild.rs:1059-1077). Nothing revokes it: only `proven_files` is
  revoked (am.rs:7654-7655; sql:24-25), and Postgres grants EXECUTE on functions to PUBLIC by default.
- `proven_reindexes_info()` is the same (reindex.rs:381-400).
- X67 (c) reads only the view (once.py:11014), so it passes either way.
- README.md:218-219 states the restriction.

**Test (3 minutes).** Set up as in X67 (c). Then, as `plain` in database `other`, run
`SELECT count(*) FROM proven_rebuilds_info() WHERE database <> (SELECT oid FROM pg_database WHERE datname = current_database())`.

**Expected if pg_proven is right:** 0.
**Predicted:** 1 or more.

**Fix.**
- Filter inside both functions. Return other databases' rows only when
  `has_privs_of_role(GetUserId(), ROLE_PG_MONITOR)`.
- Add the direct function call to X67 (c).

### A5. "We upgraded the package without a restart, as we do for pgvector. One index then never got its cache back until we restarted." (silent slow path after upgrade; VERIFIED in code, effect PREDICTED)

**Severity:** LOW. It needs three things at once:
- pg_proven not in `shared_preload_libraries` (the default);
- a library swapped while the server runs;
- a rebuild slot in its failure backoff at that moment.

The fix is one line.
**Status:** VERIFIED in code; effect PREDICTED.
**Testable here:** yes. It needs the HEAD library, which exists as /root/vecbench/so-6b14f2d5.so, and a build of
the tree.

**What the docs and code say.**
- The shared slots' `started` and `retry_at` now hold CLOCK_MONOTONIC microseconds (rebuild.rs:157-162). HEAD
  stored `GetCurrentTimestamp()`, which is microseconds since 2000, about 8.5e14 today.
- The DSM segment keeps its name, "pg_proven rebuilds 4" (rebuild.rs:46). A running server keeps the segment, and
  both versions of the library use it.
- Without preload, each new backend loads the .so file at its first use. After a package upgrade, new backends run
  the new code, while open ones, often for hours behind a pooler, run the old.
- A FAILED slot written by an old process has `retry_at` near 8.5e14. For a new backend:
  - `at < retry_at` holds for about 27 years (rebuild.rs:349);
  - so `request` returns the slot as still in backoff;
  - `wait_or_pass` then returns no cache and no pass (rebuild.rs:957-958), and the scan reads the table;
  - the slot is also never "open" for reuse (rebuild.rs:368).
  The index answers from the table until the server restarts (`proven_table_reads` shows it).
- In the other direction, an old process sees every STARTING slot written by a new process as stale
  (rebuild.rs:342) and may take it for another index.
- README.md:2039-2058 (Upgrading) does not say that a restart is needed after replacing the library.

**Test (about 10 minutes).**
1. Start with the HEAD library and no preload. Build a proven index.
2. Make its rebuild fail so that its slot is FAILED: remove the cache with the server stopped, start it, and fill
   `max_worker_processes`.
3. Keep one old backend open. Install the tree's library and free the workers.
4. Search from new connections for 60 s. Read `proven_rebuilds` and `proven_table_reads`.

**Expected if pg_proven is right:** the rebuild is retried within about 2 s.
**Predicted:** the state stays "failed", the rebuild is never retried, and the scans read the table.

**Fix.**
- Rename the segment to "pg_proven rebuilds 5". Bump the name whenever the meaning of a field changes.
- Say in Upgrading that the server needs a restart, or every session a reconnect, after the library is replaced.

### A6. "Temporary tables no longer wake your checker, but our materialized-view refreshes and TRUNCATE-based ETL still start a check every second." (background cost; VERIFIED in code; partial fix of round 27 A3)

**Severity:** LOW. Checks are capped now, so the cost is bounded. It is still paid on common workloads, and the
README implies it is gone.
**Status:** VERIFIED in code.
**Testable here:** yes.

**What the docs and code say.**
- `main_files` counts every name made only of digits (preload.rs:104-114). Any statement that makes a relation
  file changes that set:
  - TRUNCATE;
  - `REFRESH MATERIALIZED VIEW` without CONCURRENTLY;
  - `CREATE TABLE` and `CREATE TABLE AS`;
  - VACUUM FULL and CLUSTER;
  - an ALTER TABLE that rewrites the table;
  - any CREATE INDEX, of any access method;
  - on a primary, the checkpoint that unlinks dropped relations' first segments.
  Each change schedules six checks over 30 s (preload.rs:155-157).
- Whenever the directory's modification time changes, the launcher lists the whole directory (preload.rs:85-91).
  Temporary-table churn still changes that time every second. With 100,000 relations in a database, that is
  100,000 entries a second in the launcher's single loop.

**Test (about 8 minutes).**
1. Create 100 partitions with proven indexes, and a small materialized view `mv`.
2. Run `REFRESH MATERIALIZED VIEW mv` every 2 s for 60 s. Count check starts at debug1.
3. Optional: create 50,000 empty tables and run temporary-table churn. Read the launcher's CPU time from
   `/proc/<pid>/stat`.

**Expected (per README.md:268-270):** few checks.
**Predicted:** about 30 checks in 60 s, and tens of milliseconds of launcher CPU a second with 50,000 tables.

**Fix.**
- Trigger on a change in the file numbers of proven indexes. Have each check report the relfilenodes it saw, and
  let the launcher react only when a new main file's name is not among them.
- Until then, name in the README what still triggers a check (B6).

### A7. "Your EXPLAIN fix shows lists and passes, but our 2-second query still looks like the 0.4 ms one." (supportability; VERIFIED in code; partial fix of round 26 A11)

**Severity:** LOW.
**Status:** VERIFIED in code.
**Testable here:** yes (Postgres 18).

**What the docs and code say.**
- The hook (am.rs:7718-7765, Postgres 18 only) prints six counts for an Index Scan: searches, lists read, lists,
  Exact, table searches and table passes.
- It shows nothing for the usual causes of a slow first query:
  - a wait for the cache or for a table pass (`wait_or_pass`, rebuild.rs:937-980). At `proven.rebuild_wait` -1,
    the default, that wait has no limit;
  - the first map of a cache file this run has not noted: 1.7 to 2.1 s at 10M;
  - major page faults, which the scan already counts (`waited`, am.rs:5683-5685);
  - a filter column's order, built at first use.
- Some scans show nothing at all:
  - a Bitmap Index Scan (`amgetbitmap`, am.rs:6873), including the every-page bitmap that reads the whole table
    (README.md:84-85);
  - scans in parallel workers (the hook reads only the leader's `ScanState`);
  - everything on Postgres 17.
- The README does not mention the new lines: grep finds no "Proven Searches" in it. README.md:1075 still says only
  that EXPLAIN shows an Index Scan.
- X68 never checks "Proven Table Searches", the no-cache case that round 25 A8 and round 26 A11 were about.

**Test (about 10 minutes).**
1. (a) Restart a node with a 1M-row index. In a new connection, run EXPLAIN ANALYZE of the first query, which maps
   and reads the 608 MB file.
2. (b) Remove the cache with the server stopped, start it, and `SET enable_seqscan = off`. Run a scan in session 1
   (it takes the table pass). Meanwhile run EXPLAIN ANALYZE of the same query in session 2 (it waits for the pass
   or the cache).

**Expected if pg_proven is right:** a line that names the read or the wait.
**Predicted:**
- (a) "Proven Searches: 1", "Proven Exact: true" and hundreds of milliseconds, with no line for the read;
- (b) seconds of time, with no line for the wait.

**Fix.**
- Add "Proven Wait" (ms waiting for the cache or a pass), "Proven File Read" (ms spent in the first map) and
  "Proven Major Faults".
- Cover `BitmapIndexScanState`.
- Document the lines in the README.
- Test Table Searches in X68.

### A8. "Your daily check paged us with 'fails its checksum', but proven_verify said the file was sound." (false alarm; VERIFIED in code, trigger PREDICTED)

**Severity:** LOW. The check logs a false WARNING and a false "damaged" count. It removes nothing.
**Status:** VERIFIED in code. The trigger depends on timing.
**Testable here:** yes.

**What the docs and code say.**
- The check makes every plan first (preload.rs:239-257), then reads the files one after another
  (preload.rs:258-274). The k-th file is read minutes after its plan was made, and no lock is held in between.
- Some caches are a file plus a VACUUM mask. If such a cache's base file is gone by the time of the read:
  - this happens when a fold wrote the next cache and the old one was swept, or when a standby folded forward;
  - `check_path` returns None (store.rs:3367);
  - `check_planned` turns that into `(name, 0, false)` (store.rs:3344);
  - the check logs "fails its checksum: every backend drops its map of it, and the cache is made again from the
    table" (preload.rs:267) and counts the file damaged;
  - yet nothing was damaged, dropped or made again.
- Under HEAD's lock, the window was the length of one file's read.

**Test.**
1. Build two indexes in one database:
   - the first with about a 200 MB cache, so its paced read lasts about 100 s at 2 MB/s;
   - the second with a mask (DELETE 5% of its rows, then VACUUM).
2. Start the verification.
3. During the first index's read:
   - insert rows past the second index's fold line, and let the fold finish;
   - close every session that had the old file mapped.
4. Read the log.

**Expected if pg_proven is right:** "N sound, 0 damaged", or the second index skipped.
**Predicted:** a WARNING "... less ... fails its checksum", and "1 damaged" in the `verify:` line.

**Fix.** Treat a base file that has disappeared as skipped, as the plain case already is. Or plan each file
just before reading it.

### Smaller notes (LOW, VERIFIED)

- **`run_path` reads the live setting.** It still reads `proven.cache_dir` directly (store.rs:1055) to choose
  between `roots()[0]` and pgsql_tmp. After a reload that sets or clears the setting, run files go somewhere the
  active value does not name. With `proven.cache_in_backups` on, that is the backed-up `pg_proven`.
- **A WARNING for every new backend.** The "was changed to ... after the server started" WARNING (store.rs:2008)
  comes once per backend and also goes to the client. After a reload, every new pooled connection's first proven
  query gets it. Round 26 A12's rate limit covers only the refusal warning.
- **Crash restarts keep the old value.** `PgStartTime` is set once (postmaster.c:1371), so a crash restart keeps
  the old marker and the old value. That is reasonable, but README.md:479 ("takes effect at the next restart")
  should say that a crash restart does not count.
- **Invalid databases still fail with FATAL.** An interrupted DROP DATABASE leaves a database invalid. A check of
  it still fails with FATAL every period: `BGWORKER_BYPASS_ALLOWCONN` does not skip that test
  (postinit.c:1090-1096). A directory with no `pg_database` row fails the same way.
- **"Longest due first" is not quite that.** `order` sorts databases by the first entry of each list
  (preload.rs:181). A periodic check inserts `now` at index 0 (preload.rs:162), ahead of older past-due entries.
  So a database that has waited long can be ordered behind newer ones.
- **Left-over temporary files.** A process killed between writing `cache_dir.tmp.<pid>` and removing it leaves the
  file forever. The cleanup excludes those names (store.rs:1994).

## Carried over

- **Round 27, A3** (the background cost of preload checks): fixed in part.
  - Temporary tables no longer trigger checks.
  - Checks are capped and staggered.
  - The verification is paced and holds no index lock.
  - Still open: the snapshot (A1), the pacing step (A2), slot starvation (A3) and other DDL triggers (A6).
- **Round 26, A11** (EXPLAIN shows nothing): fixed in part on Postgres 18 (A7).
- **Round 27, A7** (a reload moves `cache_dir`): fixed. Notes above.
- **Round 27's smaller notes:**
  - datallowconn: fixed, except for invalid databases;
  - the wall clock: fixed, but the segment's name was not bumped (A5);
  - the fuzzer and `read_checks = false`: fixed;
  - `proven_rebuilds`: fixed in the view only (A4).

## B. Overclaims

- **B1. README.md:281-283 and 310-312 (X66) and README.md:521-524 (X67).** These state test results:
  - "no two checks ran at once";
  - "15 s of temporary tables ... started no check";
  - "the read of a file of several MB took at least half its size over that rate";
  - "the check's `backend_xmin` was null";
  - "30 new backends logged it once".

  The evidence:
  - the tree does not compile (preload.rs:286);
  - no library on the machine contains the new code;
  - the pacing and `backend_xmin` results contradict the code (A1, A2).

  *Corrected:* remove the "In X66 ..." and "In X67 ..." sentences until the runs exist, then quote what the runs
  give.
- **B2. README.md:304-305, lib.rs:452, preload.rs:24-25 and 234-236.** These say "no lock and no snapshot", and
  "it neither delays DDL nor holds back VACUUM".

  The evidence: pgrx's `transaction` pushes a transaction snapshot (bgworkers.rs:284-291). CIC and RIC in the
  database wait for it, and so does VACUUM's horizon. On a standby, replay conflicts end the check (A1).

  *Corrected (until the code is fixed):* "... holds no lock on the index while it reads, but holds a snapshot:
  VACUUM's horizon, CREATE and REINDEX INDEX CONCURRENTLY in that database, and on a standby the replay of
  cleanup, wait for it."
- **B3. README.md:306-307 and lib.rs:452.** These say "at no more than `proven.verify_io_limit` a second ... about
  two minutes for a 7.1 GB file", and that the limit is "read on reload".

  The evidence: pacing happens in 32 MiB steps, per file, starting at zero, and the check ignores SIGHUP (A2).

  *Corrected:* "paced in 32 MiB steps for each file: a file under 32 MiB, and each file's first 32 MiB, are read
  at full speed; a new value reaches only checks that start after the reload."
- **B4. README.md:218-219.** This says "(other databases' rows only to members of `pg_monitor` ...)".

  The evidence: any role may call `proven_rebuilds_info()` directly (A4).

  *Corrected:* say that this applies to the view only, or fix the function.
- **B5. README.md:279-281.** This says "It takes milliseconds once every cache is noted; at startup it reads each
  cache file it has not noted whole".

  The evidence: round 27 B4's correction ended with "holding that index's lock". That clause is gone, but the
  startup read still holds the index's AccessShareLock and a snapshot (preload.rs:276-330).

  *Corrected:* "... at startup it reads each cache file it has not noted whole, holding that index's lock and a
  snapshot: seconds at 10M from memory, up to about a minute from disk."
- **B6. README.md:268-270.** This says that a temporary table "starts no check (before round 27, A3, a database
  with steady temporary-table use was checked every second)".

  The sentence is true, but it reads as if the background cost were fixed. TRUNCATE, REFRESH MATERIALIZED VIEW,
  CREATE TABLE AS, VACUUM FULL, CLUSTER and any CREATE INDEX still start six checks each (A6).

  *Add:* "These still start checks: ...".
- **B7. README.md:283-285.** This says "the cache of an index REINDEXed on the primary was there 1.6 s after the
  REINDEX returned, with no query".

  *Add:* "unless both check slots are taken (a daily verification, or a check waiting on a lock); then it comes
  after they end (A3)."

## Checked and found no new item

- **Marker races.**
  - Two processes creating the marker: each writes its own file and hard-links it; the loser gets EEXIST and reads
    the winner's value.
  - No reader can see a half-written marker: the content is written in full before the link.
  - A read-only or full disk: the process falls back to the live setting, as before the change.
  - Base backups and pg_rewind: copied markers carry the other run's pid and start time, so they are ignored and
    then removed.
  - Standbys write their own markers.
  - The cleanup cannot delete the current run's marker.
- **Relation file numbers.**
  - Reuse: `GetNewRelFileNumber` refuses a number whose file exists, and on a primary the old main file stays
    (truncated) until the next checkpoint.
  - On a standby, the replay of a commit unlinks the old file at once, which itself changes the signature, so the
    check after a REINDEX runs at commit time.
  - TRUNCATE makes new main files, so it triggers a check.
  - A second change within the same coarse mtime tick, just after a listing, could be missed until the next
    change or the periodic check. The window is milliseconds.
- **Pacing arithmetic.** `due = read / (limit × 2^20)` seconds, with `read` the bytes before the chunk. It cannot
  overflow at the 1,000,000 MB/s maximum. pgrx's `wait_latch` resets the latch and runs `CHECK_FOR_INTERRUPTS`, so
  a cancel ends the current file and SIGTERM exits the worker. The only problems are the step size and its per-file
  budget (A2).
- **The read without a lock.**
  - Step 2 reopens the file by path. A file removed meanwhile reads as None and is skipped (except in A8's mask
    case).
  - A file of the same name has the same cache id.
  - SIGBUS is guarded (`Guarded`, `map.failed()`).
  - The DDL half of round 27 A3's fix is right: `index_close(rel, AccessShareLock)` releases the lock before the
    read.
- **CLOCK_MONOTONIC.** Every process of one boot sees the same clock, and all slot comparisons use it, except
  across library versions (A5). The display of `started` converts it to wall-clock time correctly.
- **The view's filter.** `pg_has_role('pg_monitor', 'USAGE')` in a view checks the caller, not the view's owner.
  The view text in the upgrade script is identical to rebuild.rs.
- **The EXPLAIN hook's memory safety.**
  - EXPLAIN prints before `ExecutorEnd`, and auto_explain prints in its ExecutorEnd hook before calling
    `standard_ExecutorEnd`, so the scan state is still alive.
  - The hook checks the descriptor, its `opaque` and its index for null, and checks the access method's oid.
  - It calls the previous hook first.
  - On Postgres 17 nothing is compiled.
  - Its counters cost a few additions per search.
- **BYPASS_ALLOWCONN.** In a background worker, no login event trigger and no `session_preload_libraries` run.
  The `datallowconn` query uses only names qualified with `pg_catalog`.
- **Rebuild privileges.** The rebuild worker evaluates index expressions as the table's owner, under
  `SECURITY_RESTRICTED_OPERATION` (rebuild.rs:1946). A table owner cannot escalate to the superuser through it.
- **The fuzzer.** fuzz.py now builds `read_checks = false` in about 7.5% of seeds.
