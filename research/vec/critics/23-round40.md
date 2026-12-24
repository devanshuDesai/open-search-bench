# Red team round 40: the migration tool and the benchmark claims, read by another vendor's model (pg_proven 0.3.1)

Written on 2026-12-24 at our request by a language model of another vendor, from a copy of the code, the tests and our reports, with no network and no Postgres server. We asked for four parts. Two gave a report: the migration tool and the switch guide (part 3), and the benchmark claims (part 4). The other two, on durability and concurrency (part 1) and on numerics (part 2), were stopped by that vendor's own safety filter before they gave one, and we did not ask again in other words. So this round says nothing on those two subjects, beyond two notes that part 2 left: the recall table under inner product, which was a real fault, and queries long enough to overflow. Both are in the journal (P154).

The texts below are the reviewer's. What we did with each finding is in JOURNAL P155.

---

## Part 3: the migration tool and the switch guide

**Verdict: I would not approve an enterprise migration using the published procedure yet.** The migration tool can delete unrelated rows, drop indexes the operator did not select, leave partitions without a usable vector index, and report successful verification of missing embeddings.

I reviewed the operational and migration code offline. I did not modify files or use the network. I could not run PostgreSQL here. I checked several Python paths with in-memory test doubles and confirmed the installer’s shell error-handling behavior. The server tests below remain to be run.

I have excluded security vulnerability discovery, access-control bypass testing, and resource-exhaustion attacks. This is therefore **not a security certification**.

Paths below are relative to `pg_proven/`. I consulted the earlier reviews after compiling my own findings.

## Migration from other stores

### M1 — `prune` can delete rows from an unrelated replacement table

**Critical · 99% confidence**

`tools/proven_migrate.py:575–586, 619–623, 765–800`

The progress record identifies a destination by its schema and table name. It stores no relation OID or other identity. `prune` does not even check that the destination still has its vector columns.

1. Copy a Qdrant collection containing IDs 1 and 2 into `docs`.
2. Rename `docs` and create an unrelated table called `docs`.
3. Run the original `prune` command.

The old progress record authorizes the deletion. The second source lookup and `xmin` check both succeed for an unchanged row of the replacement table.

**Test**

```sql
ALTER TABLE docs RENAME TO archived_docs;
CREATE TABLE docs (id text PRIMARY KEY, important text);
INSERT INTO docs VALUES ('1','keep'), ('99','irreplaceable');
```

```sh
python3 tools/proven_migrate.py qdrant --name docs \
  --table docs --wait 0 prune
```

```sql
TABLE docs;
```

Row 99 disappears. The deletion guard permits one deletion out of two. The original Qdrant collection has never contained this row.

### M2 — Two successful dual writers can leave a missing row after verification

**High · 100% confidence**

`docs/switch.md:160–168`, `tools/proven_migrate.py:714–725, 651–660`, `tests/migrate.py:508–543`

The generated application statements have no version check, ordering mechanism, or persistent record of deletions. Writing to the source first does not establish the same order in both stores.

**Test**

Start with ID 1 in both stores.

1. Writer A deletes 1 from Qdrant. Pause A before its PostgreSQL deletion.
2. Writer B recreates 1 in Qdrant and commits its PostgreSQL upsert.
3. Run `check --sample 1 --k 1`. Both stores agree.
4. Resume A.

```sql
DELETE FROM docs WHERE id = '1';
SELECT * FROM docs WHERE id = '1';
```

PostgreSQL now lacks a record that exists in Qdrant. Both writers completed successfully and followed the specified order.

The supplied migration test has one application writer and stops it before verification. It cannot establish the advertised guarantee for concurrent writers.

### M3 — An excluded OpenSearch vector becomes NULL and passes a full check

**High · 98% confidence**

`tools/proven_migrate.py:385–391, 418–430, 824–827, 877–885, 911–918`

The reader rejects `_source.enabled = false`, but accepts a mapping that excludes the vector field from `_source`.

A missing field becomes `None`. The checker reads the same incomplete representation, accepts two NULLs as equal, and skips search testing when no sampled row contains a vector.

**Test**

Create a local OpenSearch index `docs` with this mapping and insert several documents containing valid vectors.

```json
{
  "settings": {"index.knn": true},
  "mappings": {
    "_source": {"excludes": ["embedding"]},
    "properties": {
      "embedding": {
        "type": "knn_vector",
        "dimension": 3,
        "method": {
          "name": "hnsw",
          "engine": "faiss",
          "space_type": "l2"
        }
      }
    }
  }
}
```

```sh
M="tools/proven_migrate.py opensearch --name docs --table docs"
python3 $M copy
python3 $M check --sample 10000
echo $?
```

```sql
SELECT count(*), count(embedding) FROM docs;
```

Expect a successful check with zero non-NULL embeddings. I reproduced the checker's successful return with this response shape in memory. Moving reads at this point loses vector search results.

### M4 — An alias covering several indexes can collapse distinct documents

**High · 99% confidence**

`docs/switch.md:155`, `tools/proven_migrate.py:385–388, 430, 617, 651–660`

The tool explicitly accepts aliases spanning indexes with identical vector mappings. It discards the backing index name and uses `_id` alone as the PostgreSQL primary key.

**Test**

Create OpenSearch indexes `january` and `february` with the same vector mapping. Give each a document with `_id = 7`, different vectors and different titles. Put both behind alias `history`.

```sh
python3 tools/proven_migrate.py opensearch \
  --name history --table history copy
```

```sql
SELECT id, metadata FROM history;
```

Only one document survives. The ordinary copy silently ignores the conflict. A subsequent count check should detect the missing document. `copy --overwrite` cannot represent both documents either.

## Switching an existing pgvector installation

For the following tests, use a disposable cluster with both extensions installed and an `items(id int, embedding vector(32))` table populated with varied vectors. Start each test independently.

```sh
move_items() {
  python3 tools/proven_migrate.py pgvector --table items "$@"
}
```

### P1 — `--old` does not restrict which indexes `finish` drops

**High · 100% confidence**

`docs/switch.md:63–66`, `tools/proven_migrate.py:992–1003, 1237–1243, 1253`

`--old` selects an operator class. Every whole index with that operator class enters `self.old`. The named index merely sorts first.

**Test**

```sql
CREATE INDEX primary_ann ON items
  USING hnsw (embedding vector_l2_ops) WITH (m = 16);

CREATE INDEX alternate_ann ON items
  USING hnsw (embedding vector_l2_ops) WITH (m = 8);
```

```sh
move_items --old primary_ann build
move_items --old primary_ann switch
move_items --old primary_ann finish
```

```sql
SELECT to_regclass('primary_ann'), to_regclass('alternate_ann');
```

Both are gone. I confirmed the selection logic with simulated catalog rows. The DBA loses the separately tuned fallback index too.

### P2 — Resuming an interrupted partition build leaves completed children hidden

**High · 99% confidence**

`tools/proven_migrate.py:1066–1075, 1143–1165, 1210, 1229–1243`, `src/hide.rs:103–120`

The tool hides every child index before building them. It removes those individual names only after the entire batch finishes.

On restart, the query at lines 1150–1152 excludes children already attached. Their individual hide entries remain forever. `switch` removes the parent's entry only.

**Test**

Create a partitioned table `p` with two populated partitions `a` and `b` and a parent HNSW index. Run the following from the extension directory to stop immediately after the first successful attachment.

```sh
PYTHONPATH=tools python3 - pgvector --table p build <<'PY'
import proven_migrate as m
original = m.InPlace.patient

def stop_after_attach(self, statement):
    original(self, statement)
    if "ATTACH PARTITION" in statement.as_string(self.conn):
        raise SystemExit("simulated interruption")

m.InPlace.patient = stop_after_attach
m.main()
PY
```

```sh
M="tools/proven_migrate.py pgvector --table p"
python3 $M build
python3 $M switch
python3 $M finish
```

```sql
LOAD 'pg_proven';
SHOW proven.hide_indexes;
SET enable_seqscan = off;
EXPLAIN SELECT * FROM a
ORDER BY embedding <-> array_fill(1::real, ARRAY[32])::vector
LIMIT 10;
```

Expect `a_embedding_proven` to remain hidden. The first partition must scan and sort after losing its HNSW index.

I reproduced this exact setting transition in memory. `tests/once.py:14008–14013, 14150–14154` checks the set of access methods found anywhere in the plan. One working partition can satisfy that assertion.

### P3 — A hidden inner-product index can stop production writes, even after `back`

**High · 99% confidence**

`tools/proven_migrate.py:1122–1137, 1215–1224`, `src/am.rs:2162–2168, 2358–2363, 2553–2558, 4013–4015`, `README.md:959–979`

The generated index gets the default norm limit of approximately 1.1 times the longest existing vector. Hiding the index affects planning only. Every new row must still satisfy that limit.

**Test**

Populate `items` with 20,000 varied vectors whose coordinates are between zero and one.

```sql
CREATE INDEX old_ip ON items USING hnsw (embedding vector_ip_ops);
```

```sh
move_items build
```

```sql
INSERT INTO items VALUES
  (30001, array_fill(2::real, ARRAY[32])::vector);
```

Run `switch`, then `back`, and repeat the insert.

Both attempts should raise `NUMERIC_VALUE_OUT_OF_RANGE`. The same insert succeeds after dropping the proven index.

The README describes the limit. The switch guide does not warn that `build` introduces a new write restriction that `back` cannot remove.

### P4 — A lagging standby loses its usable index during cutover

**High · 98% confidence**

`tools/proven_migrate.py:980–985, 1018–1030, 1097–1101, 1203–1211`, `tests/once.py:14049–14055`

`ready()` checks the primary's catalog. The standby checks establish recovery status and connection counts. Nothing waits for replay of the completed index build.

**Test**

Use an asynchronous physical standby that already has the HNSW index. On the standby:

```sql
LOAD 'pg_proven';
SELECT pg_wal_replay_pause();
SELECT pg_get_wal_replay_pause_state();
```

Wait for `paused`. On the primary:

```sh
move_items --standby "$STANDBY_DSN" build
move_items --standby "$STANDBY_DSN" switch
```

On the standby:

```sql
SHOW proven.hide_indexes;
SELECT to_regclass('items_embedding_proven');
SET enable_seqscan = off;
EXPLAIN SELECT * FROM items
ORDER BY embedding <-> array_fill(1::real, ARRAY[32])::vector
LIMIT 10;
SELECT pg_wal_replay_resume();
```

The old index is hidden while the new one is absent. Queries scan the table. The existing test waits for replication **after** each command, before inspecting plans.

### P5 — `finish` can strand existing pooled sessions

**High · 99% confidence**

`docs/switch.md:93–95`, `tools/proven_migrate.py:1077–1085, 1233–1243`

The tool tells the DBA to reset a conflicting role or database setting. That changes the defaults for subsequent connections. Existing connections retain their previous setting.

**Test**

After `build`, using a database called `testdb`:

```sql
ALTER DATABASE testdb
  SET proven.hide_indexes = 'items_embedding_proven';
```

Open application connection B and keep it open. Run `switch` and attempt `finish`. Follow the tool's instruction:

```sql
ALTER DATABASE testdb RESET proven.hide_indexes;
```

Run `finish` again from a fresh connection. In B:

```sql
LOAD 'pg_proven';
SHOW proven.hide_indexes;
SET enable_seqscan = off;
EXPLAIN SELECT * FROM items
ORDER BY embedding <-> array_fill(1::real, ARRAY[32])::vector
LIMIT 10;
```

B still hides the proven index. The HNSW index has been dropped. The pool needs to reconnect or reset its sessions.

### P6 — Two databases can overwrite each other's migration settings

**High · 98% confidence**

`tools/proven_migrate.py:1040–1047, 1061–1075`

`pg_advisory_lock` is database-local. `postgresql.auto.conf` is cluster-wide. The read, modify and write sequence therefore has no mutual exclusion across databases.

**Test**

Create databases `one` and `two`, each containing `items` and its own HNSW index. In two terminals run:

```sh
PGDATABASE=one python3 -m pdb tools/proven_migrate.py \
  pgvector --table items build
```

Use `PGDATABASE=two` in the other terminal. In both debuggers:

```text
break 1064
continue
```

Both can reach that breakpoint after reading the old configuration. Continue terminal one through completion, then terminal two.

```sql
SELECT setting FROM pg_file_settings
WHERE name = 'proven.hide_indexes' AND applied;
```

The later write can remove the first database's entry. Its newly built index becomes visible before its intended cutover.

### P7 — The printed rollback command does not restore a partitioned index

**Medium · 97% confidence**

`docs/switch.md:63`, `tools/proven_migrate.py:1005–1011, 1237–1242`

The rollback command is `pg_get_indexdef()` for the partitioned parent. PostgreSQL emits `ON ONLY` for that definition. The tool does not save the child definitions and attachment commands.

**Test**

Before migrating a partitioned table:

```sql
SELECT pg_get_indexdef('parts_hnsw'::regclass);
```

Run `build`, `switch`, `finish`. Execute exactly the printed restoration command.

```sql
SELECT indisvalid,
       (SELECT count(*) FROM pg_inherits
        WHERE inhparent = 'parts_hnsw'::regclass) AS children
FROM pg_index
WHERE indexrelid = 'parts_hnsw'::regclass;
```

Expect an invalid parent with no attached children. The old search path has not been restored.

## Verification and monitoring

### V1 — `compare` can compare an approximate search against itself

**High · 99% confidence**

`tools/proven_migrate.py:926–939, 1176–1200`, `src/am.rs:6763–6774`

Both `check` and `compare` set `proven.recall = 1` for their reference answer. Neither clears `proven.probes`. A positive probe count takes precedence.

**Test**

Use at least 20,000 varied 32-dimensional vectors and an HNSW L2 index. Run `build`, then:

```sh
PGOPTIONS='-c proven.probes=1' \
  python3 tools/proven_migrate.py pgvector --table items \
  --queries-from-rows 100 compare
```

The supposedly exact and target proven searches both use one probe. On unchanged data, they can report perfect agreement.

Check the same queries independently with a forced full scan:

```sql
SET enable_indexscan = off;
SET enable_bitmapscan = off;
SELECT id FROM items
ORDER BY embedding <-> array_fill(0.5::real, ARRAY[32])::vector
LIMIT 10;
```

Compare against the indexed one-probe answer. The SQL function `proven_measure_recall` already clears probes at `src/am.rs:8240`. The migration tool should do the same.

### V2 — Calibration can measure the wrong index and save its results

**High · 99% confidence**

`src/am.rs:8098, 8126–8129, 8140–8149, 8174–8175, 8331–8334`, `sql/pg_proven--0.2.0--0.3.0.sql:210–213, 409–412`

The plan check interpolates the index name into a SQL `LIKE` pattern. An underscore matches any single character.

Consequently, an index called `ann_1` accepts a plan using `annx1`.

**Test**

```sql
CREATE INDEX ann_1 ON items USING proven (embedding vector_l2_ops);
CREATE INDEX annx1 ON items USING hnsw (embedding vector_l2_ops);

SET proven.hide_indexes = 'ann_1';
SET enable_seqscan = off;

EXPLAIN SELECT ctid FROM items
ORDER BY embedding <-> array_fill(0.5::real, ARRAY[32])::vector
LIMIT 10;

SELECT * FROM proven_measure_recall(
  'ann_1', 0.99, ARRAY(SELECT embedding FROM items LIMIT 100)
);

SELECT * FROM proven_calibrate(
  'ann_1', ARRAY(SELECT embedding FROM items LIMIT 100)
);

SELECT * FROM proven_calibration('ann_1'::regclass);
```

The plan uses HNSW. Both functions can accept it. Calibration then saves measurements against the hidden proven index. Changing `proven.probes` has no effect on HNSW, so the saved calibration can be badly misleading.

## Installation, upgrades and DBA instructions

### O1 — The tar installer reports success after failed installation

**Medium · 100% confidence**

`packaging/install.sh:9, 18–22`

Both `install` commands are the left side of `&&`. Shell `set -e` does not exit on their failure. The final successful `echo` supplies exit status zero.

**Test**

As an ordinary OS user without write access to a matching PostgreSQL installation, run the extracted release installer:

```sh
./install.sh /usr/lib/postgresql/18/bin/pg_config
echo "status=$?"
```

Expect permission errors followed by `installed in ...` and `status=0`.

This also permits a partial upgrade when the SQL files succeed and the library copy fails. I confirmed the shell control-flow behavior locally.

### O2 — Reconnecting does not upgrade a preloaded library

**High · 99% confidence**

`README.md:473–475, 2499–2501`, `src/lib.rs:288–292, 603–616`, `sql/pg_proven--0.3.0--0.3.1.sql:1–2`

The README permits replacing the library and letting sessions reconnect. On Linux, a preloaded library remains mapped in the postmaster. New backends inherit it.

The SQL upgrade changes only the catalog version.

**Test**

Start PostgreSQL with 0.3.0 and:

```conf
shared_preload_libraries = 'pg_proven'
```

Install the 0.3.1 package without restarting. Reconnect and run:

```sql
ALTER EXTENSION pg_proven UPDATE;
SELECT extversion FROM pg_extension WHERE extname = 'pg_proven';
SELECT name FROM pg_settings WHERE name = 'proven.hide_indexes';
```

The catalog can show 0.3.1 while the new setting is absent. Restart and repeat the last query.

A migration relying on the new planner hook cannot safely proceed merely because the catalog shows 0.3.1.

### O3 — The managed-database schema-change instruction leaves new columns unreplicated

**High · 100% confidence**

`docs/switch.md:105–118, 130`, `tests/once.py:14301–14312`

The example publication has an explicit column list. The later instruction says to add a column on both servers, subscriber first. That does not extend the publication's column list.

**Test**

After completing the documented subscription setup, execute on the subscriber and then the publisher:

```sql
ALTER TABLE docs ADD COLUMN embedding_v2 vector(3);
```

On the publisher:

```sql
UPDATE docs SET embedding_v2 = '[1,2,3]' WHERE id = 1;

SELECT attnames FROM pg_publication_tables
WHERE pubname = 'search' AND tablename = 'docs';
```

Wait for replication to catch up. On the subscriber:

```sql
SELECT embedding_v2 FROM docs WHERE id = 1;
```

The value remains NULL. The DBA must also change the publication and arrange a backfill.

### O4 — The embedding-model change can discard the only embedding for live rows

**High · 99% confidence**

`docs/switch.md:196–214, 496–505`, `tests/switch.py:151–152`

The instructions add a nullable replacement column, backfill it, build an index, change queries and drop the old column. They omit concurrent write handling and a completeness check.

**Test**

```sql
CREATE TABLE model_test (
  id int PRIMARY KEY,
  embedding vector(3) NOT NULL
);

INSERT INTO model_test VALUES (1, '[1,0,0]');
ALTER TABLE model_test ADD COLUMN embedding_v2 vector(4);
UPDATE model_test SET embedding_v2 = '[1,0,0,0]';

-- An existing application writer arrives after the backfill.
INSERT INTO model_test VALUES (2, '[0,1,0]', NULL);

CREATE INDEX CONCURRENTLY model_new ON model_test
  USING proven (embedding_v2 vector_cosine_ops);

ALTER TABLE model_test DROP COLUMN embedding;
TABLE model_test;
```

Row 2 now has no embedding at all. Its previous embedding is gone. The published test executes only the `ADD COLUMN` portion.

### O5 — The example command sequence cannot finish

**Low · 100% confidence**

`docs/switch.md:48–53`, `tools/proven_migrate.py:1215–1220, 1229–1232`

The example runs `switch`, `back`, then `finish`. `back` reveals the old index, and `finish` explicitly refuses that state.

**Test**

```sh
move_items build
move_items switch
move_items back
move_items finish
```

The final command exits with `a server still uses the old index: run switch first`. The example needs another `switch` before `finish`.

## What checked out

- The calibration, recall measurement, recalibration and verification function bodies in the 0.2.0-to-0.3.0 upgrade script match the current definitions in `src/am.rs`.
- The 0.3.0-to-0.3.1 SQL update contains no index rewrite. No reverse SQL migration ships.
- The kernel revision in `Cargo.toml:20` matches `Cargo.lock:1122`.
- The package workflow exercises both package formats on both PostgreSQL majors and both architectures. Its smoke test covers fresh installations only.
- `prune` does recheck the source and compare `xmin` before deletion. Those protections address concurrent row replacements, while leaving M1 unresolved.

The strongest reasons to delay adoption are M1, M2, P2, P3 and V2. They affect data preservation, production writes, rollback or the evidence used to approve a switch.

## Findings summary

“Known before” refers to the supplied earlier reviews. “Partly” means an earlier review identified the underlying behavior without covering this migration failure.

| ID | Severity | Confidence | One-line claim | Known before |
|---|---|---:|---|---|
| M1 | Critical | 99% | Stale progress lets `prune` delete unrelated replacement-table rows. | No |
| M2 | High | 100% | Concurrent source-first writers can leave verified rows missing. | No |
| M3 | High | 98% | Excluded source embeddings become NULL and pass verification. | No |
| M4 | High | 99% | Identical document IDs across an alias collapse into one row. | No |
| P1 | High | 100% | `--old` can drop additional indexes with the same operator class. | No |
| P2 | High | 99% | Interrupted partition builds leave completed child indexes hidden. | No |
| P3 | High | 99% | Hidden inner-product indexes reject writes even after rollback. | Partly |
| P4 | High | 98% | Cutover can hide the only usable index on a lagging standby. | No |
| P5 | High | 99% | Existing pooled sessions can lose both search paths after `finish`. | No |
| P6 | High | 98% | Concurrent database migrations can overwrite cluster-wide settings. | No |
| P7 | Medium | 97% | Printed rollback DDL omits partition child indexes. | No |
| V1 | High | 99% | Inherited probe settings invalidate the exact comparison baseline. | No |
| V2 | High | 99% | A wildcard plan check can save calibration from another index. | No |
| O1 | Medium | 100% | The tar installer returns success after failed file copies. | No |
| O2 | High | 99% | Reconnection leaves a preloaded old library running after upgrade. | Partly |
| O3 | High | 100% | Adding columns on both servers does not extend the publication. | No |
| O4 | High | 99% | The model-change procedure can discard live rows' only embeddings. | No |
| O5 | Low | 100% | The documented `back` followed by `finish` sequence fails. | No |

---

## Part 4: the benchmark claims

# Independent review of pg_proven 0.3.1

**Verdict: I would approve a pilot. I would not approve an enterprise-wide replacement of pgvector HNSW on this evidence.**

The speed advantage on several high-recall workloads looks credible. The evidence for the size of that advantage, its persistence under production conditions, and the safety of the recommended migration procedure is weaker.

I found 15 issues worth defending. Four can directly mislead a migration decision. One recommended SQL rewrite returns wrong rows.

I reviewed the supplied files offline. I reproduced the ground-truth error and two statistical calculations locally. There was no PostgreSQL server, so the server tests below are proposed reproductions, not results I observed.

I completed my independent list before consulting the earlier reviews. The last column of the final table records whether those reviews identified the issue.

For brevity, `R` means `bench/REPORT.md`, `D` means `pg_proven/README.md`, `S` means `pg_proven/docs/switch.md`, `M` means `pg_proven/tools/proven_migrate.py`, and benchmark script paths are relative to `bench/lab_vec/`.

## A. Benchmark claims

### 01. The switch guide's HNSW numbers lack a reproducible release comparison

**High · 99%**

> “At `ef_search` 200: 0.995 in 1.0 ms, against 0.990 in 4.9. With 8 clients near 0.99, 3.4 to 3.9 times the queries a second.”

— S:33

I cannot reconstruct the latency pairs from the supplied report. The default HNSW sweep even skips 200, going from 160 to 320 (`pgbench.py:58`). Custom settings are possible, but the corresponding run is missing.

The throughput range has a different problem.

- The original comparison was 3,248 versus 839 queries/s.
- Subsequent proven measurements averaged 2,863 and 2,900.
- HNSW was never measured again. R:74 explicitly admits this.
- The original recall figures were 0.9944 and 0.9866 respectively. HNSW missed a strict 0.99 threshold.

The lower ratio combines later proven results with the original HNSW result. The upper ratio uses the original single favorable run.

R:34–41, 123–135 and 155–178 identify the historical builds. `cloud/setup.sh:26–33` installs extension `04b7266` and kernel `67029a5`. The release under review uses kernel `5a92a96` (`pg_proven/Cargo.toml:3,20`).

The guide's further assertion that pgvector 1.0.0 was no faster (S:27) also lacks a corresponding performance comparison in the supplied report.

**Effect.** A buyer cannot verify the advertised gain for the software being installed.

**Test.** On the release, run the following with pgvector 0.8.7 and 1.0.0 separately.

```sh
python pgbench.py run cohere-1m hnsw --nq 500 \
  --settings 'e40:SET hnsw.ef_search=40' \
  --settings 'e200:SET hnsw.ef_search=200'
```

Run proven alongside each, alternate engine order, rebuild each graph three times, and publish the individual results. Repeat with eight clients at settings that both exceed 0.99 recall.

**Correction.** “One historical eight-client comparison measured 3,248 versus 839 queries/s at recalls of 0.9944 and 0.9866. A paired comparison of the shipping release remains outstanding.”

### 02. The 10M HNSW comparison contradicts its own harness

**High · 99%**

> “HNSW was built on full vectors (19.5 GB, read from disk on this machine) and not on `halfvec`, as proven was”

— R:92

`pg10m.py:3–7,70–74,152–161` says every engine indexes the same `halfvec(768)` column. Both HNSW definitions use `halfvec_cosine_ops`.

The report describes a separate historical build using `resume.py` (R:2024–2028). That script is absent. The supplied evidence cannot establish which representation produced the published HNSW result.

There is a second problem with the advertised 13–15× advantage. The machine had 15 GB of RAM, the graph occupied 19.5 GB, construction effort was 64, and 72% of rows were inserted after the initial build. Proven used a hand-selected 12,649 lists. Its default configuration was slower and never rerun on the final build (R:92,2018–2046).

These limitations are partly disclosed. They still prevent generalization.

**Effect.** A buyer with enough RAM for HNSW may see a much smaller advantage.

**Test.** Recover the historical database or its schema records.

```sql
SELECT pg_get_indexdef(indexrelid),
       pg_size_pretty(pg_relation_size(indexrelid))
FROM pg_index
WHERE indrelid = 'items'::regclass;

SELECT format_type(atttypid, atttypmod)
FROM pg_attribute
WHERE attrelid = 'items'::regclass
AND attname = 'embedding';
```

Repeat on a 128 GB machine. Give both engines identical input precision. Test HNSW `(m,ef_construction)` of `(16,64)`, `(16,200)` and `(32,400)`, and both proven list configurations. Repeat under a 16 GB memory limit.

**Correction.** “On one memory-constrained host, our tuned proven index beat one disk-bound HNSW graph by 13–15× near 0.965 recall. We have not established the corresponding in-memory advantage.”

### 03. Two alleged HNSW limits are limits of the experiment

**Medium · 100%**

> “HNSW returns at most `ef_search` rows, so below 160 it cannot find 80% of the 100.”

— R:650

Even accepting that row limit, 80 through 159 candidates can contain 80 true neighbors.

The supplied sweep jumps directly from 80 to 160 (`pgbench.py:58`). The empty HNSW entries at lower recall in R:643–644 do not establish impossibility.

The same reasoning appears again.

> “pgvector caps `ef_search` at 1,000, so 0.95 is about its ceiling here.”

— R:2062

The binary-quantized harness reranks at most 800 candidates and explicitly disables iterative scans (`pg10m.py:75–82`). Even the last run uses 800 candidates with `ef_search=1000`.

**Effect.** Potentially competitive HNSW operating points disappear from the comparison.

**Test.**

```sh
for e in 80 100 120 140 159 160; do
  python pgbench.py run openai-500k hnsw --k 100 --nq 300 \
    --settings "e$e:SET hnsw.ef_search=$e"
done
```

For binary HNSW, repeat the query in `pg10m.py:80–81` with 1,000, 2,000 and 4,000 candidates, iterative scanning enabled, adequate scan memory, and an explicit final cosine sort. Record actual candidate counts.

**Correction.** “The best binary HNSW configuration we tested reached 0.9507 recall. We did not establish its maximum.”

### 04. The filtered benchmark gives the ordinary PostgreSQL alternative a worse measurement protocol

**Medium · 100%**

> “Each engine reads only its own indexes. 100 queries, LIMIT 10”

— R:1076

The B-tree/GIN alternative receives only 20 queries, one timed pass, and no query warm-up. Proven normally receives 100 queries, an untimed pass and three timed passes.

`skewfilters.py:208–230` implements that difference. Line 54 also disables parallelism for the ordinary filtering alternative. The same sample-size asymmetry exists in `pgbench.py:373–385`.

This matters particularly for tenant 1000, where the reported difference is only 0.38 versus 0.44 ms (R:1085).

The switch guide additionally promotes 0.7 versus 4.4 versus 227 ms for a 1,000-row tenant (S:33). Those figures combine separate experiments (R:1007–1013,1022–1027). The 227 ms figure comes from only 20 searches. All repeatedly query one tenant.

R:90 itself reports a different workload where changing tenants costs proven 0.653 ms against 0.294 ms for the B-tree, on smaller tenants.

**Effect.** An ordinary PostgreSQL plan may be more competitive than the sales table suggests.

**Test.** Run `python skewfilters.py run prefilter proven --nq 100` and inspect the logged `nq` and `pass_medians` fields. Then give both the same 1,000 queries, warm-up and timed passes. Repeat with randomly selected tenants and normal planner choices, retaining the B-tree and GIN indexes.

**Correction.** Publish separate results for repeated tenants, changing tenants and the fastest naturally chosen PostgreSQL plan.

### 05. The skewed-tenant recall figure measures the wrong tenant distribution

**Medium · 100%**

> “tenant t has weight 1 / (t + 1), for its rows and its transactions alike”

— D:2040–2041

The transaction generator follows those weights (`serial.py:284–292`). The recall checker uses `i % TENANTS` instead (`serial.py:173–175,379–390,516`).

With 100 tenants and 200 recall queries, the largest tenant receives approximately 19.3% of production traffic but exactly 1% of the recall sample. I verified those weights from the supplied functions.

The reported 0.980 recall in D:2031 therefore describes a different query mix.

**Effect.** The busiest customers can experience lower recall than the overall figure suggests. The direction and magnitude require measurement.

**Test.** With the prepared dataset available:

```sh
TENANTS=100 SKEW=1 python -B -c '
import serial as s
print(s.WEIGHTS[0])
print(sum(s.args(None,i)[0] == 0 for i in range(200))/200)'
```

Repeat the database run with recall measured on the actual transaction query and tenant pairs.

**Correction.** “Recall was measured after the run with equal weight per tenant. Transaction throughput used Zipf-weighted traffic.”

### 06. The supposedly exact float64 ground truth can omit the unique nearest row

**High · 100%**

> “`prepare.py` computes the true 100 nearest of 1,000 queries exactly.”

— R:768. See also R:3224–3225.

`prepare.py:47–69` first computes distances in float32 and keeps only `4*k` candidates. It recomputes distances in float64 for those survivors.

A true neighbor discarded during the first operation can never return.

**Reproduction.** I ran this against the supplied function.

```sh
cd bench/lab_vec
python -B - <<'PY'
import numpy as np
from prepare import exact_gt

q = np.array([[1, 0]], dtype='f')
x = np.tile(np.array([1, 1e-4], dtype='f'), (1000, 1))
j = np.argpartition(np.zeros((1,1000),'f'),400,axis=1)[0,-1]
x[j,1] = 0
print("true nearest", j)
print("reported", exact_gt(x,q)[0][0,0])
PY
```

My result was true nearest **0**, reported **1**.

The float32 distance calculation collapses these distinct distances to zero. The unique exact match falls outside the shortlist.

**Effect.** Incorrect recall measurements are possible, including penalties against a correct search. I have no evidence that this changed a particular published ranking.

**Correction.** “We rescore a float32 shortlist in float64.” For authoritative truth, compute exhaustive distances in blocks at sufficient precision and separately validate against PostgreSQL's actual distance operator.

### 07. The 10M exactness check can pass without a proven index

**High · 100%**

> “proven's default search returns a sequential scan's rows (0 of 10 checked queries differ; the scan takes 6.1 s)”

— R:1984–1985

`pg10m.py:290–308`:

- Does not verify that the first query uses proven.
- Does not verify either execution plan.
- Compares distances within `1e-6`, discarding the returned IDs.
- Permits three parallel workers for the reference, despite R:92 describing a single-process scan.

The exact performance row also receives only one timed pass (`pg10m.py:252,260`), despite the general three-pass description in R:1954–1956.

**Test.** On a fresh disposable benchmark installation with the dataset prepared:

```sh
python pg10m.py setup
python pg10m.py check --nq 1
```

There is no intervening index build. Both queries can read the heap, and the checker can still log `engine=proven` and zero mismatches.

**Effect.** A false correctness pass. The published check cannot establish which access method was exercised.

**Correction.** Require both plans, one repeatable-read snapshot, explicit exact settings, and a tie-aware comparison of rows and distances. Reuse the plan checks already present in `robust.py:82–118`.

### 08. Perfect sample recall is described as exact search for OpenSearch and Milvus

**Medium · 99%**

> “Both exact at 1 in 100”

— S:36–37. Also R:83.

`storesbench.py:85–97` sends OpenSearch an HNSW query with `ef_search`. Lines 143–149 and 169–179 use Milvus HNSW or IVF_RABITQ. The benchmark does not require an exhaustive search or prove that the server chose one.

An engine might internally select an exhaustive filtered search. The benchmark cannot tell.

There is also a throughput measurement defect. Lines 261–263 count every returned call. OpenSearch's `ask()` ignores HTTP status. Milvus checks application status in `ids()`, which the throughput loop never calls.

**Effect.** A perfect sample can be mistaken for guaranteed exactness. Error replies can count as completed searches. I found no evidence of actual errors in the historical runs.

**Test.** On the benchmark OpenSearch server:

```sh
python -B -c '
import storesbench as s
o=s.OpenSearch()
print(o.ask(b"{"))'
```

An error body returns through the same method counted by the timed loop. Repeat the eight-client trial with status, result count and sampled ID checks on every worker.

For accuracy, run Milvus FLAT and an explicitly exhaustive OpenSearch reference alongside ANN. Change filter selectivity and use fresh queries.

**Correction.** “All three achieved observed recall@10 of 1.000 on this filtered sample.”

### 09. The Qdrant build comparison starts the clocks at different points

**Medium · 98%**

> “Qdrant took 19 minutes to index this graph (proven: 48 to 150 s)”

— R:384. Also R:225.

`qdrantbench.py:81–118` starts its timer before uploading vectors. Its `ready_s` includes transfer, ingestion, indexing and readiness polling.

`pgbench.py:164–185` records PostgreSQL loading separately. Lines 216–221 time `CREATE INDEX` on the existing table.

The supplied Qdrant harness provides no directly equivalent index-only timer when indexing overlaps ingestion.

The PostgreSQL benchmark configuration also disables `fsync` and synchronous commits (`pg.sh:36–37`).

**Effect.** The comparison can overstate the difference in index construction time.

**Test.** On empty disposable servers, time these complete operations with comparable durability.

```sh
time python qdrantbench.py load cohere-1m \
  --quant int8 --m 32 --ef-construct 256 --bulk
```

For PostgreSQL, sum the logged `pg_load` and `pg_build` durations for the same million rows. Separately measure the elapsed time from an already-loaded collection or table to a fully searchable index.

**Correction.** Publish upload, ingestion, index construction and total ready-to-query time separately.

## B. Claims that affect migration safety

### 10. The migration tool can compare an approximate search against itself

**High · 100%**

> “`compare` asks each index your queries and the exact answer, in its own session only.”

— S:60

M:1176–1201 obtains its reference from the new proven index with `proven.recall=1`. It never clears `proven.probes`.

`pg_proven/src/am.rs:6763–6774` gives a nonzero probe count precedence over recall.

Consequently, an inherited setting of one probe can make the reference and the proposed approximate search execute the same approximation. Both can miss identical neighbors and score 1.0000.

The README's advice at D:1575–1576 has the same missing qualification.

**Test.** On a populated Cohere table with both indexes and held-out queries:

```sh
M=pg_proven/tools/proven_migrate.py

PGOPTIONS='-c proven.probes=1' \
python "$M" pgvector --table items \
  --queries queries.jsonl compare

PGOPTIONS='-c proven.probes=0' \
python "$M" pgvector --table items \
  --queries queries.jsonl compare
```

Compare both against independently forced sequential scans. Use queries for which one probe misses neighbors.

**Effect.** Falsely reassuring recall and potentially missing production results after switching.

**Correction.** Clear probe overrides explicitly and obtain independent truth through the heap.

### 11. The migration comparison changes snapshots and ignores application filters

**High · 100%**

> “your queries: recall and time of both indexes”

— S:50

M:976 opens an autocommit connection. M:1181–1200 runs all reference queries, then the old index, then the new index. Each statement can see different committed rows.

Suppose the reference finds a unique nearest row at distance zero. A writer deletes it before the other passes. The correct next nearest row now receives zero recall against the obsolete threshold.

The opposite can happen when nearer rows are inserted.

Also, M:812–817 reads namespaces from query files, but M:1174 discards them. M:1185 constructs an unfiltered distance query. Line 1197 even prints “no filter.”

**Test.** Use a table whose unique nearest row to `[0,0,0]` is ID 1.

```sh
python -m pdb pg_proven/tools/proven_migrate.py \
  pgvector --table items --k 1 --recall 1 \
  --queries queries.jsonl compare
```

Set the conditional breakpoint `b 1182, recall is None`, then continue. Once stopped, commit this in another session:

```sql
DELETE FROM items WHERE id = 1;
```

Continue the comparison. The new exact search can score zero.

Separately supply `{"namespace":"7","vector":[0,0,0]}` and `--filter tenant_id`. Compare the executed SQL with the application's `WHERE tenant_id=7` plan.

**Effect.** False successes, false failures and misleading latency predictions.

**Correction.** Compare all engines against the same snapshot and replay the application's predicates, bind parameters and projections.

### 12. Hiding the new index does not protect application writes

**High · 100%**

> “The application reads and writes meanwhile.”

> “Both indexes stay up to date, so `back` works at any time until `finish`.”

— S:56–62

A hidden index still receives writes (D:2093). An inner-product proven index normally admits vectors only up to approximately 1.1 times the greatest norm present at build time (D:964–977).

The migration tool creates the index without specifying extra headroom (M:1122–1137). The insert path raises an error for an oversized vector (`pg_proven/src/am.rs:2358–2363,2552–2559`).

`back` only changes visibility (M:1215–1224).

**Test.** In a disposable database:

```sql
CREATE TABLE ip (v vector(3));

INSERT INTO ip
SELECT ARRAY[sin(i), cos(i), sin(3*i)]::vector
FROM generate_series(1,20000) AS i;

CREATE INDEX ip_old ON ip USING hnsw (v vector_ip_ops);
CREATE INDEX ip_new ON ip USING proven (v vector_ip_ops);

SET proven.hide_indexes = 'ip_new';
INSERT INTO ip VALUES ('[3,0,0]');
```

The last statement should raise `numeric_value_out_of_range`. Drop `ip_new` in this test database and repeat the insert. HNSW accepts it.

**Effect.** Application writes fail before cutover, and can continue failing after rollback.

**Correction.** “Rollback restores search planning. The new index continues to enforce its write restrictions until removed. Validate future vector norms before building it.”

### 13. `switch` can report success while an application still uses HNSW

**High · 100%**

> “every session uses the new index”

— S:51

> “It stops where that value would leave searches with the wrong index.”

— S:93–94

The migration utility checks conflicting persistent settings during `build` and `finish` (M:1128–1130,1233–1235).

During `switch` and `back`, it updates the server configuration, prints success, and merely reports role and database overrides (M:1077–1085,1203–1224).

**Test.** After a successful build, give an application role an override using the actual new index name.

```sql
ALTER ROLE app SET proven.hide_indexes = 'items_proven';
```

Run:

```sh
python pg_proven/tools/proven_migrate.py \
  pgvector --table items switch
```

Reconnect as `app` and inspect:

```sql
SHOW proven.hide_indexes;
SET enable_seqscan = off;
EXPLAIN SELECT id FROM items
ORDER BY embedding <-> '[0,0,0]' LIMIT 10;
```

For an L2 table with both indexes, the role can still use HNSW while the utility reports universal success.

**Effect.** Partial cutover, inconsistent recall and misleading rollback status.

**Correction.** Require effective-setting checks for application roles and connection pools. Report which sessions are verified and which remain overridden.

### 14. The recommended OR rewrite returns duplicate and missing rows

**High · 100%**

> “Or write such a query as a `UNION ALL` of one `ORDER BY ... LIMIT k` search a branch, with an outer `ORDER BY ... LIMIT k`”

— D:1015–1017

`tenantmix.py:76–81` implements exactly this rewrite for a tenant condition and a tag condition.

A document can satisfy both. If it is the nearest document, it consumes two positions.

**Test.** This requires only PostgreSQL.

```sql
WITH t(id,a,b,d) AS (
  VALUES (1,true,true,0), (2,true,false,1)
)
SELECT id FROM (
  (SELECT * FROM t WHERE a ORDER BY d LIMIT 2)
  UNION ALL
  (SELECT * FROM t WHERE b ORDER BY d LIMIT 2)
) u ORDER BY d LIMIT 2;
```

Result: `1,1`.

The original `WHERE a OR b ORDER BY d LIMIT 2` returns `1,2`.

This happens even with perfect exact searches. The benchmark's fixed test predicates and 30 correctness checks (`tenantmix.py:65–67,148–165`) cannot establish general equivalence.

**Effect.** Duplicate results and missing legitimate neighbors.

**Correction.** Use disjoint branches, or deduplicate by unique document ID before the final limit. Remeasure the corrected SQL.

### 15. The advertised 97.5% confidence can fail badly

**High · 100%**

> “The mean over all queries like the sample's then reaches a target the stored share reaches, at about 97.5% confidence”

— D:1589–1591. Also D:1645 and R:1729–1730.

The calibration calculation uses the smaller of a query-level error margin and a Wilson lower bound that pools individual neighbors as trials.

See `pg_proven/src/am.rs:8162–8173,8372–8380` and `calsplits.py:74–93`.

Consider independent queries with the following distribution:

- 99% find all ten neighbors.
- 1% find none.

True mean recall is 0.99.

For a sample of 100 queries, the probability that all succeed is 36.6%. In that event the estimated variance is zero, and the pooled Wilson calculation produces a lower bound of 0.996016.

It therefore certifies a 0.995 target despite true recall being 0.99, with probability **at least 36.6%**.

I verified the reported bound with the supplied `bounds()` function.

**Test.**

```sql
SELECT power(0.99::numeric,100) AS probability_all_good,
       1000.0/1004 AS reported_lower_bound;
```

For a server-level test, construct a query pool with 99 easy queries and one that misses every neighbor at a selected probe budget. Draw repeated independent samples of 100. Compare the stored bound against the known population mean.

The report's random splits of one pool of 1,000 queries (R:1737–1746) establish empirical behavior on that pool. They cannot establish general confidence coverage.

**Effect.** A recall monitor can remain green while the service violates its objective.

**Correction.** Describe the value as a heuristic calibration margin. Validate coverage using independent query-level samples, including rare difficult query classes and correlated misses.

---

## What appears sound

- **Basic exactness testing.** `robust.py:82–118` deliberately separates reference and index SQL and verifies the plans. This is a useful control.
- **The main HNSW configuration.** The 1M scorecard uses `ef_construction=200`, and the harness includes a stronger `m=32` graph. A blanket accusation of deliberately weak HNSW settings would be unjustified.
- **Disclosure of losses.** R:732–757 and 2857–2864 report competing indexes winning on several operating points. The report contains important counterevidence.
- **The timing arithmetic.** `pgbench.py:277–330` uses separate processes and elapsed wall time for aggregate throughput. The main weakness is workload selection and repetition.

## 1. Five strongest reasons for an enterprise to stay on HNSW

| Rank | Reason | Evidence |
|---|---|---|
| 1 | The migration acceptance test can give the wrong answer. | Findings 10–11. The reference can be approximate, stale and unrelated to production filters. |
| 2 | Cutover and rollback have operational consequences beyond query planning. | Findings 12–13. Hidden indexes can reject writes, and role overrides can prevent cutover. |
| 3 | The release's advantage against a properly provisioned incumbent is unknown. | Findings 01–04. The strongest headline ratios rely on old builds, asymmetric trials or memory pressure. |
| 4 | High average recall and good median latency do not establish the production service level. | Findings 05 and 15. D:2319–2324 also reports JSONB searches taking 24–28 ms against HNSW's 3.1–5.4 ms without expression statistics. |
| 5 | Recovery, maintenance and sustained operation at scale remain insufficiently demonstrated. | R:75 reports 469 standby queries exceeding 500 ms during one rebuild. R:3143–3150 describes lengthy cache reconstruction. R:3184–3188 acknowledges the endurance gap. |

For a managed PostgreSQL customer, extension availability may settle the decision before performance matters. The report acknowledges that deployment obstacle at R:3179–3183. A successful benchmark cannot remove it.

## 2. What a short rented-cloud trial must show

I would fund a three-day trial with two comparable 16-vCPU machines with 128 GB RAM, fast storage, and a separate load generator. Use one database host as a standby during the operational tests. Apply smaller memory limits for the constrained trials.

This is a proposed experimental budget of **$500–$2,500**, subject to the provider's actual rates.

Use the actual 0.3.1 package, its pinned kernel, the customer's current pgvector build, and production durability settings. Test both PostgreSQL 17 and 18 if both are supported customer targets.

### Day 1 — Establish a fair performance comparison

- Run Cohere 1M, Cohere 10M, a real 1,536-dimensional dataset and an anonymized customer workload.
- Give each engine the same storage precision and tuning effort.
- Include in-memory and memory-constrained runs.
- Tune on separate queries. Reserve at least 10,000 fresh queries for the final comparison.
- Alternate engine order and publish every measured run.
- Compare the fastest configuration satisfying each actual recall threshold of 0.95, 0.99 and 0.995.

**Pass condition.** At the buyer's required recall, proven delivers a substantial repeatable improvement over tuned HNSW. I would require at least 1.5× sustainable throughput or 30% lower cost per successful query, with no contractual latency regression.

### Day 2 — Establish correctness and application performance

Run actual prepared application SQL, including:

- Changing tenants, Zipf traffic and row-level security.
- JSONB, ranges, tags and overlapping OR conditions.
- Empty results and fewer than `k` eligible rows.
- `LIMIT 10`, `100` and `1000`.
- Duplicate embeddings, near ties and out-of-distribution queries.
- Hybrid retrieval including the keyword side and final ranking.

Measure truth independently, in the same snapshot. Record per-query recall, short results, errors, p50, p95, p99 and p99.9.

Drive offered load independently of response completion. The scorecard workers currently replay the same query sequence concurrently (`pgbench.py:288–296,314`), which is a poor substitute for independent production traffic.

**Pass condition.** Zero unexplained exact-result discrepancies. Approximate recall meets the target on independent data and important tenant cohorts. All latency objectives hold under the agreed offered load.

### Day 3 — Establish operational safety

Run at least a 24-hour mixed workload, starting during Day 2 if necessary. Include inserts, vector replacements, deletes, frequently updated filter columns, vacuum, automatic rebuilds, replica reads and production-style backups.

During that workload:

1. Build the shadow index.
2. Switch application pools and roll them back.
3. Exercise realistic future vector norms.
4. Restart and promote a standby with a cold cache.
5. Restore a backup and recover to a chosen point in time.

Measure write errors, commit latency, WAL volume, storage peaks, process memory, replica lag and recovery time. Verify the effective access method for each application role.

**Pass condition.** No unexplained missing rows, failed valid writes, lost committed transactions or incorrect rollback status. Recovery and maintenance remain within the customer's existing objectives.

A three-day trial can justify a controlled production rollout. Longer operation is still needed to establish reliability over months.

## 3. Is “fastest vector index for Postgres” defensible?

**No.**

The report itself supplies counterexamples.

| Workload | proven | Competitor | Source |
|---|---:|---:|---|
| Synthetic 3,072 d | 1.76 ms at 0.8797 | VectorChord 1.45 ms at 0.9030 | R:751 |
| Synthetic 3,072 d | 2.04 ms at 0.9377 | PRISM 1.73 ms at 0.9410 | R:752 |
| Cohere 10M, four clients | 1,242 q/s at 0.9093 | PRISM 1,564–1,913 q/s at 0.9193 | R:1966 |
| Cohere 10M, 4 GiB memory | p95 49.6 ms at 0.991 | PRISM p95 32.2 ms at 0.994 | R:2861–2862 |

In each example, a competitor wins the stated performance measure while also achieving higher reported recall.

The strongest wording I would approve today is:

> **In our published warm-cache Cohere 1M benchmark, pg_proven recorded the lowest median search latency among five tested PostgreSQL vector indexes near 98.6% recall@10.**
>
> On a four-core Xeon, the tested pg_proven build achieved 0.92 ms at 98.56% recall, compared with pgvector HNSW's 5.69 ms at 98.66% recall.

Source: R:8–9,38,121–132. Identify build `9d432c3` alongside the claim. Avoid attributing that measurement to 0.3.1 until it is repeated.

## Findings register

“Partly” means an earlier review identified a related weakness without establishing the specific failure described here. Confidence concerns the finding itself, not an unmeasured performance impact.

| ID | Severity | Confidence | One-line claim | Known before |
|---|---|---:|---|---|
| 01 | High | 99% | Switch-guide speed figures lack a reproducible paired release comparison. | Partly |
| 02 | High | 99% | The 10M HNSW precision claim contradicts the harness, and the graph exceeded RAM. | Partly |
| 03 | Medium | 100% | Two claimed HNSW limits exceed what the tested settings establish. | Partly |
| 04 | Medium | 100% | Ordinary filtered PostgreSQL plans receive fewer queries and less warm-up. | Yes |
| 05 | Medium | 100% | Skewed transaction throughput is paired with uniformly sampled tenant recall. | No |
| 06 | High | 100% | Float32 candidate pruning can discard the unique nearest ground-truth row. | No |
| 07 | High | 100% | The 10M exactness checker can pass without a proven index. | No |
| 08 | Medium | 99% | Perfect sampled recall is called exact, and error replies can count toward throughput. | No |
| 09 | Medium | 98% | The Qdrant build timer includes ingestion while the PostgreSQL build timer excludes it. | No |
| 10 | High | 100% | An inherited probe setting can make the migration reference approximate. | No |
| 11 | High | 100% | Migration comparisons use changing snapshots and omit application filters. | No |
| 12 | High | 100% | Hidden proven indexes can reject valid writes before cutover and after rollback. | Partly |
| 13 | High | 100% | The switch utility can claim universal success despite conflicting role settings. | No |
| 14 | High | 100% | The recommended `UNION ALL` rewrite can duplicate and omit nearest neighbors. | No |
| 15 | High | 100% | The claimed 97.5% recall confidence can fail with probability exceeding 36%. | No |