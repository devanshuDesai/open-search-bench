#!/bin/sh
# es-d6 (lead's pre-judgment, 2026-12-14): A10's instruction gate (gate-esd/gate.sh judged: the 11
# judged queries, their planning, REINDEX; ab 6, single-user backends, max_parallel_* 0) of 3896a05
# with every candidate default on (pg-d6on), against wave4 c2fa63d (pg-d6base) and against 3896a05
# as is (pg-d6off). Installs and data under bench.lock (locked.sh); gate.sh takes it itself.
G=/Volumes/ExternalData/gate-esd W=/Volumes/ExternalData/esd-work LOGS=/Volumes/ExternalData/esd-logs
OSB=/Volumes/ExternalData/repos/open-search-bench-es PORT=29597
set -e
$W/locked.sh "es-d6: A10 pre-judgment installs (d6base c2fa63d, d6off 3896a05, d6on)" sh -c "
  $G/setup.sh install d6base c2fa63d && $G/setup.sh install d6off 3896a05 && $W/d6/a10/install-on.sh &&
  $G/setup.sh data d6base && $G/setup.sh data d6off && $G/setup.sh data d6on"
# answers at the defaults: bench.scale check (gate.sh sql's check, the sql dir as generated at es-bench 0d63f16)
for side in d6on:all d6off:all d6base:judged; do
  s=${side%%:*} what=${side##*:}
  $G/pg-$s/bin/pg_ctl -D $G/data-$s -l $G/server-check.log -w start > /dev/null
  (cd $OSB && PATH=$G/pg-$s/bin:$PATH UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.scale check "postgresql://localhost:$PORT/gate" $G/sql $what) && echo "check $s $what: ok" || echo "check $s $what: FAILED"
  $G/pg-$s/bin/pg_ctl -D $G/data-$s -m fast -w stop > /dev/null
done
BASE=d6base:d6base HEAD=d6on:d6on $G/gate.sh judged
BASE=d6off:d6off HEAD=d6on:d6on $G/gate.sh judged
