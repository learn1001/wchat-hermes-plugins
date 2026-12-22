"""Run Bridge Core HTTP/WebSocket server (`python -m bridge_core`)."""

from __future__ import annotations

import uvicorn

from bridge_core.app import create_app
from bridge_core.config import load_bridge_config


def main() -> None:
    cfg = load_bridge_config()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level="info")


if __name__ == "__main__":
    main()
