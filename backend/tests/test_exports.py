"""CSV / Excel downloads through short-lived signed links."""
import csv
import io
import time

import httpx
import pytest

from app.main import app
from app.services import exports
from tests.test_api import client, new_customer  # noqa: F401  (client is a fixture)


async def invoice(client, customer, amount="10.00", key=None):
    r = await client.post("/v1/invoices", json={"customer_id": customer, "lines": [
        {"description": "service", "quantity": "1", "unit_price": amount}]},
        headers={"Idempotency-Key": key or f"exp-{time.time_ns()}"})
    assert r.status_code == 201, r.text
    return r.json()


async def download(client, dataset, fmt="csv", params=None):
    link = (await client.post("/v1/exports", json={"dataset": dataset, "format": fmt, "params": params or {}})).json()
    # The download itself needs no API key: the signed token is the authorisation.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as anon:
        return link, await anon.get(link["url"])


def rows_of(resp) -> list[list[str]]:
    text = resp.content.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text)))


def test_token_is_signed_and_expires():
    tok = exports.make_token("t1", "ledger", "csv", {"kind": "invoice"}, now=1000)
    assert exports.read_token(tok, now=1050)["p"] == {"kind": "invoice"}
    with pytest.raises(exports.ExportError, match="expired"):
        exports.read_token(tok, now=1000 + exports.TTL_SECONDS + 1)
    body, sig = tok.split(".")
    forged = exports._b64(exports._unb64(body).replace(b'"t1"', b'"t2"')) + "." + sig
    with pytest.raises(exports.ExportError, match="invalid"):
        exports.read_token(forged, now=1050)


async def test_invoices_and_ledger_csv(client):
    c = await new_customer(client)
    inv = [await invoice(client, c, f"{i}.50") for i in range(1, 4)]
    link, r = await download(client, "invoices")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert link["filename"].startswith("invoices-") and 'attachment; filename="invoices-' in r.headers["content-disposition"]
    rows = rows_of(r)
    assert rows[0][:3] == ["invoice_number", "financial_year", "number"]
    assert [row[2] for row in rows[1:]] == ["3", "2", "1"]                    # newest first
    assert [row[9] for row in rows[1:]] == ["3.50", "2.50", "1.50"] and rows[1][3] == inv[-1]["id"]

    _, r = await download(client, "ledger", params={"kind": "invoice"})
    led = rows_of(r)
    assert led[0][:4] == ["seq", "effective_date", "recorded_at", "kind"]
    assert len(led) == 4 and {row[7] for row in led[1:]} == {"AR"} and {row[9] for row in led[1:]} == {"REVENUE"}
    _, r = await download(client, "ledger", params={"upto_seq": 1})            # the time view's cap
    assert len(rows_of(r)) == 2


async def test_xlsx_opens_with_the_rows(client):
    from openpyxl import load_workbook
    c = await new_customer(client)
    await invoice(client, c, "99.99")
    _, r = await download(client, "invoices", "xlsx")
    assert r.status_code == 200 and r.headers["x-rows"] == "1" and r.headers["x-truncated"] == "no"
    ws = load_workbook(io.BytesIO(r.content)).active
    rows = list(ws.iter_rows(values_only=True))
    assert rows[0][0] == "invoice_number" and rows[1][9] == 99.99


async def test_customers_export_and_bad_requests(client):
    await client.post("/v1/customers", json={"external_ref": "exp-ada", "name": "Ada L", "email": "ada@x.test"})
    _, r = await download(client, "customers", params={"q": "exp-"})
    rows = rows_of(r)
    assert rows[1][0] == "exp-ada" and rows[1][2] == "Ada L" and rows[1][4] == "no"
    bad = await client.post("/v1/exports", json={"dataset": "secrets", "format": "csv"})
    assert bad.status_code == 422
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as anon:
        assert (await anon.get("/v1/exports/download", params={"token": "nope.nope"})).status_code == 403


async def test_a_link_only_ever_exports_its_own_tenant(client, owner):
    import uuid
    other = uuid.uuid4()
    owner.execute("INSERT INTO tenants (id, name) VALUES (%s, 'other co')", (other,))
    owner.execute("INSERT INTO customers (id, tenant_id, external_ref) VALUES (%s, %s, 'other-cust')", (uuid.uuid4(), other))
    c = await new_customer(client)
    await invoice(client, c)
    _, r = await download(client, "customers")
    assert "other-cust" not in r.text                                        # RLS applies to exports too
