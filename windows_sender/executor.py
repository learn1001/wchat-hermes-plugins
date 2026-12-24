"""Synchronous Windows UI send & prepare executors hosted in-process by Bridge Core."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any, Optional

from windows_sender.backend import (
    DetachedFocusResult,
    ForegroundFocusResult,
    PrePasteGuardError,
    TitleVerifyResult,
    WindowsDesktopBackend,
)


def execute_windows_prepare(
    backend: WindowsDesktopBackend,
    targets: list[dict[str, Optional[str]]],
) -> tuple[int, dict[str, Any]]:
    """Run auto-detach preparation for allowlisted chats inside one UI session."""
    state = backend.check_desktop_state()
    if state.desktop_locked or not state.interactive:
        return 409, {
            "prepared": False,
            "error_code": "DESKTOP_LOCKED",
            "detail": state.detail or "Windows desktop is locked or non-interactive",
            "results": [],
        }
    if not state.wechat_running:
        return 503, {
            "prepared": False,
            "error_code": "WECHAT_WINDOW_NOT_FOUND",
            "detail": "WeChat desktop window not found",
            "results": [],
        }

    prepare_fn = getattr(backend, "prepare_detached_chat", None)
    if not callable(prepare_fn):
        return 200, {
            "prepared": False,
            "error_code": "PREPARE_UNSUPPORTED",
            "detail": "Backend does not implement automatic detached window preparation",
            "results": [],
        }

    session_fn = getattr(backend, "ui_session", None)
    session_cm = session_fn() if callable(session_fn) else nullcontext()
    results: list[dict[str, Any]] = []
    with session_cm:
        for item in targets:
            target = str(item.get("target") or "").strip()
            exp = str(item.get("expectedWindowTitle") or target).strip()
            if not target:
                continue
            try:
                res = prepare_fn(target, exp)
            except Exception as exc:
                res = {
                    "prepared": False,
                    "route": "failed",
                    "error_code": "PREPARE_FAILED",
                    "detail": str(exc)[:240],
                }
            results.append({"target": target, "expectedWindowTitle": exp, **res})

    all_ok = all(bool(r.get("prepared")) for r in results) if results else True
    return 200, {"prepared": all_ok, "results": results}


def _execute_windows_send_action(
    backend: WindowsDesktopBackend,
    *,
    target: str,
    expected_window_title: Optional[str],
    require_expected_title: bool,
    detached_only: bool,
    paste_fn: Any,
    paste_arg: str,
) -> tuple[int, dict[str, Any]]:
    """Run strict foreground-verified, HWND-pinned 3-tier UI send on Windows."""
    state = backend.check_desktop_state()
    if state.desktop_locked or not state.interactive:
        return 409, {
            "executed": False,
            "error_code": "DESKTOP_LOCKED",
            "detail": state.detail or "Windows desktop is locked or non-interactive",
        }
    if not state.wechat_running:
        return 503, {
            "executed": False,
            "error_code": "WECHAT_WINDOW_NOT_FOUND",
            "detail": "WeChat desktop window not found",
        }

    expected = (expected_window_title or "").strip()
    if require_expected_title and not expected:
        return 400, {
            "executed": False,
            "error_code": "EXPECTED_TITLE_REQUIRED",
            "detail": "expectedWindowTitle is required when strict title verification is enabled",
        }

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
            match_title = expected or target
            used_detached = False
            if callable(detached_detail_fn) and match_title:
                det_res: DetachedFocusResult = detached_detail_fn(match_title)
                if det_res.found and not det_res.focused:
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
                    backend.search_and_open_chat(target)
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
            _call_with_optional_hwnd(paste_fn, paste_arg)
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


def execute_windows_send(
    backend: WindowsDesktopBackend,
    *,
    target: str,
    text: str,
    expected_window_title: Optional[str] = None,
    require_expected_title: bool = True,
    detached_only: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run strict foreground-verified, HWND-pinned 3-tier text send on Windows."""
    return _execute_windows_send_action(
        backend,
        target=target,
        expected_window_title=expected_window_title,
        require_expected_title=require_expected_title,
        detached_only=detached_only,
        paste_fn=backend.paste_and_send_text,
        paste_arg=text,
    )


def execute_windows_send_file(
    backend: WindowsDesktopBackend,
    *,
    target: str,
    file_path: str,
    expected_window_title: Optional[str] = None,
    require_expected_title: bool = True,
    detached_only: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run strict foreground-verified, HWND-pinned 3-tier image/file send on Windows."""
    paste_file_fn = getattr(backend, "paste_and_send_file", None)
    if not callable(paste_file_fn):
        return 501, {
            "executed": False,
            "error_code": "FILE_SEND_UNSUPPORTED",
            "detail": "Windows sender backend does not implement paste_and_send_file",
        }
    return _execute_windows_send_action(
        backend,
        target=target,
        expected_window_title=expected_window_title,
        require_expected_title=require_expected_title,
        detached_only=detached_only,
        paste_fn=paste_file_fn,
        paste_arg=file_path,
    )
