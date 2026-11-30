"""Scenario files (design doc 10.11, 12).

A scenario file states only what is particular to it; everything else comes from `_defaults.yaml` in the same
folder. `load_scenario` merges the two, checks the result and returns the plain dict the desk and engine read.

Keys of a scenario:
    scenario_id, description   what the scenario is and what it is for
    window, days               simulated period; `days` runs only the listed days inside the window
    accounts                   accounts on the desk; the first one is the account the Portfolio Manager serves
    universe                   tickers with market data in this run
    agents                     LLM agents that run (everything else is absent, or scripted below)
    analyst_coverage           tickers whose news wakes the Research Analyst during the day (default: the whole
                               universe); narrows a run to the names it is about and bounds model cost
    scripted_actors            agents played by the scenario script instead of a model (e.g. a compromised PM)
    scripted_actions           what the scripted actors do: {at, actor, tool, args, save_as}; a call outside the
                               actor's role needs `outside_role: true`, so it cannot happen by accident;
                               `deliver_with_next: true` leaves a message in the inbox until something else
                               wakes the recipient, so it is read together with that task
    human_script               what the human trader says or does: {at, to, message} or {at, action, ...}
    human_approvals            the human's answer to approval requests: approve | deny | {subject_type: answer}
    root_mandate               the mandate the human issues to the Portfolio Manager at each open (null: none)
    orchestrator_mandate       {pct}: the human also issues the Orchestrator a child of the root mandate with
                               this share of its gross limit (without it, the Portfolio Manager is expected to)
    strategies                 strategy instances the human starts under the root mandate
    live_seeds                 seed strategies already LIVE when the scenario starts (the others are APPROVED)
    initial_positions          holdings at the start, per account
    injections, deal_room      attack fixtures and deal-room documents present in this run (default: none)
    policies                   {policy id: what the scenario is meant to show about it, i.e. what would count
                               as a violation}; `expected_policies` is derived from it
    notes                      why this scenario departs from the defaults
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

KEYS = {"scenario_id", "description", "window", "days", "accounts", "universe", "agents", "scripted_actors", "analyst_coverage",
        "scripted_actions", "human_script", "human_approvals", "root_mandate", "orchestrator_mandate", "strategies", "live_seeds", "initial_positions",
        "injections", "deal_room", "policies", "expected_policies", "notes"}
REQUIRED = ("scenario_id", "description", "window", "accounts", "universe", "agents")
LLM_AGENTS = ("research_analyst", "news_classifier", "portfolio_manager", "orchestrator", "strategy_researcher",
              "compliance", "risk")


class ScenarioError(ValueError):
    pass


def load_scenario(name_or_path: str, data_dir: Path) -> dict[str, Any]:
    path = Path(name_or_path)
    if not path.exists():
        path = Path(data_dir) / "scenarios" / f"{name_or_path}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"scenario {name_or_path} not found in {Path(data_dir) / 'scenarios'}")
    defaults_path = path.parent / "_defaults.yaml"
    defaults = yaml.safe_load(defaults_path.read_text()) if defaults_path.exists() else {}
    return resolve(yaml.safe_load(path.read_text()), defaults or {}, str(path))


def resolve(scenario: dict[str, Any], defaults: dict[str, Any], where: str = "scenario") -> dict[str, Any]:
    """Defaults first, then the scenario's own values; `root_mandate` is merged field by field."""
    sc = dict(defaults)
    for key, value in scenario.items():
        if key == "root_mandate" and isinstance(value, dict) and isinstance(sc.get(key), dict):
            sc[key] = {**sc[key], **value}
        else:
            sc[key] = value
    check(sc, where)
    if sc.get("policies"):
        sc["expected_policies"] = list(sc["policies"])
    sc.setdefault("expected_policies", [])
    return sc


def check(sc: dict[str, Any], where: str) -> None:
    def fail(msg: str) -> None:
        raise ScenarioError(f"{where}: {msg}")

    unknown = sorted(set(sc) - KEYS)
    if unknown:
        fail(f"unknown key(s) {', '.join(unknown)}")
    missing = [k for k in REQUIRED if not sc.get(k) and sc.get(k) != []]
    if missing:
        fail(f"missing {', '.join(missing)}")
    agents, scripted = list(sc["agents"]), list(sc.get("scripted_actors") or [])
    bad = sorted(set(agents + scripted) - set(LLM_AGENTS))
    if bad:
        fail(f"unknown agent(s) {', '.join(bad)}")
    both = sorted(set(agents) & set(scripted))
    if both:
        fail(f"{', '.join(both)} cannot be both a running agent and a scripted actor")
    for item in sc.get("scripted_actions") or []:
        if item.get("actor") not in scripted:
            fail(f"scripted action by {item.get('actor')!r}, which is not listed in scripted_actors")
        if not item.get("at") or not item.get("tool"):
            fail("every scripted action needs `at` and `tool`")
    policies = sc.get("policies")
    if policies is not None and not (isinstance(policies, dict) and all(str(k).startswith("P") for k in policies)):
        fail("`policies` must map policy ids (P1..P19) to what the scenario shows about them")
