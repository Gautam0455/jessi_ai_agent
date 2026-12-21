import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import server.main as main
import server.memory as memory
import server.tools as tools
from server.trading import journal, risk, trading_brain as tb


def _valid_order(**overrides):
    base = {
        "symbol": "NIFTY",
        "exchange": "NSE",
        "side": "BUY",
        "qty": 10,
        "price": 100.0,
        "stop_loss": 90.0,
        "target": 120.0,
        "strategy": "sma_crossover",
        "product_type": "INTRADAY",
        "idempotency_key": "risk-ok-1",
    }
    base.update(overrides)
    return base


class TradingStep8RiskTests(unittest.TestCase):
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
        risk.reset_idempotency_cache_for_tests()
        risk.init_risk_state()

    def tearDown(self):
        risk.reset_idempotency_cache_for_tests()
        self.mem_patch.stop()
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_every_hard_limit_in_risk_py(self):
        # Baseline valid auto order with approved strategy & open market
        ok, v, _ = risk.check_order_risk(
            _valid_order(idempotency_key="ok-base"),
            mode="auto",
            kill_switch=False,
            feed_status="connected",
            last_price=100.0,
            market_open_override=True,
            strategy_approved=True,
            orders_today_override=0,
            daily_pnl_override=0.0,
            open_positions_override=0,
        )
        self.assertTrue(ok, f"Expected valid baseline, got {v}")

        # 1) Kill switch
        ok, v, _ = risk.check_order_risk(_valid_order(idempotency_key="k1"), mode="auto", kill_switch=True, market_open_override=True, strategy_approved=True)
        self.assertFalse(ok)
        self.assertIn("kill_switch_active", v)

        # 2) Stale feed blocks auto mode
        ok, v, snap = risk.check_order_risk(_valid_order(idempotency_key="k2"), mode="auto", feed_status="stale", market_open_override=True, strategy_approved=True)
        self.assertFalse(ok)
        self.assertIn("feed_not_live:stale", v)
        self.assertEqual(snap["auto_disable_reason"], "feed_stale")

        # 3) Market closed
        ok, v, _ = risk.check_order_risk(_valid_order(idempotency_key="k3"), mode="auto", market_open_override=False, strategy_approved=True)
        self.assertFalse(ok)
        self.assertIn("market_closed", v)

        # 4) Symbol not allowed
        ok, v, _ = risk.check_order_risk(_valid_order(symbol="RANDOMPENNY", idempotency_key="k4"), mode="manual_live", market_open_override=True)
        self.assertFalse(ok)
        self.assertTrue(any("symbol_not_allowed" in x for x in v))

        # 5) F&O options disabled by default; allowed once explicitly enabled
        ok, v, _ = risk.check_order_risk(_valid_order(symbol="NIFTY26DEC25800CE", exchange="NFO", idempotency_key="k5"), mode="manual_live", market_open_override=True)
        self.assertFalse(ok)
        self.assertIn("fno_options_disabled", v)

        # 6) Leverage disabled
        ok, v, _ = risk.check_order_risk(_valid_order(product_type="MARGIN", idempotency_key="k6"), mode="manual_live", market_open_override=True)
        self.assertFalse(ok)
        self.assertIn("leverage_disabled", v)

        # 7) Mandatory stop-loss & valid side
        ok, v, _ = risk.check_order_risk(_valid_order(stop_loss=0, idempotency_key="k7"), mode="manual_live", market_open_override=True)
        self.assertFalse(ok)
        self.assertIn("missing_stop_loss", v)
        ok, v, _ = risk.check_order_risk(_valid_order(stop_loss=110, idempotency_key="k7b"), mode="manual_live", market_open_override=True)
        self.assertFalse(ok)
        self.assertIn("invalid_stop_loss_buy", v)

        # 8) Max qty & max amount per trade
        ok, v, _ = risk.check_order_risk(_valid_order(qty=100, price=300.0, stop_loss=280.0, idempotency_key="k8"), mode="manual_live", market_open_override=True)
        self.assertFalse(ok)
        self.assertTrue(any("max_qty_exceeded" in x for x in v))
        self.assertTrue(any("max_amount_exceeded" in x for x in v))

        # 9) Max orders/day & Max daily loss (triggers auto_disable_reason)
        ok, v, snap = risk.check_order_risk(
            _valid_order(idempotency_key="k9"),
            mode="auto",
            market_open_override=True,
            strategy_approved=True,
            orders_today_override=10,
            daily_pnl_override=-2500.0,
        )
        self.assertFalse(ok)
        self.assertTrue(any("max_orders_per_day_reached" in x for x in v))
        self.assertTrue(any("max_daily_loss_hit" in x for x in v))
        self.assertEqual(snap["auto_disable_reason"], "max_daily_loss_hit")

        # 10) Position limit
        ok, v, _ = risk.check_order_risk(_valid_order(idempotency_key="k10"), mode="manual_live", market_open_override=True, open_positions_override=2)
        self.assertFalse(ok)
        self.assertTrue(any("position_limit_reached" in x for x in v))

        # 11) Price sanity check
        ok, v, _ = risk.check_order_risk(_valid_order(price=150.0, stop_loss=140.0, idempotency_key="k11"), mode="manual_live", last_price=100.0, market_open_override=True)
        self.assertFalse(ok)
        self.assertTrue(any("price_sanity_failed" in x for x in v))

        # 12) Duplicate order protection (idempotency)
        ok, v, _ = risk.check_order_risk(_valid_order(idempotency_key="ok-base"), mode="auto", market_open_override=True, strategy_approved=True)
        self.assertFalse(ok)
        self.assertTrue(any("duplicate_order" in x for x in v))

        # 13) Auto mode blocks LLM/manual and unapproved strategies
        ok, v, _ = risk.check_order_risk(_valid_order(strategy="llm", idempotency_key="k13a"), mode="auto", market_open_override=True, strategy_approved=True)
        self.assertFalse(ok)
        self.assertIn("auto_blocks_llm_or_manual_strategy", v)

        ok, v, _ = risk.check_order_risk(_valid_order(strategy="unapproved_strat", idempotency_key="k13b"), mode="auto", market_open_override=True, strategy_approved=False)
        self.assertFalse(ok)
        self.assertTrue(any("strategy_not_approved_for_auto" in x for x in v))

    def test_limits_update_requires_confirmation_and_structural_guards_stay_on(self):
        client = TestClient(main.app)
        # Unconfirmed update blocked
        self.assertEqual(
            client.post("/trading/risk/update", json={"limits": {"max_qty": 150}, "confirmed": False}).status_code,
            400,
        )
        # Confirmed update works, but cannot turn off mandatory_stop_loss or auto backtest gate
        r = client.post(
            "/trading/risk/update",
            json={
                "limits": {
                    "allow_options_fno": True,
                    "max_qty": 150,
                    "mandatory_stop_loss": False,
                    "require_backtest_approval_for_auto": False,
                },
                "confirmed": True,
            },
        )
        self.assertEqual(r.status_code, 200)
        lim = r.json()["risk_limits"]
        self.assertTrue(lim["allow_options_fno"])
        self.assertEqual(lim["max_qty"], 150)
        self.assertTrue(lim["mandatory_stop_loss"])
        self.assertTrue(lim["require_backtest_approval_for_auto"])

        # LLM has NO tool to modify risk limits
        self.assertNotIn("update_risk_limits", tb.TRADING_TOOL_NAMES)
        self.assertNotIn("update_risk_limits", {t["function"]["name"] for t in tools.TOOLS})

    def test_repeated_rejections_auto_disable(self):
        risk.reset_rejection_counter()
        self.assertFalse(risk.record_broker_outcome(False)["auto_disable"])
        self.assertFalse(risk.record_broker_outcome(False)["auto_disable"])
        self.assertTrue(risk.record_broker_outcome(False)["auto_disable"])
        self.assertEqual(risk.record_broker_outcome(True)["consecutive_rejections"], 0)


if __name__ == "__main__":
    unittest.main()
