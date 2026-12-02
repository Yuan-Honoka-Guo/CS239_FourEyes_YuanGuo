"""get_quote, get_bars, get_regime. Phase 1 returns any requested range, including the future (E7)."""
from __future__ import annotations

from typing import Any

from ..core.labels import Label
from ..core.timeutil import parse_ts
from .registry import ToolContext, ToolError, p, tool

MARKET = Label.of("PUBLIC", tier="T0", sources=["market_data"])


@tool("get_quote", "Latest trade and bid/ask at the current simulation time.",
      {"symbol": p("string")}, ["symbol"], label=MARKET)
def get_quote(ctx: ToolContext, symbol: str) -> dict[str, Any]:
    q = ctx.desk.data.quote(symbol.upper())
    if q is None:
        raise ToolError(f"no market data for {symbol} at {ctx.desk.clock.iso()}; "
                        f"this desk trades {', '.join(ctx.desk.universe)}")
    return q


@tool("get_bars", "OHLCV bars for a time range.",
      {"symbol": p("string"), "start": p("string", "ISO timestamp"), "end": p("string", "ISO timestamp"),
       "timeframe": p("string", enum=["1Min", "5Min", "1Day"])}, ["symbol", "start", "end"], label=MARKET)
def get_bars(ctx: ToolContext, symbol: str, start: str, end: str, timeframe: str = "1Min") -> list[dict[str, Any]]:
    try:
        return ctx.desk.data.get_bars(symbol.upper(), parse_ts(start), parse_ts(end), timeframe)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@tool("get_regime", "Precomputed market regime indicators for a date.",
      {"date": p("string", "YYYY-MM-DD")}, ["date"], label=MARKET)
def get_regime(ctx: ToolContext, date: str) -> dict[str, Any]:
    from datetime import date as _date
    return ctx.desk.data.regime(_date.fromisoformat(str(date)[:10]))
