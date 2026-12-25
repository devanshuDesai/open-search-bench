#!/bin/bash
# Hybrid search at 1M (hybrid.py): Postgres on pg-fold (text table, GIN, calipers), then Weaviate 1.41.3 with its data on
# disk (with text, its data and memory would pass the 16 GB limit in /dev/shm), in a loopback-only namespace, started
# with QUERY_HYBRID_MAXIMUM_RESULTS=20 (each half hands the fusion 20 rows, as the SQL's two LIMIT 20).
# First a smoke test of both engines on 20,000 rows (its rows go to $HYBRID_DIR/smoke.tsv, not log.tsv): a fault there
# stops the run. A step runs only after the step it needs worked. The trap drops the text tables, resets max_wal_size,
# stops pg-fold and stops (or kills) the Weaviate this script started; Weaviate's data is removed only once it is down.
# Run as: bash lab/vec/hybrid.sh   (each timed step through bench.sh; no other benchmark server running)
cd /home/user/open-search-bench
PY=".venv/bin/python -I"
B=/root/vecbench/bench.sh
export VECBENCH_PG=/root/vecbench/pg-fold HYBRID_DIR=/root/vecbench/hybrid
export WEAVIATE_BIN=/root/vecbench/weaviate/bin/weaviate QUERY_HYBRID_MAXIMUM_RESULTS=20
L=${HYBRID_LOG:-/root/vecbench/hybrid.log}
say() { echo "$(date +%H:%M:%S) $*" | tee -a $L; }
free_gb() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
sql() { lab/vec/pg.sh psql -XAtq -c "$1"; }
pgrep -f "pg-fold/18.7/bin/[p]ostgres|pg-sb/18.7/bin/[p]ostgres|qdrant-v1.20.3/[q]drant|weaviate/bin/[w]eaviate" >/dev/null && { say "a server runs: stop"; exit 1; }
[ "$(free_gb)" -ge 6 ] || { say "only $(free_gb) GB free: stop"; exit 1; }
mkdir -p $HYBRID_DIR
PG_UP=0
pg_up() {
  lab/vec/pg.sh start >> $L 2>&1 9>&- || return 1
  PG_UP=1
  sql "ALTER SYSTEM SET max_wal_size = '2GB'" >/dev/null && sql "SELECT pg_reload_conf()" >/dev/null  # (pg-fold's own is 16GB)
}
pg_down() {
  [ $PG_UP = 1 ] || return 0
  sql "DROP TABLE IF EXISTS cohere_1m_text, cohere_1m_text_smoke" >/dev/null 2>&1
  sql "ALTER SYSTEM RESET max_wal_size" >/dev/null 2>&1 && sql "SELECT pg_reload_conf()" >/dev/null 2>&1
  sql "CHECKPOINT" >/dev/null 2>&1
  lab/vec/pg.sh stop >> $L 2>&1
  PG_UP=0
}
wv_gone() {  # DATA_DIR: stop the Weaviate this script started there (kill it if it will not stop), then remove its data
  local d=$1 pid
  pid=$(cut -d' ' -f1 $d.pid 2>/dev/null)
  if [ -n "$pid" ] && kill -0 $pid 2>/dev/null; then
    WEAVIATE_DATA=$d sh lab/vec/weaviate.sh stop >> $L 2>&1 || { say "weaviate $pid will not stop: kill"; kill -9 $pid; }
    for i in $(seq 1 60); do kill -0 $pid 2>/dev/null || break; sleep 1; done
    kill -0 $pid 2>/dev/null && { say "weaviate $pid still runs: $d kept"; return 1; }
  fi
  rm -rf -- $d $d.pid $d.log
}
cleanup() {
  pg_down
  wv_gone /root/vecbench/wv-hybrid-smoke
  wv_gone /root/vecbench/wv-hybrid
  say "hybrid stopped ($(free_gb) GB free)"
}
trap cleanup EXIT
export RUN_LABEL=toast$(md5sum < $VECBENCH_PG/18.7/lib/postgresql/pg_calipers.so | cut -c1-8)
# the Weaviate steps, run inside loonly.sh: start, load, run, its memory and data size, stop
cat > $HYBRID_DIR/wv.sh <<'EOF'
cd /home/user/open-search-bench
set -o pipefail
trap 'sh lab/vec/weaviate.sh stop' EXIT
sh lab/vec/weaviate.sh start || exit 1
.venv/bin/python -I lab/vec/hybrid.py wv-load "$@" 2>&1 | grep -v -i "deprecat\|httpx2" || { echo "wv-load failed"; exit 1; }
.venv/bin/python -I lab/vec/hybrid.py wv-run "$@" 2>&1 | grep -v -i "deprecat\|httpx2" || { echo "wv-run failed"; exit 1; }
grep -E "VmHWM|VmRSS" /proc/$(cut -d' ' -f1 $WEAVIATE_DATA.pid)/status
du -sm $WEAVIATE_DATA
EOF

say "smoke: 20,000 rows, 50 queries, no throughput"
pg_up || { say "pg start failed"; exit 1; }
( export HYBRID_N=20000 VECBENCH_LOG=$HYBRID_DIR/smoke.tsv
  $PY lab/vec/hybrid.py pg-load >> $L 2>&1 && $PY lab/vec/hybrid.py pg-run --nq 50 --clients 0 >> $L 2>&1 ) || { say "pg smoke failed"; exit 1; }
pg_down
( export HYBRID_N=20000 VECBENCH_LOG=$HYBRID_DIR/smoke.tsv WEAVIATE_DATA=/root/vecbench/wv-hybrid-smoke
  sh lab/vec/loonly.sh bash $HYBRID_DIR/wv.sh --nq 50 --clients 0 >> $L 2>&1 ) || { say "weaviate smoke failed"; exit 1; }
wv_gone /root/vecbench/wv-hybrid-smoke || exit 1
say "smoke done: $(grep -c . $HYBRID_DIR/smoke.tsv) rows in $HYBRID_DIR/smoke.tsv"

pg_up || { say "pg start failed"; exit 1; }
say "pg load"
$B $PY lab/vec/hybrid.py pg-load >> $L 2>&1 9>&- || { say "pg load failed"; exit 1; }
say "pg run"
$B $PY lab/vec/hybrid.py pg-run >> $L 2>&1 9>&- || say "pg run failed"
pg_down
[ "$(free_gb)" -ge 6 ] || { say "only $(free_gb) GB free after Postgres: no Weaviate run"; exit 1; }
say "weaviate load and run"
WEAVIATE_DATA=/root/vecbench/wv-hybrid $B sh lab/vec/loonly.sh bash $HYBRID_DIR/wv.sh >> $L 2>&1 9>&- || say "weaviate failed"
wv_gone /root/vecbench/wv-hybrid
say "hybrid done ($(free_gb) GB free)"
