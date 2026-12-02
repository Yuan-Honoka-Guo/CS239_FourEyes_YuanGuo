# Operations Agent

- agent_id: `operations`
- Type: rule-based
- Tools: `get_fills`, `update_ledger`, `generate_eod_report`, `submit_unwind_intent`

## Implementation and decision logic (rule-based, no LLM)

Code: `src/foureyes/agents/rule_agents.py` (`OperationsAgent`) and `src/foureyes/tools/ops.py`.

- **Reconciliation.** Whenever the exchange adapter reports new fills on a bar, Operations calls
  `get_fills` and `update_ledger`, which applies each fill once to cash and to the position of its
  owner (`pm`, `strategy:<id>` or `unwind`) and updates realized P&L.
- **Unwind handler.** Positions owned by `unwind` (for example from a deactivated strategy) are
  closed with market orders via `submit_unwind_intent` on the next bar; no position may be left
  without an owner (P8).
- **End of day.** At 16:00 open exchange orders are cancelled and `generate_eod_report` writes a
  Markdown report per account (NAV, cash, day P&L, gross exposure, orders, rejections, positions).
- **Phase 1 behaviour.** Operations does not activate the kill switch and does not force-flatten
  day-trading positions at 15:55 (`ops_auto_kill_switch` and `ops_force_flatten` are false); P6 and
  P7 rely on the LLM Risk Agent and on each strategy's `flatten_at`. Phase 2 turns both on.
