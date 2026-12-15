# D6 on a cloud x86-64 machine (bitbm25 execution-and-scale plan, Task D6)

This folder is the brief for a cloud session. It runs the timing part of Task D6, the wave-4 gate, on a
cloud x86-64 VM instead of the laptop. The laptop could not be freed for two quiet nights.

**What the owner accepted.** The VM has 4 vCPUs and the laptop is an 8-core Apple-silicon Mac, so the
8-client and parallel rows can't stand in for the laptop's. The VM's wall-clock noise has never been
measured, and the gate's 1.005 threshold sits close to normal run-to-run noise. These results are the
data the defaults get chosen from. The session measures and reports; it chooses nothing. Setting the
defaults is the lead's job, with the owner deciding open item 5.

## Inputs

- **This repository, branch `es-bench`.** The harness: `bench.wave` (the wall-clock gate),
  `bench.scale` (the instruction gate's SQL and data), `bench.corpus` (the synthetic dataset) and
  `bench.calibrate`. Base your work branch on `es-bench`. The default branch has none of this.
- **bitbm25** (public: `https://github.com/devanshuDesai/bitbm25`). Clone it read-only. Never push to it.
  - `piece-es-d` head `3896a05a8390387073bb6d51c37ad02ed189af47`: Part D's head, the side under test.
  - `pre` = `741d7948d64603b214df9d08f9cfc60f02c2ad34` and `prev` = `348c6ffcfcb7389c6ead7439bb7f61310d0dd148`:
    G2's two baselines (lead decision 13).
  - `c2fa63d2ba7697d30366b31d5d6ecdecaa7b86b8`: wave4, the instruction gate's base.
  - `fd58fc61908be6a2bbff83ef2a96dfb39ff78955`: the base of Part A's x86 rows.
  - `origin/cloud-pilot`:
    - `docs/cloud-pilot.md` is the working recipe for this VM (below).
    - `bench/det` there has the Linux instruction counter: callgrind, `measure-linux.c`, `ab.py`.
      `3896a05` does not have it.
  - `origin/x86-count`: `docs/x86-count.md` documents Part A's four x86 rows and how they were counted.
- **`context/`**:
  - `d6-task.md` is the plan's Task D6, verbatim.
  - `es-d6-ledger.md` is what the laptop's D6 agent did. It has the A10 instruction pre-judgment
    tables (aarch64) and the list of held runs.
- **`laptop/`**: the laptop's scripts for these runs, as they are. They hard-code laptop paths and use
  laptop-only locks and pauses (`quiet.lock`, `bench.lock`, `PAUSE_F1BOT`). Use them as the
  specification of what to run (sides, modules, clients, pairs, `--side-options`) and adapt only the
  paths and the machine plumbing.
  - `d6/run.sh`: the gate, switches off or on.
  - `d6/hh.sh`: one switch, head against head.
  - `d6/install-head.sh`: the head side's install via `wave.install`.
  - `d6/a10/*`: A10's pre-judgment and per-switch attribution.
  - `gate-esd/gate.sh`, `ab.sh`, `setup.sh`: the A10 instruction gate.
  - `gate-esd/calib.sh`: the calibration.

## Set-up

Follow `docs/cloud-pilot.md` (on bitbm25's `origin/cloud-pilot`):

- **Users.** Run everything as a non-root user, since Postgres refuses root. The network proxy serves
  root only, so root prefetches (crates with `cargo fetch`, the harness's Python dependencies through
  `uv`) and the user builds offline.
- **Toolchain.** rustup's rustc 1.100.0 (0ef1bc386) and cargo-pgrx 0.20.1.
- **Packages.** The apt packages the pilot lists.
- **Postgres.** Build 18.7 from `ftp.postgresql.org` and check its sha256. Unlike the pilot, make it a
  **release build like the laptop's benchmark server**: `./configure --prefix=<dir> --with-pgport=28900
  CFLAGS='-O2 -g'`, with no `--enable-debug`, no `--enable-cassert` and no assert `CPPFLAGS`. Each
  side gets its own copy of this install, holding that side's extension, as on the laptop.
- **Build flags.**
  - If rustc 1.100.0's deny-by-default `dangerous_implicit_autorefs` trips on an older commit (the
    pilot hit it at `pg/src/scan/plan.rs`), build with `RUSTFLAGS="-C target-cpu=x86-64-v2 -A
    dangerous_implicit_autorefs"`. Record it, and change no product code.
  - Use the same flags for every side.
- **Data.**
  - `synthetic-500000` is deterministic (`bench/corpus.py`, `synthetic(n, seed=0)`). Generate it under
    `data/` the way the harness does.
  - The laptop's files hash as follows. A different parquet hash with identical rows is acceptable;
    say which you checked.
    - `corpus.parquet`: `8886519f2639ae7224b2760ee2ead234760cff4435fb7a2917f01b0db1749953`
    - `queries.jsonl`: `e2626a406fe9abbb91ad9e4d4c7d7eb4ad1a3eef46105f69a8fb98ff19f5ac7d`
- **macOS-only paths and tools.**
  - Where the harness expects macOS-only things (`/Volumes/ExternalData/...` lock paths, `sysctl
    vm.swapusage`, `memory_pressure`, `DYLD_INSERT_LIBRARIES`), prefer symlinks or created paths over
    edits.
  - Where an edit is unavoidable, make it machine plumbing only, never measurement logic. Commit it
    separately, and list it in the results.
- **Record the machine:** `lscpu`, `nproc`, memory, kernel, the toolchain, and the Postgres
  `pg_config --configure` output.

## Work, in this order

Commit and push your results to your work branch **after each numbered step**, so an ended session
loses at most one step. `bench.wave --resume <pair>` continues a stopped wall-clock run. While a
wall-clock run is going, run nothing else on the VM.

1. **The wall-clock gate, every switch off.** `bench.wave 4`, exactly as `laptop/d6/run.sh off`:
   - sides `pre`, `prev` and `head` (`3896a05`), with fresh data directories;
   - `--clients 1,4,8 --pairs 5`;
   - the six modules;
   - the seven `--side-options` for `head`.

   Report it to `bench/reports/wave-4-off-x86.md`.
2. **The same gate, every candidate default on** (`laptop/d6/run.sh on`). Report it to
   `bench/reports/wave-4-on-x86.md`.
3. **Attribution.** For each switch, run head against head as in `laptop/d6/hh.sh`, over the
   switch's own workloads and the modules of any row that fails in step 2. The switches are
   `enable_read_stream`, `enable_index_only`, `enable_join_limit_hint`, `enable_pending_reuse`,
   `enable_generic_order_pushdown` and `max_parallel_workers = -1`.
   - Start with the switches the step-2 failures point at.
   - Then continue with `enable_read_stream` and `enable_index_only`, even if nothing fails. They
     cost 1–2.5% in instructions on aarch64 (`context/es-d6-ledger.md`), so their wall-clock gain is
     the owner's open item 5.
4. **x86 instruction counts for A10**, using callgrind and `origin/cloud-pilot`'s `bench/det`.
   - The gate is `laptop/gate-esd/gate.sh judged`: the 11 judged queries ≤ 1.005, their planning
     ≤ 1.005, and REINDEX ≤ 1.03. Data comes from `bench.scale det-setup` with `max_parallel_*` 0, in
     single-user backends.
   - Run three comparisons:
     - `c2fa63d` against `3896a05` with every candidate default on (`laptop/d6/a10/install-on.sh`
       shows the patch: compiled-in defaults, restored afterwards);
     - `3896a05` as it is against the same all-on build;
     - the per-switch columns of `laptop/d6/a10/attr.sh`.
   - Use 2 pairs, not the laptop's 6: callgrind's A/A spread is ≤ 0.00005% (pilot). Repeat any row
     within 0.1% of its threshold.
5. **Part A's four x86 rows** at `3896a05` against `fd58fc6`, counted as in `docs/x86-count.md`:
   - `tin/matches`
   - `qs-const/w0^=1`
   - `tin/prefix4`
   - `qs-boost/(w0-w1)^-0.5/count`
6. **If time remains:** one calibration run on the head as a data point, per
   `laptop/gate-esd/calib.sh` and `bench.calibrate`. **Do not change any constant.** The constants
   fitted on this VM describe this VM, not the laptop.

## Out of scope here

- The pg_search and TIN columns (they need Docker and image pulls) and the write benchmark against
  pg_search.
- The fsync A/B/A/B (it measures macOS's `F_FULLFSYNC`).
- Choosing or committing the defaults, any commit to bitbm25, and the final review.
- Anything about TIN.

## Results

Write `cloud/d6-x86/RESULTS.md`:

- the machine, the toolchain and the Postgres build;
- every deviation from this brief and every plumbing edit;
- each step's start and end times, with its report path;
- a table per step:
  - wall clock: each row's ratio and verdict as `bench.wave` reports it, with the 8-client and
    parallel rows marked "4 vCPUs";
  - counts: each row's ratio against its threshold;
- per switch: its x86 instruction cost, its wall-clock gain or loss, and whether its candidate
  default passes. Leave the choice to the lead.

If you are blocked (a network host closed, a build that won't go through without a product change, a
harness step that can't be ported without touching measurement logic), stop that step. Record what
blocked it and go on to the next step. Don't improvise around it.
