from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import io
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

import mss
from PIL import Image

from server import ui_control

_THREAD_LOCAL = threading.local()
_ACTIVITY_LOCK = threading.Lock()
_LAST_ACTIVITY_TS: float = 0.0
_LAST_REMOTE_TARGET: dict[str, Any] = {"sx": None, "sy": None, "hwnd": 0}

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002
_SPI_GETSCREENSAVERRUNNING = 0x0072
_DESKTOP_SWITCHDESKTOP = 0x0100
_TH32CS_SNAPPROCESS = 0x00000002
_UNLOCK_MAX_ATTEMPTS = 5
_UNLOCK_WINDOW_S = 300.0

_VIEWER_LOCK = threading.Lock()
_VIEWER_COUNT = 0
_KEEP_AWAKE_THREAD: threading.Thread | None = None
_UNLOCK_LOCK = threading.Lock()
_UNLOCK_FAILS: list[float] = []


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.getenv(name, str(default)).strip())
    except Exception:
        val = default
    return max(lo, min(hi, val))


def get_stream_defaults() -> dict[str, Any]:
    return {
        "fps": _int_env("STREAM_FPS", 8, 1, 30),
        "idle_fps": _int_env("STREAM_IDLE_FPS", 2, 1, 10),
        "quality": _int_env("STREAM_QUALITY", 60, 20, 95),
        "max_width": _int_env("STREAM_MAX_WIDTH", 1280, 320, 1920),
        "control_enabled": is_remote_control_enabled(),
    }


def is_remote_control_enabled() -> bool:
    return os.getenv("REMOTE_CONTROL_ENABLED", "true").lower() in ("1", "true", "yes")


def notify_activity() -> None:
    """Boost adaptive stream FPS for a short window after user or agent activity."""
    global _LAST_ACTIVITY_TS
    with _ACTIVITY_LOCK:
        _LAST_ACTIVITY_TS = time.monotonic()


def get_last_activity_ts() -> float:
    with _ACTIVITY_LOCK:
        return _LAST_ACTIVITY_TS


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.wintypes.WCHAR * 260),
    ]


def _process_running(exe_name: str) -> bool:
    if os.name != "nt":
        return False
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap == -1 or snap == 0xFFFFFFFF:
        return False
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return False
        target = exe_name.lower()
        while True:
            if str(entry.szExeFile or "").lower() == target:
                return True
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                return False
    finally:
        kernel32.CloseHandle(snap)


def _input_desktop_available() -> bool:
    if os.name != "nt":
        return True
    user32 = ctypes.windll.user32
    handle = user32.OpenInputDesktop(0, False, _DESKTOP_SWITCHDESKTOP)
    if not handle:
        return False
    user32.CloseDesktop(handle)
    return True


def _screensaver_running() -> bool:
    if os.name != "nt":
        return False
    running = ctypes.c_int(0)
    ok = ctypes.windll.user32.SystemParametersInfoW(
        _SPI_GETSCREENSAVERRUNNING, 0, ctypes.byref(running), 0
    )
    return bool(ok and running.value)


def get_session_state() -> dict[str, Any]:
    locked = (not _input_desktop_available()) or _process_running("LogonUI.exe")
    screensaver = _screensaver_running()
    return {
        "locked": bool(locked),
        "screensaver": bool(screensaver),
        "display_asleep": bool(locked or screensaver),
        "can_unlock": True,
    }


def _keep_awake_loop() -> None:
    kernel32 = ctypes.windll.kernel32
    idle_rounds = 0
    while True:
        with _VIEWER_LOCK:
            count = _VIEWER_COUNT
        if count > 0:
            idle_rounds = 0
            kernel32.SetThreadExecutionState(
                _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED
            )
        else:
            idle_rounds += 1
            kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            if idle_rounds >= 2:
                return
        time.sleep(15)


def start_remote_screen_session() -> None:
    global _VIEWER_COUNT, _KEEP_AWAKE_THREAD
    with _VIEWER_LOCK:
        _VIEWER_COUNT += 1
        if _KEEP_AWAKE_THREAD is None or not _KEEP_AWAKE_THREAD.is_alive():
            _KEEP_AWAKE_THREAD = threading.Thread(
                target=_keep_awake_loop, name="jessi-keep-awake", daemon=True
            )
            _KEEP_AWAKE_THREAD.start()


def stop_remote_screen_session() -> None:
    global _VIEWER_COUNT
    with _VIEWER_LOCK:
        _VIEWER_COUNT = max(0, _VIEWER_COUNT - 1)


def wake_laptop_display() -> dict[str, Any]:
    """Wake a sleeping laptop display so the phone can see and unlock it."""
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(
                _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED
            )
        except Exception:
            pass
        try:
            ui_control._send_mouse(ui_control.MOUSEEVENTF_MOVE)
        except Exception:
            pass
        try:
            ui_control._send_vks(0x10)  # Shift wakes the display without typing text
        except Exception:
            pass
    notify_activity()
    state = get_session_state()
    return {"ok": True, "action": "wake", **state}


def _unlock_retry_after() -> int:
    now = time.time()
    with _UNLOCK_LOCK:
        recent = [t for t in _UNLOCK_FAILS if now - t < _UNLOCK_WINDOW_S]
        _UNLOCK_FAILS[:] = recent
        if len(recent) >= _UNLOCK_MAX_ATTEMPTS:
            oldest = min(recent)
            return max(1, int(_UNLOCK_WINDOW_S - (now - oldest)))
        return 0


def _record_unlock_fail() -> None:
    with _UNLOCK_LOCK:
        _UNLOCK_FAILS.append(time.time())


def _clear_unlock_fails() -> None:
    with _UNLOCK_LOCK:
        _UNLOCK_FAILS.clear()


def unlock_laptop(pin: str) -> dict[str, Any]:
    """Wake the laptop and type the owner-entered Windows PIN/password on the lock screen."""
    secret = str(pin or "")
    if len(secret) > 64:
        return {"ok": False, "action": "unlock", "error": "PIN is too long.", **get_session_state()}
    retry_after = _unlock_retry_after()
    if retry_after:
        return {
            "ok": False,
            "action": "unlock",
            "error": f"Too many unlock attempts. Try again in {retry_after}s.",
            **get_session_state(),
        }

    wake_laptop_display()
    time.sleep(0.35)
    state = get_session_state()
    if not state["locked"] and not state["screensaver"]:
        _clear_unlock_fails()
        return {"ok": True, "action": "unlock", "unlocked": True, **state}

    if not secret.strip():
        return {
            "ok": False,
            "action": "unlock",
            "error": "Enter the laptop Windows PIN.",
            **get_session_state(),
        }

    try:
        user32 = ctypes.windll.user32
        width = int(user32.GetSystemMetrics(0) or 1920)
        height = int(user32.GetSystemMetrics(1) or 1080)
        _set_cursor_pos_fast(width // 2, height // 2)
        time.sleep(0.05)
        ui_control._send_mouse(ui_control.MOUSEEVENTF_LEFTDOWN)
        time.sleep(0.02)
        ui_control._send_mouse(ui_control.MOUSEEVENTF_LEFTUP)
        time.sleep(0.25)
        ui_control._send_vks(0x20)  # Space dismisses the lock wallpaper
        time.sleep(0.35)
        ui_control.type_keys_raw(secret, press_enter=True)
        time.sleep(1.1)
    except Exception as e:
        _record_unlock_fail()
        return {"ok": False, "action": "unlock", "error": str(e), **get_session_state()}

    state = get_session_state()
    unlocked = not state["locked"]
    if unlocked:
        _clear_unlock_fails()
        return {"ok": True, "action": "unlock", "unlocked": True, **state}

    _record_unlock_fail()
    return {
        "ok": False,
        "action": "unlock",
        "unlocked": False,
        "error": "Laptop still locked. Check the Windows PIN and try again.",
        **state,
    }


def _placeholder_frame(monitor_id: int, max_width: int, quality: int) -> StreamFrame:
    resolved_id, mon = resolve_monitor(monitor_id)
    width = max(320, min(1920, int(max_width)))
    height = max(180, int(round(width * mon["height"] / max(1, mon["width"]))))
    img = Image.new("RGB", (width, height), color=(8, 12, 24))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(20, min(95, int(quality))), optimize=False, subsampling=0)
    jpeg_bytes = buf.getvalue()
    return StreamFrame(
        jpeg_bytes=jpeg_bytes,
        monitor_id=resolved_id,
        screen_left=mon["left"],
        screen_top=mon["top"],
        screen_w=mon["width"],
        screen_h=mon["height"],
        frame_w=width,
        frame_h=height,
        cursor_nx=None,
        cursor_ny=None,
        frame_hash=hashlib.md5(jpeg_bytes).hexdigest(),
        ts=time.time(),
    )


def _get_sct():
    sct = getattr(_THREAD_LOCAL, "sct", None)
    if sct is None:
        sct = mss.mss()
        _THREAD_LOCAL.sct = sct
    return sct


def list_monitors() -> list[dict[str, Any]]:
    """Return physical monitors (id 1..N) plus virtual all-monitors option if >1."""
    sct = _get_sct()
    raw_monitors = list(sct.monitors or [])
    result: list[dict[str, Any]] = []
    if len(raw_monitors) <= 1:
        if raw_monitors:
            m = raw_monitors[0]
            result.append(
                {
                    "id": 0,
                    "label": "Primary Screen",
                    "left": int(m["left"]),
                    "top": int(m["top"]),
                    "width": int(m["width"]),
                    "height": int(m["height"]),
                    "primary": True,
                }
            )
        return result

    for idx, m in enumerate(raw_monitors[1:], start=1):
        result.append(
            {
                "id": idx,
                "label": f"Monitor {idx}" + (" (Primary)" if idx == 1 else ""),
                "left": int(m["left"]),
                "top": int(m["top"]),
                "width": int(m["width"]),
                "height": int(m["height"]),
                "primary": idx == 1,
            }
        )
    if len(raw_monitors) > 2:
        m0 = raw_monitors[0]
        result.append(
            {
                "id": 0,
                "label": "All Monitors",
                "left": int(m0["left"]),
                "top": int(m0["top"]),
                "width": int(m0["width"]),
                "height": int(m0["height"]),
                "primary": False,
            }
        )
    return result


def resolve_monitor(monitor_id: int = 1) -> tuple[int, dict[str, int]]:
    sct = _get_sct()
    raw_monitors = list(sct.monitors or [])
    if not raw_monitors:
        raise RuntimeError("No monitors available for screen capture.")
    if monitor_id == 0:
        m = raw_monitors[0]
        return 0, {
            "left": int(m["left"]),
            "top": int(m["top"]),
            "width": int(m["width"]),
            "height": int(m["height"]),
        }
    if 1 <= monitor_id < len(raw_monitors):
        m = raw_monitors[monitor_id]
        return monitor_id, {
            "left": int(m["left"]),
            "top": int(m["top"]),
            "width": int(m["width"]),
            "height": int(m["height"]),
        }
    fallback_id = 1 if len(raw_monitors) > 1 else 0
    m = raw_monitors[fallback_id]
    return fallback_id, {
        "left": int(m["left"]),
        "top": int(m["top"]),
        "width": int(m["width"]),
        "height": int(m["height"]),
    }


def normalized_to_screen(nx: float, ny: float, monitor: dict[str, int]) -> tuple[int, int]:
    cx = max(0.0, min(1.0, float(nx)))
    cy = max(0.0, min(1.0, float(ny)))
    sx = int(round(monitor["left"] + cx * max(1, monitor["width"] - 1)))
    sy = int(round(monitor["top"] + cy * max(1, monitor["height"] - 1)))
    return sx, sy


def screen_to_normalized(sx: int, sy: int, monitor: dict[str, int]) -> tuple[float | None, float | None]:
    w = max(1, int(monitor["width"]))
    h = max(1, int(monitor["height"]))
    left = int(monitor["left"])
    top = int(monitor["top"])
    if left <= sx <= left + w and top <= sy <= top + h:
        nx = max(0.0, min(1.0, (sx - left) / float(w)))
        ny = max(0.0, min(1.0, (sy - top) / float(h)))
        return round(nx, 4), round(ny, 4)
    return None, None


@dataclass
class StreamFrame:
    jpeg_bytes: bytes
    monitor_id: int
    screen_left: int
    screen_top: int
    screen_w: int
    screen_h: int
    frame_w: int
    frame_h: int
    cursor_nx: float | None
    cursor_ny: float | None
    frame_hash: str
    ts: float


def capture_jpeg_frame(
    monitor_id: int = 1,
    max_width: int = 1280,
    quality: int = 60,
) -> StreamFrame:
    try:
        resolved_id, mon = resolve_monitor(monitor_id)
        sct = _get_sct()
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        return _placeholder_frame(monitor_id, max_width, quality)

    clamped_w = max(320, min(1920, int(max_width)))
    clamped_q = max(20, min(95, int(quality)))

    if img.width > clamped_w:
        ratio = clamped_w / float(img.width)
        new_h = max(1, int(round(img.height * ratio)))
        img = img.resize((clamped_w, new_h), Image.Resampling.LANCZOS)

    # Fast tiny-thumbnail digest for accurate visual change detection
    thumb = img.resize((64, 36), Image.Resampling.NEAREST)
    frame_hash = hashlib.md5(thumb.tobytes()).hexdigest()

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=clamped_q, optimize=False, subsampling=0)
    jpeg_bytes = buf.getvalue()

    cx, cy = ui_control.get_cursor_pos()
    cursor_nx, cursor_ny = screen_to_normalized(cx, cy, mon)

    return StreamFrame(
        jpeg_bytes=jpeg_bytes,
        monitor_id=resolved_id,
        screen_left=mon["left"],
        screen_top=mon["top"],
        screen_w=mon["width"],
        screen_h=mon["height"],
        frame_w=img.width,
        frame_h=img.height,
        cursor_nx=cursor_nx,
        cursor_ny=cursor_ny,
        frame_hash=frame_hash,
        ts=time.time(),
    )


def _set_cursor_pos_fast(x: int, y: int) -> None:
    tx, ty = int(round(x)), int(round(y))
    if os.name == "nt":
        ctypes.windll.user32.SetCursorPos(tx, ty)
    ui_control.set_expected_cursor((tx, ty))


def _remote_launch(name: str) -> dict[str, Any]:
    key = name.strip().lower()
    if key in ("desktop", "show desktop"):
        ui_control.hotkey(["win", "d"])
        return {"ok": True, "action": "launch", "name": "desktop"}
    if key in ("search", "windows search"):
        ui_control.hotkey(["win", "s"])
        return {"ok": True, "action": "launch", "name": "search"}
    if key in ("chrome", "google chrome", "googlechrome"):
        subprocess.Popen(["cmd", "/c", "start", "", "chrome"], shell=False)
        return {"ok": True, "action": "launch", "name": "chrome"}
    if key in ("explorer", "files", "file explorer"):
        subprocess.Popen(["explorer"], shell=False)
        return {"ok": True, "action": "launch", "name": "explorer"}
    if len(name) > 80:
        return {"ok": False, "action": "launch", "error": "App name is too long."}
    ui_control.hotkey(["win"])
    time.sleep(0.4)
    ui_control.type_text(name, press_enter=True)
    return {"ok": True, "action": "launch", "name": name}


def _root_hwnd_at_point(sx: int, sy: int) -> int:
    if os.name != "nt":
        return 0
    try:
        user32 = ctypes.windll.user32
        pt = ui_control.wt.POINT(int(sx), int(sy))
        hwnd = int(user32.WindowFromPoint(pt) or 0)
        if not hwnd:
            return 0
        return int(user32.GetAncestor(hwnd, 2) or hwnd)
    except Exception:
        return 0


def _foreground_root_hwnd() -> int:
    if os.name != "nt":
        return 0
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0
        return int(user32.GetAncestor(hwnd, 2) or hwnd)
    except Exception:
        return 0


def _hwnd_title_proc(hwnd: int) -> tuple[str, str]:
    if os.name != "nt" or not hwnd:
        return "", ""
    try:
        user32 = ctypes.windll.user32
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        pid = ui_control.wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return title, ui_control._proc_name(int(pid.value))
    except Exception:
        return "", ""


def _hwnd_is_jessi(hwnd: int) -> bool:
    title, proc = _hwnd_title_proc(hwnd)
    return ui_control._is_jessi_window(hwnd, proc, title)


def _focus_remote_hwnd(hwnd: int) -> None:
    """Bring a clicked app forward without the Alt-key trick that can bounce focus to Jessi."""
    if os.name != "nt" or not hwnd:
        return
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)
    fg = int(user32.GetForegroundWindow() or 0)
    this_tid = int(kernel32.GetCurrentThreadId() or 0)
    fg_tid = int(user32.GetWindowThreadProcessId(fg, None) or 0) if fg else 0
    target_tid = int(user32.GetWindowThreadProcessId(hwnd, None) or 0)
    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != this_tid:
            attached_fg = bool(user32.AttachThreadInput(this_tid, fg_tid, True))
        if target_tid and target_tid != this_tid and target_tid != fg_tid:
            attached_target = bool(user32.AttachThreadInput(this_tid, target_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            user32.AttachThreadInput(this_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(this_tid, fg_tid, False)


def _remember_remote_target(sx: int, sy: int) -> int:
    hwnd = _root_hwnd_at_point(sx, sy)
    _LAST_REMOTE_TARGET["sx"] = int(sx)
    _LAST_REMOTE_TARGET["sy"] = int(sy)
    _LAST_REMOTE_TARGET["hwnd"] = hwnd
    _LAST_REMOTE_TARGET["jessi"] = _hwnd_is_jessi(hwnd)
    return hwnd


def _keep_clicked_window_focused(hwnd: int) -> None:
    """If the tap landed on File Explorer or another app, do not let Jessi take focus."""
    if not hwnd:
        return
    time.sleep(0.04)
    focused_now = _foreground_root_hwnd()
    if focused_now == hwnd:
        return
    if _hwnd_is_jessi(hwnd):
        return
    _focus_remote_hwnd(hwnd)
    time.sleep(0.03)
    if _foreground_root_hwnd() != hwnd and _hwnd_is_jessi(_foreground_root_hwnd()):
        _focus_remote_hwnd(hwnd)


def _resolve_remote_target_point(payload: dict[str, Any], monitor: dict[str, int]) -> tuple[int, int] | None:
    sx = _LAST_REMOTE_TARGET.get("sx")
    sy = _LAST_REMOTE_TARGET.get("sy")
    if sx is not None and sy is not None:
        return int(sx), int(sy)
    if payload.get("nx") is not None and payload.get("ny") is not None:
        return normalized_to_screen(payload["nx"], payload["ny"], monitor)
    return None


def _click_screen_point(sx: int, sy: int) -> None:
    _set_cursor_pos_fast(sx, sy)
    time.sleep(0.015)
    ui_control._send_mouse(ui_control.MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.02)
    ui_control._send_mouse(ui_control.MOUSEEVENTF_LEFTUP)


def _prepare_remote_keyboard_target(
    payload: dict[str, Any],
    monitor: dict[str, int],
    click_to_caret: bool = False,
) -> dict[str, Any]:
    """Keep typing on the last clicked app. Do not re-target Jessi if another app was clicked."""
    remembered = int(_LAST_REMOTE_TARGET.get("hwnd") or 0)
    point = _resolve_remote_target_point(payload, monitor)
    if not remembered and not point:
        return {"focused": False}
    sx, sy = point if point else (0, 0)
    live_hwnd = _root_hwnd_at_point(sx, sy) if point else 0
    hwnd = remembered or live_hwnd
    if remembered and not _hwnd_is_jessi(remembered):
        hwnd = remembered
    elif live_hwnd:
        hwnd = live_hwnd
    focused_now = _foreground_root_hwnd()
    restored = False
    if hwnd and hwnd != focused_now:
        _focus_remote_hwnd(hwnd)
        time.sleep(0.05)
        restored = True
        if click_to_caret and point and _foreground_root_hwnd() == hwnd:
            _click_screen_point(sx, sy)
            time.sleep(0.03)
    if hwnd and not _hwnd_is_jessi(hwnd) and _hwnd_is_jessi(_foreground_root_hwnd()):
        _focus_remote_hwnd(hwnd)
        restored = True
    return {
        "focused": bool(hwnd),
        "hwnd": hwnd,
        "x": sx,
        "y": sy,
        "restored": restored,
        "jessi": _hwnd_is_jessi(hwnd),
    }


def _remote_type_text(text: str, press_enter: bool = False) -> str:
    if not text and not press_enter:
        return "Empty text."
    active = ui_control.get_active_window()
    if text:
        ui_control._set_clipboard(text)
        if active.get("process", "").lower() == "windowsterminal.exe":
            ui_control._send_vks(0x11, 0x10, 0x56)  # Ctrl+Shift+V
        else:
            ui_control._send_vks(0x11, 0x56)  # Ctrl+V
    if press_enter:
        time.sleep(0.04)
        ui_control._send_vks(0x0D)
    return "Typed text."


def execute_remote_input(payload: dict[str, Any], monitor_id: int = 1) -> dict[str, Any]:
    """Execute a manual remote input event from an authenticated mobile client."""
    action = str(payload.get("type") or "").strip().lower()
    if not is_remote_control_enabled():
        return {"ok": False, "action": action, "error": "Remote control is disabled on server."}

    notify_activity()
    _, mon = resolve_monitor(monitor_id)

    try:
        if action == "wake":
            return wake_laptop_display()

        if action == "unlock":
            return unlock_laptop(str(payload.get("pin") or payload.get("text") or ""))

        session = get_session_state()
        if session["locked"] or session["screensaver"]:
            wake_laptop_display()

        if action == "move":
            sx, sy = normalized_to_screen(payload["nx"], payload["ny"], mon)
            _set_cursor_pos_fast(sx, sy)
            return {"ok": True, "action": "move", "x": sx, "y": sy}

        if action == "click":
            sx, sy = normalized_to_screen(payload["nx"], payload["ny"], mon)
            button = str(payload.get("button") or "left").strip().lower()
            double = bool(payload.get("double", False))
            _set_cursor_pos_fast(sx, sy)
            time.sleep(0.015)
            if button == "right":
                down, up = ui_control.MOUSEEVENTF_RIGHTDOWN, ui_control.MOUSEEVENTF_RIGHTUP
            elif button == "middle":
                down, up = ui_control.MOUSEEVENTF_MIDDLEDOWN, ui_control.MOUSEEVENTF_MIDDLEUP
            else:
                down, up = ui_control.MOUSEEVENTF_LEFTDOWN, ui_control.MOUSEEVENTF_LEFTUP
            ui_control._send_mouse(down)
            time.sleep(0.02)
            ui_control._send_mouse(up)
            if double:
                time.sleep(0.05)
                ui_control._send_mouse(down)
                time.sleep(0.02)
                ui_control._send_mouse(up)
            target_hwnd = _remember_remote_target(sx, sy)
            _keep_clicked_window_focused(target_hwnd)
            editable = False
            if button == "left":
                time.sleep(0.12)
                editable = ui_control.is_focused_text_input()
            session = get_session_state()
            return {
                "ok": True,
                "action": "click",
                "button": button,
                "double": double,
                "x": sx,
                "y": sy,
                "editable": editable and not session["locked"],
                **session,
            }

        if action == "drag":
            sx1, sy1 = normalized_to_screen(payload["nx1"], payload["ny1"], mon)
            sx2, sy2 = normalized_to_screen(payload["nx2"], payload["ny2"], mon)
            _set_cursor_pos_fast(sx1, sy1)
            time.sleep(0.02)
            ui_control._send_mouse(ui_control.MOUSEEVENTF_LEFTDOWN)
            time.sleep(0.03)
            steps = 8
            for i in range(1, steps + 1):
                t = i / float(steps)
                ix = int(round(sx1 + (sx2 - sx1) * t))
                iy = int(round(sy1 + (sy2 - sy1) * t))
                _set_cursor_pos_fast(ix, iy)
                time.sleep(0.015)
            ui_control._send_mouse(ui_control.MOUSEEVENTF_LEFTUP)
            target_hwnd = _remember_remote_target(sx2, sy2)
            _keep_clicked_window_focused(target_hwnd)
            return {"ok": True, "action": "drag", "from": [sx1, sy1], "to": [sx2, sy2]}

        if action == "scroll":
            if payload.get("nx") is not None and payload.get("ny") is not None:
                sx, sy = normalized_to_screen(payload["nx"], payload["ny"], mon)
                _set_cursor_pos_fast(sx, sy)
                time.sleep(0.01)
            dx = int(payload.get("dx") or 0)
            dy = int(payload.get("dy") or 0)
            if dy:
                ui_control._send_mouse(ui_control.MOUSEEVENTF_WHEEL, dy * 120)
            if dx:
                ui_control._send_mouse(ui_control.MOUSEEVENTF_HWHEEL, dx * 120)
            return {"ok": True, "action": "scroll", "dx": dx, "dy": dy}

        if action == "type":
            text = str(payload.get("text") or "")
            press_enter = bool(payload.get("press_enter", False))
            session = get_session_state()
            if session["locked"]:
                ui_control.type_keys_raw(text, press_enter=press_enter)
                return {
                    "ok": True,
                    "action": "type",
                    "length": len(text),
                    "press_enter": press_enter,
                    **get_session_state(),
                }
            target = _prepare_remote_keyboard_target(payload, mon, click_to_caret=True)
            _remote_type_text(text, press_enter=press_enter)
            return {
                "ok": True,
                "action": "type",
                "length": len(text),
                "press_enter": press_enter,
                "target": target,
            }

        if action == "key":
            key = str(payload.get("key") or "").strip()
            if not key:
                return {"ok": False, "action": "key", "error": "Missing key."}
            if not get_session_state()["locked"]:
                _prepare_remote_keyboard_target(payload, mon, click_to_caret=False)
            used = ui_control.hotkey([key])
            return {"ok": True, "action": "key", "keys": used}

        if action == "hotkey":
            keys = payload.get("keys")
            if not keys:
                return {"ok": False, "action": "hotkey", "error": "Missing keys."}
            if not get_session_state()["locked"]:
                _prepare_remote_keyboard_target(payload, mon, click_to_caret=False)
            used = ui_control.hotkey(keys)
            return {"ok": True, "action": "hotkey", "keys": used}

        if action == "launch":
            name = str(payload.get("name") or "").strip()
            if not name:
                return {"ok": False, "action": "launch", "error": "Missing app name."}
            return _remote_launch(name)

        return {"ok": False, "action": action, "error": f"Unsupported action '{action}'."}
    except Exception as e:
        return {"ok": False, "action": action, "error": str(e)}
