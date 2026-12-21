#!/usr/bin/env bash
set -euo pipefail

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KUBECONFIG="${KUBECONFIG:-$HOME/.kube/oicm-alain.conf}"
BASE="${BASE:-http://localhost:14001}"
PYTEST_BIN="${SMOKE_PYTEST_BIN:-$LAYER_DIR/.venv/bin/python}"
PIDS=()

cleanup() {
    for pid in "${PIDS[@]:-}"; do
        kill "$pid" 2>/dev/null || true
    done
}
trap cleanup EXIT

free_port() {
    python3 - <<'PY'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PY
}

wait_http() {
    local url="$1"
    local code="${2:-200}"
    for _ in $(seq 1 50); do
        if curl -sk -o /dev/null --max-time 2 -w '%{http_code}' "$url" | grep -q "$code"; then
            return 0
        fi
        sleep 0.2
    done
    return 1
}

if [[ "$BASE" == http://localhost:* || "$BASE" == http://127.0.0.1:* ]]; then
    if [[ -z "${COMPUTE_BASE_URL:-}" ]]; then
        port="$(free_port)"
        KUBECONFIG="$KUBECONFIG" kubectl -n adeo port-forward svc/s-698c3cfd-55d5-40f7-a084-9f76d1b1fa5c "$port:8080" >/tmp/smoke-compute-pf.log 2>&1 &
        PIDS+=("$!")
        if wait_http "http://127.0.0.1:$port/health-check" 200; then
            export COMPUTE_BASE_URL="http://127.0.0.1:$port"
        fi
    fi
    if [[ -z "${MCP_BROKER_CONTROL_URL:-}" || -z "${MCP_BROKER_DATA_URL:-}" || -z "${MCP_BROKER_TOKEN:-}" ]]; then
        control_port="$(free_port)"
        data_port="$(free_port)"
        KUBECONFIG="$KUBECONFIG" kubectl -n adeo-litellm port-forward svc/litellm-mcp-broker-dev "$control_port:9091" >/tmp/smoke-broker-control-pf.log 2>&1 &
        PIDS+=("$!")
        KUBECONFIG="$KUBECONFIG" kubectl -n adeo-litellm port-forward svc/litellm-mcp-broker-dev "$data_port:8888" >/tmp/smoke-broker-data-pf.log 2>&1 &
        PIDS+=("$!")
        if wait_http "http://127.0.0.1:$control_port/health" 200; then
            export MCP_BROKER_CONTROL_URL="http://127.0.0.1:$control_port"
        fi
        if wait_http "http://127.0.0.1:$data_port/readyz" '204\|200'; then
            export MCP_BROKER_DATA_URL="http://127.0.0.1:$data_port"
        fi
        token="$(KUBECONFIG="$KUBECONFIG" kubectl -n adeo-litellm get secret litellm-mcp-source-broker-dev -o jsonpath='{.data.service-token}' 2>/dev/null | base64 -d || true)"
        if [[ -n "$token" ]]; then
            export MCP_BROKER_TOKEN="$token"
        fi
    fi
fi

if [[ -z "${MASTER_KEY:-}" ]]; then
    MASTER_KEY="$(python3 "$LAYER_DIR/scripts/get_master_key.py" 2>/dev/null || true)"
    export MASTER_KEY
fi

cd "$LAYER_DIR"
status=0
"$PYTEST_BIN" -m pytest tests/smoke -p no:cacheprovider -q "$@" || status=$?
exit "$status"
