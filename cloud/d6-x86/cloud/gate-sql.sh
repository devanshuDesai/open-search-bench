#!/bin/sh
# Cloud copy of `gate.sh sql` plus prejudge.sh's checks: det-sql into gate/sql, then bench.scale
# check on d6on (all), d6off (all) and d6base (judged). Paths only differ.
set -e
. /home/dev/env.sh
G=/home/dev/wb/gate OSB=/home/user/open-search-bench S=/home/dev/wb/gate/sql PORT=29597
log() { echo "[$(date -u +%H:%M:%S)] $*"; }
/bin/rm -rf $S
(cd $OSB && uv run --offline python -m bench.scale det-sql $S)
git -C $OSB rev-parse HEAD > $S/osb.commit
for side in d6on:all d6off:all d6base:judged; do
  s=${side%%:*} what=${side##*:}
  $G/pg-$s/bin/pg_ctl -D $G/data-$s -l $G/server-check.log -w start > /dev/null
  set +e
  (cd $OSB && PATH=$G/pg-$s/bin:$PATH uv run --offline python -m bench.scale check "postgresql://localhost:$PORT/gate" $S $what)
  rc=$?
  set -e
  $G/pg-$s/bin/pg_ctl -D $G/data-$s -m fast -w stop > /dev/null
  [ $rc = 0 ] && log "check $s $what: ok" || log "check $s $what: FAILED ($rc)"
done
