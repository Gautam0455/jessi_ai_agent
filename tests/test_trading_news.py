import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import news, scanner, trading_brain as tb

_SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test</title>
  <item>
    <title>RBI keeps repo rate unchanged; NIFTY 50 reacts sharply</title>
    <description><![CDATA[<b>Macro</b> policy update]]></description>
    <link>https://example.com/rbi-nifty</link>
    <pubDate>Sun, 20 Dec 2026 08:30:00 +0530</pubDate>
  </item>
  <item>
    <title>HDFC Bank earnings preview ahead of results</title>
    <description>Quarterly results due</description>
    <link>https://example.com/hdfc-results</link>
    <pubDate>Sun, 20 Dec 2026 08:00:00 +0530</pubDate>
  </item>
  <item>
    <title>Routine midcap corporate update</title>
    <description>Board meeting note</description>
    <link>https://example.com/routine</link>
    <pubDate>Sun, 20 Dec 2026 07:00:00 +0530</pubDate>
  </item>
</channel></rss>"""


class TradingNewsTests(unittest.TestCase):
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
        news.init_news_db()

    def tearDown(self):
        scanner.stop_scanner()
        self.mem_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_parse_classify_dedupe_and_context(self):
        self.assertEqual(news.classify_news_impact("RBI rate hike shocks NIFTY"), "HIGH")
        self.assertEqual(news.classify_news_impact("HDFC earnings preview"), "MEDIUM")
        self.assertEqual(news.classify_news_impact("Routine board meeting"), "NORMAL")

        res1 = news.refresh_daily_news(
            feeds=[("MockRSS", "https://example.com/rss")],
            fetcher=lambda _url: _SAMPLE_RSS,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["added"], 3)
        self.assertEqual(res1["high_impact_added"], 1)

        # Re-run must deduplicate cleanly
        res2 = news.refresh_daily_news(
            feeds=[("MockRSS", "https://example.com/rss")],
            fetcher=lambda _url: _SAMPLE_RSS,
        )
        self.assertEqual(res2["added"], 0)

        # HIGH impact sorted first
        rows = news.get_latest_news(limit=10)
        self.assertEqual(rows[0]["impact"], "HIGH")
        self.assertIn("RBI", rows[0]["title"])
        # HTML tags stripped
        self.assertNotIn("<b>", rows[0]["summary"])

        # Prompt context explicitly warns headlines are untrusted data
        ctx = news.format_news_context(limit=3)
        self.assertIn("UNTRUSTED EXTERNAL DATA", ctx)
        self.assertIn("[HIGH]", ctx)

        # Tool isolation: only in TRADING_TOOLS, never in Jessi TOOLS
        self.assertIn("get_latest_market_news", tb.TRADING_TOOL_NAMES)
        self.assertNotIn("get_latest_market_news", {t["function"]["name"] for t in tools.TOOLS})

        # API & scheduler expose 08:45 IST news check job
        scanner.start_scanner()
        st = scanner.scanner_status()
        self.assertTrue(st["running"])
        self.assertIn("08:45", st["news_schedule"])
        self.assertIsNotNone(st["news_next_run"])

        client = TestClient(main.app)
        resp = client.get("/trading/news?limit=10")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["news"]), 3)


if __name__ == "__main__":
    unittest.main()
