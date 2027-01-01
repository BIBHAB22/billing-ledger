"""Payments against the external provider: exactly-once effect.

"Call the provider exactly once" cannot be guaranteed over a network that can
time out after the provider has taken the money (see DECISIONS.md). What this
guarantees instead:
  * One payment = one provider idempotency key (the payment id), stored before
    the first call. The provider never charges a key twice.
  * The payment is marked 'submitted' in its own committed transaction before
    the call. A later attempt that finds it submitted (timeout, crash) first
    asks the provider for that key, and only calls charge again if the
    provider has no record of it. So a second call happens only when the first
    provably did not create a charge.
  * The outcome is applied once, whichever arrives first: the API response, the
    lookup, or a notification. Final states never change, so a late or
    duplicated notification cannot undo anything. The ledger posting uses key
    payment:<id>, so money is recorded at most once.
"""
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg import AsyncConnection

from ..db import tenant_tx
from ..domain.ledger import Posting
from . import ledger
from .provider_client import ProviderClient, ProviderTimeout, ProviderUnavailable

FINAL = ("succeeded", "failed")


class PaymentError(Exception):
    pass


class RetryLater(Exception):
    """The outcome is not known yet; the job retries with backoff."""


async def create(conn: AsyncConnection, tenant_id, invoice_id: UUID, amount: Decimal | None, client_key: str) -> tuple[dict, bool]:
    existing = await (await conn.execute(
        "SELECT * FROM payments WHERE tenant_id = %s AND idempotency_key = %s", (tenant_id, client_key))).fetchone()
    if existing:
        return existing, False
    # Serialise payments for one invoice so two requests cannot both pay the outstanding amount.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"invoice:{invoice_id}",))
    existing = await (await conn.execute(
        "SELECT * FROM payments WHERE tenant_id = %s AND idempotency_key = %s", (tenant_id, client_key))).fetchone()
    if existing:
        return existing, False
    inv = await (await conn.execute("SELECT id, total, currency FROM invoices WHERE id = %s", (invoice_id,))).fetchone()
    if inv is None:
        raise LookupError("invoice not found")
    taken = (await (await conn.execute(
        "SELECT coalesce(sum(amount), 0) AS s FROM payments WHERE invoice_id = %s AND status <> 'failed'",
        (invoice_id,))).fetchone())["s"]
    outstanding = inv["total"] - taken
    amount = outstanding if amount is None else amount
    if amount <= 0 or amount > outstanding:
        raise PaymentError(f"amount {amount} not allowed: outstanding is {outstanding}")
    pid = uuid4()
    row = await (await conn.execute(
        """INSERT INTO payments (id, tenant_id, invoice_id, amount, currency, idempotency_key)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
        (pid, tenant_id, invoice_id, amount, inv["currency"], client_key))).fetchone()
    await conn.execute("INSERT INTO jobs (tenant_id, kind, dedupe_key, payload) VALUES (%s, 'payment.submit', %s, %s)",
                       (tenant_id, f"pay:{pid}", f'{{"payment_id": "{pid}"}}'))
    return row, True


async def submit(tenant_id: UUID, payment_id: UUID, client: ProviderClient) -> str:
    async with tenant_tx(tenant_id) as conn:
        p = await (await conn.execute("SELECT * FROM payments WHERE id = %s FOR UPDATE", (payment_id,))).fetchone()
        if p is None:
            raise LookupError(f"payment {payment_id} not found")
        if p["status"] in FINAL:
            return p["status"]
        maybe_sent = p["status"] in ("submitted", "unknown")
        await conn.execute("UPDATE payments SET status = 'submitted', attempts = attempts + 1, "
                           "version = version + 1, updated_at = now() WHERE id = %s", (payment_id,))
    key = str(payment_id)
    try:
        charge = await client.find(str(tenant_id), key) if maybe_sent else None
        if charge is None:
            charge = await client.charge(str(tenant_id), key, str(p["invoice_id"]), str(p["amount"]), p["currency"])
    except ProviderTimeout as e:
        await _note(tenant_id, payment_id, "unknown", str(e))
        raise RetryLater(str(e))
    except ProviderUnavailable as e:
        await _note(tenant_id, payment_id, None, str(e))
        raise RetryLater(str(e))
    async with tenant_tx(tenant_id) as conn:
        return await apply(conn, tenant_id, payment_id, charge)


async def _note(tenant_id, payment_id, status: str | None, error: str) -> None:
    async with tenant_tx(tenant_id) as conn:
        await conn.execute(
            """UPDATE payments SET status = coalesce(%s, status), last_error = %s, version = version + 1,
                      updated_at = now() WHERE id = %s AND status NOT IN ('succeeded', 'failed')""",
            (status, error[:500], payment_id))


async def apply(conn: AsyncConnection, tenant_id, payment_id: UUID, charge: dict) -> str:
    """Apply a final provider answer. Safe to call any number of times, from any source."""
    p = await (await conn.execute("SELECT * FROM payments WHERE id = %s FOR UPDATE", (payment_id,))).fetchone()
    if p is None:
        return "unknown_payment"
    if charge["status"] not in FINAL:
        return p["status"]
    if p["status"] in FINAL:
        if p["status"] != charge["status"]:
            await conn.execute("UPDATE payments SET last_error = %s WHERE id = %s",
                               (f"provider now reports {charge['status']} after {p['status']}", payment_id))
        return p["status"]
    if Decimal(charge["amount"]) != p["amount"]:
        await conn.execute("UPDATE payments SET status = 'unknown', last_error = %s, version = version + 1 WHERE id = %s",
                           (f"provider amount {charge['amount']} != {p['amount']}", payment_id))
        return "unknown"
    await conn.execute(
        """UPDATE payments SET status = %s, provider_charge_id = %s, last_error = NULL, version = version + 1,
                  updated_at = now() WHERE id = %s""", (charge["status"], charge["id"], payment_id))
    if charge["status"] == "succeeded":
        inv = await (await conn.execute("SELECT customer_id FROM invoices WHERE id = %s", (p["invoice_id"],))).fetchone()
        captured = datetime.fromtimestamp(float(charge["created_at"]), timezone.utc).date()
        await ledger.post(conn, tenant_id, idempotency_key=f"payment:{payment_id}", kind="payment",
                          effective_date=captured,   # when the money moved, even if we learn it later
                          postings=[Posting("CASH", None, p["amount"]),
                                    Posting("AR", str(inv["customer_id"]), -p["amount"])],
                          ref_type="payment", ref_id=str(payment_id), memo={"charge": charge["id"]})
    return charge["status"]


async def on_notification(conn: AsyncConnection, tenant_id, event: dict) -> str:
    """Provider notification. Duplicates are ignored by event id; only final
    events change anything, so delivery order does not matter."""
    charge = event["charge"]
    try:
        payment_id = UUID(charge["idempotency_key"])
    except ValueError:
        payment_id = None
    import json
    stored = await (await conn.execute(
        """INSERT INTO provider_notifications (provider_event_id, tenant_id, payment_id, charge_id, event_type,
               event_seq, payload) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
           ON CONFLICT (provider_event_id) DO NOTHING RETURNING provider_event_id""",
        (event["id"], tenant_id, payment_id, charge["id"], event["type"], event["seq"], json.dumps(event)))).fetchone()
    if stored is None:
        return "duplicate"
    if payment_id is None:
        return "unknown_payment"
    result = await apply(conn, tenant_id, payment_id, charge)
    await conn.execute("UPDATE provider_notifications SET applied = true WHERE provider_event_id = %s", (event["id"],))
    return result
