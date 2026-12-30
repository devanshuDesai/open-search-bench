# Task 10 harness fixes: I3, M3, M4 (Codex write-path review)

Goal: the write-path benchmark harness must judge only what it claims to judge. Codex found three harness defects that let a gate pass or fail for the wrong reason. Fix all three in code, each test first, so the gates on a dedicated machine measure the right workload. Do not run any benchmark group: reruns wait for the owner's go.

## Where
- Worktree: /Volumes/ExternalData/exp/osb-wp, branch wp-bench (head a79c42d). Commit there. Stage files by explicit path only; never `git add -A` or `.`. Do not push; the controller pushes.
- The extension source, read-only for you: /Volumes/ExternalData/exp/bitbm25-wp (branch piece-wp, head 50975e1). Do not edit it.
- Findings, verbatim with line references: /Volumes/ExternalData/esd-logs/write-path-t10-codex-full.md, sections "I3", "M3" and "M4" (lines 36–43 and 60–75). Read them first.
- Ledger: .superpowers/sdd/t10-harness/progress.md in the worktree. One line per finding when done, plus a `Ruling:` line for each deviation (what you decided, why, what it costs if wrong).

## Constraints
- No cargo builds, no Postgres servers, no benchmark runs, no downloads or installs. The tests are pytest: run the suite with `uv run pytest -q` from the worktree root (U9's last run: 332 passed, 19 skipped). Spawn no helpers that run code.
- Test first: for each finding write the test, run it, watch it fail for the reason the finding names, then fix and watch it pass. Record each RED and GREEN result.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never write personal email addresses or home-directory paths into files or commits.
- Use /bin/rm, /bin/mv, /bin/cp, /bin/ls (ls is aliased).

## The fixes
1. **I3: the W0 writer-p99 comparison has no samples.** Follow Codex's fix: pass the intended schedule separately from the effective (merge on/off) tuple. Collect the same flushing statements and wait for the minimum on both sides of `rr_on_empty`, W0's A/A included. Keep the merge evidence HEAD-only. Add a test that feeds real producer output from a stubbed W0 schedule and a stubbed HEAD schedule through the pair judge. The existing hand-fed test (tests/test_pertask.py around 329–351) and tests/test_readerpaths.py:25–29 must not both pass while the real path gives zero samples.
2. **M3: a writer can pass the contention check without waiting to publish.** The measure build already counts publication waits only after a first conditional miss: `bitbm25.measure_waits()` returns `publication_waits` and `publication_us` per backend, cumulative (pg/src/measure.rs:1093; the count happens in `structure_lock_polling`, pg/src/page/manifest.rs, where a lock taken at once is no wait). Require a positive `publication_waits` delta on each measured writer's own connection, instead of `publish_wait_ms OR structure_waits`. Add the negative case Codex names: positive elapsed time, a threshold wait, zero publication waits → not counted.
3. **M4: the abandoned-claim fixture accepts unrelated errors and an earlier count.** Require the cancellation SQLSTATE (57014) and a successful cancel request from the monitor. Let other exceptions propagate. Count abandoned owners apart from pending and released owners, at the real start of timing, after the untimed flush. Extend tests/test_releasepaths.py (around 336) with a non-cancel error and a pending owner that disappears in the flush. If telling abandoned owners from the others needs information the extension doesn't expose, stop before changing the extension and report the smallest proposal.

## Done means
- Three findings fixed, each with a test you watched fail first and then pass.
- `uv run pytest -q` passes in full; report the counts and any failure by name.
- The ledger lines are written and committed.
- Report: the commits, RED and GREEN per finding, the suite result, your rulings, and anything left for the gates.
