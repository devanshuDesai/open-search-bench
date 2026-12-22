# Red team round 38: round 37's fixes (library 1e5fd01f)

Written by a sub-agent on 2026-12-18 at our request, a code review only (it ran nothing), against the uncommitted fixes of rounds 34 to 37 in pg_proven (on f70251d). What we changed in answer is in JOURNAL P142.


Scope: the W1–W5 fixes in /home/user/pg-once-c2 (src/am.rs, src/vquery.rs). Nothing was compiled or run.

## Verdict

None of the fixes makes the scan return wrong rows, miss rows or crash. I found one MEDIUM gap in the W1 fix, plus one MEDIUM pre-existing issue that the brief's question 3 asks about. The other findings are LOW.

## Findings

### MEDIUM 1: a one-name query copies its sets with an infallible allocation the budget does not count
- vquery.rs:302 returns a bare `Term` root as `Cow::Borrowed`.
- vquery.rs:239 then calls `m.into_owned(), s.into_owned()`. That is `HashSet::clone`, and hashbrown allocates the clone infallibly.
- `left` never counts this copy. The term sets (`may`/`sure` in `query_rows`, am.rs:5909) stay alive until `query_rows` returns.
- Result: peak memory is twice what the budget counted. If the copy fails, the backend aborts instead of raising an ERROR. That is the W1 failure mode.
- This hits the most common query shape: `"a"`, `(a)`, `a OR a` and `CONTAINS a` all reduce to a bare Term.
- Scenario:
  - At the default budget floor (16.7M entries), a radius that matches about 16M rows builds two sets of about 300 MB each (fallible). The clone then asks for about 600 MB more (infallible).
  - work_mem and hash_mem_multiplier are USERSET, so any role can raise the budget to many GB.
  - Under vm.overcommit_memory=2, a failed clone ends every session.
- Fix: move the sets out instead of copying. Pass `may`/`sure` by value and `mem::take` the term's sets. Or copy them with `try_reserve` and count the copy against `left`.
- This is not new (the old code called `may[t].clone()`), but the README now says "a failed allocation is an ERROR".

### MEDIUM 2 (pre-existing, on the ==> path): reading a vquery or an `==> ANY` array allocates infallibly, outside the budget
- `array_elements` (vquery.rs:351) collects every element Datum into a Rust Vec with `collect()`, which allocates infallibly. Its size is n × 8 B, up to about 1 GB.
- `vquery::read` (vquery.rs:394) does this for both names and vectors on every call. That includes every unsure row in the recheck operator. So each call is still O(names), even when the query uses one name.
- At rescan (am.rs:6398-6400), `==> ANY($1)` calls `Vec::with_capacity(datums.len())` and then `read` once per element. Every `Query` stays alive until the scan ends.
- Neither cost counts against the budget or `VQUERY_HELD`.
- Bitmap scans rescan when the plan starts. So a UNION ALL of N branches with `==> ANY($1)`, where $1 is a 1 GB array of tiny vqueries on a low-dimension index, holds about N × 1–1.5 GB of Rust memory at ExecutorStart. All of it is infallible.
- Fix: iterate the deconstructed `values`/`nulls` pointers in place instead of collecting them. Build `any` with `with_room`, and count queries (or their bytes) against the budget.

### LOW 1: lazy list holds the table pass from rescan to first fetch
- When there is no cache, a rebuild is running and `proven.rebuild_wait = -1`, amrescan keeps the pass from `wait_for_cache` (am.rs:6434) and only sets `due`.
- The pass is released in `rows_that_may_match` after `each_table_row`. Before this change, that happened inside amrescan.
- Bitmap index scans rescan at ExecInit. So an opened but unfetched cursor holds one of `proven.rebuild_passes` (default 1) until it is fetched or closed. So does a UNION ALL branch that a LIMIT never reaches, until the statement ends.
- Meanwhile, other sessions' scans of that index wait for the rebuild instead of reading the table.
- The `table_pass` doc ("a cursor left open … holds none") no longer holds for bitmap scans. Ordered scans already behaved this way.
- Fix: when `!ordered`, set `st.pass = None` in amrescan; `table_pass` takes a pass again at fetch.

### LOW 2: table-mode lists are not counted
- In table mode (no cache, too big to grow, or damage), the branch at am.rs:5693-5708 holds 16 B for every row the filter quals keep, until the scan ends.
- Neither `HeldRows` nor the budget counts these lists. Example: a UNION ALL of plain index scans in table mode uses N × table × 16 B.
- The allocation is fallible (`room_for`), so a failure is an ERROR, not an abort. But the "session budget" does not cover these lists.

### LOW 3: every_page scans no longer check for damage
- An every_page scan never calls `make_due` (amgetbitmap returns before it; amgettuple raises an ERROR).
- So the ids/heads damage check in the `asked.is_empty()` branch (am.rs:5712) is now unreachable.
- The comment at am.rs:6308 ("still reads and checks its own rows … so that damage … is found") is now false.
- A side effect is good: in table mode such a scan no longer makes a useless full pass, or raises the non-owner ERROR.
- Fix: delete the branch and the comment, or check damage explicitly.

### LOW 4 (pre-existing): NULL elements shift the name-to-vector pairing
- `array_elements` drops NULLs from both arrays before the length check.
- So `names {a,NULL}` with `vectors {NULL,v}` pairs `a` with `v` and raises no error.
- The index and the recheck agree, so the scan's results match a sequential scan. Only the meaning is silently wrong.
- Fix: refuse NULL elements.

### LOW 5: nits
- am.rs:5360: `shown.drains += 1` runs before the W3 check, so EXPLAIN reports a pass that never ran.
- The 64 KB check comes before the text copy, but `pg_detoast_datum(datum)` (vquery.rs:385) still copies the whole vquery if the value is toasted. It does this on every call, per row in the recheck. The copy is a fallible palloc, so this is not a crash risk. The README wording overstates the fix.
- `at_least`'s count map (up to `left` entries × 17 B) is not charged against `left`, so it can briefly sit alongside a result of the same size.
- `set_room` doubles capacity before `over` checks, so a term set can briefly reach about 2× the budget's capacity. Both allocations are fallible.
- If work_mem is lowered after a list is built, `others` can exceed the budget, and `over(held)` then fails even a query that matches no rows.

## Areas that hold

**1. Lazy list.** No wrong or missing rows.
- The keys, quals, `include`, `mapped` and `live` are all read at rescan and owned in Rust. Nothing reads `sk_argument` at fetch time.
- `st.at` resets at rescan.
- SERIALIZABLE: unordered scans `lock_whole` at rescan, and `rows_from_the_table` locks again, so locks come before any row.
- The damage fallback works at fetch: `from_the_table` sets `due`, and `rows_from_the_table` recurses into table mode.
- The AM has no mark/restore, no backward scans and no parallel scans. `kill_prior_tuple` is ignored on this path, as before.
- At fetch, the snapshot (`xs_snapshot`, registered until ExecutorEnd) and the memory context (es_query_cxt; `each_table_row` uses its own context) are the same as at rescan.
- `amgetbitmap`'s `take()` is safe: every executor call to `index_getbitmap` follows a rescan.
- In table mode, `each_table_row` re-checks the role at fetch, so the lazy build respects the fetching role.

**2. VQUERY_HELD.** No upward leak or double count.
- `HeldRows` is set at the very end of `rows_that_may_match`, so there is no error window between `new()` and storing it.
- The count is dropped on rescan, after the bitmap is built, at amendscan, and by the memory-context callback. That callback fires on reset too: SPI execCxt at subtransaction abort, portal drop, ERROR.
- A failed portal keeps the count until it is dropped, and that matches memory it really holds.
- WITH HOLD cursors run ExecutorEnd at commit.
- No user code runs while a cache-path list is built, so no reentry is possible.
- The only bypasses are LOW 2 and MEDIUM 1.

**3. Arithmetic.**
- `gather` allows exactly `left` entries.
- `made` cannot underflow.
- Sums use `saturating_*` where it matters.
- `union_into` and `meet` are fallible.
- `rows`/`tids` use `with_room`.
- The only remaining infallible large allocation on this path, besides `within_also`, is MEDIUM 1 (plus MEDIUM 2's pre-existing ones).

**4. vquery::read.**
- `varlena_to_byte_slice` uses VARSIZE_ANY/VARDATA_ANY, so short headers are handled. Array elements are aligned, and `pg_detoast_datum_packed` does not copy them.
- After the length check, name indices match vector indices.
- First duplicate wins, as before. Missing names still raise an ERROR.
- The zero-vector and dimension checks now apply only to used vectors. The index path and the recheck agree, and the README documents the change.
- `toast_raw_datum_size` reads the compressed inline size without decompressing. In a composite value, fields are never stored out of line.

**5. drain W3/W4.**
- On success, `AtEOXact_GUC(false, nest)` pops exactly the level from `NewGUCNestLevel`, inside the subtransaction, as `index_build` does.
- On error, `AbortSubTransaction` runs `AtEOXact_GUC(false, s->gucNestLevel)` (which pops higher levels too) and `SetUserIdAndSecContext(prevUser, …)`.
- What the owner's code can still leave behind is the same as under Postgres's own security-restricted index builds: session advisory locks, sequence state, and temp objects if a temp schema already exists.
- Returning false at W3 is safe: `drain_now` has already set `drain_at = 0`, so the scan goes on through the index and never tries the pass again.

**6. W5.** No input reaches the cast before a refusal.
- `want` always comes from an operator family a superuser made.
- A cast from a domain uses its base type's cast.
- Text casts to text with no function.
- Nothing uses `queries` before the checks.
