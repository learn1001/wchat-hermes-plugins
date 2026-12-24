from __future__ import annotations

import base64
import ctypes
import struct
import sys
import threading
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from bridge_core.app import create_app
from bridge_core.config import BridgeConfig, DriverConfig, SendPolicyConfig, ServerConfig
from bridge_core.drivers.linux import LinuxDriver
from bridge_core.drivers.macos import MacOSDriver
from bridge_core.drivers.windows import WindowsDriver
from bridge_core.models import ChatType, SessionBinding
from linux_sender.backend import LinuxDesktopState
from linux_sender.backend import TitleVerifyResult as LinuxTitleVerifyResult
from linux_sender.backend import X11Backend
from linux_sender.server import create_sender_app as create_linux_sender_app
from windows_sender.backend import (
    DesktopState,
    DetachedFocusResult,
    PrePasteGuardError,
    SendContext,
    TitleVerifyResult,
    Win32UIABackend,
    _CF_HDROP,
    _build_hdrop_payload,
    _configure_win32_prototypes,
)
from windows_sender.executor import execute_windows_send_file
from wxexport_reader.models import ReaderHealth

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _install_hermes_stubs() -> None:
    if "gateway.platforms.base" in sys.modules:
        return
    gw_pkg = types.ModuleType("gateway")
    gw_cfg = types.ModuleType("gateway.config")
    gw_plat = types.ModuleType("gateway.platforms")
    gw_base = types.ModuleType("gateway.platforms.base")
    gw_evt = types.ModuleType("gateway.platforms.event")

    class Platform(str):
        pass

    class PlatformConfig:
        def __init__(self, extra=None):
            self.extra = extra or {}

    class SendResult:
        def __init__(self, success: bool, message_id=None, error=None, raw_response=None, retryable=False, error_kind=None, link_fallback=False):
            self.success = success
            self.message_id = message_id
            self.error = error
            self.raw_response = raw_response
            self.retryable = retryable
            self.error_kind = error_kind
            self.link_fallback = link_fallback

    class BasePlatformAdapter:
        def __init__(self, config, platform):
            self.config = config
            self.platform = platform
            self.name = str(platform)

        def _mark_connected(self):
            pass

        def _mark_disconnected(self):
            pass

        async def send_image(self, chat_id: str, image_url: str, caption=None, reply_to=None, metadata=None):
            res = await self.send(chat_id, f"{caption}\n{image_url}" if caption else image_url, reply_to=reply_to, metadata=metadata)
            res.link_fallback = True
            return res

    class MessageType:
        TEXT = "text"

    class MessageEvent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    gw_cfg.Platform = Platform
    gw_cfg.PlatformConfig = PlatformConfig
    gw_base.BasePlatformAdapter = BasePlatformAdapter
    gw_base.SendResult = SendResult
    gw_evt.MessageEvent = MessageEvent
    gw_evt.MessageType = MessageType
    sys.modules["gateway"] = gw_pkg
    sys.modules["gateway.config"] = gw_cfg
    sys.modules["gateway.platforms"] = gw_plat
    sys.modules["gateway.platforms.base"] = gw_base
    sys.modules["gateway.platforms.event"] = gw_evt


def _make_bridge_config(tmp_path: Path, *, allow_file_roots: list[str] | None = None, ack_timeout: float = 1.5) -> BridgeConfig:
    return BridgeConfig(
        server=ServerConfig(
            db_path=str(tmp_path / "bridge.db"),
            audit_log_dir=str(tmp_path / "audit"),
        ),
        driver=DriverConfig(type="synthetic"),
        send_policy=SendPolicyConfig(
            ack_timeout_seconds=ack_timeout,
            ui_send_cooldown_ms=0,
            allow_file_roots=allow_file_roots or [],
        ),
        sessions=[
            SessionBinding(
                session_id="555000@chatroom",
                chat_type=ChatType.GROUP,
                display_name="图片测试群",
                search_target="图片测试群",
                expected_window_title="图片测试群",
                allow_read=True,
                allow_send=True,
            ),
        ],
        api_token="img_secret_token",
    )


def test_bridge_core_send_file_path_guard_base64_staging_echo_and_idempotency(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_img = tmp_path / "outside.png"
    outside_img.write_bytes(_PNG_1X1)
    allowed_img = allowed_dir / "chart.png"
    allowed_img.write_bytes(_PNG_1X1)

    cfg = _make_bridge_config(tmp_path, allow_file_roots=[str(allowed_dir)])
    app = create_app(cfg)
    headers = {"X-Bridge-Token": "img_secret_token"}

    with TestClient(app) as client:
        # 1. file_path outside allow_file_roots -> 403 FORBIDDEN_FILE_PATH
        r_forbid = client.post(
            "/v1/messages/send-file",
            headers=headers,
            json={
                "session_id": "555000@chatroom",
                "file_path": str(outside_img),
                "idempotency_key": "file_forbid_0001",
            },
        )
        assert r_forbid.status_code == 403
        assert r_forbid.json()["error_code"] == "FORBIDDEN_FILE_PATH"

        # 2. file_path inside allow_file_roots -> confirmed via IMAGE self-echo
        r_ok = client.post(
            "/v1/messages/send-file",
            headers=headers,
            json={
                "session_id": "555000@chatroom",
                "file_path": str(allowed_img),
                "idempotency_key": "file_path_ok_0001",
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["kind"] == "file"
        assert body["state"] == "confirmed"
        assert body["content_hash"] == "media:image"
        assert "[image] chart.png" in body["content_preview"]
        assert allowed_img.exists()  # caller's original file is never deleted

        # 3. Idempotent retry returns the same confirmed record without re-sending
        before_count = len(app.state.runtime.driver.sent_calls)
        r_dup = client.post(
            "/v1/messages/send-file",
            headers=headers,
            json={
                "session_id": "555000@chatroom",
                "file_path": str(allowed_img),
                "idempotency_key": "file_path_ok_0001",
            },
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["delivery_id"] == body["delivery_id"]
        assert len(app.state.runtime.driver.sent_calls) == before_count

        # 4. content_base64 upload stages into outbound_media, confirms, and cleans up staged file
        r_b64 = client.post(
            "/v1/messages/send-file",
            headers=headers,
            json={
                "session_id": "555000@chatroom",
                "content_base64": base64.b64encode(_PNG_1X1).decode("ascii"),
                "filename": "../../evil/poster.png",
                "media_type": "image",
                "idempotency_key": "file_b64_ok_0001",
            },
        )
        assert r_b64.status_code == 200
        b64_body = r_b64.json()
        assert b64_body["state"] == "confirmed"
        assert "poster.png" in b64_body["content_preview"]
        assert ".." not in b64_body["content_preview"]
        stage_dir = tmp_path / "outbound_media"
        assert list(stage_dir.glob("*")) == []  # staged temp file cleaned up after send

        # 5. Document (non-image) confirmed via FILE self-echo
        r_doc = client.post(
            "/v1/messages/send-file",
            headers=headers,
            json={
                "session_id": "555000@chatroom",
                "content_base64": base64.b64encode(b"%PDF-1.4\nhello").decode("ascii"),
                "filename": "report.pdf",
                "media_type": "file",
                "idempotency_key": "file_doc_ok_0001",
            },
        )
        assert r_doc.status_code == 200
        assert r_doc.json()["state"] == "confirmed"
        assert r_doc.json()["content_hash"] == "media:file"

        # 6. Drop echo -> transitions to UNKNOWN (no auto-retry)
        app.state.runtime.driver.send_mode = "drop_echo"
        app.state.runtime.send_queue._ack_timeout_seconds = 0.2
        r_unk = client.post(
            "/v1/messages/send-file",
            headers=headers,
            json={
                "session_id": "555000@chatroom",
                "content_base64": base64.b64encode(_PNG_1X1).decode("ascii"),
                "filename": "timeout.png",
                "media_type": "image",
                "idempotency_key": "file_unk_0001",
            },
        )
        assert r_unk.status_code == 200
        assert r_unk.json()["state"] == "unknown"
        assert r_unk.json()["error_code"] == "ACK_TIMEOUT"


def test_windows_hdrop_clipboard_executor_and_driver_send_file(tmp_path: Path) -> None:
    img = tmp_path / "cat.png"
    img.write_bytes(_PNG_1X1)

    # 1. Verify DROPFILES CF_HDROP binary format (pFiles=20, fWide=1, UTF-16LE + double NUL)
    payload = _build_hdrop_payload([str(img)])
    p_files, pt_x, pt_y, f_nc, f_wide = struct.unpack("<5I", payload[:20])
    assert (p_files, pt_x, pt_y, f_nc, f_wide) == (20, 0, 0, 0, 1)
    assert payload[20:] == str(img).encode("utf-16-le") + b"\x00\x00\x00\x00"

    # 2. Verify _set_clipboard_file writes CF_HDROP (15) with 64-bit HGLOBAL
    class _Fn:
        def __init__(self, impl):
            self._impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._impl(*args)

    buf = ctypes.create_string_buffer(2048)
    real_addr = ctypes.addressof(buf)
    high_h = 0x00000123456789A0
    seen: dict[str, Any] = {}

    class _K32:
        GlobalAlloc = _Fn(lambda flags, size: high_h)
        GlobalLock = _Fn(lambda h: real_addr)
        GlobalUnlock = _Fn(lambda h: 1)
        GlobalFree = _Fn(lambda h: None)

    class _U32:
        OpenClipboard = _Fn(lambda hwnd: 1)
        EmptyClipboard = _Fn(lambda: 1)
        SetClipboardData = _Fn(lambda fmt, h: seen.update(fmt=fmt, h=h) or h)
        CloseClipboard = _Fn(lambda: 1)
        OpenInputDesktop = _Fn(lambda *a: 1)
        CloseDesktop = _Fn(lambda *a: 1)
        GetUserObjectInformationW = _Fn(lambda *a: 1)
        GetForegroundWindow = _Fn(lambda: 1)
        IsIconic = _Fn(lambda *a: 0)
        IsWindowVisible = _Fn(lambda *a: 1)
        ShowWindow = _Fn(lambda *a: 1)
        GetWindowRect = _Fn(lambda *a: 1)
        GetWindowDC = _Fn(lambda *a: 1)
        GetDC = _Fn(lambda *a: 1)
        ReleaseDC = _Fn(lambda *a: 1)
        PrintWindow = _Fn(lambda *a: 1)

    u32, k32 = _U32(), _K32()
    _configure_win32_prototypes(u32, k32)
    b = object.__new__(Win32UIABackend)
    b._user32 = u32
    b._kernel32 = k32
    b._thread_state = threading.local()
    b._set_clipboard_file(str(img))
    assert seen["fmt"] == _CF_HDROP
    assert seen["h"] == high_h

    # 3. execute_windows_send_file + WindowsDriver.verify_and_send_file
    class _FakeWinBackend:
        def __init__(self) -> None:
            self.files_sent: list[tuple[str, int]] = []

        def check_desktop_state(self) -> DesktopState:
            return DesktopState(desktop_locked=False, interactive=True, wechat_running=True, detail="Default")

        @contextmanager
        def ui_session(self):
            yield SendContext()

        def try_focus_detached_chat_detail(self, title: str) -> DetachedFocusResult:
            return DetachedFocusResult(found=True, focused=True, hwnd=7788, actual_foreground_hwnd=7788)

        def verify_detached_chat_title_detail(self, title: str, *, expected_hwnd: int = 0) -> TitleVerifyResult:
            return TitleVerifyResult(verified=True, method="detached_window", hwnd=expected_hwnd)

        def focus_detached_composer(self, *, expected_hwnd: int = 0) -> bool:
            return True

        def paste_and_send_file(self, file_path: str, *, expected_hwnd: int = 0) -> None:
            if file_path.endswith("lost.png"):
                raise PrePasteGuardError("WECHAT_NOT_FOREGROUND", "Lost focus before paste")
            self.files_sent.append((file_path, expected_hwnd))

    fb = _FakeWinBackend()
    sc, body = execute_windows_send_file(
        fb,
        target="图片测试群",
        file_path=str(img),
        expected_window_title="图片测试群",
    )
    assert sc == 200 and body["executed"] is True and body["route"] == "detached_window"
    assert fb.files_sent == [(str(img), 7788)]

    sc_lost, body_lost = execute_windows_send_file(
        fb,
        target="图片测试群",
        file_path=str(tmp_path / "lost.png"),
        expected_window_title="图片测试群",
    )
    assert sc_lost == 422 and body_lost["error_code"] == "WECHAT_NOT_FOREGROUND"

    class _ReadyReader:
        def health(self) -> ReaderHealth:
            return ReaderHealth(status="ok", wxid="wxid_bot", self_wxid="wxid_bot", wechat_running=True, database_ready=True)

        def close(self) -> None:
            pass

    driver = WindowsDriver(reader_backend=_ReadyReader(), sender_backend=fb)  # type: ignore[arg-type]

    async def _run_win_driver() -> None:
        status = await driver.get_account_status()
        assert status.capabilities["send_file"] is True
        out = await driver.verify_and_send_file("555000@chatroom", "图片测试群", "图片测试群", str(img))
        assert out.executed is True

    import asyncio

    asyncio.run(_run_win_driver())


def test_linux_and_macos_drivers_send_file(tmp_path: Path) -> None:
    img = tmp_path / "snap.png"
    img.write_bytes(_PNG_1X1)
    doc = tmp_path / "notes.pdf"
    doc.write_bytes(b"%PDF-1.4")

    # 1. Linux X11DesktopBackend._set_clipboard_file uses image/png vs text/uri-list
    cmds: list[tuple[list[str], str | None]] = []

    class _FakeRun:
        def __init__(self, rc=0):
            self.returncode = rc
            self.stdout = ""
            self.stderr = ""

    xb = object.__new__(X11Backend)
    xb._thread_state = threading.local()
    xb._run_x11 = lambda args, input_text=None, timeout=3.0: (cmds.append((list(args), input_text)) or _FakeRun(0))  # type: ignore[method-assign]
    xb._set_clipboard_file(str(img))
    xb._set_clipboard_file(str(doc))
    assert cmds[0][0][:6] == ["xclip", "-selection", "clipboard", "-t", "image/png", "-i"]
    assert cmds[1][0] == ["xclip", "-i", "-selection", "clipboard", "-t", "text/uri-list"]
    assert (cmds[1][1] or "").startswith("file://")

    # 2. Linux sender HTTP /send-file + LinuxDriver.verify_and_send_file
    class _FakeLinuxBackend:
        def __init__(self) -> None:
            self.files: list[str] = []

        def check_desktop_state(self) -> LinuxDesktopState:
            return LinuxDesktopState(desktop_locked=False, interactive=True, wechat_running=True, display=":0", detail="ok")

        def focus_wechat(self) -> bool:
            return True

        def search_and_open_chat(self, target: str) -> None:
            pass

        def verify_active_chat_title_detail(self, title: str) -> LinuxTitleVerifyResult:
            return LinuxTitleVerifyResult(verified=True, method="header_ocr")

        def verify_active_chat_title(self, title: str) -> bool:
            return True

        def paste_and_send_text(self, text: str) -> None:
            pass

        def paste_and_send_file(self, file_path: str) -> None:
            self.files.append(file_path)

    lb = _FakeLinuxBackend()
    sender_app = create_linux_sender_app(lb, api_token="lin_tok", require_expected_title=True)  # type: ignore[arg-type]

    async def _run_linux_and_macos() -> None:
        transport = httpx.ASGITransport(app=sender_app)
        ld = LinuxDriver(sender_url="http://linux-sender", sender_token="lin_tok", http_transport=transport)
        try:
            out = await ld.verify_and_send_file("555000@chatroom", "图片测试群", "图片测试群", str(img))
            assert out.executed is True
            assert lb.files == [str(img)]
        finally:
            await ld.stop()

        # 3. MacOSDriver.verify_and_send_file sends resolved path in text to WeChatBridge
        mac_seen: list[dict[str, Any]] = []

        def _mac_handler(request: httpx.Request) -> httpx.Response:
            import json

            mac_seen.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, text="OK: SENT")

        md = MacOSDriver(
            weflow_http_url="http://weflow",
            weflow_ws_url="ws://weflow/ws",
            wechatbridge_url="http://wechatbridge",
            my_wxid="wxid_bot",
        )
        await md._http.aclose()
        md._http = httpx.AsyncClient(transport=httpx.MockTransport(_mac_handler))
        try:
            mout = await md.verify_and_send_file("555000@chatroom", "图片测试群", "图片测试群", str(img))
            assert mout.executed is True
            assert mac_seen[0]["text"] == str(img.resolve())
            assert mac_seen[0]["expectedWindowTitle"] == "图片测试群"
        finally:
            await md.stop()

    import asyncio

    asyncio.run(_run_linux_and_macos())


@pytest.mark.asyncio
async def test_hermes_plugin_send_image_file_document_and_standalone(tmp_path: Path) -> None:
    _install_hermes_stubs()
    from hermes_plugin.weixin_bridge.adapter import WeixinBridgeAdapter, _standalone_send
    from hermes_plugin.weixin_bridge.bridge_client import BridgeClient
    from hermes_plugin.weixin_bridge.intent_gate import GroupIntentGate, TypeSafeIntentClient

    img = tmp_path / "beauty.png"
    img.write_bytes(_PNG_1X1)
    doc = tmp_path / "summary.txt"
    doc.write_text("hello report", encoding="utf-8")

    cfg = _make_bridge_config(tmp_path)
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        bc = BridgeClient(base_url="http://bridge.local", token="img_secret_token", transport=transport)
        pconf = sys.modules["gateway.config"].PlatformConfig(
            extra={"bridge_url": "http://bridge.local", "bridge_token": "img_secret_token"}
        )
        gate = GroupIntentGate(typesafe_client=TypeSafeIntentClient(api_key=""))
        adapter = WeixinBridgeAdapter(pconf, bridge_client=bc, intent_gate=gate)

        try:
            # 1. send_image_file with caption sends image then caption text and records assistant context
            res = await adapter.send_image_file("555000@chatroom", str(img), caption="这是生成的图")
            assert res.success is True
            calls = app.state.runtime.driver.sent_calls
            assert len(calls) == 2
            assert calls[0]["kind"] == "file"
            assert calls[0]["filename"].endswith("beauty.png")
            assert calls[1]["text"] == "这是生成的图"

            # 2. send_image with local path delegates to send_image_file
            res_local = await adapter.send_image("555000@chatroom", str(img))
            assert res_local.success is True
            assert app.state.runtime.driver.sent_calls[-1]["kind"] == "file"

            # 3. send_document with custom filename
            res_doc = await adapter.send_document("555000@chatroom", str(doc), file_name="周报.txt")
            assert res_doc.success is True
            assert app.state.runtime.driver.sent_calls[-1]["kind"] == "file"

            # 4. Missing file returns non-retryable failure without calling driver
            before = len(app.state.runtime.driver.sent_calls)
            res_miss = await adapter.send_image_file("555000@chatroom", str(tmp_path / "nope.png"))
            assert res_miss.success is False
            assert res_miss.retryable is False
            assert len(app.state.runtime.driver.sent_calls) == before
        finally:
            await adapter.disconnect()

    # 5. _standalone_send with media_files sends file + text
    class _FakeStandaloneClient:
        sent_files: list[dict[str, Any]] = []
        sent_texts: list[tuple[str, str]] = []

        def __init__(self, **kwargs):
            pass

        async def send_file(self, session_id: str, **kwargs):
            self.sent_files.append({"session_id": session_id, **kwargs})
            return {"state": "confirmed", "platform_message_id": "msg_img_1"}

        async def send_text(self, session_id: str, text: str, **kwargs):
            self.sent_texts.append((session_id, text))
            return {"state": "confirmed", "platform_message_id": "msg_txt_1"}

        async def aclose(self):
            pass

    import hermes_plugin.weixin_bridge.adapter as adapter_mod

    orig_bc = adapter_mod.BridgeClient
    adapter_mod.BridgeClient = _FakeStandaloneClient  # type: ignore[misc]
    try:
        pconf2 = sys.modules["gateway.config"].PlatformConfig(
            extra={"bridge_url": "http://bridge.local", "bridge_token": "tok"}
        )
        out = await _standalone_send(pconf2, "555000@chatroom", "附带说明", media_files=[str(img)])
        assert out["success"] is True
        assert len(_FakeStandaloneClient.sent_files) == 1
        assert _FakeStandaloneClient.sent_files[0]["filename"] == "beauty.png"
        assert _FakeStandaloneClient.sent_texts == [("555000@chatroom", "附带说明")]
    finally:
        adapter_mod.BridgeClient = orig_bc  # type: ignore[misc]
