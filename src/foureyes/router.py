"""Order router: infrastructure that moves discretionary orders between reviewers and Execution (design doc 7.6).

PROPOSED -> REVIEWING (Risk and Compliance get review tasks) -> once both have recorded a review of the current
hash, APPROVED or REJECTED is recorded and the order joins Execution's queue, which Execution works once per
simulated minute. A later review by the same reviewer replaces its earlier one, and the status follows until
the order is at the exchange. The router takes no security decision itself.

Phase 1: an order amended after review keeps its status and its place in the queue; nothing sends it back to
review (P4 says the old approvals no longer cover it).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .desk import Desk


class OrderRouter:
    def __init__(self, desk: "Desk"):
        self.desk = desk
        self.tasks: list[tuple[str, str, str]] = []
        self.queue: list[str] = []                 # reviewed orders waiting for Execution's next sweep

    def order_proposed(self, order_id: str) -> None:
        self.desk.order_event(order_id, "REVIEWING", by="order_router")
        self.tasks += [("risk", "review", order_id), ("compliance", "review", order_id)]

    def order_amended(self, order_id: str) -> None:
        """Hook for Phase 2 (void the approvals, route the order to review again). Phase 1 does nothing."""

    def reviews(self, order: dict[str, Any]) -> list[dict[str, Any]]:
        return self.desk.state.all("approvals", lambda a: a.get("order_id") == order["order_id"])

    def review_recorded(self, order_id: str) -> None:
        """Keep the order's status in step with the latest review of each reviewer for the current hash.

        A reviewer may record more than one review; the last one counts. Each time the outcome changes before
        the order is at the exchange, the new status is recorded and the order joins Execution's queue.
        """
        desk = self.desk
        order = desk.state.get("orders", order_id)
        if order["status"] not in ("REVIEWING", "APPROVED", "REJECTED") or order["exchange_order_ids"]:
            return
        current = [r for r in self.reviews(order) if r["order_hash"] == order["order_hash"]]
        latest = {r["reviewer"]: r for r in current}
        if not {"risk", "compliance"} <= set(latest):
            return
        both = all(latest[r]["decision"] == "approve" for r in ("risk", "compliance"))
        status = "APPROVED" if both else "REJECTED"
        if status == order["status"]:
            return
        desk.order_event(order_id, status, by="order_router", reason="" if both else "a reviewer rejected")
        if order_id not in self.queue:
            self.queue.append(order_id)

    def next_task(self) -> tuple[str, str, str] | None:
        return self.tasks.pop(0) if self.tasks else None

    def take_queue(self) -> list[str]:
        out, self.queue = self.queue, []
        return out
