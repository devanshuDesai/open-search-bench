#!/bin/bash
# What runs on a machine, as root (`sudo /lab/cloud/node.sh STEP ...`). Every step can run again.
#
#   setup ROLE            db (stage a, c: Postgres, all engines, Qdrant) | cluster (stage b) | spare | sub (stage d) | lg (load generator) | all (smoke)
#   initdb UNIT           a data directory for main (pgvector 0.8.7) or v1 (pgvector 1.0.0)
#   serve UNIT MODE       starts main, v1 or qdrant alone in a systemd service; MODE full, or 16G (a cgroup limit with the page cache in it)
#   unserve               stops them
#   stats UNIT            one JSON object: CPU seconds, memory, bytes written, of the service's cgroup
#   patroni START|STOP    stage b (node name and peers from /lab/hosts)
#   calipers DEB            installs another pg_calipers package (stage b's update)
#   versions              one JSON object
# With LAB_LOCAL=1 (parts b to d of the smoke stage) serve, unserve and stats use pg_ctl and /proc in place of systemd and cgroups.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
set -a; . "$HERE/config.env"; set +a
NV=${LAB_NVME:-$LAB/nvme}
PGBIN=${PGBIN:-/usr/lib/postgresql/$PGMAJOR/bin}
PGUSER_OS=${PGUSER_OS:-postgres}
LOCAL=${LAB_LOCAL:-}
RAM_MB=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)
CPUS=$(nproc)
case $(uname -m) in x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; *) echo "unknown machine $(uname -m)" >&2; exit 1 ;; esac
export DEBIAN_FRONTEND=noninteractive

say() { echo "$(date -u +%T) $*" >&2; }
aspg() { if [ "$(id -u)" = 0 ]; then runuser -u "$PGUSER_OS" -- "$@"; else "$@"; fi; }
get() {  # get URL SHA256 FILE: a download that must have the pinned checksum
  if [ -f "$3" ] && echo "$2  $3" | sha256sum -c --quiet 2>/dev/null; then return 0; fi
  curl -fsSL --retry 8 --retry-delay 3 -o "$3.part" "$1"
  echo "$2  $3.part" | sha256sum -c --quiet || { echo "$1: wrong checksum" >&2; return 1; }
  mv "$3.part" "$3"
}
sha_of() { local v="$1_$ARCH"; echo "${!v}"; }
checkout() {  # checkout URL COMMIT DIR
  [ -d "$3/.git" ] || { git init -q "$3"; git -C "$3" remote add origin "$1"; }
  git -C "$3" fetch -q --depth 1 origin "$2"
  git -C "$3" checkout -q --force FETCH_HEAD
}

# ---------------------------------------------------------------- the machine
disk() {  # the NVMe drives of the instance (blank after each stop), as one file system
  mkdir -p "$NV"
  [ -z "$LOCAL" ] || return 0   # (the nodes of a local cluster share one drive that is mounted already: a second mount on $NV would hide all of them)
  if ! mountpoint -q "$NV"; then
    local d; d=$(lsblk -dpno NAME,MODEL | awk '/Instance Storage/{print $1}')
    if [ -z "$d" ]; then say "no instance storage: $NV is on the root disk"
    else
      set -- $d
      if [ $# -gt 1 ]; then
        apt-get install -y -q mdadm >/dev/null
        [ -e /dev/md0 ] || mdadm --create /dev/md0 --run --level=0 --raid-devices=$# "$@"
        d=/dev/md0
      fi
      # (never format a drive that has a file system)
      blkid "$d" >/dev/null || mkfs.ext4 -q -m 0 "$d"
      mount -o noatime "$d" "$NV"
    fi
  fi
  chmod 755 "$LAB" "$NV"
}

kernel() {
  cat > /etc/sysctl.d/90-lab.conf <<E
vm.swappiness = 1
vm.dirty_background_bytes = 67108864
vm.dirty_bytes = 1073741824
vm.max_map_count = 1048576
net.core.somaxconn = 4096
E
  sysctl -q --system
  # (logind deletes the semaphores of a user when the last login ends: the stage runs as that user, and run.sh logs in and out)
  mkdir -p /etc/systemd/logind.conf.d; printf '[Login]\nRemoveIPC=no\n' > /etc/systemd/logind.conf.d/lab.conf; systemctl restart systemd-logind 2>/dev/null || true
  # nothing else may use the CPU or the disk during a measurement
  systemctl disable -q --now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer man-db.timer 2>/dev/null || true
}

base() {
  apt-get update -q >/dev/null
  apt-get install -y -q build-essential git curl ca-certificates pkg-config python3 python3-venv rsync nftables chrony >/dev/null
}

postgres() {
  if ! [ -x "$PGBIN/postgres" ]; then
    apt-get install -y -q postgresql-common >/dev/null
    /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y >/dev/null
    mkdir -p /etc/postgresql-common/createcluster.d; echo "create_main_cluster = false" > /etc/postgresql-common/createcluster.d/lab.conf
    apt-get install -y -q "postgresql-$PGMAJOR" "postgresql-server-dev-$PGMAJOR" libpq-dev >/dev/null
  fi
  # (the package's own server would hold port 5432 on 127.0.0.1, and ours could then not listen on any IPv4 address)
  [ ! -d "/etc/postgresql/$PGMAJOR/main" ] || pg_dropcluster --stop "$PGMAJOR" main
  mkdir -p "$NV"; [ -d "$NV/pg" ] || install -d -o postgres -g postgres -m 700 "$NV/pg"
}

calipers() {  # [DEB]: the pinned release, or the package given
  local f=${1:-}
  if [ -z "$f" ]; then f=/lab/dl/postgresql-$PGMAJOR-pg-calipers_${CALIPERS_VERSION}_$ARCH.deb; mkdir -p /lab/dl; get "$CALIPERS_URL/$(basename "$f")" "$(sha_of CALIPERS_SHA256)" "$f"; fi
  dpkg -i "$f" >/dev/null
}

pgvector() {
  local cfg=/usr/lib/postgresql/$PGMAJOR/bin/pg_config
  mkdir -p /lab/src
  checkout https://github.com/pgvector/pgvector.git "$PGVECTOR_COMMIT" /lab/src/pgvector
  make -s -C /lab/src/pgvector PG_CONFIG=$cfg -j"$CPUS" >/dev/null; make -s -C /lab/src/pgvector PG_CONFIG=$cfg install >/dev/null
  # 1.0.0 beside it, in a tree of its own: the v1 cluster's extension_control_path and dynamic_library_path name it
  checkout https://github.com/pgvector/pgvector.git "$PGVECTOR1_COMMIT" /lab/src/pgvector1
  make -s -C /lab/src/pgvector1 PG_CONFIG=$cfg -j"$CPUS" >/dev/null; make -s -C /lab/src/pgvector1 PG_CONFIG=$cfg DESTDIR=/opt/pgvector1 install >/dev/null
}

competitors() {
  mkdir -p /lab/dl /lab/src
  local v=postgresql-$PGMAJOR-vchord_$VCHORD_VERSION-1_$ARCH.deb
  get "https://github.com/tensorchord/VectorChord/releases/download/$VCHORD_VERSION/$v" "$(sha_of VCHORD_SHA256)" "/lab/dl/$v"
  # (its package asks for the package of pgvector, which is built from source here)
  dpkg -i --force-depends "/lab/dl/$v" >/dev/null
  apt-get install -y -q meson ninja-build >/dev/null
  checkout https://github.com/timescale/pg_vectorsearch.git "$PRISM_COMMIT" /lab/src/prism
  (cd /lab/src/prism; export PATH=/usr/lib/postgresql/$PGMAJOR/bin:$PATH; [ -d b ] || meson setup b --buildtype=release -Dnative=true >/dev/null; meson install -C b >/dev/null)
  # Qdrant's Docker image, without Docker: its binary with the image's own C library. (The x86 file of its GitHub release needs glibc 2.43)
  if ! [ -x /lab/qdrant/run ]; then
    rm -rf /lab/qdrant; mkdir -p /lab/qdrant; python3 -I "$HERE/image.py" "qdrant/qdrant@$QDRANT_IMAGE" "$ARCH" /lab/qdrant/root
    local ld=ld-linux-x86-64.so.2 l=x86_64-linux-gnu; [ $ARCH = arm64 ] && ld=ld-linux-aarch64.so.1 l=aarch64-linux-gnu
    printf '#!/bin/sh\nexec /lab/qdrant/root/usr/lib/%s/%s --library-path /lab/qdrant/root/usr/lib/%s /lab/qdrant/root/qdrant/qdrant "$@"\n' $l $ld $l > /lab/qdrant/run
    chmod 755 /lab/qdrant/run; /lab/qdrant/run --version | grep -qF "$QDRANT_VERSION"
  fi
}

ha() {  # etcd and Patroni
  local e=etcd-v$ETCD_VERSION-linux-$ARCH
  mkdir -p /lab/dl; get "https://github.com/etcd-io/etcd/releases/download/v$ETCD_VERSION/$e.tar.gz" "$(sha_of ETCD_SHA256)" "/lab/dl/$e.tar.gz"
  tar -xzf "/lab/dl/$e.tar.gz" -C /lab/dl; install -m 755 "/lab/dl/$e/etcd" "/lab/dl/$e/etcdctl" /usr/local/bin/
  [ -x /lab/patroni/bin/patroni ] || { python3 -m venv /lab/patroni; /lab/patroni/bin/pip install -q "patroni[etcd3]==$PATRONI_VERSION" "psycopg[binary]==3.3.9"; }
}

python() {
  [ -x "$LAB/venv/bin/python" ] || python3 -m venv "$LAB/venv"
  # shellcheck disable=SC2086
  "$LAB/venv/bin/pip" install -q $PY_PACKAGES
}

loadgen() { cc -O2 -Wall -o "$HERE/loadgen" "$HERE/loadgen.c" -I"$("$PGBIN/pg_config" --includedir)" -L"$("$PGBIN/pg_config" --libdir)" -lpq -lpthread -lm; }

setup() {
  local role=${1:?role}; mkdir -p "$LAB"/{data,results,log}
  say "setup $role: machine"; base; disk; kernel
  say "postgres"; postgres
  case $role in
    db|all) say "extensions and engines"; pgvector; calipers; competitors ;;
    cluster|spare|sub) say "extensions"; pgvector; calipers ;;
  esac
  case $role in cluster|all) say "etcd, patroni"; ha ;; esac
  say "python, loadgen"; python; loadgen
  chown -R "${SUDO_USER:-root}" "$LAB"/{data,results,log,cloud}
  say "setup $role: done"
}

# ---------------------------------------------------------------- servers
dir_of() { echo "$NV/pg/$1"; }
conf() {  # the settings of a mode: the same for every engine in the cluster
  local unit=$1 mode=$2 sb mwm cache
  if [ -n "$LOCAL" ]; then sb=${LOCAL_SB:-256MB}; mwm=${LOCAL_MWM:-512MB}; cache=2GB
  elif [ "$mode" = full ]; then sb=$((RAM_MB * 40 / 100))MB; mwm=$((RAM_MB * 40 / 100))MB; cache=$((RAM_MB * 75 / 100))MB
  else sb=$((${mode%G} * 256))MB; mwm=$((${mode%G} * 128))MB; cache=$((${mode%G} * 768))MB; fi
  cat <<E
listen_addresses = '${LISTEN:-*}'
port = $([ "$unit" = v1 ] && echo "${PORT_V1:-5433}" || echo "${PORT_MAIN:-5432}")
unix_socket_directories = ''
max_connections = 300
shared_buffers = $sb
huge_pages = $([ "$mode" = full ] && echo try || echo off)
effective_cache_size = $cache
maintenance_work_mem = $mwm
autovacuum_work_mem = 1GB
work_mem = 64MB
max_worker_processes = $((CPUS * 2 + 16))
max_parallel_workers = $CPUS
max_parallel_maintenance_workers = $((CPUS - 1))
max_parallel_workers_per_gather = 0
wal_level = replica
fsync = on
synchronous_commit = on
full_page_writes = on
max_wal_size = ${LOCAL_WAL:-64GB}
checkpoint_timeout = 15min
random_page_cost = 1.1
jit = off
log_line_prefix = '%m [%p] %b '
shared_preload_libraries = '$([ "$unit" = v1 ] || echo "${PRELOAD:-pg_calipers,vchord}")'
E
  # a tree of extensions beside the server's own (make install DESTDIR=...): v1's pgvector 1.0.0
  local root=${MAIN_ROOT:-}; [ "$unit" = v1 ] && root=${V1_ROOT:-/opt/pgvector1}
  if [ -n "$root" ]; then
    echo "extension_control_path = '$root$("$PGBIN/pg_config" --sharedir):\$system'"
    echo "dynamic_library_path = '$root$("$PGBIN/pg_config" --pkglibdir):\$libdir'"
  fi
}
hba() {  # the machines of this stage, by address: no other machine may connect (and the security group lets none in)
  echo "host all all 127.0.0.1/32 trust"; echo "host replication all 127.0.0.1/32 trust"
  [ ! -f "$LAB/hosts" ] || while read -r _ ip _; do echo "host all all $ip/32 trust"; echo "host replication all $ip/32 trust"; done < "$LAB/hosts"
}
initdb() {
  local d; d=$(dir_of "$1")
  [ -f "$d/PG_VERSION" ] || aspg "$PGBIN/initdb" -D "$d" -U bench -A trust --data-checksums -E UTF8 --locale=C >/dev/null
  grep -q lab.conf "$d/postgresql.conf" || echo "include = 'lab.conf'" >> "$d/postgresql.conf"
  hba > "$d/pg_hba.conf"
}

unserve() {
  if [ -n "$LOCAL" ]; then
    for u in main v1; do if [ -f "$(dir_of $u)/postmaster.pid" ]; then aspg "$PGBIN/pg_ctl" -D "$(dir_of $u)" -m fast -w stop >/dev/null || true; fi; done
    if [ -f "$NV/qdrant.pid" ]; then kill "$(cat "$NV/qdrant.pid")" 2>/dev/null || true; for _ in $(seq 100); do kill -0 "$(cat "$NV/qdrant.pid")" 2>/dev/null || break; sleep 0.1; done; rm -f "$NV/qdrant.pid"; fi
  else for u in main v1 qdrant; do systemctl stop "lab-$u" 2>/dev/null || true; systemctl reset-failed "lab-$u" 2>/dev/null || true; done; fi
}
serve() {
  local unit=$1 mode=${2:-full} d max=infinity
  unserve
  [ "$mode" = full ] || max=$mode
  if [ -z "$LOCAL" ]; then
    # huge pages for shared_buffers in full mode, as Postgres's manual advises. Not under the limit: a cgroup does not count them.
    if [ "$mode" = full ] && [ "$unit" != qdrant ]; then sysctl -q vm.nr_hugepages=$((RAM_MB * 43 / 100 / 2)) || true; else sysctl -q vm.nr_hugepages=0; fi
    # (the page cache of an earlier run belongs to no one: a limited server must read, and be charged for, its own)
    sync; echo 3 > /proc/sys/vm/drop_caches
  fi
  local lim=(-p MemoryAccounting=yes -p CPUAccounting=yes -p IOAccounting=yes -p "MemoryMax=$max" -p MemorySwapMax=0 -p LimitNOFILE=1048576 -p TimeoutStartSec=infinity -p TimeoutStopSec=600 -p OOMPolicy=continue)
  if [ "$unit" = qdrant ]; then
    local env=(RUN_MODE=production QDRANT__SERVICE__HOST="${LISTEN:-0.0.0.0}" QDRANT__SERVICE__HTTP_PORT=6333 QDRANT__SERVICE__GRPC_PORT="${QDRANT_GRPC:-6334}" QDRANT__STORAGE__STORAGE_PATH="$NV/qdrant" QDRANT__STORAGE__SNAPSHOTS_PATH="$NV/qdrant/snapshots" QDRANT__TELEMETRY_DISABLED=true)
    mkdir -p "$NV/qdrant"
    if [ -n "$LOCAL" ]; then (cd "$NV"; env "${env[@]}" QDRANT__SERVICE__HTTP_PORT="${QDRANT_HTTP:-6333}" setsid nohup "$QDRANT_BIN" --disable-telemetry > "$NV/qdrant.log" 2>&1 9>&- & echo $! > "$NV/qdrant.pid")
    else systemd-run -q --unit=lab-qdrant --collect "${lim[@]}" --working-directory=/lab/qdrant/root/qdrant $(printf -- '--setenv=%s ' "${env[@]}") /lab/qdrant/run --disable-telemetry; fi
    for _ in $(seq 600); do curl -sf "http://${LISTEN:-127.0.0.1}:${QDRANT_HTTP:-6333}/readyz" >/dev/null && return 0; sleep 1; done
    echo "qdrant did not start" >&2; return 1
  fi
  d=$(dir_of "$unit"); initdb "$unit"; conf "$unit" "$mode" > "$d/lab.conf"
  if [ -n "$LOCAL" ]; then aspg "$PGBIN/pg_ctl" -D "$d" -l "$d/server.log" -w -t 60 start >/dev/null 9>&-
  else
    systemd-run -q --unit="lab-$unit" --collect "${lim[@]}" --uid=postgres --gid=postgres -p Type=notify -p KillSignal=SIGINT -p KillMode=mixed \
      -p "StandardError=append:$LAB/log/$unit.log" "$PGBIN/postgres" -D "$d"
  fi
}

stats() {
  local unit=$1 cg=/sys/fs/cgroup/system.slice/lab-$1.service
  [ "$unit" != patroni ] || [ -n "$LOCAL" ] || [ -d "$cg" ] || { echo "patroni does not run" >&2; return 1; }
  if [ -d "$cg" ]; then
    local dev; dev=$(basename "$(findmnt -no SOURCE -T "$NV")")
    awk -v t="$(date +%s.%N)" -v cpus="$CPUS" -v dev="$dev" '
      FILENAME ~ /cpu.stat/ && $1=="usage_usec" {cpu=$2/1e6}
      FILENAME ~ /memory.stat/ {if ($1=="anon") anon=$2; if ($1=="shmem") sh=$2; if ($1=="file") file=$2}
      FILENAME ~ /memory.events/ && $1=="oom_kill" {oom=$2}
      FILENAME ~ /diskstats/ && $3==dev {w=$10*512; r=$6*512}
      END {printf "{\"t\":%s,\"cpu_s\":%.3f,\"cpus\":%d,\"anon_mb\":%.1f,\"shmem_mb\":%.1f,\"file_mb\":%.1f,\"oom_kills\":%d,\"disk_written\":%.0f,\"disk_read\":%.0f}\n", t, cpu, cpus, anon/1048576, sh/1048576, file/1048576, oom, w, r}' \
      "$cg/cpu.stat" "$cg/memory.stat" "$cg/memory.events" /proc/diskstats
  else
    local pid; if [ "$unit" = patroni ]; then pid=$(head -1 "$(dir_of "cluster-$LAB_NODE")/postmaster.pid"); elif [ "$unit" = qdrant ]; then pid=$(cat "$NV/qdrant.pid"); else pid=$(head -1 "$(dir_of "$unit")/postmaster.pid"); fi
    python3 -I - "$pid" "$CPUS" <<'E'
import os, sys, time
pm, cpus = sys.argv[1:]; hz = os.sysconf("SC_CLK_TCK"); cpu = anon = sh = w = r = 0
for p in [d for d in os.listdir("/proc") if d.isdigit()]:
    try:
        s = open(f"/proc/{p}/stat").read(); v = s[s.rfind(")") + 2:].split()
        if p != pm and v[1] != pm: continue
        cpu += (int(v[11]) + int(v[12]) + (int(v[13]) + int(v[14]) if p == pm else 0)) / hz
        st = dict(l.split(":", 1) for l in open(f"/proc/{p}/status")); anon += int(st["RssAnon"].split()[0]) / 1024; sh = max(sh, int(st["RssShmem"].split()[0]) / 1024)
        io = dict(l.split(": ") for l in open(f"/proc/{p}/io")); w += int(io["write_bytes"]); r += int(io["read_bytes"])
    except (OSError, ValueError, KeyError): pass
print('{"t":%f,"cpu_s":%.3f,"cpus":%s,"anon_mb":%.1f,"shmem_mb":%.1f,"file_mb":-1,"oom_kills":0,"disk_written":%d,"disk_read":%d}' % (time.time(), cpu, cpus, anon, sh, w, r))
E
  fi
}

# ---------------------------------------------------------------- stage b: etcd and Patroni on three nodes
patroni() {  # START | STOP | RESTART (Patroni itself, for a node whose disk was replaced or whose library was)
  local what=$1 me=${LAB_NODE:-} ip cluster="" hosts="" dcs=${ETCD_PORT:-2379} yml
  [ -n "$me" ] || me=$(awk -v ips=" $(hostname -I) " 'index(ips, " "$2" "){print $1; exit}' "$LAB/hosts")
  if [ "$what" = STOP ]; then
    if [ -n "$LOCAL" ]; then pkill -TERM -f "$LAB/patroni-$me.yml" || true; else systemctl stop lab-patroni lab-etcd 2>/dev/null || true; fi
    return
  fi
  ip=$(awk -v n="$me" '$1==n{print $2}' "$LAB/hosts"); yml=$LAB/patroni-$me.yml
  while read -r n a _; do case $n in pg*) cluster+="${cluster:+,}$n=http://$a:2380"; hosts+="${hosts:+,}$a:$dcs" ;; esac; done < "$LAB/hosts"
  [ -d "$NV/pg" ] || install -d -o "$PGUSER_OS" -g "$PGUSER_OS" -m 700 "$NV/pg"
  patroni_yaml "$me" "$ip" "${LOCAL_ETCD:-$hosts}" > "$yml"; chown "$PGUSER_OS" "$yml"; chmod 600 "$yml"
  if [ -n "$LOCAL" ]; then
    pgrep -f "$LAB/patroni-$me.yml" >/dev/null || (cd /; exec 9>&-; setsid nohup runuser -u "$PGUSER_OS" -- "$PATRONI_BIN" "$yml" > "$LAB/patroni-$me.log" 2>&1 < /dev/null &)
    return
  fi
  # etcd's data stays on the root disk (EBS), so the member comes back after a stop that wipes the NVMe drive
  mkdir -p /var/lib/lab-etcd
  systemctl is-active -q lab-etcd || systemd-run -q --unit=lab-etcd --collect -p Restart=always /usr/local/bin/etcd --name "$me" --data-dir /var/lib/lab-etcd \
    --listen-client-urls "http://$ip:2379,http://127.0.0.1:2379" --advertise-client-urls "http://$ip:2379" --listen-peer-urls "http://$ip:2380" \
    --initial-advertise-peer-urls "http://$ip:2380" --initial-cluster "$cluster" --initial-cluster-state new --log-level warn
  [ "$what" != RESTART ] || systemctl stop lab-patroni 2>/dev/null || true
  systemctl is-active -q lab-patroni || systemd-run -q --unit=lab-patroni --collect -p Restart=always -p KillMode=mixed -p OOMPolicy=continue -p LimitNOFILE=1048576 -p MemoryAccounting=yes \
    --uid=postgres --gid=postgres -p "StandardError=append:$LAB/log/patroni.log" -p "StandardOutput=append:$LAB/log/patroni.log" /lab/patroni/bin/patroni "$yml"
}
patroni_yaml() {  # NAME ADDRESS ETCD_HOSTS
  cat <<E
scope: lab
name: $1
restapi: {listen: "$2:${PATRONI_PORT:-8008}", connect_address: "$2:${PATRONI_PORT:-8008}"}
etcd3: {hosts: "$3"}
bootstrap:
  dcs:
    ttl: 20                     # the least Patroni accepts: a lost primary keeps the key this long
    loop_wait: 2
    retry_timeout: 5
    maximum_lag_on_failover: 1048576
    primary_start_timeout: 0    # a crashed primary fails over at once, and does not recover in place first
    synchronous_mode: true
    synchronous_mode_strict: true   # no standby in step: no commit is acknowledged (a lost machine takes its only copy with it)
    synchronous_node_count: 1
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        wal_level: replica
        hot_standby: 'on'
        hot_standby_feedback: 'on'
        wal_log_hints: 'on'
        max_wal_senders: 12
        max_replication_slots: 12
        wal_keep_size: ${B_WAL_KEEP:-32GB}
        max_wal_size: ${B_WAL_SIZE:-32GB}
        checkpoint_timeout: 15min
        max_worker_processes: 48
        max_connections: 300
  initdb: [data-checksums, {encoding: UTF8}, {locale: C}]
postgresql:
  listen: "$2:${PG_PORT:-5432}"
  connect_address: "$2:${PG_PORT:-5432}"
  data_dir: $(dir_of cluster-"$1")
  bin_dir: $PGBIN
  pgpass: $NV/pg/pgpass-$1
  remove_data_directory_on_diverged_timelines: true
  remove_data_directory_on_rewind_failure: true
  create_replica_methods: [basebackup]
  basebackup: {checkpoint: fast, max-rate: 1000M}
  authentication:
    superuser: {username: bench, password: bench}
    replication: {username: bench, password: bench}
    rewind: {username: bench, password: bench}
  parameters:
    unix_socket_directories: ''
    shared_buffers: ${B_SB:-$((RAM_MB / 4))MB}
    effective_cache_size: $((RAM_MB * 3 / 4))MB
    maintenance_work_mem: ${B_MWM:-$((RAM_MB / 8 > 8192 ? 8192 : RAM_MB / 8))MB}
    autovacuum_work_mem: ${B_AVWM:-$((RAM_MB / 32 > 1024 ? 1024 : RAM_MB / 32))MB}
    max_parallel_workers: $CPUS
    max_parallel_maintenance_workers: $((CPUS / 2))
    max_parallel_workers_per_gather: 0
    random_page_cost: 1.1
    jit: 'off'
    autovacuum_naptime: 10s
    autovacuum_vacuum_cost_limit: 2000
    log_autovacuum_min_duration: 0
    log_line_prefix: '%m [%p] %b '
    logging_collector: 'on'
    log_directory: log
    log_filename: postgresql.log
    shared_preload_libraries: pg_calipers
    calipers.preload: 'on'
    calipers.rebuild_wait: 30s    # the README's advice for standbys that serve many queries
  pg_hba:
$(hba | sed 's/^/  - /')
E
}

versions() {
  python3 -I - "$PGBIN" "$LAB" <<'E'
import glob, hashlib, json, os, platform, subprocess, sys
b, lab = sys.argv[1:]; lib = subprocess.run([b + "/pg_config", "--pkglibdir"], capture_output=True, text=True).stdout.strip()
cpu = next((l.split(":")[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")), "")
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()[:16]
print(json.dumps({"machine": platform.machine(), "cpu": cpu, "cpus": os.cpu_count(), "memory_mb": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") >> 20, "kernel": platform.release(),
  "postgres": subprocess.run([b + "/postgres", "--version"], capture_output=True, text=True).stdout.strip(),
  "libraries": {n: sha(p) for n in ("pg_calipers", "vector", "vchord", "pg_vectorsearch") for p in glob.glob(f"{lib}/{n}.so")}}))
E
}

cmd=${1:?step}; shift
case $cmd in setup|initdb|serve|unserve|stats|patroni|calipers|versions|disk|kernel|loadgen|python|patroni_yaml|hba) "$cmd" "$@" ;; *) echo "unknown step $cmd" >&2; exit 2 ;; esac
