# Task 10 fix round 1c, harness side: R18's accounting, and free runs on release

Goal: build the write-path plan's R18 accounting in the gates' harness, so a gate run's segment counts reconcile exactly with an independent census and fail closed on any gap. Also let release records show fragmentation through `index_info`'s free-run count.

## Where

- Harness: /Volumes/ExternalData/exp/osb-wp, branch wp-bench, head 6f3c564 (fix 1b's last commit, pushed). Commit here. Do not push, merge, rebase, amend or squash. The controller pushes.
- Plan: revision 13, saved read-only at /private/tmp/claude-501/s/875142368987/scratchpad/wp-plan-r13.md (from branch specs-wave34 of /Volumes/ExternalData/repos/bitbm25). R18 is at lines 2674–2770. Also read 280, 303, 3748–3750, 4784–4851 (`accounting()`'s signature and what writes.py records), 4972–4994 (`test_accounting_identity`), 5746 (Task 10's osb item for writes.py) and 5894.
- What exists: fix 1b's ledger at .superpowers/sdd/t10-fix1b/progress.md, with its name-by-name test mapping table (about lines 50–90; `accounting_negative_controls` partial, `accounting_refused_merge_replay` missing). The engine ledger at /Volumes/ExternalData/exp/bitbm25-wp/.superpowers/sdd/2026-12-14-write-path/progress.md, lines 711 (item 1: the trace line format with `table=`, `kind=validate`, the `-end` fields and anchors) and 781 (ruling: t/052 holds a Perl copy of the accounting; osb's `accounting()` stays the gates' harness). Read the trace producer in /Volumes/ExternalData/exp/bitbm25-wp/pg/src/maintenance.rs and the swap lines (`refused=`, `phase=end`) for the exact line formats. Read that tree only: another agent (fix 1) owns it.
- Your ledger: .superpowers/sdd/t10-fix1c/progress.md here. Commit it. Record rulings as `Ruling: <what> — <why> — <cost if wrong>`.

## Items

### 1. `accounting()` per R18 (bench/writes.py)

Rewrite `accounting()` to the plan's R18: anchored operations; every generation replayed; every sample matched; the census read at PostgreSQL's completion boundary and exact per table; operations keyed by table and op; an interval with a late abort judged ambiguous (invalid, rerun), not failed. Parse the line formats the engine emits at piece-wp's head, including `table=`, `kind=validate`, `refused=1` swaps and the `-end` fields.

### 2. The plan's controls, in tests/test_writes.py

Write every control R18 names (plan 2754–2770) first, and watch the negatives fail against the current code where they can:
- Negatives that must fail: an empty trace with generation 10 → 11 and segments 2 → 3; an empty trace with no census; an unmatched sample; a missing anchor line; one op id on two tables; an op printed in any other form (`3/17`, hex, negative, or a swap line's op differing from its maintenance lines'); C9's history (a committed zero-swap VACUUM removed from the trace, one traced abort before `cleanup-end`, Δcensus = 1); a table with two tracked indexes whose VACUUM traced only one.
- Ambiguity control, which must come out ambiguous: one traced abort after `cleanup-end`.
- Positives that must pass: one VACUUM of a table with two bitbm25 indexes (two index operations, one op id, Δcensus = 1); a VACUUM from 2 segments to 3 while a concurrent INSERT adds one.
- `accounting_refused_merge_replay`: a refused swap (`refused=1`) replays as no change.
- Use the plan's test names where it gives them, and update fix 1b's mapping table rows these close.

Use real trace lines captured from the engine where you can: the engine's own tests log them (maintenance_tests, insert_merge_trace_tests), and t/052 parses them. Name each fixture's source.

### 3. Free runs on release (finding 17)

Fix 1 is adding `metapage.free_runs` (the free set's run count) to `bitbm25.index_info`, beside `metapage.blocks`. Read it on release builds in bench/releasepaths.py for the fragmented cases. Keep the measure twin, and check that the twin agrees with the release reading where both exist. Until fix 1's column lands, test with recorded fixtures that carry the field. A head build without the field must be refused by name, as fix 1b did for `blocks`.

### 4. gates/gate-wp/README.md

Fix 1b found that it never had a live copy in /Volumes/ExternalData/exp/gate-wp. Check that the live folder's other tracked files still match the tracked copies, then copy the README there.

## Constraints

- Write each test first and watch it fail.
- Run the harness suite (tests/) offline. If uv or pip would fetch anything, stop and report. No downloads or installs. The baseline is 298 passed, 19 skipped and 3 failed (test_scale part C, missing data/synthetic-500000). Keep those 3 as the only failures.
- Run no benchmark, and never take /Volumes/ExternalData/bench.lock. Run no cargo or pgrx command: this round is harness code only.
- Shell: use /bin/rm, /bin/mv, /bin/cp, /bin/ls, /bin/df. zsh errors on unmatched globs. Use python for parsing.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Close

Run the harness suite in full, and commit the ledger with its logs. Report: each item's status with commits and test names, every ruling with its cost if wrong, the suite counts, and anything R18 asks that you could not build without an engine change.
