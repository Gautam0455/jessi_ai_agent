from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable

from server.trading.backtest import run_backtest
from server.trading.data import fetch_ohlcv
from server.trading.news import refresh_daily_news
from server.trading.report import generate_report
from server.trading.trading_brain import get_watchlist, run_symbol_analysis

logger = logging.getLogger("jessi.trading.scanner")

_scheduler = None
_sched_lock = threading.Lock()


def scan_watchlist(
    timeframe: str = "1d",
    use_llm: bool = True,
    on_report: Callable[[dict[str, Any]], None] | None = None,
    symbols: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Run daily news check FIRST, then scan watchlist, render charts, backtest & store reports."""
    try:
        refresh_daily_news()
    except Exception as exc:
        logger.warning("Pre-scan news refresh skipped: %s", exc)
    targets = symbols if symbols is not None else get_watchlist()
    cards: list[dict[str, Any]] = []
    for sym in targets:
        try:
            analysis = run_symbol_analysis(sym, timeframe=timeframe, include_chart=True)
            if "error" in analysis:
                logger.warning("Scan skipped %s: %s", sym, analysis["error"])
                continue
            df = fetch_ohlcv(sym, timeframe=timeframe, use_cache=True)
            bt = run_backtest(df, sym, strategy="sma_crossover", timeframe=timeframe) if len(df) >= 120 else None
            card = generate_report(
                analysis,
                backtest_summary=bt,
                trigger_key=f"daily_scan_{timeframe}",
                use_llm=use_llm,
                persist=True,
            )
            if card is not None:
                cards.append(card)
                if on_report is not None:
                    try:
                        on_report(card)
                    except Exception as exc:
                        logger.warning("on_report callback failed: %s", exc)
        except Exception as exc:
            logger.warning("Scan failed for %s: %s", sym, exc)
    return cards


def start_scanner(on_report: Callable[[dict[str, Any]], None] | None = None) -> bool:
    """Start in-process APScheduler cron job at 15:45 IST (Mon–Fri)."""
    global _scheduler
    if os.getenv("TRADING_SCANNER_ENABLED", "true").lower() not in ("1", "true", "yes"):
        return False
    with _sched_lock:
        if _scheduler is not None:
            return True
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger

        sched = BackgroundScheduler(timezone="Asia/Kolkata")
        sched.add_job(
            func=refresh_daily_news,
            trigger=CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone="Asia/Kolkata"),
            id="daily_news_check",
            replace_existing=True,
            max_instances=1,
        )
        sched.add_job(
            func=scan_watchlist,
            trigger=CronTrigger(day_of_week="mon-fri", hour=15, minute=45, timezone="Asia/Kolkata"),
            kwargs={"timeframe": "1d", "use_llm": True, "on_report": on_report},
            id="daily_watchlist_scan",
            replace_existing=True,
            max_instances=1,
        )
        sched.start()
        _scheduler = sched
        logger.info("Trading jobs scheduled: news check 08:45 IST, daily scan 15:45 IST (Mon-Fri).")
        return True


def stop_scanner() -> None:
    global _scheduler
    with _sched_lock:
        if _scheduler is not None:
            try:
                _scheduler.shutdown(wait=False)
            except Exception:
                pass
            _scheduler = None


def scanner_status() -> dict[str, Any]:
    with _sched_lock:
        if _scheduler is None:
            return {
                "running": False,
                "schedule": "15:45 IST Mon-Fri",
                "next_run": None,
                "news_schedule": "08:45 IST Mon-Fri",
                "news_next_run": None,
            }
        job = _scheduler.get_job("daily_watchlist_scan")
        njob = _scheduler.get_job("daily_news_check")
        return {
            "running": True,
            "schedule": "15:45 IST Mon-Fri",
            "next_run": str(job.next_run_time) if job and job.next_run_time else None,
            "news_schedule": "08:45 IST Mon-Fri",
            "news_next_run": str(njob.next_run_time) if njob and njob.next_run_time else None,
        }
