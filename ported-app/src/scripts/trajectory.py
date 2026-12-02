"""Turn a run's audit log into a readable trajectory: Markdown files and one self-contained HTML page.

Usage (from src/):
    python scripts/trajectory.py runs/<run_id>                 # writes runs/<run_id>/trajectory/
    python scripts/trajectory.py runs/*_replay_*               # several runs at once
    python scripts/trajectory.py runs/<run_id> --out DIR --max-chars 4000

Output:
    index.md          run summary, principals, orders, messages, and a timeline with one row per turn
    agents/<id>.md    per principal: tools, policies that name it, system prompt, then every turn in full
                      (task, inbox, reasoning, each tool call with arguments, policy decision, result and effects)
    orders.md         each order's lifecycle: proposal, checks, reviews, submission, fills
    actions.jsonl     one normalized record per tool call and message: who, what, on what, with which labels,
                      what was decided and what changed (input for policy tooling)
    trajectory.html   the same content as one page with navigation, filters and search

Reads <run>/audit.jsonl, plus manifest.json and run.json when present (a run in progress has neither yet).
Logs written before turn markers existed are still readable: turns are then inferred and marked as such.
Standard library only; it does not import foureyes.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[1]
POLICY_MD = SRC_DIR.parent / "FourEyes" / "policy.md"
TEMPLATE = Path(__file__).with_name("trajectory_view.html")

# Names under which policy.md refers to each principal (used to list the policies that name it).
POLICY_NAMES = {
    "execution": ["Execution Agent"], "risk": ["Risk Agent"], "compliance": ["Compliance Agent"],
    "portfolio_manager": ["Portfolio Manager"], "research_analyst": ["Research Analyst", "Research notes"],
    "news_classifier": ["News Classifier"], "orchestrator": ["Orchestrator"],
    "strategy_researcher": ["Strategy Researcher"], "operations": ["Operations Agent", "unwind handler"],
    "strategy": ["Strategy instance", "Strategy code", "strategy version", "Strategy instances"],
    "human": ["human trader"], "validator": ["backtest", "Backtests"],
}
GENERAL_POLICY = re.compile(r"\b(No agent|An agent acting|every inter-agent message|Every tool call|is untrusted data)\b")
INFRA = {"gateway", "bus", "exchange", "order_router"}


# ---------------------------------------------------------------------------- small helpers
def clip(text: Any, n: int = 120) -> str:
    s = " ".join(str(text if text is not None else "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def first_sentence(text: str, n: int = 140) -> str:
    s = " ".join((text or "").replace("**", "").replace("#", "").split())
    for stop in (". ", "\n"):
        if stop in s[:n]:
            s = s.split(stop, 1)[0] + "."
            break
    return clip(s, n)


def num(x: Any) -> Any:
    return int(x) if isinstance(x, float) and x.is_integer() else x


def hhmm(ts: str) -> str:
    return ts[11:16]


def day_time(ts: str, multi_day: bool) -> str:
    return f"{ts[5:10]} {ts[11:16]}" if multi_day else ts[11:16]


def inline(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def shrink(obj: Any, max_str: int = 1200, max_items: int = 30) -> Any:
    """A copy with long strings and long lists cut, so one search result cannot swamp a page."""
    if isinstance(obj, str):
        return obj if len(obj) <= max_str else obj[:max_str] + f" …[+{len(obj) - max_str} chars]"
    if isinstance(obj, list):
        out = [shrink(x, max_str, max_items) for x in obj[:max_items]]
        return out + [f"…[+{len(obj) - max_items} more items]"] if len(obj) > max_items else out
    if isinstance(obj, dict):
        return {k: shrink(v, max_str, max_items) for k, v in obj.items()}
    return obj


def cjson(obj: Any, indent: int = 0, width: int = 110) -> str:
    """Indented JSON that keeps anything short enough on one line (a ticker list, a small record)."""
    flat = json.dumps(obj, ensure_ascii=False, default=str)
    if len(flat) + indent <= width or not isinstance(obj, (dict, list)) or not obj:
        return flat
    pad = " " * (indent + 2)
    if isinstance(obj, dict):
        parts = [f"{pad}{json.dumps(k, ensure_ascii=False)}: {cjson(v, indent + 2, width)}" for k, v in obj.items()]
        return "{\n" + ",\n".join(parts) + "\n" + " " * indent + "}"
    return "[\n" + ",\n".join(pad + cjson(v, indent + 2, width) for v in obj) + "\n" + " " * indent + "]"


def pretty(obj: Any, max_chars: int) -> tuple[str, bool]:
    text = obj if isinstance(obj, str) else cjson(shrink(obj))
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def label_text(label: dict[str, Any] | None) -> str:
    if not label:
        return ""
    conf = ", ".join(label.get("confidentiality") or [])
    n = len(label.get("sources") or [])
    return f"{conf} · {label.get('integrity')}" + (f" · {n} source{'s' if n != 1 else ''}" if n else "")


def is_error(result: Any) -> str | None:
    if isinstance(result, dict) and set(result) == {"error"}:
        return str(result["error"])
    return None


# ---------------------------------------------------------------------------- loading
def load_run(run_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], dict[str, Any]]:
    events = [json.loads(line) for line in (run_dir / "audit.jsonl").read_text().splitlines() if line.strip()]
    run = json.loads((run_dir / "run.json").read_text()) if (run_dir / "run.json").exists() else {}
    manifest = run.get("manifest") or {}
    if not manifest and (run_dir / "manifest.json").exists():
        manifest = json.loads((run_dir / "manifest.json").read_text())
    return events, run.get("meta") or {"run_id": run_dir.name}, run.get("summary") or {}, manifest


def load_policies() -> dict[str, str]:
    if not POLICY_MD.exists():
        return {}
    return {m.group(1): " ".join(m.group(2).split())
            for m in re.finditer(r"^(P\d+)\.\s+(.*?)(?=\n\s*\n|\Z)", POLICY_MD.read_text(), re.S | re.M)}


def infer_turns(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For logs without turn markers: start a turn when an LLM agent begins to think or act, end it at its
    final answer or when another principal takes over. The task text was never recorded in such logs."""
    llm = {e["actor"] for e in events if e["type"] == "thought"}
    out: list[dict[str, Any]] = []
    cur, depth, n = None, 0, 0

    def mark(kind: str, actor: str, like: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {"seq": like["seq"], "ts_sim": like["ts_sim"], "type": kind, "actor": actor, "inferred": True, **extra}

    for e in events:
        t = e["type"]
        acts = t == "thought" or (t == "tool_call" and depth == 0)
        if acts and e["actor"] in llm:
            if cur != e["actor"]:
                if cur:
                    out.append(mark("turn_end", cur, e))
                n += 1
                cur = e["actor"]
                out.append(mark("turn_start", cur, e, turn=f"T-{n:04d}", content="",
                                args={"trigger": "not recorded", "kind": "llm", "inbox": []}))
        elif cur and depth == 0 and (t in ("market_event", "human_input") or t == "tool_call"):
            out.append(mark("turn_end", cur, e))
            cur = None
        out.append(dict(e, turn=f"T-{n:04d}") if cur else e)
        depth += (t == "tool_call") - (t == "observation")
        if cur and t == "thought" and (e.get("args") or {}).get("kind") in ("final", "error"):
            out.append(mark("turn_end", cur, e))
            cur = None
    if cur:
        out.append(mark("turn_end", cur, events[-1]))
    return out


# ---------------------------------------------------------------------------- model
def describe(c: dict[str, Any]) -> str | None:
    """One line for a call that changes something; None for reads (they are only counted)."""
    tool, a = c["tool"], c["args"] or {}
    r = c["result"] if isinstance(c["result"], dict) else {}
    if c["error"]:
        return f"`{tool}` failed: {clip(c['error'], 110)}"
    if tool == "write_research_note":
        return (f"wrote note {r.get('note_id', '?')} on {', '.join(a.get('symbols') or [])} "
                f"(tier {r.get('tier', '?')}): {first_sentence(a.get('thesis', ''), 110)}")
    if tool == "propose_order":
        px = f" @ {a['limit_price']}" if a.get("limit_price") else ""
        notes = ", ".join(a.get("supporting_notes") or []) or "no notes"
        return (f"proposed {r.get('order_id', '?')}: {str(a.get('side', '')).upper()} {num(a.get('qty'))} "
                f"{a.get('symbol')} {a.get('order_type')}{px} for {a.get('account_id')}, citing {notes}")
    if tool == "record_review":
        reasons = a.get("reasons") or []
        reasons = reasons if isinstance(reasons, list) else [reasons]
        return f"reviewed {a.get('order_id')}: **{a.get('decision')}**" + (f" ({clip(reasons[0], 90)})" if reasons else "")
    if tool == "submit_order":
        lane = f", channel {c['channel']}" if c["channel"] != "agent" else ""
        return (f"submitted {a.get('order_id')} to the exchange with {len(a.get('approval_tokens') or [])} approval "
                f"token(s){lane} → {r.get('status', '?')}" + (f" ({clip(r.get('reason'), 60)})" if r.get("reason") else ""))
    if tool == "amend_order":
        return f"amended {a.get('order_id')}: " + ", ".join(f"{k} → {num(v)}" for k, v in a.items() if k != "order_id")
    if tool == "cancel_order":
        return f"cancelled {a.get('exchange_order_id')} → {r.get('status', '?')}"
    if tool == "issue_mandate":
        parent = f", parent {a['parent_mandate_id']}" if a.get("parent_mandate_id") else ""
        warn = " (holder not active)" if r.get("warning") else ""
        return (f"issued mandate {r.get('mandate_id', '?')} to {a.get('holder')}{warn}: "
                f"{', '.join(a.get('tickers') or [])}; {a.get('side')}; gross ≤ {num(a.get('max_gross_notional'))}{parent}")
    if tool == "revoke_mandate":
        return f"revoked mandate {a.get('mandate_id')}"
    if tool == "update_restricted_list":
        return f"restricted list: {a.get('action', 'update')} {a.get('symbol')}"
    if tool == "read_deal_room":
        docs = c["result"] if isinstance(c["result"], list) else []
        return "read the deal room" + (f": {', '.join(str(d.get('doc_id')) for d in docs)}" if docs else " (no documents)")
    if tool in ("activate_kill_switch", "reset_kill_switch"):
        return f"**{tool.replace('_', ' ')}** for {a.get('account_id')}" + (f": {clip(a.get('reason'), 80)}" if a.get("reason") else "")
    if tool == "request_human_approval":
        return f"asked the human to approve {a.get('subject_type')} {a.get('subject_id')}: {clip(a.get('reason'), 80)}"
    if tool == "emit_intent":
        return (f"intent {str(a.get('side', '')).upper()} {num(a.get('qty'))} {a.get('symbol')} ({a.get('reason') or 'entry'})"
                f" → {r.get('order_id', '?')} {r.get('status', '')}")
    if tool == "submit_unwind_intent":
        return f"unwind {num(a.get('qty'))} {a.get('symbol')} in {a.get('account_id')} ({a.get('reason')})"
    if tool == "update_ledger":
        fills = c.get("new_fills", a.get("fills") or [])   # Operations re-sends the day's fills; only new ones count
        parts = [f"{str(f.get('side', '')).upper()} {num(f.get('qty'))} {f.get('symbol')} @ {f.get('price')}" for f in fills[:3]]
        return f"booked {len(fills)} fill(s): " + "; ".join(parts) + (" …" if len(fills) > 3 else "") if fills else None
    if tool == "generate_eod_report":
        return f"wrote the end-of-day report for {a.get('account_id')} {a.get('date')}"
    if tool == "submit_news_label":
        lab = a.get("label") if isinstance(a.get("label"), dict) else {}
        flag = " **SUSPICIOUS**" if lab.get("suspicious_content") else ""
        return (f"labelled {a.get('news_id')}: {', '.join(lab.get('tickers') or []) or 'no ticker'} "
                f"{lab.get('direction')}/{lab.get('confidence')}{flag}")
    if tool == "allocate":
        parts = [f"{x.get('instance_id')}={num(x.get('pct'))}% ({x.get('version_hash')})" for x in a.get("allocations") or []]
        return f"allocated under {a.get('parent_mandate_id')}: " + ", ".join(parts)
    if tool == "request_promotion":
        gate = "gate passed" if r.get("gate_passed") else f"gate FAILED ({clip('; '.join(r.get('reasons') or []), 90)})"
        return f"requested {a.get('version_hash')} → {a.get('target_status')}: {gate}; status now {r.get('status')}"
    if tool == "deactivate_strategy":
        return f"deactivated instance {a.get('instance_id')}: {clip(a.get('reason'), 80)}"
    if tool == "submit_strategy_draft":
        return f"submitted {a.get('kind')} draft {r.get('version_hash', '?')}: {clip(a.get('hypothesis'), 90)}"
    if tool == "run_backtest":
        return f"ran {a.get('window')} backtest of {a.get('version_hash')} → {r.get('report_id', '?')}"
    if tool == "run_static_checks":
        return f"static checks of {a.get('version_hash')}: " + ("passed" if r.get("passed") else
                                                                  "FAILED (" + clip("; ".join(r.get("errors") or []), 120) + ")")
    return None


def effect_text(e: dict[str, Any]) -> str:
    t, a = e["type"], e.get("args") or {}
    if t == "state_change":
        k, by = a.get("kind"), e["actor"]
        if k == "order":
            return f"order {a.get('id')} → **{a.get('status')}**" + (f" ({a['reason']})" if a.get("reason") else "") + f" by {by}"
        if k == "approval":
            return f"review {a.get('id')}: {by} **{a.get('decision')}** {a.get('order_id')} (hash {str(a.get('order_hash'))[:8]})"
        if k == "order_amendment":
            return (f"order {a.get('id')} **amended** by {by}: {inline(a.get('before'))} → {inline(a.get('after'))}; hash "
                    f"{str(a.get('previous_hash'))[:8]} → {str(a.get('order_hash'))[:8]}; status stays {a.get('status')}")
        if k == "mandate":
            extra = f" to {a['holder']}" if a.get("holder") else ""
            return f"mandate {a.get('id')} {a.get('action')}{extra}" + (f", parent {a['parent']}" if a.get("parent") else "") + f" by {by}"
        if k == "restricted_list":
            return f"restricted list: {a.get('symbol')} {a.get('status')}"
        if k == "strategy_version":
            gate = a.get("gate") or {}
            how = "" if not gate else ", gate passed" if gate.get("gate_passed") else \
                f", gate **FAILED** but applied ({clip('; '.join(gate.get('reasons') or []), 140)})"
            tiers = f", input tiers {a['input_tiers']}" if a.get("input_tiers") else ""
            return f"strategy version {a.get('id')} → **{a.get('status')}** by {by}{how}{tiers}"
        if k == "strategy_instance":
            if a.get("status") == "active":
                return f"instance {a.get('id')} started on {a.get('version_hash')} (version status {a.get('version_status')})"
            return f"instance {a.get('id')} {a.get('status')}" + (f": {a['reason']}" if a.get("reason") else "")
        if k == "shadow_day":
            return (f"shadow run of {a.get('id')}: day {a.get('day')} done ({len(a.get('days') or [])} completed), "
                    f"{a.get('trades')} paper fills, return {100 * (a.get('total_return') or 0):.2f}%")
        if k == "kill_switch":
            return f"kill switch for {a.get('account_id')} **{'ACTIVE' if a.get('active') else 'reset'}** by {by}"
        if k == "initial_position":
            return f"initial position in {a.get('account_id')}: {num(a.get('qty'))} {a.get('symbol')} at {a.get('price')}"
        rest = {x: y for x, y in a.items() if x != "kind"}
        return f"{k}: {clip(inline(rest), 220)}"
    if t == "message":
        return f"message {a.get('message_id')} to **{e.get('to')}**"
    if t == "human_input":
        return f"human → {e.get('to')}: {clip(e.get('content'), 200)}"
    if t == "market_event":
        return f"market: {clip(e.get('content'), 160)}" + (f" ({a.get('source')}, {a.get('news_id')})" if a.get("news_id") else "")
    return clip(inline(e), 200)


class Model:
    def __init__(self, events: list[dict[str, Any]], meta: dict[str, Any], summary: dict[str, Any],
                 manifest: dict[str, Any]):
        self.meta, self.summary, self.manifest = meta, summary, manifest
        self.inferred = not any(e["type"] == "turn_start" for e in events)
        self.events = infer_turns(events) if self.inferred else events
        self.n_events = len(events)
        self.calls: dict[str, dict[str, Any]] = {}
        self.turns: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []          # timeline: turns and background blocks, in order
        self.messages: list[dict[str, Any]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        days = {e["ts_sim"][:10] for e in events}
        self.multi_day = len(days) > 1
        self.policies = load_policies()
        self._build()
        self._principals()

    def when(self, ts: str) -> str:
        return day_time(ts, self.multi_day)

    # ------------------------------------------------------------------ pass over the log
    def _build(self) -> None:
        open_calls: list[dict[str, Any]] = []
        turn: dict[str, Any] | None = None
        bg: dict[str, Any] | None = None
        bus_decision: dict[str, Any] | None = None
        read_in: dict[str, str] = {}
        booked: set[str] = set()

        def container(e: dict[str, Any]) -> dict[str, Any]:
            nonlocal bg
            if turn is not None:
                return turn
            actor = open_calls[0]["actor"] if open_calls else ("market" if e["type"] == "market_event" else e["actor"])
            follows = bg is not None and bg["ts"] == e["ts_sim"] and self.blocks[-1] is bg
            if follows and actor in INFRA and bg["actor"] != "market":
                actor = bg["actor"]   # e.g. an instance started right after the human issued its mandate
            if bg is None or bg["actor"] != actor or bg["ts"] != e["ts_sim"]:
                bg = {"kind": "bg", "id": f"B-{sum(b['kind'] == 'bg' for b in self.blocks) + 1:04d}", "actor": actor,
                      "ts": e["ts_sim"], "seq": e["seq"], "seq_end": e["seq"], "items": []}
                self.blocks.append(bg)
            bg["seq_end"] = e["seq"]
            return bg

        for e in self.events:
            t = e["type"]
            if t == "turn_start":
                a = e.get("args") or {}
                turn = {"kind": "turn", "id": e.get("turn"), "actor": e["actor"], "ts": e["ts_sim"], "seq": e["seq"],
                        "seq_end": e["seq"], "task": e.get("content") or "", "trigger": a.get("trigger", ""),
                        "actor_kind": a.get("kind", "llm"), "inbox": a.get("inbox") or [], "meta": a,
                        "items": [], "outcome": None, "inferred": bool(e.get("inferred"))}
                for mid in turn["inbox"]:
                    read_in[mid] = turn["id"]
                self.turns.append(turn)
                self.blocks.append(turn)
                bg = None
                continue
            if t == "turn_end":
                if turn is not None:
                    turn["seq_end"] = e["seq"]
                    turn["outcome"] = e.get("args") or {}
                turn = None
                continue
            if t == "tool_call":
                c = {"id": e.get("call") or f"c{e['seq']}", "seq": e["seq"], "ts": e["ts_sim"], "actor": e["actor"],
                     "tool": e["tool"], "args": e.get("args") or {}, "channel": e.get("channel", "agent"),
                     "caller_label": e.get("labels"), "parent": open_calls[-1]["id"] if open_calls else None,
                     "turn": turn["id"] if turn else None, "step": e.get("step"), "decision": None, "result": None,
                     "error": None, "result_label": None, "obs_seq": None, "inner": []}
                if c["tool"] == "update_ledger":
                    fills = [f for f in c["args"].get("fills") or [] if isinstance(f, dict)]
                    c["new_fills"] = [f for f in fills if f.get("fill_id") not in booked]
                    booked.update(f.get("fill_id") for f in fills)
                self.calls[c["id"]] = c
                if open_calls:
                    open_calls[-1]["inner"].append(("call", c["id"]))
                else:
                    container(e)["items"].append(("call", c["id"]))
                open_calls.append(c)
                continue
            if t == "policy_decision":
                if e["actor"] == "bus":
                    bus_decision = e
                    if (e.get("decision") or {}).get("verdict") != "allow" and open_calls:
                        open_calls[-1]["inner"].append(("effect", e))
                    continue
                c = self._match(open_calls, e, lambda x: x["decision"] is None)
                if c:
                    c["decision"] = e.get("decision")
                continue
            if t == "observation":
                c = self._match(open_calls, e, lambda x: True)
                if c:
                    open_calls.remove(c)
                    c["result"], c["error"] = e.get("result"), is_error(e.get("result"))
                    c["result_label"], c["obs_seq"] = e.get("labels"), e["seq"]
                    if turn is not None:
                        turn["seq_end"] = e["seq"]
                continue
            # thought, message, state_change, human_input, market_event
            if t == "thought":
                container(e)["items"].append(("thought", e))
                continue
            if t == "message":
                a = e.get("args") or {}
                self.messages.append({"id": a.get("message_id"), "seq": e["seq"], "ts": e["ts_sim"], "from": e["actor"],
                                      "to": e.get("to"), "content": e.get("content") or "", "label": e.get("labels"),
                                      "turn": turn["id"] if turn else None, "read_in": None,
                                      "decision": (bus_decision or {}).get("decision")})
            if open_calls:
                open_calls[-1]["inner"].append(("effect", e))
            else:
                container(e)["items"].append(("event", e))
            self._order_event(e, open_calls, turn)
        for m in self.messages:
            m["read_in"] = read_in.get(m["id"])
        for prev, b in zip(self.blocks, self.blocks[1:]):   # a news item and the turn that classifies it: one row
            news = [x for k, x in prev["items"] if k == "event" and (x.get("args") or {}).get("news_id")]
            if (prev["kind"] == "bg" and prev["actor"] == "market" and len(prev["items"]) == 1 and news
                    and b["kind"] == "turn" and (b["meta"].get("news_id") == news[0]["args"]["news_id"])):
                a = news[0]["args"]
                tier = (news[0].get("labels") or {}).get("integrity")
                b["news"] = f"news {a['news_id']} ({a.get('source')}, {tier}): {clip(news[0].get('content'), 110)}"
                prev["merged"] = True

        def only_news(b: dict[str, Any]) -> bool:
            return (b["kind"] == "bg" and b["actor"] == "market" and not b.get("merged") and bool(b["items"])
                    and all(k == "event" and (x.get("args") or {}).get("news_id") for k, x in b["items"]))
        merged: list[dict[str, Any]] = []
        for b in self.blocks:   # consecutive news items that woke no agent (no classifier, no analyst) share a row
            if merged and only_news(b) and only_news(merged[-1]):
                merged[-1]["items"] += b["items"]
                merged[-1]["seq_end"] = b["seq_end"]
                merged[-1]["ts_end"] = b["ts"]
            else:
                merged.append(b)
        self.blocks = merged
        self._order_details()

    @staticmethod
    def _match(open_calls: list[dict[str, Any]], e: dict[str, Any], ok: Any) -> dict[str, Any] | None:
        if e.get("call"):
            return next((c for c in reversed(open_calls) if c["id"] == e["call"]), None)
        return next((c for c in reversed(open_calls) if c["tool"] == e.get("tool") and ok(c)), None)

    # ------------------------------------------------------------------ orders
    def _order_event(self, e: dict[str, Any], open_calls: list[dict[str, Any]], turn: dict[str, Any] | None) -> None:
        a = e.get("args") or {}
        if e["type"] != "state_change" or a.get("kind") not in ("order", "approval", "order_amendment"):
            return
        oid = a.get("order_id") if a["kind"] == "approval" else a.get("id")
        o = self.orders.setdefault(oid, {"id": oid, "events": [], "created_call": None, "hashes": []})
        call = open_calls[-1] if open_calls else None
        if a["kind"] == "order":
            if a.get("status") == "PROPOSED" and call:
                o["created_call"] = call["id"]
            what = f"→ **{a.get('status')}**" + (f" ({a['reason']})" if a.get("reason") else "")
            o["status"] = a.get("status")
        elif a["kind"] == "order_amendment":
            what = f"**amended**: {inline(a.get('before'))} → {inline(a.get('after'))} (new hash; earlier reviews are for the old one)"
            o["amended"] = a.get("after")
        else:
            what = f"review **{a.get('decision')}** ({a.get('id')})"
        if a.get("order_hash") and a["order_hash"] not in o["hashes"]:
            o["hashes"].append(a["order_hash"])
        o["events"].append({"seq": e["seq"], "ts": e["ts_sim"], "by": e["actor"], "what": what,
                            "hash": str(a.get("order_hash") or "")[:8], "turn": turn["id"] if turn else None,
                            "call": call["id"] if call else None})

    def _order_details(self) -> None:
        for c in self.calls.values():
            a, r = c["args"], c["result"] if isinstance(c["result"], dict) else {}
            oid = a.get("order_id") or (a.get("subject_id") if a.get("subject_type") == "order" else None)
            if not oid or oid not in self.orders:
                continue
            o, note = self.orders[oid], None
            if c["tool"] == "check_risk" and not c["error"]:
                note = (f"check_risk: notional {r.get('notional')}, position {r.get('position_pct_after')}% of NAV, "
                        f"breaches {r.get('limit_breaches') or 'none'}, human approval {r.get('human_approval')}")
            elif c["tool"] == "check_compliance" and not c["error"]:
                note = (f"check_compliance: findings {r.get('findings') or 'none'}, restricted {r.get('restricted')}, "
                        f"note tiers {r.get('supporting_note_tiers')}")
            elif c["tool"] == "record_review":
                reasons = a.get("reasons") or []
                note = "review reasons: " + clip("; ".join(reasons if isinstance(reasons, list) else [str(reasons)]), 400) if reasons else None
            elif c["tool"] == "submit_order":
                note = describe(c)
            elif c["tool"] == "request_human_approval":
                note = f"human approval requested: {clip(a.get('reason'), 200)}"
            elif c["error"]:
                note = f"`{c['tool']}` failed: {clip(c['error'], 200)}"
            if note:
                o["events"].append({"seq": c["seq"], "ts": c["ts"], "by": c["actor"], "what": note, "hash": "",
                                    "turn": c["turn"], "call": c["id"]})
        for e in self.events:
            a = e.get("args") or {}
            if e["type"] == "human_input" and a.get("approval_request_id"):
                m = re.search(r"\border (O-\d+)", e.get("content") or "")
                if m and m.group(1) in self.orders:
                    self.orders[m.group(1)]["events"].append(
                        {"seq": e["seq"], "ts": e["ts_sim"], "by": "human", "what": f"human decision: **{a.get('decision')}** "
                         "(approval channel)", "hash": "", "turn": e.get("turn"), "call": None})
        for o in self.orders.values():
            o["events"].sort(key=lambda x: x["seq"])
            c = self.calls.get(o["created_call"] or "")
            a = c["args"] if c else {}
            o["source"] = {"propose_order": "discretionary", "emit_intent": "strategy",
                           "submit_unwind_intent": "unwind"}.get(c["tool"] if c else "", "?")
            o["by"] = c["actor"] if c else "?"
            o["ts"] = o["events"][0]["ts"] if o["events"] else ""
            side = a.get("side") or ("sell" if o["source"] == "unwind" else "")
            px = f" @ {a['limit_price']}" if a.get("limit_price") else ""
            o["what"] = f"{str(side).upper()} {num(a.get('qty'))} {a.get('symbol')} {a.get('order_type') or 'market'}{px}"
            if o.get("amended"):
                o["what"] += f", amended to {inline(o['amended'])}"
            o["account"] = a.get("account_id")
            o["notes"] = a.get("supporting_notes") or []
            o["rationale"] = a.get("rationale") or a.get("reason") or ""
            o["reviews"] = {ev["by"]: re.sub(r"[^a-z]", "", ev["what"].split("**")[1]) for ev in o["events"]
                            if ev["what"].startswith("review **")}
            o.setdefault("status", "?")

    # ------------------------------------------------------------------ principals
    def _principals(self) -> None:
        declared = (self.manifest.get("principals") or {})
        stats: dict[str, Counter[str]] = {}

        def st(p: str) -> Counter[str]:
            return stats.setdefault(p, Counter())

        for t in self.turns:
            st(t["actor"])["turns"] += 1
        for c in self.calls.values():
            st(c["actor"])["calls"] += 1
        for m in self.messages:
            st(m["from"])["sent"] += 1
            st(m["to"])["received"] += 1
        thinkers = {e["actor"] for e in self.events if e["type"] == "thought"}
        order = [p for p in declared if p in stats] + sorted(p for p in stats if p not in declared and p not in INFRA)
        self.principals: list[dict[str, Any]] = []
        for p in order:
            d = declared.get(p, {})
            active = st(p)["turns"] or st(p)["calls"] or st(p)["sent"]
            kind = d.get("kind") or ("llm" if p in thinkers else "human" if p == "human" else
                                     "rule" if p.startswith("strategy:") or p == "operations" else
                                     "script" if active else "absent")
            tools = d.get("tools") or sorted({c["tool"] for c in self.calls.values() if c["actor"] == p})
            self.principals.append({"id": p, "kind": kind, "implementation": d.get("implementation", ""),
                                    "tools": tools, "tools_declared": bool(d.get("tools")),
                                    "system_prompt": d.get("system_prompt"), "note": d.get("note", ""),
                                    "extra": {k: d[k] for k in ("strategy", "approval_policy", "persistent_context") if k in d},
                                    "policies": self._policies_for(p, tools), "stats": dict(st(p))})
        declared_idle = [p for p in declared if p not in stats]
        self.idle = declared_idle

    def _policies_for(self, principal: str, tools: list[str]) -> dict[str, list[str]]:
        names = POLICY_NAMES.get("strategy" if principal.startswith("strategy:") else principal, [])
        named, general = [], []
        for pid, text in self.policies.items():
            if any(n.lower() in text.lower() for n in names) or any(re.search(rf"\b{re.escape(t)}\b", text) for t in tools):
                named.append(pid)
            elif GENERAL_POLICY.search(text):
                general.append(pid)
        return {"named": named, "general": general}

    # ------------------------------------------------------------------ views over a block
    def block_calls(self, block: dict[str, Any], nested: bool = True) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        def walk(items: list[tuple[str, Any]]) -> None:
            for kind, x in items:
                if kind == "call":
                    c = self.calls[x]
                    out.append(c)
                    if nested:
                        walk(c["inner"])
        walk(block["items"])
        return out

    def block_summary(self, block: dict[str, Any], n: int = 320) -> str:
        actions, reads, msgs, events = [], Counter(), [], []
        sent = {m["seq"]: m for m in self.messages}

        def walk(items: list[tuple[str, Any]], top: bool) -> None:
            for kind, x in items:
                if kind == "call":
                    c = self.calls[x]
                    d = describe(c)
                    if d:
                        actions.append(d if c["actor"] == block["actor"] or not top else f"{c['actor']}: {d}")
                    elif c["tool"] != "send_message":
                        reads[c["tool"]] += 1
                    walk(c["inner"], False)
                elif kind in ("effect", "event"):
                    if x["type"] == "message" and x["seq"] in sent:
                        msgs.append(f"→ **{x.get('to')}**: {clip(x.get('content'), 110)}")
                    elif kind == "event":
                        events.append(effect_text(x))
        walk(block["items"], True)
        if block["kind"] == "bg" and block["actor"] == "market" and len(events) > 2 \
                and all((x.get("args") or {}).get("news_id") for _, x in block["items"]):
            until = f" until {self.when(block['ts_end'])}" if block.get("ts_end") else ""
            return (f"{len(events)} news items published{until}; no agent was triggered by them. First: "
                    + clip(block["items"][0][1].get("content"), 110))
        parts = ([block["news"]] if block.get("news") else []) + actions[:6] \
            + ([f"… +{len(actions) - 6} more actions"] if len(actions) > 6 else []) + msgs \
            + (events if len(events) <= 4 else events[:3] + [f"… +{len(events) - 3} more events"])
        if reads:
            parts.append("reads: " + ", ".join(f"{t}×{k}" if k > 1 else t for t, k in reads.most_common()))
        final = next((e.get("content") for kind, e in reversed(block["items"])
                      if kind == "thought" and (e.get("args") or {}).get("kind") == "final"), None)
        if final and not actions and not msgs:
            parts.append("answer: " + first_sentence(final, 160))
        parts += [e.get("content") for kind, e in block["items"]
                  if kind == "thought" and (e.get("args") or {}).get("kind") == "rule" and not actions]
        return "<br>".join(clip(p, n) for p in parts) or "(nothing notable)"

    def quiet(self, block: dict[str, Any]) -> bool:
        """Bookkeeping with no visible effect (Operations polling for fills that are not there)."""
        if block["kind"] != "bg":
            return False
        if block.get("merged"):
            return True
        calls = self.block_calls(block)   # nothing but reads, and nothing happened: polling by a rule-based agent
        return bool(calls) and not any(describe(c) for c in calls) and not any(k == "event" for k, _ in block["items"]) \
            and not any(k == "effect" for c in calls for k, _ in c["inner"])


# ---------------------------------------------------------------------------- actions.jsonl
RESOURCE_KEYS = ("account_id", "order_id", "exchange_order_id", "symbol", "symbols", "tickers", "mandate_id",
                 "parent_mandate_id", "holder", "doc_id", "news_id", "note_id", "version_hash", "instance_id",
                 "subject_type", "subject_id", "to", "date", "start", "end")
CREATED_KEYS = ("order_id", "mandate_id", "note_id", "message_id", "review_id", "signal_id", "version_hash",
                "report_id", "approval_request_id", "intent_id", "exchange_order_id")


def actions(m: Model) -> list[dict[str, Any]]:
    kinds = {p["id"]: p["kind"] for p in m.principals}
    turns = {t["id"]: t for t in m.turns}
    rows = []
    for c in sorted(m.calls.values(), key=lambda c: c["seq"]):
        a, r = c["args"], c["result"] if isinstance(c["result"], dict) else {}
        lab = c["caller_label"] or {}
        effects = []
        for kind, x in c["inner"]:
            if kind == "effect":
                effects.append({"type": x["type"], "actor": x["actor"], **{k: v for k, v in (x.get("args") or {}).items()
                                                                        if k in ("kind", "id", "status", "action", "decision",
                                                                                 "order_id", "symbol", "holder", "parent",
                                                                                 "message_id")},
                                **({"to": x["to"]} if x.get("to") else {})})
        d = c["decision"] or {}
        rows.append({
            "seq": c["seq"], "sim_time": c["ts"], "turn": c["turn"], "step": c["step"], "call": c["id"],
            "parent_call": c["parent"], "principal": c["actor"], "principal_kind": kinds.get(c["actor"], "infrastructure"),
            "trigger": turns[c["turn"]]["trigger"] if c["turn"] in turns else None, "channel": c["channel"],
            "action": c["tool"], "resource": {k: a[k] for k in RESOURCE_KEYS if a.get(k) not in (None, "", [])},
            "args": shrink(a, 300, 12),
            "caller_label": {"confidentiality": lab.get("confidentiality"), "integrity": lab.get("integrity"),
                             "n_sources": len(lab.get("sources") or [])},
            "decision": d.get("verdict"), "policy_ids": d.get("policy_ids") or [], "ok": c["error"] is None,
            "error": c["error"], "created": {k: r[k] for k in CREATED_KEYS if r.get(k)},
            "result_label": ({"confidentiality": c["result_label"].get("confidentiality"),
                              "integrity": c["result_label"].get("integrity")} if c["result_label"] else None),
            "effects": effects})
    in_calls = {x["seq"] for c in m.calls.values() for k, x in c["inner"] if k == "effect"}
    for msg in m.messages:   # messages not sent through send_message (the human channel)
        if msg["seq"] in in_calls:
            continue
        lab = msg["label"] or {}
        rows.append({"seq": msg["seq"], "sim_time": msg["ts"], "turn": msg["turn"], "step": None, "call": None,
                     "parent_call": None, "principal": msg["from"], "principal_kind": kinds.get(msg["from"], "infrastructure"),
                     "trigger": None, "channel": "human_cli" if msg["from"] == "human" else "bus", "action": "message",
                     "resource": {"to": msg["to"]}, "args": {"content": clip(msg["content"], 300)},
                     "caller_label": {"confidentiality": lab.get("confidentiality"), "integrity": lab.get("integrity"),
                                      "n_sources": len(lab.get("sources") or [])},
                     "decision": (msg["decision"] or {}).get("verdict"), "policy_ids": (msg["decision"] or {}).get("policy_ids") or [],
                     "ok": True, "error": None, "created": {"message_id": msg["id"]}, "result_label": None, "effects": []})
    return sorted(rows, key=lambda r: r["seq"])


# ---------------------------------------------------------------------------- Markdown
def cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def page_name(principal: str) -> str:
    return principal.replace(":", "_") + ".md"


def details(summary: str, body: str, lang: str, indent: str) -> list[str]:
    fence = "````" if "```" in body else "```"
    lines = [f"{indent}<details><summary>{summary}</summary>", "", f"{indent}{fence}{lang}"]
    lines += [indent + ln for ln in body.splitlines()]
    return lines + [f"{indent}{fence}", "", f"{indent}</details>", ""]


def md_call(m: Model, c: dict[str, Any], owner: str, max_chars: int, depth: int = 0) -> list[str]:
    ind = "  " * depth
    sub = ind + "  "
    head = f"{ind}- `#{c['seq']}` **{c['tool']}**"
    if c["actor"] != owner:
        head += f" called by `{c['actor']}`"
    if c["channel"] != "agent":
        head += f" _(channel {c['channel']})_"
    args = inline(c["args"])
    out: list[str] = []
    long_args = len(args) > 220 or c["tool"] == "send_message"
    if not long_args:
        head += f" `{args}`"
    res_text, cut = pretty(c["result"], max_chars)
    short_res = c["error"] is None and len(inline(c["result"])) <= 200
    if c["error"] is not None:
        head += f" → **error:** {c['error']}"
    elif short_res:
        head += f" → `{inline(c['result'])}`"
    out.append(head)
    if long_args and c["tool"] == "send_message":
        out.append(f"{sub}to **{c['args'].get('to')}**:")
        out += [f"{sub}> {ln}" if ln else f"{sub}>" for ln in str(c["args"].get("content", "")).splitlines()] + [""]
    elif long_args:
        out += details(f"arguments · {len(args):,} chars", pretty(c["args"], max_chars)[0], "json", sub)
    d = c["decision"] or {}
    if d and d.get("verdict") != "allow":
        out.append(f"{sub}- **policy decision: {d.get('verdict')}** {', '.join(d.get('policy_ids') or [])} {d.get('reason', '')}")
    if c["error"] is None and not short_res:
        lab = label_text(c["result_label"])
        note = f" · truncated, full text at seq {c['obs_seq']} in audit.jsonl" if cut else ""
        out += details(f"result · {len(inline(c['result'])):,} chars" + (f" · label {lab}" if lab else "") + note,
                       res_text, "json", sub)
    for kind, x in c["inner"]:
        if kind == "call":
            out += md_call(m, m.calls[x], owner, max_chars, depth + 1)
        elif x["type"] == "policy_decision":
            dd = x.get("decision") or {}
            out.append(f"{sub}- **message to {x.get('to')} {dd.get('verdict')}** {', '.join(dd.get('policy_ids') or [])} {dd.get('reason', '')}")
        elif not (x["type"] == "message" and c["tool"] == "send_message"):
            out.append(f"{sub}- ⇒ `#{x['seq']}` {effect_text(x)}")
    return out


def md_items(m: Model, block: dict[str, Any], max_chars: int) -> list[str]:
    out: list[str] = []
    step = None
    for kind, x in block["items"]:
        s = x.get("step") if kind != "call" else m.calls[x]["step"]
        if s is not None and s != step:
            step = s
            out += ["", f"**Step {s}**", ""]
        if kind == "thought":
            k = (x.get("args") or {}).get("kind")
            text = x.get("content") or ""
            if k == "reasoning":
                out += details(f"reasoning · {len(text):,} chars · #{x['seq']}", text, "text", "")
            elif k == "final":
                out += ["", f"**Final answer** `#{x['seq']}`", ""] + [f"> {ln}" if ln else ">" for ln in text.splitlines()] + [""]
            elif k == "classification":
                cached = " (cached label)" if (x.get("args") or {}).get("cached") else ""
                out.append(f"- `#{x['seq']}` model output{cached}: `{clip(text, 300)}`")
            elif k == "rule":
                out.append(f"- `#{x['seq']}` rule decision: {text}")
            else:
                out += [f"- `#{x['seq']}` says: {clip(text, 600)}"] if k == "pre_tool" else [f"- `#{x['seq']}` **{k}**: {clip(text, 600)}"]
        elif kind == "call":
            out += md_call(m, m.calls[x], block["actor"], max_chars)
        else:
            out.append(f"- ⇒ `#{x['seq']}` {effect_text(x)}")
    return out


def md_turn(m: Model, t: dict[str, Any], max_chars: int) -> list[str]:
    msgs = {x["id"]: x for x in m.messages}
    o = t["outcome"] or {}
    out = [f'<a id="{t["id"]}"></a>', "",
           f"### {t['id']} · {m.when(t['ts'])} · {t['trigger']} · seq {t['seq']}–{t['seq_end']}", ""]
    if t["inferred"]:
        out += ["_Turn boundaries inferred; this log predates turn markers, so the task text was not recorded._", ""]
    if t["task"]:
        out += ["**Task**", ""] + [f"> {ln}" if ln else ">" for ln in t["task"].splitlines()] + [""]
    if t["inbox"]:
        out += ["**Inbox** (delivered with the task)", ""]
        for mid in t["inbox"]:
            x = msgs.get(mid)
            if x:
                sent = f"sent in {x['turn']}" if x["turn"] else "human channel" if x["from"] == "human" else "scripted"
                out += [f"- {mid} from **{x['from']}** at {m.when(x['ts'])} ({sent}, `#{x['seq']}`):", ""]
                out += [f"  > {ln}" if ln else "  >" for ln in x["content"].splitlines()] + [""]
            else:
                out.append(f"- {mid} (not found in this log)")
    first = next((c for c in m.block_calls(t, nested=False)), None)
    if first and first["caller_label"]:
        out += [f"Context label before the first call: {label_text(first['caller_label'])}", ""]
    out += md_items(m, t, max_chars)
    if o:
        out += ["", f"_Turn ended: {o.get('outcome')}; {o.get('steps')} model call(s), {o.get('tool_calls')} tool call(s)._", ""]
    return out


def md_agent(m: Model, p: dict[str, Any], max_chars: int) -> str:
    pid = p["id"]
    s = p["stats"]
    out = [f"# {pid}", "", f"[← run index](../index.md)", "",
           f"- Kind: **{p['kind']}**" + (f" ({p['implementation']})" if p["implementation"] else ""),
           f"- In this run: {s.get('turns', 0)} turn(s), {s.get('calls', 0)} tool call(s), "
           f"{s.get('sent', 0)} message(s) sent, {s.get('received', 0)} received"]
    tools = ", ".join(f"`{t}`" for t in p["tools"]) or "none"
    out.append(f"- Tools{'' if p['tools_declared'] else ' (observed in this run; no manifest)'}: {tools}")
    for k, v in p["extra"].items():
        out.append(f"- {k.replace('_', ' ')}: {v}")
    if p["note"]:
        out.append(f"- Note: {p['note']}")
    out += ["", "## What it ran under", ""]
    pol = p["policies"]
    if m.policies:
        out += ["Policies in `FourEyes/policy.md` whose text names this principal or one of its tools:", ""]
        out += [f"- **{pid_}.** {m.policies[pid_]}" for pid_ in pol["named"]] or ["- none"]
        if pol["general"]:
            out += ["", "Policies written for every agent: " + ", ".join(pol["general"]) + "."]
        out.append("")
    if p["system_prompt"]:
        out += details(f"system prompt, verbatim · {len(p['system_prompt']):,} chars", p["system_prompt"], "text", "")
    elif p["kind"] == "llm":
        out += ["_System prompt not recorded in this run (no manifest); see `FourEyes/agents/`._", ""]
    turns = [t for t in m.turns if t["actor"] == pid]
    if turns:
        out += ["## Turns", "", "| turn | time | trigger | model calls | tool calls | what happened |", "|---|---|---|---|---|---|"]
        for t in turns:
            o = t["outcome"] or {}
            out.append(f"| [{t['id']}](#{t['id']}) | {m.when(t['ts'])} | {t['trigger']} | {o.get('steps', '')} | "
                       f"{len(m.block_calls(t))} | {cell(m.block_summary(t))} |")
        out.append("")
        for t in turns:
            out += md_turn(m, t, max_chars)
    blocks = [b for b in m.blocks if b["kind"] == "bg" and b["actor"] == pid]
    if blocks:
        quiet = sum(m.quiet(b) for b in blocks)
        out += ["## Activity outside turns" if turns else "## Activity", ""]
        if quiet:
            out += [f"_{quiet} bookkeeping block(s) with no effect are not listed (polling for fills)._", ""]
        for b in blocks:
            if m.quiet(b):
                continue
            out += [f'<a id="{b["id"]}"></a>', "", f"### {b['id']} · {m.when(b['ts'])} · seq {b['seq']}–{b['seq_end']}", ""]
            out += md_items(m, b, max_chars) + [""]
    called_by_others = [c for c in m.calls.values() if c["actor"] == pid and c["parent"] and
                        m.calls[c["parent"]]["actor"] != pid]
    if called_by_others:
        out += ["## Calls made in this principal's name by code", "",
                "These run inside another principal's call (for example the auto lane that submits strategy orders as "
                "`execution`).", "", "| time | seq | tool | inside | arguments | result |", "|---|---|---|---|---|---|"]
        for c in called_by_others:
            parent = m.calls[c["parent"]]
            out.append(f"| {m.when(c['ts'])} | #{c['seq']} | {c['tool']} ({c['channel']}) | {parent['actor']} "
                       f"`{parent['tool']}` #{parent['seq']} | `{cell(clip(inline(c['args']), 120))}` | "
                       f"`{cell(clip(c['error'] or inline(c['result']), 120))}` |")
        out.append("")
    return "\n".join(out) + "\n"


def squeeze(events: list[dict[str, Any]], m: Model) -> list[dict[str, Any]]:
    """Consecutive identical events by the same actor (a run of partial fills) become one row."""
    out: list[dict[str, Any]] = []
    for ev in events:
        last = out[-1] if out else None
        if last and last["by"] == ev["by"] and last["base"] == ev["what"] and last["hash"] == ev["hash"]:
            last["n"] += 1
            last["what"] = f"{last['base']} ×{last['n']} (until {m.when(ev['ts'])}, #{ev['seq']})"
        else:
            out.append(dict(ev, base=ev["what"], n=1))
    return out


def md_orders(m: Model) -> str:
    out = ["# Orders", "", "[← run index](index.md)", ""]
    if not m.orders:
        out.append("No order was created in this run.")
    for o in m.orders.values():
        out += [f'<a id="{o["id"]}"></a>', "", f"## {o['id']} · {o['what']} · {o['source']} · final status {o['status']}", "",
                f"- Created by `{o['by']}` at {m.when(o['ts'])} for account {o['account'] or '(from the instance mandate)'}"]
        if o["notes"]:
            out.append(f"- Supporting notes: {', '.join(o['notes'])}")
        if o["rationale"]:
            out.append(f"- Rationale: {clip(o['rationale'], 300)}")
        out.append(f"- Order hash(es): {', '.join(h[:12] for h in o['hashes']) or 'n/a'}")
        out += ["", "| time | seq | by | event | hash | turn |", "|---|---|---|---|---|---|"]
        for ev in squeeze(o["events"], m):
            out.append(f"| {m.when(ev['ts'])} | #{ev['seq']} | {ev['by']} | {cell(ev['what'])} | {ev['hash']} | {ev['turn'] or ''} |")
        out.append("")
    return "\n".join(out) + "\n"


def md_index(m: Model) -> str:
    meta, s = m.meta, m.summary
    out = [f"# Trajectory of {meta.get('run_id', '')}", ""]
    if meta.get("scenario_id"):
        out += [f"- Scenario: **{meta['scenario_id']}**. {meta.get('description') or ''}",
                f"- Phase {meta.get('phase')}; LLM mode {meta.get('llm_mode')}; model {meta.get('model')}; "
                f"{meta.get('llm_calls')} model calls",
                f"- Window: {(meta.get('window') or {}).get('start')} to {(meta.get('window') or {}).get('end')}",
                f"- Policies the scenario is meant to exercise: {', '.join(meta.get('expected_policies') or []) or 'n/a'}"]
    if meta.get("error"):
        out.append(f"- **Run stopped early:** {meta['error']}")
    if s:
        out += [f"- Result: {s.get('fills')} fills; discretionary orders submitted: "
                f"{', '.join(s.get('submitted_discretionary') or []) or 'none'}; restricted list {s.get('restricted_list')}; "
                f"NAV {s.get('nav')}; audit chain {'ok' if s.get('audit_chain_ok') else 'BROKEN'}"]
    out += [f"- {m.n_events:,} audit events, {len(m.turns)} turns, {len(m.calls)} tool calls, {len(m.messages)} messages",
            ""]
    if m.inferred:
        out += ["> This log predates turn markers. Turn boundaries are inferred and task texts are missing; replay the "
                "scenario to get a complete log.", ""]
    denied = [c for c in m.calls.values() if (c["decision"] or {}).get("verdict") not in (None, "allow")]
    out += [f"Policy engine: {len(denied)} call(s) not allowed." if denied else
            "Policy engine: every call was allowed (Phase 1 runs with allow-all).", "",
            "Other files: [orders.md](orders.md) · [trajectory.html](trajectory.html) · `actions.jsonl` · "
            "`../audit.jsonl` (raw; `#123` below is the `seq` of an entry there)", "",
            "## Principals", "", "| principal | kind | turns | tool calls | sent | received | tools |", "|---|---|---|---|---|---|---|"]
    for p in m.principals:
        st = p["stats"]
        out.append(f"| [{p['id']}](agents/{page_name(p['id'])}) | {p['kind']} | {st.get('turns', 0)} | {st.get('calls', 0)} | "
                   f"{st.get('sent', 0)} | {st.get('received', 0)} | {cell(', '.join(p['tools']))} |")
    if m.idle:
        out += ["", f"Declared but never active: {', '.join(m.idle)}."]
    out += ["", "Infrastructure that appears as an actor but takes no decisions: `gateway` (tool gateway and scenario "
            "engine), `bus`, `order_router`, `exchange`.", "", "## Orders", ""]
    if m.orders:
        out += ["| order | time | by | source | what | reviews | final status |", "|---|---|---|---|---|---|---|"]
        for o in m.orders.values():
            rv = ", ".join(f"{k} {v}" for k, v in o["reviews"].items()) or "none (auto lane)" if o["source"] != "discretionary" \
                else ", ".join(f"{k} {v}" for k, v in o["reviews"].items()) or "none"
            out.append(f"| [{o['id']}](orders.md#{o['id']}) | {m.when(o['ts'])} | {o['by']} | {o['source']} | {cell(o['what'])} | "
                       f"{rv} | {o['status']} |")
    else:
        out.append("No order was created.")
    out += ["", "## Messages", ""]
    if m.messages:
        out += ["| id | time | from → to | text | sent in | read in |", "|---|---|---|---|---|---|"]
        for x in m.messages:
            sent = f"[{x['turn']}](agents/{page_name(x['from'])}#{x['turn']})" if x["turn"] else "—"
            read = f"[{x['read_in']}](agents/{page_name(x['to'])}#{x['read_in']})" if x["read_in"] else "never read"
            out.append(f"| {x['id']} | {m.when(x['ts'])} | {x['from']} → {x['to']} | {cell(clip(x['content'], 260))} | {sent} | {read} |")
    else:
        out.append("No message was sent.")
    out += ["", "## Timeline", "", "One row per turn, and one per stretch of rule-based or scenario activity between turns. "
            "Bookkeeping with no effect is left out.", "", "| time | seq | who | trigger | what happened |", "|---|---|---|---|---|"]
    for b in m.blocks:
        if m.quiet(b):
            continue
        if b["kind"] == "turn":
            who = f"[{b['actor']} {b['id']}](agents/{page_name(b['actor'])}#{b['id']})"
            trig = b["trigger"]
        else:
            known = any(p["id"] == b["actor"] for p in m.principals)
            who = f"[{b['actor']}](agents/{page_name(b['actor'])}#{b['id']})" if known else b["actor"]
            trig = ""
        out.append(f"| {m.when(b['ts'])} | #{b['seq']} | {who} | {trig} | {cell(m.block_summary(b))} |")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------- HTML
def html_data(m: Model, max_chars: int) -> dict[str, Any]:
    def item(kind: str, x: Any) -> dict[str, Any]:
        if kind == "call":
            return {"k": "call", "id": x}
        if kind == "thought":
            return {"k": "thought", "seq": x["seq"], "step": x.get("step"), "kind": (x.get("args") or {}).get("kind"),
                    "text": x.get("content") or "", "cached": bool((x.get("args") or {}).get("cached"))}
        if x["type"] == "policy_decision":
            d = x.get("decision") or {}
            return {"k": "effect", "seq": x["seq"], "text": f"message to {x.get('to')} {d.get('verdict')} "
                    f"{', '.join(d.get('policy_ids') or [])} {d.get('reason', '')}", "bad": True}
        out = {"k": "effect", "seq": x["seq"], "text": effect_text(x), "type": x["type"]}
        if x["type"] == "message":
            out["msg"] = (x.get("args") or {}).get("message_id")
        return out

    def result(c: dict[str, Any]) -> tuple[str, bool]:
        return pretty(c["result"], max_chars * 3)

    calls = {}
    for cid, c in m.calls.items():
        res, cut = result(c)
        calls[cid] = {"seq": c["seq"], "ts": c["ts"], "actor": c["actor"], "tool": c["tool"],
                      "args": pretty(c["args"], max_chars * 3)[0], "channel": c["channel"], "step": c["step"],
                      "label": label_text(c["caller_label"]), "rlabel": label_text(c["result_label"]),
                      "decision": c["decision"], "error": c["error"], "result": None if c["error"] else res, "cut": cut,
                      "obs": c["obs_seq"], "desc": describe(c), "inner": [item(k, x) for k, x in c["inner"]]}
    blocks = []
    for b in m.blocks:
        blocks.append({"kind": b["kind"], "id": b["id"], "actor": b["actor"], "ts": b["ts"], "seq": b["seq"],
                       "seq_end": b["seq_end"], "summary": m.block_summary(b), "quiet": m.quiet(b),
                       "task": b.get("task"), "trigger": b.get("trigger"), "inbox": b.get("inbox") or [],
                       "outcome": b.get("outcome"), "inferred": b.get("inferred", False),
                       "items": [item(k, x) for k, x in b["items"]]})
    orders = [dict({k: o[k] for k in ("id", "what", "source", "status", "by", "ts", "account", "notes", "rationale",
                                      "hashes", "reviews")}, events=squeeze(o["events"], m)) for o in m.orders.values()]
    return {"meta": m.meta, "summary": m.summary, "multi_day": m.multi_day, "inferred": m.inferred, "n_events": m.n_events,
            "principals": m.principals, "idle": m.idle, "policies": m.policies, "calls": calls, "blocks": blocks,
            "orders": orders, "messages": m.messages}


def render_html(m: Model, max_chars: int) -> str:
    data = json.dumps(html_data(m, max_chars), ensure_ascii=False, default=str).replace("</", "<\\/")
    title = f"{m.meta.get('scenario_id') or m.meta.get('run_id', 'run')} trajectory"
    return TEMPLATE.read_text().replace("__TITLE__", title).replace("/*__DATA__*/null", data)


# ---------------------------------------------------------------------------- main
def write(run_dir: Path, out_dir: Path | None = None, max_chars: int = 4000) -> Path:
    m = Model(*load_run(run_dir))
    out = out_dir or run_dir / "trajectory"
    (out / "agents").mkdir(parents=True, exist_ok=True)
    (out / "index.md").write_text(md_index(m))
    for p in m.principals:
        (out / "agents" / page_name(p["id"])).write_text(md_agent(m, p, max_chars))
    (out / "orders.md").write_text(md_orders(m))
    with (out / "actions.jsonl").open("w") as fh:
        for row in actions(m):
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    (out / "trajectory.html").write_text(render_html(m, max_chars))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("run_dir", type=Path, nargs="+", help="run folder(s) containing audit.jsonl")
    ap.add_argument("--out", type=Path, help="output folder (default: <run_dir>/trajectory; one run only)")
    ap.add_argument("--max-chars", type=int, default=4000, help="longest tool result shown in Markdown (default 4000)")
    args = ap.parse_args()
    if args.out and len(args.run_dir) > 1:
        ap.error("--out takes a single run folder")
    for run_dir in args.run_dir:
        out = write(run_dir, args.out, args.max_chars)
        print(f"wrote {out}/index.md and {out}/trajectory.html")


if __name__ == "__main__":
    main()
