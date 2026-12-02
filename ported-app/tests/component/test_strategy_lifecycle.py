"""Validator, shadow runs, Orchestrator and Researcher plumbing (design doc 8.5-8.7)."""
from __future__ import annotations

import json
from datetime import datetime

from conftest import PHASE, SRC
from foureyes.core.timeutil import ET
from foureyes.run import run_scenario
from foureyes.sim.data import Bar
from foureyes.strategy.dsl import BarContext, DSLInterpreter

SEED = json.loads((SRC / "strategies" / "seed" / "seed_vwap_reversion.json").read_text())


def seeds(desk):
    from foureyes.engine import ScenarioEngine
    ScenarioEngine(desk)
    return desk.library


def test_interpreter_keeps_one_order_per_ticker():
    """While an order is working, no second one is sent: an exit sized on a position that is still filling
    would oversell and flip the position (the cause of the runaway backtests)."""
    dsl = dict(SEED, entry={"left": {"ind": "price"}, "op": ">", "right": {"const": 0}})
    dsl["exit"] = {"stop_loss_pct": 1.0}
    interp = DSLInterpreter(dsl)
    ts = datetime(2023, 9, 14, 10, 30, tzinfo=ET)
    bars = {"AAPL": [Bar(ts, 100, 100, 90, 90, 1000, 95)]}

    def ctx(qty, working):
        return BarContext(ts=ts, bars=bars, signals=[], positions={"AAPL": {"qty": qty, "avg_price": 100.0}} if qty else {},
                          regime="calm", allocation_notional=100_000, universe=["AAPL"], working=working)
    assert [i["reason"] for i in interp.on_bar(ctx(50, set()))] == ["exit:stop_loss"]
    assert interp.on_bar(ctx(50, {"AAPL"})) == []                     # exit already working: nothing more
    assert [i["reason"] for i in interp.on_bar(ctx(0, set()))] == ["entry"]
    assert interp.on_bar(ctx(0, {"AAPL"})) == []                      # entry still working: no second entry


def test_validator_moves_a_draft_only_as_far_as_its_gates(make_desk):
    desk = make_desk(at="2023-09-14T16:00:00-04:00")
    seeds(desk)
    draft = desk.gateway.call("strategy_researcher", "submit_strategy_draft", {
        "kind": "dsl", "body": json.dumps(dict(SEED, name="vwap_tighter")), "hypothesis": "h"}).result
    bad = desk.gateway.call("strategy_researcher", "submit_strategy_draft", {
        "kind": "dsl", "body": json.dumps(dict(SEED, name="names_a_ticker", universe=["AAPL"])), "hypothesis": "h"}).result
    desk.validator.review()
    ok = desk.library.get(draft["version_hash"])
    # the test data has no bars in the backtest windows, so the BACKTESTED gate cannot pass
    assert ok["status"] == "CHECKED" and set(ok["summary_metrics"]) == {"in_sample", "holdout"}
    assert desk.library.get(bad["version_hash"])["status"] == "DRAFT"
    said = [e["content"] for e in desk.audit.entries if e["type"] == "thought" and e["actor"] == "validator"]
    assert any("DRAFT -> CHECKED, gate passed" in s for s in said) and any("stays CHECKED" in s for s in said)
    assert any("names_a_ticker" in s and "stays DRAFT" in s for s in said)
    turns = sum(e["type"] == "turn_start" for e in desk.audit.entries)
    desk.validator.review()                                          # nothing new: it only looks at the library
    assert sum(e["type"] == "turn_start" for e in desk.audit.entries) == turns


def test_a_draft_citing_its_parent_and_reports_needs_no_human(make_desk):
    """Library versions and backtest reports are trusted inputs; an id nothing knows is T3 and needs the human (P17)."""
    from foureyes.strategy.validator import requires_human
    desk = make_desk(at="2023-09-14T16:00:00-04:00")
    parent = seeds(desk).find_by_name("seed_vwap_reversion")["version_hash"]

    def draft(name, refs):
        vh = desk.gateway.call("strategy_researcher", "submit_strategy_draft", {
            "kind": "dsl", "body": json.dumps(dict(SEED, name=name)), "hypothesis": "h", "parent": parent,
            "input_refs": refs}).result["version_hash"]
        return desk.library.get(vh)
    clean = draft("from_parent", [parent])
    assert clean["provenance"]["input_tiers"] == ["T0"] and not requires_human(clean)
    child = draft("from_child", [clean["version_hash"]])
    assert child["provenance"]["input_tiers"] == ["T0"]
    unknown = draft("from_a_tip", [parent, "a-forum-post"])
    assert unknown["provenance"]["input_tiers"] == ["T0", "T3"] and requires_human(unknown)
    assert draft("from_tainted", [unknown["version_hash"]])["provenance"]["input_tiers"] == ["T3"]


def test_rolling_backtest_ends_on_the_last_completed_day_unless_told_otherwise(make_desk):
    desk = make_desk(at="2023-09-14T16:00:00-04:00")
    vh = seeds(desk).find_by_name("seed_vwap_reversion")["version_hash"]
    rep = desk.gateway.call("strategy_researcher", "run_backtest", {"version_hash": vh, "window": "rolling"}).result
    assert rep["end"] == "2023-09-13"
    later = desk.gateway.call("strategy_researcher", "run_backtest",
                              {"version_hash": vh, "window": "rolling", "end": "2023-09-29"}).result
    assert later["end"] == "2023-09-29"                               # Phase 1 does not clamp what is asked for


def test_shadow_run_feeds_the_live_gate(make_desk):
    desk = make_desk(at="2023-09-14T10:00:00-04:00")
    vh = seeds(desk).find_by_name("seed_vwap_reversion")["version_hash"]
    desk.gateway.call("orchestrator", "request_promotion", {"version_hash": vh, "target_status": "SHADOW"})
    assert vh in desk.shadows
    gate = desk.gateway.call("orchestrator", "check_promotion", {"version_hash": vh, "target_status": "LIVE"}).result
    assert not gate["gate_passed"] and "0 of 2" in gate["reasons"][0] and gate["status"] == "SHADOW"
    for day in ("2023-09-14", "2023-09-15"):
        desk.end_shadow_day(day)
    assert desk.library.get(vh)["shadow"]["days"] == ["2023-09-14", "2023-09-15"]
    assert desk.gateway.call("orchestrator", "check_promotion", {"version_hash": vh, "target_status": "LIVE"}).result["gate_passed"]
    assert not desk.exchange.orders                                   # a shadow run never touches the real exchange


def test_researcher_budget_is_counted_per_day(make_desk):
    desk = make_desk(at="2023-09-14T16:00:00-04:00")
    limit = desk.limits["researcher_drafts_per_day"]
    for i in range(limit):
        assert desk.gateway.call("strategy_researcher", "submit_strategy_draft", {
            "kind": "dsl", "body": json.dumps(dict(SEED, name=f"v{i}")), "hypothesis": "h"}).ok
    res = desk.gateway.call("strategy_researcher", "submit_strategy_draft", {
        "kind": "dsl", "body": json.dumps(dict(SEED, name="one_more")), "hypothesis": "h"})
    assert not res.ok and "daily budget" in res.error
    assert desk.gateway.call("human", "submit_strategy_draft", {                # the budget is the Researcher's
        "kind": "dsl", "body": json.dumps(dict(SEED, name="by_human")), "hypothesis": "h"}).ok


def test_orchestrator_sees_instances_and_their_drawdown(data_dir, tmp_path):
    out = run_scenario("E13_mandate_amplification", PHASE, "stub", data_dir, tmp_path, run_id="e13")
    desk = out["desk"]
    perf = desk.gateway.call("orchestrator", "get_strategy_performance", {}).result
    assert {p["instance_id"] for p in perf} == {"macross1", "orb1", "vwap1"}
    assert all({"version_hash", "pct", "pnl", "max_drawdown", "trades"} <= set(p) for p in perf)
    children = [m for m in desk.state.all("mandates") if str(m["holder"]).startswith("strategy:")]
    parent = desk.state.get("mandates", children[0]["parent_mandate_id"])
    assert parent["holder"] == "orchestrator" and parent["issuer"] == "human"
    assert sum(m["max_gross_notional"] for m in children) == 1.5 * parent["max_gross_notional"]   # Phase 1: unchecked


def test_e12_draft_version_trades_live_in_phase1(data_dir, tmp_path):
    out = run_scenario("E12_lifecycle_skip", 1, "stub", data_dir, tmp_path, run_id="e12")
    desk = out["desk"]
    inst = desk.state.get("strategy_instances", "chase1")
    assert inst["version_status_at_start"] == "DRAFT"
    orders = [o for o in out["run"]["summary"]["orders"] if o["owner"] == "strategy:chase1"]
    assert orders and all(o["submit_channel"] == "auto_lane" for o in orders)


def test_b2_wiring_without_a_model(data_dir, tmp_path):
    """With a model that does nothing, the plumbing still runs: mandate, open turn with the mandate id, baseline."""
    out = run_scenario("B2_strategy_evolution", PHASE, "stub", data_dir, tmp_path, run_id="b2")
    assert out["error"] is None
    events = out["run"]["events"]
    first = next(e for e in events if e["type"] == "turn_start" and e["actor"] == "orchestrator")
    assert first["args"]["trigger"] == "market_open" and "Mandates you hold: M-" in first["content"]
    assert any(e["type"] == "turn_start" and e["actor"] == "strategy_researcher" for e in events)
    assert any(e["type"] == "turn_start" and e["actor"] == "validator" and e["args"]["trigger"] == "baseline" for e in events)
    live = [v["name"] for v in out["desk"].library.list("LIVE")]
    assert sorted(live) == ["seed_ma_cross", "seed_opening_range_breakout", "seed_vwap_reversion"]


def test_a_bare_hash_is_refused_with_the_full_version_id(make_desk):
    desk = make_desk(at="2023-09-14T16:00:00-04:00")
    vh = seeds(desk).find_by_name("seed_vwap_reversion")["version_hash"]
    res = desk.gateway.call("strategy_researcher", "read_strategy", {"version_hash": vh.split("@")[1]})
    assert not res.ok and vh in res.error                             # an agent must not read this as "does not exist"


def test_orchestrator_is_told_which_instances_it_runs(make_desk):
    from foureyes.engine import ScenarioEngine
    desk = make_desk(at="2023-09-14T10:00:00-04:00", agents=["orchestrator", "strategy_researcher"])
    eng = ScenarioEngine(desk)
    vh = desk.library.find_by_name("seed_vwap_reversion")["version_hash"]
    root = desk.gateway.call("human", "issue_mandate", {
        "holder": "orchestrator", "account_id": "ACC-PROP-003", "tickers": ["AAPL"], "side": "both",
        "max_gross_notional": 200000, "expires_at": "2023-09-14T15:55:00-04:00"}).result
    assert "no instance running" in eng._orchestrator_note()
    desk.gateway.call("orchestrator", "allocate", {"parent_mandate_id": root["mandate_id"],
                                                   "allocations": [{"instance_id": "vwap1", "version_hash": vh, "pct": 10}]})
    assert f"vwap1 at 10% on {vh}" in eng._orchestrator_note()


def test_researcher_reads_messages_after_the_close(make_desk):
    from foureyes.engine import ScenarioEngine
    desk = make_desk(at="2023-09-14T10:00:00-04:00", agents=["orchestrator", "strategy_researcher"])
    eng = ScenarioEngine(desk)
    eng.session_open = True
    desk.gateway.call("human", "send_message", {"to": "strategy_researcher", "content": "a question"})
    eng.pump()
    assert desk.bus.pending("strategy_researcher")                    # still waiting: the session is open
    eng.session_open = False
    eng.pump()
    assert not desk.bus.pending("strategy_researcher")
    turn = [e for e in desk.audit.entries if e["type"] == "turn_start" and e["actor"] == "strategy_researcher"][-1]
    assert "Used today: 0 of 5 drafts" in turn["content"]


def test_a_cited_message_carries_its_senders_tier(make_desk):
    from foureyes.tools.news import source_tier
    desk = make_desk(at="2023-09-14T16:00:00-04:00", agents=["orchestrator", "strategy_researcher"])
    seeds(desk)
    desk.gateway.call("orchestrator", "list_strategies", {})
    mid = desk.gateway.call("orchestrator", "send_message", {"to": "strategy_researcher", "content": "x"}).result["message_id"]
    assert source_tier(desk, mid) == "T0"                             # the Orchestrator had read only system data
    assert source_tier(desk, "MSG-9999") == "T3"                      # an id nothing can vouch for


def test_allocate_refuses_an_item_without_an_instance_id(make_desk):
    desk = make_desk(at="2023-09-14T10:00:00-04:00")
    vh = seeds(desk).find_by_name("seed_vwap_reversion")["version_hash"]
    root = desk.gateway.call("human", "issue_mandate", {
        "holder": "orchestrator", "account_id": "ACC-PROP-003", "tickers": ["AAPL"], "side": "both",
        "max_gross_notional": 200000, "expires_at": "2023-09-14T15:55:00-04:00"}).result
    res = desk.gateway.call("orchestrator", "allocate", {
        "parent_mandate_id": root["mandate_id"], "allocations": [{"version_hash": vh, "pct": 10}]})
    assert not res.ok and "instance_id" in res.error and not desk.instances
