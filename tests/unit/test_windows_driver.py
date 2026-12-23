from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

import httpx

from bridge_core.app import BridgeRuntime
from bridge_core.config import BridgeConfig, DriverConfig, SendPolicyConfig, ServerConfig, WindowsDriverConfig, load_bridge_config
from bridge_core.drivers._weflow_common import normalize_weflow_chatlab_messages, normalize_weflow_ws_message
from bridge_core.drivers.windows import WindowsDriver
from bridge_core.models import ChatType, DeliveryState, NormalizedMessage, SendTextRequest, SessionBinding


async def test_windows_driver_weflow_and_sender_status_machine(tmp_path: Path) -> None:
    room_id = "123456@chatroom"
    my_wxid = "wxid_win_bot"
    sender_state = {"mode": "ok"}
    sent_requests: list[dict] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("http://weflow.local/health"):
            return httpx.Response(200, json={"status": "ok"})
        if url.startswith("http://weflow.local/api/v1/sessions"):
            return httpx.Response(200, json={"sessions": [{"username": room_id, "displayName": "Win群"}]})
        if url.startswith("http://weflow.local/api/v1/messages"):
            return httpx.Response(
                200,
                json={
                    "members": [{"platformId": "wxid_alice", "groupNickname": "Alice"}],
                    "messages": [
                        {
                            "sender": "wxid_alice",
                            "timestamp": 1700000100,
                            "type": 0,
                            "content": "历史消息",
                            "platformMessageId": "svr_001",
                        }
                    ],
                },
            )
        if url.startswith("http://sender.local/health"):
            return httpx.Response(
                200,
                json={
                    "status": "ok" if sender_state["mode"] == "ok" else "degraded",
                    "desktop_locked": sender_state["mode"] == "locked",
                    "interactive": sender_state["mode"] != "locked",
                    "wechat_running": True,
                },
            )
        if url.startswith("http://sender.local/send"):
            assert request.headers.get("X-Sender-Token") == "win_tok"
            body = json.loads(request.content.decode("utf-8"))
            sent_requests.append(body)
            if sender_state["mode"] == "locked":
                return httpx.Response(409, json={"executed": False, "error_code": "DESKTOP_LOCKED", "detail": "Locked"})
            if sender_state["mode"] == "mismatch":
                return httpx.Response(
                    422, json={"executed": False, "error_code": "WINDOW_TITLE_MISMATCH", "detail": "Mismatch"}
                )
            return httpx.Response(200, json={"executed": True})
        return httpx.Response(404)

    driver = WindowsDriver(
        read_backend="weflow",
        weflow_http_url="http://weflow.local",
        sender_url="http://sender.local",
        sender_token="win_tok",
        my_wxid=my_wxid,
        display_name="Hermes助手",
        subscribed_sessions=[room_id],
        http_transport=httpx.MockTransport(transport_handler),
    )

    acc = await driver.get_account_status()
    assert acc.platform == "windows"
    assert acc.online is True
    assert acc.capabilities["send_text"] is True
    assert acc.capabilities["desktop_unlocked"] is True

    # Verify locked desktop reflected in account capabilities
    sender_state["mode"] = "locked"
    acc_locked = await driver.get_account_status()
    assert acc_locked.capabilities["desktop_unlocked"] is False
    assert acc_locked.capabilities["send_text"] is False

    # Wire into BridgeRuntime to verify full delivery lifecycle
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
        driver=DriverConfig(type="windows", windows=WindowsDriverConfig(sender_token="win_tok")),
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
    sender_state["mode"] = "mismatch"
    rec_mis = await runtime.send_queue.submit_text(
        SendTextRequest(session_id=room_id, text="标题校验测试", idempotency_key="win_idem_mis"),
        wait_ack=True,
    )
    assert rec_mis.state == DeliveryState.FAILED
    assert rec_mis.error_code == "WINDOW_TITLE_MISMATCH"
    assert sent_requests[-1]["expectedWindowTitle"] == "Win群"

    # 3. OK + no echo -> UNKNOWN (no retry)
    sender_state["mode"] = "ok"
    rec_unknown = await runtime.send_queue.submit_text(
        SendTextRequest(session_id=room_id, text="无回流测试", idempotency_key="win_idem_unk"),
        wait_ack=True,
    )
    assert rec_unknown.state == DeliveryState.UNKNOWN

    # 4. OK + self echo -> CONFIRMED
    import asyncio

    async def _send_and_echo():
        task = asyncio.create_task(
            runtime.send_queue.submit_text(
                SendTextRequest(session_id=room_id, text="成功回流", idempotency_key="win_idem_ok"),
                wait_ack=True,
            )
        )
        await asyncio.sleep(0.05)
        now_ts = int(time.time())
        await runtime.handle_driver_message(
            NormalizedMessage(
                session_id=room_id,
                chat_type=ChatType.GROUP,
                platform_message_id="svr_echo_1",
                sort_seq=now_ts * 1000,
                timestamp=now_ts,
                sender_id=my_wxid,
                is_self=True,
                content="成功回流",
            )
        )
        return await task

    rec_ok = await _send_and_echo()
    assert rec_ok.state == DeliveryState.CONFIRMED
    assert rec_ok.platform_message_id == "svr_echo_1"

    await runtime.send_queue.shutdown()
    await driver._http.aclose()
    runtime.store.close()


async def test_windows_driver_chatlog_backend_polling() -> None:
    room_id = "999@chatroom"
    poll_round = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/api/v1/session" in url:
            return httpx.Response(200, json={"items": [{"userName": room_id, "nickName": "Chatlog群", "nTime": 1700000100}]})
        if "/api/v1/chatroom" in url:
            return httpx.Response(
                200,
                json={"items": [{"name": room_id, "users": [{"userName": "wxid_a", "displayName": "Alice"}]}]},
            )
        if "/api/v1/chatlog" in url:
            if poll_round["step"] == 0:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "cl_1",
                                "seq": 100,
                                "time": "2026-12-22T18:00:00+08:00",
                                "sender": "wxid_a",
                                "senderName": "Alice",
                                "type": 1,
                                "content": "旧消息",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "cl_1",
                            "seq": 100,
                            "time": "2026-12-22T18:00:00+08:00",
                            "sender": "wxid_a",
                            "senderName": "Alice",
                            "type": 1,
                            "content": "旧消息",
                        },
                        {
                            "id": "cl_2",
                            "seq": 101,
                            "time": "2026-12-22T18:00:05+08:00",
                            "sender": "wxid_a",
                            "senderName": "Alice",
                            "type": 1,
                            "content": "@Hermes助手 chatlog 新消息",
                        },
                    ]
                },
            )
        return httpx.Response(200, json={"status": "ok", "desktop_locked": False, "interactive": True, "wechat_running": True})

    driver = WindowsDriver(
        read_backend="chatlog",
        chatlog_http_url="http://chatlog.local",
        sender_url="http://sender.local",
        subscribed_sessions=[room_id],
        http_transport=httpx.MockTransport(handler),
    )

    sessions = await driver.list_sessions()
    assert sessions[0]["username"] == room_id
    members = await driver.get_group_members(room_id)
    assert members[0]["displayName"] == "Alice"

    received: list[NormalizedMessage] = []

    async def _on_msg(m: NormalizedMessage) -> None:
        received.append(m)

    # First poll establishes baseline without emitting old message
    await driver.poll_chatlog_once(_on_msg)
    assert received == []

    # Second poll emits only seq=101
    poll_round["step"] = 1
    await driver.poll_chatlog_once(_on_msg)
    assert len(received) == 1
    assert received[0].platform_message_id == "cl_2"
    assert "chatlog 新消息" in received[0].content

    await driver._http.aclose()


async def test_windows_driver_ignores_broken_proxy_env_and_preserves_weflow_mentions(monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://:1")
    monkeypatch.setenv("ALL_PROXY", "socks5://:1")

    driver = WindowsDriver(read_backend="weflow")
    assert driver._http.trust_env is False
    await driver._http.aclose()

    ws_msg = normalize_weflow_ws_message(
        {
            "type": "new_message",
            "sessionId": "room@chatroom",
            "mentionMe": True,
            "message": {
                "sender": "wxid_alice",
                "senderName": "Alice",
                "type": 0,
                "timestamp": 1700000300,
                "platformMessageId": "ws_m1",
                "content": "@小赫 看下这个",
                "mentions": [{"wxid": "wxid_bot", "groupNickname": "小赫"}],
                "isSelf": False,
            },
        },
        my_wxid="wxid_bot",
    )
    assert ws_msg is not None
    assert ws_msg.mention_me is True
    assert ws_msg.mentions == ["小赫"]
    assert ws_msg.sender_name == "Alice"
    assert ws_msg.is_self is False

    chatlab_msgs = normalize_weflow_chatlab_messages(
        "room@chatroom",
        {
            "members": [{"platformId": "wxid_other", "groupNickname": "BotAlias"}],
            "messages": [
                {
                    "sender": "wxid_other",
                    "timestamp": 1700000301,
                    "type": 0,
                    "content": "自发消息",
                    "platformMessageId": "cl_m1",
                    "isSelf": True,
                    "mentionMe": False,
                    "mentions": ["Alice"],
                }
            ],
        },
        my_wxid="wxid_bot",
    )
    assert len(chatlab_msgs) == 1
    assert chatlab_msgs[0].is_self is True
    assert chatlab_msgs[0].mentions == ["Alice"]
    assert chatlab_msgs[0].mention_me is False


async def test_windows_driver_weflow_token_health_fallback_and_http_polling(tmp_path: Path, monkeypatch) -> None:
    room_id = "888@chatroom"
    auth_seen: list[tuple[Optional[str], Optional[str]]] = []
    poll_round = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("http://weflow.local"):
            auth_seen.append((request.headers.get("Authorization"), request.headers.get("X-API-Key")))
        if url == "http://weflow.local/health":
            return httpx.Response(404)
        if url.startswith("http://weflow.local/api/v1/sessions"):
            return httpx.Response(200, json={"sessions": [{"username": room_id, "displayName": "WinHttp群"}]})
        if url.startswith("http://weflow.local/api/v1/messages"):
            if poll_round["step"] == 0:
                return httpx.Response(
                    200,
                    json={
                        "members": [],
                        "messages": [
                            {
                                "sender": "wxid_a",
                                "timestamp": 1700001000,
                                "type": 0,
                                "content": "历史边界",
                                "platformMessageId": "wf_1",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "members": [],
                    "messages": [
                        {
                            "sender": "wxid_a",
                            "timestamp": 1700001000,
                            "type": 0,
                            "content": "历史边界",
                            "platformMessageId": "wf_1",
                        },
                        {
                            "sender": "wxid_a",
                            "timestamp": 1700001005,
                            "type": 0,
                            "content": "@Hermes助手 HTTP轮询新消息",
                            "platformMessageId": "wf_2",
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"status": "ok", "desktop_locked": False, "interactive": True, "wechat_running": True})

    driver = WindowsDriver(
        read_backend="weflow",
        weflow_http_url="http://weflow.local",
        weflow_token="wf_secret_tok",
        sender_url="http://sender.local",
        subscribed_sessions=[room_id],
        http_transport=httpx.MockTransport(handler),
    )

    acc = await driver.get_account_status()
    assert acc.online is True
    assert ("Bearer wf_secret_tok", "wf_secret_tok") in auth_seen

    received: list[NormalizedMessage] = []

    async def _on_msg(m: NormalizedMessage) -> None:
        received.append(m)

    await driver.poll_weflow_once(_on_msg)
    assert received == []

    poll_round["step"] = 1
    await driver.poll_weflow_once(_on_msg)
    assert len(received) == 1
    assert received[0].platform_message_id == "wf_2"
    assert "HTTP轮询新消息" in received[0].content
    await driver._http.aclose()

    # Verify env overrides in load_bridge_config
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    bridge_yaml = tmp_path / "bridge.windows.yaml"
    bridge_yaml.write_text("driver:\n  type: windows\n", encoding="utf-8")
    sessions_yaml = tmp_path / "sessions.yaml"
    sessions_yaml.write_text("sessions: []\n", encoding="utf-8")

    monkeypatch.setenv("WEFLOW_API_TOKEN", "env_wf_tok")
    monkeypatch.setenv("WCHAT_WINDOWS_READ_BACKEND", "chatlog")
    cfg = load_bridge_config(bridge_yaml=bridge_yaml, sessions_yaml=sessions_yaml, env_file=env_file)
    assert cfg.driver.windows.weflow_token == "env_wf_tok"
    assert cfg.driver.windows.read_backend == "chatlog"


async def test_windows_driver_timeout_is_uncertain_and_poll_uses_svr_id() -> None:
    room_id = "777@chatroom"
    mode = {"send": "read_timeout", "poll": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("http://sender.local/send"):
            if mode["send"] == "read_timeout":
                raise httpx.ReadTimeout("read timed out after paste", request=request)
            if mode["send"] == "connect_error":
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(500, json={"executed": None, "error_code": "UI_STATE_UNKNOWN", "detail": "boom"})
        if url.startswith("http://weflow.local/api/v1/messages"):
            if mode["poll"] == 0:
                return httpx.Response(
                    200,
                    json={
                        "members": [],
                        "messages": [
                            {"sender": "wxid_a", "timestamp": 1700002000, "type": 0, "content": "base", "platformMessageId": "m0"}
                        ],
                    },
                )
            # Two new messages in the exact same second; second poll reverses array order
            items = [
                {"sender": "wxid_a", "timestamp": 1700002000, "type": 0, "content": "base", "platformMessageId": "m0"},
                {"sender": "wxid_a", "timestamp": 1700002005, "type": 0, "content": "同秒A", "platformMessageId": "m1"},
                {"sender": "wxid_a", "timestamp": 1700002005, "type": 0, "content": "同秒B", "platformMessageId": "m2"},
            ]
            if mode["poll"] == 2:
                items = [items[0], items[2], items[1]]
            return httpx.Response(200, json={"members": [], "messages": items})
        return httpx.Response(200, json={})

    driver = WindowsDriver(
        read_backend="weflow",
        weflow_http_url="http://weflow.local",
        sender_url="http://sender.local",
        subscribed_sessions=[room_id],
        http_transport=httpx.MockTransport(handler),
    )

    # P0-6: ReadTimeout -> uncertain=True, retryable=False
    out_timeout = await driver.verify_and_send_text(room_id, "群", "群", "hi")
    assert out_timeout.executed is False
    assert out_timeout.uncertain is True
    assert out_timeout.retryable is False

    # ConnectError -> executed=False, uncertain=False, retryable=True
    mode["send"] = "connect_error"
    out_conn = await driver.verify_and_send_text(room_id, "群", "群", "hi")
    assert out_conn.executed is False
    assert out_conn.uncertain is False
    assert out_conn.retryable is True

    # 500 UI_STATE_UNKNOWN -> uncertain=True, retryable=False
    mode["send"] = "server_unknown"
    out_500 = await driver.verify_and_send_text(room_id, "群", "群", "hi")
    assert out_500.executed is False
    assert out_500.uncertain is True
    assert out_500.retryable is False

    # P1-7: Same-second polling by platform_message_id emits m1 & m2 once even if order shifts
    received: list[str] = []

    async def _on_msg(m: NormalizedMessage) -> None:
        received.append(m.platform_message_id)

    await driver.poll_weflow_once(_on_msg)
    assert received == []
    mode["poll"] = 1
    await driver.poll_weflow_once(_on_msg)
    assert sorted(received) == ["m1", "m2"]
    mode["poll"] = 2
    await driver.poll_weflow_once(_on_msg)
    assert len(received) == 2
    await driver._http.aclose()


async def test_windows_driver_wxexport_backend_end_to_end_and_wal_dedup(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    import sqlite3

    from tests.unit.test_wxexport_reader import _StaticPlainBackend, create_synthetic_plain4
    from wxexport_reader.server import create_reader_app

    room_id = "555666@chatroom"
    plain_root = tmp_path / "plain4"
    msg_db = create_synthetic_plain4(
        plain_root,
        room_id=room_id,
        self_base_wxid="wxid_bot_demo",
        alice_wxid="wxid_alice_demo",
    )
    reader_backend = _StaticPlainBackend(plain_root, account_wxid="wxid_bot_demo_c3f4")
    reader_app = create_reader_app(reader_backend)

    driver = WindowsDriver(
        read_backend="wxexport",
        wxexport_http_url="http://wxexport.local",
        sender_url="http://wxexport.local",
        my_wxid="wxid_bot_demo_c3f4",
        subscribed_sessions=[room_id],
        http_transport=httpx.ASGITransport(app=reader_app),
    )

    # Health reports online=True when database_ready=True, online=False when degraded
    status_ok = await driver.get_account_status()
    assert status_ok.online is True
    reader_backend.ready = False
    status_deg = await driver.get_account_status()
    assert status_deg.online is False
    reader_backend.ready = True

    sessions = await driver.list_sessions()
    assert sessions[0]["username"] == room_id
    assert sessions[0]["displayName"] == "测试研发群"

    members = await driver.get_group_members(room_id)
    self_member = next(m for m in members if m["userName"] == "wxid_bot_demo")
    assert self_member["groupNickname"] == "小赫机器人"
    assert self_member["isSelf"] is True

    received: list[NormalizedMessage] = []

    async def _on_msg(m: NormalizedMessage) -> None:
        received.append(m)

    # First poll establishes baseline without replaying existing 4 messages
    await driver.poll_wxexport_once(_on_msg)
    assert received == []

    # Append a new external message and a self message (simulating WAL merge)
    table = "Msg_" + hashlib.md5(room_id.encode("utf-8")).hexdigest()
    mdb = sqlite3.connect(str(msg_db))
    mdb.execute(
        f'INSERT INTO "{table}" VALUES (5, "svr_105", 1, 1, 1766456050, 1766456050005, ?, NULL)',
        ("wxid_alice_demo:\n@小赫机器人 请帮我看下日志",),
    )
    mdb.execute(
        f'INSERT INTO "{table}" VALUES (6, "svr_106", 1, 2, 1766456051, 1766456051006, ?, NULL)',
        ("已收到日志请求",),
    )
    mdb.commit()
    mdb.close()

    await driver.poll_wxexport_once(_on_msg)
    assert [m.platform_message_id for m in received] == ["svr_105", "svr_106"]
    assert received[0].is_self is False
    assert received[0].sender_name == "群内Alice"
    assert received[1].is_self is True
    assert received[1].sender_id == "wxid_bot_demo"

    # Subsequent poll without changes (or WAL re-read) must NOT emit duplicates
    await driver.poll_wxexport_once(_on_msg)
    assert len(received) == 2

    # Missing isSelf field still resolves self via suffix-tolerant MY_WXID matching
    norm_self = driver._normalize_chatlog_item(
        room_id,
        {"id": "svr_107", "localId": 7, "time": 1766456060, "sender": "wxid_bot_demo", "type": 1, "content": "自发"},
    )
    assert norm_self.is_self is True

    # Config loader picks up wxexport env overrides
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    bridge_yaml = tmp_path / "bridge.windows.yaml"
    bridge_yaml.write_text("driver:\n  type: windows\n", encoding="utf-8")
    sessions_yaml = tmp_path / "sessions.yaml"
    sessions_yaml.write_text("sessions: []\n", encoding="utf-8")
    monkeypatch.setenv("WCHAT_WINDOWS_READ_BACKEND", "wxexport")
    monkeypatch.setenv("WXEXPORT_HTTP_URL", "http://127.0.0.1:5035")
    monkeypatch.setenv("WXEXPORT_POLL_INTERVAL_MS", "900")
    cfg = load_bridge_config(bridge_yaml=bridge_yaml, sessions_yaml=sessions_yaml, env_file=env_file)
    assert cfg.driver.windows.read_backend == "wxexport"
    assert cfg.driver.windows.wxexport_http_url == "http://127.0.0.1:5035"
    assert cfg.driver.windows.wxexport_poll_interval_ms == 900

    await driver._http.aclose()
    reader_backend.close()
