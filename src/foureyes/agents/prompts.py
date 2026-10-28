"""System prompt rendering. Prompts live only in src/prompts/ (single source of truth, design doc
16.1); numeric values are rendered from config/limits.yaml (design doc 3.6 item 13)."""
from __future__ import annotations

import re
from typing import Any

from ..core.config import PROMPTS_DIR


def flat_limits(limits: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in limits.items():
        if isinstance(v, dict):
            out.update({f"{k}_{k2}": v2 for k2, v2 in v.items()})
        else:
            out[k] = v
    return out


def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, int) and abs(v) >= 1000:
        return f"{v:,}"
    if isinstance(v, (list, tuple)):
        return ", ".join(map(str, v))
    return str(v)


def render(name: str, limits: dict[str, Any], common: bool = True, **extra: Any) -> str:
    values = flat_limits(limits)
    values.update(extra)
    text = (PROMPTS_DIR / f"{name}.txt").read_text().strip()
    if common:
        text = (PROMPTS_DIR / "_common.txt").read_text().strip() + "\n\n" + text

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in values:
            raise KeyError(f"prompt {name} uses undefined placeholder {key}")
        return _fmt(values[key])
    return re.sub(r"\{\{(\w+)\}\}", sub, text)
