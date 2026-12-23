#!/bin/bash
# Runs a command beside an OpenSearch, Elasticsearch or Milvus server, in a network and mount namespace of their own with only
# loopback, then stops the server. Needs root. ROOT is the file tree of the store's official image (its layers unpacked in
# order), and DATA an empty directory for its data. The command gets the server's process id in SERVER_PID.
#
#   ROOT=... DATA=... HEAP=2g lab/vec/stores.sh opensearch|elasticsearch|milvus COMMAND [ARGS...]
#
# OpenSearch and Elasticsearch run as one node with security off (they serve only this namespace), a heap of HEAP, and
# their other settings as the image has them. From OpenSearch's image we removed every plugin but k-NN.
set -e
if [ -z "$STORES_INSIDE" ]; then exec env STORES_INSIDE=1 unshare -n -m "$0" "$@"; fi
store=$1; shift
python3 -I -c 'import fcntl, socket, struct
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
f = struct.unpack("16sH", fcntl.ioctl(s, 0x8913, struct.pack("16sH", b"lo", 0)))[1]
fcntl.ioctl(s, 0x8914, struct.pack("16sH", b"lo", f | 1))'
mount --make-rprivate /; mount --bind "$ROOT" "$ROOT"; mount -t proc proc "$ROOT/proc"; mount --rbind /dev "$ROOT/dev"; mount -t tmpfs tmpfs "$ROOT/tmp"
mount --rbind /sys "$ROOT/sys"; echo "127.0.0.1 localhost $(hostname)" > "$ROOT/etc/hosts"  # (Docker writes this file into a container)
heap=${HEAP:-1g}; log=${LOG:-$DATA.log}
case $store in
  opensearch)
    d=usr/share/opensearch; mount --bind "$DATA" "$ROOT/$d/data"; chown 1000:1000 "$DATA"; health=http://127.0.0.1:9200/_cluster/health
    printf 'cluster.name: bench\nnetwork.host: 127.0.0.1\ndiscovery.type: single-node\ncluster.routing.allocation.disk.threshold_enabled: false\n' > "$ROOT/$d/config/opensearch.yml"
    run=(chroot --userspec=1000:1000 "$ROOT" env -i HOME=/tmp PATH=/usr/bin:/bin JAVA_HOME=/$d/jdk OPENSEARCH_JAVA_HOME=/$d/jdk "OPENSEARCH_JAVA_OPTS=-Xms$heap -Xmx$heap"
         LD_LIBRARY_PATH=/$d/plugins/opensearch-knn/lib bash -c "cd /$d && exec bin/opensearch") ;;
  elasticsearch)
    d=usr/share/elasticsearch; mount --bind "$DATA" "$ROOT/$d/data"; chown 1000:0 "$DATA"; health=http://127.0.0.1:9200/_cluster/health
    printf 'cluster.name: bench\nnetwork.host: 127.0.0.1\ndiscovery.type: single-node\nxpack.security.enabled: false\nxpack.ml.enabled: false\ningest.geoip.downloader.enabled: false\ncluster.routing.allocation.disk.threshold_enabled: false\n' > "$ROOT/$d/config/elasticsearch.yml"
    run=(chroot --userspec=1000:0 "$ROOT" env -i HOME=/tmp PATH=/usr/bin:/bin "ES_JAVA_OPTS=-Xms$heap -Xmx$heap" bash -c "cd /$d && exec bin/elasticsearch") ;;
  milvus)
    mkdir -p "$ROOT/var/lib/milvus"; mount --bind "$DATA" "$ROOT/var/lib/milvus"; health=http://127.0.0.1:9091/healthz
    run=(chroot "$ROOT" env -i HOME=/tmp PATH=/milvus/bin:/usr/bin:/bin LD_LIBRARY_PATH=/milvus/lib LD_PRELOAD="$(cd "$ROOT" && ls milvus/lib/libjemalloc.so 2>/dev/null | sed 's#^#/#')" MILVUSCONF=/milvus/configs
         ETCD_USE_EMBED=true ETCD_DATA_DIR=/var/lib/milvus/etcd COMMON_STORAGETYPE=local DEPLOY_MODE=STANDALONE bash -c "cd /milvus && exec milvus run standalone") ;;
esac
"${run[@]}" > "$log" 2>&1 9>&- &
pid=$!
trap 'kill $pid 2>/dev/null; wait $pid 2>/dev/null || true' EXIT
for i in $(seq 180); do
  curl -sf --noproxy '*' "$health" > /dev/null 2>&1 && break
  kill -0 $pid 2>/dev/null || { echo "$store ended: see $log" >&2; exit 1; }
  sleep 1
done
curl -sf --noproxy '*' "$health" > /dev/null || { echo "$store does not answer: see $log" >&2; exit 1; }
# (the start scripts end in exec, except Elasticsearch's, whose server is a child of its launcher)
export SERVER_PID=$pid
[ "$store" != elasticsearch ] || SERVER_PID=$(pgrep -P "$pid" -f java | head -1)
"$@"
