"""Run local Windows wxexport_reader HTTP service (`python -m wxexport_reader`)."""

from __future__ import annotations

import uvicorn

from wxexport_reader.backend import LiveWxExportBackend
from wxexport_reader.models import ReaderConfig
from wxexport_reader.server import create_reader_app

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def main() -> None:
    cfg = ReaderConfig.from_env()
    if cfg.host.lower() not in _LOOPBACK_HOSTS:
        raise RuntimeError(
            f"wxexport_reader only binds loopback addresses (127.0.0.1/localhost/::1); refused host={cfg.host!r}"
        )
    backend = LiveWxExportBackend(cfg)
    app = create_reader_app(backend)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
