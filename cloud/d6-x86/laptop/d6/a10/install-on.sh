#!/bin/sh
# es-d6 (lead's pre-judgment, 2026-12-14): 3896a05 with every candidate default on, compiled in
# (scale.rs: the five enable_* switches true, max_parallel_workers -1; enable_parallel_build is
# already true), installed into gate-esd/pg-d6on (a copy of release 18.7) from gate-esd/src, the path setup.sh builds
# every other side from (lead 18: one path for both sides of a gate), scale.rs restored afterwards.
set -e
export CARGO_HOME=/Volumes/ExternalData/XDG/cargo RUSTUP_HOME=/Volumes/ExternalData/XDG/rustup PGRX_HOME=/Volumes/ExternalData/XDG/pgrx-w2
export PATH=/Volumes/ExternalData/XDG/rustup/toolchains/stable-aarch64-apple-darwin/bin:$CARGO_HOME/bin:$PATH CARGO_BUILD_JOBS=4 CARGO_NET_OFFLINE=true
G=/Volumes/ExternalData/gate-esd W=/Volumes/ExternalData/gate-esd/src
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
[ -d $G/pg-d6on ] || /bin/cp -R /Volumes/ExternalData/XDG/pg-bench/18.7 $G/pg-d6on
echo "[$(date +%H:%M:%S)] install d6on: 3896a05 + defaults on ($(rustc -V))"
(cd $W/pg && CARGO_TARGET_DIR=$G/target cargo pgrx install --release --pg-config $G/pg-d6on/bin/pg_config > $G/install-d6on.log 2>&1)
echo "3896a05a8390387073bb6d51c37ad02ed189af47+defaults-on" > $G/pg-d6on/esd.commit
tail -1 $G/install-d6on.log
