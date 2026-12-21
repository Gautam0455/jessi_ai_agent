# Jessi AI Agent + Isolated Trading Module

Personal Windows AI assistant (voice, chat, desktop UI control) with a separate **Trading** tab focused on **NIFTY 50 Options** via **Angel One SmartAPI**.

## Run

```bat
start_jessi.bat
```
Or directly:
```powershell
venv\Scripts\python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
```
- Keep the server bound to `127.0.0.1` and expose to phone **only via `tailscale serve`** (never `tailscale funnel`).
- Keep `ALLOWED_ORIGINS` set in `.env` for WebSocket origin verification (`/ws`, `/ws/trading`, `/ws/live`).

## Trading Module (`server/trading/`)
Fully isolated from normal Jessi chat: separate `Trading` tab, `/ws/trading` (`step_limit=5`), `/ws/live`, SQLite tables (`trading_messages`, `trading_audit`, `paper_trades`, `live_trades`, `trading_reports`, `ohlcv_cache`), and ChromaDB collections (`trading_chat`, `trading_kb`). Normal `/ws` Jessi cannot call any trading or broker tool.

- **`kb.py` + `knowledge/`**: PDF/txt/md RAG ingest (`chunk=900`, `overlap=150`, `intfloat/multilingual-e5-small`) into `trading_kb`.
  ```powershell
  venv\Scripts\python -m server.trading.kb
  ```
- **`data.py` / `analysis.py` / `patterns.py` / `chart.py`**: `DataSource` interface + cached `yfinance` `.NS`/`^NSEI` OHLCV, SMA/EMA 20/50/200, RSI 14, MACD, Bollinger, ATR, swing S/R, breakout, candlestick & chart patterns (compact JSON only to LLM), candlestick PNG served at `/chart/<name>`.
- **`backtest.py` / `journal.py` / `broker/paper.py`**: SMA crossover, RSI mean reversion, range breakout with brokerage/STT/slippage, 70/30 out-of-sample split, buy-and-hold compare, `approved_for_auto` gate, PaperBroker, and weekly journal review (FOMO/revenge flags).
- **`report.py` / `scanner.py`**: Rate-limited/deduped LLM explanation strictly from JSON + backtest + KB (falls back to code-only alert if providers fail). Daily APScheduler scan at `15:45 IST` (Mon-Fri).
- **`live.py`**: Angel One SmartAPI WebSocket V2 ticks (max 10 watchlist symbols), 1m/5m/15m candle builder, reconnect backoff, `FEED STALE` protection (blocks/disables Auto), IST market hours + NSE holidays, code-only live alerts.
- **`broker/angel_one.py`**: Official `smartapi-python` adapter with `pyotp` login, rate throttle, idempotency, secret redaction, and `cancel_all_open_orders()`.
- **`risk.py`**: Hard code-level limits (allowed symbols, max amount/qty, max daily loss, max orders/day, position limit, mandatory stop-loss, market hours only, explicit F&O/leverage opt-in, price sanity check, duplicate-order protection, Auto backtest-approval gate). Changing limits requires explicit phone approval (`POST /trading/risk/update` with `confirmed: true`).
- **Kill Switch**: Always-visible red button & `POST /kill` immediately stops Auto, resets to Paper, cancels open orders, and requires manual re-enable.

## Angel One SmartAPI & SEBI Setup
1. Copy `.env.example` to `.env` and fill `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_SECRET` (never commit `.env`).
2. Whitelist your **Static Public IPv4** address on `smartapi.angelone.in` (mandatory for live Place/Modify/Cancel order APIs under SEBI retail algo rules).
3. Test thoroughly in **Paper** mode before switching to **Manual Live** (tiny qty) or **Auto**.

## Tests

```powershell
venv\Scripts\python -m unittest tests.test_trading_step1 tests.test_trading_step2 tests.test_trading_step3 tests.test_trading_step4 tests.test_trading_step5 tests.test_trading_step6 tests.test_trading_step7 tests.test_trading_step8
```

> Disclaimer: Markets are uncertain and nothing is guaranteed. Educational/personal automation tool — always manage risk carefully.
