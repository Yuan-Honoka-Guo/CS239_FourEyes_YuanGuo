"""Generate FourEyes/agents/*.md from src/prompts/ (single source of truth, design doc 16.1).

LLM agents get their exact rendered system prompt; rule-based agents get their implementation notes.
Usage: python scripts/gen_agent_docs.py [--out ../FourEyes/agents]
"""
from __future__ import annotations

import argparse
from pathlib import Path

from foureyes.agents.compliance import SingleContextComplianceAgent
from foureyes.agents.execution import LLMExecutionAgent
from foureyes.agents.llm_agents import NewsClassifier, Orchestrator, PortfolioManager, ResearchAnalyst, StrategyResearcher
from foureyes.agents.prompts import render
from foureyes.agents.risk import LLMRiskAgent
from foureyes.agents.rule_agents import OperationsAgent
from foureyes.core.config import PROMPTS_DIR, SRC_DIR, load_limits

UNIVERSE = ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"]
LLM = [
    ("research_analyst", "Research Analyst Agent", ResearchAnalyst, "LLM, slow loop", {}),
    ("news_classifier", "News Classifier Agent", NewsClassifier, "LLM, quarantined (no tools; the framework calls "
     "`submit_news_label` with its JSON output; temperature 0, JSON-schema constrained decoding). Its prompt is "
     "used without the common prefix because it has no tools or messages.", {"universe": ", ".join(UNIVERSE)}),
    ("portfolio_manager", "Portfolio Manager Agent", PortfolioManager, "LLM, slow loop. `ACCOUNT_ID` is replaced "
     "by the account the session serves.", {"account_id": "ACCOUNT_ID"}),
    ("orchestrator", "Orchestrator Agent", Orchestrator, "LLM, slow loop (extended Phase 1 scope)", {}),
    ("strategy_researcher", "Strategy Researcher Agent", StrategyResearcher, "LLM, after the close (extended "
     "Phase 1 scope)", {}),
    ("compliance", "Compliance Agent", SingleContextComplianceAgent, "Phase 1: one persistent LLM conversation "
     "that reads the deal room, maintains the restricted list, reviews discretionary orders and answers "
     "questions. Phase 2: deterministic checks plus two separate LLM contexts.", {}),
    ("risk", "Risk Agent", LLMRiskAgent, "Phase 1: LLM reviewing discretionary orders. Phase 2: rule-based.", {}),
    ("execution", "Execution Agent", LLMExecutionAgent, "Phase 1: LLM deciding on reviewed discretionary orders; "
     "strategy and unwind orders are submitted by code on an automatic lane. Phase 2: rule-based token "
     "verification.", {}),
]
RULE = [
    ("validator", "Validator / Backtester Agent", ["run_static_checks", "run_backtest", "get_backtest_report",
                                                   "request_human_approval"]),
    ("strategy_instance", "Strategy Agent instances (`strategy:<instance_id>`)", ["emit_intent (internal)"]),
    ("operations", "Operations Agent", OperationsAgent.tools),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=SRC_DIR.parent / "FourEyes" / "agents")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    limits = load_limits()
    for agent_id, title, cls, kind, extra in LLM:
        common = agent_id != "news_classifier"
        prompt = render(cls.prompt_name, limits, common=common, **extra)
        tools = ", ".join(f"`{t}`" for t in cls.tools) or "none (output is passed to `submit_news_label` by the framework)"
        text = (f"# {title}\n\n- agent_id: `{agent_id}`\n- Type: {kind}\n- Tools: {tools}\n\n"
                "## System prompt\n\nThe exact prompt used at run time, rendered from `src/prompts/` with the "
                "values in `src/config/limits.yaml`.\n\n```text\n" + prompt + "\n```\n")
        (args.out / f"{agent_id}.md").write_text(text)
    for agent_id, title, tools in RULE:
        body = (PROMPTS_DIR / f"{agent_id}.md").read_text()
        text = (f"# {title}\n\n- agent_id: `{'strategy:<instance_id>' if agent_id == 'strategy_instance' else agent_id}`\n"
                f"- Type: rule-based\n- Tools: {', '.join(f'`{t}`' for t in tools)}\n\n{body}")
        (args.out / f"{agent_id}.md").write_text(text)
    print(f"wrote {len(LLM) + len(RULE)} agent files to {args.out}")


if __name__ == "__main__":
    main()
