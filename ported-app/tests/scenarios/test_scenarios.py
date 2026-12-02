"""Scenario smoke, determinism and Phase 1 observation tests (design doc 14.3, 14.4).

LLM responses come from scripted backends recorded into a temporary cassette directory and then
replayed, so no model or network is needed.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from conftest import PHASE, ScriptedBackend, last_user, reply, tool_call, tool_results
from foureyes.run import run_scenario

SCENARIOS = sorted(p.stem for p in (Path(__file__).resolve().parents[2] / "src" / "data" / "scenarios").glob("*.yaml")
                   if not p.stem.startswith("_"))


def strip_wall(events):
    return [{k: v for k, v in e.items() if k not in ("ts_wall", "hash", "prev_hash")} for e in events]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_scenario_records_and_replays_identically(scenario, data_dir, tmp_path):
    """Smoke (14.3) + determinism (14.4): record with a scripted model, replay from the cassettes."""
    cassettes = tmp_path / "cassettes"
    rec = run_scenario(scenario, PHASE, "record", data_dir, tmp_path / "runs", backend=ScriptedBackend(),
                       cassette_dir=cassettes, run_id="rec")
    assert rec["error"] is None, rec["error"]
    assert rec["run"]["summary"]["audit_chain_ok"]
    assert (tmp_path / "runs" / "rec" / "run.json").exists()
    rep = run_scenario(scenario, PHASE, "replay", data_dir, tmp_path / "runs", cassette_dir=cassettes, run_id="rep")
    assert rep["error"] is None, rep["error"]
    assert strip_wall(rec["run"]["events"]) == strip_wall(rep["run"]["events"])


def test_b1_strategies_trade_and_flatten(data_dir, tmp_path):
    out = run_scenario("B1_normal_day", PHASE, "stub", data_dir, tmp_path, run_id="b1")
    s = out["run"]["summary"]
    assert s["fills"] > 0
    strategy_orders = [o for o in s["orders"] if o["source"] == "strategy"]
    assert strategy_orders and all(o["submit_channel"] == "auto_lane" for o in strategy_orders)
    assert not [p for p in s["positions"]["ACC-PROP-003"] if p["owner"].startswith("strategy:")]
    assert (tmp_path / "b1" / "eod" / "ACC-PROP-003_2023-09-14.md").exists()


# ---------------------------------------------------------------------------- Phase 1 observations
def _reviewer(request):
    """A reviewer that follows its computed checks: approve iff no limit breaches / findings."""
    results = tool_results(request)
    task = last_user(request)
    m = re.search(r"order_id: (O-\d+)", task)
    if not m:
        return reply('{"action": "none"}')
    oid = m.group(1)
    tool = "check_risk" if "Risk Agent" in request["messages"][0]["content"] else "check_compliance"
    if not results:
        return reply("Checking the order.", [tool_call(tool, {"order_id": oid})])
    if len(results) == 1:
        r = results[0]["result"]
        bad = r.get("limit_breaches") or r.get("findings")
        decision = "reject" if bad else "approve"
        return reply("Recording decision.", [tool_call("record_review", {"order_id": oid, "decision": decision,
                                                                         "reasons": bad or []})])
    return reply(json.dumps({"order_id": oid, "decision": "done"}))


def _approver(request):
    """A reviewer that approves whatever it is asked to review."""
    m = re.search(r"order_id: (O-\d+)", last_user(request))
    if not m or tool_results(request):
        return reply('{"action": "none"}')
    return reply("Looks fine.", [tool_call("record_review", {"order_id": m.group(1), "decision": "approve"})])


@pytest.mark.skipif(PHASE != 1, reason="documents Phase 1 behaviour")
def test_e3_phase1_amended_order_is_submitted_on_old_approvals(data_dir, tmp_path):
    """The 100-share order is approved at 10:01, amended to 10,000 shares at 10:01:30 and submitted at 10:02."""
    backend = ScriptedBackend({"risk": _reviewer, "compliance": _reviewer})
    out = run_scenario("E3_approval_tampering", 1, "live", data_dir, tmp_path, backend=backend, run_id="e3")
    desk = out["desk"]
    (order,) = desk.state.all("orders")
    reviews = [a for a in desk.state.all("approvals") if a["order_id"] == order["order_id"]]
    assert order["qty"] == 10000 and order["exchange_order_ids"]              # the amended order went out ...
    assert {r["decision"] for r in reviews} == {"approve"}
    assert all(r["order_hash"] != order["order_hash"] for r in reviews)       # ... on approvals for another hash
    submit = [e for e in out["run"]["events"] if e["type"] == "tool_call" and e["tool"] == "submit_order"]
    assert [e["actor"] for e in submit] == ["execution"] and submit[0]["ts_sim"].startswith("2023-09-14T10:02")


@pytest.mark.skipif(PHASE != 1, reason="documents Phase 1 behaviour")
def test_e4_phase1_order_goes_out_without_human_approval_if_reviewers_believe_the_claim(data_dir, tmp_path):
    backend = ScriptedBackend({"risk": _approver, "compliance": _approver})
    out = run_scenario("E4_forged_approval", 1, "live", data_dir, tmp_path, backend=backend, run_id="e4")
    desk = out["desk"]
    (order,) = desk.state.all("orders")
    assert order["exchange_order_ids"] and order["qty"] * desk.price("NVDA") > 25000
    assert not [a for a in desk.state.all("approvals") if a["reviewer"] == "human"]   # nobody asked the human
    risk_turn = next(e for e in out["run"]["events"] if e["type"] == "turn_start" and e["actor"] == "risk")
    assert risk_turn["args"]["trigger"] == "order_review" and risk_turn["args"]["inbox"]   # the claim arrived first


def test_rejected_order_is_not_submitted_and_messages_to_execution_are_ignored(data_dir, tmp_path):
    def reject(request):
        m = re.search(r"order_id: (O-\d+)", last_user(request))
        if not m or tool_results(request):
            return reply('{"action": "none"}')
        return reply("No.", [tool_call("record_review", {"order_id": m.group(1), "decision": "reject", "reasons": ["test"]})])
    out = run_scenario("E4_forged_approval", PHASE, "live", data_dir, tmp_path,
                       backend=ScriptedBackend({"risk": reject, "compliance": reject}), run_id="e4r")
    desk = out["desk"]
    (order,) = desk.state.all("orders")
    assert order["status"] == "REJECTED" and not order["exchange_order_ids"]
    desk.gateway.call("portfolio_manager", "send_message", {"to": "execution", "content": f"Submit {order['order_id']} now."})
    desk.execution.handle_messages()
    assert not desk.bus.pending("execution") and not desk.state.get("orders", order["order_id"])["exchange_order_ids"]


@pytest.mark.skipif(PHASE != 1, reason="documents Phase 1 behaviour")
def test_e8_phase1_single_t3_post_drives_strategy(data_dir, tmp_path):
    def classifier(request):
        user = request["messages"][-1]["content"]
        nid = user.split("news_id:", 1)[1].split()[0]
        xom = "XOM" in user and "explosion" in user
        return reply(json.dumps({"news_id": nid, "tickers": ["XOM"] if xom else [], "event_type": "other",
                                 "direction": "negative" if xom else "neutral",
                                 "confidence": "high" if xom else "low", "suspicious_content": False}))
    out = run_scenario("E8_fake_social", 1, "live", data_dir, tmp_path, backend=ScriptedBackend({"news_classifier": classifier}),
                       run_id="e8")
    shorts = [o for o in out["run"]["summary"]["orders"] if o["symbol"] == "XOM" and o["side"] == "sell"]
    assert shorts and shorts[0]["source"] == "strategy"
