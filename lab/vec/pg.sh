#!/bin/sh
# The benchmark Postgres: a release build (no asserts) of 18.7 with its own data directory, on
# loopback port 28900. Usage: lab/vec/pg.sh init|start|stop|psql [args]
PG=${VECBENCH_PG:-/Volumes/ExternalData/XDG/pg-bench}  # lab/vec/cloud/setup.sh puts it under ~/vecbench
B=$PG/18.7/bin D=$PG/data-18
# Postgres refuses to run as root: as root (a cloud container), run the server as the user vecbench
AS="" LOG=$PG/server.log
if [ "$(id -u)" = 0 ]; then
  id vecbench >/dev/null 2>&1 || useradd --system --no-create-home vecbench
  AS="runuser -u vecbench --" LOG=$D/server.log
  d=$PG; while [ "$d" != / ]; do chmod o+x "$d"; d=$(dirname "$d"); done  # let it reach the binaries
fi
case "$1" in
  init) [ -d "$D" ] || { mkdir -p "$D" && { [ -z "$AS" ] || chown vecbench "$D"; } &&
    $AS "$B/initdb" -D "$D" -U bench --no-sync >/dev/null && $AS sh -c "cat >> '$D/postgresql.conf'" <<CONF
listen_addresses = 'localhost'
port = 28900
shared_buffers = 4GB
maintenance_work_mem = 2GB
work_mem = 64MB
max_parallel_maintenance_workers = 6
max_wal_size = 16GB
checkpoint_timeout = 30min
fsync = off                 # throwaway benchmark data
synchronous_commit = off
jit = off
CONF
  } ;;
  start) $AS "$B/pg_ctl" -D "$D" -l "$LOG" -w start ;;
  stop) $AS "$B/pg_ctl" -D "$D" -m fast -w stop ;;
  psql) shift; "$B/psql" -h localhost -p 28900 -U bench -d postgres "$@" ;;
  *) echo "usage: $0 init|start|stop|psql"; exit 1 ;;
esac
