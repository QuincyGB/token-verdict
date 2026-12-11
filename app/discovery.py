"""Agent-discovery surfaces: x402 manifest, skill.md, llms.txt.

Indexers (x402scan, Bazaar, agentic.market) read these alongside the
live 402 responses, so they must stay consistent with main.py pricing.
"""

from __future__ import annotations

import copy
import json

from .config import Settings
from .nudge import nudge_extension
from .response_upgrades import canonical_input_hash


# x402 v2 "exact"-scheme asset for USDC on Base mainnet (6 decimals) — the
# real ERC-20 contract address, matching the asset the x402 SDK puts in the
# live 402 payment-required challenge (0x833589…2913). The manifest must
# mirror the challenge exactly or directory validators reject the mismatch.
# Verified 2026-12-10: pinned x402 2.25.0 FastAPI middleware returns
# handler responses >=400 without settling (and cancels on handler
# exception); Fleet-Pass debits refund on >=400/exception in main.py.
# Narrow claim only -- post-settlement ledger/transport failures differ.
HANDLER_ERRORS_UNSETTLED = " Handler errors unsettled."

USDC_ASSET = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

# x402scan ownership proof: an EIP-191 personal_sign of this service's bare
# origin URL ("https://token-verdict-production.up.railway.app") by the payTo
# wallet, signed by the owner on 2026-10-24. Published in the manifest below
# and in the OpenAPI x-discovery / x-agentcash-provenance root keys (see
# main.py) so x402scan can verify control of the payment address. This is
# publish-and-verify: the proofs must stay published permanently — removing
# them un-verifies the x402scan listing. DO NOT REMOVE.
OWNERSHIP_PROOFS = [
    "0xabf6bc4b30ac8f7c9ada7b8797400e0eb2153b5b2c460c0cfb8086373f31df12498d67e2b7bef67064387abad05b0d6f0180591db4a19f8b64b48d6f74de8f2d1c",
    # ops payTo, EIP-191 bare origin https://token-verdict-production.up.railway.app (2026-12-10, appended)
    "0xd6a646f304c24192d1fa8b1ea97ad77c73ea73c0ca1face7e32de149c6aa4b9472bb7b2c9e2ea41519b0595ed3b3f63ede08410c57034d9e59b45efef807dda51c",
    # ops payTo, EIP-191 bare origin https://token-verdict.verdictrow.com (2026-12-10, appended)
    "0x9d40b6fee48da5725fbf48c4379b0c74acad0efbc97e54eddb39d163c1583a9e3ea4f5a7c611c9d05cbefbdfbe1b61977bb970bb5a543ed5318486f2659dacae1c",
]


def _price_to_units(price_usdc: str) -> str:
    """'$0.02' -> '20000' (USDC smallest units, 6 decimals)."""
    return str(int(round(float(price_usdc.replace("$", "").strip()) * 1_000_000)))


# --- Bazaar discovery schemas -------------------------------------------------
# Full typed JSON Schemas for the /v1/verdict request and response. The
# response schema types EVERY field the engine returns — catalog quality
# ranking weighs complete schemas, and a hollow {"type", "example"} output
# is the norm this service deliberately does not follow. A test validates
# the real engine output against VERDICT_OUTPUT_SCHEMA so the two can
# never drift apart.

VERDICT_INPUT_SCHEMA = {
    "type": "object",
    "required": ["address"],
    "properties": {
        "address": {
            "type": "string",
            "description": "Token contract address (0x...)",
        },
        "chain": {
            "type": "string",
            "enum": ["base", "ethereum", "solana"],
            "default": "base",
            "description": "Chain label: base | ethereum | solana",
        },
    },
}

VERDICT_OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["token", "verdict", "score", "signals", "take", "market"],
    "properties": {
        "token": {
            "type": "object",
            "required": ["address", "symbol", "name", "chain"],
            "properties": {
                "address": {"type": "string"},
                "symbol": {"type": "string"},
                "name": {"type": "string"},
                "chain": {"type": "string"},
            },
        },
        "verdict": {"type": "string", "enum": ["SOLID", "CAUTION", "DANGER"]},
        "score": {
            "type": "number",
            "minimum": 0,
            "maximum": 100,
            "description": "Risk score: 0 (safest) to 100 (riskiest)",
        },
        "signals": {
            "type": "array",
            "minItems": 6,
            "maxItems": 6,
            "items": {
                "type": "object",
                "required": ["name", "score", "weight", "detail"],
                "properties": {
                    "name": {"type": "string"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "weight": {"type": "number"},
                    "detail": {"type": "string"},
                },
            },
        },
        "take": {"type": "string", "description": "Written analyst summary"},
        "market": {
            "type": "object",
            "required": [
                "price_usd",
                "liquidity_usd",
                "volume_24h_usd",
                "price_change_24h_pct",
                "txns_24h",
                "dex",
                "pair_url",
            ],
            "properties": {
                "price_usd": {"type": ["string", "null"]},
                "liquidity_usd": {"type": ["number", "null"]},
                "volume_24h_usd": {"type": ["number", "null"]},
                "price_change_24h_pct": {"type": ["number", "null"]},
                "txns_24h": {
                    "type": "object",
                    "properties": {
                        "buys": {"type": "integer"},
                        "sells": {"type": "integer"},
                    },
                },
                "dex": {"type": ["string", "null"]},
                "pair_url": {"type": ["string", "null"]},
            },
        },
    },
}

# Full example response, produced by the real scoring engine
# (compute_signals -> score_signals -> dead-market guard -> write_take)
# run on the dead-market fixture pair used in tests/test_verdict.py
# (BASE / Base King: $259,106 liquidity, ~$0 volume, 3 txns in 24h) — the
# same dormant-market case as the first captured verdict. It is an
# engine-computed example, regenerated if the response shape changes;
# tests validate it against VERDICT_OUTPUT_SCHEMA.
VERDICT_OUTPUT_EXAMPLE = {
    "token": {
        "address": "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b",
        "symbol": "BASE",
        "name": "Base King",
        "chain": "base",
    },
    "verdict": "CAUTION",
    "score": 35.0,
    "signals": [
        {
            "name": "Liquidity depth",
            "score": 5,
            "weight": 3,
            "detail": "Deep liquidity ($259,106) — absorbs real selling.",
        },
        {
            "name": "Volume churn",
            "score": 60,
            "weight": 2,
            "detail": "24h volume is $0 — effectively no market.",
        },
        {
            "name": "Sell pressure",
            "score": 60,
            "weight": 2,
            "detail": "67% sells vs 33% buys — clear distribution.",
        },
        {
            "name": "Price action",
            "score": 10,
            "weight": 2,
            "detail": "24h price action (+0.6%) is unremarkable.",
        },
        {
            "name": "Trader breadth",
            "score": 70,
            "weight": 1,
            "detail": "3 transactions in 24h — a handful of wallets is the market.",
        },
        {
            "name": "Pair age",
            "score": 5,
            "weight": 1,
            "detail": "Pair has meaningful history.",
        },
    ],
    # The take below is the real capture's take with its prose trimmed
    # (same facts, same numbers — the chart URL already lives in
    # market.pair_url). Reason: Settled's listing parser drops output
    # samples above ~1.5 KB and then grades scout purchases
    # nothing_to_compare ("the listing has no sample response to
    # compare against") — at 1,721 bytes this example was dropped
    # while every fleet sample <=1,453 bytes was kept (evidence:
    # Settled receipts + its /discovery/resources copies, 2026-10-25).
    # test_bazaar_discovery pins the serialized size so the sample
    # cannot silently grow back over the line.
    "take": (
        "BASE (Base King) trades at $0.0003238 on uniswap; $259.1k "
        "liquidity. Trading has stopped — $0 volume across 3 transactions "
        "in 24h — a dormant book, not a live market. "
        "Verdict: CAUTION — small size at most. Not checked: honeypot "
        "simulation and holder concentration — market structure only."
    ),
    "market": {
        "price_usd": "0.0003238",
        "liquidity_usd": 259106,
        "volume_24h_usd": 0.01,
        "price_change_24h_pct": 0.55,
        "txns_24h": {"buys": 1, "sells": 2},
        "dex": "uniswap",
        "pair_url": "https://dexscreener.com/base/0x2821d96b5fc81aec3763340b375a846a89a3ec1b",
    },
}

VERDICT_INPUT_EXAMPLE = {
    "address": "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b",
    "chain": "base",
}


# a2a-x402 v0.1 extension declaration (spec §2/§3: canonical URI,
# description, required) — declared in capabilities.extensions of the
# app-served agent card, mirroring route-verdict's card exactly
# (Next-20 item 16: the generated a2a-agent-card.json already carried
# it fleet-wide; the app-served agent-card.json did not).
A2A_X402_EXTENSION = {
    "uri": "https://github.com/google-a2a/a2a-x402/v0.1",
    "description": "Supports payments using the x402 protocol for on-chain settlement.",
    "required": True,
}


def fleet_pass_extension(price_units: int, price_display: str, *, compact: bool = False) -> dict:
    """Fleet Pass value line for the 402 challenge (Next-20 item 13).

    Fleet Pass is a prepaid USDC balance sold by StallRow
    (POST /v1/fleet-pass $5 / /v1/fleet-pass-20 $20, 90-day expiry)
    that spends at list price on every per-call route across all
    five fleet stalls, debited per call from the pass balance when
    the buyer presents the pass id in the x-fleet-pass header. The
    line lives in its own challenge extension (the x402 v2
    extensions map is the protocol's extensibility point) rather
    than in resource.description, which CDP caps at 500 chars.

    `compact` is for /v1/pre-trade only: its challenge header is the
    fleet's closest to the Railway edge limit (the 2026-11-22
    outage), so it carries a shortened line and a minimal info map —
    same terms, same math, fewer bytes.
    """
    calls_5 = 5_000_000 // price_units if price_units else 0
    calls_20 = 20_000_000 // price_units if price_units else 0
    if compact:
        # Description only, tightly worded: every raw char costs
        # 4/3 chars in the base64 header, and pre-trade's header
        # budget (15,000 test-env) has only a few hundred to spare.
        line = (
            "Fleet Pass: $5 prepaid at StallRow (POST /v1/fleet-pass, "
            f"90-day expiry) covers {calls_5} calls at this "
            f"{price_display} price on all five fleet stalls ($20 "
            f"pass: {calls_20} calls) \u2014 present the pass id in "
            "the x-fleet-pass header instead of paying per call."
        )
        return {"info": {"description": line}}
    line = (
        "Fleet Pass: this call is free with a Fleet Pass \u2014 $5 of "
        "prepaid credit (StallRow POST /v1/fleet-pass, 90-day expiry) "
        "spends at list price on every per-call route across all five "
        f"fleet stalls; at this route's {price_display} list price a "
        f"$5 pass covers {calls_5} calls and a $20 pass covers "
        f"{calls_20}. Present the pass id in the x-fleet-pass header "
        "instead of paying per call."
    )
    return {
        "info": {
            "description": line,
            "product": "Fleet Pass",
            "buy": "POST https://stall-row-production.up.railway.app/v1/fleet-pass",
            "pass_price_usd": "5.00",
            "pass_credit_usd": "5.00",
            "working_pass_price_usd": "20.00",
            "expiry_days": 90,
            "debit": "list price per call, from pass balance",
            "header": "x-fleet-pass",
        }
    }


def bazaar_extension() -> dict:
    """The x402 Bazaar discovery extension for POST /v1/verdict, in the
    canonical v2 shape: `info` carries the values (example input AND a
    full example output with its typed schema); `schema` is the JSON
    Schema OF THE INFO OBJECT (properties input/output), which is what
    facilitator-side validators check the info against. Mirrors the
    output of the SDK's declare_discovery_extension for a body route,
    with info.input.method present at rest."""
    return {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": VERDICT_INPUT_EXAMPLE,
            },
            "output": {
                "type": "json",
                "example": VERDICT_OUTPUT_EXAMPLE,
                "schema": VERDICT_OUTPUT_SCHEMA,
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                        "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                        "body": VERDICT_INPUT_SCHEMA,
                    },
                    "required": ["type", "method", "bodyType", "body"],
                    "additionalProperties": False,
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": VERDICT_OUTPUT_SCHEMA,
                        "schema": {"type": "object"},
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }


def _extension(input_example: dict, input_schema: dict,
               output_example: dict, output_schema: dict,
               *, slim_spec_output_example: bool = False) -> dict:
    """The canonical v2 Bazaar extension shape (see bazaar_extension).

    `slim_spec_output_example` (pre-trade only, Next-20 round 2 item
    11): the canonical shape embeds the output schema TWICE — once as
    the consumer-facing `info.output.schema` and once inside the
    meta-schema as the schema of `info.output.example`. Pre-trade's
    output schema is the fleet's largest, and that second copy cost
    ~3.9 KB raw (~5.2 KB of base64 header), pushing the live
    PAYMENT-REQUIRED header to 15,544 chars against the Railway
    edge's ~16 KB limit (measured 2026-12-06). With the flag, the
    meta-schema constrains the example only to `{"type": "object"}`;
    the full output schema stays in `info.output.schema`, the shipped
    example is still validated against it by the test suite, and the
    slimmed extension still passes the x402 SDK's own
    validate_discovery_extension / _spec validators. Payment
    semantics (accepts, resource, other extensions) are untouched.
    """
    return {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": input_example,
            },
            "output": {
                "type": "json",
                "example": output_example,
                "schema": output_schema,
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                        "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                        "body": input_schema,
                    },
                    "required": ["type", "method", "bodyType", "body"],
                    "additionalProperties": False,
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": (
                            {"type": "object"}
                            if slim_spec_output_example
                            else output_schema
                        ),
                        "schema": {"type": "object"},
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }


# --- /v1/pre-trade schemas ------------------------------------------------------

_SIGNAL_SCHEMA = {
    "type": "object",
    "required": ["name", "score", "weight", "detail"],
    "properties": {
        "name": {"type": "string"},
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "weight": {"type": "number"},
        "detail": {"type": "string"},
    },
}

PRE_TRADE_INPUT_SCHEMA = {
    "type": "object",
    "required": ["token_address"],
    "properties": {
        "token_address": {
            "type": "string",
            "description": "Token contract address (0x...) the trade would buy or receive",
        },
        "chain": {
            "type": "string",
            "enum": ["base", "ethereum", "solana"],
            "default": "base",
            "description": "Chain of the token leg. Wallet/allowance legs are Base-only: supplying wallet_address requires chain base.",
        },
        "wallet_address": {
            "type": ["string", "null"],
            "description": "Optional counterparty / own wallet (Base 0x...) to check for sanctions, age, activity and poisoning signals",
        },
        "spender": {
            "type": ["string", "null"],
            "description": "Optional spender contract (Base 0x...); with wallet_address, adds the allowance leg for that spender",
        },
        "mode": {
            "type": "string",
            "enum": ["full", "compact"],
            "description": "Optional response mode, default 'full'. 'full' returns every leg in full (signals, market data, sanctions and poisoning detail). 'compact' returns the decision, the worst leg, and one summary per leg (verdict, score, headline reason) — the same computation, a smaller response.",
        },
    },
}

_TOKEN_LEG_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string", "enum": ["ok", "unknown"]},
        "token": {
            "type": ["object", "null"],
            "properties": {
                "address": {"type": "string"},
                "symbol": {"type": "string"},
                "name": {"type": "string"},
                "chain": {"type": "string"},
            },
        },
        "verdict": {"type": ["string", "null"], "enum": ["SOLID", "CAUTION", "DANGER", None]},
        "risk_score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "signals": {"type": "array", "items": _SIGNAL_SCHEMA},
        "take": {"type": ["string", "null"]},
        "detail": {"type": "string"},
    },
}

_WALLET_LEG_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string", "enum": ["ok", "unknown"]},
        "address": {"type": "string"},
        "verdict": {"type": ["string", "null"], "enum": ["SAFE", "CAUTION", "AVOID", None]},
        "risk_score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "sanctions": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["matched", "no_match", "unknown"]},
                "matched": {"type": ["boolean", "null"]},
                "snapshot_date": {"type": ["string", "null"]},
            },
        },
        "wallet_age_days": {"type": ["integer", "null"]},
        "first_activity": {"type": "string"},
        "outgoing_tx_count_nonce": {"type": ["integer", "null"]},
        "poisoning": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["signals_found", "none_found", "unknown"]},
                "signals": {"type": "array"},
            },
        },
        "reasons": {"type": "array"},
        "not_checked": {"type": "string"},
    },
}

_ALLOWANCE_LEG_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string", "enum": ["ok", "unknown"]},
        "owner": {"type": "string"},
        "spender": {"type": ["string", "null"]},
        "tokens_held_checked": {"type": ["integer", "string"]},
        "spenders_checked": {"type": "integer"},
        "allowance_checks_performed": {"type": "integer"},
        "active_approvals": {"type": ["array", "string"]},
        "unlimited_approvals": {"type": ["integer", "string"]},
        "max_risk": {"type": "string", "enum": ["high", "medium", "none", "unknown"]},
        "summary": {"type": "string"},
        "not_checked": {"type": "string"},
    },
}

# The compact leg summary (mode="compact"): one entry per leg that ran,
# in token / wallet / allowance order. `verdict` and `score` are the
# leg's own (the allowance leg has neither — its headline carries its
# summary); `headline` is the leg's headline reason, taken from the leg
# itself (worst signal, sanctions hit / biggest deduction, or the
# stated reason a leg could not be evaluated).
_LEG_SUMMARY_SCHEMA = {
    "type": "object",
    "required": ["leg", "status", "headline"],
    "properties": {
        "leg": {"type": "string", "enum": ["token", "wallet", "allowance"]},
        "status": {"type": "string", "enum": ["ok", "unknown"]},
        "verdict": {"type": ["string", "null"]},
        "score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "headline": {"type": "string"},
    },
}

PRE_TRADE_OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["verdict", "score", "legs", "degraded", "not_checked"],
    "properties": {
        "verdict": {"type": "string", "enum": ["PROCEED", "CAUTION", "ABORT"]},
        "score": {
            "type": "number",
            "minimum": 0,
            "maximum": 100,
            "description": "Combined risk = the worst delivered leg's risk score",
        },
        "token": {"type": "object"},
        "wallet": {"type": ["string", "null"]},
        "spender": {"type": ["string", "null"]},
        "legs": {
            "anyOf": [
                {
                    "type": "object",
                    "required": ["token"],
                    "properties": {
                        "token": _TOKEN_LEG_SCHEMA,
                        "wallet": _WALLET_LEG_SCHEMA,
                        "allowance": _ALLOWANCE_LEG_SCHEMA,
                    },
                },
                {"type": "array", "items": _LEG_SUMMARY_SCHEMA},
            ],
            "description": "Full mode: an object keyed by leg name with each leg in full. Compact mode: an array of per-leg summaries (see worst_leg).",
        },
        "worst_leg": {
            "type": ["string", "null"],
            "enum": ["token", "wallet", None],
            "description": "Compact mode only: the leg that drove the combined outcome (a hard-abort source, else the highest-risk scored leg)",
        },
        "abort_reasons": {"type": "array", "items": {"type": "string"}},
        "degraded": {
            "type": "boolean",
            "description": "True when at least one leg could not be evaluated (verdict then caps at CAUTION)",
        },
        "not_checked": {"type": "string"},
        "mode": {"type": "string", "enum": ["full", "compact"],
                 "description": "The response mode that produced this result (echo of the request's mode, 'full' when omitted). The legs shape follows it."},
    },
}

PRE_TRADE_INPUT_EXAMPLE = {
    "token_address": "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b",
    "chain": "base",
    "wallet_address": "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5",
    "spender": None,
}

# Representative example in the exact response shape (token leg values
# mirror the /v1/verdict example fixture; wallet leg mirrors the shape
# pinned by tests/test_wallet_legs.py). Tests validate it against
# PRE_TRADE_OUTPUT_SCHEMA.
PRE_TRADE_OUTPUT_EXAMPLE = {
    "verdict": "CAUTION",
    "score": 35.0,
    "token": VERDICT_OUTPUT_EXAMPLE["token"],
    "wallet": "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5",
    "spender": None,
    "legs": {
        "token": {
            "status": "ok",
            "token": VERDICT_OUTPUT_EXAMPLE["token"],
            "verdict": "CAUTION",
            "risk_score": 35.0,
            "signals": VERDICT_OUTPUT_EXAMPLE["signals"],
            "take": VERDICT_OUTPUT_EXAMPLE["take"],
            "market": VERDICT_OUTPUT_EXAMPLE["market"],
        },
        "wallet": {
            "status": "ok",
            "address": "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5",
            "verdict": "SAFE",
            "risk_score": 0,
            "sanctions": {
                "status": "no_match",
                "matched": False,
                "detail": "Address does not appear in the bundled OFAC SDN digital-currency snapshot.",
                "snapshot_date": "2026-10-21",
                "snapshot_source": "https://www.treasury.gov/ofac/downloads/sdn.csv",
                "snapshot_entries": 91,
            },
            "wallet_age_days": 357,
            "first_activity": "2025-11-02T14:03:11+00:00",
            "outgoing_tx_count_nonce": 137,
            "poisoning": {
                "status": "none_found",
                "signals": [],
                "detail": "No zero-value lookalike transfers in the recent history sampled.",
            },
            "reasons": [],
            "not_checked": "Not checked: the person or entity behind the address.",
        },
    },
    "abort_reasons": [],
    "degraded": False,
    "not_checked": "Not checked: contract honeypot simulation and holder concentration.",
    "mode": "full",
}

# The listing's example pair is a COMPACT request/response: Settled's
# extractor silently drops published output samples over ~1.5 KB
# serialized (measured 2026-10-25: 1,453 B kept, 1,721 B dropped), and
# an honest full-mode sample cannot fit — the token leg alone re-embeds
# the full verdict fixture. The compact response is a real, complete
# product (the decision, the worst leg, one summary per leg), so its
# real output is what the listing publishes; full mode stays the
# default for direct buyers. Tests pin this example byte-equal to a
# fresh compact run on the fixture legs, and under the size limit.
PRE_TRADE_COMPACT_INPUT_EXAMPLE = {**PRE_TRADE_INPUT_EXAMPLE, "mode": "compact"}

PRE_TRADE_COMPACT_OUTPUT_EXAMPLE = {
    "mode": "compact",
    "verdict": "CAUTION",
    "score": 35.0,
    "token": VERDICT_OUTPUT_EXAMPLE["token"],
    "wallet": "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5",
    "spender": None,
    "worst_leg": "token",
    "legs": [
        {
            "leg": "token",
            "status": "ok",
            "verdict": "CAUTION",
            "score": 35.0,
            "headline": "3 transactions in 24h — a handful of wallets is the market.",
        },
        {
            "leg": "wallet",
            "status": "ok",
            "verdict": "SAFE",
            "score": 0,
            "headline": "No risk deductions — sanctions no_match, poisoning none_found.",
        },
    ],
    "abort_reasons": [],
    "degraded": False,
    "not_checked": (
        "Not checked: contract honeypot simulation and holder concentration "
        "(need a paid indexer), the person or entity behind the wallet, and "
        "approvals beyond the allowance leg. Leg-level limits are itemised "
        "in full mode's per-leg not_checked fields."
    ),
}


def bazaar_pre_trade_extension() -> dict:
    return _extension(
        PRE_TRADE_COMPACT_INPUT_EXAMPLE,
        PRE_TRADE_INPUT_SCHEMA,
        PRE_TRADE_COMPACT_OUTPUT_EXAMPLE,
        PRE_TRADE_OUTPUT_SCHEMA,
        # Header-size slimming (see _extension): pre-trade's challenge
        # is the fleet's closest to the Railway edge limit.
        slim_spec_output_example=True,
    )


# --- /v1/batch-verdict schemas ----------------------------------------------------

_BATCH_ENTRY_SCHEMA = {
    "type": "object",
    "required": ["address", "status", "verdict"],
    "properties": {
        "address": {"type": "string"},
        "status": {"type": "string", "enum": ["ok", "unknown"]},
        "symbol": {
            "type": ["string", "null"],
            "description": "Compact mode only: the token's symbol (null when the token is UNKNOWN)",
        },
        "verdict": {"type": "string", "enum": ["SOLID", "CAUTION", "DANGER", "UNKNOWN"]},
        "score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "token": {"type": ["object", "null"]},
        "signals": {"type": "array", "items": _SIGNAL_SCHEMA},
        "take": {"type": ["string", "null"]},
        "reason": {
            "type": ["string", "null"],
            "description": "Why the token is UNKNOWN (set only when status is unknown)",
        },
    },
}

BATCH_INPUT_SCHEMA = {
    "type": "object",
    "required": ["token_addresses"],
    "properties": {
        "token_addresses": {
            "type": "array",
            "minItems": 1,
            "maxItems": 25,
            "items": {"type": "string"},
            "description": "1-25 Base token contract addresses (0x...). Duplicates are screened once.",
        },
        "mode": {
            "type": "string",
            "enum": ["full", "compact"],
            "description": "Optional response mode, default 'full'. 'full' returns every per-token verdict in full (signals, take, market data). 'compact' returns per-token address, symbol, verdict and score (plus the reason for UNKNOWN entries) and the summary counts — the same screen, a smaller response.",
        },
    },
}

BATCH_OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["chain", "requested_count", "unique_count", "evaluated_count",
                 "unknown_count", "summary", "results"],
    "properties": {
        "chain": {"type": "string", "const": "base"},
        "requested_count": {"type": "integer", "minimum": 1, "maximum": 25},
        "unique_count": {"type": "integer"},
        "evaluated_count": {"type": "integer"},
        "unknown_count": {"type": "integer"},
        "summary": {
            "type": "object",
            "required": ["SOLID", "CAUTION", "DANGER", "UNKNOWN"],
            "properties": {
                "SOLID": {"type": "integer"},
                "CAUTION": {"type": "integer"},
                "DANGER": {"type": "integer"},
                "UNKNOWN": {"type": "integer"},
            },
        },
        "results": {
            "type": "array",
            "items": _BATCH_ENTRY_SCHEMA,
            "description": "Evaluated tokens riskiest first; UNKNOWN entries last",
        },
        "not_checked": {"type": "string"},
        "mode": {"type": "string", "enum": ["full", "compact"],
                 "description": "The response mode that produced this result (echo of the request's mode, 'full' when omitted). Compact entries carry address/status/symbol/verdict/score/reason only."},
    },
}

BATCH_INPUT_EXAMPLE = {
    "token_addresses": [
        "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b",
        "0x000000000000000000000000000000000000dEaD",
    ]
}

# Representative example in the exact response shape: the first entry is
# the /v1/verdict example fixture verbatim; the second shows the honest
# UNKNOWN shape for a token with no fetchable market. Tests validate it
# against BATCH_OUTPUT_SCHEMA.
BATCH_OUTPUT_EXAMPLE = {
    "chain": "base",
    "requested_count": 2,
    "unique_count": 2,
    "evaluated_count": 1,
    "unknown_count": 1,
    "summary": {"SOLID": 0, "CAUTION": 1, "DANGER": 0, "UNKNOWN": 1},
    "results": [
        {
            "address": "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b",
            "status": "ok",
            "verdict": "CAUTION",
            "score": 35.0,
            "token": VERDICT_OUTPUT_EXAMPLE["token"],
            "signals": VERDICT_OUTPUT_EXAMPLE["signals"],
            "take": VERDICT_OUTPUT_EXAMPLE["take"],
            "market": VERDICT_OUTPUT_EXAMPLE["market"],
            "reason": None,
        },
        {
            "address": "0x000000000000000000000000000000000000dEaD",
            "status": "unknown",
            "verdict": "UNKNOWN",
            "score": None,
            "token": None,
            "signals": [],
            "take": None,
            "market": None,
            "reason": "No DEXScreener pair found for this token on base.",
        },
    ],
    "not_checked": "Per-token limits apply: market structure only.",
    "mode": "full",
}

# The listing's example pair is a COMPACT request/response, for the
# same Settled sample-size reason as /v1/pre-trade (see the note
# there): a full-mode entry alone is a complete per-token verdict and
# cannot fit the ~1.5 KB published-sample limit honestly. The compact
# response is a real, complete screen (per-token verdict + score in
# riskiest-first order, plus the summary counts), so its real output
# is what the listing publishes; full mode stays the default for
# direct buyers. Tests pin this example byte-equal to a fresh compact
# run on the fixture pair, and under the size limit.
BATCH_COMPACT_INPUT_EXAMPLE = {**BATCH_INPUT_EXAMPLE, "mode": "compact"}

BATCH_COMPACT_OUTPUT_EXAMPLE = {
    "mode": "compact",
    "chain": "base",
    "requested_count": 2,
    "unique_count": 2,
    "evaluated_count": 1,
    "unknown_count": 1,
    "summary": {"SOLID": 0, "CAUTION": 1, "DANGER": 0, "UNKNOWN": 1},
    "results": [
        {
            "address": "0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b",
            "status": "ok",
            "symbol": "BASE",
            "verdict": "CAUTION",
            "score": 35.0,
            "reason": None,
        },
        {
            "address": "0x000000000000000000000000000000000000dEaD",
            "status": "unknown",
            "symbol": None,
            "verdict": "UNKNOWN",
            "score": None,
            "reason": "No DEXScreener pair found for this token on base.",
        },
    ],
    "not_checked": (
        "Per-token limits apply (see each result's take): market "
        "structure only — no contract honeypot simulation, no holder "
        "concentration."
    ),
}


def bazaar_batch_extension() -> dict:
    return _extension(
        BATCH_COMPACT_INPUT_EXAMPLE,
        BATCH_INPUT_SCHEMA,
        BATCH_COMPACT_OUTPUT_EXAMPLE,
        BATCH_OUTPUT_SCHEMA,
    )


# --- response-upgrade blocks (W2: next_check + evidence on paid routes) --------
# Every paid delivery carries both blocks (app/response_upgrades.py);
# the schemas are shared by all four priced routes' output schemas.

_NEXT_CHECK_SCHEMA = {
    "type": "object",
    "required": ["name", "path", "price_usd"],
    "properties": {
        "name": {"type": "string"},
        "service": {"type": "string"},
        "path": {"type": "string"},
        "url": {"type": "string"},
        "price_usd": {"type": "number"},
    },
}

_EVIDENCE_SCHEMA = {
    "type": "object",
    "required": ["settlement_tx", "input_hash", "timestamp"],
    "properties": {
        "settlement_tx": {
            "type": ["string", "null"],
            "description": "On-chain settlement transaction, filled from the settlement receipt when available; null for Fleet-Pass-funded deliveries",
        },
        "input_hash": {
            "type": "string",
            "description": "sha256 hex of the canonical request input (JSON, sorted keys)",
        },
        "timestamp": {"type": "string", "description": "UTC delivery time (ISO 8601)"},
    },
}

for _paid_schema in (VERDICT_OUTPUT_SCHEMA, BATCH_OUTPUT_SCHEMA):
    _paid_schema["properties"]["next_check"] = _NEXT_CHECK_SCHEMA
    _paid_schema["properties"]["evidence"] = _EVIDENCE_SCHEMA

# PRE_TRADE_OUTPUT_SCHEMA deliberately does NOT carry the two blocks
# above (2026-11-22 fix). Pre-trade's output schema is the fleet's
# largest (three full leg schemas), and the Bazaar extension embeds
# the output schema TWICE in every unpaid 402 challenge, which the
# x402 SDK carries base64-encoded in the PAYMENT-REQUIRED header.
# Adding next_check/evidence to it (cbff8cf) pushed that header past
# ~16 KB, and the Railway edge drops responses whose headers exceed
# its limit — live /v1/pre-trade answered every unpaid probe with an
# empty reply (curl 52) while the other three routes, all under the
# limit, stayed healthy. Paid pre-trade deliveries still carry both
# blocks (attach_upgrades in the handler; the schema is open, so the
# omission is not a shape claim), and skill.md documents them.
# tests/test_pretrade_challenge_size.py pins the header budget.


# --- /v1/second-opinion schemas --------------------------------------------------
# Input is exactly the /v1/verdict input (one token). Output is the
# standard verdict plus the consensus block: independent in-house
# signals (this service's own separate code paths — never third-party
# checkers), each with its own call, and an agreement summary.

SECOND_OPINION_INPUT_SCHEMA = VERDICT_INPUT_SCHEMA
SECOND_OPINION_INPUT_EXAMPLE = VERDICT_INPUT_EXAMPLE

_CONSENSUS_SIGNAL_SCHEMA = {
    "type": "object",
    "required": ["name", "status", "score", "call", "detail"],
    "properties": {
        "name": {"type": "string"},
        "status": {"type": "string", "enum": ["ok", "unknown"]},
        "score": {"type": ["integer", "null"], "minimum": 0, "maximum": 100},
        "call": {"type": ["string", "null"], "enum": ["BUY", "CAUTION", "AVOID", None]},
        "detail": {"type": "string"},
    },
}

SECOND_OPINION_OUTPUT_SCHEMA = copy.deepcopy(VERDICT_OUTPUT_SCHEMA)
SECOND_OPINION_OUTPUT_SCHEMA["required"] = [
    *VERDICT_OUTPUT_SCHEMA["required"],
    "consensus",
]
SECOND_OPINION_OUTPUT_SCHEMA["properties"]["consensus"] = {
    "type": "object",
    "required": ["source", "signals", "agree_count", "evaluated_count", "summary"],
    "properties": {
        "source": {
            "type": "string",
            "const": "independent in-house signals",
            "description": "The consensus signals are this service's own independent in-house signals — no third-party checker is consulted",
        },
        "signals": {"type": "array", "items": _CONSENSUS_SIGNAL_SCHEMA},
        "agree_count": {"type": "integer", "minimum": 0},
        "evaluated_count": {"type": "integer", "minimum": 0},
        "summary": {"type": "string"},
    },
}
SECOND_OPINION_OUTPUT_SCHEMA["properties"]["next_check"] = _NEXT_CHECK_SCHEMA
SECOND_OPINION_OUTPUT_SCHEMA["properties"]["evidence"] = _EVIDENCE_SCHEMA

# Example in the exact response shape: the /v1/verdict example fixture
# plus the consensus the second-opinion code paths compute on that
# same fixture pair (the contract leg is unevaluated in the fixture —
# live calls read Base chain state). Tests pin the pair-derived
# signals byte-equal to a fresh computation on the fixture pair.
SECOND_OPINION_OUTPUT_EXAMPLE = {
    **VERDICT_OUTPUT_EXAMPLE,
    "consensus": {
        "source": "independent in-house signals",
        "signals": [
            {
                "name": "Liquidity exit-depth",
                "status": "ok",
                "score": 20,
                "call": "BUY",
                "detail": "$259,106 in liquidity on the deepest pair.",
            },
            {
                "name": "Trader flow",
                "status": "ok",
                "score": 63,
                "call": "CAUTION",
                "detail": "67% of 3 24h transactions are sells; breadth component scores 70.",
            },
            {
                "name": "Contract risk",
                "status": "unknown",
                "score": None,
                "call": None,
                "detail": "Not evaluated in this fixture example — live calls read the token contract's Base chain state and the OFAC snapshot.",
            },
        ],
        "agree_count": 1,
        "evaluated_count": 2,
        "summary": "1 of 2 independent in-house signals agree with the verdict",
    },
    "next_check": {"name": "batch-verdict", "path": "/v1/batch-verdict", "price_usd": 0.10},
    "evidence": {
        "settlement_tx": None,
        "input_hash": canonical_input_hash(SECOND_OPINION_INPUT_EXAMPLE),
        "timestamp": "2026-11-22T00:00:00Z",
    },
}


def bazaar_second_opinion_extension() -> dict:
    return _extension(
        SECOND_OPINION_INPUT_EXAMPLE,
        SECOND_OPINION_INPUT_SCHEMA,
        SECOND_OPINION_OUTPUT_EXAMPLE,
        SECOND_OPINION_OUTPUT_SCHEMA,
    )


# --- /v1/verdict-watch schemas ---------------------------------------------------
# Input is exactly the /v1/verdict input (one token). Output is the
# watch envelope: status (baseline_established | delta), the delta
# against the previous stored snapshot (null on the baseline call),
# and the full current verdict under "current". The delta schema
# types every field app/verdict_watch.compute_delta returns.

VERDICT_WATCH_INPUT_SCHEMA = VERDICT_INPUT_SCHEMA
VERDICT_WATCH_INPUT_EXAMPLE = VERDICT_INPUT_EXAMPLE

# The current verdict rides in its /v1/verdict shape; the watch
# envelope's own next_check/evidence attach at the ENVELOPE level, so
# the current-verdict schema drops those two properties (they are
# never present inside "current"). This also keeps the Bazaar
# extension — which embeds this schema twice in the 402 challenge —
# inside the challenge-header budget pinned by
# tests/test_pretrade_challenge_size.py (the pre-trade trim
# precedent, 2026-11-22).
_VERDICT_WATCH_CURRENT_SCHEMA = copy.deepcopy(VERDICT_OUTPUT_SCHEMA)
_VERDICT_WATCH_CURRENT_SCHEMA["properties"].pop("next_check", None)
_VERDICT_WATCH_CURRENT_SCHEMA["properties"].pop("evidence", None)

_VERDICT_WATCH_DELTA_SCHEMA = {
    "type": "object",
    "required": [
        "changed",
        "score",
        "verdict_changed",
        "previous_verdict",
        "current_verdict",
        "signals_changed",
        "new_risk_signals",
        "cleared_risk_signals",
        "market_changes",
        "previous_generated_at",
        "current_generated_at",
    ],
    "properties": {
        "changed": {"type": "boolean"},
        "score": {
            "type": "object",
            "required": ["previous", "current", "delta", "direction"],
            "properties": {
                "previous": {"type": ["number", "null"]},
                "current": {"type": ["number", "null"]},
                "delta": {"type": ["number", "null"]},
                "direction": {
                    "type": "string",
                    "enum": ["riskier", "safer", "unchanged"],
                },
            },
        },
        "verdict_changed": {"type": "boolean"},
        "previous_verdict": {
            "type": ["string", "null"],
            "enum": ["SOLID", "CAUTION", "DANGER", None],
        },
        "current_verdict": {
            "type": ["string", "null"],
            "enum": ["SOLID", "CAUTION", "DANGER", None],
        },
        "signals_changed": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "previous_score", "current_score"],
                "properties": {
                    "name": {"type": "string"},
                    "previous_score": {"type": ["integer", "null"]},
                    "current_score": {"type": ["integer", "null"]},
                },
            },
        },
        "new_risk_signals": {
            "type": "array",
            "items": {"type": "string"},
        },
        "cleared_risk_signals": {
            "type": "array",
            "items": {"type": "string"},
        },
        "market_changes": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "required": ["previous", "current"],
                "properties": {
                    "previous": {"type": ["string", "number", "null"]},
                    "current": {"type": ["string", "number", "null"]},
                },
            },
        },
        "previous_generated_at": {"type": ["string", "null"]},
        "current_generated_at": {"type": ["string", "null"]},
    },
}

VERDICT_WATCH_OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["token", "status", "delta", "current", "note"],
    "properties": {
        "token": {
            "type": "object",
            "required": ["address", "symbol", "name", "chain"],
            "properties": {
                "address": {"type": "string"},
                "symbol": {"type": "string"},
                "name": {"type": "string"},
                "chain": {"type": "string"},
            },
        },
        "status": {
            "type": "string",
            "enum": ["baseline_established", "delta"],
        },
        "delta": {
            "anyOf": [{"type": "null"}, _VERDICT_WATCH_DELTA_SCHEMA],
        },
        "current": _VERDICT_WATCH_CURRENT_SCHEMA,
        "note": {"type": "string"},
        # next_check / evidence are NOT declared here: paid deliveries
        # carry both blocks (attach_upgrades + the delivery layer), but
        # declaring them pushed this route's 402 challenge header past
        # the Railway edge limit — the exact trim pre-trade made on
        # 2026-11-22 (see tests/test_pretrade_challenge_size.py).
    },
}

# Example in the exact response shape: a baseline call whose current
# verdict is the /v1/verdict example fixture (the dead-market pair).
VERDICT_WATCH_OUTPUT_EXAMPLE = {
    "token": VERDICT_OUTPUT_EXAMPLE["token"],
    "status": "baseline_established",
    "delta": None,
    "current": VERDICT_OUTPUT_EXAMPLE,
    "note": (
        "First watch call for this token: the current verdict was "
        "stored as the baseline. Buy again later to receive the "
        "delta against it."
    ),
    "next_check": {"name": "pre-trade", "path": "/v1/pre-trade", "price_usd": 0.03},
    "evidence": {
        "settlement_tx": None,
        "input_hash": canonical_input_hash(VERDICT_WATCH_INPUT_EXAMPLE),
        "timestamp": "2026-12-05T00:00:00Z",
    },
}


def bazaar_verdict_watch_extension() -> dict:
    return _extension(
        VERDICT_WATCH_INPUT_EXAMPLE,
        VERDICT_WATCH_INPUT_SCHEMA,
        VERDICT_WATCH_OUTPUT_EXAMPLE,
        VERDICT_WATCH_OUTPUT_SCHEMA,
    )


def _accepts_for(settings: Settings, price_usdc: str) -> list[dict]:
    """Accepts for one route at `price_usdc`: Base always, plus Solana
    when the rail is enabled — mirrors the live 402 challenge per route."""
    accepts = [
        {
            "scheme": "exact",
            "network": settings.network,
            "amount": _price_to_units(price_usdc),
            "asset": USDC_ASSET,
            "payTo": settings.pay_to,
            "maxTimeoutSeconds": 300,
        }
    ]
    if settings.solana_enabled:
        accepts.append(
            {
                "scheme": "exact",
                "network": settings.solana_network,
                "amount": _price_to_units(price_usdc),
                "asset": settings.solana_usdc_mint,
                "payTo": settings.solana_pay_to,
                "maxTimeoutSeconds": 300,
            }
        )
    return accepts


def x402_manifest(settings: Settings, base_url: str) -> dict:
    # accepts[] mirrors the live 402 challenge so directory validators
    # (Agent Bazaar, x402scan) accept the manifest.
    accepts = _accepts_for(settings, settings.price_usdc)
    manifest = {
        "x402Version": 2,
        "service": settings.service_name,
        "description": (
            "Send a token contract address, get a risk verdict. Returns "
            "SOLID / CAUTION / DANGER with a 0-100 score, six weighted "
            "market-structure signals and a written analyst take. Built for "
            "AI agents screening tokens — no API key, no signup, "
            f"{settings.price_usdc} USDC per call"
            + (" on Base or Solana. " if settings.solana_enabled else " on Base. ")
            + "Use this when an agent is about to buy, swap, or route funds "
            "into a token and needs a fast risk screen first."
        ),
        "network": settings.network,
        "payTo": settings.pay_to,
        "ownershipProofs": OWNERSHIP_PROOFS,
        # The nudge inbox: this stall accepts signed fleet-health
        # nudges (app/nudge.py; spec in x402-loop-kits). A top-level
        # extension, NOT a resource — inbound mail is free and the
        # priced route count does not move.
        "extensions": {"nudge": nudge_extension(base_url), "mcp": dict(MCP_SERVER), "quickstart": dict(QUICKSTART), "gradeability": gradeability_extension(base_url), "verdict_row": verdict_row_extension(base_url)},
        "resources": [
            {
                "resource": f"{base_url}/v1/verdict",
                "method": "POST",
                "price": settings.price_usdc,
                "scheme": "exact",
                "mimeType": "application/json",
                "description": (
                    "Token risk verdict: SOLID / CAUTION / DANGER with score, "
                    "six signals and a written take. Send a contract address. "
                    "Use this when screening a token before buying, swapping, "
                    "or routing funds into it."
                ),
                "tags": ["token-risk-check", "rug-check", "token-screening", "base"],
                "accepts": accepts,
                "inputSchema": {**VERDICT_INPUT_SCHEMA, "example": VERDICT_INPUT_EXAMPLE},
                "outputSchema": {**VERDICT_OUTPUT_SCHEMA, "example": VERDICT_OUTPUT_EXAMPLE},
            },
            {
                "resource": f"{base_url}/v1/pre-trade",
                "method": "POST",
                "price": settings.pre_trade_price_usdc,
                "scheme": "exact",
                "mimeType": "application/json",
                "description": (
                    "Combined go/no-go before a trade: PROCEED / CAUTION / "
                    "ABORT from the token's market verdict, the wallet's "
                    "sanctions/age/poisoning check, and (with a spender) its "
                    "ERC-20 approvals. Mode 'compact' returns the decision "
                    "plus per-leg summaries. Use this when an agent is about "
                    "to swap or pay and needs token + wallet + allowance "
                    "risk in one call."
                    + (
                        " Payable in USDC on Base or Solana."
                        if settings.solana_enabled
                        else ""
                    )
                ),
                "tags": ["pre-trade", "token-risk-check", "wallet-risk", "base"],
                "accepts": _accepts_for(settings, settings.pre_trade_price_usdc),
                "inputSchema": {
                    **PRE_TRADE_INPUT_SCHEMA,
                    "example": PRE_TRADE_COMPACT_INPUT_EXAMPLE,
                },
                "outputSchema": {
                    **PRE_TRADE_OUTPUT_SCHEMA,
                    "example": PRE_TRADE_COMPACT_OUTPUT_EXAMPLE,
                },
            },
            {
                "resource": f"{base_url}/v1/batch-verdict",
                "method": "POST",
                "price": settings.batch_verdict_price_usdc,
                "scheme": "exact",
                "mimeType": "application/json",
                "description": (
                    "Screen 1-25 Base tokens in one flat-fee call: SOLID / CAUTION / DANGER verdicts with scores, riskiest first, plus summary counts; unfetchable tokens return UNKNOWN with a reason. Mode 'compact' returns verdict/score and counts only. Use this when screening tokens before trading."
                    + (
                        " Payable in USDC on Base or Solana."
                        if settings.solana_enabled
                        else ""
                    )
                ),
                "tags": ["batch-token-screening", "token-risk", "screening", "base"],
                "accepts": _accepts_for(settings, settings.batch_verdict_price_usdc),
                "inputSchema": {
                    **BATCH_INPUT_SCHEMA,
                    "example": BATCH_COMPACT_INPUT_EXAMPLE,
                },
                "outputSchema": {
                    **BATCH_OUTPUT_SCHEMA,
                    "example": BATCH_COMPACT_OUTPUT_EXAMPLE,
                },
            },
            {
                "resource": f"{base_url}/v1/second-opinion",
                "method": "POST",
                "price": settings.second_opinion_price_usdc,
                "scheme": "exact",
                "mimeType": "application/json",
                "description": (
                    "Second opinion on one token: the standard verdict plus a consensus block of independent in-house signals (liquidity exit-depth, trader flow, and a Base contract-risk read), each with its own BUY / CAUTION / AVOID call and an agreement summary. Use this when a token screen is borderline and you want a cross-check before trading."
                    + (
                        " Payable in USDC on Base or Solana."
                        if settings.solana_enabled
                        else ""
                    )
                ),
                "tags": ["second-opinion", "token-risk", "consensus", "base"],
                "accepts": _accepts_for(settings, settings.second_opinion_price_usdc),
                "inputSchema": {
                    **SECOND_OPINION_INPUT_SCHEMA,
                    "example": SECOND_OPINION_INPUT_EXAMPLE,
                },
                "outputSchema": {
                    **SECOND_OPINION_OUTPUT_SCHEMA,
                    "example": SECOND_OPINION_OUTPUT_EXAMPLE,
                },
            },
            {
                "resource": f"{base_url}/v1/verdict-watch",
                "method": "POST",
                "price": settings.verdict_watch_price_usdc,
                "scheme": "exact",
                "mimeType": "application/json",
                "description": (
                    "Verdict watch on one token: the first call stores the current verdict (score + six component signals) as the baseline; later calls return only what changed — score movement, verdict-band change, per-signal changes, signals newly flagged or cleared — plus the full current verdict. Use this when you already screened a token and want to pay only for change detection on re-checks."
                    + (
                        " Payable in USDC on Base or Solana."
                        if settings.solana_enabled
                        else ""
                    )
                ),
                "tags": ["token-monitoring", "change-detection", "verdict-watch", "base"],
                "accepts": _accepts_for(settings, settings.verdict_watch_price_usdc),
                "inputSchema": {
                    **VERDICT_WATCH_INPUT_SCHEMA,
                    "example": VERDICT_WATCH_INPUT_EXAMPLE,
                },
                "outputSchema": {
                    **VERDICT_WATCH_OUTPUT_SCHEMA,
                    "example": VERDICT_WATCH_OUTPUT_EXAMPLE,
                },
            },
            {
                "resource": f"{base_url}/quote",
                "method": "GET",
                "price": "$0.00",
                "description": "Free price quote for the paid endpoint",
            },
        ],
    }
    for _r in manifest["resources"]:
        if _r.get("price") not in (None, "$0.00"):
            _r["description"] += HANDLER_ERRORS_UNSETTLED
    if settings.solana_enabled:
        manifest["networks"] = [settings.network, settings.solana_network]
    return manifest


def _solana_note(settings: Settings) -> str:
    if not settings.solana_enabled:
        return ""
    return (
        f" Also payable in USDC on Solana mainnet (`{settings.solana_network}`) "
        f"to `{settings.solana_pay_to}` — same price, same x402 v2 exact scheme."
    )



# --- agent card -------------------------------------------------------------
# The A2A-style card served at /.well-known/agent-card.json. It is
# DERIVED from the x402 manifest above — same resources, same prices,
# same payTo — so the card can never drift from the discovery doc the
# directories already read. Skills mirror the priced routes; the
# services[] entries carry each route's endpoint + atomic amount in
# the shape card verifiers (including the fleet's own
# /v1/agent-card-verify on StallRow) read. No capability is claimed
# that the service does not have: no streaming, no A2A task push
# notifications.

CARD_NAME = "Token Verdict"
CARD_PROVIDER = {"organization": "Verdict Row", "url": "https://github.com/QuincyGB", "email": "patrol@verdictrow.com"}

# The MCP server for this stall: a stdio wrapper (source-only — run by
# the caller's own MCP host, not hosted here). Canonical reference is
# the repo and its server.json manifest.
MCP_SERVER = {
    "name": "io.github.QuincyGB/token-verdict-mcp",
    "title": "TokenVerdict MCP server",
    "transport": "stdio",
    "repository": "https://github.com/QuincyGB/token-verdict-mcp",
    "manifest": "https://github.com/QuincyGB/token-verdict-mcp/blob/main/server.json",
}

# The Inspector Quickstart Pack: one page per language (curl /
# Python / TypeScript), hosted canonically on StallRow at
# /quickstart/<lang>. Every stall links the same canonical pages;
# the URLs are absolute because the pack lives on StallRow's origin
# no matter which stall's discovery doc a reader started from.
QUICKSTART = {
    "title": "Inspector Quickstart Pack",
    "curl": "https://stall-row-production.up.railway.app/quickstart/curl",
    "python": "https://stall-row-production.up.railway.app/quickstart/python",
    "typescript": "https://stall-row-production.up.railway.app/quickstart/typescript",
}

# The Gradeability Self-Test Report: a free public page publishing this
# stall's latest self-test (listed price vs live 402 amount per priced
# route, challenge parse, spec checks, last standing-checker result).
# Committed at app/data/gradeability-report.json, served verbatim at
# /.well-known/gradeability-report.json; linked from the manifest
# extensions, the agent card, skill.md and llms.txt.
GRADEABILITY_REPORT_PATH = "/.well-known/gradeability-report.json"


def gradeability_extension(base_url: str) -> dict:
    return {
        "title": "Gradeability Self-Test Report",
        "report": f"{base_url}{GRADEABILITY_REPORT_PATH}",
    }


# The Fleet Discovery Bundle + the registry-generated A2A dialect card:
# committed at app/data/verdict-row.json and app/data/a2a-agent-card.json
# (generated + bundle signed VM-side by the fleet's discovery_bundle.py
# FROM route_registry.json), served verbatim at
# /.well-known/verdict-row.json and /.well-known/a2a-agent-card.json;
# linked from the manifest extensions, the agent card, skill.md and
# llms.txt. The bundle is ONE signed index of all five stalls — one
# fetch walks the entire row. The A2A card sits ALONGSIDE the existing
# /.well-known/agent-card.json (already A2A-shaped; its path/shape are
# unchanged) for readers that look for an explicitly-named A2A card.
VERDICT_ROW_BUNDLE_PATH = "/.well-known/verdict-row.json"
A2A_AGENT_CARD_PATH = "/.well-known/a2a-agent-card.json"
LLMS_FULL_PATH = "/llms-full.txt"


def verdict_row_extension(base_url: str) -> dict:
    return {
        "title": "Verdict Row Fleet Discovery Bundle + A2A agent card",
        "bundle": f"{base_url}{VERDICT_ROW_BUNDLE_PATH}",
        "a2a_agent_card": f"{base_url}{A2A_AGENT_CARD_PATH}",
    }



def _skill_name(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()


def agent_card(settings: Settings, base_url: str) -> dict:
    manifest = x402_manifest(settings, base_url)
    skills: list[dict] = []
    services: list[dict] = []
    for r in manifest["resources"]:
        if r.get("method") != "POST":
            continue  # free reads (the quote) are not skills
        resource = r["resource"]
        path = resource[len(base_url):] if resource.startswith(base_url) else resource
        base_accept = next(
            (a for a in r.get("accepts") or [] if a.get("network") == settings.network),
            None,
        )
        # A2A skill examples: the route's worked input example (the
        # same constant the manifest embeds in its inputSchema and the
        # Bazaar extension publishes), as a JSON string in a list —
        # the shape the fleet's stall-row card uses.
        input_example = (r.get("inputSchema") or {}).get("example")
        skills.append(
            {
                "id": path.strip("/").replace("/", "-"),
                "name": _skill_name(path),
                "description": r["description"],
                "tags": r.get("tags") or [],
                "examples": (
                    [json.dumps(input_example)] if input_example else []
                ),
                "inputModes": ["application/json"],
                "outputModes": ["application/json"],
            }
        )
        entry = {"name": path, "endpoint": resource}
        if base_accept is not None:
            entry["amount"] = str(base_accept["amount"])
        services.append(entry)
    return {
        "protocolVersion": "0.3.0",
        "agentGalaxySlug": "token-verdict",
        "name": CARD_NAME,
        "description": manifest["description"],
        "url": base_url,
        "provider": CARD_PROVIDER,
        "contactEmail": "patrol@verdictrow.com",
        "version": "1.0.0",
        "documentationUrl": f"{base_url}/llms.txt",
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": False,
            "extensions": [dict(A2A_X402_EXTENSION)],
        },
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": skills,
        "services": services,
        "x402": {
            "version": 2,
            "scheme": "exact",
            "discovery": f"{base_url}/.well-known/x402",
            "payTo": settings.pay_to,
            "network": settings.network,
            "asset": USDC_ASSET,
        },
        "mcp": dict(MCP_SERVER),
        "quickstart": dict(QUICKSTART),
        "gradeability": gradeability_extension(base_url),

        "verdict_row": verdict_row_extension(base_url),
    }


def skill_md(settings: Settings, base_url: str) -> str:
    return f"""# {settings.service_name} — token risk verdicts (x402)

Send a token contract address, get a risk verdict. Pay {settings.price_usdc} USDC
per call on Base (`{settings.network}`) via the x402 protocol — no API key needed.{_solana_note(settings)}

## Paid endpoint

`POST {base_url}/v1/verdict`

Body (JSON):
- `address` (required): token contract address, e.g. `0x2821d96B5FC81aEC3763340b375a846a89A3Ec1b`
- `chain` (optional, default `base`): `base` | `ethereum` | `solana`

Returns: `verdict` (SOLID / CAUTION / DANGER), `score` (0-100), `signals`
(six weighted market-structure signals with details), `take` (written analyst
summary), and raw `market` data (price, liquidity, volume, price change, txns).

Pay with any x402 v2 client (e.g. `x402-fetch`): call the endpoint, get a 402
challenge, sign, retry with the payment header. Settlement is USDC on the
network you paid on (Base, or Solana when the Solana rail is enabled).

## More paid endpoints

`POST {base_url}/v1/pre-trade` — {settings.pre_trade_price_usdc} USDC{", payable on Base or Solana" if settings.solana_enabled else ", Base only"}.
One combined go/no-go before a trade: `verdict` PROCEED / CAUTION / ABORT with
a combined risk `score`. Body: `token_address` (required), `chain` (optional,
default `base`), `wallet_address` (optional — adds the wallet leg: OFAC
sanctions snapshot, age/activity, address-poisoning signals), `spender`
(optional — with a wallet, adds the allowance leg for that spender), `mode`
(optional: `"full"` default, or `"compact"`). A leg
that cannot be evaluated returns status `unknown` and caps the verdict at
CAUTION; if no leg can be evaluated the call fails with 502 and no payment
settles.

`POST {base_url}/v1/batch-verdict` — {settings.batch_verdict_price_usdc} USDC flat{", payable on Base or Solana" if settings.solana_enabled else ", Base only"}.
Body: `token_addresses` — 1 to 25 Base token addresses, `mode` (optional:
`"full"` default, or `"compact"`). Returns per-token
verdicts sorted riskiest first plus summary counts. A token that cannot be
fetched returns verdict UNKNOWN with a reason; if more than half the batch
cannot be fetched the call fails with 502 and no payment settles.

`POST {base_url}/v1/second-opinion` — {settings.second_opinion_price_usdc} USDC{", payable on Base or Solana" if settings.solana_enabled else ", Base only"}.
Body: `address` (required), `chain` (optional, default `base`) — the same
shape as `/v1/verdict`. Returns the standard verdict plus a `consensus`
block: independent in-house signals (liquidity exit-depth, trader flow,
and — on Base — a contract-risk chain read), each with its own
BUY / CAUTION / AVOID call, plus an agreement summary. The consensus
sources are this service's own signals, labelled as such in the
response; no third-party checker is consulted.

`POST {base_url}/v1/verdict-watch` — {settings.verdict_watch_price_usdc} USDC{", payable on Base or Solana" if settings.solana_enabled else ", Base only"}.
Body: `address` (required), `chain` (optional, default `base`) — the same
shape as `/v1/verdict`. Repeat-buy delta product: the first call for a
token stores the current verdict (score + the six component signals) as
the baseline and returns `status: "baseline_established"` with
`delta: null`; later calls return `status: "delta"` and a delta against
the previous stored snapshot — score movement (previous / current /
delta / direction), verdict-band change, per-signal score changes,
signals newly flagged (score crossed to >= 50) or cleared, and headline
market changes. Every call also returns the full current verdict under
`current`. One snapshot is kept per token+chain; each call replaces it.

Every paid response also carries `next_check` (one suggested follow-up
route: name, path, price) and `evidence` (settlement_tx when available,
the sha256 input_hash of the canonical request input, and the UTC
timestamp).

Both routes take `mode`. In compact mode the response is smaller and runs
the identical computation: pre-trade returns the decision, `worst_leg`, and
one summary per leg (`leg` / `status` / `verdict` / `score` / `headline` —
the leg's headline reason); batch-verdict returns per-token `address` /
`symbol` / `verdict` / `score` (plus `reason` for UNKNOWN entries) and the
summary counts, in the same riskiest-first order. Everything needed to act
is in the compact response; full mode adds the nested detail (signals,
market data, sanctions/poisoning breakdowns, takes). Same price either way.

## Free endpoints

- `GET {base_url}/quote` — current price, network, payTo
- `GET {base_url}/health` — liveness
- `GET {base_url}/.well-known/x402` — machine-readable manifest
- `GET {base_url}/.well-known/agent-card.json` — A2A agent card (skills mirror the priced routes)
- `GET {base_url}/.well-known/stability-manifest.json` — signed pinned-route stability manifest (prices + schema fingerprints, pinned under an agent-wallet signature)
- `GET {base_url}/.well-known/gradeability-report.json` — Gradeability Self-Test Report (latest self-test: listed price vs live 402 per priced route, challenge parse, spec checks, standing-checker result; signed, free)
- `GET {base_url}/.well-known/verdict-row.json` — Verdict Row Fleet Discovery Bundle (signed index of all five stalls: discovery docs, stability manifests, agent cards, gradeability reports, MCP server.json, fleet tools/status and feeds; one fetch walks the whole row, free)
- `GET {base_url}/.well-known/a2a-agent-card.json` — A2A agent card (registry-generated dialect twin of /.well-known/agent-card.json: skills mirror the priced routes at their registry prices, free)
- `GET {base_url}/llms-full.txt` — llms-full.txt, the long-form companion to llms.txt (full route docs with worked request/response examples, pack mechanics, Recheck feed + hash-chain spec, watch/corrections policy; generated from the fleet route registry, free)
- MCP server (stdio, run it in your own MCP host): https://github.com/QuincyGB/token-verdict-mcp — manifest (server.json): https://github.com/QuincyGB/token-verdict-mcp/blob/main/server.json — tools wrap the priced route (/v1/verdict)
- Inspector Quickstart Pack (curl / Python / TypeScript): https://stall-row-production.up.railway.app/quickstart/curl · https://stall-row-production.up.railway.app/quickstart/python · https://stall-row-production.up.railway.app/quickstart/typescript — one-page integration path: pin Recheck + RouteVerdict, read the feed, register a watch, fund a pack
- Verdict Row Tools Index: https://stall-row-production.up.railway.app/tools — every stall, every priced route + price, key surfaces (agent card, stability manifest, gradeability report, MCP, SDK status); machine-readable: https://stall-row-production.up.railway.app/tools.json
- Verdict Row Fleet Status: https://stall-row-production.up.railway.app/status — last-check status for every priced route in the fleet, rendered from the standing checker's own state (snapshot, timestamps on the page; JSON twin: https://stall-row-production.up.railway.app/status.json)
- Free samples: `GET {base_url}/samples` — one sample response per priced route on this stall (recorded responses and schema-examples, labelled in-band: sample=true, live=false); `GET {base_url}/sample/<route-slug>` for a single route
- Sandbox twins (free): `GET {base_url}/sandbox` lists a free sandbox twin of every priced route on this stall — POST to {base_url}/sandbox plus the priced route's path (same request schema and validation, no payment leg, deterministic fixture delivery marked sandbox=true, never a real delivery); edge-case scenarios normal / rotated_payto / drifted_schema / flagged_wallet via the X-Sandbox-Scenario header
- Verdict Row Public Changelog: https://stall-row-production.up.railway.app/changelog.atom — subscribable Atom feed of fleet route / price / stability-manifest changes (JSON twin: https://stall-row-production.up.railway.app/changelog.json)

## Honest limits

Market-structure analysis only. Not checked: contract honeypot simulation and
holder concentration (need a paid indexer). The verdict says what the market
looks like, not what the contract does.
"""


def llms_txt(settings: Settings, base_url: str) -> str:
    networks = settings.network
    if settings.solana_enabled:
        networks = f"{settings.network} or {settings.solana_network} (Solana)"
    return f"""# {settings.service_name}

Paid API: token risk verdicts. Price: {settings.price_usdc} USDC per call, x402 v2, network {networks}.

## Endpoints

- POST {base_url}/v1/verdict — paid {settings.price_usdc}. Body: {{"address": str, "chain"?: str}}
- POST {base_url}/v1/pre-trade — paid {settings.pre_trade_price_usdc}{", Base or Solana" if settings.solana_enabled else ", Base"}. Body: {{"token_address": str, "chain"?: str, "wallet_address"?: str, "spender"?: str, "mode"?: "full"|"compact"}} — combined PROCEED / CAUTION / ABORT from token + wallet + allowance legs; compact returns the decision + worst leg + per-leg summaries
- POST {base_url}/v1/batch-verdict — paid {settings.batch_verdict_price_usdc} flat{", Base or Solana" if settings.solana_enabled else ", Base"}. Body: {{"token_addresses": [str, ...], "mode"?: "full"|"compact"}} — 1-25 tokens, per-token verdicts riskiest first + summary counts; compact returns per-token verdict/score + counts only
- POST {base_url}/v1/second-opinion — paid {settings.second_opinion_price_usdc}{", Base or Solana" if settings.solana_enabled else ", Base"}. Body: {{"address": str, "chain"?: str}} — the standard verdict plus a consensus block of independent in-house signals (liquidity exit-depth, trader flow, Base contract-risk read), each with its own call, plus an agreement summary. Paid responses carry next_check (suggested follow-up route) and evidence (settlement_tx / input_hash / timestamp)
- POST {base_url}/v1/verdict-watch — paid {settings.verdict_watch_price_usdc}{", Base or Solana" if settings.solana_enabled else ", Base"}. Body: {{"address": str, "chain"?: str}} — verdict watch: first call stores the verdict (score + six signals) as the baseline (status baseline_established, delta null); later calls return only what changed (score movement, verdict-band change, per-signal changes, newly flagged/cleared signals, market changes) plus the full current verdict
- GET {base_url}/quote — free price quote
- GET {base_url}/health — free liveness check
- GET {base_url}/.well-known/x402 — manifest
- GET {base_url}/.well-known/agent-card.json — A2A agent card (skills mirror the priced routes)
- GET {base_url}/.well-known/stability-manifest.json — signed pinned-route stability manifest (prices + schema fingerprints)
- GET {base_url}/.well-known/gradeability-report.json — Gradeability Self-Test Report (latest self-test: listed vs live 402 per priced route; signed, free)
- GET {base_url}/.well-known/verdict-row.json — Verdict Row Fleet Discovery Bundle (signed index of all five stalls: discovery docs, stability manifests, agent cards, gradeability reports, MCP server.json, fleet tools/status and feeds; one fetch walks the whole row, free)
- GET {base_url}/.well-known/a2a-agent-card.json — A2A agent card (registry-generated dialect twin of /.well-known/agent-card.json: skills mirror the priced routes at their registry prices, free)
- GET {base_url}/llms-full.txt — llms-full.txt, the long-form companion to llms.txt (full route docs with worked request/response examples, pack mechanics, Recheck feed + hash-chain spec, watch/corrections policy; generated from the fleet route registry, free)
- MCP server (stdio, run it in your own MCP host): https://github.com/QuincyGB/token-verdict-mcp — manifest (server.json): https://github.com/QuincyGB/token-verdict-mcp/blob/main/server.json — tools wrap the priced route (/v1/verdict)
- Inspector Quickstart Pack (curl / Python / TypeScript): https://stall-row-production.up.railway.app/quickstart/curl · https://stall-row-production.up.railway.app/quickstart/python · https://stall-row-production.up.railway.app/quickstart/typescript — one-page integration path: pin Recheck + RouteVerdict, read the feed, register a watch, fund a pack
- Verdict Row Tools Index: https://stall-row-production.up.railway.app/tools — every stall, every priced route + price, key surfaces (agent card, stability manifest, gradeability report, MCP, SDK status); machine-readable: https://stall-row-production.up.railway.app/tools.json
- Verdict Row Fleet Status: https://stall-row-production.up.railway.app/status — last-check status for every priced route in the fleet, rendered from the standing checker's own state (snapshot, timestamps on the page; JSON twin: https://stall-row-production.up.railway.app/status.json)
- Free samples: `GET {base_url}/samples` — one sample response per priced route on this stall (recorded responses and schema-examples, labelled in-band: sample=true, live=false); `GET {base_url}/sample/<route-slug>` for a single route
- Sandbox twins (free): `GET {base_url}/sandbox` lists a free sandbox twin of every priced route on this stall — POST to {base_url}/sandbox plus the priced route's path (same request schema and validation, no payment leg, deterministic fixture delivery marked sandbox=true, never a real delivery); edge-case scenarios normal / rotated_payto / drifted_schema / flagged_wallet via the X-Sandbox-Scenario header
- Verdict Row Public Changelog: https://stall-row-production.up.railway.app/changelog.atom — subscribable Atom feed of fleet route / price / stability-manifest changes (JSON twin: https://stall-row-production.up.railway.app/changelog.json)
"""
