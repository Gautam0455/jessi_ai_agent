from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import pystray
import webview
from PIL import Image, ImageDraw
from websockets.sync.client import connect as ws_connect

from overlay.config import OverlayConfig, load_overlay_state, save_overlay_state
from overlay.win32_helpers import (
    HotkeyAndDisplayListener,
    SingleInstanceMutex,
    apply_launcher_styles,
    apply_panel_styles,
    compute_corner_panel_rect,
    compute_launcher_rect,
    compute_panel_rect,
    disable_autostart,
    enable_autostart,
    get_foreground_hwnd,
    get_window_rect,
    hide_from_taskbar_ex,
    hide_window,
    install_panel_resize_subclass,
    is_autostart_enabled,
    is_foreground_fullscreen,
    list_monitors,
    place_window_topmost,
    resize_foreground_for_panel,
    restore_resized_window,
    select_monitor,
    show_launcher_context_menu,
    show_panel_slide_in,
    show_window_noactivate,
)

_OFFLINE_LAUNCHER_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden;
    background: #0f172a; font-family: system-ui, -apple-system, sans-serif;
    user-select: none;
  }
  .orb {
    width: 100%; height: 100%; border-radius: 50%;
    background: radial-gradient(circle at 30% 30%, #1e293b, #0f172a 75%);
    border: 2px solid #475569; box-sizing: border-box;
    display: flex; align-items: center; justify-content: center;
    position: relative; cursor: pointer; color: #cbd5e1; font-weight: 800; font-size: 20px;
  }
  .dot {
    position: absolute; right: 6px; bottom: 6px; width: 11px; height: 11px;
    border-radius: 50%; background: #64748b; border: 2px solid #0f172a;
  }
</style>
</head>
<body>
  <div id="orb" class="orb" title="Jessi offline (click to start)">
    J<span class="dot"></span>
  </div>
  <script>
    const orb = document.getElementById('orb');
    let dragging = false, startY = 0, moved = false;
    orb.addEventListener('mousedown', (e) => {
      if (e.button === 0) { dragging = true; startY = e.screenY; moved = false; }
    });
    window.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      const dy = e.screenY - startY;
      if (Math.abs(dy) > 3) {
        moved = true;
        startY = e.screenY;
        window.pywebview?.api?.drag_launcher(dy);
      }
    });
    window.addEventListener('mouseup', () => { dragging = false; });
    orb.addEventListener('click', () => {
      if (!moved) window.pywebview?.api?.toggle_panel();
    });
    orb.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      window.pywebview?.api?.open_launcher_menu(e.screenX, e.screenY);
    });
  </script>
</body>
</html>
"""

_OFFLINE_PANEL_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  html, body {
    margin: 0; padding: 16px; background: #0f172a; color: #f1f5f9;
    font-family: system-ui, -apple-system, sans-serif;
  }
  .card {
    background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 16px;
  }
  button {
    margin-top: 10px; background: #0ea5e9; color: #fff; border: none;
    border-radius: 8px; padding: 8px 14px; font-weight: 600; cursor: pointer;
  }
</style>
</head>
<body>
  <div class="card">
    <h3>Jessi offline</h3>
    <p>Server 127.0.0.1:8000 is not running yet.</p>
    <button onclick="window.pywebview?.api?.start_server()">Start Jessi Server</button>
  </div>
</body>
</html>
"""


def map_event_to_icon_status(event: dict[str, Any]) -> str | None:
    """Map server WebSocket / overlay events to launcher/tray icon status."""
    etype = str(event.get("type") or event.get("cmd") or "").strip().lower()
    if etype in ("overlay_status", "status"):
        st = str(event.get("status") or "").strip().lower()
        return st if st in ("idle", "working", "approval", "error", "offline") else None
    if etype == "permission_request":
        return "approval"
    if etype in ("activity", "ui_action"):
        st = str(event.get("status") or "").strip().lower()
        if st in ("blocked", "error"):
            return "error"
        if st in ("running", "done"):
            return "working"
        if st == "denied":
            return "idle"
    if etype == "message":
        return "idle"
    return None


def _build_tray_icon_image(status: str = "idle") -> Image.Image:
    colors = {
        "idle": "#22c55e",
        "working": "#38bdf8",
        "approval": "#f59e0b",
        "error": "#ef4444",
        "offline": "#64748b",
    }
    dot_color = colors.get(status, "#22c55e")
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 60, 60], fill="#0f172a", outline="#38bdf8", width=4)
    draw.text((25, 19), "J", fill="#f8fafc")
    draw.ellipse([42, 42, 58, 58], fill=dot_color, outline="#0f172a", width=3)
    return img


def _native_hwnd(win: Any) -> int:
    """Safely extract Win32 HWND from a pywebview Window / .NET IntPtr."""
    if win is None:
        return 0
    native = getattr(win, "native", None)
    if native is None:
        return 0
    handle = getattr(native, "Handle", None)
    if handle is None:
        return 0
    for method_name in ("ToInt64", "ToInt32"):
        fn = getattr(handle, method_name, None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                pass
    try:
        return int(handle)
    except Exception:
        return 0


def _configure_winforms_window(win: Any, is_panel: bool = False) -> int:
    """Ensure a WinForms pywebview window stays out of taskbar and configures resize padding."""
    if win is None:
        return 0
    native = getattr(win, "native", None)
    if native is None:
        return 0

    def _apply() -> None:
        try:
            min_sz = getattr(native, "MinimumSize", None)
            if min_sz is not None:
                native.MinimumSize = min_sz.__class__(0, 0)
        except Exception:
            pass
        if is_panel:
            try:
                pad = getattr(native, "Padding", None)
                if pad is not None:
                    native.Padding = pad.__class__(5)
            except Exception:
                pass
        hwnd = _native_hwnd(win)
        if hwnd:
            hide_from_taskbar_ex(hwnd)

    try:
        if getattr(native, "InvokeRequired", False):
            from System import Action

            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        _apply()
    return _native_hwnd(win)


def _check_server_health(server_url: str, timeout: float = 1.2) -> bool:
    try:
        with urllib.request.urlopen(f"{server_url}/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


class OverlayController:
    def __init__(self, cfg: OverlayConfig) -> None:
        self.cfg = cfg
        self.state = load_overlay_state()
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.launcher_win: Any = None
        self.panel_win: Any = None
        self.launcher_hwnd: int = 0
        self.panel_hwnd: int = 0
        self.panel_visible = False
        self.ui_task_active = False
        self.server_online = _check_server_health(cfg.server_url)
        self.fullscreen_hidden = False
        self.resized_window: tuple[int, tuple[int, int, int, int]] | None = None
        self.monitors = list_monitors()
        self.current_monitor = select_monitor(self.monitors, self.state.get("monitor_device", ""))
        self.last_work_sig = tuple(m["work"] for m in self.monitors)
        self.tray_icon: Any = None
        self.hotkey_listener: HotkeyAndDisplayListener | None = None
        self.project_root = Path(__file__).resolve().parent.parent
        self._opened_initial_panel = False

    def launcher_rect(self) -> tuple[int, int, int, int]:
        return compute_launcher_rect(
            self.current_monitor,
            size=self.cfg.launcher_size,
            y_ratio=self.state.get("y_ratio", 1.0),
        )

    def panel_rect(self) -> tuple[int, int, int, int]:
        saved = self.state.get("panel_rect")
        if isinstance(saved, (list, tuple)) and len(saved) == 4:
            try:
                sx, sy, sw, sh = (int(v) for v in saved)
                wl, wt_top, wr, wb = self.current_monitor["work"]
                dpi_scale = max(1.0, float(self.current_monitor.get("dpi_scale", 1.0) or 1.0))
                min_w = round(300 * dpi_scale)
                min_h = round(360 * dpi_scale)
                max_w = max(min_w, wr - wl)
                max_h = max(min_h, wb - wt_top)
                w = max(min_w, min(max_w, sw))
                h = max(min_h, min(max_h, sh))
                x = max(wl, min(wr - w, sx))
                y = max(wt_top, min(wb - h, sy))
                return int(x), int(y), int(w), int(h)
            except (TypeError, ValueError):
                pass
        return compute_corner_panel_rect(
            self.current_monitor,
            panel_width=self.cfg.panel_width,
            panel_height=self.cfg.panel_height,
            margin=12,
        )

    def _on_panel_bounds_changed(self, x: int, y: int, w: int, h: int) -> None:
        with self.lock:
            self.state["panel_rect"] = [int(x), int(y), int(w), int(h)]
            self.state["monitor_device"] = self.current_monitor.get("device", "")
            save_overlay_state(self.state)

    def drag_panel(self, dx: float, dy: float) -> None:
        with self.lock:
            if not self.panel_hwnd:
                return
            rect = get_window_rect(self.panel_hwnd)
            if rect:
                cx, cy, r, b = rect
                cw, ch = max(300, r - cx), max(360, b - cy)
            else:
                cx, cy, cw, ch = self.panel_rect()
            wl, wt_top, wr, wb = self.current_monitor["work"]
            nx = max(wl, min(wr - cw, round(cx + float(dx))))
            ny = max(wt_top, min(wb - ch, round(cy + float(dy))))
            place_window_topmost(self.panel_hwnd, nx, ny, cw, ch, activate=False)
            self._on_panel_bounds_changed(nx, ny, cw, ch)

    def reset_panel_bounds(self) -> None:
        with self.lock:
            self.state.pop("panel_rect", None)
            save_overlay_state(self.state)
            self.redock_windows()
            if not self.panel_visible:
                self.open_panel(activate=True)

    def start_server(self) -> bool:
        bat = self.project_root / "start_jessi.bat"
        if not bat.is_file():
            return False
        try:
            subprocess.Popen(
                ["cmd", "/c", str(bat)],
                cwd=str(self.project_root),
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            return True
        except Exception:
            return False

    def open_panel(self, activate: bool = True) -> None:
        with self.lock:
            if not self.panel_hwnd:
                self.panel_hwnd = _native_hwnd(self.panel_win)
            if not self.panel_hwnd:
                return
            if not self.server_online:
                self.start_server()
            px, py, pw, ph = self.panel_rect()
            if self.ui_task_active:
                activate = False
            if self.cfg.dock_mode == "resize" and not self.panel_visible:
                self.resized_window = resize_foreground_for_panel(
                    (px, py, pw, ph),
                    exclude_hwnds=(self.launcher_hwnd, self.panel_hwnd),
                )
            if self.launcher_hwnd:
                hide_window(self.launcher_hwnd)
            if self.panel_visible:
                place_window_topmost(self.panel_hwnd, px, py, pw, ph, activate=activate)
            else:
                show_panel_slide_in(self.panel_hwnd, px, py, pw, ph, activate=activate)
                self.panel_visible = True
            if activate and self.panel_win is not None:
                try:
                    self.panel_win.evaluate_js("window.__focusJessiInput && window.__focusJessiInput()")
                except Exception:
                    pass

    def close_panel(self) -> None:
        with self.lock:
            if not self.panel_hwnd:
                self.panel_hwnd = _native_hwnd(self.panel_win)
            if not self.panel_hwnd:
                return
            hide_window(self.panel_hwnd)
            self.panel_visible = False
            if self.resized_window is not None:
                restore_resized_window(self.resized_window)
                self.resized_window = None
            if (
                self.launcher_hwnd
                and not self.state.get("icon_hidden")
                and not self.fullscreen_hidden
            ):
                lx, ly, lw, lh = self.launcher_rect()
                place_window_topmost(self.launcher_hwnd, lx, ly, lw, lh, activate=False)
                show_window_noactivate(self.launcher_hwnd)

    def toggle_panel(self) -> None:
        with self.lock:
            if not self.server_online:
                self.start_server()
            if self.panel_visible:
                self.close_panel()
            else:
                self.open_panel(activate=True)

    def drag_launcher(self, dy: float) -> None:
        with self.lock:
            if not self.launcher_hwnd:
                return
            _lx, ly, lw, lh = self.launcher_rect()
            _wl, wt_top, _wr, wb = self.current_monitor["work"]
            min_y = wt_top + 8
            max_y = max(min_y, wb - lh - 8)
            new_y = max(min_y, min(max_y, round(ly + float(dy))))
            span = max(1, max_y - min_y)
            self.state["y_ratio"] = round((new_y - min_y) / float(span), 4)
            self.state["monitor_device"] = self.current_monitor.get("device", "")
            save_overlay_state(self.state)
            nx, ny, nw, nh = self.launcher_rect()
            place_window_topmost(self.launcher_hwnd, nx, ny, nw, nh, activate=False)

    def move_to_other_monitor(self) -> None:
        with self.lock:
            self.monitors = list_monitors()
            if len(self.monitors) <= 1:
                return
            cur_idx = self.current_monitor.get("index", 0)
            nxt = self.monitors[(cur_idx + 1) % len(self.monitors)]
            self.current_monitor = nxt
            self.state["monitor_device"] = nxt.get("device", "")
            save_overlay_state(self.state)
            self.redock_windows()

    def set_icon_hidden(self, hidden: bool) -> None:
        with self.lock:
            self.state["icon_hidden"] = bool(hidden)
            save_overlay_state(self.state)
            if not self.launcher_hwnd:
                return
            if hidden:
                hide_window(self.launcher_hwnd)
            else:
                lx, ly, lw, lh = self.launcher_rect()
                place_window_topmost(self.launcher_hwnd, lx, ly, lw, lh, activate=False)
                show_window_noactivate(self.launcher_hwnd)
            if self.tray_icon is not None:
                try:
                    self.tray_icon.update_menu()
                except Exception:
                    pass

    def toggle_icon_hidden(self) -> None:
        self.set_icon_hidden(not bool(self.state.get("icon_hidden", False)))

    def redock_windows(self) -> None:
        with self.lock:
            self.monitors = list_monitors()
            self.current_monitor = select_monitor(self.monitors, self.state.get("monitor_device", ""))
            if self.launcher_hwnd:
                lx, ly, lw, lh = self.launcher_rect()
                apply_launcher_styles(self.launcher_hwnd, lx, ly, lw)
                if self.state.get("icon_hidden") or self.fullscreen_hidden or self.panel_visible:
                    hide_window(self.launcher_hwnd)
            if self.panel_hwnd:
                px, py, pw, ph = self.panel_rect()
                apply_panel_styles(self.panel_hwnd, px, py, pw, ph)
                if self.panel_visible:
                    place_window_topmost(self.panel_hwnd, px, py, pw, ph, activate=False)

    def open_full_view(self) -> None:
        webbrowser.open(self.cfg.server_url)

    def open_launcher_menu(self, screen_x: int = 0, screen_y: int = 0) -> None:
        action = show_launcher_context_menu(
            self.launcher_hwnd,
            screen_x,
            screen_y,
            is_hidden=bool(self.state.get("icon_hidden", False)),
        )
        if action == "open":
            self.open_panel(activate=True)
        elif action == "full":
            self.open_full_view()
        elif action == "move_monitor":
            self.move_to_other_monitor()
        elif action == "toggle_hide":
            self.toggle_icon_hidden()
        elif action == "quit":
            self.quit()

    def quit(self) -> None:
        self.stop_event.set()
        self.close_panel()
        if self.hotkey_listener:
            self.hotkey_listener.stop()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        for win in (self.panel_win, self.launcher_win):
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass

    def _ws_bridge_loop(self) -> None:
        ws_url = self.cfg.server_url.replace("http://", "ws://").replace("https://", "wss://") + "/overlay/ws"
        while not self.stop_event.is_set():
            try:
                with ws_connect(
                    ws_url,
                    additional_headers={"Origin": self.cfg.server_url},
                    open_timeout=3,
                ) as sock:
                    while not self.stop_event.is_set():
                        try:
                            raw = sock.recv(timeout=1.5)
                        except TimeoutError:
                            continue
                        if not raw:
                            continue
                        ev = json.loads(raw)
                        cmd = ev.get("cmd")
                        if cmd == "open":
                            self.open_panel(activate=ev.get("activate", True) is not False)
                        elif cmd == "close":
                            self.close_panel()
                        elif cmd == "toggle":
                            self.toggle_panel()
                        elif cmd == "status":
                            mapped = map_event_to_icon_status(ev)
                            if mapped and self.tray_icon is not None:
                                try:
                                    self.tray_icon.icon = _build_tray_icon_image(mapped)
                                except Exception:
                                    pass
                        elif cmd == "ui_busy":
                            self.ui_task_active = bool(ev.get("busy"))
                        elif cmd == "permission_request":
                            if self.cfg.auto_open_on_approval:
                                self.open_panel(activate=True)
                        elif cmd == "wake_word":
                            self.open_panel(activate=True)
                            if self.panel_win is not None:
                                try:
                                    self.panel_win.evaluate_js("window.__startJessiVoice && window.__startJessiVoice()")
                                except Exception:
                                    pass
            except Exception:
                self.stop_event.wait(2.0)

    def _monitor_loop(self) -> None:
        last_display_check = 0.0
        while not self.stop_event.is_set():
            now = time.monotonic()
            # 1. Server health monitor (auto-reload live UI when server starts/restarts)
            online = _check_server_health(self.cfg.server_url)
            if online != self.server_online:
                self.server_online = online
                if online:
                    if self.tray_icon is not None:
                        try:
                            self.tray_icon.icon = _build_tray_icon_image("idle")
                        except Exception:
                            pass
                    try:
                        if self.launcher_win is not None:
                            self.launcher_win.load_url(f"{self.cfg.server_url}/?mode=launcher")
                        if self.panel_win is not None:
                            self.panel_win.load_url(f"{self.cfg.server_url}/?mode=mini")
                    except Exception:
                        pass
                    if self.cfg.open_on_start and not self._opened_initial_panel:
                        self._opened_initial_panel = True
                        self.open_panel(activate=False)
                else:
                    if self.tray_icon is not None:
                        try:
                            self.tray_icon.icon = _build_tray_icon_image("offline")
                        except Exception:
                            pass
                    try:
                        if self.launcher_win is not None:
                            self.launcher_win.load_html(_OFFLINE_LAUNCHER_HTML)
                    except Exception:
                        pass

            # 2. Fullscreen hiding
            if self.cfg.hide_in_fullscreen and self.launcher_hwnd:
                fs = is_foreground_fullscreen((self.launcher_hwnd, self.panel_hwnd))
                if fs and not self.fullscreen_hidden:
                    self.fullscreen_hidden = True
                    hide_window(self.launcher_hwnd)
                elif not fs and self.fullscreen_hidden:
                    self.fullscreen_hidden = False
                    if not self.state.get("icon_hidden") and not self.panel_visible:
                        lx, ly, lw, lh = self.launcher_rect()
                        place_window_topmost(self.launcher_hwnd, lx, ly, lw, lh, activate=False)

            # 3. Optional autohide on blur
            if self.cfg.autohide_on_blur and self.panel_visible and not self.ui_task_active:
                fg = get_foreground_hwnd()
                if fg and fg not in (self.panel_hwnd, self.launcher_hwnd):
                    self.close_panel()

            # 4. Periodic work-area / monitor change check
            if now - last_display_check >= 4.0:
                last_display_check = now
                cur_mons = list_monitors()
                cur_sig = tuple(m["work"] for m in cur_mons)
                if cur_sig != self.last_work_sig:
                    self.last_work_sig = cur_sig
                    self.redock_windows()

            self.stop_event.wait(0.6)

    def _start_tray(self) -> None:
        def _toggle_autostart(_icon, _item):
            if is_autostart_enabled():
                disable_autostart()
            else:
                enable_autostart(self.project_root)

        menu = pystray.Menu(
            pystray.MenuItem("Open Jessi", lambda _i, _m: self.open_panel(activate=True), default=True),
            pystray.MenuItem(
                lambda _i: "Show icon" if self.state.get("icon_hidden") else "Hide icon",
                lambda _i, _m: self.toggle_icon_hidden(),
            ),
            pystray.MenuItem("Open Full view", lambda _i, _m: self.open_full_view()),
            pystray.MenuItem("Reset window size", lambda _i, _m: self.reset_panel_bounds()),
            pystray.MenuItem(
                "Start with Windows",
                _toggle_autostart,
                checked=lambda _i: is_autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda _i, _m: self.quit()),
        )
        self.tray_icon = pystray.Icon(
            "JessiOverlay",
            _build_tray_icon_image("idle" if self.server_online else "offline"),
            "Jessi AI Overlay",
            menu,
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def on_webview_ready(self) -> None:
        for win in (self.launcher_win, self.panel_win):
            events = getattr(win, "events", None)
            shown_ev = getattr(events, "shown", None)
            if shown_ev is not None and hasattr(shown_ev, "wait"):
                shown_ev.wait(10)

        self.launcher_hwnd = _configure_winforms_window(self.launcher_win, is_panel=False)
        self.panel_hwnd = _configure_winforms_window(self.panel_win, is_panel=True)

        self.redock_windows()
        if self.panel_hwnd:
            dpi_scale = max(1.0, float(self.current_monitor.get("dpi_scale", 1.0) or 1.0))
            install_panel_resize_subclass(
                self.panel_hwnd,
                self._on_panel_bounds_changed,
                min_w=round(300 * dpi_scale),
                min_h=round(360 * dpi_scale),
            )
        self.hotkey_listener = HotkeyAndDisplayListener(
            self.cfg.hotkey,
            on_hotkey=self.toggle_panel,
            on_display_change=self.redock_windows,
        )
        self.hotkey_listener.start()
        self._start_tray()
        if self.cfg.open_on_start and self.server_online and not self._opened_initial_panel:
            self._opened_initial_panel = True
            self.open_panel(activate=False)
        threading.Thread(target=self._ws_bridge_loop, daemon=True).start()
        threading.Thread(target=self._monitor_loop, daemon=True).start()


class OverlayJsApi:
    """JS bridge exposed to window.pywebview.api inside Launcher and Side Panel."""

    def __init__(self, controller: OverlayController) -> None:
        self._ctrl = controller

    def toggle_panel(self) -> dict[str, Any]:
        self._ctrl.toggle_panel()
        return {"visible": self._ctrl.panel_visible}

    def open_panel(self, activate: bool = True) -> dict[str, Any]:
        self._ctrl.open_panel(activate=activate)
        return {"visible": self._ctrl.panel_visible}

    def close_panel(self) -> dict[str, Any]:
        self._ctrl.close_panel()
        return {"visible": self._ctrl.panel_visible}

    def drag_launcher(self, dy: float) -> None:
        self._ctrl.drag_launcher(dy)

    def drag_panel(self, dx: float, dy: float) -> None:
        self._ctrl.drag_panel(dx, dy)

    def reset_panel(self) -> None:
        self._ctrl.reset_panel_bounds()

    def open_launcher_menu(self, screen_x: int = 0, screen_y: int = 0) -> None:
        self._ctrl.open_launcher_menu(screen_x, screen_y)

    def open_full_view(self) -> None:
        self._ctrl.open_full_view()

    def start_server(self) -> bool:
        return self._ctrl.start_server()


def main() -> int:
    cfg = OverlayConfig.from_env()
    if not cfg.enabled:
        return 0

    mutex = SingleInstanceMutex()
    if not mutex.acquire():
        return 0

    ctrl = OverlayController(cfg)
    api = OverlayJsApi(ctrl)
    dpi_scale = max(1.0, float(ctrl.current_monitor.get("dpi_scale", 1.0) or 1.0))
    lx, ly, lw, lh = ctrl.launcher_rect()
    px, py, pw, ph = ctrl.panel_rect()

    launcher_kwargs: dict[str, Any] = {
        "title": "Jessi Launcher",
        "js_api": api,
        "width": max(1, round(lw / dpi_scale)),
        "height": max(1, round(lh / dpi_scale)),
        "x": round(lx / dpi_scale),
        "y": round(ly / dpi_scale),
        "min_size": (1, 1),
        "resizable": False,
        "frameless": True,
        "easy_drag": False,
        "shadow": False,
        "focus": False,
        "on_top": True,
        "background_color": "#0f172a",
    }
    panel_kwargs: dict[str, Any] = {
        "title": "Jessi Side",
        "js_api": api,
        "width": max(1, round(pw / dpi_scale)),
        "height": max(1, round(ph / dpi_scale)),
        "x": round(px / dpi_scale),
        "y": round(py / dpi_scale),
        "min_size": (300, 360),
        "resizable": True,
        "frameless": True,
        "hidden": True,
        "easy_drag": False,
        "text_select": True,
        "shadow": True,
        "focus": True,
        "on_top": True,
        "background_color": "#0f172a",
    }

    if ctrl.server_online:
        launcher_kwargs["url"] = f"{cfg.server_url}/?mode=launcher"
        panel_kwargs["url"] = f"{cfg.server_url}/?mode=mini"
    else:
        launcher_kwargs["html"] = _OFFLINE_LAUNCHER_HTML
        panel_kwargs["html"] = _OFFLINE_PANEL_HTML

    ctrl.launcher_win = webview.create_window(**launcher_kwargs)
    ctrl.panel_win = webview.create_window(**panel_kwargs)

    ctrl.launcher_win.events.before_show += lambda: _configure_winforms_window(ctrl.launcher_win, is_panel=False)
    ctrl.panel_win.events.before_show += lambda: _configure_winforms_window(ctrl.panel_win, is_panel=True)

    storage = str(Path(os.environ.get("TEMP", ".")) / "jessi_overlay_webview")
    try:
        webview.start(
            ctrl.on_webview_ready,
            gui="edgechromium",
            private_mode=False,
            storage_path=storage,
        )
    finally:
        ctrl.quit()
        mutex.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
