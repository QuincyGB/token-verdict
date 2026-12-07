"""Fleet-internal verdict-watch path (Next-20 Round 2 item 16):
/v1/internal/verdict-watch serves StallRow's Watch Subscription
runner through the same secret gate as /v1/internal/verdict,
calling the paid route's own handler."""

import pytest
from fastapi.testclient import TestClient

import app.main as main

BODY = {"address": "0x940181a94A35A4569E4529A3CDfB74e38FD98631", "chain": "base"}
PATH = "/v1/internal/verdict-watch"


@pytest.fixture()
def client():
    return TestClient(main.app, raise_server_exceptions=False)


def _set_secret(value):
    object.__setattr__(main.settings, "fleet_internal_secret", value)


def test_internal_watch_404s_when_secret_unset(client):
    _set_secret(None)
    r = client.post(PATH, json=BODY)
    assert r.status_code == 404


def test_internal_watch_403s_on_wrong_secret(client):
    _set_secret("test-secret")
    r = client.post(PATH, json=BODY, headers={"x-fleet-internal-secret": "nope"})
    assert r.status_code == 403


def test_internal_watch_serves_paid_handler_with_secret(client, monkeypatch):
    _set_secret("test-secret")

    async def stub(req):
        return {"status": "baseline_established", "stubbed": True}

    monkeypatch.setattr(main, "verdict_watch", stub)
    r = client.post(
        PATH, json=BODY, headers={"x-fleet-internal-secret": "test-secret"}
    )
    assert r.status_code == 200
    assert r.json()["stubbed"] is True


def test_internal_watch_absent_from_manifest(client):
    _set_secret("test-secret")
    body = client.get("/.well-known/x402").json()
    urls = [r["resource"] for r in body["resources"]]
    assert not any("internal" in u for u in urls)
