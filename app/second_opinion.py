"""POST /v1/second-opinion — the standard verdict PLUS a consensus
block of independent in-house signals.

The main verdict is the existing Token Verdict engine (app/verdict.py)
computed from the fetched pair — identical inputs, identical result.
The consensus block is computed by SEPARATE code paths in this module
(plus one Base chain read), so agreement is a real cross-check rather
than the engine restating itself:

  * Liquidity exit-depth — liquidity tiers and the volume/liquidity
    churn-overwhelm adjustment, scored on its own scale.
  * Trader flow — sell share and transaction breadth combined on
    their own weights.
  * Contract risk (Base only) — a direct chain read via app/chain.py
    (contract bytecode present at the address) plus an exact-match
    sanctions screen of the token contract address against the
    bundled OFAC snapshot (app/wallet.py). Degrades to status
    "unknown" (score/call null, excluded from the agreement count)
    when the chain read fails or the token is not on Base.

HONESTY RULE: these are this service's OWN independent in-house
signals — the block labels them exactly that ("independent in-house
signals"). No third-party checker is consulted or implied. Holder
concentration is still NOT measured (needs a paid indexer), and the
contract leg does not simulate the contract (no honeypot check).
"""

from __future__ import annotations

import httpx

from .chain import Rpc
from .verdict import (
    TokenNotFound,
    _num,
    apply_dead_market_guard,
    compute_signals,
    fetch_token_data,
    score_signals,
    write_take,
)
from .wallet import sanctions_check

__all__ = [
    "TokenNotFound",
    "build_consensus",
    "contract_risk_signal",
    "contract_signal_from_reads",
    "flow_signal",
    "liquidity_signal",
    "run_second_opinion",
]

_VERDICT_TO_CALL = {"SOLID": "BUY", "CAUTION": "CAUTION", "DANGER": "AVOID"}

CONSENSUS_SOURCE = "independent in-house signals"


def _call(score: float) -> str:
    """A signal's own call, on the verdict's risk bands."""
    return "BUY" if score < 35 else ("CAUTION" if score < 65 else "AVOID")


def _signal(name: str, score, detail: str, status: str = "ok") -> dict:
    return {
        "name": name,
        "status": status,
        "score": None if score is None else round(score),
        "call": None if score is None else _call(score),
        "detail": detail,
    }


# --- independent signal 1: liquidity exit-depth --------------------------------

def liquidity_signal(pair: dict) -> dict:
    """Liquidity depth on its own tiers, plus a churn adjustment when
    24h volume overwhelms the book. Separate code path from the main
    engine's liquidity signal (different tiers, different formula)."""
    liq = _num((pair.get("liquidity") or {}).get("usd"))
    vol24 = _num((pair.get("volume") or {}).get("h24"))
    if liq <= 0:
        return _signal(
            "Liquidity exit-depth",
            95,
            "No measurable liquidity — there is no exit at any size.",
        )
    if liq < 5_000:
        score = 90
    elif liq < 25_000:
        score = 70
    elif liq < 100_000:
        score = 45
    elif liq < 500_000:
        score = 20
    else:
        score = 8
    detail = f"${liq:,.0f} in liquidity on the deepest pair."
    if vol24 > liq * 5:
        score = min(100, score + 15)
        detail += (
            f" 24h volume (${vol24:,.0f}) is over 5x the book — churn "
            "overwhelms the available exit depth."
        )
    return _signal("Liquidity exit-depth", score, detail)


# --- independent signal 2: trader flow ------------------------------------------

def flow_signal(pair: dict) -> dict:
    """Sell share and transaction breadth combined on their own
    weights (0.7 / 0.3) — a separate aggregation from the main
    engine's sell-pressure and breadth signals."""
    txns = (pair.get("txns") or {}).get("h24") or {}
    buys, sells = int(txns.get("buys") or 0), int(txns.get("sells") or 0)
    total = buys + sells
    if total == 0:
        return _signal(
            "Trader flow",
            50,
            "No recorded buys or sells in 24h — no flow to read.",
        )
    sell_share = sells / total
    share_score = sell_share * 90
    breadth_score = 70 if total < 20 else (40 if total < 100 else 10)
    score = 0.7 * share_score + 0.3 * breadth_score
    detail = (
        f"{sell_share:.0%} of {total} 24h transactions are sells; "
        f"breadth component scores {breadth_score}."
    )
    return _signal("Trader flow", score, detail)


# --- independent signal 3: contract risk (Base chain read) ----------------------

def contract_signal_from_reads(address: str, *, code, sanctions: dict) -> dict:
    """Pure shaping of the contract leg from its two reads, so the
    scoring is testable offline: the OFAC exact-match result for the
    token contract address, and the eth_getCode result."""
    if sanctions.get("status") == "matched":
        return _signal(
            "Contract risk",
            100,
            "Token contract address appears verbatim on the OFAC SDN "
            "digital-currency snapshot.",
        )
    if code is None or code in ("0x", "0x0"):
        return _signal(
            "Contract risk",
            90,
            "No contract bytecode at this address on Base — the address "
            "is not a deployed token contract there.",
        )
    size = (len(code) - 2) // 2
    detail = (
        f"Contract bytecode present on Base ({size} bytes); the token "
        "contract address does not appear in the bundled OFAC SDN "
        "snapshot. Not checked: contract source, honeypot simulation, "
        "holder concentration."
    )
    if sanctions.get("status") == "unknown":
        detail = (
            f"Contract bytecode present on Base ({size} bytes); the "
            "sanctions snapshot was unavailable, so that screen did not "
            "run. Not checked: contract source, honeypot simulation, "
            "holder concentration."
        )
    return _signal("Contract risk", 15, detail)


def _unknown_contract_signal(detail: str) -> dict:
    return _signal("Contract risk", None, detail, status="unknown")


async def contract_risk_signal(address: str, chain: str = "base") -> dict:
    """The contract leg's live reads. Never raises: any upstream
    failure degrades the leg to status "unknown"."""
    if chain.lower() != "base":
        return _unknown_contract_signal(
            "Contract chain reads are Base-only; this token is not on "
            "Base, so the contract leg was not evaluated."
        )
    sanctions = sanctions_check(address)
    try:
        from .config import load_settings

        s = load_settings()
        async with httpx.AsyncClient(timeout=s.fetch_timeout_s) as client:
            rpc = Rpc(client, s.base_rpc_url)
            code = await rpc.call("eth_getCode", [address, "latest"])
    except Exception as e:  # noqa: BLE001 — leg degrades, never raises
        return _unknown_contract_signal(
            f"Contract leg could not be evaluated: Base chain read failed ({e})."
        )
    if not isinstance(code, str):
        return _unknown_contract_signal(
            "Contract leg could not be evaluated: Base chain read "
            "returned an unexpected shape."
        )
    return contract_signal_from_reads(address, code=code, sanctions=sanctions)


# --- consensus -------------------------------------------------------------------

def build_consensus(pair: dict, main_verdict: str, contract: dict) -> dict:
    """Assemble the consensus block: the independent signals, each
    with its own call, and the agreement summary against the main
    verdict. Unknown signals are excluded from the count, never
    counted as agreeing or disagreeing."""
    signals = [liquidity_signal(pair), flow_signal(pair), contract]
    evaluated = [s for s in signals if s.get("status") == "ok" and s.get("call")]
    target = _VERDICT_TO_CALL.get(main_verdict)
    agree = sum(1 for s in evaluated if s["call"] == target)
    return {
        "source": CONSENSUS_SOURCE,
        "signals": signals,
        "agree_count": agree,
        "evaluated_count": len(evaluated),
        "summary": (
            f"{agree} of {len(evaluated)} independent in-house signals "
            f"agree with the verdict"
        ),
    }


async def run_second_opinion(address: str, chain: str = "base") -> dict:
    """The standard verdict (same engine, same pair) plus the
    consensus block. Raises TokenNotFound when the token has no
    market pair at all (the /v1/verdict 404 contract)."""
    pair = await fetch_token_data(address, chain)
    base_token = pair.get("baseToken") or {}
    symbol = base_token.get("symbol", "???")
    name = base_token.get("name", "Unknown")
    signals = compute_signals(pair)
    score, verdict = score_signals(signals)
    score, verdict = apply_dead_market_guard(score, verdict, pair)
    contract = await contract_risk_signal(address, chain)
    return {
        "token": {"address": address, "symbol": symbol, "name": name, "chain": chain},
        "verdict": verdict,
        "score": score,
        "signals": signals,
        "take": write_take(symbol, name, pair, signals, score, verdict),
        "market": {
            "price_usd": pair.get("priceUsd"),
            "liquidity_usd": (pair.get("liquidity") or {}).get("usd"),
            "volume_24h_usd": (pair.get("volume") or {}).get("h24"),
            "price_change_24h_pct": (pair.get("priceChange") or {}).get("h24"),
            "txns_24h": ((pair.get("txns") or {}).get("h24") or {}),
            "dex": pair.get("dexId"),
            "pair_url": pair.get("url"),
        },
        "consensus": build_consensus(pair, verdict, contract),
    }
