import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import kb, trading_brain as tb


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


class TradingStep2KBTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.kb_dir = Path(self._tmp.name) / "knowledge"
        self.kb_dir.mkdir()
        self.chroma_dir = Path(self._tmp.name) / "chroma"
        self.db_file = os.path.join(self._tmp.name, "test.db")
        self.env_patch = patch.dict(
            os.environ,
            {
                "JESSI_DB": self.db_file,
                "TRADING_DB": self.db_file,
                "TRADING_CHROMA_DIR": str(self.chroma_dir),
                "TRADING_KB_DIR": str(self.kb_dir),
            },
        )
        self.env_patch.start()
        self.mem_patch = patch.object(memory, "DB", self.db_file)
        self.mem_patch.start()
        # Reset cached collection handle between tests
        kb._kb_col = None
        kb._kb_path_loaded = ""
        memory.init_db()
        tb.init_trading_db()

    def tearDown(self):
        kb._kb_col = None
        kb._kb_path_loaded = ""
        self.mem_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_chunk_text_size_and_overlap(self):
        self.assertEqual(kb.chunk_text("   "), [])
        text = "A" * 2000
        chunks = kb.chunk_text(text, chunk_size=900, overlap=150)
        # step = 750 -> [0:900], [750:1650], [1500:2000]
        self.assertEqual(len(chunks), 3)
        self.assertEqual(len(chunks[0]), 900)
        self.assertEqual(len(chunks[1]), 900)
        self.assertEqual(len(chunks[2]), 500)

        # Verify exact overlap using unique indexed characters
        sample = "".join(str(i % 10) for i in range(1800))
        ov_chunks = kb.chunk_text(sample, chunk_size=900, overlap=150)
        self.assertEqual(ov_chunks[0][-150:], ov_chunks[1][:150])

    def test_extract_pdf_txt_md(self):
        md = self.kb_dir / "notes.md"
        txt = self.kb_dir / "rules.txt"
        pdf = self.kb_dir / "sample.pdf"
        md.write_text("# Options\nTheta decay hurts option buyers near expiry.", encoding="utf-8")
        txt.write_text("Always place a stop-loss before entering a trade.", encoding="utf-8")
        pdf.write_bytes(b"%PDF-1.4 dummy")

        self.assertIn("Theta decay", kb.extract_text_from_file(md))
        self.assertIn("stop-loss", kb.extract_text_from_file(txt))

        fake_page = SimpleNamespace(extract_text=lambda: "SEBI static IP rule for algo orders.")
        with patch("pypdf.PdfReader", return_value=SimpleNamespace(pages=[fake_page])):
            self.assertIn("SEBI static IP", kb.extract_text_from_file(pdf))

    def test_tool_isolation_and_no_approval_needed(self):
        self.assertIn("search_knowledge", tb.TRADING_TOOL_NAMES)
        self.assertNotIn("search_knowledge", tb.TRADING_TOOLS_NEEDING_APPROVAL)
        jessi_names = {t["function"]["name"] for t in tools.TOOLS}
        self.assertNotIn("search_knowledge", jessi_names)

    def test_real_kb_ingest_skip_delete_and_search_top4(self):
        (self.kb_dir / "alpha.md").write_text(
            ("RSI 14 measures momentum and overbought oversold zones. " * 30), encoding="utf-8"
        )
        (self.kb_dir / "beta.txt").write_text(
            ("NIFTY 50 options theta decay accelerates near expiry day. " * 30), encoding="utf-8"
        )

        # First ingest indexes both files
        res1 = kb.ingest_knowledge(self.kb_dir)
        self.assertEqual(res1["collection"], "trading_kb")
        self.assertEqual(res1["chunk_size"], 900)
        self.assertEqual(res1["overlap"], 150)
        self.assertEqual(res1["ingested_files"], 2)
        self.assertEqual(res1["skipped_files"], 0)
        self.assertGreaterEqual(res1["total_chunks"], 4)

        # Re-run skips unchanged files
        res2 = kb.ingest_knowledge(self.kb_dir)
        self.assertEqual(res2["ingested_files"], 0)
        self.assertEqual(res2["skipped_files"], 2)

        # Search returns top 4 chunks with source metadata
        hits = kb.search_knowledge("theta decay in NIFTY options", n_results=4)
        self.assertEqual(len(hits), 4)
        self.assertTrue(all("source" in h and h["source"] for h in hits))
        self.assertEqual(hits[0]["source"], "beta.txt")

        # Deleting a file removes its chunks
        (self.kb_dir / "alpha.md").unlink()
        res3 = kb.ingest_knowledge(self.kb_dir)
        self.assertGreater(res3["removed_chunks"], 0)
        status = kb.kb_status()
        self.assertEqual(status["indexed_sources"], ["beta.txt"])

        # /ws/trading executes search_knowledge with ZERO permission prompt
        client = TestClient(main.app)
        call_msg = SimpleNamespace(
            id="kb_call_1",
            function=SimpleNamespace(
                name="search_knowledge",
                arguments=json.dumps({"query": "theta decay"}),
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
                (m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "kb_call_1"),
                "",
            )
            parsed = json.loads(tool_reply)
            self.assertEqual(parsed["collection"], "trading_kb")
            self.assertGreaterEqual(len(parsed["results"]), 1)
            self.assertEqual(parsed["results"][0]["source"], "beta.txt")
            return (
                DummyMessage(content="Theta decay reduces option premium over time (source: beta.txt)."),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "gemini-3.5-flash-lite"),
            )

        with patch.object(main, "ask", side_effect=fake_ask), patch.object(
            tb, "recall_trading_notes", return_value=""
        ):
            with client.websocket_connect("/ws/trading", headers={"origin": "http://localhost:8000"}) as ws:
                self.assertEqual(ws.receive_json()["type"], "status")
                ws.send_json({"text": "theta decay kya hota hai?"})
                while True:
                    pkt = ws.receive_json()
                    self.assertNotEqual(pkt["type"], "permission_request")
                    if pkt["type"] == "message":
                        self.assertIn("beta.txt", pkt["text"])
                        break


if __name__ == "__main__":
    unittest.main()
