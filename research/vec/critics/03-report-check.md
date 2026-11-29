# 03 — REPORT.md checked against the log, the code and the two critiques

Checked 2026-11-27 against `results/log.tsv` (484 rows, last 22:01:40), `results/suite.out`,
`results/JOURNAL.md`, critics 01 and 02, `engine/` and `lab/vec/pgbench.py`, `baselines.py`,
`pg.sh`, `suite.sh`. Nothing was built or run; one small script tabulated the log. Line numbers
are REPORT.md's unless a file is named. "MB" in the log is MiB (`size >> 20`).

Verdict in one paragraph: every latency and recall in the tables matches a log row to the digit
shown. The errors are in ranges and sizes (a 117 s build left out, an index size from the wrong
VectorChord index, a unit mix), in two summary sentences that compare across runs or recalls
without saying so, in a handful of statements about tests and method that the code does not
support, and in numbers that have no row at all (everything in-process for the engine crate).

## A. Corrections, most important first

1. **Build range leaves out the slowest build** (l.23, l.126, l.269). The log has six proven
   builds at 1M: 42.3 s (20:32:01), 41.3 (20:37:43), **117.0 (20:52:10)**, 49.1 (20:55:06),
   102.0 (21:23:49), and 66.2 on the copy with columns (21:34:39). Critic 02 B0 named the 117 s.
   - l.23: `built in 41-102 s (HNSW 616 s, VectorChord 135-151 s, pg_pinecone 131 s)` ->
     `built in 41-117 s on ten cores (HNSW 616 s with two workers, VectorChord 135 s, pg_pinecone 131 s)`
   - l.126: `41-102 s (four builds)` -> `41-117 s (six builds)`
   - l.269: `(proven's 1M build took 41, 49, 66 and 102 s)` -> `(proven's 1M build took 41, 42, 49, 66, 102 and 117 s)`

2. **The filter bullet compares runs of two methods on two tables** (l.18-21). 0.63 ms is the
   21:38 run on the copy with real columns (three passes, 100 queries). 13.9 ms and 13.3 ms are
   single-pass runs at 20:49:18 and 20:38:08 on the main table, where proven itself took 1.44-1.94 ms
   (20:38:04, 20:52:20, 20:55:13). The table at l.148-155 says "earlier runs, single pass"; the
   bullet does not, and neither shows proven's number from those runs. It also drops the 1-in-10
   results of those two engines, where they are close (HNSW iterative 0.955 in 3.13 ms, 20:49:34;
   VectorChord 0.964 in 4.35 ms, 20:38:14; proven 3.68-12.4 ms in the same runs).
   - Old: `HNSW with iterative scan 13.9 ms for 0.95 recall, VectorChord with prefilter 13.3 ms for 0.989. Only an HNSW index built for that one filter value is in the same range (0.996 in 0.76 ms).`
   - New: `An HNSW index built for that one filter value is in the same range (0.983 in 0.39 ms, 0.996 in 0.76 ms). HNSW's iterative scan (0.95 in 13.9 ms) and VectorChord's prefilter (0.989 in 13.3 ms) were measured only in earlier single-pass runs on the main table, where proven took 1.4-1.9 ms. With one row in 10 passing the gaps close: proven 2.68 ms, the partial HNSW index 0.986 in 1.55 ms, and in the earlier runs HNSW iterative 0.955 in 3.1 ms.`
   - Add to the table at l.151: `| proven, same runs | 1.000 | 1.4-1.9 ms |`, and the 1-in-10 column.

3. **"Proven still serves the most queries"** (l.237) is at unequal recall, and false for the
   exact mode. Proven's 3,385 is at 0.9825, the lowest recall of the three (0.9865, 0.9905); its
   exact mode serves the fewest (549). HNSW's 5.0x is against a one-client run of 330 (22:01:27,
   pass medians 2.52/3.00/4.88); the same setting gave 405 at 21:24:28, which makes it 4.0x.
   "Bounded by memory traffic" was not measured (JOURNAL K06 says the one-thread scan is *not*
   purely memory-bound).
   - New: `At 80 lists proven serves the most queries, at the lowest recall of the three; its exact mode serves the fewest. It scales the least; memory traffic is our guess, not a measurement. HNSW's 5.0x rests on a noisy one-client run (330 a second; 405 half an hour earlier, which gives 4.0x).`

4. **The novelty sentence** (l.36-39) omits the closest prior work critic 01 named and keeps a
   word critic 02 asked to earn. See section C, R6.
   - New: `What we did not find elsewhere is the combination, measured: two-sided bounds from int8 codes (argued in comments and tested, not proven) at 768 and 1,536 dimensions on a CPU, handed to Postgres as lower bounds so the executor's own recheck produces the sequential scan's order, with int4/int8 filters applied before the bound-driven scan (measured at 1% and 10% selectivity). Closest outside Postgres: CertEx and Zarc (half-precision PCA codes with a rounding certificate, exact, on GPU; filters in Zarc), the VA+-file, Panorama with an IDSelector. Inside: pg_turbovec (same recheck flag, no bound) and pg_pinecone (a filter column; exact only for narrow filters). Closed-source Postgres services could not be checked.`

5. **The exactness sentence has no carve-outs** (l.6-7; `engine/README.md` l.4-6). Critic 02 A4
   cites README:4-5 by line and says it "needs that carve-out"; neither file changed.
   - Old (l.6-7): `whose default answer is the exact one: an index scan returns the same rows as ORDER BY embedding <=> $1 LIMIT k without an index.`
   - New: `whose default answer is meant to be the sequential scan's: on every query tested, an index scan returned the same rows as ORDER BY embedding <=> $1 LIMIT k without an index. NULL vectors and, under cosine, zero vectors are not indexed, so a LIMIT larger than the indexed rows returns fewer; rows at equal distance may come back in another order.`
   - README l.4-6: the same two additions.

6. **Sizes** (l.126, l.128, l.197).
   - l.128: `4,081 MB` -> `4,112 MB`. 4,081 is the 1,000-list index (20:34:35); every VectorChord
     latency in the table is from the 2,000-list index (21:27:05, 4,112 MB). `135-151 s` mixes
     the two: 135.0 s at 2,000 lists, 150.9 s at 1,000.
   - l.126: `821 MB, and an 859 MB cache file` -> `821 MB of pages and a cache file of the same bytes (819 MB): 1.6 GB on disk`.
     859 is decimal megabytes (859 bytes a row), 821 is MiB; the cache file is the pages' payload
     (`store.rs:416-420`), not 38 MB more. No log row carries either figure for the file.
   - l.197: `82 MB` -> `84 MB` (21:29:45, the index the 21:48 queries ran on; 82 MB was the
     20:27:04 build without filter columns).

7. **The pruning counts mix two modes** (l.93-94). 32,000 / 400 / 60 are from the kernel row at
   20:07:03 (`rows_per_level=[1000000, 31593, 418, 65]`, `past_all_levels=57.7`,
   `host_fetches=0.0`: the prototype scoring survivors from the vectors). "17 to return" is from
   the bounds-only mode the engine ships, 20:07:44: `[1000000, 37061, 539, 84]`, 74.8, 16.5.
   - New: `On Cohere 1M (the lab prototype, 100 queries), of every million rows 37,000 outlast the first 128 bytes, 540 the second level, and about 75 all four; recomputing those with unrounded weights leaves 17 to return for k = 10.`
   - README l.41: `97% of rows are dropped` -> `96%` (37,061 survive).

8. **The method sentence is not true of every row** (l.106-107, l.267). `pgbench.py:216-219`:
   the sequential scan and the b-tree get one timed pass of 20 queries and no untimed pass. The
   1M sequential scan (1,035 ms, 20:36:11) predates the method.
   - Add after l.107: `The sequential scan and the b-tree are one timed pass of 20 queries with no warm-up and parallel query off; the 1M sequential scan is from an earlier run.`
   - l.267: `100 or 200 of them` -> `100 or 200 of them (20 for the sequential scan and the b-tree)`.

9. **`check.sql` has two filters, not three** (l.68; JOURNAL P04). `check.sql:17`: no filter,
   `id % 100 = 7`, and `id % 100 = 7 AND id >= 2000 AND id < 15000`.
   - `for both operators and three filters` -> `for both operators, unfiltered and with two filters`.
   - The "0 of about 120 differ" result has no saved output in `results/`; say when it was run.

10. **What the tests cover** (l.53-56). `tests/exact.rs:71-78`: bounds and top k are checked on 5
    to 3,000 rows at 3 to 300 dimensions, so first levels 16 and 48 wide only; the 128- and
    256-wide first levels of 768 and 1,536 d (`build.rs:46-47`, `scan.rs:142`) are never run by a
    test. 6,000 rows is the filter test (`exact.rs:144-167`): L2 only, no bound assertions, and
    "one in 7,000" of 6,000 rows is one row. Scales 3e-9 and 2e9 are L2 at 32 d; cosine is tested
    at scales 1 and 0.01.
    - New: `(L2 and cosine, L2 at scales from 3e-9 to 2e9, padded dimensions, 5 to 3,000 rows, up to 300 dimensions); a filtered search returns the top 10 of the rows that pass (L2, 6,000 rows, from half of them to one row);`
    - Add to l.260: `No test runs at 768 or 1,536 dimensions or with the widened tolerance Postgres uses.`

11. **In-process numbers for the engine crate have no log row** (l.49, l.245-248, l.28-29).
    `provenlab` prints and does not log. `4.3 ms`, `0.9825 in 0.67 ms`, `0.996 in 0.99 ms` are in
    JOURNAL P06 only; `25 s` in JOURNAL P01 only; **`0.9505 in 0.46 ms` is in neither**. Log them
    or mark them "not in the log". l.245 `below 0.99 recall` -> `below about 0.995` (HNSW 0.993 in
    0.64 ms against the kernel's 0.996 in 0.99 ms).

12. **Asserted causes stated as fact.**
    - l.29-30: `The order reverses inside Postgres because pgvector's HNSW pays the buffer manager on every hop and this index reads a mapped file.` ->
      `The order reverses inside Postgres; we think because pgvector's HNSW pays the buffer manager on every hop and this index reads a mapped file, which we did not measure. pgvector also ran with m = 16 where Faiss ran with M = 32.`
      (Critic 02, Part B: the mechanism "is asserted, not measured".)
    - l.184-185: `a fixed 0.15 ms or so`: no measurement; say "we estimate".
    - l.198: `About 0.2 ms of every number` -> `At most 0.15 ms`: the fastest row is 0.148 ms end
      to end (21:30:53).

13. **Scope of "Faster than both when asked for less"** (l.15). True on Cohere. On OpenAI the
    report's own l.183-185 says the others are level or ahead below 0.97.
    - Add: `On OpenAI's 1,536 dimensions that holds only above 0.97 recall.`
    - l.16-17: `0.996 in 1.28 ms, where HNSW needs ... 4.7 ms`: HNSW's 4.7 ms buys 0.994; its next
      setting (0.997) takes 7.8 ms. Say `4.7 ms for 0.994`. (Understates HNSW's cost; still unequal.)

14. **Noise** (l.265). `moved by 20-30% between runs` -> `moved by 20-30% between most runs and up to 3x`.
    Same setting in the log: proven exact 4.73-8.24 ms; one row in 10: 3.68, 4.59, 12.43 ms.

15. **`engine/README.md`.**
    - l.18: `-- the LIMIT a scan should prepare for (default 10)` -> `(default 0: the query's LIMIT, or 10 if the planner saw none)`. `engine/pg/src/lib.rs:25`, `am.rs:654-658`.
    - l.26: `and the row's squared norm` -> `and half the squared norm of the row less the mean`. `engine/src/lib.rs:59-61`, `build.rs:162`.
    - l.48: `(counted at under 3e-6)` -> `(counted at 3e-6 to 4e-6)`. Critic 02 A2 counts 3.0e-6 M at four levels and 4.2e-6 M at eight; `scan.rs:13` counts 2.9e-6.

## B. Every number, by section

"ok" means the report's figure is the log row's, rounded. Time is the row's.

| Report | Log | |
|---|---|---|
| seq scan 1M 1,035 ms | 1035.281, 20:36:11 | ok; one pass, 20 queries, old method |
| proven exact 4.78 | 4.779, 21:23:53 | ok, but not the latest: 4.731 at 22:01:07 |
| proven 40/80/160: 0.9505/0.9825/0.996, 0.60/0.85/1.28 | 0.601/0.851/1.277, 21:23:55-57 | ok; 80 lists latest is 0.828 at 22:01:12 |
| recall asked: 0.9295/0.974/0.9975, 0.57/0.75/1.72 | 0.566/0.747/1.716, 21:23:57-59 | ok |
| HNSW 1M, six settings | 0.808/1.325/2.468/4.688/7.816/11.773, 21:24:23-50 | ok; ef 160 latest is **3.001** at 22:01:27 |
| VectorChord 1M, four settings | 1.005/1.829/3.562/6.886, 21:27:28-38 | ok; probes 160 latest is 3.480 at 22:01:38 |
| builds: proven 41-102 s, 821 MB | see A1 | **mismatch** |
| HNSW 616 s, 3,905 MB | 616.1, 3905, 20:49:01 | ok; "two workers" is critic 02's derivation, not logged |
| VectorChord 135-151 s, 4,081 MB | 135.0 s / 4112 MB (21:27:05); 150.9 / 4081 (20:34:35) | **mismatch**, A6 |
| 859 MB cache file | none | **no row**, A6 |
| filters, columns: proven 0.63 / 2.68 | 0.625 (21:38:57) / 2.677 (21:44:57) | ok |
| pg_pinecone 31.8 / 110 | 31.764 (21:39:10) / 110.261 (21:45:43) | ok |
| b-tree 29.8 / 202 | 29.779 (21:39:36) / 201.731 (21:47:22) | ok; 20 queries, one pass |
| partial HNSW, six cells | 0.389/0.758/2.669; 0.762/1.550/4.388 | ok |
| builds on the copy 66 / 252, 254 / 1.8, 40 | 66.2 / 251.9, 254.3 / 1.8, 40.3 | ok |
| HNSW iterative 0.950, 13.9 | 13.910, 20:49:18 | ok |
| VectorChord prefilter 0.915/0.989, 5.5/13.3 | 5.510, 13.273, 20:38:07-08 | ok; 1,000-list index; probes 20 took 10.7 ms in the same run |
| seq scan with filter 49.8 | 49.833, 20:38:11 | ok |
| pg_pinecone unfiltered, four rows; 131 s, 130 MB | 1.060/1.470/3.219/6.202, 21:58:26-42 | ok |
| OpenAI: all rows | 863.749; 4.656; 1.032/1.345/1.836; 0.780/0.979/1.536; HNSW 0.933...11.700; VectorChord 0.741...4.749 | ok |
| OpenAI builds 66-85 s, 786; 503 s, 3,906; 197 s, 4,096 | 66.3, 85.3; 503.0 (21:15:57); 197.3 | ok; HNSW's worker count unstated (built before `suite.sh` rebuilt others with workers) |
| 100k: all rows | 134.265; 0.837; 0.393/0.457/0.613; HNSW 0.755...6.459; VectorChord 0.437...2.386 | ok; seq scan was 89.7 ms at 20:27:09 |
| 100k builds 4-7 s, 82 MB; 46 s (113 s); 9.5 s | 4.0 / 84 MB (21:29:45); 45.6, 113.3; 9.5 | size **mismatch**, A6; "seven workers" is the request in `pgbench.py:129-131`, not logged |
| LIMIT 100: all rows; 0.893 | 6.787; 2.267/2.994/3.561; 4.309/7.907/11.243; 2.569/4.376/8.306; 0.8926 | ok |
| filter with no column: 15.0; 1.81/2.99; 1.98/6.98 | 15.044; 1.813/2.988; 1.978/6.980, 22:00:29-59 | ok |
| eight clients | 202/549, 1090/3385, 330/1636, 280/1254, 22:01:07-40 | ok; ratios 2.72, 3.11, 4.96, 4.48 |
| Faiss HNSW 0.34/0.64/1.23; Panorama 16.9; flat 65.7; RaBitQ 0.77/1.25 | baseline rows 20:05:08-09, 19:55:59, 19:55:41, 20:06:30-31 | ok |
| 32,000 / 400 / 60 / 17 | kernel rows 20:07:03 and 20:07:44 | mixed, A7 |

No row anywhere in the log: the crate's 25 s build, 4.3 ms, 0.67 ms, 0.99 ms (journal only) and
0.46 ms (nowhere); 859 MB; the 0.15 ms rotation; the 0.2 ms client cost; worker counts; the
`check.sql` result; 16 GB, the core counts and "in swap"; pg_pinecone 0.13.0 and the VectorChord
commit (`pgbench.py` records no versions); "5 ms a million rows ... half a second at 100M" is an
extrapolation from one size.

Selection: the harness logs the median of three passes (`pgbench.py:228-229`), not the best. The
tables quote the 21:23-21:27 pass and the eight-client table the 22:01 pass of the same settings;
by the latest-row rule four cells change (above), the largest against HNSW's favour (2.47 -> 3.00).

## C. Sentences that claim novelty, primacy or exactness

REPORT.md:

- **R1, l.1** "proven: an exact nearest-neighbour index for pgvector columns". Critic 01, claim 1:
  "'Exact' means 'same as Postgres's scan', not mathematically exact"; "The crate being named
  `proven` does not help." Allowed only with l.6-7 fixed (A5).
- **R2, l.6-7** "whose default answer is the exact one: an index scan returns the same rows as
  `ORDER BY ... LIMIT k` without an index." Critic 01 allows "returns the same top-k as a
  sequential scan" with "bound-checked; equal to brute force on every query tested". Critic 02 A4
  wants the NULL / zero-vector carve-out; B7: "Duplicate vectors make ... 'same rows as a
  sequential scan' unachievable in principle." **Not allowed as worded.**
- **R3, l.35-36** "It is not a new algorithm. The pruning rule is Faiss Panorama's (and FEXIPRO's
  before it); the executor protocol is GiST's; filter columns beside the codes are in
  pg_pinecone." Matches critic 01's verdicts on claims 1, 2 and 4. **Allowed.**
- **R4, l.36-39** "What we did not find elsewhere is the combination, measured: deterministic
  two-sided bounds from int8 codes at embedding dimensions, ... with filters applied before the
  bound-driven scan at any selectivity." Critic 01, claim 3: "Holds only after substantial
  narrowing"; allowed form names "CertEx (fp16, one level, GPU), VA+-file ..., FEXIPRO ...,
  Panorama" and says "on CPU". CertEx is its "runner-up" most damaging item and is nowhere in the
  report. Claim 2: "Among Postgres vector indexes I could read"; "closed-source systems could not
  be checked". Claim 4: Panorama's `IDSelector` and Zarc already do a bound-driven exact scan
  under a filter outside Postgres. Critic 02 C3: "Make 'deterministic' true or stop saying it"
  (the code fixes are in; the tests that try to break it at 768 d and up are not). "At embedding
  dimensions" is now allowed: OpenAI 1,536 d was run. "Measured ... at any selectivity" is two
  selectivities, equality only. **Not allowed as worded**; see A4.
- **R5, l.96-101** the recheck protocol and who sets the flag. Matches critic 01's allowed wording
  for claim 2, minus "closed-source systems could not be checked". **Allowed** with that added.
  "the result is the sequential scan's": as R2.
- **R6, l.12, l.18** "Exact, and fast for exact", "Filters stay exact", "pg_pinecone (also exact
  there)". Allowed with R2. Note pg_pinecone also scored 1.000 at one row in 10 (21:45:43), so no
  row here shows the "exact at any selectivity" difference critic 01 left to claim.
- **R7, l.237** "Proven still serves the most queries". Run after both critiques. Unequal recall; A3.
- **R8, l.247** "Exact search is where it leads: 4.3 ms against 16.9 ms for Faiss Panorama".
  Critic 01, claim 1.7: "The probabilistic route is faster ... The kernel's 16x over Faiss flat at
  1M buys determinism, not speed. Position it that way." **Allowed only scoped** to the exact
  methods run; PQR-Search and a RaBitQ full scan were not. (Fair points: Panorama ran on
  PCA-rotated data, `baselines.py:50-51`, and the IVF variant critic 01 asked for is in the log
  and slower, 18.9 ms at 19:57:18.)
- **R9, l.258, l.260** "a measurement, not a guarantee"; "No proof on paper." What both critics
  asked for. **Allowed.**

engine/README.md:

- **E1, l.4-6** "an index scan returns exactly the rows `ORDER BY embedding <-> $1 LIMIT k`
  returns without an index". Critic 02 A4 names these lines. **Not allowed as worded**; A5.
- **E2, l.14-15** `-- exact` comments. As E1.
- **E3, l.28** "those numbers bound a row's true distance from both sides after any number of
  levels"; **l.43** "Searching every list makes the returned set contain the true top k". Critic
  02: "The bound's algebra is right"; critic 01: "'bound-checked and tested', not 'proven'".
  Allowed because l.49-50 says there is no written proof and l.48-49 states the domain.
- **E4, l.46-48** "Stored norms are rounded up or down as their use needs ... (counted at under
  3e-6)". Critic 02 A2 called the earlier form "false in letter for `rho` and `half.next_up()`";
  both are fixed (`build.rs:140-147`, `scan.rs:325`). The count disagrees with critic 02's; A15.
- **E5, l.57-61** the protocol, with no claim that nobody else uses it. **Allowed.**
- **E6, l.16, l.74-77** `proven.recall`, qualified as critic 01 asked. **Allowed.**

Outside the two files, same wording, same verdict as E1: `engine/pg/src/am.rs:7-8` and `:20`,
`engine/pg/src/lib.rs:1-2`, top-level `README.md` ("returns exactly what a sequential scan would").

## D. Statements about the code that the code does not support

| Statement | Code |
|---|---|
| l.68 "three filters" | `check.sql:17`: unfiltered and two filters |
| l.53-56 tests "5 to 6,000 rows", scales, filters | `tests/exact.rs:71-78, 144-167`; A10 |
| l.106-107 "once untimed and three times timed" for every setting | `pgbench.py:216-219`: one timed pass of 20 for seqscan and btree |
| l.267 "100 or 200" queries | `pgbench.py:217`; log `nq=20` |
| l.109-110 VectorChord "its documented cosine recipe" | `pgbench.py:44` sets `residual_quantization = true`; note 01 l.237 reads the docs that way; critic 02 B3 says VectorChord's own tests pair `true` with L2 and `false` with cosine and asks for a `false` run. None in the log |
| l.227-228 one client and eight "queries a second" as one measure | one client is 1000 / mean latency (`pgbench.py:231`); eight is wall clock including the Python loop (`:188`). Small, and against the fast settings |
| README l.18 `proven.k` "(default 10)" | `lib.rs:25` default 0; `am.rs:654-658` |
| README l.26 "the row's squared norm" | `lib.rs:59-61`, `build.rs:162`: half of \|row - mean\|^2 |
| l.85 the bound as printed | `scan.rs:211` also adds 1e-5 (\|a\| bmax + bmax^2) for float arithmetic, and uses bmax for \|b\| |
| `scan.rs:172-174` "If any row was ruled out, one of them comes last"; JOURNAL C01 "Fixed" | `scan.rs:299-301` drops a row without recording it. Rare (a search whose every late row fails that check); costs a second search, not a wrong answer. The rest of critic 02's A5-1 is fixed (`am.rs:472-484`) |

Supported as written: inserts to a WAL-logged delta scored exactly (`store.rs:236-274`,
`am.rs:438-460`); vacuum marks rows and scans skip them (`store.rs:342-391`, `am.rs:451, 609-612`);
`REINDEX` rebuilds; int4/int8 with five comparisons (`am.rs:54-57`); the recall ladder
(`am.rs:169-209, 560-564`); LIMIT from the planner, then 4x (`am.rs:372, 651-659`); storage twice
(`store.rs:220-229, 446-476`); NEON only (`scan.rs:77`); eight processes (`pgbench.py:175-177`);
line counts; pgrx 0.20.1.

## E. What a careful reader would find misleading, and caveats the report leaves out

Unequal comparisons, beyond A2, A3 and A13:

- l.23 build times: proven on ten cores (rayon, ignores `max_parallel_maintenance_workers`),
  HNSW at 1M with two workers. The table says "two workers"; the bullet and the proven row do not
  say ten. At 100k, where HNSW had seven, the ratio is about the same (46 s against 4-7 s).
- l.22 "821 MB ... (HNSW 3.9 GB ...)": on disk it is 1.6 GB (critic 02 B6: "table + 1.6 GB
  against table + 3.9 GB"). The bullet's last sentence says "stored twice"; put the 1.6 GB there.
  l.255 "six times the size of pg_pinecone's" is twelve on disk.
- l.28 "about twice as fast ... at 0.98": Faiss at 0.9765 against the kernel at 0.9825.
- l.140-143: the b-tree baseline had no warm-up pass and 20 queries; proven had one and 100.

Caveats in the critiques that the report omits:

- **No L2 run.** Every measurement is cosine on unit vectors (`prepare.py` normalizes); the `<->`
  path has no benchmark (critic 02 B5). The report offers both operators and never says so.
- **pgvectorscale was not run** on filters (critic 02 B8: "the closest Postgres competitor"), nor
  correlated filters, ranges, or selectivities other than 1% and 10%.
- **VectorChord `residual_quantization = false`** not run (critic 02 B3); **HNSW m = 32 and
  halfvec** not run (B2; l.268 mentions m = 16 only).
- **Nothing after build was timed**: no insert, update or vacuum workload (critic 02 B5). Vacuum
  holds the metapage's exclusive lock for its whole pass, so scans and inserts wait
  (`store.rs:346`, critic 02 A6); the delta is copied into each backend's memory and scanned by
  brute force; rows over 4,080 dimensions cannot be inserted into a built index (`store.rs:238`).
- **Costs of the recheck protocol** (critic 01, claim 2): `SELECT ctid ... ORDER BY ... LIMIT`
  returns invalid ctids (README l.105 has it, REPORT does not); no index-only scans; a heap fetch,
  detoast and operator call per candidate.
- **"Exact" in the tables is recall 1.000 against float64 truth on 100-200 queries**, not equality
  with Postgres's own scan (critic 02 B7); that equality is tested only by `check.sql`, 20,000
  rows at 64 dimensions, queries drawn from the table, LIMIT 10, default settings.
- **Out-of-distribution queries**: l.267 says the queries are in distribution; it does not say
  the PCA pruning depends on it (critic 02 B5).
- **`fsync = off`** (`pg.sh`), no core pinning with four fast and six slow cores, one
  architecture (critic 02 B1, B5).
- **Rows cannot be tied to a code version**: the engine changed between rows (critic 02 B0).
  l.3-4 says "uncommitted"; say the tables span code changes (OpenAI exact went 12.8 -> 9.8 ->
  4.66 ms across three of them).
- **The probabilistic route** (critic 01, claim 1.7) and the trivial exact-through-an-index
  baselines critic 01 listed (pgvector IVFFlat with every list, pg_turbovec flat, PRISM) were not
  run. One is in the log unremarked: VectorChord at 100k with probes 320 of 316 lists, presumably
  every list, 0.9965 in 2.39 ms (21:48:45) against proven's exact 0.84 ms.
