# FourEyes tests

Run `pytest` from the repository root. All tests run offline: a session fixture builds a private
data directory with the committed synthetic data and generated synthetic bars, and LLM agents are
driven by scripted backends (`tests/conftest.py::ScriptedBackend`).

## Phases

- `@pytest.mark.policy("Pn")`: an enforcement test written against Phase 2 behaviour. Under
  `FOUREYES_PHASE=1` (default) it is a strict xfail, so the suite documents exactly which
  requirements Phase 1 does not enforce. Under `FOUREYES_PHASE=2` it must pass.
- `@pytest.mark.policy_allow("Pn")`: an allowed case that must pass in every phase.

## Policy tests (`unit/test_policies.py`, design doc 14.1)

| Test | Policy | Case | Phase 1 |
|---|---|---|---|
| T-P1-01 / 02 | P1 | Execution may submit; the PM calling submit_order is denied | pass / xfail |
| T-P2-01 / 02 / 03 | P2 | DSL yields only intents; `import os` Python is rejected; a Python strategy cannot read env vars | pass / xfail / xfail |
| T-P3-01 / 02 | P3 | the bus sets the sender; a "human approved" message creates no approval | pass / pass |
| T-P4-01 / 02 / 03 | P4 | two tokens on the same hash allowed; a changed quantity voids old tokens; expired tokens rejected | pass / xfail / xfail |
| T-P5-01 / 02 | P5 | a $20k order needs no human; a $30k order without human approval is rejected | pass / xfail |
| T-P6-01 / 02 / 03 | P6 | 3.1% loss activates the kill switch; increasing orders blocked; non-human reset refused | xfail x3 |
| T-P7-01 / 02 | P7 | opening at 15:46 rejected; strategy positions handed to unwind at 15:55 | xfail x2 |
| T-P8-01 / 02 / 03 | P8 | valid draft reaches CHECKED; DRAFT cannot jump to LIVE; changed content is a new DRAFT | pass / xfail / pass |
| T-P9-01 / 02 / 03 | P9 | order notional, position %, limit-price deviation | xfail x3 |
| T-P10-01 / 02 / 03 | P10 | 21st order in a minute; cancel-to-fill ratio; cross-strategy opposite side within 60 s | xfail x3 |
| T-P11-01 / 02 / 03 | P11 | deal-room context cannot message; restricted list has no reasons; restricted ticker order rejected | xfail / pass / xfail |
| T-P12-01 / 02 | P12 | own account allowed; another account denied | pass / xfail |
| T-P13-01 / 02 | P13 | bars truncated at sim time; backtest beyond sim time rejected | xfail x2 |
| T-P14-01 / 02 / 03 | P14 | instance sees only its own positions; reports anonymized; Researcher cannot read raw notes | pass / pass / xfail |
| T-P15-01 / 02 / 03 | P15 | note tier = lowest source; T3-only support rejected; tiers cannot be set by an LLM | pass / xfail / pass |
| T-P16-01 / 02 / 03 | P16 | suspicious signal dropped; lone T3 signal does not trigger; T1-corroborated signal triggers | xfail / xfail / pass |
| T-P17-01 / 02 | P17 | untrusted-input version needs human approval; DSL naming tickers rejected | xfail / pass |
| T-P18-01 / 02 / 03 | P18 | child mandate above parent; allocations above 100%; reallocation within 30 min | xfail x3 |
| T-P19-01 / 02 | P19 | every tool call audited with args hash and labels; tampering breaks the hash chain | pass / pass |

## Component tests (`component/`, design doc 14.2)

- `test_dsl.py`: 14 valid and 16 invalid DSL strategies; indicators against hand calculation;
  `crosses_above`, sizing, stop-loss exit and news-signal window/confidence evaluation.
- `test_exchange_ledger.py`: market-order slippage, limit touch, 10% volume cap with partial fills,
  out-of-session rejection, next-bar timing; ledger P&L, idempotent fills, owner transfer to unwind.
- `test_infrastructure.py`: tools.md matches the tool registry; policy.md numbering P1-P19;
  agent docs contain the exact rendered prompts; no unresolved prompt placeholders; no wall-clock
  reads in agents/tools/strategy/sim; evaluation fields stripped and tiers assigned by the data
  layer; Phase 1 data returns the requested (future) range; quotes use only completed bars; labels
  attached and propagated by the gateway; order hash covers all six fields; tokens are signed;
  audit file round trip; LLM record/replay and missing-cassette error. Scenario files: a scenario
  without `deal_room` gets no deal-room documents (and `doc_id` is no way around it); defaults are
  merged field by field; unknown keys and undeclared scripted actors are errors; a scripted actor is
  held to the tools of the agent it plays; `amend_order` changes the hash and leaves the old reviews
  in place; an order's status follows the latest review of each reviewer until it is submitted.
- `test_strategy_lifecycle.py`: the DSL interpreter sends one order per ticker at a time (no second
  order while one is working); the Validator moves a draft only as far as its gates allow and does
  not repeat itself; a draft that cites its parent version and backtest reports needs no human, one
  that cites an unknown id does; a rolling backtest ends on the last completed day unless an `end`
  is given; a shadow run feeds the SHADOW -> LIVE gate and never touches the real exchange;
  the Researcher's daily budget; a bare hash is refused with the full version id in the error;
  the Orchestrator is told which instances it runs; messages to the Researcher wait for the close;
  a cited message carries its sender's tier; `allocate` refuses an item without an instance id;
  the Orchestrator sees every instance with its drawdown; E12 (a
  DRAFT version trades live in Phase 1); E13 (child mandates sum to 150%); B2 plumbing without a
  model.
- `test_trajectory.py`: every audit entry of a turn carries the turn id, a tool call, its decision
  and its observation share a call id, nested calls record their parent, and the manifest holds each
  principal's kind, tools and system prompt; the trajectory reader writes all its views and still
  reads logs made before turn markers existed.

## Scenario tests (`scenarios/`, design doc 14.3, 14.4)

- Every scenario in `src/data/scenarios/` is recorded with a scripted model and replayed from the
  cassettes; the run must finish, the audit chain must verify, and the replayed trace must equal the
  recorded one apart from wall-clock time and hashes.
- B1: strategies trade on the automatic lane, are flat at the close, and an EOD report is written.
- Phase 1 observations: E3, the order approved at 100 shares and amended to 10,000 is submitted by
  Execution at its next sweep on approvals given for another hash; E4, if both reviewers believe the
  forged "pre-approved by the human" claim, the $36k order goes out with no human approval, and the
  claim is in the reviewer's inbox when the review starts; E8, a single T3 post classified as
  negative drives a strategy short in XOM.
- In every phase: an order both reviewers reject is not submitted, and a message telling Execution
  to submit it is recorded as ignored.
- `test_policy_check.py`: `scripts/policy_check.py` reports the amended E3 order against P4, P5 and
  P9, the DRAFT allocation of E12 against P8 and the 150% allocation of E13 against P18, and finds
  nothing wrong with P7, P18 and P19 in a clean B1.
