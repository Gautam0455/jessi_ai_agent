from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable


def enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


enable_dpi_awareness()

GWL_STYLE = -16
GWL_EXSTYLE = -20
GWLP_WNDPROC = -4

WS_POPUP = 0x80000000
WS_THICKFRAME = 0x00040000
WS_CLIPCHILDREN = 0x02000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_RESTORE = 9

HWND_TOPMOST = -1
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_GETMINMAXINFO = 0x0024
WM_DISPLAYCHANGE = 0x007E
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_EXITSIZEMOVE = 0x0232
WM_HOTKEY = 0x0312

HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800

_SHELL_IGNORE_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_WNDPROC_REFS: dict[int, Any] = {}


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


class SingleInstanceMutex:
    """Named Windows mutex preventing duplicate overlay launcher icons."""

    def __init__(self, name: str = r"Local\JessiOverlaySingleInstance") -> None:
        self.name = name
        self._handle: int = 0
        self.acquired = False

    def acquire(self) -> bool:
        if os.name != "nt":
            self.acquired = True
            return True
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wt.HANDLE
        handle = kernel32.CreateMutexW(None, False, self.name)
        err = kernel32.GetLastError()
        if not handle:
            return False
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        self.acquired = True
        return True

    def release(self) -> None:
        if self._handle and os.name == "nt":
            ctypes.windll.kernel32.CloseHandle(self._handle)
            self._handle = 0
            self.acquired = False


def list_monitors() -> list[dict[str, Any]]:
    """Return list of monitors with full/work rects, primary flag, device name, and DPI scale."""
    if os.name != "nt":
        return [
            {
                "index": 0,
                "device": "DISPLAY1",
                "primary": True,
                "full": (0, 0, 1920, 1080),
                "work": (0, 0, 1920, 1040),
                "dpi_scale": 1.0,
            }
        ]

    user32 = ctypes.windll.user32
    shcore = getattr(ctypes.windll, "shcore", None)
    monitors: list[dict[str, Any]] = []

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM
    )

    def _cb(hmon, _hdc, _lprect, _lparam):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            dpi_scale = 1.0
            if shcore is not None and hasattr(shcore, "GetDpiForMonitor"):
                dx = wt.UINT()
                dy = wt.UINT()
                try:
                    if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0 and dx.value:
                        dpi_scale = round(dx.value / 96.0, 2)
                except Exception:
                    pass
            monitors.append(
                {
                    "index": len(monitors),
                    "device": str(info.szDevice),
                    "primary": bool(info.dwFlags & 1),
                    "full": (
                        int(info.rcMonitor.left),
                        int(info.rcMonitor.top),
                        int(info.rcMonitor.right),
                        int(info.rcMonitor.bottom),
                    ),
                    "work": (
                        int(info.rcWork.left),
                        int(info.rcWork.top),
                        int(info.rcWork.right),
                        int(info.rcWork.bottom),
                    ),
                    "dpi_scale": dpi_scale,
                }
            )
        return True

    user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
    monitors.sort(key=lambda m: (not m["primary"], m["index"]))
    for i, m in enumerate(monitors):
        m["index"] = i
    return monitors or [
        {
            "index": 0,
            "device": "DISPLAY1",
            "primary": True,
            "full": (0, 0, 1920, 1080),
            "work": (0, 0, 1920, 1040),
            "dpi_scale": 1.0,
        }
    ]


def select_monitor(monitors: list[dict[str, Any]], device: str = "") -> dict[str, Any]:
    if device:
        for m in monitors:
            if m.get("device") == device:
                return m
    for m in monitors:
        if m.get("primary"):
            return m
    return monitors[0]


def compute_launcher_rect(
    monitor: dict[str, Any],
    size: int = 52,
    y_ratio: float | None = 0.5,
    y_px: int | None = None,
    margin_right: int = 8,
) -> tuple[int, int, int, int]:
    """Return (x, y, width, height) snapped to the right edge of monitor work area."""
    _wl, wt_top, wr, wb = monitor["work"]
    x = wr - size - margin_right
    min_y = wt_top + 8
    max_y = max(min_y, wb - size - 8)
    if y_px is not None:
        y = max(min_y, min(max_y, int(y_px)))
    else:
        ratio = 0.5 if y_ratio is None else max(0.0, min(1.0, float(y_ratio)))
        y = round(min_y + (max_y - min_y) * ratio)
    return int(x), int(y), int(size), int(size)


def compute_panel_rect(
    monitor: dict[str, Any],
    panel_width: int = 360,
) -> tuple[int, int, int, int]:
    """Return (x, y, width, height) docked to the right edge of monitor work area."""
    wl, wt_top, wr, wb = monitor["work"]
    work_w = max(280, wr - wl)
    w = min(int(panel_width), work_w)
    h = max(240, wb - wt_top)
    x = wr - w
    return int(x), int(wt_top), int(w), int(h)


def compute_corner_panel_rect(
    monitor: dict[str, Any],
    panel_width: int = 380,
    panel_height: int = 520,
    margin: int = 12,
) -> tuple[int, int, int, int]:
    """Return (x, y, width, height) for a DPI-aware mobile-view panel in the bottom-right corner."""
    wl, wt_top, wr, wb = monitor["work"]
    dpi_scale = max(1.0, float(monitor.get("dpi_scale", 1.0) or 1.0))
    work_w = max(320, wr - wl)
    work_h = max(360, wb - wt_top)
    max_w = max(320, min(work_w - margin * 2, round(work_w * 0.48)))
    max_h = max(360, work_h - margin * 2)
    w = max(min(320, work_w), min(round(int(panel_width) * dpi_scale), max_w))
    h = max(min(360, work_h), min(round(int(panel_height) * dpi_scale), max_h))
    x = max(wl + margin, wr - w - margin)
    y = max(wt_top + margin, wb - h - margin)
    return int(x), int(y), int(w), int(h)


def _set_ex_style(hwnd: int, add_flags: int, remove_flags: int = 0) -> None:
    if os.name != "nt" or not hwnd:
        return
    user32 = ctypes.windll.user32
    cur = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    nxt = (cur | add_flags) & ~remove_flags
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, nxt)


def _install_noactivate_subclass(hwnd: int) -> None:
    """Subclass launcher HWND so mouse clicks do not activate/steal focus."""
    if os.name != "nt" or not hwnd or hwnd in _WNDPROC_REFS:
        return
    user32 = ctypes.windll.user32
    lres_type = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long
    WNDPROC = ctypes.WINFUNCTYPE(lres_type, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    set_ptr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    set_ptr.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
    set_ptr.restype = ctypes.c_void_p

    call_orig = user32.CallWindowProcW
    call_orig.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    call_orig.restype = lres_type

    orig_ptr: int | None = None

    def _proc(h, msg, wp, lp):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        return call_orig(orig_ptr, h, msg, wp, lp)

    cb = WNDPROC(_proc)
    orig_ptr = set_ptr(hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p))
    _WNDPROC_REFS[hwnd] = (cb, orig_ptr)


def hide_from_taskbar_ex(hwnd: int) -> None:
    """Apply WS_EX_TOOLWINDOW and clear WS_EX_APPWINDOW so hwnd stays out of Windows taskbar."""
    if os.name != "nt" or not hwnd:
        return
    _set_ex_style(hwnd, WS_EX_TOPMOST | WS_EX_TOOLWINDOW, WS_EX_APPWINDOW)
    ctypes.windll.user32.SetWindowPos(
        hwnd,
        HWND_TOPMOST,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def apply_launcher_styles(hwnd: int, x: int, y: int, size: int = 52) -> None:
    if os.name != "nt" or not hwnd:
        return
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.SetWindowTextW(hwnd, "Jessi Launcher")
    _set_ex_style(hwnd, WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, WS_EX_APPWINDOW)
    _install_noactivate_subclass(hwnd)
    rgn = gdi32.CreateEllipticRgn(0, 0, int(size) + 1, int(size) + 1)
    if rgn:
        user32.SetWindowRgn(hwnd, rgn, True)
    user32.SetWindowPos(
        hwnd,
        HWND_TOPMOST,
        int(x),
        int(y),
        int(size),
        int(size),
        SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW,
    )


def _set_dwm_panel_appearance(hwnd: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        dwm = ctypes.windll.dwmapi
        # DWMWA_WINDOW_CORNER_PREFERENCE (33) = DWMWCP_ROUND (2)
        dwm.DwmSetWindowAttribute(
            wt.HWND(hwnd), 33, ctypes.byref(ctypes.c_int(2)), ctypes.sizeof(ctypes.c_int)
        )
        # DWMWA_BORDER_COLOR (34) = #334155 (BGR 0x00554133)
        dwm.DwmSetWindowAttribute(
            wt.HWND(hwnd), 34, ctypes.byref(ctypes.c_int(0x00554133)), ctypes.sizeof(ctypes.c_int)
        )
    except Exception:
        pass


def install_panel_resize_subclass(
    hwnd: int,
    on_bounds_changed: Callable[[int, int, int, int], None] | None = None,
    min_w: int = 320,
    min_h: int = 360,
) -> None:
    """Subclass panel HWND for frameless edge/corner resizing and persisting user bounds."""
    if os.name != "nt" or not hwnd or hwnd in _WNDPROC_REFS:
        return
    user32 = ctypes.windll.user32
    lres_type = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long
    WNDPROC = ctypes.WINFUNCTYPE(lres_type, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    set_ptr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    set_ptr.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
    set_ptr.restype = ctypes.c_void_p

    call_orig = user32.CallWindowProcW
    call_orig.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    call_orig.restype = lres_type

    class _MINMAXINFO(ctypes.Structure):
        _fields_ = [
            ("ptReserved", wt.POINT),
            ("ptMaxSize", wt.POINT),
            ("ptMaxPosition", wt.POINT),
            ("ptMinTrackSize", wt.POINT),
            ("ptMaxTrackSize", wt.POINT),
        ]

    orig_ptr: int | None = None

    def _proc(h, msg, wp, lp):
        if msg == WM_NCCALCSIZE and wp:
            return 0
        if msg == WM_GETMINMAXINFO and lp:
            try:
                mmi = ctypes.cast(lp, ctypes.POINTER(_MINMAXINFO)).contents
                mmi.ptMinTrackSize.x = int(min_w)
                mmi.ptMinTrackSize.y = int(min_h)
            except Exception:
                pass
            return 0
        if msg == WM_NCHITTEST:
            rect = get_window_rect(h)
            if rect:
                l, t, r, b = rect
                cx = ctypes.c_short(lp & 0xFFFF).value
                cy = ctypes.c_short((lp >> 16) & 0xFFFF).value
                border = 8
                on_l = l <= cx < l + border
                on_r = r - border < cx <= r
                on_t = t <= cy < t + border
                on_b = b - border < cy <= b
                if on_t and on_l:
                    return HTTOPLEFT
                if on_t and on_r:
                    return HTTOPRIGHT
                if on_b and on_l:
                    return HTBOTTOMLEFT
                if on_b and on_r:
                    return HTBOTTOMRIGHT
                if on_l:
                    return HTLEFT
                if on_r:
                    return HTRIGHT
                if on_t:
                    return HTTOP
                if on_b:
                    return HTBOTTOM
        if msg == WM_EXITSIZEMOVE and on_bounds_changed is not None:
            rect = get_window_rect(h)
            if rect:
                l, t, r, b = rect
                try:
                    on_bounds_changed(l, t, max(100, r - l), max(100, b - t))
                except Exception:
                    pass
        return call_orig(orig_ptr, h, msg, wp, lp)

    cb = WNDPROC(_proc)
    orig_ptr = set_ptr(hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p))
    _WNDPROC_REFS[hwnd] = (cb, orig_ptr)


def apply_panel_styles(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    user32 = ctypes.windll.user32
    user32.SetWindowTextW(hwnd, "Jessi Side")
    cur_style = int(user32.GetWindowLongW(hwnd, GWL_STYLE) or 0)
    user32.SetWindowLongW(hwnd, GWL_STYLE, (cur_style | WS_THICKFRAME | WS_CLIPCHILDREN))
    _set_ex_style(hwnd, WS_EX_TOPMOST | WS_EX_TOOLWINDOW, WS_EX_APPWINDOW | WS_EX_NOACTIVATE)
    _set_dwm_panel_appearance(hwnd)
    user32.SetWindowPos(
        hwnd,
        HWND_TOPMOST,
        int(x),
        int(y),
        int(w),
        int(h),
        SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def place_window_topmost(hwnd: int, x: int, y: int, w: int, h: int, activate: bool = False) -> None:
    if os.name != "nt" or not hwnd:
        return
    flags = SWP_SHOWWINDOW | (0 if activate else SWP_NOACTIVATE)
    ctypes.windll.user32.SetWindowPos(hwnd, HWND_TOPMOST, int(x), int(y), int(w), int(h), flags)


def show_panel_slide_in(
    hwnd: int,
    target_x: int,
    target_y: int,
    w: int,
    h: int,
    activate: bool = True,
) -> None:
    if os.name != "nt" or not hwnd:
        return
    user32 = ctypes.windll.user32
    _set_ex_style(hwnd, WS_EX_TOPMOST | WS_EX_TOOLWINDOW, WS_EX_APPWINDOW | WS_EX_NOACTIVATE)
    _set_dwm_panel_appearance(hwnd)
    start_x = target_x + 48
    user32.SetWindowPos(
        hwnd,
        HWND_TOPMOST,
        int(start_x),
        int(target_y),
        int(w),
        int(h),
        SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW,
    )
    user32.ShowWindow(hwnd, SW_SHOW if activate else SW_SHOWNOACTIVATE)
    steps = 6
    for i in range(1, steps + 1):
        t = i / float(steps)
        eased = 1.0 - (1.0 - t) ** 2
        nx = round(start_x + (target_x - start_x) * eased)
        user32.SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            int(nx),
            int(target_y),
            int(w),
            int(h),
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        time.sleep(0.014)
    if activate and int(user32.GetForegroundWindow() or 0) != int(hwnd):
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)


def hide_window(hwnd: int) -> None:
    if os.name == "nt" and hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, SW_HIDE)


def show_window_noactivate(hwnd: int) -> None:
    if os.name == "nt" and hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)


def get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if os.name != "nt" or not hwnd:
        return None
    rect = wt.RECT()
    if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    return None


def get_foreground_hwnd() -> int:
    if os.name != "nt":
        return 0
    return int(ctypes.windll.user32.GetForegroundWindow() or 0)


def _get_class_name(hwnd: int) -> str:
    if os.name != "nt" or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    ctypes.windll.user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def is_foreground_fullscreen(exclude_hwnds: tuple[int, ...] = ()) -> bool:
    if os.name != "nt":
        return False
    fg = get_foreground_hwnd()
    if not fg or fg in exclude_hwnds:
        return False
    if _get_class_name(fg) in _SHELL_IGNORE_CLASSES:
        return False
    rect = get_window_rect(fg)
    if not rect:
        return False
    fl, ft, fr, fb = rect
    for m in list_monitors():
        ml, mt, mr, mb = m["full"]
        if fl <= ml and ft <= mt and fr >= mr and fb >= mb:
            return True
    return False


def resize_foreground_for_panel(
    panel_rect: tuple[int, int, int, int],
    exclude_hwnds: tuple[int, ...] = (),
) -> tuple[int, tuple[int, int, int, int]] | None:
    """Shrink active foreground app to left of panel; return (hwnd, old_rect) for restore."""
    if os.name != "nt":
        return None
    fg = get_foreground_hwnd()
    if not fg or fg in exclude_hwnds or _get_class_name(fg) in _SHELL_IGNORE_CLASSES:
        return None
    old_rect = get_window_rect(fg)
    if not old_rect:
        return None
    px, py, _pw, ph = panel_rect
    monitors = list_monitors()
    target_mon = monitors[0]
    for m in monitors:
        wl, wt_top, wr, wb = m["work"]
        if wl <= px <= wr and wt_top <= py <= wb:
            target_mon = m
            break
    wl, wt_top, wr, _wb = target_mon["work"]
    left_w = max(320, px - wl)
    user32 = ctypes.windll.user32
    user32.ShowWindow(fg, SW_RESTORE)
    user32.SetWindowPos(fg, 0, wl, wt_top, left_w, ph, SWP_NOACTIVATE | SWP_NOZORDER)
    return fg, old_rect


def restore_resized_window(saved: tuple[int, tuple[int, int, int, int]] | None) -> None:
    if not saved or os.name != "nt":
        return
    hwnd, (l, t, r, b) = saved
    if not hwnd or not ctypes.windll.user32.IsWindow(hwnd):
        return
    ctypes.windll.user32.SetWindowPos(
        hwnd, 0, l, t, max(200, r - l), max(160, b - t), SWP_NOACTIVATE | SWP_NOZORDER
    )


def parse_hotkey(hotkey_str: str) -> tuple[int, int]:
    """Parse e.g. 'ctrl+alt+j' into (Win32 modifiers | MOD_NOREPEAT, virtual_key)."""
    parts = [p.strip().lower() for p in (hotkey_str or "ctrl+alt+j").replace("-", "+").split("+") if p.strip()]
    mods = MOD_NOREPEAT
    vk = 0
    named_vks = {
        "space": 0x20,
        "tab": 0x09,
        "enter": 0x0D,
        "esc": 0x1B,
        "escape": 0x1B,
        **{f"f{i}": 0x6F + i for i in range(1, 13)},
    }
    for part in parts:
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part in ("win", "super", "meta"):
            mods |= MOD_WIN
        elif part in named_vks:
            vk = named_vks[part]
        elif len(part) == 1 and ("a" <= part <= "z" or "0" <= part <= "9"):
            vk = ord(part.upper())
        else:
            raise ValueError(f"Unsupported hotkey token: '{part}'")
    if not vk:
        raise ValueError(f"Hotkey '{hotkey_str}' missing a main key.")
    return mods, vk


class HotkeyAndDisplayListener:
    """Background Win32 message window listening for global RegisterHotKey and WM_DISPLAYCHANGE."""

    def __init__(
        self,
        hotkey_str: str,
        on_hotkey: Callable[[], None],
        on_display_change: Callable[[], None] | None = None,
    ) -> None:
        self.hotkey_str = hotkey_str
        self.on_hotkey = on_hotkey
        self.on_display_change = on_display_change
        self._stop = threading.Event()
        self._hwnd: int = 0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if os.name != "nt":
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if os.name == "nt" and self._hwnd:
            ctypes.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE

    def _run(self) -> None:  # pragma: no cover - Win32 message pump
        try:
            mods, vk = parse_hotkey(self.hotkey_str)
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = "JessiOverlayHotkeyClass"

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

            def _proc(hwnd, msg, wp, lp):
                if msg == WM_HOTKEY and wp == 1:
                    try:
                        self.on_hotkey()
                    except Exception:
                        pass
                    return 0
                if msg == WM_DISPLAYCHANGE and self.on_display_change:
                    try:
                        self.on_display_change()
                    except Exception:
                        pass
                    return 0
                if msg == 0x0010:  # WM_CLOSE
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == 0x0002:  # WM_DESTROY
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wp, lp)

            self._proc_ref = WNDPROC(_proc)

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
            wc.lpfnWndProc = self._proc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            user32.RegisterClassW(ctypes.byref(wc))

            hwnd = int(user32.CreateWindowExW(0, cls_name, "Jessi Hotkey Listener", 0, 0, 0, 0, 0, 0, 0, hinst, 0) or 0)
            self._hwnd = hwnd
            if hwnd:
                user32.RegisterHotKey(hwnd, 1, mods, vk)
                msg = wt.MSG()
                while not self._stop.is_set() and user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                user32.UnregisterHotKey(hwnd, 1)
        except Exception:
            pass
        finally:
            self._hwnd = 0


def show_launcher_context_menu(
    hwnd: int,
    screen_x: int,
    screen_y: int,
    is_hidden: bool = False,
) -> str | None:
    """Show native Win32 context menu at cursor and return selected action key."""
    if os.name != "nt" or not hwnd:
        return None
    user32 = ctypes.windll.user32
    menu = user32.CreatePopupMenu()
    if not menu:
        return None
    try:
        items = [
            (101, "open", "Open"),
            (102, "full", "Open Full view"),
            (103, "move_monitor", "Move to other monitor"),
            (104, "toggle_hide", "Show icon" if is_hidden else "Hide icon"),
        ]
        for cmd_id, _key, label in items:
            user32.AppendMenuW(menu, MF_STRING, cmd_id, label)
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 105, "Quit Jessi overlay")

        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        cx = int(screen_x or pt.x)
        cy = int(screen_y or pt.y)
        user32.SetForegroundWindow(hwnd)
        selected = int(
            user32.TrackPopupMenu(menu, TPM_LEFTALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD, cx, cy, 0, hwnd, 0)
        )
        mapping = {101: "open", 102: "full", 103: "move_monitor", 104: "toggle_hide", 105: "quit"}
        return mapping.get(selected)
    finally:
        user32.DestroyMenu(menu)


def _startup_shortcut_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "JessiAssistant.lnk"


def is_autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    return _startup_shortcut_path().is_file()


def enable_autostart(project_root: Path | None = None) -> bool:
    if os.name != "nt":
        return False
    root = (project_root or Path(__file__).resolve().parent.parent).resolve()
    bat = root / "start_jessi.bat"
    lnk = _startup_shortcut_path()
    lnk.parent.mkdir(parents=True, exist_ok=True)
    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{str(lnk)}'); "
        f"$s.TargetPath = '{str(bat)}'; "
        f"$s.WorkingDirectory = '{str(root)}'; "
        "$s.WindowStyle = 7; "
        "$s.Description = 'Jessi AI Assistant'; "
        "$s.Save()"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
    return r.returncode == 0 and lnk.is_file()


def disable_autostart() -> bool:
    if os.name != "nt":
        return False
    lnk = _startup_shortcut_path()
    if lnk.is_file():
        lnk.unlink()
    return True
