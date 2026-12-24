"""Hermes BasePlatformAdapter implementation for personal WeChat Bridge."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import mimetypes
from pathlib import Path
import re
import time
from urllib.parse import unquote, urlparse
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from typing import Any, Mapping, Optional

try:
    import httpx as _httpx_probe  # noqa: F401
    import websockets as _websockets_probe  # noqa: F401

    _DEPS_AVAILABLE = True
except ImportError:
    _DEPS_AVAILABLE = False

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType

from .bridge_client import BridgeClient
from .config_scope import (
    apply_bridge_yaml_config,
    bridge_config_connected,
    resolve_bridge_connection,
    seed_bridge_env_extra,
    setting_from_extra_or_env,
)
from .intent_gate import ContextEntry, GroupIntentGate, TypeSafeIntentClient
from .tools import register_tools

logger = logging.getLogger(__name__)

_PLATFORM_HINT = (
    "You are chatting in personal WeChat via Weixin Bridge. Keep replies concise, natural, and plain-text "
    "friendly (WeChat does not render Markdown headers or tables). In group chats, only reply directly to the "
    "question asked without repeating recent chat noise."
)


_MAX_MEDIA_BYTES = 25 * 1024 * 1024
_IMAGE_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}


def _resolve_local_media_path(raw: str) -> Optional[Path]:
    s = (raw or "").strip()
    if not s:
        return None
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        local_str = unquote(parsed.path or "")
        # On Windows file:///C:/foo -> /C:/foo; strip leading slash before drive letter
        if re.match(r"^/[A-Za-z]:[\\/]", local_str):
            local_str = local_str[1:]
        p = Path(local_str)
    elif s.lower().startswith(("http://", "https://")):
        return None
    else:
        p = Path(s).expanduser()
    try:
        return p.resolve()
    except OSError:
        return p


_ACCOUNT_SUFFIX_RE = re.compile(r"_[0-9a-f]{4}$")
_XML_APPMSG_TITLE_RE = re.compile(r"<appmsg\b[^>]*>.*?<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_XML_ANY_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)


def _extract_readable_text_from_xml(raw_xml: str) -> str:
    """Defense-in-depth extraction of human text (e.g. quoted reply <title>) from raw WeChat XML."""
    stripped = (raw_xml or "").lstrip()
    if not stripped.startswith("<"):
        return raw_xml
    try:
        root = ET.fromstring(stripped)
        title = (root.findtext(".//appmsg/title") or root.findtext(".//title") or "").strip()
        if title:
            return title
    except ET.ParseError:
        m = _XML_APPMSG_TITLE_RE.search(stripped) or _XML_ANY_TITLE_RE.search(stripped)
        if m:
            val = m.group(1)
            if val.startswith("<![CDATA[") and val.endswith("]]>"):
                val = val[9:-3]
            cleaned = html.unescape(val).strip()
            if cleaned:
                return cleaned
    return ""


def _wxid_matches(candidate: Any, my_wxid: str) -> bool:
    c = str(candidate or "").strip().lower()
    m = (my_wxid or "").strip().lower()
    if not c or not m:
        return False
    if c == m or c.startswith(f"{m}_") or m.startswith(f"{c}_"):
        return True
    return _ACCOUNT_SUFFIX_RE.sub("", c) == _ACCOUNT_SUFFIX_RE.sub("", m)


def _extract_self_group_names(members: list[dict[str, Any]], my_wxid: str) -> list[str]:
    """Derive this account's display/group nicknames inside a group from member metadata."""
    names: list[str] = []
    for member in members or []:
        if not isinstance(member, Mapping):
            continue
        is_self = bool(member.get("isSelf") is True or member.get("is_self") is True)
        id_match = any(
            _wxid_matches(member.get(k), my_wxid)
            for k in ("platformId", "wxid", "username", "userName", "id")
        )
        if not (is_self or id_match):
            continue
        for key in (
            "groupNickname",
            "group_nickname",
            "displayName",
            "display_name",
            "accountName",
            "account_name",
            "nickName",
            "nickname",
        ):
            val = str(member.get(key) or "").strip()
            if val:
                names.append(val)
    return list(dict.fromkeys(names))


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
        extra = getattr(config, "extra", None) or {}
        self._custom_client = bridge_client is not None
        self.bridge_url = setting_from_extra_or_env(extra, "bridge_url", "WEIXIN_BRIDGE_URL", "")
        self.bridge_token = setting_from_extra_or_env(extra, "bridge_token", "WEIXIN_BRIDGE_TOKEN", "")
        typesafe_api_key = setting_from_extra_or_env(extra, "typesafe_api_key", "TYPESAFE_API_KEY", "")
        typesafe_api_url = setting_from_extra_or_env(extra, "typesafe_api_url", "TYPESAFE_API_URL", "")

        self.client = bridge_client or BridgeClient(
            base_url=self.bridge_url or "http://127.0.0.1:18790",
            token=self.bridge_token,
        )
        if intent_gate is not None:
            self.intent_gate = intent_gate
        else:
            ts_client = TypeSafeIntentClient(
                api_key=typesafe_api_key,
                endpoint=typesafe_api_url or None,
            )
            self.intent_gate = GroupIntentGate(typesafe_client=ts_client)
        self._ws_task: Optional[asyncio.Task[None]] = None
        self._stopped = False
        self._last_seq = -1
        self._last_metadata_refresh_mono = 0.0
        self._sessions_cache: dict[str, dict[str, Any]] = {}
        self._bot_names: list[str] = ["Hermes助手"]
        self._account_wxid: str = ""
        self._group_bot_names: dict[str, list[str]] = {}
        self._seen_msg_keys_set: set[str] = set()
        self._seen_msg_keys_order: deque[str] = deque()
        self._last_intent_decision: Optional[Any] = None
        self._reconnect_base_delay_s = 1.0
        self._reconnect_max_delay_s = 5.0

    async def _refresh_metadata(self) -> None:
        account = await self.client.get_account()
        self._account_wxid = str(account.get("wxid") or "").strip()
        names = [account.get("display_name"), *(account.get("aliases") or [])]
        self._bot_names = [str(n).strip() for n in names if n and str(n).strip()] or ["Hermes助手"]

        sessions = await self.client.list_sessions(limit=200)
        self._sessions_cache = {str(s["session_id"]): s for s in sessions if s.get("session_id")}

        for sid, s in self._sessions_cache.items():
            if s.get("chat_type") == "group":
                try:
                    members = await self.client.get_group_members(sid)
                    resolved = _extract_self_group_names(members, self._account_wxid)
                    if resolved:
                        self._group_bot_names[sid] = resolved
                        logger.info("Weixin Bridge: resolved group nickname for %s (count=%d)", sid, len(resolved))
                        logger.debug("Weixin Bridge: group %s bot names=%s", sid, resolved)
                    else:
                        logger.warning("Weixin Bridge: could not resolve this account's group nickname for %s", sid)
                except Exception as exc:
                    logger.warning("Weixin Bridge: could not resolve this account's group nickname for %s (%s)", sid, exc)
                try:
                    recent = await self.client.get_messages(sid, limit=10)
                    bot_label = (self._group_bot_names.get(sid) or self._bot_names or ["Hermes助手"])[0]
                    entries = [
                        ContextEntry(
                            sender=bot_label if bool(m.get("is_self")) else str(m.get("sender_name") or m.get("sender_id") or "成员"),
                            text=str(m.get("content") or ""),
                            timestamp=int(m.get("timestamp") or 0),
                            is_assistant=bool(m.get("is_self")),
                        )
                        for m in recent
                    ]
                    self.intent_gate.seed_context(sid, entries)
                except Exception:
                    pass

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._stopped = False
        if not self._custom_client and not self.bridge_url:
            logger.error("Weixin Bridge: WEIXIN_BRIDGE_URL / extra.bridge_url is not configured")
            if hasattr(self, "_set_fatal_error"):
                self._set_fatal_error(
                    "config_missing",
                    "WEIXIN_BRIDGE_URL / extra.bridge_url is not configured",
                    retryable=False,
                )
            self._mark_disconnected()
            return False

        lock_acquired = False
        if not self._custom_client and hasattr(self, "_acquire_platform_lock"):
            lock_acquired = self._acquire_platform_lock(
                "weixin_bridge",
                self.bridge_url,
                f"Weixin Bridge at {self.bridge_url}",
            )
            if not lock_acquired:
                self._mark_disconnected()
                return False

        try:
            health = await self.client.health()
            await self._refresh_metadata()
            self._last_metadata_refresh_mono = time.monotonic()
        except Exception as exc:
            logger.warning("Failed to connect to Weixin Bridge Core at %s: %s", self.bridge_url, exc)
            if lock_acquired and hasattr(self, "_release_platform_lock"):
                self._release_platform_lock()
            self._mark_disconnected()
            return False

        if not is_reconnect:
            max_seq = health.get("max_event_seq") if isinstance(health, Mapping) else None
            self._last_seq = int(max_seq) if isinstance(max_seq, int) and max_seq >= 0 else -1
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.create_task(self._event_loop())
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        self._stopped = True
        if not self._custom_client and hasattr(self, "_release_platform_lock"):
            self._release_platform_lock()
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        await self.intent_gate.aclose()
        await self.client.aclose()
        self._mark_disconnected()

    def _remember_msg_key(self, session_id: str, platform_message_id: str) -> bool:
        """Return True if this (session_id, platform_message_id) has not been processed recently."""
        if not platform_message_id:
            return True
        key = f"{session_id}|{platform_message_id}"
        if key in self._seen_msg_keys_set:
            return False
        self._seen_msg_keys_set.add(key)
        self._seen_msg_keys_order.append(key)
        while len(self._seen_msg_keys_order) > 512:
            evicted = self._seen_msg_keys_order.popleft()
            self._seen_msg_keys_set.discard(evicted)
        return True

    async def _reconcile_seq_before_reconnect(self) -> None:
        """Adjust ``_last_seq`` if Bridge Core DB was reset while Hermes stayed running."""
        try:
            health = await self.client.health()
        except Exception:
            return
        max_seq = health.get("max_event_seq") if isinstance(health, Mapping) else None
        if not isinstance(max_seq, int) or max_seq < 0:
            return
        if self._last_seq < 0:
            self._last_seq = max_seq
        elif max_seq < self._last_seq:
            logger.info(
                "Bridge Core event sequence reset detected (local=%d > remote=%d); resuming from 0",
                self._last_seq,
                max_seq,
            )
            self._last_seq = 0

    async def _event_loop(self) -> None:
        backoff_s = self._reconnect_base_delay_s
        is_retry = False
        while not self._stopped:
            try:
                if is_retry:
                    await self._reconcile_seq_before_reconnect()

                def _on_ws_connected() -> None:
                    nonlocal backoff_s
                    backoff_s = self._reconnect_base_delay_s
                    if not self._stopped:
                        self._mark_connected()

                try:
                    stream = self.client.iter_events(after_seq=self._last_seq, on_connected=_on_ws_connected)
                except TypeError:
                    # Backwards compatibility for custom test doubles without on_connected kwarg
                    stream = self.client.iter_events(after_seq=self._last_seq)
                    _on_ws_connected()

                async for event in stream:
                    if self._stopped:
                        break
                    seq = event.get("seq")
                    if isinstance(seq, int):
                        if self._last_seq >= 0 and seq <= self._last_seq:
                            continue
                        self._last_seq = seq
                    if event.get("event_type") == "new_message":
                        payload = event.get("payload") or {}
                        try:
                            await self.process_bridge_message(payload)
                        except Exception as proc_exc:
                            logger.warning("Failed to process inbound Bridge message (seq=%s): %s", seq, proc_exc)
                    elif event.get("event_type") == "status_change":
                        payload = event.get("payload") or {}
                        if payload.get("online") is True:
                            logger.info("Bridge Core reported WeChat online (%s); refreshing group metadata", payload.get("state") or "ready")
                            try:
                                await self._refresh_metadata()
                                self._last_metadata_refresh_mono = time.monotonic()
                            except Exception as meta_exc:
                                logger.warning("Metadata refresh after WeChat online event failed: %s", meta_exc)
                # Stream closed cleanly by server (e.g. Bridge restart); reconnect with backoff.
                is_retry = True
                if not self._stopped:
                    self._mark_disconnected()
                    await asyncio.sleep(backoff_s)
                    backoff_s = min(self._reconnect_max_delay_s, backoff_s * 2.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                is_retry = True
                self._mark_disconnected()
                logger.warning("Bridge Core WS stream interrupted (%s); retrying in %.1fs", exc, backoff_s)
                await asyncio.sleep(backoff_s)
                backoff_s = min(self._reconnect_max_delay_s, backoff_s * 2.0)

    async def process_bridge_message(self, payload: dict[str, Any]) -> bool:
        """Process one NormalizedMessage dict; return True if forwarded to Hermes."""
        if payload.get("is_self"):
            sid = str(payload.get("session_id") or "").strip()
            text = str(payload.get("content") or "").strip()
            kind = str(payload.get("kind") or "text").strip().lower()
            if sid and text and kind not in {"system", "recall"}:
                bot_label = (self._group_bot_names.get(sid) or self._bot_names or ["Hermes助手"])[0]
                self.intent_gate.record_message(
                    sid,
                    bot_label,
                    text,
                    int(payload.get("timestamp") or time.time()),
                    is_assistant=True,
                )
            return False

        kind = str(payload.get("kind") or "text").strip().lower()
        if kind in {"system", "recall"}:
            return False

        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            return False
        msg_id = str(payload.get("platform_message_id") or "").strip()
        if not self._remember_msg_key(session_id, msg_id):
            logger.debug("Skipping duplicate Bridge message %s in %s", msg_id, session_id)
            return False
        if session_id not in self._sessions_cache:
            now_mono = time.monotonic()
            if (now_mono - self._last_metadata_refresh_mono) >= 30.0:
                self._last_metadata_refresh_mono = now_mono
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
        if text.lstrip().startswith("<"):
            extracted = _extract_readable_text_from_xml(text)
            if extracted:
                text = extracted
        if kind != "text" and (not text.strip() or text.lstrip().startswith("<")):
            placeholders = {
                "image": "[图片]",
                "voice": "[语音]",
                "video": "[视频]",
                "emoji": "[表情]",
                "file": "[文件]",
                "link": "[链接]",
                "reply": "[引用消息]",
            }
            text = placeholders.get(kind, f"[{kind}]")
        ts = int(payload.get("timestamp") or 0)

        bot_names = list(
            dict.fromkeys(
                [
                    *self._group_bot_names.get(session_id, []),
                    *self._bot_names,
                    *(session_meta.get("group_aliases") or []),
                ]
            )
        )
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
        self._last_intent_decision = decision
        if not decision.allow:
            logger.info("IntentGate dropped msg in %s (%s): %s", session_id, decision.route, decision.reason)
            return False

        logger.info("IntentGate allowed msg in %s (%s): %s", session_id, decision.route, decision.reason)
        channel_ctx = decision.channel_context or ""
        for att in payload.get("attachments") or []:
            if isinstance(att, Mapping) and att.get("type") == "quote":
                q_sender = str(att.get("sender") or "").strip()
                q_content = str(att.get("content") or "").strip()
                if q_content:
                    quote_line = f"[引用消息] {q_sender}: {q_content}" if q_sender else f"[引用消息] {q_content}"
                    channel_ctx = f"{channel_ctx}\n{quote_line}".strip() if channel_ctx else quote_line
                break
        source = self.build_source(
            chat_id=session_id,
            chat_name=group_name,
            chat_type=chat_type,
            user_id=sender_id,
            user_name=sender_name,
            message_id=msg_id or None,
        )
        # Keep MessageEvent.metadata empty ({}) to comply with Hermes native admission's closed metadata contract.
        event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            user_id=sender_id,
            user_name=sender_name,
            source=source,
            message_id=msg_id or None,
            reply_to_message_id=payload.get("reply_to_id"),
            channel_context=channel_ctx or None,
            reply_expected=True,
        )
        await self.handle_message(event)
        return True

    def _record_assistant_reply(self, chat_id: str, content: str) -> None:
        text = (content or "").strip()
        if not chat_id or not text:
            return
        bot_label = (self._group_bot_names.get(chat_id) or self._bot_names or ["Hermes助手"])[0]
        self.intent_gate.record_message(chat_id, bot_label, text, int(time.time()), is_assistant=True)

    async def _record_delivery_obligation(self, *args: Any, **kwargs: Any) -> Optional[str]:
        """Opt out of Hermes's at-least-once delivery ledger to enforce strict at-most-once UI sends.

        WeixinBridge delivers via desktop UI automation (Bridge Core already owns SQLite delivery
        tracking, idempotency keys, and serial locking). Hermes's durable delivery ledger retries
        non-confirmed sends after 30s/120s or on restart with a 'Recovered reply' banner, which
        causes duplicate WeChat messages whenever self-echo ACK lags behind UI paste+Enter.
        """
        return None

    def _send_retry_is_final(self, result: SendResult) -> bool:
        """Prevent BasePlatformAdapter._send_with_retry from retrying or plain-falling-back UNKNOWN/non-retryable failures."""
        return (not result.success) and (not result.retryable)

    async def _send_plain_fallback(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> SendResult:
        """Disable plain-text fallback re-send to guarantee zero duplicate UI deliveries."""
        return SendResult(
            success=False,
            error="plain_fallback_disabled_for_weixin_bridge",
            retryable=False,
            error_kind="unknown",
        )

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> SendResult:
        digest = hashlib.sha256(f"{chat_id}|{reply_to or ''}|{content}".encode("utf-8")).hexdigest()[:24]
        turn_hint = str((metadata or {}).get("turn_id") or (metadata or {}).get("message_id") or "").strip()
        nonce = turn_hint or uuid.uuid4().hex[:12]
        idem_key = f"hb_{nonce}_{digest}"

        try:
            rec = await self.client.send_text(
                chat_id,
                content,
                idempotency_key=idem_key,
                reply_to_id=reply_to,
                wait_ack=True,
            )
        except Exception as exc:
            # Only pre-connect errors are safe to retry; post-connect timeouts/read errors may
            # occur AFTER Bridge Core already pasted+sent the message via desktop UI automation.
            is_connect_err = False
            if _DEPS_AVAILABLE:
                is_connect_err = isinstance(exc, (_httpx_probe.ConnectError, _httpx_probe.ConnectTimeout))
            if is_connect_err:
                return SendResult(
                    success=False,
                    error=str(exc) or "bridge_connect_failed",
                    retryable=True,
                    error_kind="transient",
                )
            logger.warning(
                "Weixin Bridge send_text raised post-connect error for %s (%s); treating as UNKNOWN (no retry)",
                chat_id,
                exc,
            )
            return SendResult(
                success=False,
                error=str(exc) or "delivery_unknown_transport_error",
                retryable=False,
                error_kind="unknown",
            )

        state = rec.get("state")
        err_code = str(rec.get("error_code") or "")
        if state == "confirmed":
            self._record_assistant_reply(chat_id, content)
            return SendResult(
                success=True,
                message_id=rec.get("platform_message_id") or rec.get("delivery_id"),
                raw_response=rec,
            )
        if state in {"unknown", "awaiting_ack"}:
            # Critical safety rule: UNKNOWN / AWAITING_ACK means UI action already executed or may have
            # succeeded; NEVER auto-retry. When UI send executed (AWAITING_ACK or ACK_TIMEOUT), still
            # record the assistant's reply into intent_gate so immediate contextual follow-ups work.
            if state == "awaiting_ack" or err_code == "ACK_TIMEOUT":
                self._record_assistant_reply(chat_id, content)
            return SendResult(
                success=False,
                error=rec.get("error_message") or "delivery_unknown_not_retried",
                raw_response=rec,
                retryable=False,
                error_kind="unknown",
            )
        retryable = err_code in {
            "WECHATBRIDGE_UNREACHABLE",
            "WINDOWS_SENDER_UNREACHABLE",
            "LINUX_SENDER_UNREACHABLE",
        }
        return SendResult(
            success=False,
            error=rec.get("error_message") or err_code or "send_failed",
            raw_response=rec,
            retryable=retryable,
            error_kind="transient" if retryable else "forbidden",
        )

    async def _send_media_bytes(
        self,
        chat_id: str,
        *,
        data: bytes,
        filename: str,
        media_type: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> SendResult:
        if not data:
            return SendResult(success=False, error="empty_media_payload", retryable=False, error_kind="forbidden")
        if len(data) > _MAX_MEDIA_BYTES:
            return SendResult(
                success=False,
                error=f"media_too_large ({len(data)} bytes > {_MAX_MEDIA_BYTES} bytes)",
                retryable=False,
                error_kind="forbidden",
            )

        data_hash = hashlib.sha256(data).hexdigest()[:16]
        turn_hint = str((metadata or {}).get("turn_id") or (metadata or {}).get("message_id") or "").strip()
        nonce = turn_hint or uuid.uuid4().hex[:12]
        idem_key = f"hbf_{nonce}_{data_hash}"

        try:
            rec = await self.client.send_file(
                chat_id,
                content_bytes=data,
                filename=filename,
                media_type=media_type,
                idempotency_key=idem_key,
                wait_ack=True,
            )
        except Exception as exc:
            is_connect_err = False
            if _DEPS_AVAILABLE:
                is_connect_err = isinstance(exc, (_httpx_probe.ConnectError, _httpx_probe.ConnectTimeout))
            if is_connect_err:
                return SendResult(
                    success=False,
                    error=str(exc) or "bridge_connect_failed",
                    retryable=True,
                    error_kind="transient",
                )
            logger.warning(
                "Weixin Bridge send_file raised post-connect error for %s (%s); treating as UNKNOWN (no retry)",
                chat_id,
                exc,
            )
            return SendResult(
                success=False,
                error=str(exc) or "delivery_unknown_transport_error",
                retryable=False,
                error_kind="unknown",
            )

        state = rec.get("state")
        err_code = str(rec.get("error_code") or "")
        placeholder = "[图片]" if media_type == "image" else f"[文件] {filename}"
        if state == "confirmed":
            self._record_assistant_reply(chat_id, caption.strip() if caption and caption.strip() else placeholder)
            if caption and caption.strip():
                await self.send(chat_id, caption.strip(), reply_to=reply_to, metadata=metadata)
            return SendResult(
                success=True,
                message_id=rec.get("platform_message_id") or rec.get("delivery_id"),
                raw_response=rec,
            )
        if state in {"unknown", "awaiting_ack"}:
            if state == "awaiting_ack" or err_code == "ACK_TIMEOUT":
                self._record_assistant_reply(chat_id, caption.strip() if caption and caption.strip() else placeholder)
            return SendResult(
                success=False,
                error=rec.get("error_message") or "delivery_unknown_not_retried",
                raw_response=rec,
                retryable=False,
                error_kind="unknown",
            )
        retryable = err_code in {
            "WECHATBRIDGE_UNREACHABLE",
            "WINDOWS_SENDER_UNREACHABLE",
            "LINUX_SENDER_UNREACHABLE",
        }
        return SendResult(
            success=False,
            error=rec.get("error_message") or err_code or "send_file_failed",
            raw_response=rec,
            retryable=retryable,
            error_kind="transient" if retryable else "forbidden",
        )

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        _ = kwargs
        resolved = _resolve_local_media_path(image_path)
        if resolved is None or not resolved.is_file():
            return SendResult(
                success=False,
                error=f"image_file_not_found: {image_path}",
                retryable=False,
                error_kind="forbidden",
            )
        try:
            data = await asyncio.to_thread(resolved.read_bytes)
        except OSError as exc:
            return SendResult(success=False, error=f"image_read_failed: {exc}", retryable=False, error_kind="forbidden")
        return await self._send_media_bytes(
            chat_id,
            data=data,
            filename=resolved.name or "image.png",
            media_type="image",
            caption=caption,
            reply_to=reply_to,
            metadata=metadata,
        )

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        local = _resolve_local_media_path(image_url)
        if local is not None:
            return await self.send_image_file(
                chat_id,
                str(local),
                caption=caption,
                reply_to=reply_to,
                metadata=metadata,
            )

        if not _DEPS_AVAILABLE:
            return await super().send_image(chat_id, image_url, caption=caption, reply_to=reply_to, metadata=metadata)

        try:
            try:
                dl_client = _httpx_probe.AsyncClient(
                    timeout=_httpx_probe.Timeout(20.0, connect=5.0),
                    follow_redirects=True,
                    trust_env=True,
                )
            except Exception:
                dl_client = _httpx_probe.AsyncClient(
                    timeout=_httpx_probe.Timeout(20.0, connect=5.0),
                    follow_redirects=True,
                    trust_env=False,
                )
            async with dl_client:
                resp = await dl_client.get(image_url)
                resp.raise_for_status()
                data = resp.content
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        except Exception as exc:
            logger.warning("Weixin Bridge: failed to download image URL %s (%s); falling back to link", image_url, exc)
            return await super().send_image(chat_id, image_url, caption=caption, reply_to=reply_to, metadata=metadata)

        if not data or len(data) > _MAX_MEDIA_BYTES:
            return await super().send_image(chat_id, image_url, caption=caption, reply_to=reply_to, metadata=metadata)

        url_name = Path(unquote(urlparse(image_url).path or "")).name
        ext = Path(url_name).suffix.lower() if url_name else ""
        if not ext:
            ext = _IMAGE_MIME_TO_EXT.get(ctype) or mimetypes.guess_extension(ctype) or ".png"
        filename = url_name if (url_name and Path(url_name).suffix) else f"image{ext}"

        return await self._send_media_bytes(
            chat_id,
            data=data,
            filename=filename,
            media_type="image",
            caption=caption,
            reply_to=reply_to,
            metadata=metadata,
        )

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        _ = kwargs
        resolved = _resolve_local_media_path(file_path)
        if resolved is None or not resolved.is_file():
            return SendResult(
                success=False,
                error=f"document_not_found: {file_path}",
                retryable=False,
                error_kind="forbidden",
            )
        try:
            data = await asyncio.to_thread(resolved.read_bytes)
        except OSError as exc:
            return SendResult(success=False, error=f"document_read_failed: {exc}", retryable=False, error_kind="forbidden")
        return await self._send_media_bytes(
            chat_id,
            data=data,
            filename=(file_name or resolved.name or "attachment.bin"),
            media_type="file",
            caption=caption,
            reply_to=reply_to,
            metadata=metadata,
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
    """Passive dependency check (never triggers installation or env leaks)."""
    return _DEPS_AVAILABLE


def validate_config(config: Any) -> bool:
    extra = getattr(config, "extra", None) or {}
    return bool(setting_from_extra_or_env(extra, "bridge_url", "WEIXIN_BRIDGE_URL", ""))


def is_connected(config: Any) -> bool:
    """Whether Weixin Bridge has a configured bridge_url in the active profile."""
    return validate_config(config)


def _env_enablement() -> Optional[dict[str, Any]]:
    return seed_bridge_env_extra()


async def _standalone_send(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[list[str]] = None,
    force_document: bool = False,
) -> dict[str, Any]:
    _ = thread_id
    extra = getattr(pconfig, "extra", None) or {}
    url, token = resolve_bridge_connection(extra)
    if not url:
        return {"error": "WEIXIN_BRIDGE_URL is not configured"}
    client = BridgeClient(base_url=url, token=token)
    try:
        last_msg_id: Optional[str] = None
        for raw_path in media_files or []:
            resolved = _resolve_local_media_path(raw_path)
            if resolved is None or not resolved.is_file():
                return {"error": f"media file not found: {raw_path}"}
            data = await asyncio.to_thread(resolved.read_bytes)
            if len(data) > _MAX_MEDIA_BYTES:
                return {"error": f"media file exceeds 25 MB limit: {resolved.name}"}
            rec_f = await client.send_file(
                chat_id,
                content_bytes=data,
                filename=resolved.name,
                media_type="file" if force_document else "auto",
                wait_ack=True,
            )
            if rec_f.get("state") != "confirmed":
                return {"error": rec_f.get("error_message") or rec_f.get("state") or "send_file_failed"}
            last_msg_id = rec_f.get("platform_message_id") or rec_f.get("delivery_id")

        if (message or "").strip():
            rec = await client.send_text(chat_id, message, wait_ack=True)
            if rec.get("state") != "confirmed":
                return {"error": rec.get("error_message") or rec.get("state") or "send_failed"}
            last_msg_id = rec.get("platform_message_id") or rec.get("delivery_id")

        if last_msg_id is None:
            return {"error": "neither message nor media_files was provided"}
        return {"success": True, "message_id": last_msg_id}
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
        is_connected=is_connected,
        config_connected_fn=bridge_config_connected,
        required_env=["WEIXIN_BRIDGE_URL"],
        env_enablement_fn=_env_enablement,
        apply_yaml_config_fn=apply_bridge_yaml_config,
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
