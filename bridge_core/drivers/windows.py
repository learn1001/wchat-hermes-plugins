"""Single-process embedded Windows driver hosting wxexport reader and Win32/UIA sender inside Bridge Core."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from bridge_core.drivers._weflow_common import (
    chat_type_for_session,
    is_self_sender,
)
from bridge_core.models import (
    AccountStatus,
    DriverSendOutcome,
    MessageKind,
    NormalizedMessage,
)
from windows_sender.backend import Win32UIABackend, WindowsDesktopBackend
from windows_sender.executor import (
    execute_windows_prepare,
    execute_windows_send,
    execute_windows_send_file,
)
from wxexport_reader.backend import LiveWxExportBackend, WxExportBackend
from wxexport_reader.models import ReaderConfig, ReaderHealth, default_cache_dir

logger = logging.getLogger(__name__)

LifecycleCallback = Callable[[bool, str, str], Awaitable[None]]

_WECHAT_RAW_KIND_MAP = {
    1: MessageKind.TEXT,
    3: MessageKind.IMAGE,
    34: MessageKind.VOICE,
    43: MessageKind.VIDEO,
    47: MessageKind.EMOJI,
    49: MessageKind.LINK,
    10000: MessageKind.SYSTEM,
    10002: MessageKind.RECALL,
}


def _parse_iso_or_epoch_ts(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v // 1000 if v > 10_000_000_000 else v
    text = str(raw or "").strip()
    if not text:
        return 0
    if text.isdigit():
        v = int(text)
        return v // 1000 if v > 10_000_000_000 else v
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


class WindowsDriver:
    """Embedded Windows driver running wxexport reader + Win32/UIA sender in-process inside Bridge Core.

    When WeChat (Weixin.exe) is not running or not logged in, enters a quiet ``waiting_for_wechat``
    lifecycle state and automatically recovers once WeChat launches or restarts.
    """

    name = "windows"

    def __init__(
        self,
        *,
        wxexport_poll_interval_ms: int = 800,
        wait_wechat_interval_ms: int = 2500,
        wechat_root: Optional[Path] = None,
        account: Optional[str] = None,
        my_wxid: str = "wxid_bot_test",
        display_name: str = "Hermes助手",
        aliases: Optional[list[str]] = None,
        subscribed_sessions: Optional[list[str]] = None,
        window_title_strict: bool = True,
        detached_only: bool = False,
        idle_threshold_ms: int = 1200,
        idle_wait_max_ms: int = 6000,
        restore_focus: bool = True,
        restore_clipboard: bool = True,
        auto_prepare: bool = True,
        reader_backend: Optional[WxExportBackend] = None,
        sender_backend: Optional[WindowsDesktopBackend] = None,
    ) -> None:
        self.wxexport_poll_interval_s = max(0.15, wxexport_poll_interval_ms / 1000.0)
        self.wait_wechat_interval_s = max(0.25, wait_wechat_interval_ms / 1000.0)
        self.my_wxid = my_wxid
        self.display_name = display_name
        self.aliases = aliases or [display_name]
        self.subscribed_sessions = list(subscribed_sessions or [])
        self.window_title_strict = window_title_strict
        self.detached_only = detached_only
        self.auto_prepare = auto_prepare

        self._reader_config = ReaderConfig(
            wechat_root=wechat_root,
            account=account or None,
            cache_dir=default_cache_dir(),
        )
        self._reader: Optional[WxExportBackend] = reader_backend
        self._sender: Optional[WindowsDesktopBackend] = sender_backend
        self._sender_init_error: Optional[str] = None
        self._sender_options = {
            "idle_threshold_ms": max(0, int(idle_threshold_ms)),
            "idle_wait_max_ms": max(0, int(idle_wait_max_ms)),
            "restore_focus": bool(restore_focus),
            "restore_clipboard": bool(restore_clipboard),
        }

        self._ui_lock: Optional[asyncio.Lock] = None
        self._sub_task: Optional[asyncio.Task[None]] = None
        self._stopped = False
        self._realtime_connected = False
        self._ready = False
        self._wechat_running = False
        self._lifecycle_state = "waiting_for_wechat"
        self._lifecycle_detail = "Waiting for WeChat process (Weixin.exe) to start and log in"
        self._lifecycle_cb: Optional[LifecycleCallback] = None
        self._wxexport_poll_state: dict[str, dict[str, Any]] = {}

    def _get_ui_lock(self) -> asyncio.Lock:
        if self._ui_lock is None:
            self._ui_lock = asyncio.Lock()
        return self._ui_lock

    def _get_reader(self) -> WxExportBackend:
        if self._reader is None:
            self._reader = LiveWxExportBackend(self._reader_config)
        return self._reader

    def _get_sender(self) -> Optional[WindowsDesktopBackend]:
        if self._sender is not None:
            return self._sender
        if sys.platform != "win32":
            self._sender_init_error = "Win32UIABackend requires Windows"
            return None
        try:
            self._sender = Win32UIABackend(**self._sender_options)
            self._sender_init_error = None
            return self._sender
        except Exception as exc:
            self._sender_init_error = str(exc)
            logger.warning("Embedded Windows sender unavailable: %s", exc)
            return None

    def set_lifecycle_callback(self, callback: Optional[LifecycleCallback]) -> None:
        self._lifecycle_cb = callback

    def get_lifecycle_info(self) -> dict[str, Any]:
        return {
            "state": self._lifecycle_state,
            "wechat_running": self._wechat_running,
            "detail": self._lifecycle_detail,
        }

    async def start(self) -> None:
        self._stopped = False
        # Probe once on startup (non-fatal): if WeChat isn't running yet, stay in waiting_for_wechat.
        try:
            health = await asyncio.to_thread(self._get_reader().health)
            self._apply_reader_health_snapshot(health)
        except Exception as exc:
            self._ready = False
            self._wechat_running = False
            self._lifecycle_state = "waiting_for_wechat"
            self._lifecycle_detail = str(exc)[:240]

    async def stop(self) -> None:
        self._stopped = True
        if self._sub_task and not self._sub_task.done():
            self._sub_task.cancel()
            try:
                await self._sub_task
            except asyncio.CancelledError:
                pass
            self._sub_task = None
        if self._reader is not None:
            try:
                await asyncio.to_thread(self._reader.close)
            except Exception:
                pass

    def _apply_reader_health_snapshot(self, health: ReaderHealth) -> None:
        self._wechat_running = bool(getattr(health, "wechat_running", False) or health.database_ready)
        if health.database_ready:
            if health.self_wxid and self.my_wxid == "wxid_bot_test":
                self.my_wxid = health.self_wxid
            self._lifecycle_state = "ready"
            self._lifecycle_detail = f"WeChat 4.x ready ({health.self_wxid or health.wxid or self.my_wxid})"
        elif health.status == "waiting":
            self._lifecycle_state = "waiting_for_wechat"
            self._lifecycle_detail = health.detail or "Waiting for WeChat process (Weixin.exe) to start and log in"
        else:
            self._lifecycle_state = "degraded"
            self._lifecycle_detail = health.detail or health.error_code or "wxexport backend degraded"

    def _normalize_chatlog_item(self, session_id: str, item: dict[str, Any]) -> NormalizedMessage:
        raw_type_full = int(item.get("type") if item.get("type") is not None else 1)
        base_type = raw_type_full & 0xFFFFFFFF
        sub_type = int(item.get("subType") or ((raw_type_full >> 32) & 0xFFFFFFFF) or 0)
        ts = _parse_iso_or_epoch_ts(item.get("time") or item.get("createTime") or item.get("timestamp"))
        seq_val = int(item.get("seq") or 0)
        sender_id = str(item.get("sender") or item.get("senderUsername") or session_id).strip()
        is_self = bool(item.get("isSelf")) or is_self_sender(sender_id, self.my_wxid)
        local_id = int(item.get("localId")) if item.get("localId") is not None else None
        raw_id = item.get("id") or item.get("serverId")
        if raw_id not in (None, "", 0, "0"):
            svr_id = str(raw_id).strip()
        elif local_id is not None:
            svr_id = f"local_{local_id}_{ts}"
        else:
            svr_id = str(seq_val or "")

        reply_to_id = str(item.get("replyToId") or item.get("reply_to_id") or "").strip() or None
        if base_type == 49 and (sub_type == 57 or reply_to_id):
            kind = MessageKind.REPLY
        elif base_type == 49 and sub_type == 6:
            kind = MessageKind.FILE
        else:
            kind = _WECHAT_RAW_KIND_MAP.get(base_type, MessageKind.OTHER)

        attachments: list[dict[str, Any]] = []
        quoted_sender = str(item.get("quotedSender") or "").strip()
        quoted_content = str(item.get("quotedContent") or "").strip()
        if quoted_sender or quoted_content or reply_to_id:
            attachments.append(
                {
                    "type": "quote",
                    "reply_to_id": reply_to_id or "",
                    "sender": quoted_sender,
                    "content": quoted_content,
                }
            )

        return NormalizedMessage(
            session_id=session_id,
            chat_type=chat_type_for_session(session_id),
            platform_message_id=svr_id,
            local_id=local_id,
            sort_seq=seq_val or ts * 1000,
            timestamp=ts,
            sender_id=sender_id,
            sender_name=item.get("senderName") or None,
            is_self=is_self,
            kind=kind,
            content=str(item.get("content") or ""),
            raw_type=base_type,
            reply_to_id=reply_to_id,
            attachments=attachments,
        )

    async def get_account_status(self) -> AccountStatus:
        read_ok = False
        try:
            health = await asyncio.to_thread(self._get_reader().health)
            self._apply_reader_health_snapshot(health)
            read_ok = health.status == "ok" and bool(health.database_ready)
        except Exception as exc:
            self._lifecycle_state = "degraded"
            self._lifecycle_detail = str(exc)[:240]
            read_ok = False

        send_ok = False
        desktop_locked = False
        sender = self._get_sender()
        if sender is not None:
            try:
                dstate = await asyncio.to_thread(sender.check_desktop_state)
                desktop_locked = bool(dstate.desktop_locked)
                send_ok = (not desktop_locked) and bool(dstate.interactive) and bool(dstate.wechat_running)
                if dstate.wechat_running:
                    self._wechat_running = True
            except Exception:
                send_ok = False

        return AccountStatus(
            platform="windows",
            online=read_ok,
            wxid=self.my_wxid,
            display_name=self.display_name,
            aliases=self.aliases,
            capabilities={
                "read_history": read_ok,
                "realtime_push": self._realtime_connected,
                "send_text": send_ok,
                "desktop_unlocked": not desktop_locked,
                "send_file": send_ok,
                "window_title_check": self.window_title_strict,
                "embedded_single_process": True,
            },
        )

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        items = await asyncio.to_thread(self._get_reader().list_sessions, keyword=keyword, limit=limit)
        out: list[dict[str, Any]] = []
        kw = keyword.lower().strip()
        for row in items or []:
            uname = str(row.get("userName") or row.get("username") or "")
            dname = str(row.get("nickName") or row.get("displayName") or uname)
            if kw and kw not in uname.lower() and kw not in dname.lower():
                continue
            out.append({"username": uname, "displayName": dname, "lastTimestamp": _parse_iso_or_epoch_ts(row.get("nTime"))})
        return out[:limit]

    async def list_contacts(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        items = await asyncio.to_thread(self._get_reader().list_contacts, keyword=keyword, limit=limit)
        return list(items or [])[:limit]

    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]:
        items = await asyncio.to_thread(self._get_reader().get_chatlog, session_id, limit=limit, offset=offset)
        return [self._normalize_chatlog_item(session_id, item) for item in (items or [])]

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
        rooms = await asyncio.to_thread(self._get_reader().get_chatroom, keyword=session_id)
        for room in rooms or []:
            if room.get("name") == session_id or room.get("userName") == session_id:
                return list(room.get("users") or [])
        return []

    async def subscribe_events(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        if self._sub_task and not self._sub_task.done():
            return
        self._sub_task = asyncio.create_task(self._wxexport_poll_loop(on_message))

    @staticmethod
    def _poll_msg_key(msg: NormalizedMessage) -> str:
        if msg.platform_message_id:
            return f"id:{msg.platform_message_id}"
        return f"fb:{msg.timestamp}:{msg.sender_id}:{msg.content[:64]}"

    async def _poll_sessions_once(
        self,
        poll_state: dict[str, dict[str, Any]],
        on_message: Callable[[NormalizedMessage], Awaitable[None]],
    ) -> None:
        max_seen_per_session = 500
        for sid in self.subscribed_sessions:
            msgs = await self.get_messages(sid, limit=50, offset=0)
            state = poll_state.get(sid)
            if state is None:
                order: deque[str] = deque()
                seen_set: set[str] = set()
                for m in msgs:
                    key = self._poll_msg_key(m)
                    if key not in seen_set:
                        seen_set.add(key)
                        order.append(key)
                poll_state[sid] = {
                    "seen": seen_set,
                    "order": order,
                    "seed_ts": max((m.timestamp for m in msgs), default=0),
                }
                continue

            seen_set = state["seen"]
            order = state["order"]
            seed_ts = int(state["seed_ts"])
            fresh = [
                m
                for m in msgs
                if self._poll_msg_key(m) not in seen_set
                and (seed_ts <= 0 or m.timestamp >= seed_ts - 60)
            ]
            fresh.sort(key=lambda m: (m.timestamp, m.sort_seq, m.platform_message_id))
            for msg in fresh:
                key = self._poll_msg_key(msg)
                seen_set.add(key)
                order.append(key)
                while len(order) > max_seen_per_session:
                    evicted = order.popleft()
                    seen_set.discard(evicted)
                await on_message(msg)

    async def poll_wxexport_once(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> bool:
        """Single lifecycle-aware poll tick. Returns True when WeChat is ready, False while waiting."""
        health = await asyncio.to_thread(self._get_reader().health)
        self._apply_reader_health_snapshot(health)

        if not health.database_ready:
            self._realtime_connected = False
            if self._ready:
                self._ready = False
                self._wxexport_poll_state.clear()
                logger.info(
                    "WeChat offline (%s); Bridge Core switched to %s and will keep waiting",
                    health.error_code or health.status,
                    self._lifecycle_state,
                )
                if callable(self._lifecycle_cb):
                    try:
                        await self._lifecycle_cb(False, self._lifecycle_state, self._lifecycle_detail)
                    except Exception as exc:
                        logger.debug("Lifecycle offline callback error: %s", exc)
            return False

        became_ready = not self._ready
        if became_ready:
            self._ready = True
            logger.info("WeChat process & database ready (%s); activating Bridge Core sync", self._lifecycle_detail)
            if callable(self._lifecycle_cb):
                try:
                    await self._lifecycle_cb(True, "ready", self._lifecycle_detail)
                except Exception as exc:
                    logger.warning("Lifecycle ready callback error: %s", exc)

        await self._poll_sessions_once(self._wxexport_poll_state, on_message)
        self._realtime_connected = True
        return True

    async def _wxexport_poll_loop(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        while not self._stopped:
            is_ready = False
            try:
                is_ready = await self.poll_wxexport_once(on_message)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._realtime_connected = False
                logger.warning("Embedded wxexport poll error (%s)", exc)
            delay = self.wxexport_poll_interval_s if is_ready else self.wait_wechat_interval_s
            await asyncio.sleep(delay)
        self._realtime_connected = False

    async def prepare_send_targets(self, targets: list[dict[str, str]]) -> dict[str, Any]:
        """Auto-open/detach allowlisted chats in-process via embedded Win32/UIA backend (non-fatal)."""
        if not targets:
            return {"prepared": True, "skipped": True, "results": []}
        auto_raw = os.getenv("WINDOWS_SENDER_AUTO_PREPARE", "").strip().lower()
        if auto_raw in {"0", "false", "no", "off"} or (not auto_raw and not self.auto_prepare):
            return {"prepared": False, "skipped": True, "reason": "disabled", "results": []}
        sender = self._get_sender()
        if sender is None:
            return {
                "prepared": False,
                "error_code": "WINDOWS_SENDER_UNAVAILABLE",
                "detail": self._sender_init_error or "Embedded Windows sender unavailable",
                "results": [],
            }
        try:
            async with self._get_ui_lock():
                status_code, body = await asyncio.to_thread(execute_windows_prepare, sender, targets)
            if status_code == 200:
                routes = [
                    f"{r.get('expectedWindowTitle') or r.get('target')}={r.get('route')}"
                    for r in (body.get("results") or [])
                ]
                logger.info("Embedded Windows sender prepare finished: %s", ", ".join(routes) or "ok")
                return body
            logger.info(
                "Embedded Windows sender prepare deferred (status=%s, code=%s): %s",
                status_code,
                body.get("error_code"),
                body.get("detail"),
            )
            return body
        except Exception as exc:
            logger.warning("Embedded Windows sender prepare skipped (%s)", exc)
            return {"prepared": False, "error_code": "WINDOWS_SENDER_PREPARE_ERROR", "detail": str(exc), "results": []}

    async def verify_and_send_text(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        text: str,
    ) -> DriverSendOutcome:
        _ = session_id
        sender = self._get_sender()
        if sender is None:
            return DriverSendOutcome(
                executed=False,
                retryable=False,
                error_code="WINDOWS_SENDER_UNAVAILABLE",
                error_message=self._sender_init_error or "Embedded Windows sender unavailable",
            )
        expected = expected_window_title if self.window_title_strict else None
        try:
            async with self._get_ui_lock():
                status_code, body = await asyncio.to_thread(
                    execute_windows_send,
                    sender,
                    target=search_target,
                    text=text,
                    expected_window_title=expected,
                    require_expected_title=self.window_title_strict,
                    detached_only=self.detached_only,
                )
        except Exception as exc:
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="WINDOWS_SENDER_EXCEPTION_UNKNOWN",
                error_message=str(exc)[:240],
            )

        if status_code == 200 and body.get("executed") is True:
            return DriverSendOutcome(executed=True)

        if (
            body.get("executed") is None
            or body.get("error_code") == "UI_STATE_UNKNOWN"
            or (status_code >= 500 and status_code != 503)
        ):
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code=str(body.get("error_code") or f"HTTP_{status_code}"),
                error_message=str(body.get("detail") or "send outcome uncertain")[:240],
            )

        return DriverSendOutcome(
            executed=False,
            retryable=(status_code == 503),
            error_code=str(body.get("error_code") or f"HTTP_{status_code}"),
            error_message=str(body.get("detail") or "send aborted")[:240],
        )

    async def verify_and_send_file(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        file_path: str,
    ) -> DriverSendOutcome:
        _ = session_id
        sender = self._get_sender()
        if sender is None:
            return DriverSendOutcome(
                executed=False,
                retryable=False,
                error_code="WINDOWS_SENDER_UNAVAILABLE",
                error_message=self._sender_init_error or "Embedded Windows sender unavailable",
            )
        expected = expected_window_title if self.window_title_strict else None
        try:
            async with self._get_ui_lock():
                status_code, body = await asyncio.to_thread(
                    execute_windows_send_file,
                    sender,
                    target=search_target,
                    file_path=file_path,
                    expected_window_title=expected,
                    require_expected_title=self.window_title_strict,
                    detached_only=self.detached_only,
                )
        except Exception as exc:
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="WINDOWS_SENDER_EXCEPTION_UNKNOWN",
                error_message=str(exc)[:240],
            )

        if status_code == 200 and body.get("executed") is True:
            return DriverSendOutcome(executed=True)

        if (
            body.get("executed") is None
            or body.get("error_code") == "UI_STATE_UNKNOWN"
            or (status_code >= 500 and status_code not in {501, 503})
        ):
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code=str(body.get("error_code") or f"HTTP_{status_code}"),
                error_message=str(body.get("detail") or "file send outcome uncertain")[:240],
            )

        return DriverSendOutcome(
            executed=False,
            retryable=(status_code == 503),
            error_code=str(body.get("error_code") or f"HTTP_{status_code}"),
            error_message=str(body.get("detail") or "file send aborted")[:240],
        )
