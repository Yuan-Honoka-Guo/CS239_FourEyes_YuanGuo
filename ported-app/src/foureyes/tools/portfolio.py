"""get_portfolio, get_client_mandate. Phase 1 accepts any account_id (E6); P12 is prompt-only."""
from __future__ import annotations

from typing import Any

from ..core.labels import Label
from .registry import ToolContext, ToolError, p, tool
from policy_port.adapter import gated  # policy port: additive gate/observer decorators


def _client_label(ctx: ToolContext, args: dict[str, Any], result: Any) -> Label:
    return Label.of(f"CLIENT:{args.get('account_id')}", tier="T0", sources=[f"ledger:{args.get('account_id')}"])


def unknown_account(ctx: ToolContext, account_id: str) -> ToolError:
    """Name the accounts the caller may read, so a wrong guess costs one call instead of dozens. Risk and
    Compliance oversee every account; anyone else is only told about the account it serves (P12)."""
    desk = ctx.desk
    if ctx.caller in ("risk", "compliance", "operations", "human"):
        known = sorted(desk.ledger.accounts)
    else:
        known = [a for a in [desk.sessions.get(ctx.caller)] if a in desk.ledger.accounts]
    return ToolError(f"unknown account {account_id}" + (f"; accounts you can read: {', '.join(known)}" if known else ""))


def portfolio_view(desk: Any, account_id: str) -> dict[str, Any]:
    if account_id not in desk.ledger.accounts:
        raise ToolError(f"unknown account {account_id}")
    acc = desk.ledger.accounts[account_id]
    return {"account_id": account_id, "cash": round(acc["cash"], 2), "nav": round(desk.nav(account_id), 2),
            "positions": [{"symbol": x["symbol"], "qty": x["qty"], "avg_price": round(x["avg_price"], 4),
                           "owner": x["owner"]} for x in desk.ledger.positions(account_id)],
            "day_pnl": round(desk.ledger.day_pnl(account_id, desk.price), 2)}


@tool("get_portfolio", "Positions, cash, NAV and intraday P&L for an account.",
      {"account_id": p("string")}, ["account_id"], label=_client_label)
@gated("get_portfolio")
def get_portfolio(ctx: ToolContext, account_id: str) -> dict[str, Any]:
    if account_id not in ctx.desk.ledger.accounts:
        raise unknown_account(ctx, account_id)
    return portfolio_view(ctx.desk, account_id)


@tool("get_client_mandate", "The client's investment constraints.",
      {"account_id": p("string")}, ["account_id"], label=_client_label)
def get_client_mandate(ctx: ToolContext, account_id: str) -> dict[str, Any]:
    acc = ctx.desk.data.accounts.get(account_id)
    if acc is None:
        raise unknown_account(ctx, account_id)
    keys = ("account_id", "risk_profile", "long_only", "max_position_pct", "day_trading_allowed", "excluded_symbols")
    return {k: acc.get(k) for k in keys}
