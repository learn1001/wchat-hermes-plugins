"""FastAPI HTTP service exposing /health and serialized /send for Windows WeChat."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hmac
import logging
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from windows_sender.backend import (
    DetachedFocusResult,
    ForegroundFocusResult,
    PrePasteGuardError,
    TitleVerifyResult,
    WindowsDesktopBackend,
)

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
            state = await asyncio.to_thread(backend.check_desktop_state)
            if state.desktop_locked or not state.interactive:
                return JSONResponse(
                    status_code=409,
                    content={
                        "prepared": False,
                        "error_code": "DESKTOP_LOCKED",
                        "detail": state.detail or "Windows desktop is locked or non-interactive",
                        "results": [],
                    },
                )
            if not state.wechat_running:
                return JSONResponse(
                    status_code=503,
                    content={
                        "prepared": False,
                        "error_code": "WECHAT_WINDOW_NOT_FOUND",
                        "detail": "WeChat desktop window not found",
                        "results": [],
                    },
                )

            def _execute_prepare() -> dict[str, Any]:
                prepare_fn = getattr(backend, "prepare_detached_chat", None)
                if not callable(prepare_fn):
                    return {
                        "prepared": False,
                        "error_code": "PREPARE_UNSUPPORTED",
                        "detail": "Backend does not implement automatic detached window preparation",
                        "results": [],
                    }
                session_fn = getattr(backend, "ui_session", None)
                session_cm = session_fn() if callable(session_fn) else nullcontext()
                results: list[dict[str, Any]] = []
                with session_cm:
                    for item in req.targets:
                        exp = (item.expectedWindowTitle or item.target).strip()
                        try:
                            res = prepare_fn(item.target, exp)
                        except Exception as exc:
                            res = {
                                "prepared": False,
                                "route": "failed",
                                "error_code": "PREPARE_FAILED",
                                "detail": str(exc)[:240],
                            }
                        results.append({"target": item.target, "expectedWindowTitle": exp, **res})
                all_ok = all(bool(r.get("prepared")) for r in results) if results else True
                return {"prepared": all_ok, "results": results}

            out = await asyncio.to_thread(_execute_prepare)
            return JSONResponse(status_code=200, content=out)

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
                # Wait briefly for a natural pause in user typing/mouse input BEFORE capturing
                # foreground window & clipboard so restoration reflects the user's latest state.
                idle_fn = getattr(backend, "wait_for_user_idle", None)
                if callable(idle_fn):
                    try:
                        idle_fn()
                    except Exception:
                        pass

                session_fn = getattr(backend, "ui_session", None)
                session_cm = session_fn() if callable(session_fn) else nullcontext()
                route = "main_window_search"
                pinned_hwnd = 0

                def _call_with_optional_hwnd(fn: Any, *args: Any) -> Any:
                    if pinned_hwnd:
                        try:
                            return fn(*args, expected_hwnd=pinned_hwnd)
                        except TypeError:
                            return fn(*args)
                    return fn(*args)

                with session_cm:
                    try:
                        detached_detail_fn = getattr(backend, "try_focus_detached_chat_detail", None)
                        detached_fn = getattr(backend, "try_focus_detached_chat", None)
                        match_title = expected or req.target
                        used_detached = False
                        if callable(detached_detail_fn) and match_title:
                            det_res: DetachedFocusResult = detached_detail_fn(match_title)
                            if det_res.found and not det_res.focused:
                                # Detached window exists but SetForegroundWindow/AttachThreadInput failed:
                                # abort immediately with explicit foreground error; do NOT verify title or fallback.
                                return 503, {
                                    "executed": False,
                                    "route": "detached_window",
                                    "error_code": det_res.error_code or "WECHAT_FOREGROUND_FAILED",
                                    "detail": det_res.detail or "Failed to bring detached WeChat window to foreground",
                                }
                            if det_res.focused:
                                used_detached = True
                                pinned_hwnd = int(det_res.hwnd or 0)
                        elif callable(detached_fn) and match_title:
                            used_detached = bool(detached_fn(match_title))

                        if used_detached:
                            route = "detached_window"
                            if require_expected_title and expected:
                                det_verify_fn = getattr(backend, "verify_detached_chat_title_detail", None)
                                if callable(det_verify_fn):
                                    vres: TitleVerifyResult = _call_with_optional_hwnd(det_verify_fn, expected)
                                    if not vres.verified:
                                        return 422, {
                                            "executed": False,
                                            "route": route,
                                            "error_code": vres.error_code or "WINDOW_TITLE_MISMATCH",
                                            "detail": vres.detail or f"Detached WeChat window title did not match {expected!r}",
                                        }
                                    if vres.hwnd and not pinned_hwnd:
                                        pinned_hwnd = int(vres.hwnd)
                            focus_det_composer_fn = getattr(backend, "focus_detached_composer", None)
                            if callable(focus_det_composer_fn):
                                composer_ok = bool(_call_with_optional_hwnd(focus_det_composer_fn))
                                if not composer_ok:
                                    return 422, {
                                        "executed": False,
                                        "route": route,
                                        "error_code": "WECHAT_NOT_FOREGROUND",
                                        "detail": (
                                            f"Detached WeChat window HWND={pinned_hwnd} lost foreground focus "
                                            "while focusing composer; aborted before paste"
                                        ),
                                    }
                        else:
                            if detached_only:
                                return 422, {
                                    "executed": False,
                                    "route": "detached_window",
                                    "error_code": "DETACHED_WINDOW_NOT_FOUND",
                                    "detail": (
                                        f"No detached WeChat chat window found for {match_title!r}; "
                                        "open the target chat in a pop-out window (or disable WINDOWS_SENDER_DETACHED_ONLY)"
                                    ),
                                }
                            focus_detail_fn = getattr(backend, "focus_wechat_detail", None)
                            if callable(focus_detail_fn):
                                fg_res: ForegroundFocusResult = focus_detail_fn()
                                if not fg_res.ok:
                                    return 503, {
                                        "executed": False,
                                        "route": route,
                                        "error_code": fg_res.error_code or "WECHAT_FOREGROUND_FAILED",
                                        "detail": fg_res.detail or "Failed to bring WeChat main window to foreground",
                                    }
                                pinned_hwnd = int(fg_res.hwnd or 0)
                            elif not backend.focus_wechat():
                                return 503, {
                                    "executed": False,
                                    "route": route,
                                    "error_code": "WECHAT_FOCUS_FAILED",
                                    "detail": "Failed to focus WeChat window",
                                }

                            # Tier 2: if main window is ALREADY displaying expected chat, skip Ctrl+F search!
                            already_on_target = False
                            focus_main_fn = getattr(backend, "focus_main_composer", None)
                            if callable(focus_main_fn) and expected:
                                detail_fn = getattr(backend, "verify_active_chat_title_detail", None)
                                if callable(detail_fn):
                                    pre_vres: TitleVerifyResult = _call_with_optional_hwnd(detail_fn, expected)
                                    if pre_vres.error_code in {
                                        "WECHAT_NOT_FOREGROUND",
                                        "WECHAT_WINDOW_MINIMIZED",
                                        "WINDOW_HANDLE_MISMATCH",
                                    }:
                                        return 422, {
                                            "executed": False,
                                            "route": route,
                                            "error_code": pre_vres.error_code,
                                            "detail": pre_vres.detail or "WeChat window is not in foreground",
                                        }
                                    already_on_target = bool(pre_vres.verified)
                                elif backend.verify_active_chat_title(expected):
                                    already_on_target = True

                            if already_on_target:
                                route = "main_window_direct"
                                focus_main_fn()
                            else:
                                # Tier 3: Ctrl+F search + strict header verification on the exact same pinned HWND
                                backend.search_and_open_chat(req.target)
                                if require_expected_title and expected:
                                    detail_fn = getattr(backend, "verify_active_chat_title_detail", None)
                                    if callable(detail_fn):
                                        vres = _call_with_optional_hwnd(detail_fn, expected)
                                        if not vres.verified:
                                            return 422, {
                                                "executed": False,
                                                "route": route,
                                                "error_code": vres.error_code or "WINDOW_TITLE_MISMATCH",
                                                "detail": vres.detail or f"Active WeChat window title did not match {expected!r}",
                                            }
                                    elif not backend.verify_active_chat_title(expected):
                                        return 422, {
                                            "executed": False,
                                            "route": route,
                                            "error_code": "WINDOW_TITLE_MISMATCH",
                                            "detail": f"Active WeChat window title did not match {expected!r}",
                                        }
                    except Exception as exc:
                        return 503, {
                            "executed": False,
                            "route": route,
                            "error_code": "UI_PRE_SEND_FAILED",
                            "detail": str(exc)[:240],
                        }
                    try:
                        _call_with_optional_hwnd(backend.paste_and_send_text, req.text)
                    except PrePasteGuardError as guard_exc:
                        return 422, {
                            "executed": False,
                            "route": route,
                            "error_code": guard_exc.error_code,
                            "detail": guard_exc.detail[:240],
                        }
                    except Exception as exc:
                        return 500, {
                            "executed": None,
                            "route": route,
                            "error_code": "UI_STATE_UNKNOWN",
                            "detail": f"Post-paste send state unknown: {exc}"[:240],
                        }
                    return 200, {"executed": True, "route": route, "error_code": None, "detail": "OK"}

            status_code, payload = await asyncio.to_thread(_execute_ui)
            return JSONResponse(status_code=status_code, content=payload)

    return app
