from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def detect_candlestick_patterns(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Detect core candlestick patterns on the latest candles."""
    if df is None or len(df) < 2:
        return []

    found: list[dict[str, Any]] = []
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    idx = len(df) - 1

    body = abs(c[idx] - o[idx])
    rng = max(h[idx] - l[idx], 1e-6)
    upper_wick = h[idx] - max(o[idx], c[idx])
    lower_wick = min(o[idx], c[idx]) - l[idx]

    # Single-candle patterns on latest closed bar
    if body <= rng * 0.12:
        found.append({"name": "doji", "bias": "neutral", "bar_index": idx})
    if lower_wick >= body * 2.0 and upper_wick <= rng * 0.25 and body > 0:
        found.append({"name": "hammer", "bias": "bullish", "bar_index": idx})
    if upper_wick >= body * 2.0 and lower_wick <= rng * 0.25 and body > 0:
        found.append({"name": "shooting_star", "bias": "bearish", "bar_index": idx})

    # Two-candle patterns
    p = idx - 1
    p_body = abs(c[p] - o[p])
    if (
        c[p] < o[p]
        and c[idx] > o[idx]
        and o[idx] <= c[p]
        and c[idx] >= o[p]
        and body > p_body
    ):
        found.append({"name": "bullish_engulfing", "bias": "bullish", "bar_index": idx})
    elif (
        c[p] > o[p]
        and c[idx] < o[idx]
        and o[idx] >= c[p]
        and c[idx] <= o[p]
        and body > p_body
    ):
        found.append({"name": "bearish_engulfing", "bias": "bearish", "bar_index": idx})

    if h[idx] <= h[p] and l[idx] >= l[p]:
        found.append({"name": "inside_bar", "bias": "neutral", "bar_index": idx})

    # Three-candle patterns: morning star / evening star
    if len(df) >= 3:
        a, b = idx - 2, idx - 1
        a_body = abs(c[a] - o[a])
        b_body = abs(c[b] - o[b])
        if (
            c[a] < o[a]
            and a_body > 0
            and b_body <= a_body * 0.4
            and c[idx] > o[idx]
            and c[idx] >= (o[a] + c[a]) / 2.0
        ):
            found.append({"name": "morning_star", "bias": "bullish", "bar_index": idx})
        elif (
            c[a] > o[a]
            and a_body > 0
            and b_body <= a_body * 0.4
            and c[idx] < o[idx]
            and c[idx] <= (o[a] + c[a]) / 2.0
        ):
            found.append({"name": "evening_star", "bias": "bearish", "bar_index": idx})

    return found


def detect_chart_patterns(df: pd.DataFrame, lookback: int = 60) -> list[dict[str, Any]]:
    """Detect double top/bottom, bull/bear flag, and range breakout chart patterns."""
    if df is None or len(df) < 20:
        return []

    sub = df.tail(lookback).reset_index(drop=True)
    h = sub["high"].to_numpy(dtype=float)
    l = sub["low"].to_numpy(dtype=float)
    c = sub["close"].to_numpy(dtype=float)
    n = len(sub)
    found: list[dict[str, Any]] = []

    # 1) Swing highs/lows for double top / double bottom
    peaks: list[tuple[int, float]] = []
    troughs: list[tuple[int, float]] = []
    for i in range(2, n - 2):
        if h[i] >= float(np.max(h[i - 2 : i + 3])):
            peaks.append((i, h[i]))
        if l[i] <= float(np.min(l[i - 2 : i + 3])):
            troughs.append((i, l[i]))

    if len(peaks) >= 2:
        (i1, p1), (i2, p2) = peaks[-2], peaks[-1]
        if i2 - i1 >= 4 and abs(p1 - p2) / max(p1, 1e-6) <= 0.008:
            neckline = float(np.min(l[i1 : i2 + 1]))
            found.append(
                {
                    "name": "double_top",
                    "bias": "bearish",
                    "neckline": round(neckline, 2),
                    "peak_avg": round((p1 + p2) / 2.0, 2),
                    "confirmed": bool(c[-1] < neckline),
                }
            )

    if len(troughs) >= 2:
        (i1, t1), (i2, t2) = troughs[-2], troughs[-1]
        if i2 - i1 >= 4 and abs(t1 - t2) / max(t1, 1e-6) <= 0.008:
            neckline = float(np.max(h[i1 : i2 + 1]))
            found.append(
                {
                    "name": "double_bottom",
                    "bias": "bullish",
                    "neckline": round(neckline, 2),
                    "trough_avg": round((t1 + t2) / 2.0, 2),
                    "confirmed": bool(c[-1] > neckline),
                }
            )

    # 2) Bull / Bear Flag (sharp impulse pole followed by tight consolidation)
    if n >= 16:
        pole_start, pole_end = n - 16, n - 6
        pole_move = (c[pole_end] - c[pole_start]) / max(c[pole_start], 1e-6)
        flag_h = float(np.max(h[pole_end:-1]))
        flag_l = float(np.min(l[pole_end:-1]))
        flag_range = (flag_h - flag_l) / max(c[pole_end], 1e-6)
        if pole_move >= 0.015 and flag_range <= abs(pole_move) * 0.65:
            found.append(
                {
                    "name": "bull_flag",
                    "bias": "bullish",
                    "flag_high": round(flag_h, 2),
                    "flag_low": round(flag_l, 2),
                    "confirmed": bool(c[-1] > flag_h),
                }
            )
        elif pole_move <= -0.015 and flag_range <= abs(pole_move) * 0.65:
            found.append(
                {
                    "name": "bear_flag",
                    "bias": "bearish",
                    "flag_high": round(flag_h, 2),
                    "flag_low": round(flag_l, 2),
                    "confirmed": bool(c[-1] < flag_l),
                }
            )

    # 3) Horizontal Range Breakout (20-bar consolidation box)
    if n >= 21:
        box_h = float(np.max(h[-21:-1]))
        box_l = float(np.min(l[-21:-1]))
        if c[-1] > box_h:
            found.append(
                {
                    "name": "range_breakout",
                    "bias": "bullish",
                    "level": round(box_h, 2),
                    "confirmed": True,
                }
            )
        elif c[-1] < box_l:
            found.append(
                {
                    "name": "range_breakout",
                    "bias": "bearish",
                    "level": round(box_l, 2),
                    "confirmed": True,
                }
            )

    return found


def detect_patterns(df: pd.DataFrame) -> dict[str, list[dict[str, Any]]]:
    return {
        "candlestick": detect_candlestick_patterns(df),
        "chart": detect_chart_patterns(df),
    }
