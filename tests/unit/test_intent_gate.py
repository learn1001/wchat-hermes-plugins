from __future__ import annotations

import json
import time

import httpx

from hermes_plugin.weixin_bridge.intent_gate import GroupIntentGate, TypeSafeIntentClient, detect_mention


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
    monkeypatch.setenv("http_proxy", "http://:1")
    monkeypatch.setenv("HTTP_PROXY", "http://:1")
    client = TypeSafeIntentClient(api_key="test_key")
    assert client._client.trust_env is False
    await client.aclose()

    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1:2")
    client2 = TypeSafeIntentClient(api_key="test_key")
    assert client2._client.trust_env is False
    await client2.aclose()

    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("TYPESAFE_TRUST_ENV", "false")
    client3 = TypeSafeIntentClient(api_key="test_key")
    assert client3._client.trust_env is False
    await client3.aclose()
