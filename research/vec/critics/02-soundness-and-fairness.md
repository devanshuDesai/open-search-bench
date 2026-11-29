# 02 — Soundness and benchmark fairness (adversarial)

Reviewed 2026-11-27, 20:50–21:15. Read: `engine/src/{lib,build,scan}.rs`, `engine/tests/exact.rs`,
`engine/pg/src/{am,store,lib}.rs`, `engine/pg/sql/check.sql`, `lab/vec/{prepare,pgbench,baselines,common}.py`,
`results/JOURNAL.md`, `results/log.tsv` (through line 309), `program.md`, pgvector 0.8.7
(`src/vecutils.c`, `src/vector.c`, `Makefile`), Postgres 18.7 (`nodeIndexscan.c`, `planner.c`,
`allpaths.c`, `relfilenumbermap.c`), VectorChord at `0768657`.

Method: reading and hand derivation, plus one pure-Python script of a few hundred float operations
(appendix). **Nothing was built or run**: no cargo, no Postgres, no benchmark. Every bug below is
"by reading" and is marked with how sure I am.

The sources changed under me while I read (`scan.rs`, `am.rs`, `pgbench.py`, the journal and the
log all moved between 20:50 and 21:10; `engine/`, `lab/`, `research/` are untracked in git). Line
numbers are those of the files at 21:11. That is itself finding B0.

## Summary

- The bound's algebra is right. In exact arithmetic every term is a true upper bound, `rest`/`rho`
  pair correctly at every level, `known` accumulates correctly, the i32 dot cannot overflow, and
  the weight rounding cannot exceed t/2. I could not break it mathematically.
- It is **not** "rigorous rather than guarded by a constant" (JOURNAL P01). Four quantities are
  rounded the unsafe way or computed by cancellation, and all of them, plus every f32 operation of
  the scan, lean on one asserted constant, `4e-6`. A pessimistic count of what that constant must
  cover comes out at about the constant itself for 768 d and above it for 3072 d. No test tries.
- There is no magnitude domain. For vectors with norms around 1e-18 the index's own f32 terms go
  subnormal while pgvector is still accurate; below about 1e-20 pgvector's float4 leaves the
  tolerance and the scan would raise `index returned tuples in wrong order`; near 1e19 a NaN makes
  the scan drop rows silently.
- One likely logic bug in the Postgres scan (delta merge keeps a row past the threshold; with a
  single probed list and a second fetch it clamps `last` above unreturned rows and the executor
  errors). One robustness bug in the delta (an aborted or crashed page extension blocks all later
  inserts). One vacuous test (`check.sql` never checks the index was used).
- The Postgres executor protocol is otherwise satisfied, and more robustly than the code comment
  claims: correctness needs only valid lower bounds and the "everything not yet returned is beyond
  the k-th upper bound" invariant, both of which hold for dead rows, filters and probes > 0.
- The benchmarks would not survive a competitor's engineer. Largest objections: run-to-run noise
  from 20% to 4x on the same configuration, with proven re-measured three or four times and the
  competitors once; a 16 GB laptop in swap holding 4 GB competitor indexes in a 4 GB buffer pool;
  pgvector at m=16 with a serial build (TOAST shrinks the heap below the parallel threshold);
  VectorChord off its own recommended settings; a filter benchmark whose predicate was compiled
  into proven's index definition while competitors were denied a partial index.

---

## Part A — Soundness

### A1. The upper bound on <a, b>, term by term (exact arithmetic)

| Term | Where | Verdict |
|---|---|---|
| `<a,b> = <A,B> + a'(I - B'B)b`, second part ≤ κ·\|a\|·\|b\| | build.rs:211–215, scan.rs:205 | Sound. κ is a Frobenius norm of the Gram defect of the *stored* f32 basis, so ≥ the spectral norm; \|b\| ≤ bmax. Norms of A, B, and the tails are taken in rotated space directly, so nothing else assumes orthonormality. |
| `Σ A_j s_j c_j ≤ t·dot + (t/2)·l1` | scan.rs:199–200, 259, 270 | Sound. w_j = t(ŵ_j + δ_j), \|δ_j\| ≤ ½. The f64 division adds at most 127·2⁻⁵³, absorbed by `half = up(t/2)`. All-zero weights: t = 1e-300, `scale` = 0f32, `half` = 1.4e-45, ŵ = 0: still sound. |
| `<A_l, B_l - s·c_l> ≤ \|A_l\|·err_l` | build.rs:144–151 | Sound. `err` is computed against the clamped code and the stored step, so clipping at ±127 is charged. |
| unread levels ≤ `rest_l · rho_l` | scan.rs:200, 260, 295 | Sound pairing: `rest` = \|A[hi_l..]\|, `rho_l` = \|B[hi_l..]\|, used right after level l is added to `known`. Correct for levels beyond the first. |
| `known` across levels | scan.rs:291–297 | Correct: three certain terms per level read, never the tail term. |
| final `est ± slack` | scan.rs:300–311 | Correct: unrounded weights, all levels, `slack = guard + Σ norm_l·err_l`, symmetric. |
| i32 dot | scan.rs:69–88 | No overflow: 127²·W < 2³¹ up to W = 133,000. Build allows a first level of 16–384 and any multiple of 16 after it; pgvector's 16,000-d ceiling gives a widest default level of 7,808 → 1.26e8. |

So the mathematics holds. Everything below is about arithmetic and about what the host does with
the result.

### A2. Rounding: what is rounded which way, and what `guard` is quietly paying for

| Value | Rounded | Lower bound on distance | Upper bound on distance |
|---|---|---|---|
| `err` (build.rs:151) | up | safe | safe (it is in `slack` on both sides) |
| `l1` | exact (< 2²⁴) | safe | not used |
| `half` = \|b\|²/2 (build.rs:154) | down | safe | **not safe**: scan.rs:311 uses `half.next_up()`, which only undoes `next_down()` and returns the round-to-nearest value; that can be below \|b\|²/2 by half an ulp (appendix: x = 1.0000000536 → 1.0). Shortfall ≤ 2⁻²⁴·\|b\|², paid by `guard`. |
| `rho` (build.rs:152) | "up twice" | **not safe**: `total - covered` subtracts two sequential f64 sums; tail terms below one ulp of the running sum are absorbed, so the stored value can be 0 while the truth is up to √((dp - hi)·2⁻⁵³)·\|B\| (appendix: stored ρ² = 0, true ρ = 1.9e-7·\|B\|). Two `next_up()` on the f32 do not cover an absolute error. Paid by `guard`. | not used |
| `scale = t as f32` (scan.rs:200) | nearest | **neither direction is safe** (dot has either sign); error 2⁻²⁴·\|t·dot\|, paid by `guard` | — |
| `q.half`, `q.norm`, `q.rest` | up | safe | safe |
| `bar(...) as f32` (scan.rs:228) | nearest | can round the bar *up* (more pruning); paid by `guard` | — |
| `an2`, `est` | f64 nearest | common to all rows; see far queries below | same |

"Every stored number is rounded the safe way" (scan.rs:10, README:46, JOURNAL P01) is therefore
false in letter for `rho` and `half.next_up()`, and `scale` is not rounded safely at all.

**Is 4e-6 enough?** With M = \|a\|·bmax and u = 2⁻²⁴, bounding magnitudes by Σ\|A_l\|\|s·c_l\| ≤ 2M,
Σ norm·err ≤ M, Σ (t/2)·l1 ≲ M (first level 128; 1.5M for a 384-wide first level), \|known\| ≲ 5M,
and counting one u per f32 multiply/add at the magnitude of its result:

    f32 error at the deepest check  ≲  (36 + 5·(levels - 1)) · u · M
    rho shortfall                   ≤  √(dp·2⁻⁵³) · M

| d | levels | f32 count | + rho | allowance when \|a\| ≫ bmax |
|---|---|---|---|---|
| 768 | 4 | 3.0e-6·M | 3.3e-6·M | 4e-6·M |
| 3072 | 6 | 3.6e-6·M | **4.2e-6·M** | 4e-6·M |
| 16000 | 8 | 4.2e-6·M | **5.7e-6·M** (dot > 2²⁴ is also inexact as f32) | 4e-6·M |

The count is pessimistic (real partial sums are far below 5M, errors do not all align), and I
have no counterexample at ordinary magnitudes. But a constant within 20% of a crude worst case
at 768 d and below it at 3072 d is a guard, not a proof. `program.md` says "a bound is only called
deterministic if it holds under the rounding the code actually performs; each such bound gets a
test that tries to break it". Neither half is met. Cheapest fix: a running error bound per row
(carry Σ of term magnitudes, add `c·u·that` to `ub`), sum the tail squares directly for `rho`,
store `half` twice or use `next_up().next_up()`, round `scale` by sign of nothing: charge it.

**Regimes where it is not covered:**

1. **Small vectors, norms ≈ 1e-20 … 1e-17** (*by analysis, not reproduced*). t ≈ 2.5e-4·\|A\|∞·σ₀
   drops below f32::MIN_POSITIVE; `scale` is then on the subnormal grid with absolute error up to
   0.7e-45, times \|dot\| (10⁵–10⁶) ≈ 7e-41…7e-40, while `guard` = 4e-6·M is 4e-42 at norm 1e-18.
   pgvector's float4 L2 is still inside tolerance there (appendix: scale 1e-20, relative error
   3e-6). So the host is right and the index's pruning is unprotected: a silent wrong drop is
   possible. Deeper levels (smaller σ) reach this at larger norms.
2. **Smaller still, norms ≲ 1e-20**: pgvector itself leaves the tolerance (A4); the executor would
   raise an error.
3. **Large vectors, \|a\|·bmax ≳ 1e37** (norms of a few 1e18, just under pgvector's own float4
   overflow at 1.8e19): `scale·dot` and `norm·err` reach ±inf, `ub` becomes -inf or NaN, and
   `ub >= cut` fails (scan.rs:261, 274): the row is dropped silently.
4. **A query far from the data, library use with `Tolerance::default()`**: `an2 - kth'` and
   `an2 + 2·half - 2·(est + slack)` lose 2⁻⁵²·\|a\|² to f64 rounding; `guard` is 4e-6·\|a\|·bmax,
   so the bound is unprotected once \|a\|/bmax ≳ 3e10. In Postgres the L2 tolerance (4.6e-5 relative)
   hides this; in the crate nothing does.
5. **Zero-variance coordinates** (rank-deficient data, n < d, constant dimensions): `step` =
   1.2e-38 (build.rs:208), so any nonzero coordinate (noise, or a row outside the 100k-row
   covariance sample) encodes as ±127. Sound, but each such coordinate adds 127 to `l1`, and the
   `(t/2)·l1` allowance of a level that also has live coordinates inflates. Unmeasured, untested.
6. **A row equal to the mean**: `half` = -1.4e-45, `err`, `rho` minimal subnormals. Fine.
7. **All rows identical (L2)**: bmax = 0, guard = 2e-308, every bound equals `an2`: every query
   returns the whole table to the host. Correct, and a cliff.
8. **NaN/inf**: build rejects non-finite rows (build.rs:163). `search` does not check the query:
   NaN panics at scan.rs:215 (`partial_cmp().unwrap()`). Unreachable from SQL (pgvector rejects
   NaN/Inf), reachable from the crate.

No magnitude is validated anywhere. State a domain (say norms in [1e-12, 1e12]) and enforce it at
build, insert and query.

### A3. Integer dot and weight quantization

Covered in A1: no i32 overflow for any width build allows; rounding cannot exceed t/2; all-zero
weights are handled. Two small things: (a) for W > 1,040 the dot can exceed 2²⁴ and `as f32`
rounds it, one more unbudgeted u; the default layout reaches W = 1,024 at 3072 d (16.5e6 < 16.8e6,
exact by 1.5%) and 7,808 at 16,000 d (inexact). (b) Only first-level widths 1, 2, 3 and 8 pieces
are exercised by `tests/exact.rs`; the kernels for 4–7, 10, 12, 16, 24 pieces are never run by a
test.

### A4. The Tolerance widening against pgvector as compiled

pgvector's loops are plain float4 accumulations (`vecutils.c`:19–63) built with
`-ftree-vectorize -fassociative-math -ffp-contract=fast`. On this machine that is NEON, p ≈ 16
partial sums, fused multiply-add. Standard forward bounds, u = 2⁻²⁴, n terms:

- **L2**: each `diff` carries u, its square 2u (+0 with FMA), a sum of non-negative terms carries
  (⌈n/p⌉ + p - 1)·u vectorized or (n - 1)·u serial. Relative error ≤ (n + 2)·u serial, ≈ 65·u as
  compiled. `relative = (n + 8)·u` (am.rs:538–540) covers both to first order. ✔
- **Cosine**: 1 - S/√(Na·Nb). \|δS\| ≤ n·u·Σ\|a_i b_i\| ≤ n·u·\|a\|\|b\|; Na, Nb relative (n+1)·u.
  \|δcos\| ≤ n·u + \|cos\|·(n + 1)·u ≤ (2n + 1)·u, so the squared unit distance 2 - 2cos moves by
  ≤ 4·(n + ½)·u. `absolute = 4·(n + 8)·u` (am.rs:545) covers it to first order, and the bound is
  scale-free, so non-unit vectors are fine. ✔
- **Second order**, serial worst case only: ≈ 6·(n·u)² against a slack of 32·u; exceeds it for
  n ≳ 11,000 (appendix: 5.5e-6 vs 1.9e-6 at 16,000 d). Pedantic, but the claim is "deterministic".
- **Underflow is not covered at all.** L2's tolerance is purely relative; cosine's is absolute but
  assumes relative accuracy of the three sums. Appendix, serial float4 emulation, 768 d:

  | element scale | float4 cosine - exact (allowed ±9.25e-5) | float4 L2 relative error (allowed 4.6e-5) |
  |---|---|---|
  | 1 | -5.1e-7 | -3.5e-7 |
  | 1e-20 | -1.2e-7 | -3.1e-6 |
  | 1e-21 | -1.1e-5 | **+1.1e-4** |
  | 1e-22 | **-1.2e-4** | **-6.9e-2** |
  | 1e-23 | **+0.28** | — |
  | 1e18 (norm 2.8e19) | **NaN** | overflow |

  A negative excursion beyond the tolerance means the executor's value is below the index's lower
  bound: `elog(ERROR, "index returned tuples in wrong order")` (nodeIndexscan.c:310–311). An
  error, not a wrong answer, but nothing prevents it.
- Semantics, not arithmetic: a zero **query** under cosine returns no rows (am.rs:541–544) where a
  sequential scan returns LIMIT rows with NaN distance; NULL and (cosine) zero-vector **rows** are
  not indexed (am.rs:129, 141, 279), so an index scan returns fewer rows than a sequential scan
  whenever LIMIT exceeds the indexed rows. pgvector's own indexes do the same; "exactly the order a
  sequential scan and sort would give" (am.rs:7–8, README:4–5) needs that carve-out.

### A5. The executor protocol

What `IndexNextWithReorder` needs: (i) each value ≤ that tuple's recomputed distance, else the
error at 310–311; (ii) every tuple returned later has a recomputed distance ≥ the current value,
because the queue is drained up to the last index value (237–251).

- (i) holds by the lower bound and the tolerance, in the normal float range (A4).
- (ii), the `st.last` clamp (am.rs:602–608). The comment says rows new to a larger search "are all
  farther than the ones the smaller search returned". That sentence is false as written (an old
  row can have a larger true distance than a new one) but the property the clamp needs is true: a
  row *not* handed out by search(k) has host distance > U_k, the k-th upper bound, and every value
  handed out by search(k) is ≤ U_k. I checked each way a row leaves: first level (scan.rs:261,
  274), row loop (288), deeper level (295), `lower > kth` (308), final retain (320), and the delta
  rows. The appended `beyond` row (322–325) is sound: it was cut against a bar no lower than the
  final one, so `lower = kth` is a true lower bound.
- This does **not** need the k rows behind U_k to be visible, to pass the filter, or even to have
  a host distance below their upper bound. Dead tuples, non-index quals, RLS and probes > 0 only
  make the executor ask again; the re-search with 4k preserves (i) and (ii). Good design; say so.

**Bug A5-1 (likely; by reading).** `ScanState::search`, am.rs:448–455: after merging the delta the
list is cut at `within + 1`, keeping one row `e` past the merged k-th upper bound. If the segment
search returned its `beyond` row, e.lower ≤ U_k(segment) and all is well. But `beyond` is recorded
only for first-level cuts against a finite `cut` (scan.rs:263–265, 280–282), not for rows dropped
at 288, 295, 308 or 320, and `cut` is taken once per list, at its start, so it is still -inf in
the list where the heap fills. With **one probed list** (`proven.probes = 1`, or a low `proven.recall`), or whenever the heap fills
only in the last list, rows are excluded and no `beyond` row exists. Then `e` can be a far delta
row, `st.last` jumps to its distance, and if the executor needs more (LIMIT above the first k, a
dead tuple among the candidates, any qual not in the index) the 4k search hands out segment rows
whose true distance is below `st.last` → "index returned tuples in wrong order". Needs: a
non-empty delta, a search with no first-level cut, a second fetch. Also makes the docstring at
scan.rs:166–168 ("if any row was ruled out, one of them comes last") untrue, and the docstring at
163–164 ("a superset in which the new rows all come after the old ones") is untested and, with the
`beyond` row in the result, not generally true. Fix: record a `beyond` row at every exclusion
site; in the merge keep `e` only if e.lower ≤ the segment's own k-th upper bound.

Costs the protocol hides (not wrong, but not in any benchmark):

- A qual that is not an index column, or many dead tuples: searches at k, 4k, 16k, … each a full
  scan, each handing its rows to the executor for a heap + TOAST fetch. At 0.1% selectivity and
  LIMIT 10 that is six scans ending at k ≈ 10,000. `amcostestimate` (am.rs:355) charges a startup
  of about `rows · 5.5e-5` (55 units at 1M rows) regardless, so the planner will choose it.
- `done = k >= rows` (am.rs:458): when fewer rows qualify than LIMIT, the scan repeats ≈ log₄(n/k)
  times before it may stop. A search that returned fewer than k rows and no `beyond` row is
  already complete.
- `PLANNED_LIMIT` (am.rs:348, 618–628) is set at planning and read at execution; under a generic
  plan it is whatever LIMIT was last costed for that index. Harmless to correctness.

### A6. Storage

**Bug A6-1 (confident; by reading).** `append`, store.rs:253–254, with `Locked::extend`,
store.rs:145–156. A new delta page is obtained with `ExtendBufferedRel`, which extends the file
immediately and outside WAL. If the statement then fails before `GenericXLogFinish` (an
out-of-memory error), or the server crashes before that WAL record reaches disk (it is not
flushed until a commit or the WAL writer), the relation is one zero page longer and
`delta_bytes` is unchanged. Every later append that needs a new page gets block N+1 where it
expects N and raises "the index grew to block … (REINDEX it)"; each retry extends by another
page. With 3 KB records a new page starts every second or third insert, so the window is nearly
always open on a table taking writes. Fix: when the expected block already exists, read it and
require `PageIsNew`.

Other findings, by topic:

- **Vacuum** (store.rs:337–386) holds the metapage's exclusive content lock for the whole index
  pass: 1M callbacks, page writes, and possibly `mapped()` rebuilding an 800 MB cache file with an
  fsync (350). Every scan (`read_meta`) and insert waits on an LWLock, uninterruptibly;
  `check_for_interrupts()` at 360 (and at 461 when reached from 350) is a no-op while an LWLock
  is held.
- **Crash between steps**: dead bits and the version bump are separate WAL records under one
  continuous lock; a crash between them restarts all backends, so stale caches cannot survive. An
  ERROR between them leaves other backends' caches stale until the next vacuum, harmlessly (the
  heap pass did not run). Fine.
- **Concurrent scan during an append**: fine. The reader's metapage copy is from before or after;
  delta bytes below `delta_bytes` are immutable except for tombstones; pages are read under share
  locks. Lock order is metapage → pages everywhere; no inversion.
- **Standby**: generic WAL replays in order, the version bump follows the bits and precedes any
  ctid reuse. Snapshot conflicts come from the heap prune record that precedes index vacuum.
  Fine. But the cache file is built on first use by reading every page, per backend that races,
  and `sweep` runs only from `save_cache` at build (store.rs:411–417), which never happens on a
  standby: every REINDEX on the primary leaks a file the size of the index on each replica.
- **Cache file.** A stale file under the same name is not a risk: the name carries a 64-bit
  random generation written at build, and built bytes never change. The risks are elsewhere: no
  checksum and only a length check (store.rs:450), so page checksums protect bytes no search
  reads; the index is stored twice and `pg_relation_size` counts once (B6); a dropped index's
  file stays until the next proven build in that database; indexes in a non-default tablespace
  and temp tables lose their file at every sweep (the lookup passes `InvalidOid` and
  `RelidByRelfilenumber` skips temp relations, relfilenumbermap.c:216) and rebuild it.
- **Unlogged**: init fork written by the bulk writer; after a crash the index is an empty
  metapage with its own generation, consistent with the truncated heap. Fine.
- **Empty index, then load** (the ORM/migration order): every row goes to the delta. The delta is
  copied into each backend's private memory (`Live.delta`, 3 KB a row), scored by an f64 brute
  force per query, appended under one exclusive metapage lock with one WAL record a row, and
  never merged short of REINDEX. Rows above 4,080 dimensions cannot be inserted at all
  (store.rs:233). The journal's P04 calls this "a row's whole life"; it is a correct stub.
- **REINDEX CONCURRENTLY / CREATE INDEX CONCURRENTLY**: `validate_index` drives `ambulkdelete`
  with a collecting callback; `store::vacuum` visits every live segment row and delta record, so
  it should work. Untested (check.sql has only plain `REINDEX TABLE`).
- **Build** (am.rs:191–250): all vectors in memory regardless of `maintenance_work_mem`; rayon
  threads inside a backend, ignoring `max_parallel_maintenance_workers` (B4).
- **`measure_recall`** (am.rs:169) scores candidates by raw squared L2 for a cosine index; for
  vectors that are not unit length the recall table behind `proven.recall` is measured against
  the wrong ranking.

### A7. What the tests do not cover

`tests/exact.rs`:

- Data: 20 Gaussian-ish clusters with a smooth spectrum; queries from the same generator. No
  out-of-distribution or far queries, no duplicates or ties, no outlier rows, no rank-deficient
  data (always n > d), no zero-variance coordinate, no row equal to the mean.
- Scales 1, 250, 0.01. Nothing near where A2 says it breaks.
- d ≤ 300: at most three levels, widest 128. Never 768, 1536, 3072; never a 4+ level layout;
  eight of twelve first-level kernels unexecuted.
- `Tolerance::default()` only. The widened path that Postgres uses is never run, and nothing
  compares bounds with a float4 evaluation of the distance, which is the claim Postgres relies on.
- Bounds are asserted only for returned rows. The stop-signal assertion (line 64) passes on these
  shapes; A5-1 shows a shape where the signal is absent.
- No filter test for cosine; no test of the "larger k is a superset, in order" docstring.

`check.sql`:

- **Line 20 is vacuous.** `plan NOT LIKE '%Limit%'` is true of a sequential scan plus sort. If
  the planner did not pick the index, both arms run the same plan and "0 of N differ" proves
  nothing. Assert `Index Scan using proven_check_…`.
- 64 dimensions: vectors are inline, so the TOAST path of `floats()` is never tested (the
  benchmark tables exercise it; the correctness test does not).
- Queries are rows of the table; LIMIT 10 only; never LIMIT > k, no LIMIT-less cursor, never a
  non-index qual, never `proven.probes > 0` or `proven.recall < 1` (A5-1 lives there), never a
  second session, a crash, a replica, an unlogged table, or a concurrent reindex.
- Arrays are compared in order, so a tie at the boundary would be reported as a difference;
  there are none in this data, which also means ties are untested.

---

## Part B — Benchmark fairness

### Which numbers are which

| Journal section | Where it ran | Notes |
|---|---|---|
| E01, E02 | numpy counts | no timing |
| K01–K07, both "Baselines" tables | **in process**: `veclab` binary vs Faiss called from Python, one thread | 200 queries at 100k, **100** at 1M (`identical=100/100`); the kernel's level layout was picked per dataset on the reported queries (about 20 layouts) |
| P01 first paragraph: "build 25 s", "843 bytes a row", "about 5 ms with 17 rows handed to the host" | **in process**, the crate | **no row in log.tsv**; the 5 ms excludes scoring the 17 rows |
| P01 table, P02, P03, P05 | **in Postgres**, psycopg client over TCP loopback | |

Blurring: P01 puts the crate's 1M numbers directly above the 100k Postgres table. The Faiss
build times (444 s, 80 s) are set against the crate's 25 s "on all cores", while the Postgres
builds are 42–117 s. P02's verdict does separate the two worlds explicitly, and credits the
reversal to hosting rather than algorithm; that paragraph is the most honest in the journal and
should be the model for the rest. Its mechanism ("pays the buffer manager per hop") is asserted,
not measured.

### B0. Process

- No result row can be tied to a code version: the engine is untracked and was edited between
  rows. The 100k table (20:27–20:29) predates inserts, the `beyond` row, prewarm and the recall
  table; P02 quotes proven runs from 20:37 and 20:55 as a range.
- **Selection asymmetry.** Same data, same settings, proven at 1M: exact 6.9, 5.7, 8.2, 6.9 ms;
  build 42, 41, **117**, 49 s; filtered 1-in-10: 4.6, **12.4**, 3.7 ms; 1-in-100: 1.6, 1.9, 1.4 ms.
  The journal prints 5.7–6.9, 41–49, 3.68 and 1.44. HNSW and VectorChord were measured once.
  In-process, the identical kernel configuration ran at 0.64–0.80 ms and at 2.89 ms (log line 122).
  Differences under 30% between engines are inside this noise: that includes P01's verdict
  against VectorChord (0.78 ms exact vs 0.70 ms at 0.9865, 1.22 ms at 0.994), K06's verdict
  (4.09 vs 4.30 ms), and most adjacent rows.
- `program.md` puts deterministic counters first and wall time "best of several runs" second. The
  Postgres tables are single wall-clock runs with no counters (rows returned, heap fetches,
  buffers hit/read per query would all be available from `EXPLAIN (ANALYZE, BUFFERS)`).
- Log lines 270–272 (`recall=0.9/0.95/0.99`, all 0.9960) are a harness bug left in the log.

### B1. Machine and memory

16 GB RAM, 10 cores (4P + 6E), `shared_buffers = 4GB`, `fsync = off`, other jobs running, swap in
use (P02 says so). At 1M: table 4.0 GB, HNSW 3.9 GB, vchordrq 4.1 GB, proven 0.8 GB on pages plus
0.8 GB cache file. Each competitor index is the size of the whole buffer pool; proven's search
data is a file mapping outside it. So P02 mostly measures which index fits. The log shows it:
vchordrq's first setting at 1M ran at 3.80 ms, the next (same probes) at 0.65 ms; HNSW's first at
4.55 ms, the next at 0.53 ms; OpenAI-500k proven exact has median 12.8 ms and p95 141 ms. P02
says "each engine's index prewarmed", but the quoted HNSW (20:49) and VectorChord (20:34) rows
carry that cold-start signature, and `pg_prewarm` of a 3.9–4.1 GB index into 4 GB cannot hold.
A small index is a real advantage; show it on a machine where it is a choice, not a rescue, and
report the big-RAM case too.

No core pinning is possible on macOS; a backend on an E-core is about 2x slower.

### B2. pgvector HNSW

- **m = 16.** The in-process baseline used Faiss M = 32. pgvector's `m` is the same parameter. A
  denser graph usually reaches a given high recall at a clearly lower `ef_search` (my
  expectation, not measured here). It should narrow the high-recall gap at 100k (1.80 ms at
  0.989) and may reverse nothing, but it is the first thing a pgvector engineer will ask for, along with `halfvec` indexing, which halves the index and
  speaks directly to B1.
- **Recall "stops at 0.998"** is the `hnsw.ef_search` cap of 1000 at m = 16, not a property of HNSW.
- **Build time.** The vectors are TOASTed (`STORAGE external`, 3,080 bytes), so the heap's main
  fork is about 52 bytes a row: 637 pages at 100k. `plan_create_index_workers` sizes workers from
  the main fork (planner.c:7304–7310) and `compute_parallel_worker` returns 0 below
  `min_parallel_table_scan_size` = 1,024 pages (allpaths.c:4489–4492). So the 113 s build at 100k
  was **serial**, and the 616 s build at 1M had 2 workers, on a machine in swap, with a 6 GB
  `maintenance_work_mem` it may not have had. Proven's build uses rayon on all ten cores and
  ignores the setting. "7 s vs 113 s" compares 10 threads with 1. Set
  `ALTER TABLE … SET (parallel_workers = 8)` and re-measure. (I derived this from the planner's
  rule; I did not watch the build.)

### B3. VectorChord

- Built from an unreleased commit (`vchord v0.0.0`, `0768657`).
- `residual_quantization = true` with cosine. VectorChord's own test-suite pairs `true` with L2
  and `false` with cosine and inner product (`tests/vchordrq/approximate.slt`:8–36). P02 calls
  the benchmark's choice "its documented cosine recipe"; check that against the docs and run
  `false`.
- `lists = √n`: 316, 707, 1000. The journal already notes the docs suggest 2,000 at 1M and that
  it was not tried. Then the 1M row is not "their own best settings" (`program.md`).
- 4.1 GB index in a 4 GB pool (B1). `rerank_in_table` left off is their default and correct.
- Build: `build_threads = 8` covers k-means; the insert phase is subject to the same TOAST
  worker rule as HNSW.

### B4. The table, the client, the plan

- **TOAST vs PLAIN.** Proven pays about 17 heap fetches and 34 TOAST chunk reads per query for
  the recheck; HNSW and vchordrq read vectors from their own pages and never detoast. So TOAST
  works against proven at query time, and it still wins: fine. But TOAST also (a) makes the
  sequential-scan baseline slower and unparallelizable (and the script forces
  `max_parallel_workers_per_gather = 0`), and (b) starves the competitors' builds of workers.
  `SET STORAGE PLAIN` is possible at 768 and 1536 d. Report both. At 3072 d a row is 7 chunks.
- **Dropping the other indexes in a rolled-back transaction** does force the plan: the relcache
  invalidation replans the prepared statement, and recall confirms the intended index ran. It
  does not evict the hidden indexes from memory, so what is cached depends on run order, and no
  plan is ever asserted.
- **Client.** `host=localhost` is TCP; psycopg plus protocol plus executor is a fixed ≈ 0.2 ms
  (the fastest setting of every engine lands at 0.23–0.27 ms). At the 0.3–1 ms operating points
  that is 20–70% of the number, which compresses every ratio. Binary parameters and prepared
  statements are right; after five executions all engines run generic plans.
- **Warm-up** is the first 20 of the 200 timed queries, once, per setting: the timed set is 10%
  pre-warmed and 90% not.
- **`throughput()`** runs clients as Python threads in one process; the GIL will cap and flatten
  it. No `pg_clients` row exists yet. Use processes or pgbench.

### B5. Coverage

- **200 queries** (20 for the sequential scan, 100 for the in-process 1M exact runs). At recall
  0.99 the standard error is ≈ 0.003: 0.9895 vs 0.9865 is not a difference. "Exact" rests on
  2,000 neighbour slots. `program.md` says the datasets' 1,000 test queries are the fixed set.
- **One dataset family, cosine, k = 10.** OpenAI-500k arrived at 21:05 (exact 12.8 ms on half the
  rows of Cohere-1M's 5.7–6.9 ms, under the same memory pressure: the exact scan appears to
  degrade with dimension). No L2 run exists, so
  the `<->` path (relative tolerance, sqrt) has no benchmark; SIFT is in `program.md`, not in the
  log. k = 1 and 100 were measured once in process only.
- **Queries from the corpus distribution.** VectorDBBench's Cohere queries are held-out passage
  embeddings. PCA + centring pruning depends on queries lying where the data's energy is; real
  query-encoder or cross-modal queries will not. E01 measured this only in distribution.
- **Single client.** Exact mode reads 150–210 bytes per row: 150–210 MB per query at 1M. That is
  memory-bandwidth-bound and will stop scaling after a few cores; graph and probe-limited
  searches will not. The approximate mode is less exposed.
- **One architecture.** The kernel has a hand-written NEON `sdot` path and a plain loop elsewhere
  (README:98); Faiss's fast-scan and pgvector's dispatch are tuned for x86. Every ratio in the
  journal is Apple-Silicon-only.
- **Faiss IVF-RaBitQ** was swept to `nprobe = 128` of 4,000 (3%) and tops out at 0.9755; "ahead
  at every recall measured" does not reach the recalls that matter.
- **Nothing after build.** No insert, update or vacuum workload was timed; proven's delta is a
  brute-force stub (A6) and the competitors maintain their structures.

### B6. Index size

"82 MB" and "821 MB" are `pg_relation_size`. The bytes searches read are a second copy under
`$PGDATA/pg_proven/`: on-disk footprint is 2x. And proven's index is small because the vectors
stay in the heap, which all three engines need anyway; the fair statement is table + 1.6 GB
against table + 3.9 GB.

### B7. "Exact"

The journal defines exact as equality with a float64 ground truth, ties to the lower id
(prepare.py:47–69), computed as squared L2 on f32-normalized vectors. Postgres ranks by float4
cosine and breaks ties arbitrarily. The index is built, correctly, to be exact with respect to
the *operator*. The two definitions disagree whenever the k-th and (k+1)-th neighbours are within
float4 error (≈ 5e-7 serial in the appendix) or tie; at 200 queries that has not happened, at
1,000 queries over several datasets it will, and it will then indict the sequential scan too.
Define exact as "same multiset of distances as Postgres's own sequential scan", test that at
scale, and keep float64 recall as a separate column. Duplicate vectors make both
"identical ids" and "same rows as a sequential scan" unachievable in principle.

### B8. The filtered benchmark (P03)

- The proven index was created as `(embedding, (id % 100), (id % 10))` (pgbench.py:27): the two
  benchmark predicates, verbatim, as index columns. The comment "the others have no way to" and
  the journal's "have no way to index it" are wrong for pgvector: a partial index
  `WHERE id % 100 = 7`, or partitioning on the filter key, is its documented answer, and would be
  a 10k- or 100k-row HNSW. VectorChord can do the same.
- pgvectorscale, whose filtered DiskANN is the closest Postgres competitor, is checked out under
  `_ext/` and was not run.
- "filter, then sort (no vector index)" is a sequential scan over 1M rows (49.8 ms, 20 queries).
  The natural baseline is a btree on the expression plus top-N sort over 10k rows.
- `id % N = 7` is uncorrelated with the vectors. The journal says so. Note the direction: it is
  the *easy* case for iterative and probe-based filtering, so this choice favours the
  competitors. What is missing is the case that hurts proven: a predicate that was not declared
  in the index (A5: repeated 4x searches), plus ranges, several columns, and 50–90% selectivity.
- HNSW iterative scan was run at `ef_search` 40 and 200 only and reported at 0.95 recall.

### What a competitor's engineer would accept

Same table and queries for everyone, binary prepared statements, `ef_construction = 200`,
epsilon swept, `prefilter` and iterative scan turned on, recall always beside latency, and the
journal's own caveats in P02, P03 and P05. The objections above are about configuration, memory
and repetition, not bad faith.

---

## Part C — Fix or re-measure before publishing a number, in order

1. **Re-measure every Postgres comparison where the result can be believed.** Quiet machine with
   RAM for all indexes (or state the constraint as the experiment), `shared_buffers` above the
   largest index, steady-state warm-up, 1,000 queries, at least five runs per engine with the
   spread shown and the same number of runs for everyone, code committed and its hash in each
   log row. Competitors at their own settings: HNSW m = 32 (and halfvec), VectorChord lists per
   its docs and `residual_quantization = false`, parallel builds enabled
   (`parallel_workers` reloption) or build times dropped, a PLAIN-storage variant.
2. **Fix the two bugs and the vacuous test.** A5-1 (delta merge / missing `beyond` row), A6-1
   (page extension), `check.sql`:20. Add: probes = 1 with a delta and LIMIT > k; an aborted
   insert at a page boundary; an assertion that the index is in the plan.
3. **Make "deterministic" true or stop saying it.** Derive the guard (running error bound), fix
   `rho`, `half.next_up()` and `scale`, enforce a magnitude domain at build, insert and query.
   Tests that try to break it: far queries, norms 1e-20…1e19, rank-deficient and duplicate data,
   768/1536/3072/16,000 d, every first-level width, non-zero `Tolerance` checked against a float4
   evaluation of pgvector's loops.
4. **Redo the filtered comparison.** Partial-index and partitioned HNSW, btree + sort, pgvectorscale;
   correlated filters; a selectivity sweep; and proven on a predicate it was not built for.
5. **Widen the workload before any headline.** Multi-process clients at 8–32, k = 100, an
   out-of-distribution query set, an L2 dataset, a post-build insert/vacuum workload, a cold run;
   and "exact" verified as equality with Postgres's own sequential scan.

---

## Appendix — the arithmetic I ran

Pure Python, float32 via `struct`, serial sums (pgvector's loop order without vectorization; the
vectorized build has smaller error at ordinary magnitudes and the same underflow behaviour).

```
W 128   max|dot| 2064512    < 2^24  < 2^31
W 384   max|dot| 6193536    < 2^24  < 2^31
W 1024  max|dot| 16516096   < 2^24  < 2^31
W 7808  max|dot| 125935232  > 2^24  < 2^31

d 768    unit 4.625e-05  cosine absolute (squared units) 1.850e-04  serial 2nd order 1.3e-08  slack 1.9e-06
d 3072   unit 1.836e-04  cosine absolute 7.343e-04                  serial 2nd order 2.0e-07  slack 1.9e-06
d 16000  unit 9.542e-04  cosine absolute 3.817e-03                  serial 2nd order 5.5e-06  slack 1.9e-06

|b|^2/2 = 1.0000000536441802: half = 0.99999994, half.next_up() = 1.0  (not an upper bound)
rho: row with 640 tail coordinates of sqrt(0.49 * 2^-53): stored rho^2 = 0.0, true rho = 1.866e-07

cosine, 768 d, float4 minus exact (allowed 9.25e-05):
  scale 1      -5.06e-07      scale 1e-21  -1.05e-05      scale 1e-23  +0.28      OUTSIDE
  scale 1e-19  -5.31e-07      scale 1e-22  -1.16e-04  OUTSIDE   scale 1e18   NaN   OUTSIDE
L2, 768 d, float4 relative error (allowed 4.63e-05):
  scale 1      -3.5e-07       scale 1e-21  +1.11e-04  OUTSIDE
  scale 1e-20  -3.1e-06       scale 1e-22  -6.88e-02  OUTSIDE
```

Heap main-fork size behind B2: 24 (header) + 4 (id) + 18 (TOAST pointer) → 48 aligned + 4 (line
pointer) = 52 bytes; 157 rows a page; 100k rows = 637 pages (< 1,024: 0 workers); 1M rows =
6,370 pages (≥ 3,072, < 9,216: 2 workers).
