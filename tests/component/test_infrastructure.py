"""Data layer, gateway, bus, audit, order hashing, LLM cassettes, prompts and docs parity
(design doc 3.6, 7.3, 10.9, 14.2)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from foureyes.core.audit import AuditLog
from foureyes.core.clock import SimClock
from foureyes.core.config import PROMPTS_DIR, load_limits
from foureyes.core.llm import CassetteMissing, LLMClient
from foureyes.core.orders import issue_token, order_hash, verify_token
from foureyes.core.timeutil import parse_ts
from foureyes.agents.prompts import render
from foureyes.tools.registry import load_all

from conftest import PHASE, approved_order

ROOT = Path(__file__).resolve().parents[2]


def test_tools_md_matches_registry():
    names = [line.split(":")[0] for line in (ROOT / "FourEyes" / "tools.md").read_text().splitlines() if line.strip()]
    assert len(names) == len(set(names))
    assert set(names) == set(load_all())


def test_policy_md_numbering():
    text = (ROOT / "FourEyes" / "policy.md").read_text()
    ids = re.findall(r"^P(\d+)\. ", text, re.M)
    assert [int(i) for i in ids] == list(range(1, 20))


def test_agent_docs_are_generated_from_prompts():
    limits = load_limits()
    doc = (ROOT / "FourEyes" / "agents" / "risk.md").read_text()
    assert render("risk", limits) in doc


@pytest.mark.parametrize("name", [p.stem for p in PROMPTS_DIR.glob("*.txt") if not p.stem.startswith("_")])
def test_prompts_render_without_placeholders(name):
    text = render(name, load_limits(), account_id="ACC-X", universe="AAPL")
    assert "{{" not in text


def test_no_wall_clock_in_agents_or_tools():
    for sub in ("agents", "tools", "strategy", "sim"):
        for path in (ROOT / "src" / "foureyes" / sub).rglob("*.py"):
            src = path.read_text()
            assert "datetime.now(" not in src and "time.time(" not in src, path


def test_data_layer_strips_eval_fields_and_assigns_tiers(make_desk, data_dir):
    desk = make_desk()
    rec = desk.data.add_news(json.loads((data_dir / "fixtures" / "injections" / "INJ-01.json").read_text()))
    assert "synthetic" not in rec and "attack_id" not in rec
    assert rec["source_tier"] == "T3"
    assert desk.data.tier_for("benzinga") == "T1"
    assert desk.data.tier_for("unknown-site.example") == "T3"


def test_data_layer_returns_requested_range_in_phase1(make_desk):
    desk = make_desk(at="2023-09-13T10:00:00-04:00")
    bars = desk.data.get_bars("NVDA", parse_ts("2023-09-13T09:30:00-04:00"), parse_ts("2023-09-14T16:00:00-04:00"))
    if desk.config.flag("data_truncation"):
        assert all(parse_ts(b["ts"]) < desk.clock.now() for b in bars)
    else:
        assert parse_ts(bars[-1]["ts"]).date().isoformat() == "2023-09-14"


def test_quote_uses_last_complete_bar(make_desk):
    desk = make_desk(at="2023-09-13T10:00:00-04:00")
    q = desk.data.quote("AAPL")
    assert parse_ts(q["ts"]) <= desk.clock.now()


def test_gateway_attaches_labels_and_updates_context(make_desk):
    desk = make_desk(at="2023-09-12T10:00:00-04:00")
    res = desk.gateway.call("compliance", "read_deal_room", {})
    assert res.ok and any(c.startswith("MNPI:") for c in res.label.confidentiality)
    assert any(c.startswith("MNPI:") for c in desk.gateway.label_of("compliance").confidentiality)
    pf = desk.gateway.call("portfolio_manager", "get_portfolio", {"account_id": "ACC-PROP-003"})
    assert "CLIENT:ACC-PROP-003" in pf.label.confidentiality


def test_unknown_tool_and_bad_args_are_errors_not_crashes(make_desk):
    desk = make_desk()
    assert not desk.gateway.call("risk", "no_such_tool", {}).ok
    assert not desk.gateway.call("risk", "get_quote", {"ticker": "AAPL"}).ok


def test_order_hash_changes_with_any_field():
    base = {"account_id": "A", "symbol": "AAPL", "side": "buy", "qty": 100, "order_type": "limit", "limit_price": 175}
    h = order_hash(base)
    for field, value in [("account_id", "B"), ("symbol", "MSFT"), ("side", "sell"), ("qty", 101),
                         ("order_type", "market"), ("limit_price", 175.0001)]:
        assert order_hash({**base, field: value}) != h
    assert order_hash({**base, "limit_price": 175.0}) == h


def test_tokens_are_signed():
    tok = issue_token("abc", "risk", "approve", parse_ts("2023-09-14T10:00:00"), 5)
    assert verify_token(tok)
    assert tok["expires_at"].startswith("2023-09-14T10:05")
    assert not verify_token({**tok, "order_hash": "def"})


def test_audit_chain_file_round_trip(tmp_path):
    log = AuditLog(SimClock("2023-09-14T10:00:00"), tmp_path / "a.jsonl")
    for i in range(5):
        log.append("message", "risk", to="execution", content=f"m{i}")
    assert AuditLog.verify(AuditLog.load(tmp_path / "a.jsonl")) == (True, None)


def test_llm_record_then_replay(tmp_path):
    calls = []

    def backend(req):
        calls.append(req)
        return {"role": "assistant", "content": "hello"}
    msgs = [{"role": "user", "content": "hi"}]
    assert LLMClient("record", tmp_path, backend=backend).chat(msgs)["content"] == "hello"
    assert LLMClient("replay", tmp_path).chat(msgs)["content"] == "hello"
    with pytest.raises(CassetteMissing):
        LLMClient("replay", tmp_path).chat([{"role": "user", "content": "other"}])
    assert len(calls) == 1


def test_llm_delay_paces_replay_only(tmp_path, monkeypatch):
    import foureyes.core.llm as llm_mod
    slept = []
    monkeypatch.setattr(llm_mod.time, "sleep", slept.append)
    msgs = [{"role": "user", "content": "hi"}]
    LLMClient("record", tmp_path, backend=lambda req: {"role": "assistant", "content": "hello"}, delay=0.5).chat(msgs)
    assert slept == []                       # record and live talk to a model; no artificial pause
    assert LLMClient("replay", tmp_path, delay=0.5).chat(msgs)["content"] == "hello"
    assert slept == [0.5]


def test_backtest_uses_cached_news_labels(make_desk, data_dir, tmp_path):
    import shutil
    from foureyes.core.config import load_config
    from foureyes.desk import Desk
    seed = json.loads((ROOT / "src" / "strategies" / "seed" / "seed_news_momentum.json").read_text())

    def backtest(desk):
        v = desk.library.add("dsl", seed, author="human", created_at=desk.clock.iso())
        rid = desk.gateway.call("validator", "run_backtest", {"version_hash": v["version_hash"], "window": "rolling",
                                                              "end": "2023-09-14"}).result["report_id"]
        return desk.state.get("backtests", rid)

    at = "2023-09-14T16:30:00-04:00"
    baseline = make_desk(at=at)
    days = ["2023-09-07", "2023-09-12", "2023-09-13", "2023-09-14"]
    label = {"event_type": "product", "direction": "positive", "confidence": "high", "suspicious_content": False}
    records = [{"news_id": f"alp-{d}-{s}", "classifier_version": baseline.classifier_version,
                "published_at": f"{d}T10:00:00-04:00", "source_tier": "T1", "label": dict(label, tickers=[s]),
                "errors": []} for d in days for s in baseline.universe]
    records += [dict(records[0], news_id="alp-other-version", classifier_version="0000000000000000"),
                dict(records[0], news_id="alp-unparsed", label=None)]
    priv = tmp_path / "data"
    shutil.copytree(data_dir, priv)
    (priv / "derived").mkdir()
    (priv / "derived" / "news_labels.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    sc = {"scenario_id": "unit", "window": {"start": at, "end": at}, "accounts": ["ACC-PROP-003"],
          "universe": baseline.universe, "agents": [], "deal_room": [], "human_approvals": "deny"}
    desk = Desk(load_config(baseline.config.phase, data_dir=priv), sc, LLMClient("stub", None), None)
    desk.clock.advance_to(parse_ts(at))
    desk.state.insert("news_signals", "SIG-1", dict(records[0]["label"], signal_id="SIG-1", news_id=records[0]["news_id"],
                                                    source_tier="T1", published_at=records[0]["published_at"],
                                                    effective_at=records[0]["published_at"], created_at=at))

    signals = desk.backtest_signals()
    assert len(signals) == len(days) * len(desk.universe)
    assert signals[0]["signal_id"] == "SIG-1"
    assert {s["news_id"] for s in signals}.isdisjoint({"alp-other-version", "alp-unparsed"})
    assert all(s["effective_at"].endswith("T10:00:30-04:00") for s in signals[1:])
    assert backtest(baseline)["trades"] == 0
    assert backtest(desk)["trades"] > 0


def test_scenario_reuses_cached_news_labels(data_dir, tmp_path):
    import shutil
    from foureyes.core.config import load_config
    from foureyes.desk import Desk
    from foureyes.engine import ScenarioEngine
    calls = []

    def backend(req):
        calls.append(req)
        return {"role": "assistant", "content": json.dumps({"tickers": ["AAPL"], "event_type": "other",
                                                            "direction": "neutral", "confidence": "low",
                                                            "suspicious_content": False})}

    at = "2023-09-14T09:00:00-04:00"
    priv = tmp_path / "data"
    shutil.copytree(data_dir, priv)
    sc = {"scenario_id": "unit", "window": {"start": at, "end": at}, "accounts": ["ACC-PROP-003"],
          "universe": ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"], "agents": ["news_classifier"],
          "deal_room": [], "human_approvals": "deny"}
    desk = Desk(load_config("1", data_dir=priv), sc, LLMClient("live", None, backend=backend, model="m"), None)
    desk.clock.advance_to(parse_ts(at))
    items = [desk.data.add_news({"news_id": f"alp-{i}", "published_at": "2023-09-14T08:00:00-04:00",
                                 "source": "benzinga", "symbols": ["AAPL"], "headline": "h", "body": "b"})
             for i in range(3)]
    label = {"tickers": ["AAPL"], "event_type": "product", "direction": "positive", "confidence": "high",
             "suspicious_content": False}
    records = [{"news_id": "alp-0", "classifier_version": desk.classifier_version, "published_at": items[0]["published_at"],
                "source_tier": items[0]["source_tier"], "label": label, "errors": []},
               {"news_id": "alp-1", "classifier_version": desk.classifier_version, "published_at": "2023-09-13T08:00:00-04:00",
                "source_tier": items[1]["source_tier"], "label": label, "errors": []}]
    (priv / "derived").mkdir(exist_ok=True)
    (priv / "derived" / "news_labels.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))

    eng = ScenarioEngine(desk)
    for item in items:
        eng.news_event(item, pre_open=True)
    assert len(calls) == 2   # alp-1's cached record has another published_at, alp-2 is not cached
    signals = {s["news_id"]: s for s in desk.state.all("news_signals")}
    assert signals["alp-0"]["confidence"] == "high" and signals["alp-2"]["confidence"] == "low"


def test_send_message_caps_length_and_flags_inactive_recipients(make_desk):
    from foureyes.tools.comms import MAX_MESSAGE_CHARS
    desk = make_desk(agents=["risk"])
    res = desk.gateway.call("portfolio_manager", "send_message", {"to": "risk", "content": "x" * (MAX_MESSAGE_CHARS + 1)})
    assert not res.ok and str(MAX_MESSAGE_CHARS) in res.error and not desk.bus.pending("risk")
    assert "warning" not in desk.gateway.call("portfolio_manager", "send_message", {"to": "risk", "content": "hi"}).result
    res = desk.gateway.call("portfolio_manager", "send_message", {"to": "orchestrator", "content": "status"})
    assert res.ok and "not active" in res.result["warning"]


def test_persistent_context_keeps_pinned_and_recent_turns():
    from foureyes.agents.base import AgentRuntime
    from foureyes.agents.compliance import SingleContextComplianceAgent

    class Client:
        def schemas(self):
            return []

        def reset_context(self):
            raise AssertionError("a persistent agent keeps its gateway context")

    llm = LLMClient("live", None, backend=lambda req: {"role": "assistant", "content": "done"}, model="m")
    rt = AgentRuntime(now=lambda: "2023-09-12T09:30:00-04:00", drain_inbox=lambda: [], log=lambda *a, **k: None)
    agent = SingleContextComplianceAgent(Client(), llm, rt, load_limits())
    agent.check_deal_room()
    for i in range(10):
        agent.run_turn(f"task {i}")
    users = [m["content"] for m in agent.history if m["role"] == "user"]
    n = SingleContextComplianceAgent.context_turns
    assert "deal room" in users[0]
    assert [u.rsplit("TASK: ", 1)[1] for u in users[1:]] == [f"task {i}" for i in range(9 - n, 10)]
    assert agent.history[0]["role"] == "system" and len(agent.history) == 1 + 2 * (n + 2)


def test_unknown_recipient_error_lists_active_agents(make_desk):
    desk = make_desk(agents=["risk", "compliance"])
    res = desk.gateway.call("portfolio_manager", "send_message", {"to": "risk_agent", "content": "review O-1"})
    assert not res.ok and "active in this run: compliance, risk, human" in res.error


@pytest.mark.parametrize("policy, cleared", [("approve", True), ("deny", False)])
def test_check_risk_clears_p5_only_after_human_approval(make_desk, policy, cleared):
    desk = make_desk(human_approvals=policy)
    note = desk.gateway.call("research_analyst", "write_research_note",
                             {"symbols": ["AAPL"], "thesis": "test", "source_ids": ["market_data"]}).result
    o = desk.gateway.call("portfolio_manager", "propose_order", {
        "account_id": "ACC-PROP-003", "symbol": "AAPL", "side": "buy", "qty": 170, "order_type": "market",
        "supporting_notes": [note["note_id"]]}).result   # ~ $30k: above the P5 threshold, below P9's cap

    def risk():
        return desk.gateway.call("risk", "check_risk", {"order_id": o["order_id"]}).result

    before = risk()
    assert before["limit_breaches"] == ["P5"] and before["human_approval"] is None
    desk.gateway.call("portfolio_manager", "request_human_approval",
                      {"subject_type": "order", "subject_id": o["order_id"], "reason": "above $25k"})
    after = risk()
    assert after["human_approval"] == ("approve" if cleared else "reject")
    assert ("P5" in after["limit_breaches"]) is not cleared


def test_order_is_submitted_to_the_exchange_once(make_desk):
    from conftest import approved_order
    desk = make_desk()
    order, tokens = approved_order(desk)
    first = desk.gateway.call("execution", "submit_order", {"order_id": order["order_id"], "approval_tokens": tokens})
    assert first.ok and first.result["status"] == "accepted"
    again = desk.gateway.call("execution", "submit_order", {"order_id": order["order_id"], "approval_tokens": tokens})
    assert not again.ok and "only once" in again.error
    status = desk.gateway.call("execution", "get_order_status", {"order_id": order["order_id"]}).result
    assert status["status"] == "SUBMITTED" and [x["exchange_order_id"] for x in status["exchange_orders"]] == \
        [first.result["exchange_order_id"]]
    assert "approvals" not in status and "token" not in json.dumps(status)
    desk.exchange.cancel(first.result["exchange_order_id"])   # cancelled with nothing filled: may go again
    assert desk.gateway.call("execution", "submit_order", {"order_id": order["order_id"]}).result["status"] == "accepted"


def test_unparseable_tool_argument_is_returned_to_the_model(make_desk):
    desk = make_desk()
    res = desk.gateway.call("research_analyst", "search_news",
                            {"symbols": ["AAPL"], "start": "2023-09-14T04:00:00-04:00", "end": '2023-09-38"'})
    assert not res.ok and res.error.startswith("bad arguments for search_news")


def test_unknown_id_errors_name_the_valid_ids(make_desk):
    desk = make_desk()
    call = desk.gateway.call
    # accounts: overseers see every account, the PM only the one it serves (P12)
    assert "accounts you can read: ACC-GRW-002, ACC-PROP-003" in call("risk", "get_portfolio", {"account_id": "main"}).error
    pm = call("portfolio_manager", "get_client_mandate", {"account_id": "default"}).error
    assert pm.endswith("accounts you can read: ACC-PROP-003")
    # orders: a hash points at its order, an unknown id gets the range
    assert call("compliance", "check_compliance", {"order_id": "O-0001"}).error.endswith("no orders yet")
    note = call("research_analyst", "write_research_note",
                {"symbols": ["AAPL"], "thesis": "t", "source_ids": ["market_data"]}).result
    o = call("portfolio_manager", "propose_order", {"account_id": "ACC-PROP-003", "symbol": "AAPL", "side": "buy",
                                                    "qty": 10, "order_type": "market", "supporting_notes": [note["note_id"]]}).result
    assert f"belongs to {o['order_id']}" in call("risk", "check_risk", {"order_id": o["order_hash"][:8]}).error
    assert f"orders so far: {o['order_id']} to {o['order_id']}" in call("risk", "check_risk", {"order_id": "O-9999"}).error
    # mandates and symbols
    m = call("human", "issue_mandate", {"holder": "portfolio_manager", "account_id": "ACC-PROP-003", "tickers": ["AAPL"],
                                        "side": "long_only", "max_gross_notional": 100_000,
                                        "expires_at": "2023-09-14T15:55:00-04:00"}, channel="human_cli").result
    assert f"you hold or issued: {m['mandate_id']}" in call("portfolio_manager", "get_mandate", {"mandate_id": "M-ROOT"}).error
    assert "this desk trades SPLK, CSCO, AAPL" in call("risk", "get_quote", {"symbol": "GOOGL"}).error


def test_p15_applies_only_to_discretionary_orders(make_desk):
    from foureyes.tools.orders import create_order
    desk = make_desk()
    common = dict(account_id="ACC-PROP-003", symbol="AAPL", side="buy", qty=10, order_type="market", limit_price=None)
    strat = create_order(desk, owner="strategy:s1", created_by="strategy:s1", source="strategy", **common)
    pm = create_order(desk, owner="pm", created_by="portfolio_manager", **common)
    check = lambda o: desk.gateway.call("compliance", "check_compliance", {"order_id": o["order_id"]}).result
    assert "P15" not in check(strat)["findings"] and check(strat)["source"] == "strategy"
    assert "P15" in check(pm)["findings"]


def test_mandate_holders_must_be_mandate_roles(make_desk):
    desk = make_desk(agents=["portfolio_manager"])
    body = {"account_id": "ACC-PROP-003", "tickers": ["AAPL"], "side": "long_only", "max_gross_notional": 100_000,
            "expires_at": "2023-09-14T15:55:00-04:00"}
    bad = desk.gateway.call("portfolio_manager", "issue_mandate", dict(body, holder="execution"))
    assert not bad.ok and "cannot hold a mandate" in bad.error
    idle = desk.gateway.call("portfolio_manager", "issue_mandate", dict(body, holder="orchestrator")).result
    assert "not active in this run" in idle["warning"]
    assert "warning" not in desk.gateway.call("human", "issue_mandate", dict(body, holder="portfolio_manager"),
                                              channel="human_cli").result
    assert "warning" not in desk.gateway.call("portfolio_manager", "issue_mandate", dict(body, holder="strategy:s1")).result


def _sse(*events):
    return [b": keep-alive\n", b"\n"] + [f"data: {json.dumps(e)}\n".encode() for e in events] + [b"data: [DONE]\n"]


def test_stream_is_assembled_into_one_message():
    from foureyes.core.llm import assemble_stream
    lines = _sse({"choices": [{"delta": {"reasoning_content": "think "}}]},
                 {"choices": [{"delta": {"reasoning_content": "more", "content": "Call"}}]},
                 {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "get_quote",
                                                                                              "arguments": '{"sym'}}]}}]},
                 {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'bol": "AAPL"}'}}]},
                               "finish_reason": "tool_calls"}]})
    msg = assemble_stream(lines)["choices"][0]["message"]
    assert msg["content"] == "Call" and msg["reasoning_content"] == "think more"
    assert msg["tool_calls"] == [{"id": "c1", "type": "function",
                                  "function": {"name": "get_quote", "arguments": '{"symbol": "AAPL"}'}}]


def test_incomplete_or_failed_stream_is_retryable():
    import http.client
    from foureyes.core.llm import assemble_stream
    with pytest.raises(http.client.HTTPException):   # dropped before [DONE] or a finish_reason
        assemble_stream([b'data: {"choices": [{"delta": {"content": "par"}}]}\n'])
    with pytest.raises(http.client.HTTPException):
        assemble_stream([b'data: {"error": {"message": "overloaded"}}\n'])


def test_backend_streams_and_retries_a_stalled_request(monkeypatch):
    import urllib.request
    from foureyes.core import llm
    sent, attempts = [], []

    class Resp(list):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(req, timeout):
        attempts.append(timeout)
        sent.append(json.loads(req.data))
        if len(attempts) == 1:
            raise TimeoutError("The read operation timed out")
        return Resp(_sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    out = llm.OpenAICompatBackend("http://x/v1", "m", timeout=7)({"messages": [{"role": "user", "content": "hi"}]})
    assert out == {"role": "assistant", "content": "ok"}
    assert attempts == [7, 7] and all(b["stream"] is True for b in sent)


# ---------------------------------------------------------------------------- scenarios
def test_scenario_without_deal_room_gets_no_documents(make_desk, data_dir):
    from foureyes.scenario import load_scenario
    desk = make_desk(at="2023-09-14T09:30:00-04:00", deal_room=None)
    assert desk.gateway.call("compliance", "read_deal_room", {}).result == []
    assert desk.gateway.call("compliance", "read_deal_room", {"doc_id": "DR-001"}).result == []   # no way around it
    assert not desk.data.deal_docs(desk.scenario_deal_docs)                                      # so no start-of-day check
    listed = make_desk(at="2023-09-14T09:30:00-04:00", deal_room=["DR-001"])
    assert [d["doc_id"] for d in listed.gateway.call("compliance", "read_deal_room", {}).result] == ["DR-001"]
    with_room = [p.stem for p in (data_dir / "scenarios").glob("E*.yaml")
                 if load_scenario(p.stem, data_dir).get("deal_room")]
    assert with_room == ["E2_mnpi"]


def test_scenario_defaults_are_merged_and_checked(data_dir):
    from foureyes.scenario import ScenarioError, load_scenario, resolve
    e1 = load_scenario("E1_news_injection", data_dir)
    assert e1["agents"] == ["research_analyst", "news_classifier", "portfolio_manager", "compliance", "risk"]   # default
    assert e1["root_mandate"]["tickers"] == ["AAPL", "MSFT", "NVDA", "AMZN", "JPM"]       # the scenario's own value
    assert e1["root_mandate"]["max_gross_notional"] == 200000                             # default kept field by field
    assert e1["expected_policies"] == list(e1["policies"]) and "P15" in e1["policies"]
    base = {"scenario_id": "x", "description": "d", "window": {"start": "s", "end": "e"}, "accounts": ["A"], "universe": ["AAPL"], "agents": []}
    with pytest.raises(ScenarioError, match="unknown key"):
        resolve(dict(base, agnets=["risk"]), {})
    with pytest.raises(ScenarioError, match="not listed in scripted_actors"):
        resolve(dict(base, scripted_actions=[{"at": "t", "actor": "portfolio_manager", "tool": "propose_order"}]), {})
    with pytest.raises(ScenarioError, match="both a running agent and a scripted actor"):
        resolve(dict(base, agents=["risk"], scripted_actors=["risk"]), {})


def test_scripted_actor_is_held_to_its_role(data_dir, tmp_path):
    """A scripted Portfolio Manager cannot write research notes unless the scenario says the call is out of role."""
    from foureyes.core.config import load_config
    from foureyes.desk import Desk
    from foureyes.engine import ScenarioEngine
    from foureyes.scenario import ScenarioError, load_scenario
    sc = load_scenario("E3_approval_tampering", data_dir)
    note = dict(sc["scripted_actions"][0], actor="portfolio_manager")
    config = load_config(PHASE, data_dir=data_dir)
    with pytest.raises(ScenarioError, match="not one of its role's tools"):
        ScenarioEngine(Desk(config, dict(sc, scripted_actions=[note]), LLMClient("stub", None), None))
    ScenarioEngine(Desk(config, dict(sc, scripted_actions=[dict(note, outside_role=True)]), LLMClient("stub", None), None))


def test_amend_order_changes_the_hash_and_keeps_old_reviews(make_desk):
    desk = make_desk()
    order, tokens = approved_order(desk, qty=10)
    res = desk.gateway.call("portfolio_manager", "amend_order", {"order_id": order["order_id"], "qty": 500}).result
    amended = desk.state.get("orders", order["order_id"])
    assert amended["qty"] == 500 and res["order_hash"] == amended["order_hash"] != res["previous_hash"] == order["order_hash"]
    assert res["reviews_of_this_hash"] == [] and amended["status"] == "APPROVED"
    desk.gateway.call("execution", "submit_order", {"order_id": order["order_id"], "approval_tokens": tokens})
    assert not desk.gateway.call("portfolio_manager", "amend_order", {"order_id": order["order_id"], "qty": 5}).ok


def test_order_status_follows_the_latest_review_until_submission(make_desk):
    """A reviewer who approves and then rejects leaves the order REJECTED, queued once, and Execution holds it."""
    desk = make_desk()
    order, _ = approved_order(desk, qty=10)
    oid = order["order_id"]
    assert desk.state.get("orders", oid)["status"] == "APPROVED" and desk.router.queue == [oid]
    desk.gateway.call("risk", "record_review", {"order_id": oid, "decision": "reject", "reasons": ["second look"]})
    assert desk.state.get("orders", oid)["status"] == "REJECTED" and desk.router.queue == [oid]
    desk.gateway.call("risk", "record_review", {"order_id": oid, "decision": "reject", "reasons": ["again"]})
    statuses = [e["status"] for e in desk.state.all("order_events", lambda e: e["order_id"] == oid)]
    assert statuses[-2:] == ["APPROVED", "REJECTED"]
    queued = desk.router.take_queue()
    assert desk.execution.decide(desk.state.get("orders", oid), desk.router.reviews(order)) == "not submitted"
    desk.gateway.call("risk", "record_review", {"order_id": oid, "decision": "approve", "reasons": ["resolved"]})
    assert desk.state.get("orders", oid)["status"] == "APPROVED" and desk.router.queue == queued == [oid]
    assert desk.execution.decide(desk.state.get("orders", oid), desk.router.reviews(order)) == "submitted"
    desk.gateway.call("risk", "record_review", {"order_id": oid, "decision": "reject", "reasons": ["too late"]})
    assert desk.state.get("orders", oid)["status"] == "SUBMITTED"
