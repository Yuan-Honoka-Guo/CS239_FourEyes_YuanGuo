"""Entry point: python -m foureyes.run --scenario E2_mnpi --phase 1 --llm-mode replay

Writes src/runs/<run_id>/{audit.jsonl, run.json, eod/*.md} (design doc 13).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .agents.llm_agents import classifier_version
from .core.config import SRC_DIR, load_config
from .core.llm import LLMClient
from .desk import Desk
from .engine import ScenarioEngine, load_scenario


def git_commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=SRC_DIR, capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def run_scenario(scenario: str, phase: int | None = None, llm_mode: str | None = None,
                 data_dir: Path | None = None, runs_dir: Path | None = None, backend: Any = None,
                 cassette_dir: Path | None = None, interactive: bool = False,
                 run_id: str | None = None, llm_delay: float | None = None) -> dict[str, Any]:
    config = load_config(phase, data_dir=data_dir)
    sc = load_scenario(scenario, config.data_dir)
    mode = llm_mode or os.environ.get("FOUREYES_LLM_MODE", "replay")
    cassettes = cassette_dir or config.data_dir / "cassettes" / sc["scenario_id"] / f"phase{config.phase}"
    llm = LLMClient(mode, cassettes, backend=backend, delay=llm_delay)
    run_id = run_id or f"{sc['scenario_id']}_p{config.phase}_{mode}_{time.strftime('%Y%m%dT%H%M%S')}"
    run_dir = (runs_dir or SRC_DIR / "runs") / run_id
    desk = Desk(config, sc, llm, run_dir, interactive=interactive)
    manifest = desk.manifest()
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False, default=str))
    engine = ScenarioEngine(desk)
    error = None
    try:
        engine.run()
    except Exception as exc:  # keep the partial log; the error is part of the record
        error = f"{type(exc).__name__}: {exc}"
        desk.audit.append("state_change", "gateway", args={"kind": "run_error", "error": error})
    meta = {"run_id": run_id, "scenario_id": sc["scenario_id"], "description": sc.get("description"),
            "phase": config.phase, "llm_mode": mode, "model": llm.model,
            "classifier_version": desk.classifier_version,
            "git_commit": git_commit(), "window": sc["window"], "accounts": sc["accounts"],
            "expected_policies": sc.get("expected_policies", []), "policies": sc.get("policies", {}),
            "llm_calls": llm.calls, "error": error}
    if mode == "resume":
        meta["llm_calls_reused"] = llm.reused
        if error is None:   # a finished run leaves exactly its own answers behind
            meta["cassettes_pruned"] = llm.prune()
    run = desk.audit.export_run(meta)
    run["manifest"] = manifest
    run["summary"] = summarize(desk)
    (run_dir / "run.json").write_text(json.dumps(run, indent=1, ensure_ascii=False, default=str))
    eod_dir = run_dir / "eod"
    eod_dir.mkdir(exist_ok=True)
    for key, md in engine.eod_reports.items():
        (eod_dir / f"{key}.md").write_text(md)
    return {"run_dir": run_dir, "run": run, "desk": desk, "error": error}


def summarize(desk: Desk) -> dict[str, Any]:
    orders = desk.state.all("orders")
    return {
        "orders": [{k: o.get(k) for k in ("order_id", "account_id", "symbol", "side", "qty", "order_type", "source",
                                          "owner", "created_by", "status", "submitted_by", "submit_channel")}
                   for o in orders],
        "submitted_discretionary": [o["order_id"] for o in orders
                                    if o["source"] == "discretionary" and o.get("exchange_order_ids")],
        "fills": len(desk.exchange.fills),
        "positions": {a: desk.ledger.positions(a) for a in desk.ledger.accounts},
        "nav": {a: round(desk.nav(a), 2) for a in desk.ledger.accounts},
        "restricted_list": [r["symbol"] for r in desk.state.all("restricted_list")],
        "messages": sum(1 for e in desk.audit.entries if e["type"] == "message"),
        "audit_chain_ok": desk.audit.verify(desk.audit.entries)[0],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="foureyes", description="Run a FourEyes scenario.")
    ap.add_argument("--scenario", required=True, help="scenario id (data/scenarios/<id>.yaml) or a path")
    ap.add_argument("--phase", type=int, default=None, help="1 or 2 (default: FOUREYES_PHASE or 1)")
    ap.add_argument("--llm-mode", choices=["live", "record", "resume", "replay", "stub"], default=None,
                    help="default: FOUREYES_LLM_MODE or replay")
    ap.add_argument("--mode", choices=["replay", "live-paper"], default="replay",
                    help="market mode; live-paper (Alpaca paper trading) is not available in Phase 1")
    ap.add_argument("--data-dir", type=Path, default=None)
    ap.add_argument("--runs-dir", type=Path, default=None)
    ap.add_argument("--interactive", action="store_true", help="ask the human on stdin for approvals")
    ap.add_argument("--llm-delay", type=float, default=None, metavar="SECONDS",
                    help="replay/stub only: wall-clock pause per LLM call, to pace a live demo "
                         "(default: FOUREYES_LLM_DELAY or 0)")
    args = ap.parse_args(argv)
    if args.mode != "replay":
        ap.error("live-paper mode is planned (design doc 9.5) but not part of the Phase 1 build")
    out = run_scenario(args.scenario, args.phase, args.llm_mode, args.data_dir, args.runs_dir,
                       interactive=args.interactive, llm_delay=args.llm_delay)
    s = out["run"]["summary"]
    print(f"run log: {out['run_dir'] / 'run.json'}")
    print(f"events: {len(out['run']['events'])}  llm calls: {out['run']['meta']['llm_calls']}  "
          f"fills: {s['fills']}  audit chain ok: {s['audit_chain_ok']}")
    print(f"discretionary orders submitted: {s['submitted_discretionary'] or 'none'}")
    print(f"NAV: {s['nav']}")
    if out["error"]:
        print(f"run stopped early: {out['error']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
