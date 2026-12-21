from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any

_TABLES = {"paper": "paper_trades", "live": "live_trades"}
_FOMO_WORDS = ("fomo", "chased", "late entry", "missed", "jaldi", "fear of missing")
_REVENGE_WORDS = ("revenge", "recover", "double", "angry", "gussa", "frustrated", "overtrade")


def _db_path() -> str:
    return os.getenv("TRADING_DB", os.getenv("JESSI_DB", "jessi_memory.db"))


def _table_for(mode: str) -> str:
    m = str(mode or "paper").strip().lower()
    if m not in _TABLES:
        raise ValueError(f"Invalid journal mode '{mode}'. Use 'paper' or 'live'.")
    return _TABLES[m]


def init_journal_db() -> None:
    con = sqlite3.connect(_db_path())
    try:
        with con:
            for tbl in _TABLES.values():
                con.execute(
                    f"CREATE TABLE IF NOT EXISTS {tbl} ("
                    "id INTEGER PRIMARY KEY, "
                    "symbol TEXT NOT NULL, "
                    "side TEXT NOT NULL, "
                    "entry REAL NOT NULL, "
                    "stop REAL NOT NULL, "
                    "target REAL, "
                    "qty INTEGER NOT NULL, "
                    "strategy TEXT DEFAULT 'manual', "
                    "reason TEXT DEFAULT '', "
                    "emotion_note TEXT DEFAULT '', "
                    "charges REAL DEFAULT 0.0, "
                    "exit_price REAL, "
                    "result_pnl REAL, "
                    "result_r REAL, "
                    "status TEXT DEFAULT 'OPEN', "
                    "opened_at TEXT DEFAULT (datetime('now', 'localtime')), "
                    "closed_at TEXT)"
                )
    finally:
        con.close()


def _row_to_dict(row: tuple) -> dict[str, Any]:
    return {
        "id": row[0],
        "symbol": row[1],
        "side": row[2],
        "entry": row[3],
        "stop": row[4],
        "target": row[5],
        "qty": row[6],
        "strategy": row[7],
        "reason": row[8],
        "emotion_note": row[9],
        "charges": row[10],
        "exit_price": row[11],
        "result_pnl": row[12],
        "result_r": row[13],
        "status": row[14],
        "opened_at": row[15],
        "closed_at": row[16],
    }


def log_trade(
    mode: str,
    symbol: str,
    side: str,
    entry: float,
    stop: float,
    qty: int,
    target: float | None = None,
    strategy: str = "manual",
    reason: str = "",
    emotion_note: str = "",
    charges: float = 0.0,
) -> int:
    init_journal_db()
    tbl = _table_for(mode)
    con = sqlite3.connect(_db_path())
    try:
        with con:
            cur = con.execute(
                f"INSERT INTO {tbl} "
                "(symbol, side, entry, stop, target, qty, strategy, reason, emotion_note, charges, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')",
                (
                    str(symbol).strip().upper(),
                    str(side).strip().upper(),
                    round(float(entry), 2),
                    round(float(stop), 2),
                    round(float(target), 2) if target is not None else None,
                    int(qty),
                    str(strategy or "manual").strip()[:60],
                    str(reason or "").strip()[:500],
                    str(emotion_note or "").strip()[:300],
                    round(float(charges or 0.0), 2),
                ),
            )
            return int(cur.lastrowid or 0)
    finally:
        con.close()


def close_trade(
    mode: str,
    trade_id: int,
    exit_price: float,
    exit_charges: float = 0.0,
    emotion_note: str = "",
) -> dict[str, Any]:
    init_journal_db()
    tbl = _table_for(mode)
    con = sqlite3.connect(_db_path())
    try:
        row = con.execute(
            f"SELECT id, symbol, side, entry, stop, target, qty, strategy, reason, emotion_note, charges, "
            f"exit_price, result_pnl, result_r, status, opened_at, closed_at FROM {tbl} WHERE id = ?",
            (int(trade_id),),
        ).fetchone()
        if not row:
            raise ValueError(f"Trade #{trade_id} not found in {tbl}.")
        trade = _row_to_dict(row)
        if trade["status"] != "OPEN":
            raise ValueError(f"Trade #{trade_id} is already {trade['status']}.")

        entry = float(trade["entry"])
        stop = float(trade["stop"])
        qty = int(trade["qty"])
        ex = round(float(exit_price), 2)
        total_charges = round(float(trade["charges"] or 0.0) + float(exit_charges or 0.0), 2)

        direction = 1.0 if trade["side"] == "BUY" else -1.0
        gross_pnl = (ex - entry) * qty * direction
        net_pnl = round(gross_pnl - total_charges, 2)
        risk_amt = max(abs(entry - stop) * qty, 1e-6)
        r_multiple = round(net_pnl / risk_amt, 2)

        merged_emotion = trade["emotion_note"]
        if emotion_note and str(emotion_note).strip():
            merged_emotion = (
                f"{merged_emotion} | exit: {str(emotion_note).strip()}"
                if merged_emotion
                else str(emotion_note).strip()
            )[:300]

        with con:
            con.execute(
                f"UPDATE {tbl} SET exit_price = ?, charges = ?, result_pnl = ?, result_r = ?, "
                "emotion_note = ?, status = 'CLOSED', closed_at = datetime('now', 'localtime') WHERE id = ?",
                (ex, total_charges, net_pnl, r_multiple, merged_emotion, int(trade_id)),
            )
            updated = con.execute(
                f"SELECT id, symbol, side, entry, stop, target, qty, strategy, reason, emotion_note, charges, "
                f"exit_price, result_pnl, result_r, status, opened_at, closed_at FROM {tbl} WHERE id = ?",
                (int(trade_id),),
            ).fetchone()
        return _row_to_dict(updated)
    finally:
        con.close()


def get_trades(mode: str = "paper", status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    init_journal_db()
    tbl = _table_for(mode)
    con = sqlite3.connect(_db_path())
    try:
        if status:
            rows = con.execute(
                f"SELECT id, symbol, side, entry, stop, target, qty, strategy, reason, emotion_note, charges, "
                f"exit_price, result_pnl, result_r, status, opened_at, closed_at FROM {tbl} "
                "WHERE status = ? ORDER BY id DESC LIMIT ?",
                (str(status).upper(), max(1, int(limit or 50))),
            ).fetchall()
        else:
            rows = con.execute(
                f"SELECT id, symbol, side, entry, stop, target, qty, strategy, reason, emotion_note, charges, "
                f"exit_price, result_pnl, result_r, status, opened_at, closed_at FROM {tbl} "
                "ORDER BY id DESC LIMIT ?",
                (max(1, int(limit or 50)),),
            ).fetchall()
    finally:
        con.close()
    return [_row_to_dict(r) for r in rows]


def weekly_review(mode: str = "paper", days: int = 7) -> dict[str, Any]:
    init_journal_db()
    tbl = _table_for(mode)
    cutoff = (datetime.now() - timedelta(days=max(1, int(days or 7)))).strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(_db_path())
    try:
        rows = con.execute(
            f"SELECT id, symbol, side, entry, stop, target, qty, strategy, reason, emotion_note, charges, "
            f"exit_price, result_pnl, result_r, status, opened_at, closed_at FROM {tbl} "
            "WHERE opened_at >= ? ORDER BY id ASC",
            (cutoff,),
        ).fetchall()
    finally:
        con.close()

    trades = [_row_to_dict(r) for r in rows]
    closed = [t for t in trades if t["status"] == "CLOSED"]
    wins = [t for t in closed if float(t["result_pnl"] or 0.0) > 0]
    losses = [t for t in closed if float(t["result_pnl"] or 0.0) < 0]

    total_pnl = round(sum(float(t["result_pnl"] or 0.0) for t in closed), 2)
    total_charges = round(sum(float(t["charges"] or 0.0) for t in trades), 2)
    avg_r = round(sum(float(t["result_r"] or 0.0) for t in closed) / len(closed), 2) if closed else 0.0
    win_rate = round((len(wins) / len(closed)) * 100.0, 2) if closed else 0.0

    fomo_flags: list[dict[str, Any]] = []
    revenge_flags: list[dict[str, Any]] = []
    mistakes: list[str] = []

    prev_loss_time: datetime | None = None
    for t in trades:
        txt = f"{t.get('emotion_note') or ''} {t.get('reason') or ''}".lower()
        if any(w in txt for w in _FOMO_WORDS):
            fomo_flags.append({"trade_id": t["id"], "symbol": t["symbol"], "note": t.get("emotion_note") or t.get("reason")})
        if any(w in txt for w in _REVENGE_WORDS):
            revenge_flags.append({"trade_id": t["id"], "symbol": t["symbol"], "note": t.get("emotion_note") or t.get("reason")})

        # Flag quick re-entry within 15 minutes after a losing trade
        try:
            opened_dt = datetime.strptime(str(t["opened_at"])[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            opened_dt = None
        if prev_loss_time is not None and opened_dt is not None:
            if 0 <= (opened_dt - prev_loss_time).total_seconds() <= 900:
                revenge_flags.append(
                    {"trade_id": t["id"], "symbol": t["symbol"], "note": "Re-entered within 15 min after a loss"}
                )
        if t["status"] == "CLOSED" and float(t["result_pnl"] or 0.0) < 0:
            try:
                prev_loss_time = datetime.strptime(str(t["closed_at"])[:19], "%Y-%m-%d %H:%M:%S")
            except Exception:
                prev_loss_time = opened_dt

        # Flag oversized stop-loss breach (< -1.5R)
        if t["status"] == "CLOSED" and float(t["result_r"] or 0.0) < -1.5:
            mistakes.append(f"Trade #{t['id']} ({t['symbol']}) lost {t['result_r']}R (>1.5R breach).")

    if fomo_flags:
        mistakes.append(f"{len(fomo_flags)} FOMO flag(s) detected — avoid chasing extended moves.")
    if revenge_flags:
        mistakes.append(f"{len(revenge_flags)} potential revenge-trade flag(s) detected.")

    return {
        "mode": mode,
        "days": int(days or 7),
        "total_trades": len(trades),
        "closed_trades": len(closed),
        "open_trades": len(trades) - len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": win_rate,
        "avg_r": avg_r,
        "total_pnl": total_pnl,
        "total_charges": total_charges,
        "fomo_flags": fomo_flags,
        "revenge_flags": revenge_flags,
        "mistakes": mistakes,
    }
