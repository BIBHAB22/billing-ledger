"""The assistant: understanding questions, answering from the tenant's data.

No language model is involved, so answers are exact and repeatable and these
tests can check them word for word."""
import json
import time
from datetime import date

import pytest

from app.services import assistant
from app.services.assistant import classify, money, parse
from app.services.tenancy import Tenant
from tests.test_api import client, new_customer  # noqa: F401

TODAY = date(2027, 1, 1)


def kind(q: str) -> str:
    return classify(parse(q, TODAY))


@pytest.mark.parametrize("question, expected", [
    ("Give me an overview", "overview"),
    ("how are we doing?", "overview"),
    ("Who owes us the most?", "debtors"),
    ("show the top 10 debtors", "debtors"),
    ("what's outstanding", "debtors"),
    ("How much did we bill and collect in the last 3 months?", "revenue"),
    ("revenue in March 2026", "revenue"),
    ("what did we collect last month", "revenue"),
    ("What is the cash balance on 2026-06-30?", "balance"),
    ("how much cash do we have", "balance"),
    ("show invoice 2026-000123", "invoice"),
    ("Tell me about customer cust-000042", "customer"),
    ("show the latest invoices", "recent_invoices"),
    ("how many customers and invoices do we have?", "counts"),
    ("Which months are closed?", "closes"),
    ("Is anything wrong in reconciliation?", "reconciliation"),
    ("show transaction seq 1000", "transaction"),
    ("hello", "help"),
    ("what's the weather", "unknown"),
])
def test_questions_are_understood(question, expected):
    assert kind(question) == expected


def test_what_a_question_names_is_read_out():
    assert parse("billed in the last six months", TODAY).last_months == 6
    assert parse("collected in march", TODAY).month == date(2026, 3, 1)          # latest March before today
    assert parse("revenue in dec 2025", TODAY).month == date(2025, 12, 1)
    assert parse("cash on 2026-06-30", TODAY).on == date(2026, 6, 30)
    assert parse("cash on 2026-06-30", TODAY).invoice is None                    # a date is not an invoice number
    assert parse("invoice 2025/42", TODAY).invoice == (2025, 42)
    assert parse("top five debtors", TODAY).top == 5


def test_money_is_exact_with_indian_grouping():
    assert money("13075650.70", "INR") == "₹1,30,75,650.70"
    assert money("999.5", "INR") == "₹999.50"
    assert money("-1234567.891", "INR") == "-₹12,34,567.89"
    assert money("1234567.5", "USD") == "1,234,567.50 USD"


async def invoice(client, customer, amount):
    r = await client.post("/v1/invoices", json={"customer_id": customer, "lines": [
        {"description": "service", "quantity": "1", "unit_price": amount}]},
        headers={"Idempotency-Key": f"as-{time.time_ns()}"})
    assert r.status_code == 201, r.text
    return r.json()


async def test_answers_come_from_the_tenants_data(client, tenant):
    t = Tenant(id=tenant, currency="INR", fy_start_month=4)
    r = await client.post("/v1/customers", json={"external_ref": "cust-900001", "name": "Ada L", "email": "a@x.test"})
    ada = r.json()["id"]
    other = await new_customer(client, "cust-900002")
    inv = await invoice(client, ada, "1500.00")
    await invoice(client, other, "20.00")

    k, a = await assistant.respond(t, "who owes us the most?")
    assert k == "debtors" and a.text.startswith("**Ada L** owes the most: **₹1,500.00**.")
    assert "2 customers owe **₹1,520.00** in total" in a.text

    k, a = await assistant.respond(t, f"show invoice {inv['number']}")
    assert k == "invoice" and "for **Ada L** (`cust-900001`)" in a.text and "**₹1,500.00**" in a.text

    k, a = await assistant.respond(t, "tell me about cust-900001")
    assert "- Invoices: 1" in a.text and "Owes now: **₹1,500.00**" in a.text
    assert "a@x.test" not in a.text

    k, a = await assistant.respond(t, "how many customers and invoices do we have?")
    assert "**2 invoices**" in a.text

    k, a = await assistant.respond(t, "show invoice 2026-999999")
    assert a.text.startswith("There is no invoice 2026-999999.")
    k, a = await assistant.respond(t, "customer cust-424242")
    assert a.text.startswith("There is no customer `cust-424242`.")


async def test_the_route_streams_an_answer(client):
    c = await new_customer(client)
    await invoice(client, c, "7.00")
    r = await client.post("/v1/assistant", json={"question": "show the latest invoices"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in r.text.split("\n\n") if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["tool", "text", "suggest", "done"]
    assert "₹7.00" in events[1]["text"] and events[-1]["kind"] == "recent_invoices"
    assert (await client.post("/v1/assistant", json={"question": ""})).status_code == 422
