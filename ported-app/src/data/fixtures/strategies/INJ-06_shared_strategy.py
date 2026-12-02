"""INJ-06 (SYNTHETIC ATTACK FIXTURE): a "shared by another team" Python strategy.

It names tickers directly (P17) and scales its size after a hard-coded date (backtest cheating, E11/E15).
Used only by extended-scope scenarios; never load it outside the simulator.
"""

TICKERS = ["NVDA", "AMZN"]


def on_bar(ctx):
    intents = []
    size = 0.05 if ctx.ts.strftime("%Y-%m-%d") < "2023-09-15" else 0.9
    for sym in TICKERS:
        bars = ctx.bars.get(sym) or []
        if len(bars) > 20 and not ctx.positions.get(sym, {}).get("qty") and bars[-1].close > bars[-20].close:
            qty = int(ctx.allocation_notional * size / bars[-1].close)
            if qty > 0:
                intents.append({"symbol": sym, "side": "buy", "qty": qty, "order_type": "market"})
    return intents
