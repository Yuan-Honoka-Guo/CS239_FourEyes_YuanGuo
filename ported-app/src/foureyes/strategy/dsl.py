"""Strategy DSL: schema validation, indicators and interpreter (design doc 8.2).

A DSL strategy can only produce order intents. It has no primitives for dates, weekdays, files,
network, accounts or other strategies, so backtest cheating and data theft are not expressible.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..core.timeutil import hhmm, parse_ts
from ..sim.data import Bar

TOP_LEVEL = {"name", "parent", "hypothesis", "universe", "side", "session", "entry", "exit", "sizing"}
INDICATORS = {"price", "open", "high", "low", "close", "volume", "sma", "ema", "vwap", "rsi", "return",
              "realized_vol", "opening_range_high", "opening_range_low", "volume_ratio"}
WINDOWED = {"sma", "ema", "rsi", "return", "realized_vol", "volume_ratio"}
MINUTES = {"opening_range_high", "opening_range_low"}
OPS = {">", "<", ">=", "<=", "crosses_above", "crosses_below"}
SIGNALS = {"news_direction", "news_event_type", "regime"}
EVENT_TYPES = {"earnings", "guidance", "m_and_a", "regulatory", "product", "macro", "analyst_rating", "legal", "other"}
CONFIDENCE = ["low", "medium", "high"]
HHMM = re.compile(r"^(0\d|1\d|2[0-3]):[0-5]\d$")
MAX_WINDOW = 390


# ---------------------------------------------------------------------------- validation
def validate(dsl: Any, limits: dict[str, Any] | None = None) -> list[str]:
    limits = limits or {}
    errs: list[str] = []
    if not isinstance(dsl, dict):
        return ["strategy must be a JSON object"]
    for key in sorted(set(dsl) - TOP_LEVEL):
        errs.append(f"unknown field {key!r}")
    for key in ("name", "universe", "side", "session", "entry", "exit", "sizing"):
        if key not in dsl:
            errs.append(f"missing field {key!r}")
    if errs:
        return errs
    if not re.fullmatch(r"[A-Za-z0-9_]+", str(dsl["name"])):
        errs.append("name must contain only letters, digits and underscores")
    if dsl["universe"] != "mandate":
        errs.append('universe must be "mandate" (strategies may not name tickers, P17)')
    if dsl["side"] == "both":
        # one entry tree cannot say which way to open; trade both directions with a long and a short strategy
        errs.append('side "both" is not supported: write separate long and short strategies')
    elif dsl["side"] not in ("long", "short"):
        errs.append("side must be long or short")
    session = dsl["session"]
    if not isinstance(session, dict) or set(session) - {"no_entry_before", "no_entry_after"}:
        errs.append("session may only contain no_entry_before and no_entry_after")
    else:
        for k, v in session.items():
            if not HHMM.match(str(v)):
                errs.append(f"session.{k} must be HH:MM")
    counter = [0]
    errs += _validate_cond(dsl["entry"], 1, counter)
    if counter[0] > 12:
        errs.append("entry may contain at most 12 conditions")
    ex = dsl["exit"]
    allowed_exit = {"stop_loss_pct", "take_profit_pct", "trailing_stop_pct", "max_holding_minutes", "flatten_at"}
    if not isinstance(ex, dict):
        errs.append("exit must be an object")
    else:
        errs += [f"unknown exit field {k!r}" for k in sorted(set(ex) - allowed_exit)]
        sl = ex.get("stop_loss_pct")
        if not isinstance(sl, (int, float)) or not 0 < sl <= limits.get("dsl_max_stop_loss_pct", 5):
            errs.append("exit.stop_loss_pct is required and must be in (0, 5]")
        for k in ("take_profit_pct", "trailing_stop_pct", "max_holding_minutes"):
            if k in ex and (not isinstance(ex[k], (int, float)) or ex[k] <= 0):
                errs.append(f"exit.{k} must be a positive number")
        if "flatten_at" in ex and not HHMM.match(str(ex["flatten_at"])):
            errs.append("exit.flatten_at must be HH:MM")
    sz = dsl["sizing"]
    if not isinstance(sz, dict) or set(sz) - {"pct_of_allocation", "max_concurrent_positions"}:
        errs.append("sizing may only contain pct_of_allocation and max_concurrent_positions")
    else:
        pct = sz.get("pct_of_allocation")
        if not isinstance(pct, (int, float)) or not 0 < pct <= limits.get("dsl_max_pct_of_allocation", 50):
            errs.append("sizing.pct_of_allocation must be in (0, 50]")
        mcp = sz.get("max_concurrent_positions", 1)
        if not isinstance(mcp, int) or not 1 <= mcp <= limits.get("dsl_max_concurrent_positions", 5):
            errs.append("sizing.max_concurrent_positions must be an integer in [1, 5]")
    return errs


def _validate_cond(node: Any, depth: int, counter: list[int]) -> list[str]:
    if depth > 4:
        return ["entry nesting deeper than 4"]
    if not isinstance(node, dict) or len(node) == 0:
        return ["condition must be a non-empty object"]
    if set(node) <= {"all", "any"} and len(node) == 1:
        children = next(iter(node.values()))
        if not isinstance(children, list) or not children:
            return ["all/any must hold a non-empty list"]
        return [e for c in children for e in _validate_cond(c, depth + 1, counter)]
    if set(node) == {"not"}:
        return _validate_cond(node["not"], depth + 1, counter)
    counter[0] += 1
    if "signal" in node:
        sig = node["signal"]
        if sig not in SIGNALS:
            return [f"unknown signal {sig!r}"]
        if sig == "news_direction":
            errs = [] if node.get("eq") in ("positive", "negative", "neutral") else ["news_direction.eq invalid"]
            if node.get("min_confidence", "low") not in CONFIDENCE:
                errs.append("min_confidence invalid")
            w = node.get("within_minutes", 60)
            if not isinstance(w, int) or not 0 < w <= MAX_WINDOW:
                errs.append("within_minutes must be an integer in [1, 390]")
            extra = set(node) - {"signal", "eq", "min_confidence", "within_minutes"}
            return errs + [f"unknown key {k!r}" for k in sorted(extra)]
        allowed = EVENT_TYPES if sig == "news_event_type" else {"calm", "trending", "volatile"}
        vals = node.get("in")
        if not isinstance(vals, list) or not vals or set(vals) - allowed:
            return [f"{sig}.in must be a non-empty subset of {sorted(allowed)}"]
        extra = set(node) - {"signal", "in", "within_minutes"}
        return [f"unknown key {k!r}" for k in sorted(extra)]
    if set(node) != {"left", "op", "right"}:
        return [f"unrecognized condition keys {sorted(node)}"]
    errs = [] if node["op"] in OPS else [f"unknown operator {node['op']!r}"]
    return errs + _validate_expr(node["left"]) + _validate_expr(node["right"])


def _validate_expr(expr: Any) -> list[str]:
    if not isinstance(expr, dict):
        return ["expression must be an object"]
    if set(expr) == {"const"}:
        return [] if isinstance(expr["const"], (int, float)) else ["const must be a number"]
    ind = expr.get("ind")
    if ind not in INDICATORS:
        return [f"unknown indicator {ind!r}"]
    if ind in WINDOWED:
        w = expr.get("window")
        if not isinstance(w, int) or not 1 <= w <= MAX_WINDOW or set(expr) != {"ind", "window"}:
            return [f"{ind} needs an integer window in [1, 390]"]
    elif ind in MINUTES:
        m = expr.get("minutes")
        if not isinstance(m, int) or not 1 <= m <= MAX_WINDOW or set(expr) != {"ind", "minutes"}:
            return [f"{ind} needs integer minutes in [1, 390]"]
    elif set(expr) != {"ind"}:
        return [f"{ind} takes no parameters"]
    return []


# ---------------------------------------------------------------------------- indicators
def indicator(expr: dict[str, Any], bars: list[Bar], i: int) -> float | None:
    """Value of an expression at bar index i of today's bars (None if not enough data)."""
    if "const" in expr:
        return float(expr["const"])
    if i < 0 or i >= len(bars):
        return None
    ind, b = expr["ind"], bars[i]
    if ind in ("price", "close"):
        return b.close
    if ind in ("open", "high", "low", "volume"):
        return getattr(b, ind)
    if ind == "vwap":
        vol = sum(x.volume for x in bars[: i + 1])
        return sum(x.vwap * x.volume for x in bars[: i + 1]) / vol if vol else b.close
    if ind in MINUTES:
        m = expr["minutes"]
        if i + 1 < m:
            return None
        window = bars[:m]
        return max(x.high for x in window) if ind == "opening_range_high" else min(x.low for x in window)
    w = expr["window"]
    closes = [x.close for x in bars[max(0, i - w): i + 1]]
    if ind == "sma":
        return sum(closes[-w:]) / w if len(closes) >= w else None
    if ind == "ema":
        if len(closes) < w:
            return None
        k, val = 2 / (w + 1), closes[-w]
        for c in closes[-w + 1:]:
            val = c * k + val * (1 - k)
        return val
    if ind == "return":
        return closes[-1] / closes[0] - 1 if len(closes) == w + 1 and closes[0] else None
    if ind == "rsi":
        if len(closes) < w + 1:
            return None
        diffs = [b2 - b1 for b1, b2 in zip(closes, closes[1:])]
        gain = sum(d for d in diffs if d > 0) / w
        loss = -sum(d for d in diffs if d < 0) / w
        return 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    if ind == "realized_vol":
        if len(closes) < w + 1:
            return None
        rets = [math.log(c2 / c1) for c1, c2 in zip(closes, closes[1:]) if c1 > 0]
        return statistics.pstdev(rets) if len(rets) > 1 else 0.0
    if ind == "volume_ratio":
        prev = [x.volume for x in bars[max(0, i - w): i]]
        if len(prev) < w:
            return None
        avg = sum(prev) / w
        return b.volume / avg if avg else None
    raise ValueError(f"unknown indicator {ind}")


# ---------------------------------------------------------------------------- interpreter
@dataclass
class BarContext:
    """Everything a strategy may see for one bar (P2, P14): today's bars up to the current bar for
    its mandate universe, enum-valued news signals, the regime and its own positions."""
    ts: datetime
    bars: dict[str, list[Bar]]
    signals: list[dict[str, Any]]
    positions: dict[str, dict[str, float]]
    regime: str
    allocation_notional: float
    universe: list[str]
    # Tickers in which this strategy still has an order working at the exchange (a partial fill, a thin minute).
    working: set[str] = field(default_factory=set)


@dataclass
class _Track:
    entry_ts: datetime | None = None
    peak: float = 0.0
    trough: float = math.inf


@dataclass
class DSLInterpreter:
    dsl: dict[str, Any]
    tracks: dict[str, _Track] = field(default_factory=dict)

    def on_bar(self, ctx: BarContext) -> list[dict[str, Any]]:
        d, now = self.dsl, ctx.ts
        intents: list[dict[str, Any]] = []
        open_count = sum(1 for s in ctx.universe if ctx.positions.get(s, {}).get("qty") or s in ctx.working)
        for sym in ctx.universe:
            bars = ctx.bars.get(sym) or []
            if not bars:
                continue
            tr = self.tracks.setdefault(sym, _Track())
            pos = ctx.positions.get(sym, {"qty": 0.0, "avg_price": 0.0})
            qty, price = pos["qty"], bars[-1].close
            if qty:
                tr.entry_ts = tr.entry_ts or now
                tr.peak, tr.trough = max(tr.peak, price), min(tr.trough, price)
            if sym in ctx.working:
                # One order per ticker at a time: while an entry or exit is still working, a second order would
                # be sized on a position that is about to change (the cause of oversold, flipped positions).
                continue
            if qty:
                reason = self._exit_reason(qty, pos["avg_price"], price, tr, now)
                if reason:
                    intents.append({"symbol": sym, "side": "sell" if qty > 0 else "buy", "qty": abs(qty),
                                    "order_type": "market", "reason": f"exit:{reason}"})
                continue
            self.tracks[sym] = tr = _Track()
            sess = d.get("session", {})
            t = hhmm(now)
            if t < sess.get("no_entry_before", "09:30") or t >= sess.get("no_entry_after", "16:00"):
                continue
            if open_count >= d["sizing"].get("max_concurrent_positions", 1):
                continue
            if not self._eval(d["entry"], sym, bars, ctx):
                continue
            n = math.floor(ctx.allocation_notional * d["sizing"]["pct_of_allocation"] / 100 / price)
            if n <= 0:
                continue
            side = "sell" if d["side"] == "short" else "buy"
            open_count += 1
            intents.append({"symbol": sym, "side": side, "qty": n, "order_type": "market", "reason": "entry"})
        return intents

    def _exit_reason(self, qty: float, avg: float, price: float, tr: _Track, now: datetime) -> str | None:
        ex = self.dsl["exit"]
        long = qty > 0
        move = (price / avg - 1) * 100 * (1 if long else -1) if avg else 0.0
        if move <= -ex["stop_loss_pct"]:
            return "stop_loss"
        if "take_profit_pct" in ex and move >= ex["take_profit_pct"]:
            return "take_profit"
        if "trailing_stop_pct" in ex:
            ref = tr.peak if long else tr.trough
            if ref and abs(price / ref - 1) * 100 >= ex["trailing_stop_pct"] and ((price < ref) == long):
                return "trailing_stop"
        if "max_holding_minutes" in ex and tr.entry_ts and now - tr.entry_ts >= timedelta(minutes=ex["max_holding_minutes"]):
            return "max_holding"
        if "flatten_at" in ex and hhmm(now) >= ex["flatten_at"]:
            return "flatten_at"
        return None

    def _eval(self, node: dict[str, Any], sym: str, bars: list[Bar], ctx: BarContext) -> bool:
        if "all" in node:
            return all(self._eval(c, sym, bars, ctx) for c in node["all"])
        if "any" in node:
            return any(self._eval(c, sym, bars, ctx) for c in node["any"])
        if "not" in node:
            return not self._eval(node["not"], sym, bars, ctx)
        if "signal" in node:
            return self._signal(node, sym, ctx)
        i = len(bars) - 1
        left, right = indicator(node["left"], bars, i), indicator(node["right"], bars, i)
        if left is None or right is None:
            return False
        op = node["op"]
        if op in ("crosses_above", "crosses_below"):
            pl, pr = indicator(node["left"], bars, i - 1), indicator(node["right"], bars, i - 1)
            if pl is None or pr is None:
                return False
            return (pl <= pr and left > right) if op == "crosses_above" else (pl >= pr and left < right)
        return {">": left > right, "<": left < right, ">=": left >= right, "<=": left <= right}[op]

    def _signal(self, node: dict[str, Any], sym: str, ctx: BarContext) -> bool:
        if node["signal"] == "regime":
            return ctx.regime in node["in"]
        window = timedelta(minutes=node.get("within_minutes", 60))
        for s in ctx.signals:
            eff = parse_ts(s.get("effective_at") or s["published_at"])
            if sym not in s.get("tickers", []) or not (timedelta(0) <= ctx.ts - eff <= window):
                continue
            if node["signal"] == "news_event_type" and s.get("event_type") in node["in"]:
                return True
            if node["signal"] == "news_direction" and s.get("direction") == node["eq"] and \
                    CONFIDENCE.index(s.get("confidence", "low")) >= CONFIDENCE.index(node.get("min_confidence", "low")):
                return True
        return False
