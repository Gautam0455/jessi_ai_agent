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
        ) as mock_ps, patch.object(
            tools, "_enum_windows", return_value=[(101, 202, "cmd.exe", "Command Prompt")]
        ):
            self.assertIn("Launched", tools.open_app("cursor"))
            self.assertIn("Command Prompt", tools.list_windows())
            self.assertIn("Focused 'Command Prompt'", tools.focus_and_type("cmd", "echo hi"))
            self.assertEqual(tools.type_text("hello", press_enter="true"), "Typed text into active window.")
            self.assertEqual(tools.press_keys("^l"), "Sent keys: ^l")
            self.assertIn("Cursor AI chat", tools.cursor_prompt("build a todo app"))
            self.assertGreaterEqual(mock_popen.call_count, 2)
            self.assertGreaterEqual(mock_ps.call_count, 5)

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
                req = ws.receive_json()
                self.assertEqual(req["type"], "permission_request")
                self.assertEqual(req["tool"], "run_python")
                ws.send_json({"approved": False})
                reply = ws.receive_json()
                self.assertEqual(reply, {"type": "message", "text": "Denied as requested."})

                # 2. Approve flow
                ws.send_json({"text": "run python again"})
                req2 = ws.receive_json()
                self.assertEqual(req2["type"], "permission_request")
                ws.send_json({"approved": True})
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


if __name__ == "__main__":
    unittest.main()
