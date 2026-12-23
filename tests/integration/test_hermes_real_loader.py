"""Real Hermes loader and multi-profile secret/YAML isolation integration tests.

Runs both under `pytest` (skipped when `hermes_cli` is not on sys.path) and
directly under the real Hermes Python runtime via:
  python -m unittest -v tests/integration/test_hermes_real_loader.py
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "hermes_plugin" / "weixin_bridge"

try:
    import agent.secret_scope as secret_scope
    import hermes_constants
    from gateway.config import Platform, PlatformConfig, load_gateway_config
    from gateway.platform_registry import platform_registry
    from hermes_cli.plugin_validate import validate_plugin_dir
    from hermes_cli.plugins import discover_plugins
    from tools.registry import registry as tool_registry

    HERMES_AVAILABLE = True
except ImportError:
    HERMES_AVAILABLE = False


def _prepare_temp_home(base: Path, name: str, config_yaml_text: str) -> Path:
    home = base / name
    plugins_dir = home / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    target = plugins_dir / "weixin-bridge"
    try:
        target.symlink_to(PLUGIN_DIR, target_is_directory=True)
    except OSError:
        shutil.copytree(PLUGIN_DIR, target)
    (home / "config.yaml").write_text(config_yaml_text, encoding="utf-8")
    return home


@unittest.skipUnless(HERMES_AVAILABLE, "Real Hermes runtime (hermes_cli/gateway) not on sys.path")
class TestHermesRealLoader(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wchat-real-hermes-")
        self._tmp_root = Path(self._tmpdir.name)
        self._orig_env = dict(os.environ)
        self._orig_multiplex = secret_scope.is_multiplex_active()
        secret_scope.set_multiplex_active(False)

    def tearDown(self) -> None:
        secret_scope.set_multiplex_active(self._orig_multiplex)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmpdir.cleanup()

    def _enter_home(self, home: Path):
        token = hermes_constants.set_hermes_home_override(home)
        self.addCleanup(hermes_constants.reset_hermes_home_override, token)
        return token

    def test_hermes_plugin_validate_clean(self) -> None:
        report = validate_plugin_dir(PLUGIN_DIR)
        self.assertTrue(report.ok, f"Validation failures: {report.failures}")
        self.assertEqual(report.failures, [])
        self.assertEqual(report.warnings, [])

    def test_real_discovery_registers_platform_and_tools(self) -> None:
        home = _prepare_temp_home(
            self._tmp_root,
            "home_discovery",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home)
        discover_plugins(force=True)

        entry = platform_registry.get("weixin_bridge")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.name, "weixin_bridge")
        self.assertIsNotNone(entry.is_connected)
        self.assertIsNotNone(entry.apply_yaml_config_fn)
        self.assertIsNotNone(entry.env_enablement_fn)

        scope = hermes_constants.hermes_home_key(home)
        for tool_name in (
            "weixin_bridge_list_sessions",
            "weixin_bridge_get_messages",
            "weixin_bridge_get_group_members",
        ):
            t_entry = tool_registry.get_entry(tool_name, scope=scope)
            self.assertIsNotNone(t_entry, f"Missing tool in real registry: {tool_name}")

    async def test_multiplex_secondary_profile_uses_own_secret_scope(self) -> None:
        # Launch process os.environ holds Profile A's credentials.
        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18790"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-A"
        os.environ["TYPESAFE_API_KEY"] = "ts-key-A"

        home_b = _prepare_temp_home(
            self._tmp_root,
            "profile_b",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home_b)
        discover_plugins(force=True)

        secret_scope.set_multiplex_active(True)
        sec_token = secret_scope.set_secret_scope(
            {
                "WEIXIN_BRIDGE_URL": "http://127.0.0.1:18791",
                "WEIXIN_BRIDGE_TOKEN": "token-B",
                "TYPESAFE_API_KEY": "ts-key-B",
            },
            profile_home=str(home_b),
        )
        try:
            gw_cfg = load_gateway_config()
            pcfg = gw_cfg.platforms.get(Platform("weixin_bridge"))
            self.assertIsNotNone(pcfg)
            self.assertTrue(pcfg.enabled)

            adapter = platform_registry.create_adapter("weixin_bridge", pcfg)
            self.assertIsNotNone(adapter)
            self.assertEqual(adapter.bridge_url, "http://127.0.0.1:18791")
            self.assertEqual(adapter.bridge_token, "token-B")
            self.assertEqual(adapter.intent_gate.client.api_key, "ts-key-B")

            # Verify registered tool handler resolves Profile B's URL & token, never Profile A's.
            captured: list[tuple[str, str]] = []

            class _FakeClient:
                def __init__(self, *, base_url: str, token: str = "", **_kw):
                    captured.append((base_url, token))

                async def list_sessions(self, keyword: str = "", limit: int = 50):
                    return [{"session_id": "prof_b@chatroom"}]

                async def aclose(self) -> None:
                    return None

            scope = hermes_constants.hermes_home_key(home_b)
            t_entry = tool_registry.get_entry("weixin_bridge_list_sessions", scope=scope)
            self.assertIsNotNone(t_entry)
            tools_mod = t_entry.handler.__globals__
            with patch.dict(tools_mod, {"BridgeClient": _FakeClient}):
                out = await t_entry.handler({})
            self.assertEqual(captured, [("http://127.0.0.1:18791", "token-B")])
            self.assertIn("prof_b@chatroom", out)
            await adapter.disconnect()
        finally:
            secret_scope.reset_secret_scope(sec_token)

    async def test_multiplex_unconfigured_secondary_fails_closed(self) -> None:
        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18790"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-A"
        os.environ["TYPESAFE_API_KEY"] = "ts-key-A"

        home_c = _prepare_temp_home(
            self._tmp_root,
            "profile_c",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home_c)
        discover_plugins(force=True)

        secret_scope.set_multiplex_active(True)
        sec_token = secret_scope.set_secret_scope({}, profile_home=str(home_c))
        try:
            entry = platform_registry.get("weixin_bridge")
            self.assertIsNotNone(entry)
            self.assertIsNone(entry.env_enablement_fn())
            self.assertFalse(entry.is_connected(PlatformConfig()))

            gw_cfg = load_gateway_config()
            pcfg = gw_cfg.platforms.get(Platform("weixin_bridge"))
            self.assertTrue(pcfg is None or not pcfg.enabled)

            adapter = entry.adapter_factory(PlatformConfig())
            self.assertEqual(adapter.bridge_url, "")
            self.assertEqual(adapter.bridge_token, "")
            self.assertEqual(adapter.intent_gate.client.api_key, "")
            self.assertFalse(await adapter.connect())

            scope = hermes_constants.hermes_home_key(home_c)
            t_entry = tool_registry.get_entry("weixin_bridge_list_sessions", scope=scope)
            self.assertIsNotNone(t_entry)
            out = await t_entry.handler({})
            self.assertIn("WEIXIN_BRIDGE_URL is not configured", out)
            await adapter.disconnect()
        finally:
            secret_scope.reset_secret_scope(sec_token)

    async def test_multiplex_yaml_only_secondary_profile(self) -> None:
        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18790"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-A"
        os.environ["TYPESAFE_API_KEY"] = "ts-key-A"

        home_d = _prepare_temp_home(
            self._tmp_root,
            "profile_d",
            """plugins:
  enabled:
    - weixin-bridge
platforms:
  weixin_bridge:
    enabled: true
    bridge_url: http://127.0.0.1:18792
    bridge_token: yaml-tok-D
    typesafe_api_key: yaml-ts-D
""",
        )
        self._enter_home(home_d)
        discover_plugins(force=True)

        secret_scope.set_multiplex_active(True)
        sec_token = secret_scope.set_secret_scope({}, profile_home=str(home_d))
        try:
            gw_cfg = load_gateway_config()
            # Secondary YAML bridge must NEVER mutate process os.environ.
            self.assertEqual(os.environ["WEIXIN_BRIDGE_URL"], "http://127.0.0.1:18790")
            self.assertEqual(os.environ["WEIXIN_BRIDGE_TOKEN"], "token-A")

            pcfg = gw_cfg.platforms.get(Platform("weixin_bridge"))
            self.assertIsNotNone(pcfg)
            self.assertTrue(pcfg.enabled)

            adapter = platform_registry.create_adapter("weixin_bridge", pcfg)
            self.assertIsNotNone(adapter)
            self.assertEqual(adapter.bridge_url, "http://127.0.0.1:18792")
            self.assertEqual(adapter.bridge_token, "yaml-tok-D")
            self.assertEqual(adapter.intent_gate.client.api_key, "yaml-ts-D")

            captured: list[tuple[str, str]] = []

            class _FakeClient:
                def __init__(self, *, base_url: str, token: str = "", **_kw):
                    captured.append((base_url, token))

                async def list_sessions(self, keyword: str = "", limit: int = 50):
                    return [{"session_id": "yaml_d@chatroom"}]

                async def aclose(self) -> None:
                    return None

            scope = hermes_constants.hermes_home_key(home_d)
            t_entry = tool_registry.get_entry("weixin_bridge_list_sessions", scope=scope)
            self.assertIsNotNone(t_entry)
            tools_mod = t_entry.handler.__globals__
            with patch.dict(tools_mod, {"BridgeClient": _FakeClient}):
                out = await t_entry.handler({})
            self.assertEqual(captured, [("http://127.0.0.1:18792", "yaml-tok-D")])
            self.assertIn("yaml_d@chatroom", out)
            await adapter.disconnect()
        finally:
            secret_scope.reset_secret_scope(sec_token)

    async def test_default_profile_unscoped_uses_environ_and_standalone_send(self) -> None:
        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18795"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-default"
        os.environ["TYPESAFE_API_KEY"] = "ts-default"

        home_def = _prepare_temp_home(
            self._tmp_root,
            "profile_default",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home_def)
        discover_plugins(force=True)

        gw_cfg = load_gateway_config()
        pcfg = gw_cfg.platforms.get(Platform("weixin_bridge"))
        self.assertIsNotNone(pcfg)
        self.assertTrue(pcfg.enabled)

        adapter = platform_registry.create_adapter("weixin_bridge", pcfg)
        self.assertEqual(adapter.bridge_url, "http://127.0.0.1:18795")
        self.assertEqual(adapter.bridge_token, "token-default")
        self.assertEqual(adapter.intent_gate.client.api_key, "ts-default")
        await adapter.disconnect()

        # Verify standalone_sender_fn resolves scoped URL & token
        entry = platform_registry.get("weixin_bridge")
        sent: list[tuple[str, str, str, str]] = []

        class _FakeClient:
            def __init__(self, *, base_url: str, token: str = "", **_kw):
                self._url = base_url
                self._tok = token

            async def send_text(self, chat_id: str, message: str, wait_ack: bool = True):
                sent.append((self._url, self._tok, chat_id, message))
                return {"state": "confirmed", "platform_message_id": "msg_999"}

            async def aclose(self) -> None:
                return None

        adapter_mod = entry.standalone_sender_fn.__globals__
        with patch.dict(adapter_mod, {"BridgeClient": _FakeClient}):
            res = await entry.standalone_sender_fn(pcfg, "123@chatroom", "hello default")
        self.assertEqual(res, {"success": True, "message_id": "msg_999"})
        self.assertEqual(sent, [("http://127.0.0.1:18795", "token-default", "123@chatroom", "hello default")])

    async def test_real_base_adapter_send_with_retry_never_retries_or_fallbacks_unknown(self) -> None:
        """P0-2: Real Hermes BasePlatformAdapter._send_with_retry must NEVER retry or plain-fallback UNKNOWN/FORBIDDEN."""
        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18795"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-default"

        home = _prepare_temp_home(
            self._tmp_root,
            "profile_retry_guard",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home)
        discover_plugins(force=True)

        pcfg = PlatformConfig(enabled=True, extra={"bridge_url": "http://127.0.0.1:18795", "bridge_token": "tok"})
        adapter = platform_registry.create_adapter("weixin_bridge", pcfg)

        calls: list[tuple[str, str]] = []

        class _UnknownClient:
            async def send_text(self, session_id: str, text: str, **_kw):
                calls.append((session_id, text))
                return {"delivery_id": "dlv_u", "state": "unknown", "error_message": "ACK timeout"}

            async def aclose(self) -> None:
                return None

        adapter.client = _UnknownClient()
        res = await adapter._send_with_retry("123@chatroom", "不要重发", max_retries=3, base_delay=0.01)
        self.assertFalse(res.success)
        self.assertFalse(res.retryable)
        self.assertEqual(len(calls), 1, f"Expected exactly 1 send attempt, got {calls}")
        await adapter.disconnect()

    async def test_real_native_admission_accepts_weixin_bridge_message_event(self) -> None:
        """Issue #3: Real Hermes gateway.session_envelope._native_metadata must accept WeixinBridgeAdapter events."""
        from gateway.session_envelope import _native_metadata

        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18795"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-default"

        home = _prepare_temp_home(
            self._tmp_root,
            "profile_admission_meta",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home)
        discover_plugins(force=True)

        pcfg = PlatformConfig(enabled=True, extra={"bridge_url": "http://127.0.0.1:18795", "bridge_token": "tok"})
        adapter = platform_registry.create_adapter("weixin_bridge", pcfg)
        adapter._sessions_cache = {
            "5480@chatroom": {"session_id": "5480@chatroom", "chat_type": "group", "display_name": "机器人测试"}
        }
        adapter._group_bot_names = {"5480@chatroom": ["Tim"]}

        captured_events = []

        async def _capture(evt):
            captured_events.append(evt)

        adapter.handle_message = _capture
        ok = await adapter.process_bridge_message(
            {
                "session_id": "5480@chatroom",
                "chat_type": "group",
                "sender_id": "wxid_sender",
                "sender_name": "Alice",
                "content": "@Tim\u2005你好",
                "timestamp": 1766456100,
                "platform_message_id": "4265125411913926726",
                "is_self": False,
            }
        )
        self.assertTrue(ok)
        self.assertEqual(len(captured_events), 1)
        event = captured_events[0]
        self.assertEqual(event.metadata, {})
        self.assertEqual(_native_metadata(event), {})
        await adapter.disconnect()

    async def test_real_send_final_ledgered_never_enqueues_recovered_reply_on_unknown(self) -> None:
        """Real Hermes send_final_ledgered must NOT record a delivery_ledger row or schedule 'Recovered reply' replay."""
        from gateway.platforms.event import MessageEvent, MessageType
        from gateway.session import SessionSource

        os.environ["WEIXIN_BRIDGE_URL"] = "http://127.0.0.1:18795"
        os.environ["WEIXIN_BRIDGE_TOKEN"] = "token-default"

        home = _prepare_temp_home(
            self._tmp_root,
            "profile_no_recovered_reply",
            "plugins:\n  enabled:\n    - weixin-bridge\n",
        )
        self._enter_home(home)
        discover_plugins(force=True)

        pcfg = PlatformConfig(enabled=True, extra={"bridge_url": "http://127.0.0.1:18795", "bridge_token": "tok"})
        adapter = platform_registry.create_adapter("weixin_bridge", pcfg)

        calls: list[str] = []

        class _AckTimeoutClient:
            async def send_text(self, session_id: str, text: str, **_kw):
                calls.append(text)
                return {
                    "delivery_id": "dlv_timeout",
                    "state": "unknown",
                    "error_code": "ACK_TIMEOUT",
                    "error_message": "Did not observe self-message echo within ACK timeout; retry suppressed",
                }

            async def aclose(self) -> None:
                return None

        adapter.client = _AckTimeoutClient()
        source = SessionSource(
            platform=Platform("weixin_bridge"),
            chat_id="5480@chatroom",
            chat_name="机器人测试",
            chat_type="group",
            user_id="wxid_u1",
            user_name="Alice",
        )
        event = MessageEvent(
            text="@Tim 给我出个美女图",
            message_type=MessageType.TEXT,
            user_id="wxid_u1",
            user_name="Alice",
            source=source,
            message_id="msg_1",
        )

        with patch("gateway.delivery_ledger.record_obligation") as mock_record, patch(
            "gateway.delivery_ledger.mark_failed"
        ) as mock_mark_failed:
            result, _delivery_adapter = await adapter.send_final_ledgered(
                event,
                "weixin_bridge:5480@chatroom",
                "我不能生成图片，但可以帮你写一段美女主题的绘图提示词。",
                {},
                reply_to=None,
            )

        self.assertFalse(result.success)
        self.assertFalse(result.retryable)
        self.assertEqual(len(calls), 1)
        mock_record.assert_not_called()
        mock_mark_failed.assert_not_called()
        await adapter.disconnect()


if __name__ == "__main__":
    unittest.main()
