"""Run local Linux WeChat 4.x read-only HTTP server (`python -m linux_reader`)."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from linux_reader.backend import LiveLinuxReadBackend
from linux_reader.models import LinuxReaderConfig
from linux_reader.server import create_reader_app


def _load_project_env() -> None:
    project_root = Path(__file__).resolve().parent.parent
    env_path = Path(os.getenv("WCHAT_ENV_FILE", str(project_root / ".env")))
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def main() -> None:
    _load_project_env()
    cfg = LinuxReaderConfig.from_env()
    if cfg.host.lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError(
            f"linux_reader is strictly loopback-only (refused host={cfg.host!r}); "
            "bind 127.0.0.1 and expose only via authenticated Bridge Core"
        )
    app = create_reader_app(LiveLinuxReadBackend(cfg))
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
