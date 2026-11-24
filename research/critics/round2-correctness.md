# Round 2, correctness critic: claim C1 (exact results) on kernel commit 4441791

Kernel: read-only tree `engine/` at 4441791. Tests and experiments: scratch worktree
`engine-review-a/` (detached checkout of 4441791), test files under `engine-review-a/tests/`.
Machine: Apple M4 laptop, shared with other jobs; nothing here depends on timings.

Written as I go; each entry says what was run and what came out.

## Log

### 1. Round-1 suite ported to 4441791: all pass (held up)

`engine-review-a/tests/` = round-1 files (`review_a_{fuzz,adversarial,manyterms,robust}.rs`, oracle in
`tests/common/mod.rs`) with two edits: `Index::ids()` -> `Index::id(row)`, and the oracle's f32 score now
follows the new spec (each term's score in f32, summed in f64 in plan order, rounded once). The oracle is
independent of the crate: token-id documents, its own boolean/phrase evaluator, its own idf/avgdl/df.

    cd engine-review-a && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test \
      --test review_a_fuzz --test review_a_adversarial --test review_a_manyterms --test review_a_robust -- --test-threads=2

25 tests, all ok (fuzz 81 s, adversarial 26 s, manyterms 27 s, robust 14 s; peak RSS 347 MB). Every check is
bit-for-bit: count, for_each_match (set and order), top_k == top_k_exhaustive == oracle (ids and f32 bits) for
several k per query, Cursor prefix. Worlds: 1-60,000 rows, 1-5 segments of mixed row order built plain / from
bytes / from file / merged / merge_to, k1 in {0, 0.x, 1.2, 1000}, b in {0, 1, x}, exclusions, ids up to 2^40,
rows of 100,000 words, tf up to 100,000, windows of 4096 blocks +-1 row, 3,000-term queries.
Round-1 bug tests now pass: ties over 3,000 terms (manyterms, all 5), a failed commit keeps adds and deletes,
foreign files survive open, delete of an unassigned id is ignored (robust). Corruption: 0 undetected harmful
bit flips, 0 panics in from_bytes, 0 hangs (unverified corrupt files panic or answer wrongly, as documented).
Forms exercised: bitmap 24,749 terms, bytes 1,969, Elias-Fano 30,812, inline 70,210; tf 2-bit 17,492, bytes
5,566; bound bytes 53,785.

### 2. New targeted differential tests (`engine-review-a/tests/review_r2.rs`): all pass (held up)

    cd engine-review-a && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --test review_r2 -- --nocapture --test-threads=3

3 tests, 0 failures in 11,803 queries (each: count, match set and order, top_k == exhaustive == oracle bit for
bit for 3-5 values of k, Cursor), 45 s, peak RSS 680 MB.
- `quarter_half_thresholds_and_stretches`: 65 / 1,025 / 4,100 (-1 row) / 64 / 2-block segments; 50 planted
  terms placed so they never overwrite each other, which puts 24 of them in exactly ceil(B/4), ceil(B/4)-1,
  ceil(B/2), ceil(B/2)-1 blocks with 1 or 2 rows a block (asserted: 24/24 exact; bound bytes present iff
  4*blocks >= B for every non-inline term; 6 DENSE Elias-Fano terms, i.e. l = 6 and sampled every 8th bucket);
  plus mask-form terms on each side of the quarter, sparse terms spanning several stretches with the last
  block always held, tfs of 1, escapes (4..18), the table (19+), and 255..600 in 400-word rows. Layouts:
  sorted lengths + Order::Length (blocks exactly as planted), random lengths + Order::Added from a file, two
  segments with average lengths 1:8 (Length + Added from bytes), merge_to of 3 parts. Ids reversed, shuffled
  above 2^33, or ascending; a tenth of rows copy an earlier row of equal length (ties across blocks);
  exclusions in one case. Queries: ANDs of 2-3 planted terms with/without a common word, ORs, trees with
  NOT, planted phrases (a b, b a, a a, with AND/OR), random. k in {1, 2, 3, 10, 1000}.
- `phrases_over_escaped_tfs`: 700-70,000 rows where phrase words have tf 1..3, 4..18, 19..256 in adjacent
  rows (2-bit codes with escapes, nibbles, table), "a b", "b a", "a a a a", "a b a b", phrase ANDs/NOTs;
  Length, Added-from-file, and 2 segments (one merged); k in {1, 2, 10, 300}.
- `mixed_column_widths`: four segments with 4-byte ids, 8-byte ids near u64::MAX, ids just past 2^32,
  lengths of 65,536+ (4-byte lengths) in one segment only; searched together, and merged into one and
  reopened from bytes (every live id survives).

### 3. Real data, independent oracle: wiki-1m.v5.idx is exact on every workload (held up)

`engine-review-a/examples/verify_real.rs` reads the corpus prefix itself (row id = line number, ASCII
whitespace terms, as `lab build` does), builds the queries as `lab bench` does (or/and: sorted distinct words;
phrase and span-phrase: words as given; span: each line as OR, AND and phrase), and computes every query's
count and top 1000 without the crate (f32 per-term BM25 from f32 idf/k1+1/k1(1-b)/k1 b/avgdl, f64 sum in
order of first appearance, one rounding, ties to the lower id). Then compares the kernel's `count` and pruned
`top_k` for k = 1, 2, 10, 100, 1000 bit for bit.

    engine-review-a/target/release/examples/verify_real indexes/lab/wiki-1m.v5.idx \
      data/lab/paradedb-wikipedia.txt 1000000 data/lab/paradedb-wikipedia.queries.tsv

Result (56 s, 340 MB RSS): token total 319,247,745 = the index's; and / or / phrase 302 queries each,
span-and / span-or / span-phr 300 each: 0 count mismatches, 0 top-k mismatches in 9,030 top-k lists.

Note on the evidence offered for C1: `examples/lab.rs:176` sets `exact = mode == "count" || ...`, so the
"exact" column printed for every count row is hard-coded true, and for top rows it compares pruned with the
kernel's own exhaustive path on the first 50 queries only (same matching and scoring code). The lab column
is no evidence for counts, match sets or phrases; the check above is.

### 4. Collection commit rewrite under injected failures: holds (held up), one wart

`engine-review-a/round2/collection_r2.rs` (included into `src/collection.rs` of the scratch tree only, to reach
the snapshot): 16 seeds x 220 random steps of add / delete (assigned, unassigned, uncommitted, committed) /
commit / commit made to fail / crash (drop + reopen) / commit + reopen. A failing commit is made by putting a
directory where its temporary file goes: `MANIFEST.tmp`, or `<n>.seg.tmp` and `<n>.del.tmp` for n from the
collection's next file number + 0..3 on (so it fails at its first segment, a later segment, a merge, or a
deleted-rows file). The model decides "committed" by whether the MANIFEST changed. After every step:
`len`, the live ids physically stored == the model, no id stored twice, segments hold increasing id ranges,
verify; every 5th step 5 random queries against the oracle (check_views) and Collection::top_k/count.

    cd engine-review-a && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --lib collection_r2 -- --nocapture

Result: 558 commits reached the MANIFEST, 513 failed before it (130 of those followed by a crash), 160 plain
crashes; 0 model violations, 0 failures in 3,370 oracle checks. The staged / unsaved logic keeps failed
commits' rows and deletes, in id order, through retries, later adds and crashes.

Wart (minor): 77 of the 558 commits returned Err *after* the MANIFEST was written, because
`remove_unreferenced` (collection.rs:191, 279) failed on a name it owns. `an_error_after_the_commit_point`:
a directory `77.seg` in the collection makes every commit return `Operation not permitted` although its rows
are committed and visible, and `Collection::open` fails until the directory is removed. The doc
(collection.rs:7, "A commit that fails keeps its adds and deletes for the next one") does not cover an
error after the commit point: a caller that re-adds rows on error duplicates them.

### 5. build_file: one builder failing is handled; a worker that panics hangs the build (finding)

`engine-review-a/round2/build_r2.rs` (included into the scratch `src/lib.rs`):
- `some_workers_fail`: the 2nd builder call returns Err, 3 threads, 2,000-byte batches: build_batched returns
  "second builder fails" and removes `<path>.parts`. OK.
- `a_worker_that_panics`: the builder closure panics, 2 threads, 1,000-byte batches of 50,000 rows:
  `build_batched` has not returned after 30 s. Both workers die; the feeder blocks for ever in
  `send.send(..)` (lib.rs:581) on the full bounded queue, so `std::thread::scope` never gets to join and
  propagate the panic. The round-1 fix (workers keep draining after an Err, lib.rs:553-558) covers errors,
  not panics.

    cd engine-review-a && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --lib build_r2 -- --nocapture
    -> [r2-build] a worker panics: build_file has not returned after 30 s (hung)

### 6. Real data at 2M Wikipedia and 5M MS MARCO: exact too (held up)

Same tool as entry 3:

    verify_real indexes/lab/msm-5m.v5.idx data/lab/msmarco-5000000.txt 5000000 data/lab/msmarco-5000000.queries.tsv
    verify_real indexes/lab/wiki-2m.v5.idx data/lab/paradedb-wikipedia.txt 2000000 data/lab/paradedb-wikipedia.queries.tsv

- msm-5m: 5,000,000 rows, 287,852,881 tokens; 2,400 queries (and/or/phrase 500 each, span x3 300 each):
  0 count mismatches, 0 mismatches in 12,000 top-k lists (k = 1, 2, 10, 100, 1000). 131 s, 528 MB RSS.
- wiki-2m: 2,000,000 rows, 625,972,000 tokens; 1,806 queries: 0 count mismatches, 0 mismatches in 9,030
  top-k lists. 83 s, 588 MB RSS.

### 7. Merges and batched builds still byte-identical to one builder (held up)

Round-1 `review_a.rs` ported as `engine-review-a/round2/merge_r2.rs` (in-crate; `ids()` -> `id(row)`; the
mixed-positions case now expects merge to refuse, as fixed): 240 merges, 240 merge_to, 140 merges of merges,
240 merges dropping excluded rows, 70 mixed-order merges, all byte-identical to a fresh build of the live
rows; 148 mixed-positions merges refused; 160 batched builds (110 in more than one batch, 0-7 threads) all
byte-identical to one builder (C4's "byte-identical" holds). 214 s.

Side observation (minor): `merge` accepts an exclusion bitset of the wrong length that queries refuse:
`degenerate_merges` passes a 1-word bitset for a 200-row segment; `count` returns InvalidInput, `merge`
returns Ok with 136 rows (rows 64..199 kept, as if not deleted). lib.rs:428 treats missing words as live;
`prepare` (lib.rs:377) checks the length, `merged` does not.

### 8. from_bytes robustness with inferred column widths (held up, one weakening)

Round-1 `review_a_robust.rs` (entry 1) still passes: every truncation refused, every header bit flip refused
at open, every section bit flip caught by verify (0 undetected harmful), 0 panics inside from_bytes, 0 hangs
on 400 hostile headers with valid checksums. Readers index plain slices, so a crafted file panics, never reads
out of bounds.

New, `engine-review-a/tests/review_r2_hostile.rs`: rewrite the header's row count (header CRC fixed) of a
valid file. Doubling, quartering, +1 or 0 rows are refused ("not 2, 4 or 8 bytes a row" / "inconsistent
sizes"). Halving it is accepted for segments of at most 64 rows: lengths (2 bytes a row) are re-read as 4
bytes a row and ids (4) as 8, the block-length section still has one entry, and verify passes (the sections
are untouched). Such a file opens as 5 rows where 10 were written; count(a) = 10, top_k(a) = []. Format 3
(fixed widths) refused it. Only a crafted header can do this (the header CRC catches accidents), and a crafted
file can lie in other ways too, so I list it as a weakening, not a finding. Cheap guard: check that
`total_len == sum(dl)`, or record the widths in the header flags.

    cd engine-review-a && CARGO_HOME=/Volumes/ExternalData/XDG/cargo cargo test --test review_r2_hostile -- --nocapture

### 9. Real data, query trees: exact (held up)

`verify_real` with `TREES=1 ONLY=trees`: from each span of 3+ distinct leading words (a b c), five trees
the lab never runs: `(a OR b) AND NOT c`, `"a b" OR c`, `a AND NOT "b c"`, `"a b" AND c`,
`(a AND c) OR (b AND NOT a)`; the oracle evaluates the tree per row and scores the positive terms present.

    TREES=1 ONLY=trees verify_real indexes/lab/wiki-1m.v5.idx data/lab/paradedb-wikipedia.txt 1000000 data/lab/paradedb-wikipedia.queries.tsv

wiki-1m: 1,355 tree queries (271 per shape): 0 count mismatches, 0 mismatches in 6,775 top-k lists (83 s).
msm-5m: 1,360 tree queries (272 per shape): 0 count mismatches, 0 mismatches in 6,800 top-k lists (121 s).

### 10. Real data, two segments with average lengths 40 and 558, a seventh of rows excluded: exact (held up)

`verify_real` with `SPLIT=100 EXCL=7`: builds (with `build_file`, 4 threads) a segment of the 1M-prefix rows
shorter than 100 words (460,963 rows, average length 40.0) and one of the rest (539,037 rows, average 558.1;
the collection's is 319.2, so the short segment's bound bytes are used scaled up 8x), excludes every row whose
line number % 7 == 3 (142,857 rows, still counted in the statistics, as the kernel documents), and checks
both segments together against the oracle.

    SPLIT=100 EXCL=7 verify_real engine-review-a/target/r2-split-wiki1m data/lab/paradedb-wikipedia.txt \
      1000000 data/lab/paradedb-wikipedia.queries.tsv

1,806 queries: 0 count mismatches, 0 mismatches in 9,030 top-k lists (122 s, 1.3 GB peak RSS, during the build).

Trees on the same two segments (`TREES=1 ONLY=trees SPLIT=100 EXCL=7`): 1,355 queries, 0 count mismatches,
0 mismatches in 6,775 top-k lists.

### 11. Lexicon offsets are 32-bit with no guard (finding, minor; code reading)

seg.rs:1018 `self.heads.push(self.bytes.len() as u32)` (group starts, `lex_heads: Arr<u32>`, seg.rs:1034);
seg.rs:170 `m.pos |= (*pos as u64) << (32 * i)` packs two lexicon offsets of an inline term's positions into
one u64, unpacked at seg.rs:1226 as two u32s. Nothing checks that the lexicon stays under 4 GiB (Builder::add
checks rows and distinct terms < 2^32, seg.rs:1679-1700). Past 4 GiB, group starts wrap, so lookups
decode entries at wrong offsets (garbage metas, panics or a missing term), and inline terms' positions are
read from wrong places (phrases wrong). Headroom on the benchmark data: lexicons are 26 MB (1M Wikipedia),
38 MB (2M), 19 MB (5M MS MARCO), ~15 bytes a term, so ~280M distinct terms in one segment; text with unique
tokens (ids, hashes in log lines), where every row adds terms of df 1 whose positions live in the lexicon,
reaches that at around 10^8 rows, and build_file / Collection merges make one segment. Not testable within
this machine's memory budget. Fix: u64 group starts and positions offsets, or refuse to build past 4 GiB.

## Summary

C1 held up. Nothing I tried produced a wrong count, match set, phrase match or top-k (ids and f32 bits):
- synthetic, independent oracle: 64,339 query checks in the ported round-1 suites (fuzz 58,410, adversarial
  5,929, plus manyterms) and 15,173 in the new ones (thresholds/stretches 9,967, escapes 1,386, columns 450,
  collection with failing commits 3,370), each count + match set + top-k at 3-5 values of k + Cursor;
- real data, independent corpus-scan oracle: wiki-1m, wiki-2m, msm-5m (all lab workloads, 6,012 queries),
  trees on wiki-1m and msm-5m (2,715), and a two-segment 1:14 average-length split of wiki-1m with exclusions
  (3,161): every count and every top-k list for k = 1, 2, 10, 100, 1000 exact, 0 mismatches.
All five round-1 bugs are fixed.

Findings (none breaks C1):
1. major: the lab's "exact" column, offered as C1 evidence, is hard-coded true for count rows
   (examples/lab.rs:176) and for top rows compares the kernel with itself on 50 queries.
2. minor: build_file hangs for ever when a worker panics (entry 5).
3. minor: Collection::commit can return Err after its commit point; a directory named like a segment makes
   every commit "fail" after committing and makes open fail (entry 4).
4. minor: merge accepts an exclusion bitset of the wrong length that queries refuse, and keeps the rows past
   its end (entry 7).
5. minor: 32-bit lexicon offsets with no guard (entry 11).
