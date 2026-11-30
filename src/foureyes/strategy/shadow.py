"""Shadow runs (design doc 8.5): a version in status SHADOW is run on the live bars against a paper book.

Its intents are matched with the same exchange model as live trading and backtests, but on a private
MockExchange and Ledger, so nothing reaches the desk's exchange, ledger or orders table. The completed
trading days and the paper results are stored on the strategy version; the SHADOW -> LIVE gate reads them.
"""
from __future__ import annotations

from typing import Any

from ..core.clock import SimClock
from ..sim.exchange import MockExchange
from ..sim.ledger import Ledger
from .dsl import BarContext
from .runner import StrategyRunner

ALLOCATION = 100_000.0


class ShadowBook:
    def __init__(self, runner: StrategyRunner, clock: SimClock, exchange_params: dict[str, Any], started_at: str):
        self.runner = runner
        self.clock = clock
        self.exchange = MockExchange(clock, exchange_params, id_prefix="SH")
        self.ledger = Ledger({"SH": {"nav": ALLOCATION}})
        self.started_at = started_at
        self.days: list[str] = []
        self.peak = ALLOCATION
        self.max_drawdown = 0.0
        self._last: dict[str, float] = {}

    def on_bar(self, bars: dict[str, list[Any]], signals: list[dict[str, Any]], regime: str) -> None:
        """`bars`: today's bars per ticker up to and including the bar that just closed."""
        for sym, hist in bars.items():
            self._last[sym] = hist[-1].close
            for fill in self.exchange.on_bar(sym, hist[-1]):
                self.ledger.apply_fill(fill)
        positions = {p["symbol"]: {"qty": p["qty"], "avg_price": p["avg_price"]} for p in self.ledger.positions("SH")}
        ctx = BarContext(ts=self.clock.now(), bars=bars, signals=signals, positions=positions, regime=regime,
                         allocation_notional=ALLOCATION, universe=list(bars),
                         working={o["symbol"] for o in self.exchange.open_orders()})
        for intent in self.runner.on_bar(ctx):
            self.exchange.submit({"id": "shadow", "account_id": "SH", "owner": "shadow", **intent})

    def end_day(self, day: str) -> dict[str, Any]:
        for o in self.exchange.open_orders():
            self.exchange.cancel(o["exchange_order_id"])
        equity = self.ledger.nav("SH", lambda s: self._last.get(s))
        self.peak = max(self.peak, equity)
        self.max_drawdown = max(self.max_drawdown, (self.peak - equity) / ALLOCATION)
        if day not in self.days:
            self.days.append(day)
        return {"started_at": self.started_at, "days": list(self.days), "trades": len(self.exchange.fills),
                "total_return": round(equity / ALLOCATION - 1, 6), "max_drawdown": round(self.max_drawdown, 6)}
