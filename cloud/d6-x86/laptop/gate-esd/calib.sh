#!/bin/sh
# piece-es-d D4 Step 2: open-search-bench-es `bench.calibrate` on release 18.7 with Part D's head
# (gate-esd/pg-head, `setup.sh install head <rev>`), a fresh data directory with the wave gate's
# server settings (bench/wave.py SERVER; autovacuum off so no VACUUM runs mid-measure), under
# bench.lock. Load, swap and free memory are recorded at the start and the end.
# Usage: calib.sh <name> <dataset> [extra bench.calibrate args, e.g. --reps 3 --paths count]
set -e
G=/Volumes/ExternalData/gate-esd OSB=/Volumes/ExternalData/repos/open-search-bench-es
LOGS=/Volumes/ExternalData/esd-logs
L=/Volumes/ExternalData/bench.lock
PORT=29597 B=$G/pg-head/bin
name=$1 dataset=$2; shift 2
D=$G/data-calib-$name OUT=$LOGS/calibrate-$name
log() { echo "[$(date +%H:%M:%S)] $*"; }
machine() { echo "== $1 $(date)"; uptime; sysctl vm.swapusage; memory_pressure | tail -1; vm_stat | head -6; /bin/df -h / /Volumes/ExternalData | tail -2; }
while [ -e /Volumes/ExternalData/quiet.lock ]; do log "waiting: quiet.lock"; sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
echo "piece-es-d D4 calibration $name (gate-esd calib.sh, port $PORT), pid $$, $(date)" > $L/owner.txt
cleanup() {
  $B/pg_ctl -D $D -m fast -w stop > /dev/null 2>&1 || true
  machine end >> $OUT.machine
  /bin/rm -rf $D
  /bin/rm -f $L/owner.txt; rmdir $L
}
trap cleanup EXIT; trap 'exit 143' INT TERM
/bin/rm -rf $D
$B/initdb -D $D -A trust -U "$(whoami)" -E UTF8 --locale=C > /dev/null
cat >> $D/postgresql.conf <<CONF
listen_addresses = 'localhost'
port = $PORT
shared_buffers = 1GB
fsync = off
work_mem = 64MB
maintenance_work_mem = 1GB
max_parallel_maintenance_workers = 2
autovacuum = off
jit = off
CONF
machine start > $OUT.machine
$B/pg_ctl -D $D -l $OUT.server.log -w start > /dev/null
log "bench.calibrate $name on $(cat $G/pg-head/esd.commit), $dataset ($*)"
(cd $OSB && UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.calibrate --dsn "postgresql://localhost:$PORT/postgres" --dataset $dataset --out $OUT.json "$@") > $OUT.log 2>&1
log "done: $OUT.json"
