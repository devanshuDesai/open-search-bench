# Red team round 33 (2026-12-17)

A sub-agent read pg_proven's working tree in /home/user/pg-once-c2 against 965b022: the diff of `src`, `tests/once.py` and `README.md`, and the code around it. In am.rs it read `Spool`, the end of `ambuild` (the spool's map, `make_segment`'s result, the refused-rows branch, the new `sync_file_range` check and the copy), `make_segment`'s flush, `grow_once`, `fold_line` and the scan's handling of damaged unfolded rows (`added_damage` and its callers). In store.rs it read `RUN_ROWS`, `BLOCK_MAX`, `blocks`, `batch`, `lock_run`, `write_run`, `map_run`, `Batch::heads_sound`, `live`, `live_once`, `keep_within_budget`, `drop_maps_after_damage`, `checksum_ticked`, `write_mapped`, `create_mapped`, `name_cache` and `name_cache_kept`. It read the launcher and the check in preload.rs; `set_signal`, `worker_settings` and `fault` in lib.rs; `on_sigterm` in fold.rs; and X69, X73, X74 and `Node.standby_of` in once.py. It read rounds 30 to 32 (13-round30.md, 14-round31.md, 15-round32.md), the README's launcher, write-map and price passages, the draft P141 and JOURNAL P140's tables. Outside pg_proven it read pgrx 0.20.1's `bgworkers.rs` (`wait_latch`, `attach_signal_handlers`, `transaction` and the signal handlers) and the kernel at the pinned commit (proven 30cea3e, by `git show` in /home/user/proven): `Extra`, `ExtraChecks`, `Extra::from_bytes`, `check_section`, `check_row` and `scan` in scan.rs, and `crc` and `row_unit` in check.rs. There is no Postgres or Linux source here outside /root/vecbench, which was off limits. So their behaviour is cited by function name, as the agent knows it from Postgres 17 and 18 and Linux 6.x. It ran nothing: no build, no server, no test, no network. It used only read-only shell commands (`git diff`, `git show`, `grep`, `sed`, `ls`, `which`). Every "predicted" result comes from reading code. The control runs of X74 are the author's, not checked here.

Line numbers: src, README.md and once.py as they stand in the working tree; P141 as it stands in the scratchpad; pgrx at 0.20.1; the kernel at 30cea3e.

## A. Findings

**I found no HIGH item.** Round 32's A1 is fixed for the spool. The new `sync_file_range` check comes after the spool's last read and before the copy. It sees a writeback error from before, also after fd.c closed and reopened the descriptor (see "Checked"). I found no path to wrong rows, a crash, data loss or a security hole in the new code.

**One MEDIUM item (A1), in the run-file half of that fix.** Each backend now reads each file of unfolded rows whole when it maps it. The files are up to several hundred times larger than the code comment says. A search that is interrupted keeps none of what it mapped. So under a short `statement_timeout`, a new connection may never finish a search of an index with many unfolded rows. The read buys nothing: the kernel already checks every row it reads against a CRC-32C, and a page of zeros fails that check.

A2 to A4 are LOW.

### A1. "We run 100 partitions of 1,536-dimension embeddings, with statement_timeout = 200ms for the app. Since your last update, searches from new connections time out, and retries in the same connection never succeed. Old connections are fine. After one damaged file was reported, every connection failed." (searches fail for new backends; VERIFIED in code, timings PREDICTED; new, in this round's change)

**Severity:** MEDIUM: an outage of searches under plausible use. The rows stay right: a search that times out returns an error, not rows.
**Status:** the code path is VERIFIED. The sizes come from the code's constants. The times are PREDICTED from the checksum's speed (store.rs:1783 gives about 5.8 GB/s for the heads' checks, which use the same checksum).
**Testable here:** yes, on a node of its own (about 30 minutes), not while the gate runs.

**What the code does.**
- `map_run` now reads every run file whole each time a backend maps it (store.rs:1253-1258, `let _ = held`). Before, only the first backend on the node read it. The writer noted the file sound (store.rs:1203), and other backends skipped the read.
- The comment says "a run file is a few hundred kB". The draft says "A run file holds 64 rows". In fact, run files are blocks of 64 times a power of two rows, up to `BLOCK_MAX`, which is 65,536 rows (store.rs:944-946, 1014-1032). A laid-out row takes about what a cache row takes, 512 to 608 bytes at 768 dimensions (am.rs:1659). So a full block is about 35 to 40 MB, and about 140 to 160 MB at 3,072 dimensions.
- How many files a backend maps, per index: one per 65,536 unfolded rows, plus one per binary digit of the rest (up to 10). The delta grows to `fold_line`, which is max(10,000, rows / 16) (am.rs:3763-3768).
  - One index of 10M rows: up to 625,000 unfolded rows, in about 13 files. That is 320 to 380 MB at 768 dimensions, and 1.3 to 1.5 GB at 3,072.
  - Each partition keeps up to 10,000 unfolded rows, in about 4 files. For 100 partitions at 1,536 dimensions, one search of the parent maps up to about 1.2 GB.
- At 5 to 10 GB/s, a new backend's first search reads for 40 to 300 ms before it searches.
- An interrupt throws that work away.
  - `live_once` takes the index's delta out of `LIVE` (store.rs:1813) and puts it back only at its end (1843).
  - `checksum_ticked` answers a cancel or a timeout at each file's start and every 32 MB (store.rs:2401).
  - The ERROR drops every batch mapped so far. The next search starts again from the first block. Noting the file no longer helps, since `held` is ignored.
  - So a backend whose reads take longer than `statement_timeout` never finishes a search of that index, until a fold empties the delta. With no more inserts, the delta stays.
  - `BLOCK_MAX`'s comment promises that "the work adds up across scans" (store.rs:1009-1013). It was written for this case, a layout that no scan could finish under a short timeout. For maps it no longer holds.
- Who meets it:
  - every new connection: pool growth, pgbouncer's `server_lifetime`, serverless clients that connect per request;
  - every backend after any damage report on the node. `drop_maps_after_damage` (store.rs:1746-1760) makes each backend drop all its maps, and each then reads every run file again;
  - a LATERAL join over partitions whose deltas pass `proven.delta_memory`. It maps again, at each rescan, the deltas it let go of (store.rs:1877-1879). Each such map is now a whole read.
- The read buys nothing for correctness:
  - The kernel checks each row unit it reads (the row's numbers and codes at a level, and at the last level its id) against a stored CRC-32C (kernel scan.rs:341-344, 864-867; check.rs:452-468). It checks the lists' offsets at each search (scan.rs:2762, 849-857). The CRC starts from all ones, so a unit of zeros never matches a stored check of zeros.
  - pg_proven checks the heads and the rows' order at each scan that reads them (`heads_sound`, store.rs:914-918).
  - A search that finds damage there reads the table instead and removes the file (am.rs:5654-5662).
  - Round 32 said the rows' checks were sums, where "zero matches zero". That was wrong for run files: `Extra`'s checks are CRCs. So round 32's second path was already closed.
  - The read also does not do what the comment wants. Every backend maps a new block within seconds of its write, and writeback comes about 30 s later. So these reads see the pages before any writeback error.

**Predicted failures.**
- 100 partitions at 1,536 dimensions, about 5,000 unfolded rows each, and `statement_timeout = 200ms` for the application's role. A new connection's first search of the parent reads about 600 MB and times out. Each retry in that connection times out the same way. Connections that mapped the blocks one at a time, as they formed, keep working.
- One damaged cache file found anywhere on the node: every backend's next search reads all its run files again. Under that timeout, every one fails.
- With no timeout, each new connection's first search is 40 to 300 ms slower than on 965b022.

**Test.**
1. On a node of its own: a table in 20 partitions of `halfvec(768)` (X73's `load` data). Build each partition's index on 20,000 rows, then insert 9,900 rows into each (under the fold line). Run one search of the parent from one connection: it lays out and writes the files.
2. From 5 new connections, time the first search of the parent. Read each backend's minor faults (`/proc/<pid>/stat`, field 10) before and after.
3. Set `statement_timeout` to half the median time of step 2. In a new connection, run the search 10 times.
4. Repeat on the 965b022 library.

**Expected if pg_proven is right:** a new connection's first search costs about what it did on 965b022, and under the timeout a retry succeeds.
**Predicted:** on this library, each first search faults in about 120 MB more (the files' size), and under the timeout all 10 attempts fail. On 965b022 the first attempt succeeds.

**Fix.**
- Restore the `held` skip in `map_run`. The kernel's CRCs and `heads_sound` cover every byte that a search uses after the map.
- Whatever `map_run` does, keep what `live_once` mapped when a search is interrupted: put the delta back in `LIVE` from a guard that runs on unwinding. Then the work adds up across scans.
- Correct the comment's size, and the draft's.
- To catch a writeback error on a run file early anyway, sync the file in `write_run` before the rename and the note, and fail the write on an error. That costs one writer one write of the file on its query path. It does not cost every backend a read.

### A2. "Your template test failed once on a clean build. We reran it and it passed." (a flaky test; VERIFIED in code, rate PREDICTED; new, in X74's change)

**Severity:** LOW.
**Testable here:** yes.

**What the code does.**
- X74 now opens its window (`at`, once.py:11577) before `ALTER DATABASE tmpl IS_TEMPLATE true` (11578) and before it removes tmpl's cache. That fixes round 32's A2: on a build that checks templates, a check after the removal logs "have no cache on this node: their rebuilds are started", and the test fails.
- But a check of tmpl can already be under way when the window opens:
  - CREATE INDEX in tmpl makes the index's file at its start. The launcher sees the file at its next turn, within a second. It then starts checks 0, 1, 3, 7, 15 and 30 s later (preload.rs:54, 221).
  - Suppose the turn of the 0 s or the 1 s check falls within a few tens of ms of the commit. Then `connectable` admits tmpl before IS_TEMPLATE commits, and the check connects after the window opens.
  - The check then finds the cache present and not yet noted ("read and noted"), or already removed ("rebuilds are started"). Either line contains "of database {tmpl} " (preload.rs:490-493). So `tmpl_checked` is true on a correct build.
- The window is about 20 to 50 ms of the second in which the launcher's turn can fall, so a few percent of runs. Under load, when the build takes more than a second, the 1 s check can land there too.

**Test.** Run X74 50 times on this library.
**Expected if the test is sound:** 50 passes. **Predicted:** one to three fail with "template checked True".
**Fix.** Mark tmpl a template right after `CREATE DATABASE tmpl`, before its extension, its table and its index. A template still accepts connections, so the build works. After that turn, no check of tmpl can start. Then open the window, remove the cache and add the file to its directory, as now.

### A3. "Your notes say a cancel no longer restarts the launcher, and a terminate ends it even in a lock wait. Nothing tests that. Also, each terminate and each shutdown now logs a FATAL, and our alerting pages on FATAL." (an untested fix and an undocumented log line; VERIFIED in code, Postgres behaviour from its source as known; round 32's A4)

**Severity:** LOW.
**Testable here:** yes (5 minutes).

**What the code does.**
- The launcher now installs Postgres's `die` for SIGTERM, and a handler that does nothing for SIGINT (preload.rs:190-192). I found nothing they break (see "Checked").
- No test sends a cancel or a terminate to the launcher. X74 tests only the serializable standby. Of once.py's `pg_cancel_backend` and `pg_terminate_backend` calls, none targets the launcher.
- With `die`, the next CHECK_FOR_INTERRUPTS raises, in a background worker, `FATAL: terminating background worker "proven preload launcher" due to administrator command` (`ProcessInterrupts`). Then the postmaster logs "exited with exit code 1". So each terminate and each shutdown now logs that FATAL.
- The README says "At each shutdown the log says it exited with exit code 1, as Postgres's other workers' do" (README.md:300-301). Postgres's logical replication launcher exits with code 1 and logs no FATAL: `ProcessInterrupts` has a branch of its own for it. A log monitor that alerts on FATAL now fires at each planned restart of the server. (The checks have logged the same FATAL at a shutdown since round 29.)

**Test.**
1. `SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE backend_type = 'proven preload launcher'`. Wait 15 s and compare the pid.
2. In one session, run `BEGIN; LOCK TABLE pg_database IN ACCESS EXCLUSIVE MODE;`. Create a table in another database, so that a check falls due and the launcher waits in `connectable`. Terminate the launcher. Check that it is gone within 2 s, and back about 10 s later. Then roll back.
3. Count the FATAL lines in the log.

**Expected and predicted:** the pid stays the same after the cancel. The terminate ends the launcher at once, and it comes back. The log holds one FATAL per terminate.
**Fix.** Add these steps to X74. Name the FATAL line in the README and the draft.

### A4. "Your notes say this machine cannot make a device fail its writes. It has a loop device and ext4. Your writeback checks are tested only by fault points that replace the system calls." (tests that cannot see two fixes; VERIFIED; round 32's A3, carried)

**Severity:** LOW.
**Testable here:** yes, as root, once the gate is done. The test needs `losetup`, a mount, and an evicted page cache.

**What the code does.**
- `spool_eio` replaces the system call: `if fault { -1 } else { sync_file_range(...) }` (am.rs:2011). With the `else` branch made `0`, X73 (d) still passes. `cache_flush_eio` does the same to the flush (am.rs:1860). The test shows the error path. It does not show that a real call runs, or that it reports a real error.
- The draft says there is "nothing that makes a device fail its writes (no `dmsetup`)", and lists "a device that fails its writes" as out of reach (P141 lines 112-113, 165). On this machine `/dev/loop-control` and the `loop` module exist, `losetup` and `mkfs.ext4` are installed, and the kernel has ext4 and btrfs (`/proc/filesystems`; `mkfs.btrfs` is missing).
- A loop device whose backing file is a sparse file on a size-capped tmpfs fails its writes once the tmpfs is full. Writes go to the page cache first, so the error comes at writeback. That is the case of round 31's and round 32's A1.

**Test (as root, not while the gate runs).**
1. Mount a 200 MB tmpfs. Make a sparse 2 GB file on it, attach it with `losetup`, and run `mkfs.ext4 -O ^has_journal` on it. Mount it with `errors=continue`: with no journal, metadata errors do not turn the volume read-only and fail `write` first. Give it to the server's user, and make it a tablespace.
2. With `temp_tablespaces` set to it, build an index whose spool passes 200 MB (for example 150,000 rows of `halfvec(768)`). Evict the page cache during the build: run the backend in a memory cgroup smaller than the spool, or drop the caches (which is global, so never while another test runs).
3. Repeat with `proven.cache_dir` on that device, for the flush's path.
4. If a build succeeds, compare 50 exact searches with a sequential scan.

**Expected if pg_proven is right:** CREATE INDEX fails with "a write of the build's temporary file failed", naming ENOSPC or EIO, and leaves no index. A control build without the check commits and misses rows.
**Fix.** Run it once the gate is done. Correct the draft.

### Smaller notes (LOW)

- **The spool check uses a descriptor that fd.c may have closed** (PREDICTED, from Postgres as known). `FileGetRawDesc` returns the vfd's descriptor without reopening it. A vfd that fd.c closed to stay under `max_safe_fds` gives -1. Then `sync_file_range` fails with EBADF, and a sound build fails. In `ambuild` the spool is the last file touched before the check (`map()`'s `FileWriteV` reopens it: am.rs:1023, 1037), and nothing in between opens hundreds of other files. So I found no way to reach this. Fix: call `FileSize` (which reopens a closed vfd) just before `FileGetRawDesc`.
- **The new wait cannot be cancelled.** WAIT_BEFORE waits for the spool's pages that are under writeback, and that sleep is uninterruptible. On a hung temporary volume (iSCSI with `queue_if_no_path`, an NFS hard mount), CREATE INDEX now hangs at its end while it holds its lock on the table. Neither a cancel nor `statement_timeout` ends it. Before, a build whose spool fit in memory finished. Postgres's own reads of temporary files on such a volume hang the same way. Name it in the README.
- **A comment claims more than the code** (am.rs:2002-2006): "before any page of the index is written from what was read". In the refused-rows branch, `store::append` writes the rows' pages first (am.rs:1973-1999). The ERROR rolls them back.
- **Carried:** the build still ends with one `msync` of the whole cache file (am.rs:1860; round 32's smaller notes). X74's `copied` still cannot fail (round 31, A4).

## Carried over

- **Round 32, A1:** fixed for the spool (see "Checked"). The run-file half was not needed, and it adds a cost and a failure mode (A1 here).
- **Round 32, A2:** fixed. The new window has a small race the other way (A2 here).
- **Round 32, A3:** partly fixed. (d) now asserts that no file is left, and it covers `spool_eio`. The build's copy fault still comes just before the copy. `cache_flush_eio` and `spool_eio` replace the system calls. There is no format 4 case. The draft documents these. A real device is available here (A4).
- **Round 32, A4:** fixed in code (`die`, and SIGINT ignored), but not tested (A3 here). The README now says what a restart does, but not the FATAL line.
- **Round 32, smaller notes:** `write_run`'s read-back map is guarded (store.rs:1188-1192). The serializable standby has a test (X74; per the author, the first round 30 library started its launcher 3 times and was refused 3 times). The single whole-file sync remains.
- **Rounds 30 and 31:** as round 32 left them. Round 30's A2 and A4, and round 31's A6, are documented, not changed.

## B. Overclaims

- **B1. store.rs:1253-1255, the comment on run files.** "a run file is a few hundred kB, never synced, and a write error ... so that page reads back as zeros once evicted".
  - A run file holds 64 to 65,536 rows: up to about 40 MB at 768 dimensions (A1).
  - The zeros are caught anyway, at each read, by the kernel's CRC-32C of each row unit and of the offsets (A1).
  - *Corrected:* restore `held`, and write: "a run file's rows are checked by the kernel at each read (CRC-32C), and its heads and order by `heads_sound`".
- **B2. README.md:613-616, the write-map paragraph.** "So each writer flushes and asks after its last read of the map".
  - The build flushes in `make_segment` (am.rs:1860). Then `ambuild` reads the map to copy it (2021-2043) and asks after the copy (2045-2047), with no second flush. Nothing is written after the flush, so this is safe. But the sentence describes a different order.
  - *Corrected:* "So each writer flushes the file before it copies it to the index's pages, and asks for a SIGBUS again after its last read of the map".
- **B3. README.md:290-302, the launcher passage.**
  - "At each shutdown the log says it exited with exit code 1, as Postgres's other workers' do." Each shutdown and each terminate also logs "FATAL: terminating background worker "proven preload launcher" due to administrator command". Postgres's logical replication launcher logs no FATAL (A3). *Add:* that line.
  - "`pg_cancel_backend` does nothing to it", and the terminate in a lock wait: both true in code, neither tested (A3).
  - "the round 29 library logged 12 FATALs for those two in 35 s": the run reported for this round logged 13. The count depends on timing: say "a dozen", or name the run. "Those two" follows a list of five kinds of database: name them. The parenthesis that opens at "(template0 and template1" closes only after "this one none)", four sentences later.
- **B4. README.md:2005-2006, the price paragraph.** "for a `vector` column with no declared dimensions, priced at 768 (toward the proven scan for wider vectors, such as 1,536)". True, but half the story. Narrower vectors (384 dimensions, as all-MiniLM-L6-v2 gives) are priced high, so the error leans toward other plans there. *Add:* "and toward other plans for narrower ones".
- **B5. am.rs:2002-2006:** "before any page of the index is written from what was read". This is not so in the refused-rows branch (smaller notes).
- **B6. The draft P141.**
  - In round 32's block: "A run file holds 64 rows, so each backend now checksums it whole when it maps it" (lines 139-141). A run file holds 64 to 65,536 rows. The read costs every new backend a read of all of them, and keeps no progress under a timeout (A1).
  - "LOW, fixed: the launcher's SIGTERM is now Postgres's `die` ... and SIGINT is ignored (A4)" (142-143): fixed in code, not tested (A3).
  - "at each shutdown the log says it exited with exit code 1, as Postgres's other workers' do" (149-150): it also logs a FATAL line (A3).
  - "nothing that makes a device fail its writes (no `dmsetup`)" (112-113), and "a device that fails its writes" under "Out of reach here" (165). A loop device on a capped tmpfs fails its writes at writeback, and both exist here (A4).
  - "12 FATALs" (lines 40 and 120) against "13 FATALs" (146).
  - Still open from round 32's B5:
    - "until then it can hold up to its segment's size" (21). The README and line 79 say "its cache file's size".
    - "`cache_map_late_copy` (a read fault while the bytes go to the pages)" (72-73). In the build it is set just before the copy, as X73's docstring now says.
    - "logged its "not checked" lines for both" (41). X74 keeps the first two such lines and asserts nothing on them.
  - "X74 opens its log window before the template's cache goes, so that a check of the template after would be seen" (143-144): true. *Add:* the race (A2).
  - The opening says the bar is met only by a round that comes after the fix of round 30's HIGH item. Rounds 31 and 32 each found a HIGH item. This round finds none. Once the gate passes, the entry can say so.
  - "The gate (library b3ed3d02). GATE" is still a placeholder. Check each result against the gate's output before the entry goes in.

## Checked and found no new item

- **The spool check sees an error from before.** On Linux 4.13 and later, `sync_file_range` with SYNC_FILE_RANGE_WAIT_BEFORE runs `file_fdatawait_range`. It waits for the pages under writeback. Then `file_check_and_advance_wb_err` compares the file's error cursor (errseq) with the mapping's. A writeback error sets the mapping's errseq (`mapping_set_error`), whether or not the page has been evicted since. A descriptor opened before the error sees it.
- **fd.c closing and reopening the descriptor.** Say fd.c closed the spool's descriptor and opened it again (`LruDelete`, `LruInsert`). The new open samples the errseq with `errseq_sample`, which returns 0 when nobody has seen the error yet, so the error still comes back. Only a check through another descriptor of the same file marks the error seen, and nothing else opens the spool. A `close` on NFS or FUSE does check for errors. That matters only after such a close and reopen, which I found no way to reach (smaller notes).
- **temp_tablespaces.** The check runs on the descriptor, wherever the file is.
- **A spool larger than memory.** The kernel evicts a page only once it is clean. A page written back without error holds the right bytes on disk. A page whose writeback failed recorded the error. A page still dirty was read from memory. So WAIT_BEFORE alone is enough; WRITE is not needed.
- **The cost.** The wait visits only the pages tagged as under writeback, and waits for at most the writes in flight. `FileClose` removes the spool afterwards, and its dirty pages are dropped, not written. So the check adds no writes, and I expect it to take well under a second, even for a 15 GB spool.
- **Its place.** It comes after `make_segment`, whose build, measurement and refused-rows reads all read the spool through the map, and after the refused-rows branch. It comes before `drop(map)` and the copy. Nothing reads the spool after it. An ERROR there unwinds through `made`, whose `TempFile` removes the cache file. Postgres removes the spool at abort.
- **No false failure in normal use.** The call fails only on a recorded writeback error (EIO, ENOSPC, EDQUOT), on a closed descriptor (smaller notes), or on a file that is not regular. (On a real error, `crate::fault("spool_eio")` runs again before `last_os_error()`. It allocates, so in principle it could change errno, and the message could then name the wrong error. The ERROR is raised either way.)
- **`write_run`'s guarded read-back.** `failed()` is asked before the trailer is written. A read fault there fails the write, and the backend keeps its rows itself (store.rs:1188-1192, 1205-1215).
- **The launcher's handlers.**
  - SIGTERM: `die` sets ProcDiePending and the latch. The next CHECK_FOR_INTERRUPTS, in pgrx's `wait_latch` (bgworkers.rs:715-725) or in a lock wait (`ProcSleep`), raises the FATAL. The worker exits with code 1: it is started again after 10 s, but not during a shutdown.
  - A SIGTERM that comes before `set_signal` goes to pgrx's handler. Its flag makes `wait_latch` return false: the same exit.
  - A FATAL inside `connectable`'s transaction: `proc_exit` runs `ShutdownPostgres`, which aborts the transaction and releases the lock. A FATAL calls `proc_exit` directly, so no Rust frame is unwound.
  - SIGHUP: pgrx's handler still sets its flag and the latch, and the loop runs `ProcessConfigFile`. The values `worker_settings` set at PGC_S_OVERRIDE stay.
  - Postmaster death: `wait_latch` returns false (bgworkers.rs:178-179), and a lock wait exits on its own (WL_EXIT_ON_PM_DEATH).
  - SIGINT: as far as I know, the postmaster sends none to background workers, so `pg_cancel_backend` is the only sender. Recovery conflicts come by SIGUSR1, which is unchanged. The launcher holds its lock for milliseconds, far inside `max_standby_streaming_delay`.
- **The serializable standby.** `worker_settings(c"0")` runs after the connection and before the first `connectable`. It sets `default_transaction_isolation` at PGC_S_OVERRIDE, which postgresql.conf cannot override at a reload. X74's standby case can fail: the launcher calls `connectable` at its first turn, since every database is new to it.
- **X74's template case can now fail on a build that checks templates.** After the removal, the next check admitted finds no cache, and logs "rebuilds are started" inside the window. (A2's race goes the other way.)
- **X73 (d).** `spool_eio` fires after `make_segment` made its file. So `temps()` would see a cache file that the unwinding failed to remove.
- **`cut_for_tests` in `write_mapped`** reads a setting, which only the backend's own thread may do. Every caller of `write_mapped` runs on that thread: `write_fold`, through the fold, `fold_forward` and the rebuild's `write_cache`.
- **Run files after a writeback error.** See A1. The kernel's CRC-32C per row unit and of the offsets, and `heads_sound`, catch zeroed pages at each read. The search then reads the table.
- **The README's price passage.** "Both now take the faster plan when the query holds its values": X69 covers the 0.1% case. P140's table covers the B-tree 1% case at LIMIT 10 (bitmap scan chosen, 14.7 and 16.8 ms).
