# Red team round 21 (2026-12-15)

A sub-agent read REPORT (rows 73-114 and "Not done"), JOURNAL P107-P130, pg_proven's README and
parts of its source as a competitor's sales engineer would. It ran nothing. Round 20's open items
(B5-B7), Qdrant int8 and the known limits (no sharding product, past 10M, maturity) were left out.
What follows is its report, lightly edited for layout; JOURNAL P131 says what was done with each item.

## Objections, ranked

1. **"None of your speed numbers are for the build you would ship us."** The 1M scorecard ran on
   9d432c3 (12-03). The release gate on c8038b8 (P130) was once.py and check.sql only; P124 item 3
   (a scorecard on the release build, in turn with HNSW) never ran. The host's speed moved 1.2x (P88)
   and 1.8x (P129) between days; exact search went from 13-16 ms to 20.9-30.0 ms on the 12-13 builds,
   cause unknown (P128 A2). Test: the release build, HNSW (halfvec) and VectorChord in turn on
   Cohere 1M at 1 and 8 clients, an open-loop p99 and p99.9 at 70% of the top rate, and perf on
   exact search against 163ecbd.
2. **"Your endurance and fault tests ran on a different storage design."** The 4-hour soak (P111)
   and the 40 power cuts (P116) ran on bdf461ec; robust.py on 3b33f4e/e4ddfba; assertions only on
   the builds of P70 and 0c826cf. All predate the run files (P122), the fold-forward worker (P127),
   standby views (P128) and the view worker (P130). Test: soak.py 4 h on the release build with a
   standby and followtest's checker; powercut.py with more than 10,000 unfolded rows; once.py on a
   cassert build.
3. **"Your memory-budget wins are single-client."** Row 91 and P123 timed one client. Test: qmem.py
   with 4 and 8 clients at 1,024, 512 and 384 MiB against Qdrant 1-bit on disk; qps, p95, p99.
4. **"Your default is exact, and exact does not scale."** Exact search reads about a quarter of the
   cache and takes 175-241 ms at 10M (row 89); no exact throughput with many clients exists beyond
   row 113's standby. Recall is a GUC only (no reloption). Test: pgbench at defaults, 1, 4 and 8
   clients, on Cohere 1M and on P104's 4M partial index.
5. **"RAG needs hybrid search."** No BM25; the keyword side was not timed (row 112); sparsevec is
   stored densely (row 83). Test: Weaviate hybrid against Supabase-style RRF (tsvector GIN + proven).
6. **"Our security review fails it."** Cache, mask and run files bypass the storage manager, so
   TDE does not encrypt them; deleted rows' codes stay in the cache until masks clear a quarter of
   it or 64 masks pass, in the replaced file for an hour, and in the pages' delta records until a
   rebuild; the rebuild worker connects as the bootstrap superuser. Test: DELETE 1%, VACUUM, and
   show what stays and for how long; a `proven_erase(idx)`.
7. **"Every fold rewrites the whole index on every node, and a cache bigger than RAM loses its
   working set."** 10-12 kB of cache writes per inserted row (row 95), each standby writes its own;
   the write tests had memory unconstrained and the memory tests had no writes. Test: primary and
   standby each in a 512 MiB cgroup, 1,000 inserts a second for 30 min and 100 qps.
8. **"Every new filterable field means rebuilding your vector index."** A rebuild at 10M takes
   1,060 s and a 15.4 GB temporary file (rows 89, 92); Qdrant adds a payload index online. Test:
   CREATE INDEX CONCURRENTLY with a new column under 100 qps, against create_payload_index.
9. **"Our DR runs pgBackRest with PITR."** Untested; a backup across two folds loses the file it
   listed. Test: pgBackRest, a throttled backup across 3 folds, an incremental, PITR between folds.
10. **"We use 1,536-d and 3,072-d models behind a pool."** Above 1,024 d each backend makes its own
    16-bit basis copy (3.8 MB at 1,536 d, 17 MB at 3,072 d); many connections never ran above
    1,024 d. Test: conns.py at 8, 64 and 256 connections at 3,072 d.
11. **"Your index has one write lock."** store.rs appends every row under the metapage's exclusive
    lock; every write test ran on 4 cores. Test: 1 to 16 writers, wait events, VectorChord in turn.

## Overclaims

- O1. Row 96 "no node gave a wrong answer": 1,260 exact comparisons per node, not 18.7M.
- O2. Row 74 "no insert waited over 1 s": one test at 1M; inserts still fold themselves in the
  cases the README lists.
- O3. Row 91 "slows down less than PRISM": only the median; the p95 is higher.
- O4. REPORT:146 (rows 75, 89) "A sequential scan takes 3.2 s": one process, vectors in TOAST; the
  README gives 0.72 s with halfvec in the row; no parallel plan was timed.
- O5. Heading "Approximate recall that cannot stall": recall reaches 1 only when every list is read.
- O6. Row 99 answers "needs a big machine" with 1M only; at 10M the build peaked at 4.6 GB and
  wrote a 15.4 GB temporary file.
- O7. Row 90 "7.3 GB ... against 19.5 GB for HNSW on full vectors": 7.3 GB at rest, 14.4-21.6 GB
  under steady writes, against about 10 GB for HNSW on halfvec.
- O8. Row 75 "13.0 ms on the final build (2b958f4)": not the final build.

## Correctness risks

- C1. The float error allowance (am.rs, `(dim + 8) * 2^-24`) is first order; the second-order term
  passes the slack above about 11,000 d in the serial worst case. The fuzzer covers 3-96 d.
- C2. The table-pass path hands out proven's f64 distance with `xs_recheckorderby` false: near-ties
  can come out in f64 order, not pgvector's float4 order.
- C3. Partitions under 10,000 rows keep raw vectors per backend; a query over 200 such partitions
  of 5,000 rows of 3 KB holds 3 GB a backend.
- C4. sigbus.rs guards 32,768 maps per process; vm.max_map_count caps a backend at about 7,000
  caches; a failed mmap there is untested.
- C5. `proven.cache_dir` outside PGDATA is untested across failover, pg_rewind and PITR.
