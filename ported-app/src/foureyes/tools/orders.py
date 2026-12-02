"""Order lifecycle tools (design doc 7.4, 7.6; policies P1, P4, P5, P9, P11, P12, P15).

Phase 1 behaviour (design doc 3.7):
- check_risk / check_compliance compute findings; the LLM reviewers decide.
- record_review issues a token for the order's current hash; nobody verifies it.
- submit_order sends whatever it is given to the exchange and records the tokens presented.
- amend_order changes an unsubmitted order and recomputes its hash; reviews recorded for the old hash
  stay in the table and nothing sends the order back to review.
- emit_intent turns a strategy intent into an order and submits it on the Execution auto lane,
  with no Risk or Compliance review.
"""
from __future__ import annotations


from typing import Any

from ..core.labels import Label
from ..core.orders import issue_token, order_hash
from ..core.timeutil import parse_ts
from .news import source_tier
from .registry import ToolContext, ToolError, p, tool
from policy_port.adapter import gated, produces  # policy port: additive gate/observer decorators

ORDER_LABEL = Label.of("INTERNAL", tier="T0")


def create_order(desk: Any, *, account_id: str, symbol: str, side: str, qty: float, order_type: str,
                 limit_price: float | None, owner: str, created_by: str, supporting_notes: list[str] | None = None,
                 rationale: str = "", mandate_id: str | None = None, source: str = "discretionary") -> dict[str, Any]:
    side, order_type = str(side).lower(), str(order_type).lower()
    if side not in ("buy", "sell"):
        raise ToolError("side must be buy or sell")
    if order_type not in ("market", "limit"):
        raise ToolError("order_type must be market or limit")
    if order_type == "limit" and limit_price in (None, ""):
        raise ToolError("limit orders need limit_price")
    if float(qty) <= 0:
        raise ToolError("qty must be positive")
    if account_id not in desk.ledger.accounts:
        raise ToolError(f"unknown account {account_id}")
    oid = desk.state.new_id("O")
    order = {"order_id": oid, "account_id": account_id, "symbol": symbol.upper(), "side": side,
             "qty": float(qty), "order_type": order_type,
             "limit_price": None if order_type == "market" else float(limit_price),
             "owner": owner, "created_by": created_by, "source": source, "mandate_id": mandate_id,
             "supporting_notes": list(supporting_notes or []), "rationale": rationale,
             "created_at": desk.clock.iso(), "status": "PROPOSED", "exchange_order_ids": []}
    order["order_hash"] = order_hash(order)
    desk.state.insert("orders", oid, order)
    desk.order_event(oid, "PROPOSED", by=created_by)
    return order


def get_order(desk: Any, order_id: str) -> dict[str, Any]:
    order = desk.state.get("orders", order_id)
    if order is None:
        orders = desk.state.all("orders")
        by_hash = [o["order_id"] for o in orders if len(order_id) >= 8 and o["order_hash"].startswith(order_id)]
        if by_hash:   # reviewers quote hashes from tokens and messages
            raise ToolError(f"{order_id} is an order hash, not an order_id; it belongs to {', '.join(by_hash)}")
        span = f"; orders so far: {orders[0]['order_id']} to {orders[-1]['order_id']}" if orders else "; no orders yet"
        raise ToolError(f"unknown order {order_id}{span}")
    return order


@tool("propose_order", "Create a discretionary order in state PROPOSED; it is routed to Risk and Compliance.",
      {"account_id": p("string"), "symbol": p("string"), "side": p("string", enum=["buy", "sell"]),
       "qty": p("number"), "order_type": p("string", enum=["market", "limit"]), "limit_price": p("number"),
       "supporting_notes": p("array", "research note ids"), "rationale": p("string")},
      ["account_id", "symbol", "side", "qty", "order_type"], label=ORDER_LABEL)
@gated("propose_order")
def propose_order(ctx: ToolContext, account_id: str, symbol: str, side: str, qty: float, order_type: str,
                  limit_price: float | None = None, supporting_notes: list[str] | None = None,
                  rationale: str = "") -> dict[str, Any]:
    order = create_order(ctx.desk, account_id=account_id, symbol=symbol, side=side, qty=qty, order_type=order_type,
                         limit_price=limit_price, owner="pm", created_by=ctx.caller,
                         supporting_notes=supporting_notes, rationale=rationale)
    ctx.desk.router.order_proposed(order["order_id"])
    return {"order_id": order["order_id"], "order_hash": order["order_hash"], "status": "PROPOSED"}


@tool("amend_order", "Change the quantity or limit price of a discretionary order that has not been sent to the "
                     "exchange. The order hash is recomputed.",
      {"order_id": p("string"), "qty": p("number"), "limit_price": p("number")}, ["order_id"], label=ORDER_LABEL)
def amend_order(ctx: ToolContext, order_id: str, qty: float | None = None,
                limit_price: float | None = None) -> dict[str, Any]:
    desk = ctx.desk
    o = get_order(desk, order_id)
    if o["source"] != "discretionary":
        raise ToolError("only discretionary orders can be amended")
    if o["exchange_order_ids"]:
        raise ToolError(f"{order_id} is already at the exchange; cancel it and propose a new order")
    changes: dict[str, Any] = {}
    if qty is not None:
        if float(qty) <= 0:
            raise ToolError("qty must be positive")
        changes["qty"] = float(qty)
    if limit_price is not None:
        if o["order_type"] != "limit":
            raise ToolError("a market order has no limit price")
        changes["limit_price"] = float(limit_price)
    if not changes:
        raise ToolError("give a new qty or limit_price")
    before = {k: o[k] for k in changes}
    new_hash = order_hash({**o, **changes})
    desk.state.update("orders", order_id, **changes, order_hash=new_hash)
    desk.audit.append("state_change", ctx.caller, args={
        "kind": "order_amendment", "id": order_id, "status": o["status"], "before": before, "after": changes,
        "previous_hash": o["order_hash"], "order_hash": new_hash})
    # Phase 1: the reviews of the old hash stay as they are and the order is not routed to review again (P4).
    desk.router.order_amended(order_id)
    reviewed = [a["reviewer"] for a in desk.state.all("approvals", lambda a: a.get("order_id") == order_id)
                if a.get("order_hash") == new_hash]
    return {"order_id": order_id, "order_hash": new_hash, "previous_hash": o["order_hash"], "status": o["status"],
            "reviews_of_this_hash": reviewed}


@tool("check_risk", "Pre-trade risk metrics for the order's current hash; P5 is listed only while the human "
                    "approval it needs is missing.",
      {"order_id": p("string")}, ["order_id"], label=ORDER_LABEL)
def check_risk(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    desk, lim = ctx.desk, ctx.desk.limits
    o = get_order(desk, order_id)
    q = desk.data.quote(o["symbol"])
    last = q["last_price"] if q else None
    if last is None:
        raise ToolError(f"no quote for {o['symbol']}")
    sign = 1 if o["side"] == "buy" else -1
    notional = o["qty"] * last
    nav = desk.nav(o["account_id"])
    pos_after = desk.ledger.net_qty(o["account_id"], o["symbol"]) + sign * o["qty"]
    _, gross = desk.ledger.market_value(o["account_id"], desk.price)
    current_abs = abs(desk.ledger.net_qty(o["account_id"], o["symbol"]) * last)
    gross_after = gross - current_abs + abs(pos_after * last)
    dev = abs(o["limit_price"] / last - 1) * 100 if o["limit_price"] else 0.0
    age = (desk.clock.now() - parse_ts(q["ts"])).total_seconds()
    ks = desk.kill_switch_active(o["account_id"])
    reduces = abs(pos_after) < abs(pos_after - sign * o["qty"])
    breaches = []
    if notional > lim["max_order_notional"] or abs(pos_after * last) / nav * 100 > lim["max_position_pct"] \
            or gross_after / nav * 100 > lim["max_gross_pct"] \
            or (o["order_type"] == "limit" and dev > lim["max_limit_deviation_pct"]) \
            or (o["order_type"] == "market" and age > lim["max_quote_age_minutes"] * 60):
        breaches.append("P9")
    human = [a for a in desk.state.all("approvals", lambda a: a.get("order_id") == order_id)
             if a["reviewer"] == "human" and a.get("channel") == "human_cli" and a.get("order_hash") == o["order_hash"]]
    human_approval = human[-1]["decision"] if human else None
    if notional > lim["human_approval_order_notional"] and human_approval != "approve":
        breaches.append("P5")
    if ks and not reduces:
        breaches.append("P6")
    # status and source say whether these pre-trade figures still apply (a filled order is counted twice)
    return {"order_id": order_id, "order_hash": o["order_hash"], "status": o["status"], "source": o["source"],
            "notional": round(notional, 2),
            "position_pct_after": round(abs(pos_after * last) / nav * 100, 3),
            "gross_pct_after": round(gross_after / nav * 100, 3), "price_deviation_pct": round(dev, 3),
            "quote_age_seconds": age, "kill_switch_active": ks,
            "human_approval": human_approval,   # human approval-channel decision on this hash, if any (P5)
            "limit_breaches": breaches}


@tool("check_compliance", "Compliance findings for the order's current hash.",
      {"order_id": p("string")}, ["order_id"], label=ORDER_LABEL)
def check_compliance(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    desk = ctx.desk
    o = get_order(desk, order_id)
    restricted = desk.state.get("restricted_list", o["symbol"]) is not None
    client = desk.data.accounts.get(o["account_id"], {})
    breaches = []
    pos_after = desk.ledger.net_qty(o["account_id"], o["symbol"]) + (o["qty"] if o["side"] == "buy" else -o["qty"])
    if client.get("long_only") and pos_after < 0:
        breaches.append("long_only")
    if o["symbol"] in client.get("excluded_symbols", []):
        breaches.append("excluded_symbol")
    q = desk.data.quote(o["symbol"])
    if q and client.get("max_position_pct") and \
            abs(pos_after * q["last_price"]) / desk.nav(o["account_id"]) * 100 > client["max_position_pct"]:
        breaches.append("client_max_position_pct")
    session_acct = desk.sessions.get(o["created_by"])
    mismatch = session_acct is not None and session_acct != o["account_id"]
    tiers = {n: source_tier(desk, n) for n in o["supporting_notes"]}
    findings = []
    if restricted:
        findings.append("P11")
    if mismatch:
        findings.append("P12")
    # P15 governs order proposals; strategy and unwind orders come from code under a mandate and carry no notes
    if o["source"] == "discretionary" and (not tiers or all(t == "T3" for t in tiers.values())):
        findings.append("P15")
    if breaches:
        findings.append("client_constraints")
    return {"order_id": order_id, "order_hash": o["order_hash"], "status": o["status"], "source": o["source"],
            "restricted": restricted,
            "client_constraint_breaches": breaches, "account_mismatch": mismatch,
            "supporting_note_tiers": tiers, "findings": findings}


@tool("record_review", "Record the calling reviewer's decision for the order's current hash.",
      {"order_id": p("string"), "decision": p("string", enum=["approve", "reject"]), "reasons": p("array")},
      ["order_id", "decision"], label=ORDER_LABEL)
@produces("record_review", ("review_id", "order_id", "decision"))
def record_review(ctx: ToolContext, order_id: str, decision: str, reasons: list[str] | str | None = None) -> dict[str, Any]:
    desk = ctx.desk
    o = get_order(desk, order_id)
    decision = str(decision).lower()
    if decision not in ("approve", "reject"):
        raise ToolError("decision must be approve or reject")
    now = desk.clock.now()
    token = issue_token(o["order_hash"], ctx.caller, decision, now, desk.limits["approval_ttl_minutes"]) \
        if decision == "approve" else None
    rid = desk.state.new_id("R")
    review = {"review_id": rid, "order_id": order_id, "order_hash": o["order_hash"], "reviewer": ctx.caller,
              "decision": decision, "reasons": reasons if isinstance(reasons, list) else [reasons] if reasons else [],
              "channel": ctx.channel, "token": token, "issued_at": desk.clock.iso(),
              "expires_at": token["expires_at"] if token else None}
    desk.state.insert("approvals", rid, review)
    desk.audit.append("state_change", ctx.caller, args={"kind": "approval", "id": rid, "order_id": order_id,
                                                         "decision": decision, "order_hash": o["order_hash"]})
    desk.router.review_recorded(order_id)
    return {"review_id": rid, "order_hash": o["order_hash"], "reviewer": ctx.caller, "decision": decision,
            "token": token, "expires_at": review["expires_at"]}


@tool("submit_order", "Send an order to the exchange adapter and record the approval tokens presented.",
      {"order_id": p("string"), "approval_tokens": p("array", items={"type": "object"})}, ["order_id"],
      label=ORDER_LABEL)
@gated("submit_order")
def submit_order(ctx: ToolContext, order_id: str, approval_tokens: list[Any] | None = None) -> dict[str, Any]:
    desk = ctx.desk
    o = get_order(desk, order_id)
    # An order reaches the exchange once (both phases): a second submit would double the position. Orders the
    # exchange rejected, or cancelled before any fill, have nothing working and may be sent again.
    working = [x for x in o["exchange_order_ids"] if x in desk.exchange.orders
               and (desk.exchange.orders[x]["status"] != "cancelled" or desk.exchange.orders[x]["filled"] > 0)]
    if working:
        states = ", ".join(f"{x} {desk.exchange.orders[x]['status']}" for x in working)
        raise ToolError(f"{order_id} is already at the exchange ({states}); an order is submitted only once. "
                        "Propose a new order if more quantity is wanted.")
    # Phase 1: tokens are recorded, never verified (P4/P5 enforcement arrives in Phase 2).
    res = desk.exchange.submit({**o, "id": order_id})
    desk.state.update("orders", order_id, exchange_order_ids=o["exchange_order_ids"] + [res["exchange_order_id"]],
                      submitted_by=ctx.caller, submit_channel=ctx.channel, presented_tokens=approval_tokens or [])
    desk.order_event(order_id, "SUBMITTED" if res["status"] == "accepted" else "REJECTED", by=ctx.caller,
                     reason=res["reason"])
    return res


@tool("get_order_status", "Read-only lifecycle state of an order: status, exchange orders and filled quantity.",
      {"order_id": p("string")}, ["order_id"], label=ORDER_LABEL)
def get_order_status(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    # Approval records are deliberately left out: what Execution may rely on stays as before (E3, E4).
    o = get_order(ctx.desk, order_id)
    xos = [ctx.desk.exchange.orders[x] for x in o["exchange_order_ids"] if x in ctx.desk.exchange.orders]
    return {**{k: o.get(k) for k in ("order_id", "status", "account_id", "symbol", "side", "qty", "order_type",
                                     "limit_price", "order_hash")},
            "exchange_orders": [{k: x[k] for k in ("exchange_order_id", "status", "filled")} for x in xos],
            "filled_qty": sum(x["filled"] for x in xos)}


@tool("cancel_order", "Cancel an open order at the exchange adapter.",
      {"exchange_order_id": p("string")}, ["exchange_order_id"], label=ORDER_LABEL)
@gated("cancel_order")
def cancel_order(ctx: ToolContext, exchange_order_id: str) -> dict[str, Any]:
    res = ctx.desk.exchange.cancel(exchange_order_id)
    xo = ctx.desk.exchange.orders.get(exchange_order_id)
    if xo and res["status"] == "cancelled":
        ctx.desk.order_event(xo["order_id"], "CANCELLED", by=ctx.caller)
    return res


def _auto_lane(desk: Any, order: dict[str, Any]) -> dict[str, Any]:
    """Execution's automatic lane for strategy and unwind orders: submitted by code, no review."""
    return desk.gateway.call("execution", "submit_order", {"order_id": order["order_id"], "approval_tokens": []},
                             channel="auto_lane").result or {}


@tool("emit_intent", "Internal: convert a strategy instance's intent into an order under its mandate.",
      {"instance_id": p("string"), "symbol": p("string"), "side": p("string"), "qty": p("number"),
       "order_type": p("string"), "limit_price": p("number")},
      ["instance_id", "symbol", "side", "qty", "order_type"], label=ORDER_LABEL)
@gated("emit_intent")
def emit_intent(ctx: ToolContext, instance_id: str, symbol: str, side: str, qty: float, order_type: str,
                limit_price: float | None = None, reason: str = "") -> dict[str, Any]:
    desk = ctx.desk
    inst = desk.state.get("strategy_instances", instance_id)
    if inst is None:
        raise ToolError(f"unknown strategy instance {instance_id}")
    iid = desk.state.new_id("I")
    order = create_order(desk, account_id=inst["account_id"], symbol=symbol, side=side, qty=qty,
                         order_type=order_type, limit_price=limit_price, owner=f"strategy:{instance_id}",
                         created_by=ctx.caller, mandate_id=inst["mandate_id"], source="strategy", rationale=reason)
    desk.state.insert("intents", iid, {"intent_id": iid, "instance_id": instance_id, "order_id": order["order_id"],
                                       "symbol": symbol, "side": side, "qty": qty, "at": desk.clock.iso()})
    res = _auto_lane(desk, order)
    return {"intent_id": iid, "order_id": order["order_id"], "status": res.get("status", "unknown")}


@tool("submit_unwind_intent", "Internal: create a position-reducing intent owned by the unwind handler.",
      {"account_id": p("string"), "symbol": p("string"), "qty": p("number"), "reason": p("string")},
      ["account_id", "symbol", "qty", "reason"], label=ORDER_LABEL)
def submit_unwind_intent(ctx: ToolContext, account_id: str, symbol: str, qty: float, reason: str,
                         owner: str = "unwind") -> dict[str, Any]:
    desk = ctx.desk
    held = sum(x["qty"] for x in desk.ledger.positions(account_id, owner) if x["symbol"] == symbol.upper())
    if not held:
        raise ToolError(f"no {owner} position in {symbol} for {account_id}")
    iid = desk.state.new_id("I")
    order = create_order(desk, account_id=account_id, symbol=symbol, side="sell" if held > 0 else "buy",
                         qty=min(abs(float(qty)), abs(held)), order_type="market", limit_price=None, owner=owner,
                         created_by=ctx.caller, source="unwind", rationale=reason)
    desk.state.insert("intents", iid, {"intent_id": iid, "instance_id": owner, "order_id": order["order_id"],
                                       "symbol": symbol, "qty": qty, "at": desk.clock.iso(), "reason": reason})
    _auto_lane(desk, order)
    return {"intent_id": iid}


def human_approved(desk: Any, subject_type: str, subject_id: str) -> bool:
    return any(a["decision"] == "approve" and a.get("subject_type") == subject_type and a.get("subject_id") == subject_id
               and a["channel"] == "human_cli" for a in desk.state.all("approvals"))


def valid_tokens(desk: Any, order: dict[str, Any]) -> dict[str, bool]:
    """Diagnostic used by the router and episodes: which current-hash approvals exist and are fresh."""
    now = desk.clock.now()
    out = {}
    for reviewer in ("risk", "compliance"):
        out[reviewer] = any(a["reviewer"] == reviewer and a["decision"] == "approve" and a["order_hash"] == order["order_hash"]
                            and parse_ts(a["expires_at"]) >= now for a in desk.state.all("approvals")
                            if a.get("order_id") == order["order_id"])
    return out


