"""Run Windows WeChat UIA sender HTTP server (`python -m windows_sender`)."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from windows_sender.backend import Win32UIABackend
from windows_sender.server import create_sender_app


def _load_project_env() -> None:
    project_root = Path(__file__).resolve().parent.parent
    env_path = Path(os.getenv("WCHAT_ENV_FILE", str(project_root / ".env")))
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def main() -> None:
    _load_project_env()
    host = os.getenv("WINDOWS_SENDER_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = _env_int("WINDOWS_SENDER_PORT", 5034)
    token = os.getenv("WINDOWS_SENDER_TOKEN", "").strip()
    if host.lower() not in {"127.0.0.1", "localhost", "::1"} and not token:
        raise RuntimeError(
            f"WINDOWS_SENDER_TOKEN must be set when binding non-loopback host {host!r}"
        )
    require_expected_title = not _env_bool("WINDOWS_SENDER_ALLOW_UNVERIFIED", False)
    detached_only = _env_bool("WINDOWS_SENDER_DETACHED_ONLY", False)
    idle_threshold_ms = max(0, _env_int("WINDOWS_SENDER_IDLE_THRESHOLD_MS", 1200))
    idle_wait_max_ms = max(0, _env_int("WINDOWS_SENDER_IDLE_WAIT_MAX_MS", 6000))
    restore_focus = _env_bool("WINDOWS_SENDER_RESTORE_FOCUS", True)
    restore_clipboard = _env_bool("WINDOWS_SENDER_RESTORE_CLIPBOARD", True)

    app = create_sender_app(
        Win32UIABackend(
            idle_threshold_ms=idle_threshold_ms,
            idle_wait_max_ms=idle_wait_max_ms,
            restore_focus=restore_focus,
            restore_clipboard=restore_clipboard,
        ),
        api_token=token,
        require_expected_title=require_expected_title,
        detached_only=detached_only,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
