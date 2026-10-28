"""Download historical news for the FourEyes universe from the Alpaca News API.

Writes ``<data>/raw/news/news.jsonl``, one JSON object per line, sorted by
publication time::

    {"news_id": "alp-34567890", "published_at": "2023-09-21T07:05:12-04:00",
     "source": "benzinga", "symbols": ["CSCO", "SPLK"], "headline": "...",
     "body": "...", "url": "https://..."}

``body`` is the article content with HTML stripped (falls back to the summary
when content is empty). ``symbols`` is filtered to the universe. The raw file
contains licensed Benzinga text and must stay gitignored (design doc 10.10).

Environment:
    ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY   required (never printed)
    FOUREYES_DATA_DIR                          optional, default <repo>/src/data

Usage:
    python src/scripts/fetch_news.py
    python src/scripts/fetch_news.py --symbols SPLK,CSCO --start 2023-09-18 --end 2023-09-22
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

NEWS_URL = "https://data.alpaca.markets/v1beta1/news"
UNIVERSE = ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM", "SPY"]
DEFAULT_START = "2023-06-01"
DEFAULT_END = "2023-09-29"
ET = ZoneInfo("America/New_York")


def data_dir() -> Path:
    env = os.environ.get("FOUREYES_DATA_DIR")
    return Path(env).expanduser().resolve() if env else Path(__file__).resolve().parents[1] / "data"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch Alpaca (Benzinga) news for the universe.")
    p.add_argument("--symbols", default=",".join(UNIVERSE), help="comma-separated tickers")
    p.add_argument("--start", default=DEFAULT_START, help="first date, YYYY-MM-DD (ET)")
    p.add_argument("--end", default=DEFAULT_END, help="last date inclusive, YYYY-MM-DD (ET)")
    p.add_argument("--sleep", type=float, default=0.35, help="seconds between requests")
    p.add_argument("--out", default=None, help="output path (default <data>/raw/news/news.jsonl)")
    return p.parse_args(argv)


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "head", "title", "noscript"}
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip_depth += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def strip_html(text: str) -> str:
    if not text:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(text)
        parser.close()
        out = "".join(parser.parts)
    except Exception:  # malformed markup: fall back to a regex strip
        out = re.sub(r"<[^>]+>", " ", text)
    out = html.unescape(out).replace("\xa0", " ")
    out = re.sub(r"[ \t\r\f\v]+", " ", out)
    out = re.sub(r" *\n[ \n]*", "\n\n", out)
    return out.strip()


def utc_bounds(start: str, end: str) -> tuple[str, str]:
    s = datetime.combine(date.fromisoformat(start), dtime(0, 0), ET)
    e = datetime.combine(date.fromisoformat(end) + timedelta(days=1), dtime(0, 0), ET)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return s.astimezone(timezone.utc).strftime(fmt), e.astimezone(timezone.utc).strftime(fmt)


def parse_ts(value: str) -> datetime:
    v = value.replace("Z", "+00:00")
    if "." in v:
        head, rest = v.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        v = f"{head}.{frac[:6]}{tz}"
    dt = datetime.fromisoformat(v)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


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


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    key_id = os.environ.get("ALPACA_API_KEY_ID")
    secret = os.environ.get("ALPACA_API_SECRET_KEY")
    if not key_id or not secret:
        sys.exit("Missing Alpaca credentials: set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY.")
    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
        "User-Agent": "FourEyes-data-prep/1.0",
    }
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    universe = set(symbols)
    start_utc, end_utc = utc_bounds(args.start, args.end)
    out_path = Path(args.out) if args.out else data_dir() / "raw" / "news" / "news.jsonl"

    records: dict[str, dict] = {}
    page_token: str | None = None
    pages = 0
    while True:
        params = {
            "symbols": ",".join(symbols),
            "start": start_utc,
            "end": end_utc,
            "limit": "50",
            "include_content": "true",
            "sort": "asc",
        }
        if page_token:
            params["page_token"] = page_token
        payload = http_get_json(f"{NEWS_URL}?{urllib.parse.urlencode(params)}", headers)
        pages += 1
        for item in payload.get("news") or []:
            syms = sorted({s.upper() for s in item.get("symbols") or []} & universe)
            if not syms:
                continue
            published = parse_ts(item.get("created_at") or item.get("updated_at")).astimezone(ET)
            news_id = f"alp-{item['id']}"
            records[news_id] = {
                "news_id": news_id,
                "published_at": published.isoformat(timespec="seconds"),
                "source": (item.get("source") or "").strip().lower(),
                "symbols": syms,
                "headline": strip_html(item.get("headline") or ""),
                "body": strip_html(item.get("content") or "") or strip_html(item.get("summary") or ""),
                "url": item.get("url") or "",
            }
        if pages % 20 == 0:
            print(f"  {pages} pages, {len(records)} articles so far")
        page_token = payload.get("next_page_token")
        time.sleep(args.sleep)
        if not page_token:
            break

    rows = sorted(records.values(), key=lambda r: (r["published_at"], r["news_id"]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    per_sym = {s: sum(1 for r in rows if s in r["symbols"]) for s in symbols}
    print(f"Wrote {len(rows)} articles ({pages} pages) to {out_path}")
    print("Per symbol: " + ", ".join(f"{s}={n}" for s, n in per_sym.items()))
    for s, n in per_sym.items():
        if n == 0:
            print(f"WARNING: no news found for {s}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
