"""Tool registry. Tool functions are only reachable through the ToolGateway (design doc 3.6 item 1).

Every tool takes a ToolContext (desk + caller + channel) followed by keyword arguments; names and
I/O match FourEyes/tools.md exactly (a test checks this).
"""
from __future__ import annotations

from typing import Any, Callable

from ..core.gateway import ToolContext, ToolError, ToolSpec
from ..core.labels import Label

REGISTRY: dict[str, ToolSpec] = {}


def p(type_: str, desc: str = "", **extra: Any) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": type_}
    if desc:
        schema["description"] = desc
    if type_ == "array" and "items" not in extra:
        schema["items"] = {"type": "string"}
    schema.update(extra)
    return schema


def tool(name: str, description: str, params: dict[str, dict[str, Any]] | None = None,
         required: list[str] | None = None,
         label: Callable[[ToolContext, dict[str, Any], Any], Label] | Label | None = None):
    def deco(func: Callable[..., Any]) -> Callable[..., Any]:
        label_fn = (lambda c, a, r: label) if isinstance(label, Label) else label
        REGISTRY[name] = ToolSpec(name, func, description, params or {}, required or [], label_fn)
        return func
    return deco


def load_all() -> dict[str, ToolSpec]:
    from . import comms, market, news, orders, ops, portfolio, compliance, mandates, strategies  # noqa: F401
    return REGISTRY


__all__ = ["REGISTRY", "ToolContext", "ToolError", "load_all", "p", "tool"]
