"""Configuration loading and validation for Bridge Core."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from bridge_core.models import SessionBinding


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 18790
    db_path: str = "./data/bridge.db"
    audit_log_dir: str = "./logs/audit"


class MacOSDriverConfig(BaseModel):
    weflow_http_url: str = "http://127.0.0.1:5031"
    weflow_ws_url: str = "ws://127.0.0.1:5032"
    wechatbridge_url: str = "http://127.0.0.1:5033"
    wechatbridge_token: str = ""
    window_title_strict: bool = True


class WindowsDriverConfig(BaseModel):
    wxexport_poll_interval_ms: int = 800
    wait_wechat_interval_ms: int = 2500
    wechat_root: str = ""
    account: str = ""
    window_title_strict: bool = True
    detached_only: bool = False
    idle_threshold_ms: int = 1200
    idle_wait_max_ms: int = 6000
    restore_focus: bool = True
    restore_clipboard: bool = True
    auto_prepare: bool = True


class LinuxDriverConfig(BaseModel):
    read_backend: Literal["linux_reader", "chatlog"] = "linux_reader"
    reader_http_url: str = "http://127.0.0.1:5037"
    reader_poll_interval_ms: int = 800
    chatlog_http_url: str = "http://127.0.0.1:5030"
    chatlog_poll_interval_ms: int = 800
    sender_url: str = "http://127.0.0.1:5036"
    sender_token: str = ""
    window_title_strict: bool = True


class DriverConfig(BaseModel):
    type: str = "synthetic"
    macos: MacOSDriverConfig = Field(default_factory=MacOSDriverConfig)
    windows: WindowsDriverConfig = Field(default_factory=WindowsDriverConfig)
    linux: LinuxDriverConfig = Field(default_factory=LinuxDriverConfig)


class SendPolicyConfig(BaseModel):
    ack_timeout_seconds: float = 15.0
    ui_send_cooldown_ms: int = 400
    allow_file_roots: list[str] = Field(default_factory=list)


class BridgeConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    driver: DriverConfig = Field(default_factory=DriverConfig)
    send_policy: SendPolicyConfig = Field(default_factory=SendPolicyConfig)
    sessions: list[SessionBinding] = Field(default_factory=list)
    api_token: str = ""
    my_wxid: str = "wxid_bot_test"
    my_display_name: str = "Hermes助手"
    my_aliases: list[str] = Field(default_factory=list)


def validate_sessions(sessions: list[SessionBinding]) -> None:
    """Ensure session_id and search_target uniqueness so search-based sending cannot misroute."""
    seen_ids: set[str] = set()
    search_targets: dict[str, str] = {}
    for binding in sessions:
        if binding.session_id in seen_ids:
            raise ValueError(f"Duplicate session_id in sessions config: {binding.session_id}")
        seen_ids.add(binding.session_id)

        target_key = binding.search_target.strip().lower()
        if not target_key:
            raise ValueError(f"Empty search_target for session_id: {binding.session_id}")
        if target_key in search_targets and search_targets[target_key] != binding.session_id:
            raise ValueError(
                f"Ambiguous search_target {binding.search_target!r} shared by "
                f"{search_targets[target_key]} and {binding.session_id}"
            )
        search_targets[target_key] = binding.session_id


def load_bridge_config(
    bridge_yaml: Optional[Path] = None,
    sessions_yaml: Optional[Path] = None,
    env_file: Optional[Path] = None,
) -> BridgeConfig:
    """Load Bridge Core YAML configs and .env overrides."""
    project_root = Path(__file__).resolve().parent.parent
    env_path = env_file or Path(os.getenv("WCHAT_ENV_FILE", str(project_root / ".env")))
    if env_path.exists():
        load_dotenv(env_path, override=False)

    bridge_path = bridge_yaml or Path(
        os.getenv("WCHAT_BRIDGE_CONFIG", str(project_root / "config" / "bridge.yaml"))
    )
    sessions_path = sessions_yaml or Path(
        os.getenv("WCHAT_SESSIONS_CONFIG", str(project_root / "config" / "sessions.yaml"))
    )

    bridge_raw = yaml.safe_load(bridge_path.read_text(encoding="utf-8")) if bridge_path.exists() else {}
    sessions_raw = yaml.safe_load(sessions_path.read_text(encoding="utf-8")) if sessions_path.exists() else {}

    bindings = [SessionBinding(**item) for item in (sessions_raw or {}).get("sessions", [])]
    validate_sessions(bindings)

    cfg = BridgeConfig(
        **(bridge_raw or {}),
        sessions=bindings,
        api_token=os.getenv("BRIDGE_API_TOKEN", "").strip(),
        my_wxid=os.getenv("MY_WXID", "wxid_bot_test").strip() or "wxid_bot_test",
        my_display_name=os.getenv("WEIXIN_BRIDGE_BOT_NAME", "Hermes助手").strip() or "Hermes助手",
        my_aliases=[
            item.strip()
            for item in os.getenv("WEIXIN_BRIDGE_BOT_ALIASES", "").split(",")
            if item.strip()
        ],
    )
    if os.getenv("WCHAT_DRIVER_TYPE"):
        cfg.driver.type = os.environ["WCHAT_DRIVER_TYPE"].strip()
    if os.getenv("WCHAT_DB_PATH"):
        cfg.server.db_path = os.environ["WCHAT_DB_PATH"].strip()
    if os.getenv("WCHAT_AUDIT_DIR"):
        cfg.server.audit_log_dir = os.environ["WCHAT_AUDIT_DIR"].strip()
    if os.getenv("BRIDGE_ALLOW_FILE_ROOTS"):
        raw_roots = os.environ["BRIDGE_ALLOW_FILE_ROOTS"].replace(",", os.pathsep)
        extra_roots = [item.strip() for item in raw_roots.split(os.pathsep) if item.strip()]
        if extra_roots:
            cfg.send_policy.allow_file_roots = list(dict.fromkeys([*cfg.send_policy.allow_file_roots, *extra_roots]))
    if os.getenv("WECHATBRIDGE_API_TOKEN"):
        cfg.driver.macos.wechatbridge_token = os.environ["WECHATBRIDGE_API_TOKEN"].strip()
    if os.getenv("WXEXPORT_WECHAT_ROOT"):
        cfg.driver.windows.wechat_root = os.environ["WXEXPORT_WECHAT_ROOT"].strip()
    if os.getenv("WXEXPORT_ACCOUNT"):
        cfg.driver.windows.account = os.environ["WXEXPORT_ACCOUNT"].strip()
    if os.getenv("WXEXPORT_POLL_INTERVAL_MS"):
        try:
            cfg.driver.windows.wxexport_poll_interval_ms = int(os.environ["WXEXPORT_POLL_INTERVAL_MS"].strip())
        except ValueError:
            pass
    if os.getenv("WINDOWS_WAIT_WECHAT_INTERVAL_MS"):
        try:
            cfg.driver.windows.wait_wechat_interval_ms = int(os.environ["WINDOWS_WAIT_WECHAT_INTERVAL_MS"].strip())
        except ValueError:
            pass
    if os.getenv("WINDOWS_SENDER_ALLOW_UNVERIFIED"):
        raw = os.environ["WINDOWS_SENDER_ALLOW_UNVERIFIED"].strip().lower()
        if raw in {"1", "true", "yes"}:
            cfg.driver.windows.window_title_strict = False
    if os.getenv("WINDOWS_SENDER_DETACHED_ONLY"):
        raw = os.environ["WINDOWS_SENDER_DETACHED_ONLY"].strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            cfg.driver.windows.detached_only = True
        elif raw in {"0", "false", "no", "off"}:
            cfg.driver.windows.detached_only = False
    if os.getenv("WINDOWS_SENDER_IDLE_THRESHOLD_MS"):
        try:
            cfg.driver.windows.idle_threshold_ms = int(os.environ["WINDOWS_SENDER_IDLE_THRESHOLD_MS"].strip())
        except ValueError:
            pass
    if os.getenv("WINDOWS_SENDER_IDLE_WAIT_MAX_MS"):
        try:
            cfg.driver.windows.idle_wait_max_ms = int(os.environ["WINDOWS_SENDER_IDLE_WAIT_MAX_MS"].strip())
        except ValueError:
            pass
    if os.getenv("WINDOWS_SENDER_RESTORE_FOCUS"):
        raw = os.environ["WINDOWS_SENDER_RESTORE_FOCUS"].strip().lower()
        if raw in {"0", "false", "no", "off"}:
            cfg.driver.windows.restore_focus = False
        elif raw in {"1", "true", "yes", "on"}:
            cfg.driver.windows.restore_focus = True
    if os.getenv("WINDOWS_SENDER_RESTORE_CLIPBOARD"):
        raw = os.environ["WINDOWS_SENDER_RESTORE_CLIPBOARD"].strip().lower()
        if raw in {"0", "false", "no", "off"}:
            cfg.driver.windows.restore_clipboard = False
        elif raw in {"1", "true", "yes", "on"}:
            cfg.driver.windows.restore_clipboard = True
    if os.getenv("WINDOWS_SENDER_AUTO_PREPARE"):
        raw = os.environ["WINDOWS_SENDER_AUTO_PREPARE"].strip().lower()
        if raw in {"0", "false", "no", "off"}:
            cfg.driver.windows.auto_prepare = False
        elif raw in {"1", "true", "yes", "on"}:
            cfg.driver.windows.auto_prepare = True
    if os.getenv("LINUX_SENDER_TOKEN"):
        cfg.driver.linux.sender_token = os.environ["LINUX_SENDER_TOKEN"].strip()
    if os.getenv("LINUX_SENDER_URL"):
        cfg.driver.linux.sender_url = os.environ["LINUX_SENDER_URL"].strip()
    if os.getenv("WCHAT_LINUX_READ_BACKEND"):
        lrb = os.environ["WCHAT_LINUX_READ_BACKEND"].strip().lower()
        if lrb in {"linux_reader", "chatlog"}:
            cfg.driver.linux.read_backend = lrb  # type: ignore[assignment]
    if os.getenv("LINUX_READER_HTTP_URL"):
        cfg.driver.linux.reader_http_url = os.environ["LINUX_READER_HTTP_URL"].strip()
    if os.getenv("LINUX_READER_POLL_INTERVAL_MS"):
        try:
            cfg.driver.linux.reader_poll_interval_ms = int(os.environ["LINUX_READER_POLL_INTERVAL_MS"].strip())
        except ValueError:
            pass
    if os.getenv("LINUX_CHATLOG_HTTP_URL"):
        cfg.driver.linux.chatlog_http_url = os.environ["LINUX_CHATLOG_HTTP_URL"].strip()
    return cfg
