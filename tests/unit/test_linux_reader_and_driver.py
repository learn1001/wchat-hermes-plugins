from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from bridge_core.app import BridgeRuntime
from bridge_core.config import load_bridge_config
from bridge_core.drivers.linux import LinuxDriver
from linux_reader.backend import LiveLinuxReadBackend, discover_linux_wechat_account_dir
from linux_reader.models import LinuxReaderConfig
from linux_reader.server import create_reader_app
from wxexport_reader.parser import msg_table_name


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_str(field_no: int, val: str) -> bytes:
    raw = val.encode("utf-8")
    return _pb_varint((field_no << 3) | 2) + _pb_varint(len(raw)) + raw


def _build_plain4_tree(root: Path, room_id: str, bot_wxid: str) -> None:
    (root / "db_storage" / "contact").mkdir(parents=True, exist_ok=True)
    (root / "db_storage" / "session").mkdir(parents=True, exist_ok=True)
    (root / "db_storage" / "message").mkdir(parents=True, exist_ok=True)

    ext_blob = b"".join(
        _pb_varint((1 << 3) | 2) + _pb_varint(len(entry)) + entry
        for entry in (
            _pb_str(1, bot_wxid) + _pb_str(2, "Linux小赫"),
            _pb_str(1, "wxid_alice") + _pb_str(2, "群内Alice"),
        )
    )
    cconn = sqlite3.connect(root / "db_storage" / "contact" / "contact.db")
    cconn.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT, alias TEXT)")
    cconn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, ext_buffer BLOB)")
    cconn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
    cconn.executemany(
        "INSERT INTO contact (id, username, nick_name, remark, alias) VALUES (?, ?, ?, ?, ?)",
        [
            (1, bot_wxid, "BotNick", "", ""),
            (2, "wxid_alice", "Alice", "", ""),
            (3, room_id, "Linux测试群", "", ""),
        ],
    )
    cconn.execute("INSERT INTO chat_room (id, username, ext_buffer) VALUES (?, ?, ?)", (10, room_id, ext_blob))
    cconn.executemany("INSERT INTO chatroom_member (room_id, member_id) VALUES (?, ?)", [(10, 1), (10, 2)])
    cconn.commit()
    cconn.close()

    sconn = sqlite3.connect(root / "db_storage" / "session" / "session.db")
    sconn.execute("CREATE TABLE SessionTable (username TEXT, last_timestamp INTEGER)")
    sconn.execute("INSERT INTO SessionTable (username, last_timestamp) VALUES (?, ?)", (room_id, 1766456100))
    sconn.commit()
    sconn.close()

    table = msg_table_name(room_id)
    mconn = sqlite3.connect(root / "db_storage" / "message" / "message_0.db")
    mconn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    mconn.executemany("INSERT INTO Name2Id (user_name) VALUES (?)", [(bot_wxid,), ("wxid_alice",)])
    mconn.execute(
        f'CREATE TABLE "{table}" ('
        "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
        "real_sender_id INTEGER, create_time INTEGER, sort_seq INTEGER, message_content TEXT)"
    )
    mconn.execute(
        f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?)',
        (1, 9001, 1, 2, 1766456000, 1766456000001, "wxid_alice:\n历史消息"),
    )
    mconn.commit()
    mconn.close()


def test_linux_reader_plain_dir_discovery_and_degraded_diagnostics(tmp_path: Path) -> None:
    room_id = "777001@chatroom"
    bot_wxid = "wxid_linux_bot"
    plain_root = tmp_path / "xwechat_files" / f"{bot_wxid}_a1b2"
    _build_plain4_tree(plain_root, room_id, bot_wxid)

    found = discover_linux_wechat_account_dir(tmp_path / "xwechat_files", account_hint=bot_wxid)
    assert found == plain_root

    backend = LiveLinuxReadBackend(
        LinuxReaderConfig(plain_dir=plain_root, account=f"{bot_wxid}_a1b2", min_refresh_interval_s=0.0)
    )
    with TestClient(create_reader_app(backend)) as client:
        h = client.get("/health").json()
        assert h["status"] == "ok" and h["database_ready"] is True and h["mode"] == "plain_dir"
        assert h["self_wxid"] == bot_wxid

        sessions = client.get("/api/v1/session").json()["items"]
        assert sessions[0]["userName"] == room_id and sessions[0]["nickName"] == "Linux测试群"

        rooms = client.get("/api/v1/chatroom", params={"keyword": room_id}).json()["items"]
        self_member = next(u for u in rooms[0]["users"] if u["isSelf"])
        assert self_member["groupNickname"] == "Linux小赫"

        msgs = client.get("/api/v1/chatlog", params={"talker": room_id}).json()["items"]
        assert len(msgs) == 1 and msgs[0]["content"] == "历史消息" and msgs[0]["senderName"] == "群内Alice"

    # Missing plain_dir degrades cleanly with DATA_DIR_NOT_FOUND
    bad_backend = LiveLinuxReadBackend(LinuxReaderConfig(plain_dir=tmp_path / "missing"))
    bad_h = bad_backend.health()
    assert bad_h.status == "degraded" and bad_h.database_ready is False and bad_h.error_code == "DATA_DIR_NOT_FOUND"
    bad_backend.close()


async def test_linux_driver_polling_prepare_send_and_bridge_config(tmp_path: Path, monkeypatch) -> None:
    room_id = "777001@chatroom"
    bot_wxid = "wxid_linux_bot"
    plain_root = tmp_path / f"{bot_wxid}_a1b2"
    _build_plain4_tree(plain_root, room_id, bot_wxid)

    reader_backend = LiveLinuxReadBackend(
        LinuxReaderConfig(plain_dir=plain_root, account=bot_wxid, min_refresh_interval_s=0.0)
    )
    reader_app = create_reader_app(reader_backend)
    reader_transport = httpx.ASGITransport(app=reader_app)
    sender_calls: list[tuple[str, dict]] = []

    async def combined_handler(request: httpx.Request) -> httpx.Response:
        if request.url.port == 5037:
            return await reader_transport.handle_async_request(request)
        if request.url.port == 5036:
            if request.url.path == "/health":
                return httpx.Response(
                    200,
                    json={"status": "ok", "desktop_locked": False, "interactive": True, "wechat_running": True},
                )
            if request.url.path == "/prepare":
                body = json.loads(request.content.decode("utf-8"))
                sender_calls.append(("prepare", body))
                return httpx.Response(200, json={"prepared": True, "results": [{"target": "Linux测试群", "route": "detached_created"}]})
            if request.url.path == "/send":
                body = json.loads(request.content.decode("utf-8"))
                sender_calls.append(("send", body))
                if "timeout" in body["text"]:
                    raise httpx.ReadTimeout("sender timed out")
                if "unknown" in body["text"]:
                    return httpx.Response(500, json={"executed": None, "error_code": "UI_STATE_UNKNOWN", "detail": "unknown"})
                if "offline" in body["text"]:
                    return httpx.Response(503, json={"executed": False, "error_code": "WECHAT_FOREGROUND_FAILED", "detail": "fg fail"})
                return httpx.Response(200, json={"executed": True, "route": "detached_window"})
        return httpx.Response(404)

    driver = LinuxDriver(
        read_backend="linux_reader",
        reader_http_url="http://127.0.0.1:5037",
        sender_url="http://127.0.0.1:5036",
        sender_token="lin_tok",
        my_wxid=bot_wxid,
        display_name="Linux小赫",
        subscribed_sessions=[room_id],
        http_transport=httpx.MockTransport(combined_handler),
    )

    status = await driver.get_account_status()
    assert status.platform == "linux"
    assert status.online is True
    assert status.capabilities["send_text"] is True

    # Seed baseline poll -> no historical replay
    received = []

    async def _on_msg(m):
        received.append(m)

    await driver.poll_once(_on_msg)
    assert received == []

    # Append new inbound + self echo row -> incremental delivery
    table = msg_table_name(room_id)
    mconn = sqlite3.connect(plain_root / "db_storage" / "message" / "message_0.db")
    mconn.execute(
        f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?)',
        (2, 9002, 1, 2, 1766456050, 1766456050002, "wxid_alice:\n@Linux小赫 你好"),
    )
    mconn.execute(
        f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?)',
        (3, 9003, 1, 1, 1766456055, 1766456055003, "你好，我在 Linux 上运行"),
    )
    mconn.commit()
    mconn.close()

    await driver.poll_once(_on_msg)
    assert [m.platform_message_id for m in received] == ["9002", "9003"]
    assert received[0].is_self is False and received[1].is_self is True

    # Startup prepare & env toggle
    monkeypatch.delenv("LINUX_SENDER_AUTO_PREPARE", raising=False)
    prep = await driver.prepare_send_targets([{"target": "Linux测试群", "expectedWindowTitle": "Linux测试群"}])
    assert prep["prepared"] is True
    monkeypatch.setenv("LINUX_SENDER_AUTO_PREPARE", "false")
    prep_off = await driver.prepare_send_targets([{"target": "Linux测试群", "expectedWindowTitle": "Linux测试群"}])
    assert prep_off["skipped"] is True

    # Send outcomes: ok / uncertain on timeout / uncertain on UI_STATE_UNKNOWN / retryable on 503
    ok = await driver.verify_and_send_text(room_id, "Linux测试群", "Linux测试群", "你好")
    assert ok.executed is True
    to = await driver.verify_and_send_text(room_id, "Linux测试群", "Linux测试群", "timeout test")
    assert to.uncertain is True and to.retryable is False
    unk = await driver.verify_and_send_text(room_id, "Linux测试群", "Linux测试群", "unknown test")
    assert unk.uncertain is True and unk.retryable is False
    fg_fail = await driver.verify_and_send_text(room_id, "Linux测试群", "Linux测试群", "offline test")
    assert fg_fail.executed is False and fg_fail.retryable is True and fg_fail.error_code == "WECHAT_FOREGROUND_FAILED"

    # Config loader & BridgeRuntime._build_driver wire LinuxDriver cleanly
    env_file = tmp_path / ".env"
    env_file.write_text("BRIDGE_API_TOKEN=tok_test\n", encoding="utf-8")
    bridge_yaml = tmp_path / "bridge.linux.yaml"
    bridge_yaml.write_text(
        f"server:\n  db_path: '{tmp_path / 'b.db'}'\n  audit_log_dir: '{tmp_path / 'audit'}'\n"
        "driver:\n  type: linux\n",
        encoding="utf-8",
    )
    sessions_yaml = tmp_path / "sessions.yaml"
    sessions_yaml.write_text("sessions: []\n", encoding="utf-8")
    monkeypatch.setenv("WCHAT_LINUX_READ_BACKEND", "linux_reader")
    monkeypatch.setenv("LINUX_READER_HTTP_URL", "http://127.0.0.1:5037")
    monkeypatch.setenv("LINUX_SENDER_URL", "http://127.0.0.1:5036")
    monkeypatch.setenv("LINUX_SENDER_TOKEN", "lin_tok")

    cfg = load_bridge_config(bridge_yaml=bridge_yaml, sessions_yaml=sessions_yaml, env_file=env_file)
    assert cfg.driver.type == "linux"
    assert cfg.driver.linux.sender_token == "lin_tok"
    runtime = BridgeRuntime(cfg)
    assert isinstance(runtime.driver, LinuxDriver)
    await runtime.driver.stop()
    runtime.store.close()

    await driver.stop()
    reader_backend.close()
