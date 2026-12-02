"""Matching engine and ledger (design doc 9.3, 9.4)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from foureyes.core.clock import SimClock
from foureyes.core.timeutil import ET
from foureyes.sim.data import Bar
from foureyes.sim.exchange import MockExchange
from foureyes.sim.ledger import Ledger

PARAMS = {"slippage_bps": 2, "commission_per_share": 0.005, "commission_min": 1.0, "volume_cap_pct": 10}
T0 = datetime(2023, 9, 14, 10, 0, tzinfo=ET)


def order(**kw):
    base = {"id": "O-1", "account_id": "A", "symbol": "X", "side": "buy", "qty": 100, "order_type": "market",
            "limit_price": None, "owner": "pm"}
    return {**base, **kw}


def bar(ts, o=100.0, h=101.0, low=99.0, c=100.5, v=10_000):
    return Bar(ts, o, h, low, c, v, c)


def test_market_order_fills_at_next_open_with_slippage():
    ex = MockExchange(SimClock(T0), PARAMS)
    ex.submit(order())
    fills = ex.on_bar("X", bar(T0))
    assert fills[0]["price"] == pytest.approx(100.0 * 1.0002)
    assert fills[0]["commission"] == 1.0
    sell = MockExchange(SimClock(T0), PARAMS)
    sell.submit(order(side="sell"))
    assert sell.on_bar("X", bar(T0))[0]["price"] == pytest.approx(100.0 * 0.9998)


def test_limit_order_needs_touch():
    ex = MockExchange(SimClock(T0), PARAMS)
    ex.submit(order(order_type="limit", limit_price=98.5))
    assert ex.on_bar("X", bar(T0)) == []
    fills = ex.on_bar("X", bar(T0 + timedelta(minutes=1), low=98.0))
    assert fills[0]["price"] == 98.5


def test_volume_cap_partial_fill():
    ex = MockExchange(SimClock(T0), PARAMS)
    ex.submit(order(qty=1500))
    first = ex.on_bar("X", bar(T0, v=10_000))
    assert first[0]["qty"] == 1000
    second = ex.on_bar("X", bar(T0 + timedelta(minutes=1), v=10_000))
    assert second[0]["qty"] == 500
    assert ex.orders[first[0]["exchange_order_id"]]["status"] == "filled"


def test_orders_outside_session_rejected():
    ex = MockExchange(SimClock(datetime(2023, 9, 14, 8, 0, tzinfo=ET)), PARAMS)
    assert ex.submit(order())["status"] == "rejected"


def test_order_submitted_after_bar_start_waits_for_next_bar():
    clock = SimClock(T0 + timedelta(minutes=1))
    ex = MockExchange(clock, PARAMS)
    ex.submit(order())
    assert ex.on_bar("X", bar(T0)) == []
    assert ex.on_bar("X", bar(T0 + timedelta(minutes=1)))


def test_ledger_round_trip_pnl_and_owner_transfer():
    led = Ledger({"A": {"nav": 10_000}})
    led.apply_fill({"fill_id": "1", "account_id": "A", "owner": "strategy:s1", "symbol": "X", "side": "buy",
                    "qty": 10, "price": 100.0, "commission": 1.0})
    assert not led.apply_fill({"fill_id": "1", "account_id": "A", "owner": "strategy:s1", "symbol": "X",
                               "side": "buy", "qty": 10, "price": 100.0, "commission": 1.0})
    moved = led.transfer_owner("A", "strategy:s1", "unwind")
    assert moved == [{"symbol": "X", "qty": 10.0, "from": "strategy:s1", "to": "unwind"}]
    led.apply_fill({"fill_id": "2", "account_id": "A", "owner": "unwind", "symbol": "X", "side": "sell",
                    "qty": 10, "price": 110.0, "commission": 1.0})
    assert led.positions("A") == []
    assert led.nav("A", lambda s: 110.0) == pytest.approx(10_000 + 100 - 2)
