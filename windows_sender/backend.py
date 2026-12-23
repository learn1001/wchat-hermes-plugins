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
_SW_RESTORE = 9
_PW_RENDERFULLCONTENT = 0x00000002
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0

_GROUP_COUNT_SUFFIX_RE = re.compile(r"^\s*[\(（]\s*\d+\s*[\)）]\s*$")
_EXCLUDED_HEADER_CONTROL_TYPES = frozenset({"EditControl", "DocumentControl", "ComboBoxControl"})
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_PAREN_SPACE_RE = re.compile(r"\s*([\(（])\s*(\d+)\s*([\)）])\s*$")


@dataclass(frozen=True)
class TitleVerifyResult:
    """Structured outcome of active WeChat chat header verification."""

    verified: bool
    method: str = "none"  # "uia" | "header_ocr" | "none"
    error_code: Optional[str] = None
    detail: str = ""
    observed_titles: tuple[str, ...] = ()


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

    _sig(user32, "OpenClipboard", [c_void_p], c_int)
    _sig(user32, "EmptyClipboard", [], c_int)
    _sig(user32, "SetClipboardData", [c_uint, c_void_p], c_void_p)
    _sig(user32, "CloseClipboard", [], c_int)

    # Desktop & window state checks
    _sig(user32, "OpenInputDesktop", [c_uint, c_int, c_uint], c_void_p)
    _sig(user32, "CloseDesktop", [c_void_p], c_int)
    _sig(user32, "GetUserObjectInformationW", [c_void_p, c_int, c_void_p, c_uint, ctypes.POINTER(c_uint)], c_int)
    _sig(user32, "GetForegroundWindow", [], c_void_p)
    _sig(user32, "IsIconic", [c_void_p], c_int)
    _sig(user32, "IsWindowVisible", [c_void_p], c_int)
    _sig(user32, "ShowWindow", [c_void_p, c_int], c_int)
    _sig(user32, "GetWindowRect", [c_void_p, c_void_p], c_int)
    _sig(user32, "GetWindowDC", [c_void_p], c_void_p)
    _sig(user32, "GetDC", [c_void_p], c_void_p)
    _sig(user32, "ReleaseDC", [c_void_p, c_void_p], c_int)
    _sig(user32, "PrintWindow", [c_void_p, c_void_p, c_uint], c_int)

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
    """Initialize COM on worker threads (e.g. ``asyncio.to_thread``) and tear down safely."""
    hr_raw = ole32.CoInitialize(None)
    hr_u32 = int(hr_raw) & 0xFFFFFFFF
    should_uninit = hr_u32 in (_S_OK, _S_FALSE)
    try:
        yield
    finally:
        if should_uninit:
            if thread_local is not None and hasattr(thread_local, "cached_window"):
                thread_local.cached_window = None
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
        header_ocr_fn: Optional[Callable[[bytes], Optional[list[str]]]] = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32UIABackend can only run on Windows")
        self.search_delay_s = search_delay_s
        self.paste_delay_s = paste_delay_s
        self._header_ocr_fn = header_ocr_fn or _default_local_header_ocr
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
            if cls_name in self._WECHAT_CLASS_NAMES or any(t == name for t in self._WECHAT_TITLE_HINTS):
                return child
        return None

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

    @_with_com_thread
    def check_desktop_state(self) -> DesktopState:
        locked, interactive, detail = self._is_desktop_locked_or_non_interactive()
        win = None
        if not locked:
            win = self._find_wechat_window()
        self._set_cached_window(win)
        return DesktopState(
            desktop_locked=locked,
            interactive=interactive,
            wechat_running=win is not None,
            detail=detail,
        )

    @_with_com_thread
    def focus_wechat(self) -> bool:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return False
        self._set_cached_window(win)
        try:
            hwnd = self._window_hwnd(win)
            if hwnd and self._user32.IsIconic(hwnd):
                self._user32.ShowWindow(hwnd, _SW_RESTORE)
                time.sleep(0.15)
            win.SetActive()
            win.SetTopmost(False)
            time.sleep(0.15)
            if hwnd and (not self._user32.IsWindowVisible(hwnd) or self._user32.IsIconic(hwnd)):
                return False
            return True
        except Exception:
            return False

    @_with_com_thread
    def search_and_open_chat(self, search_target: str) -> None:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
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
    def verify_active_chat_title_detail(self, expected_title: str) -> TitleVerifyResult:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            return TitleVerifyResult(
                verified=False,
                method="none",
                error_code="WECHAT_WINDOW_NOT_FOUND",
                detail="WeChat window disappeared before title verification",
            )
        hwnd = self._window_hwnd(win)
        if hwnd:
            if not self._user32.IsWindowVisible(hwnd) or self._user32.IsIconic(hwnd):
                return TitleVerifyResult(
                    verified=False,
                    method="none",
                    error_code="WECHAT_WINDOW_MINIMIZED",
                    detail="WeChat window is minimized or hidden",
                )
            fg_hwnd = int(self._user32.GetForegroundWindow() or 0)
            if fg_hwnd and fg_hwnd != hwnd:
                return TitleVerifyResult(
                    verified=False,
                    method="none",
                    error_code="WECHAT_NOT_FOREGROUND",
                    detail="WeChat window lost foreground focus before verification",
                )
        return _verify_title_with_uia_and_ocr(
            win,
            expected_title,
            capture_header_png=self._capture_wechat_header_png,
            ocr_png=self._header_ocr_fn,
        )

    @_with_com_thread
    def verify_active_chat_title(self, expected_title: str) -> bool:
        return self.verify_active_chat_title_detail(expected_title).verified

    @_with_com_thread
    def paste_and_send_text(self, text: str) -> None:
        win = self._get_cached_window() or self._find_wechat_window()
        if win is None:
            raise RuntimeError("WeChat window not found")
        hwnd = self._window_hwnd(win)
        if hwnd:
            fg_hwnd = int(self._user32.GetForegroundWindow() or 0)
            if fg_hwnd and fg_hwnd != hwnd:
                raise RuntimeError("WeChat window lost foreground focus before paste")
        self._set_clipboard_text(text)
        win.SendKeys("{Ctrl}v")
        time.sleep(self.paste_delay_s)
        win.SendKeys("{Enter}")

    def _set_clipboard_text(self, text: str) -> None:
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        data = text.encode("utf-16-le") + b"\x00\x00"
        if not self._user32.OpenClipboard(None):
            raise RuntimeError("OpenClipboard failed")
        try:
            self._user32.EmptyClipboard()
            hmem = self._kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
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
            if not self._user32.SetClipboardData(CF_UNICODETEXT, hmem):
                self._kernel32.GlobalFree(hmem)
                raise RuntimeError("SetClipboardData failed")
        finally:
            self._user32.CloseClipboard()
