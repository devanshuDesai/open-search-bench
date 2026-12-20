# Task 10 fix round 1b, harness side (osb-wp) and the W0m observer

Goal: close the Task 10 review's harness findings, so that U9's speed decisions and the later gates measure the path they claim, with the right settings, and refuse anything else.

## Where

- Harness: /Volumes/ExternalData/exp/osb-wp, branch wp-bench, head 6b4ef87. Commit here.
- W0m engine: /Volumes/ExternalData/exp/bitbm25-w0m, branch piece-wp-w0m, head 69b3852. Commit there for item 2 only.
- Do not push, merge, rebase, amend or squash in either. The controller pushes.
- Review: /Volumes/ExternalData/esd-logs/write-path-t10-review.md. Read it in full first. IDs below (I2, M4, M6, M7) are its IDs. Must-resolve findings 1–21: /Volumes/ExternalData/esd-logs/t10-rev13-recheck.md.
- Plan: revision 13 in branch specs-wave34 of /Volumes/ExternalData/repos/bitbm25 (Task 10 at plan lines 5606–7339). Read the ledger at /Volumes/ExternalData/exp/bitbm25-wp/.superpowers/sdd/2026-12-14-write-path/progress.md, but never write it: another agent (fix 1, pg side) owns that file and that worktree. Keep your ledger at .superpowers/sdd/t10-fix1b/progress.md here and commit it. Record rulings as `Ruling: <what> — <why> — <cost if wrong>`.

## Items

### 1. I2: a merge-on path can run with merge off and pass (finding 14)

gates/gate-wp/pertask.sh:21 gives every group one `TUPLE=off,off,off,4` default. bench/pertask.py:278–290 checks that t9 and W0 pairs match, but never that HEAD's record for a merge-on path (for example `rr_on_pressure`) ran with merge on. Give each path its own tuple. Refuse a HEAD record for a merge-on path unless its tuple has the switch on. Write the test first: a merge-off HEAD record on a merge-on path is refused.

### 2. M4: finding 8's W0m half (ruling 751, rejected by the review)

piece-wp-w0m writes build-directory `.seg` files through plain File and BufWriter calls, which the scratch observer never sees. piece-wp's half is closed (pg/src/scratch_server.rs:1–28, :63–81 in /Volumes/ExternalData/exp/bitbm25-wp). Give the W0m engine the same observer, or instrument its build-directory files, so U9's scratch-byte comparison against W0m is true. Test it the way piece-wp's half is tested. W0m is a measurement build: keep its timed paths unchanged except for the observer, which compiles only into its measure build, as on piece-wp.

### 3. M6: path evidence weaker than findings 12, 16, 17, 18 and 19 ask

- 12: bench/readerpaths.py:201–205, :236–246 checks the path, not the claim's identity or total size. pg/src/page/alloc.rs:407 extends inside the hold only up to 64 pages, so a merge-off run whose flush claims exceed 64 pages validates against another path. Record each claim's identity and size, and require the path's hold shape.
- 16: bench/releasepaths.py:755–803, :280–291 measures the gap against file length, not `meta.blocks`. Fix 1 appends `blocks bigint` to `bitbm25.index_info` (the last column). Judge against it. Until fix 1 lands, test with recorded fixtures that carry the column.
- 17: bench/releasepaths.py:188–344. The fragmented case's `free_runs` is None on release (:327). Read free runs on release builds, tell recycle from reclaim, count in-flight claims directly instead of claims−1 (:674), and run the measure twin named at bench/pertask.py:94–111.
- 18: bench/readerpaths.py:162 accepts `publish_wait_ms` or `structure_waits` from any writer. Require them from the writer whose publication is measured.
- 19: bench/releasepaths.py:886–946, :294–304 takes overlap as the only race evidence (min_raced 0.9). Require the race's own marker: both claims in flight at one swap.

### 4. M7: observer placement and leftovers

- bench/releasepaths.py:454 and :860 call `snap()` and `index_info` in the timed writer's session, which maps the inputs and warms the timed merge. Observe from another session.
- 13: no producer emits `run_id` or `merge_counters`, and the vacuum row reads `backend_merges` (bench/writepath.py:609–612), which is not in CEILING_RUNS. Emit them or drop the readers.
- 15: bench/pertask.py:309 runs the A/A check on about 4,000 ordinals while the comparison uses about 1,000 (:284–288). Match the counts.
- W0m has no `measure_extension_windows` (bench/tuples.py:948–952). Its rows must say so instead of reading zero.

### 5. Harness against piece-wp's head (U9's resume point)

- `OBSERVERS` must match `measure_scratch_server(reset)`, which now returns (live, peak).
- tuples.py `HEAD_ONLY` lists `measure_publication_gate`, which is a setting, not an observer. Fix the list.
- Check every test-name mapping in the harness against piece-wp's test names at /Volumes/ExternalData/exp/bitbm25-wp (read-only).

## Constraints

- Write each test first and watch it fail.
- Run the harness's own test suite (tests/) offline. If uv or pip would fetch anything, stop and report: no downloads or installs.
- Any cargo or pgrx command, tests included, goes through `/usr/bin/lockf -k /Volumes/ExternalData/exp/bitbm25-wp/.superpowers/sdd/2026-12-14-write-path/build.lock <cmd>`, with redirects inside the locked command. Other agents share this lock. Under the lock you may use the CHECK ports 29717 and 29718. Leave ports 5432, 28900, 29317, 29318, 28818 and 29891 alone.
- Environment for builds: PATH starts with /Volumes/ExternalData/XDG/rustup/toolchains/stable-aarch64-apple-darwin/bin; CARGO_HOME=/Volumes/ExternalData/XDG/cargo; RUSTUP_HOME=/Volumes/ExternalData/XDG/rustup; `BINDGEN_EXTRA_CLANG_ARGS="-isysroot /Library/Developer/CommandLineTools/SDKs/MacOSX27.2.sdk"`. Read the W0m worktree's ledger or README for its PGRX_HOME.
- Never take `/Volumes/ExternalData/bench.lock`, and run no benchmark: this round is code and tests only.
- Shell: use /bin/rm, /bin/mv, /bin/cp, /bin/ls, /bin/df. zsh errors on unmatched globs. Use python for parsing. Start nothing new with under 8 GB free on `/`.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Close

Run the harness suite in full, and the W0m engine's tests and pg checks that cover item 2. Commit your ledger with the logs. Report: each item's status with commits and test names, every ruling with its cost if wrong, and the suite counts.
