#!/bin/bash
# Starts calipers's Postgres and Qdrant together and runs paired.py's parts: each round measures every setting of both, so
# a change of the machine's speed meets both. Servers on cores 0 to 2, compiled clients (srvonly/) on core 3.
#   usage: paired.sh PART...      (served, t1000, t10000, t100; no other server or job running; about 5 GB of /dev/shm)
#   PAIRED_LOG: the script's own log; VECBENCH_LOG: where the rows go; ROUNDS: 12
cd "$(dirname "$0")/../.." || exit 1
PY=".venv/bin/python -I -B"
L=${PAIRED_LOG:-/root/vecbench/paired.log}
NOPX="env -u https_proxy -u HTTPS_PROXY -u http_proxy -u HTTP_PROXY"
export QDRANT_BIN=${QDRANT_BIN:-/root/vecbench/qdrant-image/run-qdrant} QDRANT_CONF=/root/vecbench/qdrant-image/qdrant QDRANT_STORAGE=/dev/shm/qdrant-storage
export VECBENCH_PG=/root/vecbench/pg-fold
say() { echo "$(date +%H:%M:%S) $*" | tee -a "$L"; }
pgrep -f "pg-fold/18.7/bin/[p]ostgres|[q]drant --disable-telemetry" >/dev/null && { say "a server runs: stop"; exit 1; }
[ -e "$QDRANT_STORAGE" ] && { say "$QDRANT_STORAGE exists: stop"; exit 1; }
cleanup() {
  $NOPX sh lab/vec/qdrant.sh stop >> "$L" 2>&1
  lab/vec/pg.sh stop >> "$L" 2>&1
  if [ -d /dev/shm/qdrant-storage ]; then rm -rf -- /dev/shm/qdrant-storage; fi
  rm -f -- /dev/shm/qdrant-storage.segments
  say "cleaned up"
}
trap cleanup EXIT
SRVONLY_KEEPS=0 $PY lab/vec/srvonly.py prep >> "$L" 2>&1 || { say "prep failed"; exit 1; }
for part; do
  case $part in
    served) C=cohere_1m_int8_m32 A="--fields m100 --m 32 --ef-construct 256" ;;
    t1000|t10000|t100) C=cohere_1m_int8_$part A="--fields m${part#t} --tenant" ;;
    *) say "no part $part"; exit 2 ;;
  esac
  $NOPX sh lab/vec/qdrant.sh start >> "$L" 2>&1 9>&- || { say "qdrant did not start"; exit 1; }  # (the load on every core)
  $NOPX $PY lab/vec/qdrantbench.py load cohere-1m --collection $C --quant int8 --segments 2 $A --bulk >> "$L" 2>&1 || { say "load failed"; exit 1; }
  $NOPX $PY lab/vec/qdrantbench.py settle cohere-1m --collection $C >> "$L" 2>&1 || { say "settle failed"; exit 1; }
  $NOPX sh lab/vec/qdrant.sh stop >> "$L" 2>&1; say "$C loaded"
  $NOPX taskset -c 0-2 sh lab/vec/qdrant.sh start >> "$L" 2>&1 9>&- || { say "qdrant did not start"; exit 1; }
  $NOPX $PY lab/vec/qdrantbench.py same cohere-1m --collection $C >> "$L" 2>&1 || { say "the restart changed the segments"; exit 1; }
  taskset -c 0-2 lab/vec/pg.sh start >> "$L" 2>&1 9>&- || { say "postgres did not start"; exit 1; }
  $NOPX $PY lab/vec/paired.py run "$part" "$(head -1 $VECBENCH_PG/data-18/postmaster.pid)" "$(cut -d' ' -f1 $QDRANT_STORAGE.pid)" >> "$L" 2>&1 || { say "$part failed"; exit 1; }
  say "$part ran"
  lab/vec/pg.sh stop >> "$L" 2>&1; $NOPX sh lab/vec/qdrant.sh stop >> "$L" 2>&1
  rm -rf -- /dev/shm/qdrant-storage
done
say "paired done"
