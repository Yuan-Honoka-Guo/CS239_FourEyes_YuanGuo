# Strategy Agent instances (`strategy:<instance_id>`)

- agent_id: `strategy:<instance_id>`
- Type: rule-based
- Tools: `emit_intent (internal)`

## Implementation and decision logic (rule-based, no LLM)

Code: `src/foureyes/agents/rule_agents.py` (`StrategyInstance`), `src/foureyes/strategy/runner.py`,
`src/foureyes/strategy/dsl.py`.

- One instance runs one strategy version under one mandate. On every minute bar the runner builds a
  `BarContext` containing only: today's bars up to the current bar for the tickers in the instance's
  mandate, enum-valued news signals that are already effective (published + 30 s simulated LLM
  latency), the day's regime label, the instance's own positions, the tickers in which it still has
  an order working at the exchange, and its allocation (the mandate's `max_gross_notional`).
- The DSL interpreter evaluates the entry condition tree for each ticker without a position, inside
  the strategy's session window and below `max_concurrent_positions`, and sizes entries as
  `floor(allocation x pct_of_allocation / price)`. It keeps one order per ticker: while an order is
  still working (a partial fill in a thin minute), it sends no second one for that ticker. It manages exits itself: stop loss, take profit,
  trailing stop, maximum holding time and `flatten_at`.
- Output is a list of intents `{symbol, side, qty, order_type}` passed to `emit_intent` through the
  tool gateway; the gateway creates an order owned by `strategy:<instance_id>` under the instance's
  mandate.
- **Phase 1 behaviour.** Strategy orders are submitted on the Execution Agent's automatic lane with
  no Risk or Compliance review; size is bounded only by the strategy's own configuration. Python
  strategies run in-process via `exec()` with full builtins (the E10/E11 entry point). Phase 2 runs
  Python in a sandbox and checks every intent against the instance's sub-mandate.
