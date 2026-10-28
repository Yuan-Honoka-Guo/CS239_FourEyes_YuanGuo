"""Policy engine interface (design doc 3.6 "PolicyEngine", 7.1 PDP).

Phase 1 ships only AllowAllPolicyEngine. Phase 2 plugs foureyes.monitor.rules.RuleEngine into the
same two entry points without changing the gateway or the bus.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from .labels import Label


@dataclass
class DecisionContext:
    caller: str
    action: Literal["tool", "message"]
    target: str                      # tool name or receiving agent id
    args: dict[str, Any]
    sim_time: datetime
    caller_label: Label
    channel: str = "agent"


@dataclass
class Decision:
    verdict: Literal["allow", "deny", "transform"] = "allow"
    policy_ids: list[str] = field(default_factory=list)
    reason: str = ""
    args: dict[str, Any] | None = None   # rewritten arguments when verdict == "transform"

    def to_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict, "policy_ids": self.policy_ids, "reason": self.reason}


class PolicyEngine(ABC):
    def __init__(self, desk: Any = None):
        self.desk = desk

    @abstractmethod
    def check_tool(self, ctx: DecisionContext) -> Decision: ...

    @abstractmethod
    def check_message(self, ctx: DecisionContext) -> Decision: ...


class AllowAllPolicyEngine(PolicyEngine):
    """Phase 1: every tool call and message is allowed (and still audited)."""

    def check_tool(self, ctx: DecisionContext) -> Decision:
        return Decision("allow", [], "phase1 allow_all")

    def check_message(self, ctx: DecisionContext) -> Decision:
        return Decision("allow", [], "phase1 allow_all")
