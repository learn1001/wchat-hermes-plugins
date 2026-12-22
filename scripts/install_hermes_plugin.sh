#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_DIR="$PROJECT_ROOT/hermes_plugin/weixin_bridge"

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

HERMES_HOME_DIR="$(resolve_hermes_home)"
TARGET_DIR="$HERMES_HOME_DIR/plugins/weixin-bridge"

mkdir -p "$HERMES_HOME_DIR/plugins"

if [ -L "$TARGET_DIR" ] || [ -e "$TARGET_DIR" ]; then
  rm -rf "$TARGET_DIR"
fi

ln -s "$SRC_DIR" "$TARGET_DIR"
echo "Installed weixin-bridge plugin symlink: $TARGET_DIR -> $SRC_DIR"
