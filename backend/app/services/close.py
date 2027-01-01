"""Period close: one tenant, one month, while usage keeps arriving.

How it stays correct
--------------------
* Cutoff. Starting a close records cutoff_at once. The close sees exactly the
  usage *received* at or before the cutoff and the prices *recorded* at or
  before it. Everything after the cutoff belongs to the next close. Because the
  inputs are frozen, recalculating a close later gives the same result.
* Runs once. close_runs has UNIQUE (tenant, month); starting a close twice
  returns the existing run.
* Resumes after a crash. Each customer is invoiced in its own transaction that
  also advances the run's progress counter. Invoice request keys are
  "close:<run>:<customer>", so a customer already invoiced before a crash is a
  no-op on replay, even if two workers run the same close at once.
* Late usage, corrections and retroactive prices. For every earlier closed
  month that changed since the previous close (usage received, or a price
  recorded, after the previous cutoff), the customer's month is re-rated with
  today's knowledge and compared with what was billed for it. The difference is
  added to this month's invoice as adjustment lines whose service_month links
  back to the original month. Issued invoices never change.
* Order. Months are closed in order, so every earlier month's billing is final
  when a later month is closed.
"""
import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Awaitable, Callable
from uuid import UUID, uuid4

from psycopg import AsyncConnection

from ..db import tenant_tx
from ..domain.money import add, mul
from ..domain.pricing import PriceVersion, Tier, Usage, latest_revisions, rate
from . import invoicing

log = logging.getLogger("close")


def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def prev_month(d: date) -> date:
    return (d.replace(day=1) - timedelta(days=1)).replace(day=1)


class CloseError(Exception):
    pass


# --------------------------------------------------------------------------
# Starting a close
# --------------------------------------------------------------------------
async def start(conn: AsyncConnection, tenant_id: UUID, month: date) -> dict:
    """Create the close run and its job. Idempotent: a second call returns the same run."""
    month = month_start(month)
    existing = await (await conn.execute(
        "SELECT * FROM close_runs WHERE tenant_id = %s AND month = %s", (tenant_id, month))).fetchone()
    if existing:
        return existing
    now = (await (await conn.execute("SELECT now() AS t")).fetchone())["t"]
    if next_month(month) > now.date():
        raise CloseError(f"{month:%Y-%m} has not ended yet")
    later = await (await conn.execute(
        "SELECT month FROM periods WHERE tenant_id = %s AND month > %s AND status <> 'open' LIMIT 1",
        (tenant_id, month))).fetchone()
    if later:
        raise CloseError(f"{later['month']:%Y-%m} is already closed; months close in order")
    prev = prev_month(month)
    prev_closed = await (await conn.execute(
        "SELECT 1 FROM periods WHERE tenant_id = %s AND month = %s AND status = 'closed'",
        (tenant_id, prev))).fetchone()
    if not prev_closed:
        earlier_usage = await (await conn.execute(
            "SELECT 1 FROM usage_events WHERE tenant_id = %s AND occurred_at < %s LIMIT 1",
            (tenant_id, month))).fetchone()
        if earlier_usage:
            raise CloseError(f"close {prev:%Y-%m} first")

    run_id = uuid4()
    # The cutoff is the start of this transaction: usage committed after it
    # cannot be counted, usage committed before it always is.
    await conn.execute(
        """INSERT INTO periods (tenant_id, month, status, cutoff_at) VALUES (%s, %s, 'closing', %s)
           ON CONFLICT (tenant_id, month) DO UPDATE SET status = 'closing', cutoff_at = EXCLUDED.cutoff_at""",
        (tenant_id, month, now))
    run = await (await conn.execute(
        """INSERT INTO close_runs (id, tenant_id, month, cutoff_at) VALUES (%s, %s, %s, %s) RETURNING *""",
        (run_id, tenant_id, month, now))).fetchone()
    await conn.execute(
        """INSERT INTO jobs (tenant_id, kind, dedupe_key, payload) VALUES (%s, 'close', %s, %s::jsonb)""",
        (tenant_id, f"close:{run_id}", json.dumps({"run_id": str(run_id)})))
    return run


# --------------------------------------------------------------------------
# Computing one customer's invoice for a run (pure given the frozen inputs)
# --------------------------------------------------------------------------
@dataclass
class Context:
    run: dict
    prev_cutoff: datetime | None
    versions: dict[str, list[PriceVersion]]
    currency: str
    fy_start_month: int


async def load_context(conn: AsyncConnection, run: dict) -> Context:
    prev = await (await conn.execute(
        "SELECT cutoff_at FROM periods WHERE tenant_id = %s AND month = %s AND status = 'closed'",
        (run["tenant_id"], prev_month(run["month"])))).fetchone()
    rows = await (await conn.execute(
        "SELECT id, meter, effective_from, recorded_at, tiers FROM price_versions WHERE recorded_at <= %s",
        (run["cutoff_at"],))).fetchall()
    versions: dict[str, list[PriceVersion]] = defaultdict(list)
    for r in rows:
        versions[r["meter"]].append(PriceVersion(
            str(r["id"]), r["effective_from"], r["recorded_at"],
            tuple(Tier(None if t["up_to"] is None else Decimal(t["up_to"]), Decimal(t["unit_price"]))
                  for t in r["tiers"])))
    t = await (await conn.execute("SELECT currency, fy_start_month FROM tenants")).fetchone()
    return Context(run, prev["cutoff_at"] if prev else None, versions, t["currency"].strip(), t["fy_start_month"])


async def customers_for(conn: AsyncConnection, ctx: Context) -> list[UUID]:
    run = ctx.run
    m_start, m_end = run["month"], next_month(run["month"])
    price_changed = ctx.prev_cutoff is not None and await (await conn.execute(
        "SELECT 1 FROM price_versions WHERE recorded_at > %s AND recorded_at <= %s AND effective_from < %s LIMIT 1",
        (ctx.prev_cutoff, run["cutoff_at"], m_start))).fetchone()
    rows = await (await conn.execute(
        """SELECT DISTINCT customer_id FROM usage_events
            WHERE received_at <= %(cut)s AND occurred_at < %(end)s
              AND (occurred_at >= %(start)s
                   OR (%(prev)s::timestamptz IS NOT NULL AND received_at > %(prev)s::timestamptz)
                   OR %(price_changed)s)
            ORDER BY customer_id""",
        {"cut": run["cutoff_at"], "end": m_end, "start": m_start, "prev": ctx.prev_cutoff,
         "price_changed": bool(price_changed)})).fetchall()
    return [r["customer_id"] for r in rows]


async def plan_customer(conn: AsyncConnection, ctx: Context, customer_id: UUID) -> list[invoicing.LineIn]:
    run = ctx.run
    m_start, m_end, cut = run["month"], next_month(run["month"]), run["cutoff_at"]
    rows = await (await conn.execute(
        """SELECT event_id, revision, meter, quantity, occurred_at FROM usage_events
            WHERE customer_id = %s AND occurred_at < %s AND received_at <= %s""",
        (customer_id, m_end, cut))).fetchall()
    by_month_meter: dict[tuple[date, str], list[Usage]] = defaultdict(list)
    usage_rows = latest_revisions([Usage(r["event_id"], r["revision"], r["occurred_at"], r["quantity"]) for r in rows])
    meter_of = {(r["event_id"], r["revision"]): r["meter"] for r in rows}
    for u in usage_rows:
        by_month_meter[(month_start(u.occurred_at.astimezone(timezone.utc).date()), meter_of[(u.event_id, u.revision)])].append(u)

    lines: list[invoicing.LineIn] = []
    # 1. This month's usage.
    for (month, meter), usage in sorted(by_month_meter.items()):
        if month != m_start:
            continue
        for l in rate(meter, usage, ctx.versions.get(meter, []), cut):
            lines.append(invoicing.LineIn(
                description=f"{meter} tier {l.tier_index + 1} @ {l.unit_price}", quantity=l.quantity,
                unit_price=l.unit_price, kind="usage", meter=meter, price_version_id=l.price_version_id,
                tier_index=l.tier_index, service_month=m_start, exact_amount=l.exact_amount, usage=dict(l.usage)))

    # 2. Restate earlier months that changed since the previous close.
    if ctx.prev_cutoff is not None:
        changed = await _changed_months(conn, ctx, customer_id)
        for p in sorted(changed):
            lines.extend(await _restate(conn, ctx, customer_id, p,
                                        {meter: u for (mm, meter), u in by_month_meter.items() if mm == p}))
    return lines


async def _changed_months(conn, ctx: Context, customer_id) -> set[date]:
    run = ctx.run
    rows = await (await conn.execute(
        """SELECT DISTINCT date_trunc('month', occurred_at AT TIME ZONE 'UTC')::date AS m FROM usage_events
            WHERE customer_id = %s AND occurred_at < %s AND received_at > %s AND received_at <= %s""",
        (customer_id, run["month"], ctx.prev_cutoff, run["cutoff_at"]))).fetchall()
    months = {r["m"] for r in rows}
    retro = await (await conn.execute(
        """SELECT min(effective_from) AS f FROM price_versions
            WHERE recorded_at > %s AND recorded_at <= %s AND effective_from < %s""",
        (ctx.prev_cutoff, run["cutoff_at"], run["month"]))).fetchone()
    if retro["f"]:
        billed = await (await conn.execute(
            """SELECT DISTINCT l.service_month AS m FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
                 JOIN close_runs r ON r.id = i.close_run_id
                WHERE i.customer_id = %s AND l.service_month >= %s AND r.month < %s""",
            (customer_id, month_start(retro["f"]), run["month"]))).fetchall()
        months |= {r["m"] for r in billed}
    return months


async def _restate(conn, ctx: Context, customer_id, p: date, usage_by_meter: dict[str, list[Usage]]):
    """Re-rate month p with what is known at this cutoff; bill only the difference."""
    run = ctx.run
    billed_rows = await (await conn.execute(
        """SELECT l.meter, l.price_version_id, l.tier_index, l.unit_price,
                  sum(l.quantity) AS qty, sum(l.exact_amount) AS exact
             FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
             JOIN close_runs r ON r.id = i.close_run_id
            WHERE i.customer_id = %s AND l.service_month = %s AND r.month < %s AND l.meter IS NOT NULL
            GROUP BY l.meter, l.price_version_id, l.tier_index, l.unit_price""",
        (customer_id, p, run["month"]))).fetchall()
    billed_usage_rows = await (await conn.execute(
        """SELECT l.meter, l.price_version_id, l.tier_index, lu.event_id, lu.revision, sum(lu.quantity) AS qty
             FROM invoice_line_usage lu
             JOIN invoice_lines l ON l.invoice_id = lu.invoice_id AND l.line_no = lu.line_no
             JOIN invoices i ON i.id = l.invoice_id JOIN close_runs r ON r.id = i.close_run_id
            WHERE i.customer_id = %s AND l.service_month = %s AND r.month < %s
            GROUP BY 1, 2, 3, 4, 5""", (customer_id, p, run["month"]))).fetchall()

    Key = tuple[str, str, int]
    billed: dict[Key, dict] = {(r["meter"], str(r["price_version_id"]), r["tier_index"]): r for r in billed_rows}
    billed_usage: dict[Key, dict] = defaultdict(dict)
    for r in billed_usage_rows:
        billed_usage[(r["meter"], str(r["price_version_id"]), r["tier_index"])][(r["event_id"], r["revision"])] = r["qty"]

    now: dict[Key, object] = {}
    for meter, usage in usage_by_meter.items():
        for l in rate(meter, usage, ctx.versions.get(meter, []), run["cutoff_at"]):
            now[(meter, l.price_version_id, l.tier_index)] = l

    out = []
    for key in sorted(set(billed) | set(now)):
        meter, version_id, tier = key
        new, old = now.get(key), billed.get(key)
        d_qty = add(new.quantity if new else Decimal(0), -(old["qty"] if old else Decimal(0)))
        d_exact = add(new.exact_amount if new else Decimal(0), -(old["exact"] if old else Decimal(0)))
        if d_qty == 0 and d_exact == 0:
            continue
        unit = new.unit_price if new else old["unit_price"]
        usage_delta: dict = {}
        for ev in set(new.usage if new else {}) | set(billed_usage.get(key, {})):
            q = add((new.usage.get(ev, Decimal(0)) if new else Decimal(0)), -billed_usage.get(key, {}).get(ev, Decimal(0)))
            if q != 0:
                usage_delta[ev] = q
        out.append(invoicing.LineIn(
            description=f"Adjustment for {p:%Y-%m}: {meter} tier {tier + 1} @ {unit}",
            quantity=d_qty, unit_price=unit, kind="adjustment", meter=meter, price_version_id=version_id,
            tier_index=tier, service_month=p, exact_amount=d_exact, usage=usage_delta))
    return out


def plan_digest(customer_id, lines: list[invoicing.LineIn]) -> dict:
    from ..domain.money import allocate
    amounts, total = allocate([l.exact_amount if l.exact_amount is not None else mul(l.quantity, l.unit_price)
                               for l in lines])
    return {"customer": str(customer_id), "total": str(total),
            "lines": [[l.kind, l.meter, l.price_version_id, l.tier_index, str(l.quantity), str(l.unit_price),
                       str(l.exact_amount), str(a), l.service_month.isoformat() if l.service_month else None]
                      for l, a in zip(lines, amounts)]}


def result_hash(digests: list[dict]) -> bytes:
    body = json.dumps(sorted(digests, key=lambda d: d["customer"]), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).digest()


# --------------------------------------------------------------------------
# Running a close (the worker job)
# --------------------------------------------------------------------------
Hook = Callable[[int], Awaitable[None]]


async def run(tenant_id: UUID, run_id: UUID, after_customer: Hook | None = None) -> dict:
    async with tenant_tx(tenant_id) as conn:
        r = await (await conn.execute("SELECT * FROM close_runs WHERE id = %s", (run_id,))).fetchone()
        if r is None:
            raise CloseError(f"close run {run_id} not found")
        if r["status"] == "done":
            return r
        ctx = await load_context(conn, r)
        customers = await customers_for(conn, ctx)
        await conn.execute("UPDATE close_runs SET customers_total = %s, heartbeat_at = now() WHERE id = %s",
                           (len(customers), run_id))

    # Resume where the last attempt stopped: customers 1..customers_done are
    # committed together with their digest row. (A run with progress but no
    # rows predates close_run_items, or invoiced nobody so far: re-walk it.)
    async with tenant_tx(tenant_id) as conn:
        has_items = await (await conn.execute(
            "SELECT 1 FROM close_run_items WHERE run_id = %s LIMIT 1", (run_id,))).fetchone()
    skip = r["customers_done"] if has_items or r["customers_done"] == 0 else 0

    for i, cust in enumerate(customers, start=1):
        if i <= skip:
            continue
        try:
            async with tenant_tx(tenant_id) as conn:
                lines = await plan_customer(conn, ctx, cust)
                if lines:
                    await invoicing.issue(
                        conn, tenant_id, customer_id=cust, lines=lines, request_key=f"close:{run_id}:{cust}",
                        currency=ctx.currency, fy_start_month=ctx.fy_start_month, kind="invoice",
                        period_month=r["month"], close_run_id=run_id,
                        effective_date=next_month(r["month"]) - timedelta(days=1))
                    await _record_digest(conn, tenant_id, run_id, cust, plan_digest(cust, lines))
                await _progress(conn, run_id, i)
        except invoicing.DuplicateRequest:
            # Another worker invoiced this customer for this run at the same
            # moment, and stored the digest with it. Its invoice stands.
            async with tenant_tx(tenant_id) as conn:
                await _progress(conn, run_id, i)
        if after_customer:
            await after_customer(i)

    async with tenant_tx(tenant_id) as conn:
        digests = [row["digest"] for row in await (await conn.execute(
            "SELECT digest FROM close_run_items WHERE run_id = %s", (run_id,))).fetchall()]
    digest = result_hash(digests)
    async with tenant_tx(tenant_id) as conn:
        cur = await (await conn.execute("SELECT * FROM close_runs WHERE id = %s FOR UPDATE", (run_id,))).fetchone()
        if cur["status"] == "done":
            if bytes(cur["result_hash"]) != digest:
                raise CloseError(f"close {run_id} finished elsewhere with a different result")
            return cur
        await conn.execute(
            "UPDATE close_runs SET status = 'done', result_hash = %s, finished_at = now() WHERE id = %s",
            (digest, run_id))
        await conn.execute("UPDATE periods SET status = 'closed', closed_at = now() WHERE tenant_id = %s AND month = %s",
                           (tenant_id, r["month"]))
        return await (await conn.execute("SELECT * FROM close_runs WHERE id = %s", (run_id,))).fetchone()


async def _record_digest(conn, tenant_id, run_id, customer_id, digest: dict) -> None:
    await conn.execute(
        """INSERT INTO close_run_items (run_id, customer_id, tenant_id, digest) VALUES (%s, %s, %s, %s::jsonb)
           ON CONFLICT (run_id, customer_id) DO NOTHING""",
        (run_id, customer_id, tenant_id, json.dumps(digest)))


async def _progress(conn, run_id, i: int) -> None:
    # Progress only moves forward, even if two workers race on one run.
    await conn.execute(
        "UPDATE close_runs SET customers_done = greatest(customers_done, %s), heartbeat_at = now() WHERE id = %s",
        (i, run_id))


async def recalculate(tenant_id: UUID, run_id: UUID) -> tuple[bool, str]:
    """Recompute a finished close from its frozen inputs and compare with what was issued."""
    async with tenant_tx(tenant_id, isolation="REPEATABLE READ") as conn:
        r = await (await conn.execute("SELECT * FROM close_runs WHERE id = %s", (run_id,))).fetchone()
        if r["status"] != "done":
            return True, "not finished"
        ctx = await load_context(conn, r)
        digests = []
        for cust in await customers_for(conn, ctx):
            lines = await plan_customer(conn, ctx, cust)
            if lines:
                digests.append(plan_digest(cust, lines))
        issued = await (await conn.execute(
            """SELECT i.customer_id, i.total, count(l.*) AS n FROM invoices i
                 LEFT JOIN invoice_lines l ON l.invoice_id = i.id
                WHERE i.close_run_id = %s GROUP BY i.id""", (run_id,))).fetchall()
    recomputed = {d["customer"]: d for d in digests}
    if result_hash(digests) != bytes(r["result_hash"]):
        return False, "recalculated result hash differs from the stored one"
    for inv in issued:
        d = recomputed.get(str(inv["customer_id"]))
        if d is None or Decimal(d["total"]) != inv["total"] or len(d["lines"]) != inv["n"]:
            return False, f"issued invoice for customer {inv['customer_id']} differs from recalculation"
    if len(issued) != len(digests):
        return False, f"{len(issued)} invoices issued, recalculation gives {len(digests)}"
    return True, "identical"
