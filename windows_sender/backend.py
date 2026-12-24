"""Windows desktop state checks, 64-bit Win32 clipboard, and WeChat v3/v4 UIA + Header OCR backend."""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Protocol

logger = logging.getLogger(__name__)

_S_OK = 0
_S_FALSE = 1
_RPC_E_CHANGED_MODE = 0x80010106
_SW_SHOW = 5
_SW_RESTORE = 9
_HWND_TOPMOST = ctypes.c_void_p(-1)
_HWND_NOTOPMOST = ctypes.c_void_p(-2)
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040
_PW_RENDERFULLCONTENT = 0x00000002
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0
_CF_UNICODETEXT = 13
_CF_HDROP = 15
_GMEM_MOVEABLE = 0x0002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_WECHAT_PROCESS_NAMES = frozenset({"weixin.exe", "wechat.exe"})
_DETACHED_WECHAT_EXCLUSIVE_CLASSES = frozenset({"ChatWnd", "mmui::ChatSingleWindow"})
_MAIN_WECHAT_TITLES = frozenset({"微信", "WeChat"})
_INPUT_CONTROL_TYPES = frozenset({"EditControl", "DocumentControl"})
_POPOUT_MENU_KEYWORDS = ("独立窗口显示", "在独立窗口中打开", "独立窗口", "open in new window")

_GROUP_COUNT_SUFFIX_RE = re.compile(r"^\s*[\(（]\s*\d+\s*[\)）]\s*$")
_EXCLUDED_HEADER_CONTROL_TYPES = frozenset({"EditControl", "DocumentControl", "ComboBoxControl"})
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_PAREN_SPACE_RE = re.compile(r"\s*([\(（])\s*(\d+)\s*([\)）])\s*$")


def _build_hdrop_payload(file_paths: list[str]) -> bytes:
    """Build a Win32 DROPFILES (CF_HDROP, Unicode UTF-16LE) buffer for clipboard file/image pasting."""
    if not file_paths:
        raise ValueError("file_paths must not be empty")
    # DROPFILES struct: DWORD pFiles (20), POINT pt (0,0), BOOL fNC (0), BOOL fWide (1)
    header = struct.pack("<5I", 20, 0, 0, 0, 1)
    body = b"".join(str(p).encode("utf-16-le") + b"\x00\x00" for p in file_paths) + b"\x00\x00"
    return header + body


@dataclass(frozen=True)
class TitleVerifyResult:
    """Structured outcome of active WeChat chat header verification."""

    verified: bool
    method: str = "none"  # "uia" | "header_ocr" | "detached_window" | "none"
    error_code: Optional[str] = None
    detail: str = ""
    observed_titles: tuple[str, ...] = ()
    hwnd: int = 0


@dataclass(frozen=True)
class ForegroundFocusResult:
    """Structured result of bringing a target HWND to the Windows foreground."""

    ok: bool
    hwnd: int = 0
    actual_foreground_hwnd: int = 0
    attach_attempted: bool = False
    attach_succeeded: bool = False
    error_code: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class DetachedFocusResult:
    """Structured result of locating and foreground-activating a detached WeChat chat window."""

    found: bool
    focused: bool
    hwnd: int = 0
    actual_foreground_hwnd: int = 0
    error_code: Optional[str] = None
    detail: str = ""


class PrePasteGuardError(RuntimeError):
    """Raised before Ctrl+V/Enter executes when HWND or foreground ownership is lost."""

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail


@dataclass(frozen=True)
class OcrBox:
    """Single OCR line with pixel bounding box relative to the cropped image."""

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
    """Desktop state captured before UI send so focus, cursor, and clipboard are restored afterward."""

    prev_foreground_hwnd: int = 0
    prev_cursor_pos: Optional[tuple[int, int]] = None
    clipboard_had_text: bool = False
    clipboard_text: Optional[str] = None
    cursor_moved: bool = False
    clipboard_modified: bool = False
    target_hwnd: int = 0


def _normalize_ocr_line(line: str) -> str:
    """Normalize OCR spacing noise (e.g. WinRT spaces between CJK chars) without weakening exact matching."""
    text = re.sub(r"\s+", " ", (line or "").strip())
    if not text:
        return ""
    text = _CJK_SPACE_RE.sub("", text)
    text = _PAREN_SPACE_RE.sub(r"\1\2\3", text)
    return text.strip()


def _matches_chat_header_title(candidate: str, expected: str) -> bool:
    """Exact chat header title match, permitting only an optional trailing WeChat group count like '(12)'."""
    cand = candidate.strip()
    exp = expected.strip()
    if not cand or not exp:
        return False
    if cand == exp:
        return True
    if cand.startswith(exp):
        return bool(_GROUP_COUNT_SUFFIX_RE.match(cand[len(exp) :]))
    return False


def _match_header_ocr_lines(lines: list[str], expected: str) -> tuple[bool, list[str]]:
    """Check OCR lines extracted strictly from the chat header crop against ``expected``."""
    exp = _normalize_ocr_line(expected)
    if not exp:
        return False, []
    normalized = [n for n in (_normalize_ocr_line(line) for line in lines) if n]
    for cand in normalized:
        if _matches_chat_header_title(cand, exp):
            return True, normalized
    return False, normalized


def _rect_coords(ctrl: Any) -> Optional[tuple[int, int, int, int]]:
    rect = getattr(ctrl, "BoundingRectangle", None)
    if rect is None:
        return None
    try:
        left = int(rect.left)
        top = int(rect.top)
        right = int(rect.right)
        bottom = int(rect.bottom)
    except Exception:
        return None
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _compute_chat_header_rect(win_coords: tuple[int, int, int, int]) -> Optional[tuple[int, int, int, int]]:
    """Return screen coordinates strictly covering WeChat's right-top chat header bar.

    Excludes the left navigation bar + session list + search bar (left ~28%),
    window min/max/close buttons (right ~8%), and message body / input composer below the header.
    """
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
    """Return a safe screen coordinate inside a detached WeChat chat window's bottom text composer.

    Detached chat windows have no left session sidebar; the text input area occupies the lower
    ~10-20% of the window while the 'Send' button sits near the bottom-right corner.
    """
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
    """Return a safe screen coordinate inside the main WeChat window's right-pane bottom composer."""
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
    """Return screen coordinates covering WeChat's left session list (excluding icon rail and search bar)."""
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


def _parse_winrt_ocr_boxes(stdout: str) -> list[OcrBox]:
    """Parse ``left|top|width|height|text`` lines produced by ``_WINRT_OCR_BOXES_PS_SCRIPT``."""
    boxes: list[OcrBox] = []
    for raw_line in (stdout or "").splitlines():
        parts = raw_line.strip().split("|", 4)
        if len(parts) != 5:
            continue
        try:
            left = int(round(float(parts[0])))
            top = int(round(float(parts[1])))
            width = max(1, int(round(float(parts[2]))))
            height = max(1, int(round(float(parts[3]))))
        except ValueError:
            continue
        text = parts[4].strip()
        if text:
            boxes.append(OcrBox(text=text, left=left, top=top, width=width, height=height))
    return boxes


def _find_ocr_box_matching_title(boxes: list[OcrBox], expected_title: str) -> Optional[OcrBox]:
    """Find the top-most OCR box in the session sidebar matching ``expected_title`` exactly (or + count)."""
    exp = _normalize_ocr_line(expected_title)
    if not exp:
        return None
    for box in sorted(boxes, key=lambda b: (b.top, b.left)):
        cand = _normalize_ocr_line(box.text)
        if cand and _matches_chat_header_title(cand, exp):
            return box
    return None


def _find_ocr_box_matching_popout_menu(boxes: list[OcrBox]) -> Optional[OcrBox]:
    """Find the context-menu OCR box corresponding to WeChat's '独立窗口显示' / 'Open in New Window' item."""
    for box in boxes:
        norm = _normalize_ocr_line(box.text).lower()
        if any(kw in norm for kw in _POPOUT_MENU_KEYWORDS):
            return box
    return None


def _compute_idle_ms(tick_now: int, last_input_tick: int) -> int:
    """Compute milliseconds since last user input, safely handling 32-bit DWORD tick wrap-around."""
    return (int(tick_now) - int(last_input_tick)) & 0xFFFFFFFF


def _is_wechat_process_name(image_path_or_name: str) -> bool:
    """Return True iff the executable basename is Weixin.exe or WeChat.exe."""
    raw = (image_path_or_name or "").strip()
    if not raw:
        return False
    basename = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return basename in _WECHAT_PROCESS_NAMES


def _control_pid(ctrl: Any) -> int:
    try:
        return int(getattr(ctrl, "ProcessId", 0) or 0)
    except Exception:
        return 0


def _is_wechat_owned_window(
    ctrl: Any,
    *,
    wechat_pids: set[int],
    get_process_name: Optional[Callable[[int], str]] = None,
) -> bool:
    """Verify a top-level window belongs to a WeChat process before trusting its title."""
    cls_name = (getattr(ctrl, "ClassName", "") or "").strip()
    if cls_name in _DETACHED_WECHAT_EXCLUSIVE_CLASSES:
        return True
    pid = _control_pid(ctrl)
    if pid and pid in wechat_pids:
        return True
    if pid and callable(get_process_name):
        try:
            if _is_wechat_process_name(get_process_name(pid)):
                return True
        except Exception:
            pass
    return False


def _find_detached_chat_window_in_root(
    root: Any,
    expected_title: str,
    *,
    wechat_pids: Optional[set[int]] = None,
    get_process_name: Optional[Callable[[int], str]] = None,
    exclude_hwnds: Optional[set[int]] = None,
) -> Any:
    """Find a WeChat-owned detached (pop-out) chat window whose title exactly matches ``expected_title``."""
    expected = (expected_title or "").strip()
    if not expected:
        return None
    pids = set(wechat_pids or ())
    excluded = set(exclude_hwnds or ())
    try:
        children = list(root.GetChildren())
    except Exception:
        return None
    for child in children:
        try:
            hwnd = int(getattr(child, "NativeWindowHandle", 0) or 0)
        except Exception:
            hwnd = 0
        if hwnd and hwnd in excluded:
            continue
        name = (getattr(child, "Name", "") or "").strip()
        if not name or name in _MAIN_WECHAT_TITLES:
            continue
        if not _matches_chat_header_title(name, expected):
            continue
        if not _is_wechat_owned_window(child, wechat_pids=pids, get_process_name=get_process_name):
            continue
        return child
    return None


def _list_detached_chat_titles_in_root(
    root: Any,
    *,
    wechat_pids: Optional[set[int]] = None,
    get_process_name: Optional[Callable[[int], str]] = None,
) -> list[str]:
    """Return titles of currently open WeChat-owned detached chat windows (for diagnostics)."""
    pids = set(wechat_pids or ())
    titles: list[str] = []
    try:
        children = list(root.GetChildren())
    except Exception:
        return titles
    for child in children:
        name = (getattr(child, "Name", "") or "").strip()
        if not name or name in _MAIN_WECHAT_TITLES:
            continue
        if _is_wechat_owned_window(child, wechat_pids=pids, get_process_name=get_process_name):
            titles.append(name)
    return list(dict.fromkeys(titles))


def _encode_bgra_to_png(bgra: bytes, width: int, height: int) -> bytes:
    """Encode a top-down 32-bit BGRA pixel buffer into PNG bytes using Python stdlib only."""
    if width <= 0 or height <= 0 or len(bgra) < width * height * 4:
        raise ValueError("Invalid BGRA buffer dimensions")
    stride = width * 4
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # PNG filter type 0 (None)
        row_start = y * stride
        for x in range(0, stride, 4):
            i = row_start + x
            rows.append(bgra[i + 2])  # R
            rows.append(bgra[i + 1])  # G
            rows.append(bgra[i])      # B

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _configure_win32_prototypes(user32: Any, kernel32: Any, gdi32: Any = None) -> None:
    """Declare explicit 64-bit-safe Win32 ctypes argtypes/restype to prevent HGLOBAL/HWND truncation."""
    c_void_p = ctypes.c_void_p
    c_int = ctypes.c_int
    c_uint = ctypes.c_uint
    c_size_t = ctypes.c_size_t

    def _sig(dll: Any, name: str, argtypes: list[Any], restype: Any) -> None:
        fn = getattr(dll, name, None)
        if fn is None:
            return
        fn.argtypes = argtypes
        fn.restype = restype

    # Clipboard & global memory (64-bit HGLOBAL/LPVOID safety)
    _sig(kernel32, "GlobalAlloc", [c_uint, c_size_t], c_void_p)
    _sig(kernel32, "GlobalLock", [c_void_p], c_void_p)
    _sig(kernel32, "GlobalUnlock", [c_void_p], c_int)
    _sig(kernel32, "GlobalFree", [c_void_p], c_void_p)
    _sig(kernel32, "GetTickCount", [], c_uint)
    _sig(kernel32, "GetCurrentThreadId", [], c_uint)
    _sig(kernel32, "OpenProcess", [c_uint, c_int, c_uint], c_void_p)
    _sig(kernel32, "CloseHandle", [c_void_p], c_int)
    _sig(kernel32, "QueryFullProcessImageNameW", [c_void_p, c_uint, ctypes.c_wchar_p, ctypes.POINTER(c_uint)], c_int)

    _sig(user32, "OpenClipboard", [c_void_p], c_int)
    _sig(user32, "EmptyClipboard", [], c_int)
    _sig(user32, "IsClipboardFormatAvailable", [c_uint], c_int)
    _sig(user32, "GetClipboardData", [c_uint], c_void_p)
    _sig(user32, "SetClipboardData", [c_uint, c_void_p], c_void_p)
    _sig(user32, "CloseClipboard", [], c_int)

    # Desktop, focus, idle, cursor & window state checks
    _sig(user32, "OpenInputDesktop", [c_uint, c_int, c_uint], c_void_p)
    _sig(user32, "CloseDesktop", [c_void_p], c_int)
    _sig(user32, "GetUserObjectInformationW", [c_void_p, c_int, c_void_p, c_uint, ctypes.POINTER(c_uint)], c_int)
    _sig(user32, "GetForegroundWindow", [], c_void_p)
    _sig(user32, "SetForegroundWindow", [c_void_p], c_int)
    _sig(user32, "BringWindowToTop", [c_void_p], c_int)
    _sig(user32, "SetActiveWindow", [c_void_p], c_void_p)
    _sig(user32, "SetFocus", [c_void_p], c_void_p)
    _sig(user32, "AttachThreadInput", [c_uint, c_uint, c_int], c_int)
    _sig(user32, "SetWindowPos", [c_void_p, c_void_p, c_int, c_int, c_int, c_int, c_uint], c_int)
    _sig(user32, "GetWindowTextLengthW", [c_void_p], c_int)
    _sig(user32, "GetWindowTextW", [c_void_p, ctypes.c_wchar_p, c_int], c_int)
    _sig(user32, "IsWindow", [c_void_p], c_int)
    _sig(user32, "IsIconic", [c_void_p], c_int)
    _sig(user32, "IsWindowVisible", [c_void_p], c_int)
    _sig(user32, "ShowWindow", [c_void_p, c_int], c_int)
    _sig(user32, "GetWindowRect", [c_void_p, c_void_p], c_int)
    _sig(user32, "GetWindowDC", [c_void_p], c_void_p)
    _sig(user32, "GetDC", [c_void_p], c_void_p)
    _sig(user32, "ReleaseDC", [c_void_p, c_void_p], c_int)
    _sig(user32, "PrintWindow", [c_void_p, c_void_p, c_uint], c_int)
    _sig(user32, "GetLastInputInfo", [c_void_p], c_int)
    _sig(user32, "GetCursorPos", [c_void_p], c_int)
    _sig(user32, "SetCursorPos", [c_int, c_int], c_int)
    _sig(user32, "mouse_event", [c_uint, c_uint, c_uint, c_uint, c_size_t], None)
    _sig(user32, "GetWindowThreadProcessId", [c_void_p, ctypes.POINTER(c_uint)], c_uint)

    if gdi32 is not None:
        _sig(gdi32, "CreateCompatibleDC", [c_void_p], c_void_p)
        _sig(gdi32, "CreateCompatibleBitmap", [c_void_p, c_int, c_int], c_void_p)
        _sig(gdi32, "SelectObject", [c_void_p, c_void_p], c_void_p)
        _sig(gdi32, "BitBlt", [c_void_p, c_int, c_int, c_int, c_int, c_void_p, c_int, c_int, c_uint], c_int)
        _sig(gdi32, "GetDIBits", [c_void_p, c_void_p, c_uint, c_uint, c_void_p, c_void_p, c_uint], c_int)
        _sig(gdi32, "DeleteObject", [c_void_p], c_int)
        _sig(gdi32, "DeleteDC", [c_void_p], c_int)


def _verify_title_in_uia_tree(win: Any, expected_title: str) -> bool:
    """Check the right-top chat header region of the WeChat UIA tree for an exact title match."""
    expected = expected_title.strip()
    if not expected:
        return False

    win_coords = _rect_coords(win)
    min_header_left: Optional[int] = None
    max_header_top: Optional[int] = None
    max_header_bottom: Optional[int] = None
    if win_coords is not None:
        w_left, w_top, w_right, _w_bottom = win_coords
        win_width = w_right - w_left
        min_header_left = w_left + int(win_width * 0.25)
        max_header_top = w_top + 140
        max_header_bottom = w_top + 180

    queue: list[tuple[Any, int]] = [(win, 0)]
    visited = 0
    while queue and visited < 350:
        ctrl, depth = queue.pop(0)
        visited += 1
        ctrl_type = (getattr(ctrl, "ControlTypeName", "") or "").strip()
        if depth >= 1 and ctrl_type not in _EXCLUDED_HEADER_CONTROL_TYPES:
            in_header_region = True
            if min_header_left is not None and max_header_top is not None and max_header_bottom is not None:
                coords = _rect_coords(ctrl)
                if coords is None:
                    in_header_region = False
                else:
                    c_left, c_top, _c_right, c_bottom = coords
                    if c_left < min_header_left or c_top > max_header_top or c_bottom > max_header_bottom:
                        in_header_region = False
            if in_header_region:
                name = (getattr(ctrl, "Name", "") or "").strip()
                if _matches_chat_header_title(name, expected):
                    return True
        if depth < 8:
            try:
                for sub in ctrl.GetChildren():
                    queue.append((sub, depth + 1))
            except Exception:
                continue
    return False


def _is_opaque_qt_window(win: Any) -> bool:
    """Detect WeChat 4.x Qt self-drawn windows whose UIA tree exposes no chat header text controls."""
    cls_name = (getattr(win, "ClassName", "") or "").strip()
    if cls_name in {"Qt51514QWindowIcon", "mmui::MainWindow"}:
        return True
    try:
        for child in win.GetChildren():
            if (getattr(child, "Name", "") or "").strip() == "MMUIRenderSubWindowHW":
                return True
            for grand in child.GetChildren():
                if (getattr(grand, "Name", "") or "").strip() == "MMUIRenderSubWindowHW":
                    return True
    except Exception:
        pass
    return False


_WINRT_OCR_PS_SCRIPT = r"""
param([string]$ImagePath)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await-WinRT($op, $resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    $task.Wait() | Out-Null
    return $task.Result
}

$file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
$stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = $null
try {
    $zh = [Windows.Globalization.Language]::new('zh-Hans-CN')
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($zh)) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($zh)
    }
} catch {}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    throw 'WINRT_OCR_UNAVAILABLE'
}
$result = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
foreach ($line in $result.Lines) {
    Write-Output $line.Text
}
"""


_RAPIDOCR_SINGLETON: Any = None
_RAPIDOCR_LOCK = threading.Lock()


def _ocr_png_via_rapidocr(png_bytes: bytes) -> Optional[list[str]]:
    """Run local offline RapidOCR on cropped header PNG bytes if rapidocr-onnxruntime is installed."""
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
    return [str(entry[1]).strip() for entry in result if len(entry) >= 2 and str(entry[1]).strip()]


def _ocr_png_via_winrt(png_bytes: bytes, *, timeout_s: float = 5.0) -> Optional[list[str]]:
    """Run built-in Windows 10/11 WinRT OcrEngine via Windows PowerShell on a cropped header PNG."""
    if sys.platform != "win32":
        return None
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(prefix="wchat_hdr_", suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_path = Path(tf.name)
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _WINRT_OCR_PS_SCRIPT,
                "-ImagePath",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            logger.debug("WinRT header OCR failed (rc=%s): %s", proc.returncode, proc.stderr.strip()[:200])
            return None
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except Exception as exc:
        logger.debug("WinRT header OCR error: %s", exc)
        return None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


_WINRT_OCR_BOXES_PS_SCRIPT = r"""
param([string]$ImagePath)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await-WinRT($op, $resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    $task.Wait() | Out-Null
    return $task.Result
}

$file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
$stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = $null
try {
    $zh = [Windows.Globalization.Language]::new('zh-Hans-CN')
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($zh)) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($zh)
    }
} catch {}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    throw 'WINRT_OCR_UNAVAILABLE'
}
$result = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
foreach ($line in $result.Lines) {
    $words = $line.Words
    if ($words.Count -eq 0) { continue }
    $minX = [double]::PositiveInfinity
    $minY = [double]::PositiveInfinity
    $maxX = [double]::NegativeInfinity
    $maxY = [double]::NegativeInfinity
    foreach ($w in $words) {
        $r = $w.BoundingRect
        if ($r.X -lt $minX) { $minX = $r.X }
        if ($r.Y -lt $minY) { $minY = $r.Y }
        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
    }
    $cleanText = ($line.Text -replace '[\r\n|]', ' ').Trim()
    if ($cleanText) {
        Write-Output ("{0}|{1}|{2}|{3}|{4}" -f [int]$minX, [int]$minY, [int]($maxX - $minX), [int]($maxY - $minY), $cleanText)
    }
}
"""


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


def _ocr_boxes_via_winrt(png_bytes: bytes, *, timeout_s: float = 6.0) -> Optional[list[OcrBox]]:
    if sys.platform != "win32":
        return None
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(prefix="wchat_ocr_", suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_path = Path(tf.name)
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _WINRT_OCR_BOXES_PS_SCRIPT,
                "-ImagePath",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            logger.debug("WinRT boxed OCR failed (rc=%s): %s", proc.returncode, proc.stderr.strip()[:200])
            return None
        return _parse_winrt_ocr_boxes(proc.stdout)
    except Exception as exc:
        logger.debug("WinRT boxed OCR error: %s", exc)
        return None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _default_local_boxed_ocr(png_bytes: bytes) -> Optional[list[OcrBox]]:
    boxes = _ocr_boxes_via_rapidocr(png_bytes)
    if boxes is not None:
        return boxes
    return _ocr_boxes_via_winrt(png_bytes)


def _default_local_header_ocr(png_bytes: bytes) -> Optional[list[str]]:
    """Try local offline OCR backends in priority order: RapidOCR -> built-in Windows WinRT OCR."""
    lines = _ocr_png_via_rapidocr(png_bytes)
    if lines is not None:
        return lines
    return _ocr_png_via_winrt(png_bytes)


def _verify_title_with_uia_and_ocr(
    win: Any,
    expected_title: str,
    *,
    capture_header_png: Optional[Callable[[Any, tuple[int, int, int, int]], Optional[bytes]]] = None,
    ocr_png: Optional[Callable[[bytes], Optional[list[str]]]] = None,
) -> TitleVerifyResult:
    """Two-tier fail-closed chat header verification: UIA tree -> WeChat-window-scoped Header OCR."""
    expected = (expected_title or "").strip()
    if not expected:
        return TitleVerifyResult(
            verified=False,
            method="none",
            error_code="EXPECTED_TITLE_REQUIRED",
            detail="Expected chat title is empty",
        )

    # Tier 1: Fast UIA header check (WeChat 3.x / accessible builds)
    if _verify_title_in_uia_tree(win, expected):
        return TitleVerifyResult(verified=True, method="uia", detail="Matched chat header in UIA tree")

    # Tier 2: For opaque Qt/GPU-rendered WeChat 4.x windows, verify strictly via right-top header crop OCR
    win_coords = _rect_coords(win)
    if win_coords is None:
        return TitleVerifyResult(
            verified=False,
            method="none",
            error_code="WINDOW_TITLE_UNVERIFIABLE",
            detail="Could not read WeChat window bounding rectangle for header verification",
        )

    header_rect = _compute_chat_header_rect(win_coords)
    if header_rect is None:
        return TitleVerifyResult(
            verified=False,
            method="none",
            error_code="WINDOW_TITLE_UNVERIFIABLE",
            detail=f"WeChat window size too small to isolate chat header ({win_coords})",
        )

    if capture_header_png is None or ocr_png is None:
        return TitleVerifyResult(
            verified=False,
            method="none",
            error_code="WINDOW_TITLE_UNVERIFIABLE" if _is_opaque_qt_window(win) else "WINDOW_TITLE_MISMATCH",
            detail=f"Active WeChat window title did not match {expected!r} in UIA and header OCR is unavailable",
        )

    png_bytes = capture_header_png(win, header_rect)
    if not png_bytes:
        return TitleVerifyResult(
            verified=False,
            method="none",
            error_code="WINDOW_TITLE_UNVERIFIABLE",
            detail="Failed to capture WeChat chat header region for verification",
        )

    ocr_lines = ocr_png(png_bytes)
    if ocr_lines is None:
        return TitleVerifyResult(
            verified=False,
            method="none",
            error_code="WINDOW_TITLE_UNVERIFIABLE",
            detail="Local header OCR engine unavailable or failed; refusing unverified send",
        )

    matched, observed = _match_header_ocr_lines(ocr_lines, expected)
    if matched:
        return TitleVerifyResult(
            verified=True,
            method="header_ocr",
            detail="Matched chat header via window-scoped local OCR",
            observed_titles=tuple(observed),
        )

    return TitleVerifyResult(
        verified=False,
        method="header_ocr",
        error_code="WINDOW_TITLE_MISMATCH",
        detail=f"Active WeChat chat header OCR {observed!r} did not match {expected!r}",
        observed_titles=tuple(observed),
    )


@contextmanager
def _com_thread_scope(ole32: Any, thread_local: Optional[threading.local] = None) -> Iterator[None]:
    """Initialize COM on worker threads (e.g. ``asyncio.to_thread``) and tear down safely.

    Supports nesting when a caller opens a multi-step UI session on one thread.
    """
    depth = int(getattr(thread_local, "com_depth", 0) or 0) if thread_local is not None else 0
    if depth > 0 and thread_local is not None:
        thread_local.com_depth = depth + 1
        try:
            yield
        finally:
            thread_local.com_depth = depth
        return

    hr_raw = ole32.CoInitialize(None)
    hr_u32 = int(hr_raw) & 0xFFFFFFFF
    should_uninit = hr_u32 in (_S_OK, _S_FALSE)
    if thread_local is not None:
        thread_local.com_depth = 1
    try:
        yield
    finally:
        if thread_local is not None:
            thread_local.com_depth = 0
        if should_uninit:
            if thread_local is not None:
                for attr in ("cached_window", "active_chat_window", "active_chat_hwnd", "active_chat_detached"):
                    if hasattr(thread_local, attr):
                        setattr(thread_local, attr, None)
            ole32.CoUninitialize()


def _with_com_thread(fn: Any) -> Any:
    """Decorator ensuring COM is initialized on the calling worker thread before UIA calls."""

    @functools.wraps(fn)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        ole32 = getattr(self, "_ole32", None)
        thread_local = getattr(self, "_thread_state", None)
        if ole32 is None:
            return fn(self, *args, **kwargs)
        with _com_thread_scope(ole32, thread_local):
            return fn(self, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class DesktopState:
    """Snapshot of Windows interactive desktop availability and WeChat window presence."""

    desktop_locked: bool
    interactive: bool
    wechat_running: bool
    detail: str = ""


class WindowsDesktopBackend(Protocol):
    """Abstraction over Windows Win32 + UIAutomation primitives for testability."""

    def check_desktop_state(self) -> DesktopState: ...

    def focus_wechat(self) -> bool: ...

    def search_and_open_chat(self, search_target: str) -> None: ...

    def verify_active_chat_title(self, expected_title: str) -> bool: ...

    def paste_and_send_text(self, text: str) -> None: ...


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("dwTime", ctypes.c_uint32),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class Win32UIABackend:
    """Native Windows 10/11 WeChat v3/v4 UIAutomation + Window-Scoped Header OCR + 64-bit Win32 clipboard sender."""

    _WECHAT_CLASS_NAMES = ("WeChatMainWndForPC", "Qt51514QWindowIcon", "mmui::MainWindow")
    _WECHAT_TITLE_HINTS = ("微信", "WeChat")

    def __init__(
        self,
        *,
        search_delay_s: float = 0.25,
        paste_delay_s: float = 0.20,
        post_send_restore_delay_s: float = 0.08,
        idle_threshold_ms: int = 1200,
        idle_wait_max_ms: int = 6000,
        restore_focus: bool = True,
        restore_clipboard: bool = True,
        header_ocr_fn: Optional[Callable[[bytes], Optional[list[str]]]] = None,
        boxed_ocr_fn: Optional[Callable[[bytes], Optional[list[OcrBox]]]] = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32UIABackend can only run on Windows")
        self.search_delay_s = search_delay_s
        self.paste_delay_s = paste_delay_s
        self.post_send_restore_delay_s = max(0.0, post_send_restore_delay_s)
        self.idle_threshold_ms = max(0, int(idle_threshold_ms))
        self.idle_wait_max_ms = max(0, int(idle_wait_max_ms))
        self.restore_focus = bool(restore_focus)
        self.restore_clipboard = bool(restore_clipboard)
        self._header_ocr_fn = header_ocr_fn or _default_local_header_ocr
        self._boxed_ocr_fn = boxed_ocr_fn or _default_local_boxed_ocr
        self._auto = __import__("uiautomation")
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._gdi32 = ctypes.windll.gdi32
        self._ole32 = ctypes.windll.ole32
        _configure_win32_prototypes(self._user32, self._kernel32, self._gdi32)
        self._thread_state = threading.local()

    def _get_cached_window(self) -> Any:
        return getattr(self._thread_state, "cached_window", None)

    def _set_cached_window(self, win: Any) -> None:
        self._thread_state.cached_window = win

    def _get_active_chat_window(self) -> Any:
        ts = getattr(self, "_thread_state", None)
        return getattr(ts, "active_chat_window", None) if ts is not None else None

    def _get_active_chat_hwnd(self) -> int:
        ts = getattr(self, "_thread_state", None)
        return int(getattr(ts, "active_chat_hwnd", 0) or 0) if ts is not None else 0

    def _set_active_chat_window(self, win: Any, *, detached: bool = False, hwnd: Optional[int] = None) -> None:
        self._thread_state.active_chat_window = win
        self._thread_state.active_chat_detached = bool(detached)
        resolved_hwnd = self._window_hwnd(win) if (hwnd is None and win is not None) else int(hwnd or 0)
        self._thread_state.active_chat_hwnd = resolved_hwnd

    def _get_window_title_text(self, hwnd: int, win: Any = None) -> str:
        """Read live window title from Win32 HWND first, falling back to UIA Name."""
        if hwnd and hasattr(self._user32, "GetWindowTextLengthW") and hasattr(self._user32, "GetWindowTextW"):
            try:
                length = int(self._user32.GetWindowTextLengthW(hwnd) or 0)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 2)
                    copied = int(self._user32.GetWindowTextW(hwnd, buf, length + 2) or 0)
                    if copied > 0 and buf.value.strip():
                        return buf.value.strip()
            except Exception:
                pass
        return (getattr(win, "Name", "") or "").strip() if win is not None else ""

    def _is_window_foreground_ready(self, hwnd: int) -> tuple[bool, int, str]:
        """Verify ``hwnd`` is a live, visible, non-minimized foreground window."""
        if not hwnd:
            return False, 0, "WECHAT_WINDOW_NOT_FOUND"
        if hasattr(self._user32, "IsWindow") and not self._user32.IsWindow(hwnd):
            return False, 0, "WECHAT_WINDOW_NOT_FOUND"
        if not self._user32.IsWindowVisible(hwnd) or self._user32.IsIconic(hwnd):
            return False, int(self._user32.GetForegroundWindow() or 0), "WECHAT_WINDOW_MINIMIZED"
        fg_hwnd = int(self._user32.GetForegroundWindow() or 0)
        if fg_hwnd != hwnd:
            return False, fg_hwnd, "WECHAT_NOT_FOREGROUND"
        return True, fg_hwnd, ""

    def _bring_hwnd_to_foreground(
        self,
        hwnd: int,
        win: Any = None,
        *,
        poll_attempts: int = 6,
        poll_sleep_s: float = 0.04,
    ) -> ForegroundFocusResult:
        """Explicitly restore and activate ``hwnd`` into the foreground, using AttachThreadInput when needed.

        Returns ``ok=True`` ONLY after verifying ``GetForegroundWindow() == hwnd`` and visible/non-iconic.
        """
        if not hwnd:
            return ForegroundFocusResult(
                ok=False,
                hwnd=0,
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="Target WeChat window has no valid HWND",
            )
        if hasattr(self._user32, "IsWindow") and not self._user32.IsWindow(hwnd):
            return ForegroundFocusResult(
                ok=False,
                hwnd=hwnd,
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail=f"Target WeChat HWND {hwnd} is no longer a valid window",
            )

        if self._user32.IsIconic(hwnd):
            self._user32.ShowWindow(hwnd, _SW_RESTORE)
            time.sleep(0.10)
        elif not self._user32.IsWindowVisible(hwnd):
            self._user32.ShowWindow(hwnd, _SW_SHOW)
            time.sleep(0.08)

        ready, actual_fg, _code = self._is_window_foreground_ready(hwnd)
        if ready:
            return ForegroundFocusResult(ok=True, hwnd=hwnd, actual_foreground_hwnd=actual_fg, detail="Already foreground")

        def _poll_until_foreground(attempts: int) -> tuple[bool, int, str]:
            last_fg = int(self._user32.GetForegroundWindow() or 0)
            last_code = "WECHAT_FOREGROUND_FAILED"
            for idx in range(max(1, attempts)):
                ok_now, last_fg, code_now = self._is_window_foreground_ready(hwnd)
                if ok_now:
                    return True, last_fg, ""
                last_code = code_now or last_code
                if idx + 1 < attempts and poll_sleep_s > 0:
                    time.sleep(poll_sleep_s)
            return False, last_fg, last_code

        # Attempt 1: standard BringWindowToTop + SetForegroundWindow (+ UIA SetActive)
        if hasattr(self._user32, "BringWindowToTop"):
            try:
                self._user32.BringWindowToTop(hwnd)
            except Exception:
                pass
        sfg_ok = bool(self._user32.SetForegroundWindow(hwnd))
        if win is not None:
            try:
                win.SetActive()
            except Exception:
                pass
        ok_now, actual_fg, last_code = _poll_until_foreground(2)
        if ok_now:
            return ForegroundFocusResult(
                ok=True,
                hwnd=hwnd,
                actual_foreground_hwnd=actual_fg,
                detail="Activated foreground via SetForegroundWindow",
            )

        # Attempt 2: AttachThreadInput handoff to overcome Windows background-process foreground lock
        attach_attempted = False
        attach_succeeded = False
        attach_failures: list[str] = []
        if hasattr(self._user32, "AttachThreadInput") and hasattr(self._kernel32, "GetCurrentThreadId"):
            cur_tid = int(self._kernel32.GetCurrentThreadId() or 0)
            fg_hwnd_before = int(self._user32.GetForegroundWindow() or 0)
            fg_tid = int(self._user32.GetWindowThreadProcessId(fg_hwnd_before, None) or 0) if fg_hwnd_before else 0
            target_tid = int(self._user32.GetWindowThreadProcessId(hwnd, None) or 0)
            pairs_to_attach: list[tuple[int, int]] = []
            if cur_tid and fg_tid and fg_tid != cur_tid:
                pairs_to_attach.append((cur_tid, fg_tid))
            if cur_tid and target_tid and target_tid != cur_tid and target_tid != fg_tid:
                pairs_to_attach.append((cur_tid, target_tid))

            attached_pairs: list[tuple[int, int]] = []
            try:
                for t1, t2 in pairs_to_attach:
                    attach_attempted = True
                    if self._user32.AttachThreadInput(t1, t2, 1):
                        attached_pairs.append((t1, t2))
                        attach_succeeded = True
                    else:
                        attach_failures.append(f"({t1}->{t2})")

                self._user32.ShowWindow(hwnd, _SW_RESTORE if self._user32.IsIconic(hwnd) else _SW_SHOW)
                if hasattr(self._user32, "BringWindowToTop"):
                    self._user32.BringWindowToTop(hwnd)
                sfg_ok = bool(self._user32.SetForegroundWindow(hwnd)) or sfg_ok
                if hasattr(self._user32, "SetActiveWindow"):
                    self._user32.SetActiveWindow(hwnd)
                if hasattr(self._user32, "SetFocus"):
                    self._user32.SetFocus(hwnd)
            finally:
                for t1, t2 in reversed(attached_pairs):
                    try:
                        self._user32.AttachThreadInput(t1, t2, 0)
                    except Exception:
                        pass

            ok_now, actual_fg, last_code = _poll_until_foreground(poll_attempts)
            if ok_now:
                return ForegroundFocusResult(
                    ok=True,
                    hwnd=hwnd,
                    actual_foreground_hwnd=actual_fg,
                    attach_attempted=attach_attempted,
                    attach_succeeded=attach_succeeded,
                    detail="Activated foreground via AttachThreadInput + SetForegroundWindow",
                )

        # Attempt 3: temporary TOPMOST -> NOTOPMOST z-order nudge + SetForegroundWindow
        if hasattr(self._user32, "SetWindowPos"):
            try:
                flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW
                self._user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, flags)
                self._user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0, flags)
                sfg_ok = bool(self._user32.SetForegroundWindow(hwnd)) or sfg_ok
            except Exception:
                pass
            ok_now, actual_fg, last_code = _poll_until_foreground(2)
            if ok_now:
                return ForegroundFocusResult(
                    ok=True,
                    hwnd=hwnd,
                    actual_foreground_hwnd=actual_fg,
                    attach_attempted=attach_attempted,
                    attach_succeeded=attach_succeeded,
                    detail="Activated foreground via SetWindowPos + SetForegroundWindow",
                )

        err_code = "WECHAT_WINDOW_MINIMIZED" if last_code == "WECHAT_WINDOW_MINIMIZED" else "WECHAT_FOREGROUND_FAILED"
        attach_info = (
            f"attach_failed={','.join(attach_failures)}"
            if attach_failures
            else f"attach_attempted={attach_attempted}, attach_succeeded={attach_succeeded}"
        )
        return ForegroundFocusResult(
            ok=False,
            hwnd=hwnd,
            actual_foreground_hwnd=actual_fg,
            attach_attempted=attach_attempted,
            attach_succeeded=attach_succeeded,
            error_code=err_code,
            detail=(
                f"SetForegroundWindow/AttachThreadInput failed to foreground WeChat HWND={hwnd} "
                f"(actual_foreground_hwnd={actual_fg}, sfg_ok={sfg_ok}, {attach_info})"
            ),
        )

    def _get_active_send_context(self) -> Optional[SendContext]:
        ts = getattr(self, "_thread_state", None)
        return getattr(ts, "send_context", None) if ts is not None else None

    @contextmanager
    def ui_session(self) -> Iterator[SendContext]:
        """Run a full UI send lifecycle inside one COM apartment, restoring user desktop state on exit."""
        with _com_thread_scope(self._ole32, self._thread_state):
            ctx = self.capture_send_context()
            self._thread_state.send_context = ctx
            self._set_active_chat_window(None, detached=False)
            try:
                yield ctx
            finally:
                self._thread_state.send_context = None
                self.restore_send_context(ctx)

    def _get_process_image_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        handle = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = ctypes.c_uint(len(buf))
            if self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            self._kernel32.CloseHandle(handle)

    def _get_user_idle_ms(self) -> Optional[int]:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not self._user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        tick_now = int(self._kernel32.GetTickCount())
        return _compute_idle_ms(tick_now, int(lii.dwTime))

    def wait_for_user_idle(
        self,
        *,
        idle_threshold_ms: Optional[int] = None,
        max_wait_ms: Optional[int] = None,
        poll_interval_s: float = 0.1,
    ) -> tuple[bool, int]:
        """Pause briefly while the user is actively typing or moving the mouse to avoid interrupting them."""
        threshold = self.idle_threshold_ms if idle_threshold_ms is None else max(0, int(idle_threshold_ms))
        cap = self.idle_wait_max_ms if max_wait_ms is None else max(0, int(max_wait_ms))
        if threshold <= 0:
            return True, 0
        deadline = time.monotonic() + (cap / 1000.0)
        last_idle = 0
        while True:
            idle_ms = self._get_user_idle_ms()
            if idle_ms is None:
                return True, 0
            last_idle = idle_ms
            if idle_ms >= threshold:
                return True, idle_ms
            now = time.monotonic()
            if now >= deadline:
                return False, last_idle
            time.sleep(min(poll_interval_s, max(0.01, deadline - now)))

    def _read_clipboard_text(self) -> tuple[bool, Optional[str]]:
        """Read current Unicode text from the Windows clipboard without altering it."""
        if not self._user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return False, None
        if not self._user32.OpenClipboard(None):
            return False, None
        try:
            hmem = self._user32.GetClipboardData(_CF_UNICODETEXT)
            if not hmem:
                return False, None
            ptr = self._kernel32.GlobalLock(hmem)
            if not ptr:
                return False, None
            try:
                return True, ctypes.wstring_at(ptr)
            finally:
                self._kernel32.GlobalUnlock(hmem)
        finally:
            self._user32.CloseClipboard()

    def capture_send_context(self) -> SendContext:
        """Snapshot foreground window, cursor position, and clipboard text before UI automation."""
        ctx = SendContext()
        if self.restore_focus:
            try:
                ctx.prev_foreground_hwnd = int(self._user32.GetForegroundWindow() or 0)
            except Exception:
                ctx.prev_foreground_hwnd = 0
        try:
            pt = _POINT()
            if self._user32.GetCursorPos(ctypes.byref(pt)):
                ctx.prev_cursor_pos = (int(pt.x), int(pt.y))
        except Exception:
            ctx.prev_cursor_pos = None
        if self.restore_clipboard:
            try:
                had_text, text_val = self._read_clipboard_text()
                ctx.clipboard_had_text = had_text
                ctx.clipboard_text = text_val
            except Exception:
                pass
        return ctx

    def restore_send_context(self, ctx: Optional[SendContext]) -> None:
        """Best-effort restore of cursor, clipboard text, and prior foreground window. Never raises."""
        if ctx is None:
            return
        if ctx.cursor_moved and ctx.prev_cursor_pos is not None:
            try:
                self._user32.SetCursorPos(ctx.prev_cursor_pos[0], ctx.prev_cursor_pos[1])
            except Exception:
                pass
        if self.restore_clipboard and ctx.clipboard_modified and ctx.clipboard_had_text and ctx.clipboard_text is not None:
            try:
                self._set_clipboard_text(ctx.clipboard_text, mark_modified=False)
            except Exception:
                pass
        if self.restore_focus and ctx.prev_foreground_hwnd and ctx.prev_foreground_hwnd != ctx.target_hwnd:
            try:
                if self._user32.IsWindow(ctx.prev_foreground_hwnd):
                    self._bring_hwnd_to_foreground(ctx.prev_foreground_hwnd, poll_attempts=1, poll_sleep_s=0.0)
            except Exception:
                pass

    @staticmethod
    def _window_hwnd(win: Any) -> int:
        try:
            return int(getattr(win, "NativeWindowHandle", 0) or 0)
        except Exception:
            return 0

    def _is_desktop_locked_or_non_interactive(self) -> tuple[bool, bool, str]:
        """Use OpenInputDesktop to detect Win+L lock screen or disconnected RDP session."""
        DESKTOP_SWITCHDESKTOP = 0x0100
        hdesk = self._user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            err = ctypes.get_last_error()
            return True, False, f"OpenInputDesktop failed (err={err}); desktop locked or RDP disconnected"
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = ctypes.c_uint(0)
            ok = self._user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))
            name = buf.value if ok else ""
            if name and name.lower() != "default":
                return True, False, f"Active desktop is {name!r} (not interactive Default desktop)"
            return False, True, f"Desktop {name or 'Default'} interactive"
        finally:
            self._user32.CloseDesktop(hdesk)

    def _find_wechat_window(self) -> Any:
        root = self._auto.GetRootControl()
        for child in root.GetChildren():
            cls_name = (getattr(child, "ClassName", "") or "").strip()
            name = (getattr(child, "Name", "") or "").strip()
            if name in _MAIN_WECHAT_TITLES and (
                cls_name in self._WECHAT_CLASS_NAMES
                or _is_wechat_process_name(self._get_process_image_name(_control_pid(child)))
            ):
                return child
        # Fallback for older WeChat builds whose main window title may differ from '微信'/'WeChat'
        for child in root.GetChildren():
            cls_name = (getattr(child, "ClassName", "") or "").strip()
            if cls_name in ("WeChatMainWndForPC", "mmui::MainWindow"):
                return child
        return None

    def _wechat_pids_from_root(self, root: Any) -> set[int]:
        pids: set[int] = set()
        main_win = self._get_cached_window() or self._find_wechat_window()
        if main_win is not None:
            pid = _control_pid(main_win)
            if pid:
                pids.add(pid)
        return pids

    @_with_com_thread
    def list_detached_chat_titles(self) -> list[str]:
        root = self._auto.GetRootControl()
        return _list_detached_chat_titles_in_root(
            root,
            wechat_pids=self._wechat_pids_from_root(root),
            get_process_name=self._get_process_image_name,
        )

    def _focus_detached_composer(self, win: Any, *, expected_hwnd: int = 0) -> bool:
        """Ensure keyboard focus sits inside the pinned detached chat window's text input box."""
        hwnd = self._window_hwnd(win)
        if expected_hwnd and hwnd != expected_hwnd:
            return False
        if hwnd:
            ready, _fg, _code = self._is_window_foreground_ready(hwnd)
            if not ready:
                return False

        # Tier 1: accessible UIA EditControl / DocumentControl (WeChat 3.x)
        queue: list[tuple[Any, int]] = [(win, 0)]
        visited = 0
        best_edit: Any = None
        best_bottom = -1
        while queue and visited < 200:
            ctrl, depth = queue.pop(0)
            visited += 1
            ctype = (getattr(ctrl, "ControlTypeName", "") or "").strip()
            if depth >= 1 and ctype in _INPUT_CONTROL_TYPES:
                coords = _rect_coords(ctrl)
                bottom = coords[3] if coords else 0
                if bottom >= best_bottom:
                    best_bottom = bottom
                    best_edit = ctrl
            if depth < 6:
                try:
                    for sub in ctrl.GetChildren():
                        queue.append((sub, depth + 1))
                except Exception:
                    continue
        if best_edit is not None:
            try:
                best_edit.SetFocus()
                time.sleep(0.05)
                if hwnd:
                    return self._is_window_foreground_ready(hwnd)[0]
                return True
            except Exception:
                pass

        # Tier 2: WeChat 4.2 opaque Qt detached window — click safely inside bottom composer area
        win_coords = _rect_coords(win)
        if win_coords is None:
            return False
        pt = _compute_detached_input_click_point(win_coords)
        if pt is None:
            return False
        if hwnd and not self._is_window_foreground_ready(hwnd)[0]:
            return False
        self._mouse_left_click(pt[0], pt[1])
        time.sleep(0.08)
        if hwnd:
            return self._is_window_foreground_ready(hwnd)[0]
        return True

    @_with_com_thread
    def focus_detached_composer(self, *, expected_hwnd: int = 0) -> bool:
        """Focus the pinned detached chat window's composer AFTER title verification succeeds."""
        win = self._get_active_chat_window()
        pinned_hwnd = self._get_active_chat_hwnd()
        if win is None:
            return False
        target_hwnd = expected_hwnd or pinned_hwnd or self._window_hwnd(win)
        if expected_hwnd and pinned_hwnd and pinned_hwnd != expected_hwnd:
            return False
        return self._focus_detached_composer(win, expected_hwnd=target_hwnd)

    @_with_com_thread
    def try_focus_detached_chat_detail(self, expected_title: str) -> DetachedFocusResult:
        """Locate a detached WeChat window, explicitly restore it to foreground, and verify foreground ownership."""
        root = self._auto.GetRootControl()
        main_win = self._get_cached_window() or self._find_wechat_window()
        exclude_hwnds = {self._window_hwnd(main_win)} if main_win is not None and self._window_hwnd(main_win) else set()
        win = _find_detached_chat_window_in_root(
            root,
            expected_title,
            wechat_pids=self._wechat_pids_from_root(root),
            get_process_name=self._get_process_image_name,
            exclude_hwnds=exclude_hwnds,
        )
        if win is None:
            self._set_active_chat_window(None, detached=False, hwnd=0)
            return DetachedFocusResult(found=False, focused=False)

        hwnd = self._window_hwnd(win)
        if not hwnd:
            self._set_active_chat_window(None, detached=False, hwnd=0)
            return DetachedFocusResult(
                found=True,
                focused=False,
                error_code="WECHAT_FOREGROUND_FAILED",
                detail=f"Detached WeChat window for {expected_title!r} has no valid HWND",
            )

        fg_res = self._bring_hwnd_to_foreground(hwnd, win)
        if not fg_res.ok:
            self._set_active_chat_window(None, detached=False, hwnd=0)
            return DetachedFocusResult(
                found=True,
                focused=False,
                hwnd=hwnd,
                actual_foreground_hwnd=fg_res.actual_foreground_hwnd,
                error_code=fg_res.error_code or "WECHAT_FOREGROUND_FAILED",
                detail=fg_res.detail,
            )

        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.target_hwnd = hwnd
        self._set_active_chat_window(win, detached=True, hwnd=hwnd)
        return DetachedFocusResult(
            found=True,
            focused=True,
            hwnd=hwnd,
            actual_foreground_hwnd=fg_res.actual_foreground_hwnd,
            detail=fg_res.detail,
        )

    @_with_com_thread
    def try_focus_detached_chat(self, expected_title: str) -> bool:
        """Locate and foreground-activate a detached WeChat chat window (bool compatibility wrapper)."""
        res = self.try_focus_detached_chat_detail(expected_title)
        if not res.focused:
            return False
        return self.focus_detached_composer(expected_hwnd=res.hwnd)

    @_with_com_thread
    def verify_detached_chat_title_detail(
        self,
        expected_title: str,
        *,
        expected_hwnd: int = 0,
    ) -> TitleVerifyResult:
        """Verify pinned detached HWND is still foreground BEFORE checking its title."""
        win = self._get_active_chat_window()
        pinned_hwnd = self._get_active_chat_hwnd()
        if win is None:
            return TitleVerifyResult(
                verified=False,
                method="detached_window",
                error_code="DETACHED_WINDOW_NOT_FOUND",
                detail=f"Detached WeChat chat window for {expected_title!r} not found",
            )
        hwnd = pinned_hwnd or self._window_hwnd(win)
        if expected_hwnd and hwnd != expected_hwnd:
            return TitleVerifyResult(
                verified=False,
                method="detached_window",
                error_code="WINDOW_HANDLE_MISMATCH",
                detail=f"Detached window HWND changed ({hwnd} != {expected_hwnd}); refusing title check",
                hwnd=hwnd,
            )
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                return TitleVerifyResult(
                    verified=False,
                    method="detached_window",
                    error_code=err_code,
                    detail=(
                        f"Detached WeChat window HWND={hwnd} is not foreground "
                        f"(actual_foreground_hwnd={fg_hwnd}); aborting before title verification"
                    ),
                    hwnd=hwnd,
                )

        name = self._get_window_title_text(hwnd, win)
        if _matches_chat_header_title(name, expected_title):
            return TitleVerifyResult(
                verified=True,
                method="detached_window",
                detail=f"Matched WeChat detached chat window title {name!r} (hwnd={hwnd})",
                observed_titles=(name,),
                hwnd=hwnd,
            )
        return TitleVerifyResult(
            verified=False,
            method="detached_window",
            error_code="WINDOW_TITLE_MISMATCH",
            detail=f"Detached WeChat window title {name!r} did not match {expected_title!r}",
            observed_titles=(name,) if name else (),
            hwnd=hwnd,
        )

    def _capture_wechat_header_png(self, win: Any, header_rect: tuple[int, int, int, int]) -> Optional[bytes]:
        """Capture ONLY the WeChat window's right-top chat header region into PNG bytes."""
        hwnd = self._window_hwnd(win)
        if not hwnd:
            return None
        win_coords = _rect_coords(win)
        if win_coords is None:
            return None
        w_left, w_top, w_right, w_bottom = win_coords
        h_left, h_top, h_right, h_bottom = header_rect
        crop_w = h_right - h_left
        crop_h = h_bottom - h_top
        rel_x = h_left - w_left
        rel_y = h_top - w_top
        win_w = w_right - w_left
        win_h = w_bottom - w_top
        if crop_w <= 0 or crop_h <= 0 or win_w <= 0 or win_h <= 0:
            return None

        # Prefer PrintWindow(PW_RENDERFULLCONTENT) on the WeChat HWND; fallback to foreground screen BitBlt of the exact crop.
        bgra = self._capture_via_print_window(hwnd, win_w, win_h, rel_x, rel_y, crop_w, crop_h)
        if bgra is None:
            bgra = self._capture_via_foreground_bitblt(hwnd, h_left, h_top, crop_w, crop_h)
        if bgra is None:
            return None
        try:
            return _encode_bgra_to_png(bgra, crop_w, crop_h)
        except Exception as exc:
            logger.debug("Header PNG encoding failed: %s", exc)
            return None

    def _capture_via_print_window(
        self, hwnd: int, win_w: int, win_h: int, rel_x: int, rel_y: int, crop_w: int, crop_h: int
    ) -> Optional[bytes]:
        win_dc = self._user32.GetWindowDC(hwnd)
        if not win_dc:
            return None
        mem_dc = None
        full_bmp = None
        crop_dc = None
        crop_bmp = None
        try:
            mem_dc = self._gdi32.CreateCompatibleDC(win_dc)
            full_bmp = self._gdi32.CreateCompatibleBitmap(win_dc, win_w, win_h)
            if not mem_dc or not full_bmp:
                return None
            old_full = self._gdi32.SelectObject(mem_dc, full_bmp)
            try:
                ok = self._user32.PrintWindow(hwnd, mem_dc, _PW_RENDERFULLCONTENT)
                if not ok:
                    return None
                crop_dc = self._gdi32.CreateCompatibleDC(win_dc)
                crop_bmp = self._gdi32.CreateCompatibleBitmap(win_dc, crop_w, crop_h)
                if not crop_dc or not crop_bmp:
                    return None
                old_crop = self._gdi32.SelectObject(crop_dc, crop_bmp)
                try:
                    if not self._gdi32.BitBlt(crop_dc, 0, 0, crop_w, crop_h, mem_dc, rel_x, rel_y, _SRCCOPY):
                        return None
                    buf = self._read_bitmap_bgra(crop_dc, crop_bmp, crop_w, crop_h)
                    # Reject all-black frames (some GPU surfaces ignore PrintWindow)
                    if buf and any(b != 0 for b in buf[::16]):
                        return buf
                    return None
                finally:
                    self._gdi32.SelectObject(crop_dc, old_crop)
            finally:
                self._gdi32.SelectObject(mem_dc, old_full)
        finally:
            if crop_bmp:
                self._gdi32.DeleteObject(crop_bmp)
            if crop_dc:
                self._gdi32.DeleteDC(crop_dc)
            if full_bmp:
                self._gdi32.DeleteObject(full_bmp)
            if mem_dc:
                self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(hwnd, win_dc)

    def _capture_via_foreground_bitblt(
        self, hwnd: int, screen_x: int, screen_y: int, crop_w: int, crop_h: int
    ) -> Optional[bytes]:
        if int(self._user32.GetForegroundWindow() or 0) != hwnd:
            return None
        scr_dc = self._user32.GetDC(None)
        if not scr_dc:
            return None
        mem_dc = None
        bmp = None
        try:
            mem_dc = self._gdi32.CreateCompatibleDC(scr_dc)
            bmp = self._gdi32.CreateCompatibleBitmap(scr_dc, crop_w, crop_h)
            if not mem_dc or not bmp:
                return None
            old = self._gdi32.SelectObject(mem_dc, bmp)
            try:
                if not self._gdi32.BitBlt(mem_dc, 0, 0, crop_w, crop_h, scr_dc, screen_x, screen_y, _SRCCOPY):
                    return None
                return self._read_bitmap_bgra(mem_dc, bmp, crop_w, crop_h)
            finally:
                self._gdi32.SelectObject(mem_dc, old)
        finally:
            if bmp:
                self._gdi32.DeleteObject(bmp)
            if mem_dc:
                self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(None, scr_dc)

    def _read_bitmap_bgra(self, hdc: Any, hbmp: Any, width: int, height: int) -> Optional[bytes]:
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        buf = ctypes.create_string_buffer(width * height * 4)
        lines = self._gdi32.GetDIBits(hdc, hbmp, 0, height, buf, ctypes.byref(bmi), _DIB_RGB_COLORS)
        if not lines:
            return None
        return buf.raw

    def _capture_screen_crop_png(self, rect: tuple[int, int, int, int]) -> Optional[bytes]:
        left, top, right, bottom = rect
        crop_w = right - left
        crop_h = bottom - top
        if crop_w <= 0 or crop_h <= 0:
            return None
        scr_dc = self._user32.GetDC(None)
        if not scr_dc:
            return None
        mem_dc = None
        bmp = None
        try:
            mem_dc = self._gdi32.CreateCompatibleDC(scr_dc)
            bmp = self._gdi32.CreateCompatibleBitmap(scr_dc, crop_w, crop_h)
            if not mem_dc or not bmp:
                return None
            old = self._gdi32.SelectObject(mem_dc, bmp)
            try:
                if not self._gdi32.BitBlt(mem_dc, 0, 0, crop_w, crop_h, scr_dc, left, top, _SRCCOPY):
                    return None
                bgra = self._read_bitmap_bgra(mem_dc, bmp, crop_w, crop_h)
                if not bgra:
                    return None
                return _encode_bgra_to_png(bgra, crop_w, crop_h)
            finally:
                self._gdi32.SelectObject(mem_dc, old)
        except Exception:
            return None
        finally:
            if bmp:
                self._gdi32.DeleteObject(bmp)
            if mem_dc:
                self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(None, scr_dc)

    def _mouse_left_click(self, x: int, y: int) -> None:
        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.cursor_moved = True
        self._user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
        self._user32.mouse_event(_MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        self._user32.mouse_event(_MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def _mouse_double_click(self, x: int, y: int) -> None:
        self._mouse_left_click(x, y)
        time.sleep(0.06)
        self._user32.mouse_event(_MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        self._user32.mouse_event(_MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def _mouse_right_click(self, x: int, y: int) -> None:
        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.cursor_moved = True
        self._user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
        self._user32.mouse_event(_MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        self._user32.mouse_event(_MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)

    @_with_com_thread
    def focus_main_composer(self) -> None:
        """Focus the main WeChat window's right-pane composer box for direct sends without Ctrl+F."""
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return
        win_coords = _rect_coords(win)
        min_x = win_coords[0] + int((win_coords[2] - win_coords[0]) * 0.28) if win_coords else 0
        queue: list[tuple[Any, int]] = [(win, 0)]
        visited = 0
        best_edit: Any = None
        best_bottom = -1
        while queue and visited < 220:
            ctrl, depth = queue.pop(0)
            visited += 1
            ctype = (getattr(ctrl, "ControlTypeName", "") or "").strip()
            if depth >= 1 and ctype in _INPUT_CONTROL_TYPES:
                coords = _rect_coords(ctrl)
                if coords and coords[0] >= min_x and coords[3] >= best_bottom:
                    best_bottom = coords[3]
                    best_edit = ctrl
            if depth < 7:
                try:
                    for sub in ctrl.GetChildren():
                        queue.append((sub, depth + 1))
                except Exception:
                    continue
        if best_edit is not None:
            try:
                best_edit.SetFocus()
                time.sleep(0.05)
                return
            except Exception:
                pass
        if win_coords is None:
            return
        pt = _compute_main_input_click_point(win_coords)
        if pt is None:
            return
        hwnd = self._window_hwnd(win)
        if hwnd and int(self._user32.GetForegroundWindow() or 0) != hwnd:
            return
        self._mouse_left_click(pt[0], pt[1])
        time.sleep(0.08)

    def _find_sidebar_item_screen_point(self, win: Any, expected_title: str) -> Optional[tuple[int, int]]:
        """Locate the target chat row in the main window's left session list (UIA first, then boxed OCR)."""
        win_coords = _rect_coords(win)
        if win_coords is None:
            return None
        sidebar_rect = _compute_session_sidebar_rect(win_coords)
        if sidebar_rect is None:
            return None
        s_left, s_top, s_right, s_bottom = sidebar_rect

        # Tier 1: accessible UIA ListItemControl inside the left session list (WeChat 3.x)
        queue: list[tuple[Any, int]] = [(win, 0)]
        visited = 0
        while queue and visited < 300:
            ctrl, depth = queue.pop(0)
            visited += 1
            if depth >= 1:
                ctype = (getattr(ctrl, "ControlTypeName", "") or "").strip()
                if ctype in {"ListItemControl", "TextControl", "PaneControl"}:
                    coords = _rect_coords(ctrl)
                    if coords and coords[0] >= s_left - 24 and coords[2] <= s_right + 24 and coords[1] >= s_top and coords[3] <= s_bottom:
                        name = (getattr(ctrl, "Name", "") or "").strip()
                        if _matches_chat_header_title(name, expected_title):
                            return (coords[0] + coords[2]) // 2, (coords[1] + coords[3]) // 2
            if depth < 8:
                try:
                    for sub in ctrl.GetChildren():
                        queue.append((sub, depth + 1))
                except Exception:
                    continue

        # Tier 2: WeChat 4.2 Qt self-drawn session list — capture sidebar crop and locate via boxed OCR
        png_bytes = self._capture_wechat_header_png(win, sidebar_rect)
        if not png_bytes:
            return None
        boxes = self._boxed_ocr_fn(png_bytes)
        if not boxes:
            return None
        match = _find_ocr_box_matching_title(boxes, expected_title)
        if match is None:
            return None
        rel_x, rel_y = match.center
        return s_left + rel_x, s_top + rel_y

    def _try_click_popout_menu_item(self, root: Any, anchor_xy: tuple[int, int]) -> bool:
        """Click WeChat's context menu item '独立窗口显示' / '在独立窗口中打开' via UIA or screen OCR."""
        # Tier 1: UIA MenuItemControl across top-level popups
        queue: list[tuple[Any, int]] = [(root, 0)]
        visited = 0
        while queue and visited < 240:
            ctrl, depth = queue.pop(0)
            visited += 1
            ctype = (getattr(ctrl, "ControlTypeName", "") or "").strip()
            if depth >= 1 and ctype in {"MenuItemControl", "ListItemControl", "TextControl", "ButtonControl"}:
                name = _normalize_ocr_line(getattr(ctrl, "Name", "") or "").lower()
                if name and any(kw in name for kw in _POPOUT_MENU_KEYWORDS):
                    coords = _rect_coords(ctrl)
                    if coords:
                        self._mouse_left_click((coords[0] + coords[2]) // 2, (coords[1] + coords[3]) // 2)
                        return True
            if depth < 4:
                try:
                    for sub in ctrl.GetChildren():
                        queue.append((sub, depth + 1))
                except Exception:
                    continue

        # Tier 2: Screen-crop OCR around the right-click anchor for Qt self-drawn popup menus
        ax, ay = anchor_xy
        crop_rect = (max(0, ax - 24), max(0, ay - 260), ax + 340, ay + 360)
        png_bytes = self._capture_screen_crop_png(crop_rect)
        if not png_bytes:
            return False
        boxes = self._boxed_ocr_fn(png_bytes)
        if not boxes:
            return False
        match = _find_ocr_box_matching_popout_menu(boxes)
        if match is None:
            return False
        rel_x, rel_y = match.center
        self._mouse_left_click(crop_rect[0] + rel_x, crop_rect[1] + rel_y)
        return True

    @_with_com_thread
    def prepare_detached_chat(self, search_target: str, expected_title: str) -> dict[str, Any]:
        """Automatically open and pop out a target WeChat chat into an independent window at startup."""
        title = (expected_title or search_target or "").strip()
        if not title:
            return {"prepared": False, "route": "failed", "error_code": "EXPECTED_TITLE_REQUIRED", "detail": "Empty target title"}

        root = self._auto.GetRootControl()
        main_win = self._get_cached_window() or self._find_wechat_window()
        exclude_hwnds = {self._window_hwnd(main_win)} if main_win is not None and self._window_hwnd(main_win) else set()
        pids = self._wechat_pids_from_root(root)

        if _find_detached_chat_window_in_root(
            root,
            title,
            wechat_pids=pids,
            get_process_name=self._get_process_image_name,
            exclude_hwnds=exclude_hwnds,
        ) is not None:
            return {"prepared": True, "route": "already_detached", "detail": f"Detached window for {title!r} is already open"}

        if not self.focus_wechat():
            return {"prepared": False, "route": "failed", "error_code": "WECHAT_FOCUS_FAILED", "detail": "Failed to focus WeChat main window"}

        main_win = self._get_cached_window() or self._find_wechat_window()
        if main_win is None:
            return {"prepared": False, "route": "failed", "error_code": "WECHAT_WINDOW_NOT_FOUND", "detail": "WeChat main window not found"}

        # Open target chat in main window if not already active
        vres = self.verify_active_chat_title_detail(title)
        if not vres.verified:
            self.search_and_open_chat(search_target or title)
            vres = self.verify_active_chat_title_detail(title)
            if not vres.verified:
                return {
                    "prepared": False,
                    "route": "failed",
                    "error_code": vres.error_code or "WINDOW_TITLE_MISMATCH",
                    "detail": vres.detail or f"Could not open chat {title!r} in WeChat main window",
                }

        # Locate the target row in the left session list and pop it out into a detached window
        sidebar_pt = self._find_sidebar_item_screen_point(main_win, title)
        if sidebar_pt is None:
            return {
                "prepared": True,
                "route": "main_window_ready",
                "detail": f"Opened {title!r} in main window (sidebar item not located for auto-detach; direct send ready)",
            }

        def _has_detached() -> bool:
            return (
                _find_detached_chat_window_in_root(
                    self._auto.GetRootControl(),
                    title,
                    wechat_pids=self._wechat_pids_from_root(self._auto.GetRootControl()),
                    get_process_name=self._get_process_image_name,
                    exclude_hwnds=exclude_hwnds,
                )
                is not None
            )

        # Attempt 1: double-click sidebar row (works on WeChat 3.x and builds supporting double-click popout)
        self._mouse_double_click(sidebar_pt[0], sidebar_pt[1])
        time.sleep(0.45)
        if _has_detached():
            return {"prepared": True, "route": "detached_created", "detail": f"Auto-detached {title!r} via sidebar double-click"}

        # Attempt 2: right-click sidebar row -> click '独立窗口显示' / '在独立窗口中打开' (WeChat 4.x standard)
        self._mouse_right_click(sidebar_pt[0], sidebar_pt[1])
        time.sleep(0.28)
        clicked_menu = self._try_click_popout_menu_item(self._auto.GetRootControl(), sidebar_pt)
        if clicked_menu:
            time.sleep(0.45)
            if _has_detached():
                return {"prepared": True, "route": "detached_created", "detail": f"Auto-detached {title!r} via context menu"}
        else:
            try:
                main_win.SendKeys("{Escape}")
            except Exception:
                pass

        return {
            "prepared": True,
            "route": "main_window_ready",
            "detail": f"Opened {title!r} in main window (auto-detach menu did not spawn detached window; direct send ready)",
        }

    @_with_com_thread
    def check_desktop_state(self) -> DesktopState:
        locked, interactive, detail = self._is_desktop_locked_or_non_interactive()
        win = None
        detached_titles: list[str] = []
        if not locked:
            win = self._find_wechat_window()
            try:
                root = self._auto.GetRootControl()
                pids = {_control_pid(win)} if win is not None and _control_pid(win) else set()
                detached_titles = _list_detached_chat_titles_in_root(
                    root,
                    wechat_pids=pids,
                    get_process_name=self._get_process_image_name,
                )
            except Exception:
                detached_titles = []
        self._set_cached_window(win)
        return DesktopState(
            desktop_locked=locked,
            interactive=interactive,
            wechat_running=(win is not None) or bool(detached_titles),
            detail=detail,
        )

    @_with_com_thread
    def focus_wechat_detail(self) -> ForegroundFocusResult:
        self._set_active_chat_window(None, detached=False, hwnd=0)
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return ForegroundFocusResult(
                ok=False,
                hwnd=0,
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="WeChat main window not found",
            )
        self._set_cached_window(win)
        hwnd = self._window_hwnd(win)
        if not hwnd:
            return ForegroundFocusResult(
                ok=False,
                hwnd=0,
                error_code="WECHAT_FOREGROUND_FAILED",
                detail="WeChat main window has no valid HWND",
            )
        fg_res = self._bring_hwnd_to_foreground(hwnd, win)
        if not fg_res.ok:
            return fg_res
        ctx = self._get_active_send_context()
        if ctx is not None:
            ctx.target_hwnd = hwnd
        self._set_active_chat_window(win, detached=False, hwnd=hwnd)
        return fg_res

    @_with_com_thread
    def focus_wechat(self) -> bool:
        return self.focus_wechat_detail().ok

    @_with_com_thread
    def search_and_open_chat(self, search_target: str) -> None:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
        hwnd = self._window_hwnd(win)
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                raise RuntimeError(f"{err_code}: main window HWND={hwnd} not foreground (actual={fg_hwnd})")
        win.SendKeys("{Ctrl}f")
        time.sleep(self.search_delay_s)
        win.SendKeys("{Ctrl}a{Back}")
        time.sleep(0.1)
        self._set_clipboard_text(search_target)
        win.SendKeys("{Ctrl}v")
        time.sleep(self.search_delay_s + 0.1)
        win.SendKeys("{Enter}")
        time.sleep(self.search_delay_s + 0.15)

    @_with_com_thread
    def verify_active_chat_title_detail(
        self,
        expected_title: str,
        *,
        expected_hwnd: int = 0,
    ) -> TitleVerifyResult:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="WeChat window disappeared before title verification",
            )
        hwnd = self._window_hwnd(win)
        if expected_hwnd and hwnd != expected_hwnd:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WINDOW_HANDLE_MISMATCH",
                detail=f"Main WeChat window HWND changed ({hwnd} != {expected_hwnd}); aborting before title verification",
                hwnd=hwnd,
            )
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                return TitleVerifyResult(
                    verified=False,
                    method="none",
                    error_code=err_code,
                    detail=f"WeChat main window HWND={hwnd} is not foreground (actual_foreground_hwnd={fg_hwnd}); aborting before title verification",
                    hwnd=hwnd,
                )
        res = _verify_title_with_uia_and_ocr(
            win,
            expected_title,
            capture_header_png=self._capture_wechat_header_png,
            ocr_png=self._header_ocr_fn,
        )
        return TitleVerifyResult(
            verified=res.verified,
            method=res.method,
            error_code=res.error_code,
            detail=res.detail,
            observed_titles=res.observed_titles,
            hwnd=hwnd,
        )

    @_with_com_thread
    def verify_active_chat_title(self, expected_title: str) -> bool:
        return self.verify_active_chat_title_detail(expected_title).verified

    @_with_com_thread
    def paste_and_send_text(self, text: str, *, expected_hwnd: int = 0) -> None:
        win = self._get_active_chat_window() or self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
        hwnd = self._get_active_chat_hwnd() or self._window_hwnd(win)
        if expected_hwnd and hwnd != expected_hwnd:
            raise PrePasteGuardError(
                "WINDOW_HANDLE_MISMATCH",
                f"Active WeChat HWND={hwnd} does not match verified HWND={expected_hwnd}; aborted before paste",
            )
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                raise PrePasteGuardError(
                    err_code,
                    f"WeChat window HWND={hwnd} lost foreground focus before paste (actual_foreground_hwnd={fg_hwnd})",
                )
        self._set_clipboard_text(text)
        # Re-verify foreground right after clipboard write before firing Ctrl+V / Enter
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                raise PrePasteGuardError(
                    err_code,
                    f"WeChat window HWND={hwnd} lost foreground focus immediately before Ctrl+V (actual_foreground_hwnd={fg_hwnd})",
                )
        win.SendKeys("{Ctrl}v")
        time.sleep(self.paste_delay_s)
        win.SendKeys("{Enter}")
        if self.post_send_restore_delay_s > 0:
            time.sleep(self.post_send_restore_delay_s)

    @_with_com_thread
    def paste_and_send_file(self, file_path: str, *, expected_hwnd: int = 0) -> None:
        resolved = Path(file_path).resolve()
        if not resolved.is_file():
            raise PrePasteGuardError("FILE_NOT_FOUND", f"File does not exist: {file_path}")
        win = self._get_active_chat_window() or self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
        hwnd = self._get_active_chat_hwnd() or self._window_hwnd(win)
        if expected_hwnd and hwnd != expected_hwnd:
            raise PrePasteGuardError(
                "WINDOW_HANDLE_MISMATCH",
                f"Active WeChat HWND={hwnd} does not match verified HWND={expected_hwnd}; aborted before file paste",
            )
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                raise PrePasteGuardError(
                    err_code,
                    f"WeChat window HWND={hwnd} lost foreground focus before file paste (actual_foreground_hwnd={fg_hwnd})",
                )
        self._set_clipboard_file(str(resolved))
        if hwnd:
            ready, fg_hwnd, err_code = self._is_window_foreground_ready(hwnd)
            if not ready:
                raise PrePasteGuardError(
                    err_code,
                    f"WeChat window HWND={hwnd} lost foreground focus immediately before Ctrl+V (actual_foreground_hwnd={fg_hwnd})",
                )
        win.SendKeys("{Ctrl}v")
        time.sleep(max(self.paste_delay_s, 0.5))
        win.SendKeys("{Enter}")
        if self.post_send_restore_delay_s > 0:
            time.sleep(self.post_send_restore_delay_s)

    def _set_clipboard_bytes(self, fmt: int, data: bytes, *, mark_modified: bool = True) -> None:
        if not self._user32.OpenClipboard(None):
            raise RuntimeError("OpenClipboard failed")
        try:
            self._user32.EmptyClipboard()
            hmem = self._kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not hmem:
                raise RuntimeError("GlobalAlloc failed")
            ptr = self._kernel32.GlobalLock(hmem)
            if not ptr:
                self._kernel32.GlobalFree(hmem)
                raise RuntimeError("GlobalLock failed")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                self._kernel32.GlobalUnlock(hmem)
            if not self._user32.SetClipboardData(fmt, hmem):
                self._kernel32.GlobalFree(hmem)
                raise RuntimeError("SetClipboardData failed")
            if mark_modified:
                ctx = self._get_active_send_context()
                if ctx is not None:
                    ctx.clipboard_modified = True
        finally:
            self._user32.CloseClipboard()

    def _set_clipboard_text(self, text: str, *, mark_modified: bool = True) -> None:
        data = text.encode("utf-16-le") + b"\x00\x00"
        self._set_clipboard_bytes(_CF_UNICODETEXT, data, mark_modified=mark_modified)

    def _set_clipboard_file(self, file_path: str, *, mark_modified: bool = True) -> None:
        resolved = str(Path(file_path).resolve())
        payload = _build_hdrop_payload([resolved])
        self._set_clipboard_bytes(_CF_HDROP, payload, mark_modified=mark_modified)
