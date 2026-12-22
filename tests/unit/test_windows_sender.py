from __future__ import annotations

from fastapi.testclient import TestClient

from windows_sender.backend import DesktopState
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
