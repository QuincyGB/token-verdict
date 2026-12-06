"""Next-20 items 13 + 16 for token-verdict.

Item 13: every priced route's 402 challenge carries the Fleet Pass
value line in the challenge's `fleet-pass` extension — $5 prepaid
credit (StallRow POST /v1/fleet-pass, 90-day expiry) spends at list
price fleet-wide; per-route call math at each route's list price.
Pre-trade carries the compact variant (its challenge header is the
fleet's closest to the Railway edge limit — see
test_pretrade_challenge_size.py).
Item 16: the app-served agent card declares the a2a-x402 extension.
"""

import base64
import json

from fastapi.testclient import TestClient

from app import main
from app.config import load_settings
from app.discovery import agent_card

A2A_X402_URI = "https://github.com/google-a2a/a2a-x402/v0.1"
TOKEN = "0x" + "833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

# path -> (payload, base amount units, $5-pass calls, $20-pass calls)
ROUTES = {
    "/v1/verdict": ({"address": TOKEN, "chain": "base"}, "20000", 250, 1000),
    "/v1/pre-trade": ({"token_address": TOKEN, "chain": "base"}, "30000", 166, 666),
    "/v1/batch-verdict": ({"token_addresses": [TOKEN]}, "100000", 50, 200),
    "/v1/second-opinion": ({"address": TOKEN, "chain": "base"}, "30000", 166, 666),
    "/v1/verdict-watch": ({"address": TOKEN, "chain": "base"}, "30000", 166, 666),
}


def test_all_challenges_carry_fleet_pass_math():
    client = TestClient(main.app, raise_server_exceptions=False)
    for path, (payload, amount, calls5, calls20) in ROUTES.items():
        r = client.post(path, json=payload)
        assert r.status_code == 402, (path, r.text)
        header = r.headers.get("payment-required")
        assert header, f"{path}: payment-required header missing"
        ch = json.loads(base64.b64decode(header))
        assert r.json() == ch, f"{path}: body must mirror header"
        info = ch["extensions"]["fleet-pass"]["info"]
        line = info["description"]
        assert "Fleet Pass" in line and "90-day" in line, (path, line)
        assert f"{calls5} calls" in line or f"covers {calls5}" in line, (path, line)
        assert str(calls20) in line, (path, line)
        assert "x-fleet-pass" in line, (path, line)
        base_accepts = [a for a in ch["accepts"] if a["network"] == "eip155:8453"]
        assert base_accepts and base_accepts[0]["amount"] == amount, path
        assert len(ch["resource"]["description"]) <= 500, path


def test_agent_card_declares_a2a_x402():
    card = agent_card(load_settings(), "https://stall.example")
    exts = card["capabilities"]["extensions"]
    assert [e["uri"] for e in exts] == [A2A_X402_URI]
    assert exts[0]["required"] is True
