# tantivy-lab: Tantivy as its authors run it

`bench/engines/tantivy_.py` calls Tantivy through tantivy-py, which wraps every search in a
`MultiCollector`. That scores every match, so its "top-10" numbers measure an exhaustive scan,
not Tantivy's block-max WAND. This binary calls Tantivy 0.27 from Rust with its own collectors:
`TopDocs::with_limit(k).order_by_score()` (block-max WAND for unions, block-max pruning for
intersections) and `Count`.

It reads the same inputs as bitbm25's `lab` tool (`lab/export.py` writes them) and prints the same
table, so the two can be compared line by line, and query by query with `DUMP=<file>`:

```bash
cargo build --release   # CARGO_HOME=/Volumes/ExternalData/XDG/cargo on this machine
target/release/tantivy-lab build ../../data/lab/paradedb-wikipedia.txt 1000000 ../../indexes/tantivy-native/wiki-1m
target/release/tantivy-lab bench ../../indexes/tantivy-native/wiki-1m ../../data/lab/paradedb-wikipedia.queries.tsv 5
```

Index settings match bitbm25's lab indexes: one text field, whitespace tokenizer (the corpus is
already normalized), frequencies and positions, no stored or fast fields, merged into one segment.
Queries: `or` is a `BooleanQuery` of `Should` term queries, `and` of `Must` ones, `phrase` a
`PhraseQuery`; each `span` line runs as all three. Scores differ slightly from exact BM25 because
Tantivy stores lengths as one-byte fieldnorms, and its phrase score is BM25 of the phrase's own
frequency where bitbm25 scores a phrase as the AND of its words (as TIN does); the work done is
comparable, the rankings are not identical.

Timings are each query's best of `reps` passes; instructions and cycles per query come from one pass
(`proc_pid_rusage`, macOS only).
