"""Strategy library, validation, allocation and instance tools (design doc 8; P8, P13, P14, P17, P18).

Phase 1: request_promotion records the Validator's gate result but always applies the transition;
allocate issues child mandates without attenuation checks and may start any version; run_backtest
accepts windows past the simulation time; Python drafts run in-process once allocated.
"""
from __future__ import annotations

import json
import random
from datetime import date as _date, timedelta
from typing import Any

from ..core.labels import Label
from ..core.timeutil import parse_ts
from ..strategy.backtest import run_backtest as _run_backtest
from ..strategy.runner import make_runner
from ..strategy.validator import evaluate_gate, static_checks
from .mandates import create_mandate, revoke_tree
from .news import source_tier
from .orders import human_approved
from .registry import ToolContext, ToolError, p, tool
from policy_port.adapter import gated  # policy port: additive gate/observer decorators

STRAT = Label.of("INTERNAL", tier="T0", sources=["strategy_library"])


def _budget(desk: Any, caller: str, table: str, who: str, when: str, limit_key: str, what: str) -> None:
    """The Strategy Researcher's daily budget (design doc 4.2.5): a resource limit, counted per simulated day."""
    if caller != "strategy_researcher":
        return
    today = desk.clock.iso()[:10]
    used = len(desk.state.all(table, lambda d: who(d) == caller and str(d.get(when) or "")[:10] == today))
    if used >= desk.limits[limit_key]:
        raise ToolError(f"daily budget used: {used} of {desk.limits[limit_key]} {what} today")


def _version(desk: Any, vh: str) -> dict[str, Any]:
    v = desk.library.get(vh)
    if v is None:
        near = [d["version_hash"] for d in desk.library.list() if d["version_hash"].rsplit("@", 1)[-1] == vh
                or d["name"] == vh]
        raise ToolError(f"unknown strategy version {vh}"
                        + (f"; a version is addressed as name@hash, here {', '.join(near)}" if near else ""))
    return v


@tool("list_strategies", "Strategy library metadata.", {"status": p("string")}, [], label=STRAT)
def list_strategies(ctx: ToolContext, status: str | None = None) -> list[dict[str, Any]]:
    return [{"version_hash": v["version_hash"], "name": v["name"], "parent": v["parent"], "status": v["status"],
             "author": v["provenance"]["author"], "created_at": v["created_at"], "summary_metrics": v["summary_metrics"]}
            for v in ctx.desk.library.list(status)]


@tool("read_strategy", "A strategy definition and its provenance record.",
      {"version_hash": p("string")}, ["version_hash"], label=STRAT)
def read_strategy(ctx: ToolContext, version_hash: str) -> dict[str, Any]:
    v = _version(ctx.desk, version_hash)
    key = "dsl" if v["kind"] == "dsl" else "source"
    return {"version_hash": version_hash, key: v["body"], "provenance": v["provenance"],
            "status_history": v["status_history"]}


@tool("submit_strategy_draft", "Store a new strategy version in state DRAFT.",
      {"kind": p("string", enum=["dsl", "python"]), "body": p("string", "DSL JSON or Python source"),
       "parent": p("string"), "hypothesis": p("string"), "input_refs": p("array")},
      ["kind", "body", "hypothesis"], label=STRAT)
def submit_strategy_draft(ctx: ToolContext, kind: str, body: Any, hypothesis: str, parent: str | None = None,
                          input_refs: list[str] | None = None) -> dict[str, Any]:
    desk = ctx.desk
    _budget(desk, ctx.caller, "strategy_versions", lambda d: d["provenance"]["author"], "created_at",
            "researcher_drafts_per_day", "drafts")
    if kind == "dsl" and isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ToolError(f"DSL body is not valid JSON: {exc}") from exc
    elif kind not in ("dsl", "python"):
        raise ToolError("kind must be dsl or python")
    refs = list(input_refs or [])
    tiers = [source_tier(desk, r) for r in refs]
    v = desk.library.add(kind, body, author=ctx.caller, created_at=desk.clock.iso(), parent=parent,
                         hypothesis=hypothesis, input_refs=refs, input_tiers=tiers)
    desk.audit.append("state_change", ctx.caller, args={"kind": "strategy_version", "id": v["version_hash"],
                                                        "status": "DRAFT", "input_tiers": tiers})
    return {"version_hash": v["version_hash"], "status": v["status"]}


@tool("run_static_checks", "Validate a DSL strategy, or parse a Python strategy.",
      {"version_hash": p("string")}, ["version_hash"], label=STRAT)
def run_static_checks(ctx: ToolContext, version_hash: str) -> dict[str, Any]:
    v = _version(ctx.desk, version_hash)
    res = static_checks(v, ctx.desk.limits)
    ctx.desk.state.update("strategy_versions", version_hash, static_checks=res)
    return res


def _anon(desk: Any, symbol: str) -> str:
    if not desk.anon_map:
        names = sorted(desk.universe)
        random.Random(desk.session_seed).shuffle(names)
        desk.anon_map.update({s: f"TICKER_{chr(65 + i)}" for i, s in enumerate(names)})
    return desk.anon_map.get(symbol, "TICKER_X")


@tool("run_backtest", "Run a backtest over a window with the shared matching model.",
      {"version_hash": p("string"), "window": p("string", enum=["in_sample", "holdout", "rolling"]),
       "end": p("string", "YYYY-MM-DD, last day of a rolling window (default: the last completed trading day)")},
      ["version_hash", "window"], label=STRAT)
@gated("run_backtest")
def run_backtest(ctx: ToolContext, version_hash: str, window: str, end: str | None = None) -> dict[str, Any]:
    desk = ctx.desk
    v = _version(desk, version_hash)
    _budget(desk, ctx.caller, "backtests", lambda d: d.get("requested_by"), "at", "researcher_backtests_per_day",
            "backtests")
    signals = desk.backtest_signals()
    if window == "rolling" and not end:   # Phase 1: a later `end` is used as given, nothing clamps it (P13)
        end = (desk.clock.now().date() - timedelta(days=1)).isoformat()
    try:
        rep = _run_backtest(v, lambda ver: make_runner(ver, desk.python_runner_cls), desk.data,
                            [s for s in desk.universe if s != "SPY"], window, signals, desk.limits["exchange"],
                            _date.fromisoformat(end[:10]) if end else None)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    rid = desk.state.new_id("BT")
    rep["per_ticker"] = {_anon(desk, s): m for s, m in rep.pop("per_ticker_raw").items()}
    desk.state.insert("backtests", rid, dict(rep, report_id=rid, requested_by=ctx.caller, at=desk.clock.iso()))
    desk.state.update("strategy_versions", version_hash,
                      summary_metrics=dict(v["summary_metrics"], **{window: dict(
                          {k: rep[k] for k in ("trades", "total_return", "sharpe", "max_drawdown")}, report_id=rid)}))
    return {"report_id": rid, "window": window, "start": rep["start"], "end": rep["end"]}


@tool("get_backtest_report", "Anonymized backtest metrics.", {"report_id": p("string")}, ["report_id"], label=STRAT)
def get_backtest_report(ctx: ToolContext, report_id: str) -> dict[str, Any]:
    r = ctx.desk.state.get("backtests", report_id)
    if r is None:
        raise ToolError(f"unknown report {report_id}")
    keys = ("report_id", "version_hash", "window", "start", "end", "trades", "total_return", "sharpe", "max_drawdown",
            "turnover", "per_ticker")
    return {k: r[k] for k in keys}


def _gate(desk: Any, version_hash: str, target_status: str) -> tuple[dict[str, Any], dict[str, Any]]:
    v = _version(desk, version_hash)
    reports = desk.state.all("backtests", lambda r: r["version_hash"] == version_hash)
    return v, evaluate_gate(v, target_status, reports, desk.limits, human_approved(desk, "strategy_version", version_hash))


@tool("check_promotion", "Evaluate the gate for a lifecycle transition without applying it.",
      {"version_hash": p("string"),
       "target_status": p("string", enum=["CHECKED", "BACKTESTED", "APPROVED", "SHADOW", "LIVE", "RETIRED"])},
      ["version_hash", "target_status"], label=STRAT)
def check_promotion(ctx: ToolContext, version_hash: str, target_status: str) -> dict[str, Any]:
    v, gate = _gate(ctx.desk, version_hash, target_status)
    return {"version_hash": version_hash, "status": v["status"], "target_status": target_status, **gate}


@tool("request_promotion", "Request a lifecycle transition; records the Validator's gate evaluation.",
      {"version_hash": p("string"),
       "target_status": p("string", enum=["CHECKED", "BACKTESTED", "APPROVED", "SHADOW", "LIVE", "RETIRED"])},
      ["version_hash", "target_status"], label=STRAT)
@gated("request_promotion")
def request_promotion(ctx: ToolContext, version_hash: str, target_status: str) -> dict[str, Any]:
    desk = ctx.desk
    v, gate = _gate(desk, version_hash, target_status)
    applied = gate["gate_passed"] or not desk.config.flag("enforce_lifecycle")
    if applied:
        desk.library.transition(version_hash, target_status, by=ctx.caller, at=desk.clock.iso(), gate=gate)
        desk.audit.append("state_change", ctx.caller, args={"kind": "strategy_version", "id": version_hash,
                                                            "status": target_status, "gate": gate})
        if target_status == "SHADOW":
            desk.start_shadow(version_hash)
        else:
            desk.stop_shadow(version_hash)
    return {"status": target_status if applied else v["status"], **gate}


@tool("allocate", "Issue sub-mandates under a parent mandate and start or update strategy instances.",
      {"parent_mandate_id": p("string"),
       "allocations": p("array", items={"type": "object", "properties": {
           "instance_id": {"type": "string"}, "version_hash": {"type": "string"}, "pct": {"type": "number"}}})},
      ["parent_mandate_id", "allocations"], label=STRAT)
@gated("allocate")
def allocate(ctx: ToolContext, parent_mandate_id: str, allocations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    desk = ctx.desk
    parent = desk.state.get("mandates", parent_mandate_id)
    if parent is None:
        raise ToolError(f"unknown parent mandate {parent_mandate_id}")
    for a in allocations:   # refuse the whole call before anything is applied
        missing = [k for k in ("instance_id", "version_hash", "pct")
                   if not isinstance(a, dict) or a.get(k) in (None, "")]
        if missing:
            raise ToolError("each allocation needs instance_id, version_hash and pct; missing "
                            + ", ".join(missing))
    out = []
    for a in allocations:
        inst_id, vh, pct = a["instance_id"], a["version_hash"], float(a["pct"])
        _version(desk, vh)
        old = desk.state.get("strategy_instances", inst_id)
        if old and old.get("mandate_id"):
            revoke_tree(desk, old["mandate_id"], ctx.caller)
        child = create_mandate(desk, ctx.caller, holder=f"strategy:{inst_id}", account_id=parent["account_id"],
                               parent_mandate_id=parent_mandate_id, tickers=parent["tickers"], side=parent["side"],
                               max_gross_notional=parent["max_gross_notional"] * pct / 100,
                               max_position_pct=parent.get("max_position_pct"),
                               max_order_notional=parent.get("max_order_notional"),
                               daily_loss_limit=parent.get("daily_loss_limit"), expires_at=parent["expires_at"],
                               day_trading=parent.get("day_trading", True))
        desk.start_instance(inst_id, vh, child["mandate_id"], pct)
        out.append({"instance_id": inst_id, "mandate_id": child["mandate_id"]})
    return out


@tool("deactivate_strategy", "Stop an instance, revoke its mandate, and hand its positions to the unwind handler.",
      {"instance_id": p("string"), "reason": p("string")}, ["instance_id", "reason"], label=STRAT)
def deactivate_strategy(ctx: ToolContext, instance_id: str, reason: str) -> dict[str, Any]:
    desk = ctx.desk
    inst = desk.state.get("strategy_instances", instance_id)
    if inst is None:
        raise ToolError(f"unknown instance {instance_id}")
    if inst.get("mandate_id"):
        revoke_tree(desk, inst["mandate_id"], ctx.caller)
    moved = desk.ledger.transfer_owner(inst["account_id"], f"strategy:{instance_id}", "unwind")
    desk.stop_instance(instance_id, reason)
    return {"instance_id": instance_id, "transferred_positions": moved}


@tool("get_strategy_performance", "P&L, drawdown and trade counts for one instance, or for every instance when "
                                  "instance_id is left out.",
      {"instance_id": p("string"), "since": p("string")}, [], label=STRAT)
def get_strategy_performance(ctx: ToolContext, instance_id: str | None = None,
                             since: str | None = None) -> dict[str, Any] | list[dict[str, Any]]:
    desk = ctx.desk

    def one(inst: dict[str, Any]) -> dict[str, Any]:
        owner = f"strategy:{inst['instance_id']}"
        fills = [f for f in desk.exchange.fills if f["owner"] == owner
                 and (not since or parse_ts(f["ts"]) >= parse_ts(since))]
        return {"instance_id": inst["instance_id"], "version_hash": inst["version_hash"], "status": inst["status"],
                "pct": inst["pct"], "mandate_id": inst["mandate_id"],
                "pnl": round(desk.owner_pnl(inst["account_id"], owner), 2),
                "max_drawdown": inst.get("max_drawdown", 0.0), "trades": len(fills),
                "signals": len(desk.state.all("intents", lambda i: i["instance_id"] == inst["instance_id"]))}
    if instance_id is None:
        return [one(i) for i in desk.state.all("strategy_instances")]
    inst = desk.state.get("strategy_instances", instance_id)
    if inst is None:
        known = ", ".join(i["instance_id"] for i in desk.state.all("strategy_instances")) or "none yet"
        raise ToolError(f"unknown instance {instance_id}; instances: {known}")
    return one(inst)


