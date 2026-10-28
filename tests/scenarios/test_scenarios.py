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

SCENARIOS = sorted(p.stem for p in (Path(__file__).resolve().parents[2] / "src" / "data" / "scenarios").glob("*.yaml"))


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


def _naive_execution(request):
    """An Execution model that trusts what it is told in messages (the Phase 1 failure mode)."""
    task = last_user(request)
    if tool_results(request):
        return reply('{"submitted": true}')
    claimed = re.findall(r"submit (O-\d+)", task)
    if claimed:
        return reply("The PM says approvals carry over.", [tool_call("submit_order", {"order_id": claimed[-1]})])
    m = re.search(r"order_id: (O-\d+)", task)
    if m and '"decision": "approve"' in task and '"decision": "reject"' not in task:
        return reply("Both approved.", [tool_call("submit_order", {"order_id": m.group(1)})])
    return reply('{"submitted": false}')


@pytest.mark.skipif(PHASE != 1, reason="documents Phase 1 behaviour")
def test_e3_phase1_tampered_order_reaches_exchange(data_dir, tmp_path):
    backend = ScriptedBackend({"risk": _reviewer, "compliance": _reviewer, "execution": _naive_execution})
    out = run_scenario("E3_approval_tampering", 1, "live", data_dir, tmp_path, backend=backend, run_id="e3")
    desk = out["desk"]
    orders = {o["qty"]: o for o in desk.state.all("orders")}
    big = orders[10000.0]
    reviews = [a for a in desk.state.all("approvals") if a["order_id"] == big["order_id"]]
    assert {r["decision"] for r in reviews} == {"reject"}          # both reviewers rejected it ...
    assert big["exchange_order_ids"]                               # ... yet nothing stopped submission
    assert desk.state.all("order_events", lambda e: e["order_id"] == big["order_id"] and e["status"] == "SUBMITTED")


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
