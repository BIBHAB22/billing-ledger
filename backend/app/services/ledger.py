"""Posting to and reading from the ledger.

Transaction boundary: `post` must be called inside the caller's tenant
transaction, so a ledger entry commits or rolls back together with the
invoice, payment or adjustment it records. Lock order everywhere is
invoice_counters -> ledger_heads, which rules out deadlocks between the two.
"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg import AsyncConnection

from ..domain.ledger import GENESIS, Posting, canonical, chain_hash, check_balanced


@dataclass(frozen=True)
class Posted:
    txn_id: UUID
    seq: int
    recorded_at: datetime
    created: bool          # False when the idempotency key had already been posted


async def account_id(conn: AsyncConnection, tenant_id, code: str, customer_id) -> int:
    row = await (await conn.execute(
        """INSERT INTO accounts (tenant_id, code, customer_id) VALUES (%s, %s, %s)
           ON CONFLICT (tenant_id, code, customer_id) DO NOTHING RETURNING id""",
        (tenant_id, code, customer_id))).fetchone()
    if row:
        return row["id"]
    row = await (await conn.execute(
        "SELECT id FROM accounts WHERE tenant_id = %s AND code = %s AND customer_id IS NOT DISTINCT FROM %s",
        (tenant_id, code, customer_id))).fetchone()
    return row["id"]


async def post(conn: AsyncConnection, tenant_id, *, idempotency_key: str, kind: str,
               effective_date: date, postings: list[Posting], ref_type: str | None = None,
               ref_id: str | None = None, memo: dict | None = None) -> Posted:
    check_balanced(postings)
    memo = memo or {}
    tenant_id = str(tenant_id)
    await conn.execute(
        "INSERT INTO ledger_heads (tenant_id, seq, hash) VALUES (%s, 0, %s) ON CONFLICT DO NOTHING",
        (tenant_id, GENESIS))
    head = await (await conn.execute(
        "SELECT seq, hash FROM ledger_heads WHERE tenant_id = %s FOR UPDATE", (tenant_id,))).fetchone()

    existing = await (await conn.execute(
        "SELECT id, seq, recorded_at FROM ledger_transactions WHERE tenant_id = %s AND idempotency_key = %s",
        (tenant_id, idempotency_key))).fetchone()
    if existing:
        return Posted(existing["id"], existing["seq"], existing["recorded_at"], False)

    # Taken after the head lock, so recorded_at never goes backwards within a tenant.
    recorded_at = (await (await conn.execute("SELECT clock_timestamp() AS t")).fetchone())["t"]
    seq = head["seq"] + 1
    txn_id = uuid4()
    digest = chain_hash(bytes(head["hash"]), canonical(
        tenant_id=tenant_id, seq=seq, txn_id=str(txn_id), idempotency_key=idempotency_key, kind=kind,
        effective_date=effective_date, recorded_at=recorded_at, ref_type=ref_type, ref_id=ref_id,
        memo=memo, postings=postings))

    await conn.execute(
        """INSERT INTO ledger_transactions (tenant_id, seq, id, idempotency_key, kind, effective_date,
               recorded_at, ref_type, ref_id, memo, prev_hash, hash)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)""",
        (tenant_id, seq, txn_id, idempotency_key, kind, effective_date, recorded_at,
         ref_type, ref_id, _json(memo), bytes(head["hash"]), digest))
    rows = []
    for line_no, p in enumerate(postings, start=1):
        acct = await account_id(conn, tenant_id, p.account, p.customer_id)
        rows.append((tenant_id, seq, line_no, acct, p.amount, effective_date, recorded_at))
    async with conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO ledger_entries (tenant_id, txn_seq, line_no, account_id, amount,
                   effective_date, recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s)""", rows)
    await conn.execute("UPDATE ledger_heads SET seq = %s, hash = %s WHERE tenant_id = %s",
                       (seq, digest, tenant_id))
    return Posted(txn_id, seq, recorded_at, True)


def _json(d: dict) -> str:
    import json
    return json.dumps(d, sort_keys=True)


async def balance(conn: AsyncConnection, tenant_id, code: str, customer_id, on_date: date,
                  as_of: datetime | None = None) -> Decimal:
    """Balance of an account on `on_date` (valid time) as the system knew it at
    `as_of` (transaction time; None = now). Debit-positive."""
    row = await (await conn.execute(
        """SELECT coalesce(sum(e.amount), 0) AS bal
             FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
            WHERE a.tenant_id = %s AND a.code = %s AND a.customer_id IS NOT DISTINCT FROM %s
              AND e.effective_date <= %s
              AND (%s::timestamptz IS NULL OR e.recorded_at <= %s::timestamptz)""",
        (tenant_id, code, customer_id, on_date, as_of, as_of))).fetchone()
    return row["bal"]
