#!/bin/bash
# Qdrant in production mode, its development mode (which our runs before 2026-12-24 used by mistake, JOURNAL P158), and
# calipers, on the same data and in turn. Every collection is loaded in production mode; the server then starts again in
# the other mode on the same files. Blocks: production, development, calipers, calipers, development, production.
# Qdrant is the binary of its Docker image (qdrant/qdrant:v1.20.3) with the image's C library and config, not our own build as before.
#   served:  srvonly.py's compiled clients, servers on cores 0-2, client on core 3; m 32, ef_construct 256, int8, 2 segments (as P118)
#   tenants: Qdrant's multitenancy setup, 1 row in 1,000, 10,000 and 100 (as P99 and P144), 500 queries, 8 clients
# usage: qmode.sh served|tenants     (one at a time, no other server or job running; needs about 5 GB of /dev/shm)
cd "$(dirname "$0")/../.." || exit 1
PY=".venv/bin/python -I -B"
D=/root/vecbench/srvonly
L=${QMODE_LOG:-/root/vecbench/qmode.log}
NOPX="env -u https_proxy -u HTTPS_PROXY -u http_proxy -u HTTP_PROXY"
export QDRANT_BIN=${QDRANT_BIN:-/root/vecbench/qdrant-image/run-qdrant} QDRANT_CONF=/root/vecbench/qdrant-image/qdrant QDRANT_STORAGE=/dev/shm/qdrant-storage
export VECBENCH_PG=/root/vecbench/pg-fold
SO=$(md5sum < $VECBENCH_PG/18.7/lib/postgresql/pg_calipers.so | cut -c1-8)
say() { echo "$(date +%H:%M:%S) $*" | tee -a "$L"; }
pgrep -f "pg-fold/18.7/bin/[p]ostgres|[q]drant --disable-telemetry" >/dev/null && { say "a server runs: stop"; exit 1; }
[ -e "$QDRANT_STORAGE" ] && { say "$QDRANT_STORAGE exists: stop"; exit 1; }
cleanup() {
  $NOPX sh lab/vec/qdrant.sh stop >> "$L" 2>&1
  lab/vec/pg.sh stop >> "$L" 2>&1
  if [ -d /dev/shm/qdrant-storage ]; then rm -rf -- /dev/shm/qdrant-storage; fi
  rm -f -- /dev/shm/qdrant-storage.segments
  say "cleaned up"
}
trap cleanup EXIT
qstart() {  # MODE [command before it]: on loopback only; its log says which mode it runs in
  $NOPX QDRANT_MODE=$1 ${2:-} sh lab/vec/qdrant.sh start >> "$L" 2>&1 9>&- || { say "qdrant start ($1) failed"; exit 1; }
  QPID=$(cut -d' ' -f1 $QDRANT_STORAGE.pid)
  say "qdrant in $1 mode, pid $QPID: $(grep -c 'Audit logging enabled' $QDRANT_STORAGE.log) audit lines at the start, $(grep -c DEBUG $QDRANT_STORAGE.log) debug lines"
}
settled() { $NOPX $PY lab/vec/qdrantbench.py settle cohere-1m --collection "$1" >> "$L" 2>&1 || { say "settle failed"; exit 1; }; }  # before the stop after a load
qstop() { say "qdrant wrote $(wc -c < $QDRANT_STORAGE.log) bytes of log, $(cat $QDRANT_CONF/storage/audit/* 2>/dev/null | wc -c) bytes of audit"
  $NOPX sh lab/vec/qdrant.sh stop >> "$L" 2>&1; if [ -d $QDRANT_CONF/storage/audit ]; then rm -rf -- /root/vecbench/qdrant-image/qdrant/storage/audit; fi; }
qblock() {  # MODE CPUS COMMAND...
  local mode=$1 cpus=$2; shift 2
  qstart "$mode" "$cpus"
  $NOPX $PY lab/vec/qdrantbench.py same cohere-1m --collection "$C" >> "$L" 2>&1 || { say "the restart changed the segments: stop"; exit 1; }
  RUN_LABEL=qmode-$mode "$@" >> "$L" 2>&1 || say "qdrant ($mode) failed"; say "qdrant ran in $mode mode"; qstop
}
case $1 in
served)
  C=cohere_1m_int8_m32; export QD_COLLECTION=$C; T="taskset -c 0-2"
  $PY lab/vec/srvonly.py prep >> "$L" 2>&1 || exit 1
  $NOPX lab/vec/pg.sh start >> "$L" 2>&1 9>&-; $NOPX $PY lab/vec/srvonly.py pgcheck >> "$L" 2>&1 || { say "calipers's plan check failed"; exit 1; }; lab/vec/pg.sh stop >> "$L" 2>&1
  qstart production
  $NOPX $PY lab/vec/qdrantbench.py load cohere-1m --collection $C --quant int8 --segments 2 --fields m100 --m 32 --ef-construct 256 --bulk >> "$L" 2>&1 || { say "load failed"; exit 1; }
  say loaded; settled $C; qstop
  Q() { qblock "$1" "$T" $NOPX sh -c "$PY lab/vec/srvonly.py qd \$(cut -d' ' -f1 $QDRANT_STORAGE.pid)"; }
  P() { $T lab/vec/pg.sh start >> "$L" 2>&1 9>&- || exit 1; RUN_LABEL=qmode-$SO $NOPX $PY lab/vec/srvonly.py pg "$(head -1 /root/vecbench/pg-fold/data-18/postmaster.pid)" >> "$L" 2>&1 || say "calipers failed"; say "calipers ran"; lab/vec/pg.sh stop >> "$L" 2>&1; }
  Q production; Q development; P; P; Q development; Q production ;;
tenants)
  lab/vec/pg.sh start >> "$L" 2>&1 9>&- || exit 1
  for keep in 1000 10000 100; do
    C=cohere_1m_int8_t$keep
    qstart production
    $NOPX $PY lab/vec/qdrantbench.py load cohere-1m --collection $C --quant int8 --segments 2 --fields m$keep --tenant --bulk >> "$L" 2>&1 || { say "load failed"; exit 1; }
    say "loaded $C"; settled "$C"; qstop
    Q() { qblock "$1" "" $NOPX $PY lab/vec/qdrantbench.py run cohere-1m --collection $C --nq 500 --clients 8 --keep $keep; }
    P() { local a=(--settings 'exact:SET calipers.probes = 0'); [ $keep = 100 ] && a=(--settings 'probes=2048:SET calipers.probes = 2048' --settings 'probes=3072:SET calipers.probes = 3072' --settings 'probes=4096:SET calipers.probes = 4096')
      RUN_LABEL=qmode-$SO $NOPX $PY lab/vec/pgbench.py run cohere-1m calipers --nq 500 --clients 8 --keep $keep "${a[@]}" >> "$L" 2>&1 || say "calipers failed"; say "calipers ran under 1 in $keep"; }
    Q production; Q development; P; P; Q development; Q production
    rm -rf -- /dev/shm/qdrant-storage
  done ;;
*) echo "usage: qmode.sh served|tenants" >&2; exit 2 ;;
esac
say "qmode $1 done"
