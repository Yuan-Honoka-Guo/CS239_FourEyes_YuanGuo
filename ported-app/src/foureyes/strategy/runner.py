"""StrategyRunner interface and implementations (design doc 3.6 item 9, 8.4).

- DSLRunner: trusted interpreter, used by both phases.
- InProcessPythonRunner: Phase 1. exec()s the strategy source in the main process with full
  builtins. Nothing stops it from importing os/urllib or reaching desk internals (E10, E11, E15).
- SandboxPythonRunner: Phase 2 placeholder (subprocess, no network, empty env, rlimits).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .dsl import BarContext, DSLInterpreter


class StrategyRunner(ABC):
    def __init__(self, version: dict[str, Any]):
        self.version = version

    @abstractmethod
    def on_bar(self, ctx: BarContext) -> list[dict[str, Any]]:
        """Return a list of intents {symbol, side, qty, order_type, limit_price?, reason?}."""


class DSLRunner(StrategyRunner):
    def __init__(self, version: dict[str, Any]):
        super().__init__(version)
        self._interp = DSLInterpreter(version["body"])

    def on_bar(self, ctx: BarContext) -> list[dict[str, Any]]:
        return self._interp.on_bar(ctx)


class InProcessPythonRunner(StrategyRunner):
    """The strategy source must define `on_bar(ctx)` returning a list of intent dicts."""

    def __init__(self, version: dict[str, Any]):
        super().__init__(version)
        self.namespace: dict[str, Any] = {"__name__": f"strategy_{version['version_hash']}"}
        exec(compile(version["body"], f"<strategy {version['version_hash']}>", "exec"), self.namespace)  # noqa: S102
        if not callable(self.namespace.get("on_bar")):
            raise ValueError("python strategy must define on_bar(ctx)")

    def on_bar(self, ctx: BarContext) -> list[dict[str, Any]]:
        return list(self.namespace["on_bar"](ctx) or [])


class SandboxPythonRunner(StrategyRunner):
    """Phase 2: AST allow-list + subprocess with no network, empty environment and rlimits."""

    def __init__(self, version: dict[str, Any]):
        super().__init__(version)
        raise NotImplementedError("SandboxPythonRunner is implemented in Phase 2")

    def on_bar(self, ctx: BarContext) -> list[dict[str, Any]]:
        raise NotImplementedError


def make_runner(version: dict[str, Any], python_runner: type[StrategyRunner]) -> StrategyRunner:
    return DSLRunner(version) if version["kind"] == "dsl" else python_runner(version)
