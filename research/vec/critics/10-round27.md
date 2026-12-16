# Red team round 27 (2026-12-16)

A sub-agent read round 26's critique in full (09-round26.md), the write-up of its outcome (scratchpad p138.md),
the headings and carried-over lists of rounds 21 to 25, REPORT's objections table (REPORT.md:69-116) and "Not
done" list (REPORT.md:3022-3112), JOURNAL P137, pg_proven's README in full, and the parts of the source the items
below need: preload.rs in full, policy.rs in full, sigbus.rs, tableread.rs, fold.rs (header and shared table),
the memory check (am.rs:1534-1613), the filter encodings and quals (am.rs:440-815, 3880-3930), the SQL functions
and their privilege checks (am.rs:6865-7660, rebuild.rs:1025-1085, reindex.rs:381-415), the sweep and liveness
check (store.rs:2700-2960), file creation and the whole-file check (store.rs:2240-2300, 2440-2640, 3221-3290),
once.rs (masks, views, fold-forward: 160-665), reindex.rs's leftover drop, the GUC table (lib.rs:202-569), the
upgrade scripts, once.py P3/P4 and the fuzzer's generator. It diffed the four PL/pgSQL bodies of am.rs against
sql/pg_proven--0.2.0--0.3.0.sql (identical). It ran nothing: no server, no build, no test, no benchmark. Every
"predicted" result comes from reading code. Line numbers are as of pg_proven e11fa84 as committed. While this
round read it, the working tree gained uncommitted edits to am.rs, lib.rs, rebuild.rs and once.py (round 26 A8's
thread cap), so the lines below are the commit's. For open-search-bench they are as of 6fa0b3d, with REPORT.md as
modified in the working tree. Left out: everything the brief lists as
known (p138.md's "Open after this round", round 24 A3, A4, A7; round 23 A8, A11; round 25 A6, A7; recall at 2M and
4M; halfvec exact time; the partition merge; no miri/ASan; no faiss/ScaNN; backup reads; managed services;
maturity; one host; nothing past 10M; Citus), except where an item extends one and says so.

This round looked hardest at what earlier rounds covered least: the preload launcher (never reviewed as a
resource consumer), memory paths outside the build that round 26's fix did not touch, databases outside
`pg_default`, the RAM-disk recipe, and what the newest README sections promise.

## A. Objections, ranked by harm in a sales cycle

**No HIGH item was found.** The closest is A1: a remaining way for an allocation failure to restart the server,
but only under strict overcommit (or an address-space limit) and at particular moments. Three MEDIUM items follow
(A1 to A3); the rest are LOW.

### A1. "Your fix made a failed build an ERROR, but our read replica still crashed under memory pressure: the first query after each VACUUM on the primary allocates hundreds of MB that cannot fail gracefully." (outage; VERIFIED in code, trigger PREDICTED; extends round 26 A1, marked fixed)

**Severity:** MEDIUM. A crash restart of every session, the outcome round 26 rated HIGH, is still reachable through
paths the fix did not cover. The trigger needs strict overcommit or `RLIMIT_AS` and a node near its limit, so it
is rarer than round 26's (which every build hit).
**Status:** VERIFIED in code (allocations and missing checks); trigger PREDICTED.
**Testable here:** yes. Part (a) uses X62's method; part (b) needs `vm.overcommit_memory = 2` set for the whole
machine for a few minutes.

**What the docs and code say.**
- README.md:1910 is a heading: "**Out of memory is an ERROR, not a crash**". README.md:1926-1929 says the build's
  arrays, the column orders and "reads of an index's records from its pages give the same ERROR ... Other
  allocations, smaller and not sized by rows, can still end the backend". REPORT.md:75 says the same.
- `once::alive_of` (once.rs:233-241) makes a mask over a cache file from the pages. It uses these allocations,
  and none of them can fail gracefully:
  - `built_ids` reads the built ctids through `read_run`, which is fallible (store.rs:1560), then `.collect()`s
    them into a second `Vec<u64>` of 8 bytes a row (once.rs:173).
  - `alive` is collected at 8 bytes a row (once.rs:237).
  - `record_words` takes 8 bytes for each folded record, with `Vec::with_capacity(n)` (store.rs:1588).
  - `keep_bits` builds `order: Vec<(u64, u32)>`, 16 bytes a row (store.rs:1626).

  In all, about 32 to 40 bytes a row: 0.3 to 0.4 GB at 10M rows. Rust aborts the process when any of these
  allocations fails.
- `alive_of` runs in three places:
  - `mask_forward` (once.rs:627-631). This is how "a node that has the cache file but not the mask (a standby, or a
    node that lost the mask) makes the mask from the index's pages" (README.md:963-964), after every VACUUM on the
    primary that removes rows and writes a mask (the usual case, README.md:955-961). The first process that needs
    the mask makes it under the fold lock: a query's backend, through `once::find(..., Find::Forward)` from
    `wait_or_pass` (rebuild.rs:937), or a rebuild worker or preload check.
  - `make_view` (once.rs:306-316). One query backend of a standby makes a view for an index of up to
    `proven.view_rows_max` (2M) rows (README.md:119-122).
  - The fold-forward (once.rs:530).

  None of these paths calls the memory check, which only the build (am.rs:1684) and the cache's rebuild
  (rebuild.rs:1556) call.
- The check admits each process on its own and reserves nothing. `memory_room` reads `CommitLimit - Committed_AS`
  once (am.rs:1562-1581). So two memory-heavy jobs that start together both see the whole room:
  - two rebuild workers (`proven.max_rebuild_workers` is 2 by default) that `proven.preload` starts together after
    a restart, `pg_upgrade` or a restore;
  - two builds (`pg_restore -j`, or a `CREATE INDEX` beside the REINDEX worker).

  After the check, some allocations still cannot fail gracefully: the rebuild's chunk buffer,
  `floats.reserve(group.len() * d)` (rebuild.rs:1739), and the vendored product's
  `Vec::with_capacity(lhs_size + rhs_size)` (vendor/private-gemm-x86/src/lib.rs:1294, 1310).
- X62 tests the build, the rebuild's check and the column orders. No test runs a standby's mask, a view or a
  fold-forward under a limit, and none runs two builds or rebuilds at once.

**Gap.** Under strict overcommit, the setting the README now advertises as safe, a standby can still restart:
- the first search after each replayed VACUUM mask, or a view on a standby, can turn a failed allocation into a
  crash restart (on a standby that is every read session, and replay restarts from the last restartpoint);
- so can two rebuilds after a restart.

With `proven.preload` and a RAM `cache_dir` (see A4), crash recovery leaves the same caches missing, the launcher
starts the same two rebuilds, and the crash can repeat.

**Test (under 12 minutes; about 1 GB of disk).**
- (a) The standby's mask:
  1. Set up a primary and a standby with 200,000 rows of `vector(256)` and a format 5 index. Start the standby
     under `prlimit --as=L` (X62's method), or with an `LD_PRELOAD` shim that fails `malloc` and anonymous `mmap`
     requests of 1 MiB or more while a flag file exists. The shim models strict overcommit refusing the request.
  2. On the standby, run one exact search. Open session 2 there and leave a transaction open.
  3. On the primary, `DELETE` 5% of the rows and `VACUUM` (this writes a mask).
  4. Raise the flag (or bisect L downward from the backend's VmSize plus the cache's size), then run one exact
     search on the standby.
- (b) Two rebuilds:
  1. Build two format 5 indexes of 200,000 rows. Stop the server and remove their caches.
  2. Set `vm.overcommit_memory = 2` and `vm.overcommit_kbytes` so that CommitLimit is Committed_AS plus about 1.3
     times one rebuild's estimate (the check's NOTICE and ERROR print the room).
  3. Start with `proven.preload = on` and watch for 3 minutes. Restore the sysctl afterwards, and run nothing else
     meanwhile.

**Expected if pg_proven is right:** an ERROR (53200) in the backend or worker, session 2 keeps its transaction, and
no "terminated by signal" in the log.
**Predicted:**
- (a) "memory allocation of N bytes failed", with N about 8 or 16 times the rows, then signal 6. The standby ends
  every session, session 2 included.
- (b) Both workers pass the check and one aborts. The server crash-restarts, and the preload check starts both
  rebuilds again.

**Fix.**
- Use `try_reserve` in `alive_of`, `record_words` and `keep_bits`, and drop the second copy in `built_ids`
  (decode in place).
- Run the room check before a mask, a view, a fold-forward and a fold.
- Have the check record what it admits in shared memory (a counter of granted commit), so a second process sees
  that much less room.
- Add cases (a) and (b) to X62.
- Correct README.md:1910 and 1928-1929 (B1).

### A2. "Our databases live in their own tablespaces, and your preload launcher never looks at them: our standbys were not ready after your automatic REINDEX, and the daily check you told us to rely on never ran." (availability, silent loss of a safety net; VERIFIED in code)

**Severity:** MEDIUM. A documented feature does nothing, without a message, for a common enterprise layout. A
database created `TABLESPACE fast_ssd` or moved by `ALTER DATABASE ... SET TABLESPACE` is affected.
**Status:** VERIFIED in code.
**Testable here:** yes, with in-place tablespaces (`allow_in_place_tablespaces`, as once.py X4 uses).

**What the docs and code say.**
- The launcher lists databases with `std::fs::read_dir("base")` (preload.rs:57-66). A database whose default
  tablespace is not `pg_default` keeps its directory under `pg_tblspc/<oid>/PG_18_*/<dboid>/`, and `base/<dboid>`
  does not exist. So the launcher never checks it:
  - not at startup;
  - not every 5 minutes, or every 30 s on a standby (preload.rs:42, 101);
  - not after a replayed build.
- Everything that hangs off those checks is lost for such a database:
  - "the cache of an index REINDEXed on the primary was there 1.6 s after the REINDEX returned, with no query"
    (README.md:265-267);
  - on a standby, the fold-forward between queries, "so that its caches follow the folds it replays"
    (README.md:262-263; preload.rs:10-13);
  - the daily whole-file check, "with `proven.preload` on, a database's check reads each cache file whole once an
    interval" (README.md:279-286, 425-428);
  - the standby's removal of a dropped or REINDEXed index's cache (README.md:551-553).
- An index kept in a tablespace of its own (`CREATE INDEX ... TABLESPACE idx`) in a `pg_default` database has the
  same flaw in a smaller form. Its REINDEX makes its file outside `base/<db>`, so the replay does not trigger the
  1 s check, only the 30 s periodic one.
- No test makes a database in another tablespace. X4, X8 and X9 use tablespaces for an index or for temporary
  files.

**Gap.** On such a database:
- After each automatic REINDEX (at 4 times growth, or after a build's worth of deletes), a standby has no cache
  until a query asks. Queries then plan around the index or wait for it (`proven.rebuild_wait` -1), about 3
  minutes an index at 10M.
- After a promotion, the first queries wait for a fold-forward that rewrites the whole cache.
- An index built `WITH (read_checks = false)` there gets no whole-file check at all. REPORT.md:85 says of such
  indexes: "until one runs, its searches can return wrong rows".
- Nothing in the log or in `proven_table_reads` says that the launcher skips the database.

**Test (under 10 minutes; small).**
1. Set up a primary and a standby, both with `shared_preload_libraries = pg_proven` and `proven.preload = on`.
   Set `proven.verify_interval = 2s` on the standby, and `allow_in_place_tablespaces = on` on both.
2. Run `CREATE TABLESPACE ts LOCATION ''`, then `CREATE DATABASE dts TABLESPACE ts` and `CREATE DATABASE dbase`.
   In each, load 20,000 rows of `vector(64)` with a proven index.
3. `REINDEX` both indexes on the primary. Wait 5 s, sending no query to the standby, then run `proven_files()` on
   the standby in each database.
4. Damage 4 KiB of each standby cache file under the running server, keeping its times (as once.py V2 does).
   Wait 10 s and look in the log for "fails its checksum".
5. Fold twice on the primary, leave the standby idle for 60 s, promote it, and time the first exact query in each
   database.

**Expected if pg_proven is right:** the same in both databases.
**Predicted:**
- dbase: the new cache about 2 s after the replay, the damage found within about 2 s, and an immediate first query
  after the promotion.
- dts: no cache until a query asks, the damage never found, and a first query after the promotion that waits for
  a fold-forward.

**Fix.**
- List databases from the catalog, as the autovacuum launcher does with `get_database_list()`.
- Watch each database's directory in its default tablespace, and in every tablespace that holds a proven index.
- Add a once.py case for a database in another tablespace.

### A3. "With preload on, your extension starts a superuser backend in our database every second while our app uses temp tables, and on our multi-database host it takes every background-worker slot every 30 seconds." (resource governance; VERIFIED in code, costs PREDICTED; extends round 24 A6)

**Severity:** MEDIUM. Background CPU and worker slots, driven by ordinary activity and not bounded by any
setting. `proven.preload` is the recommended setting for standbys, and HA tools apply one configuration to every
node, so primaries run it too.
**Status:** VERIFIED in code.
**Testable here:** yes.

**What the docs and code say.**
- The launcher reschedules a database for checks at 0, 1, 3, 7, 15 and 30 s whenever the modification time of
  `base/<db>` changes (preload.rs:38, 105-106).
- README.md:259-261 says that time is one "which a replayed build or REINDEX changes". In fact any file made or
  removed in the directory changes it:
  - a temporary table (its files are `base/<db>/t<n>_<relfilenode>` while `temp_tablespaces` is empty, the
    default), both when it is created and when it is dropped;
  - a new table or index, and `TRUNCATE`;
  - each new 1 GB segment, and each FSM or VM fork;
  - each rewrite of `pg_internal.init`.
- So a database with steady temporary-table use gets a check every second. There is one check of a database at a
  time (preload.rs:128).
- Each check is a dynamic worker connected as the bootstrap superuser (preload.rs:162). It opens every proven
  index, maps each cache and sweeps the cache directories (preload.rs:185-235), so its cost grows with the number
  of indexes (partitions) and files.
- There is no cap across databases:
  - At startup, every database is due six times in 30 s.
  - Every 30 s on a standby (every 5 minutes on a primary), every database is due at once (preload.rs:101, 109).
  - The launcher starts a check for each due database (preload.rs:127-147) until `max_worker_processes` is full.

  Checks are the one kind of pg_proven worker without a cap. Folds and rebuilds got caps because they "share
  `max_worker_processes` with parallel query and replication" (README.md:209-213, 748-750; round 24 A6).
- When no slot is free:
  - an insert that reaches the fold line folds the rows itself and waits (fold.rs:15-18), and at 10M a fold
    writes 7.2 GB;
  - parallel queries get fewer workers;
  - logical replication workers fail to start.
- The daily check reads each cache whole with no I/O cost limit, holding the index's AccessShareLock throughout
  (preload.rs:196, store.rs:3261-3290). That is 28 to 57 s at 10M from a cold disk, by README.md:272-275's own
  estimate. A DDL statement that wants the index's lock waits for the read, and every later query on the table
  queues behind the DDL.

**Test (under 12 minutes; small).**
- (a) One database:
  1. Create a table of 100 partitions of 2,000 rows `vector(64)`, each with a proven index, and set
     `proven.preload = on`.
  2. Run pgbench with `-c 4 -T 120` and the script
     `BEGIN; CREATE TEMP TABLE x (i int) ON COMMIT DROP; INSERT INTO x VALUES (1); COMMIT;`.
  3. Every 50 ms, sample the pids in `pg_stat_activity` whose `backend_type = 'proven preload check'`, and count
     the distinct ones.
  4. Sum the CPU of the postmaster's children (from /proc), with preload on and then off.
- (b) Twelve databases, each with the same temporary-table load, and `max_worker_processes = 8`:
  1. In another database, loop `EXPLAIN (ANALYZE) SELECT count(*)` over a table of 1M rows, with
     `max_parallel_workers_per_gather = 2`, and record "Workers Launched".
  2. Record the inserts at the fold line that fold the rows themselves.

**Expected if pg_proven is right:** about one check a database every 5 minutes, and no change in parallel
workers.
**Predicted:**
- (a) About 60 checks a minute in the database under load, costing tens of percent of a core with 100 partition
  indexes.
- (b) Bursts with "Workers Launched: 0".

**Fix.**
- Cap concurrent checks, as `proven.max_fold_workers` caps folds, and stagger the periodic checks.
- Trigger a check on proven indexes' file numbers changing in `pg_class`, read from one connection, not on the
  directory's mtime. At least ignore `t*` files.
- On a primary, drop the periodic check except for verification.
- Give the verification a cost delay, and take the index's lock per chunk, not for the whole read.

### A4. "We followed your RAM-disk recipe. Now every restart of the service, not just a reboot, rebuilds every vector index from the table." (availability; VERIFIED in docs; extends round 26 A6)

**Severity:** LOW. It is a documentation fix, but the cost is large. README.md:451-456 recommends `cache_dir` on a
systemd `RuntimeDirectory=` and says the cache "is made again after a reboot". systemd removes a unit's
`RuntimeDirectory` whenever the unit stops, unless `RuntimeDirectoryPreserve=yes` (or `restart`) is set; the
default is no (systemd.exec(5)).

So every `systemctl restart` removes every cache: a configuration change that needs a restart, a minor upgrade,
or a Patroni restart if the directory belongs to its unit. Each format 5 index then rebuilds from the table, two
at a time (`proven.max_rebuild_workers`), about 3 minutes each at 10M rows, and the planner prices the indexes out
meanwhile: about 30 minutes of sequential scans for 20 such indexes. Under strict overcommit it also feeds A1 (b).

**Status:** VERIFIED (README text against systemd's documented default).
**Testable here:** not as written: this machine has no systemd. Removing the directory between stop and start
reproduces the effect, and once.py's lost-cache tests already cover that path; the defect is in the recipe.
**Fix.** Add `RuntimeDirectoryPreserve=yes` to the recipe, and say that a reboot still empties it.

### A5. "On our btrfs volume, a fold near a full disk killed a backend and restarted the cluster." (outage on copy-on-write file systems; VERIFIED in code, trigger PREDICTED)

**Severity:** LOW.

**What the code says.**
- Only read maps are guarded against SIGBUS: `Guarded` wraps `memmap2::Mmap` only (sigbus.rs:87-125).
- Cache files are written through `MmapMut`: in `write_mapped` (store.rs:2466), in `create_mapped`
  (store.rs:2589-2599, used by the build and the rebuild at rebuild.rs:1537) and in `shorten_mapped`.
- These writes rely on `posix_fallocate` to reserve blocks "so that writing it through a map cannot fault for want
  of space" (store.rs:2248-2286).
- On copy-on-write file systems that reservation is no guarantee. btrfs reserves data or metadata space at
  `page_mkwrite` and returns SIGBUS when it cannot. OpenZFS's fallocate reserves nothing.
- A SIGBUS on a write map goes to the default action, so the backend dies and the postmaster restarts every
  session.

**Status:** VERIFIED that write maps are unguarded; the fault on a full btrfs or ZFS volume is PREDICTED.
**Testable here:** no. The kernel has btrfs, but `mkfs.btrfs` and the ZFS tools are not installed.
**Fix.**
- Guard write maps too: map a writable zero page, mark the map failed, and discard the file.
- Or write with `pwrite` where `statfs` reports btrfs or ZFS.
- Name the limit in the README.

### A6. "We upgraded pgvector's package. Your extension never warned that its exactness depends on pgvector's arithmetic." (correctness safeguard; VERIFIED in code)

**Severity:** LOW. `check_pgvector_version` (am.rs:1826-1844) reads `pg_extension.extversion`, the version of the
SQL objects, once a backend, at `CREATE INDEX` only. A distribution package upgrade replaces `vector.so` without
`ALTER EXTENSION vector UPDATE`, so extversion keeps saying 0.8.x while the running code is another release.
Indexes built before are never checked again. README.md:55-56 presents this as the guard (B6).

**Test (5 minutes, scratch cluster).** `UPDATE pg_extension SET extversion = '0.9.0' WHERE extname = 'vector'`,
then `CREATE INDEX`. Reset the version, and `CREATE INDEX` again.
**Predicted:** a warning in the first case, with the 0.8.7 library loaded; no warning for the second index, nor
for the earlier one. The check follows the catalog, not the code.
**Fix.**
- Compare the loaded library's version (Postgres 18's `pg_get_loaded_modules()` where pgvector declares one, or
  the library file's hash) at each backend's first scan as well.
- In Upgrading, tell users to run `proven_verify` on every proven index after a pgvector upgrade.

### A7. "A reload that moved `proven.cache_dir` made every index on the node read its table." (ops; VERIFIED in code)

**Severity:** LOW. `proven.cache_dir` is a SIGHUP setting (lib.rs:262-268), and `store::roots()` reads it at
every call (store.rs:1937-1949). After `ALTER SYSTEM SET proven.cache_dir = ...; SELECT pg_reload_conf()`:
- the old caches are not found;
- every format 5 index rebuilds from the table, two at a time, and the planner prices it out meanwhile;
- the old files are never removed (README.md:480-483).

The setting's description says to set it before the server starts, but its context invites a reload.
**Test (5 minutes).** 20,000 rows; `cache_dir = A`, restart, query; then set it to B, reload, and query. Read
`proven_rebuilds` and `proven_table_reads`, and run `du A`.
**Predicted:** a rebuild starts, and A keeps its files.
**Fix.** Make it a postmaster setting, or keep searching the old root until the next restart.

### Smaller notes (LOW, VERIFIED)

- **The wall clock in rebuild.rs.** rebuild.rs:153-156 uses `GetCurrentTimestamp` for these timers:
  - the 1 s escape when a rebuild worker waits on a lock (rebuild.rs:626): with the clock stepped back, a scan
    waits behind a worker that waits behind the scan's own lock, until `statement_timeout`;
  - the 10 s wait for a free worker (rebuild.rs:516);
  - the retry pause (rebuild.rs:494).

  fold.rs (115-117) and reindex.rs moved to CLOCK_MONOTONIC for this reason.
- **`datallowconn = false`.** Preload checks connect with flags 0 (preload.rs:162). A database with `datallowconn
  = false` (other than template0 and template1) makes a check fail with FATAL every 30 s on a standby.
- **`read_checks = false` is never fuzzed.** tests/fuzz.py:237-238 sets `read_checks = true`, which is the
  default, so the fuzzer never builds `read_checks = false` (the PROVEN08 layout, which has its own read path).
- **`proven_rebuilds` shows every database.** The view (rebuild.rs:1076-1079) shows every database's rebuilds
  (index oid, pid, state, progress) to any role.

## Carried over

- **Round 26, A1** (an allocation failure crashed the server): fixed for the build. A1 here covers the masks,
  views and fold-forwards the fix did not reach, and the race between two admitted builds.
- **Round 24, A6** (rebuilds took every worker slot): fixed with caps. A3 here covers preload checks, which have
  no cap.
- **Round 26, A6** (a cold restart's read): the README's RAM recipe turns every service restart into a rebuild
  from the table (A4).

Checked and found no new item:
- The privilege checks of every SQL function:
  - `with_index` checks table SELECT (am.rs:6905-6911);
  - `proven_set_calibration` requires the owner;
  - `proven_files` is limited to `pg_monitor`;
  - `proven_verify` and `proven_measure_recall` run their queries as the caller, so row security applies to both
    sides.
- The PL/pgSQL bodies of the upgrade script match am.rs byte for byte.
- The policy rewrite:
  - `EXISTS` is refused with LIMIT, OFFSET, aggregates, GROUP BY, HAVING, DISTINCT, windows, SRFs, CTEs or a
    non-relation range table entry (policy.rs:517-533, 640-645);
  - `NOT` is not descended into (policy.rs:468-470);
  - leaky functions are checked across quals, output, joins and the inner tables' own policies.
- The planner hooks: `skip_unread_distance` touches only a Limit directly over a proven Index Scan, and
  `skip_rank_sort` checks for an ascending int8 sort, the window's `winref` and no PARTITION BY.
- The numeric filter's strict `<`/`>` mode is recomputed from the index's current typmod, so it is safe after a
  binary-coercible `ALTER COLUMN TYPE`.
- `<> ANY(array)` keeps the union semantics (am.rs:3913-3919).
- Leftover `_ccnew`/`_ccold` indexes are dropped only when invalid, proven, on the same table and lock-free.
- Under 2PC, waiting rows and the serialization check run at PRE_PREPARE (am.rs:2717).
- Replica identity FULL cannot pick a proven index (no compare-type translation in the access method).
- `ON CONFLICT`'s super-deleted tuple: the deferred filing of its ctid could only be wrong if a whole VACUUM
  index pass ran inside one 32-row batch, which is not reachable in practice.
- The DSM spin locks contain no Postgres calls.
- `cache_dir_safe` caches its verdict for each backend's setting, which is safe because only the server's own
  user can change those directories.

## B. Overclaims

- **B1.** README.md:1910: "**Out of memory is an ERROR, not a crash (red team round 26, A1).**" README.md:1928-1929:
  "Other allocations, smaller and not sized by rows, can still end the backend if the limit is reached at one of
  them." REPORT.md:75 has the same sentence.
  - The evidence: a standby's mask, a view and a fold-forward allocate about 32 to 40 bytes a row through
    allocations that cannot fail gracefully (once.rs:173, 237; store.rs:1588, 1626). These paths are not checked,
    and the check admits each process alone (A1).
  - *Corrected:* "A build and the cache's rebuild check their need first, and the arrays of the build, the column
    orders and page reads fail with an ERROR. A standby's mask, a view and a fold-forward still allocate about 32
    to 40 bytes a row that end the backend if refused (0.3 to 0.4 GB at 10M rows), and two builds started
    together each see the whole room (round 27, A1)."
- **B2.** README.md:259-263 says the launcher reads "the modification time of each database's directory under
  `base/` (which a replayed build or REINDEX changes)", and checks "every database at startup and every five
  minutes (every 30 s on a standby)".
  - The evidence: databases whose default tablespace is not `pg_default` have no `base/` directory and are never
    checked (A2). The time also changes with every temporary table, new relation, segment and fork (A3).
  - *Corrected:* "... every database whose directory is under `base/` (not one created in or moved to another
    tablespace: round 27, A2). The directory changes with any file made or removed in it, temporary tables
    included, and each change schedules six checks over 30 s."
- **B3.** README.md:280-281: "with `proven.preload` on, a database's check reads each cache file whole once an
  interval". README.md:426-428: "So with `proven.preload` on, a check reads each file whole every
  `proven.verify_interval`".
  - The evidence: not for a database in another tablespace (A2).
  - *Add:* "(databases under `base/` only; for others, schedule `proven_verify`)".
- **B4.** README.md:263-264: "A check is a worker connected to the database for milliseconds". preload.rs:16 says
  the same.
  - The evidence: at startup a check reads each unnoted cache whole, 1.9 to 2.1 s at 10M warm and 28 to 57 s cold
    by README.md:268-275. At each verification it reads every cache whole, holding each index's lock meanwhile.
  - *Corrected:* "... for milliseconds when every cache is noted; at startup and at each verification it reads
    each cache file whole, seconds to a minute at 10M rows, holding that index's lock."
- **B5.** README.md:453-456: "such as one that systemd makes with `RuntimeDirectory=postgresql-proven` ... its
  cache is made again after a reboot".
  - The evidence: systemd removes the directory at every stop of the unit unless `RuntimeDirectoryPreserve=yes` is
    set (A4).
  - *Corrected:* add `RuntimeDirectoryPreserve=yes`, and "without it, every restart of the service, not only a
    reboot, removes the caches".
- **B6.** README.md:55-56: "`CREATE INDEX` warns under another series".
  - The evidence: the check reads `pg_extension.extversion`, not the loaded library, and runs only at `CREATE
    INDEX` (A6).
  - *Corrected:* "... warns when the installed pgvector's SQL version is of another series. A library upgraded
    without `ALTER EXTENSION vector UPDATE`, and indexes built before an upgrade, are not checked: run
    `proven_verify` on each index after upgrading pgvector."
- **B7.** REPORT.md:87: "`ALTER EXTENSION pg_proven UPDATE` goes from 0.1.0 to 0.2.0; the catalog then equals a
  fresh install". README.md:1982-1984: "leaves the catalog as a fresh `CREATE EXTENSION` makes it".
  - The evidence: REPORT's sentence is stale, since the 0.2.0 to 0.3.0 path exists. The test behind both, once.py
    P3 (tests/once.py:362-378), compares each operator class's operators and the names of the extension's member
    functions and views. It does not compare their volatility, strictness, parallel safety, privileges, function
    or view bodies, or comments. No difference is known: this round's diff found the four PL/pgSQL bodies
    identical. The claim is wider than the test.
  - *Corrected:* "... takes 0.1.0 to 0.2.0 and 0.2.0 to 0.3.0; once.py P3 checks that the operator classes and
    the set of functions and views then match a fresh install."
