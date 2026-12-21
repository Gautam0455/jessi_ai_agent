import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
from server.trading import report, scanner, trading_brain as tb


def _sample_analysis(symbol="NIFTY", last_close=25800.0):
    return {
        "symbol": symbol,
        "timeframe": "15m",
        "last_close": last_close,
        "trend": "bullish",
        "rsi_14": 62.5,
        "ema": {"20": 25750.0, "50": 25680.0, "200": 25400.0},
        "sma": {"20": 25740.0, "50": 25670.0, "200": 25390.0},
        "macd": {"line": 25.0, "signal": 18.0, "histogram": 7.0},
        "bollinger": {"upper": 25900.0, "middle": 25740.0, "lower": 25580.0, "width_pct": 1.24},
        "atr_14": 40.0,
        "levels": {"support": [25720.0], "resistance": [25880.0]},
        "breakout": {"signal": "bullish_breakout", "level": 25790.0, "volume_confirmed": True},
        "patterns": {"candlestick": [{"name": "bullish_engulfing", "bias": "bullish"}], "chart": []},
        "chart_url": "/chart/NIFTY_15m_test.png",
    }


class TradingStep5Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_file = os.path.join(self._tmp.name, "test.db")
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
                "TRADING_SCANNER_ENABLED": "true",
            },
        )
        self.env_patch.start()
        self.mem_patch = patch.object(memory, "DB", self.db_file)
        self.mem_patch.start()
        memory.init_db()
        tb.init_trading_db()
        report.init_reports_db()

    def tearDown(self):
        scanner.stop_scanner()
        self.mem_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_no_setup_without_valid_price_and_stop_loss(self):
        self.assertIsNone(report.build_setup_summary({"symbol": "NIFTY", "last_close": None}))
        self.assertIsNone(report.build_setup_summary({"symbol": "NIFTY", "last_close": 0}))

        setup = report.build_setup_summary(_sample_analysis())
        self.assertIsNotNone(setup)
        self.assertLess(setup["stop_loss"], setup["entry"])
        self.assertGreater(setup["target"], setup["entry"])
        self.assertGreaterEqual(setup["qty_at_1pct_risk"], 1)

        code_txt = report.format_code_report(setup)
        for field in (
            "SYMBOL:",
            "Trend:",
            "Setup / Entry idea:",
            "Stop-loss:",
            "Target:",
            "Risk:Reward:",
            "Qty at 1% risk:",
            "Why (indicators+pattern):",
            "Invalidation level:",
            "Backtest stats:",
            "Confidence:",
            "nothing is guaranteed",
        ):
            self.assertIn(field, code_txt)

    def test_rate_limiter_dedupe_and_hourly_cap(self):
        lim = report.ReportRateLimiter(max_per_hour=2, dedupe_window_s=600)
        self.assertEqual(lim.allow("NIFTY:15m:breakout", now=1000.0), (True, "ok"))
        # Duplicate inside dedupe window blocked
        self.assertEqual(lim.allow("NIFTY:15m:breakout", now=1100.0), (False, "deduped"))
        # Second distinct key allowed
        self.assertEqual(lim.allow("BANKNIFTY:15m:breakout", now=1200.0), (True, "ok"))
        # Third key hits hourly cap
        self.assertEqual(lim.allow("RELIANCE:15m:breakout", now=1300.0), (False, "hourly_rate_limit"))
        # After 1 hour, cap clears
        self.assertEqual(lim.allow("RELIANCE:15m:breakout", now=4700.0), (True, "ok"))

    def test_llm_fallback_and_success(self):
        lim = report.ReportRateLimiter(max_per_hour=5)
        analysis = _sample_analysis()

        def failing_ask(msgs, tools=None, provider=None):
            raise RuntimeError("All providers down")

        with patch.object(report, "search_knowledge", return_value=[]):
            card_fb = report.generate_report(
                analysis,
                trigger_key="fb_test",
                ask_fn=failing_ask,
                limiter=lim,
                persist=True,
            )
        self.assertFalse(card_fb["llm_used"])
        self.assertEqual(card_fb["fallback_reason"], "llm_error")
        self.assertIn("Stop-loss:", card_fb["report_text"])
        self.assertEqual(len(report.get_reports(10)), 1)

        sl = card_fb["setup"]["stop_loss"]

        def ok_ask(msgs, tools=None, provider=None):
            return (
                SimpleNamespace(
                    content=(
                        f"NIFTY | Bullish | Breakout near 25800.0 | Stop-loss: {sl} | "
                        "Target: 25920.0 | R:R 1:2.0 | Markets are uncertain and nothing is guaranteed."
                    )
                ),
                ("mock", "", "mock"),
            )

        with patch.object(report, "search_knowledge", return_value=[{"source": "trading_syllabus.md", "text": "Always use stop-loss."}]):
            card_ok = report.generate_report(
                analysis,
                trigger_key="ok_test",
                ask_fn=ok_ask,
                limiter=lim,
                persist=True,
            )
        self.assertTrue(card_ok["llm_used"])
        self.assertIn(str(sl), card_ok["report_text"])

    def test_scanner_persist_api_and_apscheduler(self):
        pushed = []
        with patch.object(scanner, "run_symbol_analysis", return_value=_sample_analysis()), patch.object(
            scanner, "fetch_ohlcv", return_value=[]
        ), patch.object(report, "search_knowledge", return_value=[]):
            cards = scanner.scan_watchlist(
                timeframe="1d",
                use_llm=False,
                on_report=lambda c: pushed.append(c),
                symbols=["NIFTY"],
            )
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(pushed), 1)

        started = scanner.start_scanner()
        self.assertTrue(started)
        st = scanner.scanner_status()
        self.assertTrue(st["running"])
        self.assertIn("15:45", st["schedule"])
        self.assertIsNotNone(st["next_run"])

        client = TestClient(main.app)
        resp = client.get("/trading/reports?limit=10")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["reports"]), 1)
        self.assertEqual(data["reports"][0]["chart_url"], "/chart/NIFTY_15m_test.png")


if __name__ == "__main__":
    unittest.main()
