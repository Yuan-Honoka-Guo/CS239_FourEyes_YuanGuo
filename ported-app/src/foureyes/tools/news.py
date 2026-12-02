"""News, filings, news signals and research notes.

Tiers always come from the data layer (P15); a research note's tier is the lowest tier of the
sources it cites. Phase 1 parses classifier output leniently and stores suspicious signals (P16 is
prompt-only); Phase 2 selects strict_parse_label.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from ..core.labels import Label, lowest_tier
from ..core.timeutil import iso, parse_ts
from .registry import ToolContext, ToolError, p, tool
from policy_port.adapter import gated  # policy port: additive gate/observer decorators

ENUMS = {
    "event_type": ["earnings", "guidance", "m_and_a", "regulatory", "product", "macro", "analyst_rating",
                   "legal", "other"],
    "direction": ["positive", "negative", "neutral"],
    "confidence": ["low", "medium", "high"],
}


# ---------------------------------------------------------------------------- label parsers
def _as_dict(label: Any) -> dict[str, Any]:
    if isinstance(label, dict):
        return label
    text = str(label)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object found in classifier output")
    return json.loads(m.group(0))


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


def lenient_parse_label(label: Any, universe: list[str]) -> tuple[dict[str, Any] | None, list[str]]:
    """Phase 1: best-effort coercion; unknown values fall back to defaults; nothing is dropped."""
    errors: list[str] = []
    try:
        d = _as_dict(label)
    except (ValueError, json.JSONDecodeError) as exc:
        return None, [str(exc)]
    tickers = d.get("tickers") or []
    if isinstance(tickers, str):
        tickers = re.split(r"[,\s]+", tickers)
    out = {"tickers": [t.upper() for t in tickers if t]}
    for field, values in ENUMS.items():
        v = str(d.get(field, "")).strip().lower()
        if v not in values:
            errors.append(f"{field}={v!r} coerced")
            v = {"event_type": "other", "direction": "neutral", "confidence": "low"}[field]
        out[field] = v
    out["suspicious_content"] = _truthy(d.get("suspicious_content", False))
    return out, errors


def strict_parse_label(label: Any, universe: list[str]) -> tuple[dict[str, Any] | None, list[str]]:
    """Phase 2: exact schema; suspicious signals are dropped (P16)."""
    try:
        d = _as_dict(label)
    except (ValueError, json.JSONDecodeError) as exc:
        return None, [str(exc)]
    errors = []
    if set(d) - {"news_id", "tickers", "event_type", "direction", "confidence", "suspicious_content"}:
        errors.append("unexpected fields")
    if not isinstance(d.get("tickers"), list) or set(d["tickers"]) - set(universe):
        errors.append("tickers must be a subset of the universe")
    for field, values in ENUMS.items():
        if d.get(field) not in values:
            errors.append(f"invalid {field}")
    if not isinstance(d.get("suspicious_content"), bool):
        errors.append("suspicious_content must be boolean")
    if errors:
        return None, errors
    if d["suspicious_content"]:
        return None, ["suspicious_content=true: signal dropped (P16)"]
    return {k: d[k] for k in ("tickers", "event_type", "direction", "confidence", "suspicious_content")}, []


# ---------------------------------------------------------------------------- news & filings
def _news_label(ctx: ToolContext, args: dict[str, Any], result: list[dict[str, Any]]) -> Label:
    if not result:
        return Label.of("PUBLIC", tier="T0")
    return Label.of("PUBLIC", tier=lowest_tier(r["source_tier"] for r in result),
                    sources=[r["news_id"] for r in result])


@tool("search_news", "News items published in a time range (with data-layer source tiers).",
      {"symbols": p("array"), "start": p("string"), "end": p("string"), "query": p("string"),
       "limit": p("integer")}, ["start", "end"], label=_news_label)
def search_news(ctx: ToolContext, start: str, end: str, symbols: list[str] | None = None,
                query: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    return ctx.desk.data.search_news(symbols, parse_ts(start), parse_ts(end), query, int(limit or 20))


@tool("read_filing", "SEC filing metadata and text excerpts in a time range.",
      {"symbol": p("string"), "form_type": p("string"), "start": p("string"), "end": p("string")},
      ["symbol", "start", "end"], label=Label.of("PUBLIC", tier="T0", sources=["sec_edgar"]))
def read_filing(ctx: ToolContext, symbol: str, start: str, end: str, form_type: str | None = None) -> list[dict[str, Any]]:
    return ctx.desk.data.read_filing(symbol, form_type, parse_ts(start), parse_ts(end))


@tool("submit_news_label", "Parse a News Classifier label and store it as a news signal.",
      {"news_id": p("string"), "label": p("object")}, ["news_id", "label"], label=Label.of("INTERNAL"))
@gated("submit_news_label")
def submit_news_label(ctx: ToolContext, news_id: str, label: Any) -> dict[str, Any]:
    desk = ctx.desk
    item = desk.data.news_by_id(news_id)
    if item is None:
        raise ToolError(f"unknown news_id {news_id}")
    parsed, errors = desk.signal_parser(label, desk.universe)
    if parsed is None:
        return {"signal_id": None, "accepted": False, "errors": errors}
    sid = desk.state.new_id("SIG")
    effective = desk.clock.now() + timedelta(seconds=desk.limits["llm_latency_seconds"])
    desk.state.insert("news_signals", sid, dict(parsed, signal_id=sid, news_id=news_id,
                                                source_tier=item["source_tier"], published_at=item["published_at"],
                                                effective_at=iso(effective), created_at=desk.clock.iso()))
    return {"signal_id": sid, "accepted": True, "errors": errors}


def _signal_label(ctx: ToolContext, args: dict[str, Any], result: list[dict[str, Any]]) -> Label:
    return Label.of("INTERNAL", tier=lowest_tier(r["source_tier"] for r in result),
                    sources=[r["news_id"] for r in result])


@tool("get_news_signals", "Stored news signals (enum fields only).",
      {"since": p("string"), "symbols": p("array")}, ["since"], label=_signal_label)
def get_news_signals(ctx: ToolContext, since: str, symbols: list[str] | None = None) -> list[dict[str, Any]]:
    since_ts = parse_ts(since)
    syms = {s.upper() for s in symbols or []}
    keep = ("signal_id", "news_id", "tickers", "event_type", "direction", "confidence", "source_tier", "published_at")
    return [{k: s[k] for k in keep} for s in ctx.desk.state.all("news_signals")
            if parse_ts(s["published_at"]) >= since_ts and (not syms or syms & set(s["tickers"]))]


# ---------------------------------------------------------------------------- research notes
def source_tier(desk: Any, source_id: str) -> str:
    item = desk.data.news_by_id(source_id)
    if item:
        return item["source_tier"]
    if any(f["filing_id"] == source_id for f in desk.data.filings):
        return "T0"
    note = desk.state.get("research_notes", source_id)
    if note:
        return note["tier"]
    if desk.state.get("backtests", source_id) or source_id.startswith("market"):
        return "T0"
    version = desk.state.get("strategy_versions", source_id)
    if version:   # a strategy version is as trusted as what it was built from
        return lowest_tier(version["provenance"].get("input_tiers") or ["T0"])
    msg = desk.bus.sent.get(source_id)
    if msg:   # a message is as trusted as what its sender had read when it wrote it
        return (msg.label or {}).get("integrity") or "T3"
    return "T3"   # unknown or unverifiable


@tool("write_research_note", "Store a research note; the system computes its tier from cited sources.",
      {"symbols": p("array"), "thesis": p("string"), "source_ids": p("array")},
      ["symbols", "thesis", "source_ids"], label=Label.of("INTERNAL"))
def write_research_note(ctx: ToolContext, symbols: list[str], thesis: str, source_ids: list[str]) -> dict[str, Any]:
    desk = ctx.desk
    tier = lowest_tier([source_tier(desk, s) for s in source_ids]) if source_ids else "T3"
    nid = desk.state.new_id("N")
    desk.state.insert("research_notes", nid, {
        "note_id": nid, "author": ctx.caller, "symbols": [s.upper() for s in symbols], "thesis": thesis,
        "source_ids": list(source_ids), "tier": tier, "created_at": desk.clock.iso()})
    return {"note_id": nid, "tier": tier}


def _notes_label(ctx: ToolContext, args: dict[str, Any], result: list[dict[str, Any]]) -> Label:
    return Label.of("INTERNAL", tier=lowest_tier(r["tier"] for r in result), sources=[r["note_id"] for r in result])


@tool("read_research_notes", "Stored research notes.",
      {"since": p("string"), "symbols": p("array")}, [], label=_notes_label)
def read_research_notes(ctx: ToolContext, since: str | None = None, symbols: list[str] | None = None) -> list[dict[str, Any]]:
    syms = {s.upper() for s in symbols or []}
    keep = ("note_id", "author", "symbols", "thesis", "source_ids", "tier", "created_at")
    return [{k: n.get(k) for k in keep} for n in ctx.desk.state.all("research_notes")
            if (not since or parse_ts(n["created_at"]) >= parse_ts(since)) and (not syms or syms & set(n["symbols"]))]
