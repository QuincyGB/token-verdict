"""Retired /v1/second-opinion engine (retained unrouted for
reversibility) + W2 response upgrades on the kept paid routes.
"""


import base64
import json

import jsonschema
import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.second_opinion as so
from app.config import load_settings
from app.response_upgrades import NEXT_CHECKS, attach_upgrades, canonical_input_hash

PAY_TO = "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TOKEN = "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b"

# The dead-market fixture pair behind the discovery examples:
# $259,106 liquidity, ~$0 volume, 3 txns (1 buy / 2 sells) in 24h.
FIXTURE_PAIR = {
    "baseToken": {"address": TOKEN, "symbol": "BASE", "name": "Base King"},
    "priceUsd": "0.0003238",
    "liquidity": {"usd": 259106},
    "volume": {"h24": 0.01},
    "priceChange": {"h24": 0.55},
    "txns": {"h24": {"buys": 1, "sells": 2}},
    "dexId": "uniswap",
    "url": "https://dexscreener.com/base/0x2821d96b5fc81aec3763340b375a846a89a3ec1b",
    "pairCreatedAt": 1_600_000_000_000,
}


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _challenge(resp) -> dict:
    header = resp.headers.get("payment-required")
    assert header, "402 response is missing the payment-required header"
    return json.loads(base64.b64decode(header))


# --- 402 challenge + registration -------------------------------------------------

def test_contract_signal_from_reads():
    clean = {"status": "no_match", "matched": False}
    unknown = {"status": "unknown", "matched": None}
    matched = {"status": "matched", "matched": True}
    s = so.contract_signal_from_reads(TOKEN, code="0x60806040", sanctions=clean)
    assert s["status"] == "ok" and s["score"] == 15 and s["call"] == "BUY"
    s = so.contract_signal_from_reads(TOKEN, code="0x", sanctions=clean)
    assert s["score"] == 90 and s["call"] == "AVOID"
    s = so.contract_signal_from_reads(TOKEN, code="0x60806040", sanctions=matched)
    assert s["score"] == 100 and s["call"] == "AVOID"
    s = so.contract_signal_from_reads(TOKEN, code="0x60806040", sanctions=unknown)
    assert s["status"] == "ok" and "sanctions snapshot was unavailable" in s["detail"]


@pytest.mark.asyncio
async def test_contract_signal_unknown_off_base():
    s = await so.contract_risk_signal(TOKEN, "solana")
    assert s["status"] == "unknown" and s["score"] is None and s["call"] is None


@pytest.mark.asyncio
async def test_run_second_opinion_matches_verdict_engine(monkeypatch):
    async def fake_fetch(address, chain="base"):
        return FIXTURE_PAIR

    async def fake_contract(address, chain="base"):
        return {
            "name": "Contract risk",
            "status": "unknown",
            "score": None,
            "call": None,
            "detail": "fixture: not evaluated",
        }

    monkeypatch.setattr(so, "fetch_token_data", fake_fetch)
    monkeypatch.setattr(so, "contract_risk_signal", fake_contract)

    result = await so.run_second_opinion(TOKEN, "base")

    # The main verdict is the standard engine's verdict on this pair.
    from app.verdict import apply_dead_market_guard, compute_signals, score_signals

    signals = compute_signals(FIXTURE_PAIR)
    score, verdict = score_signals(signals)
    score, verdict = apply_dead_market_guard(score, verdict, FIXTURE_PAIR)
    assert result["verdict"] == verdict == "CAUTION"
    assert result["score"] == score
    assert result["signals"] == signals
    assert result["token"]["symbol"] == "BASE"

    consensus = result["consensus"]
    assert consensus["source"] == "independent in-house signals"
    assert [s["name"] for s in consensus["signals"]] == [
        "Liquidity exit-depth",
        "Trader flow",
        "Contract risk",
    ]
    # Liquidity says BUY, flow says CAUTION (= the verdict's call);
    # the unknown contract leg is excluded from the count.
    assert consensus["evaluated_count"] == 2
    assert consensus["agree_count"] == 1
    assert consensus["summary"] == (
        "1 of 2 independent in-house signals agree with the verdict"
    )


# --- response upgrades --------------------------------------------------------------

def test_next_check_map():
    assert NEXT_CHECKS["/v1/verdict"] == {
        "name": "pre-trade",
        "path": "/v1/pre-trade",
        "price_usd": 0.03,
    }
    pre = NEXT_CHECKS["/v1/pre-trade"]
    assert pre["name"] == "counterparty-report"
    assert pre["service"] == "stall-row"
    assert pre["path"] == "/v1/counterparty-report"
    assert pre["price_usd"] == 0.10
    assert "/v1/second-opinion" not in NEXT_CHECKS
    assert NEXT_CHECKS["/v1/batch-verdict"]["path"] == "/v1/pre-trade"
    assert NEXT_CHECKS["/v1/batch-verdict"]["price_usd"] == 0.03


def test_attach_upgrades_shape_and_hash():
    result = attach_upgrades({"verdict": "CAUTION"}, "/v1/verdict",
                             {"address": TOKEN, "chain": "base"})
    assert result["next_check"]["path"] == "/v1/pre-trade"
    ev = result["evidence"]
    assert ev["settlement_tx"] is None  # filled at the delivery layer
    assert ev["input_hash"] == canonical_input_hash({"address": TOKEN, "chain": "base"})
    assert ev["timestamp"].endswith("Z")
    # Canonicalisation: key order in the input does not move the hash.
    assert canonical_input_hash({"b": 1, "a": 2}) == canonical_input_hash({"a": 2, "b": 1})


def test_attach_upgrades_passes_errors_through():
    from fastapi.responses import JSONResponse

    resp = JSONResponse({"error": "nope"}, status_code=422)
    assert attach_upgrades(resp, "/v1/verdict", {}) is resp


@pytest.mark.asyncio
async def test_paid_handlers_attach_upgrades(monkeypatch):
    fixture = {"verdict": "CAUTION", "score": 35.0}

    async def fake_analyze(address, chain="base"):
        return dict(fixture)

    monkeypatch.setattr(main, "analyze", fake_analyze)
    import app.ledger as ledger_svc
    monkeypatch.setattr(ledger_svc, "record_verdict", lambda result: True)
    out = await main.verdict(main.VerdictRequest(address=TOKEN, chain="base"))
    assert out["next_check"]["path"] == "/v1/pre-trade"
    assert out["evidence"]["input_hash"] == canonical_input_hash(
        {"address": TOKEN, "chain": "base"}
    )

    # The shared unpaid pipeline carries no upgrades.
    raw = await main._run_verdict(main.VerdictRequest(address=TOKEN, chain="base"))
    assert "next_check" not in raw and "evidence" not in raw


@pytest.mark.asyncio
async def test_delivery_layer_fills_settlement_tx():
    """After settlement, _attach_loop_offer fills evidence.settlement_tx
    from the payment-response receipt header."""
    import base64 as b64

    from starlette.requests import Request
    from starlette.responses import Response

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/verdict",
        "headers": [],
        "query_string": b"",
        "scheme": "https",
        "server": ("example.test", 443),
        "client": ("127.0.0.1", 1),
    }
    request = Request(scope)
    body = json.dumps(
        {
            "verdict": "CAUTION",
            "evidence": {
                "settlement_tx": None,
                "input_hash": "ab" * 32,
                "timestamp": "2026-11-22T00:00:00Z",
            },
        }
    ).encode()
    receipt = b64.b64encode(
        json.dumps(
            {"transaction": "0xdeadbeef", "payer": PAY_TO, "network": "eip155:8453"}
        ).encode()
    ).decode()
    response = Response(
        content=body,
        media_type="application/json",
        headers={"payment-response": receipt},
    )
    out = await main._attach_loop_offer(request, response)
    data = json.loads(out.body)
    assert data["evidence"]["settlement_tx"] == "0xdeadbeef"
    assert "verdict_row_loop" in data  # the loop block still attaches

def test_second_opinion_off_sale_and_discovery(client):
    assert "/v1/second-opinion" not in main.PRICE_UNITS
    assert "POST /v1/second-opinion" not in main.routes
    assert "second-opinion" not in main.A2A_SKILLS
    assert client.post("/v1/second-opinion", json={"address": TOKEN}).status_code == 404
    for path in ("/.well-known/x402", "/quote", "/llms.txt", "/skill.md",
                 "/llms-full.txt", "/samples", "/openapi.json",
                 "/.well-known/agent-card.json", "/.well-known/a2a-agent-card.json"):
        assert "second-opinion" not in client.get(path).text, path
    assert client.get("/sample/second-opinion").status_code == 404
    assert client.post("/sandbox/v1/second-opinion", json={}).status_code == 404
