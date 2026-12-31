"""HTTP API. Every route resolves the tenant from the API key, then does all its
data access inside `tenant_tx`, so RLS scopes every query."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field

from . import db
from .services import customers, ingest, invoicing, ledger
from .services.tenancy import Tenant, tenant_for_key


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.open_pools()
    yield
    await db.close_pools()


app = FastAPI(title="Billing ledger", lifespan=lifespan)


@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
async def db_unavailable(request: Request, exc: Exception):
    return JSONResponse({"error": "database_unavailable", "detail": str(exc)[:200]}, status_code=503,
                        headers={"Retry-After": "1"})


@app.get("/healthz")
async def healthz():
    return {"ok": True}


async def current_tenant(authorization: Annotated[str | None, Header()] = None) -> Tenant:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer API key")
    tenant = await tenant_for_key(authorization.removeprefix("Bearer ").strip())
    if tenant is None:
        raise HTTPException(401, "unknown API key")
    return tenant


TenantDep = Annotated[Tenant, Depends(current_tenant)]


# --- Fairness --------------------------------------------------------------
# Each API process lets one tenant hold at most PER_TENANT of its DB pool at a
# time for ingestion. A tenant that sends more waits briefly, then gets 429
# with Retry-After, so its burst cannot starve other tenants' requests.
PER_TENANT = 3
_slots: dict[UUID, asyncio.Semaphore] = {}


@asynccontextmanager
async def tenant_slot(tenant_id: UUID, wait: float = 0.25):
    sem = _slots.setdefault(tenant_id, asyncio.Semaphore(PER_TENANT))
    try:
        await asyncio.wait_for(sem.acquire(), wait)
    except TimeoutError:
        raise HTTPException(429, "too many concurrent requests for this tenant",
                            headers={"Retry-After": "1"})
    try:
        yield
    finally:
        sem.release()


# --- Customers -------------------------------------------------------------
class CustomerIn(BaseModel):
    external_ref: str = Field(min_length=1, max_length=200)
    name: str | None = None
    email: str | None = None


@app.post("/v1/customers", status_code=201)
async def create_customer(body: CustomerIn, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        cid = await customers.create(conn, tenant.id, body.external_ref,
                                     {"name": body.name, "email": body.email})
    return {"id": cid}


@app.delete("/v1/customers/{customer_id}/personal-data")
async def erase_customer(customer_id: UUID, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        if not await customers.erase(conn, customer_id):
            raise HTTPException(404)
    return {"erased": True}


# --- Usage -----------------------------------------------------------------
class EventModel(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    revision: int = Field(default=0, ge=0)
    customer_id: UUID
    meter: str = Field(min_length=1, max_length=100)
    quantity: Decimal = Field(ge=0, max_digits=20, decimal_places=6)
    occurred_at: datetime


class BatchIn(BaseModel):
    events: list[EventModel] = Field(max_length=5000)


@app.post("/v1/usage")
async def post_usage(body: BatchIn, tenant: TenantDep):
    for e in body.events:
        if e.occurred_at.tzinfo is None:
            raise HTTPException(422, f"event {e.event_id}: occurred_at needs a timezone")
    async with tenant_slot(tenant.id):
        async with db.tenant_tx(tenant.id) as conn:
            return await ingest.ingest(conn, tenant.id, [ingest.EventIn(**e.model_dump()) for e in body.events])


# --- Invoices --------------------------------------------------------------
class ManualLine(BaseModel):
    description: str = Field(min_length=1, max_length=500)
    quantity: Decimal = Field(gt=0, max_digits=20, decimal_places=6)
    unit_price: Decimal = Field(max_digits=20, decimal_places=10)


class ManualInvoiceIn(BaseModel):
    customer_id: UUID
    lines: list[ManualLine] = Field(min_length=1, max_length=500)


@app.post("/v1/invoices", status_code=201)
async def create_invoice(body: ManualInvoiceIn, tenant: TenantDep,
                         idempotency_key: Annotated[str, Header(min_length=8, max_length=200)]):
    lines = [invoicing.LineIn(l.description, l.quantity, l.unit_price) for l in body.lines]
    key = f"manual:{idempotency_key}"
    async with db.tenant_tx(tenant.id) as conn:
        if not await (await conn.execute("SELECT 1 FROM customers WHERE id = %s", (body.customer_id,))).fetchone():
            raise HTTPException(404, "customer not found")
    try:
        async with db.tenant_tx(tenant.id) as conn:
            issued = await invoicing.issue(conn, tenant.id, customer_id=body.customer_id, lines=lines,
                                           request_key=key, currency=tenant.currency,
                                           fy_start_month=tenant.fy_start_month)
    except invoicing.DuplicateRequest:
        async with db.tenant_tx(tenant.id) as conn:
            issued = await invoicing.lookup(conn, tenant.id, key)
    return {"id": issued.id, "number": f"{issued.fy}-{issued.number:06d}", "fy": issued.fy,
            "sequence": issued.number, "total": str(issued.total), "replayed": not issued.created}


@app.get("/v1/invoices/{invoice_id}")
async def get_invoice(invoice_id: UUID, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        inv = await (await conn.execute("SELECT * FROM invoices WHERE id = %s", (invoice_id,))).fetchone()
        if not inv:
            raise HTTPException(404)
        lines = await (await conn.execute(
            """SELECT l.*, p.effective_from, p.recorded_at AS price_recorded_at, p.tiers
                 FROM invoice_lines l LEFT JOIN price_versions p ON p.id = l.price_version_id
                WHERE l.invoice_id = %s ORDER BY l.line_no""", (invoice_id,))).fetchall()
    return {"invoice": inv, "lines": lines}


@app.get("/v1/invoices/{invoice_id}/lines/{line_no}/usage")
async def get_line_usage(invoice_id: UUID, line_no: int, tenant: TenantDep, after: str = "", limit: int = 200):
    async with db.tenant_tx(tenant.id) as conn:
        rows = await (await conn.execute(
            """SELECT lu.event_id, lu.revision, lu.quantity AS billed_quantity, lu.original_month,
                      u.quantity AS event_quantity, u.occurred_at, u.received_at, u.meter
                 FROM invoice_line_usage lu
                 JOIN usage_events u ON u.tenant_id = lu.tenant_id AND u.event_id = lu.event_id
                                    AND u.revision = lu.revision
                WHERE lu.invoice_id = %s AND lu.line_no = %s AND lu.event_id > %s
                ORDER BY lu.event_id LIMIT %s""", (invoice_id, line_no, after, min(limit, 1000)))).fetchall()
    return {"events": rows, "next": rows[-1]["event_id"] if len(rows) == min(limit, 1000) else None}


# --- Balances --------------------------------------------------------------
@app.get("/v1/balances/{customer_id}")
async def get_balance(customer_id: UUID, tenant: TenantDep, on: date, as_of: datetime | None = None):
    async with db.tenant_tx(tenant.id) as conn:
        bal = await ledger.balance(conn, tenant.id, "AR", str(customer_id), on, as_of)
    return {"customer_id": customer_id, "on": on, "as_of": as_of, "receivable": str(bal)}
