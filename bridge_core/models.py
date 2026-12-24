"""Unified data models for Bridge Core, drivers, and上层 adapters."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class ChatType(str, Enum):
    DM = "dm"
    GROUP = "group"


class MessageKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    VOICE = "voice"
    VIDEO = "video"
    FILE = "file"
    EMOJI = "emoji"
    LINK = "link"
    REPLY = "reply"
    SYSTEM = "system"
    RECALL = "recall"
    OTHER = "other"


class DeliveryState(str, Enum):
    PENDING = "pending"
    SENDING = "sending"
    AWAITING_ACK = "awaiting_ack"
    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"
    FAILED = "failed"


class AccountStatus(BaseModel):
    platform: Literal["macos", "windows", "linux", "synthetic"]
    online: bool
    wxid: str
    display_name: str
    aliases: list[str] = Field(default_factory=list)
    capabilities: dict[str, bool] = Field(default_factory=dict)
    kill_switch_active: bool = False


class SessionBinding(BaseModel):
    session_id: str
    chat_type: ChatType
    display_name: str
    search_target: str
    expected_window_title: Optional[str] = None
    allow_read: bool = True
    allow_send: bool = False
    intent_gate_enabled: bool = True
    intent_threshold: float = 0.65
    intent_confidence_min: float = 0.80
    group_aliases: list[str] = Field(default_factory=list)

    def resolved_window_title(self) -> str:
        return (self.expected_window_title or self.display_name).strip()


class NormalizedMessage(BaseModel):
    session_id: str
    chat_type: ChatType
    platform_message_id: str
    local_id: Optional[int] = None
    sort_seq: int = 0
    timestamp: int
    sender_id: str
    sender_name: Optional[str] = None
    is_self: bool = False
    kind: MessageKind = MessageKind.TEXT
    content: str
    raw_type: Optional[int] = None
    reply_to_id: Optional[str] = None
    mentions: list[str] = Field(default_factory=list)
    mention_me: bool = False
    url: Optional[str] = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class BridgeEvent(BaseModel):
    seq: int
    event_type: Literal["new_message", "delivery_update", "status_change"]
    occurred_at: int
    payload: dict[str, Any]


class SendTextRequest(BaseModel):
    session_id: str
    text: str = Field(min_length=1, max_length=8000)
    idempotency_key: str = Field(min_length=8, max_length=128)
    reply_to_id: Optional[str] = None
    caller: str = "hermes_plugin"


class SendFileRequest(BaseModel):
    session_id: str
    file_path: Optional[str] = None
    content_base64: Optional[str] = None
    filename: Optional[str] = None
    media_type: Literal["auto", "image", "file"] = "auto"
    idempotency_key: str = Field(min_length=8, max_length=128)
    caller: str = "hermes_plugin"


class DeliveryRecord(BaseModel):
    delivery_id: str
    idempotency_key: str
    session_id: str
    kind: Literal["text", "file"]
    content_preview: str
    content_hash: str
    state: DeliveryState
    platform_message_id: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    created_at: int
    updated_at: int


class DriverSendOutcome(BaseModel):
    executed: bool
    uncertain: bool = False
    retryable: bool = False
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class KillSwitchRequest(BaseModel):
    active: bool
    reason: str = ""
