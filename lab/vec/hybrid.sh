#!/bin/bash
# Hybrid search at 1M (hybrid.py): Postgres on pg-fold (text table, GIN, proven), then Weaviate 1.41.3 with its data on
# disk (with text, its data and memory would pass the 16 GB limit in /dev/shm), in a loopback-only namespace.
# Run as: bash lab/vec/hybrid.sh   (each timed step through bench.sh; no other benchmark server running)
cd /home/user/open-search-bench
PY=".venv/bin/python -I"
B=/root/vecbench/bench.sh
export VECBENCH_PG=/root/vecbench/pg-fold HYBRID_DIR=/root/vecbench/hybrid
L=${HYBRID_LOG:-/root/vecbench/hybrid.log}
say() { echo "$(date +%H:%M:%S) $*" | tee -a $L; }
free_gb() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
pgrep -f "pg-fold/18.7/bin/[p]ostgres|pg-sb/18.7/bin/[p]ostgres|qdrant-v1.20.3/[q]drant|weaviate/bin/[w]eaviate" >/dev/null && { say "a server runs: stop"; exit 1; }
[ "$(free_gb)" -ge 6 ] || { say "only $(free_gb) GB free: stop"; exit 1; }
export RUN_LABEL=toast$(md5sum < $VECBENCH_PG/18.7/lib/postgresql/pg_proven.so | cut -c1-8)
lab/vec/pg.sh start >> $L 2>&1 9>&- || { say "pg start failed"; exit 1; }
say "pg load"
$B $PY lab/vec/hybrid.py pg-load >> $L 2>&1 9>&- || say "pg load failed"
say "pg run"
$B $PY lab/vec/hybrid.py pg-run >> $L 2>&1 9>&- || say "pg run failed"
$PY lab/vec/hybrid.py pg-drop >> $L 2>&1
lab/vec/pg.sh stop >> $L 2>&1
export WEAVIATE_BIN=/root/vecbench/weaviate/bin/weaviate WEAVIATE_DATA=/root/vecbench/wv-hybrid RUN_LABEL=weaviate-1.41.3
rm -rf $WEAVIATE_DATA $WEAVIATE_DATA.log
cat > $HYBRID_DIR/wv.sh <<'EOF'
cd /home/user/open-search-bench
sh lab/vec/weaviate.sh start || exit 1
.venv/bin/python -I lab/vec/hybrid.py wv-load 2>&1 | grep -v -i "deprecat\|httpx2"
.venv/bin/python -I lab/vec/hybrid.py wv-run 2>&1 | grep -v -i "deprecat\|httpx2"
grep -E "VmHWM|VmRSS" /proc/$(cut -d' ' -f1 $WEAVIATE_DATA.pid)/status
du -sm $WEAVIATE_DATA
sh lab/vec/weaviate.sh stop
EOF
say "weaviate load and run"
$B sh lab/vec/loonly.sh bash $HYBRID_DIR/wv.sh >> $L 2>&1 9>&- || say "weaviate failed"
rm -rf -- $WEAVIATE_DATA
say "hybrid done ($(free_gb) GB free)"
