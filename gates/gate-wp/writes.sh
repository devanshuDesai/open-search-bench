#!/bin/sh
# bitbm25 write-path plan, Task 5: the equal-work write benchmark (open-search-bench `bench.writes`,
# copied from gate-esd/writes.sh) on a fresh data directory, port 29708 (its standby 29709), under
# bench.lock; load, swap and free memory recorded at the start and the end.
# Usage: writes.sh <name> base|head [--build release|measure] [--gate T7|T11] [--fsync off|on]
#                  [--tuple a,r,m,t] [--standby] [--partitioned] [--optionless] [--smoke] [-- bench.writes args]
#   --build      release (pg-<side>) or measure (pg-<side>-m: W0m or head-m), default release
#   --gate       the gate whose observers head has (tuples.OBSERVERS: head@T7 ... head-m@T11), default T7
#   --fsync      the server's fsync, default off (R13's standby rows run at both)
#   --tuple      the tuple's settings, explicit; --optionless: the index as shipped (confirmation only)
#   --standby    a streaming standby on 29709 (pg_basebackup), its readers beside the primary's
#   --partitioned  partition_by on a declared covered grp int, 8 ranges
#   --smoke      20,000 rows, work_rows 20,000, 2 writers, 2 readers, a 60 s cap
#   --tuple names the head's tuple; base (W0, neither switch) runs it as off,r,off,t, its reuse r
#   the tuple's unless BASE_REUSE=on|off names the other W0 baseline, as writepath.sh and gate.sh
set -e
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
LOGS=$G/logs.noindex
L=/Volumes/ExternalData/bench.lock
PORT=29708 SPORT=29709
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { sed -n '5,15p' "$0"; exit 2; }
[ $# -ge 2 ] || usage
name=$1 side=$2; shift 2
case $side in base|head) ;; *) usage ;; esac
BUILD=release GATE=T7 FSYNC=off TUPLE= STANDBY= PART= OPTIONLESS= SMOKE=
while [ $# -gt 0 ]; do
  case $1 in
    --build) BUILD=$2; shift ;;
    --gate) GATE=$2; shift ;;
    --fsync) FSYNC=$2; shift ;;
    --tuple) TUPLE=$2; shift ;;
    --standby) STANDBY=1 ;;
    --partitioned) PART=1 ;;
    --optionless) OPTIONLESS=1 ;;
    --smoke) SMOKE=1 ;;
    --) shift; break ;;
    *) usage ;;
  esac
  shift
done
case $BUILD in release) P=$G/pg-$side ;; measure) P=$G/pg-$side-m ;; *) usage ;; esac
case $GATE in T7|T11) ;; *) usage ;; esac
case $FSYNC in on|off) ;; *) usage ;; esac
case $side:$BUILD in
  base:release) BINARY=w0 ;;
  base:measure) BINARY=w0m ;;
  head:release) BINARY=head@$GATE ;;
  head:measure) BINARY=head-m@$GATE ;;
esac
case ${BASE_REUSE:-} in ''|on|off) ;; *) usage ;; esac
if [ $side = base ] && [ -n "$TUPLE" ]; then
  TUPLE=$(echo "$TUPLE" | awk -F, -v r="${BASE_REUSE:-}" '{ print "off," (r != "" ? r : $2) ",off," $4 }')
fi
[ -x $P/bin/postgres ] || { echo "no install at $P: setup.sh install $side${BUILD#release}"; exit 2; }
B=$P/bin D=$G/data-writes-$name SD=$G/data-writes-$name-standby OUT=$LOGS/writes-$name
mkdir -p $LOGS
machine() { echo "== $1 $(date)"; uptime; sysctl vm.swapusage; memory_pressure | tail -1; vm_stat | head -6; /bin/df -h / /Volumes/ExternalData | tail -2; }
while [ -e /Volumes/ExternalData/quiet.lock ]; do log "waiting: quiet.lock"; sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
echo "bitbm25 write-path write benchmark $name ($BINARY, gate-wp writes.sh, port $PORT), pid $$, $(date)" > $L/owner.txt
cleanup() {
  [ -n "$STANDBY" ] && $B/pg_ctl -D $SD -m fast -w stop > /dev/null 2>&1
  $B/pg_ctl -D $D -m fast -w stop > /dev/null 2>&1 || true
  machine end >> $OUT.machine
  /bin/rm -rf $D $SD
  /bin/rm -f $L/owner.txt; rmdir $L
}
trap cleanup EXIT; trap 'exit 143' INT TERM
/bin/rm -rf $D $SD
$B/initdb -D $D -A trust -U "$(whoami)" -E UTF8 --locale=C > /dev/null
# gate-esd's settings (the wave gate's shared_buffers, work memories), autovacuum at Postgres's
# defaults; its log, planning statistics and the WAL kept for the phase's index WAL (walattr)
cat >> $D/postgresql.conf <<CONF
listen_addresses = 'localhost'
port = $PORT
shared_buffers = 1GB
fsync = $FSYNC
work_mem = 64MB
maintenance_work_mem = 1GB
jit = off
log_autovacuum_min_duration = 0
shared_preload_libraries = 'pg_stat_statements'
pg_stat_statements.track_planning = on
wal_keep_size = 8GB
CONF
# the swap trace is head's alone (W0m has no bitbm25.trace_swaps)
[ "$BINARY" = "head-m@$GATE" ] && echo "bitbm25.trace_swaps = on" >> $D/postgresql.conf
machine start > $OUT.machine
$B/pg_ctl -D $D -l $OUT.server.log -w start > /dev/null
args="--dsn postgresql://localhost:$PORT/postgres --out $OUT.json --binary $BINARY --build $BUILD --server-log $OUT.server.log"
if [ -n "$STANDBY" ]; then
  $B/pg_basebackup -h localhost -p $PORT -D $SD -R -X stream > /dev/null
  cat >> $SD/postgresql.conf <<CONF
port = $SPORT
hot_standby = on
fsync = $FSYNC
CONF
  $B/pg_ctl -D $SD -l $OUT.standby.log -w start > /dev/null
  args="$args --standby-dsn postgresql://localhost:$SPORT/postgres --standby-readers 2"
fi
[ -n "$TUPLE" ] && args="$args --tuple $TUPLE"
[ -n "$OPTIONLESS" ] && args="$args --index-options none"
[ -n "$PART" ] && args="$args --partition-by"
[ -n "$SMOKE" ] && args="$args --smoke"
log "bench.writes $name: $BINARY ($(cat $P/wp.commit 2>/dev/null)) fsync=$FSYNC $args $*"
(cd $OSB && UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.writes $args "$@") > $OUT.log 2>&1
log "done: $OUT.json"
