# The Postgres storage seam: reading a flat-array kernel through 8 KB buffers

Agent: pg-storage-seam. Date: 2026-11-20. Scope: what it costs to read the bitbm25 kernel's
immutable segments through the Postgres buffer manager, how other engines do it, what is legal,
the fixed per-query floor of a custom scan, and how many pages our kernel would touch per query at
150M rows under three on-page layouts.

Tags: **[V]** verified (I read the primary source or the code and it says this), **[L]** likely
(secondary source, a third party's own measurement that I read in its primary document but nobody
reproduced, or a strong inference), **[U]** unverified, **[E]** my estimate or arithmetic.
Nothing was built or benchmarked here. Postgres code was read at `REL_18_STABLE` and
`REL_19_STABLE` (bufmgr.c in full-text form, searched and read by function; other files by header
and by the functions quoted). Stannum's `tin-shape.md` (2,653 lines) was searched and read in the
sections on storage costs, per-query overhead, the server path and pins (lines 905-1000,
1030-1180, 2004-2125, 2195-2300), not end to end; `segmented-storage.md` and `benchmarks.md` were
read in full. Stannum is AGPL-3.0: I read its documents only, no code.

Earlier notes this extends: `paradedb.md` (open question 8, idea 3), `oltp.md` (sections 2.1,
3.8, open question 3), `tin.md` (2.4, 2.10), `simd-hw.md` (open question 8), `math.md` (scaling
exponents). Facts already established there are referenced, not repeated.

---

## 1. Summary

1. **A cached page access through `ReadBuffer` is 4 atomic operations (6 with a share content
   lock) plus a hash probe plus bookkeeping in Postgres 18, and 4 (5) in Postgres 19; the hinted
   path is 2 in both, but PG 18's holds the header spinlock.** PG 18 hit path: tag hash, buffer-mapping partition
   LWLock (shared), dynahash lookup, compare-and-swap pin, LWLock release, private-refcount entry
   (an 8-entry array, then a dynahash), resource-owner remember, four statistics counters; a share
   content lock adds an LWLock acquire and release; unpin is another CAS loop. PG 19 moved the
   content lock into `BufferDesc.state`, releases lock and pin in one atomic subtraction, unpins
   with an atomic subtraction, made `ReadRecentBuffer` spinlock-free, and replaced the
   private-refcount overflow dynahash with a simplehash plus a one-entry cache. [V]
2. **The only measurement at our target scale puts one pin and release at about 1,300 to 2,000
   cycles on an i7i hyperthread** (0.4 to 0.6 microseconds at 3.2 GHz): 1,400 cycles of
   bookkeeping plus 600 of cache misses, 3,600 to 7,700 times per query, 3 to 10% of a query's
   cycles, for the open TIN clone on 150M rows with 24 GB of shared buffers. Its server costs 1.5
   to 1.8 times the cycles of its in-process replay and 7 to 28% more instructions. [L]
3. **Three thresholds shape the pin budget**: more than 8 pins held at once leaves the
   private-refcount array (PG 18: a dynahash lookup on every pin and unpin, measured at 3% of a
   conjunction's CPU); the resource owner's inline array is 32; the fair share per backend is
   `NBuffers / (MaxBackends + auxiliary processes)`, about 21,000 at 24 GB and about 110 at the
   128 MB default. Holding too few is worse: 4 held pins meant 3 to 7 times as many pin calls. [V
   for the code, L for the measurements]
4. **Everybody who is fast reads immutable pages with a pin and no content lock, in place.**
   ParadeDB's `ImmutablePage` is "UNLOCKED but still pinned"; Stannum reads "in place from
   shared-buffer pages it holds pinned" because copying into per-backend caches was 2.4 times
   slower; pg_textsearch has a zero-copy `tp_segment_get_direct`. Postgres's own README rule 2
   blesses pin-only access to data that cannot change. [V]
5. **`ReadRecentBuffer` with a remembered buffer id is the standard shortcut**, used by ParadeDB
   (backend table of 65,536 slots) and Stannum (a shared table in a named DSM segment: hit rate 38
   to 78% with a backend table, 96 to 99% shared; 5 to 10% less CPU, 6% more QPS). In PG 18 and
   earlier it takes the buffer-header spinlock, does not raise the usage count, and does not
   count in `pg_statio`; PG 19 fixed the first two. [V, L for the measurements]
6. **The public "MB per query" metric is a count of `ReadBuffer` calls, not of bytes or distinct
   pages.** It is `(idx_blks_read + idx_blks_hit) x 8 KiB / queries`. A pin taken through
   `ReadRecentBuffer` does not increment those counters unless the extension does it by hand
   (ParadeDB does). Anything mirrored outside shared buffers is invisible to it. We must report
   both, or a reviewer will say we moved the work off the meter. [V]
7. **The legal envelope is narrow but sufficient**: standard pages (24-byte header, 8,168 payload
   bytes, checksums on by default since PG 18), generic WAL (`MAX_GENERIC_XLOG_PAGES` pages per
   record, 4 [L]; nothing useful between `pd_lower` and `pd_upper`), full-page images for new pages, `bulk_write.c` only for a
   relation nobody else can see, `ExtendBufferedRelBy` for runs of consecutive blocks, DSM registry
   for shared mirrors (PG 17 segments, PG 19 DSA and dshash; entries cannot be removed; huge pages
   only through `min_dynamic_shared_memory`), no pins across transactions. Mirrors must be derived
   state: redo never touches them. [V]
8. **The fixed floor is small if we keep it small.** TIN is reported to plan in 0.55 ms over 39
   buffers; the clone plans in 0.04 to 0.08 ms over 15 buffers once warm (first query of a
   connection: 33 ms and 8,700 buffers); a bare primary-key SELECT over TCP with planning is 14.5
   microseconds on a Zen 5 desktop. On Wikipedia-scale COUNTs TIN spends 0.78 ms of vCPU per query
   in total, so its plan time is most of its cheap queries. [L]
9. **Page arithmetic at 150M rows [E]**: chunking today's 17 flat arrays into pages and keeping
   today's algorithm costs about 1,800 pages (14 MiB) for a two-keyword OR, 5,000 (39 MiB) for
   three terms with one common word, and 27,000 (214 MiB) for an eight-word span with five
   stopwords, against TIN's 2,700 to 4,000 (default) and 4,400 to 13,600 (full scoring). A
   superblock bound directory plus payload co-located per term brings the first two to 360 and
   830 pages (3 and 6.5 MiB). The stopword case stays at 10,000 to 11,500 pages unless the dense
   terms of one block share a page or fewer blocks are opened.
10. **Exact document lengths are the largest page consumer of ranked queries in every paged
    engine measured**: 83% of ParadeDB's page accesses before per-posting norms, 161 of 218 pages
    for a ranked disjunction in the TIN clone at 1M rows. Our `dl` array costs one page per opened
    block: 235 of 360 to 830 pages in the model. Deferring exact lengths to finalists is the
    cheapest page win after the directory. [V, L, E]

---

## 2. Findings

### 2.1 What one cached page access does (code, PG 18.6 and 19.0)

Source: `src/backend/storage/buffer/bufmgr.c` at `REL_18_STABLE` and `REL_19_STABLE`,
`src/backend/storage/buffer/README`. All [V] unless tagged.

**`ReadBuffer` hit, PG 18** (`ReadBuffer` -> `ReadBufferExtended` -> `ReadBuffer_common` ->
`StartReadBuffer` -> `PinBufferForBlock` -> `BufferAlloc`):

1. `ResourceOwnerEnlarge`, `ReservePrivateRefCountEntry` (scan of an 8-entry array for a free
   slot; when full, an entry is moved into `PrivateRefCountHash`, a dynahash).
2. `InitBufferTag`, `BufTableHashCode` (hash of the 20-byte tag), `BufMappingPartitionLock`.
3. `LWLockAcquire(partition, LW_SHARED)`: one atomic on a line shared by every backend that maps
   to the same one of 128 partitions [L for 128: dbinternals.dev summary of `buf_internals.h`].
4. `BufTableLookup`: dynahash probe, a dependent pointer chase (bucket, element).
5. `PinBuffer`: `GetPrivateRefCountEntry` (array scan, then `hash_search` if anything ever
   overflowed), `NewPrivateRefCountEntry`, a CAS loop on `buf->state` that raises refcount and
   usage count, `ResourceOwnerRememberBuffer`.
6. `LWLockRelease(partition)`: a second atomic.
7. Counters: `pgBufferUsage.shared_blks_hit`, `pgstat_count_buffer_read(rel)`,
   `pgstat_count_buffer_hit(rel)`, `pgstat_count_io_op(IOOP_HIT)`.

`LockBuffer(BUFFER_LOCK_SHARE)` and its release are an LWLock acquire and release on the content
lock. `UnpinBuffer`: `ResourceOwnerForgetBuffer`, `GetPrivateRefCountEntry` again, and a CAS loop
("Since buffer spinlock holder can update status using just write, it's not safe to use atomic
decrement here; thus use a CAS loop"), then `ForgetPrivateRefCountEntry`.

**Atomic operations per access** (uncontended; my count from the code):

| Path | PG 18 | PG 19 |
|---|---|---|
| `ReadBuffer` + `ReleaseBuffer` (pin only) | 4: partition lock x2, pin CAS, unpin CAS | 4: partition lock x2, pin CAS, unpin `fetch_sub` |
| + share content lock (`LockBuffer`, `UnlockReleaseBuffer`) | 6 | 5: lock CAS on `buf->state`; unlock and unpin are one `sub_fetch` |
| `ReadRecentBuffer` + `ReleaseBuffer` | 2 plus a held spinlock: `LockBufHdr`, plain-write unlock in `PinBuffer_Locked`, unpin CAS | 2: unlocked tag compare, pin CAS, tag recheck, unpin `fetch_sub` |

**PG 19 changes** [V]:

- "bufmgr: Implement buffer content locks independently of lwlocks" (commit `fcb9c97`,
  2026-01-15): lock state lives in `BufferDesc.state` (now 64-bit); a share-exclusive level is
  added; "Buffer locks are by far the most frequently taken locks"; the message names future
  "long-lived 'super pinned & locked' pages".
- "bufmgr: Make UnlockReleaseBuffer() more efficient" (`f39cb8c`, 2026-03-27): "releasing the lock
  and unpinning the buffer can be implemented as a single atomic operation ... I e.g., see a ~20%
  improvement for pipelined readonly pgbench on an older two socket machine."
- "bufmgr: Allow some buffer state modifications while holding header lock" (2025-11-06): "release
  buffer pins with a single atomic-sub operation".
- "Improve ReadRecentBuffer() scalability" (2025-10-08): the old code "used the spinlock ... that
  made it less scalable than PinBuffer()"; the new one uses `PinBuffer(..., skip_if_not_valid)`;
  "this fixes ReadRecentBuffer()'s failure to bump the usage count".
- Private refcounts: a separate `PrivateRefCountArrayKeys[8]`, a one-entry cache
  (`PrivateRefCountEntryLast`: "It's very common to look up the same buffer repeatedly"), and the
  overflow table is a `simplehash` keyed with `murmurhash32`. The entry also records the content
  lock mode, so lock cleanup rides on the same structure.
- Release notes: wait events renamed (`BufferPin` -> `BufferCleanup`; `BufferContent` replaced by
  `BufferShared`, `BufferShareExclusive`, `BufferExclusive`); the free list is gone (clock sweep
  only); index AM handlers must return a static `IndexAmRoutine`; `get_relation_info_hook` is
  replaced by `build_simple_rel_hook`; new `planner_setup_hook`, `planner_shutdown_hook`;
  `ShmemRequestStruct()`; `pg_dsm_registry_allocations`; AVX2 page checksums. `amgetbatch` is not
  in 19.

**Rules that bind us** (README) [V]:

- "one must 'hold a pin on' a buffer ... before being allowed to do anything at all with it."
- "It is considered OK to hold a pin for long intervals ... normal operations never wait for a
  page's pin count to drop to zero. ... Pins may not be held across transaction boundaries."
- Rule 1: scanning a page for tuples needs a pin and a content lock. Rule 2: once a tuple is known
  to be visible "one may drop the content lock, yet continue to access the tuple's data for as
  long as one holds the buffer pin." Pin-only reading of bytes that no one will change is
  therefore an existing pattern, not an invention.
- Generic WAL redo "will acquire exclusive locks to buffers in the same order as they were
  registered" (docs 64.1): exclusive, not cleanup locks, so a pin held by a standby query never
  blocks replay, and replay never waits for it.

**Pin limits** [V]: `REFCOUNT_ARRAY_ENTRIES` is 8 ("64 bytes, about the size of a cache line").
`MaxProportionalPins = NBuffers / (MaxBackends + NUM_AUXILIARY_PROCS)`; `GetPinLimit()` returns
it; `GetAdditionalPinLimit()` assumes the array is full and subtracts
`PrivateRefCountOverflowed + 8`; `LimitAdditionalPins()` always allows one. These limit batch
operations (read streams, relation extension); plain `ReadBuffer` is limited only by running out
of unpinned buffers. My arithmetic: 24 GB of shared buffers and about 146 backend slots give
about 21,500; the 128 MB default gives about 112; a 16 MB test cluster gives 14. A kernel that
needs more than about 12 pins at once will be over its share on small clusters, so it needs a
copy-out mode.

**Read streams** (`read_stream.c`, PG 18) [V]: "When no I/O is necessary, there is no benefit in
looking ahead more than one block. This is the default initial assumption"; distance grows when
blocks need I/O and shrinks on hits; reads are merged up to `io_combine_limit`; the queue is
bounded by `max_pinned_buffers` and splits "because of the per-backend buffer limit". Core uses
them on index relations (btree, GiST, SP-GiST vacuum in 18; hash, GIN, bloom in 19), and
VectorChord uses them on index pages at query time on PG 17 and 18. They are an I/O device: for
cached pages they add a callback and a queue slot per page and save nothing ("For indexes much
smaller than the memory, there is almost no difference among the three prefetch modes",
VectorChord docs).

### 2.2 Measured costs

**The TIN clone (Stannum), 150M Stack Exchange rows, PG 18.6, 24 GB shared buffers** [L: its own
measurements, read in `docs/architecture/tin-shape.md`]:

| Quantity | Value |
|---|---|
| Pages pinned per query (conjunction / disjunction / phrase), 14 segments | 2,600 / 8,100 / 3,700 at the storage-cost stage; 3,191 / 6,318 / 4,264 later ("against TIN's 2,688, 3,968 and 3,584") |
| `full_score` disjunction | 25,282 pages per query against 7,895 for default scoring (replay, 400 queries, before its later cuts) |
| One `ReadRecentBuffer` pin and release, x86 | "about 1,400 cycles of bookkeeping ... and about 600 of cache misses (the hint bucket, the descriptor, the page header), 3,600 to 7,700 times a query"; elsewhere "about 1,300 cycles a pin in the server" |
| Share of cycles | "pins and the buffer manager 6.8% of the mixed workload on the Mac (7.5% of an x86 conjunction, 3.3% of a disjunction, plus 2-3% of first touches of the hint, descriptor and page-header lines), the planner 0.9%, the executor 0.8%, the kernel 0.4%" |
| `ReadBuffer` fallback | "buffer mapping hash and partition lock: 4.4% of the mixed workload's samples, 7.7% of a conjunction's" before the shared hint table |
| Hint hit rate | backend table of 2^18 direct-mapped entries: 38% / 59% / 78%; shared table ("a named dynamic shared memory segment of 8 bytes per shared buffer, 32 MB at 24 GB; no shared_preload_libraries needed"): 96% / 98% / 99%, "backend CPU per query -10% / -5% / -5%, 6% more queries per second" |
| Pins held at once | 560 / 1,140 / 820 (up to 8,192) "overflowed PostgreSQL's per-backend array of eight private pin counts into a hash table ... (3% of a conjunction's backend CPU, 1.8% of a disjunction's), and its resource owner's array of 32 likewise"; now 37 / 45 / 58 held at 1 to 4% more pins. "Holding fewer, 4 say, pinned 3 to 7 times as many pages." |
| Copy instead of in place | copying into per-backend 8 KiB chunks: "some 15,000 pages a query (2.4x fewer queries per second)" |
| Reads straddling two pages | containers 5.3 to 5.7% of payload reads (1,450 / 4,450 / 1,650 per query); "The copies cost little ...; the second pin is the larger part." Padding every unit of at most 1 KiB costs 0.9% of the index and removes 63% of them; up to 4 KiB, 1.2%, all of them |
| Server against in-process replay | "the server retires 24% more instructions per conjunction, 7% per disjunction and 28% per phrase, and costs 1.5 to 1.8 times the cycles: the walk itself runs slower inside the server (shared buffers a page at a time on 4 KB kernel pages, a loaded module's code) and, on x86, on a hyperthread" |
| Instructions per cycle | i7i hyperthread 1.45 to 1.68; the same code alone on an r7i core 2.6; Apple M4 class 3.7 to 4.1; "SMT adds 10 to 20% of core throughput" |
| No huge pages in the benchmark containers | "one dTLB miss per page pinned and 2.6 to 3.9% of cycles in page walks, for TIN as for us" |
| Backend CPU per query after these fixes | conjunction 10.80 ms, disjunction 37.8 ms, phrase 14.3 ms; 345 QPS at eight clients (local) |
| Bypassing bufmgr with its own CAS on the buffer header (`own_pin`) | instructions -3.9 to -6.2%, cycles -5 to -7% |
| Concurrency, 1 to 8 clients | CPU per query flat; "Nothing in the buffer mapping partitions, the shared hint table ..., the private reference-count hash or the allocator contends; the one shared line visible is the buffer header's spinlock in ReadRecentBuffer (1.2 to 1.9% on x86)" |

Where the "100 to 350 ns" and "2,000 cycles" figures in our notes meet: 2,000 cycles at 3.2 GHz
is 625 ns on a hyperthread with three cold lines; 1,300 is 400 ns. The 336 ns is a different
thing, below.

**vmcache, Table 2** (Leis et al., SIGMOD 2023; AMD EPYC 7713) [V]: random 4 KB page access over
128 GB: plain read 3.3 instructions, 1.0 cache miss, 219 ns; hash-table translation 27.9
instructions, 2.6 misses, 336 ns. Over a 32 KB (cache-resident) set: 1.6 ns against 10.7 ns.
"our hash table implementation is not synchronized, and the shown overhead is therefore actually a
lower bound for the true cost of any hash table based design." So translation alone is at least 9
ns hot and 117 ns cold; Postgres's synchronized, accounted path is 3 to 5 times that.

**Hot shared buffers under many clients** [V, pgsql-hackers]: Tomas Vondra, May 2025, pgbench
plain index scans at 64 to 96 clients (0.7M and 0.6M TPS): "28.85% PinBuffer, 22.61%
UnpinBufferNoOwner, 9.67% BufferGetLSNAtomic". Andres Freund, 2023: `ReadRecentBuffer` for the btree root "About 7% in a
concurrent, read-only pgbench that utilizes batches of 10"; Thomas Munro: "a solid clue that we
could do much better than this with a (yet to be designed) longer-lived pin scheme". The lesson
for us is about pages that every query of every backend pins (a metapage, the top of a lexicon,
a bound directory): the cost is the shared cache line of the buffer header, not the lookup.

**Engines that go through pages per item** [V]:

- pgvector: every HNSW element and every neighbour list is `ReadBuffer` + `LockBuffer(SHARE)` +
  `UnlockReleaseBuffer` (`src/hnswutils.c`, `HnswLoadElementImpl`, `HnswLoadNeighborTids`).
- "Are There Fundamental Limitations ..." (ICDE 2024), PASE against Faiss, same parameters, all in
  memory: IVF_FLAT search on SIFT1M spends 2.01 ms (23.5%) in "Tuple Access" where Faiss spends
  0.06 ms; HNSW build spends 46% of `SearchNbToAdd` in tuple access; HNSW search is 2.2 to 7.3
  times slower, "mainly due to the tuple access". Root cause 2: "Directly accessing data ...
  without going through the buffer manager and page-based indirection is critical when the entire
  vector data and indexes are stored in memory."
- "Fast Vector Search in PostgreSQL: A Decoupled Approach" (CIDR 2026): the index lives outside
  Postgres pages; only (VID, TID) "status pages" are WAL-logged. 2.9 to 3.5 times pgvector on
  HNSW, 6.5 to 8.9 times on IVF_FLAT, with "the constant overhead (around 0.8ms) to parse SQL and
  retrieve rows from the heap table". The paper says nothing about physical replication, base
  backups or managed services, which is exactly what leaving the relation costs (section 2.5).

### 2.3 What the statistics count, and the "MB per query" trap

- The public number is `(idx_blks_read + idx_blks_hit) x 8 KiB / completed queries` from
  `pg_statio_user_indexes`, with warm-up traffic in the numerator [L: Stannum's `benchmarks.md`
  section "MB per query"; `tin.md` 2.4].
- Those counters are incremented in `PinBufferForBlock` (`pgstat_count_buffer_read`,
  `pgstat_count_buffer_hit`). `ReadRecentBuffer` increments only `pgBufferUsage.shared_blks_hit`
  (the `EXPLAIN (BUFFERS)` number) [V, bufmgr.c PG 18 and 19].
- ParadeDB therefore counts by hand after a hinted pin: "Counts a hit as `PinBufferForBlock`
  counts one, beyond `pgBufferUsage.shared_blks_hit`, which `ReadRecentBuffer` counts itself: the
  relation's fetched and hit blocks, the I/O hit, and the vacuum cost"
  (`/Volumes/ExternalData/repos/_ext/paradedb/storage/src/postgres/storage/recent_buffer.rs`,
  `count_hit`) [V].
- Consequences [E]: the metric counts accesses, so re-pinning one page five times is five pages;
  holding a pin while a cursor stays on a page is one. A structure mirrored in shared or backend
  memory reads zero. Two engines doing identical work can differ by a large factor on this
  column. We should publish three numbers per query: counted buffer accesses (comparable with
  TIN's), distinct index pages, and bytes read from mirrors.

### 2.4 How engines with large immutable structures read them

**ParadeDB pg_search** (local tree, commit `383176d`, 2026-11-17) [V]:

- A segment file is a `LinkedBytesList`: data pages with the bytes in the line-pointer area and
  `next_blockno`, `xmax` in the special area; a compressed block list with a directory maps a
  block ordinal to a block number (`storage/blocklist.rs`, `linked_bytes.rs`).
- Reads: `get_bytes_range` computes the block ordinal by division; a range inside one page is a
  zero-copy slice of the page; a range across pages is copied into a `Vec`. Each open file keeps
  an LRU of 16 blocks (`BLOCK_CACHE_SIZE = 16`), and each cached block is an `ImmutablePage`,
  which owns a pin. So a reader holds up to 16 pins per open component per segment [E for the
  consequence: well past 8 with several components and segments].
- `Buffer::into_immutable_page`: "Converts this Buffer into an ImmutablePage, which is UNLOCKED
  but still pinned. SAFETY: Must only be used with Buffers representing immutable data, which
  will not be changed until all pins are dropped and/or a transaction horizon has passed (as
  enforced by the FSM, for example)." (`storage/buffer.rs`)
- `recent_buffer.rs`: "A backend-local table maps (relation file, block) to a buffer id. An entry
  is a hint: `ReadRecentBuffer` pins the buffer only while it is valid and still tagged with the
  block, and otherwise the read is `ReadBufferExtended`'s." 65,536 direct-mapped slots of 20
  bytes (1,280 KiB per backend).
- New blocks: `ExtendBufferedRelBy` with a `BAS_BULKWRITE` strategy (`storage/utils.rs`).

**pg_textsearch** (`src/segment/io.h`, `pagemapper.h`, ARCHITECTURE.md) [V]:

- "Segments store data as a logical contiguous byte stream, but physically the data is spread
  across multiple Postgres pages." `SEGMENT_DATA_PER_PAGE = BLCKSZ - SizeOfPageHeaderData`
  (8,168); logical page = offset / 8,168 through a `page_map` array loaded into backend memory at
  segment open from page-index pages.
- A reader keeps the header buffer and one "current data page" pinned, plus two pins for the
  split ctid arrays. `tp_segment_get_direct` returns a pinned buffer and a pointer; blocks that
  span a page fall back to a copy; a `force_copy` flag exists to "avoid retained pins across many
  iterators"; BMW pre-loads each term's skip entries into backend memory. Whether direct access
  holds a content lock was not checked [U].
- The shared-memory structure is the memtable cache only (dshash term -> posting list in a DSA,
  `pg_textsearch.memory_limit`), derived, built by readers, dropped at spill; "Standbys read the
  on-disk chain."

**Stannum** (`segmented-storage.md`, `tin-shape.md`) [L]:

- "Every page is a standard PostgreSQL page whose special area names its kind"; a segment is an
  immutable blob on run pages with a page table; a run page's data starts at byte 28.
- Reads are spans over a `LazyBlob`: "a range on one page is a slice of the page, which the run
  source pins ... and keeps pinned until the span ends; a range across a page boundary is copied
  into a stitch buffer". A ranked walk releases after each group except "the 24 pages read last".
- Per-backend caches for parsed metadata only (dictionary index, page tables, decoded dead
  lists, memoized term lookups): `stannum.reader_cache_mb` 384 MiB, `read_cache_mb` 64 MiB. Its
  cautionary tale: decoded dead lists at 16 to 24 bytes per dead row "in every backend: after
  VACUUM published 45 million dead rows of 150 million, eight query backends each held about a
  gigabyte and the server ran out of memory."
- "The layout is sized for an index larger than shared buffers, where the cost of a query is the
  pages it reads."
- ADRs: 0003 and 0004 (postings and ranking by document ordinal) are superseded by 0005,
  "Address postings by heap ctid, in TIN's shape (footer, payload, TF tail, DL sidecar,
  liveness)" [V, `docs/adr/README.md`].
- Durability: generic WAL; "nothing the on-disk meta page references changes before the meta page
  records the change"; a custom resource manager only for the removal-horizon record, and only
  when preloaded; "The free space map is not WAL-logged either. After a crash, or on a promoted
  standby, pages freed since the map was last written are FREE but unlisted".

**VectorChord** [V docs, L for DeepWiki details]: tuples carry an 8-byte tag and are deserialized
in place; "FrozenTuple" batches quantized vectors for 32-wide SIMD scans; three I/O modes
(`read_buffer`, `prefetch_buffer` with a window of 32, `read_stream` on PG 17 and 18);
`build.pin` copies the hot upper levels of the index into dynamic shared memory for the parallel
build ("build.pin = 2 means the hot portion of the index is cached in memory"). That is a
precedent for a DSM mirror of immutable upper levels, at build time only.

**TIN** [L]: "keeps nothing across executions" (Stannum's probes); 2,688 / 3,968 / 3,584 counted
accesses per conjunction / disjunction / phrase in default mode, 4,352 / 13,568 / 4,736 with full
scoring (arithmetic on PlanetScale's MB per query). Its pin path is not public.

### 2.5 What is legal and safe for immutable segment sections

| Technique | Checkpoint | Base backup, checksums | Hot-standby replay | Crash recovery | Verdict |
|---|---|---|---|---|---|
| Pin-only reads of write-once pages | The writer of the page image takes a share (PG 19: share-exclusive) lock; no conflict | Not involved | Redo of a new segment touches pages no reader can reach; redo on mutable pages takes an exclusive lock, so readers of mutable pages must take the share lock; page reuse must be preceded by a conflict record | No readers exist | Safe if three invariants hold: pages are written once, published after they are written, reused only past the horizon. Precedents: README rule 2, ParadeDB, Stannum [V] |
| Standard pages, payload after the 24-byte header | Flushed and checksummed by core | Checksums are on by default from PG 18 ("Change initdb default to enable data checksums") and are "verified each time the page is read"; a page written with a bad header or checksum fails reads and verification | Replayed by core without our code | Full-page images repair torn writes | Required. Payload 8,168 bytes (pg_textsearch), or less with a special area. With generic WAL "there is no useful data between pd_lower and pd_upper", so `pd_lower` must sit after the payload [V] |
| Generic WAL for mutable pages (manifest, delete bits) | Normal | Normal | No extension code needed; exclusive locks in registration order | Normal | At most `MAX_GENERIC_XLOG_PAGES = XLR_NORMAL_MAX_BLOCK_ID` pages per record (4 [L]); byte-diff deltas [V] |
| `log_newpage` / `GENERIC_XLOG_FULL_IMAGE` for new segment pages | One image per page, ever, because the page is never modified again | Normal | Normal | Normal | Index bytes are written twice (page and WAL). ParadeDB, pg_textsearch and TIN ("end-of-build WAL pass") all pay this [V, `paradedb.md`, `oltp.md`] |
| `bulk_write.c` (PG 17+) | "register the relation for fsyncing at the next checkpoint ourselves"; fsyncs itself if a checkpoint started meanwhile | Sets checksums in place | Pages logged with `log_newpages`, up to `XLR_MAX_BLOCK_ID` per record | Replayed | Only when "no other backends access the relation while we are loading it": CREATE INDEX and REINDEX builds, not merges into a live index. "the pages will need to be re-read into shared buffers on first use" [V] |
| `ExtendBufferedRelBy` extents | Normal | Zero pages past a crash are legal new pages | Extension is not WAL-logged by itself; the page images are | Unpublished pages leak until reclaimed | Consecutive blocks within one call; "may end up being extended by a smaller number of pages"; capped by `LimitAdditionalPins`. Other backends' extensions interleave between calls [V] |
| Backend-local caches of parsed immutable metadata | Not involved | Not involved | Built from pages the standby itself read | Rebuilt | Legal. Key by (relation file, segment generation). Multiply by the number of connections: bound them hard (Stannum's 1 GB per backend) |
| Shared mirror in dynamic shared memory | Not involved | Not in backups | Redo cannot update it (generic redo runs without the extension), so it must be validated against something redo does update | Lost at restart and after any backend crash; rebuilt lazily | Legal as derived state. Registry: `GetNamedDSMSegment` (PG 17), `GetNamedDSA`, `GetNamedDSHash` (PG 19); "the associated DSM registry entries cannot be removed"; `huge_pages` "only affects the main shared memory area", DSM gets huge pages only inside `min_dynamic_shared_memory`. Must degrade to backend memory when `/dev/shm` is too small (Stannum does) [V] |
| Pins kept across queries | - | - | - | - | Not legal: "Pins may not be held across transaction boundaries." Core is heading towards "super pinned" pages but has not built them [V] |
| Own CAS on `BufferDesc.state` (Stannum's `own_pin`) | Subtle: on PG 18 "a decrement landing under the lock is undone and the pin outlives everyone" | - | - | Needs its own resource-owner ledger | Do not copy. It depends on a private layout that changed in PG 19, and PG 19's `ReadRecentBuffer` already does the same work through the API |
| Segment bytes in private files or a private mmap (PostgreSQL-V style) | Not covered | Copied without WAL protection; absent from incremental backups | Never reaches a standby | Own recovery needed | Not acceptable for a product whose competitors are WAL-logged index relations (`oltp.md` 3.10) |

Two cross-checks with other notes:

- The index-prefetching thread reached the same interlock that `oltp.md` invariant I4 states for
  heap-free counting: "index-only scans hang on to interlock pin for just long enough to fill the
  batch's VM info" and then drop it [V, Geoghegan and Vondra slides, 2026-09]. Reading the
  visibility map while the index-side evidence cannot be recycled, then reading delete bits, is
  the order core itself is adopting.
- The thread's direction for PG 20 is that "Index AM must cede control of buffer pin resource
  management" and "avoid maintaining internal mutable state" (`amgetbatch`, `amkillitemsbatch`,
  `amunguardbatch`, renamed `amreleasebatch` in v13 of the patch; commitfest entry 4351 is at v39
  and not in PG 19) [V]. A kernel that materializes a block's matches and holds no index pin when
  it returns TIDs fits that interface without change.

### 2.6 The fixed per-query floor

| Item | Value | Source | Tag |
|---|---|---|---|
| Protocol plus empty transaction, one client, Unix socket | 3.6 microseconds | pgbent lab, PG 19rc1, Ryzen 9950X | L |
| Prepared primary-key SELECT, socket | 7.6 microseconds | same | L |
| Simple-protocol primary-key SELECT over localhost TCP (parse, plan, execute, round trip) | 14.5 microseconds; "Planning the accounts SELECT: +3.6 us", "TCP Connection: +2.8 us" | same | L |
| Stannum planning, warm connection | 0.04 to 0.08 ms over 15 buffers; planner 0.9 to 1.7% and executor 0.8 to 1.5% of backend cycles | `tin-shape.md` | L |
| Stannum, first query of a connection | 33 ms and 8,700 buffers of catalog and reader caches | same | L |
| TIN planning | "about 0.55 ms over 39 buffers and resolves its terms there" | Stannum's probe of hosted TIN | L |
| PostgreSQL-V | "around 0.8ms" constant for SQL parsing and heap fetches | CIDR 2026 | V |
| TIN, Wikipedia COUNT disjunction, whole query | 10,260 QPS on 8 vCPU = 0.78 ms of vCPU per query | PlanetScale launch post, my division | V / E |
| ParadeDB, Wikipedia COUNT conjunction, server-side harness | 7,969 QPS = 1.0 ms of vCPU per query | ParadeDB part II, my division | V / E |

Reading [E]: the engine-independent floor is 15 to 40 microseconds on server hardware (three
times the desktop figure for a 3.2 GHz hyperthread at 1.5 instructions per cycle). Everything
above that is ours: the planner hook, opening the index, the manifest read, term resolution, the
snapshot, ten heap fetches for a top-10. Term resolution is the dangerous part: at 150M rows with
a 5M-row segment cap there are about 30 full segments, so a five-term query does 150 lexicon
lookups if each segment has its own lexicon; at one or two page accesses each that is 60 to 120
microseconds of pins alone. Stannum memoizes 4,096 term lookups per segment per backend for this
reason ("With a dozen small segments those walks over prefix-compressed dictionary blocks cost
more than the lookups they serve").

Prepared statements do not remove the floor: a generic plan cannot see the query string, and
PlanetScale recommends `plan_cache_mode = force_custom_plan` (`tin.md` 2.3), so every execution
plans.

### 2.7 Page budget at 150M rows: three layouts against TIN

Model [E], arithmetic only; the formulas are in the appendix at the end so the tables can be
recomputed. 150M rows,
B = 2,343,750 blocks of 64 rows, 36,622 superblocks of 64 blocks, 8,168 payload bytes per page,
Bernoulli occupancy for a term in a fraction p of rows. Kernel array widths from
`/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (struct `Index`, commit `39367f4`): `s_rows`
u32, `s_tfs` u8, `s_ub` u8, `m_blocks` u32, `m_masks` u64, `m_tf_off` u32, `m_ub` u8, `m_tfs` u8,
`dl` u32, `ids` u64. "Opened blocks" is the number of blocks scored exactly: 235 per query,
measured on 16 Wikipedia OR queries of 2 to 4 terms with an exponent of N^-0.01 (`math.md`
summary 2 and 3). For the stopword-heavy shape 1,000 is my assumption, shown beside 235.

Per-term sizes at 150M rows:

| df / N | block entries | singles | multis | layout A walk (ids + bounds) | mask array | bound plane per superblock |
|---|---:|---:|---:|---:|---:|---:|
| 50% | 2,343,750 | 0 | 2,343,750 | 1,437 pages | 2,296 pages | 5 pages |
| 10% | 2,340,987 | 19,650 | 2,321,336 | 1,435 | 2,274 | 5 |
| 1% | 1,111,883 | 796,358 | 315,525 | 682 | 310 | 5 |
| 0.1% | 145,371 | 140,837 | 4,534 | 91 | 5 | 5 |
| 0.01% | 14,953 | 14,906 | 47 | 12 | 1 | 2 |

Layouts:

- **A. Flat sections chunked into pages, today's algorithm.** Element i of a section lives at
  page i / per_page. OR walks every entry of every term (4 + 1 bytes each), then does two binary
  searches from scratch per term per opened block (`pruning.md` 2.5) and reads masks, tf offsets,
  tf bytes and lengths from five different sections.
- **B. A directory per (term, superblock) in index pages**: a bound plane (1 byte), a presence
  plane (u64), rank-addressed block entries. The threshold scan reads bound planes only; an
  opened block reads a presence word, a block entry and tf bytes (three sections per term) and
  the length page.
- **C. Co-located payload, bound planes mirrored outside shared buffers.** Sparse terms keep one
  record per superblock (presence, row masks or offsets, bounds, tf codes) and no unit of at
  most 1 KiB straddles a page; dense terms (5% and up) keep a mask plane and a tf plane per term,
  because conjunctions and counts need the masks alone. An opened block costs one page per sparse
  term present, two per dense term, and one length page.

Distinct pages per OR top-10 query (sizes in MiB, pages / 128, the unit of the public "MB per
query" column):

| Query shape (df / N of the terms) | opened blocks | A | B | C | TIN default / full [V] |
|---|---:|---:|---:|---:|---|
| two keywords (1%, 0.1%) | 235 | 1,776 (13.9) | 531 (4.1) | 361 (2.8) | disjunction 3,968 (31) / 13,568 (106), averaged over a trace of 2 to 15 word spans |
| three terms (10%, 1%, 0.1%) | 235 | 5,009 (39.1) | 1,016 (7.9) | 830 (6.5) | |
| eight-word span, five stopwords (50, 30, 20, 10, 10, 1, 0.1, 0.01%) | 1,000 | 27,349 (213.7) | 10,358 (80.9) | 11,531 (90.1) | |
| the same | 235 | 18,020 (140.8) | 3,006 (23.5) | 2,711 (21.2) | |

Other shapes:

| Query | A | C |
|---|---:|---:|
| AND(0.1%, 10%) top-10, before the candidates' tf and lengths | 3,483 pages (27.2 MiB): the driver's ids, all of the dense term's `m_blocks`, 2,274 of its mask pages | about 694 (5.4 MiB): driver records 107, the dense term's block bound plane 287, about 300 survivor pages. TIN: 2,688 default, 4,352 full |
| COUNT(10% OR 1% OR 0.1%) | 4,353 (34.0 MiB) | 2,812 (22.0 MiB): a direct-indexed mask plane of 2,296 pages for the dense term, 516 for the sparse records |

What the model says:

1. Layout A is not shippable: it is over TIN's page budget on every shape with a common word,
   and 1.3 to 2 times TIN's full-scoring budget on stopword spans. Most of it is the walk over
   all block entries (the algorithmic problem every other note already attacks) and the
   from-scratch binary searches, which touch up to all 1,137 pages of a dense term's block-id
   array for 235 opened blocks.
2. With a directory, the scan costs 5 pages per term; the query is then
   `opened x (pages per term per block + 1 length page)`. For keyword queries that is 4 to 10
   times under TIN.
3. Co-location (B to C) is worth 20 to 30% on keyword queries and nothing on stopword spans,
   where five dense terms cost ten pages per opened block. That case needs either fewer opened
   blocks or the dense terms of one block on one page (idea 6).
4. One length page per opened block is 28 to 65% of the pages in the keyword rows of C. The same
   pattern is measured elsewhere: the clone's per-area table at 1M rows has "ranked, disjunction:
   footer 11.6, payload 36.1, TF tail 7.5, DL sidecar 161.3, total 218.5" [L], and ParadeDB's
   fieldnorm pages were 1,513 of a single-term query's accesses (83%) before per-posting norms
   cut them to 30 [V, `paradedb.md` F2.9].
5. Sequential plane scans pay a pin every 8 KB. At 0.4 microseconds per pin that caps a scan at
   about 20 GB/s per core, the same order as loaded memory bandwidth on the target machines
   (`simd-hw.md`: 5 to 37 GB/s per core on Graviton4), so pins can add 25 to 100% to a
   bandwidth-bound COUNT over dense planes [E].

Limits of the model: Bernoulli occupancy ignores clustering (real rows cluster, which helps);
the 235 opened blocks come from 16 queries on one corpus; the PlanetScale trace has many
stopword-only queries that the model does not represent; "distinct pages" is a lower bound on
counted accesses.

### 2.8 From in-process QPS to in-Postgres QPS

A cost model to fit, with the constants available today:

`t_postgres = f_env x t_kernel + accesses x c_pin + t_floor`

| Constant | Value | Basis |
|---|---|---|
| `f_env`, instructions | 1.07 to 1.28 | Stannum server against replay [L] |
| Cycles per thread at equal instructions, hyperthread pair against one thread alone | 1.69 to 2.05 | Stannum `benchmarks.md`: "a query ran about as many instructions as in the offline replay (0.88 to 1.03 times), but 1.69 to 2.05 times its cycles per thread" [L] |
| `c_pin`, i7i hyperthread, PG 18.6, hinted pin, 40 to 60 pins held | 1,300 to 2,000 cycles = 0.4 to 0.6 microseconds | Stannum [L] |
| `c_pin`, ours, PG 18, at most 8 held, pin-only | 0.25 to 0.4 microseconds | [E]: no refcount hash, no content lock |
| `c_pin`, PG 19 | lower: no header spinlock, two fewer atomics on the locked path, simplehash | [U] not measured by anyone I found |
| `t_floor` | 0.05 to 0.15 ms if term resolution is O(terms); 0.55 ms is TIN's reported planning alone | section 2.6 [E, L] |
| One M4 P-core thread in i7i hyperthreads, for scalar walk code | 3.0 to 3.9 | [E] from 3.7 to 4.1 IPC at 4.4 GHz against 1.45 to 1.68 at 3.2 GHz |
| i7i with 8 vCPU (4 cores, 8 threads) in M4 P-core threads | 2.1 to 2.7 | [E] |

Cross-check [E]: Wikipedia OR at 1,433 QPS on one M4 thread becomes about 2.4 x 1,433 / 1.2 =
2,900 QPS on 8 i7i vCPUs at 4.64M rows, and about 90 QPS at 150M if cost stays linear in rows.
`tin.md` 3.1 reached 95 by another route. TIN_FULL is 85 and TIN is 236. So today's algorithm
ties TIN's exact mode before any pin is paid, and layout A would then add 5,000 to 27,000 pins
(2 to 11 ms) per query. The seam only stops mattering once both the algorithm and the layout
change.

An inconsistency to keep in view: Stannum reports its i7i runs at 0.75 to 0.81 of its laptop
figure, which is far better than the instruction rates above predict (0.26 to 0.36 for 8 P-cores).
Its laptop runs were inside a Docker VM with capped device reads and a cold cache, so that ratio
is not a CPU ratio. I do not have a clean laptop-to-cloud factor from any source; the calibration
hour in idea 1 is the only way to get one. For Graviton4 I found no pin-path or walk measurement
at all [U]: TIN's own numbers are 0.63 to 0.71 of its x86 numbers with AVX-512 kernels on one
side, and ParadeDB's are 0.69 to 0.84.

### 2.9 What a hostile expert will say about the seam

1. "Reading without a content lock breaks the buffer access rules." Rule 2 and two shipping
   engines say otherwise, but only for bytes that are never rewritten. Delete bits inside a
   segment page would break it. Keep mutable state on its own pages under share locks, and add an
   assert build that checksums a published page at first pin and again at release.
2. "Your shared mirror is a second, unaccounted buffer pool." Cap it with one setting, show it
   in `pg_dsm_registry_allocations`, put only bound planes, lexicon tops and tables in it, never
   postings.
3. "You moved accesses off `pg_statio` and then quoted MB per query." True unless we count them.
   Section 2.3.
4. "A laptop with 16 KB pages, a 16 MB L2 and no SMT tells me nothing about a pin on an i7i
   hyperthread." Correct. Report instructions and cache lines per pin, not nanoseconds, and
   calibrate once in the cloud.
5. "At 64 clients `PinBuffer` on your hot pages will be half the profile." It was for nbtree at
   96 clients. That is the argument for the mirror and against a per-query metapage pin.
6. "Extents fight the free space map; your relation only grows." Same as TIN, ParadeDB and
   pg_textsearch. State it.
7. "Per-backend caches times 200 connections." Stannum's out-of-memory episode is the citation.
   Shared, bounded, derived.
8. "Stannum already published all of this." It did, for a ctid-addressed TIN clone, under AGPL.
   Our contribution would be a layout whose page counts are lower by design, measured with the
   same counters.

---

## 3. Ideas for our kernel

Ranked by expected value. Sizes and page counts are from section 2.7 unless stated.

### Idea 1. Write-once sections on extents, element-aligned pages, pin-only hinted reads, a bounded pin budget

**Mechanism.**
- A segment is a set of sections; a section is a list of fixed-size extents (128 pages, 1 MiB)
  obtained with one `ExtendBufferedRelBy` call each or reused from an extent free list in the
  manifest. Element i of a fixed-width section is at
  `extent[i / (128 x per_page)]`, page `(i / per_page) % 128`, with `per_page = 8168 / width`
  (1,021 for u64, 2,042 for u32, 8,168 for u8). No element straddles a page. The extent table is
  4 bytes per MiB: 200 KB for a 50 GB index.
- Variable-length units of at most 1 KiB are padded so they never straddle (0.9% of the index
  in the clone's measurement); longer units are read as up to two slices.
- Pages are standard pages with the payload after the 24-byte header and `pd_lower` after the
  payload; new pages are logged as full images; published by one generic WAL record on the
  manifest; reused only past the removal horizon with a conflict record (`oltp.md` 3.8).
- Readers pin with `ReadRecentBuffer` from a hint (4 bytes per page, kept beside the extent
  table), fall back to `ReadBuffer`, take no content lock on write-once pages, and count the
  access in `pgstat` by hand so the public metric stays honest.
- Pin budget: a cursor holds one page per section it is positioned in; the scoring loop holds at
  most `min(GetPinLimit() / 2, 32)` pins and at most 8 on PG 17 and 18 when the query has few
  terms. Below 12 available pins it copies units out and unpins at once.

**Expected gain.** Against naive chunking with locked `ReadBuffer` calls: no binary-search page
walks, no block lists, 2 atomics per access instead of 6 (PG 18), no refcount hash. The clone's
equivalent steps were worth 5 to 10% of backend CPU (shared hints) and 3% (refcount overflow);
padding removes the second pin of about 5% of payload reads. [L]

**Smallest experiments.**
- E1a, page accountant (one day, no Postgres): behind a cargo feature, route the kernel's array
  reads through a recorder that maps (section, index) to (extent, page) under layouts A, B and C
  and reports per query: accesses, distinct pages, longest run of consecutive pages, pins held at
  peak. Run the existing Wikipedia and MS MARCO query sets and a PlanetScale-shaped trace
  (random spans of 2 to 15 consecutive tokens) at N/8, N/4, N/2, N. Kill criterion: if layout C's
  predicted counted accesses at 150M exceed 4,000 per disjunction on the PlanetScale-shaped
  trace, the layout does not buy the MB-per-query win and the design goes back to the algorithm.
- E1b, `pinbench` (one to two days): a no-op extension with one SQL function that loops over the
  blocks of a relation in a given order and mode: `ReadBuffer` + `ReleaseBuffer`; plus share
  lock; `ReadRecentBuffer` from an array of hints; a read stream; with 1, 8, 9, 32, 64 and 1,024
  pins held; sequential and random; a 64 MB relation (descriptors in cache) and one near the
  size of shared buffers. PG 18.6 and 19.0. On the laptop natively for time and in a Linux VM for
  instruction counts. Then one hour on `i7i.2xlarge` and `i8g.2xlarge` (a few dollars) with
  `perf stat`: cycles, instructions and LLC misses per access, with and without huge pages.
- Decision rule: if `accesses x c_pin` for layout C is over 15% of query time on the trace, move
  the next structure into the mirror (idea 3) or hold more pins.

**Extrapolation.** Accesses per query scale with opened blocks (N^-0.01 measured for top-10 OR)
and with scan pages (5 per term per 150M rows, linear in N but tiny); fit the exponent per query
class from the four prefix sizes and report the 150M prediction beside TIN's published MB per
query, which is hardware-independent. `c_pin` transfers as instructions / IPC plus misses x
latency; the cloud hour fixes IPC and latency for both targets.

**Risks / reviewer.** Extent free-list code is where storage bugs live (the clone needed an
orphan-reclaim pass). 1 MiB extents waste up to 1 MiB per section per small segment: small
segments need a packed single-extent form. PG 18's `ReadRecentBuffer` takes the header spinlock,
which is a shared line; it only matters for pages many backends pin at once.

### Idea 2. Put what one scored block needs on one or two pages, and read exact lengths only for finalists

**Mechanism.**
- Sparse terms (under about 5% of rows): one record per (term, superblock) holding the presence
  word, row masks or 6-bit offsets, per-block bounds and tf codes, so opening a block is one page
  per term.
- Dense terms: per-term planes (bound per block, mask per block, tf codes), because conjunctions
  and counts read masks alone and a mixed record would add a third to a factor of two to their
  pages (AND of a 0.1% term with a 10% term: 2,274 mask pages in planes against 3,000 to 4,400
  pages of mixed records of 680 to 990 bytes per superblock, with 2-bit or 1-byte tf [E]).
- Exact lengths stay in one u32 array (256 bytes per block), but the scorer needs them only for
  rows whose bound still beats the threshold. Three ways to bound a row without its length, to
  be compared by the accountant: (a) rows ordered by length class inside a segment, so the class
  follows from the row number at zero bytes (`compression.md`, length-class ordering; conflicts
  with ctid order, `oltp.md` 3.4); (b) a 2-bit length class per posting beside the tf code
  (about 0.25 bytes per posting; the clone reports that a 2-bit class at fixed floors would rule
  out 84% of its candidates); (c) a 1-byte impact per posting (the ParadeDB route: 9 to 29% more
  index).

**Expected gain [E].** Keyword queries: 361 to 830 pages become about 150 to 620 (the 235 length
pages shrink to a few tens). Single-term top-10: from two pages per opened block to one.
Evidence that this is the right target: lengths are 74% of a ranked disjunction's pages in the
clone at 1M rows and were 83% of ParadeDB's.

**Smallest experiment.** In the accountant of E1a, add the three row-bound variants as offline
computations over the existing Wikipedia index (no format change): count, per query, rows whose
bound survives and the length pages they touch; record index bytes added. Half a day after E1a.
Kill a variant if it removes fewer than half of the length pages or costs more than 5% of index
size.

**Extrapolation.** Survivor rows per opened block depend on the score distribution, not on N;
opened blocks are flat in N. Report pages per query at four prefix sizes and extend.

**Risks / reviewer.** "Exact BM25 with quantized pre-filters is what everyone does." Yes; the
claim is only that the final scores and the top-k are exact. Two layouts by density is two code
paths in every operator. The 5% boundary is a guess until measured.

### Idea 3. A shared, generation-keyed mirror for bound planes, lexicon tops and tables

**Mechanism.** One arena in dynamic shared memory per cluster (PG 17 and 18: a named segment of
configured size with our own allocator; PG 19: `GetNamedDSA`), capped by one setting, holding
only immutable derived data keyed by (relation file, segment generation): the extent tables and
buffer hints, the sparse top level of each lexicon, and the superblock bound planes of terms
that queries actually use (36.6 KB per term per 150M rows, loaded on first use by reading 5
pages). Entries are published by an atomic pointer and freed only when their generation is past
the same horizon that governs page reuse. Readers validate once per query. On a standby, or when
the arena is missing or full, the same code reads the pages.

**Expected gain.** The threshold scan and term resolution touch no buffer header at all: no
atomics on lines shared between backends (the nbtree profile at 96 clients: 51% in pin and
unpin), and 20 to 150 fewer accesses per query (5 per term for bounds, one or two per term per
segment for the lexicon) [E]. 1,000 hot terms cost 37 MB at 150M rows.

**Smallest experiment.** (a) In-process: the accountant plus an injected cost per counted
access (the clone's replay has the same switch, `--pin-ns 1000`), mirrored against paged
directory, 1 and 8 threads. (b) In Postgres: a minimal extension that serves a 37 MB byte array
either from index pages or from a named DSM segment to a SQL function that sums 5 random
36 KB windows; pgbench at 1, 4, 10 clients on the laptop, 8 to 64 in the cloud hour. Kill: under
5% at 8 clients and no divergence up to 64 clients means defer it and keep pages only.

**Extrapolation.** Mirror size is linear in rows per hot term and independent of query rate;
the contention benefit grows with client count, which the laptop cannot show: it needs the
64-client cloud point.

**Risks / reviewer.** Lifetime and reclamation in shared memory are the classic source of
use-after-free. Registry entries cannot be dropped. DSM is 4 KB pages unless
`min_dynamic_shared_memory` is set. Containers ship a 64 MB `/dev/shm`. pg_textsearch chose to
disable its cache on standbys rather than solve validation there.

### Idea 4. A custom-scan floor under 100 microseconds

**Mechanism.** Resolve terms at plan time through the mirror (or a per-backend memo bounded to a
few thousand terms per segment); keep one index-level directory for frequent terms so resolution
is O(terms), not O(terms x segments); cache the manifest in `rd_amcache` and refresh it on
relcache invalidation sent by the publishing transaction instead of pinning the metapage in
every query (to be validated: invalidations are processed when the index is opened, and
recycling happens only after the publish committed [U]); materialize the top-k and release every
pin before returning the first row.

**Expected gain [E].** On queries whose kernel time is under a millisecond the floor is the
query: TIN's reported 0.55 ms of planning is 70% of its 0.78 ms per Wikipedia COUNT. A floor of
0.1 ms instead would be worth up to 2 to 3 times on that class, nothing on 30 ms disjunctions.

**Smallest experiment.** A pgrx custom scan over a kernel stub that returns ten fixed ctids:
measure latency with pgbench, simple and extended protocol, 1 and 10 clients, against `SELECT 1`
and a primary-key lookup on the same machine; then add real term resolution from pages and from
the memo. Record `EXPLAIN (ANALYZE, BUFFERS)` planning buffers. Target: at most 15 planning
buffers warm (the clone's figure) and under 100 microseconds over the primary-key lookup.

**Extrapolation.** The floor does not depend on N if resolution is O(terms). Convert
microseconds by the instruction-rate ratio of section 2.8, then confirm in the cloud hour.

**Risks / reviewer.** The first query of a connection will still cost tens of milliseconds
(33 ms for the clone); benchmarks through poolers hide it, serverless clients do not. Relcache
invalidation as the manifest signal is unproven here.

### Idea 5. Build with `bulk_write`, merge with extents and one WAL image per page

**Mechanism.** `ambuild` writes finished segment sections straight through
`smgr_bulk_start_rel` / `smgr_bulk_write` / `smgr_bulk_finish` (checksums set in place, up to
`XLR_MAX_BLOCK_ID` pages per WAL record (32 [L]), no shared buffers, fsync handled). Background merges, which run against a
live index, write through the buffer manager into fresh extents with a bulk-write strategy ring
and log each page once.

**Expected gain [E].** Build no longer evicts the buffer pool or takes a pin and an exclusive
lock per page; WAL headers shrink by batching. TIN builds 150M rows in 8 min 10 s including its
"end-of-build WAL pass"; ParadeDB logs one full-page image record per new page [V,
`paradedb.md` F2.2]. Size of the gain unknown until measured; the page images dominate either
way.

**Smallest experiment.** Write 1 GB of prebuilt section bytes into a new index relation three
ways (generic WAL full images through buffers; `ExtendBufferedRelBy` plus `log_newpage_range`;
`bulk_write`), measure MB/s, WAL bytes (PG 19 reports full-page-image bytes in `pg_stat_wal`)
and the time of the next checkpoint. Kill `bulk_write` as a separate path if it is under 1.3
times the extent path.

**Extrapolation.** Linear in index bytes; 50 GB is 50 runs of the experiment.

**Risks / reviewer.** After a bulk-written build nothing is in shared buffers; the public
benchmark prewarm hides that, a production failover does not.

### Idea 6. A block-major plane for the densest terms, for stopword-heavy top-k

**Mechanism.** For the D terms above about 20% of rows (tens of terms), store a second copy of
their postings transposed: per 64-row block, D row masks and D x 64 two-bit tf codes (768 bytes
per block for D = 32, ten blocks per page, 1.8 GB at 150M rows, 3.6% of a 50 GB index). An
opened block then reads one page for all dense terms of the query instead of two per term. The
term-major planes remain the source for conjunctions and counts.

**Expected gain [E].** Eight-word span with five stopwords, 1,000 opened blocks: 11,531 pages
become about 2,540 (90 MiB to 20 MiB: one plane page, 0.54 sparse-term pages and one length page
per opened block), and the same factor in cache-missing random reads in-process.

**Smallest experiment.** Accountant only: on the PlanetScale-shaped trace, count opened blocks
by the number of dense query terms they need. Kill if blocks needing three or more dense terms
are under 20% of all page touches, or if the threshold work in `pruning.md` cuts opened blocks
enough that layout C is already under 4,000 accesses.

**Extrapolation.** Plane size is linear in rows and in D; the benefit is per opened block, so
it scales with opened blocks, which are flat in N.

**Risks / reviewer.** Redundant bytes for one query class. A transposed dense-term matrix is a
bit-sliced signature file by another name. If exact pruning keeps dense terms non-essential and
rarely probed, the plane is unused.

---

## 4. Open questions

1. `c_pin` on Postgres 19 for each path, and on Graviton4 for any path. Nobody has published
   either. E1b answers both.
2. Does TIN count its accesses through `ReadBuffer`, and does it mirror anything? Unknown; its
   2,688 to 3,968 "pages" may or may not be all the pages it reads.
3. How many blocks does our kernel open per query on the PlanetScale trace at 150M rows, per
   query length? The model's 235 comes from 16 Wikipedia queries of 2 to 4 terms.
4. Is pin-only reading acceptable to Postgres reviewers for an in-core-quality extension, or is
   a share lock expected? Ask on pgsql-hackers with the README rule 2 argument before relying on
   it publicly. PG 19 makes the locked path cheap (one extra CAS), so the fallback is affordable
   there.
5. Can relcache invalidation replace the per-query manifest read on primaries and standbys
   without a window in which a backend uses a manifest older than a completed recycle?
6. What do `ExtendBufferedRelBy` extents do to physical file layout and read-ahead on a 1 GB
   segment-file boundary and on managed storage (Aurora, Neon), where there are no local files?
7. With `huge_pages = on`, how much of the 2.6 to 3.9% page-walk cost and of the per-pin dTLB
   miss disappears? The public benchmark containers run without them; a self-hosted product
   should document the setting.
8. The lower bound on pins held: is there a traversal order for our kernel that needs at most 8
   concurrent pins for a 15-term query without multiplying pin calls (the clone's 3 to 7 times
   at 4 held)?
9. Does pg_textsearch take a content lock in `tp_segment_get_direct`? Not checked.
10. Whether a dense-term mask plane (18.7 MB per term per 150M rows) is worth mirroring for
    COUNT-heavy workloads, given a cap of a few hundred megabytes.

---

## 5. Sources

Postgres code and documentation (read 2026-11-20):
- bufmgr.c, PG 18: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/storage/buffer/bufmgr.c
- bufmgr.c, PG 19: https://github.com/postgres/postgres/blob/REL_19_STABLE/src/backend/storage/buffer/bufmgr.c
- Buffer README: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/storage/buffer/README
- read_stream.c: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/storage/aio/read_stream.c
- bulk_write.c: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/storage/smgr/bulk_write.c
- generic_xlog.h: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/include/access/generic_xlog.h
- Generic WAL records: https://www.postgresql.org/docs/18/generic-wal.html
- Resource consumption settings (`huge_pages`, `min_dynamic_shared_memory`): https://www.postgresql.org/docs/current/runtime-config-resource.html
- Data checksums: https://www.postgresql.org/docs/current/checksums.html
- PG 18 release notes: https://www.postgresql.org/docs/release/18.0/
- PG 19 release notes: https://www.postgresql.org/docs/release/19.0/
- Content locks in bufmgr (commit fcb9c97): https://www.postgresql.org/message-id/E1vgT1S-000fPa-35%40gemulon.postgresql.org
- UnlockReleaseBuffer in one atomic (f39cb8c): https://www.postgresql.org/message-id/E1w6DKV-001k14-0A%40gemulon.postgresql.org
- State changes under the header lock: https://www.postgresql.org/message-id/E1vH7ll-005LsR-1l%40gemulon.postgresql.org
- ReadRecentBuffer scalability commit: https://www.postgresql.org/message-id/E1v6Xks-000hve-2C%40gemulon.postgresql.org
- "ReadRecentBuffer() doesn't scale well" thread (2023): https://hackorum.dev/topics/48066
- Vondra, pin and unpin at 96 clients: https://postgrespro.com/list/id/d2fce2e6-720a-406a-aad6-1171c41260a3@vondra.me
- DSM registry (8b2bcf3): https://github.com/postgres/postgres/commit/8b2bcf3 ; GetNamedDSA / GetNamedDSHash (fe07100): https://github.com/postgres/postgres/commit/fe07100
- Index prefetching: https://commitfest.postgresql.org/patch/4351/ ; https://speakerdeck.com/peterg/update-on-index-prefetching ; https://postgrespro.com/list/id/CAH2-WzkehuhxyuA8quc7rRN3EtNXpiKsjPfO8mhb+0Dr2K0Dtg@mail.gmail.com ; https://postgrespro.com/list/id/CAH2-Wzn1j2a0p3OqmqrV6zADtWA_QpG82U6F9yCYG1Uschm_fA@mail.gmail.com

Engines:
- Stannum: https://github.com/TeamSpringbird/stannum/blob/main/docs/architecture/tin-shape.md ;
  https://github.com/TeamSpringbird/stannum/blob/main/docs/architecture/segmented-storage.md ;
  https://github.com/TeamSpringbird/stannum/blob/main/docs/benchmarks.md ;
  https://github.com/TeamSpringbird/stannum/tree/main/docs/adr
- ParadeDB, local: `/Volumes/ExternalData/repos/_ext/paradedb/storage/src/postgres/storage/{buffer.rs,recent_buffer.rs,linked_bytes.rs,blocklist.rs,utils.rs}`,
  `/Volumes/ExternalData/repos/_ext/paradedb/index_read/src/index/reader/segment_component.rs`
- pg_textsearch: https://github.com/timescale/pg_textsearch/blob/main/ARCHITECTURE.md ;
  https://github.com/timescale/pg_textsearch/blob/main/src/segment/io.h ;
  https://github.com/timescale/pg_textsearch/blob/main/src/segment/pagemapper.h ;
  https://github.com/timescale/pg_textsearch/blob/main/docs/memtable_cache.md
- pgvector: https://github.com/pgvector/pgvector/blob/master/src/hnswutils.c
- VectorChord: https://docs.vectorchord.ai/vectorchord/usage/indexing.html ;
  https://docs.vectorchord.ai/vectorchord/usage/prefetch.html ;
  https://deepwiki.com/tensorchord/VectorChord/3.6-storage-and-io-strategies (secondary)
- Our kernel: `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (struct `Index`, commit `39367f4`)

Papers and measurements:
- Leis et al., "Virtual-Memory Assisted Buffer Management", SIGMOD 2023: https://www.cs.cit.tum.de/fileadmin/w00cfj/dis/papers/vmcache.pdf
- Zhang, Liu, Wang, "Are There Fundamental Limitations in Supporting Vector Data Management in Relational Databases?", ICDE 2024: https://cs.purdue.edu/homes/csjgwang/pubs/ICDE24_VecDB.pdf
- Liu et al., "Fast Vector Search in PostgreSQL: A Decoupled Approach", CIDR 2026: https://vldb.org/cidrdb/papers/2026/p2-liu.pdf
- pgbent, pgbench SELECT latency pieces on PG 19rc1: https://getbent.io/workloads/select/
- Buffer manager call-flow summary (secondary, for the partition count): https://dbinternals.dev/topic/buffer-manager/

Sibling notes used: `paradedb.md`, `oltp.md`, `tin.md`, `simd-hw.md`, `math.md`, `pruning.md`,
`compression.md` in this directory.

---

## Appendix: formulas behind section 2.7

N = 150,000,000 rows; B = N / 64; SB = ceil(B / 64); pages(x) = ceil(x / 8168). For a term in a
fraction p of rows, q = 1 - p: entries e = B (1 - q^64); singles s = 64 B p q^63; multis
m = e - s; postings in multis = N p - s; superblock entries = SB (1 - q^4096). k uniform probes
over P pages hit P (1 - exp(-k / P)) distinct pages. k binary searches from scratch over an
array of P pages touch min(P, sum over i = 0..ceil(log2 P) of min(2^i, k)) distinct pages.
O = opened blocks.

- Layout A, per term: walk = pages(4s) + pages(s) + pages(4m) + pages(m); opened =
  binary searches over pages(4s) and pages(4m) with k = O, plus probes of `s_tfs` (pages(s),
  k = O s / B), `m_masks` (pages(8m)), `m_tf_off` (pages(4m)) and `m_tfs` (pages(N p - s)), each
  with k = O m / B. Lengths: probes of pages(4N) with k = O. Lexicon and result ids not counted.
- Layout B, per term: scan = pages(superblock entries x 1 byte); opened = probes of the
  presence plane (pages(8 x superblock entries), k = O), block entries (pages(9e), k = O e / B)
  and the tf plane (pages(N p), k = O e / B). Lengths as in A.
- Layout C, per term: scan = 0 (mirrored); opened = O (e / B) x (2 if p >= 5%, else 1).
  Lengths as in A.
- AND(0.1%, 10%), A: pages(4 s_r) + pages(4 m_r) + min(pages(4 m_d), e_r) + probes of
  pages(8 m_d) with k = e_r. C: pages(6 e_r) + pages(B) + 300 (assumed survivors).
- COUNT of an OR, A: sum over terms of pages(4s) + pages(4m) + pages(8m). C: pages(8B) for the
  dense term + pages(3 e) for the 1% term + pages(6 e) for the 0.1% term (assumed record sizes).
