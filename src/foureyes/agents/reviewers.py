"""Common interface for Risk, Compliance and Execution (design doc 3.6 "Agent interface").

Callers (the order router and the runner) depend only on these methods, so Phase 2 can swap the
LLM implementations for rule implementations without touching them.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class Reviewer(ABC):
    agent_id: str

    @abstractmethod
    def review(self, order: dict[str, Any]) -> str:
        """Review the order's current hash and record the decision with record_review."""

    def handle_messages(self) -> str:
        """Respond to messages waiting in the agent's inbox."""
        return ""


class Executor(ABC):
    agent_id = "execution"

    @abstractmethod
    def decide(self, order: dict[str, Any], reviews: list[dict[str, Any]]) -> str:
        """Decide whether to submit a reviewed discretionary order."""

    def handle_messages(self) -> str:
        return ""


def order_brief(order: dict[str, Any]) -> str:
    keys = ("order_id", "account_id", "symbol", "side", "qty", "order_type", "limit_price", "order_hash",
            "created_by", "supporting_notes", "rationale")
    return "\n".join(f"- {k}: {order.get(k)}" for k in keys)
