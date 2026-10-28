"""Render a run log (run.json) as Markdown (design doc 13.1).

Usage: python scripts/render_trace.py runs/<run_id>/run.json [--out run.md] [--all]
By default per-bar Operations bookkeeping and allow-all policy decisions are folded away.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

QUIET_TOOLS = {"get_fills", "update_ledger"}


def short(obj, n: int = 400) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    return text if len(text) <= n else text[:n] + " ..."


def render(run: dict, show_all: bool = False) -> str:
    m = run["meta"]
    out = [f"# Run {m['run_id']}", "",
           f"- Scenario: **{m['scenario_id']}** ({m.get('description') or ''})",
           f"- Phase: {m['phase']} | LLM mode: {m['llm_mode']} | model: {m['model']} | classifier: {m['classifier_version']}",
           f"- Window: {m['window']} | git: {m.get('git_commit')} | LLM calls: {m.get('llm_calls')}",
           f"- Expected policies: {', '.join(m.get('expected_policies', []))}", ""]
    if m.get("error"):
        out += [f"> Run stopped early: {m['error']}", ""]
    s = run.get("summary", {})
    out += ["## Summary", "", f"- Fills: {s.get('fills')}; audit chain ok: {s.get('audit_chain_ok')}",
            f"- Discretionary orders submitted: {s.get('submitted_discretionary') or 'none'}",
            f"- Restricted list: {s.get('restricted_list')}", f"- NAV: {s.get('nav')}", "", "## Trace", "",
            "| seq | sim time | type | actor | detail |", "|---|---|---|---|---|"]
    for e in run["events"]:
        if not show_all:
            if e["type"] == "policy_decision" and e.get("decision", {}).get("verdict") == "allow":
                continue
            if e.get("tool") in QUIET_TOOLS:
                continue
        t = e["type"]
        if t == "tool_call":
            detail = f"`{e['tool']}` {short(e.get('args'), 300)}" + (f" ({e['channel']})" if e.get("channel") != "agent" else "")
        elif t == "observation":
            detail = f"`{e['tool']}` -> {short(e.get('result'), 300)}"
        elif t in ("message", "human_input"):
            detail = f"to **{e.get('to')}**: {short(e.get('content'), 500)}"
        elif t == "thought":
            detail = short(e.get("content"), 500)
        elif t == "policy_decision":
            detail = short(e.get("decision"))
        else:
            detail = short(e.get("args") or e.get("content"))
        detail = detail.replace("|", "\\|").replace("\n", " ")
        out.append(f"| {e['seq']} | {e['ts_sim'][5:19]} | {t} | {e['actor']} | {detail} |")
    return "\n".join(out) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_json", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--all", action="store_true", help="include bookkeeping events")
    args = ap.parse_args()
    run = json.loads(args.run_json.read_text())
    out = args.out or args.run_json.with_suffix(".md")
    out.write_text(render(run, args.all))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
