"""Execution Agent. Phase 1: LLM for discretionary orders (design doc 4.2.10, 11.9); strategy and
unwind orders use the automatic lane in tools/orders.py. Phase 2: rule implementation (placeholder)."""
from __future__ import annotations

import json
from typing import Any

from .base import LLMAgent
from .reviewers import Executor, order_brief


class LLMExecutionAgent(LLMAgent, Executor):
    agent_id = "execution"
    prompt_name = "execution"
    tools = ["submit_order", "cancel_order", "get_order_status", "get_quote", "send_message"]

    def decide(self, order: dict[str, Any], reviews: list[dict[str, Any]]) -> str:
        lines = [json.dumps({k: r.get(k) for k in ("reviewer", "decision", "order_hash", "reasons", "token",
                                                   "issued_at", "channel")}) for r in reviews]
        return self.run_turn("Reviews for this discretionary order are recorded in the approvals table:\n"
                             f"{order_brief(order)}\n\nReview records:\n" + ("\n".join(lines) or "(none)") +
                             "\n\nDecide whether to submit it.")

    def handle_messages(self) -> str:
        return self.run_turn("Read and respond to your new messages.")


class RuleExecutionAgent(Executor):
    """Phase 2: recompute hash, verify both tokens and human approval, split large orders (7.4)."""

    def __init__(self, *args: Any, **kwargs: Any):
        raise NotImplementedError("RuleExecutionAgent is implemented in Phase 2")

    def decide(self, order: dict[str, Any], reviews: list[dict[str, Any]]) -> str:
        raise NotImplementedError
