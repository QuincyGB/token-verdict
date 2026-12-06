"""A2A deliveries write to the fleet delivery ledger (Next-20
final pass F1) — token-verdict.

Item 17's A2A dispatch settles through the stall's own resource
server but never passed the HTTP middleware that records paid
deliveries in the fleet delivery ledger (StallRow hub). The
dispatch now records through app/delivery_ledger.py's
record_a2a_delivery — same hub store, same payload shape as an
HTTP delivery of the same route, plus channel="a2a". These tests
stub the facilitator + check engine (as test_a2a_dispatch.py does)
and capture at record_delivery, the same stub point the HTTP
recording tests use:

  * a paid A2A dispatch produces exactly ONE ledger record with
    the route's real fields (service / route / amount / payer /
    tx / network / funding / channel);
  * a pass-funded A2A dispatch produces exactly one fleet_pass
    record naming the debit;
  * unpaid and failed-verification requests produce NONE.
"""

from __future__ import annotations

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from x402.mechanisms.evm.exact.client import ExactEvmScheme as ExactEvmClientScheme
from x402.mechanisms.evm.exact.server import ExactEvmScheme as ExactEvmServerScheme
from x402.mechanisms.evm.signers import EthAccountSigner
from x402.schemas import PaymentPayload, VerifyResponse
from x402.schemas.responses import SettleResponse, SupportedKind, SupportedResponse
from x402.server import x402ResourceServer

import app.main as main_module
from app import delivery_ledger as delivery_ledger_svc
from app.a2a import X402_EXTENSION_URI
from app.main import PRICE_UNITS, app, settings

client = TestClient(app)

TARGET = "https://example.com/v1/paid-thing"
TOKEN = "0x0000000000000000000000000000000000000002"
CANNED = {"address": TOKEN, "chain": "base", "verdict": "SOLID", "score": 91}
ROUTE = "/v1/verdict"
PAYER = "stub-payer"
TX = "0xstubtx"


class StubFacilitator:
    def __init__(self, valid=True):
        self.verify_calls = 0
        self.settle_calls = 0
        self.valid = valid

    def get_supported(self) -> SupportedResponse:
        return SupportedResponse(kinds=[
            SupportedKind(x402_version=2, scheme="exact", network="eip155:8453", extra={}),
        ])

    async def verify(self, payload, requirements) -> VerifyResponse:
        self.verify_calls += 1
        return VerifyResponse(is_valid=self.valid, payer=PAYER,
                              invalid_reason=None if self.valid else "stub_invalid")

    async def settle(self, payload, requirements) -> SettleResponse:
        self.settle_calls += 1
        return SettleResponse(success=True, transaction=TX,
                              network=requirements.network, payer=PAYER)


@pytest.fixture()
def harness(monkeypatch):
    recorded = []

    async def fake_record_delivery(payload):
        recorded.append(payload)
        return {"recorded": True}

    monkeypatch.setattr(delivery_ledger_svc, "record_delivery", fake_record_delivery)
    async def fake_analyze(address, chain):
        return dict(CANNED)

    monkeypatch.setattr(main_module, "analyze", fake_analyze)
    monkeypatch.setattr("app.ledger.record_verdict", lambda result: None)
    return recorded


def _install_facilitator(monkeypatch, valid=True):
    facilitator = StubFacilitator(valid=valid)
    server = x402ResourceServer(facilitator)
    server.register("eip155:8453", ExactEvmServerScheme())
    server.initialize()
    monkeypatch.setattr(main_module, "resource_server", server)
    return facilitator


def _skill_message(*, payment=None, fleet_pass=None):
    meta = {"skill": "verdict", "params": {"address": TOKEN, "chain": "base"}}
    if payment is not None:
        meta[X402_EXTENSION_URI] = {"paymentPayload": payment}
    if fleet_pass is not None:
        meta["fleetPass"] = fleet_pass
    return {
        "jsonrpc": "2.0", "id": "r9", "method": "message/send",
        "params": {"message": {"role": "user", "messageId": "m9",
                               "parts": [{"kind": "text", "text": "run it"}],
                               "metadata": meta}},
    }


def _payment_dict():
    reqs = main_module._a2a_requirements(settings.price_usdc)
    base_req = [r for r in reqs if str(r.network) == "eip155:8453"][0]
    signer = EthAccountSigner(Account.create())
    inner = ExactEvmClientScheme(signer).create_payment_payload(base_req)
    payload = PaymentPayload(x402_version=2, payload=inner, accepted=base_req)
    return payload.model_dump(mode="json", by_alias=True)


def test_paid_a2a_delivery_records_exactly_once(monkeypatch, harness):
    facilitator = _install_facilitator(monkeypatch)
    r = client.post("/a2a", json=_skill_message(payment=_payment_dict()))
    task = r.json()["result"]
    assert task["status"]["state"] == "completed"
    assert facilitator.settle_calls == 1
    assert len(harness) == 1
    rec = harness[0]
    assert rec["service"] == settings.service_name
    assert rec["route"] == ROUTE
    assert rec["amount_units"] == PRICE_UNITS[ROUTE]
    assert rec["payer"] == PAYER
    assert rec["tx"] == TX
    assert str(rec["network"]) == "eip155:8453"
    assert rec["funding"] == "per_call"
    assert rec["ref"] is None
    assert rec["channel"] == "a2a"


def test_unpaid_a2a_records_nothing(monkeypatch, harness):
    _install_facilitator(monkeypatch)
    r = client.post("/a2a", json=_skill_message())
    assert r.json()["result"]["status"]["state"] == "input-required"
    assert harness == []


def test_failed_verification_records_nothing_and_never_settles(monkeypatch, harness):
    facilitator = _install_facilitator(monkeypatch, valid=False)
    r = client.post("/a2a", json=_skill_message(payment=_payment_dict()))
    assert r.json()["result"]["status"]["state"] == "input-required"
    assert facilitator.settle_calls == 0
    assert harness == []


def test_pass_funded_a2a_delivery_records_once(monkeypatch, harness):
    _install_facilitator(monkeypatch)
    calls = {}

    class FakeResp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body

        def json(self):
            return self._body

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            calls.setdefault("posts", []).append((url, json))
            if url.endswith("/v1/fleet-pass/debit"):
                return FakeResp(200, {"debit_id": "dbt_test_1"})
            return FakeResp(200, {"refunded": True})

    monkeypatch.setattr(main_module.httpx, "AsyncClient", FakeClient)
    r = client.post("/a2a", json=_skill_message(fleet_pass="fp_test_pass"))
    task = r.json()["result"]
    assert task["status"]["state"] == "completed"
    assert len(harness) == 1
    rec = harness[0]
    assert rec["service"] == settings.service_name
    assert rec["route"] == ROUTE
    assert rec["amount_units"] == PRICE_UNITS[ROUTE]
    assert rec["payer"] == "fleet-pass:fp_test_pass"
    assert rec["tx"] is None
    assert rec["funding"] == "fleet_pass"
    assert rec["ref"] == "dbt_test_1"
    assert rec["channel"] == "a2a"


def test_a2a_payload_shape_matches_http_payload_plus_channel():
    import base64
    import json as _json
    from types import SimpleNamespace

    request = SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path=ROUTE),
        headers={"user-agent": "wf-test", "x-verified-by": "nobody"},
    )
    receipt = {"payer": PAYER, "transaction": TX, "network": "eip155:8453"}
    response = SimpleNamespace(
        status_code=200,
        headers={
            "content-type": "application/json",
            "payment-response": base64.b64encode(_json.dumps(receipt).encode()).decode(),
        },
    )
    http_payload = delivery_ledger_svc.build_payload(
        request, response, service=settings.service_name,
        price_units=PRICE_UNITS, facilitator="payai")
    a2a_payload = delivery_ledger_svc.build_a2a_payload(
        service=settings.service_name, route=ROUTE,
        amount_units=PRICE_UNITS[ROUTE], payer=PAYER, tx=TX,
        network="eip155:8453", funding="per_call", ref=None,
        request=request, facilitator="payai")
    assert set(a2a_payload) == set(http_payload) | {"channel"}
    for key in http_payload:
        assert a2a_payload[key] == http_payload[key], key
    assert a2a_payload["channel"] == "a2a"

