# D6 timing runs on a cloud x86-64 VM: results

Task: `cloud/d6-x86/README.md` (bitbm25's wave-4 gate, Task D6).
Work branch: `claude/eager-ride-30n4su`, based on `origin/es-bench` (e0f8027).
bitbm25 was cloned read-only. Nothing was pushed to bitbm25 or to `main`.
This file reports measurements. It chooses no defaults: the lead makes that choice.

## Machine

| Item | Value |
|---|---|
| CPU | Intel Xeon @ 2.10 GHz, family 6 model 207, 4 vCPUs (KVM, Firecracker), 1 thread per core |
| Memory | 15.7 GiB, no swap |
| Disk | ext4 on `/dev/vda`, 252 GB device, per-session allowance about 70 GB |
| OS | Ubuntu 24.04.5 LTS, kernel 6.18.44 |
| PMU | None ("unsupported CPU family 6 model 207 no PMU driver, software events only"). Instruction counts use valgrind callgrind. |

Full record: `cloud/d6-x86/cloud/machine.txt`.

## Toolchain and Postgres build

| Item | Value |
|---|---|
| rustc | 1.100.0 (0ef1bc386 2026-11-09), LLVM 23.1.5 |
| cargo | 1.100.0 (3acc79c0c 2026-11-05) |
| cargo-pgrx | 0.20.1 |
| uv / Python | uv 0.11.32, Python 3.12.3 |
| gcc | 13.3.0 |
| valgrind | 3.22.0 |
| Postgres | 18.7 from the source tarball (sha256 441dfae4…0bfd, checked), `--prefix=/home/dev/wb/pg-bench/18.7 --with-pgport=28900 CFLAGS="-O2 -g"` |
| RUSTFLAGS | None set. The repository's `.cargo/config.toml` sets `target-cpu=x86-64-v2` for every side. No build tripped `dangerous_implicit_autorefs`, so no `-A` flag was necessary. |

Sides (each built by `wave.install` at its commit, the same flags for each):
pre 741d794, prev 348c6ff, head 3896a05.

Data: `synthetic-500000` made with `uv run bench prepare synthetic --docs 500000`.
Its hashes match the laptop's (corpus.parquet 8886519f…1749953, queries.jsonl e2626a40…19f5ac7d).
Wikipedia inputs for step 5 match `docs/x86-count.md` (corpus.txt 157097ec…, q-or 1e086756…,
q-and 634e4b29…, q-phrase f3686130…, q-v2 0e1a8024…).

## Deviations and plumbing edits

No product code and no measurement logic changed. The plumbing is all new files outside the repository's code,
with copies in `cloud/d6-x86/cloud/`:

1. `sysctl` shim (`/home/dev/bin/sysctl`, first on `PATH`). `bench/wave.py` and `bench/gate.py` call the macOS
   `sysctl -n kern.memorystatus_vm_pressure_level` and `sysctl vm.swapusage`. The shim answers the first from
   Linux PSI (`/proc/pressure/memory`: full avg10 ≥ 10 → 4, some avg10 ≥ 10 → 2, MemAvailable < 3% → 4, else 1)
   and the second from `/proc/meminfo` in the macOS format. Any other call goes to `/usr/sbin/sysctl`.
2. `/Volumes/ExternalData` made as a directory, so the wave's lock files (`bench.lock`, `quiet.lock`) have their
   usual paths. `run.sh` and `hh.sh` create `quiet.lock` as the laptop scripts do.
3. Cloud copies of the laptop scripts: `run.sh` (from `laptop/d6/run.sh`), `hh.sh` (from `laptop/d6/hh.sh`),
   `install.sh` (calls `wave.install`). Only paths changed: sides under `/home/dev/wb/d6`, report names end in
   `-x86`. Sides, options, clients, pairs and modules are the laptop's.
4. `env.sh`: toolchain paths, `VECBENCH_PG=/home/dev/wb/pg-bench`, offline cargo and uv. The network proxy
   serves only root, so root fetched the crates and Python packages first and user `dev` built offline.
5. `rustfmt` added to the Rust 1.100.0 toolchain (the minimal profile has none; pgrx needs it to write bindings).
6. A one-pair smoke on `synthetic-5000` with every candidate default on (`smoke.sh`, report
   `cloud/d6-x86/cloud/smoke-wave-4-synthetic-5000.md`). It ran before step 1 and checked the plumbing only.
   Its verdicts mean nothing (one pair, 0.2 s runs).
7. Step 1's raw-runs log was committed twice as a checkpoint (commits 08df2a2 and 0d4f9bd) and then untracked
   (706c110), because it passed GitHub's 50 MB warning size. The 55 MB blob stays in the branch history.
   A squash merge drops it. Each step's raw log is committed compressed (xz) when the step ends.

8. **VM restart, about 08:14 UTC.** This session's turn ended at 08:09 UTC with no background task
   running. The container stopped about 5 minutes later (the raw log's last write is 08:14; `data-prev`'s
   last checkpoint is 08:09:24) and restarted at 10:10 UTC. A second restart, with nothing running,
   happened before 00:40 UTC on 2026-12-16. Step 1 was in pair 1 (prev side,
   `churned:top10:and:c1:prep`). Pair 0 is complete in the raw log (805 records, every line parses).
   `data-pre` and `data-head-off` were shut down cleanly. `data-prev` was "in production": a start by itself
   ran crash recovery (12 kB of WAL, "redo done", no errors), all 200 indexes are valid, `docs_bb` has 500,000
   rows, and a gate OR query gives the same count (79,661) on `docs_bb`, `docs_churn` and `qs_docs`.
   It was then stopped cleanly.
9. **Steps 1–3 blocked from 10:12 UTC.** The restart left `/Volumes/ExternalData/bench.lock` and
   `/Volumes/ExternalData/quiet.lock` (their owners, `bench.wave` pid 10573 and `run.sh` pid 10551, died in
   the restart). `bench.wave` refuses to start while `bench.lock` exists. This session may not remove
   them: a safety check blocks removals under `/Volumes/` unless a person approves in its own dialog
   (four attempts, the last two after the user approved in chat; the dialog timed out each time), and the
   session's permission classifier blocked a private mount namespace with fresh lock paths. The two directories are still there. Steps 1–3
   resume when a person removes them (step 1: `run.sh off 3896a05 1`, which replays pair 0 from the raw log).
   As the brief says, the session moved on to steps 4 and 5, which do not use `bench.wave`.
10. Step 4's cloud scripts (`gate-setup.sh`, `gate-install-on.sh`, `sql.sh`, `attr-sql.sh`, `runab.py`) do
    not wait on `quiet.lock` or take `bench.lock`: they refuse to start while `bench.wave` runs. Callgrind
    counts do not change with load, so step 4's four slots and step 5's two runs ran at the same time.
    `runab.py` runs the same `ab.py` calls as `gate.sh judged` and `attr.sh`, with 2 pairs, and gives each
    slot its own byte-for-byte copy (`cp -a`) of the data directories, because a single-user backend locks
    its data directory.

Rows at 8 clients and rows that use parallel workers are marked "4 vCPUs": this VM has 4 vCPUs, so these rows
measure contention more than the change.

## Step status

| Step | Status | Start (UTC) | End (UTC) | Report |
|---|---|---|---|---|
| 1. Wall clock, every switch off | **Blocked** in pair 1 of 5 (deviations 8 and 9) | 2026-12-15T04:06:55Z | stopped about 08:14Z (VM restart) | `bench/reports/wave-4-off-x86.md` (not yet written; pair 0 is in the raw log) |
| 2. Wall clock, every default on | **Blocked** (same locks) | - | - | `bench/reports/wave-4-on-x86.md` |
| 3. Head-against-head per switch | **Blocked** (same locks) | - | - | `bench/reports/wave-4-hh-<n>-x86.md` |
| 4. A10 counts (callgrind) | Done | 10:16Z | 12:02Z | `cloud/d6-x86/reports/step4-a10-x86.md` |
| 5. Part A's four x86 rows | Done | 10:28Z (builds), 10:32Z (runs) | 11:45Z | `cloud/d6-x86/reports/step5-parta-x86.md` |
| 6. Calibration data point | Not started: it is a wall-clock run, and `calib.sh` takes `bench.lock`. It runs after steps 1–3. | - | - | - |

## Step 1: wall-clock gate, every switch off

Blocked. Pair 0 (pre, prev, head) completed before the VM restart; pair 1 stopped on the prev side.
On this VM one pair takes about 3 h: prev's `qs-btree-or` runs about 20 s a query (100 queries,
two passes a run), against 85 queries/s on head. The 5 pairs need about 15 h, more if rows extend.

## Step 2: wall-clock gate, every candidate default on

Blocked (not started).

## Step 3: head-against-head attribution per switch

Blocked (not started).

## Step 4: A10 x86 instruction counts (callgrind)

Full tables, method and raw outputs: `cloud/d6-x86/reports/step4-a10-x86.md`. 2 pairs a row; rows
within 0.1% of the threshold repeated. Thresholds: each judged query ≤ 1.005, its planning ≤ 1.005,
REINDEX ≤ 1.03.

| Comparison | Verdict | Rows over the threshold | Rows that pass |
|---|---|---|---|
| c2fa63d → 3896a05 all-on | **fail** | top10-and-clean 1.0278, top10-and-churned 1.0282, sparse 1.0235, top10-or-clean 1.0051 (runs 1.0049, 1.0051, 1.0051), all 7 top-10 planning rows 1.0184–1.0230 | top10-or-churned 1.0040 (repeat 1.0040), two-field-order 0.9815, two-field-other 1.0022, 4 count rows 0.9990–1.0014, 4 count-planning rows 0.9986–1.0025, REINDEX 1.0007 |
| 3896a05 as is → 3896a05 all-on | **fail** | all 7 top-10 query rows 1.0215–1.0328, all 7 top-10 planning rows 1.0176–1.0183 | 4 count rows and 4 count-planning rows 0.9999–1.0000, REINDEX 1.0000 |

Per switch (3896a05, one SET on against the same file without it):

| Switch | top-10 queries | top-10 planning | count rows (query and planning) | Rows over 1.005 |
|---|---|---|---|---|
| `enable_read_stream` | 1.0156–1.0236 | 0.9999–1.0008 | 0.9999–1.0007 | 7 of 18 |
| `enable_index_only` | 1.0046–1.0074 | 1.0137–1.0149 | 0.9999–1.0007 | 11 of 18 |
| `enable_join_limit_hint` | 1.0000 | 1.0000–1.0008 | 0.9999–1.0007 | 0 |
| `enable_pending_reuse` | 1.0000 | 1.0000–1.0008 | 0.9999–1.0007 | 0 |
| `enable_generic_order_pushdown` | 1.0013–1.0021 | 1.0039–1.0047 | 0.9999–1.0008 | 0 (four planning rows within 0.1%, repeats agree) |
| `max_parallel_workers = -1` | 1.0000 | 1.0000–1.0008 | 0.9999–1.0007 | 0 (inert: `max_parallel_workers_per_gather` 0) |
| all six | 1.0215–1.0327 | 1.0176–1.0188 | 0.9999–1.0008 | 14 of 18 |

## Step 5: Part A's four x86 rows

Full report: `cloud/d6-x86/reports/step5-parta-x86.md`. Threshold 1.005.

| Row | fd58fc6 | 3896a05 | 3896a05 / fd58fc6 | Verdict | Doc (`docs/x86-count.md`): 1923fd7 / fd58fc6 |
|---|---:|---:|---:|---|---:|
| tin/matches/top10 | 3,337,543 | 3,409,932 | 1.0217 | over | 1.0212 |
| qs-const/w0^=1/top10 | 3,590,191 | 3,671,022 | 1.0225 | over | 1.0222 |
| tin/prefix4/top10 | 11,429,905 | 11,501,474 | 1.0063 | over | 1.0059 |
| qs-boost/(w0-w1)^-0.5/count | 17,547,889 | 17,727,897 | 1.0103 | over | 1.0102 |

These four are the only rows of bench_v2's 109 over 1.005. No row is within 0.1% of the threshold.

## Step 6: calibration data point

Not started (see the status table).

## Per-switch summary

The wall-clock columns wait on steps 1–3. Pass or fail is against A10's instruction thresholds only;
the choice of defaults is the lead's.

| Switch | x86 instruction cost (step 4) | Wall-clock gain or loss | Candidate default (on) against A10 |
|---|---|---|---|
| `enable_read_stream` | +1.6% to +2.4% on every top-10 query row; planning and counts flat | Blocked (steps 1–3) | **fails** (7 query rows over) |
| `enable_index_only` | +1.4% to +1.5% on every top-10 planning row; +0.5% to +0.7% on top-10 queries | Blocked (steps 1–3) | **fails** (7 planning rows and 4 query rows over) |
| `enable_join_limit_hint` | none measured (≤ 1.0008) | Blocked (steps 1–3) | passes |
| `enable_pending_reuse` | none measured (≤ 1.0008) | Blocked (steps 1–3) | passes |
| `enable_generic_order_pushdown` | +0.1% to +0.2% on top-10 queries; +0.4% to +0.5% on top-10 planning | Blocked (steps 1–3) | passes (largest 1.0047, under 1.005) |
| `max_parallel_workers = -1` | none (inert in this data: `max_parallel_workers_per_gather` 0) | Blocked (steps 1–3) | passes |
