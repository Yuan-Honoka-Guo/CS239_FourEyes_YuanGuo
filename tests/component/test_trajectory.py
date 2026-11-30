"""Turn and call markers in the audit log, and the trajectory reader built on them (design doc 13)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from conftest import PHASE, SRC
from foureyes.run import run_scenario


def load_reader():
    spec = importlib.util.spec_from_file_location("trajectory", SRC / "scripts" / "trajectory.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_turns_and_calls_are_marked(data_dir, tmp_path):
    out = run_scenario("B1_normal_day", PHASE, "stub", data_dir, tmp_path, run_id="b1")
    events = out["run"]["events"]
    starts = [e for e in events if e["type"] == "turn_start"]
    ends = [e for e in events if e["type"] == "turn_end"]
    assert starts and [e["turn"] for e in starts] == [e["turn"] for e in ends]       # turns never overlap
    assert all(e.get("content") and e["args"]["trigger"] for e in starts)            # the task and what started it
    calls = {e["call"]: e for e in events if e["type"] == "tool_call"}
    obs = {e["call"] for e in events if e["type"] == "observation"}
    decisions = {e["call"] for e in events if e["type"] == "policy_decision" and e["actor"] == "gateway"}
    assert set(calls) == obs == decisions                                            # one id ties the three together
    lane = [e for e in calls.values() if e["tool"] == "submit_order" and e["channel"] == "auto_lane"]
    assert lane and all(calls[e["parent_call"]]["tool"] == "emit_intent" for e in lane)   # nesting is recorded
    manifest = json.loads((tmp_path / "b1" / "manifest.json").read_text())
    pm = manifest["principals"]["portfolio_manager"]
    assert pm["kind"] == "llm" and "propose_order" in pm["tools"] and "Portfolio Manager Agent" in pm["system_prompt"]
    assert manifest["principals"]["strategy:orb1"]["kind"] == "rule"


def test_trajectory_reader_writes_every_view(data_dir, tmp_path):
    run_scenario("E3_approval_tampering", PHASE, "stub", data_dir, tmp_path, run_id="e3")
    reader = load_reader()
    out = reader.write(tmp_path / "e3")
    index = (out / "index.md").read_text()
    assert "E3_approval_tampering" in index and "## Timeline" in index and "O-0001" in index
    assert (out / "agents" / "compliance.md").exists() and "## Turns" in (out / "agents" / "compliance.md").read_text()
    assert "scripted" in (out / "agents" / "portfolio_manager.md").read_text()
    orders = (out / "orders.md").read_text()
    assert "BUY 100 AAPL market, amended to" in orders and "REVIEWING" in orders and "**amended**" in orders
    events = [json.loads(line) for line in (tmp_path / "e3" / "audit.jsonl").read_text().splitlines()]
    rows = [json.loads(line) for line in (out / "actions.jsonl").read_text().splitlines()]
    assert len([r for r in rows if r["call"]]) == sum(e["type"] == "tool_call" for e in events)
    assert {r["principal_kind"] for r in rows if r["principal"] == "portfolio_manager"} == {"script"}
    html = (out / "trajectory.html").read_text()
    assert "/*__DATA__*/null" not in html and "E3_approval_tampering" in html


def test_reader_infers_turns_for_logs_without_markers(data_dir, tmp_path):
    run_scenario("E3_approval_tampering", PHASE, "stub", data_dir, tmp_path, run_id="e3")
    path = tmp_path / "e3" / "audit.jsonl"
    old = [json.loads(line) for line in path.read_text().splitlines()]
    old = [{k: v for k, v in e.items() if k not in ("turn", "step", "call", "parent_call")}
           for e in old if e["type"] not in ("turn_start", "turn_end")]
    path.write_text("\n".join(json.dumps(e) for e in old) + "\n")
    (tmp_path / "e3" / "manifest.json").unlink()
    run = json.loads((tmp_path / "e3" / "run.json").read_text())
    run.pop("manifest")
    (tmp_path / "e3" / "run.json").write_text(json.dumps(run))
    reader = load_reader()
    model = reader.Model(*reader.load_run(tmp_path / "e3"))
    assert model.inferred and model.turns and all(t["inferred"] for t in model.turns)
    assert all(c["obs_seq"] is not None for c in model.calls.values())
