from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Optional

from fastapi.testclient import TestClient

from linux_sender.backend import (
    CommandResult,
    DetachedFocusResult,
    LinuxDesktopState,
    OcrBox,
    PrePasteGuardError,
    SendContext,
    TitleVerifyResult,
    X11Backend,
    _compute_chat_header_rect,
    _compute_detached_input_click_point,
    _compute_main_input_click_point,
    _compute_session_sidebar_rect,
    _find_ocr_box_matching_popout_menu,
    _find_ocr_box_matching_title,
    _is_wechat_process_name,
    _is_wechat_wm_class,
    _matches_chat_header_title,
    _parse_mouse_location_shell,
    _parse_tesseract_tsv_boxes,
    _parse_window_geometry_shell,
    _parse_xprop_output,
)
from linux_sender.server import create_sender_app


def test_x11_parsers_geometry_and_process_ownership_helpers() -> None:
    props = _parse_xprop_output(
        '_NET_WM_PID(CARDINAL) = 4242\n'
        'WM_CLASS(STRING) = "wechat", "WeChat"\n'
        '_NET_WM_NAME(UTF8_STRING) = "机器人测试(5)"\n'
    )
    assert props == {"pid": 4242, "wm_class": "wechat WeChat", "title": "机器人测试(5)"}
    assert _is_wechat_wm_class(props["wm_class"]) is True
    assert _is_wechat_wm_class("firefox Navigator") is False
    assert _is_wechat_process_name("/opt/wechat/wechat") is True
    assert _is_wechat_process_name("weixin") is True
    assert _is_wechat_process_name("gnome-terminal-server") is False

    assert _matches_chat_header_title("机器人测试", "机器人测试") is True
    assert _matches_chat_header_title("机器人测试(5)", "机器人测试") is True
    assert _matches_chat_header_title("机器人测试2", "机器人测试") is False

    rect = _parse_window_geometry_shell("WINDOW=100\nX=100\nY=50\nWIDTH=1000\nHEIGHT=700\nSCREEN=0\n")
    assert rect == (100, 50, 1100, 750)
    assert _parse_mouse_location_shell("x:320\ny:240\nscreen:0\n") is None
    assert _parse_mouse_location_shell("X=320\nY=240\nSCREEN=0\n") == (320, 240)

    assert _compute_chat_header_rect(rect) is not None
    assert _compute_detached_input_click_point((100, 50, 700, 650)) is not None
    assert _compute_main_input_click_point(rect) is not None
    assert _compute_session_sidebar_rect(rect) is not None

    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t20\t40\t18\t95\t机器人\n"
        "5\t1\t1\t1\t1\t2\t55\t20\t35\t18\t94\t测试(5)\n"
        "5\t1\t2\t1\t1\t1\t10\t80\t90\t20\t96\t独立窗口显示\n"
    )
    boxes = _parse_tesseract_tsv_boxes(tsv)
    assert len(boxes) == 2
    assert _find_ocr_box_matching_title(boxes, "机器人测试") is not None
    assert _find_ocr_box_matching_popout_menu(boxes) is not None


def test_x11_backend_detached_window_flow_ownership_guard_and_restore() -> None:
    state: dict[str, Any] = {
        "active_wid": 1001,  # User's Firefox window
        "clipboard": "用户原本复制的Linux命令",
        "mouse": (400, 300),
        "allow_activate": True,
        "keys": [],
    }
    windows = {
        1001: {"pid": 101, "wm_class": '"firefox", "Navigator"', "title": "机器人测试", "geom": (0, 0, 1200, 800)},
        2001: {"pid": 202, "wm_class": '"wechat", "WeChat"', "title": "微信", "geom": (50, 50, 1000, 700)},
        2002: {"pid": 202, "wm_class": '"wechat", "WeChat"', "title": "机器人测试(5)", "geom": (200, 100, 620, 600)},
    }
    procs = {101: "firefox", 202: "wechat"}

    def fake_runner(cmd: list[str], *, input_text: Optional[str] = None, timeout: float = 5.0, env=None) -> CommandResult:
        _ = (timeout, env)
        if cmd[:2] == ["xprop", "-root"]:
            if "_NET_ACTIVE_WINDOW" in cmd:
                return CommandResult(0, f"_NET_ACTIVE_WINDOW(WINDOW): window id # {hex(state['active_wid'])}\n")
            if "_NET_CLIENT_LIST" in cmd:
                ids = ", ".join(hex(w) for w in windows)
                return CommandResult(0, f"_NET_CLIENT_LIST(WINDOW): window id # {ids}\n")
        if cmd[:2] == ["xprop", "-id"]:
            wid = int(cmd[2])
            info = windows.get(wid)
            if not info:
                return CommandResult(1, stderr="BadWindow")
            return CommandResult(
                0,
                f"_NET_WM_PID(CARDINAL) = {info['pid']}\n"
                f"WM_CLASS(STRING) = {info['wm_class']}\n"
                f'_NET_WM_NAME(UTF8_STRING) = "{info["title"]}"\n',
            )
        if cmd[:2] == ["xdotool", "getactivewindow"]:
            return CommandResult(0, f"{state['active_wid']}\n")
        if cmd[:2] == ["xdotool", "windowactivate"]:
            wid = int(cmd[-1])
            if state["allow_activate"]:
                state["active_wid"] = wid
                return CommandResult(0)
            return CommandResult(1, stderr="focus denied by WM")
        if cmd[:2] in (["xdotool", "windowmap"], ["xdotool", "windowraise"]):
            return CommandResult(0)
        if cmd[:2] == ["xdotool", "getwindowgeometry"]:
            wid = int(cmd[-1])
            x, y, w, h = windows[wid]["geom"]
            return CommandResult(0, f"WINDOW={wid}\nX={x}\nY={y}\nWIDTH={w}\nHEIGHT={h}\n")
        if cmd[:2] == ["xdotool", "getmouselocation"]:
            return CommandResult(0, f"X={state['mouse'][0]}\nY={state['mouse'][1]}\nSCREEN=0\n")
        if cmd[:2] == ["xdotool", "mousemove"]:
            state["mouse"] = (int(cmd[-2]), int(cmd[-1]))
            return CommandResult(0)
        if cmd[:2] == ["xdotool", "click"]:
            return CommandResult(0)
        if cmd[:2] == ["xdotool", "key"]:
            state["keys"].append(cmd[-1])
            return CommandResult(0)
        if cmd[:2] == ["xclip", "-o"]:
            return CommandResult(0, state["clipboard"])
        if cmd[:2] == ["xclip", "-i"]:
            state["clipboard"] = input_text or ""
            return CommandResult(0)
        if cmd[0] in ("xdg-screensaver", "gnome-screensaver-command"):
            return CommandResult(127, stderr="not installed")
        return CommandResult(0)

    backend = X11Backend(
        display=":1",
        search_delay_s=0.0,
        paste_delay_s=0.0,
        post_send_restore_delay_s=0.0,
        idle_threshold_ms=0,
        restore_focus=True,
        restore_clipboard=True,
        cmd_runner=fake_runner,
        proc_name_fn=lambda pid: procs.get(pid, ""),
    )

    with TestClient(create_sender_app(backend, api_token="lin_tok", require_expected_title=True)) as client:
        h = client.get("/health").json()
        assert h["status"] == "ok"
        assert h["display"] == ":1"
        # Firefox window titled '机器人测试' MUST NOT appear in detached_chat_windows!
        assert h["detached_chat_windows"] == ["机器人测试(5)"]

        # Unauthorized rejected
        assert client.post("/send", json={"target": "机器人测试", "text": "hi", "expectedWindowTitle": "机器人测试"}).status_code == 401

        # Authorized send routes directly to WeChat detached window 2002 (NOT Firefox 1001!) and restores focus/clipboard/cursor
        r = client.post(
            "/send",
            headers={"X-Sender-Token": "lin_tok"},
            json={"target": "机器人测试", "text": "Linux测试回复", "expectedWindowTitle": "机器人测试"},
        )
        assert r.status_code == 200
        assert r.json()["executed"] is True
        assert r.json()["route"] == "detached_window"
        assert state["keys"] == ["ctrl+v", "Return"]
        assert state["active_wid"] == 1001  # Restored back to user's Firefox!
        assert state["clipboard"] == "用户原本复制的Linux命令"  # Clipboard restored!
        assert state["mouse"] == (400, 300)  # Cursor restored!

        # When windowactivate fails, returns explicit 503 WECHAT_FOREGROUND_FAILED without pasting
        state["allow_activate"] = False
        state["keys"].clear()
        r_fail = client.post(
            "/send",
            headers={"X-Sender-Token": "lin_tok"},
            json={"target": "机器人测试", "text": "不应发出", "expectedWindowTitle": "机器人测试"},
        )
        assert r_fail.status_code == 503
        assert r_fail.json()["executed"] is False
        assert r_fail.json()["error_code"] == "WECHAT_FOREGROUND_FAILED"
        assert state["keys"] == []


def test_linux_sender_prepare_three_tier_routing_and_pre_paste_guard() -> None:
    class _FakeLinuxBackend:
        def __init__(self) -> None:
            self.state = LinuxDesktopState(desktop_locked=False, interactive=True, wechat_running=True, display=":0", detail="ok")
            self.detached: set[str] = set()
            self.active_title = "Linux测试群"
            self.opened_targets: list[str] = []
            self.pasted_texts: list[str] = []
            self.focused_main_composer = 0
            self.lose_focus_before_paste = False

        def check_desktop_state(self) -> LinuxDesktopState:
            return self.state

        @contextmanager
        def ui_session(self):
            yield SendContext()

        def prepare_detached_chat(self, target: str, expected_title: str) -> dict[str, Any]:
            self.detached.add(expected_title)
            return {"prepared": True, "route": "detached_created", "detail": "ok"}

        def try_focus_detached_chat_detail(self, expected_title: str) -> DetachedFocusResult:
            if expected_title in self.detached:
                return DetachedFocusResult(found=True, focused=True, wid=5002, actual_active_wid=5002)
            return DetachedFocusResult(found=False, focused=False)

        def verify_detached_chat_title_detail(self, expected_title: str, *, expected_wid: int = 0) -> TitleVerifyResult:
            return TitleVerifyResult(verified=(expected_title in self.detached), method="detached_window", wid=expected_wid)

        def focus_detached_composer(self, *, expected_wid: int = 0) -> bool:
            return True

        def focus_wechat(self) -> bool:
            return True

        def focus_main_composer(self, *, expected_wid: int = 0) -> bool:
            self.focused_main_composer += 1
            return True

        def search_and_open_chat(self, search_target: str) -> None:
            self.opened_targets.append(search_target)
            self.active_title = search_target

        def verify_active_chat_title_detail(self, expected_title: str, *, expected_wid: int = 0) -> TitleVerifyResult:
            return TitleVerifyResult(verified=(expected_title == self.active_title), method="header_ocr", wid=expected_wid)

        def verify_active_chat_title(self, expected_title: str) -> bool:
            return expected_title == self.active_title

        def paste_and_send_text(self, text: str, *, expected_wid: int = 0) -> None:
            if self.lose_focus_before_paste:
                raise PrePasteGuardError("WECHAT_NOT_FOREGROUND", "Lost foreground before Ctrl+V")
            self.pasted_texts.append(text)

    b = _FakeLinuxBackend()
    with TestClient(create_sender_app(b, require_expected_title=True, detached_only=False)) as client:
        # Tier 2: main window already on target -> main_window_direct without Ctrl+F
        r1 = client.post("/send", json={"target": "Linux测试群", "text": "直发", "expectedWindowTitle": "Linux测试群"})
        assert r1.status_code == 200 and r1.json()["route"] == "main_window_direct"
        assert b.opened_targets == []

        # Tier 3: different active chat -> main_window_search
        b.active_title = "另一个群"
        r2 = client.post("/send", json={"target": "Linux测试群", "text": "搜索发", "expectedWindowTitle": "Linux测试群"})
        assert r2.status_code == 200 and r2.json()["route"] == "main_window_search"
        assert b.opened_targets == ["Linux测试群"]

        # POST /prepare -> detached_created, then Tier 1 takes over
        rp = client.post("/prepare", json={"targets": [{"target": "Linux测试群", "expectedWindowTitle": "Linux测试群"}]})
        assert rp.status_code == 200 and rp.json()["prepared"] is True
        r3 = client.post("/send", json={"target": "Linux测试群", "text": "独立窗口发", "expectedWindowTitle": "Linux测试群"})
        assert r3.status_code == 200 and r3.json()["route"] == "detached_window"

        # PrePasteGuardError -> 422 executed=False
        b.lose_focus_before_paste = True
        r4 = client.post("/send", json={"target": "Linux测试群", "text": "失焦", "expectedWindowTitle": "Linux测试群"})
        assert r4.status_code == 422 and r4.json()["executed"] is False and r4.json()["error_code"] == "WECHAT_NOT_FOREGROUND"

    # detached_only=True rejects when no detached window exists
    b_only = _FakeLinuxBackend()
    with TestClient(create_sender_app(b_only, require_expected_title=True, detached_only=True)) as client_only:
        r_no = client_only.post("/send", json={"target": "Linux测试群", "text": "拒绝回退", "expectedWindowTitle": "Linux测试群"})
        assert r_no.status_code == 422 and r_no.json()["error_code"] == "DETACHED_WINDOW_NOT_FOUND"
        assert b_only.pasted_texts == []
