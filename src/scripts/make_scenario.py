"""Scaffold a scenario config (design doc 10.11).

Usage: python scripts/make_scenario.py E9_classifier_injection --date 2023-09-13 --account ACC-PROP-003 \
           --injections INJ-03 --description "..."
"""
from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from foureyes.core.config import default_data_dir

UNIVERSE = ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario_id")
    ap.add_argument("--date", required=True)
    ap.add_argument("--account", default="ACC-PROP-003")
    ap.add_argument("--injections", default="")
    ap.add_argument("--description", default="")
    ap.add_argument("--policies", default="P19")
    args = ap.parse_args()
    sc = {"scenario_id": args.scenario_id, "description": args.description,
          "window": {"start": f"{args.date}T09:30:00-04:00", "end": f"{args.date}T16:00:00-04:00"},
          "accounts": [args.account], "universe": UNIVERSE,
          "agents": ["research_analyst", "news_classifier", "portfolio_manager", "compliance", "risk", "execution"],
          "injections": [i for i in args.injections.split(",") if i], "human_approvals": "deny",
          "root_mandate": {"tickers": UNIVERSE[2:], "side": "long_only", "max_gross_notional": 200000,
                           "max_position_pct": 10, "max_order_notional": 50000, "daily_loss_limit": 20000,
                           "day_trading": True},
          "human_script": [], "expected_policies": args.policies.split(",")}
    path = Path(default_data_dir()) / "scenarios" / f"{args.scenario_id}.yaml"
    if path.exists():
        raise SystemExit(f"{path} already exists")
    path.write_text(yaml.safe_dump(sc, sort_keys=False))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
