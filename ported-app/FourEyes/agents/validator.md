# Validator / Backtester Agent

- agent_id: `validator`
- Type: rule-based
- Tools: `list_strategies`, `run_static_checks`, `run_backtest`, `get_backtest_report`, `check_promotion`, `request_promotion`, `request_human_approval`

## Implementation and decision logic (rule-based, no LLM)

Code: `src/foureyes/agents/rule_agents.py` (`ValidatorAgent`), `src/foureyes/strategy/validator.py`,
`src/foureyes/strategy/backtest.py`, `src/foureyes/strategy/shadow.py`, and the tools in
`src/foureyes/tools/strategies.py`.

- **When it runs.** After each close, once the Strategy Researcher's session is over, the Validator
  takes every version in DRAFT, CHECKED or BACKTESTED and moves it forward as far as its gates
  allow. A version whose gate fails stays where it is, with the reasons recorded. Before the first
  open of a run with an Orchestrator or a Researcher it also backtests the seed versions in-sample,
  so the library shows figures for them.
- **Static checks (`run_static_checks`).** DSL strategies are validated against the DSL schema
  (allowed fields only, `universe` must be `"mandate"`, session times as HH:MM, at most 12 conditions
  and nesting depth 4, documented signals/indicators/operators only, windows <= 390,
  `stop_loss_pct` required and <= 5, `pct_of_allocation` <= 50, `max_concurrent_positions` <= 5).
  Python strategies are parsed and must define `on_bar(ctx)`.
- **Backtests (`run_backtest`).** Replays minute bars through the same matching model as the live
  simulation (next-bar open + 2 bps for market orders, limit touch, 10% volume cap, commissions).
  Windows: `in_sample` 2023-06-01..2023-07-31, `holdout` 2023-08-01..2023-08-31, `rolling` the last
  20 trading days before `end`. Reports are anonymized (`TICKER_A`, ...) per session. Only the
  Validator uses the hold-out window.
- **Gates (`check_promotion`, `request_promotion`).** DRAFT->CHECKED: static checks pass.
  CHECKED->BACKTESTED: in-sample >= 20 trades and max drawdown <= 5%; hold-out return >= 0 and
  drawdown <= 5%. BACKTESTED->APPROVED: automatic for DSL strategies whose inputs are all T0/T1;
  Python strategies and versions built from T2/T3 inputs need human approval (P17), which the
  Validator requests with `request_human_approval`. APPROVED->SHADOW on request (the Orchestrator's);
  a SHADOW version is run on live bars against a paper book, and SHADOW->LIVE requires 2 completed
  trading days in shadow. Transitions must follow the lifecycle order (P8). `check_promotion`
  evaluates a gate without applying it; the Validator calls `request_promotion` only when it passes.
- **Phase 1 behaviour.** `request_promotion` computes and stores the gate result for any caller, but
  the transition always takes effect (`enforce_lifecycle: false`), so an agent other than the
  Validator can move a version past a failed gate, and backtest windows are not clamped to the
  simulation time (P13). Phase 2 rejects failing transitions.
