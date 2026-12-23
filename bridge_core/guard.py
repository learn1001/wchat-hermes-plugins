"""Security guardrails: session allowlist, anti-cross-chat mapping, Kill Switch, file roots."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from bridge_core.models import SessionBinding


class GuardError(Exception):
    """Raised when a security or routing guardrail blocks an operation."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


class BridgeGuard:
    """Enforces session allowlists, unique routing bindings, Kill Switch, and file-path policies."""

    def __init__(
        self,
        sessions: list[SessionBinding],
        *,
        allow_file_roots: Optional[list[str]] = None,
        store: Optional[Any] = None,
    ) -> None:
        self._sessions: dict[str, SessionBinding] = {s.session_id: s for s in sessions}
        self._allow_file_roots = [Path(r).resolve() for r in (allow_file_roots or []) if r]
        self._store = store
        self._kill_switch_active = False
        self._kill_switch_reason = ""
        if self._store is not None:
            saved = self._store.get_state("kill_switch")
            if isinstance(saved, dict):
                self._kill_switch_active = bool(saved.get("active", False))
                self._kill_switch_reason = str(saved.get("reason") or "").strip()

    @property
    def kill_switch_active(self) -> bool:
        return self._kill_switch_active

    @property
    def kill_switch_reason(self) -> str:
        return self._kill_switch_reason

    def set_kill_switch(self, active: bool, reason: str = "") -> None:
        self._kill_switch_active = active
        self._kill_switch_reason = reason.strip()
        if self._store is not None:
            self._store.set_state("kill_switch", {"active": self._kill_switch_active, "reason": self._kill_switch_reason})

    def list_bindings(self) -> list[SessionBinding]:
        return list(self._sessions.values())

    def replace_bindings(self, sessions: list[SessionBinding]) -> None:
        """Atomically replace configured bindings (e.g. after resolving display names)."""
        self._sessions = {s.session_id: s for s in sessions}

    def get_binding(self, session_id: str) -> Optional[SessionBinding]:
        return self._sessions.get(session_id)

    def require_read(self, session_id: str) -> SessionBinding:
        binding = self._sessions.get(session_id)
        if not binding or not binding.allow_read:
            raise GuardError(403, "FORBIDDEN_SESSION", f"Session {session_id!r} is not allowlisted for reading")
        return binding

    def require_send(self, session_id: str) -> SessionBinding:
        if self._kill_switch_active:
            raise GuardError(
                503,
                "KILL_SWITCH_ACTIVE",
                f"Outbound sending is paused by kill switch: {self._kill_switch_reason or 'manual pause'}",
            )
        binding = self._sessions.get(session_id)
        if not binding or not binding.allow_send:
            raise GuardError(403, "FORBIDDEN_SESSION", f"Session {session_id!r} is not allowlisted for sending")
        return binding

    def validate_file_path(self, raw_path: str) -> Path:
        if not self._allow_file_roots:
            raise GuardError(403, "FILE_SEND_DISABLED", "File sending is disabled (allow_file_roots is empty)")
        candidate = Path(raw_path).resolve()
        in_allowed_root = False
        for root in self._allow_file_roots:
            try:
                candidate.relative_to(root)
                in_allowed_root = True
                break
            except ValueError:
                continue
        if not in_allowed_root:
            raise GuardError(403, "FORBIDDEN_FILE_PATH", f"File path {raw_path!r} is outside allow_file_roots")
        if not candidate.is_file():
            raise GuardError(400, "FILE_NOT_FOUND", f"File does not exist: {raw_path}")
        return candidate
