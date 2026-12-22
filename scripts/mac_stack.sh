#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WCHAT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WORKSPACE_ROOT="$(cd "$WCHAT_ROOT/.." && pwd)"

WEFLOW_DIR="${WEFLOW_DIR:-$WORKSPACE_ROOT/mac-baseline/weflow-api-cli-public}"
WCB_CONFIG_SRC="${WCB_CONFIG_SRC:-$WORKSPACE_ROOT/mac-baseline/WeChatBridge-public/WeChatBridge/bridge_config.example.json}"
WCB_BIN="$WCHAT_ROOT/.build/WeChatBridge"
WCB_LOCAL_CFG="$WCHAT_ROOT/.build/bridge_config.json"

LOG_DIR="$WCHAT_ROOT/logs/stack"
PID_DIR="$WCHAT_ROOT/.build/pids"
mkdir -p "$LOG_DIR" "$PID_DIR"

resolve_hermes_home() {
  if [ -n "${HERMES_HOME:-}" ]; then
    echo "$HERMES_HOME"
  elif [ -d "$HOME/.hermes/installs" ] || [ -d "$HOME/.hermes/plugins" ]; then
    echo "$HOME/.hermes"
  elif [ -d "/private/tmp/hermes-start-smoke-home" ]; then
    echo "/private/tmp/hermes-start-smoke-home"
  else
    echo "$HOME/.hermes"
  fi
}

resolve_hermes_runtime() {
  if [ -n "${HERMES_RUNTIME_DIR:-}" ]; then
    echo "$HERMES_RUNTIME_DIR"
  elif [ -d "/private/tmp/hermes-start-smoke-runtime" ]; then
    echo "/private/tmp/hermes-start-smoke-runtime"
  else
    echo ""
  fi
}

HERMES_BIN="${HERMES_BIN:-$(command -v hermes || echo "$HOME/.local/bin/hermes")}"

load_env_file() {
  local f="$1"
  if [ -f "$f" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$f"
    set +a
  fi
}

cmd_build() {
  "$SCRIPT_DIR/build_macos_wechatbridge.sh"
  if [ ! -d "$WEFLOW_DIR/dist" ]; then
    echo "Building weflow-api-cli-public..."
    (cd "$WEFLOW_DIR" && npm run build)
  fi
  if [ ! -f "$WCB_LOCAL_CFG" ] && [ -f "$WCB_CONFIG_SRC" ]; then
    cp "$WCB_CONFIG_SRC" "$WCB_LOCAL_CFG"
    python3 - "$WCB_LOCAL_CFG" "$WCHAT_ROOT/logs/wechatbridge" <<'PY'
import json, sys
from pathlib import Path
cfg_path, log_dir = Path(sys.argv[1]), sys.argv[2]
data = json.loads(cfg_path.read_text(encoding="utf-8"))
data["logDir"] = log_dir
cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
  fi
}

cmd_doctor() {
  echo "=== macOS Stack Doctor ==="
  [ -d "/Applications/WeChat.app" ] && echo "[OK] WeChat.app installed ($(defaults read /Applications/WeChat.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null || echo unknown))" || echo "[MISS] /Applications/WeChat.app"
  [ -x "$WCHAT_ROOT/.venv/bin/python" ] && echo "[OK] wchat .venv present" || echo "[MISS] wchat .venv"
  [ -x "$WCB_BIN" ] && echo "[OK] Enhanced WeChatBridge binary built ($WCB_BIN)" || echo "[WARN] WeChatBridge binary not built yet (run: ./scripts/mac_stack.sh build)"
  [ -f "$WEFLOW_DIR/dist/index.js" ] && echo "[OK] weflow-api-cli-public dist/index.js built" || echo "[MISS] weflow-api-cli-public dist/index.js"
  if [ -f "$WEFLOW_DIR/.env" ]; then
    echo "[OK] weflow .env exists"
  else
    echo "[WARN] weflow .env missing: copy $WEFLOW_DIR/.env.example -> $WEFLOW_DIR/.env and fill DB_PATH / DECRYPT_KEY / MY_WXID"
  fi
  if [ -f "$WCHAT_ROOT/.env" ]; then
    echo "[OK] wchat .env exists"
  else
    echo "[WARN] wchat .env missing"
  fi
  local hermes_home
  hermes_home="$(resolve_hermes_home)"
  echo "    Hermes home resolved: $hermes_home"
  if [ -L "$hermes_home/plugins/weixin-bridge" ] || [ -d "$hermes_home/plugins/weixin-bridge" ]; then
    echo "[OK] Hermes plugin installed at $hermes_home/plugins/weixin-bridge"
  else
    echo "[WARN] Hermes plugin not linked yet (run: ./scripts/install_hermes_plugin.sh)"
  fi
  [ -x "$HERMES_BIN" ] && echo "[OK] hermes CLI present ($HERMES_BIN)" || echo "[WARN] hermes CLI not found"
  local wcb_listen
  wcb_listen="$(lsof -nP -iTCP:5033 -sTCP:LISTEN 2>/dev/null || true)"
  if [ -n "$wcb_listen" ]; then
    if echo "$wcb_listen" | grep -qE '\*:5033|0\.0\.0\.0:5033'; then
      echo "[WARN] Port 5033 is listening on 0.0.0.0/* — rebuild WeChatBridge via './scripts/mac_stack.sh build' to bind 127.0.0.1 only"
    else
      echo "[OK] Port 5033 bound to loopback only"
    fi
  fi
}

start_pid() {
  local name="$1"
  local pidfile="$PID_DIR/$name.pid"
  local logfile="$LOG_DIR/$name.log"
  shift
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    echo "[$name] already running (pid $(cat "$pidfile"))"
    return 0
  fi
  nohup "$@" >"$logfile" 2>&1 &
  local pid=$!
  echo "$pid" >"$pidfile"
  echo "[$name] started (pid $pid, log: $logfile)"
}

stop_pid() {
  local name="$1"
  local pidfile="$PID_DIR/$name.pid"
  if [ -f "$pidfile" ]; then
    local pid
    pid="$(cat "$pidfile")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      sleep 0.5
      kill -9 "$pid" 2>/dev/null || true
      echo "[$name] stopped (pid $pid)"
    fi
    rm -f "$pidfile"
  else
    echo "[$name] not running"
  fi
}

cmd_start() {
  cmd_build
  load_env_file "$WCHAT_ROOT/.env"
  if [ ! -f "$WEFLOW_DIR/.env" ]; then
    echo "ERROR: $WEFLOW_DIR/.env is required for real macOS mode (DB_PATH, DECRYPT_KEY, MY_WXID)." >&2
    exit 1
  fi
  local wcb_token="${WECHATBRIDGE_API_TOKEN:-${BRIDGE_API_TOKEN:-}}"
  start_pid "weflow" bash -c "cd '$WEFLOW_DIR' && exec node dist/index.js"
  start_pid "wechatbridge" env WECHATBRIDGE_CONFIG_FILE="$WCB_LOCAL_CFG" WECHATBRIDGE_API_TOKEN="$wcb_token" "$WCB_BIN"
  start_pid "bridge_core" env WCHAT_DRIVER_TYPE=macos WECHATBRIDGE_API_TOKEN="$wcb_token" "$WCHAT_ROOT/.venv/bin/python" -m bridge_core

  echo "Waiting for Bridge Core health..."
  for _ in $(seq 1 30); do
    if curl -sf "http://127.0.0.1:18790/v1/health" >/dev/null 2>&1; then
      curl -s "http://127.0.0.1:18790/v1/health"
      echo ""
      return 0
    fi
    sleep 0.3
  done
  echo "ERROR: Bridge Core did not become healthy; check $LOG_DIR/*.log" >&2
  return 1
}

cmd_stop() {
  stop_pid "bridge_core"
  stop_pid "wechatbridge"
  stop_pid "weflow"
}

cmd_status() {
  for name in weflow wechatbridge bridge_core; do
    local pidfile="$PID_DIR/$name.pid"
    if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
      echo "[$name] RUNNING (pid $(cat "$pidfile"))"
    else
      echo "[$name] STOPPED"
    fi
  done
  echo "--- Health ---"
  printf "weflow (5031):       "; curl -sf "http://127.0.0.1:5031/health" || echo "unreachable"
  echo ""
  printf "wechatbridge (5033): "; curl -sf "http://127.0.0.1:5033/health" || echo "unreachable"
  echo ""
  printf "bridge_core (18790): "; curl -sf "http://127.0.0.1:18790/v1/health" || echo "unreachable"
  echo ""
}

cmd_discover_groups() {
  local kw="${1:-}"
  curl -sf "http://127.0.0.1:5031/api/v1/sessions?limit=50" | python3 - "$kw" <<'PY'
import json, sys
kw = sys.argv[1].lower()
data = json.load(sys.stdin)
for s in data.get("sessions", []):
    uname = s.get("username", "")
    dname = s.get("displayName", "")
    if not uname.endswith("@chatroom"):
        continue
    if kw and kw not in uname.lower() and kw not in dname.lower():
        continue
    print(f"{uname}\t{dname}")
PY
}

cmd_test_send() {
  local session_id="${1:-}"
  local text="${2:-}"
  if [ -z "$session_id" ] || [ -z "$text" ]; then
    echo "Usage: $0 test-send <session_id> \"<text>\"" >&2
    exit 1
  fi
  load_env_file "$WCHAT_ROOT/.env"
  local idem="manual_$(date +%s)"
  curl -sS -X POST "http://127.0.0.1:18790/v1/messages/send-text" \
    -H "Content-Type: application/json" \
    -H "X-Bridge-Token: ${BRIDGE_API_TOKEN:-}" \
    -d "{\"session_id\": \"$session_id\", \"text\": \"$text\", \"idempotency_key\": \"$idem\"}"
  echo ""
}

cmd_hermes() {
  local hhome hruntime
  hhome="$(resolve_hermes_home)"
  hruntime="$(resolve_hermes_runtime)"
  if [ -n "$hruntime" ]; then
    exec env HERMES_HOME="$hhome" HERMES_RUNTIME_DIR="$hruntime" "$HERMES_BIN" "$@"
  else
    exec env HERMES_HOME="$hhome" "$HERMES_BIN" "$@"
  fi
}

case "${1:-}" in
  build) cmd_build ;;
  doctor) cmd_doctor ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  discover-groups) cmd_discover_groups "${2:-}" ;;
  test-send) shift; cmd_test_send "$@" ;;
  hermes) shift; cmd_hermes "$@" ;;
  *)
    echo "Usage: $0 {build|doctor|start|stop|status|discover-groups [kw]|test-send <session_id> <text>|hermes <args...>}" >&2
    exit 1
    ;;
esac
