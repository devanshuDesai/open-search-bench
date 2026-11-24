# Real-time / transactional text indexing (OLTP): research notes

Agent: oltp. Date: 2026-11-20. Scope: how an inverted index stays fast and correct under continuous
INSERT / UPDATE / DELETE with transactional visibility, mainly inside Postgres, and what that means
for the bitbm25 kernel (64-row bitmap blocks, exact BM25, hosted by Postgres and analytics engines).

Tags on every claim: **[V]** verified (I read the primary source or the local file and it says this),
**[L]** likely (secondary source, or a strong inference from verified facts), **[U]** unverified
(estimate or assumption that an experiment must confirm). "My arithmetic" marks numbers I derived.
Nothing here was built or benchmarked; the kernel facts come from reading
`/Volumes/ExternalData/repos/bitbm25/src`.

Related notes by sibling agents (not primary sources, cross-checked where used): `tin.md`,
`paradedb.md`, `pruning.md`, `features.md` in this directory.

---

## 1. Summary

1. **Every Postgres BM25 engine has converged on one write architecture**: a small mutable buffer,
   immutable segments, background merges, a per-segment delete bitmap that only VACUUM fills, and
   physical (non-MVCC) corpus statistics. They differ in the buffer, and the buffer decides
   read-under-write behaviour: ParadeDB stores a list of ctids and every reader re-tokenizes those
   rows from the heap; pg_textsearch stores a WAL-logged chain of tokenized document records plus a
   disposable shared-memory inverted cache (primary only); TIN stores a page-based "mutable segment
   containing postings lists" (4 MiB or 16,384 documents); vchord_bm25 has one growing and one
   sealed segment; GIN has an unsorted pending list.
2. **Published read-under-write numbers are weak everywhere.** With one client targeting 1,000
   UPDATE/s on 150M Stack Exchange rows: TIN loses 14% (mixed) and 16% (disjunction) of its QPS and
   reads 35% / 60% more index pages per query; ParadeDB loses 24% / 87%; pg_textsearch 1.4 let 735
   updates through in ten minutes. Nobody reached the 1,000/s target: TIN completed about 450/s,
   ParadeDB about 310-320/s (my arithmetic on their totals).
3. **Postgres dictates four things** that Lucene-style engines never had to think about. (a) The
   index is told about new tuple versions only; it is never told about DELETE or about the old
   version of an UPDATE, and learns of dead rows from VACUUM, from the visibility map, or by
   fetching the heap tuple. (b) Every index page change is WAL-logged physically, so WAL volume is
   bytes rewritten: write amplification and index size are paid twice. Custom WAL resource
   managers are not portable (pg_textsearch removed its own to run on Aurora, AlloyDB, Neon and
   HorizonDB), so the design must work with generic WAL. (c) Freed pages must not be reused while a
   standby query can still read them. (d) Any answer computed without visiting the heap (COUNT,
   aggregates) must be interlocked with VACUUM; ParadeDB does it by making VACUUM wait for scans.
4. **The literature gives the pieces.** Earlybird: one writer, lock-free readers that trust only
   documents below a published `maxDoc`. Lester/Moffat/Zobel and Buttcher/Clarke: geometric /
   logarithmic merging, hybrid in-place for long lists. Dayan/Idreos: tiering costs O(L) rewrites
   per entry, leveling O(T x L). Lucene: 20% deleted documents allowed by default; a third of the
   physical index being dead costs 18-46% QPS. CUBIT (VLDB 2024): row-wise update deltas over
   column-wise bitmaps give wait-free readers on snapshots.
5. **Our kernel today has no OLTP story**: adds are invisible until `commit`, merges run inside
   `commit` under the writer mutex, the merge policy is binary logarithmic with full re-encode,
   deletes need ascending u64 ids, and each segment's bounds are computed against that segment's
   own average length, which can remove all pruning in a segment whose documents are shorter than
   the collection's (section 2.6).
6. **Proposed design** (section 3): a tokenized document log in index pages (generic WAL) as the
   only durable form of the newest rows; above it a volatile shared-memory tier (an append-only
   memtable with lock-free readers, then kernel-format segments built in shared memory) up to about
   128K rows; durable tiered segments below with rows sorted by ctid and a 2-byte-per-row ctid
   code; delete bitmaps written by VACUUM into every segment version a reader can still hold; a
   "visibility map first, delete bits second" rule for heap-free counting; bounds computed against
   the collection's average length at build time.
7. **Ranked ideas** (section 4): (1) the volatile two-level front, (2) reference-avgdl bounds,
   (3) the non-blocking visibility protocol plus kill hints, (4) a merge policy that treats WAL as
   the cost, (5) garbage-collecting dead versions at flush and merge time by probing the heap,
   (6) deciding dense rows versus TIN-style ctid slots by measurement.

---

## 2. Findings

### 2.1 The contract a Postgres index access method lives inside

| Fact | Source | Tag |
|---|---|---|
| `aminsert(index, values, isnull, heap_tid, heapRel, checkUnique, indexUnchanged, indexInfo)` is the only write callback. There is no delete or update callback. | docs 63.2 | V |
| `indexUnchanged = true` means "a logically unchanged successor MVCC tuple version" (an UPDATE that did not change indexed columns but still needs a new index entry). It is a hint with false positives and negatives; it does not identify the old version. | docs 63.2 | V |
| Per-statement state: allocate in `indexInfo->ii_Context`, keep it in `ii_AmCache`; `aminsertcleanup` runs before that memory is released. ParadeDB's source says `aminsertcleanup` arrived in Postgres 17. | docs 63.2; `/Volumes/ExternalData/repos/_ext/paradedb/index_write/src/postgres/insert.rs` | V |
| HOT: an UPDATE creates no index entries when it changes no indexed column and the new version fits on the same page. An UPDATE that changes the indexed text is never HOT, so it is one full document insert plus a dead version. | docs 66.7 | V |
| `ambulkdelete(info, stats, callback, state)` is "intended to be implemented by scanning the whole index"; the AM calls `callback(TID)` per entry and deletes those that return true. It can be called several times per VACUUM. `amvacuumcleanup` runs after, and also after ANALYZE (`info->analyze_only`). | docs 63.2 | V |
| `IndexVacuumInfo` carries `heaprel`, so an AM can read the heap's visibility map during VACUUM. | genam.h (doxygen) | V |
| VACUUM order: heap pass 1 prunes and collects LP_DEAD TIDs; `lazy_vacuum_all_indexes` calls `ambulkdelete`; heap pass 2 turns LP_DEAD into LP_UNUSED and may set the page all-visible in the same step. Stated invariant: "no extant index tuple can ever be allowed to contain a TID that points to an LP_UNUSED line pointer". | vacuumlazy.c (master) | V |
| A page that still has LP_DEAD items is not marked all-visible until the second heap pass ("The page is guaranteed to have had dead line pointers, so we always set PD_ALL_VISIBLE" appears only there). | vacuumlazy.c; pruneheap.c comment "LP_DEAD items are effectively assumed to be LP_UNUSED items in the making" | L |
| Heap/index consistency rules: the heap entry is made before its index entries; index entries are removed before the heap entry; with an MVCC snapshot a reader that got a TID before VACUUM removed it is safe because a new occupant of the slot "is certain to be too new to pass the snapshot test". `amgetbitmap` scans are only safe with MVCC snapshots. | docs 63.4 | V |
| `amgettuple` returns one TID at a time and "success means only that the index contains an entry"; visibility is the caller's job. Index-only scans need `amcanreturn`; `amgetbitmap` cannot do index-only scans. | docs 63.2, 63.3 | V |
| ORDER BY pushdown exists only as `amcanorderbyop` (`ORDER BY key <op> const`); the AM is not given LIMIT. Top-k and COUNT pushdown therefore need a custom scan provider (`set_rel_pathlist_hook`, `CustomPath`, `CustomScan`). TIN: "TIN plans custom scans that move visibility checks into TIN itself." | docs 63.3, 60.1, 60.2; TIN launch post | V |
| `kill_prior_tuple`: the executor tells the AM that the last returned TID is dead to every transaction, so the AM may hide it from later scans. Scans started in recovery neither set nor trust such hints, because the primary's horizon can be ahead of the standby's. | relscan.h; genam.c comment | V |
| `table_index_delete_tuples(rel, TM_IndexDeleteOp)` lets an index AM ask the table AM which TIDs point to vacuumable tuples and returns a `snapshotConflictHorizon` for the index's WAL record; nbtree's simple and bottom-up deletion use it. | tableam.h | V |
| Visibility map: two bits per heap page; conservative; cleared by any data-modifying operation. Through Postgres 18 only VACUUM (and COPY FREEZE) set bits. | docs 66.4 (PG18 text) | V |
| Generic WAL: copy-modify-finish on page images, at most `MAX_GENERIC_XLOG_PAGES` buffers per record (pg_textsearch's design doc says four), byte-diff deltas unless `GENERIC_XLOG_FULL_IMAGE`; assumes standard page layout; ignored by logical decoding; replay needs no extension code. | docs 64.1; generic_xlog.c | V |
| Custom resource managers need the library in `shared_preload_libraries` forever and a reserved id. | docs 64.2 | V |
| Hot standby: replay cancels queries whose snapshots conflict with cleanup; `hot_standby_feedback` avoids that at the price of delayed cleanup on the primary. nbtree logs `XLOG_BTREE_REUSE_PAGE`, a record that "only exists to generate a conflict point for Hot Standby" and does not register a buffer. | docs 26.4.2; nbtxlog.h; nbtxlog.c | V |
| CREATE INDEX CONCURRENTLY: build, then `validate_index` runs `ambulkdelete` with a callback that never deletes, collects every TID in the index, sorts them, and merge-joins against a heap scan to insert what is missing. So `ambulkdelete` must be able to enumerate all TIDs, including buffered ones. | code walk-through of index.c verified against REL_18; pg_textsearch test comment | L |
| The index sees `AccessShareLock` (scan) and `RowExclusiveLock` (insert, VACUUM) only; all finer locking is the AM's. | docs 63.4 | V |
| Cached page access is not free: a buffer-table probe under a partition lock, a CAS pin, a content lock, an unpin. One measurement of the same shape (vmcache paper, quoted second-hand): 336 ns for a hash-table page access against 219 ns for plain memory, unsynchronized. | bufmgr.c (code path); reading notes quoting vmcache Table 2 | V / L |

Consequences for us: (1) updates of the text column are inserts plus garbage; (2) the index can
never know a row is dead at the moment it dies; (3) anything heap-free must reason about the
visibility map and VACUUM ordering; (4) index bytes written are WAL bytes; (5) pages are 8 KB at
unrelated addresses, so the kernel's "one contiguous buffer per segment" (`Index::from_bytes`) only
maps directly onto shared memory, not onto shared buffers.

### 2.2 What Postgres 17, 18 and 19 changed

| Version | Change | Why it matters here | Tag |
|---|---|---|---|
| 17 (2024-09-26) | VACUUM stores dead TIDs in a radix-tree TID store: "up to 20x less memory", no 1 GB cap, so most tables need one index pass. | `ambulkdelete` is normally called once per VACUUM; its callback is a radix lookup. | V (release notes, press kit) |
| 17 | Streaming I/O (`read_stream`) for sequential scans and ANALYZE; `io_combine_limit`. | The API works on any relation fork; index code can use it. | V |
| 17 | Parallel BRIN builds; `aminsertcleanup` (and the `amcanbuildparallel` flag). | Per-statement batching of inserts; parallel `ambuild`. | V / L |
| 18 (2025-09-25) | Asynchronous I/O (`io_method = worker / io_uring / sync`), reads only, used by sequential scans, bitmap heap scans and VACUUM. | Read streams become real read-ahead for cold sequential walks of posting arrays. | V |
| 18 | btree, GiST and SP-GiST VACUUM read index pages through `read_stream_begin_relation(..., rel, MAIN_FORKNUM, block_range_read_stream_cb, ...)`. | Proof that read streams are used on index relations in core. | V (commit c5c239e) |
| 18 | Parallel GIN builds; `amgettreeheight`, `amconsistentequality`, `amconsistentordering`; `effective_io_concurrency` default 16; `io_combine_limit` up to 1 MB. | API surface to implement. | V |
| 19 (2026-11-19) | "Allow query table scans to mark pages as all-visible in the visibility map. Previously only VACUUM and COPY ... FREEZE could do this." | Insert-only pages regain the heap-free COUNT path without VACUUM. Pages with dead tuples still need VACUUM. | V |
| 19 | Index AM handlers must return a static `IndexAmRoutine`. | Source-level break for extension AMs. | V |
| 19 | Parallel autovacuum of indexes; autovacuum scoring; streaming reads in hash and GIN vacuum; `wal_compression = on` picks the best method; default TOAST compression lz4; `pg_stat_wal` and `EXPLAIN (ANALYZE, WAL)` report full-page-image bytes; REPACK (CONCURRENTLY); WAIT for read-your-writes on standbys. | Cheaper detoast in `aminsert`; WAL measurements per statement become easy. | V |
| not in 19 | Index prefetching with a batch interface (`amgetbatch`, `amkillitemsbatch`, `amunguardbatch`): "Patches implementing index prefetching almost made it into Postgres 19". Commitfest entry 4351 still active on 2026-11-19. | The plain index scan API will change; position state and pin management move to the table AM. | V (slides), V (commitfest) |

### 2.3 How each engine handles writes, deletes, visibility, crash safety and replication

**GIN (core).** [V] docs 65.4. Inserts go to "a temporary, unsorted list of pending entries" when
`fastupdate` is on; the list is moved into the main structure by VACUUM, autoanalyze,
`gin_clean_pending_list`, or by the writer whose insert pushes it past `gin_pending_list_limit`
(4 MB by default [L, blog]). "Searches must scan the list of pending entries", and "an update that
causes the pending list to become too large will incur an immediate cleanup cycle". One field
report: best-case update under 1 ms, worst observed 3 min 10 s with a 4 MB list and 4 s with 128 KB
[L, iamsafts.com]. No term frequencies, bitmap scans only, own WAL records.

**RUM.** No pending list; positions stored with postings; generic WAL, which made an update-heavy
test write about 3 GB of WAL against 700 MB for GIN [V in `paradedb.md` F5; not re-read by me].

**ParadeDB pg_search.** [V] local source and ParadeDB's two blog posts.
- `aminsert` pushes the ctid into `InsertModeMutable { ctids: Vec<u64>, row_limit }` held in
  `ii_AmCache`; `_index_unchanged` is ignored; `aminsertcleanup` persists the list
  (`insert.rs` lines 71-75, 232-243, 323-354, 403-424). Past `row_limit` in one statement it
  switches to writing an immutable Tantivy segment directly.
- The buffer is "a fixed-size buffer of ctid values rather than full document content"; "when
  executing a query, we construct an in-memory index over the contents of all visible buffers";
  "typical buffer sizes (1000 records)". Because the heap is the source, they had to follow HOT
  chains ("invalid pointers to TOAST", "inconsistent search results" before the fix).
- Merging runs in dynamic background workers; they claim ">10x" write throughput over 0.18.
- Before 0.19 every transaction committed Tantivy's buffer, "which produced an excessive number of
  tiny segments".
- `ambulkdelete` iterates `segment_reader.doc_ids_alive()` and calls the callback on each row's
  ctid fast field (`delete.rs` 199-208): O(live rows) per VACUUM. It then takes an exclusive
  "cleanup admission" lock: "As soon as ambulkdelete returns, Postgres will update the visibility
  map. This can cause concurrent scans that have just read ctids, which are dead but are about to
  be marked visible, to return wrong results ... we acquire exclusive cleanup admission, which
  waits for concurrent scans to finish" (`delete.rs` 247-257). Readers therefore hold a shared
  lock for the length of a scan, and a long scan stalls VACUUM.
- Mutable segments are flushed during VACUUM with the note "Dead tuples may already have lost their
  TOAST values. Never fetch them" (`delete.rs` 284-285).
- No `kill_prior_tuple` handling anywhere in the tree (grep finds nothing). [V]
- Replication: multi-page structures are edited copy-on-write with an atomic head swap; segment
  deletion relies on `hot_standby_feedback` because "compaction can happen many times per minute,
  even per second". Community builds refuse to replay on standbys (`paradedb.md` F2.2).

**pg_textsearch (Tiger Data).** [V] ARCHITECTURE.md, docs/memtable_v2.md, docs/memtable_cache.md,
release v1.3.0, PR 406.
- v1 (through 1.2): memtable in DSA shared memory, custom rmgr 149 with three record types, plus
  on-disk "docid pages used by the first backend after restart to re-tokenize the in-memory part
  from heap". Dropped because "single-page redo runs without loading pg_textsearch.so"; the
  release note names "AWS Aurora, Google Alloy, Neon, and Microsoft HorizonDB".
- v2 (1.3+): "The L0 layer is now a chain of pages stored in the index relation itself, mutated
  under standard buffer locks and WAL-logged via GenericXLog. No custom rmgr." Records are
  tokenized documents; oversized records are fragmented and published by a final metapage update.
  Auto-spill when the chain reaches `memtable_pages_threshold` = 64 pages.
- The price showed immediately: "Every index scan now ... walks every chain page ... hundreds of
  ReadBuffer calls per query regardless of keyword frequency." Fix: a per-index DSA cache organised
  like the v1 memtable, "derived state: lazily built on first query, incrementally caught up by
  subsequent queries, dropped and rebuilt on spill". "The write path does not touch the cache."
  "The cache is disabled on standbys", which read the chain.
- Spill has three phases (freeze under the exclusive index lock, build unlocked, publish under the
  lock); writers wait on a writer/spill gate while the segment is built. Compaction publishes in
  one GenericXLog record. A segment "with at least 50% dead documents can be rewritten alone".
  "Each live heap TID occurs in at most one published segment."
- Freed pages are parked in a WAL-logged tombstone chain stamped with a transaction id and returned
  to the FSM only after `GetOldestNonRemovableTransactionId` passes it; "before reuse" the
  extension emits "the stock XLOG_BTREE_REUSE_PAGE conflict-only WAL record", whose redo "only
  resolves old standby snapshots and does not inspect btree storage". Hot standbys still need
  `hot_standby_feedback = on` for query continuity.
- Statistics: "physical index statistics, not MVCC-filtered corpus statistics"; one captured
  generation per executor run.
- The per-index LWLock is now writer-preferring; v1.4.0's reader-starves-writer behaviour is what
  PlanetScale measured.

**PlanetScale TIN.** [V] operations, indexes and limitations docs; launch post; anatomy post.
- "TIN uses a mutable segment containing postings lists, like a less efficient version of the
  immutable segments." `max_mutable_segment_size` 4 MiB (min 128 KiB); "Folding also happens every
  16,384 documents." If both limits bind together that is 256 bytes per document (my arithmetic),
  so the mutable form is tokenized, not a ctid list.
- Maintenance mode `background` (default), `foreground` or `manual`; "When the pool is exhausted,
  maintenance runs inline in the writing session."
- `max_merged_segment_size` 2000 MB; `dead_percent_threshold` 0.5; `target_segment_count`.
- Document id is the ctid, so merges do not renumber: "many bitmaps from each old segment can be
  reused intact ... TIN can simply transfer ownership of bitmaps stored on disk".
- "TIN learns that the entry is dead only when VACUUM runs." Per-segment liveness bitmap, one bit
  per ctid; page groups with a cleared bit are marked and ANDed at query time.
- COUNT "trusts those stored counts only where it knows of no dead entries and Postgres's
  visibility map marks every row visible ... count performance degrades between vacuums".
  Recommended `autovacuum_vacuum_scale_factor = 0.01`, threshold 1000.
- "BM25 statistics keep counting deleted rows until that rewrite."
- WAL "under the same rule as built-in indexes"; an end-of-build WAL pass writes the whole index.
- Replicas need `hot_standby_feedback = on`; queries can still be cancelled with SQLSTATE 40001.
- The index "grows to a high-water mark and does not shrink"; CIC and REINDEX CONCURRENTLY work.
- "Document insertions and deletions must be associated with a transaction number" (anatomy post).

**vchord_bm25 1.0 (PGSTY, November 2026).** [V] release notes and indexing docs.
- "Inserts append through a tail hint" into a growing segment and are searchable immediately.
  "There is one sealed segment, and every merge rewrites it together with the growing records."
  Merge trigger: growing records >= max(1000, 0.1 x sealed) or tombstones >= 0.1 x total. That is
  a constant write amplification of about 11 (my arithmetic) but each merge costs the whole index.
- "There is one retirement slot. Long snapshots can postpone reclamation and the next merge, so
  growing-segment size has no hard bound." "Growing-document scores still require memory
  proportional to the growing segment." "Every non-ANALYZE VACUUM still scans the whole index."
- "VACUUM tombstones only already-pruned heap TIDs", so the heap prune record already resolved
  standby conflicts ("matching nbtree behavior"); only page recycling cancels standby queries.
- "WAND upper bounds adjust for avgdl drift." Statistics are physical. Queries are rejected under
  row-level security because scores leak corpus statistics.

**MySQL InnoDB full-text (contrast).** [V] MySQL 8.4 manual. Inserts go to an in-memory index cache
flushed to auxiliary tables when full; deletes are logged in `FTS_*_DELETED` tables and filtered
at query time until OPTIMIZE TABLE; "updates and insertions on a full-text index are processed at
transaction commit time, which means that a full-text search can only see committed data"; crash
recovery re-parses documents newer than `FTS_SYNCED_DOC_ID`. So it gives up read-your-writes.

**Lucene / Elasticsearch (contrast).** [V] Elastic docs, McCandless posts. Per-thread in-memory
buffers; a refresh "every second" writes a segment to the filesystem cache without fsync;
durability is the translog (fsync per request by default). Deletes are bits in a per-segment
bitset; "aggregate term statistics ... will still reflect deleted terms and documents" until a
merge. Resolving a delete means a primary-key lookup in every segment, which was single-threaded
until Lucene 7 (53% indexing speed-up for whole-document updates when fixed).

**LinkedIn Galene.** [V] engineering post. Base index built offline weekly, an in-memory live update
buffer, a snapshot index flushed "every few hours"; entities in all three kept in the same static
rank order so a posting list is a disjunction across segments; updates at field granularity.

Side by side:

| | Buffer | Buffer durability | Reader cost of buffer | Delete knowledge | Heap-free COUNT interlock | Standby |
|---|---|---|---|---|---|---|
| GIN | pending list, 4 MB | own WAL | linear scan per query | VACUUM, in place | n/a (bitmap scans) | yes |
| ParadeDB | ctid list, 1000 rows | generic WAL | re-tokenize from heap per reader | VACUUM bitset | VACUUM waits for scans | enterprise only |
| pg_textsearch | tokenized record chain, 64 pages | generic WAL | DSA cache on primary; chain walk on standby | VACUUM alive bits | none needed (no COUNT) | yes, feedback on |
| TIN | page-based postings, 4 MiB / 16,384 docs | WAL | "less efficient" | VACUUM liveness bitmap | not published | yes, feedback on |
| vchord_bm25 | growing segment | WAL | memory proportional to it | VACUUM tombstones | n/a | yes |
| ours today | none (invisible until commit) | fsync + manifest | n/a | host bitset | n/a | n/a |

### 2.4 Published write-path numbers

All vendor-published; none reproduced. Source: PlanetScale launch post [V].

| Workload, 150M Stack Exchange, 8 vCPU / 32 GB, PG 18.6, top-10 | Engine | QPS read-only -> with updates | p99 | Index MB/query | Updates in 600 s |
|---|---|---|---|---|---|
| mixed | TIN 1.0.2 | 199 -> 172 (-13.6%) | 256 -> 284 ms | 65 -> 88 (+35%) | 271,398 |
| mixed | ParadeDB 0.25.2 | 7.9 -> 6.0 (-24%) | 6,765 -> 7,990 ms | 582 -> 591 | 193,487 |
| disjunction | TIN | 148 -> 125 (-15.5%) | 324 -> 354 ms | 48 -> 77 (+60%) | 270,279 |
| disjunction | ParadeDB | 17 -> 2.2 (-87%) | 2,385 -> 12,634 ms | 303 -> 394 | 185,584 |
| disjunction | pg_textsearch 1.4.0 | 3.5 -> 3.5 | 8,646 -> 8,409 ms | 11,639 -> 11,656 | 735 |

Derived (my arithmetic): achieved update rates 452/s and 450/s (TIN), 322/s and 309/s (ParadeDB),
1.2/s (pg_textsearch), against "a concurrent client targeting 1,000 UPDATE queries per second".

What the post does not say [U]: the UPDATE statement (does it change the text?), whether the
update client shares the 8 vCPUs with the 8 query clients (it almost certainly does, since the
harness runs on the same instance), commit settings, and WAL bytes, although "We have a forked
version that ... adds metrics for bytes read and WAL bytes written." If the writer and background
maintenance take one to two of eight cores, a 12-25% QPS drop is explained by CPU sharing alone,
so TIN's 14-16% may contain little structural overhead; its +35% / +60% pages per query, however,
is structural (the run adds only 0.18% new rows).

Other numbers:
- Earlybird (2012) [V]: one writer thread, 7,000 tweets/s at p95 150 ms / p99 180 ms indexing
  latency under full query load on a 110M-tweet index, "relatively invariant" down to 1,000/s; a
  16M-tweet active segment takes 6.7 GB and optimizing it saves about 55%; 17,000 QPS on one 16M
  segment with 8 searcher threads; 5,000 QPS at p95 120 ms on a full 144M-tweet server.
- Lucene NRT (McCandless, 2011) [V]: 25 GB Wikipedia as 1 KB documents, re-indexed with
  `updateDocument` at 1 MB/s (about 1,000 docs/s) while 8 threads search and the reader is reopened
  every second: mean reopen 57 ms; QPS fell as deletes accumulated until a large merge.
- Lucene deletes (McCandless, 2015) [V]: 100M documents under random replacement settle at 35-60%
  deleted relative to live; with 150M physical documents of which 50M are deleted, QPS is 18-46%
  lower than a clean 100M index (OR high+high -26%, AND high+high -31%, term -28 to -31%, phrase
  -25 to -32%, range -46%).
- Moffat and Mackenzie (IPM 2023) [V]: an in-memory immediate-access index at about 2 bytes per
  posting (under 3 with positions), built at 2 GB of text per minute, conjunctive queries in "a few
  milliseconds" during ingest. ADCS 2022: 8,603-12,327 documents/s depending on the array scheme.
- Buttcher, Clarke, Lushman (SIGIR 2006) [V], GOV2, 512 MB buffer: hybrid logarithmic merge with
  non-contiguous long lists builds 17% faster than logarithmic merge for 4% slower queries; against
  "no merge" it builds 47% slower (6.86 h vs 4.66 h) but answers in 1.4 s instead of 4.8 s.
- Margaritis and Anastasiadis (TWEB 2014) [V]: range-based flushing indexes 426 GB of GOV2 in
  421 min (18.1 MB/s), cutting flush I/O time 2.0-2.4x against hybrid immediate merge at equal
  query latency.
- turbopuffer FTS v2 (2026) [V]: postings are blocks of about 256 kept as LSM key-value pairs,
  split above 512 and merged below 128, so an update rewrites one block; 51.6 GiB -> 5.22 GiB on
  40M MS MARCO; 741M postings/s decoded on one core.

### 2.5 Literature: what still defines the state of the art

**Static-to-dynamic transformation.** An LSM of immutable indexes is the logarithmic method of
Bentley and Saxe (J. Algorithms 1980) for decomposable search problems; deletions by tombstone plus
rebuilding when a constant fraction is dead is Overmars' "weak deletion with global rebuilding"
(LNCS 156, 1983); doing merges in the background is de-amortization [L, cited from memory, not
re-read]. Exact BM25 top-k is decomposable only if every part is scored with the same global
statistics and every part's bounds are valid under those statistics, which is exactly what the
kernel's query-time scoring plus drift-scaled bounds provide and what Tantivy's per-segment
block maxima do not (`paradedb.md` F2.7).

**Merge policies.**
- Lester, Moffat, Zobel (CIKM 2005; TODS 2008): geometric partitioning, sub-index sizes in a
  geometric sequence with ratio r, a tunable trade between insertion and query cost [V abstract;
  the mechanics via Gurajada and Kumar, CIKM 2009, L].
- Buttcher and Clarke: immediate merge costs Theta(N^2 / M) disk operations for N tokens and buffer
  M; logarithmic merge keeps O(log(N/M)) sub-indexes; hybrid keeps long lists (over T postings) in
  place and reaches Theta(N) [V, SIGIR 2006]. "Only 13,309 terms appear more than 10^5 times in
  GOV2": a handful of terms hold most postings.
- Dayan and Idreos, Dostoevsky (SIGMOD 2018) [V]: per-entry write cost O(L/B) for tiering,
  O(T x L / B) for leveling, O((L+T)/B) for lazy leveling (tiering everywhere except the largest
  level); space amplification O(T) for tiering, O(1/T) for leveling.
- Lucene TieredMergePolicy 10.3 defaults [V]: 8 segments per tier, at most 10 merged at once, 5 GB
  maximum merged segment, 16 MB floor, `deletesPctAllowed` 20 ("values below 5% can lead to
  exceptionally high merge cost"), merge score favours low skew and reclaimed deletes.
- Production choices: TIN 2000 MB cap and 50% dead; pg_textsearch 50% dead and a factor-of-two
  size window; vchord one sealed segment at 10%; ParadeDB layers of 100 KB to 10 GB.

**Real-time in-memory indexes.**
- Earlybird [V]: postings are 32-bit integers (24-bit document id, 8-bit position) appended to
  slices from four pools (2^1, 2^4, 2^7, 2^11); "a single index writer thread"; the writer
  increments a volatile `maxDoc` after all postings of a tweet are in; a reader reads `maxDoc`
  first and "ignores postings whose document ids are larger than maxDoc". Asadi, Lin, Busch (2013)
  study the slice allocation policy; "tweet indexing itself takes less than a millisecond".
- Moffat and Mackenzie [V]: fixed-size blocks per term, vocabulary stored in the term's first
  block, a tail pointer for appends, conversion to a static index afterwards.
- Lucene [V]: per-thread buffers flushed concurrently; deletes resolved to bitsets at refresh.

**Updatable bitmaps and positional deltas** (the closest prior art to "bitmap blocks under
updates").
- UpBit (SIGMOD 2016) [V]: an update bitvector per value so updates never decode-flip-encode the
  main bitvector; 15-29x faster updates than update-optimized designs at up to 8% read overhead.
- CUBIT (PVLDB 18(2), 2024) [V]: "horizontal update deltas", a row-wise log of what changed in a
  row, applied to the column-wise bitvectors a query touches; a global timestamp gives each query a
  snapshot and wait-free progress; 3-16x throughput and 3-220x lower latency than earlier
  updatable bitmap indexes. Our memtable (rows of terms) over block bitmaps (terms of rows) is the
  same decomposition.
- Positional delta trees (Heman et al., SIGMOD 2010) [V]: keep differences by tuple position, not
  key, with a stable id / current row id mapping, so merging needs no key comparisons. It is the
  column-store answer to "dense positions under inserts and deletes"; DuckDB instead keeps
  per-vector version info and no positional shifting [V, row_version_manager.cpp].

**Deletes, bounds and statistics.** Lucene: deleted documents stay in postings, in term statistics
and in block impacts until merged; "when a merge completes, the term statistics will suddenly jump
closer to their true values" [V]. Because a bound is a maximum over a superset, deleting documents
can only make it loose, never unsafe [L, by construction]. Nobody offers MVCC-consistent
statistics: TIN "scores are comparable within one query. They shift over time"; pg_textsearch and
vchord say "physical" in so many words [V].

**Reordering versus updates.** Mackenzie and Moffat (ADCS 2021) [V]: reordering each arriving batch
by itself (bipartite partitioning or URL order) keeps compression close to a full global
reordering at a tenth of the reordering time (2,222 s vs 22,557 s over ten monthly batches of
CC-News). So content ordering can be a per-segment decision made at merge time.

### 2.6 Our kernel today (read from source)

| Fact | Where | Consequence under OLTP |
|---|---|---|
| "The core holds no files, locks or threads. It reads segments from bytes the host owns." `Index::from_bytes(Arc<dyn AsRef<[u8]>>)` needs one contiguous, 8-byte-aligned buffer. | `README.md`; `lib.rs` 630 | Works unchanged on shared memory; does not map onto 8 KB shared buffers. |
| `Collection::add` puts rows in a private `Builder`; they become visible at `commit`. | `collection.rs` 98-106 | No read-your-writes, no searchable buffer. |
| `commit` writes a segment, applies deletes, merges, then replaces MANIFEST; "merges run inside commit, blocking adds (not queries)". | `collection.rs` 113-169, 136 | A large merge stalls every writer; one fsync'd segment per commit. |
| Policy: rewrite a segment more than one fifth deleted; otherwise merge the newest adjacent pair whose older member is no larger, so "a row is rewritten at most log2(rows) times". | `collection.rs` 138-149 | Binary logarithmic merging: about 21 rewrites per row from 64 rows to 150M (log2 of 150M / 64, my arithmetic); no size cap, so the last merges rewrite everything. |
| `merge` pushes every posting through `Builder` (varint encode, then decode in `finish`), single-threaded. | `lib.rs` 929-959, 1097-1162 | Merge speed is CPU-bound, not copy-bound. |
| Deletes: ids are assumed ascending across segments and found by binary search. | `collection.rs` 9-10, 121-134 | ctids of new versions are not ascending; a Postgres host deletes by callback over all rows instead. |
| Row ids are `u64`, 8 bytes per row. | `lib.rs` 258 | 1.2 GB at 150M rows. |
| Statistics: "left-out rows count toward n, df and avgdl until a merge drops them, as in Lucene". | `lib.rs` 905-908 | Same as every competitor. |
| Bound bytes are computed with the segment's own average length (`Stats::new(dl.len(), total_len, params)` in `finish`), and at query time scaled by `max(1, avgdl_all / avgdl_seg)`, with no cap at k1 + 1. | `lib.rs` 116-121, 1121-1122 | Safe, but a segment of short documents in a collection of long ones gets every bound multiplied by the ratio. The kernel's own test uses 6-token and 150-token batches: a ratio of 25. A tf = 1, average-length row has bound byte 116 of 255 (my arithmetic), so any ratio above 2.2 saturates such blocks and pruning in that segment is gone. |
| `Cursor` reruns top-k with k doubled when the host asks for more. | `lib.rs` 773-806 | One invisible row among the first ten costs a second full search. |
| OR allocates two dense arrays of `rows / 64` entries per segment per query. | `lib.rs` 455-464 | 28 MB per query per 150M rows; fine for a 16K-row memtable. |
| Later segments inherit the k-th score from earlier ones. | `lib.rs` 766-769 | Searching the smallest, newest parts first primes the threshold for free. |

---

## 3. Design: kernel plus a Postgres host

Deliberate simplifications are marked "simple first" with the condition for upgrading.

### 3.1 Layers

```
aminsert --> document log pages (index relation, generic WAL)      durable, authoritative for new rows
        \--> M0  active memtable, shared memory, <= 16K rows       volatile, derived, lock-free readers
               | freeze: O(1) swap
             M1  kernel-format segments in shared memory           volatile, derived, merged in memory
               | persist at ~128K rows (background worker)         first write of postings to pages
             L1..Ln  tiered immutable segments in index pages      fanout 8, cap ~5M rows / 2-5 GB
             base segments from CREATE INDEX                       ctid-ordered, disjoint heap ranges
manifest = metapage (+ overflow pages), swapped in one generic WAL record
```

Why a volatile tier this large: in Postgres every posting written to an index page is written to
WAL as well. The document log is the one compact, append-only form that must be durable; anything
derived from it (M0, M1) can be rebuilt after a crash or on a standby by replaying at most 128K log
records (a few tenths of a second [U]). Persisting at 128K rows instead of 16K removes one whole
rewrite of every posting (section 3.7).

### 3.2 The memtable (M0) and the 64-row algebra

- Rows are numbered in arrival order. Per row: `dl` (u32), ctid (6 bytes), running total length
  (`cum_len[r]`, so the collection length at a watermark is one read).
- Terms: an insert-only open-addressing hash over an append-only byte arena. Per term: two postings
  inline, then chained fixed-size chunks (Earlybird's slices and Moffat/Mackenzie's "vocabulary in
  the first block", simplified). A posting is (row u16, tf u8).
- One appender at a time (a lock held for the few microseconds of appending about 100 postings;
  tokenizing happens before taking it). After the last posting of a row is written the appender
  publishes `rows_published = r + 1` with a release store.
- A reader loads `rows_published` once (acquire) and ignores every posting with row >= n. That is
  the whole snapshot: in block terms, the last block's mask is ANDed with `(1 << (n & 63)) - 1`.
- Query evaluation is exhaustive, no bounds needed: for each query term walk its postings below
  the watermark, set bits in a 256-word row bitmap (16,384 rows = 256 blocks of 64) and add
  `idf x tf_part(tf, dl[row])` into a 64 KB score array. Boolean trees are the kernel's existing
  `Node::eval` over those words; COUNT is a popcount over 256 words. Same algebra, a different
  physical encoding that is materialised per query term.
- It is searched first, so its k-th score is the starting threshold for everything larger.
- Document frequency and total length at the watermark are exact: df is the number of postings
  walked, total length is `cum_len[n - 1]`.
- Reclamation: one shared-memory segment per memtable generation; Postgres frees a dynamic shared
  memory segment when the last attached backend detaches, so a reader that is still using a frozen
  generation keeps it alive without any hazard-pointer scheme.
- Size: about 100-150 postings per document at 4 bytes plus term entries gives 10-15 MB per 16K
  rows of Wikipedia-like text [U]; TIN's mutable segment is capped at 4 MiB.
- Expected cost per query: postings of the query terms in the memtable at about 2 ns each plus two
  passes over 256 words. A three-term query with densities 30%, 5% and 0.5% touches 5,700 postings:
  about 12 microseconds, 1.7% of the kernel's 698 microsecond mean OR query on 4.64M documents and
  a smaller share at 150M [U, my arithmetic].

M1: a frozen memtable is turned into a normal kernel segment whose bytes live in shared memory
(`Index::from_bytes` already takes any buffer). M1 segments are merged in memory, with no WAL,
until they hold about 128K rows; then a background worker writes one durable segment and the log
run behind it is retired.

Simple first: the appender lock is a Postgres LWLock. Upgrade to per-backend private memtables only
if the lock shows up at bulk-load rates; statements that insert more than a few thousand rows
bypass the memtable and write a segment directly (ParadeDB does the same).

### 3.3 The document log

Record: ctid, length, then (term bytes, tf) pairs sorted by term, later with positions. Appended to
tail pages under generic WAL, batched per statement through `ii_AmCache` / `aminsertcleanup`. A
record that spans pages becomes visible through the metapage tail pointer, as in pg_textsearch.

Why tokenized records and not ParadeDB's ctid list: rebuilding from the heap needs HOT-chain
following and breaks on dead tuples whose TOAST data is gone (ParadeDB's own comments), and
pg_textsearch already walked away from "docid pages ... re-tokenize from heap". Cost: the log is
roughly 0.5-0.8x the text size instead of 6 bytes per row [U]. That is the one place we knowingly
spend WAL for simplicity.

### 3.4 Row identity: how ctids map to dense row positions

- Memtable: arrival order, explicit ctid per row.
- Every kernel segment built for Postgres has its rows **sorted by ctid** (M1 segments re-sort at
  freeze; merges are k-way merges by ctid). Inside a segment, 64 consecutive rows then lie on a
  few neighbouring heap pages.
- Map, compact form: `block_first_page[row >> 6]` (u32 per 64 rows) plus a u16 code per row
  holding (page delta within the block: 7 bits, line pointer offset: 9 bits, enough for the
  maximum of 291 tuples per page). 2.06 bytes per row, 309 MB at 150M rows against 1.2 GB for u64
  ids (my arithmetic). Wide form, 6 bytes per row, for segments whose blocks span more than 128
  heap pages (small delta segments).
- row -> ctid is two array reads; ctid -> row is a binary search on `block_first_page` plus a scan
  of at most 64 codes.
- Why ctid order: (a) a block's heap pages form a short contiguous range, so "is this block
  all-visible" is a few adjacent visibility-map bits; (b) segments from bulk builds and from
  append-only tables cover disjoint, ascending ctid ranges and can be merged by concatenation
  (block ids shift by a constant, masks are reused); (c) heap fetches come out in heap order.
- Why not ctid as the row position (TIN): our blocks want 64 dense rows. With about 14 rows per
  heap page a page-aligned block is 78% empty; under the current entry encodings a term in 10% of
  documents would cost about 7.3 bytes per posting instead of 3.7, and one in 50% about 3.4 instead
  of 1.5 (binomial occupancy, my arithmetic). Idea 6 measures this instead of assuming it.
- Analytics hosts: the row position is the row's ordinal in the data file or row group, so there is
  no map at all.

Tension to record: `pruning.md` idea 6 wants rows ordered by content for tighter bounds. Content
order costs a 6-byte map and turns the per-block visibility test into a per-row one (about 2-4 ns
per matching row instead of well under 0.1 ns [U]). Default to ctid order under Postgres; allow
content order per segment only if the pruning experiment shows a gain that outweighs slower COUNT.

### 3.5 Updates, deletes, visibility

Invariants (each is checkable in a test):

- **I1** (core's rule): the heap tuple exists before `aminsert`; VACUUM calls `ambulkdelete` before
  any line pointer becomes LP_UNUSED.
- **I2**: a scan takes its MVCC snapshot, then pins a manifest version, then reads delete bits from
  shared buffers. Delete bits are never served from a cache that predates the snapshot.
- **I3**: `ambulkdelete` sets delete bits in every version of the data a reader can still hold:
  current segments, retired segments not yet reclaimed, frozen memtable generations. A merge that
  overlaps a VACUUM carries the bits set meanwhile into its output before publishing (Lucene does
  the same for deletes that arrive during a merge).
- **I4**: a block may be answered without the heap only if the visibility-map bits of its rows'
  heap pages were read as set **before** the block's delete bits are read. Otherwise each row on a
  page that is not all-visible is checked in the heap.
- **I5**: retired pages are reused only after the oldest transaction that could reference them is
  gone, and a conflict-only WAL record precedes reuse.
- **I6**: kill hints live in their own bitmap, are never WAL-authoritative, and are ignored by
  scans started in recovery.

Why I4 holds (sketch). A row whose tuple was removed has had its delete bit set at t1, before the
line pointer became unused at t2 > t1 (I1, I3), and the page can only become all-visible at or
after t2, because a page with LP_DEAD items is not all-visible (section 2.1; Postgres 19's
on-access setting needs the same condition, or core index-only scans would break [L]). A reader
that sees the map bit set at time a >= t2 reads the delete bit at b > a > t1 and finds it set. A
reader that sees the bit clear goes to the heap, where the standard argument applies (I2). A slot
reused by a new tuple is covered by I2 and I3: the stale row's bit was set before the reuse.
Reading in the other order (delete bits, then the map) is exactly the race ParadeDB describes.

Compared with ParadeDB's fix, I3 + I4 need no lock on the read path and never make VACUUM wait for
a cursor. The price is that VACUUM also writes bits into retired segments.

Operations:
- **INSERT / non-HOT UPDATE**: log record plus memtable append. `indexUnchanged` is ignored (the
  old version cannot be identified; advise HOT-friendly schemas instead).
- **DELETE, old version of UPDATE**: nothing happens in the index.
- **Top-k**: candidates come out best first; the executor or a custom scan checks each in the
  heap. When the executor reports `kill_prior_tuple`, set the row's bit in the kill bitmap so the
  next query does not return it. Ask the kernel for k plus a small slack and make the traversal
  resumable; today's cursor reruns the search.
- **COUNT / aggregates** (custom scan): per block, test the map bits for the block's page range,
  then the delete word, then popcount; rows on other pages go to the heap. A single-term COUNT on a
  segment with no delete bits and an all-visible page range is the stored df.
- **VACUUM** (`ambulkdelete`): freeze and persist the memtable first (simple first: flushing is
  cheaper than teaching the log about tombstones); then for each segment walk rows, compute the
  ctid, call the callback, set bits under generic WAL, and update the segment's deleted count and
  deleted length. Cost is one callback per row: 150M rows at an assumed 20-50 ns is 3-7.5 s [U].
  Optional: when the index is valid (not during CIC validation), skip rows whose heap page is
  all-visible, since every dead TID VACUUM holds is on a page that is not; that makes the pass
  proportional to churn instead of size.
- **amvacuumcleanup**: return retired pages past their horizon to the free space map after
  emitting the conflict record; queue segments over the dead threshold for rewrite.
- **CREATE INDEX CONCURRENTLY**: nothing special; `ambulkdelete` must report memtable rows too
  (it flushes first).
- **VACUUM FULL / REPACK / CLUSTER**: ctids change, core rebuilds the index.

### 3.6 Statistics and bounds: exact and safe

- **What "exact" means under writes**: the top-k is the exact top-k of BM25 computed with one
  consistent set of physical statistics (the pinned manifest plus the memtable watermark), over
  the rows visible to the query's snapshot. N, df and average length include dead and uncommitted
  versions until a merge drops them, as in TIN, ParadeDB, pg_textsearch, vchord and Lucene. Scores
  can differ between two executions in one REPEATABLE READ transaction. State this plainly.
- **Bounds under average-length drift**: with rho = avgdl_now / avgdl_ref >= 1, the denominator of
  tf_part shrinks by at most a factor rho, so tf_part_now <= rho x tf_part_ref; with rho < 1 it
  only gets smaller. So the stored bound multiplied by max(1, rho), and capped at k1 + 1 (no
  tf_part can exceed it), is always safe. The kernel has this except the cap.
- **Change**: compute a segment's bound bytes against the **collection's** average length at build
  time (passed in by the host, stored in the header as `ref_avgdl`), not the segment's own. Then
  rho is "how far the collection average has moved since this segment was built", which stays near
  1 in a large corpus, instead of "how different this segment is from the collection", which can
  be 25.
- **idf** is applied at query time, so df and N drift never touches stored data.
- **Memtable**: no bounds (exhaustive).
- **Deletes**: bounds stay safe; blocks whose best row died stay overrated until the next merge.
- **Live counts**: per-segment deleted rows and deleted length are exact at no cost, so live N and
  live average length are available. Do not mix them with physical df: df can exceed live N, the
  idf turns negative, and the block heap orders bounds by their bit pattern, which assumes
  non-negative floats. Simple first: physical everywhere; the dead threshold bounds the drift.
- **Multi-node and partitions**: because statistics are query inputs, a coordinator can sum N, df
  and length over shards or partitions and hand every node the same numbers; per-node top-k lists
  then merge into the exact global top-k. TIN and pg_textsearch score per partition.

### 3.7 Merge policy with WAL as the cost

Model (my arithmetic). Let s be durable index bytes per row, l log bytes per row, T the fanout,
d the dead fraction at which a full-size segment is rewritten. A row is written once at persist
and once per tier merge: L = 1 + ceil(log_T(cap / persist size)). Under steady uniform updates a
full-size segment is rewritten each time a fraction d of it has died, writing (1 - d) / d live
rows per dead row. Durable row writes per update: W = L + (1 - d) / d. WAL per update is about
l + s x W before `wal_compression`.

| persist at | T | cap | L | d | W | WAL per update at s = 350 B, l = 400 B |
|---|---|---|---|---|---|---|
| 16K rows | 8 | 5M rows | 4 | 0.2 | 8 | 3.2 KB |
| 128K rows | 8 | 5M rows | 3 | 0.2 | 7 | 2.9 KB |
| 128K rows | 8 | 5M rows | 3 | 0.33 | 5 | 2.2 KB |
| 128K rows | 8 | 5M rows | 3 | 0.5 | 4 | 1.8 KB |
| kernel today (binary, no cap, 64-row start, d = 0.2) | 2 | none | ~21 | 0.2 | ~25 | ~9 KB |

s = 350 B is where TIN and ParadeDB are on Stack Exchange (50.7 and 52.1 GB over 150M rows); the
kernel today is 668 B per row on Wikipedia without positions, which doubles every row of the
table. At 1,000 updates/s the 2.9 KB row is 2.9 MB/s, about 250 GB of WAL per day, roughly one to
three times the heap's own WAL for the same updates [U].

The read side of d: average dead fraction is about d / 2 under uniform churn, so the kernel walks
1 / (1 - d/2) times the live postings: 1.11x at d = 0.2, 1.33x at d = 0.5. Lucene measured 18-46%
lower QPS when a third of the physical index was dead. Default d = 0.2 (Lucene's default; TIN and
pg_textsearch use 0.5).

Policy:
- In memory: merge frozen memtables up to about 128K rows.
- Durable: tiers with fanout 8; merge when a tier has 8 segments; never merge above the cap
  (about 5M rows or 2-5 GB, which is also the unit of parallel scan). At 150M rows that is about
  30 full segments plus at most 8 per smaller tier.
- Rewrite a full segment alone at dead fraction d; one such rewrite at a time; pick the deadest.
- Segments covering disjoint, ascending ctid ranges (bulk build output, append-only tables) merge
  by block-aligned concatenation: no re-encode, only the boundary block and the lexicon are
  rebuilt.
- Nothing above a memtable freeze ever runs inside a writing backend. Without a free background
  worker, work waits for VACUUM or an explicit call. (GIN's pending-list flush, pg_textsearch's
  inline compaction and TIN's "runs inline in the writing session" are the stalls to avoid.)
- Segment count costs a term lookup per segment per query term. In Postgres each probe of a sorted
  lexicon can be a page access, so the lexicon needs a sparse top level that makes a lookup one or
  two page accesses; fractional cascading between neighbouring tiers is the textbook way to make
  lookups across k sorted lists cost log n + k, to be considered only if lookups show up [U].

### 3.8 Crash safety and replication

- Only generic WAL and `log_newpage`-style full images. No custom resource manager, so replay
  works without the library and on storage-disaggregated Postgres services.
- Order: write and log all pages of a new segment; then one record on the metapage publishes it and
  retires its inputs. A crash before the publish leaves unreachable pages (tracked in a pending
  list so they can be reclaimed without REINDEX).
- Retired pages go to a WAL-logged deferred-free list stamped with the publishing transaction id;
  reuse after `GetOldestNonRemovableTransactionId` passes it, preceded by the stock btree
  reuse-page record (pg_textsearch's trick), so a standby that lost feedback cancels the query
  instead of reading a recycled page. Recommend `hot_standby_feedback = on`.
- The volatile tier is rebuilt lazily from the log: by the first backend after a restart, and on a
  standby by any reader that finds the metapage's log tail ahead of the cache. pg_textsearch
  disables its cache on standbys because its generation token is not replayed; keeping the
  generation in the metapage avoids that.
- Delete bits and manifest swaps are single-page or four-page generic records; delete bits written
  by VACUUM are replayed after the heap prune record that already resolved snapshot conflicts
  (vchord's and nbtree's argument).
- Unlogged and temporary tables: same code, generic WAL emits nothing.

### 3.9 Analytics hosts (DuckDB / DataFusion style)

One index segment per immutable data file or row group; the row position is the file's row
ordinal; merges follow the host's compaction; the host's snapshot is the manifest. DuckDB row
groups are 122,880 rows and vectors 2,048 rows, both multiples of 64, and its per-vector version
info ("no version info: all rows are visible") becomes 32 mask words per vector or nothing
[V, storage_info.hpp, row_version_manager.cpp]. Iceberg and Delta deletion vectors are per-file
row bitmaps, which is the kernel's excluded-rows bitset. The memtable is only needed for hosts
that expect row-at-a-time inserts to be searchable.

### 3.10 Considered and skipped

- **Content-hash aliasing of unchanged versions** (make a non-HOT UPDATE that did not change the
  text point at the old postings): needs a hash index over the whole corpus (about 2 GB at 150M
  rows) to save about 2 KB of WAL per such update. Not worth it; tell users to keep such updates
  HOT.
- **Redo by recomputation** (log "merge A+B" and redo the merge on the standby): needs a custom
  resource manager and blocks the single-threaded startup process for the length of the merge.
- **In-place posting updates** (turbopuffer's split/merge blocks, Buttcher's in-place long lists):
  each insert would touch about 100 pages, which is the GIN problem that pending lists exist for.
- **Hole-filling merges** (reuse dead row slots): every entry of every block with a reused slot
  must still be rewritten, so bytes written do not drop.
- **Serving segments from private mappings of relation files**: not portable (no local files on
  Neon or Aurora) and outside the buffer manager's rules.
- **Exact live df**: needs a forward index or a pass over the segment.

---

## 4. Ideas for our kernel

Each idea: mechanism, expected gain, the smallest laptop experiment that confirms or kills it, how
the result extrapolates, and what a reviewer will say. Ranked by expected value.

### Idea 1. A two-level volatile front: watermark memtable plus in-memory kernel segments, over a tokenized log

**Mechanism.** Sections 3.1-3.3. In the kernel: a `MemSegment` with `append(id, terms)` and
`rows_published`, a search adapter that materialises one row bitmap per query term, freezing into a
normal segment, and a background merger. In Postgres: the same bytes in dynamic shared memory, with
the log as the durable form.

**Why it could win.** ParadeDB pays re-tokenization per query (-24% to -87%); pg_textsearch walks
64 pages per query on standbys and needed a cache on the primary; TIN pays +35% to +60% index
pages per query. A memtable in contiguous shared memory costs no buffer accesses, its search cost
is proportional to the query terms' postings in at most 16K rows, and it primes the threshold.

**Expected gain.** Structural reader loss <= 3% at 1,000 updates/s (after subtracting the CPU the
writer uses); memtable search <= 15 microseconds per query; no writer ever waits for a merge; one
fewer WAL rewrite of every posting (section 3.7).

**Smallest experiment (E1).** Kernel only. Base: the existing 4.64M-row Wikipedia segment (or 1M
rows if memory is tight). A writer thread replays documents at 100, 1,000 and 5,000 per second for
120 s as updates (set the old row's delete bit, append the new version); readers run the 302-query
set on 1 and 4 threads. Arms: (A) no writer; (B) writer that tokenizes but does not index, to
measure pure CPU sharing; (C) memtable 16K with in-memory merging to 128K; (D) "ParadeDB arm":
rebuild a 1,000-row mini-index per query; (E) today's `Collection` with a commit every 1,000 rows.
Report QPS, p50, p99, memtable microseconds per query, segment count over time, merge CPU seconds
per 1,000 updates, memory. Check every result against the brute-force oracle at sampled
watermarks. Kill: C more than 5% below B at 1,000/s, or any mismatch.

**Extrapolation.** Memtable and in-memory merge costs depend on the update rate and document
length, not on corpus size, so the absolute overhead per query is the same at 150M rows while the
base query cost is larger; the relative loss shrinks. What does not transfer: Postgres backends are
processes (the appender is an LWLock, the memory is a DSM segment), and the durable tier pays
buffer-manager costs that the laptop test does not see; E7 covers that.

**Risks / reviewer.** "Earlybird in a trench coat" (true; novelty is modest). "Shared memory
outside shared_buffers is unaccounted memory" (bound it per index, 100-150 MB [U], expose it).
"Rebuild after failover delays the first query" (128K records). "The tokenized log doubles WAL
against a ctid list" (yes; quantified in 3.3).

### Idea 2. Bounds against the collection's average length, capped, with newest-first search order

**Mechanism.** Section 3.6: `Builder::finish` takes a reference average length from the host;
query time scales by `max(1, avgdl_now / ref_avgdl)` and caps at k1 + 1; segments are searched
smallest first.

**Why it could win.** Today a segment whose own average length is under about 45% of the
collection's loses block discrimination entirely (section 2.6). In an LSM every flush is such a
candidate. Tantivy's cross-segment bound is unsafe, vchord only says bounds "adjust for avgdl
drift", Lucene stores Pareto sets of (tf, norm): a one-byte bound that stays both safe and tight is
a small real advantage.

**Expected gain.** Pruning in small and heterogeneous segments restored to single-segment levels;
no effect on a single bulk-built segment.

**Smallest experiment (E4).** 1M Wikipedia rows split into 8 segments two ways: random, and sorted
by document length (worst case). Score with own-avgdl bounds and with reference-avgdl bounds.
Report blocks scored per query and QPS, verify equality with the exhaustive search. Then grow the
collection's average length by 1.0x to 2.0x with synthetic long documents and plot blocks scored
against rho to decide when a segment's bounds deserve recomputation. Kill: under 5% fewer blocks
scored in the length-sorted split.

**Extrapolation.** The effect depends on the ratio of segment to collection average length, not on
size; at 150M rows the collection average is even more stable.

**Risks / reviewer.** "A bulk load of very different documents still moves the average" (then rho
grows and merges recompute; measured by the second half of E4).

### Idea 3. Heap-free answers without blocking: "map first, delete bits second", deletes written to every live version, kill hints

**Mechanism.** Section 3.5, invariants I2-I6.

**Why it could win.** ParadeDB makes VACUUM wait for scans and has no kill hints; TIN documents
that COUNT "degrades between vacuums"; our cursor pays a full re-search for one dead row in the
top ten. With 1% of rows dead and unknown to the index, about 10% of top-10 queries hit one.

**Expected gain.** Exact COUNT with no reader lock and no VACUUM stall; COUNT within 1.3x of the
in-process kernel on all-visible data (the `paradedb.md` idea 3 target); top-k re-searches caused
by dead versions close to zero after the first hit.

**Smallest experiment (E3).** (a) A deterministic simulator of heap pages, line pointers, a
visibility map, VACUUM's three phases, slot reuse and concurrent scans, run under random schedules
against a brute-force oracle, once with the right read order and once with the wrong one (the
wrong one must fail, or the test is not testing). (b) Kernel: mark x% of rows as "dead but
unknown" for x = 0.1, 1, 5, 20 and measure candidates returned and searches run per top-10 query
with k + slack, with a resumable traversal, and with kill bits fed back; charge 150 ns per heap
check. (c) COUNT with a synthetic visibility map at 0-50% dirty pages. Kill: any schedule that
returns a wrong count under the proposed order; or kill bits saving under 5% at 1% dead.

**Extrapolation.** The protocol does not depend on scale. The dead-but-unknown fraction is
update rate x time between vacuums / rows: 1,000/s and a 1% autovacuum trigger give 1% at any
size.

**Risks / reviewer.** "Prove the ordering against real Postgres, including PG19's on-access map
setting and the VACUUM failsafe" (needs injection-point tests in E7). "Writing delete bits into
retired segments is WAL for pages about to be freed" (small: bitmap deltas).

### Idea 4. A merge policy that minimises WAL, with concatenation merges for ordered ctid ranges

**Mechanism.** Section 3.7.

**Why it could win.** The kernel's binary policy rewrites a row about 20 times and has no cap; the
proposed one about 3 times plus the compaction share. TIN's "transfer ownership of bitmaps" is
matched for the cases where it matters most (bulk builds, append-only tables) by block-aligned
concatenation.

**Expected gain.** About 3x less merge output than today's policy at 150M rows; writers never
stall; segment count bounded near 30 + 8 per tier.

**Smallest experiment (E2).** Kernel plus a page accountant: count 8 KB pages written per segment
write (optionally their lz4 size), log bytes and delete-bitmap deltas. Stream 2M updates over a 1M
base under {binary, tiered T = 4 / 8 / 16} x {persist at 16K / 128K} x {d = 0.2 / 0.33 / 0.5} with
uniform and Zipf(0.99) row choice. Report bytes written per update against the model, segment
count, QPS over time, and for ordered inputs the concatenation merge's throughput against a
re-encoding merge. Kill: measured bytes per update more than 1.5x the model, or QPS loss from
segment count above 10% at the chosen setting.

**Extrapolation.** W depends on log_T(cap / persist size) and d, not on N; bytes per update scale
with s, so every byte the size work removes comes off WAL as well. Segment count grows as N / cap.

**Risks / reviewer.** "Tiered merging is Lucene's default; nothing new" (true). "Concatenation only
helps append-only tables" (and bulk builds; say so).

### Idea 5. Collect dead versions at flush and merge time by asking the heap

**Mechanism.** Before a memtable is persisted or small segments are merged, check each input row's
ctid in the heap in block order (the test `heap_index_delete_tuples` applies: is the whole HOT
chain dead to every snapshot) and exclude dead rows from the output. In kernel terms the host just
passes a fuller excluded-rows bitset to `merge`; no kernel change. For standbys, emit a conflict
record with the newest removed transaction id before publishing. Limit it to tiers up to about 1M
rows so the heap reads stay cheap (128K rows at an assumed 150 ns is 19 ms).

**Why it could win.** Every engine waits for VACUUM ("TIN learns that the entry is dead only when
VACUUM runs") and tells users to tune autovacuum. Under skewed updates the garbage is young: a row
updated again within minutes dies while its previous version is still in the volatile or first
durable tier, and never needs to be written to a large segment. It is nbtree's bottom-up deletion
moved to the point where an LSM rewrites data anyway.

**Expected gain.** Under Zipfian updates: fewer dead rows in every tier, less WAL (dead versions
are not rewritten), fewer dead hits in top-k, statistics closer to live. Under uniform updates
over a huge table: close to nothing.

**Smallest experiment (E5).** Extend E2: the oracle "has this row a newer version" stands in for
the heap. Row choice Zipf with theta = 0, 0.8, 0.99, 1.2. Report dead fraction per tier in steady
state, index bytes, bytes written per update and QPS, with and without the collection. Kill: under
10% fewer bytes written at theta = 0.99.

**Extrapolation.** The gain depends on how much of the update stream hits rows younger than the
small tiers' capacity (128K to 1M rows), a property of the workload, not of N.

**Risks / reviewer.** "A background worker reading the heap holds back the horizon and evicts
cache" (short transactions, small tiers only). "Heap-specific" (guard on the heap table AM). "The
conflict horizon must be exact or standby queries die" (compute it as core does).

### Idea 6. Decide row identity by measurement: dense ctid-sorted rows with a 2-byte code, or TIN-style ctid slots

**Mechanism.** Baseline: section 3.4. Alternative: row position = heap page x 64 + (offset - 1),
with an escape for pages over 64 line pointers; then there is no map, block ids mean the same in
every segment, a block is one visibility-map bit, and merges never renumber.

**Why it could win.** The alternative removes the map (309 MB at 150M rows), all renumbering, and
the page-range arithmetic, and it may tighten bounds because blocks hold fewer rows (BMP uses 8-32
documents per block, `pruning.md`). The baseline keeps blocks dense, which is what makes multis
cheap. The binomial estimate in 3.4 says the alternative doubles the bytes of frequent terms under
today's encodings; the size work may change that.

**Expected gain.** Either a confirmed 2-byte map (saving 0.9 GB against u64 ids at 150M rows), or
the discovery that ctid slots cost under 25% in size and nothing in speed, which would simplify
most of section 3.

**Smallest experiment (E6).** Build the kernel index on 1M Wikipedia rows with row positions
spread as if R rows lived on each page, R = 8, 14, 32, 64 (R = 64 is today's layout). Report index
bytes, bytes per posting by term-frequency decile against the binomial prediction, and OR / AND /
COUNT QPS. Kill the alternative if R = 14 costs more than 25% in size or 10% in OR QPS.

**Extrapolation.** Occupancy per block depends on rows per heap page and term density, not on N.
Rows per page must be measured on the real tables (TOASTed text gives 100+ small tuples per page,
inline 600-byte rows about 13).

**Risks / reviewer.** "TIN already showed ctid-native ids win" (for TIN's two-level bitmaps; our
blocks are different, which is why this is measured).

### Smaller items

- Visibility-map-guided `ambulkdelete` (section 3.5): pass cost proportional to churn. Only worth
  building if VACUUM runs often enough for 3-7 s per pass to matter.
- Per-statement batching of log appends and a direct-to-segment path for bulk statements.
- `Cursor`: resumable traversal instead of doubling (also in `paradedb.md` F7).
- Cap scaled bounds at k1 + 1 (one line).
- E7, the Postgres check: a minimal access method on 1M rows with 8 readers and one writer at
  1,000 updates/s, reporting QPS loss, WAL bytes per update (`pg_stat_wal`, which in PG19 separates
  full-page-image bytes), index MB per query (`pg_statio_user_indexes`), standby replay with
  queries, and injection-point tests of I3 and I4. It is the only way to learn the per-page tax
  and it needs the paged-array decision first.

---

## 5. What a hostile expert reviewer would say

1. "Your read-under-write claim compares an in-process kernel against engines inside Postgres."
   E1 measures structure only; the claim to make is "structural overhead under x%", and E7 has to
   repeat it with buffers, WAL and processes.
2. "TIN's 14% is probably CPU sharing; you cannot beat that with a data structure." Correct; arm B
   of E1 separates the two, and the comparable TIN number is its +35-60% pages per query.
3. "Your segments are one contiguous buffer; Postgres pages are not." The volatile tier is
   contiguous; the durable tier needs the kernel's arrays to be read in 8,168-byte chunks, which is
   not designed yet and decides MB per query.
4. "A shared-memory memtable is a second buffer pool with its own crash and memory story." After a
   backend crash Postgres reinitialises shared memory, and the cache is derived from the log; the
   memory is bounded and visible.
5. "Generic WAL full-page images for every merge will swamp the WAL." Quantified in 3.7: 2-3 KB per
   update at TIN's index size, twice that at ours today. Size reduction is a write-path feature.
6. "The map-first argument is subtle; ParadeDB chose a lock for a reason." Hence the simulator with
   a must-fail control and injection-point tests before any COUNT number is published.
7. "Physical statistics mean scores are not repeatable and leak across row-level security."
   Everyone has the first; vchord rejects queries under RLS for the second, and we need a policy.
8. "Merge-time heap probes are bottom-up deletion with extra steps; the conflict horizon is where
   such code breaks standbys." Agreed; idea 5 is ranked fifth and is optional.
9. "64-row blocks sorted by ctid give up content ordering, which block-max pruning depends on."
   Open; section 3.4 records the tension and both experiments.
10. "None of the engines hit 1,000 updates/s; will you?" Unknown until E7. The index's share of an
    update is tens of microseconds of tokenizing plus one log append; the rest is Postgres.

---

## 6. Open questions

1. What exactly is PlanetScale's update workload: the statement, whether it changes the text
   column, how many clients, `synchronous_commit`? Their harness records WAL bytes; they are not
   published. Not found in the local benchmarker configuration either.
2. How does TIN's mutable segment store postings, and how much WAL does one insert write? Only
   "4 MiB or 16,384 documents" and "postings lists" are public.
3. What does a cached page access cost from an index AM on the target instances, and how should the
   kernel's flat arrays be chunked across 8 KB pages? Second-hand figures say 100-350 ns per page.
4. Is "a page with LP_DEAD items is never all-visible" guaranteed in Postgres 19 now that ordinary
   scans can set map bits? I verified the VACUUM side and the release note, not the pruning code
   path line by line.
5. How skewed are real update streams on text tables? Idea 5 and the choice of d depend on it.
6. Does content ordering inside segments pay for slower visibility tests? Needs `pruning.md`'s
   experiment plus E3(c).
7. How large is a document-log record with positions, and should it be compressed (front coding)?
8. Are dynamic background workers and dynamic shared memory available on the managed services we
   care about, and with what limits?
9. Should k1 and b stay baked into bound bytes? TIN reads them at query time.
10. Do users need snapshot-stable scores, and what should happen under row-level security?
11. For multi-node use, is one extra round trip for global statistics acceptable, or should shards
    gossip them?
12. What is the radix TID store's lookup cost per callback? It sets the VACUUM budget.

---

## 7. Sources

Web, fetched and read on 2026-11-20:

Postgres
- Index AM functions: https://www.postgresql.org/docs/current/index-functions.html
- Index AM structure: https://www.postgresql.org/docs/current/index-api.html
- Index scanning: https://www.postgresql.org/docs/current/index-scanning.html
- Index locking: https://www.postgresql.org/docs/current/index-locking.html
- HOT: https://www.postgresql.org/docs/current/storage-hot.html
- Visibility map: https://www.postgresql.org/docs/current/storage-vm.html
- Generic WAL: https://www.postgresql.org/docs/current/generic-wal.html and
  https://doxygen.postgresql.org/generic__xlog_8c_source.html
- Custom resource managers: https://www.postgresql.org/docs/current/custom-rmgr.html
- Hot standby conflicts: https://www.postgresql.org/docs/current/hot-standby.html
- Custom scan providers: https://www.postgresql.org/docs/current/custom-scan-path.html,
  https://www.postgresql.org/docs/current/custom-scan-plan.html
- GIN: https://www.postgresql.org/docs/current/gin.html ; field report
  https://iamsafts.com/posts/postgres-gin-performance/
- Release 17: https://www.postgresql.org/docs/17/release-17.html ;
  https://www.postgresql.org/about/news/postgresql-17-released-2936/
- Release 18: https://www.postgresql.org/docs/current/release-18.html ;
  https://www.postgresql.org/about/news/postgresql-18-released-3142/ ;
  https://pgpedia.info/postgresql-versions/postgresql-18.html
- Release 19: https://www.postgresql.org/docs/release/19.0/ ;
  https://habr.com/en/companies/postgrespro/articles/1094472/
- Read stream in btree vacuum: https://github.com/postgres/postgres/commit/c5c239e26e3876c05b3a2c5e8989817fd38ceed1
- Index prefetching: https://commitfest.postgresql.org/patch/4351/ ;
  https://speakerdeck.com/peterg/update-on-index-prefetching
- vacuumlazy.c: https://github.com/postgres/postgres/blob/master/src/backend/access/heap/vacuumlazy.c
- nbtxlog: https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtxlog.c ;
  https://github.com/postgres/postgres/blob/92268b35d04c2de416279f187d12f264afa22614/src/include/access/nbtxlog.h
- standby.c: https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/standby.c
- relscan.h: https://doxygen.postgresql.org/relscan_8h_source.html ; genam.h:
  https://doxygen.postgresql.org/genam_8h_source.html ; tableam.h:
  https://github.com/postgres/postgres/blob/master/src/include/access/tableam.h
- bufmgr.c: https://github.com/postgres/postgres/blob/master/src/backend/storage/buffer/bufmgr.c ;
  reading notes with the vmcache figure:
  https://aviavni.github.io/database-learning-path/topics/06-buffer-pool/reading-postgres-bufmgr.html
- CREATE INDEX CONCURRENTLY walk-through:
  https://hgryoo.dev/knowledge-docs-site/code-analysis/postgres/postgres-index-creation/

Engines
- TIN: https://planetscale.com/blog/introducing-tin ;
  https://planetscale.com/blog/anatomy-of-a-postgres-search-engine ;
  https://planetscale.com/docs/postgres/search/operations ;
  https://planetscale.com/docs/postgres/search/reference/indexes ;
  https://planetscale.com/docs/postgres/search/reference/limitations ;
  https://planetscale.com/docs/postgres/search/reference/settings
- ParadeDB: https://www.paradedb.com/blog/lsm-trees-in-postgres ;
  https://www.paradedb.com/blog/increased-write-performance
- pg_textsearch: https://github.com/timescale/pg_textsearch/blob/main/ARCHITECTURE.md ;
  https://github.com/timescale/pg_textsearch/blob/main/docs/memtable_v2.md ;
  https://github.com/timescale/pg_textsearch/blob/main/docs/memtable_cache.md ;
  https://github.com/timescale/pg_textsearch/releases/tag/v1.3.0 ;
  https://github.com/timescale/pg_textsearch/pull/406 ;
  https://github.com/timescale/pg_textsearch/issues/378
- vchord_bm25: https://vchord.pgsty.com/blog/release/vchord-bm25-1.0.0/ ;
  https://vchord.pgsty.com/docs/bm25/usage/indexing/
- MySQL InnoDB full-text: https://dev.mysql.com/doc/refman/8.4/en/innodb-fulltext-index.html
- Lucene / Elasticsearch: https://lucene.apache.org/core/10_3_1/core/org/apache/lucene/index/TieredMergePolicy.html ;
  https://blog.mikemccandless.com/2011/06/lucenes-near-real-time-search-is-fast.html ;
  https://blog.mikemccandless.com/2017/07/lucene-gets-concurrent-deletes-and.html ;
  https://www.elastic.co/blog/lucenes-handling-of-deleted-documents ;
  https://www.elastic.co/docs/manage-data/data-store/near-real-time-search ;
  https://www.elastic.co/guide/en/elasticsearch/reference/8.19/index-modules-translog.html
- LinkedIn Galene: https://engineering.linkedin.com/search/did-you-mean-galene
- turbopuffer: https://turbopuffer.com/blog/fts-v2-postings ; https://turbopuffer.com/blog/fts-v2
- DuckDB: https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/storage/storage_info.hpp ;
  https://github.com/duckdb/duckdb/blob/f8f27ba8/src/storage/table/row_version_manager.cpp ;
  https://duckdb.org/docs/2.0/internals/vector

Papers
- Busch et al., "Earlybird: Real-Time Search at Twitter", ICDE 2012:
  https://cs.uwaterloo.ca/~jimmylin/publications/Busch_etal_ICDE2012.pdf
- Asadi, Lin, Busch, "Dynamic Memory Allocation Policies for Postings in Real-Time Twitter
  Search", 2013: https://arxiv.org/abs/1302.5302
- Lester, Moffat, Zobel, "Efficient online index construction for text databases", TODS 2008:
  https://doi.org/10.1145/1386118.1386125 (abstract); mechanics via Gurajada and Kumar, "On-line
  index maintenance using horizontal partitioning", CIKM 2009:
  https://sairamgv.github.io/data/p435-gurajada.pdf
- Buttcher, Clarke, Lushman, "Hybrid Index Maintenance for Growing Text Collections", SIGIR 2006:
  https://plg.uwaterloo.ca/~claclark/sigir2006_hybrid_index_maintenance_2.pdf
- Margaritis, Anastasiadis, "Incremental Text Indexing for Fast Disk-Based Search", TWEB 2014:
  https://www.cs.uoi.gr/~stergios/publications/margaritis-tweb2014.pdf
- Moffat, Mackenzie, "Efficient Immediate-Access Dynamic Indexing", IPM 2023:
  https://arxiv.org/abs/2211.06030 ; "Immediate-Access Indexing Using Space-Efficient Extensible
  Arrays", ADCS 2022: https://dl.acm.org/doi/fullHtml/10.1145/3572960.3572984
- Mackenzie, Moffat, "Cost-Effective Updating of Distributed Reordered Indexes", ADCS 2021:
  https://dl.acm.org/doi/fullHtml/10.1145/3503516.3503528
- Dayan, Idreos, "Dostoevsky", SIGMOD 2018: http://nivdayan.github.io/dostoevsky.pdf
- Wang, Athanassoulis, "CUBIT: Concurrent Updatable Bitmap Indexing", PVLDB 18(2), 2024:
  https://www.vldb.org/pvldb/vol18/p399-athanassoulis.pdf
- Athanassoulis, Yan, Idreos, "UpBit", SIGMOD 2016: https://dl.acm.org/doi/10.1145/2882903.2915964
- Heman et al., "Positional Update Handling in Column Stores", SIGMOD 2010:
  https://ir.cwi.nl/pub/16172/16172D.pdf
- From memory, not re-read: Bentley and Saxe, "Decomposable searching problems I:
  static-to-dynamic transformation", J. Algorithms 1(4), 1980; Overmars, "The Design of Dynamic
  Data Structures", LNCS 156, 1983; Chazelle and Guibas, "Fractional cascading", Algorithmica 1986.

Local files (read-only):
- `/Volumes/ExternalData/repos/bitbm25/src/collection.rs`, `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`,
  `/Volumes/ExternalData/repos/bitbm25/README.md`
- `/Volumes/ExternalData/repos/_ext/paradedb/index_write/src/postgres/insert.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/index_write/src/postgres/delete.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/benchmarks/datasets/stackoverflow/dirty.sql`
- `/Volumes/ExternalData/repos/_ext/paradedb-benchmarker-cfg/stackexchange/` (no update workload found)
