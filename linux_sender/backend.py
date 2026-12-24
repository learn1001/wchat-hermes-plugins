"""Linux X11 desktop state checks, process-verified window activation, Header OCR, and clipboard sender."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Protocol

logger = logging.getLogger(__name__)

_GROUP_COUNT_SUFFIX_RE = re.compile(r"^\s*[\(（]\s*\d+\s*[\)）]\s*$")
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_PAREN_SPACE_RE = re.compile(r"\s*([\(（])\s*(\d+)\s*([\)）])\s*$")
_WECHAT_PROCESS_NAMES = frozenset({"wechat", "weixin", "wechatappex"})
_WECHAT_WM_CLASS_HINTS = ("wechat", "weixin")
_MAIN_WECHAT_TITLES = frozenset({"微信", "WeChat", "Weixin"})
_POPOUT_MENU_KEYWORDS = ("独立窗口显示", "在独立窗口中打开", "独立窗口", "open in new window")


@dataclass(frozen=True)
class CommandResult:
    """Normalized subprocess result for injectable X11/OCR command execution."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[..., CommandResult]


def _default_cmd_runner(
    cmd: list[str],
    *,
    input_text: Optional[str] = None,
    timeout: float = 5.0,
    env: Optional[dict[str, str]] = None,
) -> CommandResult:
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
        return CommandResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
    except FileNotFoundError as exc:
        return CommandResult(returncode=127, stderr=str(exc))
    except subprocess.TimeoutExpired as exc:
        return CommandResult(returncode=124, stderr=f"Command timed out: {exc}")
    except Exception as exc:
        return CommandResult(returncode=1, stderr=str(exc))


@dataclass(frozen=True)
class LinuxDesktopState:
    """Snapshot of X11 display availability, lock-screen status, and WeChat window presence."""

    desktop_locked: bool
    interactive: bool
    wechat_running: bool
    display: str = ""
    detail: str = ""


@dataclass(frozen=True)
class TitleVerifyResult:
    """Structured outcome of active WeChat chat title verification."""

    verified: bool
    method: str = "none"  # "detached_window" | "header_ocr" | "none"
    error_code: Optional[str] = None
    detail: str = ""
    observed_titles: tuple[str, ...] = ()
    wid: int = 0


@dataclass(frozen=True)
class ForegroundFocusResult:
    """Structured outcome of activating a target X11 window ID into foreground."""

    ok: bool
    wid: int = 0
    actual_active_wid: int = 0
    error_code: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class DetachedFocusResult:
    """Structured outcome of locating and activating a detached WeChat chat window."""

    found: bool
    focused: bool
    wid: int = 0
    actual_active_wid: int = 0
    error_code: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class OcrBox:
    """Single OCR line with pixel bounding box relative to cropped image."""

    text: str
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.left + max(1, self.width // 2), self.top + max(1, self.height // 2)


@dataclass
class SendContext:
    """X11 desktop state captured before UI send so focus, cursor, and clipboard are restored afterward."""

    prev_active_wid: int = 0
    prev_cursor_pos: Optional[tuple[int, int]] = None
    clipboard_had_text: bool = False
    clipboard_text: Optional[str] = None
    cursor_moved: bool = False
    clipboard_modified: bool = False
    target_wid: int = 0


class PrePasteGuardError(RuntimeError):
    """Raised before Ctrl+V/Return executes when active window or WID pinning fails."""

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail


class LinuxDesktopBackend(Protocol):
    """Abstraction over Linux X11 desktop primitives for testability."""

    def check_desktop_state(self) -> LinuxDesktopState: ...

    def focus_wechat(self) -> bool: ...

    def search_and_open_chat(self, search_target: str) -> None: ...

    def verify_active_chat_title(self, expected_title: str) -> bool: ...

    def paste_and_send_text(self, text: str) -> None: ...


def _normalize_ocr_line(line: str) -> str:
    text = re.sub(r"\s+", " ", (line or "").strip())
    if not text:
        return ""
    text = _CJK_SPACE_RE.sub("", text)
    text = _PAREN_SPACE_RE.sub(r"\1\2\3", text)
    return text.strip()


def _matches_chat_header_title(candidate: str, expected: str) -> bool:
    """Exact chat title match, allowing only an optional trailing WeChat group member count '(12)'."""
    cand = (candidate or "").strip()
    exp = (expected or "").strip()
    if not cand or not exp:
        return False
    if cand == exp:
        return True
    if cand.startswith(exp):
        return bool(_GROUP_COUNT_SUFFIX_RE.match(cand[len(exp) :]))
    return False


def _match_header_ocr_lines(lines: list[str], expected: str) -> tuple[bool, list[str]]:
    exp = _normalize_ocr_line(expected)
    if not exp:
        return False, []
    normalized = [n for n in (_normalize_ocr_line(line) for line in lines) if n]
    for cand in normalized:
        if _matches_chat_header_title(cand, exp):
            return True, normalized
    return False, normalized


def _is_wechat_process_name(proc_name: str) -> bool:
    raw = (proc_name or "").strip().lower()
    if not raw:
        return False
    base = raw.replace("\\", "/").rsplit("/", 1)[-1]
    return base in _WECHAT_PROCESS_NAMES


def _is_wechat_wm_class(wm_class: str) -> bool:
    low = (wm_class or "").lower()
    return any(hint in low for hint in _WECHAT_WM_CLASS_HINTS)


def _parse_xprop_output(stdout: str) -> dict[str, Any]:
    """Extract PID, WM_CLASS, and UTF-8 window title from ``xprop`` output."""
    pid = 0
    wm_class = ""
    title = ""
    for line in (stdout or "").splitlines():
        s = line.strip()
        if s.startswith("_NET_WM_PID"):
            m = re.search(r"=\s*(\d+)", s)
            if m:
                pid = int(m.group(1))
        elif s.startswith("WM_CLASS"):
            parts = re.findall(r'"([^"]*)"', s)
            wm_class = " ".join(parts)
        elif s.startswith("_NET_WM_NAME") and "=" in s:
            m = re.search(r'=\s*"(.*)"$', s)
            if m and m.group(1).strip():
                title = m.group(1).strip()
        elif s.startswith("WM_NAME") and not title and "=" in s:
            m = re.search(r'=\s*"(.*)"$', s)
            if m and m.group(1).strip():
                title = m.group(1).strip()
    return {"pid": pid, "wm_class": wm_class, "title": title}


def _parse_window_geometry_shell(stdout: str) -> Optional[tuple[int, int, int, int]]:
    """Parse ``xdotool getwindowgeometry --shell`` output into ``(left, top, right, bottom)``."""
    kv: dict[str, int] = {}
    for line in (stdout or "").splitlines():
        if "=" in line:
            k, v = line.strip().split("=", 1)
            try:
                kv[k.strip().upper()] = int(v.strip())
            except ValueError:
                continue
    if not {"X", "Y", "WIDTH", "HEIGHT"} <= kv.keys():
        return None
    w, h = kv["WIDTH"], kv["HEIGHT"]
    if w <= 0 or h <= 0:
        return None
    return kv["X"], kv["Y"], kv["X"] + w, kv["Y"] + h


def _parse_mouse_location_shell(stdout: str) -> Optional[tuple[int, int]]:
    kv: dict[str, int] = {}
    for line in (stdout or "").splitlines():
        if "=" in line:
            k, v = line.strip().split("=", 1)
            try:
                kv[k.strip().upper()] = int(v.strip())
            except ValueError:
                continue
    if "X" in kv and "Y" in kv:
        return kv["X"], kv["Y"]
    return None


def _compute_chat_header_rect(win_coords: tuple[int, int, int, int]) -> Optional[tuple[int, int, int, int]]:
    w_left, w_top, w_right, w_bottom = win_coords
    width = w_right - w_left
    height = w_bottom - w_top
    if width < 320 or height < 200:
        return None
    crop_left = w_left + int(width * 0.28)
    crop_right = w_right - int(width * 0.08)
    crop_top = w_top + 6
    crop_bottom = w_top + min(96, max(56, int(height * 0.16)))
    if crop_right - crop_left < 40 or crop_bottom - crop_top < 20:
        return None
    return crop_left, crop_top, crop_right, crop_bottom


def _compute_detached_input_click_point(win_coords: tuple[int, int, int, int]) -> Optional[tuple[int, int]]:
    w_left, w_top, w_right, w_bottom = win_coords
    width = w_right - w_left
    height = w_bottom - w_top
    if width < 240 or height < 240:
        return None
    click_x = w_left + int(width * 0.35)
    click_y = w_bottom - max(52, min(90, int(height * 0.12)))
    if click_x <= w_left + 16 or click_x >= w_right - 16 or click_y <= w_top + 80 or click_y >= w_bottom - 20:
        return None
    return click_x, click_y


def _compute_main_input_click_point(win_coords: tuple[int, int, int, int]) -> Optional[tuple[int, int]]:
    w_left, w_top, w_right, w_bottom = win_coords
    width = w_right - w_left
    height = w_bottom - w_top
    if width < 480 or height < 300:
        return None
    click_x = w_left + int(width * 0.55)
    click_y = w_bottom - max(52, min(90, int(height * 0.12)))
    if click_x <= w_left + int(width * 0.30) or click_x >= w_right - 90 or click_y <= w_top + 120:
        return None
    return click_x, click_y


def _compute_session_sidebar_rect(win_coords: tuple[int, int, int, int]) -> Optional[tuple[int, int, int, int]]:
    w_left, w_top, w_right, w_bottom = win_coords
    width = w_right - w_left
    height = w_bottom - w_top
    if width < 480 or height < 300:
        return None
    crop_left = w_left + max(48, int(width * 0.055))
    crop_right = w_left + max(crop_left - w_left + 120, min(360, int(width * 0.32)))
    crop_top = w_top + 60
    crop_bottom = w_bottom - 16
    if crop_right - crop_left < 80 or crop_bottom - crop_top < 80:
        return None
    return crop_left, crop_top, crop_right, crop_bottom


def _parse_tesseract_tsv_boxes(tsv_text: str) -> list[OcrBox]:
    """Group ``tesseract --psm 6 tsv`` word rows into line-level ``OcrBox`` items."""
    lines_map: dict[tuple[int, int, int, int], list[tuple[int, int, int, int, str]]] = {}
    for row in (tsv_text or "").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        word = cols[11].strip()
        if not word:
            continue
        try:
            key = (int(cols[1]), int(cols[2]), int(cols[3]), int(cols[4]))
            left, top, width, height = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
        except ValueError:
            continue
        lines_map.setdefault(key, []).append((left, top, left + max(1, width), top + max(1, height), word))

    boxes: list[OcrBox] = []
    for words in lines_map.values():
        words.sort(key=lambda w: w[0])
        min_x = min(w[0] for w in words)
        min_y = min(w[1] for w in words)
        max_x = max(w[2] for w in words)
        max_y = max(w[3] for w in words)
        text = " ".join(w[4] for w in words).strip()
        if text:
            boxes.append(OcrBox(text=text, left=min_x, top=min_y, width=max(1, max_x - min_x), height=max(1, max_y - min_y)))
    return boxes


def _find_ocr_box_matching_title(boxes: list[OcrBox], expected_title: str) -> Optional[OcrBox]:
    exp = _normalize_ocr_line(expected_title)
    if not exp:
        return None
    for box in sorted(boxes, key=lambda b: (b.top, b.left)):
        cand = _normalize_ocr_line(box.text)
        if cand and _matches_chat_header_title(cand, exp):
            return box
    return None


def _find_ocr_box_matching_popout_menu(boxes: list[OcrBox]) -> Optional[OcrBox]:
    for box in boxes:
        norm = _normalize_ocr_line(box.text).lower()
        if any(kw in norm for kw in _POPOUT_MENU_KEYWORDS):
            return box
    return None


_RAPIDOCR_SINGLETON: Any = None
_RAPIDOCR_LOCK = threading.Lock()


def _ocr_boxes_via_rapidocr(png_bytes: bytes) -> Optional[list[OcrBox]]:
    global _RAPIDOCR_SINGLETON
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    except ImportError:
        return None
    with _RAPIDOCR_LOCK:
        if _RAPIDOCR_SINGLETON is None:
            _RAPIDOCR_SINGLETON = RapidOCR()
        result, _elapse = _RAPIDOCR_SINGLETON(png_bytes)
    if not result:
        return []
    boxes: list[OcrBox] = []
    for entry in result:
        if len(entry) < 2:
            continue
        pts, txt = entry[0], str(entry[1]).strip()
        if not txt or not pts:
            continue
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        left, top = int(min(xs)), int(min(ys))
        boxes.append(OcrBox(text=txt, left=left, top=top, width=max(1, int(max(xs) - left)), height=max(1, int(max(ys) - top))))
    return boxes


def _ocr_boxes_via_tesseract(
    png_bytes: bytes,
    *,
    cmd_runner: CommandRunner = _default_cmd_runner,
    lang: str = "chi_sim+eng",
) -> Optional[list[OcrBox]]:
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(prefix="wchat_x11_ocr_", suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_path = Path(tf.name)
        res = cmd_runner(
            ["tesseract", str(tmp_path), "stdout", "-l", lang, "--psm", "6", "tsv"],
            timeout=6.0,
        )
        if res.returncode != 0:
            # Fallback to default English/system langpack if chi_sim not installed
            res = cmd_runner(
                ["tesseract", str(tmp_path), "stdout", "--psm", "6", "tsv"],
                timeout=6.0,
            )
            if res.returncode != 0:
                return None
        return _parse_tesseract_tsv_boxes(res.stdout)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


class X11Backend:
    """Linux X11 WeChat sender using xdotool/xprop/xclip and local offline Header OCR."""

    def __init__(
        self,
        *,
        display: Optional[str] = None,
        search_delay_s: float = 0.25,
        paste_delay_s: float = 0.20,
        post_send_restore_delay_s: float = 0.08,
        idle_threshold_ms: int = 0,
        idle_wait_max_ms: int = 5000,
        restore_focus: bool = True,
        restore_clipboard: bool = True,
        cmd_runner: Optional[CommandRunner] = None,
        proc_name_fn: Optional[Callable[[int], str]] = None,
        capture_crop_fn: Optional[Callable[[tuple[int, int, int, int]], Optional[bytes]]] = None,
        boxed_ocr_fn: Optional[Callable[[bytes], Optional[list[OcrBox]]]] = None,
    ) -> None:
        self.display = (display if display is not None else os.getenv("DISPLAY", "")).strip() or ":0"
        self.search_delay_s = search_delay_s
        self.paste_delay_s = paste_delay_s
        self.post_send_restore_delay_s = max(0.0, post_send_restore_delay_s)
        self.idle_threshold_ms = max(0, int(idle_threshold_ms))
        self.idle_wait_max_ms = max(0, int(idle_wait_max_ms))
        self.restore_focus = bool(restore_focus)
        self.restore_clipboard = bool(restore_clipboard)
        self._run = cmd_runner or _default_cmd_runner
        self._proc_name_fn = proc_name_fn or self._read_proc_comm
        self._capture_crop_fn = capture_crop_fn or self._capture_screen_crop_png
        self._boxed_ocr_fn = boxed_ocr_fn or self._default_boxed_ocr
        self._thread_state = threading.local()

    def _x11_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.display:
            env["DISPLAY"] = self.display
        return env

    def _run_x11(self, cmd: list[str], *, input_text: Optional[str] = None, timeout: float = 5.0) -> CommandResult:
        return self._run(cmd, input_text=input_text, timeout=timeout, env=self._x11_env())

    @staticmethod
    def _read_proc_comm(pid: int) -> str:
        if pid <= 0:
            return ""
        for p in (Path(f"/proc/{pid}/comm"), Path(f"/proc/{pid}/cmdline")):
            try:
                raw = p.read_bytes().split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
                if raw:
                    return raw
            except OSError:
                continue
        return ""

    def _default_boxed_ocr(self, png_bytes: bytes) -> Optional[list[OcrBox]]:
        boxes = _ocr_boxes_via_rapidocr(png_bytes)
        if boxes is not None:
            return boxes
        return _ocr_boxes_via_tesseract(png_bytes, cmd_runner=self._run)

    def _get_active_send_context(self) -> Optional[SendContext]:
        ts = getattr(self, "_thread_state", None)
        return getattr(ts, "send_context", None) if ts is not None else None

    def _get_active_chat_wid(self) -> int:
        ts = getattr(self, "_thread_state", None)
        return int(getattr(ts, "active_chat_wid", 0) or 0) if ts is not None else 0

    def _set_active_chat_wid(self, wid: int, *, detached: bool = False) -> None:
        self._thread_state.active_chat_wid = int(wid or 0)
        self._thread_state.active_chat_detached = bool(detached)

    def _get_active_window_id(self) -> int:
        res = self._run_x11(["xdotool", "getactivewindow"])
        if res.returncode != 0:
            return 0
        try:
            return int(res.stdout.strip().splitlines()[0])
        except (IndexError, ValueError):
            return 0

    def _get_window_props(self, wid: int) -> dict[str, Any]:
        if wid <= 0:
            return {"pid": 0, "wm_class": "", "title": ""}
        res = self._run_x11(["xprop", "-id", str(wid), "_NET_WM_PID", "WM_CLASS", "_NET_WM_NAME", "WM_NAME"])
        if res.returncode != 0:
            return {"pid": 0, "wm_class": "", "title": ""}
        return _parse_xprop_output(res.stdout)

    def _is_wechat_window(self, wid: int, props: Optional[dict[str, Any]] = None) -> bool:
        info = props if props is not None else self._get_window_props(wid)
        if _is_wechat_wm_class(str(info.get("wm_class") or "")):
            return True
        pid = int(info.get("pid") or 0)
        if pid > 0 and _is_wechat_process_name(self._proc_name_fn(pid)):
            return True
        return False

    def _list_top_level_wids(self) -> list[int]:
        res = self._run_x11(["xprop", "-root", "_NET_CLIENT_LIST"])
        if res.returncode == 0 and "#" in res.stdout:
            rhs = res.stdout.split("#", 1)[1]
            out: list[int] = []
            for tok in re.findall(r"0x[0-9a-fA-F]+|\d+", rhs):
                try:
                    out.append(int(tok, 0))
                except ValueError:
                    continue
            if out:
                return out
        # Fallback: xdotool search for any WeChat-class window
        seen: list[int] = []
        for cls in ("wechat", "weixin", "WeChat"):
            r = self._run_x11(["xdotool", "search", "--onlyvisible", "--class", cls])
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    try:
                        w = int(line.strip())
                        if w not in seen:
                            seen.append(w)
                    except ValueError:
                        continue
        return seen

    def _find_wechat_main_wid(self) -> int:
        candidates: list[tuple[int, str]] = []
        for wid in self._list_top_level_wids():
            props = self._get_window_props(wid)
            if not self._is_wechat_window(wid, props):
                continue
            title = str(props.get("title") or "").strip()
            if title in _MAIN_WECHAT_TITLES:
                return wid
            candidates.append((wid, title))
        return candidates[0][0] if candidates else 0

    def _find_detached_chat_wid(self, expected_title: str) -> int:
        expected = (expected_title or "").strip()
        if not expected:
            return 0
        for wid in self._list_top_level_wids():
            props = self._get_window_props(wid)
            title = str(props.get("title") or "").strip()
            if not title or title in _MAIN_WECHAT_TITLES:
                continue
            if not _matches_chat_header_title(title, expected):
                continue
            if not self._is_wechat_window(wid, props):
                continue
            return wid
        return 0

    def list_detached_chat_titles(self) -> list[str]:
        titles: list[str] = []
        for wid in self._list_top_level_wids():
            props = self._get_window_props(wid)
            title = str(props.get("title") or "").strip()
            if not title or title in _MAIN_WECHAT_TITLES:
                continue
            if self._is_wechat_window(wid, props):
                titles.append(title)
        return list(dict.fromkeys(titles))

    def _is_screen_locked(self) -> tuple[bool, str]:
        # Check xdg-screensaver when installed (skip smoothly in headless Xvfb/Selkies containers)
        res = self._run_x11(["xdg-screensaver", "status"], timeout=2.0)
        if res.returncode == 0 and "enabled" in res.stdout.lower() and "active" in res.stdout.lower():
            return True, "xdg-screensaver is active (screen locked)"
        res_g = self._run_x11(["gnome-screensaver-command", "-q"], timeout=2.0)
        if res_g.returncode == 0 and "is active" in res_g.stdout.lower():
            return True, "gnome-screensaver is active (screen locked)"
        return False, ""

    def check_desktop_state(self) -> LinuxDesktopState:
        # Verify X11 display connectivity via xprop -root
        probe = self._run_x11(["xprop", "-root", "_NET_ACTIVE_WINDOW"], timeout=2.5)
        if probe.returncode != 0:
            return LinuxDesktopState(
                desktop_locked=True,
                interactive=False,
                wechat_running=False,
                display=self.display,
                detail=f"X11 display {self.display!r} unreachable: {probe.stderr.strip() or 'xprop failed'}",
            )
        locked, lock_detail = self._is_screen_locked()
        if locked:
            return LinuxDesktopState(
                desktop_locked=True,
                interactive=False,
                wechat_running=False,
                display=self.display,
                detail=lock_detail,
            )
        main_wid = self._find_wechat_main_wid()
        detached = self.list_detached_chat_titles()
        return LinuxDesktopState(
            desktop_locked=False,
            interactive=True,
            wechat_running=(main_wid > 0) or bool(detached),
            display=self.display,
            detail=f"X11 {self.display} interactive",
        )

    def wait_for_user_idle(
        self,
        *,
        idle_threshold_ms: Optional[int] = None,
        max_wait_ms: Optional[int] = None,
        poll_interval_s: float = 0.1,
    ) -> tuple[bool, int]:
        threshold = self.idle_threshold_ms if idle_threshold_ms is None else max(0, int(idle_threshold_ms))
        cap = self.idle_wait_max_ms if max_wait_ms is None else max(0, int(max_wait_ms))
        if threshold <= 0:
            return True, 0
        deadline = time.monotonic() + (cap / 1000.0)
        last_idle = 0
        while True:
            res = self._run_x11(["xprintidle"], timeout=1.5)
            if res.returncode != 0:
                # xprintidle optional (e.g. headless Selkies container) -> do not block sends
                return True, 0
            try:
                idle_ms = int(res.stdout.strip())
            except ValueError:
                return True, 0
            last_idle = idle_ms
            if idle_ms >= threshold:
                return True, idle_ms
            now = time.monotonic()
            if now >= deadline:
                return False, last_idle
            time.sleep(min(poll_interval_s, max(0.01, deadline - now)))

    def _read_clipboard_text(self) -> tuple[bool, Optional[str]]:
        for cmd in (["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"]):
            res = self._run_x11(cmd, timeout=2.0)
            if res.returncode == 0:
                return True, res.stdout
            if res.returncode != 127:
                # Tool exists but clipboard is empty or non-text
                return False, None
        return False, None

    def _set_clipboard_text(self, text: str, *, mark_modified: bool = True) -> None:
        last_err = ""
        for cmd in (["xclip", "-i", "-selection", "clipboard"], ["xsel", "-ib"]):
            res = self._run_x11(cmd, input_text=text, timeout=3.0)
            if res.returncode == 0:
                if mark_modified:
                    ctx = self._get_active_send_context()
                    if ctx is not None:
                        ctx.clipboard_modified = True
                return
            last_err = res.stderr.strip() or f"rc={res.returncode}"
        raise RuntimeError(f"Failed to set X11 clipboard (install xclip or xsel): {last_err}")

    def _set_clipboard_file(self, file_path: str, *, mark_modified: bool = True) -> None:
        resolved = Path(file_path).resolve()
        if not resolved.is_file():
            raise PrePasteGuardError("FILE_NOT_FOUND", f"File does not exist: {file_path}")
        image_mimes = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".bmp": "image/bmp",
            ".webp": "image/webp",
        }
        mime = image_mimes.get(resolved.suffix.lower())
        if mime:
            res = self._run_x11(
                ["xclip", "-selection", "clipboard", "-t", mime, "-i", str(resolved)],
                timeout=5.0,
            )
        else:
            res = self._run_x11(
                ["xclip", "-i", "-selection", "clipboard", "-t", "text/uri-list"],
                input_text=f"{resolved.as_uri()}\r\n",
                timeout=5.0,
            )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to set X11 clipboard file via xclip (rc={res.returncode}): {res.stderr.strip()}"
            )
        if mark_modified:
            ctx = self._get_active_send_context()
            if ctx is not None:
                ctx.clipboard_modified = True

    def capture_send_context(self) -> SendContext:
        ctx = SendContext()
        if self.restore_focus:
            ctx.prev_active_wid = self._get_active_window_id()
        mloc = self._run_x11(["xdotool", "getmouselocation", "--shell"], timeout=2.0)
        if mloc.returncode == 0:
            ctx.prev_cursor_pos = _parse_mouse_location_shell(mloc.stdout)
        if self.restore_clipboard:
            had_text, text_val = self._read_clipboard_text()
            ctx.clipboard_had_text = had_text
            ctx.clipboard_text = text_val
        return ctx

    def restore_send_context(self, ctx: Optional[SendContext]) -> None:
        if ctx is None:
            return
        if ctx.cursor_moved and ctx.prev_cursor_pos is not None:
            try:
                self._run_x11(["xdotool", "mousemove", str(ctx.prev_cursor_pos[0]), str(ctx.prev_cursor_pos[1])])
            except Exception:
                pass
        if self.restore_clipboard and ctx.clipboard_modified and ctx.clipboard_had_text and ctx.clipboard_text is not None:
            try:
                self._set_clipboard_text(ctx.clipboard_text, mark_modified=False)
            except Exception:
                pass
        if self.restore_focus and ctx.prev_active_wid and ctx.prev_active_wid != ctx.target_wid:
            try:
                self._run_x11(["xdotool", "windowactivate", "--sync", str(ctx.prev_active_wid)], timeout=2.0)
            except Exception:
                pass

    @contextmanager
    def ui_session(self) -> Iterator[SendContext]:
        ctx = self.capture_send_context()
        self._thread_state.send_context = ctx
        self._set_active_chat_wid(0, detached=False)
        try:
            yield ctx
        finally:
            self._thread_state.send_context = None
            self._set_active_chat_wid(0, detached=False)
            self.restore_send_context(ctx)

    def _activate_wid(self, wid: int, *, poll_attempts: int = 5, poll_sleep_s: float = 0.05) -> ForegroundFocusResult:
        if wid <= 0:
            return ForegroundFocusResult(
                ok=False,
                wid=0,
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="Target WeChat X11 window ID is invalid",
            )
        self._run_x11(["xdotool", "windowmap", str(wid)], timeout=2.0)
        act = self._run_x11(["xdotool", "windowactivate", "--sync", str(wid)], timeout=3.0)
        self._run_x11(["xdotool", "windowraise", str(wid)], timeout=2.0)

        actual = 0
        for idx in range(max(1, poll_attempts)):
            actual = self._get_active_window_id()
            if actual == wid:
                return ForegroundFocusResult(
                    ok=True,
                    wid=wid,
                    actual_active_wid=actual,
                    detail=f"Activated X11 window {wid}",
                )
            if idx + 1 < poll_attempts and poll_sleep_s > 0:
                time.sleep(poll_sleep_s)

        return ForegroundFocusResult(
            ok=False,
            wid=wid,
            actual_active_wid=actual,
            error_code="WECHAT_FOREGROUND_FAILED",
            detail=(
                f"xdotool windowactivate failed to foreground WeChat WID={wid} "
                f"(actual_active_wid={actual}, rc={act.returncode}, err={act.stderr.strip()[:120]})"
            ),
        )

    def _get_window_rect(self, wid: int) -> Optional[tuple[int, int, int, int]]:
        res = self._run_x11(["xdotool", "getwindowgeometry", "--shell", str(wid)], timeout=2.0)
        if res.returncode != 0:
            return None
        return _parse_window_geometry_shell(res.stdout)

    def _capture_screen_crop_png(self, rect: tuple[int, int, int, int]) -> Optional[bytes]:
        left, top, right, bottom = rect
        w, h = right - left, bottom - top
        if w <= 0 or h <= 0:
            return None
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(prefix="wchat_x11_cap_", suffix=".png", delete=False) as tf:
                tmp_path = Path(tf.name)
            # Prefer ImageMagick `import`, then `maim`, then `scrot`
            candidates = [
                ["import", "-window", "root", "-crop", f"{w}x{h}+{left}+{top}", str(tmp_path)],
                ["maim", "-g", f"{w}x{h}+{left}+{top}", str(tmp_path)],
                ["scrot", "-o", "-a", f"{left},{top},{w},{h}", str(tmp_path)],
            ]
            for cmd in candidates:
                res = self._run_x11(cmd, timeout=4.0)
                if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    return tmp_path.read_bytes()
            return None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _click_point(self, x: int, y: int, *, button: int = 1, repeat: int = 1) -> None:
        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.cursor_moved = True
        self._run_x11(["xdotool", "mousemove", "--sync", str(int(x)), str(int(y))], timeout=2.0)
        cmd = ["xdotool", "click"]
        if repeat > 1:
            cmd.extend(["--repeat", str(repeat), "--delay", "60"])
        cmd.append(str(button))
        self._run_x11(cmd, timeout=2.0)

    def try_focus_detached_chat_detail(self, expected_title: str) -> DetachedFocusResult:
        wid = self._find_detached_chat_wid(expected_title)
        if wid <= 0:
            self._set_active_chat_wid(0, detached=False)
            return DetachedFocusResult(found=False, focused=False)

        fg_res = self._activate_wid(wid)
        if not fg_res.ok:
            self._set_active_chat_wid(0, detached=False)
            return DetachedFocusResult(
                found=True,
                focused=False,
                wid=wid,
                actual_active_wid=fg_res.actual_active_wid,
                error_code=fg_res.error_code or "WECHAT_FOREGROUND_FAILED",
                detail=fg_res.detail,
            )

        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.target_wid = wid
        self._set_active_chat_wid(wid, detached=True)
        return DetachedFocusResult(
            found=True,
            focused=True,
            wid=wid,
            actual_active_wid=fg_res.actual_active_wid,
            detail=fg_res.detail,
        )

    def try_focus_detached_chat(self, expected_title: str) -> bool:
        res = self.try_focus_detached_chat_detail(expected_title)
        if not res.focused:
            return False
        return self.focus_detached_composer(expected_wid=res.wid)

    def verify_detached_chat_title_detail(self, expected_title: str, *, expected_wid: int = 0) -> TitleVerifyResult:
        wid = self._get_active_chat_wid()
        if wid <= 0:
            return TitleVerifyResult(
                verified=False,
                method="detached_window",
                error_code="DETACHED_WINDOW_NOT_FOUND",
                detail=f"Detached WeChat chat window for {expected_title!r} not found",
            )
        if expected_wid and wid != expected_wid:
            return TitleVerifyResult(
                verified=False,
                method="detached_window",
                error_code="WINDOW_HANDLE_MISMATCH",
                detail=f"Detached X11 WID changed ({wid} != {expected_wid}); aborting before title check",
                wid=wid,
            )
        actual_active = self._get_active_window_id()
        if actual_active != wid:
            return TitleVerifyResult(
                verified=False,
                method="detached_window",
                error_code="WECHAT_NOT_FOREGROUND",
                detail=f"Detached WeChat WID={wid} is not active (actual_active_wid={actual_active}); aborting before title check",
                wid=wid,
            )
        props = self._get_window_props(wid)
        if not self._is_wechat_window(wid, props):
            return TitleVerifyResult(
                verified=False,
                method="detached_window",
                error_code="WINDOW_TITLE_MISMATCH",
                detail=f"Active WID={wid} does not belong to WeChat",
                wid=wid,
            )
        title = str(props.get("title") or "").strip()
        if _matches_chat_header_title(title, expected_title):
            return TitleVerifyResult(
                verified=True,
                method="detached_window",
                detail=f"Matched WeChat detached X11 window title {title!r} (wid={wid})",
                observed_titles=(title,),
                wid=wid,
            )
        return TitleVerifyResult(
            verified=False,
            method="detached_window",
            error_code="WINDOW_TITLE_MISMATCH",
            detail=f"Detached WeChat window title {title!r} did not match {expected_title!r}",
            observed_titles=(title,) if title else (),
            wid=wid,
        )

    def focus_detached_composer(self, *, expected_wid: int = 0) -> bool:
        wid = self._get_active_chat_wid()
        if wid <= 0 or (expected_wid and wid != expected_wid):
            return False
        if self._get_active_window_id() != wid:
            return False
        rect = self._get_window_rect(wid)
        if rect is None:
            return False
        pt = _compute_detached_input_click_point(rect)
        if pt is None:
            return False
        self._click_point(pt[0], pt[1], button=1, repeat=1)
        time.sleep(0.08)
        return self._get_active_window_id() == wid

    def focus_wechat_detail(self) -> ForegroundFocusResult:
        self._set_active_chat_wid(0, detached=False)
        wid = self._find_wechat_main_wid()
        if wid <= 0:
            return ForegroundFocusResult(
                ok=False,
                wid=0,
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="WeChat main X11 window not found",
            )
        fg_res = self._activate_wid(wid)
        if not fg_res.ok:
            return fg_res
        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.target_wid = wid
        self._set_active_chat_wid(wid, detached=False)
        return fg_res

    def focus_wechat(self) -> bool:
        return self.focus_wechat_detail().ok

    def focus_main_composer(self, *, expected_wid: int = 0) -> bool:
        wid = self._get_active_chat_wid()
        if wid <= 0 or (expected_wid and wid != expected_wid):
            return False
        if self._get_active_window_id() != wid:
            return False
        rect = self._get_window_rect(wid)
        if rect is None:
            return False
        pt = _compute_main_input_click_point(rect)
        if pt is None:
            return False
        self._click_point(pt[0], pt[1], button=1, repeat=1)
        time.sleep(0.08)
        return self._get_active_window_id() == wid

    def search_and_open_chat(self, search_target: str) -> None:
        wid = self._get_active_chat_wid() or self._find_wechat_main_wid()
        if wid <= 0:
            raise RuntimeError("WeChat main window not found")
        if self._get_active_window_id() != wid:
            raise RuntimeError(f"WECHAT_NOT_FOREGROUND: WeChat WID={wid} is not active before search")
        self._run_x11(["xdotool", "key", "--clearmodifiers", "ctrl+f"])
        time.sleep(self.search_delay_s)
        self._run_x11(["xdotool", "key", "--clearmodifiers", "ctrl+a", "BackSpace"])
        time.sleep(0.1)
        self._set_clipboard_text(search_target)
        self._run_x11(["xdotool", "key", "--clearmodifiers", "ctrl+v"])
        time.sleep(self.search_delay_s + 0.1)
        self._run_x11(["xdotool", "key", "--clearmodifiers", "Return"])
        time.sleep(self.search_delay_s + 0.15)

    def verify_active_chat_title_detail(self, expected_title: str, *, expected_wid: int = 0) -> TitleVerifyResult:
        wid = self._get_active_chat_wid() or self._find_wechat_main_wid()
        if wid <= 0:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="WeChat window disappeared before title verification",
            )
        if expected_wid and wid != expected_wid:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WINDOW_HANDLE_MISMATCH",
                detail=f"WeChat WID changed ({wid} != {expected_wid}); aborting before title check",
                wid=wid,
            )
        actual_active = self._get_active_window_id()
        if actual_active != wid:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WECHAT_NOT_FOREGROUND",
                detail=f"WeChat main WID={wid} is not active (actual_active_wid={actual_active}); aborting before header OCR",
                wid=wid,
            )
        rect = self._get_window_rect(wid)
        if rect is None:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WINDOW_TITLE_UNVERIFIABLE",
                detail=f"Could not read geometry for WeChat WID={wid}",
                wid=wid,
            )
        header_rect = _compute_chat_header_rect(rect)
        if header_rect is None:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WINDOW_TITLE_UNVERIFIABLE",
                detail=f"WeChat window too small to isolate header ({rect})",
                wid=wid,
            )
        png_bytes = self._capture_crop_fn(header_rect)
        if not png_bytes:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WINDOW_TITLE_UNVERIFIABLE",
                detail="Failed to capture WeChat header screenshot (install imagemagick/maim/scrot)",
                wid=wid,
            )
        boxes = self._boxed_ocr_fn(png_bytes)
        if boxes is None:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WINDOW_TITLE_UNVERIFIABLE",
                detail="Local header OCR engine unavailable (install tesseract-ocr + tesseract-ocr-chi-sim or rapidocr-onnxruntime)",
                wid=wid,
            )
        matched, observed = _match_header_ocr_lines([b.text for b in boxes], expected_title)
        if matched:
            return TitleVerifyResult(
                verified=True,
                method="header_ocr",
                detail="Matched WeChat chat header via local OCR",
                observed_titles=tuple(observed),
                wid=wid,
            )
        return TitleVerifyResult(
            verified=False,
            method="header_ocr",
            error_code="WINDOW_TITLE_MISMATCH",
            detail=f"Active WeChat chat header OCR {observed!r} did not match {expected_title!r}",
            observed_titles=tuple(observed),
            wid=wid,
        )

    def verify_active_chat_title(self, expected_title: str) -> bool:
        return self.verify_active_chat_title_detail(expected_title).verified

    def prepare_detached_chat(self, search_target: str, expected_title: str) -> dict[str, Any]:
        """Auto-open and pop out a target chat into a detached X11 window at startup."""
        title = (expected_title or search_target or "").strip()
        if not title:
            return {"prepared": False, "route": "failed", "error_code": "EXPECTED_TITLE_REQUIRED", "detail": "Empty target title"}

        if self._find_detached_chat_wid(title) > 0:
            return {"prepared": True, "route": "already_detached", "detail": f"Detached X11 window for {title!r} is already open"}

        fg_res = self.focus_wechat_detail()
        if not fg_res.ok:
            return {"prepared": False, "route": "failed", "error_code": fg_res.error_code or "WECHAT_FOREGROUND_FAILED", "detail": fg_res.detail}

        main_wid = fg_res.wid
        vres = self.verify_active_chat_title_detail(title, expected_wid=main_wid)
        if not vres.verified:
            self.search_and_open_chat(search_target or title)
            vres = self.verify_active_chat_title_detail(title, expected_wid=main_wid)
            if not vres.verified:
                return {
                    "prepared": False,
                    "route": "failed",
                    "error_code": vres.error_code or "WINDOW_TITLE_MISMATCH",
                    "detail": vres.detail or f"Could not open chat {title!r} in WeChat main window",
                }

        rect = self._get_window_rect(main_wid)
        sidebar_rect = _compute_session_sidebar_rect(rect) if rect else None
        if sidebar_rect is None:
            return {"prepared": True, "route": "main_window_ready", "detail": f"Opened {title!r} in main window"}

        png_bytes = self._capture_crop_fn(sidebar_rect)
        boxes = self._boxed_ocr_fn(png_bytes) if png_bytes else None
        match = _find_ocr_box_matching_title(boxes, title) if boxes else None
        if match is None:
            return {
                "prepared": True,
                "route": "main_window_ready",
                "detail": f"Opened {title!r} in main window (sidebar item not located for auto-detach; direct send ready)",
            }

        sx, sy = sidebar_rect[0] + match.center[0], sidebar_rect[1] + match.center[1]
        # Attempt 1: double-click sidebar row
        self._click_point(sx, sy, button=1, repeat=2)
        time.sleep(0.45)
        if self._find_detached_chat_wid(title) > 0:
            return {"prepared": True, "route": "detached_created", "detail": f"Auto-detached {title!r} via sidebar double-click"}

        # Attempt 2: right-click sidebar row -> OCR context menu -> click '独立窗口显示'
        self._click_point(sx, sy, button=3, repeat=1)
        time.sleep(0.28)
        menu_crop = (max(0, sx - 24), max(0, sy - 260), sx + 340, sy + 360)
        menu_png = self._capture_crop_fn(menu_crop)
        menu_boxes = self._boxed_ocr_fn(menu_png) if menu_png else None
        menu_match = _find_ocr_box_matching_popout_menu(menu_boxes) if menu_boxes else None
        if menu_match is not None:
            self._click_point(menu_crop[0] + menu_match.center[0], menu_crop[1] + menu_match.center[1], button=1, repeat=1)
            time.sleep(0.45)
            if self._find_detached_chat_wid(title) > 0:
                return {"prepared": True, "route": "detached_created", "detail": f"Auto-detached {title!r} via context menu"}
        else:
            self._run_x11(["xdotool", "key", "Escape"])

        return {
            "prepared": True,
            "route": "main_window_ready",
            "detail": f"Opened {title!r} in main window (auto-detach menu did not spawn detached window; direct send ready)",
        }

    def paste_and_send_text(self, text: str, *, expected_wid: int = 0) -> None:
        wid = self._get_active_chat_wid()
        if wid <= 0:
            raise PrePasteGuardError("WECHAT_WINDOW_NOT_FOUND", "No active WeChat WID pinned for send")
        if expected_wid and wid != expected_wid:
            raise PrePasteGuardError(
                "WINDOW_HANDLE_MISMATCH",
                f"Active WeChat WID={wid} does not match verified WID={expected_wid}; aborted before paste",
            )
        actual = self._get_active_window_id()
        if actual != wid:
            raise PrePasteGuardError(
                "WECHAT_NOT_FOREGROUND",
                f"WeChat WID={wid} lost foreground focus before paste (actual_active_wid={actual})",
            )
        self._set_clipboard_text(text)
        actual_after = self._get_active_window_id()
        if actual_after != wid:
            raise PrePasteGuardError(
                "WECHAT_NOT_FOREGROUND",
                f"WeChat WID={wid} lost foreground focus immediately before Ctrl+V (actual_active_wid={actual_after})",
            )
        r_paste = self._run_x11(["xdotool", "key", "--clearmodifiers", "ctrl+v"], timeout=3.0)
        if r_paste.returncode != 0:
            raise RuntimeError(f"xdotool Ctrl+V failed (rc={r_paste.returncode}): {r_paste.stderr.strip()}")
        time.sleep(self.paste_delay_s)
        r_enter = self._run_x11(["xdotool", "key", "--clearmodifiers", "Return"], timeout=3.0)
        if r_enter.returncode != 0:
            raise RuntimeError(f"xdotool Return failed (rc={r_enter.returncode}): {r_enter.stderr.strip()}")
        if self.post_send_restore_delay_s > 0:
            time.sleep(self.post_send_restore_delay_s)

    def paste_and_send_file(self, file_path: str, *, expected_wid: int = 0) -> None:
        resolved = Path(file_path).resolve()
        if not resolved.is_file():
            raise PrePasteGuardError("FILE_NOT_FOUND", f"File does not exist: {file_path}")
        wid = self._get_active_chat_wid()
        if wid <= 0:
            raise PrePasteGuardError("WECHAT_WINDOW_NOT_FOUND", "No active WeChat WID pinned for file send")
        if expected_wid and wid != expected_wid:
            raise PrePasteGuardError(
                "WINDOW_HANDLE_MISMATCH",
                f"Active WeChat WID={wid} does not match verified WID={expected_wid}; aborted before file paste",
            )
        actual = self._get_active_window_id()
        if actual != wid:
            raise PrePasteGuardError(
                "WECHAT_NOT_FOREGROUND",
                f"WeChat WID={wid} lost foreground focus before file paste (actual_active_wid={actual})",
            )
        self._set_clipboard_file(str(resolved))
        actual_after = self._get_active_window_id()
        if actual_after != wid:
            raise PrePasteGuardError(
                "WECHAT_NOT_FOREGROUND",
                f"WeChat WID={wid} lost foreground focus immediately before Ctrl+V (actual_active_wid={actual_after})",
            )
        r_paste = self._run_x11(["xdotool", "key", "--clearmodifiers", "ctrl+v"], timeout=3.0)
        if r_paste.returncode != 0:
            raise RuntimeError(f"xdotool Ctrl+V failed (rc={r_paste.returncode}): {r_paste.stderr.strip()}")
        time.sleep(max(self.paste_delay_s, 0.5))
        r_enter = self._run_x11(["xdotool", "key", "--clearmodifiers", "Return"], timeout=3.0)
        if r_enter.returncode != 0:
            raise RuntimeError(f"xdotool Return failed (rc={r_enter.returncode}): {r_enter.stderr.strip()}")
        if self.post_send_restore_delay_s > 0:
            time.sleep(self.post_send_restore_delay_s)


def detect_x11_tooling() -> dict[str, bool]:
    """Report which Linux X11 automation & OCR CLI tools are installed on PATH."""
    return {
        "xdotool": shutil.which("xdotool") is not None,
        "xprop": shutil.which("xprop") is not None,
        "xclip_or_xsel": (shutil.which("xclip") is not None) or (shutil.which("xsel") is not None),
        "screenshot": any(shutil.which(cmd) is not None for cmd in ("import", "maim", "scrot")),
        "tesseract": shutil.which("tesseract") is not None,
        "xprintidle": shutil.which("xprintidle") is not None,
    }
