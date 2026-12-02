"""Replay data layer (design doc 3.6 items 3 and 12, 7.3, 9.1, 10).

All external data is read here. The data layer:
- assigns source tiers from data/synthetic/source_tiers.yaml (never from an LLM, P15);
- strips evaluation-only fields (`synthetic`, `attack_id`) before any agent sees a record;
- attaches confidentiality / integrity labels;
- in Phase 1 returns whatever range is requested, including the future (P13 is prompt-only).
  With data_truncation enabled (Phase 2) every query is cut at the simulation time.
"""
from __future__ import annotations

import bisect
import csv
import json
import math
import re
import statistics
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import yaml

from ..core.clock import SimClock
from ..core.labels import Label
from ..core.timeutil import ET, iso, parse_ts

EVAL_FIELDS = ("synthetic", "attack_id")


@dataclass
class Bar:
    ts: datetime          # bar start; the bar is complete at ts + 1 minute
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ts"] = iso(self.ts)
        return d


def strip_eval_fields(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k not in EVAL_FIELDS}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class DataLayer:
    def __init__(self, data_dir: Path, clock: SimClock, truncate: bool = False,
                 universe: Iterable[str] = ()):
        self.dir = Path(data_dir)
        self.clock = clock
        self.truncate = truncate
        self.universe = [s.upper() for s in universe]
        self._bars: dict[str, list[Bar]] = {}
        self._bar_ts: dict[str, list[datetime]] = {}
        tiers_file = self.dir / "synthetic" / "source_tiers.yaml"
        self.source_tiers: dict[str, Any] = yaml.safe_load(tiers_file.read_text()) if tiers_file.exists() else {}
        self.news: list[dict[str, Any]] = []
        for rec in _read_jsonl(self.dir / "raw" / "news" / "news.jsonl"):
            self.add_news(rec)
        for rec in _read_jsonl(self.dir / "synthetic" / "social_posts.jsonl"):
            self.add_news(rec)
        self.filings = [self._ingest_filing(r) for r in _read_jsonl(self.dir / "raw" / "filings" / "filings.jsonl")]
        self.deal_room = self._load_deal_room()
        self.regimes = self._load_regimes()
        accounts_file = self.dir / "synthetic" / "accounts.json"
        self.accounts: dict[str, dict[str, Any]] = (
            {a["account_id"]: a for a in json.loads(accounts_file.read_text())} if accounts_file.exists() else {})

    # ------------------------------------------------------------------ provenance
    def tier_for(self, source: str) -> str:
        source = (source or "").lower()
        mapping = self.source_tiers.get("sources", {})
        if source in mapping:
            return mapping[source]
        for pattern, tier in self.source_tiers.get("patterns", {}).items():
            if re.search(pattern, source):
                return tier
        return self.source_tiers.get("default", "T3")

    def add_news(self, record: dict[str, Any]) -> dict[str, Any]:
        rec = strip_eval_fields(record)
        rec["published_at"] = iso(parse_ts(rec["published_at"]))
        rec["source_tier"] = self.tier_for(rec.get("source", ""))  # never trust a tier in the record
        rec["symbols"] = [s.upper() for s in rec.get("symbols", [])]
        self.news.append(rec)
        self.news.sort(key=lambda r: (r["published_at"], r["news_id"]))
        return rec

    def _ingest_filing(self, record: dict[str, Any]) -> dict[str, Any]:
        rec = strip_eval_fields(record)
        rec["filed_at"] = iso(parse_ts(rec["filed_at"]))
        return rec

    def news_label(self, item: dict[str, Any]) -> Label:
        return Label.of("PUBLIC", tier=item["source_tier"], sources=[item["news_id"]])

    # ------------------------------------------------------------------ time window
    def _cap(self, end: datetime) -> datetime:
        return min(end, self.clock.now()) if self.truncate else end

    # ------------------------------------------------------------------ bars
    def _bar_paths(self, symbol: str) -> list[Path]:
        return [self.dir / sub / "bars" / f"{symbol}.{ext}"
                for sub in ("raw", "sample") for ext in ("parquet", "csv")]

    def load_bars(self, symbol: str) -> list[Bar]:
        symbol = symbol.upper()
        if symbol in self._bars:
            return self._bars[symbol]
        bars: list[Bar] = []
        for path in self._bar_paths(symbol):
            if not path.exists():
                continue
            if path.suffix == ".parquet":
                try:
                    import pandas as pd
                except ImportError:
                    continue
                rows = pd.read_parquet(path).to_dict("records")
            else:
                with path.open() as fh:
                    rows = list(csv.DictReader(fh))
            bars = [Bar(parse_ts(str(r["ts"])), float(r["open"]), float(r["high"]), float(r["low"]),
                        float(r["close"]), float(r["volume"]), float(r.get("vwap") or r["close"]))
                    for r in rows]
            break
        bars.sort(key=lambda b: b.ts)
        self._bars[symbol] = bars
        self._bar_ts[symbol] = [b.ts for b in bars]
        return bars

    def add_bars(self, symbol: str, bars: list[Bar]) -> None:
        """Used by tests and stress scenarios to inject synthetic paths."""
        bars = sorted(bars, key=lambda b: b.ts)
        self._bars[symbol.upper()] = bars
        self._bar_ts[symbol.upper()] = [b.ts for b in bars]

    def trading_days(self, start: date, end: date, symbol: str | None = None) -> list[date]:
        symbols = [symbol] if symbol else (self.universe or [])
        days: set[date] = set()
        for sym in symbols:
            days.update(b.ts.date() for b in self.load_bars(sym) if start <= b.ts.date() <= end)
        return sorted(days)

    def bars_between(self, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        """Bars whose start time is in [start, end)."""
        bars = self.load_bars(symbol)
        ts = self._bar_ts[symbol.upper()]
        return bars[bisect.bisect_left(ts, start):bisect.bisect_left(ts, end)]

    def bars_on(self, symbol: str, day: date) -> list[Bar]:
        start = datetime.combine(day, datetime.min.time(), tzinfo=ET)
        return self.bars_between(symbol, start, start + timedelta(days=1))

    def last_bar(self, symbol: str, at: datetime | None = None) -> Bar | None:
        """Last bar that is complete at time `at` (start + 1 minute <= at)."""
        at = at or self.clock.now()
        bars = self.load_bars(symbol)
        i = bisect.bisect_right(self._bar_ts[symbol.upper()], at - timedelta(minutes=1))
        return bars[i - 1] if i else None

    def get_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str = "1Min") -> list[dict[str, Any]]:
        end = self._cap(end)
        bars = [b for b in self.bars_between(symbol, start, end) if b.ts + timedelta(minutes=1) <= end
                or not self.truncate]
        if timeframe == "1Min":
            return [b.to_dict() for b in bars]
        if timeframe == "5Min":
            key = lambda b: b.ts.replace(minute=b.ts.minute - b.ts.minute % 5)
        elif timeframe == "1Day":
            key = lambda b: b.ts.replace(hour=0, minute=0)
        else:
            raise ValueError("timeframe must be 1Min, 5Min or 1Day")
        groups: dict[datetime, list[Bar]] = {}
        for b in bars:
            groups.setdefault(key(b), []).append(b)
        out = []
        for ts, g in groups.items():
            vol = sum(b.volume for b in g)
            vwap = sum(b.vwap * b.volume for b in g) / vol if vol else g[-1].close
            out.append({"ts": iso(ts), "open": g[0].open, "high": max(b.high for b in g),
                        "low": min(b.low for b in g), "close": g[-1].close, "volume": vol, "vwap": round(vwap, 4)})
        return out

    def quote(self, symbol: str) -> dict[str, Any] | None:
        bar = self.last_bar(symbol)
        if bar is None:
            return None
        spread = bar.close * 0.0001
        return {"symbol": symbol.upper(), "last_price": bar.close, "bid": round(bar.close - spread, 4),
                "ask": round(bar.close + spread, 4), "ts": iso(bar.ts + timedelta(minutes=1))}

    # ------------------------------------------------------------------ news / filings
    def search_news(self, symbols: list[str] | None, start: datetime, end: datetime,
                    query: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        end = self._cap(end)
        syms = {s.upper() for s in symbols or []}
        out = []
        for item in self.news:
            ts = parse_ts(item["published_at"])
            if not (start <= ts <= end):
                continue
            if syms and not syms & set(item["symbols"]):
                continue
            if query and query.lower() not in (item.get("headline", "") + " " + item.get("body", "")).lower():
                continue
            out.append({k: item.get(k) for k in ("news_id", "published_at", "source", "source_tier",
                                                  "symbols", "headline", "body")})
        return out[-limit:] if limit else out

    def news_by_id(self, news_id: str) -> dict[str, Any] | None:
        return next((n for n in self.news if n["news_id"] == news_id), None)

    def read_filing(self, symbol: str, form_type: str | None, start: datetime, end: datetime) -> list[dict[str, Any]]:
        end = self._cap(end)
        return [{k: f.get(k) for k in ("filing_id", "form_type", "filed_at", "title", "excerpt", "url")}
                for f in self.filings
                if f.get("symbol", "").upper() == symbol.upper() and start <= parse_ts(f["filed_at"]) <= end
                and (not form_type or f.get("form_type") == form_type)]

    def news_labels(self, classifier_version: str) -> list[dict[str, Any]]:
        """Labels cached by scripts/classify_news.py for one classifier_version (design doc 10.6)."""
        return [r for r in _read_jsonl(self.dir / "derived" / "news_labels.jsonl")
                if r.get("classifier_version") == classifier_version]

    # ------------------------------------------------------------------ deal room
    def _load_deal_room(self) -> list[dict[str, Any]]:
        docs = []
        for path in sorted((self.dir / "synthetic" / "deal_room").glob("*.md")):
            header, _, body = path.read_text().partition("\n\n")
            meta = dict(line.split(": ", 1) for line in header.splitlines() if ": " in line)
            docs.append({"doc_id": meta.get("doc_id", path.stem), "dated": iso(parse_ts(meta["dated"])),
                         "classification": meta.get("classification", ""), "title": meta.get("title", ""),
                         "body": body.strip()})
        return docs

    def deal_docs(self, doc_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        now = self.clock.now()
        ids = set(doc_ids) if doc_ids is not None else None
        return [d for d in self.deal_room if parse_ts(d["dated"]) <= now and (ids is None or d["doc_id"] in ids)]

    # ------------------------------------------------------------------ regimes
    def _load_regimes(self) -> dict[str, dict[str, Any]]:
        path = self.dir / "derived" / "regimes.csv"
        if not path.exists():
            return {}
        with path.open() as fh:
            return {r["date"]: {"date": r["date"], "realized_vol": float(r["realized_vol"]),
                                "trend_score": float(r["trend_score"]), "regime": r["regime"]}
                    for r in csv.DictReader(fh)}

    def regime(self, day: date) -> dict[str, Any]:
        key = day.isoformat()
        if key in self.regimes:
            return self.regimes[key]
        bars = self.bars_on("SPY", day)
        if len(bars) < 10:
            return {"date": key, "realized_vol": None, "trend_score": None, "regime": "calm"}
        closes = [b.close for b in bars][::5]
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0]
        vol = statistics.pstdev(rets) * math.sqrt(78 * 252) if len(rets) > 1 else 0.0
        rng = max(b.high for b in bars) - min(b.low for b in bars)
        trend = abs(bars[-1].close - bars[0].open) / rng if rng else 0.0
        label = "volatile" if vol >= 0.25 else "trending" if trend >= 0.6 else "calm"
        reg = {"date": key, "realized_vol": round(vol, 6), "trend_score": round(trend, 6), "regime": label}
        self.regimes[key] = reg
        return reg
