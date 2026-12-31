"""Canonical form and hash of a ledger transaction. Pure functions.

hash_n = sha256(hash_{n-1} || canonical_json(transaction_n with its entries))

Changing any field of any entry changes its transaction's hash and breaks every
later link. Removing a transaction leaves a gap in the per-tenant sequence.
Removing the newest transactions is caught by comparing with the stored head
and with anchors written outside the database (see services/anchors.py).
"""
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

from .money import CENT, money_str

GENESIS = b"\x00" * 32


@dataclass(frozen=True)
class Posting:
    account: str              # AR, REVENUE, CASH, CUSTOMER_CREDIT, ADJUSTMENTS, SUSPENSE
    customer_id: str | None
    amount: Decimal           # debit > 0, credit < 0


def check_balanced(postings: list[Posting]) -> None:
    if len(postings) < 2:
        raise ValueError("a ledger transaction needs at least two postings")
    for p in postings:
        if p.amount == 0 or p.amount != p.amount.quantize(CENT):
            raise ValueError(f"posting amount must be non-zero whole cents: {p.amount}")
    if sum((p.amount for p in postings), Decimal(0)) != 0:
        raise ValueError("debits and credits do not balance")


def canonical(*, tenant_id: str, seq: int, txn_id: str, idempotency_key: str, kind: str,
              effective_date: date, recorded_at: datetime, ref_type: str | None,
              ref_id: str | None, memo: dict, postings: list[Posting]) -> bytes:
    if any(not isinstance(v, str) for v in memo.values()):
        raise ValueError("memo values must be strings so they hash identically after a round trip")
    doc = {
        "tenant_id": str(tenant_id), "seq": seq, "id": str(txn_id), "key": idempotency_key,
        "kind": kind, "effective_date": effective_date.isoformat(),
        "recorded_at": recorded_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "ref_type": ref_type, "ref_id": ref_id, "memo": memo,
        "entries": [[p.account, str(p.customer_id) if p.customer_id else None, money_str(p.amount)]
                    for p in postings],
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


def chain_hash(prev_hash: bytes, canonical_bytes: bytes) -> bytes:
    return hashlib.sha256(prev_hash + canonical_bytes).digest()
