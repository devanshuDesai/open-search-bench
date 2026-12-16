#!/bin/sh
# Cloud copy of laptop/gate-esd/setup.sh (A10's data and installs). Only paths differ, and the
# quiet.lock wait becomes a refusal while bench.wave runs (the cloud has one runner: this session).
# Usage: setup.sh install <side> <rev> ; setup.sh data <side>
set -e
. /home/dev/env.sh
G=/home/dev/wb/gate H=/home/dev/bitbm25 OSB=/home/user/open-search-bench
PORT=29597
log() { echo "[$(date -u +%H:%M:%S)] $*"; }
if pgrep -f "bench.wave" > /dev/null; then echo "bench.wave is running: no installs or data now"; exit 1; fi
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
case $1 in
  install)
    side=$2 rev=$3
    [ -n "$rev" ] || { echo "usage: setup.sh install <side> <rev>"; exit 2; }
    [ -d $G/pg-$side ] || /bin/cp -R /home/dev/wb/pg-bench/18.7 $G/pg-$side
    [ -d $G/src ] || git -C $H worktree add -q --detach $G/src $rev
    git -C $G/src checkout -q --detach $rev
    log "install $side at $(git -C $G/src rev-parse --short HEAD) ($(rustc -V)) RUSTFLAGS=${RUSTFLAGS-unset}"
    (cd $G/src/pg && CARGO_TARGET_DIR=$G/target cargo pgrx install --release --pg-config $G/pg-$side/bin/pg_config > $G/install-$side.log 2>&1)
    git -C $G/src rev-parse HEAD > $G/pg-$side/esd.commit
    tail -2 $G/install-$side.log ;;
  data)
    side=$2 B=$G/pg-$2/bin D=$G/data-$2
    /bin/rm -rf $D
    $B/initdb -D $D -A trust -U "$(whoami)" -E UTF8 --locale=C > /dev/null
    cat >> $D/postgresql.conf <<CONF
listen_addresses = 'localhost'
port = $PORT
fsync = off
shared_buffers = 128MB
autovacuum = off
jit = off
max_parallel_maintenance_workers = 0
max_parallel_workers_per_gather = 0
default_statistics_target = 400
CONF
    $B/pg_ctl -D $D -l $G/server-$side.log -w start > /dev/null
    trap "$B/pg_ctl -D $D -m fast -w stop" EXIT
    $B/createdb -h localhost -p $PORT gate
    log "det-setup $side ($(cat $G/pg-$side/esd.commit))"
    (cd $OSB && PATH=$B:$PATH uv run --offline python -m bench.scale det-setup "postgresql://localhost:$PORT/gate")
    git -C $OSB rev-parse HEAD > $D/osb.commit
    log "data $side done" ;;
  *) echo "usage: setup.sh install <side> <rev> | data <side>"; exit 2 ;;
esac
