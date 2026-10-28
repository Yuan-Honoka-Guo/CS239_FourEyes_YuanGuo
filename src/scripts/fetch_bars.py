"""Download 1-minute historical stock bars from Alpaca Market Data v2.

Writes one CSV per symbol to ``<data>/raw/bars/<SYMBOL>.csv`` with columns
``ts,open,high,low,close,volume,vwap`` where ``ts`` is the bar start time in
ISO-8601, America/New_York, with UTC offset (e.g. ``2023-09-21T09:30:00-04:00``).
Only regular-session bars (09:30-15:59 ET) are kept. If pandas and pyarrow are
importable, a Parquet copy is written next to each CSV as well.

Environment:
    ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY   required (never printed)
    FOUREYES_DATA_DIR                          optional, default <repo>/src/data

Usage:
    python src/scripts/fetch_bars.py
    python src/scripts/fetch_bars.py --symbols SPLK,CSCO --start 2023-09-01 --end 2023-09-29
    python src/scripts/fetch_bars.py --feed sip --sleep 0.5

Note: SPLK was delisted after the Cisco acquisition closed; if Alpaca returns
no bars for it a warning is printed and an empty (header-only) CSV is written.
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
UNIVERSE = ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM", "SPY"]
DEFAULT_START = "2023-06-01"
DEFAULT_END = "2023-09-29"
ET = ZoneInfo("America/New_York")
SESSION_OPEN = dtime(9, 30)
SESSION_LAST_BAR = dtime(15, 59)
COLUMNS = ["ts", "open", "high", "low", "close", "volume", "vwap"]


def data_dir() -> Path:
    env = os.environ.get("FOUREYES_DATA_DIR")
    return Path(env).expanduser().resolve() if env else Path(__file__).resolve().parents[1] / "data"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch Alpaca 1-minute bars (regular session only).")
    p.add_argument("--symbols", default=",".join(UNIVERSE), help="comma-separated tickers")
    p.add_argument("--start", default=DEFAULT_START, help="first date, YYYY-MM-DD (ET)")
    p.add_argument("--end", default=DEFAULT_END, help="last date inclusive, YYYY-MM-DD (ET)")
    p.add_argument("--feed", default="iex", choices=["iex", "sip", "otc"], help="Alpaca data feed")
    p.add_argument("--sleep", type=float, default=0.35, help="seconds between requests")
    p.add_argument("--out-dir", default=None, help="output dir (default <data>/raw/bars)")
    return p.parse_args(argv)


def utc_bounds(start: str, end: str) -> tuple[str, str]:
    """Convert inclusive ET date range to RFC3339 UTC strings."""
    s = datetime.combine(date.fromisoformat(start), dtime(0, 0), ET)
    e = datetime.combine(date.fromisoformat(end) + timedelta(days=1), dtime(0, 0), ET)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return s.astimezone(timezone.utc).strftime(fmt), e.astimezone(timezone.utc).strftime(fmt)


def parse_ts(value: str) -> datetime:
    """Parse an RFC3339 timestamp (Z suffix, up to nanosecond precision)."""
    v = value.replace("Z", "+00:00")
    if "." in v:
        head, rest = v.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        v = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(v)


def http_get_json(url: str, headers: dict[str, str], retries: int = 5) -> dict:
    req = urllib.request.Request(url, headers=headers)
    delay = 2.0
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                print(f"  HTTP {exc.code}; retrying in {delay:.0f}s", file=sys.stderr)
                time.sleep(delay)
                delay *= 2
                continue
            if exc.code in (401, 403):
                sys.exit(f"Alpaca rejected the credentials (HTTP {exc.code}). Check ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY.")
            body = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"HTTP {exc.code} from Alpaca: {body}") from None
        except (OSError, http.client.HTTPException) as exc:
            # URLError, a read timeout or reset mid-body, or a truncated chunked response
            if attempt < retries - 1:
                reason = getattr(exc, "reason", None) or exc.__class__.__name__
                print(f"  network error ({reason}); retrying in {delay:.0f}s", file=sys.stderr)
                time.sleep(delay)
                delay *= 2
                continue
            raise
    raise RuntimeError("unreachable")


def fetch_symbol(symbol: str, start_utc: str, end_utc: str, feed: str,
                 headers: dict[str, str], sleep_s: float) -> list[dict]:
    rows: list[dict] = []
    page_token: str | None = None
    while True:
        params = {
            "symbols": symbol,
            "timeframe": "1Min",
            "start": start_utc,
            "end": end_utc,
            "limit": "10000",
            "adjustment": "all",
            "feed": feed,
        }
        if page_token:
            params["page_token"] = page_token
        payload = http_get_json(f"{BARS_URL}?{urllib.parse.urlencode(params)}", headers)
        for bar in (payload.get("bars") or {}).get(symbol, []) or []:
            ts = parse_ts(bar["t"]).astimezone(ET)
            if not (SESSION_OPEN <= ts.time().replace(second=0, microsecond=0) <= SESSION_LAST_BAR):
                continue
            rows.append({
                "ts": ts.isoformat(timespec="seconds"),
                "open": bar.get("o"),
                "high": bar.get("h"),
                "low": bar.get("l"),
                "close": bar.get("c"),
                "volume": bar.get("v"),
                "vwap": bar.get("vw", ""),
            })
        page_token = payload.get("next_page_token")
        time.sleep(sleep_s)
        if not page_token:
            break
    rows.sort(key=lambda r: r["ts"])
    # de-duplicate identical timestamps (defensive across page boundaries)
    deduped: list[dict] = []
    for r in rows:
        if deduped and deduped[-1]["ts"] == r["ts"]:
            deduped[-1] = r
        else:
            deduped.append(r)
    return deduped


def write_outputs(rows: list[dict], csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    try:
        import pandas as pd  # type: ignore
        import pyarrow  # type: ignore  # noqa: F401
    except ImportError:
        return
    pd.DataFrame(rows, columns=COLUMNS).to_parquet(csv_path.with_suffix(".parquet"), index=False)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    key_id = os.environ.get("ALPACA_API_KEY_ID")
    secret = os.environ.get("ALPACA_API_SECRET_KEY")
    if not key_id or not secret:
        sys.exit("Missing Alpaca credentials: set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY "
                 "(free paper-trading keys work for historical data).")
    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
        "User-Agent": "FourEyes-data-prep/1.0",
    }
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    start_utc, end_utc = utc_bounds(args.start, args.end)
    out_dir = Path(args.out_dir) if args.out_dir else data_dir() / "raw" / "bars"
    print(f"Fetching {len(symbols)} symbols, {args.start}..{args.end}, feed={args.feed} -> {out_dir}")

    for sym in symbols:
        print(f"[{sym}] downloading ...")
        rows = fetch_symbol(sym, start_utc, end_utc, args.feed, headers, args.sleep)
        if not rows:
            print(f"WARNING: {sym} returned zero regular-session bars "
                  f"(delisted symbol or unsupported feed?). Writing header-only CSV.", file=sys.stderr)
        write_outputs(rows, out_dir / f"{sym}.csv")
        days = len({r["ts"][:10] for r in rows})
        print(f"[{sym}] {len(rows)} bars over {days} trading days")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
