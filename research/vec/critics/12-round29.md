# Red team round 29 (2026-12-16)

A sub-agent read pg_proven at 78e9f0f ("Round 28") and open-search-bench at 79667a0. In pg_proven it read all of preload.rs. In store.rs it read the verification (`check_plan`, `check_planned`, `check_path`), the startup read's tick, `roots`, `active_cache_dir`, `cache_dir_safe` and `run_path`. In rebuild.rs it read the rebuild and view workers' entry points, `transaction`, `retrying`, `rebuild` and `forward_in_worker`. It also read reindex.rs's `settings` and its monitoring function, fold.rs's worker, am.rs's EXPLAIN hook and counters, lib.rs's settings, tableread.rs, the README's preload, verification and shutdown passages, and once.py's X66 to X68 and A5. In open-search-bench it read REPORT's objections table (REPORT.md:71-117), its "Not done" list (REPORT.md:3030-3100), JOURNAL P136 to P139, round 28's critique in full, and the headings of rounds 26 and 27. To check behaviour it read pgrx 0.20.1's `src/bgworkers.rs` and Postgres 18.7's source: bgworker.c, postmaster.c, postgres.c, interrupt.c, xact.c, postinit.c, miscinit.c, procarray.c, dbcommands.c, autovacuum.c and sysv_shmem.c. It ran nothing: no build, no server, no test, no network. It grepped the installed library for strings, read-only. Every "predicted" result comes from reading code. Line numbers are those of the two commits above.

Left out: everything the brief lists as known. An item that extends an earlier round says so.

## A. Findings

**No HIGH item.** I found no wrong result, no data loss and no crash in round 28's code. Its fix for round 28's A1 (the snapshot the verification held) is correct. There are three MEDIUM items:
- A1: a signal fault in the check worker.
- A2: a class of settings that pg_proven's reindex worker already guards against and its other workers do not.
- A3: the half of round 28's A1 that was not fixed.

The rest are LOW.

### A1. "We ran a fast shutdown for a switchover. Postgres sat in 'shutting down' for minutes, and Kubernetes killed the pod. pg_terminate_backend on your check did nothing either." (availability; VERIFIED in code, durations PREDICTED; new)

**Severity:** MEDIUM.
**Status:** VERIFIED in code; effects PREDICTED.
**Testable here:** yes, with a test hook the code already has.

**What the code does.**
- The preload check keeps pgrx's SIGTERM handler (preload.rs:228). That handler sets a Rust flag, `ShutdownRequestPending` and the latch (pgrx-0.20.1/src/bgworkers.rs:307-314). It does not set `ProcDiePending`.
- CHECK_FOR_INTERRUPTS acts on `ProcDiePending` (postgres.c:3037 sets it in `die`). Only auxiliary processes' main loops read `ShutdownRequestPending` (interrupt.c:45). So inside the check, CHECK_FOR_INTERRUPTS ignores SIGTERM.
- The check reads the flag in one place: `wait_latch` in `pace_to` (preload.rs:401-411). `pace_to` returns at once when `verify_io_limit` is 0 (402-404). It also never waits while the read is behind schedule (406), that is, when the disk reads more slowly than the limit.
- So SIGTERM is ignored during these reads:
  - The startup read. Each cache the server has not noted is read whole, every index of the database in turn, in one check (preload.rs:316-370). The read's tick calls only `check_for_interrupts` (store.rs:3215-3221). README.md:289-291 gives "up to about a minute from disk" for a 7.1 GB file.
  - The check's own fold-forward when no rebuild worker is free (A3). It writes a whole cache.
  - A verification at `verify_io_limit = 0`, which README.md:318 offers, or on a disk slower than the limit.
- pg_proven's other workers install Postgres's `die` instead (rebuild.rs:460 and 1152, reindex.rs:436, fold.rs:228; `fold::on_sigterm` at fold.rs:127-130).
- A fast shutdown sends SIGTERM to every child and waits for all of them, with no time limit (postmaster.c:2993).
- `pg_cancel_backend` raises an ERROR in the read, because the check keeps Postgres's SIGINT handler (bgworker.c:758). `in_subtransaction` catches the ERROR, and the check goes on to the next index. So a cancel skips one file.

**Predicted failures.**
- After a host restart, the caches are cold. A second restart or a switchover within the next few minutes makes the fast shutdown wait until every running check has read all of its database's unnoted caches. For a database with three 10M-row indexes, that is 1.5 to 3 minutes (28 to 57 s for each 7.1 GB file).
  - By default `pg_ctl stop` stops waiting after 60 s.
  - Kubernetes kills the pod after its grace period (30 s by default), and the next start runs crash recovery. The README gives a Kubernetes recipe (P139).
- `pg_terminate_backend(<check pid>)` returns true, and the check keeps running.
- A superuser's `DROP DATABASE ... WITH (FORCE)` sends SIGTERM (procarray.c:3933). It waits 5 s (procarray.c:3755-3820), then fails with "database ... is being accessed by other users" (dbcommands.c:1790-1795).
- If the postmaster dies (for example, killed by the OOM killer), an orphaned check keeps reading, because CHECK_FOR_INTERRUPTS does not test for postmaster death. A new postmaster refuses to start while that check is still attached to the old shared memory ("pre-existing shared memory block ... is still in use", sysv_shmem.c:798).

**Test (about 5 minutes).**
1. Build a proven index of 20,000 rows. Stop the server. Create `$PGDATA/proven_pause_whole_read`. This hook (store.rs:3221) holds a whole read at its first tick, in any process.
2. Start with `proven.preload = on`. Wait for "pauses at whole_read" from the process whose backend_type is 'proven preload check'.
3. Run `SELECT pg_terminate_backend(<pid>)`, wait 3 s, and see whether the pid is still there. Then run `pg_ctl stop -m fast -t 15`.
4. Control: hold a normal backend's first query at the same point, then run `pg_terminate_backend` on it.

**Expected if pg_proven is right:** the check exits within a second, and the stop succeeds.
**Predicted:** the check survives the terminate. `pg_ctl` reports that the server does not shut down, and the server stops only once the pause file is removed. The control backend exits at once.

**Fix.**
- Install `die` for SIGTERM in the check, as the other workers do (`crate::set_signal(pg_sys::SIGTERM, Some(crate::fold::on_sigterm))`). The `wait_latch` in `pace_to` then ends the worker through CHECK_FOR_INTERRUPTS.
- Also test `PostmasterIsAlive()` in the 32 MB ticks of both reads.
- Add the test above to once.py.

### A2. "Our DBA set `transaction_timeout` on the application database, as we do on every PG 17+ database. Since then your daily verification has died every night, and our standby's fold-forwards die and retry every five minutes." (a safety net lost without notice; VERIFIED in code, effects PREDICTED; new)

**Severity:** MEDIUM. The team fixed this class of fault for one worker and not for the others.
**Status:** VERIFIED in code; effects PREDICTED.
**Testable here:** yes.

**What the code does.**
- Postgres arms `transaction_timeout` at the start of every transaction, in background workers too (xact.c:2231-2232). Its handler is registered in every process except bootstrap (postinit.c:765), and it ends the session with FATAL (postgres.c:3496-3505).
- Background workers get the settings of `ALTER DATABASE ... SET` and `ALTER ROLE ... SET`, because InitPostgres applies them (postinit.c:1200).
- The check, rebuild, view and fold workers connect with no user oid (preload.rs:234, rebuild.rs:472 and 1170, fold.rs:245), that is, as the bootstrap superuser (postinit.c:882-888).
- A database owner may set `transaction_timeout` for their own database, because it is a user setting.
- Autovacuum overrides this setting (autovacuum.c:530-533, 1483-1486). So does pg_proven's reindex worker, "so that what a database or role sets for its users' sessions does not stop or stall maintenance" (reindex.rs:510-534; README.md:986-989). once.py A5 tests the reindex worker (once.py:3940-3961).
- The other workers do not override it:
  - the preload check overrides only the isolation level and `lock_timeout` (preload.rs:240-241);
  - the rebuild and view workers override only the isolation level (rebuild.rs:1175 and 474);
  - the fold worker overrides nothing (fold.rs:244-247).
- These workers run long transactions:
  - The verification reads every planned file of a database in one transaction (preload.rs:279-314). At 64 MB/s, 5 minutes covers 19 GB. The launcher moves `verify_at` a full interval ahead when the check starts (preload.rs:204-205). So a killed verification is tried again a day later, and is killed again.
  - The check's startup read covers all of a database's indexes in one transaction (preload.rs:316-370). It saves its progress every 32 MB, so a later check finishes it.
  - The rebuild worker's fold-forward runs in one `retrying` transaction that writes the whole cache (rebuild.rs:1466-1490): 7 GB at 10M rows. After each failure it waits longer, up to 5 minutes (rebuild.rs:495-506), and it never stops retrying.
  - The view worker makes its mask in one transaction (rebuild.rs:477-490).
  - The fold worker runs a whole fold in one transaction (fold.rs:251-287), "seconds at millions of rows" (fold.rs:3). A killed fold worker leaves its slot FAILED (fold.rs:312-324). For the next minute, every insert that reaches the fold line folds itself (fold.rs:15-19, 53), under the same database setting.

**Predicted failures.**
- Take a database with three 7.1 GB caches (21 GB, about 5.3 minutes at the default rate) and `ALTER DATABASE app SET transaction_timeout = '5min'`:
  - each day, a "proven preload check" logs a FATAL "terminating connection due to transaction timeout";
  - no `proven: verify:` line ever appears.
  - For an index built `WITH (read_checks = false)`, REPORT row 86 names this check as the one that finds damage between restarts. It never completes.
- At 30 s, a standby's fold-forward of a 10M-row cache is killed on every try. Its scans keep searching a view of the older cache.
- At a few seconds, on a 10M-row table, fold workers die. For a minute after each death, the inserts that reach the fold line fold themselves, and the same timeout kills them.

**Test (about 10 minutes).**
1. Use X66's setup with one database: `verify_interval = 6`, `verify_io_limit = 1`, a 7.4 MB cache, and `ALTER DATABASE postgres SET transaction_timeout = '3s'`. Read the log for 30 s.
2. Run `ALTER ROLE <bootstrap superuser> SET transaction_timeout = '200ms'`. This setting reaches the workers but not the test's own role. Load 200,000 rows past the fold line and read the log.
3. Set up a standby, run `ALTER DATABASE ... SET transaction_timeout = '300ms'`, and fold a 300 MB cache on the primary.

**Expected if pg_proven is right:** `verify:` lines appear, and folds and fold-forwards finish, as the reindex worker's REINDEX does under A5.
**Predicted:**
- (1) a FATAL at each interval and no `verify:` line;
- (2) the fold worker's FATAL, then inserts that fold themselves;
- (3) "the rebuild of the cache of index N failed (k in a row)", over and over.

**Fix.** Move reindex.rs's `settings()` into a shared helper, and call it in every worker: the check, the rebuild worker, the view worker and the fold worker. Extend once.py A5 to cover each worker.

### A3. "On our standby, your check folded a 7 GB cache forward by itself while holding a snapshot. Replay stalled for 30 s, the check was killed, and 30 s later it started over." (replica lag; VERIFIED in code, effects PREDICTED; carried over from round 28 A1, with a new angle)

**Severity:** MEDIUM. Round 28's A1 asked for the startup read to get the same fix as the verification. P139 neither fixed it nor lists it as still open. The new angle is the fallback fold-forward: it brings back, in the check, the fault that round 19 (C2) fixed in the rebuild worker.
**Status:** VERIFIED in code; effects PREDICTED.

**What the code does.**
- The check's second transaction is pgrx's `transaction`, so it holds a snapshot and sets the check's xmin (bgworkers.rs:285-286; preload.rs:316).
- On a standby, inside that transaction, `forward_in_worker` asks for a rebuild worker for each index. It returns false "when no worker could start" (rebuild.rs:255-270). That happens when both `proven.max_rebuild_workers` slots (default 2) are busy, or no `max_worker_processes` slot is free.
- The check then calls `store::mapped` (preload.rs:351), which folds the cache forward inside the check's own process (store.rs:3675-3679, `once::find(..., Forward)`). That writes the whole cache, 7 GB at 10M rows. The check holds its snapshot and the index's AccessShareLock the whole time.
- For the same work, the rebuild worker releases its snapshot and its table lock first (rebuild.rs:1473-1487; this was round 19's C2 fix).
- On a hot standby with `hot_standby_feedback` off:
  - Replayed cleanup conflicts with the check's xmin.
  - The startup process waits `max_standby_streaming_delay` (30 s by default), then signals the check.
  - The check is inside `in_subtransaction`, so the conflict is FATAL (postgres.c:3185-3186).
  - The partly written file is removed, and the next check, 30 s later, starts over.
- With `hot_standby_feedback` on, the primary's VACUUM is held back for the whole fold-forward.
- The README says the startup read holds "that index's lock and a snapshot" (README.md:289-291). Of the fallback it says only "the check folds forward itself, in its own worker process" (README.md:305-307).

**When it happens.** On a standby of a partitioned table under writes, when two partitions' caches are being rebuilt from the table and folds are replayed on other partitions. The rebuilds can follow a REINDEX on the primary or caches lost in a restart.

**Predicted:** replay lag climbs to about 30 s, then the check logs FATAL "terminating connection due to conflict with recovery". The same thing happens every 30 s until a rebuild worker is free. With `synchronous_commit = remote_apply`, the primary's commits wait out each stall.

**Test (about 10 minutes).**
1. Set up a primary and a hot standby with `hot_standby_feedback = off` and `max_standby_streaming_delay = 2s`. On the standby, set `proven.max_rebuild_workers = 1` (its minimum) and turn preload on.
2. On the standby, hold one rebuild with `proven_pause_after_read`: remove another index's cache while the standby is stopped.
3. On the primary, fold a 1M-row index (`proven_fold`) while `pgbench -c 2` runs and VACUUM runs every few seconds.
4. Record replay lag every second, and read the standby's log.

**Expected if pg_proven is right:** no conflict, and lag stays under 1 s.
**Predicted:** lag rises to 2 s, then the check logs its FATAL. This repeats at every check.

**Fix.**
- In the fallback, release the snapshot and invalidate the catalog snapshot around `once::find(..., Forward)`, as rebuild.rs:1484-1487 does.
- Do the same around each startup read.
- Or, on a standby, skip the fallback and leave the fold-forward to the next check.

### A4. "Our tenant-offboarding job failed with 'database is being accessed by other users'. The session was your check, and our app's database owner cannot FORCE it." (ops; VERIFIED in code; new; round 28 made the window about 60 times longer)

**Severity:** LOW. The window is minutes a day per database, and a later retry succeeds.

**What the code does.**
- A check stays connected to its database for its whole run (preload.rs:226-384). A paced verification lasts as long as reading the database's caches at 64 MB/s takes: about 2 minutes for each 7.1 GB file, and about 25 minutes for 100 GB. Before round 28 it read from memory in 1 to 2 s (README.md:322).
- These statements count every other process connected to the database, wait 5 s, and then fail (procarray.c:3755-3820):
  - `DROP DATABASE` (dbcommands.c:1790-1795);
  - `ALTER DATABASE ... RENAME` (1970-1974);
  - `ALTER DATABASE ... SET TABLESPACE` (2099-2103);
  - `CREATE DATABASE ... TEMPLATE <it>` (1406-1410).
- `WITH (FORCE)` does not help most owners:
  - The check's PGPROC has no role. `InitializeSessionUserIdStandalone` never sets `MyProc->roleId` (miscinit.c:891-916); only `SetAuthenticatedUserId` does (miscinit.c:614).
  - So a role that is neither a superuser nor a member of `pg_signal_backend` fails with "permission denied to terminate process" (procarray.c:3903-3910).
  - A superuser's FORCE works on a paced read but not on an unpaced one (A1).
- The module comment says the opposite (preload.rs:18-19; see B1). The README says this of fold workers (README.md:2024-2026), not of checks.

**Who is hit.** Services with one database per tenant that drop tenants; CI that drops and recreates databases; test runners that clone a template database that has proven indexes.

**Test (3 minutes).** Use X66's four databases at the default cap. While d1's verification is reading (its check has been seen for more than 1 s):
- run `DROP DATABASE d1` as a superuser;
- run `CREATE DATABASE x TEMPLATE d1`;
- run `DROP DATABASE d1 WITH (FORCE)` as d1's owner, a role with CREATEDB that is not a superuser.

**Predicted:** the first two fail after 5 s with "being accessed by other users". The third fails with "permission denied to terminate process".

**Fix.**
- Fix A1, so that a superuser's FORCE always works.
- Verify each file in a short check of its own, so that a DROP waits for at most one file.
- Document the window, and correct preload.rs:18-19.

### A5. "While one database verifies, your launcher starts a check in every other database whose verification is due, every second, for as long as that verification lasts." (background cost; VERIFIED in code, rates PREDICTED; new, caused by round 28's one-verification-at-a-time rule)

**Severity:** LOW. It brings back round 27 A3's "a check every second", in a narrower window.

**What the code does.**
- When a database's `verify_at` has passed and nothing past due is queued for it, the launcher queues `now` for it (preload.rs:178-183).
- While another database verifies, that database's check starts with `verify = false` (preload.rs:200), so its `verify_at` does not move (204-205).
- That check maps the database's caches and ends in milliseconds. At the next turn it is no longer "running" (186), so the launcher starts it again (198-203).
- The loop turns once a second (214). The launcher has no database connection, so Postgres ignores its SIGUSR1 (bgworker.c:763-769), and a child's exit does not wake it. So the launcher starts one check a second for each free slot. At the default cap of 2, the verifier holds one slot.
- Each of these checks maps every cache of its database. For a 10M-row file that this backend did not read, a map takes 15 to 54 ms (REPORT row 88).
- During a 25-minute verification (100 GB), that adds up to about 1,500 checks of the waiting database.
- The waiting database's due time is reset to `now` every second. So when the verifier ends, the waiting database with the lowest oid always verifies next. When there is more to read in an interval than `verify_io_limit` allows, the databases with the highest oids can wait without end. This extends round 28's note that "longest due first" is not quite that.
- It happens when two verifications overlap:
  - rarely at the daily default with few databases;
  - often with many databases or a shorter interval;
  - always after a reload that turns verification on. Entries made while the interval was 0 hold `now` (preload.rs:178), so every database comes due at once.
- X66 runs at `proven.max_check_workers = 1` (once.py:10886-10887). There is no second slot then, so X66 cannot see this.

**Test (5 minutes).** Run X66 at the default cap of 2: three databases with 7.4 MB caches, `verify_interval = 6`, `verify_io_limit = 1`. For each database D that is not verifying, count the lines "starting background worker process "proven preload check of database D"" per second.

**Expected:** about 0 between periodic checks.
**Predicted:** about 1 a second.

**Fix.** Do not queue a verification while another database is verifying (skip line 181 when `verifying` is not empty). Order the waiting verifications by `verify_at`.

### A6. "At Postgres's defaults, your workers can take all eight background-worker slots. Our parallel queries ran serially, and a logical replication worker could not restart." (resource governance; VERIFIED in code, the overlap PREDICTED; new as a sum)

**Severity:** LOW. Each cap is documented; their sum is not.

**What the code does.** At their defaults, pg_proven's caps allow:
- the preload launcher, always running: 1 (preload.rs:58-66);
- checks: 2 (`proven.max_check_workers`, lib.rs:440-447);
- rebuild workers: 2 (`proven.max_rebuild_workers`, rebuild.rs:33);
- fold workers: 2 (`proven.max_fold_workers`, fold.rs:38);
- the automatic REINDEX worker: 1 (reindex.rs:35);
- view workers: one for each rebuild slot that is folding forward, so up to 2 (rebuild.rs:419-446).

That is 10. Postgres's default `max_worker_processes` is 8, shared with parallel query and logical replication. The README says that each kind of worker shares that pool (README.md:213, 280-282, 808-809). It never gives the sum or a value to set.

**When it happens.** On a primary just after a restart, with preload on and the caches on tmpfs, as in the README's recipe. Two startup checks, two rebuilds of lost caches, two folds under inserts and a queued REINDEX take all 8 slots.

**Test (5 minutes).**
1. Leave `max_worker_processes` at its default. Turn preload on.
2. Make 4 partitions whose caches are removed while the server is stopped, 2 tables loading past the fold line, and set a low `proven.reindex_growth`.
3. Sample `pg_stat_activity` by backend_type every 100 ms. Run `EXPLAIN ANALYZE SELECT count(*)` on a large table with 2 workers per gather.

**Predicted:** at some moment, 8 pg_proven workers are running and the count shows "Workers Launched: 0".

**Fix.** Add one cap over all of pg_proven's workers (say `proven.max_workers`, default 4). Or state the sum and advise raising `max_worker_processes` by that much.

### Smaller notes (LOW, VERIFIED)

- **Monitoring roles cannot read the views.**
  - `proven_table_reads`, `proven_reindexes` and `proven_rebuilds` have no GRANT (tableread.rs:185-186, reindex.rs:412-416, rebuild.rs:1090-1094). So a `pg_monitor` role gets "permission denied".
  - The README says so for `proven_rebuilds` only (README.md:218-219).
  - REPORT row 95 offers `proven_table_reads` as the thing to alert on.
  - Fix: `GRANT SELECT ... TO pg_monitor`, or say that monitoring must call the `_info()` functions.
- **Pacing still comes in 32 MiB bursts.** See B4.
- **check.sql has not run on the build to ship.** See B3.

## Carried over

- **Round 28, A1 (the snapshot):** fixed for the verification. Still open for the startup read and the fallback fold-forward (A3).
- **Round 28, A2 (pacing):** fixed in part. A check now has one budget, but the step is still 32 MiB.
- **Round 28, A3 (slot starvation):** fixed in part.
  - Fixed: verifications are staggered and run one at a time, and a lock wait lasts at most 1 s.
  - Still open: a startup read or a fallback fold-forward holds its slot for its whole length (B4); and A5's re-queued checks take a slot during every verification.
- **Round 28, A4 (unfiltered functions):** fixed in both functions.
- **Round 28, A5 (the segment name):** fixed.
- **Round 28, A8 (a false checksum warning):** fixed (store.rs:3352-3353).
- **Round 28's smaller notes:**
  - `run_path` now uses the run's value (store.rs:1055);
  - the warning to every backend is now a LOG once a minute (store.rs:2009-2017);
  - left-over temporary markers are now removed (store.rs:1992-1999).

## B. Overclaims

- **B1. preload.rs:18-19.** "It holds its connection for milliseconds, so it does not keep `DROP DATABASE` or `CREATE DATABASE` waiting for long."
  - The evidence: a paced verification holds the connection for about 2 minutes per 7.1 GB file, and a startup read for up to about a minute per file from disk (A4, A1).
  - *Corrected:* "Once the caches are noted, it holds its connection for milliseconds. At start, and during each verification, it holds it for as long as the read takes (minutes); DROP DATABASE, ALTER DATABASE RENAME and CREATE DATABASE ... TEMPLATE fail meanwhile."
- **B2. REPORT.md:110 and REPORT.md:86.** Row 110 says the verification "holds no lock and no snapshot, so it stops neither a DROP INDEX nor VACUUM". Row 86 says damage is found "every `proven.verify_interval` (a day by default, and only with `proven.preload`)".
  - The evidence: both are true as far as they go, but they leave out two things:
    - the read keeps a database connection for minutes (A4);
    - a database's or role's `transaction_timeout` that is shorter than the read ends it every time (A2).
  - For a `read_checks = false` index, row 86 is the only claim that a periodic check runs.
  - *Add:* "It keeps a connection to the database during the read (about 2 minutes for each 7.1 GB), so DROP DATABASE fails meanwhile. A database's or role's `transaction_timeout` that is shorter than the read ends it; pg_proven does not override that setting for the check."
- **B3. REPORT.md:73.** "A 30-minute run on the build to ship (pg_proven e11fa84, JOURNAL P138) ...; `sql/check.sql` passed on it on Postgres 18 and 17."
  - The evidence:
    - The build to ship is now 78e9f0f (P139).
    - P138's gate on 3ecc058 and P139's gate on 78e9f0f list once.py and a 15-minute fuzzer run. Neither lists check.sql (JOURNAL.md:12987-12999, 13112-13122).
    - Round 28 changed every cache lookup: `roots()` now reads a marker file (store.rs:1938-1950, 1969-2021). It also added counters to the scan (am.rs:5654-5657).
    - This repeats round 26's A4.
  - *Corrected:* name the runs on 78e9f0f (15 minutes of the fuzzer: 5,791 exact comparisons, 0 wrong), say that check.sql last passed on e11fa84, and run it on 78e9f0f.
- **B4. JOURNAL P139, and README.md:282-285 and 317.**
  - P139 says: "Two slow checks could hold the cap for every database ... Now one verification runs at a time, and a check takes a lock with a 1 s lock_timeout". The README says: "so a long verification leaves the other slots to short checks".
    - The evidence: round 28's A3 named three ways a check can run long. Two were fixed. The startup read (all of a database's caches, unpaced) and the fallback fold-forward (a whole cache written) were not changed. Two such checks still hold both default slots, and A5's re-queued checks take the second slot during any verification.
    - *Add:* "A check that reads a database's caches whole after a start, or that folds a cache forward itself, still holds its slot for that long."
  - Both also say: "at no more than `proven.verify_io_limit` a second over the whole check".
    - The evidence: the rate holds as an average from the check's start. Each 32 MiB step is read at full device speed, and then the check sleeps (store.rs:3342-3343, 3404-3412). Round 28's A2 asked for steps of 1 to 4 MiB.
    - *Corrected:* "on average over the check, in 32 MiB steps that are each read at full speed".
- **B5. README.md:305-307.** "When no worker can start (none free), the check folds forward itself, in its own worker process; queries meanwhile search the view described above."
  - The evidence: the check does this while holding a snapshot and the index's lock. On a standby, that causes a recovery conflict (A3).
  - *Add:* "It holds a snapshot meanwhile. On a standby, replayed cleanup waits for it for up to `max_standby_streaming_delay`, then ends the check."

## Checked and found no new item

- **The verification's snapshot (round 28's A1).**
  - `PopActiveSnapshot` followed by `InvalidateCatalogSnapshot` clears `MyProc->xmin` when no other snapshot is registered.
  - Read committed is forced with PGC_S_OVERRIDE, which beats database settings.
  - `in_subtransaction` takes no snapshot, and nothing in `check_planned` reads the catalog.
  - So `backend_xmin` is null during the read. X66 checks this on a primary only. Round 28's standby test (b) was not run, but the code leaves replay nothing to conflict with.
- **The plan and the read.** A file removed between the two steps reads as None and is skipped, including under a mask (store.rs:3352-3353). The budget is set once (preload.rs:292) and counts `before + read`. `pace(len)` at the end of each file paces small files.
- **`datallowconn`.** The query is a `select` (preload.rs:245-250), so a standby can run it.
- **`lock_timeout`.** It is set with PGC_S_OVERRIDE (preload.rs:241). An open that times out is caught for that index alone.
- **The EXPLAIN hook.**
  - It prints only under ANALYZE.
  - It checks every pointer and the access method.
  - It calls the previous hook first.
  - It sums over loops, and accumulates Exact with `|=` (am.rs:5654-5657, 7733-7765).
- **The pg_monitor filters.** Both functions test `has_privs_of_role(GetUserId(), ROLE_PG_MONITOR)` (rebuild.rs:1068, reindex.rs:386). Inside a view, `GetUserId()` returns the caller.
- **`active_cache_dir`.** Marker races, the cleanup of temporary files, and markers copied from backups behave as round 28 found. `run_path` now uses this value.
- **The build.**
  - The library installed in pg-T is so-15b217fd.so. It contains round 28's strings: "allows no connections: not checked", "pg_proven rebuilds 5" and "Proven Table Passes".
  - So round 28's finding that no build had the new code no longer holds.
  - The gate's own output (287 and 281 passed) is not on disk. The counts above are as P139 states them.
