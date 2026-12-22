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
        self._replay_buffers: dict[WebSocket, list[BridgeEvent]] = {}
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def register(self, ws: WebSocket, after_seq: int = -1) -> None:
        """Accept WS and subscribe live events.

        - ``after_seq < 0``: live events only (no historical replay).
        - ``after_seq >= 0``: paginate all events with ``seq > after_seq`` while buffering live
          events concurrently, then flush buffered events deduplicated by ``seq`` so zero events
          are lost or duplicated across the replay boundary.
        """
        await ws.accept()
        async with self._get_lock():
            if after_seq < 0:
                self._clients.add(ws)
                return
            self._replay_buffers[ws] = []

        cursor = after_seq
        try:
            while True:
                batch = self._store.get_events_after(cursor, limit=200)
                if not batch:
                    break
                for evt in batch:
                    await ws.send_text(evt.model_dump_json())
                    cursor = evt.seq
                if len(batch) < 200:
                    break

            while True:
                async with self._get_lock():
                    buffered = self._replay_buffers.get(ws, [])
                    if not buffered:
                        self._replay_buffers.pop(ws, None)
                        self._clients.add(ws)
                        return
                    self._replay_buffers[ws] = []
                for evt in buffered:
                    if evt.seq > cursor:
                        await ws.send_text(evt.model_dump_json())
                        cursor = evt.seq
        except Exception:
            async with self._get_lock():
                self._replay_buffers.pop(ws, None)
                self._clients.discard(ws)
            raise

    async def unregister(self, ws: WebSocket) -> None:
        async with self._get_lock():
            self._replay_buffers.pop(ws, None)
            self._clients.discard(ws)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> BridgeEvent:
        evt = self._store.append_event(event_type, payload)
        raw = evt.model_dump_json()
        async with self._get_lock():
            for buf in self._replay_buffers.values():
                buf.append(evt)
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
