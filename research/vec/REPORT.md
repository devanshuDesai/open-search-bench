# proven: an exact nearest-neighbour index for pgvector columns

Status: a working kernel and Postgres extension with a benchmark harness, November 2026. On `main`
since 2026-11-29. Since 2026-12-02 the kernel (was `engine/`, with its lab, was `lab/vec/kernel/`)
is [devanshuDesai/proven](https://github.com/devanshuDesai/proven) and the extension (was
`engine/pg/`) is [devanshuDesai/pg_proven](https://github.com/devanshuDesai/pg_proven); paths in
this report and in the notes, critics and journal from before then are as they were. Measured on one shared laptop (Apple M4, 16 GB); see "What these numbers are
worth".

**This report has two parts.** "Round 2" below is the index as it is now (2026-11-28), measured
in Postgres on 100k and 1M Cohere embeddings and 500k OpenAI embeddings against pgvector HNSW,
VectorChord and pg_pinecone, (2026-11-29) pg_vectorsearch's PRISM and pgvectorscale, and
(2026-12-01) live writes and the build's memory, and (2026-12-03) a page-count model of the
indexes on disk. Everything from "Round 1" on describes the index as it was a day
earlier; it is kept for the tables that have not been rerun (filters, LIMIT 100 and pg_pinecone's
filtered modes at 1M) and for the description of the bounds, which has not changed. Where the
two parts disagree, round 2 is current.

## Round 2 (2026-11-28)

### Scorecard on 1M rows (Cohere 1M x 768 d, cosine, Postgres 18.7)

Every index prewarmed, LIMIT 10, 500 queries, one untimed pass and the median of three timed
ones; recall against exact float64 ground truth. pgvector 0.8.7 HNSW (m 16, ef_construction 200),
VectorChord (2,000 lists, epsilon 1.9), pg_pinecone 0.13.0. The other engines' rows are one
session with a 4 GB buffer pool; proven's are the current build, rebuilt and rerun later the same
day with a 1 GB pool (it reads its index through its own mapped file; its numbers in the 4 GB
session, on the build before, were within 3% of these).

| recall | proven | pgvector HNSW | VectorChord | pg_pinecone |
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

Read at equal recall (interpolating proven between its own points): 3.3 times faster than HNSW
at 0.947, 4.4 at 0.975, 6.2 at 0.988, about 8 at 0.993. proven's exact answer (3.7 ms) arrives
before HNSW's at 0.9964 (3.8 ms). HNSW's numbers here are slightly better than round 1's on the
same index, so the machine was not holding it back. After 10,000 single-row inserts a 256-list
query took 0.283 ms at recall 0.970 (0.264 ms before them).

With a filter on a real column (200 queries; the column is in the proven index; pgvector's
answer is an index built for the one value; pg_pinecone takes one filter column):

| | proven | pgvector partial HNSW | pg_pinecone | b-tree, then sort |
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

| | proven | pgvector HNSW | VectorChord |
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

At equal recall proven is 2.8 to 24 times faster than HNSW here, 1.3 to 10 times faster than
VectorChord, and 14 times faster than IVFFlat at 0.968. Under the filter it is level with pgvector's partial index, which serves one value
per index, and 8 and 20 times faster than the b-tree and pg_pinecone, which like it serve any
value.

pg_proven's `sql/check.sql` compares index scans with sequential scans through a row's whole life
(build, inserts, updates, deletes, vacuum, reindex; both operators; filters; sets and `==>`): 0
of 114-120 queries differ at each of 17 steps, on the installed build.

### OpenAI 500k x 1,536 d

| recall | proven | pgvector HNSW | VectorChord |
|---|---|---|---|
| ~0.82-0.86 | 0.8580 in 0.331 ms | 0.8164 in 0.442 ms | 0.8502 in 0.356 ms |
| ~0.90-0.92 | 0.9152 in 0.346 ms | 0.9010 in 0.542 ms | 0.9054 in 0.423 ms |
| ~0.95 | 0.9572 in 0.368 ms | 0.9512 in 0.892 ms | 0.9438 in 0.651 ms |
| ~0.98 | 0.9788 in 0.412 ms | 0.9794 in 1.396 ms | 0.9832 in 1.729 ms |
| ~0.992 | 0.9932 in 0.498 ms | 0.9920 in 2.297 ms | 0.9912 in 3.357 ms |
| ~0.998 | 0.9988 in 0.666 ms | 0.9984 in 7.465 ms | |
| exact | 3.48 ms | | |

proven and VectorChord are one run (a 1 GB buffer pool); VectorChord was also run with a 4 GB
pool earlier the same day and the table gives its better median at each setting. HNSW was run
first on a freshly started server with a 4 GB pool, which its index needs.

Against HNSW proven is ahead at every point: 2.4 times at 0.95, 4.6 at 0.992, 11 at 0.998.
Against VectorChord it is ahead from recall 0.9 up (1.2 times at 0.91, 1.8 at 0.95, 4.2 at 0.98,
6.7 at 0.992) and within noise of it at 0.85: 0.331 ms against medians of 0.356 and 0.442 in
VectorChord's two sessions, one of whose passes took 0.30. That low end is the narrow part: at
1,536 dimensions a proven query costs about 0.3 ms before it reads a row (rotating the query,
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
  found is part of what `proven.recall` is measured with at build.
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
pass on another day. A same-hour run of Faiss needs 4 GB the machine did not have.) Of a 512-list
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
  more. `proven.tail` is that parameter under another name.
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
  (`proven.probes = 0`), not another index. The GPU systems above prove everything; the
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
session with proven, 1 GB buffer pool, every index prewarmed, 500 queries, median of three
passes (each pass within 3% of the others). Other work was using two to three cores of the
laptop throughout; proven's numbers match its earlier quiet runs within 5%.

Cohere 1M x 768 d (TOASTed vectors, as in every table above):

| recall | proven | PRISM | PRISM / proven |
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
with the other dropped (`lab/vec/storage.py cohere-100k 0 prism proven`):

| | proven, TOASTed | PRISM, TOASTed | proven, inline | PRISM, inline |
|---|---|---|---|---|
| recall ~0.87-0.91 | 0.8652 in 0.143 ms | 0.9052 in 0.266 ms | 0.8652 in 0.110 ms | 0.9100 in 0.165 ms |
| recall ~0.99 | 0.9894 in 0.185 ms | 0.9864 in 0.505 ms | 0.9894 in 0.148 ms | 0.9864 in 0.434 ms |
| recall ~0.995-0.997 | | 0.9974 in 0.798 ms | | 0.9954 in 0.759 ms |
| exact | 0.626 ms | not offered | 0.563 ms | not offered |
| index | 61 MB (and the cache file) | 24 MB, built in 2.7 s | | |

What this says: at equal recall proven is 1.7 times faster than PRISM at 0.85 and 4.5 times at
0.993 on 1M rows, and about 3 times at 0.99 on 100k whether the vectors are inline or not
(inline storage helps PRISM more at low recall, where it reranks more rows than it scans). PRISM
is the fastest of the other engines measured here (against HNSW's 1M rows from another session:
1.1 times faster at 0.95, about 1.7 at 0.993)
and wins on what it was built for: its index is 2.5 times smaller than proven's pages and 5 times
smaller than proven on disk, and it builds in 60% of the time. It has no exact mode; at
`nprobe = 640` it reaches 0.9992 in 5.7 ms, slower than proven's exact answer (4.4 ms). Its own
announcement (1M vectors on 2-vCPU cloud machines with the table on disk: 3 ms at 0.95, 9 ms at
0.99) measures a different situation and is not comparable with either.

### pgvectorscale (Timescale's StreamingDiskANN), measured (2026-11-29)

Built from source (main at 3ae6fcc, version 0.9.2-dev, pgrx 0.16.1, `-C target-cpu=native`; its
NEON distance kernels are used on this machine), default index options (SBQ codes, 50
neighbours, build search list 100), swept over `diskann.query_search_list_size` and
`diskann.query_rescore` as its README suggests. Built serially: at 100k its parallel build (7
workers) gave a worse graph, recall 0.891 against 0.954 at the default setting. One session with
proven, 1 GB buffer pool, every index prewarmed, 500 queries, median of three passes.

Cohere 1M x 768 d:

| recall | proven | pgvectorscale | pgvectorscale / proven |
|---|---|---|---|
| ~0.94 | 0.9410 in 0.187 ms | 0.9386 in 1.77 ms (list 50, rescore 25) | 9.5 |
| ~0.97 | 0.9674 in 0.209 ms | 0.9708 in 3.00 ms (the defaults) | about 13 |
| ~0.988 | 0.9826 in 0.285, 0.9926 in 0.364 ms | 0.9880 in 4.16 ms | about 13 |
| ~0.994 | 0.9926 in 0.364 ms | 0.9942 in 6.45 ms | about 17 |
| ~0.999-1 | 1.0000 (exact) in 3.55 ms | 0.9988 in 14.3 ms, 0.9998 in 28.0 | |
| index | 597 MB of pages (and a cache file as large) | 651 MB | |
| build | 93 s | 1,440 s (serial) | |

At 100k (serial build, 84.5 s, 65 MB): 0.9536 in 2.20 ms, 0.9836 in 2.87, 0.9942 in 4.08,
0.9982 in 7.40; proven 0.9894 in 0.188 ms. Storing the vectors inline changed little (2.10 against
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
unfolded, and `proven_fold('idx'::regclass)`. The pages stay the durable record (built segment,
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
- **proven.** Its index is a mapped file, not a relation, so the kernel lists the pages it read
  (`provenlab --pages`, a separate build of the same segment, the same 1,000 queries). Its table
  and TOAST pages come from Postgres, as for the others.
- **Recall** is measured on the 500 queries the model counts, not on all 1,000 (a second, warm run,
  `pages.py --recall-only`; it gives the same overall recall as the page runs for every setting).
- **The cache** (`lab/vec/pagemodel.py`). The first 500 queries warm it, and the other 500 count
  their misses. No single cache policy is right, so the model has four. `frozen`: the pages the
  first half read most. `lru`: least recently used, updated by both halves. 500 queries do not
  read enough distinct pages to fill 1 GiB or more for proven, VectorChord and PRISM (the first
  half fills 40 to 55% of 1 GiB, 20 to 27% of 2 GiB), and these two leave the rest empty, so their
  misses at those sizes are too high. `uniform` and `ranked` guess what a longer run would have
  cached: they spread the rest evenly over the engine's unread pages, or give it to one kind of
  page at a time (index, table, TOAST index, TOAST), the kind most read for its size first. A
  second run swaps the halves (`--swap`).

Pages a query reads, and how large each engine's index is (recall on the counted half):

| engine | index | recall 0.95 | 0.97 | 0.99 | of which table and TOAST |
|---|---|---|---|---|---|
| proven | 580 MiB mapped (and 597 MiB of pages Postgres does not read at query time) | 881 | 1,055 | 1,620 | about 50 (13 rows rescored) |
| pgvector HNSW | 3,906 MiB | 1,464 | 2,387 | 5,659 | about 39 |
| VectorChord | 4,112 MiB | 1,047 | 1,504 | 3,402 | about 39 |
| PRISM | 240 MiB | 634 | 919 | 1,628 | 130 to 180 (it reranks 40 to 55 rows) |
| pgvectorscale | 651 MiB | 3,583 | 4,714 | 8,506 | 120 to 1,200 (its rescore setting) |

Pages a query misses at recall 0.97 (interpolated between each engine's settings), for the four
caches: frozen / uniform / ranked / lru. The tables for 0.95 and 0.99, for each setting, and for
the swapped halves are in `results/pagemodel/cohere-1m.md` and `cohere-1m-swap.md`.

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 134 / 134 / 134 / 183 | 53 / 53 / 53 / 54 | 47 / 41 / 12 / 34 | 47 / 29 / 8 / 34 |
| pgvector HNSW | 1,728 / 1,728 / 1,728 / 2,019 | 1,457 / 1,457 / 1,457 / 1,745 | 1,091 / 1,091 / 1,091 / 1,317 | 611 / 611 / 611 / 686 |
| VectorChord | **72 / 72 / 72 / 85** | 61 / 61 / 57 / 59 | 61 / 57 / 51 / 56 | 61 / 49 / 40 / 56 |
| PRISM | 118 / 118 / 118 / 186 | **48 / 47 / 45 / 47** | 48 / 41 / 37 / 42 | 48 / 28 / 25 / 42 |
| pgvectorscale | 2,461 / 2,461 / 2,461 / 2,906 | 894 / 894 / 894 / 1,230 | 53 / 52 / 51 / 51 | 53 / 37 / 37 / 50 |

What holds for all four caches, both splits, and recall 0.95 to 0.99:

- **HNSW misses many more pages than proven at every cache size**: 5 to 27 times as many at
  0.25 GiB, 13 to 79 times at 0.5 GiB, and 6 to 207 times from 1 GiB. The ranges are wide because
  the ratio changes with the cache policy, the split and the recall. HNSW's misses are graph pages
  at every size.
- **pgvectorscale misses 12 to 47 times as many pages as proven while its 651 MiB graph does not
  fit** (0.25 and 0.5 GiB). From 1 GiB it misses 0.8 to 12 times proven's pages, depending on the
  policy and the recall (at 0.99 its rescore reads 100 to 200 rows).
- **At 0.25 GiB, VectorChord misses the fewest pages** (72 to 90 a query against proven's 125 to
  233 and PRISM's 99 to 222). Its lists are small codes; most of its misses are index pages of the
  full vectors it reranks, which it keeps in its 4 GiB index. proven's 580 MiB segment does not fit,
  and 77 to 118 of its misses are list pages.
- **At 0.5 GiB, PRISM misses the fewest pages**, 76 to 92% of proven's. The three list indexes are
  close: 41 to 62 misses a query. PRISM's index (240 MiB) fits, and almost all its misses are TOAST
  pages of the rows it reranks.

What does not hold: **which list index misses the fewest pages from 1 GiB.** With the `ranked`
guess, proven does (8 to 12 misses: its segment and table fit, and only TOAST pages of rescored
rows are left). With `frozen` and `uniform`, PRISM or pgvectorscale does at some recalls. With
`lru`, proven does, by a small margin (34 against PRISM's 42 and pgvectorscale's 50 at 0.97), and
those misses are first reads that a longer run would partly cache. The first version reported proven as the clear winner
here; that came from a bug in its fill (it followed the order of the sizes file, not the reads).

I/O wait a query at recall 0.97, local NVMe at 80 µs a read and at most 400,000 reads a second,
lru cache. Two bounds, not a prediction: **serial** charges 80 µs for each miss, one after another.
It is an upper bound for every engine, because pgvector HNSW (PrefetchBuffer on Postgres 18),
VectorChord (read streams) and PRISM (list prefetch and a heap read stream) already overlap some of
their reads; we found no prefetch in pgvectorscale's code, and proven's page faults are
synchronous (apart from the kernel's read-around). **steps** (list indexes only) charges 80 µs for each dependent step that misses (centres,
lists, table, TOAST index, TOAST), plus misses divided by the device's rate. It is a lower bound
that no engine reaches today, because it assumes every read of a step is issued at once. A slower
device scales both bounds by the same factor.

| recall 0.97 | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 14.7 / 0.78 ms | 4.3 / 0.45 ms | 2.7 / 0.38 ms | 2.7 / 0.38 ms |
| pgvector HNSW | 162 ms (serial) | 140 ms | 105 ms | 55 ms |
| VectorChord | 6.8 / 0.53 ms | 4.7 / 0.47 ms | 4.5 / 0.45 ms | 4.5 / 0.45 ms |
| PRISM | 14.9 / 0.79 ms | 3.7 / 0.30 ms | 3.4 / 0.23 ms | 3.4 / 0.23 ms |
| pgvectorscale | 233 ms (serial) | 98 ms | 4.1 ms | 4.0 ms |

The real I/O time of each list index is somewhere between its two bounds, and the gap is a factor
of 7 to 19. So these numbers do not rank the list indexes by speed, and they cannot say how much of
proven's in-memory lead on the laptop (3.3 to 8 times over HNSW, 2.8 to 4.5 times over PRISM) is
left on disk. They do say that a graph walk that misses hundreds or thousands of pages a query
(HNSW at every size, pgvectorscale below 1 GiB) needs 5 or more times as many reads as a list
index, however well it overlaps them.

**What this points to for proven:** issue its list reads together (Linux's io_uring, or Postgres
18's read streams) instead of one page fault at a time, which is the gap between its two bounds;
and cut the TOAST reads of its rescoring, which are all its misses once the segment fits (store
the vectors inline, or keep a compact copy for rescoring in the segment).

Limits. These were found by the review (JOURNAL P28) and are not fixed:

- **The traces do not record the same event.** For Postgres's engines, a page counts if it is in
  shared buffers after the query; the snapshot cannot tell which pages the query itself read, and
  read streams can leave pages the query did not use. For proven's segment, a page counts if the
  kernel touched a byte of it, in a standalone build, not inside Postgres. Query-scoped I/O
  tracing of the same SQL execution would fix this.
- **The cache is a model**, not Postgres's clock sweep and the kernel's page cache, which can hold
  two copies of a page. The trace has no access order, so lru replays a query's pages in page
  order. proven's page faults on Linux read 4 KiB pages with read-around; the model counts 8 KiB
  pages.
- **One build of each index, and 1,000 queries.** The halves differ for HNSW: ef_search 40 gives
  recall 0.931 on the second half and 0.946 on the first.
- **No real cap.** The next step is Postgres in a cgroup with a memory limit (on Linux it counts
  the page cache), with I/O counted per query, before a 10M dataset.

### Not done

- The page-count model above, checked against a real memory cap with query-scoped I/O counts;
  batched list reads in proven.
- PRISM on OpenAI 1,536 d, with filters, and under inserts; its 8-client throughput (the machine
  was shared when it was measured).
- pgvector HNSW's cost of inserting into a 1M-row index (3.48 ms a row on 100k): its build on
  990,000 rows needs about 4 GB of memory at once; a guarded attempt on 2026-11-29 grew swap by
  3 GB during the build and was stopped.
- A clean copy-against-copy measurement of inline storage on the OpenAI 500k and 1M tables.
- x86: the sketch sweep exists there (pshufb) and the tests pass as x86-64-v3 under Rosetta, but
  nothing has been timed on an x86 machine and the int8 levels have no hand-written kernel there.
- Rows not yet folded have no sketch (they are read at the first level until the next fold).
- Folding in the background instead of in the insert that crosses the line.
- The 4-byte row numbers for exact search.
- `==>`: a selectivity estimate; narrowing an ORDER BY scan to the rows that match.
- The index is still stored twice on disk (pages and a cache file), and a build's memory (about
  170 bytes a row, plus the segment's pages in its file) is not tied to `maintenance_work_mem`.
- Nothing above 1M rows, and every number is from one laptop that other work was sharing.

## Round 1 (2026-11-27): the index as first built (kept for its filter, LIMIT 100 and pg_pinecone tables)

`proven` is a vector index for Postgres whose default answer is meant to be the sequential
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
  only in earlier single-pass runs on the main table, where proven took 1.4-1.9 ms. With one row
  in 10 passing the gaps close: proven 2.68 ms, the partial HNSW index 0.986 in 1.55 ms, and in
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
and tested, not proven on paper) at 768 and 1,536 dimensions on a CPU, handed to Postgres as lower
bounds so the executor's own recheck produces the sequential scan's order, with int4/int8 filters
applied before the bound-driven scan (measured with 1% and 10% of rows passing). Closest outside
Postgres: CertEx and Zarc (half-precision PCA codes with a rounding certificate, exact, on GPU;
filters in Zarc), the VA+-file, Panorama with an id selector. Inside: pg_turbovec (the same
recheck flag, no bound) and pg_pinecone (a filter column; exact for narrow filters by rescoring
every match, and it scored 1.000 at 10% here too). Closed-source Postgres services could not be
checked. Three critics' reports, on that claim, on the bound and the benchmarks, and on this
report against its log, are in `critics/`.

## What exists

**The kernel** (now the `proven` repository, about 1,000 lines of Rust with tests): builds a segment from vectors and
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

**The extension** (now the `pg_proven` repository, about 1,300 lines, pgrx 0.20): an index access method
for `vector` columns with `<->` and `<=>`.

- A scan returns ctids with lower bounds as inexact ORDER BY values; the executor rechecks with
  the query's operator and reorders.
- Filter columns (`int4`, `int8`, with `<`, `<=`, `=`, `>=`, `>`) after the vector column.
- Inserts go to a WAL-logged delta that scans score exactly; vacuum marks dead rows; `REINDEX`
  folds the delta in.
- `proven.recall` picks how many lists to search from a table measured at build.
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
| **proven**, every list (exact) | 1.000 | 4.78 ms |
| proven, 40 / 80 / 160 of 1,000 lists | 0.9505 / 0.9825 / 0.996 | 0.60 / 0.85 / 1.28 ms |
| proven, `recall` 0.90 / 0.95 / 0.99 asked | 0.9295 / 0.974 / 0.9975 | 0.57 / 0.75 / 1.72 ms |
| pgvector HNSW, ef_search 40 / 80 / 160 / 320 / 640 / 1000 | 0.942 / 0.9745 / 0.9865 / 0.994 / 0.997 / 0.998 | 0.81 / 1.33 / 2.47 / 4.69 / 7.82 / 11.8 ms |
| VectorChord, 2,000 lists, probes 40 / 80 / 160 / 320 | 0.938 / 0.9675 / 0.9905 / 0.997 | 1.00 / 1.83 / 3.56 / 6.89 ms |

| | build | index pages |
|---|---|---|
| proven | 41-117 s (six builds) | 821 MB of pages and a cache file of the same bytes: 1.6 GB on disk |
| pgvector HNSW | 616 s (two workers) | 3,905 MB |
| VectorChord (2,000 lists; 151 s and 4,081 MB at 1,000) | 135 s | 4,112 MB |

HNSW's recall stops at 0.998 because `hnsw.ef_search` stops at 1,000.

### Filters (Cohere 1M)

On a copy of the table with real columns (pg_pinecone takes only a plain column as its filter
key): `WHERE cat = 7`, which one row in 100 passes, and `WHERE bucket = 7`, one in 10.

| | 1 in 100 | | 1 in 10 | |
|---|---|---|---|---|
| | recall@10 | median | recall@10 | median |
| **proven** (embedding, cat, bucket) | 1.000 | 0.63 ms | 1.000 | 2.68 ms |
| pg_pinecone (embedding, column) | 1.000 | 31.8 ms | 1.000 | 110 ms |
| b-tree on the column, then sort | 1.000 | 29.8 ms | 1.000 | 202 ms |
| partial HNSW index over the passing rows, ef_search 40 / 100 / 400 | 0.983 / 0.996 / 0.999 | 0.39 / 0.76 / 2.67 ms | 0.964 / 0.986 / 1.000 | 0.76 / 1.55 / 4.39 ms |

Builds on that copy: proven 66 s (one index for both filters), pg_pinecone 252 s and 254 s (one
index per filter column), the partial HNSW indexes 1.8 s and 40 s (one per value).

The same filter as an expression (`id % 100 = 7`) on the main table, where the other two engines
filter after or during their own search (earlier runs, single pass):

| | 1 in 100 | | 1 in 10 | |
|---|---|---|---|---|
| | recall@10 | median | recall@10 | median |
| proven, same runs | 1.000 | 1.4-1.9 ms | 1.000 | 3.7-12.4 ms |
| pgvector HNSW, iterative scan, ef_search 200 | 0.950 | 13.9 ms | 0.955 | 3.13 ms |
| VectorChord (1,000 lists), prefilter, probes 80 / 320 | 0.915 / 0.989 | 5.5 / 13.3 ms | 0.964 / 0.993 | 4.3 / 10.6 ms |
| sequential scan with the filter | 1.000 | 49.8 ms | 1.000 | 203 ms |

The filter is uncorrelated with the vectors. A partial index needs one index per value; it is the
right tool when the values are few and known.

### pg_pinecone, unfiltered (Cohere 1M)

Its native engine picks a probe count and a rescore pool at build for 0.95 recall; the other rows
override both. Build 131 s, index 130 MB (1-bit codes: a sixth of proven's pages).

| | recall@10 | median |
|---|---|---|
| pg_pinecone, as calibrated | 0.945 | 1.06 ms |
| pg_pinecone, 5% of lists and 200 rescored / 10% and 500 / 20% and 1,000 | 0.9685 / 0.992 / 1.000 | 1.47 / 3.22 / 6.20 ms |

Its 20% setting found every true neighbour of these 200 queries in 6.2 ms without promising to.

### OpenAI 500k, 1536 d, cosine (VectorDBBench's OpenAI 500K)

| | recall@10 | median |
|---|---|---|
| sequential scan | 1.000 | 864 ms |
| **proven**, every list (exact) | 1.000 | 4.66 ms |
| proven, 40 / 80 / 160 of 707 lists | 0.966 / 0.987 / 0.996 | 1.03 / 1.35 / 1.84 ms |
| proven, `recall` 0.90 / 0.95 / 0.99 asked | 0.922 / 0.956 / 0.9945 | 0.78 / 0.98 / 1.54 ms |
| pgvector HNSW, ef_search 40 / 80 / 160 / 320 / 640 / 1000 | 0.959 / 0.9825 / 0.992 / 0.995 / 0.9975 / 0.9985 | 0.93 / 1.71 / 2.63 / 5.40 / 8.53 / 11.7 ms |
| VectorChord, 2,000 lists, probes 40 / 80 / 160 / 320 | 0.9405 / 0.9695 / 0.982 / 0.9905 | 0.74 / 1.32 / 2.38 / 4.75 ms |

Builds: proven 66-85 s, 786 MB; HNSW 503 s, 3,906 MB; VectorChord 197 s, 4,096 MB. Below 0.97
recall HNSW and VectorChord are level with or ahead of proven here; we estimate, without having
measured it, that the 1536 x 1536 rotation of the query in float64 is a fixed 0.15 ms or so that
a short search does not amortize.

### Cohere 100k, 768 d

| | recall@10 | median |
|---|---|---|
| sequential scan | 1.000 | 134 ms |
| **proven**, every list (exact) | 1.000 | 0.84 ms |
| proven, 40 / 80 / 160 of 316 lists | 0.963 / 0.9895 / 0.998 | 0.39 / 0.46 / 0.61 ms |
| pgvector HNSW, ef_search 40 / 80 / 160 / 320 / 640 | 0.9455 / 0.9735 / 0.987 / 0.995 / 0.9985 | 0.76 / 1.34 / 2.50 / 3.77 / 6.46 ms |
| VectorChord, 316 lists, probes 40 / 80 / 160 / 320 | 0.9735 / 0.9865 / 0.994 / 0.9965 | 0.44 / 0.74 / 1.44 / 2.39 ms |

Builds: proven 4-7 s, 84 MB; HNSW 46 s with seven workers asked for (113 s without), 390 MB;
VectorChord 9.5 s, 415 MB. Up to 0.15 ms of every number in this report is the client and the
protocol (the fastest row anywhere is 0.148 ms end to end).

### LIMIT 100 (Cohere 1M)

| | recall@100 | median |
|---|---|---|
| **proven**, every list (exact) | 1.000 | 6.79 ms |
| proven, 80 / 160 lists; `recall` 0.99 asked | 0.9675 / 0.989 / 0.9957 | 2.27 / 2.99 / 3.56 ms |
| pgvector HNSW, ef_search 320 / 640 / 1000 | 0.9776 / 0.9904 / 0.9948 | 4.31 / 7.91 / 11.2 ms |
| VectorChord, probes 80 / 160 / 320 | 0.9434 / 0.9763 / 0.9906 | 2.57 / 4.38 / 8.31 ms |

The recall table is measured for the 10 nearest; asked for 0.90 at LIMIT 100 it delivered 0.893.

### A filter the index has no column for (Cohere 1M)

`WHERE id % 7 = 3` (one row in 7 passes), which the proven index here was not given. The executor
filters what the scan returns and keeps asking for more, so the scan searches again for 4x and
16x as many rows.

| | recall@10 | median |
|---|---|---|
| proven (exact) | 1.000 | 15.0 ms |
| pgvector HNSW, iterative scan, ef_search 40 / 200 | 0.920 / 0.974 | 1.81 / 2.99 ms |
| VectorChord, prefilter, probes 80 / 320 | 0.946 / 0.994 | 1.98 / 6.98 ms |

This is its worst case measured. The column has to be in the index.

### Eight clients (Cohere 1M)

Eight connections, each in its own process, running the query set at once; queries a second in
total, and against one client. The laptop has four fast cores and six slow ones.

| | recall@10 | 1 client | 8 clients |
|---|---|---|---|
| proven, exact | 1.000 | 202 | 549 (2.7x) |
| proven, 80 lists | 0.9825 | 1,090 | 3,385 (3.1x) |
| pgvector HNSW, ef_search 160 | 0.9865 | 330 | 1,636 (5.0x) |
| VectorChord, probes 160 | 0.9905 | 280 | 1,254 (4.5x) |

At 80 lists proven serves the most queries, at the lowest recall of the three; its exact mode
serves the fewest. It scales the least; memory traffic shared by eight scans is our guess, not a
measurement. HNSW's 5.0x rests on a noisy one-client run (330 a second; 405 half an hour earlier,
which gives 4.0x).

## What it does worse, and what is not done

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
session; timings of the same configuration moved by 20-30% between most runs and up to 3x (proven
exact at 1M: 4.7 to 8.2 ms; with one row in 10 passing: 3.7, 4.6 and 12.4 ms), and builds by more. The
4 GB indexes of the two competitors fill the 4 GB buffer pool, which this index does not use.
Queries are the datasets' own (same distribution as the rows), 100 or 200 of them (20 for the
sequential scan and the b-tree). HNSW ran with
m = 16; VectorChord from an unreleased commit; nobody's index was tuned by its authors. Build
times are single runs and moved the most (proven's 1M build took 41, 42, 49, 66, 102 and 117 s). A competitor's engineer would want a quiet
Linux machine with memory to spare, more queries, their own settings, and `STORAGE PLAIN`; so do
we. The comparisons most likely to survive that are the ones with the largest gaps: exact search
against the sequential scan, and filtered search.

## Reproducing

```bash
uv sync && uv pip install faiss-cpu hnswlib h5py pgvector
lab/vec/fetch.sh https://assets.zilliz.com/benchmark/cohere_medium_1m/shuffle_train.parquet data/vec/raw/cohere_medium_1m/shuffle_train.parquet
python -I lab/vec/prepare.py cohere_medium_1m --out cohere-1m     # flat files and exact ground truth
git clone https://github.com/devanshuDesai/proven ../proven && (cd ../proven && cargo test --release)   # the kernel against brute force
lab/vec/pg.sh init && lab/vec/pg.sh start                         # a release Postgres 18 on port 28900
git clone https://github.com/devanshuDesai/pg_proven ../pg_proven
(cd ../pg_proven && cargo pgrx install --release --pg-config <pg_config>)
lab/vec/pg.sh psql -f ../pg_proven/sql/check.sql                  # index scans against sequential scans
python -I lab/vec/pgbench.py load cohere-1m
python -I lab/vec/pgbench.py run cohere-1m proven hnsw vchordrq seqscan
```
