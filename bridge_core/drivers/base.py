"""Unified PlatformDriver protocol implemented by macOS, Windows, Linux, and synthetic drivers."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional, Protocol

from bridge_core.models import AccountStatus, DriverSendOutcome, NormalizedMessage


class PlatformDriver(Protocol):
    name: str

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def get_account_status(self) -> AccountStatus: ...

    async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]: ...

    async def list_contacts(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]: ...

    async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[NormalizedMessage]: ...

    async def get_group_members(self, session_id: str) -> list[dict[str, Any]]: ...

    async def subscribe_events(self, on_message: Callable[[NormalizedMessage], Awaitable[None]]) -> None: ...

    async def verify_and_send_text(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        text: str,
    ) -> DriverSendOutcome: ...

    async def verify_and_send_file(
        self,
        session_id: str,
        search_target: str,
        expected_window_title: Optional[str],
        file_path: str,
    ) -> DriverSendOutcome: ...
