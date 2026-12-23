"""Windows driver integrating WeFlow/chatlog read backends and windows_sender UIA write service."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal, Optional

import httpx
import websockets

from bridge_core.drivers._weflow_common import (
    chat_type_for_session,
    is_self_sender,
    normalize_weflow_chatlab_messages,
    normalize_weflow_ws_message,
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


class WindowsDriver:
    """Connects Bridge Core to Windows WeFlow/chatlog read APIs and windows_sender (5034)."""

    name = "windows"

    def __init__(
        self,
        *,
        read_backend: Literal["weflow", "chatlog", "wxexport"] = "weflow",
        weflow_http_url: str = "http://127.0.0.1:5031",
        weflow_ws_url: str = "ws://127.0.0.1:5032",
        weflow_token: str = "",
        weflow_http_poll_fallback: bool = True,
        weflow_poll_interval_ms: int = 1000,
        chatlog_http_url: str = "http://127.0.0.1:5030",
        chatlog_poll_interval_ms: int = 800,
        wxexport_http_url: str = "http://127.0.0.1:5035",
        wxexport_poll_interval_ms: int = 800,
        sender_url: str = "http://127.0.0.1:5034",
        sender_token: str = "",
        my_wxid: str = "wxid_bot_test",
        display_name: str = "Hermes助手",
        aliases: Optional[list[str]] = None,
        subscribed_sessions: Optional[list[str]] = None,
        window_title_strict: bool = True,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.read_backend = read_backend
        self.weflow_http_url = weflow_http_url.rstrip("/")
        self.weflow_ws_url = weflow_ws_url
        self.weflow_token = weflow_token.strip()
        self.weflow_http_poll_fallback = weflow_http_poll_fallback
        self.weflow_poll_interval_s = max(0.2, weflow_poll_interval_ms / 1000.0)
        self.chatlog_http_url = chatlog_http_url.rstrip("/")
        self.chatlog_poll_interval_s = max(0.15, chatlog_poll_interval_ms / 1000.0)
        self.wxexport_http_url = wxexport_http_url.rstrip("/")
        self.wxexport_poll_interval_s = max(0.15, wxexport_poll_interval_ms / 1000.0)
        self.sender_url = sender_url.rstrip("/")
        self.sender_token = sender_token.strip()
        self.my_wxid = my_wxid
        self.display_name = display_name
        self.aliases = aliases or [display_name]
        self.subscribed_sessions = list(subscribed_sessions or [])
        self.window_title_strict = window_title_strict
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=3.0),
            transport=http_transport,
            trust_env=False,
        )
        self._sub_task: Optional[asyncio.Task[None]] = None
        self._stopped = False
        self._realtime_connected = False
        self._chatlog_poll_state: dict[str, dict[str, Any]] = {}
        self._weflow_poll_state: dict[str, dict[str, Any]] = {}
        self._wxexport_poll_state: dict[str, dict[str, Any]] = {}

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

    def _weflow_headers(self) -> dict[str, str]:
        if not self.weflow_token:
            return {}
        return {
            "Authorization": f"Bearer {self.weflow_token}",
            "X-API-Key": self.weflow_token,
        }

    def _chatlog_like_url(self) -> str:
        return self.wxexport_http_url if self.read_backend == "wxexport" else self.chatlog_http_url

    def _normalize_chatlog_item(self, session_id: str, item: dict[str, Any]) -> NormalizedMessage:
        raw_type = int(item.get("type") if item.get("type") is not None else 1)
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
            kind=_WECHAT_RAW_KIND_MAP.get(raw_type, MessageKind.OTHER),
            content=str(item.get("content") or ""),
            raw_type=raw_type,
        )

    async def get_account_status(self) -> AccountStatus:
        read_ok = False
        try:
            if self.read_backend == "weflow":
                headers = self._weflow_headers()
                r = await self._http.get(f"{self.weflow_http_url}/health", headers=headers)
                if r.status_code == 200:
                    try:
                        data = r.json()
                        read_ok = data.get("status") == "ok" if isinstance(data, dict) and "status" in data else True
                    except Exception:
                        read_ok = True
                elif r.status_code == 404:
                    r2 = await self._http.get(
                        f"{self.weflow_http_url}/api/v1/sessions",
                        params={"limit": 1},
                        headers=headers,
                    )
                    read_ok = r2.status_code == 200
            elif self.read_backend == "wxexport":
                r = await self._http.get(f"{self.wxexport_http_url}/health")
                if r.status_code == 200:
                    data = r.json()
                    read_ok = data.get("status") == "ok" and bool(data.get("database_ready"))
                    if not read_ok:
                        logger.warning(
                            "wxexport_reader degraded (%s): %s",
                            data.get("error_code") or data.get("status"),
                            data.get("detail") or "database not ready",
                        )
            else:
                r = await self._http.get(f"{self.chatlog_http_url}/api/v1/session", params={"limit": 1, "format": "json"})
                read_ok = r.status_code == 200
        except Exception as exc:
            if self.read_backend == "wxexport":
                logger.warning("wxexport_reader health check failed (%s)", exc)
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
                "send_file": False,
                "window_title_check": self.window_title_strict,
            },
        )

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if self.read_backend == "weflow":
            resp = await self._http.get(
                f"{self.weflow_http_url}/api/v1/sessions",
                params={"keyword": keyword, "limit": limit},
                headers=self._weflow_headers(),
            )
            resp.raise_for_status()
            return list(resp.json().get("sessions", []))

        params: dict[str, Any] = {"format": "json", "limit": limit}
        if keyword:
            params["keyword"] = keyword
        resp = await self._http.get(
            f"{self._chatlog_like_url()}/api/v1/session",
            params=params,
        )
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
        if self.read_backend == "weflow":
            resp = await self._http.get(
                f"{self.weflow_http_url}/api/v1/contacts",
                params={"keyword": keyword, "limit": limit},
                headers=self._weflow_headers(),
            )
            resp.raise_for_status()
            return list(resp.json().get("contacts", []))

        resp = await self._http.get(
            f"{self._chatlog_like_url()}/api/v1/contact",
            params={"keyword": keyword, "format": "json"},
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
        return list(items or [])[:limit]

    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]:
        if self.read_backend == "weflow":
            resp = await self._http.get(
                f"{self.weflow_http_url}/api/v1/messages",
                params={"talker": session_id, "limit": limit, "offset": offset, "chatlab": 1},
                headers=self._weflow_headers(),
            )
            resp.raise_for_status()
            return normalize_weflow_chatlab_messages(session_id, resp.json(), my_wxid=self.my_wxid, offset=offset)

        resp = await self._http.get(
            f"{self._chatlog_like_url()}/api/v1/chatlog",
            params={"talker": session_id, "limit": limit, "offset": offset, "format": "json"},
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
        return [self._normalize_chatlog_item(session_id, item) for item in (items or [])]

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
        if self.read_backend == "weflow":
            resp = await self._http.get(
                f"{self.weflow_http_url}/api/v1/messages",
                params={"talker": session_id, "limit": 1, "offset": 0, "chatlab": 1},
                headers=self._weflow_headers(),
            )
            resp.raise_for_status()
            return list(resp.json().get("members", []))

        resp = await self._http.get(
            f"{self._chatlog_like_url()}/api/v1/chatroom",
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
        if self.read_backend == "weflow":
            self._sub_task = asyncio.create_task(self._weflow_ws_loop(on_message))
        elif self.read_backend == "wxexport":
            self._sub_task = asyncio.create_task(self._wxexport_poll_loop(on_message))
        else:
            self._sub_task = asyncio.create_task(self._chatlog_poll_loop(on_message))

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

    async def poll_weflow_once(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        """Single HTTP poll cycle over subscribed sessions when WeFlow WS is unavailable."""
        await self._poll_sessions_once(self._weflow_poll_state, on_message)

    async def _weflow_ws_loop(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        ws_headers = self._weflow_headers() or None
        while not self._stopped:
            try:
                async with websockets.connect(
                    self.weflow_ws_url,
                    additional_headers=ws_headers,
                    proxy=None,
                    ping_interval=20,
                    ping_timeout=10,
                ) as ws:
                    self._realtime_connected = True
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
                            normalized = normalize_weflow_ws_message(event, my_wxid=self.my_wxid)
                            if normalized:
                                await on_message(normalized)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._realtime_connected = False
                if not self.weflow_http_poll_fallback:
                    logger.warning("Windows WeFlow WS disconnected (%s); reconnecting in 2s", exc)
                    await asyncio.sleep(2.0)
                    continue
                logger.info("Windows WeFlow WS unavailable (%s); polling WeFlow HTTP for 15s", exc)
                cycles = max(1, int(15.0 / self.weflow_poll_interval_s))
                for _ in range(cycles):
                    if self._stopped:
                        break
                    try:
                        await self.poll_weflow_once(on_message)
                        self._realtime_connected = True
                    except asyncio.CancelledError:
                        return
                    except Exception as poll_exc:
                        self._realtime_connected = False
                        logger.debug("WeFlow HTTP fallback poll error (%s)", poll_exc)
                    await asyncio.sleep(self.weflow_poll_interval_s)
        self._realtime_connected = False

    async def poll_wxexport_once(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        """Single poll cycle over subscribed sessions for local wxexport_reader backend."""
        await self._poll_sessions_once(self._wxexport_poll_state, on_message)

    async def _wxexport_poll_loop(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        while not self._stopped:
            try:
                await self.poll_wxexport_once(on_message)
                self._realtime_connected = True
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._realtime_connected = False
                logger.warning("wxexport poll error (%s)", exc)
            await asyncio.sleep(self.wxexport_poll_interval_s)
        self._realtime_connected = False

    async def poll_chatlog_once(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        """Single poll cycle over subscribed sessions for chatlog read backend."""
        await self._poll_sessions_once(self._chatlog_poll_state, on_message)

    async def _chatlog_poll_loop(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        while not self._stopped:
            try:
                await self.poll_chatlog_once(on_message)
                self._realtime_connected = True
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._realtime_connected = False
                logger.warning("chatlog poll error (%s)", exc)
            await asyncio.sleep(self.chatlog_poll_interval_s)
        self._realtime_connected = False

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
                timeout=httpx.Timeout(15.0, connect=3.0),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="WINDOWS_SENDER_UNREACHABLE",
                error_message=str(exc),
            )
        except httpx.RequestError as exc:
            # Timeout or dropped response after connect: UI paste/Enter may have already fired.
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="WINDOWS_SENDER_TIMEOUT_UNKNOWN",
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
