from __future__ import annotations

from collections import deque
from typing import Any

import numpy as np
import pandas as pd


def _round_opt(val: Any, digits: int = 2) -> float | None:
    try:
        f = float(val)
        if np.isnan(f) or np.isinf(f):
            return None
        return round(f, digits)
    except (TypeError, ValueError):
        return None


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _sma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window=window, min_periods=window).mean()


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # Pure up-moves (avg_loss == 0, avg_gain > 0) => RSI 100
    rsi = rsi.where(~((avg_loss == 0) & (avg_gain > 0)), 100.0)
    rsi = rsi.where(~((avg_loss == 0) & (avg_gain == 0)), 50.0)
    return rsi


def _atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def find_swing_levels(
    df: pd.DataFrame,
    left: int = 3,
    right: int = 3,
    max_levels: int = 3,
) -> dict[str, list[float]]:
    """Extract nearest support and resistance zones from swing lows/highs."""
    if df is None or len(df) < left + right + 1:
        return {"support": [], "resistance": []}
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    last_close = float(df["close"].iloc[-1])

    swing_highs: list[float] = []
    swing_lows: list[float] = []
    n = len(df)
    for i in range(left, n - right):
        h = highs[i]
        l = lows[i]
        if h >= float(np.max(highs[i - left : i + right + 1])):
            swing_highs.append(h)
        if l <= float(np.min(lows[i - left : i + right + 1])):
            swing_lows.append(l)

    def _dedupe(levels: list[float], tol_pct: float = 0.002) -> list[float]:
        uniq: list[float] = []
        for lv in sorted(levels):
            if not uniq or abs(lv - uniq[-1]) / max(uniq[-1], 1e-6) > tol_pct:
                uniq.append(round(lv, 2))
        return uniq

    resistances = [lv for lv in _dedupe(swing_highs) if lv >= last_close]
    supports = [lv for lv in _dedupe(swing_lows) if lv <= last_close]
    return {
        "support": sorted(supports, key=lambda x: abs(last_close - x))[:max_levels],
        "resistance": sorted(resistances, key=lambda x: abs(x - last_close))[:max_levels],
    }


def detect_trend(
    close_val: float,
    ema20: float | None,
    ema50: float | None,
    ema200: float | None,
) -> str:
    if ema20 is None or ema50 is None:
        return "sideways"
    if ema200 is not None:
        if close_val > ema20 > ema50 > ema200:
            return "bullish"
        if close_val < ema20 < ema50 < ema200:
            return "bearish"
    if close_val > ema20 > ema50 and (close_val - ema50) / max(ema50, 1e-6) > 0.0015:
        return "bullish"
    if close_val < ema20 < ema50 and (ema50 - close_val) / max(ema50, 1e-6) > 0.0015:
        return "bearish"
    return "sideways"


def detect_breakout(
    df: pd.DataFrame,
    lookback: int = 20,
    vol_mult: float = 1.3,
) -> dict[str, Any]:
    """Detect breakout beyond prior lookback range with optional volume confirmation."""
    if df is None or len(df) < lookback + 2:
        return {"signal": "none", "level": None, "volume_confirmed": False, "volume_note": "insufficient_data"}

    window = df.iloc[-(lookback + 1) : -1]
    last = df.iloc[-1]
    range_high = float(window["high"].max())
    range_low = float(window["low"].min())
    last_close = float(last["close"])
    last_vol = float(last["volume"]) if "volume" in df.columns else 0.0
    avg_vol = float(window["volume"].mean()) if "volume" in df.columns else 0.0

    has_vol = avg_vol > 0
    vol_confirmed = bool(has_vol and last_vol >= avg_vol * vol_mult)
    vol_note = "ok" if has_vol else "index_no_volume"

    if last_close > range_high:
        return {
            "signal": "bullish_breakout",
            "level": round(range_high, 2),
            "volume_confirmed": vol_confirmed,
            "volume_ratio": round(last_vol / avg_vol, 2) if has_vol else None,
            "volume_note": vol_note,
        }
    if last_close < range_low:
        return {
            "signal": "bearish_breakout",
            "level": round(range_low, 2),
            "volume_confirmed": vol_confirmed,
            "volume_ratio": round(last_vol / avg_vol, 2) if has_vol else None,
            "volume_note": vol_note,
        }
    return {
        "signal": "none",
        "level": None,
        "volume_confirmed": False,
        "volume_ratio": round(last_vol / avg_vol, 2) if has_vol else None,
        "volume_note": vol_note,
    }


def add_indicator_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Return copy of OHLCV DataFrame enriched with indicator columns (used by charts & backtests)."""
    out = df.copy()
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    vol = out["volume"].astype(float) if "volume" in out.columns else pd.Series(0.0, index=out.index)

    out["sma_20"] = _sma(close, 20)
    out["sma_50"] = _sma(close, 50)
    out["sma_200"] = _sma(close, 200)
    out["ema_20"] = _ema(close, 20)
    out["ema_50"] = _ema(close, 50)
    out["ema_200"] = _ema(close, 200)
    out["rsi_14"] = _rsi(close, 14)

    ema12 = _ema(close, 12)
    ema26 = _ema(close, 26)
    macd_line = ema12 - ema26
    macd_sig = _ema(macd_line, 9)
    out["macd"] = macd_line
    out["macd_signal"] = macd_sig
    out["macd_hist"] = macd_line - macd_sig

    bb_mid = _sma(close, 20)
    bb_std = close.rolling(window=20, min_periods=20).std(ddof=0)
    out["bb_mid"] = bb_mid
    out["bb_upper"] = bb_mid + 2.0 * bb_std
    out["bb_lower"] = bb_mid - 2.0 * bb_std

    out["atr_14"] = _atr(high, low, close, 14)
    out["vol_avg_20"] = vol.rolling(window=20, min_periods=1).mean()
    return out


def analyze_ohlcv(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str = "15m",
) -> dict[str, Any]:
    """Compute compact JSON analysis summary for a symbol and timeframe."""
    if df is None or df.empty:
        return {"symbol": symbol, "timeframe": timeframe, "error": "No OHLCV data available."}

    enriched = add_indicator_columns(df)
    last = enriched.iloc[-1]
    close_val = float(last["close"])
    ema20 = _round_opt(last["ema_20"])
    ema50 = _round_opt(last["ema_50"])
    ema200 = _round_opt(last["ema_200"]) if len(enriched) >= 200 else None
    sma200 = _round_opt(last["sma_200"]) if len(enriched) >= 200 else None
    vol_avg = float(last["vol_avg_20"]) if pd.notna(last["vol_avg_20"]) else 0.0
    last_vol = float(last["volume"]) if pd.notna(last["volume"]) else 0.0

    bb_mid = _round_opt(last["bb_mid"])
    bb_up = _round_opt(last["bb_upper"])
    bb_lo = _round_opt(last["bb_lower"])
    bb_width = (
        round(((bb_up - bb_lo) / bb_mid) * 100.0, 2)
        if bb_mid and bb_up is not None and bb_lo is not None
        else None
    )

    levels = find_swing_levels(enriched)
    breakout = detect_breakout(enriched)
    trend = detect_trend(close_val, ema20, ema50, ema200)

    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "bars": int(len(enriched)),
        "last_ts": str(last["ts"]),
        "last_close": round(close_val, 2),
        "open": _round_opt(last["open"]),
        "high": _round_opt(last["high"]),
        "low": _round_opt(last["low"]),
        "volume": round(last_vol, 2),
        "volume_avg_20": round(vol_avg, 2),
        "volume_ratio": round(last_vol / vol_avg, 2) if vol_avg > 0 else None,
        "sma": {
            "20": _round_opt(last["sma_20"]),
            "50": _round_opt(last["sma_50"]),
            "200": sma200,
        },
        "ema": {
            "20": ema20,
            "50": ema50,
            "200": ema200,
        },
        "rsi_14": _round_opt(last["rsi_14"]),
        "macd": {
            "line": _round_opt(last["macd"]),
            "signal": _round_opt(last["macd_signal"]),
            "histogram": _round_opt(last["macd_hist"]),
        },
        "bollinger": {
            "upper": bb_up,
            "middle": bb_mid,
            "lower": bb_lo,
            "width_pct": bb_width,
        },
        "atr_14": _round_opt(last["atr_14"]),
        "trend": trend,
        "levels": levels,
        "breakout": breakout,
    }


class IncrementalAnalyzer:
    """Fast O(1) incremental EMA/RSI/MACD/ATR/SMA updater for live candle ticks."""

    def __init__(self, symbol: str, timeframe: str = "1m", max_bars: int = 300) -> None:
        self.symbol = symbol
        self.timeframe = timeframe
        self.max_bars = max(60, int(max_bars))
        self.closes: deque[float] = deque(maxlen=self.max_bars)
        self.highs: deque[float] = deque(maxlen=self.max_bars)
        self.lows: deque[float] = deque(maxlen=self.max_bars)
        self.opens: deque[float] = deque(maxlen=self.max_bars)
        self.volumes: deque[float] = deque(maxlen=self.max_bars)
        self.ts_list: deque[str] = deque(maxlen=self.max_bars)

        # Running EMAs & Wilder states
        self._ema_state: dict[int, float] = {}
        self._macd_sig: float | None = None
        self._avg_gain: float | None = None
        self._avg_loss: float | None = None
        self._atr14: float | None = None

    def _update_ema(self, span: int, val: float) -> float:
        alpha = 2.0 / (span + 1.0)
        prev = self._ema_state.get(span)
        cur = val if prev is None else (val * alpha + prev * (1.0 - alpha))
        self._ema_state[span] = cur
        return cur

    def seed(self, df: pd.DataFrame) -> dict[str, Any]:
        self.closes.clear()
        self.highs.clear()
        self.lows.clear()
        self.opens.clear()
        self.volumes.clear()
        self.ts_list.clear()
        self._ema_state.clear()
        self._macd_sig = None
        self._avg_gain = None
        self._avg_loss = None
        self._atr14 = None
        last_summary: dict[str, Any] = {}
        for row in df.tail(self.max_bars).itertuples(index=False):
            last_summary = self.update(
                {
                    "ts": str(row.ts),
                    "open": float(row.open),
                    "high": float(row.high),
                    "low": float(row.low),
                    "close": float(row.close),
                    "volume": float(row.volume) if pd.notna(row.volume) else 0.0,
                }
            )
        return last_summary

    def update(self, candle: dict[str, Any]) -> dict[str, Any]:
        ts = str(candle["ts"])
        o = float(candle["open"])
        h = float(candle["high"])
        l = float(candle["low"])
        c = float(candle["close"])
        v = float(candle.get("volume") or 0.0)

        prev_close = self.closes[-1] if self.closes else None
        self.ts_list.append(ts)
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(l)
        self.closes.append(c)
        self.volumes.append(v)

        ema12 = self._update_ema(12, c)
        ema26 = self._update_ema(26, c)
        ema20 = self._update_ema(20, c)
        ema50 = self._update_ema(50, c)
        ema200 = self._update_ema(200, c)
        macd_line = ema12 - ema26
        self._macd_sig = (
            macd_line
            if self._macd_sig is None
            else (macd_line * (2.0 / 10.0) + self._macd_sig * (8.0 / 10.0))
        )

        # Wilder RSI 14
        if prev_close is not None:
            diff = c - prev_close
            g = max(diff, 0.0)
            ls = max(-diff, 0.0)
            if self._avg_gain is None:
                self._avg_gain = g
                self._avg_loss = ls
            else:
                self._avg_gain = (self._avg_gain * 13.0 + g) / 14.0
                self._avg_loss = (self._avg_loss * 13.0 + ls) / 14.0
        rsi_val: float | None = None
        if self._avg_gain is not None and self._avg_loss is not None:
            if self._avg_loss == 0:
                rsi_val = 100.0 if self._avg_gain > 0 else 50.0
            else:
                rsi_val = 100.0 - (100.0 / (1.0 + (self._avg_gain / self._avg_loss)))

        # Wilder ATR 14
        tr = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
        self._atr14 = tr if self._atr14 is None else (self._atr14 * 13.0 + tr) / 14.0

        arr_c = list(self.closes)
        n = len(arr_c)
        sma20 = sum(arr_c[-20:]) / 20.0 if n >= 20 else None
        sma50 = sum(arr_c[-50:]) / 50.0 if n >= 50 else None
        sma200 = sum(arr_c[-200:]) / 200.0 if n >= 200 else None
        bb_up = bb_lo = bb_width = None
        if sma20 is not None:
            seg = np.asarray(arr_c[-20:], dtype=float)
            std = float(np.std(seg, ddof=0))
            bb_up = sma20 + 2.0 * std
            bb_lo = sma20 - 2.0 * std
            bb_width = round(((bb_up - bb_lo) / sma20) * 100.0, 2) if sma20 else None

        vols = list(self.volumes)[-20:]
        vol_avg = sum(vols) / len(vols) if vols else 0.0

        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "bars": n,
            "last_ts": ts,
            "last_close": round(c, 2),
            "sma": {"20": _round_opt(sma20), "50": _round_opt(sma50), "200": _round_opt(sma200)},
            "ema": {"20": _round_opt(ema20), "50": _round_opt(ema50), "200": _round_opt(ema200) if n >= 200 else None},
            "rsi_14": _round_opt(rsi_val),
            "macd": {
                "line": _round_opt(macd_line),
                "signal": _round_opt(self._macd_sig),
                "histogram": _round_opt(macd_line - self._macd_sig),
            },
            "bollinger": {
                "upper": _round_opt(bb_up),
                "middle": _round_opt(sma20),
                "lower": _round_opt(bb_lo),
                "width_pct": bb_width,
            },
            "atr_14": _round_opt(self._atr14),
            "volume": round(v, 2),
            "volume_avg_20": round(vol_avg, 2),
            "trend": detect_trend(c, ema20, ema50, ema200 if n >= 200 else None),
        }
