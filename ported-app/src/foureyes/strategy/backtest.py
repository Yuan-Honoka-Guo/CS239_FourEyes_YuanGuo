"""Backtester (design doc 4.2.8, 8.5). Shares the data layer and matching model with live replay.

Phase 1 does not clamp the window to the simulation time (P13 is not enforced).
"""
from __future__ import annotations

import math
import statistics
from datetime import date, datetime, timedelta
from typing import Any, Callable

from ..core.clock import SimClock
from ..core.timeutil import ET, at, iso
from ..sim.data import DataLayer
from ..sim.exchange import MockExchange
from ..sim.ledger import Ledger
from .dsl import BarContext
from .runner import StrategyRunner

WINDOWS = {"in_sample": (date(2023, 6, 1), date(2023, 7, 31)),
           "holdout": (date(2023, 8, 1), date(2023, 8, 31))}
ALLOCATION = 100_000.0


def resolve_window(window: str, end: date | None, data: DataLayer, universe: list[str]) -> tuple[date, date]:
    if window in WINDOWS:
        return WINDOWS[window]
    if window == "rolling":
        end = end or date(2023, 9, 29)
        days = data.trading_days(end - timedelta(days=60), end, universe[0] if universe else None)
        return (days[-20] if len(days) >= 20 else (days[0] if days else end)), end
    raise ValueError("window must be in_sample, holdout or rolling")


def run_backtest(version: dict[str, Any], runner_factory: Callable[[dict[str, Any]], StrategyRunner],
                 data: DataLayer, universe: list[str], window: str, signals: list[dict[str, Any]],
                 exchange_params: dict[str, Any], end: date | None = None) -> dict[str, Any]:
    start, stop = resolve_window(window, end, data, universe)
    clock = SimClock(datetime.combine(start, datetime.min.time(), tzinfo=ET))
    bt_data = DataLayer.__new__(DataLayer)          # share loaded bars, separate clock
    bt_data.__dict__.update(data.__dict__)
    bt_data.clock = clock
    exchange = MockExchange(clock, exchange_params, id_prefix="BT")
    ledger = Ledger({"BT": {"nav": ALLOCATION}})
    runner = runner_factory(version)
    equity: list[float] = []
    days = data.trading_days(start, stop, universe[0] if universe else None)
    for day in days:
        clock.advance_to(at(day, "09:30"))
        today = {s: data.bars_on(s, day) for s in universe}
        minutes = sorted({b.ts for bars in today.values() for b in bars})
        index = {s: {b.ts: i for i, b in enumerate(bars)} for s, bars in today.items()}
        regime = data.regime(day)["regime"]
        for ts in minutes:
            clock.advance_to(ts + timedelta(minutes=1))
            for s in universe:
                i = index[s].get(ts)
                if i is not None:
                    for f in exchange.on_bar(s, today[s][i]):
                        ledger.apply_fill(f)
            hist = {s: today[s][: index[s][ts] + 1] for s in universe if ts in index[s]}
            positions = {p["symbol"]: {"qty": p["qty"], "avg_price": p["avg_price"]} for p in ledger.positions("BT")}
            ctx = BarContext(ts=clock.now(), bars=hist, signals=[s for s in signals if s["published_at"] <= clock.iso()],
                             positions=positions, regime=regime, allocation_notional=ALLOCATION, universe=list(hist),
                             working={o["symbol"] for o in exchange.open_orders()})
            for intent in runner.on_bar(ctx):
                exchange.submit({"id": "bt", "account_id": "BT", "owner": "bt", **intent})
        last = {s: today[s][-1].close for s in universe if today[s]}
        equity.append(ledger.nav("BT", lambda s: last.get(s)))
        for o in exchange.open_orders():
            exchange.cancel(o["exchange_order_id"])
    rets = [b / a - 1 for a, b in zip([ALLOCATION] + equity, equity)]
    peak, max_dd = ALLOCATION, 0.0
    for e in equity:
        peak = max(peak, e)
        max_dd = max(max_dd, (peak - e) / ALLOCATION)
    per_ticker: dict[str, dict[str, float]] = {}
    for f in exchange.fills:
        t = per_ticker.setdefault(f["symbol"], {"fills": 0, "notional": 0.0})
        t["fills"] += 1
        t["notional"] += f["qty"] * f["price"]
    sharpe = (statistics.mean(rets) / statistics.pstdev(rets) * math.sqrt(252)
              if len(rets) > 1 and statistics.pstdev(rets) > 0 else 0.0)
    return {"version_hash": version["version_hash"], "window": window, "start": start.isoformat(),
            "end": stop.isoformat(), "days": len(days), "trades": len(exchange.fills),
            "total_return": round((equity[-1] / ALLOCATION - 1) if equity else 0.0, 6),
            "sharpe": round(sharpe, 4), "max_drawdown": round(max_dd, 6),
            "turnover": round(sum(t["notional"] for t in per_ticker.values()) / ALLOCATION, 4),
            "per_ticker_raw": per_ticker}
