from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import difflib
import hashlib
import io
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import mss
from PIL import Image, ImageDraw, ImageFont

try:
    import uiautomation as auto
except Exception:  # pragma: no cover - optional in non-Windows CI
    auto = None


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

JESSI_EXCLUDE_SUBSTRINGS = (
    "jessi side",
    "jessi launcher",
    "jessi ai",
    "jessi server",
    "start_jessi",
    "uvicorn",
    "jessi cursor overlay",
)

INTERACTIVE_CONTROL_TYPES = {
    "ButtonControl",
    "TabItemControl",
    "MenuItemControl",
    "HyperlinkControl",
    "EditControl",
    "ComboBoxControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ListItemControl",
    "TreeItemControl",
    "SplitButtonControl",
    "SliderControl",
    "SpinnerControl",
}

_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "alt": 0x12,
    "menu": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "bksp": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "capslock": 0x14,
    "printscreen": 0x2C,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    ";": 0xBA,
    "=": 0xBB,
    ",": 0xBC,
    "-": 0xBD,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "[": 0xDB,
    "\\": 0xDC,
    "]": 0xDD,
    "'": 0xDE,
}

# SendInput structures
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
KEYEVENTF_KEYUP = 0x0002


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUT_UNION)]


@dataclass
class ScreenMapping:
    """Maps between downscaled screenshot image coordinates and real screen pixels."""

    origin_x: int
    origin_y: int
    capture_w: int
    capture_h: int
    image_w: int
    image_h: int
    dpi_scale: float = 1.0

    def image_to_screen(self, ix: float, iy: float, logical: bool = False) -> tuple[int, int]:
        sx = self.capture_w / max(1, self.image_w)
        sy = self.capture_h / max(1, self.image_h)
        px = self.origin_x + ix * sx
        py = self.origin_y + iy * sy
        if logical and self.dpi_scale > 0:
            return round(px / self.dpi_scale), round(py / self.dpi_scale)
        return round(px), round(py)

    def screen_to_image(self, rx: float, ry: float, logical: bool = False) -> tuple[int, int]:
        if logical and self.dpi_scale > 0:
            rx = rx * self.dpi_scale
            ry = ry * self.dpi_scale
        sx = self.image_w / max(1, self.capture_w)
        sy = self.image_h / max(1, self.capture_h)
        ix = (rx - self.origin_x) * sx
        iy = (ry - self.origin_y) * sy
        return round(ix), round(iy)

    def rect_to_image(
        self, left: int, top: int, right: int, bottom: int, logical: bool = False
    ) -> dict[str, int]:
        il, it = self.screen_to_image(left, top, logical=logical)
        ir, ib = self.screen_to_image(right, bottom, logical=logical)
        return {
            "left": il,
            "top": it,
            "right": ir,
            "bottom": ib,
            "cx": round((il + ir) / 2),
            "cy": round((it + ib) / 2),
        }


@dataclass
class CaptureState:
    url: str = "/screenshot"
    image_b64: str = ""
    image_w: int = 0
    image_h: int = 0
    marks: list[dict[str, Any]] = field(default_factory=list)
    pointer: dict[str, int] | None = None
    mapping: ScreenMapping | None = None
    active_window: dict[str, Any] = field(default_factory=dict)
    uia_sparse: bool = False
    uia_note: str = ""
    frame_hash: str = ""

    def to_ui_frame(self) -> dict[str, Any]:
        return {
            "type": "ui_frame",
            "url": self.url,
            "image_w": self.image_w,
            "image_h": self.image_h,
            "marks": [
                {
                    "id": m["id"],
                    "name": m["name"],
                    "control_type": m["control_type"],
                    "rect": m["image_rect"],
                    "window": m.get("window", ""),
                }
                for m in self.marks
            ],
            "pointer": self.pointer,
            "window": self.active_window.get("title", ""),
        }


_STATE_LOCK = threading.Lock()
_LAST_CAPTURE: CaptureState | None = None
_LAST_EXPECTED_CURSOR: tuple[int, int] | None = None
_ESC_DOWN_SINCE: float | None = None


def get_last_capture() -> CaptureState | None:
    with _STATE_LOCK:
        return _LAST_CAPTURE


def set_last_capture(state: CaptureState | None) -> None:
    global _LAST_CAPTURE
    with _STATE_LOCK:
        _LAST_CAPTURE = state


def _set_last_capture(state: CaptureState) -> None:
    set_last_capture(state)


def reset_cursor_tracking() -> None:
    global _LAST_EXPECTED_CURSOR, _ESC_DOWN_SINCE
    with _STATE_LOCK:
        _LAST_EXPECTED_CURSOR = None
        _ESC_DOWN_SINCE = None


def set_expected_cursor(pos: tuple[int, int] | None) -> None:
    global _LAST_EXPECTED_CURSOR
    with _STATE_LOCK:
        _LAST_EXPECTED_CURSOR = pos


def get_expected_cursor() -> tuple[int, int] | None:
    with _STATE_LOCK:
        return _LAST_EXPECTED_CURSOR


class _CursorOverlay:
    """Click-through topmost transparent ring around Jessi's active cursor."""

    def __init__(self) -> None:
        self._hwnd: int = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._pos = (0, 0)
        self._visible = False
        self._size = 56
        self._lock = threading.Lock()

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def _ensure_started(self) -> bool:
        if os.name != "nt":
            return False
        if os.getenv("UI_CURSOR_OVERLAY", "true").lower() not in ("1", "true", "yes"):
            return False
        if self._thread and self._thread.is_alive():
            return bool(self._hwnd)
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=0.5)
        return bool(self._hwnd)

    def _run_loop(self) -> None:  # pragma: no cover - GUI desktop visual helper
        try:
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32
            kernel32 = ctypes.windll.kernel32
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = "JessiCursorOverlayClass"
            bg_key = 0x00010101  # RGB(1,1,1) transparent color key

            lres_type = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long
            user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.DefWindowProcW.restype = lres_type
            WNDPROC = ctypes.WINFUNCTYPE(
                lres_type,
                wt.HWND,
                wt.UINT,
                wt.WPARAM,
                wt.LPARAM,
            )

            class PAINTSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("hdc", wt.HDC),
                    ("fErase", wt.BOOL),
                    ("rcPaint", wt.RECT),
                    ("fRestore", wt.BOOL),
                    ("fIncUpdate", wt.BOOL),
                    ("rgbReserved", ctypes.c_byte * 32),
                ]

            def wnd_proc(hwnd, msg, wparam, lparam):
                if msg == 0x000F:  # WM_PAINT
                    ps = PAINTSTRUCT()
                    hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                    brush_bg = gdi32.CreateSolidBrush(bg_key)
                    rect = wt.RECT(0, 0, self._size, self._size)
                    user32.FillRect(hdc, ctypes.byref(rect), brush_bg)
                    gdi32.DeleteObject(brush_bg)

                    pen = gdi32.CreatePen(0, 4, 0x00F8BD38)  # BGR for #38bdf8 sky blue
                    old_pen = gdi32.SelectObject(hdc, pen)
                    old_brush = gdi32.SelectObject(hdc, gdi32.GetStockObject(5))  # NULL_BRUSH
                    gdi32.Ellipse(hdc, 6, 6, self._size - 6, self._size - 6)
                    gdi32.SelectObject(hdc, old_brush)
                    gdi32.SelectObject(hdc, old_pen)
                    gdi32.DeleteObject(pen)
                    user32.EndPaint(hwnd, ctypes.byref(ps))
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wnd_proc_ref = WNDPROC(wnd_proc)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wt.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wt.HINSTANCE),
                    ("hIcon", wt.HANDLE),
                    ("hCursor", wt.HANDLE),
                    ("hbrBackground", wt.HANDLE),
                    ("lpszMenuName", wt.LPCWSTR),
                    ("lpszClassName", wt.LPCWSTR),
                ]

            wc = WNDCLASSW()
            wc.lpfnWndProc = self._wnd_proc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            user32.RegisterClassW(ctypes.byref(wc))

            ex_style = (
                0x00080000  # WS_EX_LAYERED
                | 0x00000020  # WS_EX_TRANSPARENT
                | 0x00000008  # WS_EX_TOPMOST
                | 0x00000080  # WS_EX_TOOLWINDOW
                | 0x08000000  # WS_EX_NOACTIVATE
            )
            style = 0x80000000  # WS_POPUP
            hwnd = user32.CreateWindowExW(
                ex_style,
                cls_name,
                "Jessi Cursor Overlay",
                style,
                0,
                0,
                self._size,
                self._size,
                0,
                0,
                hinst,
                0,
            )
            self._hwnd = int(hwnd or 0)
            if self._hwnd:
                user32.SetLayeredWindowAttributes(self._hwnd, bg_key, 220, 0x00000001 | 0x00000002)
            self._ready.set()

            msg = wt.MSG()
            while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            self._hwnd = 0
            self._ready.set()

    def move(self, x: int, y: int) -> None:  # pragma: no cover - GUI visual helper
        if not self._ensure_started():
            return
        half = self._size // 2
        user32 = ctypes.windll.user32
        flags = 0x0010 | 0x0040 | 0x0001  # SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOSIZE
        user32.SetWindowPos(self._hwnd, -1, int(x - half), int(y - half), 0, 0, flags)
        user32.InvalidateRect(self._hwnd, 0, True)
        self._visible = True

    def hide(self) -> None:  # pragma: no cover - GUI visual helper
        if self._hwnd and self._visible and os.name == "nt":
            ctypes.windll.user32.ShowWindow(self._hwnd, 0)  # SW_HIDE
            self._visible = False


_CURSOR_OVERLAY = _CursorOverlay()


def hide_cursor_overlay() -> None:
    _CURSOR_OVERLAY.hide()


def _proc_name(pid: int) -> str:
    if os.name != "nt" or not pid:
        return ""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wt.DWORD(260)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if os.name != "nt" or not hwnd:
        return None
    rect = wt.RECT()
    if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    return None


def _enum_windows() -> list[tuple[int, int, str, str]]:
    if os.name != "nt":
        return []
    user32 = ctypes.windll.user32
    results: list[tuple[int, int, str, str]] = []

    def _callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                pid = wt.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                results.append((int(hwnd), int(pid.value), _proc_name(pid.value), buf.value))
        return True

    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_callback)
    user32.EnumWindows(enum_proc, 0)
    return results


def _is_jessi_window(hwnd: int, proc: str, title: str) -> bool:
    own_console = int(ctypes.windll.kernel32.GetConsoleWindow() or 0) if os.name == "nt" else 0
    if hwnd and (hwnd == own_console or hwnd == _CURSOR_OVERLAY.hwnd):
        return True
    haystack = f"{proc} {title}".lower()
    return any(sub in haystack for sub in JESSI_EXCLUDE_SUBSTRINGS)


def _is_minimized(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.IsIconic(hwnd))
    except Exception:
        return False


def _is_topmost(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        ex_style = int(ctypes.windll.user32.GetWindowLongW(hwnd, -20) or 0)
        return bool(ex_style & 0x00000008)  # WS_EX_TOPMOST
    except Exception:
        return False


def _get_jessi_window_rects() -> list[tuple[int, int, int, int, str]]:
    rects: list[tuple[int, int, int, int, str]] = []
    seen_non_jessi_app = False
    for hwnd, _pid, proc, title in _enum_windows():
        if _is_minimized(hwnd):
            continue
        if _is_jessi_window(hwnd, proc, title):
            tlow = title.lower()
            if "jessi side" in tlow or "jessi launcher" in tlow or "jessi ai" in tlow:
                if not _is_topmost(hwnd) and seen_non_jessi_app:
                    continue
                r = _get_window_rect(hwnd)
                if r and r[2] > r[0] and r[3] > r[1]:
                    rects.append((*r, title))
        elif title and title not in ("Program Manager", "Settings"):
            r = _get_window_rect(hwnd)
            if r and (r[2] - r[0]) > 80 and (r[3] - r[1]) > 80:
                seen_non_jessi_app = True
    return rects


def is_point_on_jessi_window(x: int, y: int) -> bool:
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        pt = wt.POINT(int(x), int(y))
        hwnd = int(user32.WindowFromPoint(pt) or 0)
        if hwnd:
            root = int(user32.GetAncestor(hwnd, 2) or hwnd)  # GA_ROOT = 2
            length = user32.GetWindowTextLengthW(root)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(root, buf, length + 1)
                title = buf.value
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
            return _is_jessi_window(root, _proc_name(pid.value), title)
    except Exception:
        pass
    for left, top, right, bottom, _title in _get_jessi_window_rects():
        if left <= x <= right and top <= y <= bottom:
            return True
    return False


def get_dpi_scale(hwnd: int = 0) -> float:
    if os.name != "nt":
        return 1.0
    try:
        user32 = ctypes.windll.user32
        dpi = 0
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            dpi = int(user32.GetDpiForWindow(hwnd) or 0)
        if not dpi and hasattr(user32, "GetDpiForSystem"):
            dpi = int(user32.GetDpiForSystem() or 0)
        if dpi > 0:
            return round(dpi / 96.0, 2)
    except Exception:
        pass
    return 1.0


def get_cursor_pos() -> tuple[int, int]:
    if os.name != "nt":
        return 0, 0
    pt = wt.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 0, 0


def debug_ui_preview_enabled() -> bool:
    return os.getenv("DEBUG_UI_PREVIEW", "false").lower() in ("1", "true", "yes")


def ui_pause_on_user_mouse() -> bool:
    return os.getenv("UI_PAUSE_ON_USER_MOUSE", "false").lower() in ("1", "true", "yes")


def cleanup_ui_screenshot(path: str = "screenshot.png") -> None:
    try:
        p = Path(path)
        if p.is_file():
            p.unlink()
    except OSError:
        pass


def check_manual_mouse_move(
    expected_pos: tuple[int, int] | None = None,
    actual_pos: tuple[int, int] | None = None,
    dpi_scale: float | None = None,
    tolerance: int = 35,
) -> bool:
    if not ui_pause_on_user_mouse():
        return False
    expected = expected_pos if expected_pos is not None else get_expected_cursor()
    if expected is None:
        return False
    if actual_pos is None:
        if os.name != "nt":
            return False
        actual = get_cursor_pos()
    else:
        actual = actual_pos
    scale = float(dpi_scale if dpi_scale is not None else get_dpi_scale())
    eff_tol = max(int(tolerance), round(int(tolerance) * max(1.0, scale)))
    return abs(actual[0] - expected[0]) > eff_tol or abs(actual[1] - expected[1]) > eff_tol


def check_kill_hotkey() -> bool:
    """Return True if Ctrl+Alt+J is pressed or Esc has been held >= 0.35s."""
    global _ESC_DOWN_SINCE
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        ctrl = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
        alt = bool(user32.GetAsyncKeyState(0x12) & 0x8000)
        j_key = bool(user32.GetAsyncKeyState(0x4A) & 0x8000)
        if ctrl and alt and j_key:
            return True
        esc_down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
        now = time.monotonic()
        if esc_down:
            if _ESC_DOWN_SINCE is None:
                _ESC_DOWN_SINCE = now
            elif now - _ESC_DOWN_SINCE >= 0.35:
                return True
        else:
            _ESC_DOWN_SINCE = None
    except Exception:
        pass
    return False


def _check_stop(stop_event: threading.Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Stopped by user.")
    if check_kill_hotkey():
        if stop_event is not None:
            stop_event.set()
        raise InterruptedError("Stopped by kill switch hotkey.")


def _focus_hwnd(hwnd: int) -> None:
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE only if minimized
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW preserves maximized state
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)


def _set_clipboard(text: str) -> None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.EmptyClipboard.argtypes = []
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wt.HGLOBAL]

    raw = (text + "\0").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(0):
            try:
                user32.EmptyClipboard()
                h_mem = kernel32.GlobalAlloc(0x0002, len(raw))
                if not h_mem:
                    raise RuntimeError("GlobalAlloc failed")
                ptr = kernel32.GlobalLock(h_mem)
                try:
                    ctypes.memmove(ptr, raw, len(raw))
                finally:
                    kernel32.GlobalUnlock(h_mem)
                if not user32.SetClipboardData(13, h_mem):
                    kernel32.GlobalFree(h_mem)
                    raise RuntimeError("SetClipboardData failed")
                return
            finally:
                user32.CloseClipboard()
        time.sleep(0.04)
    raise RuntimeError("Clipboard is busy")


def _send_vks(*vks: int) -> None:
    if os.name != "nt":
        return
    inputs: list[_INPUT] = []
    for vk in vks:
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=None)
        inputs.append(inp)
    for vk in reversed(vks):
        inp = _INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = _KEYBDINPUT(
            wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=None
        )
        inputs.append(inp)
    arr = (_INPUT * len(inputs))(*inputs)
    ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))


def _send_mouse(flags: int, mouse_data: int = 0) -> None:
    if os.name != "nt":
        return
    inp = _INPUT(type=INPUT_MOUSE)
    inp.union.mi = _MOUSEINPUT(
        dx=0,
        dy=0,
        mouseData=wt.DWORD(mouse_data & 0xFFFFFFFF),
        dwFlags=flags,
        time=0,
        dwExtraInfo=None,
    )
    arr = (_INPUT * 1)(inp)
    ctypes.windll.user32.SendInput(1, arr, ctypes.sizeof(_INPUT))


def _find_matching_windows(window_query: str) -> list[tuple[int, int, str, str]]:
    q = (window_query or "").strip().lower()
    if not q:
        return []
    aliases = [q]
    if q in ("cmd", "command prompt", "terminal"):
        aliases.extend(["cmd.exe", "command prompt", "windowsterminal.exe", "powershell"])
    matches: list[tuple[int, int, str, str]] = []
    for hwnd, pid, proc, title in _enum_windows():
        if _is_jessi_window(hwnd, proc, title):
            continue
        haystack = f"{proc} {title}".lower()
        if any(a in haystack for a in aliases):
            matches.append((hwnd, pid, proc, title))
    return matches


def get_active_window() -> dict[str, Any]:
    if os.name != "nt":
        return {"hwnd": 0, "pid": 0, "process": "", "title": "", "is_password_focused": False}
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow() or 0)
    title = ""
    pid_val = 0
    proc = ""
    if hwnd:
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_val = int(pid.value)
        proc = _proc_name(pid_val)
    return {
        "hwnd": hwnd,
        "pid": pid_val,
        "process": proc,
        "title": title,
        "is_password_focused": is_focused_password_field(),
    }


def is_focused_password_field() -> bool:
    if os.name != "nt" or auto is None:
        return False
    try:
        with auto.UIAutomationInitializerInThread(debug=False):
            ctrl = auto.GetFocusedControl()
            if ctrl is not None and bool(getattr(ctrl, "IsPassword", False)):
                return True
    except Exception:
        return False
    return False


_EDITABLE_CONTROL_TYPES = {"EditControl", "DocumentControl", "ComboBoxControl"}
_EDITABLE_HINTS = (
    "rename",
    "editor",
    "monaco",
    "inputarea",
    "textarea",
    "richedit",
    "prompt",
    "textbox",
    "search box",
    "address",
)


def is_focused_text_input() -> bool:
    """True when the laptop caret is in a rename box, editor, or other text field."""
    if os.name != "nt" or auto is None:
        return False
    try:
        with auto.UIAutomationInitializerInThread(debug=False):
            ctrl = auto.GetFocusedControl()
            for _ in range(3):
                if ctrl is None:
                    break
                if bool(getattr(ctrl, "IsPassword", False)):
                    return False
                ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                name = str(getattr(ctrl, "Name", "") or "").lower()
                cls = str(getattr(ctrl, "ClassName", "") or "").lower()
                auto_id = str(getattr(ctrl, "AutomationId", "") or "").lower()
                blob = f"{ctype} {name} {cls} {auto_id}"
                if ctype in _EDITABLE_CONTROL_TYPES:
                    return True
                if any(hint in blob for hint in _EDITABLE_HINTS):
                    return True
                try:
                    value_pattern = ctrl.GetValuePattern()
                    if value_pattern is not None and not bool(getattr(value_pattern, "IsReadOnly", True)):
                        return True
                except Exception:
                    pass
                ctrl = ctrl.GetParentControl()
    except Exception:
        return False
    return False


def focus_window(window_query: str, hwnd: str = "") -> dict[str, Any]:
    """Focus a matching desktop window, excluding Jessi's own windows."""
    if hwnd and str(hwnd).strip():
        target_id = int(str(hwnd).strip())
        for w_hwnd, pid, proc, title in _enum_windows():
            if w_hwnd == target_id:
                if _is_jessi_window(w_hwnd, proc, title):
                    return {
                        "ok": False,
                        "message": "Refused: cannot target Jessi's own window.",
                    }
                _focus_hwnd(w_hwnd)
                time.sleep(0.1)
                return {
                    "ok": True,
                    "hwnd": w_hwnd,
                    "pid": pid,
                    "process": proc,
                    "title": title,
                    "message": f"Focused '{title}' ({proc}).",
                }
        return {"ok": False, "message": f"No open window found with hwnd={hwnd}."}

    matches = _find_matching_windows(window_query)
    if not matches:
        return {
            "ok": False,
            "message": f"No open window matching '{window_query}' was found (Jessi windows excluded).",
        }
    if len(matches) > 1:
        options = "\n".join(
            f"{i}. hwnd={h} | {p or 'unknown'} | {t}"
            for i, (h, _pid, p, t) in enumerate(matches, start=1)
        )
        return {
            "ok": False,
            "needs_choice": True,
            "matches": [
                {"hwnd": h, "pid": pid, "process": p, "title": t}
                for h, pid, p, t in matches
            ],
            "message": (
                f"Multiple open windows match '{window_query}'. Ask the user which window to use, "
                f"then call `ui_focus` again with that window's `hwnd`:\n{options}"
            ),
        }
    w_hwnd, pid, proc, title = matches[0]
    _focus_hwnd(w_hwnd)
    time.sleep(0.1)
    return {
        "ok": True,
        "hwnd": w_hwnd,
        "pid": pid,
        "process": proc,
        "title": title,
        "message": f"Focused '{title}' ({proc}).",
    }


def _collect_uia_elements(
    target_hwnds: list[tuple[int, str]],
    capture_rect: tuple[int, int, int, int],
    mapping: ScreenMapping,
    jessi_rects: list[tuple[int, int, int, int, str]],
    max_elements: int = 50,
    max_nodes: int = 650,
    timeout_s: float = 1.5,
) -> list[dict[str, Any]]:
    if os.name != "nt" or auto is None:
        return []

    cap_left, cap_top, cap_right, cap_bottom = capture_rect
    elements: list[dict[str, Any]] = []
    seen_centers: set[tuple[int, int]] = set()
    deadline = time.monotonic() + timeout_s
    nodes_visited = 0

    try:
        with auto.UIAutomationInitializerInThread(debug=False):
            for hwnd, win_title in target_hwnds:
                if len(elements) >= max_elements or time.monotonic() > deadline:
                    break
                try:
                    root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetRootControl()
                except Exception:
                    continue
                if root is None:
                    continue

                queue: list[tuple[Any, int]] = [(root, 0)]
                while queue and len(elements) < max_elements and nodes_visited < max_nodes:
                    if time.monotonic() > deadline:
                        break
                    ctrl, depth = queue.pop(0)
                    nodes_visited += 1
                    try:
                        if bool(getattr(ctrl, "IsOffscreen", False)):
                            continue
                        ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                        rect = getattr(ctrl, "BoundingRectangle", None)
                        if rect is None:
                            continue
                        left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
                        w = right - left
                        h = bottom - top
                        if w >= 6 and h >= 6 and ctype in INTERACTIVE_CONTROL_TYPES:
                            cx = round((left + right) / 2)
                            cy = round((top + bottom) / 2)
                            in_capture = cap_left <= cx <= cap_right and cap_top <= cy <= cap_bottom
                            in_jessi = any(
                                jl <= cx <= jr and jt <= cy <= jb for jl, jt, jr, jb, _ in jessi_rects
                            )
                            if in_capture and not in_jessi:
                                bucket = (cx // 8, cy // 8)
                                if bucket not in seen_centers:
                                    is_pwd = bool(getattr(ctrl, "IsPassword", False))
                                    raw_name = "Password field" if is_pwd else str(getattr(ctrl, "Name", "") or "").strip()
                                    auto_id = "" if is_pwd else str(getattr(ctrl, "AutomationId", "") or "").strip()
                                    if raw_name or auto_id or ctype in ("EditControl", "ButtonControl", "TabItemControl"):
                                        seen_centers.add(bucket)
                                        img_rect = mapping.rect_to_image(left, top, right, bottom)
                                        elements.append(
                                            {
                                                "id": len(elements) + 1,
                                                "name": (raw_name or auto_id or ctype.replace("Control", ""))[:60],
                                                "automation_id": auto_id[:60],
                                                "control_type": ctype.replace("Control", ""),
                                                "is_password": is_pwd,
                                                "window": win_title[:60],
                                                "rect": {
                                                    "left": left,
                                                    "top": top,
                                                    "right": right,
                                                    "bottom": bottom,
                                                    "cx": cx,
                                                    "cy": cy,
                                                },
                                                "image_rect": img_rect,
                                            }
                                        )
                        if depth < 14:
                            children = ctrl.GetChildren() or []
                            for child in children[:60]:
                                queue.append((child, depth + 1))
                    except Exception:
                        continue
    except Exception:
        return elements

    return elements


def _annotate_image(
    img: Image.Image,
    marks: list[dict[str, Any]],
    draw_grid: bool,
) -> Image.Image:
    annotated = img.copy().convert("RGBA")
    overlay = Image.new("RGBA", annotated.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()
    w, h = annotated.size

    if draw_grid:
        step = 160
        for gx in range(step, w, step):
            draw.line([(gx, 0), (gx, h)], fill=(56, 189, 248, 70), width=1)
            draw.rectangle([gx + 2, 2, gx + 34, 15], fill=(15, 23, 42, 180))
            draw.text((gx + 4, 3), str(gx), fill=(125, 211, 252, 230), font=font)
        for gy in range(step, h, step):
            draw.line([(0, gy), (w, gy)], fill=(56, 189, 248, 70), width=1)
            draw.rectangle([2, gy + 2, 34, gy + 15], fill=(15, 23, 42, 180))
            draw.text((4, gy + 3), str(gy), fill=(125, 211, 252, 230), font=font)

    for m in marks:
        r = m["image_rect"]
        left = max(0, min(w - 2, r["left"]))
        top = max(0, min(h - 2, r["top"]))
        right = max(left + 2, min(w - 1, r["right"]))
        bottom = max(top + 2, min(h - 1, r["bottom"]))
        outline = (239, 68, 68, 230) if m.get("is_password") else (56, 189, 248, 225)
        badge_bg = (220, 38, 38, 235) if m.get("is_password") else (14, 165, 233, 235)
        draw.rectangle([left, top, right, bottom], outline=outline, width=2)
        label = str(m["id"])
        bw = 8 + len(label) * 7
        bx1 = left
        by1 = max(0, top - 14)
        draw.rectangle([bx1, by1, min(w - 1, bx1 + bw), by1 + 14], fill=badge_bg)
        draw.text((bx1 + 3, by1 + 2), label, fill=(255, 255, 255, 255), font=font)

    return Image.alpha_composite(annotated, overlay).convert("RGB")


def screen_capture(
    window_query: str | None = None,
    with_marks: bool = True,
    pointer: dict[str, int] | None = None,
    save_path: str | None = None,
    max_width: int = 1280,
) -> CaptureState:
    """Capture desktop or target window (excluding Jessi Side), annotate UIA marks, and store CaptureState."""
    active_win = get_active_window()
    jessi_rects = _get_jessi_window_rects()
    target_hwnds: list[tuple[int, str]] = []
    cap_region: dict[str, int] | None = None
    note_prefix = ""

    if window_query and window_query.strip():
        matches = _find_matching_windows(window_query)
        if matches:
            hwnd, _pid, _proc, title = matches[0]
            rect = _get_window_rect(hwnd)
            if rect and rect[2] > rect[0] and rect[3] > rect[1]:
                cap_region = {
                    "left": rect[0],
                    "top": rect[1],
                    "width": rect[2] - rect[0],
                    "height": rect[3] - rect[1],
                }
                target_hwnds.append((hwnd, title))
        else:
            note_prefix = f"Window '{window_query}' not found; captured full screen. "

    with mss.mss() as sct:
        if cap_region is None:
            mon = sct.monitors[0]
            cap_region = {
                "left": int(mon["left"]),
                "top": int(mon["top"]),
                "width": int(mon["width"]),
                "height": int(mon["height"]),
            }
        raw_shot = sct.grab(cap_region)
        img = Image.frombytes("RGB", raw_shot.size, raw_shot.rgb)

    origin_x = cap_region["left"]
    origin_y = cap_region["top"]
    cap_w, cap_h = img.size

    # Mask Jessi Side / Jessi AI windows on the captured image so LLM never clicks them
    if jessi_rects:
        mask_draw = ImageDraw.Draw(img)
        font = ImageFont.load_default()
        for jl, jt, jr, jb, jtitle in jessi_rects:
            x1 = max(0, jl - origin_x)
            y1 = max(0, jt - origin_y)
            x2 = min(cap_w, jr - origin_x)
            y2 = min(cap_h, jb - origin_y)
            if x2 > x1 and y2 > y1:
                mask_draw.rectangle([x1, y1, x2, y2], fill=(15, 23, 42), outline=(51, 65, 85), width=2)
                mask_draw.text((x1 + 8, y1 + 8), f"{jtitle} (excluded)", fill=(148, 163, 184), font=font)

    # Compute stable frame hash from unannotated grayscale thumbnail
    thumb = img.convert("L").resize((32, 18), Image.Resampling.BILINEAR)
    frame_hash = hashlib.md5(thumb.tobytes()).hexdigest()

    # Downscale for LLM / frontend
    if cap_w > max_width:
        scale = max_width / float(cap_w)
        img_w = max_width
        img_h = max(1, round(cap_h * scale))
        resized = img.resize((img_w, img_h), Image.Resampling.LANCZOS)
    else:
        img_w, img_h = cap_w, cap_h
        resized = img

    dpi_hwnd = target_hwnds[0][0] if target_hwnds else int(active_win.get("hwnd") or 0)
    mapping = ScreenMapping(
        origin_x=origin_x,
        origin_y=origin_y,
        capture_w=cap_w,
        capture_h=cap_h,
        image_w=img_w,
        image_h=img_h,
        dpi_scale=get_dpi_scale(dpi_hwnd),
    )

    if not target_hwnds:
        if active_win.get("hwnd") and not _is_jessi_window(
            active_win["hwnd"], active_win.get("process", ""), active_win.get("title", "")
        ):
            target_hwnds.append((active_win["hwnd"], active_win.get("title", "")))
        for hwnd, _pid, proc, title in _enum_windows():
            if len(target_hwnds) >= 4:
                break
            if hwnd != active_win.get("hwnd") and not _is_jessi_window(hwnd, proc, title):
                target_hwnds.append((hwnd, title))

    marks = (
        _collect_uia_elements(
            target_hwnds,
            (origin_x, origin_y, origin_x + cap_w, origin_y + cap_h),
            mapping,
            jessi_rects,
        )
        if with_marks
        else []
    )
    uia_sparse = len(marks) < 12
    uia_note = note_prefix
    if active_win.get("hwnd") and _is_jessi_window(
        active_win["hwnd"], active_win.get("process", ""), active_win.get("title", "")
    ):
        uia_note += "Active window is Jessi; call ui_focus(window_query=...) to focus the target app before clicking/typing. "
    if with_marks and uia_sparse:
        uia_note += (
            "UIA tree returned few interactive elements (Electron apps like Cursor/VS Code "
            "may need accessibility enabled). Using vision + coordinate grid fallback."
        )

    final_img = _annotate_image(resized, marks, draw_grid=bool(with_marks and uia_sparse)) if with_marks else resized
    preview_on = debug_ui_preview_enabled()
    disk_path = save_path if save_path is not None else ("screenshot.png" if preview_on else None)
    if disk_path:
        final_img.save(disk_path, format="PNG")
    elif not preview_on:
        cleanup_ui_screenshot()

    buf = io.BytesIO()
    final_img.save(buf, format="JPEG", quality=78)
    image_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    img_pointer = None
    if pointer and "x" in pointer and "y" in pointer:
        px, py = mapping.screen_to_image(pointer["x"], pointer["y"])
        img_pointer = {"x": px, "y": py, "screen_x": pointer["x"], "screen_y": pointer["y"]}

    state = CaptureState(
        url=f"/screenshot?t={int(time.time() * 1000)}" if disk_path else "",
        image_b64=image_b64,
        image_w=img_w,
        image_h=img_h,
        marks=marks,
        pointer=img_pointer,
        mapping=mapping,
        active_window=active_win,
        uia_sparse=uia_sparse,
        uia_note=uia_note.strip(),
        frame_hash=frame_hash,
    )
    _set_last_capture(state)
    return state


def find_element(
    window_query: str = "",
    text: str = "",
    control_type: str | None = None,
) -> dict[str, Any] | None:
    """Find a UI element via UIA by name or automation_id (fuzzy, case-insensitive)."""
    query = (text or "").strip().lower()
    if not query:
        return None

    target_hwnds: list[tuple[int, str]] = []
    if window_query and window_query.strip():
        for hwnd, _pid, _proc, title in _find_matching_windows(window_query):
            target_hwnds.append((hwnd, title))
    else:
        active = get_active_window()
        if active.get("hwnd") and not _is_jessi_window(
            active["hwnd"], active.get("process", ""), active.get("title", "")
        ):
            target_hwnds.append((active["hwnd"], active.get("title", "")))
        for hwnd, _pid, proc, title in _enum_windows():
            if not _is_jessi_window(hwnd, proc, title) and hwnd != active.get("hwnd"):
                target_hwnds.append((hwnd, title))

    jessi_rects = _get_jessi_window_rects()
    dummy_map = ScreenMapping(0, 0, 1920, 1080, 1280, 720, 1.0)
    candidates = _collect_uia_elements(
        target_hwnds[:4],
        (-10000, -10000, 20000, 20000),
        dummy_map,
        jessi_rects,
        max_elements=80,
        max_nodes=550,
        timeout_s=1.4,
    )

    ctype_filter = (control_type or "").strip().lower()
    best: tuple[float, dict[str, Any]] | None = None
    for el in candidates:
        if ctype_filter and ctype_filter not in el["control_type"].lower():
            continue
        name_low = el["name"].lower()
        aid_low = el.get("automation_id", "").lower()
        score = 0.0
        if query == name_low or query == aid_low:
            score = 1.0
        elif query in name_low or (aid_low and query in aid_low):
            score = 0.9 if name_low.startswith(query) else 0.82
        else:
            ratio = max(
                difflib.SequenceMatcher(None, query, name_low).ratio(),
                difflib.SequenceMatcher(None, query, aid_low).ratio() if aid_low else 0.0,
            )
            if ratio >= 0.6:
                score = ratio * 0.8
        if score > 0 and (best is None or score > best[0]):
            best = (score, el)
    return best[1] if best else None


def mouse_move(
    x: int,
    y: int,
    duration: float = 0.45,
    stop_event: threading.Event | None = None,
) -> tuple[int, int]:
    """Move the real mouse cursor smoothly so the movement is visible."""
    _check_stop(stop_event)
    target_x, target_y = int(round(x)), int(round(y))
    if os.name != "nt":
        set_expected_cursor((target_x, target_y))
        return target_x, target_y

    start_x, start_y = get_cursor_pos()
    dur = max(0.0, min(2.0, float(duration)))
    steps = max(1, min(40, int(dur * 60))) if dur > 0 else 1
    user32 = ctypes.windll.user32

    for i in range(1, steps + 1):
        _check_stop(stop_event)
        t = i / float(steps)
        eased = 1.0 - (1.0 - t) ** 3  # smooth ease-out
        nx = int(round(start_x + (target_x - start_x) * eased))
        ny = int(round(start_y + (target_y - start_y) * eased))
        user32.SetCursorPos(nx, ny)
        _CURSOR_OVERLAY.move(nx, ny)
        set_expected_cursor((nx, ny))
        if steps > 1:
            time.sleep(dur / steps)

    user32.SetCursorPos(target_x, target_y)
    _CURSOR_OVERLAY.move(target_x, target_y)
    set_expected_cursor(get_cursor_pos())
    return target_x, target_y


def click(
    x: int,
    y: int,
    button: str = "left",
    double: bool = False,
    duration: float = 0.45,
    pre_click_pause: float = 0.18,
    stop_event: threading.Event | None = None,
) -> tuple[int, int]:
    tx, ty = int(round(x)), int(round(y))
    if is_point_on_jessi_window(tx, ty):
        raise PermissionError("Refused: target coordinates fall inside Jessi's own window.")

    mouse_move(tx, ty, duration=duration, stop_event=stop_event)
    if pre_click_pause > 0:
        wait(round(pre_click_pause * 1000), stop_event=stop_event)
    _check_stop(stop_event)

    btn = (button or "left").strip().lower()
    if btn == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif btn == "middle":
        down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    _send_mouse(down)
    time.sleep(0.03)
    _send_mouse(up)
    if double:
        time.sleep(0.06)
        _send_mouse(down)
        time.sleep(0.03)
        _send_mouse(up)
    set_expected_cursor(get_cursor_pos() if os.name == "nt" else (tx, ty))
    return tx, ty


def drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration: float = 0.6,
    stop_event: threading.Event | None = None,
) -> tuple[tuple[int, int], tuple[int, int]]:
    sx, sy = int(round(x1)), int(round(y1))
    ex, ey = int(round(x2)), int(round(y2))
    if is_point_on_jessi_window(sx, sy) or is_point_on_jessi_window(ex, ey):
        raise PermissionError("Refused: drag coordinates fall inside Jessi's own window.")

    mouse_move(sx, sy, duration=0.3, stop_event=stop_event)
    _check_stop(stop_event)
    _send_mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.04)
    mouse_move(ex, ey, duration=duration, stop_event=stop_event)
    _send_mouse(MOUSEEVENTF_LEFTUP)
    set_expected_cursor(get_cursor_pos() if os.name == "nt" else (ex, ey))
    return (sx, sy), (ex, ey)


def scroll(
    dx: int = 0,
    dy: int = 0,
    x: int | None = None,
    y: int | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    if x is not None and y is not None:
        tx, ty = int(round(x)), int(round(y))
        if is_point_on_jessi_window(tx, ty):
            raise PermissionError("Refused: scroll coordinates fall inside Jessi's own window.")
        mouse_move(tx, ty, duration=0.25, stop_event=stop_event)
    _check_stop(stop_event)
    if dy:
        _send_mouse(MOUSEEVENTF_WHEEL, int(dy) * 120)
    if dx:
        _send_mouse(MOUSEEVENTF_HWHEEL, int(dx) * 120)


def _parse_key(token: str) -> int:
    k = token.strip().lower()
    if k in _VK_MAP:
        return _VK_MAP[k]
    if len(k) == 1:
        if "a" <= k <= "z" or "0" <= k <= "9":
            return ord(k.upper())
        if os.name == "nt":
            vk = ctypes.windll.user32.VkKeyScanW(ord(k)) & 0xFF
            if vk != 0xFF:
                return vk
    raise ValueError(f"Unknown key name: '{token}'")


def hotkey(keys: list[str] | tuple[str, ...] | str) -> list[str]:
    if isinstance(keys, str):
        parts = [p.strip() for p in keys.replace("-", "+").split("+") if p.strip()]
    else:
        parts = [str(p).strip() for p in keys if str(p).strip()]
    if not parts:
        raise ValueError("hotkey requires at least one key.")
    vks = [_parse_key(p) for p in parts]
    _send_vks(*vks)
    return parts


def type_keys_raw(text: str, press_enter: bool = False) -> None:
    """Send text as real keystrokes. Used for the owner's Windows lock screen PIN."""
    if os.name != "nt" or not text:
        if press_enter:
            _send_vks(0x0D)
        return
    KEYEVENTF_UNICODE = 0x0004
    inputs: list[_INPUT] = []
    for ch in text:
        code = ord(ch)
        down = _INPUT(type=INPUT_KEYBOARD)
        down.union.ki = _KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=None)
        up = _INPUT(type=INPUT_KEYBOARD)
        up.union.ki = _KEYBDINPUT(
            wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=None
        )
        inputs.extend((down, up))
    if inputs:
        arr = (_INPUT * len(inputs))(*inputs)
        ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    if press_enter:
        time.sleep(0.05)
        _send_vks(0x0D)


def type_text(text: str, press_enter: bool = False) -> str:
    if is_focused_password_field():
        raise PermissionError("Refused: focused field is a password field (IsPassword).")
    active = get_active_window()
    _set_clipboard(text)
    if active.get("process", "").lower() == "windowsterminal.exe":
        _send_vks(0x11, 0x10, 0x56)  # Ctrl+Shift+V
    else:
        _send_vks(0x11, 0x56)  # Ctrl+V
    if press_enter:
        time.sleep(0.05)
        _send_vks(0x0D)
    return f"Typed text into '{active.get('title', 'active window')}'."


def press_keys(keys: list[str] | str) -> str:
    used = hotkey(keys)
    return f"Sent keys: {'+'.join(used)}"


def wait(ms: int, stop_event: threading.Event | None = None) -> int:
    clamped = max(0, min(10000, int(ms)))
    deadline = time.monotonic() + (clamped / 1000.0)
    while time.monotonic() < deadline:
        _check_stop(stop_event)
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    return clamped


def describe_elements_for_llm(state: CaptureState, limit: int = 40) -> str:
    win = state.active_window or {}
    lines = [f"Active window: '{win.get('title', '')}' ({win.get('process', '')})"]
    if state.uia_note:
        lines.append(f"Note: {state.uia_note}")
    if state.marks:
        lines.append("Interactive UI elements (id | type | name | center_xy):")
        for m in state.marks[:limit]:
            r = m["image_rect"]
            pwd_tag = " [PASSWORD-BLOCKED]" if m.get("is_password") else ""
            lines.append(
                f"[{m['id']}] {m['control_type']} | {m['name']}{pwd_tag} | ({r['cx']}, {r['cy']})"
            )
    else:
        lines.append("Interactive UI elements: (none detected by UIA)")
    return "\n".join(lines)


def serialize_mapping(mapping: ScreenMapping | None) -> dict[str, Any] | None:
    return asdict(mapping) if mapping else None
