# Index build path: 150M documents in about 8 minutes inside 32 GB

Scope: where build time and memory go in the bitbm25 `Builder`, stage by stage; what the best
engines achieve per core; and a build architecture for the Postgres host (and analytics hosts)
with a stated MB/s per vCPU and a peak-memory budget. Companion notes: `tin.md` (targets, TIN's
build facts), `paradedb.md` (F2.14), `oltp.md` (Postgres contract, WAL-aware merges),
`reordering.md` (bisection cost), `positions.md` (dense-pair bigrams), `compression.md` (target
layout and sizes), `simd-hw.md` (M4 to cloud translation), `bench-method.md` (measurement rules).

Claim tags: **[V]** verified (I read the primary source, the local source file or the local log in
this session), **[L]** likely (secondary source or strong inference), **[U]** unverified, **[E]** my
own estimate or arithmetic from tagged inputs. Source ids (S1...) are in section 7; `L:` is a local
path.

**Nothing in this file was benchmarked.** The task asked for a per-stage profile of the Builder on
1M rows and also forbade running builds or benchmarks on the shared laptop. The stricter rule won.
Section 2.3 therefore gives a profile *derived* from the repository's recorded build runs, the
corpus statistics and the source code, states it as three falsifiable hypotheses, and gives the
exact measurement protocol (E0) that replaces it with a real profile in about ten minutes of
machine time. Every ns figure for our own code is an estimate until E0 has run.

---

## 1. Summary

1. **The number we quote for our build is not the number the competitors report.** The harness
   builds with `bitbm25.Index(docs)`, whose analyzer defaults to `whitespace`, over text that
   Python already lowercased, accent-stripped and reduced to `[a-z0-9]` words [V L:lib.rs:1254,
   L:bench/engines/bitbm25_.py, L:bench/corpus.py]. So 238 s for 7.86 GB (33 MB/s on an M4
   P-core) covers split on spaces, a per-document sort, hashing, varint appends, `finish`, a
   3.3 GB write plus fsync and Python iteration. It excludes Unicode segmentation, lowercasing,
   folding, stemming, positions, a heap scan and WAL. TIN's 21.6 MB/s per vCPU includes
   segmentation, positions, the heap scan and the WAL pass [V via L:tin.md]; the benchmark does
   not stem, and whether its index folds case or accents is not published.
2. **Recorded build times are noisy and single-run**: Wikipedia 163.0, 189.9 and 237.9 s across
   three builder versions; MS MARCO 5M between 32.8 and 51.1 s with outliers at 68.7 and 147.2 s
   for one and the same layout [V L:results/*.jsonl]. "30-34 MB/s" is really 33-48 MB/s
   (Wikipedia) and 32-50 MB/s (MS MARCO). One recorded build has a peak RSS (1.90 GB) below the
   size of the index it held in memory (2.97 GiB), i.e. the machine was compressing or paging
   during the build [V L:data/pw-bitbm25-v3.log].
3. **Per-core speed is a gap, not only parallelism** (this corrects `tin.md` 3.1). Normalised to an
   i7i core (0.61 of an M4 P-core by Geekbench 6 [V via L:simd-hw.md]) we do 20-29 MB/s for the
   easy workload. With the kernel's own `standard` analyzer as written (UAX #29 words at
   76-110 MiB/s on mixed text, a `String` per word, NFKD per char) the same Builder would do
   about 19 MB/s on an M4 core, and about 11 MB/s with Snowball stemming at about 220 ns per word
   [E from V S24, S25, S31]: 7-12 MB/s per i7i core, a third to a half of TIN's all-in rate.
4. **Where the time goes today (model, section 2.3):** the per-document sort of term strings is
   27-46% of the Wikipedia build, the posting path (two SipHash lookups per distinct term per
   document, pointer-chasing keys, per-term `Vec<u8>`, `finish`) is 34-47%, input handling and the
   save 13-22%. The same split was measured by Moffat and Mackenzie for a state-of-the-art
   single-core indexer: tokenising and counting term frequencies took 420.7 s of 574.5 s (73%) on
   Wikipedia, inserting postings 27% [V S19].
5. **What the best engines do per core, all-in:** Lucene 16.5 MB/s single-threaded on a
   c5.4xlarge and 8.3-9.8 MB/s per thread at 36 threads [V S4, S5]; Tantivy 21 MB/s per thread
   in 2017 and 41 MiB/s (inversion only) / 21 MiB/s (with commit) in its own bench [V S8, S10];
   Quickwit 6.6-11 MB/s per vCPU [V S14, S16]; ParadeDB 9.1 MB/s per vCPU on the TIN benchmark;
   TIN 21.6 [V via L:tin.md]. Research systems with delimiter tokenisers and tf-only postings
   reach 100-170 MiB/s per indexing thread [V S21]. TIN is at the top of every published
   production figure, so beating it needs a pipeline about 2x Tantivy's per-core efficiency, not
   just eight workers.
6. **Every fast indexer uses the same inversion scheme, and it is not ours**: hash each token
   once, keep per-term state (last document, running tf) next to the key, append to a growable
   byte stream in an arena, sort terms once at flush [V L:tantivy/src/postings/postings_writer.rs,
   S59, S19]. No per-document sort. Memory is a hard budget; a full arena becomes a run.
7. **A single-threaded final phase is the failure mode to avoid.** PG 18's parallel GIN build
   tops out at 2.9x with six workers because "the actual index inserts can happen from a single
   process only" [V S39]. pg_textsearch merges all workers' runs in the leader and needs 17m37s
   with 15 workers where ParadeDB needs 8m55s with 14 [V S52]. ParadeDB's own serial tail is its
   WAL pass: one `log_newpage_range` over the whole index in the leader [V
   L:paradedb/index_write/src/postgres/build.rs:51-88], which re-reads every page through shared
   buffers and dirties it again [V S42]. TIN builds "one segment per core", never merges across
   workers, and runs its end-of-build WAL pass on worker processes [V S1].
8. **Design (section 3):** workers claim contiguous heap stripes and scan them with
   `table_index_build_range_scan` (correct index-build visibility, disjoint ctid ranges) [V S44];
   single-pass recorder inversion into a 1.25 GB arena per worker; runs flushed at 64-row
   boundaries directly in the final encoding with stripe-relative block ids; a worker's runs are
   concatenated (or published in place as extents under one merged lexicon), never re-inverted;
   pages go through the PG 17 bulk-write facility, which WAL-logs 32 pages per record before
   writing them once [V S41].
9. **Stated targets.** Kernel only (tokenise, invert with positions, encode): at least 75 MB/s on
   one M4 P-core (bottom-up budget 107). All-in equivalent: at least 60 MB/s per M4 P-core
   (budget 86), which is 36-52 MB/s per i7i core, 1.7-2.4x TIN's 21.6. At 0.9 parallel
   efficiency that is 85 GB in 3.8-5.3 minutes on 8 unpinned vCPUs. If the 8 vCPUs are 4 cores
   with SMT, the same code takes 5.8-9.3 minutes and TIN's own figure would stretch to about 13
   [E]. Peak memory: 8 x 1.25 GB + about 1.3 GB = about 11.3 GB of anonymous memory, never above
   `maintenance_work_mem`; no temporary copy of the postings in the extent variant.
10. **Affordability at build time:** positions +25-35%; dense-pair bigrams +5-10% if the dense
    set is fixed by a sampling pre-pass (SeekStorm measured +8% time, +15% size for frequent
    bigrams, +283% time for "mixed" ones [V S57]); a windowed length sort under 2%; recursive
    bisection 10-25 minutes at 150M [E in L:reordering.md], so not inside the timed build.

---

## 2. Findings

### 2.1 The targets, normalised

| engine, run | corpus | text | time | CPUs | MB/s total | MB/s per vCPU | docs/s per vCPU | memory | tag |
|---|---|---|---|---|---|---|---|---|---|
| TIN 1.0.2 | Stack Exchange 150M | 84.5 GB | 490 s | 8 (Docker `CPUS=8`, a quota, not pinning) | 172.5 | 21.6 | 38.3K | 32 GB container, `maintenance_work_mem` 24 GB | V via L:tin.md |
| ParadeDB 0.25/0.26 | same | 84.5 GB | 1160 s | 8 | 72.8 | 9.1 | 16.2K | needed 64 GB | V via L:tin.md |
| ParadeDB 0.21.6 | MS MARCO v2 138.36M | not published (20.3 GB gzip JSONL [V S60]) | 535 s | 14 workers, c6i.4xlarge (16 vCPU) | | | 18.5K per worker | 123 GB host | V S52 |
| pg_textsearch 1.0 | same | | 1057 s | 15 workers | | | 8.7K per worker | | V S52 |
| pg_textsearch (PR 244) | same | | about 27 min | 4 workers, "local" machine | | | | | V S51 |
| PG 18 GIN, tsvector | 21 GB mail archive | | 378 s serial, 130 s with 6 workers | | | | | | V S39 |
| ours, current Builder | Wikipedia 4.64M | 7.86 GB | 237.9 s (earlier builders 163.0, 189.9) | 1 M4 P-core | 33.0 (48.2, 41.4) | | 19.5K (28.5K, 24.4K) | all in memory | V L:results |
| ours, older builders | MS MARCO 5M | 1.63 GB | 32.8-51.1 s, outliers 68.7 and 147.2 | 1 M4 P-core | 32-50 | | 98-152K | | V L:results |
| Tantivy 0.27 via tantivy-py | Wikipedia 4.64M, positions | 7.86 GB | 175.6 s, 7 segments | writer threads fed by one Python thread | 44.8 | | | harness process peak RSS 5.15 GB | V L:data/pw-tantivy.log |
| ParadeDB 0.26.6 in Docker | Wikipedia 4.64M | 7.86 GB | 372.7 s | | 21.1 | | | | V L:data/pw-paradedb.log |

Text sizes of our corpora are Parquet column sizes minus 4 length bytes per row [V, metadata
read]: Wikipedia 7,860 MB, MS MARCO 1,626 MB. Corpus statistics used below [V via
L:compression.md 2.3]: Wikipedia 1,330.8M tokens, 586.1M postings, 3.96M terms, 5.9 bytes per
token; MS MARCO 287.9M tokens, 200.9M postings, 1.26M terms.

Token-weighted document length, computed in this session from the oracle databases (read-only
aggregate) [V]: the average token of Wikipedia sits in a document of 1,513 tokens
(token-weighted mean of log2 length 9.49; 40.6% of tokens are in documents over 1,000 tokens,
8.7% in documents over 4,096); for MS MARCO it is 67 tokens (mean log2 5.95). Sorting cost per
token therefore differs by 1.6x between the two corpora, which is what identifies the sort in
section 2.3.

Derived for the 150M benchmark [E]: about 100 tokens per document, so about 15 billion tokens
(L:positions.md) and 6.8 billion (Stannum's count, L:tin.md) to about 11 billion postings; I use
T = 15.0B, P = 9.0B. TIN's rate is then about 3.8M tokens/s per vCPU all-in. Ours today is
5.6-8.2M tokens/s on an M4 core, 3.4-5.0M per i7i core, for a fraction of the work.

How the 8 CPUs map to cores matters by 1.6x: unpinned, nine build processes on a 32-vCPU i7i
spread over distinct cores (0.61 of an M4 each); pinned to sibling pairs they share four cores
(0.35-0.4 each [E in L:simd-hw.md]). TIN's 8m10s is from the launch protocol, which did not pin
[V via L:tin.md 2.8]; no build time was republished under the pinned v1.0.6 protocol.

### 2.2 What our Builder does today

Code facts [V L:/Volumes/ExternalData/repos/bitbm25/src/lib.rs, analyzer.rs]:

- `Builder::add` (lib.rs:1034-1064): the analyzer calls back once per term; each term is copied
  into one reused `String` and its span pushed; the spans are sorted with
  `sort_unstable_by(|a, b| buf[a.clone()].cmp(&buf[b.clone()]))` (two `str` slicings per
  comparison, each with two char-boundary checks, then a memcmp); runs of equal strings are
  counted with `chunk_by`; every distinct term is looked up **twice** (`contains_key` to count new
  terms before mutating, then `term_id`).
- The term table is `HashMap<Vec<u8>, u32>` with the default SipHash-1-3: one heap allocation per
  key and a pointer chase per comparison. Rust's own bench puts SipHash at 10.7 ns for an 8-byte
  string [V S36]; foldhash/rapidhash-class hashes take 1.5-1.8 ns for an English word [V S35].
- Postings: `Vec<BuildTerm>`, each a `Vec<u8>` of LEB128 (row delta, tf) plus `last` and
  `in_block` (32 bytes per term, a third and fourth cache line per posting: the entry and the tail
  of its buffer).
- `finish` (1097-1189): sorts term ids by name through an index vector, then per term decodes the
  varints into a `Vec<(u32, u32)>`, and for every posting calls `ub_byte` (an f64 division and a
  `ceil`, with a `dl[row]` load). The final arrays are allocated at their exact size up front, so
  the peak is the varint streams plus the whole final index.
- `merge` (929-959) feeds every posting of every input segment back through `term_id` and `push`
  and then `finish`: a merge is a re-inversion, not a concatenation.
- `Index::save` writes the sections through a 1 MiB `BufWriter` with CRC32 and then `sync_all`;
  the index directory is on an external PCI-Express SSD (`diskutil info`), and the write and the
  sync are inside the measured "index s".
- The `standard` analyzer (analyzer.rs:96-117): `unicode_words()`, `to_lowercase()` (a `String`
  per word), a `HashSet<&str>` stopword probe (SipHash), `Stemmer::stem` (a `Cow`, usually owned),
  then NFKD with a combining-mark filter per char. `unicode-segmentation` is 1.13.3 in
  `Cargo.lock`, which has the ASCII fast path, but that path is taken only when the whole input is
  ASCII [V S24].

Memory today [E from the layout, 4.64M Wikipedia rows]: varint streams 586M x about 2.2 B =
1.3 GB, about 1.8 GB with `Vec` slack; term table about 66 B per term and `BuildTerm` 32 B per
term = 0.39 GB; lengths and ids 56 MB; `finish` adds the 3.27 GB final arrays while the streams
are freed term by term: peak about 5.5 GB. At 150M rows the same Builder would need 16-21 GB of
streams and 45-48 GB of final arrays (L:compression.md 4.8): it cannot run in 24 GB.

### 2.3 Per-stage profile of the current Builder (derived, not measured)

**Method.** Two corpora with very different document lengths were built with the same builder
version (the layout of commit `fe7e5f8`, 17 Nov; its `add` collects `Vec<&str>`, calls
`sort_unstable()` and does one lookup per distinct term [V `git show fe7e5f8:src/lib.rs`]):
MS MARCO in 40.7, 42.6, 48.0 and 68.7 s and Wikipedia in 163.0 s [V L:results]. Model:

    T = a * tokens * E[log2 L] + b * postings + c * bytes

with `c` assumed (1.2 ns/byte for Parquet decode, Python string creation and the split). Solving
the two equations with the fastest and with the median MS MARCO run:

| | a (ns per token per log2 L) | b (ns per posting) | Wikipedia: sort / posting path / input |
|---|---|---|---|
| MS MARCO 40.7 s | 5.3 | 148 | 67 s (41%) / 87 s (53%) / 9 s (6%) |
| MS MARCO 45.3 s | 3.6 | 185 | 45 s (28%) / 108 s (66%) / 9 s (6%) |

The current builder (commit `737ca9b`, 19 Nov) added the copy into a buffer, the costlier
comparison and the second lookup, and its one Wikipedia run took 237.9 s. Attributing +8 s to the
copy, +10-20 s to the second lookup and +45% to each comparison [E] gives, for the current code:

| stage (Wikipedia 4.64M, 237.9 s) | seconds | share | basis |
|---|---|---|---|
| Parquet, Python strings, `to_str` | 10-24 | 4-10% | E |
| split on spaces, copy, spans | about 15 | 6% | E, about 2 ns/byte |
| per-document sort of term strings | 65-110 | 27-46% | model |
| hash lookups (2 per distinct term per document) | 35-50 | 15-20% | E from model b |
| `push` (entry, tail, two varints) | 30-40 | 13-17% | E from model b |
| `finish` (sort terms, decode, bounds, layout) | 15-22 | 6-9% | E |
| `save` with fsync, then `open` | 5-13 | 2-5% | E, 3.27 GB to an external volume |

**Predicted profile for the first 1M Wikipedia rows** (about 287M tokens, 126M postings, 1.69 GB,
about 1.5M terms by the Heaps exponent 0.64) [E]: total 36-48 s; sort 14-21 s (35-49%); posting
path including `finish` and the save 18-22 s (41-55%); input 4-5 s (9-12%). Of the posting path,
code reading accounts for about 105-150 ns per posting (two lookups 45-60, `push` 30-45, `finish`
25-35, save 6-11); the rest of the fitted 166-203 ns (148-185 for the older builder plus the
second lookup) is cache and TLB misses on four separate lines per posting (bucket, key,
`BuildTerm`, buffer tail) once the vocabulary outgrows the 16 MB L2.

**Three hypotheses E0 must confirm or kill:**

- H1: the per-document sort is at least 30% of `add` on Wikipedia and at most 25% on MS MARCO.
- H2: nanoseconds per posting in the posting path grow with vocabulary: at least 15% lower at 1M
  rows than at 4.64M.
- H3: Python, Parquet and the save together are at most 12%.

**Supporting evidence that does not depend on the fit:** (i) with the same builder a Wikipedia
token cost 122 ns and an MS MARCO token 141-167 ns, although Wikipedia has 37% fewer postings per
token (0.44 against 0.70); a cost purely per posting would have made it 37% cheaper, not 13-27%,
so something that scales with tokens and document length makes up the difference; (ii) the
builder change that made comparisons dearer and added a lookup coincides with 190 to 238 s (two
single runs, so weak); (iii) Moffat and Mackenzie's single-core indexer spends 73% of its time
tokenising and counting within-document frequencies and 154 ns per posting on insertion [V S19],
the same shape.

**Stage costs of the code as written against the target of section 3.2** (M4 P-core, Wikipedia
text at 5.9 bytes and 0.44 postings per token; all [E] unless tagged):

| stage | today, per token | basis | target, per token |
|---|---|---|---|
| heap scan, detoast | not present | | 5.6 |
| Unicode segmentation (`standard`) | 62-78 ns | 76-91 MiB/s on mixed text [V S25] | 8.5 with lowercasing |
| lowercasing | about 30 ns | a `String` per word | in the line above |
| folding (NFKD, mark filter) | about 40 ns | per-char iterator | once per surface form |
| stopword probe | about 15 ns | SipHash on a `HashSet<&str>` | once per surface form |
| stemming | about 220 ns | rust-stemmers [V S31] | once per surface form |
| per-document sort | 49-73 ns (31-46 on MS MARCO) | model: 5.2-7.7 ns x E[log2 L] | 0 |
| hashing and interning | 20-26 ns | 2 lookups x 22-30 ns per posting | 28, one probe per token, state update included |
| in-memory inversion (`push`) | 13-20 ns | 30-45 ns per posting | in the line above |
| positions | not present | | 4 |
| row ordering | none (host order) | | optional, under 2% |
| encoding (`finish`) | 11-15 ns | 25-35 ns per posting | 11.2 with positions |
| write and fsync | 3-5 ns | 6-11 ns per posting | 3 |
| WAL | not present | | 4 |

Only the rows from the sort downwards are in the measured 33 MB/s; the five analyzer rows are what
real text would add (about 130 ns per token without stemming, about 365 with).

**Protocol E0 (replaces this section).** A Rust-only lab binary (no Python), the first 1M lines of
`data/lab/paradedb-wikipedia.txt` and of the MS MARCO export (`lab/export.py`), the file mapped
and touched before timing; one thread at user-interactive QoS; three runs, report minimum and
median. Timers at document granularity around: split and copy; sort; count-new-terms loop;
`term_id` and `push` loop; and in `finish`: sort of term ids, decode, bound, output; then write
and fsync separately. Counters: tokens, postings, new terms, lookups, stream bytes,
reallocations. `/usr/bin/time -l` for instructions, cycles and peak footprint (the M4 exposes no
cache-miss counters without root, L:bench-method.md 2.5). Cost: about 3 minutes per corpus.

### 2.4 What the best engines achieve per core

| system | setting | rate | per core or thread | tag |
|---|---|---|---|---|
| Lucene nightly, 1 thread | c5.4xlarge, JDK 25, about 1 KB Wikipedia docs, positions, StandardAnalyzer, all stopwords indexed, waits for commit | 31.55 GB in 1,912 s | 16.5 MB/s | V S4 |
| Lucene nightly, 36 threads | Threadripper 3990X (64 cores), 2 GB RAM buffer, does not wait for merges | 1.08-1.16 TB/hour after the fix of a 5-year benchmark bug that indexed the body twice | 8.3-9.8 MB/s (decimal or binary TB) | V S3, S5 |
| Lucene 4, 2011 | 24 hardware threads, 20 indexing threads | 270 GB/hour after concurrent flushing (102 before) | about 4 MB/s | V S6 |
| Tantivy, 2017 | 4-core desktop, Wikipedia 8 GB, positions, lowercase only, no merges | 94 s on 4 threads | 21 MB/s | V S8 |
| Tantivy bench, 2023 | 1 thread, 100 MB budget, RAM directory, `wiki.json`, positions | 41 MiB/s without commit, 21 MiB/s with | 41 / 21 MiB/s | V S10, L:tantivy/benches/index-bench.rs |
| Tantivy stacker bench | hash map plus posting recorder only | 237 MiB/s (alice.txt), 360-485 MiB/s (Zipf keys), 114 MiB/s (5M unique keys) | | V S11 |
| Tantivy merge | measured on index bytes | 50 MB/s (HDFS), 75 MB/s (Wikipedia) | | V S13 |
| Quickwit | sizing guide; GH Archive on c5.xlarge; Binance | "around 7.5MB per second per core"; 27 MB/s per 4-vCPU node; 6.6 MB/s per vCPU average, 11 on one topic | 6.6-11 MB/s | V S14, S15, S16 |
| ATIRE, Gov2 | count index, multi-threaded, 426 GB of HTML, 26.5B tokens | 41 min | 10.8M tokens/s in total (hardware not re-verified) | V S17 |
| Lucene 5.2, Gov2 | positions index, 17.8B tokens | 2 h 00 | 2.5M tokens/s in total | V S17 |
| Wei and JaJa 2011 | 8 Nehalem cores, ClueWeb09 HTML, 6 parsers + 2 indexers | 204 MB/s without GPUs, 263 with two | 25.5 MB/s of HTML | V S18 |
| Moffat and Mackenzie 2023 | 1 core, Xeon Gold 6144, Wikipedia 13.8 GiB, document-level, in memory | 574.5 s | 24.1 MiB/s, 4.25M words/s | V S19 |
| SCIPIS 2024 | 32 cores, delimiter tokeniser, tf only, logs and metadata | 338 MiB/s with 2 indexer threads, 3.2 GiB/s with 32 | 100-169 MiB/s | V S21 |
| SeekStorm 1.0 | i7-13700H laptop, Wikipedia 5M, shard per core | 35-40K docs/s; single shard 558 s | about 60 MB/s in total [E] | V S57, S58 |

Reading: production engines with real analyzers, positions and durable output sit between 7 and
22 MB/s per x86 core. The 100 MiB/s class exists only for delimiter tokenisation and tf-only
postings. Zobel and Moffat already noted that "document parsing and fetching is a significant
component of index construction costs, perhaps half to two-thirds of the total time for Web
data" [V S22].

### 2.5 How the fast indexers invert

- **Lucene.** One private in-memory index per indexing thread (DWPT), flushed as a segment when
  the RAM buffer fills; before concurrent flushing (2011) a flush stopped all threads and the rate
  was 102 instead of 270 GB/hour [V S6]. Per token: `BytesRefHash` gives a term id; parallel
  arrays hold `lastDocIDs`, `lastDocCodes`, `termFreqs`, `lastPositions`; two byte-slice streams
  per term (documents and frequencies, with tf = 1 folded into the low bit of the document code;
  positions as vInt deltas). At flush the term ids are sorted and both streams are decoded and
  re-encoded by the codec [V S59 for the arrays, streams and flush; L for the hash class]. McCandless: "Flushing is CPU intensive -- the decode and
  reencode of the great many vInts is costly" [V S7].
- **Tantivy.** `subscribe(doc, pos, term)` calls `mutate_or_create` on the term hash map; the
  recorder compares `current_doc`, closes the previous document if it changed and records the
  position [V L:tantivy/src/postings/postings_writer.rs:207-232]. The table holds 8-byte
  `(u32 address, u32 hash)` entries plus an occupancy bitset, resized at 50% load, hashed with
  32-bit MurmurHash2; key bytes and the recorder live together in a bump arena addressed by `u32`
  [V L:tantivy/stacker/src/shared_arena_hashmap.rs:16-29, 157, 181]. Posting bytes go to an
  exponential unrolled list: blocks of 16 B doubling to 32 KB [V S9]. Design contract: "As long as
  the hash differ, we should jump at most three times in memory" [V S8]. Budget 15 MB to 4 GB per
  thread, at most 8 threads, flush when usage reaches the budget minus 1 MB [V
  L:tantivy/src/indexer/index_writer.rs:29-36, 199-216]. Serialisation sorts the terms once [V
  postings_writer.rs:60-80]. Tokenising is char by char (`char_indices`, `is_alphanumeric`), with
  an ASCII fast path only in the lowercaser [V L:tantivy/src/tokenizer/simple_tokenizer.rs,
  lower_caser.rs]. Tuning history: termmap +30% from hand-written short compares, +40% indexing
  from one shared arena map, 22% less memory from document-id deltas [V S12, S10].
- **PISA.** Two passes. `parse_collection` builds a forward index in batches of 10,000 documents
  per thread with batch-local term ids and remaps them at the end; `invert` turns a batch into one
  `(term, document)` pair **per token**, sorts the pairs in parallel, reduces them into per-term
  lists, writes uncompressed batches and merges batches by concatenating each term's lists [V
  L:pisa/src/invert.cpp:42-53, 104-107, 165-240, L:pisa/docs/src/guide/parsing.md]. Simple and
  parallel, but 8 bytes per token in memory and global term ids required up front.
- **Single-pass against sort-based.** Zobel and Moffat: sort-based and two-pass in-memory
  inversion need the complete vocabulary in memory; merge-based inversion (fill memory with
  growable lists, flush a run in term order, merge runs at the end) "is practical for collections
  of all sizes", parses once, "extends naturally to phrase indexing", and compression "can further
  reduce the cost of index construction by reducing the number of runs required" [V S22]. Heinz
  and Zobel introduced it as single-pass inversion that "does not require the complete vocabulary
  ... in main memory" [V S23, abstract only].
- **Immediate-access indexing** (Moffat and Mackenzie 2023): fixed blocks of 40-80 bytes chained
  per term, the vocabulary entry packed into the first block, "as little as two bytes per
  posting" in memory, and fast conversion to a static index [V S19]. Their 2022 paper shows a
  geometric (`Vec`-like) growth policy "can choke with less than half of the available memory
  actually being used" and that one extra indirection per access costs 25-30% of throughput
  because it is a second cache miss [V S20].
- **SCIPIS** (2024): Swiss table whose entries are the index entries themselves ("direct
  references", no pointer to a second region), contiguous posting arrays, huge pages, NUMA
  pinning; its Lucene baseline capped at 501 MiB/s on a machine where the redesigned index reached
  9.8 GiB/s [V S21].

Common denominator: one hash per token, one or two cache lines per token, compact append-only
streams with a hard memory budget, one sort of the vocabulary per flush.

### 2.6 Tokenising, lowercasing, folding, stemming, hashing

- **UAX #29 in Rust.** `unicode-segmentation` got an ASCII fast path in 1.13.2: 772 MiB/s on an
  ASCII log line against 110 MiB/s on its English sample and 116 on Japanese [V S24]. A Tantivy
  benchmark on Apple silicon: `unicode_words` 91 MiB/s tokenising mixed Wikipedia and 76 MiB/s
  with lowercasing; 434 and 231 MiB/s on ASCII-only Wikipedia; a hand-rolled DFA with a per-run
  ASCII path ("alyze") 367 and 236 MiB/s on the mixed text [V S25]. The crate's fast path needs
  the whole input to be ASCII, so one accented name sends a whole article down the slow path.
- **Mask-based scanning.** gigatoken classifies 64-byte batches into per-class `u64` masks with
  NEON, AVX2 or AVX-512, derives token boundaries by shifted-mask algebra and pops one bit per
  token: 2,460-2,600 MB/s against 983 MB/s for its scalar scanner on a harder grammar than word
  splitting; 21% of batches contain non-ASCII and take an extended path [V S26]. Its notes give
  the reason scalar scanners stall: a branch-miss floor of about 8 cycles per token. The opposite
  design, restarting a vector scan at each token, does nothing for natural text because tokens
  are shorter than a vector: 0.99-1.01x on English in one measured attempt [V S28]. infino's
  ASCII tokeniser uses 16-byte range compares and hands out borrowed slices when a token is
  already lowercase [V S27].
- **ASCII properties that make the fast path exact** [V S29]: no normalisation form changes an
  ASCII character and no combining mark attaches across one; ASCII case differs in one bit; a
  UTF-8 byte is ASCII iff its high bit is 0.
- **Stemming.** rust-stemmers 1.2.0 English: about 220 ns per word on an M3 Max over a 60K-term
  corpus [V S31]; Snowball C through PyStemmer 244 ns per word for English on a Ryzen 5 8600G
  [V S33]. At 5.9 bytes per token that is about 27 MB/s for stemming alone. PyStemmer ships a
  cache of 10,000 words "to speed up processing of common words" [V S32]; BPE tokenisers report
  91.7-99.9% memo hit rates on natural text [L S30].
- **Hashing short keys.** SipHash-1-3 (Rust's default): 10.7 ns for an 8-byte string in the
  standard library's bench [V S36], 1.42 GiB/s at 8 bytes on an M2 Max against 9.5 GiB/s for
  foldhash and 8.3 for FxHash [V S34]; rapidhash 1.75 ns for an English word on a Xeon 8488C and
  foldhash 1.48 ns after its inlining fix [V S35].
- **Prefetching hash probes.** Group prefetching, software-pipelined prefetching and AMAC give
  2.8x, 3.8x and 4.3x on uniform probes into a table far larger than the cache; under Zipf skew
  the first two fall to 1.2-2.2x; when the table fits the last-level cache they are 32% *slower*
  than the plain loop and AMAC is 21% faster [V S37].

### 2.7 Memory-bounded runs and merging

- **PG 18 parallel GIN** is the textbook Amdahl case: workers scan, accumulate and sort; the
  leader merges and performs all index inserts. tsvector index on a 21 GB table: 378 s serial,
  196 / 163 / 142 / 130 s with 1 / 2 / 4 / 6 workers, i.e. 2.9x at six workers; "I don't think
  it's possible to do much better - the actual index inserts can happen from a single process
  only" [V S39]. The commit notes the merge "can easily be ~50% of a serial build" [V S38]. An
  independent test got 77 s to 54 s with one worker [V S40].
- **pg_textsearch** tried a two-phase parallel build with a pre-allocated page pool and
  work-stealing merge groups (PR 231) and removed it two weeks later for a leader-only N-way merge
  (PR 244: 800 lines deleted, MS MARCO v2 with four workers from about 60 to 27 minutes) [V S50,
  S51]. Its blog argues "the merge/write phase is comparatively cheap" and reports 17m37s with 15
  workers against ParadeDB's 8m55s with 14 on the same machine [V S52]. Workers scan disjoint
  contiguous block ranges with `table_beginscan_tidrange`, 64 MB minimum budget each, and spill
  segments to a BufFile [V S53]. Version 1.5 added the bulk-read buffer strategy "avoiding
  unnecessary shared-buffer population" [V S54].
- **ParadeDB**: each worker runs a single-threaded Tantivy writer on its share of
  `maintenance_work_mem` (15 MB minimum), flushes segments when the budget is hit and merges *its
  own* segments down to its share of the target count [V
  L:paradedb/index_write/src/postgres/build_parallel.rs:387-460, 924-987,
  L:paradedb/common/src/gucs.rs:1289-1314]. The heap is read with the ordinary parallel scan [V
  build_parallel.rs:211, 323, 449].
- **TIN**: "each worker prefers about 1 GB"; with less, "the index it writes is more fragmented,
  and that fragmentation slows every query on the index until you REINDEX"; "TIN splits an index
  into segments at build time, one per core by default" [V S1].
- **Lucene** added intra-merge parallelism in 9.11 (across index structures, not across term
  ranges; a force-merge fell from 18.9 s to 6.6 s) and disabled it again for everything but
  vector graphs before 10.0 because of correctness issues [V S55]. A single merge of one field's
  postings is single-threaded.
- **Merging sorted runs in parallel is a solved problem**: exact multisequence splitting gives
  each thread a disjoint key range of all runs and a precomputed output range; "calculating the
  exact partition only costs negligible time" [V S56].
- **Tantivy's merge** runs at 50-75 MB/s of index bytes [V S13]: a decode and re-encode. A merge
  of runs that cover disjoint, ascending row ranges needs neither.

### 2.8 Postgres mechanics

- **Opting in.** `amcanbuildparallel` in `IndexAmRoutine`; "ambuild routines that support parallel
  builds must work these details out for themselves" [V S46, S44]. The planner grants workers by
  table size, capped by `max_parallel_maintenance_workers`, and "parallel workers must have at
  least a 32MB share of the total maintenance_work_mem budget. There must also be a remaining 32MB
  share for the leader"; `maintenance_work_mem` is the limit for the whole operation, not per
  worker [V S45].
- **How the heap is divided.** The ordinary parallel scan hands out chunks of consecutive blocks
  from a shared atomic counter: the relation is cut into about 2,048 chunks of at most 8,192
  blocks (64 MB), with chunk sizes halving near the end [V S43]. A worker therefore sees many
  interleaved ranges. ParadeDB and GIN use this; pg_textsearch gives each worker one contiguous
  range through a TID-range scan with the transaction snapshot [V S53].
- **A range scan with index-build semantics exists.** `table_index_build_range_scan(table, index,
  info, allow_sync, anyvisible, progress, start_blockno, numblocks, callback, state, scan)`: "As
  table_index_build_scan(), except that ... only the given number of blocks are scanned"; the heap
  implementation calls `heap_setscanlimits` when `allow_sync` is false and begins its own serial
  scan when `scan` is NULL, using SnapshotAny with an OldestXmin horizon for a normal build and a
  registered MVCC snapshot for a concurrent one [V S44]. BRIN uses it to summarise one range. It
  gives disjoint contiguous ctid ranges and the same visibility rules as a serial build
  (recently dead tuples, HOT chains); a plain MVCC TID-range scan applies neither [L, my reading
  of the two code paths].
- **Writing pages.** PG 17's bulk-write facility (`smgr_bulk_start_rel`, `smgr_bulk_get_buf`,
  `smgr_bulk_write`, `smgr_bulk_finish`) bypasses the buffer manager, queues 32 pages, WAL-logs
  them in one `log_newpages` record, stamps checksums, writes each page once with `smgrextend`,
  and registers a single fsync (or syncs itself if a checkpoint started meanwhile). It assumes "no
  other backends access the relation while we are loading it" and writes non-sequential blocks by
  zero-filling the gap [V S41].
- **The end-of-build WAL pass.** `log_newpage_range` reads every page through the buffer manager
  with `ReadBufferExtended`, takes an exclusive lock, calls `MarkBufferDirty`, writes one FPI
  record per 32 pages and sets the page LSN [V S42]. An index written first and logged afterwards
  is therefore read back in full and written a second time by the checkpointer. ParadeDB does
  exactly this, in the leader, for the whole index [V L:paradedb/.../build.rs:51-88]. TIN: "The
  last phase of an index build writes the whole index to WAL", and that pass draws on
  `max_worker_processes` [V S1].
- **Skipping WAL.** With `wal_level = minimal`, commands "do not to write WAL at all if ... the
  current subtransaction (or top-level transaction) created or truncated the table or index they
  change"; files above `wal_skip_threshold` are fsynced at commit instead [V S47]. TIN states the
  same rule [V S1]. The benchmark runs at the default `replica`.
- **`wal_compression`.** It compresses full-page images only. On a 429 MB table that generated
  727 MB of FPIs: lz4 574 MB at unchanged CPU time, zstd 523 MB at +4%, pglz 566 MB at +50% [V
  S48]. In Callaghan's insert benchmark the index-creation step ran at 304,545 rows/s with it
  off, 300,000 with lz4, 268,000 with zstd and 163,415 with pglz [V S49]. Bit-packed postings
  are close to incompressible, so for a compact index the setting buys little and costs a core
  [E].
- **Detoasting.** Stack Exchange bodies average 563 bytes [V via L:tin.md], so most are stored
  inline and uncompressed; values over about 2 kB are compressed and may move out of line [L,
  PostgreSQL TOAST documentation, not re-read]. Budgeted at 1 ns/byte including the tuple walk.

### 2.9 What reordering and bigrams cost at build time

- **Recursive bisection**: 6-16M postings/s in total on 12-32 threads in the published runs; at
  150M that is 10-25 minutes on 8 vCPUs before the forward index and the rewrite [E in
  L:reordering.md 2.2]. Lucene's reorderer on 10M Wikipedia documents: indexing 6.5 minutes,
  reordering 5.6, rewriting 7.4 [V via L:reordering.md]. It is 1.2-3x the whole build budget.
- **Length ordering**: a sort of row lengths per window (64K rows: under a millisecond per window
  [E]) and a per-row map back to ctid. It requires that a window's token ids or text be buffered
  before row numbers are assigned: 64K rows x 100 tokens x 4 B = 26 MB per worker [E].
  `compression.md` measured what it buys: derived block bounds 1.045x from exact instead of 3.09x
  on Wikipedia, and exact lengths at 0.4 bits per row [V via L:compression.md].
- **Bigram terms**: SeekStorm on 5M Wikipedia documents, single shard: single terms 558 s and
  3.88 GB; frequent bigrams 605 s (1.08x) and 4.48 GB (1.15x); frequent bigrams and trigrams
  636 s (1.14x) and 4.61 GB (1.19x); "mixed" bigrams (one frequent word suffices) 2,138 s (3.83x)
  and 11.3 GB (2.92x) [V S57]. SeekStorm fixes the frequent-term list at index creation because
  automatic detection would mean "we either need to index the first block without frequent terms
  and N-grams, or we need to reindex it" [V S57]. `positions.md` 4.1 sizes dense-pair terms at
  +0.08 to +0.15 postings per token on Stack Exchange text for 32-64 dense terms.

---

## 3. Design: build architecture and budgets

Everything here is a design with budgets, not a result.

### 3.1 Pipeline

1. **Sample (leader, about 2 s).** Read about 0.1% of heap pages (11K pages of an 85 GB heap),
   tokenise them, and fix: the dense-term set for pair terms, the initial table sizes, an average
   length for provisional bounds (the kernel already scales stored bounds by
   max(1, avgdl_now / avgdl_then)), and stripe boundaries by bytes rather than by pages.
2. **Stripes.** The heap is cut into S contiguous block ranges, S about 8 per worker. Workers
   claim the next stripe from an atomic counter in the DSM segment and scan it with
   `table_index_build_range_scan(..., allow_sync = false, ..., start, n, callback, state, NULL)`
   under the bulk-read strategy. Contiguity keeps ctid order inside a stripe; claiming balances
   skew, which one range per worker (pg_textsearch) cannot.
3. **Invert (per worker, per document).** Tokenise the whole value into a token array (mask-based
   scanner, section 4 Idea 3); hash every token once; probe a table of 32-byte slots that hold the
   key inline (up to 15 bytes; longer keys in the arena), the pending posting (`last_row`, running
   tf) and the tail of one arena stream per term. Same row: bump tf and append a position delta.
   New row: append the previous `(row delta << 1 | tf == 1)[, tf]` and start again. No
   per-document sort, no second lookup. Dense pairs are a K x K direct-indexed table of term slots
   keyed by the previous and current dense ids.
4. **Flush a run** when the arena reaches its budget, checked only at rows that are multiples of
   64, so run boundaries never split a block. Sort the term slots by key once, then encode each
   term straight into the final forms (bitmap, Elias-Fano or packed blocks, tf, bounds, positions)
   with block ids relative to the stripe, and hand full 8 KB pages to the bulk writer, which
   WAL-logs and writes them. A run is final when it is written; nothing reads it again during the
   build except its small lexicon.
5. **Publish.** Per segment (one per worker's share, as TIN does), either (a) concatenate the
   worker's runs term by term into contiguous arrays (one sequential rewrite, done by the worker
   itself, in parallel with the others), or (b) merge only the run lexicons into one segment
   lexicon whose entries list each run's extent, copying only extents below a size threshold.
   Row base of a stripe = sum of the preceding stripes' rows rounded up to 64. No step is
   single-threaded over the postings.

Analytics hosts use the same kernel steps 3-5 with threads instead of processes and files or
objects instead of pages; the kernel API grows from `add` / `finish` to `add`, `mem_usage`,
`flush_run` (block-aligned bytes plus a lexicon) and `publish(runs)`.

### 3.2 Time budget

Workload: 84.5 GB, 150M rows, 15.0B tokens, 9.0B postings, final index about 30 GB with positions
(L:compression.md 4.8) [E]. Costs are per M4 P-core.

| stage | unit cost | ns per token | share | evidence for the unit cost |
|---|---|---|---|---|
| S1 heap scan, deform, detoast | 1.0 ns/byte | 5.6 | 9% | E |
| S2 tokenise and lowercase | 1.5 ns/byte (660 MB/s) | 8.5 | 13% | ASCII paths at 434-772 MiB/s [V S24, S25]; mask scanners at 2.5 GB/s [V S26] |
| S3 hash, probe, document state | 28 ns/token | 28.0 | 43% | Tantivy map plus recorder 237 MiB/s = about 23 ns/token on a tiny vocabulary [V S11] |
| S4 position append | 4 ns/token | 4.0 | 6% | E, same cache line as the stream tail |
| S5 flush: sort terms, encode | 12 ns/posting + 4 ns/position | 11.2 | 17% | E |
| S6 lexicon merge, small extents | | 1.0 | 2% | E |
| S7 page assembly, checksum, write | 1.5 ns per index byte | 3.0 | 5% | E |
| S8 WAL full-page images | 2.0 ns per index byte | 4.0 | 6% | E |
| **total** | | **65.3** | | 11.6 ns/byte = 86 MB/s |

Kernel-only (S2-S6): 52.7 ns/token = 107 MB/s. Bottom-up sums of this kind are optimistic, so
the gates are set at 70%: **kernel-only at least 75 MB/s and all-in at least 60 MB/s per M4
P-core**. For reference, Tantivy's inversion alone measures 41 MiB/s on its author's machine and
our current Builder 33-48 MB/s with a trivial tokeniser and no positions.

| placement | per i7i vCPU at the gate / at budget | 85 GB on 8 vCPUs, efficiency 0.9 | TIN |
|---|---|---|---|
| 8 distinct cores (launch protocol, 0.61 of M4) | 36.6 / 52 MB/s | 5.3 / 3.8 min | 8m10s measured, 21.6 MB/s |
| 4 cores with SMT (0.35-0.4 of M4) | 21-24 / 30-34 MB/s | 9.3 / 5.8 min | about 13 min [E], not published |
| Graviton4, 8 cores (0.5 of M4) | 30 / 43 MB/s | 6.5 / 4.5 min | not published |

**Stated target: 36 MB/s per i7i core all-in (band 36-52), 1.7-2.4x TIN, i.e. 85 GB in at most
5.3 minutes on 8 unpinned vCPUs.** The floor of the band under SMT pinning only ties TIN's
published time, and that comparison would have to be rerun for TIN as well.

### 3.3 Memory budget

| item | per worker | 8 workers |
|---|---|---|
| arena streams (about 2.1 B per token: 1.15 per position + 1.6 per posting x 0.6) [E] | 1.00 GB = 476M tokens = 4.8M rows = 2.7 GB of text | 8.0 GB |
| term slots, 2^22 x 32 B | 134 MB | 1.1 GB |
| row lengths and ids of the open run | 58 MB | 0.5 GB |
| token array, hashes, flush and bulk-write buffers | 48 MB | 0.4 GB |
| leader: lexicon merge buffers, stripe table | | 1.3 GB |
| **total anonymous memory** | **1.25 GB** | **about 11.3 GB** |

Moffat and Mackenzie reach "as little as two bytes per posting" for document-level postings in
memory [V S19], which supports the stream figure. Runs: 150M / 4.8M = 32, four per worker. With
`maintenance_work_mem` = 24 GB each worker can take 2.5 GB and write two runs. The budget is
enforced by the arena, not by `malloc`, as in Tantivy [V S9]. TIN's rule is the same order: 1 GB
per worker [V S1]; ParadeDB needed a 64 GB container [V via L:tin.md].

### 3.4 Disk and WAL budget

Index I = 30 GB. Variant (b): pages written once (30 GB) plus up to 20% rewritten small extents
and the lexicon (6 GB), WAL the same again: about 72 GB written in total, about 240 MB/s averaged
over a five-minute build, spread over the whole build instead of a burst at the end. Variant (a)
adds a 30 GB temporary copy. For comparison, write-then-`log_newpage_range` writes the index
twice and the WAL once (3 x I) and reads the index back through shared buffers [V S42]. Because
every term is index bytes, **index size is a build-time lever**: at TIN's 50.7 GB the same
pipeline would write 120 GB.

### 3.5 Extrapolation rule

time(150M) = sum over stages of (ns per token, or per byte, measured on the M4) x (tokens or
bytes at 150M) x hardware factor / (8 x efficiency).

- Runs are bounded by memory, not by corpus size, so table sizes, arena sizes and the cache-miss
  profile of the inner loop are the same at 1M rows and at 150M when the laptop run uses the same
  per-worker budget (1.25 GB). Only the number of runs changes. This is the property that lets a
  5-minute laptop run stand for the cloud run's inner loop; it has to be shown by measuring ns per
  token at 2, 4 and 8 runs.
- Hardware factor: 1/0.61 per i7i core, 1/0.5 per Graviton4 core, 1/0.35-0.4 per SMT-shared vCPU
  [V and E via L:simd-hw.md], to be replaced by one calibration of a reference engine (Tantivy's
  `index-bench`) on both machines, as `bench-method.md` Idea 6 prescribes.
- Not measurable on the laptop: heap scan and detoast, bulk write, WAL, page-cache pressure in a
  32 GB cgroup, SMT. S1, S7 and S8 stay estimates (20% of the budget) until one Linux run inside
  Postgres.

### 3.6 Optional work at build time

| feature | time | memory or size | verdict |
|---|---|---|---|
| positions | +25-35% of kernel time [E] | index about 2x (30 GB against 15 GB) | in the timed build; it is the benchmark |
| dense-pair terms, K = 32-64, dense set from the sample | +5-10% [E]; SeekStorm +8% [V S57] | +11-25% postings (L:positions.md) | affordable |
| rows length-sorted inside 64K-row windows | under 2% [E] | 26 MB per worker; a row map in the host | affordable; decided by `compression.md` and `oltp.md` |
| recursive bisection | +10-25 min at 150M [E in L:reordering.md] | forward index about 10 GB | not in the timed build; a later maintenance pass |
| surface-form memo for stemming | makes stemmed builds cost about the same as unstemmed [E] | a 1-2 MB direct-mapped cache | affordable |

### 3.7 If one physically contiguous segment is ever required

Merge by term range, not in the leader. Run lexicons carry each term's byte lengths, so the
output offset of every term is a prefix sum; splitters chosen by exact multisequence selection
[V S56] give each worker a disjoint term range of all runs and a pre-computed output range.
Because runs cover disjoint ascending row ranges, a term's lists are concatenated in run order
and no comparison of row ids is needed. Cost at 150M [E]: 30 GB read, 30 GB written, 30 GB of
WAL, about 3 ns per byte of CPU = 90 core-seconds, so about 12 s of CPU time on 8 workers and
20-45 s of wall time bounded by the device. The alternative in today's engines, one decoding
merge at Tantivy's measured 50-75 MB/s of index bytes [V S13], would take 400-600 s for 30 GB:
more than the whole build budget.

---

## 4. Ideas for our kernel (ranked by expected value)

### Idea 1. Single-pass recorder inversion with one-line term slots: delete the per-document sort

**Mechanism.** Replace sort-and-count in `add` by the scheme of section 3.1 step 3: one hash per
token (foldhash or rapidhash class), open addressing over 32-byte slots with the key inline, the
pending posting in the slot, the first posting kept inline so that terms seen once never allocate
a stream, and exponential arena chunks (16 B to 4 KB) for the rest. `finish` sorts the slots once
and decodes streams straight into the output arrays. Bounds use one f32 factor per row instead of
an f64 division per posting.

**Expected gain.** Today's benchmark build (whitespace, no positions): Wikipedia 238 s to 90-120 s
and MS MARCO about 41 s to 18-22 s, i.e. 2-2.6x [E from section 2.3: the sort disappears; 1.33B
token probes at about 22 ns replace 1.17B SipHash lookups; `push` and `finish` lose a decode and
a division]. Memory per term falls from about 115 B to about 55 B, and the streams lose `Vec`
slack.

**Smallest experiment.** E0 plus an A/B of the two `add` implementations in the Rust lab binary
on the 1M-row prefixes; then the full 4.64M corpus once. Outputs must be byte-identical. Kill if
Wikipedia improves by less than 1.5x or H1 fails.

**Extrapolation.** ns per token at a fixed run budget carries to any corpus size (section 3.5).
The cloud factor is the generic one because the loop is hash-and-append with no SIMD dependence.

**Prior art.** Lucene's chain and Tantivy's stacker (section 2.5). Novelty 1 of 5; it is the
largest single gain available.

### Idea 2. Stripes, block-aligned runs, and publication without re-inversion

**Mechanism.** Section 3.1 steps 2, 4 and 5: stripes claimed dynamically and scanned with
`table_index_build_range_scan`; the memory check only at 64-row boundaries, which makes every run
a whole number of blocks so that concatenation is exact with no padding and no bit shifting;
runs encoded in final form with stripe-relative block ids; per-segment publication by
concatenation in the worker, or by merging lexicons and listing extents; pages through the
bulk-write facility so that WAL is written as runs are flushed.

**Expected gain.** Removes the three serial tails seen in other engines: the leader merge
(pg_textsearch: 17m37s against 8m55s), single-process inserts (PG GIN: 2.9x at six workers), the
serial WAL pass with its read-back and second write (ParadeDB). Bounds memory at 1.25 GB per
worker. Replaces our re-inverting `merge` for ordered ranges: a concatenation is a copy at
memory speed, not 150 ns per posting.

**Smallest experiment.** Kernel only, no Postgres: build 4.64M Wikipedia as 8 stripes of 2-4 runs
on 4 P-core threads with a 256 MB budget; publish both ways; compare with the one-run build:
identical top-10 and counts on the full query set, size overhead, QPS, build wall time. Kill if
the size overhead exceeds 3% or QPS drops more than 5% at up to 8 extents per segment, or the
4-thread speedup is under 3.4x. Then one functional run inside Postgres in Docker to check
`table_index_build_range_scan` in a worker and bulk writes from several workers into disjoint
block ranges of one relation.

**Extrapolation.** Runs per worker at 150M follow from bytes per token and the budget (four at
1.25 GB); the experiment sets the same count. Peak RSS per worker is the budget by construction.
Efficiency is measured on 4 P-cores and assumed to hold at 8 because workers share nothing;
that assumption needs the cloud run.

**Prior art.** TIN builds one segment per worker over contiguous pages and merges by
"transfer[ring] ownership of bitmaps" (L:tin.md); LSM trivial moves; `tin.md` Idea 6 proposed
concatenation. New here: the 64-row flush rule, stripe-relative ids, one lexicon over several
extents, and the range-scan API as the way to get both contiguity and index-build visibility.
Novelty 3 of 5.

### Idea 3. A mask-based tokenizer with a per-block ASCII path, and a surface-form memo

**Mechanism.** Classify 64 bytes at a time into letter, digit, mid-letter, mid-number and
underscore masks; derive UAX #29 word boundaries for ASCII by shifted-mask algebra (a mid
character joins only between two letters or two digits); pop token ends with trailing-zero
counts; lowercase by OR 0x20 under the letter mask. Any block with a high bit set goes to the
scalar `unicode_words` path for that run of bytes only, not for the whole document. In front of
the analysis chain, a small direct-mapped cache keyed by the raw token bytes (up to 15, stored
inline, compared exactly) returns the term slot directly, so lowercasing, folding, the stopword
test and stemming run once per distinct surface form per run.

**Expected gain.** Tokenising from 76-110 MiB/s (mixed text through `unicode-segmentation`) to
at least 500 MB/s; the `standard` analyzer from an estimated 130 ns per word to under 15; a
stemmed build within 1.15x of an unstemmed one, instead of 1.8x slower today and about 4x slower
once the rest of the pipeline costs 65 ns per token. Without this, real text
would cost today's build about 40% of its time in the analyzer without stemming and about two
thirds with it (130 or 365 ns per token on top of 179; section 2.3) [E].

**Smallest experiment.** Differential test against `unicode_words()` plus the current chain over
raw MS MARCO passages (8.8M), cooking.SE post bodies with their HTML, and property tests: every
document must yield the identical term sequence. Then throughput per stage and the memo hit rate
for cache sizes 4K to 1M entries. Kill if mixed-text throughput stays under 300 MB/s, or if
exactness needs a fallback on more than 5% of bytes.

**Extrapolation.** Per-byte cost depends on the non-ASCII share of the corpus, which is a
property of the text: measure it on one 2 GB part of the public benchmark dump. NEON, AVX2 and
AVX-512 paths differ only in block width.

**Prior art.** gigatoken, tokensim and Hugging Face tokenizers for BPE pre-tokenisation; the
ASCII path in `unicode-segmentation` (whole input only); stem caches in PyStemmer. I found no
search engine that combines an exact UAX #29 mask scanner with a memo over the whole analysis
chain. Novelty 3 of 5.

### Idea 4. A sampling pre-pass that fixes what one-pass builds otherwise learn too late

**Mechanism.** Section 3.1 step 1. One 0.1% sample decides the dense-term set (stored in the
index, identical in every segment, which removes the "dense sets differ across segments" problem
of `positions.md` 4.1 and makes pair terms a table lookup during inversion), pre-sizes the slot
tables (no rehash during a run), supplies the average length for bound bytes written at flush,
and places stripe boundaries by estimated bytes.

**Expected gain.** Dense-pair terms at +5-10% build time instead of a second pass over the
positions of the densest terms, which hold 30-40% of all positions; no table growth pauses;
stripes within a few percent of equal work.

**Smallest experiment.** Offline on the existing corpora: choose the top-K terms from samples of
0.01%, 0.1% and 1% and compare with the true top-K (K = 16 to 128); measure pair postings per
token and the inversion-time adder. Kill if the 0.1% sample misses more than 2 of the true
top-32, or the adder exceeds 15%.

**Extrapolation.** The top of the frequency distribution is stable under sampling at any scale;
pair postings per token is a property of the language (L:positions.md).

**Prior art.** SeekStorm requires a user-supplied frequent-term list for the same reason [V S57];
Wei and JaJa sample 1 MB per GB to assign terms to CPU or GPU [V S18]. Novelty 2 of 5.

### Idea 5. Prefetch-batched interning over a document's token array

**Mechanism.** Because the tokenizer yields the whole document's tokens before inversion, compute
all hashes first, issue prefetches for the slots (and, one stage later, for the stream tails) and
then process: group prefetching with a group equal to the document, or AMAC with about 10 probes
in flight.

**Expected gain.** 1.2-1.5x on stage S3 when the run's vocabulary is far larger than L2 (millions
of terms), nothing or a loss when it fits: the published results are 2.8-4.3x on uniform probes,
1.2-2.2x for group prefetching under Zipf skew, and minus 32% when the table fits in cache [V
S37]. Our token stream is Zipfian with a hot head, so the low end applies. Worth more on the
cloud cores (2 MB L2) than on the M4 (16 MB L2).

**Smallest experiment.** Microbenchmark on real token streams with the table sized as in a
1.25 GB run: ns per token with and without batching, on P-cores and on E-cores as a stand-in for
small caches. Kill if the gain is under 10% at that size.

**Extrapolation.** Gain grows as cache shrinks; the M4 result is a lower bound for i7i and
Graviton4, which the calibration run must confirm.

**Prior art.** Hash-join prefetching; not used by Lucene or Tantivy. Novelty 3 of 5.

### Idea 6. Length-homogeneous blocks through a windowed sort; bisection outside the build

**Mechanism.** Buffer token ids for a window of 64K rows, sort the window by length (or by length
class, keeping ctid order inside a class), assign row numbers, then invert. Per-block length
ranges become narrow, which is what the derived bounds of `compression.md` Idea 3 need, without a
global sort. Bisection, if wanted, runs later per segment as maintenance.

**Expected gain.** Bound tightness near 1.05x at under 2% build time, against 10-25 minutes for
bisection at 150M. Cost: rows inside a window are no longer in ctid order, so the host needs a
per-row map (L:reordering.md Idea 3, L:oltp.md Idea 6).

**Smallest experiment.** On 1M Wikipedia rows, windows of 4K, 64K and 1M rows: block-bound
tightness, bytes of lengths and of the row map, build-time adder. Kill if tightness at 64K is
worse than 1.15x, or the map costs more than 2 bytes per row.

**Extrapolation.** Tightness depends on the window size and the length distribution, not on N.

**Prior art.** Length-class partitioning is `compression.md` Idea 3; the window is the
build-time form of it. Novelty 2 of 5.

---

## 5. What a hostile expert reviewer would say

1. "Your build number is a whitespace split over pre-normalised ASCII with no positions, measured
   once on a paging laptop with Python in the loop. Per core you are behind TIN." Correct;
   section 1, points 1-3.
2. "A two-point fit is not a profile." Correct; it is offered as hypotheses H1-H3 with the
   measurement that replaces it.
3. "Budgets that add up to 107 MB/s on paper never survive branch misses and cache misses;
   Tantivy does 41." The gates are 70% of budget, the mechanism behind each stage is named, and
   Idea 1's experiment has a kill criterion. Nothing here should be quoted as a result.
4. "Eight vCPUs are four cores." Then every engine slows by about 1.6x; compare under one
   placement and say which.
5. "Extents are fragmentation; TIN documents that fragmented indexes are slower." Measured by
   Idea 2's experiment; variant (a) is the fallback and costs one parallel sequential rewrite.
6. "Several backends extending one relation outside the buffer manager is asking for trouble."
   The bulk-write facility assumes a single loader [V S41]. Disjoint block ranges per worker is
   the idea pg_textsearch implemented and then removed for complexity [V S50, S51]. This is the
   riskiest part and needs a Postgres prototype before any claim.
7. "Stripes with their own row bases make row ids non-dense and break COUNT by arithmetic." At
   most 63 unused positions per stripe; they must be in the excluded-rows bitset so that NOT and
   match-all stay exact.
8. "A sample cannot give you an average length." It is used only for provisional bound bytes,
   which the existing scale rule keeps safe; scoring uses exact lengths and current statistics.
9. "Stemming memo: the benchmark does not stem." True; the memo matters for parity builds with
   `stemmer` set, and for accent folding on non-English text.
10. "Index-build visibility in workers." Each worker's range scan computes its own horizon in a
    normal build and must share the leader's snapshot in a concurrent one; see open question 3.

---

## 6. Open questions

1. E0 has not been run. Are H1-H3 true, and what are the real stage shares at 1M rows?
2. Real token, posting and vocabulary counts of the 150M Stack Exchange corpus (I use 15.0B and
   9.0B; Stannum counts 6.8B pairs). One 2 GB part of the public dump would settle the per-row
   ratios and the non-ASCII share.
3. Can `table_index_build_range_scan` be called from parallel workers with `scan = NULL` for both
   normal and concurrent builds without violating the snapshot rules (`heapam_handler.c` asserts
   `allow_sync` for a passed-in parallel scan and takes its own snapshot otherwise)? What does
   `CREATE INDEX CONCURRENTLY`'s second scan and validation phase require of the access method?
4. Can several workers bulk-write disjoint block ranges of one relation safely (`smgrextend`
   beyond the current end, 1 GB segment files, checkpoints during the build, the fsync rule in
   `smgr_bulk_finish`), or must each worker own a fork or pre-extended extents?
5. Sustained sequential write rate of the i7i instance store and its behaviour under 240 MB/s of
   index plus WAL inside a 32 GB cgroup with 24 GB of shared buffers configured; what
   `tin.build_io_concurrency` controls.
6. How many extents per term can the query path absorb (seek, block-max ordering across extents)
   before the physical concatenation pays for itself?
7. Does the exactness test of the mask tokenizer pass on all of UAX #29's ASCII cases (apostrophes
   between letters, dots and commas between digits, underscores), and how often does real text
   fall back?
8. TIN's build time under the pinned v1.0.6 protocol and on Graviton4; whether its build includes
   positions for every field by default.
9. Flush cost into the final forms (Elias-Fano, packed tf, positions) is budgeted at 12 ns per
   posting and 4 ns per position without a measurement; the format itself is still open
   (`compression.md`, `positions.md`).
10. The uncompressed size of the MS MARCO v2 passage text, to turn ParadeDB's 8m55s into MB/s.

---

## 7. Sources

Local (read in this session unless noted):

- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (Builder 994-1190, merge 929-959, save
  575-612, Python constructor 1253-1262), `src/analyzer.rs` (96-117), `Cargo.lock`.
- `/Volumes/ExternalData/repos/open-search-bench/results/*.jsonl`, `data/pw-*.log`,
  `data/msmarco-*.log`, `data/paradedb-wikipedia-prepare.log`; worktree `bench/corpus.py`,
  `bench/engines/bitbm25_.py`, `lab/export.py`; Parquet metadata and the `dl` tables of the oracle
  databases (read-only aggregate for the token-weighted lengths).
- `/Volumes/ExternalData/repos/_ext/tantivy`: `src/indexer/index_writer.rs`,
  `src/postings/postings_writer.rs`, `src/postings/recorder.rs`,
  `stacker/src/shared_arena_hashmap.rs`, `src/tokenizer/simple_tokenizer.rs`,
  `src/tokenizer/lower_caser.rs`, `benches/index-bench.rs`.
- `/Volumes/ExternalData/repos/_ext/pisa`: `src/invert.cpp`, `src/forward_index_builder.cpp`,
  `docs/src/guide/parsing.md`, `docs/src/guide/inverting.md`.
- `/Volumes/ExternalData/repos/_ext/paradedb`: `index_write/src/postgres/build.rs`,
  `index_write/src/postgres/build_parallel.rs`, `common/src/gucs.rs`,
  `pg_search/src/postgres/mod.rs`, `docs/operate/performance-tuning/create-index.mdx`.
- Earlier notes in this directory: `tin.md`, `paradedb.md`, `simd-hw.md`, `compression.md`,
  `positions.md`, `reordering.md`, `oltp.md`, `bench-method.md`.

Web:

- S1 PlanetScale, TIN operational guidance. https://planetscale.com/docs/postgres/search/operations
- S3 Lucene nightly indexing benchmark. https://benchmarks.mikemccandless.com/indexing.html
- S4 luceneutil issue 616, "Body field has been indexed TWICE per document since Nov 2021".
  https://github.com/mikemccand/luceneutil/issues/616
- S5 lucene-site PR 90, "Update indexing throughput claim to over 1TB/hour".
  https://github.com/apache/lucene-site/pull/90
- S6 McCandless, "265% indexing speedup with Lucene's concurrent flushing", 2011.
  https://blog.mikemccandless.com/2011/05/265-indexing-speedup-with-lucenes.html
- S7 McCandless, "Lucene's indexing is fast!", 2010.
  https://blog.mikemccandless.com/2010/09/lucenes-indexing-is-fast.html
- S8 Masurel, "Of tantivy's indexing", 2017. https://fulmicoton.com/posts/behold-tantivy-part2/
- S9 Masurel, "Of tantivy indexing datastructure, the stacker", 2019.
  https://fulmicoton.com/posts/tantivy-stacker/
- S10 Tantivy PR 2243 and the 0.22 release post. https://github.com/quickwit-oss/tantivy/pull/2243 ,
  https://quickwit.io/blog/tantivy-0.22
- S11 Tantivy PR 2492 (stacker bench). https://github.com/quickwit-oss/tantivy/pull/2492
- S12 Tantivy PR 2058 (termmap +30%). https://github.com/quickwit-oss/tantivy/pull/2058
- S13 Tantivy PR 1389 (merge throughput). https://github.com/quickwit-oss/tantivy/pull/1389
- S14 Quickwit cluster sizing. https://quickwit.io/docs/deployment/cluster-sizing
- S15 Quickwit, "Scaling search to terabytes on a budget", 2023.
  https://quickwit.io/blog/benchmarking-quickwit-engine-on-an-adversarial-dataset
- S16 Quickwit, "How Binance built a 100PB log service", 2024.
  https://quickwit.io/blog/quickwit-binance-story
- S17 Lin et al., "Toward Reproducible Baselines: The Open-Source IR Reproducibility Challenge",
  ECIR 2016. https://cs.uwaterloo.ca/~jimmylin/publications/Lin_etal_ECIR2016.pdf
- S18 Wei and JaJa, "A Fast Algorithm for Constructing Inverted Files on Heterogeneous
  Platforms", IPDPS 2011. https://users.umiacs.umd.edu/~josephj/Indexing_IPDPS2011.pdf
- S19 Moffat and Mackenzie, "Efficient Immediate-Access Dynamic Indexing", IP&M 2023.
  https://jmmackenzie.io/pdf/mm23-ipm.pdf
- S20 Moffat and Mackenzie, "Immediate-Access Indexing Using Space-Efficient Extensible Arrays",
  ADCS 2022. https://dl.acm.org/doi/fullHtml/10.1145/3572960.3572984
- S21 Orhean et al., "SCIPIS", JPDC 2024.
  https://datasys.cs.iit.edu/publications/2024_JPDC24_SCIPIS.pdf
- S22 Zobel and Moffat, "Inverted Files for Text Search Engines", ACM Computing Surveys 2006.
  https://www.ccs.neu.edu/home/vip/teach/IRcourse/2_indexing_ngrams/lecture_notes/zobel_inverted_files.pdf
- S23 Heinz and Zobel, "Efficient single-pass index construction for text databases", JASIST
  2003 (abstract only). https://doi.org/10.1002/asi.10268
- S24 unicode-segmentation PR 147, ASCII fast path.
  https://github.com/unicode-rs/unicode-segmentation/pull/147
- S25 Tantivy PR 2946, tokenizer comparison. https://github.com/quickwit-oss/tantivy/pull/2946
- S26 gigatoken, `src/pretokenize/fast/r50k.rs`.
  https://github.com/marcelroed/gigatoken/blob/542367a3/src/pretokenize/fast/r50k.rs
- S27 infino, `src/superfile/fts/tokenize.rs`.
  https://github.com/infino-ai/infino/blob/af96d957/src/superfile/fts/tokenize.rs
- S28 ffbpe PR 30, portable SIMD pretokenizer. https://github.com/tokn-ai/ffbpe/pull/30
- S29 Hugging Face, "Tokenmaxxing BERT". https://huggingface.co/blog/huggingface/tokenmaxxing-bert
- S30 tokensim README. https://github.com/SudoEvrything/tokensim
- S31 go-stemmers README (rust-stemmers timing). https://pkg.go.dev/github.com/freeeve/go-stemmers
- S32 PyStemmer quickstart. https://github.com/snowballstem/pystemmer/blob/master/docs/quickstart.txt
- S33 Radixor Python performance page.
  https://github.com/leogalambos/Radixor/blob/main/docs/python/performance.md
- S34 smhasher3 crate documentation. https://docs.rs/crate/smhasher3/latest
- S35 hashbrown PR 633 (rapidhash against foldhash) and foldhash PR 35.
  https://github.com/rust-lang/hashbrown/pull/633 , https://github.com/orlp/foldhash/pull/35
- S36 rust-lang/rust PR 127226 (SipHash benches). https://github.com/rust-lang/rust/pull/127226
- S37 Kocberber, Falsafi, Grot, "Asynchronous Memory Access Chaining", PVLDB 2015.
  http://www.vldb.org/pvldb/vol9/p252-kocberber.pdf
- S38 PostgreSQL commit 8492feb, "Allow parallel CREATE INDEX for GIN indexes".
  https://github.com/postgres/postgres/commit/8492feb98f6df3f0f03e84ed56f0d1cbb2ac514c
- S39 Vondra, "Parallel CREATE INDEX for GIN indexes", pgsql-hackers, 2024-05-02.
  https://www.postgresql.org/message-id/6ab4003f-a8b8-4d75-a67f-f25ad98582dc%40enterprisedb.com
- S40 depesz, "Waiting for PostgreSQL 18 - Allow parallel CREATE INDEX for GIN indexes".
  https://www.depesz.com/2025/03/11/waiting-for-postgresql-18-allow-parallel-create-index-for-gin-indexes/
- S41 PostgreSQL commit 8af2565, "Introduce a new smgr bulk loading facility".
  https://github.com/postgres/postgres/commit/8af256524893987a3e534c6578dd60edfb782a77
- S42 PostgreSQL `xloginsert.c`, `log_newpage_range`.
  https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xloginsert.c
- S43 PostgreSQL `tableam.c` parallel block allocation and commit 56788d2.
  https://doxygen.postgresql.org/tableam_8c.html , https://github.com/postgres/postgres/commit/56788d2
- S44 PostgreSQL `tableam.h` `table_index_build_range_scan`, `heapam_handler.c`.
  https://doxygen.postgresql.org/tableam_8h.html ,
  https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_handler.c
- S45 PostgreSQL documentation, CREATE INDEX. https://www.postgresql.org/docs/current/sql-createindex.html
- S46 PostgreSQL documentation, index access method API.
  https://www.postgresql.org/docs/current/index-api.html
- S47 PostgreSQL documentation, populating a database.
  https://www.postgresql.org/docs/current/populate.html
- S48 Paquier, "Different compression methods for FPI", pgsql-hackers, 2021-06-16.
  https://postgrespro.com/list/id/YMmlvyVyAFlxZ+/H@paquier.xyz
- S49 Callaghan, insert benchmark with `wal_compression`, 2022.
  https://mdcallag.github.io/reports/22_05_26_pgwalcomp.20m.nuc.etldirs/all.html
- S50 pg_textsearch PR 231. https://github.com/timescale/pg_textsearch/pull/231
- S51 pg_textsearch PR 244. https://github.com/timescale/pg_textsearch/pull/244
- S52 Tiger Data, "pg_textsearch 1.0".
  https://www.tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres
- S53 pg_textsearch `src/am/build_parallel.c`.
  https://github.com/timescale/pg_textsearch/blob/4f78c877/src/am/build_parallel.c
- S54 pg_textsearch 1.5.0 release notes. https://github.com/timescale/pg_textsearch/releases/tag/v1.5.0
- S55 Lucene PR 13190 and PR 13799 (intra-merge parallelism added, then disabled).
  https://github.com/apache/lucene/pull/13190 , https://github.com/apache/lucene/pull/13799
- S56 Singler, Sanders, Putze, "MCSTL: The Multi-Core Standard Template Library", Euro-Par 2007.
  https://dl.ifip.org/db/conf/europar/europar2007/SinglerSP07.pdf
- S57 SeekStorm, `NGRAM_SEARCH.md`. https://github.com/SeekStorm/SeekStorm/blob/main/NGRAM_SEARCH.md
- S58 SeekStorm, sharded index architecture.
  https://seekstorm.com/blog/SeekStorm-sharded-index-architecture/
- S59 Lucene `FreqProxTermsWriterPerField.java` (an older copy; the structure is unchanged in
  outline, not re-checked against main).
  https://gitlab.comp.anu.edu.au/tsujamin/lucene-solr/-/raw/0dbb54d7e200581dc8c1fa5f68db85baba617584/lucene/core/src/java/org/apache/lucene/index/FreqProxTermsWriterPerField.java
- S60 MS MARCO, TREC Deep Learning track datasets.
  https://microsoft.github.io/msmarco/TREC-Deep-Learning.html

Searched for and not found: a per-stage breakdown of TIN's or ParadeDB's build; TIN build times
under pinning or on Graviton4; the uncompressed size of the MS MARCO v2 passage text; any search
engine that prefetches term-table probes during inversion; any published exact UAX #29 scanner
built on 64-byte class masks.
