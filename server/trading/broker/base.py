from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


def calculate_indian_charges(
    price: float,
    qty: int,
    side: str,
    segment: str = "options",
    brokerage_per_order: float = 20.0,
) -> dict[str, float]:
    """Estimate Indian NSE/NFO statutory charges + flat brokerage for one order leg.

    Note: Verify exact current NSE/Budget statutory rates with Angel One contract notes
    before live trading.
    """
    turnover = max(0.0, float(price) * max(0, int(qty)))
    s = str(side or "").strip().upper()
    seg = str(segment or "options").strip().lower()

    brokerage = float(brokerage_per_order) if turnover > 0 else 0.0
    if seg == "options":
        # Options STT on sell-side premium; NSE turnover & stamp duty approx
        stt = turnover * 0.001 if s == "SELL" else 0.0
        exchange_txn = turnover * 0.0003503
        stamp_duty = turnover * 0.00003 if s == "BUY" else 0.0
    else:
        # Equity intraday approx
        stt = turnover * 0.00025 if s == "SELL" else 0.0
        exchange_txn = turnover * 0.0000297
        stamp_duty = turnover * 0.00003 if s == "BUY" else 0.0

    sebi_fee = turnover * 0.000001
    gst = 0.18 * (brokerage + exchange_txn + sebi_fee)
    total = brokerage + stt + exchange_txn + sebi_fee + stamp_duty + gst
    return {
        "turnover": round(turnover, 2),
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "exchange_txn": round(exchange_txn, 2),
        "sebi_fee": round(sebi_fee, 2),
        "stamp_duty": round(stamp_duty, 2),
        "gst": round(gst, 2),
        "total": round(total, 2),
    }


class BrokerBase(ABC):
    """Unified broker interface implemented by PaperBroker and Angel One adapter."""

    @abstractmethod
    def place_order(
        self,
        symbol: str,
        side: str,
        qty: int,
        order_type: str = "LIMIT",
        price: float | None = None,
        stop_loss: float | None = None,
        target: float | None = None,
        strategy: str = "manual",
        reason: str = "",
        emotion_note: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def cancel_order(self, order_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def positions(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def funds(self) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def quote(self, symbol: str) -> dict[str, Any]:
        raise NotImplementedError
