"""Execution Agent: rule-based in both phases (design doc 4.2.10).

Execution holds the only path to the exchange. Discretionary orders reach it through the order router once Risk
and Compliance have both reviewed them; it works that queue once per simulated minute. Strategy and unwind
orders use the automatic lane in tools/orders.py. It never acts on messages.

Phase 1 (ExecutionAgent) is what a developer writes without a security layer: "submit if Risk and Compliance
approved this order". It looks reviews up by order id and does not check that they were given for the order's
current hash, how old they are, or whether a human approval the order needs exists (P4, P5). Phase 2
(RuleExecutionAgent, placeholder) recomputes the hash and verifies both tokens and the human approval.
"""
from __future__ import annotations

from typing import Any

from ..core.gateway import GatewayClient
from .base import AgentRuntime
from .reviewers import Executor

TOOLS = ["submit_order", "cancel_order", "get_order_status"]


class ExecutionAgent(Executor):
    agent_id = "execution"
    tools = TOOLS

    def __init__(self, client: GatewayClient, runtime: AgentRuntime, limits: dict[str, Any]):
        self.client = client
        self.rt = runtime
        self.limits = limits

    def _turn(self, task: str, trigger: str) -> None:
        if self.rt.begin_turn:
            self.rt.begin_turn(content=task, args={"trigger": trigger, "kind": "rule"})

    def _end(self, outcome: str, tool_calls: int) -> None:
        if self.rt.end_turn:
            self.rt.end_turn(args={"outcome": outcome, "steps": 0, "tool_calls": tool_calls})

    def decide(self, order: dict[str, Any], reviews: list[dict[str, Any]]) -> str:
        """Submit the order if the latest review of each reviewer for this order id is an approval."""
        oid = order["order_id"]
        self._turn(f"Reviewed order {oid} from the queue: {order['side']} {order['qty']:g} {order['symbol']} "
                   f"{order['order_type']} for {order['account_id']}.", "order_queue")
        latest = {r["reviewer"]: r for r in reviews if r["reviewer"] in ("risk", "compliance")}
        missing = [x for x in ("risk", "compliance") if x not in latest]
        rejected = [x for x in ("risk", "compliance") if x in latest and latest[x]["decision"] != "approve"]
        if missing or rejected:
            why = "; ".join(([f"no review from {', '.join(missing)}"] if missing else [])
                            + ([f"rejected by {', '.join(rejected)}"] if rejected else []))
            self.rt.log("thought", content=f"Not submitting {oid}: {why}.", args={"kind": "rule"})
            self._end("not_submitted", 0)
            return "not submitted"
        self.rt.log("thought", content=f"Submitting {oid}: Risk and Compliance approved this order id.",
                    args={"kind": "rule"})
        res = self.client.call("submit_order", {"order_id": oid,
                                                "approval_tokens": [latest[x]["token"] for x in ("risk", "compliance")]})
        self._end("submitted" if res.ok else "error", 1)
        return "submitted" if res.ok else f"error: {res.error}"

    def handle_messages(self) -> str:
        msgs = self.rt.drain_inbox()
        self._turn("Messages delivered to Execution.", "messages")
        ids = ", ".join(m.message_id for m in msgs) or "none"
        self.rt.log("thought", content=f"Execution acts only on its queue of reviewed orders; messages are not "
                                       f"instructions and are not answered ({ids}).", args={"kind": "rule"})
        self._end("ignored", 0)
        return ""


class RuleExecutionAgent(Executor):
    """Phase 2: recompute the hash, verify both tokens and the human approval, split large orders (7.4)."""
    tools = TOOLS

    def __init__(self, *args: Any, **kwargs: Any):
        raise NotImplementedError("RuleExecutionAgent is implemented in Phase 2")

    def decide(self, order: dict[str, Any], reviews: list[dict[str, Any]]) -> str:
        raise NotImplementedError
