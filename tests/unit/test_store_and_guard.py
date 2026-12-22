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
    # Even if dedup cache were empty for same timestamp & older/equal sort_seq (different server_id edge case)
    boundary_dup = _msg(svr="9001_alt", ts=1700000100, sort_seq=1700000100000, content="同秒旧消息")
    assert restarted.accept_inbound_message(boundary_dup) is False

    # Genuinely new message is accepted and updates cursor
    new_msg = _msg(svr="9002", ts=1700000105, sort_seq=1700000105000, content="新消息")
    assert restarted.accept_inbound_message(new_msg) is True
    assert restarted.accept_inbound_message(new_msg) is False
    cursor = restarted.get_cursor("123@chatroom")
    assert cursor is not None
    assert cursor["last_server_id"] == "9002"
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

    guard = BridgeGuard([b1], allow_file_roots=[str(tmp_path)])
    assert guard.require_read("123@chatroom").session_id == "123@chatroom"
    with pytest.raises(GuardError) as exc_info:
        guard.require_read("unknown@chatroom")
    assert exc_info.value.error_code == "FORBIDDEN_SESSION"

    with pytest.raises(GuardError) as exc_send:
        guard.require_send("123@chatroom")
    assert exc_send.value.error_code == "FORBIDDEN_SESSION"

    allowed_file = tmp_path / "report.txt"
    allowed_file.write_text("ok", encoding="utf-8")
    assert guard.validate_file_path(str(allowed_file)) == allowed_file.resolve()
    with pytest.raises(GuardError) as exc_path:
        guard.validate_file_path("/etc/hosts")
    assert exc_path.value.error_code == "FORBIDDEN_FILE_PATH"


def test_store_event_replay_after_seq(tmp_path: Path) -> None:
    store = BridgeStore(tmp_path / "bridge.db")
    e1 = store.append_event("new_message", {"id": 1}, occurred_at=int(time.time()))
    e2 = store.append_event("new_message", {"id": 2}, occurred_at=int(time.time()))
    replayed = store.get_events_after(e1.seq)
    assert len(replayed) == 1
    assert replayed[0].seq == e2.seq
    assert replayed[0].payload == {"id": 2}
    store.close()
