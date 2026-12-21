from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from server.trading.analysis import add_indicator_columns, analyze_ohlcv

SAFE_CHART_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.png$")


def charts_dir() -> Path:
    d = Path(os.getenv("TRADING_CHARTS_DIR", "charts"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_chart_path(name: str) -> Path | None:
    clean = str(name or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean:
        return None
    if not SAFE_CHART_NAME_RE.match(clean):
        return None
    root = charts_dir().resolve()
    target = (root / clean).resolve()
    if root not in target.parents:
        return None
    return target if target.is_file() else None


def render_candlestick_chart(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str = "15m",
    analysis: dict[str, Any] | None = None,
    bars: int = 80,
) -> dict[str, str]:
    """Render dark-mode candlestick PNG with volume, MAs, and S/R levels."""
    if df is None or df.empty:
        raise ValueError("Cannot render chart from empty DataFrame.")

    enriched = add_indicator_columns(df).tail(max(20, bars)).reset_index(drop=True)
    summary = analysis if analysis is not None else analyze_ohlcv(df, symbol, timeframe)

    fig, (ax_price, ax_vol) = plt.subplots(
        2,
        1,
        figsize=(10, 6),
        dpi=130,
        gridspec_kw={"height_ratios": [3.2, 1.0]},
        sharex=True,
    )
    fig.patch.set_facecolor("#0b1120")
    for ax in (ax_price, ax_vol):
        ax.set_facecolor("#0f172a")
        ax.tick_params(colors="#94a3b8", labelsize=8)
        for spine in ax.spines.values():
            spine.set_color("#1e293b")
        ax.grid(color="#1e293b", linestyle="--", linewidth=0.5, alpha=0.7)

    xs = np.arange(len(enriched))
    opens = enriched["open"].to_numpy(dtype=float)
    highs = enriched["high"].to_numpy(dtype=float)
    lows = enriched["low"].to_numpy(dtype=float)
    closes = enriched["close"].to_numpy(dtype=float)
    vols = enriched["volume"].to_numpy(dtype=float) if "volume" in enriched.columns else np.zeros(len(enriched))

    for i in xs:
        up = closes[i] >= opens[i]
        color = "#22c55e" if up else "#ef4444"
        ax_price.plot([i, i], [lows[i], highs[i]], color=color, linewidth=1.0, zorder=2)
        body_bottom = min(opens[i], closes[i])
        body_h = max(abs(closes[i] - opens[i]), (highs[i] - lows[i]) * 0.015 + 1e-4)
        ax_price.add_patch(
            Rectangle((i - 0.32, body_bottom), 0.64, body_h, facecolor=color, edgecolor=color, zorder=3)
        )
        ax_vol.bar(i, vols[i], width=0.64, color=color, alpha=0.65)

    # Moving averages
    for col, color, label in (
        ("ema_20", "#38bdf8", "EMA 20"),
        ("sma_50", "#f59e0b", "SMA 50"),
        ("sma_200", "#c084fc", "SMA 200"),
    ):
        vals = enriched[col].to_numpy(dtype=float)
        if not np.all(np.isnan(vals)):
            ax_price.plot(xs, vals, color=color, linewidth=1.3, label=label, zorder=4)

    # Support & Resistance levels
    levels = summary.get("levels") or {}
    for sup in levels.get("support") or []:
        ax_price.axhline(float(sup), color="#10b981", linestyle=":", linewidth=1.1, alpha=0.9)
        ax_price.text(0.5, float(sup), f" S {sup}", color="#6ee7b7", fontsize=7, va="bottom")
    for res in levels.get("resistance") or []:
        ax_price.axhline(float(res), color="#f43f5e", linestyle=":", linewidth=1.1, alpha=0.9)
        ax_price.text(0.5, float(res), f" R {res}", color="#fda4af", fontsize=7, va="bottom")

    title = (
        f"{symbol} · {timeframe}  |  Close: {summary.get('last_close')}  "
        f"|  Trend: {str(summary.get('trend', '')).upper()}  "
        f"|  RSI(14): {summary.get('rsi_14')}"
    )
    ax_price.set_title(title, color="#f8fafc", fontsize=11, fontweight="bold", pad=10)
    ax_price.legend(loc="upper left", facecolor="#0b1120", edgecolor="#334155", labelcolor="#cbd5e1", fontsize=8)
    ax_vol.set_ylabel("Vol", color="#94a3b8", fontsize=8)

    # Sparse x-axis timestamp ticks
    ts_vals = enriched["ts"].astype(str).tolist()
    step = max(1, len(ts_vals) // 6)
    tick_idx = list(range(0, len(ts_vals), step))
    ax_vol.set_xticks(tick_idx)
    ax_vol.set_xticklabels([ts_vals[i][5:16] for i in tick_idx], rotation=0)

    safe_sym = re.sub(r"[^A-Za-z0-9_-]", "", symbol.upper()) or "SYMBOL"
    safe_tf = re.sub(r"[^A-Za-z0-9_-]", "", timeframe.lower()) or "15m"
    filename = f"{safe_sym}_{safe_tf}_{int(time.time() * 1000)}.png"
    out_path = charts_dir() / filename

    fig.tight_layout()
    fig.savefig(str(out_path), facecolor=fig.get_facecolor())
    plt.close(fig)

    return {
        "filename": filename,
        "path": str(out_path),
        "url": f"/chart/{filename}",
    }
