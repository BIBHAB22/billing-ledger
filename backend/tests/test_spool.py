"""Invoices accepted while the database is down are issued exactly once, in order, when it is back."""
import secrets
from contextlib import asynccontextmanager

import httpx
import psycopg
import pytest

from app import db
from app.main import app
from app.services import spool, tenancy
from app.services.tenancy import hash_key
from app.services.verify import verify_invoices


@asynccontextmanager
async def database_down(*args, **kwargs):
    raise psycopg.OperationalError("connection to server failed: Connection refused")
    yield  # pragma: no cover


@pytest.fixture
def spool_path(tmp_path, monkeypatch):
    d = tmp_path / "spool"
    d.mkdir()
    monkeypatch.setattr(spool, "spool_dir", lambda: d)
    return d


@pytest.fixture
async def api(tenant, owner, spool_path):
    key = secrets.token_hex(16)
    owner.execute("INSERT INTO api_keys (key_hash, tenant_id) VALUES (%s, %s)", (hash_key(key), tenant))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 headers={"Authorization": f"Bearer {key}"}) as c:
        c.key = key
        yield c


def invoice(customer, amount="10.00"):
    return {"customer_id": customer, "lines": [{"description": "service", "quantity": "1", "unit_price": amount}]}


async def customer(api):
    r = await api.post("/v1/customers", json={"external_ref": secrets.token_hex(6)})
    return r.json()["id"]


async def test_spooled_while_down_issued_once_when_back(api, tenant, owner, spool_path, monkeypatch):
    c = await customer(api)                                   # also caches the API key
    with monkeypatch.context() as m:
        m.setattr(db, "tenant_tx", database_down)
        r = await api.post("/v1/invoices", json=invoice(c), headers={"Idempotency-Key": "order-0001"})
        assert r.status_code == 202, r.text
        ref = r.json()["reference"]
        again = await api.post("/v1/invoices", json=invoice(c), headers={"Idempotency-Key": "order-0001"})
        assert again.json()["reference"] == ref               # a retry while down is the same request
        assert len(list(spool_path.glob("sp_*.json"))) == 1
        assert (await api.get(f"/v1/spool/{ref}")).json()["status"] == "pending"

    assert await spool.drain() == 1
    status = (await api.get(f"/v1/spool/{ref}")).json()
    assert status["status"] == "issued" and status["number"].endswith("000001")
    assert list(spool_path.glob("sp_*.json")) == []
    # The client retries online once the database is back: same invoice, no second one.
    db._down_until = 0.0                                      # i.e. more than 2 s later
    online = await api.post("/v1/invoices", json=invoice(c), headers={"Idempotency-Key": "order-0001"})
    assert online.status_code == 201 and online.json()["replayed"] and online.json()["id"] == status["invoice_id"]
    assert await spool.drain() == 0
    assert owner.execute("SELECT count(*) AS n FROM invoices WHERE tenant_id = %s", (tenant,)).fetchone()["n"] == 1
    assert [f for f in verify_invoices(owner) if f.tenant_id == str(tenant)] == []


async def test_drained_in_the_order_accepted(api, tenant, owner, monkeypatch):
    c = await customer(api)
    with monkeypatch.context() as m:
        m.setattr(db, "tenant_tx", database_down)
        refs = [(await api.post("/v1/invoices", json=invoice(c, f"{i}.00"),
                                headers={"Idempotency-Key": f"order-{i:04d}"})).json()["reference"]
                for i in range(1, 6)]
    assert await spool.drain() == 5
    numbers = [(await api.get(f"/v1/spool/{r}")).json()["number"] for r in refs]
    assert numbers == sorted(numbers)


async def test_crash_after_issuing_before_deleting_the_file(api, tenant, owner, spool_path, monkeypatch):
    c = await customer(api)
    with monkeypatch.context() as m:
        m.setattr(db, "tenant_tx", database_down)
        ref = (await api.post("/v1/invoices", json=invoice(c), headers={"Idempotency-Key": "order-xxxx"})).json()["reference"]
    saved = (spool_path / f"{ref}.json").read_text()
    assert await spool.drain() == 1
    (spool_path / f"{ref}.json").write_text(saved)            # as if the worker died before unlink
    assert await spool.drain() == 0
    assert not (spool_path / f"{ref}.json").exists()
    assert owner.execute("SELECT count(*) AS n FROM invoices WHERE tenant_id = %s", (tenant,)).fetchone()["n"] == 1


async def test_unknown_customer_is_rejected_at_drain(api, tenant, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(db, "tenant_tx", database_down)
        ref = (await api.post("/v1/invoices", json=invoice("00000000-0000-4000-8000-000000000000"),
                              headers={"Idempotency-Key": "order-yyyy"})).json()["reference"]
    assert await spool.drain() == 0
    r = (await api.get(f"/v1/spool/{ref}")).json()
    assert (r["status"], r["detail"]) == ("rejected", "customer not found")


async def test_known_api_key_works_while_database_is_down(api, tenant, monkeypatch):
    await customer(api)                                       # key now cached
    h = hash_key(api.key)
    expired, t = tenancy._cache[h]
    tenancy._cache[h] = (0.0, t)                              # cache entry expired
    with monkeypatch.context() as m:
        m.setattr(tenancy, "system_tx", database_down)
        m.setattr(db, "tenant_tx", database_down)
        r = await api.post("/v1/invoices", json=invoice("00000000-0000-4000-8000-000000000000"),
                           headers={"Idempotency-Key": "order-zzzz"})
        assert r.status_code == 202
        unknown = await api.post("/v1/invoices", json=invoice("00000000-0000-4000-8000-000000000000"),
                                 headers={"Idempotency-Key": "order-zzzz", "Authorization": "Bearer never-seen"})
        assert unknown.status_code == 503                     # an unknown key is not let in


async def test_key_seen_by_another_api_process_works_while_down(api, tenant, monkeypatch):
    """Three API processes: the one handling this request may never have seen
    the key. The shared disk cache lets it in anyway; memory cache cleared to
    stand in for the other process."""
    await customer(api)                                       # looked up once, written to disk
    tenancy._cache.clear()
    with monkeypatch.context() as m:
        m.setattr(tenancy, "system_tx", database_down)
        m.setattr(db, "tenant_tx", database_down)
        r = await api.post("/v1/invoices", json=invoice("00000000-0000-4000-8000-000000000000"),
                           headers={"Idempotency-Key": "order-disk"})
        assert r.status_code == 202, r.text
