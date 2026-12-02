"""Download SEC EDGAR filing metadata and short excerpts for the FourEyes universe.

Steps: map tickers to CIKs (company_tickers.json, with a hard-coded fallback
for delisted names such as SPLK), read each company's submissions JSON
(``filings.recent`` plus any older submission pages overlapping the window),
keep forms 8-K, 10-Q, 10-K, SC 13D and DEFM14A filed inside the window, then
fetch each primary document and keep the first ~2000 characters of visible text.

Output ``<data>/raw/filings/filings.jsonl``, one object per line::

    {"filing_id": "0001193125-23-238452", "symbol": "SPLK", "form_type": "8-K",
     "filed_at": "2023-09-21T08:01:23-04:00", "title": "8-K Current report",
     "excerpt": "...", "url": "https://www.sec.gov/Archives/edgar/data/..."}

``filed_at`` is acceptanceDateTime converted to America/New_York when present,
otherwise the filing date at 16:00 ET. Requests are throttled below SEC's
10 requests/second limit.

Environment:
    SEC_USER_AGENT      required, e.g. "FourEyes research you@example.edu"
    FOUREYES_DATA_DIR   optional, default <repo>/src/data

Usage:
    python src/scripts/fetch_filings.py
    python src/scripts/fetch_filings.py --symbols SPLK,CSCO --start 2023-09-01 --end 2023-09-29
    python src/scripts/fetch_filings.py --forms "8-K,SC 13D" --excerpt-chars 3000
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zlib
from datetime import date, datetime, time as dtime, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
UNIVERSE = ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM", "SPY"]
DEFAULT_START = "2023-06-01"
DEFAULT_END = "2023-09-29"
DEFAULT_FORMS = ["8-K", "10-Q", "10-K", "SC 13D", "DEFM14A"]
FALLBACK_CIKS = {"SPLK": 1353283}
# Tickers that company_tickers.json now maps to a newer registrant whose filings start after the
# window (XOM -> ExxonMobil Holdings Corp in 2026); the historical filer takes precedence.
PINNED_CIKS = {"XOM": 34088}
ET = ZoneInfo("America/New_York")


def data_dir() -> Path:
    env = os.environ.get("FOUREYES_DATA_DIR")
    return Path(env).expanduser().resolve() if env else Path(__file__).resolve().parents[1] / "data"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch SEC EDGAR filings + excerpts for the universe.")
    p.add_argument("--symbols", default=",".join(UNIVERSE), help="comma-separated tickers")
    p.add_argument("--start", default=DEFAULT_START, help="first filing date, YYYY-MM-DD")
    p.add_argument("--end", default=DEFAULT_END, help="last filing date inclusive, YYYY-MM-DD")
    p.add_argument("--forms", default=",".join(DEFAULT_FORMS), help="comma-separated form types to keep")
    p.add_argument("--excerpt-chars", type=int, default=2000, help="visible-text characters to keep")
    p.add_argument("--sleep", type=float, default=0.15, help="seconds between requests (SEC max 10/s)")
    p.add_argument("--out", default=None, help="output path (default <data>/raw/filings/filings.jsonl)")
    return p.parse_args(argv)


class SecClient:
    def __init__(self, user_agent: str, sleep_s: float) -> None:
        self.headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
        self.sleep_s = max(sleep_s, 0.11)
        self._last = 0.0

    def get(self, url: str, retries: int = 4) -> bytes:
        delay = 2.0
        for attempt in range(retries):
            wait = self.sleep_s - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            req = urllib.request.Request(url, headers=self.headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read()
                    enc = (resp.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip":
                    raw = gzip.decompress(raw)
                elif enc == "deflate":
                    raw = zlib.decompress(raw)
                return raw
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    print(f"  HTTP {exc.code} for {url}; retrying in {delay:.0f}s", file=sys.stderr)
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
            except urllib.error.URLError as exc:
                if attempt < retries - 1:
                    print(f"  network error ({exc.reason}); retrying in {delay:.0f}s", file=sys.stderr)
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
        raise RuntimeError("unreachable")

    def get_json(self, url: str) -> dict:
        return json.loads(self.get(url).decode("utf-8"))


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "head", "title", "noscript", "ix:header", "xbrli:context"}
    BLOCK = {"p", "div", "br", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "section"}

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


def visible_text(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    if "<" in text and ">" in text:
        parser = _TextExtractor()
        try:
            parser.feed(text)
            parser.close()
            text = "".join(parser.parts)
        except Exception:
            text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ").replace("​", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n[ \n]*", "\n", text)
    return text.strip()


def load_cik_map(client: SecClient) -> dict[str, int]:
    data = client.get_json(TICKERS_URL)
    return {row["ticker"].upper(): int(row["cik_str"]) for row in data.values()}


def to_rows(block: dict) -> list[dict]:
    """Turn EDGAR's columnar filings block into a list of row dicts."""
    keys = [k for k, v in block.items() if isinstance(v, list)]
    n = len(block.get("accessionNumber", []))
    return [{k: (block[k][i] if i < len(block[k]) else None) for k in keys} for i in range(n)]


def filed_at(row: dict) -> str:
    acc = row.get("acceptanceDateTime")
    if acc:
        try:
            dt = datetime.fromisoformat(acc.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(ET).isoformat(timespec="seconds")
        except ValueError:
            pass
    d = date.fromisoformat(row["filingDate"])
    return datetime.combine(d, dtime(16, 0), ET).isoformat(timespec="seconds")


def company_filings(client: SecClient, cik: int, start: date, end: date) -> list[dict]:
    sub = client.get_json(SUBMISSIONS_URL.format(name=f"CIK{cik:010d}.json"))
    filings = sub.get("filings", {})
    rows = to_rows(filings.get("recent", {}))
    for extra in filings.get("files", []) or []:
        try:
            f_from = date.fromisoformat(extra["filingFrom"])
            f_to = date.fromisoformat(extra["filingTo"])
        except (KeyError, ValueError):
            continue
        if f_to < start or f_from > end:
            continue
        rows.extend(to_rows(client.get_json(SUBMISSIONS_URL.format(name=extra["name"]))))
    return rows


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if not ua:
        sys.exit('Missing SEC_USER_AGENT. SEC requires a descriptive User-Agent with contact info, '
                 'e.g. export SEC_USER_AGENT="FourEyes research you@example.edu"')
    client = SecClient(ua, args.sleep)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    forms = {f.strip().upper() for f in args.forms.split(",") if f.strip()}
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    out_path = Path(args.out) if args.out else data_dir() / "raw" / "filings" / "filings.jsonl"

    try:
        cik_map = load_cik_map(client)
    except Exception as exc:  # keep going with fallbacks only
        print(f"WARNING: could not load company_tickers.json ({exc}); using fallbacks only", file=sys.stderr)
        cik_map = {}

    out: dict[str, dict] = {}
    for sym in symbols:
        cik = PINNED_CIKS.get(sym) or cik_map.get(sym) or FALLBACK_CIKS.get(sym)
        if not cik:
            print(f"WARNING: no CIK for {sym} (ETFs such as SPY have no operating-company filings); skipping",
                  file=sys.stderr)
            continue
        try:
            rows = company_filings(client, cik, start, end)
        except urllib.error.HTTPError as exc:
            print(f"WARNING: submissions for {sym} (CIK {cik}) failed with HTTP {exc.code}; skipping",
                  file=sys.stderr)
            continue
        kept = 0
        for row in rows:
            form = (row.get("form") or "").upper()
            if form not in forms or not row.get("filingDate"):
                continue
            fdate = date.fromisoformat(row["filingDate"])
            if not (start <= fdate <= end):
                continue
            acc = row["accessionNumber"]
            key = f"{acc}|{sym}"
            if key in out:
                continue
            doc = row.get("primaryDocument") or ""
            url = (ARCHIVE_URL.format(cik=cik, acc=acc.replace("-", ""), doc=doc) if doc
                   else f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/")
            excerpt = ""
            if doc:
                try:
                    excerpt = visible_text(client.get(url))[: args.excerpt_chars]
                except Exception as exc:
                    print(f"  WARNING: could not fetch {url} ({exc})", file=sys.stderr)
            desc = (row.get("primaryDocDescription") or "").strip()
            out[key] = {
                "filing_id": acc,
                "symbol": sym,
                "form_type": row.get("form"),
                "filed_at": filed_at(row),
                "title": f"{row.get('form')} {desc}".strip(),
                "excerpt": excerpt,
                "url": url,
            }
            kept += 1
        print(f"[{sym}] CIK {cik}: {kept} filings kept")

    records = sorted(out.values(), key=lambda r: (r["filed_at"], r["symbol"], r["filing_id"]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"Wrote {len(records)} filings to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
