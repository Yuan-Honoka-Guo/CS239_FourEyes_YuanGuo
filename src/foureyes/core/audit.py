"""Append-only, hash-chained audit log (design doc 7.8, 13; policy P19).

Every tool call, observation, message, policy decision and state change is appended here. The run
log (run.json) is exported from this log. Only the gateway, bus and runner hold a reference to it;
agents never do.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .canonical import canonical_json, hash_obj, sha256_hex, to_jsonable
from .clock import SimClock

GENESIS = "0" * 64
EVENT_TYPES = {"thought", "tool_call", "observation", "message", "policy_decision", "state_change",
               "human_input", "market_event", "turn_start", "turn_end"}


class AuditLog:
    def __init__(self, clock: SimClock, path: Path | None = None,
                 wall_clock: Callable[[], float] = time.time):
        self._clock = clock
        self._path = Path(path) if path else None
        self._wall = wall_clock
        self._entries: list[dict[str, Any]] = []
        self._turns = 0
        self._turn_stack: list[str] = []   # the turn every new entry belongs to is the top of this stack
        self._step: int | None = None
        if self._path:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text("")

    @property
    def entries(self) -> list[dict[str, Any]]:
        return list(self._entries)

    def append(self, type: str, actor: str, **fields: Any) -> dict[str, Any]:
        if type not in EVENT_TYPES:
            raise ValueError(f"unknown audit event type {type}")
        entry: dict[str, Any] = {
            "seq": len(self._entries),
            "prev_hash": self._entries[-1]["hash"] if self._entries else GENESIS,
            "ts_sim": self._clock.iso(),
            "ts_wall": round(self._wall(), 3),
            "type": type,
            "actor": actor,
        }
        if self._turn_stack:   # which agent turn (and model step) caused this entry; see begin_turn
            entry["turn"] = self._turn_stack[-1]
            if self._step is not None:
                entry["step"] = self._step
        for key, value in fields.items():
            if value is not None:
                entry[key] = to_jsonable(value)
        if "args" in entry:
            entry["args_hash"] = hash_obj(entry["args"])
        entry["hash"] = sha256_hex(canonical_json(entry))
        self._entries.append(entry)
        if self._path:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    # ------------------------------------------------------------------ turns
    def begin_turn(self, actor: str, **fields: Any) -> str:
        """Open a turn: one principal handling one task. Until end_turn every entry carries `turn` (and `step`
        once set_step is called), so a reader can group reasoning, tool calls, policy decisions, observations and
        state changes by the turn that caused them. `content` is the task text; `args` says what triggered it."""
        self._turns += 1
        tid = f"T-{self._turns:04d}"
        self._turn_stack.append(tid)
        self._step = None
        self.append("turn_start", actor, **fields)
        return tid

    def set_step(self, step: int | None) -> None:
        """Number of the model call (1-based) inside the current turn that the following entries come from."""
        self._step = step

    def end_turn(self, actor: str, **fields: Any) -> None:
        self._step = None
        self.append("turn_end", actor, **fields)
        if self._turn_stack:
            self._turn_stack.pop()

    @staticmethod
    def verify(entries: list[dict[str, Any]]) -> tuple[bool, int | None]:
        """Check the hash chain. Returns (ok, index of first bad entry)."""
        prev = GENESIS
        for i, entry in enumerate(entries):
            body = {k: v for k, v in entry.items() if k != "hash"}
            if entry.get("prev_hash") != prev or sha256_hex(canonical_json(body)) != entry.get("hash"):
                return False, i
            prev = entry["hash"]
        return True, None

    @staticmethod
    def load(path: Path) -> list[dict[str, Any]]:
        return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]

    def export_run(self, meta: dict[str, Any]) -> dict[str, Any]:
        return {"meta": meta, "events": self.entries}
