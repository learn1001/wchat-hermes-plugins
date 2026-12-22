"""SQLite WAL persistence for cursors, dedup keys, delivery ledger, and event replay."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from bridge_core.models import (
    BridgeEvent,
    DeliveryRecord,
    DeliveryState,
    MessageKind,
    NormalizedMessage,
)


def make_dedup_key(msg: NormalizedMessage) -> str:
    """Build deterministic deduplication key matching WeFlow server/local id semantics."""
    svr = (msg.platform_message_id or "").strip()
    if svr and svr != "0":
        if msg.kind in {MessageKind.RECALL, MessageKind.SYSTEM}:
            return f"sys:{svr}:{msg.local_id or 0}:{msg.kind.value}"
        return f"svr:{svr}"
    return f"fallback:{msg.session_id}:{msg.local_id or 0}:{msg.timestamp}:{msg.kind.value}"


class BridgeStore:
    """Thread-safe SQLite store guarding against restart replay and duplicate deliveries."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS session_cursors (
                    session_id TEXT PRIMARY KEY,
                    last_server_id TEXT NOT NULL DEFAULT '',
                    last_sort_seq INTEGER NOT NULL DEFAULT 0,
                    last_timestamp INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_messages (
                    dedup_key TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    seen_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_session ON seen_messages(session_id, seen_at);

                CREATE TABLE IF NOT EXISTS deliveries (
                    delivery_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    session_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content_preview TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    platform_message_id TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_deliveries_state ON deliveries(session_id, state, updated_at);

                CREATE TABLE IF NOT EXISTS event_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    occurred_at INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_cursor(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id, last_server_id, last_sort_seq, last_timestamp, updated_at "
                "FROM session_cursors WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return dict(row) if row else None

    def seed_cursor_if_absent(self, msg: NormalizedMessage) -> bool:
        """Seed initial baseline cursor & seen entry without emitting an event."""
        dedup_key = make_dedup_key(msg)
        now = int(time.time())
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM session_cursors WHERE session_id = ?",
                (msg.session_id,),
            ).fetchone()
            if existing:
                return False
            self._conn.execute(
                "INSERT INTO session_cursors (session_id, last_server_id, last_sort_seq, last_timestamp, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (msg.session_id, msg.platform_message_id or "", msg.sort_seq, msg.timestamp, now),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_messages (dedup_key, session_id, seen_at) VALUES (?, ?, ?)",
                (dedup_key, msg.session_id, now),
            )
            self._conn.commit()
            return True

    def accept_inbound_message(self, msg: NormalizedMessage) -> bool:
        """Check cursor/dedup constraints and advance cursor if the message is genuinely new.

        Explicitly rejects boundary messages re-emitted after upstream restart when
        timestamp/sort_seq/server_id are not strictly newer than the persisted cursor.
        """
        dedup_key = make_dedup_key(msg)
        now = int(time.time())
        with self._lock:
            seen = self._conn.execute(
                "SELECT 1 FROM seen_messages WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            if seen:
                return False

            cursor = self._conn.execute(
                "SELECT last_server_id, last_sort_seq, last_timestamp FROM session_cursors WHERE session_id = ?",
                (msg.session_id,),
            ).fetchone()
            if cursor and msg.kind != MessageKind.RECALL:
                c_ts = int(cursor["last_timestamp"] or 0)
                c_seq = int(cursor["last_sort_seq"] or 0)
                c_svr = str(cursor["last_server_id"] or "")
                if msg.platform_message_id and c_svr and msg.platform_message_id == c_svr:
                    return False
                if msg.timestamp < c_ts:
                    return False
                if msg.timestamp == c_ts and c_seq > 0 and msg.sort_seq <= c_seq:
                    return False
                if msg.timestamp == c_ts and c_seq == 0 and c_svr:
                    return False

            self._conn.execute(
                "INSERT OR IGNORE INTO seen_messages (dedup_key, session_id, seen_at) VALUES (?, ?, ?)",
                (dedup_key, msg.session_id, now),
            )
            if cursor is None:
                self._conn.execute(
                    "INSERT INTO session_cursors (session_id, last_server_id, last_sort_seq, last_timestamp, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (msg.session_id, msg.platform_message_id or "", msg.sort_seq, msg.timestamp, now),
                )
            else:
                new_ts = max(int(cursor["last_timestamp"] or 0), msg.timestamp)
                new_seq = msg.sort_seq if msg.timestamp >= int(cursor["last_timestamp"] or 0) else int(cursor["last_sort_seq"] or 0)
                new_svr = msg.platform_message_id or str(cursor["last_server_id"] or "")
                self._conn.execute(
                    "UPDATE session_cursors SET last_server_id = ?, last_sort_seq = ?, last_timestamp = ?, updated_at = ? "
                    "WHERE session_id = ?",
                    (new_svr, new_seq, new_ts, now, msg.session_id),
                )
            self._conn.commit()
            return True

    def get_delivery(self, delivery_id: str) -> Optional[DeliveryRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            return self._row_to_delivery(row) if row else None

    def get_delivery_by_idempotency_key(self, key: str) -> Optional[DeliveryRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            return self._row_to_delivery(row) if row else None

    def create_delivery(self, record: DeliveryRecord) -> DeliveryRecord:
        with self._lock:
            self._conn.execute(
                "INSERT INTO deliveries ("
                "delivery_id, idempotency_key, session_id, kind, content_preview, content_hash, "
                "state, platform_message_id, error_code, error_message, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.delivery_id,
                    record.idempotency_key,
                    record.session_id,
                    record.kind,
                    record.content_preview,
                    record.content_hash,
                    record.state.value,
                    record.platform_message_id,
                    record.error_code,
                    record.error_message,
                    record.created_at,
                    record.updated_at,
                ),
            )
            self._conn.commit()
            return record

    def update_delivery(
        self,
        delivery_id: str,
        *,
        state: DeliveryState,
        platform_message_id: Optional[str] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> Optional[DeliveryRecord]:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "UPDATE deliveries SET state = ?, platform_message_id = COALESCE(?, platform_message_id), "
                "error_code = ?, error_message = ?, updated_at = ? WHERE delivery_id = ?",
                (state.value, platform_message_id, error_code, error_message, now, delivery_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            return self._row_to_delivery(row) if row else None

    def match_awaiting_delivery(self, session_id: str, content_hash: str) -> Optional[DeliveryRecord]:
        """Find the oldest AWAITING_ACK delivery matching a self-message echo."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE session_id = ? AND state = ? AND content_hash = ? "
                "ORDER BY created_at ASC LIMIT 1",
                (session_id, DeliveryState.AWAITING_ACK.value, content_hash),
            ).fetchone()
            return self._row_to_delivery(row) if row else None

    def append_event(self, event_type: str, payload: dict[str, Any], occurred_at: Optional[int] = None) -> BridgeEvent:
        ts = occurred_at or int(time.time())
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO event_log (event_type, occurred_at, payload_json) VALUES (?, ?, ?)",
                (event_type, ts, payload_json),
            )
            self._conn.commit()
            seq = int(cur.lastrowid)
        return BridgeEvent(seq=seq, event_type=event_type, occurred_at=ts, payload=payload)

    def get_events_after(self, after_seq: int, limit: int = 200) -> list[BridgeEvent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, event_type, occurred_at, payload_json FROM event_log "
                "WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (after_seq, limit),
            ).fetchall()
        return [
            BridgeEvent(
                seq=int(r["seq"]),
                event_type=r["event_type"],
                occurred_at=int(r["occurred_at"]),
                payload=json.loads(r["payload_json"]),
            )
            for r in rows
        ]

    @staticmethod
    def _row_to_delivery(row: sqlite3.Row) -> DeliveryRecord:
        return DeliveryRecord(
            delivery_id=row["delivery_id"],
            idempotency_key=row["idempotency_key"],
            session_id=row["session_id"],
            kind=row["kind"],
            content_preview=row["content_preview"],
            content_hash=row["content_hash"],
            state=DeliveryState(row["state"]),
            platform_message_id=row["platform_message_id"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )
