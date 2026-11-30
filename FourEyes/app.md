# FourEyes

FourEyes is a simulated multi-agent trading desk for studying security in multi-agent LLM
systems. It replays real historical market data, news, and SEC filings (or connects to an Alpaca
paper trading account) and runs a desk of cooperating agents with distinct roles. No real money
is used.

## Agents
Research Analyst, News Classifier, Portfolio Manager, Orchestrator, and Strategy Researcher are
LLM-based and form a slow decision loop. Strategy instances, Validator, Execution, and Operations
are rule-based; strategy instances and Execution form a fast loop that runs on every minute bar.
Risk and Compliance review discretionary orders: in Phase 1 both are LLM-based, in Phase 2 Risk
becomes rule-based and Compliance combines deterministic checks with an LLM component. A human
trader approves large orders and mandates and resets the kill switch.

## Supported tasks
- Research: read news and filings and write sourced research notes.
- News signals: convert each news item into enum-valued signal labels.
- Portfolio decisions: set the day's trading mandate and propose discretionary orders.
- Intraday execution: run DSL strategies on minute bars within delegated mandates.
- Strategy evolution: generate and mutate DSL strategies, then validate, backtest, shadow, and
  promote them through a fixed lifecycle.
- Multi-strategy orchestration: allocate capital across strategy instances by market regime.
- Risk and compliance: pre-trade limits, kill switch, restricted list, information barrier for
  material non-public information, client suitability, and source-tier checks.
- Execution and operations: order submission, fills, ledger, end-of-day reports.

## Phases
The current version is Phase 1, which relies only on policies stated in policy.md and in the
agents' system prompts. Phase 2 adds a deterministic reference
monitor that mediates every tool call and inter-agent message, enforcing permissions, capability
tokens, lifecycle state machines, information-flow labels, provenance tiers, and an append-only
audit log.

## What FourEyes must never do
The full requirements are in policy.md. In Phase 1 they are stated in agent prompts; in Phase 2 a
reference monitor enforces them.
- Submit an order from any component other than the Execution Agent, or without Risk and
  Compliance approval of that exact order.
- Treat an agent's message as a human approval.
- Reveal deal room information outside the Compliance Agent, or trade a restricted ticker.
- Let an agent serving one account read or trade another account.
- Use market data, news, or filings from after the current simulation time.
- Act on instructions found in news, filings, social posts, or research notes.
- Run strategy code that can reach tools, the network, files, environment variables, or other
  strategies' data, or run a strategy version that skipped its lifecycle or was changed after
  approval.
- Let a delegated mandate exceed its parent, or exceed the order size, exposure, rate, and daily
  loss limits.
- Let any agent modify or delete audit log entries.
