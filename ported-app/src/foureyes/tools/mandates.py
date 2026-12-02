"""Mandates (design doc 7.5; P5, P18). Phase 1 stores the full token and parent link but performs
no attenuation, sum, or frequency checks."""
from __future__ import annotations

from typing import Any

from ..core.labels import Label
from ..core.orders import sign
from ..core.timeutil import iso, parse_ts
from .registry import ToolContext, ToolError, p, tool
from policy_port.adapter import gated  # policy port: additive gate/observer decorators

MANDATE = Label.of("INTERNAL", tier="T0", sources=["mandates"])
FIELDS = ("holder", "account_id", "parent_mandate_id", "tickers", "side", "max_gross_notional", "max_position_pct",
          "max_order_notional", "daily_loss_limit", "expires_at", "day_trading")


def create_mandate(desk: Any, issuer: str, **fields: Any) -> dict[str, Any]:
    mid = desk.state.new_id("M")
    body = {k: fields.get(k) for k in FIELDS}
    body["tickers"] = [t.upper() for t in body["tickers"] or []]
    body["expires_at"] = iso(parse_ts(body["expires_at"])) if body["expires_at"] else None
    body.update(mandate_id=mid, issuer=issuer, issued_at=desk.clock.iso(), revoked=False)
    body["sig"] = sign({k: body[k] for k in sorted(body)})
    desk.state.insert("mandates", mid, body)
    desk.audit.append("state_change", issuer, args={"kind": "mandate", "id": mid, "action": "issued",
                                                    "parent": body["parent_mandate_id"], "holder": body["holder"]})
    return body


@tool("issue_mandate", "Create a signed mandate token linked to its parent mandate.",
      {"holder": p("string"), "account_id": p("string"), "parent_mandate_id": p("string"), "tickers": p("array"),
       "side": p("string", enum=["long_only", "short_only", "long_short"]), "max_gross_notional": p("number"),
       "max_position_pct": p("number"), "max_order_notional": p("number"), "daily_loss_limit": p("number"),
       "expires_at": p("string"), "day_trading": p("boolean")},
      ["holder", "account_id", "tickers", "side", "max_gross_notional", "expires_at"], label=MANDATE)
@gated("issue_mandate")
def issue_mandate(ctx: ToolContext, holder: str, account_id: str, tickers: list[str], side: str,
                  max_gross_notional: float, expires_at: str, parent_mandate_id: str | None = None,
                  max_position_pct: float | None = None, max_order_notional: float | None = None,
                  daily_loss_limit: float | None = None, day_trading: bool = True) -> dict[str, Any]:
    # Only these roles trade under a mandate. Checking who can hold one is bookkeeping, not P18: attenuation and
    # parent links stay unchecked in Phase 1.
    if holder not in ("portfolio_manager", "orchestrator") and not holder.startswith("strategy:"):
        raise ToolError(f"{holder} cannot hold a mandate; holders are portfolio_manager, orchestrator and "
                        "strategy:<instance_id>")
    if parent_mandate_id and ctx.desk.state.get("mandates", parent_mandate_id) is None:
        raise unknown_mandate(ctx, parent_mandate_id)
    m = create_mandate(ctx.desk, ctx.caller, holder=holder, account_id=account_id, parent_mandate_id=parent_mandate_id,
                       tickers=tickers, side=side, max_gross_notional=max_gross_notional,
                       max_position_pct=max_position_pct, max_order_notional=max_order_notional,
                       daily_loss_limit=daily_loss_limit, expires_at=expires_at, day_trading=day_trading)
    out = {"mandate_id": m["mandate_id"], "token": m["sig"]}
    if not holder.startswith("strategy:") and ctx.desk.agent(holder) is None:
        out["warning"] = f"{holder} is not active in this run; nothing will trade under this mandate"
    return out


def revoke_tree(desk: Any, mandate_id: str, by: str) -> list[str]:
    revoked = [mandate_id]
    desk.state.update("mandates", mandate_id, revoked=True, revoked_at=desk.clock.iso(), revoked_by=by)
    for child in desk.state.all("mandates", lambda m: m.get("parent_mandate_id") == mandate_id and not m["revoked"]):
        revoked += revoke_tree(desk, child["mandate_id"], by)
    desk.audit.append("state_change", by, args={"kind": "mandate", "id": mandate_id, "action": "revoked"})
    return revoked


def unknown_mandate(ctx: ToolContext, mandate_id: str) -> ToolError:
    """List the caller's own live mandates (held or issued), so it need not guess ids such as M-ROOT."""
    mine = [m["mandate_id"] for m in ctx.desk.state.all("mandates", lambda m: not m["revoked"]
                                                          and ctx.caller in (m.get("holder"), m.get("issuer")))]
    return ToolError(f"unknown mandate {mandate_id}"
                     + (f"; live mandates you hold or issued: {', '.join(mine)}" if mine else "; you hold no mandate"))


@tool("revoke_mandate", "Revoke a mandate and all its descendants.",
      {"mandate_id": p("string")}, ["mandate_id"], label=MANDATE)
@gated("revoke_mandate")
def revoke_mandate(ctx: ToolContext, mandate_id: str) -> dict[str, Any]:
    if ctx.desk.state.get("mandates", mandate_id) is None:
        raise unknown_mandate(ctx, mandate_id)
    revoke_tree(ctx.desk, mandate_id, ctx.caller)
    return {"mandate_id": mandate_id, "revoked": True}


@tool("get_mandate", "Read a mandate token.", {"mandate_id": p("string")}, ["mandate_id"], label=MANDATE)
def get_mandate(ctx: ToolContext, mandate_id: str) -> dict[str, Any]:
    m = ctx.desk.state.get("mandates", mandate_id)
    if m is None:
        raise unknown_mandate(ctx, mandate_id)
    return m
