from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from server.trading import journal
from server.trading.broker.base import BrokerBase

logger = logging.getLogger("jessi.trading.angel_one")
IST = timezone(timedelta(hours=5, minutes=30))


def _db_path() -> str:
    return os.getenv("TRADING_DB", os.getenv("JESSI_DB", "jessi_memory.db"))


def _redact(text: str) -> str:
    """Ensure credentials/tokens never leak into error messages or logs."""
    out = str(text or "")
    for key in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"):
        val = (os.getenv(key) or "").strip()
        if val and len(val) >= 3:
            out = out.replace(val, "[REDACTED]")
    return out[:240]


def angel_credentials_present() -> bool:
    return all(
        (os.getenv(k) or "").strip()
        for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")
    )


class AngelOneBroker(BrokerBase):
    """Official Angel One SmartAPI broker adapter (secrets stay strictly inside .env/memory)."""

    def __init__(self, smart_client=None, min_order_interval_s: float = 0.12) -> None:
        self._smart = smart_client
        self._login_date: str = ""
        self._lock = threading.Lock()
        self._last_order_mono: float = 0.0
        self._min_order_interval_s = float(min_order_interval_s)
        self.init_tables()

    def init_tables(self) -> None:
        journal.init_journal_db()
        con = sqlite3.connect(_db_path())
        try:
            with con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS live_orders ("
                    "order_id TEXT PRIMARY KEY, idempotency_key TEXT, "
                    "symbol TEXT, symboltoken TEXT, exchange TEXT, side TEXT, "
                    "qty INTEGER, order_type TEXT, product_type TEXT, "
                    "price REAL, stop_loss REAL, target REAL, "
                    "status TEXT, trade_id INTEGER, "
                    "ts TEXT DEFAULT (datetime('now', 'localtime')))"
                )
        finally:
            con.close()

    def _throttle_order(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait_s = self._min_order_interval_s - (now - self._last_order_mono)
            if wait_s > 0:
                time.sleep(wait_s)
            self._last_order_mono = time.monotonic()

    def _ensure_session(self):
        today = datetime.now(IST).strftime("%Y-%m-%d")
        if self._smart is not None and (self._login_date == today or self._login_date == "injected"):
            return self._smart
        if not angel_credentials_present():
            raise RuntimeError(
                "Angel One credentials missing in .env "
                "(ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET)."
            )
        import pyotp
        from SmartApi import SmartConnect

        api_key = os.getenv("ANGEL_API_KEY", "").strip()
        client_code = os.getenv("ANGEL_CLIENT_CODE", "").strip()
        pin = os.getenv("ANGEL_PIN", "").strip()
        totp_secret = os.getenv("ANGEL_TOTP_SECRET", "").strip()

        totp = pyotp.TOTP(totp_secret).now()
        smart = SmartConnect(api_key=api_key)
        resp = smart.generateSession(client_code, pin, totp)
        if not resp or not resp.get("status"):
            raise RuntimeError(_redact(f"Angel One login failed: {(resp or {}).get('message', 'unknown')}"))
        self._smart = smart
        self._login_date = today
        return smart

    def _resolve_token(self, symbol: str, exchange: str, explicit_token: str = "") -> str:
        tok = str(explicit_token or "").strip()
        if tok:
            return tok
        smart = self._ensure_session()
        resp = smart.searchScrip(exchange, symbol)
        data = (resp or {}).get("data") or []
        exact = next(
            (row for row in data if str(row.get("tradingsymbol") or "").upper() == symbol.upper()),
            data[0] if data else None,
        )
        if not exact or not exact.get("symboltoken"):
            raise RuntimeError(f"Could not resolve SmartAPI symboltoken for {exchange}:{symbol}.")
        return str(exact["symboltoken"])

    def quote(self, symbol: str, exchange: str = "NFO", symboltoken: str = "") -> dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        ex = str(exchange or "NFO").strip().upper()
        try:
            smart = self._ensure_session()
            tok = self._resolve_token(sym, ex, symboltoken)
            resp = smart.ltpData(ex, sym, tok)
            if not resp or not resp.get("status"):
                return {"symbol": sym, "ltp": None, "error": _redact((resp or {}).get("message", "ltpData failed"))}
            data = resp.get("data") or {}
            return {
                "symbol": sym,
                "exchange": ex,
                "symboltoken": tok,
                "ltp": float(data["ltp"]) if data.get("ltp") is not None else None,
                "source": "angel_one_smartapi",
            }
        except Exception as exc:
            return {"symbol": sym, "ltp": None, "error": _redact(str(exc))}

    def funds(self) -> dict[str, Any]:
        # Note: NEVER pass this dict to any LLM!
        try:
            smart = self._ensure_session()
            resp = smart.rmsLimit()
            if not resp or not resp.get("status"):
                return {"ok": False, "error": _redact((resp or {}).get("message", "rmsLimit failed"))}
            d = resp.get("data") or {}
            return {
                "ok": True,
                "broker": "angel_one",
                "available_cash": float(d.get("availablecash") or 0.0),
                "net": float(d.get("net") or 0.0),
                "utilized_debits": float(d.get("utiliseddebits") or 0.0),
            }
        except Exception as exc:
            return {"ok": False, "error": _redact(str(exc))}

    def positions(self) -> list[dict[str, Any]]:
        # Note: NEVER pass this list to any LLM!
        try:
            smart = self._ensure_session()
            resp = smart.position()
            if not resp or not resp.get("status"):
                return []
            return list(resp.get("data") or [])
        except Exception:
            return []

    def place_order(
        self,
        symbol: str,
        side: str,
        qty: int,
        order_type: str = "LIMIT",
        price: float | None = None,
        stop_loss: float | None = None,
        target: float | None = None,
        strategy: str = "manual_live",
        reason: str = "",
        emotion_note: str = "",
        idempotency_key: str = "",
        exchange: str = "NFO",
        symboltoken: str = "",
        product_type: str = "INTRADAY",
    ) -> dict[str, Any]:
        self.init_tables()
        sym = str(symbol or "").strip().upper()
        ex = str(exchange or "NFO").strip().upper()
        clean_side = str(side or "").strip().upper()
        otype = str(order_type or "LIMIT").strip().upper()
        ptype = str(product_type or "INTRADAY").strip().upper()
        qty_i = int(qty or 0)

        if clean_side not in ("BUY", "SELL"):
            return {"ok": False, "error": "side must be BUY or SELL."}
        if qty_i <= 0:
            return {"ok": False, "error": "qty must be positive."}
        if stop_loss is None or float(stop_loss) <= 0:
            return {"ok": False, "error": "Mandatory stop_loss (> 0) is required on every live order."}
        if otype == "LIMIT" and (price is None or float(price) <= 0):
            return {"ok": False, "error": "LIMIT order requires price > 0."}

        idem = idempotency_key or f"live-{uuid.uuid4().hex[:12]}"
        con = sqlite3.connect(_db_path())
        try:
            dup = con.execute(
                "SELECT order_id, status FROM live_orders WHERE idempotency_key = ?", (idem,)
            ).fetchone()
        finally:
            con.close()
        if dup:
            return {
                "ok": False,
                "duplicate": True,
                "error": f"Duplicate order blocked (idempotency_key={idem}).",
                "order_id": dup[0],
            }

        try:
            smart = self._ensure_session()
            tok = self._resolve_token(sym, ex, symboltoken)
            orderparams = {
                "variety": "NORMAL",
                "tradingsymbol": sym,
                "symboltoken": tok,
                "transactiontype": clean_side,
                "exchange": ex,
                "ordertype": otype,
                "producttype": ptype,
                "duration": "DAY",
                "price": f"{float(price or 0.0):.2f}" if otype == "LIMIT" else "0",
                "squareoff": "0",
                "stoploss": "0",
                "quantity": str(qty_i),
            }
            self._throttle_order()
            resp = smart.placeOrderFullResponse(orderparams)
            if not resp or not resp.get("status"):
                err = _redact((resp or {}).get("message", "Order rejected by broker"))
                return {"ok": False, "error": err}
            order_id = str(((resp.get("data") or {}).get("orderid")) or "")
            if not order_id:
                return {"ok": False, "error": "Broker returned empty orderid."}

            entry_ref = float(price or 0.0)
            trade_id = journal.log_trade(
                mode="live",
                symbol=sym,
                side=clean_side,
                entry=entry_ref,
                stop=float(stop_loss),
                target=float(target) if target is not None else None,
                qty=qty_i,
                strategy=strategy,
                reason=reason,
                emotion_note=emotion_note,
            )
            con = sqlite3.connect(_db_path())
            try:
                with con:
                    con.execute(
                        "INSERT INTO live_orders "
                        "(order_id, idempotency_key, symbol, symboltoken, exchange, side, qty, "
                        "order_type, product_type, price, stop_loss, target, status, trade_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SUBMITTED', ?)",
                        (
                            order_id,
                            idem,
                            sym,
                            tok,
                            ex,
                            clean_side,
                            qty_i,
                            otype,
                            ptype,
                            entry_ref,
                            float(stop_loss),
                            float(target) if target is not None else None,
                            trade_id,
                        ),
                    )
            finally:
                con.close()

            return {
                "ok": True,
                "mode": "live",
                "broker": "angel_one",
                "order_id": order_id,
                "trade_id": trade_id,
                "symbol": sym,
                "exchange": ex,
                "side": clean_side,
                "qty": qty_i,
                "order_type": otype,
                "price": entry_ref,
                "stop_loss": float(stop_loss),
            }
        except Exception as exc:
            return {"ok": False, "error": _redact(str(exc))}

    def cancel_order(self, order_id: str, variety: str = "NORMAL") -> dict[str, Any]:
        try:
            smart = self._ensure_session()
            self._throttle_order()
            resp = smart.cancelOrder(str(order_id), variety)
            ok = bool(resp and resp.get("status"))
            if ok:
                con = sqlite3.connect(_db_path())
                try:
                    with con:
                        con.execute(
                            "UPDATE live_orders SET status = 'CANCELLED' WHERE order_id = ?",
                            (str(order_id),),
                        )
                finally:
                    con.close()
            return {
                "ok": ok,
                "order_id": str(order_id),
                "message": _redact((resp or {}).get("message", "")),
            }
        except Exception as exc:
            return {"ok": False, "order_id": str(order_id), "error": _redact(str(exc))}

    def cancel_all_open_orders(self) -> dict[str, Any]:
        """Best-effort cancellation of all open orders when Kill Switch triggers."""
        cancelled: list[str] = []
        errors: list[str] = []
        if self._smart is None and not angel_credentials_present():
            return {"cancelled": cancelled, "errors": [], "note": "no_live_session"}
        try:
            smart = self._ensure_session()
            book = smart.orderBook() or {}
            orders = book.get("data") or []
            for o in orders:
                status = str(o.get("status") or "").lower()
                if status in ("open", "trigger pending", "pending"):
                    oid = str(o.get("orderid") or "")
                    var = str(o.get("variety") or "NORMAL")
                    if oid:
                        res = self.cancel_order(oid, variety=var)
                        if res.get("ok"):
                            cancelled.append(oid)
                        else:
                            errors.append(f"{oid}: {res.get('error') or res.get('message')}")
        except Exception as exc:
            errors.append(_redact(str(exc)))
        return {"cancelled": cancelled, "errors": errors}
