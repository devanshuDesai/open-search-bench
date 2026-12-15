### Task D6: The wave-4 gate, switch defaults, final review

**Files:** Modify `pg/src/scale.rs` (defaults), `pg/README.md`, open-search-bench `bench/wave.py` (the
marker assertion and `--side-options` for head-against-head runs), `bench/reports/wave-4.md`.

- [ ] **Step 1: Ask the parent before running.**
- [ ] **Step 2:** Each side's database is created fresh (`CREATE EXTENSION pg_bitbm25` from that side's
  install, R7), and the driver asserts `proparallel = 's'` on the head side's `==>` functions (or runs
  `bitbm25.parallel_markers(true)` under R36) before any parallel workload. `bench.wave 4` with sides
  `pre`, `prev` = W3, `head` = Part D's head, `--modules
  bench.functions,bench.qs_det,bench.scale`, run twice: every switch off, then every candidate default
  on (`bitbm25.enable_parallel_build` included). A failure in the second run is attributed by head-against-head runs of `wave.py` (`prev` and
  `head` both this commit, the switch off on one side, on on the other) over that switch's own
  workloads and the failed ones, one switch at a time. Defaults: `bitbm25.max_parallel_workers =
  -1` if the 8-client workloads pass with it, else 0 and the README states the trade (spec §3); each
  `enable_*` on if the judged set passes with it and its own workload gains, else off with its cost in
  the README; `background_merge` (registered off) from D3's rerun of D2's benchmark (R38), not here.
- [ ] **Step 3:** With Docker started by the user (open item 1): `--pg-search-docker` fills the
  pg_search column. `bench/reports/wave-4.md`.
- [ ] **Step 4:** Set the defaults in `scale.rs`; the instruction gates (A10's) once more at the
  defaults → ≤ 1.005, except a switch the user chose to ship on despite its instruction cost (open item
  5), whose ratio the README states beside its wall-clock gain.
- [ ] **Step 5: Final review** of the whole piece by a fresh reviewer against the spec; fix blocking
  findings; suites green on 18 and 17; commit `execution and scale D: wave-4 gate, defaults, review fixes`.

---

## Spec coverage (self-review)
