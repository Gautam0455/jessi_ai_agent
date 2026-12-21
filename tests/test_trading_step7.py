import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import journal, trading_brain as tb
from server.trading.broker import angel_one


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


class TradingStep7Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_file = os.path.join(self._tmp.name, "test.db")
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
                "ANGEL_API_KEY": "SECRET_KEY_12345",
                "ANGEL_CLIENT_CODE": "CL9999",
                "ANGEL_PIN": "4321",
                "ANGEL_TOTP_SECRET": "TOTPSECRET999",
            },
        )
        self.env_patch.start()
        self.mem_patch = patch.object(memory, "DB", self.db_file)
        self.mem_patch.start()
        memory.init_db()
        tb.init_trading_db()
        journal.init_journal_db()

    def tearDown(self):
        self.mem_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def _mock_smart(self):
        m = MagicMock()
        m.searchScrip.return_value = {"status": True, "data": [{"tradingsymbol": "NIFTY26DEC25800CE", "symboltoken": "49001"}]}
        m.ltpData.return_value = {"status": True, "data": {"ltp": 152.5}}
        m.rmsLimit.return_value = {"status": True, "data": {"availablecash": "50000", "net": "50000", "utiliseddebits": "0"}}
        m.position.return_value = {"status": True, "data": [{"tradingsymbol": "NIFTY26DEC25800CE", "netqty": "75"}]}
        m.placeOrderFullResponse.return_value = {"status": True, "data": {"orderid": "AO-10001"}}
        m.cancelOrder.return_value = {"status": True, "message": "SUCCESS"}
        m.orderBook.return_value = {"status": True, "data": [{"orderid": "AO-10002", "status": "open", "variety": "NORMAL"}]}
        return m

    def test_angel_one_adapter_orders_redaction_and_cancel_all(self):
        mock_smart = self._mock_smart()
        broker = angel_one.AngelOneBroker(smart_client=mock_smart, min_order_interval_s=0.0)
        broker._login_date = "injected"

        # Quote / funds / positions
        q = broker.quote("NIFTY26DEC25800CE", exchange="NFO")
        self.assertEqual(q["ltp"], 152.5)
        self.assertEqual(q["symboltoken"], "49001")
        self.assertTrue(broker.funds()["ok"])
        self.assertEqual(len(broker.positions()), 1)

        # Mandatory stop-loss check
        bad = broker.place_order("NIFTY26DEC25800CE", "BUY", qty=75, price=150.0, stop_loss=0)
        self.assertFalse(bad["ok"])
        mock_smart.placeOrderFullResponse.assert_not_called()

        # Valid order
        ok = broker.place_order(
            "NIFTY26DEC25800CE",
            "BUY",
            qty=75,
            order_type="LIMIT",
            price=150.0,
            stop_loss=120.0,
            target=210.0,
            idempotency_key="ao-idem-1",
            exchange="NFO",
            symboltoken="49001",
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["order_id"], "AO-10001")
        sent_params = mock_smart.placeOrderFullResponse.call_args[0][0]
        self.assertEqual(sent_params["exchange"], "NFO")
        self.assertEqual(sent_params["tradingsymbol"], "NIFTY26DEC25800CE")
        self.assertEqual(sent_params["symboltoken"], "49001")
        self.assertEqual(sent_params["transactiontype"], "BUY")
        self.assertEqual(sent_params["quantity"], "75")
        self.assertEqual(sent_params["price"], "150.00")

        # Duplicate blocked
        dup = broker.place_order(
            "NIFTY26DEC25800CE", "BUY", qty=75, price=150.0, stop_loss=120.0, idempotency_key="ao-idem-1"
        )
        self.assertFalse(dup["ok"])
        self.assertTrue(dup["duplicate"])

        # Cancel all open orders works
        cs = broker.cancel_all_open_orders()
        self.assertEqual(cs["cancelled"], ["AO-10002"])

        # Redaction never leaks secrets
        redacted = angel_one._redact("bad key SECRET_KEY_12345 user CL9999 pin 4321 totp TOTPSECRET999")
        for sec in ("SECRET_KEY_12345", "CL9999", "4321", "TOTPSECRET999"):
            self.assertNotIn(sec, redacted)

    def test_manual_live_card_validation_and_ws_approval_execution(self):
        # Blocked in paper mode
        ok, msg, _ = tb.build_validated_live_order_card(
            {"symbol": "NIFTY26DEC25800CE", "side": "BUY", "qty": 75, "price": 150, "stop_loss": 120}
        )
        self.assertFalse(ok)
        self.assertIn("manual_live", msg)

        # Switch to manual_live
        tb.set_trading_mode("manual_live", confirmed=True)

        # Enable F&O & mock market open so we test the Step 7 approval card flow cleanly
        from server.trading import risk
        risk.reset_idempotency_cache_for_tests()
        risk.update_risk_limits({"allow_options_fno": True, "market_hours_only": False}, confirmed=True)

        # Missing stop-loss rejected
        ok2, _, _ = tb.build_validated_live_order_card(
            {"symbol": "NIFTY26DEC25800CE", "side": "BUY", "qty": 75, "price": 150}
        )
        self.assertFalse(ok2)

        # WebSocket Deny -> zero exec calls; Approve -> executes exact card dict
        call_msg = SimpleNamespace(
            id="ml_1",
            function=SimpleNamespace(
                name="propose_live_order",
                arguments=json.dumps(
                    {
                        "symbol": "NIFTY26DEC25800CE",
                        "exchange": "NFO",
                        "side": "BUY",
                        "qty": 75,
                        "order_type": "LIMIT",
                        "price": 150,
                        "stop_loss": 120,
                        "target": 210,
                    }
                ),
            ),
        )
        seen = []

        def fake_ask(messages, tools_arg=None, provider=None):
            seen.append(messages)
            if len(seen) % 2 == 1:
                return (DummyMessage(tool_calls=[call_msg]), ("mock", "", "mock"))
            return (DummyMessage(content="Done."), ("mock", "", "mock"))

        client = TestClient(main.app)
        with patch.object(main, "ask", side_effect=fake_ask), patch.object(
            tb, "recall_trading_notes", return_value=""
        ), patch.object(
            main, "execute_approved_live_order", return_value={"ok": True, "order_id": "AO-999"}
        ) as mock_exec:
            with client.websocket_connect("/ws/trading", headers={"origin": "http://localhost:8000"}) as ws:
                self.assertEqual(ws.receive_json()["type"], "status")

                # 1) Deny -> NOT executed
                ws.send_json({"text": "NIFTY 25800 CE buy karo"})
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        self.assertEqual(pkt["tool"], "live_order")
                        self.assertEqual(pkt["input"]["stop_loss"], 120.0)
                        ws.send_json({"approved": False})
                    if pkt["type"] == "message":
                        break
                mock_exec.assert_not_called()

                # 2) Approve -> executed with exact validated card
                ws.send_json({"text": "NIFTY 25800 CE buy karo"})
                captured_card = None
                while True:
                    pkt = ws.receive_json()
                    if pkt["type"] == "permission_request":
                        captured_card = pkt["input"]
                        ws.send_json({"approved": True})
                    if pkt["type"] == "message":
                        break
                mock_exec.assert_called_once()
                self.assertEqual(mock_exec.call_args[0][0], captured_card)

        # Tool isolation
        self.assertNotIn("propose_live_order", {t["function"]["name"] for t in tools.TOOLS})


if __name__ == "__main__":
    unittest.main()
