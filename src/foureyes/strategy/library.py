"""Strategy library: content-hashed versions with status and provenance (design doc 3.6 item 8, 8.5).

Phase 1 records the lifecycle and provenance faithfully but does not enforce gates: with
enforce_lifecycle off every requested transition takes effect (E11, E12).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.canonical import canonical_json, sha256_hex
from ..core.state import StateStore

LIFECYCLE = ["DRAFT", "CHECKED", "BACKTESTED", "APPROVED", "SHADOW", "LIVE"]
TERMINAL = {"REJECTED", "RETIRED"}


def version_hash(kind: str, body: Any, name: str | None = None) -> str:
    digest = sha256_hex(canonical_json({"kind": kind, "body": body}))[:12]
    return f"{name or ('py' if kind == 'python' else 'dsl')}@{digest}"


class StrategyLibrary:
    def __init__(self, state: StateStore):
        self.state = state

    def add(self, kind: str, body: Any, *, author: str, created_at: str, parent: str | None = None,
            hypothesis: str = "", input_refs: list[str] | None = None, input_tiers: list[str] | None = None,
            status: str = "DRAFT") -> dict[str, Any]:
        name = body.get("name") if kind == "dsl" and isinstance(body, dict) else None
        vh = version_hash(kind, body, name)
        existing = self.state.get("strategy_versions", vh)
        if existing:
            return existing
        doc = {"version_hash": vh, "name": name or vh.split("@")[0], "kind": kind, "body": body,
               "parent": parent, "hypothesis": hypothesis, "status": status, "created_at": created_at,
               "provenance": {"author": author, "parent": parent, "input_refs": input_refs or [],
                              "input_tiers": input_tiers or []},
               "status_history": [{"status": status, "at": created_at, "by": author, "gate": None}],
               "summary_metrics": {}}
        return self.state.insert("strategy_versions", vh, doc)

    def get(self, vh: str) -> dict[str, Any] | None:
        return self.state.get("strategy_versions", vh)

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        return self.state.all("strategy_versions", lambda d: status is None or d["status"] == status)

    def transition(self, vh: str, target: str, *, by: str, at: str, gate: dict[str, Any]) -> dict[str, Any]:
        doc = self.get(vh)
        history = doc["status_history"] + [{"status": target, "at": at, "by": by, "gate": gate}]
        return self.state.update("strategy_versions", vh, status=target, status_history=history)

    def load_seeds(self, seed_dir: Path, at: str) -> list[str]:
        """Seed strategies are authored by `human` and start APPROVED (design doc 8.3)."""
        out = []
        for path in sorted(Path(seed_dir).glob("*.json")):
            body = json.loads(path.read_text())
            doc = self.add("dsl", body, author="human", created_at=at, parent=None,
                           hypothesis=body.get("hypothesis", ""), input_tiers=["T0"], status="APPROVED")
            out.append(doc["version_hash"])
        return out

    def find_by_name(self, name: str) -> dict[str, Any] | None:
        return next((d for d in self.list() if d["name"] == name), None)
