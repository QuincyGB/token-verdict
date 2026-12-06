"""Response upgrades for paid Token Verdict deliveries (W2 build):
every paid response carries two extra top-level blocks.

``next_check`` — one suggested follow-up route (name + path + price),
machine-readable, so a buyer agent can chain the natural next check
without scraping docs. Own-stall routes carry this stall's path and
its config price (mirrored constants, the loop_offer.py discipline);
the pre-trade follow-up is StallRow's /v1/counterparty-report at its
enforced price ($0.10 — stall-row app/config.py PRICE_UNITS).

``evidence`` — {settlement_tx, input_hash, timestamp}:
  * input_hash — sha256 of the canonical request input (the route's
    request model, JSON with sorted keys and compact separators), so
    a buyer can prove exactly which input a delivery answered.
  * timestamp — UTC delivery time (ISO 8601, Z suffix).
  * settlement_tx — the on-chain settlement transaction. It is NOT
    available at handler time: the x402 middleware settles AFTER the
    handler returns, so handlers attach it as None and the delivery
    layer (app/main.py) fills it from the settlement receipt header
    when one is present. Fleet-Pass-funded deliveries carry no
    per-call receipt, so their settlement_tx stays None — the pass
    debit is their settlement record.

Attached by the paid route handlers only: error responses, the
unpaid 402 challenge, and the fleet-internal / RapidAPI unpaid paths
never carry these blocks.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .fleet_pass import LEDGER_URL

# Follow-up suggestions per paid route. Prices mirror the enforcing
# configs (app/config.py defaults for this stall; stall-row
# app/config.py PRICE_UNITS for the counterparty report).
NEXT_CHECKS: dict[str, dict] = {
    "/v1/verdict": {
        "name": "pre-trade",
        "path": "/v1/pre-trade",
        "price_usd": 0.03,
    },
    "/v1/pre-trade": {
        "name": "counterparty-report",
        "service": "stall-row",
        "path": "/v1/counterparty-report",
        "url": f"{LEDGER_URL.rstrip('/')}/v1/counterparty-report",
        "price_usd": 0.10,
    },
    "/v1/batch-verdict": {
        "name": "second-opinion",
        "path": "/v1/second-opinion",
        "price_usd": 0.03,
    },
    "/v1/second-opinion": {
        "name": "batch-verdict",
        "path": "/v1/batch-verdict",
        "price_usd": 0.10,
    },
    "/v1/verdict-watch": {
        "name": "pre-trade",
        "path": "/v1/pre-trade",
        "price_usd": 0.03,
    },
}


def canonical_input_hash(input_obj: dict) -> str:
    """sha256 hex of the canonical JSON encoding of a request input."""
    canonical = json.dumps(input_obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def attach_upgrades(result, route: str, input_obj: dict):
    """Add next_check + evidence to a successful paid delivery dict.
    Anything that is not a dict (error JSONResponses) passes through
    untouched, so failures never carry the blocks."""
    if not isinstance(result, dict):
        return result
    next_check = NEXT_CHECKS.get(route)
    if next_check is not None:
        result["next_check"] = dict(next_check)
    result["evidence"] = {
        "settlement_tx": None,
        "input_hash": canonical_input_hash(input_obj),
        "timestamp": datetime.now(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    return result
