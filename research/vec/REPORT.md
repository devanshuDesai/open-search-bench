# calipers: an exact nearest-neighbour index for pgvector columns

**The name changed on 2026-12-25.** The kernel was `proven` and the extension pg_proven when every number here was measured; they are calipers
and pg_calipers since version 0.5.0. This report uses the new names, also for the settings and functions (`calipers.recall` was
`proven.recall`). The journal, the raw rows in `results/log.tsv`, the notes and the reviews in `critics/` keep the old ones. The commits are the same.

Status: a working kernel and Postgres extension with a benchmark harness, November 2026. On `main`
since 2026-11-29. Since 2026-12-02 the kernel (was `engine/`, with its lab, was `lab/vec/kernel/`)
is [devanshuDesai/calipers](https://github.com/devanshuDesai/calipers) and the extension (was
`engine/pg/`) is [devanshuDesai/pg_calipers](https://github.com/devanshuDesai/pg_calipers); paths in
this report and in the notes, critics and journal from before then are as they were. Rounds 1 and
2 were measured on one shared laptop (Apple M4, 16 GB); round 3 on one x86 cloud machine (Intel
Xeon, 4 cores, 15 GB). See "What these numbers are worth".

**This report has three parts.** "Round 3" (2026-12-03) checks round 2 on x86, tests correctness
under concurrent writes, crashes, replicas and dump and restore, splits the data over four shards,
runs the kernel on 10M rows, and answers the objections a competitor would raise. It is current
where it disagrees with round 2. "Round 2" is the index as of 2026-11-28, measured
in Postgres on 100k and 1M Cohere embeddings and 500k OpenAI embeddings against pgvector HNSW,
VectorChord and pg_pinecone, (2026-11-29) pg_vectorsearch's PRISM and pgvectorscale, and
(2026-12-01) live writes and the build's memory, and (2026-12-03) a page-count model of the
indexes on disk. Everything from "Round 1" on describes the index as it was a day
earlier; it is kept for the tables that have not been rerun (filters, LIMIT 100 and pg_pinecone's
filtered modes at 1M) and for the description of the bounds, which has not changed. Where the
parts disagree, the later round is current.

## Round 3 (2026-12-03): x86, correctness under load, several nodes, and the objections

Round 2 was measured on one Apple M4 laptop. This round asks two questions. Do its results hold on
an x86 server? And what would a competitor say against calipers, and is it true? Agents audited
the index for objections, fixed what the audits found, and reviewed the fixes. Every number
below is from one cloud machine: an Intel Xeon at 2.3 GHz with AVX-512 and VNNI, 4 cores, 15 GB
of memory, Postgres 18.7. Nothing else ran during the timings, except where a section says so (the
x86 kernel table below was taken while builds ran, and so were a few later builds and timings; each
says so where it stands).

The builds:
- **pg_calipers** [04b7266](https://github.com/devanshuDesai/pg_calipers/pull/1) (merged to main) has the durability
  fixes, the new SQL features, the fixes from their reviews, faster filter bitmaps, Postgres 17
  support, `calipers.hedge`, approximate recall that keeps rising with the lists read,
  `calipers.cache_dir`, `coded_dims`, and a cache checksum read once per server run. The 1M
  scorecard below was measured on 9d432c3; the filters at 1 in 100 on 1f580a4; the final 1M sweep
  on 2b958f4; the 10M side-by-side table on f92b95c; the tail-latency tables on 5d022b8 and e4ddfba.
  The correctness suite passes on e4ddfba; `check.sql` passes on 04b7266, which only moves calipers
  to 67029a5.
- **calipers** [67029a5](https://github.com/devanshuDesai/calipers/commit/67029a5acbb14f4a2504e40568b24511861595e5) (on main) has x86 kernels that it
  chooses at run time, so the default build uses AVX-512 VNNI or AVX2 where the CPU has them,
  two-term int8 query weights for data with one dominant direction (see "Cohere 10M"), the recall
  fix, and a bounded share of rows past the sketches (see "Tail latency, storage and cold
  connections"), and, for rows of 128 dimensions or fewer, a guess that follows how far a list's
  centre leans toward the query (see "Approximate recall that rises toward exact as lists are read"). On rows of more
  dimensions, such as every Cohere table here, 67029a5 returns f7d1000's results bit for bit.
- **pg_calipers** [44ae8bd](https://github.com/devanshuDesai/pg_calipers/pull/2) (draft) stores the
  index once (format 5), maps caches under `calipers.preload`, answers a scan planned before a cache
  was lost from the table, and adds `four_bit_levels`, on
  **calipers** [acd5560](https://github.com/devanshuDesai/calipers/pull/2) (draft). The 10M tables in
  "Storing the index once" were measured on cf0b5e8, whose search code is 44ae8bd's when the node
  has a cache (cf0b5e8 had 4-bit levels on by default; the int8 index was built with them off).
  The same drafts, now at pg_calipers 3a7d34b and calipers 1ecf4d9, add a table pass as fast as a
  sequential scan (d17c0b2) and the memory work in "When the cache is not all in memory". On
  3a7d34b once.py passes 63 of 63 and check.sql has 0 of 138 counts differing, with and without
  the preload library; the kernel's 70 tests pass in the default, overflow-checked and baseline
  x86-64 builds.
- The same drafts, now at **pg_calipers** 3b33f4e and **calipers** a2ef016, add rows ordered within
  their lists, `sketch_dims`, reads asked for ahead and a row at a time under memory pressure, a
  fix for base backups taken during a fold, and `calipers.replaced_cache_keep` (see "The memory gap
  and the low-recall tail, again").
- pg_calipers is built without a `target-cpu` flag. pgvectorscale is built with
  `-C target-cpu=native`. The competitors are pgvector 0.8.7 HNSW (m 16, ef_construction 200),
  VectorChord (2,000 lists, epsilon 1.9), pg_vectorsearch's PRISM and pgvectorscale's DiskANN, as
  in round 2.

### The objections, and the evidence

| Objection | What we measured | Where calipers still falls short |
|---|---|---|
| "It is fast only because it gives up consistency." | Each check compares the index's top 10 with a sequential scan in the same REPEATABLE READ snapshot. All checks give 0 differences. They run after the build, under MVCC, and during 120 s of concurrent writes (411,642 inserts, 137,567 updates, 136,724 deletes, while a reader made 402 checks, each against a full sequential scan; pg_calipers 3b33f4e, with the harness fixed: see "Correctness under load"). They also run after vacuum, after a kill without a checkpoint, on a streaming replica, after its promotion, after dump and restore, and across partitions, and on a synchronous standby 2 ms away during writes (540 checks; every write read back through the index on the standby right after its commit: 2,867 of 2,867). The index pages are WAL-logged. A node makes its search cache from the rows of the table that the pages name (or, with `codes_in_pages`, from the pages alone), so a standby's cache follows what it has replayed. A differential fuzzer (pg_calipers `tests/fuzz.py`, JOURNAL P96) compares each query on the index with the same query planned with no index scans, in the same snapshot: over 783 generated tables of 3 to 96 dimensions and 2,000 to 30,000 rows (L2, cosine and inner product; `vector` and `halfvec`, expression and partial indexes; NULL, zero and repeated vectors; deletes and updates not yet vacuumed; 12 query forms with cursors and prepared statements; three isolation levels), 31,165 exact checks gave no wrong row. A 30-minute run on pg_calipers e11fa84 (JOURNAL P138) made 264 more tables: 10,408 exact checks, no wrong row. On pg_calipers `965b022` (JOURNAL P140), a 15-minute run made 149 more tables: 7,842 exact comparisons, no wrong row, and `sql/check.sql` passed on Postgres 18 (with and without the preload library) and 17. | Every check here is of exact search, except the fuzzer's approximate checks: they found an ERROR ("index returned tuples in wrong order", fixed in pg_calipers `4dfc39c`) and results shorter than the LIMIT (made rarer; a loss of recall that remains, P96). Approximate search (`calipers.recall` below 1), where the speed claims are, missed a committed row behind a copy that was rolled back, not yet committed, or an older version of the row, until pg_calipers 5a5da97 (JOURNAL P72, once.py H1: 4 to 6 of 20 queries a case). Now 0 are missed, on 20,000 rows; the search widens at most four times. `lab/vec/robust.py` checks only that approximate answers are rows the snapshot sees, so it cannot find a missed row. The 16-bit basis, which only approximate searches above 1,024 dimensions use, is outside the fuzzer's range. |
| "It gives up concurrency." | Cohere 1M, recall about 0.99, 8 clients on 4 cores, in one run of the four in turn: calipers 3,248 queries/s, HNSW 839, PRISM 1,233, VectorChord 534. calipers was slower in later runs: on the pinned build 4cf1a30, in turn with the build before it (181abd9), 15 runs of each in blocks of five (JOURNAL P82): 2,863 and 2,900 queries/s on average, by block from 2,618 to 3,230 as the machine's speed changed; HNSW was not measured again. With 64 and 256 connections, in one run of the three engines in turn (recall 0.971, 0.968 and 0.932): 7,474 and 6,577 queries/s against HNSW's 1,971 and 1,602 and VectorChord's 2,209 and 1,733, with a p99 at 256 of 119 ms against 590 and 526 ms; an idle backend holds 0.5 MB more of its own memory after unfiltered searches (80bd2ee), VectorChord's 18 MB; one that has served filters on new values keeps its column orders and up to 8 bitmaps an index, about 5 MB at 1M rows and up to 64 MB at 10M (not measured; round 26, A2) (see "Many connections"). Three clients inserting into a 1M index, one row a transaction, while a fourth queries (two runs): calipers 2,679 to 3,006 rows/s with its queries at 0.90 to 1.11 ms median and 1.7 to 2.2 ms p99 throughout; VectorChord 3,710 to 4,210 rows/s, queries 2.57 to 4.07 and 4.2 to 6.9 ms; HNSW 876 rows/s, 3.21 and 5.1 ms. Folds run in a background worker: in this test at 1M no insert waited over 1 s. An insert still folds the rows itself, and waits for the fold, when no worker can start, after a worker failed, or at four times the fold line (pg_calipers README, Inserts); at 10M such a fold writes about 7 GB. PRISM, with three writers, failed a writer in 2 of 2 runs and, in a separate test, silently lost 2.8% of the rows inserted (see "Writes under load"). Loading 50,000 rows into the 800k index in one statement, in turn with VectorChord: by `COPY`, 0.069 to 0.076 ms a row against 0.082 to 0.090; by `INSERT ... SELECT`, 0.064 to 0.073 against 0.074 to 0.087; and 0 of 20 exact queries differed from a sequential scan after each load (see "Bulk loads"). With 1, 4, 8 and 16 writers, one row a transaction, on 200,000 rows (JOURNAL P134, library c8d9b50e): calipers 1,893, 3,856, 4,723 and 5,019 rows a second, VectorChord 2,402, 5,112, 6,129 and 7,363. At 16 writers 65% of calipers's insert samples waited on Postgres's WAL write lock and 5% on buffer content locks (VectorChord: 63% and under 1%). The run did not record which buffers; calipers's inserts take turns on the index's metapage. | With one row a transaction, VectorChord still inserts more rows a second: 20% more in one run after calipers 96c9304 (3,336 against 2,771), down from 38% to 40%. A row inserted alone costs calipers 0.34 to 0.40 ms of CPU, against VectorChord's 0.24 to 0.31, timed in turn. At 100 rows a statement the two are even (0.120 to 0.137 ms a row against 0.124 to 0.142). VectorChord has fewer slow inserts (3 to 6 over 100 ms in 200,000, against 23 to 40, in three runs). The slow inserts of every engine wait for the WAL's fsync; calipers's come near its folds and when the kernel flushes, every 30 s. From 8 to 64 connections calipers loses 10% of its queries a second, HNSW 5%. calipers's rates at 64 and 256 connections come from a run on its fixed build (80bd2ee), not in turn with HNSW's and VectorChord's, whose indexes did not change; in turn with them, on the build before, calipers served 4,621 queries/s at 64. VectorChord's setting found 0.932, not 0.97. Above 1,024 dimensions each backend still makes its own 16-bit copy of the basis (3.8 MB at 1,536); many connections were not measured there. Until pg_calipers edd9374, each backend laid out its own copy of each index's unfolded rows, about 2 KB a row at 768 dimensions: 64 connections that searched 100 partitions of about 2,400 unfolded rows each ran the server out of memory (JOURNAL P122). The node now lays them out once, in files every backend maps; 8 new backends over 9,000 unfolded rows grew 0.4 MB each, the same as over a folded index. The 64-connection partition run has not yet been repeated on this build. An index with no segment yet still keeps its rows in each backend (P121). With many writers VectorChord still inserts 27% to 47% more rows a second than calipers, with fewer slow inserts (16 over 100 ms at 16 writers, against calipers's 64; P134). |
| "Updates that change only a filter column make it rebuild itself all day, and stall the replicas." | `lab/vec/updates.py` (pg_calipers e11fa84): 200,000 rows of Cohere 1M as halfvec(768), a streaming standby, 500 updates a second for 10 minutes of `UPDATE docs SET status = ... WHERE id = <random>`, while the standby answers 100 queries a second (calipers at `calipers.recall` 0.95, HNSW at `ef_search` 40). With `status` out of the calipers index: 62% of the updates HOT, no automatic REINDEX, standby p50 1.9 ms and p99 5.7 ms with no timeout, against HNSW's 5.0 and 16.1 ms, and 43% less WAL an update. With `status` in the index: no update HOT, and the 300,000 updates of 200,000 rows set off one automatic REINDEX CONCURRENTLY (14 s); the standby then made its cache again from the table for 6 s, and 469 of its 60,000 queries (0.8%) passed a 500 ms timeout (JOURNAL P138; red team round 26, A3). | A column updated often belongs out of the index (a B-tree beside it serves the filter). The rebuild rule counts each row vacuum removes, so a table updated N times its size a day is rebuilt about N times a day (at 10M rows and 1,000 updates a second, every 2.8 hours), and that trigger is not settable apart from `calipers.reindex_growth`. Run closed-loop (each client sending as fast as it can), calipers took 3 to 5 times HNSW's update rate on the same 4 cores, and its standby, sharing them, timed out more; HNSW's recall at `ef_search` 40 was not measured here. |
| "Under memory pressure it takes the whole server down." | Under strict overcommit (`vm.overcommit_memory = 2`, as the Postgres manual advises) or an address-space limit, an allocation past the limit fails; in Rust a failed allocation the code cannot hand back aborts the process, and Postgres then ends every session and runs crash recovery. Before round 26 (JOURNAL P138) it did: a CREATE INDEX of 50,000 rows of `halfvec(768)` under a 1,200 MB address-space limit aborted the backend and restarted the server, because faer's matrix product gave each build thread a buffer of twice the L3 the CPU reports, allocated whole (1 GB a thread on this VM, which reports a 504 MiB L3); pgvector's HNSW build under the same limit ran. Now (pg_calipers e11fa84) the buffer is capped at 32 MB a thread, and a build first estimates its need (up to 15% high on the runs it was fitted to) against what the commit limit or the address-space limit leaves: fewer threads where that holds it (a NOTICE), else `ERROR: out of memory` before it starts. pg_calipers `tests/once.py` X62, under `prlimit --as`: builds that fit run, exact; one under a tighter limit, a 4,096-dimension build (about 1.3 GB of d x d matrices), and both under a simulated 450 MB commit limit give the ERROR or take one thread; another session keeps its transaction and the log shows no crash (on the library before: three crash restarts). Build times did not change (1% slower to 12% faster per case, in turn). | Round 27 (A1) found the same class on a standby: the arrays a node makes for a cache's mask, view or fold-forward from the pages (8 to 16 bytes a row each) aborted where refused; they now fail with the ERROR too (pg_calipers `3ecc058`, X64, JOURNAL P138). The check reserves nothing, so two builds or rebuilds started together each see the whole room. Other allocations, smaller and not sized by rows, can still end the backend if the limit is reached exactly at one of them. The estimate may refuse a build that would just fit. Strict overcommit itself was not tested (it is a setting of the whole machine): the commit-limit path was checked with a fault point. Under the default overcommit, and in Kubernetes, memory exhaustion ends in the OOM killer whatever the index. |
| "It is fast only on Apple silicon." | On Cohere 1M on x86, HNSW is 2.5 to 6.2 times slower than calipers at nearby recall (0.9446 to 0.9856 for calipers; HNSW's recall is 0.001 higher in each pair), and 7.1 to 8.4 times slower at its 0.9966 than calipers at 0.998 (1.09 to 1.29 ms, in two later sessions of 200 queries; this ratio compares sessions on different days, and the host's speed moved by up to 1.5 times between days (JOURNAL P82), so the true ratio may be about 5 to 13 times); 3.3 to 8 times on ARM. Exact search took 13.0 ms on an earlier build (2b958f4, 200 queries, the index with filter columns) and 15.4 ms in the scorecard below (9d432c3, 500 queries), and 15.8 ms on pg_calipers 163ecbd with read checks (JOURNAL P86), less than HNSW needed for 0.998 (19.2 ms). These times are from before the virtual machine restarted on 2026-12-10; it has been about 1.2 times slower since (JOURNAL P88), and exact search then took 18.7 to 18.9 ms of CPU and 22 to 30 ms a query (P90, P100, P103). On the build of P134 (library 11c76bd0) it took about 20 ms on a `vector` index and 40 to 46 ms on a `halfvec` index of the same rows, a difference not yet explained; on the build of P138 (library 1175df81), in turn with 11c76bd0 on one host, one client made 26 to 29 exact queries a second on the `halfvec` index (11c76bd0: 27), about 35 to 38 ms each: slower than HNSW's 19.2 ms for 0.998, and not timed in turn with HNSW. | Exact search is still 3.5 to 4.2 times slower than on ARM (3.7 ms): it reads about 7 GB/s, about 70% of what one thread here reads while it writes as much (about 10 GB/s; JOURNAL P102, `bw.py`). Some gain is left, but not twice. |
| "It is fast only at 768 dimensions." | OpenAI 500k, 1,536 d, x86, all five engines in one session with their plans checked: from 0.95 recall up calipers is the fastest, 0.9914 in 1.53 ms against HNSW's 6.46, VectorChord's 12.0, PRISM's 3.67 to 4.13 and DiskANN's 16.6; 8 clients near 0.99: 2,475 queries/s against 689, 453, 1,118 and 295. At LIMIT 100, up to 0.992 recall (its highest approximate setting run), it is faster than PRISM, and than HNSW wherever HNSW reaches the recall; above that we ran only its exact search (31.6 ms), and PRISM's 0.9953 (12.9 ms) and 0.9999 (28.4 ms) and HNSW's 0.9952 (21.7 ms) and 0.9975 (30.5 ms) are faster. Exact in 24.6 ms, against 2.66 s for a sequential scan (see "OpenAI 500k, 1,536 d, x86"). At 3,072 d (no real 3,072-d set was reachable: OpenAI 500k's first 200,000 rows, lifted to 3,072 d with noise in the added 1,536 directions; HNSW refuses `vector(3072)`), with the engines timed in turn and the 16-bit basis (`calipers.half_basis`): near 0.975 recall PRISM is a little ahead (0.9767 in 2.63 ms against calipers's 0.9703 in 2.58), and VectorChord's 0.9747 in 3.89 ms is slower than calipers's 0.9873 in 2.91; from 0.99 up calipers is the fastest: its 0.9980 in 3.03 ms beats PRISM's 0.9920 in 3.91 (1.3 times) and 0.9973 in 6.17 (2.0 times), and VectorChord's 0.9883 in 7.03 (2.3 times); on `halfvec` (before the 16-bit basis) 1.11 to 1.56 times HNSW from 0.984, 5.9 times at 0.999 (see "3,072 d, x86"). | Near 0.85 recall PRISM is 1.2 to 1.4 times faster and VectorChord 1.1 times; at LIMIT 100 below 0.90 VectorChord is 8% to 14% faster. calipers rotates each query by a dense PCA basis (7.9 MB at 1,536 d), where the others use a Hadamard transform. In this run `calipers.recall` targeted the top 10, so at LIMIT 100 it found less than its target; pg_calipers 9e44edf measures the top 100 too, and on Cohere 1M every target then held at LIMIT 20 to 100 (P102; OpenAI 500k not rerun). At 3,072 d, below 0.95 recall PRISM and VectorChord are about 1.2 times faster even with the 16-bit basis (1.6 to 1.9 times without it), and HNSW on `halfvec` was 1.1 to 1.5 times faster before it. The basis there is 34 MB; its 16-bit copy costs each backend that searches the index 17 MB of its own memory (`calipers.half_basis = off` gives it back). |
| "It is fast only on LLM embeddings." | On SIFT 500k (128 d, L2) and GloVe 1M (200 d, cosine), each HNSW and VectorChord setting is slower than a calipers setting of equal or higher recall: on SIFT by 1.6 to 5.7 times (0.9922 in 0.55 ms; HNSW 0.9946 in 3.34, VectorChord 0.9918 in 2.11), on GloVe by 1.6 to 10 times (0.955 in 2.13 ms; VectorChord 0.928 in 9.39, HNSW 0.929 in 21.9). On the pinned build 4cf1a30, the three engines in turn on GloVe 1M (JOURNAL P82): 0.8686 in 1.50 ms against HNSW's 0.8690 in 10.2 and VectorChord's 0.8852 in 7.81; 0.9136 in 1.86 ms against 0.9100 in 18.8 and 0.9278 in 11.9; 0.9542 in 2.96 ms, which HNSW did not reach. All three ran 1.3 to 1.5 times slower than on 2026-12-07, HNSW and VectorChord (whose builds did not change) by 1.3 to 1.4 times: the machine was slower that day. On the current build, which checks each cache unit on every read (JOURNAL P84, on by default since 2026-12-09), calipers's GloVe times are 1.3 to 1.9 times those of c42c831 (on another day): 0.819 in 1.34 ms at 512 lists, 0.9465 in 3.64 ms at `calipers.recall = 0.95`, the exact search 102 to 106 ms (JOURNAL P103, three rounds); each HNSW and VectorChord row of the GloVe table is still slower than a calipers setting of higher recall, by 2.1 to 6.0 times, but those rows were measured on 2026-12-07 and 12-08. With 4 clients, 1,881 queries a second at 0.955 on GloVe against HNSW's 193 at 0.929 and VectorChord's 393 at 0.928. calipers reached 0.9986 on SIFT (2.92 ms, with `calipers.tail = 1`) and 0.989 on GloVe (3.47 ms); our sweeps of HNSW stopped at 0.997 and 0.929, of VectorChord at 0.993 and 0.964. Exact search takes 10.1 and 81.5 ms, against 122 and 962 ms for a sequential scan. The indexes are smaller: 134 and 353 MB with the cache file, against 385 and 710 MB for HNSW and 349 and 547 MB for VectorChord (see "Few dimensions"). On Cohere 500k with its variance spread half way to even (whitened with exponent 0.5: 370 effective axes of 768, flatter than any real set we ran), calipers is still the fastest at each recall: 0.9645 in 1.75 ms against HNSW m 32's 0.967 in 4.40, 0.9855 in 2.20 against 0.9875 in 7.62, 0.9965 in 2.88 against 0.9975 in 13.0; VectorChord 2.3 to 9.7 times slower (JOURNAL P126). | On Cohere 500k whitened so that every axis has the same variance (no embedding model makes such vectors), HNSW wins: 0.922 in 3.00 ms against calipers's 0.9165 in 8.06, 0.981 in 8.66 against 0.9775 in 11.4, and from 0.99 calipers searched every list (107.6 ms) where HNSW m 16 found 0.9945 in 15.5 (JOURNAL P126). On the half-whitened rows `calipers.recall = 0.95` found 0.944, under its target (a calibration run is queued). On GloVe, whose neighbours stand out least from the other rows, exact search takes 81.5 ms, 5 to 6 times its time on Cohere 1M; 102 to 106 ms on the current build with read checks (89.6 ms with `read_checks = false`). On SIFT the default `calipers.tail` stops near 0.994, so `calipers.recall = 0.995` found 0.993; above 0.993, set `calipers.probes` and `calipers.tail = 1` by hand. With 4 clients below 0.85 recall on SIFT, the three engines are within 10% of each other. |
| "You tuned the competitors badly." | On GloVe 1M, the set where HNSW did worst, we built HNSW again with twice the links and twice the build effort (m 32, ef_construction 400). Its ceiling in our sweep rose from 0.92 to 0.97, but each `ef_search` took about twice as long, and it was 11 to 16 times slower than calipers at nearby recall: 0.952 in 27.0 ms against 0.947 in 1.71, and 0.9665 in 42.9 ms against 0.9855 in 3.17. Its build took 26 minutes, against 1 minute for calipers (see "Few dimensions"). The scorecard's HNSW is m 16, ef_construction 200, searched up to `ef_search` 1,000. VectorChord at 4,000 lists (Cohere 1M, in turn with calipers; JOURNAL P100) reached 0.9845 in 5.6 ms, against 0.9895 in 8.8 to 9.0 ms at 2,000 lists; calipers gave 0.9895 in 1.16 to 1.27 ms. | At Cohere 10M, HNSW was built with ef_construction 64 (11 hours) and not rebuilt stronger. VectorChord was tried at 2,000 and 4,000 lists only, with epsilon 1.9. The writes, churn, drift and 10M runs built it with `rerank_in_table`. Against its index with full vectors on another day, and measured against calipers on each day, the option cost it 0.8 to 1.3 times (P100; not in turn, for lack of disk); were VectorChord 1.5 times faster in those runs, no comparison in them would change sides. No engine's own engineers tuned it for these runs. |
| "A dedicated vector database is faster." | **Without a filter, no: calipers is faster from about 0.98 recall up. With a filter, version 0.4.0 and Qdrant are close (next column).** Qdrant 1.20.3 side by side with calipers, each setting of both within the same minute, compiled clients on a core of their own (Cohere 1M; JOURNAL P158; see "Against a dedicated vector database"). No filter, against Qdrant's larger graph (m 32, `ef_construct` 256, int8 with rescoring): the same server CPU near 0.98 (0.986 against 0.979), 26% less near 0.99 (0.995 against 0.990), 2.4 times less against Qdrant's 0.993. One client waits 30% to 62% less, and 8 clients get 1.1 to 2.7 times the queries a second. On an earlier host (P118, P106) calipers's lead was larger: 1.3 to 1.4 times less CPU near 0.98 and 2.0 times near 0.99, since Qdrant cost 1.5 times as much there and calipers the same. Exact search with no filter: 15.9 to 30.0 ms, against 104 to 316. A 1M build: 48 to 150 s, against 392 to 1,419 s for Qdrant to index. Under a filter, with pg_calipers 0.4.0 and Qdrant set up for tenants (P161, on another host than P158), one client waits 18% to 66% less with calipers, and calipers costs 8% less server CPU under 1 in 10,000 and 14% less under 1 in 100 near 0.994. | **Under a filter Qdrant still costs less server CPU in some cases.** Against pg_calipers 0.4.0 (P161), Qdrant set up as its multitenancy guide says (a graph per tenant) costs 9% less under 1 in 1,000 (0.24 against 0.27 ms, both exact), and under 1 in 100 26% less near 0.98 and 13% less near 0.99. 8 clients then get 1.02 to 1.2 times the queries a second from it. Before 0.4.0 the gap was much larger: 1.85 times Qdrant's CPU under 1 in 1,000 on that host, 2.14 times on P158's. We did not run 0.4.0 on P158's host. Our earlier runs gave a smaller gap, and gave calipers the lead in queries a second: their Python client for Qdrant used 0.24 to 0.93 ms of CPU a query on the servers' cores, and kept Qdrant from the load at which it is cheapest. Near 0.85 recall without a filter the two cost the same (P106), and Qdrant's default graph with int8 in one segment costs less below 0.9 (P87). Every Qdrant run before 2026-12-24 used its development mode by our mistake; the mode did not make Qdrant slower (P158). Keeping the vectors in the row (`SET STORAGE PLAIN`) cuts calipers's cost under filters (P90), but it is a trade: a scan that reads no vector reads 3.9 GB (a count took 526 ms against 22 to 30), an update of another column writes 4.4 times the WAL, and a row must fit a page. One machine and one data set; Qdrant was not tuned by its builders, and its distributed mode was not measured. |
| "Weaviate is faster." | Weaviate 1.41.3 (release binary, its defaults: HNSW with maxConnections 32, efConstruction 128, no compression) on the same machine, rows and 500 queries, with calipers (library 70e983b2) run in turn the same day (Cohere 1M; JOURNAL P103). Without a filter, from 0.86 to 0.994 recall, calipers answers 1.9 to 4.3 times faster by the client's clock (0.9948 in 1.51 ms against 0.9934 in 6.51), and 1.1 to 3.6 times faster than the time Weaviate itself reports for each query (5.51 ms there; 0.99 against calipers's 0.91 near 0.86), though Weaviate's Python client used 0.39 to 0.79 ms of CPU a query on the same cores and no compiled client was run against Weaviate; 8 clients get 1.4 to 4.4 times the queries a second (2,773 against 631 there), at 1.3 to 4.4 times less server CPU a query. Under a filter that keeps 1 row in 100, Weaviate's default (brute force over the rows that pass, below its 40,000-object cutoff) returns the exact answer in 10.5 ms at 497 queries/s from 8 clients; calipers's exact answer takes 1.77 ms at 2,493/s. With the cutoff lowered so that its graph is searched, ACORN found 0.47 to 0.75 of the true 10 (0.81 even at ef 20,000, where it walks every allowed object it can reach; Weaviate's own exact search under the same filter returned our 10 on all 200 queries, so the filter and truth are right: JOURNAL P113), sweeping took 46 ms for 0.99, and PathSeer 27.9 ms for 0.9748 and 55.8 ms for 0.9924, against calipers's 0.9748 in 1.21 ms and 0.9946 in 1.47. Weaviate held 6.6 GB resident after its load (9.3 GB at most). | calipers's sweep had no point between 0.9948 (1.51 ms) and its exact search (23.6 ms); Weaviate's 0.9978 in 11.4 ms and 0.9994 in 20.7 ms lie in that gap. Our first run sent ef with each query, which Weaviate 1.41.3 ignored: its rows (build `weaviate-1.41.3`) all measured its dynamic ef. Weaviate's Python gRPC client used 0.39 to 0.79 ms of CPU a query on the server's 4 cores, against psycopg's 0.12 to 0.13. One machine, one data set, Weaviate's defaults; its compression, its replication and its multi-node mode were not measured. |
| "OpenSearch and Milvus are faster." | OpenSearch 3.10.1 (Faiss) and Milvus 3.0.8, each with HNSW (m 16, ef_construction 200) in one segment, on the first 250,000 rows of Cohere 1M and the same machine, in turn with calipers (`lab/vec/storesbench.py`, three rounds, JOURNAL P152). Near 0.993: calipers 0.57 to 0.72 ms, OpenSearch 4.4 to 4.7, Milvus 4.9 to 5.4; with 8 clients, 6.1 to 7.9 times OpenSearch's queries a second and 6.9 to 9.7 times Milvus's. With a filter of 1 in 100, all three found every true neighbor of the sample's queries (recall 1.000): 0.47 to 0.56 ms, 0.83 to 1.13 and 2.4 to 2.9. The server's CPU a query says the same. Milvus's IVF_RABITQ was slower than its HNSW at like recall. | A quarter of a million rows, one shard, one machine: both stores are made to spread over many machines, and that was not measured. No GPU, and no compressed vectors but IVF_RABITQ. Elasticsearch, Chroma, Pinecone and turbopuffer were not measured. |
| "It falls apart at a large LIMIT." | GloVe 1M, the hardest set we have: at LIMIT 100 each HNSW setting is slower than a calipers setting of higher recall by 2.3 to 5.8 times, and each VectorChord setting by 3.9 to 8.6 times below the top (0.913 in 4.04 ms; HNSW 0.870 in 23.3, VectorChord 0.890 in 24.0). On the current build, with read checks, `calipers.recall = 0.9` finds 0.9128 of the top 100 in 7.01 ms and 0.95 finds 0.9763 in 11.9 ms (JOURNAL P103). At LIMIT 1000, HNSW stops at 0.745 (`ef_search` is capped at 1,000; its iterative scan found the same), where calipers takes 14.0 ms against its 26.9; calipers gives 0.948 in 23.7 ms against VectorChord's 0.950 in 152, and the exact top 1,000 in 96 ms against VectorChord's 0.992 in 319. With 4 clients at LIMIT 1000: 189 queries a second at 0.948 against VectorChord's 28 at 0.950 (see "LIMIT 100 and LIMIT 1000"). | `calipers.recall` targets the top 10, so at a large LIMIT it finds less than its target (0.95 found 0.913 of the top 100 and 0.843 of the top 1,000): set `calipers.probes` from a sweep. On GloVe a large LIMIT needs many lists (8,192 of 15,625 for 0.95 of the top 1,000). |
| "Near-duplicates break it." | 138,000 rows of Cohere 1M, 2,000 of them given 19 near-copies each (noise 0.01: the 10 nearest rows of a query near a group lie within about 5e-5 of each other in cosine distance). calipers's exact search and each `calipers.recall` target from 0.9 to 0.99 returned exactly the sequential scan's 10 rows for each of 400 queries, near a group or not (recall 1.0; JOURNAL P102, P103). HNSW at `ef_search` 40 to 400 reached 0.908 to 0.996 on random queries; near a group it found the true rows up to ties from `ef_search` 100; for 16 to 20 of 200 queries at every setting its 10 rows differed from the sequential scan's only in which of near-equal rows (distances within about 5e-5) it returned. Near a group, calipers took 1.7 to 1.9 ms at the targets against HNSW's 2.4 to 10.8 ms. calipers's index is 4 MiB of pages against 539 MiB, built in 12 s against 325 s; its codes are in a cache file beside the pages, whose size we did not log here (about 900 MB a million rows in P104, so about 125 MB at 138,000). | Before pg_calipers 8e9affdf (kernel cb7afa8), calipers's approximate searches near a group took 5.2 to 6.3 ms, more than its exact search (2.4 ms): a search of some lists found no row to close its result with, and searched again, wider (JOURNAL P103). Only one kind of near-duplicate was tested: Gaussian noise on copies of real rows, in a set of 138,000 rows. |
| "It works only with limited data types." | `vector`, `halfvec`, `sparsevec` (up to 16,000 dimensions) and `bit` (Hamming, up to 16,000 bits), and arrays of `vector` and `halfvec`, each row ordered by its nearest member to one query vector or matched by `==>` predicates. A set of query vectors orders rows by MaxSim (late interaction, as ColBERT and ColPali score) through `<<=>>` and `<<->>` (pg_calipers f859e69, P143; once.py X81: 240 queries in the exact order); on a synthetic corpus Qdrant is faster near 0.98 recall and has a shorter tail, and `calipers.recall` does not apply to these scans (see "Multi-vector search"). L2, cosine and inner product (`<#>`), all exact in once.py's and check.sql's cases; the differential fuzzer covers `vector` and `halfvec` only, not `sparsevec`, `bit` or arrays of vectors (round 26, A4). Filter columns of `int2`, `int4`, `int8`, `bool`, `date`, `timestamp` and `timestamptz`, with `=`, `<`, `<=`, `>`, `>=`, `<>`, `IN` and `= ANY`; and of `uuid`, `text` and `varchar` (kept as a 64-bit hash under the column's collation, ICU's case-insensitive ones too), with `=`, `IN` and `= ANY` (pg_calipers 03c6153); and of `float4`, `float8` and `numeric`, and a JSONB number through an expression column such as `((doc->>'price')::float8)`, with the same comparisons but `<>` on `numeric` (pg_calipers b06025b, JOURNAL P125: 30 filters exact, among them NaN, -0 and `numeric` values 1e-20 apart; recall 0.9525 to 0.985 at `calipers.recall` 0.95); and of `jsonb`, with `@>` (also `<@` with the column on the right, and `@> ANY`), kept as a 64-bit signature of its paths as GIN's `jsonb_path_ops` hashes them (pg_calipers `ea3dca4`, P132: 27 filter shapes, among them arrays of objects, arrays in arrays, values in TOAST, generic plans and an expression column, exact; recall 1.000 at 0.9). | Under inner product an index admits rows up to M, the longest row at build time times `norm_headroom` (1.1): an insert of a longer row is refused with an error and a HINT to REINDEX, and during the REINDEX CONCURRENTLY that fixes it the old index still refuses such rows; pgvector's HNSW takes any length (round 23, A4; how long the refusals last was not measured). No L1 (taxicab) distance (`<+>`), which pgvector's HNSW indexes for `vector` and `halfvec`: the kernel bounds Euclidean distance, and the bound it gives on L1 is too loose to skip any list, so an L1 query reads every row (a table can keep an HNSW L1 index beside its calipers index). No Jaccard distance for `bit`. A `sparsevec` row is stored densely, so very wide sparse vectors (SPLADE-style, 30,000 dimensions) are refused. `sparsevec` was tested for correctness only: its speed and memory were not measured, and dense storage makes it costly above a few thousand dimensions. pgvector's HNSW indexes `sparsevec` of any dimension with up to 1,000 non-zero elements; a table can keep such an index on its sparse column beside a calipers index on its dense column. `<>` and ranges on `uuid` and `text` columns, `<>` on `numeric`, `NOT IN`, and filter columns of `char(n)`, `interval`, `money`, ranges and PostGIS types go to the executor (an enum column is a filter column for `=`, `IN` and `= ANY` since round 23, A9, once.py X46; `<>` and ranges on it go to the executor; geographic filters stay with the executor, where Qdrant and Weaviate filter them inside the search), as do jsonb's `?`, `@?`, `@@` and `->>` comparisons (LangChain's PGVector store filters with `jsonb_path_match` and `->>`). A jsonb row whose signature only collides with a filter passes the index and is dropped by the executor (about 1 row in 50 for one scalar against rows of 5): a filter few rows match is faster through GIN, and the planner weighs this only once the backend has mapped the cache (a new backend's first such query took 218 ms where GIN takes 0.6, P133). |
| "It is not crash safe." | After 40 power cuts under writes, folds, VACUUM masks and REINDEX CONCURRENTLY (a FUSE layer drops every page not synced, keeps half of them, or also undoes directory changes not synced): every cycle recovered, 0 committed changes lost, 0 differences in exact search, `calipers_verify` sound (JOURNAL P116, P164). With `fsync` off, the same cut broke recovery. After a kill without a checkpoint: 0 differences. After a fault injected between a fold's dead-row bits and its metapage: 0 differences. The old build returned wrong rows there in 107 of 200 queries. A cache file with 64 KiB zeroed fails its checksum, and calipers makes it again from the table (from the pages with `codes_in_pages`). A write through a cache file's map that faults (SIGBUS: a copy-on-write file system with no room, or a file cut short) gives an ERROR and leaves no file, and the server does not restart (pg_calipers `f70251d`, once.py X73, JOURNAL P141). A build flushes its cache file and its spool and fails on a writeback error, which raises no signal: on a loop device that failed its writes (once.py X75), `CREATE INDEX` failed with "No space left on device" and left no index; the round 29 library committed the same index with no error. | The power-cut test ran at 20,000 rows, on library bdf461ec (P116) and again on the code of 0.5.0 with one fix (P164: the cuts dropped cache pages in all 40 cycles). The fix: 0.5.0 itself, with `calipers.preload` on, can log "ERROR: invalid page" after a cut in the middle of a REINDEX CONCURRENTLY, for the unused index that this leaves; no answer was wrong. The test has limits: its layer takes an fsync as durable at once, so a disk that loses a flushed write is not modelled, and no 1M-row rebuild was cut. A cache file is synced before its rename, and its directory after since pg_calipers 181abd9. Postgres's page checksums do not cover the cache file. Read checks (the default since JOURNAL P84) check each unit of the cache a search reads, at each read; a search that reads damaged bytes warns and answers from the table. Bytes that no search reads are checked when the whole file is read: by `calipers_verify`, by a backend's first map of a file the server has not noted, by a fold (since 181abd9: before, a fold copied damaged bytes into the next file under a new checksum, and once.py V3 then found 41 of 100 exact answers wrong), or every `calipers.verify_interval` (a day by default, and only with `calipers.preload`); the read keeps a connection to the database (about two minutes for each 7.1 GB at the default rate), so `DROP DATABASE` fails meanwhile, and until pg_calipers `965b022` a database's or role's `transaction_timeout` shorter than the read ended it every time (round 29, A2; once.py X71). An index built `WITH (read_checks = false)` has only these whole-file checks, and until one runs, its searches can return wrong rows. The write-map faults of X73 are injected at fault points; X75 is one real device with one file system (ext4 on a loop device); a full btrfs volume was not tested. **Terminating a fold worker could restart every session** in pg_calipers `798c198` (2026-12-10) to `517c772`: the last step of a fold ran on threads that did not block signals, and a SIGTERM that reached one as it started aborted the worker. In a test that ends workers at random points, the server crashed in 7 of 7 runs, after 7 to 194 workers. No committed row was at risk. Fixed in pg_calipers `a6102ba`: the same test ended 5,004 workers with no crash and no wrong answer (once.py X84, JOURNAL P149). It is the likely cause of a crash restart in once.py W2 on 2026-12-18, whose log was not kept. Neither 0.2.0 nor 0.3.0 has this fault. |
| "It does not scale out." | Across simulated machines (2 ms links through a proxy that can cut them): a synchronous standby served 2,867 reads of the row just written with 0 failures; two failovers under writes lost 0 acknowledged writes, and the old primary, brought back with pg_rewind, answered exactly; a standby cut off for 80 s while the primary ran REINDEX CONCURRENTLY gave 0 wrong answers during and after (see "Several machines"). With 1% of the packets lost in each direction and 20 ms links, the same failover and partition tests passed again, and a standby cut off silently (every packet dropped, no reset) while the primary folded 227 times gave 0 wrong answers during and after (JOURNAL P114). Over four shards of 250k rows, scatter-gather gives 3.3 times HNSW's throughput at recall 0.99. Through a postgres_fdw coordinator the merged answer is exact (0 of 100 queries differ). A function that queries each shard alone, `nearest(q, k)`, sends the LIMIT to each shard: 46.3 ms a query instead of 185.4 in the latest run (JOURNAL P118; 29.6 against 106.8 on an older library on 2026-12-03; we did not find why the latest run is slower). dblink's asynchronous calls (contrib, shipped with Postgres) ask the four shards at once from inside Postgres: 10.2 ms against 39.5 ms for the same calls one after another, still exact (JOURNAL P118). | Through postgres_fdw the shards are still queried one after another, and each sends its 10 rows' vectors as text; dblink's asynchronous calls avoid both, but need a function written for the query (pg_calipers's `docs/shards.md` has one, and once.py X91 runs it: JOURNAL P156). For low latency, query the shards from the application (1.64 ms median above). Citus 15.0.0 works too: a coordinator and four workers on one computer gave exact answers through an index on each shard, and moving shards under searches and inserts gave no wrong answer and lost no confirmed row (JOURNAL P173). The work of a search grows with the number of shards for every index. On 16 shards of 62,500 rows by id, at a recall of 0.99 or more, HNSW did 5.0 times the work of calipers. Rows split by topic halve that work again, and are approximate. The four shards ran on one 4-core machine, so the 3.3 times is throughput on one machine, not what four machines give: no test adds machines and shows capacity growing. The tests across simulated machines used Cohere 100k; 10M rows across machines was not tested. |
| "It is hard to run." | `idx_scan` and EXPLAIN's index searches count calipers scans. On Postgres 18, EXPLAIN ANALYZE also shows, for a calipers Index Scan, its searches, the lists it read of all lists, whether the answer was exact, and its passes over the table (pg_calipers `78e9f0f`, X68, JOURNAL P139; not for bitmap scans, parallel workers or Postgres 17). `pg_stat_progress_create_index` shows the build's phases. A cancel, `statement_timeout` or `pg_terminate_backend` stops CREATE INDEX within about 0.2 s (terminated on a 10M build: no files left), but not during the eigendecomposition, which reads no stop flag (about 0.1 s at 768 dimensions and 2.5 s at 4,096 on 4 threads, growing with the cube of the dimension; a cancel waits for it, and since round 26's A8 `pg_terminate_backend` ends the backend within about 6 s, and `calipers.max_build_threads` caps a build's threads for the whole server: pg_calipers `3ecc058`, X63, JOURNAL P138). `ALTER EXTENSION pg_calipers UPDATE` goes from 0.1.0 to 0.2.0 and from 0.2.0 to 0.3.0; `tests/once.py` P3 checks that the operator classes' operators and the names of the functions and views then match a fresh install (not their bodies, volatility or privileges), and old indexes answer exactly. DROP INDEX, DROP TABLE, TRUNCATE and REINDEX remove the cache file at commit. Its disk comes back when no backend maps it: each backend lets go of it at the end of its next transaction, so an idle pooled connection keeps it (`calipers_files()` lists it as `removed, still mapped`). A 1M build takes 65 to 150 s, against 667 s for HNSW. | Since pg_calipers c2d7438 (format 5) the codes are stored once by default, in the cache file; `codes_in_pages = true` keeps them in the pages too, at twice the disk (see "Storing the index once"). The first connection after a restart verifies the cache file once: at 10M, 6.1 s with 0.2.0's file (e4ddfba), 1.9 to 2.1 s with format 5 (c2d7438), and 0.36 s with `calipers.preload` (see "Storing the index once"); once one backend has noted the file, later ones take 15 to 54 ms. After a restart, one backend reads each cache file whole while the others wait for it, and a read that a cancel or `statement_timeout` ends keeps its progress for the next one (pg_calipers 31a2782, `tests/once.py` X43, X47, X50). 64 connections at once after a restart got their first answer in 785 ms at the median on Cohere 1M, against 26.1 s when each read the 608 MB file itself (`lab/vec/herd.py`, JOURNAL P136). A standby removes a dropped index's cache only when a backend there uses it, or at its next rebuild. |
| "Filters are slow." | One calipers index serves every filter value. Many tenants in one table (Cohere 1M, pg_calipers a85d625): with 1,000 rows a tenant calipers answers exactly in 0.65 to 0.72 ms, against 4.38 ms for a b-tree on the tenant column, then a sort, 40 ms for VectorChord's prefilter at 0.88 recall and 227 ms for HNSW's iterative scan at 0.98; with 100 rows a tenant, 0.48 ms against the b-tree's 0.70. Each of these timings asked one tenant for all its queries, so the tenant's bitmap was already built in that backend after the first. A new tenant on each query, as behind a pool (`lab/vec/tenantmix.py`: Cohere 1M as halfvec, tenants of 40 to 86 rows, one connection, 2,000 exact searches; red team round 25, A2), took 0.924 ms at the median on pg_calipers ecef7904, against 0.335 ms for one tenant on every query and 0.294 ms through the b-tree and a sort: a value new to a backend read 8 bytes a row of the column, 0.59 ms at 1M rows, growing with the rows. Since pg_calipers 6214385 a backend groups such a column's rows by value once it has met 4 values it did not keep (`calipers.filter_order_memory`, 64 MB a backend by default), and a new tenant took 0.653 ms (9 tenants in turn, one more than the backend keeps: 0.664 ms before, 0.485 ms after; one tenant: 0.403 ms). Each backend keeps its own order for its life (about 4 MB at 1M rows, 40 MB at 10M). With the default budget no order is made past about 12 million rows, where each new tenant still reads the column whole (about 6 ms at 10M, predicted); measured at 1M only (round 26, A2). `calipers.recall` held every target from 0.8 to 0.99 under every tenant filter from 1 row in 10 to 1 in 10,000 (tenants of equal size, `id % N`, on a column the index holds; see "Many tenants in one index"). A filter the index does not hold relies on the plan's estimate and the share test: tenant filters on a JSONB key found 0.70 to 0.90 of the true rows before pg_calipers `35a9235` and 0.90 to 1.000 after (JOURNAL P94); on 8 hash partitions, 0.99 against one table's 0.965 (JOURNAL P95). With 1 row in 100 passing, calipers gives the exact answer in 1.69 ms. HNSW's iterative scan over one index reached at most 0.952 recall in our sweep, in 46 ms; we did not raise `hnsw.scan_mem_multiplier`. VectorChord's prefilter needs 18.8 ms for 0.965 at probes 320, the highest we ran, where its recall was still rising. A b-tree, then a sort, takes 62 ms. In one session (build 1f580a4), a partial HNSW index built for the one value was slower than calipers at equal recall: 0.996 in 1.40 ms, against 0.995 in 0.82 ms. In an earlier session it gave 0.995 in 1.19 ms, against 1.28 ms for calipers on the build before the x86 kernels. With 1 row in 10: 0.985 in 0.88 ms, against 2.55 ms for the partial index. Filters that go with the vector, and filters on a column the index does not hold (Cohere 1M, pg_calipers 497e7bf): at target 0.9, a topic far from the query found 0.994 in 2.7 ms, against HNSW's 0.883 in 261 ms and VectorChord's 0.473 in 69 ms; `price < 1`, which the executor applies, found 0.998 in 22.3 ms at 0.99, against HNSW's 0.952 in 29.4 ms. Each scan takes its LIMIT and the share of rows that pass from its own plan, so saved plans, UNION ALL branches and partitions each get theirs (see "Filters that go with the vector"). | An `OR` across two filter columns goes to the executor (Postgres 18 makes one of values of one column `= ANY`, in the index). One that 1,283 of Cohere 1M's rows pass (`tenant = 1500 OR tags @> '{450}'`) was planned through the calipers index, read on through about 6,000 rows, each fetched from the table, and took 120 to 133 ms, against 1.5 to 1.9 ms for a BitmapOr of the b-tree and a GIN index and a sort. Pricing the scan's pass over the table (pg_calipers dfc9639) did not change that plan; since pg_calipers 8fb1e24 the planner also prices the table pages the LIMIT's rows are on, and it takes the BitmapOr (1.6 ms; once.py X59 (d)). A UNION ALL of one search a term took 1.7 to 1.9 ms. A filter on a column that is not in the index goes to the executor, and the scan then relies on its plan's estimate of the share of rows that pass (for prepared statements, see "Prepared statements break its recall" below): at target 0.9, `price < 10` found 0.942, against HNSW's 0.961. A topic far from the query with `price < 10` found 0.987 at target 0.99. Under a filter the index does not hold, each row the scan hands out was priced as one page read until pg_calipers `965b022` (JOURNAL P140): at `random_page_cost` 1.1 a filter that kept 0.1% of Cohere 1M's rows under LIMIT 100 took the calipers scan, 667 to 756 ms, against 149 ms for a sequential scan, and a filter with a B-tree that kept 1% under LIMIT 10 took it, 67 to 73 ms, against 15 to 17 ms for a bitmap scan and a sort. The work of those rows is now priced too, with constants measured on this machine; in `lab/vec/pricesweep.py`'s sweep (0.01% to 10%, LIMIT 10 and 100, `random_page_cost` 4 and 1.1) the planner took the faster plan or one within 10% each time (once.py X69). Filter columns must be integers, booleans, dates, timestamps, floats, `numeric` (no `<>`), `uuid`, `text` or enums (the last three with `=` and `IN` only), arrays (`@>` and `&&` only) or `jsonb` (`@>` only). With tenants of Zipf sizes and Zipf tags, calipers was the fastest of the four engines at every filter we ran (see "Skewed tenants and tags"). |
| "It does not work with row-level security." | A role that does not own the table, under a tenant policy in four forms (a session setting, and a membership table read through `IN`, `= ANY (ARRAY(...))` or `EXISTS`), on Cohere 1M with tenants of Zipf sizes (pg_calipers ea1f302): no row of another tenant from any engine; calipers answers exactly in 0.38 to 2.26 ms and finds 0.948 to 1.0 at target 0.9 in 0.38 to 1.13 ms, the same recall in every form. HNSW at ef_search 200 (20,000 tuples) found 0.962, 0.725 and 0.157 for tenants of 13,387, 1,071 and 86 rows, in 22 to 90 ms; VectorChord at 80 probes 0.853, 0.617 and 0.206, in 8 to 109 ms. pg_calipers rewrites `IN (SELECT ...)` and `EXISTS` policies as `= ANY (ARRAY(SELECT ...))`, which give the same result for every row, so the index takes the policy as a condition; Postgres alone keeps them as filters above the scan (before the rewrite, c1a53de: 156 to 225 ms exact, and 0.571 at 0.9 under `EXISTS`). `check.sql` compares exact search with the owner's sequential scan under each form, with the rewrite on and off, and after updates, inserts and a fold: no difference (see "Row-level security"). | For the session-setting and `= ANY` forms, a b-tree on the tenant column, then a sort, answers the 86-row tenant exactly in 0.44 ms, against calipers's 0.38: for small tenants the competition is a b-tree, not a vector index. Other policy forms (a join through a view, a function that checks each row), an `EXISTS` whose conditions apply a function that is not leakproof to a column, and policies on columns the index does not hold stay filters, and the scan relies on the planner's estimate of their share. Without `shared_preload_libraries`, the first query of each backend is not rewritten: right, but as slow as before the rewrite. |
| "It does not scale past 1M rows." | In Postgres on Cohere 10M (halfvec), calipers returns the exact answer in 175 to 241 ms, against 6.1 s for a sequential scan with 3 parallel workers (pg10m.py's check; 9.0 to 12.4 s in the later runs of "Storing the index once"). Of the other Postgres indexes tested, only PRISM came close: reading all its lists, it found recall 1.0000 on OpenAI 500k in 22.2 to 26.0 ms, against calipers's exact 24.6 ms (we did not check whether that is exact by design). Dedicated databases have exact modes (Qdrant's `exact`, Milvus's FLAT, Elasticsearch's exact kNN, Weaviate's flat index); with no filter, each reads every vector. Under a filter, Qdrant's reads only the kept points through its payload index: under 1 in 100 it took 1.63 ms with 4 segments, against calipers's 1.66 (3.5 to 3.7 ms with one segment; see "Against a dedicated vector database"). calipers's exact search uses the index: 13.0 to 15.8 ms at 1M on the builds of P86, and 20.9 to 30.0 ms in medians on the builds of 2026-12-13 (not yet explained), against 3.2 s for a sequential scan. Measured side by side with PRISM, calipers is 1.4 to 1.7 times faster near 0.985 recall, about 2 times near 0.993 and about 3 times at 0.997 and 0.999, and with 4 clients it serves up to 3.2 times PRISM's queries per second there. It is 2.7 to 17 times faster than VectorChord at every recall (VectorChord was measured earlier the same day, with 10,000 lists, and not rebuilt). VectorChord ran with `rerank_in_table`, so its rerank read full vectors from the 15 GB table, larger than the machine's memory; its default keeps them in the index, which we did not build at 10M, and an index with them would also exceed the memory. pgvector's HNSW on the `halfvec` column, not quantized further, took about 11 hours to build here with `ef_construction` 64 (a higher value would have taken longer still; 19.5 GB, more than the machine's memory, so its searches read from disk) and reaches 0.963 recall in 35 ms and 0.972 at best (131 ms), where calipers gives 0.966 in 2.3 to 2.7 ms and 0.991 in 4.1 to 4.4; its binary-quantized form builds in 32 minutes but stops at 0.95 recall (73 ms), where calipers takes 3 ms. The build takes 1,060 s with 4.6 GB peak memory, with `lists = 12649` set by hand: the default (156,254 lists at 10M) built in 2,353 s and was slower at every recall above 0.9 in a first run (0.9690 in 10.2 ms against 0.9773 in 8.65), and was not rerun on the final build. With both in memory, from 125,000 to 1M rows of Cohere 1M (`halfvec`, JOURNAL P103), calipers's time at a fixed recall did not grow (1.09 to 1.39 ms at 0.95 to 0.99 at every size), while HNSW's (m 16, ef_construction 200) grew by up to 1.36 times at 0.99 (6.5 to 8.9 ms): calipers was 2.1 to 2.8 times faster at 0.95, with no trend across the sizes, and 5.2 to 7.0 times at 0.99 (5.2 at 125k and 7.0 at 1M, but 6.2 at 250k and 5.3 at 500k). calipers's time there is mostly a fixed cost of about 1 ms a query, so shards smaller than 1M rows save no time a shard, and each shard pays that cost. On partial indexes of the first 1M, 2M and 4M rows of Cohere 10M, on one build (JOURNAL P104), calipers's time near 0.99 grew from 3.54 to 5.45 ms (1.5 times for 4 times the rows); on these queries HNSW at 1M took 22.0 ms for 0.990 (its 2M index did not fit shared_buffers, its 4M index not the disk). At 10M (lists set by hand, on builds up to 2026-12-07; not run again on the current build) calipers takes 4.1 to 4.4 ms at 0.991, 3.3 times its time at 1M: its time does grow past 1M rows. We sharded at most 1M rows in all. | `calipers.recall` undershoots more as the rows grow without calibration (P104): target 0.99 found 0.987, 0.977 and 0.9885 at 1M, 2M and 4M rows, and 0.85 found 0.844, 0.802 and 0.793. With `calipers_calibrate` on 500 other queries (P110), every target from 0.85 to 0.995 held at 4M (0.863 to 0.999), and at 2M every target but 0.9 and 0.95 (0.884 and 0.9405; the timed queries were harder than the calibration sample, P112). A held target costs the next doubling of lists: 0.99 took 5.49 ms at 2M (0.994 found) and 7.26 ms at 4M (0.996), against HNSW's 22.0 ms for 0.990 at 1M. With the default share (0.5), PRISM's p95 is lower near 0.91 and 0.96 recall. With `calipers.tail = 0.35`, set by hand, calipers's p95 equals PRISM's there and its median is 20% to 30% lower (see "The memory gap and the low-recall tail, again"). From 0.98 up, with 256-bit sketches (`sketch_dims = 256`, a build option), calipers's p95 is lower. On the earlier build with the default 192 bits (the first table in "Cohere 10M"), PRISM's p95 was lower near 0.985 (8.7 to 9.7 ms against 14.9 to 17.9) and near 0.993 (15.8 to 16.2 against 20.4 to 22.2), and calipers's from 0.997. HNSW was built on the same `halfvec` column as calipers (this line said "full vectors" until 2026-12-24; float4 vectors alone would take 30.7 GB, and its index is 19.5 GB). It was one graph, built with `ef_construction` 64, larger than the machine's memory, so the 13 to 15 times gap is partly its reads from disk: a graph in memory at 10M was not measured; the in-memory curve stops at 1M rows. calipers stored 14.4 GB at 0.2.0; stored once (pg_calipers c2d7438), it is 7.3 GB (6.5 GB with `four_bit_levels`, 5% to 12% slower) against PRISM's 2.4 GB, and 14.4 GB for an hour after each fold (see the next row). |
| "Its index is too big." | Stored once (pg_calipers c2d7438), calipers's index at Cohere 10M is 7.3 GB at rest (under steady writes 14.4 GB, and 21.6 GB at the peak, below): 158 MB of pages and a 7.1 GB cache, against 14.4 GB before, 19.5 GB for pgvector HNSW on the same `halfvec` column and 15.6 GB for the table itself. After each fold, the disk holds the cache twice for `calipers.replaced_cache_keep` (an hour by default), and three times while the next fold writes within that hour: with steady writes at 10M, about 14.4 GB, and about 21.6 GB at the peak (from the code; not measured). Setting it to 0 removes the old file at once; a node restored from a base backup taken during a fold then makes its cache again from the table. Format 4 holds 14.4 GB at all times. A node that loses its cache makes it again from the table, byte for byte, in about 3 minutes with the CPU otherwise idle (measured once, on an early build, P35; the 1M rebuild has since dropped from 13.6-15.6 s to 11.2-12.5 s, P73, and 10M was not run again), while queries take the exact sequential scan. Under query load it takes longer: on a standby of 300,000 rows, 30 s against 3.5 s idle (JOURNAL P74); not measured under load at 10M. | PRISM's index is 2.4 GB. `four_bit_levels` makes calipers's 6.5 GB, at a cost of 5% to 12% of the median with all memory; with less memory it is as fast as the int8 index, not faster (see "The memory gap and the low-recall tail, again"). |
| "It needs its whole index in memory." | Under a memory limit its median slows down less than PRISM's, and its p95 more (see the limits); against Qdrant with its vectors on disk (below) it is faster near 0.97 at 1,024 MiB and up and at 256 MiB, and even at 384 and 512 MiB. With 256-bit sketches (a build option), at 4 GiB for a 7.2 GB cache, its median is 2.5 to 3.7 times its median with all memory (512 lists at `calipers.tail = 0.35`, 0.982: 8.03 ms against 3.13 to 3.20; 1,024 lists, 0.997: 16.7 ms against 4.36 to 4.57 at 0.996; the all-memory runs used 4 clients, the 4 GiB runs one), and its p95 6 to 7 times (32.6 against 4.7 to 5.6 ms; 96.3 against 13.9 to 14.1). Its p95 needs 384-bit sketches (another build option) to stay near PRISM's. At Cohere 10M (a 7.2 GB cache, a 15.6 GB table), with 4 GiB or 3 GiB for Postgres, its shared buffers and the page cache together, and with queries that the warm-up did not run, calipers's median is 1.4 to 3.0 times lower than PRISM's at every recall with 256-bit sketches (`sketch_dims = 256`; the default on Cohere is 192 bits) (two of those settings with `calipers.tail = 0.35` set by hand), and 1.3 to 2.3 times with `sketch_dims = 384`. With `sketch_dims = 384`, at 4 GiB: 0.986 in 8.3 ms (p95 18.9) against PRISM's 0.984 in 13.0 (p95 22.1); 0.998 in 17.4 ms (p95 45.3) against 31.0 (p95 43.6); 0.9993 in 26.3 ms against 54.4. calipers then reads 1.1 to 4.5 MiB a query from disk, PRISM 2.3 to 16.6 (see "Fresh queries at true memory budgets"). Against Qdrant 1.20.3 with its vectors and graph on disk, each server in a memory cgroup of the same size, all on one host in turn (Cohere 1M; JOURNAL P131, whose numbers replace P123's from a slower host; Qdrant in its development mode, not run again: P158): near 0.97 recall, calipers (0.9690) took 1.9 ms at 2,048 and 1,024 MiB, against 2.2 to 2.3 ms for Qdrant with int8 codes in memory (0.9730) and 3.9 to 4.0 ms with 1-bit codes (0.9753); at 512 and 384 MiB the medians are even with 1-bit codes (3.5 and 4.0 ms against 3.4 and 4.2); at 256 MiB (about 268 bytes a vector) calipers is 1.8 times faster (4.5 ms against 8.1). Qdrant with int8 codes in memory did not start at 512 MiB or less (the OOM killer stopped it: the codes alone are 732 MiB); with the codes on disk it took 86 to 161 ms there. No Qdrant setting found more than 0.984 (int8, from 1,024 MiB) or 0.981 (1-bit); calipers found 0.9943 at every budget, in 2.0 to 5.8 ms. With 4 and 8 clients at once (P133, pg_calipers `2b821a03`), at 1,024 and 512 MiB calipers served 2.7 to 3.8 times Qdrant's queries a second at the same recall or more (1,024 MiB, 4 clients: 4,954 a second at 0.969, p95 1.16 ms, against int8's 1,494 at 0.968, p95 4.43, and 1-bit's 1,292 at 0.973), and 3,123 to 3,760 a second at 0.994, where Qdrant's best, 0.980, served 946 to 1,198. | Against Qdrant (P131): at 512 and 384 MiB the 1-bit collection has the lower p95 near 0.97 (6.2 and 6.4 ms against 7.4 and 8.3), and at those two budgets it gives 0.961 in 2.9 and 3.3 ms, where calipers gives 0.935 in 2.6 and 3.4 (calipers's grid has nothing between 0.935 and 0.969); at 2,048 and 1,024 MiB int8 in memory is within 12% to 20% of calipers near 0.97. calipers's first setting at 2,048 MiB was slow in two runs (136.6 and 272 ms) with other disk work beside it; alone it took 1.98 ms (P131). Under memory pressure, calipers's p95 is up to 18% higher than PRISM's at equal recall (at 0.9993: 80.5 ms against 72.0 at 4 GiB). With the default 192 or 256-bit sketches it is 1.5 to 2.4 times PRISM's: use `sketch_dims = 384` when the cache does not stay in memory. `sketch_dims` is a build option, not the default, and `calipers.recall` chooses lists for the default `calipers.tail`, so a user who sets only `calipers.recall` gets the default sketches' p95. Each setting was timed with one client, on 300 queries. The earlier memory tables in this report give budgets about 1.65 GiB too high and time repeated queries (see the correction in "When the cache is not all in memory"). Budgets of 3 and 4 GiB only, at 10M, and against PRISM only: a graph built for disk (DiskANN, pgvectorscale) was not run at 10M. Qdrant's grid stopped at oversampling 16, and its `inline_storage` was not run (its optimizer needed 7.6 GiB of free disk); calipers's exact search (the default) needs its cache in memory (2.2 to 5.4 s at 512 MiB and below; 0.8 to 2.7 queries a second with 4 and 8 clients); at 384 MiB with 4 and 8 clients calipers still served 1.3 to 1.9 times the queries near 0.97, but its p95 and p99 were up to twice Qdrant 1-bit's (8 clients: 17.7 and 36.7 ms against 14.7 and 18.1), and Qdrant's setting at 0.959 served more than calipers's lowest point (0.969) (P133); one data set. |
| "It slows down when the index is created before the data, or the table outgrows its build." | Created on an empty table and loaded to 800k Cohere rows, calipers's index is rebuilt by a background worker with `REINDEX CONCURRENTLY` as it grows (pg_calipers 8db0c8b). It ends at 0.979 in 0.79 ms and 0.9993 in 1.02, against 0.972 in 0.68 and 0.997 in 0.89 for a build after the load. Without the rebuild it was 1.75 to 2.3 times as slow. Indexes built on 200k or 400k rows and loaded to 800k were as fast at equal recall as a fresh build. HNSW's load took 3,030 s against calipers's 108; VectorChord created empty is 63 to 170 times slower than after a REINDEX. During a rebuild, inserts and queries go on, and exact answers stay exact on the primary and a standby (once.py A1; see "Created empty, then loaded"). That run committed every 50,000 rows. A load in the transaction that created or truncated the index, as migration tools run it, kept every row as a vector until the commit; the fold worker then made the segment from all of them in memory (about 15.5 GB at 5M rows of 768 dimensions), and each backend that searched the index read them too. Since pg_calipers 31a2782 such an index is rebuilt by the rebuild worker at the commit, and searches read the table meanwhile (once.py X51: 60,000 rows of 384 dimensions, rebuilt in 2.2 s, the index file from 89 MB to 1 MB, a searching backend's memory up 0.6 MB against 89.9 MB before; round 24, A2). One rebuild runs at a time on a server, and up to that build a request that found the worker busy was dropped: a partitioned table loaded in one statement had one partition's index rebuilt, and the rest read their tables at every search. Since pg_calipers d4912f2 (round 25) such a request waits in a queue and starts as the running one ends (once.py X54: 4 partitions of 45,000 rows, all rebuilt one after another within 12 s); since 6214385 the queue holds 63, a worker that ends abnormally hands on to it, and one that cannot be started stays queued (X60: 20 partitions, the first worker terminated, the other 19 rebuilt in 10 s); `calipers_reindexes` shows the queue, and `calipers_table_reads` each index that reads its table meanwhile. | The rebuilds made the load take 108 s rather than 51, since they share the CPU, and no cost limit slows them down. During a rebuild the disk holds two caches and, until the build has read the table, a temporary file of every row (2 bytes a dimension for `halfvec`: 15.4 GB at 10M rows). Up to pg_calipers 5b2f6e7 the worker checked for room for the caches only; since 1ca1f71 it counts the temporary file too, on its own file system or the cache's, and `temp_file_limit` (JOURNAL P117: in three cases short of room, the old library started the REINDEX and it failed: in two with the disk down to 16 and 6 MB free, in the third at `temp_file_limit`; the new one waited, then rebuilt once room came back, though free space on the shared disk still fell to 38 MB of 90, for a reason the test did not log). A standby that serves queries has no cache of the rebuilt index until it makes one. Since pg_calipers c39e4ef its queries wait for that cache (`calipers.rebuild_wait` -1): at 500,000 rows and 100 queries a second with a 500 ms timeout, the cache took 8.3 s, and 10 seconds had a timeout or a p99 over 50 ms (JOURNAL P119); `codes_in_pages` gave 2 such seconds (92 of 6,128 queries timed out), at twice the disk. At 10M the wait would be about 3 minutes (not measured). A DDL statement, or a manual `VACUUM` or `ANALYZE`, that waits for the rebuild's lock cancels it; the worker tries again 1, 2 and 4 minutes later. Rows added after a build take about 630 bytes a row of index pages (768 d) until the next build. |
| "Nothing we can alert on says the index is not answering from itself." | Since pg_calipers d4912f2 (round 25), `calipers_table_reads` lists the current database's calipers indexes that do not answer from themselves on this node, the reason, since when, when last and how often: with no cache yet the planner prices the index out and queries take other plans, and with too many rows kept as vectors its scans read the table while EXPLAIN still shows an Index Scan. A scan that answers from the index takes it off (once.py X57: listed while the cache's rebuild was held, off once it was made; X51: listed with 15 scans after a one-transaction load, off after the rebuild). `calipers_reindexes` shows the automatic REINDEXes queued, running or failed, with the time of the next try (X54 saw `queued` and `running`). Before, these states were noted at DEBUG1 only (round 25, A8). | The list is per node and in shared memory: empty after a restart, best effort (1,024 indexes; two backends may count apart). The pass that ends a selective filter is a plan choice, not listed. A monitoring query over every calipers index met an error while a `REINDEX CONCURRENTLY` ran (its new index has no pages yet, and its old one is dropped mid-query); d4912f2 fixed both (X54). |
| "Its rebuilds slow the system of record on the same server." | pgbench's TPC-B load (scale 20, 4 clients on the 4 cores) on the server that holds Cohere 1M, with a REINDEX INDEX CONCURRENTLY started 60 s into the load, as pg_calipers's automatic rebuild runs one. Three rounds in turn on pg_calipers bdf461ec, max_wal_size 1 GB (JOURNAL P108): calipers's index rebuilt in 133 to 143 s, and the load kept 89% to 95% of its rate during the rebuild (latency 0.68 to 0.70 ms against 0.59 to 0.62). HNSW's (`halfvec`, m 16, ef_construction 200) rebuilt in 952 to 992 s, and the load kept 34% to 36% (latency 1.86 to 1.90 ms against 0.58 to 0.60). Counted as transactions not done while the rebuild ran, against the rate before it: HNSW 4.19 to 4.22 million, calipers 42,000 to 102,000, 41 to 99 times fewer. With no rebuild, the rate varied by at most 3.2%. Round 14 (pg_calipers 8e9affdf, one run; P103): calipers 179 s and 0.81 of the rate, HNSW 0.35. | One machine with 4 cores, which the load and the build share. Both builds used the server's max_parallel_maintenance_workers (6; pg_calipers sizes its threads from it, at most the 4 cores). A build held to fewer workers would slow the load less and take longer: not measured. Round 14's 16% drop after calipers's rebuild did not occur again (0.999, 1.015 and 1.060 of the rate before). We did not find why calipers's rebuild is 20% to 26% shorter on bdf461ec than on 8e9affdf. At max_wal_size 16 GB (pg-fold's setting, 30 min between checkpoints) pg_wal grew to 5.5 GB during an HNSW rebuild and filled this machine's disk: the REINDEX failed and left an invalid 787 MB copy of the index, and the server stopped with a PANIC; it recovered, and every index was valid after (P108). pg_calipers's automatic rebuild drops such a copy and checks for room first; for HNSW, the operator drops it. HNSW's rebuild writes its 1.95 GB index through WAL; calipers's writes its 51 MB of pages there, and its cache file is not in WAL. The counts are per rebuild: calipers rebuilds an index each time it grows fourfold past its build (twice in P111's four hours), and HNSW is not rebuilt as it grows; the cost per day was not measured. |
| "It breaks when the data drifts." | Cohere 800k split in two along its main direction, the index built on one half (see "Drift"). Queries from the other half cost every engine recall, HNSW's graph too (ef_search 40: 0.920 on the built half, 0.7825 on the other); there calipers's 0.983 in 1.03 ms was 7 times faster than HNSW's 0.969 at ef_search 320, and above the highest VectorChord setting we ran (0.935 in 3.75 ms). Loading the other half into the index cost calipers no recall; it took 23.5 s (38 CPU seconds, folds included), against 25.7 s for VectorChord, whose searches for the other half's queries were then 1.5 to 1.8 times slower until rebuilt, and 2,853 s for HNSW (timed while other work used one of the 4 cores, so not a like-for-like time). `calipers_calibrate` on 500 real queries made every `calipers.recall` target hold on a held-out set of 500, in 12.5 to 21 s; on 1,000 random splits of 1,000 queries, samples of 100 to 500 missed in at most 2.1% of splits (pg_calipers 71b3ea6). Since pg_calipers 347dfe5 the load sets off two rebuilds in the background, and an index whose `calibrate_with` option names a sample query has each rebuild measure the table again (1dc1296): after the load, with no step by hand, 0.9, 0.95 and 0.99 found 0.9388, 0.9652 and 0.9946 (0.9696, 0.9838 and 0.9975 on the other half). | Without calibration, `calipers.recall` missed its targets for queries from the other half (0.903 at 0.95). Calibration holds the target for the mix of queries it was given, not for each part: after a rebuild, the built half's queries found 0.948 at 0.95. Its margin searches up to twice the lists. A rebuild clears it: the automatic one measures it again only with `calibrate_with` (until then, about 17 s here, the build's table, which after this load found 0.8952 at 0.9 and 0.9846 at 0.99); after a REINDEX by hand or a restore, call `calipers_recalibrate`. Samples under 100 queries missed more often (up to 3.7% of splits at 50). One split along the main direction; drift that rotates the space (a new embedding model) is not tested. VectorChord here is writes.py's, not the scorecard's. |
| "It works only on data that never changes: updates and deletes break it." | Cohere 800k, 80,000 rows deleted and 80,000 inserted a round with a vacuum after each, at random or as a hole around one row (see "Churn"). After each vacuum every engine kept its recall. Before it, with the dead rows still in the index, `calipers.recall = 0.99` found 0.991 to 0.996 (random) and 0.985 to 0.988 (hole), where VectorChord found 0.981 to 0.984 and 0.979 to 0.985 at probes 160 (pg_calipers f418b6c; the build before it found 0.868 at worst). A round cost calipers 6.7 to 8.4 s of deletes and inserts and 1.6 to 3.1 s of vacuum, VectorChord 6.8 to 10.0 and 1.4 to 3.6, HNSW 626 s and 3,352 s (34.8 GB written). The automatic rebuild frees the dead records the index pages keep: after 10 rounds it took 60.6 s, while queries found 0.9957 at 0.99. When VACUUM skips the indexes (dead rows on under 2% of the pages), pg_calipers 2512a00 still leaves those rows out of the fold it makes (JOURNAL P91): before, 5,000 rolled-back updates in a tenant of 1,000 rows cost that tenant's searches 2 to 7 times the server CPU, and one setting fell from exact search to recall 0.83; after, 0.37 to 0.38 ms under 1 in 10,000 at 1.0, against 0.82 (0.33 to 0.34 on clean data, in another run). | Near a hole of deleted rows, before vacuum, the p95 is 29 to 77 ms at 0.99 against VectorChord's 8.5 to 9.4 (medians 1.1 to 2.8 ms against 5.5 to 6.5). In this test each vacuum that removed rows wrote a whole cache (464 MB here, 7.1 GB at 10M): calipers wrote 1.2 to 1.4 GB a round more than the table alone, VectorChord 0.35 to 0.4. Since pg_calipers 169348f a vacuum writes a mask of the removed rows in place of a whole cache while they are under a quarter of the cache file's rows (JOURNAL P105); the churn test was not run again on it. Under steady writes (JOURNAL P92, P103 and P105: 800,000 rows, 100 inserts and 100 deletes a second for 30 minutes, a VACUUM every 10 minutes), the cluster with pg_calipers 83ba0cd wrote 8.6 GB, 1.39 times the 6.2 GB of the table alone; 1.9 GB of it was 3 whole caches (about 620 MB each), written for inserts, and 3 masks, one for each VACUUM. Before the masks it wrote 11.6 GB, with 8 whole caches. Inserts cost about 10 to 12 kB of cache writes a row at any table size. Under the same load, VectorChord's cluster wrote 7.9 GB (1.7 GB above the table alone) and HNSW's 129.6 GB (123 GB above), with VACUUMs of 33 and 58 minutes against calipers's 1.4 to 1.9 s: calipers writes 1.09 times VectorChord's bytes and a fifteenth of HNSW's. calipers's WAL and page writes alone are less than VectorChord's; the difference is the folds for inserts. The pages grow 632 bytes for each row inserted until a rebuild (at most about one build's worth of dead records), and the vacuum's WAL grows with them. A standby searches as before the fixes until the primary's vacuum reaches it. A VACUUM that finds dead rows on under 2% of the table's pages skips every index, and other indexes keep those rows until a vacuum of the indexes; since pg_calipers `315b363`, calipers drops them at that VACUUM also when it has no new rows to fold (JOURNAL P92), at the cost of a read of the table's pages that are not all-visible, once a vacuum. |
| "It was tested only in short runs. After hours of writes the cache drifts from the table, the standby falls behind, or memory grows." | Four hours on the mask build (pg_calipers bdf461ec, `lab/vec/soak.py`, JOURNAL P111): a primary and a hot standby; 200,000 rows of Cohere 1M that grew to 631,798; two writers that inserted, deleted and re-embedded about 154 rows a second (2.17 million rows changed); autovacuum on; one reader a node with no pause (10.1 and 8.6 million queries). Every 2 minutes, 10 exact queries on each node matched a sequential scan in the same snapshot: 116 checks with 0 differences, and at the end 0 of 100 on each node. No server error, panic or client error, no replay lag, one cache file on each node throughout. The worker rebuilt the index twice with no step by hand (26.0 s and 72.5 s), autovacuum ran 12 times and wrote masks, and none of the 1,260 exact comparisons on each node differed (the 18.7 million timed queries were not compared). At `calipers.recall` 0.95 the final 100 queries found 0.966 on both nodes; the 10-query checks averaged 0.954. An earlier one-hour soak (pg_calipers 56e6926, 310 rows a second) gave the same result for correctness. Four hours again on pg_calipers fa58dd7 (library c8d9b50e: the scorecard's build with the planner's prior and `calipers_files()`; JOURNAL P134): 150,000 rows grown to 498,351, 120 rows changed a second (1.73 million), 117 checks on each node with 0 differences, and 0 of 100 at the end (recall 0.966 on both); 12.0 and 10.1 million queries; two automatic rebuilds; no panic, no replay lag. The one server error was a deadlock between the soak's own two writers, which pick rows at random. The first try, on the scorecard's build 11c76bd0, kept 2 GB of WAL on each node and filled the disk at 1.6 hours: both nodes were exact until then, the standby kept answering from its cache when its fold-forward found no room, and Postgres stopped the primary with a PANIC on a full `pg_wal`. soak.py now stops early below a free-disk floor. Four hours again on the published 0.5.0 (JOURNAL P164): 200,000 rows grown to 632,373, 2.17 million rows changed, 117 checks on each node with 0 differences, and 0 of 100 at the end (recall 0.970 on both); 13.8 and 11.4 million queries; two automatic rebuilds (20.9 s and 49.4 s); no error, no panic, no replay lag. A first try stopped at 47 minutes at the free-disk floor, with no fault until then. | The median query time rose from about 1.1 to 1.5 ms on the primary as the live rows grew 3.2 times; the highest p99 was 7.89 ms on the primary and 8.87 ms on the standby, near the end of hour 3. One reader did 31% fewer queries a check at the end than at the start (32% on the standby). The time fell after most autovacuums, most on the standby; one explanation is dead rows that searches pass over until a vacuum, not tested. 37 and 38 of the 116 checks at 0.95 were below 0.95 (lowest 0.84; 10 queries a check). The largest backend's memory peaked at 144 MB on the primary during the second rebuild and ended at 66 MB. On fa58dd7: medians 1.03 and 1.21 ms, worst p99 5.3 and 6.7 ms, 27 and 28 of the 117 checks below 0.95 (lowest 0.87), the largest backend 14 and 19 MB. On 0.5.0: median 0.86 ms at the start and 0.89 ms at the end on the primary, worst p99 4.8 and 5.4 ms, 13 and 12 of the 117 checks below 0.95 (lowest 0.88), the largest backend 155 MB during a rebuild; the standby's files were in memory. One machine with 4 cores, four hours, not days; no HNSW or VectorChord soak to compare. |
| "When we change embedding models, the index goes stale." | Cohere 200k, every row's vector replaced in place by a new model's (a random rotation, which keeps every distance), 10,000 rows a transaction (see "Re-embedding in place"). pg_calipers 347dfe5 rebuilds the index in the background when the rows a fold adds went to lists 4 times as long as the build's: it rebuilt twice during the migration, and queries took 2.11 ms at `calipers.recall = 0.9` (0.945) and 3.42 ms at 0.99 (0.9998) half-way, against 0.59 and 1.03 ms before and 356 and 393 ms on e86b671. At the end it matched a hand rebuild at equal lists. VectorChord took 63 to 116 ms half-way and 106 to 205 ms after, until rebuilt by hand; HNSW did not slow, but writing the vectors took it 583 and 744 s for each half against calipers's 6.3 and 6.2 s. | The rule waits until the rows added since the build are an eighth of the build's (25,000 here): until then, queries like the new rows read long lists, as on e86b671. After a rebuild, rows re-embedded later can make its new lists up to 4 times as long before the next, so queries can take up to about 4 times as long (3 to 4 here); `calipers.reindex_growth = 2` halves that, for more rebuilds. A real model change is not a rotation; this measures an index trained on vectors unlike the rows. |
| "It needs room for two caches, and fails when the disk fills." | A cluster on a 1,100 MB volume, kept at 60 MB free while 100,000 rows were inserted in 100 batches (see "A full disk and a memory limit"): with pg_calipers b3a0f16 no insert failed (75 of 100 batches failed on 47583a6), and at each step every exact query matched a sequential scan. A fold without room does not start: an insert goes on unfolded. Since pg_calipers 169348f, a vacuum that removed rows writes a mask of them (25 KB at 200,000 rows) in place of a whole cache, so `VACUUM` and autovacuum succeed with 60 MB free: in three rounds of 5,000 deletes, autovacuum ran once a round and left no dead rows, where the build before failed 24 times a round with SQLSTATE 53100 and the dead rows grew to 20,000 (JOURNAL P105). VectorChord at `probes` of every list and `epsilon` 4 differed from the scan in 5 or 6 of 20 queries; it differed in 5 of 20 right after its build, before the disk filled, so its search is not exact at those settings, and the full disk did not cause it. | With no room, a vacuum writes masks over the same cache file up to 126 in a row; the vacuum after that needs room for a whole new cache (238 MB here, about 7.1 GB at Cohere 10M), where VectorChord's and HNSW's need none. The cache file keeps the rows the masks clear until a whole fold, and searches pass over them: with 10% and 25% of 300,000 rows cleared, exact searches took 16% and 29% longer than after a whole fold, and approximate searches 1% to 11% longer at the same recall (JOURNAL P109). A build needs room for its spool and its cache (410 MB at its peak here, against VectorChord's 86 MB). Searches slow down while rows stay unfolded. |
| "Its build needs a big machine." | Cohere 1M built with Postgres, its page cache included, in a memory cgroup (pg_calipers e273ed7; see "A full disk and a memory limit"): 62.2 s with no limit, 73.2 s in 1,024 MiB, 90.1 s in 512 and 105.7 s in 384, recall 0.969 each time (b3a0f16: 76.0 s to 645 s). VectorChord with its defaults was killed by the OOM killer under 1 GiB, which restarts the server. | VectorChord with a sample of 32 rows a list builds in about 25 s at every limit, 2.4 to 4 times faster, at the same recall. calipers's build needs about 290 MB of anonymous memory at 1M rows whatever `maintenance_work_mem` says, and under a limit it writes its cache several times over. At 10M the build peaked at 4.6 GB of memory and wrote a 15.4 GB temporary file of the rows (see "Cohere 10M in Postgres"); it was not run under a memory limit there. |
| "Its recall target is a guess." | On 2M rows of Cohere 10M (library f552b506, for 0.3.2; JOURNAL P154), every target from 0.8 to 0.995 held on 1,000 real queries without calibration: 0.9, 0.95, 0.99 and 0.995 found 0.908, 0.981, 0.994 and 0.999. Through 0.3.1 the build took the mean of 200 rows as it was, and 0.99 found 0.977 there; it now asks 500 rows and keeps a margin. `calipers.recall` searches the first of 1, 2, 4, ... lists that reached the target in a table the build measured with its own rows as queries, or in one `calipers_calibrate` measured on a sample of the user's queries (pg_calipers bf143b4), stored with a margin that grows with the sample's skew (71b3ea6): on 1,000 random splits of 1,000 queries, samples of 100 to 500 missed their target in at most 2.1% of splits (a margin, not a guarantee: a sample cannot show a kind of query it does not hold). An index can name its sample (`calibrate_with`), and the automatic rebuild then measures the table again (1dc1296). On Cohere 800k with queries from outside the rows, calibrated targets 0.9, 0.95 and 0.99 found 0.927, 0.968 and 0.9986, where the build's table gave 0.870, 0.927 and 0.988; after a rebuild, 0.939, 0.965 and 0.995 against 0.895, 0.965 and 0.985 (see "Drift"). On Cohere's own query set, targets 0.95, 0.97 and 0.99 found 0.955, 0.982 and 0.997 at 10M, and 0.972, 0.985 and 0.997 at 800k. Under filters from 1 row in 10 to 1 in 10,000, every target from 0.8 to 0.99 held (Cohere 1M). The exact answer to check a target against is the default, `calipers.recall = 1`. HNSW, VectorChord, PRISM and DiskANN have no recall setting: each is tuned by hand (see "What `calipers.recall` finds"). calipers's own results at 10M and under memory limits were tuned by hand too (lists, probes, `calipers.tail`, `sketch_dims`): `calipers.recall` saves the tuning only where its table holds, at its defaults. | **A fault in 0.3.0 and 0.3.1:** under inner product, on rows whose lengths differ, the table was wrong. With lengths spread by 30%, a target of 0.99 found 0.37 (P154). Cosine, L2, rows of one length and exact searches were right. 0.3.2 repairs it, and shows that this case is hard for the index: a target there reads most lists. The other figures in this cell are from 0.3.1 or older. Without `calipers_calibrate`, targets missed more as the rows grew: on partial indexes of Cohere 10M (P104), 0.99 found 0.987, 0.977 and 0.9885 at 1M, 2M and 4M rows, and 0.85 found 0.844, 0.802 and 0.793 (the 10M figures in the other column are from an earlier build with lists set by hand). Calibrated on 500 queries other than the 200 timed (P110), every target from 0.85 to 0.995 held at 4M (0.863 to 0.999); at 2M, 0.85 and 0.97 to 0.995 held, and 0.9 and 0.95 found 0.884 and 0.9405. At 256 and 512 lists the timed queries found 0.012 to 0.026 less than the stored lower bound at both sizes; from 1,024 lists the two agreed within 0.003. The samples differ, not the measure (P112): on one 2M build, `calipers_calibrate` on the 200 timed queries gave their found recall at every list count to four decimals, and those 200 found 0.021 to 0.036 less than queries 200 to 699 at 256 and 512 lists (2.3 to 2.7 standard errors). A stored bound holds for the mean over queries like its sample; a set of 200 queries varies by about 0.02 around that mean at few lists. The build's table is also optimistic for queries unlike the rows (at 10M, 128 lists found 0.900 where it says 0.9405, so 0.93 found 0.900; at 800k, 0.8 and 0.85 found 0.773 and 0.844). From 0.95 up the misses on the datasets' own queries were small: on SIFT 500k 0.995 found 0.9930, on GloVe 1M 0.99 found 0.9886 (see "Few dimensions"). Under query drift they were larger (0.95 found 0.927, and 0.903 for the queries from outside the rows) until calibrated. A calibrated table holds for the mix of queries in the sample, and searches more lists where the build's was optimistic. The margin costs time: at 10M, 0.95 searched 256 lists in 2.98 ms, where 162 reach 0.95 in the table; but those 162 found 0.911. |
| "Recall is a mean. It hides queries that find almost none of their neighbours." | Per-query recall@10 over Cohere 1M's first 1,000 queries (JOURNAL P120; see "Per-query recall"), against HNSW built by Faiss (M 16 and M 32) and plain IVF at the same mean. At each mean up to 0.986, calipers had fewer queries that found 5 of 10 or fewer than each HNSW graph run at that mean (M 16 at 0.90, both at 0.94 and 0.97, M 32 at 0.986): 49 in 1,000 against 79 at mean 0.90, 15 against 39 and 40 at 0.94, 1 against 11 and 18 at 0.97, 1 against 7 at 0.986. calipers's worst query never found 0 of 10; HNSW's did at every setting with a mean up to 0.961. calipers's worst query beat HNSW's at every matched mean, by 0.1 to 0.2. | calipers has more queries that miss one or two rows: 41.8% of queries below 10 of 10 against 31.8% for HNSW at mean 0.90, 10.5% against 6.3% at 0.986. Its misses have the shape of plain IVF's. No setting bounds a single query: `calipers.recall` is for the mean, and only exact search (the default) is right for every query. HNSW here is Faiss's in memory, not pgvector's or Qdrant's build; one dataset, LIMIT 10. Counts of 1 to 18 queries are small, and the ratios at 0.97 and 0.986 are rough (P120). |
| "Moving to it is a project, and there is no way back." | `tools/calipers_migrate.py` and `docs/switch.md` in pg_calipers (JOURNAL P152). From pgvector the table and the queries stay: the new index is built hidden beside HNSW, compared on the team's own queries, and switched to with one setting; `back` returns to HNSW until the old index is dropped. Under an application of two readers and a writer, none of about 11,000 searches failed (once.py X86). From Qdrant, Weaviate, Chroma, Milvus, OpenSearch and Elasticsearch, each a real server: a copy that can be stopped and resumed while the application writes to both stores, then every record compared (tests/migrate.py). Packages for Debian, Ubuntu and other Linux systems, on x86-64 and ARM, are attached to each release after 0.3.0. | Pinecone ran against a stand-in only. turbopuffer is not read. Nobody outside this project has moved with the tool. Queries must be written as SQL (the guide has each kind). |
| "It runs only on the newest Postgres." | Postgres 17.12 and 18.7. At pg_calipers ffeab06 (2026-12-16) the whole correctness suite, `tests/once.py`, passed on both: 264 checks on 18.7 and 260 on 17.12, 0 failed. On 17, P3/P4 (reading an index of the 0.2.0 release) was skipped, as that library is built for 18 only. Building for 17 had failed at 94c3c74 (a Postgres 18 call in the pass over dead line pointers); the call now depends on the version. Running the suite on 17 found no wrong answer from the index: its 11 failures were a test runner fault (one failed test took down a node four others shared), tests of a scan that 17 never plans (a scan with only filter-column quals), and a `UNION ALL` test that assumed an order Postgres does not set (17 ran it under a Parallel Append); all are fixed in the tests (JOURNAL P135). | Nothing older than 17. On 17, EXPLAIN shows no "Index Searches" count (a Postgres 18 feature), and a scan with only filter-column quals is never planned. Installing needs a superuser, so it cannot run on managed services that do not ship it. |
| "We run Amazon RDS, Aurora, Cloud SQL, AlloyDB or Azure. We cannot install it." | True today. pg_calipers is an index access method in C: its control file says `superuser = true` and `trusted = false`, it runs background workers, keeps its cache files under the data directory, and needs `shared_preload_libraries` for `calipers.preload`. Those services load only the extensions they ship, and no trusted-language route can add an index access method. It runs wherever you run Postgres yourself: on virtual machines, or on Kubernetes with an image that includes it (not tested here: no Kubernetes operator, Barman or pgBackRest ran; pg_basebackup, PITR and Postgres's own incremental backups did, JOURNAL P134; and Patroni 4.1.6 with etcd on two nodes in synchronous mode, 100,000 rows, under writers: a switchover, a killed leader, its rejoin and a failback lost no acknowledged write, and every node answered exactly after each, JOURNAL P135. The rejoin needed no pg_rewind in synchronous mode, so pg_rewind under Patroni is not tested (once.py F2 runs pg_rewind by hand). After the kill, neither writes nor queries were served for about 20 s: Patroni's failover time, not the index's). A service that chose to ship it would not need the preload or a shared disk: on Cohere 1M, with the library loaded at first use and the cache on a local volume of its own, a new connection's first search took about 1 ms more, steady throughput and recall were the same as with the preload (within the spread of two runs each), and a new instance with an empty cache volume served fast searches after 20.6 s, against 19.9 s with the preload (JOURNAL P142). A team can keep the managed database and run the searches on a small Postgres of its own beside it, fed by logical replication, which these services offer: once.py X89 does this from a Postgres 17 that never had pg_calipers, with a role that only has `LOGIN` and `REPLICATION`. After writes by two sessions and a restart of each server, both held the same rows and 0 of 40 searches differed; a new row was found 2 to 3 ms after its commit, 16 ms at most, on one machine (JOURNAL P152). | On the managed service itself, nothing in this work removes this limit: it must ship pg_calipers. The search server is one more server to run, its answers are a little behind, and X89 did not run against a real managed service. An audit for `trusted = true` (JOURNAL P142) fixed the paths by which index code could run as another role, but the control file keeps `trusted = false`: a C access method with background workers and files of its own still needs the provider's own review. |
| "Upgrading the extension needs a REINDEX, and there is no way back." | **From 0.5.0 to 0.6.0 this is true:** the format's marks changed, so each index must be built again, and there is no update script (JOURNAL P165). Between builds of one format it is not: `lab/vec/compat.py` (JOURNAL P82): pg_calipers b3a0f16 and 4cf1a30, 46 commits apart, in turn under one Postgres 18 cluster. The older built two indexes; the newer read them and built two more; the older read all four again; then `pg_upgrade --link` took the cluster to the newer. Formats 4 and 5, `vector` and `halfvec`, 50,000 rows of Cohere 1M growing to 62,000. In every phase, each index's 40 exact searches (with and without a filter) matched a sequential scan, before and after 3,000 inserts and a fold, with no REINDEX and no server crash. After `pg_upgrade` a format 5 index has no cache file: the planner left it out of 2 of its first 80 searches, until a background worker made the file from the table, and the table gave those answers. Between versions, `ALTER EXTENSION pg_calipers UPDATE` takes 0.2.0 to 0.3.0, and format 4 indexes go on answering (pg_calipers README, "Upgrading"). From 0.1.0 it fails: drop the extension and create it again. | A new library does not change the catalog. Functions added within 0.3.0 before its release (`calipers_verify`, `calipers_check_cache` and `calipers_recalibrate` came after b3a0f16) are missing after a library swap, and `ALTER EXTENSION ... UPDATE` cannot add them while the version stays 0.3.0: each release must change the version and ship an update script. Going back to the 0.2.0 library needs a REINDEX of each format 5 index (it stops with an ERROR that says so). An index built `WITH (int16_basis = true)` (off by default) needs a REINDEX without the option before you go back to a build before `d788202`; a standby on such a build that holds the index's cache file, as one made by `pg_basebackup` does, stops each search of that index with an ERROR (JOURNAL P148). The MaxSim operators came within 0.3.0 too: an install from before `f859e69` does not have them, and a library from before the one that made the install can lack the functions they call. A primary and a standby on different builds (`lab/vec/mixed.py`, JOURNAL P84): an older build that reads a newer cache layout stops each search with an ERROR, with no crash and no wrong row. So upgrade standbys before the primary. A rollback to a build before 762872f needs a REINDEX of each index the newer build wrote, with or without `read_checks` (builds before 762872f read neither PROVEN08 nor PROVEN09), or a drop of the index before the swap and `CREATE INDEX CONCURRENTLY` after it. Between builds of one layout no step is needed (rollback.py, JOURNAL P102). |
| "It fails under SERIALIZABLE." | `lab/vec/serial.py`: 300,000 rows of Cohere 1M (4,687 lists), 8 clients for 60 s. Each transaction searches the 10 nearest rows to one of the last 10,000 rows of the data, then inserts another new row, then commits. A failed transaction is not retried. After each run, recall@10 against a sequential scan of the table. With `max_pred_locks_per_transaction = 1024` (a restart; JOURNAL P75): calipers at `calipers.recall = 0.95` (recall 0.982) committed 833 and 951 a second (one run on each of two builds that search the same way at that recall), and 4.9% and 5.3% of attempts failed with a serialization failure (SQLSTATE 40001); at 0.99 (recall 0.995), 609 and 16.2% (pg_calipers 248a4e0; 357 and 58.3% before it). HNSW at its default `ef_search` of 40 (recall 0.912), with Postgres's default pool of 64 (not rerun at 1024 with this mix): 183 and 68.0%; at `ef_search = 200` (recall 0.972): 78 and 80.7%. At READ COMMITTED: calipers 990 (0.95) and 911 (0.99), HNSW 490 (40) and 338 (200). Before pg_calipers 5a5da97 (P70, 100,000 rows), calipers failed as often as HNSW (0.693 and 0.689). With 100 tenants (a column `tenant`, the row's id mod 100; each transaction searches and inserts in one tenant chosen at random; JOURNAL P76): calipers, with `tenant` in the index, committed 878 a second and 3.2% failed (pg_calipers 4ce2ed3; recall 0.973; READ COMMITTED 1,025 on f2a099e), against 208 and 76.0% before pg_calipers f2a099e, when such a search locked the whole index. HNSW with `hnsw.iterative_scan = relaxed_order` (recall 0.938): 22 and 84.2% (READ COMMITTED 130). A b-tree on `tenant` and an exact sort: 122 and 78.0% (READ COMMITTED 553). `tests/once.py` Z1 to Z6: write skew fails, writers far apart or in other tenants both commit, and insert-if-absent made no duplicates in 200 transactions (READ COMMITTED: 3 to 7). JOURNAL P78, insert-if-absent (each new vector handed to two clients in a row, a failed transaction run again until it commits; 300,000 rows, 8 clients): under SERIALIZABLE calipers and an exact scan made no duplicate rows in 8 runs (calipers 6, the exact scan 2); HNSW made about 1,000 a minute on one table (8% of its inserts) and 2,800 on one partition per tenant (12%), VectorChord 31 to 38, IVFFlat 0 or 1; 95% of HNSW's and all of VectorChord's came from two transactions whose snapshots did not see each other and which both committed. The cause is in Postgres: for an index with no predicate locks of its own (`ampredlocks` false: HNSW, IVFFlat, vchordrq, and SP-GiST, BRIN and bloom in Postgres), `index_insert` checks for conflicts before the index stores the entry. With gdb (`lab/vec/ssi_hold.py`), both transactions committed in 24 of 24 trials held after that check and in 0 of 18 held before it; pg_calipers checks after it files the row, and one failed in 12 of 12. In that load calipers committed 610 and 647 a second under SERIALIZABLE (pg_calipers 200fb4f), HNSW 369 and 372, VectorChord 430 and 447; at READ COMMITTED VectorChord committed more than calipers (1,032 and 894 against 852 and 784) at lower recall (0.914 against 0.982). Runs of one setting differ by up to 24% on this machine. A format 4 index (`codes_in_pages`) committed 852 and 835 a second with 5.2% failed (pg_calipers 4cf1a30, recall 0.983); before it, each insert into such an index checked the target for rows farther out and so conflicted with each search beside it: 267 and 287 a second, 65.6% failed (JOURNAL P80, the two builds in turn). | A search locks lists only at `calipers.recall` below 1 with no filter the index holds, and values only under `=` or `IN` on a filter column the index holds. A search of some lists also counts rows it cannot see (of transactions not committed when it began) where they lie farther out than every row or alone in a list; no conflict is recorded for them, as for the rows an HNSW search walks through. Under a filter, the counts of rows of each value and of rows the filter keeps, which decide whether a search reads more lists, include such rows; how many lists a search reads also depends on Postgres's count of live and dead rows, and a fold or a VACUUM can change an approximate answer to the same query in one snapshot. No once.py test runs a rebuild beside serializable writers; in serial.py a REINDEX CONCURRENTLY 20 s into 90 s of them took 41.4 s, and calipers committed 741 a second with 4.9% failed and no other error (HNSW 145 and 65.6%; its REINDEX took 189.5 s; JOURNAL P81). An exact search with no such filter (the default) and a search under a range or an array filter lock the whole index, as HNSW does: in once.py Z3, 43% to 45% of transactions with exact searches were retried. At the Postgres defaults (a pool of 64, so 31 page locks a relation), 86% of searches at recall 0.95 locked the whole index, and 61.7% of transactions failed (304 a second, against HNSW's 183): the README says to set the pool to 1024, which pg_calipers cannot do itself. The locks cost search time: a median of 5.6 ms at recall 0.99 under SERIALIZABLE against 3.6 ms at READ COMMITTED. JOURNAL P77: with tenants of unequal size (the largest 19% of rows and traffic), calipers failed 14.2% (753 a second; HNSW 44 and 72.1%; the b-tree 44 and 63.2%); with retries until commit, calipers needed 0.29 retries a transaction (616 finished a second, p99 49 ms), HNSW 3.5 (20 a second, p99 5.8 s); with 32 clients on 4 CPUs, calipers 510 and 8.7%, HNSW 7 and 94.7%. On 850,000 rows (13,281 lists) calipers at recall 0.95 committed 911 a second with 1.0% failed, at 0.99 472 with 20.5% (485 lists and 13 groups locked, about 14.6% of the index; no search locked the whole index, each one alone in its transaction; `wal_level = minimal` and one run each, so not directly comparable with the 300,000-row runs). As a share of READ COMMITTED's commits, which separates the cost of the locks from the speed of the engine, SERIALIZABLE kept 84% to 96% of calipers's, 37% of HNSW's (no tenants); 86%, 17%, and 22% for the b-tree (100 tenants); 81%, 29% and 37% (skew); 91% and 6% (32 clients). The retry p99s leave out transactions still retrying at the stop, and retries had no wait: for HNSW and the b-tree they are lower bounds. Before pg_calipers 200fb4f, the dead copies that retried inserts leave widened a search for the vector to every list, and 5 to 7 transactions were still retrying after 60 s (one for 24 s); copies at one distance now count once (once.py Z7). With half the transactions only searching (P79), calipers under SERIALIZABLE lost 2.7% to 2.9% of its writes and 0.1% to 0.2% of its reads (507 and 515 writes a second), HNSW 60% of its writes (177 and 168). Three searches and an insert a transaction need a larger pool: at 1024 the third search had no room and locked the whole index (calipers 198 and 251 a second, 50% failed); at 2048, 321 and 308 with 22% failed, about 34 MB more shared memory at 100 connections; HNSW 75 and 76, 82% failed. Insert-if-absent at recall 0.99 with 32 clients on 4 CPUs: calipers 358 and 339 a second, 41% failed and retried, p99 254 and 272 ms, no duplicates; HNSW at `ef_search` 200 (0.973) 99 and 94, 82% failed, p99 2.0 and 2.4 s, 38 duplicates in each run. Across REINDEX CONCURRENTLY, a transaction that searched the old index and one that searched the new index each inserted the same vector: one failed with 40001, one row (`tests/once.py` Z8, 4 runs in 4). Insert-if-absent with 100 skewed tenants: calipers 568 and 683 a second (recall 0.980), no duplicates; HNSW on a partition a tenant 595 and 573 (0.993), about 2,100 duplicates a minute. With 64 clients on 4 CPUs: calipers 349 and 352 (0.982), no duplicates, p99 475 ms; HNSW 88 and 90 (0.91), 5 retries a commit, p99 3.6 s, 11 and 9 duplicates. With each new row near its own transaction's query (JOURNAL P81), so that it lands in the lists searches read: calipers 632 a second with 8.5% failed (READ COMMITTED 621), HNSW 194 and 69.4% (547). Not measured: 1M rows (disk), HNSW at 850,000 rows, pg_calipers's automatic rebuild under serializable load. |
| "Prepared statements break its recall." | Statements prepared on the server as drivers prepare them, Cohere 1M, `price < $1` (a column the index does not hold), targets 0.9 to 0.99: the same recall as plans for the values (0.942 to 0.998), in 1.9 to 11 ms (pg_calipers 239a97b, before P140's prices). Before, a generic plan found 0.57 to 0.66 at one row in 100. | Since P140, Postgres may keep the generic plan for a filter that keeps few rows. On an analyzed table of 8,000 rows it did so for filters that keep 1% and 5%, and found 0.998 to 1.000 at targets of 0.9 to 0.99, in 1.0 to 1.3 times the time (JOURNAL P147). That is not measured on a large table. A plan forced generic (`plan_cache_mode = force_generic_plan`) searched exactly until pg_calipers `b468b9d`: recall 1.0, at 5 to 20 times the time of plans for the values. It is now priced from the planner's guess, and the share test widens a search whose rows pass less often than the guess (JOURNAL P94): on Cohere 1M, `price < 1` (1%) found 0.937 / 0.983 / 0.997 at targets 0.9 / 0.95 / 0.99 in 30 to 42 ms, about 2.5 times a plan for the value, and `price < 10` found 0.932 to 0.995 in 3.7 to 6.2 ms. Where the share test cannot run (no LIMIT in reach of the scan, or `calipers.probes` set), such a plan still reads every list. |
| "A damaged index goes unnoticed." | `calipers_verify(index)`, as amcheck for a b-tree: it reads the whole cache file through the page cache and checks its checksum (pages already in memory are not read again from the device), and compares the index's exact answers, through this backend's map, with a sequential scan in the same snapshot. once.py V1 damages 1 MiB of a 13 MB cache file under the file system: found in the backend that has it mapped and in a new one; a new backend that searches remakes the cache (0 of 40 queries differ). A damage that any backend finds reaches all (pg_calipers 1508b4b): each drops its maps before its next search, so a backend that had the file mapped then finds 0 of 100 exact queries differ (before: 41 to 43, until a REINDEX). With `calipers.preload`, a check reads each file whole every `calipers.verify_interval` (a day by default; 2dd95bb): in once.py V2, at 2 s and with no query, the damage was found in 2 s and the cache made again 1 s later (JOURNAL P71). Since round 28 (pg_calipers `78e9f0f`, X66, JOURNAL P139) that read holds no lock and no snapshot, so it stops neither a DROP INDEX nor VACUUM; it is paced at `calipers.verify_io_limit` (64 MB a second by default), one database verifies at a time, and `calipers.max_check_workers` (2 by default) caps all checks. It keeps a connection to the database while it reads, so `DROP DATABASE` fails meanwhile. Since round 29 (pg_calipers `965b022`) a database's `transaction_timeout` no longer ends it (once.py X71), a SIGTERM ends it at its next 32 MB (X70), and the startup read and the fold-forward a check makes itself hold no snapshot either. Since pg_calipers `f70251d` the launcher passes over a database that is invalid, a template or closed to connections before it starts a worker (once.py X74; the round 29 library logged 12 FATALs there). Read checks (the default; pg_calipers 97e4fb5 on calipers 6a8c8c5, JOURNAL P84) check each unit a search reads, as it reads it, as Postgres checks a page each time it reads it into shared_buffers: each row's codes at each level, each list's sketch blocks and offsets, the centres, the model, the ids, and the filter columns' values and NULL bits. A search, a `==>` query or a filter-only scan that reads damaged bytes writes a WARNING, removes the file, and answers from the table. Damage below the file system (`lab/vec/below.py`: 1 MiB inverted on the device under a running server, the file's inode, size and times as they were) gave 0 of 220 exact searches wrong rows in each format, while the server ran and after a restart: the searches that read the damage warned and answered from the table (JOURNAL P84). once.py V4 to V11 damage the cache, its filter columns and their sums under a backend that has the file mapped: each search warns and answers right; in V9's control (`read_checks = false`), a count found 1,602 of 2,000 rows and 16 of 20 ordered searches differed, with no warning. | In the cache layout since kernel 762872f (JOURNAL P86), exact and approximate searches on Cohere 1M showed no cost in runs in turn, and a search under a filter took up to 14% longer (0.15 to 0.37 ms). On GloVe 1M (200 d), where 95% of the rows outlast the first level and each is checked at the deeper levels by itself, the checks cost 25% to 44% (exact search 119.0 against 89.6 ms, 7.71 against 5.36 ms at 0.99; JOURNAL P103); the cache is 25 bytes a row larger (777 against 752). In the layout before (P84), the checks cost an exact search 15% (48.4 ms against 41.8 ms on Cohere 1M; that layout's exact search was itself slow, P85), an approximate one 0.02 to 0.08 ms, and a search under a filter 11% to 23%. `WITH (read_checks = false)` turns them off, and then damage is found only when the whole file is read: before read checks, the same damage gave wrong rows for 43 of 220 exact searches with no error, until `calipers_verify` ran (JOURNAL P83). Bytes that no search reads are checked only when the whole file is read. Builds before 762872f cannot read a cache in the current layout, with read checks or without (an ERROR, no wrong rows): upgrade standbys first. An HNSW index damaged the same way failed all 220 searches with `invalid page` after a restart, until a REINDEX (JOURNAL P83). |
| "Incremental backups copy it whole." | once.py B4: a full backup, two folds and a vacuum, then `pg_basebackup --incremental` (Postgres 17 and later) and `pg_combinebackup`. The restored node has the index at the primary's fold, and 0 of 40 exact queries differ. Under load (`lab/vec/ops.py incremental`, JOURNAL P134, library 11c76bd0): 100,000 rows; a full and two incremental backups, each taken while three writers insert, update and delete, with a fold every 2 s and a VACUUM every 8 s; `pg_combinebackup`; four restores (two restore points, an LSN 5 s after a REINDEX CONCURRENTLY, the end of the archive), each checked row by row against the writers' log: 0 rows missing, 0 extra, and exact. The restored nodes folded the backup's cache forward in 0.8 and 1.0 s; where the backup held no cache of the new build, the node made it from the table in 2.2 s. | The cache files are not relation files, so an incremental backup after a fold copies each one whole: 26 MB of a 77 MB incremental backup of 20,000 rows (the full backup: 85 MB); under load, 128 and 221 MiB against a full backup of 582 MiB. pgBackRest and Barman were not tested: Ubuntu's pgBackRest 2.50 predates Postgres 18. |
| "Its kernel is slower than HNSW outside Postgres." | In one process on x86, one thread, Cohere 1M, each query's best of seven, within 30 minutes (JOURNAL P70): calipers's kernel at pg_calipers's tail (0.5) against Faiss `IndexHNSWFlat` (M 32, efConstruction 200): 0.27 against 0.40 ms at 0.945, 0.37 against about 0.95 ms at 0.99, 0.51 against 3.8 ms at 0.998. Faiss's HNSW did not reach 0.9995 (the kernel: 0.69 ms); exact search 21 ms. | Read to the end of each list's proof (tail 1), the kernel is slower than Faiss's HNSW below 0.998 (0.54 against 0.40 ms at 0.945). One machine, one dataset. |
| "It was never run with Postgres's assertions on." | Postgres 18.7 built with `--enable-cassert --enable-debug` (JOURNAL P70): `check.sql` with and without preloading the library, with no assertion failure and the 20 errors it expects; and once.py's 57 tests (a cache made again from the table, standbys, cancelled rebuilds, backups and PITR, `pg_upgrade`, preload, folds in workers, automatic rebuilds, a full disk, a damaged cache file): 87 of 88 checks passed in the first run. The one that failed was a race in the test (a fixed 0.1 s wait for a lock), fixed in pg_calipers 0c826cf; F4 then passes on both builds. | Postgres 18 only, and only the build of P70 (2026-12-09) and 0c826cf: the builds since (up to 5b2f6e7: rows in records, masks, the drain) did not run with assertions on. robust.py, the soak and the benchmarks did not run with assertions on. |
| "Supabase's `match_documents` (a similarity threshold) makes it read the whole table." | Cohere 1M, LIMIT 10, thresholds that 0, 3, 10 or 50 rows pass, as `d < t`, `1 - d > s` and the SQL function (`lab/vec/threshold.py`, JOURNAL P93): exact search in 29.6 to 34.1 ms and 1,024 lists in 2.1 to 2.8 ms at every count, recall 1.0 exact (pg_calipers `26c44d2`). Before, when fewer rows than the LIMIT passed, exact search took 19 to 32 s and 1,024 lists 6.5 to 7.1 s. once.py X12: custom and generic plans, the SQL function, the query vector bound twice, and dead rows past the bound. | The scan reads a bound only from `d < t`, `d <= t` and `c - d > s` (and their mirror forms) over constants and parameters; a bound in another form, or from another table, leaves the scan to the LIMIT, as before. HNSW and VectorChord were not measured on this form (no index of theirs on Cohere 1M fits the free disk). |
| "Hybrid search (Supabase's `hybrid_search`, reciprocal rank fusion) sorts the whole table." | Only the vector half of hybrid search was measured. The keyword half (Postgres full-text search, which is not BM25) was not timed, and the relevance of the fused list was never measured: `lab/vec/hybrid.py`, written for this in round 16, has not run, and it uses synthetic text with no judged queries (round 25, A6). Cohere 1M, LIMIT 60 (`lab/vec/window.py`, JOURNAL P93): `row_number() OVER (ORDER BY d) AS rank_ix ... ORDER BY rank_ix` in 32.1 ms exact and 3.31 ms at 1,024 lists with recall 0.9925, as `ORDER BY` the distance (pg_calipers `eb5d203`). Before: 35 s exact, and 16 s with recall 0.77. A window ordered by the distance (`rank() OVER (ORDER BY d) ... ORDER BY d`) in 31.6 ms. once.py X13 and X14: the SQL function itself, custom and generic plans, `least(n, 30) * 2` as the LIMIT, WITH TIES, LATERAL, an InitPlan, cold connections, and cursors. | The first query of a connection that loads pg_calipers runs without the row-level security policy rewrite (right rows, more slowly) unless pg_calipers is in `shared_preload_libraries` or `session_preload_libraries`. A cursor declared without SCROLL over this form cannot fetch backward. Rows of equal `rank()` across the LIMIT may be others than a sort kept. calipers indexes dense vectors only. In these queries the keyword side is Postgres's own full-text search (`tsvector`, GIN, `ts_rank`), which does not score by BM25. We did not time the keyword side, and we did not compare against a database with BM25 built in (Elasticsearch, Weaviate, Qdrant's sparse vectors with IDF). |
| "Its read replicas stall while the primary takes writes." | A hot standby under steady writes (`lab/vec/followtest.py`: 250,000 rows built and 300,000 inserted, the primary inserting 1,000 rows a second for 300 s, 100 exact queries a second to the standby with a 500 ms timeout). On one host, in turn: on pg_calipers dff479d the standby answered all 33,000 queries in each of two runs; on the library before, 32,311 (689 timeouts, p99 501 ms). After each of the primary's folds the standby folds its cache forward, and its scans now search a view of the older cache meanwhile (JOURNAL P128, P129). After a failover in normal running, the new primary answered 6,076 of 6,126 queries, with timeouts only in the first 0.6 s, against 6,017 and 1.2 s before; with 1,000 inserts a second into the new primary from the promotion on, 6,097, with timeouts only in the first 0.3 s, while it folded (JOURNAL P129). On pg_calipers 67d100f a checker compared the standby's answers with a sequential scan in the same snapshot every 2 s: 0 of 330 differed, and at `calipers.recall` 0.95 the mean recall was 0.960 (JOURNAL P129). | One or two runs of each, up to 550,000 rows; the longest fold-forward took 1.9 s, so the longer fold-forwards of a few million rows were not run under load. With the checker running (a sequential scan every 2 s on the same 4 cores), two runs had 4 timeouts each, all near the end of a fold-forward. Above `calipers.view_rows_max` (2 million rows), a fold replayed during a fold-forward has a view worker make that fold's mask while the scans wait (pg_calipers c8038b8, JOURNAL P130); how long it takes at 10M was not measured. 19 and 21 seconds of 330 still had a p99 over 50 ms, most while a fold-forward ran (26 before); the p50 was the same (10.4 against 10.0 ms). pgvector HNSW's standby had 10 such seconds and a p99 of 10.6 ms, at `ef_search` 40 (approximate) against calipers's exact search; its primary, one COPY session beside the standby and 100 clients on 4 cores, inserted 143 rows a second. |
| "It is fast only on benchmark-shaped queries, not on the SQL that frameworks send." | `lab/vec/frameworks.py` (JOURNAL P94): 31 cases as LangChain (both stores), LlamaIndex, vecs, Haystack and Django or SQLAlchemy send them (joins to a collection table, JSONB filters in six forms, server-side binds, generic plans, literals), on Cohere 1M as `halfvec(768)`, each compared with the same query planned with no index scans. Exact (pg_calipers `2faf662`): every case gives the reference's rows, and 40 of 48 runs are faster than the reference, by 5.6 times at the median (LlamaIndex unfiltered: 34 against 470 ms; LangChain's 0.1% collection: 159 against 256 ms, and 1.7 ms with the collection as a filter column of the index). At `calipers.recall` 0.9 to 0.99 (pg_calipers `64d3c57`), no case finds less than the target less 0.02 (10 queries a case, so 100 rows, and one row is 0.01 of the share); tenant filters on a JSONB key (0.1 to 0.3% of rows) found 0.70 to 0.90 of the true rows before `35a9235`, and 0.90 to 1.000 after. Against pgvector's HNSW (m 16, iterative scan) and VectorChord (2,000 lists, prefilter) on the same SQL, one index at a time: calipers at 0.95 wins 29 of 33 cases against HNSW at `ef_search` 40 and 31 against VectorChord at 80 probes; at 0.99, 28 against HNSW at `ef_search` 200 and 26 against VectorChord at 320 probes. A case is a win where calipers finds at least the other's share less 0.005 in less than 0.9 times its time, or a share 0.02 higher; with 10 queries a case, 0.02 is two rows. Under the tenant filters HNSW finds 0.80 to 0.925 of the true rows (calipers at 0.95: 0.960 to 1.000). With 200 queries a case (P97, 16 cases; library 956cb379), calipers met every target (lowest: 0.930 at 0.9, 0.970 at 0.95, 0.992 at 0.99), and some calipers setting found as much in no more time as 26 of 32 HNSW points with no statistics (24 with targets 0.9 to 0.99 only) and 32 of 32 with them. VectorChord kept points under the tenant filters: LangChain's `jsonb_path_match` tenant, 0.944 in 65 ms at 320 probes, where calipers took 84 ms. Later searches sized from the share the rows seen kept (pg_calipers `7dee46b`) cut that query to 61 to 72 ms at 0.8 to 0.9 (0.71 to 0.78 times its time before, at every target), and in one server start with VectorChord's index built anew, calipers at 0.8 found 0.953 in 61.9 ms against VectorChord's 0.929 in 67.0 ms, and LlamaIndex's tenant `IN` 0.934 in 74.7 ms against 0.924 in 82.2 ms. | The tenant filters take 0.95 to 1.7 times as long as before `35a9235` (42 to 102 ms). Filters that keep no row take 1.8 to 1.9 s, against 0.19 to 0.23 s for HNSW and 0.39 to 0.51 s for Postgres's parallel plan: HNSW's iterative scan stops after 20,000 rows, so where 3 rows pass it returns none of them (also with `max_scan_tuples` 1,000,000), and calipers returns all 3 in 1.9 s, by an exact scan that ends in a pass over the table in one process. Since pg_calipers 31a2782 that pass also runs on an expression index (pgvector's `embedding::halfvec(n)` pattern) and a partial index, whose predicate it checks on each row (once.py X49; timing not measured on those shapes). It does not run in a plan with parallel workers, with a SubPlan in the scan's quals, or for a filter applied above the scan (a join, or a semi-join made of `IN` or `EXISTS`): there the scan hands out every row (9.3 to 9.7 s at 1M before the pass existed; pg_calipers README, "A filter that keeps almost nothing"). On a standby, a recovery conflict during the pass cancels the query, not the session (once.py X48: 0 sessions lost in 40 s, against 107 before 31a2782). With one row that passes, the time depends on how near it lies (`lab/vec/cliff.py`): 172 ms when it is the 5,000th nearest of 1M rows, 362 ms for the 15,000th, and 1.2 s from the 25,000th on, against about 300 ms for the parallel plan. JSONB filters that keep 25% take 24 to 28 ms against HNSW's 3.1 to 5.4 ms while Postgres has no statistics on the expression (it takes 0.5%, and calipers searches for that share); with `CREATE STATISTICS` on the expression, 3.0 to 4.0 ms. Under plans forced generic (`plan_cache_mode = force_generic_plan`), four cases that bind the filter's value got a parallel sequential scan (364 to 447 ms) until pg_calipers `7c2a81b`, and now take 17 to 64 ms at the target (HNSW at `ef_search` 40: 3.0 to 37 ms, 0.875 to 0.975 of the rows). Exact, Postgres picks a calipers scan for vecs's `@>` at 1% (77 ms) where its GIN plan takes 15 ms; with `meta` in the calipers index as a jsonb filter column (P132, P133) that scan takes 26 ms, still slower than GIN's 13 to 16, and vecs's `@>` at 25% 28 to 31 ms exact and 2.5 ms at 0.95. Rows with no embedding are not in the index, and `ORDER BY 1 - (embedding <=> q) DESC` (a Django annotation) reads the table, as with pgvector's indexes. VectorChord at 80 probes finds 0.70 to 0.91 under the tenant and category filters, less than calipers gives at 0.8, and that point calipers does not offer. LangChain PGVectorStore's tenants `= ANY`: no win either way (VectorChord at 320 probes 0.971 in 32.8 ms; calipers 0.985 in 35.0 ms at 0.95). Under a forced generic plan, LangChain's category filter takes 1.7 to 2.5 times the time of plans for the values (VectorChord 0.985 in 19.9 ms, calipers 0.983 in 22.4 ms): Postgres guesses `collection_id = $2` keeps a quarter of the rows where one collection holds 90%; the plan cache in auto mode kept plans for the values for that statement (measured before P140's prices). |
| "My replicas have older or other CPUs." | One library runs on all x86-64 CPUs and picks AVX-512, AVX2 or plain code when it runs. An index of 50,000 rows built on this machine was used by servers that saw no AVX-512, or no AVX, F16C and FMA, and the other way round; a standby of each kind followed a primary through inserts, deletes, a VACUUM and a fold. Every exact answer was a sequential scan's on the same CPU, and the rows were the same on all (`lab/vec/cpus.py`, JOURNAL P164). | The features were hidden from the programs on one machine, not run on real older CPUs; qemu's emulation of a 2008 CPU agrees. On a CPU without FMA a standby's own cache file can differ in a few bytes (1 of 400,000 Cohere rows, 185 of 400,000 GloVe rows, one code each), and pgvector's distances differ in the seventh digit. A standby with another architecture (ARM behind x86) is not tested, and Postgres does not support it. |
| "It is new native code inside my database server. A memory fault takes the server down." | The kernel's unsafe code ran under Miri, which stops at the first read or write that a pointer may not make, for five sets of CPU features (plain x86-64, AVX2, AVX-512, plain ARM, ARM with `dotprod`): 45 of 45 tests pass on each. AddressSanitizer passes the whole suite on x86-64 (147 tests). The first runs found two faults, neither of which an index could reach with glibc; both are repaired in the kernel's main branch, not yet in a release (calipers PR #5, JOURNAL P159). GitHub now runs these checks on each change. | Miri ran small tests, on one thread, so it looks for no data race. It cannot run the part that calls Postgres: that has an assertion build, a fuzzer and crash tests. No outside firm has audited the code. |

### Scorecard on 1M rows, x86

Cohere 1M, 768 d, cosine. Each index was prewarmed. Queries use LIMIT 10. 500 queries: one
untimed pass, then the median of three timed passes. The other engines' indexes are the same
builds as in round 2's 1M table, on this machine. Times are the median query time.

| recall | calipers | pgvector HNSW | VectorChord | PRISM | DiskANN |
|---|---|---|---|---|---|
| ~0.945 | 0.9446 in 0.69 ms | 0.9458 in 1.73 ms | 0.9342 in 2.23 ms | 0.9458 in 1.23 ms | 0.9392 in 5.60 ms |
| ~0.97 | 0.9692 in 0.73 ms | 0.9710 in 2.82 ms | 0.9684 in 3.28 ms | 0.9578 in 1.42 ms | 0.9710 in 7.33 ms |
| ~0.986 | 0.9856 in 0.92 ms | 0.9866 in 5.69 ms | 0.9862 in 7.31 ms | 0.9808 in 2.17 ms | 0.9882 in 9.04 ms |
| ~0.994 | 0.9944 in 1.02 ms | 0.9966 in 9.20 ms | 0.9932 in 11.4 ms | 0.9948 in 3.03 ms | 0.9944 in 14.8 ms |
| exact | 1.0000 in 15.4 ms | | | | |
| 8 clients, ~0.99 | 3,248 queries/s (0.9944; one run, 2,863 and 2,900 on average in 15 later runs, P82) | 839 (0.9866) | 534 (0.9862) | 1,233 (0.9948) | |
| build | 150 s | 667 s (990k rows) | | | |

How the ratio to HNSW compares with ARM, at nearby recall (in each x86 pair up to 0.986, HNSW's recall is 0.001 higher than calipers's; an earlier version of this table gave 9.0 times at ~0.994, which paired calipers's 0.9944 with HNSW's 0.9966):

| recall | x86 | ARM (round 2) |
|---|---|---|
| ~0.945 | 2.5 times | 3.3 times |
| ~0.97 | 3.9 times | 4.4 times |
| ~0.986 | 6.2 times | 6.2 times |
| ~0.994 to 0.998 | 7.1 to 8.4 times (HNSW 0.9966 in 9.20 ms; calipers 0.998 in 1.09 to 1.29, later sessions) | about 8 times |
| 8 clients | 3.9 times | 4.5 times |

So the result holds on x86. The lead is a little smaller at low recall and the same or larger at
high recall. The exact search does not hold as well. On ARM, calipers's exact answer (3.7 ms)
arrived before HNSW's answer at 0.996. On x86 it takes 15.4 ms here (13.0 ms on an earlier build,
2b958f4, with 200 queries: see "Cohere 10M in Postgres"), which is before HNSW only from recall
0.998 (19.2 ms) up. A sequential scan in one process, with the vectors in TOAST, takes 3.2 s for the
same answer (with `halfvec` in the row, 0.72 s, as pg_calipers's README gives; a parallel plan was not
timed).

This table was measured on 2026-12-03, before three later changes:
- Read checks, now the default (JOURNAL P84). In the cache layout since kernel 762872f (below),
  exact and approximate searches took the same time with them as without, within the runs'
  spread, and a search under a filter up to 14% longer (JOURNAL P86; 11% to 23% in the layout
  before). `WITH (read_checks = false)` gives that time back.
- Row records (kernel aef3d3e, 2026-12-06), which put each row's levels in one record. They made
  the exact search 2.1 times slower in memory: on pg_calipers 97e4fb5 it took about 41 ms without
  read checks and 47 ms with them (JOURNAL P85).
- Each row's first level a second time, the rows side by side, in sections of its own (kernel
  762872f, then 593f720; pg_calipers 163ecbd; JOURNAL P86). Exact search reads that copy. On
  163ecbd, with read checks, 500 queries: exact search 15.8 ms (32.9 ms on 4cf1a30, with records
  only), and every approximate row of this table the same time or less (`calipers.recall = 0.99`:
  0.92 ms at 0.9948, against 1.02 ms here). The cache takes 144 bytes a row more.

Throughput with more clients, near recall 0.99:

| clients | calipers | HNSW | PRISM | VectorChord |
|---|---|---|---|---|
| 2 | 1,224 | 387 | 566 | 234 |
| 4 | 2,419 | 654 | 1,170 | 477 |
| 8 | 3,248 | 839 | 1,233 | 534 |

calipers scales almost linearly up to the 4 cores. Each figure is from one run; 15 later runs of
calipers at 8 clients on the pinned build averaged 2,863 and 2,900 queries/s (P82).

#### VectorChord with `rerank_in_table`, and at 4,000 lists (pg_calipers library 5c9e81a4, JOURNAL P100)

The writes, churn, drift and 10M runs built VectorChord with `rerank_in_table`: its index keeps
codes only, and it reads each candidate's vector from the table. The scorecard's VectorChord keeps
the vectors in the index. We ran the option at 2,000 and 4,000 lists, in turn with calipers, on
Cohere 1M in TOAST (200 queries, one client; ranges are over passes). The index with full vectors
did not fit on the disk, so its rows from 2026-12-03 (same machine and table) stand in for it.

| recall | calipers | VectorChord, 2,000 lists, `rerank_in_table` | VectorChord, 4,000 lists, `rerank_in_table` | VectorChord, 2,000 lists, full vectors (12-03) |
|---|---|---|---|---|
| ~0.89 | 0.9040 in 0.90 to 0.91 ms | 0.8845 in 1.79 to 1.91 ms | 0.8685 in 1.64 ms | 0.8856 in 1.60 ms |
| ~0.94 to 0.95 | 0.9450 in 0.95 to 1.04 ms | 0.9360 in 2.88 ms | 0.9520 in 3.49 ms | 0.9342 in 2.23 ms |
| ~0.97 | 0.9715 in 1.02 to 1.13 ms | 0.9670 in 4.73 to 4.74 ms | | 0.9684 in 3.28 ms |
| ~0.99 | 0.9895 in 1.16 to 1.27 ms | 0.9895 in 8.81 to 9.01 ms | 0.9845 in 5.62 ms | 0.9862 in 6.0 to 8.2 ms |
| ~0.997 | 0.9980 in 1.45 to 1.70 ms | 0.9970 in 16.6 to 17.1 ms | 0.9945 in 10.2 ms | 0.9932 in 11.4 ms |

- The option's cost is not shown. At the same probes VectorChord took 1.1 to 1.5 times as long as
  the full-vector index had on 12-03, but calipers also took 1.2 to 1.5 times as long as on 12-03
  (the host has been slower since a restart, P88, and calipers's build changed). Against calipers on
  each day, the ratio is 0.8 to 1.3.
- 4,000 lists made it faster above 0.95: 0.9845 in 5.6 ms against 0.9895 in 8.8 to 9.0.
- calipers was faster at every recall, against every VectorChord index here: 4.4 to 7.8 times near
  0.99, 4.2 to 4.7 times near 0.97, 2.8 to 3.1 times near 0.94.
- If VectorChord's reads were 1.5 times faster in the runs that used the option, no comparison in
  them would change sides (drift, churn, writes, 10M; see P100).

### Against a dedicated vector database: Qdrant 1.20.3 (pg_calipers 163ecbd)

**Read the first two sections below first.** They have the only runs with both systems within the same minute, compiled clients for both, and Qdrant in its normal mode. The sections after them are older, and two things about them matter:
- Their Python client for Qdrant uses 0.24 to 0.93 ms of CPU a query on the servers' cores, psycopg 0.08 to 0.27. So their latencies and queries a second favor calipers. Their server CPU favors calipers too, where a filter keeps
  the search short: Qdrant costs less a query the more queries wait, and its Python client cannot send them that fast. (The runs of P118 had compiled clients.)
- Until 2026-12-24 `lab/vec/qdrant.sh` ran Qdrant in its development mode, by our mistake. That did not make Qdrant slower: run in turn, the development mode cost 0.90 times the CPU of the production mode, and our own build of
  Qdrant cost the same as the binary of its Docker image (JOURNAL P158).

#### Side by side, version 0.4.0 (library 974c93d3, JOURNAL P161)

Run as in the next section (P158), after 0.4.0 cut calipers's cost under narrow filters, but on another host: an Intel Xeon at 2.30 GHz. "Ratio before" is the library of the next section, run on this same host some hours earlier. The index has the
int16 copy of the basis, the default of 0.4.0. Each cell is the median of 12 rounds and their range, calipers's first and then Qdrant's.

| Qdrant's setup, filter | recall | server CPU ms a query, 8 clients | ratio | ratio before (0.3.x) | one client's median, ms | queries a second, 8 clients |
|---|---|---|---|---|---|---|
| m 32, none | 0.986 / 0.982 | 0.79 (0.71 to 0.89) / 1.32 (1.09 to 1.50) | 0.59 (0.55 to 0.65) | not run | 0.89 (0.82 to 0.98) / 1.92 (1.63 to 2.05) | 3,742 (3,315 to 4,222) / 2,024 (1,774 to 2,617) |
| m 32, none | 0.995 / 0.992 | 1.03 (0.96 to 1.11) / 2.36 (2.13 to 2.54) | 0.45 (0.42 to 0.46) | not run | 1.09 (0.93 to 1.16) / 2.94 (2.64 to 3.12) | 2,855 (2,610 to 3,071) / 1,148 (1,043 to 1,316) |
| m 32, none | 0.995 / 0.995 | 1.03 (0.96 to 1.11) / 4.42 (4.25 to 4.93) | 0.23 (0.22 to 0.25) | not run | 1.09 (0.93 to 1.16) / 5.05 (4.64 to 5.24) | 2,855 (2,610 to 3,071) / 620 (563 to 652) |
| m 32, 1 in 100 | 0.995 / 0.992 | 0.81 (0.76 to 0.89) / 0.87 (0.76 to 0.97) | 0.93 (0.90 to 1.00) | not run | 0.95 (0.81 to 1.01) / 1.52 (1.33 to 1.76) | 3,602 (3,297 to 3,851) / 3,083 (2,611 to 3,668) |
| m 32, 1 in 100 | 1.000 / 0.996 | 0.77 (0.74 to 0.84) / 1.36 (1.19 to 1.59) | 0.56 (0.54 to 0.59) | not run | 0.89 (0.77 to 0.99) / 2.11 (1.77 to 2.50) | 3,836 (3,405 to 3,956) / 1,956 (1,635 to 2,356) |
| tenants, 1 in 100 | 0.975 / 0.984 | 0.63 (0.60 to 0.74) / 0.48 (0.46 to 0.51) | 1.35 (1.29 to 1.38) | 1.72 (1.65 to 1.75) | 0.76 (0.66 to 0.88) / 0.93 (0.85 to 0.99) | 4,618 (4,039 to 4,918) / 5,496 (5,173 to 5,859) |
| tenants, 1 in 100 | 0.989 / 0.990 | 0.75 (0.69 to 0.86) / 0.66 (0.61 to 0.69) | 1.15 (1.11 to 1.18) | 1.39 (1.35 to 1.41) | 0.85 (0.79 to 0.92) / 1.10 (1.00 to 1.12) | 3,869 (3,399 to 4,283) / 4,008 (3,755 to 4,353) |
| tenants, 1 in 100 | 0.995 / 0.994 | 0.80 (0.77 to 0.83) / 0.93 (0.90 to 0.95) | 0.86 (0.84 to 0.87) | 1.05 (1.03 to 1.09) | 0.91 (0.74 to 1.05) / 1.31 (1.23 to 1.42) | 3,664 (3,499 to 3,875) / 2,769 (2,723 to 2,939) |
| tenants, 1 in 1,000 | 1.000 / 1.000 | 0.27 (0.24 to 0.30) / 0.24 (0.21 to 0.26) | 1.10 (1.06 to 1.15) | 1.85 (1.79 to 1.94) | 0.33 (0.27 to 0.38) / 0.54 (0.36 to 0.57) | 10,514 (9,605 to 11,364) / 11,452 (10,964 to 12,995) |
| tenants, 1 in 10,000 | 1.000 / 1.000 | 0.16 (0.15 to 0.18) / 0.18 (0.16 to 0.19) | 0.92 (0.87 to 0.99) | 1.61 (1.56 to 1.73) | 0.16 (0.15 to 0.18) / 0.46 (0.32 to 0.55) | 16,294 (15,050 to 17,789) / 15,261 (14,510 to 17,516) |

- *With a filter:* calipers's CPU is 0.92 times Qdrant's under 1 in 10,000 and 1.10 times under 1 in 1,000. Under 1 in 100, with Qdrant set up for tenants, it is 1.35 times near 0.98 (with calipers's recall the lower one), 1.15 times near 0.99
  and 0.86 times near 0.994. One client waits 18% to 66% less with calipers.
- *With no filter:* calipers costs less in every row here. On P158's host the two were even near 0.98. The old library was not run without a filter on this host.
- One data set, one machine, and `LIMIT 10`.

#### Side by side, with compiled clients (pg_calipers library f552b506, JOURNAL P158)

Both servers were up, on cores 0 to 2, with the clients on core 3 (C with libpq; Rust with Qdrant's gRPC crate). Each of 12 rounds ran every setting of both once, in an order that turns, because this shared machine changes its
speed within minutes. Cohere 1M, 500 queries, LIMIT 10; an Intel Ice Lake processor at 2.60 GHz. Qdrant 1.20.3 in production mode, int8 with rescoring: "m 32" is one graph over all rows with `ef_construct` 256, "tenants" is its
multitenancy setup (a keyword index with `is_tenant`, a graph per tenant). calipers keeps the vectors in TOAST. Each cell is the median of the rounds and, in brackets, their range, calipers's first and then Qdrant's. The ratio is
calipers's CPU over Qdrant's in the same round, with the middle half of the rounds.

| Qdrant's setup, filter | recall | server CPU ms a query, 8 clients | ratio | one client's median, ms | queries a second, 8 clients |
|---|---|---|---|---|---|
| m 32, none | 0.986 / 0.979 | 1.19 (1.03 to 1.37) / 1.16 (0.96 to 1.22) | 1.01 (0.99 to 1.12) | 1.15 (1.05 to 1.22) / 1.61 (1.28 to 2.06) | 2,460 (2,164 to 2,801) / 2,238 (2,149 to 2,733) |
| m 32, none | 0.995 / 0.990 | 1.43 (1.32 to 1.78) / 1.92 (1.80 to 2.06) | 0.74 (0.72 to 0.84) | 1.61 (1.35 to 1.81) / 2.54 (2.10 to 2.82) | 2,062 (1,647 to 2,217) / 1,371 (1,261 to 1,488) |
| m 32, none | 0.995 / 0.993 | 1.43 (1.32 to 1.78) / 3.52 (3.17 to 3.81) | 0.42 (0.39 to 0.44) | 1.61 (1.35 to 1.81) / 4.15 (3.84 to 4.54) | 2,062 (1,647 to 2,217) / 754 (703 to 837) |
| m 32, 1 in 100 | 0.995 / 0.990 | 1.29 (1.20 to 1.78) / 0.85 (0.74 to 0.95) | 1.58 (1.52 to 1.76) | 1.36 (1.18 to 1.65) / 1.37 (1.18 to 1.68) | 2,283 (1,627 to 2,465) / 3,107 (2,727 to 3,611) |
| m 32, 1 in 100 | 1.000 / 0.994 | 1.57 (1.32 to 2.16) / 1.31 (1.19 to 1.66) | 1.20 (1.13 to 1.33) | 1.29 (1.15 to 1.57) / 2.09 (1.75 to 2.28) | 1,864 (1,379 to 2,199) / 2,018 (1,540 to 2,183) |
| tenants, 1 in 100 | 0.975 / 0.982 | 1.24 (1.04 to 1.42) / 0.48 (0.45 to 0.54) | 2.52 (2.33 to 2.72) | 1.09 (1.03 to 1.20) / 0.97 (0.87 to 1.08) | 2,398 (2,078 to 2,827) / 5,566 (4,956 to 6,057) |
| tenants, 1 in 100 | 0.989 / 0.989 | 1.45 (1.26 to 1.66) / 0.69 (0.63 to 0.85) | 2.05 (1.97 to 2.25) | 1.23 (1.17 to 1.45) / 1.17 (1.02 to 1.43) | 2,036 (1,773 to 2,353) / 3,808 (3,008 to 4,231) |
| tenants, 1 in 100 | 0.995 / 0.993 | 1.48 (1.30 to 1.74) / 0.99 (0.94 to 1.12) | 1.42 (1.36 to 1.63) | 1.35 (1.25 to 1.64) / 1.75 (1.51 to 1.98) | 2,016 (1,685 to 2,262) / 2,610 (2,317 to 2,810) |
| tenants, 1 in 1,000 | 1.000 / 1.000 | 0.57 (0.48 to 0.72) / 0.27 (0.25 to 0.33) | 2.14 (1.97 to 2.22) | 0.60 (0.57 to 0.67) / 0.65 (0.48 to 0.91) | 5,154 (4,031 to 6,095) / 10,329 (8,286 to 11,100) |
| tenants, 1 in 10,000 | 1.000 / 1.000 | 0.42 (0.38 to 0.45) / 0.25 (0.21 to 0.28) | 1.67 (1.57 to 1.80) | 0.41 (0.38 to 0.49) / 0.73 (0.62 to 0.79) | 6,930 (6,536 to 7,421) / 11,172 (9,988 to 12,438) |

- *No filter:* the same server CPU near 0.98, 26% less with calipers near 0.99, 2.4 times less against Qdrant's 0.993. One client waits 30% to 62% less.
- *With a filter:* Qdrant costs less in every row, and up to 60% less. It gives more queries a second in every row. One client waits less with calipers under 1 in 10,000 and under 1 in 100 from 0.993 up; the two are within 10% in
  the other rows.
- On an earlier host (P118, compiled clients, in blocks), calipers cost the same as here without a filter and Qdrant 1.5 times as much. So how far calipers leads depends on the machine.

#### The first runs (pg_calipers 163ecbd, JOURNAL P87)

Qdrant 1.20.3, built from its release tag with its release profile, on the same machine, rows and
500 queries as calipers (Cohere 1M, 768 d, cosine, LIMIT 10, 4 cores; JOURNAL P87). Qdrant used its
defaults for the graph (m 16, ef_construct 100), a payload index for the filter column, and two
of its documented settings: its default of 4 segments (for latency) and one merged segment (its
setting for throughput), each with float32 vectors and with int8 scalar quantization and
rescoring (its setting for speed). The table gives Qdrant's fastest setting near each recall.
"CPU" is the server's CPU a query with 8 clients (each Postgres backend; every Qdrant thread).
Our Python gRPC client costs Qdrant's runs 0.24 to
0.74 ms of CPU a query on the same 4 cores, psycopg 0.08 to 0.12 ms.

| | calipers | Qdrant, fastest setting |
|---|---|---|
| ~0.97, no filter | 0.9696: 0.81 ms, 4,122 queries/s, CPU 0.76 ms | 0.9712 (int8, 4 segments): 1.12 ms, 2,288, CPU 1.26 ms |
| ~0.98 | 0.9860: 0.97 ms, 3,869, CPU 0.84 ms | 0.9814 (int8, 1 segment): 1.91 ms, 2,250, CPU 1.17 ms |
| ~0.99 | 0.9948: 0.97 ms, 3,542, CPU 0.96 ms | 0.9898 (int8, 1 segment): 2.16 ms, 1,551, CPU 1.98 ms |
| ~0.995 | 0.9948 (as above) | 0.9956 (int8, 1 segment): 4.46 ms, 1,095, CPU 2.98 ms |
| exact | 15.9 ms (20.9 to 30.0 ms on the builds of 2026-12-13) | 104 ms (int8, 4 segments) to 316 ms (one segment) |
| build / index 1M | 48 to 150 s (`CREATE INDEX` on a loaded table) | 392 s (int8, 4 segments) to 1,419 s (float32, 1 segment), the sending of the rows included |

Without a filter, from about 0.98 recall up, calipers costs 1.4 to 3.1 times less CPU a query than
Qdrant's fastest setting, and 13 times less than Qdrant's defaults with float32 near 0.995
(12.5 ms). Near 0.96 the two cost the same, and below 0.9 Qdrant int8 costs less (0.33 ms at
0.821, against 0.56 ms at 0.862). For filters, see the rerun below.
With its default 4 segments, Qdrant searches the segments of one query at once, so a lone query
can use more than one core; under load the CPU a query is what counts. Both servers held a few GB
in memory: Qdrant 3.4 to 7.0 GB resident, calipers an 810 MB cache file and a 4.2 GB table read
through 4 GB of shared buffers.

Not measured here: Qdrant's distributed mode, its updates under load, other data sets and sizes,
and more cores. Later runs tried a larger graph (m 32, `ef_construct` 256; JOURNAL P106) and
vectors on disk with binary quantization under a memory limit (JOURNAL P123; see the objection
"It needs its whole index in memory"). Qdrant was built here from source and linked with lld, not taken from its
release, which the proxy did not serve.

#### Under filters, rerun after the machine restarted (pg_calipers ddf301d and 1a8a10c, JOURNAL P88 and P89)

In the first run (pg_calipers 163ecbd), Qdrant won under a filter that keeps one row in 100: 0.9926
recall at 0.75 ms of server CPU, against calipers's 0.9946 at 1.22 ms. Since then, under such a filter,
the kernel reads the kept rows' first level instead of whole lists (calipers 092b5a6), and it passes
over empty words of the kept-row bitset (calipers 5f8ff3b). The VM then restarted on a new host kernel
and has been slower since, so we ran both again on the same side of the restart: Qdrant int8 in one
indexed segment (`default_segment_number` 2, which Qdrant counts as 2 segments, one of them empty;
its fastest setting under the filter in the first run), 500 queries, 8 clients, each filter
twice. Each cell gives the recall, the server CPU a query with 8 clients, one client's latency and the
queries a second from 8 clients:

| filter | calipers | Qdrant, nearest recall |
|---|---|---|
| 1 in 10,000 | 1.0 (exact): CPU 0.365 ms, 0.45 to 0.48 ms, 6,802 to 7,479 | 1.0 (ef 128, oversampling 2): CPU 0.31 to 0.32 ms, 0.81 ms, 4,586 to 5,015 |
| 1 in 1,000 | 1.0 (exact): CPU 0.53 to 0.55 ms, 0.64 to 0.68 ms, 5,101 to 5,432 | 0.9998 (ef 128, oversampling 2): CPU 0.45 to 0.51 ms, 1.07 to 1.09 ms, 3,347 to 3,968 |
| 1 in 100, ~0.98 | 0.9748 (2,048 lists): CPU 0.837 to 0.838 ms, 0.96 to 0.99 ms, 3,863 | 0.9800 (ef 64, oversampling 2): CPU 0.71 to 0.78 ms, 1.35 to 1.52 ms, 2,713 to 2,844 |
| 1 in 100, ~0.99 | 0.9946 (4,096 lists): CPU 0.968 ms, 1.13 ms, 3,480 to 3,511 | 0.9924 (ef 128, oversampling 2): CPU 1.02 to 1.04 ms, 1.78 to 1.85 ms, 2,256 to 2,327 |
| 1 in 100, ~0.996 and up | 1.0 (exact): CPU 1.27 ms, 1.38 to 1.44 ms, 2,645 to 2,687 | 0.9964 (ef 256, oversampling 2): CPU 1.45 to 1.58 ms, 2.39 to 2.60 ms, 1,612 to 1,864 |

calipers's rows under 1 in 100 are from pg_calipers 1a8a10c (JOURNAL P89), which keeps the kernel's search
buffers from query to query: the build before it, ddf301d, made them anew for each query, and the
system faulted their pages in again (35 to 52 page faults a query). Run in turn with ddf301d, it used
8% to 13% less server CPU under 1 in 100 (at 2,048 lists 0.84 ms against 0.93 to 1.00; at 4,096
lists 0.97 against 1.07 to 1.08), and the same under 1 in 10,000 and with no filter. Qdrant's rows are
from P88's run, not run in turn with these. Qdrant's rows under 1 in 100 are with the two payload
fields of the first run. With all four filter
fields indexed, as the Postgres table has them, Qdrant's search under 1 in 100 cost more: 0.9896 at
1.35 ms of CPU. Under 1 in 1,000 and 1 in 10,000, Qdrant scans the kept points through its payload
index (they are below its full-scan threshold), and it needs rescoring with the float vectors for full
recall: without it, its int8 scores give 0.93 and 0.95. calipers gives 1.0 there at every setting.
Qdrant's ACORN option under 1 in 100 used 8 to 30 ms of CPU a query and gave 0.91.

So, on server CPU at the same recall, with the vectors in TOAST (pgvector's default), Qdrant still
costs less up to a recall of about 0.99. In the table above (pg_calipers ddf301d under 1 in 10,000 and
1 in 1,000; 1a8a10c under 1 in 100, not run in turn with Qdrant), it cost 13% less under 1 in 10,000,
5% to 15% under 1 in 1,000, and 7% to 15% under 1 in 100 near 0.98. pg_calipers 2512a00 reads each
returned vector once, and in a new run in turn (JOURNAL P91) the gap under the two selective filters
is within the spread between runs: medians of 0.347 against 0.364 ms under 1 in 10,000 and 0.527
against 0.549 ms under 1 in 1,000, all at recall 1.0. Under 1 in 100 near 0.98, Qdrant still costs
14% to 17% less (0.9812 at 0.80 to 0.85 ms, against 0.9830 at 0.93 to 1.03), the largest gap left.
Under 1 in 100 near 0.99 and above, calipers costs less: 0.9946 at 1.04 to 1.05 ms against Qdrant's
0.9922 at 1.10 to 1.27, and 0.9952 at 1.68 to 1.83. In that run one client waited less with
calipers under every filter, and 8 clients got 31% to 98% more queries a second under 1 in 10,000 and
1 in 1,000 (at recall 1.0) and 14% to 49% more under 1 in 100 near 0.98. Much of that is the client,
not the server: the clients run on the server's 4 cores, Qdrant's Python gRPC client used 0.34 to
0.93 ms of CPU a query against psycopg's 0.12 to 0.27, and up to 0.7 of the 4 cores stayed idle in
Qdrant's runs, none in calipers's. We did not test a compiled Qdrant client. Qdrant's exact search under 1 in 100 with one segment took 3.5 to 3.7
ms for one client, against calipers's 1.66; with 4 segments, before the restart, it took 1.63 ms, and we
did not run that again.

In a profile of one backend under 1 in 10,000 (before 5f8ff3b), the check of the shared rotation
basis took 12.7% of the search, and Postgres's executor, its buffer pins and the TOAST recheck 37%.
The basis check read 1.5 MB a query. A private copy in each backend would remove it, but cost 64
clients 11% to 17% of their throughput in an earlier test (JOURNAL P65). Since pg_calipers c2bc9ce
(JOURNAL P144), a backend locks the basis's pages in memory (`mlock`, no copy) and checks the basis once;
its later searches skip that check. Under 1 in 10,000, one backend then used 199 µs of server CPU a
query, about the same as an index without read checks (203 µs). The blocks before the change gave 251 µs, but
the index without read checks, which the change does not touch, also ran slower in them (243 µs). So the
change itself took about 12 µs (5%), not the 50 µs that this report first gave (JOURNAL P148).

#### Qdrant set up for multitenancy, in turn with calipers (pg_calipers library 5c9e81a4, JOURNAL P99)

A review held that the runs above did not set Qdrant up as its multitenancy guide says. So we ran
it so: a keyword payload index on the tenant field with `is_tenant = true`, a graph per tenant
(`payload_m` 16) and none over all points (`m` 0), int8 in 2 segments, one collection a filter;
calipers on the same table in TOAST; 500 queries, each system twice in ABBA order.

| filter | Qdrant (tenant setup) | calipers |
|---|---|---|
| 1 in 10,000 | 1.0: CPU 0.33 to 0.37 ms, 1.03 to 1.22 ms, 4,075 to 4,692 q/s | 1.0: CPU 0.35 to 0.41 ms, 0.51 to 0.62 ms, 6,258 to 7,328 q/s |
| 1 in 1,000 | 0.9998: CPU 0.38 to 0.48 ms, 1.18 to 1.38 ms, 3,208 to 4,310 q/s | 1.0: CPU 0.55 to 0.73 ms, 0.86 to 1.03 ms, 4,206 to 5,426 q/s |
| 1 in 100, ~0.983 | 0.9822: CPU 0.66 to 0.69 ms, 1.63 to 1.74 ms, 2,666 to 2,987 q/s | 0.9830: CPU 0.91 ms, 1.21 to 1.26 ms, 3,651 to 3,688 q/s |
| 1 in 100, ~0.99 | 0.9902: CPU 0.79 to 0.84 ms, 1.71 to 1.73 ms, 2,450 to 2,495 q/s | 0.9888: CPU 0.91 to 0.97 ms, 1.35 to 1.39 ms, 3,412 to 3,566 q/s |
| 1 in 100, ~0.993 and up | 0.9926: CPU 1.14 to 1.31 ms, 1.91 to 2.11 ms, 1,791 to 1,932 q/s | 0.9946: CPU 1.05 to 1.07 ms, 1.39 to 1.40 ms, 3,140 to 3,226 q/s |

This is Qdrant's best setup in our runs. It cut Qdrant's server CPU by about a fifth under 1 in
1,000 and under 1 in 100 near 0.98, and on server CPU it now beats calipers under 1 in 1,000 (about
30%) and under 1 in 100 up to about 0.99 (26% near 0.983, 13% near 0.99). calipers still answers one
client faster at every filter and serves more queries a second on this machine, where the clients
share the 4 cores: Qdrant's Python client used 0.35 to 0.48 ms of CPU a query, psycopg 0.12 to
0.16. A profile of calipers's backend (JOURNAL P99) put 15% to 20% of its CPU in read checks (the
basis's CRC, about 0.05 ms a query, and the rows'), 16% to 19% in the executor's exact distances
from TOAST, and 10% to 16% in sending the result. Qdrant's vector, quantization and graph code
holds no checksum check. The basis's CRC is now made once a backend, where the backend can lock the basis's
pages in memory (`mlock`; next section).

#### Qdrant's tenant setup on another host, with the basis checked once (library 9e0845da, JOURNAL P144)

P99 ran on an older host. We ran the same Qdrant setup on the next one (2.30 GHz, 2 MB of L2 cache a core) in turn with calipers on library
9e0845da (pg_calipers c2bc9ce), which checks the basis once a backend, and with a copy of the index
built without read checks. Vectors in TOAST; 500 queries, 8 clients; each filter: Qdrant, calipers,
calipers, Qdrant. Server CPU a query, the one-client median, and queries a second, as ranges over the
blocks. Qdrant's recall-1.0 rows are its 4 settings that reach 1.0 (`hnsw_ef` 64 to 512 with
`oversampling` 2.0; without it, 0.9262 and 0.9586 at every `hnsw_ef`).

| filter | Qdrant (tenant setup) | calipers | calipers, no read checks |
|---|---|---|---|
| 1 in 10,000 | 1.0: CPU 0.22 to 0.32 ms (median 0.274), 0.39 to 0.78 ms, 4,620 to 6,402 q/s | 1.0: CPU 0.27 to 0.28 ms, 0.28 to 0.30 ms, 8,194 to 8,595 q/s | 1.0: CPU 0.27 to 0.31 ms |
| 1 in 1,000 | 1.0: CPU 0.26 to 0.38 ms (median 0.305), 0.48 to 0.84 ms, 4,164 to 6,547 q/s | 1.0: CPU 0.39 to 0.45 ms (median 0.420), 0.37 to 0.58 ms, 6,363 to 6,964 q/s | 1.0: CPU 0.36 to 0.39 ms |
| 1 in 100, ~0.975 | 0.9790: CPU 0.50 to 0.58 ms, 0.99 to 1.11 ms, 3,240 to 4,059 q/s | 0.9748: CPU 0.57 to 0.68 ms, 0.60 to 0.61 ms, 4,587 to 5,443 q/s | 0.9748: CPU 0.63 to 0.70 ms |
| 1 in 100, ~0.989 | 0.9894: CPU 0.58 to 0.75 ms, 0.91 to 1.33 ms, 2,865 to 3,819 q/s | 0.9888: CPU 0.69 to 0.73 ms, 0.67 to 0.74 ms, 4,531 to 4,640 q/s | 0.9888: CPU 0.66 to 0.69 ms |
| 1 in 100, ~0.993 and up | 0.9932: CPU 0.81 to 0.92 ms, 1.14 to 1.38 ms, 2,607 to 2,884 q/s | 0.9946: CPU 0.74 to 0.78 ms, 0.73 to 0.82 ms, 4,013 to 4,129 q/s | 0.9946: CPU 0.68 to 0.80 ms |

On server CPU, the two are now even under 1 in 10,000 and under 1 in 100 near 0.989, and calipers
costs less from 0.993 up (13% at the midpoints, with higher recall). Qdrant still costs less under
1 in 1,000 (27% in the medians: 0.305 against 0.420 ms) and under 1 in 100 near 0.98 (13% at the
midpoints, with higher recall). Without read checks calipers costs 0.36 to 0.39 ms under 1 in 1,000,
so the rows' checks are not the whole gap. Approximate settings do not help there: under a filter
this sparse the kernel reads every list that holds a kept row (`calipers.recall` 0.99 and
`calipers.probes` 2,048 to 8,192 gave 1.0 at 0.41 to 0.46 ms). A profile under 1 in 1,000 puts 49%
of the backend's CPU in the kernel's search (13.7% the rotation by the basis, which reads 1.5 MB a
query), 19.7% in the executor's exact distances from TOAST, and 8.5% in the loopback send; P90's
in-row storage removes the TOAST part, but there was no disk here to run it again. One client
waits less with calipers under 1 in 10,000 and 1 in 100, and 8 clients get more queries a second there. Under 1
in 1,000 the ranges overlap (0.37 to 0.58 ms against 0.48 to 0.84; 6,363 to 6,964 against 4,164 to 6,547).
Each range is over two or three blocks, so differences under about 30% are not certain. Qdrant's
Python client used 0.23 to 0.41 ms of CPU a query on the same cores, psycopg 0.07 to 0.13.

#### Qdrant with a larger graph, in turn with calipers (library bdf461ec, JOURNAL P106)

A review held that teams who run Qdrant raise its graph above the defaults (m 16, `ef_construct`
100). So we built it at m 32 and `ef_construct` 256 (int8, 2 segments, the `m100` field indexed)
and ran it in turn with calipers on the same table in TOAST: Qdrant, calipers, calipers, Qdrant; 500
queries. Qdrant's rows use rescoring at oversampling 2.

| filter, recall | calipers | Qdrant, m 32, `ef_construct` 256 |
|---|---|---|
| none, ~0.98 | 0.9860: CPU 0.94 to 0.98 ms, 1.14 to 1.22 ms, 3,416 to 3,540 q/s | 0.9772: CPU 1.19 to 1.28 ms, 2.42 to 2.80 ms, 2,005 to 2,078 q/s |
| none, ~0.99 | 0.9948: CPU 1.15 to 1.21 ms, 1.43 to 1.45 ms, 2,865 to 3,047 q/s | 0.9910: CPU 1.91 to 2.01 ms, 3.33 to 3.66 ms, 1,411 to 1,512 q/s |
| none, ~0.995 | 0.9948, as above | 0.9954: CPU 3.30 to 3.59 ms, 5.01 to 5.74 ms, 908 to 1,002 q/s |
| 1 in 100, ~0.995 | 0.9946: CPU 1.00 to 1.04 ms, 1.21 to 1.25 ms, 3,197 to 3,315 q/s | 0.9952: CPU 0.99 to 1.00 ms, 1.90 to 1.93 ms, 2,365 to 2,377 q/s |
| 1 in 100, ~0.998 to 1.0 | 1.0000 (6,144 and 8,192 lists; P109, not in turn): CPU 1.20 to 1.24 ms, 1.43 to 1.48 ms, 2,678 to 2,928 q/s | 0.9978: CPU 1.43 to 1.50 ms, 2.39 to 2.50 ms, 1,709 to 1,870 q/s |
| 1 in 100, exact | 1.0000 (P109): CPU 1.40 to 1.42 ms, 1.68 to 1.75 ms, 2,435 to 2,444 q/s | 0.9998: 3.93 to 4.10 ms (one client) |

The larger graph cut Qdrant's CPU near 0.995 with no filter by about a fifth against its default
graph (P90), and calipers's lead there fell from 3.3 to 4.2 times to 2.7 to 3.1 times. Under 1 in
100 near 0.995 the two now cost the same server CPU (Qdrant 1% to 5% less), and Qdrant reached
0.9978. The next night, on the same index and library but not in turn with Qdrant (its collection
was gone; JOURNAL P109), calipers found 1.0000 under 1 in 100 at 1.20 to 1.24 ms of CPU: 14% to 20%
less than Qdrant's 0.9978, at higher recall. Near 0.85 with no filter, the two cost the same. Without
rescoring, Qdrant's int8 scores stopped at 0.92 with no filter and 0.91 under 1 in 100 at every
`ef`. Qdrant took 19 minutes from the first row sent to a ready index (calipers: 48 to 150 s for `CREATE INDEX` on a
loaded table: the two clocks start at different points) and held 11.7 GB resident
after the load (7.0 GB after the runs; its storage was on tmpfs, whose pages count as resident once
mapped, so we do not compare memory more closely: JOURNAL P106). calipers's lead in latency and queries a second on this machine again comes partly
from the client: Qdrant's Python client used 0.39 to 0.73 ms of CPU a query, psycopg 0.12 to 0.17.

#### With the vectors kept in the row, in turn with Qdrant (pg_calipers 1a8a10c, JOURNAL P90)

Under a filter, the index returns 10 rows, and for each one Postgres computes `embedding <=> $1`
again. pgvector's `vector` type keeps a 768-d vector (3,076 bytes) out of line, in the table's TOAST
relation, so each returned row costs a TOAST index lookup and a TOAST page: about 5 buffers a row.
One backend read 10 random rows with their distances in 0.115 to 0.190 ms of CPU, against 0.035 to
0.040 ms for their ids only. This cost is Postgres's, not the index's: HNSW and VectorChord pay it
too. Their scans give exact distances, but the plan keeps the ORDER BY expression as a hidden
column, and the scan computes it from the table row for each row it returns (EXPLAIN VERBOSE lists
`(embedding <=> ...)` in the scan's output). calipers paid it about twice: the executor also reads
each row calipers hands out, to put the rows in order (on 20,000 rows, 2.7 times the TOAST pages of
HNSW or VectorChord for the same rows returned; JOURNAL P90). pg_calipers 2512a00 reads it once: where
the plan is a LIMIT straight over a calipers scan and nothing visible reads the hidden column, its
planner hook puts a null there, as the executor has the distance already (`calipers.skip_unread_distance`,
on by default; JOURNAL P91). With the vectors in TOAST, on and off in turn over ten settings, twice,
server CPU fell about 5% overall (the mean ratio of on to off over the ten settings was 0.954 and
0.955 in the two passes, and the setting was lower in 16 of 20 cells): about 0.02 to 0.03 ms a query
under 1 in 1,000 and 1 in 10,000. Under 1 in 100 it fell 0.5% to 4%, within the spread between the
passes (up to 0.09 ms in one cell). Recall did not change.

A column setting removes it: `ALTER TABLE items ALTER COLUMN embedding SET STORAGE PLAIN`, before the
rows are written. `pgbench.py --storage plain` copies a table with that setting (33 s for Cohere
1M, in one transaction under `wal_level = minimal`, which writes no WAL for it; a server that
replicates also writes the table to its WAL, which we did not time). The setting applies to rows
written after it: rows already in TOAST stay there until the table is copied or rewritten. On pg_calipers 1a8a10c, which still read each returned vector twice, we ran the same calipers index
on the copy and on the table in TOAST, in turn, each twice. Server CPU a query with 8 clients:

| filter, setting (recall) | vectors in TOAST | in the row | change |
|---|---|---|---|
| 1 in 10,000, every setting (1.0) | 0.367 to 0.405 ms | 0.265 to 0.295 ms | 26% to 29% less |
| 1 in 1,000, every setting (1.0) | 0.515 to 0.555 ms | 0.407 to 0.445 ms | 18% to 23% less |
| 1 in 100, 2,048 lists (0.9748) | 0.828 to 0.865 ms | 0.695 to 0.718 ms | 17% less |
| 1 in 100, 4,096 lists (0.9946) | 1.005 to 1.020 ms | 0.868 to 0.882 ms | 14% less |
| none, 256 lists (0.9696) | 0.840 to 0.890 ms | 0.685 to 0.728 ms | 18% less |
| none, 1,024 lists (0.9948) | 1.110 to 1.177 ms | 1.085 to 1.095 ms | 5% less |
| none, exact (1.0) | 15.2 to 16.5 ms | 15.8 to 16.0 ms | the same |

Recall does not change: the index and the queries are the same. The setting is a trade. A scan that
reads no vector now reads the vectors too: a count over the table took 526 to 532 ms, against 22 to
30. An update of another column writes the vector again: 3,966 WAL bytes a row against 901. A row
must fit in a page, so the setting holds a `vector` of up to about 2,000 dimensions or a `halfvec` of
up to about 4,000. The disk use does not grow (3,906 MB against 4,000 without indexes). A table whose
other columns are scanned or updated often can keep its vectors, and the columns that searches filter
on, in a table of their own, joined by id.

(This run had Qdrant in its development mode, and it was not run again: see JOURNAL P158.) Then we ran Qdrant
again, in turn with calipers on the in-row table: Qdrant 1.20.3 with int8 in 2
segments (one of them indexed and one empty: the setting P87 calls one segment, its fastest in P87
and P88), then calipers, then calipers, then Qdrant; 500 queries, 8
clients. For 1 in 1,000 and 1 in 10,000, Qdrant indexed all four filter fields; for 1 in 100 and no
filter, only m100 and m10 (its best setting there in P88). Qdrant stayed up while calipers ran, and its
CPU time did not move. The collection for 1 in 1,000 and 1 in 10,000 reported an optimizer error at
its load (status red: not enough disk for an optimization, 8.41 GiB needed, 8.23 GiB free), with all
1M points indexed in 2 segments as in the other loads; we did not see it at the time. Its CPU under
those filters was not above that of a clean load run in turn later (JOURNAL P91: 0.322 to 0.387 and
0.508 to 0.590 ms), but this in-row run was not repeated with a clean load. Server CPU a query, one client's latency and queries a second from 8 clients;
each range covers the two runs:

| filter, recall | calipers, vectors in the row | Qdrant 1.20.3, int8, 2 segments |
|---|---|---|
| 1 in 10,000, 1.0 | 1.0 (every setting): CPU 0.265 to 0.295 ms; one client 0.36 to 0.42 ms; 7,781 to 9,649 q/s | 1.0 (ef 64 to 512, oversampling 2): CPU 0.305 to 0.350 ms; 0.80 to 1.17 ms; 4,419 to 5,119 q/s |
| 1 in 1,000, 1.0 | 1.0 (every setting): CPU 0.415 to 0.490 ms; 0.53 to 0.58 ms; 5,396 to 6,750 q/s | 1.0 (ef 64 to 512, oversampling 2): CPU 0.472 to 0.513 ms; 0.97 to 1.21 ms; 3,639 to 3,958 q/s |
| 1 in 100, lowest | 0.9320 (1,024 lists): CPU 0.655 to 0.700 ms; 0.82 to 0.85 ms; 4,429 to 4,929 q/s | 0.8268 (ef 16): CPU 0.570 to 0.585 ms; 1.36 to 1.46 ms; 3,294 to 3,334 q/s |
| 1 in 100, ~0.985 | 0.9830 (2,560 lists): CPU 0.833 to 0.835 ms; 1.02 to 1.06 ms; 3,823 to 3,932 q/s | 0.9854 (ef 64, oversampling 2): CPU 0.832 to 0.928 ms; 1.87 to 2.18 ms; 2,294 to 2,553 q/s |
| 1 in 100, ~0.995 | 0.9946 (4,096 lists): CPU 0.910 to 0.983 ms; 1.12 to 1.14 ms; 3,429 to 3,650 q/s | 0.9960 (ef 128, oversampling 2): CPU 1.150 to 1.265 ms; 2.42 to 2.45 ms; 1,940 to 1,989 q/s |
| none, ~0.86 | 0.8620 (32 lists): CPU 0.587 to 0.613 ms; 0.68 to 0.70 ms; 4,679 to 4,946 q/s | 0.8700 (ef 32): CPU 0.758 to 0.770 ms; 1.62 to 1.82 ms; 2,621 to 2,719 q/s; 0.8086 (ef 16): 0.558 to 0.630 ms |
| none, ~0.97 | 0.9696 (256 lists): CPU 0.848 to 0.865 ms; 0.87 to 0.88 ms; 3,712 to 3,731 q/s | 0.9656 (ef 64, oversampling 2): CPU 0.910 to 0.988 ms; 2.02 to 2.25 ms; 2,351 to 2,375 q/s |
| none, ~0.985 | 0.9860 (512 lists): CPU 0.912 to 1.005 ms; 1.06 to 1.08 ms; 3,275 to 3,555 q/s | 0.9844 (ef 128, oversampling 2): CPU 1.378 to 1.400 ms; 2.52 to 2.63 ms; 1,770 to 1,911 q/s |
| none, ~0.995 | 0.9948 (1,024 lists): CPU 1.098 to 1.305 ms; 1.45 to 1.47 ms; 2,566 to 3,068 q/s | 0.9958 (ef 512, oversampling 2): CPU 4.267 to 4.652 ms; 6.46 to 6.77 ms; 681 to 754 q/s (0.9920 at ef 256: 2.155 to 2.600 ms) |
| none, exact | 1.0: CPU 18.7 to 18.9 ms; 24.2 to 26.0 ms; 202 to 207 q/s | 1.0: 329 to 339 ms (one client) |

On server CPU at the same recall, with the vectors in the row:

- Under 1 in 10,000, calipers costs 15% less than Qdrant (means 0.279 against 0.327 ms, both at 1.0;
  the ranges do not overlap). Under 1 in 1,000, 8% less (0.443 against 0.483 ms; the ranges overlap).
- Under 1 in 100, the two are even near 0.985, and calipers costs 15% to 28% less near 0.995.
- Under 1 in 100 below about 0.93, Qdrant costs less: 0.8268 at 0.570 to 0.585 ms, and the lowest
  calipers setting in this run gave 0.9320 at 0.655 to 0.700. (In the run against TOAST, an hour
  before, 512 lists gave 0.8550 at 0.565 to 0.593 ms; that run was not in turn with Qdrant.)
- With no filter, calipers costs less at every recall from 0.86: 5% to 14% less near 0.97, 27% to 35%
  near 0.985, and near 0.995 1.7 to 2.4 times less than Qdrant at 0.9920 (3.3 to 4.2 times less than
  at 0.9958, a higher recall than calipers's 0.9948).
- One client waits 37% to 78% less with calipers, and 8 clients get 33% to 350% more queries a second.
  Much of that comes from the client: under 1 in 100 near 0.985, where server CPU was even, calipers
  still served 50% to 71% more queries a second.

calipers's CPU in these runs was 5% to 20% above its in-row CPU in the TOAST comparison an hour before
(at 2,048 lists under 1 in 100, 0.765 to 0.808 ms against 0.695 to 0.718). The rows above are as
measured, not corrected. Each Qdrant load builds a new graph, so its recall at a setting differs from
load to load (0.9854 at ef 64 with oversampling 2, against 0.9800 in P88).

### Multi-vector search (MaxSim, as ColBERT scores): synthetic, 25,000 documents (pg_calipers f859e69, JOURNAL P143)

pg_calipers now orders rows by a MaxSim score over a set of query vectors. `doc <<=>> query` (cosine) and
`doc <<->> query` (L2) take a `vector[]` or `halfvec[]` on each side and give the sum, over the query's
vectors, of each one's distance to its nearest member of `doc`. For vectors of unit length, `<<=>>` is the
number of query vectors less ColBERT's MaxSim score; `calipers_maxsim(doc, query)` gives the score itself. The
scan runs one ordered scan of the same index for each query vector and scores each row it meets, as the
operator does (Fagin's threshold algorithm). With every list searched, the rows come out in the operator's
exact order; `calipers.probes` sets the lists each stream searches. `calipers.recall` has no effect on these
scans (an index of sets has no recall table), so a user must pick `calipers.probes`. once.py X81 checks 240
queries against a sequential scan on Postgres 18.7 and 17.12 (0 differences).

Hugging Face is not reachable from this machine, so the corpus is synthetic (`lab/vec/maxsim_data.py`, from
GloVe word vectors projected to 128 d): 25,000 documents of 12 to 52 token vectors (805,130 in all), 400
topics, stopword-like tokens drawn by Zipf rank, unit length, stored as `halfvec`; 500 queries of 32 tokens.
Results on real ColBERT vectors may differ. (Qdrant ran in its development mode here, and this was not run again: JOURNAL P158.)
Postgres 18.7 (shared_buffers 4 GB) and Qdrant 1.20.3 (one
float16 multivector with `MAX_SIM`, HNSW m 16, ef_construct 100, storage in `/dev/shm`, gRPC) on the same 4
cores; 100 queries, LIMIT 10, one client, then 4 clients (`lab/vec/maxsim.py`).

| Engine and setting | Recall@10 | Median ms | p99 ms | q/s, 4 clients | Server CPU ms a query, 4 clients |
|---|---|---|---|---|---|
| pg_calipers (3,000 lists), `calipers.probes` 1 | 0.984 | 13.3 | 108 | 218 | 17.6 |
| pg_calipers, probes 2 | 0.996 | 16.5 | 140 | 180 | 21.4 |
| pg_calipers, probes 4 | 1.000 | 20.9 | 231 | 128 | 30.0 |
| pg_calipers, every list (exact; 3 queries) | 1.000 | 2,025 | | | |
| Qdrant, hnsw_ef 64 | 0.979 | 8.3 | 13.7 | 387 | 7.3 |
| Qdrant, hnsw_ef 128 | 0.987 | 12.4 | 21.5 | 272 | 11.6 |
| Qdrant, hnsw_ef 256 | 0.993 | 19.1 | 38.7 | 195 | 18.4 |
| Qdrant, hnsw_ef 512 | 0.997 | 33.6 | 67.9 | 114 | 32.7 |
| Qdrant, exact (20 queries) | 1.000 | 296 | 323 | | |
| VectorChord, probes 3, maxsim_refine 20 | 0.680 | 48.0 | 101 | | |
| VectorChord, probes 10, maxsim_refine 50 | 0.762 | 146 | 220 | | |
| VectorChord, probes 20, maxsim_refine 100 | 0.869 | 273 | 404 | | |
| VectorChord, probes 40, maxsim_refine 400 | 0.916 | 616 | 908 | | |

- Near 0.98 recall Qdrant is faster: 8.3 ms and 387 q/s at 0.979, against 13.3 ms and 218 q/s at 0.984. It
  uses 2.4 times less server CPU there (7.3 against 17.6 ms).
- At 0.99 and above the two are close: pg_calipers 0.996 at 16.5 ms, 180 q/s and 21.4 ms of CPU; Qdrant 0.993
  at 19.1 ms, 195 q/s and 18.4 ms, and 0.997 at 33.6 ms, 114 q/s and 32.7 ms. At probes 4 (20.9 ms) pg_calipers
  found every true row of these 100 queries. That is an approximate search: it gives no guarantee.
- pg_calipers's number of lists and two constants of its scan were chosen on 20 queries that are among these
  100. Qdrant ran its default graph, and no setting above `hnsw_ef` 512.
- *Exact against exact, Qdrant is faster with one client:* 296 ms, against 2,025 ms for pg_calipers's index.
  A sequential scan in Postgres takes 1,440 ms, or 371 ms with 3 parallel workers (JOURNAL P148). The planner
  prices the number of query vectors since P148 and takes the sequential scan from about 8 query vectors on.
  It takes the parallel one only if you give the table workers (`ALTER TABLE docs SET (parallel_workers = 3)`).
- Against VectorChord, the other Postgres extension with MaxSim, pg_calipers gives higher recall (0.996) in 1/3
  to 1/37 of the time of its four settings (recall 0.680 to 0.916). With `maxsim_refine` 0 (its default)
  VectorChord returned rows in no score order (recall 0.000).
- pg_calipers's tail is longer: p99 108 to 231 ms against Qdrant's 14 to 68 ms near the same recall. The slow
  queries have streams that read 600 rows or more, and each later search of a stream prepares four times as
  many rows. This is open.
- Sizes: pg_calipers 13 MB of pages and a 223 MB cache file, built in 18.2 s; VectorChord 305 MB in 28.6 s;
  Qdrant 312 MB of storage and 543 MB resident, 197 s until its index was ready.

Not tested: real ColBERT or ColPali vectors, more than 25,000 documents, Qdrant with a larger graph or
quantization, MaxSim under filters against the other engines, and writes during the benchmark.

### Many connections: `lab/vec/conns.py` (pg_calipers 80bd2ee)

The objection: an application keeps a pool of hundreds of connections, and an index that keeps
data or memory in each backend may run the server out of memory or slow down. Postgres's
`pgbench` (`-M prepared`, 4 threads) held 8, 64 and 256 connections for 30 s each on Cohere 1M as
`halfvec` (one table with all three indexes, the others marked invalid for each run), each
connection sending one query after another. Each engine ran at its scorecard setting for about
0.95 recall; the recall column is what its queries found on this table. Queries a second, and p50
/ p99 in ms (journal P65):

| clients | calipers, `calipers.recall` 0.95 (found 0.971) | HNSW, `ef_search` 80 (0.968) | VectorChord, 40 probes (0.932) |
|---|---|---|---|
| 8 | 6,895; 1.08 / 2.83 | 1,272; 5.66 / 16.3 | 1,579; 4.71 / 11.7 |
| 64 | 6,185; 9.05 / 30.1 | 1,212; 46.8 / 175 | 1,306; 44.5 / 125 |
| 256 | 5,520; 30.8 / 128 | 893; 156 / 3,021 | 1,032; 195 / 756 |
| a backend's own memory, idle, after 1,000 queries | 6.7 MB | 6.5 MB | 24.3 MB |

A backend that has not searched holds 6.2 MB. No transaction failed. With 4 cores, the latencies
at 64 and 256 clients are mostly time in the run queue. calipers's index is one map of its cache
file for all backends: their proportional shares of mapped files summed to about 590 MB at 64 and
256 clients.

The first run, on the build before (542204fb0adf), lost 34% from 8 to 64 clients (4,621 queries a
second), where HNSW lost 5%. `perf` put the loss in one function: the rotation with each
backend's own 16-bit copy of the basis (`calipers.half_basis`), 0.8 MB at 768 dimensions. The
likely cause: with 16 backends a core, their copies do not stay in the processor's cache, where
the stored basis, shared by all backends, does. With the setting off and on in turn at 64 clients, off served 11% to 17% more.
pg_calipers 80bd2ee makes the setting `auto` by default: the copy only above 1,024 dimensions, where
it is 1.10 to 1.37 times faster. HNSW and VectorChord were measured on the build before; their
indexes did not change.

In turn on 80bd2ee, `auto` (no copy at 768 dimensions) and `on` (the copy, as before), 20 s each
in the order auto, on, on, auto, auto, on (queries a second):

| clients | auto | on | auto's lead in each pair of turns |
|---|---|---|---|
| 64 | 6,063, 6,783, 5,982 | 5,075, 5,589, 4,672 | 19%, 21%, 28% |
| 256 | 5,654, 5,464, 5,419 | 4,819, 4,910, 4,681 | 17%, 11%, 16% |

**Page tables** (pg_calipers 239a97b, JOURNAL P70). Each backend maps calipers's cache file, and the
kernel keeps a page-table entry for each page a process touches, which smaps does not count.
conns.py now reads VmPTE. In one run of all three engines in turn:

| clients | calipers q/s, largest backend's / all backends' page tables | HNSW | VectorChord |
|---|---|---|---|
| 8 | 7,676; 1.6 / 13 MB | 2,085; 4.3 / 35 MB | 2,523; 4.0 / 32 MB |
| 64 | 7,474; 1.6 / 104 MB | 1,971; 4.3 / 277 MB | 2,209; 4.0 / 257 MB |
| 256 | 6,577; 1.6 / 415 MB | 1,602; 4.3 / 447 MB | 1,733; 4.0 / 626 MB |

HNSW's and VectorChord's backends need page tables for what they touch of shared_buffers, so
calipers's mapped file costs less per backend than their indexes do. Recall: calipers 0.971, HNSW
0.968, VectorChord 0.932.

calipers now loses 10% from 8 to 64 clients (HNSW 5%) and 20% from 8 to 256 (HNSW 30%). Above 1,024
dimensions each backend still makes its own copy (3.8 MB at 1,536, 17 MB at 3,072); many
connections were not measured there.

**Unfolded rows** (pg_calipers edd9374, JOURNAL P122). A search reads every row that is not yet
folded into the cache. Each backend laid out its own copy of these rows, about 2 KB a row at 768
dimensions: up to 20 MB an index at the fold line of 1M rows, and 1.26 GB at 10M rows. In
`partwrites.py`, 64 connections each searched 100 partitions of about 2,400 unfolded rows, and the
kernel's OOM killer stopped the server. The node now lays out each block of unfolded rows once, in
a file that every backend maps; a backend keeps only the last 63 rows or fewer itself. In once.py
X25, 8 new backends that searched 9,000 unfolded rows grew 0.4 MB each, the same as over the index
folded (before the change, about 18 MB more each). The partition run has not yet been repeated on
this build. A filtered or unordered scan first checks a checksum over the rows' filter values:
0.3 ms at the fold line of 1M rows, 3.3 ms at 10M.

Before its first segment (fewer than 10,000 rows), an index keeps its rows as vectors, and each
backend reads its own copy: about 3 KB a row at 768 dimensions, up to about 30 MB an index. A
backend kept every index's copy until it ended, so one that searched 100 partitions created empty
could hold 3 GB. `calipers.delta_memory` (default 64 MB; pg_calipers b06025b, JOURNAL P124) now limits
what a backend keeps of the indexes it is not scanning. In once.py X28 (40 partitions of 2,000
rows), a backend that searched each partition grew by 231 MB with no limit, 65 MB at the default
and 18 MB at `'16MB'`, and answered exactly. A query over many partitions at once still holds each
one's rows while it runs (240 MB for those 40); after a LATERAL join over all 40, a backend at
`'16MB'` was 7 MB larger, and it had read each partition's rows once.

### OpenAI 500k, 1,536 d, x86 (pg_calipers 027445c)

VectorDBBench's OpenAI 500K: 500k rows of 1,536 dimensions, cosine, the vector column TOASTed
(the default). Each engine's index was built, swept and dropped in turn, all in one session on
the same machine (journal P43). 500 queries at LIMIT 10, 300 at LIMIT 100; median of three timed
passes. Every engine with an index ran with sequential scans off, and the harness checked each
plan (see "A fault in the harness" below). The machine had restarted on a slower host before
this session: these numbers are not comparable with the 1M scorecard above.

| recall | calipers | pgvector HNSW | VectorChord | PRISM | DiskANN |
|---|---|---|---|---|---|
| ~0.85 | 0.8592 in 1.10 ms | 0.8152 in 1.05 ms | 0.8504 in 0.99 ms | 0.8556 in 0.77 to 0.94 ms | 0.8822 in 4.52 ms |
| ~0.91 | 0.9158 in 1.12 ms | 0.8974 in 1.37 ms | 0.9108 in 1.27 ms | 0.9180 in 1.05 to 1.24 ms | |
| ~0.95 | 0.9528 in 1.10 ms | 0.9486 in 2.26 ms | 0.9484 in 1.84 ms | 0.9596 in 1.54 to 1.69 ms | 0.9406 in 6.86 ms |
| ~0.98 | 0.9790 in 1.26 ms | 0.9792 in 3.56 ms | 0.9714 in 3.49 ms | 0.9812 in 1.99 to 2.68 ms | 0.9732 in 9.32 ms |
| ~0.99 | 0.9914 in 1.53 ms | 0.9918 in 6.46 ms | 0.9924 in 12.0 ms | 0.9920 in 3.67 to 4.13 ms | 0.9904 in 16.6 ms |
| ~0.996 | 0.9964 in 1.90 ms | 0.9956 in 10.6 ms | | 0.9964 in 6.88 to 7.19 ms | 0.9964 in 23.9 ms |
| exact | 1.0000 in 24.6 ms | | | 1.0000 in 22.2 to 26.0 ms (all 640 lists) | |
| 8 clients, ~0.99 | 2,475 queries/s | 689 | 453 | 1,118 | 295 |
| build | 71 s | 532 s | 112 s | 76 s | 1,623 s |

A sequential scan takes 2.66 s. PRISM's ranges are two runs on the same index. DiskANN was not run
at LIMIT 100.

At LIMIT 100 (recall of the true 100 nearest):

| recall | calipers | HNSW | VectorChord | PRISM |
|---|---|---|---|---|
| ~0.75 | 0.7530 in 2.78 ms | | 0.7517 in 2.44 ms | 0.7451 in 4.15 ms |
| ~0.90 | 0.9045 in 3.47 ms | | 0.9005 in 3.22 ms | 0.9203 in 6.44 ms |
| ~0.95 | 0.9496 in 4.12 ms | 0.9632 in 6.95 ms | 0.9441 in 4.89 ms | 0.9633 in 7.60 ms |
| ~0.98 | 0.9778 in 4.36 ms | 0.9860 in 11.8 ms | 0.9715 in 7.84 ms | 0.9859 in 9.63 ms |
| ~0.99 | 0.9921 in 4.63 ms | 0.9952 in 21.7 ms | 0.9870 in 13.5 ms | 0.9953 in 12.9 ms |
| highest run | exact in 31.6 ms | 0.9975 in 30.5 ms | | 0.9999 in 28.4 ms |

HNSW returns at most `ef_search` rows, and our sweep went from 80 to 160: what it finds between them was not
measured, so the empty cells above are gaps in the sweep, not limits of HNSW.

**What holds from ARM.** Against HNSW and VectorChord, calipers's lead from 0.91 up is about what it
was on ARM: against HNSW 2.0 times at 0.95, 2.8 at 0.98, 4.2 at 0.992 (ARM 2.1, 2.7, 4.1);
against VectorChord 1.7 at 0.95 and 7.9 at 0.992 (ARM 1.8 and 6.7). Against PRISM (not run on
OpenAI on ARM), calipers is 1.3 to 1.5 times faster at 0.96, 2.4 to 2.7 at 0.992 and 3.6 to 3.8 at
0.996. With 8 clients it serves 1.3 to 3.0 times PRISM's queries a second from 0.95 up. DiskANN
is 6 to 13 times slower than calipers from 0.94 up, and took 23 times as long to build. At LIMIT
100, up to 0.992 recall, it is faster than PRISM (1.5 to 2.8 times) and than HNSW wherever HNSW
can reach the recall. Above 0.992 we ran only calipers's exact search (31.6 ms), and PRISM's 0.9953
(12.9 ms) and 0.9999 (28.4 ms) and HNSW's 0.9952 (21.7 ms) and 0.9975 (30.5 ms) are faster.

**Where calipers loses.** Near 0.85 recall at LIMIT 10, PRISM is 1.2 to 1.4 times faster and
VectorChord 1.1 times; with 8 clients PRISM serves 1.31 times calipers's queries and VectorChord
1.19 times. At LIMIT 100 below 0.90, VectorChord is 8% to 14% faster. On ARM calipers was level with
VectorChord at 0.85. The cause is a fixed cost per query: calipers rotates the query into its PCA
basis, a dense product of 1,280 by 1,536 floats, 7.9 MB read from L3 at this core's 27 GB/s (0.28
ms, 30% of the backend's CPU at 32 lists). PRISM and VectorChord rotate with a randomized
Hadamard transform, which reads no matrix. A 16-bit basis would widen every bound by about the
gap between neighbours; `coded_dims = 768` and `calipers.hedge` 0.1 to 0.4 gave no gain. A basis
that is PCA only for the leading coordinates would remove most of the cost; that is a change to
the kernel's design and is not done.

**`calipers.recall` at LIMIT 100.** In this run its table measured the true 10 nearest only. At
LIMIT 100 the targets 0.9, 0.95 and 0.99 found 0.84, 0.90 and 0.978 of the true 100. pg_calipers
9e44edf also measures a table for the true 100 at build, and reads between the two tables by the
LIMIT the plan knows. On Cohere 1M every target then held at LIMIT 20, 50 and 100 (0.9239, 0.9624
and 0.9956 at LIMIT 100, in 2.95 to 4.42 ms; journal P102). OpenAI 500k was not rerun with it.

**A fault in the harness.** At 640 lists, PRISM's cost estimate made the planner choose a
parallel sequential scan for the 8-client run, and `pgbench.py` timed that. Every indexed engine
now runs with `enable_seqscan` off, and the run stops unless EXPLAIN shows the engine's index. No
published number was affected.

### 3,072 d, x86: OpenAI 500k lifted to 3,072 dimensions (pg_calipers 027445c)

No real 3,072-d set (such as text-embedding-3-large's) is reachable from this machine.
`lab/vec/lift.py` placed OpenAI 500k's first 200,000 rows and its queries in 3,072 dimensions:
each vector keeps its structure in 1,536 directions and gets noise of 0.3 times its length in
the other 1,536 (8% of its variance, spread evenly), then is normalized. The truth was computed
again in 3,072 dimensions. The flat noise floor is a hard case for calipers: its default codes
2,768 coordinates, so each query is rotated by a 34 MB basis. Real embeddings, whose spectrum
falls off, keep fewer (journal P44).

pgvector HNSW refuses `vector(3072)` ("cannot have more than 2000 dimensions for hnsw index");
it ran on `halfvec(3072)`. The host's speed drifted by 20% to 30% within minutes today, so these
engines were timed in turn (`lab/vec/turns.py`: each setting once a round, the order turned each
round, the median of five rounds' medians; 300 queries at LIMIT 10).

`vector(3072)`:

| recall | calipers | PRISM | VectorChord |
|---|---|---|---|
| ~0.88 | 0.8797 in 2.51 ms | 0.8590 in 1.30 ms | 0.8947 in 1.48 ms |
| ~0.94 | 0.9377 in 2.72 ms | 0.9340 in 1.65 ms | 0.9457 in 2.26 ms |
| ~0.975 | 0.9703 in 2.86 ms | 0.9763 in 2.54 ms | 0.9780 in 4.04 ms |
| ~0.988 | 0.9873 in 3.21 ms | 0.9890 in 3.64 ms | 0.9897 in 7.70 ms |
| ~0.997 | 0.9980 in 4.03 ms | 0.9963 in 6.22 ms | |

`halfvec(3072)` (recall against the float32 truth):

| recall | calipers | HNSW | VectorChord |
|---|---|---|---|
| ~0.89 | 0.8850 in 3.24 ms | 0.9127 in 2.19 ms | 0.8940 in 1.76 ms |
| ~0.95 | 0.9347 in 3.34 ms | 0.9583 in 3.02 ms | 0.9450 in 2.83 ms |
| ~0.97 | 0.9660 in 3.94 ms | | 0.9723 in 4.57 ms |
| ~0.984 | 0.9853 in 4.20 ms | 0.9837 in 4.65 ms | 0.9833 in 8.17 ms |
| ~0.995 | 0.9963 in 5.16 ms | 0.9933 in 8.03 ms | |

Timed one after another in an earlier session: near 0.9995 calipers took 5.22 ms against PRISM's
12.1, and on `halfvec` 4.79 ms at 0.999 against HNSW's 28.3. With 4 clients from 0.98 up calipers
served 1.3 to 6.5 times the others' queries; near 0.88, PRISM served 1.7 times calipers's
(2,694 against 1,594) and VectorChord on `halfvec` 2.0 times. Exact search took 40.7 ms (a
sequential scan 1,277 ms); PRISM found 1.0 of these queries' top 10, without proof, in 24.9 ms at
320 lists. Index sizes: calipers 669 MB (pages and cache file), PRISM 167 MB, VectorChord 3,233 MB
(1,667 on `halfvec`), HNSW on `halfvec` 1,562 MB. Builds (warm table): VectorChord 22 to 29 s, PRISM 46
to 48 s, calipers 82 to 128 s, HNSW 232 to 300 s.

**What holds.** From about 0.98 recall up calipers is the fastest, as at 768 and 1,536
dimensions: 1.13 times PRISM at 0.988 and 1.54 at 0.997, 2.4 times VectorChord at 0.988, and on
`halfvec` 1.11 times HNSW at 0.984 and 1.56 at 0.995.

**Where calipers loses.** Below 0.95 all three are faster, by more than at 1,536 d: PRISM 1.9 times
near 0.87 and 1.6 near 0.935; VectorChord 1.7 and 1.2 times (1.8 and 1.2 on `halfvec`); HNSW on
`halfvec` 1.5 times near 0.89 to 0.91. PRISM is still 1.13 times faster near 0.975. The cause is
the same fixed cost as at 1,536 d, four times larger: `perf` at 32 lists puts the rotation
(`rotate_avx512`) at 48% of the backend's samples, and 8 lists cost almost as much as 32 (2.23
against 2.73 ms). A smaller `coded_dims` shrinks the basis but loosens the bounds, so more 12 KB
rows go to the executor: 2,048 coordinates are 20% to 50% slower than the default, 1,024 are 3 to
36 times slower.

**The basis in 16 bits (pg_calipers 48d3351, calipers 3276cb0).** A search of some lists now rotates
the query with a copy of the basis rounded to f16, half the bytes, and widens each row's bounds by
six standard deviations of what that rounding can do (`calipers.half_basis`; journal P45; since
pg_calipers 80bd2ee, `auto` by default: only above 1,024 dimensions, see "Many connections").
Exact searches use the stored basis and return the same bits. The same index with it on and off
in turn was 1.22 to 1.37 times faster at the same recall, to four places. The engines in turn
again, with it on:

| recall | calipers | PRISM | VectorChord |
|---|---|---|---|
| ~0.88 | 0.8797 in 1.76 ms | 0.8710 in 1.45 ms | 0.9030 in 1.45 ms |
| ~0.94 | 0.9377 in 2.04 ms | 0.9410 in 1.73 ms | 0.9480 in 2.22 ms |
| ~0.975 | 0.9703 in 2.58 ms | 0.9767 in 2.63 ms | 0.9747 in 3.89 ms |
| ~0.99 | 0.9873 in 2.91 ms | 0.9920 in 3.91 ms | 0.9883 in 7.03 ms |
| ~0.997 | 0.9980 in 3.03 ms | 0.9973 in 6.17 ms | |

Below 0.95 PRISM and VectorChord are now about 1.2 times faster (from 1.6 to 1.9); near 0.975
PRISM is a little ahead (0.9767 in 2.63 ms against 0.9703 in 2.58); from 0.99 up calipers is the fastest: 0.9980 in 3.03 ms, against PRISM's 0.9920 in 3.91 and 0.9973 in 6.17 (2.0 times). The cost is memory:
each backend that searches the index holds its own copy, 17 MB at 3,072 d (3.8 MB at 1,536; at
768, 0.8 MB, but `auto`, the default since pg_calipers 80bd2ee, makes none there). `halfvec` and 4 clients were not run again.

### Few dimensions: SIFT 500k (128 d, L2) and GloVe 1M (200 d, cosine) (pg_calipers c42c831)

The objection: calipers is fast only on LLM embeddings, whose many dimensions and clear structure
suit its bounds. Two older sets test it, from VectorDBBench's copies (ann-benchmarks.com is not
reachable from this machine): SIFT 500k, 128-d image descriptors with whole-number values, under
Euclidean distance (`<->`), and GloVe 1M, 200-d word vectors under cosine distance, stored as
`halfvec` to save disk. `prepare.py` computes the true 100 nearest of 1,000 queries in float64. (Until 2026-12-24 it
chose the rows to measure in float64 by float32 distances, which can drop a true neighbor among near-equal rows. The
saved answers of SIFT 500k, GloVe 1M and Cohere 1M were then measured again: 0 of 300,000 rows differ.)
`pgbench.py` now reads the metric from the dataset and uses the `_l2_ops` classes for L2
(VectorChord without spherical centres). The method is the scorecard's: 500 queries at LIMIT 10,
one untimed pass, then the median of three timed passes; queries a second from 4 clients. HNSW is
m 16, ef_construction 200; VectorChord 2,000 lists, epsilon 1.9.

GloVe is a hard set for every index. The mean Euclidean distance from a query to a row, over its
distance to its 10th nearest neighbour (median of 200 queries), is 1.27 for GloVe, against 1.49
for Cohere 1M and 2.31 for SIFT: GloVe's neighbours stand out least from the other rows.

**SIFT 500k** (single client: recall in ms; 4 clients: queries a second):

| recall | calipers | HNSW | VectorChord |
|---|---|---|---|
| ~0.80 to 0.85 | 0.8478 in 0.31 (32 lists); 8,806/s | 0.7858 in 0.58 (ef 10); 8,260/s | 0.7638 in 0.48 (probes 10); 8,005/s |
| ~0.88 to 0.93 | 0.9298 in 0.39 (64); 7,519/s | 0.8868 in 0.80 (ef 20); 5,710/s | 0.8800 in 0.70 (20); 6,688/s |
| ~0.95 to 0.97 | 0.9738 in 0.41 (128); 7,477/s | 0.9550 in 1.18 (40); 3,618/s | 0.9516 in 0.94 (40); 4,682/s |
| ~0.985 | 0.9872 in 0.49 (256); 6,662/s | 0.9862 in 1.94 (80); 2,474/s | 0.9838 in 1.35 (80); 3,087/s |
| ~0.992 | 0.9922 in 0.55 (512); 6,096/s | 0.9946 in 3.34 (160); 1,406/s | 0.9918 in 2.11 (160); 2,117/s |
| ~0.993 | 0.9930 in 0.65 (1,024); 5,470/s | | 0.9930 in 3.72 (320); 1,136/s |
| ~0.997 | 0.9978 in 1.94 (512, `calipers.tail = 1`); 2,250/s | 0.9970 in 5.49 (320); 800/s | |
| top | 0.9986 in 2.92 (1,024, tail 1); 1,569/s | 0.9970 (ef 640 and 1,000 add nothing) | |
| exact | 0.9986 in 10.1 ms | | |

A sequential scan takes 122 ms. Exact search finds 0.9986, not 1, because SIFT has tied distances
at the 10th place, and the truth file names one of the tied rows. Each HNSW and VectorChord row is
slower than a calipers row of equal or higher recall: HNSW by 1.9 to 4.0 times up to 0.986, and by
1.7 and 2.8 times at 0.9946 and 0.997 (against 0.9978 in 1.94 ms); VectorChord by 1.6 to 5.7 times. With 4 clients below 0.85
recall the three are within 10% of each other. `calipers.recall` 0.9, 0.95 and 0.99 found 0.930,
0.974 and 0.992. Builds: calipers 18.5 to 19.4 s, 17 MB of pages and a 117 MB cache file; HNSW
139.6 s, 385 MB; VectorChord 30.7 s, 349 MB.

**Where calipers loses on SIFT.** With the default `calipers.tail` (0.5), approximate search stops
near 0.994 at any list count (2,048 lists: 0.9936). The build's table, measured on the index's own
rows at that tail, goes on to 0.995 at 1,024 lists and 0.9985 at 4,096, so `calipers.recall = 0.995`
searched 1,024 lists and found 0.9930: a miss of 0.002. `calipers.recall = 0.999` found no count in
the table and searched every list, which is exact (0.9986 in 8.9 ms). Above 0.993, set
`calipers.probes` and `calipers.tail = 1` by hand. `calipers.hedge = 1` adds little here (512 lists:
0.9930 against 0.9922).

**GloVe 1M** (`halfvec`). These times are from pg_calipers c42c831, before read checks (JOURNAL P84). On the current build (measured on another day) calipers's GloVe times are 1.3 to 1.9 times these, and 1.1 to 1.5 times with `read_checks = false` (JOURNAL P103 section 3).

| recall | calipers | HNSW | VectorChord |
|---|---|---|---|
| ~0.82 | 0.8218 in 0.89 (512 lists); 4,376/s | 0.8138 in 4.41 (ef 160); 894/s | 0.8294 in 3.70 (probes 40); 1,060/s |
| ~0.87 to 0.885 | 0.8690 in 1.03 (1,024); 3,614/s | 0.8692 in 7.87 (320); 524/s | 0.8852 in 5.78 (80); 668/s |
| ~0.91 to 0.93 | 0.9140 in 1.47 (`calipers.recall = 0.9`); 2,910/s | 0.9108 in 14.4 (640); 273/s; 0.9288 in 21.9 (1,000); 193/s | 0.9278 in 9.39 (160); 393/s |
| ~0.955 to 0.964 | 0.9550 in 2.13 (0.95); 1,881/s | | 0.9640 in 15.1 (320); 227/s |
| ~0.99 | 0.9886 in 3.47 (0.99); 1,081/s | | |
| exact | 0.9996 in 81.5 ms; 51/s | | |

A sequential scan takes 962 ms. Each HNSW and VectorChord row is slower than a calipers row of
higher recall: HNSW by 1.6 to 10 times (ef 1,000: 0.929 in 21.9 ms, against 0.955 in 2.13),
VectorChord by 2.7 to 4.4 times (probes 320: 0.964 in 15.1 ms, against 0.989 in 3.47). With 4
clients the ratios are about the same: 1,881 against 193 queries a second at 0.95 and 0.929;
1,081 against 227 at 0.989 and 0.964. In our sweeps HNSW stopped at 0.929 and VectorChord at
0.964; higher `ef_search` or `probes` would go further, at more than 22 and 15 ms. Builds: calipers
61.1 s, 34 MB of pages and a 319 MB cache file; HNSW 408.2 s, 710 MB; VectorChord 38.4 s, 547 MB.

**Where calipers loses on GloVe.** Its exact search takes 81.5 ms, 5 to 6 times its time on Cohere
1M with 768 dimensions: in a set whose neighbours stand out so little, the bounds drop fewer rows.
It is still 12 times faster than the sequential scan, and neither other index has an exact mode.
Fixed list counts give less recall than on Cohere (1,024 lists: 0.869), so a hand-set
`calipers.probes` must be higher here; `calipers.recall` chose 2,048 to 8,192 lists and found 0.914,
0.955 and 0.9886 for 0.9, 0.95 and 0.99, the last a miss of 0.0014.

**A stronger HNSW graph** (2026-12-08, pg_calipers ed52090). The objection: m 16 builds too few
links, so HNSW's ceiling of 0.929 shows our settings, not HNSW. We built HNSW again with twice the
links and twice the build effort (m 32, ef_construction 400) and ran it in one session beside the
m 16 graph and calipers. This run used 200 queries (the first 200 of the 500 above), so its recalls
differ a little from the table above. The m 32 build took 1,559 s and 871 MB (m 16: 358 s, 710
MB; calipers: 61 s).

| recall | calipers | HNSW m 16 | HNSW m 32 |
|---|---|---|---|
| ~0.90 to 0.92 | 0.9085 in 1.24 ms (`calipers.recall = 0.9`) | 0.9015 in 13.0 (ef 640); 0.9235 in 16.7 (1,000) | 0.9180 in 13.6 (ef 320) |
| ~0.95 | 0.9470 in 1.71 (0.95) | | 0.9520 in 27.0 (640) |
| ~0.97 to 0.99 | 0.9855 in 3.17 (0.99) | | 0.9665 in 42.9 (1,000) |
| exact | 0.9995 in 79.2 | | |

The stronger graph lifts HNSW's ceiling in our sweep from 0.92 to 0.97, and each `ef_search`
takes about twice as long as on the m 16 graph. Near 0.91 it is 11 times slower than calipers (13.6
ms against 1.24), near 0.95 16 times (27.0 against 1.71), and at its best, 0.9665 in 42.9 ms, it is
13.5 times slower than calipers's 0.9855 in 3.17 ms. On these 200 queries `calipers.recall` found
0.947 and 0.9855 for 0.95 and 0.99: misses of 0.003 and 0.0045.

**A fault in the harness, found here.** `pgbench.py` ran each setting's `SET LOCAL` statements in
one transaction for every setting of an engine, so a setting that one label set and the next
label did not set carried into it. Every earlier sweep sets the same settings in each label, so
none was affected; the first SIFT run of `calipers.tail` and `calipers.hedge` was (it showed hedge 1
reaching 0.9978, which was tail 1 carried over). Each label now runs in its own savepoint
(`pages.py` too), and the rows above are from the rerun.

### LIMIT 100 and LIMIT 1000: GloVe 1M (pg_calipers c42c831)

The objection: rerank pipelines fetch the top 100 or 1,000, and an index tuned for the top 10
falls apart there. GloVe 1M (`halfvec`, cosine), the hardest set we have, with all three indexes
of "Few dimensions". `lab/vec/widetruth.py` computes the exact top 1,000 of the first 500 queries
by the method of `prepare.py` (its top 10 equals the stored truth for all 500); `pgbench.py --k`
reads it. 200 queries, one untimed pass, the median of three; queries a second from 4 clients.
HNSW returns at most `ef_search` rows (pgvector caps it at 1,000), so its sweep starts at the LIMIT.

**LIMIT 100** (recall of the true 100; median ms; 4 clients):

| recall | calipers | HNSW | VectorChord |
|---|---|---|---|
| ~0.65 to 0.75 | 0.672 in 1.56 (256 lists); 2,425/s | 0.649 in 3.53 (ef 100); 1,179/s; 0.730 in 5.76 (200); 675/s | 0.748 in 8.98 (probes 40); 453/s |
| ~0.79 to 0.80 | 0.790 in 2.30 (1,024); 1,531/s | 0.800 in 10.4 (400); 400/s | |
| ~0.85 to 0.89 | 0.849 in 3.04 (2,048); 1,174/s | 0.854 in 19.4 (800); 213/s; 0.870 in 23.3 (1,000); 178/s | 0.890 in 24.0 (160); 166/s |
| ~0.91 to 0.94 | 0.913 in 4.04 (4,096); 891/s | | 0.941 in 38.8 (320); 104/s |
| ~0.975 | 0.977 in 7.34 (8,192); 556/s | | 0.974 in 63.3 (640); 60/s |
| ~0.99 | 0.9995 in 90.1 (exact); 43/s | | 0.992 in 146 (2,000, every list); 28/s |

Each HNSW setting is slower than a calipers setting of higher recall, by 2.3 to 5.8 times; each
VectorChord setting by 3.9 to 8.6 times, except at the top, where VectorChord's search of every
list (0.992 in 146 ms) is 1.6 times slower than calipers's exact search (0.9995 in 90 ms). With 4
clients: 891 queries a second at 0.913 against HNSW's 178 at 0.870 and VectorChord's 166 at 0.890.

**LIMIT 1000:**

| recall | calipers | HNSW | VectorChord |
|---|---|---|---|
| ~0.60 to 0.66 | 0.658 in 9.90 (1,024 lists); 370/s | | 0.603 in 20.1 (probes 40); 194/s |
| ~0.745 | 0.745 in 14.0 (2,048); 307/s | 0.745 in 26.9 (ef 1,000, its most); 162/s | |
| ~0.80 to 0.84 | 0.843 in 15.2 (4,096); 246/s | | 0.798 in 54.7 (160); 77/s |
| ~0.88 to 0.95 | 0.948 in 23.7 (8,192); 189/s | | 0.882 in 92.4 (320); 48/s; 0.950 in 152 (640); 28/s |
| ~0.99 | 0.9997 in 96.1 (exact); 37/s | | 0.992 in 319 (2,000, every list); 14/s |

HNSW stops at 0.745: `ef_search` cannot exceed 1,000, and `hnsw.iterative_scan` (relaxed order,
100,000 tuples, 4 times the scan memory) found the same 0.745, since the first pass already returns
1,000 rows. calipers at equal recall is 1.9 times faster than HNSW. Against VectorChord: 0.843 in
15.2 ms against 0.798 in 54.7 (3.6 times), 0.948 in 23.7 against 0.950 in 152 (6.4 times), and the
exact answer in 96 ms against 0.992 in 319 (3.3 times). With 4 clients: 189 queries a second at
0.948 against VectorChord's 28 at 0.950.

**Where calipers loses at a large LIMIT.** `calipers.recall` targets the top 10: 0.95 and 0.99 found
0.913 and 0.977 of the top 100, and 0.843 and 0.948 of the top 1,000. Set `calipers.probes` from a
sweep, or a higher target. On GloVe, list counts are high for a large LIMIT (8,192 of 15,625 lists
for 0.95 of the top 1,000); between 8,192 lists and every list we have no point.

### What the x86 kernels changed

Until this round, every kernel with a SIMD path had a NEON version only, and pg_calipers was built
for baseline x86-64, so it ran with SSE2. Kernel alone (in-process, one thread, Cohere 1M,
baseline build):

| probes | recall | before | after |
|---|---|---|---|
| 32 | 0.8700 | 1.13 ms | 0.33 ms |
| 256 | 0.9743 | 2.30 ms | 0.87 ms |
| 1024 | 0.9963 | 7.89 ms | 2.02 ms |
| exact | 1.0000 | 78.2 ms | 15.0 ms |

These timings were taken while other builds ran, so they show the size of the change, not
final numbers.

- The new kernels pick AVX-512 VNNI, AVX2, SSSE3 or the plain code at run time. They give bit
  for bit the same results as the plain code, and tests check this for every width.
- Exact search now reads about 7 GB/s. One thread here reads about 10 GB/s while it writes as
  much (a copy moves 19.9 GB/s in all; JOURNAL P102, `bw.py`), so exact search runs at about 70%
  of one thread's rate. Some gain is left, but not twice.
- Ranking the 15,623 list centres and rotating the query take a fixed 0.25 ms or so per query.
  The data they read does not fit in this CPU's 2 MB L2 cache. That cost is most of the
  remaining gap to the M4.

### Filtered search

The filter is `id % N = 7`, on 200 queries. The calipers index holds `id % 10` and `id % 100` as
filter columns. The partial HNSW index is built for the one value, which is HNSW's best case. An
application with many filter values cannot build one HNSW index per value.

| filter | recall | calipers before | calipers after | partial HNSW | b-tree, then sort |
|---|---|---|---|---|---|
| 1 in 10 | ~0.954 | 2.21 ms | 0.66 ms | 0.9520 in 1.22 ms | |
| 1 in 10 | ~0.986 | 3.00 ms | 0.88 ms | 0.9875 in 2.55 ms | |
| 1 in 10 | 0.9985 | 5.34 ms | 1.40 ms | 8.55 ms | |
| 1 in 10 | exact | 20.7 ms | 5.75 ms | | 359 ms |
| 1 in 100 | ~0.978 | 1.96 ms | 1.11 ms | 0.9790 in 0.66 ms | |
| 1 in 100 | 0.995 | 1.76 ms | 1.28 ms | 1.19 ms | |
| 1 in 100 | exact | 4.61 ms | 2.13 ms | 0.9995 in 3.05 ms | 60.7 ms |

**One index for every filter value, 1 row in 100 (build 1f580a4).** The table above compares
calipers with a partial HNSW index, which serves one filter value only. An application with many
values needs one index for all of them. pgvector's answer is HNSW's iterative scan; VectorChord's
is its prefilter. Same machine, Cohere 1M, 200 queries, `id % 100 = 7`, one client:

| engine | setting | recall | median | p95 |
|---|---|---|---|---|
| calipers | probes 1024 | 0.9395 | 0.58 ms | 0.69 ms |
| calipers | probes 2048 | 0.9780 | 0.67 ms | 0.77 ms |
| calipers | probes 4096 | 0.9950 | 0.82 ms | 0.91 ms |
| calipers | exact | 1.0000 | 1.69 ms | 1.91 ms |
| HNSW, iterative scan | ef_search 40, max_scan_tuples 20,000 | 0.9445 | 53.2 ms | 69.5 ms |
| HNSW, iterative scan | ef_search 200, max_scan_tuples 1,000,000 | 0.9520 | 46.3 ms | 68.7 ms |
| VectorChord, prefilter | probes 80 | 0.8410 | 7.37 ms | 9.33 ms |
| VectorChord, prefilter | probes 320 | 0.9645 | 18.8 ms | 23.6 ms |
| partial HNSW (this value only) | ef_search 40 | 0.9725 | 0.81 ms | 0.92 ms |
| partial HNSW (this value only) | ef_search 100 | 0.9960 | 1.40 ms | 1.59 ms |
| partial HNSW (this value only) | ef_search 400 | 1.0000 | 3.81 ms | 5.20 ms |
| b-tree, then sort | | 1.0000 | 62.4 ms | 92.7 ms |

- calipers's exact answer is 27 times faster than HNSW's best iterative-scan setting here, which
  stopped at 0.952. Raising `hnsw.max_scan_tuples` from 20,000 to 1,000,000 moved HNSW's recall
  only from 0.9445 to 0.9465 at `ef_search` 40, and from 0.9465 to 0.9520 at 200. So the scan
  likely stopped at its memory limit (`work_mem` times `hnsw.scan_mem_multiplier`), which we left
  at 1; we did not try a larger one. VectorChord's prefilter rose from 0.841 to 0.9645 between
  probes 80 and 320 of 2,000 lists, and we did not try more. HNSW walks the graph through rows the
  filter rejects; calipers skips them in its bitmap before it reads any codes.
- The new x86 kernels (calipers aee2210) also made calipers faster than the partial HNSW index at 1
  row in 100. The earlier table, from the build before them, had the partial index ahead at middle
  recall. The partial index, built again for this table, was also slower here: 0.996 in 1.40 ms,
  against 0.995 in 1.19 ms in the earlier table. Each table is one session, so part of the change
  is the session.
- Builds: calipers 67 s (597 MB, both filter columns), HNSW 721 s (3,905 MB, with
  `maintenance_work_mem` 1 GB because a 10M cluster shared the machine), VectorChord 143 s
  (4,112 MB, 2,000 lists), the partial HNSW index 5 s (39 MB, one value).

The first x86 run found filtered search 3 to 5 times slower than on ARM. A profile showed three
costs, and each was fixed:

1. **No prefetch across lists.** Under a sparse filter the kernel prefetched kept rows only
   within a list. A list of about 64 rows holds about 6 kept rows at 1 in 10, so almost every
   kept row was a cache miss. Now each kept row is prefetched 16 kept rows ahead, across lists.
2. **The plain dot product.** The sparse path scored rows with the plain loop. A new x86 kernel
   now scores four kept rows at a time.
3. **The bitmap built for each query.** Each query rebuilt the filter bitmap from the 8 bytes a
   row of the column, which took about 0.7 ms at 1M rows. Each backend now keeps its last bitmaps
   and builds new ones with AVX2.

The returned ids are the same before and after, at every setting.

A filter value that a backend has not seen yet still costs about 0.35 ms for its bitmap. The
8-bytes-a-row column format causes that cost. A narrower format would need a REINDEX.

#### Many tenants in one index: 1 row in 1,000 and 1 in 10,000 (pg_calipers 48d3351 to 7518535)

A product that keeps every customer's rows in one table filters each query to one customer. With
1,000 or 10,000 customers of equal size on Cohere 1M, the filter `id % N = 7` keeps 1,000 or 100
rows. One calipers index holds `id % 10000`, `id % 1000`, `id % 100` and `id % 10` as filter
columns. 200 queries (20 for the b-tree, the sequential scan and HNSW's unlimited scan), LIMIT 10,
recall against the exact 10 nearest kept rows; one engine at a time, pg_calipers 48d3351 (JOURNAL
P46).

| one row in | calipers, exact | b-tree, then sort | sequential scan | HNSW, iterative scan | VectorChord, prefilter | PRISM |
|---|---|---|---|---|---|---|
| 1,000 | 1.0 in 1.83 ms | 1.0 in 4.82 ms | 1.0 in 56 ms | 0.98 in 227 ms (0.67 in 55 ms at 20,000 tuples) | 0.88 in 40 ms (probes 320 of 2,000) | 0.38 in 136 ms |
| 10,000 | 1.0 in 1.43 ms | 1.0 in 0.97 ms | 1.0 in 50 ms | 0.975 in 997 ms (0.20 in 62 ms at 20,000) | 0.52 in 128 ms | 0.04 in 78 to 210 ms |

That run found three faults in calipers, and each is fixed:

1. **Tiny tenants.** At 100 rows a tenant the b-tree won. calipers walked the filter bits list by
   list and ranked all 15,625 list centres before it scored the 100 rows. Now a search of every
   list under a narrow filter finds the kept rows in one pass and ranks only their lists (calipers
   12d027e), and a search of some lists reads every list when the lists it would skip hold no more
   than one kept row for every 8 lists (pg_calipers a85d625). Timed in turn (`turns.py --where`):

   | one row in | calipers, exact | calipers, target 0.95 | b-tree, then sort |
   |---|---|---|---|
   | 1,000 | 1.0 in 0.72 ms | 1.0 in 0.65 ms | 4.38 ms |
   | 10,000 | 1.0 in 0.48 ms | 1.0 in 0.48 ms | 0.70 ms |

2. **`calipers.recall` under a narrow filter.** Its list count came from a table measured with no
   filter, and the 10 nearest kept rows are farther out: a target of 0.95 read 256 lists and found
   0.97 with no filter, 0.43 at 1 row in 1,000 and 0.13 at 1 in 10,000. The build now measures the
   table a second time under a filter of its own that keeps 1 row in 100
   (`calipers_filtered_recall`, about 9 s of an 88 s build at 1M), and a scan under quals that keep a
   share s of the rows reads p (1/s)^a lists, with a from the two tables (pg_calipers 6eee391; the
   pg_calipers, `docs/internals.md`). On the final build every target held at every filter:

   | target | no filter | 1 in 10 | 1 in 100 | 1 in 1,000 | 1 in 10,000 |
   |---|---|---|---|---|---|
   | 0.8 | 0.859 in 0.67 ms | 0.855 in 0.77 | 0.862 in 0.79 | 1.0 in 0.89 | 1.0 in 0.46 |
   | 0.9 | 0.945 in 0.64 | 0.938 in 0.92 | 0.940 in 0.94 | 1.0 in 0.74 | 1.0 in 0.56 |
   | 0.95 | 0.972 in 0.83 | 0.970 in 1.42 | 0.978 in 1.36 | 1.0 in 0.81 | 1.0 in 0.55 |
   | 0.99 | 0.998 in 0.97 | 0.996 in 2.02 | 0.995 in 1.61 | 1.0 in 0.79 | 1.0 in 0.54 |

3. **A search that runs dry.** A search of some lists that found fewer kept rows than its LIMIT
   searched the same lists again, and the query could return fewer rows than its LIMIT. Now it
   reads four times as many lists, and so on, until it has them (6eee391).

- With the fixes, calipers answers a tenant's query exactly in under 1 ms at both sizes: 6.7 times
  faster than the b-tree at 1,000 rows a tenant and 1.5 times at 100, over 300 times faster than
  one HNSW index's iterative scan at 0.98 and 50 times faster than VectorChord's prefilter, which reached
  only 0.88 (their numbers from the first run, on the same machine). HNSW walks the graph through
  the other tenants' rows: it read up to a million tuples for 0.975 at 1 in 10,000. PRISM has no
  filter: the executor drops rows, and almost none of the tenant's nearest rows are left. Those
  are single indexes over every tenant. An HNSW index on each tenant's partition is the stronger
  setup for HNSW (JOURNAL P95: 100 tenants of 10,000 rows on 100 partitions): one tenant's query
  took 1.51 to 2.00 ms at 0.96 (`ef_search` 40) and 2.97 to 3.30 ms at 0.99, against calipers's 0.76
  to 0.87 ms at 0.95 and 0.82 to 0.86 ms at 0.995; across three tenants HNSW found more at its
  lowest setting (0.995 in 4.2 to 4.4 ms, against 0.970 in 1.7 ms).
  With 1,000 partitions of 1,000 rows (P98), Postgres never used the HNSW indexes and read each
  partition by a sequential scan; calipers took 0.60 to 1.4 ms for one or three tenants (the scan
  0.66 to 1.8 ms, and 20 to 22 ms under a forced generic plan) and 324 to 348 ms across all
  tenants (the scan 378 to 381 ms). The loss: all tenants at LIMIT 100, 450 to 468 ms against
  373 to 385 ms.
- **Tenants keyed by `uuid` or `text`.** Filter columns of `uuid`, `text` and `varchar` keep a
  64-bit hash of each value, by the type's own hash function under the column's collation, and
  answer `=`, `IN` and `= ANY` in the index (pg_calipers 03c6153). A value that only collides with
  the one asked for adds a row that the executor's recheck drops; `check.sql` tests real
  collisions, a case-insensitive ICU collation, inserts, folds and a rebuild from the table. `<>`
  and ranges on these columns go to the executor. On 100k rows, 64 dimensions and 1,000 uuid
  tenants: 0.24 ms with the uuid as a filter column, 36.7 ms with the filter left to the executor.
- **Skewed tenants and tags** (`lab/vec/skewfilters.py`, pg_calipers ed52090). Cohere 1M (halfvec)
  with 2,000 tenants of Zipf sizes (exponent 1.1: the largest holds 17% of the rows, the 1,000th
  holds 86) and an `int4[]` of 1 to 6 tags a row from 500 tags (tag t chosen with weight 1/t). One
  calipers index on (embedding, tenant, tags); HNSW (m 16, ef_construction 200) with its iterative
  scan; VectorChord (2,000 lists) with its prefilter; and a b-tree on the tenant with a GIN index on
  the tags, then a sort. Each engine reads only its own indexes. 100 queries, LIMIT 10 (the b-tree and GIN
  plans: 20 queries, one pass and none untimed, so their small times read high; `skewfilters.py` now gives
  every engine the same passes, and this table was not run again), recall
  against the exact float32 answer (halfvec rounding costs calipers's exact answer 0.001 on two
  filters). The best result of each engine, and calipers at a target of 0.95:

  | filter | rows | calipers, exact | calipers, 0.95 | HNSW (ef 200, max_scan 1M) | VectorChord (probes 320) | b-tree or GIN, then sort |
  |---|---|---|---|---|---|---|
  | tenant 1 | 169,502 | 28.3 ms | 0.966 in 0.87 ms | 0.976 in 5.9 ms | 0.985 in 15.0 ms | 711 ms |
  | tenant 10 | 13,387 | 1.91 ms | 0.984 in 0.85 ms | 0.962 in 21.3 ms | 0.964 in 17.8 ms | 59.4 ms |
  | tenant 100 | 1,071 | 0.59 ms | 1.0 in 0.62 ms | 0.990 in 189 ms | 0.881 in 44.7 ms | 4.14 ms |
  | tenant 1000 | 86 | 0.38 ms | 1.0 in 0.38 ms | 0.943 in 947 ms | 0.518 in 224 ms | 0.44 ms |
  | tag 1 | 414,130 | 28.5 ms | 0.970 in 1.02 ms | 0.973 in 5.7 ms | 0.985 in 13.7 ms | 1,645 ms |
  | tag 10 | 53,462 | 4.26 ms | 0.971 in 1.12 ms | 0.937 in 6.3 ms | 0.985 in 15.4 ms | 231 ms |
  | tag 100 | 5,640 | 1.66 ms | 0.989 in 1.18 ms | 0.965 in 40.6 ms | 0.964 in 22.8 ms | 23.9 ms |
  | tags 2 and 5 | 25,107 | 2.63 ms | 0.973 in 1.00 ms | 0.958 in 12.6 ms | 0.980 in 16.4 ms | 119 ms |
  | any of tags 300 to 303 | 7,260 | 8.12 ms | 0.999 in 7.87 ms | 0.961 in 33.8 ms | 0.976 in 22.5 ms | 33.1 ms |
  | tenant 10 and tag 1 | 5,498 | 1.20 ms | 0.992 in 0.97 ms | 0.962 in 42.6 ms | 0.948 in 23.7 ms | 37.1 ms |

  Targets 0.9 and 0.99 held at every filter too (0.932 to 1.0, and 0.994 to 1.0), with no query
  short of its LIMIT. Against calipers at a target that gives equal or higher recall, HNSW is 2.4 to
  4.6 times slower on the largest tenant and tag, 25 to 29 times on the 10th tenant, and 75 to about 2,500
  times on the 100th and 1,000th, where its scan reads many other tenants' rows (0.15 recall, and
  every query short of 10 rows, at 20,000 tuples for the 1,000th tenant). The first run, on pg_calipers f1f18c4, found a fault in calipers:
  under `calipers.recall`, tag 100 reached only 0.77 to 0.83, and "any of tags 300 to 303" reached
  0.16 in 107 ms, with some queries short of 10 rows. Rows that pass a tag's signature only by
  chance had made the filter look less narrow than it is. ed52090 estimates those rows (pg_calipers
  README, "Arrays"; JOURNAL P54). Where they are most of the rows a filter keeps (here, any of
  tags 300 to 303), the search reads every list, and its time is the exact time. The fix
  also cut calipers's exact time for tag 100 from 2.74 ms to 1.66 ms, and for tags 300 to 303 from
  12.0 ms to 8.1 ms. The cost: on the commonest tag, the search at 0.9 takes 0.83 ms, against
  0.70 ms before. Not tested here: one partial HNSW index per large tenant.
- **Filters that go with the vector, and filters the index does not hold**
  (`lab/vec/corrfilters.py`, pg_calipers 497e7bf, calipers bb39729). Cohere 1M (halfvec). Each row
  gets a `topic`, its nearest of 100 k-means centres, which the calipers index holds, and a `price`,
  uniform and independent of the vector, which no index holds. The first run, on pg_calipers
  e273ed7, found two faults. Under `price < 10`, the scan prepared for 10 rows; the executor kept
  about one, and the scan searched again for more. Rows of a later search that came too late to
  hand out in order were left out: 0.17 of the true 10 in 1.6 to 1.9 s, and with a topic as well,
  22 to 34 of the 100 queries came back short of 10 rows. Under a topic far from the query, the
  lists nearest it hold few of the topic's rows: 0.33 and 0.83 at targets 0.9 and 0.99. Now the
  scan prepares for the LIMIT over the planner's estimate of the share of rows that pass the
  executor's quals, and a search under a sparse filter whose nearest lists hold fewer kept rows
  than chance explains reads every list (JOURNAL P63). A review then found that the planner's
  share reached the scan through one value a backend: a saved plan, one branch of a UNION ALL, or a
  partition could take another plan's. Now each scan takes its LIMIT and share from its own plan,
  and the kernel counts the kept rows a random filter would leave in the nearest lists by those
  lists' own sizes (JOURNAL P64). Found of the true 10, and median ms, 100
  queries. HNSW (m 16, ef_construction 200, iterative scan) and VectorChord (2,000 lists,
  prefilter): of the settings run, the fastest that found 0.95, or the one that found the most.
  The prefilter engine is a b-tree, then a sort. No calipers query came back short.

  | Filter | calipers 0.9 | calipers 0.99 | calipers exact | HNSW | VectorChord | prefilter |
  |---|---|---|---|---|---|---|
  | same topic | 0.991, 2.50 | 1.000, 3.50 | 2.74 | 0.971, 7.4 | 0.978, 6.9 | 52.3 |
  | far topic | 0.994, 2.73 | 0.990, 4.65 | 3.18 | 0.883, 261 | 0.473, 68.5 | 43.4 |
  | price < 10 | 0.942, 3.02 | 0.995, 4.92 | 53.5 | 0.961, 6.2 | 0.988, 19.7 | 419 |
  | price < 1 | 0.944, 16.0 | 0.998, 22.3 | 86.6 | 0.952, 29.4 | 0.976, 24.5 | 36.8 |
  | same topic, price < 10 | 0.999, 3.13 | 1.000, 4.66 | 4.05 | 0.955, 7.8 | 0.951, 5.6 | 23.2 |
  | far topic, price < 10 | 0.969, 4.24 | 0.987, 4.66 | 3.52 | 0.962, 827 | 0.362, 205 | 17.5 |

  Against HNSW and VectorChord on each filter, calipers at 0.9 finds more than both on four filters
  of six, in at most 0.56 of either engine's time (0.005 of HNSW's for far topic and `price < 10`).
  On the two `price` filters it finds 0.942 and 0.944 against HNSW's 0.961 and 0.952, in 3.0 and
  16.0 ms against 6.2 and 29.4; at 0.99 it finds more than either engine, in less time. Far topic
  now meets its target at 0.99 (0.990; 0.973 on afd8d10); far topic and `price < 10` finds 0.987
  there. The scan depends on its own plan's estimate of the share that passes. A generic plan (a
  prepared statement's after five runs) has `$1` in place of the value and estimates `price < $1`
  at one row in 3: forced generic, `price < 1` found 0.57 to 0.66 at targets 0.9 to 0.99.
  pg_calipers 239a97b prices such a plan as if the qual kept one row, so the plan cache kept making
  plans for the values: statements prepared as drivers prepare them found 0.942 to 0.998, what
  plans for the values find. (Since P140 it may keep the generic plan for a filter that keeps few rows; see the
  row on prepared statements above.) A plan forced generic (`plan_cache_mode`) searched exactly until pg_calipers
  `b468b9d`: 45 to 52 ms for `price < 10`, 111 to 122 ms for `price < 1` (JOURNAL P70). It now searches
  at the target (JOURNAL P94): `price < 1` found 0.937 / 0.983 / 0.997 at 0.9 / 0.95 / 0.99 in 30 to 42
  ms, and `price < 10` 0.932 / 0.973 / 0.995 in 3.7 to 6.2 ms. afd8d10 and 497e7bf, swapped in turns on one server, gave the same or
  higher recall on every filter here and on every skewed filter, and the same times within this
  machine's drift. The table's calipers times come from a run after those turns, up to 40% above
  the turns' times for the same build and filter.
- **Row-level security** (`lab/vec/rls.py`, pg_calipers c1a53de and ea1f302). The skewed-tenant
  table above, read by a role that does not own it, under a policy in four forms: a session
  setting (`tenant = current_setting(...)`), a membership table read through `IN (SELECT ...)`,
  through `= ANY (ARRAY(SELECT ...))`, and through `EXISTS (SELECT ... WHERE m.tenant =
  t.tenant ...)`. Postgres keeps the `IN` and `EXISTS` forms as filters above the scan, and
  takes them to keep half the rows. On c1a53de, before the fix below, calipers under those two
  forms took 156 to 225 ms for exact search, and the `EXISTS` form found 0.571 at 0.9 for tenant
  10. ea1f302 rewrites both forms, in each table's policy, as `= ANY (ARRAY(SELECT ...))` when a
  calipers index holds the column, so the index takes the policy as a condition
  (`calipers.rewrite_policies`, on by default; the two forms give the same result for every row).
  On ea1f302, recall and median ms, the range over the four forms (calipers's recall was the same
  in each form, and so was HNSW's and VectorChord's):

  | tenant | calipers exact | calipers 0.9 | calipers 0.99 | HNSW (ef 200, 20,000 tuples) | VectorChord (probes 80) |
  |---|---|---|---|---|---|
  | 10 (13,387 rows) | 1.59 to 2.26 | 0.948 in 0.81 to 1.13 | 0.998 in 1.56 to 2.39 | 0.962 in 22.1 to 27.5 | 0.853 in 8.3 to 9.9 |
  | 100 (1,071) | 0.55 to 0.70 | 1.0 in 0.59 to 0.67 | 1.0 in 0.56 to 0.67 | 0.725 in 55.7 to 63.1 | 0.617 in 31.2 to 39.3 |
  | 1000 (86) | 0.38 to 0.50 | 1.0 in 0.38 to 0.53 | 1.0 in 0.37 to 0.54 | 0.157 in 77.8 to 89.8, all short | 0.206 in 89 to 109, all short |

  No engine returned a row of another tenant. HNSW and VectorChord apply the policy as a filter
  in every form, so their recall did not change with the form; their best settings without a
  policy are in the table above. `check.sql` tests the rewrite with nulls in the membership
  table, with the rewrite off, and before and after updates, inserts and a fold: exact search
  equals the owner's sequential scan throughout (JOURNAL P66). Not rewritten: other policy forms
  (a join through a view, a function that checks each row), and any form on a column the index
  does not hold. Without `shared_preload_libraries`, a backend's first query is planned before
  the library loads, so it is not rewritten: its answer is right, but as slow as on c1a53de.
  A review by a sub-agent found no wrong result or leaked row, and three faults, fixed in
  e86b671: the previous planner hook now has pgrx's error guard; the rewritten condition now
  uses a hash table where no index takes it (a count by a sequential scan); and an `EXISTS` whose
  conditions apply a function that is not leakproof to a column (`100 / m.weight > 0`) is no
  longer rewritten, since the rewrite runs those conditions on other tenants' rows. Postgres 18
  does the same to such an `EXISTS` through its own hashed `ANY`: in our test it raised the
  division by zero with the rewrite off. A change to `calipers.rewrite_policies` now clears the
  backend's saved plans. `check.sql` passes on e86b671 with and without preloading.
- Not done: HNSW, VectorChord and PRISM not rerun on the final build; the every-list rule was
  tuned at 768 dimensions.

### Correctness under load: `lab/vec/robust.py`

Cohere 100k on a primary with fsync on and data checksums, and a streaming standby. Each check
compares the index's top 10 with a sequential scan of the same snapshot (distances to within
1e-6). On pg_calipers 3b33f4e, with the harness fixed (see the correction below the table), all 14
results pass (the 13 tests below and the setup). They pass again on 41e5f23 (row records, the first
list's front and the standby fixes), with the current check.sql (log.tsv labels that run `pg-rec`;
JOURNAL P40 gives its build); where that run's numbers differ, they follow the first run's in
brackets.

| test | what it does | result |
|---|---|---|
| exact | 200 queries after the build | 0 differ |
| mvcc | snapshots, a transaction's own writes, rollback, update and delete, each found by a query at distance 0 | pass |
| concurrent | 120 s: 3 writers insert, update and delete, past the fold line several times; 1 reader checks queries all the time; then vacuum | 411,642 / 137,567 / 136,724 writes, 402 checks, 0 differ [498,708 / 166,599 / 165,846 writes, 336 checks, 0 differ] |
| crash | the server killed while writers run, without a checkpoint; restart | 0 differ; an insert after recovery is found |
| cache_deleted | delete the cache file | the planner takes a sequential scan, and a worker makes the cache again from the table (2.0 s); 0 differ |
| cache_damaged | zero 64 KiB in the middle of the cache file | the checksum fails, the file is made again, 0 differ |
| cache_killed | kill a cache rebuild part way | no temporary file left; 0 differ after the next rebuild |
| replica | a pg_basebackup standby, before and after inserts, deletes of the true nearest rows, an update, vacuum and a second fold | 0 differ; the standby keeps its cache and the one file a fold replaced (`calipers.replaced_cache_keep`) |
| promote | promote the standby, then write and query | 0 differ |
| dump_restore | pg_dump and pg_restore | 0 differ (restore 93 s) [106.6 s] |
| partition | a table in 4 partitions, each with its own calipers index | 0 differ, through Merge Append |
| files | an index in another tablespace; DROP INDEX; DROP DATABASE | caches kept and removed as they should be |
| check_sql | the extension's check.sql as of pg_calipers b26d97f: 64 comparisons with a sequential scan [the current check.sql: 144] | all 0 |

The current check.sql announces 7 deliberate ERRORs and turns `ON_ERROR_STOP` off around each, so
robust.py (which runs psql with `ON_ERROR_STOP=1`) can run it. The script raises an exception when
any comparison differs, so its exit code 0 means all 144 counts are 0. It passes on its own too,
with and without the preload library. (Before 41e5f23 robust.py ran the older copy.)

**A correction (2026-12-06).** Until pg_calipers 3b33f4e, three of these checks compared the index
with itself: exact, the concurrent test's reader, and the cache tests. The sequential side kept
`enable_seqscan` off from the index side of the same transaction (SET LOCAL lasts to the end of the
transaction), and with every scan type disabled, Postgres 18 takes the cheaper disabled path: the
index scan. Also, psycopg prepares a statement it has run five times, and the prepared plan then
ignores later settings. The 4,530 reader checks given here before were of that kind; a real
sequential scan of 100k rows takes longer, so the reader now makes about 400 in the same 120 s. The
checks by row id (MVCC, the replica's inserts and deletes, promotion) were sound. Each side now sets
all three scan types and has its own SQL text, no connection prepares statements by itself, and the
harness stops unless, in the check's own transaction, the index side plans only calipers index scans
and the other side a sequential scan. The table above is from the fixed harness.

The first x86 run of these tests found five durability bugs in the build from before this round.
Each has a test now that the old build fails:

1. **A crash between a fold's dead-row bits and its metapage** left a stale cache. With a fault
   injected there, filtered queries returned wrong rows in 107 of 200 queries, and other queries
   failed with "index returned tuples in wrong order". Now a fold rewrites the cache whenever any
   row in it is dead. The executor also checks filter quals again on the heap.
2. **Concurrent cache rebuilds** could fail with "wrong size", or delete each other's files. Now
   only one backend rebuilds at a time, and temporary files have per-backend names.
3. **Cache files were left behind or lost.** This happened on a standby that replayed two folds,
   after a cancelled rebuild, for an index in another tablespace, after DROP INDEX or DROP
   DATABASE, and for temporary indexes. Cache names now carry the index's OID, tablespace and
   file number, and the sweep checks `pg_class`.
4. **The cache file had no checksum.** A damaged file stayed in use. Each file now ends with a
   64-bit checksum, which a backend checks when it maps the file.
5. **`idx_scan` stayed 0.** calipers now counts its scans as other access methods do.

### Four shards: `lab/vec/shards.py`

Cohere 1M split by `id % 4` over four Postgres nodes on this machine (250k rows each), with
4 client threads. Each client sends every query to the four shards at once and merges their top
10. All five processes share the 4 cores, so the numbers compare engines in one layout. They do
not show what four machines would give.

| | calipers | HNSW |
|---|---|---|
| build, per shard (all four at once) | 38 to 49 s, 146 MB | 598 to 612 s, 976 MB |
| ~0.99 recall | 0.9923 at 569 queries/s, 1.64 ms median | 0.9900 at 170 queries/s, 7.70 ms |
| ~0.96 recall | 0.9743 at 510 queries/s | 0.9593 at 439 queries/s |
| exact | 1.0000 at 196 queries/s, 7.2 ms | 0.9940 at 108 queries/s, 12.4 ms |

calipers's throughput stays at 490 to 580 queries/s from 16 to 256 probes. So the Python client
(16 connections in threads) limits it, not the index.

Through a postgres_fdw coordinator (a table partitioned by `id % 4` whose partitions are foreign
tables on the shards), 0 of 100 queries differ from the exact global top 10. ORDER BY is pushed
to each shard, but LIMIT is not pushed below the Merge Append. So each shard streams rows in
batches of 100, with their 768-float vectors, and a query takes 126 ms. That cost belongs to
postgres_fdw, not to the index. An application that queries each shard gets the scatter-gather
numbers above. Citus also sends the LIMIT to each shard. We ran it later, on one computer (JOURNAL P173).

Within postgres_fdw, a function on the coordinator can send the LIMIT down. `nearest(q, k)` (in
`lab/vec/shards.py`) is a UNION ALL of `ORDER BY embedding <=> q LIMIT k` on each foreign
partition, ordered and cut to k. postgres_fdw pushes ORDER BY and LIMIT to a foreign table queried
alone. Over the same four shards, at calipers's default (exact) setting:

| query | differing from the exact top 10 | median | p95 |
|---|---|---|---|
| `SELECT ... FROM items ORDER BY embedding <=> q LIMIT 10` | 0 of 100 | 106.8 ms | 140.1 ms |
| `SELECT ... FROM nearest(q, 10)` | 0 of 100 | 29.6 ms | 38.0 ms |

The shards are still queried one after another: the Limit node above each foreign scan rules out
an async Append. And each shard sends its rows' vectors as text, because postgres_fdw computes the
distance on the coordinator.

### Inserts into a 1M index

10,000 single-row inserts into an index built on Cohere 1M's first 990,000 rows:

| | calipers | HNSW |
|---|---|---|
| build | 65 s | 667 s |
| one-row insert | 0.447 ms | 8.84 ms |
| query after the inserts | 0.9713 in 0.78 ms | 0.9880 in 5.84 ms |

This is the first measurement of HNSW's insert cost at 1M. On the laptop, its 990k build did not
fit in memory.

The 10,000 rows stay below the fold line (an insert folds when the rows not yet folded pass both
10,000 and a sixteenth of the folded ones: 61,875 here), so no fold ran, and calipers's 0.447 ms
leaves the fold out. HNSW's 8.84 ms includes all its index work. In the build measured, the insert
that crosses the fold line runs the fold itself, which rewrites the whole cache (at 10M, a fold of a
cache that had left memory took 27.7 to 30.1 s: see "When the cache is not all in memory"). Folds
now run in a background worker; the next section measures inserts across folds.

### Writes under load: `lab/vec/writes.py` (pg_calipers 71c8064 and 73fc85b)

The question: is calipers fast only when nothing writes? Three clients insert Cohere's rows 800,000
to 999,999, one row a transaction, into an index built on the first 800,000, while one client
queries all the while. fsync, synchronous commit and full page writes are on; x86, 4 cores, one
virtual disk. For calipers, the insert that reaches the fold line hands the fold to a background
worker and goes on (`calipers.background_fold`, on by default; off, the insert folds and waits, as
before). Two runs, each in one session; compare engines within a run, not across runs (VectorChord's
query median was 2.57 ms in run A and 4.07 ms in run B):

| run | engine | rows/s | insert p50 / p99 / max ms | inserts over 100 ms / 1 s | query p50 / p99 / max ms during the inserts | recall after |
|---|---|---|---|---|---|---|
| A (71c8064) | calipers, folds in a worker | 3,006 | 0.85 / 2.1 / 622 | 40 / 0 | 0.90 / 1.7 / 51 | 0.9727 |
| A | calipers, the insert folds | 3,074 | 0.85 / 1.9 / 1,304 | 28 / 3 | 0.92 / 1.7 / 44 | 0.9727 |
| A | VectorChord (probes 80) | 4,210 | 0.64 / 2.2 / 266 | 3 / 0 | 2.57 / 4.2 / 9 | 0.9617 |
| A | HNSW (ef_search 160) | 876 | 3.28 / 6.6 / 140 | 15 / 0 | 3.21 / 5.1 / 26 | 0.9760 |
| A | PRISM (nprobe 160) | a writer failed | 0.35 / 1.3 / 252 | 2 / 0 | 2.77 / 4.3 / 8 | not measured |
| B (73fc85b) | calipers, folds in a worker | 2,679 | 0.98 / 2.5 / 478 | 23 / 0 | 1.11 / 2.2 / 269 | 0.9727 |
| B | calipers, the insert folds | 2,754 | 0.94 / 2.3 / 1,514 | 21 / 3 | 1.10 / 2.2 / 65 | 0.9727 |
| B | VectorChord (probes 80) | 3,710 | 0.72 / 2.5 / 224 | 6 / 0 | 4.07 / 6.9 / 15 | 0.9670 |

- calipers's queries stay the fastest while rows go in: 0.90 to 1.11 ms in median and 1.7 to 2.2 ms
  at p99, against 2.57 to 4.07 and 4.2 to 6.9 for VectorChord at lower recall. An earlier run gave
  a p99 of 18.2 ms: every query that followed an insert copied the backend's whole unfolded delta
  (18.9 ms at 48,000 unfolded rows). pg_calipers 71c8064 adds the new rows in place (1.0 ms at every
  size; `lab/vec/delta_cost.py`).
- **VectorChord inserted 38% to 40% more rows a second; after the change below, 20%.** The gap is
  CPU in the insert. One client, one row a transaction, into the 800k index
  (`lab/vec/insert_profile.py`): with `synchronous_commit` off, calipers took 0.41 to 0.46 ms a row
  and VectorChord 0.18; with it on, 0.69 to 0.70 and 0.51. perf put 21% of calipers's insert in
  ranking the index's 15,623 centres to choose the new row's list, and 17% in the 768 by 768
  rotation of the row. calipers 96c9304 (pg_calipers 9c9dca9) bounds each centre's rank from its
  first 64 coordinates and ranks whole only the centres whose bound can reach the best: the same
  list as before, from 1.25 MB of reads in place of 2.25 MB (journal P47). In turn, one client,
  `synchronous_commit` off, three turns: 0.360 to 0.403 ms a row, against 0.428 to 0.446 before and
  VectorChord's 0.269 to 0.312. With three writers (one run, `WRITES_MAX_WAL=2GB` for the disk
  here): 2,771 rows a second against VectorChord's 3,336, 36 and 6 inserts over 100 ms, and the
  queries during the inserts at 1.09 ms median against 4.32. A row inserted alone still costs calipers
  more: its rotation reads the 2.36 MB basis. A statement that inserts many rows now encodes them
  together, and loads them faster than VectorChord does (next section).
- **The slow inserts wait on the WAL, not on the index.** With `WRITES_SAMPLE=1`, `writes.py` reads
  `pg_stat_activity` every 10 ms. In a calipers run (39 inserts over 100 ms, in 8 bursts), every
  sample of a slow insert taken after it had run 50 ms found it waiting for the `WALWrite` lock or
  in `WalSync`: for a commit's fsync, its own or another's. They come in bursts at two kinds of
  times:
  - **Within a second of a fold.** The fold's new cache file (770 MB at 1M rows) goes to the same
    disk, and a commit's fsync waits behind it. pg_calipers 73fc85b writes the file out in 8 MB
    pieces as the fold fills it, each piece on disk before the next starts. Inserts over 100 ms
    near a fold went from 21 (run A) to 12 (run B), and the slowest of them from 245 to 213 ms.
  - **About every 30 s, for every engine.** The kernel writes out pages dirtied 30 s before
    (`vm.dirty_expire_centisecs` = 3000, the default). HNSW's bursts came at 34.5, 65.2, 95.9,
    126.6, 157.3 and 188.3 s into its run; VectorChord's at 35.5 s (run A) and at 6.0 and 32.6 s
    (run B); calipers's at 30 to 31, 35 to 36 and 66 to 67 s. calipers's slowest insert in each run
    came in one of these: 622 ms (A) and 478 ms (B), and it has more slow inserts in them than
    VectorChord; we have not measured why. We left the kernel's settings at their defaults for
    every engine; `vm.dirty_background_bytes` is the usual setting to make these flushes smaller.
- With the insert folding (`calipers.background_fold` off), 3 inserts in each run took over 1 s
  (1.3 to 1.5 s): the fold itself. With the worker, none did.
- **PRISM loses rows when several sessions insert.** In 2 of 2 runs, one of its three writers
  failed within its first 100 inserts: `unexpected data beyond EOF in block ...`. pg_vectorsearch
  (b7cef3d) takes a new index page with `ReadBufferExtended(P_NEW)` and no relation extension lock
  (`src/pg/bufstorage.c`, `pg_new_page`). Since PostgreSQL 16, `P_NEW` skips that lock, so two
  inserts can be handed one block: PostgreSQL raises the error above only when the first has
  already written the page; otherwise both write it. `lab/vec/prism_race.py` builds an index on
  100k rows, inserts 60,000, then searches for each inserted row by its own vector at nprobe
  10,000 (every list) and looks for its tid in the posting pages (`prism_tids_clusters`):

  | writers | rows the search cannot find | rows gone from the posting pages | failed inserts |
  |---|---|---|---|
  | 1 | 0 of 60,000 | 0 | 0 |
  | 3 | 1,692 of 60,000 | 13 | 0 |
  | 8 | 1,040 of 59,999 | 14 | 1 (`buffer io ... is not owned by resource owner Portal`) |

  With three writers, 2.8% of the inserted rows became unreachable and no client saw an error.
  The same test (`RACE_ENGINE`), each engine searched as fully as it can be: calipers (exact) and
  VectorChord (all 2,000 lists) found every row with one writer and with eight. HNSW at ef_search
  1,000 missed 11 and 7 inserted rows (and 7 and 8 of 1,000 built rows) with one and eight
  writers: the graph's own misses, not the writers'.
- **A review of the fold worker** (journal P42). An agent looked for the faults a competitor's
  engineer could find in it, and the test suite then found one more. The ones below are fixed, in
  pg_calipers 7a7eedf and in 027445c with calipers bfafce5, each with a part of `once.py` W2; three
  minor ones are left, with the reasons in P42.
  - The worker kept the default SIGTERM handler for background workers, which exits inside the
    handler: a PANIC if it lands in a WAL insert. It now ends at its next check for interrupts.
  - A worker queued for the fold lock behind autovacuum (whose cleanup folds) made autovacuum
    cancel itself after `deadlock_timeout`. Workers and inserts no longer wait in that queue.
  - `sync_file_range` with `WAIT_AFTER` takes a write error from the file, so the final `fsync`
    returned 0 and a fold could publish a cache file the disk never held. Each call's result is
    now checked.
  - The workers had no cap of their own; `calipers.max_fold_workers` (default 2) caps them.
  - A thread the extension could not start, and Postgres's signals delivered to the extension's
    threads, are now handled; a fold worker holds off `DROP DATABASE` for up to 5 s, as a session
    does (documented).
  - A fold did not look for interrupts while it wrote its cache file (7 GB at 10M rows), so a
    cancel or a shutdown waited for the fold's end. It now looks every 8,192 rows. Terminated in
    their folds, 6 of 6 workers were gone in 0.02 to 0.03 s; a fold under `statement_timeout`
    stopped 0.05 s after it, changed nothing and left no file.

### Bulk loads: `lab/vec/bulkload.py` (pg_calipers 414e00f, calipers 3113c4e)

The question: is calipers slow to load? Into a table of Cohere's first 800,000 rows (`halfvec`), with
its index built, one session adds 50,000 rows by `COPY` (binary), 50,000 by one
`INSERT ... SELECT` from a staging table, and 50,000 by `INSERT ... VALUES` of 100 rows a statement.
After each calipers load, 20 queries by the index are compared with a sequential scan. fsync and
synchronous commit on; x86, 4 cores. Engines in turn, two turns:

| ms a row | calipers before (9c9dca9) | calipers, rows encoded 32 at a time | VectorChord |
|---|---|---|---|
| `COPY` | 0.122 to 0.124 | 0.069 to 0.076 | 0.082 to 0.090 |
| `INSERT ... SELECT` | 0.114 to 0.122 | 0.064 to 0.073 | 0.074 to 0.087 |
| `INSERT` of 100 `VALUES` | 0.187 to 0.192 | 0.120 to 0.137 | 0.124 to 0.142 |
| queries that differ from a sequential scan | 0 of 20 | 0 of 20 | not checked |

(The middle and right columns hold two pairs of turns: the scratch run that also timed the build
before, and `bulkload.py`'s rows in `results/log.tsv`.)

- **What changed.** Encoding a row reads the index's 2.36 MB basis and the 1.25 MB of its centres'
  leading coordinates; in a `COPY` that was 62% of the backend's samples. calipers 3113c4e adds
  `encode_many`, which gives each row the same codes and list as `encode`, bit for bit, and reads
  those bytes once for many rows: 45 to 58 us a row in batches of 32, against 91 to 102 alone.
  pg_calipers 414e00f keeps the rows a statement inserts waiting in the backend and encodes them 32 at
  a time.
- **What it does not give up.** A waiting row is in the index before anything could look for it:
  when the statement is done with the index (`aminsertcleanup`), before a query starts in that
  backend that names its table (a trigger's, a function's), before any query that may start
  parallel workers, before a scan of the index, and before commit or `PREPARE`. Other sessions
  cannot see an uncommitted row in any case. A savepoint that rolls back drops its waiting rows.
  An error while encoding puts the rows not yet filed back to wait, so a subtransaction's handler
  that catches it cannot lose them: the statement that inserted them fails, as it did before.
  `check.sql` tests each case (an `AFTER ROW` trigger's queries with 13 rows waiting, the same
  through a function in a parallel worker, a function called by `INSERT ... SELECT`, failures in
  savepoints, `COPY`), and each of five mutations of the code fails one of the tests. 164 of 164
  comparisons give 0 differences.
- **What it costs.** A statement whose rows each call a function that queries the table has its
  rows encoded one at a time, as before. One row a transaction (`synchronous_commit` off): 0.336 to
  0.352 ms a row against 0.331 to 0.339 before, in turn (1% to 4% slower in both turns, within the host's drift);
  VectorChord, 0.236 to 0.246 in the same turns.

### Created empty, then loaded: `lab/vec/grow.py` (pg_calipers 414e00f, 8db0c8b, bfabb4a and c42c831)

The question: a schema migration or an ORM often creates the index while the table is empty, and
the rows come later. Does each index stay fast? For each engine: `CREATE TABLE` and its index on
the empty table, then Cohere's first 800,000 rows (`halfvec`) by `INSERT ... SELECT`, 50,000 a
transaction. Then recall@10 for 300 queries against the exact top 10, and the median time of 300
other queries, one client. Then the index is dropped and created again, with the same sweep: the
same rows, indexed after the load. x86, 4 cores.

| | load into the index | build after the load | index created first | index built after the load |
|---|---|---|---|---|
| calipers, no rebuild (414e00f) | 51 s | 69 s | 0.983 in 1.97 ms; 0.995 in 2.43 | 0.972 in 0.87 ms; 0.997 in 1.39 |
| calipers, rebuilt by its worker (8db0c8b) | 108 s, then 36 s for the last rebuild to end | 55 s | 0.979 in 0.79 ms; 0.9993 in 1.02 | 0.972 in 0.68 ms; 0.997 in 0.89 |
| HNSW | 3,030 s | 202 s | 0.974 in 5.17 ms; 0.985 in 10.1 | 0.974 in 4.31 ms; 0.984 in 7.93 |
| VectorChord | 407 s | 124 s | 0.975 in 399 ms; 0.990 in 397 | 0.964 in 3.56 ms; 0.985 in 6.25 |

- **Why calipers was slow.** A build makes one list for every 64 rows the table has, and rows added
  later go to those lists. Created empty, the index makes its lists at its first 10,000 rows (156
  lists), so at 800k each list holds about 5,000 rows.
- **The rebuild (pg_calipers 8db0c8b).** After a fold, an index that holds `calipers.reindex_growth`
  times its build's rows (4 by default; 0 turns it off) is rebuilt by a background worker with
  Postgres's own `REINDEX INDEX CONCURRENTLY`. Inserts and queries go on meanwhile. Here the worker
  rebuilt the index at 43k rows (75 s, since the REINDEX added the 300k rows inserted meanwhile)
  and at 363k rows (61 s; its lists then came from 400k). At 800k the index held twice its build's
  rows, under 4, so no third rebuild ran. One rebuild runs at a time on a server. It skips indexes
  of temporary tables, indexes whose `lists` the user named, and standbys. It does not start
  without room on the disk for 1.25 times the cache.
- **Why 4.** The same load into indexes built on part of the rows, with the rebuild off: built on
  400k (2 times), 0.979 in 0.74 ms and 0.9993 in 1.07; built on 200k (4 times), 0.972 in 0.71 ms
  (probes 128) and 0.990 in 0.87. Fresh builds in the same runs: 0.972 in 0.72 to 0.79 ms and
  0.997 in 1.05 to 1.19. So at 4 times its build, the index was as fast at equal recall. (We wrote
  here that on that index `calipers.recall = 0.95` chose more probes than it needed, at 0.87 ms. It
  did not: it searched 128 lists, as probes 128 did a second before, and found the same 0.972.
  The two searches are the same, so the 0.87 against 0.71 ms is timing noise. See "What
  `calipers.recall` finds".) From empty, at 80 times, it was 1.75 to 2.3 times as slow.
- **Queries during a rebuild** (`lab/vec/rebuild_impact.py`, Cohere 800k built on 200k, clients
  that query without pause, `calipers.recall = 0.95`, 30 s before each rebuild). The clients are Python, and 4 of them on 4
  cores are limited by the client, not the server.

  | clients, build threads | q/s and p99 before | during the automatic rebuild | before, again | during `REINDEX CONCURRENTLY` by hand |
  |---|---|---|---|---|
  | 2, default | 2,472; 1.51 ms | 2,445; 2.37 ms (88 s) | 2,232; 1.63 ms | 2,195; 3.12 ms (98 s) |
  | 4, default | 3,641; 3.55 ms | 3,807; 4.64 ms (140 s) | 3,809; 3.37 ms | 4,119; 4.42 ms (129 s) |
  | 4, one (`max_parallel_maintenance_workers = 0`) | 3,912; 3.24 ms | 3,674; 3.26 ms (154 s) | 3,685; 3.51 ms | 3,849; 3.08 ms (150 s) |

  The rebuild did not cut queries a second. It raised p99 by 0.9 to 1.1 ms, no more than the
  same REINDEX by hand (1.0 to 1.5 ms), and not at all with a one-thread build, which took 10%
  longer. (Measured on 8db0c8b; bfabb4a and c42c831 change how the worker starts, locks and
  connects, not the REINDEX.) Each rebuild, automatic or
  by hand, had one query of 0.5 to 0.7 s, at the swap or just after it. We did not find its
  cause.
- **What it gives way to.** The rebuild holds the table's `ShareUpdateExclusiveLock`, as every
  `REINDEX CONCURRENTLY` does. The worker takes it, and the index's, only when both are free; it
  asks each second for up to 10 minutes, and never stands in the lock's queue. The worker is
  marked as autovacuum's workers are. So a session that waits `deadlock_timeout` for that lock (an
  `ALTER TABLE`, a manual `VACUUM` or `ANALYZE`, a `CREATE INDEX`) cancels the rebuild. The
  worker then drops the invalid index that the REINDEX left, and tries again 1, 2 and 4 minutes
  later. After the fourth failure, the index waits an hour for a fold to try it again. A session
  that does not wait `deadlock_timeout` (a `NOWAIT` lock, or a `lock_timeout` below it) fails
  instead, as it does against autovacuum or a REINDEX by hand. The worker connects as the table's
  owner, so the owner, a superuser or a member of `pg_signal_backend` can cancel it. `once.py`
  tests this:
  - **A1.** Created empty and loaded to 100k rows by three writers, while a reader compared the
    index's exact answers with a sequential scan: rebuilt by the worker, 0 differences during and
    after, on the primary and on a streaming standby.
  - **A2.** A rebuild that waits for a lock, with `deadlock_timeout` 200 ms: an `ALTER TABLE`
    ended in 0.21 s. The worker dropped the REINDEX's leftover and rebuilt the index on its retry
    a minute later, with 0 differences.
  - **A3.** No rebuild for named lists, a temporary table, or `calipers.reindex_growth = 0`.
  - **A4.** No user transaction is a deadlock victim (`deadlock_timeout` 1 s, as shipped). (1) One
    transaction loads rows past the line, folds, waits 1.5 s, then runs `ANALYZE` and `ALTER
    TABLE`. (2) Session B inserts a row and stays open; a rebuild starts and waits for B; B then
    runs `ANALYZE` and `ALTER TABLE` and commits. On 8db0c8b, transaction (1) failed with
    "deadlock detected". On bfabb4a and c42c831, both committed. In (2), B's statements took
    0.21 s on bfabb4a and 0.59 s on c42c831, which looks for deadlocks each half
    `deadlock_timeout` and not each 100 ms. The worker took the deadlock error, dropped its
    leftover and rebuilt the index a minute later.
  - **A5.** `ALTER DATABASE ... SET` of `transaction_timeout` 300 ms, `lock_timeout` 50 ms,
    `statement_timeout` 100 ms and `default_transaction_read_only`, with a transaction that holds
    the rebuild up for 2 s. On 8db0c8b the rebuild stopped on the lock timeout, the worker's
    connection was ended by the transaction timeout, and an invalid `_ccnew` index was left. On
    bfabb4a the index was rebuilt, and an event trigger on `ddl_command_end` saw its `REINDEX`.
  - **A6.** The table belongs to a `NOLOGIN` role. A login role in `pg_signal_backend`, not the
    owner and not a superuser, cancels the waiting rebuild with `pg_cancel_backend`. On c42c831
    the cancel worked; the event trigger saw the worker's `DROP INDEX` and `REINDEX` as the
    owner; the worker rebuilt the index a minute later, with 0 differences.
- **Faults a review found, and fixed in bfabb4a.** A sub-agent read the worker against the
  Postgres 18 source. Its findings, each now fixed:
  - The worker started at the fold, inside the transaction that grew the index, and REINDEX
    CONCURRENTLY waits for every transaction that writes to the table. If that transaction then
    ran `ANALYZE` or DDL on the table, it closed a cycle, and Postgres failed the user's
    transaction (A4). The worker now starts when that transaction commits, and checks for
    deadlocks 1 ms into each of its lock waits and every 100 ms after (each half
    `deadlock_timeout` since c42c831), so it finds any cycle first and gives way.
  - The database's and role's settings reached the worker (A5). It now overrides the settings
    autovacuum overrides, with a 1 h `lock_timeout`.
  - Started from a vacuum, the worker could wait in the table's lock queue behind that vacuum and
    cancel it. It now never queues for a lock.
  - A second cancel that came while the worker logged the first could end the worker and leave
    the leftover. Cancels now act only inside a statement.
  - Names were read as UTF-8, and the leftovers were listed with a snapshot taken before the lock.
    Names are now the catalog's bytes, and each step checks that a name still names its index.
  - The worker's statements did not fire event triggers or utility hooks (pgaudit). They now run
    through a portal and `ProcessUtility`, as a client's statements do.
- **Faults a second review found, and fixed in c42c831.** A second sub-agent read bfabb4a:
  - When the `DROP INDEX CONCURRENTLY` of one leftover failed, its rollback let go of the
    worker's session locks. The worker went on to the next leftover and waited in the table's
    lock queue, where later sessions waited behind it. It now stops at the first failed drop,
    checks that it still holds the table, and takes each leftover's lock only when it is free.
  - The worker connected as the bootstrap superuser: only a superuser could cancel it, and event
    triggers saw a superuser's statements. It now connects as the table's owner (A6), and leaves
    an index alone whose owner changed after the fold.
  - A `synchronous_commit` set on the database could make each of the REINDEX's commits wait for
    a synchronous standby, where a cancel is only a warning. A user's `ALTER TABLE` would then
    wait as long as the standby was away. The worker now always commits without that wait.
  - With `deadlock_timeout` below 100 ms, a user's own deadlock check could come before the
    worker's (each 100 ms), and fail the user. And each check takes all 16 lock-table partition
    locks: 36,000 checks in an hour's wait. The worker now checks each half `deadlock_timeout`
    (5 ms to 1 s; 7,200 an hour at the default).
  - A session that does not wait `deadlock_timeout` (`NOWAIT`, or a lower `lock_timeout` or
    `statement_timeout`) fails against the rebuild. Not changed, as it fails the same way against
    autovacuum; the docs no longer say "never".
  - Not changed, and now in the README: the first use of each of pg_calipers's shared tables in a
    server's run makes a dynamic shared memory segment. If parallel queries hold every slot at that
    moment, that statement fails with "too many dynamic shared memory segments" and rolls back.

  On c42c831, once.py passes 77 of 77 in one run, A1 to A6 among them; `check.sql`, with the
  library preloaded, has 0 of 160 counts differing.
- **A fault found on the way.** The first build of the worker crashed the server with a
  segfault (once.py A2) when it dropped a REINDEX's leftover with `DROP INDEX CONCURRENTLY`. That
  statement commits inside `RemoveRelations`, and its list of objects to drop was in the
  transaction's memory, which the commit freed. The worker now runs each statement in a memory
  context of its own that is also `PortalContext`, as a portal does. A test of the first design
  also showed that a load which ends with `ANALYZE` cancels the rebuild. So the worker now tries
  again by itself, and does not wait for a fold an hour later.
- **What it costs.** The load took 108 s rather than 51, as the rebuilds shared the 4 cores, and
  no cost limit slows them down. During a rebuild the disk holds two caches. Rows added after a
  build are kept in the index's pages, about 630 bytes a row here, until the next build: 490 MB of
  pages after the load from empty without a rebuild, 247 MB with lists from 400k, and 16 MB
  after a build (plus the cache file). HNSW's index is 1,562 MB; VectorChord's 166 to 182 MB.
- **The others.** HNSW created first was as good as HNSW built after the load (0.974 in 5.17 ms
  against 4.31), but its load took 3,030 s: 28 times calipers's with the rebuilds and 59 times
  without. VectorChord created empty answered in 233 to 399 ms, 63 to 170 times its time after a
  build, until a `REINDEX`.
- **Loaded topic by topic (pg_calipers 347dfe5, `ORDER=topic`).** pg_calipers 347dfe5 also rebuilds
  an index when the rows a fold adds went to lists 4 times as long as the build's (see
  "Re-embedding in place"). Does that rebuild again and again when rows arrive one topic at a
  time? The rows were grouped by the nearest of 32 k-means centres and loaded topic after topic,
  50,000 a transaction. Built on 200k and loaded to 800k, the index was rebuilt once, at 800k rows
  (4.0 times the build's), as when loaded by id: when later rows are like the build's, each list
  gets its share at once and ends at the table's growth. Created empty, it was rebuilt three
  times: at 41,808 and 306,784 rows by growth, and at 800k by the new rule, as the build at 350k
  had seen only the first topics and the rows of the later ones went to lists 5.3 times as long
  (by growth alone, the next rebuild would have waited for 1.4M rows). The final indexes found
  0.969 and 0.996 at targets 0.95 and 0.99, as a build after the load did; the drift between
  runs (0.63 to 0.94 ms for the same index at 0.95) hides any difference in time. VectorChord
  loaded topic by topic onto a build on 200k matched its build after the load (0.984 at 160
  probes). Details in JOURNAL P67.

### What `calipers.recall` finds: `lab/vec/recall_pick.py`

The build measures the share of the true 10 nearest that 1, 2, 4, ... lists find, with up to 200
of the index's own rows as queries, and `calipers.recall` searches the first count that reached the
target. That count can be twice the one the target needs in the table, so a target of 0.95 found
0.972 on Cohere 800k. We tried to read the count between the two measured counts, on a straight
line in the logarithm of the count, and compared both picks on one index, in turns (one client,
Cohere's query set, recall@10 against the exact top 10). Both ran on a build of c42c831 that read
between the counts; the first count ran as `calipers.probes`, which is the same search as
c42c831's `calipers.recall`:

| Target | 800k, first count: lists, recall, ms | 800k, between: lists, recall, ms | 10M, first count | 10M, between |
|---|---|---|---|---|
| 0.80 | 16, 0.773, 0.62 | 14, 0.762, 0.51 | | |
| 0.85 | 32, 0.844, 0.54 | 25, 0.819, 0.50 | | |
| 0.90 | 64, 0.900, 0.72 | 50, 0.881, 0.65 | | |
| 0.93 | 128, 0.946, 0.74 | 87, 0.923, 0.67 | 128, 0.900, 2.25 | 113, 0.893, 1.90 |
| 0.95 | 256, 0.972, 0.74 | 144, 0.951, 0.69 | 256, 0.955, 2.98 | 162, 0.911, 1.86 |
| 0.97 | 512, 0.985, 0.92 | 278, 0.974, 0.83 | 512, 0.982, 4.97 | 267, 0.961, 2.64 |
| 0.99 | 1024, 0.997, 1.11 | 711, 0.992, 1.03 | 1024, 0.997, 7.47 | 627, 0.986, 4.91 |

800k: a fresh build (12,500 lists), 300 queries, median of 3 rounds. 10M: the
`calipers_sqrt_int8` index (12,649 lists), 100 queries, 1 round, the table's rows read from a disk
that served about 12 reads a second. The table is optimistic for Cohere's queries where few lists
are searched: at 800k, 0.814 at 16 lists against 0.773 found; at 10M, 0.9405 at 128 lists against
0.900. So the count between missed every target at 10M, by up to 0.04, though it was 1.1 to 1.9
times faster. We kept the first count: its margin held every target from 0.95 up on both. Below
0.95, with no filter, both picks can miss. The README of pg_calipers (b0a832d) now gives these
numbers, and says to check a target against the exact answer (`calipers.recall = 1`).

### Per-query recall: `lab/vec/recalldist.py` and `recallspread.py` (library bdf461ec, Faiss 1.16.1)

A mean recall of 0.95 can hide queries that find 5 of their 10 nearest rows or fewer. Both scripts
run Cohere 1M's first 1,000 queries and score each against the dataset's true top 10; nothing is
timed. calipers runs in Postgres (index `cohere_1m_calipers`; at the default, exact search, every query
found 10 of 10). The benchmark cluster has no HNSW index on Cohere 1M, so the rivals are built in
memory by Faiss: HNSW with M 16 and efConstruction 100 (Qdrant's defaults), HNSW with M 32 and
efConstruction 200, and plain IVF with 4,000 lists. Pairs at nearly equal mean (JOURNAL P120 has
all of them):

| Mean near | Engine, setting | Mean | Queries at ≤ 5 of 10 | Below 10 of 10 | 1st percentile | Worst |
|---|---|---|---|---|---|---|
| 0.90 | calipers, `calipers.recall` 0.85 | 0.9041 | 4.9% | 41.8% | 0.3 | 0.1 |
| | HNSW M16, ef 48 | 0.9027 | 7.9% | 31.8% | 0.0 | 0.0 |
| 0.94 | calipers 0.9 | 0.9443 | 1.5% | 29.5% | 0.5 | 0.2 |
| | HNSW M16, ef 100 | 0.9401 | 3.9% | 23.5% | 0.3 | 0.0 |
| | HNSW M32, ef 32 | 0.9389 | 4.0% | 24.9% | 0.3 | 0.0 |
| 0.97 | calipers 0.95 | 0.9703 | 0.1% | 18.9% | 0.7 | 0.4 |
| | HNSW M16, ef 256 | 0.9703 | 1.1% | 16.0% | 0.5 | 0.3 |
| | HNSW M32, ef 64 | 0.9711 | 1.8% | 13.9% | 0.4 | 0.2 |
| | IVF, nprobe 128 | 0.9727 | 0.4% | 17.4% | 0.7 | 0.4 |
| 0.986 | calipers 0.97 | 0.9864 | 0.1% | 10.5% | 0.8 | 0.5 |
| | HNSW M32, ef 160 | 0.9877 | 0.7% | 6.3% | 0.6 | 0.3 |
| | IVF, nprobe 256 | 0.9885 | 0 | 8.7% | 0.8 | 0.6 |
| 0.995 | calipers 0.99 | 0.9953 | 0 | 3.8% | 0.9 | 0.6 |
| | HNSW M32, ef 400 | 0.9951 | 0.2% | 3.3% | 0.9 | 0.5 |

At equal mean, HNSW misses fewer queries but misses some of them badly: below a mean of 0.961
its worst query found none of its 10. calipers misses more queries by one or two rows, as plain IVF
does, and few by half. Every `calipers.recall` target found more than it asked for on this table
(0.85 found 0.904; 0.95 found 0.970; 0.99 found 0.9953), but the target is for the mean: no
setting bounds one query. The comparison is at equal mean recall, not equal time; HNSW here is
Faiss's build, not pgvector's or Qdrant's.

### Drift: rows and queries from another part of the space (`lab/vec/drift.py`, pg_calipers ed52090 and bf143b4; 347dfe5 to 1dc1296 below)

Cohere 800k (`halfvec`), split along the rows' first principal component: side A is the 400k rows
of lowest rank, side B the others, the half that differs most from side A. Of 500 queries, 240 lie
on side B. Recall is over those 500, times over 500 others, one client. Three phases for each
engine: the index built on side A alone, with side B's queries from outside the rows (query
drift); side B then inserted into that index, 50,000 rows a transaction (data drift); and the
index built again on all rows. HNSW is m 16, ef_construction 200. VectorChord is writes.py's (2,000
lists, `rerank_in_table = true`, epsilon 1.9), not the scorecard's, and its sweep stopped at probes
160 with side-B recall still rising. Each engine ran in its own window, one run, one client.

| Engine, setting | Side A only: recall A / B, B median ms | Side B loaded: recall B, B median ms | Load of side B, wall (CPU of all cores) |
|---|---|---|---|
| calipers `calipers.recall` 0.95 | 0.9485 / 0.903, 0.75 | 0.9875, 0.71 | 23.5 s (38 s) |
| calipers `calipers.recall` 0.99 | 0.9935 / 0.983, 1.03 | 0.9992, 1.16 | |
| HNSW ef_search 160 | 0.983 / 0.932, 4.77 | 0.9929, 5.38 | 2,852.8 s (see below) |
| HNSW ef_search 320 | 0.9915 / 0.969, 7.61 | 0.9946, 8.57 | |
| HNSW ef_search 640 | 0.9954 / 0.985, 20.5 | 0.9958, 17.3 | |
| VectorChord probes 80 | 0.934 / 0.886, 2.36 | 0.975, 5.53 | 25.7 s (29 s) |
| VectorChord probes 160 | 0.971 / 0.935, 3.75 | 0.986, 10.15 | |

- Query drift costs every engine recall, the graph too: HNSW at ef_search 40 went from 0.920 on
  side A to 0.7825 on side B. On side B calipers's 0.983 in 1.03 ms was 7 times faster than HNSW's
  0.969 at ef_search 320 (7.61 ms); HNSW passed 0.983 only at ef_search 640 (0.985 in 20.5 ms, a
  point slower than the same setting on 800k rows, so we do not quote a ratio for it). The highest
  VectorChord setting we ran gave 0.935 in 3.75 ms, recall still rising.
- Data drift did not cost calipers recall: its targets held on both sides. Its load took 23.5 s of
  wall time, with folds on other cores (38 CPU seconds), against VectorChord's 25.7 s (29). HNSW
  took 2,852.8 s, about 140 rows a second; pg_calipers builds and test runs on one core shared the
  machine for part of it, so this is an upper bound (in P48 HNSW loaded about 260 rows a second
  into an empty index). VectorChord's searches for side-B queries were 1.5 to 1.8 times slower than
  after a rebuild, since its side-A lists took the new rows; side-A queries were not slower.
- After the load calipers's index was 241 MB of pages and a 449 MB cache, VectorChord's 159 MB, and
  HNSW's 1,562 MB.
- Builds of all 800k: calipers 51.4 s, VectorChord 112.4 s, HNSW 499.8 s.

With the build's table, `calipers.recall` missed its targets under query drift (0.870, 0.927 and
0.988 overall for 0.9, 0.95 and 0.99): the table is measured with the index's own rows (up to 200)
as queries. After the rebuild it missed 0.9 and 0.99 (0.895 and 0.985) for two reasons: at 0.99
the table was optimistic (512 lists: 0.991 in it, 0.986 on real queries), and at 0.9 it was right
(64 lists: 0.902 in it, 0.903 on the sample) but has no margin, so another set of queries found
0.895. `calipers_calibrate(index, queries)` measures the table again on a sample of real queries and
stores, for each count, the mean share less two standard errors. Here it ran on the 500 timing
queries (none of the recall queries), in 12.5 to 21 s. (After review, pg_calipers 4e4ee6d stores the
smaller of that and a Wilson lower bound on all hits pooled, so a count where every query found
every neighbor stores less than 1. It also records k, and only the table's owner may calibrate.
The runs below came before that change. The Wilson bound is the lower one only where nearly every
query finds every neighbor, so it can move a count only near a share of 1; `calsplits.py` applies
the new rule to 20 splits.)

| Phase | Build's table: 0.9, 0.95, 0.99 found | Calibrated | Side B, calibrated |
|---|---|---|---|
| Side A only | 0.870, 0.927, 0.988 | 0.927, 0.968, 0.9986 | 0.903, 0.958, 0.9975 |
| Side B loaded | 0.938, 0.970, 0.9964 | 0.938, 0.970, 0.9964 | 0.965, 0.9875, 0.9992 |
| Rebuilt | 0.895, 0.965, 0.985 | 0.939, 0.965, 0.995 | 0.970, 0.984, 0.9975 |

On this one held-out set of 500 queries, mixed like the sample, every target held, overall and on
side B; the smallest margin was 0.003 (side B at 0.9: 0.9029). One part of the mix missed: after
the rebuild, side A alone found 0.948 at 0.95. The bound makes the mean over all such queries reach
the target at about 97.5% confidence; another set of 500 would fall short about 8% of the time.
The cost is lists: up to twice as many, where the build's table was optimistic and also where the
margin takes a count below the target (after the rebuild at 0.9: 0.903 on the sample, 0.889
stored). Under query drift at 0.99 the median rose 0.3 to 0.8 ms in two runs, and the p95 1.0 to
1.6 ms. A first version that stored the plain mean missed 0.9 by sampling error (0.894 and 0.895).
Details in JOURNAL P57 and P58.

**On 1,000 splits (`lab/vec/calsplits.py`, JOURNAL P68).** One held-out set says little about how
often a calibrated table misses. `calsplits.py` measures once what share of its true 10 nearest
each of the 1,000 queries finds at each count, then applies `calipers_calibrate`'s arithmetic to
1,000 random splits of them: the sample's table, the count `calipers.recall` picks, the held-out
mean at that count. With the margin above, samples of 100 queries missed 0.9 in 4.3% of splits
once side B was in the index, and in 3.2% after the rebuild, where a bound exactly on the target
would miss in 2.9% by sampling alone. At that count most queries find 9 or 10 of 10 and a few far
fewer, and two standard errors assume a symmetric spread. pg_calipers 71b3ea6 adds 1.5 times the
sample's low-side skewness over the square root of its size to the two standard errors, and warns
under 100 queries. In a second run, every miss rate from 100 queries up was 2.1% or less, and the
median count picked was the same as before at all but one point (after the rebuild, 100 queries
at 0.95: 512 lists against 256). At 50 queries, up to 3.7%. The plain mean missed 0.9 in 37% to
51% of splits once side B was in, and after the rebuild the build's table missed 0.99 in 99.5% to
100% of them.

**Through rebuilds (pg_calipers 347dfe5 and 1dc1296).** Since 347dfe5 the worker also rebuilds an
index when the rows a fold adds went to lists several times as long as the build's. Here it
rebuilt twice as side B loaded, at 593k and 800k rows held, so the load left an index like one
built on all rows: 0.8952, 0.9652 and 0.9846 at 0.9, 0.95 and 0.99 with the build's table, as a
build after the load gave. The inserts took 26.2 s, and the folds and rebuilds 71 s more in the
background (123 CPU seconds in all). A rebuild clears a calibrated table, and the build's table
missed 0.9 and 0.99. An index can now name its sample: with `calibrate_with` set to a query on a
table of the 500 timing queries (none of the recall queries), each rebuild measured the table
again on them, as the table's owner, once it had released its locks: in 17.6 and 16.2 s. With no
step by hand, every target then held after the load: 0.9388, 0.9652 and 0.9946 at 0.9, 0.95 and
0.99 overall, and 0.9696, 0.9838 and 0.9975 on side B. A calibration by hand on the same queries
stored the same table, to the last digit. Side A's queries alone found 0.9481 at 0.95, as before.
In this run the inserts took 24.5 s, and the folds, rebuilds and measures 97 s more in the
background. From a rebuild until its measure ends, `calipers.recall` reads the build's table.
A review then found that the worker ran the sample query in an ordinary transaction, with no
time limit, while it held its rebuild slot, and that the query's table names could resolve to the
session's temporary tables. Since pg_calipers 56e6926 the worker frees its slot first, then runs
the query as Postgres runs index expressions in maintenance: read-only, in a security-restricted
operation, and stopped after `calipers.recalibrate_timeout`. The query must name its tables with
their schemas (once.py A11; JOURNAL P68).

### Churn: rows deleted and replaced (`lab/vec/churn.py`, pg_calipers f418b6c and 47583a6)

Cohere 800k (`halfvec`), with autovacuum off. Each round deletes 80,000 live rows and inserts
80,000 others, 1,000 of each a transaction, then runs `VACUUM`. In `random` mode the deleted rows
are picked at random. In `region` mode they are the 80,000 live rows nearest one row: a hole in
one part of the space, as when a topic or a tenant goes. Recall is over 300 queries against the
exact top 10 of the live rows, one client, before each vacuum (the dead rows still in the index)
and after it. VectorChord is writes.py's (2,000 lists, `rerank_in_table`, epsilon 1.9).

| Per round | Deletes and inserts | Vacuum | Disk written | Index |
|---|---|---|---|---|
| No vector index | 2.3 to 2.8 s | 0.4 to 0.7 s | 1.31 to 1.79 GB | |
| calipers | 6.7 to 8.4 s | 1.6 to 3.1 s | 2.55 to 3.16 GB | pages 16 MB built, then 48 MB more a round; cache 464 MB |
| VectorChord | 6.8 to 10.0 s | 1.4 to 3.6 s | 1.66 to 2.20 GB | 166 MB, no change |
| HNSW (round 1) | 626 s | 3,352 s | 34.8 GB | 1,562 MB built, 1,718 MB after |

| Before vacuum, at 0.99 (VectorChord: probes 160) | Random: found, p95 | Region: found, median, p95 |
|---|---|---|
| calipers before the fixes (bf143b4) | 0.978 to 0.988, 2.7 to 4.4 ms | 0.868 to 0.932, 1.2 to 2.2 ms, 15 to 1,368 ms |
| calipers f418b6c | 0.991 to 0.996, 2.3 to 3.8 ms | 0.985 to 0.988, 1.1 to 2.8 ms, 29 to 77 ms |
| VectorChord | 0.981 to 0.984, 7.6 to 10.8 ms | 0.979 to 0.985, 5.5 to 6.5 ms, 8.5 to 9.4 ms |

- After each vacuum every engine kept its recall: calipers 0.896 to 0.903, 0.967 to 0.972 and
  0.9947 to 0.9970 at `calipers.recall` 0.9, 0.95 and 0.99 over 8 rounds (0.900, 0.972 and 0.997
  on the fresh build); VectorChord 0.979 to 0.984 at probes 160.
- Before vacuum, the first build missed its targets, and near a hole by far (0.79 to 0.85 at 0.9,
  with a p95 of 1.25 s in the first round). Two fixes: the scan now reads `kill_prior_tuple`, so a
  dead row gives back its place in the order, and when most of a search's rows were dead it
  searches again with four times the lists (0e17fc6); and the first search asks for k over the
  table's live share, from the statistics (f418b6c). Then every target held before vacuum, in
  both modes, except 0.9 in random mode (0.894 to 0.900, within a 300-query sample's error of the
  build's own 0.900).
- HNSW kept its recall, but one round took 626 s of deletes and inserts, and a vacuum of 56
  minutes that wrote 34.8 GB, 13.5 GB of it WAL. The job's two-hour limit stopped it in round 2;
  we did not run it in region mode.
- calipers writes 1.2 to 1.4 GB a round more than the table alone in the first 4 rounds (1.7 GB by
  round 9, as its pages grow), 0.93 GB of it two whole caches:
  a fold in the background during the inserts, and one in the vacuum, which writes a new cache
  whenever it removes rows (7.1 GB at 10M). VectorChord writes 0.35 to 0.4 GB more.
- calipers's index pages grow 48 MB a round: each inserted row adds a 632-byte record, and vacuum
  marks a removed row's record dead without freeing it, so the vacuum's WAL grows too (26 to 249
  MB a round over 9 rounds, against VectorChord's 168 to 206). The automatic rebuild frees them.
  With pg_calipers preloaded and `calipers.reindex_growth = 2`, it fired after round 10 (493 MB of
  pages), took 60.6 s while the queries went on (0.9957 at 0.99, p95 1.34 ms), and put the pages
  back to 16 MB. At the default of 4 it would have waited for 3 times the build's rows to be
  replaced, so pg_calipers 47583a6 also rebuilds an index once vacuum has removed as many rows since its
  build as the build had: for this churn, after round 10, as above (once.py A7 tests the rule).
  pg_calipers b3a0f16 counts those rows in the metapage, fold by fold, so that the rule also holds
  on a node that lost its cache file or emptied its table (once.py A8; JOURNAL P61).
- Details in JOURNAL P60.

### Re-embedding in place (`lab/vec/reembed.py`, pg_calipers e86b671 and 347dfe5)

A team that changes embedding models can write the new vectors over the old ones
(`UPDATE ... SET embedding = ...`) and keep the index. Here the new model is a fixed random
rotation of the space: it keeps every distance, so an index built on the new vectors does as well
as the old index on the old ones, and a loss between comes from an index trained on the old
vectors. Cohere 200k (`halfvec`); half the rows (every other id) given their new vectors, 10,000
rows a transaction, then the other half and a `VACUUM`; new queries after the first update. Recall
on 500 queries, median ms on 500 others, one client.

| | built | half re-embedded | all re-embedded | rebuilt by hand |
|---|---|---|---|---|
| calipers e86b671, `recall = 0.9` | 0.955 in 0.61 | 1.000 in 356 | 0.916 in 0.53 | 0.916 in 0.46 |
| calipers 347dfe5, `recall = 0.9` | 0.955 in 0.59 | 0.945 in 2.11 | 0.961 in 1.14 | 0.916 in 0.46 |
| calipers 347dfe5, `recall = 0.99` | 0.995 in 1.03 | 0.9998 in 3.42 | 0.996 in 1.18 | 0.995 in 0.69 |
| VectorChord, probes 40 | 0.908 in 1.38 | 0.835 in 80.2 | 0.843 in 145 | 0.911 in 0.86 |
| VectorChord, probes 160 | 0.972 in 2.53 | 0.957 in 116 | 0.963 in 205 | 0.977 in 2.03 |
| HNSW, ef_search 40 | 0.942 in 1.84 | 0.945 in 1.75 | 0.939 in 2.23 | 0.938 in 1.43 |
| HNSW, ef_search 160 | 0.988 in 5.21 | 0.987 in 5.03 | 0.985 in 5.04 | 0.990 in 4.12 |

- The new vectors are unlike those the lists were made from, so an IVF index files most of them
  under a few lists, and a query like them reads those long lists. On e86b671 calipers took 265 to
  393 ms in the middle of the migration, about 450 times its built time; its rule that rebuilds
  an index once vacuum has removed as many rows as the build had fired after the last `VACUUM`.
  VectorChord, which has no automatic rebuild, took 63 to 116 ms in the middle and 106 to 205 ms
  after, until it was rebuilt by hand.
- pg_calipers 347dfe5 rebuilds an index when the rows a fold adds went to lists `calipers.reindex_growth`
  times as long as the build's (4 by default) and the rows added since the build are an eighth of
  the build's. Here the worker rebuilt the index after 30,000 rows had their new vectors (lists
  50.6 times as long; 13.7 s, while the updates went on) and again in the second half (12.9 times;
  13.9 s). In the middle calipers took 2.11 to 3.42 ms: still 3 to 4 times its built time, as the
  rows re-embedded after the first rebuild made its new lists about 3 times as long, below the
  factor 4. The rule waits until the rows added since the build are an eighth of the build's
  (25,000 here), so that a load sorted by topic does not rebuild at every fold: before that,
  queries like the new rows read long lists, as on e86b671. At the end calipers was as fast as the
  hand rebuild at equal lists; its recall target overshot (0.961 at 0.9, in 1.14 ms) until
  `calipers_calibrate` (0.70 ms).
- HNSW takes each new vector as an insert, and its search did not slow. Writing the new vectors
  took it 583 and 744 s for the two halves, against calipers's 6.3 and 6.2 s and VectorChord's
  17.2 and 19.7 s.
- once.py A9 tests the rule: rows like the build's (lists 1.27 times as long) leave the index;
  rows rotated in place (16.4 times) rebuild it. Details in JOURNAL P67.

### A full disk and a memory limit (`lab/vec/limits.py`, pg_calipers b3a0f16, e273ed7 and 83ba0cd)

The objections: calipers writes a whole new cache beside the old one when it folds, so it needs room
for two, and may stop writes or vacuum when the disk is nearly full; and its build needs a big
machine.

**A full disk.** The data directory is on a tmpfs of 1,100 MB, its WAL on the real disk. The table
holds 200,000 rows of Cohere 1M (312 MB). A file on the volume sets the room left: after each batch
of 1,000 inserted rows the script sets it again so that 60 MB stay free, which lets the table grow
but not a fold's new cache (more than 120 MB). 100 batches, then 5,000 rows deleted and the table
vacuumed with 60 MB free, then vacuumed again with room. After each step, 20 queries that search
every list are compared with a sequential scan.

| Step | pg_calipers 47583a6 | pg_calipers b3a0f16 | VectorChord |
|---|---|---|---|
| Build with 150 MB free | fails at once, leaves nothing | the same | builds (86 MB) |
| Build with room | 13.2 s, 410 MB at its peak, 122 MB kept | the same | 39.8 s, 86 MB |
| Insert batches that failed, of 100 | 75 | 0 | 0 |
| `VACUUM` after the deletes | fails (XX000, the cache file could not be written) | fails at once, before it writes: SQLSTATE 53100, "needs about 186 MB, and the disk has 60 MB free" | succeeds |
| `VACUUM (INDEX_CLEANUP OFF)` | succeeds | succeeds | |
| With room again | `VACUUM` succeeds | the same | the same |
| Exact answers that differ from the scan, of 20, at each step | 0 | 0 | 5 or 6 (its search of every list is not exact) |

- On 47583a6, 73 of the 75 failed batches were inserts that folded themselves and filled the disk.
  b3a0f16 checks for room before a fold writes. Without room, an insert does not fold and goes on
  (the log says so at most once a minute a backend), and vacuum's optional cleanup fold is
  skipped. A worker, `calipers_fold` and a vacuum that removed rows fail at once with SQLSTATE 53100
  and the room needed; the hint names `VACUUM (INDEX_CLEANUP OFF)`. Searches meanwhile read every
  unfolded row, so they slow down as those grow.
- What remained then: a vacuum that removes rows needed room for a whole new cache (186 MB here,
  about 7.1 GB at Cohere 10M), where VectorChord's and HNSW's need none; and a build needs room for
  its spool and its cache (410 MB at its peak here, against VectorChord's 86 MB).

**Autovacuum with the disk nearly full (the library of round 14, 8e9affdf, and that of pg_calipers 83ba0cd, bdf461ec; JOURNAL P105).** The same
script, with a new step after the VACUUM: three rounds, each a DELETE of 5,000 other rows, then
autovacuum turned on for the table (naptime 5 s) for up to 120 s, still with 60 MB free.

| Step | 8e9affdf (before the masks) | bdf461ec (masks) |
|---|---|---|
| `VACUUM` after the deletes | fails at once: SQLSTATE 53100, "needs about 238 MB, and the disk has 60 MB free" | succeeds in 0.4 s, with a mask |
| Autovacuum, each of 3 rounds | 24 runs in 120 s, each fails with the same error; dead rows 10,000, then 15,000, then 20,000 | runs once and succeeds within 6 to 8 s; no dead rows left |
| Exact answers that differ from the scan, of 20, at each step | 0 | 0 |

- A vacuum that removed rows now writes a mask (one bit a row of the cache file, 25 KB here) in
  place of a whole cache. With room, it does so while the removed rows are under a quarter of the
  cache file's rows, for up to 64 masks in a row; with no room, whatever it removed, for up to 126.
- What remains: after 126 masks in a row, a vacuum that removes rows needs room for a whole cache
  again; the cache file keeps the rows the masks clear until a whole fold, and searches pass over
  them (with 25% cleared, exact searches took 29% longer and approximate ones up to 11%; P109); inserts still do not fold without room; a build needs room for its spool
  and its cache (442 MB at its peak here).

**A memory limit on the build.** Postgres runs in a memory cgroup that holds the postmaster, every
backend and the page cache they cause; `shared_buffers` is 128 MB and `maintenance_work_mem` half
the limit. Each engine builds on Cohere 1M (`halfvec`), then 100 queries measure recall. Build
seconds:

| Limit | calipers b3a0f16 | calipers e273ed7 | VectorChord, defaults | VectorChord, 32 rows a list |
|---|---|---|---|---|
| none | 76.0 | 62.2 | 92.4 | 25.6 to 26.7 |
| 2,048 MiB | 80.7 | 67.0 | 103.8 | 24.5 |
| 1,024 MiB | 114.0 | 73.2 | killed by the OOM killer | 24.6 to 27.6 |
| 512 MiB | 414.2 | 90.1 | killed | 25.3 to 25.6 |
| 384 MiB | 645.4 | 105.7 | killed | 24.4 to 28.1 |

- calipers's recall is 0.969 in every row; VectorChord's 0.962 to 0.968 with its defaults and 0.965
  to 0.980 with the smaller sample (two sessions). An OOM kill restarts the whole server.
- VectorChord's default build holds a sample of 256 rows a list in memory and cannot build under
  1 GiB. With 32 rows a list (`sampling_factor = 32`) it builds in about 25 s at every limit, 2.4
  times faster than calipers with no limit and 4 times faster at 384 MiB: a loss for calipers, whose
  k-means runs on every row.
- b3a0f16 slowed down under a limit for two reasons: its measurement of recall searched every list
  for each of 200 queries, which read the whole cache each time (about 450 s at 512 MiB), and its
  encoding wrote the cache's pages many times (9 GB for 608 MB). e273ed7 takes the
  exact answers from one pass over the rows for all the queries (6 s at 512 MiB; the same recall
  tables to the last digit), encodes in windows of `maintenance_work_mem`, and keeps glibc from
  holding the build's freed buffers (its peak of anonymous memory from 351 to 286 MB; the build
  before this fix was killed at 384 MiB).
- What remains: the encoding still writes its cache several times over under a limit (6.9 GB for
  608 MB at 512 MiB); the build needs about 290 MB of anonymous memory at 1M rows whatever
  `maintenance_work_mem` says (VectorChord with the small sample 262 to 272 MB); and k-means is
  most of the build. Details in JOURNAL P61.

### Cohere 10M in Postgres

VectorDBBench's Cohere 10M set: 10M rows, 768 dimensions, cosine, 1,000 queries.
`lab/vec/prepare10m.py` writes it to flat files. The ground truth is the shipped neighbours, sorted
again by exact distance. A brute-force scan of all 10M rows agrees with it on 20 of 20 queries
checked. `lab/vec/pg10m.py` loads the rows into one Postgres table as `halfvec(768)` (15.6 GB),
builds one index at a time, and runs 300 queries: one untimed pass, then three timed passes. The
times are the median of the three passes' medians. q/s is the queries per second of 4 clients
together. `shared_buffers` is 2 GB; the machine has 15 GB of memory and 4 cores.

calipers (pg_calipers f92b95c) and PRISM were measured in the same session, in the order PRISM,
calipers, PRISM, calipers; each cell gives the range of the two rounds. Timings on this shared host
vary by up to about 20% between runs, which is why we ran them side by side. VectorChord was
measured earlier in the day; it is far behind both, so we did not rebuild it (38 minutes).

| recall | calipers (`lists = 12649`) | PRISM | VectorChord (earlier) |
|---|---|---|---|
| ~0.92 | 0.9093 in 1.65 ms (p95 5.3; 1,242 q/s) | 0.9193 in 1.59-1.84 ms (p95 2.1-2.4; 1,564-1,913 q/s) | 0.9050 in 4.71 ms (p95 6.4; 583 q/s) |
| ~0.96 | 0.9573 in 2.67-2.99 ms (p95 8.9-10.2; 896-947 q/s) | 0.9627 in 2.73-2.97 ms (p95 3.7-4.2; 891-1,029 q/s) | 0.9433 in 7.64 ms (p95 10.9; 463 q/s) |
| ~0.985 | 0.9883 in 3.77-4.76 ms (p95 14.9-17.9; 633-648 q/s) | 0.9817 in 6.40-6.74 ms (p95 8.7-9.7; 574-635 q/s) | 0.9853 in 27.7 ms (p95 36.0; 109 q/s) |
| ~0.993 | 0.9940 in 5.29-6.00 ms (p95 20.4-22.2; 386-521 q/s) | 0.9920 in 11.4-12.1 ms (p95 15.8-16.2; 293-304 q/s) | 0.9917 in 98.0 ms (p95 135; 36 q/s) |
| ~0.997 | 0.9973 in 7.16-7.95 ms (p95 27.2-28.8; 365-412 q/s) | 0.9973 in 22.2-24.7 ms (p95 30.3-30.5; 128-139 q/s) | |
| ~0.999 | 0.9990 in 11.6-13.5 ms (p95 41.9-44.5; 226-227 q/s) | 0.9993 in 42.0-44.0 ms (p95 55.8-57.8; 79-87 q/s) | |
| exact | 1.0000 in 175-229 ms (50 queries) | | |
| build | 1,060 s, 4.6 GB peak | 754 s and 1,509 s (two builds), 5.2-5.4 GB peak | 2,300 s, 11.6 GB peak |
| index | 7.3 GB pages + 7.1 GB cache file | 2.4 GB | 1.6 GB (vectors read from the table) |

calipers's settings, from the top: `calipers.probes` 128; 256 with `calipers.hedge = 0.5`; 512 with
hedge 0.4; 768 with hedge 0.4; 1,024 and 2,048 with hedge 0.5. The hedge (new in this build;
default 0.25 then, 0.4 since 92c8432) sets how far below the current k-th distance a row's bound may fall before the
approximate search gives it up. PRISM: default build, `prism.nprobe` 40 to 1,280. VectorChord:
10,000 lists, residual quantization, `rerank_in_table`, epsilon 1.9. The peak is the machine's
memory above idle.

What this shows:
- **The exact answer holds at 10M.** calipers's default search returns a sequential scan's rows (0 of
  10 checked queries differ in their distances, compared to within 1e-6; the scan takes 6.1 s with 3 parallel workers) in
  175 to 229 ms. (The check did not look at the plans. `pg10m.py check` now does, and compares rows and distances in one
  snapshot; it was not run again at 10M, for want of disk.) No other engine here has an
  exact mode.
- **calipers against PRISM:**
  - At 0.92, PRISM is ahead: the same median with higher recall, and 1.3 to 1.5 times the
    queries per second.
  - At 0.96, the two are level on median and throughput; PRISM's recall is 0.005 higher.
  - From 0.985 up, calipers is faster at equal or higher recall: 1.4 to 1.7 times near 0.985, about
    2 times near 0.993, and about 3 times at 0.997 and 0.999. With 4 clients it serves the same
    queries per second near 0.985, 1.3 to 1.8 times PRISM's near 0.993, and 2.6 to 3.2 times at
    0.997 and above.
  - PRISM's p95 is lower up to 0.993 (about 9 ms against 15 to 18 near 0.985). From 0.997 up,
    calipers's p95 is lower.
  - PRISM's index is a sixth of calipers's two copies, and its build is no slower.
- **calipers against VectorChord:** faster at every recall, by 2.7 to 17 times, with a build that
  takes half the time and 40% of the memory.
- **On the final build (pg_calipers 92c8432), approximate search finds what the proof finds.** We
  rebuilt the index (795 s, 1.9 GB peak memory) and swept it again, alone on the machine. At every
  probe count from 128 to 2,048, and at hedge 0.25, 0.4 and 0.5, recall equals that of tail 1 (the
  proof over the same lists): the stall at 0.987 is gone. A new index has new lists, so its recall
  per probe count differs a little from the table above:

  | `calipers.probes` | recall | median (hedge 0.25 / 0.4 default / 0.5) | p95 at 0.4 | q/s at 0.4 (4 clients) | tail 1 |
  |---|---|---|---|---|---|
  | 256 | 0.9660 | 3.01 / 2.30-2.67 / 2.37 ms | 8.9 ms | 918-931 | 9.85 ms |
  | 512 | 0.9907 | 3.82 / 4.14-4.43 / 3.65 ms | 17.3-18.1 ms | 635-657 | 18.3 ms |
  | 768 | 0.9977 | 5.76 / 5.40 / 4.40 ms | 23.0 ms | 447 | |
  | 1,024 | 0.9987 | 6.91 / 5.39-6.40 / 5.74 ms | 22.1-28.2 ms | 382-419 | 33.6 ms |
  | 2,048 | 0.9993 | 12.2 / 10.5-10.7 / 9.35 ms | 37.9-38.1 ms | 252-268 | |
  | exact | 1.0000 | 241 ms (50 queries; earlier runs 175 to 229) | 367 ms | | |

  The hedges differ by less than the run-to-run noise. Against PRISM from the earlier session:
  0.9977 in 4.4 to 5.8 ms against 0.9973 in 22 to 25 ms, and 0.9993 in 9.4 to 12.2 ms against 42
  to 44 ms.
- **pgvector HNSW (not binary-quantized) at 10M: 19.5 GB, built in about 11 hours, and 0.97 recall at
  best for the one graph we built** (`ef_construction` 64, its graph 30% larger than memory, 72% of
  its rows added by inserts; the column is `halfvec`; a graph built with more construction effort, or held in memory,
  would do better, and was not built at 10M). A plain CREATE INDEX (`ef_construction` 64, `maintenance_work_mem` 6 GB, 3 parallel
  workers) added 2,880 rows a second until its graph filled memory at 2.9M rows, then 204 a second
  on disk; a restart of this session's machine killed the first attempt after 5.9 hours at 6.5M
  rows. The index we measured was built in steps that survive a restart (`resume.py` in the
  journal, P34): CREATE INDEX on the 2.8M rows with the highest ids (959 s, in memory), then the
  other 7.2M inserted in batches of 10,000, 4 sessions at a time, through pgvector's insert path
  (the code its build uses once the graph outgrows memory), about 154 rows a second. Same graph
  parameters; the batches add no step a plain build does not take. The index is 19.5 GB on a
  machine with 15 GB of memory, so a search reads part of the graph from disk. Run alone on the
  machine (a first run beside a test suite agreed within 10%):

  | `ef_search` | recall | median | p95 | q/s (4 clients) |
  |---|---|---|---|---|
  | 40 | 0.8710 | 1.46 ms | 2.37 ms | 579 |
  | 100 | 0.9240 | 9.37 ms | 12.2 ms | 296 |
  | 200 | 0.9497 | 17.5 ms | 22.6 ms | 155 |
  | 400 | 0.9630 | 34.8 ms | 46.1 ms | 86 |
  | 800 | 0.9720 | 131 ms | 183 ms | 26 |

  calipers at about the same recall on the same machine (final-build table above): 0.9660 in 2.3 to
  2.7 ms against HNSW's 0.9630 in 35 ms (13 to 15 times faster, about 11 times the queries per
  second), and 0.9907 in 4.1 to 4.4 ms, a recall HNSW does not reach here at any `ef_search`. At
  0.92 the gap is smaller: calipers's 0.9167 in 1.8 ms against 0.9240 in 9.4 ms. What this does not
  show: HNSW on a machine whose memory holds its 19.5 GB graph and the 15.6 GB table. There its
  searches would not wait on the disk; calipers's index (7.3 GB of pages and 7.1 GB of cache in that
  table, and less since: see "Storing the index once") is what lets it run in memory on this one.
- **HNSW over binary-quantized vectors stops at 0.95.** pgvector's README way to fit 10M rows:
  `hnsw ((binary_quantize(embedding)::bit(768)) bit_hamming_ops)`, then the nearest n by Hamming
  distance re-ordered by `embedding <=> q`. It builds in 1,907 s (8 GB `maintenance_work_mem`; the
  graph fit) into 3.8 GB. Each candidate's re-rank is a random read of the 16 GB table, which does
  not fit in memory:

  | candidates, `ef_search` | recall | median | p95 | q/s (4 clients) |
  |---|---|---|---|---|
  | 40, 40 | 0.7323 | 2.62 ms | 4.82 ms | 982 |
  | 100, 100 | 0.8400 | 9.18 ms | 14.3 ms | 332 |
  | 200, 200 | 0.8897 | 16.9 ms | 25.7 ms | 228 |
  | 400, 400 | 0.9230 | 31.2 ms | 42.6 ms | 145 |
  | 800, 800 | 0.9470 | 58.2 ms | 79.1 ms | 80 |
  | 800, 1,000 | 0.9507 | 72.7 ms | 98.6 ms | 68 |

  0.9507 is the best recall this form reached in our runs, which reranked at most 800 candidates. More candidates,
  with iterative scans, were not tried, so its limit is not known. calipers reaches 0.957 in
  about 3 ms, 20 to 25 times faster, and goes on to 0.999 in 12 ms and the exact answer in 0.2 s.

**How calipers got here.** The first run of the extension at 10M took 1,000 ms for the exact
answer and 8.65 ms for 0.9773 recall (probes 512). A profile found the cause in the data: Cohere
10M's first principal component has 7.5 times the spread of the second. The query's int8 weights
for the first level shared one scale, set by that one large weight, so the rounding slack in every
row's bound was large, and the deeper levels pruned almost nothing: 44,260 rows per query were read
to the end, against about 80 at 1M. Three changes, each tested for exactness:

| build | exact | probes 512 (0.9773) | probes 2048 (0.9870) | rows read to the end, probes 512 |
|---|---|---|---|---|
| first run | 977 ms | 8.65 ms | 18.7 ms | 44,260 |
| AVX-512/AVX2 for the row-at-a-time passes (calipers aee2210) | 515 to 530 ms | 5.3 to 6.1 ms | 10 to 12 ms | 44,260 |
| two int8 weight sets for a dominant weight (calipers d063f36) | 206 ms | 3.96 ms | 8.19 ms | 283 |
| lighter deeper levels and a narrowed bar on the approximate path (calipers ee54b39) | 175 to 229 ms (unchanged path) | 2.83 to 4.08 ms (p95 12 to 16, was 23) | 7.2 to 11.9 ms (p95 27 to 39, was 45) | |

- The second set of int8 weights rounds what the first set left, on its own scale. The bound adds
  only what both roundings leave, so it stays a valid bound. The index format is unchanged.
- Exact search returns the same rows and the same distance bits as before both changes, for all
  300 queries. The approximate settings return the same recall at the same probes.
- On Cohere 1M no level has such a dominant weight, so 1M runs the old arithmetic. Its recall is
  the same at every probe count, and the 1M sweep on the final build is no slower: exact in 13.0
  ms (15.4 before), 0.9715 in 0.53 ms, 0.9895 in 0.61 ms, 0.998 in 1.09 ms (200 queries, the index
  with filter columns).
- The levels now weigh a row's unread part at halfway between `calipers.tail` and 1 (0.75 at the
  default). Without the old rounding slack, 0.5 lost recall at 10M (0.9773 to 0.9750 at probes
  512). `tail = 1` still proves.
- The third change touches only the approximate path (tail below 1). Levels after the first weigh a
  row's unread part at `tail`; the bar a row must beat is narrowed around the found rows' upper
  bounds; and the row loop prefetches only the next level. At probes 512, rows read past the first
  level fell from 21,937 to 4,868 a query. Recall is the same at every probe count on 10M and 1M,
  and exact search returns the same bits.
- The hedge, until now a fixed 0.25, is a setting (`calipers.hedge`). It accounts for most of the
  recall that tail 0.5 gives up: at 512 probes, hedge 0.4 gives 0.9883 and hedge 0.5 gives 0.9890
  (the same as tail 1), for about 5 to 8 more rows per query for the executor to check. The
  default is now 0.4, and recall no longer depends on it at 10M (see the final-build table above).
- The same build ranks lists with no rows behind all others, so `calipers.probes` counts only lists
  that hold rows. Before, a query far from the data could spend its probes on empty lists and
  return no rows at all: `LIMIT 10` on a non-empty table returned nothing (found by the ARM review,
  now a test in `check.sql`).
- What is left: calipers's p95 is still 3 to 4 times its median below 0.993.

**Lists.** The default build makes one list per 64 rows (156,254 lists at 10M), so ranking the
list centres costs about 1.9 ms per query before any row is read. `WITH (lists = 12649)` (about
4 × the square root of the rows) built in 1,060 s instead of 2,353 s and was faster at every
recall above 0.9 (first run: 0.9773 in 8.65 ms against 0.9690 in 10.2 ms with the default). We
did not rebuild the default-lists index on the final build (disk). Before pg_calipers 7e183f1, the
automatic rebuild skipped every index whose `lists` the user named, so an index built like this
one would not have been rebuilt after its rows were removed or re-embedded; from 7e183f1 only the
growth rule is off for it (see JOURNAL P70).

**The kernel alone (first x86 build).** Before Postgres, we ran the kernel lab on the flat files
(default lists, 300 queries). It built in 1,309 s with 13.2 GB peak memory (the extension's build
spools rows to a file and peaked at 1.8 GB), and answered exactly in 745 ms (p95 943). Its
approximate rows are superseded by the table above.

### Approximate recall that rises toward exact as lists are read

A reviewer found that on pg_calipers's own test data, approximate recall at the default settings
stopped rising at 0.857 from 8 of 93 lists up to 92 of 93 (0.6925 on a grown 10k-row index). Only a
search of every list reached 1.0. A customer whose data behaved like this would see approximate
search stall however many lists they read.

The cause: a search of some lists gives up a row once its bound, narrowed to a fixed share (the
hedge) around its centre, falls below the k-th distance. The share did not depend on how many lists
are read. On Cohere's 768-dimension embeddings, 99.9% of rows have their true value within 0.34 of
the half-width from the centre, so a share of 0.25 loses little. On the test data (rank 3 in 16
dimensions) the true value lies anywhere in the bounds, so the same share drops true neighbours at
every list count.

calipers 25ebfc0 makes three changes:
- Each row keeps at least two standard deviations of its own code error, if that is more than the
  hedge. The deviation comes from the query's weights and the row's stored error, a few
  operations per row. On Cohere it stays below the hedge and changes nothing.
- The default hedge is 0.4 (it was 0.25). On Cohere 10M before this change, 0.25 stalled at 0.9870
  at 2,048 lists, 0.4 gave 0.9983, and the proof 0.9990. With all three changes, every hedge from
  0.25 to 0.5 gives the proof's recall at every probe count on 10M (see "Cohere 10M").
- Tail and hedge move toward 1 by the cube of the share of the non-empty lists read. A search of
  every list is a proof whatever its settings, so recall converges on any data.

Self-queries, 200 per set; recall at a number of lists read:

| data (lists) | build | 2 | 8 | 32 | 64 | one before all |
|---|---|---|---|---|---|---|
| check.sql's `calipers_hedge`, 6k rows, 16 d (93) | old | 0.8635 | 0.857 | 0.857 | 0.857 | 0.857 |
| | new | 0.9955 | 1.0 | 1.0 | 1.0 | 1.0 |
| the same, grown to 10k rows (156) | old | 0.6935 | 0.6925 | 0.6925 | 0.6925 | 0.6925 |
| | new | 0.967 | 1.0 | 1.0 | 1.0 | 1.0 |
| 4 d (312) | old | 0.812 | 0.9395 | 0.9405 | | 0.9405 |
| | new | 0.8445 | 0.9985 | 1.0 | | 1.0 |
| one dominant direction, 64 d | old | 0.18 | 0.38 | 0.575 | 0.58 | 0.58 |
| | new | 0.228 | 0.5575 | 0.978 | 0.9975 | 0.9995 |
| rank 6 in 768 d | old | 0.6735 | 0.95 | 0.984 | | 0.984 |
| | new | 0.674 | 0.962 | 1.0 | | 1.0 |

On Cohere 1M in the kernel lab (300 queries, 8 alternating rounds), recall is the same at every
probe count with both the default and 3,903 lists. The timings overlap within noise (for example
0.635 against 0.643 ms median at 1,024 probes), and the executor gets 14.5 rows for 10 instead of
13.0. On data with few dimensions the executor gets 1.4 to 2 times as many rows as before, because
there the bounds are loose; that is the price of the recall.

One case was slow to converge: 20,000 rows in 40 tight clusters, whose neighbours differ in the
coordinates the codes leave out. A search that guesses weighs the part of a row it has not read as
`tail` times its worst case, as if it could point any way. In a tight cluster it cannot: past the
first level, the unread part of a query and of each of its neighbours point the same way (aligned
0.999 or more on 50 queries). So the first level dismissed most neighbours at any list count short
of all of them, and the hedge, which acts only on rows that reach the end, could not bring them
back. calipers 67029a5 uses each list's centre: where the centre's unread part points along the
query's, the share rises to sqrt(cos² + share²), at most 1. It does this only where the centres
keep every coded coordinate (rows of 128 dimensions or fewer), and only for the lists nearest the
query; elsewhere it runs f7d1000's code.

Self-queries, k = 10, 200 per set, 312 lists:

| lists read | 2 | 8 | 16 | 32 | 64 | 256 |
|---|---|---|---|---|---|---|
| recall, f7d1000 | 0.0935 | 0.3315 | 0.3545 | 0.3530 | 0.3580 | 0.8795 |
| recall, 67029a5 | 0.2585 | 0.9125 | 1.0 | 1.0 | 1.0 | 1.0 |
| rows a query, 67029a5 | 128 | 454 | 501 | 501 | 501 | 501 |

The proof of the same lists reads the same rows: about 500, the whole cluster. The int8 step in the
leading coordinates (0.29) is larger than the cluster's noise (0.05), so no bound on the codes can
rank rows inside a cluster.

- **Other data.** Over 39 data sets from the review, k = 10, the true neighbours found rise from
  711,306 to 926,734 and are never lower than f7d1000's at any probe count. The gains are at 32 to
  96 dimensions (for example tight clusters at 64 d: 7,052 to 23,742). Data at 384 d gained nothing,
  which is why the change stops at 128.
- **Cost.** On Cohere 1M cut to 384 coordinates, 300 of 300 queries return the same hits as f7d1000,
  bit for bit, and time per query is within 1% (paired, 7 alternating rounds, twice). An earlier
  version leaned at 384 d too and cost 2 to 5% there for no recall; a review also found it 2.5 to 5
  times slower on lists of two rows. Both are gone.
- **Shortfall.** When one list holds two clusters, its centre leans toward neither. With 40 lists over
  the same 40 clusters, 8 lists read find 780 of the proof's 977 (f7d1000: 221). A bound for that case
  needs a per-list radius stored at build time, a change to the index format; not done.
- **Review.** A separate review compared the change with f7d1000 on about 780,000 searches per build
  (40 data shapes, filters, cosine, k of 1, 10 and 100): no lost neighbour, no wrong bound. Exact
  search and searches of some lists at tail 1 give identical bits on 44,640 and 57,600 checks.

Tests: a kernel test checks that recall on the stalling data rises with lists and reaches 0.99 by
an eighth of them; `check.sql` checks both recall tables and finds 297 / 300 / 300 / 300 of the
true rows at 2 / 8 / 46 / 92 lists. Exact search returns the same bits as before on 44,640 of
44,640 checked results. An index built before 92c8432 keeps the recall table it measured at hedge
0.25 until it is rebuilt.

### Tail latency, storage and cold connections (calipers f7d1000, pg_calipers e4ddfba)

Three objections were left after the 10M runs: calipers's p95 was 3 to 4 times its median below 0.993
recall; its index took 14.4 GB against PRISM's 2.4 GB; and every new connection read the whole cache
file before its first answer. Each was given to its own agent, and each change to an approximate
search was then reviewed by another agent that tried to make it lose recall.

**The p95.** On Cohere 10M the time of a query follows the number of rows that pass its sketch
(correlation 0.99), not the rows it sweeps. The slowest 10% of queries at 256 lists passed 132,656
rows against 8,623 for the median, and their neighbours were farther (mean 10th distance 0.338
against 0.261). calipers 9d70775 caps the share of rows a search that guesses reads past its sketches
(about 2.5% of the nearest lists' rows and 0.45% of the rest's, per row asked for, never fewer than
50 a round, and growing toward all rows as more lists are read), and adds an AVX-512 sketch kernel.

A review of the cap found that it lost recall on data where the levels cannot set rows apart:
heavy-tailed rows (0.995 to 0.950 at 128 lists, k = 10), clusters of very different sizes,
log-normal lengths, and 40 tight clusters at k = 1. calipers 78ce534 stops capping a search once more
than half of the rows it read went past every level, and counts k as at least 10. Recall is then at
least that of the build before the cap on every stress set, at k = 1, 10, 100 and 1,000, except a
dense-core-with-halo set at k = 10 (0.001 to 0.003 lower). Exact search returns the same bits.

At k = 10 (what pg_calipers asks for with LIMIT 10) that rule never fires on Cohere 10M: in 9,025
traced searches at 256 to 2,048 lists the largest share was 28%. It fired early in 29 of 1,000
searches at k = 100, before the bar had settled; calipers f7d1000 judges the share only after as many
rows as a round may read anyway (50 × max(k, 10)), which leaves every stress set as it was. A first
A/B of ours that ran the builds in the same order every round showed the rule costing 14% of p95;
six counterbalanced rounds show no difference. Same index, 300 queries, 4 clients, mean of six
rounds (recall identical in all builds):

| `calipers.probes` | recall | p95 before the cap (25ebfc0) | p95 with the cap (9d70775) | p95 final (f7d1000) | median final | 
|---|---|---|---|---|---|
| 64 | 0.8557 | 3.71 ms | 2.44 ms | 2.69 ms | 1.45 ms |
| 128 | 0.9167 | 5.45 ms | 3.45 ms | 3.46 ms | 1.88 ms |
| 256 | 0.9660 | 9.97 ms | 5.82 ms | 5.47 ms | 2.63 ms |
| 512 | 0.9907 | 14.5 ms | 9.47 ms | 8.77 ms | 3.83 ms |
| 1,024 | 0.9987 | 23.8 ms | 15.7 ms | 16.0 ms | 6.53 ms |
| 2,048 | 0.9993 | 37.1 ms | 28.1 ms | 29.0 ms | 11.4 ms |

The 25ebfc0 column is from the first agent's four rounds in another session, where it also measured
the cap at 7.2 ms (512) and 13.8 ms (1,024); times on this host vary by up to 20% between sessions.
Against PRISM's logged runs: at 0.99 recall calipers's p95 is 8.8 ms against PRISM's 8.7 to 9.7 ms at
only 0.98 and 15.8 to 16.2 ms at 0.992; at 0.9987 it is 16.0 ms against PRISM's 30 ms at 0.997.
PRISM's p95 is still lower near 0.92 (2.1 to 2.4 ms against 3.5) and 0.96 (3.7 to 4.2 against 5.5).

**Storage.** A row of Cohere 1M's index takes 608 bytes: three levels of codes (144, 144 and 272
bytes), a 36-byte sketch and an 8-byte id. Exact search reads the first level of every row; the
deeper levels tighten bounds for the few rows still in doubt. The cache file repeats the pages
because the kernel reads one contiguous segment and every 8 KiB page has a header inside it.
Searching the pages in place would need a page-aware segment format, and making the cache file the
only copy would need a WAL resource manager on every node, so the default still stores both. Two
options, both opt-in:
- `calipers.cache_dir` puts the cache file on another file system, such as tmpfs. The index is then
  on disk once (pages only), and the cache is memory that cannot be evicted. After a reboot empties
  tmpfs, the first query rebuilds it: 6.8 s at 10M.
  A change to the setting takes effect at the next restart (pg_calipers `78e9f0f`, X67).
- `WITH (coded_dims = n)` codes only the first n coordinates; the rest is bounded by its norm, so
  the search stays exact and the executor rechecks more rows.

| Cohere 10M | disk | pinned memory | build | median / p95 at 0.99 recall | exact |
|---|---|---|---|---|---|
| default | 7.3 GB pages + 7.1 GB cache file | none | 890-912 s | 3.8 / 8.8 ms | 216-241 ms |
| `coded_dims = 384`, cache in /dev/shm | 4.4 GB | 4.4 GB | 3,002 s | 7.5 / 46.7 ms | 234 ms |

`coded_dims = 384` is a poor trade at 10M: the rows it sends to the executor are random reads of a
16 GB table that does not fit in memory. On Cohere 1M (table in memory) it cost little (index 21%
smaller, same recall, exact median 16.2 against 15.1 to 19.3 ms). PRISM's index is still a third of
calipers's smallest useful one.

A review of these options found one fault that gave wrong answers: with the cache allowed in two
directories, a fold undone by a crash or an error could leave a cache file that a later fold of the
same number reused (7 of 20 queries wrong after a `pg_rewind`). Each fold's file now carries a
random number in its name.

**Cold connections.** Every backend used to verify the checksum of the whole cache file before its
first query: 99 to 105 ms of a 120 ms first query at 1M, and the file's full size read at 10M. The
first backend of a server run now verifies the file once and records it in a small named
shared-memory table (Postgres 17 and later, no preload needed), keyed by the file's device, inode,
size, change times and checksum; later backends trust a file that matches. A file damaged through
the file system changes its times and is checked again; check.sql damages files eight ways and gets
0 wrong answers each time. Damage that does not change a file's times is now caught once per server
run instead of once per connection.

| first query of a new connection | before | after |
|---|---|---|
| 1M, file in the page cache | 120 ms (100-191) | 27 ms (19-44) |
| 10M, server already running | | 15-54 ms |
| 10M, first connection after a restart | | 6.1 s (verifies 7.1 GB once) |

Tests on the merged build: all 14 robust.py results pass (13 tests and the setup, as log.tsv
records them); `check.sql` passes with and without preload on
Postgres 18.7 and 17.12 (117 comparisons with 0 differences, and the eight damage cases).

### Storing the index once (pg_calipers 44ae8bd, calipers acd5560)

The objection: "calipers stores its index twice: 14.4 GB at 10M, six times PRISM's 2.4 GB." That was
true until this change. The pages held every code, and the cache file held them again in the one
contiguous segment the kernel reads.

**The design** (pg_calipers `docs/storage-once.md`, draft [pg_calipers#2](https://github.com/devanshuDesai/pg_calipers/pull/2)).
New indexes are format 5. The codes live only in the cache file. The pages keep what it takes to
make the codes again, and they are logged, replicated and backed up like any index:
- the model (mean, basis, steps, the lists' centres and sizes: about 4 MB at 10M);
- each built row's ctid and a keyed 64-bit hash of its vector;
- the filter columns, the dead-row bits and the rows inserted since the build.

That is 16.6 bytes a row. A node that has no cache does one of two things:
- It folds an older cache of the same build forward, from the pages' ctids, dead bits and delta,
  without a table read. This is what a standby or a restored backup does after folds.
- Otherwise a background worker makes the cache from the table. It finds each row's indexed
  version along its HOT chain by the hash, and encodes it with the build's own code, so the cache is
  byte for byte the build's.

While a node has no cache, the planner prices the index out, so new queries take the exact
sequential scan. Inserts, updates, deletes and VACUUM never wait for a rebuild.
`WITH (codes_in_pages = true)` keeps 0.2.0's format 4.

**An adversarial review** of the branch found six faults. Each is fixed, with a test that fails
before the fix:
1. **Critical:** the rebuild worker evaluated index expressions as the bootstrap superuser, so a
   table owner's function could make its role a superuser. It now runs them as the table's owner,
   with `SECURITY_RESTRICTED_OPERATION` and a restricted search_path, as REINDEX does.
2. **Critical with `calipers.preload`:** the preload check's catalog query used the database owner's
   search_path.
3. **Failed queries:** the planner's note that a cache exists could outlive the cache, so queries
   failed with an ERROR instead of using a sequential scan. `SET TABLESPACE` also deleted the cache.
4. **Writes could queue:** a rebuild held a lock while it wrote the whole cache, so DDL queued
   behind it and writes queued behind the DDL.
5. **Wasted work:** the rebuild of a replaced build kept reading the table.
6. **Log flood:** rows that disagree with their index entries logged one warning each, at quadratic
   cost.

On 44ae8bd these pass:
- `tests/once.py`, 57 checks: HOT chains, pruning, TOAST, truncation, cancels, a full disk,
  recovery conflicts, standbys, PITR, other timelines, pg_upgrade, format 4 beside the 0.2.0
  binary, plans made before a cache was lost, and the table pass's limits.
- `check.sql`, with and without the preload library: 0 of 143 counts differ.
- `robust.py`, 14 of 14 (13 tests and the setup, as log.tsv records them). The cache test now
  expects format 5's behavior: a sequential scan first, then the index once a worker has made the
  cache again; it also kills a rebuild part way.
- calipers acd5560's kernel suite in all four build modes.

**Cohere 10M** (halfvec, `lists = 12649`). The new indexes were measured alone on the machine,
two sweeps each, one index after the other:

| | format 4 (before) | format 5 (default) | format 5, `four_bit_levels = true` |
|---|---|---|---|
| pages | 7.3 GB | 158 MB | 158 MB |
| cache file | 7.1 GB | 7.1 GB | 6.2 GB |
| on disk in all | 14.4 GB | 7.3 GB | 6.5 GB |
| build | 795-1,060 s | 760 s | 752 s |
| peak memory above idle | 1.9-4.6 GB | 2.3 GB | 2.3 GB |

| `calipers.probes` | recall | format 5 median / p95, q/s (4 clients) | with `four_bit_levels` |
|---|---|---|---|
| 128 | 0.9130 | 1.75-1.82 / 3.0-3.1 ms, 1,378-1,465 | 1.87-1.94 / 3.2-3.5 ms, 1,324-1,353 |
| 256 | 0.9643 | 2.22-2.29 / 4.6 ms, 1,122-1,153 | 2.53-2.56 / 5.0-5.1 ms, 1,057-1,067 |
| 512 | 0.9883 | 3.02-3.16 / 7.3-8.0 ms, 851-860 | 3.47-3.49 / 8.0-8.4 ms, 796-807 |
| 1,024 | 0.9963 | 4.43-4.61 / 12.2-12.3 ms, 591-612 | 4.79-5.11 / 12.7-13.5 ms, 572-585 |
| 2,048 | 0.9997 | 7.44-7.56 / 21.6-22.0 ms, 392-405 | 7.97-8.09 / 23.5-24.2 ms, 370-378 |
| exact | 1.0000 | 184-187 / 316-319 ms | 194-196 / 327-332 ms |

What this shows:
- **The index is now stored once.** At 10M it is 7.3 GB on disk against 14.4 GB, and a base backup
  holds it once. After each fold, the disk holds the cache twice for `calipers.replaced_cache_keep`
  (an hour by default; see "The memory gap and the low-recall tail, again"), and three times while
  the next fold writes within that hour: with steady writes at 10M, about 14.4 GB, and about 21.6 GB
  at the peak (from the code; not measured). Setting it to 0 removes the old file at once; a
  node restored from a base backup taken during a fold then makes its cache again from the table.
  Format 4 holds 14.4 GB at all times. On 300k rows the pages and the build's WAL were each 4.0% of
  the cache; at 10M the pages are 2.2% of it. (This 10M cluster runs with `wal_level = minimal`,
  which logs no index build.)
- **Searches are as fast as before.** The new index has new lists, so its recall at a given probe
  count differs a little from the earlier tables. At equal recall it is as fast or faster: 0.9883
  in 3.0 to 3.2 ms against the first table's 0.9883 in 3.8 to 4.8 ms; exact in 184 to 187 ms
  against 175 to 241.
- **4-bit levels save 13% of the cache and cost 5% to 12% of the median.** They also cost 4% to 7%
  of the throughput. Recall is the same at every probe count, but the bounds are wider, so the
  executor reads about 6% more rows of a table that does not fit in memory. They are therefore
  off by default (`WITH (four_bit_levels = true)`), for when memory is short. The kernel's lab, with
  every row in memory, had shown no cost.
- **A node that loses its cache recovers in about 3 minutes, and stays exact meanwhile.** The cache
  was deleted with the server down. Results:
  - The first query planned a sequential scan, returned the exact answer and started the worker.
    That query took 22.7 s, because it competed with the worker for the disk. Alone, a sequential
    scan in one process took 6.1 s in pg10m.py's check (f92b95c) and 9.0 to 12.4 s in the runs
    below.
  - Index scans resumed 189 s after that first query.
  - The cache the worker made was byte for byte the build's (SHA-256).
  - With `calipers.preload` on, the rebuild started at server start, with no query, and the cache was
    there 172 s later, again byte for byte.
  - A plan made before the cache was lost (a prepared statement's generic plan) still starts an
    index scan. It used to fail with an ERROR until the rebuild ended. Since pg_calipers 0ef1782 it
    reads the table itself, under its own snapshot, as CREATE INDEX reads rows. On 44ae8bd, at 10M,
    it returned the exact top 10 in 22.3 to 23.5 s a query, with the rebuild held so that it ran
    alone (0ef1782: 22.6 to 25.0 s). The planner's sequential scan of the same query took 9.0 s
    in one process (we first wrote "parallel" here; that run was serial). Since pg_calipers d17c0b2
    the pass measures each row in one f64 pass of eight lanes, reading halves with F16C, and is as
    fast as that scan: taken in turn, three queries at 10M took 13.9, 11.9 and 12.4 s against 11.1,
    12.4 and 12.3 s for the one-process sequential scan (10.9 to 11.6 s with 3 workers, since the
    table does not fit in memory and the disk bounds both). once.py's Q6 checks the pass against a
    sequential scan under every distance, on vector and halfvec, at 768 and 100 dimensions.
  - A review of that pass found five faults, all fixed in 44ae8bd, each with a check (once.py Q4)
    that fails on 0ef1782:
    - It computed the index's expressions as the table's owner, in the reader's session, where the
      reader's temporary objects come first on a function's search path. A user with only SELECT
      could run code as the owner. It now computes them as the user running the query, as
      Postgres does for that user's INSERT.
    - Memory: a set index's pass kept each row's de-toasted members until the query ended (236 MB
      over 6 rescans of 10,000 sets). Now flat.
    - Time: 60,000 rows tied at the k-th distance took 3.2 s; now 19 ms.
    - An ERROR inside a pass (a cancel, an index expression's) leaked what the Rust frames held
      (62 MB over 100 errors). Now flat.
    - Each rescan of a nested loop's inner side waited `calipers.rebuild_wait` again; now once.
- **The first query after a restart.** These queries are exact searches (calipers's default), so
  they read the whole cache; a warm one takes about 0.2 s.
  - Without `calipers.preload`, the first query reads and checks the whole 7.1 GB file: 1.9 to 2.1 s.
    With 0.2.0's file it was 6.1 s.
  - With `calipers.preload` on (pg_calipers c2d7438), a worker reads and checks each cache at server
    start: the cache was noted 1.7 s after the start, and the first query took 363 ms.
  - Each new connection maps the cache into its own process once. Its first query pays for those
    page faults: at `calipers.probes = 256`, 8 to 13 ms against 2 ms after (about 2,000 faults); for
    an exact search, about 170 ms more. A connection pool pays this once per connection.

What a competitor can still say:
- PRISM's index is 2.4 GB at 10M, a third of calipers's 7.3 GB (14.4 GB for an hour after each
  fold).
- A node with no cache (a standby after a REINDEX on the primary, a backup restored without caches,
  a pg_upgrade) serves sequential scans for about 3 minutes at 10M. These are exact but slow.
  `codes_in_pages = true` avoids this at twice the disk. Under load the gap is longer, because
  the sequential scans take the CPU the rebuild needs (`lab/vec/standby_reindex.py`; a primary
  and a standby of 300,000 Cohere rows, 4 clients querying the standby at a fixed rate with a 1 s
  `statement_timeout`, REINDEX CONCURRENTLY on the primary). `calipers.rebuild_wait` (pg_calipers
  e031cca) has new queries take the index and wait for the cache instead, which leaves the CPU
  to the rebuild (JOURNAL P74):

  | standby | queries a second | cache ready after the swap | seconds with p99 over 50 ms | queries over 50 ms (of about 5,000 to 8,400) | timed out |
  |---|---|---|---|---|---|
  | format 5, `calipers.preload`, ed52090 (two runs) | 100 | 27.1 and 28.0 s | 28 and 29 | | 0 |
  | format 5, no preload, ed52090 | 100 | 27.8 s | 30 | | 0 |
  | format 5, `calipers.preload`, 5a5da97 (P73's before; two runs) | 100 | 30.6 and 30.5 s | 33 and 32 | 3,144 and 3,115 | 0 |
  | format 5, `calipers.preload`, a72aaa0 (P73's faster rebuild; two runs) and e031cca at `rebuild_wait = 0` | 100 | 27.4, 29.4 and 29.4 s | 30, 31 and 31 | 2,812 to 3,028 | 0 |
  | the same, `calipers.rebuild_wait = 30s` (two runs) | 100 | 3.6 and 3.2 s | 5 and 5 | 366 and 334 | 12 and 12 |
  | the same, `rebuild_wait = 30s`, `statement_timeout` 30 s (two runs) | 100 | 3.2 and 3.4 s | 4 and 5 | 340 and 370 | 0 |
  | format 5, `calipers.preload`, ed52090 | 2 | 4.2 s | 5 | | |
  | `codes_in_pages` | 100 | 0.2 s | 1 (p99 477 ms) | 40 | 0 |

  Without the wait, each sequential scan took 0.2 to 0.3 s, but four clients could not keep up
  with 100 queries a second, and later queries waited behind them, up to 26 s. The rebuild took
  29.5 to 31.7 s under that load (9.7 s reading the table, 19 to 20 s waiting for the encoding),
  against 3.3 to 3.6 s with the queries waiting. `rebuild_wait` was then 0 by default: on a
  lightly loaded node a sequential scan answers sooner than a rebuild of minutes at 10M. calipers's
  automatic REINDEX, when an index outgrows its build, makes the same gap on each standby. HNSW
  and VectorChord keep their whole index in WAL-logged pages, so a standby has it when the swap
  replays.

  The gap grows with the rows. At 500,000 rows (pg_calipers d96aeae, JOURNAL P102) the same three
  variants (preload; `rebuild_wait = 30s`; `codes_in_pages`) gave 50, 9 and 2 bad seconds,
  against 31, 5 and 1 at 300,000. The new cache was ready 79.3 s, 41.6 s and 33.7 s after the
  REINDEX started. If the default gap grows in proportion to the rows, a 10M table would give
  about 16 minutes of slow queries on each standby (not measured). With `codes_in_pages` the
  standby takes the codes from WAL, and the gap stayed at 1 to 2 s at both sizes.

  Since pg_calipers c39e4ef (JOURNAL P119) `calipers.rebuild_wait` defaults to -1: the planner keeps
  the index while the cache is rebuilt, one scan at a time (`calipers.rebuild_passes`) reads the
  table, and the others wait for the cache. `lab/vec/gaptest.py` measures a failover at 500,000
  rows: 100 clients at 100 queries a second, each with a 500 ms `statement_timeout`. The rebuild
  took 8.3 s instead of 104.4 s, and the seconds with a timeout or a p99 over 50 ms fell from 111
  to 10 (93 to 9 with `calipers.preload`, 90 to 10 for a restore without cache files), on library fb1eb542. That library also started rebuild workers again after the cache was made; pg_calipers 07d0ad0 fixed it, and once.py Q1f checks the fix, but gaptest was not run again on it. The queries
  due in those 8 s still timed out: they wait for the cache instead of reading the table. A
  `codes_in_pages` index gave 2 such seconds; on the old library its scans made the cache
  themselves, each timeout ended the work, and it answered no query in 61 s. So, for a large
  table whose standbys must answer at once after a failover, set `codes_in_pages = true` (twice
  the disk): at the default, queries wait as long as the rebuild takes, about 3 minutes at 10M.

  A failover in normal running (`gaptest.py steady`: no REINDEX; the standby replayed 250,000
  inserts and their folds, and served no queries before the promotion) showed a worse fault. On
  library 8adacf50 the new primary answered 0 of 6,126 queries in 61 s. Each scan began to fold
  the cache forward to the newest fold, and each 500 ms timeout ended that work, so it never
  finished. With `calipers.preload` it answered 5,409, with timeouts for the first 7.2 s. Since
  pg_calipers d0c9669 a rebuild worker folds forward, and a timeout no longer ends that work. On
  library 4b3224f2 the new primary answered 6,004 of 6,126 (6,009 with preload). The 122
  timeouts all came in the first 1.3 s; after the first index scan, p50 was 14.1 ms and p99 46.7
  ms. Since pg_calipers dff479d the scans search a view of the older cache while the worker folds
  it forward (below). A container restart moved this work to another host, where the same
  library ran up to 1.8 times faster, so the libraries were run again there in turn (JOURNAL
  P129): the new primary answered 6,076 of 6,126 on library 75ad8b4c, with its 50 timeouts in the
  first 0.6 s, against 6,017 and 1.2 s on 4b3224f2; after the first index scan, p50 was 10.7 and
  10.0 ms and p99 27.9 and 30.2 ms. With `calipers.preload` on, 75ad8b4c answered all 6,126, but the
  node had folded forward before the promotion, so no view was used, and the p99 before the first
  index scan was 441 ms against the 500 ms timeout (one run). gaptest writes nothing to the new
  primary after the promotion. pgvector HNSW in the same test answered all
  6,126 (p50 5.9 ms, p99 10.1 ms; recall not measured here) but took 1,744 s to insert the
  250,000 rows, against 18 to 19 s for calipers (JOURNAL P127).

  A hot standby under steady writes on its primary (`lab/vec/followtest.py`: 250,000 rows built,
  the primary inserting 1,000 rows a second in COPYs of 100 for 300 s, 100 clients sending the
  standby 100 queries a second with a 500 ms timeout). Each of the primary's 13 folds had the
  standby fold its cache forward, and on library 4b3224f2 its scans waited for that: 1,608 of
  33,000 queries timed out, and the p99 was 504 ms (on the first host). Since pg_calipers dff479d a scan searches a view
  meanwhile: the older cache file less the rows removed since (a mask the worker makes from the
  pages before it folds forward), and the records past it as unfolded rows. On one host, in turn
  (JOURNAL P129): library 4b3224f2's standby answered 32,311 (689 timeouts, p99 501 ms, 26 bad
  seconds); 75ad8b4c's answered all 33,000 in each of two runs (p99 38.3 and 55.0 ms, 19 and 21
  seconds of 330 with a p99 over 50 ms, most while a fold-forward ran). The p50 did not change
  (10.0 against 10.4 ms). Exact search, answers timed but not checked against a scan in these runs,
  the table growing from 250,000 to 550,000 rows. pgvector HNSW's standby answered all 33,000 with a p99 of 10.6 ms and 10 such
  seconds, at `ef_search` 40 (approximate); its primary, one COPY session on the same 4 cores,
  inserted 143 rows a second of the 1,000 asked, where it took 876 a second in the writes test
  (`writes.py`, run A; JOURNAL P128).
- A plan made before the cache was lost (a prepared statement's generic plan) answers exactly but
  slowly until the rebuild ends. On 44ae8bd it took 22 to 24 s a query at 10M, against 9.0 s for a
  new plan's sequential scan in one process. Since d17c0b2 it takes 11.9 to 13.9 s, against 11.1
  to 12.4 s for that scan in one process and 10.9 to 11.6 s with 3 workers.

### When the cache is not all in memory: Cohere 10M (pg_calipers 3a7d34b, calipers 1ecf4d9)

**Correction (2026-12-06): each memory budget in this section and the next was about 1.65 GiB too
high.** `memtight.py` sized its memory holder from the machine's free memory (`MemAvailable`,
about 15 GiB). But the shell that starts Postgres runs in a memory cgroup whose limit is 13.35
GiB, and Postgres, its shared buffers and its page cache count against that limit. So "6 GB" gave
Postgres about 4.4 GiB, "4 GB" about 2.4 GiB, and "3 GB" about 1.4 GiB. The share of calipers's files
in memory agrees: 58%, 32% and 18% of 7.1 GB is 3.8, 2.1 and 1.2 GiB. Both engines ran under the
same limit in each session, so the labels are wrong for both. The comparisons have a second fault:
the harness timed the queries it warmed with, which favors calipers (see "Fresh queries at true
memory budgets"). So these comparisons favor calipers, and the fresh-query section replaces them.
We keep the old labels in these two sections so that they match the journal and `log.tsv`. The
harness now sizes the holder from the cgroup's limit. "Fresh queries at true budgets" below
measures both engines again, with queries that the warm-up did not run.

Every 10M table above has the 7.1 GB cache in memory. A competitor can say that calipers needs that
much memory, where PRISM's index is 2.4 GB. To measure it, `memtight.py` starts a process that
holds most of the machine's memory (there is no swap, so it stays resident), until only 6, 4 or
3 GB are left for the page cache, the cache file and the 15.6 GB table together. Each engine runs
alone (the other index marked invalid), at three settings, 300 queries: one untimed pass, then two
timed passes, of which the slower is given. `mincore` gives the share of each engine's files in
memory after a run.

What we found first (pg_calipers d17c0b2): at 6 GB a search of 512 lists read about 20 MiB from disk
and had about 193 major page faults: 25.7 ms a query. The levels past the first are read a row at
a time (128 to 256 bytes), but each fault there read the system's 128 KB read-ahead window, which
wasted the disk and pushed the hot level 0 and sketches (1.7 GB) out of memory. Two changes:

- **The sections read a row at a time are mapped for random reads.** `Segment::read_by_row` names
  the levels past the first and the ids; pg_calipers marks them `MADV_RANDOM` when it maps a cache,
  so a missing page costs that page. At 6 GB, with the same 200 queries warmed and timed: 0
  faults a query (median), 0.03 MiB read, 3.35 ms, as with all memory (2.87 to 3.36 ms).
- **A search asks for each list's rows in doubt at once** (`calipers.prefetch`, default `auto`). With
  random reads, at 4 GB, the faults recorded with their addresses (`perf record -e major-faults
  -d`) fell 94% in the levels past the first (L1 codes 47%, L2 codes 30%, L1 numbers 7%, L3 codes
  5%, L2 numbers 4%) and 3% in level 0 and the sketches; each waits for the one before. Now,
  before a search reads a list's survivors at the next level, it hands each of them to
  `madvise(MADV_WILLNEED)`, so the disk reads them together: at 4 GB, 58 ms against 103 (370
  faults a query against 2,500); at 3 GB, 94 to 95 ms against 198 to 213. The advice costs a
  system call a row: with all memory, on is 8.97 ms against 2.87 off. So `auto`
  asks only in a backend whose searches had more than 128 major faults, and stops after 128
  searches with fewer (3.37 ms with all memory). Asking ahead for the lists' level 0 and sketches
  as well gained nothing and was dropped.
- **A fold reads the map ahead in order.** A fold reads every section of the old cache. With the
  deeper levels read at random, a fold at 10M of a cache whose pages had left memory (checked
  earlier in the server's run, then evicted) took 72.6 s with 1.46 million major faults. While it
  folds, the backend now marks the whole map `MADV_SEQUENTIAL`, then the deeper sections random
  again: 30.1 s, 85,000 faults, the same 7.09 GiB read.
- **A review of these changes** (an agent that read the code) found six faults, none of which
  changed an answer; all are fixed (calipers 1ecf4d9, pg_calipers below):
  - `calipers_prewarm`, a scan with only filter quals (it reads every row's id) and the vacuum and
    fold-forward verdicts read whole sections with random advice on. They now hold the same
    sequential guard as a fold; the guard nests.
  - The kernel also advised the rows added since the last fold, which pg_calipers holds in its own
    memory: wasted system calls. It now advises only the segment's rows and their copies; the
    kernel test searches with such rows and fails if they are advised.
  - Each section was advised apart, which split a map into about 29 regions. Sections that meet
    are now advised as one range: about 9 (once.py's Q7 checks at most 9).
  - `auto` counted faults per backend; now per cache, so a cache out of memory does not turn the
    advice on for one in memory.
  - Since Linux 6.3 the system ignores use through a map marked random when it frees pages, so
    the deeper levels leave memory before level 0 and the sketches. The measurements include this.
- **`calipers_prewarm` read nothing.** Measuring the review's first fault at 10M showed that
  `calipers_prewarm` returned at once with 0 bytes read: its loop summed each byte times zero, and
  the compiler dropped the reads. It has done so since pg_calipers moved to its own repository. It
  now reads each page (`read_volatile`), the map read ahead in order: at 10M, 7.09 GiB from disk
  in 3.8 s, the whole file in memory after. once.py's Q8 evicts a noted cache and checks that a
  prewarm brings it back (3% in memory on the old loop, 100% now).
- After the fixes, at 4 GB with the default `auto`: 59.2 ms a query at 512 lists (348 faults);
  a cold fold 27.7 s.

once.py's Q7 checks that the deeper sections are mapped for random reads and the file's head is
not, also after a fold, and that a search with the advice returns the rows and distances of one
without it; the
kernel's tests check that the advice changes no answer and names only bytes of those sections
(the test fails if level 0 is advised).

Median ms (recall), before and after the changes, against PRISM, at each memory budget:

| memory left | calipers 512 lists (0.9883) | 1,024 (0.9963) | 2,048 (0.9997) | PRISM nprobe 320 (0.9950) | 640 (0.9980) | 1,280 (0.9987) |
|---|---|---|---|---|---|---|
| all (14.8 GB) | 3.30 / 3.36 | 5.04 / 4.67 | 7.52 / 7.20 | 12.5 | 21.1 | 38.7 |
| 6 GB | 31.1 / 26.7 (second pass 10.3) | 42.0 / 11.9 | 46.1 / 29.4 | 11.7 | 20.5 | 38.5 |
| 4 GB | 81.0 / 61.7 | 99.5 / 77.0 | 118.6 / 84.0 | 13.3 | 23.3 | 45.1 |
| 3 GB | 136.2 / 98.0 | 193.4 / 129.6 | 262.3 / 158.8 | 16.7 | 29.2 | 54.4 |

calipers's cells give d17c0b2 / the new build. In memory after the runs: calipers's files 58%, 32% and
18% at 6, 4 and 3 GB; PRISM's 97%, 88 to 92% and 55%. At 6, 4 and 3 GB the table stayed almost all on
disk (0% in memory for calipers's runs, 0.1% to 10% for PRISM's), so the rows each engine reads from
it (PRISM reranks 40 to 55 a query) are disk reads in these times.

What this shows:
- **With memory for most of its cache, calipers is as fast as PRISM or faster at high recall.** At
  6 GB, 0.9963 in 9.4 to 11.9 ms against PRISM's 0.9980 in 20.3 to 20.5 ms, and 0.9997 in 26 to
  29 ms, above PRISM's recall at nprobe 1,280, the highest setting we ran (0.9987 in 38.5 ms). We
  did not run PRISM above 1,280, and its recall there was 0.9990, 0.9993 and 0.9987 on its three
  builds (queries 0 to 299). At 512 lists the cache was still
  settling after the run with all memory (26.7 ms, then 10.3 ms in the second pass).
- **With less, PRISM is faster.** Column by column, at 4 GB 1.9 to 4.6 times (13.3 ms at 0.995
  against 61.7 ms at 0.988); at 3 GB, 2.9 to 5.9 times. Its index fits; calipers's deeper levels, which its exact bounds
  need, do not.
- **The changes cut calipers's time under pressure by 1.2 to 3.5 times**, and cost nothing with all
  memory.

What a competitor could still say then: calipers needed about its cache file's size in memory (7.1
GB at 10M) for full speed; PRISM needs 2.4 GB. The next section measures the same table again on
later builds.

### The memory gap and the low-recall tail, again (pg_calipers 3b33f4e, calipers a2ef016)

After the section above, two objections stood. With 4 or 3 GB of memory for the 10M table and its
index, PRISM was faster. Near 0.92 and 0.96 recall, PRISM's p95 was lower. This section narrows
both gaps and closes neither in full. While they wrote new tests, two agents also found two faults
in our harness and one in pg_calipers. All three are fixed. The journal (P39) has the details.

What changed in the index:

- **Rows ordered within their lists** (calipers 39d94af, on by default). The build stores each
  list's rows so that rows near each other in space are near each other in the file. A search
  reads the same rows and gives the same answers from 12% to 20% fewer pages (Cohere 1M: 1,484
  pages a query against 1,692).
- **`sketch_dims`**, a new reloption that sets the sketch's length. The default, 0, keeps the
  kernel's choice (192 bits on Cohere). At 1M and 160 lists, 256 bits let 441 rows a query past
  their sketches against 1,253, and a search reads 787 pages against 1,484, at the same recall.
  We recommend 256 for tables of millions of rows. It adds 8 bytes a row: the 10M cache is 7.2 GB.
- **The last level asked for ahead** (calipers 195e2d5). A search that asks for rows ahead now also
  asks, before it reads any of a list's rows, for those that will reach the last level, and for
  their ids. The answer does not change. At 4 GB, major faults fell from about 234 to 56 a query.
- **The first level read a row at a time past the sketches** (calipers a2ef016). With 256 bits,
  about 2 rows in 100 of a list pass their sketches. Before, the fault on each such row read the
  system's 128 KiB read-ahead window, most of the list, to use 128 bytes. Now a search that asks
  ahead asks for each row's first and second levels when its sketch passes. While its searches
  ask ahead, pg_calipers maps the first level for random reads. An exact search, or a search whose
  cache is in memory, keeps the system's read-ahead.
- **`calipers.tail = 0.35`** for recall below 0.98: a setting you make by hand (see below).

**Cohere 10M, all memory.** 256-bit sketches, ordered rows. calipers and PRISM alternated twice,
4 clients, 300 queries. Median ms, then p95 ms. This session ran about 15% slower than the 10M
table above for both engines.

| recall | calipers, `calipers.tail` 0.5 (default) | calipers, `calipers.tail` 0.35 | PRISM |
|---|---|---|---|
| ~0.91 | 128 lists (0.913): 1.70, p95 3.30 to 3.44 | 128 (0.909): 1.42 to 1.56, p95 2.63 to 2.93 | nprobe 40 (0.917): 1.83 to 2.07, p95 2.53 to 2.88 |
| ~0.96 | 256 (0.964): 2.20 to 2.38, p95 5.07 to 5.19 | 256 (0.960): 2.09 to 2.19, p95 4.11 to 4.20 | 80 (0.955): 2.99 to 3.09, p95 4.03 to 4.59 |
| ~0.98 | 384 (0.982): 2.93 to 2.95, p95 6.67 to 7.03 | 512 (0.984): 3.13 to 3.20, p95 4.73 to 5.55 | 160 (0.982): 5.72 to 5.82, p95 7.82 |
| ~0.994 | 768 (0.994): 4.61 to 4.80, p95 11.0 | 1,536 (0.994): 7.62, p95 10.3 to 11.3 | 320 (0.995): 11.2 to 11.3, p95 14.7 to 14.9 |

In an earlier run of the same index, calipers gave 0.9997 at 2,048 lists in 8.1 to 8.3 ms (p95 16.5
to 17.7). PRISM at nprobe 1,280, the highest setting we ran, gave 0.9987 in 37.2 ms (p95 46.6).

Why the tail: calipers's slowest queries are the same queries in each run, and they read nothing
from disk. In the kernel lab, the slowest 5% read as many rows as the rest, but let 4 to 7 times
more rows past their sketches. Their neighbours lie in a crowd at nearly the same distance, so a
bound rules out fewer rows. A smaller share (`calipers.tail`) drops more of those rows in each list,
and the same recall then takes more lists. `calipers.recall` still chooses lists for a share of 0.5,
so for the shorter tail, set `calipers.probes` and `calipers.tail` yourself. Above about 0.98 recall,
0.5 is faster.

**With less memory** (`memtight.py`, as in the section above; both engines in the same session, run
twice at 4 and 3 GB; 300 queries; median ms). calipers at 512, 1,024 and 2,048 lists (recall 0.988,
0.996 and 0.9997), and in the second run at 768 and 1,536 lists with a share of 0.35 (0.989 and
0.994). PRISM at nprobe 320, 640 and 1,280 (0.995, 0.998 and 0.9987), and in the second run at 160
(0.982). Where a cell has two numbers, they are the two runs.

| memory left | calipers 512 / 1,024 / 2,048 | calipers at 0.35: 768 / 1,536 | PRISM 160 / 320 / 640 / 1,280 |
|---|---|---|---|
| 6 GB | 7.1 / 7.7 / 11.9 | | - / 21.2 / 28.1 / 48.8 |
| 4 GB | 20.5, 23.0 / 26.0, 29.9 / 35.6, 34.2 | 15.1 / 17.0 | 5.2 / 17.9, 20.2 / 25.5, 39.8 / 47.7, 68.7 |
| 3 GB | 34.1, 34.7 / 40.6, 41.5 / 47.9, 45.7 | 16.9 / 21.2 | 8.3 / 19.0, 17.0 / 31.9, 32.9 / 61.5, 59.3 |

p95 at 4 GB: calipers 81 to 282 ms with a share of 0.5, 72 and 88 with 0.35; PRISM 7 to 91. At 3 GB:
calipers 155 to 388 and 89 to 109; PRISM 13 to 83. PRISM's times moved by up to 1.6 times between
the two runs at 4 GB. The disk, which all runs share, causes this.

What this shows:

- **With all memory, `calipers.tail = 0.35` closes the p95 gap at low recall.** At 0.91 and 0.96
  recall, calipers's p95 equals PRISM's and its median is 20% to 30% lower. At 0.98, both are lower.
- **With 6 GB, calipers's median was 1.6 to 4.1 times lower than PRISM's** in this old harness
  (the label was about 1.65 GiB too high, and the timed queries were the warm-up's; see "Fresh
  queries at true memory budgets"). The range spans PRISM's four sessions at this label: 11.7 to
  21.2 ms at nprobe 320, 19.6 to 28.1 at 640 and 37.8 to 48.8 at 1,280; the table's session was
  the slowest. The recalls differ: calipers 0.988, 0.996 and 0.9997, PRISM 0.995, 0.998 and 0.9987.
- **With 4 GB, the two are level near 0.995 recall, and calipers is faster above.** 17.0 ms at
  0.994 against 17.9 to 20.2 at 0.995; 34.2 to 35.6 ms at 0.9997 against 47.7 to 68.7 at 0.9987
  (nprobe 1,280, the highest we ran). Near 0.98, PRISM is about 3 times faster (5.2 ms at 0.982
  against 15.1 at 0.989).
- **With 3 GB, PRISM is faster up to 0.998 recall** (31.9 to 32.9 ms at 0.998, against 40.6 to
  41.5 for calipers at 0.996). calipers gives 0.9997 in 45.7 to 47.9 ms; PRISM at nprobe 1,280 (0.9987)
  takes 59.3 to 61.5.
- **Against the section above** (192-bit sketches, rows in input order, pg_calipers 3a7d34b), calipers
  is 2.4 to 3.0 times faster at 4 GB and 2.8 to 3.5 times at 3 GB.

What a competitor can still say:

- With 4 GB or less, calipers's p95 is 2 to 10 times PRISM's, and below about 0.99 recall PRISM's
  median is lower too. Each row a search reads past its sketch costs a page. A layout that keeps a
  row's levels together would read 31% fewer pages (the 1M study), but it needs a new format.
- calipers's cache at 10M is 7.2 GB, PRISM's index 2.4 GB.
- The shorter tail is a manual setting. `calipers.recall` does not choose it.

**`four_bit_levels` with less memory** (pg_calipers 3b33f4e; the same 10M table, 256-bit sketches,
ordered rows; two runs at 4 and 3 GB, one at 6 GB and with all memory; PRISM in the same session;
median ms). The int8 columns are from the table above, except with all memory: that row was
measured after the int8 index was built again on 3b33f4e, with PRISM again (PRISM's two numbers).

| memory left | 4-bit 512 / 1,024 / 2,048 | 4-bit at 0.35: 768 / 1,536 | int8 512 / 1,024 / 2,048 | int8 at 0.35 | PRISM 160 / 320 / 640 / 1,280 |
|---|---|---|---|---|---|
| all | 3.35 / 5.59 / 9.32 | 3.70 / 6.37 | 3.23 / 5.29 / 8.90 | 3.96 / 7.02 | 4.92, 5.00 / 11.65, 11.50 / 20.95, 20.32 / 37.78, 36.75 |
| 6 GB | 16.85 (8.18 in the second pass) / 7.97 / 11.11 | 4.33 / 7.40 | 7.1 / 7.7 / 11.9 | | 8.60 / 15.54 / 22.19 / 41.03 |
| 4 GB | 21.3, 22.7 / 27.5, 30.2 / 32.4, 41.3 | 12.1, 13.9 / 16.0, 17.8 | 20.5, 23.0 / 26.0, 29.9 / 35.6, 34.2 | 15.1 / 17.0 | 8.3, 5.5 / 15.4, 19.0 / 22.7, 39.1 / 45.5, 68.4 |
| 3 GB | 31.5, 40.3 / 40.2, 41.9 / 48.7, 50.8 | 17.5, 18.1 / 21.0, 21.9 | 34.1, 34.7 / 40.6, 41.5 / 47.9, 45.7 | 16.9 / 21.2 | 8.3, 8.5 / 16.8, 17.6 / 35.5, 34.0 / 60.6, 61.2 |

The 4-bit cache is 6.3 GB against 7.2 (12.5% smaller), with the same recall at every setting.
With less memory, its medians and its p95 (at 4 GB, 83 to 274 ms with a share of 0.5 and 54 to 91
with 0.35) are those of the int8 index, within the spread of the runs. More of the smaller file
stays in memory (36% against 30% at 4 GB), and the time does not change. With all memory, 4-bit
levels are 4% to 6% slower in median at the default share and no slower at 0.35 (PRISM moved by 3%
or less between the two sessions); on the 192-bit build they were 5% to 12% slower (see "Storing
the index once"). In
this session, with 6 GB, calipers with a share of 0.35 gave 0.994 recall in 7.40 ms against PRISM's
0.995 in 15.54 ms.

Defaults, and why:

- **Format 5** (the index stored once) for new indexes: half the disk at 10M (7.3 GB against
  14.4) at the same speed, except for `calipers.replaced_cache_keep` (an hour by default) after
  each fold, when it too holds 14.4 GB. The cost: a node without a cache answers from the table,
  exactly and at sequential-scan speed, for about 3 minutes at 10M while a worker makes the cache.
  `codes_in_pages = true` builds format 4, which keeps the codes in the pages too.
- **`four_bit_levels` off.** It saves 12% of the cache, costs 4% to 12% of the median with all
  memory, and gains no time with less.
- **`sketch_dims` 0** (the kernel's choice: 192 bits on Cohere). At 1M, 256 bits cost 10% to 25%
  in median at high recall. At 10M, 256 bits with ordered rows, against 192 bits on the build
  before, were 11% to 28% faster below 0.97 recall, the same at 0.996 and 8% slower at 0.9997
  (with a p95 20% lower), and with 4 GB of memory 35 ms against 62 at 512 lists. We recommend 256 for tables of millions of rows. We did not make it the default
  for large tables: we have no measurement between 1M and 10M rows.
- **`calipers.tail` 0.5**, the share that `calipers.recall`'s table was measured with. It is faster
  above 0.98 recall. Below 0.98, set 0.35 with 1.5 to 2 times the lists.

Faults found in the harness and in operations, and fixed:

- **robust.py compared the index with itself in three checks.** Its sequential side kept
  `enable_seqscan` off from the index side of the same transaction (SET LOCAL lasts to the end of
  the transaction). With every scan type disabled, Postgres 18 takes the cheaper disabled path:
  the index scan. Also, psycopg prepares a statement it has run five times, and the prepared plan
  then ignores later settings. So the exact, concurrent-reader and cache checks compared the index
  with itself. The checks by row id (MVCC, replica, promotion) were sound. Now each side sets all
  three scan types, each side has its own SQL text, no connection prepares statements by itself,
  and the harness stops unless the index side plans only calipers index scans and the other side a
  sequential scan, in the check's own transaction. On 3b33f4e all 14 tests pass on the fixed
  harness (see "Correctness under load").
- **A base backup could hold no cache.** pg_basebackup lists a directory, then copies its files.
  A fold between the two steps renamed its temporary file to the new cache and removed the old
  one, so the backup held a half-written temporary file and no cache. The restored node then made
  the cache again from the table. Now a file being written is named `pgsql_tmp...`, which base
  backups skip. A fold also keeps the file it replaced for `calipers.replaced_cache_keep` (one hour
  by default). check.sql checks both. On 3b33f4e, `ops.py`'s backup test passes: during four base
  backups of a 300k-row table, the primary folded 13, 38, 2 and 20 times. Each backup with caches
  in backups held 1 or 2 cache files and no temporary file. Each restored node folded its cache
  forward over the WAL without reading the table (from fold 6 to 18 in 0.7 s, for example), and
  its answers had 0 differences. With `calipers.cache_in_backups = off`, the restored node made the
  cache from the table in 6 s, as designed.
- **Operations** (`lab/vec/ops.py`, Cohere 100k, an agent wrote it): point-in-time recovery to a
  restore point, to an LSN and to the end of the archive, row by row against the writers' log;
  logical replication to two subscribers; pgbouncer in transaction mode, with prepared statements
  and `SET LOCAL`; pg_upgrade from Postgres 17. All 17 of its results pass on 3b33f4e, and again on
  1dc1296 (the upgrade now from pg_calipers 0.3.0 on Postgres 17; `log.tsv` labels these rows
  `pg-fold`, the build directory). A restore past a REINDEX (the end of the archive here) makes the
  new build's cache from the table, since the backup holds only the old build's: 1.3 s at 100k rows.
  A subscriber whose index was built before the initial copy has a model made from 10,000 rows. On
  3a7d34b it searched 1.7 times slower than the other subscriber until a REINDEX. On 1dc1296 the
  automatic rebuild rebuilt it from 100,000 rows after the copy, with no step by hand, and it
  searched in 2.25 ms, against 3.43 ms for the subscriber that made its index after the copy (one
  run each; the publisher 3.75 ms).
- **An hour of writes with a hot standby** (`lab/vec/soak.py`, Cohere 1M, pg_calipers 56e6926). A
  primary and a streaming standby (`hot_standby_feedback` on, pg_calipers preloaded with
  `calipers.preload`, `calipers.replaced_cache_keep = 0`), and autovacuum on with a 10 s naptime. The
  table started with 200,000 rows. Two writers each ran transactions that inserted 50 new rows,
  deleted 50 at random and gave 25 a new vector, about 310 rows a second in all: 1.08 million rows
  changed in the hour, and the table ended with 384,820. One reader on each node searched at
  `calipers.recall` 0.95 with no pause (3.6 million queries on the primary, 3.5 million on the
  standby). Every minute, on each node in one REPEATABLE READ snapshot, 10 queries by the index at
  `calipers.recall = 1` were compared with a sequential scan. Results:
  - 58 checks, 0 differences on either node; at the end, 0 of 100 on each node, and the same row
    count on both.
  - No ERROR in either server's log, no client error, no crash, and no replay lag at any check.
  - One cache file on each node at every check (254 MB at the end). No invalid index was left.
  - The worker rebuilt the index once, at 1,937 s: vacuum had removed 218,196 rows, more than the
    200,000 of the build. The REINDEX CONCURRENTLY took 20.8 s, the standby replayed it, and
    neither node gave a wrong answer. The index's pages went from 150 MB to 10 MB.
  - At `calipers.recall` 0.95, the 10-query checks found 0.963 on the primary and 0.956 on the
    standby on average (lowest 0.92 and 0.89), and the final 100 queries 0.983 and 0.975.
  - The median query time rose from 0.63 to 1.10 ms, and p99 from 1.62 to 3.56 ms, as the table
    grew 1.9 times. The largest backend's memory rose from 16 to 38 MB on the primary and stayed at
    38 MB from 2,694 s; on the standby it reached 55 MB and fell to 20 MB after the rebuild.
  - Limits: one hour on one machine, not days. The run is one sample of each setting.
- **Four hours of writes on the mask build** (JOURNAL P111, pg_calipers bdf461ec). The same script
  with a check every 2 minutes, about 154 rows changed a second, for 14,400 s. The table grew from
  200,000 to 631,798 rows (2.17 million rows changed).
  - 116 checks, 0 differences on either node; at the end, 0 of 100 on each node.
  - No ERROR, WARNING or PANIC in either server's log, no client error, no replay lag. One cache
    file on each node at every check. No invalid index was left.
  - The worker rebuilt the index twice (26.0 s at 2.5 times the build's rows, 72.5 s at 3.2
    times). Autovacuum ran 12 times and wrote masks, and later folds replaced them.
  - At `calipers.recall` 0.95, the 10-query checks averaged 0.954 on both nodes (lowest 0.84), and
    the final 100 queries found 0.966 on both.
  - The primary's median rose from about 1.1 to 1.5 ms as the live rows grew 3.2 times, and its
    highest p99 was 7.89 ms (standby 8.87 ms). The time fell after most autovacuums, most on the
    standby. The largest backend's memory peaked at 144 MB during the second rebuild and ended at
    66 MB.
  - Limits: four hours on one machine with 4 cores; no HNSW or VectorChord soak to compare.

On 3b33f4e, once.py passes 63 of 63, and check.sql passes with and without the preload library:
all 144 counts of queries that differ from a sequential scan are 0, and the only ERRORs are the 7
the script announces. (once.py and check.sql ran on a build whose source differs from 3b33f4e
only in one setting's description.) The kernel's 70 tests pass in the default, overflow-checked
and baseline x86-64 builds.

### Fresh queries at true memory budgets (pg_calipers 41e5f23, calipers 7e385ec)

The two sections above have two faults in their method. First, their budgets were about 1.65 GiB
too high (see the correction at the start of "When the cache is not all in memory"). Second,
`memtight.py` timed the same 300 queries that it used to warm the cache. A small set of queries
reads a small set of pages, and these stay in memory. So those tables favor the engine whose
queries touch more bytes, which is calipers.

`memfresh.py` fixes both. The memory holder takes the cgroup's free memory less the budget. The
budget is then what Postgres, its 2 GB of shared buffers and the page cache can use together. For
each engine and setting, the harness restarts Postgres (which empties its shared buffers), drops
the page cache, runs queries 0 to 299 untimed, and then times queries 300 to 599 once. No timed
query ran before in that state. Each engine runs alone (the other index is marked invalid). The
table is Cohere 10M (768 dimensions, halfvec); calipers's index has 256-bit sketches, ordered rows,
row records (`PROVEN06`) and the first list's front (kernel 7e385ec).

Median ms, then p95 ms (recall in brackets). A share of 0.35 is `calipers.tail = 0.35`.

| budget | near 0.983 | near 0.99 | near 0.997 | near 0.999 |
|---|---|---|---|---|
| 4 GiB, calipers | 512 lists at 0.35 (0.982): 8.03, p95 32.6 | 1,536 at 0.35 (0.991): 13.0, p95 49.6 | 1,024 (0.997): 16.7, p95 96.3 | 2,048 (0.999): 21.5, p95 150 |
| 4 GiB, PRISM | nprobe 160 (0.984): 11.6, p95 19.0 | 320 (0.994): 20.3, p95 32.2 | 640 (0.998): 32.8, p95 45.7 | 1,280 (0.9993): 54.6, p95 75.3 |
| 3 GiB, calipers | 8.09, p95 39.7 | 13.7, p95 70.6 | 19.4, p95 125 | 22.2, p95 212 |
| 3 GiB, PRISM | 12.5, p95 21.1 | 21.6, p95 34.6 | 37.3, p95 51.8 | 66.2, p95 89.5 |

The mean ms at 4 GiB, in the same order: calipers 11.6, 18.3, 27.7 and 40.0; PRISM 12.4, 21.1, 33.7
and 56.5. At 4 GiB, 49% of calipers's files stayed in memory, and 66% to 77% of PRISM's (plus its
shared buffers). The same harness with the old, too-high labels gave the same picture at about
2.3 GiB: calipers's median 1.6 to 2.6 times lower, its p95 1.5 to 2.5 times higher. At about 1.3 GiB,
calipers ran (p95 64 to 325 ms), and PRISM did not: its 2 GB of shared buffers did not fit, and the
kernel's out-of-memory killer stopped the run. A smaller `shared_buffers` would let PRISM run there.

What this shows:

- **With fresh queries, calipers's median is lower than PRISM's at every recall**: 1.4 to 1.5 times
  near 0.983, 1.6 near 0.99, 1.9 to 2.0 near 0.997 and 2.5 to 3.0 near 0.999. In each column,
  PRISM's recall is a little higher (by 0.0003 to 0.003).
- **Its p95 is 1.5 to 2.4 times PRISM's.** The objection "with 4 GB or less, calipers's p95 is 2 to 10
  times PRISM's" came from the faulty method. With fresh queries and true budgets, the factor is
  1.5 to 2.4.
- **PRISM is not faster up to 0.998 recall at 3 GiB.** calipers gives 0.997 in 19.4 ms against PRISM's
  0.998 in 37.3 ms.

**Why calipers's slowest queries are slow** (`where3.py`: the same steps, 1,024 lists at 4 GiB, with
each query's CPU time, major faults and bytes read, and a CPU profile):

| queries | wall ms | on CPU ms | major faults | MiB read |
|---|---|---|---|---|
| fastest half | 10.2 | 8.2 | 0.2 | 1.1 |
| 50% to 95% | 36.5 | 29.7 | 11.2 | 8.2 |
| slowest 5% | 127.5 | 112.4 | 153 | 30.7 |

The slow queries read more from disk, and they spend that time on the CPU, not asleep. In the
profile, 53% of the backend's CPU time is in `madvise`, and 25% is in one function, `iowrite16`.
This function writes the virtio disk's doorbell, and each write is an exit to the hypervisor.
calipers asks for each row with its own `madvise` call, and each call submits its own read. A test
program read 20,000 cold pages of the cache file: with one `madvise` a page, 157 ms of system CPU;
with io_uring, 64 reads a submit, 82 to 91 ms. The wall time was the same, 317 to 332 ms, because
this disk gives about 60,000 reads a second. So batched submits would save CPU, but the slowest
queries are bound by how many pages they read. A slow query that reads 30.7 MiB (7,900 pages)
cannot take less than about 130 ms on this disk.

With 256-bit sketches, then: with less memory than its cache, calipers's p95 was 1.5 to 2.4 times
PRISM's. Each row that passes its sketch costs a page read when its record is not in memory, and
PRISM's index (2.4 GB) mostly stays in memory.

**Longer sketches with less memory.** Fewer rows past their sketches means fewer pages read. In the
lab (Cohere 1M, 1,000 lists, records, 160 lists probed), 384-bit sketches let 292 rows a query past
against 559 with 256 bits. At the same share, recall falls a little (0.9915 against 0.9940), and a
share of 0.6 restores it. At equal recall, 384 bits at a share of 0.6 read 23% to 27% fewer scattered
pages (p95 28% fewer), and cost about 1.5 times the CPU with all memory at 1M.

We built the 10M index again with `sketch_dims = 384` (1,154 s; the cache is 160 MB larger) and ran
the same steps, PRISM in the same session. Median ms, then p95 ms (recall); MiB read from disk a
query (the backend's `read_bytes`) in the last column:

| budget | calipers, 384-bit sketches | PRISM | MiB read: calipers / PRISM |
|---|---|---|---|
| 4 GiB | 768 lists at 0.35 (0.986): 8.31, p95 18.9 | nprobe 160 (0.984): 13.0, p95 22.1 | 1.13 / 2.29 |
| 4 GiB | 1,024 (0.996): 12.1, p95 36.7 | 320 (0.994): 19.5, p95 30.1 | 1.93 / 4.25 |
| 4 GiB | 2,048 (0.998): 17.4, p95 45.3 | 640 (0.998): 31.0, p95 43.6 | 1.97 / 5.04 |
| 4 GiB | 3,072 at 0.6 (0.9993): 26.3, p95 80.5 | 1,280 (0.9993): 54.4, p95 72.0 | 2.97 / 6.45 |
| 3 GiB | 768 at 0.35 (0.986): 8.72, p95 20.6 | 160 (0.984): 11.5, p95 18.5 | 1.38 / 3.07 |
| 3 GiB | 2,048 (0.998): 18.6, p95 55.2 | 640 (0.998): 33.4, p95 46.7 | 2.57 / 9.88 |
| 3 GiB | 3,072 at 0.6 (0.9993): 27.4, p95 95.2 | 1,280 (0.9993): 62.8, p95 86.6 | 4.52 / 16.6 |

With all memory (the first 300 queries, two runs; PRISM in the same session): 384 lists (0.981)
in 2.74 to 3.05 ms against PRISM's 0.982 in 5.47; 1,024 (0.995) in 6.55 to 7.29 against 0.995 in
10.0 to 10.5; 2,048 at a share of 0.6 (0.9997) in 13.6 ms, where PRISM at nprobe 1,280 (0.9987,
the highest setting we ran) takes 38.3 to 38.9 ms.

What this shows:

- **With 384-bit sketches, calipers reads less from disk than PRISM** at every recall, and its p95 is
  near PRISM's. At 4 GiB it is lower near 0.985, 4% higher at 0.998 and 12% higher at 0.9993. At
  3 GiB it is 10% to 18% higher. Its median stays 1.3 to 2.3 times lower.
- **Against 256 bits** at 4 GiB, the p95 at 0.998 falls from 96 ms (1,024 lists, 0.997) to 45 ms,
  and at 0.9993 from 150 to 81.
- **With all memory, calipers stays faster than PRISM** at every recall: against PRISM in the same
  session (the three rows above), 1.4 to 2.0 times, and 2.8 to 2.9 times at the top. Against
  PRISM's runs in both sessions of the table below, 1.3 to 2.1 times, and 2.6 to 2.9 at the top.

**The cost with all memory.** We built the 256-bit index again on the same build and ran the same
settings twice, PRISM in the same session (the first 300 queries; median ms, p95 ms, and queries a
second with 4 clients):

| recall | 256-bit sketches | 384-bit sketches | PRISM |
|---|---|---|---|
| ~0.982 | 384 lists: 2.26 to 2.52, p95 6.7 to 7.3, 943 to 955 q/s | 384 (0.981): 2.74 to 3.05, p95 4.4 to 4.5, 1,065 to 1,190 q/s | nprobe 160: 4.92 to 5.48, p95 6.5 to 7.6, 726 to 816 q/s |
| ~0.988 | 512: 2.64 to 2.90, p95 7.8 to 8.5, 862 to 904 | 512: 3.86 to 3.90, p95 5.4 to 5.6, 1,015 to 1,027 | |
| ~0.994 | 768: 3.61 to 3.64, p95 10.9 to 11.7, 700 to 731 | 768 (0.993): 5.05 to 5.54, p95 7.2 to 7.6, 739 to 785 | 320 (0.995): 9.70 to 10.5, p95 13.2 to 13.9, 323 to 379 |
| ~0.996 | 1,024: 4.36 to 4.57, p95 13.9 to 14.1, 607 to 621 | 1,024 (0.995): 6.55 to 7.29, p95 9.3, 571 to 604 | 640 (0.998): 19.2 to 21.0, p95 26.0 to 28.0, 150 to 160 |
| 0.9997 | 2,048: 7.83 to 8.32, p95 19.6 to 19.7, 397 to 401 | 2,048 at 0.6: 13.6, p95 18.5, 312 | 1,280 (0.9987): 35.9 to 38.9, p95 45 to 48, 85 to 92 |

With all memory, 384 bits raise the median by 20% to 65%, lower the p95 by 6% to 38%, and give the
same or more queries a second with 4 clients up to 0.993 recall (up to 25% more at 0.982 and
0.988). At 0.995, 384 bits gave 571 to 604 queries a second, against 607 to 621 for 256 bits at
0.996. The longer sweep reads the sketches in order; the rows it no longer lets past were random
reads of memory, which 4 clients share.

Against the PRISM row of closest recall, in median:
- With 256-bit sketches, calipers is 2.0 to 2.4 times faster at 0.982, 1.7 to 2.1 at 0.988 (PRISM
  0.982), 2.7 to 2.9 at 0.994 and 2.1 to 2.4 at 0.996 (PRISM 0.995), and 4.3 to 5.0 at 0.9997
  (PRISM 0.9987). So 1.7 to 2.9 times up to 0.996.
- With 384-bit sketches, 1.6 to 2.0 times at 0.981, 1.3 to 1.4 at 0.988 (PRISM 0.982), 1.8 to 2.1
  at 0.993 and 1.3 to 1.6 at 0.995 (PRISM 0.995), and 2.6 to 2.9 at 0.9997 (PRISM 0.9987). So 1.3
  to 2.1 times up to 0.995.

(calipers's 256-bit times here are 14% to 24% below those in "The
memory gap and the low-recall tail, again", and PRISM's 7% to 15%: part of the change is the session,
part is this build's row records and first list's front.)

We recommend `sketch_dims = 384` for a table whose cache does not stay in memory, or where the
p95 and the throughput of several clients matter more than one client's median, with
`calipers.tail = 0.6` for recall above 0.998. With 384 bits and a share of 0.5, recall stops near
0.9987. `calipers.recall` still chooses lists for a share of 0.5.

What a competitor can still say: under memory pressure, calipers's p95 is up to 18% higher than
PRISM's (lower near 0.985 at 4 GiB), though its median is 1.3 to 2.3 times lower. calipers's cache
(7.7 GB with 256-bit sketches, about 160 MB more with 384) is about 3 times the size of PRISM's index
(2.37 GiB), and twice that for an hour after each fold (`calipers.replaced_cache_keep`). The longer sketch and the share are settings, not defaults.

### Several machines: `lab/vec/multinode.py` (pg_calipers 3b33f4e, fixes in 41e5f23)

The question: does calipers stay correct, and how fast is it, when its nodes are on different
machines? An agent wrote `lab/vec/multinode.py`. Each "machine" is a cluster on loopback. Every
link between them (replication, pg_basebackup, pg_rewind, postgres_fdw and the clients) goes
through a TCP proxy that adds a one-way delay (2 ms unless noted) and can cut the link and heal
it. Postgres listens on 127.0.0.1 only. Data: Cohere 100k. Each check compares the index's top 10
with a sequential scan in the same REPEATABLE READ snapshot, and EXPLAIN in that snapshot must show
a calipers index scan on one side and a Seq Scan on the other. Each node is also checked row by row
against the writers' committed transactions.

| Test | Result |
|---|---|
| Synchronous standby (`remote_apply`), read your writes | 2 ms: 2,867 writes, each read back on the standby through the index (the written vector first, a deleted row absent): 0 failures; 540 exactness checks on the standby during the writes: 0 differ. A write took 11.8 ms at p50, 18.2 at p95 (round trip 4.9 ms). 20 ms: 482 writes read back, 367 checks, 0 failures. |
| Failover under writes, then pg_rewind | Two rounds (A to B, then B to A). 1,484 + 2,134 and 1,482 + 2,135 transactions; 0 acknowledged writes lost; the new primary's rows equal the writers' log. Exactness 100 of 100 on the new primary and on the rewound node. |
| A standby and its cascade cut off for 80 s | Meanwhile the primary folded and ran REINDEX CONCURRENTLY. 5,584 transactions, 0 lost. 881 checks on the standby during the cut: 0 differ. After the link healed, both nodes 100 of 100, rows identical. |
| Promotion while the standby rebuilds its cache | 55 rounds of delete, VACUUM, insert and fold during the 15.7 s rebuild. 200 exactness checks and 210 checks of the rows written: 0 failures. |
| Recovery conflicts (`hot_standby_feedback` off) | Only snapshot conflicts (52); no lock or buffer-pin conflicts. Index and sequential-scan transactions were cancelled at the same rate. |
| Three shards behind a coordinator | calipers's merged answer is exact (0 of 200 differ). |

Three shards, 2 ms links, 200 queries, median and p95 ms:

| Engine | Recall | Through postgres_fdw | Scatter from the client |
|---|---|---|---|
| calipers (default, exact) | 1.000 | 84.7 / 89.4 | 7.84 / 9.15 |
| HNSW, ef_search 40 | 0.9465 | 86.6 / 93.6 | 7.33 / 8.09 |
| HNSW, ef_search 100 | 0.978 | 89.9 / 95.7 | 8.21 / 9.34 |

Through postgres_fdw the time is the coordinator's: it queries the shards one after another and
ships each row's 768 floats. Scattered from the client, calipers's exact answer costs about what
HNSW's approximate one does.

Faults found, and fixed in pg_calipers 41e5f23 (each test passes there):

- **`calipers.preload` stopped while a concurrent index build waited.** The check of a database was
  one transaction over every calipers index in it. An index that CREATE INDEX CONCURRENTLY has not
  built yet has no pages, and reading its metapage raised an ERROR that ended the check. While such
  a build waited, a standby made no cache for its other indexes: none after 60 s, against 3.5 s,
  and its first query planned a sequential scan. Now the check passes over an index with no pages
  and looks at each index in a subtransaction of its own: 1.5 s, 0 ERRORs, an index plan first.
- **Standbys kept the caches of replaced files.** Replay runs no extension code, so a standby
  removed the cache of an index dropped or built again on the primary only when a backend that had
  it mapped committed a transaction afterwards. After a ROLLBACK, a disconnect or a restart, the
  file stayed: one full cache per REINDEX per standby (59 MiB at 100k, about 6 GiB at 10M). Now the
  database's cache directory is swept when a rebuild publishes, when a fold forward ends, at each
  preload check and at a backend's first cache. After REINDEX, a restart, a fold and another build:
  0 old files.
- **The README was wrong about pg_rewind.** It said pg_rewind skips files in `pgsql_tmp`
  directories. It removes them from the node it rewinds and does not copy them, so with
  `calipers.cache_in_backups = off` the rewound node makes its caches from the table. By default it
  copies the other node's caches whole (on 100k rows, 5.5 s against 0.8 s). The README now says so.

With 1% of packets dropped in each direction on every link (`lab/vec/netfault.py`, nft rules in a
namespace with only loopback; JOURNAL P114), the sync test (2 and 20 ms), the two failovers with
pg_rewind and the partition test (both at 20 ms) passed again: 0 read-back failures, 0 acknowledged
writes lost, 0 mismatched answers. A standby whose link dropped every packet without a reset for
75 s, while the primary folded 227 times (past the 128 in the metapage's history), gave 0 mismatched
answers of 540 during the cut, caught up in 4.3 s after it, made its cache from the table once, and
then answered exactly.

Not tested: bandwidth limits, bursts of loss, a cache directory outside PGDATA, 20 ms links for
shards, and 10M rows across machines.

### New SQL features

- **halfvec.** `halfvec_l2_ops` and `halfvec_cosine_ops`, and classes for `halfvec[]`. The index
  uses the floats that the halves stand for, as pgvector's operators do.
- **Inner product.** `vector_ip_ops` and `halfvec_ip_ops` order by `<#>` exactly.
  - Each row x is indexed as (x, sqrt(M² − |x|²)), and a query q is searched as (q, 0). The squared
    distance between them is |q|² + M² − 2 q·x, so a lower bound on it gives a lower bound on `<#>`.
  - M is the longest row at build time × `norm_headroom` (an index option, default 1.1).
  - A longer row added later is refused, with a HINT to REINDEX.
- **Filters.** Columns of `int2`, `int4`, `int8`, `bool`, `date`, `timestamp` and `timestamptz`.
  `IN` lists, `= ANY(array)` and `<>` are now answered in the index, as are comparisons across
  int2, int4 and int8.
- **An index built on an empty or truncated table** gets a full segment once it has 10,000 rows.
  If the kernel cannot build on the rows (for example, if they are all the same), the index keeps
  them as vectors and searches them exactly. Giving the index its segment never raises an error
  into the INSERT or VACUUM that does it. Later inserts can still fail as in any index: under inner
  product a row longer than M, under cosine a vector shorter than 1e-15 or longer than 1e15.
- **Builds** use `max_parallel_maintenance_workers + 1` threads, or `WITH (build_threads = n)`.
- **`bit` with Hamming distance** (`<~>`, `bit_hamming_ops`). The Hamming distance between two
  bit strings is the squared L2 distance between their 0/1 vectors, so the index uses its L2 path
  and hands back the exact count. Up to 16,000 bits. Jaccard (`<%>`) has no such mapping and is
  not supported.
- **`sparsevec`** with `<->`, `<=>` and `<#>`. Each row is made dense at the column's declared
  dimension, up to 16,000.
- **`WITH (lists = n)`** sets the segment's list count (default: one list per 64 rows).
- **Version 0.2.0** with an upgrade script from 0.1.0 (the version on `main` until 0.3.0).
- **Cancel during CREATE INDEX.** The kernel builds on worker threads and reads a stop flag between
  blocks of rows; the backend waits on its latch and sets the flag on a cancel, a timeout or a
  terminate. A 1.5 s statement_timeout stopped a 6.5 s build at 1.65 s.
- **A smaller build spool.** The build writes the rows to a temporary file. It now keeps halfvec
  and bit rows at 16 bits and lifts inner-product rows as it reads them, instead of writing a
  second file. On 10M halfvec rows the file is 15.4 GB instead of 30.7 GB (which filled the disk
  on the first attempt). The segments built are byte-identical to before.
- **DROP gives the disk back at commit.** The cache file of a dropped index used to stay until a
  later build in that database swept it (7.7 GB at 10M). An object-access hook notes the drop, and
  the transaction removes the file just before it commits; a rolled-back drop keeps it.

A separate agent reviewed these features. It found no path to a wrong result. It found five
failures, and each is fixed:
- INSERT and VACUUM failed again and again on identical vectors.
- `==> ANY(array)` raised an error.
- The inner-product limit was set too tightly when an empty index grew.
- A cache sweep could run from INSERT.
- An insert into a halfvec index with more than 4,080 dimensions gave a misleading error.

A second review, of `bit`, `sparsevec`, the upgrade, cancel and the spool, found three faults,
each fixed with a test:
- **A wrong result.** An index on empty bit strings (`B''`) returned no rows where a sequential
  scan returned them, and a later insert could damage it. Empty bit strings are now refused.
- A backend ended by a FATAL error during a build (terminate, transaction_timeout) left its
  temporary cache file. A callback at backend exit now stops the build and removes it.
- A cancel at one step of the kernel's partition gathered nearly every row before it stopped
  (about 5 GB at 10M rows). It now stops at once.

A third review, of giving the disk back at commit, found two faults and one older gap. None gave
a wrong answer; each is fixed (pg_calipers 1790def) with a test that fails before the fix:
- A parallel query in the same transaction as CREATE INDEX, REINDEX or TRUNCATE removed the new
  index's cache file, so the first search after commit rebuilt it from the pages. Parallel
  workers now remove no files.
- A temporary table's `ON COMMIT DROP` ran after the commit-time cleanup, so its file stayed, for
  good if the next transaction aborted. It now goes at that commit.
- TRUNCATE of a table created in the same transaction kept the old file. It now goes at commit.

A fourth review tried to break the two-term weights and the new SIMD kernels: 46 adversarial
datasets (a leading direction 7 to 3,000 times the rest, codes at their limits, steps at the
smallest float, odd dimensions), about 1.6M row checks, every kernel width, FMA and non-FMA builds.
No input made a bound wrong or lost a true neighbour. It found that the kernel API accepted a NaN
`tail`, which dismissed every row; pg_calipers's setting could not pass one, and the kernel now
reads NaN as a proof (calipers d20f1ff).

A fifth review read the narrowed bar, the hedge and the empty-list ranking. It found two faults;
neither gave a wrong exact answer:
- Ranking empty lists last also applied to a search of every list, which changed the order the
  proof reads lists in. It now applies only when a search reads some lists (calipers 590ce1d).
- At the default hedge, approximate recall on `check.sql`'s data stalled at 0.857 however many lists
  were read. Fixed in calipers 25ebfc0; see "Approximate recall that rises toward exact as lists are read".

### Not done in this round

- pgvector HNSW at 10M on a machine whose memory holds its graph (19.5 GB) and the table, DiskANN
  at 10M, and calipers's default-lists index on the final build.
- At 10M near 0.91 and 0.96 recall, calipers's p95 equals PRISM's only with `calipers.tail = 0.35`,
  set by hand. `calipers.recall` does not choose it.
- Recall on clustered data where one list holds two clusters: 780 of the proof's 977 at 8 of 40
  lists. It needs a per-list radius in the index format.
- Full speed with less memory than the cache file. In the old harness (`memtight.py`: budgets
  about 1.65 GiB too high, and the timed queries were the warm-up's), at the "4 GB" label calipers
  took 15 to 36 ms a query and PRISM 5 to 69, and calipers's p95 was 2 to 10 times PRISM's (see "The
  memory gap and the low-recall tail, again"). With fresh queries at true budgets of 4 and 3 GiB,
  calipers's median is lower than PRISM's at every recall, and its p95 is 1.5 to 2.4 times PRISM's
  with 256-bit sketches and up to 18% higher with 384-bit ones (see "Fresh queries at true memory
  budgets"). Row records (`PROVEN06`) now keep a row's levels together; the slowest queries are
  bound by the pages they read from disk.
- An index as small as PRISM's (2.4 GB at 10M) at calipers's speed. Stored once it is 7.3 GB (14.4
  GB for an hour after each fold);
  `four_bit_levels` and `coded_dims` shrink it further, but send more rows to a table that does
  not fit in memory.
- A node with no cache serves exact sequential scans for about 3 minutes at 10M while a worker
  makes it from the table (see "Storing the index once"). pg_calipers's next version takes about
  20% less time at 1M (JOURNAL P73: 11.2 to 12.5 s against 13.6 to 15.6 s on 4 cores, and a read
  of a table not in memory twice as fast), but was not measured at 10M: the disk here has no room
  for a second 10M index. Most of the time is the encoding, which must give the build's bytes.
  Under load the sequential scans slow the rebuild itself (30 s instead of 3.5 s at 300,000 rows
  and 100 queries a second); a waiting `calipers.rebuild_wait` has queries wait for the cache
  instead (P74: the cache 3.2 to 3.6 s after a standby replays a REINDEX). It is the default since
  c39e4ef (-1, P119), and was not measured at 10M.
- Read checks cost time. Each unit of a cache a search reads is checked as it is read (P84),
  as Postgres checks a page read into shared_buffers. On Cohere 1M, in the cache layout since
  kernel 762872f (P86), exact and approximate searches showed no cost in runs in turn, and a
  search under a filter took up to 14% longer (0.15 to 0.37 ms); in the layout before (P84), an
  exact search took 15% longer and a filtered one 11% to 23%. `WITH (read_checks = false)` gives
  that time back, and then
  damage to a cache file is found only when the whole file is read: by `calipers_verify`, by a
  backend's first map of a file the server has not noted, or by the check every
  `calipers.verify_interval` (with `calipers.preload`; a day by default). Damage on the device under a
  running server then gave 43 of 220 exact searches wrong rows, and no error, until
  `calipers_verify` ran (P83). Bytes that no search reads are checked only by those whole-file
  reads, with read checks or without. A cache in the layout since 762872f is not readable by
  earlier builds: searches and inserts stop with an ERROR, with no wrong rows, until a REINDEX
  under the earlier build (P86). So standbys must be upgraded first.
- Under SERIALIZABLE at the Postgres defaults (a pool of 64 predicate locks a transaction), 86%
  of searches at recall 0.95 of 300,000 rows lock the whole index, and 61.7% of
  `lab/vec/serial.py`'s transactions fail (5% with a pool of 1,024; HNSW 68% either way).
  pg_calipers cannot change that setting itself. An exact search with no `=` or `IN` filter the
  index holds, and a search under a range or an array filter, lock the whole index, as HNSW does.
  Measured since: 850,000 rows, 32 clients, and 100 tenants under `=` (the SERIALIZABLE row);
  not measured: 1M rows.
- Users in production, and review by anyone outside this project. pg_calipers's history starts on
  2026-12-02; 0.3.0 was released on 2026-12-23 (JOURNAL P151). It has no built packages; 0.3.1 and later have them (JOURNAL P152).
  Every review but one, security included, was by our own agents (round 40, JOURNAL P155, was by another
  vendor's language model, on the migration tool and our claims only), and each round of them found a
  wrong answer or a privilege fault (JOURNAL P70 to P72). Of the five privilege rounds in JOURNAL
  P142, rounds 34 to 37 each found a way for a table owner's code to run as another role (round
  37's only when we tested it); round 38 found none, only memory limits.
- Managed Postgres services (Amazon RDS and Aurora, Cloud SQL, AlloyDB, Azure, Supabase, Neon)
  do not offer pg_calipers. Its control file says `superuser = true` and `trusted = false`, and it
  needs background workers and files under the data directory (and `shared_preload_libraries`
  for `calipers.preload`). JOURNAL P142 fixed the privilege faults that a service's review of an
  extension looks for; whether a service ships it is the service's choice.
- A run of more than four hours (JOURNAL P111 ran four, with a standby), or of any length at 10M; backups with tools other than
  `pg_basebackup` and `pg_combinebackup` (pgBackRest, Barman); Postgres 16 and older; hybrid
  search with BM25, and sparse vectors of more than 16,000 dimensions; and a benchmark against
  Elasticsearch, Chroma, Pinecone or turbopuffer (Qdrant: see "Against a dedicated vector database";
  Weaviate: JOURNAL P103; OpenSearch and Milvus at 250,000 rows: JOURNAL P152). A copy of
  the data directory made by hand between `pg_backup_start` and `pg_backup_stop`, as those tools
  make it, was tested (JOURNAL P102): every copy gave the table's rows.
- With `plan_cache_mode = force_generic_plan`, a scan whose filter has a parameter is priced from
  the planner's guess; at 1% it took about 2.5 times a plan made for the value (JOURNAL P94). Where
  the share test cannot run (no LIMIT in reach of the scan, `calipers.probes` set), it reads every list.
- An approximate scan (`calipers.recall` below 1 or `calipers.probes`) with no LIMIT it can see, as a
  cursor read in batches or a LIMIT above a sort, prepares its first search for 10 rows. A later
  search of the same lists can find rows nearer than those already handed out, and drops them to
  keep the order: on Cohere 1M at 1,024 lists, recall of the first 60 rows fell to 0.77, against
  0.9925 with the LIMIT seen (JOURNAL P93). Exact scans, the default, are not affected. For the
  same reason, an approximate scan can return fewer rows than its LIMIT: the fuzzer found 12 short
  results in 6,110 approximate checks (seed 6; ties, `calipers.probes` 1 and cursors read to their
  end), and 0 in 7,672 exact checks (JOURNAL P96). pgvector's HNSW under
  `hnsw.iterative_scan = strict_order` has the same limit; under `relaxed_order` it returns rows
  out of order instead.
- A standby removes a dropped index's cache file only when a backend there next uses the
  extension, or at its next rebuild.
- If a cache sweep runs in the same transaction as `SAVEPOINT; REINDEX`, a later `ROLLBACK TO`
  may find the old cache file gone. The index then rebuilds it from its pages on the first search:
  extra work, never a wrong answer.
- Speed of round 3's kernels on ARM hardware is not measured here, by decision: x86 is the target,
  because most cloud database servers run on it. Rounds 1 and 2 measured ARM (an M4) and their
  numbers stand. Under qemu (aarch64 with the dot-product extension), all 19 kernel tests pass, and
  the NEON kernels give the plain loops' bits on every run length, width and extreme value; six
  deliberate breaks in the NEON code each fail a test (calipers de387ec). NEON reads two-term weights
  (data with one dominant direction, such as Cohere 10M) one row at a time, not four: correct, but
  slower than it could be.
- A real four-machine cluster. (Citus ran later, on one computer: JOURNAL P173.) postgres_fdw still queries shards one after another;
  dblink's asynchronous calls query them at once (JOURNAL P118).

## Round 2 (2026-11-28)

### Scorecard on 1M rows (Cohere 1M x 768 d, cosine, Postgres 18.7)

Every index prewarmed, LIMIT 10, 500 queries, one untimed pass and the median of three timed
ones; recall against exact float64 ground truth. pgvector 0.8.7 HNSW (m 16, ef_construction 200),
VectorChord (2,000 lists, epsilon 1.9), pg_pinecone 0.13.0. The other engines' rows are one
session with a 4 GB buffer pool; calipers's are the current build, rebuilt and rerun later the same
day with a 1 GB pool (it reads its index through its own mapped file; its numbers in the 4 GB
session, on the build before, were within 3% of these).

| recall | calipers | pgvector HNSW | VectorChord | pg_pinecone |
|---|---|---|---|---|
| ~0.94-0.95 | 0.9410 in 0.208 ms | 0.9474 in 0.706 ms | 0.9344 in 0.877 ms | 0.9488 in 0.975 ms |
| ~0.97 | 0.9674 in 0.250 ms | 0.9754 in 1.198 ms | 0.9664 in 1.684 ms | 0.9678 in 1.376 ms |
| ~0.985 | 0.9826 in 0.297 ms | 0.9882 in 2.114 ms | 0.9868 in 2.982 ms | 0.9894 in 2.939 ms |
| ~0.993-0.996 | 0.9926 in 0.378 ms | 0.9964 in 3.823 ms | 0.9954 in 5.837 ms | 0.9986 in 6.212 ms |
| exact | 1.0000 in 3.71 ms | not offered | not offered | 1.0000 in 13.06 ms |
| 8 clients at ~0.99 | 8,983 queries/s (recall 0.9947) | 1,999 (0.9893) | | |
| LIMIT 100 | 0.9604 in 0.94 ms; 0.9845 in 1.07 ms | 0.9511 in 4.03 ms; 0.9792 in 13.6 ms | | |
| insert, one row | 0.139 ms | not measured at 1M (3.48 ms on 100k) | | |
| index | 597 MB of pages (and a cache file as large) | 3,906 MB | 4,112 MB | 130 MB |
| build | 93 s | 616 s (round 1) | 135 s (round 1) | |

Read at equal recall (interpolating calipers between its own points): 3.3 times faster than HNSW
at 0.947, 4.4 at 0.975, 6.2 at 0.988, about 8 at 0.993. calipers's exact answer (3.7 ms) arrives
before HNSW's at 0.9964 (3.8 ms). HNSW's numbers here are slightly better than round 1's on the
same index, so the machine was not holding it back. After 10,000 single-row inserts a 256-list
query took 0.283 ms at recall 0.970 (0.264 ms before them).

With a filter on a real column (200 queries; the column is in the calipers index; pgvector's
answer is an index built for the one value; pg_pinecone takes one filter column):

| | calipers | pgvector partial HNSW | pg_pinecone | b-tree, then sort |
|---|---|---|---|---|
| 1 row in 10, recall ~0.96 | 0.9620 in 0.46 ms | 0.9570 in 0.62 ms | | |
| 1 row in 10, recall ~0.987 | 0.9870 in 0.58 ms | 0.9860 in 1.19 ms | | |
| 1 row in 10, recall ~0.999 | 0.9990 in 1.16 ms | 0.9985 in 3.56 ms | | |
| 1 row in 10, exact | 3.61 ms | | 93.3 ms | 166.7 ms |
| 1 row in 100, recall ~0.98 | 0.9810 in 0.43 ms | 0.9775 in 0.35 ms | | |
| 1 row in 100, recall ~0.996 | 0.9975 in 0.51 ms | 0.9950 in 0.61 ms | | |
| 1 row in 100, exact | 0.99 ms | 0.9995 in 1.79 ms | 26.1 ms | 23.4 ms |

One general index against an index per value: ahead where a tenth of the rows pass, about level
where a hundredth do (the partial index is 18% faster at recall 0.98 and slower above 0.995).
Against HNSW's iterative scan and VectorChord's prefilter on an expression filter (the build
before): 0.987 in 0.58 ms against 0.957 in 2.92 ms and 0.987 in 6.73 ms at one in 10; 0.9975 in
0.53 ms against 0.953 in 14.3 ms and 0.967 in 7.35 ms at one in 100.

### Scorecard on 100k rows (Cohere 100k x 768 d)

The query rows are one run of all three on the current build (trailing coordinates uncoded, see
below), with a 1 GB buffer pool; every pass within 3% of the others.

| | calipers | pgvector HNSW | VectorChord |
|---|---|---|---|
| recall ~0.85-0.89 | 0.8652 in 0.130 ms | 0.8870 in 0.361 ms | 0.8472 in 0.174 ms |
| recall ~0.92-0.94 | 0.9288 in 0.138 ms | 0.9446 in 0.537 ms | 0.9202 in 0.229 ms |
| recall ~0.97 | 0.9686 in 0.151 ms | 0.9750 in 0.877 ms | 0.9656 in 0.395 ms |
| recall ~0.99 | 0.9894 in 0.167 ms | 0.9896 in 1.527 ms | 0.9858 in 0.654 ms |
| recall ~0.997 | 0.9978 in 0.196 ms | 0.9984 in 4.632 ms | 0.9962 in 1.969 ms |
| exact (recall 1) | 0.590 ms | not offered; sequential scan 97.4 ms | not offered |
| filter, 1 row in 100 | exact in 0.160 ms; 0.9965 in 0.142 ms | 1.0000 in 0.190 ms from a partial index built for that one value | (pg_pinecone's filter mode: 3.31 ms; b-tree then sort: 1.33 ms) |
| 8 clients at recall 0.990 (the build before) | 18,218 queries/s | 2,387 queries/s | |
| build (90,000 rows) | 3.6 s | 95.6 s | |
| insert, one row (the build before) | 0.086 ms | 3.48 ms | |
| query after 10,000 inserts (the build before) | 0.212 ms (recall 0.993) | 1.95 ms (0.992) | |
| index size | 61 MB of pages + 61 MB cache file | 391 MB | 415 MB |

pgvector's other index, IVFFlat (316 lists, 392 MB), in a later run: 0.8418 in 0.692 ms, 0.9238
in 1.204 ms, 0.9678 in 2.190 ms; its two higher settings were disturbed by other work on the
machine and are not given.

At equal recall calipers is 2.8 to 24 times faster than HNSW here, 1.3 to 10 times faster than
VectorChord, and 14 times faster than IVFFlat at 0.968. Under the filter it is level with pgvector's partial index, which serves one value
per index, and 8 and 20 times faster than the b-tree and pg_pinecone, which like it serve any
value.

pg_calipers's `sql/check.sql` compares index scans with sequential scans through a row's whole life
(build, inserts, updates, deletes, vacuum, reindex; both operators; filters; sets and `==>`): 0
of 114-120 queries differ at each of 17 steps, on the installed build.

### OpenAI 500k x 1,536 d

| recall | calipers | pgvector HNSW | VectorChord |
|---|---|---|---|
| ~0.82-0.86 | 0.8580 in 0.331 ms | 0.8164 in 0.442 ms | 0.8502 in 0.356 ms |
| ~0.90-0.92 | 0.9152 in 0.346 ms | 0.9010 in 0.542 ms | 0.9054 in 0.423 ms |
| ~0.95 | 0.9572 in 0.368 ms | 0.9512 in 0.892 ms | 0.9438 in 0.651 ms |
| ~0.98 | 0.9788 in 0.412 ms | 0.9794 in 1.396 ms | 0.9832 in 1.729 ms |
| ~0.992 | 0.9932 in 0.498 ms | 0.9920 in 2.297 ms | 0.9912 in 3.357 ms |
| ~0.998 | 0.9988 in 0.666 ms | 0.9984 in 7.465 ms | |
| exact | 3.48 ms | | |

calipers and VectorChord are one run (a 1 GB buffer pool); VectorChord was also run with a 4 GB
pool earlier the same day and the table gives its better median at each setting. HNSW was run
first on a freshly started server with a 4 GB pool, which its index needs.

Against HNSW calipers is ahead at every point: 2.4 times at 0.95, 4.6 at 0.992, 11 at 0.998.
Against VectorChord it is ahead from recall 0.9 up (1.2 times at 0.91, 1.8 at 0.95, 4.2 at 0.98,
6.7 at 0.992) and within noise of it at 0.85: 0.331 ms against medians of 0.356 and 0.442 in
VectorChord's two sessions, one of whose passes took 0.30. That low end is the narrow part: at
1,536 dimensions a calipers query costs about 0.3 ms before it reads a row (rotating the query,
and the executor fetching a dozen TOASTed 6 KB vectors to check the candidates; storing the
vectors inline takes 41-50 us of that, below). Build 83 s, 669 MB (HNSW 3,906 MB, VectorChord
4,096 MB).

### What the table's storage costs (Cohere 100k)

The index holds no vectors: the executor checks about a dozen candidates a query against the
heap. A 768-float vector is TOASTed by default, so each check is a TOAST index lookup and two
chunk fetches. With the column stored inline (`ALTER TABLE ... ALTER COLUMN embedding SET STORAGE
PLAIN` before loading; a vector of up to about 2,000 floats fits a page):

| vector column | recall 0.8652 | recall 0.9894 | exact |
|---|---|---|---|
| TOASTed (the default; every other table in this report) | 0.154 ms | 0.192 ms | 0.596 ms |
| inline | 0.121 ms | 0.160 ms | 0.573 ms |

A fifth off an approximate query for one statement, and the table is no larger. At 1,536
dimensions, on the first 100,000 rows of the OpenAI table: 0.334 to 0.293 ms at 32 lists and
0.392 to 0.342 ms at 256. On the whole 500k table an inline copy answered in 0.283 ms at recall
0.858 and 0.380 ms at 0.979, against 0.331 and 0.412 ms on the TOASTed original an hour earlier:
below both of VectorChord's medians at that recall (0.356 and 0.442). That pair is not a clean
control (the TOASTed copy made beside it was being autovacuumed while timed, and the rerun was
stopped by the swap guard), so the OpenAI table above stays as measured on the TOASTed table.

### What changed in the index since round 1

- **Short lists.** One list for about every 64 rows instead of sqrt(rows), with the lists' centres
  kept as int8 codes, so ranking the lists is the same SIMD sweep as reading rows. Built by
  two-level k-means and then Lloyd's steps over all the lists.
- **Two readings of the same bytes.** A search of every list proves each row it drops, as before.
  A search of some lists has already given up rows, so inside the lists it reads it weighs a
  row's unread part at half its worst case, and hands the executor only the candidates whose
  bounds, narrowed to a quarter of their width, still overlap the k-th. What that costs in rows
  found is part of what `calipers.recall` is measured with at build.
- **Sketches.** Every row also keeps one sign bit for each of its leading coordinates, taken
  about its list's centre, and four 16-bit numbers, laid out sixteen rows to a block so one
  table-lookup instruction scores four coordinates for sixteen rows. How many coordinates is
  read off the data: the fewest that leave at most 18% of the variance past them, which is 192
  for Cohere's embeddings (32 bytes a row against the first level's 144) and 384 for OpenAI's. A search that is allowed to guess reads the sketches first; a row whose
  estimate, plus two standard deviations of what the estimate can be wrong by, cannot reach the
  result is dismissed, and the first level is read for the 2% that are left. A search that
  proves never reads them. On 1M rows this took a third to nearly half off the kernel's time at
  unchanged recall (table below); on 100k rows, where the first level fits in cache, nothing.
- **No codes where there is no variance.** Trailing rotated coordinates that together hold under
  0.6% of the variance get no codes, no rows of the basis and no rotation; each row keeps their
  length as one number, and the bound for a basis that is not square is derived in the journal
  (K28). Cohere's embeddings keep 512 of 768 coordinates: the index is 31% smaller (61 MB on
  100k rows against HNSW's 391, 597 MB on 1M against 3,906), and exact search hands the executor
  24 rows instead of 18. A query is 5-9% faster in Postgres on 100k rows, unchanged on 1M, and
  10-19% faster on OpenAI's embeddings, which keep codes for about 1,250 of their 1,536
  coordinates (from the index's size: 669 MB against 817) and where the rotation is a large share
  of a query.
- **A kernel counted in instructions.** Query rotation in f32 with a derived rounding bound, four
  rows at a time; the first level four rows at a time with the per-row numbers loaded as vectors;
  the second level for all of a list's survivors in one branch-free loop; lists read in stored
  order after the nearest few, chosen without sorting them.
- **A build that does not hold the vectors.** They go to a Postgres temporary file that the build
  maps; a 1M-row build's own memory is the 0.9 GB index it makes and 0.5 GB of working data
  (it was 3 GB of vectors and up to three copies of the index).
- **Inserts are encoded.** A row added after the build gets its codes and its list at insert time
  and is read by scans like any other row (it used to sit in a log every query scored in float).
- **Search by radius, sets of vectors, and `==>`.** `faces ==> vquery('ann AND NOT bob', 'people',
  0.4)` over a `vector[]` column: names combine as in the TIN query language, and a row has a
  name when one of its vectors is within the radius of the name's vector. Each name is an exact
  range search, so the index and a sequential scan return the same rows. On Cohere 100k:
  `a OR b` matching 282 rows, 4.9 ms against 515 ms sequentially; a query matching 92% of the
  table, 969 ms against 681 ms (the planner has no selectivity estimate for `==>` yet).

### The kernel alone on 1M rows (in-process, one thread, Cohere 1M, 15,623 lists)

Same binary with and without sketches, each query's best of seven passes (single passes moved by
up to 30% on this machine); median ms.

| lists read | recall | first level only | sketches first | Faiss HNSW M = 32 (round 1, one pass, a quieter machine) |
|---|---|---|---|---|
| 128 | 0.9422 | 0.120 | 0.104 | |
| 256 | 0.9676 | 0.160 | 0.127 | 0.9765 in 0.34 |
| 512 | 0.9824 | 0.240 | 0.165 | |
| 1,024 | 0.9924 | 0.392 | 0.243 | 0.993 in 0.64 |
| 2,048 | 0.9970 | 0.694 | 0.397 | 0.997 in 1.23 |
| every list (exact) | 1 | 3.97 | (not used) | Faiss flat 65.7, Faiss Panorama 16.9 |

Round 1's kernel was level with Faiss's HNSW at 0.98 and behind it below; this one is 2 to 3
times faster across the range. (The two were not measured the same way: best of seven against one
pass on another day. A same-hour run of Faiss needs 4 GB the machine did not have.) Round 3 made
that run on x86 (JOURNAL P70): each query's best of seven for both, within 30 minutes. At
`calipers.tail` 1 the kernel is slower than Faiss HNSW below 0.998 recall (0.54 against 0.40 ms at
0.945); at tail 0.5, which pg_calipers searches with, it is faster at every recall measured (0.27
against 0.40 ms at 0.945, 0.37 against about 0.95 at 0.99, 0.51 against 3.8 at 0.998). Of a 512-list
query's 0.18 ms, the sketches take 73 us, rotating the query 26, ranking 15,623 centres 20,
choosing the lists 14, the levels past the first 20, the rows that pass their sketch 6.

### What round 2's research found (research/vec/notes/06-19, results/JOURNAL.md)

Nine research agents each took a field, climbed one fixed scorer and reported; the scorer's
prices were first fitted to the compiled kernel's timings, because bytes read alone ranked
designs wrongly. Every idea was then built or tested in the kernel before being kept.

| question | answer | status |
|---|---|---|
| How many lists, and how to rank them | tens of rows a list; rows read fall as lists^-0.5 | built (64 rows a list) |
| Must approximate search prove what it drops | no: a calibrated tail and a narrowed overlap lose nothing measurable | built |
| Sign bits as the first thing read in approximate search | 40% off the scan on the scorer | built: 31-43% off the kernel's time on 1M at 512 to 2,048 lists, nothing on 100k. The scale had to be the unbiased one (the least-squares scale reads true neighbours low by 2.3 standard deviations); per-coordinate weights did not help |
| What should the partition optimise | where a row is wanted, not where it is | built, measured, removed: nothing on 1M (0.9836 against 0.9824 at 512 lists) for a build 2.4x as long |
| A second copy of some rows in another list | 27-36% fewer rows at 0.98 on the agent's scorer | built, off by default: in the kernel 2-3% fewer instructions at equal recall on 1M, for 10% more index |
| Ranking only the lists of the groups nearest the query | (ours) halves the ranking | built, measured, removed: recall 0.9532 against 0.9824 at 512 lists. The nearest lists are not in the nearest groups |
| A half-precision basis, to halve what the rotation reads | (ours) rotation 24 -> 19.5 us | micro-benchmarked, not built: not worth a looser certificate |
| Should every coordinate be coded | (ours) no: Cohere's last 256 hold 0.5% of the variance | built: index 31% smaller, kernel 8-17% faster at equal recall, six more rows to check in exact search |
| Can the executor skip checking a row whose proven bounds overlap no other's | (ours) Postgres allows it per row, and it would save a TOAST fetch each | built, checked correct, removed: 0.7 of the 13 rows a query returns qualify, because the bounds are wider than the gaps between neighbours |
| How wide should the sketch be | (ours) as wide as the spectrum needs: a third of OpenAI's variance is past coordinate 192, and 14-58% of rows passed a 192-bit sketch | built: 384 bits there, kernel 14-26% faster at equal recall |
| Better codes for exact search | 4-byte row numbers, 4 bits past the first 16-32 coordinates: 13% | not built |
| Probabilistic certificates (fail like a hash collision) | 9-13% cheaper than proofs: not worth it | discarded |
| A better basis than PCA, or a query-aware one | none; a learned rotation memorises its queries | discarded |
| Skipping whole groups of rows with proof | no: with the best possible bar, 0.3-0.6% of rows in groups of 16, 0.02% in groups of 64; the typical group's bound is below zero | tested (E05), discarded |
| Tighter inequalities than Cauchy-Schwarz | triangle form, orthogonal part, box-and-sphere, block norms: under 2% each | answered by other agents' side experiments, not run on its own |

### What is new, and what is not

Two searches on 2026-11-28 for the claims below, beside the survey in `research/vec/notes`. The
second one took two things off the "ours" side that the first had left there.

Not new, as techniques:
- Bounding distances from PCA-rotated codes with stored error and tail norms: Faiss Panorama,
  FEXIPRO, and a November 2026 preprint by Puello Fuentes and Namrud with the same bound and a
  formal proof (its exact mode takes 83.8 ms at 1M x 1,536).
- **Exact and approximate search from the same index by weighting the unread tail.** Panorama's
  pruning parameter epsilon is exactly this: 1 is the Cauchy-Schwarz bound and exact, less prunes
  more. `calipers.tail` is that parameter under another name.
- **Reading the cascade's widths off the eigenvalue curve** instead of fixing them: Chiang,
  "Exact Nearest-Neighbor Search with Composable Lower Bounds" (Zenodo, September 2026), who
  also reports that widths tuned at 128 dimensions misread OpenAI's 1,536. The sketch width and
  the uncoded tail here are chosen the same way.
- Exact search by proving each excluded vector out in low precision, "certified exclusion":
  CertEx (Zhao, arXiv 2610.21325, October 2026; half-precision PCA projections on GPU tensor
  cores), Zarc (arXiv 2611.29252, a billion vectors, updates and filters) and SIEVE's certified
  in / possible / excluded brackets. Lychee (arXiv 2610.30697) screens probed inverted lists
  with the same bounds and returns exactly their top k, which is what this index's proving
  search of some lists does. All three of Zhao's are GPU systems outside a database.
- Sign-bit codes with an unbiased estimator scored from one table a query (RaBitQ and its
  library), read sixteen rows to a table lookup (Faiss FastScan), ahead of finer codes on PCA
  coordinates (MRQ, whose layout the sketch follows; KatoANN's rank-then-refine on a rotated
  prefix); probabilistic per-query guarantees from 1-bit codes (PQR-Search); short lists with
  many centres (SPANN).
- A quantized vector index in Postgres that keeps no vectors and has the executor recompute
  distances through `xs_recheckorderby`: pg_turbovec does this. It hands the executor minus
  infinity rather than a bound, so every row is queued, and it says of its own flat scan that
  quantization can exclude a true neighbour.
- A search by radius pushed into a Postgres index: VectorChord's `<<->> sphere(...)` and
  lakebase_ann's, both approximate.
- TIN is the full-text project's query language.

What we did not find anywhere, in Postgres or out of it:
- **A Postgres index scan whose answer is proved exact.** pgvector's exact search is the
  sequential scan (its documentation says that with every list probed the planner will not use
  the IVFFlat index); VectorChord, pg_pinecone, pgvectorscale, pg_vectorsearch and pg_turbovec
  are approximate. Here the index hands the executor a proven lower bound for every row and a
  proven bound for everything it left out, so the scan stops after about twenty heap rows and
  the result is the sequential scan's: 3.7 ms on 1M rows, less than HNSW needs for recall 0.996.
- **Estimate first, then prove, in one index.** A search that may guess dismisses rows on a
  sign-bit estimate, but every row it returns is then bounded from both sides by codes that
  cannot be wrong, so the executor still reorders exactly and exactness is a setting
  (`calipers.probes = 0`), not another index. The GPU systems above prove everything; the
  quantized-list indexes estimate everything and rerank from the heap.
- **Boolean queries over sets of vectors** (`faces ==> 'ann AND NOT bob'`, `AT LEAST 2 OF [...]`)
  answered by an index with the rows a sequential scan would give: each name is a proved range
  search that separates rows surely inside the radius from rows to check. Multi-vector support
  elsewhere is an aggregate score (MaxSim), not a predicate. The idea of combining radius searches
  by name is older: SimSeQL (Budikova et al., arXiv 1204.1185, 2012) finds "videos where Obama
  and Bush appear" as a join of two range queries, and Facebook's Unicorn (arXiv 2006.11632)
  puts an approximate `(nn :radius)` operator inside its boolean query language. What a third
  search (2026-11-29) did not find is the operator over a set column, in Postgres, with proved
  dismissal so the answer is the sequential scan's.

What that amounts to: every technique in the kernel is published, most within the last two
years and several within the last ten weeks, and this report should not be read as claiming
otherwise. What is not published, as far as two searches found, is the system: certified
exclusion inside Postgres through the executor's own protocol, with an approximate mode on the
same bytes that on this laptop is several times faster than the approximate indexes Postgres has
at the recalls where they were measured. "Not found" is what a search can show; it is not proof
that nobody has built it.

### pg_vectorsearch (Tiger Data's PRISM), measured (2026-11-29)

PRISM is a partitioned index with RaBitQ codes of about one bit a coordinate, second copies of
boundary rows (SOAR) and an exact rerank from the heap, built on pgvector columns. Built from
source (commit b7cef3d, release, `-Dnative=true`), default index options, `prism.nprobe` swept;
the auto setting is 10 lists of 400 at 100k and the `nprobe=0` row below at 1M. Each table is one
session with calipers, 1 GB buffer pool, every index prewarmed, 500 queries, median of three
passes (each pass within 3% of the others). Other work was using two to three cores of the
laptop throughout; calipers's numbers match its earlier quiet runs within 5%.

Cohere 1M x 768 d (TOASTed vectors, as in every table above):

| recall | calipers | PRISM | PRISM / calipers |
|---|---|---|---|
| ~0.85-0.86 | 0.8502 in 0.178 ms | 0.8620 in 0.306 ms | 1.7 |
| ~0.90-0.91 | 0.9030 in 0.186 ms | 0.9108 in 0.427 ms | 2.3 |
| ~0.94-0.95 | 0.9410 in 0.200 ms | 0.9422 in 0.554 ms (its auto), 0.9542 in 0.625 | 2.8 |
| ~0.97-0.98 | 0.9674 in 0.225 ms, 0.9826 in 0.271 | 0.9792 in 1.002 ms | about 4 |
| ~0.993 | 0.9926 in 0.381 ms | 0.9928 in 1.718 ms | 4.5 |
| ~0.998-0.999 | 1.0000 (exact) in 4.44 ms | 0.9980 in 3.11 ms, 0.9992 in 5.69 | |
| index | 597 MB of pages (and a cache file as large) | 240 MB | |
| build | 93 s | 55 s | |

Cohere 100k, the same rows in a TOASTed and an inline (`STORAGE PLAIN`) copy, each index timed
with the other dropped (`lab/vec/storage.py cohere-100k 0 prism calipers`):

| | calipers, TOASTed | PRISM, TOASTed | calipers, inline | PRISM, inline |
|---|---|---|---|---|
| recall ~0.87-0.91 | 0.8652 in 0.143 ms | 0.9052 in 0.266 ms | 0.8652 in 0.110 ms | 0.9100 in 0.165 ms |
| recall ~0.99 | 0.9894 in 0.185 ms | 0.9864 in 0.505 ms | 0.9894 in 0.148 ms | 0.9864 in 0.434 ms |
| recall ~0.995-0.997 | | 0.9974 in 0.798 ms | | 0.9954 in 0.759 ms |
| exact | 0.626 ms | not offered | 0.563 ms | not offered |
| index | 61 MB (and the cache file) | 24 MB, built in 2.7 s | | |

What this says: at equal recall calipers is 1.7 times faster than PRISM at 0.85 and 4.5 times at
0.993 on 1M rows, and about 3 times at 0.99 on 100k whether the vectors are inline or not
(inline storage helps PRISM more at low recall, where it reranks more rows than it scans). PRISM
is the fastest of the other engines measured here (against HNSW's 1M rows from another session:
1.1 times faster at 0.95, about 1.7 at 0.993)
and wins on what it was built for: its index is 2.5 times smaller than calipers's pages and 5 times
smaller than calipers on disk, and it builds in 60% of the time. It has no exact mode; at
`nprobe = 640` it reaches 0.9992 in 5.7 ms, slower than calipers's exact answer (4.4 ms). Its own
announcement (1M vectors on 2-vCPU cloud machines with the table on disk: 3 ms at 0.95, 9 ms at
0.99) measures a different situation and is not comparable with either.

### pgvectorscale (Timescale's StreamingDiskANN), measured (2026-11-29)

Built from source (main at 3ae6fcc, version 0.9.2-dev, pgrx 0.16.1, `-C target-cpu=native`; its
NEON distance kernels are used on this machine), default index options (SBQ codes, 50
neighbours, build search list 100), swept over `diskann.query_search_list_size` and
`diskann.query_rescore` as its README suggests. Built serially: at 100k its parallel build (7
workers) gave a worse graph, recall 0.891 against 0.954 at the default setting. One session with
calipers, 1 GB buffer pool, every index prewarmed, 500 queries, median of three passes.

Cohere 1M x 768 d:

| recall | calipers | pgvectorscale | pgvectorscale / calipers |
|---|---|---|---|
| ~0.94 | 0.9410 in 0.187 ms | 0.9386 in 1.77 ms (list 50, rescore 25) | 9.5 |
| ~0.97 | 0.9674 in 0.209 ms | 0.9708 in 3.00 ms (the defaults) | about 13 |
| ~0.988 | 0.9826 in 0.285, 0.9926 in 0.364 ms | 0.9880 in 4.16 ms | about 13 |
| ~0.994 | 0.9926 in 0.364 ms | 0.9942 in 6.45 ms | about 17 |
| ~0.999-1 | 1.0000 (exact) in 3.55 ms | 0.9988 in 14.3 ms, 0.9998 in 28.0 | |
| index | 597 MB of pages (and a cache file as large) | 651 MB | |
| build | 93 s | 1,440 s (serial) | |

At 100k (serial build, 84.5 s, 65 MB): 0.9536 in 2.20 ms, 0.9836 in 2.87, 0.9942 in 4.08,
0.9982 in 7.40; calipers 0.9894 in 0.188 ms. Storing the vectors inline changed little (2.10 against
2.14 ms at rescore 50; 3.82 against 4.62 at rescore 200). One query's plan shows where the time goes:
about 4,000 shared-buffer hits for the graph walk, 3.2 ms in the scan, of which rescoring 50 rows is
about 1 ms.

Against the other engines (their 1M rows are from another session): pgvectorscale is the slowest
graph or list index measured here in memory, about 2.5 times HNSW's time at 0.94 and twice at
0.988. That is the regime it was not designed for: StreamingDiskANN is meant for an index larger
than memory, where a graph walk reads few pages from disk, and this laptop keeps everything
cached. Its vendor's published comparison is 50M Cohere vectors on a cloud server; nothing here
says how it fares there.

### Live writes and the build's memory (2026-12-01)

Rows inserted after the build used to stay in a delta that each backend copied and laid out again
whenever it grew, until a `REINDEX`. Now they are *folded*: a new cache file holds each list's rows
followed by the rows added to it, with sketches, and without the rows vacuum removed. The basis
and lists stay the build's, so nothing is encoded again and every bound is unchanged. Vacuum
folds; so does an insert that leaves more than 10,000 rows (and a sixteenth of the index)
unfolded, and `calipers_fold('idx'::regclass)`. The pages stay the durable record (built segment,
dead bits, delta log), and a node without the cache makes it again from them. `check.sql` (now
with folds by hand, by an insert and by vacuum) has 0 differing queries at every step.

A query after every 10 single-row inserts (`lab/vec/livewrites.py`; the index built on half the
rows, the other half inserted):

| | before | now |
|---|---|---|
| Cohere 100k, query while 34,000 rows arrive | 0.57 ms, rising to 5.3 ms | 0.27 to 0.40 ms |
| Cohere 100k afterwards, recall 0.960 | 0.277 ms | 0.151 ms |
| insert, one row | 0.064 to 0.10 ms | 0.063 to 0.069 ms |
| eight clients inserting | 16,400 rows/s | 13,500 to 14,800 rows/s |
| Cohere 400k (200k built), query while 184,000 rows arrive | | 0.54 to 0.61 ms at 256 lists |

What growing in place costs against rebuilding, Cohere 1M's first 400,000 rows:

| lists | built on 200k, grown to 400k | the same rows reindexed (36.8 s) |
|---|---|---|
| 128 | 0.9613 in 0.237 ms | 0.9440 in 0.191 ms |
| 256 | 0.9853 in 0.306 ms | 0.9727 in 0.240 ms |
| 512 | 0.9957 in 0.448 ms | 0.9920 in 0.309 ms |
| exact | 2.21 ms | 2.52 ms |

7 to 8% slower at equal recall after doubling, with no REINDEX. pgvector HNSW inserts a row in
3.48 ms on 100k (P09); its insert cost at 1M is still not measured on this laptop.

The build now writes the segment straight into its cache file (a map, so page cache rather than
memory), keeps the rows' leading coordinates as int8 for the partition (they were f32), and caps
the partition's score matrices. The build's own memory, measured outside Postgres (a backend's
footprint counts the shared buffers it touches): Cohere 100k 667 MB before, 287 MB now; Cohere 1M
772 MB now, of which 579 MB are the segment's dirty pages in its file, so about 170 bytes a row
and some 200 MB of buffers are the build's own. Recall and the kernel's instructions a query are
unchanged (0.9704 at 128 lists against 0.9686; 974 against 975 thousand instructions), and the
old and new extensions run alternately on Cohere 100k were within 2% of each other at every
setting (both 15 to 30% above the scorecard above, measured on a quieter machine).

Not settled: queries between inserts take about twice what they take afterwards, and the share
due to the unfolded rows (no sketches yet) is not separated from the inserts' effect on caches.
The insert that crosses the line waits for the fold, which writes the whole cache (0.1 s at 50k
rows; more at 1M, not measured). The full 1M run (500k built, 484k inserted) was stopped by the
guard both times, before its build finished, while other work on the laptop was filling swap.

### If the index does not fit in memory: a page-count model (2026-12-03, revised after review)

Every number above has the index and the table in memory. To see what happens when they do not,
without a 10M dataset, we counted the 8 KiB pages each query reads on Cohere 1M, then modelled a
cache of 0.25, 0.5, 1 and 2 GiB over them. This is a model, not a measurement: no query here ran
with a capped cache, and the I/O times below are counted reads multiplied by an assumed latency,
not timed. An adversarial review of the first version (JOURNAL P28) found errors that changed its
conclusions. This version corrects them, and keeps only the results that do not depend on the
choices the model makes.

How it was done (on a 4-core x86 cloud machine, 15 GB, Postgres 18.7, the same engine commits as
above; JOURNAL P26 to P28):

- **Postgres's engines.** `lab/vec/pages.py` empties the shared buffers before each query
  (`pg_buffercache_evict_all`), runs it, and lists the main-fork buffers of the index, table,
  TOAST table and TOAST index that are in memory after it. 1,000 queries for each of five or six
  settings an engine.
- **calipers.** Its index is a mapped file, not a relation, so the kernel lists the pages it read
  (`caliperslab --pages`, a separate build of the same segment, the same 1,000 queries). Its table
  and TOAST pages come from Postgres, as for the others.
- **Recall** is measured on the 500 queries the model counts, not on all 1,000 (a second, warm run,
  `pages.py --recall-only`; it gives the same overall recall as the page runs for every setting).
- **The cache** (`lab/vec/pagemodel.py`). The first 500 queries warm it, and the other 500 count
  their misses. No single cache policy is right, so the model has four. `frozen`: the pages the
  first half read most. `lru`: least recently used, updated by both halves. 500 queries do not
  read enough distinct pages to fill 1 GiB or more for calipers, VectorChord and PRISM (the first
  half fills 40 to 55% of 1 GiB, 20 to 27% of 2 GiB), and these two leave the rest empty, so their
  misses at those sizes are too high. `uniform` and `ranked` guess what a longer run would have
  cached: they spread the rest evenly over the engine's unread pages, or give it to one kind of
  page at a time (index, table, TOAST index, TOAST), the kind most read for its size first. A
  second run swaps the halves (`--swap`).

Pages a query reads, and how large each engine's index is (recall on the counted half):

| engine | index | recall 0.95 | 0.97 | 0.99 | of which table and TOAST |
|---|---|---|---|---|---|
| calipers | 580 MiB mapped (and 597 MiB of pages Postgres does not read at query time) | 881 | 1,055 | 1,620 | about 50 (13 rows rescored) |
| pgvector HNSW | 3,906 MiB | 1,464 | 2,387 | 5,659 | about 39 |
| VectorChord | 4,112 MiB | 1,047 | 1,504 | 3,402 | about 39 |
| PRISM | 240 MiB | 634 | 919 | 1,628 | 130 to 180 (it reranks 40 to 55 rows) |
| pgvectorscale | 651 MiB | 3,583 | 4,714 | 8,506 | 120 to 1,200 (its rescore setting) |

Pages a query misses at recall 0.97 (interpolated between each engine's settings), for the four
caches: frozen / uniform / ranked / lru. The tables for 0.95 and 0.99, for each setting, and for
the swapped halves are in `results/pagemodel/cohere-1m.md` and `cohere-1m-swap.md`.

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| calipers | 134 / 134 / 134 / 183 | 53 / 53 / 53 / 54 | 47 / 41 / 12 / 34 | 47 / 29 / 8 / 34 |
| pgvector HNSW | 1,728 / 1,728 / 1,728 / 2,019 | 1,457 / 1,457 / 1,457 / 1,745 | 1,091 / 1,091 / 1,091 / 1,317 | 611 / 611 / 611 / 686 |
| VectorChord | **72 / 72 / 72 / 85** | 61 / 61 / 57 / 59 | 61 / 57 / 51 / 56 | 61 / 49 / 40 / 56 |
| PRISM | 118 / 118 / 118 / 186 | **48 / 47 / 45 / 47** | 48 / 41 / 37 / 42 | 48 / 28 / 25 / 42 |
| pgvectorscale | 2,461 / 2,461 / 2,461 / 2,906 | 894 / 894 / 894 / 1,230 | 53 / 52 / 51 / 51 | 53 / 37 / 37 / 50 |

What holds for all four caches, both splits, and recall 0.95 to 0.99:

- **HNSW misses many more pages than calipers at every cache size**: 5 to 27 times as many at
  0.25 GiB, 13 to 79 times at 0.5 GiB, and 6 to 207 times from 1 GiB. The ranges are wide because
  the ratio changes with the cache policy, the split and the recall. HNSW's misses are graph pages
  at every size.
- **pgvectorscale misses 12 to 47 times as many pages as calipers while its 651 MiB graph does not
  fit** (0.25 and 0.5 GiB). From 1 GiB it misses 0.8 to 12 times calipers's pages, depending on the
  policy and the recall (at 0.99 its rescore reads 100 to 200 rows).
- **At 0.25 GiB, VectorChord misses the fewest pages** (72 to 90 a query against calipers's 125 to
  233 and PRISM's 99 to 222). Its lists are small codes; most of its misses are index pages of the
  full vectors it reranks, which it keeps in its 4 GiB index. calipers's 580 MiB segment does not fit,
  and 77 to 118 of its misses are list pages.
- **At 0.5 GiB, PRISM misses the fewest pages**, 76 to 92% of calipers's. The three list indexes are
  close: 41 to 62 misses a query. PRISM's index (240 MiB) fits, and almost all its misses are TOAST
  pages of the rows it reranks.

What does not hold: **which list index misses the fewest pages from 1 GiB.** With the `ranked`
guess, calipers does (8 to 12 misses: its segment and table fit, and only TOAST pages of rescored
rows are left). With `frozen` and `uniform`, PRISM or pgvectorscale does at some recalls. With
`lru`, calipers does, by a small margin (34 against PRISM's 42 and pgvectorscale's 50 at 0.97), and
those misses are first reads that a longer run would partly cache. The first version reported calipers as the clear winner
here; that came from a bug in its fill (it followed the order of the sizes file, not the reads).

I/O wait a query at recall 0.97, local NVMe at 80 µs a read and at most 400,000 reads a second,
lru cache. Two bounds, not a prediction: **serial** charges 80 µs for each miss, one after another.
It is an upper bound for every engine, because pgvector HNSW (PrefetchBuffer on Postgres 18),
VectorChord (read streams) and PRISM (list prefetch and a heap read stream) already overlap some of
their reads; we found no prefetch in pgvectorscale's code, and calipers's page faults are
synchronous (apart from the kernel's read-around). **steps** (list indexes only) charges 80 µs for each dependent step that misses (centres,
lists, table, TOAST index, TOAST), plus misses divided by the device's rate. It is a lower bound
that no engine reaches today, because it assumes every read of a step is issued at once. A slower
device scales both bounds by the same factor.

| recall 0.97 | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| calipers | 14.7 / 0.78 ms | 4.3 / 0.45 ms | 2.7 / 0.38 ms | 2.7 / 0.38 ms |
| pgvector HNSW | 162 ms (serial) | 140 ms | 105 ms | 55 ms |
| VectorChord | 6.8 / 0.53 ms | 4.7 / 0.47 ms | 4.5 / 0.45 ms | 4.5 / 0.45 ms |
| PRISM | 14.9 / 0.79 ms | 3.7 / 0.30 ms | 3.4 / 0.23 ms | 3.4 / 0.23 ms |
| pgvectorscale | 233 ms (serial) | 98 ms | 4.1 ms | 4.0 ms |

The real I/O time of each list index is somewhere between its two bounds, and the gap is a factor
of 7 to 19. So these numbers do not rank the list indexes by speed, and they cannot say how much of
calipers's in-memory lead on the laptop (3.3 to 8 times over HNSW, 2.8 to 4.5 times over PRISM) is
left on disk. They do say that a graph walk that misses hundreds or thousands of pages a query
(HNSW at every size, pgvectorscale below 1 GiB) needs 5 or more times as many reads as a list
index, however well it overlaps them.

**What this points to for calipers:** issue its list reads together (Linux's io_uring, or Postgres
18's read streams) instead of one page fault at a time, which is the gap between its two bounds;
and cut the TOAST reads of its rescoring, which are all its misses once the segment fits (store
the vectors inline, or keep a compact copy for rescoring in the segment).

Limits. These were found by the review (JOURNAL P28) and are not fixed:

- **The traces do not record the same event.** For Postgres's engines, a page counts if it is in
  shared buffers after the query; the snapshot cannot tell which pages the query itself read, and
  read streams can leave pages the query did not use. For calipers's segment, a page counts if the
  kernel touched a byte of it, in a standalone build, not inside Postgres. Query-scoped I/O
  tracing of the same SQL execution would fix this.
- **The cache is a model**, not Postgres's clock sweep and the kernel's page cache, which can hold
  two copies of a page. The trace has no access order, so lru replays a query's pages in page
  order. calipers's page faults on Linux read 4 KiB pages with read-around; the model counts 8 KiB
  pages.
- **One build of each index, and 1,000 queries.** The halves differ for HNSW: ef_search 40 gives
  recall 0.931 on the second half and 0.946 on the first.
- **No real cap.** The next step is Postgres in a cgroup with a memory limit (on Linux it counts
  the page cache), with I/O counted per query, before a 10M dataset.

### Not done

- The page-count model above, checked against a real memory cap with query-scoped I/O counts;
  batched list reads in calipers.
- PRISM on OpenAI 1,536 d, with filters, and under inserts; its 8-client throughput (the machine
  was shared when it was measured).
- pgvector HNSW's cost of inserting into a 1M-row index: done in round 3 (8.84 ms a row).
- A clean copy-against-copy measurement of inline storage on the OpenAI 500k and 1M tables.
- x86: done in round 3 (run-time VNNI, AVX2 and SSSE3 kernels, timed on a Xeon).
- Rows not yet folded have no sketch (they are read at the first level until the next fold).
- The 4-byte row numbers for exact search.
- `==>`: a selectivity estimate; narrowing an ORDER BY scan to the rows that match.
- The index is still stored twice on disk (pages and a cache file), and a build's memory (about
  170 bytes a row, plus the segment's pages in its file) is not tied to `maintenance_work_mem`.
- Nothing above 1M rows in Postgres (round 3 ran the kernel alone on 10M).

## Round 1 (2026-11-27): the index as first built (kept for its filter, LIMIT 100 and pg_pinecone tables)

`calipers` is a vector index for Postgres whose default answer is meant to be the sequential
scan's: on every query tested, an index scan returned the same rows as
`ORDER BY embedding <=> $1 LIMIT k` without an index. (NULL vectors and, under cosine, zero vectors
are not indexed, so a LIMIT larger than the indexed rows returns fewer; rows at equal distance may
come back in another order.) It was measured
against pgvector 0.8.7 HNSW, VectorChord (`vchordrq`), pg_pinecone 0.13 and the sequential scan,
in one Postgres 18.7 on the same tables and queries, with recall always scored against an exact
float64 ground truth.

- **Exact, and fast for exact.** On 1M Cohere embeddings (768 d) the exact top 10 takes 4.8 ms;
  the sequential scan that returns the same rows takes 1,035 ms. pgvector's HNSW takes 4.7 ms for
  0.994 recall and VectorChord 6.9 ms for 0.997.
- **Faster than both when asked for less, on Cohere.** Searching only the nearest lists, it reaches
  0.9825 recall in 0.85 ms and 0.996 in 1.28 ms; HNSW takes 1.33 ms for 0.9745, 2.47 ms for 0.9865
  and 4.69 ms for 0.994; VectorChord 1.83 ms for 0.9675, 3.56 ms for 0.9905 and 6.89 ms for 0.997.
  On OpenAI's 1,536 dimensions that holds only above 0.97 recall.
- **Filters stay exact.** With a filter that 1% of rows pass, the exact top 10 takes 0.63 ms;
  pg_pinecone (also exact there) 31.8 ms, a b-tree and a sort 29.8 ms. An HNSW index built for
  that one filter value is in the same range (0.983 in 0.39 ms, 0.996 in 0.76 ms). HNSW's
  iterative scan (0.95 in 13.9 ms) and VectorChord's prefilter (0.989 in 13.3 ms) were measured
  only in earlier single-pass runs on the main table, where calipers took 1.4-1.9 ms. With one row
  in 10 passing the gaps close: calipers 2.68 ms, the partial HNSW index 0.986 in 1.55 ms, and in
  the earlier runs HNSW iterative 0.955 in 3.1 ms.
- **Small and quick to build.** 821 MB of index pages for 1M x 768 d (HNSW 3.9 GB, VectorChord
  4.1 GB; pg_pinecone's 1-bit codes take 130 MB), built in 41-117 s on ten cores (HNSW 616 s,
  VectorChord 135 s, pg_pinecone 131 s). It is stored twice on disk.
- **Weak where the filter is not in the index.** A WHERE clause on a column the index was not
  given is applied by the executor, and the exact answer then takes 15 ms where HNSW's iterative
  scan returns 0.97 recall in 3 ms.
- **Slower in the library.** Outside Postgres, Faiss's HNSW is about twice as fast as this kernel
  at 0.98 recall. The order reverses inside Postgres; we think because pgvector's HNSW pays the
  buffer manager on every hop and this index reads a mapped file, which we did not measure
  (pgvector also ran with m = 16 where Faiss ran with M = 32). If so, that is the hosting, not
  the algorithm.
- **Linear.** Exact search reads the first level of every row, so it scales with the table: about
  5 ms a million rows at 768 d on one core. At 100M rows that is half a second. Nothing was
  measured above 1M rows.

It is not a new algorithm. The pruning rule is Faiss Panorama's (and FEXIPRO's before it); the
executor protocol is GiST's; filter columns beside the codes are in pg_pinecone. What we did not
find elsewhere is the combination, measured: two-sided bounds from int8 codes (argued in comments
and tested, not calipers on paper) at 768 and 1,536 dimensions on a CPU, handed to Postgres as lower
bounds so the executor's own recheck produces the sequential scan's order, with int4/int8 filters
applied before the bound-driven scan (measured with 1% and 10% of rows passing). Closest outside
Postgres: CertEx and Zarc (half-precision PCA codes with a rounding certificate, exact, on GPU;
filters in Zarc), the VA+-file, Panorama with an id selector. Inside: pg_turbovec (the same
recheck flag, no bound) and pg_pinecone (a filter column; exact for narrow filters by rescoring
every match, and it scored 1.000 at 10% here too). Closed-source Postgres services could not be
checked. Three critics' reports, on that claim, on the bound and the benchmarks, and on this
report against its log, are in `critics/`.

## What exists

**The kernel** (now the `calipers` repository, about 1,000 lines of Rust with tests): builds a segment from vectors and
searches it. No files, locks or vectors of its own.

- Build: centre, rotate to the PCA basis (eigendecomposition of a sampled covariance), k-means on
  the leading 128 rotated coordinates, int8 codes in levels (a sixth of the coordinates, the same
  again, then doubling), and four numbers per row per level. 25 s for 1M x 768 d on ten cores.
- Search: returns every row that may be among the k nearest, with a lower and an upper bound on
  its squared distance, nearest lower bound first; optionally only the nearest lists, optionally
  only rows in a bitmap.
- Tests against brute force: every bound contains the true distance and scoring the returned rows
  gives exactly the true top k (L2 and cosine, L2 at scales from 3e-9 to 2e9, padded dimensions,
  5 to 3,000 rows, up to 300 dimensions); a filtered search returns the top 10 of the rows that
  pass (L2, 6,000 rows, from half of them to one row); a host that reads on with a larger k is
  never handed a value above a row's distance. No test runs at 768 or 1,536 dimensions or with the
  widened tolerance Postgres uses; at those sizes the evidence is the benchmark's recall of 1.0000
  and `check.sql`.

**The extension** (now the `pg_calipers` repository, about 1,300 lines, pgrx 0.20): an index access method
for `vector` columns with `<->` and `<=>`.

- A scan returns ctids with lower bounds as inexact ORDER BY values; the executor rechecks with
  the query's operator and reorders.
- Filter columns (`int4`, `int8`, with `<`, `<=`, `=`, `>=`, `>`) after the vector column.
- Inserts go to a WAL-logged delta that scans score exactly; vacuum marks dead rows; `REINDEX`
  folds the delta in.
- `calipers.recall` picks how many lists to search from a table measured at build.
- `sql/check.sql`: index scans against sequential scans after build, inserts, updates,
  deletes, vacuum, inserts into freed space and reindex, for both operators, unfiltered and with
  two filters. 0 of about 120 queries differed at every step when last run (2026-11-27, against
  the build measured here); its output is not saved.

**The lab** (`lab/vec/`): dataset preparation with exact ground truth, in-process baselines
(Faiss flat, Panorama, HNSW, IVF-RaBitQ), the kernel prototype the design was worked out on, and
`pgbench.py`, which runs every engine in one Postgres.

**Research** (`research/vec/`): five literature notes, the experiment journal with every dead end,
the raw log, and the two critics' reports.

## How it works

For each row the index keeps int8 codes of the vector's coordinates in a PCA basis, split into
levels, and per level the sum of the code's absolute values, the norm of what the code got wrong,
and the norm of the coordinates later levels cover. With a = query - mean and b = row - mean,
|query - row|^2 = |a|^2 + |b|^2 - 2<a, b>, and after reading some levels

    <a, b>  <=  sum over read levels (t * dot(w, code) + t/2 * l1 + |A_level| * err)  +  |A_rest| * rho  +  kappa |a| |b|

where w are the query's rotated coordinates times the code's step, rounded to int8 with scale t,
A is the rotated query, and kappa is how far the stored basis is from orthonormal (measured at
build). The same terms with signs flipped bound it from below.

A search scores the first level of every row of a list in one pass, drops each row whose lower
bound exceeds the k-th smallest upper bound so far, and reads deeper levels only for the rest. On
Cohere 1M (the lab prototype, 100 queries), of every million rows 37,000 outlast the first 128
bytes, 540 the second level, and about 75 all four; recomputing those with unrounded weights
leaves 17 to return for k = 10.

Why this fits Postgres: an index may return a lower bound of the ORDER BY value and set
`xs_recheckorderby`; the executor then computes the real value from the heap row and reorders
(GiST and PostGIS have done so since 9.5). So the index needs no vectors, the final distances are
the operator's own, and the result is the sequential scan's. pgvector, VectorChord, pgvectorscale,
PRISM, pg_pinecone and Lantern leave that flag off; pg_turbovec sets it but reports minus
infinity and reorders an approximate candidate set.

## Measurements

All in Postgres 18.7 (a release build), `shared_buffers` 4 GB, one client over TCP with prepared
statements and binary parameters, `LIMIT 10` unless said. For each setting the query set runs once
untimed and three times timed; the middle pass's median is quoted. The sequential scan and the
b-tree are one timed pass of 20 queries with no warm-up and parallel query off; the 1M sequential
scan is from an earlier run. Recall is against exact float64 ground truth, ties to the lower id. Vectors are stored as pgvector stores them by default
(out of line). Engines: pgvector 0.8.7 HNSW (m = 16, ef_construction = 200); VectorChord at
commit 0768657 with its documented cosine recipe (residual quantization, spherical centroids);
pg_pinecone 0.13.0, native engine.

### Cohere 1M, 768 d, cosine (VectorDBBench's Cohere 1M)

| | recall@10 | median |
|---|---|---|
| sequential scan | 1.000 | 1,035 ms |
| **calipers**, every list (exact) | 1.000 | 4.78 ms |
| calipers, 40 / 80 / 160 of 1,000 lists | 0.9505 / 0.9825 / 0.996 | 0.60 / 0.85 / 1.28 ms |
| calipers, `recall` 0.90 / 0.95 / 0.99 asked | 0.9295 / 0.974 / 0.9975 | 0.57 / 0.75 / 1.72 ms |
| pgvector HNSW, ef_search 40 / 80 / 160 / 320 / 640 / 1000 | 0.942 / 0.9745 / 0.9865 / 0.994 / 0.997 / 0.998 | 0.81 / 1.33 / 2.47 / 4.69 / 7.82 / 11.8 ms |
| VectorChord, 2,000 lists, probes 40 / 80 / 160 / 320 | 0.938 / 0.9675 / 0.9905 / 0.997 | 1.00 / 1.83 / 3.56 / 6.89 ms |

| | build | index pages |
|---|---|---|
| calipers | 41-117 s (six builds) | 821 MB of pages and a cache file of the same bytes: 1.6 GB on disk |
| pgvector HNSW | 616 s (two workers) | 3,905 MB |
| VectorChord (2,000 lists; 151 s and 4,081 MB at 1,000) | 135 s | 4,112 MB |

HNSW's recall stops at 0.998 because `hnsw.ef_search` stops at 1,000.

### Filters (Cohere 1M)

On a copy of the table with real columns (pg_pinecone takes only a plain column as its filter
key): `WHERE cat = 7`, which one row in 100 passes, and `WHERE bucket = 7`, one in 10.

| | 1 in 100 | | 1 in 10 | |
|---|---|---|---|---|
| | recall@10 | median | recall@10 | median |
| **calipers** (embedding, cat, bucket) | 1.000 | 0.63 ms | 1.000 | 2.68 ms |
| pg_pinecone (embedding, column) | 1.000 | 31.8 ms | 1.000 | 110 ms |
| b-tree on the column, then sort | 1.000 | 29.8 ms | 1.000 | 202 ms |
| partial HNSW index over the passing rows, ef_search 40 / 100 / 400 | 0.983 / 0.996 / 0.999 | 0.39 / 0.76 / 2.67 ms | 0.964 / 0.986 / 1.000 | 0.76 / 1.55 / 4.39 ms |

Builds on that copy: calipers 66 s (one index for both filters), pg_pinecone 252 s and 254 s (one
index per filter column), the partial HNSW indexes 1.8 s and 40 s (one per value).

The same filter as an expression (`id % 100 = 7`) on the main table, where the other two engines
filter after or during their own search (earlier runs, single pass):

| | 1 in 100 | | 1 in 10 | |
|---|---|---|---|---|
| | recall@10 | median | recall@10 | median |
| calipers, same runs | 1.000 | 1.4-1.9 ms | 1.000 | 3.7-12.4 ms |
| pgvector HNSW, iterative scan, ef_search 200 | 0.950 | 13.9 ms | 0.955 | 3.13 ms |
| VectorChord (1,000 lists), prefilter, probes 80 / 320 | 0.915 / 0.989 | 5.5 / 13.3 ms | 0.964 / 0.993 | 4.3 / 10.6 ms |
| sequential scan with the filter | 1.000 | 49.8 ms | 1.000 | 203 ms |

The filter is uncorrelated with the vectors. A partial index needs one index per value; it is the
right tool when the values are few and known.

### pg_pinecone, unfiltered (Cohere 1M)

Its native engine picks a probe count and a rescore pool at build for 0.95 recall; the other rows
override both. Build 131 s, index 130 MB (1-bit codes: a sixth of calipers's pages).

| | recall@10 | median |
|---|---|---|
| pg_pinecone, as calibrated | 0.945 | 1.06 ms |
| pg_pinecone, 5% of lists and 200 rescored / 10% and 500 / 20% and 1,000 | 0.9685 / 0.992 / 1.000 | 1.47 / 3.22 / 6.20 ms |

Its 20% setting found every true neighbour of these 200 queries in 6.2 ms without promising to.

### OpenAI 500k, 1536 d, cosine (VectorDBBench's OpenAI 500K)

| | recall@10 | median |
|---|---|---|
| sequential scan | 1.000 | 864 ms |
| **calipers**, every list (exact) | 1.000 | 4.66 ms |
| calipers, 40 / 80 / 160 of 707 lists | 0.966 / 0.987 / 0.996 | 1.03 / 1.35 / 1.84 ms |
| calipers, `recall` 0.90 / 0.95 / 0.99 asked | 0.922 / 0.956 / 0.9945 | 0.78 / 0.98 / 1.54 ms |
| pgvector HNSW, ef_search 40 / 80 / 160 / 320 / 640 / 1000 | 0.959 / 0.9825 / 0.992 / 0.995 / 0.9975 / 0.9985 | 0.93 / 1.71 / 2.63 / 5.40 / 8.53 / 11.7 ms |
| VectorChord, 2,000 lists, probes 40 / 80 / 160 / 320 | 0.9405 / 0.9695 / 0.982 / 0.9905 | 0.74 / 1.32 / 2.38 / 4.75 ms |

Builds: calipers 66-85 s, 786 MB; HNSW 503 s, 3,906 MB; VectorChord 197 s, 4,096 MB. Below 0.97
recall HNSW and VectorChord are level with or ahead of calipers here; we estimate, without having
measured it, that the 1536 x 1536 rotation of the query in float64 is a fixed 0.15 ms or so that
a short search does not amortize.

### Cohere 100k, 768 d

| | recall@10 | median |
|---|---|---|
| sequential scan | 1.000 | 134 ms |
| **calipers**, every list (exact) | 1.000 | 0.84 ms |
| calipers, 40 / 80 / 160 of 316 lists | 0.963 / 0.9895 / 0.998 | 0.39 / 0.46 / 0.61 ms |
| pgvector HNSW, ef_search 40 / 80 / 160 / 320 / 640 | 0.9455 / 0.9735 / 0.987 / 0.995 / 0.9985 | 0.76 / 1.34 / 2.50 / 3.77 / 6.46 ms |
| VectorChord, 316 lists, probes 40 / 80 / 160 / 320 | 0.9735 / 0.9865 / 0.994 / 0.9965 | 0.44 / 0.74 / 1.44 / 2.39 ms |

Builds: calipers 4-7 s, 84 MB; HNSW 46 s with seven workers asked for (113 s without), 390 MB;
VectorChord 9.5 s, 415 MB. Up to 0.15 ms of every number in this report is the client and the
protocol (the fastest row anywhere is 0.148 ms end to end).

### LIMIT 100 (Cohere 1M)

| | recall@100 | median |
|---|---|---|
| **calipers**, every list (exact) | 1.000 | 6.79 ms |
| calipers, 80 / 160 lists; `recall` 0.99 asked | 0.9675 / 0.989 / 0.9957 | 2.27 / 2.99 / 3.56 ms |
| pgvector HNSW, ef_search 320 / 640 / 1000 | 0.9776 / 0.9904 / 0.9948 | 4.31 / 7.91 / 11.2 ms |
| VectorChord, probes 80 / 160 / 320 | 0.9434 / 0.9763 / 0.9906 | 2.57 / 4.38 / 8.31 ms |

The recall table is measured for the 10 nearest; asked for 0.90 at LIMIT 100 it delivered 0.893.

### A filter the index has no column for (Cohere 1M)

`WHERE id % 7 = 3` (one row in 7 passes), which the calipers index here was not given. The executor
filters what the scan returns and keeps asking for more, so the scan searches again for 4x and
16x as many rows.

| | recall@10 | median |
|---|---|---|
| calipers (exact) | 1.000 | 15.0 ms |
| pgvector HNSW, iterative scan, ef_search 40 / 200 | 0.920 / 0.974 | 1.81 / 2.99 ms |
| VectorChord, prefilter, probes 80 / 320 | 0.946 / 0.994 | 1.98 / 6.98 ms |

This is its worst case measured. The column has to be in the index.

### Eight clients (Cohere 1M)

Eight connections, each in its own process, running the query set at once; queries a second in
total, and against one client. The laptop has four fast cores and six slow ones.

| | recall@10 | 1 client | 8 clients |
|---|---|---|---|
| calipers, exact | 1.000 | 202 | 549 (2.7x) |
| calipers, 80 lists | 0.9825 | 1,090 | 3,385 (3.1x) |
| pgvector HNSW, ef_search 160 | 0.9865 | 330 | 1,636 (5.0x) |
| VectorChord, probes 160 | 0.9905 | 280 | 1,254 (4.5x) |

At 80 lists calipers serves the most queries, at the lowest recall of the three; its exact mode
serves the fewest. It scales the least; memory traffic shared by eight scans is our guess, not a
measurement. HNSW's 5.0x rests on a noisy one-client run (330 a second; 405 half an hour earlier,
which gives 4.0x).

## What it does worse, and what is not done

*This list is round 1's (the index of 2026-11-27). Round 3 answers most of it; see "The
objections, and the evidence" at the top of this report. L2: "Few dimensions" (SIFT 500k).
Inserts after the build: "Inserts into a 1M index" and "Writes under load" (a background worker
folds them in). Queries unlike the rows: "Drift". PRISM and pgvectorscale: round 2. More than 1M
rows: "Cohere 10M in Postgres". Clients: 3,248 queries a second at 8 clients against HNSW's 839 (one run; 2,863 and 2,900 on average in 15 later runs of calipers, P82).
Stored twice: "Storing the index once". x86: AVX-512 VNNI and AVX2 kernels ("What the x86 kernels
changed"). Inner product, `halfvec` and `IN` lists: "New SQL features". `uuid` and `text` filter
columns, and filters the index does not hold: "Filtered search". Still true today: the recall
setting is a measurement, not a guarantee (`calipers_calibrate` can now take it on your own
queries); there is no proof on paper; there are no parallel index scans; and the in-process
comparison with Faiss HNSW below was not run again.*

- **It is linear.** Nothing here beats HNSW's growth rate. The approximate mode is an ordinary
  inverted-file scan with a good first-level code; beyond a few million rows a graph will win at
  0.95 recall by a growing margin, in the library and eventually in Postgres.
- **Outside Postgres it loses to HNSW below about 0.995 recall.** In-process on Cohere 1M, one thread:
  Faiss HNSW (M = 32) 0.9765 in 0.34 ms, 0.993 in 0.64 ms, 0.997 in 1.23 ms; this kernel 0.9505
  in 0.46 ms, 0.9825 in 0.67 ms, 0.996 in 0.99 ms. Among the exact methods we ran it leads: 4.3 ms
  against 16.9 ms for Faiss Panorama (float levels, on the same PCA-rotated data) and 65.7 ms for
  a flat scan. Probabilistic full scans of 1-bit codes (PQR-Search) are reported faster still and
  were not run: what the bounds buy over those is determinism, not speed. Faiss's IVF with
  RaBitQ codes, the recipe VectorChord and pg_pinecone use, took 0.77 ms for 0.943 and 1.25 ms
  for 0.9755.
- **Stored twice.** Index pages for durability, a cache file for searching.
- **A filter the index has no column for** is applied by the executor, and the scan then searches
  again for more rows: 15 ms on Cohere 1M for a filter one row in 7 passes.
- **It scales less well with clients** than the other two (2.7-3.1x from one to eight, against
  4.5-5x), and its index is six times the size of pg_pinecone's.
- **Builds hold every vector in memory.** Inserts take turns and stay in an unindexed delta until
  `REINDEX`. No inner product, `halfvec`, `IN` lists, text filters, parallel scans.
- **The recall setting is a measurement, not a guarantee**, taken on the index's own rows.
- **Only NEON with the dot-product extension** has a fast path.
- **No proof on paper.** The bound is argued in comments and tested against brute force.
- **Not measured at all:** L2 in Postgres (every benchmark is cosine), any workload with inserts
  after the build, queries from another distribution than the rows, pgvectorscale, PRISM,
  pg_turbovec, and anything above 1M rows. Vacuum holds the metapage and blocks new scans while
  it runs.

## What these numbers are worth

They come from one Apple M4 laptop with 16 GB, shared with other work and in swap for most of the
session; timings of the same configuration moved by 20-30% between most runs and up to 3x (calipers
exact at 1M: 4.7 to 8.2 ms; with one row in 10 passing: 3.7, 4.6 and 12.4 ms), and builds by more. The
4 GB indexes of the two competitors fill the 4 GB buffer pool, which this index does not use.
Queries are the datasets' own (same distribution as the rows), 100 or 200 of them (20 for the
sequential scan and the b-tree). HNSW ran with
m = 16; VectorChord from an unreleased commit; nobody's index was tuned by its authors. Build
times are single runs and moved the most (calipers's 1M build took 41, 42, 49, 66, 102 and 117 s). A competitor's engineer would want a quiet
Linux machine with memory to spare, more queries, their own settings, and `STORAGE PLAIN`; so do
we. The comparisons most likely to survive that are the ones with the largest gaps: exact search
against the sequential scan, and filtered search.

## Reproducing

```bash
uv sync && uv pip install faiss-cpu hnswlib h5py pgvector
lab/vec/fetch.sh https://assets.zilliz.com/benchmark/cohere_medium_1m/shuffle_train.parquet data/vec/raw/cohere_medium_1m/shuffle_train.parquet
python -I lab/vec/prepare.py cohere_medium_1m --out cohere-1m     # flat files and exact ground truth
git clone https://github.com/devanshuDesai/calipers ../calipers && (cd ../calipers && cargo test --release)   # the kernel against brute force
lab/vec/pg.sh init && lab/vec/pg.sh start                         # a release Postgres 18 on port 28900
git clone https://github.com/devanshuDesai/pg_calipers ../pg_calipers
(cd ../pg_calipers && cargo pgrx install --release --pg-config <pg_config>)
lab/vec/pg.sh psql -f ../pg_calipers/sql/check.sql                  # index scans against sequential scans
python -I lab/vec/pgbench.py load cohere-1m
python -I lab/vec/pgbench.py run cohere-1m calipers hnsw vchordrq seqscan
```
