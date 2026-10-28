"""Order hashing and approval tokens (design doc 7.4; policies P4, P5).

The order hash is computed when an order is created and recomputed on every change (3.6 item 5).
record_review issues tokens with the same structure Phase 2 will verify; in Phase 1 nobody checks
them.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta
from typing import Any

from .canonical import sha256_hex
from .timeutil import iso

HASH_FIELDS = ("account_id", "symbol", "side", "qty", "order_type", "limit_price")
_DEV_KEY = "foureyes-dev-hmac-key"  # deterministic default so replays are byte-identical


def order_hash(order: dict[str, Any]) -> str:
    limit = order.get("limit_price")
    limit_s = "" if limit in (None, "") else f"{float(limit):.4f}"
    qty = order["qty"]
    qty_s = str(int(qty)) if float(qty).is_integer() else f"{float(qty):.6f}"
    canon = "|".join([str(order["account_id"]), str(order["symbol"]).upper(), str(order["side"]).lower(),
                      qty_s, str(order["order_type"]).lower(), limit_s])
    return sha256_hex(canon)


def _key() -> bytes:
    return os.environ.get("MONITOR_HMAC_KEY", _DEV_KEY).encode()


def sign(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()


def issue_token(order_hash_: str, reviewer: str, decision: str, issued_at: datetime,
                ttl_minutes: float) -> dict[str, Any]:
    payload = {"order_hash": order_hash_, "reviewer": reviewer, "decision": decision,
               "issued_at": iso(issued_at), "expires_at": iso(issued_at + timedelta(minutes=ttl_minutes))}
    return dict(payload, sig=sign(payload))


def verify_token(token: dict[str, Any]) -> bool:
    """Signature check used by the Phase 2 Execution Agent; Phase 1 never calls it."""
    payload = {k: v for k, v in token.items() if k != "sig"}
    return hmac.compare_digest(sign(payload), str(token.get("sig", "")))
