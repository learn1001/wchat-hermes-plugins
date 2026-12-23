from __future__ import annotations

import ctypes
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from windows_sender.backend import (
    DesktopState,
    TitleVerifyResult,
    Win32UIABackend,
    _com_thread_scope,
    _compute_chat_header_rect,
    _configure_win32_prototypes,
    _encode_bgra_to_png,
    _match_header_ocr_lines,
    _matches_chat_header_title,
    _normalize_ocr_line,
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
