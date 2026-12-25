#!/bin/bash
# Flat spectrum, calibrated (round 15, JOURNAL P126): for the half-whitened, whitened and plain Cohere 500k sets,
# load the set into pg-fold, build pgbench.py's calipers index, time queries 0-199 at calipers.recall 0.9, 0.95 and
# 0.99 with the built-in table, run calipers_calibrate on queries 200-699 (flatcal.py), and time the same targets
# again against the stored table. One build serves both runs, so the two differ only in the table.
# Each step runs through work.sh: run this only where no bench.sh job can start beside it (the caller holds
# /root/vecbench/WORK.first). Needs about 4 GB free for each whitened set.
cd /home/user/open-search-bench
PY=".venv/bin/python -I"
W=/root/vecbench/work.sh
export VECBENCH_PG=/root/vecbench/pg-fold
L=${FLAT_LOG:-/root/vecbench/flat.log}
say() { echo "$(date +%H:%M:%S) flatcal: $*" | tee -a $L; }
free_gb() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
sql() { lab/vec/pg.sh psql -XAtq -c "$1"; }
export RUN_LABEL=toast$(md5sum < $VECBENCH_PG/18.7/lib/postgresql/pg_calipers.so | cut -c1-8)
pgrep -f "pg-fold/18.7/bin/[p]ostgres" >/dev/null && { say "pg-fold runs: stop"; exit 1; }
cleanup() {
  for t in cohere_500k cohere_500k_half cohere_500k_white; do sql "DROP TABLE IF EXISTS $t" >/dev/null 2>&1; done
  rm -f -- data/vec/cohere-500k-half/{base,queries}.f32 data/vec/cohere-500k-white/{base,queries}.f32
  lab/vec/pg.sh stop >> $L 2>&1
  say "stopped"
}
trap cleanup EXIT
lab/vec/pg.sh start >> $L 2>&1 9>&- || { say "pg start failed"; exit 1; }
targets() {  # LABEL-PREFIX
  for r in 0.9 0.95 0.99; do echo "--settings"; echo "$1recall=$r:SET calipers.probes = 0;SET calipers.recall = $r"; done
}
for spec in "cohere-500k-half:--alpha 0.5 --white-out cohere-500k-half" "cohere-500k-white:--alpha 1" "cohere-500k:"; do
  ds=${spec%%:*} args=${spec#*:} t=${ds//-/_}
  if [ ! -e data/vec/$ds/gt.i32 ] || [ ! -e data/vec/$ds/base.f32 ]; then
    [ "$(free_gb)" -ge 4 ] || { say "only $(free_gb) GB free: stop"; exit 1; }
    say "make $ds"
    $W $PY lab/vec/whiten.py ${args:---alpha 1} >> $L 2>&1 || { say "whiten.py failed"; exit 1; }
  fi
  [ "$(free_gb)" -ge 3 ] || { say "only $(free_gb) GB free: stop"; exit 1; }
  say "load $ds"
  $W $PY lab/vec/pgbench.py load $ds >> $L 2>&1 9>&- || { say "load failed"; exit 1; }
  sql "CHECKPOINT"
  mapfile -t built < <(targets "")
  mapfile -t cal < <(targets "cal_")
  say "$ds calipers, built-in table"
  $W $PY lab/vec/pgbench.py run $ds calipers --nq 200 "${built[@]}" >> $L 2>&1 9>&- || say "$ds built-in run failed"
  say "$ds calibrate"
  if $W $PY lab/vec/flatcal.py $ds >> $L 2>&1 9>&-; then
    say "$ds calipers, calibrated table"
    $W $PY lab/vec/pgbench.py run $ds calipers --nq 200 "${cal[@]}" >> $L 2>&1 9>&- || say "$ds calibrated run failed"
  else
    say "$ds calibrate failed: no calibrated run (its rows would time the built-in table)"
  fi
  sql "DROP TABLE $t" && sql "CHECKPOINT"
  [ "$ds" != cohere-500k ] && rm -f -- data/vec/$ds/base.f32 data/vec/$ds/queries.f32
  say "$ds done ($(free_gb) GB free)"
done
say "flatcal done"
