"""x402scan ownership proofs: ops payTo appended, history kept."""
from eth_account import Account
from eth_account.messages import encode_defunct

from app.discovery import OWNERSHIP_PROOFS

OPS = "0xb33552AD6a8Db13Da464674C40b90A82f80C79D5"
ORIGINS = [
    "https://token-verdict-production.up.railway.app",
    "https://token-verdict.verdictrow.com",
]

def test_ops_proof_for_each_origin_and_old_proof_kept():
    assert len(OWNERSHIP_PROOFS) >= 3  # historical proof is never removed
    for origin in ORIGINS:
        recovered = set()
        for sig in OWNERSHIP_PROOFS:
            try:
                recovered.add(Account.recover_message(encode_defunct(text=origin), signature=sig).lower())
            except Exception:
                pass
        assert OPS.lower() in recovered, origin
