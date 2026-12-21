"""Optional fixed-IPv4 Mumbai VPS bridge for Angel One SmartAPI orders.

Run this lightweight FastAPI server on a Mumbai VPS whose static public IPv4 is
whitelisted on smartapi.angelone.in. Connect privately over Tailscale — NEVER
expose this port publicly to the internet.

VPS run command:
    uvicorn server.trading.broker.vps_bridge:bridge_app --host <TAILSCALE_IP> --port 8100
"""

from __future__ import annotations

import hmac
import json
import os
import urllib.request
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from server.trading.broker.angel_one import AngelOneBroker, _redact
from server.trading.broker.base import BrokerBase


def _bridge_token() -> str:
    return (os.getenv("VPS_BRIDGE_TOKEN") or "").strip()


def _verify_auth(authorization: str | None) -> None:
    expected = _bridge_token()
    if not expected:
        raise HTTPException(status_code=503, detail="VPS_BRIDGE_TOKEN not configured on bridge.")
    raw = str(authorization or "").strip()
    if not raw.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token.")
    provided = raw[len("Bearer ") :].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid bridge token.")


bridge_app = FastAPI(title="Jessi Angel One VPS Bridge")


class BridgeOrderRequest(BaseModel):
    symbol: str
    side: str
    qty: int
    order_type: str = "LIMIT"
    price: float | None = None
    stop_loss: float
    target: float | None = None
    strategy: str = "manual_live"
    reason: str = ""
    emotion_note: str = ""
    idempotency_key: str = ""
    exchange: str = "NFO"
    symboltoken: str = ""
    product_type: str = "INTRADAY"


class BridgeCancelRequest(BaseModel):
    order_id: str
    variety: str = "NORMAL"


@bridge_app.get("/health")
def bridge_health():
    return {"status": "ok", "service": "angel_one_vps_bridge"}


@bridge_app.post("/order")
def bridge_place_order(req: BridgeOrderRequest, authorization: str | None = Header(default=None)):
    _verify_auth(authorization)
    return AngelOneBroker().place_order(**req.model_dump())


@bridge_app.post("/cancel")
def bridge_cancel_order(req: BridgeCancelRequest, authorization: str | None = Header(default=None)):
    _verify_auth(authorization)
    return AngelOneBroker().cancel_order(req.order_id, variety=req.variety)


@bridge_app.post("/cancel-all")
def bridge_cancel_all(authorization: str | None = Header(default=None)):
    _verify_auth(authorization)
    return AngelOneBroker().cancel_all_open_orders()


@bridge_app.get("/quote")
def bridge_quote(symbol: str, exchange: str = "NFO", symboltoken: str = "", authorization: str | None = Header(default=None)):
    _verify_auth(authorization)
    return AngelOneBroker().quote(symbol, exchange=exchange, symboltoken=symboltoken)


@bridge_app.get("/funds")
def bridge_funds(authorization: str | None = Header(default=None)):
    _verify_auth(authorization)
    return AngelOneBroker().funds()


@bridge_app.get("/positions")
def bridge_positions(authorization: str | None = Header(default=None)):
    _verify_auth(authorization)
    return {"positions": AngelOneBroker().positions()}


class RemoteAngelOneBroker(BrokerBase):
    """Client adapter running on your laptop/phone server, forwarding orders to the VPS bridge."""

    def __init__(self, base_url: str | None = None, token: str | None = None, timeout_s: float = 10.0) -> None:
        self.base_url = str(base_url if base_url is not None else os.getenv("ANGEL_VPS_BRIDGE_URL", "")).rstrip("/")
        self.token = str(token if token is not None else os.getenv("VPS_BRIDGE_TOKEN", "")).strip()
        self.timeout_s = float(timeout_s)

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.base_url or not self.token:
            return {"ok": False, "error": "ANGEL_VPS_BRIDGE_URL or VPS_BRIDGE_TOKEN not configured."}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return {"ok": False, "error": _redact(f"VPS bridge error: {exc}")}

    def place_order(self, symbol: str, side: str, qty: int, **kwargs) -> dict[str, Any]:
        payload = {"symbol": symbol, "side": side, "qty": int(qty), **kwargs}
        return self._request("POST", "/order", payload)

    def cancel_order(self, order_id: str, variety: str = "NORMAL") -> dict[str, Any]:
        return self._request("POST", "/cancel", {"order_id": order_id, "variety": variety})

    def cancel_all_open_orders(self) -> dict[str, Any]:
        return self._request("POST", "/cancel-all", {})

    def quote(self, symbol: str, exchange: str = "NFO", symboltoken: str = "") -> dict[str, Any]:
        from urllib.parse import urlencode

        qs = urlencode({"symbol": symbol, "exchange": exchange, "symboltoken": symboltoken})
        return self._request("GET", f"/quote?{qs}")

    def funds(self) -> dict[str, Any]:
        return self._request("GET", "/funds")

    def positions(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/positions")
        return list(res.get("positions") or [])


def get_live_broker() -> BrokerBase:
    """Return RemoteAngelOneBroker if VPS bridge URL is set, else local AngelOneBroker."""
    if (os.getenv("ANGEL_VPS_BRIDGE_URL") or "").strip():
        return RemoteAngelOneBroker()
    return AngelOneBroker()
