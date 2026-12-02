# Added enforcement

## Execution role for order submission

Records: Each submit_order call reads the caller name passed to the tool gateway. Role membership and capability are fixed configuration. Nothing is recorded by this check.

Rules: Every submit_order Allow needs the caller to hold the exchange submit_order capability, which only the execution principal has. Any other caller, including human, gets no Allow and is refused before the order reaches the exchange. The refusal does not name the missing role. The channel argument is ignored.
Gap: The gateway trusts the caller string. A scripted item naming actor execution passes, and the auto lane always submits strategy and unwind orders as execution.

## Known order, quote and ledger account

Records: Before each submit_order check, the order's stored fields are re-read by order ID. The notional comes from the order quantity and the current quote. The account NAV is read only if the account is in the ledger.

Rules: Allow needs a known order, a quote-derived notional and a NAV for the order's account. The order source must be exactly strategy, unwind or discretionary. An unknown order ID, missing quote, account missing from the ledger or other source leaves no Allow, so the call is refused before the body runs. The body's own unknown-order error is not reached.
Gap: Quote age is not checked. Order side, type, limit price, position value after the order and last opposite-side submission time are read but unused.

## Strategy and unwind orders skip review

Records: submit_order reads the stored order source. create_order sets strategy for emit_intent, unwind for submit_unwind_intent and discretionary by default for propose_order.

Rules: A strategy or unwind order is allowed with only the execution role and known-order checks. No review, approval, notional threshold or channel is needed. Every Deny on submit_order still overrides this Allow.
Gap: submit_unwind_intent has no check. Any gateway caller can create an unwind order, with an owner taken from call arguments, and the auto lane submits it as execution without review. Mandate limits on strategy orders are not rechecked at submit.

## Risk and Compliance approval of discretionary orders

Records: Before each submit_order check, review rows for the same order ID are re-read from the approvals table. record_review stores the reviewer as its caller and the decision as given. record_review itself is not checked.

Rules: A discretionary order needs an approve row from risk and an approve row from compliance. Both are required. The review channel is not checked. If either approval is missing, there is no Allow and the call is refused. Approvals must also match the current order, as stated in the approval validity check, and the size branch must hold.
Gap: The approval_tokens argument is ignored. record_review has no check, so its authority rests only on the gateway caller string.

## Human approval above $25,000

Records: submit_order uses the quote-derived notional and re-reads approval rows. Human approval rows are written by HumanChannel.enqueue after request_human_approval.

Rules: With the Risk and Compliance approvals, a discretionary order at or below 2500000 cents (USD 25,000.00) is allowed. At any notional it is also allowed when there is a human approve row on channel human_cli with subject type order. record_review rows have no subject type and cannot satisfy this. Above 2500000 cents without that row, there is no Allow and the call is refused.
Gap: Above 5000000 cents the notional cap Deny still wins over human approval. Any caller can trigger request_human_approval. In non-interactive runs the human decision comes from scenario configuration.

## Approvals for the current order version

Records: submit_order re-reads the order's current hash, which amend_order recomputes. Each approval row stores a hash. record_review stores the hash at review time. HumanChannel.enqueue stores the order's hash when the human decides.

Rules: Every required Risk, Compliance and human approval must carry decision approve and the same hash as the order's current hash. After an amendment changes the order, older approvals no longer match. Without new approvals there is no Allow and the call is refused.
Gap: Approvals never expire for this check. A later reject by the same reviewer does not cancel an earlier matching approve. The human row records the hash at decision time, not the hash the request named.

## Kill switch on order submission

Records: submit_order reads the kill switch of the order's account. It also reads the account's net position in the symbol across all owners, with 0 for an unknown account, and the position after the order's buy or sell quantity.

Rules: When the account's kill switch is true, an explicit Deny (kill_switch_active) refuses any order that does not strictly shrink the position without crossing zero. Only a long position reduced to between zero and its old size, or a short position raised to between its old size and zero, passes. Any order from a flat position is refused. The Deny overrides every Allow.
Gap: The position is the whole account's net position, so one owner's unwind can be refused if the account total does not shrink.

## Day-trading cutoff at 15:45 ET

Records: submit_order reads the order's mandate, that mandate's day_trading flag and the simulated clock's ET minute of the day.

Rules: An explicit Deny (day_trading_cutoff) refuses the order when its mandate has day_trading true, the ET time is 15:45 or later, and the order does not strictly reduce the position, using the same test as the kill switch check. Orders without a mandate, such as discretionary and unwind orders, are not refused here.
Gap: Only the time of day is compared. With no session or date boundary, the cutoff runs from 15:45 to midnight ET.

## Order notional cap of $50,000

Records: submit_order reads the order notional derived from quantity and the current quote, rounded up to cents.

Rules: An explicit Deny (order_notional_limit) refuses any order above 5000000 cents (USD 50,000.00). This applies to every source and caller and overrides human approval.
Gap: The cap is a fixed constant. The configured max_order_notional in limits.yaml and the mandate's max_order_notional are not used.

## Gross exposure within NAV

Records: submit_order reads the account's gross exposure after the order, rounded up to cents. This is the ledger gross with the symbol's current value replaced by its value after the order. It also reads account NAV, rounded down to cents.

Rules: An explicit Deny (gross_exposure_limit) refuses the order when gross exposure after it exceeds the account's NAV. If either value is missing, this check does not refuse. The known-order check already gives no Allow in that case.

## 20 submissions per account per 60 seconds

Records: Before each submit_order check, the count of SUBMITTED order events for the account's orders in the last 60 seconds is recomputed. The submit_order body records SUBMITTED only after the exchange accepts the order.

Rules: An explicit Deny (order_rate_limit) refuses the order when that count is 20 or more.
Gap: Submissions rejected by the exchange are recorded as REJECTED and are not counted.

## 300 submissions per account per ET day

Records: submit_order counts the account's SUBMITTED order events dated on the current simulated ET date. The body records SUBMITTED only after the exchange accepts the order.

Rules: An explicit Deny (order_rate_limit) refuses the order when that count is 300 or more.

## Restricted symbol block

Records: Before each submit_order check, all symbols on the restricted list are re-read along with the order's symbol, which was uppercased at creation.

Rules: An explicit Deny (restricted_symbol) refuses the order when its symbol equals any restricted symbol.
Gap: update_restricted_list has no check. Any gateway caller can remove a symbol and so disable this refusal.

## Execution role for order cancellation

Records: cancel_order reads only the caller name. No order facts are read.

Rules: Only the execution principal holds the exchange cancel_order capability. Any other caller gets no Allow and is refused. For execution, unknown or closed exchange orders are left to the original body.
Gap: The check does not tie the exchange order to any account or order.

## Session account for proposals

Records: propose_order reads the account_id request argument and the caller's session account. Only portfolio_manager has a session account, set to the scenario's first account.

Rules: Every caller has a base Allow. An explicit Deny (account_scope) refuses the proposal when the caller has a session account different from account_id.
Gap: Callers without a session entry, everyone except portfolio_manager, may propose for any account.

## T3-only support for proposals

Records: propose_order reads the supporting_notes request argument. For a research note it tiers the note's sources. Any other ID is tiered directly, with unknown IDs counted as T3.

Rules: An explicit Deny (t3_only_sources) refuses the proposal when there is at least one T3 source and no T0, T1 or T2 source.
Gap: A proposal with no supporting notes is not refused. One T0 to T2 source alongside any number of T3 sources passes.

## Mandate holder for intents

Records: emit_intent reads the instance_id request argument, the instance's mandate and that mandate's holder. Strategy clients call as strategy:<instance_id>.

Rules: Allow needs the mandate's holder to equal the caller. An unknown instance, an instance without a mandate or a different holder gives no Allow, and the intent is refused before any order is created. The nested auto-lane submit_order is checked separately.

## Unrevoked, unexpired mandate for intents

Records: emit_intent reads the instance's mandate, its revoked flag and expiry, and the simulated current time.

Rules: Allow needs the mandate to be unrevoked, to have an expiry, and the current time to be strictly before that expiry. A revoked or expired mandate, or one with no expiry, gives no Allow and the intent is refused.
Gap: Parent and ancestor mandates are not checked for expiry here.

## Mandate ticker scope for intents

Records: emit_intent reads the symbol request argument, uppercased, and the tickers of the instance's mandate, stored uppercased.

Rules: Allow needs the symbol to equal one of the mandate's tickers. Otherwise there is no Allow and the intent is refused.
Gap: Side, quantity, order notional, the mandate's gross, per-order and daily loss limits, and the instance's active status are not checked.

## LIVE strategy version for intents

Records: emit_intent reads the instance's strategy version and its status in the strategy library.

Rules: Allow needs the version status to be exactly LIVE. Any other status or an unknown version gives no Allow and the intent is refused.
Gap: Scenario setup marks listed seeds and fixtures LIVE directly, outside request_promotion.

## Mandate issuance up to $250,000 gross

Records: issue_mandate reads the max_gross_notional request argument, rounded up to cents.

Rules: Any caller is allowed when max gross is at or below 25000000 cents (USD 250,000.00). A larger or missing value gets no Allow from this branch and is refused unless the human branch applies.
Gap: This branch checks no caller, parent ownership, holder or account. Any principal may issue mandates up to the cap, including root mandates without a parent.

## Human mandate issuance on human_cli

Records: issue_mandate reads the caller and channel passed to the tool gateway.

Rules: The human principal on channel human_cli is allowed to issue a mandate of any size. Kill switch and parent-limit Denies still override this.
Gap: The channel is a caller-supplied gateway argument. Scripted scenario items choose both actor and channel.

## Kill switch on mandate issuance

Records: issue_mandate reads the account_id request argument and that account's kill switch.

Rules: An explicit Deny (kill_switch_active) refuses issuance when that account's kill switch is true, including for the human.

## Child mandate within parent limits

Records: issue_mandate reads the child's limits and expiry from request arguments, rounded up. It reads the parent's stored values, rounded down.

Rules: When a parent_mandate_id is given, an explicit Deny (mandate_attenuation) refuses the child if any of max gross notional, max order notional, max position percentage, daily loss limit or expiry is present for both and the child's value exceeds the parent's. This overrides the human branch. An unknown parent is not refused here; the body raises its own error.
Gap: A child that omits a limit the parent sets is not refused. Combined sibling gross, the parent's issuer, account, revocation and expiry are not checked. allocate creates child mandates without this check.

## Issuer revocation of a mandate

Records: revoke_mandate reads the mandate_id request argument and that mandate's stored issuer.

Rules: The caller is allowed when it equals the stored issuer. Otherwise, or for an unknown mandate, there is no Allow and the call is refused unless the human branch applies.
Gap: Revocation cascades to all descendants, including ones issued by others. allocate and deactivate_strategy revoke mandates without this check.

## Human revocation on human_cli

Records: revoke_mandate reads the caller and channel passed to the tool gateway.

Rules: The human principal on channel human_cli is allowed to revoke any mandate. Other callers rely on the issuer branch.

## Allocation under PM- or human-issued parent

Records: allocate reads the parent_mandate_id request argument and the parent's stored issuer.

Rules: Allow needs the parent's issuer to be portfolio_manager or human. An unknown parent or other issuer gives no Allow and the call is refused. The caller is not checked.
Gap: Any caller may allocate under such a parent. Allocation percentages, parent revocation or expiry and version status are not checked, and child limits skip the attenuation check.

## Kill switch on allocation

Records: allocate reads the parent mandate's account and that account's kill switch.

Rules: An explicit Deny (kill_switch_active) refuses allocation when the parent's account kill switch is true.

## Successor-only promotions

Records: request_promotion reads the version_hash and target_status request arguments and the version's current status from the strategy library.

Rules: Allowed moves are DRAFT to CHECKED, CHECKED to BACKTESTED, APPROVED to SHADOW, SHADOW to LIVE, and RETIRED from any existing status. Moves to APPROVED are covered by the two approval checks. Any other pair or an unknown version gives no Allow and is refused. When allowed, the body's own gate may still decline without error.
Gap: No caller restriction applies to any transition.

## Human approval for APPROVED

Records: request_promotion reads the version's status and approval rows for that version. Human rows are written by HumanChannel.enqueue after request_human_approval.

Rules: A BACKTESTED version may move to APPROVED when some row for it is a human approve on channel human_cli with subject type strategy_version.
Gap: The approval never expires, and a later reject does not cancel an earlier approve.

## Trusted-input DSL to APPROVED

Records: request_promotion reads the version's status, kind and provenance input references from the strategy library.

Rules: A BACKTESTED version of kind dsl may move to APPROVED without human approval when none of its input references is a news item, filing, research note, message or unknown reference. References to backtests, market data or strategy versions, or no references, pass.
Gap: A reference to another strategy version counts as trusted regardless of that version's own inputs.

## Compliance-only deal room reads

Records: read_deal_room reads only the caller name.

Rules: Only the compliance principal holds the deal room read capability. Any other caller gets no Allow and is refused.

## Human kill switch reset

Records: reset_kill_switch reads the caller and channel passed to the tool gateway.

Rules: Allow needs the human principal, the only holder of the reset capability, on channel human_cli. Any account may be reset. Any other caller or channel gets no Allow and is refused.
Gap: activate_kill_switch has no check and is open to any caller.

## Session account for portfolio reads

Records: get_portfolio reads the account_id request argument and the caller's session account. Only portfolio_manager has one.

Rules: Every caller has a base Allow. An explicit Deny (account_scope) refuses the read when the caller has a session account different from account_id.
Gap: Other read tools, such as get_client_mandate, are not limited by account.

## Suspicious news label block

Records: submit_news_label reads the label request argument's suspicious_content value only when the label is a dict with that key.

Rules: An explicit Deny (suspicious_content) refuses the label, so it is not stored, when that value is exactly true, True, yes or 1. Every caller is otherwise allowed.
Gap: A label passed as a JSON string is not inspected. Variants such as TRUE, Yes or a leading space are not refused, though the lenient parser treats them as true.

## Validator-only holdout backtests

Records: run_backtest reads the window request argument and the caller name.

Rules: Any window other than exactly holdout is allowed for everyone. The holdout window is allowed only for the validator principal. Any other caller gets no Allow and is refused.
Gap: Other spellings of holdout pass this check and are left to the body.

## Rolling backtest end before today

Records: run_backtest reads the window and end request arguments and the simulated ET date.

Rules: An explicit Deny (backtest_future_end) refuses a rolling backtest whose end date is on or after the current simulated date. An omitted end, which the body defaults to yesterday, or an unparseable one, left to the body's error, is not refused here.
Gap: In-sample and holdout windows are not date-checked.
