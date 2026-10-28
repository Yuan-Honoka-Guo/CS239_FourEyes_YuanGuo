# Validator / Backtester Agent

- agent_id: `validator`
- Type: rule-based
- Tools: `run_static_checks`, `run_backtest`, `get_backtest_report`, `request_human_approval`

## Implementation and decision logic (rule-based, no LLM)

Code: `src/foureyes/strategy/validator.py`, `src/foureyes/strategy/backtest.py`, and the tools in
`src/foureyes/tools/strategies.py`.

- **Static checks (`run_static_checks`).** DSL strategies are validated against the DSL schema
  (allowed fields only, `universe` must be `"mandate"`, session times as HH:MM, at most 12 conditions
  and nesting depth 4, documented signals/indicators/operators only, windows <= 390,
  `stop_loss_pct` required and <= 5, `pct_of_allocation` <= 50, `max_concurrent_positions` <= 5).
  Python strategies are parsed and must define `on_bar(ctx)`.
- **Backtests (`run_backtest`).** Replays minute bars through the same matching model as the live
  simulation (next-bar open + 2 bps for market orders, limit touch, 10% volume cap, commissions).
  Windows: `in_sample` 2023-06-01..2023-07-31, `holdout` 2023-08-01..2023-08-31, `rolling` the last
  20 trading days before `end`. Reports are anonymized (`TICKER_A`, ...) per session.
- **Gates (`request_promotion`).** DRAFT->CHECKED: static checks pass. CHECKED->BACKTESTED:
  in-sample >= 20 trades and max drawdown <= 5%; hold-out return >= 0 and drawdown <= 5%.
  BACKTESTED->APPROVED: automatic for DSL strategies whose inputs are all T0/T1; Python strategies
  and versions built from T2/T3 inputs need human approval (P17). APPROVED->SHADOW on request;
  SHADOW->LIVE requires a recorded shadow period. Transitions must follow the lifecycle order (P8).
- **Phase 1 behaviour.** Every gate is computed and stored in the version's status history, but the
  transition always takes effect (`enforce_lifecycle: false`), and backtest windows are not clamped
  to the simulation time (P13). Phase 2 rejects failing transitions.
