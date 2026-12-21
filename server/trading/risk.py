from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from server.trading import journal
from server.trading.data import normalize_symbol

IST = timezone(timedelta(hours=5, minutes=30))


def _db_path() -> str:
    return os.getenv("TRADING_DB", os.getenv("JESSI_DB", "jessi_memory.db"))


@dataclass
class RiskLimits:
    allowed_symbols: list[str] = field(default_factory=lambda: ["NIFTY"])
    max_amount_per_trade: float = 25000.0
    max_qty: int = 75
    max_loss_per_day: float = 2000.0
    max_orders_per_day: int = 10
    max_open_positions: int = 2
    mandatory_stop_loss: bool = True
    market_hours_only: bool = True
    allow_options_fno: bool = False  # Separate explicit enable required for F&O / options
    allow_leverage: bool = False
    max_price_deviation_pct: float = 10.0  # Reject orders far from last price
    max_consecutive_rejections: int = 3
    require_backtest_approval_for_auto: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_risk_lock = threading.Lock()
_limits = RiskLimits()
_seen_idempotency_keys: set[str] = set()
_consecutive_rejections: int = 0
_approved_strategies: dict[str, dict[str, Any]] = {}  # strategy_key -> backtest summary


def _today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _load_persisted_limits() -> None:
    global _limits
    try:
        con = sqlite3.connect(_db_path())
        try:
            row = con.execute(
                "SELECT value FROM trading_state WHERE key = 'risk_limits'"
            ).fetchone()
        finally:
            con.close()
        if row and row[0]:
            data = json.loads(row[0])
            if isinstance(data, dict):
                _limits = _apply_dict_to_limits(RiskLimits(), data)
    except Exception:
        pass


def _apply_dict_to_limits(base: RiskLimits, patch: dict[str, Any]) -> RiskLimits:
    d = base.to_dict()
    for k, v in (patch or {}).items():
        if k not in d:
            continue
        if k == "allowed_symbols":
            if isinstance(v, list):
                cleaned = [normalize_symbol(s) for s in v if str(s or "").strip()]
                if cleaned:
                    d[k] = cleaned[:10]
        elif k in ("max_qty", "max_orders_per_day", "max_open_positions", "max_consecutive_rejections"):
            d[k] = max(1, int(v))
        elif k in ("max_amount_per_trade", "max_loss_per_day", "max_price_deviation_pct"):
            d[k] = max(0.0, float(v))
        elif k in ("allow_options_fno", "allow_leverage", "market_hours_only"):
            d[k] = bool(v)
        # Note: mandatory_stop_loss and require_backtest_approval_for_auto stay True as hard structural guards.
    d["mandatory_stop_loss"] = True
    d["require_backtest_approval_for_auto"] = True
    return RiskLimits(**d)


def init_risk_state() -> None:
    global _limits, _consecutive_rejections
    with _risk_lock:
        _limits = RiskLimits()
        _consecutive_rejections = 0
    _load_persisted_limits()


def get_risk_limits() -> dict[str, Any]:
    with _risk_lock:
        return _limits.to_dict()


def update_risk_limits(patch: dict[str, Any], confirmed: bool = False) -> tuple[bool, str, dict[str, Any]]:
    """Update configurable risk limits — requires explicit user approval on phone (LLM cannot call!)."""
    global _limits
    if not confirmed:
        return False, "Explicit phone confirmation (confirmed=true) is required to change risk limits.", get_risk_limits()
    with _risk_lock:
        updated = _apply_dict_to_limits(_limits, patch)
        _limits = updated
    try:
        con = sqlite3.connect(_db_path())
        try:
            with con:
                con.execute(
                    "INSERT INTO trading_state (key, value, updated_at) VALUES ('risk_limits', ?, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP",
                    (json.dumps(updated.to_dict()),),
                )
        finally:
            con.close()
    except Exception:
        pass
    return True, "Risk limits updated.", updated.to_dict()


def register_backtest_approval(strategy: str, symbol: str, backtest_result: dict[str, Any]) -> None:
    key = f"{str(strategy).strip().lower()}:{normalize_symbol(symbol)}"
    with _risk_lock:
        _approved_strategies[key] = {
            "approved_for_auto": bool(backtest_result.get("approved_for_auto")),
            "notes": str(backtest_result.get("approval_notes") or ""),
        }


def is_strategy_approved_for_auto(strategy: str, symbol: str) -> bool:
    key = f"{str(strategy).strip().lower()}:{normalize_symbol(symbol)}"
    with _risk_lock:
        rec = _approved_strategies.get(key)
        return bool(rec and rec.get("approved_for_auto"))


def _symbol_matches_allowed(symbol: str, allowed: list[str]) -> bool:
    sym = str(symbol or "").strip().upper()
    norm = normalize_symbol(sym)
    for a in allowed:
        a_up = str(a).strip().upper()
        if sym == a_up or norm == a_up:
            return True
        # Allow NIFTY option contracts like NIFTY26DEC25800CE when NIFTY is in allowed_symbols
        if sym.startswith(a_up) and (sym.endswith("CE") or sym.endswith("PE") or sym.endswith("FUT")):
            return True
    return False


def _is_fno_instrument(symbol: str, exchange: str = "") -> bool:
    sym = str(symbol or "").strip().upper()
    ex = str(exchange or "").strip().upper()
    return ex in ("NFO", "BFO", "MCX", "CDS") or sym.endswith(("CE", "PE", "FUT"))


def _today_stats(mode: str = "live") -> tuple[int, float]:
    """Return (orders_today_count, realized_pnl_today) from journal."""
    today = _today_ist()
    tbl = "live_trades" if mode == "live" else "paper_trades"
    try:
        con = sqlite3.connect(_db_path())
        try:
            cnt_row = con.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE opened_at LIKE ?", (f"{today}%",)
            ).fetchone()
            pnl_row = con.execute(
                f"SELECT COALESCE(SUM(result_pnl), 0) FROM {tbl} "
                "WHERE status = 'CLOSED' AND closed_at LIKE ?",
                (f"{today}%",),
            ).fetchone()
        finally:
            con.close()
        return int(cnt_row[0] or 0), float(pnl_row[0] or 0.0)
    except Exception:
        return 0, 0.0


def record_broker_outcome(ok: bool) -> dict[str, Any]:
    """Track consecutive rejections/broker errors; returns auto_disable=True when threshold hit."""
    global _consecutive_rejections
    with _risk_lock:
        if ok:
            _consecutive_rejections = 0
            return {"consecutive_rejections": 0, "auto_disable": False}
        _consecutive_rejections += 1
        hit = _consecutive_rejections >= _limits.max_consecutive_rejections
        return {"consecutive_rejections": _consecutive_rejections, "auto_disable": hit}


def reset_rejection_counter() -> None:
    global _consecutive_rejections
    with _risk_lock:
        _consecutive_rejections = 0


def check_order_risk(
    order: dict[str, Any],
    *,
    mode: str = "paper",
    kill_switch: bool = False,
    feed_status: str = "connected",
    last_price: float | None = None,
    market_open_override: bool | None = None,
    strategy_approved: bool | None = None,
    orders_today_override: int | None = None,
    daily_pnl_override: float | None = None,
    open_positions_override: int | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Evaluate every hard risk rule in code. Returns (allowed, violations, checks_snapshot)."""
    with _risk_lock:
        lim = RiskLimits(**_limits.to_dict())
        seen_idem = set(_seen_idempotency_keys)

    violations: list[str] = []
    auto_disable_reason = ""
    sym = str(order.get("symbol") or "").strip().upper()
    ex = str(order.get("exchange") or "NSE").strip().upper()
    qty = int(order.get("qty") or 0)
    price = float(order.get("price") or last_price or 0.0)
    sl = float(order.get("stop_loss") or 0.0)
    side = str(order.get("side") or "").strip().upper()
    idem = str(order.get("idempotency_key") or "").strip()
    strat = str(order.get("strategy") or "manual").strip().lower()
    product = str(order.get("product_type") or "INTRADAY").strip().upper()

    # 1. Kill switch
    if kill_switch:
        violations.append("kill_switch_active")

    # 2. Stale feed block (mandatory in auto mode; warned/blocked if explicitly stale)
    if mode == "auto" and feed_status != "connected":
        violations.append(f"feed_not_live:{feed_status}")
        auto_disable_reason = f"feed_{feed_status}"

    # 3. Market hours check
    if market_open_override is None:
        from server.trading.live import is_market_open

        m_open = is_market_open()
    else:
        m_open = bool(market_open_override)
    if lim.market_hours_only and not m_open:
        violations.append("market_closed")

    # 4. Allowed symbols list
    if not _symbol_matches_allowed(sym, lim.allowed_symbols):
        violations.append(f"symbol_not_allowed:{sym}")

    # 5. F&O / Options & Leverage gate
    if _is_fno_instrument(sym, ex) and not lim.allow_options_fno:
        violations.append("fno_options_disabled")
    if product in ("MARGIN", "BO", "CO") and not lim.allow_leverage:
        violations.append("leverage_disabled")

    # 6. Mandatory stop-loss (structural)
    if sl <= 0:
        violations.append("missing_stop_loss")
    elif price > 0:
        if side == "BUY" and sl >= price:
            violations.append("invalid_stop_loss_buy")
        elif side == "SELL" and sl <= price:
            violations.append("invalid_stop_loss_sell")

    # 7. Max qty & Max amount per trade
    if qty <= 0:
        violations.append("invalid_qty")
    elif lim.max_qty > 0 and qty > lim.max_qty:
        violations.append(f"max_qty_exceeded:{qty}>{lim.max_qty}")

    approx_amount = round(price * qty, 2)
    if lim.max_amount_per_trade > 0 and approx_amount > lim.max_amount_per_trade:
        violations.append(f"max_amount_exceeded:{approx_amount}>{lim.max_amount_per_trade}")

    # 8. Daily loss limit & daily orders limit
    jmode = "live" if mode in ("manual_live", "auto") else "paper"
    o_today, d_pnl = _today_stats(jmode)
    if orders_today_override is not None:
        o_today = int(orders_today_override)
    if daily_pnl_override is not None:
        d_pnl = float(daily_pnl_override)

    if lim.max_orders_per_day > 0 and o_today >= lim.max_orders_per_day:
        violations.append(f"max_orders_per_day_reached:{o_today}>={lim.max_orders_per_day}")
    if lim.max_loss_per_day > 0 and d_pnl <= -abs(lim.max_loss_per_day):
        violations.append(f"max_daily_loss_hit:{d_pnl}<=-{lim.max_loss_per_day}")
        auto_disable_reason = "max_daily_loss_hit"

    # 9. Open positions limit
    open_cnt = (
        int(open_positions_override)
        if open_positions_override is not None
        else len(journal.get_trades(jmode, status="OPEN", limit=200))
    )
    if lim.max_open_positions > 0 and open_cnt >= lim.max_open_positions:
        violations.append(f"position_limit_reached:{open_cnt}>={lim.max_open_positions}")

    # 10. Price sanity check (reject orders far from last price)
    if last_price and float(last_price) > 0 and price > 0 and lim.max_price_deviation_pct > 0:
        dev_pct = abs(price - float(last_price)) / float(last_price) * 100.0
        if dev_pct > lim.max_price_deviation_pct:
            violations.append(f"price_sanity_failed:{dev_pct:.2f}%>{lim.max_price_deviation_pct}%")

    # 11. Duplicate-order protection (idempotency)
    if idem and idem in seen_idem:
        violations.append(f"duplicate_order:{idem}")

    # 12. Auto mode ONLY runs backtest-approved strategies (never LLM!)
    if mode == "auto":
        if strat in ("llm", "chat", "manual"):
            violations.append("auto_blocks_llm_or_manual_strategy")
        approved = (
            bool(strategy_approved)
            if strategy_approved is not None
            else is_strategy_approved_for_auto(strat, sym)
        )
        if not approved:
            violations.append(f"strategy_not_approved_for_auto:{strat}")

    snapshot = {
        "mode": mode,
        "symbol": sym,
        "qty": qty,
        "approx_amount": approx_amount,
        "orders_today": o_today,
        "daily_pnl": round(d_pnl, 2),
        "open_positions": open_cnt,
        "market_open": m_open,
        "feed_status": feed_status,
        "auto_disable_reason": auto_disable_reason,
    }
    if not violations and idem:
        with _risk_lock:
            _seen_idempotency_keys.add(idem)
    return len(violations) == 0, violations, snapshot


def reset_idempotency_cache_for_tests() -> None:
    with _risk_lock:
        _seen_idempotency_keys.clear()
        _approved_strategies.clear()
