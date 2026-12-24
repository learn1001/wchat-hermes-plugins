"""Global serial send queue and self-echo confirmation state machine."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import time
import uuid
from typing import Literal, Optional

from bridge_core.audit import AuditLogger, redact_text
from bridge_core.drivers.base import PlatformDriver
from bridge_core.event_bus import EventBus
from bridge_core.guard import BridgeGuard
from bridge_core.models import (
    DeliveryRecord,
    DeliveryState,
    MessageKind,
    NormalizedMessage,
    SendFileRequest,
    SendTextRequest,
)
from bridge_core.store import BridgeStore

_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"})


def normalize_content_hash(text: str) -> str:
    normalized = " ".join((text or "").strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def infer_media_kind(file_path: Path, media_type: str = "auto") -> Literal["image", "file"]:
    mt = (media_type or "auto").strip().lower()
    if mt == "image":
        return "image"
    if mt == "file":
        return "file"
    return "image" if file_path.suffix.lower() in _IMAGE_EXTENSIONS else "file"


class SerialSendQueue:
    """Single-flight outbound sender with echo-based ACK and strict no-retry on UNKNOWN."""

    def __init__(
        self,
        *,
        store: BridgeStore,
        guard: BridgeGuard,
        driver: PlatformDriver,
        event_bus: EventBus,
        audit: AuditLogger,
        ack_timeout_seconds: float = 15.0,
        ui_send_cooldown_ms: int = 400,
    ) -> None:
        self._store = store
        self._guard = guard
        self._driver = driver
        self._event_bus = event_bus
        self._audit = audit
        self._ack_timeout_seconds = max(0.2, ack_timeout_seconds)
        self._cooldown_seconds = max(0.0, ui_send_cooldown_ms / 1000.0)
        self._send_lock: asyncio.Lock | None = None
        self._ack_waiters: dict[str, asyncio.Future[DeliveryRecord]] = {}
        self._timeout_tasks: dict[str, asyncio.Task[None]] = {}

    def _get_send_lock(self) -> asyncio.Lock:
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        return self._send_lock

    async def submit_text(
        self,
        req: SendTextRequest,
        *,
        wait_ack: bool = True,
        wait_timeout: Optional[float] = None,
    ) -> DeliveryRecord:
        existing = self._store.get_delivery_by_idempotency_key(req.idempotency_key)
        if existing:
            if existing.state != DeliveryState.FAILED:
                self._audit.log(
                    "send_idempotent_hit",
                    session_id=req.session_id,
                    delivery_id=existing.delivery_id,
                    decision=existing.state.value,
                )
                return existing
            # Pre-execution FAILED (executed=False): allow transient retry with same idempotency key.
            binding = self._guard.require_send(req.session_id)
            requeued = self._store.reset_failed_delivery(existing.delivery_id)
            if requeued is None:
                return self._store.get_delivery(existing.delivery_id) or existing
            record = requeued
            delivery_id = record.delivery_id
        else:
            binding = self._guard.require_send(req.session_id)
            now = int(time.time())
            delivery_id = f"dlv_{uuid.uuid4().hex[:16]}"
            content_hash = normalize_content_hash(req.text)
            record = DeliveryRecord(
                delivery_id=delivery_id,
                idempotency_key=req.idempotency_key,
                session_id=req.session_id,
                kind="text",
                content_preview=redact_text(req.text, max_len=64),
                content_hash=content_hash,
                state=DeliveryState.PENDING,
                created_at=now,
                updated_at=now,
            )
            record, created = self._store.create_delivery(record)
            if not created:
                self._audit.log(
                    "send_idempotent_hit",
                    session_id=req.session_id,
                    delivery_id=record.delivery_id,
                    decision=record.state.value,
                )
                return record
            delivery_id = record.delivery_id

        self._audit.log(
            "send_requested",
            session_id=req.session_id,
            delivery_id=delivery_id,
            decision="pending",
            extra={"caller": req.caller, "preview": record.content_preview},
        )

        loop = asyncio.get_running_loop()
        ack_future: asyncio.Future[DeliveryRecord] = loop.create_future()
        self._ack_waiters[delivery_id] = ack_future

        await self._execute_serialized(delivery_id, binding.session_id, binding.search_target, binding.resolved_window_title(), req.text)

        latest = self._store.get_delivery(delivery_id) or record
        if not wait_ack or latest.state in {DeliveryState.CONFIRMED, DeliveryState.FAILED, DeliveryState.UNKNOWN}:
            self._ack_waiters.pop(delivery_id, None)
            return latest

        effective_wait_timeout = (
            max(self._ack_timeout_seconds + 5.0, 20.0)
            if wait_timeout is None
            else max(0.1, wait_timeout)
        )
        try:
            return await asyncio.wait_for(asyncio.shield(ack_future), timeout=effective_wait_timeout)
        except asyncio.TimeoutError:
            return self._store.get_delivery(delivery_id) or latest

    async def submit_file(
        self,
        req: SendFileRequest,
        *,
        resolved_path: Path,
        cleanup_after_send: bool = False,
        wait_ack: bool = True,
        wait_timeout: Optional[float] = None,
    ) -> DeliveryRecord:
        media_kind = infer_media_kind(resolved_path, req.media_type)
        existing = self._store.get_delivery_by_idempotency_key(req.idempotency_key)
        if existing:
            if existing.state != DeliveryState.FAILED:
                if cleanup_after_send:
                    try:
                        resolved_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                self._audit.log(
                    "send_idempotent_hit",
                    session_id=req.session_id,
                    delivery_id=existing.delivery_id,
                    decision=existing.state.value,
                )
                return existing
            binding = self._guard.require_send(req.session_id)
            requeued = self._store.reset_failed_delivery(existing.delivery_id)
            if requeued is None:
                if cleanup_after_send:
                    try:
                        resolved_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return self._store.get_delivery(existing.delivery_id) or existing
            record = requeued
            delivery_id = record.delivery_id
        else:
            binding = self._guard.require_send(req.session_id)
            now = int(time.time())
            delivery_id = f"dlv_{uuid.uuid4().hex[:16]}"
            record = DeliveryRecord(
                delivery_id=delivery_id,
                idempotency_key=req.idempotency_key,
                session_id=req.session_id,
                kind="file",
                content_preview=redact_text(f"[{media_kind}] {resolved_path.name}", max_len=64),
                content_hash=f"media:{media_kind}",
                state=DeliveryState.PENDING,
                created_at=now,
                updated_at=now,
            )
            record, created = self._store.create_delivery(record)
            if not created:
                if cleanup_after_send:
                    try:
                        resolved_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                self._audit.log(
                    "send_idempotent_hit",
                    session_id=req.session_id,
                    delivery_id=record.delivery_id,
                    decision=record.state.value,
                )
                return record
            delivery_id = record.delivery_id

        self._audit.log(
            "send_file_requested",
            session_id=req.session_id,
            delivery_id=delivery_id,
            decision="pending",
            extra={"caller": req.caller, "media_kind": media_kind, "preview": record.content_preview},
        )

        loop = asyncio.get_running_loop()
        ack_future: asyncio.Future[DeliveryRecord] = loop.create_future()
        self._ack_waiters[delivery_id] = ack_future

        await self._execute_serialized_file(
            delivery_id,
            binding.session_id,
            binding.search_target,
            binding.resolved_window_title(),
            resolved_path,
            cleanup_after_send=cleanup_after_send,
        )

        latest = self._store.get_delivery(delivery_id) or record
        if not wait_ack or latest.state in {DeliveryState.CONFIRMED, DeliveryState.FAILED, DeliveryState.UNKNOWN}:
            self._ack_waiters.pop(delivery_id, None)
            return latest

        effective_wait_timeout = (
            max(self._ack_timeout_seconds + 5.0, 20.0)
            if wait_timeout is None
            else max(0.1, wait_timeout)
        )
        try:
            return await asyncio.wait_for(asyncio.shield(ack_future), timeout=effective_wait_timeout)
        except asyncio.TimeoutError:
            return self._store.get_delivery(delivery_id) or latest

    async def _execute_serialized_file(
        self,
        delivery_id: str,
        session_id: str,
        search_target: str,
        expected_window_title: str,
        file_path: Path,
        *,
        cleanup_after_send: bool = False,
    ) -> None:
        try:
            async with self._get_send_lock():
                if self._guard.kill_switch_active:
                    await self._finalize(
                        delivery_id,
                        state=DeliveryState.FAILED,
                        error_code="KILL_SWITCH_ACTIVE",
                        error_message=self._guard.kill_switch_reason or "Kill switch active",
                    )
                    return

                send_file_fn = getattr(self._driver, "verify_and_send_file", None)
                if not callable(send_file_fn):
                    await self._finalize(
                        delivery_id,
                        state=DeliveryState.FAILED,
                        error_code="FILE_SEND_UNSUPPORTED",
                        error_message=f"Driver {getattr(self._driver, 'name', 'unknown')} does not support file sending",
                    )
                    return

                self._store.update_delivery(delivery_id, state=DeliveryState.SENDING)
                t0 = time.monotonic()
                try:
                    outcome = await send_file_fn(
                        session_id=session_id,
                        search_target=search_target,
                        expected_window_title=expected_window_title,
                        file_path=str(file_path),
                    )
                except Exception as exc:
                    self._audit.log(
                        "send_result",
                        session_id=session_id,
                        delivery_id=delivery_id,
                        decision="unknown",
                        reason=f"Driver exception during file send: {exc}",
                        latency_ms=(time.monotonic() - t0) * 1000,
                    )
                    await self._finalize(
                        delivery_id,
                        state=DeliveryState.UNKNOWN,
                        error_code="DRIVER_EXCEPTION",
                        error_message=str(exc),
                    )
                    return

                if outcome.uncertain:
                    self._audit.log(
                        "send_result",
                        session_id=session_id,
                        delivery_id=delivery_id,
                        decision="unknown",
                        reason=outcome.error_message or outcome.error_code or "Uncertain file send outcome; retry suppressed",
                        latency_ms=(time.monotonic() - t0) * 1000,
                    )
                    await self._finalize(
                        delivery_id,
                        state=DeliveryState.UNKNOWN,
                        error_code=outcome.error_code or "SEND_OUTCOME_UNKNOWN",
                        error_message=outcome.error_message or "File send outcome uncertain; retry suppressed",
                    )
                    return

                if not outcome.executed:
                    await self._finalize(
                        delivery_id,
                        state=DeliveryState.FAILED,
                        error_code=outcome.error_code or "SEND_ABORTED",
                        error_message=outcome.error_message or "Driver aborted file send before execution",
                    )
                    return

                current = self._store.get_delivery(delivery_id)
                if current and current.state == DeliveryState.CONFIRMED:
                    if self._cooldown_seconds > 0:
                        await asyncio.sleep(self._cooldown_seconds)
                    return

                updated = self._store.update_delivery(delivery_id, state=DeliveryState.AWAITING_ACK)
                if updated:
                    await self._event_bus.publish("delivery_update", updated.model_dump(mode="json"))

                task = asyncio.create_task(self._watch_ack_timeout(delivery_id, session_id))
                self._timeout_tasks[delivery_id] = task

                if self._cooldown_seconds > 0:
                    await asyncio.sleep(self._cooldown_seconds)
        finally:
            if cleanup_after_send:
                try:
                    file_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _execute_serialized(
        self,
        delivery_id: str,
        session_id: str,
        search_target: str,
        expected_window_title: str,
        text: str,
    ) -> None:
        async with self._get_send_lock():
            if self._guard.kill_switch_active:
                await self._finalize(
                    delivery_id,
                    state=DeliveryState.FAILED,
                    error_code="KILL_SWITCH_ACTIVE",
                    error_message=self._guard.kill_switch_reason or "Kill switch active",
                )
                return

            self._store.update_delivery(delivery_id, state=DeliveryState.SENDING)
            t0 = time.monotonic()
            try:
                outcome = await self._driver.verify_and_send_text(
                    session_id=session_id,
                    search_target=search_target,
                    expected_window_title=expected_window_title,
                    text=text,
                )
            except Exception as exc:
                self._audit.log(
                    "send_result",
                    session_id=session_id,
                    delivery_id=delivery_id,
                    decision="unknown",
                    reason=f"Driver exception during send: {exc}",
                    latency_ms=(time.monotonic() - t0) * 1000,
                )
                await self._finalize(
                    delivery_id,
                    state=DeliveryState.UNKNOWN,
                    error_code="DRIVER_EXCEPTION",
                    error_message=str(exc),
                )
                return

            if outcome.uncertain:
                self._audit.log(
                    "send_result",
                    session_id=session_id,
                    delivery_id=delivery_id,
                    decision="unknown",
                    reason=outcome.error_message or outcome.error_code or "Uncertain send outcome; retry suppressed",
                    latency_ms=(time.monotonic() - t0) * 1000,
                )
                await self._finalize(
                    delivery_id,
                    state=DeliveryState.UNKNOWN,
                    error_code=outcome.error_code or "SEND_OUTCOME_UNKNOWN",
                    error_message=outcome.error_message or "Send outcome uncertain; retry suppressed",
                )
                return

            if not outcome.executed:
                await self._finalize(
                    delivery_id,
                    state=DeliveryState.FAILED,
                    error_code=outcome.error_code or "SEND_ABORTED",
                    error_message=outcome.error_message or "Driver aborted send before execution",
                )
                return

            # Guard against echo race: read-side self echo may already have confirmed during SENDING.
            current = self._store.get_delivery(delivery_id)
            if current and current.state == DeliveryState.CONFIRMED:
                if self._cooldown_seconds > 0:
                    await asyncio.sleep(self._cooldown_seconds)
                return

            # Driver executed UI/API send; wait for read-side self-message echo to confirm.
            updated = self._store.update_delivery(delivery_id, state=DeliveryState.AWAITING_ACK)
            if updated:
                await self._event_bus.publish("delivery_update", updated.model_dump(mode="json"))

            # Start ACK deadline watcher in background so lock can release after cooldown.
            task = asyncio.create_task(self._watch_ack_timeout(delivery_id, session_id))
            self._timeout_tasks[delivery_id] = task

            if self._cooldown_seconds > 0:
                await asyncio.sleep(self._cooldown_seconds)

    async def _watch_ack_timeout(self, delivery_id: str, session_id: str) -> None:
        try:
            await asyncio.sleep(self._ack_timeout_seconds)
            current = self._store.get_delivery(delivery_id)
            if current and current.state == DeliveryState.AWAITING_ACK:
                self._audit.log(
                    "send_result",
                    session_id=session_id,
                    delivery_id=delivery_id,
                    decision="unknown",
                    reason="ACK timeout elapsed without read-side self echo; will not retry",
                )
                await self._finalize(
                    delivery_id,
                    state=DeliveryState.UNKNOWN,
                    error_code="ACK_TIMEOUT",
                    error_message="Did not observe self-message echo within ACK timeout; retry suppressed",
                )
        except asyncio.CancelledError:
            return
        finally:
            self._timeout_tasks.pop(delivery_id, None)

    async def on_self_message_echo(self, msg: NormalizedMessage) -> Optional[DeliveryRecord]:
        """Advance matching SENDING/AWAITING_ACK delivery to CONFIRMED when read-side sees our own message."""
        if not msg.is_self:
            return None
        matched: Optional[DeliveryRecord] = None
        if msg.kind in {
            MessageKind.IMAGE,
            MessageKind.FILE,
            MessageKind.LINK,
            MessageKind.VIDEO,
            MessageKind.OTHER,
        }:
            matched = self._store.match_awaiting_file_delivery(
                msg.session_id,
                msg.kind,
                msg_timestamp=msg.timestamp,
            )
        if matched is None:
            content_hash = normalize_content_hash(msg.content)
            matched = self._store.match_awaiting_delivery(
                msg.session_id,
                content_hash,
                msg_timestamp=msg.timestamp,
            )
        if not matched:
            return None

        task = self._timeout_tasks.pop(matched.delivery_id, None)
        if task and not task.done():
            task.cancel()

        self._audit.log(
            "send_result",
            session_id=msg.session_id,
            delivery_id=matched.delivery_id,
            decision="confirmed",
            extra={"platform_message_id": msg.platform_message_id},
        )
        return await self._finalize(
            matched.delivery_id,
            state=DeliveryState.CONFIRMED,
            platform_message_id=msg.platform_message_id,
        )

    async def _finalize(
        self,
        delivery_id: str,
        *,
        state: DeliveryState,
        platform_message_id: Optional[str] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> Optional[DeliveryRecord]:
        updated = self._store.update_delivery(
            delivery_id,
            state=state,
            platform_message_id=platform_message_id,
            error_code=error_code,
            error_message=error_message,
        )
        if updated:
            await self._event_bus.publish("delivery_update", updated.model_dump(mode="json"))
            fut = self._ack_waiters.pop(delivery_id, None)
            if fut and not fut.done():
                fut.set_result(updated)
        return updated

    async def shutdown(self) -> None:
        for task in list(self._timeout_tasks.values()):
            task.cancel()
        self._timeout_tasks.clear()
        for fut in list(self._ack_waiters.values()):
            if not fut.done():
                fut.cancel()
        self._ack_waiters.clear()
