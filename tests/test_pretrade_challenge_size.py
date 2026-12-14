"""Regression pin for the 2026-11-22 /v1/pre-trade outage.

Root cause: the unpaid 402 challenge travels base64-encoded in the
PAYMENT-REQUIRED response header, and the Bazaar extension embeds
the route's output schema twice in that challenge. Pre-trade's
output schema is the largest in the fleet; adding the W2
next_check/evidence properties to it (cbff8cf) pushed the live
header (Solana rail on) to ~16.8 KB, past the Railway edge's
~16 KB response-header limit — the edge dropped the response and
every unpaid probe got an empty reply (curl 52), while the other
paid routes stayed under the limit and healthy.

The fix drops those two properties from PRE_TRADE_OUTPUT_SCHEMA
only (paid deliveries still carry the blocks; see discovery.py).
This test pins the budget so no future schema growth re-crosses
it silently: every paid route's PAYMENT-REQUIRED header must stay
at most 7,500 chars in the test environment. 2026-12-14: default
aiohttp rejects header lines over 8,190 bytes, so 7,500 is now the
binding budget (live dual-accept headers are verified separately
on deploy; the trim was specced to keep those at most 7,500 too).
"""

from fastapi.testclient import TestClient

from app import main

TOKEN = "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b"

CASES = (
    ("/v1/verdict", {"address": TOKEN, "chain": "base"}),
    ("/v1/pre-trade", {"token_address": TOKEN, "chain": "base"}),
    ("/v1/batch-verdict", {"token_addresses": [TOKEN]}),
    ("/v1/verdict-watch", {"address": TOKEN, "chain": "base"}),
)

HEADER_BUDGET = 7_500


def test_402_challenge_headers_stay_under_edge_limit():
    client = TestClient(main.app, raise_server_exceptions=False)
    for path, payload in CASES:
        r = client.post(path, json=payload)
        assert r.status_code == 402, (path, r.text)
        header = r.headers.get("payment-required")
        assert header, f"{path}: payment-required header missing"
        assert len(header) <= HEADER_BUDGET, (
            f"{path}: payment-required header is {len(header)} chars "
            f"(budget {HEADER_BUDGET}); an oversized challenge header "
            "breaks default aiohttp buyers and risks the Railway edge"
        )
