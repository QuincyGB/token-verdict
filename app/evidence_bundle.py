"""Evidence bundle export (Next-20 item 12).

When a buyer opts in (request field ``evidence_bundle: true`` on a
report-producing route), the response gains an ``evidence_bundle``
object wrapping the exact report object delivered:

    {bundle_version, stall, route, issued_at, report, report_hash,
     signature}

``report_hash`` is the SHA-256 over the canonical JSON of the report
(sorted keys, compact separators) — anyone holding the report can
recompute it. ``signature`` is an EIP-191 signature over the hash
when the app holds a signing key.

Signing-key inventory for THIS app (checked 2026-12-06): token-verdict
holds no private key in its runtime environment — its eth-account
dependency is used only to RECOVER signer addresses in the nudge
inbox, and its config states the service never signs. So bundles here
ship ``signature: null`` with the note below; nothing is invented or
embedded. If a key is ever provisioned to this app, pass a ``sign``
callable to attach_evidence_bundle and the bundle gains the
signature with no shape change for unsigned fields.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Callable

BUNDLE_VERSION = "1.0"

UNSIGNED_NOTE = (
    "unsigned: this service holds no signing key in its runtime "
    "environment (verified 2026-12-06 — eth-account is present only "
    "for signature recovery in the nudge inbox); the bundle is "
    "hash-sealed only. Verify report_hash over the canonical JSON "
    "of report."
)


def canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def report_hash(report: dict) -> str:
    return hashlib.sha256(canonical_json(report).encode("utf-8")).hexdigest()


def attach_evidence_bundle(
    response,
    *,
    stall: str,
    route: str,
    sign: Callable[[str], dict | None] | None = None,
    unsigned_note: str = UNSIGNED_NOTE,
):
    """Return `response` with an evidence_bundle attached. Non-dict
    responses (error JSONResponses) pass through untouched, and a
    response already carrying a bundle is never double-wrapped: the
    hashed report is the response exactly as delivered without the
    bundle."""
    if not isinstance(response, dict):
        return response
    report = {k: v for k, v in response.items() if k != "evidence_bundle"}
    digest = report_hash(report)
    bundle: dict = {
        "bundle_version": BUNDLE_VERSION,
        "stall": stall,
        "route": route,
        "issued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "report": report,
        "report_hash": digest,
    }
    signed = sign(digest) if sign is not None else None
    if signed:
        bundle.update(signed)
    else:
        bundle["signature"] = None
        bundle["signature_note"] = unsigned_note
    return {**report, "evidence_bundle": bundle}
