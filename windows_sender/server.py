"""FastAPI HTTP service exposing /health and serialized /send for Windows WeChat."""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from windows_sender.backend import TitleVerifyResult, WindowsDesktopBackend

logger = logging.getLogger(__name__)


class WindowsSendRequest(BaseModel):
    target: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=8000)
    expectedWindowTitle: Optional[str] = None


def create_sender_app(
    backend: WindowsDesktopBackend,
    *,
    api_token: str = "",
    require_expected_title: bool = True,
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
        return {
            "status": "ok" if (not state.desktop_locked and state.interactive and state.wechat_running) else "degraded",
            "desktop_locked": state.desktop_locked,
            "interactive": state.interactive,
            "wechat_running": state.wechat_running,
            "strict_title_verification": require_expected_title,
            "detail": state.detail,
        }

    @app.post("/send", dependencies=[Depends(require_token)])
    async def send(req: WindowsSendRequest) -> JSONResponse:
        async with _get_ui_lock():
            state = await asyncio.to_thread(backend.check_desktop_state)
            if state.desktop_locked or not state.interactive:
                return JSONResponse(
                    status_code=409,
                    content={
                        "executed": False,
                        "error_code": "DESKTOP_LOCKED",
                        "detail": state.detail or "Windows desktop is locked or non-interactive",
                    },
                )
            if not state.wechat_running:
                return JSONResponse(
                    status_code=503,
                    content={
                        "executed": False,
                        "error_code": "WECHAT_WINDOW_NOT_FOUND",
                        "detail": "WeChat desktop window not found",
                    },
                )

            expected = (req.expectedWindowTitle or "").strip()
            if require_expected_title and not expected:
                return JSONResponse(
                    status_code=400,
                    content={
                        "executed": False,
                        "error_code": "EXPECTED_TITLE_REQUIRED",
                        "detail": "expectedWindowTitle is required when strict title verification is enabled",
                    },
                )

            def _execute_ui() -> tuple[int, dict[str, Any]]:
                try:
                    if not backend.focus_wechat():
                        return 503, {
                            "executed": False,
                            "error_code": "WECHAT_FOCUS_FAILED",
                            "detail": "Failed to focus WeChat window",
                        }
                    backend.search_and_open_chat(req.target)
                    if require_expected_title and expected:
                        detail_fn = getattr(backend, "verify_active_chat_title_detail", None)
                        if callable(detail_fn):
                            vres: TitleVerifyResult = detail_fn(expected)
                            if not vres.verified:
                                return 422, {
                                    "executed": False,
                                    "error_code": vres.error_code or "WINDOW_TITLE_MISMATCH",
                                    "detail": vres.detail or f"Active WeChat window title did not match {expected!r}",
                                }
                        elif not backend.verify_active_chat_title(expected):
                            return 422, {
                                "executed": False,
                                "error_code": "WINDOW_TITLE_MISMATCH",
                                "detail": f"Active WeChat window title did not match {expected!r}",
                            }
                except Exception as exc:
                    return 503, {
                        "executed": False,
                        "error_code": "UI_PRE_SEND_FAILED",
                        "detail": str(exc)[:240],
                    }
                try:
                    backend.paste_and_send_text(req.text)
                except Exception as exc:
                    return 500, {
                        "executed": None,
                        "error_code": "UI_STATE_UNKNOWN",
                        "detail": f"Post-paste send state unknown: {exc}"[:240],
                    }
                return 200, {"executed": True, "error_code": None, "detail": "OK"}

            status_code, payload = await asyncio.to_thread(_execute_ui)
            return JSONResponse(status_code=status_code, content=payload)

    return app
