# Task 10 harness fixes (Codex I3, M3, M4): ledger

Brief: brief.md here. Findings: /Volumes/ExternalData/esd-logs/write-path-t10-codex-full.md, "I3", "M3", "M4".
Base: osb-wp wp-bench a79c42d. Extension read only at bitbm25-wp piece-wp 50975e1. No benchmark, build or server ran. Logs: logs/ here.

Baseline at a79c42d: `uv run pytest -q` 334 passed, 19 skipped, 3 failed (tests/test_scale.py's three part-C tests: this worktree has no
`data/synthetic-500000/queries.jsonl`, an ignored folder the main checkout has; they import only bench.scale, which no fix touches).

- I3 (cb20f48): writepath.sh names the head's tuple as `--schedule` for a mapped base; bench.writepath keeps it apart from `--tuple` and in the
  record; reader_release collects the writers' flushing statements and waits for their minimum by the schedule, and reads its merge evidence from
  the effective tuple (HEAD's only). Test: test_pertask.py::test_the_writers_flush_p99_compares_real_w0_and_head_records makes every rr_on_empty
  record from pertask.plan's calls through writepath.sh's own arguments (WRITEPATH_DRY) and the producer on pgsim, then judges them. RED
  "A/A: pair 1 head: undersized: 0 observations, p99 needs 5" (logs/i3-red.log); GREEN 5 pairs, pass, no cost (logs/i3-green.log).
- M3 (bbc4f42): a timed writer's contention counts only its waits to publish. measure_waits' publication_waits (after a first conditional miss)
  exists on measure builds only, so rr_on_empty's writer_flush path now needs a measure twin (pertask `Path.twin`), where every measured writer's
  own publication_waits delta must be positive (readerpaths.check_twin); a release record keeps structure_waits > 0 per timed writer as a
  necessary condition, and publish_wait_ms no longer counts. Tests: test_readerpaths.py::test_a_publication_wait_counts_only_after_a_conditional_miss
  (elapsed time, a threshold wait, zero publication waits: not counted), test_pertask.py::test_the_writers_flush_path_needs_its_measured_writers_publication_waits,
  and the I3 test's producer-made twin. RED: the threshold-only writer passed, writer_flush passed with no twin (logs/m3-red.log); GREEN (logs/m3-green.log).
- M4 (ad44a00): a cancellation counts only with SQLSTATE 57014 after the monitor's own pg_cancel_backend returned true; other errors and the
  monitor's own propagate. fragmented_in_flight counts the claims standing where timing starts, after the untimed flush, records that flush's
  deltas (`untimed_flush`) and the summed deltas (`seeded_claims`), and its contract refuses a run whose untimed flush didn't publish the whole
  pending list. Tests: test_releasepaths.py::test_only_the_monitors_own_cancel_counts (a full disk, a statement timeout) and
  ::test_fragmented_in_flight_counts_the_dead_writers_claims_where_timing_starts (the whole case on pgsim, eight cancels, a pending-list record in
  one cancelled statement's delta). RED: DiskFull didn't raise; claims_before 9 for 8 dead writers (logs/m4-red.log); GREEN (logs/m4-green.log).

Suite at ad44a00: 339 passed, 19 skipped, the same 3 test_scale failures as the baseline.

Ruling: I3's schedule reaches bench.writepath from writepath.sh, where the tuple is mapped, not from pertask's plan, so a direct writepath.sh call
  runs the same workload. The judge doesn't refuse a W0 record without a schedule on the query paths (only writer_flush, as undersized). If wrong:
  a W0 record made before cb20f48 judged under its old campaign on rr_on_* query paths stops at another condition than HEAD's; rerun under a new campaign.
Ruling: the I3 test fixes every statement at 100 us (Run.timed monkeypatched, the statements still the producer's) so the verdict is the
  comparison's and not pgsim's timing noise. If wrong: it no longer shows the A/A calibration on real timings, which other tests cover.
Ruling: M3 reads publication waits on the measure twin, because the release build that times the path has no measure_waits. If wrong: the twin
  shows that the schedule makes each writer wait to publish, not that the timed release run's writers did; a release run whose writers missed the
  lock only for a threshold flush or a new jsonb path passes its own check. Exact on release needs the extension to count Waiter::Publication
  waits outside measure builds and expose them (say a publication_waits column of backend_merges). It adds one head-m@T11 run per rr_on_empty campaign.
Ruling: M4 needs no extension change for fragmented_in_flight: after the untimed flush's swap (manifest.rs swap_then publishes the released record
  and the pending list's) and with no other writer, every owner record left is a dead writer's. If wrong (a swap that leaves one of those records):
  claims_before overcounts by at most one record per kind. vacuum_reclaim and aftermath still read the summed deltas before their timed VACUUM,
  with no flush between: a pending-list record a cancelled statement made after a completed flush left free pages would count. Telling owners apart
  there needs owner kinds, which only test builds expose (testing.rs test_in_flight); smallest proposal: index_info's metapage counts records by owner
  kind (pending, released, live, ended: ReclaimInFlight's predicate, manifest.rs:547). Not changed (the brief's stop).
Ruling: 57014 alone doesn't prove the monitor's cancel (a statement timeout has it too), so M4 also requires the monitor's request to have returned
  true. recovered_repair, vacuum_reclaim and aftermath use the same helper and are stricter too.
