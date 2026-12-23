"""Real Windows integration tests for detached chat window foreground activation and HWND pinning.

Runs automatically on Windows desktops (`pytest tests/integration/test_windows_detached_live.py`):
1. `test_real_win32_detached_foreground_activation_and_restore`:
   Uses real native Win32 windows + real `user32.dll`/`kernel32.dll` (`SetForegroundWindow`,
   `AttachThreadInput`, `GetForegroundWindow`, `GetWindowTextW`) to verify foreground handoff,
   pinned HWND title validation, and foreground restoration — with zero WeChat side effects.
2. `test_live_wechat_detached_window_focus_verify_and_optional_send`:
   Opt-in live test against a real running Windows WeChat detached window when
   `WCHAT_LIVE_WECHAT_DETACHED_TITLE` is set (dry-run focus + verify + restore by default;
   only sends text if `WCHAT_LIVE_WECHAT_SEND_TEXT` is also explicitly set).
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import unittest
from typing import Any, Optional

from windows_sender.backend import Win32UIABackend, _configure_win32_prototypes


class _HwndWrapper:
    """Minimal wrapper exposing NativeWindowHandle & Name for a real Win32 HWND."""

    def __init__(self, hwnd: int, name: str) -> None:
        self.NativeWindowHandle = hwnd
        self.Name = name

    def SetActive(self) -> None:
        return None


@unittest.skipUnless(sys.platform == "win32", "Real Windows Win32 integration test (runs on Windows only)")
class TestWindowsDetachedWindowIntegration(unittest.TestCase):
    def _spawn_win32_window(self, title: str) -> tuple[int, threading.Event, threading.Thread]:
        """Create a real visible Win32 top-level window on a dedicated message-pump thread."""
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        WS_OVERLAPPEDWINDOW = 0x00CF0000
        WS_VISIBLE = 0x10000000
        WM_QUIT = 0x0012
        SW_SHOWNORMAL = 1

        ready = threading.Event()
        stop_evt = threading.Event()
        holder: dict[str, Any] = {"hwnd": 0, "error": None}

        class _MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_uint),
                ("pt_x", ctypes.c_long),
                ("pt_y", ctypes.c_long),
            ]

        user32.CreateWindowExW.argtypes = [
            ctypes.c_uint,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.DestroyWindow.argtypes = [ctypes.c_void_p]
        user32.DestroyWindow.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
        user32.PeekMessageW.restype = ctypes.c_int
        user32.TranslateMessage.argtypes = [ctypes.c_void_p]
        user32.DispatchMessageW.argtypes = [ctypes.c_void_p]

        def _pump() -> None:
            try:
                hinst = kernel32.GetModuleHandleW(None)
                # Built-in system window class 'STATIC' avoids custom WndProc lifetime issues.
                hwnd = user32.CreateWindowExW(
                    0,
                    "STATIC",
                    title,
                    WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                    120,
                    120,
                    480,
                    360,
                    None,
                    None,
                    hinst,
                    None,
                )
                if not hwnd:
                    holder["error"] = f"CreateWindowExW failed (err={ctypes.get_last_error()})"
                    ready.set()
                    return
                user32.ShowWindow(hwnd, SW_SHOWNORMAL)
                holder["hwnd"] = int(hwnd)
                ready.set()

                msg = _MSG()
                while not stop_evt.is_set():
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == WM_QUIT:
                            stop_evt.set()
                            break
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))
                    time.sleep(0.02)
                user32.DestroyWindow(hwnd)
            except Exception as exc:
                holder["error"] = repr(exc)
                ready.set()

        th = threading.Thread(target=_pump, daemon=True)
        th.start()
        self.assertTrue(ready.wait(timeout=5.0), "Timed out creating Win32 test window")
        self.assertIsNone(holder["error"], f"Failed to create Win32 window: {holder['error']}")
        self.assertGreater(holder["hwnd"], 0)
        return int(holder["hwnd"]), stop_evt, th

    def test_real_win32_detached_foreground_activation_and_restore(self) -> None:
        """Verify real AttachThreadInput + SetForegroundWindow handoff, pinned HWND title check, and restore."""
        backend = Win32UIABackend(idle_threshold_ms=0, restore_focus=True, restore_clipboard=False)
        state = backend.check_desktop_state()
        if state.desktop_locked or not state.interactive:
            self.skipTest(f"Interactive Windows desktop unavailable: {state.detail}")

        hwnd_user, stop_user, th_user = self._spawn_win32_window("HermesUserEditorTest")
        hwnd_chat, stop_chat, th_chat = self._spawn_win32_window("机器人测试(5)")
        try:
            # Start with the simulated user window in the foreground, detached chat behind it.
            fg_user = backend._bring_hwnd_to_foreground(hwnd_user)
            if not fg_user.ok:
                self.skipTest(f"Desktop refused foreground activation in this session: {fg_user.detail}")

            ctx = backend.capture_send_context()
            self.assertEqual(ctx.prev_foreground_hwnd, hwnd_user)

            # Activate the detached chat window from a different thread via AttachThreadInput + SetForegroundWindow.
            fg_chat = backend._bring_hwnd_to_foreground(hwnd_chat, _HwndWrapper(hwnd_chat, "机器人测试(5)"))
            self.assertTrue(fg_chat.ok, f"Failed to foreground detached window: {fg_chat.detail}")
            self.assertEqual(fg_chat.actual_foreground_hwnd, hwnd_chat)
            self.assertEqual(int(backend._user32.GetForegroundWindow() or 0), hwnd_chat)

            # Pin the HWND and verify title directly against the live foreground HWND.
            ctx.target_hwnd = hwnd_chat
            backend._set_active_chat_window(_HwndWrapper(hwnd_chat, "机器人测试(5)"), detached=True, hwnd=hwnd_chat)
            vres = backend.verify_detached_chat_title_detail("机器人测试", expected_hwnd=hwnd_chat)
            self.assertTrue(vres.verified, f"Detached title verification failed: {vres}")
            self.assertEqual(vres.hwnd, hwnd_chat)

            # Restore back to the user's original window cleanly.
            backend.restore_send_context(ctx)
            time.sleep(0.08)
            self.assertEqual(int(backend._user32.GetForegroundWindow() or 0), hwnd_user)
        finally:
            stop_chat.set()
            stop_user.set()
            th_chat.join(timeout=2.0)
            th_user.join(timeout=2.0)

    def test_live_wechat_detached_window_focus_verify_and_optional_send(self) -> None:
        """Live test against a real Windows WeChat detached chat window (gated by WCHAT_LIVE_WECHAT_DETACHED_TITLE)."""
        target_title = os.getenv("WCHAT_LIVE_WECHAT_DETACHED_TITLE", "").strip()
        if not target_title:
            self.skipTest("Set WCHAT_LIVE_WECHAT_DETACHED_TITLE=<group name> to run live WeChat detached window test")

        send_text = os.getenv("WCHAT_LIVE_WECHAT_SEND_TEXT", "").strip()
        backend = Win32UIABackend(idle_threshold_ms=0, restore_focus=True, restore_clipboard=True)
        state = backend.check_desktop_state()
        self.assertFalse(state.desktop_locked, f"Desktop locked: {state.detail}")
        self.assertTrue(state.wechat_running, "WeChat window not detected")

        with backend.ui_session() as ctx:
            focus_res = backend.try_focus_detached_chat_detail(target_title)
            self.assertTrue(focus_res.found, f"Detached WeChat window for {target_title!r} not found")
            self.assertTrue(focus_res.focused, f"Failed to bring detached window to foreground: {focus_res.detail}")
            self.assertGreater(focus_res.hwnd, 0)
            self.assertEqual(int(backend._user32.GetForegroundWindow() or 0), focus_res.hwnd)

            vres = backend.verify_detached_chat_title_detail(target_title, expected_hwnd=focus_res.hwnd)
            self.assertTrue(vres.verified, f"Detached window title verification failed: {vres}")
            self.assertEqual(vres.hwnd, focus_res.hwnd)

            composer_ok = backend.focus_detached_composer(expected_hwnd=focus_res.hwnd)
            self.assertTrue(composer_ok, "Detached window lost foreground focus while focusing composer")
            self.assertEqual(int(backend._user32.GetForegroundWindow() or 0), focus_res.hwnd)

            if send_text:
                backend.paste_and_send_text(send_text, expected_hwnd=focus_res.hwnd)

        # After ui_session exits, original foreground window (if distinct) should be restored best-effort.
        self.assertTrue(ctx.target_hwnd == focus_res.hwnd)
