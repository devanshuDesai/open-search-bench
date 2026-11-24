# PlanetScale TIN teardown

Research date: 2026-11-20. Scope: everything public about PlanetScale's TIN full-text search
extension for Postgres, what it implies for our kernel (bitbm25: 64-row bitmap blocks, exact BM25,
hosted by Postgres and analytics engines), and what we would have to show to claim "faster and
smaller than TIN".

Confidence tags used on every claim:

- **[V] verified**: I read the primary source and it says this (PlanetScale blog/docs, PlanetScale's
  own open-source Lead code, ParadeDB's blog, AWS docs, files on this machine).
- **[L] likely**: secondary source (mostly the third-party clone Stannum, which probed hosted TIN
  with EXPLAIN and size measurements) or a strong inference of mine. Inferences are marked "(inference)".
- **[U] unverified**: could not confirm.

Method: 14 Exa searches, ~35 pages fetched and read. Two long third-party documents were not read
end to end: Stannum's `tin-shape.md` (2,653 lines: I read lines 1-884 in full, the excerpts at
1636-1665, 2190-2290, 2625-2653, and every line that mentions TIN; the remaining ~1,500 lines of
Stannum-internal optimisation logs were only grep-scanned) and Stannum's `benchmarks.md` (read the
first ~40K characters). Stannum's `tin-behavior-catalog.md` (579 lines) was read in full.

Licence hygiene: Lead and Stannum are AGPL-3.0. Our kernel is MIT/Apache-2.0. I read their docs and
two Lead source files for facts only; nothing here is copied code, and nothing from those
repositories should be pasted into the kernel. PlanetScale's Acceptable Use Policy also matters
(section 5).

---

## 1. Summary

TIN is a closed-source Rust (pgrx) Postgres index access method, GA on PlanetScale since
2026-09-16, by Eric Ridge (ZomboDB, pgrx) and Patrick Reynolds. Its one architectural bet is that
postings are Postgres ctids, stored as two-level bitmaps (a 256-bit mask over a group of 256 heap
pages, then a bitmap of up to 291 line pointers per page). Everything else follows from that: no
doc-id-to-ctid map, AND/OR/POPCNT on vector registers, intersection with the visibility map for
exact COUNT(*), heap-ordered output, and merges that move bitmaps without renumbering.

What actually makes it fast on its own benchmark is narrower than the marketing:

1. **Dense-term elision** (default): terms in 10% or more of documents are matched but not scored.
   On PlanetScale's own numbers this is worth 1.3x (phrase) to 2.8x (disjunction) over its exact
   mode on a stopword-heavy synthetic trace.
2. A **per-(term, page-group) score-bound directory** read before any payload, with term
   frequencies and lengths read only for candidates that survive (inferred from EXPLAIN areas).
3. **4-bit quantised term frequencies** ("production PagePack bucket boundaries", in PlanetScale's
   own Lead source). So even `tin.full_score` is not exact BM25.
4. AVX-512: x86 is 1.35-1.65x faster than Graviton4 at equal vCPU count (and on half the
   physical cores, if the 8 vCPUs were pinned as hyperthread pairs; PlanetScale does not say).

It is not small: 50.7 GB for an 85 GB corpus with positions (0.60x), about the same as ParadeDB
0.25. Build is its strongest number: 8m10s for 150M docs on 8 vCPU inside 32 GB.

Sober reading for us: our laptop numbers do not show we beat TIN. Scaled linearly to 150M docs they
land at or below TIN v1.0.6, before paying for SQL, MVCC and the buffer manager. The two structural
gaps are index size per posting (2.6-9x TIN's in the mid and high density bands) and OR cost linear
in block entries.

---

## 2. Findings

### 2.1 Timeline, people, availability

| Date | Event | Source | Tag |
|---|---|---|---|
| 2026-09-16 | TIN GA ("for all Postgres and Neki databases"), launch post, benchmarks on v1.0.2 | introducing-tin | V |
| 2026-09-17 | Lead released: AGPL extension with the same SQL surface, every scan is a full heap scan | introducing-lead, lead README | V |
| 2026-09-20 | Erratum: 3,762 queries used, not 1,719 | introducing-tin | V |
| 2026-09-22 | "Anatomy of a (Postgres) search engine" background post | anatomy post | V |
| 2026-09-30 | TIN 1.0.4: stemming, score tie-breaking | changelog tin-1-0-4 | V |
| 2026-10-01 | ParadeDB Part I (0.26.0-rc.2) | opening-a-closed-tin | V |
| 2026-10-08 | TIN v1.0.6 post: 2-3x faster, same index format | tin-v106 | V |
| 2026-10-13 | ParadeDB Part II: COUNT, filters, sorts | opening-a-closed-tin-part-2 | V |
| 2026-11-20 | No TIN release after v1.0.6 found in the changelog or blog; no ParadeDB Part III found | planetscale.com/changelog (search) | L |

- Authors: Eric Ridge (HN `zombodb`, GitHub `eeeebbbbrrrr`) and Patrick Reynolds (GitHub `piki`,
  HN `dukepiki`). [V: blog bylines, HN thread 49766611, Lead contributor list]
- Implementation language: Rust with pgrx (Lead builds with `cargo-pgrx 0.19.1`; the stemmer is the
  `rust_stemmers` crate; zombodb credits contributions "towards Postgres, LLVM, and pgrx"). [V for
  Lead and the stemmer crate; L for TIN proper]
- TIN runs only on PlanetScale (network-attached or Metal NVMe clusters). There is no self-hosted
  build. Lead supports Postgres 17 and 18. [V: get-started doc, lead README]
- Lead's README: "Every index scan returns all heap pages as candidates; Postgres rechecks... The
  index stores no search data." Lead on the 8.0 GB Wikipedia corpus takes "four minutes per query".
  [V]
- Lead's README mentions a private suite: "Developers with access to the TIN private source may
  also run the more comprehensive test suite" (`TIN_PRIVATE_REPO`). Lead shares the `tinql`,
  `tokenizer` and `boldi-vigna` crates and the scoring arithmetic with production. [V]
- Other corpora PlanetScale says it tested but published nothing for: Reddit comments 2.3 TB, a
  797 GB "pile" (papers, legal documents, books, Enron). [V]

### 2.2 Architecture and index layout

Stated by PlanetScale [V, introducing-tin]:

- **Document id = ctid** (48 bits: 32-bit heap block, 16-bit line pointer). No per-segment
  document numbering and no ordinal-to-ctid map.
- **Two-level bitmaps.** "TIN's page-level bitmaps (which pages contain a given term) have 256
  bits". Per page, an offset bitmap: a heap page holds at most 291 tuples, "pages often contain 32
  or fewer tuples" for text tables. "Every page-level bitmap fits into a single AVX2 register, and
  every offset-level bitmap fits into either one AVX-512 register or two AVX2 registers."
- **Bits per posting**: "high-frequency terms approach 1 bit per posting, medium-frequency terms
  settle around 7 bits per posting, and rare-frequency terms can approach 25 bits per posting.
  Terms that appear only once are not stored as bitmaps at all."
- **Segments.** At build, "n immutable segments, each containing postings for 1/n of the pages" of
  the heap. Changes go to mutable segments ("less efficient for searches"), which a background
  worker promotes to immutable segments, which are later merged in the background.
- **Merges without renumbering.** "many bitmaps from each old segment can be reused intact... TIN
  can simply transfer ownership of bitmaps stored on disk from the old segments to the new one."
- **Liveness bitmap** per segment, one bit per ctid, laid out like the postings. VACUUM clears
  bits. "Groups of pages with at least one cleared bit are marked", and only marked groups are
  ANDed with liveness at query time.
- **Storage** is a WAL-logged Postgres index relation with a free-page list; freed space is reused
  but never returned to the OS (anatomy post, limitations doc).
- **Positional data** is "usually stored separately from the postings lists so it can be loaded
  only when needed" (anatomy post, general statement). zombodb on HN: "lossless term positions".

Observed by a third party (Stannum's probes of hosted TIN 1.0.2-1.0.4) [L]:

- `EXPLAIN` attributes page touches to these areas: **Metadata, Term Map, Postings Footer,
  Postings Payload, Postings TF Tail, DL Sidecar, Positions, Liveness Bitmap**.
- A single-term count over 100K matches reads 9 pages and no payload (metadata, term map, one
  footer page, liveness): per-term counts live in the footer.
- A ranked single-term query touched 78 footer pages against 10 payload and 14 TF pages: fine
  grained score bounds are read before the payload. Stannum infers one footer entry per (term,
  256-page group), which "locates its group's container directly".
- TF is stored as 4-bit buckets; document lengths are exact in a "DL sidecar"; TIN also seems to
  keep a per-posting length code in the TF tail ("about 1.2 bytes a posting wherever tf varies,
  and no DL page read for short documents") and inline lengths for (term, group) lists of at most
  62 postings.
- Marginal index bytes per posting, positions and frequencies included, for synthetic one-occurrence
  terms: about 0.14 B at 100% df, 1.3 B at 10%, 2.8 B at 1%, 4.5 B at 0.1%, 7.4 B at 0.001%.
  2.9 bits per posting measured for a term in 80% of 1M synthetic documents. Sparse lists measure
  3-4 bytes a posting.
- Overall: about 8.3 bytes per (term, document) pair and 3.4 bytes per token on Wikipedia 100K;
  about 4.7 bytes per pair on 1M Stack Exchange rows.
- TIN "keeps nothing across executions" (no per-backend caches), "plans in about 0.55 ms over 39
  buffers and resolves its terms there".
- Undocumented functions seen on the live install: `tin.ql_parse`, `tin.segment_info`,
  `tin.merge`, `tin.fsm_rebuild`, `tin.promote`.
- "Serialized byte layout, container thresholds, the position codec, the block grain, the WAND
  variant: not published."

The internal name of the posting format appears to be **PagePack**: Lead's `tf_bucket.rs` says
"Quantizes a raw count using the production PagePack bucket boundaries." [V for the quote, L for
the interpretation]

### 2.3 Write path: updates, deletes, VACUUM, WAL, replication

All [V] from PlanetScale docs (indexes, operations, scoring, limitations, settings) unless tagged.

- **Mutable segment**: `max_mutable_segment_size` default 4 MiB (min 128 KiB); "Folding also
  happens every 16,384 documents." New rows are searchable immediately.
- **Maintenance**: `tin.index_maintenance_mode` = `background` (default), `foreground` (in the
  writing session) or `manual`. Workers come from `max_worker_processes`; "When the pool is
  exhausted, maintenance runs inline in the writing session".
- **Segment options**: `initial_segment_count` (default = available parallelism, 1..4096, fixed at
  build), `target_segment_count`, `max_merged_segment_size` default 2000 MB ("above which a segment
  is no longer merged with others"), `dead_percent_threshold` default 0.5 (segment rewritten when
  half its rows are dead).
- **Deletes and updates**: an update creates a new tuple version with a new ctid, so a new set of
  postings. The old entry stays until VACUUM marks it dead in the liveness bitmap. "Until then, a
  query that reaches the entry has to check the row in the heap".
- **COUNT(*) degradation between vacuums**: "TIN trusts those stored counts only where it knows of
  no dead entries and Postgres's visibility map marks every row visible... count performance
  degrades between vacuums and recovers after each one." Recommended per-table
  `autovacuum_vacuum_scale_factor = 0.01`, `autovacuum_vacuum_threshold = 1000`.
- **Statistics are not MVCC**: N, df and avgdl "include every document the index still stores";
  deleted rows count until VACUUM plus a segment rewrite, or REINDEX. "Scores are comparable
  within one query. They shift over time".
- **Elision uses immutable-segment statistics only** (Lead `bm25.rs`: "Uses immutable-only
  statistics and the production f64 comparison"). [V]
- **WAL**: "Changes to a TIN index are written to WAL under the same rule as built-in indexes."
  "The last phase of an index build writes the whole index to WAL" (an "end-of-build WAL pass");
  `wal_compression = lz4|zstd` is recommended for it.
- **Replication**: physical standbys need `hot_standby_feedback = on`; "Standby results are exact.
  Under heavy replay a query can be cancelled with SQLSTATE 40001... and should be retried."
- **Index never shrinks**: "grows to a high-water mark... REINDEX is the only way to shrink it."
  `CREATE INDEX CONCURRENTLY` and `REINDEX CONCURRENTLY` are supported. `tin.fsck(index,
  heapcheck)` is a read-only structural check.
- **VACUUM FULL** rewrites ctids, so an index that stores ctids must be rebuilt by it (anatomy
  post states the requirement; standard Postgres behaviour reindexes on VACUUM FULL). [L]
- **Partitioned tables**: per-partition statistics, so "ordering by score across partitions mixes
  scores from different subsets".
- **Prepared statements**: a generic plan cannot see the TINQL string; PlanetScale recommends
  `plan_cache_mode = force_custom_plan`.
- **Neki (sharded Postgres)**: TIN is GA there; nothing is published about cross-shard statistics
  or merging of ranked results. [U]

### 2.4 Memory and resources

- **Build**: parallel, "each worker prefers about 1 GB", budget = `maintenance_work_mem` split
  evenly; fewer or smaller workers give "a more fragmented" index that is slower until REINDEX.
  "plan on 1 GB for each core you want the build to use". [V, operations doc]
- **Build at 150M docs**: 8m10s inside a 32 GB container with `maintenance_work_mem = 24 GB`,
  8 vCPU. ParadeDB needed 64 GB, pg_textsearch 128 GB, GIN 64 GB. [V, launch post]. Note the
  public harness gives every container 64 GB for `create` by default (benchmarks/README.md). [V]
- **Query**: `work_mem` is used "for deduplicating and sorting row identifiers when a query
  combines several predicates... Larger sets spill to disk." `shared_buffers`: "Size it to hold the
  part of the index your queries touch." `effective_io_concurrency > 0` enables readahead hints.
  [V]
- **Parallel query**: "one parallel worker per segment", capped by the usual Postgres settings. [V]
- **Logical I/O per query** at 150M docs (v1.0.6): 21-31 MB default, 34-106 MB full scoring. At
  8 KiB per page that is 2,688 / 3,968 / 3,584 buffer accesses per conjunction, disjunction and
  phrase in default mode (the same conversion Stannum quotes as "TIN's 2,688, 3,968 and 3,584").
  [V for MB/query; the page counts are arithmetic]
- "MB/query" is `(idx_blks_read + idx_blks_hit) x block size / completed queries` from
  `pg_statio_user_indexes`: logical accesses including shared-buffer hits, not disk reads. [L:
  pg_textsearch issue #497 and Stannum both describe the formula from the harness]

### 2.5 Algorithmic tricks

**Dense-term elision** [V: scoring doc, tin-v106, Lead bm25.rs]

- `tin.score(ctid, dense_ratio => 0.10)`: "A term whose document frequency reaches dense_ratio x N
  ... is dense, and dense terms are left out of the BM25 sum unless the query boosts them
  explicitly (^1.0 counts)." Matching, counting and phrases are unaffected.
- "A matching row that contains no scored term returns exactly 0.0." "On a table of only a few
  rows, every term is dense, and every score is 0.0."
- A value above 1 disables elision; `tin.full_score` scores every term and ignores
  `score_stop_words`.
- Boundary artefact: the f32 0.1 widened to f64 is 0.10000000149, so a term at exactly 10% is kept
  (Lead test: `!ratio.elides(false, 10, 100)`, `ratio.elides(false, 11, 100)`).
- Consequence (inference): a query whose terms are all dense returns the first k matches in ctid
  order at score 0, which is nearly free. PlanetScale's trace is sampled runs of consecutive
  corpus words ("is it", "to a", "is to" per ParadeDB), and post bodies keep their embedded HTML
  (SOURCES.md), so such queries are common.
- Measured value of elision on PlanetScale's own v1.0.6 numbers (x86): conjunction 842 vs 501 QPS
  (1.68x), disjunction 236 vs 85 (2.78x), phrase 514 vs 386 (1.33x), mixed 413 vs 180 (2.29x).
- Measured cost in answers (ParadeDB, TIN default vs TIN with dense_ratio=2): 47.8% of queries
  return at least one result outside the "true" top 10 (conjunction 39.9%, disjunction 88.2%,
  phrase 13.8%); 6.4% of queries share no result with it.

**SIMD** [V unless tagged]

- AND/OR on 256-bit page masks and up to 512-bit offset masks, POPCNT for counts. "Expensive loops
  and branch instructions are largely avoidable."
- "x86-64 CPUs are significantly faster for text-search workloads, most likely because AVX-512 has
  wider vector registers and larger SIMD issue width than Neoverse V2." "consider an x86-64
  instance with AVX-512 support if text search is a large part of your workload."
- v1.0.2 was faster on ARM than x86 in the pinned rerun (135 vs 110 QPS mixed); v1.0.6 is 1.56x
  faster on x86 (413 vs 265). The v1.0.6 gain is 3.75x on x86 and 1.96x on ARM, so a large part of
  it is x86-specific (inference). [V for the numbers]

**Top-k pruning** [V for the statements, L for the mechanism]

- "In the GA version of TIN, that first query used a block-max algorithm". The docs call it "the
  bounded top-k scan". v1.0.6 extended it to `ORDER BY score DESC, other_keys`.
- A volatile key, `FETCH ... WITH TIES` or a non-constant `LIMIT` falls back to Postgres' Sort.
- `tin.max_score(ctid)` returns the best score over visible matches, constant for the scan.
- Debug settings reveal two drivers for multi-index queries: `sparse` ("drive from the rarest
  required term") and `stripe` ("evaluate by block range"); a `fused` vs `factored` choice for
  several TIN indexes; and `topk` vs `exhaustive`.
- MB/query fell from 64 to 27 (default) and from 128 to 59 (full) between v1.0.2 and v1.0.6 with
  "the index format did not change". So the format already held the bounds; v1.0.6 uses them
  better and reads less (inference).
- Mechanism as Stannum reconstructs it [L]: per-(term, group) bounds in the footer; candidate
  bounded by group, then by its TF bucket, then by length; "TIN reads a term's TF only for a
  candidate that still needs it"; one shared document length bounds all terms of a candidate.

**Phrase, proximity, spans** [V for Lead and docs, L for TIN internals]

- "Every TINQL expression produces spans (position ranges)." Positions are 0-based token positions.
- Evaluator: Boldi-Vigna minimal-interval semantics (the `boldi-vigna` crate, citing Boldi and
  Vigna, SPIRE 2006 and TCS 2016). Operators: Ordered, Unordered, Or, MaxGaps, MaxWidth,
  WithinPositions, Containing/ContainedBy and negations, Overlapping/NonOverlapping, Before/After.
- "Exact term-only phrases compile to a specialized fast path instead of paying the full generic
  minimal-interval evaluator on every document."
- Execution order (Lead README, describing the shared workspace): "document-level candidate
  selection first, then decodes positions only for surviving documents and runs SpanSolver".
- Scoring of a phrase is the sum of BM25 of its terms, not a phrase-frequency score:
  `tin.score_inspect` returns terms, and a single-word phrase scores bit-identically to the term
  (Stannum catalog P12, S12). [L] This differs from Lucene/Tantivy phrase scoring.
- With per-term scoring, positions need checking only for candidates that would enter the top k.
  Stannum: "A phrase reads positions only for a candidate that would enter the top k". [L]

**COUNT(*)** [V]

- Planned as a custom scan (`tin.debug_disable_count_pushdown`), can run in parallel.
- "TIN's index metadata stores each term's exact posting counts. If the page-level bitmaps for two
  words have no bits in common, the count of their disjunction is just the sum of those exact
  posting counts."
- Visibility: page-level bitmaps are intersected with the Postgres visibility map; "Only ctids on
  not-all-visible pages need to be checked against the heap."
- "index-answerable negative expressions (find all docs that don't contain a word)" (zombodb, HN).

**Mixed predicates** [V]

- A selective btree condition "narrows the text search rather than filtering its results
  afterwards" (index probe, `tin.debug_disable_index_probe`), with an "adaptive verifier"
  (`tin.debug_force_conjunction_mode = generic|pushdown|noadaptive`).
- A filter on an unindexed column is checked per candidate.
- Cost model: "measures the work of each candidate plan in physical units and prices them with"
  `seq_page_cost`, `random_page_cost`, `cpu_tuple_cost`, etc.

### 2.6 Scoring semantics (what "BM25" means in TIN)

From Lead's `postgres/src/bm25.rs` and `tf_bucket.rs`, which call themselves "production-compatible"
[V]; Stannum reports bit-for-bit agreement between this arithmetic and hosted TIN [L].

- idf = ln(1 + (N - df + 0.5) / (df + 0.5)), floored at 0, computed in f64 then cast to f32.
- score = idf x boost x tf x (k1 + 1) / (tf + k1(1 - b) + (k1 b / avgdl) x dl), in f32 with a fixed
  operation order; terms summed left to right in lexical order.
- **tf is not the raw count.** It is the representative of one of 16 buckets:
  `[1, 2, 3, 5, 10, 20, 41, 85, 177, 371, 777, 1626, 3405, 7132, 14938, 31288]`. Ranges: 1, 2,
  3-4, 5-9, 10-19, 20-40, 41-84, ... So tf 3 and 4 score the same, as do 5 through 9.
  At k1 = 1.2, b = 0.75, dl = avgdl, tf 9 scored as 5 loses about 8.6% of that term's score
  (5/6.2 vs 9/10.2), tf 4 scored as 3 loses 7.1% (my arithmetic).
- Document length is the exact analysed token count (u32 in the scorer).
- Documents with no tokens are not counted in N or avgdl; NULLs are never indexed. [L]
- Defaults k1 = 1.2, b = 0.75; per-index reloptions read at query time, per-query overrides.
- Multiple `==>` predicates on different columns: scores are summed across columns. [V docs]

So TIN has three levels of "not exact BM25": default elision, statistics that include dead rows
and (for elision) only immutable segments, and 4-bit tf buckets that apply even to `full_score`.
ParadeDB's "true top 10" baseline (TIN with dense_ratio=2) is itself tf-bucketed.

### 2.7 SQL surface and feature list

All [V] from the docs.

**DDL**: `CREATE INDEX ... USING tin (text_or_citext_column_or_expression) WITH (...)`. One text
source per index; multi-column indexes are not supported. Partial and expression indexes work.
Database encoding must be UTF8 or SQL_ASCII.

**Index options**

| Group | Option | Default | Notes |
|---|---|---|---|
| Scoring | `k1` | 1.2 | [0, 10000], read at query time |
| | `b` | 0.75 | [0, 1] |
| | `score_stop_words` | unset | comma-separated analysed terms left out of `tin.score` only |
| Tokenization | `tokenizer` | `unicode` | or `whitespace` |
| | `case_folding` | `fold` | or `preserve` |
| | `accent_folding` | `fold` | or `preserve` |
| | `stemmer` | unset | Snowball code; requires case folding; 18 languages (ar da nl en fi fr de el hu it no pt ro ru es sv ta tr). The v1.0.6 blog lists Armenian where the docs list Finnish; `rust_stemmers` has Finnish |
| | `long_tokens` | `split` | or `truncate`, `discard` |
| | `max_token_bytes` | 256 | [4, 2692] |
| | `graphemes` | `emoji` | or `retain`, `discard` |
| | `position_gaps` | `preserve` | or `collapse` |
| Segments | `initial_segment_count` | available parallelism | [1, 4096] |
| | `target_segment_count` | = initial | |
| | `max_mutable_segment_size` | 4 MiB | also folds every 16,384 documents |
| | `max_merged_segment_size` | 2000 MB | |
| | `dead_percent_threshold` | 0.5 | |

**Operator**: `text ==> text` (TINQL string, may be a parameter or an outer column), and
`==> ANY (array)`. Works without an index as a plain filter (zombodb, HN).

**TINQL** (keywords upper case; juxtaposition is AND)

| Area | Syntax |
|---|---|
| Terms | bare term; `*` match-all; `*`/`?` wildcards anywhere (`appl*`, `p?ach`, `*house`); `term~N` fuzzy (Levenshtein, first character locked, transposition = 2 edits), `term~P:N` with prefix length; `A TO B`, `* TO B`, `A TO *` dictionary ranges; `MATCHES regex` (anchored, not folded); `CONTAINS term`; `expr^N` boost in [0, 10000] |
| Phrases | `"a b c"`; `"a _ c"` one-word gap; `"a [b c] d"` per-position alternatives; `"a b"~N` slop |
| Boolean | `AND`, `OR`, `AND NOT`; `NOT` never stands alone |
| Alternatives | `[a b c]`; `AT LEAST N OF [..]`; `AT LEAST N% OF [..]`; `ALL OF [..]` |
| Proximity | `A THEN/N B` ordered; `A NEAR/N B`; `(..) WITHIN N` span width |
| Span relations | `ENCLOSES`, `NOT ENCLOSES`, `ENCLOSED BY`, `NOT ENCLOSED BY`, `OVERLAPPING`, `NOT OVERLAPPING`, `BEFORE`, `AFTER` |
| Positional | `IN FIRST N WORDS`, `IN FIRST N%`, `IN LAST N WORDS`, `IN LAST N%`, `IN MIDDLE N%`, `IN WORDS X TO Y` |
| Precedence | OR < AND < AND NOT < positional < relations < proximity < WITHIN < boost < primary |

Stemming applies to plain terms and phrases; wildcard, fuzzy and range literals search stored stems.

**Functions** (schema `tin`): `score(ctid, dense_ratio, k1, b, term_add, term_replace)`,
`full_score(ctid [, k1, b])`, `max_score(ctid)`, `score_inspect(index, query, ...)`,
`highlight(text, begin_tag, end_tag, query)` with `$QUERY_PART` / `$QUERY_LABEL` placeholders,
`highlight_ansi(text, wrap_to, query)`, `tokenize(text, ...)`, `maybe_quote(text)`,
`fsck(index, heapcheck)`.

**SQL shapes the planner handles**: ranked top-k with extra sort keys; count pushdown; several
TIN-indexed columns under AND or OR with summed scores; btree probe for point and range
predicates; OR with a btree predicate (deduplicated union); joins with a score per side; LATERAL
top-k per outer row; highlight in `RETURNING`, CTEs and `MERGE`.

**Settings**: `tin.enable_custom_scan`, `tin.index_maintenance_mode`, `tin.build_io_concurrency`,
`tin.rss_baseline`, `tin.maintenance_jobs_per_db`, `tin.track_page_reuse_stats`, and eight
`tin.debug_*` plan-forcing settings (listed in 2.5).

**What TIN does not have** (as of v1.0.6)

- No multi-column or JSON-path index, no columnar or fast fields, no facets or aggregations, no
  sort-by-field top-k inside the index, no numeric or date range inside the index. Filters and
  sorts on other columns rely on btrees or per-candidate checks. [V: docs; ParadeDB Part II]
- No CJK word segmentation or dictionary tokenizers; UAX #29 gives one token per Han ideograph. [L]
- No index-time stop words (by design), no synonyms, no n-gram tokenizer documented. [V]
- No vector search; hybrid search is two queries combined in the application. [V]
- No Damerau transpositions in fuzzy; expansions beyond the dictionary are not documented. [V/L]

### 2.8 Benchmark protocol (what must be matched)

From PlanetScale's public fork `planetscale/paradedb-benchmarker`, branch `datasets`
(SOURCES.md, benchmarks/README.md) [V]:

- **Stack Exchange corpus**: "a seeded random sample of 150,000,000 nonempty post and comment
  bodies" from the 2026-06-30 dump (362 sites). "Embedded HTML in post bodies remains part of the
  text." CSV with `id,body`, 84,521,226,768 bytes, shipped as fifteen 2 GB Git LFS gzip parts
  (28.1 GB). Mean 563 bytes per document (my arithmetic).
- **Queries**: 1,254 "sampled runs of consecutive words from the body CSV", at most 15 terms, each
  run as conjunction, disjunction and phrase (3,762 forms). No stemming or stop-word filtering.
- **Wikipedia corpus**: the Search Benchmark Game corpus (Tantivy's), 5,032,104 documents,
  lowercased, non-letters replaced by spaces, 8,093,810,896 bytes; 302 queries from the upstream
  `queries.txt`.
- **Harness**: k6 extension, `VUS=8` closed-loop clients, `TOP_K=10`, `PREWARM=10s` after a
  pg_prewarm of the search index, `DURATION` default 60 s (examples use 10 m), `mixed` runs the
  three styles with equal frequency, fixed shuffle seed.
- **Container**: Docker `CPUS=8` (a CPU limit, not pinning, by default), 64 GB for `create` and
  32 GB for `run`, `shared_buffers=24GB`, `maintenance_work_mem=24GB`,
  `max_parallel_maintenance_workers=8`, `max_parallel_workers=8`,
  `max_parallel_workers_per_gather=2`, `/dev/shm` 16 GB. Postgres 18.6. Benchmarker on the same host.
- **Updates**: one updater VU paced at `UPDATES_PER_SECOND`; "Each updater appends one space to a
  randomly selected document's body". The body is the indexed column, so these are non-HOT updates
  with unchanged terms (inference).
- **v1.0.6 protocol changes** (tin-v106): container memory 64 GB at run time, "we now use CPU
  pinning in the target container". Which CPUs is not stated.
- **Hardware** (AWS docs) [V]: i7i.8xlarge = 32 vCPU = 16 Emerald Rapids cores x 2 threads
  (Xeon 8559C, 3.2 GHz all-core turbo), 256 GiB, 2 x 3,750 GB NVMe. i8g.8xlarge = 32 vCPU = 32
  Graviton4 cores, no SMT, 256 GiB, same NVMe. So "8 pinned vCPUs" is 4 cores on x86 if siblings
  are pinned and 8 cores on Graviton4. PlanetScale's M-640 Metal size is 8 vCPU / 64 GB. [V]
- The TIN backend itself is not in the public fork (backends present: elasticsearch, paradedb,
  pg_textsearch, postgres), so TIN's exact index DDL in the benchmark is not public. [V for the
  directory listing]

### 2.9 Every published performance number

**A. Launch post, TIN v1.0.2** [V]. i7i.8xlarge, container 8 vCPU / 32 GB, shared_buffers 24 GB,
Postgres 18.6, 150M Stack Exchange docs (85 GB), top 10. Competitors: ParadeDB v0.25.2,
pg_textsearch v1.4.0, Postgres 18.6 GIN.

| Index build | Time | Size | RAM needed |
|---|---:|---:|---:|
| TIN | 8m10s | 50.7 GB | 32 GB |
| ParadeDB | 19m20s | 52.1 GB | 64 GB |
| pg_textsearch | 26m49s | 41.5 GB | 128 GB |
| Postgres GIN | 2h09m04s | 28.0 GB | 64 GB |

| Workload | Engine | QPS | p99 | MB/query | Updates in 10 min |
|---|---|---:|---:|---:|---:|
| Mixed top-10 | TIN read-only | 199 | 256 ms | 65 | |
| | TIN with updates | 172 | 284 ms | 88 | 271,398 |
| | ParadeDB read-only | 7.9 | 6,765 ms | 582 | |
| | ParadeDB with updates | 6.0 | 7,990 ms | 591 | 193,487 |
| Conjunction + phrase top-10 | TIN | 242 | 212 ms | 73 | |
| | ParadeDB | 24 | 1,279 ms | 668 | |
| | GIN | 0.4 | 288,066 ms | 595 | |
| Disjunction top-10 | TIN read-only | 148 | 324 ms | 48 | |
| | TIN with updates | 125 | 354 ms | 77 | 270,279 |
| | ParadeDB read-only | 17 | 2,385 ms | 303 | |
| | ParadeDB with updates | 2.2 | 12,634 ms | 394 | 185,584 |
| | pg_textsearch read-only | 3.5 | 8,646 ms | 11,639 | |
| | pg_textsearch with updates | 3.5 | 8,409 ms | 11,656 | 735 |
| Mixed COUNT(*) | TIN | 179 | 438 ms | 97 | |
| | ParadeDB | 10 | 2,704 ms | 544 | |
| Disjunction COUNT(*), Wikipedia 8.0 GB | TIN | 10,260 | 2 ms | 1.7 | |
| | ParadeDB | 291 | 95 ms | 22 | |
| | GIN | 1.4 | 30,292 ms | 2.5 | |

Update target was 1,000 per second; TIN completed about 450 per second (270,279 / 600 s).

**B. v1.0.6 post** [V]. Same corpus and trace, container 8 pinned vCPU / 64 GB, shared_buffers
24 GB, ParadeDB 0.26.0 final with `|||`, `&&&`, `###`. Cells are QPS / p99 / MB per query.

| Top-10 workload | Engine | x86-64 (i7i) | ARM64 (i8g) |
|---|---|---|---|
| Conjunction | TIN | 842 / 57 ms / 21 | 594 / 94 ms / 21 |
| | TIN_FULL | 501 / 117 ms / 34 | 336 / 195 ms / 34 |
| | ParadeDB | 169 / 253 ms / 44 | 142 / 278 ms / 43 |
| Disjunction | TIN | 236 / 132 ms / 31 | 143 / 243 ms / 31 |
| | TIN_FULL | 85 / 331 ms / 106 | 58 / 548 ms / 106 |
| | ParadeDB | 65 / 532 ms / 128 | 45 / 684 ms / 126 |
| Phrase | TIN | 514 / 120 ms / 28 | 381 / 202 ms / 28 |
| | TIN_FULL | 386 / 157 ms / 37 | 284 / 246 ms / 37 |
| | ParadeDB | 166 / 327 ms / 73 | 122 / 415 ms / 72 |
| Mixed | TIN | 413 / 119 ms / 27 | 265 / 218 ms / 27 |
| | TIN_FULL | 180 / 275 ms / 59 | 125 / 444 ms / 59 |
| | TIN v1.0.2 | 110 / 643 ms / 64 | 135 / 435 ms / 63 |
| | TIN_FULL v1.0.2 | 36 / 2,150 ms / 128 | 44 / 1,743 ms / 130 |
| | ParadeDB | 98 / 442 ms / 81 | 79 / 548 ms / 80 |

ParadeDB 0.26.0's index grew from 52.1 GB to 67.3 GB (+29%). TIN's format "did not change or
grow". No COUNT, update or build numbers were republished for v1.0.6.

**C. ParadeDB Part I, 2026-10-01** [V]. TIN (v1.0.2 era) on PlanetScale "8 CPU / 32 GB / NVMe",
driven remotely; ParadeDB 0.26.0-rc.2 in Docker on the same EC2 family; 150M docs, 8 clients,
5-minute runs. TIN run with `dense_ratio=2` unless stated.

| Workload | ParadeDB QPS (p50 / p99 ms) | TIN QPS (p50 / p99 ms) |
|---|---|---|
| Mixed | 81.9 (65.5 / 465.6) | 33 (67.2 / 2,271.6) |
| Conjunction | 133.3 (32.3 / 280) | 121.2 (31.3 / 574.6) |
| Disjunction | 49 (126.5 / 595.4) | 14.1 (302.5 / 3,157.1) |
| Phrase | 115.3 (50.1 / 369.3) | 117.4 (31.7 / 690.3) |
| Mixed, ParadeDB with stopwords | 161.9 (29.7 / 264.9) | |
| Mixed, TIN dense_ratio=0.1 | | 114.4 (36.6 / 515) |
| Mixed, TIN dense_ratio=2 | | 35.5 (52 / 2,290.3) |

Hacker News 28.7M documents, 8 clients (TIN penalised by network round trips at this latency):

| Query | ParadeDB QPS | TIN QPS |
|---|---:|---:|
| Top 10, 1 term | 4,939 | 1,143 |
| Top 10, 2 terms AND / OR | 2,197 / 927 | 716 / 667 |
| Top 10, 10 terms AND / OR | 2,208 / 345 | 665 / 146 |
| Top 100, 1 term | 3,181 | 547 |
| Top 100, 2 terms AND / OR | 1,725 / 777 | 479 / 398 |
| Top 100, 10 terms AND / OR | 2,219 / 289 | 1,984 / 104 |

ParadeDB's fixes: fieldnorms stored per posting list (fieldnorm page accesses 1,513, 83% of the
query's, down to 30; HN index +9%), and MAXSCORE for disjunctions of at least three terms with
dense postings (p50 about 6x, p95 about 8x lower on a 10-term query).

**D. ParadeDB Part II, 2026-10-13** [V]. TIN 1.0.4 on a PlanetScale M-640 Intel; ParadeDB `main`
(commit a637cbe) in an 8-CPU container on i7i.8xlarge; server-side PL/pgSQL harness, 8 clients.

| Workload | ParadeDB QPS | TIN QPS |
|---|---:|---:|
| Wikipedia COUNT mixed | 5,353 | 2,646 |
| Wikipedia COUNT disjunction | 6,731 | 5,081 |
| Wikipedia COUNT conjunction | 7,969 | 4,371 |
| Wikipedia COUNT phrase | 3,251 | 1,436 |
| Wikipedia COUNT, client-observed (k6) | 4,469 | 2,028 |
| HN count, term AND score > 10 | 777 | 78 |
| HN top-10 BM25, term AND score > 10 | 820 | 71 |
| HN top-10 newest containing term | 378 | 17 |

ParadeDB's fixes: segments partitioned by ctid range (visibility page accesses 1,382 to 30), an
inverted map from heap page to first DocId (buffer accesses 7,500 to under 400 after 1,000
updates), bitmap postings for terms above 10% df (p99 halved).

**E. Stannum, an AGPL clone "evolving toward TIN"** [L: third-party self-report]

| Protocol | Workload | QPS | Latency |
|---|---|---:|---|
| Launch protocol, i7i.8xlarge, 32 GB | mixed | 269.9 | p50 15 ms, p99 172 ms |
| | conjunction + phrase | 437.9 | p99 91 ms |
| | disjunction with updates | 127.6 | 254,224 updates in 600 s |
| v1.0.6 protocol, i7i | `full_score` disjunction | 55 | (TIN_FULL: 85) |

Index 35 GiB in its ctid format (47 GB in its earlier ordinal format; TIN 50.7 GB). Build about
2 h 29 min locally. Conformance against recorded TIN 1.0.4 answers: 219 pass, 13 differ in error
wording, 10 gaps, 0 fail.

**F. Other** [V]: Lead takes four minutes per Wikipedia query; "War and Peace... in 170ms".
pg_textsearch issue #497 could not reproduce 3.5 QPS on a 500K-document fixture (1,638 QPS at
512 MiB, 620 QPS at 48 MiB), and says so does not refute the full-scale result.

### 2.10 Derived numbers and cross-checks (my arithmetic on the above)

- **Index to corpus ratio**: TIN 0.60, ParadeDB 0.25 0.61, ParadeDB 0.26 0.79, pg_textsearch 0.49
  (no positions), GIN 0.33.
- **Build throughput**: 85 GB in 490 s = 173 MB/s = 306K docs/s on 8 vCPU, about 22 MB/s per vCPU,
  including the heap scan and the WAL pass.
- **vCPU time per query**, v1.0.6 x86, 8 busy vCPUs: conjunction 9.5 ms, phrase 15.6 ms,
  disjunction 33.9 ms; full scoring 16.0, 20.7 and 94.1 ms.
- **The launch number and the rerun disagree, and pinning explains it** (inference): v1.0.2 mixed
  was 199 QPS at launch (CPU limit of 8, unpinned, on a 32-vCPU host) and 110 QPS in the v1.0.6
  post (8 pinned vCPUs) with identical MB/query (65 vs 64). Unpinned, 8 runnable backends can sit
  on 8 different cores; pinned to sibling pairs they share 4.
- **ParadeDB's independent measurement agrees with the pinned figure**: TIN v1.0.2 at 114.4 QPS
  default and 35.5 full (ParadeDB, on PlanetScale) vs 110 and 36 (PlanetScale's rerun). So 110 /
  36 QPS is the trustworthy v1.0.2 figure for 8 vCPU.
- **PlanetScale measures ParadeDB 0.26 higher than ParadeDB does**: 98 / 169 / 65 / 166 vs 81.9 /
  133.3 / 49 / 115.3 (final vs rc.2, 64 GB vs 32 GB, local vs remote client). Useful as a
  calibration band: plus or minus 20-40% between two competent teams on "the same" setup.
- **The v1.0.6 protocol is not out-of-core**: a 50.7 GB index in a 64 GB container fits in shared
  buffers (24 GB) plus the OS page cache, after a pg_prewarm. The 32 GB launch protocol was
  genuinely larger than memory. PlanetScale itself calls v1.0.6's setup "basically a best-case
  scenario".
- **x86 vs ARM per core**: if x86 was pinned to 4 cores, conjunctions run at 210 QPS per x86 core
  vs 74 per Graviton4 core (2.8x); if pinned to 8 distinct cores, 105 vs 74 (1.4x).
- **Postings at 150M**: Stannum counts 6.8 billion (term, document) pairs, so TIN is about 7.5
  bytes per pair with positions, and about 45 distinct terms per document. [L]
- **TIN's size does not scale consistently between the two probes** (inference): 4.7 bytes per
  pair measured on a fresh 1M-row build would predict about 32 GB at 150M, not 50.7 GB. Either
  the small probe is unrepresentative, or the 150M relation carries slack (the docs say the
  relation "grows to a high-water mark" and that under-budgeted build workers write "a more
  fragmented" index). The published 50.7 GB is `pg_relation_size`, which is the number users pay
  for; TIN's live data may be smaller. [L]
- **Buffer-manager tax**: Stannum measures, for its own pin path on x86, about 1,400 cycles of
  bookkeeping plus about 600 of cache misses per pin. If TIN pays similar, 2,688 pins is about
  5.4 million cycles, 18% of a 9.5 ms conjunction at 3.2 GHz; 3,968 pins is about 7% of a
  33.9 ms disjunction. [L]

### 2.11 Criticisms raised by others

| # | Criticism | Who | Tag |
|---|---|---|---|
| 1 | Closed source, PlanetScale-only; "full-text search for our hosted version of Postgres"; proprietary fragmentation of Postgres; no bare metal | HN: noir_lord, znpy, franckpachot, pqdbr, rickette | V |
| 2 | Vendor benchmark that nobody can rerun; Lead is "a correctness shim" | Phil Eaton (The Consensus), Christophe Pettus, Gregory Burd | V |
| 3 | Default scoring is not BM25: dense-term elision changes 47.8% of top-10 lists, 88.2% for disjunctions | ParadeDB Part I | V |
| 4 | The query trace is unrealistic ("is it", "to a") and is exactly where elision wins | ParadeDB Part I | V |
| 5 | ParadeDB was misconfigured: unqualified `@@@` queries searched two fields (`id` and `body`) | ParadeDB Part I | V |
| 6 | ctid is not a universally better id: worse compression than dense u32, and no direct link to columnar storage; "they'll have to pay the same translation cost in the reverse direction" | ParadeDB Part I | V |
| 7 | Text-only, one column per index: filtered and sorted queries are 10-22x slower than ParadeDB | ParadeDB Part II; mkleczek (HN) | V |
| 8 | "MB/query" counts logical buffer accesses, hits included, not bytes read | tjgreen42, pg_textsearch #497 | V |
| 9 | pg_textsearch's 3.5 QPS could not be reproduced at small scale | pg_textsearch #497 | V |
| 10 | No CJK segmentation, no stemming at launch, English-centric | Doohickey-d, scottsiu (HN) | V |
| 11 | No Elasticsearch in the comparison | rnify.org | V |
| 12 | Suspicion that the new Postgres FTS engines are "vibe coded"; PlanetScale says the blog is human-written. Lead's public contributor list includes `claude[bot]` (4 commits) | andrenotgiant, tannhaeuser, philippemnoel, dukepiki (HN); GitHub | V |
| 13 | Results are strongly hardware-dependent (PlanetScale's own caveat) | tin-v106 | V |
| 14 | Operational: index never shrinks, statistics include dead rows, generic-plan trap, replica cancellations, per-partition statistics | PlanetScale docs | V |
| 15 | TIN 1.0.3 "crashed the server" at 10,000-term queries and 5,000 nesting levels | Stannum catalog B12 | L |
| 16 | tf is quantised to 16 buckets, so `full_score` is not exact either | Not raised publicly that I could find; it is in Lead's source | V |
| 17 | "What does tin.score do for a query where every term is over the 10% line?" (all scores 0, order arbitrary) | @shahidcodes on X; answered by the scoring doc | V |
| 18 | Name collision with PostGIS TIN | immmmmm (HN) | V |

### 2.12 What an open clone achieved (Stannum), and why it matters to us

[L throughout: third-party self-report, not reproduced.]

- Stannum started with ordinal document ids (ADRs 0003/0004) and **switched to ctid-addressed
  postings in "TIN's shape"** (ADR 0005). Stated reasons: merges renumber every input under
  ordinals; external TID sets (a btree result, the visibility map) must be mapped into ordinals;
  and it lets page touches be compared with TIN area by area.
- Its earlier naive ctid formats "stored one six-byte TID per match and reached 246.5 GB at 150
  million" rows (the total includes more than the TIDs). The lesson is theirs, but it applies to
  any layout that spends whole bytes of address per posting, as our 6-byte singles do.
- Its format choices: 256-page groups with per-page widths (slots = sum of line-pointer counts);
  per group a container that is a bitmap grid, an Elias-Fano list, a paged two-level bitmap or a
  u16 array, whichever is smallest (grids forced for groups at least 1/64 full in terms of at
  least 4,096 postings, because counts and sieves fold grids word by word); per-(term, group)
  "impact frontier" bounds (the non-dominated (tf bucket, shortest length) pairs, 2.4 on average);
  a TF tail packed at 0, 1, 2 or 4 bits per group (2.3 bits per posting on average, 71% of
  postings have tf 1); a DL sidecar of exact lengths bit-packed per 256 documents (8.3 bits per
  document) plus 2-bit length classes; positions bit-packed per block of 32 entries (2.3-2.7 bytes
  per posting, 49-55% of the index).
- "The paged container is TIN's two-level bitmap proper; on this corpus it is almost never the
  smallest (402 of 331,137 group containers), because pages hold few rows and a term rarely has
  two on one page." The Stack Exchange heap averages 17.9-20.5 rows per page.
- A fixed grid costs 1.5-1.6 slots per document on that heap until widths are stored per page.
- Laptop to cloud: "the host [i7i.8xlarge] ran the mixed workload at 0.81 and 0.75 of the same
  build's local figure" on an Apple Silicon laptop. On the i7i each hyperthread retires 1.45-1.68
  instructions per cycle where an M4 Max core retires 3.7-4.1; SMT adds only 10-20%.
- Build-level findings: PGO cuts cycles 3-8%; an x86-64-v4 build adds about 2-3%; BOLT adds
  nothing beyond PGO; no huge pages in the containers costs 2.6-3.9% of cycles in page walks.
- Its correctness regime is the bar for "not slop": every pruned top-10 is compared bit for bit
  with exhaustive scoring in the same run, a 47-shape differential oracle runs against Lead on
  every push over five mutation states, and a 258-case conformance suite replays TIN's recorded
  answers.

### 2.13 Local code and measurement facts

- Tantivy quantises field lengths to one byte: `FIELD_NORMS_TABLE` is exact up to 40, then steps
  (42, 44, ...). File: `/Volumes/ExternalData/repos/_ext/tantivy/src/fieldnorm/code.rs`. [V]
- Tantivy postings blocks are 128 documents (`COMPRESSION_BLOCK_SIZE = BitPacker4x::BLOCK_LEN`).
  File: `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/compression/mod.rs`. [V]
- ParadeDB 0.26.0 changelog confirms `pnorms=true` ("roughly one byte per distinct term in each
  document"), `partition_by`, and MAXSCORE alongside block-max WAND. Files:
  `/Volumes/ExternalData/repos/_ext/paradedb/docs/project/changelog/0.26.0.mdx`,
  `/Volumes/ExternalData/repos/_ext/paradedb/docs/reference/indexing/faster-bm25-queries.mdx`. [V]
- Our harness already indexes ParadeDB with the post-TIN options
  (`pnorms=true`, `target_segment_count=8`, `partition_by='ctid'`), image tag `latest`. File:
  `bench/engines/postgres.py` line 65. [V]
- Our kernel's posting cost, from the struct layout in
  `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` lines 238-262 [V]: a single is `s_rows` u32 +
  `s_tfs` u8 + `s_ub` u8 = 6 bytes; a multi is `m_blocks` u32 + `m_masks` u64 + `m_tf_off` u32 +
  `m_ub` u8 = 17 bytes plus one `m_tfs` byte per row; per row `dl` u32 + `ids` u64 = 12 bytes; per
  term four `usize` offsets (32 bytes) plus the term bytes.
- Our latest results (`/Volumes/ExternalData/repos/open-search-bench/results/`) [V]:
  Wikipedia 4.64M: bitbm25 3,117 MB without positions, built in 238 s; Tantivy 2,908 MB with
  positions; ParadeDB 5,110 MB. MS MARCO 5M: bitbm25 1,026 MB in the latest run (2,231 MB and
  1,932 MB in earlier ones), Tantivy 595 MB.
- MS MARCO 5M top-10 OR (real queries with stop words), one client: 113-360 QPS across runs, p99
  25-100 ms. Tantivy: 22 QPS.

---

## 3. What this means for our kernel

### 3.1 Where we stand against TIN's numbers (honest normalisation)

None of this is a measurement of TIN vs us. It is arithmetic to decide where to look.

- **Linear scaling to 150M docs.** Wikipedia top-10 OR at 1,433 QPS and 4.64M docs is about 44 QPS
  per thread at 150M if cost is linear in block entries (weakness 4 says it is). Eight clients on
  the M4 gave only 2.1x (3,052 QPS), so about 95 QPS. TIN v1.0.6: 236 QPS default, 85 full, on 8
  vCPU. Top-10 AND: 1,574 QPS becomes about 49 per thread, and 7,196 QPS with eight clients
  becomes about 220; TIN: 842 default, 501 full. Different corpus and queries, so this is an
  order-of-magnitude check only.
- **Stop-word-heavy queries are our worst case.** MS MARCO OR already shows p99 of 25-100 ms at 5M
  docs. Thirty times more documents puts p99 at 0.75-3 s if linear; TIN_FULL's disjunction p99 is
  331 ms and TIN's is 132 ms.
- **Relative to ParadeDB as the common yardstick.** On Wikipedia we are 6.7x ParadeDB on OR and
  3.0x on AND (one client). TIN v1.0.6 is 3.6x / 5.0x ParadeDB (default) and 1.3x / 3.0x (full) on
  disjunction / conjunction. So AND looks like parity with TIN_FULL at best. And our ratio is
  inflated: bitbm25 is called in-process while ParadeDB is reached over TCP into a Linux VM (our
  harness measures ParadeDB COUNT OR at 1,270 QPS with eight clients; ParadeDB reports 6,731 QPS
  for the same corpus and query texts with a server-side harness on an i7i).
- **Size.** For uniformly spread terms, our bytes per posting (no positions) vs TIN's marginal
  bytes per posting with positions and tf (Stannum's probe figures):

  | df / N | Ours | TIN [L] | Ratio |
  |---|---:|---:|---:|
  | 100% | 1.27 B (17/64 + 1) | 0.14 B | 9x |
  | 10% | 3.7 B (6.4 rows per block: (17 + 6.4) / 6.4) | 1.3 B | 2.8x |
  | 1% | 7.2 B (72% singles at 6 B, multis average 2.24 rows at 19.2 B) | 2.8 B | 2.6x |
  | 0.1% | 6 B | 4.5 B | 1.3x |

  The 17-byte multi header amortised over a few rows is the problem; a 1-bit-per-block presence
  mask would replace 8 of those bytes, and tf packed at 0-4 bits would replace most of the tf byte.
- **Size, whole index.** On Wikipedia we are 2.34 bytes per token without positions (3,117 MB over
  about 1.33 billion tokens); Tantivy is 2.18 with positions. TIN at Stannum's 3.4 bytes per token
  (a 100K-document probe, so lexicon-heavy) would be about 4.5 GB with positions. [L for TIN]
- **Build.** 238 s for about 7.5 GB of text single-threaded is about 30 MB/s on an M4 core, in
  memory, with no heap scan or WAL. TIN does 22 MB/s per Xeon hyperthread with both. Per-core
  speed is not the gap; parallelism is.
- **What we have that TIN does not**: exact tf and exact lengths; bounds that stay valid as
  statistics drift (TIN's statistics lag deletes and its elision ignores mutable segments);
  query-time statistics, so shards can be scored with global statistics; block-at-a-time scoring
  that reads a block's lengths from 256 contiguous bytes (ParadeDB had to add a per-posting copy
  of the length to get that locality, and its index grew 29% in the same release); a host-filter
  bitset in the API, which is the hook for the filtered and sorted queries where TIN is 10-22x
  slower than ParadeDB.

### 3.2 What a hostile expert reviewer would say about us today

1. "An in-process library on 4.6M documents with one client is not comparable with SQL through
   Postgres on 150M documents with an index twice shared_buffers and eight clients."
2. "You are bigger than Tantivy without positions. TIN, which you call bloated, is 0.6x corpus
   with positions."
3. "Your OR allocates N/64 accumulators per query: 2.3 million floats, 9.4 MB, per query per
   backend at 150M. TIN and its clone work a 256-page group at a time with bounded state."
4. "A third of the benchmark is phrase queries. You have no positions."
5. "Exact BM25 is a claim nobody asked for. Show a judged-relevance difference or stop saying it.
   And note TIN's exact mode is tf-bucketed, so you are not even computing the same thing."
6. "No MVCC, WAL, VACUUM, replicas or crash recovery. That is where TIN's engineering went."
7. "NEON on an M4 tells me nothing about a Xeon hyperthread. PlanetScale's own numbers move 1.4-
   1.65x between architectures, and the clone runs at 0.75-0.8x of its laptop figure on the i7i."
8. "Where is the differential oracle, the conformance suite, the crash tests?"

---

## 4. Ideas for our kernel

Ranked by expected value. Each has the smallest laptop-scale experiment that would confirm or
kill it, and how the result extrapolates.

### Idea 1. Dense-term handling: a TIN-compatible elision mode, and an exact fast path

- **Mechanism.** (a) Optional `dense_ratio` scoring mode: elided terms match but do not score;
  rows matching only elided terms score 0.0 and fill the result in row order. This is required to
  be comparable with TIN's headline numbers at all. (b) For exact mode, treat terms above a
  density threshold as MaxScore non-essential terms: never used to generate candidates, counted
  into bounds by their global maximum, and scored by direct probe. Store such terms as a
  direct-addressed bitmap plus packed tf so a probe is O(1) with no block search.
- **Expected gain.** (a) matches TIN's 1.3-2.8x on its trace. (b) makes exact scoring of a dense
  term cost O(candidates) instead of O(df); on MS MARCO-style queries this is where p99 comes from.
- **Risk.** Queries made only of dense terms have no essential term; they still need a full pass
  (TIN_FULL pays this too: 94 ms of vCPU per disjunction).
- **Smallest experiment.** Implement the essential / non-essential split in the existing OR loop
  on MS MARCO 5M and the Wikipedia OR workload; check exactness against the oracle. Kill if less
  than 1.5x on queries with at least one term above 10% df.
- **Extrapolation.** Per-candidate probe cost is independent of N; candidates scored grows slowly
  with N. Report candidates scored and block entries touched per query, not just QPS.

### Idea 2. Superblock bound directory with lazy payload (TIN's footer / payload / TF-tail split)

- **Mechanism.** Add a level above the 64-row block: a superblock of 64 blocks (4,096 rows). Per
  (term, superblock) store a u64 block-presence mask, one max-bound byte, and a row count. Query:
  accumulate superblock bounds first (36.6K accumulators at 150M docs, 146 KB, fits in L2), order
  superblocks by bound, and only then open the block entries of superblocks that can still beat
  the k-th score. Read tf and lengths only for surviving rows, as now.
- **Expected gain.** OR work drops from all block entries to superblock entries plus survivors. A
  term in 10% of 150M documents has about 2.3M block entries and 36.6K superblock entries (64x
  fewer). Pages touched for three such terms: about 1 MB of directory instead of 40-115 MB of
  block entries. Target: TIN's 2,700-4,000 pages per query. Also removes the N/64 dense array.
- **Risk.** A max over 4,096 rows is loose for common terms (some short document with high tf is
  in every superblock), which is exactly where TIN elides and where its exact mode is 2.8x
  slower. Gains may be small for BM25, larger for rare-term queries.
- **Smallest experiment.** No engine change. From the existing 4.64M Wikipedia index, compute
  per-(term, superblock) maxima offline and replay the benchmark's OR queries with the true k-th
  score as an oracle threshold: count superblocks, blocks and rows that survive vs block entries
  walked today. Repeat on MS MARCO 5M (stop-word queries). Kill if fewer than 2x fewer entries are
  touched on queries that contain a term above 10% df.
- **Extrapolation.** Survivor fraction should fall with N (the k-th score rises, the bound
  distribution per superblock does not). Measure at 0.5M, 1.5M and 4.64M prefixes, fit survivors
  against N, and report predicted pages per query at 150M next to TIN's published MB/query, which
  is a hardware-independent target.

### Idea 3. Compact two-level postings with bit-packed exact tf

- **Mechanism.** (a) Replace `m_blocks` u32 and `m_tf_off` u32 with the superblock presence mask
  and rank (popcount) addressing. (b) Pack `tf - 1` per block at the width its maximum needs (0,
  1, 2, 4 or 8 bits, existing escape for 255+): exact, unlike TIN's buckets. (c) Singles as 12-bit
  offsets within a superblock, or an Elias-Fano list per superblock, with bounds held at
  superblock level for sparse terms. (d) Front-coded lexicon blocks instead of 40 bytes per term.
  (e) Under Postgres, replace `ids` u64 per row with the page directory of idea 5.
- **Expected gain.** Model: 3.7 to about 1.1-1.7 B per posting at 10% df, 7.2 to about 1.5 B at
  1%, 1.27 to about 0.3 B at 100%. Wikipedia postings from 3.1 GB to roughly 1.0-1.6 GB, which
  leaves room for positions under Tantivy's 2.9 GB and well under TIN's estimated 4.5 GB.
- **Risk.** Rank-addressed access adds a popcount per lookup; variable-width tf complicates the
  64-slot scoring loop; sparse-term bounds get looser.
- **Smallest experiment.** A pure accounting script over the existing arrays: histogram rows per
  occupied block and tf width per block per term, and price each candidate encoding. No query
  code. Kill if the predicted saving is under 30%.
- **Extrapolation.** Bytes per posting by df band depend on density, not N, so the per-band model
  carries to 150M; validate it on MS MARCO, where we are furthest from Tantivy.

### Idea 4. Positions and phrases: score first, verify positions last

- **Mechanism.** A positions stream per term, addressed by posting rank through a skip table every
  32 postings, bit-packed per block. Phrase and proximity run as the bitmap AND, then decode
  positions only for survivors. If phrase scoring is the sum of term scores (TIN's semantics),
  run the pruned AND top-k and verify positions only for candidates that would enter the heap. A
  specialised path for exact term-only phrases; a general minimal-interval evaluator for spans.
- **Expected gain.** Feature parity for a third of the benchmark. Budget: about 2.3-2.7 bytes per
  posting. Target to beat: TIN phrase 514 / 386 QPS at 150M; Tantivy 654 QPS at 4.64M locally.
- **Risk.** Phrases of common words where most AND matches fail verification never raise the
  threshold. Phrase-frequency scoring (Lucene semantics) needs positions for every match.
- **Smallest experiment.** Positions for a 1M-document Wikipedia prefix and the harness's existing
  phrase workload and oracle. Kill if top-10 phrase is under 2x Tantivy at equal correctness.
- **Extrapolation.** Position checks per query and positions bytes per posting are the
  transferable counters.

### Idea 5. ctid-aligned ordinals: a page directory instead of ctid-as-docid or a per-row id map

- **Mechanism.** Keep dense row positions (good for analytics hosts and columnar fast fields,
  ParadeDB's point), but build Postgres-hosted segments in ctid order and store per segment a
  directory of (heap block, tuple count) as prefix sums. Position to ctid is a select, ctid to
  position a rank. A visibility-map bit per heap page expands to a row range, giving per-block
  all-visible masks; COUNT(*) is popcount on all-visible ranges plus heap checks elsewhere. A
  btree result or any external TID set maps to the existing excluded-rows bitset the same way.
- **Expected gain.** `ids` goes from 8 bytes to about 1-2 bits per row (1.2 GB at 150M). COUNT(*)
  stays index-only where pages are all-visible, which is TIN's and now ParadeDB's design.
- **Risk.** Non-HOT updates scatter new tuples over old pages, so new segments overlap old ctid
  ranges and the directory is per segment, not global. Rows never in ctid order (analytics hosts)
  keep the id array.
- **Smallest experiment.** No Postgres needed. Assign synthetic ctids with the measured
  rows-per-page distribution (17.9-20.5, range 4-70), build the directory, microbenchmark
  rank/select, and simulate COUNT with 0.1%, 1% and 10% of pages not all-visible. Kill if the
  directory exceeds 4 bits per row or COUNT slows more than 20% at 1% dirty pages.
- **Extrapolation.** Directory size and rank/select cost are per row and per lookup, independent
  of N.

### Idea 6. Merges and parallel builds by block-aligned concatenation

- **Mechanism.** If two segments cover disjoint ascending row (or ctid) ranges and each is padded
  to a superblock boundary, merging is concatenation: per-term arrays are appended and block ids
  shift by a constant. Bounds stay valid because they are already safe under statistics drift.
  Build P range partitions on P threads and concatenate.
- **Expected gain.** Fixes the single-threaded build (target: TIN's 8m10s for 85 GB on 8 vCPU,
  22 MB/s per vCPU; we do about 34 MB/s on one M4 core). Merge write amplification near 1 for
  append-mostly data, which is TIN's "transfer ownership of bitmaps" without ctid postings.
- **Risk.** Updates in Postgres interleave ranges, so only builds and append-heavy tables benefit.
  Padding wastes up to a superblock per segment.
- **Smallest experiment.** Build Wikipedia in 8 range partitions on 8 threads, concatenate, and
  compare bytes and query results with the single build. Kill if the result is more than 3%
  larger or the speedup on 8 threads is under 5x.
- **Extrapolation.** Build MB/s per core and peak RSS per worker are the numbers to carry; TIN's
  reference is about 1 GB per worker.

### Further ideas (not in the top six)

- **Global-statistics sharding.** Because statistics are query-time inputs and bounds do not
  depend on them, a coordinator can gather N, df and total length from all nodes and get results
  identical to a single node. TIN documents the opposite for partitions. Experiment: split
  Wikipedia into 8 shards and require bit-identical top-10 against the single index.
- **Per-superblock counts for COUNT.** Where block-presence masks of an OR's terms are disjoint,
  add stored counts without touching row masks; mark superblocks that contain deletes and apply
  the delete bitset only there.
- **Filtered and sorted top-k through the host-filter bitset plus fast fields.** This is where
  ParadeDB beats TIN by 10-22x, and our API already takes an excluded-rows bitset.
- **Page-touch discipline as a design rule.** Count distinct 8 KiB pages per query in the kernel's
  own tests; each costs about 2,000 cycles under Postgres before any work is done.

---

## 5. What we must demonstrate to claim "faster and smaller than TIN"

TIN cannot be run outside PlanetScale, so a claim has to rest on several independent legs.

**The bar (TIN v1.0.6, x86 i7i.8xlarge, 8 pinned vCPU, 64 GB, 8 clients, 150M docs).**
Default: 842 / 236 / 514 / 413 QPS (conjunction / disjunction / phrase / mixed), p99 57 / 132 /
120 / 119 ms. Exact-ish (`full_score`): 501 / 85 / 386 / 180 QPS, p99 117 / 331 / 157 / 275 ms.
Graviton4: 594 / 143 / 381 / 265 and 336 / 58 / 284 / 125. Index 50.7 GB with positions. Build
8m10s in 32 GB. With updates (v1.0.2, launch protocol): 125 QPS disjunction and about 450
updates per second. COUNT (v1.0.2): 179 QPS mixed at 150M; Wikipedia: 10,260 QPS (PlanetScale) or
5,081 QPS (ParadeDB's measurement of 1.0.4).

1. **Same protocol, same hardware, published harness.** PlanetScale's fork is MIT and public,
   with the 84.5 GB corpus and the 1,254 queries. Run it on i7i.8xlarge and i8g.8xlarge with the
   same container limits, Postgres 18.6, 8 clients, 600 s. State the pinning (`lscpu -e`) and run
   both readings (4 cores x 2 threads, and 8 distinct cores).
2. **Calibrate with ParadeDB 0.26.0.** Our run of ParadeDB must land near PlanetScale's published
   ParadeDB figures (169 / 65 / 166 / 98 on x86, 142 / 45 / 122 / 79 on ARM). The two vendors
   differ from each other by 20-40%, so that is the error bar on any cross-post comparison. A lead
   smaller than that is not a result.
3. **Run TIN itself where it lives.** An M-640 i7i Metal database, same data and trace, a
   server-side harness to remove the network (ParadeDB's Part II method), TIN version recorded.
   PlanetScale's AUP (updated 2026-05-05) permits benchmarks and publishing them, "provided that
   the Benchmark is conducted in good faith and uses a fair and transparent methodology", with
   full replication details and reciprocity. The same AUP forbids accessing the service "for the
   purpose of building a similar or competitive product or service", and the terms forbid reverse
   engineering. Benchmark only; do not probe internals there. Get this checked before doing it.
4. **Same answers.** Three modes, each validated: exact BM25 against a brute-force oracle; a
   TIN-compatible mode (tf buckets, dense_ratio 0.10 with its f32 threshold, immutable-only
   elision statistics, lexical-order f32 summation, per-term phrase scoring) checked against Lead
   as an external oracle on small corpora and against hosted TIN's answers at scale; and elision
   on/off. Speed is then reported for identical result lists. Otherwise ParadeDB's objection to
   TIN applies to us.
5. **Inside Postgres, end to end.** SQL in, rows out; MVCC-correct under concurrent updates;
   WAL-logged, crash-safe, working on a replica; index larger than shared_buffers. Also the launch
   protocol's 32 GB container, which is the only one where the index does not fit in memory.
6. **The whole workload.** Phrases, COUNT pushdown, the update run. Then the shapes TIN is weak
   on (filtered, sorted, faceted), clearly labelled as a different comparison.
7. **Smaller, like for like.** Index bytes with positions, on the same corpus, after VACUUM, and
   again after the 10-minute update run. Under 50.7 GB is "smaller than TIN"; under about 35 GiB
   is "smaller than the open clone". Report build time and peak memory against 8m10s and 32 GB.
8. **Hardware-independent evidence.** Pages per query with the harness's own formula (against
   TIN's 21 / 31 / 28 / 27 MB), candidates scored, postings decoded, instructions per query.
   These are what let a 15M-row laptop run (2 GB shared_buffers in a 5 GB container, the clone's
   "mock" regime) predict the 150M result, and what a reviewer can check without our hardware.
9. **Correctness as a product.** Pruned top-k equals exhaustive top-k bit for bit in the timed
   run; a differential oracle over mutation states (build, delete, VACUUM, insert, reindex);
   crash and concurrency tests; fuzzing of the query parser (TIN 1.0.3 reportedly crashed on
   10,000-term queries).
10. **Independent replication.** Publish code, images, raw per-query latencies and manifests.
    Offer the backend to the upstream benchmarker so a third party can rerun it.

What not to claim: anything from the current in-process numbers. They are a 30x smaller corpus,
one client, no SQL, no buffer manager, and by the arithmetic in 3.1 they do not put us ahead.

---

## 6. Open questions

1. Is our OR cost really linear in block entries out to 150M, and what is p99 on PlanetScale's
   stop-word-heavy trace? This decides whether ideas 1 and 2 are optional or mandatory.
2. How loose is a 4,096-row max bound for BM25 on real text? If superblock pruning is weak for
   common terms, is a TIN-style per-candidate tf-then-length cascade the better second level?
3. How much of TIN's index is positions, and how much of the 50.7 GB is live data rather than
   relation slack? Stannum's clone is 49-55% positions; TIN's own split is unpublished, and its
   two size probes disagree (2.10), so our "TIN without positions" estimates carry large error bars.
4. Which CPUs did PlanetScale pin (sibling pairs or distinct cores)? It changes the x86 bar by up
   to 2x per core.
5. Does a benchmark of TIN by someone building a competing engine fall under the AUP's
   benchmarking permission or its competitive-product prohibition? ParadeDB did it and published.
6. May a TIN-compatible scoring mode reuse the 16 tf bucket boundaries read from AGPL Lead source,
   or must they be re-derived from observed scores?
7. How does TIN rank across Neki shards, and are statistics per shard? Nothing is published.
8. What changed between v1.0.2 and v1.0.6? Only "block-max for tiebreakers" and "SIMD
   optimizations" are stated; the 2.4x drop in pages per query is unexplained.
9. What are TIN's COUNT, update and build numbers at v1.0.6, and on Graviton? Only top-k was
   republished.
10. Is exact tf worth anything measurable in ranking quality against 16 buckets (MS MARCO MRR@10,
    BEIR nDCG@10)? If not, exactness should be sold as determinism and composability, not quality.
11. How should our harness measure Postgres-hosted engines so that client and VM overhead do not
    dominate sub-millisecond queries (server-side harness, or native Linux)?

---

## 7. Sources

PlanetScale (primary)

- https://planetscale.com/blog/introducing-tin
- https://planetscale.com/blog/tin-v106
- https://planetscale.com/blog/introducing-lead
- https://planetscale.com/blog/anatomy-of-a-postgres-search-engine
- https://planetscale.com/changelog/tin-1-0-4
- https://planetscale.com/docs/postgres/search (and `.md` forms of: `/get-started`, `/tinql`,
  `/scoring`, `/highlighting`, `/operations`, `/reference/indexes`, `/reference/operator`,
  `/reference/functions`, `/reference/sql-shapes`, `/reference/limitations`, `/reference/settings`)
- https://planetscale.com/docs/_llms/postgres.txt (docs index)
- https://planetscale.com/docs/plans/planetscale-skus.md (M-640 = 8 vCPU / 64 GB)
- https://planetscale.com/docs/postgres/cluster-configuration/cpu-architectures.md
- https://planetscale.com/legal/aup , https://planetscale.com/legal/agreement
- https://planetscale.com/blog/transparency-in-benchmarking , https://planetscale.com/blog/on-benchmarking
- https://github.com/planetscale/lead (README; `postgres/src/tf_bucket.rs`, `postgres/src/bm25.rs`;
  `boldi-vigna/README.md`; `tinql/docs/src/parser-internals.md`)
- https://github.com/planetscale/paradedb-benchmarker/tree/datasets (README.md, SOURCES.md,
  benchmarks/README.md)

ParadeDB

- https://www.paradedb.com/blog/opening-a-closed-tin
- https://www.paradedb.com/blog/opening-a-closed-tin-part-2
- https://github.com/paradedb/benchmarker

Third parties

- https://github.com/TeamSpringbird/stannum (README; `docs/benchmarks.md`;
  `docs/tin-behavior-catalog.md`; `docs/architecture/tin-shape.md`;
  `docs/architecture/segmented-storage.md`; `docs/adr/`; `docs/compatibility.md`)
- https://github.com/timescale/pg_textsearch/issues/497
- https://www.tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres
- https://news.ycombinator.com/item?id=49766611 (launch thread, 98 comments)
- https://news.ycombinator.com/item?id=49735376 , https://news.ycombinator.com/item?id=49924275
- https://www.linkedin.com/posts/christophe-pettus_introducing-tin-full-text-search-for-postgres-activity-7510383711633416192-XGCV
- https://theconsensus.dev/p/2026/09/27/this-week-in-infrastructure.html
- https://0xgosu.dev/blog/tin-postgres-ctid-bitmap-search/ (secondary summary; repeats the 1,719 figure the erratum corrected)
- https://rnify.org/postgres-tin-search-engine-benchmarks
- Scaling Postgres episodes 438 and 439 (transcripts via search results)
- X replies to @PlanetScale's v1.0.6 post (via a nitter mirror in search results)

AWS

- https://docs.aws.amazon.com/ec2/latest/instancetypes/so.html
- https://aws.amazon.com/ec2/instance-types/i7i/ , https://aws.amazon.com/ec2/instance-types/i8g/

Local (read-only)

- `/Volumes/ExternalData/repos/_ext/tantivy/src/fieldnorm/code.rs`
- `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/compression/mod.rs`
- `/Volumes/ExternalData/repos/_ext/paradedb/docs/project/changelog/0.26.0.mdx`
- `/Volumes/ExternalData/repos/_ext/paradedb/docs/reference/indexing/faster-bm25-queries.mdx`
- `/Volumes/ExternalData/repos/bitbm25/src/lib.rs`
- `/Volumes/ExternalData/repos/open-search-bench/results/*.jsonl`
- `/Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec/bench/engines/postgres.py`

Not found: any podcast or conference talk by the TIN authors with internals beyond the blog
(PlanetScale held a Discord "TINTALK" Q&A on 2026-09-21; no transcript located); any independent
third-party benchmark of TIN; any PlanetScale statement on open-sourcing TIN.
