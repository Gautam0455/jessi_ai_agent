from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Callable

import pandas as pd

from server.trading import journal
from server.trading.analysis import IncrementalAnalyzer, detect_breakout
from server.trading.data import normalize_symbol
from server.trading.trading_brain import MAX_WATCHLIST_SYMBOLS, get_watchlist

logger = logging.getLogger("jessi.trading.live")

IST = timezone(timedelta(hours=5, minutes=30))
MARKET_OPEN_TIME = dt_time(9, 15)
MARKET_CLOSE_TIME = dt_time(15, 30)

# Default NSE market holidays (override/extend anytime via NSE_HOLIDAYS=YYYY-MM-DD,...)
DEFAULT_NSE_HOLIDAYS = {
    "2026-01-26",
    "2026-03-03",
    "2026-03-26",
    "2026-04-03",
    "2026-04-14",
    "2026-05-01",
    "2026-08-15",
    "2026-10-02",
    "2026-12-25",
}

# Angel One NIFTY 50 Index spot token (NSE Cash exchangeType=1) — verify in SmartAPI OpenAPIScripMaster.json
DEFAULT_ANGEL_TOKENS: dict[str, dict[str, Any]] = {
    "NIFTY": {"exchangeType": 1, "token": "99926000"},
    "BANKNIFTY": {"exchangeType": 1, "token": "99926009"},
    "FINNIFTY": {"exchangeType": 1, "token": "99926037"},
}

TIMEFRAMES_SECONDS = {"1m": 60, "5m": 300, "15m": 900}


def get_nse_holidays() -> set[str]:
    extra = {
        h.strip()
        for h in os.getenv("NSE_HOLIDAYS", "").split(",")
        if h.strip()
    }
    return DEFAULT_NSE_HOLIDAYS | extra


def is_market_open(now: datetime | None = None) -> bool:
    """Return True if NSE normal market session is open (Mon-Fri, 09:15-15:30 IST, non-holiday)."""
    dt = now if now is not None else datetime.now(IST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    else:
        dt = dt.astimezone(IST)
    if dt.weekday() >= 5:
        return False
    if dt.strftime("%Y-%m-%d") in get_nse_holidays():
        return False
    t = dt.time()
    return MARKET_OPEN_TIME <= t <= MARKET_CLOSE_TIME


def stale_feed_threshold_s() -> float:
    try:
        return max(5.0, float(os.getenv("TRADING_STALE_FEED_SECONDS", "30")))
    except ValueError:
        return 30.0


def reconnect_delay(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    """Exponential backoff delay for WebSocket reconnect attempts."""
    n = max(0, int(attempt))
    return min(cap, base * (2 ** min(n, 8)))


def _bucket_start_iso(epoch_s: float, tf_seconds: int) -> str:
    bucket = int(epoch_s // tf_seconds) * tf_seconds
    return datetime.fromtimestamp(bucket, tz=IST).strftime("%Y-%m-%d %H:%M:%S")


class CandleBuilder:
    """Builds 1m, 5m, and 15m OHLCV candles from live ticks per symbol."""

    def __init__(self, timeframes: tuple[str, ...] = ("1m", "5m", "15m")) -> None:
        self.timeframes = [tf for tf in timeframes if tf in TIMEFRAMES_SECONDS]
        self._active: dict[tuple[str, str], dict[str, Any]] = {}
        self._history: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def on_tick(
        self,
        symbol: str,
        ltp: float,
        volume: float = 0.0,
        epoch_s: float | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Ingest one tick and return any newly closed (timeframe, candle) tuples."""
        sym = normalize_symbol(symbol)
        price = float(ltp)
        vol = max(0.0, float(volume or 0.0))
        ts = float(time.time() if epoch_s is None else epoch_s)
        closed: list[tuple[str, dict[str, Any]]] = []

        for tf in self.timeframes:
            key = (sym, tf)
            bucket = _bucket_start_iso(ts, TIMEFRAMES_SECONDS[tf])
            cur = self._active.get(key)
            if cur is None:
                self._active[key] = {
                    "ts": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": vol,
                }
            elif cur["ts"] == bucket:
                cur["high"] = max(cur["high"], price)
                cur["low"] = min(cur["low"], price)
                cur["close"] = price
                cur["volume"] += vol
            else:
                hist = self._history.setdefault(key, [])
                hist.append(dict(cur))
                if len(hist) > 300:
                    del hist[:-300]
                closed.append((tf, dict(cur)))
                self._active[key] = {
                    "ts": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": vol,
                }
        return closed

    def get_candles_df(self, symbol: str, timeframe: str) -> pd.DataFrame:
        key = (normalize_symbol(symbol), timeframe)
        rows = list(self._history.get(key) or [])
        cur = self._active.get(key)
        if cur is not None:
            rows.append(dict(cur))
        if not rows:
            return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
        return pd.DataFrame(rows)


def evaluate_code_alerts(
    symbol: str,
    ltp: float,
    candles_df: pd.DataFrame | None = None,
    key_levels: list[float] | None = None,
    prev_ltp: float | None = None,
    open_positions: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Pure code-only alert rules (NO LLM!). Triggers on breakout, SL/target touch, level break."""
    alerts: list[dict[str, Any]] = []
    sym = normalize_symbol(symbol)

    # 1) Stop-loss / Target touch on open positions
    positions = open_positions if open_positions is not None else journal.get_trades("paper", status="OPEN", limit=200)
    for pos in positions:
        if normalize_symbol(pos["symbol"]) != sym:
            continue
        side = str(pos["side"]).upper()
        sl = float(pos["stop"])
        tgt = float(pos["target"]) if pos.get("target") is not None else None
        hit_sl = (side == "BUY" and ltp <= sl) or (side == "SELL" and ltp >= sl)
        hit_tgt = tgt is not None and ((side == "BUY" and ltp >= tgt) or (side == "SELL" and ltp <= tgt))
        if hit_sl:
            alerts.append(
                {
                    "type": "alert",
                    "kind": "stop_loss_touch",
                    "symbol": sym,
                    "title": f"SL Hit: {sym} (#{pos['id']})",
                    "message": f"{side} #{pos['id']} touched stop-loss {sl} (LTP {ltp}).",
                    "price": ltp,
                    "level": sl,
                    "trade_id": pos["id"],
                }
            )
        elif hit_tgt:
            alerts.append(
                {
                    "type": "alert",
                    "kind": "target_touch",
                    "symbol": sym,
                    "title": f"Target Hit: {sym} (#{pos['id']})",
                    "message": f"{side} #{pos['id']} touched target {tgt} (LTP {ltp}).",
                    "price": ltp,
                    "level": tgt,
                    "trade_id": pos["id"],
                }
            )

    # 2) Key level break
    if prev_ltp is not None and key_levels:
        for lv in key_levels:
            lv_f = float(lv)
            if prev_ltp < lv_f <= ltp:
                alerts.append(
                    {
                        "type": "alert",
                        "kind": "level_break_up",
                        "symbol": sym,
                        "title": f"Level Break Up: {sym}",
                        "message": f"{sym} crossed above {lv_f} (LTP {ltp}).",
                        "price": ltp,
                        "level": lv_f,
                    }
                )
            elif prev_ltp > lv_f >= ltp:
                alerts.append(
                    {
                        "type": "alert",
                        "kind": "level_break_down",
                        "symbol": sym,
                        "title": f"Level Break Down: {sym}",
                        "message": f"{sym} crossed below {lv_f} (LTP {ltp}).",
                        "price": ltp,
                        "level": lv_f,
                    }
                )

    # 3) Breakout + volume on candle history
    if candles_df is not None and len(candles_df) >= 22:
        bo = detect_breakout(candles_df, lookback=20)
        if bo["signal"] in ("bullish_breakout", "bearish_breakout"):
            alerts.append(
                {
                    "type": "alert",
                    "kind": bo["signal"],
                    "symbol": sym,
                    "title": f"{bo['signal'].replace('_', ' ').title()}: {sym}",
                    "message": (
                        f"{sym} {bo['signal']} @ {bo['level']} "
                        f"(vol_confirmed={bo['volume_confirmed']}, LTP {ltp})."
                    ),
                    "price": ltp,
                    "level": bo["level"],
                    "volume_confirmed": bo["volume_confirmed"],
                }
            )

    return alerts


def _credentials_configured() -> bool:
    return all(
        (os.getenv(k) or "").strip()
        for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")
    )


class LiveFeedManager:
    """Manages Angel One SmartAPI WebSocket V2 ticks, candle building, stale detection & code alerts."""

    def __init__(
        self,
        on_tick: Callable[[dict[str, Any]], None] | None = None,
        on_alert: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        on_stale: Callable[[], None] | None = None,
    ) -> None:
        self._on_tick = on_tick
        self._on_alert = on_alert
        self._on_status = on_status
        self._on_stale = on_stale

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._ws_client = None

        self._status: str = "disconnected"  # disconnected | connecting | connected | stale
        self._last_error: str = ""
        self._last_tick_mono: float = 0.0
        self._last_tick_iso: str = ""
        self._last_prices: dict[str, float] = {}
        self._subscribed: list[str] = []
        self._token_to_sym: dict[str, str] = {}
        self._key_levels: dict[str, list[float]] = {}
        self._alert_cooldowns: dict[str, float] = {}
        self._candles = CandleBuilder()
        self._analyzers: dict[tuple[str, str], IncrementalAnalyzer] = {}

    def set_callbacks(self, on_tick=None, on_alert=None, on_status=None, on_stale=None) -> None:
        if on_tick is not None:
            self._on_tick = on_tick
        if on_alert is not None:
            self._on_alert = on_alert
        if on_status is not None:
            self._on_status = on_status
        if on_stale is not None:
            self._on_stale = on_stale

    def set_key_levels(self, symbol: str, levels: list[float]) -> None:
        with self._lock:
            self._key_levels[normalize_symbol(symbol)] = [float(x) for x in levels]

    def get_subscription_symbols(self, symbols: list[str] | None = None) -> list[str]:
        raw = symbols if symbols is not None else get_watchlist()
        out: list[str] = []
        for s in raw:
            n = normalize_symbol(s)
            if n and n not in out:
                out.append(n)
            if len(out) >= MAX_WATCHLIST_SYMBOLS:
                break
        return out

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            age = (
                round(time.monotonic() - self._last_tick_mono, 1)
                if self._last_tick_mono > 0
                else None
            )
            return {
                "feed_status": self._status,
                "market_open": is_market_open(),
                "stale_threshold_s": stale_feed_threshold_s(),
                "last_tick_age_s": age,
                "last_tick_ts": self._last_tick_iso,
                "last_prices": dict(self._last_prices),
                "subscribed": list(self._subscribed),
                "credentials_configured": _credentials_configured(),
                "last_error": self._last_error,
            }

    def _emit_status(self) -> None:
        if self._on_status is not None:
            try:
                self._on_status(self.get_status())
            except Exception:
                pass

    def _emit_alert(self, alert: dict[str, Any], cooldown_s: float = 60.0) -> None:
        key = f"{alert.get('kind')}:{alert.get('symbol')}:{alert.get('level')}:{alert.get('trade_id', '')}"
        now = time.monotonic()
        with self._lock:
            last = self._alert_cooldowns.get(key, 0.0)
            if now - last < cooldown_s:
                return
            self._alert_cooldowns[key] = now
        if self._on_alert is not None:
            try:
                self._on_alert(alert)
            except Exception:
                pass

    def check_stale(self, now_mono: float | None = None) -> bool:
        """Return True if feed is stale (no tick for > stale_threshold_s)."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        threshold = stale_feed_threshold_s()
        became_stale = False
        with self._lock:
            if self._status == "connected" and self._last_tick_mono > 0:
                if now - self._last_tick_mono > threshold:
                    self._status = "stale"
                    became_stale = True
            is_stale = self._status == "stale"
        if became_stale:
            self._emit_status()
            self._emit_alert(
                {
                    "type": "alert",
                    "kind": "feed_stale",
                    "symbol": "FEED",
                    "title": "FEED STALE",
                    "message": f"No live tick received for >{int(threshold)}s. Auto orders blocked.",
                },
                cooldown_s=30.0,
            )
            if self._on_stale is not None:
                try:
                    self._on_stale()
                except Exception:
                    pass
        return is_stale

    def ingest_tick(
        self,
        symbol: str,
        ltp: float,
        volume: float = 0.0,
        epoch_s: float | None = None,
    ) -> dict[str, Any]:
        """Process one tick: update state, build 1m/5m/15m candles, run code-only alerts."""
        sym = normalize_symbol(symbol)
        price = round(float(ltp), 2)
        ts_epoch = float(time.time() if epoch_s is None else epoch_s)
        ts_iso = datetime.fromtimestamp(ts_epoch, tz=IST).strftime("%Y-%m-%d %H:%M:%S")

        with self._lock:
            prev_ltp = self._last_prices.get(sym)
            self._last_prices[sym] = price
            self._last_tick_mono = time.monotonic()
            self._last_tick_iso = ts_iso
            was_not_connected = self._status != "connected"
            self._status = "connected"
            levels = list(self._key_levels.get(sym) or [])

        if was_not_connected:
            self._emit_status()

        tick_payload = {
            "type": "tick",
            "symbol": sym,
            "ltp": price,
            "volume": float(volume or 0.0),
            "ts": ts_iso,
            "feed_status": "connected",
        }
        if self._on_tick is not None:
            try:
                self._on_tick(tick_payload)
            except Exception:
                pass

        closed = self._candles.on_tick(sym, price, volume=volume, epoch_s=ts_epoch)
        for tf, candle in closed:
            key = (sym, tf)
            an = self._analyzers.get(key)
            if an is None:
                an = IncrementalAnalyzer(sym, tf)
                self._analyzers[key] = an
            an.update(candle)

        df_check = self._candles.get_candles_df(sym, "1m") if closed else None
        alerts = evaluate_code_alerts(
            sym,
            price,
            candles_df=df_check,
            key_levels=levels,
            prev_ltp=prev_ltp,
        )
        for alert in alerts:
            self._emit_alert(alert)
        return {"tick": tick_payload, "closed_candles": closed, "alerts": alerts}

    def start(self) -> tuple[bool, str]:
        if not _credentials_configured():
            with self._lock:
                self._last_error = "Angel One credentials missing in .env (ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET)."
                self._status = "disconnected"
            self._emit_status()
            return False, self._last_error

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True, "Live feed already running."
            self._stop_event.clear()
            self._status = "connecting"
            self._last_error = ""
            self._subscribed = self.get_subscription_symbols()

        self._emit_status()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._watchdog_thread = threading.Thread(target=self._watchdog_loop, daemon=True)
        self._thread.start()
        self._watchdog_thread.start()
        return True, f"Connecting Angel One WebSocket V2 for {self._subscribed}"

    def stop(self) -> None:
        self._stop_event.set()
        ws = self._ws_client
        self._ws_client = None
        if ws is not None:
            try:
                ws.close_connection()
            except Exception:
                pass
        with self._lock:
            self._status = "disconnected"
        self._emit_status()

    def _watchdog_loop(self) -> None:
        while not self._stop_event.wait(timeout=2.0):
            self.check_stale()

    def _run_loop(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            try:
                import pyotp
                from SmartApi import SmartConnect
                from SmartApi.smartWebSocketV2 import SmartWebSocketV2

                api_key = os.getenv("ANGEL_API_KEY", "").strip()
                client_code = os.getenv("ANGEL_CLIENT_CODE", "").strip()
                pin = os.getenv("ANGEL_PIN", "").strip()
                totp_secret = os.getenv("ANGEL_TOTP_SECRET", "").strip()

                totp = pyotp.TOTP(totp_secret).now()
                smart = SmartConnect(api_key=api_key)
                session = smart.generateSession(client_code, pin, totp)
                if not session or not session.get("status"):
                    raise RuntimeError(f"Angel One login failed: {(session or {}).get('message', 'unknown')}")

                jwt_token = session["data"]["jwtToken"]
                feed_token = smart.getfeedToken()

                token_groups: dict[int, list[str]] = {}
                token_map: dict[str, str] = {}
                for sym in self.get_subscription_symbols():
                    spec = DEFAULT_ANGEL_TOKENS.get(sym)
                    if not spec:
                        continue
                    ex = int(spec["exchangeType"])
                    tok = str(spec["token"])
                    token_groups.setdefault(ex, []).append(tok)
                    token_map[tok] = sym

                token_list = [
                    {"exchangeType": ex, "tokens": toks}
                    for ex, toks in token_groups.items()
                ]
                if not token_list:
                    raise RuntimeError("No mapped Angel One tokens for current watchlist.")

                with self._lock:
                    self._token_to_sym = token_map

                sws = SmartWebSocketV2(
                    auth_token=jwt_token,
                    api_key=api_key,
                    client_code=client_code,
                    feed_token=feed_token,
                    max_retry_attempt=3,
                    retry_strategy=1,
                    retry_delay=5,
                    retry_multiplier=2,
                    retry_duration=60,
                )
                self._ws_client = sws

                def _on_open(_wsapp):
                    sws.subscribe("jessi_trading", 1, token_list)

                def _on_data(_wsapp, message):
                    if isinstance(message, dict) and "token" in message and "last_traded_price" in message:
                        tok = str(message["token"])
                        sym = self._token_to_sym.get(tok)
                        if sym:
                            ltp = float(message["last_traded_price"]) / 100.0
                            vol = float(message.get("volume_trade_for_the_day") or 0.0)
                            self.ingest_tick(sym, ltp, volume=vol)

                def _on_error(_wsapp, err):
                    with self._lock:
                        self._last_error = str(err)[:200]

                def _on_close(_wsapp):
                    with self._lock:
                        if not self._stop_event.is_set() and self._status == "connected":
                            self._status = "stale"
                    self._emit_status()

                sws.on_open = _on_open
                sws.on_data = _on_data
                sws.on_error = _on_error
                sws.on_close = _on_close
                attempt = 0
                sws.connect()
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)[:200]
                    self._status = "disconnected"
                logger.warning("Angel One live feed error (attempt %d): %s", attempt + 1, exc)
                self._emit_status()
                delay = reconnect_delay(attempt)
                attempt += 1
                if self._stop_event.wait(timeout=delay):
                    break


live_feed = LiveFeedManager()
