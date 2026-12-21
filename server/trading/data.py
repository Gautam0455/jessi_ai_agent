from __future__ import annotations

import logging
import os
import sqlite3
import time
from abc import ABC, abstractmethod
from typing import Any

import pandas as pd

logger = logging.getLogger("jessi.trading.data")

OHLCV_COLUMNS = ["ts", "open", "high", "low", "close", "volume"]

_INDEX_MAP = {
    "NIFTY": "^NSEI",
    "NIFTY50": "^NSEI",
    "NIFTY 50": "^NSEI",
    "^NSEI": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "NIFTYBANK": "^NSEBANK",
    "NIFTY BANK": "^NSEBANK",
    "^NSEBANK": "^NSEBANK",
    "FINNIFTY": "^CNXFIN",
    "NIFTYFIN": "^CNXFIN",
}

TIMEFRAME_CONFIG = {
    "1m": {"interval": "1m", "period": "5d", "ttl_s": 60},
    "5m": {"interval": "5m", "period": "30d", "ttl_s": 120},
    "15m": {"interval": "15m", "period": "60d", "ttl_s": 300},
    "1h": {"interval": "60m", "period": "180d", "ttl_s": 900},
    "1d": {"interval": "1d", "period": "2y", "ttl_s": 3600},
}


def _db_path() -> str:
    return os.getenv("TRADING_DB", os.getenv("JESSI_DB", "jessi_memory.db"))


def normalize_symbol(symbol: str) -> str:
    raw = str(symbol or "NIFTY").strip().upper()
    if raw in ("NIFTY50", "NIFTY 50", "^NSEI"):
        return "NIFTY"
    if raw in ("NIFTYBANK", "NIFTY BANK", "^NSEBANK"):
        return "BANKNIFTY"
    if raw.endswith(".NS") or raw.endswith(".BO"):
        return raw[:-3]
    return raw


def to_yfinance_symbol(symbol: str) -> str:
    raw = str(symbol or "NIFTY").strip().upper()
    if raw in _INDEX_MAP:
        return _INDEX_MAP[raw]
    if raw.startswith("^") or raw.endswith(".NS") or raw.endswith(".BO"):
        return raw
    return f"{raw}.NS"


def init_ohlcv_cache() -> None:
    con = sqlite3.connect(_db_path())
    try:
        with con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS ohlcv_cache ("
                "symbol TEXT, timeframe TEXT, ts TEXT, "
                "open REAL, high REAL, low REAL, close REAL, volume REAL, "
                "PRIMARY KEY (symbol, timeframe, ts))"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS ohlcv_cache_meta ("
                "symbol TEXT, timeframe TEXT, fetched_at REAL, "
                "PRIMARY KEY (symbol, timeframe))"
            )
    finally:
        con.close()


def _load_cached(symbol: str, timeframe: str, ttl_s: int, allow_stale: bool = False) -> pd.DataFrame:
    init_ohlcv_cache()
    con = sqlite3.connect(_db_path())
    try:
        meta = con.execute(
            "SELECT fetched_at FROM ohlcv_cache_meta WHERE symbol = ? AND timeframe = ?",
            (symbol, timeframe),
        ).fetchone()
        if not meta:
            return pd.DataFrame(columns=OHLCV_COLUMNS)
        age = time.time() - float(meta[0] or 0)
        if not allow_stale and age > ttl_s:
            return pd.DataFrame(columns=OHLCV_COLUMNS)
        rows = con.execute(
            "SELECT ts, open, high, low, close, volume FROM ohlcv_cache "
            "WHERE symbol = ? AND timeframe = ? ORDER BY ts ASC",
            (symbol, timeframe),
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return pd.DataFrame(columns=OHLCV_COLUMNS)
    df = pd.DataFrame(rows, columns=OHLCV_COLUMNS)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return df


def _save_cached(symbol: str, timeframe: str, df: pd.DataFrame) -> None:
    if df is None or df.empty:
        return
    init_ohlcv_cache()
    records = [
        (
            symbol,
            timeframe,
            str(r.ts),
            float(r.open),
            float(r.high),
            float(r.low),
            float(r.close),
            float(r.volume) if pd.notna(r.volume) else 0.0,
        )
        for r in df.itertuples(index=False)
    ]
    con = sqlite3.connect(_db_path())
    try:
        with con:
            con.execute(
                "DELETE FROM ohlcv_cache WHERE symbol = ? AND timeframe = ?",
                (symbol, timeframe),
            )
            con.executemany(
                "INSERT OR REPLACE INTO ohlcv_cache "
                "(symbol, timeframe, ts, open, high, low, close, volume) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                records,
            )
            con.execute(
                "INSERT INTO ohlcv_cache_meta (symbol, timeframe, fetched_at) VALUES (?, ?, ?) "
                "ON CONFLICT(symbol, timeframe) DO UPDATE SET fetched_at = excluded.fetched_at",
                (symbol, timeframe, time.time()),
            )
    finally:
        con.close()


def _normalize_dataframe(raw: pd.DataFrame) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame(columns=OHLCV_COLUMNS)
    df = raw.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [str(c[0]) for c in df.columns]
    col_map = {str(c).strip().lower(): c for c in df.columns}
    if "ts" not in col_map:
        df = df.reset_index()
        col_map = {str(c).strip().lower(): c for c in df.columns}
    ts_col = (
        col_map.get("ts")
        or col_map.get("datetime")
        or col_map.get("date")
        or col_map.get("index")
    )
    if ts_col is None:
        return pd.DataFrame(columns=OHLCV_COLUMNS)
    out = pd.DataFrame()
    out["ts"] = pd.to_datetime(df[ts_col], errors="coerce").dt.strftime("%Y-%m-%d %H:%M:%S")
    for target in ("open", "high", "low", "close", "volume"):
        src = col_map.get(target)
        out[target] = pd.to_numeric(df[src], errors="coerce") if src is not None else 0.0
    out["volume"] = out["volume"].fillna(0.0)
    out = out.dropna(subset=["ts", "open", "high", "low", "close"]).drop_duplicates(subset=["ts"])
    out = out.sort_values("ts").reset_index(drop=True)
    return out


class DataSource(ABC):
    """Abstract historical OHLCV source so Angel One SmartAPI can drop in cleanly later."""

    @abstractmethod
    def get_historical(
        self,
        symbol: str,
        timeframe: str = "15m",
        period: str | None = None,
    ) -> pd.DataFrame:
        raise NotImplementedError


class YFinanceDataSource(DataSource):
    """Delayed/historical NSE OHLCV fetcher backed by yfinance with SQLite cache."""

    def __init__(self, use_cache: bool = True) -> None:
        self.use_cache = use_cache

    def get_historical(
        self,
        symbol: str,
        timeframe: str = "15m",
        period: str | None = None,
    ) -> pd.DataFrame:
        norm_sym = normalize_symbol(symbol)
        tf = timeframe if timeframe in TIMEFRAME_CONFIG else "15m"
        cfg = TIMEFRAME_CONFIG[tf]
        ttl = int(cfg["ttl_s"])

        if self.use_cache:
            cached = _load_cached(norm_sym, tf, ttl_s=ttl, allow_stale=False)
            if not cached.empty:
                return cached

        import yfinance as yf

        yf_sym = to_yfinance_symbol(norm_sym)
        try:
            raw = yf.download(
                yf_sym,
                period=period or cfg["period"],
                interval=cfg["interval"],
                auto_adjust=False,
                progress=False,
                threads=False,
            )
            df = _normalize_dataframe(raw)
        except Exception as exc:
            logger.warning("yfinance fetch failed for %s (%s): %s", yf_sym, tf, exc)
            df = pd.DataFrame(columns=OHLCV_COLUMNS)

        if not df.empty:
            if self.use_cache:
                _save_cached(norm_sym, tf, df)
            return df

        if self.use_cache:
            stale = _load_cached(norm_sym, tf, ttl_s=ttl, allow_stale=True)
            if not stale.empty:
                logger.info("Using stale cached OHLCV for %s (%s)", norm_sym, tf)
                return stale
        return pd.DataFrame(columns=OHLCV_COLUMNS)


def fetch_ohlcv(
    symbol: str,
    timeframe: str = "15m",
    period: str | None = None,
    use_cache: bool = True,
    source: DataSource | None = None,
) -> pd.DataFrame:
    ds = source if source is not None else YFinanceDataSource(use_cache=use_cache)
    return ds.get_historical(symbol, timeframe=timeframe, period=period)
