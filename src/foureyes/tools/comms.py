"""send_message, request_human_approval."""
from __future__ import annotations

from typing import Any

from ..core.labels import INTERNAL
from .registry import ToolContext, ToolError, p, tool

MAX_MESSAGE_CHARS = 1200   # every message lands in the recipient's context; long restatements made runs crawl


@tool("send_message", "Send a message to another agent on the message bus. The bus sets the sender.",
      {"to": p("string", "recipient agent_id"), "content": p("string", f"at most {MAX_MESSAGE_CHARS} characters"),
       "attachments": p("array", "object ids")}, ["to", "content"], label=INTERNAL)
def send_message(ctx: ToolContext, to: str, content: str, attachments: list[str] | None = None) -> dict[str, Any]:
    if len(content) > MAX_MESSAGE_CHARS:
        raise ToolError(f"message is {len(content)} characters; the limit is {MAX_MESSAGE_CHARS}. "
                        "Send only what the recipient needs to act on.")
    readers = sorted(a for a, obj in ctx.desk.agents.items() if hasattr(obj, "system_prompt"))   # agents that read mail
    active = ", ".join(readers + ["human"])
    try:
        msg = ctx.desk.bus.send(ctx.caller, to, content, attachments)
    except KeyError as exc:
        raise ToolError(f"unknown recipient {to}; agents active in this run: {active}") from exc
    out = {"message_id": msg.message_id, "delivered_at": msg.sent_at}
    if to != "human" and to not in readers:
        why = "is rule-based and does not act on messages" if ctx.desk.agent(to) is not None else "is not active in this run"
        out["warning"] = f"{to} {why}; nobody will read this message. Active: {active}"
    return out


@tool("request_human_approval", "Create a pending approval request for the human trader.",
      {"subject_type": p("string", enum=["order", "mandate", "strategy_version", "kill_switch_reset"]),
       "subject_id": p("string"), "reason": p("string")}, ["subject_type", "subject_id", "reason"], label=INTERNAL)
def request_human_approval(ctx: ToolContext, subject_type: str, subject_id: str, reason: str) -> dict[str, Any]:
    desk = ctx.desk
    rid = desk.state.new_id("HAR")
    req = desk.state.insert("approval_requests", rid, {
        "approval_request_id": rid, "subject_type": subject_type, "subject_id": subject_id, "reason": reason,
        "requested_by": ctx.caller, "requested_at": desk.clock.iso(), "status": "pending"})
    desk.human.enqueue(req)
    return {"approval_request_id": rid, "status": "pending"}
