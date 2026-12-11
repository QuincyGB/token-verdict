"""Token Verdict — x402 pay-per-call token risk analysis API.

Paid:   POST /v1/verdict   (USDC via x402 v2 "exact" scheme on Base;
        Solana mainnet rail too when SOLANA_RAIL_ENABLED is set)
        POST /v1/pre-trade ($0.03, Base) — combined PROCEED / CAUTION /
        ABORT from token + wallet + allowance legs
        POST /v1/batch-verdict ($0.10 flat, Base) — 1-25 token screen
        POST /v1/verdict-watch ($0.03, Base) — baseline a token's
        verdict, later calls return only what changed
Free:   GET  /health, /quote, /.well-known/x402, /skill.md, /llms.txt,
             /.well-known/agent-card.json,
        /example (one verdict end to end, for humans)
        POST /v1/nudge (fleet-health nudge inbox — signed mail, not
        a product) and POST /v1/internal/nudges (owner read, gated
        by the fleet internal secret like /v1/internal/verdict)
"""

from __future__ import annotations

import asyncio
import hmac
import html
import ipaddress
import json
import logging
import os
import socket
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from x402.http import FacilitatorConfig, HTTPFacilitatorClient, PaymentOption, RouteConfig
from x402.http.middleware import fastapi_payment_middleware
from x402.mechanisms.evm.exact.server import ExactEvmScheme
from x402.mechanisms.svm.exact.server import ExactSvmScheme as ExactSvmServerScheme
from x402.server import x402ResourceServer

from .batch import BatchUnavailable, run_batch
from .chain import is_address
from .config import load_settings
from .discovery import (
    OWNERSHIP_PROOFS,
    agent_card,
    bazaar_batch_extension,
    bazaar_extension,
    bazaar_pre_trade_extension,
    bazaar_second_opinion_extension,
    bazaar_verdict_watch_extension,
    fleet_pass_extension,
    llms_txt,
    skill_md,
    x402_manifest,
)
from .response_upgrades import attach_upgrades
from .evidence_bundle import attach_evidence_bundle
from .second_opinion import run_second_opinion
from .verdict_watch import VerdictWatchStore, resolve_watch_path, run_watch
from . import a2a as a2a_svc
from . import samples as samples_svc
from .openapi_examples import add_payment_info, add_worked_examples
from . import loop_offer as loop_offer_svc
from . import delivery_ledger as delivery_ledger_svc
from . import nudge as nudge_svc
from .nudge import NudgeStore, resolve_nudge_path
from .pretrade import PreTradeUnavailable, run_pre_trade
from .solana_rail import SvmReplayGuard, make_after_settle_hook, make_before_verify_hook
from .verdict import TokenNotFound, analyze

log = logging.getLogger("token-verdict")
logging.basicConfig(level=logging.INFO)

settings = load_settings()  # raises if payout wallet is a placeholder

# Fleet-health nudge inbox store (app/nudge.py): signed inbound mail
# in a small sqlite file; path resolution mirrors app/ledger.py.
_nudge_store = NudgeStore(resolve_nudge_path())

# Verdict-watch baseline store (app/verdict_watch.py): one snapshot
# per token+chain in a small sqlite file; path resolution mirrors
# app/ledger.py (mounted /data volume when present).
_verdict_watch_store = VerdictWatchStore(resolve_watch_path())

# --- x402 wiring -------------------------------------------------------------
# The facilitator is chosen by X402_FACILITATOR_URL alone (plus CDP keys for
# the CDP branch). Cataloging is settlement-driven per facilitator — each
# index lists only settlements through its OWN facilitator — so the env
# choice decides which catalog a settled payment feeds:
#   * CDP (api.cdp.coinbase.com, needs CDP_API_KEY_ID/SECRET): CDP Bazaar.
#   * PayAI (facilitator.payai.network, no key for exact): PayAI index.
#   * default keyless ultravioletadao: settles Base, feeds no major index.
# One deployment settles through one facilitator at a time; to appear in
# both indexes, settle at least one call under each configuration.
if settings.use_cdp:
    from .cdp_auth import cdp_facilitator_config

    assert settings.cdp_api_key_id and settings.cdp_api_key_secret
    facilitator = HTTPFacilitatorClient(
        cdp_facilitator_config(settings.cdp_api_key_id, settings.cdp_api_key_secret)
    )
    log.info("facilitator: CDP (Bazaar cataloging path)")
elif settings.use_payai:
    facilitator = HTTPFacilitatorClient(FacilitatorConfig(url=settings.facilitator_url))
    log.info("facilitator: PayAI (PayAI index cataloging path)")
else:
    facilitator = HTTPFacilitatorClient(FacilitatorConfig(url=settings.facilitator_url))
    log.info("facilitator: %s (%s)", settings.facilitator_url, settings.network)

resource_server = x402ResourceServer(facilitator)
resource_server.register(settings.network, ExactEvmScheme())

# --- Solana rail (env-gated; Base behaviour is unchanged when off) ----------
# Same facilitator: ultravioletadao's /supported lists x402 v2 exact on
# solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp alongside eip155:8453, so the one
# facilitator client settles both networks.
if settings.solana_enabled:
    resource_server.register(
        settings.solana_network,
        ExactSvmServerScheme(rpc_url=settings.solana_rpc_url),
    )
    _svm_replay_guard = SvmReplayGuard()
    resource_server.on_before_verify(
        make_before_verify_hook(
            _svm_replay_guard,
            solana_network=settings.solana_network,
            usdc_mint=settings.solana_usdc_mint,
        )
    )
    resource_server.on_after_settle(
        make_after_settle_hook(_svm_replay_guard, solana_network=settings.solana_network)
    )
    log.info(
        "solana rail enabled: %s payTo %s",
        settings.solana_network,
        settings.solana_pay_to,
    )


def _accepts_for(price: str) -> list[PaymentOption]:
    """Payment rails for a route at `price`: Base always; Solana too when
    the rail is enabled. The payment rail is independent of what a route
    analyses — pre-trade's wallet/allowance legs read Base state and
    batch-verdict screens Base tokens, but a caller may still PAY in
    Solana USDC for either, exactly as on /v1/verdict: the resource
    server settles whichever accept the caller picks, and the SVM hooks
    validate the amount against that route's own requirements."""
    options = [
        PaymentOption(
            scheme="exact",
            pay_to=settings.pay_to,
            price=price,
            network=settings.network,
        )
    ]
    if settings.solana_enabled:
        options.append(
            PaymentOption(
                scheme="exact",
                pay_to=settings.solana_pay_to,
                price=price,
                network=settings.solana_network,
            )
        )
    return options


_accepts = _accepts_for(settings.price_usdc)

# Route descriptions are echoed into the x402 payment payload's
# `resource` and schema-validated by the CDP facilitator at verify:
# its description cap is 500 chars (bisected externally: 500 passes,
# 501 fails; verdict-watch at 504 was rejected 2026-12-08/09 while the
# 512 this comment used to claim let it through). Keep every description (incl. the
# Solana clause below) under it — pinned by tests/test_description_cap.py.
VERDICT_DESCRIPTION = (
    "Send a token contract address, get a risk verdict. Returns SOLID / "
    "CAUTION / DANGER with a 0-100 score, six weighted market-structure "
    "signals (liquidity depth, volume churn, sell pressure, price action, "
    "trader breadth, pair age) and a written analyst take. Built for AI "
    "agents. Use this when an agent "
    "is about to buy, swap, or route funds into a token and needs a fast "
    "risk screen first. Handler errors unsettled."
    + (
        " Payable in USDC on Base or Solana — same price on either rail."
        if settings.solana_enabled
        else ""
    )
)

PRE_TRADE_DESCRIPTION = (
    "Go/no-go before an agent spends: PROCEED / CAUTION / "
    "ABORT from the token's market verdict, the counterparty wallet's "
    "sanctions, age and poisoning check, and — with a spender — its ERC-20 "
    "approvals. An unevaluable leg returns unknown and caps the verdict "
    "at CAUTION. 'compact' mode returns the decision, worst leg, and one "
    "summary per leg. Use this when swapping or routing funds "
    "needing token + wallet risk. Handler errors unsettled."
    + (
        " Payable in USDC on Base or Solana — same price on either rail."
        if settings.solana_enabled
        else ""
    )
)

SECOND_OPINION_DESCRIPTION = (
    "Second opinion on one token: the standard SOLID / CAUTION / "
    "DANGER verdict plus a consensus block of independent in-house "
    "signals — liquidity exit-depth, trader flow, and a Base "
    "contract-risk read — each with its own BUY / CAUTION / AVOID "
    "call and an agreement summary. The consensus is this service's "
    "own, not third-party. Use this when a screen "
    "is borderline and you want a cross-check before trading. Handler errors unsettled."
    + (
        " Payable in USDC on Base or Solana — same price on either rail."
        if settings.solana_enabled
        else ""
    )
)

VERDICT_WATCH_DESCRIPTION = (
    "Verdict watch: first call stores the "
    "SOLID / CAUTION / DANGER verdict — score plus the six signals — "
    "as the baseline; later calls return only what changed (score "
    "movement, verdict-band change, per-signal changes, signals newly "
    "flagged or cleared, market moves) plus the full current verdict. "
    "Use this when an agent screened a token and "
    "wants change detection on re-checks, not a fresh screen. Handler errors unsettled."
    + (
        " Payable in USDC on Base or Solana — same price on either rail."
        if settings.solana_enabled
        else ""
    )
)

BATCH_DESCRIPTION = (
    "Screen up to 25 Base tokens in one flat-fee call: per-token SOLID / "
    "CAUTION / DANGER verdicts with scores and signals, sorted riskiest "
    "first, plus counts; tokens that cannot be fetched return "
    "UNKNOWN with a reason, and if most of the batch fails the call fails "
    "unsettled. 'compact' mode returns per-token verdict and score plus "
    "the counts only. Use this when screening candidate tokens before "
    "trading. Handler errors unsettled."
    + (
        " Payable in USDC on Base or Solana — same price on either rail."
        if settings.solana_enabled
        else ""
    )
)


routes = {
    "POST /v1/verdict": RouteConfig(
        resource=f"{settings.canonical_base_url}/v1/verdict",
        accepts=_accepts,
        description=VERDICT_DESCRIPTION,
        mime_type="application/json",
        service_name=settings.display_name,  # ≤32 chars, forwarded to Bazaar
        tags=["token-risk-check", "rug-check", "token-screening", "base"],  # task words, max five
        extensions={
            "bazaar": bazaar_extension(),
            "fleet-pass": fleet_pass_extension(
                int(round(float(settings.price_usdc.lstrip("$")) * 1_000_000)),
                settings.price_usdc,
            ),
        },
    ),
    "POST /v1/pre-trade": RouteConfig(
        resource=f"{settings.canonical_base_url}/v1/pre-trade",
        accepts=_accepts_for(settings.pre_trade_price_usdc),
        description=PRE_TRADE_DESCRIPTION,
        mime_type="application/json",
        service_name=settings.display_name,
        tags=["pre-trade", "token-risk-check", "wallet-risk", "base"],  # task words, max five
        extensions={
            "bazaar": bazaar_pre_trade_extension(),
            # compact: pre-trade's challenge header is the fleet's
            # closest to the Railway edge limit (2026-11-22 outage).
            "fleet-pass": fleet_pass_extension(
                int(round(float(settings.pre_trade_price_usdc.lstrip("$")) * 1_000_000)),
                settings.pre_trade_price_usdc,
                compact=True,
            ),
        },
    ),
    "POST /v1/batch-verdict": RouteConfig(
        resource=f"{settings.canonical_base_url}/v1/batch-verdict",
        accepts=_accepts_for(settings.batch_verdict_price_usdc),
        description=BATCH_DESCRIPTION,
        mime_type="application/json",
        service_name=settings.display_name,
        tags=["batch-token-screening", "token-risk", "screening", "base"],  # task words, max five
        extensions={
            "bazaar": bazaar_batch_extension(),
            "fleet-pass": fleet_pass_extension(
                int(round(float(settings.batch_verdict_price_usdc.lstrip("$")) * 1_000_000)),
                settings.batch_verdict_price_usdc,
            ),
        },
    ),
    "POST /v1/second-opinion": RouteConfig(
        resource=f"{settings.canonical_base_url}/v1/second-opinion",
        accepts=_accepts_for(settings.second_opinion_price_usdc),
        description=SECOND_OPINION_DESCRIPTION,
        mime_type="application/json",
        service_name=settings.display_name,
        tags=["second-opinion", "token-risk", "consensus", "base"],  # task words, max five
        extensions={
            "bazaar": bazaar_second_opinion_extension(),
            "fleet-pass": fleet_pass_extension(
                int(round(float(settings.second_opinion_price_usdc.lstrip("$")) * 1_000_000)),
                settings.second_opinion_price_usdc,
            ),
        },
    ),
    "POST /v1/verdict-watch": RouteConfig(
        resource=f"{settings.canonical_base_url}/v1/verdict-watch",
        accepts=_accepts_for(settings.verdict_watch_price_usdc),
        description=VERDICT_WATCH_DESCRIPTION,
        mime_type="application/json",
        service_name=settings.display_name,
        tags=["token-monitoring", "change-detection", "verdict-watch", "base"],  # task words, max five
        extensions={
            "bazaar": bazaar_verdict_watch_extension(),
            "fleet-pass": fleet_pass_extension(
                int(round(float(settings.verdict_watch_price_usdc.lstrip("$")) * 1_000_000)),
                settings.verdict_watch_price_usdc,
            ),
        },
    ),
}

# --- app ---------------------------------------------------------------------
app = FastAPI(title="token-verdict", version="1.0.0")


def _openapi_with_ownership_proofs():
    """Default OpenAPI document plus the x402scan ownership-proof root
    keys (x-discovery / x-agentcash-provenance). x402scan reads these to
    verify control of the payTo address — see OWNERSHIP_PROOFS in
    discovery.py; removing them un-verifies the listing."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    add_worked_examples(schema)
    # AgentCash canonical discovery (W8 spec 3b): paid operations carry
    # x-payment-info + a declared 402 response, derived from settings --
    # the same prices / network / payTo the route configs above charge.
    _protocols = [
        {"x402": {"scheme": "exact", "network": settings.network, "payTo": settings.pay_to}}
    ]
    if settings.solana_enabled:
        _protocols.append(
            {"x402": {"scheme": "exact", "network": settings.solana_network, "payTo": settings.solana_pay_to}}
        )
    add_payment_info(
        schema,
        {
            path: {
                "amount": price.strip().lstrip("$"),
                "protocols": _protocols,
            }
            for path, price in (
                ("/v1/verdict", settings.price_usdc),
                ("/v1/pre-trade", settings.pre_trade_price_usdc),
                ("/v1/batch-verdict", settings.batch_verdict_price_usdc),
                ("/v1/second-opinion", settings.second_opinion_price_usdc),
                ("/v1/verdict-watch", settings.verdict_watch_price_usdc),
            )
        },
        guidance=(
            f"{settings.service_name} sells pay-per-call token risk verdicts over the "
            f"x402 protocol (v2, exact scheme, USDC on {settings.network}, payTo "
            f"{settings.pay_to}). Paid operations are marked with x-payment-info; "
            "call one without payment to receive the HTTP 402 challenge, pay it "
            "with any x402 v2 client, and retry with the payment proof -- no "
            "account or API key. Prices in x-payment-info are decimal USD and "
            "match the live 402 challenge. Free discovery: GET /.well-known/x402, "
            "/quote and /health. Contact: patrol@verdictrow.com."
        ),
    )
    schema["x-discovery"] = {"ownershipProofs": OWNERSHIP_PROOFS}
    schema["x-agentcash-provenance"] = {"ownershipProofs": OWNERSHIP_PROOFS}
    app.openapi_schema = schema
    return schema


app.openapi = _openapi_with_ownership_proofs

# Build the payment middleware ONCE. Constructing it runs the SDK's
# initialize(), which synchronously fetches the facilitator's /supported
# document over the network — building it per request (as this module did
# originally) added a full external round-trip, on the event loop, to
# EVERY request including /health and the unpaid 402 challenge. That was
# the fleet's latency-variance problem (2026-10-24): Settled's latency
# component whipsawed 7/15 → 1/15 → 4/15 on a service that hadn't changed.
_payment_middleware = fastapi_payment_middleware(routes, resource_server)


# --- graceful-failure handlers (Next-20 #18) --------------------------------
# Caller faults answer in the fleet's {error, code} shape, naming the
# offending field — FastAPI's default {"detail": [...]} body does not.
# A missing field is named as required, a malformed body as JSON, any
# other violation with its field and expectation. 422 never settles.


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    parts: list[str] = []
    for err in exc.errors():
        names = [str(p) for p in err.get("loc", ()) if isinstance(p, str) and p not in ("body", "query", "path")]
        field = names[-1] if names else "request"
        if err.get("type") == "missing":
            parts.append(f"'{field}' is required")
        elif err.get("type") == "json_invalid":
            parts.append("request body is not valid JSON")
        else:
            parts.append(f"'{field}': {err.get('msg', 'invalid value')}")
    return JSONResponse(
        {"error": "; ".join(parts) or "invalid request", "code": "validation_error"},
        status_code=422,
    )


# Backstop: no bare 500 ever leaves this service. An unexpected failure
# is a fleet-shaped 502 — it never settles, and a Fleet-Pass debit
# behind it has already been refunded by the middleware's exception
# path above.


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        {"error": "internal failure", "code": "internal_error"}, status_code=502
    )


_PASS_PATHS = {"/v1/verdict", "/v1/pre-trade", "/v1/batch-verdict", "/v1/second-opinion", "/v1/verdict-watch"}


def _price_units(price: str) -> int:
    """USDC smallest units for a settings price string ("$0.02" ->
    20000) — derived from the same string the x402 route charges,
    never restated by hand."""
    return int(round(float(price.strip().lstrip("$")) * 1_000_000))


# This stall's priced routes and their enforced amounts, derived
# from settings (the values the RouteConfigs above charge).
PRICE_UNITS = {
    "/v1/verdict": _price_units(settings.price_usdc),
    "/v1/pre-trade": _price_units(settings.pre_trade_price_usdc),
    "/v1/batch-verdict": _price_units(settings.batch_verdict_price_usdc),
    "/v1/second-opinion": _price_units(settings.second_opinion_price_usdc),
    "/v1/verdict-watch": _price_units(settings.verdict_watch_price_usdc),
}


# --- loop block delivery layer (Next-20 #1) --------------------------------
# The verdict_row_loop block (app/loop_offer.py) attaches HERE —
# once, at the delivery layer every funding path passes through
# (this middleware owns the per-call payment dispatch and the
# Fleet Pass debit) — so EVERY successful paid delivery on every
# priced route carries it: per-call (Base or Solana rail) and
# Fleet-Pass funded alike. The fleet-internal and RapidAPI unpaid
# paths call the handlers directly, bypassing this middleware, and
# never carry it.
#
# Guardrails: only POSTs to PRICE_UNITS routes with a 2xx JSON
# response are eligible; error responses (>= 400, plus 2xx bodies
# carrying a top-level "error") and unpaid 402 challenges NEVER
# carry the block. Bodies are never rewritten when they are large
# or streaming: anything over the cap below streams through
# byte-identical. (Next-20 #5 per-wallet memory is scoped to
# StallRow / RouteVerdict / ListSmith — this stall's block is the
# static one.)
_LOOP_MAX_JSON_BYTES = 1_000_000


def _rebuild_response(body: bytes, response, media_type: str | None):
    """A response carrying `body` with the original status and
    headers (minus the framing headers the new body recomputes)."""
    rebuilt = Response(
        content=body,
        status_code=response.status_code,
        media_type=media_type,
        background=response.background,
    )
    for key, value in response.headers.items():
        if key.lower() not in ("content-type", "content-length"):
            rebuilt.headers[key] = value
    return rebuilt


def _mirror_challenge_body(response):
    """Market402 compatibility (2026-11-04): mirror the x402 v2
    challenge into the 402 response BODY.

    The SDK answers unpaid calls with the challenge only in the
    PAYMENT-REQUIRED header and an empty ({}) body. Some machine
    buyers (Market402's self-test — fleet probe harness, Next-20
    #17, found 0/5 stalls passing 2026-11-04) parse the challenge
    from the body in the v1 style and report x402Version / accepts
    / payTo / amount / network all missing. The body set here is
    the header's own decoded challenge object, mirrored at response
    time so body and header can never drift; _rebuild_response
    copies the header itself through untouched. Purely additive:
    non-402 responses, 402s without the header, 402s carrying a
    real body, and any decode failure all pass through unchanged."""
    if response.status_code != 402:
        return response
    header = response.headers.get("payment-required")
    if not header:
        return response
    if getattr(response, "body", None) not in (b"", b"{}"):
        return response
    import base64

    try:
        challenge = json.loads(base64.b64decode(header))
    except Exception:  # noqa: BLE001 — never break a challenge on decode
        return response
    if not isinstance(challenge, dict) or "accepts" not in challenge:
        return response
    return _rebuild_response(
        json.dumps(challenge).encode(), response, "application/json"
    )


async def _attach_loop_offer(request: Request, response):
    """Attach the verdict_row_loop block to a successful paid
    delivery response."""
    if (
        request.method != "POST"
        or request.url.path not in PRICE_UNITS
        or not (200 <= response.status_code < 300)
    ):
        return response
    content_type = response.headers.get("content-type") or ""
    if "application/json" not in content_type:
        return response
    content_length = response.headers.get("content-length")
    if (
        content_length is not None
        and content_length.isdigit()
        and int(content_length) > _LOOP_MAX_JSON_BYTES
    ):
        # Large/streaming delivery: never buffered, never rewritten.
        return response
    chunks: list[bytes] = []
    total = 0
    body_iterator = getattr(response, "body_iterator", None)
    if body_iterator is None:
        # A plain starlette Response carries no body_iterator —
        # only StreamingResponse does. The x402 SDK returns exactly
        # a plain Response after a successful settle (it buffered
        # the handler's body itself to settle, then rebuilt the
        # response from those bytes), so a per-call delivery reaches
        # here in that shape, while pack/pass-funded deliveries
        # arrive as BaseHTTPMiddleware streaming responses. Present
        # the already-buffered body as a one-chunk iterator so the
        # size accounting below runs unchanged for both shapes.
        # (Same fix as stall-row fbf7c48, 2026-11-06 — this stall's
        # loop layer shipped in 0437f74 with the streaming-only
        # assumption and was never patched; settled /v1/verdict
        # calls 502ed here until 2026-11-07.)
        buffered = response.body or b""

        async def _one_chunk():
            if buffered:
                yield buffered

        body_iterator = _one_chunk()
    iterator = body_iterator.__aiter__()
    async for chunk in iterator:
        if isinstance(chunk, str):
            chunk = chunk.encode()
        chunks.append(chunk)
        total += len(chunk)
        if total > _LOOP_MAX_JSON_BYTES:
            # Overflow mid-stream: replay what was read and keep
            # streaming the rest, byte-identical.
            async def _replay():
                for part in chunks:
                    yield part
                async for part in iterator:
                    yield part

            replayed = StreamingResponse(
                _replay(),
                status_code=response.status_code,
                media_type=content_type,
                background=response.background,
            )
            for key, value in response.headers.items():
                if key.lower() != "content-type":
                    replayed.headers[key] = value
            return replayed
    body = b"".join(chunks)
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001 — not JSON after all: pass through
        return _rebuild_response(body, response, content_type)
    if not isinstance(data, dict) or "error" in data:
        # Not a delivery dict, or a 2xx error report: no block.
        return _rebuild_response(body, response, content_type)
    loop_offer_svc.attach_loop_offer(data)
    # Evidence upgrade (W2): the settlement tx is knowable only HERE,
    # after the x402 middleware settled — the handler attached the
    # evidence block with settlement_tx null. Fill it from the
    # settlement receipt header when one is present (per-call
    # deliveries); Fleet-Pass deliveries carry no receipt and keep
    # null, the pass debit being their settlement record.
    evidence = data.get("evidence")
    if isinstance(evidence, dict) and evidence.get("settlement_tx") is None:
        receipt = delivery_ledger_svc.extract_receipt(response)
        if receipt and receipt.get("transaction"):
            evidence["settlement_tx"] = receipt["transaction"]
    return _rebuild_response(
        json.dumps(data).encode(), response, "application/json"
    )


@app.middleware("http")
async def x402_middleware(request: Request, call_next):
    # A call presenting a Fleet Pass id is paid from the pass ledger
    # in StallRow: debit before the handler, refund on failure.
    from . import fleet_pass as _fleet_pass

    debit = await _fleet_pass.debit_for(request, settings.service_name, _PASS_PATHS)
    if isinstance(debit, JSONResponse):
        return debit
    if debit:
        try:
            response = await call_next(request)
        except Exception:
            # A handler that raises must not keep the debit: refund on
            # the exception path too, then let the catch-all handler
            # shape the failure (Next-20 #18).
            await _fleet_pass.refund(debit)
            raise
        if response.status_code >= 400:
            await _fleet_pass.refund(debit)
            return response
        response = await _attach_loop_offer(request, response)
        try:
            await delivery_ledger_svc.record_for_delivery(
                request,
                response,
                service=settings.service_name,
                price_units=PRICE_UNITS,
                facilitator=delivery_ledger_svc.facilitator_label(settings),
                debit_id=debit,
            )
        except Exception:
            # Fail-closed recording (2026-11-07): a delivery whose
            # ledger record cannot be written must not keep the
            # debit either — refund, then fail loudly.
            await _fleet_pass.refund(debit)
            raise
        return response
    response = await _payment_middleware(request, call_next)
    response = _mirror_challenge_body(response)
    response = await _attach_loop_offer(request, response)
    # Fail-closed delivery recording (2026-11-07): the settlement is
    # recorded in the fleet delivery ledger before the delivery is
    # released; a record failure raises and fails the delivery
    # loudly rather than passing as a settled-but-unrecorded sale.
    await delivery_ledger_svc.record_for_delivery(
        request,
        response,
        service=settings.service_name,
        price_units=PRICE_UNITS,
        facilitator=delivery_ledger_svc.facilitator_label(settings),
    )
    return response


# Request-body cap (security audit 2026-10-25): every legitimate body in
# this API is a small JSON document; an uncapped body lets a caller
# stream unbounded bytes at the parser. Chunked bodies without a
# Content-Length are the residual gap (terminated at the edge).
_MAX_BODY_BYTES = 1024 * 1024


@app.middleware("http")
async def _body_cap(request: Request, call_next):
    length = request.headers.get("content-length")
    if length is not None and length.isdigit() and int(length) > _MAX_BODY_BYTES:
        return JSONResponse({"error": "request body too large"}, status_code=413)
    return await call_next(request)


def _scrub_upstreams(text: str) -> str:
    """Never echo a configured upstream URL in an error body: an RPC or
    indexer URL can carry an API key in its path (security audit
    2026-10-25)."""
    for url in (settings.base_rpc_url, settings.blockscout_base_url):
        if url:
            text = text.replace(url, "[upstream]")
    return text


class VerdictRequest(BaseModel):
    address: str = Field(description="Token contract address (0x...)")
    chain: str = Field(default="base", description="Chain id label: base | ethereum | solana")
    evidence_bundle: bool = Field(
        default=False,
        description="Opt-in (Next-20 item 12): attach an evidence_bundle {report, report_hash, signature} wrapping the delivered report. Default off — responses are byte-identical to before.",
    )


class PreTradeRequest(BaseModel):
    token_address: str = Field(description="Token contract address (0x...) the trade would buy or receive")
    chain: str = Field(default="base", description="Chain of the token leg: base | ethereum | solana (wallet legs are Base-only)")
    wallet_address: str | None = Field(default=None, description="Optional Base wallet to check (sanctions, age, poisoning)")
    spender: str | None = Field(default=None, description="Optional spender contract; with wallet_address adds the allowance leg")
    mode: str = Field(
        default="full",
        description="'full' (default) returns every leg in full; 'compact' returns the decision, the worst leg, and one summary per leg",
    )


class BatchVerdictRequest(BaseModel):
    token_addresses: list[str] = Field(
        min_length=1,
        max_length=25,
        description="1-25 Base token contract addresses (0x...); duplicates are screened once",
    )
    mode: str = Field(
        default="full",
        description="'full' (default) returns every per-token verdict in full; 'compact' returns per-token address, symbol, verdict and score plus the summary counts",
    )


def _public_base(request: Request) -> str:
    """Public base URL of this service. Railway terminates TLS at the edge,
    so the request scheme arrives as http — indexers and agents need https."""
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base


LANDING_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Token Verdict — pay-per-call token risk verdicts for AI agents</title>
<meta name="description" content="Before an AI agent spends real money on a token, it pays $0.02 to ask Token Verdict first. SOLID / CAUTION / DANGER verdicts over x402 — payable in USDC on Base or Solana. No accounts, no API keys: payment is the authentication.">
<style>
  body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
         max-width: 760px; margin: 40px auto; padding: 0 20px 60px;
         line-height: 1.55; color: #16202a; background: #fbfcfd; }
  h1 { font-size: 2rem; margin-bottom: .2em; }
  .tag { font-size: 1.1rem; color: #33475b; margin-top: 0; }
  code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  pre { background: #0f1b26; color: #dcebf5; padding: 14px 16px;
        border-radius: 8px; overflow-x: auto; font-size: .85rem; }
  table { border-collapse: collapse; width: 100%; margin: 1em 0; }
  td, th { border-bottom: 1px solid #dde5ec; padding: 6px 8px;
           text-align: left; vertical-align: top; }
  .pill { display: inline-block; background: #e7f0e9; color: #1d5c33;
          border-radius: 999px; padding: 2px 10px; font-size: .85rem; }
  a { color: #0b5cad; }
  .limits { background: #fdf6e5; border: 1px solid #ecd9a0;
            border-radius: 8px; padding: 10px 14px; }
</style>
</head>
<body>
<h1>Token Verdict</h1>
<p class="tag">Before an AI agent spends real money on a token, it pays
<strong>$0.02</strong> to ask Token Verdict first — a pay-per-call risk score
for the agent economy. No accounts, no API keys: <em>payment is the
authentication.</em></p>

<p><span class="pill">Live on Base + Solana mainnet</span>
<span class="pill">x402 v2 · exact scheme</span>
<span class="pill">$0.02 USDC / call</span></p>

<h2>What an agent gets</h2>
<p>One <code>POST /v1/verdict</code> with a token contract address returns:</p>
<ul>
  <li>a verdict — <strong>SOLID</strong>, <strong>CAUTION</strong>, or
      <strong>DANGER</strong></li>
  <li>a risk score from 0 to 100</li>
  <li>six weighted market-structure signals — liquidity depth, volume churn,
      sell pressure, price action, trader breadth, pair age — each scored and
      explained in plain English</li>
  <li>a short written analyst take, plus the raw market data the verdict was
      derived from, so any caller can re-check the math</li>
</ul>

<h2>How to call it</h2>
<pre>curl -X POST https://token-verdict-production.up.railway.app/v1/verdict \\
  -H 'content-type: application/json' \\
  -d '{"address":"0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b","chain":"base"}'</pre>
<p>Unpaid calls return an HTTP 402 x402 challenge (price, asset, network,
pay-to wallet). Pay $0.02 USDC on Base or Solana with any x402 v2 client, retry with
the payment header, and the verdict comes back. There is no signup and no
key to manage — the settlement is the credential.</p>

<p><strong>Worked example:</strong> <a href="/example">one complete verdict,
step by step</a> — discovery, the request, the real 402 challenge, the
payment, and the response.</p>

<h2>Endpoints</h2>
<table>
  <tr><th>Route</th><th>Price</th><th>Purpose</th></tr>
  <tr><td><code>POST /v1/verdict</code></td><td>$0.02</td>
      <td>Token risk verdict (paid, x402)</td></tr>
  <tr><td><code>POST /v1/pre-trade</code></td><td>$0.03</td>
      <td>Combined PROCEED / CAUTION / ABORT before a trade — token +
      wallet + allowance legs (paid, x402, Base)</td></tr>
  <tr><td><code>POST /v1/batch-verdict</code></td><td>$0.10</td>
      <td>Screen 1–25 Base tokens in one call, riskiest first (paid, x402)</td></tr>
  <tr><td><code>POST /v1/second-opinion</code></td><td>$0.03</td>
      <td>Standard verdict plus a consensus block of independent
      in-house signals (paid, x402)</td></tr>
  <tr><td><code>POST /v1/verdict-watch</code></td><td>$0.03</td>
      <td>Baseline a token's verdict; later calls return only what
      changed (paid, x402)</td></tr>
  <tr><td><code>GET /example</code></td><td>free</td>
      <td>One verdict end to end — worked example for humans</td></tr>
  <tr><td><code>GET /quote</code></td><td>free</td>
      <td>Price, asset, network, pay-to wallet</td></tr>
  <tr><td><code>GET /.well-known/x402</code></td><td>free</td>
      <td>Machine-readable service manifest</td></tr>
  <tr><td><code>GET /skill.md</code></td><td>free</td>
      <td>Documentation written for agents</td></tr>
  <tr><td><code>GET /llms.txt</code></td><td>free</td>
      <td>Compact agent index</td></tr>
  <tr><td><code>GET /health</code></td><td>free</td><td>Liveness</td></tr>
</table>

<p>Also discoverable via the x402 Bazaar discovery extension embedded in the
402 challenge itself, and listed on Coinbase's Agent Bazaar (resource
21729). Source code:
<a href="https://github.com/QuincyGB/token-verdict">github.com/QuincyGB/token-verdict</a>
(public source — the scoring engine is deterministic and fully
inspectable, and the test suite ships with it).</p>

<div class="limits">
<strong>Honest limits:</strong> Token Verdict reads market structure. It does
not simulate the token contract for honeypots or measure holder
concentration — those need a paid indexer, and they are on the roadmap. The
verdict says what the market looks like, not what the contract does. Market
data, not financial advice.
</div>
</body>
</html>
"""


# --- /example: one verdict, end to end (for humans) ---------------------------
# The 402 challenge rendered here is the REAL challenge this service returns:
# resource + accepts are the live payment terms (same values as the capture
# saved on 2026-10-09 and re-verified against a live unpaid call on
# 2026-10-10). The single disclosed edit: the Bazaar extension's sample
# *output* is elided, because a sample verdict is exactly what this page
# refuses to publish.
#
# The verdict section is populated ONLY from a real paid capture: drop a
# verbatim paid response at app/example_verdict.json and it renders as-is.
# Until then the section states, plainly, that it is awaiting that capture.
# No mock verdicts, ever — a risk product faking its own example would be
# the story, not the demo.

_EXAMPLE_TOKEN = "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b"
_USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


def _load_example_verdict() -> dict | None:
    path = os.path.join(os.path.dirname(__file__), "example_verdict.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "verdict" in data and "signals" in data:
            return data
    except (OSError, ValueError):
        pass
    return None


_EXAMPLE_VERDICT = _load_example_verdict()


def _example_bazaar_extension() -> dict:
    """The live bazaar extension with ONLY the sample output elided —
    the schemas stay complete; the page's rule is about not publishing
    an example verdict as if it were a capture (see step 4)."""
    ext = bazaar_extension()
    ext["info"]["output"]["example"] = (
        "… (elided — see step 4: this page publishes only real captured verdicts)"
    )
    return ext


def _example_challenge() -> dict:
    return {
        "x402Version": 2,
        "error": "Payment required",
        "resource": {
            "url": "https://token-verdict-production.up.railway.app/v1/verdict",
            "description": VERDICT_DESCRIPTION,
            "mimeType": "application/json",
            "serviceName": "token-verdict",
            "tags": ["tokens", "defi", "risk", "research", "agents"],
        },
        "accepts": [
            {
                "scheme": "exact",
                "network": settings.network,
                "asset": _USDC_BASE,
                "amount": "20000",
                "payTo": settings.pay_to,
                "maxTimeoutSeconds": 300,
                "extra": {"name": "USD Coin", "version": "2"},
            }
        ],
        "extensions": {"bazaar": _example_bazaar_extension()},
    }


def _verdict_section() -> str:
    v = _EXAMPLE_VERDICT
    if v is None:
        return """
<h2>Step 4 — The verdict</h2>
<div class="pending">
<strong>Status: awaiting the first published capture.</strong> This section
is filled by a real paid call — the exact response the service returns once
the $0.02 settles — published here verbatim. We don't post mock verdicts: a
risk product that fakes its own example would be the story, not the demo.
</div>
<p>When the payment settles, the retried call returns JSON with:</p>
<ul>
  <li><code>verdict</code> — SOLID, CAUTION, or DANGER</li>
  <li><code>score</code> — risk score, 0 (safest) to 100 (riskiest)</li>
  <li><code>signals</code> — the six market-structure signals (liquidity
      depth, volume churn, sell pressure, price action, trader breadth,
      pair age), each with its own score, weight, and a plain-English
      detail line</li>
  <li><code>take</code> — a short written analyst summary</li>
  <li><code>market</code> — the raw market data the verdict was derived
      from, so any caller can re-check the math</li>
</ul>
<p>Every step above this one is live and free right now — the manifest, the
quote, and the 402 challenge. Only the verdict itself is paywalled, at
$0.02.</p>
"""
    esc = html.escape
    tok = v.get("token") or {}
    sym = ""
    if tok.get("symbol"):
        sym = f" ({esc(str(tok['symbol']))} — {esc(str(tok.get('name', '')))})"
    rows = []
    for s in v.get("signals") or []:
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                esc(str(s.get("name", ""))),
                esc(str(s.get("score", ""))),
                esc(str(s.get("weight", ""))),
                esc(str(s.get("detail", ""))),
            )
        )
    mkt = v.get("market") or {}
    pill_cls = {
        "SOLID": "v-solid",
        "CAUTION": "v-caution",
        "DANGER": "v-danger",
    }.get(str(v.get("verdict", "")).upper(), "pill")
    return f"""
<h2>Step 4 — The verdict (a real paid capture)</h2>
<p>This is the verbatim response of a real paid call for
<code>{esc(str(tok.get('address', _EXAMPLE_TOKEN)))}</code>{sym}:</p>
<p><span class="pill {pill_cls}">{esc(str(v.get('verdict', '')))}</span>
<strong>Risk score: {esc(str(v.get('score', '')))} / 100</strong></p>
<table>
  <tr><th>Signal</th><th>Score</th><th>Weight</th><th>Detail</th></tr>
  {''.join(rows)}
</table>
<p><strong>Analyst take:</strong> {esc(str(v.get('take', '')))}</p>
<p>The market data it was derived from: price ${esc(str(mkt.get('price_usd', '')))},
liquidity ${esc(str(mkt.get('liquidity_usd', '')))}, 24h volume
${esc(str(mkt.get('volume_24h_usd', '')))}, 24h price change
{esc(str(mkt.get('price_change_24h_pct', '')))}% on
{esc(str(mkt.get('dex', '')))}. Any caller can reproduce this response —
and re-check every number in it — for $0.02.</p>
"""


EXAMPLE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>One verdict, end to end — Token Verdict</title>
<meta name="description" content="A complete Token Verdict call, step by step: discovery, the request, the real HTTP 402 x402 challenge, the $0.02 payment on Base, and the verdict — published only from a real paid capture.">
<style>
  body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
         max-width: 760px; margin: 40px auto; padding: 0 20px 60px;
         line-height: 1.55; color: #16202a; background: #fbfcfd; }
  h1 { font-size: 2rem; margin-bottom: .2em; }
  .tag { font-size: 1.1rem; color: #33475b; margin-top: 0; }
  code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  pre { background: #0f1b26; color: #dcebf5; padding: 14px 16px;
        border-radius: 8px; overflow-x: auto; font-size: .85rem; }
  table { border-collapse: collapse; width: 100%; margin: 1em 0; }
  td, th { border-bottom: 1px solid #dde5ec; padding: 6px 8px;
           text-align: left; vertical-align: top; }
  .pill { display: inline-block; background: #e7f0e9; color: #1d5c33;
          border-radius: 999px; padding: 2px 10px; font-size: .85rem; }
  .v-solid { background: #e7f0e9; color: #1d5c33; }
  .v-caution { background: #fdf6e5; color: #8a6d00; }
  .v-danger { background: #fdecec; color: #8c1d2c; }
  a { color: #0b5cad; }
  .pending { background: #fdf6e5; border: 1px solid #ecd9a0;
             border-radius: 8px; padding: 10px 14px; }
</style>
</head>
<body>
<h1>One verdict, end to end</h1>
<p class="tag">Token Verdict is built for AI agents, so its
&ldquo;interface&rdquo; is a conversation between machines. Here is that
conversation, translated — the steps an agent runs, with the real data at
each step.</p>

<p>The scenario: an autonomous trading agent is about to buy the token at
<code>0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b</code> on Base. Before it
spends anything, it asks Token Verdict first.</p>

<h2>Step 0 — Discovery (free)</h2>
<p>The agent finds the service with no human involved: a machine-readable
manifest at <a href="/.well-known/x402"><code>/.well-known/x402</code></a>,
documentation written for agents at <a href="/skill.md"><code>/skill.md</code></a>,
a public price quote at <a href="/quote"><code>/quote</code></a> — and a
listing on Coinbase's Agent Bazaar (resource 21729).</p>

<h2>Step 1 — The request (free)</h2>
<pre>curl -X POST https://token-verdict-production.up.railway.app/v1/verdict \\
  -H 'content-type: application/json' \\
  -d '{"address":"0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b","chain":"base"}'</pre>
<p>No account, no API key, no dashboard. The call is a token address and a
chain — nothing else.</p>

<h2>Step 2 — The 402 challenge (free)</h2>
<p>Unpaid, the service answers <strong>HTTP 402 Payment Required</strong>,
with the challenge carried in the <code>payment-required</code> response
header. Decoded, it is the price tag and the payment instructions in one
object — this is the real challenge this service returns:</p>
<pre>__CHALLENGE_JSON__</pre>
<p>Read it as: pay <strong>$0.02</strong> — 20,000 micro-units of USDC (the
asset contract above) — on <strong>Base</strong> (<code>eip155:8453</code>),
to the <code>payTo</code> wallet in the object, within 300 seconds. One
disclosed edit: the Bazaar extension's sample <em>output</em> is elided —
see step 4 for why.</p>

<h2>Step 3 — The payment ($0.02)</h2>
<p>Any x402 v2 client reads the challenge, signs an
&ldquo;exact&rdquo;-scheme payment authorization from the agent's own
wallet, and a facilitator settles it on Base. The agent then retries the
<em>identical</em> POST with the payment proof attached. There is no login
before or after: <strong>the payment is the authentication</strong>, and
the settlement receipt travels back with the response.</p>

__VERDICT_SECTION__

<p><a href="/">&larr; Token Verdict home</a> &middot; Source:
<a href="https://github.com/QuincyGB/token-verdict">github.com/QuincyGB/token-verdict</a></p>
</body>
</html>
"""


@app.get("/example", response_class=HTMLResponse)
async def example():
    challenge = html.escape(json.dumps(_example_challenge(), indent=2))
    page = EXAMPLE_HTML.replace("__CHALLENGE_JSON__", challenge)
    return page.replace("__VERDICT_SECTION__", _verdict_section())


A2A_HOW = (
    "POST /v1/verdict with {\"contract\": \"<token contract address>\"} — "
    "$0.02 USDC on Base via x402 v2 (exact scheme) for a SOLID / CAUTION / "
    "DANGER risk verdict with a 0-100 score. Also: /v1/pre-trade ($0.03), "
    "/v1/batch-verdict ($0.10), /v1/second-opinion ($0.03), "
    "/v1/verdict-watch ($0.03). Unpaid calls return the 402 payment "
    "challenge. Free: GET /quote, GET /health, "
    "GET /.well-known/agent-card.json."
)


@app.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    # Content negotiation: browsers (Accept: text/html) keep the landing
    # page; agent clients and marketplace probes, which ask for JSON (or
    # send no HTML preference), get a machine-readable agent document —
    # an HTML-only root reads as "not an agent" to A2A health checks
    # (AgentBazaar, observed 2026-12-06; see app/a2a.py).
    accept = request.headers.get("accept", "")
    if "text/html" not in accept:
        card = agent_card(settings, settings.canonical_base_url)
        return JSONResponse({
            "name": card["name"],
            "description": card["description"],
            "url": card["url"],
            "status": "ok",
            "protocols": ["a2a", "x402"],
            "agent_card": card["url"] + "/.well-known/agent-card.json",
            "health": card["url"] + "/health",
            "how": A2A_HOW,
        })
    return LANDING_HTML


async def _a2a_dispatch(request: Request):
    """A2A JSON-RPC at the root and at /a2a. Non-JSON-RPC POSTs keep the
    pre-A2A behaviour (405, as FastAPI answered before these routes)."""
    try:
        payload = await request.json()
    except Exception:
        return Response(status_code=405)
    if not isinstance(payload, dict) or "method" not in payload:
        return Response(status_code=405)
    card = agent_card(settings, settings.canonical_base_url)
    method = payload.get("method") or ""
    if method in ("message/send", "SendMessage", "message/stream",
                  "SendStreamingMessage"):
        # Payment-gated skill dispatch (Next-20 item 17): a message
        # that names a paid skill is handled there; anything else
        # returns None and keeps the free probe behaviour below.
        handled = await _a2a_skill_dispatch(payload, request)
        if handled is not None:
            return JSONResponse(handled)
    body = a2a_svc.handle_rpc(
        payload,
        name=card["name"],
        description=card["description"],
        how=A2A_HOW,
        version_header=request.headers.get("a2a-version"),
        card_provider=lambda: card,
    )
    return JSONResponse(body)


@app.post("/")
async def root_a2a(request: Request):
    return await _a2a_dispatch(request)


@app.post("/a2a")
async def a2a_endpoint(request: Request):
    return await _a2a_dispatch(request)


@app.get("/health")
async def health():
    return {"ok": True, "service": settings.service_name}


@app.get("/quote")
async def quote():
    """Free: what the paid endpoint costs and where it settles."""
    body = {
        "service": settings.service_name,
        "endpoint": "/v1/verdict",
        "price": settings.price_usdc,
        "asset": "USDC",
        "network": settings.network,
        "payTo": settings.pay_to,
        "protocol": "x402 v2 (exact scheme)",
        "endpoints": [
            {"endpoint": "/v1/verdict", "price": settings.price_usdc},
            {"endpoint": "/v1/pre-trade", "price": settings.pre_trade_price_usdc},
            {"endpoint": "/v1/batch-verdict", "price": settings.batch_verdict_price_usdc},
            {"endpoint": "/v1/second-opinion", "price": settings.second_opinion_price_usdc},
            {"endpoint": "/v1/verdict-watch", "price": settings.verdict_watch_price_usdc},
        ],
    }
    if settings.solana_enabled:
        body["rails"] = [
            {
                "network": settings.network,
                "payTo": settings.pay_to,
                "asset": "USDC",
            },
            {
                "network": settings.solana_network,
                "payTo": settings.solana_pay_to,
                "asset": settings.solana_usdc_mint,
            },
        ]
    return body


@app.get("/.well-known/x402")
async def well_known(request: Request):
    return JSONResponse(x402_manifest(settings, settings.canonical_base_url))


@app.get("/.well-known/402index-verify.txt", response_class=PlainTextResponse)
async def index402_verify():
    # 402index domain-ownership verification: serves the hash of the claim token.
    return "e0d8175112a4fbb56a314686135c8aa51ad36ca94e94f2813c228a4ab017770c"


@app.get("/.well-known/aipaygen-x402.txt", response_class=PlainTextResponse)
async def aipaygen_verify():
    # AIPayGen domain-ownership verification: serves the payTo wallet address.
    return settings.pay_to


@app.get("/.well-known/agent-card.json")
async def agent_card_document(request: Request):
    return JSONResponse(agent_card(settings, settings.canonical_base_url))


@app.get("/.well-known/stability-manifest.json")
async def stability_manifest_document():
    # The signed pinned-route stability manifest, served VERBATIM as
    # committed at app/data/stability-manifest.json (generated + signed
    # VM-side by the fleet's stability_manifest.py). Absent file -> 404,
    # never fabricated.
    path = os.path.join(os.path.dirname(__file__), "data", "stability-manifest.json")
    try:
        with open(path, "rb") as f:
            payload = f.read()
    except OSError:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(content=payload, media_type="application/json")

@app.get("/.well-known/verdict-row.json")
async def verdict_row_bundle_document():
    # The Fleet Discovery Bundle, served VERBATIM as committed at
    # app/data/verdict-row.json (generated + signed VM-side by the
    # fleet's discovery_bundle.py from route_registry.json). Absent
    # file -> 404, never fabricated.
    path = os.path.join(os.path.dirname(__file__), "data", "verdict-row.json")
    try:
        with open(path, "rb") as f:
            payload = f.read()
    except OSError:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(content=payload, media_type="application/json")


@app.get("/.well-known/a2a-agent-card.json")
async def a2a_agent_card_document():
    # The registry-generated A2A dialect card, served VERBATIM as
    # committed at app/data/a2a-agent-card.json (generated VM-side by
    # discovery_bundle.py). The existing /.well-known/agent-card.json
    # is untouched. Absent file -> 404, never fabricated.
    path = os.path.join(os.path.dirname(__file__), "data", "a2a-agent-card.json")
    try:
        with open(path, "rb") as f:
            payload = f.read()
    except OSError:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(content=payload, media_type="application/json")

@app.get("/.well-known/gradeability-report.json")
async def gradeability_report_document():
    # The Gradeability Self-Test Report, served VERBATIM as committed
    # at app/data/gradeability-report.json (generated + signed VM-side
    # by the fleet's gradeability_report.py from live discovery, fresh
    # unpaid probes, and the standing checker's state). Absent file ->
    # 404, never fabricated.
    path = os.path.join(os.path.dirname(__file__), "data", "gradeability-report.json")
    try:
        with open(path, "rb") as f:
            payload = f.read()
    except OSError:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(content=payload, media_type="application/json")



@app.get("/skill.md", response_class=PlainTextResponse)
async def skill(request: Request):
    return skill_md(settings, _public_base(request))


@app.get("/llms.txt", response_class=PlainTextResponse)
async def llms(request: Request):
    return llms_txt(settings, _public_base(request))


@app.get("/llms-full.txt", response_class=PlainTextResponse)
async def llms_full_document():
    # llms-full.txt, served VERBATIM as committed at
    # app/data/llms-full.txt (generated VM-side by the fleet's
    # llms_full.py from route_registry.json + this stall's served
    # discovery/OpenAPI). Absent file -> 404, never fabricated.
    path = os.path.join(os.path.dirname(__file__), "data", "llms-full.txt")
    try:
        with open(path, "rb") as f:
            payload = f.read()
    except OSError:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return PlainTextResponse(payload.decode("utf-8"))


@app.get("/samples")
async def samples_index_route():
    """Free: index of this stall's sample responses (one per priced
    route), each labelled recorded vs schema-example with its target
    and recorded_at. Static committed data — never live."""
    return JSONResponse(samples_svc.index())


@app.get("/sample/{slug}")
async def sample_route(slug: str):
    """Free: one sample response body, served verbatim from the
    committed sample file. Carries sample=true + live=false in-band."""
    body = samples_svc.get(slug)
    if body is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return JSONResponse(body)


async def _run_verdict(req: VerdictRequest):
    """The verdict pipeline — shared by the x402 route and the
    RapidAPI route so both return identical bytes."""
    address = req.address.strip()
    if not is_address(address):
        return JSONResponse({"error": "address must be a 0x contract address"}, status_code=422)
    if req.chain.lower() not in ("base", "ethereum", "solana"):
        return JSONResponse(
            {"error": "chain must be one of: base, ethereum, solana"}, status_code=422
        )
    try:
        result = await analyze(address, req.chain)
    except TokenNotFound as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception as e:  # noqa: BLE001 — never leak tracebacks to callers
        log.exception("verdict failed for %s", address)
        return JSONResponse(
            {"error": _scrub_upstreams(f"analysis failed: {e}")}, status_code=502
        )
    # Accuracy ledger: record every served verdict for the published
    # +7d/+30d scoring pipeline. Never raises (see app/ledger.py).
    from . import ledger as _ledger

    _ledger.record_verdict(result)
    return result


@app.post("/v1/verdict")
async def verdict(req: VerdictRequest):
    """Paid endpoint — unreachable until the x402 middleware verifies payment."""
    result = await _run_verdict(req)
    # Paid-delivery upgrades (next_check + evidence) attach here, in
    # the paid handler only — the fleet-internal and RapidAPI paths
    # share _run_verdict and never carry them.
    result = attach_upgrades(result, "/v1/verdict", req.model_dump(exclude={"evidence_bundle"}))
    if req.evidence_bundle:
        result = attach_evidence_bundle(
            result, stall=settings.service_name, route="/v1/verdict"
        )
    return result


class SecondOpinionRequest(VerdictRequest):
    """Same input shape as /v1/verdict: one token address + chain."""


@app.post("/v1/second-opinion")
async def second_opinion(req: SecondOpinionRequest):
    """Paid endpoint — the standard verdict plus a consensus block of
    independent in-house signals (app/second_opinion.py)."""
    address = req.address.strip()
    if not is_address(address):
        return JSONResponse({"error": "address must be a 0x contract address"}, status_code=422)
    if req.chain.lower() not in ("base", "ethereum", "solana"):
        return JSONResponse(
            {"error": "chain must be one of: base, ethereum, solana"}, status_code=422
        )
    try:
        result = await run_second_opinion(address, req.chain)
    except TokenNotFound as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception as e:  # noqa: BLE001 — never leak tracebacks to callers
        log.exception("second-opinion failed for %s", address)
        return JSONResponse(
            {"error": _scrub_upstreams(f"analysis failed: {e}")}, status_code=502
        )
    from . import ledger as _ledger

    _ledger.record_verdict(result)
    return attach_upgrades(result, "/v1/second-opinion", req.model_dump(exclude={"evidence_bundle"}))


class VerdictWatchRequest(VerdictRequest):
    """Same input shape as /v1/verdict: one token address + chain."""


@app.post("/v1/verdict-watch")
async def verdict_watch(req: VerdictWatchRequest):
    """Paid endpoint — baseline a token's verdict on the first call;
    later calls return the delta against the stored baseline
    (app/verdict_watch.py). The current verdict is recorded in the
    accuracy ledger like every served verdict."""
    address = req.address.strip()
    if not is_address(address):
        return JSONResponse({"error": "address must be a 0x contract address"}, status_code=422)
    if req.chain.lower() not in ("base", "ethereum", "solana"):
        return JSONResponse(
            {"error": "chain must be one of: base, ethereum, solana"}, status_code=422
        )
    try:
        result = await run_watch(_verdict_watch_store, address, req.chain)
    except TokenNotFound as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception as e:  # noqa: BLE001 — never leak tracebacks to callers
        log.exception("verdict-watch failed for %s", address)
        return JSONResponse(
            {"error": _scrub_upstreams(f"analysis failed: {e}")}, status_code=502
        )
    from . import ledger as _ledger

    _ledger.record_verdict(result["current"])
    return attach_upgrades(result, "/v1/verdict-watch", req.model_dump(exclude={"evidence_bundle"}))


@app.post("/v1/pre-trade")
async def pre_trade(req: PreTradeRequest):
    """Paid endpoint — combined PROCEED / CAUTION / ABORT. Legs degrade
    to 'unknown' individually; only a total leg failure is a 502 (and
    the x402 middleware does not settle payment on >= 400)."""
    token = req.token_address.strip()
    if not is_address(token):
        return JSONResponse({"error": "token_address must be a 0x contract address"}, status_code=422)
    if req.chain.lower() not in ("base", "ethereum", "solana"):
        return JSONResponse(
            {"error": "chain must be one of: base, ethereum, solana"}, status_code=422
        )
    wallet = req.wallet_address.strip() if req.wallet_address else None
    spender = req.spender.strip() if req.spender else None
    if wallet is not None and not is_address(wallet):
        return JSONResponse({"error": "wallet_address must be a 0x address"}, status_code=422)
    if spender is not None and not is_address(spender):
        return JSONResponse({"error": "spender must be a 0x contract address"}, status_code=422)
    if spender is not None and wallet is None:
        return JSONResponse(
            {"error": "spender requires wallet_address — allowances belong to a wallet"},
            status_code=422,
        )
    if wallet is not None and req.chain != "base":
        return JSONResponse(
            {"error": "wallet and allowance legs are Base-only; use chain 'base' when supplying wallet_address"},
            status_code=422,
        )
    try:
        result = await run_pre_trade(token, req.chain, wallet, spender, mode=req.mode)
        return attach_upgrades(result, "/v1/pre-trade", req.model_dump())
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except TokenNotFound as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except PreTradeUnavailable as e:
        log.warning("pre-trade unavailable for %s: %s", token, e)
        return JSONResponse(
            {"error": _scrub_upstreams(f"pre-trade unavailable: {e}")}, status_code=502
        )
    except Exception as e:  # noqa: BLE001 — never leak tracebacks to callers
        log.exception("pre-trade failed for %s", token)
        return JSONResponse(
            {"error": _scrub_upstreams(f"pre-trade failed: {e}")}, status_code=502
        )


@app.post("/v1/batch-verdict")
async def batch_verdict(req: BatchVerdictRequest):
    """Paid endpoint — flat-fee screen of 1-25 Base tokens. Per-token
    failures come back UNKNOWN with a reason; if more than half the
    batch cannot be fetched the call is a 502 and does not settle."""
    try:
        result = await run_batch([a.strip() for a in req.token_addresses], mode=req.mode)
        return attach_upgrades(result, "/v1/batch-verdict", req.model_dump())
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except BatchUnavailable as e:
        log.warning("batch unavailable: %s", e)
        return JSONResponse({"error": _scrub_upstreams(str(e))}, status_code=502)
    except Exception as e:  # noqa: BLE001 — never leak tracebacks to callers
        log.exception("batch verdict failed")
        return JSONResponse(
            {"error": _scrub_upstreams(f"batch failed: {e}")}, status_code=502
        )


@app.post("/v1/internal/verdict")
async def verdict_internal(req: VerdictRequest, request: Request):
    """Fleet-internal unpaid path for StallRow's /v1/orchestrate.
    Same secret discipline as the RapidAPI route: FLEET_INTERNAL_SECRET
    unset = 404 (the route does not exist), wrong secret = 403.
    Deliberately absent from the x402 routes dict and from every
    discovery surface — the secret never appears in any manifest."""
    secret = settings.fleet_internal_secret
    if not secret:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    presented = request.headers.get("x-fleet-internal-secret", "")
    if not hmac.compare_digest(presented, secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    log.info("fleet-internal verdict call (orchestrate)")
    return await _run_verdict(req)


@app.post("/v1/internal/verdict-watch")
async def verdict_watch_internal(req: VerdictWatchRequest, request: Request):
    """Fleet-internal unpaid path for StallRow's Watch Subscriptions
    (Next-20 Round 2 item 16): the subscription runner calls the
    paid route's own handler through this gate, so a subscription
    check IS a verdict-watch call — same engine, same baseline
    store, same delta shape. Same secret discipline as
    /v1/internal/verdict: FLEET_INTERNAL_SECRET unset = 404, wrong
    secret = 403. Deliberately absent from the x402 routes dict and
    from every discovery surface."""
    secret = settings.fleet_internal_secret
    if not secret:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    presented = request.headers.get("x-fleet-internal-secret", "")
    if not hmac.compare_digest(presented, secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    log.info("fleet-internal verdict-watch call (watch subscription)")
    return await verdict_watch(req)


# --- Nudge inbox ------------------------------------------------------------------
# The two-way leg of Fleet Check (app/nudge.py; spec:
# x402-loop-kits/nudge-inbox.md). POST /v1/nudge is FREE — inbound
# mail is not a product, and it is absent from the x402 `routes`
# dict and every priced surface, so the priced route count does
# not move. Every message is EIP-191-signed; unsigned or
# wrongly-signed mail is a clean 4xx, never a 5xx. The owner reads
# the inbox through the fleet-internal gate, same discipline as
# /v1/internal/verdict: secret unset = 404, wrong secret = 403.

class NudgeInboxReadRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=500)


# SSRF discipline for the one arbitrary-URL fetch this service
# makes (the opt-out verifier's discovery-doc read), modelled on
# route-verdict's checker guard: only http(s), the host must
# resolve exclusively to public addresses, every redirect hop is
# re-checked BEFORE it is fetched, and the body is read under a
# hard size cap.
_MAX_DISCOVERY_BYTES = 2 * 1024 * 1024
_MAX_DISCOVERY_REDIRECTS = 5
_DISCOVERY_TIMEOUT_S = 5.0


def _ssrf_check(url: str) -> None:
    """Reject non-http(s) URLs and any host resolving to a private,
    loopback, link-local, reserved, or multicast address."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"URL scheme must be http or https, got {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("URL has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValueError(f"host does not resolve: {host}") from e
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(f"URL host resolves to a non-public address ({ip})")


async def _fetch_discovery_doc(url: str) -> tuple[int, bytes]:
    """One SSRF-guarded GET with manual redirect following — every
    hop is re-checked before it is fetched, and the body is read
    under a hard size cap."""
    current = url
    async with httpx.AsyncClient(follow_redirects=False) as client:
        for hop in range(_MAX_DISCOVERY_REDIRECTS + 1):
            await asyncio.to_thread(_ssrf_check, current)
            async with client.stream(
                "GET", current, timeout=_DISCOVERY_TIMEOUT_S
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location or hop == _MAX_DISCOVERY_REDIRECTS:
                        return resp.status_code, b""
                    current = urljoin(current, location)
                    continue
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > _MAX_DISCOVERY_BYTES:
                        raise ValueError("discovery doc exceeds the size cap")
                    chunks.append(chunk)
                return resp.status_code, b"".join(chunks)
    return 0, b""  # pragma: no cover — the loop always returns


async def _stall_pay_to(stall: str) -> str | None:
    """The payTo a stall's own discovery doc publishes — the
    opt-out verifier's ground truth for who controls that stall.
    Fetched under the SSRF discipline above."""
    try:
        status, body = await _fetch_discovery_doc(
            f"{stall.rstrip('/')}/.well-known/x402"
        )
    except Exception:  # noqa: BLE001 — an unreadable doc proves nothing
        return None
    if status != 200 or not body:
        return None
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    pay_to = doc.get("payTo") if isinstance(doc, dict) else None
    return pay_to if isinstance(pay_to, str) else None


@app.post("/v1/nudge")
async def nudge_inbox(request: Request):
    """Receive one fleet-health nudge (or opt-out). The message is
    validated structurally, then its signature must recover to the
    claimed sender wallet, then — for nudges — the per-sender rate
    limit applies. Verified nudges are stored deduped; opt-outs
    must be signed by the payTo the named stall's own discovery
    doc publishes, and are recorded for the sender engine."""
    try:
        raw = await request.body()
        message = json.loads(raw) if raw else None
    except ValueError:
        return JSONResponse(
            {"error": "body must be a JSON object"}, status_code=400
        )
    try:
        nudge_svc.validate_message(message)
        nudge_svc.verify_sender(message)
    except nudge_svc.NudgeError as e:
        return JSONResponse({"error": str(e)}, status_code=e.http_status)
    if message["kind"] == nudge_svc.KIND_OPT_OUT:
        pay_to = await _stall_pay_to(message["stall"])
        if pay_to is None:
            return JSONResponse(
                {
                    "error": "could not read the stall's discovery "
                    "doc to verify payTo control"
                },
                status_code=422,
            )
        if pay_to.lower() != message["sender"].lower():
            return JSONResponse(
                {
                    "error": "opt-out must be signed by the stall's "
                    "published payTo wallet"
                },
                status_code=403,
            )
        _nudge_store.record_optout(message["stall"], message["sender"])
        return {
            "ok": True,
            "kind": message["kind"],
            "opted_out": message["stall"].rstrip("/"),
        }
    if not nudge_svc.RATE_LIMITER.allow(
        message["sender"], nudge_svc.rate_limit_per_hour()
    ):
        return JSONResponse(
            {"error": "rate limit: too many nudges from this sender"},
            status_code=429,
        )
    stored = _nudge_store.store_nudge(message, nudge_svc.dedupe_key(message))
    return {
        "ok": True,
        "kind": message["kind"],
        "stored": stored,
        "duplicate": not stored,
    }


@app.post("/v1/internal/nudges")
async def nudge_inbox_read(
    req: NudgeInboxReadRequest | None = None, request: Request = None
):
    """Owner read of the nudge inbox: stored nudges (newest first)
    plus the opt-out registry. Fleet-internal secret gate, mirroring
    /v1/internal/verdict exactly."""
    secret = settings.fleet_internal_secret
    if not secret:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    presented = request.headers.get("x-fleet-internal-secret", "")
    if not hmac.compare_digest(presented, secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    limit = req.limit if req is not None else 50
    return {
        "count": _nudge_store.nudge_count(),
        "nudges": _nudge_store.list_nudges(limit),
        "optouts": _nudge_store.list_optouts(),
    }


@app.post("/v1/verdict/rapidapi")
async def verdict_rapidapi(req: VerdictRequest, request: Request):
    """RapidAPI gateway route — RapidAPI has already authenticated and
    billed the consumer; the gateway proves itself with the per-API
    proxy secret (Studio → Definition → Security). NOT x402-gated:
    deliberately absent from the `routes` dict above."""
    secret = settings.rapidapi_proxy_secret
    if not secret:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    presented = request.headers.get("x-rapidapi-proxy-secret", "")
    if not hmac.compare_digest(presented, secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    log.info("rapidapi verdict call")
    return await _run_verdict(req)


# --- A2A payment-gated skill dispatch (Next-20 item 17) ---------------------
# message/send requests that name one of this stall's paid skills are
# bought through the a2a-x402 extension (app/a2a.py holds the wire
# conventions): unpaid -> input-required Task carrying the route's
# payment requirements (built by the SAME x402 resource server that
# serves the HTTP 402); paid -> verified + settled through that same
# resource server/facilitator, then dispatched INTERNALLY to the
# route's own handler; Fleet Pass -> debited via the StallRow ledger
# exactly as the HTTP middleware debits it, refunded on failure.
# Plain probe messages never reach here (parse returns None) and keep
# the free intro behaviour in handle_rpc.

from pydantic import ValidationError
from x402.schemas import PaymentPayload, ResourceInfo
from x402.schemas.config import ResourceConfig

A2A_SKILLS = {
    "verdict": {"route": "/v1/verdict", "price": settings.price_usdc,
                "model": VerdictRequest, "handler": verdict},
    "pre-trade": {"route": "/v1/pre-trade", "price": settings.pre_trade_price_usdc,
                  "model": PreTradeRequest, "handler": pre_trade},
    "batch-verdict": {"route": "/v1/batch-verdict", "price": settings.batch_verdict_price_usdc,
                      "model": BatchVerdictRequest, "handler": batch_verdict},
    "second-opinion": {"route": "/v1/second-opinion", "price": settings.second_opinion_price_usdc,
                       "model": SecondOpinionRequest, "handler": second_opinion},
    "verdict-watch": {"route": "/v1/verdict-watch", "price": settings.verdict_watch_price_usdc,
                      "model": VerdictWatchRequest, "handler": verdict_watch},
}


def _a2a_requirements(price: str):
    """PaymentRequirements for a route price, from the same accepts
    the HTTP RouteConfig carries (Base always; Solana when enabled)."""
    reqs = []
    for opt in _accepts_for(price):
        reqs.extend(resource_server.build_payment_requirements(
            ResourceConfig(scheme=opt.scheme, network=opt.network,
                           pay_to=opt.pay_to, price=opt.price)))
    return reqs


async def _a2a_run_handler(entry, req_obj):
    """Invoke the route handler internally; normalize to (body, status)."""
    result = await entry["handler"](req_obj)
    if isinstance(result, JSONResponse):
        try:
            body = json.loads(result.body.decode()) if result.body else {}
        except Exception:  # noqa: BLE001 — a non-JSON error body still fails the task
            body = {"error": "handler returned a non-JSON error body"}
        return body, result.status_code
    if isinstance(result, dict):
        return result, 200
    return {"error": "unexpected handler result"}, 502


def _a2a_reply(req_id, task):
    return {"jsonrpc": "2.0", "id": req_id, "result": task}


async def _a2a_payment_required(entry, parsed, v1, request, req_id, note=None):
    reqs = _a2a_requirements(entry["price"])
    pr = await resource_server.create_payment_required_response(
        requirements=reqs,
        resource=ResourceInfo(
            url=f"{_public_base(request)}{entry['route']}",
            description=f"A2A skill dispatch for {entry['route']}",
            mime_type="application/json",
        ),
    )
    task = a2a_svc.payment_required_task(
        skill=parsed["skill"],
        skill_params=parsed["params"],
        payment_required=pr.model_dump(mode="json", by_alias=True),
        v1=v1,
        note=note,
    )
    return _a2a_reply(req_id, task)



async def _a2a_record_delivery(entry, *, payer, tx, network, funding, ref, request):
    """Record one A2A delivery in the fleet delivery ledger (the
    HTTP middleware never sees this internal dispatch). Same hub
    store, same payload shape as an HTTP delivery of this route,
    plus channel="a2a". Fail-closed like the middleware: a record
    failure raises and the delivery fails loudly."""
    await delivery_ledger_svc.record_a2a_delivery(
        service=settings.service_name,
        route=entry["route"],
        amount_units=PRICE_UNITS[entry["route"]],
        payer=payer, tx=tx, network=network, funding=funding, ref=ref,
        request=request,
        facilitator=delivery_ledger_svc.facilitator_label(settings),
    )


async def _a2a_pass_dispatch(entry, parsed, req_obj, v1, req_id, request=None):
    """Fleet Pass funding: debit via the StallRow ledger (the same
    endpoint app/fleet_pass.py uses for HTTP calls), refund on any
    delivery failure — never a charge for our failure."""
    from . import fleet_pass as _fleet_pass

    pass_id = parsed["fleet_pass"]
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{_fleet_pass.LEDGER_URL}/v1/fleet-pass/debit",
                json={"pass_id": pass_id, "service": settings.service_name,
                      "route": entry["route"]},
            )
    except httpx.HTTPError:
        return _a2a_reply(req_id, a2a_svc.failed_task(
            "fleet pass ledger unreachable; pay per call instead", v1))
    if resp.status_code != 200:
        try:
            detail = resp.json().get("error", "fleet pass refused")
        except ValueError:
            detail = "fleet pass refused"
        return _a2a_reply(req_id, a2a_svc.failed_task(
            f"fleet pass refused: {detail}", v1))
    debit_id = resp.json()["debit_id"]
    try:
        result, status = await _a2a_run_handler(entry, req_obj)
    except Exception:  # noqa: BLE001 — refund, then fail the task
        await _fleet_pass.refund(debit_id)
        log.exception("a2a pass-funded dispatch failed for %s", entry["route"])
        return _a2a_reply(req_id, a2a_svc.failed_task("check failed", v1))
    if status >= 400:
        await _fleet_pass.refund(debit_id)
        return _a2a_reply(req_id, a2a_svc.failed_task(
            f"check failed ({status}): {result.get('error', 'error')}", v1))
    try:
        await _a2a_record_delivery(
            entry, payer=f"fleet-pass:{pass_id}", tx=None, network=None,
            funding="fleet_pass", ref=debit_id, request=request)
    except Exception:
        # Fail-closed recording, mirroring the HTTP pass path: a
        # delivery whose ledger record cannot be written must not
        # keep the debit either — refund, then fail loudly.
        await _fleet_pass.refund(debit_id)
        raise
    return _a2a_reply(req_id, a2a_svc.completed_task(
        skill=parsed["skill"], result=result, v1=v1,
        settlement={"funding": "fleet-pass", "debit_id": debit_id}))


async def _a2a_paid_dispatch(entry, parsed, req_obj, v1, request, req_id):
    """x402 funding: verify + settle through the stall's own resource
    server (the facilitator machinery behind the HTTP paywall). The
    check runs between verify and settle, mirroring the HTTP flow —
    a failed check never settles."""
    reqs = _a2a_requirements(entry["price"])
    try:
        payload_obj = PaymentPayload.model_validate(parsed["payment"])
    except ValidationError:
        return await _a2a_payment_required(
            entry, parsed, v1, request, req_id,
            note="payment payload was malformed; pay this fresh challenge instead")
    accepted = payload_obj.accepted
    match = None
    for r in reqs:
        if accepted is None:
            break
        if (accepted.scheme == r.scheme and accepted.network == r.network
                and str(accepted.amount) == str(r.amount)
                and (accepted.pay_to == r.pay_to
                     or (str(accepted.pay_to).startswith("0x")
                         and str(accepted.pay_to).lower() == str(r.pay_to).lower()))):
            match = r
            break
    if match is None:
        return await _a2a_payment_required(
            entry, parsed, v1, request, req_id,
            note="payment does not match this skill's accepts (scheme/network/amount/payTo); pay this challenge instead")
    vres = await resource_server.verify_payment(payload_obj, match)
    if not vres.verify.is_valid:
        return await _a2a_payment_required(
            entry, parsed, v1, request, req_id,
            note=f"payment failed verification ({vres.verify.invalid_reason or 'invalid'}); pay this challenge instead")
    result, status = await _a2a_run_handler(entry, req_obj)
    if status >= 400:
        return _a2a_reply(req_id, a2a_svc.failed_task(
            f"check failed ({status}): {result.get('error', 'error')} — payment NOT settled", v1))
    sres = await resource_server.settle_payment(payload_obj, match)
    if not sres.success:
        return _a2a_reply(req_id, a2a_svc.failed_task(
            f"settlement failed ({sres.error_reason or 'unknown'}) after a successful check; re-send to retry", v1))
    settlement = {"transaction": sres.transaction, "network": match.network,
                  "payer": sres.payer, "amount": str(match.amount)}
    # Record BEFORE the delivery is released, exactly like the HTTP
    # middleware records before releasing its response; a record
    # failure raises and fails the delivery loudly — never a
    # settled-but-unrecorded A2A sale.
    await _a2a_record_delivery(
        entry, payer=sres.payer or "", tx=sres.transaction,
        network=str(match.network), funding="per_call", ref=None,
        request=request)
    return _a2a_reply(req_id, a2a_svc.completed_task(
        skill=parsed["skill"], result=result, v1=v1, settlement=settlement))


async def _a2a_skill_dispatch(payload: dict, request: Request):
    """Handle a message/send that requests a paid skill, or return
    None (no skill intent — the caller falls back to the free probe
    response in handle_rpc)."""
    params = payload.get("params") or {}
    method = payload.get("method") or ""
    v1 = method[:1].isupper() or (request.headers.get("a2a-version") or "").startswith("1.")
    parsed = a2a_svc.parse_skill_request(params)
    if parsed is None:
        return None
    req_id = payload.get("id")
    skill_key = parsed["skill"].lower().lstrip("/").removeprefix("v1/")
    entry = A2A_SKILLS.get(skill_key)
    if entry is None:
        return _a2a_reply(req_id, a2a_svc.failed_task(
            f"unknown skill '{parsed['skill']}'; available: {', '.join(sorted(A2A_SKILLS))}", v1))
    if not parsed["fleet_pass"]:
        header_pass = (request.headers.get("x-fleet-pass") or "").strip()
        if header_pass:
            parsed["fleet_pass"] = header_pass
    try:
        req_obj = entry["model"](**parsed["params"])
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {}
        field = ".".join(str(p) for p in first.get("loc", ())) or "params"
        return _a2a_reply(req_id, a2a_svc.failed_task(
            f"invalid parameters for skill '{skill_key}': '{field}': {first.get('msg', 'invalid value')}", v1))
    if parsed["fleet_pass"]:
        return await _a2a_pass_dispatch(entry, parsed, req_obj, v1, req_id, request)
    if parsed["payment"]:
        return await _a2a_paid_dispatch(entry, parsed, req_obj, v1, request, req_id)
    return await _a2a_payment_required(entry, parsed, v1, request, req_id)


# --- sandbox twins (Next-20 #19) -------------------------------------------
# Free rehearsal twins of every priced route, registered after all
# priced routes exist (twins bind to their request models). Twin
# paths are absent from PRICE_UNITS: no paywall, no pack/pass
# debit, no loop block, no payer-memory record.
from . import sandbox_twins as sandbox_twins_svc
sandbox_twins_svc.register_sandbox_twins(
    app,
    service="token-verdict",
    priced_paths=PRICE_UNITS,
    manifest_samples=samples_svc._manifest()["samples"],
    sample_get=samples_svc.get,
)

def main() -> None:
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.port, reload=False)



# --- x402 browser-agent CORS (fleet upgrade 2026-12-05, item 8) -------------
# Browser-based agents can only pay a route if the 402 challenge is
# readable cross-origin and the payment retry is preflightable: the 402
# must expose PAYMENT-REQUIRED and preflight must allow PAYMENT-SIGNATURE
# (x402 v2) / X-PAYMENT (v1). Before this block, paid routes carried no
# CORS headers at all and OPTIONS returned 405. Payment remains the only
# auth; CORS here grants no data access. Registered last = outermost.
_X402_CORS_ALLOW_HEADERS = "Content-Type, PAYMENT-SIGNATURE, PAYMENT-REQUIRED, X-PAYMENT, Authorization"
_X402_CORS_EXPOSE_HEADERS = "PAYMENT-REQUIRED, PAYMENT-RESPONSE, X-PAYMENT-RESPONSE"


@app.middleware("http")
async def _x402_browser_cors(request: Request, call_next):
    # Match on the /v1/... tail: the PC host runs uvicorn with
    # --root-path /<stall>, and requests arrive prefixed
    # (/token-verdict/v1/...), which must still get CORS headers.
    _p = request.url.path
    if not (_p.startswith("/v1/") or "/v1/" in _p):
        return await call_next(request)
    if request.method == "OPTIONS":
        return JSONResponse(
            {},
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": _X402_CORS_ALLOW_HEADERS,
                "Access-Control-Expose-Headers": _X402_CORS_EXPOSE_HEADERS,
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            },
        )
    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Expose-Headers"] = _X402_CORS_EXPOSE_HEADERS
    response.headers["Vary"] = "Origin"
    return response

if __name__ == "__main__":
    main()
