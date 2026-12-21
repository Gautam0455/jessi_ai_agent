from __future__ import annotations

import os
import sqlite3
import time
import uuid
from typing import Any

from server.trading import journal
from server.trading.broker.base import BrokerBase, calculate_indian_charges
from server.trading.data import fetch_ohlcv, normalize_symbol


def _db_path() -> str:
    return os.getenv("TRADING_DB", os.getenv("JESSI_DB", "jessi_memory.db"))


class PaperBroker(BrokerBase):
    """Simulated paper-trading broker with slippage, Indian charges, and SQLite journal sync."""

    def __init__(
        self,
        starting_capital: float | None = None,
        slippage_bps: float | None = None,
        segment: str = "options",
        quote_provider=None,
    ) -> None:
        self.starting_capital = float(
            starting_capital if starting_capital is not None else os.getenv("PAPER_CAPITAL", "100000")
        )
        self.slippage_bps = float(
            slippage_bps if slippage_bps is not None else os.getenv("PAPER_SLIPPAGE_BPS", "5.0")
        )
        self.segment = segment
        self._quote_provider = quote_provider
        self.init_tables()

    def init_tables(self) -> None:
        journal.init_journal_db()
        con = sqlite3.connect(_db_path())
        try:
            with con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS paper_orders ("
                    "order_id TEXT PRIMARY KEY, idempotency_key TEXT, "
                    "symbol TEXT, side TEXT, qty INTEGER, order_type TEXT, "
                    "req_price REAL, fill_price REAL, stop_loss REAL, target REAL, "
                    "charges REAL, status TEXT, trade_id INTEGER, "
                    "ts TEXT DEFAULT (datetime('now', 'localtime')))"
                )
        finally:
            con.close()

    def quote(self, symbol: str) -> dict[str, Any]:
        norm = normalize_symbol(symbol)
        if self._quote_provider is not None:
            return self._quote_provider(norm)
        df = fetch_ohlcv(norm, timeframe="5m", use_cache=True)
        if df.empty:
            return {"symbol": norm, "ltp": None, "error": f"No delayed quote available for {norm}."}
        return {
            "symbol": norm,
            "ltp": round(float(df["close"].iloc[-1]), 2),
            "ts": str(df["ts"].iloc[-1]),
            "source": "yfinance_delayed",
        }

    def _apply_slippage(self, price: float, side: str) -> float:
        factor = self.slippage_bps / 10000.0
        if str(side).upper() == "BUY":
            return round(price * (1.0 + factor), 2)
        return round(max(0.05, price * (1.0 - factor)), 2)

    def place_order(
        self,
        symbol: str,
        side: str,
        qty: int,
        order_type: str = "MARKET",
        price: float | None = None,
        stop_loss: float | None = None,
        target: float | None = None,
        strategy: str = "manual",
        reason: str = "",
        emotion_note: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        self.init_tables()
        norm = normalize_symbol(symbol)
        clean_side = str(side or "").strip().upper()
        if clean_side not in ("BUY", "SELL"):
            return {"ok": False, "error": "side must be BUY or SELL."}
        qty_i = int(qty or 0)
        if qty_i <= 0:
            return {"ok": False, "error": "qty must be a positive integer."}
        if stop_loss is None or float(stop_loss) <= 0:
            return {"ok": False, "error": "Mandatory stop_loss (> 0) is required on every order."}

        if idempotency_key:
            con = sqlite3.connect(_db_path())
            try:
                dup = con.execute(
                    "SELECT order_id, trade_id, fill_price, status FROM paper_orders WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
            finally:
                con.close()
            if dup:
                return {
                    "ok": False,
                    "duplicate": True,
                    "error": f"Duplicate order blocked (idempotency_key={idempotency_key}).",
                    "order_id": dup[0],
                    "trade_id": dup[1],
                }

        ref_price = float(price) if price and float(price) > 0 else None
        if ref_price is None:
            q = self.quote(norm)
            if not q.get("ltp"):
                return {"ok": False, "error": q.get("error") or "Missing reference price."}
            ref_price = float(q["ltp"])

        fill_price = self._apply_slippage(ref_price, clean_side)
        sl = float(stop_loss)
        if clean_side == "BUY" and sl >= fill_price:
            return {"ok": False, "error": f"BUY stop_loss ({sl}) must be below fill price ({fill_price})."}
        if clean_side == "SELL" and sl <= fill_price:
            return {"ok": False, "error": f"SELL stop_loss ({sl}) must be above fill price ({fill_price})."}

        charges_info = calculate_indian_charges(fill_price, qty_i, clean_side, segment=self.segment)
        order_id = f"PAPER-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6].upper()}"
        trade_id = journal.log_trade(
            mode="paper",
            symbol=norm,
            side=clean_side,
            entry=fill_price,
            stop=sl,
            target=float(target) if target is not None else None,
            qty=qty_i,
            strategy=strategy,
            reason=reason,
            emotion_note=emotion_note,
            charges=charges_info["total"],
        )

        con = sqlite3.connect(_db_path())
        try:
            with con:
                con.execute(
                    "INSERT INTO paper_orders "
                    "(order_id, idempotency_key, symbol, side, qty, order_type, req_price, "
                    "fill_price, stop_loss, target, charges, status, trade_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'FILLED', ?)",
                    (
                        order_id,
                        idempotency_key or "",
                        norm,
                        clean_side,
                        qty_i,
                        str(order_type or "MARKET").upper(),
                        ref_price,
                        fill_price,
                        sl,
                        float(target) if target is not None else None,
                        charges_info["total"],
                        trade_id,
                    ),
                )
        finally:
            con.close()

        return {
            "ok": True,
            "mode": "paper",
            "order_id": order_id,
            "trade_id": trade_id,
            "symbol": norm,
            "side": clean_side,
            "qty": qty_i,
            "fill_price": fill_price,
            "stop_loss": sl,
            "target": float(target) if target is not None else None,
            "charges": charges_info,
            "slippage_bps": self.slippage_bps,
        }

    def close_position(
        self,
        trade_id: int,
        exit_price: float | None = None,
        emotion_note: str = "",
    ) -> dict[str, Any]:
        trades = journal.get_trades(mode="paper", status="OPEN", limit=200)
        target_trade = next((t for t in trades if int(t["id"]) == int(trade_id)), None)
        if not target_trade:
            return {"ok": False, "error": f"Open paper trade #{trade_id} not found."}

        exit_side = "SELL" if target_trade["side"] == "BUY" else "BUY"
        ref_price = float(exit_price) if exit_price and float(exit_price) > 0 else None
        if ref_price is None:
            q = self.quote(target_trade["symbol"])
            if not q.get("ltp"):
                return {"ok": False, "error": q.get("error") or "Missing exit quote."}
            ref_price = float(q["ltp"])

        fill_exit = self._apply_slippage(ref_price, exit_side)
        exit_charges = calculate_indian_charges(
            fill_exit, int(target_trade["qty"]), exit_side, segment=self.segment
        )["total"]
        closed = journal.close_trade(
            mode="paper",
            trade_id=int(trade_id),
            exit_price=fill_exit,
            exit_charges=exit_charges,
            emotion_note=emotion_note,
        )
        return {"ok": True, "mode": "paper", "trade": closed, "exit_charges": exit_charges}

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        self.init_tables()
        con = sqlite3.connect(_db_path())
        try:
            with con:
                row = con.execute(
                    "SELECT status FROM paper_orders WHERE order_id = ?", (order_id,)
                ).fetchone()
                if not row:
                    return {"ok": False, "error": f"Order {order_id} not found."}
                if row[0] == "FILLED":
                    return {"ok": False, "error": f"Order {order_id} is already filled (use close_position)."}
                con.execute(
                    "UPDATE paper_orders SET status = 'CANCELLED' WHERE order_id = ?", (order_id,)
                )
        finally:
            con.close()
        return {"ok": True, "order_id": order_id, "status": "CANCELLED"}

    def positions(self) -> list[dict[str, Any]]:
        return journal.get_trades(mode="paper", status="OPEN", limit=200)

    def funds(self) -> dict[str, Any]:
        closed = journal.get_trades(mode="paper", status="CLOSED", limit=5000)
        realized = sum(float(t.get("result_pnl") or 0.0) for t in closed)
        open_pos = self.positions()
        used_margin = sum(float(p["entry"]) * int(p["qty"]) for p in open_pos)
        equity = self.starting_capital + realized
        return {
            "mode": "paper",
            "starting_capital": round(self.starting_capital, 2),
            "realized_pnl": round(realized, 2),
            "equity": round(equity, 2),
            "used_capital": round(used_margin, 2),
            "available_capital": round(max(0.0, equity - used_margin), 2),
            "open_count": len(open_pos),
        }
