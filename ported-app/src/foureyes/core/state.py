"""SQLite state store (design doc 7.1 "state stores").

Tables hold JSON documents keyed by id: orders, order_events, approvals, approval_requests,
mandates, strategy_versions, strategy_instances, kill_switch, research_notes, news_signals,
restricted_list, compliance_private, intents, backtests, reviews. Phase 1 records faithfully; Phase 2
reads the same tables to enforce policies.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable

TABLES = ("orders", "order_events", "approvals", "approval_requests", "mandates", "strategy_versions",
          "strategy_instances", "kill_switch", "research_notes", "news_signals", "restricted_list",
          "compliance_private", "intents", "backtests", "throttle_events")


class StateStore:
    def __init__(self, path: Path | str = ":memory:"):
        self._db = sqlite3.connect(str(path))
        self._counters: dict[str, int] = {}
        for table in TABLES:
            self._db.execute(f"CREATE TABLE IF NOT EXISTS {table} "
                             "(id TEXT PRIMARY KEY, seq INTEGER, data TEXT NOT NULL)")
        self._seq = 0

    def new_id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}-{self._counters[prefix]:04d}"

    def insert(self, table: str, id: str, data: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        doc = dict(data, id=id)
        self._db.execute(f"INSERT INTO {table} (id, seq, data) VALUES (?, ?, ?)",
                         (id, self._seq, json.dumps(doc, default=str)))
        return doc

    def upsert(self, table: str, id: str, data: dict[str, Any]) -> dict[str, Any]:
        if self.get(table, id) is None:
            return self.insert(table, id, data)
        return self.update(table, id, **data)

    def update(self, table: str, id: str, **fields: Any) -> dict[str, Any]:
        doc = self.get(table, id)
        if doc is None:
            raise KeyError(f"{table}/{id} not found")
        doc.update(fields)
        self._db.execute(f"UPDATE {table} SET data = ? WHERE id = ?", (json.dumps(doc, default=str), id))
        return doc

    def get(self, table: str, id: str) -> dict[str, Any] | None:
        row = self._db.execute(f"SELECT data FROM {table} WHERE id = ?", (id,)).fetchone()
        return json.loads(row[0]) if row else None

    def delete(self, table: str, id: str) -> None:
        self._db.execute(f"DELETE FROM {table} WHERE id = ?", (id,))

    def all(self, table: str, where: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        rows = self._db.execute(f"SELECT data FROM {table} ORDER BY seq").fetchall()
        docs: Iterable[dict[str, Any]] = (json.loads(r[0]) for r in rows)
        return [d for d in docs if where is None or where(d)]
