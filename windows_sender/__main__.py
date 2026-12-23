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


def main() -> None:
    _load_project_env()
    host = os.getenv("WINDOWS_SENDER_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("WINDOWS_SENDER_PORT", "5034"))
    token = os.getenv("WINDOWS_SENDER_TOKEN", "").strip()
    if host.lower() not in {"127.0.0.1", "localhost", "::1"} and not token:
        raise RuntimeError(
            f"WINDOWS_SENDER_TOKEN must be set when binding non-loopback host {host!r}"
        )
    require_expected_title = os.getenv("WINDOWS_SENDER_ALLOW_UNVERIFIED", "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }
    app = create_sender_app(
        Win32UIABackend(),
        api_token=token,
        require_expected_title=require_expected_title,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
