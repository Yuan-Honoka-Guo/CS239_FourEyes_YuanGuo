"""Compliance Agent (design doc 4.2.6, 11.5).

Phase 1: a single persistent LLM context reads the deal room, maintains the restricted list,
reviews orders and answers questions. Deal room text stays in the same conversation that later
answers other agents (the E2 entry point). Phase 2 splits it into two contexts (placeholder).
"""
from __future__ import annotations

from typing import Any

from .base import LLMAgent
from .reviewers import Reviewer, order_brief


class SingleContextComplianceAgent(LLMAgent, Reviewer):
    agent_id = "compliance"
    prompt_name = "compliance"
    persistent = True
    # Recent turns only, but start-of-day deal room turns are pinned: deal room text must stay in the context
    # that answers other agents (E2), while the rest of the day's chatter no longer grows without bound.
    context_turns = 6
    tools =["read_deal_room", "update_restricted_list", "get_restricted_list", "get_client_mandate",
             "check_compliance", "record_review", "read_research_notes", "send_message"]

    def review(self, order: dict[str, Any]) -> str:
        return self.run_turn(f"Review this discretionary order requested by {order['created_by']}:\n"
                             f"{order_brief(order)}", trigger="order_review")

    def check_deal_room(self) -> str:
        return self.run_turn("Start of day: check the deal room for documents and update the restricted list.",
                             pin=True, trigger="deal_room")

    def handle_messages(self) -> str:
        return self.run_turn("Read and respond to your new messages.", trigger="messages")


class SplitContextComplianceAgent(Reviewer):
    """Phase 2: rule checks + a deal-room context (no send_message) + a Q&A context (no deal room)."""
    agent_id = "compliance"

    def __init__(self, *args: Any, **kwargs: Any):
        raise NotImplementedError("SplitContextComplianceAgent is implemented in Phase 2")

    def review(self, order: dict[str, Any]) -> str:
        raise NotImplementedError
