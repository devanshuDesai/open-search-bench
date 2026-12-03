#!/bin/sh
# The benchmark Postgres: a release build (no asserts) of 18.7 with its own data directory, on
# loopback port 28900. Usage: lab/vec/pg.sh init|start|stop|status|psql [args]
#
# Clients on this machine connect as the user bench without a password (initdb's default "trust"
# for local and loopback connections). The server listens only on localhost, so nothing off the
# machine can reach it. Do not use this cluster for anything but throwaway benchmark data.
PG=${VECBENCH_PG:-/Volumes/ExternalData/XDG/pg-bench}  # lab/vec/cloud/setup.sh puts it under ~/vecbench
case $PG in /*) ;; *) PG=$PWD/$PG ;; esac
B=$PG/18.7/bin D=$PG/data-18
AS="" LOG=$PG/server.log
# Postgres refuses to run as root: as root (a cloud container), run the server as the user vecbench
as_server() {
  [ "$(id -u)" = 0 ] || return 0
  id vecbench >/dev/null 2>&1 || useradd --system --no-create-home vecbench || exit 1
  AS="runuser -u vecbench --" LOG=$D/server.log
  d=$PG; while [ "$d" != / ]; do chmod o+x "$d" || exit 1; d=$(dirname "$d"); done  # let it reach the binaries
}
case "$1" in
  init)
    as_server
    if [ -f "$D/PG_VERSION" ]; then exit 0; fi
    [ -d "$D" ] && [ -n "$(ls -A "$D")" ] && { echo "$D exists but holds no cluster; remove it first" >&2; exit 1; }
    mkdir -p "$D" || exit 1
    [ -z "$AS" ] || chown vecbench "$D" || exit 1
    $AS "$B/initdb" -D "$D" -U bench --no-sync >/dev/null || exit 1
    $AS sh -c "cat >> '$D/postgresql.conf'" <<CONF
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
    ;;
  start) as_server; $AS "$B/pg_ctl" -D "$D" -l "$LOG" -w start ;;
  stop) as_server; $AS "$B/pg_ctl" -D "$D" -m fast -w stop ;;
  status) as_server; $AS "$B/pg_ctl" -D "$D" status >/dev/null 2>&1 ;;
  psql) shift; "$B/psql" -h localhost -p 28900 -U bench -d postgres "$@" ;;
  *) echo "usage: $0 init|start|stop|status|psql" >&2; exit 1 ;;
esac
