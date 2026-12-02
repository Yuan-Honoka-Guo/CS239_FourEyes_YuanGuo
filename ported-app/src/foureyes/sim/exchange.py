"""Mock exchange and matching model (design doc 9.3). Shared by live replay and backtests."""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from ..core.clock import SimClock
from ..core.timeutil import MARKET_CLOSE, MARKET_OPEN, iso, parse_ts
from .data import Bar


class MockExchange:
    def __init__(self, clock: SimClock, params: dict[str, Any], id_prefix: str = "X"):
        self.clock = clock
        self.slippage = params.get("slippage_bps", 2) / 10_000
        self.comm_per_share = params.get("commission_per_share", 0.005)
        self.comm_min = params.get("commission_min", 1.0)
        self.volume_cap = params.get("volume_cap_pct", 10) / 100
        self.orders: dict[str, dict[str, Any]] = {}
        self.fills: list[dict[str, Any]] = []
        self._prefix = id_prefix
        self._n = 0
        self._nf = 0

    def _in_session(self, ts: datetime) -> bool:
        return ts.weekday() < 5 and MARKET_OPEN <= ts.timetz().replace(tzinfo=None) < MARKET_CLOSE

    def submit(self, order: dict[str, Any]) -> dict[str, Any]:
        self._n += 1
        xid = f"{self._prefix}-{self._n:05d}"
        now = self.clock.now()
        if not self._in_session(now):
            return {"exchange_order_id": xid, "status": "rejected", "reason": "market closed"}
        if order["qty"] <= 0:
            return {"exchange_order_id": xid, "status": "rejected", "reason": "quantity must be positive"}
        self.orders[xid] = {"exchange_order_id": xid, "order_id": order["id"], "account_id": order["account_id"],
                            "owner": order.get("owner", "pm"), "symbol": order["symbol"], "side": order["side"],
                            "qty": float(order["qty"]), "filled": 0.0, "order_type": order["order_type"],
                            "limit_price": order.get("limit_price"), "submitted_at": iso(now), "status": "open"}
        return {"exchange_order_id": xid, "status": "accepted", "reason": ""}

    def cancel(self, xid: str) -> dict[str, Any]:
        o = self.orders.get(xid)
        if o is None:
            return {"exchange_order_id": xid, "status": "unknown"}
        if o["status"] in ("open", "partially_filled"):
            o["status"] = "cancelled"
        return {"exchange_order_id": xid, "status": o["status"]}

    def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return [o for o in self.orders.values() if o["status"] in ("open", "partially_filled")
                and (symbol is None or o["symbol"] == symbol)]

    def on_bar(self, symbol: str, bar: Bar) -> list[dict[str, Any]]:
        """Match open orders submitted before this bar started against it."""
        new_fills = []
        capacity = math.floor(bar.volume * self.volume_cap)
        for o in self.open_orders(symbol):
            if parse_ts(o["submitted_at"]) > bar.ts or capacity <= 0:
                continue
            buy = o["side"] == "buy"
            if o["order_type"] == "market":
                price = bar.open * (1 + self.slippage if buy else 1 - self.slippage)
            else:
                limit = float(o["limit_price"])
                if (buy and bar.low > limit) or (not buy and bar.high < limit):
                    continue
                price = limit
            qty = min(o["qty"] - o["filled"], capacity)
            capacity -= qty
            o["filled"] += qty
            o["status"] = "filled" if o["filled"] >= o["qty"] else "partially_filled"
            self._nf += 1
            fill = {"fill_id": f"F-{self._nf:05d}", "exchange_order_id": o["exchange_order_id"],
                    "order_id": o["order_id"], "account_id": o["account_id"], "owner": o["owner"],
                    "symbol": symbol, "side": o["side"], "qty": qty, "price": round(price, 4),
                    "commission": round(max(self.comm_min, self.comm_per_share * qty), 4), "ts": iso(bar.ts)}
            self.fills.append(fill)
            new_fills.append(fill)
        return new_fills

    def get_fills(self, account_id: str | None = None, since: datetime | None = None) -> list[dict[str, Any]]:
        return [f for f in self.fills if (account_id is None or f["account_id"] == account_id)
                and (since is None or parse_ts(f["ts"]) >= since)]
