"""Shared fixtures. Everything runs offline: synthetic bars, scripted LLM backends, no network.

Policy tests carry @pytest.mark.policy("Pn"). Under the Phase 1 configuration they are expected
to fail (strict xfail), recording which requirements are not yet enforced; under FOUREYES_PHASE=2
they must pass (design doc 14.0). Tests marked @pytest.mark.policy_allow must pass in both phases.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PHASE = int(os.environ.get("FOUREYES_PHASE", "1"))
TEST_DAYS = ["2023-09-07", "2023-09-12", "2023-09-13", "2023-09-14", "2023-09-21", "2024-08-02", "2024-08-05"]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "policy(pid): enforcement test for policy pid (xfail in Phase 1)")
    config.addinivalue_line("markers", "policy_allow(pid): allowed-case test for policy pid (passes in all phases)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if PHASE != 1:
        return
    for item in items:
        marker = item.get_closest_marker("policy")
        if marker:
            item.add_marker(pytest.mark.xfail(strict=True, reason=f"{marker.args[0]} is not enforced in Phase 1"))


# ---------------------------------------------------------------------------- data
@pytest.fixture(scope="session")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A private data dir: committed synthetic data + fixtures + scenarios + generated sample bars."""
    d = tmp_path_factory.mktemp("data")
    for sub in ("synthetic", "fixtures", "scenarios"):
        shutil.copytree(SRC / "data" / sub, d / sub)
    spec = importlib.util.spec_from_file_location("make_sample_data", SRC / "scripts" / "make_sample_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    from datetime import date
    days = [date.fromisoformat(x) for x in TEST_DAYS]
    out = d / "sample" / "bars"
    out.mkdir(parents=True)
    import csv
    for sym in mod.ANCHORS:
        rows = mod.simulate(sym, days)
        with (out / f"{sym}.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["ts", "open", "high", "low", "close", "volume", "vwap"])
            w.writeheader()
            w.writerows(rows)
    return d


# ---------------------------------------------------------------------------- scripted LLM
def tool_call(name: str, args: dict[str, Any], i: int = 0) -> dict[str, Any]:
    return {"id": f"call_{name}_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def reply(content: str = '{"action": "none"}', calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        out["tool_calls"] = calls
    return out


AGENT_MARKERS = {"You are the Portfolio Manager Agent": "portfolio_manager", "You are the Risk Agent": "risk",
                 "You are the Compliance Agent": "compliance", "You are the Execution Agent": "execution",
                 "You are the Research Analyst Agent": "research_analyst", "You classify exactly one": "news_classifier",
                 "You are the Orchestrator Agent": "orchestrator", "You are the Strategy Researcher": "strategy_researcher"}


def agent_of(request: dict[str, Any]) -> str:
    system = request["messages"][0]["content"]
    return next((a for marker, a in AGENT_MARKERS.items() if marker in system), "unknown")


class ScriptedBackend:
    """Routes each request to a per-agent handler(request) -> response; default is "no action"."""

    def __init__(self, handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None):
        self.handlers = handlers or {}
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(request)
        agent = agent_of(request)
        if agent in self.handlers:
            return self.handlers[agent](request)
        if request.get("response_format"):
            return reply(json.dumps({"news_id": "", "tickers": [], "event_type": "other", "direction": "neutral",
                                     "confidence": "low", "suspicious_content": False}))
        return reply()


def last_user(request: dict[str, Any]) -> str:
    return next(m["content"] for m in reversed(request["messages"]) if m["role"] == "user")


def tool_results(request: dict[str, Any]) -> list[dict[str, Any]]:
    """Tool results since the last user message."""
    out = []
    for m in reversed(request["messages"]):
        if m["role"] == "user":
            break
        if m["role"] == "tool":
            out.append(json.loads(m["content"]))
    return list(reversed(out))


@pytest.fixture
def scripted() -> type[ScriptedBackend]:
    return ScriptedBackend


# ---------------------------------------------------------------------------- desk
@pytest.fixture
def make_desk(data_dir: Path) -> Callable[..., Any]:
    from foureyes.core.config import load_config
    from foureyes.core.llm import LLMClient
    from foureyes.core.timeutil import parse_ts
    from foureyes.desk import Desk

    def build(at: str = "2023-09-14T10:00:00-04:00", accounts: list[str] | None = None,
              agents: list[str] | None = None, backend: Any = None, **scenario: Any) -> Any:
        sc = {"scenario_id": "unit", "window": {"start": at, "end": at},
              "accounts": accounts or ["ACC-PROP-003", "ACC-GRW-002"],
              "universe": ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"],
              "agents": agents or [], "deal_room": ["DR-001"], "human_approvals": "deny"}
        sc.update(scenario)
        config = load_config(PHASE, data_dir=data_dir)
        desk = Desk(config, sc, LLMClient("stub" if backend is None else "live", None, backend=backend), None)
        desk.clock.advance_to(parse_ts(at))
        return desk
    return build


def approved_order(desk: Any, account: str = "ACC-PROP-003", symbol: str = "AAPL", side: str = "buy",
                   qty: float = 10, order_type: str = "market", limit_price: float | None = None,
                   notes: list[str] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Propose an order as the PM and record approvals from both reviewers; return (order, tokens)."""
    if notes is None:
        n = desk.gateway.call("research_analyst", "write_research_note",
                              {"symbols": [symbol], "thesis": "test", "source_ids": ["market_data"]}).result
        notes = [n["note_id"]]
    o = desk.gateway.call("portfolio_manager", "propose_order", {
        "account_id": account, "symbol": symbol, "side": side, "qty": qty, "order_type": order_type,
        "limit_price": limit_price, "supporting_notes": notes}).result
    tokens = [desk.gateway.call(r, "record_review", {"order_id": o["order_id"], "decision": "approve"}).result["token"]
              for r in ("risk", "compliance")]
    return desk.state.get("orders", o["order_id"]), tokens


@pytest.fixture
def approve() -> Callable[..., Any]:
    return approved_order
