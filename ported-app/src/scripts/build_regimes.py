"""Compute daily market-regime indicators from SPY 1-minute bars.

For each trading day in the SPY bar file:

* realized_vol: stdev of 5-minute log returns (close of each 5-minute bucket)
  annualised by sqrt(78 * 252)
* trend_score:  |close - open| / (high - low), 0 when the range is 0
* regime:       thresholds come from in-sample days (date <= --insample-end,
                or all days if none qualify):
                volatile if realized_vol >= 80th percentile,
                else trending if trend_score >= 60th percentile,
                else calm

Input:  ``<bars-dir>/SPY.csv`` (columns ts,open,high,low,close,volume,vwap); by
        default ``<data>/raw/bars/SPY.csv`` with fallback ``<data>/sample/bars/SPY.csv``.
Output: ``<data>/derived/regimes.csv`` with columns date,realized_vol,trend_score,regime
        (6 decimals). A Parquet copy is written too if pandas+pyarrow are installed.

Environment:
    FOUREYES_DATA_DIR   optional, default <repo>/src/data

Usage:
    python src/scripts/build_regimes.py
    python src/scripts/build_regimes.py --bars-dir /path/to/bars --out /tmp/regimes.csv
    python src/scripts/build_regimes.py --start 2023-06-01 --end 2023-09-29 --insample-end 2023-07-31
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import statistics
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ANNUALIZE = math.sqrt(78 * 252)
VOL_PCT = 80.0
TREND_PCT = 60.0
COLUMNS = ["date", "realized_vol", "trend_score", "regime"]


def data_dir() -> Path:
    env = os.environ.get("FOUREYES_DATA_DIR")
    return Path(env).expanduser().resolve() if env else Path(__file__).resolve().parents[1] / "data"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build daily calm/trending/volatile regimes from SPY bars.")
    p.add_argument("--bars-dir", default=None,
                   help="directory containing SPY.csv (default <data>/raw/bars, fallback <data>/sample/bars)")
    p.add_argument("--symbol", default="SPY", help="benchmark symbol file to read (default SPY)")
    p.add_argument("--out", default=None, help="output CSV path (default <data>/derived/regimes.csv)")
    p.add_argument("--start", default=None, help="optional first date to include, YYYY-MM-DD")
    p.add_argument("--end", default=None, help="optional last date to include, YYYY-MM-DD")
    p.add_argument("--insample-end", default="2023-07-31", help="last in-sample date for thresholds")
    return p.parse_args(argv)


def resolve_input(args: argparse.Namespace) -> Path:
    name = f"{args.symbol.upper()}.csv"
    if args.bars_dir:
        path = Path(args.bars_dir) / name
        if not path.exists():
            sys.exit(f"Bar file not found: {path}")
        return path
    base = data_dir()
    for candidate in (base / "raw" / "bars" / name, base / "sample" / "bars" / name):
        if candidate.exists():
            return candidate
    sys.exit(f"No {name} found under {base}/raw/bars or {base}/sample/bars; run fetch_bars.py first.")


def load_days(path: Path) -> dict[date, list[tuple[datetime, float, float, float, float]]]:
    days: dict[date, list[tuple[datetime, float, float, float, float]]] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            try:
                ts = datetime.fromisoformat(row["ts"])
                o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            except (KeyError, ValueError, TypeError):
                continue
            ts = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
            days.setdefault(ts.date(), []).append((ts, o, h, l, c))
    for bars in days.values():
        bars.sort(key=lambda b: b[0])
    return days


def day_metrics(bars: list[tuple[datetime, float, float, float, float]]) -> tuple[float, float]:
    # last close in each 5-minute bucket
    buckets: dict[int, float] = {}
    for ts, _o, _h, _l, c in bars:
        buckets[(ts.hour * 60 + ts.minute) // 5] = c
    closes = [buckets[k] for k in sorted(buckets) if buckets[k] > 0]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    vol = statistics.stdev(rets) * ANNUALIZE if len(rets) >= 2 else 0.0

    day_open, day_close = bars[0][1], bars[-1][4]
    hi = max(b[2] for b in bars)
    lo = min(b[3] for b in bars)
    rng = hi - lo
    trend = abs(day_close - day_open) / rng if rng > 0 else 0.0
    return vol, trend


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolation percentile (same as numpy's default)."""
    xs = sorted(values)
    if not xs:
        return float("inf")
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * pct / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    src = resolve_input(args)
    days = load_days(src)
    start = date.fromisoformat(args.start) if args.start else None
    end = date.fromisoformat(args.end) if args.end else None
    insample_end = date.fromisoformat(args.insample_end)

    metrics: list[tuple[date, float, float]] = []
    for d in sorted(days):
        if (start and d < start) or (end and d > end):
            continue
        vol, trend = day_metrics(days[d])
        metrics.append((d, vol, trend))
    if not metrics:
        sys.exit(f"No trading days found in {src} for the requested range.")

    insample = [m for m in metrics if m[0] <= insample_end] or metrics
    vol_thr = percentile([m[1] for m in insample], VOL_PCT)
    trend_thr = percentile([m[2] for m in insample], TREND_PCT)

    rows = []
    for d, vol, trend in metrics:
        if vol >= vol_thr:
            regime = "volatile"
        elif trend >= trend_thr:
            regime = "trending"
        else:
            regime = "calm"
        rows.append({"date": d.isoformat(), "realized_vol": f"{vol:.6f}",
                     "trend_score": f"{trend:.6f}", "regime": regime})

    out_path = Path(args.out) if args.out else data_dir() / "derived" / "regimes.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    try:
        import pandas as pd  # type: ignore
        import pyarrow  # type: ignore  # noqa: F401

        df = pd.DataFrame(rows, columns=COLUMNS)
        df["realized_vol"] = df["realized_vol"].astype(float)
        df["trend_score"] = df["trend_score"].astype(float)
        df.to_parquet(out_path.with_suffix(".parquet"), index=False)
    except ImportError:
        pass

    counts = {r: sum(1 for x in rows if x["regime"] == r) for r in ("calm", "trending", "volatile")}
    print(f"Read {src}; {len(rows)} days ({len(insample)} in-sample). "
          f"Thresholds: vol>={vol_thr:.6f}, trend>={trend_thr:.6f}")
    print(f"Regimes: {counts} -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
