import asyncio
import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from app.services import payments
from app.services.provider_client import ProviderClient, set_client
from app.services.verify import verify_chain, verify_payments
from provider.app import Faults, app as provider_app, provider
from tests.test_api import client, new_customer  # noqa: F401  (client is a fixture)


@pytest.fixture
def prov():
    provider.faults = Faults(error_rate=0, timeout_rate=0, decline_rate=0, duplicate_rate=0, reorder_rate=0,
                             timeout_seconds=1, max_delivery_delay=0)
    yield provider


@pytest.fixture
def pclient(prov):
    c = ProviderClient("http://provider", timeout=0.3, transport=httpx.ASGITransport(app=provider_app))
    set_client(c)
    yield c
    set_client(None)


async def make_invoice(client, total="100.00"):
    c = await new_customer(client)
    r = await client.post("/v1/invoices", json={"customer_id": c, "lines": [
        {"description": "Plan", "quantity": "1", "unit_price": total}]}, headers={"Idempotency-Key": uuid4().hex})
    return r.json()["id"], c


async def pay(client, invoice_id, key=None, amount=None):
    body = {"invoice_id": invoice_id} | ({"amount": amount} if amount else {})
    return await client.post("/v1/payments", json=body, headers={"Idempotency-Key": key or uuid4().hex})


async def submit(tenant, payment_id, pclient):
    return await payments.submit(tenant, payment_id, pclient)


async def status(client, pid):
    return (await client.get(f"/v1/payments/{pid}")).json()


def charge_for(tenant, pid):
    return provider.find(str(tenant), str(pid))


async def post_event(client, body: str):
    raw = body.encode()
    return await client.post("/webhooks/provider", content=raw,
                             headers={"X-Provider-Signature": provider.sign(raw), "Content-Type": "application/json"})


def events_for(charge_id):
    return [r[0] for r in provider.db.execute("SELECT body FROM events WHERE charge_id = ? ORDER BY seq", (charge_id,))]


def clean(owner, tenant):
    found = [f for f in verify_chain(owner) + verify_payments(owner) if f.tenant_id == str(tenant)]
    assert found == []


async def receivable(client, customer):
    from datetime import date
    return (await client.get(f"/v1/balances/{customer}", params={"on": "2099-01-01"})).json()["receivable"]


async def test_payment_succeeds_and_posts_once(client, pclient, tenant, owner):
    inv, cust = await make_invoice(client)
    p = (await pay(client, inv)).json()
    assert p["status"] == "pending"
    assert await submit(tenant, p["id"], pclient) == "succeeded"
    assert await submit(tenant, p["id"], pclient) == "succeeded"          # job replay is a no-op
    assert charge_for(tenant, p["id"])["call_count"] == 1
    assert await receivable(client, cust) == "0.00"
    clean(owner, tenant)


async def test_timeout_after_charge_is_resolved_by_lookup_not_a_second_charge(client, pclient, prov, tenant, owner):
    inv, cust = await make_invoice(client)
    p = (await pay(client, inv)).json()
    prov.faults.timeout_rate = 1                     # provider takes the money, answers too late
    with pytest.raises(payments.RetryLater):
        await submit(tenant, p["id"], pclient)
    assert (await status(client, p["id"]))["status"] == "unknown"
    assert charge_for(tenant, p["id"])["status"] == "succeeded"   # the money is gone
    assert await receivable(client, cust) == "100.00"             # but we do not know yet
    assert await submit(tenant, p["id"], pclient) == "succeeded"  # retry looks up, does not charge again
    assert charge_for(tenant, p["id"])["call_count"] == 1
    assert await receivable(client, cust) == "0.00"
    clean(owner, tenant)


async def test_error_before_charge_retries_with_same_key(client, pclient, prov, tenant, owner):
    inv, _ = await make_invoice(client)
    p = (await pay(client, inv)).json()
    prov.faults.error_rate = 1
    with pytest.raises(payments.RetryLater):
        await submit(tenant, p["id"], pclient)
    assert charge_for(tenant, p["id"]) is None
    prov.faults.error_rate = 0
    assert await submit(tenant, p["id"], pclient) == "succeeded"
    assert charge_for(tenant, p["id"])["call_count"] == 1
    clean(owner, tenant)


async def test_duplicate_and_out_of_order_notifications_apply_once(client, pclient, prov, tenant, owner):
    inv, cust = await make_invoice(client)
    p = (await pay(client, inv)).json()
    prov.faults.timeout_rate = 1                     # so the outcome arrives by notification first
    with pytest.raises(payments.RetryLater):
        await submit(tenant, p["id"], pclient)
    pending, final = events_for(charge_for(tenant, p["id"])["id"])
    results = [(await post_event(client, b)).json()["result"] for b in (final, final, pending, pending, final)]
    assert results == ["succeeded", "duplicate", "succeeded", "duplicate", "duplicate"]
    # pending arrived after succeeded and changed nothing
    assert (await status(client, p["id"]))["status"] == "succeeded"
    prov.faults.timeout_rate = 0
    assert await submit(tenant, p["id"], pclient) == "succeeded"
    assert await receivable(client, cust) == "0.00"
    n = owner.execute("SELECT count(*) AS n FROM ledger_transactions WHERE tenant_id = %s AND kind = 'payment'",
                      (tenant,)).fetchone()["n"]
    assert n == 1
    clean(owner, tenant)


async def test_declined_payment_frees_the_amount(client, pclient, prov, tenant, owner):
    inv, cust = await make_invoice(client)
    prov.faults.decline_rate = 1
    p = (await pay(client, inv)).json()
    assert await submit(tenant, p["id"], pclient) == "failed"
    assert await receivable(client, cust) == "100.00"
    prov.faults.decline_rate = 0
    p2 = (await pay(client, inv)).json()
    assert await submit(tenant, p2["id"], pclient) == "succeeded"
    clean(owner, tenant)


async def test_idempotent_create_and_no_overpayment_under_concurrency(client, tenant):
    inv, _ = await make_invoice(client)
    a, b = await pay(client, inv, key="same-key-123", amount="10.00"), await pay(client, inv, key="same-key-123", amount="10.00")
    assert a.json()["id"] == b.json()["id"] and b.json()["replayed"] is True
    rs = await asyncio.gather(*[pay(client, inv, amount="30.00") for _ in range(10)])
    assert sorted(r.status_code for r in rs) == [202] * 3 + [409] * 7       # 10 + 3 x 30 = 100
    assert (await pay(client, inv, amount="0.01")).status_code == 409


async def test_bad_signature_rejected(client):
    body = json.dumps({"id": "evt_x", "type": "charge.succeeded", "seq": 2, "charge": {}}).encode()
    r = await client.post("/webhooks/provider", content=body, headers={"X-Provider-Signature": "00" * 32})
    assert r.status_code == 401


async def test_reconciliation_explains_every_difference(client, pclient, prov, tenant):
    from app.services.reconcile import reconcile
    paid = (await pay(client, (await make_invoice(client))[0])).json()
    await submit(tenant, paid["id"], pclient)                                   # matched

    in_flight = (await pay(client, (await make_invoice(client))[0])).json()
    prov.faults.timeout_rate = 1
    with pytest.raises(payments.RetryLater):
        await submit(tenant, in_flight["id"], pclient)                          # charged, we don't know
    prov.faults.timeout_rate = 0

    queued = (await pay(client, (await make_invoice(client))[0])).json()        # not sent yet

    retried = (await pay(client, (await make_invoice(client))[0])).json()
    await pclient.charge(str(tenant), retried["id"], "", "100.00", "INR")       # a duplicate call reached it
    await submit(tenant, retried["id"], pclient)

    await pclient.charge(str(tenant), "stray-key-" + uuid4().hex, "", "5.00", "INR")   # key we never issued

    rec = await reconcile(tenant, pclient)
    by_payment = {d["payment_id"]: d["category"] for d in rec["differences"]}
    assert by_payment[in_flight["id"]] == "awaiting_provider_answer"
    assert by_payment[queued["id"]] == "not_sent_yet"
    assert by_payment[retried["id"]] == "matched_retried"
    assert paid["id"] not in by_payment
    assert [d["category"] for d in rec["differences"] if d["payment_id"] is None] == ["unknown_charge"]
    assert rec["errors"] == 1 and rec["pending"] == 2
    assert all(d["explanation"] for d in rec["differences"])

    await submit(tenant, in_flight["id"], pclient)                              # the job catches up
    rec = await reconcile(tenant, pclient)
    assert rec["summary"].get("awaiting_provider_answer") is None


async def test_reconciliation_says_so_when_the_provider_is_down(client):
    from app.services.provider_client import ProviderClient, set_client
    set_client(ProviderClient("http://127.0.0.1:9", 1))        # nothing listens on port 9
    try:
        r = await client.get("/v1/reconciliation")
        assert r.status_code == 503 and r.json()["error"] == "provider_unavailable"
        assert r.json()["ours"] == {}                          # our side still reported (no payments here)
    finally:
        set_client(None)
