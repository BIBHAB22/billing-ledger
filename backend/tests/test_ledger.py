from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest

from app.db import tenant_tx
from app.domain.ledger import Posting
from app.services import ledger
from app.services.verify import verify_chain


def sale(cust, amount):
    a = Decimal(amount)
    return [Posting("AR", cust, a), Posting("REVENUE", None, -a)]


async def post(tenant, key, postings, eff=date(2026, 3, 31)):
    async with tenant_tx(tenant) as conn:
        return await ledger.post(conn, tenant, idempotency_key=key, kind="test",
                                 effective_date=eff, postings=postings)


def findings_for(owner, tenant):
    return [f for f in verify_chain(owner) if f.tenant_id == str(tenant)]


async def test_post_is_idempotent_and_chained(tenant, owner):
    cust = str(uuid4())
    a = await post(tenant, "k1", sale(cust, "10.00"))
    again = await post(tenant, "k1", sale(cust, "10.00"))
    b = await post(tenant, "k2", sale(cust, "5.50"))
    assert (a.seq, a.created, again.seq, again.created, b.seq) == (1, True, 1, False, 2)
    assert findings_for(owner, tenant) == []


async def test_unbalanced_rejected(tenant):
    with pytest.raises(ValueError):
        await post(tenant, "bad", [Posting("AR", None, Decimal("1.00")), Posting("REVENUE", None, Decimal("-0.99"))])


async def test_database_rejects_unbalanced_even_if_app_skips_check(tenant, owner):
    """The deferred constraint trigger is the last line of defence."""
    with pytest.raises(psycopg.errors.CheckViolation):
        async with tenant_tx(tenant) as conn:
            await conn.execute("""INSERT INTO ledger_transactions (tenant_id, seq, id, idempotency_key, kind,
                effective_date, recorded_at, prev_hash, hash) VALUES (%s, 1, %s, 'x', 'x', now(), now(), '', '')""",
                               (tenant, uuid4()))


async def test_balance_on_date_vs_as_known_at(tenant):
    cust = str(uuid4())
    first = await post(tenant, "inv", sale(cust, "100.00"), eff=date(2026, 3, 31))
    # A payment learned about later, but effective on March 15th.
    await post(tenant, "pay", [Posting("CASH", None, Decimal("40.00")), Posting("AR", cust, Decimal("-40.00"))],
               eff=date(2026, 3, 15))
    async with tenant_tx(tenant) as conn:
        now_view = await ledger.balance(conn, tenant, "AR", cust, date(2026, 3, 31))
        then_view = await ledger.balance(conn, tenant, "AR", cust, date(2026, 3, 31), as_of=first.recorded_at)
        mid_march = await ledger.balance(conn, tenant, "AR", cust, date(2026, 3, 20))
    assert (now_view, then_view, mid_march) == (Decimal("60.00"), Decimal("100.00"), Decimal("-40.00"))


async def test_app_role_cannot_change_history(tenant):
    await post(tenant, "k", sale(str(uuid4()), "1.00"))
    for sql in ("UPDATE ledger_entries SET amount = 2", "DELETE FROM ledger_transactions"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            async with tenant_tx(tenant) as conn:
                await conn.execute(sql)


def tamper(owner, sql, *args):
    """Simulate someone with superuser access: bypass triggers and edit rows."""
    with owner.transaction():
        owner.execute("SET LOCAL session_replication_role = replica")
        for stmt in sql.split("; "):
            owner.execute(stmt, args[:stmt.count("%s")])


@pytest.mark.parametrize("attack,expect", [
    ("UPDATE ledger_entries SET amount = amount * 2 WHERE tenant_id = %s AND txn_seq = 2", "altered"),
    ("DELETE FROM ledger_entries WHERE tenant_id = %s AND txn_seq = 2; "
     "DELETE FROM ledger_transactions WHERE tenant_id = %s AND seq = 2", "sequence gap"),
    ("DELETE FROM ledger_entries WHERE tenant_id = %s AND txn_seq = 3; "
     "DELETE FROM ledger_transactions WHERE tenant_id = %s AND seq = 3", "newest transactions removed"),
    ("UPDATE ledger_transactions SET effective_date = effective_date - 1 WHERE tenant_id = %s AND seq = 1", "altered"),
    # A database clock that steps back stamps a later transaction with an earlier time.
    ("UPDATE ledger_transactions SET recorded_at = recorded_at - interval '1 hour' WHERE tenant_id = %s AND seq = 3",
     "clock went backwards"),
])
async def test_tampering_is_detected(tenant, owner, attack, expect):
    cust = str(uuid4())
    for i in range(3):
        await post(tenant, f"k{i}", sale(cust, f"{i + 1}.00"))
    assert findings_for(owner, tenant) == []
    tamper(owner, attack, *([tenant] * attack.count("%s")))
    found = findings_for(owner, tenant)
    assert any(expect in f.detail for f in found), found


async def test_rls_isolates_tenants_without_any_filter(tenant, owner):
    other = uuid4()
    owner.execute("INSERT INTO tenants (id, name) VALUES (%s, 'other')", (other,))
    await post(tenant, "mine", sale(str(uuid4()), "1.00"))
    await post(other, "theirs", sale(str(uuid4()), "2.00"))
    async with tenant_tx(tenant) as conn:
        rows = await (await conn.execute("SELECT DISTINCT tenant_id FROM ledger_entries")).fetchall()
        tenants = await (await conn.execute("SELECT id FROM tenants")).fetchall()
    assert [r["tenant_id"] for r in rows] == [tenant]
    assert [r["id"] for r in tenants] == [tenant]
    # Writing a row for another tenant is refused too.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        async with tenant_tx(tenant) as conn:
            await conn.execute("INSERT INTO customer_notes (customer_id, tenant_id) VALUES (%s, %s)", (uuid4(), other))


async def test_no_tenant_set_sees_nothing(pools, tenant):
    from app.db import app_pool
    await post(tenant, "k", sale(str(uuid4()), "1.00"))
    async with app_pool().connection() as conn:
        assert await (await conn.execute("SELECT count(*) AS n FROM ledger_entries")).fetchone() == {"n": 0}
