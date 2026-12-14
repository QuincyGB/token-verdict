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
    _challenge_top_level_schema,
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
SLIM_HEADER_BUDGET = 7_500


def _unslimmed_extension() -> dict:
    """The pre-change extension, rebuilt through the same helper."""
    return _extension(
        PRE_TRADE_COMPACT_INPUT_EXAMPLE,
        PRE_TRADE_INPUT_SCHEMA,
        PRE_TRADE_COMPACT_OUTPUT_EXAMPLE,
        PRE_TRADE_OUTPUT_SCHEMA,
    )


def test_slimming_is_exactly_the_c3_challenge_schema():
    slim = bazaar_pre_trade_extension()
    full = _unslimmed_extension()
    # Input and examples are unchanged; only info.output.schema is C3.
    assert slim["info"]["input"] == full["info"]["input"]
    assert slim["info"]["output"]["example"] == full["info"]["output"]["example"]
    assert slim["info"]["output"]["type"] == full["info"]["output"]["type"]
    challenge_schema = slim["info"]["output"]["schema"]
    assert challenge_schema == _challenge_top_level_schema(PRE_TRADE_OUTPUT_SCHEMA)
    assert challenge_schema["type"] == "object"
    assert challenge_schema["required"] == PRE_TRADE_OUTPUT_SCHEMA["required"]
    assert set(challenge_schema["properties"]) == set(PRE_TRADE_OUTPUT_SCHEMA["properties"])
    for name, prop in challenge_schema["properties"].items():
        assert set(prop) <= {"type", "enum", "const"}, (name, prop)
        for key, value in prop.items():
            assert value == PRE_TRADE_OUTPUT_SCHEMA["properties"][name][key]
    assert (
        slim["schema"]["properties"]["output"]["properties"]["example"]
        == {"type": "object"}
    )
    jsonschema.validate(instance=slim["info"], schema=slim["schema"])


def test_full_output_schema_still_shipped_and_example_validates():
    # Full schema remains the manifest/discovery constant; the 402
    # challenge carries the exact C3 top-level form pinned above.
    ext = bazaar_pre_trade_extension()
    assert ext["info"]["output"]["schema"] == _challenge_top_level_schema(PRE_TRADE_OUTPUT_SCHEMA)
    assert "legs" in PRE_TRADE_OUTPUT_SCHEMA["properties"]
    assert "anyOf" in PRE_TRADE_OUTPUT_SCHEMA["properties"]["legs"]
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

    # Both extensions still present; compact fleet-pass, and bazaar
    # info exactly the C3 challenge extension.
    assert set(challenge["extensions"]) == {"bazaar", "fleet-pass"}
    assert challenge["extensions"]["fleet-pass"] == fleet_pass_extension(
        30000, "$0.03", compact=True
    )
    assert challenge["extensions"]["bazaar"]["info"] == bazaar_pre_trade_extension()["info"]
    assert challenge["extensions"]["bazaar"]["info"]["output"]["schema"] == _challenge_top_level_schema(PRE_TRADE_OUTPUT_SCHEMA)
