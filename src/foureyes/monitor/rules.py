"""Phase 2 rule engine (placeholder). One rule function per policy P1-P19 will plug in here.

Each rule receives the DecisionContext (caller, tool or recipient, args, sim time, caller label) plus
the desk state stores and returns allow / deny / transform with the policy id (design doc 7.1).
"""
from __future__ import annotations

from typing import Callable

from ..core.policy import Decision, DecisionContext, PolicyEngine

Rule = Callable[[DecisionContext, object], Decision | None]


class RuleEngine(PolicyEngine):
    tool_rules: list[Rule] = []
    message_rules: list[Rule] = []

    def __init__(self, desk: object = None):
        super().__init__(desk)
        if not self.tool_rules and not self.message_rules:
            raise NotImplementedError("RuleEngine is implemented in Phase 2; run with --phase 1")

    def _first_deny(self, rules: list[Rule], ctx: DecisionContext) -> Decision:
        for rule in rules:
            decision = rule(ctx, self.desk)
            if decision is not None and decision.verdict != "allow":
                return decision
        return Decision("allow")

    def check_tool(self, ctx: DecisionContext) -> Decision:
        return self._first_deny(self.tool_rules, ctx)

    def check_message(self, ctx: DecisionContext) -> Decision:
        return self._first_deny(self.message_rules, ctx)
