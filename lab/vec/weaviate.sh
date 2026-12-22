#!/bin/sh
# Starts or stops a Weaviate server for weaviatebench.py, with telemetry and profiling off and no modules, its data at
# WEAVIATE_DATA. WEAVIATE_BIN is the release binary. HTTP (8080) and the gossip and Raft ports bind to 127.0.0.1, but
# gRPC (50051) and the cluster data port (7947) bind to every interface (no setting changes that): run this script and
# its clients inside lab/vec/loonly.sh, a network namespace with only loopback. Settings not named here are Weaviate's
# defaults.
#
#   WEAVIATE_BIN=... WEAVIATE_DATA=... sh lab/vec/weaviate.sh start|stop|status
set -e
: "${WEAVIATE_BIN:?set WEAVIATE_BIN}" "${WEAVIATE_DATA:?set WEAVIATE_DATA}"
LOGF=${WEAVIATE_LOG:-$WEAVIATE_DATA.log}
case "$1" in
  start)
    mkdir -p "$WEAVIATE_DATA"
    PERSISTENCE_DATA_PATH="$WEAVIATE_DATA" AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED=true \
    DEFAULT_VECTORIZER_MODULE=none ENABLE_MODULES= DISABLE_TELEMETRY=true GO_PROFILING_DISABLE=true \
    CLUSTER_HOSTNAME=node1 CLUSTER_IN_LOCALHOST=true CLUSTER_BIND_ADDR=127.0.0.1 CLUSTER_ADVERTISE_ADDR=127.0.0.1 \
    GRPC_PORT=50051 QUERY_DEFAULTS_LIMIT=10 \
      nohup "$WEAVIATE_BIN" --host 127.0.0.1 --port 8080 --scheme http > "$LOGF" 2>&1 &
    echo $! > "$WEAVIATE_DATA.pid"
    for i in $(seq 1 120); do
      if curl -sf http://127.0.0.1:8080/v1/.well-known/ready >/dev/null 2>&1; then echo "weaviate ready (pid $(cat "$WEAVIATE_DATA.pid"))"; exit 0; fi
      sleep 1
    done
    echo "weaviate did not start; see $LOGF" >&2; exit 1 ;;
  stop)
    [ -f "$WEAVIATE_DATA.pid" ] && kill "$(cat "$WEAVIATE_DATA.pid")" 2>/dev/null || true
    for i in $(seq 1 120); do
      kill -0 "$(cat "$WEAVIATE_DATA.pid" 2>/dev/null)" 2>/dev/null || { rm -f "$WEAVIATE_DATA.pid"; echo stopped; exit 0; }
      sleep 1
    done
    echo "weaviate still running" >&2; exit 1 ;;
  status)
    curl -sf http://127.0.0.1:8080/v1/meta && echo ;;
  *) echo "usage: $0 start|stop|status" >&2; exit 1 ;;
esac
