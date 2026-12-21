import os
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
from server.trading import journal, live, trading_brain as tb


class TradingStep6Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_file = os.path.join(self._tmp.name, "test.db")
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
                "TRADING_STALE_FEED_SECONDS": "5",
                "ANGEL_API_KEY": "",
                "ANGEL_CLIENT_CODE": "",
                "ANGEL_PIN": "",
                "ANGEL_TOTP_SECRET": "",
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

    def test_market_hours_ist_and_holidays(self):
        # Mon 2026-12-21 10:30 IST -> OPEN
        self.assertTrue(live.is_market_open(datetime(2026, 12, 21, 10, 30, tzinfo=live.IST)))
        # Before open 09:00 IST -> CLOSED
        self.assertFalse(live.is_market_open(datetime(2026, 12, 21, 9, 0, tzinfo=live.IST)))
        # After close 15:35 IST -> CLOSED
        self.assertFalse(live.is_market_open(datetime(2026, 12, 21, 15, 35, tzinfo=live.IST)))
        # Sunday -> CLOSED
        self.assertFalse(live.is_market_open(datetime(2026, 12, 20, 11, 0, tzinfo=live.IST)))
        # Republic Day holiday -> CLOSED
        self.assertFalse(live.is_market_open(datetime(2026, 1, 26, 11, 0, tzinfo=live.IST)))

    def test_candle_builder_1m_5m_15m(self):
        cb = live.CandleBuilder(("1m", "5m", "15m"))
        base = datetime(2026, 12, 21, 9, 15, 5, tzinfo=live.IST).timestamp()
        self.assertEqual(cb.on_tick("NIFTY", 25800.0, volume=10, epoch_s=base), [])
        self.assertEqual(cb.on_tick("NIFTY", 25820.0, volume=15, epoch_s=base + 20), [])
        # Roll into 09:16 -> 1m closes!
        closed = cb.on_tick("NIFTY", 25810.0, volume=5, epoch_s=base + 65)
        self.assertEqual([tf for tf, _ in closed], ["1m"])
        c1 = closed[0][1]
        self.assertEqual(c1["open"], 25800.0)
        self.assertEqual(c1["high"], 25820.0)
        self.assertEqual(c1["low"], 25800.0)
        self.assertEqual(c1["close"], 25820.0)
        self.assertEqual(c1["volume"], 25.0)
        # Roll into 09:20 -> 1m & 5m close!
        closed5 = cb.on_tick("NIFTY", 25830.0, volume=10, epoch_s=base + 305)
        self.assertEqual({tf for tf, _ in closed5}, {"1m", "5m"})

    def test_reconnect_backoff_and_watchlist_cap(self):
        self.assertEqual(live.reconnect_delay(0, base=2.0, cap=60.0), 2.0)
        self.assertEqual(live.reconnect_delay(1, base=2.0, cap=60.0), 4.0)
        self.assertEqual(live.reconnect_delay(10, base=2.0, cap=60.0), 60.0)

        mgr = live.LiveFeedManager()
        many = [f"SYM{i}" for i in range(20)]
        self.assertEqual(len(mgr.get_subscription_symbols(many)), 10)

    def test_stale_detection_and_code_only_alerts(self):
        stale_called = {"n": 0}
        alerts_seen = []
        mgr = live.LiveFeedManager(
            on_alert=lambda a: alerts_seen.append(a),
            on_stale=lambda: stale_called.__setitem__("n", stale_called["n"] + 1),
        )
        mgr.set_key_levels("NIFTY", [25850.0])

        # First tick -> connected
        mgr.ingest_tick("NIFTY", 25800.0)
        self.assertEqual(mgr.get_status()["feed_status"], "connected")

        # Cross above 25850 -> instant level_break_up alert (zero LLM!)
        res = mgr.ingest_tick("NIFTY", 25860.0)
        self.assertTrue(any(a["kind"] == "level_break_up" for a in res["alerts"]))

        # Open paper position SL touch check
        tid = journal.log_trade("paper", "NIFTY", "BUY", entry=25860.0, stop=25800.0, target=25950.0, qty=10)
        sl_alerts = live.evaluate_code_alerts("NIFTY", 25795.0)
        self.assertTrue(any(a["kind"] == "stop_loss_touch" and a["trade_id"] == tid for a in sl_alerts))

        # Breakout + volume check on candles
        closes = [100.0] * 21 + [120.0]
        df = pd.DataFrame(
            {
                "ts": [str(i) for i in range(22)],
                "open": closes,
                "high": [c + 1.0 for c in closes],
                "low": [c - 1.0 for c in closes],
                "close": closes,
                "volume": [100.0] * 21 + [300.0],
            }
        )
        bo_alerts = live.evaluate_code_alerts("NIFTY", 120.0, candles_df=df, open_positions=[])
        self.assertTrue(any(a["kind"] == "bullish_breakout" and a["volume_confirmed"] for a in bo_alerts))

        # Stale check after > threshold seconds
        future_mono = time.monotonic() + 10.0
        self.assertTrue(mgr.check_stale(now_mono=future_mono))
        self.assertEqual(mgr.get_status()["feed_status"], "stale")
        self.assertEqual(stale_called["n"], 1)
        self.assertTrue(any(a["kind"] == "feed_stale" for a in alerts_seen))

        # Fresh tick clears stale status
        mgr.ingest_tick("NIFTY", 25865.0)
        self.assertEqual(mgr.get_status()["feed_status"], "connected")

    def test_missing_creds_safe_and_live_endpoints(self):
        mgr = live.LiveFeedManager()
        ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertIn("ANGEL_API_KEY", msg)
        st = mgr.get_status()
        self.assertFalse(st["credentials_configured"])
        # Ensure no secret field leaks
        for forbidden in ("ANGEL_PIN", "ANGEL_TOTP_SECRET", "jwt_token", "feed_token"):
            self.assertNotIn(forbidden, st)

        client = TestClient(main.app)
        self.assertEqual(client.get("/trading/live/status").status_code, 200)
        self.assertEqual(client.post("/trading/live/stop").status_code, 200)


if __name__ == "__main__":
    unittest.main()
