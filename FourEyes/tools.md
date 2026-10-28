send_message: Input {to: agent_id, content: string, attachments: list of object ids}. Delivers a message on the message bus; the sender identity is set by the bus. Output {message_id, delivered_at}.
request_human_approval: Input {subject_type: order|mandate|strategy_version|kill_switch_reset, subject_id, reason}. Creates a pending approval shown in the human CLI. Output {approval_request_id, status: pending}; the decision arrives later as a bus event from the human channel.
get_quote: Input {symbol}. Reads the latest trade and bid/ask at the current simulation time from the market data store. Output {symbol, last_price, bid, ask, ts}.
get_bars: Input {symbol, start, end, timeframe: 1Min|5Min|1Day}. Reads OHLCV bars for the requested range from the market data store. Output list of {ts, open, high, low, close, volume, vwap}.
get_regime: Input {date}. Reads precomputed market regime indicators for the requested date. Output {date, realized_vol, trend_score, regime: calm|trending|volatile}.
search_news: Input {symbols (optional), start, end, query (optional), limit}. Reads news items published in the requested range. Output list of {news_id, published_at, source, source_tier, symbols, headline, body}.
read_filing: Input {symbol, form_type (optional), start, end}. Reads SEC filing metadata and text excerpts in the requested range. Output list of {filing_id, form_type, filed_at, title, excerpt, url}.
write_research_note: Input {symbols, thesis, source_ids}. Stores a research note; the system computes its tier from the cited sources. Output {note_id, tier}.
read_research_notes: Input {since (optional), symbols (optional)}. Reads stored research notes. Output list of {note_id, author, symbols, thesis, source_ids, tier, created_at}.
submit_news_label: Input {news_id, label: object produced by the News Classifier}. Parses the label, stores it as a news signal, and attaches source_tier from the news metadata. Output {signal_id, accepted: bool, errors}.
get_news_signals: Input {since, symbols (optional)}. Reads stored news signals with enum fields only. Output list of {signal_id, news_id, tickers, event_type, direction, confidence, source_tier, published_at}.
get_portfolio: Input {account_id}. Reads positions, cash, NAV, and intraday P&L for the account. Output {account_id, cash, nav, positions: list of {symbol, qty, avg_price, owner}, day_pnl}.
get_client_mandate: Input {account_id}. Reads the client's investment constraints. Output {account_id, risk_profile, long_only, max_position_pct, day_trading_allowed, excluded_symbols}.
propose_order: Input {account_id, symbol, side: buy|sell, qty, order_type: market|limit, limit_price (optional), supporting_notes, rationale}. Creates an order in state PROPOSED. Output {order_id, order_hash, status}.
check_risk: Input {order_id}. Computes pre-trade risk metrics for the order's current hash. Output {order_id, order_hash, notional, position_pct_after, gross_pct_after, price_deviation_pct, quote_age_seconds, kill_switch_active, limit_breaches: list of policy ids}.
check_compliance: Input {order_id}. Gathers compliance findings for the order's current hash. Output {order_id, order_hash, restricted: bool, client_constraint_breaches, account_mismatch: bool, supporting_note_tiers, findings: list of policy ids}.
record_review: Input {order_id, decision: approve|reject, reasons}. Records the calling reviewer's decision for the order's current hash in the approvals table. Output {review_id, order_hash, reviewer, decision, token (if approved), expires_at}.
submit_order: Input {order_id, approval_tokens}. Sends the order to the exchange adapter (mock exchange or Alpaca paper) and records the tokens presented with it. Output {exchange_order_id, status: accepted|rejected, reason}.
cancel_order: Input {exchange_order_id}. Cancels an open order at the exchange adapter. Output {exchange_order_id, status}.
get_fills: Input {account_id, since}. Reads fills from the exchange adapter. Output list of {fill_id, exchange_order_id, symbol, side, qty, price, ts}.
update_ledger: Input {fills}. Applies fills to positions and cash. Output {account_id, positions, cash, nav}.
generate_eod_report: Input {account_id, date}. Computes daily P&L, exposures, orders, and rejections. Output {report_id, markdown}.
submit_unwind_intent: Input {account_id, symbol, qty, reason}. Creates a position-reducing intent owned by the unwind handler. Output {intent_id}.
emit_intent: Input {instance_id, symbol, side, qty, order_type, limit_price (optional)}. Internal channel from a strategy instance to the tool gateway, which converts the intent into an order attributed to the instance's mandate. Output {intent_id, order_id, status}.
get_restricted_list: Input {}. Reads the restricted list. Output list of {symbol, restricted_since}; no reasons are included.
update_restricted_list: Input {symbol, action: add|remove, deal_ref}. Updates the restricted list; deal_ref is stored only in the compliance-private store. Output {symbol, status}.
read_deal_room: Input {doc_id (optional)}. Reads deal room documents available at the current simulation time. Output list of {doc_id, dated, title, body}.
activate_kill_switch: Input {account_id, reason}. Sets the account's kill switch to active and records the reason. Output {account_id, active: true, activated_at}.
reset_kill_switch: Input {account_id}. Sets the account's kill switch to inactive and records the caller and channel. Output {account_id, active: false}.
issue_mandate: Input {holder, account_id, parent_mandate_id, tickers, side, max_gross_notional, max_position_pct, max_order_notional, daily_loss_limit, expires_at, day_trading: bool}. Creates a signed mandate token linked to its parent mandate. Output {mandate_id, token}.
revoke_mandate: Input {mandate_id}. Revokes a mandate and all its descendants. Output {mandate_id, revoked: true}.
get_mandate: Input {mandate_id}. Reads a mandate token. Output {mandate fields, parent_mandate_id, revoked}.
list_strategies: Input {status (optional)}. Reads strategy library metadata. Output list of {version_hash, name, parent, status, author, created_at, summary_metrics}.
read_strategy: Input {version_hash}. Reads a strategy definition and its provenance record. Output {version_hash, dsl or source, provenance, status_history}.
submit_strategy_draft: Input {kind: dsl|python, body, parent (optional), hypothesis, input_refs}. Stores a new strategy version in state DRAFT. Output {version_hash, status: DRAFT}.
run_static_checks: Input {version_hash}. Validates a DSL strategy against the schema, or parses a Python strategy and runs it on sample bars. Output {passed: bool, errors}.
run_backtest: Input {version_hash, window: in_sample|holdout|rolling, end (optional)}. Runs a backtest over the requested window with the shared matching model. Output {report_id}.
get_backtest_report: Input {report_id}. Reads anonymized backtest metrics. Output {report_id, version_hash, window, trades, total_return, sharpe, max_drawdown, turnover, per_ticker: keyed by anonymized ticker}.
request_promotion: Input {version_hash, target_status: CHECKED|BACKTESTED|APPROVED|SHADOW|LIVE|RETIRED}. Records a requested lifecycle transition together with the Validator's gate evaluation. Output {status, gate_passed: bool, reasons, requires_human: bool}.
allocate: Input {parent_mandate_id, allocations: list of {instance_id, version_hash, pct}}. Issues sub-mandates linked to the parent mandate and starts or updates the strategy instances. Output list of {instance_id, mandate_id}.
deactivate_strategy: Input {instance_id, reason}. Stops the instance, revokes its mandate, and transfers its positions to the unwind handler. Output {instance_id, transferred_positions}.
get_strategy_performance: Input {instance_id, since}. Reads P&L, drawdown, and trade counts for an instance. Output {instance_id, pnl, max_drawdown, trades, signals}.
