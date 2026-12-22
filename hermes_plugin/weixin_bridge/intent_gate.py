"""Group message intent gating: @-mention fast-pass + TypeSafe AI System One gate."""

from __future__ import annotations

import logging
import re
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from .config_scope import scoped_secret

logger = logging.getLogger(__name__)

_TYPESAFE_DEFAULT_URL = "https://api.typesafe.ai/v1/systemone"
_TYPESAFE_DEFAULT_MODEL = "jev-latest"
_NON_SUBSTANTIVE_RE = re.compile(r"^[\s\W_]+$|^\[(?:图片|语音|视频|动画表情|表情|位置|红包|转账|名片)\]$")


@dataclass
class IntentDecision:
    allow: bool
    route: str          # "dm" | "mention_fastpath" | "typesafe_approved" | "skipped_precheck" | "cooldown" | "rejected" | "error_fail_closed"
    reason: str
    channel_context: Optional[str] = None
    choice: Optional[str] = None
    confidence: Optional[float] = None
    noul: Optional[float] = None
    latency_ms: Optional[float] = None


@dataclass
class ContextEntry:
    sender: str
    text: str
    timestamp: int


def detect_mention(
    content: str,
    bot_names: list[str],
    structured_mentions: Optional[list[str]] = None,
) -> tuple[bool, bool]:
    """Return (mention_me, explicitly_mentions_others).

    Handles WeChat desktop @ tokens separated by space or Unicode thin space (\\u2005).
    """
    text = (content or "").strip()
    lowered_names = {n.strip().lower() for n in bot_names if n and n.strip()}

    if structured_mentions:
        for m in structured_mentions:
            if m.strip().lower() in lowered_names:
                return True, False

    for name in lowered_names:
        escaped = re.escape(name)
        pattern = re.compile(rf"(?:^|[\s\u2005])@{escaped}(?:[\u2005\s,，.。!！?？:：]|$)", re.IGNORECASE)
        if pattern.search(text) or text.lower().startswith(f"@{name}"):
            return True, False

    any_at = re.findall(r"@([^\s\u2005,，.。!！?？:：]{1,32})", text)
    if any_at:
        return False, True
    return False, False


class TypeSafeIntentClient:
    """Async client for TypeSafe AI System One (`POST /v1/systemone`)."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        endpoint: Optional[str] = None,
        model: str = _TYPESAFE_DEFAULT_MODEL,
        timeout_seconds: float = 2.5,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        trust_env: Optional[bool] = None,
    ) -> None:
        self.api_key = (
            api_key if api_key is not None else str(scoped_secret("TYPESAFE_API_KEY", "") or "")
        ).strip()
        self.endpoint = (
            endpoint if endpoint is not None else str(scoped_secret("TYPESAFE_API_URL", _TYPESAFE_DEFAULT_URL) or _TYPESAFE_DEFAULT_URL)
        ).strip()
        self.model = model
        self.timeout = httpx.Timeout(timeout_seconds, connect=min(1.0, timeout_seconds))
        resolved_trust_env = trust_env
        if resolved_trust_env is None:
            raw_te = str(scoped_secret("TYPESAFE_TRUST_ENV", "") or "").strip().lower()
            if raw_te in {"true", "1", "yes"}:
                resolved_trust_env = True
            elif raw_te in {"false", "0", "no"}:
                resolved_trust_env = False
        if resolved_trust_env is not None:
            self._client = httpx.AsyncClient(timeout=self.timeout, transport=transport, trust_env=resolved_trust_env)
        else:
            proxy_broken_reason: Optional[str] = None
            try:
                for scheme, purl in urllib.request.getproxies().items():
                    if scheme in {"http", "https", "all", "socks", "socks5"} and purl:
                        parsed_url = httpx.URL(purl)
                        if not parsed_url.host:
                            proxy_broken_reason = f"empty proxy host for {scheme}: {purl!r}"
                            break
            except Exception as exc:
                proxy_broken_reason = f"{type(exc).__name__}: {exc}"

            if proxy_broken_reason is not None:
                logger.warning("TypeSafe client detected invalid proxy (%s); falling back to trust_env=False", proxy_broken_reason)
                self._client = httpx.AsyncClient(timeout=self.timeout, transport=transport, trust_env=False)
            else:
                try:
                    self._client = httpx.AsyncClient(timeout=self.timeout, transport=transport, trust_env=True)
                except (ValueError, httpx.InvalidURL, RuntimeError, ImportError) as exc:
                    logger.warning("TypeSafe client failed to load proxy env (%s); falling back to trust_env=False", exc)
                    self._client = httpx.AsyncClient(timeout=self.timeout, transport=transport, trust_env=False)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def evaluate_group_message(
        self,
        *,
        bot_names: list[str],
        group_name: str,
        recent_messages: list[dict[str, str]],
        sender: str,
        text: str,
        explicitly_mentions_others: bool,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise RuntimeError("TYPESAFE_API_KEY is not configured")

        payload = {
            "model": self.model,
            "state": {
                "assistant": {
                    "names": bot_names,
                    "role": "群内技术与事务AI助手，没有被@时保持极度克制，仅在明确求助AI时才介入。",
                },
                "group": {
                    "name": group_name,
                    "recent_messages": recent_messages,
                },
                "current_message": {
                    "sender": sender,
                    "text": text,
                    "explicitly_mentions_others": explicitly_mentions_others,
                },
            },
            "questions": {
                "intent_action": {
                    "type": "choice",
                    "instructions": (
                        "判断当前群消息的真实对话对象与意图。没有@机器人时必须极度克制："
                        "只有当说话者明确在向AI助手提问、求助或紧接AI上一轮回复继续追问时才选 reply_required；"
                        "群友互相交流、泛泛询问群友或指向不明均不得选 reply_required。"
                    ),
                    "criteria": {
                        "reply_required": "明确向AI助手提问、点名AI助手名字求助、下达指令，或紧接AI上一轮回复继续追问",
                        "human_to_human": "群内人类成员之间的正常对话、讨论或泛泛询问群友",
                        "chitchat_or_ambiguous": "闲聊、感叹、表情、不明确指代谁的随口一问",
                        "ignore": "系统提示、刷屏、无意义字符或纯转发",
                    },
                },
                "should_reply": {
                    "type": "noul",
                    "instructions": (
                        f"说话者是否明确在向AI助手（{'/'.join(bot_names)}）提问、点名求助或紧接AI上一轮回复追问？"
                        "如果是群友间对话或泛泛提问则答否。"
                    ),
                },
            },
        }
        resp = await self._client.post(
            self.endpoint,
            json=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        resp.raise_for_status()
        return resp.json()


class GroupIntentGate:
    """Maintains per-group context ring buffer and enforces restrained triggering."""

    def __init__(
        self,
        *,
        typesafe_client: Optional[TypeSafeIntentClient] = None,
        context_window_size: int = 10,
        context_ttl_seconds: int = 600,
        non_mention_cooldown_seconds: float = 15.0,
        default_noul_threshold: float = 0.80,
        default_confidence_min: float = 0.80,
    ) -> None:
        self.client = typesafe_client or TypeSafeIntentClient()
        self.context_window_size = max(1, context_window_size)
        self.context_ttl_seconds = max(30, context_ttl_seconds)
        self.non_mention_cooldown_seconds = max(0.0, non_mention_cooldown_seconds)
        self.default_noul_threshold = default_noul_threshold
        self.default_confidence_min = default_confidence_min
        self._buffers: dict[str, deque[ContextEntry]] = {}
        self._last_non_mention_trigger: dict[str, float] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    def seed_context(self, session_id: str, entries: list[ContextEntry]) -> None:
        buf = self._buffers.setdefault(session_id, deque(maxlen=self.context_window_size))
        buf.clear()
        for entry in entries[-self.context_window_size :]:
            buf.append(entry)

    def _recent_context(self, session_id: str, now_ts: int) -> list[ContextEntry]:
        buf = self._buffers.get(session_id)
        if not buf:
            return []
        cutoff = now_ts - self.context_ttl_seconds
        return [e for e in buf if e.timestamp >= cutoff]

    def _format_channel_context(self, session_id: str, group_name: str, now_ts: int) -> Optional[str]:
        recent = self._recent_context(session_id, now_ts)
        if not recent:
            return None
        lines = [f"[近期群聊上下文 - {group_name}]"]
        for item in recent:
            lines.append(f"- {item.sender}: {item.text}")
        return "\n".join(lines)

    def record_message(self, session_id: str, sender: str, text: str, timestamp: int) -> None:
        buf = self._buffers.setdefault(session_id, deque(maxlen=self.context_window_size))
        buf.append(ContextEntry(sender=sender, text=text, timestamp=timestamp))

    async def evaluate(
        self,
        *,
        session_id: str,
        chat_type: str,
        group_name: str,
        sender_name: str,
        text: str,
        timestamp: int,
        bot_names: list[str],
        structured_mentions: Optional[list[str]] = None,
        mention_me_hint: bool = False,
        intent_gate_enabled: bool = True,
        noul_threshold: Optional[float] = None,
        confidence_min: Optional[float] = None,
    ) -> IntentDecision:
        """Evaluate whether an inbound message should trigger Hermes, then append to context."""
        prior_context_str = self._format_channel_context(session_id, group_name, timestamp)
        recent_for_api = [
            {"sender": e.sender, "text": e.text}
            for e in self._recent_context(session_id, timestamp)
        ]

        # Record unconditionally so future turns see complete group context.
        self.record_message(session_id, sender_name, text, timestamp)

        if chat_type != "group":
            return IntentDecision(allow=True, route="dm", reason="direct_message")

        if not intent_gate_enabled:
            return IntentDecision(
                allow=True,
                route="mention_fastpath",
                reason="intent_gate_disabled_for_session",
                channel_context=prior_context_str,
            )

        mention_me, mentions_others = detect_mention(text, bot_names, structured_mentions)
        if mention_me_hint or mention_me:
            return IntentDecision(
                allow=True,
                route="mention_fastpath",
                reason="explicit_at_bot",
                channel_context=prior_context_str,
            )

        stripped = (text or "").strip()
        if len(stripped) < 3 or _NON_SUBSTANTIVE_RE.match(stripped):
            return IntentDecision(allow=False, route="skipped_precheck", reason="non_substantive_message")

        if mentions_others:
            return IntentDecision(allow=False, route="skipped_precheck", reason="explicitly_mentions_other_member")

        now_mono = time.monotonic()
        last_ts = self._last_non_mention_trigger.get(session_id)
        if last_ts is not None and (now_mono - last_ts) < self.non_mention_cooldown_seconds:
            return IntentDecision(allow=False, route="cooldown", reason="non_mention_cooldown_active")

        t0 = time.monotonic()
        try:
            raw = await self.client.evaluate_group_message(
                bot_names=bot_names,
                group_name=group_name,
                recent_messages=recent_for_api,
                sender=sender_name,
                text=text,
                explicitly_mentions_others=mentions_others,
            )
            latency_ms = (time.monotonic() - t0) * 1000.0
            answers = raw.get("answers") or {}
            intent_ans = answers.get("intent_action") or {}
            reply_ans = answers.get("should_reply") or {}

            choice = intent_ans.get("choice")
            confidence = float(intent_ans.get("confidence", 0.0))
            noul = float(reply_ans.get("noul", 0.0))
        except Exception as exc:
            latency_ms = (time.monotonic() - t0) * 1000.0
            logger.warning("TypeSafe intent check failed (fail-closed): %s", exc)
            return IntentDecision(
                allow=False,
                route="error_fail_closed",
                reason=f"typesafe_error: {type(exc).__name__}",
                latency_ms=latency_ms,
            )

        req_noul = self.default_noul_threshold if noul_threshold is None else noul_threshold
        req_conf = self.default_confidence_min if confidence_min is None else confidence_min

        if choice == "reply_required" and confidence >= req_conf and noul >= req_noul:
            self._last_non_mention_trigger[session_id] = now_mono
            return IntentDecision(
                allow=True,
                route="typesafe_approved",
                reason="typesafe_high_confidence_reply_required",
                channel_context=prior_context_str,
                choice=choice,
                confidence=confidence,
                noul=noul,
                latency_ms=latency_ms,
            )

        return IntentDecision(
            allow=False,
            route="rejected",
            reason=f"restrained_drop(choice={choice}, conf={confidence:.2f}, noul={noul:.2f})",
            choice=choice,
            confidence=confidence,
            noul=noul,
            latency_ms=latency_ms,
        )
