import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from app.main import app
from app.services.tenancy import hash_key
from app.services.verify import verify_invoices


@pytest.fixture
async def client(tenant, owner):
    key = secrets.token_hex(16)
    owner.execute("INSERT INTO api_keys (key_hash, tenant_id) VALUES (%s, %s)", (hash_key(key), tenant))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=60) as c:
        yield c


async def new_customer(client, ref=None):
    r = await client.post("/v1/customers", json={"external_ref": ref or uuid4().hex, "name": "Ada", "email": "a@x"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def ev(event_id, customer, qty="1", rev=0, ago=timedelta(hours=1)):
    return {"event_id": event_id, "revision": rev, "customer_id": customer, "meter": "api_calls",
            "quantity": qty, "occurred_at": (NOW - ago).isoformat()}


async def test_ingest_outcomes(client):
    c = await new_customer(client)
    first = await client.post("/v1/usage", json={"events": [ev("a", c), ev("b", c), ev("a", c)]})
    assert first.json()["counts"] == {"accepted": 2, "duplicate": 1}
    second = await client.post("/v1/usage", json={"events": [
        ev("a", c),                                   # duplicate, retried batch
        ev("b", c, qty="9"),                          # same revision, different content
        ev("b", c, qty="9", rev=1),                   # proper correction
        ev("old", c, ago=timedelta(hours=73)),        # beyond the 72h window
        ev("late", c, ago=timedelta(hours=71)),       # late but allowed
        ev("x", str(uuid4())),                        # not this tenant's customer
    ]})
    body = second.json()
    assert body["counts"] == {"duplicate": 1, "conflict": 1, "accepted": 2, "too_late": 1, "unknown_customer": 1}
    assert {r["reason"] for r in body["rejected"]} == {"conflict", "too_late", "unknown_customer"}


async def test_200_concurrent_invoices_have_no_gaps(client, owner, tenant):
    c = await new_customer(client)
    body = {"customer_id": c, "lines": [{"description": "Setup", "quantity": "1", "unit_price": "10.005"}]}
    keys = [uuid4().hex for _ in range(200)]
    rs = await asyncio.gather(*[client.post("/v1/invoices", json=body, headers={"Idempotency-Key": k}) for k in keys])
    assert {r.status_code for r in rs} == {201}
    seqs = sorted(r.json()["sequence"] for r in rs)
    assert seqs == list(range(1, 201))
    assert [f for f in verify_invoices(owner) if f.tenant_id == str(tenant)] == []


async def test_same_idempotency_key_concurrently_issues_once(client, owner, tenant):
    c = await new_customer(client)
    body = {"customer_id": c, "lines": [{"description": "Setup", "quantity": "3", "unit_price": "0.333"}]}
    rs = await asyncio.gather(*[client.post("/v1/invoices", json=body, headers={"Idempotency-Key": "same-key-1"})
                                for _ in range(20)])
    assert {r.status_code for r in rs} == {201}
    assert len({r.json()["id"] for r in rs}) == 1
    assert sum(not r.json()["replayed"] for r in rs) == 1
    assert rs[0].json()["total"] == "1.00"
    assert [f for f in verify_invoices(owner) if f.tenant_id == str(tenant)] == []


async def test_cannot_invoice_another_tenants_customer(client):
    r = await client.post("/v1/invoices", json={"customer_id": str(uuid4()), "lines": [
        {"description": "x", "quantity": "1", "unit_price": "1"}]}, headers={"Idempotency-Key": "k" * 10})
    assert r.status_code == 404


async def test_erasure_removes_personal_data_but_keeps_ledger(client, tenant):
    from app.db import tenant_tx
    from app.services import customers
    c = await new_customer(client)
    await client.post("/v1/invoices", json={"customer_id": c, "lines": [
        {"description": "x", "quantity": "1", "unit_price": "5"}]}, headers={"Idempotency-Key": "erase-test"})
    async with tenant_tx(tenant) as conn:
        assert (await customers.read_pii(conn, c))["name"] == "Ada"
    assert (await client.delete(f"/v1/customers/{c}/personal-data")).status_code == 200
    async with tenant_tx(tenant) as conn:
        assert await customers.read_pii(conn, c) is None
    bal = await client.get(f"/v1/balances/{c}", params={"on": datetime.now(timezone.utc).date().isoformat()})
    assert bal.json()["receivable"] == "5.00"
