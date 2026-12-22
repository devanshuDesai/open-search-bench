# Red team round 31 (2026-12-17)

A sub-agent read pg_proven's working tree in /home/user/pg-once-c2 against 965b022: the diff of `src`, `tests/once.py` and `README.md`, and the code around it. In pg_proven it read all of sigbus.rs; in store.rs `seal`, `written`, `write_mapped`, `quiet`, `write_out`, `create_mapped`, `shorten_mapped`, `finish_cache`, `name_cache`, `name_cache_kept`, `write_fold`, the end of `fold`, `adopt`, `Locked::extend` and `TempFile`'s drop; in am.rs `kernel_refuses`, `wait_for`, `Made`, `make_segment`, `ambuild`, `grow`, `grow_once` and the price term; the rebuild's write path in rebuild.rs, through its publish; all of preload.rs; lib.rs's `worker_settings` and `fault`; once.py's X73, X74 and `Node.sql`. It read the README's write-map, launcher and price passages, the draft journal entry P141, and round 30 (13-round30.md). It read pgrx 0.20.1's `bgworkers.rs`, the kernel's `write_with` at the pinned commit (proven 30cea3e, by `git show` in /home/user/proven), and `build_rows`' signature in the cargo checkouts. There is no Postgres source here outside /root/vecbench, which was off limits, so Postgres behaviour is cited by function name from Postgres 17 and 18 as the agent knows them. It ran nothing: no build, no server, no test, no network. It used only read-only shell commands (`git diff`, `grep`, `which`). Every "predicted" result comes from reading code.

Line numbers: src, README.md and once.py as they stand in the working tree; pgrx at 0.20.1; the kernel at 30cea3e.

## A. Findings

**One HIGH item (A1), with a predicted trigger.** Round 30's fixes hold for SIGBUS: I found no path where bytes read after a SIGBUS reach the pages, the metapage, a build's recorded stats or a named file. But the same read-back has a second way to go wrong that the new guard does not see. A write error that the kernel reports at writeback, not as a SIGBUS, silently reverts a page. A build then commits the reverted bytes with a WARNING, and a grow adopts them. The read-back is older than this change. The README's new sentence and the new `sound` check in `adopt` claim more than they cover.

There is no MEDIUM item. A2 to A6 are LOW.

### A1. "Our cache volume is a thin-provisioned LUN. It ran out of room during a CREATE INDEX. The build printed a WARNING about the cache file and committed. Since then exact searches return the same row many times and miss rows a sequential scan finds. Your README says each writer asks before anything it read goes to the index's pages." (wrong rows; code path VERIFIED, trigger PREDICTED; new finding)

**Severity:** HIGH. The trigger is rarer than round 30's A1: it needs a write error from the storage, not just a full volume. Round 30 counted a bad sector during the copy as a HIGH trigger, and this is the same class.
**Status:** the code path is VERIFIED. The kernel's handling of failed writeback, and the trigger, are PREDICTED.
**Testable here:** yes, with a fault point (about 20 minutes). A real device test is also possible here: `losetup` and `mkfs.ext4` are installed and the agent runs as root. Neither may run while the gate runs.

**What the code does.**
- The kernel writes the build's file through the map. It cannot flush it: `build_rows` takes the map as `B: AsMut<[u8]>` (proven build.rs).
- `make_segment` then reads back through the map:
  - the id slots (am.rs:1787-1792);
  - the rows' read checks, made again over what the map holds (1794);
  - the recall measurement, which reads the segment;
  - the NULL bits (`|=`) and the column sums.
- Its only checks are `failed()` (1761, 1858). They see the SIGBUS mark and nothing else.
- `ambuild` copies the map to the pages: format 5 through `v5_bytes` (2006: the model, the ids, the filter columns), format 4 whole (2011).
- The first `msync` of the map comes after that, in `finish_cache` and `name_cache` (store.rs:4441). Its error becomes a WARNING (am.rs:2020), and CREATE INDEX commits.
- `grow_once` takes `v5_bytes` (3917) or the map itself. Then `name_cache_kept`'s `msync` fails (store.rs:4421): a WARNING, and `named` is false (am.rs:3941). `adopt`'s `sound` asks only for the SIGBUS mark (3942), so the grow adopts the bytes.
- The other writers do stop:
  - The fold fails on a `sync_file_range` error or an `fsync` error before it publishes (store.rs:2584-2588, 2595).
  - The rebuild raises an ERROR on an `msync` error before it seals (rebuild.rs:1644).
- Only the build and the grow go on.

**Why a write error gives no SIGBUS.**
- The fault-time step succeeded. `posix_fallocate` reserved the blocks on ext4 and XFS, and btrfs reserved room for the dirty page.
- The error comes at writeback. Examples: a thin pool full, a loop device whose backing store is full, a media error, an iSCSI path lost under fail-fast multipath.
- Linux then marks the page clean and records the error on the file. The error goes once to the next `fsync` or `msync` of each open file.
- The page keeps its new bytes only until the kernel evicts it. After that, a read returns what the disk holds: here, the zeros of the reserved file.
- This is the behaviour behind Postgres's 2018 change to PANIC when `fsync` fails. A build whose file is larger than the page cache evicts such pages; round 30 used the same reasoning.

**Predicted failures.**
- An id page is written back with an error during the build and evicted. Then the id loop reads zeros there. Up to 511 rows get `ids[0]`, and the reseal makes their checks match. The result is round 30's A1 again, for a different cause.
- The model sections come first in the file (kernel `write_with` writes `mean`, `basis`, `step` and the centroids first), so they are written back first. In format 5 they go to the pages.
- The build logs "WARNING: proven: could not write cache file ...: Input/output error" and commits. Each cache made again from the pages has the same wrong bytes. This lasts until a REINDEX. `proven_verify` would show it.
- When the cache files share a volume with the data, Postgres's own writes may fail and PANIC first. But with `proven.cache_dir` on another volume, or a media error only in the cache file's blocks, nothing else stops the commit.

**Test.**
1. Add a fault point, `proven.inject_fault = 'cache_page_lost'`. After am.rs:1761, on the backend's thread:
   - write out the page that holds the middle row's id slot (`msync` of that page);
   - punch it out of the file (`fallocate(PUNCH_HOLE | KEEP_SIZE)` through a new descriptor of `tmp`). The page then reads as zeros, with no signal;
   - have the next flush of this map return EIO once, as Linux reports a writeback error.
2. Run CREATE INDEX on X73's 20,000 rows with the fault set. Then, without it, compare 50 exact searches with a sequential scan, and run `proven_verify`.
3. Repeat for a grow (X73 (e)).
4. With a real device (root; not while the gate runs):
   - make a sparse 2 GB file on a 200 MB tmpfs, attach it with `losetup`, run `mkfs.ext4` and mount it as `proven.cache_dir`;
   - build an index whose cache is larger than 200 MB. Writes past the tmpfs's room fail with EIO at writeback, as on a full thin pool;
   - run the backend in a memory cgroup smaller than the file, so that failed pages are evicted.

**Expected if pg_proven is right:** CREATE INDEX fails with an ERROR, and the grow is not adopted.
**Predicted:** CREATE INDEX commits with the WARNING; exact searches differ from the sequential scan in that page's rows; the grow adopts.

**Fix.**
- At the end of `make_segment`, before its last `failed()`, flush the map (`msync(MS_SYNC)`), and return `NotMade::Failed` on any error. `msync` reports any writeback error since the file was opened, evicted page or not. Nothing writes the map after that, so the pages get what the disk holds. The file is then written before the pages rather than after, so the work moves but does not grow.
- Optionally also flush right after the kernel returns, before the first read-back, so that the build fails early.
- In `grow_once`, do not adopt when `name_cache_kept` failed at its flush. In `ambuild`, make a flush failure an ERROR, not a WARNING.
- Say in the README that the guard covers SIGBUS, and that a write error reported at the file's sync fails a build or a grow at its end.

### A2. "We ran our usual 'terminate every other session' as a superuser before a restore. Your preload launcher never came back, and nothing said so. A cancel, or a VACUUM FULL of pg_database that waited a second, restarts it and resets its schedule." (preload stopped or restarted; VERIFIED in code, Postgres behaviour from its source as known; new, in the uncommitted change)

**Severity:** LOW. Only a superuser can cancel or terminate the launcher: its process has no role, and `pg_signal_backend` treats that as a superuser's. Queries still make missing caches themselves.
**Testable here:** yes.

**What the code does.**
- The launcher now connects to no database (preload.rs:66, 185). So it now appears in `pg_stat_activity`: backend_type `proven preload launcher`, datname NULL, user the bootstrap superuser. Before, it never ran `InitPostgres` and was not listed.
- **Terminate.** SIGTERM goes to pgrx's handler, which only sets a flag (preload.rs:180). `wait_latch` returns false and the loop breaks (276-278). The function returns and the worker exits with code 0. The postmaster unregisters a worker that exits 0 ("zero exit status means terminate"), so it does not come back until the server restarts. Postgres's own launchers exit 1 on SIGTERM and are started again.
- **Cancel.** A worker with a database connection gets Postgres's `StatementCancelHandler` for SIGINT. `pg_cancel_backend` raises an ERROR at the CHECK_FOR_INTERRUPTS in pgrx's `wait_latch` (bgworkers.rs:724). The worker exits 1 and starts again 10 s later. Round 30's A3 asked for SIGINT to be ignored; that was not done.
- **Lock timeout.** `worker_settings(c"1000")` (preload.rs:187) gives the launcher a 1 s `lock_timeout`, which it did not have in round 30's version. `connectable` takes AccessShareLock on pg_database (137).
  - Picture a VACUUM FULL of pg_database queued behind a transaction that read pg_database. pg_dump holds such a lock for its whole run, and `vacuumdb --full --all` reaches pg_database once per database.
  - The launcher then waits behind the VACUUM FULL. After 1 s the wait raises an ERROR inside pgrx's `transaction`, which catches nothing (bgworkers.rs:276-293). The launcher exits 1, restarts in 10 s, and fails again at each turn while the queue lasts.
  - Round 30's A3 asked for that ERROR to be caught; that was not done.
- Each restart forgets `seen`, `due`, `verify_at` and `periodic_at`. Every database gets six checks in 30 s, and its verification moves.

**Test (5 minutes).**
1. On a primary, run `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE backend_type = 'proven preload launcher'`. Wait 30 s and look for the launcher.
2. After a restart, run `pg_cancel_backend` on it and see whether its pid changes.
3. As a superuser, hold `LOCK TABLE pg_database IN ACCESS EXCLUSIVE MODE` for 3 s in a transaction just after creating a proven index in another database. Read the log.

**Expected if pg_proven is right:** the launcher comes back after the terminate, keeps its pid after the cancel, and waits out the lock.
**Predicted:** no launcher until a restart; a new pid 10 s after the cancel; "canceling statement due to lock timeout" and a restart.

**Fix.**
- Exit 1 on SIGTERM (Postgres does not restart workers during a shutdown).
- Ignore SIGINT after connecting.
- Pass `c"0"` as the launcher's lock timeout, or catch an ERROR in `connectable` and skip the filter for that turn.

### A3. "Your test says a read fault while the build's bytes go to the pages fails the build. The fault is set before the copy, and the check in adopt is never reached." (a test that cannot see three of its fixes; VERIFIED; new)

**Severity:** LOW. The code is right as written; the test would not notice if it stopped being right.
**Testable here:** yes.

**What the code does.**
- `cache_map_late_copy` marks the map before anything is copied:
  - in `ambuild`, before `v5_bytes` and `write_new` (am.rs:1997, against 2006-2011);
  - in `grow_once`, before its own check (3932, against 3938).
- So in a grow, `adopt`'s `sound` (store.rs:4403) never runs with a mark:
  - With `sound` replaced by `|| true`, X73 (e) still passes, because `grow_once`'s check returns first.
  - With that check removed instead, `name_cache_kept` fails its own check (a WARNING), and `sound` then stops the adopt. X73 (e) passes again.
  - So X73 shows that one of the two checks works, not each.
- `cache_map_late` is caught at the end of `make_segment` (1858). Without that check, `ambuild`'s check after `write_new` (2017) and `grow_once`'s (3938) catch it with the same text. X73 (d) cannot tell them apart.
- Every X73 index is format 5. Format 4, where `ambuild` and `adopt` copy the whole map to the pages (am.rs:2011; store.rs:4389-4395), is never built. In format 5 the middle page that `cache_map_late_copy` zeroes lies in the codes, which never go to the pages.
- The fold's stop every 8,192 rows and the rebuild's stop at each chunk cannot be told from their checks at the end. With the ticks removed, X73 (b) and (c) still fail with the SIGBUS text: `write_mapped`'s check (store.rs:2589) and the rebuild's check before its flush (rebuild.rs:1643) catch it.

**Test.** Make one change at a time and run X73 each time:
- `sound` as `|| true`;
- no check at the end of `make_segment`;
- `ambuild`'s check moved to just before `write_new`;
- no `stop_if_failed` in the fold's tick.

**Expected if the test is sound:** each run fails. **Predicted:** each one passes.

**Fix.**
- Add a fault point inside the copy: in `adopt`'s page loop, and in `write_new`'s chunk loop, fault a page the copy has not read yet.
- Add a format 4 case (`WITH (codes_in_pages = true)`).
- For the fold, read the backend's `RssAnon` at the ERROR, to show that it stopped early.

### A4. "Your test says a template database is not checked. It would pass if one were." (a test that likely cannot fail; VERIFIED in code, outcome PREDICTED; new)

**Severity:** LOW.
**What the code does.**
- X74 sets `tmpl_checked` only for a line that contains "of database {tmpl} ", with a space after the oid (once.py:11584). Only the check's own LOG lines have that (preload.rs:461-470). The postmaster's lines put a `"` after the oid: "starting background worker process "proven preload check of database N"", and its exit line too.
- A check logs a line only when it read a cache not yet noted, started a rebuild, folded forward, or verified.
- tmpl's index is made at once.py:11562 and marked a template at 11564. The window starts at 11567, after a sleep of 1 s.
- On a build that does check templates:
  - The check that first maps tmpl's new cache comes at the launcher's first turn after the change, or 1 s later. Both come before the window starts, unless the 2,000-row build takes over a second.
  - That check notes the cache before the window. Each later check, including those the `999999` file schedules, finds nothing new and logs nothing.
  - So `tmpl_checked` stays false.
- `copied` cannot fail either. A check holds its connection for milliseconds, and CREATE DATABASE waits up to 5 s for other sessions to leave.

**Test.** Remove `!(*form).datistemplate` from `connectable` and run X74. **Expected if the test is sound:** it fails. **Predicted:** it passes.
**Fix.** Assert on the postmaster's 'starting background worker process "proven preload check of database {tmpl}"', as once.py:10942 does. Or require the launcher's skip line, "database {tmpl} is invalid, a template", after the window opens.

### A5. "Since yesterday your launcher reads pg_database every second." (wasted work; VERIFIED; new, in the uncommitted change)

**Severity:** LOW.
**What the code does.**
- A database's verification falls due half to one `proven.verify_interval` after the launcher first sees it (preload.rs:223).
- The time is then put at the front of its list (230), each turn, whenever no other database verifies.
- A database that `connectable` leaves out is skipped before `start_check` (249-256). Examples: a template, an invalid database, one with `datallowconn = false`, or a directory with no row. So `verify_at` never moves on (267), and the past time goes back in at the next turn.
- From 12 to 24 hours after start (at the default interval), each such database makes the launcher run a transaction and a heap scan of pg_database every second, and log a DEBUG1 line every second. It goes on until the launcher restarts.
- Before this change, the check worker started, found the database closed and ended, and `verify_at` moved on: once a day.

**Test.** Set `proven.verify_interval = 10`, mark a database IS_TEMPLATE, set `log_min_messages = debug1`, and count the "not checked" lines over a minute.
**Expected:** about one every 10 s. **Predicted:** about one a second.
**Fix.** When `connectable` skips a database, set its `verify_at` to `now + every`, as a started verification does.

### A6. "We cloned a database from a large template. Your launcher still took five minutes to start its rebuilds." (scheduling; VERIFIED in code, outcome PREDICTED; round 30's A6, partly fixed)

**Severity:** LOW. A query makes a missing cache itself.
**What the code does.**
- A database without a committed row now keeps its future check times (preload.rs:253-255). But those times come only from the six follow-ups over 30 s after the last change to its main files' names (54, 207).
- A new segment file (`16384.1`) or a fork does not change that signature (111-121).
- So the times run out when CREATE DATABASE commits more than 30 s after its last new relation file. That happens when a large relation is copied last under WAL_LOG, or under FILE_COPY, which takes a checkpoint after the copy.
- The new database is then first checked at its periodic time, up to 5 minutes later on a primary.

**Fix.** When a directory with no row is skipped, note it. Queue a check at the first turn at which `connectable` lists it.

### Smaller notes (LOW, VERIFIED)

- **A read fault is reported as a full disk.** The ERROR for round 30's (b) case, a bad sector read while the pages are copied, says "a write through the file's map failed (SIGBUS: the file system gave a page no room ...)" (sigbus.rs, `GuardedMut::failed`). It sends the operator to free space, not to the disk.
- **Older, outside the change: the refused-rows branch reads a guarded map after its only check.**
  - When the kernel refuses the rows, `ambuild` appends each row read from the spool's read map (am.rs:1965-1985). That read comes after the spool map's only `failed()` check (1960).
  - A read fault there puts zeros into an index of vectors. Its searches take the stored vectors' distances as exact (`xs_recheckorderby` false, am.rs:6497).
  - It is rare: the kernel refuses only rows that are not finite or are all alike.

## Carried over

- **Round 30, A1:** fixed for SIGBUS.
  - The checks: at the end of `make_segment` (am.rs:1858), after `write_new` (2017), before a grow names its file (3938), and in `adopt` before the metapage (store.rs:4403).
  - The check after `write_new` relies on the rollback. That holds for CREATE INDEX and REINDEX, which give the index a new file. Under CREATE INDEX CONCURRENTLY the pages stay in an index left invalid, which nothing scans.
  - The remaining gap is writeback errors (A1 here). The test cannot see three of the four checks (A3).
- **Round 30, A2:** documented (README.md:617-622), not changed. The README's "about 700 bytes a row" holds near 768 dimensions (B1).
- **Round 30, A3:**
  - The serializable case is fixed in code: `InitPostgres` makes its own startup transaction read committed, and `worker_settings` sets the default. No test covers it.
  - An ERROR in the read and a cancel still end the launcher, and the new 1 s lock timeout adds an ERROR (A2).
- **Round 30, A4:** the generic plan is documented. The other mispriced inputs are neither fixed nor named (B6).
- **Round 30, A5:** fixed. `checked` now needs one of the check's own lines for the `postgres` database (once.py:11587), and those are logged only after the window opens.
- **Round 30, A6:** templates are now skipped, but the test cannot see it (A4). Follow-up times are kept, but only for 30 s (A6 here).
- **Round 30, A7:** fixed. The handler reads the start again (sigbus.rs:84-86).
  - A slot freed and claimed again at the same address can still pass. Then the length read belongs to that start, or to a map already gone, whose range no live map can share.
  - Two threads that fault on one page still each map a page. The mark is set either way.
- **Round 30, smaller notes:** X70's fold-forward path was not re-read. The P94 sentence was not changed (B6).

## B. Overclaims

- **B1. README.md:602-622, the write-map paragraph.**
  - "Each writer asks after its last read of the map, before anything it read goes to the index's pages or the metapage."
    - The evidence: the asks see a SIGBUS mark only. A write error that reverts a page is reported by `msync` after the pages are written, as a WARNING (A1). Also, `ambuild` asks after `write_new` and relies on the rollback, and `adopt` asks after writing its pages, before the metapage.
    - *Corrected:* "Each writer asks for a SIGBUS mark before it commits anything it read from the map. A write error that the system reports later, at the file's sync, is not yet caught in a build or a grow."
  - "and in other cases a page faulted after the build had first asked ... Each failed with an ERROR ... or was not adopted."
    - The evidence: the copy faults are set before the copy, and no test reaches `adopt`'s check (A3).
  - "a rebuild at its next chunk of rows". This is carried from round 30's B1: the filter columns are written before the first chunk's check (rebuild.rs:1566 against 1622).
  - "holds up to its segment's size (about 700 bytes a row)".
    - The evidence: a segment takes about 0.8 x d bytes a row (am.rs `build_need`): 2.4 KB at 3,072 dimensions, with the filter columns on top.
- **B2. README.md:290-298, the launcher passage.**
  - "with the workers' settings (read committed, no timeouts)": those settings include a 1 s `lock_timeout`, whose ERROR ends the launcher (A2).
  - "a check connected to one makes `CREATE DATABASE ... TEMPLATE` wait": it waits up to 5 s and then fails ("source database ... is being accessed by other users"). preload.rs:20-22 and the README's next sentence say "fail".
- **B3. sigbus.rs:17, the X73 docstring (once.py:11405) and P141: "(btrfs, ZFS)".**
  - The README dropped ZFS after round 30's B1; these did not.
  - Nothing here shows that ZFS refuses a page at fault time. If it fails at writeback instead, that is A1's case, which the guard does not see.
- **B4. The draft P141.**
  - "Each writer asks for the mark before it seals, names or reads back the file": `make_segment` reads back before its last ask. The entry's own A1 paragraph says "after its last read".
  - "A3 (MEDIUM, fixed) ... (read committed, no timeouts)":
    - the serializable case is fixed in code but not tested;
    - the 1 s lock timeout is new;
    - an ERROR in the read and a cancel still end the launcher, and a terminate now stops it for good (A2).
  - "in `adopt` before it moves the metapage, so a faulted grow is never adopted", with "Test: ... neither grow was adopted": no test reaches `adopt`'s check (A3).
  - "(A6; both fixed, X74 now has a template case)": the template case is unlikely to fail on a build that checks templates (A4), and the kept times run out after 30 s (A6).
  - "this library logged none and two 'not checked' lines": X74 keeps at most two (`[:2]`, once.py:11588). The number is the slice, not a count.
- **B5. The X73 and X74 docstrings.**
  - X73 (once.py:11414-11415): "a read fault while the build's bytes go to the pages (`cache_map_late_copy`)". The fault is set before the copy (A3).
  - X74: "A template database (datistemplate) is not checked either". The assertion cannot see a check that logs nothing (A4).
- **B6. README.md:1980-1996, the price paragraph.**
  - It names one limit, the generic plan. Round 30's A4 found three more, and none is fixed or named:
    - the term charges every row of the index, "a search of every list", whatever `proven.probes` or `proven.recall` says (am.rs:3159);
    - a `vector` column with no declared size is priced at 768 dimensions (3003);
    - the CPU part is scaled by `seq_page_cost` (3157-3161).
  - The P94 sentence above it (README.md:1960-1963) still says Postgres picks the proven scan for the 1% GIN filter (73 ms against 16 ms). It does not say whether the new price changed that.

## Checked and found no new item

- **Every reader of a write map after its last SIGBUS check.**
  - `make_segment`: nothing reads the map between its last check (am.rs:1858) and its return. `order`, `crowd`, `shape` and the recall figures are all computed before that check. `shorten_mapped` asks before it drops the old map (store.rs:2707), and the new map starts with its mark clear.
  - `ambuild`: `Segment::from_bytes`, `v5_bytes`, `write_new` and `seg.rows()` all come before the check at 2017. After it, `name_cache` asks, flushes, asks again, drops the map, and `seal` reads the file through a guarded read map whose `failed()` it checks (store.rs:2523-2531).
  - `grow_once`: `v5_bytes` is copied into a Vec before the check at 3938. `adopt` reads the map through `encode` (store.rs:4371) and the format 4 copy (4389-4395), and both come before `sound` (4403). Nothing reads after.
  - The fold: `write_with`, `sums_columns`, the NULL bits and the sums all read during the fill. `write_mapped` asks before its checksum and after its flush (store.rs:2589, 2593). What `write_fold` returns comes from the fold in memory.
  - The rebuild: it asks before and after its flush (rebuild.rs:1643-1645). After `drop(map)`, `seal_as` reads the temporary file through a guarded map and checks it. `write_cache` goes through `write_fold`, which checks `sound()` and `read_failed()`.
- **What the new ERRORs leave behind.**
  - Each map and temporary file is dropped on return or on unwinding, so the slot is freed and the file removed (`TempFile`'s drop, store.rs:2470-2477).
  - `adopt` returns before `put_meta` and holds only the metapage's buffer. The blocks it wrote past the delta are zeroed by the next `Locked::extend` (store.rs:1322-1323), as after a crash.
  - `GROW_FAILED` is kept per backend and tries again at twice the rows, so it never blocks for good. A REINDEX gives a new file number.
- **The kernel's ticks.** `write_with` calls its tick on the caller's thread (proven 30cea3e fold.rs:130-133), so `stop_if_failed`'s ERROR is raised on the backend's thread.
- **The launcher with no database.**
  - `InitPostgres`'s early return for a worker with no database runs a read committed startup transaction.
  - No setting `worker_settings` touches needs a database or a transaction.
  - The launcher reads the shared pg_database as autovacuum's launcher does.
  - It absorbs ProcSignal barriers at each turn's CHECK_FOR_INTERRUPTS.
  - CREATE DATABASE's count of a template's sessions ignores it (its database id is 0).
  - template0 and template1 are oids 4 and 1 on 17 and 18, and both are templates besides.
  - A heap scan of pg_database each turn is cheap, even with 10,000 databases.
- **Databases created and dropped quickly.** `seen`, `due`, `periodic_at` and `verify_at` keep only databases whose directories are there. A database skipped in one turn keeps only its future times.
- **Ordering by the oldest past-due time** (preload.rs:241). There is no starvation. A skipped database's past times are dropped, and it uses no check slot.
- **A7's change** (sigbus.rs:76-88). See "Carried over".
