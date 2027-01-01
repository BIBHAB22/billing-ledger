"""Posting to and reading from the ledger.

Transaction boundary: `post` must be called inside the caller's tenant
transaction, so a ledger entry commits or rolls back together with the
invoice, payment or adjustment it records. Lock order everywhere is
invoice_counters -> ledger_heads, which rules out deadlocks between the two.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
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


async def find_account(conn: AsyncConnection, tenant_id, code: str, customer_id) -> int | None:
    # Two exact predicates instead of "customer_id IS NOT DISTINCT FROM %s":
    # that form cannot use the unique index and scanned every account row.
    if customer_id is None:
        row = await (await conn.execute(
            "SELECT id FROM accounts WHERE tenant_id = %s AND code = %s AND customer_id IS NULL",
            (tenant_id, code))).fetchone()
    else:
        row = await (await conn.execute(
            "SELECT id FROM accounts WHERE tenant_id = %s AND code = %s AND customer_id = %s",
            (tenant_id, code, customer_id))).fetchone()
    return row["id"] if row else None


async def balance(conn: AsyncConnection, tenant_id, code: str, customer_id, on_date: date,
                  as_of: datetime | None = None) -> Decimal:
    """Balance of an account on `on_date` (valid time) as the system knew it at
    `as_of` (transaction time; None = now). Debit-positive.

    Per-customer accounts hold a few hundred entries and are summed directly.
    Tenant-wide accounts use sealed monthly rollups (services/rollups.py):

      rollups recorded before B, effective before the month of on_date
    + entries effective from the start of that month up to on_date
    + entries effective before that month, recorded from B up to as_of

    B is the end of the sealed months, never later than the start of as_of's
    month. Each part covers a disjoint set of entries and together they cover
    exactly "effective <= on_date and recorded <= as_of". With nothing sealed,
    B is minus infinity and this is the plain sum.
    """
    acct = await find_account(conn, tenant_id, code, customer_id)
    if acct is None:
        return Decimal(0)
    bm = None                                       # first month not covered by rollups
    if customer_id is None:
        sealed = (await (await conn.execute(
            "SELECT max(recorded_month) AS m FROM ledger_rollup_months WHERE tenant_id = %s",
            (tenant_id,))).fetchone())["m"]
        if sealed is not None:
            bm = _next_month(sealed)
            if as_of is not None:
                bm = min(bm, as_of.astimezone(timezone.utc).date().replace(day=1))
    ms = on_date.replace(day=1)
    bound = datetime.combine(bm, datetime.min.time(), timezone.utc) if bm else None
    upto = as_of if as_of is not None else datetime.max.replace(tzinfo=timezone.utc)
    row = await (await conn.execute(
        """SELECT
             coalesce((SELECT sum(amount) FROM ledger_rollups
                        WHERE account_id = %(a)s AND recorded_month < %(bm)s AND effective_month < %(ms)s), 0)
           + coalesce((SELECT sum(amount) FROM ledger_entries
                        WHERE account_id = %(a)s AND effective_date >= %(ms)s AND effective_date <= %(on)s
                          AND recorded_at <= %(upto)s), 0)
           + coalesce((SELECT sum(amount) FROM ledger_entries
                        WHERE account_id = %(a)s AND effective_date < %(ms)s
                          AND recorded_at >= %(bound)s AND recorded_at <= %(upto)s), 0) AS bal""",
        {"a": acct, "bm": bm, "ms": ms, "on": on_date, "upto": upto,
         "bound": bound or datetime.min.replace(tzinfo=timezone.utc)})).fetchone()
    return row["bal"]


def _next_month(d: date) -> date:
    return date(d.year + d.month // 12, d.month % 12 + 1, 1)
