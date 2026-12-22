"""Event bus persisting BridgeEvents to SQLite and broadcasting to WebSocket clients."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import WebSocket

from bridge_core.models import BridgeEvent
from bridge_core.store import BridgeStore


class EventBus:
    """Persists monotonically sequenced events and fans them out to connected WS subscribers."""

    def __init__(self, store: BridgeStore) -> None:
        self._store = store
        self._clients: set[WebSocket] = set()
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def register(self, ws: WebSocket, after_seq: int = 0) -> None:
        await ws.accept()
        if after_seq >= 0:
            replay = self._store.get_events_after(after_seq)
            for evt in replay:
                await ws.send_text(evt.model_dump_json())
        async with self._get_lock():
            self._clients.add(ws)

    async def unregister(self, ws: WebSocket) -> None:
        async with self._get_lock():
            self._clients.discard(ws)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> BridgeEvent:
        evt = self._store.append_event(event_type, payload)
        raw = evt.model_dump_json()
        async with self._get_lock():
            clients = list(self._clients)
        stale: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_text(raw)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._get_lock():
                for ws in stale:
                    self._clients.discard(ws)
        return evt
