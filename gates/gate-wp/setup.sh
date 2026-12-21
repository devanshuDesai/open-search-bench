#!/bin/sh
# bitbm25 write-path plan, Task 5: the gates' installs and A10's data (copied from gate-esd/setup.sh).
# Copies of release Postgres 18.7 (XDG/pg-bench/18.7), each with pg_bitbm25 installed by rustup's
# compiler from gate-wp-src (a detached worktree of bitbm25) at the given revision, with the shipped
# analysis features (all but lindera-zh):
#   install base <rev>     W0 (3896a05), release build            -> pg-base
#   install head <rev>     piece-wp's head, release build         -> pg-head
#   install base-m <rev>   W0m (piece-wp-w0m), measure build      -> pg-base-m
#   install head-m <rev>   piece-wp's head, measure build         -> pg-head-m
#   install prev           Task 2's pgrx-prev (W0 with injection points on pgrx's 18.7), if missing
#   data base|head         A10's data directory data-<side> (bench.scale det-setup) on port 29707
#   data-build base|head   the build rows' data directory data-build-<side> (gate.sh build)
#   data-g4                G4's pair (gate.sh g4) from pg-$G4_PG (default head): data-g4-off (port
#                          29710) and data-g4-on (29711), each a database gate with pg_bitbm25 and
#                          wp.analyzed set to its side (ALTER DATABASE)
#   digest base|head|t9|base-m|head-m   the installed package's SHA-256 (I28), also written at install
#                          to pg-<side>/wp.sha256: the library and the extension's control and SQL files
# Every subcommand takes --smoke (data-build: 20,000 rows, not 500,000; the others are the same).
set -e
export CARGO_HOME=/Volumes/ExternalData/XDG/cargo RUSTUP_HOME=/Volumes/ExternalData/XDG/rustup PGRX_HOME=/Volumes/ExternalData/XDG/pgrx-wp
export PERL5LIB=/Volumes/ExternalData/XDG/perl5/lib/perl5 PATH=/Volumes/ExternalData/XDG/cargo/bin:$PATH
export BINDGEN_EXTRA_CLANG_ARGS="-isysroot /Library/Developer/CommandLineTools/SDKs/MacOSX27.2.sdk"
G=/Volumes/ExternalData/exp/gate-wp SRC=/Volumes/ExternalData/exp/gate-wp-src OSB=/Volumes/ExternalData/exp/osb-wp
PG=/Volumes/ExternalData/XDG/pg-bench/18.7
FEATURES="icu jieba chinese-convert lindera-ja lindera-ko"
PORT=29707 BUILD_PORT=29710
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
LOCK=/Volumes/ExternalData/exp/bitbm25-wp/.superpowers/sdd/2026-12-14-write-path/build.lock
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { echo "usage: setup.sh install base|head|t9|base-m|head-m <rev> | install prev | data base|head | data-build base|head | data-g4 | digest <side>  [--smoke]"; exit 2; }
digest() { # side: SHA-256 over the installed package's files (name and content), I28's digest
  P=$G/pg-$1/bin/pg_config
  [ -x $P ] || { echo "no install at pg-$1" >&2; return 2; }
  lib=$($P --pkglibdir) ext=$($P --sharedir)/extension
  ls $lib/pg_bitbm25.* > /dev/null 2>&1 || { echo "pg_bitbm25 isn't installed in pg-$1" >&2; return 2; }
  { (cd $lib && /usr/bin/shasum -a 256 pg_bitbm25.*); (cd $ext && /usr/bin/shasum -a 256 pg_bitbm25*); } | /usr/bin/shasum -a 256 | cut -d' ' -f1
}
SMOKE=
for a in "$@"; do [ "$a" = --smoke ] && SMOKE=1; done
set -- $(for a in "$@"; do [ "$a" = --smoke ] || echo "$a"; done)
while [ -e /Volumes/ExternalData/quiet.lock ]; do sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
initdb_side() { # pg-dir data-dir port
  /bin/rm -rf $2
  $1/bin/initdb -D $2 -A trust -U "$(whoami)" -E UTF8 --locale=C > /dev/null
  cat >> $2/postgresql.conf <<CONF
listen_addresses = 'localhost'
port = $3
fsync = off
shared_buffers = 128MB
autovacuum = off
jit = off
max_parallel_maintenance_workers = 0
max_parallel_workers_per_gather = 0
default_statistics_target = 400
CONF
}
case $1 in
  install)
    side=$2 rev=$3
    case $side in
      base|head|t9) kind=release extra= ;;
      base-m|head-m) kind=measure extra=" measure" ;;
      prev) [ -d $G/pgrx-prev ] && { log "pgrx-prev is there: $(ls $G/pgrx-prev/lib/postgresql/pg_bitbm25* 2>/dev/null | head -1)"; exit 0; }
            /bin/cp -cR $PGRX_HOME/18.7/pgrx-install $G/pgrx-prev
            git -C $SRC checkout -q --detach 3896a05
            /usr/bin/lockf -k $LOCK sh -c "cd $SRC/pg && CARGO_TARGET_DIR=$G/target-prev cargo pgrx install --features 'pg18 injection_points' --no-default-features --pg-config $G/pgrx-prev/bin/pg_config > $G/install-prev.log 2>&1"
            tail -2 $G/install-prev.log; exit 0 ;;
      *) usage ;;
    esac
    [ -n "$rev" ] || usage
    [ -d $G/pg-$side ] || /bin/cp -R $PG $G/pg-$side
    # the checkout, the build and the commit file are one step under the lock: another agent's
    # build of gate-wp-src can't move the revision between them
    log "install $side ($kind) at $rev ($(rustc -V))"
    /usr/bin/lockf -k $LOCK sh -c "git -C $SRC checkout -q --detach $rev && cd $SRC/pg && CARGO_TARGET_DIR=$G/target-$kind cargo pgrx install --release --features '$FEATURES$extra' --pg-config $G/pg-$side/bin/pg_config > $G/install-$side.log 2>&1 && git -C $SRC rev-parse HEAD > $G/pg-$side/wp.commit"
    echo "$kind" > $G/pg-$side/wp.build
    digest $side > $G/pg-$side/wp.sha256
    log "pg-$side: $(cat $G/pg-$side/wp.commit), sha256 $(cat $G/pg-$side/wp.sha256)"
    tail -2 $G/install-$side.log ;;
  digest)
    case $2 in base|head|t9|base-m|head-m) digest $2 ;; *) usage ;; esac ;;
  data)
    case $2 in base|head) ;; *) usage ;; esac
    side=$2 B=$G/pg-$2/bin D=$G/data-$2
    initdb_side $G/pg-$side $D $PORT
    $B/pg_ctl -D $D -l $G/server-$side.log -w start > /dev/null
    trap "$B/pg_ctl -D $D -m fast -w stop" EXIT
    $B/createdb -h localhost -p $PORT gate
    log "det-setup $side ($(cat $G/pg-$side/wp.commit))"
    (cd $OSB && PATH=$B:$PATH $UV -m bench.scale det-setup "postgresql://localhost:$PORT/gate")
    git -C $OSB rev-parse HEAD > $D/osb.commit
    log "data $side done" ;;
  data-build)
    case $2 in base|head) ;; *) usage ;; esac
    side=$2 B=$G/pg-$2/bin D=$G/data-build-$2 rows=500000
    [ -n "$SMOKE" ] && rows=20000
    initdb_side $G/pg-$side $D $BUILD_PORT
    $B/pg_ctl -D $D -l $G/server-build-$side.log -w start > /dev/null
    trap "$B/pg_ctl -D $D -m fast -w stop" EXIT
    $B/createdb -h localhost -p $BUILD_PORT gate
    $B/psql -X -q -h localhost -p $BUILD_PORT -d gate -v ON_ERROR_STOP=1 -c "CREATE EXTENSION pg_bitbm25" -c "CREATE TABLE docs (id bigint PRIMARY KEY, body text)"
    (cd $OSB && $UV -c "
import sys
from bench import corpus
for i, d in enumerate(corpus.synthetic($rows, seed=0)):
    sys.stdout.write(f'{i}\t' + d.replace('\\\\', ' ').replace('\t', ' ').replace('\n', ' ') + '\n')
") | $B/psql -X -q -h localhost -p $BUILD_PORT -d gate -v ON_ERROR_STOP=1 -c "\\copy docs (id, body) FROM STDIN"
    $B/psql -X -q -h localhost -p $BUILD_PORT -d gate -v ON_ERROR_STOP=1 -c "VACUUM ANALYZE docs"
    echo $rows > $D/build.rows
    log "data-build $side: $rows rows" ;;
  data-g4)
    P=$G/pg-${G4_PG:-head} L=/Volumes/ExternalData/bench.lock
    [ -x $P/bin/postgres ] || { echo "no install at $P" >&2; exit 2; }
    # bench.lock (the directory lock gate.sh g4 holds while it uses data-g4-*): never replaced
    # under a live run
    until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
    echo "bitbm25 write-path setup.sh data-g4 (gate-wp, pg-${G4_PG:-head}), pid $$, $(date)" > $L/owner.txt
    D=
    # on any exit: the server started (if one runs), then the lock
    trap '[ -n "$D" ] && [ -f $D/postmaster.pid ] && $P/bin/pg_ctl -D $D -m fast -w stop > /dev/null; /bin/rm -f $L/owner.txt; rmdir $L' EXIT
    trap 'exit 143' INT TERM
    for s in off on; do
      if $P/bin/pg_ctl -D $G/data-g4-$s status > /dev/null 2>&1; then echo "a server runs on $G/data-g4-$s: stop it first" >&2; exit 2; fi
    done
    for s in off on; do
      port=29710; [ $s = on ] && port=29711
      D=$G/data-g4-$s
      initdb_side $P $D $port
      $P/bin/pg_ctl -D $D -l $G/server-g4-$s.log -w start > /dev/null
      $P/bin/createdb -h localhost -p $port gate
      $P/bin/psql -X -q -h localhost -p $port -d gate -v ON_ERROR_STOP=1 -c "CREATE EXTENSION pg_bitbm25" -c "ALTER DATABASE gate SET wp.analyzed = '$s'"
      $P/bin/pg_ctl -D $D -m fast -w stop > /dev/null
      log "data-g4-$s: port $port, wp.analyzed = $s, pg-${G4_PG:-head} ($(cat $P/wp.commit 2>/dev/null))"
    done ;;
  *) usage ;;
esac
