# Feature gaps: ParadeDB pg_search and PlanetScale TIN vs bitbm25 / pg_bitbm25

Researched 2026-12-03 from first-party sources only: ParadeDB docs (pg_search 0.27.1) plus its
GitHub source, and PlanetScale's TIN docs, blog and changelog (TIN 1.0.4 to 1.0.6). Our side comes
from `bitbm25/README.md` and `bitbm25/pg/README.md` on `main`. Every competitor claim links to the
page it comes from; link labels are defined in [Sources](#5-sources).

**A correction to the brief:** "Lead" is not TIN's query engine. TIN's query language is
**TINQL**. Lead is a separate AGPL-3.0 extension for CI and local development only. It accepts the
same SQL and TINQL as TIN, but every search is a full table scan, and PlanetScale calls it
"intentionally unsuitable for production workloads" ([ps-overview], [ps-lead-blog], [lead-repo]).
TIN's own source is not public: `github.com/planetscale/tin` returns 404.

**Pages that could not be read:** none. No PlanetScale page documents synonyms, n-gram or CJK
tokenizers, aggregations/facets, snippets (best-fragment extraction), constant scoring,
disjunction-max or more-like-this. In the matrix these show as "no (not documented)", meaning
the docs never mention them, not that a page says they are absent.

---

## 1. Top gaps, ranked by how much a typical Postgres BM25 user would miss them

| # | Gap in pg_bitbm25 | Who has it | Core already has it? |
|---|---|---|---|
| 1 | Phrase queries (`"fuji apple"`). A hyphenated word such as `wi-fi` is also a phrase in TIN, so pg_bitbm25 refuses it today | ParadeDB, TIN | yes (positions, phrases) |
| 2 | Several search predicates per table: multi-column search, `==>` under SQL `OR`, one score combined across columns | ParadeDB, TIN | n/a (pg planner/executor work) |
| 3 | Highlighting and snippets | ParadeDB (snippets, offsets), TIN (whole-text highlight) | yes (`highlight`, `snippet`) |
| 4 | Prefix, wildcard, fuzzy and regex terms | ParadeDB, TIN | yes (all four); TIN's `A TO B` term range is missing |
| 5 | Boosts (`^N`) and minimum-should-match (`AT LEAST n OF`) | TIN (both), ParadeDB (boost; min-should-match only in undocumented legacy builder) | no |
| 6 | Parallel index build and parallel query | ParadeDB, TIN | partial (threaded build/merge in core; no pg integration) |
| 7 | Postgres partitioned tables | ParadeDB, TIN | n/a (pg work; external statistics are on an unmerged branch) |
| 8 | Proximity: `NEAR/N`, `THEN/N`, phrase slop | ParadeDB, TIN | no (positions exist, operators don't) |
| 9 | Richer analysis: n-gram/edge n-gram (autocomplete), CJK dictionary tokenizers, ICU, synonyms, index-time stopwords | ParadeDB; TIN has only the same two tokenizers we have | stopwords only |
| 10 | Filters, sorting and aggregates inside the index: non-text fields, `ORDER BY field LIMIT`, facets | ParadeDB | no |
| 11 | Scoring controls: `k1`/`b` at query time, `max_score`, score explanation, TIN's dense-term elision | TIN; ParadeDB has score explanation | no (`k1`/`b` are baked into bounds) |

---

## 2. Feature matrix

Cells: **yes / no / partial / unknown**. "n/a" means the feature belongs to the host, not the
library. The two right-hand columns come from `bitbm25/README.md` (core) and
`bitbm25/pg/README.md` (pg); the section is named where it helps.

### Analysis and index options

| Feature | ParadeDB | TIN | bitbm25 core | pg_bitbm25 |
|---|---|---|---|---|
| Unicode (UAX #29) word tokenizer | yes, default `unicode_words` [pdb-unicode] | yes, default `unicode` [ps-indexes] | yes, `standard` | yes, `unicode` |
| Whitespace tokenizer | yes [pdb-whitespace] | yes [ps-indexes] | yes | yes |
| Other tokenizers (simple, literal, literal_normalized, regex_pattern, source_code) | yes [pdb-tok], [pdb-literal], [pdb-regex-tok], [pdb-source] | no; only `unicode`/`whitespace` [ps-indexes] | no | no |
| N-gram / edge n-gram | yes [pdb-ngram], [pdb-edge] | no [ps-indexes] | no | no |
| ICU tokenizer | yes [pdb-icu] | no [ps-indexes] | no | no |
| CJK dictionary tokenizers (Jieba, Lindera zh/ja/ko), Traditional/Simplified conversion | yes [pdb-jieba], [pdb-lindera], [pdb-cjk] | no (not documented) | no; CJK split into single characters | no; multi-ideograph words refused ("Limits this round") |
| Case folding on/off | yes [pdb-lower] | yes [ps-indexes] | yes | yes |
| Accent folding | yes, `ascii_folding` [pdb-ascii] | yes [ps-indexes] | yes | yes |
| Snowball stemming | yes, 20 languages incl. Czech, Polish [pdb-stem] | yes, 18 languages [ps-indexes] | yes, 18 | yes, 18 (same codes as TIN) |
| Index-time stopwords | yes, 15 languages, several at once [pdb-stop] | partial: `score_stop_words` affects scoring only [ps-indexes] | yes, `stop=` (NLTK, 18) | no (not exposed) |
| Long-token policy | `remove_long` / `remove_short` [pdb-len] | `max_token_bytes` plus `long_tokens` = split/truncate/discard [ps-indexes] | `maxtoken`, split | `max_token_bytes`, split only |
| Emoji / grapheme policy | kept; `remove_emojis` option [pdb-unicode] | `graphemes` = emoji/retain/discard [ps-indexes] | emoji as terms | emoji as terms (fixed) |
| `position_gaps` (preserve/collapse) | unknown | yes [ps-indexes] | partial: stopwords take no position (phrases) | no |
| Synonyms | yes, Solr-format rules table + `pdb.expand` [pdb-syn] | no (not documented) | no | no |
| Search-time tokenizer different from index-time | yes, `search_tokenizer` [pdb-searchtok] | no; one pipeline [ps-indexes] | partial (host passes the analyzer) | no |
| Tokenizer preview function | yes, `paradedb.tokenize`, casts [pdb-sqlfn] | yes, `tin.tokenize` [ps-functions] | yes (`Analyzer`) | no |
| Per-index `k1`, `b` | yes, per field; k1 0-100 [pdb-create] | yes; k1 0-10000 [ps-indexes] | yes; k1 0-1000 | yes; k1 0-1000 |
| `k1`/`b` change without rebuild / per query | no (set in index) [pdb-create] | yes: `ALTER INDEX SET` without rebuild, `tin.score(ctid, k1=>, b=>)` [ps-indexes], [ps-scoring] | no (baked into bounds) | no (REINDEX required) |
| Segment/maintenance options | `mutable_segment_rows`, `layer_sizes`, `background_layer_sizes`, `target_segment_count` [pdb-config] | `initial_segment_count`, `target_segment_count`, `max_mutable_segment_size`, `max_merged_segment_size`, `dead_percent_threshold` (0.5) [ps-indexes] | n/a | `max_mutable_segment_size`, `dead_percent_threshold` (0.2) |

### Columns and data types

| Feature | ParadeDB | TIN | bitbm25 core | pg_bitbm25 |
|---|---|---|---|---|
| Several columns in one index | yes (one index per table; 32+ via composite types) [pdb-create], [pdb-composite] | no; one column per index [ps-limits] | no (no fields) | no |
| Search several columns in one query, combined score | yes [pdb-schema] | yes, one `==>` per column, `tin.score` sums them [ps-shapes] | no | no ("One `==>` per table") |
| Search predicate under SQL `OR` | yes [pdb-score] | yes [ps-operator], [ps-shapes] | n/a | no |
| Query text from another table (`LATERAL`) | unknown | yes [ps-shapes] | n/a | no |
| `==> ANY(array)` | n/a | yes [ps-operator] | n/a | no |
| JSON/JSONB | yes, all sub-fields indexed automatically [pdb-json] | partial: expression index on `data->>'k'` [ps-indexes] | n/a | partial: expression indexes work |
| Text arrays | yes [pdb-arrays] | no; `text`/`citext` only [ps-indexes] | n/a | no |
| Numeric/date/bool/uuid fields with filter pushdown into the scan | yes [pdb-filter] | partial: probes btree indexes alongside the search [ps-shapes] | no | no |
| Range types (`int4range`, ...) | yes, `pdb.range_term` [pdb-rangeterm] | no | no | no |
| Partial and expression indexes | yes [pdb-partial], [pdb-expr] | yes [ps-indexes] | n/a | yes |
| Columnar storage for fast fields | yes [pdb-columnar] | no | no | no |

### Query operators

| Feature | ParadeDB | TIN | bitbm25 core | pg_bitbm25 |
|---|---|---|---|---|
| AND / OR / NOT, grouping | yes: SQL boolean plus `\|\|\|`, `&&&`, `pdb.parse` [pdb-match], [pdb-parser] | yes [ps-tinql] | yes | yes |
| Any-of / all-of lists | yes, `\|\|\|` / `&&&` [pdb-match] | yes, `[a b]`, `ALL OF [...]` [ps-tinql] | yes (`parse_tin`) | yes |
| Exact (unanalyzed) term, term sets | yes, `===`, `pdb.term_set` [pdb-term] | partial: `MATCHES` regex is unfolded [ps-tinql] | partial (`/regex/`) | no |
| Phrase | yes, `###` [pdb-phrase] | yes [ps-tinql] | yes, with positions | no |
| Phrase slop / word gaps | yes, `pdb.slop(n)` [pdb-phrase] | yes: `"a b"~N`, `_` gap, `[b c]` per-position alternatives [ps-tinql] | no | no |
| Phrase prefix | yes, `pdb.phrase_prefix` (max_expansions 50) [pdb-phraseprefix] | partial: wildcards inside phrases not documented | no | no |
| Regex phrase | yes, `pdb.regex_phrase` [pdb-regexphrase] | unknown | no | no |
| Proximity, unordered/ordered | yes, `##` / `##>`, `prox_regex`, `prox_array` [pdb-prox] | yes, `NEAR/N`, `THEN/N`, `WITHIN` [ps-tinql] | no | no |
| Span relations, positional filters (`ENCLOSES`, `IN FIRST N WORDS`) | no (not documented) | yes [ps-tinql] | no | no |
| Prefix | yes, fuzzy prefix and phrase prefix [pdb-fuzzy] | yes, `appl*` [ps-tinql] | yes, `inter*` | no |
| Wildcards `*` `?` anywhere | partial: through regex [pdb-regex] | yes [ps-tinql] | yes | no |
| Fuzzy | yes, distance 0-2, prefix, transposition cost [pdb-fuzzy] | yes, `~N`, `~P:N`; `~1` locks the first character, a swap costs 2 [ps-tinql] | yes, 1-2; a swap costs 1 by default, `Query::Fuzzy` can lock a prefix | no |
| Regex over terms | yes [pdb-regex] | yes, `MATCHES` [ps-tinql] | yes, `/re/` | no |
| Term-dictionary range `A TO B` | unknown (not documented for text) | yes [ps-tinql] | no | no |
| Minimum-should-match | partial: `paradedb.boolean(..., minimum_should_match)` exists in source but is left out of the current docs [pdb-src-builders], [pdb-sqlfn] | yes, `AT LEAST N OF`, `AT LEAST N% OF` [ps-tinql] | no | no |
| Boost | yes, `pdb.boost`, -2048 to 2048 [pdb-relevance] | yes, `^N`, 0 to 10000 [ps-tinql] | no | no |
| Constant score | yes, `pdb.const` [pdb-relevance] | no (not documented) | no | no |
| Disjunction max | partial: `paradedb.disjunction_max` in source only [pdb-src-builders] | no (not documented) | no | no |
| More like this | yes [pdb-mlt] | no (not documented) | no | no |
| Match all / exists | yes, `pdb.all`, `pdb.exists` [pdb-all], [pdb-sqlfn] | match-all `*` [ps-tinql] | no | no |
| End-user query-string parser | yes, Tantivy syntax with fields, `lenient`, `conjunction_mode` [pdb-parser] | yes, TINQL, plus `tin.maybe_quote` [ps-functions] | yes (`Query::parse`, `parse_tin`) | partial (TINQL subset) |

### Scoring and top-k

| Feature | ParadeDB | TIN | bitbm25 core | pg_bitbm25 |
|---|---|---|---|---|
| BM25 score function | `pdb.score(col) -> float4` [pdb-score], [pdb-sqlfn] | `tin.score(ctid) -> real` [ps-functions] | yes (f64 sums) | `bitbm25.score(ctid)` |
| Score every query term | yes (no elision documented) | `tin.full_score`; the default `tin.score` drops terms in ≥10% of rows [ps-scoring] | yes | yes |
| Dense-term elision (`dense_ratio`, `term_add`, `term_replace`) | no | yes [ps-scoring] | no (README: "not yet") | no |
| Max score for normalization | no (not documented) | yes, `tin.max_score` [ps-scoring] | no | no |
| Score explanation | yes, `pdb.explain_score` [pdb-score] | partial: `tin.score_inspect` lists the scored terms and weights [ps-scoring] | no | no |
| Pruned top-k by score | yes; `disjunction_pruning` = wand/maxscore, `pnorms` [pdb-config], [pdb-fastbm25] | yes, block-max [ps-v106] | yes, block-max, exact | yes |
| Secondary sort keys inside the top-k scan | yes, indexed tiebreakers, up to 3 `ORDER BY` columns [pdb-topk] | yes [ps-scoring] | no (ties always go to the lower id) | unknown (not documented) |
| Top-N by a non-score field (`ORDER BY rating LIMIT`) | yes [pdb-topk] | no (not documented) | no | no |
| Scores summed across joined tables | yes [pdb-score] | yes [ps-shapes] | n/a | partial ("one scored scan a query") |
| Documented top-k exactness guarantee | not stated | not stated (says "the same row gets the same score however the query is executed") [ps-overview] | yes, bit for bit | yes |

### Counting, aggregation, highlighting, hybrid

| Feature | ParadeDB | TIN | bitbm25 core | pg_bitbm25 |
|---|---|---|---|---|
| `count(*)` answered in the index | yes, via aggregate pushdown and `bitmap_postings`; exact by default, `raw` mode approximate [pdb-agg], [pdb-bitmap] | yes, exact [ps-overview], [ps-ops] | yes | yes, exact |
| Aggregations (terms, histogram, percentiles, ...) | yes, SQL and Elasticsearch-style `pdb.agg` [pdb-agg] | no (not documented) | no | no |
| Facets alongside top-k in one query | yes [pdb-facets] | no (not documented) | no | no |
| Highlight the whole text with tags | partial: snippets, with `max_num_chars` [pdb-hl] | yes, `tin.highlight`, `$QUERY_PART`/`$QUERY_LABEL`, ANSI [ps-hl] | yes, `highlight` (byte ranges) | no |
| Best-fragment snippets | yes, `pdb.snippet`, `pdb.snippets` (limit/offset/sort_by) [pdb-hl] | no (not documented) | yes, `snippet` (one) | no |
| Highlight byte offsets | yes, `pdb.snippet_positions` [pdb-hl] | no (not documented) | yes | no |
| Highlight marks only the spans that matched (phrases, relations) | not stated; fuzzy not supported [pdb-hl] | yes [ps-hl] | yes (phrases) | no |
| Hybrid with vectors | yes: own vector index plus a documented RRF SQL pattern [pdb-rrf] | partial: pgvector beside TIN, fused in the application [ps-overview] | no | partial (score usable in SQL; not documented) |

### Scale, operations, platform

| Feature | ParadeDB | TIN | bitbm25 core | pg_bitbm25 |
|---|---|---|---|---|
| Parallel index build | yes, `max_parallel_maintenance_workers` [pdb-perf-build] | yes, workers bounded by `maintenance_work_mem` [ps-ops] | yes (`build(threads=)`, threaded merges) | no |
| Parallel query | yes, plus MPP joins/aggregates [pdb-arch], [pdb-config] | yes, one worker per segment [ps-ops] | n/a | no |
| Postgres partitioned tables | yes [pdb-limits] | yes; BM25 statistics are per partition [ps-limits] | n/a | no |
| Partitioning inside the index (`partition_by`, segment pruning) | yes, beta [pdb-partition] | no | no | no |
| Sharding | yes, Citus [pdb-citus] | GA on Neki, PlanetScale's sharded Postgres [ps-tin-blog] | no | no |
| Index served on physical streaming replicas | Enterprise only; Community needs a REINDEX after failover [pdb-guarantees], [pdb-ha] | yes, exact results [ps-limits], [ps-ops] | n/a | yes |
| Logical replication subscriber | yes, PG 17+ [pdb-logical] | unknown | n/a | untested |
| `CREATE INDEX` / `REINDEX CONCURRENTLY` | yes [pdb-reindex] | yes [ps-indexes] | n/a | not documented |
| Integrity check | `pdb.verify_index` [pdb-sqlfn] | `tin.fsck` [ps-functions] | `verify` | `bitbm25.verify` |
| Build progress | `pg_stat_progress_create_index`, build summary NOTICE [pdb-create] | no (not documented) | n/a | no |
| Background merging | yes [pdb-config] | yes, `tin.index_maintenance_mode` [ps-settings] | no (merges run inside `commit`) | partial (VACUUM-driven) |
| Postgres versions | 15+ [pdb-ext] | 17, 18 on PlanetScale [ps-versions]; Lead 17, 18 [ps-start] | n/a | 17, 18 |
| `shared_preload_libraries` needed | yes [pdb-ext] | n/a (managed) | n/a | no |
| Required companion extension | pgvector, since 0.25.0 [pdb-ext] | none documented | none | none |
| Where it runs | self-hosted (AGPL-3.0) or Cloud/Enterprise [pdb-enterprise] | PlanetScale only; source not public; Lead for CI [ps-overview], [lead-repo] | anywhere (MIT/Apache-2.0) | self-hosted |

---

## 3. Per-gap notes

"Cheap" means the core already does it and pg_bitbm25 only has to expose it. "Expensive" means new
engine or planner work.

**1. Phrases. Cheap to moderate.** TINQL `"a b c"` matches adjacent words in order. Its extras are
`_` (any one word), `[b c]` (alternatives per position) and `"a b"~N` (up to N extra words)
[ps-tinql]. TIN also turns a hyphenated word into a phrase, `wi-fi` → `"wi fi"`, so supporting
phrases removes pg_bitbm25's current refusal of such words [ps-tinql]. ParadeDB has `###` with
`pdb.slop` [pdb-phrase]. The core already stores positions optionally and runs ranked phrases,
scoring a phrase as the AND of its words, as TIN does (core README, "Text and queries"). pg needs
to build segments with positions, including the pending-list segment, and to parse TIN's phrase
syntax. `_`, per-position alternatives and `~N` tolerance are new engine work.

**2. Several predicates per table. Moderate to expensive, all in pg.** TIN puts one index on each
column and combines `title ==> ... AND/OR body ==> ...`, with `tin.score` summing BM25 over the
columns that matched. Boosting one column's query is its way of weighting fields [ps-shapes],
[ps-start]. ParadeDB sums per-field clause scores within one index [pdb-schema]. In pg_bitbm25 this
is planner and executor work (several scans, or one fused scan over several indexes). The core
needs no change, since each index is its own `Search`.

**3. Highlighting and snippets. Cheap.** `tin.highlight(text[, begin, end, query])` wraps exactly
the spans that produced the match. If `query` is left out, it takes the `==>` predicate from the
statement. Tags can carry `$QUERY_PART`/`$QUERY_LABEL` placeholders, and there is an ANSI
variant [ps-hl]. ParadeDB offers `pdb.snippet`, `pdb.snippets` (limit, offset, sort by score or
position) and `pdb.snippet_positions` (byte offsets); it does not highlight fuzzy matches [pdb-hl].
The core's `highlight`/`snippet` need only the row text and the index's analyzer (core README,
"Highlights and snippets"). A SQL function that takes an explicit query is cheap. Finding the
query from the statement's `==>`, as TIN does, is moderate pg work.

**4. Prefix, wildcard, fuzzy, regex. Cheap; term ranges are a small engine change.** TINQL forms:
`appl*`, `p?ach`, `*house`, `term~N` (first character locked; adjacent swaps cost two edits),
`term~P:N`, `MATCHES re` (not folded), and `A TO B` / `* TO B` term ranges [ps-tinql]. With a
stemmer, wildcard, fuzzy and range literals are matched against the stored stems unstemmed
[ps-indexes]. ParadeDB caps fuzzy distance at 2 and can make a transposition cost 1 [pdb-fuzzy].
The core has all four pattern kinds, and `Query::Fuzzy` can lock a prefix and count a swap as two
edits, which is what TIN means (core README). pg needs TINQL parsing and a decision on the core's
16-pattern / 8,192-term limits. TIN documents no such limit; ParadeDB's are `max_expansions` and
`paradedb.max_term_set_size`. `A TO B` is new, but cheap over a sorted lexicon.

**5. Boost and minimum-should-match. Expensive.** TIN has `expr^N` (0 to 10000; an explicit `^`
also keeps a dense term in the score) and `AT LEAST N OF` / `AT LEAST N% OF` [ps-tinql],
[ps-scoring]. ParadeDB has `::pdb.boost` (-2048 to 2048) and `::pdb.const` [pdb-relevance].
Minimum-should-match exists in its source as `paradedb.boolean(must, should, must_not,
minimum_should_match)`, but the current docs leave it out [pdb-src-builders], [pdb-sqlfn]. The
core has neither (core README: boosts and minimum-should-match "don't exist yet"). A boost scales
a term's bounds linearly, so block-max pruning stays exact. Minimum-should-match needs its own
pruned iterator.

**6. Parallel build and scan. Moderate to expensive, pg.** TIN creates one segment per core at
build (`initial_segment_count`), and a query uses up to one worker per segment [ps-indexes],
[ps-ops]. ParadeDB builds with `max_parallel_maintenance_workers` and parallelises Top K and
aggregates [pdb-perf-build], [pdb-arch]. The core already builds and merges on several threads
(core README: Python `build(threads=)`, "Merges"). pg needs parallel-worker builds and a parallel
index scan that shares one top-k threshold.

**7. Partitioned tables. Moderate, pg.** TIN accepts queries on the parent when every partition
has an index. Its BM25 statistics are per partition, so ordering by score across partitions mixes
scores from different corpora [ps-limits]. ParadeDB says it "supports partitioned tables"
[pdb-limits]. Matching TIN's per-partition behaviour is pg planner work only. Global statistics
would need the core's externally supplied collection statistics, which sit on an unmerged branch.

**8. Proximity and spans. Expensive.** TIN has `NEAR/N`, `THEN/N`, `(…) WITHIN N`, span relations
(`ENCLOSES`, `ENCLOSED BY`, `OVERLAPPING`, `BEFORE`, `AFTER`) and positional filters
(`IN FIRST N WORDS`, `IN LAST N%`, `IN WORDS X TO Y`). Every expression yields spans [ps-tinql].
ParadeDB has `##`/`##>` with regex and array operands, which TIN's own comparison table rates
"Limited" [pdb-prox], [ps-overview]. The core stores positions but has no span algebra (core
README: proximity "doesn't exist yet"). This is the largest single item of engine work.

**9. Analysis breadth. Stopwords cheap; the rest engine work.** ParadeDB has 13 tokenizers,
including n-gram and edge n-gram (autocomplete, typically paired with `search_tokenizer`), ICU,
Jieba, Lindera and source code. Its filters are lowercase, stemmer (20 languages), stopwords (15,
several at once), ASCII folding, alphanumeric-only, token length and trim. It also has synonyms
through a rules table [pdb-tok], [pdb-searchtok], [pdb-syn]. TIN has only `unicode` and
`whitespace`, the same as us, and no index-time stopwords [ps-indexes]. So for TIN compatibility
nothing here is a gap. Against ParadeDB, `stop=` is already in the core, and exposing it is cheap.
N-grams, CJK dictionaries and synonyms are new analyzer work.

**10. Filters, sorting and aggregates in the index. Expensive, architectural.** ParadeDB is a
covering index with a columnar store. It pushes numeric, date, bool, uuid and literal-text filters
into the scan, runs `ORDER BY <field> LIMIT` top-N, and does SQL plus Elasticsearch-style
aggregates and facets next to a top-k [pdb-filter], [pdb-topk], [pdb-agg], [pdb-facets]. The
tradeoff: one ParadeDB index per table, and adding or removing a column needs a REINDEX
[pdb-create], [pdb-limits]. TIN instead combines with btree indexes [ps-shapes]. Copying TIN's
approach (bitmap-style combination with other indexes) is the cheaper path for pg_bitbm25.

**11. Scoring controls. Mixed.** TIN offers `k1`/`b` per query or through `ALTER INDEX` without
a rebuild; dense-term elision through `dense_ratio`, `term_add` and `term_replace`;
`score_stop_words`; `tin.full_score`; `tin.max_score`; and `tin.score_inspect` [ps-scoring],
[ps-indexes]. ParadeDB offers `pdb.explain_score` [pdb-score]. Query-time `k1`/`b` is expensive
for us: the core bakes them into each segment's bounds (core README). `max_score` is cheap (the
best score of the scan). `tokenize`/`maybe_quote` are cheap. Elision and `score_stop_words` need
the core to match terms without scoring them, a small engine change. Note: pg_bitbm25 promises
the same *rows* as Lead. TIN's default `tin.score` leaves out terms found in ≥10% of rows, and
returns 0.0 for every row of a tiny table [ps-scoring]. pg_bitbm25 scores every term, which is
`tin.full_score`'s rule. Scores will therefore differ from default `tin.score` on common terms.

---

## 4. Things we have that the competitors' docs show they lack or limit

- **Index on physical streaming replicas, without a paid edition.** ParadeDB Community does not
  physically replicate its index. After failover the promoted server needs a REINDEX before it can
  be queried, and replicas serving the index require Enterprise [pdb-guarantees], [pdb-ha],
  [pdb-enterprise]. pg_bitbm25 WAL-logs its pages and works on streaming replicas (pg README).
  TIN also works on replicas [ps-limits].
- **No `shared_preload_libraries` and no pgvector dependency.** ParadeDB requires both since
  0.25.0 [pdb-ext]. pg_bitbm25 loads when an index is first opened (pg README, "Install").
- **Self-hostable, permissive licence.** TIN runs only on PlanetScale. Its comparison table lists
  ParadeDB as not available there [ps-overview]. Its CI stand-in, Lead, scans the whole table and
  is not for production [ps-start], [ps-lead-blog]. ParadeDB Community is AGPL-3.0
  [pdb-enterprise]. bitbm25 is MIT/Apache-2.0.
- **Scores computed in f64.** ParadeDB's `pdb.score` returns `float4` [pdb-sqlfn], and its docs
  mention "minor `float4` rounding" [pdb-schema]. TIN's `tin.score` returns `real` [ps-functions].
  The core adds scores and bounds in f64 (core README, "Exactness").
- **Not confirmed as an absence, only unclaimed:** neither competitor documents that pruned top-k
  equals exhaustive scoring with deterministic ties, which the core guarantees. ParadeDB and TIN
  both tell users to add a tiebreaker column for stable order [pdb-score], [ps-scoring]. The
  pg_bitbm25 benchmark (pg README) measured pg_search's top-10 at 0.962-0.968 agreement with
  exact BM25. That is our measurement, not their documentation.
- **Shared limitations (not advantages):** all three count deleted rows in BM25 statistics until
  VACUUM rewrites a segment [pdb-score], [ps-scoring]. ParadeDB documents that RLS-hidden rows
  shape scores [pdb-score], as pg_bitbm25 does. `count(*)` in the index is exact in TIN and in
  ParadeDB's default mode, so it is no differentiator.

---

## 5. Sources

ParadeDB (docs at `www.paradedb.com/docs`, to which `docs.paradedb.com` redirects):

[pdb-create]: https://www.paradedb.com/docs/reference/indexing/create-index
[pdb-composite]: https://www.paradedb.com/docs/reference/indexing/indexing-composite
[pdb-json]: https://www.paradedb.com/docs/reference/indexing/indexing-json
[pdb-arrays]: https://www.paradedb.com/docs/reference/indexing/indexing-arrays
[pdb-expr]: https://www.paradedb.com/docs/reference/indexing/indexing-expressions
[pdb-partial]: https://www.paradedb.com/docs/reference/indexing/indexing-partial
[pdb-columnar]: https://www.paradedb.com/docs/reference/indexing/columnar
[pdb-partition]: https://www.paradedb.com/docs/reference/indexing/partition-by
[pdb-fastbm25]: https://www.paradedb.com/docs/reference/indexing/faster-bm25-queries
[pdb-bitmap]: https://www.paradedb.com/docs/reference/indexing/bitmap-postings
[pdb-schema]: https://www.paradedb.com/docs/reference/indexing/schema-modeling
[pdb-tok]: https://www.paradedb.com/docs/reference/tokenizers/overview
[pdb-unicode]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/unicode
[pdb-whitespace]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/whitespace
[pdb-literal]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/literal
[pdb-regex-tok]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/regex
[pdb-source]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/source-code
[pdb-ngram]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/ngrams
[pdb-edge]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/edge-ngrams
[pdb-icu]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/icu
[pdb-jieba]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/jieba
[pdb-lindera]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/lindera
[pdb-cjk]: https://www.paradedb.com/docs/reference/tokenizers/available-tokenizers/chinese-compatible
[pdb-searchtok]: https://www.paradedb.com/docs/reference/tokenizers/search-tokenizer
[pdb-syn]: https://www.paradedb.com/docs/reference/tokenizers/synonyms
[pdb-lower]: https://www.paradedb.com/docs/reference/token-filters/lowercase
[pdb-ascii]: https://www.paradedb.com/docs/reference/token-filters/ascii-folding
[pdb-stem]: https://www.paradedb.com/docs/reference/token-filters/stemming
[pdb-stop]: https://www.paradedb.com/docs/reference/token-filters/stopwords
[pdb-len]: https://www.paradedb.com/docs/reference/token-filters/token-length
[pdb-match]: https://www.paradedb.com/docs/reference/full-text/match
[pdb-term]: https://www.paradedb.com/docs/reference/full-text/term
[pdb-phrase]: https://www.paradedb.com/docs/reference/full-text/phrase
[pdb-prox]: https://www.paradedb.com/docs/reference/full-text/proximity
[pdb-phraseprefix]: https://www.paradedb.com/docs/reference/full-text/phrase-prefix
[pdb-regexphrase]: https://www.paradedb.com/docs/reference/full-text/regex-phrase
[pdb-fuzzy]: https://www.paradedb.com/docs/reference/full-text/fuzzy
[pdb-regex]: https://www.paradedb.com/docs/reference/full-text/regex
[pdb-rangeterm]: https://www.paradedb.com/docs/reference/full-text/range-term
[pdb-mlt]: https://www.paradedb.com/docs/reference/full-text/more-like-this
[pdb-parser]: https://www.paradedb.com/docs/reference/full-text/query-parser
[pdb-all]: https://www.paradedb.com/docs/reference/full-text/all
[pdb-topk]: https://www.paradedb.com/docs/reference/full-text/top-k
[pdb-score]: https://www.paradedb.com/docs/reference/full-text/score
[pdb-relevance]: https://www.paradedb.com/docs/reference/full-text/relevance-tuning
[pdb-hl]: https://www.paradedb.com/docs/reference/full-text/highlight
[pdb-filter]: https://www.paradedb.com/docs/reference/filtering/indexed
[pdb-agg]: https://www.paradedb.com/docs/reference/aggregates/overview
[pdb-facets]: https://www.paradedb.com/docs/reference/aggregates/facets
[pdb-rrf]: https://www.paradedb.com/docs/reference/hybrid/rrf
[pdb-citus]: https://www.paradedb.com/docs/reference/sharding/citus
[pdb-sqlfn]: https://www.paradedb.com/docs/reference/sql-functions
[pdb-config]: https://www.paradedb.com/docs/reference/configuration
[pdb-arch]: https://www.paradedb.com/docs/concepts/architecture
[pdb-guarantees]: https://www.paradedb.com/docs/concepts/guarantees
[pdb-limits]: https://www.paradedb.com/docs/concepts/limitations
[pdb-ext]: https://www.paradedb.com/docs/operate/deploy/self-hosted/extension
[pdb-ha]: https://www.paradedb.com/docs/operate/deploy/self-hosted/high-availability
[pdb-enterprise]: https://www.paradedb.com/docs/operate/deploy/enterprise
[pdb-logical]: https://www.paradedb.com/docs/operate/deploy/logical-replication/getting-started
[pdb-reindex]: https://www.paradedb.com/docs/operate/index-maintenance/reindexing
[pdb-perf-build]: https://www.paradedb.com/docs/operate/performance-tuning/create-index
[pdb-src-builders]: https://github.com/paradedb/paradedb/blob/main/pg_search/src/api/builder_fns/paradedb.rs

- [pdb-create] https://www.paradedb.com/docs/reference/indexing/create-index (index creation, BM25 parameters, one index per table, build progress)
- [pdb-sqlfn] https://www.paradedb.com/docs/reference/sql-functions (full function list; legacy `paradedb.*` builders deliberately left out)
- [pdb-config] https://www.paradedb.com/docs/reference/configuration (GUCs and per-index options)
- [pdb-src-builders] https://github.com/paradedb/paradedb/blob/main/pg_search/src/api/builder_fns/paradedb.rs (`boolean` with `minimum_should_match`, `disjunction_max`, `const_score`)
- Every other `pdb-*` label resolves to the URL in the definitions above. All pages fetched as Markdown from `https://www.paradedb.com/docs/llms.txt`.

PlanetScale TIN:

[ps-overview]: https://planetscale.com/docs/postgres/search
[ps-start]: https://planetscale.com/docs/postgres/search/get-started
[ps-tinql]: https://planetscale.com/docs/postgres/search/tinql
[ps-scoring]: https://planetscale.com/docs/postgres/search/scoring
[ps-hl]: https://planetscale.com/docs/postgres/search/highlighting
[ps-ops]: https://planetscale.com/docs/postgres/search/operations
[ps-indexes]: https://planetscale.com/docs/postgres/search/reference/indexes
[ps-operator]: https://planetscale.com/docs/postgres/search/reference/operator
[ps-functions]: https://planetscale.com/docs/postgres/search/reference/functions
[ps-shapes]: https://planetscale.com/docs/postgres/search/reference/sql-shapes
[ps-limits]: https://planetscale.com/docs/postgres/search/reference/limitations
[ps-settings]: https://planetscale.com/docs/postgres/search/reference/settings
[ps-versions]: https://planetscale.com/docs/postgres/cluster-configuration/versions
[ps-tin-blog]: https://planetscale.com/blog/introducing-tin
[ps-v106]: https://planetscale.com/blog/tin-v106
[ps-lead-blog]: https://planetscale.com/blog/introducing-lead
[lead-repo]: https://github.com/planetscale/lead

- [ps-overview] https://planetscale.com/docs/postgres/search (features; comparison table with ParadeDB; hybrid with pgvector)
- [ps-tinql] https://planetscale.com/docs/postgres/search/tinql (the whole query language)
- [ps-indexes] https://planetscale.com/docs/postgres/search/reference/indexes (all `WITH` options, stemmer codes)
- [ps-scoring] https://planetscale.com/docs/postgres/search/scoring (`tin.score`, `full_score`, `max_score`, `score_inspect`, dense-term elision, visibility)
- [ps-limits] https://planetscale.com/docs/postgres/search/reference/limitations (one column per index, partitioned tables, size, replicas)
- [ps-tin-blog] https://planetscale.com/blog/introducing-tin (2026-09-16: GA on Postgres and Neki; design notes)
- [ps-v106] https://planetscale.com/blog/tin-v106 (2026-10-08: stemming, block-max top-k with tiebreakers)
- [ps-lead-blog] https://planetscale.com/blog/introducing-lead (2026-09-17: Lead is a full-scan CI stand-in)
- [lead-repo] https://github.com/planetscale/lead (AGPL-3.0). `github.com/planetscale/tin` returns 404: TIN source is not public.
- Changelog https://planetscale.com/changelog/tin-text-search (2026-09-16) adds nothing beyond the above.
- TIN version on PlanetScale: 1.0.4 per https://planetscale.com/docs/postgres/extensions

Ours: `/Volumes/ExternalData/repos/bitbm25/README.md`, `/Volumes/ExternalData/repos/bitbm25/pg/README.md`
(`main`, commit 741d794).
