from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from bridge_core.app import BridgeRuntime, create_app
from bridge_core.config import (
    BridgeConfig,
    DriverConfig,
    SendPolicyConfig,
    ServerConfig,
    WindowsDriverConfig,
    load_bridge_config,
)
from bridge_core.drivers._weflow_common import normalize_weflow_chatlab_messages, normalize_weflow_ws_message
from bridge_core.drivers.windows import WindowsDriver
from bridge_core.models import ChatType, DeliveryState, NormalizedMessage, SendTextRequest, SessionBinding
from tests.unit.test_wxexport_reader import _StaticPlainBackend, create_synthetic_plain4
from windows_sender.backend import DesktopState, DetachedFocusResult, SendContext, TitleVerifyResult
from wxexport_reader.models import ReaderHealth


class _InProcessSenderDouble:
    """In-process Win32/UIA sender double for single-process WindowsDriver tests."""

    def __init__(self, *, wechat_running: bool = True) -> None:
        self.mode = "ok"  # "ok" | "locked" | "mismatch" | "fg_fail" | "boom_after_paste"
        self.wechat_running = wechat_running
        self.active_title = "Win群"
        self.detached_windows: set[str] = set()
        self.prepared_targets: list[tuple[str, str]] = []
        self.pasted_texts: list[str] = []

    def check_desktop_state(self) -> DesktopState:
        if self.mode == "locked":
            return DesktopState(desktop_locked=True, interactive=False, wechat_running=False, detail="Locked")
        return DesktopState(desktop_locked=False, interactive=True, wechat_running=self.wechat_running, detail="Default")

    @contextmanager
    def ui_session(self):
        yield SendContext()

    def prepare_detached_chat(self, target: str, expected_title: str) -> dict[str, Any]:
        self.prepared_targets.append((target, expected_title))
        self.detached_windows.add(expected_title)
        return {"prepared": True, "route": "detached_created", "detail": "ok"}

    def try_focus_detached_chat_detail(self, expected_title: str) -> DetachedFocusResult:
        if self.mode == "fg_fail":
            return DetachedFocusResult(
                found=True,
                focused=False,
                hwnd=5555,
                actual_foreground_hwnd=1111,
                error_code="WECHAT_FOREGROUND_FAILED",
                detail="AttachThreadInput failed",
            )
        if expected_title in self.detached_windows:
            return DetachedFocusResult(found=True, focused=True, hwnd=5555, actual_foreground_hwnd=5555)
        return DetachedFocusResult(found=False, focused=False)

    def verify_detached_chat_title_detail(self, expected_title: str, *, expected_hwnd: int = 0) -> TitleVerifyResult:
        if self.mode == "mismatch":
            return TitleVerifyResult(verified=False, method="detached_window", error_code="WINDOW_TITLE_MISMATCH", hwnd=expected_hwnd)
        return TitleVerifyResult(verified=(expected_title in self.detached_windows), method="detached_window", hwnd=expected_hwnd)

    def focus_detached_composer(self, *, expected_hwnd: int = 0) -> bool:
        return True

    def focus_wechat(self) -> bool:
        return True

    def search_and_open_chat(self, search_target: str) -> None:
        if self.mode != "mismatch":
            self.active_title = search_target

    def verify_active_chat_title(self, expected_title: str) -> bool:
        if self.mode == "mismatch":
            return False
        return expected_title == self.active_title

    def paste_and_send_text(self, text: str, *, expected_hwnd: int = 0) -> None:
        if self.mode == "boom_after_paste":
            raise RuntimeError("SendKeys interrupted after Ctrl+V")
        self.pasted_texts.append(text)


class _ToggleableReaderBackend:
    """In-process wxexport reader double that simulates WeChat not running -> online -> offline -> online."""

    def __init__(self, inner: _StaticPlainBackend, *, initially_ready: bool = False) -> None:
        self._inner = inner
        self.ready = initially_ready
        self.wechat_running = initially_ready

    def health(self) -> ReaderHealth:
        if not self.ready:
            return ReaderHealth(
                status="waiting",
                wechat_running=self.wechat_running,
                database_ready=False,
                error_code="WECHAT_PROCESS_NOT_FOUND" if not self.wechat_running else "KEY_CAPTURE_FAILED",
                detail="Waiting for WeChat process (Weixin.exe) to start and log in",
            )
        h = self._inner.health()
        return ReaderHealth(
            status="ok",
            wxid=h.wxid,
            self_wxid=h.self_wxid,
            client_version=h.client_version,
            wechat_running=True,
            database_ready=True,
            last_scan_at=h.last_scan_at,
        )

    def list_sessions(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if not self.ready:
            raise RuntimeError("WECHAT_PROCESS_NOT_FOUND: waiting for WeChat")
        return self._inner.list_sessions(keyword=keyword, limit=limit)

    def list_contacts(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if not self.ready:
            raise RuntimeError("WECHAT_PROCESS_NOT_FOUND: waiting for WeChat")
        return self._inner.list_contacts(keyword=keyword, limit=limit)

    def get_chatlog(self, talker: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        if not self.ready:
            raise RuntimeError("WECHAT_PROCESS_NOT_FOUND: waiting for WeChat")
        return self._inner.get_chatlog(talker, limit=limit, offset=offset)

    def get_chatroom(self, *, keyword: str = "") -> list[dict[str, Any]]:
        if not self.ready:
            raise RuntimeError("WECHAT_PROCESS_NOT_FOUND: waiting for WeChat")
        return self._inner.get_chatroom(keyword=keyword)

    def close(self) -> None:
        self._inner.close()


async def test_embedded_windows_driver_send_state_machine_and_echo_ack(tmp_path: Path) -> None:
    room_id = "123456@chatroom"
    my_wxid = "wxid_win_bot"
    plain_root = tmp_path / "plain4"
    create_synthetic_plain4(plain_root, room_id=room_id, self_base_wxid=my_wxid)
    reader = _ToggleableReaderBackend(_StaticPlainBackend(plain_root, account_wxid=f"{my_wxid}_c3f4"), initially_ready=True)
    sender = _InProcessSenderDouble()

    driver = WindowsDriver(
        my_wxid=my_wxid,
        display_name="Hermes助手",
        subscribed_sessions=[room_id],
        reader_backend=reader,
        sender_backend=sender,
    )

    acc = await driver.get_account_status()
    assert acc.platform == "windows"
    assert acc.online is True
    assert acc.capabilities["send_text"] is True
    assert acc.capabilities["desktop_unlocked"] is True
    assert acc.capabilities["embedded_single_process"] is True

    # Locked desktop reflected in account capabilities
    sender.mode = "locked"
    acc_locked = await driver.get_account_status()
    assert acc_locked.capabilities["desktop_unlocked"] is False
    assert acc_locked.capabilities["send_text"] is False

    binding = SessionBinding(
        session_id=room_id,
        chat_type=ChatType.GROUP,
        display_name="Win群",
        search_target="Win群",
        expected_window_title="Win群",
        allow_read=True,
        allow_send=True,
    )
    cfg = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "bridge.db"), audit_log_dir=str(tmp_path / "audit")),
        driver=DriverConfig(type="windows", windows=WindowsDriverConfig()),
        send_policy=SendPolicyConfig(ack_timeout_seconds=0.3, ui_send_cooldown_ms=10),
        sessions=[binding],
        my_wxid=my_wxid,
    )
    runtime = BridgeRuntime(cfg, driver=driver)

    # 1. Locked desktop -> FAILED(DESKTOP_LOCKED)
    rec_locked = await runtime.send_queue.submit_text(
        SendTextRequest(session_id=room_id, text="锁屏测试", idempotency_key="win_idem_lock"),
        wait_ack=True,
    )
    assert rec_locked.state == DeliveryState.FAILED
    assert rec_locked.error_code == "DESKTOP_LOCKED"

    # 2. Title mismatch -> FAILED(WINDOW_TITLE_MISMATCH)
    sender.mode = "mismatch"
    rec_mis = await runtime.send_queue.submit_text(
        SendTextRequest(session_id=room_id, text="标题校验测试", idempotency_key="win_idem_mis"),
        wait_ack=True,
    )
    assert rec_mis.state == DeliveryState.FAILED
    assert rec_mis.error_code == "WINDOW_TITLE_MISMATCH"

    # 3. Foreground failure -> FAILED(WECHAT_FOREGROUND_FAILED), retryable=True
    sender.mode = "fg_fail"
    out_fg = await driver.verify_and_send_text(room_id, "Win群", "Win群", "前景失败")
    assert out_fg.executed is False and out_fg.retryable is True and out_fg.error_code == "WECHAT_FOREGROUND_FAILED"

    # 4. Post-paste exception -> UNKNOWN (uncertain=True, retryable=False)
    sender.mode = "boom_after_paste"
    out_unk = await driver.verify_and_send_text(room_id, "Win群", "Win群", "粘贴中断")
    assert out_unk.uncertain is True and out_unk.retryable is False and out_unk.error_code == "UI_STATE_UNKNOWN"

    # 5. OK + no echo -> UNKNOWN (no retry)
    sender.mode = "ok"
    rec_unknown = await runtime.send_queue.submit_text(
        SendTextRequest(session_id=room_id, text="无回流测试", idempotency_key="win_idem_unk"),
        wait_ack=True,
    )
    assert rec_unknown.state == DeliveryState.UNKNOWN

    # 6. OK + self echo -> CONFIRMED
    async def _send_and_echo():
        task = asyncio.create_task(
            runtime.send_queue.submit_text(
                SendTextRequest(session_id=room_id, text="Windows 闭环测试", idempotency_key="win_idem_ok"),
                wait_ack=True,
            )
        )
        await asyncio.sleep(0.05)
        await runtime.handle_driver_message(
            NormalizedMessage(
                session_id=room_id,
                chat_type=ChatType.GROUP,
                platform_message_id="svr_win_999",
                timestamp=int(time.time()),
                sender_id=my_wxid,
                is_self=True,
                content="Windows 闭环测试",
            )
        )
        return await task

    rec_ok = await _send_and_echo()
    assert rec_ok.state == DeliveryState.CONFIRMED
    assert rec_ok.platform_message_id == "svr_win_999"

    await runtime.stop()


async def test_embedded_windows_driver_waits_for_wechat_and_recovers_on_launch_and_restart(tmp_path: Path) -> None:
    room_id = "88888@chatroom"
    bot_wxid = "wxid_bot_demo"
    plain_root = tmp_path / "plain4"
    create_synthetic_plain4(plain_root, room_id=room_id, self_base_wxid=bot_wxid)
    inner_reader = _StaticPlainBackend(plain_root, account_wxid=f"{bot_wxid}_c3f4")
    toggle_reader = _ToggleableReaderBackend(inner_reader, initially_ready=False)
    sender = _InProcessSenderDouble()

    # Configure binding with display-name placeholder (not yet resolved to @chatroom because WeChat is not open yet!)
    binding = SessionBinding(
        session_id="测试研发群",
        chat_type=ChatType.GROUP,
        display_name="测试研发群",
        search_target="测试研发群",
        expected_window_title="测试研发群",
        allow_read=True,
        allow_send=True,
    )
    cfg = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "bridge.db"), audit_log_dir=str(tmp_path / "audit")),
        driver=DriverConfig(type="windows", windows=WindowsDriverConfig(wait_wechat_interval_ms=250)),
        sessions=[binding],
        api_token="tok_win",
        my_wxid="wxid_bot_test",
    )
    driver = WindowsDriver(
        wxexport_poll_interval_ms=150,
        wait_wechat_interval_ms=250,
        my_wxid="wxid_bot_test",
        display_name="Hermes助手",
        subscribed_sessions=["测试研发群"],
        reader_backend=toggle_reader,
        sender_backend=sender,
    )
    runtime = BridgeRuntime(cfg, driver=driver)
    runtime.driver.set_lifecycle_callback(runtime._on_driver_lifecycle_change)
    await runtime.driver.start()

    # Phase 1: WeChat is NOT running yet -> quiet waiting_for_wechat, no crash, poll returns False
    info0 = driver.get_lifecycle_info()
    assert info0["state"] == "waiting_for_wechat"
    assert info0["wechat_running"] is False

    received: list[NormalizedMessage] = []

    async def _on_msg(m: NormalizedMessage) -> None:
        received.append(m)

    assert await driver.poll_wxexport_once(_on_msg) is False
    assert received == []
    assert sender.prepared_targets == []

    # Phase 2: User launches & logs into WeChat -> Bridge Core auto-recovers!
    toggle_reader.wechat_running = True
    toggle_reader.ready = True
    assert await driver.poll_wxexport_once(_on_msg) is True
    await asyncio.sleep(0.05)  # allow background _prepare_task to run

    # Auto-resolved placeholder display name -> exact @chatroom ID, auto-updated my_wxid, auto-prepared detached window, published status_change!
    assert driver.my_wxid == bot_wxid
    assert driver.subscribed_sessions == [room_id]
    assert runtime.guard.get_binding(room_id) is not None
    assert sender.prepared_targets == [("测试研发群", "测试研发群")]
    events = runtime.store.get_events_after(0)
    assert any(e.event_type == "status_change" and e.payload.get("online") is True for e in events)

    # First ready poll only seeds baseline (zero historical replay); subsequent new message arrives incrementally
    assert received == []
    table = "Msg_" + hashlib.md5(room_id.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(plain_root / "db_storage" / "message" / "message_0.db")
    conn.execute(
        f'INSERT INTO "{table}" (local_id, server_id, local_type, real_sender_id, create_time, sort_seq, message_content) '
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (5, 505, 1, 2, 1766456050, 1766456050005, "wxid_alice_demo:\n@测试机器人 你好"),
    )
    conn.commit()
    conn.close()
    assert await driver.poll_wxexport_once(_on_msg) is True
    assert [m.platform_message_id for m in received] == ["505"]

    # Phase 3: WeChat exits -> Bridge Core transitions back to waiting_for_wechat & emits status_change(online=False)
    toggle_reader.ready = False
    toggle_reader.wechat_running = False
    assert await driver.poll_wxexport_once(_on_msg) is False
    assert driver.get_lifecycle_info()["state"] == "waiting_for_wechat"
    events_after = runtime.store.get_events_after(0)
    assert any(e.event_type == "status_change" and e.payload.get("online") is False for e in events_after)

    # Phase 4: WeChat reopens -> cleanly re-seeds without replaying msg 505!
    toggle_reader.wechat_running = True
    toggle_reader.ready = True
    assert await driver.poll_wxexport_once(_on_msg) is True
    assert [m.platform_message_id for m in received] == ["505"]

    await runtime.stop()


def test_bridge_core_health_waiting_state_discover_sessions_and_windows_config(tmp_path: Path, monkeypatch) -> None:
    room_id = "88888@chatroom"
    bot_wxid = "wxid_bot_demo"
    plain_root = tmp_path / "plain4"
    create_synthetic_plain4(plain_root, room_id=room_id, self_base_wxid=bot_wxid)
    toggle_reader = _ToggleableReaderBackend(_StaticPlainBackend(plain_root, account_wxid=f"{bot_wxid}_c3f4"), initially_ready=False)
    sender = _InProcessSenderDouble(wechat_running=False)

    driver = WindowsDriver(
        wxexport_poll_interval_ms=5000,
        wait_wechat_interval_ms=5000,
        my_wxid=bot_wxid,
        reader_backend=toggle_reader,
        sender_backend=sender,
    )
    cfg = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "b.db"), audit_log_dir=str(tmp_path / "audit")),
        driver=DriverConfig(type="windows", windows=WindowsDriverConfig()),
        sessions=[],
        api_token="secret_tok",
        my_wxid=bot_wxid,
    )
    app = create_app(cfg, driver=driver)
    with TestClient(app) as client:
        h_wait = client.get("/v1/health").json()
        assert h_wait["status"] == "ok"
        assert h_wait["platform"] == "windows"
        assert h_wait["online"] is False
        assert h_wait["state"] == "waiting_for_wechat"
        assert h_wait["wechat_running"] is False

        # Discover sessions requires token & returns 503 while waiting for WeChat
        assert client.get("/v1/admin/discover-sessions").status_code == 401
        assert client.get("/v1/admin/discover-sessions", headers={"X-Bridge-Token": "secret_tok"}).status_code == 503

        # Once WeChat comes online, /v1/health flips to ready & discover-sessions returns groups directly from Bridge Core!
        toggle_reader.wechat_running = True
        toggle_reader.ready = True
        sender.wechat_running = True
        h_ok = client.get("/v1/health").json()
        assert h_ok["online"] is True
        assert h_ok["state"] == "ready"
        assert h_ok["wechat_running"] is True

        disc = client.get("/v1/admin/discover-sessions", headers={"X-Bridge-Token": "secret_tok"})
        assert disc.status_code == 200
        assert disc.json()["sessions"][0]["username"] == room_id

    # Config loader supports embedded single-process Windows settings without chatlog
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    bridge_yaml = tmp_path / "bridge.windows.yaml"
    bridge_yaml.write_text("driver:\n  type: windows\n", encoding="utf-8")
    sessions_yaml = tmp_path / "sessions.yaml"
    sessions_yaml.write_text("sessions: []\n", encoding="utf-8")
    monkeypatch.setenv("WXEXPORT_POLL_INTERVAL_MS", "900")
    monkeypatch.setenv("WINDOWS_WAIT_WECHAT_INTERVAL_MS", "3000")
    monkeypatch.setenv("WINDOWS_SENDER_DETACHED_ONLY", "true")
    monkeypatch.setenv("WINDOWS_SENDER_AUTO_PREPARE", "false")
    loaded = load_bridge_config(bridge_yaml=bridge_yaml, sessions_yaml=sessions_yaml, env_file=env_file)
    assert loaded.driver.windows.wxexport_poll_interval_ms == 900
    assert loaded.driver.windows.wait_wechat_interval_ms == 3000
    assert loaded.driver.windows.detached_only is True
    assert loaded.driver.windows.auto_prepare is False


def test_weflow_common_normalization_handles_wxid_suffix_and_chatlab_formats() -> None:
    msgs = normalize_weflow_chatlab_messages(
        "g1@chatroom",
        {"messages": [{"platformMessageId": "101", "timestamp": 1766456000, "sender": "wxid_bot_c3f4", "content": "hi", "type": 0}]},
        my_wxid="wxid_bot",
    )
    assert len(msgs) == 1 and msgs[0].is_self is True

    ws_msg = normalize_weflow_ws_message(
        {
            "sessionId": "g1@chatroom",
            "message": {
                "platformMessageId": "102",
                "timestamp": 1766456005,
                "sender": "wxid_alice",
                "content": "hello",
                "type": 0,
            },
        },
        my_wxid="wxid_bot",
    )
    assert ws_msg is not None and ws_msg.is_self is False and ws_msg.content == "hello"
