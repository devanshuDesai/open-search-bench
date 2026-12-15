## D6 (es-d6, 2026-12-14)
### Item 1: the head's install

- `CARGO_BUILD_JOBS=4 CARGO_NET_OFFLINE=true esd-work/locked.sh "es-d6: D6 install head 3896a05"
  gate-esd/d6/install.sh 3896a05` (13:43–13:46, bench.lock): rustc 1.100.0 (0ef1bc386),
  `wave.install` into `gate-esd/d6/pg-3896a05` from the detached worktree `gate-esd/d6/src-3896a05`;
  `wave.commit` 3896a05a83…. pre (741d794) and prev (348c6ff) reuse G2's installs in `gate-wave`
  (each `wave.commit` checked). Logs `esd-logs/d6-install.log`, `gate-esd/d6/install-3896a05.log`.
- `esd-work/d6/run.sh` is `gate-esd/d6/run.sh` plus `bitbm25.enable_generic_order_pushdown` (off in
  `off`, on in `on`): decision 25 item 2 registered the switch after D6 was staged.
  Ruling: the `on` run sets option C on with the other candidates — the plan's rule judges every
  candidate default in the second run, and C is one by decision 25 — cost if wrong: none; C's own
  head-against-head run separates it if the on run fails.

### A10 pre-judgment set up (`esd-work/d6/a10/`)

- `install-on.sh`: 3896a05 with every candidate default compiled on (scale.rs: `enable_read_stream`,
  `enable_index_only`, `enable_join_limit_hint`, `enable_pending_reuse`,
  `enable_generic_order_pushdown` true; `max_parallel_workers` -1; `enable_parallel_build` already
  true) into `gate-esd/pg-d6on`, built in `gate-esd/src` like every other side (lead 18: one build
  path for both sides of a gate; scale.rs restored after).
- `prejudge.sh`: `setup.sh install d6base c2fa63d`, `install d6off 3896a05`, `install-on.sh`,
  `setup.sh data` for the three (under bench.lock); `bench.scale check` on each (the sql dir as
  generated at es-bench 0d63f16, es-bench's head); then `gate.sh judged` d6base vs d6on and d6off vs d6on.
  Ruling: the base is wave4 c2fa63d, as D4 Step 6's gate, not D4f's 0309218 — it covers all of Part
  D (D3's cache-file changes included, which no instruction gate has measured), and d6off vs d6on
  isolates the defaults — cost if wrong: one more gate run if the lead wants another base.
  Ruling: own side names (`d6base`, `d6off`, `d6on`) rather than rebuilding `pg-base`/`data-base` —
  those were made by earlier agents and stay as they are — cost if wrong: about 5.5 GB of data
  directories, removed when the pre-judgment is done.

### Item 7: the x86 rows — not run here

- Part A's x86 rows (lead notes; `docs/x86-count.md`): tin/matches 1.0212, qs-const/w0^=1 1.0222,
  tin/prefix4 1.0059 (top 10s, `scan::run_in::<false>`) and qs-boost/(w0-w1)^-0.5/count 1.0102
  (`scan::emit::<false>`), head / fd58fc6. They are callgrind instruction counts on x86-64 Linux
  (lead decision 19: counted in a cloud session).
- This laptop is arm64 macOS: no x86-64 Linux, no valgrind. A linux/amd64 container would need an
  image pull and a valgrind install (downloads), and would count under qemu's emulation.
  Ruling: skipped, needing an x86-64 Linux host (the cloud session of decision 19) — cost if wrong:
  the four rows stay open until such a session counts them.

### Item 5 pre-judgment: A10 at every candidate default on (14:11-14:25)

- `esd-work/d6/a10/prejudge.sh > esd-logs/d6-a10pre.log` (bench.lock for the installs; gate.sh takes
  it itself). Installs by rustup's 1.100.0 into `gate-esd/pg-<side>` from `gate-esd/src` (lead 18):
  d6base = c2fa63d (gate.sh's base, wave4); d6off = 3896a05; d6on = 3896a05 with the five
  `ENABLE_*` statics `new(true)` and `MAX_PARALLEL_WORKERS` `new(-1)` (`install-on.sh`'s patch,
  restored after; `gate-esd/src` left detached at 3896a05, clean). Data: `setup.sh data` (det-setup,
  max_parallel_* 0, so `max_parallel_workers` is inert here). `gate-esd/sql` from osb 0d63f16.
- `bench.scale check`: d6base judged **ok**; d6off all and d6on all **FAILED** only on the five
  `plan-m6-order*` files: `relation "m6" does not exist` (the sql's M-6 rows need a table det-setup
  at this harness does not make). Not judged rows (gate.sh judged has no `m6`); every other file
  checked. Ruling: proceed; cost if wrong: none for the judged set.
- `BASE=d6base:d6base HEAD=d6on:d6on gate.sh judged` and `BASE=d6off:d6off HEAD=d6on:d6on gate.sh
  judged` (6 pairs each, medians, setup subtracted):

| row | c2fa63d -> on | 3896a05 off -> on |
|---|---|---|
| top10-or-clean | 1.0084 | 1.0272 |
| top10-or-churned | 1.0090 | 1.0232 |
| top10-and-clean | 1.0064 | 1.0217 |
| top10-and-churned | 1.0070 | 1.0260 |
| count-or-clean | 0.9923 | 1.0002 |
| count-or-churned | 0.9936 | 1.0008 |
| count-and-clean | 0.9871 | 0.9974 |
| count-and-churned | 0.9909 | 0.9984 |
| two-field-order | 1.0103 | 1.0292 |
| two-field-other | 1.0074 | 1.0231 |
| sparse | 1.0108 | 1.0286 |
| plan-top10-or-clean | 1.0096 | 1.0119 |
| plan-top10-or-churned | 1.0127 | 1.0145 |
| plan-top10-and-clean | 1.0102 | 1.0130 |
| plan-top10-and-churned | 1.0107 | 1.0126 |
| plan-count-or-clean | 0.9942 | 1.0019 |
| plan-count-or-churned | 0.9970 | 0.9993 |
| plan-count-and-clean | 0.9937 | 0.9988 |
| plan-count-and-churned | 0.9974 | 1.0062 |
| plan-two-field-order | 1.0108 | 1.0131 |
| plan-two-field-other | 1.0120 | 1.0135 |
| plan-sparse | 1.0086 | 1.0123 |
| build | 1.0011 | 0.9998 |

- Verdict at every default on: **fails** A10's 1.005 on every top-10 row (1.0217-1.0292 against off,
  1.0064-1.0108 against c2fa63d) and on top-10 planning (1.0119-1.0145 / 1.0086-1.0127); count rows
  and count planning pass (0.9871-1.0062; plan-count-and-churned 1.0062 against off); REINDEX passes
  (1.0011 / 0.9998, limit 1.03). The off install is ~1.1-1.7% under c2fa63d on top-10 rows, which is
  why the base column is smaller.
- Noise: d6on's own medians differ between the two gates by 0.1-0.7% on the same files (e.g.
  top10-or-churned 801,432,498 vs 807,036,654), comparable to the 1.005 threshold; the 2-3% off->on
  is well outside it. Step 5's verdict at the chosen defaults should repeat a row within 0.7% of 1.005.
- Attribution per switch on d6off running next (`a10/attr.sh`).

### Item 5 pre-judgment: attribution, one switch at a time (14:27-14:36)

- `esd-work/d6/a10/attr.sh > esd-logs/d6-a10attr.log`, under bench.lock: on d6off (3896a05, every
  switch off), each workload against itself with one `SET bitbm25.<x> = on` (or `max_parallel_workers
  = -1`) prepended, ab 6, setup subtracted (the .open files carry the same SET). The four
  `-enable_*` files are gate-esd/sql's (checked: SET + the base file); the generic-order,
  max_parallel_workers and all-six files were made the same way in `esd-work/d6/a10/sql`.

| row | read_stream | index_only | join_limit_hint | pending_reuse | generic_order (C) | mpw -1 | all six |
|---|---|---|---|---|---|---|---|
| top10-or-clean | 1.0184 | 1.0045 | 1.0020 | 1.0001 | 1.0040 | 1.0000 | 1.0220 |
| plan-top10-or-clean | 1.0011 | 1.0113 | 1.0008 | 0.9999 | 1.0030 | 0.9999 | 1.0127 |
| top10-or-churned | 1.0165 | 1.0032 | 1.0007 | 1.0001 | 1.0004 | 0.9998 | 1.0231 |
| plan-top10-or-churned | 1.0002 | 1.0108 | 1.0003 | 1.0000 | 1.0031 | 1.0003 | 1.0134 |
| top10-and-clean | 1.0145 | 1.0065 | 1.0009 | 0.9997 | 0.9937 | 0.9968 | 1.0227 |
| plan-top10-and-clean | 1.0004 | 1.0115 | 0.9992 | 1.0003 | 1.0003 | 1.0000 | 1.0129 |
| top10-and-churned | 1.0084 | 1.0058 | 0.9994 | 0.9984 | 1.0007 | 1.0000 | 1.0253 |
| plan-top10-and-churned | 0.9990 | 1.0095 | 0.9998 | 0.9988 | 1.0033 | 1.0003 | 1.0132 |
| two-field-order | 1.0173 | 1.0038 | 0.9963 | 0.9989 | 1.0021 | 1.0022 | 1.0268 |
| plan-two-field-order | 1.0001 | 1.0092 | 1.0004 | 0.9996 | 1.0035 | 0.9980 | 1.0142 |
| two-field-other | 1.0125 | 1.0046 | 1.0009 | 1.0001 | 1.0018 | 0.9998 | 1.0217 |
| plan-two-field-other | 1.0003 | 1.0085 | 1.0005 | 1.0002 | 1.0043 | 0.9994 | 1.0126 |
| sparse | 1.0250 | 1.0057 | 0.9989 | 1.0006 | 0.9991 | 0.9994 | 1.0309 |
| plan-sparse | 1.0002 | 1.0094 | 1.0004 | 0.9998 | 1.0028 | 1.0005 | 1.0119 |
| count-or-clean | 1.0001 | 0.9990 | 0.9998 | 0.9997 | 0.9995 | 0.9994 | 0.9998 |
| plan-count-or-clean | 0.9996 | 0.9998 | 1.0012 | 1.0009 | 0.9996 | 0.9976 | 0.9983 |
| count-and-churned | 1.0006 | 0.9989 | 1.0008 | 0.9992 | 1.0003 | 0.9994 | 1.0003 |
| plan-count-and-churned | 1.0009 | 0.9982 | 0.9983 | 1.0004 | 1.0043 | 0.9991 | 0.9988 |

- The all-six column reproduces the compiled-defaults-on gate (top 10 1.0217-1.0309, top-10 planning
  1.0119-1.0142), so a SET and a compiled default cost the same, and the per-switch columns add up to
  it (read_stream + index_only + generic order ~ 2.4% on queries, index_only + generic order ~ 1.3% on
  planning).
- Pre-verdicts against A10's 1.005 (step 5 decides at the chosen defaults):
  - `enable_read_stream`: **over** on every top-10 query row, 1.0084-1.0250 (planning and count
    rows pass). If the wall clock gains, it is open item 5, the user's call.
  - `enable_index_only`: **over** on all seven top-10 planning rows, 1.0085-1.0115, and on three
    query rows (top10-and-clean 1.0065, top10-and-churned 1.0058, sparse 1.0057; within the 0.7%
    run-to-run spread). The planning cost is the index-only path's costing. If the wall clock gains, open item 5.
  - `enable_join_limit_hint` (max 1.0020), `enable_pending_reuse` (max 1.0009),
    `enable_generic_order_pushdown` (max 1.0043, plan-two-field-other and plan-count-and-churned),
    `max_parallel_workers = -1` (max 1.0022; inert here, det-setup's max_parallel_workers_per_gather
    is 0): **pass**. Generic order is within 0.07% of the limit; step 5 should repeat its rows.
- Ruling: the ledger's A10 note for step 5: run at the chosen defaults on a fresh install of the
  defaults commit against d6base (c2fa63d), and against d6off for the switches' own share; repeat
  any row within 0.7% of 1.005 (here the noise). Cost if wrong: a 1.005 verdict decided by noise.
- Kept for step 5: `gate-esd/pg-d6base`, `data-d6base` (1.7 GB), `pg-d6off`, `data-d6off` (1.5 GB).
  Removed: `pg-d6on`, `data-d6on` (the defaults commit will need its own install). `gate-esd/src`
  left detached at 3896a05, clean (it was at 0309218; setup.sh checks out what it installs).
- Removed `/Volumes/ExternalData/tmp-wave-3896a05` (`git worktree remove`): the images are built.
  If step 4 commits new defaults, the competitor images must be rebuilt at that commit (competitor
  mode refuses `--side-options`, so the 3896a05 images measure the compiled defaults, all off).


### Held for a freed machine (level 1, swap not growing), in order

Measured length: G2's gate took 6 h 45 min for 3 pairs (~2.25 h a pair), so `run.sh` at 5 pairs is
≥ 11 h a run, up to ~22 h if `more` extends to 10 pairs; two runs (off, on).

1. `PAUSE_F1BOT=1 /Volumes/ExternalData/esd-work/d6/run.sh off 3896a05 > esd-logs/d6-run-off.log 2>&1`
2. `PAUSE_F1BOT=1 /Volumes/ExternalData/esd-work/d6/run.sh on 3896a05 > esd-logs/d6-run-on.log 2>&1`
3. Per failure: `PAUSE_F1BOT=1 /Volumes/ExternalData/esd-work/d6/hh.sh 3896a05 bitbm25.<switch> <on> <off> <modules>`
   (~2-4 h each, by modules).
4. Set the defaults (scale.rs; README costs for each switch left off); commit on piece-es-d.
5. Competitor columns: `PAUSE_F1BOT=1 /Volumes/ExternalData/esd-work/d6/competitors.sh` (~7 h or
   more; rebuild both images at the defaults commit first if step 4 changed them:
   `BITBM25_REF=<c7> BITBM25_COMMIT=<c> BITBM25_DIR=<worktree> esd-work/locked.sh "<owner>" docker compose build paradedb`,
   then `docker compose --profile lead build lead`, ~6 min each from cache).
6. Writes against pg_search (~12 min each with setup): `PAUSE_F1BOT=1 esd-work/d6/writes-pg_search.sh reuse-on --ours-setting bitbm25.enable_pending_reuse=on`,
   then `writes-pg_search.sh default` if step 4's `enable_pending_reuse` default is off.
7. Quiet calibration (~1.5 h with pricing): `gate-esd/setup.sh install head <defaults commit>`,
   `gate-esd/calib.sh d6-quiet synthetic-500000`; any constant > 25% off: update, then
   `esd-work/check.sh 18|17 <log>`, `gate-esd/pricing/pricing.sh setup`, `pricing.sh run d6-quiet`.
8. A10 at the chosen defaults (~5 min; instruction counts, no quiet needed): install the defaults
   commit as `d6def`, `setup.sh data d6def`, `BASE=d6base:d6base HEAD=d6def:d6def gate.sh judged`,
   and `BASE=d6off:d6off HEAD=d6def:d6def gate.sh judged`.
9. fsync A/B/A/B (~1.5-2 h): `/Volumes/ExternalData/esd-work/d6/fsync/abab.sh > esd-logs/d6-fsync-abab.log 2>&1`.
