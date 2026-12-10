"""Settings for the token-verdict x402 service."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

log = logging.getLogger("token-verdict.config")

BASE_MAINNET = "eip155:8453"
SOLANA_MAINNET = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"

# His payout wallet on Base (EVM). Overridable via X402_PAY_TO.
# Fleet ops wallet (payTo since 2026-12-09; Phantom is sweep-only).
OWNER_WALLET = "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5"
PLACEHOLDER_WALLETS = {"0x0000000000000000000000000000000000000000"}

# His Solana wallet (receiving only — the service never holds a Solana key
# and never signs; the facilitator settles SPL transfers to this address).
SOLANA_OWNER_WALLET = "J6zMrhY1C4rTuH71dMkuVVirWr5eXCRrUg1SQ7qY7si"
# USDC mint on Solana mainnet (Circle SPL USDC, 6 decimals).
SOLANA_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

# ultravioletadao public x402 facilitator (no keys). Verified via /supported:
# serves eip155:8453 (Base) and eip155:5042 (Arc) with the exact scheme.
FACILITATOR_URL = "https://facilitator.ultravioletadao.xyz"

# PayAI public x402 facilitator (no keys for the exact scheme). Verified via
# /supported 2026-10-21: serves x402 v2 exact on eip155:8453 (Base). Settling
# through it catalogs this service in the PayAI index — each facilitator's
# catalog indexes only its own settlements.
PAYAI_FACILITATOR_URL = "https://facilitator.payai.network"

# DEXScreener free API (no key) — token market data.
DEXSCREENER_API = "https://api.dexscreener.com"

# Public Base JSON-RPC (no key) — pre-trade wallet/allowance legs.
BASE_RPC_URL = "https://mainnet.base.org"

# Blockscout's Base instance (free API, no key) — pre-trade wallet leg.
# Intermittently serves a Cloudflare challenge instead of JSON; every
# field sourced from it degrades to "unknown" when that happens.
BLOCKSCOUT_BASE_URL = "https://base.blockscout.com"


@dataclass(frozen=True)
class Settings:
    pay_to: str
    price_usdc: str  # e.g. "$0.02" — string format the x402 SDK expects
    network: str
    facilitator_url: str
    service_name: str
    fetch_timeout_s: float
    port: int
    canonical_base_url: str = "https://token-verdict.verdictrow.com"
    display_name: str = "Token Verdict"
    # Solana rail (second x402 payment network; off unless enabled).
    solana_enabled: bool = False
    solana_pay_to: str = SOLANA_OWNER_WALLET
    solana_network: str = SOLANA_MAINNET
    solana_usdc_mint: str = SOLANA_USDC_MINT
    solana_rpc_url: str | None = None  # optional: adds blockhash hints to 402s
    # Coinbase CDP facilitator credentials (optional). Only used when
    # X402_FACILITATOR_URL points at CDP — see use_cdp below.
    cdp_api_key_id: str | None = None
    cdp_api_key_secret: str | None = None
    # RapidAPI gateway shared secret (optional). Only used to gate the
    # /v1/verdict/rapidapi route; unset = route disabled. See
    # rapidapi-bypass-spec (platform-signups pack).
    rapidapi_proxy_secret: str | None = None
    # Fleet-internal shared secret (optional). Gates the unpaid
    # /v1/internal/verdict route that StallRow's /v1/orchestrate
    # fans out to; unset = route disabled (404). Never in discovery.
    fleet_internal_secret: str | None = None
    # /v1/pre-trade and /v1/batch-verdict prices (defaults ARE the spec
    # prices; env overrides exist for parity with X402_PRICE_USDC).
    pre_trade_price_usdc: str = "$0.03"
    batch_verdict_price_usdc: str = "$0.10"
    second_opinion_price_usdc: str = "$0.03"
    # /v1/verdict-watch price: the fleet's watch class — StallRow's
    # counterparty-watch (the reference watch shape) is $0.03.
    verdict_watch_price_usdc: str = "$0.03"
    # Base chain-read upstreams for the pre-trade legs (both free, no key).
    base_rpc_url: str = BASE_RPC_URL
    blockscout_base_url: str = BLOCKSCOUT_BASE_URL

    @property
    def use_cdp(self) -> bool:
        """True when settlements should run through the CDP facilitator
        with JWT auth — the path that feeds the CDP Bazaar catalog. Requires
        BOTH the CDP facilitator URL and API keys; otherwise the keyless
        public facilitator path runs unchanged."""
        return (
            "api.cdp.coinbase.com" in self.facilitator_url
            and bool(self.cdp_api_key_id)
            and bool(self.cdp_api_key_secret)
        )

    @property
    def use_payai(self) -> bool:
        """True when settlements run through the PayAI facilitator — the
        path that feeds the PayAI index catalog. No API key is needed for
        the exact scheme, so the URL alone selects it."""
        return "facilitator.payai.network" in self.facilitator_url


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def load_settings() -> Settings:
    pay_to = os.environ.get("X402_PAY_TO", OWNER_WALLET).strip()
    if pay_to in PLACEHOLDER_WALLETS:
        raise RuntimeError("X402_PAY_TO is a placeholder address — set a real wallet.")
    if not (pay_to.startswith("0x") and len(pay_to) == 42):
        raise RuntimeError(f"X402_PAY_TO does not look like an EVM address: {pay_to!r}")

    network = os.environ.get("X402_NETWORK", BASE_MAINNET).strip()
    facilitator_url = os.environ.get("X402_FACILITATOR_URL", FACILITATOR_URL).strip()

    solana_enabled = _truthy(os.environ.get("SOLANA_RAIL_ENABLED"))
    solana_pay_to = os.environ.get("X402_SOLANA_PAY_TO", SOLANA_OWNER_WALLET).strip()
    if solana_enabled:
        from x402.mechanisms.svm.utils import validate_svm_address

        if not validate_svm_address(solana_pay_to):
            raise RuntimeError(f"X402_SOLANA_PAY_TO is not a valid Solana address: {solana_pay_to!r}")

    cdp_keys = {
        k: (os.environ.get(k, "").strip() or None)
        for k in ("CDP_API_KEY_ID", "CDP_API_KEY_SECRET")
    }

    rapidapi_proxy_secret = os.environ.get("RAPIDAPI_PROXY_SECRET", "").strip() or None

    return Settings(
        pay_to=pay_to,
        price_usdc=os.environ.get("X402_PRICE_USDC", "$0.02").strip(),
        network=network,
        facilitator_url=facilitator_url,
        service_name=os.environ.get("X402_SERVICE_NAME", "token-verdict").strip(),
        canonical_base_url=os.environ.get("X402_CANONICAL_BASE_URL", "https://token-verdict.verdictrow.com").strip().rstrip("/"),
        display_name=os.environ.get("X402_DISPLAY_NAME", "Token Verdict").strip(),
        fetch_timeout_s=float(os.environ.get("X402_FETCH_TIMEOUT_S", "15")),
        port=int(os.environ.get("PORT", "3000")),
        solana_enabled=solana_enabled,
        solana_pay_to=solana_pay_to,
        solana_network=os.environ.get("X402_SOLANA_NETWORK", SOLANA_MAINNET).strip(),
        solana_usdc_mint=os.environ.get("X402_SOLANA_USDC_MINT", SOLANA_USDC_MINT).strip(),
        solana_rpc_url=os.environ.get("SOLANA_RPC_URL", "").strip() or None,
        rapidapi_proxy_secret=rapidapi_proxy_secret,
        fleet_internal_secret=os.environ.get("FLEET_INTERNAL_SECRET", "").strip() or None,
        pre_trade_price_usdc=os.environ.get("X402_PRICE_PRE_TRADE_USDC", "$0.03").strip(),
        batch_verdict_price_usdc=os.environ.get(
            "X402_PRICE_BATCH_VERDICT_USDC", "$0.10"
        ).strip(),
        second_opinion_price_usdc=os.environ.get(
            "X402_PRICE_SECOND_OPINION_USDC", "$0.03"
        ).strip(),
        verdict_watch_price_usdc=os.environ.get(
            "X402_PRICE_VERDICT_WATCH_USDC", "$0.03"
        ).strip(),
        base_rpc_url=os.environ.get("BASE_RPC_URL", BASE_RPC_URL).strip(),
        blockscout_base_url=os.environ.get(
            "BLOCKSCOUT_BASE_URL", BLOCKSCOUT_BASE_URL
        ).strip(),
        **{k.lower(): v for k, v in cdp_keys.items() if v is not None},
    )
