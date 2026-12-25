#!/bin/bash
# Flat spectrum (round 15): the first 500,000 rows of Cohere 1M as they are (cohere-500k), half whitened
# (cohere-500k-half, whiten.py --alpha 0.5) and whitened (cohere-500k-white), each with pgbench.py's settings for
# calipers (probes up to every list) and a sequential scan, HNSW at m 16 (ef_construction 200) and at m 32 (400), and
# VectorChord with its probes taken on to every one of its 2,000 lists (vchordrq_deep), on pg-fold.
# One table and one index at a time, the whitened set first (whiten.py makes the plain set's ground truth with it),
# and a whitened set's base.f32 removed after its run (whiten.py makes it again, bit for bit): the disk holds about 8 GB.
# Run as: bash lab/vec/flat.sh   (each timed step through bench.sh; no other benchmark server running)
cd /home/user/open-search-bench
PY=".venv/bin/python -I"
B=/root/vecbench/bench.sh
export VECBENCH_PG=/root/vecbench/pg-fold
L=${FLAT_LOG:-/root/vecbench/flat.log}
NQ=${FLAT_NQ:-200}
say() { echo "$(date +%H:%M:%S) $*" | tee -a $L; }
free_gb() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
need() { [ "$(free_gb)" -ge "$1" ] || { say "only $(free_gb) GB free, need $1: stop"; exit 1; }; }
sql() { lab/vec/pg.sh psql -XAtq -c "$1"; }
export RUN_LABEL=toast$(md5sum < $VECBENCH_PG/18.7/lib/postgresql/pg_calipers.so | cut -c1-8)
pgrep -f "pg-fold/18.7/bin/[p]ostgres|pg-sb/18.7/bin/[p]ostgres|qdrant-v1.20.3/[q]drant" >/dev/null && { say "a server runs: stop"; exit 1; }
cleanup() {
  for t in cohere_500k cohere_500k_half cohere_500k_white; do sql "DROP TABLE IF EXISTS $t" >/dev/null 2>&1; done
  rm -f -- data/vec/cohere-500k-half/{base,queries}.f32 data/vec/cohere-500k-white/{base,queries}.f32
  sql "ALTER SYSTEM RESET max_wal_size" >/dev/null 2>&1 && sql "SELECT pg_reload_conf()" >/dev/null 2>&1
  lab/vec/pg.sh stop >> $L 2>&1
  say "stopped"
}
trap cleanup EXIT
lab/vec/pg.sh start >> $L 2>&1 9>&- || { say "pg start failed"; exit 1; }
sql "ALTER SYSTEM SET max_wal_size = '2GB'" && sql "SELECT pg_reload_conf()" >/dev/null  # (pg-fold's own is 16GB)
for spec in "cohere-500k-white:--alpha 1" "cohere-500k:" "cohere-500k-half:--alpha 0.5 --white-out cohere-500k-half"; do
  ds=${spec%%:*} args=${spec#*:} t=${ds//-/_}
  if [ ! -e data/vec/$ds/gt.i32 ] || [ ! -e data/vec/$ds/base.f32 ]; then
    need 4
    say "make $ds"
    /root/vecbench/work.sh $PY lab/vec/whiten.py ${args:---alpha 1} >> $L 2>&1 || { say "whiten.py failed"; exit 1; }
  fi
  need 4
  say "load $ds"
  $B $PY lab/vec/pgbench.py load $ds >> $L 2>&1 9>&- || { say "load failed"; exit 1; }
  sql "CHECKPOINT"
  for e in calipers hnsw hnsw32 vchordrq_deep; do
    need 3
    say "$ds $e"
    $B $PY lab/vec/pgbench.py run $ds $e $([ $e = calipers ] && echo seqscan) --nq $NQ >> $L 2>&1 9>&- || say "$ds $e failed"
    sql "DROP INDEX IF EXISTS ${t}_$e" && sql "CHECKPOINT"
  done
  sql "DROP TABLE $t" && sql "CHECKPOINT"
  [ "$ds" != cohere-500k ] && rm -f -- data/vec/$ds/base.f32 data/vec/$ds/queries.f32
  say "$ds done ($(free_gb) GB free)"
done
say "flat done"
