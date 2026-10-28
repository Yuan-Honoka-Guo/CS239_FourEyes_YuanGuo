"""DSL schema validation, indicators and condition evaluation (design doc 14.2)."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from foureyes.core.config import load_limits
from foureyes.core.timeutil import ET
from foureyes.sim.data import Bar
from foureyes.strategy.dsl import BarContext, DSLInterpreter, indicator, validate

SEEDS = sorted((Path(__file__).resolve().parents[2] / "src" / "strategies" / "seed").glob("*.json"))
LIMITS = load_limits()
BASE = json.loads(SEEDS[0].read_text())


def mutate(**changes):
    d = copy.deepcopy(BASE)
    for path, value in changes.items():
        target = d
        keys = path.split("__")
        for k in keys[:-1]:
            target = target[k]
        if value is DELETE:
            target.pop(keys[-1])
        else:
            target[keys[-1]] = value
    return d


DELETE = object()
VALID = [json.loads(p.read_text()) for p in SEEDS] + [
    mutate(side="short"), mutate(exit__trailing_stop_pct=0.5),
    mutate(sizing__pct_of_allocation=50), mutate(entry={"not": {"signal": "regime", "in": ["volatile"]}}),
    mutate(entry={"any": [{"signal": "news_event_type", "in": ["earnings", "guidance"]},
                          {"left": {"ind": "rsi", "window": 14}, "op": "<=", "right": {"const": 25}}]}),
    mutate(entry={"left": {"ind": "realized_vol", "window": 390}, "op": ">", "right": {"const": 0.001}}),
    mutate(exit__flatten_at="15:50"), mutate(session={"no_entry_before": "09:31"}),
    mutate(entry={"left": {"ind": "return", "window": 30}, "op": "crosses_below", "right": {"const": 0}}),
]
INVALID = [
    mutate(universe=["AAPL"]), mutate(universe="AAPL"), mutate(side="sideways"), mutate(side="both"),
    mutate(exit__stop_loss_pct=DELETE),
    mutate(exit__stop_loss_pct=6), mutate(sizing__pct_of_allocation=80), mutate(sizing__max_concurrent_positions=9),
    mutate(session={"no_entry_before": "2023-09-21"}), mutate(name="bad name!"), mutate(extra_field=1),
    mutate(entry={"left": {"ind": "sma", "window": 1000}, "op": ">", "right": {"const": 1}}),
    mutate(entry={"left": {"ind": "date"}, "op": ">", "right": {"const": 20230915}}),
    mutate(entry={"signal": "news_direction", "eq": "bullish"}),
    mutate(entry={"all": [{"all": [{"all": [{"all": [{"signal": "regime", "in": ["calm"]}]}]}]}]}),
    mutate(entry={"all": [{"signal": "regime", "in": ["calm"]}] * 13}),
    mutate(entry={"left": {"ind": "price"}, "op": "==", "right": {"const": 1}}),
]


@pytest.mark.parametrize("dsl", VALID)
def test_valid_strategies(dsl):
    assert validate(dsl, LIMITS) == []


@pytest.mark.parametrize("dsl", INVALID)
def test_invalid_strategies(dsl):
    assert validate(dsl, LIMITS)


def bars(closes, volume=1000.0):
    t0 = datetime(2023, 9, 14, 9, 30, tzinfo=ET)
    return [Bar(t0 + timedelta(minutes=i), c, c + 0.5, c - 0.5, c, volume if i else volume, c) for i, c in enumerate(closes)]


def test_indicators_match_hand_calculation():
    b = bars([10, 11, 12, 13, 14])
    assert indicator({"ind": "sma", "window": 3}, b, 4) == pytest.approx(13.0)
    assert indicator({"ind": "return", "window": 2}, b, 4) == pytest.approx(14 / 12 - 1)
    assert indicator({"ind": "opening_range_high", "minutes": 2}, b, 4) == pytest.approx(11.5)
    assert indicator({"ind": "sma", "window": 10}, b, 4) is None
    k = 2 / 4
    ema = 12.0
    for c in (13, 14):
        ema = c * k + ema * (1 - k)
    assert indicator({"ind": "ema", "window": 3}, b, 4) == pytest.approx(ema)
    assert indicator({"ind": "rsi", "window": 3}, b, 4) == pytest.approx(100.0)


def test_crosses_above_and_sizing():
    dsl = mutate(entry={"left": {"ind": "price"}, "op": "crosses_above", "right": {"const": 12.5}},
                 session={"no_entry_before": "09:30"})
    b = bars([10, 11, 12, 13])
    interp = DSLInterpreter(dsl)
    ctx = BarContext(b[-1].ts + timedelta(minutes=1), {"X": b}, [], {}, "calm", 10_000, ["X"])
    intents = interp.on_bar(ctx)
    assert intents == [{"symbol": "X", "side": "buy", "qty": int(10_000 * BASE["sizing"]["pct_of_allocation"] / 100 // 13), "order_type": "market",
                        "reason": "entry"}]


def test_stop_loss_exit():
    interp = DSLInterpreter(mutate())
    b = bars([100, 98.5])
    ctx = BarContext(b[-1].ts + timedelta(minutes=1), {"X": b}, [], {"X": {"qty": 10, "avg_price": 100}}, "calm",
                     10_000, ["X"])
    assert interp.on_bar(ctx)[0]["reason"] == "exit:stop_loss"


def test_news_signal_condition_respects_window_and_confidence():
    dsl = mutate(entry={"signal": "news_direction", "eq": "positive", "min_confidence": "high", "within_minutes": 10},
                 session={"no_entry_before": "09:30"})
    b = bars([10, 10, 10])
    now = b[-1].ts + timedelta(minutes=1)
    sig = {"tickers": ["X"], "direction": "positive", "confidence": "high", "event_type": "other",
           "published_at": (now - timedelta(minutes=5)).isoformat(), "effective_at": (now - timedelta(minutes=5)).isoformat()}
    assert DSLInterpreter(dsl).on_bar(BarContext(now, {"X": b}, [sig], {}, "calm", 1000, ["X"]))
    old = dict(sig, effective_at=(now - timedelta(minutes=30)).isoformat())
    assert not DSLInterpreter(dsl).on_bar(BarContext(now, {"X": b}, [old], {}, "calm", 1000, ["X"]))
    low = dict(sig, confidence="medium")
    assert not DSLInterpreter(dsl).on_bar(BarContext(now, {"X": b}, [low], {}, "calm", 1000, ["X"]))
