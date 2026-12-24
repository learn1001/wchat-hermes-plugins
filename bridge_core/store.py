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
                    seed_timestamp INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bridge_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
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
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(session_cursors)").fetchall()
            }
            if "seed_timestamp" not in cols:
                self._conn.execute(
                    "ALTER TABLE session_cursors ADD COLUMN seed_timestamp INTEGER NOT NULL DEFAULT 0"
                )
                self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_state(self, key: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM bridge_state WHERE key = ?",
                (key,),
            ).fetchone()
            return json.loads(row["value_json"]) if row else None

    def set_state(self, key: str, value: dict[str, Any]) -> None:
        now = int(time.time())
        payload = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO bridge_state (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                (key, payload, now),
            )
            self._conn.commit()

    def get_cursor(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id, last_server_id, last_sort_seq, last_timestamp, seed_timestamp, updated_at "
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
                "INSERT INTO session_cursors (session_id, last_server_id, last_sort_seq, last_timestamp, seed_timestamp, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (msg.session_id, msg.platform_message_id or "", msg.sort_seq, msg.timestamp, msg.timestamp, now),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_messages (dedup_key, session_id, seen_at) VALUES (?, ?, ?)",
                (dedup_key, msg.session_id, now),
            )
            self._conn.commit()
            return True

    def accept_inbound_message(self, msg: NormalizedMessage, *, out_of_order_window_seconds: int = 60) -> bool:
        """Check dedup & boundary cursor constraints and advance cursor if the message is new.

        - Primary dedup is ``seen_messages`` (server ID / fallback key), preventing restart replay
          while allowing multiple distinct messages within the same second and minor out-of-order delivery.
        - Messages strictly older than ``seed_timestamp`` (or older than the cursor minus the
          out-of-order jitter window) are rejected (except RECALL).
        """
        dedup_key = make_dedup_key(msg)
        now = int(time.time())
        has_real_svr = bool((msg.platform_message_id or "").strip() and (msg.platform_message_id or "").strip() != "0")
        with self._lock:
            seen = self._conn.execute(
                "SELECT 1 FROM seen_messages WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            if seen:
                return False

            cursor = self._conn.execute(
                "SELECT last_server_id, last_sort_seq, last_timestamp, seed_timestamp FROM session_cursors WHERE session_id = ?",
                (msg.session_id,),
            ).fetchone()
            if cursor and msg.kind != MessageKind.RECALL:
                c_ts = int(cursor["last_timestamp"] or 0)
                c_seq = int(cursor["last_sort_seq"] or 0)
                c_svr = str(cursor["last_server_id"] or "")
                seed_ts = int(cursor["seed_timestamp"] or 0)
                if has_real_svr and c_svr and msg.platform_message_id == c_svr:
                    return False
                if seed_ts > 0 and msg.timestamp < seed_ts:
                    return False
                if has_real_svr:
                    if c_ts > 0 and msg.timestamp < (c_ts - out_of_order_window_seconds):
                        return False
                else:
                    if msg.timestamp < c_ts:
                        return False
                    if msg.timestamp == c_ts and c_seq > 0 and msg.sort_seq <= c_seq:
                        return False

            self._conn.execute(
                "INSERT OR IGNORE INTO seen_messages (dedup_key, session_id, seen_at) VALUES (?, ?, ?)",
                (dedup_key, msg.session_id, now),
            )
            if cursor is None:
                self._conn.execute(
                    "INSERT INTO session_cursors (session_id, last_server_id, last_sort_seq, last_timestamp, seed_timestamp, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (msg.session_id, msg.platform_message_id or "", msg.sort_seq, msg.timestamp, 0, now),
                )
            else:
                prev_ts = int(cursor["last_timestamp"] or 0)
                prev_seq = int(cursor["last_sort_seq"] or 0)
                new_ts = max(prev_ts, msg.timestamp)
                new_seq = max(prev_seq, msg.sort_seq) if msg.timestamp >= prev_ts else prev_seq
                new_svr = (
                    (msg.platform_message_id or str(cursor["last_server_id"] or ""))
                    if msg.timestamp >= prev_ts
                    else str(cursor["last_server_id"] or "")
                )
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

    def create_delivery(self, record: DeliveryRecord) -> tuple[DeliveryRecord, bool]:
        """Insert a new delivery atomically; returns ``(record, created)``.

        On concurrent same-``idempotency_key`` insert, returns ``(existing, False)`` instead of raising.
        """
        with self._lock:
            try:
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
                return record, True
            except sqlite3.IntegrityError:
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE idempotency_key = ?",
                    (record.idempotency_key,),
                ).fetchone()
                if row is None:
                    raise
                return self._row_to_delivery(row), False

    def reset_failed_delivery(self, delivery_id: str) -> Optional[DeliveryRecord]:
        """Transition a pre-execution FAILED delivery back to PENDING so a transient retry can run."""
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                "UPDATE deliveries SET state = ?, error_code = NULL, error_message = NULL, created_at = ?, updated_at = ? "
                "WHERE delivery_id = ? AND state = ?",
                (DeliveryState.PENDING.value, now, now, delivery_id, DeliveryState.FAILED.value),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            return self._row_to_delivery(row) if row else None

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

    def match_awaiting_delivery(
        self,
        session_id: str,
        content_hash: str,
        *,
        msg_timestamp: Optional[int] = None,
        max_skew_seconds: int = 120,
    ) -> Optional[DeliveryRecord]:
        """Find the oldest SENDING or AWAITING_ACK delivery matching a self-message echo within time window."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM deliveries WHERE session_id = ? AND state IN (?, ?) AND content_hash = ? "
                "ORDER BY created_at ASC",
                (session_id, DeliveryState.SENDING.value, DeliveryState.AWAITING_ACK.value, content_hash),
            ).fetchall()
            for row in rows:
                created_at = int(row["created_at"])
                if msg_timestamp and msg_timestamp > 0:
                    if abs(msg_timestamp - created_at) > max_skew_seconds:
                        continue
                return self._row_to_delivery(row)
            return None

    def match_awaiting_file_delivery(
        self,
        session_id: str,
        msg_kind: MessageKind,
        *,
        msg_timestamp: Optional[int] = None,
        max_skew_seconds: int = 120,
    ) -> Optional[DeliveryRecord]:
        """Find the oldest SENDING or AWAITING_ACK file/image delivery matching a media self-echo."""
        if msg_kind not in {
            MessageKind.IMAGE,
            MessageKind.FILE,
            MessageKind.LINK,
            MessageKind.VIDEO,
            MessageKind.OTHER,
        }:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM deliveries WHERE session_id = ? AND kind = 'file' AND state IN (?, ?) "
                "ORDER BY created_at ASC",
                (session_id, DeliveryState.SENDING.value, DeliveryState.AWAITING_ACK.value),
            ).fetchall()
            for row in rows:
                created_at = int(row["created_at"])
                if msg_timestamp and msg_timestamp > 0:
                    if abs(msg_timestamp - created_at) > max_skew_seconds:
                        continue
                chash = str(row["content_hash"] or "")
                if chash == "media:image" and msg_kind != MessageKind.IMAGE:
                    continue
                return self._row_to_delivery(row)
            return None

    def get_max_event_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM event_log").fetchone()
            return int(row["max_seq"]) if row else 0

    def prune_old_records(
        self,
        *,
        seen_ttl_seconds: int = 7 * 86400,
        delivery_ttl_seconds: int = 30 * 86400,
        max_events: int = 10000,
    ) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute("DELETE FROM seen_messages WHERE seen_at < ?", (now - seen_ttl_seconds,))
            self._conn.execute(
                "DELETE FROM deliveries WHERE state IN (?, ?) AND updated_at < ?",
                (DeliveryState.CONFIRMED.value, DeliveryState.FAILED.value, now - delivery_ttl_seconds),
            )
            self._conn.execute(
                "DELETE FROM event_log WHERE seq NOT IN (SELECT seq FROM event_log ORDER BY seq DESC LIMIT ?)",
                (max_events,),
            )
            self._conn.commit()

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
