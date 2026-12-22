# Red team round 30 (2026-12-17)

A sub-agent read pg_proven on branch c2: the commit 965b022 on top of round 29's base 78e9f0f, and the changes not yet committed in the working tree (am.rs, preload.rs, rebuild.rs, sigbus.rs, store.rs, README.md, tests/once.py). In pg_proven it read all of sigbus.rs; in store.rs `seal`, `write_mapped`, `quiet`, `create_mapped`, `shorten_mapped`, `finish_cache`, `name_cache`, `name_cache_kept`, `adopt` and `write_fold`; in am.rs `wait_for`, `build_need`, `make_segment`, `ambuild`, `grow`, `grow_once` and `amcostestimate`; the rebuild in rebuild.rs; all of preload.rs; lib.rs's `worker_settings`, `exit_if_orphaned` and `fault`; and once.py X69, X73 and X74. It read the kernel crate at the pinned commit (proven 30cea3e, through `git show` in the local clone): `reseal`, `ids_at`, `check::seal`, the fold's `write_with` and the reencoder's `finish`. It read pgrx 0.20.1's `bgworkers.rs`. It read the README's new passages and JOURNAL P140. There is no Postgres C source on this machine outside /root/vecbench, which was off limits. So Postgres behaviour is cited by function name, from Postgres 17 and 18 as the agent knows them; two of the messages it relies on were confirmed in the installed Postgres 16 server binary (a read-only `strings`). It ran nothing: no build, no server, no test, no network. Every "predicted" result comes from reading code.

Line numbers: am.rs, preload.rs, rebuild.rs, sigbus.rs and store.rs as they stand in the working tree; lib.rs, fold.rs and reindex.rs at 965b022; README.md and once.py in the working tree; kernel files at proven 30cea3e; pgrx at 0.20.1.

## A. Findings

**One HIGH item (A1).** A build or a grow whose write map faults after the build's only check commits an index whose pages hold what memory held, not what the file holds. The uncommitted write-map change makes this possible: before it, the same fault killed the backend and restarted the server. There are three MEDIUM items:
- A2: the memory a faulted writer holds, and the cases where the old restart still happens.
- A3: the launcher's new transaction ignores the settings the other workers override. On a hot standby with a serializable default it dies every 10 s.
- A4: the new price does not survive prepared statements or `LIMIT $n`.

The rest are LOW.

### A1. "Our btrfs volume filled up during a CREATE INDEX. It printed a WARNING about a cache file and succeeded. Since then, exact searches return the same row many times and miss rows a sequential scan finds." (wrong rows; VERIFIED in code, the trigger PREDICTED; new, in the uncommitted change)

**Severity:** HIGH.
**Status:** the code path is VERIFIED; the fault that enters it is PREDICTED.
**Testable here:** yes, with a new fault point (a few lines). X73 cannot see it.

**What the code does.**
- `make_segment` asks whether the build's map failed once, right after the kernel returns (am.rs:1761-1763).
- It then writes through the same map again, and reads back what it wrote:
  - Each id slot: it reads the place the kernel wrote there, then writes the row's id over it (am.rs:1781-1786; the read is at 1783).
  - The read checks, made again over whatever the map now holds (am.rs:1788). The kernel says of `reseal`: "Bytes it writes the checks over are trusted as they are" (kernel lib.rs:345-348).
  - The filter columns and their sums (am.rs:1829-1848).
- It returns `Made` without asking again (am.rs:1850). If `shorten_mapped` ran, the map is a new `GuardedMut` with a clear mark (store.rs:2706-2713).
- `ambuild` writes the index's pages from that map before anything asks:
  - Format 5 takes the ctids from the segment and the hashes through `m.order` (am.rs:1988-1992).
  - Format 4 copies the whole map (am.rs:1995).
  - Then `finish_cache` finds the mark and refuses to name the file, and `ambuild` turns that into a WARNING and commits (am.rs:1999). The check at am.rs:1949 is of the spool's map, not this one.
- `grow_once` does the same. `name_cache_kept` fails with a WARNING (am.rs:3910). `adopt` then writes the pages and the metapage from `made.map` anyway (am.rs:3894-3901, 3911; store.rs:4385-4405).
- The handler maps a fresh page of zeros where the faulting page was (sigbus.rs:82-83). The bytes that page held before the fault now read as zero. Writes after the fault land; reads see zeros.

**Two ways a fault enters that window.**
- (a) A copy-on-write volume near full. Once the kernel's flusher writes a page back, the page is write-protected again. Writing it a second time asks btrfs for new room, because btrfs copies the block on write. The id loop and the reseal write, a second time, pages the kernel wrote during the build. On a volume with little room left after `posix_fallocate`, those second writes are among the first that need new room. So the window after the check is a likely place for the first fault, not an unlikely one. Other writers filling the volume during the build (WAL on the same volume) can also land a fault there.
- (b) A read error while `ambuild` or `adopt` copies the map into pages. A 7 GB file does not stay in a smaller page cache: written-back pages are dropped and read again for the copy. A bad sector or a lost network device then gives SIGBUS. The handler marks the map and gives zeros (sigbus.rs:80-86). Nothing asks. Before the change, the backend died of the signal and the server restarted. Now the zeros go into WAL-logged pages.

**Predicted failures.**
- In (a), every slot after the first in a faulted page of the id section reads 0. So `order` gets 0, and the slot gets `ids[0]` (am.rs:1783-1785). That is up to 511 rows per 4 KB page.
- The reseal makes those rows' checks match, so `measure_recall` finds no damage (am.rs:1807-1812).
- The pages get the first row's ctid (and, in format 5, its hash) in place of those rows. A cache made again from the pages cannot tell, because ctid and hash agree.
- Exact searches return the first row in those rows' place and never return the lost rows. This lasts until a REINDEX. `proven_verify` would show it.
- In (b), format 4 pages hold a run of zeros in the segment, whose read checks then fail on every search that reads it. Format 5 pages hold zero ctids, hashes or filter values, under page checksums that match them.

**Test (about 15 minutes).**
1. Add `proven.inject_fault = 'cache_map_late'`. After am.rs:1767, do on one page of the id section what the handler does: mark the slot, and map a private anonymous read-write page with MAP_FIXED over the page that holds slot `rows_in / 2`. A helper in sigbus.rs that runs the handler's body for one address does this.
2. Run CREATE INDEX on X73's 20,000 rows with the fault set. Then, without it, compare 50 exact searches with a sequential scan, and run `proven_verify`.
3. Repeat for a grow: an index built empty, 10,000 rows inserted, then `proven_fold`.
4. Repeat (b): the same fault point just before am.rs:1988, on a page in the middle of the segment.

**Expected if pg_proven is right:** CREATE INDEX and the grow fail with the ERROR that names the SIGBUS, as X73 (a) does.
**Predicted:** CREATE INDEX succeeds with "WARNING: proven: could not write cache file ...: a write through the file's map failed". Exact searches differ from the sequential scan in that page's rows. The grow adopts.

**Fix.**
- Ask `failed()` after the last write in `make_segment`, again right before `write_new` in `ambuild`, and in `adopt` before `put_meta` (store.rs:4402). Return `NotMade::Failed` or raise an ERROR, as at am.rs:1761.
- In `grow_once`, do not adopt when `name_cache_kept` failed because the map failed.
- Never read back through a write map. Take `order` from a copy of the id section made before the loop.
- Add the test above to X73. X73's fault cuts the file inside `create_mapped`, so every fault happens before am.rs:1761 and this window is never exercised (once.py:11404-11414).

### A2. "A 10M-row CREATE INDEX on our nearly full btrfs grew to 7 GB of memory. Then the OOM killer took it, and Postgres restarted every session. Your README says a full copy-on-write volume no longer restarts the server." (resource blow-up; VERIFIED in code, outcomes PREDICTED; new, in the uncommitted change)

**Severity:** MEDIUM. At worst the outcome is the restart that round 27's A5 described. The change narrows that outcome but does not remove it.
**Status:** VERIFIED in code; effects PREDICTED.
**Testable here:** yes, on a server of its own with a memory limit, not while the gate runs.

**What the code does.**
- Each page that faults becomes a page of anonymous memory (sigbus.rs:82-83). It is held until the map is dropped.
- How much each writer can hold before it stops:
  - **A build** stops only when the kernel returns (sigbus.rs:24-25; the only check is at am.rs:1761). When every write is refused, the build writes its whole file into memory: about 608 MB at Cohere 1M, and about 7 GB at 10M rows. `build_need` counts the file as address space, not as memory it commits (am.rs:1567-1570). So `fit_threads` does not see these pages.
  - **A fold** asks every 8,192 rows (store.rs:3929-3944). But the kernel's `write_with` ends with `check::seal` over the whole output, with no tick (kernel fold.rs:209; check.rs:1292-1317). And before its first tick it writes the small sections, which include the basis: d² floats, 2.4 MB at 768 dimensions and 1 GB at 16,000.
  - **A rebuild** writes all its filter columns before its first check (rebuild.rs:1566), asks after each chunk (1622), then runs the kernel's `finish` (encoder finish and `check::seal`) in one call (rebuild.rs:1638; kernel model.rs:393-399) before the next check (1643).
- Where the handler cannot get its page, it falls through to the action before it (sigbus.rs:84-87, 95-98). The default action kills the backend with SIGBUS, and the postmaster restarts every session. That happens:
  - Under `vm.overcommit_memory = 2`, the setting Postgres's documentation recommends on Linux. A private writable page is charged at `mmap`, and `mmap` fails once the anonymous pages reach CommitLimit. am.rs:1572-1578 says as much for the build's own allocations.
  - At `vm.max_map_count` (65,530 by default). Each faulted page that is not next to another one splits the file's mapping. Scattered faults (a volume that refuses some pages and takes others as writeback frees room) add two mappings each.
- Under the default overcommit, the OOM killer picks the largest process, which is the build. The postmaster then restarts every session.
- Each fault also scans up to 32,768 slots in the handler (sigbus.rs:75). That is a minor CPU cost.

**Predicted failures.** A CREATE INDEX of 10M rows on a full btrfs reaches about 7 GB of anonymous memory before its ERROR. On a 16 GB host with 4 GB of shared buffers, that means an OOM kill and a restart. Under strict overcommit, it means a SIGBUS kill and a restart once the commit limit is reached; other sessions get "out of memory" meanwhile.

**Test (about 10 minutes).**
1. Run X73 (a) at 1M Cohere rows (a 608 MB file). Sample the backend's `RssAnon` from `/proc/<pid>/status` every 100 ms until the ERROR.
2. Run it again in a cgroup whose `memory.max` is 400 MB above the backend's baseline, and read the log.

**Expected if pg_proven is right:** the build stops early, a few MB above its baseline.
**Predicted:** `RssAnon` climbs to about the file's size. Under the limit, the backend is killed and the log shows "terminating any other active server processes".

**Fix.**
- Let `wait_for`'s loop (am.rs:1486-1514) watch the build's map once it exists (publish its `Watch` through an `Arc<OnceLock>`), and set the kernel's stop flag when the map is marked. The kernel then stops at its next cancel check.
- Count faulted pages per slot in the handler (one atomic), and stop each writer at its next tick past a cap, say 64 MB.
- In the rebuild, ask after the columns are copied, and give `finish` a tick.
- Say in the README what happens under strict overcommit and at `max_map_count`.

### A3. "Our HA standby was cloned with pg_basebackup, so it has the primary's `default_transaction_isolation = 'serializable'`. Since this release, your preload launcher dies every 10 seconds there. Nothing is preloaded, and after a failover the first queries wait for 7 GB fold-forwards." (an outage of preload; VERIFIED in code, the Postgres error confirmed by its message; new, in the uncommitted change)

**Severity:** MEDIUM.
**Status:** VERIFIED in code; the error is Postgres's own (its message and detail are in the installed server binary).
**Testable here:** yes, with a standby, as the standby tests make one.

**What the code does.**
- The launcher now connects to no database (preload.rs:66, 181). In a turn that starts a check, it reads pg_database in a transaction of its own (`connectable`, preload.rs:129-154, called at 243).
- That transaction is pgrx's, which takes a transaction snapshot (pgrx bgworkers.rs:285-286).
- The launcher never calls `worker_settings` (lib.rs:57-72). Every other worker does: preload.rs:300, rebuild.rs:474 and 1177, fold.rs:249, reindex.rs:524.
- A connection to no database returns from `InitPostgres` before database and role settings are applied. So only postgresql.conf and ALTER SYSTEM values reach the launcher, and those are exactly what pg_basebackup copies.
- During recovery, with `default_transaction_isolation = 'serializable'`, taking a transaction snapshot raises "cannot use serializable mode in a hot standby", with the detail that `default_transaction_isolation` is set to serializable (predicate.c, `GetSerializableTransactionSnapshot`). Postgres's own `InitPostgres` sets read committed for its startup transaction for this reason.
- The ERROR ends the launcher with exit code 1. The postmaster starts it again 10 s later (preload.rs:68), and it dies at its first check again.
- Other ERRORs in `connectable` do the same, for example a `lock_timeout` in postgresql.conf while VACUUM FULL pg_database holds its lock, or while replay holds it on a standby.
- Each restart forgets `seen`, `due`, `verify_at` and `periodic_at`:
  - every database gets six checks in its first 30 s (preload.rs:54, 201);
  - each database's verification moves to a new point between half an interval and a whole interval later (preload.rs:217).
- `pg_cancel_backend` on the launcher now ends it too. A worker with a database connection gets Postgres's SIGINT handler, and the cancel is raised as an ERROR at the CHECK_FOR_INTERRUPTS in pgrx's `wait_latch` (bgworkers.rs:724). Before, the launcher ignored SIGINT.

**Why it is plausible.** A standby that serves no queries never shows that setting's error to anyone. pg_basebackup copies postgresql.conf and postgresql.auto.conf when they live in the data directory. And preload exists for exactly that standby (preload.rs:13-16).

**Predicted failures.** Every 10 s the standby's log shows "proven: the preload launcher started", the ERROR, and "background worker "proven preload launcher" ... exited with exit code 1". No check runs. The standby's caches do not follow replayed folds, and after a promotion the first scans wait for fold-forwards.

**Test (5 minutes).**
1. Start a standby with `proven.preload = on` and `default_transaction_isolation = 'serializable'` in its postgresql.conf. Read its log for 30 s.
2. On a primary, run `SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE backend_type = 'proven preload launcher'` and see whether the pid changes.

**Expected if pg_proven is right:** checks run, and the launcher's pid stays the same.
**Predicted:** the ERROR and a restart every 10 s, and no check; the cancel restarts the launcher.

**Fix.**
- Call `crate::worker_settings(c"1000")` in the launcher right after it connects.
- Catch an ERROR in `connectable`, roll back, and skip the filter for that turn rather than exit.
- Ignore SIGINT in the launcher, as before.

### A4. "Your planner fix for filtered queries works in psql. Our app uses asyncpg, and after five runs of the same prepared query the slow plan is back: 640 ms instead of 140 ms." (a misplan of about 4.5 times; VERIFIED in code, plan choices PREDICTED; new, in 965b022)

**Severity:** MEDIUM. The rows are right; the CPU and the latency per query are about 4.5 times what they should be, under the default behaviour of the common drivers.
**Status:** VERIFIED in code; plan choices PREDICTED from Postgres's plan cache rules.
**Testable here:** yes.

**What the code does.**
- The new term applies only when:
  - the planner knows the LIMIT (`limit > 0`, am.rs:3079-3080);
  - the path has no parameters and no join (am.rs:3104);
  - the share of rows the executor keeps (`passes`) is below 1 (am.rs:3058).
- `passes` is `path.rows` over the rows the index's own quals keep (am.rs:3057-3058). With a filter value bound as a parameter (`expr < $2`), the planner guesses a third for an inequality. So `passes` is about 0.33, and the scan is priced as handing out about 3 times the LIMIT.
- The code handles parameters in the index's own quals (`executor_params`, am.rs:3060-3064). It does not handle them in the quals the executor checks.
- For `LIMIT $n` in a generic plan, `limit_tuples` is -1, and neither the page term nor the new term is added.
- Postgres's plan cache makes custom plans for the first five runs, then takes the generic plan when its estimated cost is lower than the custom plans' average.
  - The custom plans for P140's query are sequential scans, priced near 200,000.
  - The generic plan's proven scan is priced near 19,000 at 1M rows: about 300 rows handed out, plus 12,300 for the list term.
  - So the generic plan wins from the sixth run.
- Who runs prepared statements:
  - asyncpg prepares every statement;
  - JDBC (prepareThreshold 5) and psycopg 3 (prepare_threshold 5) prepare after five runs;
  - PL/pgSQL functions, such as the common `match_documents(query, match_count, filter)`, pass both the LIMIT and the filter as parameters.
- X69 uses a literal filter and a literal LIMIT (once.py:11125-11130). P140's sweep used literals too.

**Other inputs the new term misprices (PREDICTED, from the arithmetic).**
- **Approximate searches** (`proven.probes` above 0, or `proven.recall` below 1). The term charges 0.016 us for every row of the index, "for the search of every list" (am.rs:3130-3132, 3138). A search of a few lists does not do that work. At 10M rows that is 123,000 units. At `random_page_cost` 1.1, that is enough to lose a 1% filter with a B-tree to a bitmap scan and sort that is several times slower.
- **An untyped column** (`embedding vector`, as LangChain's PGVector makes it without `embedding_length`). `atttypmod` is -1, and the term assumes 768 dimensions (am.rs:2979-2982). At 3,072 dimensions, the first-1,000-rows term is a quarter of the cost it models. The metapage knows the dimension.
- **CPU time priced in pages.** The term is scaled by `seq_page_cost` (am.rs:3136-3140). A server tuned to `seq_page_cost = 0.1` (all in memory) prices the same work at a tenth.
- **A slope from one point.** The 0.027 us a dimension comes from one dimension, 768. P140 says other dimensions were checked only at 32.

No division or NaN risk: `passes` is clamped to at least 1e-6 (am.rs:3058), `above` to at least 1 (3087), and the divisor is a constant.

**Test (10 minutes).** On X69's table:
1. Run `PREPARE q(halfvec, bigint) AS SELECT id FROM items WHERE (id::int8 * 7901) % 1000003 < $2 ORDER BY embedding <=> $1 LIMIT 100`.
2. EXECUTE it 7 times with 6000. Run `EXPLAIN EXECUTE` on the 7th, and time it.
3. Repeat with a literal filter and `LIMIT $3`.

**Expected if pg_proven is right:** a sequential scan at the 7th run, as with literals.
**Predicted:** the proven index scan at the 7th run, about 134 ms against 56 ms (X69's own times).

**Fix.**
- Price executor-checked quals with parameters as the code prices index quals with parameters: assume a selective value, or use the `served_elsewhere` test.
- With the LIMIT unknown, price a high fetch rather than none.
- Scale the list term by the share of lists the session's setting reads.
- Take the dimension from the metapage.
- Price the CPU part in `cpu_operator_cost`, not `seq_page_cost`.
- Extend X69 to a prepared statement.

### A5. "Your test says a valid database is still checked next to the invalid one. It would pass if none were." (a test that cannot fail on its second claim; VERIFIED; new)

**Severity:** LOW.
**What the code does.** X74 sets `checked = "proven preload check" in log or "preload: database" in log or "proven: preload" in log` (once.py:11529). The skip line it expects for the invalid database, "proven: preload: database N is invalid ... not checked" (preload.rs:244), contains both "preload: database" and "proven: preload". The postmaster's debug1 line for any check of any database contains "proven preload check". So `checked` is true whether or not the valid database's change was checked. The docstring says it tests that (once.py:11505-11506).
**Test.** Make `connectable()` return an empty set, and run X74.
**Expected if the test is sound:** X74 fails. **Predicted:** it passes.
**Fix.** Wait for "of database {valid oid}" in one of the check's own lines, as other tests do (once.py:2718).

### A6. "We cloned a database from a template with proven indexes. Its caches were not ready for five minutes, and our template's clones still fail while your check reads." (scheduling; VERIFIED; new)

**Severity:** LOW.
**What the code does.**
- A database whose directory exists but whose row is not committed yet (CREATE DATABASE still copying) is not in `connectable()`. The launcher then removes all its due times (preload.rs:243-246), including the follow-up checks that the directory change queued over 30 s (preload.rs:54, 201). Its next check is the periodic one, up to 5 minutes later (30 s on a standby).
- `connectable` keeps databases with `datistemplate = true` other than template0 and template1. So a check still holds a connection to a user's template, and `CREATE DATABASE ... TEMPLATE` fails while it reads. This extends round 29's A4. The flag is in the same tuple the scan reads.
**Test.** Extend X74: create a database from a template that has a proven index, and time the first "preload:" line for it.
**Fix.** Keep the due times when the directory is new and the row is missing; skip `datistemplate` databases.

### A7. "Two threads, one slot." (signal-handler races; VERIFIED in code, effects PREDICTED; new)

**Severity:** LOW. The windows are a few instructions wide, and I found no path that makes them likely.
**Testable here:** no.
**What the code does.**
- The handler loads a slot's start, then its length (sigbus.rs:76-77). Between the two loads, another thread can release the slot (sigbus.rs:223-229) and claim it for a new map (109-125). The handler can then pair one map's start with another map's length. If the fault's address falls in that range, it marks the wrong slot and takes the wrong slot's protection. The map that faulted stays unmarked: a read map serves zeros as data, and a write map's file is sealed over its real contents, without the write.
- Two threads that fault on the same page each map a fresh zero page. The second mapping discards what the first thread wrote after its fault. The file is discarded either way; only read-back sees the loss (see A1).
- A write map past 32,768 slots, or in a process where the handler is not installed, gets no slot (sigbus.rs:110-124). Its faults kill the backend as before.
**Fix.** Load the start again after the length and skip the slot if it changed, or use a sequence counter per slot.

### Smaller notes (LOW, VERIFIED)

- **X70 covers the startup read only.** Round 29's A3 also named the check's own fold-forward when no rebuild worker is free. That path pops its snapshot too (preload.rs:384-387), but no test holds it and reads `backend_xmin`.
- **The README's price paragraph sits under a paragraph that still says** Postgres picks the proven scan for a 1% GIN filter under LIMIT 10 (73 ms against 16 ms, P94; README.md:1947-1956), with no word on whether P140 changed that.

## Carried over

- **Round 29, A1 (SIGTERM in the check):** fixed. SIGTERM is Postgres's `die` (preload.rs:284-287). `pace_to` checks for interrupts and for the postmaster's death (preload.rs:480-489). The read ticks exit when the postmaster has died (store.rs:3241, 3429). X70 tests it.
- **Round 29, A2 (timeouts):** fixed for every worker (`worker_settings`, lib.rs:57-72). The launcher, which now runs transactions, does not get it (A3).
- **Round 29, A3 (snapshots):** fixed in code for the startup read and the fallback fold-forward. Tested for the first only (smaller notes).
- **Round 29, A4 and A6:** documented in the README (README.md:283-286, 300-303).
- **Round 29, A5 (re-queued verifications):** fixed (preload.rs:219-225). A waiting verification is queued at its due time, and the oldest past-due time comes first (235-236). After a verification ends, the next starts about a second later.
- **Round 29's smaller notes:** the views are granted to `pg_monitor` (in the 0.2.0 to 0.3.0 script and in each view's definition). Pacing in 32 MB steps is documented.
- **Round 29, B1 to B5:** B1, B4 and B5 are corrected in preload.rs:18-22 and the README. B2 and B3 (REPORT rows) were not re-read.

## B. Overclaims

- **B1. README.md:600-613, the write-map paragraph.**
  - "the writer discards the file before it seals or names it", and "a build ... fails at its end".
    - The evidence: a fault after am.rs:1761 is never asked about. CREATE INDEX commits with a WARNING, and the grow adopts. The pages hold what memory held (A1).
    - *Corrected:* "A fault before the kernel returns fails the build. A later one (while the ids are written in, the read checks are made again, or the pages are copied) is not yet caught."
  - "until then holds the pages that faulted in memory, up to its segment's size".
    - The evidence: it holds up to the whole file, outside the build's memory budget (am.rs:1567-1570). Under strict overcommit, or at `max_map_count`, the handler cannot map its page, and the backend dies of the signal as before. Under the default overcommit, the OOM killer can take it (A2).
    - *Add:* "On a large index this can be gigabytes. Where the system cannot give it (strict overcommit, a memory limit), the server restarts as before."
  - "a rebuild at its next chunk of rows".
    - The evidence: the filter columns are written before the first check, and the kernel's `finish` runs as one call (rebuild.rs:1566, 1638).
  - "btrfs, ZFS".
    - The evidence: nothing here shows that ZFS refuses a page at fault time rather than at writeback. If it fails at writeback, the error comes through `msync` and `sync_file_range`, which the code already handled. The README does say that neither volume was tested.
- **B2. sigbus.rs:21-23.** "Each page that faulted is a page of the process's memory, so that what the writer reads back is what it wrote."
  - The evidence: the new page is zero-filled (sigbus.rs:83). Bytes the page held before the fault read back as zero. am.rs:1783 reads them back and uses them (A1).
  - *Corrected:* "... what the writer wrote after the fault reads back; what the page held before reads as zero."
- **B3. README.md:1978 and JOURNAL P140.** "Both now take the faster plan" (README). "In every row the planner took the faster plan or one within this machine's noise" (P140).
  - The evidence: the sweep and X69 used literal values. A prepared statement with a bound filter value, or `LIMIT $n`, gets the old price from its sixth run on (A4). P140's limits name joins and parameterized paths, but not generic plans, an unknown LIMIT or approximate searches.
  - *Add:* "with the filter's value and the LIMIT written in the query. A prepared statement that binds either can go back to the slower plan after five runs."
  - "0.027 us a dimension" is stated as a measured slope. It is a fit through one dimension (768). P140 says so; the README and the code comment (am.rs:3129-3131) do not.
- **B4. JOURNAL P140.** "By the bar agreed for this work, a fresh round that finds no new HIGH objection this machine can test, the red-team loop is done."
  - The evidence: the write-map change came after that round. It changes what every SIGBUS under a write map does. It was tested only with a file cut to nothing before the first write (X73), and this round finds a HIGH in it that this machine can test (A1).
- **B5. once.py:11505-11506, the X74 docstring.** "A valid database, changed at the same time, is still checked."
  - The evidence: the condition that is supposed to check this passes on the skip line itself (A5).
- **B6. README.md:290-296, the launcher passage.** "the launcher, connected to no database, reads `pg_database` before it starts a check".
  - The evidence: it does so in a transaction under the server's default settings, with none of the overrides README.md:306-311 says every worker has. A serializable default ends it on a hot standby, and `pg_cancel_backend` now ends it too (A3).

## Checked and found no new item

- **SIGBUS on the build's threads.** `quiet` leaves SIGBUS, SIGSEGV and SIGILL unblocked (store.rs:2622-2628). The build's pool, its waiting thread, the rebuild's pool and its encoding thread are all started under `quiet` (am.rs:1479 and 1709, rebuild.rs:1580 and 1613). So a fault on any of them reaches the handler. Postgres never blocks SIGBUS either.
- **Claiming a slot against a fault.** A slot is taken with a CLAIMED marker, its length, mark and writability are stored before its start, and the handler skips CLAIMED (sigbus.rs:113-121, 77). The handler cannot read a start without its own length, except in A7's torn read.
- **A mark that a later map inherits.** A slot is reused only after `Drop` (sigbus.rs:223-229), and every reuse found (`shorten_mapped`, the rebuild's `drop(map)`) comes after the writers are done. A stale `Watch` is used only while its map lives (store.rs:2552-2582; rebuild.rs:1565-1647).
- **Flushes over a redirected page.** `msync` skips private anonymous mappings, so `flush` succeeds and the `check` after it catches the mark (store.rs:2592-2593, 4416, 4436).
- **Every write map is guarded.** No `MmapMut` of a cache file is made outside `GuardedMut` (store.rs:2548, 2697, 2712).
- **The fold and the rebuild.** No byte read back through their maps reaches the pages or the metapage. `write_mapped` asks before it checksums and after it flushes (store.rs:2589, 2593), and the rebuild asks before and after its flush (rebuild.rs:1643-1645).
- **ProcSignalBarriers.** The launcher now has a ProcSignal slot, so DROP DATABASE's barrier waits for it. pgrx's `wait_latch` runs CHECK_FOR_INTERRUPTS every turn (bgworkers.rs:715-727), and the barrier's SIGUSR1 sets the latch. So the barrier is absorbed within a turn, not stalled.
- **The launcher's xmin, conflicts and DROP DATABASE.** Its transaction lasts milliseconds, connected to no database, so it touches only the shared horizon. It cannot hold replay for `max_standby_streaming_delay`. A database count for DROP DATABASE ignores it. Its slot in `max_worker_processes` is the same as before.
- **`datconnlimit != -2`.** -2 is `DATCONNLIMIT_INVALID_DB` on Postgres 17 and 18. It came with the February 2024 minor releases, and both majors carry it.
- **`worker_settings`.** For the workers that call it, I found no setting it should leave alone, and no missing one that matters:
  - `search_path` is set by `catalog_search_path`;
  - the REINDEX worker's `temp_file_limit` is checked before it starts, and documented;
  - `session_replication_role` touches no path these workers run.
  - The launcher is the gap (A3).
- **The price's arithmetic.** No division by an input, and no NaN. Partitions take their share of the LIMIT (am.rs:3086-3088), and joins and parameterized paths are excluded (am.rs:3104).
- **The A5 queueing rule.** No re-queue loop, and no starvation. A database that gets a plain check while another verifies stays due, and verifies after.
