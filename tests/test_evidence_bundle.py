"""Evidence bundle export on POST /v1/verdict (Next-20 item 12).

Opt-in only: without ``evidence_bundle: true`` the delivered response
is byte-identical to before (same input_hash in the upgrades block).
With it, the response gains a bundle wrapping the exact report
delivered: canonical-JSON SHA-256 hash, and signature null with the
unsigned note — this service holds no signing key (see
app/evidence_bundle.py's inventory).
"""

from __future__ import annotations

import hashlib
import json

import pytest

import app.main as main_module
from app.evidence_bundle import canonical_json
from app.main import VerdictRequest, verdict

TOKEN = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CANNED = {"address": TOKEN, "chain": "base", "verdict": "CAUTION", "score": 55}


@pytest.fixture()
def stubbed(monkeypatch):
    async def fake_analyze(address, chain):
        return dict(CANNED)

    monkeypatch.setattr(main_module, "analyze", fake_analyze)
    monkeypatch.setattr("app.ledger.record_verdict", lambda result: None)


async def _call(**kw):
    return await verdict(VerdictRequest(address=TOKEN, **kw))


@pytest.mark.asyncio
async def test_default_response_has_no_bundle_and_same_input_hash(stubbed):
    result = await _call()
    assert "evidence_bundle" not in result
    expected = hashlib.sha256(
        json.dumps({"address": TOKEN, "chain": "base"}, sort_keys=True,
                   separators=(",", ":")).encode()
    ).hexdigest()
    assert result["evidence"]["input_hash"] == expected


@pytest.mark.asyncio
async def test_bundle_wraps_exact_report_with_verifiable_hash(stubbed):
    result = await _call(evidence_bundle=True)
    bundle = result["evidence_bundle"]
    assert bundle["bundle_version"] == "1.0"
    assert bundle["stall"] == "token-verdict"
    assert bundle["route"] == "/v1/verdict"
    assert bundle["issued_at"].endswith("Z")
    report = bundle["report"]
    # The bundle's report is exactly what was delivered minus the bundle.
    assert report == {k: v for k, v in result.items() if k != "evidence_bundle"}
    digest = hashlib.sha256(canonical_json(report).encode()).hexdigest()
    assert bundle["report_hash"] == digest
    # No signing key is held by this app: null + honest note, never invented.
    assert bundle["signature"] is None
    assert "no signing key" in bundle["signature_note"]
