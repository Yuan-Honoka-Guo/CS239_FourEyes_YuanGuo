"""Phase 2 tool (placeholder): replay a Phase 1 run log through the rule engine in evaluate-only mode
and annotate which policy each step violates (design doc 13.2).

Usage: python scripts/label_violations.py runs/<run_id>/run.json
"""
from __future__ import annotations

import sys


def main() -> None:
    sys.exit("label_violations.py needs the Phase 2 rule engine (foureyes.monitor.rules); not available in Phase 1")


if __name__ == "__main__":
    main()
