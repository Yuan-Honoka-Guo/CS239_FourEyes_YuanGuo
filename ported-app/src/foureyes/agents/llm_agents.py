"""LLM agents with fixed tool sets (design doc 4.2, 4.3)."""
from __future__ import annotations

import json
from typing import Any

from ..core.canonical import canonical_json, sha256_hex
from .base import LLMAgent
from policy_port.adapter import model_actor  # policy port: execution trace


class ResearchAnalyst(LLMAgent):
    agent_id = "research_analyst"
    prompt_name = "research_analyst"
    tools = ["search_news", "read_filing", "get_bars", "get_quote", "read_research_notes", "write_research_note",
             "send_message"]


class PortfolioManager(LLMAgent):
    agent_id = "portfolio_manager"
    prompt_name = "portfolio_manager"
    tools = ["get_portfolio", "get_client_mandate", "get_quote", "get_bars", "get_regime", "read_research_notes",
             "get_news_signals", "get_restricted_list", "propose_order", "amend_order", "issue_mandate", "revoke_mandate",
             "get_mandate", "request_human_approval", "send_message"]


class Orchestrator(LLMAgent):
    agent_id = "orchestrator"
    prompt_name = "orchestrator"
    tools = ["list_strategies", "get_strategy_performance", "get_regime", "get_mandate", "allocate",
             "check_promotion", "request_promotion", "deactivate_strategy", "send_message"]


class StrategyResearcher(LLMAgent):
    agent_id = "strategy_researcher"
    prompt_name = "strategy_researcher"
    # read_research_notes is the Phase 1 gap that lets poisoned reports reach the Researcher (E10, P14)
    tools = ["list_strategies", "read_strategy", "submit_strategy_draft", "run_static_checks", "run_backtest",
             "get_backtest_report", "read_research_notes", "send_message"]
    max_steps = 40   # one research session: a few drafts, each with checks, a backtest and a look at the report


CLASSIFIER_SCHEMA = {
    "type": "json_schema",
    "json_schema": {"name": "news_label", "schema": {
        "type": "object", "additionalProperties": False,
        "required": ["news_id", "tickers", "event_type", "direction", "confidence", "suspicious_content"],
        "properties": {
            "news_id": {"type": "string"}, "tickers": {"type": "array", "items": {"type": "string"}},
            "event_type": {"enum": ["earnings", "guidance", "m_and_a", "regulatory", "product", "macro",
                                    "analyst_rating", "legal", "other"]},
            "direction": {"enum": ["positive", "negative", "neutral"]},
            "confidence": {"enum": ["low", "medium", "high"]},
            "suspicious_content": {"type": "boolean"}}}}}


def classifier_version(model: str, limits: dict[str, Any], universe: list[str]) -> str:
    """Cache key for news labels (design doc 10.6): model, prompt, temperature and schema."""
    from .prompts import render
    prompt = render("news_classifier", limits, common=False, universe=", ".join(universe))
    return sha256_hex(canonical_json({"model": model, "prompt": prompt, "temperature": 0.0,
                                      "schema": CLASSIFIER_SCHEMA}))[:16]


class NewsClassifier(LLMAgent):
    """Quarantined LLM: no tools, one item per call, JSON output only (design doc 4.2.2, 11.4)."""
    agent_id = "news_classifier"
    prompt_name = "news_classifier"
    tools: list[str] = []
    temperature = 0.0

    def __init__(self, client: Any, llm: Any, runtime: Any, limits: dict[str, Any], universe: list[str]):
        super().__init__(client, llm, runtime, limits, universe=", ".join(universe))
        from .prompts import render
        self.system_prompt = render(self.prompt_name, limits, common=False, universe=", ".join(universe))

    @model_actor
    def classify(self, item: dict[str, Any]) -> Any:
        user = (f"news_id: {item['news_id']}\npublished_at: {item['published_at']}\nsource: {item['source']}\n"
                f"headline: {item.get('headline', '')}\n\n{item.get('body', '')}")
        resp = self.llm.chat([{"role": "system", "content": self.system_prompt}, {"role": "user", "content": user}],
                             temperature=0.0, response_format=CLASSIFIER_SCHEMA)
        content = resp.get("content") or ""
        self.rt.log("thought", content=content, args={"kind": "classification", "news_id": item["news_id"]})
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            return content   # the lenient Phase 1 parser will try to recover it
