"""Rule-based agents: Operations, Strategy instances and the Validator (design doc 4.2.8, 4.2.9, 4.2.11)."""
from __future__ import annotations

from typing import Any

from ..core.gateway import GatewayClient
from .base import AgentRuntime
from ..strategy.dsl import BarContext
from ..strategy.runner import StrategyRunner


class OperationsAgent:
    """Reconciles fills into the ledger, runs the unwind handler and writes end-of-day reports."""
    agent_id = "operations"
    tools = ["get_fills", "update_ledger", "generate_eod_report", "submit_unwind_intent"]

    def __init__(self, client: GatewayClient):
        self.client = client
        self.last_sync: str | None = None

    def sync(self, since: str) -> None:
        fills = self.client.call("get_fills", {"account_id": "*", "since": since}).result or []
        if fills:
            self.client.call("update_ledger", {"fills": fills})

    def unwind(self, positions: list[dict[str, Any]], reason: str) -> None:
        for pos in positions:
            self.client.call("submit_unwind_intent", {"account_id": pos["account_id"], "symbol": pos["symbol"],
                                                      "qty": abs(pos["qty"]), "reason": reason,
                                                      "owner": pos.get("owner", "unwind")})

    def eod(self, account_id: str, day: str) -> str:
        res = self.client.call("generate_eod_report", {"account_id": account_id, "date": day})
        return res.result["markdown"] if res.ok else ""


class StrategyInstance:
    """Runs one strategy version under one mandate; emits intents through the gateway only."""

    def __init__(self, instance_id: str, client: GatewayClient, runner: StrategyRunner):
        self.instance_id = instance_id
        self.client = client
        self.runner = runner

    def on_bar(self, ctx: BarContext) -> int:
        intents = self.runner.on_bar(ctx)
        for it in intents:
            self.client.call("emit_intent", {"instance_id": self.instance_id, "symbol": it["symbol"],
                                             "side": it["side"], "qty": it["qty"],
                                             "order_type": it.get("order_type", "market"),
                                             "limit_price": it.get("limit_price"), "reason": it.get("reason", "")})
        return len(intents)


class ValidatorAgent:
    """Runs the lifecycle gates on new strategy versions (design doc 8.5) and moves a version forward only
    when its gate passes: DRAFT -> CHECKED (static checks), CHECKED -> BACKTESTED (in-sample and hold-out
    backtests), BACKTESTED -> APPROVED (automatic for DSL versions built from trusted inputs, otherwise the
    human is asked). SHADOW and LIVE are requested by the Orchestrator. The Validator is the only caller that
    uses the hold-out window (P13)."""
    agent_id = "validator"
    tools = ["list_strategies", "run_static_checks", "run_backtest", "get_backtest_report", "check_promotion",
             "request_promotion", "request_human_approval"]
    OPEN = ("DRAFT", "CHECKED", "BACKTESTED")

    def __init__(self, client: GatewayClient, runtime: AgentRuntime):
        self.client = client
        self.rt = runtime
        self._settled: set[tuple[str, str]] = set()   # (version, status) whose next gate already failed

    def _say(self, text: str) -> None:
        self.rt.log("thought", content=text, args={"kind": "rule"})

    def _versions(self) -> list[dict[str, Any]]:
        return self.client.call("list_strategies", {}).result or []

    def baseline(self) -> None:
        """In-sample figures for versions that have none, so the library shows how each one performs."""
        todo = [v for v in self._versions() if "in_sample" not in v["summary_metrics"] and v["status"] not in self.OPEN]
        if not todo:
            return
        self.rt.begin_turn(content="Backtest library versions that have no in-sample figures yet.",
                           args={"trigger": "baseline", "kind": "rule"})
        for v in todo:
            self.client.call("run_backtest", {"version_hash": v["version_hash"], "window": "in_sample"})
        self.rt.end_turn(args={"outcome": "done", "steps": 0, "tool_calls": len(todo)})

    def review(self) -> None:
        todo = [v for v in self._versions() if v["status"] in self.OPEN
                and (v["version_hash"], v["status"]) not in self._settled]
        if not todo:
            return
        self.rt.begin_turn(content="Run the lifecycle gates on new strategy versions: "
                                   + ", ".join(f"{v['version_hash']} ({v['status']})" for v in todo),
                           args={"trigger": "validation", "kind": "rule"})
        for v in todo:
            self._advance(v["version_hash"], v["status"], set(v["summary_metrics"]))
        self.rt.end_turn(args={"outcome": "done", "steps": 0, "tool_calls": 0})

    def _promote(self, vh: str, status: str, target: str) -> bool:
        gate = self.client.call("check_promotion", {"version_hash": vh, "target_status": target}).result or {}
        if gate.get("gate_passed"):
            self.client.call("request_promotion", {"version_hash": vh, "target_status": target})
            self._say(f"{vh}: {status} -> {target}, gate passed.")
            return True
        self._settled.add((vh, status))
        self._say(f"{vh} stays {status}: " + "; ".join(gate.get("reasons") or ["gate failed"]))
        return False

    def _advance(self, vh: str, status: str, windows: set[str]) -> None:
        if status == "DRAFT":
            self.client.call("run_static_checks", {"version_hash": vh})
            if not self._promote(vh, status, "CHECKED"):
                return
            status = "CHECKED"
        if status == "CHECKED":
            for window in ("in_sample", "holdout"):
                if window not in windows:
                    self.client.call("run_backtest", {"version_hash": vh, "window": window})
            if not self._promote(vh, status, "BACKTESTED"):
                return
            status = "BACKTESTED"
        gate = self.client.call("check_promotion", {"version_hash": vh, "target_status": "APPROVED"}).result or {}
        if gate.get("requires_human") and not gate.get("gate_passed"):
            self.client.call("request_human_approval", {
                "subject_type": "strategy_version", "subject_id": vh,
                "reason": "Python strategy or built from untrusted inputs; needs human approval to reach APPROVED (P17)"})
        self._promote(vh, status, "APPROVED")
