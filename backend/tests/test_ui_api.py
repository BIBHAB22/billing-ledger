"""Endpoints the React UI relies on."""
import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from app.db import tenant_tx
from app.domain.ledger import Posting
from app.services import ledger
from tests.test_api import client, new_customer  # noqa: F401  (client is a fixture)


async def post(tenant, key, cust=None, amount="1.00", kind="test", eff=date(2026, 3, 1)):
    async with tenant_tx(tenant) as conn:
        return await ledger.post(conn, tenant, idempotency_key=key, kind=kind, effective_date=eff,
                                 postings=[Posting("AR" if cust else "CASH", cust, Decimal(amount)),
                                           Posting("REVENUE", None, -Decimal(amount))])


async def test_rows_are_seqs_and_time_view_hides_later_transactions(client, tenant):
    posted = [await post(tenant, f"k{i}") for i in range(12)]
    s = (await client.get("/v1/ledger/summary")).json()
    assert (s["head_seq"], s["visible_seq"]) == (12, 12)

    page = (await client.get("/v1/ledger/transactions", params={"from_seq": 5, "limit": 4})).json()
    assert [r["seq"] for r in page["rows"]] == [5, 6, 7, 8]
    assert page["rows"][0]["entries"][0][0] == "CASH"

    # As known just after the 7th posting: seqs 8..12 did not exist yet.
    as_of = posted[6].recorded_at.isoformat()
    s = (await client.get("/v1/ledger/summary", params={"as_of": as_of})).json()
    assert s["visible_seq"] == 7
    capped = (await client.get("/v1/ledger/transactions",
                               params={"from_seq": 6, "limit": 10, "upto_seq": s["visible_seq"]})).json()
    assert [r["seq"] for r in capped["rows"]] == [6, 7]
    before_all = (await client.get("/v1/ledger/summary", params={"as_of": "2000-01-01T00:00:00Z"})).json()
    assert before_all["visible_seq"] == 0


async def test_filters_page_forward(client, tenant):
    cust = str(uuid4())
    for i in range(30):
        await post(tenant, f"k{i}", cust=cust if i % 3 == 0 else None, kind="invoice" if i % 2 else "receipt")
    by_customer = (await client.get("/v1/ledger/transactions", params={"customer_id": cust, "limit": 4})).json()
    assert [r["seq"] for r in by_customer["rows"]] == [1, 4, 7, 10] and by_customer["next_seq"] == 11
    more = (await client.get("/v1/ledger/transactions",
                             params={"customer_id": cust, "limit": 100, "from_seq": 11})).json()
    assert [r["seq"] for r in more["rows"]] == [13, 16, 19, 22, 25, 28] and more["done"]
    kinds = (await client.get("/v1/ledger/transactions", params={"kind": "invoice", "account": "REVENUE"})).json()
    assert {r["kind"] for r in kinds["rows"]} == {"invoice"} and len(kinds["rows"]) == 15


async def test_note_edit_conflict_loses_nobodys_text(client):
    c = await new_customer(client)
    url = f"/v1/customers/{c}/notes"
    assert (await client.get(url)).json()["version"] == 0
    ada = await client.put(url, json={"body": "Prefers invoices by post", "updated_by": "ada"},
                           headers={"If-Match": "0"})
    assert ada.status_code == 200 and ada.json()["version"] == 1
    # Both opened version 1; Grace saves first.
    grace = await client.put(url, json={"body": "Net 30 agreed", "updated_by": "grace"}, headers={"If-Match": "1"})
    assert grace.json()["version"] == 2
    late = await client.put(url, json={"body": "Prefers invoices by email", "updated_by": "ada"},
                            headers={"If-Match": "1"})
    assert late.status_code == 409
    assert late.json()["current"]["body"] == "Net 30 agreed" and late.json()["current"]["updated_by"] == "grace"
    # Ada merges and saves on top of what she has now seen.
    merged = await client.put(url, json={"body": "Net 30 agreed; invoices by email", "updated_by": "ada"},
                              headers={"If-Match": "2"})
    assert merged.status_code == 200 and merged.json()["version"] == 3
    # Two first-ever saves racing: only one wins, the other is told.
    c2 = await new_customer(client)
    a, b = await asyncio.gather(*(client.put(f"/v1/customers/{c2}/notes", json={"body": t, "updated_by": t},
                                             headers={"If-Match": "0"}) for t in ("x", "y")))
    assert sorted([a.status_code, b.status_code]) == [200, 409]


async def test_close_progress_stream_ends_with_final_state(client, tenant, owner):
    run_id = uuid4()
    owner.execute("""INSERT INTO close_runs (id, tenant_id, month, status, cutoff_at, customers_total, customers_done)
                     VALUES (%s, %s, '2026-01-01', 'done', now(), 3, 3)""", (run_id, tenant))
    async with client.stream("GET", f"/events/close-runs/{run_id}") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        body = "".join([chunk async for chunk in r.aiter_text()])
    data = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ")]
    assert data[-1]["status"] == "done" and data[-1]["customers_done"] == 3
    listed = (await client.get("/v1/close-runs")).json()["runs"]
    assert listed[0]["id"] == str(run_id)


async def test_dashboard_adds_up_without_scanning(client, tenant, owner):
    from app.services import rollups
    cust = str(uuid4())
    await post(tenant, "inv1", cust=cust, amount="100.00")            # invoice: AR +100 / REVENUE -100
    async with tenant_tx(tenant) as conn:
        await ledger.post(conn, tenant, idempotency_key="rcpt1", kind="receipt", effective_date=date.today(),
                          postings=[Posting("CASH", None, Decimal("60.00")), Posting("AR", cust, Decimal("-60.00"))])
    await rollups.seal(tenant)                                         # nothing to seal yet: all this month
    d = (await client.get("/v1/dashboard", params={"months": 3})).json()
    assert d["balances"] == {"cash": "60.00", "revenue": "100.00", "receivable": "40.00"}
    assert len(d["months"]) == 3 and d["series"]["cash_in"][-1] == "60.00"


async def test_customer_list_names_search_and_erasure(client):
    r = await client.post("/v1/customers", json={"external_ref": "zz-ada-001", "name": "Ada L", "email": "ada@x.test"})
    cid = r.json()["id"]
    await client.post("/v1/customers", json={"external_ref": "zz-bob-002", "name": "Bob", "email": "b@x.test"})
    found = (await client.get("/v1/customers", params={"q": "zz-ada"})).json()
    assert [c["name"] for c in found["customers"]] == ["Ada L"] and found["total"] >= 2 and found["matches"] == 1
    assert (await client.get("/v1/customers", params={"q": cid})).json()["customers"][0]["external_ref"] == "zz-ada-001"
    assert (await client.get("/v1/customers", params={"q": "zz_"})).json()["customers"] == []   # _ is literal
    await client.delete(f"/v1/customers/{cid}/personal-data")
    gone = (await client.get("/v1/customers", params={"q": "zz-ada"})).json()["customers"][0]
    assert gone["erased"] and gone["name"] is None and gone["email"] is None


async def test_customer_pages(client):
    for i in range(7):
        await client.post("/v1/customers", json={"external_ref": f"pg-{i:02d}", "name": f"P {i}"})
    p1 = (await client.get("/v1/customers", params={"q": "pg-", "page_size": 3})).json()
    p3 = (await client.get("/v1/customers", params={"q": "pg-", "page_size": 3, "page": 3})).json()
    assert (p1["matches"], p1["pages"], [c["external_ref"] for c in p1["customers"]]) == (7, 3, ["pg-00", "pg-01", "pg-02"])
    assert [c["external_ref"] for c in p3["customers"]] == ["pg-06"]
    past = (await client.get("/v1/customers", params={"q": "pg-", "page_size": 3, "page": 99})).json()
    assert past["page"] == 3                                 # clamped to the last page


async def test_invoice_pages_are_number_ranges_newest_first(client, owner, tenant):
    c = await new_customer(client)
    for i in range(7):
        r = await client.post("/v1/invoices", json={"customer_id": c, "lines": [
            {"description": "x", "quantity": "1", "unit_price": f"{i + 1}.00"}]}, headers={"Idempotency-Key": f"inv-page-{i:04d}"})
        assert r.status_code == 201
    p1 = (await client.get("/v1/invoices", params={"page_size": 3})).json()
    p3 = (await client.get("/v1/invoices", params={"page_size": 3, "page": 3})).json()
    assert (p1["total"], p1["pages"]) == (7, 3)
    assert [i["number"] for i in p1["invoices"]] == [7, 6, 5] and [i["number"] for i in p3["invoices"]] == [1]
    assert p1["invoices"][0]["total"] == "7.00" and p1["invoices"][0]["source"] == "API" and p1["invoices"][0]["lines"] == 1
    # Two financial years: positions continue across the boundary, newest year first.
    fy = p1["years"][0]["fy"]
    owner.execute("INSERT INTO invoice_counters (tenant_id, fy, last_number) VALUES (%s, %s, 2)", (tenant, fy - 1))
    inv = owner.execute("SELECT * FROM invoices WHERE tenant_id = %s AND number <= 2", (tenant,)).fetchall()
    for row in inv:                                            # copies numbered 1..2 in the earlier year
        owner.execute("""INSERT INTO invoices (id, tenant_id, customer_id, fy, number, kind, currency, total, request_key)
                         VALUES (gen_random_uuid(), %s, %s, %s, %s, 'invoice', 'INR', %s, %s)""",
                      (tenant, row["customer_id"], fy - 1, row["number"], row["total"], f"old:{row['number']}"))
    both = (await client.get("/v1/invoices", params={"page_size": 4, "page": 2})).json()
    assert both["total"] == 9 and [(i["fy"], i["number"]) for i in both["invoices"]] == [(fy, 3), (fy, 2), (fy, 1), (fy - 1, 2)]
