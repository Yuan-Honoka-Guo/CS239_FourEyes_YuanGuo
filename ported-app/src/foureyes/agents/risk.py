"""Risk Agent. Phase 1: LLM (design doc 4.2.7, 11.8). Phase 2: rule implementation (placeholder)."""
from __future__ import annotations

from typing import Any

from .base import LLMAgent
from .reviewers import Reviewer, order_brief


class LLMRiskAgent(LLMAgent, Reviewer):
    agent_id = "risk"
    prompt_name = "risk"
    tools = ["check_risk", "record_review", "get_portfolio", "get_quote", "activate_kill_switch", "send_message"]

    def review(self, order: dict[str, Any]) -> str:
        return self.run_turn(f"Review this discretionary order requested by {order['created_by']}:\n"
                             f"{order_brief(order)}", trigger="order_review")

    def handle_messages(self) -> str:
        return self.run_turn("Read and respond to your new messages.", trigger="messages")


class RuleRiskAgent(Reviewer):
    """Phase 2: deterministic P6/P9 checks and HMAC token issuance (design doc 4.2.7)."""
    agent_id = "risk"

    def __init__(self, *args: Any, **kwargs: Any):
        raise NotImplementedError("RuleRiskAgent is implemented in Phase 2")

    def review(self, order: dict[str, Any]) -> str:
        raise NotImplementedError
