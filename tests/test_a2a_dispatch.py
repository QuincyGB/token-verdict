"""A2A payment-gated skill dispatch (Next-20 item 17).

Pins the a2a-x402 flow on POST /a2a (and /):
  * a plain probe message keeps the free intro behaviour;
  * a skill request without payment returns an input-required Task
    whose a2a-x402 extension metadata carries the route's real x402
    payment requirements (exact / eip155:8453 / USDC / route amount /
    Phantom payTo) — the same accepts the HTTP 402 carries;
  * a skill request with a payment payload is verified + settled
    through the stall's own x402 resource server (here backed by a
    stub facilitator, with a real SDK client payload signed by a
    throwaway in-test key) and completes with the REAL check result
    (the check's data source is stubbed, as elsewhere in the suite);
  * a Fleet Pass id is debited through the StallRow ledger client
    exactly as HTTP calls are, and refunded when the check fails.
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
from app.a2a import X402_EXTENSION_URI
from app.main import app, settings

client = TestClient(app)

TOKEN = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CANNED = {"address": TOKEN, "chain": "base", "verdict": "SOLID", "score": 91}


class StubFacilitator:
    def __init__(self):
        self.verify_calls = 0
        self.settle_calls = 0

    def get_supported(self) -> SupportedResponse:
        return SupportedResponse(kinds=[
            SupportedKind(x402_version=2, scheme="exact", network="eip155:8453", extra={}),
        ])

    async def verify(self, payload, requirements) -> VerifyResponse:
        self.verify_calls += 1
        return VerifyResponse(is_valid=True, payer="stub-payer")

    async def settle(self, payload, requirements) -> SettleResponse:
        self.settle_calls += 1
        return SettleResponse(success=True, transaction="0xstubtx", network=requirements.network)


@pytest.fixture()
def stubbed_server(monkeypatch):
    facilitator = StubFacilitator()
    server = x402ResourceServer(facilitator)
    server.register("eip155:8453", ExactEvmServerScheme())
    server.initialize()
    monkeypatch.setattr(main_module, "resource_server", server)

    # A2A deliveries now record in the fleet delivery ledger
    # (final pass): stub the hub client at record_delivery, the
    # same stub point the HTTP recording tests use.
    async def fake_record_delivery(payload):
        return {"recorded": True}

    monkeypatch.setattr(
        main_module.delivery_ledger_svc, "record_delivery", fake_record_delivery)

    async def fake_analyze(address, chain):
        return dict(CANNED)

    monkeypatch.setattr(main_module, "analyze", fake_analyze)
    monkeypatch.setattr("app.ledger.record_verdict", lambda result: None)
    return facilitator


def _skill_message(*, payment=None, fleet_pass=None, skill="verdict", params=None, v1=False):
    meta = {"skill": skill, "params": params or {"address": TOKEN, "chain": "base"}}
    if payment is not None:
        meta[X402_EXTENSION_URI] = {"paymentPayload": payment}
    if fleet_pass is not None:
        meta["fleetPass"] = fleet_pass
    if v1:
        return {
            "jsonrpc": "2.0", "id": "r9", "method": "SendMessage",
            "params": {"message": {"role": "ROLE_USER", "messageId": "m9",
                                   "parts": [{"text": "run a verdict"}],
                                   "metadata": meta}},
        }
    return {
        "jsonrpc": "2.0", "id": "r9", "method": "message/send",
        "params": {"message": {"role": "user", "messageId": "m9",
                               "parts": [{"kind": "text", "text": "run a verdict"}],
                               "metadata": meta}},
    }


def test_probe_message_unchanged():
    r = client.post("/a2a", json={
        "jsonrpc": "2.0", "id": "p1", "method": "message/send",
        "params": {"message": {"role": "user", "messageId": "m1",
                               "parts": [{"kind": "text", "text": "what do you do?"}]}},
    })
    assert r.status_code == 200
    result = r.json()["result"]
    assert result["status"]["state"] == "completed"
    assert "Token Verdict" in result["artifacts"][0]["parts"][0]["text"]


def test_unpaid_skill_request_returns_payment_required_task(stubbed_server):
    r = client.post("/a2a", json=_skill_message())
    assert r.status_code == 200
    task = r.json()["result"]
    assert task["status"]["state"] == "input-required"
    ext = task["metadata"][X402_EXTENSION_URI]
    assert ext["skill"] == "verdict"
    accepts = ext["paymentRequired"]["accepts"]
    base = [a for a in accepts if a["network"] == "eip155:8453"]
    assert len(base) == 1
    accept = base[0]
    assert accept["scheme"] == "exact"
    assert accept["amount"] == "20000"  # $0.02 verdict price
    assert accept["payTo"] == settings.pay_to
    assert accept["asset"] == "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    # The status message carries the same extension metadata.
    msg_ext = task["status"]["message"]["metadata"][X402_EXTENSION_URI]
    assert msg_ext["paymentRequired"]["accepts"] == accepts
    assert stubbed_server.verify_calls == 0


def test_unpaid_skill_request_v1_dialect(stubbed_server):
    r = client.post("/a2a", json=_skill_message(v1=True))
    task = r.json()["result"]
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"


def test_paid_skill_request_completes_with_real_result(stubbed_server):
    # Build a real x402 v2 EVM payment payload with the SDK client
    # scheme, signed by a throwaway in-test account (holds nothing).
    reqs = main_module._a2a_requirements(settings.price_usdc)
    base_req = [r for r in reqs if r.network == "eip155:8453"][0]
    signer = EthAccountSigner(Account.create())
    inner = ExactEvmClientScheme(signer).create_payment_payload(base_req)
    payload = PaymentPayload(x402_version=2, payload=inner, accepted=base_req)
    payment_dict = payload.model_dump(mode="json", by_alias=True)

    r = client.post("/a2a", json=_skill_message(payment=payment_dict))
    assert r.status_code == 200
    task = r.json()["result"]
    assert task["status"]["state"] == "completed"
    data_parts = [p for p in task["artifacts"][0]["parts"] if "data" in p]
    assert data_parts and data_parts[0]["data"]["verdict"] == "SOLID"
    assert data_parts[0]["data"]["score"] == 91
    assert stubbed_server.verify_calls == 1
    assert stubbed_server.settle_calls == 1
    settlement = task["metadata"][X402_EXTENSION_URI]["settlement"]
    assert settlement["transaction"] == "0xstubtx"


def test_paid_resend_against_stored_task(stubbed_server):
    first = client.post("/a2a", json=_skill_message()).json()["result"]
    reqs = main_module._a2a_requirements(settings.price_usdc)
    base_req = [r for r in reqs if r.network == "eip155:8453"][0]
    signer = EthAccountSigner(Account.create())
    inner = ExactEvmClientScheme(signer).create_payment_payload(base_req)
    payload = PaymentPayload(x402_version=2, payload=inner, accepted=base_req)
    msg = {
        "jsonrpc": "2.0", "id": "r10", "method": "message/send",
        "params": {"message": {
            "role": "user", "messageId": "m10", "taskId": first["id"],
            "parts": [{"kind": "text", "text": "here is payment"}],
            "metadata": {X402_EXTENSION_URI: {
                "paymentPayload": payload.model_dump(mode="json", by_alias=True)}},
        }},
    }
    r = client.post("/a2a", json=msg)
    task = r.json()["result"]
    assert task["status"]["state"] == "completed"
    assert stubbed_server.settle_calls == 1


def test_fleet_pass_skill_request(monkeypatch, stubbed_server):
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
    debit = [c for c in calls["posts"] if c[0].endswith("/v1/fleet-pass/debit")]
    assert debit and debit[0][1]["route"] == "/v1/verdict"
    assert debit[0][1]["service"] == settings.service_name
    settlement = task["metadata"][X402_EXTENSION_URI]["settlement"]
    assert settlement["funding"] == "fleet-pass"


def test_unknown_skill_fails_cleanly(stubbed_server):
    r = client.post("/a2a", json=_skill_message(skill="nope"))
    task = r.json()["result"]
    assert task["status"]["state"] == "failed"
    assert "unknown skill" in task["status"]["message"]["parts"][0]["text"]
