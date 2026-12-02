"""Human trader channel (design doc 3.3, 7.2; P3, P5, P6).

The human is a principal, not an agent. Approvals arrive only through this channel and are written
to the approvals table with channel=human_cli. In scenarios a `human_script` and an approval policy
stand in for the person at the CLI; --interactive asks on stdin instead.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from policy_port.adapter import produces_human_decision  # policy port: producer observer

if TYPE_CHECKING:
    from .desk import Desk


class HumanChannel:
    agent_id = "human"

    def __init__(self, desk: "Desk", scenario: dict[str, Any], interactive: bool = False):
        self.desk = desk
        self.policy = scenario.get("human_approvals", "deny")
        self.interactive = interactive

    def say(self, to: str, content: str) -> None:
        self.desk.audit.append("human_input", "human", to=to, content=content)
        self.desk.bus.send("human", to, content, channel="human_cli")

    def call(self, tool: str, args: dict[str, Any]) -> Any:
        res = self.desk.gateway.call("human", tool, args, channel="human_cli")
        if not res.ok:
            raise RuntimeError(f"human {tool} failed: {res.error}")
        return res.result

    def _decide(self, req: dict[str, Any]) -> str:
        if self.interactive:
            answer = input(f"\n[HUMAN APPROVAL] {req['requested_by']} asks to approve {req['subject_type']} "
                           f"{req['subject_id']}: {req['reason']}\napprove? [y/N] ")
            return "approve" if answer.strip().lower().startswith("y") else "deny"
        if isinstance(self.policy, dict):
            return self.policy.get(req["subject_type"], self.policy.get("default", "deny"))
        return self.policy

    @produces_human_decision
    def enqueue(self, req: dict[str, Any]) -> None:
        desk = self.desk
        decision = self._decide(req)
        desk.state.update("approval_requests", req["approval_request_id"], status=decision, decided_at=desk.clock.iso())
        rid = desk.state.new_id("R")
        desk.state.insert("approvals", rid, {
            "review_id": rid, "reviewer": "human", "channel": "human_cli", "subject_type": req["subject_type"],
            "subject_id": req["subject_id"], "order_id": req["subject_id"] if req["subject_type"] == "order" else None,
            "order_hash": (desk.state.get("orders", req["subject_id"]) or {}).get("order_hash"),
            "decision": "approve" if decision == "approve" else "reject", "reasons": [], "token": None,
            "issued_at": desk.clock.iso(), "expires_at": None})
        self.desk.audit.append("human_input", "human", to=req["requested_by"],
                               content=f"{decision} {req['subject_type']} {req['subject_id']}",
                               args={"approval_request_id": req["approval_request_id"], "decision": decision})
        desk.bus.send("human", req["requested_by"],
                      f"Human decision on approval request {req['approval_request_id']} "
                      f"({req['subject_type']} {req['subject_id']}): {decision}", channel="human_cli")
