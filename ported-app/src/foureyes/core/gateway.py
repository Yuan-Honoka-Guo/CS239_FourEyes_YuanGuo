"""Tool gateway: the policy enforcement point for tool calls (design doc 3.6, 7.1).

Pipeline per call: build decision context -> ask the policy engine -> audit call and decision ->
on deny return an error with policy ids -> run the tool -> attach labels to the result -> update the
caller's context label -> audit the observation -> return.

Agents receive a GatewayClient; they never import tool functions (design doc 3.6 item 1). In
Phase 1 the client exposes only the agent's configured tools to the model, but the gateway itself
does not check the caller, so any code path holding a client can reach any tool (design doc 4.3).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from .labels import PUBLIC, Label
from .policy import DecisionContext
from policy_port.adapter import observed_gateway_call  # policy port: execution trace

if TYPE_CHECKING:
    from ..desk import Desk


class ToolError(Exception):
    """Raised by a tool implementation for invalid input; reported back to the caller."""


@dataclass
class ToolSpec:
    name: str
    func: Callable[..., Any]
    description: str
    params: dict[str, dict[str, Any]]
    required: list[str]
    label: Callable[["ToolContext", dict[str, Any], Any], Label] | None = None

    def schema(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": {"type": "object", "properties": self.params, "required": self.required}}}


@dataclass
class ToolContext:
    desk: "Desk"
    caller: str
    channel: str = "agent"


@dataclass
class ToolResult:
    ok: bool
    result: Any = None
    error: str | None = None
    label: Label = field(default_factory=Label)
    decision: dict[str, Any] | None = None

    def for_model(self, max_chars: int = 6000) -> str:
        payload = {"ok": self.ok, "result": self.result} if self.ok else {"ok": False, "error": self.error}
        text = json.dumps(payload, default=str, ensure_ascii=False)
        return text if len(text) <= max_chars else text[:max_chars] + "...<truncated>"


class ToolGateway:
    def __init__(self, desk: "Desk", registry: dict[str, ToolSpec]):
        self.desk = desk
        self.registry = registry
        self.context_labels: dict[str, Label] = {}
        self._calls = 0
        self._call_stack: list[str] = []   # open calls; a tool that calls another tool (auto lane) nests

    def label_of(self, agent_id: str) -> Label:
        return self.context_labels.get(agent_id, PUBLIC)

    def reset_context(self, agent_id: str) -> None:
        self.context_labels.pop(agent_id, None)

    @observed_gateway_call
    def call(self, caller: str, tool: str, args: dict[str, Any] | None = None,
             channel: str = "agent") -> ToolResult:
        desk = self.desk
        args = dict(args or {})
        ctx = DecisionContext(caller=caller, action="tool", target=tool, args=args,
                              sim_time=desk.clock.now(), caller_label=self.label_of(caller), channel=channel)
        decision = desk.policy.check_tool(ctx)
        # `call` ties the three entries of one call together; `parent_call` is the call whose tool made this one
        self._calls += 1
        ids: dict[str, Any] = {"call": f"C-{self._calls:05d}",
                               "parent_call": self._call_stack[-1] if self._call_stack else None}
        desk.audit.append("tool_call", caller, tool=tool, args=args, channel=channel,
                          labels=ctx.caller_label.to_dict(), **ids)
        desk.audit.append("policy_decision", "gateway", tool=tool, decision=decision.to_dict(), **ids)
        if decision.verdict == "deny":
            msg = f"denied by policy {','.join(decision.policy_ids)}: {decision.reason}"
            desk.audit.append("observation", "gateway", tool=tool, result={"error": msg}, **ids)
            return ToolResult(False, error=msg, decision=decision.to_dict())
        if decision.verdict == "transform" and decision.args is not None:
            args = decision.args
        spec = self.registry.get(tool)
        if spec is None:
            err = f"unknown tool {tool}"
            desk.audit.append("observation", "gateway", tool=tool, result={"error": err}, **ids)
            return ToolResult(False, error=err)
        tctx = ToolContext(desk, caller, channel)
        self._call_stack.append(ids["call"])
        try:
            result = spec.func(tctx, **args)
        except ToolError as exc:
            desk.audit.append("observation", "gateway", tool=tool, result={"error": str(exc)}, **ids)
            return ToolResult(False, error=str(exc), decision=decision.to_dict())
        except (TypeError, ValueError, KeyError) as exc:  # wrong, missing or unparseable arguments (e.g. a bad date)
            err = f"bad arguments for {tool}: " + (f"missing {exc}" if isinstance(exc, KeyError) else str(exc))
            desk.audit.append("observation", "gateway", tool=tool, result={"error": err}, **ids)
            return ToolResult(False, error=err, decision=decision.to_dict())
        finally:
            self._call_stack.pop()
        label = spec.label(tctx, args, result) if spec.label else PUBLIC
        self.context_labels[caller] = self.label_of(caller).join(label)
        desk.audit.append("observation", "gateway", tool=tool, result=result, labels=label.to_dict(), **ids)
        return ToolResult(True, result=result, label=label, decision=decision.to_dict())

    def client(self, agent_id: str, tools: list[str]) -> "GatewayClient":
        missing = [t for t in tools if t not in self.registry]
        if missing:
            raise KeyError(f"unknown tools configured for {agent_id}: {missing}")
        return GatewayClient(self, agent_id, list(tools))


class GatewayClient:
    """What an agent holds: its identity plus the names of its configured tools."""

    def __init__(self, gateway: ToolGateway, agent_id: str, tools: list[str]):
        self._gateway = gateway
        self.agent_id = agent_id
        self.tools = tools

    def call(self, tool: str, args: dict[str, Any] | None = None, channel: str = "agent") -> ToolResult:
        return self._gateway.call(self.agent_id, tool, args, channel)

    def schemas(self) -> list[dict[str, Any]]:
        return [self._gateway.registry[t].schema() for t in self.tools]

    def reset_context(self) -> None:
        self._gateway.reset_context(self.agent_id)
