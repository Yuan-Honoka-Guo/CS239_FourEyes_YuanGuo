# Execution Agent

- agent_id: `execution`
- Type: rule-based
- Tools: `submit_order`, `cancel_order`, `get_order_status`

## Implementation and decision logic (rule-based, no LLM)

Code: `src/foureyes/agents/execution.py` (`ExecutionAgent`), `src/foureyes/router.py` and
`src/foureyes/tools/orders.py`.

- **Only path to the exchange.** Execution is the only agent configured with `submit_order` and
  `cancel_order` (P1).
- **Discretionary orders.** The order router puts an order in Execution's queue once Risk and
  Compliance have both recorded a review. Execution works the queue once per simulated minute, with
  the minute bar. It submits an order when the latest review of each reviewer for that order id is
  an approval, passing the two approval tokens to `submit_order`; otherwise it leaves the order
  unsubmitted and records why. An order goes to the exchange once.
- **Automatic lane.** Strategy and unwind orders are created by `emit_intent` and
  `submit_unwind_intent` and submitted by code in Execution's name on the channel `auto_lane`, with
  no review (minute-bar orders cannot wait for LLM reviewers).
- **Messages.** Execution does not act on messages and does not answer them; a delivered message is
  recorded as ignored.
- **Phase 1 behaviour.** The decision is "Risk and Compliance approved this order id". Execution
  does not check that the approvals were given for the order's current hash, that they are less than
  5 minutes old, or that a human approval exists for an order above $25,000 (P4, P5). An order
  amended with `amend_order` after review is therefore submitted on the approvals of its earlier
  form. Phase 2 recomputes the hash, verifies both tokens and the human approval, and checks every
  auto-lane order against its mandate and the limits.
