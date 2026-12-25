#!/bin/sh
# The Postgres comparison, start to finish, on datasets already prepared and loaded. Appends to
# research/vec/results/log.tsv. Every engine's sweep is: the query set once untimed, then three
# timed passes. Usage: lab/vec/suite.sh
cd "$(dirname "$0")/../.." || exit 1
run() { .venv/bin/python -I lab/vec/pgbench.py run "$@" 2>&1 | grep -E "pg_(build|run|clients)|Error|ERROR" | cut -f2-; }

# Rebuilt here so their build times are measured with parallel workers (and VectorChord's suggested list count).
lab/vec/pg.sh psql -X -q -c "DROP INDEX IF EXISTS cohere_100k_hnsw, openai_500k_vchordrq"

# Unfiltered, k = 10, one client.
run cohere-100k calipers hnsw vchordrq seqscan --nq 200
run openai-500k calipers hnsw vchordrq seqscan --nq 200
run cohere-1m pinecone --nq 200

# k = 100.
run cohere-1m calipers hnsw vchordrq --nq 100 --k 100

# A filter the calipers index was not given a column for (one row in 7 passes): the executor filters.
run cohere-1m calipers hnsw vchordrq --nq 100 --keep 7

# Eight clients at once, at each engine's setting nearest 0.98 recall, and calipers exact.
run cohere-1m calipers --nq 200 --clients 8 --only probes=0
run cohere-1m calipers --nq 200 --clients 8 --only probes=80
run cohere-1m hnsw --nq 200 --clients 8 --only ef_search=160
run cohere-1m vchordrq --nq 200 --clients 8 --only probes=160
