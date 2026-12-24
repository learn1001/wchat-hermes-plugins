"""Linux driver integrating local linux_reader/chatlog read backends and linux_sender X11 write service."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal, Optional

import httpx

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

logger = logging.getLogger(__name__)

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


class LinuxDriver:
    """Connects Bridge Core to Linux linux_reader (5037) / chatlog (5030) and linux_sender (5036)."""

    name = "linux"

    def __init__(
        self,
        *,
        read_backend: Literal["linux_reader", "chatlog"] = "linux_reader",
        reader_http_url: str = "http://127.0.0.1:5037",
        reader_poll_interval_ms: int = 800,
        chatlog_http_url: str = "http://127.0.0.1:5030",
        chatlog_poll_interval_ms: int = 800,
        sender_url: str = "http://127.0.0.1:5036",
        sender_token: str = "",
        my_wxid: str = "wxid_bot_test",
        display_name: str = "Hermes助手",
        aliases: Optional[list[str]] = None,
        subscribed_sessions: Optional[list[str]] = None,
        window_title_strict: bool = True,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.read_backend = read_backend
        self.reader_http_url = reader_http_url.rstrip("/")
        self.reader_poll_interval_s = max(0.15, reader_poll_interval_ms / 1000.0)
        self.chatlog_http_url = chatlog_http_url.rstrip("/")
        self.chatlog_poll_interval_s = max(0.15, chatlog_poll_interval_ms / 1000.0)
        self.sender_url = sender_url.rstrip("/")
        self.sender_token = sender_token.strip()
        self.my_wxid = my_wxid
        self.display_name = display_name
        self.aliases = aliases or [display_name]
        self.subscribed_sessions = list(subscribed_sessions or [])
        self.window_title_strict = window_title_strict
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=3.0),
            transport=http_transport,
            trust_env=False,
        )
        self._sub_task: Optional[asyncio.Task[None]] = None
        self._stopped = False
        self._realtime_connected = False
        self._poll_state: dict[str, dict[str, Any]] = {}

    async def start(self) -> None:
        self._stopped = False

    async def stop(self) -> None:
        self._stopped = True
        if self._sub_task and not self._sub_task.done():
            self._sub_task.cancel()
            try:
                await self._sub_task
            except asyncio.CancelledError:
                pass
        await self._http.aclose()

    def _sender_headers(self) -> dict[str, str]:
        return {"X-Sender-Token": self.sender_token} if self.sender_token else {}

    def _read_base_url(self) -> str:
        return self.reader_http_url if self.read_backend == "linux_reader" else self.chatlog_http_url

    def _poll_interval_s(self) -> float:
        return self.reader_poll_interval_s if self.read_backend == "linux_reader" else self.chatlog_poll_interval_s

    def _normalize_item(self, session_id: str, item: dict[str, Any]) -> NormalizedMessage:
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
            if self.read_backend == "linux_reader":
                r = await self._http.get(f"{self.reader_http_url}/health")
                if r.status_code == 200:
                    data = r.json()
                    read_ok = data.get("status") == "ok" and bool(data.get("database_ready"))
                    if not read_ok:
                        logger.warning(
                            "linux_reader degraded (%s): %s",
                            data.get("error_code") or data.get("status"),
                            data.get("detail") or "database not ready",
                        )
            else:
                r = await self._http.get(f"{self.chatlog_http_url}/api/v1/session", params={"limit": 1, "format": "json"})
                read_ok = r.status_code == 200
        except Exception as exc:
            if self.read_backend == "linux_reader":
                logger.warning("linux_reader health check failed (%s)", exc)
            read_ok = False

        send_ok = False
        desktop_locked = False
        try:
            sr = await self._http.get(f"{self.sender_url}/health")
            if sr.status_code == 200:
                sdata = sr.json()
                desktop_locked = bool(sdata.get("desktop_locked"))
                send_ok = (not desktop_locked) and bool(sdata.get("interactive")) and bool(sdata.get("wechat_running"))
        except Exception:
            send_ok = False

        return AccountStatus(
            platform="linux",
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
            },
        )

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"format": "json", "limit": limit}
        if keyword:
            params["keyword"] = keyword
        resp = await self._http.get(f"{self._read_base_url()}/api/v1/session", params=params)
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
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
        resp = await self._http.get(
            f"{self._read_base_url()}/api/v1/contact",
            params={"keyword": keyword, "format": "json"},
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
        return list(items or [])[:limit]

    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]:
        resp = await self._http.get(
            f"{self._read_base_url()}/api/v1/chatlog",
            params={"talker": session_id, "limit": limit, "offset": offset, "format": "json"},
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
        return [self._normalize_item(session_id, item) for item in (items or [])]

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
        resp = await self._http.get(
            f"{self._read_base_url()}/api/v1/chatroom",
            params={"keyword": session_id, "format": "json"},
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
        for room in items or []:
            if room.get("name") == session_id or room.get("userName") == session_id:
                return list(room.get("users") or [])
        return []

    async def subscribe_events(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        if self._sub_task and not self._sub_task.done():
            return
        self._sub_task = asyncio.create_task(self._poll_loop(on_message))

    @staticmethod
    def _poll_msg_key(msg: NormalizedMessage) -> str:
        if msg.platform_message_id:
            return f"id:{msg.platform_message_id}"
        return f"fb:{msg.timestamp}:{msg.sender_id}:{msg.content[:64]}"

    async def poll_once(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        max_seen_per_session = 500
        for sid in self.subscribed_sessions:
            msgs = await self.get_messages(sid, limit=50, offset=0)
            state = self._poll_state.get(sid)
            if state is None:
                order: deque[str] = deque()
                seen_set: set[str] = set()
                for m in msgs:
                    key = self._poll_msg_key(m)
                    if key not in seen_set:
                        seen_set.add(key)
                        order.append(key)
                self._poll_state[sid] = {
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

    async def _poll_loop(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        while not self._stopped:
            try:
                await self.poll_once(on_message)
                self._realtime_connected = True
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._realtime_connected = False
                logger.warning("Linux read backend poll error (%s)", exc)
            await asyncio.sleep(self._poll_interval_s())
        self._realtime_connected = False

    async def prepare_send_targets(self, targets: list[dict[str, str]]) -> dict[str, Any]:
        """Ask local linux_sender to auto-open/detach allowlisted chats at startup (non-fatal)."""
        if not targets:
            return {"prepared": True, "skipped": True, "results": []}
        auto_raw = os.getenv("LINUX_SENDER_AUTO_PREPARE", "true").strip().lower()
        if auto_raw in {"0", "false", "no", "off"}:
            return {"prepared": False, "skipped": True, "reason": "disabled_by_env", "results": []}
        try:
            resp = await self._http.post(
                f"{self.sender_url}/prepare",
                json={"targets": targets},
                headers=self._sender_headers(),
                timeout=httpx.Timeout(30.0, connect=3.0),
            )
            body = resp.json() if resp.content else {}
            if resp.status_code == 200:
                routes = [f"{r.get('expectedWindowTitle') or r.get('target')}={r.get('route')}" for r in (body.get("results") or [])]
                logger.info("Linux sender startup prepare finished: %s", ", ".join(routes) or "ok")
                return body
            logger.warning(
                "Linux sender startup prepare returned HTTP %s (%s)",
                resp.status_code,
                body.get("error_code") or body.get("detail") or resp.text[:160],
            )
            return {"prepared": False, "error_code": body.get("error_code") or f"HTTP_{resp.status_code}", "results": []}
        except Exception as exc:
            logger.warning("Linux sender startup prepare skipped (%s)", exc)
            return {"prepared": False, "error_code": "LINUX_SENDER_PREPARE_ERROR", "detail": str(exc), "results": []}

    async def verify_and_send_text(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        text: str,
    ) -> DriverSendOutcome:
        payload: dict[str, Any] = {"target": search_target, "text": text}
        if expected_window_title and self.window_title_strict:
            payload["expectedWindowTitle"] = expected_window_title
        try:
            resp = await self._http.post(
                f"{self.sender_url}/send",
                json=payload,
                headers=self._sender_headers(),
                timeout=httpx.Timeout(25.0, connect=3.0),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="LINUX_SENDER_UNREACHABLE",
                error_message=str(exc),
            )
        except httpx.RequestError as exc:
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="LINUX_SENDER_TIMEOUT_UNKNOWN",
                error_message=str(exc),
            )

        try:
            body = resp.json()
        except Exception:
            body = {"detail": resp.text}

        if resp.status_code == 200 and body.get("executed") is True:
            return DriverSendOutcome(executed=True)

        if (
            body.get("executed") is None
            or body.get("error_code") == "UI_STATE_UNKNOWN"
            or (resp.status_code >= 500 and resp.status_code != 503)
        ):
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code=str(body.get("error_code") or f"HTTP_{resp.status_code}"),
                error_message=str(body.get("detail") or resp.text)[:240],
            )

        return DriverSendOutcome(
            executed=False,
            retryable=resp.status_code in {503},
            error_code=str(body.get("error_code") or f"HTTP_{resp.status_code}"),
            error_message=str(body.get("detail") or resp.text)[:240],
        )

    async def verify_and_send_file(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        file_path: str,
    ) -> DriverSendOutcome:
        _ = session_id
        payload: dict[str, Any] = {"target": search_target, "filePath": file_path}
        if expected_window_title and self.window_title_strict:
            payload["expectedWindowTitle"] = expected_window_title
        try:
            resp = await self._http.post(
                f"{self.sender_url}/send-file",
                json=payload,
                headers=self._sender_headers(),
                timeout=httpx.Timeout(30.0, connect=3.0),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="LINUX_SENDER_UNREACHABLE",
                error_message=str(exc),
            )
        except httpx.RequestError as exc:
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="LINUX_SENDER_TIMEOUT_UNKNOWN",
                error_message=str(exc),
            )

        try:
            body = resp.json()
        except Exception:
            body = {"detail": resp.text}

        if resp.status_code == 200 and body.get("executed") is True:
            return DriverSendOutcome(executed=True)

        if (
            body.get("executed") is None
            or body.get("error_code") == "UI_STATE_UNKNOWN"
            or (resp.status_code >= 500 and resp.status_code not in {501, 503})
        ):
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code=str(body.get("error_code") or f"HTTP_{resp.status_code}"),
                error_message=str(body.get("detail") or resp.text)[:240],
            )

        return DriverSendOutcome(
            executed=False,
            retryable=resp.status_code in {503},
            error_code=str(body.get("error_code") or f"HTTP_{resp.status_code}"),
            error_message=str(body.get("detail") or resp.text)[:240],
        )
