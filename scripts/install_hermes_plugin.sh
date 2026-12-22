#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_DIR="$PROJECT_ROOT/hermes_plugin/weixin_bridge"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
TARGET_DIR="$HERMES_HOME_DIR/plugins/weixin-bridge"

mkdir -p "$HERMES_HOME_DIR/plugins"

if [ -L "$TARGET_DIR" ] || [ -e "$TARGET_DIR" ]; then
  rm -rf "$TARGET_DIR"
fi

ln -s "$SRC_DIR" "$TARGET_DIR"
echo "Installed weixin-bridge plugin symlink: $TARGET_DIR -> $SRC_DIR"
