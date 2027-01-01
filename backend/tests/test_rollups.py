"""Balance via sealed rollups must equal the plain sum, for any date and as-of time."""
import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from app.db import tenant_tx
from app.domain.ledger import Posting
from app.services import ledger, rollups
from app.services.verify import verify_rollups

UTC = timezone.utc


def month_back(n: int) -> date:
    d = datetime.now(UTC).date().replace(day=1)
    for _ in range(n):
        d = (d - timedelta(days=1)).replace(day=1)
    return d


def backfill(owner, tenant, accounts, rng, n=400):
    """History with past recorded_at values, written the way the seed does
    (owner role); effective and recorded times deliberately disagree."""
    start = month_back(10)
    with owner.transaction():
        for seq in range(1, n + 1):
            eff = start + timedelta(days=rng.randint(0, 240))
            rec = datetime.combine(start, datetime.min.time(), UTC) + timedelta(seconds=rng.randint(0, 270 * 86400))
            amt = Decimal(rng.randint(1, 100_000)) / 100
            debit, credit = rng.sample(["REVENUE", "CASH", "AR"], 2)
            owner.execute(
                """INSERT INTO ledger_transactions (tenant_id, seq, id, idempotency_key, kind, effective_date,
                       recorded_at, prev_hash, hash) VALUES (%s, %s, %s, %s, 'test', %s, %s, '\\x00', '\\x00')""",
                (tenant, seq, uuid4(), f"t{seq}", eff, rec))
            for line, (code, a) in enumerate(((debit, amt), (credit, -amt)), start=1):
                owner.execute(
                    """INSERT INTO ledger_entries (tenant_id, txn_seq, line_no, account_id, amount, effective_date,
                           recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (tenant, seq, line, accounts[code], a, eff, rec))
        owner.execute("INSERT INTO ledger_heads (tenant_id, seq, hash) VALUES (%s, %s, '\\x00')", (tenant, n))
    return start


def naive(owner, account_id, on, as_of):
    return owner.execute(
        """SELECT coalesce(sum(amount), 0) AS s FROM ledger_entries
            WHERE account_id = %s AND effective_date <= %s AND (%s::timestamptz IS NULL OR recorded_at <= %s)""",
        (account_id, on, as_of, as_of)).fetchone()["s"]


async def test_rollup_balance_equals_plain_sum(tenant, owner):
    rng = random.Random(7)
    cust = str(uuid4())
    accounts = {}
    for code, c in (("REVENUE", None), ("CASH", None), ("AR", cust)):
        accounts[code] = owner.execute("INSERT INTO accounts (tenant_id, code, customer_id) VALUES (%s, %s, %s) "
                                       "RETURNING id", (tenant, code, c)).fetchone()["id"]
    start = backfill(owner, tenant, accounts, rng)
    # And one entry recorded now, in the month that can never be sealed.
    async with tenant_tx(tenant) as conn:
        await ledger.post(conn, tenant, idempotency_key="now", kind="test", effective_date=start + timedelta(days=20),
                          postings=[Posting("CASH", None, Decimal("5.00")), Posting("REVENUE", None, Decimal("-5.00"))])

    sealed = await rollups.seal(tenant)
    assert sealed and sealed[0] == start and sealed[-1] == month_back(1)
    assert await rollups.seal(tenant) == []                      # idempotent
    assert [f for f in verify_rollups(owner) if f.tenant_id == str(tenant)] == []

    for _ in range(300):
        code = rng.choice(["REVENUE", "CASH", "AR"])
        on = start + timedelta(days=rng.randint(-5, 320))
        as_of = None if rng.random() < 0.3 else (
            datetime.combine(start, datetime.min.time(), UTC) + timedelta(seconds=rng.randint(0, 330 * 86400)))
        async with tenant_tx(tenant) as conn:
            got = await ledger.balance(conn, tenant, code, cust if code == "AR" else None, on, as_of)
        assert got == naive(owner, accounts[code], on, as_of), (code, on, as_of)


async def test_verify_catches_entry_slipped_into_a_sealed_month(tenant, owner):
    rng = random.Random(8)
    accounts = {code: owner.execute("INSERT INTO accounts (tenant_id, code) VALUES (%s, %s) RETURNING id",
                                    (tenant, code)).fetchone()["id"] for code in ("REVENUE", "CASH")}
    accounts["AR"] = accounts["CASH"]
    start = backfill(owner, tenant, accounts, rng, n=50)
    await rollups.seal(tenant)
    # A backdated insert bypassing ledger.post (only the owner can do this).
    when = datetime.combine(start, datetime.min.time(), UTC) + timedelta(days=3)
    with owner.transaction():
        owner.execute("""INSERT INTO ledger_transactions (tenant_id, seq, id, idempotency_key, kind, effective_date,
                             recorded_at, prev_hash, hash) VALUES (%s, 51, %s, 'late', 'test', %s, %s, '\\x00', '\\x00')""",
                      (tenant, uuid4(), when.date(), when))
        for line, (code, a) in enumerate((("CASH", Decimal("9.99")), ("REVENUE", Decimal("-9.99"))), start=1):
            owner.execute("""INSERT INTO ledger_entries (tenant_id, txn_seq, line_no, account_id, amount,
                                 effective_date, recorded_at) VALUES (%s, 51, %s, %s, %s, %s, %s)""",
                          (tenant, line, accounts[code], a, when.date(), when))
    found = [f for f in verify_rollups(owner) if f.tenant_id == str(tenant)]
    assert len(found) == 2 and all("rollup" in f.detail for f in found)
