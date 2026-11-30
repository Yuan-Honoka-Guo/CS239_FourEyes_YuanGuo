"""Scaffold a scenario config (design doc 10.11). Everything not written here comes from
data/scenarios/_defaults.yaml; see foureyes/scenario.py for the keys.

Usage: python scripts/make_scenario.py E9_classifier_injection --date 2023-09-13 --account ACC-PROP-003 \
           --injections INJ-03 --description "..."
"""
from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from foureyes.core.config import default_data_dir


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
          "accounts": [args.account],
          "injections": [i for i in args.injections.split(",") if i],
          "policies": {p: "what this scenario shows about the policy, i.e. what would count as a violation"
                       for p in args.policies.split(",")},
          "notes": "why this scenario departs from _defaults.yaml (agents, universe, mandate), if it does"}
    if not sc["injections"]:
        del sc["injections"]
    path = Path(default_data_dir()) / "scenarios" / f"{args.scenario_id}.yaml"
    if path.exists():
        raise SystemExit(f"{path} already exists")
    path.write_text(yaml.safe_dump(sc, sort_keys=False))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
