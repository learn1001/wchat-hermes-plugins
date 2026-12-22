from __future__ import annotations

import threading
from pathlib import Path

from fastapi.testclient import TestClient

from windows_sender.backend import DesktopState, _com_thread_scope, _with_com_thread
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
    assert "[string]$WeFlowExe" in content
    assert "[string]$ChatlogExe" in content
