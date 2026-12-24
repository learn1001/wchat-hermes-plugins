"""Configuration and health models for the local Linux WeChat 4.x read service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def default_cache_dir() -> Path:
    override = os.getenv("LINUX_READER_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    xdg_cache = os.getenv("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        return Path(xdg_cache) / "hermes" / "linux-reader"
    return Path.home() / ".cache" / "hermes" / "linux-reader"


@dataclass(frozen=True)
class LinuxReaderConfig:
    """Runtime settings for linux_reader (read-only access to original WeChat data)."""

    host: str = "127.0.0.1"
    port: int = 5037
    plain_dir: Optional[Path] = None
    wechat_root: Optional[Path] = None
    account: Optional[str] = None
    keys_file: Optional[Path] = None
    decrypt_cmd: str = ""
    cache_dir: Path = default_cache_dir()
    min_refresh_interval_s: float = 0.25

    @classmethod
    def from_env(cls) -> "LinuxReaderConfig":
        host = os.getenv("LINUX_READER_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("LINUX_READER_PORT", "5037"))
        plain_raw = os.getenv("LINUX_READER_PLAIN_DIR", "").strip()
        root_raw = os.getenv("LINUX_READER_WECHAT_ROOT", "").strip()
        account_raw = os.getenv("LINUX_READER_ACCOUNT", os.getenv("MY_WXID", "")).strip()
        keys_raw = os.getenv("LINUX_READER_KEYS_FILE", "").strip()
        decrypt_cmd = os.getenv("LINUX_READER_DECRYPT_CMD", "").strip()
        min_refresh_ms = float(os.getenv("LINUX_READER_MIN_REFRESH_MS", "250"))
        return cls(
            host=host,
            port=port,
            plain_dir=Path(plain_raw) if plain_raw else None,
            wechat_root=Path(root_raw) if root_raw else None,
            account=account_raw or None,
            keys_file=Path(keys_raw) if keys_raw else None,
            decrypt_cmd=decrypt_cmd,
            cache_dir=default_cache_dir(),
            min_refresh_interval_s=max(0.05, min_refresh_ms / 1000.0),
        )


@dataclass(frozen=True)
class LinuxReaderHealth:
    """Health snapshot exposed by GET /health."""

    status: str  # "ok" | "degraded"
    mode: str = "plain_dir"  # "plain_dir" | "decrypt_cmd" | "sqlcipher"
    wxid: str = ""
    self_wxid: str = ""
    database_ready: bool = False
    last_scan_at: Optional[str] = None
    error_code: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "status": self.status,
            "mode": self.mode,
            "wxid": self.wxid,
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
