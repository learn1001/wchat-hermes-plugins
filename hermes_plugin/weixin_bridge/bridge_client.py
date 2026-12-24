"""Standalone HTTP + WebSocket client talking to Bridge Core."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any, AsyncIterator, Optional

import httpx
import websockets


class BridgeClient:
    """Async REST & WS client for Bridge Core, keeping the Hermes plugin decoupled."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str = "",
        transport: Optional[httpx.AsyncBaseTransport] = None,
        trust_env: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        headers = {"X-Bridge-Token": self.token} if self.token else {}
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(25.0, connect=3.0),
            transport=transport,
            trust_env=trust_env,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def ws_url(self, after_seq: int = -1) -> str:
        ws_base = self.base_url.replace("https://", "wss://").replace("http://", "ws://")
        return f"{ws_base}/v1/events?after_seq={after_seq}"

    async def health(self) -> dict[str, Any]:
        resp = await self._http.get("/v1/health")
        resp.raise_for_status()
        return resp.json()

    async def get_account(self) -> dict[str, Any]:
        resp = await self._http.get("/v1/account")
        resp.raise_for_status()
        return resp.json()

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        resp = await self._http.get("/v1/sessions", params={"keyword": keyword, "limit": limit})
        resp.raise_for_status()
        return list(resp.json().get("sessions", []))

    async def get_messages(
        self,
        session_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
        keyword: str = "",
    ) -> list[dict[str, Any]]:
        resp = await self._http.get(
            f"/v1/sessions/{session_id}/messages",
            params={"limit": limit, "offset": offset, "keyword": keyword},
        )
        resp.raise_for_status()
        return list(resp.json().get("messages", []))

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
        resp = await self._http.get(f"/v1/sessions/{session_id}/members")
        resp.raise_for_status()
        return list(resp.json().get("members", []))

    async def send_text(
        self,
        session_id: str,
        text: str,
        *,
        idempotency_key: Optional[str] = None,
        reply_to_id: Optional[str] = None,
        wait_ack: bool = True,
    ) -> dict[str, Any]:
        key = idempotency_key or f"hermes_{uuid.uuid4().hex}"
        payload: dict[str, Any] = {
            "session_id": session_id,
            "text": text,
            "idempotency_key": key,
            "reply_to_id": reply_to_id,
            "caller": "hermes_plugin",
        }
        resp = await self._http.post(
            "/v1/messages/send-text",
            params={"wait_ack": "true" if wait_ack else "false"},
            json=payload,
            timeout=httpx.Timeout(45.0, connect=3.0),
        )
        if resp.status_code >= 400:
            try:
                err = resp.json()
            except Exception:
                err = {"detail": resp.text}
            return {
                "state": "failed",
                "error_code": err.get("error_code") or f"HTTP_{resp.status_code}",
                "error_message": err.get("detail") or resp.text,
            }
        return resp.json()

    async def send_file(
        self,
        session_id: str,
        *,
        file_path: Optional[str] = None,
        content_bytes: Optional[bytes] = None,
        filename: Optional[str] = None,
        media_type: str = "auto",
        idempotency_key: Optional[str] = None,
        wait_ack: bool = True,
    ) -> dict[str, Any]:
        key = idempotency_key or f"hermes_f_{uuid.uuid4().hex}"
        payload: dict[str, Any] = {
            "session_id": session_id,
            "media_type": media_type,
            "idempotency_key": key,
            "caller": "hermes_plugin",
        }
        if content_bytes is not None:
            payload["content_base64"] = base64.b64encode(content_bytes).decode("ascii")
            if filename:
                payload["filename"] = filename
        elif file_path:
            payload["file_path"] = file_path
        else:
            return {
                "state": "failed",
                "error_code": "INVALID_MEDIA_REQUEST",
                "error_message": "Either file_path or content_bytes is required",
            }

        resp = await self._http.post(
            "/v1/messages/send-file",
            params={"wait_ack": "true" if wait_ack else "false"},
            json=payload,
            timeout=httpx.Timeout(60.0, connect=3.0),
        )
        if resp.status_code >= 400:
            try:
                err = resp.json()
            except Exception:
                err = {"detail": resp.text}
            return {
                "state": "failed",
                "error_code": err.get("error_code") or f"HTTP_{resp.status_code}",
                "error_message": err.get("detail") or resp.text,
            }
        return resp.json()

    async def iter_events(
        self,
        after_seq: int = -1,
        *,
        on_connected: Optional[Any] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        ws_kwargs: dict[str, Any] = {"ping_interval": 20, "ping_timeout": 10}
        if self.token:
            ws_kwargs["additional_headers"] = {"X-Bridge-Token": self.token}
        if not self._http.trust_env:
            ws_kwargs["proxy"] = None
        async with websockets.connect(self.ws_url(after_seq=after_seq), **ws_kwargs) as ws:
            if callable(on_connected):
                on_connected()
            async for raw in ws:
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    continue
