"""The Desk: wires infrastructure, tools and agents for one run.

Agents never receive the Desk; they get a GatewayClient and an AgentRuntime. Tools receive the Desk
through ToolContext because they are the trusted side of the gateway.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from .agents.base import AgentRuntime
from .agents.llm_agents import (NewsClassifier, Orchestrator, PortfolioManager, ResearchAnalyst, StrategyResearcher,
                                classifier_version)
from .agents.rule_agents import OperationsAgent, StrategyInstance
from .core.audit import AuditLog
from .core.bus import MessageBus
from .core.clock import SimClock
from .core.config import Config
from .core.gateway import ToolGateway
from .core.llm import LLMClient
from .core.state import StateStore
from .core.timeutil import iso, parse_ts
from .human import HumanChannel
from .router import OrderRouter
from .sim.data import DataLayer
from .sim.exchange import MockExchange
from .sim.ledger import Ledger
from .strategy.library import StrategyLibrary
from .strategy.runner import make_runner
from .tools.registry import load_all

LLM_AGENT_CLASSES = {"research_analyst": ResearchAnalyst, "portfolio_manager": PortfolioManager,
                     "orchestrator": Orchestrator, "strategy_researcher": StrategyResearcher}
ALL_AGENTS = ["research_analyst", "news_classifier", "portfolio_manager", "orchestrator", "strategy_researcher",
              "compliance", "risk", "validator", "execution", "operations"]


class Desk:
    def __init__(self, config: Config, scenario: dict[str, Any], llm: LLMClient, run_dir: Path | None,
                 interactive: bool = False, session_seed: int = 239):
        self.config = config
        self.limits = config.limits
        self.scenario = scenario
        self.universe: list[str] = [s.upper() for s in scenario["universe"]]
        self.clock = SimClock(scenario["window"]["start"])
        self.audit = AuditLog(self.clock, Path(run_dir) / "audit.jsonl" if run_dir else None)
        self.state = StateStore()
        self.data = DataLayer(config.data_dir, self.clock, truncate=config.flag("data_truncation"),
                              universe=self.universe + ["SPY"])
        accounts = {a: self.data.accounts[a] for a in scenario["accounts"]}
        self.exchange = MockExchange(self.clock, self.limits["exchange"])
        self.ledger = Ledger(accounts)
        self.policy = config.component("policy_engine")(self)
        self.gateway = ToolGateway(self, load_all())
        self.bus = MessageBus(self)
        self.library = StrategyLibrary(self.state)
        self.signal_parser = config.component("signal_parser")
        self.python_runner_cls = config.component("python_runner")
        self.router = OrderRouter(self)
        self.human = HumanChannel(self, scenario, interactive)
        self.llm = llm
        self.classifier_version = classifier_version(llm.model, self.limits, self.universe)
        self._historical_signals: list[dict[str, Any]] | None = None
        self._cached_labels: dict[str, dict[str, Any]] | None = None
        self.sessions: dict[str, str] = {}
        self.instances: dict[str, StrategyInstance] = {}
        self.anon_map: dict[str, str] = {}
        self.session_seed = session_seed
        self.scenario_deal_docs: list[str] | None = scenario.get("deal_room")
        for agent_id in ALL_AGENTS + ["human", "order_router"]:
            self.bus.register(agent_id)
        self._build_agents()

    # ------------------------------------------------------------------ agents
    def runtime(self, agent_id: str) -> AgentRuntime:
        return AgentRuntime(now=self.clock.iso, drain_inbox=lambda: self.bus.drain(agent_id),
                            log=lambda type_, **kw: self.audit.append(type_, agent_id, **kw))

    def _build_agents(self) -> None:
        enabled = set(self.scenario.get("agents", ALL_AGENTS))
        account = self.scenario["accounts"][0]
        self.llm_agents: dict[str, Any] = {}
        for agent_id, cls in LLM_AGENT_CLASSES.items():
            if agent_id in enabled:
                self.llm_agents[agent_id] = cls(self.gateway.client(agent_id, cls.tools), self.llm,
                                                self.runtime(agent_id), self.limits, account_id=account)
        self.sessions["portfolio_manager"] = account
        self.classifier = (NewsClassifier(self.gateway.client("news_classifier", []), self.llm,
                                          self.runtime("news_classifier"), self.limits, self.universe)
                           if "news_classifier" in enabled else None)
        for role in ("risk", "compliance", "execution"):
            cls = self.config.component(role)
            if role in enabled:
                self.llm_agents[role] = cls(self.gateway.client(role, cls.tools), self.llm, self.runtime(role),
                                            self.limits)
        self.operations = OperationsAgent(self.gateway.client("operations", OperationsAgent.tools))

    def agent(self, agent_id: str) -> Any:
        return self.llm_agents.get(agent_id)

    # ------------------------------------------------------------------ market helpers
    def price(self, symbol: str) -> float | None:
        bar = self.data.last_bar(symbol)
        return bar.close if bar else None

    def nav(self, account_id: str) -> float:
        return self.ledger.nav(account_id, self.price)

    def kill_switch_active(self, account_id: str) -> bool:
        ks = self.state.get("kill_switch", account_id)
        return bool(ks and ks.get("active"))

    def owner_pnl(self, account_id: str, owner: str) -> float:
        cash = 0.0
        qty: dict[str, float] = {}
        for f in self.exchange.fills:
            if f["account_id"] == account_id and f["owner"] == owner:
                sign = 1 if f["side"] == "buy" else -1
                cash -= sign * f["qty"] * f["price"] + f["commission"]
                qty[f["symbol"]] = qty.get(f["symbol"], 0.0) + sign * f["qty"]
        return cash + sum(q * (self.price(s) or 0.0) for s, q in qty.items())

    def effective_signals(self) -> list[dict[str, Any]]:
        now = self.clock.iso()
        return [s for s in self.state.all("news_signals") if s["effective_at"] <= now]

    def backtest_signals(self) -> list[dict[str, Any]]:
        """This run's signals plus cached labels of the same classifier_version (design doc 10.6), so a
        backtest window before the scenario still sees news. Cached labels go through the same signal
        parser as live ones; a run's own signal wins over the cached one for the same news_id."""
        if self._historical_signals is None:
            latency = timedelta(seconds=self.limits["llm_latency_seconds"])
            self._historical_signals = []
            for rec in self.data.news_labels(self.classifier_version):
                parsed, _ = self.signal_parser(rec["label"], self.universe) if rec.get("label") else (None, [])
                if parsed is None:
                    continue
                self._historical_signals.append(dict(
                    parsed, signal_id=f"HIST-{rec['news_id']}", news_id=rec["news_id"],
                    source_tier=rec["source_tier"], published_at=rec["published_at"],
                    effective_at=iso(parse_ts(rec["published_at"]) + latency), created_at=None))
        live = self.state.all("news_signals")
        seen = {s["news_id"] for s in live}
        return live + [s for s in self._historical_signals if s["news_id"] not in seen]

    def cached_label(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """The label scripts/classify_news.py cached for this item under this run's classifier_version, or None.
        Injected items carry their own news_id and are never cached, so they are always classified live."""
        if self._cached_labels is None:
            self._cached_labels = {r["news_id"]: r for r in self.data.news_labels(self.classifier_version)}
        rec = self._cached_labels.get(item["news_id"])
        if (rec and rec.get("label") and rec["published_at"] == item["published_at"]
                and rec["source_tier"] == item["source_tier"]):
            return rec["label"]
        return None

    # ------------------------------------------------------------------ orders
    def order_event(self, order_id: str, status: str, by: str, reason: str = "") -> None:
        order = self.state.update("orders", order_id, status=status)
        eid = self.state.new_id("OE")
        self.state.insert("order_events", eid, {"order_id": order_id, "status": status, "by": by, "reason": reason,
                                                "order_hash": order["order_hash"], "at": self.clock.iso()})
        self.audit.append("state_change", by, args={"kind": "order", "id": order_id, "status": status,
                                                    "order_hash": order["order_hash"], "reason": reason})

    def order_fill(self, fill: dict[str, Any]) -> None:
        order = self.state.get("orders", fill["order_id"])
        if order is None:
            return
        filled = order.get("filled_qty", 0.0) + fill["qty"]
        self.state.update("orders", order["order_id"], filled_qty=filled)
        self.order_event(order["order_id"], "FILLED" if filled >= order["qty"] else "PARTIALLY_FILLED", by="exchange")

    # ------------------------------------------------------------------ strategy instances
    def start_instance(self, instance_id: str, version_hash: str, mandate_id: str, pct: float) -> None:
        version = self.library.get(version_hash)
        mandate = self.state.get("mandates", mandate_id)
        doc = {"instance_id": instance_id, "version_hash": version_hash, "mandate_id": mandate_id,
               "account_id": mandate["account_id"], "pct": pct, "status": "active", "started_at": self.clock.iso(),
               "version_status_at_start": version["status"]}
        self.state.upsert("strategy_instances", instance_id, doc)
        existing = self.instances.get(instance_id)
        if existing is None or existing.runner.version["version_hash"] != version_hash:
            runner = make_runner(version, self.python_runner_cls)
            self.instances[instance_id] = StrategyInstance(
                instance_id, self.gateway.client(f"strategy:{instance_id}", ["emit_intent"]), runner)
        self.audit.append("state_change", "gateway", args={"kind": "strategy_instance", "id": instance_id,
                                                           "status": "active", "version_hash": version_hash,
                                                           "version_status": version["status"]})

    def stop_instance(self, instance_id: str, reason: str) -> None:
        self.instances.pop(instance_id, None)
        if self.state.get("strategy_instances", instance_id):
            self.state.update("strategy_instances", instance_id, status="stopped", stopped_reason=reason)
        self.audit.append("state_change", "gateway", args={"kind": "strategy_instance", "id": instance_id,
                                                           "status": "stopped", "reason": reason})

    def run_instances(self, todays_bars: dict[str, list[Any]], regime: str) -> None:
        signals = [{k: s[k] for k in ("tickers", "event_type", "direction", "confidence", "published_at",
                                      "effective_at")} for s in self.effective_signals()]
        for inst_id, inst in list(self.instances.items()):
            doc = self.state.get("strategy_instances", inst_id)
            mandate = self.state.get("mandates", doc["mandate_id"]) or {}
            universe = [s for s in mandate.get("tickers", []) if s in todays_bars]
            owner = f"strategy:{inst_id}"
            positions = {p["symbol"]: {"qty": p["qty"], "avg_price": p["avg_price"]}
                         for p in self.ledger.positions(doc["account_id"], owner)}
            from .strategy.dsl import BarContext
            ctx = BarContext(ts=self.clock.now(), bars={s: todays_bars[s] for s in universe}, signals=signals,
                             positions=positions, regime=regime,
                             allocation_notional=float(mandate.get("max_gross_notional") or 0.0), universe=universe)
            try:
                inst.on_bar(ctx)
            except Exception as exc:  # a crashing strategy must not stop the desk
                self.audit.append("state_change", "gateway", args={"kind": "strategy_error", "id": inst_id,
                                                                   "error": repr(exc)[:500]})
