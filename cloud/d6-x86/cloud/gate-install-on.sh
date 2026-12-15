#!/bin/sh
# Cloud copy of laptop/d6/a10/install-on.sh: 3896a05 with every candidate default compiled on
# (scale.rs: the five enable_* switches true, max_parallel_workers -1), installed into pg-d6on
# (a copy of release 18.7) from gate/src, the path every other side builds from; scale.rs restored.
set -e
. /home/dev/env.sh
G=/home/dev/wb/gate W=/home/dev/wb/gate/src
git -C $W checkout -q -- pg/src/scale.rs
git -C $W checkout -q --detach 3896a05
trap 'git -C $W checkout -q -- pg/src/scale.rs' EXIT
python3 - $W/pg/src/scale.rs <<'PY'
import sys
p = sys.argv[1]; s = open(p).read()
for name in ("ENABLE_READ_STREAM", "ENABLE_INDEX_ONLY", "ENABLE_JOIN_LIMIT_HINT", "ENABLE_PENDING_REUSE", "ENABLE_GENERIC_ORDER_PUSHDOWN"):
    a = f"static {name}: pgrx::GucSetting<bool> = pgrx::GucSetting::<bool>::new(false);"
    assert s.count(a) == 1, name
    s = s.replace(a, a.replace("new(false)", "new(true)"))
a = "static MAX_PARALLEL_WORKERS: pgrx::GucSetting<i32> = pgrx::GucSetting::<i32>::new(0);"
assert s.count(a) == 1
s = s.replace(a, a.replace("new(0)", "new(-1)"))
assert "static ENABLE_PARALLEL_BUILD: pgrx::GucSetting<bool> = pgrx::GucSetting::<bool>::new(true);" in s
open(p, "w").write(s)
PY
git -C $W diff --stat
[ -d $G/pg-d6on ] || /bin/cp -R /home/dev/wb/pg-bench/18.7 $G/pg-d6on
echo "[$(date -u +%H:%M:%S)] install d6on: 3896a05 + defaults on ($(rustc -V)) RUSTFLAGS=${RUSTFLAGS-unset}"
(cd $W/pg && CARGO_TARGET_DIR=$G/target cargo pgrx install --release --pg-config $G/pg-d6on/bin/pg_config > $G/install-d6on.log 2>&1)
echo "3896a05a8390387073bb6d51c37ad02ed189af47+defaults-on" > $G/pg-d6on/esd.commit
tail -1 $G/install-d6on.log
