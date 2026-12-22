from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from bridge_core.app import create_app
from bridge_core.config import BridgeConfig, SendPolicyConfig, ServerConfig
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
