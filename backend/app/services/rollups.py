"""Sealing monthly balance rollups for tenant-wide accounts (REVENUE, CASH, ...).

A month M of *transaction time* can be sealed once no entry with recorded_at
in M can still appear. ledger.post takes recorded_at after locking the
tenant's ledger_heads row and holds the lock until commit. So after this
module takes and releases that same lock at a moment past the end of M, every
poster that stamped a time inside M has committed or rolled back, and every
later poster stamps a later time. The aggregation then runs in a fresh
transaction whose snapshot includes all of them.

Months are sealed oldest first and all in one transaction, so "sealed
through" is simply the newest ledger_rollup_months row. Two sealers racing
collide on that table's primary key; the loser rolls back and changes nothing.

Only accounts with customer_id IS NULL are rolled up: those are the ones with
millions of entries. ledger.balance relies on exactly this split.

Backfilled history (scripts/seed.py) writes past recorded_at values, so it
seals a tenant only after that tenant's history is complete.
"""
from datetime import date, datetime, timezone

from psycopg import errors

from ..db import tenant_tx


def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(d: date) -> date:
    return date(d.year + d.month // 12, d.month % 12 + 1, 1)


def at(d: date) -> datetime:
    return datetime.combine(d, datetime.min.time(), timezone.utc)


async def seal(tenant_id) -> list[date]:
    """Seal every finished, unsealed month for the tenant. Returns the months sealed."""
    tenant_id = str(tenant_id)
    # 1. Barrier: wait for in-flight posters, then note the time.
    async with tenant_tx(tenant_id) as conn:
        head = await (await conn.execute(
            "SELECT seq FROM ledger_heads WHERE tenant_id = %s FOR UPDATE", (tenant_id,))).fetchone()
        if head is None or head["seq"] == 0:
            return []
        now = (await (await conn.execute("SELECT clock_timestamp() AS t")).fetchone())["t"]
    end = month_start(now.astimezone(timezone.utc).date())        # exclusive: the current month never seals

    # 2. Aggregate, in a new snapshot taken after the barrier.
    try:
        async with tenant_tx(tenant_id) as conn:
            sealed = (await (await conn.execute(
                "SELECT max(recorded_month) AS m FROM ledger_rollup_months WHERE tenant_id = %s",
                (tenant_id,))).fetchone())["m"]
            if sealed is not None:
                start = next_month(sealed)
            else:
                # Earliest entry on any rolled-up account: one index probe per account.
                first = (await (await conn.execute(
                    """SELECT min(f.t) AS t FROM accounts a
                         CROSS JOIN LATERAL (SELECT min(recorded_at) AS t FROM ledger_entries
                                              WHERE account_id = a.id) f
                        WHERE a.tenant_id = %s AND a.customer_id IS NULL""", (tenant_id,))).fetchone())["t"]
                if first is None:
                    return []
                start = month_start(first.astimezone(timezone.utc).date())
            if start >= end:
                return []
            rows = await (await conn.execute(
                """INSERT INTO ledger_rollups (tenant_id, account_id, recorded_month, effective_month, amount, entries)
                   SELECT a.tenant_id, a.id, date_trunc('month', e.recorded_at AT TIME ZONE 'UTC')::date,
                          date_trunc('month', e.effective_date)::date, sum(e.amount), count(*)
                     FROM accounts a JOIN ledger_entries e ON e.account_id = a.id
                    WHERE a.tenant_id = %s AND a.customer_id IS NULL
                      AND e.recorded_at >= %s AND e.recorded_at < %s
                    GROUP BY 1, 2, 3, 4
                   RETURNING recorded_month, entries""", (tenant_id, at(start), at(end)))).fetchall()
            per_month: dict[date, int] = {}
            for r in rows:
                per_month[r["recorded_month"]] = per_month.get(r["recorded_month"], 0) + r["entries"]
            months, m = [], start
            while m < end:
                months.append(m)
                m = next_month(m)
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO ledger_rollup_months (tenant_id, recorded_month, entries) VALUES (%s, %s, %s)",
                    [(tenant_id, m, per_month.get(m, 0)) for m in months])
            return months
    except errors.UniqueViolation:
        return []                  # another sealer got there first
