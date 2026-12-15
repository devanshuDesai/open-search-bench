# Step 5: Part A's four x86 rows, 3896a05 against fd58fc6

Machine: the step-4 VM (Intel Xeon, family 6 model 207, 4 vCPUs, no PMU), valgrind 3.22.0 callgrind.
Method: `docs/x86-count.md`'s bench_v2 step, unchanged. `bench` and `bench_v2` built at each revision
with `origin/cloud-pilot`'s `examples/bench_v2.rs`, rustc 1.100.0, `RUSTFLAGS` unset
(`.cargo/config.toml`'s `target-cpu=x86-64-v2`). From the cloud-pilot worktree (e4ab4fd):

    DET_JOBS=2 python3 bench/det/v2ab.py 1 "bins/fd58fc6/bench_v2 corpus.txt 100000 q-v2.tsv" \
      "bins/3896a05/bench_v2 corpus.txt 100000 q-v2.tsv" --out runs/v2

One whole run a side, both at once (`cloud/d6-x86/cloud/x86-v2.sh`). It ran beside step 4's callgrind
runs; load does not change a callgrind count.

Start 2026-12-15T10:32:13Z, end 11:45:30Z. Exit 0. 109 workloads, max spread 0.0000.

Inputs (hashes as in `docs/x86-count.md`): `corpus.txt` 157097ec…, `q-v2.tsv` 0e1a8024…
Binary check (as `docs/x86-count.md`'s step 1): fd58fc6 0 `Lanes>::` symbols, 0 `paddusb` in `bench`
and `bench_v2`, 123 `popcnt`; 3896a05 0 `Lanes>::` symbols, 32 `paddusb` in `bench` and `bench_v2`,
189 `popcnt` (the same as 1923fd7 in the doc).

## The four rows

Threshold: queries ≤ 1.005. "Doc" columns: `docs/x86-count.md`'s bench_v2 table (1923fd7 = the SSE
`Lanes` head; 7262d7e = wave 4 with Part A).

| Row | fd58fc6 | 3896a05 | 3896a05 / fd58fc6 | Verdict | Doc: 1923fd7 / fd58fc6 | Doc: 7262d7e / fd58fc6 |
|---|---:|---:|---:|---|---:|---:|
| tin/matches/top10 | 3,337,543 | 3,409,932 | **1.0217** | over | 1.0212 | 1.0213 |
| qs-const/w0^=1/top10 | 3,590,191 | 3,671,022 | **1.0225** | over | 1.0222 | 1.0222 |
| tin/prefix4/top10 | 11,429,905 | 11,501,474 | **1.0063** | over | 1.0059 | 1.0056 |
| qs-boost/(w0-w1)^-0.5/count | 17,547,889 | 17,727,897 | **1.0103** | over | 1.0102 | 1.0102 |

All four stay over 1.005 at 3896a05, by about the same amount as at 1923fd7 (+0.0001 to +0.0005).
No other row of the 109 is over 1.005. fd58fc6's counts here equal the doc's to the instruction on
56 of 109 rows (for example two-field/order-field/top10, 17,108,548, and tin/matches/top10, 3,337,543).
On the four rows, fd58fc6 differs from the doc by at most 27 instructions. The largest difference on
any row is 0.10% (covered/keyword-in/count, 193,606 fewer here). 3896a05 counts 1,052 to 3,848 more
instructions than the doc's 1923fd7 on the four rows.

No row is within 0.1% of its threshold, so no row was repeated.

## Every row

`step5-raw/v2ab.log` (v2ab.py's output: A = fd58fc6, B = 3896a05, ratio, spread), and each run's
stdout in `step5-raw/`.
