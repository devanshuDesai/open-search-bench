# Task 10 U9: the per-task release check, harness notes

Goal: time each merge-off write path on release builds, HEAD (bitbm25 piece-wp b6910c5) against t9 (92be82e), judge each with
`bench.pertask`, fix the cause of any bad verdict, and ledger the results (bitbm25-wp progress.md, `Task 10 U9:` lines).

Tools in this folder (rerunnable; none is part of the harness):
- `smoke.sh <campaign> [group ...]`: pair 1 of each group's n1 plan at smoke sizes (HEAD, then t9); W0-side groups run HEAD only.
- `smoke_evidence.py <campaign>`: each smoke record's evidence digest and pertask's per-run checks.
- `runs.py <campaign> <group> [--slices N]`: per-run statistics in start order, and each pair's head/base ratio.
- `aa_probe.sh <campaign> <group> <pairs> <side> [K=JSON ...]`: an A/A set at overridden case sizes, through writepath.sh.
- `sample_machine.sh <out.tsv>`: load, swap, free+inactive memory and the busiest non-Postgres process every 30 s.

## Log

- Installs: pg-head at b6910c5 (sha256 b0c4a3e7…), pg-t9 at 92be82e (sha256 744b16c6…, as installed 2026-12-18; digest rechecked).
- Smoke u9smk1 (core seven): every path shows its evidence on both sides except flush_large, whose smoke pool (400 documents)
  makes a 61-page segment (contract: over 64). The full-size probe (u9probe-flush_large-head, pool 20,000): 1,000 flushes of
  90-92 pages, one segment each, valid; p50 84.6 ms, p99 608 ms, max 4.9 s (15 flushes over 300 ms), 599 s.
- insert, campaign t10-final: A/A invalid (tail p50 0.038, tail p99 0.115, new_page p50 0.023, new_page p99 0.145).
  Cause found: Spotlight indexes the external drive, and each run's fresh cluster under gate-wp/ was being imported
  (mds, mds_stores, corespotlightd up to 190% CPU during runs, u9-machine.tsv; a test file in a plain folder was found by
  mdfind within 20 s, one in a *.noindex folder was not). Fix: writepath.sh puts the cluster in data-writepath-<name>.noindex
  (test_script_data_directory_is_outside_spotlight, RED then GREEN).
- insert, campaign t10-final-2 (clusters outside Spotlight): p50 calibrations valid (tail 0.0168, new_page 0.0091), both p50
  paths pass at no cost; p99 still invalid (tail 0.051, new_page 0.093).
- insert, t10-final-3 with wal_init_zero = off (tried, reverted): p50 fell to 58.7 us but p99 rose to about 150 us (per-repetition
  p99 140-190 us from the second repetition on, where the WAL went into sparse segments), and the stalls at fixed statement
  ordinals (about 16 ms each, one per WAL segment, 7-8 a run, the same ordinals in every run) stayed: they are not the zero fill.
  Reverted; the production default stays.
- insert, t10-final-4 (records also outside Spotlight: gate-wp/logs moved to logs.noindex, logs a link): A/A tail p50 0.048,
  from one fast run (aa-1-base 64.2 us against 66.5-67.6 for the other nine; three of its ten repetitions ran at 58-63 us);
  p99 0.065/0.072 from one slow run (aa-2-base, 8.5 s with a multi-second stall). The disturbed repetitions are spread evenly
  over repetition index (t10-final-2: 24 repetitions with new_page p99 over 118 us in 20 runs, 1 to 5 at each index 0-9):
  episodes of the machine's, not a start-of-run effect.
- insert A/A probes at other sizes (aa_probe.sh): reps=100 (with wal_init_zero off) put two WAL checkpoints in each run and
  p99 grew to 155-214 us with a drift; reps=30 (default WAL) read p50 0.012/0.006 and p99 0.017/0.028, all under tau, and
  writes about 25 WAL segments a run, under the 33 that start a checkpoint. Insert now runs 30 repetitions (commit 9a28c70).
- insert, t10-final-5 (reps 30): A/A invalid again from two consecutive disturbed base runs (aa-3-base, aa-4-base, 10:40:12 to
  10:40:49: p50 65.2, new_page p99 128.6 and 133.9 against 110-113); the HEAD set itself was clean (every q 0.95-1.02).
- insert, t10-final-6 (reps 30, everything outside Spotlight): calibration valid (p50 0.0088/0.0045, p99 0.0153/0.0141); n1 asked
  for n2 on both p99 rows (pair 1's HEAD run read p99 q 1.095 and 1.200, one disturbed run); at n2 all four rows pass, no cost:
  tail p50 m 1.0034 U 1.0100, tail p99 m 1.0010 U 1.0135, new_page p50 m 0.9984 U 1.0000, new_page p99 m 1.0019 U 1.0179.
  Within a run the 30 repetitions' p50s (each its own backend) spread about 2% (sd); the run's p50 averages them to about 0.35%.
- vacuum_noop, t10-final-6: A/A invalid, 0.0465. The first ~400 timed VACUUMs after the setup ran at 100-120 us and the rest at
  about 87, so the run's p50 sat on that slope and moved with its length (the case's two warm-up VACUUMs didn't settle it).
  Probes (all t9 against itself): warm-up 1,000 removed the slope but left 0.037; 10,000 timed: 0.036; 100,000 timed (9 s on one
  backend): 0.025, each run flat at its own level for the whole 9 s; 20 backends of one server: 0.035, the 20 sharing the run's
  level; 20 server starts of 1,000 each (a clean stop and start between): 0.013, valid. The level is the server start's:
  per-start p50s spread about 1.9% (sd) inside a run. Fix: vacuum_noop runs 20 starts x (500 warm-up + 1,000 timed).
- bulk_delete_warm, t10-final-6: invalid before any noise could be read: 8 of 1,480 repetitions (both sides, in smoke too)
  excluded 0 of their 10 deleted rows. The cluster ran autovacuum at a 1 s naptime, and each repetition's CREATE and DROP made
  the catalogs worth analyzing every second (39 automatic analyzes in one 30 s run); an analyze's snapshot open across the
  DELETE leaves the timed VACUUM nothing it may remove, so its index cleanup sees no dead rows (and is faster: a timing that
  isn't the path). Fix: writepath.sh runs release_paths with autovacuum off (no release path times or needs it; copy keeps it).
- static, t10-final-6: A/A invalid (warm p50 0.045, p99 0.049; fresh p50 0.053, p99 0.051). Whole runs shift: in head-3-head all
  eight readers' p50s sat at 324-346 us against 290-300 in the runs around it; in aa-2-head the fresh readers all sat 5% low.
- the machine: mediaanalysisd (100% of a core for a minute at a time), photolibraryd (99.9%), mds_stores (61%) and
  signpost_reporter (60-88%) run while the user is away; a bulk_delete_warm probe run under one read p50 +35% for its whole run.
- pending_flush_overflow, t10-final-7: PASS at n2, no cost (n 10, m 1.0029, U 1.0099, Lo 0.9950; A/A 0.0143). n1 asked for n2:
  pair 3's HEAD run flushed in 287.9 ms against 268.5. Each run's flushes take about 265 ms.
- vacuum_noop, t10-final-7 (20 starts of 1,000): A/A invalid, 0.0219 (head q's 0.9776 0.9824 1.0148 0.9937 0.9966). The run p50s
  fall in two clusters, 83.8 and 85.6 us, from the per-statement distribution's two modes (about 80-82 and 85-88 us), and inside a
  run the starts sit high together or low together: the machine's state over seconds, on top of the start's own level. Probes:
  10 restarts x 2 pairs q 0.9977/1.0000; 20 restarts 0.0134; 40 starts x 2,000 timed (warm-up 500) 0.0103 (u9x-noop40, run p50s
  84.2-85.7). Fix: vacuum_noop runs 40 x 2,000 (80,000 timed, about 45 s a run) (commit 261ffc4).
- bulk_delete_warm, autovacuum off (probes): u9x-bulkav q 1.3485 1.0089 0.9984 1.0101 0.9827; u9x-bulkav2 q 1.3171 1.0145 1.0234
  1.0972 0.9757. The first run after about a minute idle read p50 +30-35% in three probes of three, while other processes used
  only 0.49 cores; vm_stat showed 15,442 page-ins in that run. A VACUUM here takes about 930 us or 1,150-1,700 us; the slow ones
  come with page-ins and decompressions (16 GB machine, compressor holding about 10.6 GB, swap 4.4 of 5 GB). At 60 repetitions
  (22 s) one slow stretch covers a run. At 180 (75 s): u9x-bulk180 q 0.9922 0.9973 1.0106 0.9855 1.0091, max 0.0145; per-slice
  p50s flat at 925-950 except one slice of one run at 1,244.6. Fix: 180 repetitions (commit 261ffc4).
- static, limiter: with eight reader threads in one Python process a client profile (u9prof-static-q10k, `sample` during the
  timed phase) found them in the GIL (take_gil, __psynch_cvwait) about 70% of samples and waiting on the server 15%. With
  queries 10,000 on threads: warm p50 0.0281, p99 0.0233, fresh p50 0.0337, p99 0.0221 (u9x-staticq10k). Fix: readers are
  spawned processes (commit 80eb58e, test_static_readers_run_in_their_own_processes RED then GREEN; the lifecycle tests
  test_static_readers_closed_before_their_run_exit_without_reading and test_a_reader_that_dies_unheard_is_an_error_not_a_hang
  RED then GREEN). p50 per query fell from 290-346 to about 116 us; qps about 50,000-58,000. A profile of the process
  version (u9prof-static-proc2): the reader in poll (waiting on the server) 75% of samples, the backend in kevent (waiting on
  its client) 60%, the rest of the backend in the scan (ranked_block, TopK push), parse and the socket. The limiter is the
  round trip: the server's work plus two wakeups per query, sixteen busy processes on ten cores.
  Probes with processes: queries 10,000 (1.2 s timed a side): warm p50 0.0226, p99 0.0571, fresh p50 0.0244, p99 0.0703
  (u9x-staticp10k). Queries 60,000: warm p50 0.0763, p99 0.1010 (u9x-staticp60k), from three disturbed runs: aa-1-base
  (corespotlightd 10.6 s, 0.73 cores) 118.5 us, aa-3-head (biomesyncd, contactsd; 0.81 cores, 368 swap-ins) 123.4, aa-4-base
  (corespotlightd 23.3 s, 1.57 cores, 66,331 page-ins) 122.3; the seven others 114.6-116.7. Static runs 60,000 a reader (commit
  80eb58e).
- the machine, per run: writepath.sh writes writepath-<cmd>-<name>.machine.json (bench.machine: other processes' CPU between ps
  snapshots before and after the client, the server's tree left out; vm_stat deltas; load, swap, free memory at each end), and
  pertask.sh runs again a run whose others averaged over 0.6 cores, up to three runs, the last kept (commit 8a79263,
  tests/test_pertask_script.py against a stub writepath.sh, RED then GREEN). Quiet runs in the probes had others at 0.22-0.4
  cores (DisplaysExt, a browser renderer, Raycast at about 0.1 each).
- a mistake of mine, and its cleanup: the first run of tests/test_pertask_script.py ran before pertask.sh took PERTASK_WRITEPATH,
  so it started real release_paths runs under campaign "c" (five A/A pairs began) until I stopped them by pid; their files are in
  logs.noindex/aside-test-campaign-c/, and no other campaign's records were touched.
- campaign t10-final-8 (harness 8a79263: everything above, plus the per-run machine report and the disturbed-run redo):
  vacuum_noop invalid, A/A 0.0234 (q 1.0035 1.0234 0.9895 1.0010 1.0010; HEAD q 0.9822 0.9960 0.9955 1.0055 0.9975). Pair 2's
  runs had fast-mode shares (VACUUMs under 82 us) of 0.50 and 0.34, each the same through all forty starts: a level held for a
  whole run across its restarts. Probe u9x-noopsess (each start's VACUUMs from a client process of its own) removed the
  per-run excess in the share (sd 0.019 against 0.016 expected from within runs) but not the p50's spread (run sd 0.65%,
  u9x-noop40 0.46%, t10-final-8 0.54%): not adopted.
  bulk_delete_warm invalid, A/A 0.0253 (q 0.9749 0.9812 1.0253 1.0063 0.9891; HEAD q 0.9769 1.0231 0.9744 0.9949 1.0096). Slow
  VACUUMs (over 1,100 us) were 29-41% of each run, against 8-26% in u9x-bulk180 an hour earlier. Each 180-repetition run has two
  WAL-triggered checkpoints (at about 35 s and 72 s; 33 segments recycled each); inside them the slow share was 0.37, outside
  0.24, and 3-34% before the first. Probe u9x-bulkpre (an untimed VACUUM (INDEX_CLEANUP OFF) before the DELETE, so the timed one
  does no first heap pass): p50 fell from about 950 to 750-765 us, and the slow mode stayed (18-27% over 900 us): it is not
  the heap's first pass or its visibility-map fork.
  static: warm p50 and p99 pass, no cost (m 0.9986 U 1.0104; m 0.9889 U 1.0092; A/A 0.0120, 0.0148); fresh p50 invalid (0.0355),
  fresh p99 needs n2 (the judge holds n2 back while any row is invalid). All eight readers move together inside a phase, and
  one-second stretches 10-20% slow appear in six fresh phases of ten and one warm. Probe u9x-staticlazy (the fresh readers'
  processes started with the warm ones, connected after): fresh p50 0.026, fresh p99 0.046: not adopted. Static now runs
  240,000 queries a reader (32 s a phase).
  flush_small stopped after its A/A set, invalid: p50 q 1.0370 1.0059 0.9883 1.0148 ...; p99 q 11.70 1.60 0.196 0.938. Each run
  has eight flushes 3-4x the p50 (about 17-20 ms against 5.3) at the same ordinals in all ten runs (328, 409, 601, 674, 780,
  849, 916, 949), and at 949 the time ranged 19 ms to 2.0 s; the p99 (the tenth largest) sits on those. No checkpoint ran
  during any flush_small run. The insert probes found stalls at fixed ordinals one per WAL segment, which stayed with
  wal_init_zero off; probe u9x-fswal pre-makes and recycles 64 WAL segments before the run to see whether these go.
- the disturbed-run check also takes page-ins: across 83 runs the median was 228 pages a second, and the runs over about 900
  were the outliers of their sets (flush_small aa-1-head 1,565 a second with p99 228 ms; static aa-1-base 1,197 with fresh p50
  +3%). pertask.sh runs again a run over QUIET_PAGEINS (800) a second.
- my process slip: probe campaign name u9x-noopsess had been used by a smoke-size probe at 11:19; the new runs overwrote its files.
- probe u9x-bulkpre stopped after five runs (pair q 1.0205, 1.0062): the pre-vacuum lowers the level, not the spread; the
  switch was removed unadopted.
- probe u9x-fswal (WRITEPATH_WAL_SEGS=64, a probe-only knob, then replaced): with 64 segments made and recycled before the
  run and no checkpoint during it, the eight fixed-ordinal slow flushes were gone in all four runs. What remained: clusters
  of 5-11 flushes at 80-434 ms within about 45 ordinals (3 s), at a different place in each run (597-642, 759-780, 441-479,
  516 and 834-876), with page-ins low (73-364 a second). p99 (the tenth largest of 1,000) read 8.1-9.5 ms in the three runs
  with five or six, 129 ms in the one with eleven. The drive took 65 s to make the 64 segments (pg_switch_wal writes out the
  rest of a segment and the next is zero-filled: about 32 MB and two fsyncs each), and dd wrote 512 MB at 118 MB/s.
- harness 0ef52d3: release_paths servers run no checkpoint but the last (min_wal_size 2GB, max_wal_size 32GB,
  checkpoint_timeout 1h) and insert and flush_small make 32 segments first (releasepaths.make_wal). flush_large writes about
  411 segments a run (6.6 GB; u9probe-flush_large-head's 13 checkpoints recycled 411) and makes none: each segment it crosses
  into is created in the run, about 0.4 a flush, on both sides alike. Cost if wrong: a change that writes more WAL pays its
  WAL writes and segment creations here but not its share of checkpoints; each run's final checkpoint line counts the
  segments the run wrote (added plus recycled), so the two sides' WAL volume stays readable from the server logs.
- harness c764ac3: page-ins in the disturbed check; c87d3af: static at 240,000 a reader.
- campaign t10-final-9 (harness 0ef52d3): vacuum_noop passed at n1, no cost (table below in the ledger). bulk_delete_warm
  stopped after five A/A runs (pair 1 read 0.9749, so the calibration was already over 0.02).
- bulk's slow VACUUMs, followed down (one pair per probe unless noted):
  - share by sixth of the run, every campaign: rises through the run (t10-final-8 0.25 -> 0.51, t10-final-9 0.14 -> 0.35,
    u9x-bulk180 0.18 -> 0.46); across 43 runs the share went with the machine's compressions a second (r +0.51), other
    processes' CPU (+0.46) and free memory at the start (-0.43); at zero compressions it still ranged 0.09-0.38.
  - u9x-bulkcat (pg_class vacuumed before each timed VACUUM, 4 runs): the rise stayed. Not pg_class's dead rows.
  - u9x-bulklog (the server's own durations): the slow mode is the server's; client minus server is 83-104 us at p20-p80.
  - u9x-bulkru (log_statement_stats): a slow VACUUM spends the same CPU as a fast one (user 650-730 us, system 290-315)
    and sleeps once: one voluntary context switch, 200-500 us idle, with the same page faults (23-25) and no block I/O.
  - u9x-bulkwait (pg_stat_activity sampled from another backend during each VACUUM): no wait event in the sleep (cpu in
    1,932 of 1,945 samples of slow VACUUMs; LWLock:WALWrite 9): an uninstrumented sleep in the kernel.
  - u9x-bulkfs (fsync on, the VACUUM's commit asynchronous, 2 pairs): the share stayed (0.23-0.47). Not the run's dirty WAL.
  - u9x-bulkheap2 (VACUUM (INDEX_CLEANUP OFF): the heap alone): p50 664-681, slow 1-11% and flat.
  - u9x-bulknopk (the primary key dropped before the timed VACUUM: heap and bitbm25): p50 733-737, slow 12-14% and flat.
    The table's btree (core's, the same on both sides) took about 200 of the 930 us and most of the slow mode.
  - u9x-bulknokey (the table made without its key, 5 pairs, no redo): 0.035, six of ten runs over the disturbance limits;
    only pair 5 had two quiet runs (1.0214). Adopted anyway for the mechanism (610a2e1): the slow mode and its rise left.
- campaign t10-final-10 bulk_delete_warm (harness 610a2e1, with redo): A/A 0.0137 (0.9903 0.9880 1.0047 0.9982 1.0137),
  n1 needs n2 (U 1.0217), n2 pass, no cost: m 0.9823 U 1.0153 Lo 0.9677; HEAD faster in 8 of 10 pairs. U lands 0.47 points
  under 1.02: the brief's rule for a verdict within about 1% of its threshold applies, so head is built a second time
  (its own crates rebuilt in target-release) and bulk_delete_warm and vacuum_noop (U 1.0085, 1.15 points under) rerun as
  t10-final-11.
- campaign t10-final-10 static: fresh p99 pair 1 read 1.0315 (tau 0.03) on its first run, aa-1-head, which began with
  117 MB free and compressed 1,145 pages a second (other CPU 0.31 cores, page-ins 267 a second: under both limits), and
  warm p99 pair 3 read 1.0262 with corespotlightd at 27 s of the run (0.59 cores, just under 0.6). The check gains the
  compressor: QUIET_COMPRESSIONS (1,000 a second; 197 runs: median 179, p90 1,868), and static reruns in t10-final-11.
- campaign t10-final-10 static stopped after its A/A set (17:03), the A/A already invalid as above.
- campaign t10-final-10 flush_small (harness 610a2e1, its WAL made first) stopped in its A/A set (17:16): p99 pair q 1.2629,
  0.9406, 1.1198; p50 pairs 0.9987, 1.0141, 1.0043. The fixed-ordinal flushes were gone; each run still had 4-9 flushes
  3x the p50 (17 ms to 1.0 s) and 10-19 over 7.5 ms, so the p99 (the tenth largest of 1,000) sits on them.
- harness dadcd32: the compressor in the disturbed check (QUIET_COMPRESSIONS, 1,000 a second); test_machine and
  test_pertask_script watched failing first; suite 331 passed, 19 skipped; gate-wp's pertask.sh installed by copy and mv,
  the five live scripts byte-equal.
- head's second build (b6910c5, its own crates cleaned and rebuilt in target-release, dependencies kept): sha256
  348ad630... against the first build's b0c4a3e7... The two builds of one commit differ by digest; pg-head now holds the
  second, and t10-final-11 runs on it.
- flush_small's slow flushes, followed (one pair per probe, t9 against itself; probe knobs in a scratch copy, removed after):
  - u9x-fsint (the cluster in the scratchpad on the internal disk: WRITEPATH_DATA_ROOT, a probe-only knob): no flush 3x the
    p50 in four runs, but 8-17 over 7.5 ms (8-15 ms against 5.1-5.2), p99 7.3-10.8 ms. The external drive adds the big
    stalls; the 1-2% of slow flushes are not the drive's.
  - the slow ones share no ordinal and no size: by growth (7-27 blocks a flush) each group's median rises smoothly (4.4 to
    5.9 ms) and the slow ones fall in every group; their evidence (6 pages, one segment, none left pending) is the fast ones'.
  - u9x-fsintgc (the client's garbage collector off inside each timed statement): 10-27 over 7.5 ms, p99 7.5-9.7. Not the
    client's collector; reverted.
  - u9x-fsstats (log_min_duration_statement 0 and log_statement_stats on the timed connection, internal disk): a slow flush
    (over 7.5 ms; 31 and 18 of about 1,000) has the fast ones' user CPU within 15% but three times their system CPU (925 us
    against 296), 3-4 ms idle against 53 us, and 7-8 voluntary context switches against 0.5, with no block I/O and no major
    fault. Of the timed connection's idle stalls over 1 ms, 20-29 fell in its flushes (5.3 s of statements) and 0-2 in
    its 9,000 single-row INSERTs (0.24 s): the flush's own work sleeps, not the connection.
  - across 32 flush_small runs the count over 7.5 ms went with the machine's compressions a second (r +0.64) and
    page-ins (+0.53), not other processes' CPU (+0.34); quiet runs (100-300 compressions a second) still had 10-15.
  - next: fs_sample.sh (u9x-fssample) samples the backends' stacks at 1 ms through one pair, after t10-final-11's static,
    to see what a slow flush sleeps in (a write, a lock, or a page fault in a buffer it touches first).
  - u9x-fssample (fs_sample.sh: one pair, t9, both client backends sampled by /usr/bin/sample at 1 ms for 70 s; sampling
    slowed the flushes, p50 6.1-6.6 ms, so only where time goes is read from it, sample_tops.py and sample_self.py): in the
    flush (pending::flush_all, 4.0-4.2 s of samples a run) the largest leaf is pwrite, 695-902 samples (0.7-0.9 ms a flush),
    mostly XLogWrite under the publication's own XLogFlush (cache::flush_wal) and the rest the file's zero-extension
    (mdzeroextend); the cache file's open, write and rename take 0.1-0.25 ms a flush. Outside the flush the commit's
    XLogWrite took 3.7-6.3 s of each run's 70 s: WAL written with fsync off still waits on the page cache here (the
    recycled segments were made a minute earlier, and with 100-900 MB free their clean pages go first). A slow flush's 3-4
    ms of sleep in 7-8 switches fits waits in those writes; both sides alike. Not fixed: no setting of the harness's keeps
    the run's WAL and the index's new blocks resident on this machine (the cluster on the internal disk left 1-2% slow).
- campaign t10-final-11 (harness dadcd32, head's second build): bulk_delete_warm stopped after its A/A set: q 1.0082 0.9982
  1.0138 1.0273 0.9882, calibration 0.0273 over tau 0.02 (pair 4's two runs both under every disturbance limit: other CPU
  0.32-0.36 cores, page-ins 378-405 a second, compressions 252-559); 10 tries were set aside as disturbed and 2 runs kept after three disturbed tries, over its 12 runs
  (corespotlightd at 28 s a run, TGOnDeviceInferenceProviderService, mobileassetd). vacuum_noop stopped in its first run
  (18:06) when three background codex reviewers began (the controller's note: an hour, efficiency cores); static not run.
  The order changed (chain14.sh): what needs no quiet machine in that hour (the non-core smoke, the sampling probe), then
  t10-final-12 vacuum_noop, static and bulk_delete_warm once no codex process runs (or 19:40), then flush_small, then
  flush_large.
- smoke u9smk2 (non-core, smoke sizes, HEAD then t9): valid on both sides: bulk_delete_cold, flush_concurrent,
  flush_fragmented, rr_empty, rr_fragmented, rr_pressure, vacuum_merge, vacuum_reclaim, vacuum_recycle; HEAD only (no
  pg-base): rr_on_empty and rr_on_pressure invalid (a writer merged nothing: merges [3, 0, 1, 2] and [1, 2, 0, 0]; no
  publication wait seen for three writers each), merge_on invalid by size (12 not-merged observations, 20 needed);
  cold_race valid on t9, invalid on HEAD (4 of 5 cold starts showed VACUUM and a query building one file at once);
  fragmented_in_flight invalid on both (3 and 0 abandoned claims of 8: the cancel landed after the flush; as invalid at
  smoke size on 2026-12-18, harness before this unit); recovered_repair failed on both: the cancel landed after the
  flush's swap and the truncation cut its published page (index_info: could not read block 1188).
- harness 110501a: _cancel_claims gives no truncation base when the cancelled statement's generation moved, so
  recovered_repair truncates nothing and tries again (test_a_cancel_after_the_publication_leaves_no_truncation_base,
  watched failing first; suite 332 passed, 19 skipped). Smoke u9smk3: recovered_repair valid on both sides (3 reps, gaps
  45-46 pages against meta.blocks on HEAD, the file's length on t9).
- the reviewers ended at 18:29 and chain14 started t10-final-12: vacuum_noop's A/A read 0.9911 1.0244 1.0060 0.9794 0.9862
  (0.0244 over tau 0.02) with 79-150 MB free, compressions 1,000-3,500 a second and softwareupdated running; stopped in
  n1 (18:39), since n1 cannot make an invalid calibration valid. The order then put flush_small first (no verdict yet on
  any build) ahead of static, bulk_delete_warm and flush_large (chain15.sh). t10-final-12 flush_small stopped in its A/A
  set (18:47): another session's python (dictstats.py over a lindera dictionary in bitbm25-fixes, one core, started
  18:39) disturbed all three tries of aa-1-base and aa-2-base. chain16.sh waits for that process to end, then runs
  t10-final-13 flush_small, static, bulk_delete_warm and flush_large.
- campaign t10-final-13 (harness 110501a, head's second build), from 18:48:
  - flush_small: p50 pass at n1, no cost (m 0.9942 U 1.0014 Lo 0.9674, A/A 0.0067); p99 invalid (A/A 0.5827): 6-26
    flushes over 7.5 ms a run, p99 7.1-148 ms across the 20 runs. Recorded as not measurable here (the controller's
    ruling at 18:55: a group this machine cannot calibrate goes to the gates on a dedicated machine, never as a pass).
  - static: pass at n1 on all four rows, no cost (warm p50 m 0.9968 U 1.0040, A/A 0.0083; warm p99 m 0.9967 U 0.9986,
    0.0134; fresh p50 m 0.9975 U 1.0054, 0.0149; fresh p99 m 1.0045 U 1.0120, 0.0098). The machine was quieter from about
    19:40 (no foreign job; corespotlightd and mediaanalysisd still set some runs aside).
  - bulk_delete_warm: A/A 1.0090 1.0247 1.0394 1.0033 0.9822 (0.0394 over tau), stopped in n1 (20:36); 14 of 21 tries
    disturbed (3 of the 10 runs kept after three disturbed tries), most by compressions and page-ins with other CPU under
    0.6 cores. With t10-final-11's 0.0273,
    the second build's rerun is not measurable here; the first build's pass (t10-final-10) stands unconfirmed.
  - flush_large: started 20:36; two tries of aa-1-head (t9), each about 10.5 minutes and each set aside for the
    compressor (1,548 and 1,571 pages a second): p50 85.0 and 84.7 ms (0.9969), p99 456 and 1,293 ms (2.83 times), max
    3.4 and 4.6 s, 30-35 flushes over twice the median. Stopped at 21:00 as not measurable here (a campaign would take
    about 3.5 hours with no reruns, and its p99 cannot calibrate); bench.lock released, no cluster left.
- end (21:00): chain16 stopped, sampler 51662 stopped. The chain scripts (chain.sh, chain14-16.sh) are copied here from
  the scratchpad. Ledger: bitbm25-wp progress.md, `Task 10 U9:` lines; Task 10 is not complete (flush_small p99 and
  flush_large not measurable here; vacuum_noop and bulk_delete_warm pass on the first build only).
