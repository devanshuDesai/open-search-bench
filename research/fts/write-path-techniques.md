# Write path for a BM25 index inside Postgres: cheap fold-ins, a shared pending tail, bounded segments

Researched 2026-12-12 from first-party sources only. These are papers (SIGMOD, PVLDB/VLDB, ICDE,
SIGIR, CIKM, TODS, SPAA, SOSP, EuroSys, USENIX ATC, FAST, PPoPP, ICDCS, arXiv), official
documentation, and source code (PostgreSQL, SQLite, Lucene, Solr, Vespa, ParadeDB pg_search,
differential dataflow). Blog posts served only as pointers to the documents they cite. Every claim
links to the source that owns it; link labels are defined in [Sources](#5-sources). Figures we
derived ourselves are marked **(estimate, ours)**. Ideas that combine sources in a way none of them
does are marked **new combination (ours)**.

**Could not be read in full:** Lester, Moffat and Zobel's TODS 2008 paper [lmz-tods] is
paywalled. Its partition rule comes from §5 of the paper as quoted verbatim in [berberich-atir].
Its fixed-partition-count cost comes from the cost table in [margaritis-tweb]. Both attribute the
results to [lmz-tods].

Shorthand used below:

- **W1**: readers pay O(new rows since their last look), or the cost is paid once for all backends.
- **W2**: fold-ins are cheap and predictable for the inserting transaction; no multi-second spikes.
- **W3**: the segment count stays bounded, with no worker and no stalls.
- **Fit** lines check five constraints: the process model (one process per connection), exact
  results, WAL and physical replicas, no custom worker, and no `shared_preload_libraries`.

---

## 1. The problem, in a paragraph

An inverted index that scores BM25 lives inside a relational database as an index access method.
The database runs one OS process per connection and gives extensions no shared heap beyond what
it provides itself. Durable state must be WAL-logged pages, so that crash recovery and physical
replicas reproduce it; replicas replay pages and cannot write.

The index is a set of immutable, LSM-like segments plus an append-only pending list of raw
document text. Every query must return exact BM25 over every visible row: pending rows match and
score, and the corpus statistics (row count, average length, document frequency) include them.
Visibility is decided at the table.

Today each reading process re-tokenizes and re-indexes the pending list privately whenever it has
grown. The writer whose insert crosses a size threshold analyzes the whole list and writes it as a
new segment, inside its own transaction. Only vacuum merges segments.

So readers pay O(pending) per query in every process, and one unlucky writer pays seconds.
Lowering the threshold relieves readers but multiplies segments, and more segments slow every
query. The goal is three things at once:

- readers pay only for rows new since they last looked, or pay once for all processes;
- writers pay a small, predictable amount;
- the segment count stays bounded.

All three must hold without a dedicated background process, without preloaded libraries, and
without giving up exactness or replication.

**Measured on pg_bitbm25.** The run used 8 writers at 1,600 rows/s, 8 readers, 500k rows and 10
cores.

- Searches run 3.4–5.2× slower than with no inserts, and p99 is 7–28 ms against 0.45 ms. Most
  reader CPU goes to the per-query pending build.
- Flushing inserts take 0.1–15 s, and analysis is about 85% of flush CPU.
- A 512 KB threshold cuts the slowdown to 3.4× but leaves 73 mean and 165 max segments.
- 15 segments run at 0.74× the throughput of 3.

---

## 2. Techniques found

### 2.1 Postgres's own mechanisms

**T1. GIN fastupdate: extract keys at insert, clean up in bulk.** [pg-ginfast], [pg-gin-docs]. W1, W2.

- **How.**
  - The pending list stores keys already produced by the operator class:
    `ginHeapTupleFastCollect` calls `ginExtractEntries` and writes one tuple per key with its heap
    TID. Cleanup never re-runs extraction.
  - Cleanup triggers when pending pages × page free space exceed `gin_pending_list_limit`
    (default 4 MB).
  - A non-forced cleanup takes the metapage with `ConditionalLockPage`, so a concurrent inserter
    skips rather than waits.
  - Cleanup remembers the tail it started from (`blknoFinish`), so it never chases new inserts.
  - It moves rows in work_mem-sized batches at whole-row page boundaries, then deletes the
    processed pages (`shiftList`). A crash midway only re-posts entries, which GIN tolerates.
  - Cleanup also runs from VACUUM, from ANALYZE in an autovacuum worker, and from
    `gin_clean_pending_list()`.
- **Fit.** Entirely native: WAL-logged pages, no worker, no preload, replicas replay it.
- **Gain and evidence.**
  - The docs warn that the update that makes the list too large pays an immediate cleanup, and
    that a large list slows searches significantly [pg-gin-docs].
  - The spike is an old complaint. Tom Lane (2011) and Jeff Janes (2015) advised turning
    fastupdate off because of latency spikes [hackers-lane-2011], [hackers-janes-2015].
  - Jesper Krogh proposed batching per transaction [hackers-krogh-2014]. Andres Freund replied that
    with a shared list some backend always pays [hackers-freund-2014].
  - The limit became settable in 9.5 and `gin_clean_pending_list` arrived in 9.6
    [pg-commit-gcpl], [pg-gin-docs].
- **Risk.** GIN's crash argument relies on duplicate keys being harmless. A BM25 segment would
  double-count them, so the resume rule has to be rebuilt (Design 2).

**T2. BRIN autosummarize and the autovacuum work-item queue.** [pg-brin-c], [pg-autovacuum-h],
[pg-autovacuum-c], [hackers-herrera-2024]. W3.

- **How.** When a BRIN insert lands in the first block of a new range, `brininsert` calls
  `AutoVacuumRequestWork(AVW_BRINSummarizeRange, ...)`. An autovacuum worker summarizes the range
  later.
- **Fit.** This is exactly the hook an access method would want, but an extension can't use it:
  - the work-item enum has one member;
  - Álvaro Herrera (2024) said new item types need core changes;
  - the queue has a fixed number of slots and drops requests when full.

**T3. Index AM callbacks that run off the row.** [pg-indexam]. W2, W3.

- **How.**
  - `aminsertcleanup` (PG17, optional, used only by BRIN) runs after a statement's last insert and
    can finish per-statement state kept in `ii_AmCache`.
  - `amvacuumcleanup` also runs at the end of ANALYZE, with `info->analyze_only` set. The docs
    advise doing only post-insert cleanup in that call, and only in an autovacuum worker. GIN
    flushes its pending list there.
- **Fit.** Native, with no worker and no preload.
- **Risk.** A statement boundary is not a durability boundary. Anything buffered until
  `aminsertcleanup` is lost if some `index_insert` caller doesn't pair it with the cleanup. Use the
  hook to schedule work, never to hold index entries.

**T4. Insert-triggered autovacuum and analyze thresholds.** [pg-routine-vacuum],
[pg-commit-insert-av]. W2, W3.

- **How.**
  - Since PG13, autovacuum also vacuums tables that only receive inserts. The trigger is
    `autovacuum_vacuum_insert_threshold` (1000) plus `autovacuum_vacuum_insert_scale_factor`
    (0.2) × reltuples, now scaled by the table's unfrozen fraction.
  - Analyze runs after 50 + 10% of reltuples rows change.
  - Both are per-table reloptions. The launcher starts a worker in each database about once per
    `autovacuum_naptime` (default 1 min).
- **Gain.** At 500k rows and 1,600 rows/s, ANALYZE would come about every 31 s and an
  insert-triggered VACUUM at most every 63 s. Both are rounded up to naptime granularity, so
  about 50k–100k rows would build up between runs **(estimate, ours)**.
- **Risk.** Autovacuum can be off, starved (`autovacuum_max_workers`), or cancelled by lock
  conflicts. It can be the main payer, never the only one.

**T5. DSM registry, DSA and dshash.** [pg-dsm-registry], [pg-commit-8b2bcf3], [pg-commit-fe07100],
[pg-commit-abb0b4f], [pg-dsa], [pg-dsm-c]. W1.

- **How.**
  - **PG17 registry.** PG17 added `GetNamedDSMSegment`. Any backend, with no preload, finds or
    creates a named DSM segment and runs an init callback once. The registry itself lives in core
    shared memory [pg-commit-8b2bcf3]. Core's autoprewarm now uses it [pg-commit-abb0b4f].
  - **PG19 helpers.** The master branch (2025-07-02, so PG19) adds `GetNamedDSA` and
    `GetNamedDSHash` [pg-commit-fe07100]. On 17 and 18 the same thing is built by storing a DSA
    handle and a dshash handle in a named segment. Registry entries can't be removed.
  - **DSA.** A DSA area is a shared heap over DSM segments.
    - A `dsa_pointer` is a segment number plus an offset, so it is valid in every attached
      backend.
    - The area grows by adding segments, doubling the segment size every two segments, up to 1024
      segments.
    - `dsa_set_size_limit` caps its size [pg-dsa].
  - **Slot limit.** `dsm.c` caps the cluster at 64 + 5 × MaxBackends DSM segments [pg-dsm-c].
- **Fit.**
  - No preload and no worker.
  - Not WAL-logged. A crash-restart reinitializes shared memory, so only rebuildable, derived
    state can live there [pg-dsm-c].
  - One DSA area per extension uses few segment slots.
  - Assumption to verify: named DSM works on hot standbys. Nothing read here forbids it.
- **Risk.**
  - One DSM segment per cache entry would exhaust the slots. That is ParadeDB's stated reason for
    static memory (T13).
  - Entries for dropped indexes must be evicted lazily.

**T6. Generic WAL limits, custom resource managers, deferred page recycling.** [pg-generic-wal],
[pg-custom-rmgr], [pg-nbtree-readme]. W3.

- **Generic WAL** [pg-generic-wal].
  - One record covers at most `MAX_GENERIC_XLOG_PAGES` buffers.
  - A buffer registered without `GENERIC_XLOG_FULL_IMAGE` is logged as a byte-by-byte delta.
  - There is no critical section until `GenericXLogFinish`, so memory allocation and ERROR are
    safe while a record is being built.
- **Custom resource managers.** These would allow compact, logical WAL records for pending
  appends. But the module must be in `shared_preload_libraries`, and must stay there while any
  such record exists [pg-custom-rmgr]. That rules them out.
- **nbtree recycling.** nbtree separates page deletion from page recycling. A deleted page is
  stamped with the next XID, and VACUUM puts it in the free space map only once that XID is
  visible to everyone. The README calls this Lanin and Shasha's "drain technique"
  [pg-nbtree-readme].
- **Fit.** The nbtree rule lets a merge retire segment pages while queries on an older manifest
  keep reading them.

### 2.2 Inverted indexes embedded in a host database with no background thread

**T7. SQLite FTS5: write-paced automerge with persistent merge state, plus a crisis bound.**
[fts5-docs], [fts5-index-c]. W2, W3.

- **How.**
  - **Storage.** FTS5 stores its index as b-trees ("segments") inside the host database. Each
    transaction collects terms in an in-memory hash and writes a new level-0 segment at commit, or
    earlier if the hash outgrows its limit.
  - **Merging by writers.** There is no merge thread. With `automerge` = M (default 4, max 64), M
    segments at one level get merged, and the docs say most of that work is done during later
    INSERT, UPDATE and DELETE statements.
  - **Pacing.** In `fts5IndexAutomerge`, every write advances a counter (`nWriteCounter`). Each
    time the counter crosses a work quantum, the writer does `FTS5_WORK_UNIT` (64) leaf pages ×
    the number of levels of merge work. A half-done merge's state is stored in the database and
    resumes in later transactions and connections.
  - **`crisismerge`** = C (default 16) merges a level outright once it holds C segments; the docs
    warn this can take a long time.
  - **Other commands.** `merge=N` runs a bounded, resumable N-page step on request, and
    `deletemerge` triggers on a tombstone fraction.
- **Fit.** This is our constraint set: host-database pages, many connections, no background
  thread, crash safety from the host journal. Merges only reorganize entries, so exactness is
  unaffected.
- **Gain.** Not quantified in the docs.
- **Risk.**
  - Level-0 segments per transaction assume batched writes. Single-row OLTP would create one
    segment per row (see Rejected).
  - `crisismerge` brings the spike back as a last resort.

**T8. SQLite WAL auto-checkpoint.** [sqlite-wal]. W2 (cautionary).

- **How.** The thread whose COMMIT pushes the WAL past 1000 pages runs a checkpoint. A checkpoint
  then runs at each following commit until the WAL is small again.
- **Evidence.** The docs say this makes most commits fast and an occasional one much slower. They
  suggest a separate thread or process if that is unacceptable. It is the same spike, documented
  as a known trade-off.

### 2.3 Real-time inverted indexes

**T9. Earlybird: one writer, many readers, position-independent slice pools.** [earlybird]. W1.

- **How.**
  - One writer thread and many reader threads share the active in-memory segment.
  - **Postings.** Postings are 32-bit integers (a 24-bit doc id and an 8-bit position). They live
    in four pools with slice sizes 2^1, 2^4, 2^7 and 2^11. A term's list grows by linking a slice
    from the next pool, and slices come from blocks of 2^15 integers.
  - **Pointers.** A slice pointer is a 32-bit integer packing the pool (2 bits), the slice index
    and the offset. It is an index, not a machine address.
  - **No copying.** Nothing is copied or garbage-collected while the segment is active.
  - **Publication.** The writer increments a volatile `maxDoc` last. Readers read `maxDoc` first
    and look only at docs up to it. That ordering is the whole synchronization.
  - **Scale.** Segments hold 2^23 tweets, 12 per server; full segments are optimized separately.
- **Fit.**
  - Integer addressing maps directly onto `dsa_pointer` offsets or onto an mmapped file.
  - "One writer" is whoever holds an LWLock.
  - Readers need only an atomic load and a read barrier.
  - Exact, because readers see a consistent prefix.
- **Gain.** About 50 ms average query latency, with tweets searchable within about 10 s.
- **Risk.** Slices waste some space. A retired segment needs a reclamation rule (T11).

**T10. Lucene: private indexing buffers, NRT readers, merge-on-flush under a deadline.**
[lucene-iwc], [lucene-mp], [lucene-bbp]. W2, W3.

- **How.**
  - Each indexing thread writes to its own buffer, and the buffer is flushed as a segment without
    re-analysis. The RAM buffer defaults to 16 MB [lucene-iwc].
  - `MergePolicy.findFullFlushMerges` picks small merges to run synchronously when a commit or a
    reader refresh flushes [lucene-mp]. They are bounded by `setMaxFullFlushMergeWaitMillis`
    (default 500 ms) [lucene-iwc]. A merge that misses the deadline keeps going but is left out of
    that point-in-time view.
  - `ByteBlockPool` grows term slices in increasing sizes with forwarding addresses
    [lucene-bbp], the same idea as Earlybird.
- **Fit.** "Merge inline under a deadline, publish only if done" fits a writer-pays design.
- **Risk.** A deadline alone doesn't bound the segment count.

**T11. Vespa: memory index, disk-index fusion, generation-guarded reclamation.** [vespa-proton],
[vespa-genhandler]. W1.

- **How.**
  - proton keeps recent writes in a memory index and periodically fuses it into disk indexes
    [vespa-proton].
  - Readers take a generation guard. The single writer advances the generation, and storage
    retired at generation g is freed only once the oldest guarded generation is past g.
    `update_oldest_used_generation` is a writer-only call [vespa-genhandler].
- **Fit.** This is the reclamation half of a shared Earlybird-style tail. Readers publish their
  generation in shared memory; the writer frees a retired tail once no reader holds it.
- **Risk.** A slow reader pins memory.

**T12. Elasticsearch refresh, Tantivy log merging, Rockset.** [es-nrt], [tantivy-lmp],
[rockset-storage]. For contrast.

- **Elasticsearch.** Writes become searchable at refresh (1 s by default; 5 s on serverless), when
  the buffer turns into a segment. Unrefreshed rows are not searched at all [es-nrt].
- **Tantivy.** `LogMergePolicy` defaults: 8 segments per merge, `level_log_size` 0.75 and
  `min_layer_size` 10,000 [tantivy-lmp].
- **Rockset.** Rockset indexes documents into RocksDB and makes writes visible before compaction
  [rockset-storage].
- **Fit.** Refresh semantics break exactness over pending rows.

### 2.4 Postgres competitors

**T13. ParadeDB pg_search: shared cache of indexed pending ranges, layered background merges.**
[pdb-config], [pdb-writes], [pdb-arch], [pdb-mutcache], [pdb-pr-7716]. W1, W3.

- **How.**
  - **Mutable segments.** Each connection buffers ctids (`mutable_segment_rows`, default 1000) and
    writes them at commit to a linked list of blocks. Queries index those rows at read time
    [pdb-config], [pdb-arch].
  - **Shared cache** (PR #7716, merged 2026-11-30) [pdb-mutcache], [pdb-pr-7716]. It is enabled by
    `paradedb.enable_mutable_segment_cache`, sized by `mutable_segment_cache_size` (64 MB), and the
    size is set at server start.
    - It keeps immutable indexed ranges of those logs. A query reuses cached ranges and indexes
      only the missing ones.
    - One backend builds each missing range while others wait on a ConditionVariable, and dead
      builders are reaped by PID.
    - Each segment is capped at 8 chunks by merging the smallest adjacent pair.
    - Limits are 256 slots and 16 builds in flight.
    - Memory comes from a buddy slab allocator with clock-sweep eviction.
    - A superseded slot is freed when its reader count reaches zero. Readers fall back to private
      builds.
    - The code explains that static shared memory was chosen over DSM because of the
      64 + 5 × MaxBackends handle limit.
  - **Merges.** A background worker sweeps every second, `background_layer_sizes` (100 KB to
    10 GB) merge in dynamic background workers, and `layer_sizes` merge in the foreground with
    backpressure [pdb-writes].
- **Fit.**
  - Static shared memory needs `shared_preload_libraries`, and the merges need workers. Both
    violate our constraints.
  - The range cache itself is the closest shipping design to W1. A single DSA area (T5) removes
    the stated reason for static memory.
- **Gain.** ParadeDB's blog (a pointer only) claims 8× faster search under 1,000 updates/s. No
  primary measurement was found.

**T14. PlanetScale TIN: worker pool with an inline fallback.** [ps-ops]. W2, W3.

- **How.** Background maintenance draws on `max_worker_processes`. When the pool is exhausted,
  maintenance runs inline in the writing session. `maintenance_work_mem` bounds the folding of new
  writes, and replicas require `hot_standby_feedback`.
- **Fit.** It shows "inline as the safety valve". The primary path still uses workers.

### 2.5 Online index maintenance in IR

**T15. Merge schedules with proven bounds.** [buettcher-clarke-2005], [buettcher-2006],
[lmz-cikm], [lmz-tods], [margaritis-tweb], [berberich-atir], [tomasic-1994]. W3.

- **Three baselines** [buettcher-clarke-2005] (C postings, M memory):
  - Immediate Merge costs Θ(C²/M).
  - No Merge costs Θ(C) but leaves Θ(C/M) runs to read per query.
  - Logarithmic Merge costs Θ(C log(C/M)), and in their experiments built only 35% slower than No
    Merge (256 MB buffer).
- **Geometric partitioning with radix r** [lmz-tods] via [berberich-atir].
  - Partition j cycles through 0, r^(j−1), …, (r−1)·r^(j−1) bufferloads.
  - There are at most 1 + ⌈log_r(N/B)⌉ partitions, each posting is merged at most once per
    partition, and the total cost is O(N log(N/B)).
  - Fixing the number of partitions at p instead costs Θ(N·(N/M)^(1/p)); p = 2 is known as square
    root merge [margaritis-tweb].
- **Hybrid maintenance** keeps long lists in place and merges short ones, trading build time
  against query time [buettcher-2006].
- **Tomasic et al.** proposed a dual short/long list structure, the "too many fragments" origin of
  partitioned indexes [tomasic-1994].
- **Fit.** These are schedules, independent of who executes them.

### 2.6 LSM trees and deamortization

**T16. Deamortized COLA: bounded work per insert, shadow arrays.** [cola]. W2, W3.

- **How.**
  - The cache-oblivious lookahead array keeps level k at size 2^k. The deamortized version gives
    each level two arrays and labels levels safe or unsafe.
  - Each insert moves at most m elements, scanning unsafe levels from left to right.
  - **Bounds.** Lemma 21 shows m = 2k + 2 (for k levels) keeps two adjacent levels from both
    being unsafe, so no merge falls behind. Theorem 22 gives O(log N) worst-case block transfers
    per insert and O((log N)/B) amortized.
  - **Shadow arrays.** The version with lookahead pointers uses three arrays per level. A shadow
    array is built while queries use the visible ones, and it becomes visible only when complete
    (Lemma 23, Theorem 24).
  - Global rebuilding is deamortized with Overmars' technique [overmars-1983].
- **Fit.**
  - A shadow array is output pages that are written but not yet in the manifest; becoming visible
    is the manifest swap.
  - Work per insert can be counted in pages.
- **Risk.** The constant assumes owed work is always done. Work skipped under a conditional lock
  must be repaid.

**T17. The logarithmic method and worst-case dynamization.** [bentley-saxe], [overmars-1983]. W3.

- **How.** Bentley and Saxe turn a static structure into a dynamic one made of O(log N) static
  pieces. Overmars gives worst-case versions that build the next piece incrementally while
  queries use the old ones.
- **Fit.** This is the theory under T15 and T16.

**T18. bLSM spring-and-gear scheduling.** [blsm]. W2, W3.

- **How.** Merge progress at each level is paced by how full the level above it is, so writers
  slow smoothly instead of stalling (three levels).
- **Fit.** bLSM runs the merges in threads, but the pacing rule doesn't depend on who executes it.

**T19. Tail-latency-aware compaction.** [silk], [luo-carey-2019], [dostoevsky]. W2, W3.

- **SILK** puts flushes and L0→L1 compactions ahead of deeper compactions and preempts the deep
  ones. That cuts p99 by up to two orders of magnitude [silk].
- **Luo and Carey** show write stalls are inherent to some schedulers, and evaluate under a
  constant arrival rate rather than closed loops [luo-carey-2019].
- **Dostoevsky** gives the costs:
  - an update costs O(L/B) I/O with tiering and O(T·L/B) with leveling;
  - **lazy leveling** tiers every level but the largest (at most T−1 runs each) and levels the
    largest, for O((L+T)/B) [dostoevsky].
- **Fit.** The pending-to-segment step should outrank deep merges, because pending length drives
  reader cost.

**T20. Other LSM work, briefly.**

| Technique | Source | Idea | Use here |
|---|---|---|---|
| Stepped merge | [jagadish-1997] | Collect K runs per level, then merge them together (tiering's origin) | Tiered schedule for small segments |
| Monkey | [monkey] | Size Bloom filters per level; 50–80% lower lookup cost | Bloom filters skip without false negatives, so skipping stays exact |
| Accordion | [accordion] | Compact immutable in-memory segments before flushing; up to 48% higher write throughput | Merge in-memory tail chunks before writing a segment |
| TRIAD | [triad] | Keep hot keys in memory, defer L0 compaction, use the commit log as L0; up to 193% higher throughput | The WAL-logged pending list already acts as L0; don't copy it twice |
| FloDB | [flodb] | Two-level memory component drained by background threads | Pattern only (threads) |
| PebblesDB | [pebblesdb] | Guards fragment levels so data is rewritten less; 2.4–3× lower write amplification | Lower WAL per merge if segments are range-partitioned |
| REMIX | [remix] | A persisted sorted view across runs that inherits their immutability; a seek over 4 runs costs log2(4N) instead of 4·log2 N comparisons | Decouple the read view from the physical runs (Design 3) |
| LSbM | [lsbm] | Keep a compaction buffer so reads stay cache-friendly while compaction lags | Same decoupling, read side only |
| Bε-trees | [be-login], [brodal-fagerberg], [perconaft] | Buffer updates in internal nodes; queries apply pending ancestor messages on the way down | Reading a bounded buffer at query time is standard; ours is one global buffer |

**T21. Proportional backpressure and geometric repacking elsewhere.** [ch-max-delay],
[ch-parts-to], [git-repack], [git-maintenance], [git-gc]. W3.

- **ClickHouse** delays an INSERT once a partition passes `parts_to_delay_insert` active parts.
  The delay is max(`min_delay_to_insert_ms`, `max_delay_to_insert` × 1000 ×
  parts_over_threshold / allowed_parts_over_threshold), and inserts past
  `parts_to_throw_insert` are rejected [ch-max-delay], [ch-parts-to].
- **git** has three pieces [git-repack], [git-maintenance], [git-gc]:
  - `repack --geometric=<factor>` keeps each pack at least factor× larger than the next and rolls
    up only the smallest set that breaks this;
  - the incremental multi-pack-index chain merges the same way;
  - `gc --auto` runs inline from ordinary commands past `gc.auto` (6700 loose objects) or
    `gc.autoPackLimit` (50 packs).
- **Fit.** Bounds come from the write side, with backpressure that ramps rather than cliffs and
  no daemon.

### 2.7 Main/delta stores

**T22. SAP HANA / HYRISE staged deltas.** [krueger-2012], [sikka-2012]. W1, W2.

- **HYRISE.** A write-optimized delta (uncompressed, with an unsorted dictionary and a CSB+ tree)
  is merged into a read-optimized main with a sorted dictionary. The optimized merge ran 30×
  faster than the baseline [krueger-2012].
- **HANA** stages rows three times [sikka-2012]:
  - an L1 row delta (10k–100k rows);
  - an L2 column delta (up to 10M rows, unsorted dictionary, secondary index);
  - the sorted main.
- **Fit.** The staging maps onto ours: raw pending rows are L1, a pre-analyzed inverted shared tail
  is L2, and segments are the main. HANA merges in the background; the lesson here is the shape.

**T23. C-Store, positional delta trees, differential files.** [cstore], [pdt], [severance-lohman].
W1.

- **C-Store** pairs a write store with a read store and moves tuples between them in the
  background. The write store was not evaluated in the paper [cstore].
- **Positional delta trees** keep updates as positional deltas merged during scans. They were at
  least 3× faster than value-based delta merging [pdt].
- **Differential files** (Severance and Lohman, 1976) put a Bloom-style filter in front of the
  differential file so most reads skip it. With no false negatives, skipping stays exact
  [severance-lohman].
- **Fit.** The differential-file filter maps onto a per-page term filter on pending pages.

**T24. Oracle In-Memory, SQL Server columnstore, HyPer Data Blocks.** [oracle-im], [larson-2015],
[datablocks].

- **Oracle** logs DML in a transaction journal of rowids and SCNs. Background processes repopulate
  in-memory units, trickling every 2 minutes [oracle-im].
- **SQL Server** [larson-2015]:
  - delta rowgroups are B-trees included in every scan;
  - compressed rowgroups hold up to 1,048,576 rows;
  - a background tuple mover runs about every 5 minutes;
  - bulk loads of 102,400 rows or more skip the delta store.
- **Data Blocks** freezes 2^16-record blocks with lightweight compression [datablocks].
- **Fit.** All three rely on background processes. The transferable idea is SQL Server's bulk
  bypass, which here is rejected for now (§4).

### 2.8 Incremental view maintenance and streaming

**T25. Shared arrangements with fueled merging.** [mcsherry-sa], [dd-spine]. W1, W2, W3.

- **How.**
  - An arrangement is a trace: an append-only list of immutable indexed batches, shared by every
    dataflow that needs the same index. Each handle carries a frontier, so a reader sees a
    consistent prefix.
  - Merging keeps logarithmically many batches. The work is amortized so no batch causes a spike:
    each new batch pays work proportional to its size into every unfinished merge. A larger
    constant favors throughput, a smaller one latency [mcsherry-sa].
  - In the code, each new record brings 8 units of fuel, scaled by effort and level, and the fuel
    is applied to each merge separately (`spine_fueled.rs`) [dd-spine].
- **Gain** [mcsherry-sa]:
  - shared memory stayed under 40 GB against 60–120 GB unshared;
  - updates ran about 2× faster;
  - new queries installed in milliseconds instead of 1–2 s.
- **Fit.** The structure is ours: fuel is pages of merge work per inserted byte, and the frontier
  is the pending-sequence cut.

**T26. DBSP / Feldera.** [dbsp].

- **How.** Incremental view maintenance with integrated state. Feldera's implementation merges its
  spine in background threads.
- **Fit.** Pattern only.

### 2.9 Sharing across processes

**T27. Position-independent structures and snapshots.** [earlybird], [pg-dsa], [ctrie],
[bagwell-hamt]. W1.

- **Integer pointers.** DSA pointers and Earlybird slice pointers are both (segment, offset)
  integers.
- **Persistent tries.** Hash array mapped tries give cheap persistent versions by copying paths
  [bagwell-hamt]. Ctrie adds lock-free O(1) snapshots with generation-stamped nodes and a
  generation compare-and-swap [ctrie].
- **Fit.** The pending tail is append-only with one writer at a time, so an Earlybird high-water
  mark already gives snapshots, with no path copying and no CAS. Tries would matter only for
  in-place deletes.

**T28. Derived caches keyed by their inputs.** [build-systems].

- **How.** Constructive traces store build results keyed by hashes of their inputs, and share them
  across clients. A client reuses a result without rebuilding it ("cloud builds").
- **Fit.** Name every derived artifact (a merged read view, a shared tail chunk) by the immutable
  inputs it covers: segment ids, pending range, format version. Then validity is a key match, and
  no invalidation protocol is needed.

### 2.10 Analysis at insert time

**T29. Store analyzed terms, not text.** [pg-ginfast], [solr-preanalyzed], [lucene-indexreader].
W1, W2.

- **Prior art.**
  - GIN's pending list holds extracted keys (T1).
  - Solr's `PreAnalyzedField` indexes a serialized token stream with no analysis at index time.
    The JSON carries a version `v` plus, per token, the term `t`, offsets `s`/`e`, position
    increment `i`, payload `p`, type `y` and flags `f`. The query analyzer is configured
    separately [solr-preanalyzed].
  - Lucene's `docFreq` and the other term statistics count deleted documents until they are merged
    away [lucene-indexreader]. Mainstream BM25 statistics are over index entries, not live rows,
    which matches pg_bitbm25's choice.
- **Exactness.** Store term bytes, not hashes. With 64-bit hashes, the chance that any two of V
  distinct terms collide is about V²/2^65, or 2.7 × 10⁻⁶ for V = 10⁷ **(estimate, ours)**. That
  is small, but a collision would silently merge two posting lists and change scores.
- **Consistency.** Segments already bake in the analyzer. Pre-analyzed pending records add no new
  hazard if they carry the same analyzer version.
- **WAL.** A record holds the sorted, front-coded unique terms with their term frequencies, plus
  the document length. Positions, which are on the roadmap, add about one varint per token. The
  size relative to raw text has to be measured.

---

## 3. Synthesis: candidate designs, ranked

**The lever.** Analysis is about 85% of flush CPU, and every reader repeats it for the same pending
rows. If each row is analyzed once and the pending tail is indexed once, reading the tail becomes
cheap, and a larger tail becomes affordable.

That reverses the measured trade-off. Today a smaller threshold means faster reads but more
segments. With a cheap tail, the threshold can go up and segments get made less often.

- **Design 1** makes the tail cheap.
- **Design 2** makes the fold-in cheap and bounds the segment count.
- **Design 3** decouples the number of segments a query reads from the number on disk.

The designs stack. They are ranked by value per unit of risk.

| | W1 readers | W2 inserter | W3 segments | New WAL-logged state | Shared memory | Standbys benefit |
|---|---|---|---|---|---|---|
| Design 1 | fixes | removes ~85% of flush CPU | enables a larger threshold | new pending-record format | optional (stage 1b) | yes |
| Design 2 | helps (shorter tail) | fixes | fixes | merge task and recycle list in the metapage | no | via smaller pending |
| Design 3 | helps (fewer runs per query) | none | fixes the read side | none | no | yes, built locally |

### Design 1 (rank 1): analyze once at insert; index the tail once for all backends

**Pieces**

1. **Pre-analyzed pending records.** *From [pg-ginfast]* (extract at insert) *and
   [solr-preanalyzed]* (a versioned token-stream record).
   - The inserter tokenizes its own row. It appends `{ctid, doclen, sorted unique (term bytes, tf)}`
     instead of raw text; positions come later.
   - The records hold exact bytes (T29), and the analyzer version lives in the metapage.
2. **Stage 1a: per-backend incremental delta over pre-analyzed records.** *New combination
   (ours)* of the existing reuse mode (base plus delta) with T29.
   - Each backend pays O(records new since its last look) and does no tokenization at all.
   - It needs no shared memory, works on every supported Postgres version, and works on standbys.
3. **Stage 1b: one shared tail per index in a single DSA area.**
   - *From [pdb-mutcache]* comes the idea of a shared, single-flight build of the pending tail.
   - *From [pg-dsm-registry], [pg-commit-fe07100], [pg-dsa]* comes the substrate: the registry
     plus one DSA area plus a dshash keyed by (database, relfilenumber).
   - *New combination (ours)*: this removes ParadeDB's preload requirement, because one area uses
     few DSM slots.
4. **Earlybird-style appendable tail chunks.** *From [earlybird]*, with the generation rule *from
   [vespa-genhandler]*. *New combination (ours)* in place of ParadeDB's immutable ranges plus
   coalescing.
   - **Layout.** Each pending chunk (Design 2 seals chunks every C bytes) has one shared,
     appendable inverted structure:
     - integer slice pointers inside the DSA;
     - a dshash term dictionary;
     - a doc-length array with prefix sums;
     - a published high-water mark `hw` (pending sequence number), read with an atomic load and a
       read barrier.
   - **Extending.** The backend that needs rows past `hw` and gets the chunk's LWLock appends
     records [hw, tail) in pending order and publishes `hw` last. Others wait on a
     ConditionVariable, or build privately if waiting would cost more.
   - **Who extends.** Inserters may extend eagerly under a conditional lock (*GIN's skip-don't-wait,
     [pg-ginfast]*), so readers on the primary rarely extend. On standbys, readers extend lazily
     from replayed pages.
   - **Cost.** Extending costs exactly O(new rows), and there is no in-memory merging.
   - **Reclamation.** Each reader stores the chunk generation it uses in a per-backend slot. A
     sealed chunk's structure is freed once its rows are in a published segment and no slot holds
     its generation.
5. **Exact statistics at any cut.** *New combination (ours).*
   - Doc ids within a tail chunk follow pending order. So for a reader whose cut is T ≤ hw, N and
     Σdoclen come from the prefix sums at T.
   - df(t) at T counts t's postings with doc ≤ T, which the reader finds while walking the list it
     scores anyway.
   - A shared tail that has run ahead of a reader therefore never changes that reader's
     statistics.
   - Simply extending the cut to `hw` would also be defensible. Entries appended after the reader's
     snapshot belong to transactions it can't see, so only statistics would move, as they already
     do between snapshot and tail read today. The prefix cut avoids relying on that argument.
6. **Raise the flush threshold.** *Ours, from the reversed trade-off.* Once pending rows cost
   little to read, size the threshold by the shared-area budget instead of reader pain.

**What it fixes**

- **W1 directly.**
- **Most of W2's CPU.** The flush no longer analyzes. With 1b it serializes an already-inverted
  chunk instead of building one, as Lucene flushes its per-thread buffers without re-analysis
  [lucene-iwc].
- **W3 indirectly**, through fewer, larger flushes.

Rough size of the win **(estimate, ours)**:

- A 3.4–5.2× slowdown means the pending work per query is 2.4–4.2× the base query.
- If reader builds are dominated by tokenization the way flushes are, stage 1a alone leaves about
  0.4–0.6×, so a slowdown of roughly 1.4–1.6×.
- Stage 1b then removes the per-backend duplication. Per-query work becomes proportional to rows
  that arrived since anyone last extended.

**Costs**

- **Insert.** One row's analysis per insert. The work moves rather than grows: flushes and readers
  stop doing it.
- **WAL.** The record size against raw text is unknown, and positions will grow it.
- **Memory.** A shared area capped with `dsa_set_size_limit`, while per-backend memory drops.
- **Code.** Shared-memory code with a fallback on every path. If the area is full, a build errors,
  or attach fails, the reader builds privately, so results stay exact. After a crash-restart, the
  tail is rebuilt from WAL-logged pages.

**On-disk and WAL changes**

- A new pending-record format and an analyzer version in the metapage. Upgrade by draining the old
  pending list once, or by REINDEX.
- The shared tail is derived and never WAL-logged.

**Riskiest assumption to test first**

1. That reader build time is dominated by tokenization rather than sort and hash.
2. That pre-analyzed records are not much larger than raw text in WAL.

Both are cheap to test:

- Profile the existing `Builder` with pre-tokenized input.
- Serialize the benchmark's pending rows in both formats and compare bytes, with and without
  positions.

For 1b, the next risk is convoys: 8 readers waiting on one extender. Compare ConditionVariable
waits against the private fallback under the 8×8 benchmark.

### Design 2 (rank 2): pay-as-you-go fold-in, credit-paced and resumable, autovacuum first

**Pieces**

1. **Work credits.** *From [fts5-index-c]* (the write counter and work units) *and [dd-spine]*
   (fuel per record).
   - Each insert adds bytes × α to a debt counter kept next to the pending tail in the metapage.
   - Choose α ≥ 2 × (levels + 1), following *[cola]*: 2k + 2 moves per insert keep k levels from
     falling behind.
2. **Bounded, resumable steps with shadow output.** *From [cola]* (shadow arrays) *and
   [fts5-docs]* (`merge=N` steps, merge state persisted across transactions).
   - A step writes at most P pages of the current task's output: either a sealed pending chunk
     becoming a segment, or a merge. It then records a cursor.
   - Output pages are not in the manifest until the final step swaps the manifest and advances the
     pending head, in one Generic WAL record. Readers keep using the inputs until then.
3. **Who pays.** *New combination (ours)* of [pg-indexam], [pg-routine-vacuum] and [pg-ginfast].
   - **Autovacuum first.** `amvacuumcleanup` pays all outstanding debt, both in VACUUM and in
     ANALYZE run by an autovacuum worker, calling `vacuum_delay_point` between steps.
   - **Inserters between autovacuum runs.** An inserter whose share of the debt crosses a quantum
     takes the fold-in lock conditionally and does one step, or skips.
   - **Per statement.** `aminsertcleanup` runs the step once per statement instead of once per
     row. It only schedules work and never holds entries (T3).
4. **Crisis bound.** *From [fts5-docs]* (crisismerge), *[ch-max-delay]* (a delay proportional to
   the overshoot) and *[ps-ops]* (an inline fallback).
   - If the debt or the pending size passes a hard cap, say 4× normal, inserters wait for the lock
     instead of skipping. The wait grows with the overshoot.
   - Growth is never silent and never unbounded.
5. **Schedule.** *From [jagadish-1997] and [fts5-docs]* (tiering with T = 4, automerge's default),
   *[dostoevsky]* (lazy leveling) *and [lmz-tods]* (geometric bound).
   - Tier the small levels and level the largest.
   - Segments ≤ (T−1)·(L−1) + 1 + tasks in progress, with L = ⌈log_T(N/C)⌉.
6. **Flush before deep merges.** *From [silk]*. Pending length drives reader cost and shared
   memory, so flush steps come first.
7. **Deferred recycling.** *From [pg-nbtree-readme]* (the drain technique).
   - Pages of replaced segments and of flushed pending chunks are stamped with the next XID.
     VACUUM recycles them only once that XID is visible to everyone.
   - Queries on older manifests stay valid on the primary.
   - On standbys, `hot_standby_feedback` governs conflicts as today.

**Crash and abort**

- **Order of writes.** Output pages go out as full-page images. The cursor advances in the
  metapage only after them. After a crash, pages past the cursor are rewritten when the step
  resumes from the cursor: same block numbers, deterministic bytes from immutable inputs.
- **No duplicates.** Duplicate postings never reach a published segment, because publication is
  one manifest swap.
- **Aborts.** Page writes survive the inserting transaction's abort, as GIN's cleanup does. That is
  fine, because fold-in only reorganizes entries that already exist.

**Size of the bound and the work** **(estimate, ours)**

- Assume C = 1 MB chunks, T = 4, and about 125 MB of pending-equivalent input for 500k rows. Then
  L ≈ 4, which gives at most about 10 segments plus tasks in progress, against 165 max measured at
  512 KB.
- Tiering writes each byte about once per level [dostoevsky]. With α ≈ 8, 1,600 rows/s of about
  250 B each produces about 3.2 MB/s of merge output.
- With 64-page (512 KB) steps, that is about 6 steps/s, or one step per roughly 270 inserts. A step
  is a few milliseconds of encoding plus WAL, so an insert pays nothing or a few milliseconds, and
  never seconds.
- 10 segments is still above the 3 that ran fastest, which is why Design 3 exists.

**What it fixes**

- **W2.** There is no multi-second flush. The worst case is one step, or a crisis wait sized by the
  overshoot.
- **W3.** The segment count is bounded independently of vacuum cadence.

**Costs**

- More WAL from more frequent merges. Each byte is rewritten about L times, where vacuum today
  merges rarely.
- More frequent segment replacement, and with it more standby conflicts, unless recycling is
  deferred as above.
- The complexity of resumable tasks.

**On-disk and WAL changes**

- The metapage gains:
  - the debt counter;
  - a task descriptor (inputs, output block list, cursor);
  - a recycle list with XIDs.
- The segment format is unchanged.
- The manifest swap must fit in one Generic WAL record, as today.

**Riskiest assumption to test first**

That segment encoding can be streamed page by page and resumed from a cursor using only Generic
WAL's few buffers per record, without holding the whole output in memory.

The test:

- Build one sealed chunk as N resumable steps.
- `kill -9` the server between random steps in a loop.
- Check that the published segment is byte-identical to an uninterrupted build.

The second risk is contention: the debt counter must not turn the metapage into a worse hot spot
than the pending append already makes it. Update both in the same record.

### Design 3 (rank 3): a derived, consolidated read view (tier on disk, level in the cache)

**Pieces**

1. **A derived merged cache file.** *From [lsbm]* (a buffer that keeps reads fast while compaction
   lags), *[remix]* (a persisted sorted view that inherits its runs' immutability), *[pdb-mutcache]*
   (coalescing adjacent ranges) *and [build-systems]* (keying by inputs).
   - When a reader sees more than k segments, one backend merges the smallest segments' cache
     files into a derived file. The file is named by the segment ids it covers.
   - Readers whose manifest contains all of those ids read the derived file instead.
   - Nothing is WAL-logged; each standby builds its own.
2. **Lazy leveling across layers.** *New combination (ours)*, after *[dostoevsky]*.
   - On disk, segments tier (cheap WAL, Design 2).
   - In the derived view, they level (few runs per query).
3. **Precomputed merge.** *New combination (ours).* If a cache file's layout is the segment payload,
   the next on-disk merge of the same inputs can WAL-log the derived file's bytes page by page.
   Design 2's merge steps then become plain copy steps.

**What it fixes**

- **The query-time segment count.** The measured 0.74× at 15 segments against 3 is recovered
  without extra WAL.
- **Cheaper on-disk merges.**

**Costs**

- Local disk for duplicated data.
- Merge CPU on every node, the primary and each standby.
- Garbage collection of files no manifest references. Unlink-while-mapped already handles this for
  segment cache files.

**On-disk and WAL changes**

- None in WAL.
- Derived files carry a header with the covered ids, format version and checksum, and are rebuilt
  if torn after an OS crash.

**Riskiest assumption to test first**

That scoring over a merged run is identical to scoring over its inputs. The statistics are sums
and will agree, but tie-break order and any per-segment block-max metadata must match too. Test it
with a property test: random segment sets, comparing top-k lists and scores exactly.

### How they fit together

**Design 1 plus Design 2 is the core recommendation.**

- Design 1 removes the duplicated analysis that dominates both read and flush cost.
- Design 2 turns what's left of the flush, and all merging, into small, paced, resumable steps.
  Autovacuum pays first, inserters cover the gap, and a crisis wait bounds the worst case.

**Design 3 is optional.** Add it if the bounded on-disk segment count still costs too much at
query time.

Nothing in the three needs a custom worker or preload. All new durable state is WAL-logged pages,
and all shared state is derived from them.

---

## 4. Rejected ideas

- **A custom background worker** (ParadeDB [pdb-writes], the TIN pool [ps-ops], Oracle trickle
  repopulation [oracle-im], SQL Server's tuple mover [larson-2015], background threads in
  [blsm], [flodb], [pebblesdb], [dbsp]). Excluded by preference, and it competes for
  `max_worker_processes`.
- **`AutoVacuumRequestWork`.** Only `AVW_BRINSummarizeRange` exists, a new type needs a core patch
  [hackers-herrera-2024], and the queue is fixed-size and lossy [pg-autovacuum-c].
- **Static shared memory, as ParadeDB uses** [pdb-mutcache]. It needs `shared_preload_libraries`.
- **One DSM segment per cached range.** The cluster cap is 64 + 5 × MaxBackends segments
  [pg-dsm-c]. Use one DSA area.
- **A custom WAL resource manager for compact pending records.** It needs preload, and must stay
  loaded while any record exists [pg-custom-rmgr].
- **64-bit term hashes in pending records.** A collision silently changes scores (T29).
- **Flushing at commit** [hackers-krogh-2014]. The shared list still makes someone pay
  [hackers-freund-2014], and a transaction must see its own earlier inserts.
- **FTS5-style per-transaction level-0 segments** [fts5-docs]. At single-row OLTP rates that is one
  segment per row; the pending list exists to batch across transactions.
- **`fastupdate=off`-style direct posting updates** [hackers-lane-2011], [hackers-janes-2015]. They
  cost a page write and WAL per term per row, and in-place posting lists contradict immutable
  segments.
- **Refresh-interval visibility** ([es-nrt], [tantivy-lmp]). Rows since the last refresh would be
  missing from results and statistics.
- **Approximate statistics or signature files.** Not exact BM25. Bloom filters used only to skip
  are fine, since they have no false negatives [severance-lohman], [monkey].
- **Double-buffered (left-right) copies of the shared tail.** Twice the memory, for a structure
  Earlybird shows can be read while it is appended to [earlybird].
- **Persistent HAMT or Ctrie dictionaries in DSA** [bagwell-hamt], [ctrie]. They bring snapshot
  machinery that an append-only, single-writer tail doesn't need.
- **SQL Server-style bulk bypass held in `aminsertcleanup` buffers** [larson-2015], [pg-indexam].
  Entries would be lost if any `index_insert` path skipped the cleanup. Reconsider only after
  auditing every caller.
- **Unbounded inline merges.** Lucene's `SerialMergeScheduler` doesn't honor the full-flush merge
  deadline [lucene-iwc], which brings back multi-second spikes.

---

## 5. Sources

PostgreSQL (docs, source, commits, mailing lists):

[pg-ginfast]: https://raw.githubusercontent.com/postgres/postgres/master/src/backend/access/gin/ginfast.c
[pg-gin-docs]: https://www.postgresql.org/docs/current/gin.html
[pg-indexam]: https://www.postgresql.org/docs/current/index-functions.html
[pg-routine-vacuum]: https://www.postgresql.org/docs/current/routine-vacuuming.html
[pg-commit-insert-av]: https://www.postgresql.org/message-id/E1jI4q4-0005aq-U3%40gemulon.postgresql.org
[pg-commit-gcpl]: https://www.postgresql.org/message-id/E1aOdiw-0001lC-Dt%40gemulon.postgresql.org
[pg-brin-c]: https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin.c
[pg-autovacuum-h]: https://doxygen.postgresql.org/autovacuum_8h_source.html
[pg-autovacuum-c]: https://github.com/postgres/postgres/blob/master/src/backend/postmaster/autovacuum.c
[pg-dsm-registry]: https://doxygen.postgresql.org/dsm__registry_8c_source.html
[pg-commit-8b2bcf3]: https://github.com/postgres/postgres/commit/8b2bcf3
[pg-commit-fe07100]: https://github.com/postgres/postgres/commit/fe07100
[pg-commit-abb0b4f]: https://github.com/postgres/postgres/commit/abb0b4fc
[pg-dsa]: https://raw.githubusercontent.com/postgres/postgres/master/src/backend/utils/mmgr/dsa.c
[pg-dsm-c]: https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/dsm.c
[pg-generic-wal]: https://www.postgresql.org/docs/current/generic-wal.html
[pg-custom-rmgr]: https://www.postgresql.org/docs/current/custom-rmgr.html
[pg-nbtree-readme]: https://raw.githubusercontent.com/postgres/postgres/master/src/backend/access/nbtree/README
[hackers-lane-2011]: https://postgrespro.com/list/id/16490.1324327802@sss.pgh.pa.us
[hackers-krogh-2014]: https://postgrespro.com/list/id/52FDC080.80605@krogh.cc
[hackers-freund-2014]: https://postgrespro.com/list/id/20140214124014.GL4910@awork2.anarazel.de
[hackers-janes-2015]: https://www.postgresql.org/message-id/CAMkU%3D1zD4hsT0xZSHx3R9_Q9C5oyBO-ZiZ_99P_q9MJKuT5LXg%40mail.gmail.com
[hackers-herrera-2024]: https://postgrespro.com/list/id/202402200859.5gt53t4xlahf@alvherre.pgsql

- [pg-ginfast] `ginfast.c` (GIN fast-update pending list). PostgreSQL source, master, 2026.
- [pg-gin-docs] "GIN Indexes", §GIN Fast Update Technique. PostgreSQL documentation, current.
- [pg-indexam] "Index Access Method Functions" (`aminsertcleanup`, `amvacuumcleanup` with `analyze_only`). PostgreSQL documentation, current.
- [pg-routine-vacuum] "Routine Vacuuming" (autovacuum thresholds, insert thresholds, naptime). PostgreSQL documentation, current.
- [pg-commit-insert-av] Commit b07642db, "Trigger autovacuum based on number of INSERTs". pgsql-committers, 2020.
- [pg-commit-gcpl] Commit adding `gin_clean_pending_list()`. pgsql-committers, 2016.
- [pg-brin-c] `brin.c` (`brininsert` and autosummarize). PostgreSQL source, master.
- [pg-autovacuum-h] `autovacuum.h` (`AutoVacuumWorkItemType`). PostgreSQL source (doxygen).
- [pg-autovacuum-c] `autovacuum.c` (work-item queue). PostgreSQL source, master.
- [pg-dsm-registry] `dsm_registry.c`. PostgreSQL source (doxygen).
- [pg-commit-8b2bcf3] Commit 8b2bcf3, "Introduce the dynamic shared memory registry". PostgreSQL, 2024-01-19 (PG17).
- [pg-commit-fe07100] Commit fe07100, "Add GetNamedDSA() and GetNamedDSHash()". PostgreSQL, 2025-07-02 (PG19).
- [pg-commit-abb0b4f] Commit abb0b4fc, autoprewarm converted to the DSM registry. PostgreSQL.
- [pg-dsa] `dsa.c` (dynamic shared memory areas). PostgreSQL source, master.
- [pg-dsm-c] `dsm.c` (DSM segment slots and cleanup). PostgreSQL source, master.
- [pg-generic-wal] "Generic WAL Records". PostgreSQL documentation, current.
- [pg-custom-rmgr] "Custom WAL Resource Managers". PostgreSQL documentation, current.
- [pg-nbtree-readme] `src/backend/access/nbtree/README`, sections on page deletion and FSM recycling. PostgreSQL source, master.
- [hackers-lane-2011] Tom Lane, reply on GIN fastupdate latency. pgsql-hackers / pgsql-performance, 2011.
- [hackers-krogh-2014] Jesper Krogh, proposal to batch GIN pending inserts per transaction. pgsql-hackers, 2014.
- [hackers-freund-2014] Andres Freund, reply in the same thread. pgsql-hackers, 2014.
- [hackers-janes-2015] Jeff Janes, on GIN pending-list latency spikes. pgsql-hackers / pgsql-general, 2015.
- [hackers-herrera-2024] Álvaro Herrera, on extending autovacuum work items. pgsql-hackers, 2024-02-20.

SQLite:

[fts5-docs]: https://sqlite.org/fts5.html
[fts5-index-c]: https://github.com/sqlite/sqlite/blob/93ad2e08/ext/fts5/fts5_index.c
[sqlite-wal]: https://sqlite.org/wal.html

- [fts5-docs] "SQLite FTS5 Extension" (§ automerge, crisismerge, merge, usermerge, deletemerge). SQLite documentation.
- [fts5-index-c] `ext/fts5/fts5_index.c` (`fts5IndexAutomerge`, `FTS5_WORK_UNIT`, pending hash flush). SQLite source, commit 93ad2e08.
- [sqlite-wal] "Write-Ahead Logging" (§ automatic checkpoint). SQLite documentation, 2026.

Search engines:

[earlybird]: https://cs.uwaterloo.ca/~jimmylin/publications/Busch_etal_ICDE2012.pdf
[lucene-iwc]: https://lucene.apache.org/core/10_5_1/core/org/apache/lucene/index/IndexWriterConfig.html
[lucene-mp]: https://lucene.apache.org/core/10_5_1/core/org/apache/lucene/index/MergePolicy.html
[lucene-bbp]: https://lucene.apache.org/core/9_8_0/core/org/apache/lucene/util/ByteBlockPool.html
[lucene-indexreader]: https://lucene.apache.org/core/10_4_0/core/org/apache/lucene/index/IndexReader.html
[solr-preanalyzed]: https://solr.apache.org/guide/solr/latest/indexing-guide/external-files-processes.html
[vespa-proton]: https://docs.vespa.ai/en/content/proton.html
[vespa-genhandler]: https://github.com/vespa-engine/vespa/blob/444d1bd9/vespalib/src/tests/util/generationhandler_test.cpp
[es-nrt]: https://www.elastic.co/docs/manage-data/data-store/near-real-time-search
[tantivy-lmp]: https://docs.rs/tantivy/latest/src/tantivy/indexer/log_merge_policy.rs.html
[rockset-storage]: https://docs.rockset.com/documentation/docs/storage-architecture

- [earlybird] Michael Busch, Krishna Gade, Brian Larson, Patrick Lok, Samuel Luckenbill, Jimmy Lin. "Earlybird: Real-Time Search at Twitter." ICDE 2012.
- [lucene-iwc] `IndexWriterConfig` (RAM buffer, `setMaxFullFlushMergeWaitMillis`). Apache Lucene 10.5.1 javadoc.
- [lucene-mp] `MergePolicy` (`findFullFlushMerges`). Apache Lucene 10.5.1 javadoc.
- [lucene-bbp] `ByteBlockPool` (slices with forwarding addresses). Apache Lucene 9.8.0 javadoc.
- [lucene-indexreader] `IndexReader` (`docFreq` and term statistics include deleted documents). Apache Lucene 10.4.0 javadoc.
- [solr-preanalyzed] "External Files and Processes", § PreAnalyzedField Type. Apache Solr Reference Guide.
- [vespa-proton] "Proton" (memory index, disk indexes, fusion). Vespa documentation.
- [vespa-genhandler] `vespalib/src/tests/util/generationhandler_test.cpp` (generation guards, oldest used generation). Vespa source, commit 444d1bd9.
- [es-nrt] "Near real-time search" (refresh interval). Elastic documentation.
- [tantivy-lmp] `log_merge_policy.rs`. Tantivy source (docs.rs).
- [rockset-storage] "Storage Architecture". Rockset documentation.

Postgres competitors:

[pdb-config]: https://www.paradedb.com/docs/reference/configuration
[pdb-writes]: https://www.paradedb.com/docs/operate/performance-tuning/writes
[pdb-arch]: https://www.paradedb.com/docs/concepts/architecture
[pdb-mutcache]: https://api.pgxn.org/src/pg_search/pg_search-0.28.0/storage/src/postgres/storage/mutable_cache/mod.rs
[pdb-pr-7716]: https://github.com/paradedb/paradedb/pull/7716
[ps-ops]: https://planetscale.com/docs/postgres/search/operations

- [pdb-config] "Configuration" (`mutable_segment_rows`, mutable-segment cache settings, layer sizes). ParadeDB documentation.
- [pdb-writes] "Write throughput" (background merging, layer sizes). ParadeDB documentation.
- [pdb-arch] "Architecture" (mutable segments). ParadeDB documentation.
- [pdb-mutcache] `storage/src/postgres/storage/mutable_cache/mod.rs`. pg_search 0.28.0 source on PGXN.
- [pdb-pr-7716] Pull request #7716 (shared mutable-segment cache backport), merged 2026-11-30. ParadeDB GitHub.
- [ps-ops] "Operations" (maintenance pool, inline fallback, replicas). PlanetScale TIN documentation.

Online index maintenance in IR:

[buettcher-clarke-2005]: https://cs.uwaterloo.ca/research/tr/2005/UW-CS-2005-31.pdf
[buettcher-2006]: http://www.stefan.buettcher.org/papers/buettcher_2006_hybrid_index_maintenance_2.pdf
[lmz-cikm]: https://doi.org/10.1145/1099554.1099739
[lmz-tods]: https://doi.org/10.1145/1386118.1386125
[margaritis-tweb]: https://www.cs.uoi.gr/~stergios/publications/margaritis-tweb2014.pdf
[berberich-atir]: https://resources.mpi-inf.mpg.de/departments/d5/teaching/ws14_15/atir/slides/2014-atir-ch06-efficiency-and-scalability.pdf
[tomasic-1994]: https://www.cs.cmu.edu/~tomasic/doc/1994/TomasicGarciaShoensSIGMOD1994.pdf

- [buettcher-clarke-2005] Stefan Büttcher, Charles L. A. Clarke. "Indexing Time vs. Query Time Trade-offs in Dynamic Information Retrieval Systems." CIKM 2005 (University of Waterloo tech report UW-CS-2005-31).
- [buettcher-2006] Stefan Büttcher, Charles L. A. Clarke, Brad Lushman. "Hybrid Index Maintenance for Growing Text Collections." SIGIR 2006.
- [lmz-cikm] Nicholas Lester, Alistair Moffat, Justin Zobel. "Fast On-line Index Construction by Geometric Partitioning." CIKM 2005.
- [lmz-tods] Nicholas Lester, Alistair Moffat, Justin Zobel. "Efficient Online Index Construction for Text Databases." ACM TODS 33(3), 2008.
- [margaritis-tweb] Giorgos Margaritis, Stergios V. Anastasiadis. "Incremental Text Indexing for Fast Disk-Based Search." ACM Transactions on the Web 8(3), 2014. Used for its cost table citing [lmz-tods].
- [berberich-atir] Klaus Berberich. "Advanced Topics in Information Retrieval, ch. 6: Efficiency & Scalability" (lecture slides, Saarland University / MPI, 2014). Secondary: used only for its verbatim excerpt of [lmz-tods] §5.1–5.2.
- [tomasic-1994] Anthony Tomasic, Héctor García-Molina, Kurt Shoens. "Incremental Updates of Inverted Lists for Text Document Retrieval." SIGMOD 1994.

LSM trees, deamortization, write-optimized structures:

[cola]: https://www3.cs.stonybrook.edu/~bender/newpub/BenderFaFi07.pdf
[bentley-saxe]: https://doi.org/10.1016/0196-6774(80)90015-2
[overmars-1983]: https://doi.org/10.1007/BFB0014927
[blsm]: https://dl.acm.org/doi/10.1145/2213836.2213862
[silk]: https://usenix.org/system/files/atc19-balmau.pdf
[luo-carey-2019]: https://www.vldb.org/pvldb/vol13/p449-luo.pdf
[jagadish-1997]: https://www.vldb.org/conf/1997/P016.PDF
[dostoevsky]: https://nivdayan.github.io/dostoevsky.pdf
[monkey]: https://dl.acm.org/doi/pdf/10.1145/3035918.3064054
[accordion]: http://www.vldb.org/pvldb/vol11/p1863-bortnikov.pdf
[triad]: https://www.usenix.org/system/files/conference/atc17/atc17-balmau.pdf
[flodb]: https://people.irisa.fr/Davide.Frey/wp-content/uploads/2018/02/p80-Balmau.pdf
[pebblesdb]: https://www.cs.utexas.edu/~vijay/papers/sosp17-pebblesdb.pdf
[remix]: https://arxiv.org/pdf/2010.12734
[lsbm]: https://rubaolee.github.io/paper_pdfs/2017-lsbm.pdf
[be-login]: https://files.usenix.org/s3fs-public/cdn/login_oct15_05_bender.pdf
[brodal-fagerberg]: https://cs.au.dk/~gerth/papers/soda03.pdf
[perconaft]: https://github.com/percona/PerconaFT/blob/master/ft/ft-ops.cc
[ch-max-delay]: https://clickhouse.com/docs/reference/settings/merge-tree-settings/max-delay
[ch-parts-to]: https://clickhouse.com/docs/reference/settings/merge-tree-settings/parts-to
[git-repack]: https://git-scm.com/docs/git-repack
[git-maintenance]: https://git-scm.com/docs/git-maintenance.html
[git-gc]: https://git-scm.com/docs/git-gc.html

- [cola] Michael A. Bender, Martin Farach-Colton, Jeremy T. Fineman, Yonatan R. Fogel, Bradley C. Kuszmaul, Jelani Nelson. "Cache-Oblivious Streaming B-trees." SPAA 2007 (§3: deamortization, Lemmas 21 and 23, Theorems 22 and 24).
- [bentley-saxe] Jon L. Bentley, James B. Saxe. "Decomposable Searching Problems I: Static-to-Dynamic Transformation." Journal of Algorithms 1(4), 1980.
- [overmars-1983] Mark H. Overmars. "The Design of Dynamic Data Structures." LNCS 156, Springer, 1983.
- [blsm] Russell Sears, Raghu Ramakrishnan. "bLSM: A General Purpose Log Structured Merge Tree." SIGMOD 2012.
- [silk] Oana Balmau, Florin Dinu, Willy Zwaenepoel, Karan Gupta, Ravishankar Chandhiramoorthi, Diego Didona. "SILK: Preventing Latency Spikes in Log-Structured Merge Key-Value Stores." USENIX ATC 2019.
- [luo-carey-2019] Chen Luo, Michael J. Carey. "On Performance Stability in LSM-based Storage Systems." PVLDB 13(4), 2019.
- [jagadish-1997] H. V. Jagadish, P. P. S. Narayan, S. Seshadri, S. Sudarshan, Rama Kanneganti. "Incremental Organization for Data Recording and Warehousing." VLDB 1997.
- [dostoevsky] Niv Dayan, Stratos Idreos. "Dostoevsky: Better Space-Time Trade-Offs for LSM-Tree Based Key-Value Stores via Adaptive Removal of Superfluous Merging." SIGMOD 2018.
- [monkey] Niv Dayan, Manos Athanassoulis, Stratos Idreos. "Monkey: Optimal Navigable Key-Value Store." SIGMOD 2017.
- [accordion] Edward Bortnikov, Anastasia Braginsky, Eshcar Hillel, Idit Keidar, Gali Sheffi. "Accordion: Better Memory Organization for LSM Key-Value Stores." PVLDB 11(12), 2018.
- [triad] Oana Balmau, Diego Didona, Rachid Guerraoui, Willy Zwaenepoel, Huapeng Yuan, Aashray Arora, Karan Gupta, Pavan Konka. "TRIAD: Creating Synergies Between Memory, Disk and Log in Log Structured Key-Value Stores." USENIX ATC 2017.
- [flodb] Oana Balmau, Rachid Guerraoui, Vasileios Trigonakis, Igor Zablotchi. "FloDB: Unlocking Memory in Persistent Key-Value Stores." EuroSys 2017.
- [pebblesdb] Pandian Raju, Rohan Kadekodi, Vijay Chidambaram, Ittai Abraham. "PebblesDB: Building Key-Value Stores using Fragmented Log-Structured Merge Trees." SOSP 2017.
- [remix] Wenshao Zhong, Chen Chen, Xingbo Wu, Song Jiang. "REMIX: Efficient Range Query for LSM-trees." FAST 2021 (arXiv 2010.12734).
- [lsbm] Dejun Teng et al. "LSbM-tree: Re-enabling Buffer Caching in Data Management for Mixed Reads and Writes." ICDCS 2017.
- [be-login] Michael A. Bender, Martin Farach-Colton, William Jannen, Rob Johnson, Bradley C. Kuszmaul, Donald E. Porter, Jun Yuan, Yang Zhan. "An Introduction to Bε-trees and Write-Optimization." USENIX ;login: 40(5), 2015.
- [brodal-fagerberg] Gerth Stølting Brodal, Rolf Fagerberg. "Lower Bounds for External Memory Dictionaries." SODA 2003.
- [perconaft] `ft/ft-ops.cc` (applying ancestor messages at query time). PerconaFT source.
- [ch-max-delay] `max_delay_to_insert` / `min_delay_to_insert_ms`. ClickHouse MergeTree settings documentation.
- [ch-parts-to] `parts_to_delay_insert` / `parts_to_throw_insert`. ClickHouse MergeTree settings documentation.
- [git-repack] `git repack` (`--geometric`). Git documentation.
- [git-maintenance] `git maintenance` (geometric repack task, incremental multi-pack-index). Git documentation.
- [git-gc] `git gc` (`gc.auto`, `gc.autoPackLimit`, `--auto`). Git documentation.

Main/delta stores:

[krueger-2012]: http://www.vldb.org/pvldb/vol5/p061_jenskrueger_vldb2012.pdf
[sikka-2012]: https://dl.acm.org/doi/10.1145/2213836.2213946
[cstore]: https://www.vldb.org/conf/2005/papers/p553-stonebraker.pdf
[pdt]: https://ir.cwi.nl/pub/16172/16172D.pdf
[severance-lohman]: https://dl.acm.org/doi/pdf/10.1145/320473.320484
[oracle-im]: https://docs.oracle.com/en/database/oracle/oracle-database/26/inmem/repopulation-and-dml.html
[larson-2015]: https://www.vldb.org/pvldb/vol8/p1740-Larson.pdf
[datablocks]: https://db.cit.tum.de/downloads/publications/datablocks.pdf

- [krueger-2012] Jens Krueger, Changkyu Kim, Martin Grund, Nadathur Satish, David Schwalb, Jatin Chhugani, Hasso Plattner, Pradeep Dubey, Alexander Zeier. "Fast Updates on Read-Optimized Databases Using Multi-Core CPUs." PVLDB 5(1), 2011.
- [sikka-2012] Vishal Sikka, Franz Färber, Wolfgang Lehner, Sang Kyun Cha, Thomas Peh, Christof Bornhövd. "Efficient Transaction Processing in SAP HANA Database: The End of a Column Store Myth." SIGMOD 2012.
- [cstore] Mike Stonebraker et al. "C-Store: A Column-oriented DBMS." VLDB 2005.
- [pdt] Sándor Héman, Marcin Zukowski, Niels Nes, Lefteris Sidirourgos, Peter Boncz. "Positional Update Handling in Column Stores." SIGMOD 2010.
- [severance-lohman] Dennis G. Severance, Guy M. Lohman. "Differential Files: Their Application to the Maintenance of Large Databases." ACM TODS 1(3), 1976.
- [oracle-im] "Repopulation of the IM Column Store" (transaction journal, trickle repopulation). Oracle Database 26 In-Memory Guide.
- [larson-2015] Per-Åke Larson, Adrian Birka, Eric N. Hanson, Weiyun Huang, Michal Nowakiewicz, Vassilis Papadimos. "Real-Time Analytical Processing with SQL Server." PVLDB 8(12), 2015.
- [datablocks] Harald Lang, Tobias Mühlbauer, Florian Funke, Peter Boncz, Thomas Neumann, Alfons Kemper. "Data Blocks: Hybrid OLTP and OLAP on Compressed Storage using both Vectorization and Compilation." SIGMOD 2016.

Incremental view maintenance, sharing, data structures:

[mcsherry-sa]: https://vldb.org/pvldb/vol13/p1793-mcsherry.pdf
[dd-spine]: https://raw.githubusercontent.com/TimelyDataflow/differential-dataflow/master/differential-dataflow/src/trace/implementations/spine_fueled.rs
[dbsp]: https://vldb.org/pvldb/vol16/p1601-budiu.pdf
[ctrie]: https://dl.acm.org/doi/pdf/10.1145/2145816.2145836
[bagwell-hamt]: https://infoscience.epfl.ch/entities/publication/b892b2ce-7bf0-41d2-b68c-fb44a3c64a33
[build-systems]: https://www.microsoft.com/en-us/research/wp-content/uploads/2018/03/build-systems.pdf

- [mcsherry-sa] Frank McSherry, Andrea Lattuada, Malte Schwarzkopf, Timothy Roscoe. "Shared Arrangements: Practical Inter-Query Sharing for Streaming Dataflows." PVLDB 13(10), 2020.
- [dd-spine] `differential-dataflow/src/trace/implementations/spine_fueled.rs` (fuel per record, amortized merging). Differential dataflow source, master.
- [dbsp] Mihai Budiu, Tej Chajed, Frank McSherry, Leonid Ryzhyk, Val Tannen. "DBSP: Automatic Incremental View Maintenance for Rich Query Languages." PVLDB 16(7), 2023.
- [ctrie] Aleksandar Prokopec, Nathan G. Bronson, Phil Bagwell, Martin Odersky. "Concurrent Tries with Efficient Non-Blocking Snapshots." PPoPP 2012.
- [bagwell-hamt] Phil Bagwell. "Ideal Hash Trees." EPFL technical report, 2001.
- [build-systems] Andrey Mokhov, Neil Mitchell, Simon Peyton Jones. "Build Systems à la Carte." ICFP 2018 (PACMPL 2); extended in JFP 30, 2020.

Ours: the brief's measurements, and `/Volumes/ExternalData/repos/bitbm25/pg/README.md`.
The README covers `max_mutable_segment_size` 4 MB, the 16,384-row flush cap, Generic WAL with full
page images, segment cache files under `$PGDATA/bitbm25_cache`, VACUUM merges, and replica 40001
conflicts.
