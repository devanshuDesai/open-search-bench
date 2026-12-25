#!/bin/sh
# The scorecard against pgvector HNSW (and VectorChord, pg_pinecone) on one dataset, in Postgres:
# latency across the recall range, eight clients at about 0.99, and what inserting does.
#   lab/vec/scorecard.sh cohere-1m [calipers-probes-for-0.99] [hnsw-ef-for-0.99]
# Needs room: the 1M tables and the other engines' indexes fill shared_buffers (4 GB).
set -e
cd "$(dirname "$0")/../.."
ds=$1; probes=${2:-512}; ef=${3:-160}
py=".venv/bin/python -I"
lab/vec/pg.sh start
trap 'lab/vec/pg.sh stop' EXIT
$py lab/vec/pgbench.py run "$ds" calipers hnsw vchordrq pinecone seqscan --nq 500
$py lab/vec/pgbench.py run "$ds" calipers --only "probes=$probes" --nq 300 --clients 8
$py lab/vec/pgbench.py run "$ds" hnsw --only "ef_search=$ef" --nq 300 --clients 8
for e in calipers hnsw; do $py lab/vec/inserts.py $e 10000 "$ds"; done
