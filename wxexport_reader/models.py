"""Data models and configuration for the local wxexport_reader HTTP service."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def default_cache_dir() -> Path:
    """Return per-user local cache directory for decrypted DBs and wxexport key cache."""
    override = os.getenv("WXEXPORT_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        local_app_data = os.getenv("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "Hermes" / "wxexport-reader"
        return Path.home() / "AppData" / "Local" / "Hermes" / "wxexport-reader"
    return Path.home() / ".cache" / "hermes" / "wxexport-reader"


@dataclass(frozen=True)
class ReaderConfig:
    """Runtime settings for wxexport_reader (read-only access to original WeChat data)."""

    host: str = "127.0.0.1"
    port: int = 5035
    wechat_root: Optional[Path] = None
    account: Optional[str] = None
    cache_dir: Path = default_cache_dir()
    min_refresh_interval_s: float = 0.25
    cleanup_plain_on_stop: bool = False

    @classmethod
    def from_env(cls) -> "ReaderConfig":
        host = os.getenv("WXEXPORT_READER_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("WXEXPORT_READER_PORT", "5035"))
        root_raw = os.getenv("WXEXPORT_WECHAT_ROOT", "").strip()
        account_raw = os.getenv("WXEXPORT_ACCOUNT", "").strip()
        min_refresh_ms = float(os.getenv("WXEXPORT_MIN_REFRESH_MS", "250"))
        cleanup_raw = os.getenv("WXEXPORT_CLEANUP_ON_STOP", "").strip().lower()
        return cls(
            host=host,
            port=port,
            wechat_root=Path(root_raw) if root_raw else None,
            account=account_raw or None,
            cache_dir=default_cache_dir(),
            min_refresh_interval_s=max(0.05, min_refresh_ms / 1000.0),
            cleanup_plain_on_stop=cleanup_raw in {"1", "true", "yes"},
        )


@dataclass(frozen=True)
class ReaderHealth:
    """Health snapshot exposed by wxexport backend / GET /health."""

    status: str  # "ok" | "waiting" | "degraded"
    wxid: str = ""
    self_wxid: str = ""
    client_version: str = ""
    wechat_running: bool = False
    database_ready: bool = False
    last_scan_at: Optional[str] = None
    error_code: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "status": self.status,
            "wxid": self.wxid,
            "client_version": self.client_version,
            "wechat_running": self.wechat_running,
            "database_ready": self.database_ready,
            "last_scan_at": self.last_scan_at,
        }
        if self.self_wxid:
            out["self_wxid"] = self.self_wxid
        if self.error_code:
            out["error_code"] = self.error_code
        if self.detail:
            out["detail"] = self.detail
        return out
