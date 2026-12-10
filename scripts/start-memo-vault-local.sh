#!/usr/bin/env bash
# One-click local launcher for EverOS + MEMO Vault (API, Gateway, MCP, UI).
# Usage:
#   ./scripts/start-memo-vault-local.sh [start|stop|restart|status]
#
# Automatically loads /root/EverOS/.env (or $REPO_ROOT/.env) if present so
# BSC mainnet contract config and MEMO_VAULT_ORDER_SIGNER_KEY are injected
# into both the Vault API (8765) and External Gateway (8766).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_BIN="$REPO_ROOT/.venv/bin"
UI_DIR="$REPO_ROOT/apps/memo-vault-ui"
EVEROS_ROOT="${EVEROS_ROOT:-$REPO_ROOT/.everos-ollama}"
DATA_DIR="${MEMO_VAULT_DATA_DIR:-$REPO_ROOT/.memo-vault}"
RUN_DIR="$DATA_DIR/run"
LOG_DIR="$DATA_DIR/logs"

ACTION="${1:-start}"

mkdir -p "$RUN_DIR" "$LOG_DIR"

load_env() {
  if [[ -f "$REPO_ROOT/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "$REPO_ROOT/.env"
    set +a
  fi
  export MEMO_VAULT_DATA_DIR="$DATA_DIR"
  export MEMO_VAULT_EVEROS_URL="${MEMO_VAULT_EVEROS_URL:-http://127.0.0.1:8000}"
  export MEMO_VAULT_MCP_GATEWAY_URL="${MEMO_VAULT_MCP_GATEWAY_URL:-http://127.0.0.1:8766}"
}

is_running() {
  local name="$1"
  local pid_file="$RUN_DIR/${name}.pid"
  if [[ -f "$pid_file" ]]; then
    local pid
    pid="$(cat "$pid_file")"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

wait_http() {
  local label="$1"
  local url="$2"
  local retries="${3:-30}"
  for ((i = 1; i <= retries; i++)); do
    if curl --noproxy '*' -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      echo "  [OK] $label ready ($url)"
      return 0
    fi
    sleep 1
  done
  echo "  [ERR] $label did not become ready at $url (check $LOG_DIR)" >&2
  return 1
}

start_proc() {
  local name="$1"
  local workdir="$2"
  shift 2
  if is_running "$name"; then
    echo "  [SKIP] $name already running (PID $(cat "$RUN_DIR/${name}.pid"))"
    return 0
  fi
  local log_file="$LOG_DIR/${name}.log"
  echo "  [START] $name -> $log_file"
  (
    cd "$workdir"
    nohup "$@" >>"$log_file" 2>&1 &
    echo $! >"$RUN_DIR/${name}.pid"
  )
}

stop_proc() {
  local name="$1"
  local pid_file="$RUN_DIR/${name}.pid"
  if [[ ! -f "$pid_file" ]]; then
    echo "  [STOP] $name not running"
    return 0
  fi
  local pid
  pid="$(cat "$pid_file")"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 10); do
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.3
    done
    kill -9 "$pid" 2>/dev/null || true
    echo "  [STOP] $name stopped (PID $pid)"
  else
    echo "  [STOP] $name already exited"
  fi
  rm -f "$pid_file"
}

do_start() {
  if [[ ! -x "$VENV_BIN/everos" ]]; then
    echo "Error: $VENV_BIN/everos not found. Run uv sync first." >&2
    exit 1
  fi
  load_env
  echo "==> Starting MEMO Vault local stack (data: $DATA_DIR)"
  echo "    Payment mode: ${MEMO_VAULT_PAYMENT_MODE:-direct} | Chain ID: ${MEMO_VAULT_CONTRACT_CHAIN_ID:-56} | Currency: ${MEMO_VAULT_BILLING_CURRENCY:-USDT}"

  start_proc "everos" "$REPO_ROOT" "$VENV_BIN/everos" server start --root "$EVEROS_ROOT" --host 127.0.0.1 --port 8000
  wait_http "EverOS API" "http://127.0.0.1:8000/health" 45

  start_proc "vault-api" "$REPO_ROOT" "$VENV_BIN/uvicorn" everos.entrypoints.memo_vault.app:app --host 127.0.0.1 --port 8765 --workers 1
  wait_http "Vault API" "http://127.0.0.1:8765/api/v1/auth/session" 30

  start_proc "vault-gateway" "$REPO_ROOT" "$VENV_BIN/everos" vault-gateway --host 127.0.0.1 --port 8766
  wait_http "Vault Gateway" "http://127.0.0.1:8766/health" 30

  start_proc "vault-mcp" "$REPO_ROOT" "$VENV_BIN/uvicorn" everos.entrypoints.memo_vault_mcp.http_server:app --host 127.0.0.1 --port 8767 --workers 1 --no-access-log
  sleep 1

  start_proc "vault-ui" "$UI_DIR" npm run dev
  sleep 1

  echo ""
  echo "All services started:"
  echo "  - Frontend UI : http://127.0.0.1:5173"
  echo "  - Vault API   : http://127.0.0.1:8765"
  echo "  - Gateway     : http://127.0.0.1:8766"
  echo "  - Remote MCP  : http://127.0.0.1:8767/mcp"
  echo "  - EverOS Core : http://127.0.0.1:8000"
  echo "  - Logs dir    : $LOG_DIR"
}

do_stop() {
  echo "==> Stopping MEMO Vault local stack"
  for name in vault-ui vault-mcp vault-gateway vault-api everos; do
    stop_proc "$name"
  done
}

do_status() {
  echo "==> MEMO Vault local stack status"
  for name in everos vault-api vault-gateway vault-mcp vault-ui; do
    if is_running "$name"; then
      echo "  [UP]   $name (PID $(cat "$RUN_DIR/${name}.pid"))"
    else
      echo "  [DOWN] $name"
    fi
  done
  echo "Health checks:"
  for item in "EverOS:http://127.0.0.1:8000/health" "VaultAPI:http://127.0.0.1:8765/health" "Gateway:http://127.0.0.1:8766/health"; do
    label="${item%%:*}"
    url="${item#*:}"
    if curl --noproxy '*' -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      echo "  [OK]   $label ($url)"
    else
      echo "  [FAIL] $label ($url)"
    fi
  done
}

case "$ACTION" in
  start) do_start ;;
  stop) do_stop ;;
  restart) do_stop; do_start ;;
  status) do_status ;;
  *)
    echo "Usage: $0 {start|stop|restart|status}" >&2
    exit 1
    ;;
esac
