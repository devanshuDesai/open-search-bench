#!/bin/bash
# The machines of the test as virtual machines on one Linux computer (made for Fedora), with the verbs of aws.sh. No root, no cost.
#
#   vm.sh fit                     looks at this computer, says what fits and what is wrong, and writes vm.env; makes no machine
#   vm.sh plan STAGE              what a stage would use
#   vm.sh up STAGE                makes its machines (smoke, a, b, c, c4). Refuses if memory or disk do not allow it
#   vm.sh status | list           the machines | everything of this test that exists on this computer
#   vm.sh push|pull [STAGE], ssh STAGE NAME [CMD]     as aws.sh
#   vm.sh stop STAGE NAME         kills the machine as a power cut does, and gives it a blank data drive (as AWS does on a stop)
#   vm.sh start STAGE NAME        starts it again
#   vm.sh cut|heal STAGE NAME     takes its network cable out | puts it back
#   vm.sh down [--image]          ends every machine, removes what `up` made, lists what is left. --image: the Ubuntu image too
#
# How it works. One process holds a network namespace of your user. In it are a bridge, one tap device a machine, and a user-mode uplink
# (slirp4netns) to the internet. qemu runs in it with KVM. So nothing of this is on the computer's own network, no port listens on it,
# and the kernel takes it all away when the namespace ends. ssh enters the namespace first.
# A drive is a file opened with cache=none: what a machine has not flushed is lost when its qemu is killed.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
export LAB_EXTRA=${LAB_EXTRA:-$HERE/vm.env}; [ -f "$LAB_EXTRA" ] || LAB_EXTRA=""
. "$HERE/config.env"; . "$HERE/reach.sh"
STAGES="smoke a b c c4"
ST=$HERE/.state-vm; mkdir -p "$ST"; chmod 700 "$ST"
VM_DIR=${VM_DIR:-$HOME/.local/share/calipers-lab}      # the image and the drives
VM_ACCEL=${VM_ACCEL:-kvm}                            # tcg: emulated, about 20 times slower; for a test of this script only
VM_CPU=${VM_CPU:-host}
NET=10.77.0
IMAGE=$VM_DIR/$(basename "$VM_IMAGE_URL")
SSH=("$ST/ssh"); RSH=$ST/ssh

# ---------------------------------------------------------------- processes of ours: "pid start-time", so that a reused pid is never taken for ours
born() { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20; }
note() { echo "$2 $(born "$2")" > "$1"; }
alive() { local p t; [ -f "$1" ] && read -r p t < "$1" && [ -n "$t" ] && [ "$(born "$p")" = "$t" ]; }
end() { local p; alive "$1" || return 0; read -r p _ < "$1"; kill "-${2:-KILL}" "$p" 2>/dev/null || true; for _ in $(seq 100); do alive "$1" || return 0; sleep 0.1; done; return 1; }
ns() { nsenter -t "$(cut -d' ' -f1 "$ST/net")" -U -n --preserve-credentials -- "$@"; }

# ---------------------------------------------------------------- sizes. A machine is name:TYPE:zone:root-disk-GB; TYPE is 8c20g200d: 8 threads, 20 GB of memory, a 200 GB data drive
part() { echo "$1" | sed -E "s/^([0-9]+)c([0-9.]+)g([0-9]+)d$/\\$2/"; }
sum() { local s=0 x t d; for x in $(machines "$1"); do IFS=: read -r _ t _ d <<< "$x"; case $2 in c) s="$s + $(part "$t" 1)" ;; g) s="$s + $(part "$t" 2)" ;; d) s="$s + $(part "$t" 3) + $d" ;; esac; done; awk "BEGIN{print $s}"; }
gb() { awk -v k="$1" '$1==k":"{printf "%.1f", $2/1048576}' /proc/meminfo; }
free_gb() { mkdir -p "$VM_DIR"; df --output=avail -BG "$VM_DIR" | tail -1 | tr -d ' G'; }
ge() { awk "BEGIN{exit !($1 >= $2)}"; }
plan() {
  local x n t z d; case " $STAGES " in *" $1 "*) ;; *) die "stage $1 is not for virtual machines (stages: $STAGES)" ;; esac
  for x in $(machines "$1"); do echo "$x" | grep -qE '^[a-z0-9]+:[0-9]+c[0-9.]+g[0-9]+d:[1-9]:[0-9]+$' || die "'$x' is not name:THREADScMEMORYgDRIVEd:zone:GB. Are these the settings for AWS? LAB_EXTRA=vm.env"; done
  echo "stage $1 on this computer:"
  for x in $(machines "$1"); do IFS=: read -r n t z d <<< "$x"; echo "  $n: $(part "$t" 1) threads, $(part "$t" 2) GB of memory, $(part "$t" 3) GB data drive, $d GB system drive, zone $z"; done
  echo "  together $(sum "$1" g) GB of memory ($(gb MemAvailable) GB are free now), at most $(sum "$1" d) GB of disk ($(free_gb) GB are free). Drives take space only as they fill"
}

# ---------------------------------------------------------------- what is needed
need() {  # COMMAND PACKAGE ...: names what is missing, and the command that installs it
  local miss=""; while [ $# -gt 0 ]; do command -v "$1" >/dev/null || miss="$miss $2"; shift 2; done
  [ -z "$miss" ] || { echo "missing. Install with:  sudo dnf install$miss" >&2; return 1; }
}
iso() { if command -v xorriso >/dev/null; then xorriso -as mkisofs "$@"; else genisoimage "$@"; fi; }   # (Fedora's desktop has the second)
tools() { local x=xorriso; ! command -v genisoimage >/dev/null || x=genisoimage; need qemu-system-x86_64 qemu-system-x86-core qemu-img qemu-img slirp4netns slirp4netns "$x" xorriso nft nftables ip iproute rsync rsync ssh openssh-clients curl curl nsenter util-linux python3 python3; }

# ---------------------------------------------------------------- fit: what this computer can do. It changes nothing but vm.env
fit() {
  local bad=0 total free cores threads fs dev rot x gov epp size
  no() { echo "  NOT READY  $*"; bad=1; }; ok() { echo "  ok         $*"; }; hint() { echo "  look       $*"; }
  echo "This computer"
  total=$(gb MemTotal); free=$(gb MemAvailable); threads=$(nproc); cores=$(lscpu -p=CORE | grep -v '^#' | sort -un | wc -l)
  echo "  $(sed -n 's/^model name[^:]*: //p' /proc/cpuinfo | head -1): $cores cores, $threads threads, $(grep -qw avx512f /proc/cpuinfo && echo "with AVX-512" || echo "no AVX-512"); $total GB of memory"
  tools && ok "all programs are installed" || bad=1
  if [ -w /dev/kvm ]; then ok "/dev/kvm: virtual machines run at full speed"
  elif [ -e /dev/kvm ]; then no "/dev/kvm is there, but $(id -un) may not use it:  sudo usermod -aG kvm $(id -un)  and log in again"
  else no "no /dev/kvm. Turn on SVM (AMD) or VT-x (Intel) in the firmware setup"; fi
  if unshare --user --map-root-user --net true 2>/dev/null; then ok "network namespaces of a user are allowed"; else no "this user cannot make a network namespace (sysctl user.max_user_namespaces)"; fi
  if [ -w /dev/vhost-net ]; then ok "/dev/vhost-net: fast network between the machines"; else hint "/dev/vhost-net cannot be used: the network between the machines is slower"; fi
  gov=$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo unknown); epp=$(cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference 2>/dev/null || true)
  case "$gov $epp" in performance*|*" performance") ok "CPU: governor $gov${epp:+, preference $epp}" ;;
    *) hint "CPU: governor $gov${epp:+, preference $epp}. For stage a choose the power mode Performance in Settings, Power (or: powerprofilesctl set performance)" ;; esac
  echo "  memory: $free GB free of $total. The largest programs now:$(ps -eo rss=,comm= | awk '{r[$2] += $1} END {for (c in r) printf "%d %s\n", r[c] / 1024, c}' | sort -rn | head -3 | awk '{printf " %s %.1f GB;", $2, $1 / 1024}')"
  mkdir -p "$VM_DIR"; fs=$(findmnt -no FSTYPE -T "$VM_DIR" | tail -1); dev=$(findmnt -no SOURCE -T "$VM_DIR" | tail -1 | sed 's/\[.*//'); rot=$(lsblk -dno ROTA "$dev" 2>/dev/null | tr -d ' ' || true)
  case $rot in 0) ok "$VM_DIR is on an SSD ($dev, $fs)" ;; 1) no "$VM_DIR is on a hard disk ($dev): set VM_DIR to a directory on an SSD" ;; *) hint "cannot tell what drive $VM_DIR is on ($dev, $fs)" ;; esac
  if [ "$fs" = btrfs ]; then
    chattr +C "$VM_DIR" 2>/dev/null || true
    if lsattr -d "$VM_DIR" | cut -d' ' -f1 | grep -q C; then ok "btrfs: copy-on-write is off for new files in $VM_DIR. With it each small write of a database goes to a new place, with a checksum: slower and slower"
    else no "btrfs, and copy-on-write could not be turned off for $VM_DIR"; fi
  fi
  if systemctl is-active --quiet systemd-oomd 2>/dev/null; then hint "systemd-oomd is active: when memory runs short it can end a virtual machine, which looks like a lost one. Keep other programs small, or stop it for the run (README)"; fi
  if command -v systemd-inhibit >/dev/null; then ok "systemd-inhibit: 'up' keeps this computer awake until 'down'"; else hint "no systemd-inhibit: turn automatic suspend off"; fi

  size=0; for x in 16 32 64; do ge "$total" "$x * 0.86" && size=$x; done
  [ $size -gt 0 ] || { echo "  $total GB of memory are too few: 16 GB is the least"; exit 1; }
  sizes $size "$cores" "$threads" > "$HERE/vm.env.new"
  if [ -f "$HERE/vm.env" ] && ! cmp -s "$HERE/vm.env" "$HERE/vm.env.new"; then mv "$HERE/vm.env" "$HERE/vm.env.old"; echo "  (the vm.env that was there differs: it is now vm.env.old)"; fi
  mv "$HERE/vm.env.new" "$HERE/vm.env"; . "$HERE/vm.env"
  echo; echo "Sizes for $size GB, written to vm.env"
  for x in a b c c4; do
    if [ -z "$(var "MACHINES_$x")" ]; then echo "  stage $x: does not fit"; continue; fi
    printf '  stage %-3s %2s threads, %5s GB of memory, at most %4s GB of disk: ' $x "$(sum $x c)" "$(sum $x g)" "$(sum $x d)"
    if ! ge "$free" "$(sum $x g) + 1.5"; then echo "NOT NOW: only $free GB of memory are free. Close programs (a browser first)"
    elif ! ge "$(free_gb) * ${VM_DISK_SHARE:-0.6}" "$(sum $x d)"; then echo "NOT NOW: it may take 60% of the free disk, $(free_gb) GB are free"; else echo "fits"; fi
  done
  echo "  Run one stage at a time.$([ -z "$(var MACHINES_c4)" ] || echo " (c4 is added to c: together $(awk "BEGIN{print $(sum c g) + $(sum c4 g)}") GB.)")"
  echo; downloads
  [ $bad = 0 ] || { echo; echo "Not ready: see the lines above"; exit 1; }
}
sizes() {  # GB CORES THREADS -> vm.env. Whole cores: both threads of a core go to the same machine
  local t=$(($3 / $2)) db lg; db=$(($2 * 2 / 3)); [ $db -gt 0 ] || db=1; lg=$(($2 - db)); [ $lg -gt 0 ] || lg=1
  cat <<E
# Written by 'vm.sh fit' for $1 GB of memory, $2 cores, $3 threads. Change it if you like; 'fit' writes it again.
# A machine is name:THREADScMEMORYgDATADRIVEd:zone:system drive in GB
LAB_SIZE=vm
VM_ZONE_RTT_MS=0.8          # a round trip between zones takes about this long on AWS; 0 turns it off
E
  case $1 in
  16) cat <<E
MACHINES_smoke="lg:$((db * t))c8g60d:1:30"
MACHINES_a="pgx:$((db * t))c8.5g60d:1:20 lg:$((lg * t))c3g1d:1:50"
MACHINES_b="pg1:${t}c2.5g40d:1:16 pg2:${t}c2.5g40d:2:16 pg3:${t}c2.5g40d:3:16 lg:${t}c2.5g1d:1:40"   # (no spare: the restore is not run)
MACHINES_c=""; MACHINES_c4=""
A_RUNS="cohere1m:full:3"
B_DATASET=cohere1m; B_ROWS=400000; B_WAL_SIZE=4GB; B_WAL_KEEP=4GB
B_EVENTS="switchover kill9 diskfull reindex update back"
E
  ;; 32) cat <<E
MACHINES_smoke="lg:$((db * t))c12g60d:1:30"
MACHINES_a="pgx:$((db * t))c20g200d:1:20 lg:$((lg * t))c4g1d:1:110"
MACHINES_b="pg1:${t}c5g50d:1:16 pg2:${t}c5g50d:2:16 pg3:${t}c5g50d:3:16 lg:$((lg * t))c5g1d:1:40 spare:${t}c3g40d:2:16"
MACHINES_c="big:$((lg * t))c8g60d:1:20 lg:$((lg * t))c4g1d:1:40"
MACHINES_c4="sh1:${t}c2.5g20d:1:16 sh2:${t}c2.5g20d:1:16 sh3:${t}c2.5g20d:1:16 sh4:${t}c2.5g20d:1:16"
# 2M rows: every index and the table are in memory. 10M rows: pg_calipers's index is in memory (7 GB), HNSW's (19.5 GB) is not
A_RUNS="cohere2m:full:3 cohere10m:full:1:calipers+calipers_sqrt+hnsw_16_64+vchord+prism+qdrant"
B_DATASET=cohere1m; B_ROWS=990000; B_WAL_SIZE=8GB; B_WAL_KEEP=8GB
E
  ;; 64) cat <<E
MACHINES_smoke="lg:$((db * t))c16g60d:1:30"
MACHINES_a="pgx:$((db * t))c40g300d:1:20 lg:$((lg * t))c8g1d:1:110"
MACHINES_b="pg1:${t}c11g80d:1:16 pg2:${t}c11g80d:2:16 pg3:${t}c11g80d:3:16 lg:$((lg * t))c8g1d:1:60 spare:${t}c4g60d:2:16"
MACHINES_c="big:$((lg * t))c16g60d:1:20 lg:$((lg * t))c6g1d:1:40"
MACHINES_c4="sh1:${t}c5g20d:1:16 sh2:${t}c5g20d:1:16 sh3:${t}c5g20d:1:16 sh4:${t}c5g20d:1:16"
A_RUNS="cohere5m:full:3 cohere10m:full:1:calipers+calipers_sqrt+hnsw_16_64+vchord+prism+qdrant"
B_DATASET=cohere2m; B_ROWS=1990000; B_WAL_SIZE=16GB; B_WAL_KEEP=16GB
E
  ;; esac
  cat <<E
A_BUILD_HOURS=14            # (10M rows: HNSW's graph does not fit in the build's memory, so its build is slow)
B_TENANTS=2000; B_WRITERS=4; B_WRITES_S=200; B_CONNECTIONS=16   # 200 row changes a second, not 500: a home SSD wears (README)
MACHINES_d=""               # (stage d needs a managed Postgres; the smoke stage tries its parts)
C_FILES=4                   # 4M rows: this tests that shards work. They share these cores, so it cannot show scaling
E
}
downloads() {
  echo "Downloads (once; a file is checked and kept on the drive of its machine until 'down')"
  python3 - "$HERE/data.etags" "$A_RUNS" "$B_DATASET" "${C_FILES:-0}" <<'P'
import sys
z = {l.split()[0]: int(l.split()[1]) for l in open(sys.argv[1]) if not l.startswith("#")}
of = lambda name, n, *more: sum(v for k, v in z.items() if k in more or k.startswith(name) and int(k.split("-")[1]) < n) / 1e9
sets = {f"cohere{m}m": lambda m=m: of("cohere_large_10m/shuffle_train-", m, "cohere_large_10m/test.parquet") for m in (1, 2, 5, 10)}
sets["openai1m"] = lambda: of("openai_large_5m/shuffle_train-", 2, "openai_large_5m/test.parquet")
runs = list(dict.fromkeys(r.split(":")[0] for r in sys.argv[2].split()))
rows = [("the Ubuntu image, once", 0.6), ("packages, for each machine", 0.5)]
big = max((sets[r]() for r in runs if r.startswith("cohere")), default=0)
rows += [(f"stage a, {' and '.join(runs)}" + (f" ({runs[0]} alone: {sets[runs[0]]():.1f} GB)" if len(runs) > 1 else ""), big + sum(sets[r]() for r in runs if not r.startswith("cohere"))), (f"stage b, {sys.argv[3]}", sets[sys.argv[3]]())]
if int(sys.argv[4]): rows.append(("stage c, on the load generator, the large machine and the shards", 3 * of("laion_large_100m/train-", int(sys.argv[4]))))
for n, g in rows: print(f"  {g:6.1f} GB  {n}" + (f"; {g * 8000 / 100 / 3600:.1f} h at 100 Mbit/s" if g > 2 else ""))
t = sum(g for _, g in rows) + 0.5 * 9
print(f"  {t:6.1f} GB  all stages with the packages of about 10 machines; {t * 8000 / 100 / 3600:.0f} h at 100 Mbit/s")
P
}

# ---------------------------------------------------------------- the network
net_up() {
  alive "$ST/net" && return 0
  setsid unshare --user --map-root-user --net sleep infinity 9>&- > /dev/null 2>&1 < /dev/null & note "$ST/net" $!
  for _ in $(seq 50); do ns true 2>/dev/null && break; sleep 0.1; done
  note "$ST/net" $!
  ns ip link set lo up; ns ip link add lab0 type bridge; ns ip addr add $NET.1/24 dev lab0; ns ip link set lab0 up
  # (--disable-host-loopback: the machines cannot reach servers on this computer's own loopback address)
  local lo=--disable-host-loopback; [ -z "${VM_HOST_LOOPBACK:-}" ] || lo=""
  # shellcheck disable=SC2086
  setsid slirp4netns --configure --mtu=65520 $lo "$(cut -d' ' -f1 "$ST/net")" up0 9>&- > "$ST/uplink.log" 2>&1 < /dev/null & note "$ST/uplink" $!
  ns sh -c 'echo 1 > /proc/sys/net/ipv4/ip_forward'
  if printf 'table ip lab {\n chain post {\n type nat hook postrouting priority srcnat\n ip saddr %s.0/24 oifname "up0" masquerade\n }\n}\n' "$NET" | ns nft -f -; then
    for _ in $(seq 50); do ns ip addr show up0 2>/dev/null | grep -q 'inet ' && return 0; sleep 0.1; done
  fi
  end "$ST/uplink" TERM; end "$ST/net"; die "the uplink did not start: $ST/uplink.log"
}
awake() {  # no suspend while the machines are up (a soak takes a day)
  alive "$ST/awake" && return 0; command -v systemd-inhibit >/dev/null || { echo "  no systemd-inhibit: turn automatic suspend off yourself"; return 0; }
  setsid systemd-inhibit --what=idle:sleep --who=calipers-lab --why="virtual machines of a long test (vm.sh down ends it)" --mode=block sleep infinity 9>&- > /dev/null 2>&1 < /dev/null & local p=$!; sleep 0.5; note "$ST/awake" $p
  alive "$ST/awake" || echo "  systemd-inhibit was refused: turn automatic suspend off yourself"
}
image() {  # Ubuntu's cloud image, by its pinned checksum
  mkdir -p "$VM_DIR"; chattr +C "$VM_DIR" 2>/dev/null || true   # (on btrfs: files made here from now on are written in place. Only an empty file can get this)
  if ! echo "$VM_IMAGE_SHA256  $IMAGE" | sha256sum -c --quiet 2>/dev/null; then
    echo "  fetching $(basename "$IMAGE") (0.6 GB)"; curl -fL --retry 5 -C - -o "$IMAGE.part" "$VM_IMAGE_URL"
    echo "$VM_IMAGE_SHA256  $IMAGE.part" | sha256sum -c --quiet || die "$IMAGE.part: wrong checksum. Remove it and try again"
    mv "$IMAGE.part" "$IMAGE"; chmod 444 "$IMAGE"
  fi
}

# ---------------------------------------------------------------- a machine: its directory has root.qcow2, data.raw, seed.iso, console.log, boot (the qemu command) and pid
dir() { local r; r=$(run_id); echo "${VM_DIR:?}/${r:?}/${1:?}"; }
blank() { rm -f "${1:?}/data.raw"; truncate -s "$2G" "${1:?}/data.raw"; }
make() {  # GROUP NAME TYPE ZONE DISK NUMBER THREADS
  local g=$1 n=$2 t=$3 k=$6 cpus=$7 d mac smp; d=$(dir "$g-$n"); mac=$(printf '52:54:00:77:00:%02x' "$k"); mkdir -p "$d"
  qemu-img create -q -f qcow2 -F qcow2 -b "$IMAGE" -o nocow=on "$d/root.qcow2" "$5G"; blank "$d" "$(part "$t" 3)"
  mkdir -p "$d/seed"
  { echo "#cloud-config"; echo "hostname: $n"; echo "ssh_authorized_keys: [\"$(cat "$ST/key.pub")\"]"; echo "ssh_pwauth: false"; echo "package_update: false"; [ -z "${VM_USER_DATA:-}" ] || cat "$VM_USER_DATA"; } > "$d/seed/user-data"
  echo "{instance-id: $(run_id)-$g-$n, local-hostname: $n}" > "$d/seed/meta-data"
  cat > "$d/seed/network-config" <<E
version: 2
ethernets: {lab: {match: {macaddress: "$mac"}, set-name: lab, addresses: [$NET.$k/24], routes: [{to: default, via: $NET.1}], nameservers: {addresses: [10.0.2.3]}}}
E
  iso -quiet -V cidata -J -r -o "$d/seed.iso" "$d/seed" 2>/dev/null
  smp=$(part "$t" 1); [ $((smp % 2)) = 1 ] || smp="$smp,cores=$((smp / 2)),threads=2"
  local vhost=off; [ -w /dev/vhost-net ] && vhost=on
  # The data drive says "Instance Storage", as the NVMe drive of an AWS machine does: node.sh finds it by that name
  printf '%q ' qemu-system-x86_64 -name "calipers-lab-$g-$n,debug-threads=on" -machine q35 -accel "$VM_ACCEL" -cpu "$VM_CPU" -smp "$smp" -m "$(awk "BEGIN{print int($(part "$t" 2) * 1024)}")" \
    -nodefaults -no-user-config -display none -serial "file:$d/console.log" -device virtio-rng-pci \
    -blockdev "driver=qcow2,node-name=root,discard=unmap,file.driver=file,file.filename=$d/root.qcow2,cache.direct=on,file.cache.direct=on" -device virtio-blk-pci,drive=root,bootindex=1 \
    -blockdev "driver=raw,node-name=data,discard=unmap,file.driver=file,file.filename=$d/data.raw,cache.direct=on,file.cache.direct=on" -device virtio-scsi-pci -device "scsi-hd,drive=data,vendor=LAB,product=Instance Storage" \
    -blockdev "driver=raw,node-name=seed,read-only=on,file.driver=file,file.filename=$d/seed.iso" -device virtio-blk-pci,drive=seed \
    -netdev "tap,id=net,ifname=t$k,script=no,downscript=no,vhost=$vhost" -device "virtio-net-pci,netdev=net,mac=$mac,romfile=" > "$d/boot"
  echo "$cpus" > "$d/cpus"
  echo "$n $g-$n $t $NET.$k $NET.$k z$4" >> "$ST/hosts.$g"
}
boot() {  # GROUP NAME
  local d k set=() pid i t; d=$(dir "$1-$2"); k=$(host "$1" "$2" 5); k=${k##*.}
  alive "$d/pid" && return 0
  ns ip link show "t$k" >/dev/null 2>&1 || ns ip tuntap add dev "t$k" mode tap
  ns ip link set "t$k" master lab0 up
  read -r -a set < "$d/cpus" || true
  local pin=(); [ ${#set[@]} = 0 ] || pin=(taskset -c "$(IFS=,; echo "${set[*]}")")
  local q; eval "q=($(cat "$d/boot"))"
  # (exec: the pid that is noted is qemu's own)
  (exec setsid nsenter -t "$(cut -d' ' -f1 "$ST/net")" -U -n --preserve-credentials -- "${pin[@]}" "${q[@]}" 9>&- >> "$d/qemu.log" 2>&1 < /dev/null) & pid=$!; sleep 1; note "$d/pid" $pid
  alive "$d/pid" || { tail -5 "$d/qemu.log" >&2; die "$2: qemu ended"; }
  # each virtual processor on a thread of its own, so that two threads of a core are two threads of a core in the machine too
  if [ ${#set[@]} -gt 0 ]; then
    for t in "/proc/$pid/task/"*; do i=$(sed -nE 's/^CPU ([0-9]+)\/.*/\1/p' "$t/comm" 2>/dev/null || true); [ -z "$i" ] || taskset -pc "${set[$i]}" "${t##*/}" >/dev/null 2>&1 || true; done
  fi
}
ready() {
  local i d; d=$(dir "$1-$2"); for i in $(seq "${VM_WAIT:-120}"); do
    if sshto "$1" "$2" "cloud-init status --wait >/dev/null; true" 2>/dev/null; then delay "$1" "$2"; echo "  $2: ssh answers"; return 0; fi
    alive "$d/pid" || die "$2: qemu ended ($d/qemu.log)"; sleep 2
  done
  die "$2 does not answer (its console: $d/console.log)"
}
delay() {  # between zones a packet needs VM_ZONE_RTT_MS / 2 each way: the sender holds packets to machines of other zones that long
  ge "${VM_ZONE_RTT_MS:-0}" 0.01 || return 0
  local z ip far=""; z=$(host "$1" "$2" 6); far=$(awk -v z="$z" '$6!=z{print $5}' "$ST/hosts.$1"); [ -n "$far" ] || return 0
  { echo "set -e; tc qdisc del dev lab root 2>/dev/null || true; modprobe sch_netem || { apt-get update -q; apt-get install -y -q linux-modules-extra-\$(uname -r); modprobe sch_netem; } >/dev/null"
    echo "tc qdisc add dev lab root handle 1: prio bands 4 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1; tc qdisc add dev lab parent 1:4 netem limit 100000 delay $(awk "BEGIN{print $VM_ZONE_RTT_MS / 2}")ms"
    for ip in $far; do echo "tc filter add dev lab parent 1: protocol ip u32 match ip dst $ip/32 flowid 1:4"; done; } | sshto "$1" "$2" "sudo bash -s" || die "$2: the delay between zones could not be set"
}

up() {
  local s=${1:?stage} g x n t z d k have cores=() used=0 cpus c; g=$(group "$s"); machines "$s" >/dev/null; tools
  if [ -f "$ST/hosts.$g" ] && [ "$s" != c4 ]; then die "stage $s is up already ($0 status)"; fi
  if [ "$s" = c4 ] && [ ! -f "$ST/hosts.c" ]; then die "c4 joins the machines of stage c: run '$0 up c' first"; fi
  plan "$s"
  [ "$VM_ACCEL" != kvm ] || [ -w /dev/kvm ] || die "/dev/kvm cannot be used by $(id -un): '$0 fit' says why"
  if ! ge "$(gb MemAvailable)" "$(sum "$s" g) + 1.5"; then echo "REFUSED: the machines need $(sum "$s" g) GB and this computer needs 1.5 GB more; $(gb MemAvailable) GB are free. Close programs, or take smaller machines. Nothing was made." >&2; exit 3; fi
  if ! ge "$(free_gb) * ${VM_DISK_SHARE:-0.6}" "$(sum "$s" d)"; then echo "REFUSED: the drives can grow to $(sum "$s" d) GB, more than ${VM_DISK_SHARE:-0.6} of the $(free_gb) GB that are free in $VM_DIR. Nothing was made." >&2; exit 3; fi
  [ -f "$ST/run" ] || echo "v$(date -u +%y%m%d%H%M%S)" > "$ST/run"
  [ -f "$ST/key" ] || ssh-keygen -q -t ed25519 -N "" -C "calipers-lab" -f "$ST/key"
  [ -f "$ST/node_key" ] || ssh-keygen -q -t ed25519 -N "" -C "calipers-lab-nodes" -f "$ST/node_key"
  printf '#!/bin/bash\nexec nsenter -t "$(cut -d" " -f1 %q)" -U -n --preserve-credentials -- ssh -F none -i %q -o UserKnownHostsFile=%q -o StrictHostKeyChecking=accept-new -o ConnectTimeout=${VM_SSH_WAIT:-10} -o ServerAliveInterval=15 -o LogLevel=ERROR "$@"\n' "$ST/net" "$ST/key" "$ST/known_hosts" > "$ST/ssh"; chmod 700 "$ST/ssh"
  image; net_up; awake
  # whole cores, in order, while they last: lines "core thread thread"
  mapfile -t cores < <(lscpu -p=CORE,CPU | grep -v '^#' | awk -F, '{t[$1] = t[$1] " " $2} END {for (c in t) print c t[c]}' | sort -n)
  [ "$(sum "$s" c)" -le "$(nproc)" ] && [ "$s" != c4 ] && [ -z "${VM_NO_PIN:-}" ] || cores=()
  k=$( (cat "$ST"/hosts.* 2>/dev/null || true) | wc -l); k=$((k + 10))
  for x in $(machines "$s"); do
    IFS=: read -r n t z d <<< "$x"; k=$((k + 1)); cpus=""; have=0
    while [ ${#cores[@]} -gt 0 ] && [ $have -lt "$(part "$t" 1)" ] && [ $used -lt ${#cores[@]} ]; do c=${cores[$used]#* }; cpus="$cpus $c"; have=$(echo "$cpus" | wc -w); used=$((used + 1)); done
    # shellcheck disable=SC2086
    make "$g" "$n" "$t" "$z" "$d" "$k" "$(echo $cpus)"; echo "  $n: $NET.$k${cpus:+, threads$cpus}"
  done
  for x in $(machines "$s"); do boot "$g" "${x%%:*}"; done
  for x in $(machines "$s"); do ready "$g" "${x%%:*}"; done
  echo "up. Next: vm.sh push $g"
}

# ---------------------------------------------------------------- stage b's events
stop_hard() { local d t; t=$(host "$1" "$2" 3); d=$(dir "$1-$2"); end "$d/pid" KILL; blank "$d" "$(part "$t" 3)"; }
start() { host "$1" "$2" 2 >/dev/null; net_up; boot "$1" "$2"; ready "$1" "$2"; }
cable() { local k; k=$(host "$1" "$2" 5); k=t${k##*.}; if [ "$3" = out ]; then ns ip link set "$k" nomaster; else ns ip link set "$k" master lab0; fi; }

status() {
  local f n id t ip z; echo "run $(run_id); memory free $(gb MemAvailable) GB, disk free $(free_gb) GB"
  for f in "$ST"/hosts.*; do [ -f "$f" ] || continue; while read -r n id t ip _ z; do printf '  %-10s %-12s %-12s %s %s, %s MB on disk\n' "$id" "$t" "$ip" "$z" "$(alive "$(dir "$id")/pid" && echo running || echo off)" "$(du -sm "$(dir "$id")" | cut -f1)"; done < "$f"; done
}
left() {  # what of this test is on this computer
  local p
  for p in $(pgrep -u "$(id -u)" -f 'qemu-system-x86_64 .*calipers-lab-' || true); do echo "process $p: $(tr '\0' ' ' < "/proc/$p/cmdline" | cut -c1-60)"; done
  for p in net uplink awake; do ! alive "$ST/$p" || echo "process $(cut -d' ' -f1 "$ST/$p"): $p"; done
  [ ! -d "$VM_DIR" ] || find "$VM_DIR" -mindepth 1 -maxdepth 1 ! -name "$(basename "$IMAGE")" | sed 's/^/files /'
  if [ -f "$IMAGE" ] && [ "${1:-}" != quiet ]; then echo "image $IMAGE ($(du -sm "$IMAGE" | cut -f1) MB; 'vm.sh down --image' removes it)"; fi
}
down() {  # only the pids and files that this script wrote down, each by its name
  local d f id rest; if [ -f "$ST/run" ]; then
    for id in $(cat "$ST"/hosts.* 2>/dev/null | cut -d' ' -f2); do
      d=$(dir "$id"); [ -f "$d/boot" ] || continue
      end "$d/pid" KILL || echo "$id: qemu does not end" >&2
      for f in root.qcow2 data.raw seed.iso console.log qemu.log boot cpus pid seed/user-data seed/meta-data seed/network-config; do rm -f "${d:?}/$f"; done
      rmdir "${d:?}/seed" "${d:?}" || true
    done
    d=$VM_DIR/$(run_id); [ ! -d "$d" ] || rmdir "${d:?}" || true
  fi
  end "$ST/uplink" TERM || true; end "$ST/net" || true; end "$ST/awake" TERM || true
  for f in "$ST"/hosts.*; do [ ! -f "$f" ] || rm -f "${f:?}"; done
  for f in hosts run ssh key key.pub node_key node_key.pub known_hosts net uplink awake uplink.log extra.env; do rm -f "${ST:?}/$f"; done
  if [ "${1:-}" = --image ]; then rm -f "${IMAGE:?}"; rmdir "${VM_DIR:?}" 2>/dev/null || true; fi
  rest=$(left quiet); if [ -n "$rest" ]; then echo "LEFT OVER:"; echo "$rest"; return 1; fi
  echo "nothing is left"; [ ! -f "$IMAGE" ] || echo "(the Ubuntu image stays for the next time: $IMAGE)"
}

{ # (bash reads all of this block before it starts: a change of this file cannot break a run that takes a day)
c=${1:-}; [ $# -eq 0 ] || shift
case $c in
  fit) fit "$@" ;; plan) plan "${1:?stage}" ;; up) up "$@" ;; status) status ;; push) push "$@" ;; pull) pull "$@" ;; ssh) sshto "$@" ;;
  stop) stop_hard "$@" ;; start) start "$@" ;; cut) cable "$1" "$2" out ;; heal) cable "$1" "$2" in ;; down) down "$@" ;; list) left ;;
  *) sed -n '2,20p' "$0"; exit 2 ;;
esac
exit $?; }
