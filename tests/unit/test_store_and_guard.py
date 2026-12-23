from __future__ import annotations

import time
from pathlib import Path

import pytest

from bridge_core.config import validate_sessions
from bridge_core.guard import BridgeGuard, GuardError
from bridge_core.models import ChatType, DeliveryRecord, DeliveryState, MessageKind, NormalizedMessage, SessionBinding
from bridge_core.store import BridgeStore


def _msg(
    *,
    session_id: str = "123@chatroom",
    svr: str = "1001",
    ts: int = 1700000100,
    sort_seq: int = 1700000100000,
    kind: MessageKind = MessageKind.TEXT,
    content: str = "hello",
) -> NormalizedMessage:
    return NormalizedMessage(
        session_id=session_id,
        chat_type=ChatType.GROUP,
        platform_message_id=svr,
        local_id=1,
        sort_seq=sort_seq,
        timestamp=ts,
        sender_id="wxid_alice",
        sender_name="Alice",
        kind=kind,
        content=content,
    )


def test_store_blocks_restart_boundary_replay(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge.db"
    store = BridgeStore(db_path)
    old_msg = _msg(svr="9001", ts=1700000100, sort_seq=1700000100000, content="历史边界消息")
    assert store.seed_cursor_if_absent(old_msg) is True
    store.close()

    # Simulate process restart with fresh BridgeStore instance
    restarted = BridgeStore(db_path)
    # Upstream weflow re-emits the boundary message with exact same timestamp/server_id
    assert restarted.accept_inbound_message(old_msg) is False
    # Strictly older message before seed_timestamp is rejected
    older_msg = _msg(svr="8999", ts=1700000099, sort_seq=1700000099000, content="种子之前的旧消息")
    assert restarted.accept_inbound_message(older_msg) is False
    # Distinct message in the same second as seed_timestamp is accepted (P0-3: no same-second drop)
    same_sec_msg = _msg(svr="9001_alt", ts=1700000100, sort_seq=1700000100001, content="同秒新消息")
    assert restarted.accept_inbound_message(same_sec_msg) is True
    assert restarted.accept_inbound_message(same_sec_msg) is False

    # Multiple distinct messages in the same second and minor out-of-order late arrivals are accepted
    new_msg_1 = _msg(svr="9002", ts=1700000105, sort_seq=1700000105000, content="新消息1")
    new_msg_2 = _msg(svr="9003", ts=1700000105, sort_seq=1700000105001, content="新消息2")
    late_msg = _msg(svr="9002_late", ts=1700000103, sort_seq=1700000103000, content="乱序晚到消息")
    assert restarted.accept_inbound_message(new_msg_1) is True
    assert restarted.accept_inbound_message(new_msg_2) is True
    assert restarted.accept_inbound_message(late_msg) is True
    assert restarted.accept_inbound_message(new_msg_1) is False
    cursor = restarted.get_cursor("123@chatroom")
    assert cursor is not None
    assert cursor["last_server_id"] == "9003"
    restarted.close()


def test_store_allows_recall_at_earlier_timestamp(tmp_path: Path) -> None:
    store = BridgeStore(tmp_path / "bridge.db")
    assert store.accept_inbound_message(_msg(svr="9002", ts=1700000200, sort_seq=200)) is True
    recall = _msg(svr="9001", ts=1700000150, sort_seq=150, kind=MessageKind.RECALL, content="Alice 撤回了一条消息")
    assert store.accept_inbound_message(recall) is True
    store.close()


def test_guard_allowlist_and_unique_search_target(tmp_path: Path) -> None:
    b1 = SessionBinding(
        session_id="123@chatroom",
        chat_type=ChatType.GROUP,
        display_name="群A",
        search_target="群A",
        allow_read=True,
        allow_send=False,
    )
    b2 = SessionBinding(
        session_id="456@chatroom",
        chat_type=ChatType.GROUP,
        display_name="群A别名",
        search_target="群A",
    )
    with pytest.raises(ValueError, match="Ambiguous search_target"):
        validate_sessions([b1, b2])

    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")

    guard = BridgeGuard([b1], allow_file_roots=[str(allowed_dir)])
    assert guard.require_read("123@chatroom").session_id == "123@chatroom"
    with pytest.raises(GuardError) as exc_info:
        guard.require_read("unknown@chatroom")
    assert exc_info.value.error_code == "FORBIDDEN_SESSION"

    with pytest.raises(GuardError) as exc_send:
        guard.require_send("123@chatroom")
    assert exc_send.value.error_code == "FORBIDDEN_SESSION"

    allowed_file = allowed_dir / "report.txt"
    allowed_file.write_text("ok", encoding="utf-8")
    assert guard.validate_file_path(str(allowed_file)) == allowed_file.resolve()

    # Cross-platform: both existing and nonexistent paths outside allow_file_roots must return FORBIDDEN_FILE_PATH
    with pytest.raises(GuardError) as exc_path:
        guard.validate_file_path(str(outside_file))
    assert exc_path.value.error_code == "FORBIDDEN_FILE_PATH"

    with pytest.raises(GuardError) as exc_missing_outside:
        guard.validate_file_path(str(tmp_path / "does_not_exist.txt"))
    assert exc_missing_outside.value.error_code == "FORBIDDEN_FILE_PATH"

    with pytest.raises(GuardError) as exc_missing_inside:
        guard.validate_file_path(str(allowed_dir / "missing.txt"))
    assert exc_missing_inside.value.error_code == "FILE_NOT_FOUND"


def test_store_event_replay_after_seq(tmp_path: Path) -> None:
    store = BridgeStore(tmp_path / "bridge.db")
    e1 = store.append_event("new_message", {"id": 1}, occurred_at=int(time.time()))
    e2 = store.append_event("new_message", {"id": 2}, occurred_at=int(time.time()))
    replayed = store.get_events_after(e1.seq)
    assert len(replayed) == 1
    assert replayed[0].seq == e2.seq
    assert replayed[0].payload == {"id": 2}
    assert store.get_max_event_seq() == e2.seq
    store.close()


def test_guard_kill_switch_persists_across_store_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "ks.db"
    binding = SessionBinding(
        session_id="123@chatroom",
        chat_type=ChatType.GROUP,
        display_name="群A",
        search_target="群A",
        allow_read=True,
        allow_send=True,
    )
    store1 = BridgeStore(db_path)
    guard1 = BridgeGuard([binding], store=store1)
    assert guard1.kill_switch_active is False
    guard1.set_kill_switch(True, "emergency")
    store1.close()

    store2 = BridgeStore(db_path)
    guard2 = BridgeGuard([binding], store=store2)
    assert guard2.kill_switch_active is True
    assert guard2.kill_switch_reason == "emergency"
    with pytest.raises(GuardError) as exc_info:
        guard2.require_send("123@chatroom")
    assert exc_info.value.error_code == "KILL_SWITCH_ACTIVE"
    store2.close()
