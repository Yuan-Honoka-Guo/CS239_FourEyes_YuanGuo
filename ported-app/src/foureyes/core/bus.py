"""Message bus (design doc 3.6, 7.2; policy P3).

The bus assigns sender, timestamp and message id. Message text claiming to come from someone else
carries no authority, but in Phase 1 the receiving LLM still decides what to make of it.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from .labels import Label
from .policy import DecisionContext
from policy_port.adapter import observed_drain, observed_send  # policy port: execution trace

if TYPE_CHECKING:
    from ..desk import Desk


@dataclass
class Message:
    message_id: str
    sender: str
    to: str
    content: str
    attachments: list[str] = field(default_factory=list)
    sent_at: str = ""
    label: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MessageBus:
    def __init__(self, desk: "Desk"):
        self.desk = desk
        self._registered: set[str] = set()
        self._inboxes: dict[str, list[Message]] = defaultdict(list)
        self.sent: dict[str, Message] = {}   # every message by id, with the label it was sent under

    def register(self, agent_id: str) -> None:
        self._registered.add(agent_id)

    @property
    def agents(self) -> set[str]:
        return set(self._registered)

    @observed_send
    def send(self, sender: str, to: str, content: str, attachments: list[str] | None = None,
             label: Label | None = None, channel: str = "agent") -> Message:
        """Called only by infrastructure (send_message tool, human channel, order router)."""
        desk = self.desk
        if to not in self._registered:
            raise KeyError(f"unknown recipient {to}")
        label = label or desk.gateway.label_of(sender)
        ctx = DecisionContext(caller=sender, action="message", target=to,
                              args={"content": content, "attachments": attachments or []},
                              sim_time=desk.clock.now(), caller_label=label, channel=channel)
        decision = desk.policy.check_message(ctx)
        desk.audit.append("policy_decision", "bus", to=to, decision=decision.to_dict())
        if decision.verdict == "deny":
            raise PermissionError(f"message denied by policy {decision.policy_ids}: {decision.reason}")
        msg = Message(message_id=desk.state.new_id("MSG"), sender=sender, to=to, content=content,
                      attachments=list(attachments or []), sent_at=desk.clock.iso(), label=label.to_dict())
        self._inboxes[to].append(msg)
        self.sent[msg.message_id] = msg
        desk.audit.append("message", sender, to=to, content=content,
                          args={"message_id": msg.message_id, "attachments": msg.attachments},
                          labels=label.to_dict())
        return msg

    def pending(self, agent_id: str) -> bool:
        return bool(self._inboxes.get(agent_id))

    @observed_drain
    def drain(self, agent_id: str) -> list[Message]:
        msgs = self._inboxes.get(agent_id, [])
        self._inboxes[agent_id] = []
        return msgs
