import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import trading_brain as tb


class DummyMessage:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []

    def model_dump(self, exclude_none=True):
        data = {"role": "assistant"}
        if self.content is not None or not exclude_none:
            data["content"] = self.content
        if self.tool_calls:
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


class TradingStep1Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_file = os.path.join(self._tmp.name, "test_jessi.db")
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
                "TRADING_CHROMA_DIR": os.path.join(self._tmp.name, "chroma"),
            },
        )
        self.env_patch.start()
        self.mem_db_patch = patch.object(memory, "DB", self.db_file)
        self.mem_db_patch.start()
        memory.init_db()
        tb.init_trading_db()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.mem_db_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_isolated_tables_collections_and_tools(self):
        self.assertEqual(tb.TRADING_CHAT_COLLECTION, "trading_chat")
        self.assertEqual(tb.TRADING_KB_COLLECTION, "trading_kb")
        self.assertEqual(tb.TRADING_STEP_LIMIT, 5)

        memory.save_message("user", "hello jessi")
        tb.save_trading_message("user", "nifty status")

        jessi_msgs = [m["content"] for m in memory.history(10)]
        trading_msgs = [m["content"] for m in tb.trading_history(10)]
        self.assertEqual(jessi_msgs, ["hello jessi"])
        self.assertEqual(trading_msgs, ["nifty status"])

        # Normal Jessi chat TOOLS must NOT expose any trading or broker tool.
        jessi_tool_names = {t["function"]["name"] for t in tools.TOOLS}
        for bad in tb.TRADING_TOOL_NAMES | {"place_order", "cancel_order", "positions", "funds", "quote"}:
            self.assertNotIn(bad, jessi_tool_names)

    def test_mode_confirmation_default_paper_and_kill_switch(self):
        st = self.client.get("/trading/status").json()
        self.assertEqual(st["mode"], "paper")
        self.assertFalse(st["kill_switch"])
        self.assertEqual(st["instrument_focus"], "NIFTY 50 Options")
        self.assertEqual(st["watchlist"], ["NIFTY"])

        # Unconfirmed switch to live/auto must fail.
        self.assertEqual(self.client.post("/trading/mode", json={"mode": "manual_live", "confirmed": False}).status_code, 400)
        self.assertEqual(self.client.post("/trading/mode", json={"mode": "auto", "confirmed": False}).status_code, 400)

        # Confirmed switch to auto succeeds.
        r = self.client.post("/trading/mode", json={"mode": "auto", "confirmed": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"]["mode"], "auto")

        # Simulated restart ALWAYS resets mode back to paper.
        tb.init_trading_db()
        self.assertEqual(self.client.get("/trading/status").json()["mode"], "paper")

        # Switch to auto again, then hit /kill.
        self.client.post("/trading/mode", json={"mode": "auto", "confirmed": True})
        with self.client.websocket_connect("/ws/live", headers={"origin": "http://localhost:8000"}) as lws:
            init_pkt = lws.receive_json()
            self.assertEqual(init_pkt["type"], "status")
            self.assertEqual(init_pkt["mode"], "auto")

            kr = self.client.post("/kill", json={"reason": "test stop"})
            self.assertEqual(kr.status_code, 200)
            self.assertTrue(kr.json()["status"]["kill_switch"])
            self.assertEqual(kr.json()["status"]["mode"], "paper")

            kill_pkt = lws.receive_json()
            self.assertEqual(kill_pkt["type"], "kill_switch")
            self.assertTrue(kill_pkt["kill_switch"])

        # While killed, switching to live/auto is blocked even with confirmed=True.
        self.assertEqual(self.client.post("/trading/mode", json={"mode": "auto", "confirmed": True}).status_code, 400)
        # Unconfirmed reset fails; confirmed reset clears kill switch in paper mode.
        self.assertEqual(self.client.post("/trading/kill/reset", json={"confirmed": False}).status_code, 400)
        rr = self.client.post("/trading/kill/reset", json={"confirmed": True})
        self.assertEqual(rr.status_code, 200)
        self.assertFalse(rr.json()["status"]["kill_switch"])
        self.assertEqual(rr.json()["status"]["mode"], "paper")

        audit = self.client.get("/trading/audit").json()["events"]
        events = {e["event"] for e in audit}
        self.assertIn("kill_switch_triggered", events)
        self.assertIn("mode_change_blocked", events)

    def test_ws_origin_check(self):
        for path in ("/ws/trading", "/ws/live"):
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with self.client.websocket_connect(path, headers={"origin": "https://evil.example"}):
                    pass
            self.assertEqual(ctx.exception.code, 1008)

    def test_ws_trading_approval_gate_and_step_limit(self):
        call_msg = SimpleNamespace(
            id="t_wl_1",
            function=SimpleNamespace(
                name="set_watchlist",
                arguments=json.dumps({"symbols": ["NIFTY", "BANKNIFTY"]}),
            ),
        )
        seen = []

        def fake_ask(messages, tools_arg=None, provider=None):
            seen.append((messages, tools_arg))
            if len(seen) % 2 == 1:
                return (
                    DummyMessage(tool_calls=[call_msg]),
                    ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
                )
            return (
                DummyMessage(content="Done."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.object(main, "ask", side_effect=fake_ask), patch.object(
            tb, "recall_trading_notes", return_value=""
        ), patch.object(main, "run_agent_loop", wraps=main.run_agent_loop) as mock_loop:
            with self.client.websocket_connect("/ws/trading", headers={"origin": "http://localhost:8000"}) as ws:
                self.assertEqual(ws.receive_json()["type"], "status")

                # 1) Deny set_watchlist -> watchlist unchanged
                ws.send_json({"text": "add BANKNIFTY to watchlist"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        self.assertEqual(pkt["tool"], "set_watchlist")
                        ws.send_json({"approved": False})
                    if pkt["type"] == "message":
                        break
                self.assertEqual(tb.get_watchlist(), ["NIFTY"])
                self.assertEqual(mock_loop.call_args.kwargs["step_limit"], 5)
                self.assertEqual(mock_loop.call_args.kwargs["tools"], tb.TRADING_TOOLS)

                # 2) Approve set_watchlist -> watchlist updated
                ws.send_json({"text": "add BANKNIFTY to watchlist"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        ws.send_json({"approved": True})
                    if pkt["type"] == "message":
                        break
                self.assertEqual(tb.get_watchlist(), ["NIFTY", "BANKNIFTY"])

        # Confirm Trading chat never leaked into Jessi main history.
        self.assertEqual(memory.history(10), [])
        self.assertGreaterEqual(len(tb.trading_history(10)), 2)


if __name__ == "__main__":
    unittest.main()
