# Red team round 32 (2026-12-17)

A sub-agent read pg_proven's working tree in /home/user/pg-once-c2 against 965b022: the diff of `src`, `tests/once.py` and `README.md`, and the code around it. In pg_proven it read all of sigbus.rs; in am.rs the `Spool`, `make_segment`, `ambuild`, `grow`, `grow_once`, `proven_fold` and the price term; in store.rs `write_run`, `map_run`, `Locked::extend`, `append`'s block choice, `write_mask`, `write_built`, `seal`, `write_mapped`, `write_out`, `create_mapped`, `shorten_mapped`, `adopt`, `name_cache_kept` and `name_cache`; in rebuild.rs the write path, `cache_ready`, `lost`, `noted`, `have` and `request`; all of preload.rs; lib.rs's `worker_settings` and `fault`; once.py's X73, X74, `Node.sql`, `load`, `exact` and `info`. It read rounds 30 and 31 (13-round30.md, 14-round31.md), the README's write-map, launcher and price passages, and the draft journal entry P141. Outside pg_proven it read pgrx 0.20.1's `bgworkers.rs`, memmap2 0.9.12's `flush`, and the kernel's `Sums` in check.rs at the pinned commit (proven 30cea3e, by `git show` in /home/user/proven). There is no Postgres or Linux source here outside /root/vecbench, which was off limits, so their behaviour is cited by function name as the agent knows it from Postgres 17 and 18 and Linux 6.x. It ran nothing: no build, no server, no test, no network. It used only read-only shell commands (`git diff`, `git show`, `grep`, `sed`, `which`). Every "predicted" result comes from reading code.

Line numbers: src, README.md and once.py as they stand in the working tree; pgrx at 0.20.1; memmap2 at 0.9.12; the kernel at 30cea3e.

## A. Findings

**One HIGH item (A1), with a predicted trigger, in older code next to round 31's fix.** Round 31's A1 is fixed for the cache file: the new flush reaches `msync`, it comes after the last read-back, and it also sees errors from before `shorten_mapped` opened the file again. But a build reads back a second file that nothing ever syncs: its temporary file of vectors, the spool. The same write error at writeback, which raises no signal, silently gives the build zeros as input. The build commits, and exact searches miss rows.

**I found no HIGH item in the new code itself.** There is no MEDIUM item. A2 to A4 are LOW.

### A1. "Our 10M-row CREATE INDEX ran while the disk under pgsql_tmp was throwing write errors. It succeeded with no message. Since then, exact searches on the primary miss rows that a sequential scan finds. The standby answers right. Your notes say a write error at writeback now fails a build." (wrong rows; code path VERIFIED, trigger PREDICTED; older code, next to round 31's fix)

**Severity:** HIGH, by the rule round 31 used for its A1: the same trigger (a write error reported only at writeback) on another file the build reads back. For context: Postgres's own sorts, and a B-tree build that spills, have the same exposure on their temporary files; pgvector's IVFFlat build sorts, so it shares it too. pgvector's HNSW build does not: it reads the table through shared buffers.
**Status:** the code path is VERIFIED. The kernel's handling of failed writeback, and the trigger, are PREDICTED.
**Testable here:** yes, with a fault point (about 20 minutes), or with a real device: `losetup` and `mkfs.ext4` are installed (`which`). Neither may run while the gate runs.

**What the code does.**
- `ambuild` spools each row's vector to a Postgres temporary file with `FileWriteV` (am.rs:1018-1028; the file from `OpenTemporaryFile`, 1000-1001). Nothing syncs that file. Postgres never syncs temporary files either.
- It then maps the file read-only (am.rs:1035-1041, 1935). The kernel builds the segment from that map: `kernel_refuses`, the k-means passes, the encoding windows and the recall measurement all read it.
- The only checks of that map look for the SIGBUS mark (am.rs:1968, 1998).
- The new flush in `make_segment` (am.rs:1856-1863) covers the cache file the build writes, not the file it reads.
- So round 31's case reaches the build through its input:
  - the kernel writes a spool page back and fails; Linux marks the page clean and records the error on the file;
  - the page is evicted; a later read through the map gets what the disk holds (zeros for a block never written), with no signal;
  - a spool larger than the free page cache is evicted during the build: 10M rows of halfvec(768) make a 15 GB spool.
- The kernel encodes those rows from the zeros. Nothing compares them with the table. The read checks are made over the wrong codes, so `proven_verify` finds the file sound.
- A scan hands out lower bounds, and the executor rechecks only the rows handed out (am.rs:1-8, 6622). A row encoded from zeros gets a wrong bound and can be ruled out, so an exact search misses it.
- How long it lasts:
  - Format 5 keeps the codes only in the cache file. Folds copy codes forward. So the primary keeps the wrong codes until a REINDEX, or until its cache is made again from the table. A standby makes its cache from the table and answers right.
  - Format 4 keeps the codes in the pages: wrong everywhere until a REINDEX.
- **A second, weaker path: the files of unfolded rows.**
  - `write_run` writes a batch for the node's other backends with `write()` and never syncs it, by design ("Not synced", store.rs:1149-1158). It computes the checksum from the page cache and notes the file sound at once (store.rs:1186-1197).
  - `map_run` then skips the whole-file checksum for a noted file (store.rs:1246-1248).
  - So the file checksum never sees a page that writeback lost after the note. The rows' read checks are the remaining guard. They are sums (kernel check.rs `Sums`): where a page holds both a unit and its check words, both read as zero, and zero matches zero. Where they lie on different pages, the check fails and the file is made again.
  - Run files are small and fresh, so they are less likely to be evicted before use.

**Predicted failures.**
- A CREATE INDEX of a large table, on a host whose temporary volume reports a write error (a thin pool out of room, a media error, an iSCSI path lost under fail-fast multipath), builds and commits with no message.
- The rows in the lost pages are encoded as zero vectors. Exact searches near those rows miss them on the primary. `proven_verify` passes.
- With `temp_tablespaces` unset, the spool shares the data volume. A writeback error on the spool alone still does not make Postgres's checkpoint fail: the error is recorded per file.

**Test.**
1. Add a fault point, `proven.inject_fault = 'spool_page_lost'`. In `ambuild`, after `state.vectors.map()`, on the backend's thread:
   - sync the spool (`FileSync`);
   - punch 64 KB out of its middle through a new descriptor (`fallocate(PUNCH_HOLE | KEEP_SIZE)`). The punch drops those cached pages, so the next read through the map returns zeros, with no signal;
   - make the error check that the fix adds report EIO once, as `cache_flush_eio` does.
2. Run CREATE INDEX (`halfvec_l2_ops`) on X73's 20,000 rows with the fault set. Then, without it, run 50 exact searches whose queries are the vectors of the punched rows. Compare each with a sequential scan, and run `proven_verify`.
3. With a real device (root; not while the gate runs): make a 2 GB sparse file on a 200 MB tmpfs, attach it with `losetup`, run `mkfs.ext4`, mount it, and make it a tablespace in `temp_tablespaces`. Build an index whose spool is larger than 200 MB, in a memory cgroup smaller than the spool.

**Expected if pg_proven is right:** CREATE INDEX fails with an ERROR.
**Predicted:** CREATE INDEX commits; the searches miss the punched rows; `proven_verify` reports the file sound.

**Fix.**
- After the build's last read of the spool, before `drop(map)` (am.rs:2002), call `FileSync` on the spool and raise an ERROR if it fails. Linux reports a writeback error to every file opened before it, even after the page was evicted.
- A cheaper check (Linux only, PREDICTED): `sync_file_range(fd, 0, 0, SYNC_FILE_RANGE_WAIT_BEFORE)` returns the same error without writing the pages that are still dirty. Those were never written back, so they still hold the right bytes.
- For run files: sync before the rename and the note, or note a file sound only after a sync.
- Say in the README that the build's temporary file is checked so.

### A2. "Your test says a template database is not checked. On a build that does check templates, it still passes in most runs." (a test that likely cannot fail; VERIFIED in code, outcome PREDICTED; round 31's A4, not yet fixed)

**Severity:** LOW. The code skips templates; the test does not show it.
**Testable here:** yes.

**What the code does.**
- X74 builds tmpl's index, marks tmpl a template (once.py:11568), and removes its cache (11570-11571). Then it sleeps 1 s (11573), and only then opens its window (11574).
- The index's new file queued six checks of tmpl, 0, 1, 3, 7, 15 and 30 s after the launcher saw it (preload.rs:54, 208).
- On a build that checks templates:
  - The first check after the removal is the one due at 0 s or at 1 s. For a build that takes under a second (2,000 rows of 32 dimensions), both fall inside the 1 s sleep.
  - That check finds no cache (`cache_ready`, or `lost` when the cache was noted earlier: rebuild.rs:244-253, 298-308). It logs "have no cache on this node: their rebuilds are started" before the window opens (preload.rs:475-477).
  - The rebuild it starts publishes the cache and notes it (`have`, rebuild.rs:1731), in a fraction of a second.
  - Each later check of tmpl, including the six that the `999999` file queues, finds a noted cache and logs nothing (`fresh` is false, preload.rs:440, 452).
- So `tmpl_checked` stays false. The window catches a check only when the next check comes while that rebuild still runs.
- The draft says that the round 29 library reported the template checked. That run may have been such a case. Timing decides the outcome, not the code.

**Test.** Remove `!(*form).datistemplate` (preload.rs:146) and run X74 five times.
**Expected if the test is sound:** it fails each time. **Predicted:** it passes in most runs.
**Fix.**
- Assert on the postmaster's DEBUG1 line 'starting background worker process "proven preload check of database {tmpl}"' after IS_TEMPLATE commits. `log_min_messages` is `debug1` in X74, and once.py:10942 already does this. Round 31 suggested it.
- Or remove the cache after the window opens, just before the `999999` file is written.

### A3. "Your test says a read fault while CREATE INDEX writes its pages fails the build. The fault still comes before the copy. And your EIO case takes the flush's place instead of failing it." (a test that cannot see two of its fixes; VERIFIED; round 31's A3, partly fixed)

**Severity:** LOW. The code is right as written; the test would not notice if it stopped being right.
**Testable here:** yes.

**What the code does.**
- The grow's copy fault is fixed: it is now injected inside `adopt`'s last check (am.rs:3954-3959). With the call to `sound` removed, or its result ignored, the grow adopts and X73 (e) fails. So (e) now tests that check.
- The build's copy fault is not. `cache_map_late_copy` still marks the map before `Segment::from_bytes`, `v5_bytes` and `write_new` (am.rs:2010-2012, against 2013-2027). With `ambuild`'s check (2028-2031) moved to just before the copy, X73 (d) still passes.
- `cache_flush_eio` replaces the flush: `if fault { Err(EIO) } else { map.flush() }` (am.rs:1859). With the `else` branch made `Ok(())`, (d) and (e) still pass. The test shows the error path. It does not show that a real `msync` runs, or that it reports a real writeback error.
- Still no format 4 build (`WITH (codes_in_pages = true)`), where `ambuild` and `adopt` copy the whole map. P141 documents this, and the fold's and the rebuild's stops.
- (d) does not check that the faulted builds left no file in pg_proven. `temps()` is asserted for (a) and (b) only (once.py:11534-11535).

**Test.** Make one change at a time and run X73 each time:
- `ambuild`'s check moved to just before `let id = match hash_key`;
- the flush's `else` branch made `Ok(())`.

**Expected if the test is sound:** each run fails. **Predicted:** each passes.
**Fix.**
- Inject the build's copy fault inside the copy: in `write_new`'s page loop, or in `v5_bytes` after it read half, as the grow's now sits inside `adopt`.
- Test the flush against a real writeback error: the loop device on a full tmpfs (A1's step 3; round 31's A1, step 4).
- Add a format 4 case. Assert `temps()` after (d).

### A4. "We cancel stray background queries with pg_cancel_backend. Each cancel restarts your launcher and resets its schedule. During a long lock on pg_database, a terminate does nothing at all." (preload stopped or reset; VERIFIED in code, Postgres behaviour from its source as known; round 31's A2, partly fixed)

**Severity:** LOW. Only a superuser can signal the launcher, and queries still make missing caches themselves.
**Testable here:** yes.

**What the code does.**
- **Cancel.** The launcher registers with a database connection (preload.rs:66). So Postgres gives it `StatementCancelHandler` for SIGINT. `pg_cancel_backend` raises "canceling statement due to user request" at the CHECK_FOR_INTERRUPTS in pgrx's `wait_latch` (bgworkers.rs:724). The launcher exits 1 and comes back 10 s later. Round 30 and round 31 asked for SIGINT to be ignored. That was not done.
- **Each restart, by cancel or terminate:**
  - forgets `seen`, `due`, `verify_at` and `periodic_at` (preload.rs:190-200). Every database gets six checks over 30 s again, and each verification moves half to one interval out;
  - leaves the checks the old launcher started running. The new one does not count them (`running` starts empty). For a while, more than `proven.max_check_workers` checks run, and one database can have two checks at once.
- **Terminate during a lock wait.** `lock_timeout` is now 0 (preload.rs:188), so `connectable` waits for its AccessShareLock on pg_database without limit (137).
  - A terminate meanwhile only sets pgrx's flag (preload.rs:180). The lock wait's CHECK_FOR_INTERRUPTS does not look at it. It takes effect when the lock comes.
  - In a fast shutdown the lock's holder, a backend, ends too, so the wait ends.
  - A prepared transaction that holds the lock (`LOCK pg_database ...; PREPARE TRANSACTION`) would hold the shutdown until someone resolves it. That is contrived.
- **The log.** Each shutdown and each terminate now logs 'background worker "proven preload launcher" (PID n) exited with exit code 1' at LOG. A log monitor that alerts on "exited with exit code" fires at each planned restart.

**Test (5 minutes).**
1. Run `SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE backend_type = 'proven preload launcher'`. Wait 15 s and compare the pid.
2. In one session, hold `LOCK TABLE pg_database IN ACCESS EXCLUSIVE MODE` in an open transaction. Create a table in another database, then terminate the launcher. See whether it is still there 5 s later.

**Expected if pg_proven is right:** the pid stays after the cancel; the terminate ends the launcher at once.
**Predicted:** a new pid; the old launcher stays until the lock goes.

**Fix.**
- Add `SignalWakeFlags::SIGINT` to `attach_signal_handlers` (preload.rs:180), so a cancel only sets a flag.
- For the lock: keep a timeout of some seconds and catch the ERROR around `connectable` (pgrx's `PgTryBuilder`), skipping the filter for that turn. Or check the lock with `ConditionalLockRelationOid` first.
- At start, count the checks still running (backend_type 'proven preload check' in `pg_stat_activity`), or wait for them.
- Name the LOG line in the README.

### Smaller notes (LOW)

- **The build still ends with one sync of the whole file** (VERIFIED in code; effect PREDICTED). `make_segment`'s flush is one `msync` of the whole map (am.rs:1859), as `name_cache`'s was before. `write_mapped`'s own comment (store.rs:2553-2560) says such a sync "puts hundreds of MB in the disk's queue at once, and every commit's WAL flush waits behind them", and the fold sweeps its file in 8 MB pieces instead. The flush's size is as before; it now comes before `write_new` rather than after, so less of the file has drained by then. Fix: run `write_out`'s sweep over the map, then the `msync`.
- **The serializable fix has no test** (round 30, A3). No test starts a standby with `default_transaction_isolation = 'serializable'`.
- **One map of a cache-directory file is not noted** (VERIFIED; older code). `write_run` reads back the run it just wrote through a plain `Mmap::map` (store.rs:1187), the only unguarded map in src. A read error there (the page evicted, then a bad sector) kills the backend and restarts the server, where the README says pg_proven notes each map. Fix: wrap it in `sigbus::Guarded` and check `failed()` before the trailer is written.

## Carried over

- **Round 30, A1:** fixed for SIGBUS (round 31). `ambuild`'s last check still relies on the rollback, and `adopt`'s on the metapage not moving (B1). Under CREATE INDEX CONCURRENTLY a failed build leaves an invalid index, as any failed CIC does.
- **Round 30, A2:** documented, not changed.
- **Round 30, A3:** the serializable case is fixed in code, with no test. A cancel still restarts the launcher (A4).
- **Round 30, A4:** documented. The README now names the other inputs, but gets the direction wrong for two (B2).
- **Round 30, A5 and A7:** fixed.
- **Round 30, A6:** templates are skipped; X74 likely cannot see it (A2). The kept times run out after 30 s (round 31, A6; documented).
- **Round 31, A1:** fixed for the cache file. The flush reaches `msync` and fails the build or the grow before anything commits (see "Checked"). Not fixed for the spool (A1 here).
- **Round 31, A2:** a terminate now restarts the launcher (exit 1), and the lock timeout is 0. A cancel still restarts it, and the new timeout makes a terminate wait for the lock (A4).
- **Round 31, A3:** partly fixed. The grow's copy check is now tested; the build's is not, and the EIO case replaces the flush (A3).
- **Round 31, A4:** not yet fixed in effect (A2).
- **Round 31, A5:** fixed. A skipped database's verification moves one interval on (preload.rs:259-263).
- **Round 31, A6:** documented.
- **Round 31, smaller notes:** the SIGBUS text now says "a write or read ... could not read it". The refused-rows branch now asks the spool map after its reads (am.rs:1998-2000).

## B. Overclaims

- **B1. README.md:603-625, the write-map paragraph, and sigbus.rs:25-27.**
  - "So each writer flushes and asks after its last read of the map, before anything it read goes to the index's pages or the metapage" (README 610-612; sigbus.rs says the same without the flush).
    - The evidence: `make_segment` flushes and asks. Then `ambuild` reads the map again to write the pages (am.rs:2013-2027) and asks after them (2028-2031), relying on the rollback. `adopt` writes its pages from the map (store.rs:4387-4399) and asks after them, before the metapage (4401-4405). Round 31's B1 named this; the sentence kept it.
    - *Corrected:* "Each writer flushes the file before it copies it to the index's pages, and asks again after the copy: a fault then rolls the build back, and a grow does not move its metapage."
  - "Each failed with an ERROR that names the SIGBUS or was not adopted" (620). The `cache_flush_eio` build fails with "Input/output error". *Corrected:* "names the SIGBUS or the I/O error".
  - The paragraph covers the files pg_proven writes through maps. A build also reads back a temporary file it never syncs (A1). *Add:* "The build's temporary file of vectors is not yet checked so."
- **B2. README.md:1998-2000, the price paragraph.** "The price also errs, toward other plans, for an approximate search ..., for a `vector` column with no declared dimensions (priced at 768), and where `seq_page_cost` is far from 1."
  - The term charges `0.027 x dims` us for each of a search's first 1,000 rows, and scales the whole by the tablespace's `seq_page_cost` (am.rs:3016, 3172-3174).
  - An undeclared column of more than 768 dimensions is priced low. Each of the first 1,000 rows is priced at 27 us, where the model gives 48 us at 1,536 dimensions and 89 us at 3,072. LangChain's PGVector makes such a column unless it is given `embedding_length`, and 1,536 is OpenAI's common size. Priced low means the error favours the proven scan.
  - A `seq_page_cost` below 1 (Postgres's documentation suggests lowering it when the database fits in memory) scales the term down, while other plans' CPU costs stay. That also favours the proven scan.
  - Only the approximate search errs toward other plans.
  - *Corrected:* "errs toward other plans for an approximate search, and toward the proven scan for an undeclared `vector` column of more than 768 dimensions and where `seq_page_cost` is below 1." (In code: take the dimension from the metapage, and price the work in `cpu_operator_cost`.)
- **B3. README.md:294-299, the launcher passage.**
  - "with the workers' settings (read committed, no timeouts)": the checks wait at most 1 s for a lock (preload.rs:323); the launcher waits without limit (188), and a terminate waits with it (A4).
  - "`pg_terminate_backend` on it ends it, and the postmaster starts it again 10 s later": true. *Add:* "`pg_cancel_backend` does the same. Each restart checks every database again within 30 s, moves each verification, and does not count the checks still running."
- **B4. The once.py docstrings.**
  - X73 (once.py:11415): "a read fault while the build's bytes go to the pages (`cache_map_late_copy`)". In the build the fault comes before the copy (A3). The docstring's last sentence is right for (e) only.
  - X74 (once.py:11553): "A template database (datistemplate) is not checked either." The assertion likely cannot see such a check (A2).
- **B5. The draft P141.** The task said the draft does not yet describe round 31. The copy I read has a "Red team round 31" block; these notes are on that copy.
  - The title says "red team round 30"; the body also covers round 31. The opening says the bar is met again only by a round after the fix; this round finds a HIGH item (A1).
  - "a build returns "could not write cache file ...: a write through the file's map failed (SIGBUS ...)"". The text is "a write or read through the file's map failed (SIGBUS: ...)" (sigbus.rs, `GuardedMut::failed`).
  - "until then it can hold up to its segment's size", and under round 30's A2, "up to its segment's size (about 700 bytes a row)". The README now says "up to its cache file's size". The file takes about 0.8 x d bytes a row (am.rs `build_need`), 2.4 KB at 3,072 dimensions, with the filter columns on top.
  - Round 30's A1 test: "`cache_map_late_copy` (a read fault while the bytes go to the pages)". In the build it is set before the copy (A3).
  - "A3 (MEDIUM, fixed)": the serializable case has no test, and a cancel still restarts the launcher (A4).
  - Round 31, "LOW, fixed: ... (A2)": only the terminate half and the lock timeout are done. The cancel belongs under "documented", or needs the fix.
  - "X74's template case removes the template's cache first, so a check of it would log: on the round 29 library it then reports the template checked". Whether it reports one depends on where the follow-up checks fall against the 1 s sleep (A2). One run does not show it.
  - Round 31's A1: "Now `make_segment` flushes the map and fails on any error before its last check, so nothing it read back reaches the pages." That is true of the cache file. The build also reads back its spool, which nothing syncs (A1).
  - "A real failing device was not tested (no device-mapper tools here)". `losetup` and `mkfs.ext4` are installed, and a loop device over a sparse file on a small tmpfs gives real writeback errors. *Corrected:* "not tested: it cannot run while the gate runs", or run it.
  - The results for round 31's changes (`cache_flush_eio` in X73, the round 29 run of X74) are stated while the gate's line still reads "GATE". Check each against the gate's output before the entry goes in.
  - "this library logged none, and logged its "not checked" lines for both". X74 keeps the first two such lines (once.py:11595) and asserts nothing on them; both may belong to one database (carried from round 31's B4).

## Checked and found no new item

- **The flush reaches `msync`.** `GuardedMut` has no `flush` of its own and implements no trait with one. `map.flush()` resolves through `Deref` to memmap2's `MmapMut::flush`, which calls `msync(MS_SYNC)` over the whole map, page-aligned (memmap2 unix.rs:376-390). On Linux, `msync` with MS_SYNC calls `vfs_fsync_range` for each shared file mapping in the range, and that returns the file's writeback error. The handler's anonymous pages are skipped; the check after the flush (am.rs:1866) sees their mark.
- **Errors from before the map.** After `shorten_mapped` the map comes from a new open (store.rs:2709-2712). Linux samples a file's error state at open as unseen when nobody has seen the error yet, so `msync` on the new map still reports a writeback error of the first map's pages. Nothing in `make_segment` syncs the file earlier, so nothing marks the error seen (PREDICTED, from Linux's errseq rules). `create_mapped`'s file is new, so it has no earlier error.
- **The cost of the flush.** It moves the whole-file sync from `name_cache` into `make_segment`; the later flushes in `name_cache` and `name_cache_kept` find no dirty page. An INSERT that grows an index pays the same as before. See the smaller note on the burst.
- **Every reader of a write map after its last check.**
  - `make_segment`: nothing reads or writes the map between the flush and its return.
  - `ambuild`: `Segment::from_bytes`, `v5_bytes` and `write_new` read the map after `make_segment`'s check, and `ambuild` asks after them (am.rs:2028), before `finish_cache`. No page is dirty then, so no new writeback error can arise. A read error is a SIGBUS, which that check sees.
  - `grow_once`: `v5_bytes` and `encode` read the map; `adopt`'s `sound` (store.rs:4401) asks after the last read and before the metapage. Nothing reads it after.
  - The fold: `write_out`'s waits report errors into `failed`, which is checked before the checksum read (store.rs:2583-2590); the trailer is flushed and checked after.
  - The rebuild: it flushes and checks (rebuild.rs:1643-1645), then `seal_as` reads through a guarded read map.
  - `seal` reads the file and then calls `sync_all`, so a page lost before its read fails it (store.rs:2523-2537). `write_mask` syncs before it renames (store.rs:2297-2300).
- **What a `false` from `sound` leaves.** `adopt` returns before `put_meta`, and each page batch has released its buffers. The blocks past the delta hold the failed segment, WAL-logged. The next append or grow takes them through `Locked::extend`, which reads an existing block with RBM_ZERO_AND_LOCK (store.rs:1322-1323, 1516). `grow_once` removes the named file (am.rs:3961-3968) and returns `Failed`; `grow` logs it, and this backend tries again at twice the rows. The cost is one segment's pages of index file and WAL (the whole segment in format 4).
- **`proc_exit(1)` in the launcher.**
  - It is reached only after the loop, outside a transaction, where a returning worker would reach `proc_exit(0)`.
  - Postgres treats exit code 1 from a background worker as "start again after its restart time". Only codes other than 0 and 1 count as a crash and start crash recovery.
  - During a shutdown, `bgworker_should_start_now` refuses every state past PM_RUN and PM_HOT_STANDBY, so it is not started again.
  - Promotion signals no background worker.
  - On postmaster death pgrx's `wait_latch` returns false, and exit code 1 is right there too.
  - pgrx's `DynamicBackgroundWorker` has no `Drop` that would stop the checks.
- **`worker_settings(c"0")` with no database.** `InitPostgres` returns before database and role settings for such a worker. None of the eight settings has a check hook that reads a catalog or needs a transaction. Outside a transaction the GUC nest level is 0, so the values stay. PGC_S_OVERRIDE outranks postgresql.conf at each SIGHUP's `ProcessConfigFile`. `transaction_timeout` exists on 17 and 18, the only versions built (Cargo.toml).
- **The launcher loop's order.** It tests the cap first, then the `connectable` filter, then starts the check. A skipped database takes no slot. Its past times go, its future times stay, and a past verification moves one interval on (preload.rs:250-265), so it does not come back at the next turn. `connectable` runs at most once a turn, and only in a turn with a due database that has no check running. Ordering by the oldest past-due time (242) starves nothing, since skips take no slot.
- **X73 (e) and `adopt`'s check.** The fault sits inside the closure. Drop the call to `sound`, or ignore its result, and the grow adopts, so (e) fails.
- **The handler** (sigbus.rs:80-100). The start is read again after the length. Write maps get writable pages. `claim` sets the length, the mark and the writability before the start.
- **The new ERRORs** remove their files: `make_segment`'s early returns drop the map and the `TempFile`, and the grow removes a file it named.
