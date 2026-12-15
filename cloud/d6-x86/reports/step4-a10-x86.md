# Step 4: A10's instruction gate on x86-64 (callgrind)

Machine: the cloud VM (Intel Xeon, family 6 model 207, 4 vCPUs, no PMU), valgrind 3.22.0 callgrind
through `origin/cloud-pilot`'s `bench/det` (e4ab4fd: `measure`, `fixseed.so`, `ab.py`).

Method: `laptop/gate-esd/gate.sh judged` and `laptop/d6/a10/attr.sh`, with 2 pairs a row (the brief),
not 6. Each row is one `ab.py 2` call: single-user `postgres --single` backends, `DET_JOBS=1`,
`DET_WARMUP=0`, setup (the `.open` file, median of 3) subtracted, medians of the 2 pairs.

- Installs (`gate-setup.sh`, `gate-install-on.sh`): copies of release 18.7, each built from one
  worktree path (`/home/dev/wb/gate/src`) with one `CARGO_TARGET_DIR`, rustc 1.100.0, `RUSTFLAGS`
  unset. d6base = c2fa63d; d6off = 3896a05 as is; d6on = 3896a05 with the five `ENABLE_*` statics
  `new(true)` and `MAX_PARALLEL_WORKERS` `new(-1)` (`install-on.sh`'s patch, `scale.rs` restored after).
- Data (`gate-setup.sh data`): `initdb -A trust -E UTF8 --locale=C`, fsync off, shared_buffers 128MB,
  autovacuum off, jit off, `max_parallel_maintenance_workers` 0, `max_parallel_workers_per_gather` 0,
  `default_statistics_target` 400; `bench.scale det-setup` under each side's own install (1.8 GB each).
- SQL (`gate-sql.sh`): `bench.scale det-sql` from this branch (its `bench/` equals osb 0d63f16's).
  `bench.scale check`: d6on all **ok**, d6off all **ok**, d6base judged **ok**. (The laptop's check
  failed only on five `plan-m6-order*` files; this `det-sql` makes no `m6` files.)
- `attr.sh`'s three made files (generic-order, `max_parallel_workers = -1`, all six) by `gate-attr-sql.sh`.
- `gate-runab.py` ran the 172 rows on 4 slots. Each slot had its own `cp -a` copies of the data
  directories it used (a single-user backend locks its data directory). Callgrind counts do not
  change with load.
- Rows within 0.1% of the threshold (|ratio − threshold| ≤ 0.001) were run again (`gate-repeats.sh`).
  The one row whose repeat crossed the threshold was run a third time.

Times (UTC, 2026-12-15): installs 10:16–10:28, data 10:28–10:30, SQL and checks 10:30–10:31, the
172 rows 10:31–11:54, repeats 11:54–12:02.

Raw outputs: `step4-raw/<group>/<file-a>__<file-b>[.repeatN].txt` (each pair and the medians) and the
driver logs.

## Summary

Thresholds: each judged query ≤ 1.005, its planning ≤ 1.005, REINDEX ≤ 1.03.

**c2fa63d → 3896a05 all-on: fails.** Over: top10-and-clean 1.0278, top10-and-churned 1.0282,
sparse 1.0235, top10-or-clean 1.0051 (1.0049, 1.0051, 1.0051: 2 of 3 runs over), and all seven top-10
planning rows (1.0184–1.0230). Pass: top10-or-churned 1.0040 (repeat 1.0040), two-field-order 0.9815,
two-field-other 1.0022, the four count rows 0.9990–1.0014, the four count-planning rows 0.9986–1.0025,
REINDEX 1.0007.

**3896a05 as is → 3896a05 all-on: fails.** Over: all seven top-10 query rows (1.0215–1.0328) and all
seven top-10 planning rows (1.0176–1.0183). Pass: the four count rows and the four count-planning rows
(0.9999–1.0000), REINDEX 1.0000.

**Per switch, on d6off (one SET on, against the same file without it):**

| Switch | top-10 queries (7 rows) | top-10 planning (7) | count queries (2) | count planning (2) | Rows over 1.005 |
|---|---|---|---|---|---|
| `enable_read_stream` | 1.0156–1.0236 | 0.9999–1.0008 | 0.9999–1.0000 | 1.0000–1.0007 | 7: every top-10 query row |
| `enable_index_only` | 1.0046–1.0074 | 1.0137–1.0149 | 0.9999–1.0000 | 1.0000–1.0007 | 11: every top-10 planning row; top10-and-clean 1.0074, top10-and-churned 1.0071, sparse 1.0071, two-field-order 1.0058 (repeat 1.0059) |
| `enable_join_limit_hint` | 1.0000 | 1.0000–1.0008 | 0.9999–1.0000 | 1.0000–1.0007 | 0 |
| `enable_pending_reuse` | 1.0000 | 1.0000–1.0008 | 0.9999–1.0000 | 1.0000–1.0007 | 0 |
| `enable_generic_order_pushdown` | 1.0013–1.0021 | 1.0039–1.0047 | 0.9999–1.0000 | 1.0001–1.0008 | 0 (four planning rows 1.0040–1.0047, repeats 1.0040–1.0047) |
| `max_parallel_workers = -1` | 1.0000 | 1.0000–1.0008 | 0.9999–1.0000 | 1.0000–1.0007 | 0 (inert: `max_parallel_workers_per_gather` is 0 here) |
| all six | 1.0215–1.0327 | 1.0176–1.0188 | 0.9999–1.0000 | 1.0001–1.0008 | 14: every top-10 query and planning row |

The all-six column agrees with the compiled-defaults comparison (3896a05 as is → all-on) to within
0.0010 on every row, and to within 0.0001 on every query row, so a SET and a compiled default cost
about the same here too. The two largest gaps (plan-two-field-other 1.0188 against 1.0178,
plan-count-and-churned 1.0008 against 0.9999) are on rows where any SET line reads 1.0007–1.0008. On the planning rows, the
four switches that change nothing else show the same ratio as one another (for example
plan-two-field-other 1.0008, plan-top10-or-churned 1.0004): that part does not depend on the switch.

Against the aarch64 figures (ledger), the per-switch ratios have the same pattern. `enable_index_only`
costs more on x86 top-10 planning (1.0137–1.0149 against 1.0085–1.0115). c2fa63d → all-on differs
most, because the base differs: on aarch64, d6off counted 1.1–1.7% under c2fa63d on every top-10 row.
On x86, c2fa63d (d6base) against d6off counts −0.24% on top10-and-clean, +0.06% on top10-and-churned,
+1.7% to +2.0% on the top10-or rows, +0.9% on sparse, +2.1% on two-field-other and +4.7% on
two-field-order.

## Gate: the judged rows (2 pairs a row, medians, setup subtracted)

Thresholds: each judged query ≤ 1.005, its planning ≤ 1.005, REINDEX (`build`) ≤ 1.03.
"aarch64" is the laptop's ratio (ledger, 6 pairs). Repeats are listed after the first run.

### c2fa63d (d6base) → 3896a05 all-on (d6on)

| row | A (median) | B (median) | x86 B/A | pairs | threshold | verdict | aarch64 |
|---|---:|---:|---:|---|---:|---|---:|
| top10-or-clean | 794,291,638 | 798,150,242 | 1.0049 | 1.0048 1.0049 | 1.005 | pass (within 0.1%: repeat) | 1.0084 |
| top10-or-clean (repeat1) | 794,067,690 | 798,106,802 | 1.0051 | 1.0051 1.0051 | 1.005 | **over** (within 0.1%: repeat) | 1.0084 |
| top10-or-clean (repeat2) | 794,068,424 | 798,122,810 | 1.0051 | 1.0051 1.0051 | 1.005 | **over** (within 0.1%: repeat) | 1.0084 |
| top10-or-churned | 828,315,472 | 831,665,886 | 1.0040 | 1.0040 1.0040 | 1.005 | pass (within 0.1%: repeat) | 1.0090 |
| top10-or-churned (repeat1) | 828,295,563 | 831,647,658 | 1.0040 | 1.0040 1.0040 | 1.005 | pass (within 0.1%: repeat) | 1.0090 |
| top10-and-clean | 505,491,152 | 519,547,657 | 1.0278 | 1.0278 1.0278 | 1.005 | **over** | 1.0064 |
| top10-and-churned | 529,994,014 | 544,926,498 | 1.0282 | 1.0282 1.0282 | 1.005 | **over** | 1.0070 |
| count-or-clean | 1,825,225,869 | 1,826,084,513 | 1.0005 | 1.0005 1.0005 | 1.005 | pass | 0.9923 |
| count-or-churned | 1,925,313,510 | 1,927,972,492 | 1.0014 | 1.0014 1.0014 | 1.005 | pass | 0.9936 |
| count-and-clean | 845,309,260 | 845,207,851 | 0.9999 | 0.9999 0.9999 | 1.005 | pass | 0.9871 |
| count-and-churned | 945,384,606 | 944,457,818 | 0.9990 | 0.9990 0.9990 | 1.005 | pass | 0.9909 |
| two-field-order | 672,679,386 | 660,257,326 | 0.9815 | 0.9815 0.9815 | 1.005 | pass | 1.0103 |
| two-field-other | 812,119,153 | 813,942,550 | 1.0022 | 1.0023 1.0022 | 1.005 | pass | 1.0074 |
| sparse | 533,376,946 | 545,890,482 | 1.0235 | 1.0234 1.0235 | 1.005 | **over** | 1.0108 |
| plan-top10-or-clean | 1,356,813,740 | 1,387,842,786 | 1.0229 | 1.0229 1.0229 | 1.005 | **over** | 1.0096 |
| plan-top10-or-churned | 1,323,807,806 | 1,350,862,300 | 1.0204 | 1.0204 1.0204 | 1.005 | **over** | 1.0127 |
| plan-top10-and-clean | 1,343,896,577 | 1,374,854,788 | 1.0230 | 1.0230 1.0230 | 1.005 | **over** | 1.0102 |
| plan-top10-and-churned | 1,313,399,036 | 1,338,919,976 | 1.0194 | 1.0194 1.0194 | 1.005 | **over** | 1.0107 |
| plan-count-or-clean | 1,070,515,952 | 1,070,846,086 | 1.0003 | 1.0003 1.0003 | 1.005 | pass | 0.9942 |
| plan-count-or-churned | 1,048,478,957 | 1,046,975,588 | 0.9986 | 0.9986 0.9986 | 1.005 | pass | 0.9970 |
| plan-count-and-clean | 1,058,517,146 | 1,061,158,559 | 1.0025 | 1.0025 1.0025 | 1.005 | pass | 0.9937 |
| plan-count-and-churned | 1,038,669,616 | 1,038,053,978 | 0.9994 | 0.9994 0.9994 | 1.005 | pass | 0.9974 |
| plan-two-field-order | 1,334,237,992 | 1,358,824,264 | 1.0184 | 1.0184 1.0184 | 1.005 | **over** | 1.0108 |
| plan-two-field-other | 1,328,565,780 | 1,358,587,157 | 1.0226 | 1.0226 1.0226 | 1.005 | **over** | 1.0120 |
| plan-sparse | 1,328,863,060 | 1,357,784,928 | 1.0218 | 1.0218 1.0218 | 1.005 | **over** | 1.0086 |
| build | 17,173,674,738 | 17,186,003,670 | 1.0007 | 1.0006 1.0009 | 1.03 | pass | 1.0011 |

### 3896a05 as is (d6off) → 3896a05 all-on (d6on)

| row | A (median) | B (median) | x86 B/A | pairs | threshold | verdict | aarch64 |
|---|---:|---:|---:|---|---:|---|---:|
| top10-or-clean | 778,839,622 | 798,146,133 | 1.0248 | 1.0248 1.0248 | 1.005 | **over** | 1.0272 |
| top10-or-churned | 814,145,922 | 831,661,728 | 1.0215 | 1.0215 1.0215 | 1.005 | **over** | 1.0232 |
| top10-and-clean | 506,708,575 | 519,559,596 | 1.0254 | 1.0254 1.0254 | 1.005 | **over** | 1.0217 |
| top10-and-churned | 529,674,317 | 544,930,529 | 1.0288 | 1.0288 1.0288 | 1.005 | **over** | 1.0260 |
| count-or-clean | 1,826,135,860 | 1,826,080,558 | 1.0000 | 1.0000 1.0000 | 1.005 | pass | 1.0002 |
| count-or-churned | 1,928,043,780 | 1,927,984,498 | 1.0000 | 1.0000 1.0000 | 1.005 | pass | 1.0008 |
| count-and-clean | 845,277,425 | 845,204,320 | 0.9999 | 0.9999 0.9999 | 1.005 | pass | 0.9974 |
| count-and-churned | 944,509,724 | 944,453,701 | 0.9999 | 0.9999 0.9999 | 1.005 | pass | 0.9984 |
| two-field-order | 642,748,176 | 660,257,345 | 1.0272 | 1.0272 1.0272 | 1.005 | **over** | 1.0292 |
| two-field-other | 795,488,671 | 813,938,596 | 1.0232 | 1.0232 1.0232 | 1.005 | **over** | 1.0231 |
| sparse | 528,574,745 | 545,890,394 | 1.0328 | 1.0328 1.0328 | 1.005 | **over** | 1.0286 |
| plan-top10-or-clean | 1,363,858,732 | 1,387,839,240 | 1.0176 | 1.0176 1.0176 | 1.005 | **over** | 1.0119 |
| plan-top10-or-churned | 1,326,593,135 | 1,350,862,289 | 1.0183 | 1.0183 1.0183 | 1.005 | **over** | 1.0145 |
| plan-top10-and-clean | 1,350,642,638 | 1,374,851,526 | 1.0179 | 1.0179 1.0179 | 1.005 | **over** | 1.0130 |
| plan-top10-and-churned | 1,314,884,173 | 1,338,934,410 | 1.0183 | 1.0183 1.0183 | 1.005 | **over** | 1.0126 |
| plan-count-or-clean | 1,070,985,892 | 1,070,842,256 | 0.9999 | 0.9999 0.9999 | 1.005 | pass | 1.0019 |
| plan-count-or-churned | 1,047,125,953 | 1,046,975,526 | 0.9999 | 0.9998 0.9999 | 1.005 | pass | 0.9993 |
| plan-count-and-clean | 1,061,306,884 | 1,061,158,378 | 0.9999 | 0.9999 0.9999 | 1.005 | pass | 0.9988 |
| plan-count-and-churned | 1,038,204,458 | 1,038,057,617 | 0.9999 | 0.9999 0.9999 | 1.005 | pass | 1.0062 |
| plan-two-field-order | 1,334,817,169 | 1,358,827,868 | 1.0180 | 1.0180 1.0180 | 1.005 | **over** | 1.0131 |
| plan-two-field-other | 1,334,812,020 | 1,358,594,470 | 1.0178 | 1.0178 1.0178 | 1.005 | **over** | 1.0135 |
| plan-sparse | 1,333,675,992 | 1,357,792,207 | 1.0181 | 1.0181 1.0181 | 1.005 | **over** | 1.0123 |
| build | 17,186,002,734 | 17,186,002,948 | 1.0000 | 1.0000 1.0000 | 1.03 | pass | 0.9998 |

## Attribution: d6off, one switch SET on at a time, then all (2 pairs a row)

Each cell: x86 B/A, then the aarch64 figure in brackets. Bold: over 1.005. A repeat shows as a second x86 figure.

| row | enable_read_stream | enable_index_only | enable_join_limit_hint | enable_pending_reuse | enable_generic_order_pushdown | max_parallel_workers | all |
|---|---:|---:|---:|---:|---:|---:|---:|
| top10-or-clean | **1.0186** [1.0184] | 1.0048 / 1.0048 [1.0045] | 1.0000 [1.0020] | 1.0000 [1.0001] | 1.0014 [1.0040] | 1.0000 [1.0000] | **1.0248** [1.0220] |
| plan-top10-or-clean | 1.0000 [1.0011] | **1.0137** [1.0113] | 1.0000 [1.0008] | 1.0000 [0.9999] | 1.0039 [1.0030] | 1.0000 [0.9999] | **1.0176** [1.0127] |
| top10-or-churned | **1.0156** [1.0165] | 1.0046 / 1.0046 [1.0032] | 1.0000 [1.0007] | 1.0000 [1.0001] | 1.0013 [1.0004] | 1.0000 [0.9998] | **1.0215** [1.0231] |
| plan-top10-or-churned | 1.0004 [1.0002] | **1.0145** [1.0108] | 1.0004 [1.0003] | 1.0004 [1.0000] | 1.0043 / 1.0044 [1.0031] | 1.0004 [1.0003] | **1.0184** [1.0134] |
| top10-and-clean | **1.0159** [1.0145] | **1.0074** [1.0065] | 1.0000 [1.0009] | 1.0000 [0.9997] | 1.0021 [0.9937] | 1.0000 [0.9968] | **1.0254** [1.0227] |
| plan-top10-and-clean | 0.9999 [1.0004] | **1.0139** [1.0115] | 1.0000 [0.9992] | 1.0000 [1.0003] | 1.0039 [1.0003] | 1.0000 [1.0000] | **1.0178** [1.0129] |
| top10-and-churned | **1.0197** [1.0084] | **1.0071** [1.0058] | 1.0000 [0.9994] | 1.0000 [0.9984] | 1.0020 [1.0007] | 1.0000 [1.0000] | **1.0288** [1.0253] |
| plan-top10-and-churned | 1.0000 [0.9990] | **1.0143** [1.0095] | 1.0000 [0.9998] | 1.0000 [0.9988] | 1.0040 / 1.0040 [1.0033] | 1.0000 [1.0003] | **1.0183** [1.0132] |
| two-field-order | **1.0197** [1.0173] | **1.0058** / **1.0059** [1.0038] | 1.0000 [0.9963] | 1.0000 [0.9989] | 1.0016 [1.0021] | 1.0000 [1.0022] | **1.0272** [1.0268] |
| plan-two-field-order | 1.0000 [1.0001] | **1.0142** [1.0092] | 1.0000 [1.0004] | 1.0000 [0.9996] | 1.0039 [1.0035] | 1.0000 [0.9980] | **1.0181** [1.0142] |
| two-field-other | **1.0172** [1.0125] | 1.0047 / 1.0047 [1.0046] | 1.0000 [1.0009] | 1.0000 [1.0001] | 1.0013 [1.0018] | 1.0000 [0.9998] | **1.0232** [1.0217] |
| plan-two-field-other | 1.0008 [1.0003] | **1.0149** [1.0085] | 1.0008 [1.0005] | 1.0008 [1.0002] | 1.0047 / 1.0047 [1.0043] | 1.0008 [0.9994] | **1.0188** [1.0126] |
| sparse | **1.0236** [1.0250] | **1.0071** [1.0057] | 1.0000 [0.9989] | 1.0000 [1.0006] | 1.0020 [0.9991] | 1.0000 [0.9994] | **1.0327** [1.0309] |
| plan-sparse | 1.0002 [1.0002] | **1.0144** [1.0094] | 1.0002 [1.0004] | 1.0002 [0.9998] | 1.0042 / 1.0042 [1.0028] | 1.0002 [1.0005] | **1.0183** [1.0119] |
| count-or-clean | 1.0000 [1.0001] | 1.0000 [0.9990] | 1.0000 [0.9998] | 1.0000 [0.9997] | 1.0000 [0.9995] | 1.0000 [0.9994] | 1.0000 [0.9998] |
| plan-count-or-clean | 1.0000 [0.9996] | 1.0000 [0.9998] | 1.0000 [1.0012] | 1.0000 [1.0009] | 1.0001 [0.9996] | 1.0000 [0.9976] | 1.0001 [0.9983] |
| count-and-churned | 0.9999 [1.0006] | 0.9999 [0.9989] | 0.9999 [1.0008] | 0.9999 [0.9992] | 0.9999 [1.0003] | 0.9999 [0.9994] | 0.9999 [1.0003] |
| plan-count-and-churned | 1.0007 [1.0009] | 1.0007 [0.9982] | 1.0007 [0.9983] | 1.0007 [1.0004] | 1.0008 [1.0043] | 1.0007 [0.9991] | 1.0008 [0.9988] |

