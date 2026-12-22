from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridge_core.app import create_app
from bridge_core.config import BridgeConfig, DriverConfig, SendPolicyConfig, ServerConfig
from bridge_core.drivers.synthetic import SyntheticDriver
from bridge_core.models import ChatType, MessageKind, NormalizedMessage, SessionBinding


def _make_config(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        server=ServerConfig(
            db_path=str(tmp_path / "bridge.db"),
            audit_log_dir=str(tmp_path / "audit"),
        ),
        send_policy=SendPolicyConfig(ack_timeout_seconds=1.0, ui_send_cooldown_ms=10),
        sessions=[
            SessionBinding(
                session_id="123@chatroom",
                chat_type=ChatType.GROUP,
                display_name="合成测试群",
                search_target="合成测试群",
                allow_read=True,
                allow_send=True,
            )
        ],
        api_token="secret_token_123",
    )


def test_bridge_api_auth_send_kill_switch_and_ws_replay(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    headers = {"X-Bridge-Token": "secret_token_123"}

    with TestClient(app) as client:
        assert client.get("/v1/health").status_code == 200
        assert client.get("/v1/sessions").status_code == 401

        r_sess = client.get("/v1/sessions", headers=headers)
        assert r_sess.status_code == 200
        assert r_sess.json()["count"] == 1

        # Inject inbound message and receive over WS
        with client.websocket_connect("/v1/events?after_seq=0&token=secret_token_123") as ws:
            msg = NormalizedMessage(
                session_id="123@chatroom",
                chat_type=ChatType.GROUP,
                platform_message_id="999001",
                local_id=2,
                sort_seq=int(time.time()) * 1000,
                timestamp=int(time.time()),
                sender_id="wxid_alice_001",
                sender_name="Alice",
                content="大家好",
                kind=MessageKind.TEXT,
            )
            r_inj = client.post("/v1/synthetic/inject", headers=headers, json=msg.model_dump(mode="json"))
            assert r_inj.status_code == 200
            evt = ws.receive_json()
            assert evt["event_type"] == "new_message"
            assert evt["payload"]["content"] == "大家好"
            first_seq = evt["seq"]

        # Send text -> confirmed via synthetic echo
        r_send = client.post(
            "/v1/messages/send-text",
            headers=headers,
            json={"session_id": "123@chatroom", "text": "收到！", "idempotency_key": "api_idem_001"},
        )
        assert r_send.status_code == 200
        assert r_send.json()["state"] == "confirmed"

        # WS replay after_seq should deliver delivery_update events without duplicating seq <= first_seq
        with client.websocket_connect(f"/v1/events?after_seq={first_seq}&token=secret_token_123") as ws2:
            replayed = ws2.receive_json()
            assert replayed["seq"] > first_seq

        # Kill switch blocks further outbound sends
        r_ks = client.post("/v1/admin/kill-switch", headers=headers, json={"active": True, "reason": "manual"})
        assert r_ks.status_code == 200
        assert r_ks.json()["kill_switch_active"] is True

        r_blocked = client.post(
            "/v1/messages/send-text",
            headers=headers,
            json={"session_id": "123@chatroom", "text": "应该被拦截", "idempotency_key": "api_idem_002"},
        )
        assert r_blocked.status_code == 503
        assert r_blocked.json()["error_code"] == "KILL_SWITCH_ACTIVE"


def test_bridge_resolves_display_name_session_id_only_on_unique_exact_match(tmp_path: Path) -> None:
    binding = SessionBinding(
        session_id="机器人测试",
        chat_type=ChatType.GROUP,
        display_name="机器人测试",
        search_target="机器人测试",
        expected_window_title="机器人测试",
        allow_read=True,
        allow_send=True,
    )
    cfg = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "b1.db"), audit_log_dir=str(tmp_path / "a1")),
        sessions=[binding],
        api_token="tok",
    )
    driver = SyntheticDriver(bindings=[])
    driver.subscribed_sessions = ["机器人测试"]
    driver._sessions = [
        {"username": "555888@chatroom", "displayName": "机器人测试", "type": 2},
        {"username": "999111@chatroom", "displayName": "其他群", "type": 2},
    ]

    app = create_app(cfg, driver=driver)
    with TestClient(app) as client:
        r = client.get("/v1/sessions", headers={"X-Bridge-Token": "tok"})
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        assert data["sessions"][0]["session_id"] == "555888@chatroom"
        assert driver.subscribed_sessions == ["555888@chatroom"]


def test_bridge_refuses_ambiguous_or_offline_session_resolution(tmp_path: Path) -> None:
    binding = SessionBinding(
        session_id="同名测试群",
        chat_type=ChatType.GROUP,
        display_name="同名测试群",
        search_target="同名测试群",
        allow_read=True,
        allow_send=True,
    )
    cfg = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "b2.db"), audit_log_dir=str(tmp_path / "a2")),
        sessions=[binding],
        api_token="tok",
    )
    driver = SyntheticDriver(bindings=[])
    driver._sessions = [
        {"username": "111@chatroom", "displayName": "同名测试群", "type": 2},
        {"username": "222@chatroom", "displayName": "同名测试群", "type": 2},
    ]
    app = create_app(cfg, driver=driver)
    with TestClient(app) as client:
        r = client.get("/v1/sessions", headers={"X-Bridge-Token": "tok"})
        assert r.status_code == 200
        assert r.json()["sessions"][0]["session_id"] == "同名测试群"

    # Offline / failing list_sessions must keep configured binding safely without crashing
    class _FailingListDriver(SyntheticDriver):
        async def list_sessions(self, keyword: str = "", limit: int = 100):
            raise RuntimeError("weflow down")

    cfg2 = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "b3.db"), audit_log_dir=str(tmp_path / "a3")),
        sessions=[binding],
        api_token="tok",
    )
    with TestClient(create_app(cfg2, driver=_FailingListDriver(bindings=[]))) as client:
        r = client.get("/v1/sessions", headers={"X-Bridge-Token": "tok"})
        assert r.status_code == 200
        assert r.json()["sessions"][0]["session_id"] == "同名测试群"


def test_bridge_fail_closed_auth_contacts_allowlist_and_ws_replay_over_200(tmp_path: Path, monkeypatch) -> None:
    # P1-1: non-synthetic driver must refuse startup when api_token is empty
    monkeypatch.delenv("WCHAT_ALLOW_INSECURE_NO_AUTH", raising=False)
    insecure_cfg = BridgeConfig(
        server=ServerConfig(db_path=str(tmp_path / "insec.db"), audit_log_dir=str(tmp_path / "a_insec")),
        driver=DriverConfig(type="macos"),
        api_token="",
    )
    with pytest.raises(RuntimeError, match="BRIDGE_API_TOKEN"):
        create_app(insecure_cfg)

    # P1-2 & P0-4 & P2-4: contacts filtered by allowlist, WS header auth, live-only default, >200 paginated replay
    cfg = _make_config(tmp_path)
    driver = SyntheticDriver(bindings=cfg.sessions)

    async def _all_contacts(keyword: str = "", limit: int = 100):
        return [
            {"username": "123@chatroom", "displayName": "合成测试群"},
            {"username": "secret_other@chatroom", "displayName": "未授权私密群"},
        ]

    driver.list_contacts = _all_contacts  # type: ignore[method-assign]
    app = create_app(cfg, driver=driver)
    headers = {"X-Bridge-Token": "secret_token_123"}

    with TestClient(app) as client:
        r_contacts = client.get("/v1/contacts", headers=headers)
        assert r_contacts.status_code == 200
        assert r_contacts.json()["count"] == 1
        assert r_contacts.json()["contacts"][0]["username"] == "123@chatroom"

        # Seed 225 historical events directly in the store
        runtime = app.state.runtime
        now = int(time.time())
        for i in range(1, 226):
            runtime.store.append_event("status_change", {"n": i}, occurred_at=now)

        health = client.get("/v1/health").json()
        assert health["max_event_seq"] == 225

        # Default after_seq=-1 (cold start) via X-Bridge-Token header receives only live events, NOT 1..225
        with client.websocket_connect("/v1/events", headers=headers) as ws_live:
            r_ks = client.post("/v1/admin/kill-switch", headers=headers, json={"active": True, "reason": "live_test"})
            assert r_ks.status_code == 200
            evt = ws_live.receive_json()
            assert evt["seq"] == 226

        # Explicit after_seq=0 replays ALL 226 events across pagination batches without truncating at 200
        with client.websocket_connect("/v1/events?after_seq=0", headers=headers) as ws_replay:
            seen_seqs = [ws_replay.receive_json()["seq"] for _ in range(226)]
            assert seen_seqs == list(range(1, 227))
