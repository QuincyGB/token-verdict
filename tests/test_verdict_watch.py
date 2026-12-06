"""POST /v1/verdict-watch ($0.03) — the counterparty-watch pattern
applied to token verdicts.

Unpaid calls must 402 with a well-formed challenge at exactly 30000
USDC units, fleet payTo, canonical asset. The watch behaviour is
pinned offline with the verdict engine stubbed: first call stores a
baseline (status baseline_established, delta null), later calls
return only what changed — score movement, verdict-band change,
per-signal changes, signals newly flagged (>= 50) or cleared — and
the store keeps exactly one snapshot per token+chain.
"""

import base64
import json

import jsonschema
import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.verdict_watch as vw
from app.config import load_settings
from app.discovery import (
    VERDICT_WATCH_OUTPUT_EXAMPLE,
    VERDICT_WATCH_OUTPUT_SCHEMA,
    bazaar_verdict_watch_extension,
    x402_manifest,
)

PAY_TO = "0x097f9685D1e0752bF8B02d61E5Ce9be7eA0FBA7F"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TOKEN = "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b"


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _challenge(resp) -> dict:
    header = resp.headers.get("payment-required")
    assert header, "402 response is missing the payment-required header"
    return json.loads(base64.b64decode(header))


# --- 402 challenge + registration ---------------------------------------


def test_verdict_watch_unpaid_402_exact_price(client):
    r = client.post("/v1/verdict-watch", json={"address": TOKEN, "chain": "base"})
    assert r.status_code == 402
    accepts = _challenge(r)["accepts"]
    assert len(accepts) == 1  # Solana rail off in tests: Base only
    a = accepts[0]
    assert a["amount"] == "30000"
    assert a["asset"] == USDC_BASE
    assert a["network"] == "eip155:8453"
    assert a["payTo"] == PAY_TO
    assert a["scheme"] == "exact"


def test_verdict_watch_registered_with_extension():
    route = main.routes["POST /v1/verdict-watch"]
    assert route.extensions["bazaar"] == bazaar_verdict_watch_extension()
    assert len(route.description) < 500
    assert "Use this when" in route.description


def test_verdict_watch_extension_passes_sdk_validators():
    from x402.extensions.bazaar import (
        validate_discovery_extension,
        validate_discovery_extension_spec,
    )

    ext = bazaar_verdict_watch_extension()
    result = validate_discovery_extension(ext)
    assert result.valid, result.errors
    spec = validate_discovery_extension_spec(ext)
    assert spec.valid, spec.errors


def test_verdict_watch_example_validates_against_schema():
    jsonschema.validate(
        instance=VERDICT_WATCH_OUTPUT_EXAMPLE, schema=VERDICT_WATCH_OUTPUT_SCHEMA
    )


def test_manifest_lists_verdict_watch_with_exact_amount():
    settings = load_settings()
    manifest = x402_manifest(settings, "https://example.test")
    by_url = {r["resource"]: r for r in manifest["resources"]}
    watch = by_url["https://example.test/v1/verdict-watch"]
    assert watch["price"] == "$0.03"
    assert watch["accepts"][0]["amount"] == "30000"
    assert watch["accepts"][0]["payTo"] == PAY_TO
    assert watch["accepts"][0]["asset"] == USDC_BASE
    assert len(watch["description"]) < 500 and "Use this when" in watch["description"]


def test_verdict_watch_is_fleet_pass_eligible():
    # Fleet-Pass eligible from day one: the pass path and the enforced
    # price table both carry the route at its settings price.
    assert "/v1/verdict-watch" in main._PASS_PATHS
    assert main.PRICE_UNITS["/v1/verdict-watch"] == 30000


# --- watch behaviour (engine stubbed) -------------------------------------


def _result(score, verdict, liq_score, liq_usd=259106.0, price="0.0003238"):
    return {
        "token": {"address": TOKEN, "symbol": "BASE", "name": "Base King", "chain": "base"},
        "verdict": verdict,
        "score": score,
        "signals": [
            {"name": "Liquidity depth", "score": liq_score, "weight": 3, "detail": "d"},
            {"name": "Volume churn", "score": 60, "weight": 2, "detail": "d"},
            {"name": "Sell pressure", "score": 60, "weight": 2, "detail": "d"},
            {"name": "Price action", "score": 10, "weight": 2, "detail": "d"},
            {"name": "Trader breadth", "score": 70, "weight": 1, "detail": "d"},
            {"name": "Pair age", "score": 5, "weight": 1, "detail": "d"},
        ],
        "take": "t",
        "market": {
            "price_usd": price,
            "liquidity_usd": liq_usd,
            "volume_24h_usd": 0.01,
            "price_change_24h_pct": 0.55,
            "txns_24h": {"buys": 1, "sells": 2},
            "dex": "uniswap",
            "pair_url": "https://dexscreener.com/base/0xabc",
        },
    }


@pytest.fixture()
def store(tmp_path):
    return vw.VerdictWatchStore(str(tmp_path / "watch.db"))


@pytest.mark.asyncio
async def test_first_call_establishes_baseline(monkeypatch, store):
    async def fake_analyze(address, chain="base"):
        return _result(35.0, "CAUTION", 5)

    monkeypatch.setattr(vw, "analyze", fake_analyze)
    out = await vw.run_watch(store, TOKEN, "base")
    assert out["status"] == "baseline_established"
    assert out["delta"] is None
    assert out["current"]["score"] == 35.0
    # The baseline is stored under the token+chain key.
    snap = store.get(TOKEN, "base")
    assert snap is not None and snap["score"] == 35.0
    jsonschema.validate(instance=out, schema=VERDICT_WATCH_OUTPUT_SCHEMA)


@pytest.mark.asyncio
async def test_second_call_returns_only_the_delta(monkeypatch, store):
    calls = {"n": 0}

    async def fake_analyze(address, chain="base"):
        calls["n"] += 1
        if calls["n"] == 1:
            return _result(35.0, "CAUTION", 5)
        # Liquidity collapses: its signal crosses into flagged
        # territory, the score jumps, the band flips to DANGER.
        return _result(71.0, "DANGER", 95, liq_usd=4200.0)

    monkeypatch.setattr(vw, "analyze", fake_analyze)
    await vw.run_watch(store, TOKEN, "base")
    out = await vw.run_watch(store, TOKEN, "base")
    assert out["status"] == "delta"
    delta = out["delta"]
    assert delta["changed"] is True
    assert delta["score"] == {
        "previous": 35.0,
        "current": 71.0,
        "delta": 36.0,
        "direction": "riskier",
    }
    assert delta["verdict_changed"] is True
    assert delta["previous_verdict"] == "CAUTION"
    assert delta["current_verdict"] == "DANGER"
    assert delta["signals_changed"] == [
        {"name": "Liquidity depth", "previous_score": 5, "current_score": 95}
    ]
    assert delta["new_risk_signals"] == ["Liquidity depth"]
    assert delta["cleared_risk_signals"] == []
    assert delta["market_changes"]["liquidity_usd"] == {
        "previous": 259106.0,
        "current": 4200.0,
    }
    # Unchanged market fields are not reported.
    assert "volume_24h_usd" not in delta["market_changes"]
    # The full current verdict rides along as evidence.
    assert out["current"]["verdict"] == "DANGER"
    jsonschema.validate(instance=out, schema=VERDICT_WATCH_OUTPUT_SCHEMA)


@pytest.mark.asyncio
async def test_unchanged_verdict_reports_no_change(monkeypatch, store):
    async def fake_analyze(address, chain="base"):
        return _result(35.0, "CAUTION", 5)

    monkeypatch.setattr(vw, "analyze", fake_analyze)
    await vw.run_watch(store, TOKEN, "base")
    out = await vw.run_watch(store, TOKEN, "base")
    delta = out["delta"]
    assert delta["changed"] is False
    assert delta["score"]["direction"] == "unchanged"
    assert delta["signals_changed"] == []
    assert delta["new_risk_signals"] == []
    assert delta["market_changes"] == {}


@pytest.mark.asyncio
async def test_snapshots_are_per_token_and_chain(monkeypatch, store):
    async def fake_analyze(address, chain="base"):
        return _result(35.0, "CAUTION", 5)

    monkeypatch.setattr(vw, "analyze", fake_analyze)
    await vw.run_watch(store, TOKEN, "base")
    # Same address on another chain is a different watch: baseline again.
    out = await vw.run_watch(store, TOKEN, "ethereum")
    assert out["status"] == "baseline_established"
    # Address case does not fork the watch.
    out = await vw.run_watch(store, TOKEN.lower(), "base")
    assert out["status"] == "delta"


def test_compute_delta_cleared_signal(store):
    prev = vw.snapshot_of(_result(71.0, "DANGER", 95, liq_usd=4200.0))
    curr = vw.snapshot_of(_result(35.0, "CAUTION", 5))
    delta = vw.compute_delta(prev, curr)
    assert delta["cleared_risk_signals"] == ["Liquidity depth"]
    assert delta["new_risk_signals"] == []
    assert delta["score"]["direction"] == "safer"
