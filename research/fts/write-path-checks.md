# Write-path checks for Designs 1 and 2: reader rebuild split, record size, analysis cost per insert

**Date:** 2026-12-12.
**Code:** pg_bitbm25 `09fdd1e` (`piece-es-d3`). The spike is on local branch `spike-wp-checks` in
`/Volumes/ExternalData/repos/bitbm25-wpcheck` (commits `5c8f2fb` and `747479c`). It
is not pushed.
**Machine:** Apple M4 (Mac16,10), 4 performance and 6 efficiency cores, 16 GB, macOS 27.2.1.
rustup rustc 1.100.0, release profile (LTO, one codegen unit).
**Load:** other agents' benchmarks ran during the runs. The 1-minute load average was 2.5–4.8
during engine timing and 2.95–3.03 during the Postgres runs. Swap held about 4.9 GB throughout.
Every timing run held `/Volumes/ExternalData/bench.lock`.

This answers the two risky assumptions in [write-path-techniques.md](write-path-techniques.md),
section 3, Design 1, and measures the insert-side cost that Design 1 adds.

**Conventions**

- Times are medians over repeated runs, with min–max in parentheses. Instructions are retired
  instructions of the measuring process (`proc_pid_rusage`, `ri_instructions`), the counter the
  A10 gate's `measure.c` uses.
- Per-row values are a measured total divided by its row count.
- Anything computed from a model, or from measurements of a different quantity, is marked
  **(estimate)**.
- Rows come from the write benchmark (`bench/writes.py`, seed 0): 8 writer pools of
  `corpus.synthetic(2000, seed=500+w)`, interleaved 10 per writer as the benchmark commits them.
  That gives 16,000 rows, 353 bytes of text on average (p50 293, p99 1,233), 79.3 tokens and 56.7
  distinct terms per row.
- The benchmark's index is `USING bitbm25 (body) WITH (tokenizer = 'whitespace')`, which is
  analyzer `whitespace case=fold accents=fold maxtoken=256`. The index's default analyzer, with no
  tokenizer option, is `standard case=fold accents=fold maxtoken=256`. Positions are off in both.
- "Pending size" is the flush threshold, `max_mutable_segment_size`. The row count at each size is
  the number of benchmark rows whose pending bodies first exceed it: 1,445 rows at 512 KB, 2,933 at
  1 MB, 5,824 at 2 MB and 11,645 at 4 MB.

## Check 1: what a reader's pending rebuild spends its time on

### Method

`examples/wp_checks.rs` runs the reader's code path outside Postgres:

1. It packs the rows into pending pages exactly as `pg/src/pending.rs` format 2 encodes them: a
   24-byte head, the `OwnedRow` body, a CRC32, 8,144 usable bytes a page, entries never spanning
   pages.
2. It scans them as `read_pending` does: it copies each page, checks the CRCs, then runs
   `OwnedRow::decode`.
3. It builds them as `build_pending` does: `Builder` with the descriptor's options (one text field,
   no columns), then `add_row` per row, then `finish`.

The spike adds phase timers inside `seg::Builder`, behind the `wpcheck` feature:

| Phase | Covers |
|---|---|
| analysis | `for_each_token` in `add_row` |
| row sort | `commit`'s `by_text.sort_unstable_by` |
| hash/push | the rest of `commit`: dedup, the term hash map, varint postings |
| names sort | `assemble`'s `names.sort_unstable` |
| term encode | `assemble`'s per-term decode and `write_term` |

The timers cost under 1%: timed 130.1 ms against 128.9 ms untimed at 4 MB.

For the pre-analyzed path, the spike adds `Builder::add_analysed`. It takes one row's doclen and its
sorted unique `(term, tf)` list, optionally with positions, and does the hash lookup or insert and
the varint pushes. It does no analysis, no sort, no dedup and no second hash pass. The records are
packed into the same pages, then scanned and built. Variants:

| Variant | Measures |
|---|---|
| `decode` | page scan, CRCs and `OwnedRow::decode` only |
| `analysis_only` | the analyzer alone over every row |
| `today_total` | decode plus the full build, as a reader does today |
| `pre_scan` | scanning pre-analyzed records |
| `pre_total` | scanning plus building from pre-analyzed records |
| `*_pos` | the same with positions on |

There are 11 repetitions per size.

`sim` replays one pending list's life, from 0 rows to the flush threshold, in tail moves of `batch`
rows. It times each policy's work per move, using the same code:

| Policy | What a reader does at each move |
|---|---|
| `full` | rebuild everything from raw rows (today, reuse off, the default) |
| `reuse` | today's `bitbm25.enable_pending_reuse`: a base plus a delta rebuilt from the base's tail, with `view.rs`'s rule (rebuild the base when the delta would outgrow it) |
| `pre_full` | `full` over pre-analyzed records |
| `pre_reuse` | `reuse` over pre-analyzed records |
| `pre_lsm_rebuild` | O(new): a new part from the records new since the last move; equal-size parts rebuilt from their records (binary counter) |
| `pre_lsm_merge` | as above, but equal-size parts merged with `bitbm25::Merge` |
| `pre_append_bound` | one `Builder` kept open; only `add_analysed` of the new records, no `finish`; a floor, since the result isn't queryable |

Batches:

- **Batch 80** is the benchmark: 8 writers commit 10 rows on one schedule (`start + k × 50 ms`
  each), so the tail moves in about 20 bursts a second.
- **Batch 10** is the same 1,600 rows/s with unsynchronized writers: every transaction is its own
  move, 160 moves a second.
- **Batch 1** is single-row autocommit inserts: 1,600 moves a second.

There are 5 repetitions at batch 80 and 3 at batch 10 and batch 1.

Cross-check: the knob runs' reader profiles (`gate-esd3/knobs/logs/k-*.reader0.sample.txt`, 8×8,
reuse on, release build), split by inclusive samples.

### Raw: the rebuild split (whitespace analyzer, the benchmark's index)

Values are ms, median of 11 (min–max).

| Pending | Rows | today_total | decode | analysis | row sort | hash/push | names sort | term encode | pre_total | pre_total / today |
|---|---|---|---|---|---|---|---|---|---|---|
| 512 KB | 1,445 | 18.22 (17.90–19.10) | 0.18 | 2.60 | 6.24 | 5.51 | 0.92 | 2.51 | 6.32 (6.18–6.57) | 0.35 |
| 1 MB | 2,933 | 34.66 (34.26–35.23) | 0.37 | 5.34 | 12.34 | 10.28 | 1.41 | 4.56 | 11.20 (11.02–11.41) | 0.32 |
| 2 MB | 5,824 | 67.89 (65.88–68.49) | 0.75 | 10.75 | 24.65 | 20.26 | 2.00 | 8.51 | 20.68 (20.40–20.98) | 0.30 |
| 4 MB | 11,645 | 131.90 (129.22–135.69) | 1.54 | 20.92 | 49.60 | 39.12 | 2.59 | 16.14 | 38.32 (37.33–39.04) | 0.29 |

The phase columns come from `builder_timed`, medians of 11. Load was 2.5–2.6.

Shares of the timed build, as percentages:

| Pending | analysis | row sort | hash/push | names sort | term encode |
|---|---|---|---|---|---|
| 512 KB | 14.5 | 34.8 | 30.7 | 5.1 | 14.0 |
| 1 MB | 15.7 | 36.2 | 30.1 | 4.1 | 13.4 |
| 2 MB | 16.2 | 37.1 | 30.5 | 3.0 | 12.8 |
| 4 MB | 16.1 | 38.1 | 30.1 | 2.0 | 12.4 |

Per row and per instruction at 4 MB:

| Variant | µs/row | instructions/row |
|---|---|---|
| decode | 0.13 | 1,963 |
| analysis_only | 1.67 | 28,752 |
| analysis_sort | 5.79 | 81,266 |
| today_total | 11.33 | 163,007 |
| pre_scan | 0.06 | 619 |
| pre_total | 3.29 | 49,008 |
| today_total_pos | 12.08 | 176,491 |
| pre_total_pos | 4.39 | 64,710 |

In `pre_build_timed` at 4 MB, hash/push is 17.24 ms (46%), names sort 2.57 (7%) and term encode
16.16 (43%).

With the default analyzer (`standard`) at 4 MB:

- today_total 139.79 ms (138.69–141.58); analysis 29.23 ms, which is 21%.
- pre_total 38.29 ms (37.79–40.39), 0.27 of today.
- At 512 KB analysis is 19%, and pre_total is 0.33 of today.
- Load was 2.6–2.8. The full table is in `bench/wpcheck/logs/split_std.summary`.

Profile cross-check, as shares of inclusive samples under `build_pending`, the same at every size:

| Pending | analysis | commit | of which row sort | assemble |
|---|---|---|---|---|
| 4 MB | 12% | 67% | 32% | 19% |
| 2 MB | 12% | 65% | 31% | 21% |
| 1 MB | 12% | 64% | 32% | 23% |
| 512 KB | 12% | 64% | 31% | 23% |

That agrees with the timers: analysis is a small part, and sort plus hash is two thirds.

### Raw: cost per tail move over one pending life (whitespace)

**Batch 80** (synchronized, the benchmark). Values are ms per move, median of 5; instructions per
move are in millions, in brackets.

| Pending | full | reuse | pre_full | pre_reuse | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|---|---|---|---|
| 512 KB | 10.25 [153] | 4.04 [61] | 3.84 [62] | 1.62 [26] | 1.98 [33] | 1.19 [20] | 0.171 [2.8] |
| 1 MB | 19.06 [278] | 6.56 [98] | 6.53 [105] | 2.47 [41] | 2.33 [39] | 1.36 [23] | 0.160 [2.5] |
| 2 MB | 35.74 [519] | 11.49 [169] | 11.79 [182] | 4.05 [66] | 2.68 [44] | 1.51 [25] | 0.155 [2.3] |
| 4 MB | 68.88 [991] | 21.15 [307] | 21.20 [322] | 7.09 [112] | 2.96 [49] | 1.65 [27] | 0.145 [2.0] |

- Spread across runs was at most 3%.
- Load was 2.8–4.6, highest at 4 MB.
- Parts per query: `reuse` averaged 1.8–2.0 (at most 2). The LSM policies averaged 2.1, 2.5, 3.0
  and 3.5 parts from 512 KB to 4 MB (at most 4, 5, 6 and 7).

**Batch 10** (unsynchronized, 160 moves/s). Values are ms per move, median of 3.

| Pending | reuse | pre_reuse | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|---|---|
| 512 KB | 2.91 | 1.13 | 0.473 | 0.281 | 0.023 |
| 1 MB | 5.34 | 2.01 | 0.506 | 0.295 | 0.020 |
| 2 MB | 10.18 | 3.63 | 0.552 | 0.315 | 0.020 |
| 4 MB | 19.72 | 6.67 | 0.586 | 0.330 | 0.018 |

- Spread was at most 0.5%. Load was 3.2–4.2.
- The LSM policies averaged 3.5–4.9 parts per query, at most 7–10.

**Batch 1** (single-row inserts, 1,600 moves/s). Values are ms per move, median of 3.

| Pending | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|
| 512 KB | 0.075 [1.37] | 0.048 [0.82] | 0.002 [0.04] |
| 1 MB | 0.080 [1.42] | 0.049 [0.84] | 0.002 [0.04] |
| 2 MB | 0.084 [1.50] | 0.052 [0.88] | 0.002 [0.03] |
| 4 MB | 0.089 [1.55] | 0.053 [0.90] | 0.002 [0.03] |

- Instructions per move are in millions, in brackets. Spread was at most 4%.
- The 1-minute load was 4.7–4.8. The 15-minute load was 7.7, after another agent's benchmark.
- The LSM policies averaged 5.1–6.6 parts per query, at most 10–13.
- `reuse` and `pre_reuse` were not run at batch 1: at about 3–20 ms per move they would take
  minutes per repetition, and they already saturate at batch 10.

### Derived: reader cost per new row, per query, and the slowdown (estimate)

**Per new row per reader, at batch 80 (estimate).** This is the cost per move divided by 80, in µs:

| Pending | full | reuse | pre_reuse | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|---|---|---|
| 512 KB | 128 | 50.5 | 20.2 | 24.7 | 14.9 | 2.1 |
| 1 MB | 238 | 81.9 | 30.9 | 29.1 | 16.9 | 2.0 |
| 2 MB | 447 | 144 | 50.6 | 33.5 | 18.8 | 1.9 |
| 4 MB | 861 | 264 | 88.6 | 36.9 | 20.7 | 1.8 |

Today's policies grow with the pending size, because each move rebuilds O(pending rows). The LSM
policies grow only with log(pending rows).

**Calibration against the benchmark.** In the 4 MB knob run, reader0 spent 84% of its samples
under `build_pending`. The sim's `reuse` at 20 moves/s accounts for 0.42 s/s. The ratio, k ≈ 2.0
(estimate), is efficiency cores, 16 busy backends on 10 cores, and page access the sim doesn't
pay. At 2 MB, 1 MB and 512 KB, k is 2.6, 2.2 and 3.5 (estimate).

**Where a reader's time goes in the knob runs** (reader0, 10 s `sample`, shares of the thread's
samples; `bench/wpcheck/profshare.py`):

| Pending | `build_pending` | `Search::ranked` | Planner selectivity | Idle | Segments, max | Flushes |
|---|---|---|---|---|---|---|
| 4 MB | 84% | 8% | 0% | 3% | 30 | 94 |
| 2 MB | 60% | 22% | 1% | 6% | 60 | 163 |
| 1 MB | 29% | 44% | 2% | 8% | 116 | 299 |
| 512 KB | 29% | 39% | 8% | 7% | 165 | 235 |

**Slowdown model (estimate).**

- From the knob runs: today's slowdown S (reference q/s ÷ write-phase q/s), and the share f of
  reader time under `build_pending`.
- Assume the number of rebuilds per second stays the same. A cheaper policy with cost ratio r
  against `reuse` then gives S' = max(1, (1 − f)·S / (1 − r·f)).
- The rebuild factor 1 / (1 − r·f) is the slowdown the pending builds alone cause. It is the
  quantity the research's 1.4–1.6× refers to.

| Pending | S today, measured | f | Non-rebuild floor (1 − f)·S | pre_reuse | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|---|---|---|---|
| 512 KB | 3.39 | 0.29 | 2.42 | 2.73 (1.13) | 2.81 (1.16) | 2.64 (1.09) | 2.45 (1.01) |
| 1 MB | 3.48 | 0.29 | 2.47 | 2.77 (1.12) | 2.75 (1.11) | 2.63 (1.06) | 2.49 (1.01) |
| 2 MB | 3.95 | 0.60 | 1.57 | 1.99 (1.27) | 1.83 (1.16) | 1.70 (1.09) | 1.58 (1.01) |
| 4 MB | 5.19 | 0.84 | 0.86 | 1.19 (1.39) | ≈1.0 (1.13) | ≈1.0 (1.07) | ≈1.0 (1.01) |

Each policy cell is S' (estimate), with the rebuild factor in parentheses. Today's default, reuse
off, measured 10.7× at 4 MB (D3's 8×8-off run). The model has `full` saturated at every size.

**Unsynchronized commits (estimate).** Here the rebuild factor is 1 / (1 − B), where B is moves/s ×
cost per move × k = 2.0. "Saturated" means B ≥ 1: the reader never catches up.

| Pending, moves/s | reuse | pre_reuse | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|---|---|
| 512 KB, 160/s | 12.2× | 1.55× | 1.18× | 1.10× | 1.01× |
| 1 MB, 160/s | saturated | 2.73× | 1.19× | 1.10× | 1.01× |
| 2 MB, 160/s | saturated | saturated | 1.21× | 1.11× | 1.01× |
| 4 MB, 160/s | saturated | saturated | 1.23× | 1.12× | 1.01× |
| 512 KB, 1,600/s | — | — | 1.31× | 1.18× | 1.01× |
| 1 MB, 1,600/s | — | — | 1.34× | 1.18× | 1.01× |
| 2 MB, 1,600/s | — | — | 1.36× | 1.19× | 1.01× |
| 4 MB, 1,600/s | — | — | 1.39× | 1.20× | 1.01× |

In the 1,600/s rows, `reuse` and `pre_reuse` were not run; they already saturate at 160/s.

**Pending time per query at 1,600 rows/s with 8 readers (estimate).** These are ms of reader wall
time per query: the rebuild seconds per second divided by queries per reader per second. Each cell
gives the value at today's measured rate, then at the reference rate.

| Pending | q/s per reader, measured / reference | reuse | pre_reuse | pre_lsm_rebuild | pre_lsm_merge | pre_append_bound |
|---|---|---|---|---|---|---|
| 512 KB | 1,433 / 4,858 | 0.200 / 0.059 | 0.080 / 0.024 | 0.098 / 0.029 | 0.059 / 0.017 | 0.008 / 0.002 |
| 1 MB | 1,386 / 4,823 | 0.210 / 0.060 | 0.079 / 0.023 | 0.074 / 0.021 | 0.043 / 0.012 | 0.005 / 0.002 |
| 2 MB | 1,201 / 4,748 | 0.502 / 0.127 | 0.177 / 0.045 | 0.117 / 0.030 | 0.066 / 0.017 | 0.007 / 0.002 |
| 4 MB | 903 / 4,685 | 0.925 / 0.178 | 0.310 / 0.060 | 0.129 / 0.025 | 0.072 / 0.014 | 0.006 / 0.001 |

A reference query takes 0.21 ms of reader wall time.

**Not modelled:**

- The search cost of more pending parts per query (LSM: 3–5 on average, up to 7–10). The table above
  shows what segment count costs: the search grows from 8% of reader0's samples at 4 MB (30
  segments) to 39–44% at 512 KB–1 MB (116–165 segments).
- Positions: they add about 34% to the pre-analyzed build (`pre_total_pos` against `pre_total`).

**What remains in stage 1a, per new row:**

- Scanning the records: 0.06 µs.
- A hash lookup or insert per distinct term, plus the varint pushes: 1.5 µs. Together with the scan,
  that is `pre_append_bound`'s 1.8–2.1 µs per row.
- Making the rows queryable. In a full build that is the names sort and term encode, 1.6 µs per row.
  In the LSM policies it is the per-move `finish` and the merges, which are 90% of `pre_lsm_merge`'s
  cost: 20.7 µs per row against the 1.8 µs floor at 4 MB, batch 80.
- No row sort remains. The inserter's record is already sorted and unique.

### Implications

**Design 1**

- **Tokenization does not dominate the reader's rebuild.** It is 12–16% of the rebuild with the
  benchmark's whitespace analyzer and 19–21% with `standard`. Sort and hash dominate: 65–68%.
- **Design 1's record format still removes most of the rebuild**, because the inserter also does
  the sort and the dedup. A reader builds 11,645 pre-analyzed rows in 0.29 of today's time and 0.30
  of today's instructions (0.35 at 512 KB). So the win is bigger than the research guessed, but for
  a different reason.
- **Inserters must write sorted, deduplicated records.** A raw token stream would leave the row sort,
  which is 38% of the rebuild.
- **Stage 1a over today's base-plus-delta structure (`pre_reuse`)** is about 1.4× from rebuilds at
  4 MB (estimate), under the benchmark's synchronized bursts. That matches 1.4–1.6×.
  - It still costs O(delta) per move, not O(new rows).
  - It saturates at 2–4 MB once commits are unsynchronized (estimate).
- **Stage 1a as an O(new) structure (`pre_lsm_*`)** brings the rebuild factor to 1.06–1.16× at
  every size with synchronized commits. With unsynchronized ones it is 1.10–1.23× (estimate).
- **Sort and hash of new rows are not the bottleneck there.** The floor without assembly is 1.8 µs
  per row (estimate). Making new rows queryable costs the rest, which is the case for Earlybird-style
  appendable tail chunks, piece 4.
- **At 512 KB–1 MB, rebuilds are only 29% of reader time.** The rest of today's 3.4× is segment
  count. A cheaper tail can't fix that; a larger threshold (piece 6) and a bound on segments
  (Design 2 or 3) can.

**Design 2**

- A cheaper tail lets the threshold rise, which means fewer flushes and fewer segments.
- The flush's analysis disappears too, since today's flush does the same build as `pre_full`. At
  4 MB the flush build would take 38 ms instead of 132 ms (both the engine-only build, not the
  flush's I/O).

## Check 2: record size, as a WAL proxy

### Method

`wp_checks sizes` encodes each benchmark row in four formats and packs the 4 MB list's rows into
8,144-byte pages, as `pending.rs` does. Each entry has the format-2 head (24 bytes) and CRC
(4 bytes) around the body.

| Format | Body |
|---|---|
| today | `OwnedRow::encode`, exactly as `pending.rs` stores it |
| pre, no positions | varint doclen, varint n, then per term varint length, bytes, varint tf |
| pre, front-coded | as above, but each term stores the length of its prefix shared with the previous term, then the suffix |
| pre, positions | as "pre, no positions", plus per term tf delta-varint positions |

The analyzers are the benchmark's (`whitespace`) and the default (`standard`). They produce the same
sizes on these rows.

The actual WAL was also measured, because it was cheap:

- **Server.** A copy of `gate-esd3/pg-head`: release Postgres 18.7 (`-O2`, no assertions) with
  pg_bitbm25 at `003929b`, whose `pg/` and `src/` match `09fdd1e`. It ran with a fresh data
  directory in the spike's work directory, on port 29657 with sockets in the work directory and no
  TCP. Settings: fsync off and jit off as the benchmark has them, autovacuum off, no checkpoint
  inside a measurement.
- **Per run:**
  1. A fresh table `t (id bigint primary key, body text)`, with or without the benchmark's index.
  2. `CHECKPOINT`.
  3. 200 warm-up inserts.
  4. 2,000 single-row autocommit INSERTs of random benchmark rows: pgbench, `-M prepared`, one
     client.
  5. The WAL between two `pg_current_wal_insert_lsn()` readings, split by resource manager with
     `pg_walinspect`.
- Five runs of each kind. No flush happened inside a run: 2,200 pending rows, about 780 KB.

### Raw

Per row over 16,000 rows (bytes), and totals for the 4 MB list (11,645 rows):

| Format | Entry mean | p50 | p99 | Ratio to today | List entry bytes | List pages |
|---|---|---|---|---|---|---|
| today (`OwnedRow`) | 389.0 | 329 | 1,269 | 1.000 | 4,520,835 | 575 |
| pre, no positions | 369.5 | 322 | 1,085 | 0.950 | 4,295,475 | 545 |
| pre, front-coded | 304.7 | 272 | 821 | 0.783 | 3,543,228 | 445 |
| pre, positions | 453.1 | 387 | 1,453 | 1.165 | 5,265,840 | 672 |

Bodies alone, without the 28 bytes of head and CRC, average 361.0, 341.5, 276.7 and 425.1 bytes. No
row needed an overflow chain.

WAL per single-row INSERT, median of 5 runs (min–max):

| | With the index | Without |
|---|---|---|
| WAL bytes per INSERT | 995 (994–1,016) | 533 (530–537) |
| Index's Generic WAL record per row | 436 | — |
| Index's full-page images per row | 27 | — |

The index's share is 462 bytes per row. The heap, btree, transaction and sequence records are the
same with and without it. Pending bodies averaged 357 bytes per row in these runs (entry about 385).
So the Generic record carries the entry plus about 51 bytes (estimate): the record header, two
block references (the tail page and the metapage), and the metapage's changed bytes.

### Derived (estimate)

Each format's index WAL is its entry, plus the measured 51-byte overhead, plus the full-page-image
share scaled by its page count:

| Format | Index WAL per row | Ratio | Whole INSERT | Ratio |
|---|---|---|---|---|
| today | 468 | 1.00 | 995 | 1.00 |
| pre, no positions | 447 | 0.96 | 975 | 0.98 |
| pre, front-coded | 377 | 0.81 | 905 | 0.91 |
| pre, positions | 536 | 1.15 | 1,064 | 1.07 |

### Implications

**Design 1**

- **Pre-analyzed records are not larger than raw text** on this corpus. Without positions they are
  5% smaller (0.95× per entry), because folding and dedup remove more than the tf and length bytes
  add.
- **Front coding** the sorted terms takes them to 0.78×.
- **Positions cost 1.17× per entry**, and 1.07× of a whole INSERT's WAL (estimate).
- **WAL is not a reason to avoid Design 1.** It would be on corpora with longer words or few
  repeats. Check against a real corpus before relying on 0.95×: the synthetic text repeats words
  more than prose does.

**Design 2**

- A 4 MB pending list is 575 pages today: 545 without positions, 445 front-coded, 672 with
  positions.
- Chunk sizing by bytes carries over unchanged.

## Check 3: analysis cost per row, by analyzer, against an INSERT

### Method

`wp_checks analyzers` times, per row, two things:

1. The analyzer alone, as `add_row` runs it (`for_each_token` into the row's buffer).
2. Design 1's whole insert-side work: analysis, the sort and dedup into `(term, tf)`, and the record
   encode, without positions and with them.

There are 11 passes over the rows. The p50, mean and p99 are over rows within the median pass, and
instructions are per row. All analyzers use `case=fold accents=fold maxtoken=256`.

Text:

- **English:** the benchmark rows.
- **CJK:** text already on disk, with nothing downloaded. Each language gets 400 rows of about 420
  bytes, assembled from sentences in the analysis crates' sources and tests:
  - Chinese: 39 sentences, 1,974 bytes, from `jieba-rs` and the project's fixtures.
  - Japanese: 153 sentences, 10,852 bytes, from lindera's README_ja and tests.
  - Korean: 34 sentences, 821 bytes, from lindera and the fixtures.
- These sources are small, so sentences repeat across rows. Per-byte costs are fair. Caches inside
  the analyzers may make them slightly optimistic.

`chinese_convert` is measured as `convert=t2s`, both on `chinese_compatible` and on `jieba`.
`lindera_zh` was skipped, as asked. Dictionary loading on a backend's first use is excluded.

INSERT latency comes from the Postgres runs of check 2: single-row autocommit INSERT, one client,
fsync off. The write reports have no single-row latency, only the benchmark's 10-row transactions,
so it was measured.

### Raw

| Analyzer | Text | Bytes/row | Tokens/row | Analysis p50 / mean / p99 µs | ns/byte | Instructions/row | Design 1 insert work p50 / mean / p99 µs | With positions, mean µs |
|---|---|---|---|---|---|---|---|---|
| `whitespace` (benchmark) | en | 353 | 79.3 | 1.46 / 1.74 / 6.12 | 5.1 | 28,784 | 6.62 / 8.09 / 29.5 | 8.65 |
| `standard` (default) | en | 353 | 79.3 | 1.96 / 2.37 / 8.21 | 6.8 | 48,349 | 7.21 / 8.82 / 32.0 | 9.31 |
| `standard stem=english stop=english` | en | 353 | 79.3 | 6.96 / 8.39 / 29.1 | 23.9 | 204,650 | 12.25 / 14.85 / 52.8 | 15.39 |
| `icu` | en | 353 | 79.3 | 2.58 / 3.09 / 10.3 | 8.9 | 60,152 | 7.75 / 9.40 / 33.5 | 9.92 |
| `icu` | zh | 418 | 75.1 | 10.92 / 11.95 / 19.3 | 28.6 | 288,762 | 14.88 / 16.27 / 26.8 | 16.70 |
| `icu` | ja | 425 | 54.5 | 9.04 / 9.39 / 16.1 | 22.1 | 212,108 | 12.75 / 13.23 / 22.5 | 13.54 |
| `jieba` | zh | 418 | 102.5 | 11.92 / 12.76 / 20.5 | 30.4 | 313,843 | 16.88 / 18.18 / 28.9 | 18.63 |
| `chinese_compatible convert=t2s` | zh | 418 | 124.6 | 18.67 / 20.25 / 31.9 | 48.5 | 475,861 | 25.58 / 27.99 / 45.8 | 28.66 |
| `jieba convert=t2s` | zh | 418 | 103.3 | 26.17 / 28.47 / 44.6 | 68.1 | 650,013 | 31.46 / 34.05 / 53.8 | 34.59 |
| `lindera_ja` | ja | 425 | 67.5 | 14.33 / 14.85 / 23.5 | 34.9 | 333,843 | 19.33 / 20.15 / 32.7 | 20.46 |
| `lindera_ko` | ko | 372 | 73.4 | 29.04 / 29.36 / 33.4 | 79.2 | 714,249 | 32.54 / 32.92 / 37.7 | 33.31 |
| `standard` | zh | 418 | 126.0 | 6.83 / 7.40 / 11.8 | 17.8 | 184,522 | 13.42 / 14.74 / 24.4 | 15.37 |

- Load was 3.4–3.8.
- A separate English-only run at load 3.9–4.1 agreed to within 3%.

Single-row INSERT, in µs, median over 5 runs of 2,000 (min–max):

| | p50 | p99 |
|---|---|---|
| With the benchmark's index (today: raw text appended) | 19 (16–20) | 40 (36–48) |
| Without an index | 16 (16–21) | 30 (28–142) |

- Load was 2.95–3.03.
- Some runs of both kinds had isolated stalls of 120–195 ms, which inflate the mean, not the
  percentiles.

### Derived: INSERT slowdown under Design 1 (estimate)

The slowdown is (INSERT + Design 1's insert work) ÷ INSERT, taking p50 with p50 and p99 with p99.

| Analyzer | Single-row INSERT p50 | p99 | 10-row non-flushing INSERT, D2b's 0.40 ms | Benchmark transaction, p50 2.2–3.6 ms |
|---|---|---|---|---|
| `whitespace` | 1.35× | 1.74× | 1.17× | 1.02–1.03× |
| `standard` | 1.38× | 1.80× | 1.18× | 1.02–1.03× |
| `standard` + English stemming and stop words | 1.64× | 2.32× | 1.31× | 1.03–1.06× |
| `icu`, English | 1.41× | 1.84× | 1.19× | 1.02–1.03× |
| `icu`, Chinese | 1.78× | 1.67× | 1.37× | 1.04–1.07× |
| `icu`, Japanese | 1.67× | 1.56× | 1.32× | 1.04–1.06× |
| `jieba` | 1.89× | 1.72× | 1.42× | 1.05–1.08× |
| `chinese_compatible convert=t2s` | 2.35× | 2.14× | 1.64× | 1.07–1.12× |
| `jieba convert=t2s` | 2.66× | 2.34× | 1.79× | 1.09–1.14× |
| `lindera_ja` | 2.02× | 1.82× | 1.48× | 1.05–1.09× |
| `lindera_ko` | 2.71× | 1.94× | 1.81× | 1.09–1.15× |
| `standard`, Chinese | 1.71× | 1.61× | 1.34× | 1.04–1.06× |

The CJK texts are about 420 bytes against English's 353. Scale by ns/byte for other lengths.

### Implications

**Design 1**

- **For the English analyzers, a bare single-row INSERT gets 1.35–1.64× slower at p50**
  (estimate). That is 6.6–12.3 µs on 19 µs.
- **CJK analyzers make it 1.7–2.7× slower.**
- **In the benchmark's 10-row transactions, Design 1 costs 2–15%** (estimate), because commit and
  heap work dominate there.
- **For simple analyzers the sort, not the analysis, is most of the insert-side cost**: 1.5 µs of
  analysis inside 6.6 µs for `whitespace`. Deduplicating with a small hash map before sorting the
  57 unique terms, or a cheaper comparator, would cut it.
- **The work moves rather than grows.** The flush and every reader do the same analysis and sort
  today: 8 readers × 11.3 µs × each rebuild.
- **Dictionary loading on first use** (jieba, lindera) moves into the first INSERT of each backend.
  It already happens in readers and the flusher today. It was not measured here.

**Design 2**

- An inserter's step (a few ms) dwarfs Design 1's per-row cost. Pacing α by bytes is unaffected.

## Decision inputs

1. **Stage 1a alone is enough, if it is O(new rows). Sort and hash don't force stage 1b.**
   - **Tokenization is a minor part of the reader's rebuild**: 12–16% with the benchmark's analyzer,
     19–21% with `standard`. Sort and hash are 65–68%.
   - **Design 1 still wins**, because the inserter's sorted unique record takes the row sort and the
     dedup with it. A reader's build drops to 0.29–0.35 of today's time.
   - **Stage 1a built on today's base-plus-delta rule (`pre_reuse`)** lands at about 1.4× from
     rebuilds at 4 MB with the benchmark's synchronized commits (estimate), which is inside
     1.4–1.6×.
     - It saturates at 2–4 MB with unsynchronized commits (estimate).
   - **Stage 1a built as "only the records new since my last look"** (an LSM of small parts, or an
     appendable chunk) brings the rebuild factor to 1.06–1.16× synchronized and 1.10–1.23×
     unsynchronized at 1,600 rows/s (estimate).
     - With single-row autocommit inserts (1,600 moves/s) the factor is 1.18–1.20× for merged parts and
       1.31–1.39× for rebuilt parts (estimate).
   - **What's left per new row** is about 1.8 µs of scan, hash and push (estimate). Making the rows
     queryable costs 10–25× that (batch 80 to batch 1), so an appendable structure that needs no assembly matters more
     than sharing.
   - **Stage 1b removes the 8× duplication of that O(new) work.** At 1,600 rows/s and 4 MB that is
     0.5–0.8 of a core across 8 readers with LSM parts, or 0.05 with an appendable structure, shared
     down to an eighth (estimate).
     - With single-row inserts it is 1.35 cores, against 0.17 shared (estimate).
     - That is an efficiency and memory win that grows with readers × write rate. The benchmark's
       latency target doesn't need it.
   - **Today's slowdown at 512 KB–1 MB is mostly segment count**, not rebuilds. Even a free tail
     leaves about 2.4× there (estimate), so Design 1 needs the larger threshold (piece 6) or
     Design 2/3 to fix small thresholds.
2. **Record size against today's pending entry**, on the benchmark rows:
   - 0.95× without positions (369.5 against 389.0 bytes per row);
   - 0.78× front-coded;
   - 1.17× with positions.

   Measured WAL per single-row INSERT is 995 bytes with the index and 533 without. The index's share
   is 462. With pre-analyzed records the whole INSERT would be 0.98× without positions, 0.91×
   front-coded and 1.07× with positions (estimate).
3. **INSERT slowdown per analyzer under Design 1** (estimate), single-row autocommit at p50, against
   19 µs:

   | Analyzer | Slowdown |
   |---|---|
   | `whitespace` | 1.35× |
   | `standard` | 1.38× |
   | English stemming | 1.64× |
   | `icu`, English | 1.41× |
   | `icu`, Chinese | 1.78× |
   | `icu`, Japanese | 1.67× |
   | `standard`, Chinese | 1.71× |
   | `jieba` | 1.89× |
   | `lindera_ja` | 2.02× |
   | `chinese_compatible convert=t2s` | 2.35× |
   | `jieba convert=t2s` | 2.66× |
   | `lindera_ko` | 2.71× |

   In the benchmark's 10-row transactions the cost is 1.02–1.15×.

## Spike code (branch `spike-wp-checks`, not pushed)

In `/Volumes/ExternalData/repos/bitbm25-wpcheck`:

- `Cargo.toml`: the `wpcheck` feature and the `wp_checks` example. The example requires the
  feature.
- `src/seg.rs`, everything behind `cfg(feature = "wpcheck")`:
  - `pub mod wpcheck`: six phase timers on `mach_absolute_time`, active only when switched on.
  - Timers in `Builder::add_row`, `commit` and `assemble`.
  - `Builder::add_analysed`, which adds a pre-analyzed row to a one-field builder.
- `src/lib.rs`: re-exports `seg::wpcheck` under the feature.
- `examples/wp_checks.rs`: the commands `split`, `sim`, `sizes` and `analyzers`. It also replicates
  the pending-page encode and scan, the record formats and the reader policies.
- `bench/wpcheck/`, the scripts:

  | Script | Does |
  |---|---|
  | `lock.sh` | holds the bench lock |
  | `gen_rows.py`, `cjk_rows.py` | make the input rows |
  | `build.sh` | builds the example |
  | `timing.sh`, `timing_b1.sh` | the engine runs |
  | `pg_run.sh`, `pg_setup.sql`, `pg_ins.sql` | the Postgres WAL and latency runs |
  | `summarize.py` | summarizes the engine logs |
  | `profsplit.py` | splits the knob profiles |
  | `derive.py` | computes every (estimate) in this file |

- `bench/wpcheck/logs/`: the raw TSVs and summaries behind every table here.

Run:

```sh
build.sh
lock.sh "<why>" timing.sh
lock.sh "<why>" pg_run.sh 5 2000
python3 -I derive.py
```

The work directory is `/Volumes/ExternalData/wpcheck-work`.

## Caveats

- **Load.** Other agents' benchmarks shared the machine, at load 2.5–4.8. Spreads are small (≤4%),
  but absolute times may be up to about 10% slow against an idle machine. Ratios are robust.
- **The model.** Per-query and slowdown figures come from a model calibrated on one reader's 10 s
  profile and the knob runs' throughput. They are directional to perhaps ±30%.
- **Postgres.** Its WAL and latency runs used a copy of `gate-esd3/pg-head`, not a copied pgrx home
  (`pgrx-wp`). pgrx's own Postgres builds are debug builds, so pg-head gives latencies that mean
  something. Nothing was installed into any shared install, nothing was downloaded, and the server
  was stopped and its data directory removed.
- **Text.** The CJK texts are small and repetitive, and the English rows are synthetic.
