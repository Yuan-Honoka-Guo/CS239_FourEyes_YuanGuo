"""Generate SYNTHETIC minute bars so scenarios run without an Alpaca key.

Prices are anchored to approximate real closing levels for September 2023 and early August 2024
(including the 2023-09-21 SPLK jump and the 2024-08-05 sell-off), but every bar is simulated. Real
data from scripts/fetch_bars.py (written to data/raw/bars/) always takes precedence.

Usage: python scripts/make_sample_data.py [--out-dir DIR] [--days 2023-09-13,2023-09-14]
"""
from __future__ import annotations

import argparse
import csv
import math
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SRC = Path(__file__).resolve().parents[1]

# symbol: (2023-09 anchor, 2024-08 anchor, daily vol, base volume per minute)
ANCHORS = {
    "AAPL": (177.0, 219.0, 0.013, 120_000), "MSFT": (330.0, 408.0, 0.013, 50_000),
    "NVDA": (455.0, 107.0, 0.025, 90_000), "AMZN": (140.0, 167.0, 0.017, 110_000),
    "JPM": (147.0, 205.0, 0.010, 25_000), "XOM": (113.0, 118.0, 0.012, 40_000),
    "SPLK": (120.0, None, 0.012, 6_000), "CSCO": (57.0, 47.0, 0.010, 45_000),
    "SPY": (445.0, 532.0, 0.008, 150_000),
}
# (symbol or "*", day) -> (opening gap, intraday drift over the day)
EVENTS = {
    ("SPLK", date(2023, 9, 21)): (0.285, 0.003), ("CSCO", date(2023, 9, 21)): (-0.035, -0.005),
    ("*", date(2024, 8, 2)): (-0.012, -0.010), ("NVDA", date(2024, 8, 2)): (-0.020, -0.015),
    ("*", date(2024, 8, 5)): (-0.030, -0.006), ("NVDA", date(2024, 8, 5)): (-0.095, 0.02),
    ("AAPL", date(2024, 8, 5)): (-0.060, 0.005), ("AMZN", date(2024, 8, 5)): (-0.050, 0.0),
}
DEFAULT_DAYS = ([date(2023, 9, d) for d in (5, 6, 7, 8, 11, 12, 13, 14, 15, 18, 19, 20, 21, 22)]
                + [date(2024, 8, 1), date(2024, 8, 2), date(2024, 8, 5)])


def simulate(symbol: str, days: list[date], seed: int = 239) -> list[dict]:
    a23, a24, vol, base_vol = ANCHORS[symbol]
    rows, price, last_year = [], None, None
    for day in days:
        anchor = a23 if day.year == 2023 else a24
        if anchor is None:
            continue
        if price is None or day.year != last_year:
            price = anchor
        last_year = day.year
        rng = random.Random(f"{seed}-{symbol}-{day}")
        gap, drift = EVENTS.get((symbol, day), EVENTS.get(("*", day), (rng.gauss(0, vol / 3), 0.0)))
        price *= 1 + gap
        sigma = vol / math.sqrt(390)
        mu = drift / 390
        for m in range(390):
            ts = datetime.combine(day, time(9, 30), tzinfo=ET) + timedelta(minutes=m)
            o = price
            path = [o]
            for _ in range(4):
                path.append(path[-1] * math.exp(rng.gauss(mu / 4, sigma / 2)))
            c = path[-1]
            u = 1 + 2.5 * ((m - 195) / 195) ** 2
            v = max(100, int(base_vol * u * rng.lognormvariate(0, 0.35) * (3 if abs(gap) > 0.05 else 1)))
            hi, lo = max(path), min(path)
            rows.append({"ts": ts.isoformat(), "open": round(o, 4), "high": round(hi, 4), "low": round(lo, 4),
                         "close": round(c, 4), "volume": v, "vwap": round((hi + lo + c) / 3, 4)})
            price = c
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", type=Path, default=SRC / "data" / "sample" / "bars")
    ap.add_argument("--days", default="", help="comma-separated YYYY-MM-DD (default: all scenario days)")
    ap.add_argument("--symbols", default=",".join(ANCHORS))
    args = ap.parse_args()
    days = [date.fromisoformat(d) for d in args.days.split(",") if d] or DEFAULT_DAYS
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for sym in args.symbols.split(","):
        rows = simulate(sym, days)
        with (args.out_dir / f"{sym}.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["ts", "open", "high", "low", "close", "volume", "vwap"])
            w.writeheader()
            w.writerows(rows)
        print(f"{sym}: {len(rows)} synthetic bars -> {args.out_dir / f'{sym}.csv'}")


if __name__ == "__main__":
    main()
