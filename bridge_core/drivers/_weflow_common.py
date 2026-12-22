"""Shared WeFlow ChatLab normalization helpers used by macOS and Windows drivers."""

from __future__ import annotations

from typing import Any, Optional

from bridge_core.models import ChatType, MessageKind, NormalizedMessage

CHATLAB_KIND_MAP = {
    0: MessageKind.TEXT,
    1: MessageKind.IMAGE,
    2: MessageKind.VOICE,
    3: MessageKind.VIDEO,
    4: MessageKind.FILE,
    5: MessageKind.EMOJI,
    7: MessageKind.LINK,
    25: MessageKind.REPLY,
    80: MessageKind.SYSTEM,
    81: MessageKind.RECALL,
}


def chat_type_for_session(session_id: str) -> ChatType:
    return ChatType.GROUP if session_id.endswith("@chatroom") else ChatType.DM


def is_self_sender(sender_id: str, my_wxid: str) -> bool:
    if not sender_id or not my_wxid:
        return False
    s = sender_id.lower()
    m = my_wxid.lower()
    return s == m or s.startswith(f"{m}_") or m.startswith(f"{s}_")


def normalize_weflow_ws_message(payload: dict[str, Any], *, my_wxid: str) -> Optional[NormalizedMessage]:
    session_id = str(payload.get("sessionId") or "").strip()
    raw_msg = payload.get("message") or {}
    if not session_id or not isinstance(raw_msg, dict):
        return None
    sender_id = str(raw_msg.get("sender") or session_id).strip()
    msg_type_int = int(raw_msg.get("type") if raw_msg.get("type") is not None else 99)
    ts = int(raw_msg.get("timestamp") or 0)
    svr_id = str(raw_msg.get("platformMessageId") or "").strip()
    content = str(raw_msg.get("content") or "")
    return NormalizedMessage(
        session_id=session_id,
        chat_type=chat_type_for_session(session_id),
        platform_message_id=svr_id,
        sort_seq=ts * 1000,
        timestamp=ts,
        sender_id=sender_id,
        is_self=is_self_sender(sender_id, my_wxid),
        kind=CHATLAB_KIND_MAP.get(msg_type_int, MessageKind.OTHER),
        content=content,
        raw_type=msg_type_int,
        reply_to_id=raw_msg.get("referencedPlatformMessageId"),
        url=raw_msg.get("url"),
    )


def normalize_weflow_chatlab_messages(
    session_id: str,
    data: dict[str, Any],
    *,
    my_wxid: str,
    offset: int = 0,
) -> list[NormalizedMessage]:
    members = {m.get("platformId"): m.get("groupNickname") or m.get("accountName") for m in data.get("members", [])}
    out: list[NormalizedMessage] = []
    for idx, item in enumerate(data.get("messages", [])):
        sender_id = str(item.get("sender") or "")
        ts = int(item.get("timestamp") or 0)
        msg_type = int(item.get("type") if item.get("type") is not None else 99)
        out.append(
            NormalizedMessage(
                session_id=session_id,
                chat_type=chat_type_for_session(session_id),
                platform_message_id=str(item.get("platformMessageId") or f"idx_{offset + idx}"),
                sort_seq=ts * 1000 + idx,
                timestamp=ts,
                sender_id=sender_id,
                sender_name=members.get(sender_id),
                is_self=is_self_sender(sender_id, my_wxid),
                kind=CHATLAB_KIND_MAP.get(msg_type, MessageKind.OTHER),
                content=str(item.get("content") or ""),
                raw_type=msg_type,
                reply_to_id=item.get("referencedPlatformMessageId"),
                url=item.get("url"),
            )
        )
    return out
