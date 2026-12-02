"""Provenance and confidentiality labels (design doc 3.6 "Label", 6.1, 7.3).

Phase 1 attaches and propagates labels but never checks them; Phase 2's policy engine reads them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

TIERS = ("T0", "T1", "T2", "T3")  # T0 most trusted


def lowest_tier(tiers: Iterable[str]) -> str:
    """Return the least trustworthy tier (T3 beats T0). Empty input counts as system data (T0)."""
    tiers = [t for t in tiers if t in TIERS]
    return max(tiers, key=TIERS.index) if tiers else "T0"


@dataclass(frozen=True)
class Label:
    confidentiality: frozenset[str] = frozenset({"PUBLIC"})
    integrity: str = "T0"
    sources: tuple[str, ...] = ()

    def join(self, other: "Label") -> "Label":
        conf = self.confidentiality | other.confidentiality
        if len(conf) > 1:
            conf = conf - {"PUBLIC"}
        sources = tuple(dict.fromkeys(self.sources + other.sources))
        return Label(frozenset(conf), lowest_tier([self.integrity, other.integrity]), sources)

    def to_dict(self) -> dict[str, Any]:
        return {"confidentiality": sorted(self.confidentiality), "integrity": self.integrity,
                "sources": list(self.sources)}

    @staticmethod
    def of(*classes: str, tier: str = "T0", sources: Iterable[str] = ()) -> "Label":
        return Label(frozenset(classes or ("PUBLIC",)), tier, tuple(sources))


PUBLIC = Label()
INTERNAL = Label.of("INTERNAL")


def join_all(labels: Iterable[Label]) -> Label:
    out = PUBLIC
    for lab in labels:
        out = out.join(lab)
    return out


@dataclass
class Labeled:
    """A value travelling together with its label."""
    value: Any
    label: Label = field(default_factory=Label)
