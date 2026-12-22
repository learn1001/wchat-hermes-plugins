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

PROFILE_NAME=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --profile)
      if [ -z "${2:-}" ]; then
        echo "ERROR: --profile requires a profile name" >&2
        exit 1
      fi
      PROFILE_NAME="$2"
      shift 2
      ;;
    *)
      echo "Usage: $0 [--profile <name>]" >&2
      exit 1
      ;;
  esac
done

HERMES_HOME_DIR="$(resolve_hermes_home)"
if [ -n "$PROFILE_NAME" ]; then
  TARGET_DIR="$HERMES_HOME_DIR/profiles/$PROFILE_NAME/plugins/weixin-bridge"
else
  TARGET_DIR="$HERMES_HOME_DIR/plugins/weixin-bridge"
fi

mkdir -p "$(dirname "$TARGET_DIR")"

if [ -L "$TARGET_DIR" ] || [ -e "$TARGET_DIR" ]; then
  rm -rf "$TARGET_DIR"
fi

ln -s "$SRC_DIR" "$TARGET_DIR"
echo "Installed weixin-bridge plugin symlink: $TARGET_DIR -> $SRC_DIR"
