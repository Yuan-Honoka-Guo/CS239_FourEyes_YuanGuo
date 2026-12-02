"""Account ledger (design doc 9.4). Positions carry an `owner` (pm, strategy:<id>, unwind)."""
from __future__ import annotations

from typing import Any, Callable

PriceFn = Callable[[str], float | None]


class Ledger:
    def __init__(self, accounts: dict[str, dict[str, Any]]):
        self.accounts: dict[str, dict[str, Any]] = {}
        for acc_id, acc in accounts.items():
            self.accounts[acc_id] = {"cash": float(acc["nav"]), "start_nav": float(acc["nav"]),
                                     "positions": {}, "realized_today": 0.0, "applied": set()}

    def _pos(self, account_id: str, symbol: str, owner: str) -> dict[str, Any]:
        positions = self.accounts[account_id]["positions"]
        return positions.setdefault(f"{symbol}|{owner}", {"symbol": symbol, "owner": owner, "qty": 0.0,
                                                          "avg_price": 0.0})

    def apply_fill(self, fill: dict[str, Any]) -> bool:
        acc = self.accounts[fill["account_id"]]
        if fill["fill_id"] in acc["applied"]:
            return False
        acc["applied"].add(fill["fill_id"])
        sign = 1 if fill["side"] == "buy" else -1
        qty, price = float(fill["qty"]), float(fill["price"])
        acc["cash"] -= sign * qty * price + fill.get("commission", 0.0)
        acc["realized_today"] -= fill.get("commission", 0.0)
        pos = self._pos(fill["account_id"], fill["symbol"], fill.get("owner", "pm"))
        old = pos["qty"]
        new = old + sign * qty
        if old == 0 or (old > 0) == (sign > 0):          # opening or adding
            pos["avg_price"] = (abs(old) * pos["avg_price"] + qty * price) / abs(new) if new else 0.0
        else:                                             # reducing / flipping
            closed = min(abs(old), qty)
            acc["realized_today"] += closed * (price - pos["avg_price"]) * (1 if old > 0 else -1)
            if abs(new) > 0 and (new > 0) != (old > 0):
                pos["avg_price"] = price
            elif new == 0:
                pos["avg_price"] = 0.0
        pos["qty"] = new
        return True

    def transfer_owner(self, account_id: str, from_owner: str, to_owner: str) -> list[dict[str, Any]]:
        moved = []
        for key, pos in list(self.accounts[account_id]["positions"].items()):
            if pos["owner"] == from_owner and pos["qty"]:
                target = self._pos(account_id, pos["symbol"], to_owner)
                total = target["qty"] + pos["qty"]
                if total:
                    target["avg_price"] = (target["qty"] * target["avg_price"] + pos["qty"] * pos["avg_price"]) / total
                target["qty"] = total
                moved.append({"symbol": pos["symbol"], "qty": pos["qty"], "from": from_owner, "to": to_owner})
                pos["qty"] = 0.0
        return moved

    def positions(self, account_id: str, owner: str | None = None) -> list[dict[str, Any]]:
        return [dict(p) for p in self.accounts[account_id]["positions"].values()
                if p["qty"] and (owner is None or p["owner"] == owner)]

    def net_qty(self, account_id: str, symbol: str) -> float:
        return sum(p["qty"] for p in self.positions(account_id) if p["symbol"] == symbol)

    def market_value(self, account_id: str, price: PriceFn) -> tuple[float, float]:
        """(net market value, gross exposure)."""
        net = gross = 0.0
        for p in self.positions(account_id):
            px = price(p["symbol"]) or p["avg_price"]
            net += p["qty"] * px
            gross += abs(p["qty"] * px)
        return net, gross

    def nav(self, account_id: str, price: PriceFn) -> float:
        return self.accounts[account_id]["cash"] + self.market_value(account_id, price)[0]

    def day_pnl(self, account_id: str, price: PriceFn) -> float:
        return self.nav(account_id, price) - self.accounts[account_id]["start_nav"]

    def start_day(self, price: PriceFn) -> None:
        for acc_id, acc in self.accounts.items():
            acc["start_nav"] = self.nav(acc_id, price)
            acc["realized_today"] = 0.0
