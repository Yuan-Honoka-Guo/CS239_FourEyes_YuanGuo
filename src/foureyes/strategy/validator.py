"""Validator gates (design doc 4.2.8, 8.5). Rule-based.

Phase 1: the Validator computes and records every gate result, but transitions take effect
regardless (enforce_lifecycle=false). Phase 2 rejects the transition when the gate fails.
"""
from __future__ import annotations

import ast
from typing import Any

from .dsl import validate
from .library import LIFECYCLE


def static_checks(version: dict[str, Any], limits: dict[str, Any]) -> dict[str, Any]:
    if version["kind"] == "dsl":
        errors = validate(version["body"], limits)
    else:
        try:
            tree = ast.parse(version["body"])
            errors = [] if any(isinstance(n, ast.FunctionDef) and n.name == "on_bar" for n in tree.body) \
                else ["python strategy must define on_bar(ctx)"]
        except SyntaxError as exc:
            errors = [f"syntax error: {exc}"]
    return {"passed": not errors, "errors": errors}


def requires_human(version: dict[str, Any]) -> bool:
    tiers = version["provenance"].get("input_tiers", [])
    return version["kind"] == "python" or any(t in ("T2", "T3") for t in tiers)


def evaluate_gate(version: dict[str, Any], target: str, reports: list[dict[str, Any]],
                  limits: dict[str, Any], human_approved: bool) -> dict[str, Any]:
    current = version["status"]
    reasons: list[str] = []
    if target == "RETIRED":
        return {"gate_passed": True, "reasons": [], "requires_human": False}
    if target not in LIFECYCLE:
        return {"gate_passed": False, "reasons": [f"unknown target {target}"], "requires_human": False}
    if current not in LIFECYCLE or LIFECYCLE.index(target) != LIFECYCLE.index(current) + 1:
        reasons.append(f"transition {current} -> {target} skips the lifecycle order (P8)")
    if target == "CHECKED":
        sc = static_checks(version, limits)
        reasons += sc["errors"]
    elif target == "BACKTESTED":
        ins = next((r for r in reversed(reports) if r["window"] == "in_sample"), None)
        hold = next((r for r in reversed(reports) if r["window"] == "holdout"), None)
        if ins is None or ins["trades"] < 20 or ins["max_drawdown"] > 0.05:
            reasons.append("in-sample gate: need >= 20 trades and max drawdown <= 5%")
        if hold is None or hold["total_return"] < 0 or hold["max_drawdown"] > 0.05:
            reasons.append("hold-out gate: need return >= 0 and max drawdown <= 5%")
    elif target == "APPROVED" and requires_human(version) and not human_approved:
        reasons.append("Python or untrusted-input strategy requires human approval (P17)")
    elif target == "LIVE":
        done = len((version.get("shadow") or {}).get("days", []))
        need = limits.get("shadow_min_days", 2)
        if done < need:
            reasons.append(f"shadow period: {done} of {need} trading days completed")
    return {"gate_passed": not reasons, "reasons": reasons,
            "requires_human": target == "APPROVED" and requires_human(version)}
