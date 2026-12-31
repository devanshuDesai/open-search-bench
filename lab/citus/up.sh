#!/bin/bash
# One Citus coordinator (port 6000) and four workers (6001 to 6004), each a container with 1 CPU thread and 2 GB, in a pod whose only network is its loopback.
H=$(cd "$(dirname "$0")" && pwd)
p() { podman --root $H/storage --runroot $H/run "$@"; }
p pod create --name citus --network none --shm-size 2g >/dev/null
for i in 0 1 2 3 4; do
  p run -d --pod citus --name n$i --cpus 1 --memory 2g -e POSTGRES_HOST_AUTH_METHOD=trust -e PGPORT=600$i -v $H:/work:ro,z localhost/citus-calipers \
    postgres -c port=600$i -c shared_preload_libraries=citus,pg_stat_statements,pg_calipers -c shared_buffers=512MB -c maintenance_work_mem=512MB -c max_connections=200 -c wal_level=logical >/dev/null || exit 1
done
for i in 0 1 2 3 4; do
  ok=0; for t in $(seq 30); do timeout 5 podman --root $H/storage --runroot $H/run exec n$i psql -U postgres -h 127.0.0.1 -p 600$i -qtAc 'select 1' >/dev/null 2>&1 && ok=1 && break; sleep 1; done
  [ $ok = 1 ] || { echo "n$i is not up"; p logs --tail 5 n$i; exit 1; }
  p exec n$i psql -U postgres -p 600$i -qc 'CREATE EXTENSION IF NOT EXISTS citus' -c 'CREATE EXTENSION IF NOT EXISTS vector' -c 'CREATE EXTENSION IF NOT EXISTS pg_calipers'
done
p exec n0 psql -U postgres -p 6000 -qtA -c "SELECT citus_set_coordinator_host('127.0.0.1', 6000)" -c "SELECT count(citus_add_node('127.0.0.1', 6000 + i)) FROM generate_series(1, 4) i" -c 'SELECT * FROM citus_get_active_worker_nodes()' -c 'SELECT citus_version()'
