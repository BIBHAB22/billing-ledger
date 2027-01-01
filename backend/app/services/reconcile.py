"""Reconcile our payments with the provider's charges, and explain every difference.

Each payment and each provider charge lands in exactly one category. Categories
marked severity "error" mean money is wrong somewhere and need a person;
"pending" ones resolve on their own (the submit job is still retrying); "info"
items are correct but worth seeing (e.g. a key that was called twice).
"""
from collections import Counter
from decimal import Decimal
from uuid import UUID

from ..db import tenant_tx
from .provider_client import ProviderClient

EXPLAIN = {
    "matched": ("ok", "Provider and ledger agree.", None),
    "matched_retried": ("info", "Agrees. The provider saw this key more than once (a retry after a timeout "
                        "or error); its idempotency returned the original charge, so the money moved once.", None),
    "awaiting_provider_answer": ("pending", "The provider has a final result but we have not applied it yet: our "
                                 "call timed out or a worker stopped after the charge. The submit job looks the "
                                 "charge up by key and applies it.", "automatic: submit job retries"),
    "not_sent_yet": ("pending", "Queued; the provider has not been called yet.", "automatic: submit job"),
    "never_reached_provider": ("pending", "We tried to submit, but the provider has no charge for this key, so the "
                               "attempt failed before charging. It will be sent again with the same key.",
                               "automatic: submit job retries"),
    "status_mismatch": ("error", "Our final status differs from the provider's.", "investigate; refund or re-charge"),
    "amount_mismatch": ("error", "The provider charged a different amount than we asked for.", "investigate with provider"),
    "missing_at_provider": ("error", "We recorded a successful payment that the provider does not have.",
                            "investigate; reverse the ledger entry"),
    "unknown_charge": ("error", "The provider holds a charge under a key we never issued.", "refund at provider"),
    "ledger_missing": ("error", "Payment succeeded but is not in the ledger.", "investigate"),
}


async def reconcile(tenant_id: UUID, client: ProviderClient) -> dict:
    charges = {c["idempotency_key"]: c for c in await client.list(str(tenant_id))}
    async with tenant_tx(tenant_id, isolation="REPEATABLE READ") as conn:
        payments = await (await conn.execute("SELECT * FROM payments ORDER BY created_at")).fetchall()
        # Look postings up by their idempotency key (unique index), not by kind:
        # a scan by kind read every transaction of the tenant (2.7M at 10M entries).
        posted = Counter(r["ref_id"] for r in await (await conn.execute(
            "SELECT ref_id FROM ledger_transactions WHERE tenant_id = %s AND idempotency_key = ANY(%s)",
            (tenant_id, [f"payment:{p['id']}" for p in payments]))).fetchall())

    items = []

    def add(category: str, p: dict | None, c: dict | None, extra: str = ""):
        severity, why, action = EXPLAIN[category]
        items.append({
            "category": category, "severity": severity, "explanation": why + (f" {extra}" if extra else ""),
            "action": action,
            "payment_id": str(p["id"]) if p else None, "charge_id": c["id"] if c else None,
            "local_status": p["status"] if p else None, "provider_status": c["status"] if c else None,
            "local_amount": str(p["amount"]) if p else None, "provider_amount": c["amount"] if c else None,
            "provider_calls": c["call_count"] if c else 0,
        })

    for p in payments:
        c = charges.pop(str(p["id"]), None)
        status = p["status"]
        if c is None:
            if status == "pending":
                add("not_sent_yet", p, None)
            elif status in ("submitted", "unknown"):
                add("never_reached_provider", p, None)
            elif status == "succeeded":
                add("missing_at_provider", p, None)
            else:
                add("matched", p, None, "Declined before any charge existed.")
            continue
        if Decimal(c["amount"]) != p["amount"]:
            add("amount_mismatch", p, c)
        elif status not in ("succeeded", "failed"):
            add("awaiting_provider_answer", p, c)
        elif status != c["status"]:
            add("status_mismatch", p, c)
        elif status == "succeeded" and posted[str(p["id"])] != 1:
            add("ledger_missing", p, c, f"Posted {posted[str(p['id'])]} times.")
        elif c["call_count"] > 1:
            add("matched_retried", p, c)
        else:
            add("matched", p, c)
    for c in charges.values():
        add("unknown_charge", None, c)

    summary = Counter(i["category"] for i in items)
    return {
        "summary": dict(summary),
        "errors": sum(1 for i in items if i["severity"] == "error"),
        "pending": sum(1 for i in items if i["severity"] == "pending"),
        "differences": [i for i in items if i["category"] != "matched"],
    }
