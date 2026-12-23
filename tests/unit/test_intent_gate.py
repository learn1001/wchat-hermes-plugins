from __future__ import annotations

import json
import time

import httpx

from hermes_plugin.weixin_bridge.intent_gate import (
    GroupIntentGate,
    TypeSafeIntentClient,
    detect_mention,
    resolve_system_proxy,
)


def _mock_transport(responder):
    return httpx.MockTransport(responder)


def test_detect_mention_variants() -> None:
    assert detect_mention("@Hermes助手 帮我看下日志", ["Hermes助手", "小赫"]) == (True, False)
    assert detect_mention("大家看下 @小赫\u2005怎么处理", ["Hermes助手", "小赫"]) == (True, False)
    assert detect_mention("@小赫赫 你好", ["Hermes助手", "小赫"]) == (False, True)
    assert detect_mention("@张三 你看下这个 PR", ["Hermes助手", "小赫"]) == (False, True)
    assert detect_mention("今天天气真不错", ["Hermes助手", "小赫"]) == (False, False)


async def test_intent_gate_mention_fastpath_bypasses_typesafe() -> None:
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    client = TypeSafeIntentClient(api_key="test_key", transport=_mock_transport(handler))
    gate = GroupIntentGate(typesafe_client=client)
    now = int(time.time())
    gate.record_message("g1@chatroom", "张三", "之前我在看CI", now - 5)

    decision = await gate.evaluate(
        session_id="g1@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="张三",
        text="@小赫\u2005总结一下刚才的话",
        timestamp=now,
        bot_names=["Hermes助手", "小赫"],
    )
    assert decision.allow is True
    assert decision.route == "mention_fastpath"
    assert called is False
    assert decision.channel_context is not None
    assert "之前我在看CI" in decision.channel_context
    await gate.aclose()


async def test_intent_gate_typesafe_restrained_approve_and_reject() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body["state"]["current_message"]["text"]
        if "机器人能再把刚才那个启动命令发一遍吗" in text:
            return httpx.Response(
                200,
                json={
                    "model": "jev-1.14.0",
                    "answers": {
                        "intent_action": {"type": "choice", "choice": "reply_required", "confidence": 0.96},
                        "should_reply": {"type": "noul", "noul": 0.71},
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "answers": {
                    "intent_action": {"type": "choice", "choice": "human_to_human", "confidence": 0.99},
                    "should_reply": {"type": "noul", "noul": 0.03},
                },
            },
        )

    client = TypeSafeIntentClient(api_key="test_key", transport=_mock_transport(handler))
    gate = GroupIntentGate(typesafe_client=client, non_mention_cooldown_seconds=15.0, default_noul_threshold=0.65)
    now = int(time.time())

    # 1. Ordinary chitchat -> rejected
    d1 = await gate.evaluate(
        session_id="g1@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="李四",
        text="中午楼下吃沙县吗？",
        timestamp=now,
        bot_names=["Hermes助手", "小赫"],
    )
    assert d1.allow is False
    assert d1.route == "rejected"

    # 2. Clear unmentioned ask AI -> approved
    d2 = await gate.evaluate(
        session_id="g1@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="张三",
        text="机器人能再把刚才那个启动命令发一遍吗？",
        timestamp=now + 1,
        bot_names=["Hermes助手", "小赫"],
    )
    assert d2.allow is True
    assert d2.route == "typesafe_approved"
    assert d2.noul == 0.71
    assert d2.channel_context is not None and "中午楼下吃沙县吗" in d2.channel_context

    # 3. Immediate follow-up within cooldown -> suppressed
    d3 = await gate.evaluate(
        session_id="g1@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="张三",
        text="机器人还有别的办法吗？",
        timestamp=now + 2,
        bot_names=["Hermes助手", "小赫"],
    )
    assert d3.allow is False
    assert d3.route == "cooldown"
    await gate.aclose()


async def test_intent_gate_fail_closed_on_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    client = TypeSafeIntentClient(api_key="test_key", transport=_mock_transport(handler))
    gate = GroupIntentGate(typesafe_client=client)
    decision = await gate.evaluate(
        session_id="g1@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="张三",
        text="有人知道怎么修复这个吗？",
        timestamp=int(time.time()),
        bot_names=["Hermes助手"],
    )
    assert decision.allow is False
    assert decision.route == "error_fail_closed"
    await gate.aclose()


async def test_typesafe_client_survives_broken_proxy_env(monkeypatch) -> None:
    for var in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)

    # 1. OS system proxy is used directly even when env has broken ':1' or OS has a broken scheme alongside valid https
    monkeypatch.setenv("http_proxy", "http://:1")
    monkeypatch.setenv("HTTP_PROXY", "http://:1")
    monkeypatch.setattr(
        "hermes_plugin.weixin_bridge.intent_gate._os_system_proxies",
        lambda: {"https": "http://:1", "http": "http://127.0.0.1:7897"},
    )
    proxy_url, skipped = resolve_system_proxy("https://api.typesafe.ai/v1/systemone")
    assert proxy_url == "http://127.0.0.1:7897"
    assert any(":1" in s for s in skipped)

    client = TypeSafeIntentClient(api_key="test_key")
    assert client.proxy_url == "http://127.0.0.1:7897"
    assert client._client.trust_env is False
    await client.aclose()

    # 2. When both OS system proxy and env proxy are broken, cleanly falls back to direct (proxy_url=None)
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1:2")
    monkeypatch.setattr(
        "hermes_plugin.weixin_bridge.intent_gate._os_system_proxies",
        lambda: {"https": "http://:1"},
    )
    client2 = TypeSafeIntentClient(api_key="test_key")
    assert client2.proxy_url is None
    assert client2._client.trust_env is False
    await client2.aclose()

    # 3. TYPESAFE_TRUST_ENV=false disables proxy resolution explicitly
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("TYPESAFE_TRUST_ENV", "false")
    monkeypatch.setattr(
        "hermes_plugin.weixin_bridge.intent_gate._os_system_proxies",
        lambda: {"https": "http://127.0.0.1:7897"},
    )
    client3 = TypeSafeIntentClient(api_key="test_key")
    assert client3.proxy_url is None
    assert client3._client.trust_env is False
    await client3.aclose()


async def test_intent_gate_assistant_context_role_short_followup_and_http_451() -> None:
    seen_payloads: list[dict] = []
    mode = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        if mode["status"] == 451:
            return httpx.Response(451, text="Unavailable For Legal Reasons")
        return httpx.Response(
            200,
            json={
                "answers": {
                    "intent_action": {"choice": "reply_required", "confidence": 0.94},
                    "should_reply": {"noul": 0.71},
                }
            },
        )

    client = TypeSafeIntentClient(api_key="test_key", transport=_mock_transport(handler))
    gate = GroupIntentGate(typesafe_client=client, non_mention_cooldown_seconds=0.0)
    now = int(time.time())

    # 2-char chatter when bot did NOT just speak -> dropped by precheck without calling TypeSafe
    d_chatter = await gate.evaluate(
        session_id="g2@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="Alice",
        text="好的",
        timestamp=now,
        bot_names=["Tim"],
    )
    assert d_chatter.allow is False
    assert d_chatter.route == "skipped_precheck"
    assert len(seen_payloads) == 0

    # Record bot reply (consecutive duplicate within 30s deduplicated)
    gate.record_message("g2@chatroom", "Tim", "需要我展开第一步吗？", now + 1, is_assistant=True)
    gate.record_message("g2@chatroom", "Tim", "需要我展开第一步吗？", now + 2, is_assistant=True)

    # 2-char contextual follow-up immediately after bot spoke -> reaches TypeSafe with role='assistant' & default 0.65 threshold
    d_follow = await gate.evaluate(
        session_id="g2@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="Alice",
        text="展开",
        timestamp=now + 5,
        bot_names=["Tim"],
    )
    assert d_follow.allow is True
    assert d_follow.route == "typesafe_approved"
    recent = seen_payloads[-1]["state"]["group"]["recent_messages"]
    assert sum(1 for m in recent if m["role"] == "assistant") == 1
    assert recent[-1] == {"role": "assistant", "sender": "Tim", "text": "需要我展开第一步吗？"}

    # HTTP 451 surfaces explicit reason 'typesafe_http_451'
    mode["status"] = 451
    d_451 = await gate.evaluate(
        session_id="g2@chatroom",
        chat_type="group",
        group_name="测试群",
        sender_name="Alice",
        text="再帮我查一下这个报错",
        timestamp=now + 10,
        bot_names=["Tim"],
    )
    assert d_451.allow is False
    assert d_451.route == "error_fail_closed"
    assert d_451.reason == "typesafe_http_451"
    await gate.aclose()


async def test_intent_gate_surfaces_turn_continuation_signals_for_topic_switch() -> None:
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "intent_action": {"choice": "reply_required", "confidence": 0.99},
                    "should_reply": {"noul": 0.96},
                }
            },
        )

    client = TypeSafeIntentClient(api_key="test_key", transport=_mock_transport(handler))
    gate = GroupIntentGate(typesafe_client=client, non_mention_cooldown_seconds=0.0)
    now = int(time.time())

    # Turn 1: Alice @Tim asks for an image -> mention fastpath
    d1 = await gate.evaluate(
        session_id="g3@chatroom",
        chat_type="group",
        group_name="机器人测试",
        sender_name="Alice",
        text="@Tim 给我出个美女图",
        timestamp=now,
        bot_names=["Tim", "Hermes助手"],
    )
    assert d1.allow is True
    assert d1.route == "mention_fastpath"

    # Bot replies refusing image generation
    gate.record_message(
        "g3@chatroom",
        "Tim",
        "我不能生成图片，但可以帮你写一段美女主题的绘图提示词。",
        now + 2,
        is_assistant=True,
    )

    # Turn 2: Same user immediately switches request without @Tim
    d2 = await gate.evaluate(
        session_id="g3@chatroom",
        chat_type="group",
        group_name="机器人测试",
        sender_name="Alice",
        text="那告诉我上海明天的天气",
        timestamp=now + 6,
        bot_names=["Tim", "Hermes助手"],
    )
    assert d2.allow is True
    assert d2.route == "typesafe_approved"
    cur = seen_payloads[-1]["state"]["current_message"]
    assert cur["immediately_after_assistant_reply"] is True
    assert cur["same_sender_as_last_user_addressed_to_assistant"] is True

    # Another user speaking right after assistant reply gets same_sender=False
    gate.record_message("g3@chatroom", "Tim", "上海明天多云 18-24°C", now + 9, is_assistant=True)
    await gate.evaluate(
        session_id="g3@chatroom",
        chat_type="group",
        group_name="机器人测试",
        sender_name="Bob",
        text="那帮我查一下北京明天天气呢",
        timestamp=now + 12,
        bot_names=["Tim", "Hermes助手"],
    )
    cur_bob = seen_payloads[-1]["state"]["current_message"]
    assert cur_bob["immediately_after_assistant_reply"] is True
    assert cur_bob["same_sender_as_last_user_addressed_to_assistant"] is False
    await gate.aclose()
