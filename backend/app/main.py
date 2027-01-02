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
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field

from . import db, fairness
from .services import customers, ingest, invoicing, ledger, spool
from .services.tenancy import Tenant, tenant_for_key


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.open_pools()
    yield
    await db.close_pools()


app = FastAPI(title="Billing ledger", lifespan=lifespan)


class ShedOverBudget:
    """Plain ASGI middleware: a POST /v1/usage from a tenant whose event budget
    is already empty gets 429 before its body is read or parsed. Without this,
    a flood still cost the API processes the JSON parsing of every rejected
    batch. Plain ASGI rather than @app.middleware so streamed downloads and the
    assistant's event stream pass through untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "POST" and scope["path"].endswith("/v1/usage"):
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if auth[:7].lower() == "bearer ":
                tenant = await tenant_for_key(auth[7:].strip())
                if tenant is not None and (wait := event_budget.empty(tenant.id)):
                    await JSONResponse({"detail": "over this tenant's ingestion budget"}, status_code=429,
                                       headers={"Retry-After": str(wait)})(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(ShedOverBudget)


@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
async def db_unavailable(request: Request, exc: Exception):
    return JSONResponse({"error": "database_unavailable", "detail": str(exc)[:200]}, status_code=503,
                        headers={"Retry-After": "1"})


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# Declared as an HTTP bearer scheme so the docs page offers one "Authorize"
# button; auto_error=False keeps our own 401 message.
bearer = HTTPBearer(auto_error=False, description="API key; create one with `make key`")


async def current_tenant(creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None) -> Tenant:
    if creds is None:
        raise HTTPException(401, "missing bearer API key")
    tenant = await tenant_for_key(creds.credentials.strip())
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
# ...and, on top of that, a budget in events per second (app/fairness.py).
event_budget = fairness.EventBudget()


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
    # Charge the batch its size in events first: a flood is turned away here,
    # before it takes a connection (see app/fairness.py).
    wait = event_budget.check(tenant.id, len(body.events))
    if wait:
        raise HTTPException(429, f"over this tenant's ingestion budget of "
                                 f"{fairness.EVENTS_PER_SECOND:,.0f} events/s",
                            headers={"Retry-After": str(wait)})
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
    try:
        if db.probably_down():
            raise psycopg.OperationalError("database failed moments ago; not waiting for it")
        async with db.tenant_tx(tenant.id, timeout=2) as conn:
            if not await (await conn.execute("SELECT 1 FROM customers WHERE id = %s", (body.customer_id,))).fetchone():
                raise HTTPException(404, "customer not found")
        try:
            async with db.tenant_tx(tenant.id, timeout=2) as conn:
                issued = await invoicing.issue(conn, tenant.id, customer_id=body.customer_id, lines=lines,
                                               request_key=key, currency=tenant.currency,
                                               fy_start_month=tenant.fy_start_month)
        except invoicing.DuplicateRequest:
            async with db.tenant_tx(tenant.id, timeout=2) as conn:
                issued = await invoicing.lookup(conn, tenant.id, key)
    except (psycopg.OperationalError, PoolTimeout) as e:
        db.mark_down()
        # Database unreachable: accept the invoice into the durable spool. It is
        # numbered when the database is back (services/spool.py). If the commit
        # itself was lost, the drain finds the invoice by its request key.
        rec = spool.put(tenant.id, tenant.currency, tenant.fy_start_month, idempotency_key,
                        body.model_dump(mode="json"))
        return JSONResponse(status_code=202, content={
            "status": "spooled", "reference": rec["ref"], "accepted_at": rec["accepted_at"],
            "detail": "database unavailable; the invoice is accepted and will be numbered when it is back",
            "check": f"/v1/spool/{rec['ref']}", "reason": str(e)[:120]})
    return JSONResponse(status_code=201, content={
        "id": str(issued.id), "number": f"{issued.fy}-{issued.number:06d}", "fy": issued.fy,
        "sequence": issued.number, "total": str(issued.total), "replayed": not issued.created})


@app.get("/v1/spool/{ref}")
async def get_spooled(ref: str, tenant: TenantDep):
    """What became of an invoice accepted while the database was down."""
    try:
        async with db.tenant_tx(tenant.id, timeout=3) as conn:
            row = await (await conn.execute(
                """SELECT r.status, r.detail, r.accepted_at, r.drained_at, i.id, i.fy, i.number, i.total
                     FROM invoice_spool_results r LEFT JOIN invoices i ON i.id = r.invoice_id
                    WHERE r.ref = %s""", (ref,))).fetchone()
    except (psycopg.OperationalError, PoolTimeout):
        row = None
    if row:
        out = {"reference": ref, "status": row["status"], "detail": row["detail"],
               "accepted_at": row["accepted_at"], "drained_at": row["drained_at"]}
        if row["id"]:
            out |= {"invoice_id": row["id"], "number": f"{row['fy']}-{row['number']:06d}", "total": str(row["total"])}
        return out
    rec = spool.pending(ref)
    if rec is None or rec["tenant_id"] != str(tenant.id):
        raise HTTPException(404, "unknown reference")
    return {"reference": ref, "status": "pending", "accepted_at": rec["accepted_at"]}


@app.get("/v1/invoices")
async def list_invoices(tenant: TenantDep, page: int = 1, page_size: int = 50):
    """Invoices, newest first, one page at a time (exact totals; see explorer.invoice_page)."""
    from .services import explorer
    async with db.tenant_tx(tenant.id) as conn:
        return await explorer.invoice_page(conn, tenant.id, page, page_size)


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


ACCOUNT_CODES = {"AR", "REVENUE", "CASH", "CUSTOMER_CREDIT", "ADJUSTMENTS", "SUSPENSE"}


@app.get("/v1/accounts/{code}/balance")
async def get_account_balance(code: str, tenant: TenantDep, on: date, as_of: datetime | None = None,
                              customer_id: UUID | None = None):
    """Balance of one account on a date (valid time) as known at as_of (transaction
    time). Tenant-wide accounts (REVENUE, CASH) need no customer_id."""
    if code not in ACCOUNT_CODES:
        raise HTTPException(404, f"unknown account {code}")
    async with db.tenant_tx(tenant.id) as conn:
        bal = await ledger.balance(conn, tenant.id, code, str(customer_id) if customer_id else None, on, as_of)
    return {"account": code, "customer_id": customer_id, "on": on, "as_of": as_of, "balance": str(bal)}


# --- Prices ----------------------------------------------------------------
class TierModel(BaseModel):
    up_to: Decimal | None = Field(default=None, gt=0)
    unit_price: Decimal = Field(ge=0, max_digits=20, decimal_places=10)


class PriceIn(BaseModel):
    meter: str = Field(min_length=1, max_length=100)
    effective_from: date
    tiers: list[TierModel] = Field(min_length=1, max_length=20)
    note: str = ""


@app.post("/v1/prices", status_code=201)
async def create_price(body: PriceIn, tenant: TenantDep):
    """A new price version. effective_from may be in the past: invoices already
    issued do not change; the next close bills the difference as adjustments."""
    from uuid import uuid4
    from .domain.pricing import PriceVersion, Tier
    try:
        PriceVersion("check", body.effective_from, datetime.now(),
                     tuple(Tier(t.up_to, t.unit_price) for t in body.tiers))
    except ValueError as e:
        raise HTTPException(422, str(e))
    tiers = [{"up_to": None if t.up_to is None else str(t.up_to), "unit_price": str(t.unit_price)} for t in body.tiers]
    vid = uuid4()
    async with db.tenant_tx(tenant.id) as conn:
        import json
        row = await (await conn.execute(
            """INSERT INTO price_versions (id, tenant_id, meter, effective_from, tiers, note)
               VALUES (%s, %s, %s, %s, %s::jsonb, %s) RETURNING id, recorded_at""",
            (vid, tenant.id, body.meter, body.effective_from, json.dumps(tiers), body.note))).fetchone()
    return row


# --- Period close ----------------------------------------------------------
@app.post("/v1/periods/{month}/close", status_code=202)
async def start_close(month: date, tenant: TenantDep):
    from .services import close
    try:
        async with db.tenant_tx(tenant.id) as conn:
            run = await close.start(conn, tenant.id, month)
    except close.CloseError as e:
        raise HTTPException(409, str(e))
    return _run_view(run)


@app.get("/v1/close-runs/{run_id}")
async def get_close_run(run_id: UUID, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        run = await (await conn.execute("SELECT * FROM close_runs WHERE id = %s", (run_id,))).fetchone()
    if not run:
        raise HTTPException(404)
    return _run_view(run)


@app.post("/v1/close-runs/{run_id}/recalculate")
async def recalculate_close(run_id: UUID, tenant: TenantDep):
    from .services import close
    ok, detail = await close.recalculate(tenant.id, run_id)
    return {"identical": ok, "detail": detail}


def _run_view(run: dict) -> dict:
    out = dict(run)
    if out.get("result_hash") is not None:
        out["result_hash"] = bytes(out["result_hash"]).hex()
    return out


# --- Payments --------------------------------------------------------------
class PaymentIn(BaseModel):
    invoice_id: UUID
    amount: Decimal | None = Field(default=None, gt=0, max_digits=20, decimal_places=2)


@app.post("/v1/payments", status_code=202)
async def create_payment(body: PaymentIn, tenant: TenantDep,
                         idempotency_key: Annotated[str, Header(min_length=8, max_length=200)]):
    """Accepted, not done: a worker submits it to the provider and the outcome
    arrives by API response, lookup or notification."""
    from .services import payments
    try:
        async with db.tenant_tx(tenant.id) as conn:
            row, created = await payments.create(conn, tenant.id, body.invoice_id, body.amount, idempotency_key)
    except LookupError:
        raise HTTPException(404, "invoice not found")
    except payments.PaymentError as e:
        raise HTTPException(409, str(e))
    return {**row, "replayed": not created}


@app.get("/v1/payments/{payment_id}")
async def get_payment(payment_id: UUID, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        row = await (await conn.execute("SELECT * FROM payments WHERE id = %s", (payment_id,))).fetchone()
    if not row:
        raise HTTPException(404)
    return row


@app.post("/webhooks/provider")
async def provider_webhook(request: Request):
    """Signed by the provider; not an API-key route. Tenant comes from the charge."""
    import hashlib
    import hmac
    import json
    from .config import settings
    from .services import payments
    raw = await request.body()
    expected = hmac.new(settings.webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not settings.webhook_secret or not hmac.compare_digest(expected, request.headers.get("X-Provider-Signature", "")):
        raise HTTPException(401, "bad signature")
    event = json.loads(raw)
    try:
        tenant_id = UUID(event["charge"]["merchant"])
    except (KeyError, ValueError):
        raise HTTPException(422, "notification without a valid merchant")
    async with db.tenant_tx(tenant_id) as conn:
        result = await payments.on_notification(conn, tenant_id, event)
    return {"result": result}


@app.get("/v1/reconciliation")
async def get_reconciliation(tenant: TenantDep):
    import httpx

    from .services import reconcile
    from .services.provider_client import ProviderError, get_client
    try:
        return await reconcile.reconcile(tenant.id, get_client())
    except (ProviderError, httpx.HTTPError) as e:
        # Reconciling needs the provider's side; without it there is nothing to
        # compare. Our own side is still worth showing.
        async with db.tenant_tx(tenant.id) as conn:
            ours = {r["status"]: r["n"] for r in await (await conn.execute(
                "SELECT status, count(*) AS n FROM payments GROUP BY status")).fetchall()}
        return JSONResponse(status_code=503, headers={"Retry-After": "5"}, content={
            "error": "provider_unavailable", "ours": ours,
            "detail": f"The payment provider cannot be reached, so there is nothing to reconcile against: {e}"})


# --- UI: ledger explorer ---------------------------------------------------
@app.get("/v1/tenant")
async def get_tenant(tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        row = await (await conn.execute("SELECT id, name, currency, fy_start_month FROM tenants")).fetchone()
    return row



@app.get("/v1/dashboard")
async def get_dashboard(tenant: TenantDep, months: int = 12):
    from .services import explorer
    async with db.tenant_tx(tenant.id) as conn:
        return await explorer.dashboard(conn, tenant.id, max(1, min(months, 36)))


@app.get("/v1/ledger/summary")
async def ledger_summary(tenant: TenantDep, as_of: datetime | None = None):
    """Size of the ledger, and how much of it was known at `as_of` (time view)."""
    from .services import explorer
    async with db.tenant_tx(tenant.id) as conn:
        return await explorer.summary(conn, tenant.id, as_of)


@app.get("/v1/ledger/transactions")
async def ledger_transactions(tenant: TenantDep, from_seq: int = 1, limit: int = 100, upto_seq: int | None = None,
                              kind: str | None = None, account: str | None = None, customer_id: UUID | None = None,
                              eff_from: date | None = None, eff_to: date | None = None):
    """Unfiltered: transactions from_seq..from_seq+limit-1 (row i is seq i).
    Filtered: the next matches at or after from_seq; continue from next_seq.
    upto_seq caps the view, e.g. at what was known at a past moment."""
    from .services import explorer
    async with db.tenant_tx(tenant.id) as conn:
        top = await explorer.head(conn, tenant.id)
        return await explorer.transactions(
            conn, tenant.id, from_seq=from_seq, limit=limit, upto_seq=min(upto_seq or top, top), kind=kind,
            account=account, customer_id=str(customer_id) if customer_id else None, eff_from=eff_from, eff_to=eff_to)


# --- UI: customers and notes (conflicting edits) ---------------------------
@app.get("/v1/customers")
async def list_customers(tenant: TenantDep, q: str = "", page: int = 1, page_size: int = 25):
    """Customers by external reference (prefix search), or one by id, one page
    at a time, with the total so the UI can say "page 3 of 2,491". Names are
    decrypted only for the page returned; they cannot be searched, because
    they are only stored encrypted."""
    q = q.strip()
    page_size = max(1, min(page_size, 100))
    page = max(1, page)
    try:
        by_id = UUID(q)
    except ValueError:
        by_id = None
    if by_id:
        where, args = "c.id = %s", (by_id,)
    else:
        where, args = "c.external_ref LIKE %s", (q.replace("%", r"\%").replace("_", r"\_") + "%",)
    async with db.tenant_tx(tenant.id) as conn:
        total = (await (await conn.execute(f"SELECT count(*) AS n FROM customers c WHERE {where}", args)).fetchone())["n"]
        pages = max(1, -(-total // page_size))
        page = min(page, pages)
        rows = await (await conn.execute(
            f"""SELECT c.id, c.external_ref, c.erased_at, c.pii_cipher, k.dek
                  FROM customers c LEFT JOIN customer_keys k ON k.customer_id = c.id
                 WHERE {where} ORDER BY c.external_ref LIMIT %s OFFSET %s""",
            (*args, page_size, (page - 1) * page_size))).fetchall()
        everyone = total if not q else (await (await conn.execute("SELECT count(*) AS n FROM customers")).fetchone())["n"]
    out = []
    for r in rows:
        pii = customers.decrypt(r["id"], r["pii_cipher"], r["dek"])
        out.append({"id": r["id"], "external_ref": r["external_ref"], "erased": r["erased_at"] is not None,
                    "name": (pii or {}).get("name"), "email": (pii or {}).get("email")})
    return {"customers": out, "total": everyone, "matches": total, "page": page, "pages": pages,
            "page_size": page_size}


@app.get("/v1/customers/{customer_id}")
async def get_customer(customer_id: UUID, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        row = await (await conn.execute(
            "SELECT id, external_ref, erased_at, created_at FROM customers WHERE id = %s", (customer_id,))).fetchone()
        if not row:
            raise HTTPException(404)
        pii = await customers.read_pii(conn, customer_id)
    return {**row, "personal_data": pii}


class NoteIn(BaseModel):
    body: str = Field(max_length=20000)
    updated_by: str = Field(min_length=1, max_length=100)


async def _note(conn, customer_id: UUID) -> dict:
    row = await (await conn.execute(
        "SELECT body, version, updated_by, updated_at FROM customer_notes WHERE customer_id = %s",
        (customer_id,))).fetchone()
    return row or {"body": "", "version": 0, "updated_by": "", "updated_at": None}


@app.get("/v1/customers/{customer_id}/notes")
async def get_notes(customer_id: UUID, tenant: TenantDep):
    async with db.tenant_tx(tenant.id) as conn:
        return await _note(conn, customer_id)


@app.put("/v1/customers/{customer_id}/notes")
async def put_notes(customer_id: UUID, body: NoteIn, tenant: TenantDep,
                    if_match: Annotated[int, Header(alias="If-Match")]):
    """Optimistic concurrency: save only if the note is still at the version the
    editor started from. Otherwise 409 with what is there now, so the editor
    can show both and nobody's text is silently overwritten."""
    async with db.tenant_tx(tenant.id) as conn:
        if not await (await conn.execute("SELECT 1 FROM customers WHERE id = %s", (customer_id,))).fetchone():
            raise HTTPException(404, "customer not found")
        if if_match == 0:
            row = await (await conn.execute(
                """INSERT INTO customer_notes (customer_id, tenant_id, body, version, updated_by, updated_at)
                   VALUES (%s, %s, %s, 1, %s, now()) ON CONFLICT (customer_id) DO NOTHING
                   RETURNING body, version, updated_by, updated_at""",
                (customer_id, tenant.id, body.body, body.updated_by))).fetchone()
        else:
            row = await (await conn.execute(
                """UPDATE customer_notes SET body = %s, version = version + 1, updated_by = %s, updated_at = now()
                    WHERE customer_id = %s AND version = %s RETURNING body, version, updated_by, updated_at""",
                (body.body, body.updated_by, customer_id, if_match))).fetchone()
        if row is None:
            current = await _note(conn, customer_id)
            return JSONResponse(status_code=409, content={
                "error": "edit_conflict", "detail": f"the note changed since version {if_match}",
                "current": jsonable_encoder(current)})
    return row


# --- UI: period closes and live progress -----------------------------------
@app.get("/v1/close-runs")
async def list_close_runs(tenant: TenantDep, limit: int = 20):
    async with db.tenant_tx(tenant.id) as conn:
        runs = await (await conn.execute(
            "SELECT * FROM close_runs ORDER BY started_at DESC LIMIT %s", (min(limit, 100),))).fetchall()
        periods = await (await conn.execute(
            "SELECT month, status FROM periods ORDER BY month DESC LIMIT 3")).fetchall()
    return {"runs": [_run_view(r) for r in runs], "recent_periods": periods}


@app.get("/events/close-runs/{run_id}")
async def close_run_events(run_id: UUID, tenant: TenantDep, request: Request):
    """Server-sent events with the close's progress. Every event carries the
    whole state (read from the database), so a client that reconnects, or
    reloads the page, just carries on from the next event; nothing is lost."""
    import json as _json

    from fastapi.responses import StreamingResponse
    from fastapi.encoders import jsonable_encoder as enc

    async def stream():
        last, idle = None, 0.0
        yield "retry: 1000\n\n"
        while not await request.is_disconnected():
            try:
                async with db.tenant_tx(tenant.id, timeout=2) as conn:
                    run = await (await conn.execute("SELECT * FROM close_runs WHERE id = %s", (run_id,))).fetchone()
            except (psycopg.OperationalError, PoolTimeout):
                yield "event: degraded\ndata: {\"detail\": \"database unavailable, retrying\"}\n\n"
                await asyncio.sleep(1)
                continue
            if run is None:
                yield "event: error\ndata: {\"detail\": \"unknown close run\"}\n\n"
                return
            view = enc(_run_view(run))
            if view != last:
                yield f"event: progress\ndata: {_json.dumps(view)}\n\n"
                last, idle = view, 0.0
                if run["status"] in ("done", "failed"):
                    return
            elif (idle := idle + 0.5) >= 15:
                yield ": keep-alive\n\n"              # proxies drop silent connections
                idle = 0.0
            await asyncio.sleep(0.5)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- Downloads (CSV / Excel) ----------------------------------------------
class ExportIn(BaseModel):
    dataset: str
    format: str = "csv"
    params: dict = Field(default_factory=dict)


@app.post("/v1/exports")
async def create_export(body: ExportIn, tenant: TenantDep):
    """A signed, two-minute download link for one export, so the browser can
    download natively however large the file (see services/exports.py)."""
    from .services import exports
    allowed = {"kind", "account", "customer_id", "eff_from", "eff_to", "upto_seq", "q"}
    params = {k: v for k, v in body.params.items() if k in allowed and v not in (None, "")}
    try:
        token = exports.make_token(tenant.id, body.dataset, body.format, params)
    except exports.ExportError as e:
        raise HTTPException(422, str(e))
    return {"url": f"/v1/exports/download?token={token}", "expires_in": exports.TTL_SECONDS,
            "filename": f"{body.dataset}-{date.today().isoformat()}.{body.format}"}


@app.get("/v1/exports/download")
async def download_export(token: str):
    from fastapi.responses import StreamingResponse

    from .services import exports
    try:
        claims = exports.read_token(token)
    except exports.ExportError as e:
        raise HTTPException(403, str(e))
    tenant_id, dataset, fmt, params = claims["t"], claims["d"], claims["f"], claims["p"]
    name = f"{dataset}-{date.today().isoformat()}.{fmt}"
    if fmt == "csv":
        return StreamingResponse(exports.stream_csv(tenant_id, dataset, params), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"'})
    f, rows, cut = await exports.build_xlsx(tenant_id, dataset, params)

    def chunks():
        with f:
            while block := f.read(256 * 1024):
                yield block
    return StreamingResponse(chunks(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{name}"',
                                      "X-Rows": str(rows), "X-Truncated": "yes" if cut else "no"})


# --- Assistant (read-only questions about this tenant's data) -------------
class AssistantIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


@app.post("/v1/assistant")
async def ask_assistant(body: AssistantIn, tenant: TenantDep):
    """Answers from the tenant's own data with retrieval and answer templates,
    no language model (see services/assistant.py). Streams server-sent events."""
    from fastapi.responses import StreamingResponse

    from .services import assistant
    return StreamingResponse(assistant.answer(tenant, body.question), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
