# Diagnostics that let an agent fix pg_bitbm25 problems on its own

Researched 2026-12-03 from primary sources: PostgreSQL docs (the "current" pages are PG 19; every
mechanism used below is also in PG 18 unless noted) and Postgres source on `REL_18_STABLE`, rustc,
Clang, Elm, RFC 9457, Stripe, Anthropic, OpenAI and MCP docs, three papers, ParadeDB's docs and
source (`main` at `8b28a45`, 2026-12-03), and PlanetScale's TIN docs plus its open-source stand-in
Lead. Links are collected in [Sources](#sources). Our side comes from `bitbm25/pg/src` on `main`
(`741d794`).

**The short version.** Postgres already has every field an agent needs: primary message, DETAIL,
HINT, CONTEXT, a cursor position, SQLSTATE and object names. pg_bitbm25 should fill them in
properly before it invents anything. Three facts shape the design:

1. **psql's default verbosity hides the SQLSTATE and the object-name fields.** Only the message,
   the `LINE n:` caret, DETAIL, HINT and CONTEXT are printed ([libpq-fe3]). An agent running
   `psql -c` sees nothing else, so the fix and a stable error id have to be in that text.
2. **Postgres can point at a literal while the executor runs** (`executor_errposition`
   [executils]), and it already reports a position *inside* a string value through a CONTEXT line
   (the JSON input errors [jsonfuncs]). `==>` errors can do both.
3. **The measured evidence is real but modest.** Richer feedback raises repair rates by a few
   points to about 10 points ([self-debug], [swe-agent]), and the quality of the feedback limits
   self-repair ([self-repair]). Nobody has measured this for database errors specifically.

---

## 1. What Postgres gives an extension

### 1.1 ereport fields

| Field | Set with | Meaning per the docs | Shown by psql at default verbosity? |
|---|---|---|---|
| Primary message (`M`) | `errmsg` | "short, factual", fits on one line [style] | yes |
| Detail (`D`) | `errdetail`, `errdetail_log` (log only) | facts that do not fit the primary message; `errdetail_log` is "useful for security-sensitive or bulky details" [report] | yes |
| Hint (`H`) | `errhint` | "suggestions about what to do to fix the problem, especially if the suggestion might not always be applicable" [style] | yes |
| Context (`W`) | `errcontext` from an `error_context_stack` callback | where the error happened, one entry per line, most recent first [fields] | yes, for errors (psql `SHOW_CONTEXT` default `errors` [psql]) |
| Position (`P`) | `errposition`, `parser_errposition`, `executor_errposition` | 1-based *character* index into the client's query [fields] | yes, as `LINE n:` plus a caret [libpq-fe3] |
| Internal position and query (`p`, `q`) | `internalerrposition`, `internalerrquery` | for SQL that PL code generated [fields] | yes, as `QUERY:` |
| SQLSTATE (`C`) | `errcode` | 5 characters, the first 2 are the class; "applications ... should usually test the error code, rather than looking at the textual error message" [errcodes] | **no** (only with `VERBOSITY verbose` or `sqlstate`) [libpq-fe3] |
| Schema, table, column, type, constraint (`s t c d n`) | `errtable`, `errtablecol`, `errtableconstraint`, `errdatatype` | at most one per report. For an index, pass the heap and use the index name as the constraint [report]. Indexes count as constraints [fields] | **no** (verbose only) [libpq-fe3] |
| File, line, routine (`F L R`) | automatic | source location | no |

- If `errcode` is omitted, an ERROR gets `XX000 internal_error` [report]. **pgrx's `error!` macro
  always raises `XX000`** (`pgrx-pg-sys-0.20.1/src/submodules/elog.rs:275`). pgrx's `ErrorReport`
  sets only the code, message, detail and hint, and its context slot is hard-coded to `None`
  (`panic.rs:536`). The bindings do include `errposition`, `executor_errposition`, `errtable`,
  `errdetail_log` and `error_context_stack` (`pg18.rs`), so the other fields are reachable
  through FFI.
- Custom SQLSTATEs: in the standard classes, Postgres's own codes start their subclass with `P`.
  New classes or subclasses go in the implementation-defined range `5-9`/`I-Z` [errcodes-txt].
- How positions work: parse-tree locations are byte offsets. `parser_errposition` and
  `executor_errposition` turn them into character indexes, and do nothing when the location is
  `-1` or the source text is missing [parse-node], [executils].
  `setup_parser_errposition_callback` installs an error context callback that attaches a
  position to *any* error raised while it is installed. Its callback skips query cancels
  [parse-node]. This is the first-party pattern for "errors raised by code that doesn't know
  where it is."
- A position inside a string value: the JSON input functions report
  `invalid input syntax for type json`, put the reason in `errdetail`, and add a CONTEXT line
  `JSON data, line %d: ...` that shows the text up to the bad token [jsonfuncs].

### 1.2 Where the fields surface

- **psql / libpq:** `PQresultErrorField(res, PG_DIAG_*)` returns any field, and the SQLSTATE and
  primary message are always present [libpq]. libpq's text rendering at default verbosity prints
  the severity, message, caret, `DETAIL:`, `HINT:`, `QUERY:` and `CONTEXT:`. The SQLSTATE and
  object names appear only at `PQERRORS_VERBOSE` [libpq-fe3]. In psql, `\errverbose` reprints the
  last error at full verbosity [psql].
- **psycopg 3:** `Error.diag` has `sqlstate`, `message_primary/detail/hint`,
  `statement_position`, `context`, `schema_name`, `table_name`, `column_name`, `constraint_name`
  and more. Each SQLSTATE maps to its own exception class, and `errors.lookup()` finds it
  [psycopg].
- **JDBC:** `ServerErrorMessage` has getters for the same fields (`getSQLState`, `getDetail`,
  `getHint`, `getPosition`, `getWhere`, `getSchema`, `getTable`, `getConstraint` and others)
  [jdbc].
- **PL/pgSQL:** `GET STACKED DIAGNOSTICS` reads `RETURNED_SQLSTATE`, `PG_EXCEPTION_DETAIL`,
  `PG_EXCEPTION_HINT`, `PG_EXCEPTION_CONTEXT`, `TABLE_NAME`, `CONSTRAINT_NAME` and others
  [plpgsql].
- **Server logs:** `log_error_verbosity` `TERSE` drops DETAIL, HINT, QUERY and CONTEXT, and
  `VERBOSE` adds the SQLSTATE and source location [logging]. `csvlog` has the columns
  `sql_state_code, message, detail, hint, context, query, query_pos` [logging]. `jsonlog` arrived
  in **PG 15** [rel15]. Its keys include `state_code, message, detail, hint, context, statement,
  cursor_position, query_id`. Null fields are omitted, and consumers should ignore unknown keys
  [logging].

### 1.3 The style guide

From the Error Message Style Guide [style]:

- **Primary message:** lower case, no trailing period, no implementation details.
- **Detail and hint:** complete sentences with a period.
- **Context:** lower case, not sentences.
- **Reasons:** state why ("If no reason is known you better fix the code").
- **Objects:** name the kind of object ("index "foo"", not a bare "foo"). Quote identifiers with
  double quotes.
- **Tense:** past tense ("could not") means a retry may work. Present tense ("cannot") means it
  never will.
- **Words:** "invalid", not "illegal" or "bad". "unrecognized" with the value, not "unknown".
- **Brackets:** square brackets only for synopses and array subscripts.

These rules match rustc's and Clang's (section 2). Following them costs nothing.

### 1.4 EXPLAIN

- **`ExplainCustomScan`** (PG 9.5+) is optional. It lets a custom scan "display additional,
  private state" [cscan]. The `ExplainProperty{Text,Integer,UInteger,Float,Bool,List}` helpers
  give typed values in `FORMAT JSON/YAML/XML`. `ExplainState` carries `format`, `verbose` and
  `analyze` [explain-state].
- **PG 18** lets extensions add their own EXPLAIN options (commits `c65bc2e1d`, `4fd02bf7c`,
  `50ba65e73`) [rel18]. The API is `RegisterExtensionExplainOption`, `GetExplainExtensionId`,
  `Get/SetExplainExtensionState` and `explain_validate_options_hook` [explain-state]. There are
  also two new hooks, `explain_per_plan_hook` and `explain_per_node_hook` [explain-h].
  `pg_overexplain` is the contrib user of this API: it adds `EXPLAIN (DEBUG)` and
  `EXPLAIN (RANGE_TABLE)` [overexplain]. PG 18 also includes `BUFFERS` in `EXPLAIN ANALYZE` by
  default [rel18].

---

## 2. Best-in-class diagnostics elsewhere

| System | What makes it work |
|---|---|
| **rustc** | Each diagnostic has a level, an optional code, a message, primary and secondary spans with labels, and notes and help. A primary label must make sense "if shown alone". Give a code only when the long explanation adds something, then read it with `--explain` [rustc-guide]. Suggestions carry an **Applicability**: `MachineApplicable`, `HasPlaceholders`, `MaybeIncorrect` or `Unspecified`, and tools are told to "be conservative" [rustc-guide]. `cargo fix` applies the suggestions automatically [cargo-fix]. `--error-format=json` emits byte and char spans, `suggested_replacement`, `suggestion_applicability`, `children` and `rendered`. Consumers must tolerate new fields and enum values [rustc-json]. |
| **Clang** | A caret at the exact column, range highlighting, precise wording, and typedef names kept with "aka" [clang]. A fix-it is used "only when it's very likely" to match intent, and Clang must recover as if it were applied. Otherwise the fix-it moves to a note, which is not applied automatically [clang-int]. |
| **Elm** | Shows "the exact code you wrote", gives line numbers, uses the user's terms rather than the compiler's, and says "Every message has a useful hint". `--report=json` serves editors. The team keeps an error-message catalog of programs that trigger errors [elm]. |
| **RFC 9457** (obsoletes 7807) | `type` is a URI and the primary identifier, and it "SHOULD provide human-readable documentation". `title` stays stable. `detail` is about this occurrence and should help "the client correct the problem, rather than giving debugging information". Unknown extension members must be ignored. Don't expose internals such as stack dumps [rfc9457]. |
| **Stripe** | `type` (4 values), a stable `code`, `param` (the offending parameter), `doc_url` (a page per code), `message`, and `request_log_url` [stripe]. |

Common pattern: a **stable machine id** (code, type URI); a **one-line human message**; **where**
(span, param); **why** (detail); **the fix, labelled by how safe it is to apply blindly**; a
**long-form page per id**; and a structured form that **tolerates additions**.

---

## 3. What agent vendors say, and what is measured

- **Anthropic, "Writing effective tools for AI agents" (2025-09-11)** [anth-tools]:
  - Write error responses to steer the agent toward "specific and actionable improvements"
    instead of "opaque error codes or tracebacks", and include examples of correct input.
  - Truncation and error messages can steer agents toward token-efficient behaviour.
  - Return high-signal fields and prefer names over UUIDs. Resolving UUIDs to meaningful names
    reduced hallucinations.
  - Offer a concise/detailed choice. In the article's example, concise used about a third of the
    tokens.
  - Claude Code caps a tool response at 25,000 tokens by default.
- **Anthropic, "Building effective agents" (2024-12-19)** [anth-agents]: put as much care into
  the agent-computer interface as into the human one; make mistakes hard to make (poka-yoke).
  Their SWE-bench tool needed absolute paths, and after that "the model used this method
  flawlessly". Agents get "ground truth" from tool results at each step.
- **Claude API docs** [claude-errors]: return `is_error: true` with a message saying "what went
  wrong and what Claude should try next". The docs contrast `"failed"` with
  `"Rate limit exceeded. Retry after 60 seconds."`.
- **MCP 2025-11-25** [mcp]: tool *execution* errors go in the result with `isError: true`, and
  they "contain actionable feedback that language models can use to self-correct". Clients
  SHOULD pass them to the model. Protocol errors are "less likely" to lead to recovery.
  `structuredContent` plus `outputSchema` carries typed results, alongside a text copy.
- **OpenAI**: the function-calling guide says to use enums and structure "to prevent invalid
  states" and to apply an "intern test" [oai-fc]. It gives no rule for error text. The Agents
  SDK sends a `failure_error_function` result to the model and by default just "tells the LLM an
  error occurred" [oai-agents].
- **Measured:**
  - **SWE-agent** (NeurIPS 2024): principle "Environment feedback should be informative but
    concise". A linter that rejects bad edits with feedback raised SWE-bench Lite from 15.0% to
    18.0% [swe-agent].
  - **Self-Debugging** (Chen et al. 2023, Table 2): on MBPP with Codex, the baseline was 61.4,
    simple feedback 68.2, unit-test feedback 69.4, and unit tests plus explanation 69.8. "Models
    generally benefit from richer feedback", though not always: unit tests plus a trace did worse
    on one task [self-debug].
  - **Olausson et al. (ICLR 2024):** self-repair is limited by feedback quality. Better feedback
    gave "substantially larger performance gains" [self-repair].
  - We found no study of database or extension error text specifically.

---

## 4. The bar: ParadeDB and TIN

**ParadeDB (pg_search)** has the most complete diagnostics:

- **Errors** use pgrx `ErrorReport` with specific SQLSTATEs and **HINTs that are runnable
  fixes**: ``.set_hint("`SET maintenance_work_mem = <number>`")``,
  `` `Rebuild index {index_name:?} with REINDEX.` ``,
  `Use EXPLAIN to check whether a ParadeDB scan evaluates pdb.explain_score.` [pdb-src-hints].
  It never uses DETAIL for engine state, and some errors are bare, e.g.
  `Unsupported query shape. Please report at https://github.com/...` [pdb-seqscan].
- **`paradedb.planner_warnings`** (`off | warning | error`, default `warning`) [pdb-config]:
  - It reports why an optimized scan was *not* used, such as fallbacks, filter spills and stale
    visibility maps.
  - Warnings are deduplicated per query and list the tables involved.
  - `error` mode is downgraded to warnings under plain `EXPLAIN`, so the plan can still be
    inspected [pdb-warnings].
  - The `max_term_set_size` warning fires once per statement and gives the numbers
    ("term set contains N terms, which is more than half of ... (max)") [pdb-warnings].
- **EXPLAIN** on `ParadeDB Base Scan` shows `Table`, `Index`, `Segment Count`, `Exec Method`
  and the whole parsed query as JSON (`Tantivy Query: {...}`) [pdb-topk]. `EXPLAIN ANALYZE` adds
  `Heap Fetches`, and visibility sections on aggregate scans [pdb-reads].
  `paradedb.vector_stats` adds per-segment JSON under `EXPLAIN (ANALYZE, VERBOSE)` [pdb-config].
- **SQL functions:**
  - `pdb.verify_index(regclass, heapallindexed, sample_rate, on_error_stop, segment_ids, ...)`
    returns rows `(check_name, passed, details)`, and `pdb.verify_all_indexes(...)` does the same
    for every index.
  - `pdb.index_segments(regclass)` lists each segment with `num_docs` and `num_deleted`.
    `pdb.indexes()` gives `num_segments` and `total_docs` per index [pdb-verify].
  - `pdb.explain_score(col)` returns each row's score explanation as `jsonb` [pdb-score].
- **For agents:** ParadeDB publishes an `llms.txt` docs index and an official agent skill
  (`paradedb/agent-skills`, created 2026-01). The skill tells the agent to fetch pages from that
  index and to check `extversion` before answering version-dependent questions
  [pdb-skill], [pdb-llms].

**TIN (PlanetScale)** documents far less:

- **Error text:** no error catalog and no verbatim messages in the docs. The limitations page
  says some shapes are "refused with an error that names the workaround" without showing it
  [ps-limits]. Documented SQLSTATEs: `40001` (retry on replicas) and, in Lead, `54000` for query
  text over 2 KiB or nested deeper than 64 (Lead puts the numbers in DETAIL) [ps-ops], [lead-tinql].
- **Lead's parse errors** are `pgrx::error!("invalid ==> query: {error}")` [lead-op], so they
  carry SQLSTATE `XX000` and no hint or position.
- **Diagnostic functions:** `tin.tokenize(text, ...options)`, `tin.score_inspect(index, query)`
  (terms and weights) and `tin.fsck(index, heapcheck)`. An empty result from `tin.fsck` means the
  index is healthy [ps-functions].
- **Settings:** `tin.track_page_reuse_stats` adds page-reuse counts to `EXPLAIN ANALYZE`, and
  eight `tin.debug_force_*` GUCs [ps-settings]. TIN documents no EXPLAIN node layout
  [ps-ops].

**pg_bitbm25 today:**

- Good:
  - `ereport!` with specific codes for several errors: `0A000`, `42704`, `55000`, `XX001`,
    `XX002`, `40001` (`scan/plan.rs`, `errors.rs`, `page/chain.rs`, `verify.rs`).
  - One HINT, which names the partial index that does not cover the query (`scan/plan.rs:244`).
  - Messages that name the fix ("VACUUM the table ...", "run REINDEX").
  - EXPLAIN shows `Index` and `Query`.
- Gaps:
  - Every `error!` raises **`XX000` internal_error**, including all invalid index options
    (`options.rs:122-204`), "==> can only be used with a bitbm25 index scan" (`sql.rs:13`), the
    full metapage (`page/alloc.rs:182`) and cache file I/O (`cache.rs:103`).
  - TINQL parse errors carry no position. `bad_input` holds only a string (`src/lib.rs:176`,
    `src/tin.rs`).
  - `chain.rs:299-301` sends `format!("{e:?}")` to the client as DETAIL.
  - `bitbm25.verify` and `cache_bytes` take `oid`, so `'my_idx'` fails to cast and the caller
    has to write `'my_idx'::regclass`.
  - Index state (pending rows, segments, generation) is only exposed through `test_*` functions
    (`testing.rs`).

---

## 5. Recommendations for pg_bitbm25

### 5.1 Error model

One helper, `raise(Diag)`, replaces `error!` across the extension. A `Diag` holds an error id,
SQLSTATE, primary message, detail, hint, and an optional relation and query location.

| Field | Carries | Rule |
|---|---|---|
| SQLSTATE | the **class of action**: `42601` fix the query text, `0A000` unsupported (rewrite or wait), `22023` invalid option value, `55000` the index needs REINDEX/VACUUM, `40001` retry, `XX001`/`XX002` corruption, `54000` a limit, `errcode_for_file_access()` for I/O | Use standard codes. Clients and retry logic switch on them ([errcodes], [psycopg]). Use `XX000` only for real bugs. Don't invent custom SQLSTATEs: they only show at verbose level, and drivers can't map them. |
| Primary message | a stable template. Only quoted slots vary: `bitbm25 query has unexpected ")"`, `invalid value for index option "stemmer": "englsh"` | Follow the style guide [style]. Never change a template's fixed words once released, because agents and tests match on them. |
| DETAIL | **the facts and the relevant state**: the option's current value and the valid ones, the index name and what it was built with, numbers (pending rows against `max_mutable_segment_size`, segments, in-flight claims against capacity), and the character offset inside the query text | One to three sentences. Numbers, not adjectives. |
| HINT | **the fix as exact SQL**, written with schema-qualified names taken from the catalog, plus what it costs: `Run REINDEX INDEX public.docs_body_idx (rebuilds 1204331 rows; blocks writes to "docs" while it runs).` End with the error id: `See bitbm25 error reindex-required.` | Write exact SQL only when it is certainly right (Clang's rule [clang-int], rustc's `MachineApplicable` [rustc-guide]). Otherwise list the alternatives ("either ... or ..."), as the style guide's "might not always be applicable" allows [style]. The cost is the "taste" an agent lacks: it stops an agent from running REINDEX on a 50 GB index to fix a typo. |
| Error id | a readable, stable slug (`query-syntax`, `query-unsupported`, `option-invalid`, `reindex-required`, `operator-without-index`, `index-settings-conflict`, `metapage-full`, `replica-page-reused`, `index-corrupted`, `built-by-other-version`) | The id must be in **HINT text**, because psql hides the SQLSTATE by default [libpq-fe3]. Use names, not numbers ([anth-tools]: names beat opaque ids). |
| Position | `executor_errposition(estate, const.location)` points the caret at the literal, as `make_const` does [executils], [parse-node]. Add a CONTEXT line `bitbm25 query text, character 11: apple AND )` that shows the text up to the error, as JSON does [jsonfuncs] | Install the context callback in `BeginCustomScan` and remove it after parsing, following `setup_parser_errposition_callback` and skipping `57014` [parse-node]. When the text comes from a parameter (no location, generic plans), the CONTEXT line still gives the offset. The core parser has to record byte spans on tokens first (`src/tin.rs`). |
| Object fields | `errtableconstraint(heap, index_name)` gives `schema_name`, `table_name` and `constraint_name` = index [report] | Costs nothing. psycopg and JDBC users get them as typed fields [psycopg], [jdbc]. |
| Bulky or internal data | `errdetail_log` (server log only) [report] | Use this for engine `Debug` dumps (today's `chain.rs` `{e:?}`) and full file paths. |

Example of the target (illustrative, not today's output):

```
ERROR:  bitbm25 query has unexpected ")"
LINE 1: SELECT id FROM docs WHERE body ==> 'apple AND )' LIMIT 10;
                                           ^
DETAIL:  AND at character 7 must be followed by a term, a [list] or a parenthesized query.
HINT:  Put a term after AND, or remove AND.  See bitbm25 error query-syntax.
CONTEXT:  bitbm25 query text, character 11: apple AND )
```

Messages for refused TIN constructs should say what is refused and what *does* work today, e.g.
`phrases are not supported yet`, with the DETAIL
`"wi-fi" analyzes to two words (wi, fi), which TIN reads as a phrase.` and the HINT
`Search the words without the phrase: 'wi AND fi'.` (the core already builds that rewrite,
`query.rs:1137`). Label that rewrite as "matches more rows", because it is not equivalent.

### 5.2 Diagnostic functions (all take `regclass`, all return `jsonb` or rows)

- **`bitbm25.explain_query(index regclass, query text) → jsonb`.** Returns the parsed tree. For
  each written word it gives the analyzed terms, the stemmer used and the **document frequency
  of each term**; a term with df 0 is the usual cause of zero results. It also lists any refused
  construct with its offset, and the analyzer settings in force. ParadeDB's
  `Tantivy Query` JSON [pdb-topk] and TIN's `tin.tokenize` / `tin.score_inspect` [ps-functions]
  each cover part of this; one function covers all of it. Add `bitbm25.tokenize(index, text)`
  only if users ask for it.
- **`bitbm25.index_info(index regclass) → jsonb`.** Returns the options (as stored, and as the
  index was built), the extension version that built it, the generation, segments (count, rows,
  deleted), pending-list rows and bytes against `max_mutable_segment_size`, excluded rows,
  in-flight metapage claims against capacity, and `cache_bytes`. Most of this already exists as
  `test_*` functions; promote them. Precedents: `pdb.indexes()`, `pdb.index_segments()`
  [pdb-verify].
- **`bitbm25.verify(index regclass, ...)`.** Switch from `oid` to `regclass`, like amcheck's
  `bt_index_check(index regclass, ...)` [amcheck]. Raising on the first bad chain matches
  amcheck. ParadeDB returns `(check, passed, details)` rows instead [pdb-verify]. Either works;
  the `regclass` argument matters more.
- **`bitbm25.explain_error(id text) → text`** (optional). Returns the catalog page for an id,
  built into the extension with `include_str!` from the same Markdown files as the docs. This is
  rustc's `--explain` [rustc-guide]: offline, and matched to the installed version, which a web
  page isn't.

### 5.3 EXPLAIN

- In `ExplainCustomScan`, use typed properties, so that `FORMAT JSON` gives numbers rather than
  strings [explain-state]:
  - **Always:** `Index`, `Query`, `Segments` (`ExplainPropertyInteger`), `Pending Rows`.
  - **Under `VERBOSE`:** the analyzed query (the terms after stemming, the same JSON as
    `explain_query` but without document frequencies) and the k1/b values in force.
  - **Under `ANALYZE`:** rows matched, index pages read (already counted since `07cafae`), cache
    hits and rebuilds, and pending-list rows searched.
- Wait on a PG 18 `EXPLAIN (BITBM25)` option [rel18]. pg_bitbm25 still builds for PG 17, and
  `VERBOSE` and `ANALYZE` cover the need.
- Warnings: emit a WARNING only for an actionable degraded state, once per statement, with the
  numbers and the fix in HINT. Examples: a pending list over its limit, or a cache rebuild after
  failover. Follow ParadeDB's dedup pattern [pdb-warnings]. Add a `bitbm25.warnings` GUC only
  once there are several warnings.
- Background events (merges, cache rebuilds) go at `LOG`, in Postgres's own semi-structured style
  (`automatic vacuum of table "x": index scans: 1 ...`). `jsonlog` and `csvlog` already provide
  the structured envelope [logging]. Don't embed JSON in messages.

### 5.4 Error catalog

- Write one page per error id, `pg/docs/errors/<id>.md`, with these sections:
  - **Message**: the template.
  - **SQLSTATE**.
  - **Causes**, most common first.
  - **Diagnose**: exact SQL, usually `index_info` or `explain_query`.
  - **Fix**: exact SQL and its cost.
  - **Example**: real psql output, generated by a regression test so it can't drift.
- Index all pages from one table that maps id, SQLSTATE and summary. Publish an `llms.txt` like
  ParadeDB's [pdb-llms].
- Add a short "for agents" section to `pg/README.md`. It should say to run
  `\set VERBOSITY verbose` or `\errverbose` [psql] to see the SQLSTATE and object fields, to use
  `explain_query` when results look wrong and `index_info` for performance, and that every error
  names its id in HINT.
- Add a regression test that triggers each id and checks that its page exists. This is Elm's
  catalog, run as a test [elm].

### 5.5 What not to do

- **Don't put dumps in client errors.** Keep `Debug` output, manifests and segment lists out of
  DETAIL. They belong in `errdetail_log` or in `index_info` [report], [rfc9457]. Repeat at most
  a short window of the query text, never row contents: document text can be user data, and
  `log_min_error_statement` already logs the statement [logging].
- **Don't vary the fixed text.** Put the variable parts in quoted slots. Don't let an error's
  wording depend on code paths (for example, Rust `Display` of a nested error chain). Agents and
  tests match on it.
- **Don't rely on fields psql hides.** Anything the agent must act on (the id, the fix) goes in
  the message, DETAIL or HINT [libpq-fe3].
- **Don't use `XX000` for user errors.** It tells clients and agents "bug in the extension" and
  sends them the wrong way [errcodes].
- **Don't put secrets or host details in output.** Error text must not echo GUC values that
  could be credentials, absolute data-directory paths, or memory addresses. Index options and
  object names are fine.
- **Don't guess at fixes.** Exact SQL in HINT only when it is right. A wrong confident fix costs
  an agent more than none ([clang-int], [rustc-guide]).
- **Don't let one error grow into a page.** Aim for a few hundred tokens per error. A tool
  response over 25k tokens gets truncated by Claude Code [anth-tools]. The long form belongs in
  `explain_error` and the docs.

---

## Sources

Postgres (docs fetched 2026-12-03; "current" = PG 19):

- [report]: https://www.postgresql.org/docs/current/error-message-reporting.html
- [style]: https://www.postgresql.org/docs/current/error-style-guide.html
- [fields]: https://www.postgresql.org/docs/current/protocol-error-fields.html
- [errcodes]: https://www.postgresql.org/docs/18/errcodes-appendix.html
- [errcodes-txt]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/utils/errcodes.txt
- [libpq]: https://www.postgresql.org/docs/18/libpq-exec.html (PQresultErrorField, PQresultVerboseErrorMessage)
- [libpq-fe3]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/interfaces/libpq/fe-protocol3.c (pqBuildErrorMessage3, reportErrorPosition)
- [psql]: https://www.postgresql.org/docs/18/app-psql.html (VERBOSITY, SHOW_CONTEXT, \errverbose)
- [logging]: https://www.postgresql.org/docs/current/runtime-config-logging.html
- [rel15]: https://www.postgresql.org/docs/15/release-15.html (jsonlog)
- [rel18]: https://www.postgresql.org/docs/18/release-18.html (extension EXPLAIN options, pg_overexplain, BUFFERS default)
- [overexplain]: https://www.postgresql.org/docs/18/pgoverexplain.html
- [cscan]: https://www.postgresql.org/docs/18/custom-scan-execution.html
- [explain-state]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/include/commands/explain_state.h
- [explain-h]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/include/commands/explain.h
- [parse-node]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/parser/parse_node.c
- [executils]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/executor/execUtils.c (executor_errposition)
- [jsonfuncs]: https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/utils/adt/jsonfuncs.c (report_json_context)
- [plpgsql]: https://www.postgresql.org/docs/18/plpgsql-control-structures.html#PLPGSQL-EXCEPTION-DIAGNOSTICS
- [amcheck]: https://www.postgresql.org/docs/18/amcheck.html
- [psycopg]: https://www.psycopg.org/psycopg3/docs/api/errors.html
- [jdbc]: https://jdbc.postgresql.org/documentation/publicapi/org/postgresql/util/ServerErrorMessage.html

Other diagnostics:

- [rustc-guide]: https://rustc-dev-guide.rust-lang.org/diagnostics.html
- [rustc-json]: https://doc.rust-lang.org/rustc/json.html
- [cargo-fix]: https://doc.rust-lang.org/cargo/commands/cargo-fix.html
- [clang]: https://clang.llvm.org/diagnostics.html
- [clang-int]: https://clang.llvm.org/docs/InternalsManual.html (Fix-It Hints, Diagnostic Wording)
- [elm]: https://elm-lang.org/news/compiler-errors-for-humans (2015-06-30; source read at https://github.com/elm/elm-lang.org/blob/master/pages/news/compiler-errors-for-humans.elm)
- [rfc9457]: https://www.rfc-editor.org/rfc/rfc9457.html
- [stripe]: https://docs.stripe.com/api/errors

Agents:

- [anth-tools]: https://www.anthropic.com/engineering/writing-tools-for-agents
- [anth-agents]: https://www.anthropic.com/engineering/building-effective-agents
- [claude-errors]: https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls
- [mcp]: https://modelcontextprotocol.io/specification/2025-11-25/server/tools
- [oai-fc]: https://developers.openai.com/api/docs/guides/function-calling
- [oai-agents]: https://openai.github.io/openai-agents-python/tools/
- [swe-agent]: https://arxiv.org/abs/2405.15793 (Table 3, sections 2 and 5.1)
- [self-debug]: https://arxiv.org/abs/2304.05128 (Table 2)
- [self-repair]: https://arxiv.org/abs/2306.09896

ParadeDB and TIN:

- [pdb-src-hints]: https://github.com/paradedb/paradedb (code search `set_hint`: `common/src/gucs.rs`, `index_read/src/index/reader/index.rs`, `planner/src/postgres/customscan/basescan/projections/score.rs`)
- [pdb-seqscan]: https://github.com/paradedb/paradedb/blob/main/pg_search/src/postgres/sequentialscan/mod.rs
- [pdb-warnings]: https://github.com/paradedb/paradedb/blob/main/common/src/postgres/planner_warnings.rs
- [pdb-config]: https://www.paradedb.com/docs/reference/configuration.md
- [pdb-reads]: https://www.paradedb.com/docs/operate/performance-tuning/reads.md
- [pdb-topk]: https://www.paradedb.com/docs/reference/full-text/top-k.md
- [pdb-score]: https://www.paradedb.com/docs/reference/full-text/score.md
- [pdb-verify]: https://www.paradedb.com/docs/operate/index-maintenance/verify-index.md
- [pdb-llms]: https://www.paradedb.com/docs/llms.txt
- [pdb-skill]: https://github.com/paradedb/agent-skills/blob/main/SKILL.md
- [ps-functions]: https://planetscale.com/docs/postgres/search/reference/functions
- [ps-limits]: https://planetscale.com/docs/postgres/search/reference/limitations
- [ps-ops]: https://planetscale.com/docs/postgres/search/operations
- [ps-settings]: https://planetscale.com/docs/postgres/search/reference/settings
- [lead-tinql]: https://github.com/planetscale/lead/blob/main/postgres/src/tinql.rs
- [lead-op]: https://github.com/planetscale/lead/blob/main/postgres/src/operator.rs

Local (read, not changed): `bitbm25/pg/src/{errors,options,sql,verify,cache,testing}.rs`,
`pg/src/scan/plan.rs`, `pg/src/page/{chain,alloc}.rs`, `bitbm25/src/{lib,tin,query}.rs`, and pgrx
`pgrx-pg-sys-0.20.1/src/submodules/{elog,panic}.rs` and `src/include/pg18.rs` under
`/Volumes/ExternalData/XDG/cargo/registry/src/`.
