"""The in-app assistant: answers questions about one tenant's billing data,
with no language model and no outside service.

How it works (retrieval plus answer templates):
  1. Understand: read the question for things it names (an invoice number
     like 2026-000123, a customer reference like cust-000042, a ledger seq, a
     date, an account, a period such as "last 3 months") and score it against
     a fixed set of question kinds by their keywords.
  2. Retrieve: run the queries for that kind inside the tenant's own
     transaction, so row-level security applies exactly as on the pages.
  3. Answer: fill a template with the figures, as Markdown (sentences, lists,
     small tables), plus follow-up questions to click.

Everything is read-only, exact (Decimal, never float) and deterministic: the
same question over the same data gives the same answer. The price is that it
only understands the kinds of question below; anything else gets a list of
what it can answer.

The answer streams as server-sent events: "status" (while a slow lookup
runs), "tool" (what it looked up), "text" (the answer), "suggest", "done".
"""
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import AsyncIterator
from uuid import UUID

from .. import db
from . import customers as cust_svc

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], start=1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
            "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20}
ACCOUNTS = {"cash": "CASH", "bank": "CASH", "revenue": "REVENUE", "receivable": "AR", "ar": "AR",
            "adjustment": "ADJUSTMENTS", "adjustments": "ADJUSTMENTS", "suspense": "SUSPENSE"}

HELP_EXAMPLES = [
    "Give me an overview",
    "Who owes us the most?",
    "How much did we bill and collect in the last 3 months?",
    "Show the latest invoices",
    "Which months are closed?",
    "What is the cash balance on 2026-06-30?",
    "How many customers and invoices do we have?",
    "Is anything wrong in reconciliation?",
]


# --------------------------------------------------------------------------
# 1. Understanding the question
# --------------------------------------------------------------------------
@dataclass
class Parsed:
    text: str
    invoice: tuple[int, int] | None = None
    customer_ref: str | None = None
    customer_id: UUID | None = None
    seq: int | None = None
    on: date | None = None
    month: date | None = None
    last_months: int | None = None
    top: int | None = None
    account: str | None = None
    words: set[str] = field(default_factory=set)


def _num(s: str) -> int:
    return int(s) if s.isdigit() else WORD_NUM[s]


NUM = r"(\d+|" + "|".join(WORD_NUM) + r")"


def parse(question: str, today: date) -> Parsed:
    t = question.lower().strip()
    p = Parsed(text=t, words=set(re.findall(r"[a-z]+", t)))
    if m := re.search(r"\b(20\d\d)-(\d\d)-(\d\d)\b", t):
        try:
            p.on = date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            pass
    if m := re.search(r"\b(20\d\d)[-/](\d{1,6})\b(?![-/]\d)", t):
        if not (p.on and m[0] in t[t.find(str(p.on.year)):][:10]):
            p.invoice = (int(m[1]), int(m[2]))
    if m := re.search(r"\bcust-\d+\b", t):
        p.customer_ref = m[0]
    if m := re.search(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", t):
        p.customer_id = UUID(m[0])
    if m := re.search(r"\b(?:seq(?:uence)?|transaction|txn)\s*(?:no\.?|number|#)?\s*(\d+)\b", t):
        p.seq = int(m[1])
    if m := re.search(r"\b(?:last|past|previous)\s+" + NUM + r"\s+months?\b", t):
        p.last_months = _num(m[1])
    elif re.search(r"\b(?:this|current) month\b", t):
        p.month = today.replace(day=1)
    elif re.search(r"\b(?:last|previous) month\b", t):
        p.month = _add_months(today.replace(day=1), -1)
    elif re.search(r"\b(?:this|last|past) (?:year|12 months)\b", t):
        p.last_months = 12
    if p.month is None and p.last_months is None and (
            m := re.search(r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\b\.?,?\s*(20\d\d)?", t)):
        if not (m[1] == "may" and not m[2] and re.search(r"\bmay (i|we|you)\b", t)):
            mo = MONTHS[m[1]]
            yr = int(m[2]) if m[2] else (today.year if mo <= today.month else today.year - 1)
            p.month = date(yr, mo, 1)
    if m := re.search(r"\btop\s+" + NUM + r"\b", t):
        p.top = _num(m[1])
    for w, code in ACCOUNTS.items():
        if w in p.words:
            p.account = code
            break
    return p


# Keywords per kind of question. Things the question names (an invoice
# number, a customer, a seq) decide first; otherwise the kind whose keywords
# appear most wins.
KINDS: dict[str, set[str]] = {
    "debtors": {"owe", "owes", "owed", "owing", "outstanding", "unpaid", "debtor", "debtors", "overdue", "due",
                "receivable", "receivables", "arrears"},
    "revenue": {"bill", "billed", "billing", "revenue", "invoiced", "collect", "collected", "collection",
                "collections", "received", "receipts", "income", "sales", "earn", "earned", "trend", "monthly"},
    "balance": {"balance", "balances"},
    "reconciliation": {"reconcile", "reconciliation", "reconciled", "mismatch", "mismatches", "provider",
                       "discrepancy", "discrepancies"},
    "closes": {"close", "closes", "closed", "closing", "period", "periods"},
    "recent_invoices": {"latest", "recent", "newest"},
    "counts": {"many", "count"},
    "overview": {"overview", "summary", "summarise", "summarize", "doing", "dashboard", "kpi", "kpis", "status",
                 "health", "snapshot"},
    "help": {"help", "hi", "hello", "hey"},
}


def classify(p: Parsed) -> str:
    if p.invoice:
        return "invoice"
    if p.customer_ref or p.customer_id:
        return "customer"
    if p.seq is not None:
        return "transaction"
    s = {k: len(p.words & kw) for k, kw in KINDS.items()}
    if "month end" in p.text:
        s["closes"] += 1
    if ("invoices" in p.words or "invoice" in p.words) and ("last" in p.words or "show" in p.words) \
            and not s["revenue"]:
        s["recent_invoices"] += 1
    if p.account == "AR":
        s["debtors"] += 1
    if s["balance"] and p.account:
        s["balance"] += 2
    if p.account in ("CASH", "REVENUE") and (p.on or "much" in p.words) and not (p.last_months or p.month):
        s["balance"] += 1
    if s["help"]:
        s["help"] = 0.5                                # a weak signal: wins only when nothing else does
    best = max(s, key=lambda k: s[k])
    return best if s[best] > 0 else "unknown"


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------
def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _indian(whole: str) -> str:
    if len(whole) <= 3:
        return whole
    head, groups = whole[:-3], []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(([head] if head else []) + groups) + "," + whole[-3:]


def money(v, currency: str) -> str:
    d = Decimal(str(v)).quantize(Decimal("0.01"))
    whole, frac = f"{abs(d):.2f}".split(".")
    sign = "-" if d < 0 else ""
    if currency == "INR":
        return f"{sign}₹{_indian(whole)}.{frac}"
    return f"{sign}{int(whole):,}.{frac} {currency}"


def month_name(d) -> str:
    if isinstance(d, str):
        d = date.fromisoformat(d[:10])
    return d.strftime("%b %Y")


def inv_no(fy: int, number: int) -> str:
    return f"{fy}-{number:06d}"


def table(head: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    return "\n".join(out + ["| " + " | ".join(str(c) for c in r) + " |" for r in rows])


@dataclass
class Answer:
    text: str
    looked_up: list[str] = field(default_factory=list)
    suggest: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# 2 and 3. Retrieval and answers, one function per kind of question
# --------------------------------------------------------------------------
async def _names(conn, ids) -> dict:
    ids = list({i for i in ids if i})
    if not ids:
        return {}
    rows = await (await conn.execute(
        """SELECT c.id, c.external_ref, c.pii_cipher, k.dek FROM customers c
             LEFT JOIN customer_keys k ON k.customer_id = c.id WHERE c.id = ANY(%s)""", (ids,))).fetchall()
    out = {}
    for r in rows:
        pii = cust_svc.decrypt(r["id"], r["pii_cipher"], r["dek"]) or {}
        out[r["id"]] = (r["external_ref"], pii.get("name") or "(personal data erased)")
    return out


async def a_overview(t, p, today) -> Answer:
    from .explorer import dashboard
    async with db.tenant_tx(t.id) as conn:
        d = await dashboard(conn, t.id, months=12)
        n_cust = (await (await conn.execute("SELECT count(*) AS n FROM customers")).fetchone())["n"]
        n_inv = (await (await conn.execute(
            "SELECT coalesce(sum(last_number), 0) AS n FROM invoice_counters")).fetchone())["n"]
    if not d["months"]:
        return Answer("There is no ledger activity yet.", ["dashboard"], HELP_EXAMPLES[:3])
    c = t.currency.strip()
    rev, cash, months = d["series"]["revenue"], d["series"]["cash_in"], d["months"]
    last = max((i for i, v in enumerate(rev) if Decimal(v) != 0), default=None)
    b = d["balances"]
    lines = ["**Overview**", "",
             f"- Cash received in total: **{money(b['cash'], c)}**",
             f"- Billed in total (revenue): **{money(b['revenue'], c)}**",
             f"- Still owed by customers: **{money(b['receivable'], c)}**",
             f"- {n_cust:,} customers and {n_inv:,} invoices"]
    if last is not None:
        lines.append(f"- Latest billed month: {month_name(months[last])}: **{money(rev[last], c)}** billed, "
                     f"**{money(cash[last], c)}** collected")
    return Answer("\n".join(lines), ["dashboard", "customers", "invoice counters"],
                  ["Who owes us the most?", "How much did we bill and collect in the last 3 months?",
                   "Which months are closed?"])


async def a_revenue(t, p, today) -> Answer:
    from .explorer import dashboard
    async with db.tenant_tx(t.id) as conn:
        d = await dashboard(conn, t.id, months=12)
    c = t.currency.strip()
    months = [m if isinstance(m, date) else date.fromisoformat(str(m)[:10]) for m in d["months"]]
    if not months:
        return Answer("There is no ledger activity yet.", ["dashboard"])
    rev = [Decimal(v) for v in d["series"]["revenue"]]
    if p.month:
        want = [p.month]
    else:
        # "the last 3 months" = the three most recent months that have billing
        n = max(1, min(p.last_months or 3, 12))
        billed = [i for i, v in enumerate(rev) if v != 0]
        end = billed[-1] if billed else len(months) - 1
        want = months[max(0, end - n + 1): end + 1]
    idx = [months.index(m) for m in want if m in months]
    if not idx:
        return Answer(f"I have monthly figures for {month_name(months[0])} to {month_name(months[-1])}; "
                      f"{', '.join(month_name(m) for m in want)} is outside that range.", ["dashboard"])
    rows, tb, tc = [], Decimal(0), Decimal(0)
    for i in idx:
        b, cc = rev[i], Decimal(d["series"]["cash_in"][i])
        tb, tc = tb + b, tc + cc
        rows.append([month_name(months[i]), money(b, c), money(cc, c), f"{d['series']['invoices'][i]:,}"])
    span = month_name(months[idx[0]]) if len(idx) == 1 else \
        f"{month_name(months[idx[0]])} to {month_name(months[idx[-1]])}"
    text = [f"**{span}:** billed **{money(tb, c)}**, collected **{money(tc, c)}**"
            + (f" ({tc / tb * 100:.1f}% of the amount billed)." if tb else "."), ""]
    if len(idx) > 1:
        text += [table(["Month", "Billed", "Collected", "Invoices"], rows), ""]
    text.append("Billed is the revenue posted by invoices for that month; collected is the cash received in it.")
    if any(rev[i] == 0 for i in idx):
        text.append("A month with nothing billed has usually not been closed yet.")
    return Answer("\n".join(text), ["dashboard (monthly rollups)"],
                  ["Who owes us the most?", "Which months are closed?", "Give me an overview"])


async def a_debtors(t, p, today) -> Answer:
    n = max(1, min(p.top or 5, 25))
    async with db.tenant_tx(t.id, timeout=60) as conn:
        rows = await (await conn.execute(
            """WITH owed AS (
                 SELECT a.customer_id, sum(e.amount) AS bal
                   FROM accounts a JOIN ledger_entries e ON e.account_id = a.id
                  WHERE a.code = 'AR' AND a.customer_id IS NOT NULL
                  GROUP BY a.customer_id HAVING sum(e.amount) > 0)
               SELECT customer_id, bal, count(*) OVER () AS owing, sum(bal) OVER () AS total
                 FROM owed ORDER BY bal DESC LIMIT %s""", (n,))).fetchall()
        names = await _names(conn, [r["customer_id"] for r in rows])
    c = t.currency.strip()
    if not rows:
        return Answer("Nobody owes anything right now: every customer's receivable is settled.",
                      ["receivable accounts (ledger)"])
    tab = [[i + 1, names[r["customer_id"]][1], f"`{names[r['customer_id']][0]}`", money(r["bal"], c)]
           for i, r in enumerate(rows)]
    top_ref = names[rows[0]["customer_id"]][0]
    return Answer(
        f"**{names[rows[0]['customer_id']][1]}** owes the most: **{money(rows[0]['bal'], c)}**.\n\n"
        + table(["#", "Customer", "Reference", "Owes"], tab)
        + f"\n\n{rows[0]['owing']:,} customers owe **{money(rows[0]['total'], c)}** in total "
          "(each customer's receivable balance in the ledger: invoices minus payments).",
        ["receivable balance of every customer (ledger)"],
        [f"Tell me about customer {top_ref}", "Show the top 10 debtors", "Give me an overview"])


async def a_balance(t, p, today) -> Answer:
    from .ledger import balance
    code = p.account or "CASH"
    if code == "AR":
        return await a_debtors(t, p, today)
    on = p.on or today
    async with db.tenant_tx(t.id) as conn:
        bal = await balance(conn, t.id, code, None, on)
    c = t.currency.strip()
    shown = -bal if code == "REVENUE" else bal
    label = {"CASH": "Cash", "REVENUE": "Revenue billed to date", "ADJUSTMENTS": "Adjustments",
             "SUSPENSE": "Suspense"}[code]
    note = ("Revenue is a credit account, so the ledger stores it as a negative number; it is shown here as the "
            "amount billed." if code == "REVENUE" else "This counts everything effective by that date.")
    return Answer(f"**{label} on {on:%d %b %Y}: {money(shown, c)}**\n\n{note} To see what was known at an earlier "
                  "moment, use **As known at** on the Ledger page.",
                  [f"{code} account balance"],
                  ["What is the revenue balance?" if code != "REVENUE" else "What is the cash balance?",
                   "Who owes us the most?"])


async def a_invoice(t, p, today) -> Answer:
    fy, num = p.invoice
    async with db.tenant_tx(t.id) as conn:
        inv = await (await conn.execute("SELECT * FROM invoices WHERE fy = %s AND number = %s",
                                        (fy, num))).fetchone()
        if not inv:
            tops = await (await conn.execute(
                "SELECT fy, last_number AS last FROM invoice_counters ORDER BY fy")).fetchall()
            known = "; ".join(f"FY {r['fy']}: 1 to {r['last']:,}" for r in tops) or "none yet"
            return Answer(f"There is no invoice {inv_no(fy, num)}. Invoice numbers run: {known}.",
                          ["invoices"], ["Show the latest invoices"])
        lines = await (await conn.execute(
            "SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY line_no", (inv["id"],))).fetchall()
        pays = await (await conn.execute(
            "SELECT status, amount FROM payments WHERE invoice_id = %s ORDER BY created_at",
            (inv["id"],))).fetchall()
        names = await _names(conn, [inv["customer_id"]])
    c = inv["currency"].strip()
    ref, name = names.get(inv["customer_id"], ("?", "?"))
    rows = [[l["line_no"], l["description"] or l["meter"] or l["kind"],
             f"{l['quantity'].normalize():f}" if l["quantity"] is not None else "",
             f"{l['unit_price'].normalize():f}" if l["unit_price"] is not None else "",
             f"tier {l['tier_index'] + 1}" if l["tier_index"] is not None else "", money(l["amount"], c)]
            for l in lines]
    source = "a period close" if inv["close_run_id"] else "the API or an import"
    text = [f"**Invoice {inv_no(fy, num)}** ({inv['kind']}) for **{name}** (`{ref}`)", "",
            f"- Service month: {month_name(inv['period_month']) if inv['period_month'] else 'n/a'}",
            f"- Issued {inv['issued_at']:%d %b %Y %H:%M} UTC by {source}",
            f"- Total: **{money(inv['total'], c)}**", ""]
    if rows:
        text += [table(["Line", "What", "Quantity", "Unit price", "Tier", "Amount"], rows), ""]
    text.append("Payments: " + ", ".join(f"{money(x['amount'], c)} {x['status']}" for x in pays) if pays else
                "No payment has been started for it through the payment provider.")
    return Answer("\n".join(text), ["invoice", "invoice lines", "payments"],
                  [f"Tell me about customer {ref}", "Show the latest invoices"])


async def a_customer(t, p, today) -> Answer:
    async with db.tenant_tx(t.id) as conn:
        row = await (await conn.execute(
            "SELECT id, external_ref, erased_at, created_at FROM customers WHERE "
            + ("id = %s" if p.customer_id else "external_ref = %s"),
            (p.customer_id or p.customer_ref,))).fetchone()
        if not row:
            return Answer(f"There is no customer `{p.customer_ref or p.customer_id}`. References look like "
                          "cust-000042.", ["customers"], ["How many customers and invoices do we have?"])
        cid = row["id"]
        ar = await (await conn.execute(
            """SELECT coalesce(sum(e.amount) FILTER (WHERE e.amount > 0), 0) AS billed,
                      coalesce(-sum(e.amount) FILTER (WHERE e.amount < 0), 0) AS paid,
                      coalesce(sum(e.amount), 0) AS owes
                 FROM accounts a JOIN ledger_entries e ON e.account_id = a.id
                WHERE a.code = 'AR' AND a.customer_id = %s""", (cid,))).fetchone()
        invs = await (await conn.execute(
            "SELECT fy, number, period_month, total FROM invoices WHERE customer_id = %s "
            "ORDER BY issued_at DESC LIMIT 5", (cid,))).fetchall()
        n_inv = (await (await conn.execute("SELECT count(*) AS n FROM invoices WHERE customer_id = %s",
                                           (cid,))).fetchone())["n"]
        names = await _names(conn, [cid])
    c = t.currency.strip()
    text = [f"**{names[cid][1]}** (`{row['external_ref']}`), customer since {row['created_at']:%d %b %Y}"
            + (f"; personal data erased on {row['erased_at']:%d %b %Y}" if row["erased_at"] else ""), "",
            f"- Invoices: {n_inv:,}",
            f"- Billed **{money(ar['billed'], c)}**, paid **{money(ar['paid'], c)}**",
            f"- Owes now: **{money(ar['owes'], c)}**" + (" (settled)" if ar["owes"] == 0 else "")]
    if invs:
        text += ["", "Latest invoices:", "",
                 table(["Invoice", "Month", "Total"],
                       [[inv_no(i["fy"], i["number"]), month_name(i["period_month"]) if i["period_month"] else "",
                         money(i["total"], c)] for i in invs])]
    return Answer("\n".join(text), ["customer", "receivable account (ledger)", "invoices"],
                  ([f"Show invoice {inv_no(invs[0]['fy'], invs[0]['number'])}"] if invs else [])
                  + ["Who owes us the most?"])


async def a_recent_invoices(t, p, today) -> Answer:
    n = max(1, min(p.top or 10, 25))
    async with db.tenant_tx(t.id) as conn:
        rows = await (await conn.execute(
            "SELECT fy, number, customer_id, period_month, total, currency FROM invoices "
            "ORDER BY fy DESC, number DESC LIMIT %s", (n,))).fetchall()
        names = await _names(conn, [r["customer_id"] for r in rows])
    if not rows:
        return Answer("There are no invoices yet.", ["invoices"])
    tab = [[inv_no(r["fy"], r["number"]), names.get(r["customer_id"], ("", "?"))[1],
            month_name(r["period_month"]) if r["period_month"] else "", money(r["total"], r["currency"].strip())]
           for r in rows]
    return Answer(f"The {len(rows)} newest invoices:\n\n" + table(["Invoice", "Customer", "Month", "Total"], tab),
                  ["invoices"], [f"Show invoice {tab[0][0]}", "How many customers and invoices do we have?"])


async def a_counts(t, p, today) -> Answer:
    async with db.tenant_tx(t.id) as conn:
        cust = await (await conn.execute(
            "SELECT count(*) AS n, count(*) FILTER (WHERE erased_at IS NOT NULL) AS erased FROM customers")
                      ).fetchone()
        fys = await (await conn.execute(
            "SELECT fy, last_number AS n FROM invoice_counters ORDER BY fy")).fetchall()
        head = (await (await conn.execute("SELECT coalesce(max(seq), 0) AS n FROM ledger_transactions")
                       ).fetchone())["n"]
    text = [f"- **{cust['n']:,} customers**" + (f" ({cust['erased']:,} with personal data erased)"
                                                  if cust["erased"] else ""),
            f"- **{sum(r['n'] for r in fys):,} invoices**"
            + (" (" + ", ".join(f"FY {r['fy']}: {r['n']:,}" for r in fys) + ")" if fys else ""),
            f"- **{head:,} ledger transactions**", "",
            "Invoice numbers have no gaps, so the last number in each financial year is also its count."]
    return Answer("\n".join(text), ["customers", "invoice counters", "ledger head"],
                  ["Show the latest invoices", "Give me an overview"])


async def a_closes(t, p, today) -> Answer:
    async with db.tenant_tx(t.id) as conn:
        periods = await (await conn.execute(
            "SELECT month, status FROM periods ORDER BY month DESC LIMIT 12")).fetchall()
        runs = await (await conn.execute(
            """SELECT month, status, customers_done, customers_total, started_at
                 FROM close_runs ORDER BY started_at DESC LIMIT 5""")).fetchall()
    if not periods and not runs:
        return Answer("No month has been closed yet. Start one on the **Period close** page.", ["periods"])
    text = []
    if periods:
        closed = [month_name(r["month"]) for r in periods if r["status"] == "closed"]
        text += [f"**Latest closed month: {closed[0]}.**" if closed else "No month is closed yet.", "",
                 table(["Month", "Status"], [[month_name(r["month"]), r["status"]] for r in periods])]
        nxt = _add_months(periods[0]["month"], 1)
        if nxt < today.replace(day=1):
            text.append(f"\n{month_name(nxt)} has ended and can be closed on the **Period close** page.")
    if runs:
        text += ["", "Recent close runs:", "",
                 table(["Month", "Status", "Progress", "Started"],
                       [[month_name(r["month"]), r["status"],
                         f"{r['customers_done']:,}/{r['customers_total']:,}", f"{r['started_at']:%d %b %H:%M}"]
                        for r in runs])]
    return Answer("\n".join(text), ["periods", "close runs"],
                  ["How much did we bill and collect in the last 3 months?"])


async def a_reconciliation(t, p, today) -> Answer:
    import httpx

    from . import reconcile
    from .provider_client import ProviderError, get_client
    c = t.currency.strip()
    try:
        r = await reconcile.reconcile(t.id, get_client())
    except (ProviderError, httpx.HTTPError):
        async with db.tenant_tx(t.id) as conn:
            ours = await (await conn.execute("SELECT status, count(*) AS n FROM payments GROUP BY 1")).fetchall()
        return Answer("I can't reconcile right now: the payment provider can't be reached, so there is nothing to "
                      "compare against. Our side: "
                      + (", ".join(f"{x['n']:,} {x['status']}" for x in ours) or "no payments") + ".",
                      ["payments"], ["Is anything wrong in reconciliation?"])
    summary, diffs = r.get("summary") or {}, r.get("differences") or []
    if not summary and not diffs:
        return Answer("Nothing to reconcile: no payment has gone through the payment provider yet. (Payments in "
                      "the seed data were imported straight into the ledger as receipts.)", ["reconciliation"],
                      ["Give me an overview"])
    text = ["**Reconciliation**: our payments compared with the provider's records.", "",
            table(["Category", "Payments"], [[k.replace("_", " "), f"{v:,}"] for k, v in summary.items()])]
    if diffs:
        text += ["", f"**{len(diffs)} need attention.** The first ones:", ""]
        for d in diffs[:5]:
            amt = f" {money(d['amount'], c)}" if d.get("amount") is not None else ""
            text.append(f"- {str(d.get('category', '')).replace('_', ' ')}{amt}: {d.get('explanation', '')}")
    else:
        text += ["", "Everything matches."]
    return Answer("\n".join(text), ["payments", "payment provider records"], ["Give me an overview"])


async def a_transaction(t, p, today) -> Answer:
    async with db.tenant_tx(t.id) as conn:
        tx = await (await conn.execute("SELECT * FROM ledger_transactions WHERE seq = %s", (p.seq,))).fetchone()
        if not tx:
            head = (await (await conn.execute("SELECT coalesce(max(seq), 0) AS n FROM ledger_transactions")
                           ).fetchone())["n"]
            return Answer(f"There is no transaction {p.seq:,}; the ledger runs from 1 to {head:,}.", ["ledger"])
        entries = await (await conn.execute(
            """SELECT a.code, a.customer_id, e.amount FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                WHERE e.tenant_id = %s AND e.txn_seq = %s ORDER BY e.line_no""", (t.id, p.seq))).fetchall()
        names = await _names(conn, [e["customer_id"] for e in entries])
    c = t.currency.strip()
    rows = [[e["code"], names.get(e["customer_id"], ("", "tenant-wide"))[1],
             money(e["amount"], c) if e["amount"] > 0 else "", money(-e["amount"], c) if e["amount"] < 0 else ""]
            for e in entries]
    return Answer(
        f"**Transaction {p.seq:,}**: {tx['kind']}, effective {tx['effective_date']:%d %b %Y}, recorded "
        f"{tx['recorded_at']:%d %b %Y %H:%M} UTC\n\n" + table(["Account", "Customer", "Debit", "Credit"], rows)
        + f"\n\nDebits equal credits. Its hash `{bytes(tx['hash']).hex()[:16]}…` chains to the transaction before "
          "it, so any later change would be detected.",
        ["ledger transaction", "entries"], [f"Show transaction seq {p.seq + 1}"])


def a_help(unknown: bool) -> Answer:
    intro = ("I didn't recognise that question. " if unknown else "") + \
        "I answer straight from your ledger (no AI model, nothing leaves the system), so I understand these " \
        "kinds of question:"
    kinds = ["an **overview** of balances and billing", "**who owes** the most (top 5, top 10…)",
             "**billed and collected** for the last N months, or a month such as \"March 2026\"",
             "an **account balance** (cash, revenue) on a date such as 2026-06-30",
             "an **invoice** by number, such as 2026-000123", "a **customer** by reference, such as cust-000042",
             "the **latest invoices**, and **how many** customers or invoices there are",
             "which months are **closed**", "**reconciliation** with the payment provider",
             "a **ledger transaction** by number, such as seq 1000"]
    return Answer(intro + "\n\n" + "\n".join(f"- {k}" for k in kinds), [], HELP_EXAMPLES[:4])


HANDLERS = {"overview": a_overview, "revenue": a_revenue, "debtors": a_debtors, "balance": a_balance,
            "invoice": a_invoice, "customer": a_customer, "recent_invoices": a_recent_invoices, "counts": a_counts,
            "closes": a_closes, "reconciliation": a_reconciliation, "transaction": a_transaction}


async def respond(tenant, question: str, today: date | None = None) -> tuple[str, Answer]:
    today = today or datetime.now(timezone.utc).date()
    p = parse(question, today)
    kind = classify(p)
    if kind in ("help", "unknown"):
        return kind, a_help(unknown=kind == "unknown")
    return kind, await HANDLERS[kind](tenant, p, today)


# --------------------------------------------------------------------------
# Streaming to the panel
# --------------------------------------------------------------------------
def _sse(obj: dict) -> bytes:
    return f"data: {json.dumps(obj, default=str)}\n\n".encode()


async def answer(tenant, question: str) -> AsyncIterator[bytes]:
    p = parse(question, datetime.now(timezone.utc).date())
    if classify(p) == "debtors" or (classify(p) == "balance" and p.account == "AR"):
        yield _sse({"type": "status", "text": "Reading every customer's receivable in the ledger…"})
    try:
        kind, a = await respond(tenant, question)
    except Exception as e:                  # a failed lookup reads as an answer, never as a broken panel
        yield _sse({"type": "error", "message": f"That lookup failed ({type(e).__name__}). Please try again."})
        return
    for what in a.looked_up:
        yield _sse({"type": "tool", "name": what})
    yield _sse({"type": "text", "text": a.text})
    if a.suggest:
        yield _sse({"type": "suggest", "items": a.suggest})
    yield _sse({"type": "done", "kind": kind})
