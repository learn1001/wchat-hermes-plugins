"""In-memory synthetic driver for deterministic tests, dry-run, and failure simulation."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any, Awaitable, Callable, Literal, Optional

from bridge_core.models import (
    AccountStatus,
    ChatType,
    DriverSendOutcome,
    MessageKind,
    NormalizedMessage,
    SessionBinding,
)


class SyntheticDriver:
    """Simulates WeChat read/write behavior including window-mismatch and silent ACK timeouts."""

    name = "synthetic"

    def __init__(
        self,
        *,
        my_wxid: str = "wxid_bot_test",
        display_name: str = "Hermes助手",
        aliases: Optional[list[str]] = None,
        bindings: Optional[list[SessionBinding]] = None,
    ) -> None:
        self.my_wxid = my_wxid
        self.display_name = display_name
        self.aliases = aliases or ["Hermes助手", "小赫"]
        self._on_message: Optional[Callable[[NormalizedMessage], Awaitable[None]]] = None
        self._seq_counter = 100
        self._messages: dict[str, list[NormalizedMessage]] = {}
        self._members: dict[str, list[dict[str, Any]]] = {}
        self._contacts: list[dict[str, Any]] = [
            {"username": my_wxid, "nickname": display_name, "remark": "", "alias": "hermes_bot"},
            {"username": "wxid_alice_001", "nickname": "Alice", "remark": "Alice备注", "alias": "alice"},
            {"username": "wxid_bob_002", "nickname": "Bob", "remark": "", "alias": "bob"},
        ]
        self._sessions: list[dict[str, Any]] = []
        self._active_window_title_override: Optional[str] = None
        self.send_mode: Literal["echo", "drop_echo", "window_mismatch", "driver_error"] = "echo"
        self.sent_calls: list[dict[str, Any]] = []

        now = int(time.time())
        for binding in bindings or []:
            self._sessions.append(
                {
                    "username": binding.session_id,
                    "displayName": binding.display_name,
                    "type": 2 if binding.chat_type == ChatType.GROUP else 1,
                    "lastTimestamp": now - 60,
                    "unreadCount": 0,
                }
            )
            self._members[binding.session_id] = [
                {"platformId": my_wxid, "accountName": display_name, "groupNickname": "Hermes助手"},
                {"platformId": "wxid_alice_001", "accountName": "Alice", "groupNickname": "Alice"},
                {"platformId": "wxid_bob_002", "accountName": "Bob", "groupNickname": "Bob"},
            ]
            self._messages[binding.session_id] = [
                NormalizedMessage(
                    session_id=binding.session_id,
                    chat_type=binding.chat_type,
                    platform_message_id=f"9000000000000000{self._seq_counter}",
                    local_id=1,
                    sort_seq=(now - 60) * 1000,
                    timestamp=now - 60,
                    sender_id="wxid_alice_001",
                    sender_name="Alice",
                    is_self=False,
                    kind=MessageKind.TEXT,
                    content="历史测试消息",
                )
            ]
            self._seq_counter += 1

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self._on_message = None

    def set_active_window_title(self, title: Optional[str]) -> None:
        self._active_window_title_override = title

    async def get_account_status(self) -> AccountStatus:
        return AccountStatus(
            platform="synthetic",
            online=True,
            wxid=self.my_wxid,
            display_name=self.display_name,
            aliases=self.aliases,
            capabilities={
                "read_history": True,
                "realtime_push": True,
                "send_text": True,
                "send_file": True,
                "window_title_check": True,
            },
        )

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        rows = self._sessions
        if keyword:
            kw = keyword.lower()
            rows = [r for r in rows if kw in r["username"].lower() or kw in r["displayName"].lower()]
        return rows[:limit]

    async def list_contacts(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
        rows = self._contacts
        if keyword:
            kw = keyword.lower()
            rows = [
                r for r in rows
                if kw in r["username"].lower() or kw in r["nickname"].lower() or kw in r["remark"].lower()
            ]
        return rows[:limit]

    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]:
        items = self._messages.get(session_id, [])
        return items[offset : offset + limit]

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
        return self._members.get(session_id, [])

    async def subscribe_events(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None:
        self._on_message = on_message

    async def inject_message(self, msg: NormalizedMessage) -> None:
        self._messages.setdefault(msg.session_id, []).append(msg)
        if self._on_message:
            await self._on_message(msg)

    async def verify_and_send_text(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        text: str,
    ) -> DriverSendOutcome:
        self.sent_calls.append(
            {
                "session_id": session_id,
                "search_target": search_target,
                "expected_window_title": expected_window_title,
                "text": text,
            }
        )
        if self.send_mode == "window_mismatch":
            return DriverSendOutcome(
                executed=False,
                retryable=False,
                error_code="WINDOW_TITLE_MISMATCH",
                error_message="Simulated window title mismatch before send",
            )
        if self._active_window_title_override is not None and expected_window_title:
            if self._active_window_title_override != expected_window_title:
                return DriverSendOutcome(
                    executed=False,
                    retryable=False,
                    error_code="WINDOW_TITLE_MISMATCH",
                    error_message=(
                        f"Window title {self._active_window_title_override!r} != {expected_window_title!r}"
                    ),
                )
        if self.send_mode == "driver_error":
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="DRIVER_UNAVAILABLE",
                error_message="Simulated driver pre-send error",
            )

        if self.send_mode == "echo" and self._on_message:
            self._seq_counter += 1
            now = int(time.time())
            chat_type = ChatType.GROUP if session_id.endswith("@chatroom") else ChatType.DM
            echo = NormalizedMessage(
                session_id=session_id,
                chat_type=chat_type,
                platform_message_id=f"9000000000000000{self._seq_counter}",
                local_id=self._seq_counter,
                sort_seq=now * 1000 + self._seq_counter,
                timestamp=now,
                sender_id=self.my_wxid,
                sender_name=self.display_name,
                is_self=True,
                kind=MessageKind.TEXT,
                content=text,
            )

            async def _emit() -> None:
                await asyncio.sleep(0.02)
                await self.inject_message(echo)

            asyncio.create_task(_emit())

        return DriverSendOutcome(executed=True)

    async def verify_and_send_file(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        file_path: str,
    ) -> DriverSendOutcome:
        p = Path(file_path)
        self.sent_calls.append(
            {
                "kind": "file",
                "session_id": session_id,
                "search_target": search_target,
                "expected_window_title": expected_window_title,
                "file_path": str(p),
                "filename": p.name,
            }
        )
        if self.send_mode == "window_mismatch":
            return DriverSendOutcome(
                executed=False,
                retryable=False,
                error_code="WINDOW_TITLE_MISMATCH",
                error_message="Simulated window title mismatch before file send",
            )
        if self._active_window_title_override is not None and expected_window_title:
            if self._active_window_title_override != expected_window_title:
                return DriverSendOutcome(
                    executed=False,
                    retryable=False,
                    error_code="WINDOW_TITLE_MISMATCH",
                    error_message=(
                        f"Window title {self._active_window_title_override!r} != {expected_window_title!r}"
                    ),
                )
        if self.send_mode == "driver_error":
            return DriverSendOutcome(
                executed=False,
                retryable=True,
                error_code="DRIVER_UNAVAILABLE",
                error_message="Simulated driver pre-send error",
            )

        if self.send_mode == "echo" and self._on_message:
            self._seq_counter += 1
            now = int(time.time())
            chat_type = ChatType.GROUP if session_id.endswith("@chatroom") else ChatType.DM
            is_img = p.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
            echo = NormalizedMessage(
                session_id=session_id,
                chat_type=chat_type,
                platform_message_id=f"9000000000000000{self._seq_counter}",
                local_id=self._seq_counter,
                sort_seq=now * 1000 + self._seq_counter,
                timestamp=now,
                sender_id=self.my_wxid,
                sender_name=self.display_name,
                is_self=True,
                kind=MessageKind.IMAGE if is_img else MessageKind.FILE,
                content="[图片]" if is_img else p.name,
            )

            async def _emit() -> None:
                await asyncio.sleep(0.02)
                await self.inject_message(echo)

            asyncio.create_task(_emit())

        return DriverSendOutcome(executed=True)
