"""Windows desktop state checks and WeChat UIA automation backend."""

from __future__ import annotations

import ctypes
import functools
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Optional, Protocol

_S_OK = 0
_S_FALSE = 1
_RPC_E_CHANGED_MODE = 0x80010106
_GROUP_COUNT_SUFFIX_RE = re.compile(r"^\s*[\(（]\d+[\)）]\s*$")
_EXCLUDED_HEADER_CONTROL_TYPES = frozenset({"EditControl", "DocumentControl", "ComboBoxControl"})


def _matches_chat_header_title(candidate: str, expected: str) -> bool:
    """Exact chat header title match, permitting only an optional trailing WeChat group count like '(12)'."""
    cand = candidate.strip()
    exp = expected.strip()
    if not cand or not exp:
        return False
    if cand == exp:
        return True
    if cand.startswith(exp):
        return bool(_GROUP_COUNT_SUFFIX_RE.match(cand[len(exp) :]))
    return False


def _rect_coords(ctrl: Any) -> Optional[tuple[int, int, int, int]]:
    rect = getattr(ctrl, "BoundingRectangle", None)
    if rect is None:
        return None
    try:
        left = int(rect.left)
        top = int(rect.top)
        right = int(rect.right)
        bottom = int(rect.bottom)
    except Exception:
        return None
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _verify_title_in_uia_tree(win: Any, expected_title: str) -> bool:
    """Check the right-top chat header region of the WeChat window for an exact title match."""
    expected = expected_title.strip()
    if not expected:
        return False

    win_coords = _rect_coords(win)
    min_header_left: Optional[int] = None
    max_header_top: Optional[int] = None
    max_header_bottom: Optional[int] = None
    if win_coords is not None:
        w_left, w_top, w_right, _w_bottom = win_coords
        win_width = w_right - w_left
        # Exclude left nav + session sidebar (left ~25%) and chat body/composer below the top header bar.
        min_header_left = w_left + int(win_width * 0.25)
        max_header_top = w_top + 140
        max_header_bottom = w_top + 180

    queue: list[tuple[Any, int]] = [(win, 0)]
    visited = 0
    while queue and visited < 350:
        ctrl, depth = queue.pop(0)
        visited += 1
        ctrl_type = (getattr(ctrl, "ControlTypeName", "") or "").strip()
        if depth >= 1 and ctrl_type not in _EXCLUDED_HEADER_CONTROL_TYPES:
            in_header_region = True
            if min_header_left is not None and max_header_top is not None and max_header_bottom is not None:
                coords = _rect_coords(ctrl)
                if coords is None:
                    in_header_region = False
                else:
                    c_left, c_top, _c_right, c_bottom = coords
                    if c_left < min_header_left or c_top > max_header_top or c_bottom > max_header_bottom:
                        in_header_region = False
            if in_header_region:
                name = (getattr(ctrl, "Name", "") or "").strip()
                if _matches_chat_header_title(name, expected):
                    return True
        if depth < 8:
            try:
                for sub in ctrl.GetChildren():
                    queue.append((sub, depth + 1))
            except Exception:
                continue
    return False


@contextmanager
def _com_thread_scope(ole32: Any, thread_local: Optional[threading.local] = None) -> Iterator[None]:
    """Initialize COM on worker threads (e.g. ``asyncio.to_thread``) and tear down safely."""
    hr_raw = ole32.CoInitialize(None)
    hr_u32 = int(hr_raw) & 0xFFFFFFFF
    should_uninit = hr_u32 in (_S_OK, _S_FALSE)
    try:
        yield
    finally:
        if should_uninit:
            if thread_local is not None and hasattr(thread_local, "cached_window"):
                thread_local.cached_window = None
            ole32.CoUninitialize()


def _with_com_thread(fn: Any) -> Any:
    """Decorator ensuring COM is initialized on the calling worker thread before UIA calls."""

    @functools.wraps(fn)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        ole32 = getattr(self, "_ole32", None)
        thread_local = getattr(self, "_thread_state", None)
        if ole32 is None:
            return fn(self, *args, **kwargs)
        with _com_thread_scope(ole32, thread_local):
            return fn(self, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class DesktopState:
    """Snapshot of Windows interactive desktop availability and WeChat window presence."""

    desktop_locked: bool
    interactive: bool
    wechat_running: bool
    detail: str = ""


class WindowsDesktopBackend(Protocol):
    """Abstraction over Windows Win32 + UIAutomation primitives for testability."""

    def check_desktop_state(self) -> DesktopState: ...

    def focus_wechat(self) -> bool: ...

    def search_and_open_chat(self, search_target: str) -> None: ...

    def verify_active_chat_title(self, expected_title: str) -> bool: ...

    def paste_and_send_text(self, text: str) -> None: ...


class Win32UIABackend:
    """Native Windows 10/11 WeChat v3/v4 UIAutomation + Win32 clipboard sender."""

    _WECHAT_CLASS_NAMES = ("WeChatMainWndForPC", "Qt51514QWindowIcon", "mmui::MainWindow")
    _WECHAT_TITLE_HINTS = ("微信", "WeChat")

    def __init__(self, *, search_delay_s: float = 0.25, paste_delay_s: float = 0.20) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32UIABackend can only run on Windows")
        self.search_delay_s = search_delay_s
        self.paste_delay_s = paste_delay_s
        self._auto = __import__("uiautomation")
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._ole32 = ctypes.windll.ole32
        self._thread_state = threading.local()

    def _get_cached_window(self) -> Any:
        return getattr(self._thread_state, "cached_window", None)

    def _set_cached_window(self, win: Any) -> None:
        self._thread_state.cached_window = win

    def _is_desktop_locked_or_non_interactive(self) -> tuple[bool, bool, str]:
        """Use OpenInputDesktop to detect Win+L lock screen or disconnected RDP session."""
        DESKTOP_SWITCHDESKTOP = 0x0100
        hdesk = self._user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            err = ctypes.get_last_error()
            return True, False, f"OpenInputDesktop failed (err={err}); desktop locked or RDP disconnected"
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = ctypes.c_uint(0)
            ok = self._user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))
            name = buf.value if ok else ""
            if name and name.lower() != "default":
                return True, False, f"Active desktop is {name!r} (not interactive Default desktop)"
            return False, True, f"Desktop {name or 'Default'} interactive"
        finally:
            self._user32.CloseDesktop(hdesk)

    def _find_wechat_window(self) -> Any:
        root = self._auto.GetRootControl()
        for child in root.GetChildren():
            cls_name = (getattr(child, "ClassName", "") or "").strip()
            name = (getattr(child, "Name", "") or "").strip()
            if cls_name in self._WECHAT_CLASS_NAMES or any(t == name for t in self._WECHAT_TITLE_HINTS):
                return child
        return None

    @_with_com_thread
    def check_desktop_state(self) -> DesktopState:
        locked, interactive, detail = self._is_desktop_locked_or_non_interactive()
        win = None
        if not locked:
            win = self._find_wechat_window()
        self._set_cached_window(win)
        return DesktopState(
            desktop_locked=locked,
            interactive=interactive,
            wechat_running=win is not None,
            detail=detail,
        )

    @_with_com_thread
    def focus_wechat(self) -> bool:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return False
        self._set_cached_window(win)
        try:
            win.SetActive()
            win.SetTopmost(False)
            time.sleep(0.15)
            return True
        except Exception:
            return False

    @_with_com_thread
    def search_and_open_chat(self, search_target: str) -> None:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
        win.SendKeys("{Ctrl}f")
        time.sleep(self.search_delay_s)
        win.SendKeys("{Ctrl}a{Back}")
        time.sleep(0.1)
        self._set_clipboard_text(search_target)
        win.SendKeys("{Ctrl}v")
        time.sleep(self.search_delay_s + 0.1)
        win.SendKeys("{Enter}")
        time.sleep(self.search_delay_s + 0.1)

    @_with_com_thread
    def verify_active_chat_title(self, expected_title: str) -> bool:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return False
        return _verify_title_in_uia_tree(win, expected_title)

    @_with_com_thread
    def paste_and_send_text(self, text: str) -> None:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
        self._set_clipboard_text(text)
        win.SendKeys("{Ctrl}v")
        time.sleep(self.paste_delay_s)
        win.SendKeys("{Enter}")

    def _set_clipboard_text(self, text: str) -> None:
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        data = text.encode("utf-16-le") + b"\x00\x00"
        if not self._user32.OpenClipboard(0):
            raise RuntimeError("OpenClipboard failed")
        try:
            self._user32.EmptyClipboard()
            hmem = self._kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hmem:
                raise RuntimeError("GlobalAlloc failed")
            ptr = self._kernel32.GlobalLock(hmem)
            if not ptr:
                self._kernel32.GlobalFree(hmem)
                raise RuntimeError("GlobalLock failed")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                self._kernel32.GlobalUnlock(hmem)
            if not self._user32.SetClipboardData(CF_UNICODETEXT, hmem):
                self._kernel32.GlobalFree(hmem)
                raise RuntimeError("SetClipboardData failed")
        finally:
            self._user32.CloseClipboard()
