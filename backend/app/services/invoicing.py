"""Issuing invoices: gapless numbering, lines, drill-down links and the ledger
posting, all in the caller's single tenant transaction.

Gapless numbers: the per-(tenant, financial year) counter row is incremented
with one UPSERT in the same transaction that inserts the invoice. The row lock
serialises concurrent issuers for that tenant and year; if anything later in
the transaction fails, the increment rolls back with it, so no number is ever
skipped or reused. Lock order: invoice_counters, then ledger_heads.
"""
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg import AsyncConnection, errors

from ..domain.ledger import Posting
from ..domain.money import allocate, mul
from . import ledger


@dataclass
class LineIn:
    description: str
    quantity: Decimal
    unit_price: Decimal
    kind: str = "manual"                 # usage | adjustment | manual
    meter: str | None = None
    price_version_id: str | None = None
    tier_index: int | None = None
    service_month: date | None = None
    exact_amount: Decimal | None = None  # defaults to quantity x unit_price
    usage: dict[tuple[str, int], Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class Issued:
    id: UUID
    number: int
    fy: int
    total: Decimal
    created: bool


def financial_year(day: date, fy_start_month: int) -> int:
    """Labelled by the calendar year in which the financial year starts."""
    return day.year if day.month >= fy_start_month else day.year - 1


async def issue(conn: AsyncConnection, tenant, *, customer_id: UUID, lines: list[LineIn],
                request_key: str, currency: str, fy_start_month: int, kind: str = "invoice",
                period_month: date | None = None, close_run_id: UUID | None = None,
                effective_date: date | None = None) -> Issued:
    found = await _existing(conn, tenant, request_key)
    if found:
        return found

    exact = [l.exact_amount if l.exact_amount is not None else mul(l.quantity, l.unit_price) for l in lines]
    amounts, total = allocate(exact)

    now: datetime = (await (await conn.execute("SELECT clock_timestamp() AS t")).fetchone())["t"]
    fy = financial_year(now.date(), fy_start_month)
    number = (await (await conn.execute(
        """INSERT INTO invoice_counters (tenant_id, fy, last_number) VALUES (%s, %s, 1)
           ON CONFLICT (tenant_id, fy) DO UPDATE SET last_number = invoice_counters.last_number + 1
           RETURNING last_number""", (tenant, fy))).fetchone())["last_number"]

    invoice_id = uuid4()
    try:
        async with conn.transaction():   # savepoint: a duplicate key must not poison the outer tx
            await conn.execute(
                """INSERT INTO invoices (id, tenant_id, customer_id, fy, number, kind, period_month,
                       currency, total, issued_at, request_key, close_run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (invoice_id, tenant, customer_id, fy, number, kind, period_month, currency, total, now,
                 request_key, close_run_id))
    except errors.UniqueViolation:
        # Another request with the same key won the race. Our counter increment
        # is still pending in this transaction, so the caller must roll back.
        raise DuplicateRequest(request_key)

    async with conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO invoice_lines (invoice_id, line_no, tenant_id, description, meter, price_version_id,
                   tier_index, quantity, unit_price, exact_amount, amount, service_month, kind)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(invoice_id, n, tenant, l.description, l.meter, l.price_version_id, l.tier_index, l.quantity,
              l.unit_price, x, a, l.service_month, l.kind)
             for n, (l, x, a) in enumerate(zip(lines, exact, amounts), start=1)])
        usage_rows = [(invoice_id, n, tenant, ev, rev, q, l.service_month or period_month)
                      for n, l in enumerate(lines, start=1) for (ev, rev), q in l.usage.items()]
        if usage_rows:
            await cur.executemany(
                """INSERT INTO invoice_line_usage (invoice_id, line_no, tenant_id, event_id, revision,
                       quantity, original_month) VALUES (%s, %s, %s, %s, %s, %s, %s)""", usage_rows)

    if total != 0:
        await ledger.post(conn, tenant, idempotency_key=f"invoice:{invoice_id}", kind=kind,
                          effective_date=effective_date or now.date(),
                          postings=[Posting("AR", str(customer_id), total), Posting("REVENUE", None, -total)],
                          ref_type="invoice", ref_id=str(invoice_id),
                          memo={"number": f"{fy}-{number}"})
    return Issued(invoice_id, number, fy, total, True)


class DuplicateRequest(Exception):
    pass


async def _existing(conn: AsyncConnection, tenant, request_key: str) -> Issued | None:
    row = await (await conn.execute(
        "SELECT id, number, fy, total FROM invoices WHERE tenant_id = %s AND request_key = %s",
        (tenant, request_key))).fetchone()
    return Issued(row["id"], row["number"], row["fy"], row["total"], False) if row else None


async def lookup(conn: AsyncConnection, tenant, request_key: str) -> Issued | None:
    return await _existing(conn, tenant, request_key)
