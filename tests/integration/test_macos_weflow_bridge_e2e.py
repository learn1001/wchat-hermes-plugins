from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
import websockets
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from bridge_core.app import create_app
from bridge_core.config import BridgeConfig, DriverConfig, MacOSDriverConfig, SendPolicyConfig, ServerConfig
from bridge_core.models import ChatType, SessionBinding

WEFLOW_DIR = Path(
    os.getenv("WEFLOW_DIR") or (Path(__file__).resolve().parents[3] / "mac-baseline" / "weflow-api-cli-public")
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _encode_len(field_no: int, buf: bytes) -> bytes:
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(buf)) + buf


def _encode_room_data(members: list[tuple[str, str]]) -> bytes:
    parts = []
    for uname, dname in members:
        inner = _encode_len(1, uname.encode("utf-8")) + _encode_len(2, dname.encode("utf-8"))
        parts.append(_encode_len(1, inner))
    return b"".join(parts)


def _create_synthetic_v4_db(db_root: Path, room_id: str, my_wxid: str, alice_wxid: str) -> tuple[Path, Path, str, int]:
    storage = db_root / my_wxid / "db_storage"
    (storage / "session").mkdir(parents=True, exist_ok=True)
    (storage / "contact").mkdir(parents=True, exist_ok=True)
    (storage / "message").mkdir(parents=True, exist_ok=True)

    t1 = int(time.time()) - 60
    session_db = storage / "session" / "session.db"
    sdb = sqlite3.connect(str(session_db))
    sdb.execute(
        "CREATE TABLE SessionTable (username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, "
        "last_timestamp INTEGER, sort_timestamp INTEGER, last_msg_locald_id INTEGER, "
        "last_msg_type INTEGER, last_sender_display_name TEXT)"
    )
    sdb.execute("INSERT INTO SessionTable VALUES (?, 2, 0, ?, ?, 1, 1, 'Alice')", (room_id, t1, t1))
    sdb.commit()
    sdb.close()

    contact_db = storage / "contact" / "contact.db"
    cdb = sqlite3.connect(str(contact_db))
    cdb.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, remark TEXT, nick_name TEXT, alias TEXT, local_type INTEGER)"
    )
    cdb.execute("CREATE TABLE chat_room (username TEXT PRIMARY KEY, ext_buffer BLOB)")
    cdb.execute("INSERT INTO contact VALUES (?, '', 'HermesBot', 'hermes_bot', 1)", (my_wxid,))
    cdb.execute("INSERT INTO contact VALUES (?, 'Alice备注', 'Alice', 'alice_id', 1)", (alice_wxid,))
    cdb.execute("INSERT INTO contact VALUES (?, '', '集成测试群', '', 2)", (room_id,))
    ext_buf = _encode_room_data([(my_wxid, "Hermes助手"), (alice_wxid, "Alice")])
    cdb.execute("INSERT INTO chat_room VALUES (?, ?)", (room_id, ext_buf))
    cdb.commit()
    cdb.close()

    table_name = "Msg_" + hashlib.md5(room_id.encode("utf-8")).hexdigest()
    msg_db = storage / "message" / "message_0.db"
    mdb = sqlite3.connect(str(msg_db))
    mdb.execute("CREATE TABLE Timestamp (timestamp INTEGER)")
    mdb.execute("CREATE TABLE Name2Id (user_name TEXT)")
    mdb.execute(
        f"CREATE TABLE {table_name} (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, "
        "real_sender_id INTEGER, create_time INTEGER, sort_seq INTEGER, status INTEGER, "
        "message_content TEXT, compress_content TEXT)"
    )
    mdb.execute("INSERT INTO Timestamp VALUES (?)", (t1 - 100,))
    mdb.execute("INSERT INTO Name2Id (user_name) VALUES (?)", (alice_wxid,))  # rowid 1
    mdb.execute("INSERT INTO Name2Id (user_name) VALUES (?)", (my_wxid,))     # rowid 2
    mdb.execute(
        f"INSERT INTO {table_name} VALUES (1, '9100000000000000001', 1, 1, ?, ?, 3, ?, '')",
        (t1, t1 * 1000, f"{alice_wxid}:\n历史边界消息"),
    )
    mdb.commit()
    mdb.close()
    return session_db, msg_db, table_name, t1


@pytest.mark.skipif(
    not (WEFLOW_DIR / "dist" / "index.js").exists() or shutil.which("node") is None,
    reason="weflow-api-cli-public dist/index.js or node not available",
)
async def test_macos_weflow_bridge_e2e(tmp_path: Path) -> None:
    room_id = "1234567890@chatroom"
    my_wxid = "wxid_bot_test"
    alice_wxid = "wxid_alice_001"
    session_db, msg_db, table_name, t1 = _create_synthetic_v4_db(tmp_path / "xwechat_files", room_id, my_wxid, alice_wxid)

    wf_http_port = _free_port()
    wf_ws_port = _free_port()
    wcb_port = _free_port()
    bridge_port = _free_port()

    # 1. Start real weflow-api-cli-public against synthetic v4 SQLite
    env = {
        **os.environ,
        "DB_PATH": str(tmp_path / "xwechat_files"),
        "DECRYPT_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "MY_WXID": my_wxid,
        "HTTP_HOST": "127.0.0.1",
        "HTTP_PORT": str(wf_http_port),
        "WS_HOST": "127.0.0.1",
        "WS_PORT": str(wf_ws_port),
        "IMAGE_EXPORT_ENABLED": "false",
        "WCDB_DLL_ENABLED": "false",
        "LOG_ENABLED": "false",
        "LOG_DIR": str(tmp_path / "weflow_logs"),
    }
    wf_proc = subprocess.Popen(
        [shutil.which("node"), "dist/index.js"],
        cwd=str(WEFLOW_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # 2. Start lightweight mock WeChatBridge HTTP server (5033) that writes self-echo into synthetic DB
    sent_payloads: list[dict] = []

    wcb_app = FastAPI()

    @wcb_app.get("/health")
    async def handle_wcb_health() -> PlainTextResponse:
        return PlainTextResponse("OK: HEALTH")

    @wcb_app.post("/")
    async def handle_wcb_post(request: Request) -> PlainTextResponse:
        data = await request.json()
        sent_payloads.append(data)
        assert data.get("expectedWindowTitle") == "集成测试群"
        t_echo = int(time.time()) + 10
        mdb = sqlite3.connect(str(msg_db))
        mdb.execute(
            f"INSERT INTO {table_name} VALUES (3, '9100000000000000003', 1, 2, ?, ?, 2, ?, '')",
            (t_echo, t_echo * 1000, data["text"]),
        )
        mdb.commit()
        mdb.close()
        sdb = sqlite3.connect(str(session_db))
        sdb.execute(
            "UPDATE SessionTable SET last_timestamp = ?, sort_timestamp = ?, last_msg_locald_id = 3 WHERE username = ?",
            (t_echo, t_echo, room_id),
        )
        sdb.commit()
        sdb.close()
        return PlainTextResponse("OK")

    wcb_server = uvicorn.Server(uvicorn.Config(wcb_app, host="127.0.0.1", port=wcb_port, log_level="warning"))
    wcb_task = asyncio.create_task(wcb_server.serve())

    bridge_server = None
    bridge_task = None
    try:
        # Wait for WeFlow /health and mock WeChatBridge readiness
        async with httpx.AsyncClient(trust_env=False) as hc:
            for _ in range(40):
                try:
                    r = await hc.get(f"http://127.0.0.1:{wf_http_port}/health")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.15)
            else:
                raise RuntimeError("weflow-api-cli-public did not become healthy")

        # 3. Start Bridge Core with MacOSDriver
        cfg = BridgeConfig(
            server=ServerConfig(
                host="127.0.0.1",
                port=bridge_port,
                db_path=str(tmp_path / "bridge.db"),
                audit_log_dir=str(tmp_path / "audit"),
            ),
            driver=DriverConfig(
                type="macos",
                macos=MacOSDriverConfig(
                    weflow_http_url=f"http://127.0.0.1:{wf_http_port}",
                    weflow_ws_url=f"ws://127.0.0.1:{wf_ws_port}",
                    wechatbridge_url=f"http://127.0.0.1:{wcb_port}",
                ),
            ),
            send_policy=SendPolicyConfig(ack_timeout_seconds=5.0, ui_send_cooldown_ms=10),
            sessions=[
                SessionBinding(
                    session_id=room_id,
                    chat_type=ChatType.GROUP,
                    display_name="集成测试群",
                    search_target="集成测试群",
                    expected_window_title="集成测试群",
                    allow_read=True,
                    allow_send=True,
                )
            ],
            api_token="e2e_token",
            my_wxid=my_wxid,
            my_display_name="Hermes助手",
        )
        b_app = create_app(cfg)
        uv_cfg = uvicorn.Config(b_app, host="127.0.0.1", port=bridge_port, log_level="warning")
        bridge_server = uvicorn.Server(uv_cfg)
        bridge_task = asyncio.create_task(bridge_server.serve())

        async with httpx.AsyncClient(trust_env=False) as hc:
            for _ in range(40):
                try:
                    r = await hc.get(f"http://127.0.0.1:{bridge_port}/v1/health")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.15)
            else:
                raise RuntimeError("Bridge Core did not become healthy")

        await asyncio.sleep(0.6)  # Allow WeFlow WS bootstrap baseline

        # 4. Subscribe to Bridge Core WS, inject a new message into synthetic DB,
        #    and verify Bridge Core drops WeFlow's boundary replay ("历史边界消息")!
        async with websockets.connect(f"ws://127.0.0.1:{bridge_port}/v1/events?after_seq=0&token=e2e_token") as ws:
            t2 = max(t1 + 5, int(time.time()))
            mdb = sqlite3.connect(str(msg_db))
            mdb.execute(
                f"INSERT INTO {table_name} VALUES (2, '9100000000000000002', 1, 1, ?, ?, 3, ?, '')",
                (t2, t2 * 1000, f"{alice_wxid}:\n@Hermes助手 真实新消息"),
            )
            mdb.commit()
            mdb.close()

            sdb = sqlite3.connect(str(session_db))
            sdb.execute(
                "UPDATE SessionTable SET unread_count = 1, last_timestamp = ?, sort_timestamp = ?, last_msg_locald_id = 2 WHERE username = ?",
                (t2, t2, room_id),
            )
            sdb.commit()
            sdb.close()

            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            evt = json.loads(raw)
            assert evt["event_type"] == "new_message"
            assert evt["payload"]["platform_message_id"] == "9100000000000000002"
            assert "真实新消息" in evt["payload"]["content"]

            # 5. Send outbound reply -> WeChatBridge mock writes self-echo -> Bridge Core confirms!
            async with httpx.AsyncClient(trust_env=False) as hc:
                r_send = await hc.post(
                    f"http://127.0.0.1:{bridge_port}/v1/messages/send-text",
                    headers={"X-Bridge-Token": "e2e_token"},
                    json={
                        "session_id": room_id,
                        "text": "已收到你的新消息",
                        "idempotency_key": "e2e_send_001",
                    },
                    timeout=10.0,
                )
            assert r_send.status_code == 200
            assert r_send.json()["state"] == "confirmed"
            assert len(sent_payloads) == 1

            # Verify self-echo did NOT generate a new_message inbound event (only delivery_update events)
            for _ in range(3):
                try:
                    next_raw = await asyncio.wait_for(ws.recv(), timeout=0.6)
                    next_evt = json.loads(next_raw)
                    assert next_evt["event_type"] != "new_message"
                except asyncio.TimeoutError:
                    break
    finally:
        if bridge_server:
            bridge_server.should_exit = True
        if bridge_task:
            try:
                await asyncio.wait_for(bridge_task, timeout=3.0)
            except Exception:
                bridge_task.cancel()
        wcb_server.should_exit = True
        try:
            await asyncio.wait_for(wcb_task, timeout=3.0)
        except Exception:
            wcb_task.cancel()
        wf_proc.terminate()
        try:
            wf_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            wf_proc.kill()
