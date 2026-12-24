#!/usr/bin/env bash
# Linux WeChat Bridge + Hermes operational helper script.
# Commands: doctor | start | stop | status | discover-groups | test-send | install-hermes-plugin
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WCHAT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BUILD_DIR="${WCHAT_ROOT}/.build"
PID_DIR="${BUILD_DIR}/pids"
LOG_DIR="${WCHAT_ROOT}/logs/stack"
mkdir -p "${PID_DIR}" "${LOG_DIR}"

get_venv_python() {
  if [[ -x "${WCHAT_ROOT}/.venv/bin/python" ]]; then
    echo "${WCHAT_ROOT}/.venv/bin/python"
  else
    command -v python3 || command -v python
  fi
}

load_dotenv() {
  local env_file="${WCHAT_ROOT}/.env"
  if [[ -f "${env_file}" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "${env_file}"
    set +a
  fi
}

port_listening() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | grep -qE ":${port}[[:space:]]"
  elif command -v lsof >/dev/null 2>&1; then
    lsof -iTCP:"${port}" -sTCP:LISTEN -nP >/dev/null 2>&1
  else
    "$(get_venv_python)" -c "import socket,sys; s=socket.socket(); rc=s.connect_ex(('127.0.0.1',int(sys.argv[1]))); s.close(); sys.exit(0 if rc==0 else 1)" "${port}"
  fi
}

start_bg() {
  local name="$1"
  shift
  local pid_file="${PID_DIR}/${name}.pid"
  if [[ -f "${pid_file}" ]]; then
    local old_pid
    old_pid="$(cat "${pid_file}")"
    if [[ -n "${old_pid}" ]] && kill -0 "${old_pid}" 2>/dev/null; then
      echo "[${name}] already running (pid ${old_pid})"
      return 0
    fi
  fi
  local py
  py="$(get_venv_python)"
  local out_log="${LOG_DIR}/${name}.out.log"
  local err_log="${LOG_DIR}/${name}.err.log"
  (
    cd "${WCHAT_ROOT}"
    nohup "${py}" "$@" >"${out_log}" 2>"${err_log}" &
    echo $! >"${pid_file}"
  )
  echo "[${name}] started (pid $(cat "${pid_file}"))"
}

stop_bg() {
  local name="$1"
  local pid_file="${PID_DIR}/${name}.pid"
  if [[ -f "${pid_file}" ]]; then
    local pid_val
    pid_val="$(cat "${pid_file}")"
    if [[ -n "${pid_val}" ]] && kill -0 "${pid_val}" 2>/dev/null; then
      kill "${pid_val}" 2>/dev/null || true
      sleep 0.5
      if kill -0 "${pid_val}" 2>/dev/null; then
        kill -9 "${pid_val}" 2>/dev/null || true
      fi
      echo "[${name}] stopped (pid ${pid_val})"
    fi
    rm -f "${pid_file}"
  fi
}

cmd_doctor() {
  echo "=== Linux Stack Doctor ==="
  local py
  py="$(get_venv_python)"
  echo "[INFO] Python: ${py}"
  echo "[INFO] DISPLAY: ${DISPLAY:-<unset>}"

  for tool in xdotool xprop tesseract sqlcipher; do
    if command -v "${tool}" >/dev/null 2>&1; then
      echo "[OK] ${tool}: $(command -v "${tool}")"
    else
      echo "[WARN] ${tool}: not found on PATH"
    fi
  done
  if command -v xclip >/dev/null 2>&1 || command -v xsel >/dev/null 2>&1; then
    echo "[OK] clipboard CLI found (xclip/xsel)"
  else
    echo "[WARN] neither xclip nor xsel found (required for X11 paste)"
  fi
  if command -v import >/dev/null 2>&1 || command -v maim >/dev/null 2>&1 || command -v scrot >/dev/null 2>&1; then
    echo "[OK] X11 screenshot CLI found (import/maim/scrot)"
  else
    echo "[WARN] no screenshot CLI found (install imagemagick, maim, or scrot for Header OCR)"
  fi

  if pgrep -fi "wechat|weixin" >/dev/null 2>&1; then
    echo "[OK] WeChat process running"
  else
    echo "[WARN] WeChat process not detected (if using Docker linuxserver/weixin, ensure container is running)"
  fi

  if [[ -f "${WCHAT_ROOT}/.env" ]]; then
    echo "[OK] wchat .env exists"
    load_dotenv
    if [[ -z "${BRIDGE_API_TOKEN:-}" ]]; then
      echo "[WARN] BRIDGE_API_TOKEN is empty — Bridge Core will refuse to start in Linux mode (fail-closed)"
    elif [[ "${BRIDGE_API_TOKEN}" == "change_me_to_random_hex" ]]; then
      echo "[WARN] BRIDGE_API_TOKEN is still placeholder 'change_me_to_random_hex'"
    fi
  else
    echo "[WARN] wchat .env missing (copy .env.example -> .env and set BRIDGE_API_TOKEN)"
  fi

  if "${py}" -c "import httpx, yaml, dotenv, fastapi, linux_sender, linux_reader" 2>/dev/null; then
    echo "[OK] Python deps importable"
  else
    echo "[WARN] Missing deps. Run: uv venv .venv && uv pip install --python .venv/bin/python -e \".[linux]\""
  fi

  for item in "5037:linux_reader HTTP read backend" "5030:chatlog HTTP read backend (optional)" "5036:linux_sender X11 write service" "18790:Bridge Core"; do
    local p="${item%%:*}"
    local label="${item#*:}"
    if port_listening "${p}"; then
      echo "    port ${p} (${label}): [OK] listening"
    else
      echo "    port ${p} (${label}): [INFO] not listening"
    fi
  done
}

cmd_start() {
  load_dotenv
  if [[ -z "${BRIDGE_API_TOKEN:-}" ]]; then
    echo "[ERROR] BRIDGE_API_TOKEN must be set in .env before starting Bridge Core" >&2
    exit 1
  fi
  export WCHAT_BRIDGE_CONFIG="${WCHAT_BRIDGE_CONFIG:-${WCHAT_ROOT}/config/bridge.linux.yaml}"
  local rb="${WCHAT_LINUX_READ_BACKEND:-linux_reader}"

  if [[ "${rb}" == "linux_reader" ]]; then
    start_bg "linux_reader" -m linux_reader
    for _ in $(seq 1 20); do
      if port_listening 5037; then break; fi
      sleep 0.5
    done
  fi

  start_bg "linux_sender" -m linux_sender
  for _ in $(seq 1 15); do
    if port_listening 5036; then break; fi
    sleep 0.4
  done

  start_bg "bridge_core" -m uvicorn bridge_core.app:create_app --factory --host 127.0.0.1 --port 18790
  for _ in $(seq 1 20); do
    if port_listening 18790; then break; fi
    sleep 0.5
  done

  cmd_status
}

cmd_stop() {
  stop_bg "bridge_core"
  stop_bg "linux_sender"
  stop_bg "linux_reader"
}

cmd_status() {
  echo "=== Linux Stack Status ==="
  for url in "http://127.0.0.1:5037/health" "http://127.0.0.1:5036/health" "http://127.0.0.1:18790/v1/health"; do
    echo -n "${url} -> "
    if curl -fsS --max-time 3 "${url}" 2>/dev/null; then
      echo ""
    else
      echo "unreachable"
    fi
  done
}

cmd_discover_groups() {
  load_dotenv
  local base="${LINUX_READER_HTTP_URL:-http://127.0.0.1:5037}"
  if [[ "${WCHAT_LINUX_READ_BACKEND:-linux_reader}" == "chatlog" ]]; then
    base="${LINUX_CHATLOG_HTTP_URL:-http://127.0.0.1:5030}"
  fi
  "$(get_venv_python)" - "${base}" <<'PY'
import json, sys, urllib.request
base = sys.argv[1].rstrip("/")
with urllib.request.urlopen(f"{base}/api/v1/session?format=json&limit=200", timeout=5) as resp:
    data = json.loads(resp.read().decode("utf-8"))
items = data.get("items") if isinstance(data, dict) else data
groups = [i for i in (items or []) if str(i.get("userName") or "").endswith("@chatroom")]
print(f"Found {len(groups)} group chat(s):")
for g in groups:
    print(f"  {g.get('userName')}  |  {g.get('nickName')}")
PY
}

cmd_test_send() {
  load_dotenv
  local sid="${1:-}"
  local text="${2:-Linux Bridge test ping}"
  if [[ -z "${sid}" ]]; then
    echo "Usage: $0 test-send <session_id@chatroom> [text]" >&2
    exit 1
  fi
  local key="linux_smoke_$(date +%s)"
  curl -fsS -X POST "http://127.0.0.1:18790/v1/messages/send-text?wait_ack=true" \
    -H "Content-Type: application/json" \
    -H "X-Bridge-Token: ${BRIDGE_API_TOKEN:-}" \
    -d "{\"session_id\":\"${sid}\",\"text\":\"${text}\",\"idempotency_key\":\"${key}\",\"caller\":\"linux_stack_smoke\"}"
  echo ""
}

cmd_install_hermes_plugin() {
  local hermes_home="${HERMES_HOME:-${HOME}/.hermes}"
  local target="${hermes_home}/plugins/weixin-bridge"
  mkdir -p "${hermes_home}/plugins"
  rm -rf "${target}"
  ln -s "${WCHAT_ROOT}/hermes_plugin/weixin_bridge" "${target}"
  echo "[OK] Linked Hermes plugin -> ${target}"
}

CMD="${1:-doctor}"
shift || true
case "${CMD}" in
  doctor) cmd_doctor ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  discover-groups) cmd_discover_groups ;;
  test-send) cmd_test_send "$@" ;;
  install-hermes-plugin) cmd_install_hermes_plugin ;;
  *)
    echo "Unknown command: ${CMD}" >&2
    echo "Usage: $0 {doctor|start|stop|status|discover-groups|test-send|install-hermes-plugin}" >&2
    exit 2
    ;;
esac
