# Round 2 critic: product lens (could this replace ParadeDB or compete with TIN?)

Reviewer lens: staff engineer at a database company. Kernel commit 4441791
(engine/), feature branches claude/fts-lex-e3d4ec (a11c93a) and claude/fts-highlight-e3d4ec
(e57250a in the repo; the engine-hl worktree is at 39f7911 with uncommitted edits).
Scratch area: no scratch worktree was named in my assignment, so all compiled
probes run from an export of 4441791 (`git archive`) on the external volume
(`/Volumes/ExternalData/tmp-bitbm25-r2product`); no read-only tree was touched.

Status: complete (evidence E1-E13, gap list, tally, findings and what held up are below).

Verdict: at 4441791 this is a fast, carefully tested embeddable BM25 library, not a TIN or ParadeDB
competitor. There is no Postgres code at all, about 38 of the project's own 120 parity rows exist
even in part, and the one write path (Collection) is single-process, whitespace-only and merges
inside commit (a cascade commit took 3.8 s at 512K rows, doubling with size). The headline size and
speed numbers reproduce, but only with rows renumbered by length: in the heap order a host needs,
the 1M-Wikipedia index is 15% larger than Tantivy and top-10 AND and phrase are slower than Tantivy
at the median, while keeping length order makes every host filter an O(N) pass per query. Exactness
held everywhere I looked.

## Setup

- Probe sources: `/Volumes/ExternalData/tmp-bitbm25-r2product/kernel` is `git archive 4441791` of
  the kernel plus one added file, `examples/probe.rs` (round-2 probes). Build:
  `cd /Volumes/ExternalData/tmp-bitbm25-r2product/kernel && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo build --release --examples --offline`.
  Outputs are in `/Volumes/ExternalData/tmp-bitbm25-r2product/out/`. (The scratchpad is on the
  internal disk, which has 7.5 GB free, so builds and indexes go on the external volume.)
- The machine was shared throughout (another critic's `lab-v5 bench` on msm-5m and a `tantivy-lab
  bench` on wiki-full were running; load average about 5 on 10 cores). Wall times below are noisy;
  instruction counts are given where they matter.

## Evidence log (appended as it comes in)

### E1. One format version at a time; branches and kernel cannot read each other's indexes

```
$ indexes/lab/lab-v5 stats indexes/lab/wiki-1m.v3.idx
Error: Custom { kind: InvalidData, error: "index format version 3; this build reads version 5" }
$ indexes/lab/lab-v5 stats indexes/lab/wiki-1m.q4b.idx
Error: Custom { kind: InvalidData, error: "index format version 4; this build reads version 5" }
$ engine-lex/target/release/examples/lab stats indexes/lab/wiki-1m.v5.idx
Error: Custom { kind: InvalidData, error: "index format version 5; this build reads version 3" }
```

`seg.rs:1102` `const VERSION: u32 = 5;` and `seg.rs:1325` refuses any other version. The lex and
highlight branches are at `VERSION = 3` (`engine-lex/src/seg.rs:929`, `engine-hl/src/seg.rs:929`).
`indexes/lab/` holds files of versions 2, 3, 4 and 5. From `git log`: v1 cb7f91a (11-17 17:51), v2
325c111 (11-18 00:32), v3 7c3d99d (11-20 22:48), v4 9bf7ba4 (11-21 02:39), v5 4441791 (11-21 02:56):
three formats in about four hours, five in 3.4 days. A `Collection` stores only segments (no source text), so after a format bump its
data cannot be rebuilt from the collection itself: the host must still have every document.

### E2. The analyzer is not stored with an index; a mismatch returns wrong results silently

`probe semantics` (output `out/semantics.out`): an index built with `standard stem=english` from
"Running shoes for runners" / "The runner was running late" / "walking boots", saved and reopened:

```
analyzer as built: standard stem=english          query 'Running' -> Term("run") matches [0, 1]
analyzer whitespace (Python Index.open default)   query 'Running' -> Term("Running") matches []
analyzer standard (no stem)                       query 'Running' -> Term("running") matches []
```

No error in either wrong case. The file header (`seg.rs:1104-1106`) records k1, b, order and
positions but not the analyzer; `lib.rs:679-686` (Python) says "The analyzer isn't stored in the
file: pass the one the index was built with" and defaults `analyzer = "whitespace"`.

### E3. Phrases match across dropped stopwords (positions are assigned after stopword removal)

Same probe, analyzer `standard stop=english`, phrase `"bank of america"` (parsed to
`Phrase(["bank","america"])`):

```
doc 0 bank of america              matches: true
doc 1 the bank is not in america   matches: true
doc 2 bank? no. america            matches: true
doc 3 bank america                 matches: true
doc 4 america of bank              matches: false
```

`Builder::add` (`seg.rs:1685-1689`) numbers positions over the terms the analyzer emits, so a dropped
stopword leaves no gap; the brute-force oracle (`Query::matches`, `query.rs:102`) uses the same
analyzed terms, so "phrases are exact" holds only against the kernel's own definition. TIN's default
is `position_gaps = preserve`; Tantivy keeps holes where filters drop tokens; both reject docs 1 and 3.

### E4. A Collection cannot be read by a second process while it is open for writing

`probe readers` (output `out/readers.out`):

```
parent: writer holds the collection, len 1
child: Collection::open failed: collection is open elsewhere (WouldBlock)
after the writer closes: child: opened, len 1
```

`collection.rs:64-69`: `open` takes an exclusive `try_lock` on `LOCK`; there is no read-only open,
and the deleted-rows file format (`read_del`) and MANIFEST parser are private. Every Postgres backend
is a separate process, as are most multi-worker servers (gunicorn, uWSGI), so they cannot share a
Collection through this API.

### E5. The size and speed claims hold for length-ordered rows; in host order the lead shrinks or reverses

A Postgres host addresses rows by ctid and an analytics host by row ordinal; either needs the
kernel's row numbers to follow its own order for filters and visibility to be cheap. The kernel
offers that as `Order::Added`. Built with the same lab tool and corpus:

```
THREADS=2 lab build data/lab/paradedb-wikipedia.txt 1000000 out/wiki-1m.added.v5.idx added
1000000 docs  2 threads  99.3s  825.0 MB      (max RSS 2.02 GB, peak footprint 1.14 GB)
```

Size: 825.0 MB in added order, against 698 MB length-ordered (`indexes/lab/wiki-1m.v5.idx`) and
720 MB (687 MiB) for Tantivy (`indexes/tantivy-native/wiki-1m`): +18% over the claimed figure and
15% larger than Tantivy.

Speed, `lab bench <idx> data/lab/paradedb-wikipedia.queries.tsv 3`, two passes per index
alternating (`out/bench-order.out`), and `tantivy-lab bench indexes/tantivy-native/wiki-1m ... 3`
alternating with the added-order index (`out/bench-tantivy-vs-added.out`). Instructions per query
(thousands) repeated to 0.1% across passes; times are the range over passes.

| workload (top-10) | kernel, length order | kernel, added order | Tantivy 0.27 |
|---|---|---|---|
| or: k-instr / mean ms / p50 ms | 1013 / 0.080-0.085 / 0.053-0.058 | 1418 / 0.119-0.128 / 0.084-0.090 | 3782 / 0.229-0.234 / 0.088-0.092 |
| and | 909 / 0.069-0.074 / 0.054-0.058 | 1159 / 0.103-0.107 / 0.097-0.101 | 1303 / 0.080-0.083 / 0.036-0.038 |
| phrase | 2282 / 0.174-0.184 / 0.081-0.085 | 2702-2713 / 0.220-0.266 / 0.109-0.128 | 2404 / 0.222-0.230 / 0.067-0.070 |
| span-or | 4168 / 0.336-0.351 | 4941 / 0.442-0.465 | 20981 / 1.42-1.43 |
| span-and | 965 / 0.085-0.086 | 1127 / 0.100-0.104 | 8686 / 0.43-0.48 |
| span-phr | 2405 / 0.191-0.197 | 2528 / 0.224-0.226 | 8532 / 0.76-0.80 |

In added order the kernel is about even with Tantivy at the median OR (0.087 vs 0.090 ms), slower
on AND (mean 0.104 vs 0.081 ms, median 0.098 vs 0.037 ms: 2.6x) and on phrases (mean 0.24 vs 0.23,
median 0.12 vs 0.07 ms), and executes more instructions than Tantivy for top-10 phrases (2.7 M vs
2.4 M). Counts barely change with order (OR count 854 vs 967 k-instr). The span workloads keep a
3-5x lead. Every pass reported `exact true`.

### E6. In length order every host filter costs a pass over all rows per query

`probe filter <index>` (`out/filter.out`, warm, best of 5): a host filter in the host's id order
(keep even ids, 50%) turned into the excluded-rows bitset the kernel takes, for the query
`american OR history`:

```
1M rows, Length: top-10 0.044 ms; bitset by walking ids() 2.95 ms (17.6 M instr); first row_of() 42.9 ms; row_of per excluded id 24.3 ms
1M rows, Added:  top-10 0.043 ms; bitset by walking ids() 0.91 ms (17.5 M instr); first row_of() 1.6 ms
5M rows, Length (msm-5m.v5): top-10 0.049 ms; walking ids() 15.9 ms (88 M instr); first row_of() 362 ms; row_of per id 145 ms
```

`SegView` (`lib.rs:186-190`) takes the bitset in the index's own row order, "which is not the r-th
row added". In length order, translating any filter (a WHERE clause, a visibility map, a tenant id,
a btree bitmap) costs 65x the search at 1M rows and 325x at 5M rows, linear in N: about 0.5 s per
query at TIN's 150M-row benchmark scale (extrapolated). In added order the host's own bitmap is the
bitset (no translation), which is what E5 prices.

### E7. The feature branches: one trivial conflict each; the lex branch fails two of its own tests

In a scratch clone (`git clone --no-hardlinks /Volumes/ExternalData/repos/bitbm25`, nothing written
to the real repo): `git merge claude/fts-lex-e3d4ec` onto 4441791 conflicts in one test block in
`src/lib.rs` (keep both sides); the merged tree builds and passes 49 of 51 unit tests. The two
failures (`query::tests::compatibility_forms_are_not_pattern_syntax`: `東京タワーはどこ？` parses to
`Wildcard("東京タワーはとこ?")`; `query::tests::long_words_split_in_linear_time`: 6.4 s against a
1 s bound) also fail on the lex branch head a11c93a alone: commits a11c93a and 1c34e6c are review
commits that add failing tests for open bugs (CJK queries turned into patterns; quadratic parsing).
`git merge claude/fts-highlight-e3d4ec` (head e57250a) onto 4441791: one conflict in the Python
module (keep both), all 45 tests pass. Both branches still write format 3, so nothing they built
opens under the kernel (E1). Correction to my first reading: the lex branch does cap expansion, by
refusing the query. `engine-lex/src/lib.rs:229-234`: at most 16 patterns and 8,192 expanded terms
per query, else an `InvalidInput` error; each expanded term then scores with its own idf (BM25 summed
over the expansions; Tantivy gives automaton matches a constant score). Measured with the branch's
own lab binary on `indexes/lab/wiki-1m.v3.idx` (`out/lex-expand.out`): `inter*` 2,277 terms,
`comp*` 1,398, `app*` 1,194, `colour~2` 258 (10 ms), `/colou?r/` 2; `th*` and `*ing` are refused
("takes the query's patterns past 8192 terms"). So short prefixes (autocomplete) fail on a 1M-doc
corpus rather than degrade, where ParadeDB truncates at `max_expansions`.

### E8. Collection commits: latency doubles with the collection, writers wait, 46 durable updates/s

`probe commits data/lab/msmarco-5000000.txt 512000 1000 out/col-msm` (`out/commits-msm.out`;
external volume, machine shared, so single spikes include I/O contention):

```
512000 docs in commits of 1000: 512 commits, 46.5 s total; commit ms p50 26.5 p90 92.7 p99 623.2 max 4924.3
  commit after 128000 rows took  957 ms (1 segment after it)
  commit after 256000 rows took 2064 ms (1 segment after it)
  commit after 512000 rows took 3775 ms (1 segment after it; peak footprint 237 MB)
200 one-row updates, each committed: mean 22.0 ms, p50 20.5, max 54.2 ms -> 46 durable updates/s from one writer
```

The cascade commits (128K, 256K, 512K rows: 0.96, 2.06, 3.78 s) double with the collection:
`collection.rs:158-171` merges inside `commit` under the writer mutex (so `add` waits: `add` takes
the same lock, `collection.rs:110`), with no size cap, and `merged()` (`collection.rs:203-205`)
uses the in-memory `merge`, so the largest merge holds the whole output in RAM. Linear
extrapolation: about 37 s per cascade at 5M MS MARCO rows and about 19 minutes at 150M; an update
stream sees that as a write stall. Each commit is a serialized set of fsyncs (segment, deleted-rows
file, MANIFEST, directory), so one writer gets about 46 durable updates/s here; there is no group
commit. Queries are not blocked by commits (read from code, not measured here: they clone the
snapshot `Arc` under a read lock, and `commit` takes the write lock only to swap it,
`collection.rs:189, 207-214`).

### E9. No mutable segment: new rows are searchable only once a whole segment is built

`probe pending <corpus> <n>` (`out/pending.out`; Builder add + finish in memory, best of 3):

```
paradedb-wikipedia: 1000 rows (1.1 MB):   32 ms     16384 rows (17.4 MB): 508 ms
msmarco-5000000:    1000 rows (0.3 MB):    9 ms     16384 rows (5.0 MB):  183 ms
```

A `Builder` cannot be searched (no query function takes one), and segments are immutable. TIN folds
its mutable segment at 4 MiB or 16,384 docs; a host that wants rows searchable at commit must
rebuild a segment of that size on every change, which costs 0.2-0.5 s against a 0.05 ms query. The
uncommitted Postgres draft (`/Volumes/ExternalData/repos/bitbm25-pg-design/docs/superpowers/specs/2026-11-20-postgres-extension-design.md`,
"Queries see pending rows") does exactly that per backend, "cached until the pending list changes".

### E10. TIN and Tantivy query syntax is accepted and silently means something else

`probe parse ...` with the `standard` analyzer (`out/parse.out`); none of these is an error:

```
juicy apple                        -> Or([Term("juicy"), Term("apple")])            (TIN: AND)
peach NEAR/5 blossom               -> Or([Term("peach"), And([Term("near"), Term("5")]), Term("blossom")])
fuji THEN/0 apple                  -> Or([Term("fuji"), And([Term("then"), Term("0")]), Term("apple")])
fuji^1.5                           -> And([Term("fuji"), Term("1.5")])              (a boost becomes a required term)
"fuji apple"~2                     -> Or([Phrase(["fuji", "apple"]), Term("2")])
AT LEAST 2 OF [apple grape kiwi]   -> Or([Term("at"), Term("least"), Term("2"), Term("of"), Term("apple"), ...])
title:apple                        -> Term("title:apple")
appl*                              -> Term("appl")                                   (kernel; the lex branch makes it a prefix)
apple~1                            -> And([Term("apple"), Term("1")])
aardvark TO cat                    -> Or([Term("aardvark"), Term("to"), Term("cat")])
*                                  -> Or([])                                         (TIN: match all)
wi-fi                              -> And([Term("wi"), Term("fi")])                  (TIN: the phrase "wi fi")
```

The grammar (`query.rs:42-47`) is AND, OR, NOT/-, quotes and parentheses; everything else is a
word. The lex branch reinterprets `*`, `?`, `~` and `/.../` in existing query strings, so the same
text changes meaning across versions. The Postgres draft plans to replace the grammar with a TIN
subset ("Core changes this round", item 1), a third meaning.

### E11. The Python surface is a subset, and returns no scores

`py/e2_analyzer.py` (`out/e2_python.out`) against a module built from 4441791
(`cargo build --release --features python` with `-undefined dynamic_lookup`, as maturin links):

```
Index.open(path)                                     top_k(query='Running') -> []  count -> 0
Index.open(path, analyzer='standard stem=english')   top_k(query='Running') -> [0, 1]  count -> 2
Collection.top_k(query=...) -> Collection.top_k() got an unexpected keyword argument 'query'
Collection methods: ['add', 'add_many', 'commit', 'count', 'delete', 'top_k', 'verify']
Index methods: ['count', 'open', 'save', 'size_bytes', 'top_k', 'verify']
```

`lib.rs:712-718` drops the scores (`map(|(r, _)| r)`); there is no excluded-rows bitset, Cursor,
`for_each_match`, merge or phrase/boolean query on a Collection from Python.

### Kernel tests at 4441791

`cargo test --lib` in the export: `test result: ok. 39 passed; 0 failed` (`out/kernel-tests.out`).

## Gap list: what exists at 4441791 (and on the branches) against TIN and ParadeDB

Ordered by how much each gap blocks real use. "Code" is what I found in the source, not the claims.

| # | Area | TIN | ParadeDB | bitbm25 4441791 (code) | Branches |
|---|---|---|---|---|---|
| 1 | Postgres index AM, operators, custom scan, planner costs, EXPLAIN | yes | yes | none: no pgrx, no SQL, no Postgres code in any repo or worktree on this machine; one uncommitted draft spec (`bitbm25-pg-design/.../2026-11-20-postgres-extension-design.md`) | none |
| 2 | WAL, crash recovery, PITR, base backups, streaming replicas | yes (replicas exact) | yes (replicas Enterprise) | none; a file-per-segment Collection with fsync+rename commits | none |
| 3 | MVCC visibility, exact COUNT under MVCC, VACUUM | yes (VM-intersected counts) | yes | none; excluded-rows bitset in kernel row order only; filters cost O(N) per query in length order (E6) | none |
| 4 | Writes while reading, read-your-writes | mutable segment, rows searchable at commit | mutable segment (1,000 rows) | snapshots never block queries; adds wait for commits and inline merges (E8, up to 3.8 s at 512K rows, doubling); no searchable buffer (E9) | none |
| 5 | Concurrent processes | every backend | every backend | one process per Collection, readers too (E4) | none |
| 6 | CREATE INDEX CONCURRENTLY, REINDEX, parallel build | yes | yes | `build_file` with threads; no concurrent-build protocol | none |
| 7 | Several columns, JSON paths, arrays | one column per index, scores summed in SQL | covering index, JSON sub-fields | one text per row (`Builder::add(id, text)`), no field qualifier, no per-row score API, so TIN's sum of `tin.score` over columns cannot be computed exactly | none |
| 8 | Filters and sort pushdown (numeric, date, ORDER BY column) | via Postgres | fast fields, top-N by column | excluded-rows bitset only | none |
| 9 | Facets, aggregations | count only | terms, histograms, stats, GROUP BY | count only | none |
| 10 | Query language | TINQL: ~25 constructs | ~30 builders plus Tantivy grammar | terms, AND, OR, NOT under AND, exact phrase, parentheses; everything else silently reinterpreted (E10) | lex: prefix, wildcard, fuzzy (1-2 edits), regex; refused past 8,192 expansions (`th*` on 1M docs); 2 failing tests at head (E7) |
| 11 | Proximity, slop, span relations, positional filters, phrase prefix, boosts, ranges, min-should-match, synonyms, more-like-this | yes (most) | yes (many) | none | none |
| 12 | Tokenizers and languages | unicode/whitespace, case/accent switches, emoji policy, token length, 18 stemmers | 13 tokenizers incl. ICU, Lindera, Jieba, n-grams, literal; 20 stemmers | `whitespace` (ASCII split, no lowercasing) and `standard` (UAX#29, lowercase, NFKD fold, optional 18 Snowball stemmers, one NLTK stop list); no CJK segmenter, n-grams, keyword, ICU, custom stop list, folding switches, token-length cap; emoji dropped; Collection forces `whitespace` | none |
| 13 | Scoring modes | dense-term elision (default), full, per-query k1/b, boosts, `max_score`, `score_inspect` | BM25 (1-byte norms), boosts, const, explain | exact BM25, k1/b fixed at build, phrases score as their words | none |
| 14 | Highlight, snippets | `tin.highlight` | `pdb.snippet(s)`, positions | none | hl: byte ranges and one snippet from text; all tests pass after merge |
| 15 | Limits | 1..4096 segments, mutable 4 MiB/16K | segment layers | < 2^32 rows, terms and distinct terms per segment; u64 ids; Collection merges in memory (E8); per-process `row_of` sort (362 ms at 5M rows, E6) | - |
| 16 | Observability | `tin.fsck`, EXPLAIN details | `pdb.index_segments`, `explain_score`, `verify_index` | `verify()` (CRCs); `lab` is `#[doc(hidden)]` and "Not part of the API"; no explain, metrics or logging | - |
| 17 | API and format stability | hosted product | versioned releases | crate 0.1.0, `publish = false`; reader accepts exactly one format (v5); v3, v4, v5 within 4 hours (E1); analyzer not stored (E2) | branches on v3 |

What would make me believe it is more than a fast library: (1) a pgrx extension that passes
crash-recovery (kill -9 during inserts and merges), streaming-replica (queries during replay, exact
results) and CREATE INDEX CONCURRENTLY tests; (2) the ParadeDB/TIN benchmark run through SQL at 8
clients with p99 and pages per query, rows kept in heap order, with and without 1,000 updates/s;
(3) a write path whose read-your-writes cost per query is bounded (not a segment rebuild) and whose
merges run outside the writer lock with a size cap and bounded memory; (4) a filtered top-k sweep
(0.1% to 100% selectivity) and ORDER BY a column against ParadeDB; (5) a TINQL-subset parser that
rejects what it does not support, with differential tests against Lead and pg_search; (6) the
analyzer and a format version range stored in the index, with an N-1 reader.

### E12. The count lead needs visibility checked per block, which only heap order allows

`probe vmcount <index> data/lab/paradedb-wikipedia.queries.tsv` (`out/vmcount.out`, best of 3):
COUNT as the index answers it, against COUNT done the way a host must when it checks each match's
heap page in a visibility map (every page all-visible here, so the counts agree):

```
wiki-1m.v5 (length order)
or   popcount 18.4 ms total (856 k-instr/query) | per-row id + VM bit 127.4 ms total (7722 k-instr/query) | 6.9x
and  popcount 17.4 ms total (678 k-instr/query) | per-row id + VM bit  31.3 ms total (1135 k-instr/query) | 1.8x
wiki-1m.added.v5 (added order)
or   popcount 14.2 ms total (968 k-instr/query) | per-row id + VM bit 139.3 ms total (7861 k-instr/query) | 9.8x
and  popcount 13.9 ms total (755 k-instr/query) | per-row id + VM bit  33.8 ms total (1271 k-instr/query) | 2.4x
```

Tantivy's plain `Count` on the same OR set: 0.340-0.354 ms mean, 103-107 ms total
(`out/bench-tantivy-vs-added.out`). Checked per row, the kernel's OR count (127 ms) is no faster
than Tantivy's unchecked one; the claimed 12.1 vs 106.6 ms survives MVCC only if the host turns its
visibility map into an excluded-rows bitset and counts by popcount. In added (heap) order that bitset
is a run of bits per heap page, O(pages); in length order it is the O(N) walk of E6. Counts barely
change with row order (856 vs 968 k-instr), so heap order costs counts little and top-k a lot (E5).

### E13. Two tokenizers, one stop list, no switches; the Collection's analyzer does not even lowercase

`probe analyzers` (`out/analyzers.out`):

```
config standard stem=english stop=english     accepted
config standard stop=english stop=french      refused      (one stop language)
config whitespace stem=english                refused
config icu | ngram | standard ascii_folding=false | standard lowercase=false | standard stem=chinese | standard stop=custom   refused
standard terms of Rocket 🚀 launch      -> ["rocket", "launch"]                 (emoji dropped)
standard terms of 東京タワーへ行く        -> ["東", "京", "タワー", "へ", "行", "く"]  (no CJK segmentation)
standard terms of C++ and C# and .NET   -> ["c", "and", "c", "and", "net"]      (C++ = C# = c)
standard terms of <300 x's>             -> one 300-byte term                    (no token length cap)
whitespace (the Collection's) terms of "Apple apple APPLE" -> ["Apple", "apple", "APPLE"]
```

`analyzer.rs:36-82` is the whole analysis surface. ParadeDB ships 13 tokenizers (ICU, Lindera,
Jieba, n-grams, literal, regex, source code) with per-filter switches; TIN has case, accent, emoji,
token-length and gap options (`research/notes/features.md` matrix C).

## Row-by-row tally against `research/notes/features.md` (120 rows)

Present at least in part in the kernel at 4441791 (many only partly), by my reading of the source:
A1-A5, A7, A9, A24, A26 (only as a host-computed excluded bitset), A33 (own grammar), A38 (Cursor);
B1, B2 (build time only), B3, B9 (ties only), B11, B12, B15; C1, C3, C6, C7 (one list), C19, C20
(as AND), C21; D1-D3, D4 (no MVCC); E1, E12; F3, F4 (fixed batches), F11, F12 (mmap, unmeasured
beyond RAM), F13, F15, F16. That is 38 rows. Only on unmerged branches: A19-A22, B13, D5, D6 (7
rows). Absent: the other 75, including every row the matrix tags HOST-only (A34, A37, B10, D10-D12,
E3, E4, E10, E13, F1, F2, F8-F10, F18, F19) and the P0 operational rows F2, F5-F9.

## Findings (most severe first)

1. **product-framing (critical).** "Like TIN and ParadeDB, with all the same features" is false at
   4441791: no Postgres code exists anywhere (no AM, SQL, WAL, MVCC, VACUUM, replication), about 38
   of the project's own 120 parity rows exist even in part, none of the host rows. Evidence: the
   two greps below return nothing; the tally and gap list above.
   `grep -rl --include=Cargo.toml pgrx /Volumes/ExternalData/repos | grep -v _ext/` and
   `grep -rIl 'USING bitbm25\|pg_bitbm25' --include='*.rs' --include='*.sql' --include='*.py' --include='*.toml' /Volumes/ExternalData/repos | grep -v /target/`.
2. **product-host-order (major).** C2 and C3 are measured with rows renumbered by length. In the
   heap/row order hosts need: 825 MB (15% over Tantivy), top-10 OR/AND/phrase +40/+28/+18%
   instructions, AND median 2.6x and phrase median 1.8x slower than Tantivy; staying in length
   order makes each host filter or visibility map an O(N) translation (2.95 ms at 1M, 15.9 ms at 5M
   rows, against a 0.05 ms search), and the 8.8x count lead disappears if visibility is checked per
   row (E5, E6, E12).
3. **product-write-path (major).** No searchable write buffer (a 16K-row segment rebuild is
   183-508 ms); commits merge inline under the writer lock, uncapped and in memory (cascade commits
   0.96/2.06/3.78 s at 128K/256K/512K rows, doubling); 46 durable updates/s from one writer (E8, E9).
4. **product-collection-host (major).** One process per Collection, readers included (E4); its
   analyzer is fixed to `whitespace` (no lowercasing) and k1/b to defaults (`collection.rs:241-244`);
   ids are assigned by the Collection and those of uncommitted rows are reused after a crash
   (`collection.rs:107-108`); the MANIFEST carries no host payload, so a host cannot record a source
   position atomically with a commit (`collection.rs:183-187`); the Python Collection takes only word
   lists (E11).
5. **product-query-semantics (major).** TINQL and Tantivy syntax is accepted and silently
   reinterpreted (E10); phrases match across dropped stopwords (E3); adjacent words OR where TIN ANDs.
6. **product-analyzer-not-stored (major).** Opening an index with another analyzer silently returns
   wrong results; Python's `Index.open` defaults to `whitespace` (E2, E11).
7. **product-format-lockin (major).** One readable format version (v5); v3, v4 and v5 within four hours (five in 3.4 days);
   branches on v3; a Collection keeps no text to rebuild from (E1).
8. **product-structured-search (major).** No columns, range filters, ORDER BY a column, facets,
   aggregations, fields or JSON, and no API to score a given row, so neither ParadeDB's covering
   index nor TIN's one-index-per-column model with summed scores can be built exactly on top
   (public API: `lib.rs:196-260`, `seg.rs:1111-1380`); post-filtering reruns top-k with k doubled
   (`lib.rs:261-273`).
9. **product-branch-features (minor).** The C6 branch features are not in the measured kernel, write
   format 3, and the lex head fails two of its own tests; short prefixes (`th*`) are refused past
   8,192 expansions; expansions are BM25-summed (E7).
10. **product-analysis-coverage (minor).** Two tokenizers, one stop list, no folding switches, no
    CJK segmentation, emoji dropped, C++ = C# = c, no token-length cap (E13).
11. **product-observability (minor).** No explain or per-term score breakdown, no index statistics
    API (`lab` is `#[doc(hidden)]`, "Not part of the API"), no metrics or logging hooks; `verify()`
    checks CRCs only; Python returns ids without scores (E11).

## What held up

- Exactness: `exact true` on every workload in all six kernel bench passes (length order twice,
  added order four times) at 1M Wikipedia; 39/39 unit tests pass; the filter and visibility probes'
  counts agree with plain counts.
- The length-order numbers reproduce: OR top-10 0.080-0.085 ms mean (24.2-25.7 ms total, claimed
  24.3), AND 0.069-0.074 (claimed 21.4 total), phrase 0.174-0.184 (claimed 53.9); Tantivy OR
  69.2-70.7 ms total (claimed 69.8), AND 24.2-25.1 (claimed 24.6). Index 698.4 MB vs Tantivy 720 MB.
- Crash protocol of the Collection (tmp, fsync, rename, directory fsync; MANIFEST as commit point;
  cleanup limited to its own file names), read from code and its four tests.
- Per-query memory does not grow with the corpus (windows of 4,096 blocks, `scan.rs:26`; the lab
  reports 4 MB peak at 1M rows).
- The branches merge onto 4441791 with one trivial conflict each and compile; highlight passes 45/45;
  lex 49/51 with only its two known-open review tests failing. The lex branch does bound expansion.
- Python bindings build from 4441791 (linked as maturin links) and work.
- A segment in one contiguous buffer is workable for a page-based host by copying: reading the 698 MB
  segment took 75-336 ms and `from_bytes` + `verify` 44-53 ms (`out/copyverify.out`); the cost is
  disk (two copies) and the first query after each new segment, not steady-state queries.

