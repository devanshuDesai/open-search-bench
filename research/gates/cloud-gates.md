# Running the write-path gates' cases in parallel on cloud machines

2026-12-16. Investigation only: nothing was built, run or rented. Private notes, untracked.

## Answer and recommendation

**Yes, the gates can judge their cases on separate machines at the same time without weakening
the verdicts, if five conditions hold.** The gate already compares every case with W0 on one
machine. Each pair runs head, base, base, head there, and W0 is rerun beside each case; no verdict
reads a stored baseline (PLAN:1757-1759, SPEC:373, PLAN:3440). The cases don't depend on each
other either. Gate 7 judges four fixed tuples with no stop rule (PLAN:3434-3437). Gate 11's
"judge in order and stop when both columns are decided" (PLAN:1423-1425, 4159-4160) saves
machine-hours, but nothing depends on it: `choose` picks by order, so judging later tuples early
costs hours and changes no choice.

The five conditions:
1. Identical single-tenant hardware.
2. Every decision's pairs (n₁, n₂ and reruns) stay on one machine.
3. Each binary is built once and copied, so the I28 digests match across machines.
4. Each machine passes the A/A calibration, and a shared control agrees across machines.
5. The evidence set records which machine produced each member.

The design guarantees only half of condition 2 today: each pair stays on one machine, but nothing
places a decision's n₂ pairs on the same machine as its n₁ pairs.

**The machine to rent is EC2's `mac-m4.metal`.** It is a bare-metal M4 Mac mini, the same chip as
today's gate machine, which reports `Mac16,10`, Apple M4, 4 performance and 6 efficiency cores. It
runs macOS, so the harness's macOS-only parts (proc_pid_rusage footprint, `pidinstr`, `sample`,
`sysctl`) run unchanged.

**Don't use Claude Code's Anthropic-hosted cloud sessions for timing rows.** D6 tried that. Its
VM stopped about five minutes after a turn ended. The wall-clock steps have been blocked since
2026-12-15 10:12 UTC on lock directories the session wasn't allowed to remove. Its results branch
does exist, as `claude/eager-ride-30n4su`.

**Wall time.** On the plan's figure of 24 hours per tuple:
- Gate 7 drops from about 4 days to about 1.5 days on four hosts.
- Gate 11 drops from at least 8–9 days serial (not 4–6) to about 3–3.5 days on six hosts. Each
  fallback then adds about 1.5 days instead of 4–5.

The measured run lengths put the 24 hours itself about 1.4× too low, which makes parallel runs
worth more. At third-party list prices the hosts cost about $30 a host-day: roughly $200 for
Gate 7 and $600 for Gate 11.

### Citation keys

| Key | File |
|---|---|
| PLAN | `/Volumes/ExternalData/repos/bitbm25-specs-w34/docs/superpowers/plans/2026-12-14-write-path.md` |
| SPEC | `/Volumes/ExternalData/repos/bitbm25-specs-w34/docs/superpowers/specs/2026-12-12-write-path-design.md` |
| XS-SPEC, XS-PLAN | the same folder's `specs/2026-12-04-execution-scale-design.md`, `plans/2026-12-04-execution-scale.md` |
| XS-LEDGER | `/Volumes/ExternalData/repos/bitbm25-esd/.superpowers/sdd/2026-12-04-execution-scale/progress.md` |
| OSB-WP | `/Volumes/ExternalData/exp/osb-wp` (open-search-bench `wp-bench`, at es-bench `e0f8027`) |
| BB-WP | `/Volumes/ExternalData/exp/bitbm25-wp` (bitbm25 `piece-wp`) |
| D6-BRIEF | `OSB-WP/cloud/d6-x86/README.md` |
| D6-RESULTS, D6-MACHINE | open-search-bench branch `claude/eager-ride-30n4su` on GitHub: `cloud/d6-x86/RESULTS.md`, `cloud/d6-x86/cloud/machine.txt` (read with `gh api`; not fetched into the local repo) |
| PILOT | bitbm25 `origin/cloud-pilot:docs/cloud-pilot.md` |
| GATE-ESD | `/Volumes/ExternalData/gate-esd/` |
| ESD3 | `/Volumes/ExternalData/gate-esd3/` |
| LOGS | `/Volumes/ExternalData/esd-logs/` |

Public documents are listed under "Sources" at the end.

---

## 1. How the gate judges one case

**What is compared.** A case is a tuple (a, r, m, t): `pending_analyzed`, `enable_pending_reuse`,
`merge_on_insert` and the threshold (PLAN:1387-1393).
- Release rows compare head's release build with W0 (`3896a05`) on the release Postgres. These are
  every timing, throughput, WAL, size, lag and footprint row (PLAN:169-172).
- Rows that count things (retries, heap high-water, page accounting, the swap trace, the
  waiting-insert row) compare head's measure build with W0m, which is `piece-wp-w0m`
  (PLAN:173-183, PLAN:124-126).
- The baseline depends on the role:
  - preservation: K0 against W0 at reuse off, and K0r against W0 at reuse on;
  - candidates: against both W0 settings (PLAN:1256-1261, PLAN:1406-1412).
- A few rows use another denominator:
  - merge-on WAL against its merge-off control (PLAN:1725, PLAN:1410-1411);
  - merge-lock wait against head's own at-merge p99 (PLAN:1860);
  - peak size against its own after-VACUUM size (PLAN:1845);
  - reader memory against its own single peak (PLAN:1852).

**Interleaved on one machine, never stored baselines.** The rule: "A pair is one run on each side,
interleaved head, base, base, head on one machine, each side restarted cold before its run"
(PLAN:1757-1759). Task 7 runs "each tuple against W0, interleaved" (PLAN:3440, PLAN:3449). The spec
requires the same machine for every limit (SPEC:373). Calibration is W0 against W0 on that machine
(PLAN:1803-1808). So W0 is rerun with every case. That is what makes spreading cases over machines
possible: each machine carries its own baseline.

**Measurements.** The table in R28 lists every row (PLAN:1829-1866):
- instruction counts (A10 judged queries and planning, CREATE INDEX and REINDEX);
- single-row INSERT, UPDATE and upsert p50 per analyzer; sparse jsonb; 10-row transactions;
- goal-run throughput, lateness, at-flush and at-merge latency;
- index WAL per row, from one WAL scan (PLAN:3063-3069); sizes; scratch and cache bytes;
- autovacuum time; standby lag; reader memory; reads during inserts;
- COPY; the static list; VACUUM, CIC and REINDEX CONCURRENTLY;
- count and rate rows.

The goals G1–G3 come from the same runs at both fsync settings (SPEC:89-97, SPEC:402).

**Repetitions** (PLAN:1761-1767; `SAMPLES` at PLAN:3023):
- class I (instructions): 5 pairs, then 10;
- class F (foreground latency and throughput): 5, then 10;
- class G (goal runs, standby, autovacuum): 4, then 8;
- classes B (bytes) and C (counts) follow the run they come from.

Screening uses one pair (PLAN:1780). The A/A calibration uses 5 pairs per class, 4 for class G
(PLAN:1803-1805).

**Statistic.** Per pair, q = head/base, oriented so that q > 1 is worse; zeros have their own rules
(PLAN:1769-1772). Over the pairs, m is the median, U is the largest q at n₁ and the second largest
at n₂, and Lo is the smallest at n₁ and the second smallest at n₂ (PLAN:1773-1774).
- **Limit rows:** pass iff U ≤ L′; fail iff m > L′; otherwise run to n₂, and a row still
  unresolved there makes the tuple ineligible (PLAN:1783-1785). L′ is the spec's limit L, or 1 + τ
  when L = 1.
- **Lo > 1 at n₁** (every pair worse) sends even a passing row to n₂ (PLAN:1786-1788).
- **Cost classification** applies to every ratio row (PLAN:1789-1793).
- **Rate rows** compare Σ events / Σ exposure (PLAN:1799-1802).
- **False-pass bounds** are 43/1024 for 5 → 10 and 25/256 for 4 → 8. They hold per decision, "for
  independent pairs with a common median" (PLAN:1775-1779). That assumption is why a decision's
  pairs must not mix machines (section 4).

**Tolerance τ**, predeclared per class and never widened: I 0.005, B 0.01, F 0.02, G 0.03
(PLAN:1761-1767, PLAN:3022, PLAN:1754-1756, PLAN:1806-1808). Owner item 9 asks for confirmation of
τ, the 1 + τ reading on L = 1 rows, and per-decision confidence (PLAN:2029-2043).

**What fills the ~24 hours** (PLAN:420-427):
- A10: 2 h;
- single-row rows for every analyzer, first use and sparse jsonb: 5 h;
- COPY, builds and wide-schema VACUUM: 2 h;
- write-benchmark and mixed-reader runs: 9 h;
- standby, partitioned, positions, static, policy, maintenance, waits, outcomes and concurrent
  writers: 6 h.

The write benchmark dominates, and its 9 hours looks low:
- Equal work is 960,000 rows at 1,600 rows/s, so the write phase alone lasts 600 s (PLAN:398-400).
- On today's machine, one 8×8 run (build, 10-minute reference phase, 10-minute write phase) took
  21 minutes: 05:58:59 to 06:20:15 in `ESD3/logs/d3-8x8-off.machine`. The phases are visible in
  `ESD3/logs/d3-8x8-off.log:1-3`.
- The plan asks for 4 pairs × 2 fsync settings × 2 W0 baselines × (goal + mixed) = 32 pairs, or 64
  runs. That is about 22 h. If one head run could serve both baselines, it is 48 runs, about 17 h.
  Either way the work is about twice the plan's 9 h, before the measure pair.
- So a fully judged candidate is closer to 32–37 hours. Rows that go to n₂ add more.

## 2. Whether the cases are independent, and what parallel runs change

**Gate 7 (Task 7): independent, and judged in full.**
- The four tuples are K0 and K0r (as preservation and as candidate), (on, off, off, 4) and (on, on,
  off, 4), each set explicitly (PLAN:3434-3437). No step waits on another tuple's verdict.
- The one coupling comes after judging. If K0 or K0r fails a row or carries a cost, it is fixed
  and judged again in full (PLAN:3462-3463). That is a rerun, not an ordering.

**Gate 11 (Task 11): ordered by preference, with a stop rule, but no verdict depends on another.**
- **Screening:** all 18 tuples, one goal run each at fsync off and on (PLAN:4155-4158). By R28 each
  run is a pair (PLAN:1780), so 36 pairs. Screening only removes tuples, and never K0 or K0r. It
  doesn't depend on Task 7.
- **Judging:** K0 and K0r first, then survivors in order "until `tuples.choose` decides both
  columns" (PLAN:4159-4160, PLAN:1421-1425). The default is the first cost-free tuple; the
  searches column is the first eligible one. Within a switch set the thresholds descend and R10
  picks the first cost-free threshold that meets G2 (PLAN:1250-1253). Each judged merge-on tuple
  also needs its merge-off control and the outcome workload (PLAN:4163-4165).
- **Choose, flip, build** (PLAN:4180-4184), then **confirm** on the final binary
  (PLAN:4185-4194, PLAN:1433-1455):
  - every row again for the default, K0, K0r and the searches column;
  - every higher-priority alternative, first on the rows that disqualified it;
  - the neighbours, about 20 hours by owner item 4 (PLAN:1999-2004).

  A changed outcome is a fallback (PLAN:1456-1458). Any code change repeats confirmation
  (PLAN:1459, PLAN:4227-4228).
- **Why the stop rule is about cost, not dependency.** `choose` takes the first eligible and the
  first cost-free tuple in `ORDER`. A verdict on a later tuple can't change which earlier tuple
  wins, and the per-decision bounds don't change with how many tuples were judged. So judging the
  next k survivors at the same time as K0 and K0r spends more machine-hours and loses nothing. Two
  limits apply. Speculative verdicts from before the flip can't be reused after it, because the
  evidence is keyed by digest (PLAN:1404-1405). A fallback that needs an unjudged tuple returns
  `NeedJudging` (PLAN:3322).

**What can run in parallel:**

| Gate step | Parallel? | Unit |
|---|---|---|
| T7 Step 2, installs and data (PLAN:3431-3433) | per host | host |
| T7 Steps 4–8, the four tuples (PLAN:3438-3456) | fully | tuple, or tuple × row family |
| T7 Steps 9–10, record and report | serial, short | — |
| T11 Step 2, installs and observer-matrix smoke (PLAN:4152-4154) | per host | host |
| T11 Step 3, screening: 36 pairs | fully | pair |
| T11 Step 4, K0 and K0r | parallel with screening | tuple |
| T11 Step 4, survivors | speculatively, k at a time | tuple |
| T11 Step 5, goals and profiles | per judged tuple | tuple |
| T11 Steps 6–7, choose, flip, build, fixture audit | serial, hours, not gate time | — |
| T11 Step 8, confirmation: 3–4 tuples, neighbours, alternatives | fully | tuple, neighbour configuration |
| T11 Steps 10–13, release boundary, t/050, README, review | serial tests and writing, not gate time | — |

**Wall time and machine time** (gate time only; my estimates):

| | Serial, plan's 24 h a tuple | Parallel | Hosts | Host-hours, parallel |
|---|---|---|---|---|
| Gate 7 | 4 × 24 h ≈ 4 days | ≈ 0.3 day setup and A/A, + 24 h, + n₂ tail ≈ 1.5 days | 4 | ≈ 145 (each host is billed 24 h at least anyway) |
| Gate 11, shortest path (the first survivor decides both columns, no fallback) | screening 36 pairs × ~42 min ≈ 1 day; K0, K0r and 1 candidate 3 days; confirmation of 3 tuples 3 days, + neighbours ~0.8 day, + disqualifying rows; ≈ **8–9 days** | setup and A/A 0.3 day; screening on 4 hosts (~6 h) while K0 and K0r run on 2; the first 4 survivors judged together, ~1.3 days; choose, flip and build ~0.3 day; confirmation (4 tuples on 4 hosts, neighbours on 2) ~1.1 days; ≈ **3–3.5 days** | 6 | ≈ 460–500 |
| Gate 11, each extra candidate needed, or default ≠ searches column | + 1 day judging (+ 1 day confirming) | + 0 if inside the speculative k | — | — |
| Gate 11, each fallback | + 4–5 days | + ~1.5 days | — | — |

- Scaled to my 32–37 h per tuple: Gate 7 is about 5.5 days serial against 2 days parallel, and
  Gate 11 about 11–13 days against 4–4.5.
- Owner item 4's "18 screening runs" (PLAN:2000) counts one run per tuple. R28's screening unit
  is a pair at each fsync setting, so 36 pairs.
- One tuple can be split further: its write-benchmark rows on one host, everything else on
  another. Each decision's pairs and the tuple's goal numbers (all from the write runs) still stay
  on one host. Gate 7 on eight hosts then takes about one day, at the cost of eight calibrations.

## 3. Machine requirements

**macOS-only pieces in the plan and the scripts:**
- Reader memory, R25's decisive release row: `footprint()` reads `ri_phys_footprint` and
  `ri_lifetime_max_phys_footprint` through proc_pid_rusage V4 (PLAN:3081-3082, PLAN:1695-1700).
  Linux has no phys_footprint; RSS, PSS and VmHWM count different things. Moving to Linux needs a
  ruling on R25's row, not only a port.
- Backend instruction counts (`build create`/`build reindex`, I19): `backend_ab.py` reads
  `pidinstr`, which is proc_pid_rusage v4 `ri_instructions` (BB-WP `bench/det/backend_ab.py:9-13`,
  `bench/det/pidinstr.c:1-12`).
  - `ab.py` injects `fixseed.dylib` through `DYLD_INSERT_LIBRARIES` (BB-WP `bench/det/ab.py:18`;
    `backend_ab.py:28`).
  - The Linux port (`measure-linux.c`, perf_event_open or callgrind) exists only on
    `origin/cloud-pilot`, and its perf path is untested on hardware (PILOT:151, PILOT:181).
  - There is no Linux `pidinstr` at all.
- Profiles: macOS `sample` (PLAN:3398, PLAN:4179). These are inputs for Task 12, not gate rows.
- Machine checks:
  - `sysctl kern.memorystatus_vm_pressure_level` and `vm.swapusage` (OSB-WP `bench/gate.py:147-148`,
    `:170`; `bench/wave.py:357-362`, which says "macOS's sysctl only; a Linux host ... needs PSI
    here");
  - `/System/Volumes/Data` (OSB-WP `bench/gate.py:166`);
  - `memory_pressure` and `vm_stat` in the write scripts (GATE-ESD `writes.sh:16`).
- Paths and toolchain: the `stable-aarch64-apple-darwin` toolchain path (GATE-ESD `setup.sh:11`);
  the `/Volumes/ExternalData/{bench,quiet}.lock` paths (PLAN:385-386, OSB-WP `bench/wave.py:61`);
  APFS clones (`/bin/cp -c`, PLAN:134). `wave.py:165` already falls back on other platforms.
- fsync = on measures the platform's durability path. D6's brief left out the fsync A/B because "it
  measures macOS's `F_FULLFSYNC`" (D6-BRIEF:124). Today the gate's data directories sit on the
  external drive (PLAN:387). Every fsync-on row, and G1–G3 at fsync on (SPEC:402), will read
  differently on other storage.
- The new gate scripts (`gate-wp/{setup,gate,writes,writepath}.sh`, PLAN:3010) don't exist yet:
  `/Volumes/ExternalData/exp/gate-wp` holds only `pgrx-prev`. They can be written host-neutral
  now, more cheaply than they could be ported later.

**Builds.**
- Postgres 18.7 release build: `--prefix=/Volumes/ExternalData/XDG/pg-bench/18.7
  --with-pgport=28900` with Homebrew's icu4c and readline, `CFLAGS='-O2 -g'` (`pg_config
  --configure` on today's machine), and `USE_INJECTION_POINTS` undefined (PLAN:170-171). Each
  side gets its own copy (GATE-ESD `setup.sh:22`).
- Rust 1.100.0 (0ef1bc386) and cargo-pgrx 0.20.1 (D6-BRIEF:50; D6-RESULTS:24-26).
- The release feature set `pg18 icu jieba chinese-convert lindera-ja lindera-ko` (PLAN:169).
  - The lindera dictionaries are embedded, so builds need more disk (PLAN:157-158).
  - On a fresh machine, they are downloaded at build time: `lindera-ipadic-6.2.0/build.rs:12`
    fetches `https://Lindera.dev/mecab-ipadic-...tar.gz`. The plan's "Download and install nothing"
    (PLAN:153) holds on today's machine only because the cache exists. Building once and copying
    the package avoids the fetch, and the digest problem in section 4.
- Postgres 17.12 is needed only for the release-boundary tests (PLAN:4196), not for gate rows.

**Datasets.** None are downloaded.
- `synthetic-500000` is 105.5 MB of `corpus.parquet` and 0.27 MB of `queries.jsonl`. It is
  deterministic (OSB-WP `bench/corpus.py:27-34`) and regenerated by `uv run bench prepare
  synthetic --docs 500000`. On the D6 VM it hashed the same as on today's machine (D6-BRIEF:62-67,
  D6-RESULTS:36-37).
- A10's data directories are built from it by `bench.scale det-setup` (OSB-WP
  `bench/scale.py:131-160`). They are about 1.7–1.8 GB per side (`du` of
  `GATE-ESD/data-d6base`, `data-base`).
- The write benchmark generates its own table (OSB-WP `bench/writes.py:8-9`).
- `writepath_rows.py` (English, code, zh/ja/ko) is generated (PLAN:3169).

**CPU.**
- The goal run is 8 writers × 8 readers at 1,600 rows/s (SPEC:89-90).
- The mixed-reader run is 8 writers with 10 readers, 2 of them parallel top 10 (PLAN:3446-3448).
- Every client is its own process, plus a sampler (OSB-WP `bench/writes.py:18-20, 29-31`). Then
  come the backends, autovacuum and, for R13, a standby (PLAN:1264-1265).
- Today's machine: `Mac16,10`, Apple M4, 4P+6E = 10 cores, 16 GiB (`sysctl`).
- D6's 4 vCPUs couldn't stand in for 8-client rows (D6-BRIEF:6-7, D6-RESULTS:89-90).

**RAM.**
- The plan says the machine has 16 GB "and it falls over under swap" (PLAN:161).
- Each write server uses `shared_buffers = 1GB`, `maintenance_work_mem = 1GB` and `work_mem = 64MB`
  (GATE-ESD `writes.sh:35-38`); standby runs have two servers.
- The execution-scale spec asked for 32 GB on a gate host (XS-SPEC:119-120).
- Take at least 24 GiB (`mac-m4.metal` has 24 GiB) or 32 GB on Linux.

**Disk.**
- `wal_keep_size = 8GB` per write server (PLAN:3241), plus the standby's copy.
- Two A10 data directories at about 1.8 GB each.
- The build target is 1.2 GB without the dictionaries (`du GATE-ESD/target`); each Postgres copy is
  about 70 MB.
- Plan on about 100 GB per host, on local SSD or NVMe for the fsync rows.

**A quiet machine.**
- Gates run "with every other code-running session paused, under `bench.lock`" (PLAN:385-386).
- The execution-scale rule discards a run unless memory pressure is normal and swap isn't growing
  (XS-SPEC:125-126).
- Today's machine keeps failing that rule:
  - G2's 11-hour run was discarded at "warn" with about 9 GB of swap (XS-PLAN:2065-2071);
  - during D6's day the machine sat at level 2 for 64 of 108 samples, with swap at 9–15.5 GB, and
    no wall-clock run started (XS-LEDGER:3435-3447, LOGS `d6-pressure.log`).
- A dedicated host is quiet by construction. That is the second reason to move, beside
  parallelism.

## 4. Integrity conditions for parallel runs to match today's

| Condition | What the design guarantees today | What would have to change |
|---|---|---|
| **Every comparison within one machine** | Per pair, yes: head, base, base, head on one machine (PLAN:1757-1759; SPEC:373). With one machine, every decision is on one machine automatically. | A rule that a decision's pairs (n₁, the n₂ extension, and reruns of invalid pairs) all run on one host. The false-pass bounds assume "independent pairs with a common median" (PLAN:1775-1776), which two machines with different medians break. `decide` should refuse a mix. Put one tuple on one host (or one row family, as in section 2). |
| **The machine is recorded** | No. `Member` holds digests, settings, workload, seed, baseline, fsync, role, tuple, row, pairs and decision, but no machine (PLAN:3042-3045). | Add `machine`: host id, instance type, `hw.model` or `lscpu`, the OS build, and the calibration id. It goes into the key for the rule above and for absolute-number uses (below). |
| **Identical instance types** | Not addressed: one machine. | Pin one instance type and one OS image. Each host checks its hardware and OS against the pin before its first run. Never mix today's machine and rented hosts in one evidence set. Their storage and memory differ, so fsync-on and contention rows read differently. |
| **Dedicated or bare metal, no noisy neighbours** | The rule is "every other code-running session paused" plus the pressure and swap checks (PLAN:385-386; XS-SPEC:125-126). | Use single-tenant bare metal with nothing else on the host. Shared-tenancy VMs share caches and memory bandwidth, and even AWS Dedicated Instances can share hardware with your own other instances. EBS volumes never run on single-tenant hardware (AWS, Dedicated Instances). So the fsync-on rows on an EBS-backed host need their own A/A, and a provisioned-IOPS volume. Keep the health checks on each host; on macOS hosts they run unchanged. |
| **Pinned software** | Partly. The I28 digests (SHA-256 of the installed release, measure, W0 and W0m packages) are in every member, and settings are read back (PLAN:1398-1400, PLAN:3040). The toolchain environment is fixed (PLAN:131-133). | Build each package and the release Postgres once per platform and install copies, checking digests. Otherwise each host's digests differ, `Evidence.get` reads the other hosts' members as missing (PLAN:3048-3050), and a missing member makes the tuple ineligible (PLAN:1413-1414). Also pin the OS image, the Python lock (`uv.lock`) and the server settings. |
| **Calibration** | Partly. An A/A per row class before the first verdict, ε = max \|q − 1\| ≤ τ, else investigate and recalibrate (PLAN:1803-1808; Task 5 Step 4, PLAN:3348-3350). One machine only. | (a) The A/A on every host before its first verdict, at both fsync settings for class G. (b) A shared control on every host, the same comparison everywhere: for example K0 against W0 at reuse off on one goal run at fsync off, one single-row INSERT p50, and one A10 row. Compare between-host spread with within-host spread. My proposal: the medians' spread across hosts ≤ τ/2, and each host's ε ≤ τ. (c) Absolute numbers: compare W0's absolute G-statistics across hosts. G2 is an absolute 50 ms (SPEC:92), and R10 uses it to choose the threshold (PLAN:1250-1253), so a G2 reading within that spread of 50 ms is re-measured on one host. The README's absolute numbers (PLAN:4212-4220) come from one host. (d) A replacement host recalibrates. A sentinel A/A pair every ~24 h catches drift. |
| **Host loss is not an invalid run** | No. Under R28, an invalid run is rerun, and "two invalid runs for one pair make the tuple ineligible" (PLAN:1809-1813). | A pair cut short by host loss or a VM restart is discarded as "aborted: host" and rerun from its first run on the same host. It never counts toward R28's two. D6's VM restarted twice in a day (D6-RESULTS:65-73). |
| **Isolation and locks** | Machine-global `bench.lock` and `quiet.lock` on today's machine (PLAN:385-386); fixed ports (PLAN:387-392). | Per host: the same lock names (on a macOS host, create an APFS volume named `ExternalData` so the paths match). The ports can stay the same on every host. |

The interleaving, the per-case W0 runs, the predeclared τ, read-back settings, digests in every
member, and "missing is not zero" all carry over unchanged. The machine field, the
same-host-per-decision rule, build-once distribution, per-host and cross-host calibration, and the
host-loss rule are new. They belong in Task 5 before its Step 4, since that is where calibration
and the evidence set are first written.

## 5. What the D6 attempt shows

**What the local logs are.** The logs named in the request are the laptop's D6 preparations, not
the cloud run:
- `d6-install.log`: head `3896a05` installed under `bench.lock` (LOGS `d6-install.log:1-3`).
- `d6-image-paradedb.log`: the pg_search image build failed. `src/inspect.rs` includes
  `../docs/errors/*.md`, which the Docker build stage lacked (LOGS `d6-image-paradedb.log:629, 666`).
- open-search-bench `e057a1a` ("docker: copy pg/docs into the build stage") fixed it. The second
  try and the Lead image built (LOGS `d6-image-paradedb2.log:223-224`, `d6-image-lead.log:1498-1499`).
- These images serve the competitor columns, which the cloud brief left out (D6-BRIEF:122-123).
- `d4-review.md` mentions D6 only as the step that sets option C's default (LOGS
  `d4-review.md:52, 382-383`).

**How the cloud run was launched.**
- The owner chose a cloud x86-64 VM because the laptop couldn't be freed (D6-BRIEF:3-4; commit
  `e0f8027`, 2026-12-15 03:34 UTC).
- The owner accepted 4 vCPUs and the VM's unmeasured wall-clock noise (D6-BRIEF:6-10).
- It ran as a Claude Code cloud session in an Anthropic-hosted environment. The evidence:
  - the `claude/…` branch;
  - the recipe "Cloud pilot: suites and instruction-count gates in a cloud session" (PILOT:1-5);
  - a personal environment named `bitbm25` (PILOT:68);
  - the root-only network proxy (D6-BRIEF:47-49, PILOT:62);
  - the session's own permission classifier (D6-RESULTS:74-80).

**The environment.**
- Firecracker/KVM, Intel Xeon family 6 model 207, 4 vCPUs, 15.7 GiB, no swap (D6-MACHINE:7-19,
  50-51, D6-RESULTS:10-16).
- Ubuntu 24.04, kernel 6.18.44 (D6-MACHINE:53-54).
- A 252 GB device with about 70 GB allowed (D6-RESULTS:14).
- No PMU: "no PMU driver, software events only" (D6-MACHINE:84).

**Did it finish? Partly.**
- Step 1, the wall-clock gate with every switch off, ran from 04:06:55 UTC (D6-RESULTS:96). A
  pair took about 3 hours on that VM, so 5 pairs need about 15 hours (D6-RESULTS:105-107).
- The turn ended at 08:09 UTC. The container stopped about five minutes later, after pair 0 and
  part of pair 1, and restarted at 10:10 (D6-RESULTS:65-73). A second restart followed before
  00:40 UTC on 2026-12-16.
- The restart left `/Volumes/ExternalData/bench.lock` and `quiet.lock` behind. `bench.wave`
  refuses to start while they exist. The session couldn't remove them: a safety check blocks
  removals under `/Volumes/` unless a person approves in a dialog, which timed out four times
  (D6-RESULTS:74-81).
- So steps 1–3 (wall clock, every default on, head against head) are blocked, and step 6 never
  started (D6-RESULTS:94-101).
- Steps 4 and 5, the callgrind instruction counts, finished (D6-RESULTS:99-100, D6-RESULTS:117-151).
  The session ran four slots at once, because callgrind counts don't change with load
  (D6-RESULTS:82-87).

**How long it has been pending.**
- The laptop's D6 wall-clock runs have been held for a freed machine since 2026-12-14
  (XS-LEDGER:3446-3452).
- The cloud wall-clock steps have been blocked since 2026-12-15 10:12 UTC, about 1.5 days.
- The decisive wave-4 timing gate has waited since the 2026-12-07 decision to run one gate after
  wave 4 (XS-PLAN:2065-2071): 9 days.
- **Correction to the request's premise:** a D6 results branch does exist on GitHub, in
  open-search-bench, as `claude/eager-ride-30n4su`. Its last commit is `4fe1050` at
  2026-12-16 01:05 UTC, with `cloud/d6-x86/RESULTS.md`. The session's random branch name is
  probably why it wasn't found. bitbm25 has no such branch.

**Problems, and what they mean for the write-path gates:**
1. **The VM lives only as long as the session is active.** Claude Code's documentation says that
   after a few minutes without activity a session's VM pauses and can be reclaimed, and that
   running shell commands are not restored. Background commands in cloud sessions get 30 minutes
   by default and 2 hours at most, unless raised with `BASH_MAX_TIMEOUT_MS` (Sources 1–3). The
   documentation doesn't promise that a running command keeps the VM awake. D6 lost its VM five
   minutes after its turn ended. A write-path case runs 24 hours or more.
2. **Shared, small hardware:** 4 vCPUs, 16 GB and 30 GB of disk are the documented ceilings
   (Source 2). The machine size can't be chosen, the host is multi-tenant, and the noise was never
   measured (D6-BRIEF:7-8).
3. **No PMU and a different instruction set.** Callgrind is exact but 24–95× slower (PILOT:173-177),
   and x86-64 can fail where the laptop passes: `or/top10` read 1.0093 there against 0.9817 on the
   laptop (PILOT:23-29).
4. **Plumbing.**
   - Non-root user, root-only proxy and offline builds (PILOT:76-80).
   - A `sysctl` shim for the macOS checks (D6-RESULTS:46-49).
   - Created `/Volumes/ExternalData` paths (D6-RESULTS:50-51).
   - The 55 MB raw log stays in branch history (D6-RESULTS:61-63).
   - A fresh build of the write path's feature set would also need `Lindera.dev` reachable
     (section 3).
5. **Lock directories outlive their owners.** A lock left by a dead process blocks every later
   run. On a rented host a person (or an owner-pid check) can clear it. Inside a cloud session the
   safety rules refused.

What D6 shows works: deterministic instruction counting in parallel, test suites (PILOT:9-17), and
a correct port of the data (matching hashes).

## 6. Options

| Option | Feasibility | Integrity risk | Setup work | Gate wall time |
|---|---|---|---|---|
| **A. Claude Code cloud sessions, Anthropic-hosted (what D6 used)** | Not for timing rows: VM pauses when idle, 2 h background limit by default, 4 vCPU/16 GB/30 GB, no PMU (section 5). Fine for callgrind counts, test suites, and smoke-testing ported scripts. | High for timing. A reclaimed VM can come back on other hardware in the middle of a decision, and noise is unmeasured. Callgrind's x86 verdicts are a second gate, not the laptop's (PILOT:39-50). | ~0.5 day (the pilot's recipe) | No help for timing rows |
| **A′. A self-hosted environment** (cloud sessions routed to a machine you run) | Public beta on Team and Enterprise plans only (Source 4). It removes the VM limits, but you rent the machine anyway (option B), and a plain SSH-launched script does the same job. | As the host | B's work plus a runner | As B |
| **B1. EC2 `mac-m4.metal` (recommended)** | High. A 2024 M4 Mac mini, 10 cores, 24 GiB, bare metal on a Dedicated Host, one instance per host, macOS, on-demand only, 24-hour minimum (Source 5). The harness runs unchanged: footprint, `pidinstr`, `sample`, `sysctl`, locks on a volume named `ExternalData`. Same ISA and OS family as today's machine, so class I counts are comparable. | Low for compute (single tenant). Storage is EBS (AWS doesn't support the internal SSD; Source 5) and EBS isn't single-tenant (Source 6), so fsync-on rows need a provisioned-IOPS volume and their own A/A. 24 GiB against today's 16 changes memory pressure, which is a reason to keep a whole gate on the hosts. The macOS version will differ from today's machine; pin one image for all hosts. | 1–2 days: Mac-host quota (new accounts start at zero), image, Homebrew icu4c and readline, toolchain, one build host making every package, data, per-host A/A, cross-host control | Gate 7 ~1.5 days on 4 hosts; Gate 11 ~3–3.5 days on 6 |
| **B2. Linux bare metal** (e.g. EC2 `c7gd.metal`, Graviton3, 64 vCPU, 128 GiB, 3.8 TB local NVMe; or a rented dedicated server) | Medium. Full PMU on whole-socket and metal sizes (Source 7) and local NVMe. But it needs ports: R25's footprint (a ruling), `pidinstr` to perf_event_open, `sample` to `perf`, `sysctl` to PSI. Builds the gate on a different CPU and core count. | Low once ported and calibrated. The verdicts are that machine's, not today's: fine under SPEC:373 if a whole gate runs there, but not equivalent to today's numbers. | 3–5 days: ports, a ruling, A/A, a cross-check against an M4 | As B1 |
| **B3. Shared-tenancy or Dedicated Instance VMs** | Medium. Cheaper and plentiful. Smaller sizes have a reduced PMU or none (Source 7). Needs the same ports as B2. | Medium to high: neighbours share caches, memory bandwidth and EBS; noise varies by hour; A/A can pass and drift later. Screening on them would wrongly remove tuples. Confirmation re-checks screened-out alternatives (PLAN:1436-1439), but only at the cost of fallbacks. | As B2 | As B1, with more reruns |
| **C. A second local M4 Mac mini** | High: identical to today's machine (same model, chip, OS and harness), owned, no hourly cost or 24-hour minimum. | Lowest. | ~1 day, plus the purchase | At most 2×. One extra lane, or two if today's machine is ever freed, which the record says doesn't happen (XS-PLAN:2065-2071; XS-LEDGER:3446) |

**Costs** (third-party list prices, us-east-1; check AWS's pricing page before committing):
- `mac-m4.metal` costs about $1.23 an hour, or $29.52 for the 24-hour minimum (Source 8).
- `c7gd.metal` costs about $2.90 an hour on demand (Source 9).
- On B1: Gate 7 is about 4 hosts × 1.5–2 days ≈ $180–240, and Gate 11 about 6 hosts × 3.5–4 days
  ≈ $620–710, plus EBS. Speculative judging of up to 3 extra tuples costs about $90 more.

**How to run it.** Launch each lane as a detached script on its host (`tmux` or `launchd`).
- Each host appends evidence members to its own results branch.
- The lead merges them and runs `choose`.
- A Claude session (local over SSH, or Remote Control on the host) watches the hosts but holds no
  run.

This keeps the D6 failure, a measurement living inside an ephemeral session VM, out of the design.

---

## Decisions for the owner

1. **Where the decisive timing rows run.**
   - (a) Today's machine, one case at a time: about 4 days for Gate 7, 8–12 days for Gate 11, and
     only when the machine is quiet.
   - (b) EC2 `mac-m4.metal` hosts. *Recommended.*
   - (c) Linux bare metal, after the ports and an R25 ruling.
   - (d) A second local M4 Mac mini, with today's machine.
   - (e) Claude Code cloud sessions: counts and tests only.
2. **Whether one gate's evidence may come from several hosts.**
   - (a) Yes, under the section 4 rules: identical type, one host per decision, per-host A/A, a
     cross-host control, and a machine field. *Recommended.*
   - (b) No: one host per gate, which is serial again.
3. **Whether today's machine and rented hosts may mix in one evidence set.**
   - (a) Never: a whole gate on the hosts, today's machine for builds and tests. *Recommended.*
   - (b) Class I rows on today's machine, timing on the hosts. This works only if both are M4 macOS
     and the digests are per platform.
   - (c) Mix freely. *Not recommended:* storage, memory and OS differ.
4. **Gate 11's judging order** (owner item 4, PLAN:1999-2004).
   - (a) In order, stopping when both columns are decided: the fewest host-hours, the longest wall
     time.
   - (b) K0, K0r and the next k survivors at once, with k = hosts − 2. *Recommended.* The selection
     is unchanged and the waste is at most k − 1 tuples.
   - (c) Every survivor: up to 16 extra judgements.
5. **Host count and grain.**
   - (a) One tuple per host: 4 hosts for Gate 7, 6 for Gate 11. *Recommended.*
   - (b) Tuple × row family, about 2 hosts per tuple: about a day off each gate, at twice the
     calibrations.
6. **The cross-host tolerance for the shared control.**
   - (a) Spread of medians ≤ τ/2 per class. *Proposed.*
   - (b) ≤ τ.
   - (c) No cross-host test, only each host's A/A. *Not recommended:* that check can't see a host
     whose median is offset.
7. **Plan amendments before Task 5 Step 4** (they change the evidence format, so they need the
   owner's word):
   - `Member.machine`;
   - one host per decision, n₂ and reruns included;
   - build once and copy;
   - per-host A/A and the cross-host control;
   - "aborted: host" kept apart from R28's invalid runs;
   - G2 near 50 ms re-measured on one host;
   - host-neutral gate scripts.

   Choices: (a) amend now, *recommended*; (b) amend only if (1b–d) is chosen; (c) don't amend.
8. **Budget and account.**
   - (a) Approve about $250 for Gate 7 and $700 for Gate 11 on B1, plus EBS, and request the Mac
     Dedicated Host quota now. Quota for new accounts starts at zero.
   - (b) A smaller trial first: two hosts for one day, running the A/A and the cross-host control,
     about $60. *Recommended* as the first step; it shows whether hosts agree within τ/2 before
     the gate depends on it.
9. **The plan's time estimate** (PLAN:420-427, owner item 4).
   - (a) Revise it: the write-benchmark block is about 17–22 h from measured run lengths, so a
     tuple takes about 32–37 h and serial Gate 11 at least 11–13 days. *Recommended.*
   - (b) Keep the 24 h figure.
10. **D6's blocked wall-clock steps** (outside this plan, same cause).
    - (a) Clear the two lock directories on the cloud VM and accept a 4-vCPU x86 result.
    - (b) Run D6's `run.sh off|on` on a `mac-m4.metal` host. Same chip as the laptop gate, so
      directly comparable. *Recommended* if (1b) is chosen.
    - (c) Keep waiting for a freed laptop.

---

## Sources

1. Claude Code, "Use Claude Code in the cloud", section Environment expired: <https://code.claude.com/docs/en/claude-code-on-the-web>
2. Claude Code, "Configure cloud environments", sections Resource limits and Time limits: <https://code.claude.com/docs/en/cloud-environments>
3. Claude Code, "Tools reference", section Time limit for background commands: <https://code.claude.com/docs/en/tools-reference>
4. Claude Code, "Self-hosted environments", section Availability and limitations: <https://code.claude.com/docs/en/self-hosted-environments>
5. AWS, "Amazon EC2 Mac instances" (mac-m4.metal hardware, Dedicated Host, 24-hour minimum, EBS, internal SSD unsupported): <https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-mac-instances.html>
6. AWS, "Amazon EC2 Dedicated Instances" (shared hardware within an account; EBS not single-tenant): <https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/dedicated-instance.html>
7. AWS Graviton performance runbook, hardware PMU access by instance size: <https://aws.github.io/graviton/perfrunbook/debug_hw_perf.html>
8. mac-m4.metal price (third-party): <https://instances.vantage.sh/aws/ec2/mac-m4.metal>; <https://aws-pricing.com/mac-m4.metal.html>
9. c7gd.metal price (third-party): <https://instances.vantage.sh/aws/ec2/c7gd.metal>; <https://www.economize.cloud/resources/aws/pricing/ec2/c7gd.metal/>
