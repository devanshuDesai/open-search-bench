#!/bin/bash
# Builds of pg_calipers against each other on one host: the same table, each build's own index, srvonly.py's compiled
# client (servers on cores 0-2, client on core 3), in the order given. For JOURNAL P158: is a build slower, or the host?
# A throwaway cluster: the table (Cohere 1M, vectors in TOAST) in /dev/shm, the index, its cache, temporary files and the
# WAL on disk (about 5 GB free there), Postgres copied from pg-fold.
# usage: builds.sh NAME=DIR[@OPTIONS] ...     DIR holds pg_calipers.so and its share files somewhere below it; OPTIONS
# are the index's, such as int16_basis=true
cd "$(dirname "$0")/../.." || exit 1
PY=".venv/bin/python -I -B"
AB=/dev/shm/ab DISK=/root/vecbench/ab-disk
L=${BUILDS_LOG:-/root/vecbench/builds.log}
NOPX="env -u https_proxy -u HTTPS_PROXY -u http_proxy -u HTTP_PROXY"
export VECBENCH_PG=$AB SRVONLY_KEEPS=0,100,1000
say() { echo "$(date +%H:%M:%S) $*" | tee -a "$L"; }
pgrep -f "18.7/bin/[p]ostgres|[q]drant --disable-telemetry" >/dev/null && { say "a server runs: stop"; exit 1; }
{ [ -e $AB ] || [ -e $DISK ]; } && { say "$AB or $DISK exists: stop"; exit 1; }
[ "$(df -B1G --output=avail /root | tail -1)" -ge 5 ] || { say "less than 5 GB free on disk: stop"; exit 1; }
cleanup() {
  lab/vec/pg.sh stop >> "$L" 2>&1
  if [ -d /dev/shm/ab ]; then rm -rf -- /dev/shm/ab; fi
  if [ -d /root/vecbench/ab-disk ]; then rm -rf -- /root/vecbench/ab-disk; fi
  say "cleaned up"
}
trap cleanup EXIT
mkdir -p $AB $DISK/ts $DISK/wal && cp -a /root/vecbench/pg-fold/18.7 $AB/18.7 && rm -f -- $AB/18.7/lib/postgresql/pg_calipers.so $AB/18.7/share/postgresql/extension/pg_calipers*
chown vecbench $DISK/ts $DISK/wal; chmod o+x $DISK
lab/vec/pg.sh init >> "$L" 2>&1 || { say "initdb failed"; exit 1; }
cp -a $AB/data-18/pg_wal/. $DISK/wal/ && rm -rf -- /dev/shm/ab/data-18/pg_wal && runuser -u vecbench -- ln -s $DISK/wal $AB/data-18/pg_wal
printf "wal_level = minimal\nmax_wal_senders = 0\nmax_wal_size = 1GB\n" >> $AB/data-18/postgresql.conf
sql() { $AB/18.7/bin/psql -h localhost -p 28900 -U bench -d postgres -X -v ON_ERROR_STOP=1 -Atc "$1" >> "$L" 2>&1; }
lab/vec/pg.sh start >> "$L" 2>&1 9>&- || { say "start failed"; exit 1; }
sql "CREATE TABLESPACE disk LOCATION '$DISK/ts'" && sql "ALTER SYSTEM SET temp_tablespaces = 'disk'" || { say "tablespace failed"; exit 1; }
$NOPX $PY lab/vec/pgbench.py load cohere-1m >> "$L" 2>&1 || { say "load failed"; exit 1; }
sql "ALTER TABLE cohere_1m SET (parallel_workers = 7)"
say "loaded; free: $(df -B1M --output=avail /root | tail -1) MB on disk, $(free -m | awk '/Mem/{print $7}') MB of memory"
$PY lab/vec/srvonly.py prep >> "$L" 2>&1 || { say "prep failed"; exit 1; }
lab/vec/pg.sh stop >> "$L" 2>&1
for b in "$@"; do
  name=${b%%=*} dir=${b#*=} with=""
  case $dir in *@*) with="WITH (${dir#*@})" dir=${dir%%@*} ;; esac
  so=$(find "$dir" -name pg_calipers.so | head -1); share=$(dirname "$(find "$dir" -name pg_calipers.control | head -1)")
  rm -f -- $AB/18.7/lib/postgresql/pg_calipers.so $AB/18.7/share/postgresql/extension/pg_calipers*
  install -m 755 "$so" $AB/18.7/lib/postgresql/pg_calipers.so && install -m 644 "$share"/pg_calipers* $AB/18.7/share/postgresql/extension/ || { say "$name: install failed"; exit 1; }
  md5=$(md5sum < "$so" | cut -c1-8)
  $NOPX lab/vec/pg.sh start >> "$L" 2>&1 9>&- || { say "$name: start failed"; exit 1; }
  t=$SECONDS
  sql "DROP EXTENSION IF EXISTS pg_calipers CASCADE" && sql "CREATE EXTENSION pg_calipers" && sql "CREATE INDEX cohere_1m_calipers ON cohere_1m USING calipers (embedding vector_cosine_ops, ((id % 10000)), ((id % 1000)), ((id % 100)), ((id % 10))) $with TABLESPACE disk" || { say "$name: index failed"; exit 1; }
  say "$name ($md5): index built in $((SECONDS - t)) s"
  sql "VACUUM ANALYZE cohere_1m"; lab/vec/pg.sh stop >> "$L" 2>&1
  $NOPX taskset -c 0-2 lab/vec/pg.sh start >> "$L" 2>&1 9>&- || { say "$name: start failed"; exit 1; }
  RUN_LABEL=builds-$name-$md5 $NOPX $PY lab/vec/srvonly.py pg "$(head -1 $AB/data-18/postmaster.pid)" >> "$L" 2>&1 || say "$name: run failed"
  say "$name ran"; lab/vec/pg.sh stop >> "$L" 2>&1
done
say "builds done"
