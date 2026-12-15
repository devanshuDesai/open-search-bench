# Red team round 22 (2026-12-15)

A sub-agent read REPORT's objections table, pg_proven's README and JOURNAL P128-P133 as a buyer who runs a
competing system would, and was given the earlier rounds so as not to repeat them. It ran nothing. Items
already under test (the release-build scorecard, soak and power cuts; multi-client memory budgets; exact
search at 10M; hybrid search; 3,072-d connections; the insert lock; pgBackRest; a new backend's first plan
for a rare jsonb filter) were left out. What follows is its report, lightly edited for layout; JOURNAL P134
says what was done with each item.

## A. Objections, ranked

1. **"We run RDS, Aurora, Cloud SQL, AlloyDB or Azure, or a managed vector service, and will not self-host."**
   REPORT row 103 says so honestly ("Nothing in this work removes this limit"). No test settles it. Smallest
   step: a self-hosted reference deployment (CloudNativePG or Patroni) with HA and backups tested end to end.
2. **"It is two weeks old, unreleased, reviewed only by its authors, and changes every day."** The history
   starts 2026-12-02; 0.3.0 is unreleased; every review was by the project's own agents. P128 to P133 added
   views, a view worker, 65,536 notes (a restart), jsonb_ops and new pricing; reviews found 11 faults (P128)
   and 3 more (P129), one a failover stall P128's own fix brought in. Seven commits came after P130's
   release gate. Smallest step: freeze and tag, ship packages, run the full gate and the soak on the tag, an
   outside review, then 30 days with no format change.
3. **"Every lifecycle event turns our replicas into sequential scans."** Format-5 nodes make the cache
   again from the table after each automatic REINDEX (at 4 times growth, on by default), after pg_upgrade,
   after a restore past a REINDEX, after a library rollback across a layout change; pg_repack is untested.
   README: "at 10M the default could give minutes"; row 92: "about 3 minutes (not measured)"; a fallback scan
   at 10M takes 6 to 12 s. Smallest test: at 10M, a primary and a standby at 100 qps with a 500 ms timeout,
   through REINDEX CONCURRENTLY, pg_upgrade and pg_repack, counting timeouts at the default, with
   `rebuild_wait`, and with `codes_in_pages`.
4. **"Your wins come from a box too small for the competition."** One 4-core, 15 GB VM whose speed moved 1.2
   to 1.8 times between days; Qdrant and Weaviate on Cohere 1M only; Milvus and Pinecone never ran; at 10M,
   HNSW built with ef_construction 64 on a graph larger than RAM, VectorChord with `rerank_in_table`.
   Smallest test: a 32-core, 128 GB host, Cohere 10M and a 1,536-d set, Qdrant tuned and in-memory HNSW, 1 to
   64 clients.
5. **"Right to erasure, and TDE."** A deleted row's codes stay in caches, replaced files, run files and delta
   pages until REINDEX CONCURRENTLY (about 1,060 s and a 15.4 GB temporary file per index at 10M); pg_tde does
   not cover the files. Smallest step: a `proven_purge(idx)`, and a test that searches cache, pages and WAL
   for a deleted row's codes.
6. **"Our monitoring cannot see it."** The pages hold 16 bytes a built row against some 600 in the cache, so
   `pg_total_relation_size` misses about 97% of the index, and the transient copies, the rebuild's temporary
   file and `cache_dir` directories left after pg_upgrade. Smallest step: a stats view (bytes by file kind,
   fold, unfolded rows, last whole-file check, damage count, calibration source), checked against du.
7. **"Our recall SLO is neither stable nor observable."** A REINDEX or restore without `calibrate_with` drops
   the calibration; uncalibrated targets undershoot as rows grow (0.99 found 0.977 at 2M, 0.85 found 0.793 at
   4M, P104); soak checks at 0.95 fell to 0.84 (row 96); nothing measures recall online. Smallest step:
   recalibrate on every build with `calibrate_with`, and sample exact rechecks into a view.
8. **"The good numbers need your DBA."** At 10M, lists were set by hand (12,649) and the default was "slower
   at every recall above 0.9" and not rerun; probes, hedge, `tail = 0.35` and `sketch_dims = 384` by hand;
   SERIALIZABLE's lock pool, `proven.preload`, CREATE STATISTICS per JSONB expression. Smallest test: 10M at
   pure defaults on the release build.
9. **"Our tools and versions."** Nothing older than Postgres 17 (row 102); pg_rewind copies the other node's
   caches whole (7 to 21 GB an index at 10M on failback); the automatic rebuild is DDL by a background
   worker with no cost limit. Smallest step: document `reindex_growth = 0` with a recipe for scheduled
   REINDEX, and time a Patroni failback at 10M.

Answered well: exactness under MVCC, crashes and replicas (rows 73, 84, 113); damage detection (107);
SERIALIZABLE (105); row-level security (88); fairness against Qdrant at 1M (P118, P106, P99); memory budgets at
1M (P131, P133).

## B. Overclaims

- B1. README, Install: "Postgres 17 or 18 with pgvector." REPORT row 102 says the current build is untested on
  17, and the journal has no run on 17 after 56e6926 (12-09).
- B2. Row 100: "HNSW, VectorChord, PRISM and DiskANN have no recall setting: each is tuned by hand." proven's
  10M and memory-budget results were tuned by hand too.
- B3. Row 85 answers "It does not scale out" with HA tests on loopback and "3.3 times HNSW's throughput" from
  four shards on one 4-core VM: no test shows capacity growing as machines are added.
- B4. Row 103: "or on Kubernetes with an image that includes it." No test with Kubernetes, an operator,
  Barman or pgBackRest.
- B5. 10M section heading: "pgvector HNSW ... 0.97 recall at best" describes one graph (ef_construction 64,
  30% larger than RAM, 72% built by inserts), not HNSW at 10M.

## C. Correctness risks

- C1. Views on indexes over 2M rows: the view worker was tested with `view_rows_max = 0` on small indexes
  only (X32 d), exact checks only; fold-forwards of tens of seconds under writes never ran. Test: P104's 4M
  partial index, a standby with followtest's checker, an hour of 1,000 inserts a second.
- C2. Exactness depends on pgvector's float4 arithmetic (halfvec converted to float4 and summed in float4),
  with no pgvector version check; every run used 0.8.7. Change: refuse unknown pgvector versions, and fuzz
  each release.
- C3. An approximate answer is not fixed by the snapshot (row 105): a fold or VACUUM can change it within one
  snapshot; results shorter than the LIMIT (12 of 6,110 checks); cursors without a visible LIMIT reach 0.77
  recall. That breaks keyset pagination. Test: one query run twice in one snapshot while folds run.
- C4. Round 21's C5 is still open: `cache_dir` outside PGDATA across pg_rewind and PITR; P128 says a fold's
  own mask does not yet include the timeline.
- C5. Mixed CPU fleets: the kernel picks VNNI, AVX2 or a plain path at run time, and the README says a rebuilt
  cache is "the build's file byte for byte". No test runs a primary and a standby on different instruction
  sets.
