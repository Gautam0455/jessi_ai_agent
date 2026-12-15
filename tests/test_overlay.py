import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.test_jessi import DummyMessage


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "overlay_test_memory.db")
        os.environ["JESSI_DB"] = self.db_path
        import server.memory as memory

        memory.DB = self.db_path
        memory.init_db()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_geometry_taskbar_edges_dpi_and_two_monitors(self):
        import overlay.win32_helpers as ov_win

        # Taskbar at bottom, left, right across 100%, 125%, 150% DPI on two monitors
        scenarios = [
            # (label, dpi_scale, work_rect, full_rect)
            ("bottom_100", 1.0, (0, 0, 1920, 1040), (0, 0, 1920, 1080)),
            ("left_125", 1.25, (80, 0, 2400, 1350), (0, 0, 2400, 1350)),
            ("right_150", 1.5, (0, 0, 2780, 1620), (0, 0, 2880, 1620)),
        ]
        for label, dpi, work, full in scenarios:
            with self.subTest(scenario=label):
                mon1 = {
                    "index": 0,
                    "device": "DISPLAY1",
                    "primary": True,
                    "work": work,
                    "full": full,
                    "dpi_scale": dpi,
                }
                mon2 = {
                    "index": 1,
                    "device": "DISPLAY2",
                    "primary": False,
                    "work": (full[2], 0, full[2] + work[2] - work[0], work[3]),
                    "full": (full[2], 0, full[2] + full[2], full[3]),
                    "dpi_scale": dpi,
                }
                picked_primary = ov_win.select_monitor([mon1, mon2], "")
                self.assertEqual(picked_primary["device"], "DISPLAY1")
                picked_second = ov_win.select_monitor([mon1, mon2], "DISPLAY2")
                self.assertEqual(picked_second["device"], "DISPLAY2")

                # Launcher sits on right edge of work area (respecting right-side taskbar!)
                lx, ly, lw, lh = ov_win.compute_launcher_rect(mon1, size=52, y_ratio=0.5)
                self.assertEqual((lw, lh), (52, 52))
                self.assertEqual(lx, work[2] - 52 - 8)
                self.assertGreaterEqual(ly, work[1] + 8)
                self.assertLessEqual(ly + lh, work[3] - 8)

                # Panel spans full work height and docks flush to work_right (never covering right taskbar)
                px, py, pw, ph = ov_win.compute_panel_rect(mon1, panel_width=360)
                self.assertEqual(px, work[2] - 360)
                self.assertEqual(py, work[1])
                self.assertEqual(pw, 360)
                self.assertEqual(ph, work[3] - work[1])

                # Second monitor docks to second monitor's work_right
                px2, py2, pw2, ph2 = ov_win.compute_panel_rect(mon2, panel_width=360)
                self.assertEqual(px2, mon2["work"][2] - 360)
                self.assertEqual(py2, mon2["work"][1])
                self.assertEqual((pw2, ph2), (360, mon2["work"][3] - mon2["work"][1]))

    def test_single_instance_mutex_guard(self):
        import overlay.win32_helpers as ov_win

        name = rf"Local\JessiTestMutex_{os.getpid()}"
        m1 = ov_win.SingleInstanceMutex(name=name)
        m2 = ov_win.SingleInstanceMutex(name=name)
        try:
            self.assertTrue(m1.acquire())
            self.assertFalse(m2.acquire())
        finally:
            m1.release()
            m2.release()

        m3 = ov_win.SingleInstanceMutex(name=name)
        try:
            self.assertTrue(m3.acquire())
        finally:
            m3.release()

    def test_overlay_endpoints_drive_mocked_overlay(self):
        import server.main as main

        client = TestClient(main.app)
        mock_notify = AsyncMock(return_value=True)
        fake_overlay_set = {object()}

        with patch.dict(os.environ, {"OVERLAY": "true"}), patch.object(
            main, "_notify_overlay", mock_notify
        ), patch.object(main, "_overlay_clients", fake_overlay_set):
            r_open = client.post("/overlay/open", json={"app_query": "Cursor", "activate": False})
            self.assertEqual(r_open.status_code, 200)
            self.assertTrue(r_open.json()["ok"])
            mock_notify.assert_awaited_with({"cmd": "open", "activate": False, "app_query": "Cursor"})

            r_close = client.post("/overlay/close")
            self.assertEqual(r_close.status_code, 200)
            self.assertTrue(r_close.json()["ok"])
            mock_notify.assert_awaited_with({"cmd": "close"})

            r_toggle = client.post("/overlay/toggle")
            self.assertEqual(r_toggle.status_code, 200)
            self.assertTrue(r_toggle.json()["ok"])
            mock_notify.assert_awaited_with({"cmd": "toggle"})

    def test_status_mapping_activity_permission_and_blocked(self):
        import overlay.app as ov_app
        import server.main as main

        # Pure event -> icon status mapping
        self.assertEqual(ov_app.map_event_to_icon_status({"type": "activity", "status": "running"}), "working")
        self.assertEqual(ov_app.map_event_to_icon_status({"type": "permission_request"}), "approval")
        self.assertEqual(ov_app.map_event_to_icon_status({"type": "activity", "status": "blocked"}), "error")
        self.assertEqual(ov_app.map_event_to_icon_status({"type": "activity", "status": "error"}), "error")
        self.assertEqual(ov_app.map_event_to_icon_status({"type": "message", "text": "done"}), "idle")

        # Live WebSocket launcher role receives working -> approval -> working -> idle, and error on blocked command
        client = TestClient(main.app)
        del_call = SimpleNamespace(
            id="call_del",
            function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "del C:\\temp\\x.txt"})),
        )
        fmt_call = SimpleNamespace(
            id="call_fmt",
            function=SimpleNamespace(name="run_shell", arguments=json.dumps({"command": "format D: /q"})),
        )
        with client.websocket_connect("/ws?role=launcher", headers={"origin": "http://localhost:8000"}) as lws:
            self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "idle"})

            with patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
                main, "recall", return_value=""
            ), patch.object(
                main,
                "ask",
                side_effect=[
                    (DummyMessage(tool_calls=[del_call]), ("u", "k", "m")),
                    (DummyMessage(content="Denied."), ("u", "k", "m")),
                    (DummyMessage(tool_calls=[fmt_call]), ("u", "k", "m")),
                    (DummyMessage(content="Blocked."), ("u", "k", "m")),
                ],
            ):
                with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as cws:
                    # 1. Approval turn -> working -> approval -> working -> idle
                    cws.send_json({"text": "delete temp"})
                    while True:
                        pkt = cws.receive_json()
                        if pkt["type"] == "permission_request":
                            cws.send_json({"approved": False})
                        elif pkt["type"] == "message":
                            break

                    self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "working"})
                    self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "approval"})
                    self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "working"})
                    self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "idle"})

                    # 2. Blocked turn -> working -> error
                    cws.send_json({"text": "format D"})
                    while True:
                        pkt = cws.receive_json()
                        if pkt["type"] == "message":
                            break

                    self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "working"})
                    self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "error"})

    def test_excluded_overlay_window_names_in_ui_control_and_tools(self):
        import server.tools as tools
        import server.ui_control as ui_control

        fake_windows = [
            (1001, 10, "pythonw.exe", "Jessi Launcher"),
            (1002, 10, "pythonw.exe", "Jessi Side"),
            (1003, 20, "Notepad.exe", "Untitled - Notepad"),
        ]
        with patch.object(ui_control, "_enum_windows", return_value=fake_windows):
            matches = ui_control._find_matching_windows("Jessi")
            self.assertEqual(matches, [])
            notepad_matches = ui_control._find_matching_windows("Notepad")
            self.assertEqual(len(notepad_matches), 1)
            self.assertEqual(notepad_matches[0][0], 1003)

        with patch.object(tools, "_enum_windows", return_value=fake_windows):
            found = tools._find_window("Jessi", exclude_substrings=("jessi launcher", "jessi side"))
            self.assertIsNone(found)
            self.assertIn("No separate open window", tools.focus_and_type("Jessi", "hi"))

    def test_native_hwnd_taskbar_hiding_corner_default_and_open_on_start(self):
        import overlay.app as ov_app
        import overlay.config as ov_cfg

        class FakeSize:
            def __init__(self, w, h):
                self.w = w
                self.h = h

        class FakeIntPtr:
            def __init__(self, val):
                self._val = val

            def ToInt64(self):
                return self._val

        fake_native = SimpleNamespace(
            Handle=FakeIntPtr(98765),
            ShowInTaskbar=True,
            MinimumSize=FakeSize(78, 78),
            InvokeRequired=False,
        )
        fake_win = SimpleNamespace(native=fake_native)
        self.assertEqual(ov_app._native_hwnd(fake_win), 98765)

        with patch.object(ov_app, "hide_from_taskbar_ex") as mock_hide_tb:
            hwnd = ov_app._configure_winforms_window(fake_win)
            self.assertEqual(hwnd, 98765)
            self.assertEqual((fake_native.MinimumSize.w, fake_native.MinimumSize.h), (0, 0))
            mock_hide_tb.assert_called_once_with(98765)

        # Default overlay state puts launcher in bottom-right corner and open_on_start=True
        missing_state = ov_cfg.load_overlay_state(Path(self.tmpdir.name) / "nonexistent.json")
        self.assertEqual(missing_state["y_ratio"], 1.0)
        cfg = ov_cfg.OverlayConfig.from_env()
        self.assertTrue(cfg.open_on_start)

        ctrl = ov_app.OverlayController(cfg)
        ctrl.server_online = True
        ctrl.launcher_win = SimpleNamespace(native=SimpleNamespace(Handle=FakeIntPtr(111), ShowInTaskbar=True, MinimumSize=FakeSize(1, 1), InvokeRequired=False))
        ctrl.panel_win = SimpleNamespace(native=SimpleNamespace(Handle=FakeIntPtr(222), ShowInTaskbar=True, MinimumSize=FakeSize(1, 1), InvokeRequired=False), evaluate_js=lambda _js: None)

        with patch.object(ov_app, "hide_from_taskbar_ex"), patch.object(
            ov_app, "apply_launcher_styles"
        ), patch.object(ov_app, "apply_panel_styles"), patch.object(
            ov_app, "show_panel_slide_in"
        ) as mock_slide, patch.object(ov_app, "hide_window") as mock_hide, patch.object(
            ov_app, "show_window_noactivate"
        ) as mock_show_orb, patch.object(ov_app, "place_window_topmost"), patch.object(
            ov_app, "HotkeyAndDisplayListener"
        ), patch.object(ctrl, "_start_tray"), patch.object(ov_app.threading, "Thread"):
            ctrl.on_webview_ready()
            self.assertTrue(ctrl.panel_visible)
            self.assertTrue(ctrl._opened_initial_panel)
            mock_slide.assert_called_once()
            mock_hide.assert_any_call(111)

            ctrl.close_panel()
            self.assertFalse(ctrl.panel_visible)
            mock_hide.assert_any_call(222)
            mock_show_orb.assert_called_with(111)


if __name__ == "__main__":
    unittest.main()
