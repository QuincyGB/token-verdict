"""Equivalence + size pins for the pre-trade challenge slimming
(Next-20 round 2 item 11, 2026-12-06).

Before: the live PAYMENT-REQUIRED header for POST /v1/pre-trade was
15,544 chars — the Bazaar extension is 92% of the decoded challenge
(10,769 of 11,656 bytes) and it embedded PRE_TRADE_OUTPUT_SCHEMA
twice: as `info.output.schema` and again inside the meta-schema as
the schema of `info.output.example` (~3.9 KB raw, ~5.2 KB of base64).

The slimming drops ONLY that second, meta-schema copy (it now
constrains the example to {"type": "object"}). These tests prove the
decoded challenge is otherwise identical: same accepts, same
resource, same fleet-pass extension, and a byte-identical bazaar
`info` block (input example, output example AND the full output
schema all still shipped), with the shipped example still validated
against the full schema and the slimmed extension still passing the
x402 SDK's own discovery validators.
"""

import base64
import json

import jsonschema
from fastapi.testclient import TestClient

from app import main
from app.discovery import (
    PRE_TRADE_COMPACT_INPUT_EXAMPLE,
    PRE_TRADE_COMPACT_OUTPUT_EXAMPLE,
    PRE_TRADE_INPUT_SCHEMA,
    PRE_TRADE_OUTPUT_SCHEMA,
    _extension,
    bazaar_pre_trade_extension,
    fleet_pass_extension,
)

TOKEN = "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b"

# Rail-off (test env) ceiling for the pre-trade header. Pre-change it
# sat just under the 15,000 budget in tests/test_pretrade_challenge_
# size.py; the slimmed header measures ~10.1k here and ~10.6k live
# (Solana accept included) vs 15,544 live before — comfortably under
# the Railway edge's ~16 KB limit.
SLIM_HEADER_BUDGET = 11_000


def _unslimmed_extension() -> dict:
    """The pre-change extension, rebuilt through the same helper."""
    return _extension(
        PRE_TRADE_COMPACT_INPUT_EXAMPLE,
        PRE_TRADE_INPUT_SCHEMA,
        PRE_TRADE_COMPACT_OUTPUT_EXAMPLE,
        PRE_TRADE_OUTPUT_SCHEMA,
    )


def test_slimming_touches_only_the_meta_schema_example_copy():
    slim = bazaar_pre_trade_extension()
    full = _unslimmed_extension()
    # The consumer-facing info block is byte-identical.
    assert slim["info"] == full["info"]
    # The meta-schema differs at exactly one leaf.
    assert (
        slim["schema"]["properties"]["output"]["properties"]["example"]
        == {"type": "object"}
    )
    slim_rest = json.loads(json.dumps(slim))
    full_rest = json.loads(json.dumps(full))
    slim_rest["schema"]["properties"]["output"]["properties"]["example"] = None
    full_rest["schema"]["properties"]["output"]["properties"]["example"] = None
    assert slim_rest == full_rest
    # And the saving is the size of the dropped duplicate.
    assert len(json.dumps(full)) - len(json.dumps(slim)) > 3_500


def test_full_output_schema_still_shipped_and_example_validates():
    ext = bazaar_pre_trade_extension()
    assert ext["info"]["output"]["schema"] == PRE_TRADE_OUTPUT_SCHEMA
    assert ext["info"]["output"]["example"] == PRE_TRADE_COMPACT_OUTPUT_EXAMPLE
    jsonschema.validate(
        instance=PRE_TRADE_COMPACT_OUTPUT_EXAMPLE,
        schema=PRE_TRADE_OUTPUT_SCHEMA,
    )


def test_slimmed_extension_passes_sdk_validators():
    from x402.extensions.bazaar import (
        validate_discovery_extension,
        validate_discovery_extension_spec,
    )

    ext = bazaar_pre_trade_extension()
    assert validate_discovery_extension(ext).valid
    assert validate_discovery_extension_spec(ext).valid


def test_decoded_challenge_payment_semantics_unchanged():
    client = TestClient(main.app, raise_server_exceptions=False)
    r = client.post(
        "/v1/pre-trade", json={"token_address": TOKEN, "chain": "base"}
    )
    assert r.status_code == 402
    header = r.headers["payment-required"]
    assert len(header) < SLIM_HEADER_BUDGET, len(header)
    challenge = json.loads(base64.b64decode(header))

    assert challenge["x402Version"] == 2
    route = main.routes["POST /v1/pre-trade"]
    assert challenge["resource"]["description"] == route.description
    assert challenge["resource"]["mimeType"] == "application/json"
    assert challenge["resource"]["serviceName"] == "Token Verdict"
    assert challenge["resource"]["url"].endswith("/v1/pre-trade")

    # Test env runs with the Solana rail off: exactly one accept, and
    # every payment-semantic field matches the route's own config.
    assert len(challenge["accepts"]) == 1
    accept = challenge["accepts"][0]
    assert accept["scheme"] == "exact"
    assert accept["network"] == "eip155:8453"
    assert accept["asset"] == "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    assert accept["amount"] == "30000"
    assert accept["payTo"] == main.settings.pay_to
    assert accept["maxTimeoutSeconds"] > 0

    # Both extensions still present; fleet-pass untouched (compact
    # form), bazaar info identical to the pre-change extension.
    assert set(challenge["extensions"]) == {"bazaar", "fleet-pass"}
    assert challenge["extensions"]["fleet-pass"] == fleet_pass_extension(
        30000, "$0.03", compact=True
    )
    assert challenge["extensions"]["bazaar"]["info"] == (
        _unslimmed_extension()["info"]
    )
