"""FastAPI + WebSocket entrypoint for Bridge Core."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from bridge_core.audit import AuditLogger
from bridge_core.config import BridgeConfig, load_bridge_config, validate_sessions
from bridge_core.drivers.base import PlatformDriver
from bridge_core.drivers._weflow_common import is_self_sender
from bridge_core.drivers.macos import MacOSDriver
from bridge_core.drivers.synthetic import SyntheticDriver
from bridge_core.drivers.windows import WindowsDriver
from bridge_core.event_bus import EventBus
from bridge_core.guard import BridgeGuard, GuardError
from bridge_core.models import (
    ChatType,
    DeliveryRecord,
    KillSwitchRequest,
    NormalizedMessage,
    SendFileRequest,
    SendTextRequest,
    SessionBinding,
)
from bridge_core.send_queue import SerialSendQueue
from bridge_core.store import BridgeStore

logger = logging.getLogger(__name__)


class BridgeRuntime:
    """Holds initialized Bridge Core components and handles inbound driver events."""

    def __init__(self, config: BridgeConfig, driver: Optional[PlatformDriver] = None) -> None:
        self.config = config
        self.store = BridgeStore(config.server.db_path)
        self.guard = BridgeGuard(
            config.sessions,
            allow_file_roots=config.send_policy.allow_file_roots,
            store=self.store,
        )
        self.audit = AuditLogger(config.server.audit_log_dir)
        self.event_bus = EventBus(self.store)
        self.driver: PlatformDriver = driver or self._build_driver(config)
        self.send_queue = SerialSendQueue(
            store=self.store,
            guard=self.guard,
            driver=self.driver,
            event_bus=self.event_bus,
            audit=self.audit,
            ack_timeout_seconds=config.send_policy.ack_timeout_seconds,
            ui_send_cooldown_ms=config.send_policy.ui_send_cooldown_ms,
        )
        self._prepare_task: Optional[asyncio.Task[None]] = None

    def _build_driver(self, config: BridgeConfig) -> PlatformDriver:
        dtype = config.driver.type.lower()
        if dtype == "macos":
            return MacOSDriver(
                weflow_http_url=config.driver.macos.weflow_http_url,
                weflow_ws_url=config.driver.macos.weflow_ws_url,
                wechatbridge_url=config.driver.macos.wechatbridge_url,
                wechatbridge_token=config.driver.macos.wechatbridge_token,
                my_wxid=config.my_wxid,
                display_name=config.my_display_name,
                aliases=config.my_aliases or [config.my_display_name],
                subscribed_sessions=[b.session_id for b in config.sessions if b.allow_read],
                window_title_strict=config.driver.macos.window_title_strict,
            )
        if dtype == "windows":
            return WindowsDriver(
                read_backend=config.driver.windows.read_backend,
                wxexport_http_url=config.driver.windows.wxexport_http_url,
                wxexport_poll_interval_ms=config.driver.windows.wxexport_poll_interval_ms,
                chatlog_http_url=config.driver.windows.chatlog_http_url,
                chatlog_poll_interval_ms=config.driver.windows.chatlog_poll_interval_ms,
                sender_url=config.driver.windows.sender_url,
                sender_token=config.driver.windows.sender_token,
                my_wxid=config.my_wxid,
                display_name=config.my_display_name,
                aliases=config.my_aliases or [config.my_display_name],
                subscribed_sessions=[b.session_id for b in config.sessions if b.allow_read],
                window_title_strict=config.driver.windows.window_title_strict,
            )
        return SyntheticDriver(
            my_wxid=config.my_wxid,
            display_name=config.my_display_name,
            aliases=config.my_aliases or [config.my_display_name],
            bindings=config.sessions,
        )

    async def _resolve_session_bindings(self) -> None:
        """Resolve display-name placeholder group session_ids into exact ``@chatroom`` IDs."""
        bindings = self.guard.list_bindings()
        needs_resolve = [
            b
            for b in bindings
            if b.chat_type == ChatType.GROUP and not b.session_id.endswith("@chatroom")
        ]
        if not needs_resolve:
            return

        try:
            live_sessions = await self.driver.list_sessions(limit=200)
        except Exception as exc:
            logger.warning(
                "Could not query read backend to resolve display-name session_id; keeping configured bindings (%s)",
                exc,
            )
            return

        updated: list[SessionBinding] = []
        changed = False
        for b in bindings:
            if b.chat_type != ChatType.GROUP or b.session_id.endswith("@chatroom"):
                updated.append(b)
                continue
            target_name = (b.display_name or b.session_id).strip()
            matches = [
                s
                for s in live_sessions
                if str(s.get("username") or "").endswith("@chatroom")
                and str(s.get("displayName") or s.get("nickName") or "").strip() == target_name
            ]
            if len(matches) == 1:
                real_id = str(matches[0]["username"]).strip()
                logger.info("Resolved group session display_name %r -> %s", target_name, real_id)
                self.audit.log(
                    "session_resolved",
                    session_id=real_id,
                    decision="resolved",
                    extra={"configured_session_id": b.session_id, "display_name": target_name},
                )
                updated.append(b.model_copy(update={"session_id": real_id}))
                changed = True
            elif len(matches) > 1:
                logger.warning(
                    "Ambiguous group display_name %r matched %d sessions; keeping configured session_id — configure explicit @chatroom ID",
                    target_name,
                    len(matches),
                )
                updated.append(b)
            else:
                logger.warning(
                    "No exact session match for group display_name %r; keeping configured session_id",
                    target_name,
                )
                updated.append(b)

        if changed:
            validate_sessions(updated)
            self.guard.replace_bindings(updated)
            self.config.sessions = updated
            if hasattr(self.driver, "subscribed_sessions"):
                self.driver.subscribed_sessions = [b.session_id for b in updated if b.allow_read]

    async def _log_group_nicknames(self) -> None:
        """Non-fatal startup diagnostic logging whether self group nicknames can be queried."""
        my_wxid = (self.config.my_wxid or "").strip().lower()
        for binding in self.guard.list_bindings():
            if binding.chat_type != ChatType.GROUP or not binding.allow_read:
                continue
            try:
                members = await self.driver.get_group_members(binding.session_id)
            except Exception as exc:
                logger.debug("Group member check skipped for %s (%s)", binding.session_id, exc)
                continue
            found = any(
                bool(m.get("isSelf") or m.get("is_self"))
                or (
                    my_wxid
                    and any(
                        is_self_sender(str(m.get(k) or ""), my_wxid)
                        for k in ("platformId", "wxid", "username", "userName", "id")
                    )
                )
                for m in members
            )
            if found:
                logger.info("Startup group member check OK for %s (members=%d)", binding.session_id, len(members))
            else:
                logger.info(
                    "Startup group member check: self account not yet matched in %s (members=%d)",
                    binding.session_id,
                    len(members),
                )

    async def start(self) -> None:
        try:
            self.store.prune_old_records()
        except Exception as exc:
            logger.debug("Store startup prune skipped: %s", exc)
        await self.driver.start()
        await self._resolve_session_bindings()
        await self._log_group_nicknames()
        # Seed baseline cursors for allowlisted sessions when no cursor is persisted yet.
        for binding in self.guard.list_bindings():
            if not binding.allow_read or self.store.get_cursor(binding.session_id) is not None:
                continue
            try:
                recent = await self.driver.get_messages(binding.session_id, limit=1, offset=0)
                if recent:
                    self.store.seed_cursor_if_absent(recent[-1])
            except Exception:
                pass
        await self.driver.subscribe_events(self.handle_driver_message)

        prepare_fn = getattr(self.driver, "prepare_send_targets", None)
        if callable(prepare_fn):
            send_targets = [
                {"target": b.search_target, "expectedWindowTitle": b.resolved_window_title()}
                for b in self.guard.list_bindings()
                if b.allow_send
            ]
            if send_targets:
                async def _run_prepare() -> None:
                    try:
                        await prepare_fn(send_targets)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Background send-target preparation failed: %s", exc)

                self._prepare_task = asyncio.create_task(_run_prepare())

    async def stop(self) -> None:
        if self._prepare_task and not self._prepare_task.done():
            self._prepare_task.cancel()
            try:
                await self._prepare_task
            except asyncio.CancelledError:
                pass
            self._prepare_task = None
        await self.send_queue.shutdown()
        await self.driver.stop()
        self.store.close()

    async def handle_driver_message(self, msg: NormalizedMessage) -> None:
        binding = self.guard.get_binding(msg.session_id)
        if not binding or not binding.allow_read:
            return

        if msg.is_self:
            # Always match outbound echo first; never forward self messages as inbound user turns.
            await self.send_queue.on_self_message_echo(msg)
            self.store.accept_inbound_message(msg)
            return

        if not self.store.accept_inbound_message(msg):
            self.audit.log(
                "inbound_deduped",
                session_id=msg.session_id,
                sender_id=msg.sender_id,
                decision="dropped",
                extra={"platform_message_id": msg.platform_message_id},
            )
            return

        self.audit.log(
            "inbound_received",
            session_id=msg.session_id,
            sender_id=msg.sender_id,
            decision="accepted",
            extra={"platform_message_id": msg.platform_message_id},
        )
        await self.event_bus.publish("new_message", msg.model_dump(mode="json"))


def create_app(config: Optional[BridgeConfig] = None, driver: Optional[PlatformDriver] = None) -> FastAPI:
    cfg = config or load_bridge_config()
    allow_insecure = os.getenv("WCHAT_ALLOW_INSECURE_NO_AUTH", "").strip().lower() in {"1", "true", "yes"}
    if cfg.driver.type.lower() != "synthetic" and not cfg.api_token.strip() and not allow_insecure:
        raise RuntimeError(
            "BRIDGE_API_TOKEN must be configured for non-synthetic drivers "
            "(set WCHAT_ALLOW_INSECURE_NO_AUTH=true only for local debugging)"
        )
    runtime = BridgeRuntime(cfg, driver=driver)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.runtime = runtime
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(title="WeChat Bridge Core", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(GuardError)
    async def _guard_error_handler(_request, exc: GuardError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error_code": exc.error_code, "detail": exc.message},
        )

    def require_token(x_bridge_token: Optional[str] = Header(default=None, alias="X-Bridge-Token")) -> None:
        expected = cfg.api_token
        if not expected:
            return
        if not x_bridge_token or not hmac.compare_digest(x_bridge_token, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing X-Bridge-Token")

    @app.get("/v1/health")
    async def health() -> dict[str, Any]:
        status = await runtime.driver.get_account_status()
        return {
            "status": "ok",
            "platform": status.platform,
            "online": status.online,
            "kill_switch_active": runtime.guard.kill_switch_active,
            "max_event_seq": runtime.store.get_max_event_seq(),
        }

    @app.get("/v1/account", dependencies=[Depends(require_token)])
    async def get_account() -> dict[str, Any]:
        status = await runtime.driver.get_account_status()
        status.kill_switch_active = runtime.guard.kill_switch_active
        return status.model_dump(mode="json")

    @app.get("/v1/sessions", dependencies=[Depends(require_token)])
    async def list_sessions(
        keyword: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        kw = keyword.lower().strip()
        items = []
        for b in runtime.guard.list_bindings():
            if not b.allow_read:
                continue
            if kw and kw not in b.session_id.lower() and kw not in b.display_name.lower():
                continue
            items.append(b.model_dump(mode="json"))
        return {"count": len(items[:limit]), "sessions": items[:limit]}

    @app.get("/v1/sessions/{session_id}/messages", dependencies=[Depends(require_token)])
    async def get_messages(
        session_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        keyword: str = "",
    ) -> dict[str, Any]:
        runtime.guard.require_read(session_id)
        msgs = await runtime.driver.get_messages(session_id, limit=limit, offset=offset)
        if keyword:
            kw = keyword.lower()
            msgs = [m for m in msgs if kw in m.content.lower() or kw in (m.sender_name or "").lower()]
        return {
            "session_id": session_id,
            "count": len(msgs),
            "messages": [m.model_dump(mode="json") for m in msgs],
        }

    @app.get("/v1/sessions/{session_id}/members", dependencies=[Depends(require_token)])
    async def get_members(session_id: str) -> dict[str, Any]:
        runtime.guard.require_read(session_id)
        members = await runtime.driver.get_group_members(session_id)
        return {"session_id": session_id, "count": len(members), "members": members}

    @app.get("/v1/contacts", dependencies=[Depends(require_token)])
    async def list_contacts(
        keyword: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        allowed_ids = {b.session_id for b in runtime.guard.list_bindings() if b.allow_read}
        if not allowed_ids:
            return {"count": 0, "contacts": []}
        fetch_limit = min(max(limit, len(allowed_ids) * 5), 500)
        contacts = await runtime.driver.list_contacts(keyword=keyword, limit=fetch_limit)
        filtered = [
            c
            for c in contacts
            if str(c.get("username") or c.get("userName") or c.get("wxid") or "").strip() in allowed_ids
        ][:limit]
        return {"count": len(filtered), "contacts": filtered}

    @app.post("/v1/messages/send-text", dependencies=[Depends(require_token)])
    async def send_text(req: SendTextRequest, wait_ack: bool = True) -> DeliveryRecord:
        return await runtime.send_queue.submit_text(req, wait_ack=wait_ack)

    @app.post("/v1/messages/send-file", dependencies=[Depends(require_token)])
    async def send_file(req: SendFileRequest) -> dict[str, Any]:
        runtime.guard.require_send(req.session_id)
        runtime.guard.validate_file_path(req.file_path)
        raise HTTPException(status_code=501, detail="send-file is scheduled for P1")

    @app.get("/v1/deliveries/{delivery_id}", dependencies=[Depends(require_token)])
    async def get_delivery(delivery_id: str) -> DeliveryRecord:
        rec = runtime.store.get_delivery(delivery_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Delivery not found")
        return rec

    @app.post("/v1/admin/kill-switch", dependencies=[Depends(require_token)])
    async def set_kill_switch(req: KillSwitchRequest) -> dict[str, Any]:
        runtime.guard.set_kill_switch(req.active, req.reason)
        runtime.audit.log("kill_switch", decision="paused" if req.active else "resumed", reason=req.reason)
        await runtime.event_bus.publish(
            "status_change",
            {"kill_switch_active": req.active, "reason": req.reason},
        )
        return {"kill_switch_active": runtime.guard.kill_switch_active, "reason": runtime.guard.kill_switch_reason}

    @app.post("/v1/synthetic/inject", dependencies=[Depends(require_token)])
    async def synthetic_inject(msg: NormalizedMessage) -> dict[str, Any]:
        if not isinstance(runtime.driver, SyntheticDriver):
            raise HTTPException(status_code=400, detail="Only available with synthetic driver")
        await runtime.driver.inject_message(msg)
        return {"status": "injected"}

    @app.websocket("/v1/events")
    async def events_ws(
        ws: WebSocket,
        after_seq: int = Query(default=-1),
        token: Optional[str] = Query(default=None),
    ):
        expected = cfg.api_token
        provided = ws.headers.get("x-bridge-token") or token
        if expected and (not provided or not hmac.compare_digest(provided, expected)):
            await ws.close(code=4401)
            return
        await runtime.event_bus.register(ws, after_seq=after_seq)
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            await runtime.event_bus.unregister(ws)

    return app
