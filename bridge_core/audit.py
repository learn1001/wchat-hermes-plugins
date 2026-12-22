"""Structured daily JSONL audit logging with secret redaction."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

_SECRET_PATTERN = re.compile(r"(apikey_[A-Za-z0-9_]+|Bearer\s+[A-Za-z0-9._-]+)", re.IGNORECASE)


def redact_text(value: str, max_len: int = 120) -> str:
    """Mask known token patterns and cap preview length for logs."""
    cleaned = _SECRET_PATTERN.sub("[REDACTED]", value or "")
    cleaned = cleaned.replace("\n", " ").strip()
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[:max_len]}…"


class AuditLogger:
    """Thread-safe daily JSONL writer for security and delivery events."""

    def __init__(self, log_dir: str | Path) -> None:
        self.log_dir = Path(log_dir)
        self._lock = threading.Lock()

    def log(
        self,
        event: str,
        *,
        session_id: Optional[str] = None,
        sender_id: Optional[str] = None,
        delivery_id: Optional[str] = None,
        decision: Optional[str] = None,
        reason: Optional[str] = None,
        latency_ms: Optional[float] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        entry: dict[str, Any] = {
            "ts": int(time.time()),
            "iso": now.isoformat(),
            "event": event,
        }
        if session_id is not None:
            entry["session_id"] = session_id
        if sender_id is not None:
            entry["sender_id"] = sender_id
        if delivery_id is not None:
            entry["delivery_id"] = delivery_id
        if decision is not None:
            entry["decision"] = decision
        if reason is not None:
            entry["reason"] = redact_text(str(reason), max_len=240)
        if latency_ms is not None:
            entry["latency_ms"] = round(latency_ms, 2)
        if extra:
            entry["extra"] = {
                k: redact_text(str(v), max_len=120) if isinstance(v, str) else v
                for k, v in extra.items()
            }

        line = json.dumps(entry, ensure_ascii=False)
        filename = self.log_dir / f"audit-{now.strftime('%Y-%m-%d')}.jsonl"
        with self._lock:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with filename.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
