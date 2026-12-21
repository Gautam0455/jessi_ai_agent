from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from server.trading.analysis import add_indicator_columns
from server.trading.broker.base import calculate_indian_charges

STRATEGIES = ("sma_crossover", "rsi_mean_reversion", "range_breakout")

DEFAULT_AUTO_THRESHOLDS = {
    "min_trades": 20,
    "min_oos_trades": 6,
    "min_avg_r": 0.05,
    "max_drawdown_pct": 20.0,
}


def _generate_signals(df: pd.DataFrame, strategy: str) -> tuple[pd.Series, pd.Series]:
    """Return boolean (entry_long, exit_long) series with no look-ahead bias."""
    close = df["close"].astype(float)
    if strategy == "sma_crossover":
        fast = df["sma_20"].astype(float)
        slow = df["sma_50"].astype(float)
        entry = (fast > slow) & (fast.shift(1) <= slow.shift(1))
        exit_sig = (fast < slow) & (fast.shift(1) >= slow.shift(1))
        return entry.fillna(False), exit_sig.fillna(False)

    if strategy == "rsi_mean_reversion":
        rsi = df["rsi_14"].astype(float)
        entry = (rsi < 35.0) & (rsi.shift(1) >= 35.0)
        exit_sig = (rsi > 60.0) & (rsi.shift(1) <= 60.0)
        return entry.fillna(False), exit_sig.fillna(False)

    if strategy == "range_breakout":
        prior_high = df["high"].astype(float).rolling(20, min_periods=20).max().shift(1)
        prior_low = df["low"].astype(float).rolling(10, min_periods=10).min().shift(1)
        entry = close > prior_high
        exit_sig = close < prior_low
        return entry.fillna(False), exit_sig.fillna(False)

    raise ValueError(f"Unknown strategy '{strategy}'. Choose from: {', '.join(STRATEGIES)}")


def _simulate_slice(
    df: pd.DataFrame,
    strategy: str,
    starting_capital: float = 100000.0,
    risk_per_trade_pct: float = 1.0,
    slippage_bps: float = 5.0,
    brokerage_per_order: float = 20.0,
    segment: str = "equity",
) -> dict[str, Any]:
    if df is None or len(df) < 55:
        return {
            "trades_count": 0,
            "win_rate_pct": 0.0,
            "avg_r": 0.0,
            "expectancy_r": 0.0,
            "max_drawdown_pct": 0.0,
            "cagr_pct": 0.0,
            "total_return_pct": 0.0,
            "buy_and_hold_pct": 0.0,
            "total_charges": 0.0,
            "ending_equity": round(starting_capital, 2),
        }

    enriched = add_indicator_columns(df).reset_index(drop=True)
    entry_sig, exit_sig = _generate_signals(enriched, strategy)

    equity = float(starting_capital)
    peak_eq = equity
    max_dd = 0.0
    slip = slippage_bps / 10000.0

    in_pos = False
    entry_price = 0.0
    stop_price = 0.0
    qty = 0
    entry_charges = 0.0
    total_charges = 0.0
    trade_rs: list[float] = []
    wins = 0

    for i in range(50, len(enriched)):
        close_p = float(enriched["close"].iloc[i])
        low_p = float(enriched["low"].iloc[i])
        atr = float(enriched["atr_14"].iloc[i]) if pd.notna(enriched["atr_14"].iloc[i]) else close_p * 0.01
        if atr <= 0:
            atr = max(close_p * 0.01, 1.0)

        if in_pos:
            hit_stop = low_p <= stop_price
            should_exit = bool(exit_sig.iloc[i]) or hit_stop or (i == len(enriched) - 1)
            if should_exit:
                raw_exit = stop_price if hit_stop else close_p
                fill_exit = max(0.05, raw_exit * (1.0 - slip))
                exit_chg = calculate_indian_charges(
                    fill_exit, qty, "SELL", segment=segment, brokerage_per_order=brokerage_per_order
                )["total"]
                total_charges += exit_chg
                net_pnl = (fill_exit - entry_price) * qty - entry_charges - exit_chg
                risk_amt = max((entry_price - stop_price) * qty, 1e-6)
                r_mult = net_pnl / risk_amt
                trade_rs.append(r_mult)
                if net_pnl > 0:
                    wins += 1
                equity += net_pnl
                if equity > peak_eq:
                    peak_eq = equity
                dd = ((peak_eq - equity) / peak_eq) * 100.0 if peak_eq > 0 else 0.0
                if dd > max_dd:
                    max_dd = dd
                in_pos = False
        elif bool(entry_sig.iloc[i]) and i < len(enriched) - 1:
            fill_entry = close_p * (1.0 + slip)
            stop_dist = max(atr * 1.5, fill_entry * 0.005)
            stop_p = max(0.05, fill_entry - stop_dist)
            risk_rupees = max(100.0, equity * (risk_per_trade_pct / 100.0))
            sized_qty = max(1, int(math.floor(risk_rupees / stop_dist)))
            # Prevent exceeding available equity
            max_affordable = max(1, int(math.floor(equity / max(fill_entry, 1e-6))))
            sized_qty = min(sized_qty, max_affordable)
            ent_chg = calculate_indian_charges(
                fill_entry, sized_qty, "BUY", segment=segment, brokerage_per_order=brokerage_per_order
            )["total"]
            total_charges += ent_chg
            entry_price = fill_entry
            stop_price = stop_p
            qty = sized_qty
            entry_charges = ent_chg
            in_pos = True

    n_trades = len(trade_rs)
    win_rate = (wins / n_trades) * 100.0 if n_trades else 0.0
    avg_r = float(np.mean(trade_rs)) if n_trades else 0.0
    total_ret = ((equity - starting_capital) / starting_capital) * 100.0

    # Buy & hold comparison on same slice
    first_c = float(enriched["close"].iloc[50])
    last_c = float(enriched["close"].iloc[-1])
    bh_ret = ((last_c - first_c) / max(first_c, 1e-6)) * 100.0

    # Approximate annualized CAGR from timestamp span
    cagr = 0.0
    try:
        t0 = pd.to_datetime(enriched["ts"].iloc[50])
        t1 = pd.to_datetime(enriched["ts"].iloc[-1])
        years = max((t1 - t0).total_seconds() / (365.25 * 86400.0), 1.0 / 365.25)
        if equity > 0 and starting_capital > 0:
            cagr = (((equity / starting_capital) ** (1.0 / years)) - 1.0) * 100.0
    except Exception:
        cagr = total_ret

    return {
        "trades_count": n_trades,
        "win_rate_pct": round(win_rate, 2),
        "avg_r": round(avg_r, 3),
        "expectancy_r": round(avg_r, 3),
        "max_drawdown_pct": round(max_dd, 2),
        "cagr_pct": round(cagr, 2),
        "total_return_pct": round(total_ret, 2),
        "buy_and_hold_pct": round(bh_ret, 2),
        "beats_buy_and_hold": bool(total_ret > bh_ret),
        "total_charges": round(total_charges, 2),
        "ending_equity": round(equity, 2),
    }


def run_backtest(
    df: pd.DataFrame,
    symbol: str,
    strategy: str = "sma_crossover",
    timeframe: str = "1d",
    oos_split: float = 0.7,
    starting_capital: float = 100000.0,
    thresholds: dict[str, Any] | None = None,
    slippage_bps: float = 5.0,
    brokerage_per_order: float = 20.0,
) -> dict[str, Any]:
    """Run full + in-sample / out-of-sample backtest with costs, slippage & Auto approval gate."""
    strat = str(strategy or "sma_crossover").strip().lower()
    if strat not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{strat}'. Use one of: {', '.join(STRATEGIES)}")
    if df is None or len(df) < 120:
        return {
            "symbol": symbol,
            "strategy": strat,
            "timeframe": timeframe,
            "error": f"Need at least 120 bars for out-of-sample backtest (got {0 if df is None else len(df)}).",
            "approved_for_auto": False,
        }

    cfg = {**DEFAULT_AUTO_THRESHOLDS, **(thresholds or {})}
    split_idx = max(60, min(len(df) - 60, int(len(df) * max(0.5, min(0.85, oos_split)))))
    is_df = df.iloc[:split_idx].reset_index(drop=True)
    oos_df = df.iloc[split_idx:].reset_index(drop=True)

    full = _simulate_slice(
        df, strat, starting_capital=starting_capital, slippage_bps=slippage_bps, brokerage_per_order=brokerage_per_order
    )
    in_sample = _simulate_slice(
        is_df, strat, starting_capital=starting_capital, slippage_bps=slippage_bps, brokerage_per_order=brokerage_per_order
    )
    out_of_sample = _simulate_slice(
        oos_df, strat, starting_capital=starting_capital, slippage_bps=slippage_bps, brokerage_per_order=brokerage_per_order
    )

    reasons: list[str] = []
    if full["trades_count"] < int(cfg["min_trades"]):
        reasons.append(f"total trades {full['trades_count']} < min {cfg['min_trades']}")
    if out_of_sample["trades_count"] < int(cfg["min_oos_trades"]):
        reasons.append(f"OOS trades {out_of_sample['trades_count']} < min {cfg['min_oos_trades']}")
    if full["avg_r"] < float(cfg["min_avg_r"]):
        reasons.append(f"full avg_r {full['avg_r']} < min {cfg['min_avg_r']}")
    if out_of_sample["avg_r"] <= 0:
        reasons.append(f"OOS avg_r {out_of_sample['avg_r']} <= 0")
    if full["max_drawdown_pct"] > float(cfg["max_drawdown_pct"]):
        reasons.append(f"full max_dd {full['max_drawdown_pct']}% > {cfg['max_drawdown_pct']}%")
    if out_of_sample["max_drawdown_pct"] > float(cfg["max_drawdown_pct"]):
        reasons.append(f"OOS max_dd {out_of_sample['max_drawdown_pct']}% > {cfg['max_drawdown_pct']}%")

    approved = len(reasons) == 0
    return {
        "symbol": symbol,
        "strategy": strat,
        "timeframe": timeframe,
        "bars_total": int(len(df)),
        "split_index": int(split_idx),
        "costs": {"slippage_bps": slippage_bps, "brokerage_per_order": brokerage_per_order},
        "full": full,
        "in_sample": in_sample,
        "out_of_sample": out_of_sample,
        "thresholds": cfg,
        "approved_for_auto": approved,
        "approval_notes": "Passed all thresholds (in-sample & out-of-sample)." if approved else "; ".join(reasons),
        "disclaimer": "Past backtest results do not guarantee future performance. Markets are uncertain.",
    }
