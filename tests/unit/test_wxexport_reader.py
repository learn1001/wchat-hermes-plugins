from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from wxexport_reader.backend import LiveWxExportBackend
from wxexport_reader.models import ReaderConfig, ReaderHealth
from wxexport_reader.parser import (
    PlainSQLiteReader,
    clean_message_content,
    infer_wechat_raw_type,
    parse_chatroom_ext_buffer,
    strip_account_suffix,
    strip_group_sender_prefix,
    wxid_matches,
)


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _encode_len(field_no: int, buf: bytes) -> bytes:
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(buf)) + buf


def _encode_room_ext_buffer(members: list[tuple[str, str]]) -> bytes:
    parts = []
    for uname, gnick in members:
        inner = _encode_len(1, uname.encode("utf-8")) + _encode_len(2, gnick.encode("utf-8"))
        parts.append(_encode_len(1, inner))
    return b"".join(parts)


def create_synthetic_plain4(
    plain_root: Path,
    *,
    room_id: str = "555666@chatroom",
    self_base_wxid: str = "wxid_bot_demo",
    alice_wxid: str = "wxid_alice_demo",
) -> Path:
    storage = plain_root / "db_storage"
    (storage / "contact").mkdir(parents=True, exist_ok=True)
    (storage / "session").mkdir(parents=True, exist_ok=True)
    (storage / "message").mkdir(parents=True, exist_ok=True)

    cdb = sqlite3.connect(str(storage / "contact" / "contact.db"))
    cdb.execute(
        "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT, alias TEXT)"
    )
    cdb.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, ext_buffer BLOB)")
    cdb.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
    cdb.execute("INSERT INTO contact VALUES (1, ?, 'BotGlobal', '', 'bot_alias')", (self_base_wxid,))
    cdb.execute("INSERT INTO contact VALUES (2, ?, 'AliceNick', 'Alice备注', 'alice_a')", (alice_wxid,))
    cdb.execute("INSERT INTO contact VALUES (3, ?, '测试研发群', '', '')", (room_id,))
    ext = _encode_room_ext_buffer([(self_base_wxid, "小赫机器人"), (alice_wxid, "群内Alice")])
    cdb.execute("INSERT INTO chat_room VALUES (10, ?, ?)", (room_id, ext))
    cdb.execute("INSERT INTO chatroom_member VALUES (10, 1)")
    cdb.execute("INSERT INTO chatroom_member VALUES (10, 2)")
    cdb.commit()
    cdb.close()

    sdb = sqlite3.connect(str(storage / "session" / "session.db"))
    sdb.execute("CREATE TABLE SessionTable (username TEXT PRIMARY KEY, summary TEXT, last_timestamp INTEGER)")
    sdb.execute("INSERT INTO SessionTable VALUES (?, '最新消息', 1766456078)", (room_id,))
    sdb.execute("INSERT INTO SessionTable VALUES (?, '私聊内容', 1766456000)", (alice_wxid,))
    sdb.commit()
    sdb.close()

    table = "Msg_" + hashlib.md5(room_id.encode("utf-8")).hexdigest()
    mdb = sqlite3.connect(str(storage / "message" / "message_0.db"))
    mdb.execute("CREATE TABLE Name2Id (user_name TEXT)")
    mdb.execute(
        f'CREATE TABLE "{table}" ('
        "local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, "
        "real_sender_id INTEGER, create_time INTEGER, sort_seq INTEGER, "
        "message_content TEXT, compress_content BLOB)"
    )
    mdb.execute("INSERT INTO Name2Id (user_name) VALUES (?)", (alice_wxid,))     # rowid 1
    mdb.execute("INSERT INTO Name2Id (user_name) VALUES (?)", (self_base_wxid,)) # rowid 2
    mdb.execute(
        f'INSERT INTO "{table}" VALUES (1, "svr_101", 1, 1, 1766456010, 1766456010001, ?, NULL)',
        (f"{alice_wxid}:\n大家好",),
    )
    mdb.execute(
        f'INSERT INTO "{table}" VALUES (2, "svr_102", 1, 2, 1766456020, 1766456020002, ?, NULL)',
        ("收到，我是机器人",),
    )
    mdb.execute(
        f'INSERT INTO "{table}" VALUES (3, "svr_103", 1, 1, 1766456030, 1766456030003, ?, NULL)',
        (f"{alice_wxid}:\n<msg><appmsg><title>引用消息标题</title></appmsg></msg>",),
    )
    mdb.execute(
        f'INSERT INTO "{table}" VALUES (4, "svr_104", 1, 1, 1766456040, 1766456040004, ?, NULL)',
        (f"{alice_wxid}:\n<sysmsg><revokemsg><replacemsg>Alice 撤回了一条消息</replacemsg></revokemsg></sysmsg>",),
    )
    mdb.commit()
    mdb.close()
    return storage / "message" / "message_0.db"


class _StaticPlainBackend:
    def __init__(self, plain_root: Path, account_wxid: str, ready: bool = True) -> None:
        self.reader = PlainSQLiteReader(plain_root, account_wxid=account_wxid)
        self.account_wxid = account_wxid
        self.ready = ready
        self.error_code = "KEY_CAPTURE_FAILED"
        self.detail = "WeChat process not running"

    def health(self) -> ReaderHealth:
        if not self.ready:
            return ReaderHealth(
                status="degraded",
                wxid=self.account_wxid,
                client_version="4.2.1.57",
                database_ready=False,
                last_scan_at="2026-12-23T10:14:38+08:00",
                error_code=self.error_code,
                detail=self.detail,
            )
        return ReaderHealth(
            status="ok",
            wxid=self.account_wxid,
            self_wxid=self.reader.resolve_self_wxid(),
            client_version="4.2.1.57",
            database_ready=True,
            last_scan_at="2026-12-23T10:14:38+08:00",
        )

    def _check(self) -> None:
        if not self.ready:
            raise RuntimeError(f"{self.error_code}: {self.detail}")

    def list_sessions(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        self._check()
        return self.reader.list_sessions(keyword=keyword, limit=limit)

    def list_contacts(self, *, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        self._check()
        return self.reader.list_contacts(keyword=keyword, limit=limit)

    def get_chatlog(self, talker: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        self._check()
        return self.reader.get_messages(talker, limit=limit, offset=offset)

    def get_chatroom(self, *, keyword: str = "") -> list[dict[str, Any]]:
        self._check()
        return self.reader.get_chatroom(keyword=keyword)

    def close(self) -> None:
        self.reader.close()


def test_parser_wxid_suffix_and_message_helpers() -> None:
    assert strip_account_suffix("wxid_sample123456_c3f4") == "wxid_sample123456"
    assert wxid_matches("wxid_sample123456", "wxid_sample123456_c3f4") is True
    assert wxid_matches("wxid_sample123456_c3f4", "wxid_sample123456") is True
    assert wxid_matches("wxid_other", "wxid_sample123456_c3f4") is False

    assert strip_group_sender_prefix("wxid_alice:\n你好") == ("wxid_alice", "你好")
    assert strip_group_sender_prefix("普通文本") == (None, "普通文本")

    assert infer_wechat_raw_type(1, "<msg><img md5='a'/></msg>") == 3
    assert infer_wechat_raw_type(1, "<msg><appmsg><title>T</title></appmsg></msg>") == 49
    assert infer_wechat_raw_type(1, "<sysmsg><revokemsg/></sysmsg>") == 10002
    assert clean_message_content(49, "<msg><appmsg><title>文档链接</title></appmsg></msg>") == "文档链接"
    assert clean_message_content(3, "<msg><img/></msg>") == "[图片]"

    ext = _encode_room_ext_buffer([("wxid_a", "群名A"), ("wxid_b", "群名B")])
    assert parse_chatroom_ext_buffer(ext) == {"wxid_a": "群名A", "wxid_b": "群名B"}


def test_wxexport_reader_backend_contract_and_degraded_state(tmp_path: Path) -> None:
    plain_root = tmp_path / "plain4"
    create_synthetic_plain4(plain_root)
    backend = _StaticPlainBackend(plain_root, account_wxid="wxid_bot_demo_c3f4")

    try:
        # 1. health()
        h = backend.health().to_dict()
        assert h["status"] == "ok"
        assert h["database_ready"] is True
        assert h["wxid"] == "wxid_bot_demo_c3f4"
        assert h["self_wxid"] == "wxid_bot_demo"
        assert h["client_version"] == "4.2.1.57"

        # 2. list_sessions()
        items = backend.list_sessions(limit=10)
        assert len(items) == 2
        assert items[0]["userName"] == "555666@chatroom"
        assert items[0]["nickName"] == "测试研发群"
        assert items[0]["nTime"] == 1766456078

        # 3. list_contacts()
        contacts = backend.list_contacts(keyword="Alice")
        assert contacts[0]["userName"] == "wxid_alice_demo"

        # 4. get_chatroom() with protobuf ext_buffer groupNickname & isSelf suffix match
        rooms = backend.get_chatroom(keyword="555666@chatroom")
        assert len(rooms) == 1
        users_by_id = {u["userName"]: u for u in rooms[0]["users"]}
        assert users_by_id["wxid_bot_demo"]["groupNickname"] == "小赫机器人"
        assert users_by_id["wxid_bot_demo"]["isSelf"] is True
        assert users_by_id["wxid_alice_demo"]["groupNickname"] == "群内Alice"
        assert users_by_id["wxid_alice_demo"]["isSelf"] is False

        # 5. get_chatlog()
        msgs = backend.get_chatlog("555666@chatroom", limit=10)
        assert [m["id"] for m in msgs] == ["svr_101", "svr_102", "svr_103", "svr_104"]
        assert msgs[0]["sender"] == "wxid_alice_demo"
        assert msgs[0]["senderName"] == "群内Alice"
        assert msgs[0]["isSelf"] is False
        assert msgs[0]["content"] == "大家好"
        assert msgs[1]["isSelf"] is True
        assert msgs[1]["sender"] == "wxid_bot_demo"
        assert msgs[2]["type"] == 49
        assert msgs[2]["content"] == "引用消息标题"
        assert msgs[3]["type"] == 10002
        assert "撤回" in msgs[3]["content"]

        # 6. Degraded failure mode reports readable error in health() and raises on read methods
        backend.ready = False
        hd = backend.health().to_dict()
        assert hd["status"] == "degraded"
        assert hd["database_ready"] is False
        assert hd["error_code"] == "KEY_CAPTURE_FAILED"
        with pytest.raises(RuntimeError, match="KEY_CAPTURE_FAILED"):
            backend.list_sessions()
    finally:
        backend.close()


def test_wal_fingerprint_invalidation_error_classification_and_waiting_state(tmp_path: Path, monkeypatch) -> None:
    # WAL change detection & marker invalidation without modifying original files
    account_root = tmp_path / "xwechat_files" / "wxid_demo_c3f4"
    msg_dir = account_root / "db_storage" / "message"
    msg_dir.mkdir(parents=True)
    db_file = msg_dir / "message_0.db"
    wal_file = msg_dir / "message_0.db-wal"
    db_file.write_bytes(b"db_header")
    wal_file.write_bytes(b"wal_v1")

    db_paths = LiveWxExportBackend._core_db_paths(account_root)
    fp1 = LiveWxExportBackend._snapshot_fingerprints(db_paths)
    wal_file.write_bytes(b"wal_v2_longer")
    fp2 = LiveWxExportBackend._snapshot_fingerprints(db_paths)
    assert fp1 != fp2

    plain_root = tmp_path / "cache" / "plain4"
    plain_root.mkdir(parents=True)
    marker = plain_root / ".decrypted.json"
    marker.write_text(
        json.dumps({"db_storage/message/message_0.db": {"size": 9}, "db_storage/contact/contact.db": {"size": 9}}),
        encoding="utf-8",
    )
    LiveWxExportBackend._invalidate_changed_markers(plain_root, {"db_storage/message/message_0.db"})
    updated = json.loads(marker.read_text(encoding="utf-8"))
    assert "db_storage/message/message_0.db" not in updated
    assert "db_storage/contact/contact.db" in updated

    # Failure classification
    assert LiveWxExportBackend._classify_error(FileNotFoundError("WeChat data directory not found"))[0] == "DATA_DIR_NOT_FOUND"
    assert LiveWxExportBackend._classify_error(RuntimeError("WeChat 4.x process not running"))[0] == "WECHAT_PROCESS_NOT_FOUND"
    assert LiveWxExportBackend._classify_error(RuntimeError("未能获取 4.x 密钥"))[0] == "KEY_CAPTURE_FAILED"
    assert LiveWxExportBackend._classify_error(RuntimeError("WAL frame checksum corrupt"))[0] == "WAL_CORRUPT_OR_BUSY"
    assert LiveWxExportBackend._classify_error(RuntimeError("发现多个账号，请用 --account 指定"))[0] == "ACCOUNT_SELECTION_ERROR"

    # Root discovery prefers a directory containing a 4.x account over an empty/3.x default directory
    legacy_dir = tmp_path / "WeChat Files"
    legacy_dir.mkdir(exist_ok=True)
    modern_dir = tmp_path / "xwechat_files"
    modern_dir.mkdir(exist_ok=True)

    class _FakeAcc:
        def __init__(self, wxid: str, version: str) -> None:
            self.wxid = wxid
            self.version = version

    def _fake_discover(path: Path):
        if path == legacy_dir:
            return [_FakeAcc("wxid_old", "3.x")]
        if path == modern_dir:
            return [_FakeAcc("wxid_new_c3f4", "4.x")]
        return []

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    resolved = LiveWxExportBackend._discover_wechat_root(
        None,
        lambda: legacy_dir,
        discover_fn=_fake_discover,
        account_hint="wxid_new_c3f4",
    )
    assert resolved == modern_dir

    # When WeChat process is not running yet, LiveWxExportBackend quietly returns status='waiting' (no crash)
    waiting_backend = LiveWxExportBackend(
        ReaderConfig(cache_dir=tmp_path / "cache_wait", min_refresh_interval_s=0.0),
        process_pids_fn=lambda: [],
        require_wechat_process=True,
    )
    h_wait = waiting_backend.health()
    assert h_wait.status == "waiting"
    assert h_wait.wechat_running is False
    assert h_wait.database_ready is False
    assert h_wait.error_code == "WECHAT_PROCESS_NOT_FOUND"
    waiting_backend.close()


def test_wechat4_composite_quote_reply_parsing_and_windows_driver_normalization(tmp_path: Path) -> None:
    from bridge_core.drivers.windows import WindowsDriver
    from bridge_core.models import MessageKind
    from wxexport_reader.parser import parse_appmsg_details, split_wechat_local_type

    # WeChat 4.x composite local_type = (57 << 32) | 49 = 244813135921
    quote_local_type = (57 << 32) | 49
    assert quote_local_type == 244813135921
    assert split_wechat_local_type(quote_local_type) == (49, 57)

    quote_xml = (
        "<msg><appmsg appid='' sdkver='0'>"
        "<title>@Tim\u2005帮我总结下刚才那段</title>"
        "<type>57</type>"
        "<refermsg><type>1</type><svrid>888111</svrid>"
        "<displayname>Alice</displayname><content>刚才发的原始日志</content></refermsg>"
        "</appmsg></msg>"
    )
    assert infer_wechat_raw_type(quote_local_type, quote_xml) == 49
    assert clean_message_content(quote_local_type, quote_xml) == "@Tim\u2005帮我总结下刚才那段"
    details = parse_appmsg_details(quote_xml, local_sub_type=57)
    assert details["title"] == "@Tim\u2005帮我总结下刚才那段"
    assert details["reply_to_id"] == "888111"
    assert details["quoted_sender"] == "Alice"
    assert details["quoted_content"] == "刚才发的原始日志"
    assert details["is_quote"] is True

    # Malformed XML with unescaped '&' still extracts <title> cleanly via regex fallback
    malformed_xml = "<msg><appmsg><title>@Tim A & B</title><type>57</type><refermsg><svrid>999</svrid><displayname>Bob</displayname><content>x & y</content></refermsg></appmsg></msg>"
    assert clean_message_content(quote_local_type, malformed_xml) == "@Tim A & B"

    # End-to-end PlainSQLiteReader -> WindowsDriver normalization
    plain_root = tmp_path / "plain_quote"
    msg_db = create_synthetic_plain4(plain_root)
    room_id = "555666@chatroom"
    table = "Msg_" + hashlib.md5(room_id.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(str(msg_db))
    conn.execute(
        f'INSERT INTO "{table}" VALUES (5, "svr_105", ?, 1, 1766456050, 1766456050005, ?, NULL)',
        (quote_local_type, f"wxid_alice_demo:\n{quote_xml}"),
    )
    conn.commit()
    conn.close()

    reader = PlainSQLiteReader(plain_root, account_wxid="wxid_bot_demo_c3f4")
    try:
        msgs = reader.get_messages(room_id, limit=10)
        q_item = msgs[-1]
        assert q_item["id"] == "svr_105"
        assert q_item["type"] == 49
        assert q_item["subType"] == 57
        assert q_item["content"] == "@Tim\u2005帮我总结下刚才那段"
        assert q_item["replyToId"] == "888111"
        assert q_item["quotedSender"] == "Alice"
        assert q_item["quotedContent"] == "刚才发的原始日志"

        wd = WindowsDriver(my_wxid="wxid_bot_demo")
        norm = wd._normalize_chatlog_item(room_id, q_item)
        assert norm.kind == MessageKind.REPLY
        assert norm.content == "@Tim\u2005帮我总结下刚才那段"
        assert norm.reply_to_id == "888111"
        assert norm.attachments == [
            {
                "type": "quote",
                "reply_to_id": "888111",
                "sender": "Alice",
                "content": "刚才发的原始日志",
            }
        ]
    finally:
        reader.close()
