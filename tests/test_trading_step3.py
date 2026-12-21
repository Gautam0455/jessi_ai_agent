import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import analysis, chart, data, patterns, trading_brain as tb


def _make_ohlcv(closes: list[float], vols: list[float] | None = None, spread: float = 10.0) -> pd.DataFrame:
    n = len(closes)
    ts = pd.date_range("2026-01-01 09:15:00", periods=n, freq="15min").strftime("%Y-%m-%d %H:%M:%S")
    opens = [closes[0]] + closes[:-1]
    highs = [max(o, c) + spread for o, c in zip(opens, closes)]
    lows = [min(o, c) - spread for o, c in zip(opens, closes)]
    if vols is None:
        vols = [1000.0] * n
    return pd.DataFrame(
        {"ts": ts, "open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}
    )


class TradingStep3Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_file = os.path.join(self._tmp.name, "test.db")
        self.chart_dir = Path(self._tmp.name) / "charts"
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
                "TRADING_CHARTS_DIR": str(self.chart_dir),
            },
        )
        self.env_patch.start()
        self.mem_patch = patch.object(memory, "DB", self.db_file)
        self.mem_patch.start()
        memory.init_db()
        tb.init_trading_db()
        data.init_ohlcv_cache()

    def tearDown(self):
        self.mem_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_symbol_mapping_and_sqlite_cache(self):
        self.assertEqual(data.to_yfinance_symbol("NIFTY"), "^NSEI")
        self.assertEqual(data.to_yfinance_symbol("NIFTY 50"), "^NSEI")
        self.assertEqual(data.to_yfinance_symbol("RELIANCE"), "RELIANCE.NS")
        self.assertEqual(data.to_yfinance_symbol("BANKNIFTY"), "^NSEBANK")

        sample = _make_ohlcv([24000 + i * 5 for i in range(40)])
        data._save_cached("NIFTY", "15m", sample)
        cached = data._load_cached("NIFTY", "15m", ttl_s=300)
        self.assertEqual(len(cached), 40)
        self.assertEqual(float(cached["close"].iloc[-1]), 24195.0)

        # YFinanceDataSource serves from cache without hitting network
        ds = data.YFinanceDataSource(use_cache=True)
        with patch("yfinance.download") as mock_dl:
            got = ds.get_historical("NIFTY", timeframe="15m")
            mock_dl.assert_not_called()
            self.assertEqual(len(got), 40)

    def test_analysis_indicators_trend_sr_breakout_and_incremental_speed(self):
        # 220 rising bars + strong breakout candle with high volume
        closes = [23000.0 + i * 8.0 for i in range(219)] + [24950.0]
        vols = [1000.0] * 219 + [3000.0]
        df = _make_ohlcv(closes, vols=vols, spread=5.0)
        res = analysis.analyze_ohlcv(df, "NIFTY", timeframe="15m")

        for k in ("sma", "ema", "rsi_14", "macd", "bollinger", "atr_14", "trend", "levels", "breakout"):
            self.assertIn(k, res)
        self.assertIsNotNone(res["sma"]["200"])
        self.assertIsNotNone(res["ema"]["200"])
        self.assertGreater(res["rsi_14"], 70.0)
        self.assertEqual(res["trend"], "bullish")
        self.assertEqual(res["breakout"]["signal"], "bullish_breakout")
        self.assertTrue(res["breakout"]["volume_confirmed"])

        # Incremental update benchmark: must finish in milliseconds
        inc = analysis.IncrementalAnalyzer("NIFTY", "15m")
        inc.seed(df.iloc[:-1])
        t0 = time.perf_counter()
        upd = inc.update(
            {
                "ts": "2026-02-01 09:30:00",
                "open": 24750.0,
                "high": 24960.0,
                "low": 24740.0,
                "close": 24950.0,
                "volume": 3000.0,
            }
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0)
        self.assertEqual(upd["trend"], "bullish")
        self.assertAlmostEqual(upd["ema"]["20"], res["ema"]["20"], delta=5.0)

    def test_candlestick_and_chart_patterns(self):
        # Hammer
        hammer_df = pd.DataFrame(
            [
                {"ts": "1", "open": 110, "high": 111, "low": 100, "close": 102, "volume": 100},
                {"ts": "2", "open": 101, "high": 102, "low": 88, "close": 101.8, "volume": 150},
            ]
        )
        names = {p["name"] for p in patterns.detect_candlestick_patterns(hammer_df)}
        self.assertIn("hammer", names)

        # Bullish engulfing
        eng_df = pd.DataFrame(
            [
                {"ts": "1", "open": 105, "high": 106, "low": 100, "close": 101, "volume": 100},
                {"ts": "2", "open": 100, "high": 110, "low": 99, "close": 109, "volume": 180},
            ]
        )
        names = {p["name"] for p in patterns.detect_candlestick_patterns(eng_df)}
        self.assertIn("bullish_engulfing", names)

        # Doji + Inside bar
        doji_df = pd.DataFrame(
            [
                {"ts": "1", "open": 100, "high": 112, "low": 95, "close": 110, "volume": 100},
                {"ts": "2", "open": 103, "high": 108, "low": 98, "close": 103.2, "volume": 100},
            ]
        )
        names = {p["name"] for p in patterns.detect_candlestick_patterns(doji_df)}
        self.assertIn("doji", names)
        self.assertIn("inside_bar", names)

        # Range breakout
        box_closes = [100.0 + (i % 2) for i in range(25)] + [120.0]
        box_df = _make_ohlcv(box_closes, spread=1.0)
        cnames = {p["name"] for p in patterns.detect_chart_patterns(box_df)}
        self.assertIn("range_breakout", cnames)

    def test_chart_render_endpoint_and_path_traversal_block(self):
        df = _make_ohlcv([24000.0 + np.sin(i / 4.0) * 80.0 + i * 2.0 for i in range(60)])
        summary = analysis.analyze_ohlcv(df, "NIFTY", timeframe="15m")
        info = chart.render_candlestick_chart(df, "NIFTY", "15m", analysis=summary)
        self.assertTrue(Path(info["path"]).is_file())
        self.assertTrue(info["url"].startswith("/chart/"))
        self.assertTrue(info["url"].endswith(".png"))

        # Path traversal must be rejected
        self.assertIsNone(chart.safe_chart_path("../.env"))
        self.assertIsNone(chart.safe_chart_path("..\\jessi_memory.db"))
        self.assertIsNone(chart.safe_chart_path("sub/evil.png"))

        client = TestClient(main.app)
        r = client.get(info["url"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/png")
        self.assertTrue(r.content.startswith(b"\x89PNG"))

        self.assertEqual(client.get("/chart/nonexistent_chart_xyz.png").status_code, 404)

    def test_analyze_symbol_json_only_and_isolation(self):
        # Tool must live only in TRADING_TOOLS, never in Jessi TOOLS
        self.assertIn("analyze_symbol", tb.TRADING_TOOL_NAMES)
        self.assertNotIn("analyze_symbol", tb.TRADING_TOOLS_NEEDING_APPROVAL)
        self.assertNotIn("analyze_symbol", {t["function"]["name"] for t in tools.TOOLS})

        df = _make_ohlcv([24000.0 + i * 4.0 for i in range(60)])
        with patch.object(tb, "fetch_ohlcv", return_value=df):
            raw = tb.run_trading_tool("analyze_symbol", {"symbol": "NIFTY", "timeframe": "15m"})
        parsed = json.loads(raw)
        self.assertEqual(parsed["symbol"], "NIFTY")
        self.assertIn("chart_url", parsed)
        self.assertNotIn("image_b64", parsed)
        self.assertIn("patterns", parsed)


if __name__ == "__main__":
    unittest.main()
