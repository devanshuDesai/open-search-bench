#!/bin/sh
# bitbm25 write-path plan, Task 5: one side of a writepath.py pair (open-search-bench
# `bench.writepath`) on a fresh data directory, port 29706, under bench.lock.
# Usage: writepath.sh <command> <name> base|head [--build release|measure] [--gate T7|T11]
#                     [--fsync off|on] [--tuple a,r,m,t] [--smoke] [-- bench.writepath args]
#   <command>  insert update upsert firstuse sparse copy build static policy vacuum widevacuum
#              waits outcomes neighbours concurrent disk (bench.writepath --help says what each runs)
#   --smoke    each command's smoke sizes (writepath.params)
#   R28's pair is one call per side, each on a fresh data directory (cold), in the order head, base,
#   base, head; insert/update/upsert run once per call (writepath.params; `-- --runs N` overrides)
#   --tuple names the head's tuple; base (W0, neither switch) runs it as off,r,off,t, its reuse r
#   the tuple's unless BASE_REUSE=on|off names the other W0 baseline (summary.members refuses a
#   base whose read-back settings don't stand for the baseline). neighbours takes the default as
#   given on both sides (it maps each neighbour for W0 itself).
set -e
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
LOGS=$G/logs
L=/Volumes/ExternalData/bench.lock
PORT=29706
COMMANDS="insert update upsert firstuse sparse copy build static policy vacuum widevacuum waits outcomes neighbours concurrent disk"
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { sed -n '4,14p' "$0"; exit 2; }
[ $# -ge 3 ] || usage
cmd=$1 name=$2 side=$3; shift 3
case " $COMMANDS " in *" $cmd "*) ;; *) usage ;; esac
case $side in base|head) ;; *) usage ;; esac
BUILD=release GATE=T7 FSYNC=off TUPLE= SMOKE=
while [ $# -gt 0 ]; do
  case $1 in
    --build) BUILD=$2; shift ;;
    --gate) GATE=$2; shift ;;
    --fsync) FSYNC=$2; shift ;;
    --tuple) TUPLE=$2; shift ;;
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
if [ $side = base ] && [ -n "$TUPLE" ] && [ $cmd != neighbours ]; then
  TUPLE=$(echo "$TUPLE" | awk -F, -v r="${BASE_REUSE:-}" '{ print "off," (r != "" ? r : $2) ",off," $4 }')
fi
[ -x $P/bin/postgres ] || { echo "no install at $P: setup.sh install $side${BUILD#release}"; exit 2; }
B=$P/bin D=$G/data-writepath-$name OUT=$LOGS/writepath-$cmd-$name
mkdir -p $LOGS
while [ -e /Volumes/ExternalData/quiet.lock ]; do log "waiting: quiet.lock"; sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
echo "bitbm25 write-path writepath $cmd $name ($BINARY, gate-wp writepath.sh, port $PORT), pid $$, $(date)" > $L/owner.txt
cleanup() {
  $B/pg_ctl -D $D -m fast -w stop > /dev/null 2>&1 || true
  /bin/rm -rf $D
  /bin/rm -f $L/owner.txt; rmdir $L
}
trap cleanup EXIT; trap 'exit 143' INT TERM
/bin/rm -rf $D
$B/initdb -D $D -A trust -U "$(whoami)" -E UTF8 --locale=C > /dev/null
# writes.sh's settings; autovacuum on with a 1 s naptime (copy times its clearing of the COPY's
# segments; every other command's tables have autovacuum off)
cat >> $D/postgresql.conf <<CONF
listen_addresses = 'localhost'
port = $PORT
shared_buffers = 1GB
fsync = $FSYNC
work_mem = 64MB
maintenance_work_mem = 1GB
jit = off
autovacuum = on
autovacuum_naptime = 1s
log_autovacuum_min_duration = 0
CONF
$B/pg_ctl -D $D -l $OUT.server.log -w start > /dev/null
$B/psql -X -q -h localhost -p $PORT -d postgres -c "CREATE EXTENSION pg_bitbm25"
args="$cmd --dsn postgresql://localhost:$PORT/postgres --out $OUT.json --binary $BINARY"
[ -n "$TUPLE" ] && args="$args --tuple $TUPLE"
[ -n "$SMOKE" ] && args="$args --smoke"
log "bench.writepath $cmd $name: $BINARY ($(cat $P/wp.commit 2>/dev/null)) fsync=$FSYNC $args $*"
(cd $OSB && UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.writepath $args "$@") > $OUT.log 2>&1
log "done: $OUT.json"
