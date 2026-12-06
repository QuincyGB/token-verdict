"""Verdict Watch: POST /v1/verdict-watch ($0.03).

The counterparty-watch pattern (StallRow) applied to token verdicts:
each call computes the token's verdict (app/verdict.py analyze),
snapshots the score + the component signals, stores the snapshot, and
returns the DELTA against the previous stored snapshot for that
token — score movement, verdict-band change, per-signal score
changes, and signals that newly crossed into (or out of) flagged
territory (signal score >= 50, the threshold write_take treats as a
flag). The first call for a token stores the baseline and says so
(status "baseline_established", delta null). Later calls still carry
the full current verdict under "current" — the delta is the product,
the current verdict is the evidence behind it.

Store design: one sqlite table, `verdict_snapshots`, in this
service's own store file. Path resolution mirrors app/ledger.py /
app/nudge.py discipline — VERDICT_WATCH_PATH wins; else a mounted
/data volume; else a local file (ephemeral across redeploys, and the
path itself says so). One row per (chain, address); each call
atomically replaces the row with the new snapshot after the delta is
computed. No history is kept beyond the previous snapshot — the
delta IS the product.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from .verdict import analyze

VOLUME_MOUNT_PATH = "/data"
WATCH_FILENAME = "verdict-watch.db"

_isdir = os.path.isdir
_ismount = os.path.ismount
_writable = os.access

# Signal score at/above which a component signal counts as a risk
# flag — the same threshold verdict.write_take uses for its flags.
FLAG_THRESHOLD = 50


def resolve_watch_path() -> str:
    explicit = os.environ.get("VERDICT_WATCH_PATH", "").strip()
    if explicit:
        return explicit
    if (
        _isdir(VOLUME_MOUNT_PATH)
        and _ismount(VOLUME_MOUNT_PATH)
        and _writable(VOLUME_MOUNT_PATH, os.W_OK)
    ):
        return os.path.join(VOLUME_MOUNT_PATH, WATCH_FILENAME)
    return WATCH_FILENAME


def _key(address: str, chain: str) -> str:
    return f"{chain.lower()}:{address.lower()}"


class VerdictWatchStore:
    def __init__(self, path: str):
        self._path = path
        self._lock = threading.Lock()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS verdict_snapshots (
                    token_key TEXT PRIMARY KEY,
                    snapshot TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def get(self, address: str, chain: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT snapshot FROM verdict_snapshots WHERE token_key = ?",
                (_key(address, chain),),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError:
            return None

    def put(self, address: str, chain: str, snapshot: dict) -> None:
        updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()))
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO verdict_snapshots (token_key, snapshot, updated_at)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(token_key) DO UPDATE SET snapshot = excluded.snapshot,"
                " updated_at = excluded.updated_at",
                (_key(address, chain), json.dumps(snapshot), updated),
            )


def snapshot_of(result: dict) -> dict:
    """The stored/comparable slice of a verdict: score, band, the
    component signals (name/score/weight), and the headline market
    figures the delta reports movement on."""
    market = result.get("market") or {}
    return {
        "token": result.get("token"),
        "verdict": result.get("verdict"),
        "score": result.get("score"),
        "signals": [
            {"name": s.get("name"), "score": s.get("score"), "weight": s.get("weight")}
            for s in (result.get("signals") or [])
        ],
        "market": {
            "price_usd": market.get("price_usd"),
            "liquidity_usd": market.get("liquidity_usd"),
            "volume_24h_usd": market.get("volume_24h_usd"),
            "price_change_24h_pct": market.get("price_change_24h_pct"),
        },
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time())),
    }


def _num(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def compute_delta(previous: dict, current: dict) -> dict:
    """Crisp, machine-readable diff between two verdict snapshots."""
    prev_score = _num(previous.get("score"))
    curr_score = _num(current.get("score"))
    score_delta = (
        round(curr_score - prev_score, 1)
        if prev_score is not None and curr_score is not None
        else None
    )

    prev_signals = {s["name"]: s.get("score") for s in (previous.get("signals") or [])}
    curr_signals = {s["name"]: s.get("score") for s in (current.get("signals") or [])}
    signals_changed = []
    for name in sorted(set(prev_signals) | set(curr_signals)):
        if prev_signals.get(name) != curr_signals.get(name):
            signals_changed.append(
                {
                    "name": name,
                    "previous_score": prev_signals.get(name),
                    "current_score": curr_signals.get(name),
                }
            )
    newly_flagged = sorted(
        name
        for name, score in curr_signals.items()
        if score is not None
        and score >= FLAG_THRESHOLD
        and (prev_signals.get(name) is None or prev_signals[name] < FLAG_THRESHOLD)
    )
    no_longer_flagged = sorted(
        name
        for name, score in prev_signals.items()
        if score is not None
        and score >= FLAG_THRESHOLD
        and (curr_signals.get(name) is None or curr_signals[name] < FLAG_THRESHOLD)
    )

    market_changes = {}
    for field in ("price_usd", "liquidity_usd", "volume_24h_usd", "price_change_24h_pct"):
        prev_v = (previous.get("market") or {}).get(field)
        curr_v = (current.get("market") or {}).get(field)
        if prev_v != curr_v:
            market_changes[field] = {"previous": prev_v, "current": curr_v}

    verdict_changed = previous.get("verdict") != current.get("verdict")
    return {
        "changed": bool(
            verdict_changed or score_delta or signals_changed or market_changes
        ),
        "score": {
            "previous": prev_score,
            "current": curr_score,
            "delta": score_delta,
            "direction": (
                "riskier"
                if (score_delta or 0) > 0
                else ("safer" if (score_delta or 0) < 0 else "unchanged")
            ),
        },
        "verdict_changed": verdict_changed,
        "previous_verdict": previous.get("verdict"),
        "current_verdict": current.get("verdict"),
        "signals_changed": signals_changed,
        "new_risk_signals": newly_flagged,
        "cleared_risk_signals": no_longer_flagged,
        "market_changes": market_changes,
        "previous_generated_at": previous.get("generated_at"),
        "current_generated_at": current.get("generated_at"),
    }


async def run_watch(store: VerdictWatchStore, address: str, chain: str = "base") -> dict:
    """Compute the current verdict, diff it against the stored
    baseline for this token, store the new snapshot, and return the
    watch response (without the paid-delivery upgrades — the handler
    attaches those)."""
    result = await analyze(address, chain)
    current = snapshot_of(result)
    previous = store.get(address, chain)
    store.put(address, chain, current)
    token = result.get("token") or {"address": address, "chain": chain}
    if previous is None:
        return {
            "token": token,
            "status": "baseline_established",
            "delta": None,
            "current": result,
            "note": (
                "First watch call for this token: the current verdict "
                "was stored as the baseline. Buy again later to receive "
                "the delta against it."
            ),
        }
    return {
        "token": token,
        "status": "delta",
        "delta": compute_delta(previous, current),
        "current": result,
        "note": (
            "Delta is computed against the previous stored snapshot "
            "for this token (one snapshot kept per token+chain; the "
            "new snapshot replaces it). 'current' is the full verdict "
            "this call computed."
        ),
    }
