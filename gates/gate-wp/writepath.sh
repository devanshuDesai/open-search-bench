#!/bin/sh
# bitbm25 write-path plan, Task 5: one side of a writepath.py pair (open-search-bench
# `bench.writepath`) on a fresh data directory, port 29706, under bench.lock.
# Usage: writepath.sh <command> <name> base|head|t9 [--build release|measure] [--gate T7|T11]
#                     [--fsync off|on] [--tuple a,r,m,t] [--case C] [--smoke] [-- bench.writepath args]
#   <command>  insert update upsert firstuse sparse copy build static policy vacuum widevacuum
#              waits outcomes neighbours concurrent disk extending_readers reader_release cold_race
#              release_paths (bench.writepath --help says what each runs)
#   t9         Task 10's base commit (setup.sh install t9 <rev>): release builds only, the binary t9
#              (pending_analyzed, no merge_on_insert: a tuple with merge on is refused), --gate ignored
#   --case C   release_paths' and reader_release's case (bench.writepath --help lists them); the
#              pressure case's server gets shared_buffers = 16MB (RC-I21), every other 1GB
#   --smoke    each command's smoke sizes (writepath.params)
#   R28's pair is one call per side, each on a fresh data directory (cold), in the order head, base,
#   base, head; insert/update/upsert run once per call (writepath.params; `-- --runs N` overrides)
#   --tuple names the head's tuple; base (W0, neither switch) runs it as off,r,off,t, its reuse r
#   the tuple's unless BASE_REUSE=on|off names the other W0 baseline (summary.members refuses a
#   base whose read-back settings don't stand for the baseline). neighbours takes the default as
#   given on both sides (it maps each neighbour for W0 itself). A mapped base names the head's
#   tuple as its --schedule: the workload it runs is the head's (reader_release's writers' flushes)
set -e
G=/Volumes/ExternalData/exp/gate-wp OSB=/Volumes/ExternalData/exp/osb-wp
LOGS=$G/logs.noindex  # outside Spotlight, as each run's cluster (Task 10 U9)
L=/Volumes/ExternalData/bench.lock
PORT=29706
COMMANDS="insert update upsert firstuse sparse copy build static policy vacuum widevacuum waits outcomes neighbours concurrent disk extending_readers reader_release cold_race release_paths"
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { sed -n '4,20p' "$0"; exit 2; }
[ $# -ge 3 ] || usage
cmd=$1 name=$2 side=$3; shift 3
case " $COMMANDS " in *" $cmd "*) ;; *) usage ;; esac
case $side in base|head|t9) ;; *) usage ;; esac
BUILD=release GATE=T7 FSYNC=off TUPLE= SMOKE= CASE=
while [ $# -gt 0 ]; do
  case $1 in
    --build) BUILD=$2; shift ;;
    --gate) GATE=$2; shift ;;
    --fsync) FSYNC=$2; shift ;;
    --tuple) TUPLE=$2; shift ;;
    --case) CASE=$2; shift ;;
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
  t9:measure) echo "side t9 is a release build only (setup.sh install t9)"; usage ;;
  t9:release) BINARY=t9 ;;
  base:release) BINARY=w0 ;;
  base:measure) BINARY=w0m ;;
  head:release) BINARY=head@$GATE ;;
  head:measure) BINARY=head-m@$GATE ;;
esac
case ${BASE_REUSE:-} in ''|on|off) ;; *) usage ;; esac
SCHEDULE=
if [ $side = base ] && [ -n "$TUPLE" ] && [ $cmd != neighbours ]; then
  SCHEDULE=$TUPLE
  TUPLE=$(echo "$TUPLE" | awk -F, -v r="${BASE_REUSE:-}" '{ print "off," (r != "" ? r : $2) ",off," $4 }')
fi
# the cluster's folder is named *.noindex: Spotlight indexes the drive, and its importers took up to 190% CPU on each run's
# fresh cluster while the run was timed (Task 10 U9)
B=$P/bin D=$G/data-writepath-$name.noindex OUT=$LOGS/writepath-$cmd-$name
args="$cmd --dsn postgresql://localhost:$PORT/postgres --out $OUT.json --binary $BINARY"
[ -n "$TUPLE" ] && args="$args --tuple $TUPLE"
[ -n "$SCHEDULE" ] && args="$args --schedule $SCHEDULE"
[ -n "$CASE" ] && args="$args --case $CASE"
[ -n "$SMOKE" ] && args="$args --smoke"
COMMIT=$(cat $P/wp.commit 2>/dev/null) || true
[ -n "$COMMIT" ] && args="$args --commit $COMMIT"
# autovacuum: on with a 1 s naptime (copy times its clearing of the COPY's segments; every other command's tables have it off),
# off for release_paths: its repetitions create and drop tables, and a catalog analyze's snapshot open across a bulk delete
# left the timed VACUUM nothing it could remove (Task 10 U9)
AV=on
[ $cmd = release_paths ] && AV=off
# checkpoints: none during a release_paths run (max_wal_size 32GB, checkpoint_timeout 1h), and 2 GB of WAL kept for recycling,
# so a case can make its segments before timing (releasepaths: wal_segments): a fresh cluster creates every segment it
# writes, and a flush that crossed into a new one took 17 ms to 2 s at the same ordinals in every run; a bulk delete's two
# checkpoints a run raised its slow VACUUMs from 24% to 37% while they ran (Task 10 U9)
CK=on
[ $cmd = release_paths ] && CK=off
[ -n "${WRITEPATH_DRY:-}" ] && { echo "$P $BINARY $TUPLE $args autovacuum=$AV checkpoints=$CK data=$D"; exit 0; }  # the arguments, no server (tests)
[ -x $P/bin/postgres ] || { echo "no install at $P: setup.sh install $side${BUILD#release}"; exit 2; }
mkdir -p $LOGS
while [ -e /Volumes/ExternalData/quiet.lock ]; do log "waiting: quiet.lock"; sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
echo "bitbm25 write-path writepath $cmd $name ($BINARY, gate-wp writepath.sh, port $PORT), pid $$, $(date)" > $L/owner.txt
SB=1GB
[ "$CASE" = pressure ] && SB=16MB
cleanup() {
  $B/pg_ctl -D $D -m fast -w stop > /dev/null 2>&1 || true
  /bin/rm -rf $D
  /bin/rm -f $L/owner.txt; rmdir $L
}
trap cleanup EXIT; trap 'exit 143' INT TERM
/bin/rm -rf $D
$B/initdb -D $D -A trust -U "$(whoami)" -E UTF8 --locale=C > /dev/null
# writes.sh's settings, autovacuum as above
cat >> $D/postgresql.conf <<CONF
listen_addresses = 'localhost'
port = $PORT
shared_buffers = $SB
fsync = $FSYNC
work_mem = 64MB
maintenance_work_mem = 1GB
jit = off
autovacuum = $AV
autovacuum_naptime = 1s
log_autovacuum_min_duration = 0
CONF
[ $CK = off ] && printf 'min_wal_size = 2GB\nmax_wal_size = 32GB\ncheckpoint_timeout = 1h\n' >> $D/postgresql.conf
$B/pg_ctl -D $D -l $OUT.server.log -w start > /dev/null
$B/psql -X -q -h localhost -p $PORT -d postgres -c "CREATE EXTENSION pg_bitbm25"
log "bench.writepath $cmd $name: $BINARY ($(cat $P/wp.commit 2>/dev/null)) fsync=$FSYNC $args $*"
# the rest of the machine across the client's run (bench.machine: other processes' CPU, the server's tree left out; vm_stat;
# load, swap, free memory), in $OUT.machine.json; pertask.sh runs a disturbed run again (Task 10 U9)
snap() { ps -A -o pid=,ppid=,time=,comm= > $OUT.ps$1; { vm_stat; sysctl vm.loadavg vm.swapusage; } > $OUT.vm$1; }
snap 0; t0=$(python3 -c 'import time; print(time.time())')
(cd $OSB && PG_BIN=$B PG_LOG=$OUT.server.log UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.writepath $args "$@") > $OUT.log 2>&1
snap 1; wall=$(python3 -c "import time; print(round(time.time() - $t0, 3))") pm=$(head -1 $D/postmaster.pid 2>/dev/null) || true
(cd $OSB && UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.machine --ps0 $OUT.ps0 --ps1 $OUT.ps1 \
  --vm0 $OUT.vm0 --vm1 $OUT.vm1 --wall $wall ${pm:+--exclude-tree $pm}) > $OUT.machine.json
log "done: $OUT.json (machine: $(cat $OUT.machine.json))"
