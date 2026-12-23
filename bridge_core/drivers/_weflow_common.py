"""Shared WeFlow ChatLab normalization helpers used by macOS and Windows drivers."""

from __future__ import annotations

import re
from typing import Any, Optional

from bridge_core.models import ChatType, MessageKind, NormalizedMessage

_ACCOUNT_SUFFIX_RE = re.compile(r"_[0-9a-f]{4}$")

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
    s = sender_id.strip().lower()
    m = my_wxid.strip().lower()
    if s == m or s.startswith(f"{m}_") or m.startswith(f"{s}_"):
        return True
    return _ACCOUNT_SUFFIX_RE.sub("", s) == _ACCOUNT_SUFFIX_RE.sub("", m)


def _extract_mentions(raw_msg: dict[str, Any], payload: Optional[dict[str, Any]] = None) -> list[str]:
    raw_list = raw_msg.get("mentions")
    if raw_list is None and payload is not None:
        raw_list = payload.get("mentions")
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    for item in raw_list:
        if isinstance(item, str):
            val = item.strip()
            if val:
                out.append(val)
        elif isinstance(item, dict):
            for key in ("groupNickname", "displayName", "name", "wxid", "platformId", "username"):
                val = str(item.get(key) or "").strip()
                if val:
                    out.append(val)
                    break
    return list(dict.fromkeys(out))


def _extract_mention_me(raw_msg: dict[str, Any], payload: Optional[dict[str, Any]] = None) -> bool:
    for container in (raw_msg, payload or {}):
        if container.get("mentionMe") is True or container.get("mention_me") is True:
            return True
    return False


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
    sender_name = str(raw_msg.get("senderName") or raw_msg.get("sender_name") or "").strip() or None
    is_self = bool(raw_msg.get("isSelf") or raw_msg.get("is_self")) or is_self_sender(sender_id, my_wxid)
    return NormalizedMessage(
        session_id=session_id,
        chat_type=chat_type_for_session(session_id),
        platform_message_id=svr_id,
        sort_seq=ts * 1000,
        timestamp=ts,
        sender_id=sender_id,
        sender_name=sender_name,
        is_self=is_self,
        kind=CHATLAB_KIND_MAP.get(msg_type_int, MessageKind.OTHER),
        content=content,
        mentions=_extract_mentions(raw_msg, payload),
        mention_me=_extract_mention_me(raw_msg, payload),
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
        is_self = bool(item.get("isSelf") or item.get("is_self")) or is_self_sender(sender_id, my_wxid)
        out.append(
            NormalizedMessage(
                session_id=session_id,
                chat_type=chat_type_for_session(session_id),
                platform_message_id=str(item.get("platformMessageId") or f"idx_{offset + idx}"),
                sort_seq=ts * 1000 + idx,
                timestamp=ts,
                sender_id=sender_id,
                sender_name=members.get(sender_id),
                is_self=is_self,
                kind=CHATLAB_KIND_MAP.get(msg_type, MessageKind.OTHER),
                content=str(item.get("content") or ""),
                mentions=_extract_mentions(item),
                mention_me=_extract_mention_me(item),
                raw_type=msg_type,
                reply_to_id=item.get("referencedPlatformMessageId"),
                url=item.get("url"),
            )
        )
    return out
