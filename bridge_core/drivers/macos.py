"""macOS driver integrating weflow-api-cli-public (read/WS) and WeChatBridge-public (send)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Optional

import httpx
import websockets

from bridge_core.models import (
    AccountStatus,
    ChatType,
    DriverSendOutcome,
    MessageKind,
    NormalizedMessage,
)

logger = logging.getLogger(__name__)

_CHATLAB_KIND_MAP = {
    0: MessageKind.TEXT,
    1: MessageKind.IMAGE,
    2: MessageKind.VOICE,
    3: MessageKind.VIDEO,
    4: MessageKind.FILE,
    5: MessageKind.EMOJI,
    7: MessageKind.LINK,
    25: MessageKind.REPLY,
    80: MessageKind.SYSTEM,
    81: MessageKind.RECALL,
}


def chat_type_for_session(session_id: str) -> ChatType:
    return ChatType.GROUP if session_id.endswith("@chatroom") else ChatType.DM


class MacOSDriver:
    """Connects Bridge Core to local weflow-api-cli-public (5031/5032) and WeChatBridge-public (5033)."""

    name = "macos"

    def __init__(
        self,
        *,
        weflow_http_url: str,
        weflow_ws_url: str,
        wechatbridge_url: str,
        my_wxid: str,
        display_name: str = "Hermes助手",
        aliases: Optional[list[str]] = None,
        subscribed_sessions: Optional[list[str]] = None,
        window_title_strict: bool = True,
    ) -> None:
        self.weflow_http_url = weflow_http_url.rstrip("/")
        self.weflow_ws_url = weflow_ws_url
        self.wechatbridge_url = wechatbridge_url.rstrip("/")
        self.my_wxid = my_wxid
        self.display_name = display_name
        self.aliases = aliases or [display_name]
        self.subscribed_sessions = list(subscribed_sessions or [])
        self.window_title_strict = window_title_strict
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0))
        self._ws_task: Optional[asyncio.Task[None]] = None
        self._stopped = False
        self._ws_connected = False

    async def start(self) -> None:
        self._stopped = False

    async def stop(self) -> None:
        self._stopped = True
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        await self._http.aclose()

    def _is_self_sender(self, sender_id: str) -> bool:
        if not sender_id or not self.my_wxid:
            return False
        s = sender_id.lower()
        m = self.my_wxid.lower()
        return s == m or s.startswith(f"{m}_") or m.startswith(f"{s}_")

    def _normalize_ws_message(self, payload: dict[str, Any]) -> Optional[NormalizedMessage]:
        session_id = str(payload.get("sessionId") or "").strip()
        raw_msg = payload.get("message") or {}
        if not session_id or not isinstance(raw_msg, dict):
            return None
        sender_id = str(raw_msg.get("sender") or session_id).strip()
        msg_type_int = int(raw_msg.get("type") if raw_msg.get("type") is not None else 99)
        kind = _CHATLAB_KIND_MAP.get(msg_type_int, MessageKind.OTHER)
        ts = int(raw_msg.get("timestamp") or 0)
        svr_id = str(raw_msg.get("platformMessageId") or "").strip()
        content = str(raw_msg.get("content") or "")
        return NormalizedMessage(
            session_id=session_id,
            chat_type=chat_type_for_session(session_id),
            platform_message_id=svr_id,
            sort_seq=ts * 1000,
            timestamp=ts,
            sender_id=sender_id,
            is_self=self._is_self_sender(sender_id),
            kind=kind,
            content=content,
            raw_type=msg_type_int,
            reply_to_id=raw_msg.get("referencedPlatformMessageId"),
            url=raw_msg.get("url"),
        )

    async def get_account_status(self) -> AccountStatus:
        read_ok = False
        try:
            resp = await self._http.get(f"{self.weflow_http_url}/health")
            read_ok = resp.status_code == 200 and resp.json().get("status") == "ok"
        except Exception:
            read_ok = False
        return AccountStatus(
            platform="macos",
            online=read_ok,
            wxid=self.my_wxid,
            display_name=self.display_name,
            aliases=self.aliases,
            capabilities={
                "read_history": read_ok,
                "realtime_push": self._ws_connected,
                "send_text": True,
                "send_file": False,
                "window_title_check": self.window_title_strict,
            },
        )

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        resp = await self._http.get(
            f"{self.weflow_http_url}/api/v1/sessions",
            params={"keyword": keyword, "limit": limit},
        )
        resp.raise_for_status()
        return list(resp.json().get("sessions", []))

    async def list_contacts(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        resp = await self._http.get(
            f"{self.weflow_http_url}/api/v1/contacts",
            params={"keyword": keyword, "limit": limit},
        )
        resp.raise_for_status()
        return list(resp.json().get("contacts", []))

    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]:
        resp = await self._http.get(
            f"{self.weflow_http_url}/api/v1/messages",
            params={"talker": session_id, "limit": limit, "offset": offset, "chatlab": 1},
        )
        resp.raise_for_status()
        data = resp.json()
        members = {m.get("platformId"): m.get("groupNickname") or m.get("accountName") for m in data.get("members", [])}
        out: list[NormalizedMessage] = []
        for idx, item in enumerate(data.get("messages", [])):
            sender_id = str(item.get("sender") or "")
            ts = int(item.get("timestamp") or 0)
            msg_type = int(item.get("type") if item.get("type") is not None else 99)
            out.append(
                NormalizedMessage(
                    session_id=session_id,
                    chat_type=chat_type_for_session(session_id),
                    platform_message_id=str(item.get("platformMessageId") or f"idx_{offset + idx}"),
                    sort_seq=ts * 1000 + idx,
                    timestamp=ts,
                    sender_id=sender_id,
                    sender_name=members.get(sender_id),
                    is_self=self._is_self_sender(sender_id),
                    kind=_CHATLAB_KIND_MAP.get(msg_type, MessageKind.OTHER),
                    content=str(item.get("content") or ""),
                    raw_type=msg_type,
                    reply_to_id=item.get("referencedPlatformMessageId"),
                    url=item.get("url"),
                )
            )
        return out

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
        resp = await self._http.get(
            f"{self.weflow_http_url}/api/v1/messages",
            params={"talker": session_id, "limit": 1, "offset": 0, "chatlab": 1},
        )
        resp.raise_for_status()
        return list(resp.json().get("members", []))

    async def subscribe_events(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        if self._ws_task and not self._ws_task.done():
            return

        async def _loop() -> None:
            while not self._stopped:
                try:
                    async with websockets.connect(self.weflow_ws_url, ping_interval=20, ping_timeout=10) as ws:
                        self._ws_connected = True
                        if self.subscribed_sessions:
                            await ws.send(json.dumps({"type": "subscribe", "sessions": self.subscribed_sessions}))
                        else:
                            await ws.send(json.dumps({"type": "subscribe_all"}))
                        async for raw in ws:
                            if self._stopped:
                                break
                            try:
                                event = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if event.get("type") == "new_message":
                                normalized = self._normalize_ws_message(event)
                                if normalized:
                                    await on_message(normalized)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self._ws_connected = False
                    logger.warning("WeFlow WS disconnected (%s); reconnecting in 2s", exc)
                    await asyncio.sleep(2.0)
            self._ws_connected = False

        self._ws_task = asyncio.create_task(_loop())

    async def verify_and_send_text(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        text: str,
    ) -> DriverSendOutcome:
        payload: dict[str, Any] = {
            "target": search_target,
            "text": text,
        }
        if expected_window_title:
            payload["expectedWindowTitle"] = expected_window_title
        try:
            resp = await self._http.post(
                f"{self.wechatbridge_url}",
                json=payload,
                timeout=httpx.Timeout(15.0, connect=3.0),
            )
        except httpx.RequestError as exc:
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="WECHATBRIDGE_UNREACHABLE",
                error_message=str(exc),
            )

        body = resp.text.strip()
        if resp.status_code == 200 and body.startswith("OK"):
            return DriverSendOutcome(executed=True)

        return DriverSendOutcome(
            executed=False,
            retryable=False,
            error_code="WECHATBRIDGE_REJECTED" if resp.status_code == 400 else "WECHATBRIDGE_FAILED",
            error_message=body[:240],
        )
