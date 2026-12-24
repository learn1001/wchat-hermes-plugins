"""FastAPI HTTP service exposing /health, /prepare, and serialized /send for Windows WeChat."""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from windows_sender.backend import WindowsDesktopBackend
from windows_sender.executor import execute_windows_prepare, execute_windows_send

logger = logging.getLogger(__name__)


class WindowsSendRequest(BaseModel):
    target: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=8000)
    expectedWindowTitle: Optional[str] = None


class WindowsPrepareTarget(BaseModel):
    target: str = Field(min_length=1)
    expectedWindowTitle: Optional[str] = None


class WindowsPrepareRequest(BaseModel):
    targets: list[WindowsPrepareTarget] = Field(default_factory=list, max_length=20)


def create_sender_app(
    backend: WindowsDesktopBackend,
    *,
    api_token: str = "",
    require_expected_title: bool = True,
    detached_only: bool = False,
) -> FastAPI:
    """Create the Windows sender FastAPI app with global UI lock and lock-screen safety."""
    app = FastAPI(title="WeChat Windows UIA Sender", version="0.1.0")
    ui_lock: Optional[asyncio.Lock] = None

    def _get_ui_lock() -> asyncio.Lock:
        nonlocal ui_lock
        if ui_lock is None:
            ui_lock = asyncio.Lock()
        return ui_lock

    def require_token(x_sender_token: Optional[str] = Header(default=None, alias="X-Sender-Token")) -> None:
        expected = api_token.strip()
        if not expected:
            return
        if not x_sender_token or not hmac.compare_digest(x_sender_token, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing X-Sender-Token")

    if not require_expected_title:
        logger.warning(
            "windows_sender started with require_expected_title=False (WINDOWS_SENDER_ALLOW_UNVERIFIED); "
            "use ONLY for explicit local diagnostics, NEVER for production"
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        state = await asyncio.to_thread(backend.check_desktop_state)
        detached_titles: list[str] = []
        list_fn = getattr(backend, "list_detached_chat_titles", None)
        if callable(list_fn) and not state.desktop_locked and state.interactive:
            try:
                detached_titles = list(await asyncio.to_thread(list_fn))
            except Exception:
                detached_titles = []
        return {
            "status": "ok" if (not state.desktop_locked and state.interactive and state.wechat_running) else "degraded",
            "desktop_locked": state.desktop_locked,
            "interactive": state.interactive,
            "wechat_running": state.wechat_running,
            "strict_title_verification": require_expected_title,
            "detached_only": detached_only,
            "detached_chat_windows": detached_titles,
            "idle_threshold_ms": int(getattr(backend, "idle_threshold_ms", 0) or 0),
            "detail": state.detail,
        }

    @app.post("/prepare", dependencies=[Depends(require_token)])
    async def prepare(req: WindowsPrepareRequest) -> JSONResponse:
        async with _get_ui_lock():
            targets = [{"target": item.target, "expectedWindowTitle": item.expectedWindowTitle} for item in req.targets]
            status_code, out = await asyncio.to_thread(execute_windows_prepare, backend, targets)
            return JSONResponse(status_code=status_code, content=out)

    @app.post("/send", dependencies=[Depends(require_token)])
    async def send(req: WindowsSendRequest) -> JSONResponse:
        async with _get_ui_lock():
            status_code, payload = await asyncio.to_thread(
                execute_windows_send,
                backend,
                target=req.target,
                text=req.text,
                expected_window_title=req.expectedWindowTitle,
                require_expected_title=require_expected_title,
                detached_only=detached_only,
            )
            return JSONResponse(status_code=status_code, content=payload)

    return app
