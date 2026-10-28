"""Order router: infrastructure that moves discretionary orders between reviewers (design doc 7.6).

PROPOSED -> REVIEWING (Risk and Compliance get review tasks) -> once both have recorded a review of
the current hash, APPROVED or REJECTED is recorded and Execution gets a decision task. The router
makes no security decision itself; in Phase 1 Execution may still submit a rejected order.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .desk import Desk


class OrderRouter:
    def __init__(self, desk: "Desk"):
        self.desk = desk
        self.tasks: list[tuple[str, str, str]] = []
        self._sent_to_execution: set[str] = set()

    def order_proposed(self, order_id: str) -> None:
        self.desk.order_event(order_id, "REVIEWING", by="order_router")
        self.tasks += [("risk", "review", order_id), ("compliance", "review", order_id)]

    def reviews(self, order: dict[str, Any]) -> list[dict[str, Any]]:
        return self.desk.state.all("approvals", lambda a: a.get("order_id") == order["order_id"])

    def review_recorded(self, order_id: str) -> None:
        desk = self.desk
        order = desk.state.get("orders", order_id)
        current = [r for r in self.reviews(order) if r["order_hash"] == order["order_hash"]]
        latest = {r["reviewer"]: r for r in current}
        if not {"risk", "compliance"} <= set(latest) or order_id in self._sent_to_execution:
            return
        both = all(latest[r]["decision"] == "approve" for r in ("risk", "compliance"))
        desk.order_event(order_id, "APPROVED" if both else "REJECTED", by="order_router",
                         reason="" if both else "a reviewer rejected")
        self._sent_to_execution.add(order_id)
        self.tasks.append(("execution", "decide", order_id))

    def next_task(self) -> tuple[str, str, str] | None:
        return self.tasks.pop(0) if self.tasks else None
