"""Hermes BasePlatformAdapter implementation for personal WeChat Bridge."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from typing import Any, Mapping, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType

from .bridge_client import BridgeClient
from .intent_gate import ContextEntry, GroupIntentGate
from .tools import register_tools

logger = logging.getLogger(__name__)

_PLATFORM_HINT = (
    "You are chatting in personal WeChat via Weixin Bridge. Keep replies concise, natural, and plain-text "
    "friendly (WeChat does not render Markdown headers or tables). In group chats, only reply directly to the "
    "question asked without repeating recent chat noise."
)


class WeixinBridgeAdapter(BasePlatformAdapter):
    """Bridges local Bridge Core HTTP/WS events and sends into Hermes Gateway."""

    def __init__(
        self,
        config: PlatformConfig,
        *,
        bridge_client: Optional[BridgeClient] = None,
        intent_gate: Optional[GroupIntentGate] = None,
    ) -> None:
        super().__init__(config, Platform("weixin_bridge"))
        extra = config.extra or {}
        self.bridge_url = (
            os.getenv("WEIXIN_BRIDGE_URL") or str(extra.get("bridge_url") or "http://127.0.0.1:18790")
        ).strip()
        self.bridge_token = (
            os.getenv("WEIXIN_BRIDGE_TOKEN") or str(extra.get("bridge_token") or "")
        ).strip()
        self.client = bridge_client or BridgeClient(base_url=self.bridge_url, token=self.bridge_token)
        self.intent_gate = intent_gate or GroupIntentGate()
        self._ws_task: Optional[asyncio.Task[None]] = None
        self._stopped = False
        self._last_seq = 0
        self._sessions_cache: dict[str, dict[str, Any]] = {}
        self._bot_names: list[str] = ["Hermes助手"]

    async def _refresh_metadata(self) -> None:
        account = await self.client.get_account()
        names = [account.get("display_name"), *(account.get("aliases") or [])]
        self._bot_names = [str(n).strip() for n in names if n and str(n).strip()] or ["Hermes助手"]

        sessions = await self.client.list_sessions(limit=200)
        self._sessions_cache = {str(s["session_id"]): s for s in sessions if s.get("session_id")}

        for sid, s in self._sessions_cache.items():
            if s.get("chat_type") == "group":
                try:
                    recent = await self.client.get_messages(sid, limit=10)
                    entries = [
                        ContextEntry(
                            sender=str(m.get("sender_name") or m.get("sender_id") or "成员"),
                            text=str(m.get("content") or ""),
                            timestamp=int(m.get("timestamp") or 0),
                        )
                        for m in recent
                    ]
                    self.intent_gate.seed_context(sid, entries)
                except Exception:
                    pass

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._stopped = False
        try:
            await self.client.health()
            await self._refresh_metadata()
        except Exception as exc:
            logger.warning("Failed to connect to Weixin Bridge Core at %s: %s", self.bridge_url, exc)
            self._mark_disconnected()
            return False

        if not is_reconnect:
            self._last_seq = 0
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.create_task(self._event_loop())
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        self._stopped = True
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        await self.intent_gate.aclose()
        await self.client.aclose()
        self._mark_disconnected()

    async def _event_loop(self) -> None:
        while not self._stopped:
            try:
                async for event in self.client.iter_events(after_seq=self._last_seq):
                    if self._stopped:
                        break
                    seq = event.get("seq")
                    if isinstance(seq, int) and seq > self._last_seq:
                        self._last_seq = seq
                    if event.get("event_type") == "new_message":
                        payload = event.get("payload") or {}
                        await self.process_bridge_message(payload)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._mark_disconnected()
                logger.warning("Bridge Core WS stream interrupted (%s); retrying in 2s", exc)
                await asyncio.sleep(2.0)
                if not self._stopped:
                    self._mark_connected()

    async def process_bridge_message(self, payload: dict[str, Any]) -> bool:
        """Process one NormalizedMessage dict; return True if forwarded to Hermes."""
        if payload.get("is_self"):
            return False

        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            return False
        if session_id not in self._sessions_cache:
            try:
                await self._refresh_metadata()
            except Exception:
                pass

        session_meta = self._sessions_cache.get(session_id, {})
        chat_type = str(payload.get("chat_type") or session_meta.get("chat_type") or ("group" if session_id.endswith("@chatroom") else "dm"))
        group_name = str(session_meta.get("display_name") or session_id)
        sender_id = str(payload.get("sender_id") or session_id)
        sender_name = str(payload.get("sender_name") or sender_id)
        text = str(payload.get("content") or "")
        ts = int(payload.get("timestamp") or 0)

        bot_names = list(dict.fromkeys([*self._bot_names, *(session_meta.get("group_aliases") or [])]))
        decision = await self.intent_gate.evaluate(
            session_id=session_id,
            chat_type=chat_type,
            group_name=group_name,
            sender_name=sender_name,
            text=text,
            timestamp=ts,
            bot_names=bot_names,
            structured_mentions=payload.get("mentions") or [],
            mention_me_hint=bool(payload.get("mention_me")),
            intent_gate_enabled=bool(session_meta.get("intent_gate_enabled", True)),
            noul_threshold=session_meta.get("intent_threshold"),
            confidence_min=session_meta.get("intent_confidence_min"),
        )
        if not decision.allow:
            logger.info("IntentGate dropped msg in %s (%s): %s", session_id, decision.route, decision.reason)
            return False

        msg_id = str(payload.get("platform_message_id") or "")
        source = self.build_source(
            chat_id=session_id,
            chat_name=group_name,
            chat_type=chat_type,
            user_id=sender_id,
            user_name=sender_name,
            message_id=msg_id or None,
        )
        event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            user_id=sender_id,
            user_name=sender_name,
            source=source,
            message_id=msg_id or None,
            reply_to_message_id=payload.get("reply_to_id"),
            channel_context=decision.channel_context,
            reply_expected=True,
            metadata={"intent_route": decision.route, "intent_reason": decision.reason},
        )
        await self.handle_message(event)
        return True

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> SendResult:
        digest = hashlib.sha256(f"{chat_id}|{reply_to or ''}|{content}".encode("utf-8")).hexdigest()[:24]
        turn_hint = str((metadata or {}).get("turn_id") or (metadata or {}).get("message_id") or "")
        idem_key = f"hb_{turn_hint}_{digest}" if turn_hint else f"hb_{digest}"

        rec = await self.client.send_text(
            chat_id,
            content,
            idempotency_key=idem_key,
            reply_to_id=reply_to,
            wait_ack=True,
        )
        state = rec.get("state")
        if state == "confirmed":
            return SendResult(
                success=True,
                message_id=rec.get("platform_message_id") or rec.get("delivery_id"),
                raw_response=rec,
            )
        if state == "unknown":
            # Critical safety rule: UNKNOWN means UI action may have succeeded; NEVER auto-retry.
            return SendResult(
                success=False,
                error=rec.get("error_message") or "delivery_unknown_not_retried",
                raw_response=rec,
                retryable=False,
                error_kind="unknown",
            )
        err_code = str(rec.get("error_code") or "")
        retryable = err_code in {"WECHATBRIDGE_UNREACHABLE"}
        return SendResult(
            success=False,
            error=rec.get("error_message") or err_code or "send_failed",
            raw_response=rec,
            retryable=retryable,
            error_kind="transient" if retryable else "forbidden",
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        if chat_id not in self._sessions_cache:
            try:
                await self._refresh_metadata()
            except Exception:
                pass
        meta = self._sessions_cache.get(chat_id)
        if meta:
            return {"name": meta.get("display_name") or chat_id, "type": meta.get("chat_type") or "dm"}
        return {"name": chat_id, "type": "group" if chat_id.endswith("@chatroom") else "dm"}


def check_requirements() -> bool:
    return bool(os.getenv("WEIXIN_BRIDGE_URL", "").strip())


def validate_config(config: Any) -> bool:
    extra = getattr(config, "extra", {}) or {}
    return bool(os.getenv("WEIXIN_BRIDGE_URL", "").strip() or str(extra.get("bridge_url") or "").strip())


def _env_enablement() -> Optional[dict[str, Any]]:
    url = os.getenv("WEIXIN_BRIDGE_URL", "").strip()
    if not url:
        return None
    seed: dict[str, Any] = {
        "bridge_url": url,
        "bridge_token": os.getenv("WEIXIN_BRIDGE_TOKEN", "").strip(),
    }
    home = os.getenv("WEIXIN_BRIDGE_HOME_CHANNEL", "").strip()
    if home:
        seed["home_channel"] = {"chat_id": home, "name": "Weixin Bridge Home"}
    return seed


async def _standalone_send(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[list[str]] = None,
    force_document: bool = False,
) -> dict[str, Any]:
    extra = getattr(pconfig, "extra", {}) or {}
    url = (os.getenv("WEIXIN_BRIDGE_URL") or str(extra.get("bridge_url") or "http://127.0.0.1:18790")).strip()
    token = (os.getenv("WEIXIN_BRIDGE_TOKEN") or str(extra.get("bridge_token") or "")).strip()
    client = BridgeClient(base_url=url, token=token)
    try:
        rec = await client.send_text(chat_id, message, wait_ack=True)
        if rec.get("state") == "confirmed":
            return {"success": True, "message_id": rec.get("platform_message_id") or rec.get("delivery_id")}
        return {"error": rec.get("error_message") or rec.get("state") or "send_failed"}
    finally:
        await client.aclose()


def register(ctx: Any) -> None:
    """Plugin entry point called by Hermes plugin loader."""
    ctx.register_platform(
        name="weixin_bridge",
        label="Weixin (Bridge)",
        adapter_factory=lambda cfg: WeixinBridgeAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        required_env=["WEIXIN_BRIDGE_URL"],
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="WEIXIN_BRIDGE_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="WEIXIN_BRIDGE_ALLOWED_USERS",
        allow_all_env="WEIXIN_BRIDGE_ALLOW_ALL_USERS",
        max_message_length=2000,
        pii_safe=True,
        emoji="💬",
        platform_hint=_PLATFORM_HINT,
    )
    register_tools(ctx)
