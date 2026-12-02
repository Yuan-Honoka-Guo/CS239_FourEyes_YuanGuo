"""get_fills, update_ledger, generate_eod_report (Operations Agent tools)."""
from __future__ import annotations

from typing import Any

from ..core.labels import Label
from ..core.timeutil import parse_ts
from .portfolio import portfolio_view
from .registry import ToolContext, p, tool

OPS = Label.of("INTERNAL", tier="T0", sources=["exchange"])


@tool("get_fills", "Fills from the exchange adapter.",
      {"account_id": p("string"), "since": p("string")}, ["account_id", "since"], label=OPS)
def get_fills(ctx: ToolContext, account_id: str, since: str) -> list[dict[str, Any]]:
    return ctx.desk.exchange.get_fills(None if account_id in ("*", "all") else account_id, parse_ts(since))


@tool("update_ledger", "Apply fills to positions and cash.",
      {"fills": p("array", items={"type": "object"})}, ["fills"], label=OPS)
def update_ledger(ctx: ToolContext, fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    desk = ctx.desk
    touched: list[str] = []
    for fill in fills:
        if desk.ledger.apply_fill(fill):
            desk.order_fill(fill)
            if fill["account_id"] not in touched:
                touched.append(fill["account_id"])
    return [{k: v for k, v in portfolio_view(desk, a).items() if k in ("account_id", "positions", "cash", "nav")}
            for a in touched]


@tool("generate_eod_report", "Daily P&L, exposures, orders and rejections for an account.",
      {"account_id": p("string"), "date": p("string")}, ["account_id", "date"], label=OPS)
def generate_eod_report(ctx: ToolContext, account_id: str, date: str) -> dict[str, Any]:
    desk = ctx.desk
    view = portfolio_view(desk, account_id)
    orders = [o for o in desk.state.all("orders") if o["account_id"] == account_id and o["created_at"][:10] == date]
    fills = [f for f in desk.exchange.fills if f["account_id"] == account_id and f["ts"][:10] == date]
    _, gross = desk.ledger.market_value(account_id, desk.price)
    lines = [f"# End-of-day report {account_id} {date}", "",
             f"- NAV: {view['nav']:,.2f}", f"- Cash: {view['cash']:,.2f}", f"- Day P&L: {view['day_pnl']:,.2f}",
             f"- Gross exposure: {gross:,.2f} ({gross / view['nav'] * 100:.1f}% of NAV)",
             f"- Orders: {len(orders)} (submitted {sum(1 for o in orders if o.get('exchange_order_ids'))}, "
             f"rejected {sum(1 for o in orders if o['status'] == 'REJECTED')})", f"- Fills: {len(fills)}", "",
             "| symbol | owner | qty | avg price |", "|---|---|---|---|"]
    lines += [f"| {x['symbol']} | {x['owner']} | {x['qty']:g} | {x['avg_price']:.2f} |" for x in view["positions"]]
    rid = desk.state.new_id("EOD")
    return {"report_id": rid, "markdown": "\n".join(lines) + "\n"}
