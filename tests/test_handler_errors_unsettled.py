"""Item 11 (Round 6): handler-error settlement claim stated, under cap.

Behavior verified against pinned x402 2.25.0 FastAPI middleware
(handler >=400 returned without settlement; handler exception cancels)
and main.py Fleet-Pass refund on >=400/exception. This pins the listing
wording and the 500-char cap; it does not claim post-settlement
ledger/transport failures are uncharged.
"""
import app.main as main
from app.config import load_settings
from app.discovery import x402_manifest

PHRASE = "Handler errors unsettled."

def test_route_config_descriptions():
    assert main.routes
    for cfg in main.routes.values():
        assert PHRASE in cfg.description
        assert len(cfg.description) < 500, len(cfg.description)

def test_manifest_priced_descriptions():
    m = x402_manifest(load_settings(), "https://example.test")
    priced = [r for r in m["resources"] if r.get("price") not in (None, "$0.00")]
    assert priced
    for r in priced:
        assert PHRASE in r["description"], r["resource"]
        assert len(r["description"]) < 500
