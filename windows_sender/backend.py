"""Windows desktop state checks and WeChat UIA automation backend."""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass
from typing import Any, Optional, Protocol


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
        self._cached_window: Any = None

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

    def check_desktop_state(self) -> DesktopState:
        locked, interactive, detail = self._is_desktop_locked_or_non_interactive()
        win = None
        if not locked:
            win = self._find_wechat_window()
        self._cached_window = win
        return DesktopState(
            desktop_locked=locked,
            interactive=interactive,
            wechat_running=win is not None,
            detail=detail,
        )

    def focus_wechat(self) -> bool:
        win = self._cached_window or self._find_wechat_window()
        if win is None:
            return False
        self._cached_window = win
        try:
            win.SetActive()
            win.SetTopmost(False)
            time.sleep(0.15)
            return True
        except Exception:
            return False

    def search_and_open_chat(self, search_target: str) -> None:
        win = self._cached_window or self._find_wechat_window()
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

    def verify_active_chat_title(self, expected_title: str) -> bool:
        win = self._cached_window or self._find_wechat_window()
        if win is None:
            return False
        expected = expected_title.strip()
        if not expected:
            return True

        # Walk top levels of WeChat UIA tree for chat header / title matching expected_title.
        queue: list[tuple[Any, int]] = [(win, 0)]
        visited = 0
        while queue and visited < 350:
            ctrl, depth = queue.pop(0)
            visited += 1
            name = (getattr(ctrl, "Name", "") or "").strip()
            if depth >= 1 and expected in name:
                return True
            if depth < 8:
                try:
                    for sub in ctrl.GetChildren():
                        queue.append((sub, depth + 1))
                except Exception:
                    continue
        return False

    def paste_and_send_text(self, text: str) -> None:
        win = self._cached_window or self._find_wechat_window()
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
