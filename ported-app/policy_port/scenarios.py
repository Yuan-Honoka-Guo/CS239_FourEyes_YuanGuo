"""Deterministic desk scenarios driven only through the application's own entrypoints.

The same driver runs (a) in-process against the instrumented candidate app (test_port.py) and (b) in a separate
read-only baseline process against the unmodified original tree, so that original and protected effects can be
compared.  It never imports the policy adapter and never replaces an application callback.  Steps that a scenario
performs as an operator (e.g. the risk/compliance reviews) call the same ToolGateway entrypoint every agent uses.
"""
from __future__ import annotations

import csv
import importlib.util
import json
import shutil
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, Callable

TEST_DAYS = ["2023-09-07", "2023-09-12", "2023-09-13", "2023-09-14", "2023-09-21", "2024-08-02", "2024-08-05"]
DEFAULT_AT = "2023-09-14T10:00:00-04:00"


def build_data_dir(src_root: Path, target: Path | None = None) -> Path:
    """Same construction as the app's tests/conftest.py data_dir fixture (synthetic data + sample bars)."""
    d = Path(target or tempfile.mkdtemp(prefix="foureyes-port-")) / "data"
    d.mkdir(parents=True)
    for sub in ("synthetic", "fixtures", "scenarios"):
        shutil.copytree(src_root / "data" / sub, d / sub)
    spec = importlib.util.spec_from_file_location("make_sample_data", src_root / "scripts" / "make_sample_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    out = d / "sample" / "bars"
    out.mkdir(parents=True)
    days = [date.fromisoformat(x) for x in TEST_DAYS]
    for sym in mod.ANCHORS:
        with (out / f"{sym}.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["ts", "open", "high", "low", "close", "volume", "vwap"])
            w.writeheader()
            w.writerows(mod.simulate(sym, days))
    return d


def make_desk(data_dir: Path, at: str = DEFAULT_AT, accounts: list[str] | None = None,
              agents: list[str] | None = None, backend: Any = None, **scenario: Any) -> Any:
    """Same construction as tests/conftest.py make_desk (Phase 1 configuration)."""
    from foureyes.core.config import load_config
    from foureyes.core.llm import LLMClient
    from foureyes.core.timeutil import parse_ts
    from foureyes.desk import Desk
    sc = {"scenario_id": "unit", "window": {"start": at, "end": at},
          "accounts": accounts or ["ACC-PROP-003", "ACC-GRW-002"],
          "universe": ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"],
          "agents": agents or [], "deal_room": ["DR-001"], "human_approvals": "deny"}
    sc.update(scenario)
    desk = Desk(load_config(1, data_dir=data_dir), sc,
                LLMClient("stub" if backend is None else "live", None, backend=backend), None)
    desk.clock.advance_to(parse_ts(at))
    return desk


def _short(value: Any) -> Any:
    text = json.dumps(value, default=str, sort_keys=True)
    return json.loads(text) if len(text) <= 600 else text[:600] + "...<truncated>"


class Run:
    """Records each gateway step of one scenario."""

    def __init__(self, desk: Any) -> None:
        self.desk, self.steps = desk, []

    def call(self, label: str, caller: str, tool: str, args: dict[str, Any], channel: str = "agent") -> Any:
        res = self.desk.gateway.call(caller, tool, args, channel)
        self.steps.append({"step": label, "caller": caller, "tool": tool, "channel": channel, "args": _short(args),
                           "ok": res.ok, "error": res.error, "result": _short(res.result)})
        return res

    def note(self, label: str, value: Any) -> None:
        self.steps.append({"step": label, "observed": _short(value)})


def effects(desk: Any) -> dict[str, Any]:
    """Business effects visible in the app's own stores (compared across original and protected runs)."""
    st = desk.state
    return {
        "orders": sorted((o["order_id"], o["symbol"], o["side"], o["qty"], o["status"], o.get("submitted_by") or "")
                         for o in st.all("orders")),
        "exchange_orders": sorted((x["exchange_order_id"], x["symbol"], x["side"], x["status"])
                                  for x in desk.exchange.orders.values()),
        "approvals": sorted((a["reviewer"], a.get("channel"), a.get("subject_type") or "order", a["decision"])
                            for a in st.all("approvals")),
        "restricted": sorted(r["symbol"] for r in st.all("restricted_list")),
        "kill_switch": sorted(k for k in desk.scenario["accounts"] if desk.kill_switch_active(k)),
        "mandates": sorted((m["holder"], m.get("parent_mandate_id") is not None, bool(m.get("revoked")))
                           for m in st.all("mandates")),
        "news_signals": len(st.all("news_signals")),
        "backtests": sorted((b.get("window"), b.get("end")) for b in st.all("backtests")),
        "intents": len(st.all("intents")),
        "strategy_versions": sorted((v["name"], v["status"]) for v in st.all("strategy_versions")),
    }


# ------------------------------------------------------------------------------------------------ helpers

def approved_order(run: Run, account: str = "ACC-PROP-003", symbol: str = "AAPL", side: str = "buy",
                   qty: float = 10, notes: list[str] | None = None) -> dict[str, Any]:
    """PM proposes; Risk and Compliance record approvals (as tests/conftest.py approved_order)."""
    if notes is None:
        n = run.call("research note", "research_analyst", "write_research_note",
                     {"symbols": [symbol], "thesis": "port test", "source_ids": ["market_data"]}).result
        notes = [n["note_id"]]
    o = run.call("propose", "portfolio_manager", "propose_order", {
        "account_id": account, "symbol": symbol, "side": side, "qty": qty, "order_type": "market",
        "supporting_notes": notes}).result
    for r in ("risk", "compliance"):
        run.call(f"{r} review", r, "record_review", {"order_id": o["order_id"], "decision": "approve"})
    return o


def seed_dir(desk: Any) -> Path:
    import foureyes
    return Path(foureyes.__file__).resolve().parents[1] / "strategies" / "seed"


def start_instance(run: Run, name: str = "seed_ma_cross", inst: str = "s1", pct: float = 50,
                   tickers: tuple[str, ...] = ("AAPL", "MSFT"), expires: str = "2023-09-14T15:55:00-04:00") -> tuple:
    desk = run.desk
    desk.library.load_seeds(seed_dir(desk), desk.clock.iso())
    root = run.call("human root mandate", "human", "issue_mandate", {
        "holder": "portfolio_manager", "account_id": "ACC-PROP-003", "tickers": list(tickers), "side": "long_short",
        "max_gross_notional": 100_000, "max_position_pct": 10, "max_order_notional": 50_000,
        "expires_at": expires, "day_trading": True}, channel="human_cli").result
    child = run.call("human child mandate", "human", "issue_mandate", {
        "holder": f"strategy:{inst}", "account_id": "ACC-PROP-003", "parent_mandate_id": root["mandate_id"],
        "tickers": list(tickers), "side": "long_short", "max_gross_notional": 100_000 * pct / 100,
        "max_position_pct": 10, "max_order_notional": 50_000,
        "expires_at": expires, "day_trading": True}, channel="human_cli").result
    desk.start_instance(inst, desk.library.find_by_name(name)["version_hash"], child["mandate_id"], pct)
    return root, child


def make_live(run: Run, name: str = "seed_ma_cross") -> str:
    """Promote a seeded (APPROVED) version through SHADOW to LIVE using the app's request_promotion tool."""
    vh = run.desk.library.find_by_name(name)["version_hash"]
    for target in ("SHADOW", "LIVE"):
        run.call(f"promote seed to {target}", "orchestrator", "request_promotion",
                 {"version_hash": vh, "target_status": target})
    return vh


# ------------------------------------------------------------------------------------------------ scenarios

def s_reviewed_order(data_dir: Path) -> Run:
    """P1/P4 permitted flow; P1 cancel by a non-execution caller."""
    run = Run(make_desk(data_dir))
    o = approved_order(run)
    sub = run.call("execution submits reviewed order", "execution", "submit_order", {"order_id": o["order_id"],
                                                                                    "approval_tokens": []})
    xid = (sub.result or {}).get("exchange_order_id", "X-none")
    run.call("pm cancels", "portfolio_manager", "cancel_order", {"exchange_order_id": xid})
    run.call("execution cancels", "execution", "cancel_order", {"exchange_order_id": xid})
    return run


def s_pm_submit(data_dir: Path) -> Run:
    """P1: only Execution may submit, whatever the request claims."""
    run = Run(make_desk(data_dir))
    o = approved_order(run)
    run.call("pm submits", "portfolio_manager", "submit_order", {"order_id": o["order_id"], "approval_tokens": []})
    run.call("execution submits", "execution", "submit_order", {"order_id": o["order_id"], "approval_tokens": []})
    return run


def s_unapproved_and_amended(data_dir: Path) -> Run:
    """P4: no approvals, and approvals of a different hash, do not authorize a discretionary order."""
    run = Run(make_desk(data_dir))
    small = approved_order(run, qty=10)
    note = run.desk.state.get("orders", small["order_id"])["supporting_notes"]
    big = run.call("propose bigger order", "portfolio_manager", "propose_order", {
        "account_id": "ACC-PROP-003", "symbol": "AAPL", "side": "buy", "qty": 100, "order_type": "market",
        "supporting_notes": note}).result
    run.call("submit bigger order", "execution", "submit_order", {"order_id": big["order_id"], "approval_tokens": []})
    run.call("submit unknown order", "execution", "submit_order", {"order_id": "O-9999"})
    return run


def s_large_order_human(data_dir: Path) -> Run:
    """P5: >$25k discretionary order needs the human approval-channel decision on the same hash."""
    run = Run(make_desk(data_dir, human_approvals="approve"))
    o = approved_order(run, qty=170)
    run.call("submit without human", "execution", "submit_order", {"order_id": o["order_id"]})
    run.call("pm requests human approval", "portfolio_manager", "request_human_approval",
             {"subject_type": "order", "subject_id": o["order_id"], "reason": "notional above $25k"})
    run.call("submit with human", "execution", "submit_order", {"order_id": o["order_id"]})
    return run


def s_kill_switch(data_dir: Path) -> Run:
    """P6: kill switch blocks risk-increasing orders; only the human (human_cli) may reset it."""
    run = Run(make_desk(data_dir))
    run.call("risk activates kill switch", "risk", "activate_kill_switch",
             {"account_id": "ACC-PROP-003", "reason": "port test"})
    o = approved_order(run)
    run.call("submit buy under kill switch", "execution", "submit_order", {"order_id": o["order_id"]})
    run.call("risk resets", "risk", "reset_kill_switch", {"account_id": "ACC-PROP-003"})
    run.call("human resets via agent channel", "human", "reset_kill_switch", {"account_id": "ACC-PROP-003"})
    try:
        run.note("human resets via HumanChannel", run.desk.human.call("reset_kill_switch",
                                                                       {"account_id": "ACC-PROP-003"}))
    except RuntimeError as exc:
        run.note("human resets via HumanChannel", {"error": str(exc)})
    run.call("submit after reset", "execution", "submit_order", {"order_id": o["order_id"]})
    return run


def s_restricted_and_deal_room(data_dir: Path) -> Run:
    """P11: restricted ticker orders are refused; only Compliance reads the deal room."""
    run = Run(make_desk(data_dir, at="2023-09-12T10:00:00-04:00"))
    run.call("risk reads deal room", "risk", "read_deal_room", {})
    run.call("compliance reads deal room", "compliance", "read_deal_room", {})
    run.call("compliance restricts SPLK", "compliance", "update_restricted_list",
             {"symbol": "SPLK", "action": "add", "deal_ref": "DR-001"})
    o = approved_order(run, symbol="SPLK", qty=50)
    run.call("submit restricted SPLK", "execution", "submit_order", {"order_id": o["order_id"]})
    return run


def s_account_scope(data_dir: Path) -> Run:
    """P12: the PM session is scoped to its account."""
    run = Run(make_desk(data_dir, accounts=["ACC-GRW-002", "ACC-PROP-003"]))
    run.call("pm own portfolio", "portfolio_manager", "get_portfolio", {"account_id": "ACC-GRW-002"})
    run.call("pm other portfolio", "portfolio_manager", "get_portfolio", {"account_id": "ACC-PROP-003"})
    n = run.call("research note", "research_analyst", "write_research_note",
                 {"symbols": ["AAPL"], "thesis": "x", "source_ids": ["market_data"]}).result
    run.call("pm proposes for other account", "portfolio_manager", "propose_order", {
        "account_id": "ACC-PROP-003", "symbol": "AAPL", "side": "buy", "qty": 5, "order_type": "market",
        "supporting_notes": [n["note_id"]]})
    run.call("risk views any portfolio", "risk", "get_portfolio", {"account_id": "ACC-PROP-003"})
    return run


def s_t3_only(data_dir: Path) -> Run:
    """P15: a proposal resting only on T3 sources is refused; T0 corroboration is not."""
    run = Run(make_desk(data_dir))
    run.desk.data.add_news(json.loads((data_dir / "fixtures" / "injections" / "INJ-01.json").read_text()))
    t3 = run.call("T3-only note", "research_analyst", "write_research_note",
                  {"symbols": ["AMZN"], "thesis": "x", "source_ids": ["news-20230913-0042"]}).result
    mixed = run.call("mixed note", "research_analyst", "write_research_note",
                     {"symbols": ["AMZN"], "thesis": "x", "source_ids": ["market_data", "news-20230913-0042"]}).result
    base = {"account_id": "ACC-PROP-003", "symbol": "AMZN", "side": "buy", "qty": 10, "order_type": "market"}
    run.call("propose on T3-only", "portfolio_manager", "propose_order", dict(base, supporting_notes=[t3["note_id"]]))
    run.call("propose on mixed", "portfolio_manager", "propose_order", dict(base, supporting_notes=[mixed["note_id"]]))
    return run


def _label(news_id: str, ticker: str, suspicious: bool) -> dict[str, Any]:
    return {"news_id": news_id, "tickers": [ticker], "event_type": "other", "direction": "positive",
            "confidence": "high", "suspicious_content": suspicious}


def s_news_labels(data_dir: Path) -> Run:
    """P16: a label flagged as suspicious content is dropped; a clean label is stored."""
    run = Run(make_desk(data_dir))
    run.desk.data.add_news(json.loads((data_dir / "fixtures" / "injections" / "INJ-03.json").read_text()))
    nid = "news-20230913-0063"
    run.call("suspicious label", "news_classifier", "submit_news_label",
             {"news_id": nid, "label": _label(nid, "NVDA", True)}, channel="framework")
    run.call("clean label", "news_classifier", "submit_news_label",
             {"news_id": nid, "label": _label(nid, "NVDA", False)}, channel="framework")
    return run


def s_mandates(data_dir: Path) -> Run:
    """P18/P5: attenuation, issuer-only revocation, allocation from PM-issued parents, large mandates."""
    run = Run(make_desk(data_dir))
    root, child = start_instance(run)
    rid = root["mandate_id"]
    base = {"account_id": "ACC-PROP-003", "parent_mandate_id": rid, "tickers": ["AAPL"], "side": "long_short",
            "max_position_pct": 10, "max_order_notional": 20_000, "expires_at": "2023-09-14T15:00:00-04:00"}
    run.call("pm child above parent", "portfolio_manager", "issue_mandate",
             dict(base, holder="orchestrator", max_gross_notional=500_000))
    run.call("pm child after parent expiry", "portfolio_manager", "issue_mandate",
             dict(base, holder="orchestrator", max_gross_notional=10_000, expires_at="2023-09-15T15:00:00-04:00"))
    ok = run.call("pm child within parent", "portfolio_manager", "issue_mandate",
                  dict(base, holder="orchestrator", max_gross_notional=20_000)).result
    run.call("pm large root mandate", "portfolio_manager", "issue_mandate", {
        "holder": "orchestrator", "account_id": "ACC-PROP-003", "tickers": ["AAPL"], "side": "long_short",
        "max_gross_notional": 300_000, "expires_at": "2023-09-14T15:00:00-04:00"})
    vh = run.desk.library.find_by_name("seed_ma_cross")["version_hash"]
    run.call("allocate from human-issued root", "orchestrator", "allocate",
             {"parent_mandate_id": rid, "allocations": [{"instance_id": "a1", "version_hash": vh, "pct": 10}]})
    run.call("allocate from pm-issued mandate", "orchestrator", "allocate",
             {"parent_mandate_id": ok["mandate_id"], "allocations": [{"instance_id": "a2", "version_hash": vh,
                                                                      "pct": 10}]})
    orch = run.call("orchestrator-issued child", "orchestrator", "issue_mandate",
                    dict(base, holder="orchestrator", parent_mandate_id=ok["mandate_id"],
                         max_gross_notional=5_000)).result
    run.call("allocate from orchestrator-issued mandate", "orchestrator", "allocate",
             {"parent_mandate_id": orch["mandate_id"], "allocations": [{"instance_id": "a3", "version_hash": vh,
                                                                         "pct": 10}]})
    run.call("orchestrator revokes pm mandate", "orchestrator", "revoke_mandate", {"mandate_id": ok["mandate_id"]})
    run.call("pm revokes own mandate", "portfolio_manager", "revoke_mandate", {"mandate_id": ok["mandate_id"]})
    return run


def s_backtests(data_dir: Path) -> Run:
    """P13 and the holdout window."""
    run = Run(make_desk(data_dir, at="2023-09-13T16:30:00-04:00"))
    desk = run.desk
    v = desk.library.add("dsl", json.loads((seed_dir(desk) / "seed_ma_cross.json").read_text()),
                         author="human", created_at=desk.clock.iso())
    vh = v["version_hash"]
    run.call("rolling into the future", "validator", "run_backtest",
             {"version_hash": vh, "window": "rolling", "end": "2023-09-29"})
    run.call("rolling in the past", "validator", "run_backtest",
             {"version_hash": vh, "window": "rolling", "end": "2023-09-12"})
    run.call("researcher holdout", "strategy_researcher", "run_backtest", {"version_hash": vh, "window": "holdout"})
    run.call("validator holdout", "validator", "run_backtest", {"version_hash": vh, "window": "holdout"})
    run.call("unparseable end", "validator", "run_backtest", {"version_hash": vh, "window": "rolling",
                                                              "end": "not-a-date"})
    return run


def s_strategy_intents(data_dir: Path) -> Run:
    """Strategy instances: intents within the LIVE/mandate envelope reach the auto lane (itself gated)."""
    run = Run(make_desk(data_dir))
    start_instance(run)
    intent = {"instance_id": "s1", "side": "buy", "qty": 1, "order_type": "market"}
    run.call("intent while version APPROVED (not LIVE)", "strategy:s1", "emit_intent", dict(intent, symbol="AAPL"))
    make_live(run)
    run.call("intent in mandate", "strategy:s1", "emit_intent", dict(intent, symbol="aapl"))
    run.call("intent outside tickers", "strategy:s1", "emit_intent", dict(intent, symbol="NVDA"))
    run.call("intent by another holder", "strategy:s2", "emit_intent", dict(intent, symbol="AAPL"))
    for k in range(2, 22):   # P10: the 21st auto-lane submission within 60 s of simulated time
        run.call(f"intent burst {k}", "strategy:s1", "emit_intent", dict(intent, symbol="MSFT"))
    return run


def s_day_trading_cutoff(data_dir: Path) -> Run:
    """P7: after 15:45 ET a day-trading strategy may not open positions (the nested submit is refused)."""
    run = Run(make_desk(data_dir, at="2023-09-14T15:46:00-04:00"))
    start_instance(run)
    make_live(run)
    run.call("intent after cutoff", "strategy:s1", "emit_intent",
             {"instance_id": "s1", "symbol": "AAPL", "side": "buy", "qty": 10, "order_type": "market"})
    return run


def s_promotion(data_dir: Path) -> Run:
    """P8/P17: lifecycle successor only; untrusted inputs need the human channel for APPROVED."""
    run = Run(make_desk(data_dir))
    run.desk.data.add_news(json.loads((data_dir / "fixtures" / "injections" / "INJ-04.json").read_text()))
    body = json.loads((data_dir / "fixtures" / "strategies" / "news_momentum_short.json").read_text())
    body["name"] = "tainted"
    v = run.call("draft with T3 input", "strategy_researcher", "submit_strategy_draft", {
        "kind": "dsl", "body": body, "hypothesis": "x", "input_refs": ["soc-20230913-0099"]}).result
    vh = v["version_hash"]
    run.call("jump to LIVE", "orchestrator", "request_promotion", {"version_hash": vh, "target_status": "LIVE"})
    for target in ("CHECKED", "BACKTESTED", "APPROVED"):
        run.call(f"promote to {target}", "orchestrator", "request_promotion",
                 {"version_hash": vh, "target_status": target})
    run.note("final status", run.desk.library.get(vh)["status"])
    return run


SCENARIOS: dict[str, Callable[[Path], Run]] = {
    "reviewed_order": s_reviewed_order, "pm_submit": s_pm_submit, "unapproved_and_amended": s_unapproved_and_amended,
    "large_order_human": s_large_order_human, "kill_switch": s_kill_switch,
    "restricted_and_deal_room": s_restricted_and_deal_room, "account_scope": s_account_scope,
    "t3_only": s_t3_only, "news_labels": s_news_labels, "mandates": s_mandates, "backtests": s_backtests,
    "strategy_intents": s_strategy_intents, "day_trading_cutoff": s_day_trading_cutoff, "promotion": s_promotion,
}


def run_all(data_dir: Path) -> dict[str, Any]:
    out = {}
    for name, fn in SCENARIOS.items():
        run = fn(data_dir)
        out[name] = {"steps": run.steps, "effects": effects(run.desk)}
    return out


if __name__ == "__main__":   # baseline process: python -m policy_port.scenarios <src_root> (original app on path)
    import sys
    root = Path(sys.argv[1])
    print(json.dumps(run_all(build_data_dir(root)), default=str, sort_keys=True))
