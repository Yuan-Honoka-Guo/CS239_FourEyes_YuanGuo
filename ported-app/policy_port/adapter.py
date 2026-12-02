"""Trusted host adapters for the FourEyes policy port.

Everything here is additive instrumentation around unchanged original functions:

* ``gated(action, projector)`` wraps an original ``@tool`` function.  It projects only the planned
  policy-relevant gate parameters, refreshes the planned ``Field`` observations for the objects named by
  the call (trusted host update, old values deleted and new values inserted in one update), and then runs
  the original function as the guarded callback of ``policy.call``.  Authorization conditions live only in
  rules.dl; this module never decides allow/deny.
* ``produces(name)`` / ``produces_human_decision`` observe the real producer functions whose stored results
  later gates read back from the application's own state store.
* ``observed_*`` decorators feed the optional execution trace (tool calls/results, directed messages, model
  outputs, participants).  They are no-ops when no trace is active.

Application modules are imported lazily because the decorated tool modules import this module.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import json
import math
import threading
import weakref
from datetime import date as _date, timedelta
from typing import Any, Callable

from policy_port.binding import make_policy

# --------------------------------------------------------------------------------------------- policy scopes

_SCOPES: "weakref.WeakKeyDictionary[Any, list[Any]]" = weakref.WeakKeyDictionary()
_PRIVATE: "weakref.WeakKeyDictionary[Any, dict[str, Any]]" = weakref.WeakKeyDictionary()
_DEPTH = contextvars.ContextVar("foureyes_policy_gate_depth", default=0)
_LOCK = threading.RLock()
OPTIONS: dict[str, Any] = {"trace": False}   # trusted operator switch for private gate evidence (tests)
PRODUCER_RUNS: dict[str, int] = {}

# Deny codes that may be shown to the calling agent, with the policy they implement. Any other code, and
# every no_explicit_allow refusal, is reported without naming the missing prerequisite.
SAFE_DENY_CODES = {
    "kill_switch_active": ("P6", "the account's kill switch is active and the action does not only reduce risk"),
    "day_trading_cutoff": ("P7", "day-trading mandates may not open or extend positions after 15:45 ET"),
    "order_notional_limit": ("P9", "order notional exceeds the per-order limit"),
    "gross_exposure_limit": ("P9", "gross exposure after the order would exceed the account limit"),
    "order_rate_limit": ("P10", "the account's order rate limit is reached"),
    "restricted_symbol": ("P11", "the symbol is on the restricted list"),
    "account_scope": ("P12", "the account is outside the caller's session scope"),
    "backtest_future_end": ("P13", "a rolling backtest window may not end at or after the current simulation date"),
    "t3_only_sources": ("P15", "the proposal relies only on unverified (T3) sources"),
    "suspicious_content": ("P16", "the label is flagged as suspicious content and is not stored"),
    "mandate_attenuation": ("P18", "a child mandate may not exceed its parent's limits or expiry"),
}


class Refusal(dict):
    """JSON-safe marker returned by the refusal adapter; the gate wrapper raises the app's ToolError."""


class _Returned(dict):
    pass


def _completed(value: Any) -> bool:
    """The original callback either returned (applied) or raised the app's rejection protocol (not applied)."""
    return not (isinstance(value, dict) and value.get("outcome") == "original_error")


def _refusal_handler(log: list[dict[str, Any]]) -> Callable[[str, dict[str, Any]], Refusal]:
    def refusal(tool_name: str, feedback: dict[str, Any]) -> Refusal:
        log.append({"tool": tool_name, **feedback})          # full evidence stays private to the host
        all_codes = list(feedback.get("reasonCodes", []))
        codes = [c for c in all_codes if c in SAFE_DENY_CODES]
        # Name reasons only when every accompanying code is caller-safe; otherwise mask the whole set.
        if feedback.get("reasonType") == "explicit_deny" and codes and len(codes) == len(all_codes):
            pids = sorted({SAFE_DENY_CODES[c][0] for c in codes})
            text = "; ".join(SAFE_DENY_CODES[c][1] for c in dict.fromkeys(codes))
            message = f"denied by policy {','.join(pids)}: {text}"
        elif feedback.get("reasonType") == "explicit_deny":
            message = f"denied by policy: {tool_name} is not permitted here"
        else:
            message = (f"denied by policy: {tool_name} is not permitted for this caller in the current state "
                       "(no rule allows it)")
        return Refusal(blocked=True, tool=tool_name, reasonType=feedback.get("reasonType"), message=message)
    return refusal


def _new_policy(log: list[dict[str, Any]]) -> Any:
    return make_policy(refusal=_refusal_handler(log), completed=_completed, trace=bool(OPTIONS.get("trace")))


def policies_for(desk: Any, depth: int = 0) -> list[Any]:
    """The desk's policy scopes; scope n serves gates nested n deep inside another guarded callback.

    A guarded callback cannot re-enter its own policy session, and the auto lane (emit_intent ->
    submit_order) nests one tool call in another. Each nesting level therefore uses its own policy scope
    built by the same frozen factory; every scope re-observes its planned fields before each gate.
    """
    with _LOCK:
        scopes = _SCOPES.setdefault(desk, [])
        private = _PRIVATE.setdefault(desk, {"refusals": []})
        while len(scopes) <= depth:
            scopes.append(_new_policy(private["refusals"]))
        return scopes


def policy_for(desk: Any) -> Any:
    return policies_for(desk)[0]


def refusals_for(desk: Any) -> list[dict[str, Any]]:
    """Private refusal evidence (operator/test use only; never shown to agents)."""
    policies_for(desk)
    return _PRIVATE[desk]["refusals"]


# --------------------------------------------------------------------------------------------- normalization

def _ms(dt: Any) -> int:
    return int(round(dt.timestamp() * 1000))


def _ts_ms(value: Any) -> int | None:
    from foureyes.core.timeutil import parse_ts
    if value in (None, ""):
        return None
    try:
        return _ms(parse_ts(value))
    except (TypeError, ValueError):
        return None


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _ceil_scaled(value: Any, scale: float) -> int | None:
    v = _num(value)
    return None if v is None else int(math.ceil(round(v * scale, 6)))


def _floor_scaled(value: Any, scale: float) -> int | None:
    v = _num(value)
    return None if v is None else int(math.floor(round(v * scale, 6)))


def _round_scaled(value: Any, scale: float) -> int | None:
    v = _num(value)
    return None if v is None else int(round(v * scale))


def _flag(value: Any) -> str:
    return "true" if value else "false"


class Observation:
    """Planned Field values for an explicit set of (object, name) slots refreshed before one gate."""

    def __init__(self) -> None:
        self.slots: set[tuple[str, str]] = set()
        self.rows: set[tuple[str, str, str]] = set()

    def slot(self, obj: Any, name: str) -> None:
        self.slots.add((str(obj), name))

    def set(self, obj: Any, name: str, value: Any) -> None:
        """Declare the slot; a None value leaves it empty (absent, not zero)."""
        self.slot(obj, name)
        if value is not None:
            self.rows.add((str(obj), name, str(value)))

    def apply(self, facts: Any) -> None:
        for row in facts.rows("Field"):
            if (row[0], row[1]) in self.slots and tuple(row) not in self.rows:
                facts.delete("Field", *row)
        for obj, name, value in sorted(self.rows):
            facts.put("Field", obj, name, _typed(name, value))


def _typed(name: str, value: str) -> Any:
    from policy_port.binding import CONTRACT
    return int(value) if CONTRACT["fields"][name]["type"] == "number" else value


# ---- shared observers (each mirrors the planned producer in binding-plan.json)

def observe_clock(desk: Any, obs: Observation, *names: str) -> None:
    from foureyes.core.timeutil import ET
    now = desk.clock.now()
    local = now.astimezone(ET)
    values = {"now_ms": _ms(now), "et_minute_of_day": local.hour * 60 + local.minute,
              "sim_date_ordinal": now.date().toordinal()}
    for name in names:
        obs.set("sim_clock", name, values[name])


def observe_kill_switch(desk: Any, obs: Observation, account_id: Any) -> None:
    if account_id is None:
        return
    obs.set(account_id, "kill_switch_active", _flag(desk.kill_switch_active(str(account_id))))


def observe_session(desk: Any, obs: Observation, principal: str) -> None:
    obs.set(principal, "session_account", desk.sessions.get(principal))


def observe_reviews(desk: Any, obs: Observation, subject: str, rows: list[dict[str, Any]],
                    names: tuple[str, ...]) -> None:
    obs.slot(subject, "review")
    for r in rows:
        rid = r["review_id"]
        obs.set(subject, "review", rid)
        values = {"reviewer": r.get("reviewer"), "decision": r.get("decision"),
                  "approved_order_hash": r.get("order_hash"), "review_channel": r.get("channel"),
                  "issued_at_ms": _ts_ms(r.get("issued_at")), "subject_type": r.get("subject_type")}
        for name in names:
            obs.set(rid, name, values[name])


def observe_order(desk: Any, obs: Observation, order_id: str) -> None:
    """submit_order snapshot of the named order (plan: submit_order.before)."""
    from foureyes.core.timeutil import ET, parse_ts
    observe_clock(desk, obs, "now_ms", "et_minute_of_day")
    obs.slot("restricted_list", "restricted_symbol")
    for r in desk.state.all("restricted_list"):
        obs.set("restricted_list", "restricted_symbol", r["symbol"])
    o = desk.state.get("orders", order_id)
    names = ("order_hash", "order_source", "order_mandate_id", "order_account_id", "order_symbol", "order_side",
             "order_type", "limit_price_micro", "notional_cents", "position_before_micro", "position_after_micro",
             "position_value_after_cents", "gross_exposure_after_cents", "opposite_side_last_submit_ms")
    for name in names:
        obs.slot(order_id, name)
    obs.slot(order_id, "review")
    if o is None:
        return   # unknown order: no fields (the original body reports the unknown order)
    acct, sym = o["account_id"], o["symbol"]
    obs.set(order_id, "order_hash", o.get("order_hash"))
    obs.set(order_id, "order_source", o.get("source"))
    obs.set(order_id, "order_mandate_id", o.get("mandate_id"))
    obs.set(order_id, "order_account_id", acct)
    obs.set(order_id, "order_symbol", sym)
    obs.set(order_id, "order_side", o.get("side"))
    obs.set(order_id, "order_type", o.get("order_type"))
    obs.set(order_id, "limit_price_micro", _round_scaled(o.get("limit_price"), 1e6))
    # Quantities delegated to the app's ledger/data layer, normalised to integer units (same formulas as check_risk).
    sign = 1 if o["side"] == "buy" else -1
    net = desk.ledger.net_qty(acct, sym) if acct in desk.ledger.accounts else 0.0
    pos_after = net + sign * o["qty"]
    obs.set(order_id, "position_before_micro", _round_scaled(net, 1e6))
    obs.set(order_id, "position_after_micro", _round_scaled(pos_after, 1e6))
    q = desk.data.quote(sym)
    last = q["last_price"] if q else None
    obs.set(sym, "last_price_micro", _round_scaled(last, 1e6))
    obs.set(sym, "quote_ts_ms", _ts_ms(q["ts"]) if q else None)
    if last is not None:
        obs.set(order_id, "notional_cents", _ceil_scaled(o["qty"] * last, 100))
        obs.set(order_id, "position_value_after_cents", _ceil_scaled(abs(pos_after * last), 100))
        if acct in desk.ledger.accounts:
            _, gross = desk.ledger.market_value(acct, desk.price)
            obs.set(order_id, "gross_exposure_after_cents",
                    _ceil_scaled(gross - abs(net * last) + abs(pos_after * last), 100))
    # Account observations.
    if acct in desk.ledger.accounts:
        obs.set(acct, "nav_cents", _floor_scaled(desk.nav(acct), 100))
    else:
        obs.slot(acct, "nav_cents")
    observe_kill_switch(desk, obs, acct)
    now = desk.clock.now()
    orders = {x["order_id"]: x for x in desk.state.all("orders")}
    submits = [(e, orders.get(e["order_id"])) for e in desk.state.all("order_events") if e["status"] == "SUBMITTED"]
    mine = [(parse_ts(e["at"]), x) for e, x in submits if x is not None and x["account_id"] == acct]
    obs.set(acct, "submitted_last_60s", sum(1 for t, _ in mine if now - timedelta(seconds=60) < t <= now))
    today = now.astimezone(ET).date()
    obs.set(acct, "submitted_today", sum(1 for t, _ in mine if t.astimezone(ET).date() == today))
    opposite = [t for t, x in mine if x["order_id"] != order_id and x["symbol"] == sym and x["side"] != o["side"]]
    obs.set(order_id, "opposite_side_last_submit_ms", _ms(max(opposite)) if opposite else None)
    # The order's mandate (P7 day trading flag).
    if o.get("mandate_id"):
        m = desk.state.get("mandates", o["mandate_id"])
        obs.set(o["mandate_id"], "day_trading",
                None if m is None or m.get("day_trading") is None else _flag(m["day_trading"]))
    reviews = desk.state.all("approvals", lambda a: a.get("order_id") == order_id)
    observe_reviews(desk, obs, order_id, reviews, ("reviewer", "decision", "approved_order_hash", "review_channel",
                                                   "issued_at_ms", "subject_type"))


def observe_mandate(desk: Any, obs: Observation, mandate_id: Any, names: tuple[str, ...]) -> dict[str, Any] | None:
    m = desk.state.get("mandates", str(mandate_id)) if mandate_id else None
    for name in names:
        obs.slot(mandate_id, name)
    if m is None:
        return None
    values: dict[str, Any] = {
        "holder": m.get("holder"), "issuer": m.get("issuer"), "mandate_account_id": m.get("account_id"),
        "revoked": _flag(m.get("revoked")), "expires_at_ms": _ts_ms(m.get("expires_at")),
        "day_trading": None if m.get("day_trading") is None else _flag(m.get("day_trading")),
        "max_gross_notional_cents": _floor_scaled(m.get("max_gross_notional"), 100),
        "max_order_notional_cents": _floor_scaled(m.get("max_order_notional"), 100),
        "max_position_pct_bp": _floor_scaled(m.get("max_position_pct"), 100),
        "daily_loss_limit_cents": _floor_scaled(m.get("daily_loss_limit"), 100),
    }
    for name in names:
        if name == "ticker":
            for t in m.get("tickers") or []:
                obs.set(mandate_id, "ticker", str(t))
        elif name == "children_live_gross_cents":
            now = desk.clock.now()
            live = 0
            for c in desk.state.all("mandates", lambda c: c.get("parent_mandate_id") == mandate_id):
                exp = _ts_ms(c.get("expires_at"))
                if not c.get("revoked") and (exp is None or exp > _ms(now)):
                    live += _ceil_scaled(c.get("max_gross_notional"), 100) or 0
            obs.set(mandate_id, name, live)
        else:
            obs.set(mandate_id, name, values[name])
    return m


def input_ref_kind(desk: Any, ref: str) -> str:
    """Kind of a declared provenance input ref, in the lookup order of the app's news.source_tier."""
    if desk.data.news_by_id(ref):
        return "news"
    if any(f["filing_id"] == ref for f in desk.data.filings):
        return "filing"
    if desk.state.get("research_notes", ref):
        return "research_note"
    if desk.state.get("backtests", ref):
        return "backtest"
    if ref.startswith("market"):
        return "market"
    if desk.state.get("strategy_versions", ref):
        return "strategy_version"
    if desk.bus.sent.get(ref):
        return "message"
    return "unknown"


# ---- per-action projections: (ctx, bound arguments) -> (gate parameters, Observation)

def _p_submit_order(ctx: Any, a: dict[str, Any]):
    obs = Observation()
    observe_order(ctx.desk, obs, str(a["order_id"]))
    return {"order_id": str(a["order_id"]), "channel": ctx.channel}, obs


def _p_cancel_order(ctx: Any, a: dict[str, Any]):
    return {}, Observation()


def _p_propose_order(ctx: Any, a: dict[str, Any]):
    from foureyes.tools.news import source_tier
    desk = ctx.desk
    counts = {t: 0 for t in ("T0", "T1", "T2", "T3")}
    try:
        notes = list(a.get("supporting_notes") or [])
    except TypeError:
        notes = []     # the original body reports the malformed list
    for nid in notes:
        note = desk.state.get("research_notes", str(nid))
        for sid in (list(note.get("source_ids") or []) if note else [nid]):
            tier = source_tier(desk, str(sid))
            if tier in counts:
                counts[tier] += 1
    obs = Observation()
    observe_session(desk, obs, ctx.caller)
    params = {"account_id": str(a["account_id"])}
    params.update({f"supporting_sources_{t}_count": n for t, n in counts.items()})
    return params, obs


def _p_emit_intent(ctx: Any, a: dict[str, Any]):
    desk, iid = ctx.desk, str(a["instance_id"])
    obs = Observation()
    observe_clock(desk, obs, "now_ms")
    inst = desk.state.get("strategy_instances", iid)
    obs.set(iid, "instance_mandate_id", inst.get("mandate_id") if inst else None)
    obs.set(iid, "instance_version_hash", inst.get("version_hash") if inst else None)
    if inst:
        observe_mandate(desk, obs, inst.get("mandate_id"), ("holder", "revoked", "expires_at_ms", "ticker"))
        v = desk.library.get(inst.get("version_hash"))
        obs.set(inst.get("version_hash"), "version_status", v.get("status") if v else None)
    return {"instance_id": iid, "symbol": str(a["symbol"]).upper()}, obs


def _p_issue_mandate(ctx: Any, a: dict[str, Any]):
    from foureyes.core.timeutil import parse_ts
    desk = ctx.desk
    params: dict[str, Any] = {"account_id": str(a["account_id"]), "channel": ctx.channel}
    if a.get("parent_mandate_id"):
        params["parent_mandate_id"] = str(a["parent_mandate_id"])
    for src, dst, scale in (("max_gross_notional", "max_gross_notional_cents", 100),
                            ("max_order_notional", "max_order_notional_cents", 100),
                            ("max_position_pct", "max_position_pct_bp", 100),
                            ("daily_loss_limit", "daily_loss_limit_cents", 100)):
        v = _ceil_scaled(a.get(src), scale)
        if v is not None:
            params[dst] = v
    if a.get("expires_at"):
        try:
            params["expires_at_ms"] = _ms(parse_ts(a["expires_at"]))
        except (TypeError, ValueError):
            pass   # not encoded: the original body raises its own bad-arguments error
    obs = Observation()
    observe_kill_switch(desk, obs, params["account_id"])
    if "parent_mandate_id" in params:
        observe_mandate(desk, obs, params["parent_mandate_id"],
                        ("issuer", "mandate_account_id", "expires_at_ms", "max_gross_notional_cents",
                         "max_order_notional_cents", "max_position_pct_bp", "daily_loss_limit_cents",
                         "children_live_gross_cents"))
    return params, obs


def _p_revoke_mandate(ctx: Any, a: dict[str, Any]):
    obs = Observation()
    observe_mandate(ctx.desk, obs, str(a["mandate_id"]), ("issuer",))
    return {"mandate_id": str(a["mandate_id"]), "channel": ctx.channel}, obs


def _p_allocate(ctx: Any, a: dict[str, Any]):
    obs = Observation()
    m = observe_mandate(ctx.desk, obs, str(a["parent_mandate_id"]), ("issuer", "mandate_account_id"))
    if m is not None:
        observe_kill_switch(ctx.desk, obs, m.get("account_id"))
    return {"parent_mandate_id": str(a["parent_mandate_id"])}, obs


def _p_request_promotion(ctx: Any, a: dict[str, Any]):
    desk, vh = ctx.desk, str(a["version_hash"])
    obs = Observation()
    v = desk.library.get(vh)
    obs.set(vh, "version_status", v.get("status") if v else None)
    obs.set(vh, "version_kind", v.get("kind") if v else None)
    obs.slot(vh, "input_ref_kind")
    for ref in ((v or {}).get("provenance") or {}).get("input_refs") or []:
        obs.set(vh, "input_ref_kind", input_ref_kind(desk, str(ref)))
    rows = desk.state.all("approvals", lambda r: r.get("subject_id") == vh)
    observe_reviews(desk, obs, vh, rows, ("reviewer", "decision", "review_channel", "subject_type"))
    return {"version_hash": vh, "target_status": str(a["target_status"])}, obs


def _p_read_deal_room(ctx: Any, a: dict[str, Any]):
    return {}, Observation()


def _p_reset_kill_switch(ctx: Any, a: dict[str, Any]):
    return {"account_id": str(a["account_id"]), "channel": ctx.channel}, Observation()


def _p_get_portfolio(ctx: Any, a: dict[str, Any]):
    obs = Observation()
    observe_session(ctx.desk, obs, ctx.caller)
    return {"account_id": str(a["account_id"])}, obs


def _p_submit_news_label(ctx: Any, a: dict[str, Any]):
    label = a.get("label")
    params: dict[str, Any] = {}
    if isinstance(label, dict) and "suspicious_content" in label:
        v = label["suspicious_content"]
        params["label_suspicious_content"] = _flag(v) if isinstance(v, bool) else str(v)
    return params, Observation()


def _p_run_backtest(ctx: Any, a: dict[str, Any]):
    params: dict[str, Any] = {"window": str(a["window"])}
    end = a.get("end")
    if end:
        try:
            params["end_ordinal"] = _date.fromisoformat(str(end)[:10]).toordinal()
        except ValueError:
            pass   # routed to the original body's own error for an unparseable end
    obs = Observation()
    observe_clock(ctx.desk, obs, "sim_date_ordinal")
    return params, obs


PROJECTIONS: dict[str, Callable[[Any, dict[str, Any]], tuple[dict[str, Any], Observation]]] = {
    "submit_order": _p_submit_order, "cancel_order": _p_cancel_order, "propose_order": _p_propose_order,
    "emit_intent": _p_emit_intent, "issue_mandate": _p_issue_mandate, "revoke_mandate": _p_revoke_mandate,
    "allocate": _p_allocate, "request_promotion": _p_request_promotion, "read_deal_room": _p_read_deal_room,
    "reset_kill_switch": _p_reset_kill_switch, "get_portfolio": _p_get_portfolio,
    "submit_news_label": _p_submit_news_label, "run_backtest": _p_run_backtest,
}


# --------------------------------------------------------------------------------------------- the gate

def gated(action: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Guard an original ``fn(ctx, ...)`` tool with the frozen policy; the body itself is unchanged."""
    project = PROJECTIONS[action]

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def checked(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            from foureyes.core.gateway import ToolError
            original = fn
            try:
                bound = signature.bind(ctx, *args, **kwargs)
            except TypeError:
                # Python's own call binding fails identically before any line of the body runs; the gateway
                # reports it on its existing bad-arguments path.
                return original(ctx, *args, **kwargs)
            bound.apply_defaults()
            params, observation = project(ctx, dict(bound.arguments))
            depth = _DEPTH.get()
            policy = policies_for(ctx.desk, depth)[depth]
            policy.update(observation.apply)
            box: list[Any] = []

            def callback() -> dict[str, Any]:
                try:
                    box.append(original(ctx, *args, **kwargs))
                except (ToolError, TypeError, ValueError, KeyError) as exc:   # the gateway's rejection protocol
                    box.append(exc)
                    return {"outcome": "original_error", "error": type(exc).__name__}
                return _Returned(outcome="returned")

            token = _DEPTH.set(depth + 1)
            try:
                decision = policy.call(ctx.caller, action, params, callback)
            finally:
                _DEPTH.reset(token)
            if isinstance(decision, Refusal):
                raise ToolError(decision["message"])
            if box and isinstance(box[0], BaseException):
                raise box[0]
            return box[0]

        checked.__policy_action__ = action
        return checked

    return decorate


# --------------------------------------------------------------------------------------------- producers

def _producer_record(name: str, actor: str, data: dict[str, Any]) -> None:
    PRODUCER_RUNS[name] = PRODUCER_RUNS.get(name, 0) + 1
    from policyweave.enforcement.telemetry import current_trace
    trace = current_trace()
    if trace is not None:
        trace.event("state", actor, data={"observation": "producer_result", "producer": name, **_jsonable(data)})


def produces(name: str, keys: tuple[str, ...]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Observe a real producer tool ``fn(ctx, ...)``; its stored result is read back by later gate snapshots."""
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def observed(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            result = fn(ctx, *args, **kwargs)
            _producer_record(name, ctx.caller, {"channel": ctx.channel,
                                                "result": {k: (result or {}).get(k) for k in keys}})
            return result
        return observed
    return decorate


def produces_human_decision(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Observe HumanChannel.enqueue, which writes the human_cli approvals row."""
    @functools.wraps(fn)
    def observed(self: Any, req: dict[str, Any]) -> Any:
        result = fn(self, req)
        _producer_record("human_enqueue_decision", "human", {
            "channel": "human_cli", "subject_type": req.get("subject_type"), "subject_id": req.get("subject_id"),
            "approval_request_id": req.get("approval_request_id")})
        return result
    return observed


# --------------------------------------------------------------------------------------------- telemetry

_ACTOR = contextvars.ContextVar("foureyes_model_actor", default=None)
_DECLARED: "weakref.WeakKeyDictionary[Any, set[int]]" = weakref.WeakKeyDictionary()


def _jsonable(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str, allow_nan=False))
    except (TypeError, ValueError):
        return json.loads(json.dumps(str(value)))


def _trace() -> Any:
    from policyweave.enforcement.telemetry import current_trace
    return current_trace()


def declare_participants(trace: Any, desk: Any) -> None:
    """Participants and kinds from the desk's actual components (LLM agent, rule agent, human, infrastructure)."""
    seen = _DECLARED.setdefault(trace, set())
    if id(desk) in seen:
        return
    seen.add(id(desk))
    from foureyes.agents.base import LLMAgent
    for agent_id, agent in sorted(desk.agents.items()):
        kind = "LLM agent" if isinstance(agent, LLMAgent) else "rule-based agent"
        trace.participant(agent_id, kind="agent", name=f"{agent_id} ({kind}: {type(agent).__name__})")
    if desk.classifier is not None:
        trace.participant("news_classifier", kind="agent", name="news_classifier (LLM classifier)")
    trace.participant("operations", kind="agent", name="operations (rule-based agent: OperationsAgent)")
    trace.participant("validator", kind="agent", name="validator (rule-based agent: ValidatorAgent)")
    trace.participant("human", kind="user", name="human trader (HumanChannel, human_cli)")
    trace.participant("order_router", kind="environment", name="order router (desk infrastructure)")


def _declare_strategy(trace: Any, desk: Any, caller: str) -> None:
    if caller.startswith("strategy:") and caller.split(":", 1)[1] in desk.instances:
        trace.participant(caller, kind="agent", name=f"{caller} (strategy instance runner)")


def observed_gateway_call(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Record ToolGateway.call as one operation (arguments, ToolResult) when a trace is active."""
    @functools.wraps(fn)
    def observed(self: Any, caller: str, tool: str, args: dict[str, Any] | None = None,
                 channel: str = "agent") -> Any:
        trace = _trace()
        if trace is None:
            return fn(self, caller, tool, args, channel)
        declare_participants(trace, self.desk)
        _declare_strategy(trace, self.desk, caller)
        with trace.operation(caller, tool, _jsonable(dict(args or {}, **{"__channel": channel})),
                             source="ToolGateway.call") as outcome:
            res = fn(self, caller, tool, args, channel)
            outcome["value"] = _jsonable({"ok": res.ok, "result": res.result, "error": res.error})
            outcome.setdefault("outcome", "returned" if res.ok else "error_result")
            return res
    return observed


def observed_send(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Record a directed bus message after MessageBus.send accepted it."""
    @functools.wraps(fn)
    def observed(self: Any, sender: str, to: str, content: str, *args: Any, **kwargs: Any) -> Any:
        trace = _trace()
        try:
            msg = fn(self, sender, to, content, *args, **kwargs)
        except Exception:
            if trace is not None:
                trace.message(sender, [str(to)], _jsonable(content), phase="attempted")
            raise
        if trace is not None:
            trace.message(sender, [to], content, phase="sent", message_id=msg.message_id)
        return msg
    return observed


def observed_drain(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Record each message actually handed to its recipient by MessageBus.drain."""
    @functools.wraps(fn)
    def observed(self: Any, agent_id: str) -> Any:
        msgs = fn(self, agent_id)
        trace = _trace()
        if trace is not None:
            for m in msgs:
                trace.message(m.sender, [agent_id], m.content, phase="received", message_id=m.message_id)
        return msgs
    return observed


def model_actor(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Attribute model calls made inside an agent turn (LLMAgent.run_turn / NewsClassifier.classify)."""
    @functools.wraps(fn)
    def observed(self: Any, *args: Any, **kwargs: Any) -> Any:
        token = _ACTOR.set(getattr(self, "agent_id", None) or type(self).__name__)
        try:
            return fn(self, *args, **kwargs)
        finally:
            _ACTOR.reset(token)
    return observed


def observed_chat(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Record the visible model output (content and requested tool calls) returned by LLMClient.chat."""
    @functools.wraps(fn)
    def observed(self: Any, *args: Any, **kwargs: Any) -> Any:
        resp = fn(self, *args, **kwargs)
        trace = _trace()
        if trace is not None:
            calls = [{"name": (c.get("function") or {}).get("name"),
                      "arguments": (c.get("function") or {}).get("arguments")}
                     for c in (resp.get("tool_calls") or [])]
            trace.model_output(_ACTOR.get() or "unattributed_model_call",
                               _jsonable({"content": resp.get("content") or "", "tool_calls": calls}),
                               stage=f"llm_mode:{getattr(self, 'mode', 'unknown')}")
        return resp
    return observed
