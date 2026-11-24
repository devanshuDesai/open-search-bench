# Feature-parity matrix: PlanetScale TIN vs ParadeDB pg_search vs the bitbm25 kernel

Research date: 2026-11-20. Versions pinned: TIN docs as published on 2026-11-20 (blog posts cover v1.0.2
to v1.0.6; the PlanetScale extensions page lists `tin 1.0.4`), ParadeDB docs 0.27.0, local ParadeDB
source at commit `383176d` (2026-11-17, workspace version 0.26.0) and its Tantivy fork at `bac3b26`
(2026-11-17). Both products ship weekly, so every row below needs a re-check before it is quoted publicly.

Conventions used in every table:

- Evidence tag after a claim: `[v:KEY]` verified (I read the primary source and it says this),
  `[l:KEY]` likely (secondary source or strong inference), `[u]` unverified. Keys are resolved in
  section 5 (Sources).
- Priority: **P0** = needed for basic parity and to run the published benchmarks; **P1** = expected by
  serious users; **P2** = long tail.
- Kernel primitive codes (what the kernel must grow to support the feature):

| Code | Primitive | Exists today? |
|---|---|---|
| K0 | 64-row bitmap blocks, exact BM25, AND/OR/NOT, COUNT by popcount, best-first cursor, excluded-rows bitset | yes [v:K1,K2] |
| POS | token positions per (term, row), 0-based, with a gap policy | no |
| SPAN | span (interval) algebra over POS: phrase, ordered/unordered proximity, width, containment | no |
| LEX | lexicon enumeration: seek-ceil over the sorted lexicon driven by a prefix / wildcard / regex / Levenshtein automaton | no (binary search only [v:K2]) |
| WOR | wide-OR executor: union of 10^2 to 10^5 terms' block bitmaps, constant or blended score | partly (OR exists, not sized for it) |
| SCORE | scoring set decoupled from match set (weights, elision, constant, max-combiner, runtime k1/b) | no (score = sum over positive terms [v:K1]) |
| FLD | several fields in one row space (field-qualified terms, per-field lengths and statistics) | no |
| COL | block-aligned columnar values with per-block min/max (fast fields, zone maps) | no |
| DOC1 | single-document evaluator over re-analyzed text (recheck, highlight, mutable tail, oracle) | partly (`Query::matches` for boolean [v:K3]) |
| FWD | forward index (row to its terms) | no |
| ANA | analyzer pipeline feature | partly [v:K4] |
| MUT | mutable segment with read-your-writes | no (commit writes a segment [v:K1]) |
| IDMAP | ascending host-id column with range lookup (ctid page to row range) | partly (ids ascending, 8 B/row, no range API [v:K2]) |
| HOST | host integration only (Postgres AM, planner, WAL); kernel needs at most an API hook | n/a |

## 1. Summary

1. The two competitors are complementary, not equivalent. TIN is a text-only index (one text column per
   index) with a very rich positional query language (TINQL: phrases with gaps, ordered/unordered
   proximity, eight span relations, positional filters, wildcard, fuzzy, regex, term ranges, AT LEAST N
   OF, boosts) and delegates filters, sorting and aggregation to Postgres [v:T1,T3,T7,T10]. ParadeDB is a
   covering index (text + scalar + JSON + vector columns) with a narrower positional language but filter
   pushdown, top-k by field, facets, aggregates, join pushdown and 13 tokenizers [v:P1,P2,P19,P32,P33].
   "All the same features as both" is therefore the union: about 120 checklist rows below.
2. Eight kernel primitives unlock almost all of it (section 2.10). In feature-count order:
   POS+SPAN (13 rows, including the P0 phrase benchmark), SCORE (12), LEX+WOR (9), COL (9), ANA (14
   small rows), FLD (5), DOC1 (5), IDMAP+MUT (the P0 operational rows).
3. The published benchmark is narrower than the feature list and more hostile than our current tests:
   1,254 texts of 1 to 15 words (mean 8.4), sampled verbatim from the corpus with stopwords, each run as
   conjunction, disjunction and phrase, top-10 and COUNT, 8 clients, index about twice shared_buffers,
   optionally with 1,000 UPDATE/s [v:T13,T14,BC]. The trace file is on this machine [v:BC].
4. TIN's headline numbers use approximate scoring by default: terms in at least 10% of documents are
   left out of the BM25 sum ("dense-term elision") [v:T4,T14]. Exact scoring (`tin.full_score`) is 1.3x
   to 2.8x slower [v:T14]. ParadeDB measured that 47.8% of benchmark queries return at least one
   different top-10 document under elision [v:PB1]. Our exact kernel must be compared against TIN_FULL
   (85 QPS disjunction, 501 conjunction, 386 phrase on 8 x86 vCPUs at 150M docs [v:T14]) and must also
   offer an elision mode so the default-vs-default comparison can be run.
5. Three TIN features that look like host work actually constrain the kernel format: per-query k1/b
   overrides (our bounds bake k1 and b in [v:K1]; a closed-form bound transform fixes this, section 3,
   idea 3), exact COUNT under MVCC (needs page-to-row-range lookup, idea 6), and bounded top-k with
   secondary sort keys (needs ties exposed or sort columns in the index).
6. Highlighting needs no index support in either product: TIN's `tin.highlight(text, ..., query)` runs
   standalone on any text [v:T5,T9] and Tantivy's snippet generator re-tokenizes the document
   [v:PS3]. A single-document evaluator gives us highlighting, recheck and a differential-test oracle
   in one piece of code (idea 2).

## 2. Findings

### 2.1 What each competitor is (numbers and sources)

| Aspect | TIN | ParadeDB pg_search |
|---|---|---|
| Vendor, licence | PlanetScale, closed source, GA 2026-09-16, hosted only [v:T13]. Open "Lead" stand-in (AGPL-3.0) scans the heap, for CI only [v:T16] | ParadeDB, AGPL-3.0 Community plus Enterprise [v:P37] |
| Engine | Own engine. Postings keyed by Postgres `ctid`: 256-bit page-level bitmaps plus per-page offset bitmaps; terms occurring once are not bitmaps [v:T13] | Tantivy fork (BP128 postings, FST dictionary, 1-byte fieldnorms) plus DataFusion for joins/aggregates [v:P34,PB1,PS3] |
| Bits per posting | about 1 (frequent), about 7 (medium), up to 25 (rare) [v:T13] | n/a |
| Index scope | one text column or expression per index; multi-column `USING tin (a,b)` not supported [v:T7,T11] | one index per table covering all searchable, filterable and sortable columns; only one ParadeDB index per table [v:P24,P36] |
| Query interface | `col ==> 'TINQL string'` [v:T8] | operators `\|\|\|` `&&&` `===` `###` `##` `##>` and `@@@` with `pdb.*` builders or a Tantivy query string [v:P1] |
| Segments | n immutable segments at build (default = available parallelism), mutable segments for writes folded after 4 MiB or 16,384 docs, background merge; merges reuse bitmaps without renumbering [v:T7,T13] | LSM of Tantivy segments; mutable segment of 1,000 rows by default; merge layers 100KB to 10GB [v:P3,P34,P40] |
| Common-term handling | dense-term elision at query time, default ratio 0.10; `tin.full_score` for exact [v:T4] | exact BM25 with WAND or MaxScore pruning (`paradedb.disjunction_pruning = auto\|wand\|maxscore`), optional index-time stopwords [v:P3,PB1] |
| Document length | not documented [u] | 1 byte, 256 buckets (`FIELD_NORMS_TABLE`) [v:PS3]; optional per-term copy `pnorms=true` costs about 1 byte per distinct term per document, measured +9% on HN and 52.1 to 67.3 GB (+29%) on Stack Exchange [v:P26,PB1,T14] |
| Bitmap postings | native | added in 0.26.2 for terms in more than 10% of documents; halved p99 of Wikipedia COUNT [v:P27,PB2] |

### 2.2 The published benchmark, precisely (this defines P0)

Corpus and schema: Stack Exchange questions and answers, 85 GB, 150M documents [v:T13]; table
`documents(id TEXT NOT NULL, body TEXT NOT NULL)`, index on `body` only; ParadeDB index is
`USING bm25 ((body::pdb.unicode_words('pnorms=true'))) WITH (target_segment_count=8, partition_by='ctid')`
followed by `VACUUM (ANALYZE)` and `CHECKPOINT` [v:BC].

Query trace (file on this machine, `stackexchange/k6/queries.json` [v:BC]): 1,254 texts, token-count
buckets nearly uniform over 2..15 (75 to 102 texts each) plus 7 single-word texts, mean 8.42 words. Texts
are verbatim corpus substrings ("and it", "i forgot this but this is a better answer than mine and the
equivalents to", "sea insertado un registro verifica la cantidad que tienes y asi"). The file states: "No
tokenization, case folding, stemming, or stopword filtering" [v:BC]. Each text runs three ways (3,762
queries [v:T13 errata]):

```sql
-- top-k (ParadeDB form; <op> is |||, &&& or ###)           [v:BC]
SELECT id, body, pdb.score(id) AS score FROM documents WHERE body <op> $1 ORDER BY score DESC LIMIT 10;
-- count
SELECT count(*) FROM documents WHERE body <op> $1;
-- TIN forms                                                 [v:BC,T10]
SELECT id, body, tin.score(ctid) AS score FROM documents
 WHERE body ==> 'thank AND you AND jeff AND this AND worked' ORDER BY score DESC LIMIT 10;
 --             'thank OR you OR jeff OR this OR worked'   |   '"thank you jeff this worked"'
```

Environment: AWS i7i.8xlarge (5th-gen Xeon, AVX-512) and i8g (Graviton4); Postgres 18.6 in a container
with 8 vCPUs; 32 GB RAM in the launch post, 64 GB with CPU pinning in the v1.0.6 post; `shared_buffers`
24 GB, `maintenance_work_mem` 24 GB, `max_parallel_workers` 8; ParadeDB Benchmarker (k6) on the same
host; 8 concurrent clients [v:T13,T14,PB1,BC].

Results, TIN v1.0.6 vs ParadeDB 0.26.0, top-10, read-only, clean VACUUM, index about 2x shared_buffers
[v:T14]. "TIN" = default elision, "TIN_FULL" = exact scoring.

| Workload | Engine | x86 QPS | x86 p99 | x86 MB/query | ARM QPS | ARM p99 |
|---|---|---|---|---|---|---|
| conjunction | TIN / TIN_FULL / ParadeDB | 842 / 501 / 169 | 57 / 117 / 253 ms | 21 / 34 / 44 | 594 / 336 / 142 | 94 / 195 / 278 ms |
| disjunction | TIN / TIN_FULL / ParadeDB | 236 / 85 / 65 | 132 / 331 / 532 ms | 31 / 106 / 128 | 143 / 58 / 45 | 243 / 548 / 684 ms |
| phrase | TIN / TIN_FULL / ParadeDB | 514 / 386 / 166 | 120 / 157 / 327 ms | 28 / 37 / 73 | 381 / 284 / 122 | 202 / 246 / 415 ms |
| mixed | TIN / TIN_FULL / ParadeDB | 413 / 180 / 98 | 119 / 275 / 442 ms | 27 / 59 / 81 | 265 / 125 / 79 | 218 / 444 / 548 ms |

Other published numbers:

- Elision speedup inside TIN (same table): 1.68x conjunction, 2.78x disjunction, 1.33x phrase, 2.29x
  mixed (computed from [v:T14]).
- Updates (launch post, v1.0.2 vs ParadeDB 0.25.2, 32 GB): target 1,000 UPDATE/s for 10 minutes. Mixed
  top-10: TIN 199 to 172 QPS with 271,398 updates completed (452/s); ParadeDB 7.9 to 6.0 QPS with
  193,487. Disjunction: TIN 148 to 125 QPS (270,279 updates); ParadeDB 17 to 2.2 QPS (185,584) [v:T13].
- COUNT, Stack Exchange mixed: TIN 179 QPS, p99 438 ms, 97 MB/query; ParadeDB 0.25.2 10 QPS [v:T13].
- COUNT disjunction, Wikipedia (8.0 GB corpus, fits in memory): TIN 10,260 QPS, p99 2 ms, 1.7 MB/query;
  ParadeDB 0.25.2 291 QPS [v:T13]. After ParadeDB's count work (their run, TIN 1.0.4 on a PlanetScale
  M-640): disjunction 6,731 vs 5,081 QPS, conjunction 7,969 vs 4,371, phrase 3,251 vs 1,436 [v:PB2].
- Build: TIN 8m10s, 50.7 GB index, 32 GB RAM (about 306k docs/s, 173 MB/s of text, computed);
  ParadeDB 19m20s, 52.1 GB, needed 64 GB; pg_textsearch 26m49s, 41.5 GB, 128 GB; GIN 2h09m, 28.0 GB
  [v:T13]. Index size is 60% of corpus for TIN with positions (computed).
- Filtered shapes where ParadeDB leads (HN 28.7M docs, their run): COUNT with numeric filter 777 vs 78
  QPS, top-10 with numeric filter 820 vs 71, top-10 newest-first 378 vs 17 [v:PB2].

Our kernel for reference (project brief, not re-measured here): Apple M4, 4.64M-doc Wikipedia, one
thread: top-10 OR 1,433 QPS, top-10 AND 1,574, COUNT OR 4,089; index 3.1 GB without positions.

### 2.3 Matrix A: query types

Legend: T = TIN, P = ParadeDB. "yes*" = expressible by composing other operators.

| # | Feature and exact semantics | T | P | Example SQL | Kernel | Pri |
|---|---|---|---|---|---|---|
| A1 | **Term.** One analyzed term. TIN bare terms go through the index analyzer [v:T3]. ParadeDB `===` takes the string as a finished token, no analysis, case-sensitive [v:P5] | yes | yes | `body ==> 'apple'`; `description === 'running'` | K0 | P0 |
| A2 | **Disjunction (match any).** TIN `a OR b` or `[a b c]` (whitespace-separated alternatives) [v:T3]. ParadeDB `\|\|\|` tokenizes the string with the field's tokenizer, any token matches [v:P4] | yes | yes | `body ==> 'apple OR grape'`; `description \|\|\| 'running shoes'` | K0 | P0 |
| A3 | **Conjunction (match all).** TIN `a AND b`; juxtaposition means AND (`apple grape`) [v:T3]. ParadeDB `&&&` [v:P4]. Our parser ORs adjacent words [v:K1], a dialect difference | yes | yes | `body ==> 'juicy AND apple'`; `description &&& 'running shoes'` | K0 | P0 |
| A4 | **Exclusion.** TIN only `A AND NOT B`; NOT never stands alone; `-term` is not negation [v:T2,T3]. ParadeDB: SQL `NOT`, `must_not`, parser `-term` [v:P14,PS1] | yes | yes | `body ==> 'apple AND NOT peel'` | K0 | P0 |
| A5 | **Nesting and precedence.** TIN precedence loose to tight: OR, AND, AND NOT, positional filters, relations, proximity, WITHIN, boost, primary; left-associative [v:T3] | yes | yes | `'A OR B THEN/5 C AND D'` = `A OR ((B THEN/5 C) AND D)` | K0 + parser | P0 |
| A6 | **Match all.** TIN standalone `*` [v:T3]; ParadeDB `pdb.all()`, parser `*`; used to force index execution of filters and aggregates [v:P15,P32] | yes | yes | `WHERE id @@@ pdb.all()` | all-rows bitmap minus excluded | P0 |
| A7 | **Match none / empty input.** TIN: zero-token input matches nothing; `""` and `[]` are parse errors [v:T8]. ParadeDB `pdb.empty()` [v:P2] | yes | yes | `body ==> ''` returns 0 rows | K0 (`Or([])` [v:K3]) | P0 |
| A8 | **Minimum should match.** TIN `AT LEAST N OF [..]`, `AT LEAST N% OF [..]`, `ALL OF [..]` [v:T3]. ParadeDB `Boolean{minimum_should_match}` exists in the query enum, not in the v2 operator docs [v:PS1] | yes | legacy | `body ==> 'AT LEAST 2 OF [a b c d]'` | per-block bit-sliced counter over masks | P2 |
| A9 | **Phrase.** Adjacent, ordered tokens. TIN `"fuji apple"` [v:T3]; ParadeDB `###`, tokenized with the field tokenizer [v:P6]. In the benchmark with 2 to 15 words [v:BC] | yes | yes | `body ==> '"fuji apple"'`; `description ### 'running shoes'` | POS, then verify rows surviving the bitmap AND | P0 |
| A10 | **Phrase with slop.** TIN `"a b"~N`: a total of up to N extra positions between the words, order kept (no transposition); combinable with exact gaps [v:T3,T18]. ParadeDB `::pdb.slop(n)`: extra word costs 1, transposition costs 2 [v:P6], the Lucene rule [v:E1] | yes | yes | `'"fuji apple"~2'`; `### 'shoes running'::pdb.slop(2)` | POS + SPAN | P1 |
| A11 | **Phrase with gaps and alternatives.** TIN `"big _ wolf"` (exactly one any-word; `__` two), `"big [bad large] wolf"` (per-position alternatives, each a full expression) [v:T3,T18]. ParadeDB only through `pdb.regex_phrase` [v:P9] | yes | partial | `body ==> '"big [bad large] wolf"'` | POS + SPAN | P2 |
| A12 | **Phrase prefix.** ParadeDB `pdb.phrase_prefix(ARRAY['running','sh'])`, prefix expanded to at most `max_expansions` = 50 terms in lexicographic order [v:P8]; parser `"big bad wo"*` [v:PS3]. TIN by composition `running THEN/0 sh*` [l:T3] | yes* | yes | `description @@@ pdb.phrase_prefix(ARRAY['running','sh'])` | POS + LEX + SPAN | P1 |
| A13 | **Unordered proximity.** TIN `A NEAR/N B`, N = max extra positions between, 0 = adjacent; the gap runs from the end of one span to the start of the other; one occurrence cannot satisfy two operands; chains group left to right [v:T3,T18]. ParadeDB `'a' ## N ## 'b'`; operands are finished tokens [v:P7] | yes | yes | `'peach NEAR/5 blossom'`; `description @@@ ('sleek' ## 1 ## 'shoes')` | POS + SPAN | P1 |
| A14 | **Ordered proximity.** TIN `A THEN/N B` [v:T3]; ParadeDB `##>` [v:P7] | yes | yes | `'fuji THEN/0 apple'`; `('sleek' ##> 1 ##> 'shoes')` | POS + SPAN | P1 |
| A15 | **Span width.** TIN `(A ... B) WITHIN N`: full match span at most N positions, both endpoints included [v:T3,T18]. ParadeDB only via chained distances [v:P7] | yes | partial | `'(citrus NEAR/5 melon) WITHIN 6'` | SPAN (low-pass) | P2 |
| A16 | **Proximity over sets and patterns.** ParadeDB `pdb.prox_array(...)`, `pdb.prox_regex(pattern, max_expansions=50)`, chaining [v:P7]. TIN operands are arbitrary expressions: `["big bad" house NEAR/2 brick]` [v:T3] | yes | yes | `(pdb.prox_array(pdb.prox_regex('sl.*'),'white') ## 1 ## 'shoes')` | POS + SPAN + LEX | P2 |
| A17 | **Span relations.** TIN `ENCLOSES`, `NOT ENCLOSES`, `ENCLOSED BY`, `NOT ENCLOSED BY`, `OVERLAPPING`, `NOT OVERLAPPING`, `BEFORE`, `AFTER` (these two compare start positions); every expression yields spans; in a negated relation the right side only filters and adds nothing to the score [v:T3,T18]. Map 1:1 to Elasticsearch interval filters [v:E3]. ParadeDB: none [l:T1] | yes | no | `'(security NEAR/10 threat) ENCLOSES critical'` | SPAN (minimal-interval algebra [v:R1,R2]) | P2 |
| A18 | **Positional filters.** TIN `IN FIRST N WORDS`, `IN FIRST N%`, `IN LAST N WORDS`, `IN LAST N%`, `IN MIDDLE N%`, `IN WORDS X TO Y` (0-based, inclusive) [v:T3]. ParadeDB: none | yes | no | `'apple IN FIRST 100 WORDS'` | POS + per-row position count | P2 |
| A19 | **Fuzzy term.** TIN `term~N`: Levenshtein N (insert, delete, substitute) with the first character locked; `term~P:N` locks P characters; adjacent swap costs 2; "start at ~2"; literal not stemmed; a literal that the tokenizer splits becomes a phrase whose last token is fuzzy [v:T3,T18]. ParadeDB `::pdb.fuzzy(n, prefix, transposition_cost_one)`: n at most 2, optional prefix mode, optional transposition cost 1 [v:P10]. Elasticsearch default is Damerau with max_expansions 50 [v:E2] | yes | yes | `'apple~2'`, `'apple~0:2'`; `description === 'shose'::pdb.fuzzy(2)` | LEX + WOR | P1 |
| A20 | **Prefix.** TIN `appl*` [v:T3]. ParadeDB via regex, fuzzy prefix, or edge-ngram indexing [v:P10,P11,P20] | yes | yes* | `body ==> 'appl*'` | LEX (range) + WOR | P1 |
| A21 | **Wildcard.** TIN `*` = 0+ chars, `?` = 1 char, anywhere including leading (`*house`, `*craft*`), escape with backslash; the literal is analyzed, then rewritten to an anchored regex and expanded against the term dictionary; prefix patterns scan only the prefix range [v:T3,T18]. ParadeDB via regex | yes | yes* | `body ==> 'p?ach'` | LEX + WOR | P1 |
| A22 | **Regex on terms.** TIN `MATCHES regex`, full-term, not case/accent folded [v:T3]. ParadeDB `pdb.regex()`, Rust regex syntax minus lazy quantifiers and word boundaries, executed against the FST [v:P11] | yes | yes | `'MATCHES peach.*'`; `description @@@ pdb.regex('key.*rd')` | LEX + WOR | P1 |
| A23 | **Regex phrase.** ParadeDB `pdb.regex_phrase(ARRAY['ru.*','shoes'], slop, max_expansions=16384)`, errors above the cap [v:P9]. TIN by composition [l:T3] | yes* | yes | `description @@@ pdb.regex_phrase(ARRAY['ru.*','shoes'])` | LEX + POS + SPAN | P2 |
| A24 | **Term set.** ParadeDB `=== ARRAY[..]`, `pdb.term_set`, SQL `IN (..)`; capped by `paradedb.max_term_set_size` = 262,144 [v:P5,P38]. TIN `[a b c]` or `==> ANY(ARRAY[..])` [v:T3,T8] | yes | yes | `description === ARRAY['shoes','running']` | WOR | P1 |
| A25 | **Lexicographic term range.** TIN `A TO B` inclusive, `* TO B`, `A TO *` [v:T3]. Tantivy parser `title:[a TO c}` [v:PS3] | yes | yes | `body ==> 'aardvark TO cat'` | LEX (range) + WOR | P2 |
| A26 | **Scalar range / equality / IN / BETWEEN filter.** ParadeDB pushes down int, float, numeric, date, time, timestamp(tz), uuid, bool comparisons [v:P31]. TIN: probes a btree alongside the text scan, or filters candidates [v:T10,T12] | host | yes | `WHERE description \|\|\| 'shoes' AND rating >= 4` | COL (or host filter through the excluded bitset) | P1 |
| A27 | **Range-typed columns.** ParadeDB `pdb.range_term(1)`, relations Intersects / Contains / Within over int4range etc. [v:P12] | no | yes | `weight_range @@@ pdb.range_term('(10,12]'::int4range,'Intersects')` | COL (two bounds) | P2 |
| A28 | **Exists / NULL tests.** ParadeDB `pdb.exists()`, `IS [NOT] NULL` pushdown [v:P2,P31] | host | yes | `WHERE rating IS NOT NULL AND id @@@ pdb.all()` | per-field presence bitmap | P1 |
| A29 | **Boost.** TIN postfix `^N`, N in [0, 10000] [v:T3]. ParadeDB `::pdb.boost(f)`, f in [-2048, 2048] [v:P17] | yes | yes | `name ==> 'fuji^1.5'`; `'shoes'::pdb.boost(2)` | SCORE | P1 |
| A30 | **Constant score.** ParadeDB `::pdb.const(x)` [v:P17]. TIN: none documented | no | yes | `description \|\|\| 'shoes'::pdb.const(1)` | SCORE | P1 |
| A31 | **Disjunction max.** ParadeDB `DisjunctionMax{disjuncts, tie_breaker}` in the query enum and the legacy `paradedb.disjunction_max()` builder [v:PS1,PS4]; not in the v2 `pdb.*` docs | no | legacy | `paradedb.disjunction_max(ARRAY[...], 0.3)` | SCORE (max combiner) | P2 |
| A32 | **More like this.** ParadeDB `pdb.more_like_this(key or JSON doc, fields, min_term_frequency, min/max_doc_frequency, max_query_terms=25)`; TF-IDF term selection; JSON fields unsupported [v:P13] | no | yes | `WHERE id @@@ pdb.more_like_this(3, ARRAY['description'])` | FWD, or DOC1 on heap text + df lookups, then OR | P2 |
| A33 | **Query-string language.** TINQL is TIN's only interface [v:T3]. ParadeDB `pdb.parse()` = Tantivy grammar (`field:term`, `+`/`-`, AND/OR, `"phrase"~slop`, `"pre fix"*`, ranges, `IN [..]`, `^boost`, `field:*`), `lenient`, `conjunction_mode` [v:P14,PS3] | yes | yes | `mock_items @@@ pdb.parse('description:(sleek shoes) AND rating:>3')` | front end to one AST | P1 |
| A34 | **Any-of-queries parameter.** TIN `==> ANY(ARRAY['apple','grape'])` [v:T8] | yes | n/a | as shown | HOST | P2 |
| A35 | **Synonyms.** ParadeDB 0.27 `pdb.expand('sofa', rule)` from a rules table, Solr syntax, equivalence and directed rules, multi-word terms matched as phrases, no reindex; caps 32 alternatives, 1,024 rules per key [v:P22,P3] | no | yes | `description \|\|\| (SELECT pdb.expand('sofa', rule) FROM shop_synonyms)` | query rewrite to OR / phrase groups | P2 |
| A36 | **Score filter.** ParadeDB `ScoreFilter{bounds}` [v:PS1]; TIN mentions `tin.score(ctid) < last_score` as plain SQL [v:T4] | SQL | yes | `WHERE ... AND pdb.score(id) > 2.0` | SCORE (initial threshold) | P2 |
| A37 | **Vector / hybrid.** ParadeDB native vector field (IVF, quantization, beta) and RRF in SQL [v:P30]; TIN defers to pgvector and client-side fusion [v:T1] | host | yes | RRF CTE over two ranked lists | HOST | P2 |
| A38 | **Arbitrary SQL predicates on candidates.** Both evaluate unindexed predicates per candidate; TIN keeps looking down the ranking to fill the limit [v:T10]; ParadeDB retries top-k with a larger fetch (`topk_retry_scale_factor` = 2) [v:P3] | yes | yes | `WHERE body ==> 'espresso' AND ups > 100 ORDER BY score DESC LIMIT 10` | K0 (cursor yields best-first until the host stops [v:K1]) | P0 |

### 2.4 Matrix B: scoring

| # | Feature and exact semantics | T | P | Example SQL | Kernel | Pri |
|---|---|---|---|---|---|---|
| B1 | **BM25.** Both rank by BM25 [v:T1,P16]. Tantivy: `idf * (1 + k1) * freq / (freq + k1 * (1 - b + b * dl / avgdl))` with `idf = ln(1 + (N - df + 0.5) / (df + 0.5))` [v:P16,PS3], the same idf our kernel uses [v:K2]. TIN says only "standard BM25 formula" [v:T14]; idf variant not documented [u] | yes | yes | `ORDER BY tin.score(ctid) DESC LIMIT 10` | K0 | P0 |
| B2 | **k1 and b.** TIN: per index `WITH (k1 = 1.2, b = 0.75)`, k1 in [0, 10000], b in [0, 1]; `ALTER INDEX ... SET (k1 = 1.5)` applies to the next query without a rebuild; per-query `tin.score(ctid, k1 => 3.2, b => 0.2)` [v:T4,T7]. ParadeDB: per field, tokenizer options `'k1=0.9','b=0.3'`, k1 in [0, 100] [v:P24]. Ours: per index at build, baked into the stored bounds, k1 in [0, 1000] [v:K1,K2] | yes | yes | as quoted | SCORE: bound transform (idea 3) | P0 defaults, P1 runtime |
| B3 | **Length normalization precision.** Tantivy: 1-byte fieldnorm, 256 buckets [v:PS3] (hence 0.96 overlap with exact top-10 in our harness, project brief). TIN: unknown [u]. Ours: exact u32 [v:K2] | ? | lossy | n/a | optional compat mode that reproduces the 256-bucket table | P2 |
| B4 | **Dense-term elision.** TIN `tin.score(ctid, dense_ratio => 0.10)`: a term with df at least ratio x N is left out of the sum unless boosted explicitly (`^1.0` counts); matching unchanged; a row with no scored term scores exactly 0.0; ratio above 1 disables; `tin.full_score` scores all terms; index option `score_stop_words` removes listed stored terms from scoring only [v:T4,T7] | yes | no | `ORDER BY tin.score(ctid, dense_ratio => 0.25) DESC` | SCORE (edit the scoring set) | P0 opt-in (needed to compare default vs default) |
| B5 | **Scoring-only term edits.** TIN `term_add` (extra scored terms, pinned against elision) and `term_replace` (scored set replaced), both analyzed with the index tokenizer [v:T4] | yes | no | `tin.score(ctid, term_add => ARRAY['espresso'])` | SCORE | P2 |
| B6 | **Best-score normalizer.** TIN `tin.max_score(ctid)` = highest score among the query's visible matches, same on every row [v:T4] | yes | no | `tin.score(ctid) / tin.max_score(ctid) AS relative` | top-1 on the same plan | P1 |
| B7 | **Cross-field score.** TIN: one index per column; `tin.score(ctid)` sums BM25 across all `==>` predicates on the relation; weight a column with `^N`; AND or OR between columns in SQL [v:T2,T10]. ParadeDB: per-field BM25 summed over clauses, `boost` casts [v:P16,P17]. DuckDB fts offers BM25F and best-fields [v:O4] | yes | yes | `WHERE title ==> 'espresso^2' AND body ==> 'grinder'` | FLD + SCORE | P1 |
| B8 | **Explain.** ParadeDB `pdb.explain_score(id)` returns jsonb with idf, frequency and field length per matched term [v:P16,P38]. TIN `tin.score_inspect(index, query, ...)` lists the terms and weights that would be scored [v:T4] | partial | yes | `SELECT * FROM tin.score_inspect('posts_body_tin','common^1.0 OR mid OR rare',0.25)` | explain API: per term (tf, dl, idf, weight) | P1 |
| B9 | **Ties and secondary keys.** TIN keeps the bounded top-k scan for `ORDER BY score DESC, created_at DESC, id LIMIT k` since v1.0.6; volatile keys, `WITH TIES` or non-constant LIMIT fall back to a Postgres Sort [v:T4,T14]. ParadeDB: tiebreaker columns must be indexed; at most 3 ORDER BY keys [v:P16,P19]. Ours: ties go to the lower id [v:K1] | yes | yes | as quoted | expose the tied group at rank k, or COL sort keys | P1 |
| B10 | **Scores in joins.** One score per relation, combined by the user; `LATERAL` top-k per outer row with the query text taken from the outer row [v:T10,P16] | yes | yes | `tin.score(p.ctid) + tin.score(a.ctid)` | HOST; kernel needs cheap per-query setup | P2 |
| B11 | **Statistics under deletes.** Both count deleted rows in N, df, avgdl until maintenance rewrites the segment [v:T4]; ours the same [v:K1] | yes | yes | n/a | K0 | P0 |
| B12 | **Phrase scoring.** Tantivy scores a phrase as one unit: tf = phrase count, with the field norm [v:PS3]. TIN scores terms: `tin.score_inspect` returns terms, elision is per term, and terms on the filtering side of `AND NOT` or a negated relation "add nothing to the score" [v:T4,T18]; so a phrase most likely filters while its words score individually [l:T18] | terms | phrase tf | n/a | SCORE: support both | P0 (must be fixed before the phrase benchmark) |
| B13 | **Scoring of wildcard / fuzzy / regex matches.** Tantivy fork: constant score per matched term (`ConstScorer`, `boost * automaton_score(state)`), no BM25 [v:PS3]. TIN: not documented [u] | ? | constant | n/a | WOR + SCORE | P1 |
| B14 | **Negative boosts.** ParadeDB allows down to -2048 [v:P17]; TIN's domain starts at 0 [v:T3] | no | yes | `'cheap'::pdb.boost(-1)` | SCORE (bounds with negative weights) | P2 |
| B15 | **Partitioned tables.** TIN scores per partition with that partition's statistics; cross-partition ordering mixes scales; some shapes are refused [v:T11] | caveat | per index | n/a | global-statistics override (ours already scores every segment with collection-wide statistics [v:K1]) | P2 |

### 2.5 Matrix C: analysis

| # | Feature | TIN | ParadeDB | Kernel today [v:K4] | Pri |
|---|---|---|---|---|---|
| C1 | Default tokenizer | `tokenizer = unicode`, Unicode word boundaries [v:T7] | `unicode_words`, UAX #29 [v:P20] | `standard`, UAX #29 | P0 done |
| C2 | Emoji and symbols | `graphemes = emoji` (default: emoji are terms), `retain`, `discard` [v:T7] | kept by default, `remove_emojis=true` [v:P20] | dropped (test: the rocket emoji yields no term) | P1 gap |
| C3 | Whitespace tokenizer | `tokenizer = whitespace`, combinable with the other options [v:T7] | `pdb.whitespace`, filters allowed, lowercases by default [v:P20,P21] | `whitespace`: ASCII whitespace, no filters allowed | P1 gap |
| C4 | Case folding | `case_folding = fold` (default) or `preserve` [v:T7] | `lowercase=true` default, can be disabled [v:P21] | always on in `standard`, never in `whitespace` | P1 option |
| C5 | Accent folding | `accent_folding = fold` (default) or `preserve` [v:T7] | `ascii_folding=true`, default off [v:P21] | always on (NFKD, strip marks) | P1 option; note the defaults differ between the two products |
| C6 | Stemming | Snowball via `rust_stemmers`, 18 languages (ar da nl en fi fr de el hu it no pt ro ru es sv ta tr), off by default, after lowercasing and before accent folding; wildcard, fuzzy and range literals are not stemmed [v:T7,T14] | 20 languages: the same 18 plus Czech and Polish [v:P21,PS2] | the same 18, same order of operations | P0 done; P2 two languages |
| C7 | Stopwords | never removed from the index; `score_stop_words` affects scoring only [v:T7] | `stopwords_language` for 15 languages, several at once, removed after lowercasing and before stemming; a custom `stopwords` list exists in the filter struct [v:P21,PS2] | `stop=<language>`, one language, NLTK lists | P1: custom list, several languages, scoring-only variant |
| C8 | Token length | `max_token_bytes = 256` (4..2692), `long_tokens = split` (default, on grapheme boundaries), `truncate`, `discard` [v:T7] | `remove_long` (default 255 bytes), `remove_short` [v:P21,P2] | no limit | P1 (robustness) |
| C9 | Position gaps | `position_gaps = preserve` (default) or `collapse` when analysis removes tokens [v:T7] | removed stopwords leave holes (Tantivy behaviour) [l:PS3] | no positions | P1 with POS |
| C10 | N-gram | none (wildcards instead) | `pdb.ngram(min,max)`, `prefix_only`, `positions=true` only when min = max; phrase over n-grams = exact substring match [v:P20] | none | P1 |
| C11 | Edge n-gram | none (prefix wildcard) | `pdb.edge_ngram(min,max,'token_chars=...')` plus a query-time tokenizer [v:P20,P23] | none | P1 |
| C12 | Keyword / literal | none (btree for exact match) | `literal` (no processing; default for uuid; required for text sort and aggregates), `literal_normalized` (one token plus filters) [v:P20] | none | P1 (needed with COL) |
| C13 | Regex tokenizer | none | `pdb.regex_pattern('...')` [v:P20] | none | P2 |
| C14 | Source-code tokenizer | none | `pdb.source_code`: also splits camelCase and snake_case [v:P20] | none | P2 |
| C15 | ICU | none | `pdb.icu` [v:P20] | none | P1 |
| C16 | CJK | Unicode segmentation only [l:T7] | `chinese_compatible`, `lindera(chinese\|japanese\|korean)` with `keep_whitespace`, `nfkc`, `reading_form`; `jieba` with `search_mode` and `chinese_convert` (t2s, s2t, tw2s, ...) [v:P20] | per-character Han via UAX #29 | P2 (P1 for CJK markets) |
| C17 | Alphanumeric-only and trim filters | none | `alpha_num_only=true`, `trim=true` [v:P21] | none | P2 |
| C18 | Several analyzers per column; query-time analyzer | one pipeline per index; second index on an expression [v:T7] | `alias=` fields, `search_tokenizer` index option (changeable without reindex), per-query cast `'x'::pdb.whitespace` [v:P23,P4] | analyzer passed by the host at build and at query time | P1 (FLD) |
| C19 | Tokenizer preview | `tin.tokenize(text, ...)` [v:T9] | `'text'::pdb.simple::text[]`, `paradedb.tokenize` [v:P20,P2] | `Analyzer::terms` | P1 (HOST) |
| C20 | Multi-token query words | `wi-fi` is searched as the phrase `"wi fi"`; fuzzy on it is an error [v:T3] | match operators tokenize, phrase operator keeps order [v:P4,P6] | becomes the AND of its terms [v:K1] | P1 with POS |
| C21 | Encoding | database must be UTF8 or SQL_ASCII [v:T2] | n/a | UTF-8 | P2 |
| C22 | Synonyms | none | query-time rules table [v:P22] | none | P2 |

### 2.6 Matrix D: result features

| # | Feature and exact semantics | T | P | Example SQL | Kernel | Pri |
|---|---|---|---|---|---|---|
| D1 | **Score column.** `tin.score(ctid)` / `pdb.score(id)`; both require a search predicate in the same query; TIN raises an error otherwise [v:T4,P16] | yes | yes | `SELECT id, tin.score(ctid) ...` | K0 | P0 |
| D2 | **Top-k by score.** Bounded scan for `ORDER BY score DESC LIMIT k` [v:T10,P19] | yes | yes | benchmark query | K0 | P0 |
| D3 | **Pagination.** LIMIT/OFFSET with a unique tiebreaker; TIN notes a score threshold cannot resume inside a tied group [v:T4] | yes | yes | `ORDER BY score DESC, id LIMIT 10 OFFSET 20` | resumable cursor (exists [v:K1]) plus keyset resume | P1 |
| D4 | **Exact COUNT from the index.** TIN: stored counts where no dead entries are known and the visibility map marks all rows visible; otherwise heap checks; exact on replicas [v:T1,T6,T13]. ParadeDB: aggregate custom scan, visibility-map shortcuts per segment, `pdb.agg(..., 'raw')` skips visibility (approximate) [v:P32,P35,PB2] | yes | yes | `SELECT count(*) FROM posts WHERE body ==> 'error OR fail'` | K0 popcount + IDMAP | P0 |
| D5 | **Highlight whole text.** TIN `tin.highlight(text [, begin_tag, end_tag, query])`: wraps exactly the spans that witnessed the match (for `a BEFORE b` only qualifying occurrences), whole original word for stemmed matches, merges overlapping matches, placeholders `$QUERY_PART` and `$QUERY_LABEL`; query defaults to the statement's `==>` predicate; works in DML RETURNING; `tin.highlight_ansi(text, wrap_to, query)` [v:T5] | yes | n/a | `SELECT tin.highlight(body, '<mark>', '</mark>') ...` | DOC1 | P1 |
| D6 | **Snippets.** ParadeDB `pdb.snippet(field, start_tag, end_tag, max_num_chars = 150)`, `pdb.snippets(..., limit = 5, offset, sort_by = score\|position)`, `pdb.snippet_positions()` (byte offsets); not supported for fuzzy [v:P18,P2] | no | yes | `SELECT pdb.snippet(description) ...` | DOC1 + fragment scorer | P1 |
| D7 | **Top-k by a column.** ParadeDB: all ORDER BY fields indexed (text via literal tokenizer and byte-order collation), LIMIT present, at most 3 keys, `lower()` is the only expression [v:P19]. TIN: Postgres sorts the matches (17 vs 378 QPS in ParadeDB's HN test [v:PB2]) | host | yes | `WHERE description \|\|\| 'shoes' ORDER BY rating LIMIT 5` | COL (block max as the pruning bound) | P1 |
| D8 | **Facets with top-k.** ParadeDB `pdb.agg('{"terms": ...}') OVER ()` returns the aggregate next to the top-k rows in one pass [v:P32] | no | yes | `SELECT id, pdb.agg('{"filter":"*"}') OVER () ... LIMIT 3` | COL + bitmap counts | P1 |
| D9 | **Aggregates.** ParadeDB pushes down COUNT, SUM, AVG, MIN, MAX, STDDEV, VARIANCE, BOOL_AND/OR, ARRAY_AGG, STRING_AGG, GROUP BY, HAVING, FILTER, and JSON aggregations: terms, filters, histogram, date_histogram, range, avg, cardinality, count, min/max, percentiles, stats, sum, top_hits; bucket cap 65,000 [v:P32,P3]. TIN: only count(*) is index-answered [v:T10] | count | yes | `SELECT rating, COUNT(*) ... GROUP BY rating` | COL; in OLAP hosts the engine does this | P1 basic, P2 rest |
| D10 | **Joins.** Both support SQL joins around search. ParadeDB pushes joins, sorts and limits into the index scan when all join, filter and sort columns are indexed (DataFusion plan, rank join, MPP) [v:P33,P3]. TIN: scores on both sides, LATERAL top-k per outer row [v:T10] | SQL | pushdown | see sources | HOST; kernel must be re-entrant and cheap to start | P1 SQL, P2 pushdown |
| D11 | **Parallel query.** TIN: one worker per segment, cost-based, also for count [v:T1,T6]. ParadeDB: parallel custom scans [v:P34]; for vector ORDER BY a top-k threshold is shared across segments and workers [v:P38] | yes | yes | n/a | shared atomic threshold across segments | P1 |
| D12 | **Planner integration.** Cost model, selectivity estimates, EXPLAIN details, warnings when a fast path is missed [v:T6,T12,P3] | yes | yes | `EXPLAIN (ANALYZE)` | exact or bounded cardinality API | P1 |
| D13 | **Index-only projection.** ParadeDB returns indexed columnar values without heap fetches for narrow projections [v:P3] | no | yes | n/a | COL | P2 |

### 2.7 Matrix E: data model

| # | Feature | TIN | ParadeDB | Kernel | Pri |
|---|---|---|---|---|---|
| E1 | Text columns | `text`, `citext`, or a text-producing expression [v:T7] | text, varchar | K0 | P0 |
| E2 | Several columns | one index per column, predicates combined in SQL, fused or factored execution [v:T7,T12] | one covering index per table, 32 columns (Postgres limit), more via composite `ROW(...)::type` [v:P24,P28] | FLD | P1 (P0 to mirror ParadeDB's layout) |
| E3 | Expression index | yes; the query must repeat the expression exactly [v:T7] | yes, with `alias=` [v:P28] | HOST | P1 |
| E4 | Partial index | used when Postgres can prove the query implies the predicate [v:T7] | used when the query repeats the predicate [v:P28] | HOST | P1 |
| E5 | JSON / JSONB | through an expression such as `(data->>'title')` [v:T7] | all sub-fields indexed automatically with inferred types; per-sub-field tokenizers [v:P28] | FLD with path-qualified terms | P1 |
| E6 | Arrays | not documented [u] | `text[]`, `varchar[]`; an array matches if any element matches [v:P28] | multi-valued field, position gap between elements | P2 |
| E7 | Numeric, date/time, boolean, uuid | not indexed; btree alongside [v:T10] | columnar by default; pushdown table in [v:P31] | COL | P1 |
| E8 | Range types | no | `int4range`, `int8range`, `numrange`, `daterange`, `tsrange`, `tstzrange` [v:P12,P19] | COL | P2 |
| E9 | Vectors | pgvector separately [v:T1] | one vector field per index, beta [v:P30] | out of scope, compose with pgvector | P2 |
| E10 | Partitioned tables | supported with caveats (B15) [v:T11] | supported [v:P36] | HOST | P1 |
| E11 | Segment layout control | `initial_segment_count`, `target_segment_count` (1..4096), `max_merged_segment_size` = 2000 MB [v:T7] | `target_segment_count`, `partition_by` (kd-tree over columns, beta, pruning by per-segment min/max) [v:P29] | segment = ascending id range; per-segment column min/max | P2 |
| E12 | NULL text | no tokens, never matches | same | K0 | P0 |
| E13 | Sharding | available on Neki (sharded Postgres) [v:T13] | Citus and PgDog [v:P36,P40] | HOST | P2 |

### 2.8 Matrix F: operations

| # | Feature | TIN | ParadeDB | Kernel implication | Pri |
|---|---|---|---|---|---|
| F1 | CREATE INDEX | yes [v:T7] | yes [v:P24] | Builder | P0 |
| F2 | CREATE INDEX CONCURRENTLY, REINDEX [CONCURRENTLY] | yes [v:T7,T11] | yes [v:P40] | HOST; inserts must be accepted while a build runs | P0 for production |
| F3 | Parallel build | workers up to `max_parallel_maintenance_workers`, about 1 GB preferred per worker; less memory gives a more fragmented, slower index; 150M docs in 8m10s inside 32 GB [v:T6,T13] | same GUC, at least 15 MB per worker; 19m20s and 64 GB needed [v:P40,T13] | single-threaded today (project brief); one segment per worker, then merge | P0 |
| F4 | Bounded build memory | `maintenance_work_mem` split across workers [v:T6] | `maintenance_work_mem` [v:P40] | Builder must flush runs under a budget | P0 |
| F5 | Writes with MVCC and read-your-writes | mutable segments, folded after `max_mutable_segment_size` = 4 MiB or 16,384 docs [v:T7]; rows searchable once committed [v:T13]; own uncommitted writes visible inside the transaction (stated for Lead, which mirrors TIN) [l:T16] | mutable segment, `mutable_segment_rows` = 1000, swept every 1 s [v:P3,P40] | MUT | P0 (update benchmark) |
| F6 | Background merge | `target_segment_count`, `dead_percent_threshold` = 0.5, modes background / foreground / manual [v:T7,T12] | layers 100KB..10GB in the background, optional foreground layers [v:P40] | merges run inside `commit` and block adds today [v:K1] | P0 |
| F7 | VACUUM | clears bits in a per-segment liveness bitmap; drives segment rewrites [v:T6,T13] | marks deletes; VM-based shortcuts need frequent autovacuum [v:P40] | excluded bitset exists; needs ctid to row lookup (IDMAP) | P0 |
| F8 | WAL, crash recovery, PITR, backups | logged like built-in indexes; the last build phase writes the whole index to WAL [v:T6] | crash recovery and PITR in Community [v:P37] | HOST; segments are immutable byte ranges, which suits this | P0 for production |
| F9 | Physical replication, read replicas | yes; `hot_standby_feedback = on`; results exact; cancelled queries return SQLSTATE 40001 [v:T6,T11] | Enterprise only; Community must REINDEX after failover [v:P35,P37,P38] | HOST | P1 |
| F10 | Logical replication | platform feature [l:T13] | Community can be a logical subscriber [v:P35] | HOST | P2 |
| F11 | Query memory | `work_mem` for dedup and sort of row ids, spills to disk [v:T6] | `work_mem`, clamped internally [v:P3] | per-query dense arrays of N/64 floats (9.4 MB at 150M rows) must go | P0 |
| F12 | Index larger than memory | benchmarked with the index about 2x `shared_buffers`; readahead hints through `effective_io_concurrency`; sequential page access [v:T6,T14] | buffer cache, `pg_prewarm` [v:P40] | mapped flat arrays; needs page-local layouts and prefetch | P0 |
| F13 | Integrity check | `tin.fsck(index, heapcheck)` [v:T9] | `pdb.verify_index(...)` [v:P2] | `verify()` checks CRCs [v:K1] | P1 |
| F14 | Options changeable without rebuild | scoring options yes; analysis options need REINDEX [v:T7] | `search_tokenizer`, merge layers [v:P23,P40] | SCORE | P1 |
| F15 | Space reclaim | index grows to a high-water mark; only REINDEX shrinks it [v:T11] | merges and vacuum | segment files | P2 |
| F16 | Local development | Lead (scan-based, AGPL) [v:T16] | open source | open source (MIT or Apache [v:K1]) | advantage |
| F17 | Introspection | `EXPLAIN ANALYZE` page-reuse statistics [v:T12] | `pdb.index_segments`, `paradedb.index_info`, layer views [v:P2] | size and composition reports | P2 |
| F18 | Prepared statements | generic plans are slow; `plan_cache_mode = force_custom_plan` recommended [v:T6] | n/a | HOST | P2 |
| F19 | Serializable isolation | n/a | table-level predicate lock since 0.27 [v:P38] | HOST | P2 |

### 2.9 Same name, different semantics (traps for a parity claim)

| Topic | TIN | ParadeDB / Tantivy | Elasticsearch / Lucene reference |
|---|---|---|---|
| Adjacent words | AND [v:T3] | parser default OR, `conjunction_mode` flag [v:P14] | `default_operator` OR |
| Negation syntax | only `AND NOT`; `-x` is a term character [v:T2] | `-x`, SQL NOT | `-x`, `NOT` |
| Analysis of operands | all literals analyzed, except wildcard, fuzzy and range literals (unstemmed) and regex (unfolded) [v:T3] | `===`, `##`, `##>` and arrays take finished tokens; `\|\|\|`, `&&&`, `###` analyze [v:P4,P5,P7] | term vs match |
| Fuzzy distance 1 | first character locked, swap = 2 edits, so `~1` misses common typos [v:T3] | full Levenshtein up to 2; swap = 2 unless `transposition_cost_one` [v:P10] | Damerau by default (swap = 1), prefix_length 0 [v:E2] |
| Phrase slop | N extra positions in total, order kept [v:T18] | Lucene slop, any order, transposition = 2 [v:P6] | same as Tantivy [v:E1] |
| Proximity distance | extra positions between span end and span start; `THEN/0` = adjacent [v:T18] | `## N ##` = at most N tokens away [v:P7] | intervals `max_gaps`, span `slop` |
| Match-all inside spans | the TINQL guide rejects `* NOT ENCLOSES spam`, while the docs page shows it as an example [v:T18,T3] | n/a | n/a |
| Expansion caps | none documented [u] | phrase prefix and proximity regex stop at 50 terms in lexicographic order (silently incomplete); regex phrase errors above 16,384 [v:P7,P8,P9] | max_expansions 50 [v:E10] |
| Default scoring | approximate (elision at 10%) [v:T4] | exact up to 1-byte length buckets [v:PS3] | exact up to 1-byte norms |
| Accent folding default | on [v:T7] | off [v:P21] | off |
| Stopwords | never dropped from the index [v:T7] | optional index-time removal [v:P21] | optional |
| Highlight output | whole text with marked spans [v:T5] | fragments of 150 characters [v:P18] | fragments |
| COUNT | always MVCC-exact [v:T1] | exact for SQL COUNT; `'raw'` mode may count invisible rows [v:P32] | `track_total_hits` |
| Position numbering | 0-based, gaps preserved by default [v:T3,T7] | Tantivy positions | 0-based |
| Boost domain | [0, 10000] [v:T3] | [-2048, 2048] [v:P17] | non-negative |
| Index granularity | one column per index [v:T11] | one index per table [v:P24] | one index, many fields |

### 2.10 Gap analysis: primitives and what they unlock

| Primitive | Rows unlocked | Count | Highest priority among them |
|---|---|---|---|
| POS + SPAN | A9-A18, A23, C9, C20 | 13 | P0 (phrase benchmark) |
| SCORE | A29-A31, A36, B2, B4-B7, B12-B14 | 12 | P0 (elision mode, phrase scoring) |
| LEX + WOR | A12, A16, A19-A25 | 9 | P1 |
| COL | A26-A28, D7-D9, D13, E7, E8 | 9 | P1 |
| FLD | B7, C18, E2, E5, E6 | 5 | P1 |
| DOC1 | D5, D6, A32, A38 (recheck), F5 (tail scan) | 5 | P1 |
| IDMAP + MUT | D4, F5-F7 | 4 | P0 |
| ANA | C2-C5, C7, C8, C10-C17 | 14 | P1 |
| HOST only | A34, A37, B10, D10-D12, E3, E4, E10, E13, F1, F2, F8-F10, F18, F19 | 17 | P0 |

Kernel properties that already exceed both competitors, worth protecting: exact scores with exact
lengths (Tantivy quantizes [v:PS3]); a best-first cursor that keeps yielding in score order, so post-
filters never need the "fetch k, retry with 2k" loop that ParadeDB configures with
`limit_fetch_multiplier` and `topk_retry_scale_factor` [v:P3,K1]; collection-wide statistics across
segments [v:K1]; permissive licence [v:K1].

### 2.11 Recommended order of implementation

Stage 0, specification (no index changes):
1. One query AST that is a superset of TINQL and the ParadeDB builders, two parsers onto it (A33).
2. DOC1: evaluate that AST on one tokenized document, returning witness spans. Delivers highlight (D5),
   snippets (D6), recheck (A38) and the oracle for every later stage. Differential tests against Lead
   and pg_search in containers (idea 2).
3. Analyzer options needed for token-level agreement with both products: emoji policy, case and accent
   switches, token length policy, filters on the whitespace tokenizer (C2-C5, C8).

Stage 1, the published benchmark (all P0):
4. POS and exact phrase with the two-phase plan: bitmap AND first, positions only for surviving rows
   (A9, B12). Decide phrase scoring semantics.
5. SCORE: scoring set separate from match set; elision mode, full mode, boosts, runtime k1/b through the
   bound transform (B2, B4, A29).
6. Remove per-query O(N/64) state; shared threshold across segments; parallel build with bounded
   memory (F3, F4, F11, D11).
7. MUT plus background merge; IDMAP for VACUUM and visibility-aware COUNT (F5-F7, D4).
8. Run the real trace [v:BC] on a Stack Exchange subset in both scoring modes with 8 clients; report
   QPS, p99, bytes touched per query, index bytes per corpus byte, build time and peak memory.

Stage 2, text features (P1): SPAN generalized (A10, A13, A14), LEX + WOR (A19-A22, A24, A12), FLD with
per-field statistics and boosts (E2, B7, C18), keyword and n-gram analyzers (C10-C12), ICU (C15).

Stage 3, structured features (P1): COL with zone maps (A26, A28, D7, E7), facets and basic aggregates
(D8, D9), JSON paths (E5), explain (B8), ties with secondary keys (B9).

Stage 4, long tail (P2): span relations and positional filters (A17, A18, A15, A11), AT LEAST N OF (A8),
regex phrase (A23), term ranges (A25), more-like-this (A32), dis-max (A31), synonyms (A35), range types
(A27), CJK dictionaries (C16), percentiles and histograms (D9).

Explicit non-goals to state in any parity claim: native vector index (A37, compose with pgvector as TIN
does), join pushdown and MPP (D10, the analytics host already has an executor), Citus-style sharding
(E13).

### 2.12 What "parity" means inside an analytics host

Reference points for DuckDB / DataFusion style hosts:

- DuckDB `fts` extension: `match_bm25(id, query, fields, k, b, conjunctive, field_weights, field_b,
  scoring_model = 'bm25f' | 'best_fields', tie_breaker)`; a "layered search" mode adds prefix, substring,
  fuzzy (Damerau-Levenshtein), phrase, phrase prefix, near, wildcard and regex over sidecar dictionary
  tables [v:O4]. Our harness lists it without phrase or index-side count [v:K5].
- ClickHouse text index, GA in 26.2: `hasToken`, `hasAnyTokens`, `hasAllTokens`, `hasPhrase` (positions
  are an experimental opt-in, otherwise candidates are verified by scanning), tokenizers including
  ngrams, asciiCJK and icu; explicitly "not a relevance engine" [v:O1,O2]. An open PR adds BM25 without
  pruning and with a 1-byte lossy length [v:O3].

So in an analytics host the bar is lower on query language and higher on integration: (1) a scan that
returns (row id, score) batches or a selection mask; (2) accepting a pre-filter mask from the host and
returning match masks to it; (3) top-k with a threshold the host's TopK operator can tighten; (4) exact
counts and cheap selectivity estimates for the optimizer. Columns, joins and aggregates stay with the
host, so COL is a Postgres-host feature only. A 64-row block mask is one 64-bit word, the same shape as
the validity and selection words used by columnar engines; whether it can be handed over without
conversion in DuckDB and Arrow is [u] and should be checked in their headers before it is claimed.

### 2.13 What a hostile expert reviewer will say, and the answer to prepare

| Objection | Status | Preparation |
|---|---|---|
| "You compare exact BM25 against TIN's default, or elided against ParadeDB's exact." | valid risk | Always report two rows: exact vs TIN_FULL and ParadeDB; elided(0.10) vs TIN default. Publish overlap@10 between the two modes |
| "Your queries are 2 to 5 selected terms; the public trace is 1 to 15 verbatim words with stopwords." | true today [v:K5,BC] | Use the real trace [v:BC]; it is on this machine |
| "One thread on an M4 with NEON says nothing about 8 clients on 8 vCPUs with the index twice the buffer cache." | true | Report bytes touched per query next to TIN's MB/query (21 to 106 [v:T14]), run with 8 clients, and fit scaling curves over 0.3M, 1M, 3M, 4.6M documents |
| "No positions, so the index-size comparison is meaningless." | true (project brief) | Report size with positions; the bar is 60% of corpus bytes (TIN) [v:T13] |
| "Parity on paper: your fuzzy, slop and proximity will differ in edge cases." | certain without tests | Differential tests against Lead and pg_search; publish the query generator and the disagreement count |
| "A kernel is not a Postgres index: WAL, CONCURRENTLY, VACUUM, replication, visibility are where the time goes." | true: visibility structures were 81% of ParadeDB's page accesses for COUNT before their fix [v:PB2] | Keep HOST rows in the matrix, and measure COUNT with a simulated visibility map (idea 6) |
| "Exact lengths are a different BM25, not a better one." | fair | Offer the 256-bucket compat mode (B3) and report both |
| "The feature list moved while you built." | certain: TIN shipped 1.0.2 to 1.0.6 in three weeks [v:T14] | Version-stamp the matrix; re-fetch docs before any claim |

## 3. Ideas for our kernel

Two measurements made for these notes, both reproducible in seconds on this machine:

- Trace composition (file [v:BC], 84-word English common-word list of my choosing): 91.5% of the 1,254
  texts contain at least one common word, 59.9% contain at least one adjacent common-common pair, 2.3%
  consist only of common words, and 44% of all query words are common words.
- Bound transform for runtime k1/b (idea 3c): 200,000 random cases, 0 violations; new bound / true
  maximum is at most 1.048 when only k1 changes, median 1.011 and 99th percentile 1.8 when b also changes.

Ranked by expected value.

### Idea 1. One positional primitive with a bitmap pre-filter, a span algebra on top, and a dense-pair side index

Mechanism.
1. Positions live in a stream addressed from the existing single / multi entries, grouped per
   (term, block) so that one page serves every row of that block.
2. Two-phase execution. Phase A is today's bitmap AND over the phrase's terms, driven by the rarest
   term. Phase B decodes positions only for rows whose bit survives. Benchmark phrases average 8.4 words
   [v:BC], so phase A is already highly selective except for all-stopword phrases.
3. A span algebra with minimal-interval semantics: phrase (BLOCK), ordered and unordered conjunction,
   width limit, containment and difference. The algorithms are linear in the number of input intervals
   and lazy [v:R2]; Lucene's intervals package implements the same paper [v:L1]; the operator set dates
   from 1995 [v:R1]. One engine then covers rows A9 to A18 and returns witness spans for highlighting.
4. Dense-pair side index: bigrams whose two words are both dense become pseudo-terms with their own
   block bitmaps. This targets the 59.9% of benchmark texts that contain such a pair.
5. Scoring: TIN-style term-sum by default (B12), so existing per-term bounds and block-max pruning apply
   unchanged, with the phrase check as a predicate on candidate rows. Tantivy-style phrase-frequency
   scoring as an option; a safe bound there is the smallest of the terms' block bounds times the summed
   idf, because phrase frequency cannot exceed any term's frequency (my derivation, to be tested).

Prior art and numbers. Combined nextword / phrase / inverted index: phrase queries in a quarter of the
time for 26% extra space [v:R4]; auxiliary nextword index: half the time for 10% [v:R5]. Bigrams that
start with a stop word were proposed for Tantivy in 2023 and exist in Lucene as CommonGramsFilter
[v:R8]. SeekStorm, English Wikipedia with AOL queries: frequent-frequent bigrams cost +15% index size
and improve p99 1.65x and p99.9 2.32x, although only 7 of 903 queries benefit; mixed bigrams cost 2.92x
size for 2.14x mean [v:R6]. A bit-parallel position layout (16-position groups, shift-and-AND) claims
up to 1600x over Meilisearch on 3.2M MS MARCO documents with AVX-512; the baseline is weak and the
author reports single-thread only [v:R7]. Rule of thumb: a positional index is 2 to 4 times a
non-positional one and 35 to 50% of the text [l:R12].

Expected gain. Unlocks 13 matrix rows including P0 phrase. Target: phrase top-10 no more than about
1.5x the cost of the same words as AND [u]; position stream at most 1.0 to 1.5 bytes per token, that is
1.3 to 2.0 GB for the 1.33 billion tokens of our Wikipedia corpus (computed from the brief's 4.64M
documents x 287 tokens) [u].

Smallest experiment. On a 1M-document slice (to stay inside 16 GB): (a) build the position stream with
plain varint deltas, record bytes per token; (b) run the 1,254 benchmark texts as phrases, record AND
candidates, rows verified, matches and time per query, against Tantivy on the same slice through the
existing harness; (c) add dense-pair pseudo-terms for the top 64 and top 256 terms, record index growth
and p99. Kill or pivot if phrase top-10 is below 2x Tantivy's QPS or positions exceed 1.5 bytes per
token; in that case try the group-bitmap layout of [v:R7] before building the span algebra.

Extrapolation. Record verified rows per query at 0.3M, 1M and 3M documents and fit the growth; for top-k
it should flatten (only k matches are needed), for COUNT it is linear. Compare bytes touched per query
with TIN's 28 to 37 MB per phrase query at 150M documents [v:T14]. Position decoding is scalar or
NEON-friendly; AVX-512 only widens the bitmap phase.

### Idea 2. An executable specification: single-document evaluator plus differential tests against Lead and pg_search

Mechanism. `eval(tokens_with_positions, query_ast) -> witness spans` and an exact scorer, written once
with no index. Uses: highlighting (both products derive highlights from the text, not the index
[v:T5,PS3]); recheck for any lossy path; scanning a small mutable tail; and the oracle for every index
feature. Lead is an open implementation that scans the heap, with "the same features as TIN", published
as `planetscale/lead:pg17` and `:pg18` images [v:T16]; pg_search is already wired into our harness
[v:K5]. Both are used as black boxes; Lead is AGPL-3.0, so no code is copied.

Prior art. Lucene validated its automaton FuzzyQuery against the old brute-force enumeration [v:L3];
our harness already scores every engine against an exhaustive oracle [v:K5].

Expected gain. No speed. It replaces "we support X" with a disagreement count over tens of thousands
of generated queries, delivers D5/D6 in days, and settles several open questions about TIN semantics
empirically.

Smallest experiment. 2,000 short documents from the existing cooking.stackexchange corpus, 20,000
grammar-generated TINQL queries covering rows A1 to A25 with terms sampled from the corpus; compare
match sets with Lead and scores with `tin.full_score`. Repeat the applicable subset against pg_search.
No kill criterion; record every documented-vs-observed difference (one already exists: `* NOT ENCLOSES`
[v:T3,T18]).

Extrapolation. Semantics do not depend on scale. Highlight cost is tokenization of k returned rows.

### Idea 3. Scoring set separate from match set: exact by default, rank-safe handling of dense terms, opt-in elision, runtime k1/b without a format change

Mechanism.
(a) A plan is (filter tree, scored terms with weights). Boosts, constant score, TIN's `dense_ratio`,
    `score_stop_words`, `term_add` and `term_replace` are edits to the scored set.
(b) Elision mode: dense terms leave the scored set, exactly as TIN's default [v:T4].
(c) Exact mode: dense terms stay scored but become non-essential once the k-th score exceeds their
    summed maximum, as in MaxScore [v:E9]: their blocks are no longer enumerated, they are only probed
    for blocks reached through other terms. Elasticsearch deprecated its cutoff-frequency query in 7.3
    because this made it "redundant and slower" [v:E8].
(d) Runtime k1/b. A stored bound byte u bounds max tf / (tf + k1 * L) with L = 1 - b + b * dl / avgdl.
    Then r = (1/u - 1) / k1 is a lower bound on min L / tf, and for new parameters the bound is
    1 / (1 + k1' * c * r) with c = min((1 - b') / (1 - b), b' / b), taking the finite term when b is 0
    or 1. Changing k1 alone is essentially free; changing b loosens the bound by the factor measured
    above. If the index was built with k1 = 0 the byte carries no information and the bound is 1.
(e) Negative weights contribute 0 to an upper bound; a max-combiner (dis-max) bounds by the largest
    clause bound.

Expected gain. Inside TIN, elision is worth 2.78x on disjunctions, 1.68x on conjunctions and 1.33x on
phrases [v:T14]; ParadeDB reports 81.9 to 161.9 QPS on the mixed workload just from enabling stopwords
[v:PB1]. 91.5% of benchmark texts are affected. Exact mode should recover a large part of the
disjunction gap while staying exact [u].

Smallest experiment. Run the benchmark texts as OR top-10 on the existing Wikipedia index in three
modes: current, non-essential skipping, elided at 0.10. Report QPS, block entries walked, bytes touched
per query and overlap@10 between elided and exact (ParadeDB measured that 47.8% of TIN's benchmark
queries, 88.2% of disjunctions, return at least one different document [v:PB1]). Kill the exact-mode
work if it gives less than 1.5x on texts that contain a term with df of at least 10%; keep elision as
an opt-in either way. Add a property test for (d).

Extrapolation. Dense terms approach one entry per block as N grows, so their share of entries walked,
and the saving, should hold or grow at 150M documents [l]; confirm by fitting 0.3M, 1M, 3M and 4.6M.

### Idea 4. Lexicon enumeration on the sorted lexicon plus a wide-OR executor

Mechanism.
(a) Seek-ceil enumeration driven by a DFA: read sequentially while the automaton accepts, otherwise
    jump to the next string that does not enter a reject state. This is Lucene's AutomatonTermsEnum and
    needs only a sorted dictionary with seek, not an FST [v:L2,L3].
(b) Levenshtein DFAs from parametric tables [v:R3]; Tantivy uses the `levenshtein_automata` crate with
    distances 0 to 2, optional transposition and prefix mode [v:PS3]. TIN's locked-prefix fuzzy and its
    prefix wildcards scan only a prefix range of the dictionary [v:T18], the cheapest case for a sorted
    lexicon.
(c) Leading wildcards through a second permutation of term ids sorted by reversed term (4 bytes per
    term) [own design, u].
(d) Wide-OR: union of the matching terms' block masks processed in block-id tiles that fit the L2
    cache; COUNT by popcount; constant score per matched term (Tantivy's semantics [v:PS3]) or BM25.

Expected gain. Nine matrix rows (A12, A16, A19 to A25) from one mechanism. Lucene measured about 100x
for fuzzy queries when it replaced scanning every term with automaton intersection [v:L3].

Smallest experiment. On the existing Wikipedia lexicon (3.96M terms, project brief): time prefix,
`*suffix`, `p?ach`, fuzzy distance 1 and 2 with locked prefix 0 and 1, and two regexes; then union plus
COUNT for 50, 1,000 and 16,000 matched terms. Baseline: Tantivy FuzzyTermQuery and RegexQuery on the
same corpus. Kill if enumeration over the flat lexicon is more than 5x slower than Tantivy's FST for
unanchored distance-2 queries; then adopt an FST or a trigram index over terms.

Extrapolation. Anchored patterns cost O(log V + matches). Unanchored ones depend on how many dictionary
prefixes survive the automaton, each costing one seek; vocabulary grows sublinearly with corpus size
(Heaps' law, textbook [l]). The wide-OR is pure bitmap work and gains directly from 512-bit registers.

### Idea 5. Block-aligned covering columns: filters, sort and facets as bitmap operations (Postgres host only)

Mechanism. Optional columns stored in row-position order, bit-packed per 64-row block with a per-block
minimum and maximum. A predicate on a candidate block is decided by the zone map (all, none) or by a
vector compare that yields a 64-bit mask, which is ANDed with the text mask through the same path as
the excluded-rows bitset. Top-k by column reuses the bound-ordered block traversal with the block
maximum as the bound. Low-cardinality facets use per-value bitmaps or bit-sliced codes; SUM over
matches is the sum over slices of 2^i times popcount(match AND slice_i) [v:R9,R10]. In analytics hosts
this is skipped: the host owns the columns and receives a mask.

Prior art. Bit-sliced and value-list indexes (1997) [v:R9]; Roaring-based BSI in production systems
[v:R10]; ParadeDB's columnar fast fields and per-segment min/max pruning [v:P25,P29].

Expected gain. This is where ParadeDB beats TIN by 10x to 22x: filtered COUNT 777 vs 78 QPS, filtered
top-10 820 vs 71, newest-first top-10 378 vs 17 (HN, 28.7M documents) [v:PB2]. Matching ParadeDB there
while keeping our text speed would beat both on mixed workloads [u].

Smallest experiment. 1M-document slice plus two integer columns, one correlated with row order and one
random; three shapes (text AND range COUNT, text AND range top-10 by score, text top-10 by column)
against Tantivy fast fields in the harness. Kill if slower than Tantivy on any shape.

Extrapolation. Work per candidate block is constant; zone-map benefit depends on how the column
correlates with row order (strong for time-ordered inserts, none for random values).

### Idea 6. Ascending-id column with rank/select: visibility-aware exact COUNT and VACUUM without a mapping table

Mechanism. Segment ids are already ascending [v:K2]. Encode them with Elias-Fano (about 2 + log2(U/n)
bits per row, textbook [l]) and expose rank(page) -> row range. A query then (1) counts rows on
all-visible pages by popcount, (2) hands only rows on other pages to the host for heap checks,
(3) turns VACUUM's dead-tuple list into excluded bits by rank, and (4) emits matches in heap order.

Prior art. TIN intersects its page bitmaps with the visibility map and keeps a liveness bitmap
[v:T13]. ParadeDB's two fixes: ctid-partitioned segments cut visibility page accesses from 1,382 to 30
for one COUNT, and a page-to-first-DocId map cut buffer accesses from over 7,500 to under 400 after
1,000 updated rows [v:PB2].

Expected gain. COUNT inside Postgres costs about the kernel's popcount time when the table is mostly
all-visible (target to beat: TIN 10,260 QPS and ParadeDB 6,731 QPS for Wikipedia COUNT disjunction on
8 vCPUs [v:T13,PB2]; our kernel alone does 4,089 QPS on one M4 thread, project brief). Id storage drops
from 8 bytes per row (1.2 GB at 150M rows) to under 1 byte per row [u].

Smallest experiment (no Postgres needed). Synthesize ctids for the 4.64M rows with a realistic
rows-per-page distribution, encode, measure bits per row and rank time; simulate a visibility map with
0, 0.1, 1 and 10% of pages not all-visible; run the COUNT trace. Kill if masked COUNT costs more than
1.5x plain COUNT at 1% dirty pages.

Extrapolation. An 85 GB heap has about 11 million 8 KB pages; the visibility map (2 bits per page) is
under 3 MB and stays in cache (computed). Work is proportional to blocks touched.

### Smaller ideas worth recording

- AT LEAST N OF (A8) with bit-sliced counters: add the m term masks of a block with carry-save adders
  on 64-bit words, then compare the vertical counter with N; O(m) word operations per block [own, u].
- Exact cardinality as a planner service: COUNT is cheap enough to answer selectivity questions exactly
  for the host optimizer (D12).
- Collection-wide statistics across partitions: TIN cannot rank across partitions consistently
  [v:T11]; our scoring already takes external statistics [v:K1].
- Compatibility scoring mode with Tantivy's 256 length buckets for migration tests (B3).
- A term that the analyzer splits should become a phrase, as in TIN (C20), once positions exist.

## 4. Open questions

1. TIN internals that the docs do not state: document-length precision, idf variant, whether phrase
   frequency ever enters the score, how wildcard / fuzzy / regex matches are scored, the maximum fuzzy
   distance, and whether term expansions are capped. Lead may answer some, but its README says scoring
   "deliberately rescans and retokenizes", so equality with TIN's scores is not guaranteed [v:T16].
2. Token-level agreement on the benchmark texts between TIN `unicode`, ParadeDB `unicode_words` and our
   `standard` analyzer (apostrophes, dots inside words, emoji, tokens longer than 255 bytes). Needs a
   diff via `tin.tokenize` in Lead and the `::pdb.unicode_words::text[]` cast.
3. Tokens per document in the Stack Exchange corpus (567 bytes per document on average, computed from
   85 GB / 150M) to turn bytes-per-token into a positions-size forecast.
4. For the Postgres host: keep blocks keyed by dense row position (today) or key them by ctid as TIN
   does? Row position keeps bitmaps dense; ctid removes the mapping and aligns with the visibility map
   but is sparse when pages hold few tuples.
5. Default phrase scoring: term-sum (TIN-like, cheapest for our bounds) or phrase frequency
   (Lucene-like)? Benchmarks against ParadeDB need the second to be comparable in ranking.
6. How to support `ORDER BY score DESC, col, id LIMIT k` without index columns: is exposing the group
   tied at rank k enough for the host?
7. Scope decision for the parity claim: are vectors, join pushdown and MPP in or out? The matrix marks
   them as host composition.
8. Is ParadeDB's legacy `paradedb.*` builder API (dis-max, `minimum_should_match`) in scope, or only
   the v2 operators and `pdb.*`?
9. Can a block mask be handed to DuckDB / Arrow without conversion (section 2.12)?
10. Is using the AGPL Lead image as a black-box test oracle acceptable for this project?

## 5. Sources

TIN (PlanetScale), fetched 2026-11-20:
- T1 https://planetscale.com/docs/postgres/search
- T2 https://planetscale.com/docs/postgres/search/get-started
- T3 https://planetscale.com/docs/postgres/search/tinql
- T4 https://planetscale.com/docs/postgres/search/scoring
- T5 https://planetscale.com/docs/postgres/search/highlighting
- T6 https://planetscale.com/docs/postgres/search/operations
- T7 https://planetscale.com/docs/postgres/search/reference/indexes
- T8 https://planetscale.com/docs/postgres/search/reference/operator
- T9 https://planetscale.com/docs/postgres/search/reference/functions
- T10 https://planetscale.com/docs/postgres/search/reference/sql-shapes
- T11 https://planetscale.com/docs/postgres/search/reference/limitations
- T12 https://planetscale.com/docs/postgres/search/reference/settings
- T13 https://planetscale.com/blog/introducing-tin (2026-09-16, errata 2026-09-20)
- T14 https://planetscale.com/blog/tin-v106 (2026-10-08)
- T15 https://planetscale.com/changelog/tin-1-0-4 (2026-09-30)
- T16 https://github.com/planetscale/lead (README) and https://planetscale.com/blog/introducing-lead
- T17 https://planetscale.com/docs/postgres/extensions
- T18 TINQL guide in the Lead repository: https://github.com/planetscale/lead/tree/main/tinql/docs/src
  (phrases.md, proximity.md, terms.md, span-relations.md, boolean-operators.md, parser-internals.md)

ParadeDB documentation 0.27.0 (base https://www.paradedb.com/docs), fetched 2026-11-20:
- P1 /reference/operators-and-functions
- P2 /reference/sql-functions
- P3 /reference/configuration
- P4 /reference/full-text/match
- P5 /reference/full-text/term
- P6 /reference/full-text/phrase
- P7 /reference/full-text/proximity
- P8 /reference/full-text/phrase-prefix
- P9 /reference/full-text/regex-phrase
- P10 /reference/full-text/fuzzy
- P11 /reference/full-text/regex
- P12 /reference/full-text/range-term
- P13 /reference/full-text/more-like-this
- P14 /reference/full-text/query-parser
- P15 /reference/full-text/all
- P16 /reference/full-text/score
- P17 /reference/full-text/relevance-tuning
- P18 /reference/full-text/highlight
- P19 /reference/full-text/top-k
- P20 /reference/tokenizers/overview and /reference/tokenizers/available-tokenizers/* (unicode, literal,
  literal-normalized, whitespace, ngrams, edge-ngrams, simple, regex, chinese-compatible, lindera, icu,
  jieba, source-code)
- P21 /reference/token-filters/* (lowercase, stemming, stopwords, token-length, ascii-folding,
  alphanumeric, trim)
- P22 /reference/tokenizers/synonyms
- P23 /reference/tokenizers/multiple-per-field and /reference/tokenizers/search-tokenizer
- P24 /reference/indexing/create-index (includes "BM25 Parameters")
- P25 /reference/indexing/columnar
- P26 /reference/indexing/faster-bm25-queries
- P27 /reference/indexing/bitmap-postings
- P28 /reference/indexing/indexing-json, indexing-arrays, indexing-expressions, indexing-partial,
  indexing-composite
- P29 /reference/indexing/partition-by
- P30 /reference/indexing/indexing-vectors and /reference/hybrid/rrf
- P31 /reference/filtering/overview, /indexed, /external-indexes
- P32 /reference/aggregates/overview, /facets, /limitations (page list from /llms.txt)
- P33 /reference/joins/overview
- P34 /concepts/architecture
- P35 /concepts/guarantees
- P36 /concepts/limitations
- P37 /operate/deploy/enterprise
- P38 /project/changelog/0.27.0
- P39 /project/roadmap
- P40 local copies: /Volumes/ExternalData/repos/_ext/paradedb/docs/operate/performance-tuning/
  {create-index,reads,writes}.mdx, docs/operate/index-maintenance/reindexing.mdx,
  docs/reference/sharding/citus.mdx, docs/project/changelog/0.26.0.mdx
- PB1 https://www.paradedb.com/blog/opening-a-closed-tin (2026-10-01)
- PB2 https://www.paradedb.com/blog/opening-a-closed-tin-part-2 (2026-10-13)

Local source (read-only):
- PS1 /Volumes/ExternalData/repos/_ext/paradedb/index_read/src/query/mod.rs (`SearchQueryInput`),
  index_read/src/query/pdb_query.rs (`pdb::Query`), index_read/src/query/proximity/mod.rs
- PS2 /Volumes/ExternalData/repos/_ext/paradedb/tokenizers/src/manager.rs
- PS3 /Volumes/ExternalData/repos/_ext/tantivy/src/query/{bm25.rs, fuzzy_query.rs, automaton_weight.rs,
  phrase_query/phrase_weight.rs, phrase_query/phrase_scorer.rs, query_parser/query_parser.rs},
  src/fieldnorm/code.rs, src/snippet/mod.rs, src/postings/{term_bitmaps.rs, term_norms.rs}
- PS4 /Volumes/ExternalData/repos/_ext/paradedb/pg_search/src/api/builder_fns/paradedb.rs
- BC /Volumes/ExternalData/repos/_ext/paradedb-benchmarker-cfg/stackexchange/ (k6/queries.json,
  k6/queries.js, k6/search.js, paradedb/pre.sql, paradedb/post.sql)
- K1 /Volumes/ExternalData/repos/bitbm25/README.md
- K2 /Volumes/ExternalData/repos/bitbm25/src/lib.rs
- K3 /Volumes/ExternalData/repos/bitbm25/src/query.rs
- K4 /Volumes/ExternalData/repos/bitbm25/src/analyzer.rs
- K5 /Volumes/ExternalData/repos/open-search-bench/.claude/worktrees/fulltext-search-framework-e3d4ec/README.md

Elasticsearch and Lucene (reference semantics):
- E1 https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-match-query-phrase
- E2 https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-query-string-query
- E3 https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-intervals-query
- E4 https://www.elastic.co/docs/reference/query-languages/query-dsl/span-queries
- E5 https://www.elastic.co/docs/reference/elasticsearch/rest-apis/highlighting
- E6 https://www.elastic.co/docs/reference/elasticsearch/index-settings/similarity
- E7 https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/index-options
- E8 https://github.com/elastic/elasticsearch/pull/42619 and https://github.com/elastic/elasticsearch/issues/37096
- E9 https://www.elastic.co/blog/faster-retrieval-of-top-hits-in-elasticsearch-with-block-max-wand
- E10 https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-match-query-phrase-prefix
- L1 https://lucene.apache.org/core/9_11_1/queries/org/apache/lucene/queries/intervals/Intervals.html
- L2 https://lucene.apache.org/core/9_9_0/core/org/apache/lucene/index/AutomatonTermsEnum.html
- L3 https://blog.mikemccandless.com/2011/03/lucenes-fuzzyquery-is-100-times-faster.html

Research and engineering write-ups:
- R1 Clarke, Cormack, Burkowski, "An Algebra for Structured Text Search and a Framework for its
  Implementation", The Computer Journal 38(1), 1995. https://doi.org/10.1093/comjnl/38.1.43
- R2 Boldi, Vigna, "Efficient Optimally Lazy Algorithms for Minimal-Interval Semantics", TCS 648, 2016.
  https://arxiv.org/abs/0710.1525
- R3 Schulz, Mihov, "Fast string correction with Levenshtein automata", IJDAR 5, 2002.
  https://dmice.ohsu.edu/bedricks/courses/cs655/pdf/readings/2002_Schulz.pdf
- R4 Williams, Zobel, Bahle, "Fast phrase querying with combined indexes", ACM TOIS 22(4), 2004.
  https://doi.org/10.1145/1028099.1028102
- R5 Bahle, Williams, Zobel, "Efficient phrase querying with an auxiliary index", SIGIR 2002.
  https://dl.acm.org/doi/10.1145/564376.564415
- R6 SeekStorm, "N-gram index for faster phrase search: latency vs. size", 2025.
  https://seekstorm.com/blog/n-gram-indexing-for-faster-phrase-search/
- R7 G. Menezes, "Using the most unhinged AVX-512 instruction to make the fastest phrase search algo",
  2025. https://gab-menezes.github.io/2025/01/13/using-the-most-unhinged-avx-512-instruction-to-make-the-fastest-phrase-search-algo.html
- R8 Tantivy issue 2194, "Old optimization idea for stop words", 2023.
  https://github.com/quickwit-oss/tantivy/issues/2194
- R9 O'Neil, Quass, "Improved Query Performance with Variant Indexes", SIGMOD 1997; summary read at
  https://mwhittaker.github.io/papers/html/o1997improved.html
- R10 Lemire et al., "Roaring Bitmaps: Implementation of an Optimized Software Library", 2017,
  https://arxiv.org/abs/1709.07821; Roaring BSI, https://github.com/RoaringBitmap/RoaringBitmap/pull/733
- R12 Manning et al., Introduction to Information Retrieval, lecture slides on positional indexes (as
  adapted at NUS). https://www.comp.nus.edu.sg/~zhaojin/cs3245_2019/w3.pdf

Analytics engines and Postgres:
- O1 https://clickhouse.com/docs/reference/engines/table-engines/mergetree-family/textindexes
- O2 https://clickhouse.com/blog/full-text-search-ga-release
- O3 https://github.com/ClickHouse/ClickHouse/pull/117519
- O4 https://github.com/duckdb/duckdb-fts
- G1 https://www.postgresql.org/docs/current/index-api.html (IndexAmRoutine: `ambuild`, `aminsert`,
  `ambulkdelete`, `amvacuumcleanup`, `amgetbitmap`, `amcanbuildparallel`, `amcanorderbyop`, ...)
