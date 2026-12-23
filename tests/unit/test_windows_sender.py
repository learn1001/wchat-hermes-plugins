from __future__ import annotations

import ctypes
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from windows_sender.backend import (
    DesktopState,
    DetachedFocusResult,
    ForegroundFocusResult,
    OcrBox,
    PrePasteGuardError,
    SendContext,
    TitleVerifyResult,
    Win32UIABackend,
    _com_thread_scope,
    _compute_chat_header_rect,
    _compute_detached_input_click_point,
    _compute_idle_ms,
    _compute_main_input_click_point,
    _compute_session_sidebar_rect,
    _configure_win32_prototypes,
    _encode_bgra_to_png,
    _find_detached_chat_window_in_root,
    _find_ocr_box_matching_popout_menu,
    _find_ocr_box_matching_title,
    _is_wechat_process_name,
    _list_detached_chat_titles_in_root,
    _match_header_ocr_lines,
    _matches_chat_header_title,
    _normalize_ocr_line,
    _parse_winrt_ocr_boxes,
    _verify_title_in_uia_tree,
    _verify_title_with_uia_and_ocr,
    _with_com_thread,
)
from windows_sender.server import create_sender_app


class FakeDesktopBackend:
    def __init__(self) -> None:
        self.state = DesktopState(desktop_locked=False, interactive=True, wechat_running=True, detail="Default")
        self.active_title = "Windows测试群"
        self.pasted_texts: list[str] = []
        self.opened_targets: list[str] = []

    def check_desktop_state(self) -> DesktopState:
        return self.state

    def focus_wechat(self) -> bool:
        return True

    def search_and_open_chat(self, search_target: str) -> None:
        self.opened_targets.append(search_target)

    def verify_active_chat_title(self, expected_title: str) -> bool:
        return expected_title == self.active_title

    def paste_and_send_text(self, text: str) -> None:
        self.pasted_texts.append(text)


def test_windows_sender_health_auth_and_send_ok() -> None:
    backend = FakeDesktopBackend()
    app = create_sender_app(backend, api_token="win_secret")
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        assert client.post("/send", json={"target": "Windows测试群", "text": "hi"}).status_code == 401

        r = client.post(
            "/send",
            headers={"X-Sender-Token": "win_secret"},
            json={"target": "Windows测试群", "text": "你好 Windows", "expectedWindowTitle": "Windows测试群"},
        )
        assert r.status_code == 200
        assert r.json()["executed"] is True
        assert backend.opened_targets == ["Windows测试群"]
        assert backend.pasted_texts == ["你好 Windows"]


def test_windows_sender_blocks_locked_desktop_missing_window_and_title_mismatch() -> None:
    backend = FakeDesktopBackend()
    app = create_sender_app(backend)
    with TestClient(app) as client:
        # 1. Locked desktop -> 409 DESKTOP_LOCKED, never pastes
        backend.state = DesktopState(desktop_locked=True, interactive=False, wechat_running=False, detail="Locked")
        r_lock = client.post("/send", json={"target": "Windows测试群", "text": "lock test"})
        assert r_lock.status_code == 409
        assert r_lock.json()["error_code"] == "DESKTOP_LOCKED"
        assert backend.pasted_texts == []

        # 2. Missing WeChat window -> 503 WECHAT_WINDOW_NOT_FOUND
        backend.state = DesktopState(desktop_locked=False, interactive=True, wechat_running=False, detail="Default")
        r_miss = client.post("/send", json={"target": "Windows测试群", "text": "missing test"})
        assert r_miss.status_code == 503
        assert r_miss.json()["error_code"] == "WECHAT_WINDOW_NOT_FOUND"
        assert backend.pasted_texts == []

        # 3. Window title mismatch -> 422 WINDOW_TITLE_MISMATCH, never pastes
        backend.state = DesktopState(desktop_locked=False, interactive=True, wechat_running=True, detail="Default")
        backend.active_title = "另一个群"
        r_mis = client.post(
            "/send",
            json={"target": "Windows测试群", "text": "不能发错群", "expectedWindowTitle": "Windows测试群"},
        )
        assert r_mis.status_code == 422
        assert r_mis.json()["error_code"] == "WINDOW_TITLE_MISMATCH"
        assert backend.pasted_texts == []


def test_com_thread_scope_initializes_and_cleans_up_on_success_exception_and_changed_mode() -> None:
    calls: list[str] = []

    class _FakeOle32:
        def __init__(self, hr: int) -> None:
            self._hr = hr

        def CoInitialize(self, arg: object) -> int:
            calls.append(f"CoInitialize:{arg}")
            return self._hr

        def CoUninitialize(self) -> None:
            calls.append("CoUninitialize")

    tl = threading.local()
    tl.cached_window = object()

    with _com_thread_scope(_FakeOle32(0), tl):
        assert tl.cached_window is not None
    assert tl.cached_window is None
    assert calls == ["CoInitialize:None", "CoUninitialize"]

    # Exception must still invoke CoUninitialize when CoInitialize returned S_OK / S_FALSE
    calls.clear()
    try:
        with _com_thread_scope(_FakeOle32(1), tl):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert calls == ["CoInitialize:None", "CoUninitialize"]

    # RPC_E_CHANGED_MODE (0x80010106) -> do not call CoUninitialize
    calls.clear()
    with _com_thread_scope(_FakeOle32(0x80010106 - 0x100000000), tl):
        pass
    assert calls == ["CoInitialize:None"]


def test_with_com_thread_decorator_on_backend_method() -> None:
    events: list[str] = []

    class _DummyOle:
        def CoInitialize(self, _arg: object) -> int:
            events.append("init")
            return 0

        def CoUninitialize(self) -> None:
            events.append("uninit")

    class _DummyBackend:
        def __init__(self) -> None:
            self._ole32 = _DummyOle()
            self._thread_state = threading.local()

        @_with_com_thread
        def run(self) -> str:
            events.append("work")
            return "ok"

    assert _DummyBackend().run() == "ok"
    assert events == ["init", "work", "uninit"]


def test_win_stack_ps1_avoids_powershell_automatic_args_param() -> None:
    ps1 = Path(__file__).resolve().parents[2] / "scripts" / "win_stack.ps1"
    content = ps1.read_text(encoding="utf-8")
    assert "function Start-Bg([string]$Name, [string[]]$PythonArgs)" in content
    assert "[string[]]$Args)" not in content
    assert "[string]$ReadBackend" in content
    assert "[string]$ChatlogExe" in content
    assert "function Find-WxExportReader" in content
    assert '"wxexport"' in content
    assert "wxexport_reader" in content
    assert "5035" in content
    assert "/api/v1/session?format=json&limit=200" in content
    assert "WeFlow" not in content
    assert "weflow" not in content.lower()


def test_windows_header_title_verification_blocks_sidebar_searchbox_and_substring() -> None:
    # P0-1: exact title or exact + member count only; NEVER substring
    assert _matches_chat_header_title("测试群", "测试群") is True
    assert _matches_chat_header_title("测试群(12)", "测试群") is True
    assert _matches_chat_header_title("测试群（8）", "测试群") is True
    assert _matches_chat_header_title("测试群2", "测试群") is False
    assert _matches_chat_header_title("我的测试群", "测试群") is False
    assert _matches_chat_header_title("测试群", "") is False

    class _Rect:
        def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

    class _Ctrl:
        def __init__(self, name: str, ctrl_type: str, rect: _Rect, children=None) -> None:
            self.Name = name
            self.ControlTypeName = ctrl_type
            self.BoundingRectangle = rect
            self._children = children or []

        def GetChildren(self):
            return self._children

    # Target name appears in sidebar, search EditControl, and chat body — real header is a different chat!
    wrong_chat_window = _Ctrl(
        "微信",
        "WindowControl",
        _Rect(0, 0, 1000, 700),
        children=[
            _Ctrl("测试群", "ListItemControl", _Rect(60, 80, 220, 120)),   # left sidebar (<25% width)
            _Ctrl("测试群", "EditControl", _Rect(350, 30, 600, 60)),       # search/edit box (excluded type)
            _Ctrl("测试群", "TextControl", _Rect(350, 300, 600, 340)),     # message bubble in body (>140px)
            _Ctrl("老板私聊", "TextControl", _Rect(350, 25, 600, 65)),     # actual header
        ],
    )
    assert _verify_title_in_uia_tree(wrong_chat_window, "测试群") is False

    # Right-top header matches exact title + group member count -> True
    right_chat_window = _Ctrl(
        "微信",
        "WindowControl",
        _Rect(0, 0, 1000, 700),
        children=[
            _Ctrl("测试群(15)", "TextControl", _Rect(350, 25, 600, 65)),
        ],
    )
    assert _verify_title_in_uia_tree(right_chat_window, "测试群") is True


def test_windows_sender_requires_expected_title_and_returns_unknown_on_post_paste_error() -> None:
    backend = FakeDesktopBackend()
    app = create_sender_app(backend, require_expected_title=True)
    with TestClient(app) as client:
        # P1-8: missing expectedWindowTitle rejected with 400
        r_req = client.post("/send", json={"target": "Windows测试群", "text": "未传标题"})
        assert r_req.status_code == 400
        assert r_req.json()["error_code"] == "EXPECTED_TITLE_REQUIRED"
        assert backend.pasted_texts == []

        # P0-6: post-paste error returns 500 with executed=None & UI_STATE_UNKNOWN
        def _boom(_text: str) -> None:
            raise RuntimeError("SendKeys interrupted after Ctrl+V")

        backend.paste_and_send_text = _boom  # type: ignore[method-assign]
        r_unk = client.post(
            "/send",
            json={"target": "Windows测试群", "text": "粘贴中断", "expectedWindowTitle": "Windows测试群"},
        )
        assert r_unk.status_code == 500
        body = r_unk.json()
        assert body["executed"] is None
        assert body["error_code"] == "UI_STATE_UNKNOWN"


def test_win32_64bit_clipboard_prototypes_and_high_pointer_address() -> None:
    class _Fn:
        def __init__(self, impl):
            self._impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._impl(*args)

    buf = ctypes.create_string_buffer(256)
    real_addr = ctypes.addressof(buf)
    high_64bit_hglobal = 0x000001A2B3C4D5E0  # > 32-bit INT_MAX; overflows without c_void_p
    seen: dict[str, object] = {}

    class _FakeKernel32:
        GlobalAlloc = _Fn(lambda flags, size: high_64bit_hglobal)
        GlobalLock = _Fn(lambda h: seen.setdefault("locked_h", h) and real_addr)
        GlobalUnlock = _Fn(lambda h: seen.setdefault("unlocked_h", h) and 1)
        GlobalFree = _Fn(lambda h: seen.setdefault("freed_h", h) and None)

    class _FakeUser32:
        OpenClipboard = _Fn(lambda hwnd: 1)
        EmptyClipboard = _Fn(lambda: 1)
        SetClipboardData = _Fn(lambda fmt, h: seen.setdefault("clip_h", h) and h)
        CloseClipboard = _Fn(lambda: 1)
        OpenInputDesktop = _Fn(lambda *a: 1)
        CloseDesktop = _Fn(lambda *a: 1)
        GetUserObjectInformationW = _Fn(lambda *a: 1)
        GetForegroundWindow = _Fn(lambda: 1)
        IsIconic = _Fn(lambda *a: 0)
        IsWindowVisible = _Fn(lambda *a: 1)
        ShowWindow = _Fn(lambda *a: 1)
        GetWindowRect = _Fn(lambda *a: 1)
        GetWindowDC = _Fn(lambda *a: 1)
        GetDC = _Fn(lambda *a: 1)
        ReleaseDC = _Fn(lambda *a: 1)
        PrintWindow = _Fn(lambda *a: 1)

    u32, k32 = _FakeUser32(), _FakeKernel32()
    _configure_win32_prototypes(u32, k32)
    assert k32.GlobalAlloc.restype is ctypes.c_void_p
    assert k32.GlobalLock.argtypes == [ctypes.c_void_p]
    assert k32.GlobalLock.restype is ctypes.c_void_p
    assert u32.SetClipboardData.argtypes == [ctypes.c_uint, ctypes.c_void_p]
    assert u32.SetClipboardData.restype is ctypes.c_void_p

    # Invoke _set_clipboard_text on a headless instance with our 64-bit fake DLLs
    backend = object.__new__(Win32UIABackend)
    backend._user32 = u32
    backend._kernel32 = k32
    backend._set_clipboard_text("机器人测试")
    assert seen["locked_h"] == high_64bit_hglobal
    assert seen["unlocked_h"] == high_64bit_hglobal
    assert seen["clip_h"] == high_64bit_hglobal
    written = buf.raw[: len("机器人测试".encode("utf-16-le"))].decode("utf-16-le")
    assert written == "机器人测试"


def test_wechat42_qt_opaque_window_header_ocr_verification_and_fail_closed() -> None:
    class _Rect:
        def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

    class _QtCtrl:
        def __init__(self, name: str, cls: str, ctrl_type: str, rect: _Rect, children=None) -> None:
            self.Name = name
            self.ClassName = cls
            self.ControlTypeName = ctrl_type
            self.BoundingRectangle = rect
            self._children = children or []

        def GetChildren(self):
            return self._children

    # Exact UIA tree observed on Windows WeChat 4.2.1.57 (GPU self-drawn MMUIRenderSubWindowHW)
    qt_win = _QtCtrl(
        "微信",
        "Qt51514QWindowIcon",
        "WindowControl",
        _Rect(100, 50, 1100, 750),
        children=[
            _QtCtrl(
                "Weixin",
                "",
                "PaneControl",
                _Rect(100, 50, 1100, 750),
                children=[_QtCtrl("MMUIRenderSubWindowHW", "", "PaneControl", _Rect(100, 50, 1100, 750))],
            )
        ],
    )

    # Header crop strictly stays inside right-top header region (excludes sidebar & message body)
    hdr = _compute_chat_header_rect((100, 50, 1100, 750))
    assert hdr is not None
    assert hdr[0] >= 100 + 280  # strictly right of left nav/sidebar
    assert hdr[3] <= 50 + 100   # strictly top header bar

    # Pure stdlib PNG encoder outputs valid PNG signature
    png = _encode_bgra_to_png(bytes([200, 150, 100, 255] * 8), 4, 2)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")

    # CJK OCR spacing normalization handles WinRT spaces & group member counts without allowing substrings
    assert _normalize_ocr_line("机 器 人 测 试 ( 12 )") == "机器人测试(12)"
    assert _match_header_ocr_lines(["机 器 人 测 试"], "机器人测试")[0] is True
    assert _match_header_ocr_lines(["机器人测试（8）"], "机器人测试")[0] is True
    assert _match_header_ocr_lines(["机器人测试2"], "机器人测试")[0] is False
    assert _match_header_ocr_lines(["机器人测试群"], "机器人测试")[0] is False

    # 1. Qt 4.2 window + OCR matches Chinese group name with count -> verified=True (method=header_ocr)
    res_ok = _verify_title_with_uia_and_ocr(
        qt_win,
        "机器人测试",
        capture_header_png=lambda _w, _r: png,
        ocr_png=lambda _b: ["机 器 人 测 试 (5)"],
    )
    assert res_ok.verified is True
    assert res_ok.method == "header_ocr"

    # 2. Qt 4.2 window + wrong/similar group name -> WINDOW_TITLE_MISMATCH
    res_wrong = _verify_title_with_uia_and_ocr(
        qt_win,
        "机器人测试",
        capture_header_png=lambda _w, _r: png,
        ocr_png=lambda _b: ["机器人测试2(5)"],
    )
    assert res_wrong.verified is False
    assert res_wrong.error_code == "WINDOW_TITLE_MISMATCH"

    # 3. Qt 4.2 window + OCR unavailable -> fail-closed WINDOW_TITLE_UNVERIFIABLE
    res_unavail = _verify_title_with_uia_and_ocr(
        qt_win,
        "机器人测试",
        capture_header_png=lambda _w, _r: png,
        ocr_png=lambda _b: None,
    )
    assert res_unavail.verified is False
    assert res_unavail.error_code == "WINDOW_TITLE_UNVERIFIABLE"

    # 4. Server integrates TitleVerifyResult and NEVER pastes on failure, while diagnostic mode exposes strict=False
    class _DetailBackend(FakeDesktopBackend):
        def __init__(self) -> None:
            super().__init__()
            self.verify_result = TitleVerifyResult(
                verified=False,
                method="header_ocr",
                error_code="WINDOW_TITLE_UNVERIFIABLE",
                detail="OCR unavailable",
            )

        def verify_active_chat_title_detail(self, expected_title: str) -> TitleVerifyResult:
            return self.verify_result

    db = _DetailBackend()
    with TestClient(create_sender_app(db, require_expected_title=True)) as client:
        assert client.get("/health").json()["strict_title_verification"] is True
        r_fail = client.post(
            "/send",
            json={"target": "机器人测试", "text": "绝不粘贴", "expectedWindowTitle": "机器人测试"},
        )
        assert r_fail.status_code == 422
        assert r_fail.json()["error_code"] == "WINDOW_TITLE_UNVERIFIABLE"
        assert db.pasted_texts == []

    # Diagnostic opt-in bypass only when require_expected_title=False
    with TestClient(create_sender_app(db, require_expected_title=False)) as client_diag:
        assert client_diag.get("/health").json()["strict_title_verification"] is False
        r_diag = client_diag.post(
            "/send",
            json={"target": "机器人测试", "text": "仅诊断", "expectedWindowTitle": "机器人测试"},
        )
        assert r_diag.status_code == 200
        assert db.pasted_texts == ["仅诊断"]


def test_detached_window_discovery_enforces_wechat_process_ownership_and_exact_title() -> None:
    class _Win:
        def __init__(self, name: str, cls: str, pid: int, hwnd: int) -> None:
            self.Name = name
            self.ClassName = cls
            self.ProcessId = pid
            self.NativeWindowHandle = hwnd

    class _Root:
        def __init__(self, wins) -> None:
            self._wins = wins

        def GetChildren(self):
            return self._wins

    proc_names = {
        100: r"C:\Windows\System32\notepad.exe",
        200: r"D:\Weixin\Weixin.exe",
        300: r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    }
    root = _Root(
        [
            _Win("机器人测试", "Notepad", 100, 1001),                    # Non-WeChat process -> MUST be ignored!
            _Win("机器人测试", "Chrome_WidgetWin_1", 300, 1002),         # Non-WeChat process -> MUST be ignored!
            _Win("微信", "Qt51514QWindowIcon", 200, 1003),              # Main WeChat window -> excluded
            _Win("机器人测试2(5)", "Qt51514QWindowIcon", 200, 1004),     # Substring title -> MUST be ignored!
            _Win("机器人测试(5)", "Qt51514QWindowIcon", 200, 1005),      # Exact WeChat detached chat window!
        ]
    )

    assert _is_wechat_process_name(r"D:\Weixin\Weixin.exe") is True
    assert _is_wechat_process_name(r"C:\Program Files\Tencent\WeChat\WeChat.exe") is True
    assert _is_wechat_process_name(r"C:\Windows\System32\notepad.exe") is False

    matched = _find_detached_chat_window_in_root(
        root,
        "机器人测试",
        wechat_pids=set(),
        get_process_name=lambda pid: proc_names.get(pid, ""),
        exclude_hwnds={1003},
    )
    assert matched is not None
    assert matched.NativeWindowHandle == 1005

    # When no WeChat detached window matches, Notepad/Chrome with same title is NEVER returned
    assert (
        _find_detached_chat_window_in_root(
            _Root([_Win("机器人测试", "Notepad", 100, 1001)]),
            "机器人测试",
            wechat_pids={200},
            get_process_name=lambda pid: proc_names.get(pid, ""),
        )
        is None
    )

    titles = _list_detached_chat_titles_in_root(
        root,
        wechat_pids={200},
        get_process_name=lambda pid: proc_names.get(pid, ""),
    )
    assert titles == ["机器人测试2(5)", "机器人测试(5)"]

    # Safe composer click geometry & 32-bit tick wrap-around math
    pt = _compute_detached_input_click_point((100, 50, 700, 650))
    assert pt is not None
    assert 100 < pt[0] < 400  # safely left of bottom-right Send button
    assert 550 <= pt[1] <= 600
    assert _compute_detached_input_click_point((0, 0, 150, 150)) is None

    assert _compute_idle_ms(5000, 3500) == 1500
    assert _compute_idle_ms(100, 0xFFFFFF00) == 356  # wraps cleanly across 2^32


def test_windows_sender_detached_first_fastpath_detached_only_and_session_restore() -> None:
    from contextlib import contextmanager

    class _DetachedBackend(FakeDesktopBackend):
        def __init__(self, detached_windows: set[str]) -> None:
            super().__init__()
            self.detached_windows = set(detached_windows)
            self.idle_threshold_ms = 1200
            self.events: list[str] = []
            self._active_detached: str = ""

        def list_detached_chat_titles(self) -> list[str]:
            return sorted(self.detached_windows)

        def wait_for_user_idle(self) -> tuple[bool, int]:
            self.events.append("wait_idle")
            return True, 1500

        @contextmanager
        def ui_session(self):
            self.events.append("session_enter")
            try:
                yield SendContext()
            finally:
                self.events.append("session_restore")

        def try_focus_detached_chat(self, expected_title: str) -> bool:
            self.events.append(f"try_detached:{expected_title}")
            if expected_title in self.detached_windows:
                self._active_detached = expected_title
                return True
            self._active_detached = ""
            return False

        def verify_detached_chat_title_detail(self, expected_title: str) -> TitleVerifyResult:
            if self._active_detached == expected_title:
                return TitleVerifyResult(verified=True, method="detached_window", detail="matched")
            return TitleVerifyResult(verified=False, method="detached_window", error_code="WINDOW_TITLE_MISMATCH")

    # 1. Detached window open -> skips Ctrl+F search completely, waits for idle, restores desktop in finally
    b1 = _DetachedBackend({"机器人测试"})
    with TestClient(create_sender_app(b1, require_expected_title=True, detached_only=False)) as client:
        h = client.get("/health").json()
        assert h["detached_chat_windows"] == ["机器人测试"]
        assert h["detached_only"] is False
        assert h["idle_threshold_ms"] == 1200

        r = client.post(
            "/send",
            json={"target": "机器人测试", "text": "独立窗口直发", "expectedWindowTitle": "机器人测试"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["executed"] is True
        assert body["route"] == "detached_window"
        assert b1.opened_targets == []  # ZERO Ctrl+F search!
        assert b1.pasted_texts == ["独立窗口直发"]
        assert b1.events == ["wait_idle", "session_enter", "try_detached:机器人测试", "session_restore"]

    # 2. detached_only=True with no detached window -> 422 DETACHED_WINDOW_NOT_FOUND, never searches or pastes, still restores
    b2 = _DetachedBackend(set())
    with TestClient(create_sender_app(b2, require_expected_title=True, detached_only=True)) as client:
        r = client.post(
            "/send",
            json={"target": "机器人测试", "text": "拒绝回退搜索", "expectedWindowTitle": "机器人测试"},
        )
        assert r.status_code == 422
        assert r.json()["error_code"] == "DETACHED_WINDOW_NOT_FOUND"
        assert b2.opened_targets == []
        assert b2.pasted_texts == []
        assert b2.events[-1] == "session_restore"

    # 3. detached_only=False with no detached window -> smoothly falls back to main window search
    b3 = _DetachedBackend(set())
    b3.active_title = "机器人测试"
    with TestClient(create_sender_app(b3, require_expected_title=True, detached_only=False)) as client:
        r = client.post(
            "/send",
            json={"target": "机器人测试", "text": "主窗口回退", "expectedWindowTitle": "机器人测试"},
        )
        assert r.status_code == 200
        assert r.json()["route"] == "main_window_search"
        assert b3.opened_targets == ["机器人测试"]
        assert b3.pasted_texts == ["主窗口回退"]
        assert b3.events[-1] == "session_restore"


def test_send_context_captures_and_restores_clipboard_focus_cursor_and_nested_com() -> None:
    # Nested _com_thread_scope calls CoInitialize/CoUninitialize only once at outermost boundary
    com_calls: list[str] = []

    class _Ole:
        def CoInitialize(self, _arg: object) -> int:
            com_calls.append("init")
            return 0

        def CoUninitialize(self) -> None:
            com_calls.append("uninit")

    tl = threading.local()
    with _com_thread_scope(_Ole(), tl):
        tl.active_chat_window = "detached_handle"
        with _com_thread_scope(_Ole(), tl):
            assert tl.active_chat_window == "detached_handle"
        assert tl.active_chat_window == "detached_handle"
    assert tl.active_chat_window is None
    assert com_calls == ["init", "uninit"]

    # Capture & restore clipboard text, foreground HWND, and cursor pos
    restored: dict[str, object] = {}
    orig_buf = ctypes.create_unicode_buffer("用户原本复制的代码")
    orig_addr = ctypes.addressof(orig_buf)
    write_buf = ctypes.create_string_buffer(256)
    write_addr = ctypes.addressof(write_buf)

    class _FakeK32:
        def GlobalAlloc(self, _flags, _size):
            return 0x0000010000001234

        def GlobalLock(self, h):
            return orig_addr if h == 0x99 else write_addr

        def GlobalUnlock(self, _h):
            return 1

        def GlobalFree(self, _h):
            return None

        def GetTickCount(self):
            return 5000

    fg_now = {"hwnd": 7777}

    class _FakeU32:
        def GetForegroundWindow(self):
            return fg_now["hwnd"]

        def IsWindow(self, hwnd):
            return 1 if hwnd in {7777, 8888} else 0

        def IsIconic(self, _hwnd):
            return 0

        def IsWindowVisible(self, _hwnd):
            return 1

        def SetForegroundWindow(self, hwnd):
            restored["fg"] = hwnd
            fg_now["hwnd"] = hwnd
            return 1

        def GetCursorPos(self, pt_ptr):
            pt = ctypes.cast(pt_ptr, ctypes.POINTER(ctypes.c_long))
            pt[0] = 321
            pt[1] = 654
            return 1

        def SetCursorPos(self, x, y):
            restored["cursor"] = (x, y)
            return 1

        def IsClipboardFormatAvailable(self, fmt):
            return 1 if fmt == 13 else 0

        def OpenClipboard(self, _hwnd):
            return 1

        def EmptyClipboard(self):
            return 1

        def GetClipboardData(self, fmt):
            return 0x99 if fmt == 13 else 0

        def SetClipboardData(self, fmt, h):
            restored["clip_fmt"] = fmt
            return h

        def CloseClipboard(self):
            return 1

        def GetLastInputInfo(self, lii_ptr):
            raw = ctypes.cast(lii_ptr, ctypes.POINTER(ctypes.c_uint32))
            raw[1] = 3000  # 2000ms idle when GetTickCount() == 5000
            return 1

    backend = object.__new__(Win32UIABackend)
    backend._user32 = _FakeU32()
    backend._kernel32 = _FakeK32()
    backend.restore_focus = True
    backend.restore_clipboard = True
    backend.idle_threshold_ms = 1200
    backend.idle_wait_max_ms = 500
    backend._thread_state = threading.local()

    idle_ok, idle_ms = backend.wait_for_user_idle()
    assert idle_ok is True and idle_ms == 2000

    ctx = backend.capture_send_context()
    assert ctx.prev_foreground_hwnd == 7777
    assert ctx.prev_cursor_pos == (321, 654)
    assert ctx.clipboard_had_text is True
    assert ctx.clipboard_text == "用户原本复制的代码"

    ctx.target_hwnd = 8888
    fg_now["hwnd"] = 8888
    ctx.cursor_moved = True
    ctx.clipboard_modified = True
    backend.restore_send_context(ctx)

    assert restored["fg"] == 7777
    assert restored["cursor"] == (321, 654)
    assert restored["clip_fmt"] == 13
    expected_bytes = "用户原本复制的代码".encode("utf-16-le")
    assert write_buf.raw[: len(expected_bytes)].decode("utf-16-le") == "用户原本复制的代码"


def test_boxed_ocr_parsing_prepare_endpoint_and_three_tier_routing() -> None:
    from contextlib import contextmanager

    # 1. Sidebar/composer geometry and boxed OCR matching
    sidebar = _compute_session_sidebar_rect((100, 50, 1100, 750))
    assert sidebar is not None
    assert 140 <= sidebar[0] <= 180 and sidebar[2] <= 460
    main_pt = _compute_main_input_click_point((100, 50, 1100, 750))
    assert main_pt is not None
    assert main_pt[0] > sidebar[2]  # strictly inside right chat pane

    boxes = _parse_winrt_ocr_boxes(
        "12|40|90|22|机器人测试2\n"
        "12|95|88|22|机 器 人 测 试 (5)\n"
        "10|150|110|24|独立窗口显示\n"
    )
    assert len(boxes) == 3
    title_box = _find_ocr_box_matching_title(boxes, "机器人测试")
    assert title_box is not None and title_box.top == 95
    menu_box = _find_ocr_box_matching_popout_menu(boxes)
    assert menu_box is not None and menu_box.top == 150

    # 2. POST /prepare + 3-tier /send routing (detached_window -> main_window_direct -> main_window_search)
    class _ThreeTierBackend(FakeDesktopBackend):
        def __init__(self) -> None:
            super().__init__()
            self.detached_windows: set[str] = set()
            self.focused_main_composer = 0
            self.prepared_calls: list[tuple[str, str]] = []
            self.sessions_restored = 0

        @contextmanager
        def ui_session(self):
            try:
                yield SendContext()
            finally:
                self.sessions_restored += 1

        def prepare_detached_chat(self, search_target: str, expected_title: str) -> dict[str, object]:
            self.prepared_calls.append((search_target, expected_title))
            if expected_title in self.detached_windows:
                return {"prepared": True, "route": "already_detached", "detail": "already open"}
            self.detached_windows.add(expected_title)
            return {"prepared": True, "route": "detached_created", "detail": "auto popped out"}

        def try_focus_detached_chat(self, expected_title: str) -> bool:
            return expected_title in self.detached_windows

        def verify_detached_chat_title_detail(self, expected_title: str) -> TitleVerifyResult:
            ok = expected_title in self.detached_windows
            return TitleVerifyResult(verified=ok, method="detached_window")

        def focus_main_composer(self) -> None:
            self.focused_main_composer += 1

    b = _ThreeTierBackend()
    b.active_title = "机器人测试"
    with TestClient(create_sender_app(b, api_token="tok", require_expected_title=True)) as client:
        # Unauthenticated /prepare rejected
        assert client.post("/prepare", json={"targets": [{"target": "机器人测试"}]}).status_code == 401

        # Tier 2 (main_window_direct): before /prepare, main window is ALREADY on 机器人测试 -> skips Ctrl+F!
        r_direct = client.post(
            "/send",
            headers={"X-Sender-Token": "tok"},
            json={"target": "机器人测试", "text": "主窗口直发", "expectedWindowTitle": "机器人测试"},
        )
        assert r_direct.status_code == 200
        assert r_direct.json()["route"] == "main_window_direct"
        assert b.opened_targets == []
        assert b.focused_main_composer == 1

        # Tier 3 (main_window_search): main window on another chat -> falls back to Ctrl+F search
        b.active_title = "别的群"
        orig_search = b.search_and_open_chat

        def _search_switches(t: str) -> None:
            orig_search(t)
            b.active_title = t

        b.search_and_open_chat = _search_switches  # type: ignore[method-assign]
        r_search = client.post(
            "/send",
            headers={"X-Sender-Token": "tok"},
            json={"target": "机器人测试", "text": "切群发送", "expectedWindowTitle": "机器人测试"},
        )
        assert r_search.status_code == 200
        assert r_search.json()["route"] == "main_window_search"
        assert b.opened_targets == ["机器人测试"]

        # Automatic startup /prepare pops out detached window, then Tier 1 (detached_window) takes over
        r_prep = client.post(
            "/prepare",
            headers={"X-Sender-Token": "tok"},
            json={"targets": [{"target": "机器人测试", "expectedWindowTitle": "机器人测试"}]},
        )
        assert r_prep.status_code == 200
        assert r_prep.json()["prepared"] is True
        assert r_prep.json()["results"][0]["route"] == "detached_created"

        r_det = client.post(
            "/send",
            headers={"X-Sender-Token": "tok"},
            json={"target": "机器人测试", "text": "独立窗口发送", "expectedWindowTitle": "机器人测试"},
        )
        assert r_det.status_code == 200
        assert r_det.json()["route"] == "detached_window"
        assert b.opened_targets == ["机器人测试"]  # no additional Ctrl+F
        assert b.sessions_restored == 4


def test_bring_hwnd_to_foreground_attach_thread_input_and_explicit_failure() -> None:
    # 1. Initial SetForegroundWindow blocked by Windows foreground lock -> AttachThreadInput handoff succeeds and detaches cleanly
    calls: list[tuple] = []
    fg_state = {"hwnd": 1111, "attached": False}

    class _FakeK32:
        def GetCurrentThreadId(self):
            return 9001

    class _FakeU32:
        def IsWindow(self, hwnd):
            return 1 if hwnd in {1111, 2222} else 0

        def IsIconic(self, hwnd):
            return 0

        def IsWindowVisible(self, hwnd):
            return 1

        def ShowWindow(self, hwnd, cmd):
            calls.append(("ShowWindow", hwnd, cmd))
            return 1

        def GetForegroundWindow(self):
            return fg_state["hwnd"]

        def BringWindowToTop(self, hwnd):
            calls.append(("BringWindowToTop", hwnd))
            return 1

        def SetForegroundWindow(self, hwnd):
            calls.append(("SetForegroundWindow", hwnd, fg_state["attached"]))
            if fg_state["attached"]:
                fg_state["hwnd"] = hwnd
                return 1
            return 0  # blocked until AttachThreadInput is active

        def SetActiveWindow(self, hwnd):
            calls.append(("SetActiveWindow", hwnd))
            return hwnd

        def SetFocus(self, hwnd):
            calls.append(("SetFocus", hwnd))
            return hwnd

        def GetWindowThreadProcessId(self, hwnd, _pid_ptr):
            return {1111: 4001, 2222: 4002}.get(hwnd, 0)

        def AttachThreadInput(self, t1, t2, attach):
            calls.append(("AttachThreadInput", t1, t2, bool(attach)))
            fg_state["attached"] = bool(attach)
            return 1

        def SetWindowPos(self, *args):
            return 1

    b = object.__new__(Win32UIABackend)
    b._user32 = _FakeU32()
    b._kernel32 = _FakeK32()
    b._thread_state = threading.local()

    res_ok = b._bring_hwnd_to_foreground(2222, poll_attempts=2, poll_sleep_s=0.0)
    assert res_ok.ok is True
    assert res_ok.hwnd == 2222
    assert res_ok.actual_foreground_hwnd == 2222
    assert res_ok.attach_attempted is True
    assert res_ok.attach_succeeded is True
    # Every AttachThreadInput(True) MUST have a matching AttachThreadInput(False) detach
    attaches = [c for c in calls if c[0] == "AttachThreadInput" and c[3] is True]
    detaches = [c for c in calls if c[0] == "AttachThreadInput" and c[3] is False]
    assert len(attaches) == len(detaches) == 2

    # 2. Both SetForegroundWindow and AttachThreadInput fail -> explicit WECHAT_FOREGROUND_FAILED
    class _DeniedU32(_FakeU32):
        def SetForegroundWindow(self, hwnd):
            return 0

        def AttachThreadInput(self, t1, t2, attach):
            return 0

    fg_state["hwnd"] = 1111
    b._user32 = _DeniedU32()
    res_fail = b._bring_hwnd_to_foreground(2222, poll_attempts=1, poll_sleep_s=0.0)
    assert res_fail.ok is False
    assert res_fail.error_code == "WECHAT_FOREGROUND_FAILED"
    assert res_fail.actual_foreground_hwnd == 1111
    assert "SetForegroundWindow/AttachThreadInput failed" in res_fail.detail
    assert "attach_failed=" in res_fail.detail


def test_detached_foreground_failure_aborts_before_title_verify_and_pins_hwnd() -> None:
    from contextlib import contextmanager

    # 1. Detached window found but foreground failed -> 503 WECHAT_FOREGROUND_FAILED, title verify NEVER called
    class _DetachedFgFailBackend(FakeDesktopBackend):
        def __init__(self) -> None:
            super().__init__()
            self.title_verify_called = 0
            self.composer_focus_called = 0

        @contextmanager
        def ui_session(self):
            yield SendContext()

        def try_focus_detached_chat_detail(self, expected_title: str) -> DetachedFocusResult:
            return DetachedFocusResult(
                found=True,
                focused=False,
                hwnd=5555,
                actual_foreground_hwnd=1111,
                error_code="WECHAT_FOREGROUND_FAILED",
                detail="SetForegroundWindow/AttachThreadInput failed to foreground WeChat HWND=5555",
            )

        def verify_detached_chat_title_detail(self, expected_title: str, *, expected_hwnd: int = 0) -> TitleVerifyResult:
            self.title_verify_called += 1
            return TitleVerifyResult(verified=True, method="detached_window", hwnd=expected_hwnd)

        def focus_detached_composer(self, *, expected_hwnd: int = 0) -> bool:
            self.composer_focus_called += 1
            return True

    b_fail = _DetachedFgFailBackend()
    with TestClient(create_sender_app(b_fail, require_expected_title=True)) as client:
        r = client.post(
            "/send",
            json={"target": "机器人测试", "text": "不应发送", "expectedWindowTitle": "机器人测试"},
        )
        assert r.status_code == 503
        body = r.json()
        assert body["executed"] is False
        assert body["route"] == "detached_window"
        assert body["error_code"] == "WECHAT_FOREGROUND_FAILED"
        assert "AttachThreadInput" in body["detail"]
        assert b_fail.title_verify_called == 0
        assert b_fail.composer_focus_called == 0
        assert b_fail.opened_targets == []
        assert b_fail.pasted_texts == []

    # 2. Detached window keeps the EXACT SAME pinned HWND across focus -> title verify -> composer -> paste
    class _PinnedHwndBackend(FakeDesktopBackend):
        def __init__(self, *, lose_focus_before_paste: bool = False) -> None:
            super().__init__()
            self.lose_focus_before_paste = lose_focus_before_paste
            self.trace: list[tuple[str, int]] = []

        @contextmanager
        def ui_session(self):
            yield SendContext()

        def try_focus_detached_chat_detail(self, expected_title: str) -> DetachedFocusResult:
            self.trace.append(("focus", 8888))
            return DetachedFocusResult(found=True, focused=True, hwnd=8888, actual_foreground_hwnd=8888)

        def verify_detached_chat_title_detail(self, expected_title: str, *, expected_hwnd: int = 0) -> TitleVerifyResult:
            self.trace.append(("verify", expected_hwnd))
            return TitleVerifyResult(verified=True, method="detached_window", hwnd=expected_hwnd)

        def focus_detached_composer(self, *, expected_hwnd: int = 0) -> bool:
            self.trace.append(("composer", expected_hwnd))
            return True

        def paste_and_send_text(self, text: str, *, expected_hwnd: int = 0) -> None:
            self.trace.append(("paste", expected_hwnd))
            if self.lose_focus_before_paste:
                raise PrePasteGuardError("WECHAT_NOT_FOREGROUND", "Lost foreground before Ctrl+V")
            self.pasted_texts.append(text)

    b_pin = _PinnedHwndBackend()
    with TestClient(create_sender_app(b_pin, require_expected_title=True)) as client:
        r_ok = client.post(
            "/send",
            json={"target": "机器人测试", "text": "上海明天晴 18-24°C", "expectedWindowTitle": "机器人测试"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["route"] == "detached_window"
        assert b_pin.trace == [("focus", 8888), ("verify", 8888), ("composer", 8888), ("paste", 8888)]
        assert b_pin.pasted_texts == ["上海明天晴 18-24°C"]

    # 3. PrePasteGuardError (focus lost right before Ctrl+V) returns 422 executed=False (NOT 500 UI_STATE_UNKNOWN)
    b_lost = _PinnedHwndBackend(lose_focus_before_paste=True)
    with TestClient(create_sender_app(b_lost, require_expected_title=True)) as client:
        r_lost = client.post(
            "/send",
            json={"target": "机器人测试", "text": "焦点丢失", "expectedWindowTitle": "机器人测试"},
        )
        assert r_lost.status_code == 422
        assert r_lost.json()["executed"] is False
        assert r_lost.json()["error_code"] == "WECHAT_NOT_FOREGROUND"
        assert b_lost.pasted_texts == []


def test_verify_title_rejects_zero_or_mismatched_foreground_without_running_ocr() -> None:
    ocr_called = 0

    class _Win:
        Name = "机器人测试"
        NativeWindowHandle = 4444

    class _U32ZeroFg:
        def IsWindow(self, hwnd):
            return 1

        def IsWindowVisible(self, hwnd):
            return 1

        def IsIconic(self, hwnd):
            return 0

        def GetForegroundWindow(self):
            return 0  # NULL foreground HWND must ALSO be rejected!

    b = object.__new__(Win32UIABackend)
    b._user32 = _U32ZeroFg()
    b._thread_state = threading.local()
    b._thread_state.active_chat_window = _Win()
    b._thread_state.active_chat_hwnd = 4444
    b._thread_state.cached_window = _Win()

    def _boom_ocr(_png: bytes):
        nonlocal ocr_called
        ocr_called += 1
        return ["机器人测试"]

    b._header_ocr_fn = _boom_ocr

    det_res = b.verify_detached_chat_title_detail("机器人测试", expected_hwnd=4444)
    assert det_res.verified is False
    assert det_res.error_code == "WECHAT_NOT_FOREGROUND"

    main_res = b.verify_active_chat_title_detail("机器人测试", expected_hwnd=4444)
    assert main_res.verified is False
    assert main_res.error_code == "WECHAT_NOT_FOREGROUND"
    assert ocr_called == 0  # Never invoked OCR once foreground check failed!

    # Pinned HWND mismatch rejected before touching clipboard/SendKeys
    b._thread_state.active_chat_hwnd = 9999
    try:
        b.paste_and_send_text("不应粘贴", expected_hwnd=4444)
        raise AssertionError("Expected PrePasteGuardError on HWND mismatch")
    except PrePasteGuardError as exc:
        assert exc.error_code == "WINDOW_HANDLE_MISMATCH"
