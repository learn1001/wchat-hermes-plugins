from __future__ import annotations

import json
import sys
import time
import types
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

import httpx


def _install_hermes_stubs() -> None:
    """Provide minimal Hermes gateway stubs so plugin tests run independently of Python 3.14 runtime."""
    if "gateway" in sys.modules:
        return

    gateway_mod = types.ModuleType("gateway")
    config_mod = types.ModuleType("gateway.config")
    platforms_mod = types.ModuleType("gateway.platforms")
    base_mod = types.ModuleType("gateway.platforms.base")
    event_mod = types.ModuleType("gateway.platforms.event")

    class Platform(str):
        pass

    @dataclass
    class PlatformConfig:
        enabled: bool = True
        extra: dict[str, Any] = field(default_factory=dict)

    @dataclass
    class SendResult:
        success: bool
        message_id: Optional[str] = None
        error: Optional[str] = None
        raw_response: Any = None
        retryable: bool = False
        retry_after: Optional[float] = None
        error_kind: Optional[str] = None

    class BasePlatformAdapter:
        def __init__(self, config: PlatformConfig, platform: Platform) -> None:
            self.config = config
            self.platform = platform
            self.connected = False
            self.handled_events: list[Any] = []

        def _mark_connected(self) -> None:
            self.connected = True

        def _mark_disconnected(self) -> None:
            self.connected = False

        def build_source(self, **kwargs: Any) -> dict[str, Any]:
            return {"platform": str(self.platform), **kwargs}

        async def handle_message(self, event: Any) -> None:
            self.handled_events.append(event)

    class MessageType(Enum):
        TEXT = "text"

    @dataclass
    class MessageEvent:
        text: str
        message_type: MessageType = MessageType.TEXT
        user_id: Optional[str] = None
        user_name: Optional[str] = None
        source: Any = None
        message_id: Optional[str] = None
        reply_to_message_id: Optional[str] = None
        channel_context: Optional[str] = None
        reply_expected: Optional[bool] = None
        metadata: dict[str, Any] = field(default_factory=dict)

    config_mod.Platform = Platform
    config_mod.PlatformConfig = PlatformConfig
    base_mod.BasePlatformAdapter = BasePlatformAdapter
    base_mod.SendResult = SendResult
    event_mod.MessageEvent = MessageEvent
    event_mod.MessageType = MessageType

    sys.modules["gateway"] = gateway_mod
    sys.modules["gateway.config"] = config_mod
    sys.modules["gateway.platforms"] = platforms_mod
    sys.modules["gateway.platforms.base"] = base_mod
    sys.modules["gateway.platforms.event"] = event_mod


_install_hermes_stubs()

from gateway.config import PlatformConfig  # noqa: E402
from hermes_plugin.weixin_bridge import register  # noqa: E402
from hermes_plugin.weixin_bridge.adapter import WeixinBridgeAdapter  # noqa: E402
from hermes_plugin.weixin_bridge.bridge_client import BridgeClient  # noqa: E402
from hermes_plugin.weixin_bridge.intent_gate import GroupIntentGate, TypeSafeIntentClient  # noqa: E402


class _FakePluginContext:
    def __init__(self) -> None:
        self.platforms: list[dict[str, Any]] = []
        self.tools: list[dict[str, Any]] = []

    def register_platform(self, **kwargs: Any) -> None:
        self.platforms.append(kwargs)

    def register_tool(self, **kwargs: Any) -> None:
        self.tools.append(kwargs)


def test_register_platform_and_scoped_readonly_tools(monkeypatch) -> None:
    monkeypatch.delenv("WEIXIN_BRIDGE_URL", raising=False)
    ctx = _FakePluginContext()
    register(ctx)
    assert len(ctx.platforms) == 1
    p = ctx.platforms[0]
    assert p["name"] == "weixin_bridge"  # Distinct from official iLink "weixin"
    assert p["check_fn"]() is True
    assert p["is_connected"](PlatformConfig()) is False
    assert p["is_connected"](PlatformConfig(extra={"bridge_url": "http://127.0.0.1:18790"})) is True
    assert p["apply_yaml_config_fn"](
        {}, {"bridge_url": "http://127.0.0.1:18799", "bridge_token": "tok"}
    ) == {"bridge_url": "http://127.0.0.1:18799", "bridge_token": "tok"}

    tool_names = {t["name"] for t in ctx.tools}
    assert tool_names == {
        "weixin_bridge_list_sessions",
        "weixin_bridge_get_messages",
        "weixin_bridge_get_group_members",
    }
    for t in ctx.tools:
        assert t["toolset"] == "weixin_bridge"
        assert t["default_platforms"] == ("weixin_bridge",)
        assert t["is_async"] is True


async def test_unconfigured_plugin_fails_closed(monkeypatch) -> None:
    monkeypatch.delenv("WEIXIN_BRIDGE_URL", raising=False)
    monkeypatch.delenv("WEIXIN_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    ctx = _FakePluginContext()
    register(ctx)

    adapter = WeixinBridgeAdapter(PlatformConfig())
    assert adapter.bridge_url == ""
    assert await adapter.connect() is False

    list_tool = next(t for t in ctx.tools if t["name"] == "weixin_bridge_list_sessions")
    res = json.loads(await list_tool["handler"]({}))
    assert "error" in res
    await adapter.disconnect()


async def test_adapter_inbound_gate_and_unknown_send_not_retried() -> None:
    def bridge_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"display_name": "Hermes助手", "aliases": ["小赫"]})
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "sessions": [
                        {
                            "session_id": "123@chatroom",
                            "chat_type": "group",
                            "display_name": "研发群",
                            "intent_gate_enabled": True,
                            "intent_threshold": 0.65,
                            "intent_confidence_min": 0.80,
                            "group_aliases": ["小赫"],
                        }
                    ]
                },
            )
        if request.url.path == "/v1/sessions/123@chatroom/messages":
            return httpx.Response(200, json={"messages": []})
        if request.url.path == "/v1/messages/send-text":
            body = json.loads(request.content.decode("utf-8"))
            if "超时" in body["text"]:
                return httpx.Response(
                    200,
                    json={"delivery_id": "dlv_1", "state": "unknown", "error_message": "ACK timeout"},
                )
            if "Windows断开" in body["text"]:
                return httpx.Response(
                    200,
                    json={
                        "delivery_id": "dlv_w",
                        "state": "failed",
                        "error_code": "WINDOWS_SENDER_UNREACHABLE",
                        "error_message": "sender offline",
                    },
                )
            return httpx.Response(
                200,
                json={"delivery_id": "dlv_2", "state": "confirmed", "platform_message_id": "svr_777"},
            )
        return httpx.Response(404)

    def typesafe_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body["state"]["current_message"]["text"]
        if "闲聊" in text:
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "intent_action": {"choice": "human_to_human", "confidence": 0.99},
                        "should_reply": {"noul": 0.02},
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "answers": {
                    "intent_action": {"choice": "reply_required", "confidence": 0.95},
                    "should_reply": {"noul": 0.72},
                }
            },
        )

    b_client = BridgeClient(base_url="http://bridge.local", transport=httpx.MockTransport(bridge_handler))
    ts_client = TypeSafeIntentClient(api_key="test_key", transport=httpx.MockTransport(typesafe_handler))
    gate = GroupIntentGate(typesafe_client=ts_client, non_mention_cooldown_seconds=0.0)
    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=b_client, intent_gate=gate)
    await adapter._refresh_metadata()

    now = int(time.time())
    # Self echo ignored
    assert await adapter.process_bridge_message({"session_id": "123@chatroom", "is_self": True, "content": "hi"}) is False
    # Chitchat dropped by TypeSafe gate
    assert (
        await adapter.process_bridge_message(
            {"session_id": "123@chatroom", "sender_id": "wxid_a", "sender_name": "张三", "content": "纯闲聊哈", "timestamp": now}
        )
        is False
    )
    # Explicit @bot passes directly with prior chitchat in channel_context
    assert (
        await adapter.process_bridge_message(
            {
                "session_id": "123@chatroom",
                "sender_id": "wxid_a",
                "sender_name": "张三",
                "content": "@小赫 帮我查一下",
                "timestamp": now + 1,
                "platform_message_id": "svr_100",
            }
        )
        is True
    )
    assert len(adapter.handled_events) == 1
    assert "纯闲聊哈" in (adapter.handled_events[0].channel_context or "")
    assert adapter.handled_events[0].reply_expected is True

    # UNKNOWN state must force retryable=False
    res_unknown = await adapter.send("123@chatroom", "测试超时")
    assert res_unknown.success is False
    assert res_unknown.retryable is False
    assert res_unknown.error_kind == "unknown"

    res_win_err = await adapter.send("123@chatroom", "Windows断开")
    assert res_win_err.success is False
    assert res_win_err.retryable is True
    assert res_win_err.error_kind == "transient"

    res_ok = await adapter.send("123@chatroom", "测试成功")
    assert res_ok.success is True
    assert res_ok.message_id == "svr_777"

    await gate.aclose()
    await b_client.aclose()


async def test_adapter_resolves_dynamic_group_nickname_and_ignores_broken_proxy(monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://:1")

    def bridge_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"wxid": "wxid_my_bot", "display_name": "默认全局名", "aliases": []})
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "sessions": [
                        {
                            "session_id": "g_dyn@chatroom",
                            "chat_type": "group",
                            "display_name": "动态昵称群",
                            "intent_gate_enabled": True,
                            "group_aliases": [],
                        },
                        {
                            "session_id": "g_self@chatroom",
                            "chat_type": "group",
                            "display_name": "isSelf群",
                            "intent_gate_enabled": True,
                            "group_aliases": [],
                        },
                    ]
                },
            )
        if request.url.path == "/v1/sessions/g_dyn@chatroom/members":
            return httpx.Response(
                200,
                json={"members": [{"platformId": "wxid_my_bot", "groupNickname": "群内专名A"}]},
            )
        if request.url.path == "/v1/sessions/g_self@chatroom/members":
            return httpx.Response(
                200,
                json={"members": [{"platformId": "wxid_unknown", "isSelf": True, "groupNickname": "群内专名B"}]},
            )
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": []})
        return httpx.Response(404)

    def typesafe_should_not_be_called(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("TypeSafe should be bypassed by dynamic @groupNickname fast-path")

    b_client = BridgeClient(base_url="http://127.0.0.1:18790", transport=httpx.MockTransport(bridge_handler))
    assert b_client._http.trust_env is False
    ts_client = TypeSafeIntentClient(api_key="test_key", transport=httpx.MockTransport(typesafe_should_not_be_called))
    gate = GroupIntentGate(typesafe_client=ts_client, non_mention_cooldown_seconds=0.0)
    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=b_client, intent_gate=gate)
    await adapter._refresh_metadata()

    now = int(time.time())
    ok1 = await adapter.process_bridge_message(
        {
            "session_id": "g_dyn@chatroom",
            "sender_id": "wxid_u1",
            "sender_name": "张三",
            "content": "@群内专名A 请总结",
            "timestamp": now,
        }
    )
    ok2 = await adapter.process_bridge_message(
        {
            "session_id": "g_self@chatroom",
            "sender_id": "wxid_u2",
            "sender_name": "李四",
            "content": "@群内专名B 帮我看看",
            "timestamp": now + 1,
        }
    )
    assert ok1 is True
    assert ok2 is True
    assert len(adapter.handled_events) == 2
    # MessageEvent.metadata MUST remain empty ({}) to satisfy Hermes native admission closed metadata contract
    assert adapter.handled_events[0].metadata == {}
    assert adapter.handled_events[1].metadata == {}
    assert adapter._last_intent_decision is not None
    assert adapter._last_intent_decision.route == "mention_fastpath"

    await gate.aclose()
    await b_client.aclose()


async def test_adapter_ws_reconnect_no_drop_no_duplicate_and_db_reset() -> None:
    import asyncio

    seen_after_seqs: list[int] = []
    health_seq = {"max": 10}
    attempt = {"n": 0}
    done_evt = asyncio.Event()

    class _ReconnectingClient:
        async def health(self) -> dict[str, Any]:
            return {"status": "ok", "online": True, "max_event_seq": health_seq["max"]}

        async def get_account(self) -> dict[str, Any]:
            return {"wxid": "wxid_bot", "display_name": "Tim", "aliases": []}

        async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
            return [{"session_id": "5480@chatroom", "chat_type": "group", "display_name": "机器人测试"}]

        async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
            return [{"userName": "wxid_bot", "groupNickname": "Tim", "isSelf": True}]

        async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
            return []

        async def iter_events(self, after_seq: int = -1, *, on_connected=None):
            seen_after_seqs.append(after_seq)
            attempt["n"] += 1
            now = int(time.time())
            if attempt["n"] == 1:
                if on_connected:
                    on_connected()
                yield {
                    "seq": 11,
                    "event_type": "new_message",
                    "payload": {
                        "session_id": "5480@chatroom",
                        "sender_id": "wxid_u1",
                        "sender_name": "Alice",
                        "content": "@Tim 第一条",
                        "timestamp": now,
                        "platform_message_id": "msg_11",
                    },
                }
                health_seq["max"] = 12
                raise ConnectionRefusedError("[WinError 1225] Bridge restarting")
            if attempt["n"] == 2:
                # Bridge restarted with seq 11 still present + new seq 12 generated during downtime
                health_seq["max"] = 12
                if on_connected:
                    on_connected()
                # Replay duplicate seq 11 and missed seq 12
                yield {
                    "seq": 11,
                    "event_type": "new_message",
                    "payload": {
                        "session_id": "5480@chatroom",
                        "sender_id": "wxid_u1",
                        "sender_name": "Alice",
                        "content": "@Tim 第一条",
                        "timestamp": now,
                        "platform_message_id": "msg_11",
                    },
                }
                yield {
                    "seq": 12,
                    "event_type": "new_message",
                    "payload": {
                        "session_id": "5480@chatroom",
                        "sender_id": "wxid_u1",
                        "sender_name": "Alice",
                        "content": "@Tim 重连后消息",
                        "timestamp": now + 1,
                        "platform_message_id": "msg_12",
                    },
                }
                # Next simulate Bridge DB reset (max_event_seq drops to 1)
                health_seq["max"] = 1
                raise ConnectionResetError("DB reset")
            if on_connected:
                on_connected()
            yield {
                "seq": 1,
                "event_type": "new_message",
                "payload": {
                    "session_id": "5480@chatroom",
                    "sender_id": "wxid_u1",
                    "sender_name": "Alice",
                    "content": "@Tim 重连后消息",
                    "timestamp": now + 1,
                    "platform_message_id": "msg_12",  # Duplicate msg_id after DB reset must still be dropped
                },
            }
            yield {
                "seq": 2,
                "event_type": "new_message",
                "payload": {
                    "session_id": "5480@chatroom",
                    "sender_id": "wxid_u1",
                    "sender_name": "Alice",
                    "content": "@Tim 重置后新消息",
                    "timestamp": now + 2,
                    "platform_message_id": "msg_13",
                },
            }
            done_evt.set()
            await asyncio.sleep(5)

        async def aclose(self) -> None:
            return None

    gate = GroupIntentGate(typesafe_client=TypeSafeIntentClient(api_key="k", transport=httpx.MockTransport(lambda _r: httpx.Response(503))))
    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=_ReconnectingClient(), intent_gate=gate)
    adapter._reconnect_base_delay_s = 0.01
    adapter._reconnect_max_delay_s = 0.02

    assert await adapter.connect() is True
    await asyncio.wait_for(done_evt.wait(), timeout=2.0)
    await adapter.disconnect()

    assert seen_after_seqs == [10, 11, 0]
    assert [e.message_id for e in adapter.handled_events] == ["msg_11", "msg_12", "msg_13"]
    assert all(e.metadata == {} for e in adapter.handled_events)


async def test_adapter_filters_system_recall_records_own_reply_and_distinct_send_keys() -> None:
    sent_keys: list[str] = []

    def bridge_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"wxid": "wxid_bot", "display_name": "Hermes助手", "aliases": ["小赫"]})
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={"sessions": [{"session_id": "123@chatroom", "chat_type": "group", "display_name": "研发群"}]},
            )
        if request.url.path.endswith("/members"):
            return httpx.Response(200, json={"members": []})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": []})
        if request.url.path == "/v1/messages/send-text":
            body = json.loads(request.content.decode("utf-8"))
            sent_keys.append(body["idempotency_key"])
            return httpx.Response(200, json={"delivery_id": f"dlv_{len(sent_keys)}", "state": "confirmed", "platform_message_id": f"svr_{len(sent_keys)}"})
        return httpx.Response(404)

    b_client = BridgeClient(base_url="http://127.0.0.1:18790", token="secret_tok", transport=httpx.MockTransport(bridge_handler))
    # P2-4: token must NOT be placed in ws_url query string
    assert "secret_tok" not in b_client.ws_url()

    gate = GroupIntentGate(typesafe_client=TypeSafeIntentClient(api_key="k", transport=httpx.MockTransport(lambda _r: httpx.Response(503))))
    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=b_client, intent_gate=gate)
    await adapter._refresh_metadata()

    now = int(time.time())
    # P1-3: system and recall events are ignored
    assert await adapter.process_bridge_message({"session_id": "123@chatroom", "kind": "system", "content": "张三加入了群聊", "timestamp": now}) is False
    assert await adapter.process_bridge_message({"session_id": "123@chatroom", "kind": "recall", "content": "张三撤回了一条消息", "timestamp": now}) is False
    assert adapter.handled_events == []

    # P0-5: identical text sent twice without turn_id uses distinct idempotency keys
    r1 = await adapter.send("123@chatroom", "好的")
    r2 = await adapter.send("123@chatroom", "好的")
    assert r1.success is True and r2.success is True
    assert len(sent_keys) == 2 and sent_keys[0] != sent_keys[1]

    # P1-4: confirmed bot replies are recorded into intent_gate context for follow-up turns
    ctx = gate._format_channel_context("123@chatroom", "研发群", int(time.time()))
    assert ctx is not None and "Hermes助手: 好的" in ctx

    # P0-2: _send_retry_is_final and _send_plain_fallback never re-send
    from gateway.platforms.base import SendResult

    assert adapter._send_retry_is_final(SendResult(success=False, retryable=False, error_kind="unknown")) is True
    assert adapter._send_retry_is_final(SendResult(success=False, retryable=True, error_kind="transient")) is False
    fb = await adapter._send_plain_fallback("123@chatroom", "fallback")
    assert fb.success is False and fb.retryable is False
    assert len(sent_keys) == 2

    await gate.aclose()
    await b_client.aclose()


async def test_adapter_ack_timeout_records_assistant_context_and_disables_ledger_replay() -> None:
    seen_ts_payloads: list[dict[str, Any]] = []

    def bridge_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"wxid": "wxid_bot", "display_name": "Tim", "aliases": []})
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={"sessions": [{"session_id": "5480@chatroom", "chat_type": "group", "display_name": "机器人测试"}]},
            )
        if request.url.path.endswith("/members"):
            return httpx.Response(200, json={"members": [{"userName": "wxid_bot", "groupNickname": "Tim", "isSelf": True}]})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": []})
        if request.url.path == "/v1/messages/send-text":
            body = json.loads(request.content.decode("utf-8"))
            if "read_timeout" in body["text"]:
                raise httpx.ReadTimeout("timed out waiting for bridge ack")
            if "connect_error" in body["text"]:
                raise httpx.ConnectError("bridge down")
            if "awaiting_ack" in body["text"]:
                return httpx.Response(200, json={"delivery_id": "dlv_wait", "state": "awaiting_ack"})
            return httpx.Response(
                200,
                json={
                    "delivery_id": "dlv_ack_to",
                    "state": "unknown",
                    "error_code": "ACK_TIMEOUT",
                    "error_message": "Did not observe self-message echo within ACK timeout; retry suppressed",
                },
            )
        return httpx.Response(404)

    def typesafe_handler(request: httpx.Request) -> httpx.Response:
        seen_ts_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "intent_action": {"choice": "reply_required", "confidence": 1.0},
                    "should_reply": {"noul": 0.97},
                }
            },
        )

    b_client = BridgeClient(base_url="http://127.0.0.1:18790", transport=httpx.MockTransport(bridge_handler))
    ts_client = TypeSafeIntentClient(api_key="test_key", transport=httpx.MockTransport(typesafe_handler))
    gate = GroupIntentGate(typesafe_client=ts_client, non_mention_cooldown_seconds=0.0)
    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=b_client, intent_gate=gate)
    await adapter._refresh_metadata()

    # Opts out of Hermes at-least-once delivery ledger so 'Recovered reply' duplicate replays never fire
    assert await adapter._record_delivery_obligation() is None

    now = int(time.time())
    assert await adapter.process_bridge_message(
        {
            "session_id": "5480@chatroom",
            "sender_id": "wxid_u1",
            "sender_name": "Alice",
            "content": "@Tim 给我出个美女图",
            "timestamp": now,
            "platform_message_id": "m1",
        }
    ) is True

    # Even when Bridge returns ACK_TIMEOUT (state='unknown'), UI send executed so Tim's reply MUST enter context
    res_ack_to = await adapter.send("5480@chatroom", "我不能生成图片，但可以帮你写一段绘图提示词。")
    assert res_ack_to.success is False
    assert res_ack_to.retryable is False
    assert res_ack_to.error_kind == "unknown"

    # Follow-up message without @Tim MUST see Tim's reply + continuation flags in TypeSafe payload
    assert await adapter.process_bridge_message(
        {
            "session_id": "5480@chatroom",
            "sender_id": "wxid_u1",
            "sender_name": "Alice",
            "content": "那告诉我上海明天的天气",
            "timestamp": now + 5,
            "platform_message_id": "m2",
        }
    ) is True
    assert len(seen_ts_payloads) == 1
    recent = seen_ts_payloads[0]["state"]["group"]["recent_messages"]
    assert recent[-1]["role"] == "assistant"
    assert recent[-1]["sender"] == "Tim"
    assert "不能生成图片" in recent[-1]["text"]
    cur = seen_ts_payloads[0]["state"]["current_message"]
    assert cur["immediately_after_assistant_reply"] is True
    assert cur["same_sender_as_last_user_addressed_to_assistant"] is True

    # awaiting_ack -> non-retryable unknown + recorded into context
    res_wait = await adapter.send("5480@chatroom", "awaiting_ack reply")
    assert res_wait.success is False and res_wait.retryable is False and res_wait.error_kind == "unknown"

    # Post-connect ReadTimeout -> non-retryable unknown; pre-connect ConnectError -> retryable transient
    res_rto = await adapter.send("5480@chatroom", "read_timeout reply")
    assert res_rto.success is False and res_rto.retryable is False and res_rto.error_kind == "unknown"

    res_conn = await adapter.send("5480@chatroom", "connect_error reply")
    assert res_conn.success is False and res_conn.retryable is True and res_conn.error_kind == "transient"

    await gate.aclose()
    await b_client.aclose()


async def test_adapter_refreshes_metadata_when_bridge_reports_wechat_online() -> None:
    import asyncio

    refreshes = {"members": 0}
    wechat_online = {"ready": False}
    done_evt = asyncio.Event()

    class _StatusChangeClient:
        async def health(self) -> dict[str, Any]:
            return {"status": "ok", "online": wechat_online["ready"], "max_event_seq": 0}

        async def get_account(self) -> dict[str, Any]:
            return {"wxid": "wxid_bot", "display_name": "Hermes助手", "aliases": []}

        async def list_sessions(self, keyword: str = "", limit: int = 100) -> list[dict[str, Any]]:
            return [{"session_id": "5480@chatroom", "chat_type": "group", "display_name": "机器人测试"}]

        async def get_group_members(self, session_id: str) -> list[dict[str, Any]]:
            refreshes["members"] += 1
            if not wechat_online["ready"]:
                raise RuntimeError("WeChat not started yet")
            return [{"userName": "wxid_bot", "groupNickname": "Tim", "isSelf": True}]

        async def get_messages(self, session_id: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
            return []

        async def iter_events(self, after_seq: int = -1, *, on_connected=None):
            if on_connected:
                on_connected()
            wechat_online["ready"] = True
            yield {
                "seq": 1,
                "event_type": "status_change",
                "payload": {"online": True, "state": "ready", "wechat_running": True},
            }
            done_evt.set()
            await asyncio.sleep(5)

        async def aclose(self) -> None:
            return None

    gate = GroupIntentGate(typesafe_client=TypeSafeIntentClient(api_key="k", transport=httpx.MockTransport(lambda _r: httpx.Response(503))))
    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=_StatusChangeClient(), intent_gate=gate)
    assert await adapter.connect() is True
    # Initially group nickname could not be resolved because WeChat was not running yet
    assert adapter._group_bot_names == {}
    await asyncio.wait_for(done_evt.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    # After Bridge Core publishes status_change(online=True), adapter auto-refreshes and learns group nickname 'Tim'
    assert adapter._group_bot_names.get("5480@chatroom") == ["Tim"]
    assert refreshes["members"] >= 2
    await adapter.disconnect()


async def test_quoted_reply_with_mention_preserves_text_and_triggers_fastpath() -> None:
    now = int(time.time())
    gate = GroupIntentGate(
        typesafe_client=TypeSafeIntentClient(
            api_key="",  # no TypeSafe key -> ONLY @-mention fast-pass can allow
        )
    )

    class _DummyClient:
        async def aclose(self) -> None:
            return None

    adapter = WeixinBridgeAdapter(PlatformConfig(), bridge_client=_DummyClient(), intent_gate=gate)
    adapter._sessions_cache = {
        "5480@chatroom": {
            "session_id": "5480@chatroom",
            "chat_type": "group",
            "display_name": "机器人测试",
            "intent_gate_enabled": True,
        }
    }
    adapter._group_bot_names = {"5480@chatroom": ["Tim"]}

    # 1. Normalized kind="reply" with @Tim and quote attachment -> fast-pass allowed & quote added to channel_context
    ok_reply = await adapter.process_bridge_message(
        {
            "session_id": "5480@chatroom",
            "chat_type": "group",
            "platform_message_id": "q_msg_1",
            "sender_id": "wxid_alice",
            "sender_name": "Alice",
            "is_self": False,
            "kind": "reply",
            "content": "@Tim\u2005帮我分析下这条",
            "reply_to_id": "888111",
            "attachments": [{"type": "quote", "sender": "Bob", "content": "报错堆栈内容", "reply_to_id": "888111"}],
            "timestamp": now,
        }
    )
    assert ok_reply is True
    assert adapter._last_intent_decision is not None
    assert adapter._last_intent_decision.route == "mention_fastpath"
    assert len(adapter.handled_events) == 1
    assert adapter.handled_events[0].text == "@Tim\u2005帮我分析下这条"
    assert adapter.handled_events[0].reply_to_message_id == "888111"
    assert "[引用消息] Bob: 报错堆栈内容" in (adapter.handled_events[0].channel_context or "")

    # 2. Defense-in-depth: even if upstream emits kind="other" + raw quote XML, extract <title> instead of "[other]"
    raw_quote_xml = (
        "<msg><appmsg><title>@Tim\u2005看看这个引用</title><type>57</type>"
        "<refermsg><type>1</type><svrid>888112</svrid><content>旧消息</content></refermsg></appmsg></msg>"
    )
    ok_raw = await adapter.process_bridge_message(
        {
            "session_id": "5480@chatroom",
            "chat_type": "group",
            "platform_message_id": "q_msg_2",
            "sender_id": "wxid_alice",
            "sender_name": "Alice",
            "is_self": False,
            "kind": "other",
            "content": raw_quote_xml,
            "timestamp": now + 1,
        }
    )
    assert ok_raw is True
    assert adapter._last_intent_decision.route == "mention_fastpath"
    assert adapter.handled_events[1].text == "@Tim\u2005看看这个引用"

    # 3. Safety: quoting an old message containing "@Tim" when reply itself does NOT mention Tim -> NOT fast-passed
    ok_non_mention = await adapter.process_bridge_message(
        {
            "session_id": "5480@chatroom",
            "chat_type": "group",
            "platform_message_id": "q_msg_3",
            "sender_id": "wxid_alice",
            "sender_name": "Alice",
            "is_self": False,
            "kind": "reply",
            "content": "哈哈确实是这样",
            "reply_to_id": "888113",
            "attachments": [{"type": "quote", "sender": "Bob", "content": "@Tim 刚才说得对"}],
            "timestamp": now + 2,
        }
    )
    assert ok_non_mention is False
    assert adapter._last_intent_decision.route != "mention_fastpath"

    await adapter.disconnect()
