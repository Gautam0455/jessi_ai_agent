from __future__ import annotations

import ctypes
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
    resolved_id, mon = resolve_monitor(monitor_id)
    sct = _get_sct()
    raw = sct.grab(mon)
    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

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
            return {"ok": True, "action": "click", "button": button, "double": double, "x": sx, "y": sy}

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
            _remote_type_text(text, press_enter=press_enter)
            return {"ok": True, "action": "type", "length": len(text), "press_enter": press_enter}

        if action == "key":
            key = str(payload.get("key") or "").strip()
            if not key:
                return {"ok": False, "action": "key", "error": "Missing key."}
            used = ui_control.hotkey([key])
            return {"ok": True, "action": "key", "keys": used}

        if action == "hotkey":
            keys = payload.get("keys")
            if not keys:
                return {"ok": False, "action": "hotkey", "error": "Missing keys."}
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
