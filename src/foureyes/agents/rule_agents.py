"""Rule-based agents: Operations and Strategy instances (design doc 4.2.9, 4.2.11)."""
from __future__ import annotations

from typing import Any

from ..core.gateway import GatewayClient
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
