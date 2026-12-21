import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import backtest, journal, trading_brain as tb
from server.trading.broker.base import calculate_indian_charges
from server.trading.broker.paper import PaperBroker


def _make_wave_ohlcv(n: int = 360) -> pd.DataFrame:
    ts = pd.date_range("2025-01-01", periods=n, freq="1D").strftime("%Y-%m-%d %H:%M:%S")
    closes = [22000.0 + i * 8.0 + np.sin(i / 7.0) * 350.0 for i in range(n)]
    opens = [closes[0]] + closes[:-1]
    highs = [max(o, c) + 80.0 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 80.0 for o, c in zip(opens, closes)]
    vols = [10000.0] * n
    return pd.DataFrame(
        {"ts": ts, "open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}
    )


class TradingStep4Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_file = os.path.join(self._tmp.name, "test.db")
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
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

    def test_indian_charges_calculation(self):
        buy = calculate_indian_charges(price=100.0, qty=50, side="BUY", segment="options")
        sell = calculate_indian_charges(price=120.0, qty=50, side="SELL", segment="options")
        self.assertEqual(buy["stt"], 0.0)
        self.assertGreater(buy["stamp_duty"], 0.0)
        self.assertGreater(sell["stt"], 0.0)
        self.assertGreater(buy["gst"], 0.0)
        self.assertGreater(sell["total"], buy["total"])

    def test_backtest_all_strategies_oos_and_approval_gate(self):
        df = _make_wave_ohlcv(360)
        for strat in backtest.STRATEGIES:
            res = backtest.run_backtest(df, "NIFTY", strategy=strat, timeframe="1d")
            self.assertNotIn("error", res)
            self.assertEqual(res["strategy"], strat)
            for block in ("full", "in_sample", "out_of_sample"):
                b = res[block]
                for key in (
                    "trades_count",
                    "win_rate_pct",
                    "avg_r",
                    "max_drawdown_pct",
                    "cagr_pct",
                    "buy_and_hold_pct",
                    "total_charges",
                ):
                    self.assertIn(key, b)
            self.assertIsInstance(res["approved_for_auto"], bool)

        # Impossible threshold must reject auto approval
        strict = backtest.run_backtest(
            df, "NIFTY", strategy="sma_crossover", thresholds={"min_trades": 9999}
        )
        self.assertFalse(strict["approved_for_auto"])
        self.assertIn("min 9999", strict["approval_notes"])

    def test_journal_isolation_and_weekly_review_flags(self):
        p_id = journal.log_trade(
            "paper", "NIFTY", "BUY", entry=100.0, stop=90.0, qty=10, strategy="sma_crossover", emotion_note="FOMO chased"
        )
        l_id = journal.log_trade(
            "live", "NIFTY", "BUY", entry=200.0, stop=190.0, qty=10, strategy="manual", emotion_note="calm"
        )
        self.assertEqual(len(journal.get_trades("paper")), 1)
        self.assertEqual(len(journal.get_trades("live")), 1)
        self.assertEqual(journal.get_trades("paper")[0]["id"], p_id)
        self.assertEqual(journal.get_trades("live")[0]["id"], l_id)

        # Close losing paper trade, then open a revenge trade immediately
        closed = journal.close_trade("paper", p_id, exit_price=80.0, exit_charges=20.0)
        self.assertEqual(closed["status"], "CLOSED")
        self.assertLess(closed["result_pnl"], 0)
        self.assertLess(closed["result_r"], -1.5)

        journal.log_trade(
            "paper", "NIFTY", "BUY", entry=85.0, stop=75.0, qty=10, strategy="manual", emotion_note="revenge recover"
        )
        rev = journal.weekly_review("paper", days=7)
        self.assertEqual(rev["total_trades"], 2)
        self.assertEqual(rev["closed_trades"], 1)
        self.assertEqual(rev["open_trades"], 1)
        self.assertGreaterEqual(len(rev["fomo_flags"]), 1)
        self.assertGreaterEqual(len(rev["revenge_flags"]), 1)
        self.assertGreaterEqual(len(rev["mistakes"]), 1)

    def test_paper_broker_orders_idempotency_sl_funds_and_api(self):
        pb = PaperBroker(
            starting_capital=100000.0,
            slippage_bps=10.0,
            quote_provider=lambda s: {"symbol": s, "ltp": 150.0},
        )
        # Mandatory stop-loss check
        bad = pb.place_order("NIFTY", "BUY", qty=10, stop_loss=0)
        self.assertFalse(bad["ok"])

        # BUY SL must be below fill price
        bad_sl = pb.place_order("NIFTY", "BUY", qty=10, price=150.0, stop_loss=160.0)
        self.assertFalse(bad_sl["ok"])

        # Valid order with idempotency key
        ok = pb.place_order(
            "NIFTY",
            "BUY",
            qty=10,
            price=150.0,
            stop_loss=135.0,
            target=180.0,
            idempotency_key="idem-1",
        )
        self.assertTrue(ok["ok"])
        self.assertGreater(ok["fill_price"], 150.0)  # BUY slippage applied
        self.assertEqual(len(pb.positions()), 1)

        # Duplicate idempotency key rejected
        dup = pb.place_order(
            "NIFTY", "BUY", qty=10, price=150.0, stop_loss=135.0, idempotency_key="idem-1"
        )
        self.assertFalse(dup["ok"])
        self.assertTrue(dup["duplicate"])

        # Close position updates funds
        cl = pb.close_position(ok["trade_id"], exit_price=180.0)
        self.assertTrue(cl["ok"])
        self.assertEqual(len(pb.positions()), 0)
        self.assertGreater(pb.funds()["realized_pnl"], 0)

        # REST endpoints work
        client = TestClient(main.app)
        self.assertEqual(client.get("/trading/journal?mode=paper").status_code, 200)
        self.assertEqual(client.get("/trading/journal/review?mode=paper&days=7").status_code, 200)
        self.assertEqual(
            client.post("/trading/paper/order", json={"symbol": "NIFTY", "side": "BUY", "qty": 5, "price": 100, "stop_loss": 0}).status_code,
            400,
        )

    def test_step4_tools_isolation_and_approvals(self):
        jessi_names = {t["function"]["name"] for t in tools.TOOLS}
        for name in ("run_backtest", "paper_order", "close_paper_trade", "get_paper_positions", "get_journal_review"):
            self.assertIn(name, tb.TRADING_TOOL_NAMES)
            self.assertNotIn(name, jessi_names)
        self.assertIn("paper_order", tb.TRADING_TOOLS_NEEDING_APPROVAL)
        self.assertIn("close_paper_trade", tb.TRADING_TOOLS_NEEDING_APPROVAL)
        self.assertNotIn("run_backtest", tb.TRADING_TOOLS_NEEDING_APPROVAL)


if __name__ == "__main__":
    unittest.main()
