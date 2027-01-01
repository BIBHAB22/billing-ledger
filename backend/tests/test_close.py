import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db import tenant_tx
from app.services import close
from app.services.verify import verify_chain, verify_invoices

JAN, FEB, MAR = date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)
TIERS = [{"up_to": "100", "unit_price": "1.00"}, {"up_to": None, "unit_price": "0.50"}]


def at(day: date, hour=12):
    return datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)


class World:
    def __init__(self, tenant, owner):
        self.t, self.o = tenant, owner

    def customer(self):
        cid = uuid4()
        self.o.execute("INSERT INTO customers (id, tenant_id, external_ref) VALUES (%s, %s, %s)",
                       (cid, self.t, cid.hex))
        return cid

    def price(self, effective_from=JAN, tiers=TIERS, meter="api"):
        self.o.execute("INSERT INTO price_versions (id, tenant_id, meter, effective_from, tiers) "
                       "VALUES (%s, %s, %s, %s, %s::jsonb)", (uuid4(), self.t, meter, effective_from, json.dumps(tiers)))

    def usage(self, cust, qty, when, event_id=None, rev=0, meter="api"):
        self.o.execute(
            "INSERT INTO usage_events (tenant_id, event_id, revision, customer_id, meter, quantity, occurred_at, "
            "payload_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, '\\x00')",
            (self.t, event_id or uuid4().hex, rev, cust, meter, Decimal(qty), when))

    async def start(self, month):
        async with tenant_tx(self.t) as conn:
            return await close.start(conn, self.t, month)

    async def close(self, month, **kw):
        run = await self.start(month)
        return await close.run(self.t, run["id"], **kw)

    def invoices(self, run_id=None):
        q = "SELECT * FROM invoices WHERE tenant_id = %s" + (" AND close_run_id = %s" if run_id else "") + " ORDER BY number"
        return self.o.execute(q, (self.t, run_id) if run_id else (self.t,)).fetchall()

    def lines(self, invoice_id):
        return self.o.execute("SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY line_no", (invoice_id,)).fetchall()

    def clean(self):
        found = [f for f in verify_chain(self.o) + verify_invoices(self.o) if f.tenant_id == str(self.t)]
        assert found == []


@pytest.fixture
def w(tenant, owner):
    return World(tenant, owner)


async def test_close_bills_tiers_and_is_recalculable(w):
    w.price()
    a, b = w.customer(), w.customer()
    w.usage(a, "60", at(date(2026, 1, 5)))
    w.usage(a, "60", at(date(2026, 1, 6)))       # crosses the 100-unit tier boundary
    w.usage(b, "10", at(date(2026, 1, 31), 23))
    run = await w.close(JAN)
    assert run["status"] == "done" and run["customers_done"] == run["customers_total"] == 2
    totals = {i["customer_id"]: i["total"] for i in w.invoices(run["id"])}
    assert totals == {a: Decimal("110.00"), b: Decimal("10.00")}
    assert [(l["tier_index"], l["quantity"]) for l in w.lines(w.invoices(run["id"])[0]["id"])] in (
        [(0, 100), (1, 20)], [(0, 10)])
    assert await close.recalculate(w.t, run["id"]) == (True, "identical")
    period = w.o.execute("SELECT status FROM periods WHERE tenant_id = %s AND month = %s", (w.t, JAN)).fetchone()
    assert period["status"] == "closed"
    w.clean()


async def test_start_is_idempotent_and_ordered(w):
    w.price()
    w.usage(w.customer(), "1", at(date(2026, 1, 2)))
    with pytest.raises(close.CloseError, match="close 2026-01 first"):
        await w.start(FEB)
    first, second = await w.start(JAN), await w.start(JAN)
    assert first["id"] == second["id"]
    with pytest.raises(close.CloseError, match="not ended"):
        await w.start(date.today().replace(day=1))


async def test_crash_mid_close_resumes_without_duplicates(w):
    w.price()
    custs = [w.customer() for _ in range(5)]
    for i, c in enumerate(custs):
        w.usage(c, str(10 * (i + 1)), at(date(2026, 1, 10)))

    class Crash(Exception):
        pass

    async def crash_after_two(i):
        if i == 2:
            raise Crash()

    run = await w.start(JAN)
    with pytest.raises(Crash):
        await close.run(w.t, run["id"], after_customer=crash_after_two)
    mid = w.o.execute("SELECT status, customers_done FROM close_runs WHERE id = %s", (run["id"],)).fetchone()
    assert (mid["status"], mid["customers_done"], len(w.invoices())) == ("running", 2, 2)

    done = await close.run(w.t, run["id"])
    assert done["status"] == "done"
    assert [i["number"] for i in w.invoices()] == [1, 2, 3, 4, 5]
    assert await close.recalculate(w.t, run["id"]) == (True, "identical")
    w.clean()


async def test_resumed_close_starts_where_it_stopped(w, monkeypatch):
    """A crash at customer N must not cost N customers of work again."""
    w.price()
    for i in range(6):
        w.usage(w.customer(), str(i + 1), at(date(2026, 1, 5)))

    class Crash(Exception):
        pass

    async def crash_after_four(i):
        if i == 4:
            raise Crash()

    run = await w.start(JAN)
    with pytest.raises(Crash):
        await close.run(w.t, run["id"], after_customer=crash_after_four)

    planned = []
    real_plan = close.plan_customer

    async def counting_plan(conn, ctx, customer_id):
        planned.append(customer_id)
        return await real_plan(conn, ctx, customer_id)
    monkeypatch.setattr(close, "plan_customer", counting_plan)
    done = await close.run(w.t, run["id"])
    assert len(planned) == 2                              # customers 5 and 6 only
    monkeypatch.setattr(close, "plan_customer", real_plan)
    assert done["status"] == "done"
    assert [i["number"] for i in w.invoices()] == list(range(1, 7))
    assert await close.recalculate(w.t, run["id"]) == (True, "identical")
    w.clean()


async def test_two_workers_on_one_close(w):
    w.price()
    for i in range(8):
        w.usage(w.customer(), "5", at(date(2026, 1, 3)))
    run = await w.start(JAN)
    a, b = await asyncio.gather(close.run(w.t, run["id"]), close.run(w.t, run["id"]))
    assert a["result_hash"] == b["result_hash"]
    assert [i["number"] for i in w.invoices()] == list(range(1, 9))
    w.clean()


async def test_usage_arriving_during_close_goes_to_next_period(w):
    w.price()
    c = w.customer()
    w.usage(c, "120", at(date(2026, 1, 10)))
    run = await w.start(JAN)
    w.usage(c, "10", at(date(2026, 1, 20)), event_id="late-1")   # received after the cutoff
    await close.run(w.t, run["id"])
    assert w.invoices(run["id"])[0]["total"] == Decimal("110.00")

    w.usage(c, "1", at(date(2026, 2, 3)))
    feb = await w.close(FEB)
    inv = w.invoices(feb["id"])[0]
    lines = w.lines(inv["id"])
    adj = [l for l in lines if l["kind"] == "adjustment"]
    assert len(adj) == 1 and adj[0]["service_month"] == JAN and adj[0]["amount"] == Decimal("5.00")
    link = w.o.execute("SELECT event_id, original_month FROM invoice_line_usage WHERE invoice_id = %s AND line_no = %s",
                       (inv["id"], adj[0]["line_no"])).fetchall()
    assert link == [{"event_id": "late-1", "original_month": JAN}]
    assert inv["total"] == Decimal("6.00")
    assert await close.recalculate(w.t, feb["id"]) == (True, "identical")
    w.clean()


async def test_correction_after_close_becomes_credit(w):
    w.price()
    c = w.customer()
    w.usage(c, "10", at(date(2026, 1, 10)), event_id="e1")
    await w.close(JAN)
    w.usage(c, "4", at(date(2026, 1, 10)), event_id="e1", rev=1)   # corrected down after invoicing
    feb = await w.close(FEB)
    inv = w.invoices(feb["id"])[0]
    assert inv["total"] == Decimal("-6.00")
    usage = w.o.execute("SELECT event_id, revision, quantity FROM invoice_line_usage WHERE invoice_id = %s "
                        "ORDER BY revision", (inv["id"],)).fetchall()
    assert [(u["revision"], u["quantity"]) for u in usage] == [(0, Decimal("-10")), (1, Decimal("4"))]
    w.clean()


async def test_retroactive_price_change_is_a_visible_adjustment(w):
    w.price()
    c = w.customer()
    w.usage(c, "50", at(date(2026, 1, 10)))
    jan = await w.close(JAN)
    jan_total = w.invoices(jan["id"])[0]["total"]
    w.price(effective_from=JAN, tiers=[{"up_to": None, "unit_price": "0.80"}])   # back-dated cut
    feb = await w.close(FEB)
    assert w.invoices(jan["id"])[0]["total"] == jan_total == Decimal("50.00")    # issued invoice unchanged
    inv = w.invoices(feb["id"])[0]
    assert inv["total"] == Decimal("-10.00")
    assert {(l["kind"], l["service_month"], l["amount"]) for l in w.lines(inv["id"])} == {
        ("adjustment", JAN, Decimal("-50.00")), ("adjustment", JAN, Decimal("40.00"))}
    assert await close.recalculate(w.t, jan["id"]) == (True, "identical")
    w.clean()
