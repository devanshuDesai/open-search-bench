#!/bin/sh
# piece-es-d D4 Step 3: data directories for Part D's extension gate (A10's method, gate-esb2's
# setup6.sh), max_parallel_* 0. Two copies of release 18.7: pg-base with wave4's c2fa63d (Part D's
# baseline) and pg-head with Part D's head, each installed by rustup's compiler (1.100.0,
# 0ef1bc386) from gate-esd/src (a detached worktree of bitbm25-esd); data-<side> made by
# `bench.scale det-setup` (open-search-bench-es, es-bench) under its own install.
# Usage: setup.sh install base c2fa63d ; setup.sh install head <Part D's head>
#        setup.sh data base ; setup.sh data head
set -e
export CARGO_HOME=/Volumes/ExternalData/XDG/cargo RUSTUP_HOME=/Volumes/ExternalData/XDG/rustup PGRX_HOME=/Volumes/ExternalData/XDG/pgrx-w2
export PATH=/Volumes/ExternalData/XDG/rustup/toolchains/stable-aarch64-apple-darwin/bin:$CARGO_HOME/bin:$PATH
G=/Volumes/ExternalData/gate-esd H=/Volumes/ExternalData/repos/bitbm25-esd
OSB=/Volumes/ExternalData/repos/open-search-bench-es
PORT=29597
log() { echo "[$(date +%H:%M:%S)] $*"; }
while [ -e /Volumes/ExternalData/quiet.lock ]; do sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
case $1 in
  install)
    side=$2 rev=$3
    [ -n "$rev" ] || { echo "usage: setup.sh install base|head <rev>"; exit 2; }
    [ -d $G/pg-$side ] || /bin/cp -R /Volumes/ExternalData/XDG/pg-bench/18.7 $G/pg-$side
    [ -d $G/src ] || git -C $H worktree add -q --detach $G/src $rev
    git -C $G/src checkout -q --detach $rev
    log "install $side at $(git -C $G/src rev-parse --short HEAD) ($(rustc -V))"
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
    (cd $OSB && PATH=$B:$PATH UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.scale det-setup "postgresql://localhost:$PORT/gate")
    git -C $OSB rev-parse HEAD > $D/osb.commit
    log "data $side done" ;;
  *) echo "usage: setup.sh install base|head <rev> | data base|head"; exit 2 ;;
esac
