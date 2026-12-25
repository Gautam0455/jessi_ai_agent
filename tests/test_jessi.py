import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient


class DummyMessage:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls

    def model_dump(self, exclude_none=True):
        data = {"role": "assistant"}
        if self.content is not None or not exclude_none:
            data["content"] = self.content
        if self.tool_calls is not None:
            data["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in self.tool_calls
            ]
        return data


class JessiTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "test_memory.db")
        os.environ["JESSI_DB"] = self.db_path
        import server.memory as memory

        memory.DB = self.db_path
        memory.init_db()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_brain_fallback_and_skip_empty(self):
        import server.brain as brain

        fake_providers = [
            ("https://p1.example", "", "m1"),
            ("https://p2.example", "bad_key", "m2"),
            ("https://p3.example", "ollama", "m3"),
        ]
        ok_msg = DummyMessage(content="Namaste!")
        ok_resp = SimpleNamespace(choices=[SimpleNamespace(message=ok_msg)])

        def make_client(base_url, api_key, max_retries, timeout):
            client = MagicMock()
            if api_key == "bad_key":
                client.chat.completions.create.side_effect = RuntimeError("401 invalid")
            else:
                client.chat.completions.create.return_value = ok_resp
            return client

        with patch.object(brain, "PROVIDERS", fake_providers), patch.object(
            brain, "OpenAI", side_effect=make_client
        ):
            msg, used = brain.ask([{"role": "user", "content": "Hi"}])
            self.assertEqual(msg.content, "Namaste!")
            self.assertEqual(used[2], "m3")
        self.assertIn("NO AUTOMATIC SYSTEM CHANGES RULE", brain.SYSTEM)
        self.assertIn("PERMANENTLY BLOCKED (ALWAYS DENIED)", brain.SYSTEM)

    def test_memory_history_and_triggers(self):
        import server.memory as memory

        with patch.object(memory, "remember") as mock_remember:
            memory.save_message("user", "Remember my laptop password is NOT stored here")
            memory.save_message("assistant", "Got it")
            memory.save_message("user", "याद रख कल मीटिंग है")
            memory.save_message("user", "Just saying hello")

            self.assertEqual(mock_remember.call_count, 2)

        hist = memory.history(10)
        self.assertEqual(len(hist), 4)
        self.assertEqual(hist[0]["role"], "user")
        self.assertEqual(hist[-1]["content"], "Just saying hello")

    def test_tools_safety_and_execution(self):
        import server.tools as tools

        self.assertTrue(tools.FULL_PERMISSION)
        self.assertEqual(tools.NEEDS_APPROVAL, set())

        self.assertEqual(tools.open_url("file:///C:/Windows"), "Only web links are allowed.")

        target = Path(self.tmpdir.name) / "sub" / "hello.txt"
        self.assertIn("Written to", tools.write_file(str(target), "kem cho"))
        self.assertEqual(tools.read_file(str(target)), "kem cho")
        self.assertIn("hello.txt", tools.list_directory(str(target.parent)))
        self.assertEqual(tools.run_python("print(2 + 3)").strip(), "5")

        with patch.object(tools.subprocess, "Popen") as mock_popen, patch.object(
            tools, "_run_ps", return_value=""
        ) as mock_ps, patch.object(tools, "_focus_window") as mock_focus, patch.object(
            tools, "_set_clipboard"
        ) as mock_clip, patch.object(
            tools, "_send_vks"
        ) as mock_vks, patch.object(
            tools, "_find_window", return_value=303
        ), patch.object(
            tools,
            "_enum_windows",
            return_value=[
                (101, 202, "cmd.exe", "Command Prompt"),
                (102, 203, "cmd.exe", "Admin Command Prompt"),
            ],
        ):
            self.assertIn("Launched", tools.open_app("cursor"))
            self.assertIn("Command Prompt", tools.list_windows())
            multi = tools.focus_and_type("cmd", "echo hi")
            self.assertIn("Multiple open windows match", multi)
            self.assertIn("hwnd=102", multi)
            self.assertIn(
                "Focused 'Admin Command Prompt'",
                tools.focus_and_type("cmd", "echo hi", hwnd="102"),
            )
            self.assertEqual(tools.type_text("hello", press_enter="true"), "Typed text into active window.")
            self.assertEqual(tools.press_keys("^l"), "Sent keys: ^l")
            self.assertIn("Cursor AI chat", tools.cursor_prompt("build a todo app"))
            self.assertGreaterEqual(mock_popen.call_count, 2)
            self.assertEqual(mock_ps.call_count, 1)
            self.assertEqual(mock_focus.call_count, 2)
            self.assertEqual(mock_clip.call_count, 3)
            self.assertGreaterEqual(mock_vks.call_count, 5)

    def test_server_http_and_websocket_permission_gate(self):
        import server.main as main

        client = TestClient(main.app)

        # Health, config & static frontend
        self.assertEqual(client.get("/health").json(), {"status": "ok"})
        self.assertEqual(client.get("/config").json(), {"name": "Jessi", "full_permission": True})
        root = client.get("/")
        self.assertEqual(root.status_code, 200)
        self.assertIn("Jessi", root.text)

        # Reject unauthorized origin
        with self.assertRaises(Exception):
            with client.websocket_connect("/ws", headers={"origin": "https://evil.example"}):
                pass

        # Approve and deny flow over WebSocket (when NEEDS_APPROVAL is enabled)
        tool_call = SimpleNamespace(
            id="call_1",
            function=SimpleNamespace(
                name="run_python",
                arguments=json.dumps({"code": "print('ok')"}),
            ),
        )
        ask_responses = [
            (DummyMessage(tool_calls=[tool_call]), ("u", "k", "m")),
            (DummyMessage(content="Denied as requested."), ("u", "k", "m")),
            (DummyMessage(tool_calls=[tool_call]), ("u", "k", "m")),
            (DummyMessage(content="Ran python: ok"), ("u", "k", "m")),
        ]

        with patch.object(main, "NEEDS_APPROVAL", {"run_python"}), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "ask", side_effect=ask_responses):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                # 1. Deny flow
                ws.send_json({"text": "run python"})
                step1_run = ws.receive_json()
                self.assertEqual(step1_run, {"type": "step", "tool": "run_python", "args": {"code": "print('ok')"}, "status": "running"})
                act1_run = ws.receive_json()
                self.assertEqual(act1_run["type"], "activity")
                self.assertEqual(act1_run["status"], "running")
                req = ws.receive_json()
                self.assertEqual(req["type"], "permission_request")
                self.assertEqual(req["tool"], "run_python")
                ws.send_json({"approved": False})
                step1_err = ws.receive_json()
                self.assertEqual(step1_err["type"], "step")
                self.assertEqual(step1_err["status"], "error")
                act1_denied = ws.receive_json()
                self.assertEqual(act1_denied["type"], "activity")
                self.assertEqual(act1_denied["status"], "denied")
                reply = ws.receive_json()
                self.assertEqual(reply, {"type": "message", "text": "Denied as requested."})

                # 2. Approve flow
                ws.send_json({"text": "run python again"})
                step2_run = ws.receive_json()
                self.assertEqual(step2_run["type"], "step")
                self.assertEqual(step2_run["status"], "running")
                act2_run = ws.receive_json()
                self.assertEqual(act2_run["type"], "activity")
                self.assertEqual(act2_run["status"], "running")
                req2 = ws.receive_json()
                self.assertEqual(req2["type"], "permission_request")
                ws.send_json({"approved": True})
                step2_done = ws.receive_json()
                self.assertEqual(step2_done["type"], "step")
                self.assertEqual(step2_done["status"], "done")
                act2_done = ws.receive_json()
                self.assertEqual(act2_done["type"], "activity")
                self.assertEqual(act2_done["status"], "done")
                reply2 = ws.receive_json()
                self.assertEqual(reply2, {"type": "message", "text": "Ran python: ok"})

    def test_voice_endpoints(self):
        import server.main as main

        client = TestClient(main.app)
        with patch.object(main, "transcribe", return_value=("Kem cho", "gu")):
            res = client.post(
                "/transcribe",
                files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"text": "Kem cho", "language": "gu"})

        async def fake_speak(text, lang="en", out="reply.mp3"):
            Path(out).write_bytes(b"FAKE-MP3")
            return out

        with patch.object(main, "speak", side_effect=fake_speak):
            res = client.post("/tts", json={"text": "Namaste", "lang": "hi"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, b"FAKE-MP3")

    def test_blocked_disk_and_delete_approval_gates(self):
        import server.main as main
        import server.tools as tools

        # Safe actions do not trigger blocked or delete classification
        self.assertIsNone(tools.classify_blocked_action("run_shell", {"command": "echo hello"}))
        self.assertIsNone(tools.classify_delete_action("run_shell", {"command": "echo hello"}))
        self.assertIsNone(tools.classify_blocked_action("run_python", {"code": "print('{}'.format(42))"}))
        self.assertIsNone(tools.classify_delete_action("run_python", {"code": "print('{}'.format(42))"}))

        # Disk/partition format, delete, and wipe commands are permanently blocked (always denied)
        blocked_cases = [
            ("run_shell", {"command": "format D: /q"}),
            ("run_shell", {"command": "diskpart"}),
            ("run_shell", {"command": "Format-Volume -DriveLetter E"}),
            ("run_shell", {"command": "Clear-Disk -Number 1 -RemoveData"}),
            ("run_shell", {"command": "Initialize-Disk -Number 1"}),
            ("run_shell", {"command": "Remove-Partition -DiskNumber 1 -PartitionNumber 2"}),
            ("run_shell", {"command": "Reset-PhysicalDisk -FriendlyName Disk1"}),
            ("run_shell", {"command": "Remove-Disk -Number 1"}),
            ("run_shell", {"command": "Remove-VirtualDisk -FriendlyName vdisk"}),
            ("run_shell", {"command": "cipher /w:D"}),
            ("run_shell", {"command": "vssadmin delete shadows /all"}),
            ("run_shell", {"command": "fsutil volume dismount D:"}),
            ("run_shell", {"command": "wmic partition where index=1 delete"}),
            ("run_python", {"code": "import os; os.system('format D: /q')"}),
            ("focus_and_type", {"window_query": "cmd", "text": "format E:"}),
            ("type_text", {"text": "Remove-Partition -DriveLetter D"}),
            ("open_app", {"name_or_path": "diskpart"}),
        ]
        for tool_name, tool_args in blocked_cases:
            with self.subTest(blocked_tool=tool_name, args=tool_args):
                self.assertIsNotNone(tools.classify_blocked_action(tool_name, tool_args))
                with self.assertRaises(PermissionError):
                    tools.run_tool(tool_name, tool_args, approved_delete=True)

        # Every file/folder delete command always requires explicit approval
        delete_cases = [
            ("run_shell", {"command": 'rmdir /s /q "C:\\Jeep"'}),
            ("run_shell", {"command": "del /f C:\\temp\\a.txt"}),
            ("run_shell", {"command": "Remove-Item -Recurse C:\\Jeep"}),
            ("run_python", {"code": "import shutil; shutil.rmtree('C:/Jeep')"}),
            ("run_python", {"code": "import os; os.remove('C:/temp/a.txt')"}),
            ("focus_and_type", {"window_query": "cmd", "text": "rmdir /s /q C:\\Jeep"}),
            ("type_text", {"text": "del /q C:\\temp\\a.txt"}),
        ]
        for tool_name, tool_args in delete_cases:
            with self.subTest(delete_tool=tool_name, args=tool_args):
                self.assertIsNone(tools.classify_blocked_action(tool_name, tool_args))
                self.assertIsNotNone(tools.classify_delete_action(tool_name, tool_args))
                with self.assertRaises(PermissionError):
                    tools.run_tool(tool_name, tool_args)

        # WebSocket gate: blocked disk commands always denied; file/folder delete requires Approve/Deny; safe commands auto-run
        client = TestClient(main.app)
        format_call = SimpleNamespace(
            id="call_fmt",
            function=SimpleNamespace(
                name="run_shell",
                arguments=json.dumps({"command": "format D: /q"}),
            ),
        )
        jeep_dir = Path(self.tmpdir.name) / "Jeep"
        jeep_dir.mkdir(parents=True, exist_ok=True)
        delete_call = SimpleNamespace(
            id="call_del",
            function=SimpleNamespace(
                name="run_shell",
                arguments=json.dumps({"command": f'rmdir /s /q "{jeep_dir}"'}),
            ),
        )
        safe_call = SimpleNamespace(
            id="call_safe",
            function=SimpleNamespace(
                name="run_shell",
                arguments=json.dumps({"command": "echo safe"}),
            ),
        )
        ask_responses = [
            (DummyMessage(tool_calls=[format_call]), ("u", "k", "m")),
            (DummyMessage(content="Disk/partition format commands are always denied."), ("u", "k", "m")),
            (DummyMessage(tool_calls=[delete_call]), ("u", "k", "m")),
            (DummyMessage(content="Delete cancelled by user."), ("u", "k", "m")),
            (DummyMessage(tool_calls=[delete_call]), ("u", "k", "m")),
            (DummyMessage(content="Deleted Jeep after approval."), ("u", "k", "m")),
            (DummyMessage(tool_calls=[safe_call]), ("u", "k", "m")),
            (DummyMessage(content="Safe command ran."), ("u", "k", "m")),
        ]

        with patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "AUTO_SIDE_DOCK", True), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "ask", side_effect=ask_responses), patch.object(
            main, "reveal_in_explorer", return_value=True
        ), patch.object(
            main, "arrange_app_and_side_panel", return_value={"side_hwnd": 1, "app_hwnd": 2}
        ), patch.object(
            tools, "run_shell", return_value="MOCKED_EXECUTION"
        ) as mock_shell, patch.dict(tools.FUNCS, {"run_shell": lambda **kw: tools.run_shell(**kw)}):
            def _recv_skip_step(sock):
                while True:
                    pkt = sock.receive_json()
                    if pkt.get("type") != "step":
                        return pkt

            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                # 1. Blocked disk format command -> streams running+blocked activity, never runs
                ws.send_json({"text": "format D drive"})
                act_blk_run = _recv_skip_step(ws)
                self.assertEqual(act_blk_run["type"], "activity")
                self.assertEqual(act_blk_run["status"], "running")
                act_blk = _recv_skip_step(ws)
                self.assertEqual(act_blk["type"], "activity")
                self.assertEqual(act_blk["status"], "blocked")
                reply_blocked = _recv_skip_step(ws)
                self.assertEqual(
                    reply_blocked,
                    {"type": "message", "text": "Disk/partition format commands are always denied."},
                )
                self.assertEqual(mock_shell.call_count, 0)

                # 2. Delete folder command denied -> prompts for approval, does NOT execute when denied
                ws.send_json({"text": "delete Jeep folder"})
                act_del_run = _recv_skip_step(ws)
                self.assertEqual(act_del_run["type"], "activity")
                self.assertEqual(act_del_run["status"], "running")
                req = _recv_skip_step(ws)
                self.assertEqual(req["type"], "permission_request")
                self.assertEqual(req["tool"], "run_shell")
                self.assertTrue(req["critical"])
                self.assertIn("deletion", req["reason"].lower())
                ws.send_json({"approved": False})
                act_del_denied = _recv_skip_step(ws)
                self.assertEqual(act_del_denied["type"], "activity")
                self.assertEqual(act_del_denied["status"], "denied")
                reply_denied = _recv_skip_step(ws)
                self.assertEqual(
                    reply_denied,
                    {"type": "message", "text": "Delete cancelled by user."},
                )
                self.assertEqual(mock_shell.call_count, 0)

                # 3. Delete folder command explicitly approved -> executes once and sends location update
                ws.send_json({"text": "delete Jeep folder yes"})
                act_del2_run = _recv_skip_step(ws)
                self.assertEqual(act_del2_run["status"], "running")
                req2 = _recv_skip_step(ws)
                self.assertTrue(req2["critical"])
                ws.send_json({"approved": True})
                act_del2_done = _recv_skip_step(ws)
                self.assertEqual(act_del2_done["status"], "done")
                loc_del = _recv_skip_step(ws)
                self.assertEqual(loc_del["type"], "location")
                self.assertEqual(loc_del["target"], str(jeep_dir))
                reply_approved = _recv_skip_step(ws)
                self.assertEqual(
                    reply_approved,
                    {"type": "message", "text": "Deleted Jeep after approval."},
                )
                self.assertEqual(mock_shell.call_count, 1)

                # 4. Safe non-delete command -> runs directly without prompt
                ws.send_json({"text": "say safe"})
                act_safe_run = _recv_skip_step(ws)
                self.assertEqual(act_safe_run["status"], "running")
                act_safe_done = _recv_skip_step(ws)
                self.assertEqual(act_safe_done["status"], "done")
                reply3 = _recv_skip_step(ws)
                self.assertEqual(reply3, {"type": "message", "text": "Safe command ran."})
                self.assertEqual(mock_shell.call_count, 2)

    def test_live_location_snapshot_and_explorer_redirect(self):
        import server.main as main
        import server.tools as tools

        new_dir = Path(self.tmpdir.name) / "Gautam"
        self.assertEqual(
            tools.extract_target_path("run_shell", {"command": f'mkdir "{new_dir}"'}),
            new_dir,
        )

        client = TestClient(main.app)
        root_res = client.get("/")
        self.assertIn("no-store", root_res.headers.get("cache-control", ""))

        mkdir_call = SimpleNamespace(
            id="call_mkdir",
            function=SimpleNamespace(
                name="run_shell",
                arguments=json.dumps({"command": f'mkdir "{new_dir}"'}),
            ),
        )
        ask_responses = [
            (DummyMessage(tool_calls=[mkdir_call]), ("u", "k", "m")),
            (DummyMessage(content="Created Gautam folder."), ("u", "k", "m")),
        ]

        with patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "AUTO_SIDE_DOCK", True), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "ask", side_effect=ask_responses), patch.object(
            main, "reveal_in_explorer", return_value=True
        ) as mock_reveal, patch.object(
            main, "arrange_app_and_side_panel", return_value={"side_hwnd": 111, "app_hwnd": 222}
        ) as mock_dock:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": f"create folder {new_dir}"})
                step_run = ws.receive_json()
                self.assertEqual(step_run["type"], "step")
                self.assertEqual(step_run["status"], "running")
                act_run = ws.receive_json()
                self.assertEqual(act_run["type"], "activity")
                self.assertEqual(act_run["status"], "running")
                step_done = ws.receive_json()
                self.assertEqual(step_done["type"], "step")
                self.assertEqual(step_done["status"], "done")
                act_done = ws.receive_json()
                self.assertEqual(act_done["type"], "activity")
                self.assertEqual(act_done["status"], "done")
                loc = ws.receive_json()
                self.assertEqual(loc["type"], "location")
                self.assertEqual(loc["target"], str(new_dir))
                self.assertEqual(loc["highlight"], "Gautam")
                self.assertTrue(
                    any(e["name"] == "Gautam" and e["highlight"] for e in loc["entries"])
                )
                reply = ws.receive_json()
                self.assertEqual(reply, {"type": "message", "text": "Created Gautam folder."})
                mock_reveal.assert_called_once_with(new_dir, "run_shell")

            # Allow background side-dock task to finish
            import time as _time
            for _ in range(20):
                if mock_dock.called:
                    break
                _time.sleep(0.02)
            mock_dock.assert_any_call(
                "explorer",
                "http://127.0.0.1:8000/?mode=mini",
                "Jessi Side",
            )

            open_ok = client.post("/open-folder", json={"path": str(new_dir)})
            self.assertEqual(open_ok.status_code, 200)
            self.assertTrue(open_ok.json()["opened"])

            side_res = client.post("/side-mode", json={"app_query": "notepad"})
            self.assertEqual(side_res.status_code, 200)
            self.assertEqual(side_res.json(), {"ok": True, "side_hwnd": 111, "app_hwnd": 222})

            missing = Path(self.tmpdir.name) / "does_not_exist"
            with patch.object(main, "reveal_in_explorer", return_value=False):
                open_missing = client.post("/open-folder", json={"path": str(missing)})
                self.assertEqual(open_missing.status_code, 404)

        # Verify arrange_app_and_side_panel places app on left and Jessi Side topmost on right
        with patch.object(tools, "_get_work_area", return_value=(0, 0, 1920, 1040)), patch.object(
            tools, "open_side_panel", return_value=501
        ), patch.object(tools, "_find_window", return_value=777), patch.object(
            tools, "_place_window"
        ) as mock_place:
            res = tools.arrange_app_and_side_panel("notepad")
            self.assertEqual(res, {"side_hwnd": 501, "app_hwnd": 777})
            mock_place.assert_called_once_with(777, 0, 0, 1540, 1040, topmost=False, activate=True)

    def test_fs_ops_safety_and_recycle_vs_permanent(self):
        import server.fs_ops as fs_ops
        import server.tools as tools

        allowed_root = Path(self.tmpdir.name)
        audit_path = allowed_root / "audit.log"

        with patch.dict(
            os.environ,
            {
                "FS_ALLOWED_ROOTS": str(allowed_root),
                "DELETE_MODE": "recycle",
                "JESSI_AUDIT_LOG": str(audit_path),
            },
        ):
            # Reject drive roots, protected folders, traversal, and paths outside FS_ALLOWED_ROOTS
            rejected = [
                r"E:\\",
                r"C:\\",
                r"C:\Windows\System32",
                r"C:\Program Files",
                r"C:\Program Files (x86)",
                r"C:\ProgramData",
                str(allowed_root / "System Volume Information"),
                str(allowed_root / "$RECYCLE.BIN"),
                str(Path.home()),
                str(allowed_root / ".." / "escape"),
                r"D:\OutsideAllowed\Folder",
            ]
            for bad_path in rejected:
                with self.subTest(bad_path=bad_path):
                    with self.assertRaises(PermissionError):
                        fs_ops.resolve_safe(bad_path)

            # Create & fuzzy ambiguous matching -> returns needs_choice and deletes nothing
            d1 = fs_ops.create_folder(allowed_root / "JessiTestAlpha")
            d2 = fs_ops.create_folder(allowed_root / "JessiTestBeta")
            ambiguous_plan = [
                {"action": "select", "path": str(allowed_root / "JessiTest")},
                {"action": "delete", "path": str(allowed_root / "JessiTest")},
            ]
            res_amb = tools.fs_plan(ambiguous_plan)
            self.assertIn("needs_choice", res_amb)
            self.assertTrue(d1.exists() and d2.exists())

            # run_tool enforces approved_delete even when FULL_PERMISSION=True
            del_target = fs_ops.create_folder(allowed_root / "OneTarget")
            del_args = {"steps": [{"action": "delete", "path": str(del_target)}]}
            with self.assertRaises(PermissionError):
                tools.run_tool("fs_plan", del_args)
            self.assertTrue(del_target.exists())

            # Default delete uses send2trash (Recycle Bin)
            with patch.object(fs_ops, "send2trash") as mock_trash:
                out = tools.run_tool("fs_plan", del_args, approved_delete=True)
                self.assertIn("mode=recycle", out)
                mock_trash.assert_called_once_with(str(del_target.resolve()))

            # Permanent delete removes directory only when explicitly requested
            perm_target = fs_ops.create_folder(allowed_root / "PermTarget")
            perm_args = {
                "steps": [{"action": "delete", "path": str(perm_target), "mode": "permanent"}]
            }
            tools.run_tool("fs_plan", perm_args, approved_delete=True)
            self.assertFalse(perm_target.exists())
            self.assertTrue(audit_path.is_file())
            self.assertIn("delete:permanent", audit_path.read_text(encoding="utf-8"))

    def test_fs_plan_websocket_live_events_and_approval(self):
        import server.fs_ops as fs_ops
        import server.main as main

        allowed_root = Path(self.tmpdir.name)
        target_dir = allowed_root / "JessiTest"
        target_dir.mkdir(parents=True, exist_ok=True)
        audit_path = allowed_root / "ws_audit.log"

        plan_steps = [
            {"action": "list_dir", "path": str(allowed_root)},
            {"action": "select", "path": str(target_dir)},
            {"action": "delete", "path": str(target_dir), "mode": "recycle"},
            {"action": "verify", "path": str(target_dir)},
        ]
        plan_call = SimpleNamespace(
            id="call_fs_1",
            function=SimpleNamespace(
                name="fs_plan",
                arguments=json.dumps({"steps": plan_steps}),
            ),
        )
        ask_responses = [
            (DummyMessage(tool_calls=[plan_call]), ("u", "k", "m")),
            (DummyMessage(content="Delete cancelled; JessiTest is safe."), ("u", "k", "m")),
            (DummyMessage(tool_calls=[plan_call]), ("u", "k", "m")),
            (DummyMessage(content="JessiTest moved to Recycle Bin and verified gone."), ("u", "k", "m")),
        ]

        def fake_send2trash(path_str):
            import shutil as _shutil

            _shutil.rmtree(path_str)

        client = TestClient(main.app)
        with patch.dict(
            os.environ,
            {
                "FS_ALLOWED_ROOTS": str(allowed_root),
                "LIVE_STEP_DELAY_MS": "0",
                "DELETE_MODE": "recycle",
                "JESSI_AUDIT_LOG": str(audit_path),
            },
        ), patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "recall", return_value=""), patch.object(main, "ask", side_effect=ask_responses), patch.object(
            main, "reveal_in_explorer", return_value=True
        ) as mock_reveal, patch.object(
            main, "_schedule_side_dock"
        ), patch.object(
            fs_ops, "send2trash", side_effect=fake_send2trash
        ) as mock_trash:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                # 1. Deny delete -> stops at permission_request, folder remains untouched
                ws.send_json({"text": "delete JessiTest"})
                seen_types = []
                while True:
                    pkt = ws.receive_json()
                    seen_types.append(pkt["type"])
                    if pkt["type"] == "permission_request":
                        self.assertTrue(pkt["critical"])
                        self.assertIn("Recycle Bin", pkt["reason"])
                        ws.send_json({"approved": False})
                    elif pkt["type"] == "message":
                        self.assertEqual(pkt["text"], "Delete cancelled; JessiTest is safe.")
                        break
                self.assertIn("live_step", seen_types)
                self.assertIn("live_listing", seen_types)
                self.assertIn("live_cursor", seen_types)
                self.assertNotIn("live_deleted", seen_types)
                self.assertTrue(target_dir.exists())
                self.assertEqual(mock_trash.call_count, 0)

                # 2. Approve delete -> emits full live_step / live_listing / live_cursor / live_deleted sequence
                ws.send_json({"text": "delete JessiTest approved"})
                events = []
                while True:
                    pkt = ws.receive_json()
                    events.append(pkt)
                    if pkt["type"] == "permission_request":
                        ws.send_json({"approved": True})
                    elif pkt["type"] == "message":
                        self.assertEqual(
                            pkt["text"],
                            "JessiTest moved to Recycle Bin and verified gone.",
                        )
                        break

                types = [e["type"] for e in events]
                self.assertIn("live_step", types)
                self.assertIn("live_listing", types)
                self.assertIn("live_cursor", types)
                self.assertIn("permission_request", types)
                self.assertIn("live_deleted", types)

                # Verify relative ordering: cursor before permission_request, deleted after permission_request
                self.assertLess(types.index("live_cursor"), types.index("permission_request"))
                self.assertLess(types.index("permission_request"), types.index("live_deleted"))
                deleted_ev = next(e for e in events if e["type"] == "live_deleted")
                self.assertEqual(deleted_ev["mode"], "recycle")
                self.assertFalse(target_dir.exists())
                mock_trash.assert_called_once()
                mock_reveal.assert_called_once()

    def test_ui_control_disabled_and_safety_classifiers(self):
        import server.tools as tools
        import server.ui_control as ui_control

        with patch.dict(os.environ, {"UI_CONTROL": "false"}):
            self.assertEqual(tools.ui_screenshot(), "disabled")
            self.assertEqual(tools.ui_click(x="100", y="100"), "disabled")
            self.assertEqual(tools.ui_type("hello"), "disabled")
            self.assertEqual(tools.ui_hotkey(["ctrl", "l"]), "disabled")
            self.assertEqual(tools.ui_scroll("down", "2"), "disabled")
            self.assertEqual(tools.ui_drag(**{"from": "10,10", "to": "20,20"}), "disabled")
            self.assertEqual(tools.ui_focus("Notepad"), "disabled")
            self.assertEqual(tools.ui_wait("100"), "disabled")

        with patch.dict(os.environ, {"UI_CONTROL": "true"}):
            # Blocked disk commands via ui_type / ui_hotkey are always denied
            self.assertIsNotNone(tools.classify_blocked_action("ui_type", {"text": "format e:"}))
            with self.assertRaises(PermissionError):
                tools.run_tool("ui_type", {"text": "format e:"}, approved_delete=True, approved_risky=True)

            # Delete commands via ui_type require explicit approval
            self.assertIsNotNone(tools.classify_delete_action("ui_type", {"text": "rm -rf C:/temp/a"}))
            with self.assertRaises(PermissionError):
                tools.run_tool("ui_type", {"text": "del /q C:\\temp\\a.txt"})

            # classify_risky_ui_action triggers on Delete / Pay / Send / UAC / Password manager, not normal buttons
            normal_win = {"title": "Cursor", "process": "Cursor.exe"}
            self.assertIsNone(
                tools.classify_risky_ui_action(
                    "ui_click",
                    {"text": "IDE"},
                    element_info={"name": "IDE"},
                    active_window=normal_win,
                )
            )
            self.assertIsNone(
                tools.classify_risky_ui_action(
                    "ui_click",
                    {"text": "Save"},
                    element_info={"name": "Save"},
                    active_window=normal_win,
                )
            )
            for risky_label in ("Delete", "Pay Now", "Send", "Submit", "Uninstall", "Install"):
                with self.subTest(risky_label=risky_label):
                    self.assertIsNotNone(
                        tools.classify_risky_ui_action(
                            "ui_click",
                            {"text": risky_label},
                            element_info={"name": risky_label},
                            active_window=normal_win,
                        )
                    )
            self.assertIsNotNone(
                tools.classify_risky_ui_action(
                    "ui_click",
                    {"text": "Yes"},
                    element_info={"name": "Yes"},
                    active_window={"title": "User Account Control", "process": "consent.exe"},
                )
            )
            self.assertIsNotNone(
                tools.classify_risky_ui_action(
                    "ui_type",
                    {"text": "hello"},
                    active_window={"title": "Bitwarden", "process": "Bitwarden.exe"},
                )
            )

            # Password field refusal (IsPassword=True)
            with patch.object(ui_control, "is_focused_password_field", return_value=True):
                with self.assertRaises(PermissionError):
                    ui_control.type_text("secret123")

    def test_ui_coordinate_mapping_dpi_roundtrip(self):
        import server.ui_control as ui_control

        for dpi_scale in (1.0, 1.25, 1.5):
            cap_w = round(1920 * dpi_scale)
            cap_h = round(1080 * dpi_scale)
            img_w = 1280
            img_h = round(cap_h * (1280 / cap_w))
            mapping = ui_control.ScreenMapping(
                origin_x=0,
                origin_y=0,
                capture_w=cap_w,
                capture_h=cap_h,
                image_w=img_w,
                image_h=img_h,
                dpi_scale=dpi_scale,
            )
            with self.subTest(dpi_scale=dpi_scale):
                for rx, ry in ((120, 80), (cap_w // 2, cap_h // 2), (cap_w - 40, cap_h - 40)):
                    ix, iy = mapping.screen_to_image(rx, ry)
                    back_x, back_y = mapping.image_to_screen(ix, iy)
                    self.assertLessEqual(abs(back_x - rx), 2)
                    self.assertLessEqual(abs(back_y - ry), 2)

                # Logical <-> screenshot round-trip
                lx, ly = 960, 540
                ix_l, iy_l = mapping.screen_to_image(lx, ly, logical=True)
                back_lx, back_ly = mapping.image_to_screen(ix_l, iy_l, logical=True)
                self.assertLessEqual(abs(back_lx - lx), 2)
                self.assertLessEqual(abs(back_ly - ly), 2)

    def test_ui_websocket_events_loop_guard_and_stop(self):
        import server.brain as brain
        import server.main as main
        import server.tools as tools
        import server.ui_control as ui_control

        def make_fake_capture(pointer=None, frame_hash="same-hash"):
            mapping = ui_control.ScreenMapping(0, 0, 1920, 1080, 1280, 720, 1.0)
            img_ptr = None
            if pointer:
                px, py = mapping.screen_to_image(pointer["x"], pointer["y"])
                img_ptr = {"x": px, "y": py}
            return ui_control.CaptureState(
                url="/screenshot?t=12345",
                image_b64="ZmFrZQ==",
                image_w=1280,
                image_h=720,
                marks=[
                    {
                        "id": 1,
                        "name": "IDE",
                        "automation_id": "ide-btn",
                        "control_type": "Button",
                        "is_password": False,
                        "window": "Cursor",
                        "rect": {"left": 1700, "top": 20, "right": 1760, "bottom": 50, "cx": 1730, "cy": 35},
                        "image_rect": mapping.rect_to_image(1700, 20, 1760, 50),
                    }
                ],
                pointer=img_ptr,
                mapping=mapping,
                active_window={"hwnd": 999, "pid": 1, "process": "Cursor.exe", "title": "Cursor"},
                frame_hash=frame_hash,
            )

        self.assertTrue(brain.provider_supports_vision(("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite")))
        self.assertFalse(brain.provider_supports_vision(("https://api.groq.com/openai/v1", "k", "openai/gpt-oss-20b")))

        client = TestClient(main.app)

        # 1. Default DEBUG_UI_PREVIEW=false -> emits light ui_action + activity events, NO ui_frame or /screenshot URL
        shot_call = SimpleNamespace(
            id="call_shot",
            function=SimpleNamespace(name="ui_screenshot", arguments=json.dumps({"window_query": "Cursor"})),
        )
        click_call = SimpleNamespace(
            id="call_click",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"element_id": "1"})),
        )
        seen_vision_messages = []

        def fake_ask_flow(messages, tools_arg=None, provider=None):
            idx = len(seen_vision_messages)
            seen_vision_messages.append(messages)
            if idx == 0:
                return DummyMessage(tool_calls=[shot_call]), ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite")
            if idx == 1:
                return DummyMessage(tool_calls=[click_call]), ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite")
            return DummyMessage(content="Clicked IDE button in Cursor."), ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite")

        with patch.dict(
            os.environ,
            {
                "UI_CONTROL": "true",
                "DEBUG_UI_PREVIEW": "false",
                "UI_PAUSE_ON_USER_MOUSE": "false",
                "UI_ACTION_DELAY_MS": "300",
                "JESSI_AUDIT_LOG": str(Path(self.tmpdir.name) / "ui_audit.log"),
            },
        ), patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "recall", return_value=""), patch.object(main, "ask", side_effect=fake_ask_flow), patch.object(
            ui_control, "screen_capture", side_effect=lambda **kw: make_fake_capture(pointer=kw.get("pointer"), frame_hash=f"h-{len(seen_vision_messages)}")
        ), patch.object(ui_control, "click", return_value=(1730, 35)), patch.object(
            ui_control, "wait", return_value=300
        ), patch.object(ui_control, "get_active_window", return_value={"hwnd": 999, "pid": 1, "process": "Cursor.exe", "title": "Cursor"}):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "Cursor me IDE button pe click karo"})
                events = []
                while True:
                    pkt = ws.receive_json()
                    events.append(pkt)
                    if pkt["type"] == "message":
                        break

                types = [e["type"] for e in events]
                self.assertNotIn("ui_frame", types)
                self.assertNotIn("screenshot", types)
                self.assertFalse(any("/screenshot" in json.dumps(e) for e in events))
                self.assertIn("ui_action", types)
                running_idx = next(i for i, e in enumerate(events) if e["type"] == "ui_action" and e["status"] == "running")
                done_idx = next(i for i, e in enumerate(events) if e["type"] == "ui_action" and e["status"] == "done")
                self.assertLess(running_idx, done_idx)
                self.assertEqual(events[done_idx]["action"], "click")
                self.assertEqual(events[done_idx]["target"], "IDE")
                self.assertNotIn("None", json.dumps(events))
                self.assertFalse(Path("screenshot.png").exists())

        # 2. Loop guard stops after 3 identical actions with unchanged screen hash
        repeat_call = SimpleNamespace(
            id="call_rep",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"x": "100", "y": "200"})),
        )
        loop_responses = [
            (DummyMessage(tool_calls=[repeat_call]), ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"))
            for _ in range(5)
        ]
        with patch.dict(
            os.environ,
            {
                "UI_CONTROL": "true",
                "DEBUG_UI_PREVIEW": "false",
                "UI_PAUSE_ON_USER_MOUSE": "false",
                "UI_ACTION_DELAY_MS": "300",
                "JESSI_AUDIT_LOG": str(Path(self.tmpdir.name) / "ui_audit_loop.log"),
            },
        ), patch.object(
            main, "NEEDS_APPROVAL", set()
        ), patch.object(main, "recall", return_value=""), patch.object(
            main, "ask", side_effect=loop_responses
        ) as mock_loop_ask, patch.object(
            ui_control, "screen_capture", side_effect=lambda **kw: make_fake_capture(pointer=kw.get("pointer"), frame_hash="identical-screen")
        ), patch.object(ui_control, "click", return_value=(100, 200)), patch.object(
            ui_control, "wait", return_value=300
        ), patch.object(ui_control, "get_active_window", return_value={"hwnd": 999, "pid": 1, "process": "Cursor.exe", "title": "Cursor"}):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "click same spot"})
                final_msg = None
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "message":
                        final_msg = pkt
                        break
                self.assertIn("repeated 3 times", final_msg["text"])
                self.assertEqual(mock_loop_ask.call_count, 3)

        # 3. Stop message cancels a running UI task
        wait_call = SimpleNamespace(
            id="call_wait",
            function=SimpleNamespace(name="ui_wait", arguments=json.dumps({"ms": "5000"})),
        )

        def interruptible_wait(ms, stop_event=None):
            for _ in range(100):
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("Stopped by user.")
                import time as _t
                _t.sleep(0.02)
            return int(ms)

        with patch.dict(
            os.environ,
            {
                "UI_CONTROL": "true",
                "DEBUG_UI_PREVIEW": "false",
                "JESSI_AUDIT_LOG": str(Path(self.tmpdir.name) / "ui_audit_stop.log"),
            },
        ), patch.object(
            main, "NEEDS_APPROVAL", set()
        ), patch.object(main, "recall", return_value=""), patch.object(
            main, "ask", return_value=(DummyMessage(tool_calls=[wait_call]), ("u", "k", "m"))
        ), patch.object(ui_control, "wait", side_effect=interruptible_wait), patch.object(
            ui_control, "get_active_window", return_value={"hwnd": 999, "pid": 1, "process": "Notepad.exe", "title": "Notepad"}
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "wait 5 seconds"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "ui_action" and pkt["status"] == "running":
                        ws.send_json({"type": "stop"})
                    elif pkt["type"] == "message":
                        self.assertEqual(pkt["text"], "Stopped by user.")
                        break

    def test_ui_mouse_guard_labels_permission_payload_and_prompt(self):
        import server.brain as brain
        import server.main as main
        import server.ui_control as ui_control

        # 1. System prompt contains GUI -> ui_* / non-GUI -> command rule
        self.assertIn("GUI vs NON-GUI TOOL RULE", brain.SYSTEM)
        self.assertIn("ui_*", brain.SYSTEM)
        self.assertIn("fs_plan", brain.SYSTEM)
        self.assertIn("UNTRUSTED DATA", brain.SYSTEM)

        # 2. Step title / label never contains "None"
        self.assertNotIn("None", main._describe_activity("ui_click", {"x": "940", "y": "30", "element_id": None}))
        cap_unnamed = ui_control.CaptureState(
            marks=[
                {
                    "id": 2,
                    "name": "",
                    "control_type": "Button",
                    "window": "Cursor",
                    "rect": {"left": 10, "top": 10, "right": 30, "bottom": 30, "cx": 20, "cy": 20},
                    "image_rect": {"left": 10, "top": 10, "right": 30, "bottom": 30, "cx": 20, "cy": 20},
                }
            ]
        )
        ui_control.set_last_capture(cap_unnamed)
        title_unnamed = main._describe_activity("ui_click", {"element_id": "2"})
        self.assertNotIn("None", title_unnamed)
        self.assertIn("Button #2", title_unnamed)

        # 3. Mouse-moved guard at DPI scales 1.0, 1.25, 1.5 and UI_PAUSE_ON_USER_MOUSE flag
        with patch.dict(os.environ, {"UI_PAUSE_ON_USER_MOUSE": "false"}):
            self.assertFalse(
                ui_control.check_manual_mouse_move(
                    expected_pos=(500, 500), actual_pos=(900, 900), dpi_scale=1.0
                )
            )

        with patch.dict(os.environ, {"UI_PAUSE_ON_USER_MOUSE": "true"}):
            for scale in (1.0, 1.25, 1.5):
                with self.subTest(dpi_scale=scale):
                    # Exact or within tolerance -> no false positive
                    self.assertFalse(
                        ui_control.check_manual_mouse_move(
                            expected_pos=(1000, 500),
                            actual_pos=(1000 + round(20 * scale), 500),
                            dpi_scale=scale,
                            tolerance=35,
                        )
                    )
                    # Moved far beyond tolerance -> triggers pause
                    self.assertTrue(
                        ui_control.check_manual_mouse_move(
                            expected_pos=(1000, 500),
                            actual_pos=(1200, 500),
                            dpi_scale=scale,
                            tolerance=35,
                        )
                    )

        # WebSocket: when UI_PAUSE_ON_USER_MOUSE=true and mouse moved, pauses WITHOUT permission_request
        client = TestClient(main.app)
        c1 = SimpleNamespace(
            id="c1",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"x": "100", "y": "200"})),
        )
        c2 = SimpleNamespace(
            id="c2",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"x": "150", "y": "250"})),
        )
        fake_cap = ui_control.CaptureState(
            mapping=ui_control.ScreenMapping(0, 0, 1920, 1080, 1280, 720, 1.0),
            active_window={"hwnd": 1, "pid": 1, "process": "Notepad.exe", "title": "Notepad"},
            frame_hash="h1",
        )
        pause_asks = [
            (DummyMessage(tool_calls=[c1]), ("u", "k", "m")),
            (DummyMessage(tool_calls=[c2]), ("u", "k", "m")),
        ]
        mouse_checks = [True]  # checked on 2nd action (ui_action_count > 0)
        with patch.dict(
            os.environ,
            {
                "UI_CONTROL": "true",
                "DEBUG_UI_PREVIEW": "false",
                "UI_PAUSE_ON_USER_MOUSE": "true",
                "UI_ACTION_DELAY_MS": "300",
                "JESSI_AUDIT_LOG": str(Path(self.tmpdir.name) / "ui_audit_mouse.log"),
            },
        ), patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "recall", return_value=""), patch.object(main, "ask", side_effect=pause_asks), patch.object(
            ui_control, "screen_capture", return_value=fake_cap
        ), patch.object(ui_control, "click", return_value=(100, 200)), patch.object(
            ui_control, "wait", return_value=300
        ), patch.object(
            ui_control, "check_manual_mouse_move", side_effect=mouse_checks
        ), patch.object(
            ui_control, "get_active_window", return_value={"hwnd": 1, "pid": 1, "process": "Notepad.exe", "title": "Notepad"}
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "click twice"})
                events = []
                while True:
                    pkt = ws.receive_json()
                    events.append(pkt)
                    if pkt["type"] == "message":
                        break
                self.assertNotIn("permission_request", [e["type"] for e in events])
                self.assertIn("mouse hilaya", events[-1]["text"].lower())

        # 4. PermissionBox payload for risky ui_click has NO "File" type / is_dir
        risky_call = SimpleNamespace(
            id="c_risky",
            function=SimpleNamespace(
                name="ui_click",
                arguments=json.dumps({"text": "Delete", "window_query": "Settings"}),
            ),
        )
        with patch.dict(
            os.environ,
            {
                "UI_CONTROL": "true",
                "DEBUG_UI_PREVIEW": "false",
                "UI_REQUIRE_APPROVAL_FOR_RISKY": "true",
                "JESSI_AUDIT_LOG": str(Path(self.tmpdir.name) / "ui_audit_risky.log"),
            },
        ), patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "recall", return_value=""), patch.object(
            main,
            "ask",
            side_effect=[
                (DummyMessage(tool_calls=[risky_call]), ("u", "k", "m")),
                (DummyMessage(content="Cancelled risky delete click."), ("u", "k", "m")),
            ],
        ), patch.object(
            main,
            "resolve_ui_click_target",
            return_value=(500, 500, "Delete", {"name": "Delete", "control_type": "Button", "window": "Settings"}, None),
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "click Delete in Settings"})
                req_pkt = None
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        req_pkt = pkt
                        ws.send_json({"approved": False})
                    elif pkt["type"] == "message":
                        break
                self.assertIsNotNone(req_pkt)
                self.assertTrue(req_pkt["critical"])
                self.assertEqual(req_pkt["tool"], "ui_click")
                self.assertNotIn("is_dir", req_pkt["input"])
                self.assertNotIn("File", json.dumps(req_pkt["input"]))
                self.assertEqual(req_pkt["input"]["action"], "click")
                self.assertEqual(req_pkt["input"]["target"], "Delete")
                self.assertEqual(req_pkt["input"]["window"], "Settings")

    def test_overlay_config_endpoints_and_exclusions(self):
        import overlay.config as ov_cfg
        import overlay.win32_helpers as ov_win
        import server.main as main
        import server.tools as tools
        import server.ui_control as ui_control

        # 1. Config & state persistence
        with patch.dict(
            os.environ,
            {
                "OVERLAY": "true",
                "OVERLAY_DOCK_MODE": "resize",
                "OVERLAY_HIDE_IN_FULLSCREEN": "true",
                "OVERLAY_AUTO_OPEN_ON_APPROVAL": "false",
                "OVERLAY_AUTOHIDE_ON_BLUR": "false",
                "OVERLAY_HOTKEY": "ctrl+alt+j",
                "OVERLAY_PANEL_WIDTH": "360",
            },
        ):
            cfg = ov_cfg.OverlayConfig.from_env()
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.dock_mode, "resize")
            self.assertFalse(cfg.auto_open_on_approval)
            self.assertFalse(cfg.autohide_on_blur)
            self.assertEqual(cfg.panel_width, 360)

        state_file = Path(self.tmpdir.name) / "jessi_overlay.json"
        ov_cfg.save_overlay_state({"monitor_device": "DISPLAY2", "y_ratio": 0.25, "icon_hidden": False}, state_file)
        loaded = ov_cfg.load_overlay_state(state_file)
        self.assertEqual(loaded["monitor_device"], "DISPLAY2")
        self.assertEqual(loaded["y_ratio"], 0.25)

        # 2. Monitor docking geometry & hotkey parser
        mods, vk = ov_win.parse_hotkey("ctrl+alt+j")
        self.assertEqual(vk, ord("J"))
        self.assertTrue(mods & ov_win.MOD_CONTROL)
        self.assertTrue(mods & ov_win.MOD_ALT)

        mon1 = {"index": 0, "device": "DISPLAY1", "primary": True, "work": (0, 0, 1920, 1040), "full": (0, 0, 1920, 1080), "dpi_scale": 1.0}
        mon2 = {"index": 1, "device": "DISPLAY2", "primary": False, "work": (1920, 0, 3840, 1040), "full": (1920, 0, 3840, 1080), "dpi_scale": 1.0}
        picked = ov_win.select_monitor([mon1, mon2], "DISPLAY2")
        self.assertEqual(picked["device"], "DISPLAY2")
        lx, ly, lw, lh = ov_win.compute_launcher_rect(picked, size=52, y_ratio=0.5)
        self.assertEqual((lw, lh), (52, 52))
        self.assertEqual(lx, 3840 - 52 - 8)
        px, py, pw, ph = ov_win.compute_panel_rect(picked, panel_width=360)
        self.assertEqual((px, py, pw, ph), (3840 - 360, 0, 360, 1040))

        # 3. Launcher & Side exclusions in ui_control and tools
        self.assertTrue(ui_control._is_jessi_window(1, "python.exe", "Jessi Launcher"))
        self.assertTrue(ui_control._is_jessi_window(2, "python.exe", "Jessi Side"))
        with patch.object(
            tools,
            "_enum_windows",
            return_value=[
                (11, 2, "pythonw.exe", "Jessi Launcher"),
                (12, 2, "pythonw.exe", "Jessi Side"),
            ],
        ):
            self.assertIn("No separate open window", tools.focus_and_type("Jessi", "hi"))

        # 4. Overlay HTTP/WebSocket endpoints & launcher status role
        client = TestClient(main.app)
        with patch.dict(os.environ, {"OVERLAY": "true"}):
            st = client.get("/overlay/status")
            self.assertEqual(st.status_code, 200)
            self.assertEqual(st.json(), {"enabled": True, "connected": False})

            with client.websocket_connect("/overlay/ws", headers={"origin": "http://localhost:8000"}) as ows:
                st2 = client.get("/overlay/status")
                self.assertEqual(st2.json(), {"enabled": True, "connected": True})

                res_open = client.post("/overlay/open", json={"app_query": "notepad", "activate": True})
                self.assertEqual(res_open.status_code, 200)
                self.assertTrue(res_open.json()["ok"])
                self.assertEqual(ows.receive_json(), {"cmd": "open", "activate": True, "app_query": "notepad"})

                res_toggle = client.post("/overlay/toggle")
                self.assertTrue(res_toggle.json()["ok"])
                self.assertEqual(ows.receive_json(), {"cmd": "toggle"})

                res_close = client.post("/overlay/close")
                self.assertTrue(res_close.json()["ok"])
                self.assertEqual(ows.receive_json(), {"cmd": "close"})

                res_side = client.post("/side-mode", json={"app_query": "cursor"})
                self.assertEqual(res_side.status_code, 200)
                self.assertTrue(res_side.json()["overlay"])
                self.assertEqual(ows.receive_json(), {"cmd": "open", "activate": True, "app_query": "cursor"})

            # Launcher role receives live overlay_status updates during a chat turn
            with client.websocket_connect("/ws?role=launcher", headers={"origin": "http://localhost:8000"}) as lws, patch.object(
                main, "recall", return_value=""
            ), patch.object(main, "ask", return_value=(DummyMessage(content="Hi!"), ("u", "k", "m"))):
                init_ev = lws.receive_json()
                self.assertEqual(init_ev, {"type": "overlay_status", "status": "idle"})
                with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as cws:
                    cws.send_json({"text": "hello"})
                    self.assertEqual(cws.receive_json(), {"type": "message", "text": "Hi!"})
                self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "working"})
                self.assertEqual(lws.receive_json(), {"type": "overlay_status", "status": "idle"})

    def test_open_app_verification_and_action_retry_guard(self):
        import server.main as main
        import server.tools as tools
        import server.ui_control as ui_control

        self.assertTrue(main._looks_like_action_command("cursor open karo"))
        self.assertFalse(main._looks_like_action_command("hello"))
        self.assertFalse(main._looks_like_action_command("how to open cursor?"))

        # 1. Existing open Cursor window (even titled "Grok Build") is focused and verified
        fake_cap = ui_control.CaptureState(
            active_window={"hwnd": 888, "pid": 42, "process": "Cursor.exe", "title": "Grok Build"},
            frame_hash="cursor-open",
        )
        with patch.object(
            tools, "_enum_windows", return_value=[(888, 42, "Cursor.exe", "Grok Build")]
        ), patch.object(ui_control, "_focus_hwnd") as mock_focus, patch.object(
            ui_control, "screen_capture", return_value=fake_cap
        ), patch.object(tools.time, "sleep"):
            res = tools.open_app("cursor")
            self.assertIn("Focused existing 'Grok Build'", res)
            mock_focus.assert_called_once_with(888)

        # 2. If no window ever appears, open_app reports FAILED instead of falsely saying Launched
        ticks = iter([0.0, 0.1, 6.0, 6.1, 11.0])
        with patch.object(tools, "_enum_windows", return_value=[]), patch.object(
            tools, "_resolve_app_target", return_value="nonexistent_app_xyz"
        ), patch.object(tools.time, "time", side_effect=lambda: next(ticks, 99.0)), patch.object(
            tools.time, "sleep"
        ), patch.object(ui_control, "hotkey"), patch.object(ui_control, "wait"), patch.object(
            ui_control, "type_text"
        ), patch.object(ui_control, "screen_capture", return_value=fake_cap):
            res_fail = tools.open_app("nonexistent_app_xyz")
            self.assertIn("FAILED:", res_fail)

        # 3. Action retry guard prevents LLM from skipping tool call on "cursor open karo"
        open_call = SimpleNamespace(
            id="call_open",
            function=SimpleNamespace(name="open_app", arguments=json.dumps({"name_or_path": "cursor"})),
        )
        ask_seq = [
            (DummyMessage(content="Gautam, maine Cursor open kar diya hai!"), ("u", "k", "m")),
            (DummyMessage(tool_calls=[open_call]), ("u", "k", "m")),
            (DummyMessage(content="Cursor open ho gaya hai."), ("u", "k", "m")),
        ]
        client = TestClient(main.app)
        with patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "AUTO_SIDE_DOCK", True), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "ask", side_effect=ask_seq) as mock_ask, patch.object(
            tools, "open_app", return_value="Launched and verified 'Cursor' (Cursor.exe) on screen."
        ), patch.dict(tools.FUNCS, {"open_app": lambda **kw: tools.open_app(**kw)}), patch.object(
            main, "_schedule_side_dock"
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "cursor open karo"})
                events = []
                while True:
                    pkt = ws.receive_json()
                    events.append(pkt)
                    if pkt["type"] == "message":
                        break
                self.assertEqual(mock_ask.call_count, 3)
                self.assertTrue(any(e["type"] == "activity" and e["tool"] == "open_app" and e["status"] == "done" for e in events))
                self.assertEqual(events[-1]["text"], "Cursor open ho gaya hai.")

    def test_zorder_jessi_masking_and_coordinate_bounds(self):
        import server.tools as tools
        import server.ui_control as ui_control

        # 1. Background Jessi AI browser window behind Cursor must NOT mask the screen,
        #    while topmost Jessi Side DOES mask its panel area.
        fake_windows = [
            (101, 10, "pythonw.exe", "Jessi Side"),
            (102, 20, "Cursor.exe", "Grok Build"),
            (103, 30, "msedge.exe", "Jessi AI - Personal - Microsoft Edge"),
        ]
        rects_map = {
            101: (1560, 0, 1920, 1040),
            102: (0, 0, 1920, 1040),
            103: (0, 0, 1920, 1080),
        }
        with patch.object(ui_control, "_enum_windows", return_value=fake_windows), patch.object(
            ui_control, "_is_minimized", return_value=False
        ), patch.object(ui_control, "_is_topmost", side_effect=lambda h: h == 101), patch.object(
            ui_control, "_get_window_rect", side_effect=lambda h: rects_map.get(h)
        ):
            masked = ui_control._get_jessi_window_rects()
            self.assertEqual(len(masked), 1)
            self.assertEqual(masked[0][4], "Jessi Side")

        # 2. Out-of-bounds coordinates like (1378342, 300) are rejected cleanly
        cap = ui_control.CaptureState(
            image_w=1280,
            image_h=720,
            mapping=ui_control.ScreenMapping(0, 0, 1920, 1080, 1280, 720, 1.0),
        )
        ui_control.set_last_capture(cap)
        sx, sy, _lbl, _el, err = tools.resolve_ui_click_target({"x": "1378342", "y": "300"})
        self.assertIsNone(sx)
        self.assertIsNone(sy)
        self.assertIn("outside captured image bounds", err)

        sx_ok, sy_ok, _lbl_ok, _el_ok, err_ok = tools.resolve_ui_click_target({"x": "640", "y": "360"})
        self.assertIsNone(err_ok)
        self.assertEqual((sx_ok, sy_ok), (960, 540))

    def test_multi_client_chat_sync_and_cross_approval(self):
        import server.main as main

        client = TestClient(main.app)
        tool_call = SimpleNamespace(
            id="call_sync_1",
            function=SimpleNamespace(
                name="run_python",
                arguments=json.dumps({"code": "print('synced')"}),
            ),
        )
        ask_responses = [
            (DummyMessage(tool_calls=[tool_call]), ("u", "k", "m")),
            (DummyMessage(content="Synced result: ok"), ("u", "k", "m")),
        ]

        with patch.object(main, "NEEDS_APPROVAL", {"run_python"}), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "save_message"), patch.object(
            main, "history", return_value=[]
        ), patch.object(
            main, "ask", side_effect=ask_responses
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws1, client.websocket_connect(
                "/ws", headers={"origin": "http://localhost:8000"}
            ) as ws2:
                ws1.send_json({"text": "run synced python"})

                # Second client immediately sees the user's message, step, and running activity
                self.assertEqual(ws2.receive_json(), {"type": "user_message", "text": "run synced python"})
                step1_ws1 = ws1.receive_json()
                step1_ws2 = ws2.receive_json()
                self.assertEqual(step1_ws1["type"], "step")
                self.assertEqual(step1_ws1, step1_ws2)
                act1_ws1 = ws1.receive_json()
                act1_ws2 = ws2.receive_json()
                self.assertEqual(act1_ws1["type"], "activity")
                self.assertEqual(act1_ws1, act1_ws2)

                # Both clients receive the permission request
                req_ws1 = ws1.receive_json()
                req_ws2 = ws2.receive_json()
                self.assertEqual(req_ws1["type"], "permission_request")
                self.assertEqual(req_ws1, req_ws2)

                # Second client approves -> first client receives permission_resolved
                ws2.send_json({"approved": True})
                self.assertEqual(ws1.receive_json(), {"type": "permission_resolved"})

                # Both clients receive step completion, activity completion, and final assistant message
                step2_ws1 = ws1.receive_json()
                step2_ws2 = ws2.receive_json()
                self.assertEqual(step2_ws1["type"], "step")
                self.assertEqual(step2_ws1["status"], "done")
                self.assertEqual(step2_ws1, step2_ws2)
                act2_ws1 = ws1.receive_json()
                act2_ws2 = ws2.receive_json()
                self.assertEqual(act2_ws1["status"], "done")
                self.assertEqual(act2_ws1, act2_ws2)

                msg_ws1 = ws1.receive_json()
                msg_ws2 = ws2.receive_json()
                self.assertEqual(msg_ws1, {"type": "message", "text": "Synced result: ok"})
                self.assertEqual(msg_ws1, msg_ws2)

    def test_ui_first_tools_and_step_events(self):
        import server.brain as brain
        import server.main as main
        import server.tools as tools

        # 1. System prompt enforces UI-first rules & agent loop
        self.assertIn("SPEED RULES", brain.SYSTEM)
        self.assertIn("Always try `ui_*` tools first", brain.SYSTEM)
        self.assertIn("`run_shell`", brain.SYSTEM)
        self.assertIn("No narration.", brain.SYSTEM)
        self.assertIn("verify", brain.SYSTEM.lower())

        # 2. pywinauto + pyautogui tools return short strings and move cursor smoothly
        fake_rect = SimpleNamespace(left=100, top=200, right=220, bottom=260)
        fake_ctrl = SimpleNamespace(
            window_text=lambda: "Save",
            rectangle=lambda: fake_rect,
            element_info=SimpleNamespace(control_type="Button", automation_id="btnSave", is_password=False),
            is_enabled=lambda: True,
            children=lambda: [],
        )
        fake_win = SimpleNamespace(
            is_visible=lambda: True,
            window_text=lambda: "Untitled - Notepad",
            get_show_state=lambda: 1,
            restore=MagicMock(),
            set_focus=MagicMock(),
            process_id=lambda: os.getpid(),
            element_info=SimpleNamespace(control_type="Window", automation_id="notepad", is_password=False),
            is_enabled=lambda: True,
            children=lambda: [fake_ctrl],
            descendants=lambda: [fake_ctrl],
        )
        fake_desktop = MagicMock()
        fake_desktop.windows.return_value = [fake_win]
        enum_seq = [
            [],
            [(777, 123, "Notepad.exe", "Untitled - Notepad")],
        ]

        with patch.object(tools, "PywinautoDesktop", return_value=fake_desktop), patch.object(
            tools, "_enum_windows", side_effect=enum_seq
        ), patch.object(tools, "_is_pid_elevated", return_value=False), patch.object(
            tools, "pyautogui"
        ) as mock_gui, patch.object(tools.time, "sleep"), patch.object(
            tools.ui_control, "is_point_on_jessi_window", return_value=False
        ), patch.object(
            tools.ui_control, "is_focused_password_field", return_value=False
        ), patch.object(
            tools.ui_control, "get_active_window", return_value={"hwnd": 777, "pid": os.getpid(), "process": "Notepad.exe", "title": "Untitled - Notepad"}
        ):
            mock_gui.press = MagicMock()
            mock_gui.write = MagicMock()
            mock_gui.moveTo = MagicMock()
            mock_gui.click = MagicMock()
            mock_gui.doubleClick = MagicMock()
            mock_gui.hotkey = MagicMock()

            res_open = tools.ui_open_app("Notepad")
            self.assertIn("Notepad", res_open)
            mock_gui.press.assert_any_call("win")
            mock_gui.write.assert_any_call("Notepad", interval=0.04)
            mock_gui.press.assert_any_call("enter")

            res_focus = tools.ui_focus_window("Notepad")
            self.assertIn("Focused 'Untitled - Notepad'", res_focus)
            fake_win.set_focus.assert_called()

            res_click = tools.ui_click(name="Save", window="Notepad", double=False)
            self.assertEqual(res_click, "Clicked 'Save' at (160, 230).")
            mock_gui.moveTo.assert_called_once_with(160, 230, duration=0.5)
            mock_gui.click.assert_called_once_with(160, 230, button="left")

            res_type = tools.ui_type("hello")
            self.assertEqual(res_type, "Typed 'hello'.")
            mock_gui.write.assert_any_call("hello", interval=0.04)

            res_hk = tools.ui_hotkey("ctrl", "s")
            self.assertEqual(res_hk, "Pressed ctrl+s.")
            mock_gui.hotkey.assert_called_once_with("ctrl", "s")

            res_press = tools.ui_press("tab")
            self.assertEqual(res_press, "Pressed 'tab'.")
            mock_gui.press.assert_any_call("tab")

            # Observe tools: ui_get_tree & ui_find
            tree_out = tools.ui_get_tree(window="Notepad", max_depth=4)
            self.assertIn("Button", tree_out)
            self.assertIn("Save", tree_out)
            find_out = tools.ui_find(name="Save", window="Notepad")
            self.assertIn("btnSave", find_out)

            # Non-ASCII ui_type uses clipboard paste and restores previous clipboard
            with patch.object(tools, "_get_clipboard", return_value="old_clip"), patch.object(
                tools, "_set_clipboard"
            ) as mock_set_clip:
                res_hi = tools.ui_type("नमस्ते")
                self.assertIn("Typed", res_hi)
                self.assertEqual(mock_set_clip.call_args_list[0][0][0], "नमस्ते")
                self.assertEqual(mock_set_clip.call_args_list[-1][0][0], "old_clip")

            # Alias matching: ui_focus_window("cmd") matches "Command Prompt" and ui_type presses enter
            cmd_win = SimpleNamespace(
                is_visible=lambda: True,
                window_text=lambda: "Command Prompt",
                get_show_state=lambda: 1,
                restore=MagicMock(),
                set_focus=MagicMock(),
                process_id=lambda: os.getpid(),
            )
            fake_desktop.windows.return_value = [cmd_win]
            with patch.object(
                tools.ui_control,
                "get_active_window",
                return_value={"hwnd": 888, "pid": os.getpid(), "process": "cmd.exe", "title": "Command Prompt"},
            ):
                self.assertIn("Focused 'Command Prompt'", tools.ui_focus_window("cmd"))
            cmd_win.set_focus.assert_called()
            self.assertEqual(
                tools.ui_type("echo Hello from CMD", press_enter="true"),
                "Typed 'echo Hello from CMD'.",
            )
            mock_gui.write.assert_any_call("echo Hello from CMD", interval=0.04)
            mock_gui.press.assert_any_call("enter")

        # Password field protection & irreversible action safety
        with patch.object(tools.ui_control, "is_focused_password_field", return_value=True):
            self.assertIn("password or login field", tools.ui_type("secret123").lower())
        self.assertIsNotNone(tools.classify_risky_ui_action("ui_click", {"target": "Send"}))
        self.assertIsNotNone(tools.classify_risky_ui_action("ui_click", {"name": "Don't Save"}))
        self.assertIsNotNone(
            tools.classify_risky_ui_action(
                "ui_hotkey", {"keys": ["alt", "f4"]}, active_window={"title": "*Untitled - Notepad", "process": "Notepad.exe"}
            )
        )

        # ui_wait_for cancellation on stop_event
        import threading
        stop_ev = threading.Event()
        stop_ev.set()
        with self.assertRaises(InterruptedError):
            tools.ui_wait_for("Some Missing Window", timeout=5, _stop_event=stop_ev)

        self.assertIn("EXISTING CMD / TERMINAL / WINDOW RULE", brain.SYSTEM)

        # 3. WebSocket emits running/done/error step events around tool calls
        client = TestClient(main.app)
        open_call = SimpleNamespace(
            id="c_open",
            function=SimpleNamespace(name="ui_open_app", arguments=json.dumps({"name": "Notepad"})),
        )
        type_call = SimpleNamespace(
            id="c_type",
            function=SimpleNamespace(name="ui_type", arguments=json.dumps({"text": "hello"})),
        )
        err_call = SimpleNamespace(
            id="c_err",
            function=SimpleNamespace(name="ui_focus_window", arguments=json.dumps({"title_part": "Missing"})),
        )
        asks = [
            (DummyMessage(tool_calls=[open_call]), ("u", "k", "m")),
            (DummyMessage(tool_calls=[type_call]), ("u", "k", "m")),
            (DummyMessage(tool_calls=[err_call]), ("u", "k", "m")),
            (DummyMessage(content="Opened Notepad and typed hello."), ("u", "k", "m")),
        ]
        with patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "AUTO_SIDE_DOCK", True), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "save_message"), patch.object(
            main, "history", return_value=[]
        ), patch.object(main, "ask", side_effect=asks), patch.object(
            tools, "ui_open_app", return_value="Opened 'Notepad' via Start menu."
        ), patch.object(
            tools, "ui_type", return_value="Typed 'hello'."
        ), patch.object(
            tools, "ui_focus_window", return_value="No open window matching 'Missing'."
        ), patch.dict(
            tools.FUNCS,
            {
                "ui_open_app": lambda **kw: tools.ui_open_app(**kw),
                "ui_type": lambda **kw: tools.ui_type(**kw),
                "ui_focus_window": lambda **kw: tools.ui_focus_window(**kw),
            },
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "Open Notepad and type hello"})
                steps = []
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "step":
                        steps.append(pkt)
                    elif pkt["type"] == "message":
                        break

                self.assertEqual(
                    steps,
                    [
                        {"type": "step", "tool": "ui_open_app", "args": {"name": "Notepad"}, "status": "running"},
                        {"type": "step", "tool": "ui_open_app", "status": "done", "result": "Opened 'Notepad' via Start menu."},
                        {"type": "step", "tool": "ui_type", "args": {"text": "hello"}, "status": "running"},
                        {"type": "step", "tool": "ui_type", "status": "done", "result": "Typed 'hello'."},
                        {"type": "step", "tool": "ui_focus_window", "args": {"title_part": "Missing"}, "status": "running"},
                        {"type": "step", "tool": "ui_focus_window", "status": "error", "result": "No open window matching 'Missing'."},
                    ],
                )

    def test_reasoning_context_tool_integration_and_resilience(self):
        import asyncio
        import server.brain as brain
        import server.memory as memory
        import server.tools as tools

        # 1. Context management: clean_history drops orphaned user messages and respects budget,
        # plus session_notes and recall_context deduplication
        memory.save_message("user", "old finished ask")
        memory.save_message("assistant", "old finished reply")
        memory.save_message("user", "stale orphaned ask that crashed")
        cleaned = memory.clean_history(limit=10, max_chars=8000)
        self.assertEqual(
            cleaned,
            [
                {"role": "user", "content": "old finished ask"},
                {"role": "assistant", "content": "old finished reply"},
            ],
        )
        memory.save_session_note("preferred_browser", "Chrome")
        notes = memory.get_session_notes()
        self.assertEqual(notes[0]["key"], "preferred_browser")
        self.assertEqual(notes[0]["value"], "Chrome")
        with patch.object(memory, "recall", return_value="- Prefer Chrome\n- Prefer Chrome\n- Use D: drive"):
            rc = memory.recall_context("browser", max_chars=200)
            self.assertEqual(rc, "- Prefer Chrome\n- Use D: drive")

        # 2. Loop message compaction preserves recent tools and compacts older huge outputs
        huge = "X" * 20000
        loop_msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "goal"},
            {"role": "tool", "tool_call_id": "t1", "content": "line1\n" + huge},
            {"role": "tool", "tool_call_id": "t2", "content": "fresh recent output"},
        ]
        compacted = brain.compact_loop_messages(loop_msgs, max_chars=2000, keep_recent_tool_msgs=1)
        self.assertIn("Compacted earlier tool output", compacted[2]["content"])
        self.assertEqual(compacted[3]["content"], "fresh recent output")

        # 3. Robust tool integrations: parse_tool_args, alias coercion, unknown tool, file/shell errors
        self.assertEqual(tools.parse_tool_args('```json\n{"a": 1}\n```'), {"a": 1})
        with self.assertRaises(ValueError):
            tools.parse_tool_args("{bad json")
        self.assertIn("Unknown tool", tools.run_tool("no_such_tool", {}))
        self.assertIn("File not found", tools.read_file("Z:/definitely_missing_file_xyz.txt"))
        with patch.object(tools.subprocess, "run", side_effect=tools.subprocess.TimeoutExpired("echo", 30)):
            self.assertIn("timed out", tools.run_shell("echo hi"))

        with patch.object(tools, "read_file", return_value="ok-content") as mock_rf, patch.dict(
            tools.FUNCS, {"read_file": lambda path: mock_rf(path)}
        ):
            out = tools.run_tool("read_file", {"path": "demo.txt", "hallucinated_arg": 123})
            self.assertEqual(out, "ok-content")

        with patch.object(tools, "ui_focus_window", return_value="Focused 'Notepad'") as mock_fw, patch.dict(
            tools.FUNCS, {"ui_focus_window": lambda title_part, **kw: mock_fw(title_part)}
        ):
            self.assertEqual(tools.run_tool("ui_focus_window", {"title": "Notepad"}), "Focused 'Notepad'")
            mock_fw.assert_called_once_with("Notepad")

        # 4. Advanced reasoning loop reflection on repeated failed calls
        fail_call_1 = SimpleNamespace(
            id="c1",
            function=SimpleNamespace(name="ui_focus_window", arguments=json.dumps({"title_part": "Missing"})),
        )
        fail_call_2 = SimpleNamespace(
            id="c2",
            function=SimpleNamespace(name="ui_focus_window", arguments=json.dumps({"title_part": "Missing"})),
        )
        seen_prompts = []

        def fake_ask(msgs, _tools, prov):
            seen_prompts.append(list(msgs))
            idx = len(seen_prompts)
            if idx <= 2:
                return DummyMessage(tool_calls=[fail_call_1 if idx == 1 else fail_call_2]), ("u", "k", "m")
            return DummyMessage(content="Missing window not found; stopped honestly."), ("u", "k", "m")

        async def fake_exec(_call, _prov):
            return "Window 'Missing' not found.", False, None, []

        reply, _ = asyncio.run(
            brain.run_agent_loop(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "open missing"}],
                tools=[],
                user_text="open missing",
                execute_call=fake_exec,
                ask_fn=fake_ask,
                step_limit=10,
            )
        )
        self.assertIn("not found", reply.lower())
        self.assertTrue(any("REFLECTION:" in str(m.get("content", "")) for m in seen_prompts[-1]))

        # 5. Error handling: ask() retries transient 429 and fails over from pinned broken provider
        p1 = ("https://p1.example/v1", "k1", "m1")
        p2 = ("https://p2.example/v1", "k2", "m2")
        created_models = []

        class FakeClient:
            def __init__(self, base_url, api_key, **_kw):
                self.base_url = base_url
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, model, messages, **_kw):
                created_models.append(model)
                if model == "m1":
                    raise RuntimeError("429 Too Many Requests")
                return SimpleNamespace(choices=[SimpleNamespace(message=DummyMessage(content="ok-from-p2"))])

        brain._PROVIDER_COOLDOWNS.clear()
        with patch.object(brain, "PROVIDERS", [p1, p2]), patch.object(brain, "OpenAI", FakeClient), patch.object(
            brain, "_sleep_respecting_stop", return_value=False
        ):
            msg, used_prov = brain.ask([{"role": "user", "content": "hi"}], provider=p1)
            self.assertEqual(msg.content, "ok-from-p2")
            self.assertEqual(used_prov, p2)
            self.assertGreaterEqual(created_models.count("m1"), 2)

    def test_fs_plan_verify_root_and_no_duplicate_shell_delete(self):
        import shutil as _shutil
        import server.fs_ops as fs_ops
        import server.main as main
        import server.tools as tools

        allowed_root = Path(self.tmpdir.name)
        gautam_dir = allowed_root / "gautam"
        gautam_dir.mkdir()
        audit_path = allowed_root / "audit.jsonl"

        plan_steps = [
            {"action": "open_drive", "path": str(allowed_root)},
            {"action": "select", "path": str(gautam_dir)},
            {"action": "delete", "path": str(gautam_dir), "mode": "recycle"},
            {"action": "verify", "path": str(allowed_root)},
        ]
        # Test execute_fs_step verify on root directly too
        with patch.dict(os.environ, {"FS_ALLOWED_ROOTS": str(allowed_root)}):
            with patch.object(Path, "anchor", property(lambda s: str(allowed_root))):
                verify_res = tools.execute_fs_step({"action": "verify", "path": str(allowed_root)}, {})
                self.assertEqual(verify_res["status"], "done")
                self.assertIn("Verified", verify_res["message"])

        plan_call = SimpleNamespace(
            id="call_fs_dup",
            function=SimpleNamespace(name="fs_plan", arguments=json.dumps({"steps": plan_steps})),
        )
        shell_dup_call = SimpleNamespace(
            id="call_sh_dup",
            function=SimpleNamespace(
                name="run_shell",
                arguments=json.dumps({"command": f"cmd /c rmdir /s /q {gautam_dir}"}),
            ),
        )
        ask_responses = [
            (DummyMessage(tool_calls=[plan_call]), ("u", "k", "m")),
            (DummyMessage(tool_calls=[shell_dup_call]), ("u", "k", "m")),
            (DummyMessage(content="Folder already deleted via UI; no duplicate shell delete needed."), ("u", "k", "m")),
        ]

        client = TestClient(main.app)
        with patch.dict(
            os.environ,
            {
                "FS_ALLOWED_ROOTS": str(allowed_root),
                "LIVE_STEP_DELAY_MS": "0",
                "DELETE_MODE": "recycle",
                "JESSI_AUDIT_LOG": str(audit_path),
            },
        ), patch.object(main, "NEEDS_APPROVAL", set()), patch.object(
            main, "AUTO_OPEN_EXPLORER", True
        ), patch.object(main, "recall", return_value=""), patch.object(main, "ask", side_effect=ask_responses), patch.object(
            main, "reveal_in_explorer", return_value=False
        ), patch.object(main, "_schedule_side_dock"), patch.object(
            fs_ops, "send2trash", side_effect=lambda p: _shutil.rmtree(p)
        ), patch.object(tools, "run_shell") as mock_shell:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "delete gautam folder"})
                perm_requests = []
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        perm_requests.append(pkt)
                        ws.send_json({"approved": True})
                    elif pkt["type"] == "message":
                        break

                self.assertEqual(len(perm_requests), 1)
                self.assertEqual(perm_requests[0]["tool"], "fs_plan")
                mock_shell.assert_not_called()
                self.assertFalse(gautam_dir.exists())

        # Verify ui_click(x=437, y=878) works with screen coordinates after ui_screenshot_describe bounds
        fake_gui = SimpleNamespace(
            moveTo=MagicMock(),
            click=MagicMock(),
            doubleClick=MagicMock(),
        )
        with patch.dict(os.environ, {"UI_CONTROL": "true"}), patch.object(
            tools, "pyautogui", fake_gui
        ), patch.object(
            tools.ui_control, "is_point_on_jessi_window", return_value=False
        ), patch.object(
            tools, "_LAST_DESCRIBE_BOUNDS", (-11, -11, 1931, 1019)
        ), patch.object(
            tools, "_LAST_DESCRIBE_TS", 9999999999.0
        ):
            res_desc_click = tools.ui_click(x=437, y=878)
            self.assertEqual(res_desc_click, "Clicked '(437, 878)' at (437, 878).")
            fake_gui.moveTo.assert_called_with(437, 878, duration=0.5)
            fake_gui.click.assert_called_with(437, 878, button="left")

    def test_ask_user_mid_task_question_and_resume(self):
        import server.main as main

        client = TestClient(main.app)
        ask_call = SimpleNamespace(
            id="call_ask_profile",
            function=SimpleNamespace(
                name="ask_user",
                arguments=json.dumps(
                    {
                        "question": "Sir, which Chrome profile should I use?",
                        "options": ["Gautam", "Work"],
                    }
                ),
            ),
        )
        seen_calls = []

        def fake_ask(messages, tools_arg=None, provider=None):
            seen_calls.append(messages)
            if len(seen_calls) == 1:
                return (
                    DummyMessage(tool_calls=[ask_call]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_ask_profile"),
                "",
            )
            self.assertIn("User answered: Gautam", tool_reply)
            return (
                DummyMessage(content="Selected Gautam profile and opened YouTube."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask
        ):
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "play song on youtube"})
                questions = []
                final_msg = None
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "user_question":
                        questions.append(pkt)
                        ws.send_json({"type": "user_answer", "answer": "Gautam"})
                    elif pkt["type"] == "message":
                        final_msg = pkt["text"]
                        break

                self.assertEqual(len(questions), 1)
                self.assertEqual(questions[0]["question"], "Sir, which Chrome profile should I use?")
                self.assertEqual(questions[0]["options"], ["Gautam", "Work"])
                self.assertEqual(final_msg, "Selected Gautam profile and opened YouTube.")

    def test_whatsapp_message_gate_and_describe_cache_reset(self):
        import server.tools as tools

        # 1. Sending a full message in WhatsApp via ui_type(press_enter=True) requires confirmation
        wa_win = {"title": "(1) WhatsApp - Google Chrome", "process": "chrome.exe"}
        risk = tools.classify_risky_ui_action(
            "ui_type",
            {"text": "I am his assistant and currently gautam is in meeting", "press_enter": "true"},
            active_window=wa_win,
        )
        self.assertIsNotNone(risk)
        self.assertIn("whatsapp", risk.lower())

        # Short search query should not be blocked as sending a message
        search_risk = tools.classify_risky_ui_action(
            "ui_type",
            {"text": "raju modi 3", "press_enter": "true"},
            active_window=wa_win,
        )
        self.assertIsNone(search_risk)

        # 2. reset_describe_cache clears stale cross-turn coordinates
        tools._LAST_DESCRIBE_BOUNDS = (-11, -11, 1931, 1019)
        tools._LAST_DESCRIBE_TS = 9999999999.0
        tools._LAST_DESCRIBE_WINDOW = "Google Chrome"
        tools.reset_describe_cache()
        self.assertIsNone(tools._LAST_DESCRIBE_BOUNDS)
        self.assertEqual(tools._LAST_DESCRIBE_TS, 0.0)
        self.assertEqual(tools._LAST_DESCRIBE_WINDOW, "")

    def test_speak_to_call_routing_and_endpoint(self):
        import server.main as main
        import server.voice as voice

        fake_devices = [
            {"index": 1, "name": "Speakers (Realtek(R) Audio)", "channels": 2, "sample_rate": 44100, "is_virtual": False},
            {"index": 7, "name": "CABLE Input (VB-Audio Virtual Cable)", "channels": 2, "sample_rate": 48000, "is_virtual": True},
        ]
        with patch.object(voice, "list_output_devices", return_value=fake_devices):
            picked = voice.find_call_output_device()
            self.assertIsNotNone(picked)
            self.assertEqual(picked["index"], 7)
            self.assertTrue(picked["is_virtual"])

        # Endpoint reflects virtual cable readiness
        client = TestClient(main.app)
        with patch.object(main, "list_output_devices", return_value=fake_devices), patch.object(
            main, "find_call_output_device", return_value=fake_devices[1]
        ):
            r = client.get("/audio/devices")
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertTrue(data["virtual_cable_ready"])
            self.assertEqual(data["call_output_device"]["name"], "CABLE Input (VB-Audio Virtual Cable)")

        # End-to-end WebSocket speak_to_call tool execution
        call_msg = SimpleNamespace(
            id="call_speak",
            function=SimpleNamespace(
                name="speak_to_call",
                arguments=json.dumps({"text": "Hello, Gautam is in a meeting.", "repeat": 1}),
            ),
        )
        seen = []

        def fake_ask(messages, tools_arg=None, provider=None):
            seen.append(messages)
            if len(seen) == 1:
                return (
                    DummyMessage(tool_calls=[call_msg]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_speak"),
                "",
            )
            self.assertIn("virtual_cable", tool_reply)
            return (
                DummyMessage(content="Delivered your message on the call via virtual cable."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        fake_info = {
            "device": "CABLE Input (VB-Audio Virtual Cable)",
            "mode": "virtual_cable",
            "duration_s": 2.4,
            "repeat": 1,
        }
        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask
        ), patch.object(main, "speak_to_call_async", return_value=fake_info) as mock_speak:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "tell him gautam is in a meeting"})
                final_msg = None
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "message":
                        final_msg = pkt["text"]
                        break
                mock_speak.assert_awaited_once()
                self.assertIn("virtual cable", final_msg.lower())

    def test_speak_to_call_blocked_without_call_and_confirmation(self):
        import server.main as main

        client = TestClient(main.app)
        call_msg = SimpleNamespace(
            id="call_speak_blocked",
            function=SimpleNamespace(
                name="speak_to_call",
                arguments=json.dumps({"text": "Hello Raju, Gautam is busy right now.", "repeat": 2}),
            ),
        )
        seen = []

        def fake_ask_blocked(messages, tools_arg=None, provider=None):
            seen.append(messages)
            if len(seen) == 1:
                return (
                    DummyMessage(tool_calls=[call_msg]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_speak_blocked"),
                "",
            )
            self.assertIn("BLOCKED", tool_reply)
            return (
                DummyMessage(content="I could not place the voice call, so I did not speak the message."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_blocked
        ), patch.object(main, "speak_to_call_async") as mock_speak:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "Call raju modi 3 and tell him via your voice that I am busy"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "message":
                        break
                mock_speak.assert_not_awaited()

        # Clicking Voice call + confirming via ask_user allows speak_to_call to run.
        click_msg = SimpleNamespace(
            id="call_click_vc",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Voice call"})),
        )
        ask_msg = SimpleNamespace(
            id="call_ask_confirm",
            function=SimpleNamespace(
                name="ask_user",
                arguments=json.dumps({"question": "Speak now?", "options": ["Speak now", "Cancel"]}),
            ),
        )
        speak_msg = SimpleNamespace(
            id="call_speak_ok",
            function=SimpleNamespace(
                name="speak_to_call",
                arguments=json.dumps({"text": "Hello Raju, Gautam is busy right now.", "repeat": 2}),
            ),
        )
        seq = [click_msg, ask_msg, speak_msg]
        idx = {"n": 0}

        def fake_ask_ok(messages, tools_arg=None, provider=None):
            n = idx["n"]
            idx["n"] += 1
            if n < len(seq):
                return (
                    DummyMessage(tool_calls=[seq[n]]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_speak_ok"),
                "",
            )
            self.assertIn("virtual_cable", tool_reply)
            return (
                DummyMessage(content="Delivered your message on the active call via virtual cable."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        fake_info = {
            "device": "CABLE Input (VB-Audio Virtual Cable)",
            "mode": "virtual_cable",
            "duration_s": 3.2,
            "repeat": 2,
        }
        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_ok
        ), patch.object(main, "run_tool", return_value="Clicked Voice call"), patch.object(
            main, "resolve_ui_click_target", return_value=(100, 100, "Voice call", {"control_type": "Button"}, None)
        ), patch.object(
            main, "speak_to_call_async", return_value=fake_info
        ) as mock_speak_ok:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "Call raju modi 3 and tell him via your voice that I am busy"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "user_question":
                        ws.send_json({"type": "user_answer", "answer": "Speak now"})
                    if pkt["type"] == "message":
                        break
                mock_speak_ok.assert_awaited_once()

    def test_hands_free_call_answer_detection_and_flow(self):
        import server.main as main
        import server.voice as voice

        # Chat timestamps must never look like an active call.
        self.assertEqual(
            voice.classify_whatsapp_call_texts(
                ["Raju Modi 3 2:49 pm Voice call (5)", "11:04 am", "@gautam0455 (You)"],
                title="WhatsApp",
            )["state"],
            "none",
        )
        # Ringing call window is NOT answered yet.
        self.assertEqual(
            voice.classify_whatsapp_call_texts(
                ["Raju Modi 3", "Ringing", "Mute", "End call"],
                title="Voice call",
            )["state"],
            "ringing",
        )
        # Live timer alongside call controls IS detected as timer_visible.
        st_timer = voice.classify_whatsapp_call_texts(
            ["Raju Modi 3", "0:02", "Mute", "End call"],
            title="Voice call",
        )
        self.assertEqual(st_timer["state"], "timer_visible")
        self.assertEqual(st_timer["timer"], "0:02")
        # Unanswered/ended call is detected as ended.
        self.assertEqual(
            voice.classify_whatsapp_call_texts(
                ["Raju Modi 3", "No answer", "End call"],
                title="Voice call",
            )["state"],
            "ended",
        )

        # wait_for_call_answer waits through ringing and triggers once timer ticks.
        states = iter(
            [
                {"state": "ringing", "timer": "", "detail": "ringing", "has_call_ui": True},
                {"state": "timer_visible", "timer": "0:01", "detail": "timer=0:01", "has_call_ui": True},
                {"state": "timer_visible", "timer": "0:02", "detail": "timer=0:02", "has_call_ui": True},
            ]
        )
        with patch.object(voice, "detect_whatsapp_call_state", side_effect=lambda: next(states)):
            res = voice.wait_for_call_answer(timeout_s=5.0, poll_s=0.01)
            self.assertTrue(res["answered"])
            self.assertEqual(res["timer"], "0:02")

        # WebSocket call-intent after clicking Voice call runs hands-free (NO ask_user needed).
        client = TestClient(main.app)
        click_msg = SimpleNamespace(
            id="hf_click_vc",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Voice call"})),
        )
        speak_msg = SimpleNamespace(
            id="hf_speak",
            function=SimpleNamespace(
                name="speak_to_call",
                arguments=json.dumps({"text": "Hello Raju, Gautam is busy right now.", "repeat": 2}),
            ),
        )
        seq = [click_msg, speak_msg]
        idx = {"n": 0}

        def fake_ask_hf(messages, tools_arg=None, provider=None):
            n = idx["n"]
            idx["n"] += 1
            if n < len(seq):
                return (
                    DummyMessage(tool_calls=[seq[n]]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "hf_speak"),
                "",
            )
            self.assertIn("answered=0:02", tool_reply)
            return (
                DummyMessage(content="Call answered and message spoken hands-free."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        fake_info = {
            "device": "CABLE Input (VB-Audio Virtual Cable)",
            "host_api": "Windows WASAPI",
            "mode": "virtual_cable",
            "duration_s": 3.2,
            "peak": 12500,
            "rms": 1600.0,
            "repeat": 2,
            "answered": True,
            "answer_timer": "0:02",
        }
        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_hf
        ), patch.object(main, "run_tool", return_value="Clicked Voice call"), patch.object(
            main, "resolve_ui_click_target", return_value=(100, 100, "Voice call", {"control_type": "Button"}, None)
        ), patch.object(main, "speak_to_call_async", return_value=fake_info) as mock_hf_speak:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "Call raju modi 3 and tell him via your voice that I am busy"})
                while True:
                    pkt = ws.receive_json()
                    self.assertNotEqual(pkt["type"], "user_question")
                    if pkt["type"] == "message":
                        break
                mock_hf_speak.assert_awaited_once()
                _, kwargs = mock_hf_speak.call_args
                self.assertTrue(kwargs.get("wait_for_answer"))

    def test_webview2_deep_call_detection_and_no_retry_after_unanswered(self):
        import server.main as main
        import server.tools as tools
        import server.voice as voice

        # 1. Deep WebView2 tree (depth > 8 inside RootWebArea) must detect live timer & End call
        class FakeCtrl:
            def __init__(self, name="", ctype="PaneControl", children=None):
                self.Name = name
                self.ControlTypeName = ctype
                self._children = children or []

            def GetChildren(self):
                return self._children

        leaf_timer = FakeCtrl("0:02", "TextControl")
        leaf_end = FakeCtrl("End call", "ButtonControl")
        leaf_mute = FakeCtrl("Mute", "ButtonControl")
        deep = FakeCtrl("content", "GroupControl", [leaf_timer, leaf_end, leaf_mute])
        for i in range(14):
            deep = FakeCtrl(f"layer{i}", "PaneControl", [deep])

        texts = voice._walk_call_texts(deep, skip_lists=False, max_depth=28, max_visited=1600)
        st = voice.classify_whatsapp_call_texts(texts, title="Voice call")
        self.assertEqual(st["state"], "timer_visible")
        self.assertEqual(st["timer"], "0:02")

        # Main window chat list containing old call history must be skipped
        chat_list = FakeCtrl("Chats", "ListControl", [FakeCtrl("No answer", "TextControl"), FakeCtrl("0:02", "TextControl")])
        main_root = FakeCtrl(
            "WhatsApp",
            "DocumentControl",
            [FakeCtrl("wrapper", "GroupControl", [FakeCtrl("inner", "GroupControl", [chat_list])])],
        )
        main_texts = voice._walk_call_texts(main_root, skip_lists=True, max_depth=28, max_visited=1600)
        st_main = voice.classify_whatsapp_call_texts(main_texts, title="WhatsApp")
        self.assertEqual(st_main["state"], "none")

        # 2. Non-numeric element_id gives clear guidance instead of cryptic error
        _x, _y, _lbl, _el, err = tools.resolve_ui_click_target({"element_id": "_r_s_"})
        self.assertIn("automation_id='_r_s_'", err)
        self.assertIn("ui_click(name=", err)

        # 3. After speak_to_call returns skipped=True (call_window_closed), a retry speak_to_call is BLOCKED immediately
        client = TestClient(main.app)
        click_msg = SimpleNamespace(
            id="r_click_vc",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Voice call"})),
        )
        speak1 = SimpleNamespace(
            id="r_speak_1",
            function=SimpleNamespace(name="speak_to_call", arguments=json.dumps({"text": "Hello Raju, Gautam is busy right now."})),
        )
        speak2 = SimpleNamespace(
            id="r_speak_2",
            function=SimpleNamespace(name="speak_to_call", arguments=json.dumps({"text": "Hello Raju, Gautam is busy right now."})),
        )
        seq = [click_msg, speak1, speak2]
        idx = {"n": 0}

        def fake_ask_no_retry(messages, tools_arg=None, provider=None):
            n = idx["n"]
            idx["n"] += 1
            if n < len(seq):
                return (
                    DummyMessage(tool_calls=[seq[n]]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            retry_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "r_speak_2"),
                "",
            )
            self.assertIn("BLOCKED", retry_reply)
            return (
                DummyMessage(content="Call was not answered, so I did not retry."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_no_retry
        ), patch.object(main, "run_tool", return_value="Clicked Voice call"), patch.object(
            main, "resolve_ui_click_target", return_value=(100, 100, "Voice call", {"control_type": "Button"}, None)
        ), patch.object(
            main,
            "speak_to_call_async",
            return_value={"skipped": True, "answered": False, "reason": "call_window_closed", "detail": "Call window closed before answer."},
        ) as mock_speak_once:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "Call raju modi 3 and tell him via your voice that I am busy"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "message":
                        break
                mock_speak_once.assert_awaited_once()

    def test_ui_delete_keys_and_no_shell_fallback_after_fs_plan_error(self):
        import server.main as main
        import server.tools as tools

        # UI Delete key and Shift+Delete hotkey must always require approval
        self.assertIsNotNone(tools.classify_delete_action("ui_press", {"key": "delete"}))
        self.assertIsNotNone(tools.classify_delete_action("ui_press", {"key": "Delete"}))
        self.assertIsNotNone(tools.classify_delete_action("ui_hotkey", {"keys": ["shift", "delete"]}))
        self.assertIsNone(tools.classify_delete_action("ui_press", {"key": "enter"}))

        # After fs_plan delete fails (outside FS_ALLOWED_ROOTS), run_shell Remove-Item fallback is BLOCKED
        allowed_root = Path(self.tmpdir.name) / "only_e"
        allowed_root.mkdir(parents=True, exist_ok=True)
        outside_target = Path(self.tmpdir.name) / "outside_d" / "raju"

        fs_call = SimpleNamespace(
            id="del_fs_1",
            function=SimpleNamespace(
                name="fs_plan",
                arguments=json.dumps({"steps": [{"action": "delete", "path": str(outside_target), "mode": "recycle"}]}),
            ),
        )
        shell_fallback = SimpleNamespace(
            id="del_sh_1",
            function=SimpleNamespace(
                name="run_shell",
                arguments=json.dumps({"command": f"Remove-Item -LiteralPath '{outside_target}' -Recurse -Force"}),
            ),
        )
        seq = [fs_call, shell_fallback]
        idx = {"n": 0}

        def fake_ask_no_fb(messages, tools_arg=None, provider=None):
            n = idx["n"]
            idx["n"] += 1
            if n < len(seq):
                return (
                    DummyMessage(tool_calls=[seq[n]]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            sh_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "del_sh_1"),
                "",
            )
            self.assertIn("BLOCKED", sh_reply)
            return (
                DummyMessage(content="fs_plan failed, so I did not fall back to shell deletion."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        client = TestClient(main.app)
        with patch.dict(os.environ, {"FS_ALLOWED_ROOTS": str(allowed_root)}), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "get_session_notes", return_value=[]), patch.object(
            main, "clean_history", return_value=[]
        ), patch.object(main, "save_message"), patch.object(
            main, "save_work_step", return_value=0
        ), patch.object(main, "ask", side_effect=fake_ask_no_fb), patch.object(
            main, "run_tool"
        ) as mock_run_tool:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "delete raju folder in D drive"})
                while True:
                    pkt = ws.receive_json()
                    self.assertNotEqual(pkt["type"], "permission_request")
                    if pkt["type"] == "message":
                        break
                mock_run_tool.assert_not_called()

    def test_recycle_bin_protection_and_destructive_ui_confirmation(self):
        import server.main as main
        import server.tools as tools

        # 1. Exact #658 bypass (VisualBasic DeleteDirectory on C:\$Recycle.Bin) is permanently blocked
        vb_cmd = (
            "powershell -Command \"Add-Type -AssemblyName Microsoft.VisualBasic; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('C:\\$Recycle.Bin', 'OnlyErrorDialogs', 'SendToRecycleBin')\""
        )
        self.assertIsNotNone(tools.classify_blocked_action("run_shell", {"command": vb_cmd}))
        self.assertIsNotNone(tools.classify_delete_action("run_shell", {"command": vb_cmd}))
        with self.assertRaises(PermissionError):
            tools.run_tool("run_shell", {"command": vb_cmd}, approved_delete=True, approved_risky=True)

        # DeleteDirectory on a normal path still requires approval
        vb_normal = "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('D:\\raju', 'OnlyErrorDialogs', 'SendToRecycleBin')"
        self.assertIsNone(tools.classify_blocked_action("run_shell", {"command": vb_normal}))
        self.assertIsNotNone(tools.classify_delete_action("run_shell", {"command": vb_normal}))

        # SHEmptyRecycleBin & Clear-RecycleBin caught
        self.assertIsNotNone(tools.classify_blocked_action("run_python", {"code": "ctypes.windll.shell32.SHEmptyRecycleBinW(0, None, 0)"}))
        self.assertIsNotNone(tools.classify_delete_action("run_shell", {"command": "Clear-RecycleBin -Force"}))

        # UI Empty Recycle Bin & Delete button caught even if UI_REQUIRE_APPROVAL_FOR_RISKY=false
        with patch.dict(os.environ, {"UI_REQUIRE_APPROVAL_FOR_RISKY": "false"}):
            self.assertIsNotNone(tools.classify_delete_action("ui_click", {"name": "Empty Recycle Bin"}))
            self.assertIsNotNone(tools.classify_delete_action("ui_click", {"name": "Delete"}))
            with self.assertRaises(PermissionError):
                tools.run_tool("ui_click", {"name": "Empty Recycle Bin"})

        # 2. When user asks "recycle bin delete folder raju", clicking "Empty Recycle Bin" is HARD-BLOCKED (never even prompted!)
        empty_call = SimpleNamespace(
            id="rb_empty_1",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Empty Recycle Bin"})),
        )
        seen_empty = []

        def fake_ask_empty(messages, tools_arg=None, provider=None):
            seen_empty.append(messages)
            if len(seen_empty) == 1:
                return (
                    DummyMessage(tool_calls=[empty_call]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "rb_empty_1"),
                "",
            )
            self.assertIn("BLOCKED", tool_reply)
            return (
                DummyMessage(content="I will not empty the entire Recycle Bin for a single folder request."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        client = TestClient(main.app)
        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_empty
        ), patch.object(main, "run_tool") as mock_run_tool:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "recycle bin delete folder raju"})
                while True:
                    pkt = ws.receive_json()
                    self.assertNotEqual(pkt["type"], "permission_request")
                    if pkt["type"] == "message":
                        break
                mock_run_tool.assert_not_called()

        # 3. After approving UI Delete, clicking "Yes" on the confirmation popup ALWAYS requires approval again!
        del_btn = SimpleNamespace(
            id="ui_del_btn",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Delete"})),
        )
        yes_btn = SimpleNamespace(
            id="ui_yes_btn",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Yes"})),
        )
        seq = [del_btn, yes_btn]
        idx = {"n": 0}

        def fake_ask_confirm(messages, tools_arg=None, provider=None):
            n = idx["n"]
            idx["n"] += 1
            if n < len(seq):
                return (
                    DummyMessage(tool_calls=[seq[n]]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            return (
                DummyMessage(content="Denied confirmation popup; nothing deleted."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.dict(os.environ, {"UI_REQUIRE_APPROVAL_FOR_RISKY": "false"}), patch.object(
            main, "recall", return_value=""
        ), patch.object(main, "get_session_notes", return_value=[]), patch.object(
            main, "clean_history", return_value=[]
        ), patch.object(main, "save_message"), patch.object(
            main, "save_work_step", return_value=0
        ), patch.object(main, "ask", side_effect=fake_ask_confirm), patch.object(
            main, "run_tool", return_value="Clicked Delete"
        ) as mock_run_confirm:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "delete item raju"})
                prompts = []
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        prompts.append(pkt)
                        # Approve Delete button, DENY Yes confirmation popup!
                        ws.send_json({"approved": len(prompts) == 1})
                    elif pkt["type"] == "message":
                        break
                self.assertEqual(len(prompts), 2)
                self.assertEqual(mock_run_confirm.call_count, 1)

    def test_single_recycle_bin_item_list_and_approved_delete(self):
        import server.main as main
        import server.tools as tools

        # Reject wildcards/paths and always require approval
        _, _, bad_err = tools._resolve_recycle_bin_target("*gautam*")
        self.assertIn("Wildcards", bad_err)
        self.assertIsNotNone(tools.classify_delete_action("recycle_bin_delete_item", {"name": "gautam chavda2"}))
        with self.assertRaises(PermissionError):
            tools.run_tool("recycle_bin_delete_item", {"name": "gautam chavda2"})

        # _delete_single_recycle_bin_entry refuses non-$Recycle.Bin or non-$R entries
        with self.assertRaises(PermissionError):
            tools._delete_single_recycle_bin_entry(Path(self.tmpdir.name) / "normal_folder")
        fake_rb = Path(self.tmpdir.name) / "$Recycle.Bin" / "S-1-5-21-test"
        fake_rb.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(PermissionError):
            tools._delete_single_recycle_bin_entry(fake_rb / "not_r_entry")

        # Deletes ONLY the target $R... + paired $I... and leaves sibling item untouched
        target_r = fake_rb / "$RTARGET"
        target_r.mkdir()
        (target_r / "a.txt").write_text("hi", encoding="utf-8")
        target_i = fake_rb / "$ITARGET"
        target_i.write_bytes(b"meta1")
        other_r = fake_rb / "$ROTHER.txt"
        other_r.write_text("keep", encoding="utf-8")
        other_i = fake_rb / "$IOTHER.txt"
        other_i.write_bytes(b"meta2")

        fake_items = [
            {
                "name": "gautam chavda2",
                "location": "D:\\",
                "deleted_at": "21-12-2026 09:17 PM",
                "size": "0 bytes",
                "is_dir": True,
                "path": str(target_r),
            },
            {
                "name": "other.txt",
                "location": "C:\\Users\\gautam\\Downloads",
                "deleted_at": "21-12-2026 09:18 PM",
                "size": "4 bytes",
                "is_dir": False,
                "path": str(other_r),
            },
        ]

        with patch.object(tools, "_list_recycle_bin_items", return_value=fake_items):
            lst = tools.recycle_bin_list()
            self.assertIn("gautam chavda2", lst)
            self.assertIn("other.txt", lst)

            # Denied WebSocket flow -> nothing deleted
            del_call = SimpleNamespace(
                id="rb_del_1",
                function=SimpleNamespace(
                    name="recycle_bin_delete_item",
                    arguments=json.dumps({"name": "gautam chavda2"}),
                ),
            )
            seq = [del_call, del_call]
            calls = {"n": 0}

            def fake_ask_rb(messages, tools_arg=None, provider=None):
                n = calls["n"]
                calls["n"] += 1
                if n == 0:
                    return (
                        DummyMessage(tool_calls=[seq[0]]),
                        ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                    )
                if n == 1:
                    return (
                        DummyMessage(content="Cancelled; item kept in Recycle Bin."),
                        ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                    )
                if n == 2:
                    return (
                        DummyMessage(tool_calls=[seq[1]]),
                        ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                    )
                return (
                    DummyMessage(content="Deleted only gautam chavda2."),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )

            client = TestClient(main.app)
            with patch.object(main, "recall", return_value=""), patch.object(
                main, "get_session_notes", return_value=[]
            ), patch.object(main, "clean_history", return_value=[]), patch.object(
                main, "save_message"
            ), patch.object(main, "save_work_step", return_value=0), patch.object(
                main, "ask", side_effect=fake_ask_rb
            ):
                with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                    # 1. Deny
                    ws.send_json({"text": "recycle bin delete gautam chavda2"})
                    while True:
                        pkt = ws.receive_json()
                        if pkt["type"] == "permission_request":
                            self.assertTrue(pkt["critical"])
                            self.assertEqual(pkt["input"]["name"], "gautam chavda2")
                            self.assertEqual(pkt["input"]["other_items_untouched"], 1)
                            ws.send_json({"approved": False})
                        elif pkt["type"] == "message":
                            break
                    self.assertTrue(target_r.exists() and target_i.exists())

                    # 2. Approve
                    ws.send_json({"text": "recycle bin delete gautam chavda2"})
                    while True:
                        pkt = ws.receive_json()
                        if pkt["type"] == "permission_request":
                            ws.send_json({"approved": True})
                        elif pkt["type"] == "message":
                            break
                    self.assertFalse(target_r.exists())
                    self.assertFalse(target_i.exists())
                    self.assertTrue(other_r.exists())
                    self.assertTrue(other_i.exists())

    def test_hinglish_voice_call_always_waits_for_answer(self):
        import server.main as main

        client = TestClient(main.app)
        click_msg = SimpleNamespace(
            id="hl_click_vc",
            function=SimpleNamespace(name="ui_click", arguments=json.dumps({"name": "Voice call"})),
        )
        speak_msg = SimpleNamespace(
            id="hl_speak",
            function=SimpleNamespace(
                name="speak_to_call",
                arguments=json.dumps({"text": "Hello Goto, Gautam is busy right now.", "repeat": 2}),
            ),
        )
        seq = [click_msg, speak_msg]
        idx = {"n": 0}

        def fake_ask_hl(messages, tools_arg=None, provider=None):
            n = idx["n"]
            idx["n"] += 1
            if n < len(seq):
                return (
                    DummyMessage(tool_calls=[seq[n]]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            tool_reply = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "hl_speak"),
                "",
            )
            self.assertIn("answered=0:02", tool_reply)
            return (
                DummyMessage(content="Call answered and message spoken."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        fake_info = {
            "device": "CABLE Input (VB-Audio Virtual Cable)",
            "host_api": "Windows WASAPI",
            "mode": "virtual_cable",
            "duration_s": 3.74,
            "peak": 13466,
            "rms": 2051.6,
            "repeat": 2,
            "played_repeats": 2,
            "answered": True,
            "answer_timer": "0:02",
        }
        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_hl
        ), patch.object(main, "run_tool", return_value="Clicked Voice call"), patch.object(
            main, "resolve_ui_click_target", return_value=(1742, 84, "Voice call", {"control_type": "Button"}, None)
        ), patch.object(main, "speak_to_call_async", return_value=fake_info) as mock_speak_hl:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                # Exact Hinglish prompt from #690/#691 (contains NO English word 'call'!)
                ws.send_json({"text": "whatsapp me message do i an busy user Goto tumari voice me bolna"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "message":
                        break
                mock_speak_hl.assert_awaited_once()
                _, kwargs = mock_speak_hl.call_args
                self.assertTrue(kwargs.get("wait_for_answer"))
                self.assertEqual(kwargs.get("answer_timeout_s"), 45.0)

        # Also verify Hinglish prompt blocks speak_to_call if Voice call was NOT clicked first
        speak_only = SimpleNamespace(
            id="hl_blocked",
            function=SimpleNamespace(
                name="speak_to_call",
                arguments=json.dumps({"text": "Hello Goto, Gautam is busy right now."}),
            ),
        )
        seen_blk = []

        def fake_ask_hl_blk(messages, tools_arg=None, provider=None):
            seen_blk.append(messages)
            if len(seen_blk) == 1:
                return (
                    DummyMessage(tool_calls=[speak_only]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            reply_blk = next(
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "hl_blocked"),
                "",
            )
            self.assertIn("BLOCKED", reply_blk)
            return (
                DummyMessage(content="Blocked because no Voice call was placed."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.object(main, "recall", return_value=""), patch.object(
            main, "get_session_notes", return_value=[]
        ), patch.object(main, "clean_history", return_value=[]), patch.object(
            main, "save_message"
        ), patch.object(main, "save_work_step", return_value=0), patch.object(
            main, "ask", side_effect=fake_ask_hl_blk
        ), patch.object(main, "speak_to_call_async") as mock_blk:
            with client.websocket_connect("/ws", headers={"origin": "http://localhost:8000"}) as ws:
                ws.send_json({"text": "whatsapp me message do i an busy user Goto tumari voice me bolna"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "message":
                        break
                mock_blk.assert_not_awaited()

    def test_in_call_badge_and_mic_warning_not_ended(self):
        import server.voice as voice

        # Exact false-positive banner from #696 must NEVER trigger call_ended
        st_warn = voice.classify_whatsapp_call_texts(
            ["Your microphone is unavailable. Click to troubleshoot", "Mute microphone", "Bhavin"],
            title="Voice call",
        )
        self.assertNotEqual(st_warn["state"], "ended")

        # Exact live badge from WhatsApp Desktop Chat list MUST be detected as in_call (answered)
        st_incall = voice.classify_whatsapp_call_texts(
            ["Bhavin 9:47 pm Voice call • In call"],
            title="WhatsApp",
        )
        self.assertEqual(st_incall["state"], "in_call")
        self.assertTrue(st_incall["has_call_ui"])

        # Bare '• In call' text node also detected
        self.assertEqual(voice.classify_whatsapp_call_texts(["• In call"], title="WhatsApp")["state"], "in_call")

        # _walk_call_texts peeks Chat list top rows ONLY for live '• In call' badges while still ignoring old rows
        class FakeRow:
            def __init__(self, name, ctype="DataItemControl", children=None):
                self.Name = name
                self.ControlTypeName = ctype
                self._children = children or []

            def GetChildren(self):
                return self._children

        chat_grid = FakeRow(
            "Chat list",
            "DataGridControl",
            [
                FakeRow("Bhavin 9:47 pm Voice call • In call"),
                FakeRow("Old chat No answer 11:04 am"),
            ],
        )
        root = FakeRow("WhatsApp", "DocumentControl", [FakeRow("g1", "GroupControl", [FakeRow("g2", "GroupControl", [chat_grid])])])
        txts = voice._walk_call_texts(root, skip_lists=True)
        self.assertEqual(voice.classify_whatsapp_call_texts(txts, title="WhatsApp")["state"], "in_call")

        # wait_for_call_answer resolves immediately on in_call badge
        with patch.object(
            voice,
            "detect_whatsapp_call_state",
            return_value={"state": "in_call", "timer": "", "detail": "Bhavin 9:47 pm Voice call • In call", "has_call_ui": True, "window": "WhatsApp"},
        ):
            ans = voice.wait_for_call_answer(timeout_s=5.0, poll_s=0.01)
            self.assertTrue(ans["answered"])
            self.assertEqual(ans["reason"], "in_call_badge")

    def test_mobile_pin_auth_remote_and_local_bypass(self):
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        import server.auth as auth
        import server.main as main

        auth.reset_rate_limiter()
        remote_origin = "https://gautam.tail817ab6.ts.net"
        remote_headers = {
            "host": "gautam.tail817ab6.ts.net",
            "origin": remote_origin,
            "x-forwarded-for": "100.89.169.61",
            "x-forwarded-host": "gautam.tail817ab6.ts.net",
            "x-forwarded-proto": "https",
        }

        with patch.object(main, "ALLOWED_ORIGINS", set(main.ALLOWED_ORIGINS) | {remote_origin}):
            # 1. With no PIN configured, remote access remains open (backwards-compatible)
            with patch.dict(os.environ, {"MOBILE_ACCESS_PIN": "", "AUTH_REQUIRE_LOCAL": "false"}):
                client = TestClient(main.app)
                st = client.get("/auth/status", headers=remote_headers)
                self.assertEqual(st.status_code, 200)
                self.assertFalse(st.json()["pin_enabled"])
                self.assertTrue(st.json()["authenticated"])
                self.assertEqual(client.get("/config", headers=remote_headers).status_code, 200)

            # 2. With PIN configured: local stays open, remote requires login
            with patch.dict(os.environ, {"MOBILE_ACCESS_PIN": "4829", "AUTH_REQUIRE_LOCAL": "false"}):
                local_client = TestClient(main.app)
                remote_client = TestClient(main.app, base_url=remote_origin)

                # Localhost bypasses PIN so desktop & overlay keep working
                local_st = local_client.get("/auth/status")
                self.assertEqual(local_st.status_code, 200)
                self.assertTrue(local_st.json()["pin_enabled"])
                self.assertTrue(local_st.json()["is_local"])
                self.assertTrue(local_st.json()["authenticated"])
                self.assertEqual(local_client.get("/config").status_code, 200)

                # Remote Tailscale client is blocked until PIN login
                rem_st = remote_client.get("/auth/status", headers=remote_headers)
                self.assertEqual(rem_st.status_code, 200)
                self.assertTrue(rem_st.json()["pin_enabled"])
                self.assertFalse(rem_st.json()["is_local"])
                self.assertFalse(rem_st.json()["authenticated"])
                self.assertEqual(remote_client.get("/config", headers=remote_headers).status_code, 401)
                self.assertEqual(remote_client.get("/health", headers=remote_headers).status_code, 200)

                # Remote WS rejected with 4401 before login
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    with remote_client.websocket_connect("/ws", headers=remote_headers):
                        pass
                self.assertEqual(ctx.exception.code, 4401)

                # Wrong PIN fails with 401
                bad = remote_client.post("/auth/login", json={"pin": "0000"}, headers=remote_headers)
                self.assertEqual(bad.status_code, 401)

                # Correct PIN succeeds and sets HttpOnly Secure cookie
                ok = remote_client.post("/auth/login", json={"pin": "4829"}, headers=remote_headers)
                self.assertEqual(ok.status_code, 200)
                self.assertTrue(ok.json()["authenticated"])
                self.assertIn(auth.COOKIE_NAME, ok.cookies)

                # Authenticated remote requests & WS now succeed
                self.assertEqual(remote_client.get("/config", headers=remote_headers).status_code, 200)
                with remote_client.websocket_connect("wss://gautam.tail817ab6.ts.net/ws", headers=remote_headers):
                    pass

                # Logout revokes session
                lo = remote_client.post("/auth/logout", headers=remote_headers)
                self.assertEqual(lo.status_code, 200)
                self.assertEqual(remote_client.get("/config", headers=remote_headers).status_code, 401)

                # Rate limiting after 5 failed attempts from same remote IP
                auth.reset_rate_limiter()
                for _ in range(4):
                    r = remote_client.post("/auth/login", json={"pin": "1111"}, headers=remote_headers)
                    self.assertEqual(r.status_code, 401)
                locked = remote_client.post("/auth/login", json={"pin": "1111"}, headers=remote_headers)
                self.assertEqual(locked.status_code, 429)
                auth.reset_rate_limiter()

    def test_live_screen_stream_and_remote_input(self):
        import io
        from PIL import Image
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        import server.main as main
        import server.screen_stream as screen_stream

        # 1. Normalized <-> screen coordinate mapping (including secondary monitor offset)
        mon2 = {"left": 1920, "top": -100, "width": 1280, "height": 720}
        sx, sy = screen_stream.normalized_to_screen(0.5, 0.25, mon2)
        self.assertEqual(sx, 1920 + round(0.5 * 1279))
        self.assertEqual(sy, -100 + round(0.25 * 719))
        nx, ny = screen_stream.screen_to_normalized(sx, sy, mon2)
        self.assertAlmostEqual(nx, 0.5, places=2)
        self.assertAlmostEqual(ny, 0.25, places=2)
        self.assertEqual(screen_stream.screen_to_normalized(100, 100, mon2), (None, None))

        # Prepare deterministic JPEG frame so tests never touch real desktop/mouse
        buf = io.BytesIO()
        Image.new("RGB", (640, 360), color=(24, 48, 96)).save(buf, format="JPEG", quality=60)
        fake_jpeg = buf.getvalue()
        fake_frame = screen_stream.StreamFrame(
            jpeg_bytes=fake_jpeg,
            monitor_id=1,
            screen_left=0,
            screen_top=0,
            screen_w=1920,
            screen_h=1080,
            frame_w=640,
            frame_h=360,
            cursor_nx=0.4,
            cursor_ny=0.6,
            frame_hash="abc123",
            ts=1700000000.0,
        )
        fake_monitors = [
            {"id": 1, "label": "Monitor 1 (Primary)", "left": 0, "top": 0, "width": 1920, "height": 1080, "primary": True}
        ]

        remote_origin = "https://gautam.tail817ab6.ts.net"
        remote_headers = {
            "host": "gautam.tail817ab6.ts.net",
            "origin": remote_origin,
            "x-forwarded-for": "100.89.169.61",
            "x-forwarded-host": "gautam.tail817ab6.ts.net",
            "x-forwarded-proto": "https",
        }

        with patch.object(screen_stream, "list_monitors", return_value=fake_monitors), patch.object(
            screen_stream, "capture_jpeg_frame", return_value=fake_frame
        ), patch.object(
            screen_stream, "resolve_monitor", return_value=(1, {"left": 0, "top": 0, "width": 1920, "height": 1080})
        ), patch.object(
            screen_stream, "_set_cursor_pos_fast"
        ) as mock_move, patch.object(
            screen_stream.ui_control, "_send_mouse"
        ) as mock_mouse, patch.object(
            screen_stream.ui_control, "hotkey", return_value=["alt", "tab"]
        ) as mock_hotkey, patch.object(
            screen_stream, "_remote_type_text", return_value="Typed text."
        ) as mock_type, patch.object(
            screen_stream, "_prepare_remote_keyboard_target", return_value={"focused": True}
        ), patch.object(
            screen_stream, "_remember_remote_target", return_value=0
        ), patch.object(
            screen_stream, "_foreground_root_hwnd", return_value=0
        ), patch.object(
            screen_stream, "_keep_clicked_window_focused"
        ), patch.object(
            screen_stream,
            "get_session_state",
            return_value={
                "locked": False,
                "screensaver": False,
                "display_asleep": False,
                "can_unlock": True,
            },
        ), patch.object(
            screen_stream, "wake_laptop_display", return_value={"ok": True, "action": "wake"}
        ), patch.object(
            screen_stream,
            "unlock_laptop",
            return_value={"ok": True, "action": "unlock", "unlocked": True, "locked": False},
        ), patch.object(
            main, "ALLOWED_ORIGINS", set(main.ALLOWED_ORIGINS) | {remote_origin}
        ):
            # 2. Remote auth enforcement on /screen/* and /ws/screen
            with patch.dict(os.environ, {"MOBILE_ACCESS_PIN": "9999", "AUTH_REQUIRE_LOCAL": "false"}):
                rem = TestClient(main.app, base_url=remote_origin)
                self.assertEqual(rem.get("/screen/monitors", headers=remote_headers).status_code, 401)
                self.assertEqual(rem.get("/screen/frame", headers=remote_headers).status_code, 401)
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    with rem.websocket_connect("wss://gautam.tail817ab6.ts.net/ws/screen", headers=remote_headers):
                        pass
                self.assertEqual(ctx.exception.code, 4401)

            # 3. Local HTTP + WS /ws/screen streaming and remote input
            with patch.dict(os.environ, {"MOBILE_ACCESS_PIN": "", "REMOTE_CONTROL_ENABLED": "true"}):
                client = TestClient(main.app)

                m_res = client.get("/screen/monitors")
                self.assertEqual(m_res.status_code, 200)
                self.assertEqual(len(m_res.json()["monitors"]), 1)

                f_res = client.get("/screen/frame")
                self.assertEqual(f_res.status_code, 200)
                self.assertEqual(f_res.headers["content-type"], "image/jpeg")
                self.assertTrue(f_res.content.startswith(b"\xff\xd8"))
                self.assertEqual(f_res.headers["x-screen-width"], "1920")

                with client.websocket_connect("/ws/screen", headers={"origin": "http://localhost:8000"}) as ws:
                    hello = ws.receive_json()
                    self.assertEqual(hello["type"], "screen_meta")
                    self.assertEqual(hello["monitor"], 1)
                    self.assertTrue(hello["control_enabled"])

                    meta = ws.receive_json()
                    self.assertEqual(meta["type"], "frame_meta")
                    self.assertEqual(meta["w"], 640)
                    self.assertEqual(meta["h"], 360)
                    self.assertEqual(meta["cx"], 0.4)
                    self.assertEqual(meta["cy"], 0.6)

                    jpg = ws.receive_bytes()
                    self.assertTrue(jpg.startswith(b"\xff\xd8"))

                    # Pause streaming so incoming control messages have clean deterministic replies
                    ws.send_json({"type": "config", "paused": True, "fps": 12, "quality": 70})
                    cfg_ack = ws.receive_json()
                    while cfg_ack.get("type") == "frame_meta":
                        ws.receive_bytes()
                        cfg_ack = ws.receive_json()
                    self.assertEqual(cfg_ack["type"], "screen_meta")
                    self.assertTrue(cfg_ack["paused"])
                    self.assertEqual(cfg_ack["fps"], 12)
                    self.assertEqual(cfg_ack["quality"], 70)

                    # Ping
                    ws.send_json({"type": "ping"})
                    self.assertEqual(ws.receive_json()["type"], "pong")

                    # Click
                    ws.send_json({"type": "click", "nx": 0.5, "ny": 0.5, "button": "left"})
                    ack = ws.receive_json()
                    self.assertEqual(ack["type"], "input_ack")
                    self.assertTrue(ack["ok"])
                    self.assertEqual(ack["action"], "click")
                    self.assertTrue(mock_move.called)
                    self.assertTrue(mock_mouse.called)

                    # Type & Hotkey
                    ws.send_json({"type": "type", "text": "hello", "press_enter": True})
                    t_ack = ws.receive_json()
                    self.assertTrue(t_ack["ok"])
                    mock_type.assert_called_with("hello", press_enter=True)

                    ws.send_json({"type": "hotkey", "keys": ["alt", "tab"]})
                    h_ack = ws.receive_json()
                    self.assertTrue(h_ack["ok"])
                    mock_hotkey.assert_called_with(["alt", "tab"])

                    ws.send_json({"type": "wake"})
                    w_ack = ws.receive_json()
                    self.assertEqual(w_ack["type"], "input_ack")
                    self.assertTrue(w_ack["ok"])
                    self.assertEqual(w_ack["action"], "wake")
                    session_msg = ws.receive_json()
                    self.assertEqual(session_msg["type"], "session_state")

                    ws.send_json({"type": "unlock", "pin": "0000"})
                    u_ack = ws.receive_json()
                    self.assertEqual(u_ack["type"], "input_ack")
                    self.assertTrue(u_ack["ok"])
                    self.assertEqual(u_ack["action"], "unlock")
                    self.assertNotIn("pin", u_ack)
                    unlock_session = ws.receive_json()
                    self.assertEqual(unlock_session["type"], "session_state")

            # 4. Disabled remote control returns ok=False
            with patch.dict(os.environ, {"REMOTE_CONTROL_ENABLED": "false"}):
                denied = screen_stream.execute_remote_input({"type": "click", "nx": 0.5, "ny": 0.5})
                self.assertFalse(denied["ok"])


if __name__ == "__main__":
    unittest.main()
