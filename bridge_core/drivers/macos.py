"""macOS driver integrating weflow-api-cli-public (read/WS) and WeChatBridge-public (send)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx
import websockets

from bridge_core.drivers._weflow_common import (
    normalize_weflow_chatlab_messages,
    normalize_weflow_ws_message,
)
from bridge_core.models import (
    AccountStatus,
    DriverSendOutcome,
    NormalizedMessage,
)

logger = logging.getLogger(__name__)


class MacOSDriver:
    """Connects Bridge Core to local weflow-api-cli-public (5031/5032) and WeChatBridge-public (5033)."""

    name = "macos"

    def __init__(
        self,
        *,
        weflow_http_url: str,
        weflow_ws_url: str,
        wechatbridge_url: str,
        wechatbridge_token: str = "",
        my_wxid: str,
        display_name: str = "Hermes助手",
        aliases: Optional[list[str]] = None,
        subscribed_sessions: Optional[list[str]] = None,
        window_title_strict: bool = True,
    ) -> None:
        self.weflow_http_url = weflow_http_url.rstrip("/")
        self.weflow_ws_url = weflow_ws_url
        self.wechatbridge_url = wechatbridge_url.rstrip("/")
        self.wechatbridge_token = wechatbridge_token.strip()
        self.my_wxid = my_wxid
        self.display_name = display_name
        self.aliases = aliases or [display_name]
        self.subscribed_sessions = list(subscribed_sessions or [])
        self.window_title_strict = window_title_strict
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0), trust_env=False)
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

    async def get_account_status(self) -> AccountStatus:
        read_ok = False
        try:
            resp = await self._http.get(f"{self.weflow_http_url}/health")
            read_ok = resp.status_code == 200 and resp.json().get("status") == "ok"
        except Exception:
            read_ok = False

        send_ok = False
        try:
            sresp = await self._http.get(f"{self.wechatbridge_url}/health")
            send_ok = sresp.status_code == 200 and "OK" in sresp.text.upper()
        except Exception:
            send_ok = False

        return AccountStatus(
            platform="macos",
            online=read_ok,
            wxid=self.my_wxid,
            display_name=self.display_name,
            aliases=self.aliases,
            capabilities={
                "read_history": read_ok,
                "realtime_push": self._ws_connected,
                "send_text": send_ok,
                "send_file": send_ok,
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
        return normalize_weflow_chatlab_messages(session_id, resp.json(), my_wxid=self.my_wxid, offset=offset)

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
                    async with websockets.connect(
                        self.weflow_ws_url,
                        proxy=None,
                        ping_interval=20,
                        ping_timeout=10,
                    ) as ws:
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
                                normalized = normalize_weflow_ws_message(event, my_wxid=self.my_wxid)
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
        if expected_window_title and self.window_title_strict:
            payload["expectedWindowTitle"] = expected_window_title
        headers = {"X-Sender-Token": self.wechatbridge_token} if self.wechatbridge_token else {}
        try:
            resp = await self._http.post(
                f"{self.wechatbridge_url}",
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(15.0, connect=3.0),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="WECHATBRIDGE_UNREACHABLE",
                error_message=str(exc),
            )
        except httpx.RequestError as exc:
            # Connection succeeded; timeout/broken pipe may occur AFTER keystrokes were sent.
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="WECHATBRIDGE_TIMEOUT_UNKNOWN",
                error_message=str(exc),
            )

        body = resp.text.strip()
        if resp.status_code == 200 and body.startswith("OK"):
            return DriverSendOutcome(executed=True)

        if resp.status_code >= 500:
            return DriverSendOutcome(
                executed=False,
                uncertain=True,
                retryable=False,
                error_code="WECHATBRIDGE_SERVER_UNKNOWN",
                error_message=body[:240],
            )

        if "WINDOW_TITLE_MISMATCH" in body:
            err_code = "WINDOW_TITLE_MISMATCH"
        elif resp.status_code == 400:
            err_code = "WECHATBRIDGE_REJECTED"
        else:
            err_code = "WECHATBRIDGE_FAILED"

        return DriverSendOutcome(
            executed=False,
            retryable=False,
            error_code=err_code,
            error_message=body[:240],
        )

    async def verify_and_send_file(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        file_path: str,
    ) -> DriverSendOutcome:
        """Send an image/file via macOS WeChatBridge (passing absolute path in text activates file paste)."""
        resolved = str(Path(file_path).resolve())
        return await self.verify_and_send_text(
            session_id=session_id,
            search_target=search_target,
            expected_window_title=expected_window_title,
            text=resolved,
        )
