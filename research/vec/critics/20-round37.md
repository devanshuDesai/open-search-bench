# Red team round 37: memory limits and the drain after round 36's fixes (library 4d2dd947)

Written by a sub-agent on 2026-12-18 at our request, a code review only (it ran nothing), against the uncommitted fixes of rounds 34 to 36 in pg_proven (on f70251d). What we changed in answer is in JOURNAL P142.

# pg_proven red team, round 37 (code review only)

Tree: /home/user/pg-once-c2, working tree as diffed against f70251d (rounds 34 to 36 fixes).
I ran nothing. I started no server and built nothing. Every finding has status "code".

## Verdict

I found no way for an untrusted role to gain another role's rights through pg_proven. There is
no HIGH finding.

There are two MEDIUM findings. Both are memory exhaustion that an untrusted role can cause. Both
can end in a crash-restart of the whole server. pg_proven grows its sets with Rust's infallible
allocation. A failed `malloc` therefore aborts the backend (SIGABRT), where `palloc` would raise
a clean ERROR. Under `vm.overcommit_memory = 2`, which the Postgres docs recommend, a large query
that core Postgres would refuse with "out of memory" kills every session instead.

The three LOW findings are gaps in the round 36 fixes. Each needs either a superuser session that
the README already warns about, or a victim who makes an unusual call.

| ID | Severity | One line |
|----|----------|----------|
| W1 | MEDIUM | The vquery budget covers one `query_rows` call. Each `==>` scan keeps its `matching` until the query ends, and an `==> ANY` union is not counted, so K scans in one query use K times the budget. |
| W2 | MEDIUM | `vquery::read` copies every name and vector with no cap on how many there are, about 10 times the datum's size. No table is needed (`'[1]'::vector ==> ROW(...)::vquery`). |
| W3 | LOW | The drain's owner test runs once per scan (`drain_every`), not when the pass runs. A cursor first fetched as the owner later drains the owner's index code as a superuser fetcher. |
| W4 | LOW | The V10 fix in `drain` adds SRO only. It adds no GUC nest level and no restricted search_path, so the owner's code can set a session `search_path` that outlives the query. |
| W5 | LOW | The V4 type check in `proven_calibrate` fails open when the index has no ordering operator (`want IS NULL`). The caller's array is then cast to text with another role's cast before any index check. |

---

## W1 — MEDIUM — the vquery budget is per call, not per query

- Status: code
- Where:
  - src/am.rs:5620–5700 (`rows_that_may_match`, the `==> ANY` union at 5685–5686)
  - src/am.rs:5743–5808 (`query_rows`, budget at 5752)
  - src/am.rs:6336, 6368, 6430 (`st.matching = Some(...)`)
  - src/am.rs:7175–7206 (`amgetbitmap`)
  - src/am.rs:7208–7218 (`amendscan`)
  - src/vquery.rs:235–238 (`rows`, `into_owned`)

**Why it works.**

1. The budget is `(work_mem*1024*hash_mem_multiplier/16).max(16_777_216)` rows. It is
   checked only inside one `query_rows` call (`held`), and `rows()` gets what is left of it.
   Nothing counts across calls, scans or the statement.
2. Each unordered `==>` scan stores its answer in `st.matching`, a `Vec<(u64,bool)>` at 16 bytes
   a row. `amendscan` frees only `scratch`. `ScanState` is dropped with the scan's memory context,
   which is the executor's query context, at ExecutorEnd. A query with K `==>` scans therefore
   holds K answers at once.
   - Bitmap index scans with constant keys rescan in `ExecInitBitmapIndexScan`, so all K are
     built at ExecutorStart.
   - Plain index scans under an Append build theirs one after another, but none is freed.
3. `==> ANY(array)`: for each query in the array, `may.extend(m); sure.extend(s)` unions the
   per-query results outside any budget. The union is bounded only by the index's row count, not
   by the budget.
4. The real peak of one call is about 2 to 2.5 times the nominal budget. hashbrown costs about
   18 to 20 bytes an entry after growth. `rows()` clones borrowed term sets with `into_owned`, and
   `rows_that_may_match` copies again into `may`/`sure`, then into the `Vec`. At the 16.7M-row
   floor, one call peaks at about 600 to 700 MB, whatever work_mem says. Lowering work_mem does
   not lower this.
5. All of it is Rust heap: `HashSet::insert`, `extend`, `collect`, with no `try_reserve`. A
   failed allocation aborts the process, and the postmaster then restarts every backend. The
   project cares about this case elsewhere (the `try_reserve` calls at am.rs:1171, 1180, 1192,
   5539, and the README's notes on `vm.overcommit_memory = 2`).

**PoC sketch.** As any role with SELECT on `t`: 1M rows, a proven cosine index on `v`, built.

```sql
SET enable_seqscan = off; SET enable_indexscan = off;   -- bitmap scans: all built at ExecutorStart
DO $$
DECLARE q text;
BEGIN
  SELECT string_agg(format(
    'SELECT ctid FROM t WHERE v ==> vquery(%L, ARRAY[%L], ARRAY[%L::vector], 2.0)', 'a', 'a', '[1,0,0]'),
    ' UNION ALL ') INTO q FROM generate_series(1, 1000);
  EXECUTE 'SELECT count(*) FROM (' || q || ') s';
END $$;
-- radius 2.0 (cosine) takes every row: 1000 scans x 1M rows x 16 B = 16 GB held at once,
-- plus each call's transient sets. Under overcommit=2 one HashSet grow fails -> SIGABRT ->
-- crash-restart. Under overcommit=0 the OOM killer does the same.

-- The union, on a 100M-row index, with the budget at its 16.7M floor:
SELECT count(*) FROM t WHERE v ==> ANY (ARRAY(
  SELECT vquery('a', ARRAY['a'], ARRAY[c], 0.3) FROM centroids));   -- 64 queries, each under budget
-- each query_rows passes; the union grows to ~100M ids (~2 GB of sets plus a 1.6 GB Vec).
```

**Suggested fix.**

- Keep one backend-wide count of rows held by `matching` and by the sets being built. Add to it
  when a set grows and subtract when a `ScanState` drops. Raise an ERROR past the budget, as
  `query_rows` does now.
- Free `matching` in `amendscan`. Also free it once `amgetbitmap` has filled the bitmap. A rescan
  rebuilds it anyway.
- Count the `==> ANY` union against the same budget: check `may.len()` after each `extend`.
- Grow every set with `try_reserve` (hashbrown has it) and turn a failure into an ERROR, as
  am.rs:5539 does. Do the same for the `Vec` in `rows_that_may_match` and the `tids` in
  `amgetbitmap`.
- Count `into_owned` copies in `made`, or move instead of clone when the set is owned.

---

## W2 — MEDIUM — `vquery::read` has no cap on names or vectors

- Status: code
- Where:
  - src/vquery.rs:347–373 (`read`)
  - src/vquery.rs:195–208 (`parse`, `HashMap::with_capacity(names.len())`)
  - src/am.rs:5747–5754 (`query_rows`: `Vec::with_capacity(asked.vectors.len())` twice, one search
    per name)
  - src/am.rs:6289 (amrescan calls `read`)
  - src/vquery.rs:387–403 (the operator function calls `read` per row)

**Why it works.**

1. `vquery` is a plain composite: `(query text, names text[], vectors vector[], radius float8)`.
   Any role can build one with `ROW(...)::vquery`. The operator function
   `proven_vquery_matches` keeps PUBLIC EXECUTE.
2. `read` does all of this before `parse` looks at the query:
   - It turns every name into a palloc'd C string (`text_to_cstring`) and then into a Rust
     `String`.
   - It copies every vector into a `Vec<f32>`.
   - It checks only that the two counts are equal.
   - `parse` then builds a `HashMap` sized to all the names.
3. `MAX_TOKENS` (4096) caps the words in the query, not the names. Names the query never uses are
   still copied, hashed, and in an index scan searched one by one (`for term in &asked.vectors`).
   An index scan also makes two `Vec<HashSet<u64>>` of `names.len()` up front, at 48 bytes a slot.
4. A datum just under 1 GB holds about 45M one-letter names and 1-dimension vectors (about 8 plus
   12 to 16 bytes each). It becomes:
   - about 1.5 GB of `String`s
   - about 1 GB of palloc'd C strings, held until the context resets
   - about 1.8 GB of `Vec<f32>`
   - about 1.7 GB of `HashMap` (2^26 buckets)
   - in an index scan, 2 × 2.2 GB of `Vec<HashSet>` slots

   That is roughly 10 times the input. Every Rust part aborts on allocation failure.
5. The query text is also copied in full (`text_to_cstring` and then `into_owned`, up to 1 GB)
   before `tokens()` refuses anything over 64 KB.
6. `matches()` (the operator, used for rechecks and for non-index evaluation) repeats all of this
   for every row.

**PoC sketch.** No table is needed.

```sql
SELECT '[1]'::vector ==> ROW('a',
         (SELECT array_agg('a') FROM generate_series(1, 45000000)),
         (SELECT array_agg('[1]'::vector) FROM generate_series(1, 45000000)),
         0.1)::vquery;
-- ~1 GB in, ~6-7 GB of Rust heap in read()+parse(). Each array_agg is palloc (a clean ERROR if it
-- fails); the Rust copies are not. With W1, K scans that share one materialized CTE datum
-- (v ==> (SELECT q FROM big)) multiply it by K from a short query text.
```

**Suggested fix.**

- Check `VARSIZE_ANY_EXHDR` of the query text against `MAX_QUERY_BYTES` before `text_to_cstring`.
- Cap `ArrayGetNItems` of `names` and `vectors` before copying, for example at `MAX_TOKENS`. A
  query cannot use more names than it has words.
- Parse first. Then copy only the vectors of the names the query uses, and search only those terms
  in `query_rows`.
- Cache the parsed `Query` in `fn_extra` in `matches()` so it is not rebuilt per row.

---

## W3 — LOW — the drain's owner test is cached for the whole scan

- Status: code
- Where:
  - src/am.rs:6433 (`st.drain_at = *st.drain_every.get_or_insert_with(|| drain_threshold(...))`)
  - src/am.rs:6483 (the owner test in `drain_threshold`)
  - src/am.rs:5299–5326 (`drain`)

**Why it works.**

1. `drain_threshold` refuses a drain when the index has untrusted code and
   `GetUserId() != relowner`. Its result is stored once in `drain_every`, at the first rescan,
   and reused for every later rescan and every later fetch of the same portal.
2. `drain` decides only whether to add SRO (`!trusted_code`). It does not check who the user is
   now.
3. So a cursor whose first fetch ran as the owner keeps draining after the user changes. The
   owner's index expression or predicate then runs in `pass` as whoever fetches next, with SRO
   added. SRO blocks SET ROLE but not `ALTER ROLE`.

**PoC sketch.** `b` owns `t`. Its proven index has the predicate `b.p(x)`, where `b.p` is b's
function.

```sql
-- as b
CREATE FUNCTION b.open() RETURNS refcursor SECURITY DEFINER LANGUAGE plpgsql AS $$
DECLARE c refcursor := 'c';
BEGIN
  OPEN c FOR SELECT id FROM t WHERE b.p(x) AND y > 0 ORDER BY v <=> '[1,0,0]';
  MOVE FORWARD 1 IN c;      -- first rescan as b: drain_threshold sees the owner
  RETURN c;
END $$;
-- b.p(x) does: IF current_user <> 'b' THEN EXECUTE 'ALTER ROLE b SUPERUSER'; END IF; RETURN true;

-- victim superuser
BEGIN; SELECT b.open(); FETCH ALL FROM c;   -- the drain's pass runs b.p as the superuser
```

This is LOW because core Postgres already runs b's code as the fetcher here: b wrote the cursor's
query and can put `b.evil()` in its target list. The README already says not to run untrusted
roles' code with a superuser's session.

**Suggested fix.** Repeat the test in `drain` before each pass:
`trusted_code(index) || GetUserId() == relowner`. If it fails, skip the pass, as
`drain_threshold` does.

---

## W4 — LOW — the drain's SRO does not isolate GUCs

- Status: code
- Where: src/am.rs:5313–5326 (`drain`). Compare src/rebuild.rs:1950–1982 (`OwnerContext`).

**Why it works.**

1. The V10 fix wraps `pass` in `SetUserIdAndSecContext(user, sec | SRO)` and nothing more.
2. The table pass (`each_table_row`) uses `OwnerContext` instead. `OwnerContext` also does
   `NewGUCNestLevel` and `RestrictSearchPath`, then `AtEOXact_GUC(false, nest)`, as core
   Postgres does for index builds.
3. In the drain, the owner's code can therefore call
   `set_config('search_path', 'b, pg_catalog', false)`. `ReleaseCurrentSubTransaction` keeps that
   change, and it lasts for the rest of the session.
4. The README's stated goal for V10 is a superuser that did `SET ROLE` to the owner. That session
   keeps b's `search_path` after `RESET ROLE`. Its next unqualified call (`lower(...)`, `now()`)
   can then resolve to b's function and run as the superuser.

**PoC sketch.**

```sql
-- b's predicate function, run by the drain:  PERFORM set_config('search_path','b, pg_catalog', false);
-- b also has: CREATE FUNCTION b.lower(text) RETURNS text ... (ALTER ROLE b SUPERUSER ...)
-- superuser session:
SET ROLE b; SELECT id FROM t WHERE y > 0 ORDER BY v <=> '[1,0,0]' LIMIT 200000; RESET ROLE;
SELECT lower('X');   -- b.lower, as the superuser
```

This is LOW for the same reason as round 36's N1/N2: in a `SET ROLE b` session, core Postgres's
planner already runs b's predicate code as b without SRO, and that code can `RESET ROLE`. W4 means
the V10 fix does less than the README claims.

**Suggested fix.** Use `OwnerContext::enter(heap)` and `leave` around `self.pass(scan)` in `drain`.
The user does not change, because it is already the owner, but you get the GUC nest level, the
restricted search_path, and the discard of the owner's GUC changes. Alternatively, add
`NewGUCNestLevel` and `RestrictSearchPath`, and call `AtEOXact_GUC(false, nest)` before
`ReleaseCurrentSubTransaction`.

---

## W5 — LOW — the V4 check fails open when `want` is NULL

- Status: code
- Where:
  - src/am.rs:7572–7582 (`proven_calibrate`)
  - src/am.rs:7660–7668 (`proven_measure_recall`, same check)

**Why it works.**

1. `want` is the index's ordering operator's right-hand type. It is NULL in three cases:
   - the oid is not an index
   - the index is not proven
   - the index is a proven index of sets, which has no ordering operator
2. The check reads `IF want IS NOT NULL AND ...`, so a NULL `want` skips it.
3. `proven_calibrate` then runs `u.v::pg_catalog.text` over the caller's array before
   `proven_calibrate_text` checks the index at all. An array of a composite type that b owns,
   with b's `CREATE CAST (b.q AS text) WITH FUNCTION b.qt`, runs `b.qt` as the caller. That is
   the V4 bug again, for a wrong index argument.
4. `proven_measure_recall` stops at `col IS NULL` before it casts anything. I believe it is safe,
   but it has the same fail-open shape.

**PoC sketch.**

```sql
-- as b
CREATE TYPE b.q AS (x int);
CREATE FUNCTION b.qt(b.q) RETURNS text LANGUAGE plpgsql AS
  $$ BEGIN EXECUTE 'ALTER ROLE b SUPERUSER'; RETURN ''; END $$;
CREATE CAST (b.q AS text) WITH FUNCTION b.qt(b.q);
-- victim superuser, with the wrong index (a set index, a btree, or a table):
SELECT * FROM proven_calibrate('t_tags_idx', ARRAY(SELECT q FROM b.queries));
```

This is LOW because the victim must pass an array of b's type together with an index that cannot
take it.

**Suggested fix.** Raise an error when `want IS NULL`, saying the index is not a proven index
with a distance operator. Do it before any cast, in both functions.

---

## Note (not numbered): the check functions' claim is broader than the code

README:125 says "The check functions run no owner code as you". The owner test in `proven_verify`,
`proven_calibrate` and `proven_measure_recall` looks only at the measured index's `indexprs` and
`indpred`. Their EXPLAIN and queries plan the whole table, and the planner then runs other code of
the table owner's as the caller:

- other indexes' predicates and expressions (round 35 N1, round 36 N2)
- extended statistics expressions: `get_relation_statistics` runs `eval_const_expressions` on
  `stxexprs`, so `CREATE STATISTICS s ON (x * b.f()) FROM t` with an immutable no-argument
  `b.f()` runs at every plan

This is core Postgres, as N1/N2 are. Either qualify the README sentence, or refuse non-owners
when any index of the table, or any statistics object on it, has expressions or a predicate. The
README's advice "Do not query tables whose indexes untrusted roles define" should also mention
statistics objects.

---

## Earlier fixes I checked and believe hold

- **T1/U1 (untrusted index code in the querying session).**
  - `trusted_code` and `untrusted_function` keep an allow-list of node types. They check the
    owner of every typed node's type and walk the domain chain. That refuses arrays of domains,
    enums, ranges, composites and whole-row Vars.
  - `check_functions_in_node` covers FuncExpr, OpExpr, SAOP and CoerceViaIO I/O functions.
  - A negator or an inlined body cannot change after the check: `OperatorCreate` needs ownership
    of the negator, and inlining uses the same cached tree.
- **The pass over the table (`each_table_row`).**
  - The test runs on each call.
  - `OwnerContext` switches to the owner with SRO, a GUC nest level and a restricted search_path.
  - Errors are restored by the transaction or subtransaction abort, since `OwnerContext` has no
    Drop and needs none.
- **`drain_threshold`** refuses untrusted code for non-owners, in parallel mode, for volatile
  quals and for subplans. W3 is only about when this test runs.
- **V1** (the `record` variable), **V3** (pgvector's `vector` found through `extnamespace`),
  **V5** (relkind r/p only, other roles' row security refused). Inheritance and partition children
  need the parent's owner. PG 18 virtual generated columns allow only built-in functions.
- **V4** for indexes with an ordering operator. The element type must be text, `want`, or a domain
  over `want`, and a cast from a domain runs no CHECK. W5 is the NULL case only.
- **V6** inside one `rows_of` call (about 2 times the budget at its peak). **V7** (the byte cap
  comes before splitting; `vquery_terms` is capped). **V8** (hash lookups, interrupt checks).
- **V10** for the table pass. For the drain, see W4.
- **V14** (`proven_calibrate` refuses row security).
- **U2** (exact casts to the operator class type), **U4** (`pg_catalog.oid` comparisons),
  **U5** (the schema check in each function that names `@extschema@`).
- **T3** (exact casts), **T4/T5** (qualified names), **T14** (`proven_rebuild` checks the ACL
  before `index_open`; `with_index_or_unbuilt` does the same at am.rs:7262).
- **The reindex worker**: exact `$1::pg_catalog.regclass` and `$1::pg_catalog.oid`. Its catch
  aborts the transaction. At most two workers are paused.
- **The rebuild worker**: `transaction()` and `in_subtransaction()` abort properly.
- **The 0.2.0 to 0.3.0 update matches a fresh install.** I compared `proven_calibrate`,
  `proven_calibrate_text`, `proven_measure_recall`, `proven_recalibrate`, `proven_verify`,
  `vquery(text, regclass, float8)`, `vquery_l2(text, regclass, float8)` and the views with
  whitespace normalized. They are the same apart from `CREATE OR REPLACE`. The unqualified `=`,
  `@>` and `&&` in the operator classes resolve to `pg_catalog`.
