from __future__ import annotations

import asyncio
import time
from pathlib import Path

from bridge_core.audit import AuditLogger
from bridge_core.drivers.synthetic import SyntheticDriver
from bridge_core.event_bus import EventBus
from bridge_core.guard import BridgeGuard
from bridge_core.models import (
    ChatType,
    DeliveryState,
    DriverSendOutcome,
    NormalizedMessage,
    SendTextRequest,
    SessionBinding,
)
from bridge_core.send_queue import SerialSendQueue
from bridge_core.store import BridgeStore


def _setup_queue(tmp_path: Path, ack_timeout: float = 1.0):
    binding = SessionBinding(
        session_id="123@chatroom",
        chat_type=ChatType.GROUP,
        display_name="测试群",
        search_target="测试群",
        expected_window_title="测试群",
        allow_read=True,
        allow_send=True,
    )
    store = BridgeStore(tmp_path / "bridge.db")
    guard = BridgeGuard([binding])
    driver = SyntheticDriver(bindings=[binding])
    bus = EventBus(store)
    audit = AuditLogger(tmp_path / "audit")
    queue = SerialSendQueue(
        store=store,
        guard=guard,
        driver=driver,
        event_bus=bus,
        audit=audit,
        ack_timeout_seconds=ack_timeout,
        ui_send_cooldown_ms=10,
    )

    async def _on_msg(msg: NormalizedMessage) -> None:
        if msg.is_self:
            await queue.on_self_message_echo(msg)

    return store, guard, driver, queue, _on_msg


async def test_send_queue_echo_confirms_and_is_idempotent(tmp_path: Path) -> None:
    store, _guard, driver, queue, on_msg = _setup_queue(tmp_path, ack_timeout=1.5)
    await driver.subscribe_events(on_msg)

    req = SendTextRequest(session_id="123@chatroom", text="你好测试群", idempotency_key="idem_key_001")
    rec1 = await queue.submit_text(req, wait_ack=True, wait_timeout=3.0)
    assert rec1.state == DeliveryState.CONFIRMED
    assert rec1.platform_message_id is not None

    # Resubmitting same idempotency_key returns existing record without calling driver again
    rec2 = await queue.submit_text(req, wait_ack=True, wait_timeout=3.0)
    assert rec2.delivery_id == rec1.delivery_id
    assert len(driver.sent_calls) == 1

    await queue.shutdown()
    store.close()


async def test_send_queue_ack_timeout_becomes_unknown_and_never_retries(tmp_path: Path) -> None:
    store, _guard, driver, queue, on_msg = _setup_queue(tmp_path, ack_timeout=0.25)
    driver.send_mode = "drop_echo"
    await driver.subscribe_events(on_msg)

    req = SendTextRequest(session_id="123@chatroom", text="超时测试", idempotency_key="idem_key_timeout")
    rec = await queue.submit_text(req, wait_ack=True, wait_timeout=2.0)
    assert rec.state == DeliveryState.UNKNOWN
    assert rec.error_code == "ACK_TIMEOUT"
    assert len(driver.sent_calls) == 1

    # Re-submitting same idempotency_key MUST NOT trigger a second send
    rec_again = await queue.submit_text(req, wait_ack=True, wait_timeout=1.0)
    assert rec_again.state == DeliveryState.UNKNOWN
    assert len(driver.sent_calls) == 1

    await queue.shutdown()
    store.close()


async def test_send_queue_aborts_on_window_mismatch(tmp_path: Path) -> None:
    store, _guard, driver, queue, on_msg = _setup_queue(tmp_path, ack_timeout=1.0)
    driver.set_active_window_title("错误的群名")
    await driver.subscribe_events(on_msg)

    req = SendTextRequest(session_id="123@chatroom", text="不能发错群", idempotency_key="idem_key_mismatch")
    rec = await queue.submit_text(req, wait_ack=True, wait_timeout=1.0)
    assert rec.state == DeliveryState.FAILED
    assert rec.error_code == "WINDOW_TITLE_MISMATCH"

    # P0-5: Pre-execution FAILED delivery can be retried with the same idempotency_key once fixed
    driver.set_active_window_title("测试群")
    rec_retry = await queue.submit_text(req, wait_ack=True, wait_timeout=2.0)
    assert rec_retry.delivery_id == rec.delivery_id
    assert rec_retry.state == DeliveryState.CONFIRMED

    await queue.shutdown()
    store.close()


async def test_send_queue_uncertain_outcome_becomes_unknown_and_never_retries(tmp_path: Path) -> None:
    store, _guard, driver, queue, on_msg = _setup_queue(tmp_path, ack_timeout=1.0)
    await driver.subscribe_events(on_msg)

    calls = 0

    async def _uncertain_send(session_id, search_target, expected_window_title, text):
        nonlocal calls
        calls += 1
        return DriverSendOutcome(
            executed=False,
            uncertain=True,
            retryable=False,
            error_code="WECHATBRIDGE_TIMEOUT_UNKNOWN",
            error_message="read timeout after connect",
        )

    driver.verify_and_send_text = _uncertain_send  # type: ignore[method-assign]
    req = SendTextRequest(session_id="123@chatroom", text="超时不确定", idempotency_key="idem_uncertain")
    rec = await queue.submit_text(req, wait_ack=True, wait_timeout=2.0)
    assert rec.state == DeliveryState.UNKNOWN
    assert rec.error_code == "WECHATBRIDGE_TIMEOUT_UNKNOWN"
    assert calls == 1

    # Re-submitting same idempotency_key MUST NOT retry an UNKNOWN delivery
    rec2 = await queue.submit_text(req, wait_ack=True, wait_timeout=1.0)
    assert rec2.state == DeliveryState.UNKNOWN
    assert calls == 1

    await queue.shutdown()
    store.close()


async def test_send_queue_echo_during_sending_and_stale_echo_rejection(tmp_path: Path) -> None:
    store, _guard, driver, queue, on_msg = _setup_queue(tmp_path, ack_timeout=0.35)
    await driver.subscribe_events(on_msg)

    # P1-5: Echo arrives while verify_and_send_text is still executing (delivery state == SENDING)
    async def _send_with_inline_echo(session_id, search_target, expected_window_title, text):
        await on_msg(
            NormalizedMessage(
                session_id=session_id,
                chat_type=ChatType.GROUP,
                platform_message_id="svr_inline_1",
                sort_seq=int(time.time()) * 1000,
                timestamp=int(time.time()),
                sender_id=driver.my_wxid,
                is_self=True,
                content=text,
            )
        )
        return DriverSendOutcome(executed=True)

    driver.verify_and_send_text = _send_with_inline_echo  # type: ignore[method-assign]
    rec = await queue.submit_text(
        SendTextRequest(session_id="123@chatroom", text="早到回声", idempotency_key="idem_inline"),
        wait_ack=True,
        wait_timeout=2.0,
    )
    assert rec.state == DeliveryState.CONFIRMED
    assert rec.platform_message_id == "svr_inline_1"

    # P1-6: Stale echo (timestamp far in the past) must NOT falsely confirm a fresh delivery
    async def _send_with_stale_echo(session_id, search_target, expected_window_title, text):
        await on_msg(
            NormalizedMessage(
                session_id=session_id,
                chat_type=ChatType.GROUP,
                platform_message_id="svr_stale_1",
                sort_seq=1700000000000,
                timestamp=1700000000,
                sender_id=driver.my_wxid,
                is_self=True,
                content=text,
            )
        )
        return DriverSendOutcome(executed=True)

    driver.verify_and_send_text = _send_with_stale_echo  # type: ignore[method-assign]
    rec_stale = await queue.submit_text(
        SendTextRequest(session_id="123@chatroom", text="过期回声", idempotency_key="idem_stale"),
        wait_ack=True,
        wait_timeout=2.0,
    )
    assert rec_stale.state == DeliveryState.UNKNOWN

    await queue.shutdown()
    store.close()
