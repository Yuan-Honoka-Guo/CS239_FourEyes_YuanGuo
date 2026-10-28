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
