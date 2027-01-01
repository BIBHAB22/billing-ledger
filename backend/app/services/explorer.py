"""Read side for the UI's ledger explorer.

Transactions are numbered 1..N per tenant with no gaps (the hash chain needs
it), so the explorer's row i is transaction i: any position among millions is
one primary-key range read, which is what makes a scrollbar over the whole
ledger possible. recorded_at only grows with seq within a tenant (ledger.post
stamps it under the head lock), so "what was known at T" is simply "seq up
to the last transaction recorded by T", found by binary search.

Filtered views cannot map row to seq, so they page forward with a cursor. Each
request scans a bounded window of seqs, so a filter that matches rarely still
answers quickly; the client asks again from `next_seq`.
"""
from datetime import date, datetime

from psycopg import AsyncConnection

PAGE_MAX = 500
SCAN_WINDOW = 50_000

ENTRIES = """(SELECT json_agg(json_build_array(a.code, a.customer_id, e.amount::text) ORDER BY e.line_no)
                FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
               WHERE e.tenant_id = t.tenant_id AND e.txn_seq = t.seq)"""
COLUMNS = f"""t.seq, t.kind, t.effective_date, t.recorded_at, t.ref_type, t.ref_id, t.memo,
              encode(t.hash, 'hex') AS hash, {ENTRIES} AS entries"""


async def head(conn: AsyncConnection, tenant_id) -> int:
    row = await (await conn.execute("SELECT seq FROM ledger_heads WHERE tenant_id = %s", (tenant_id,))).fetchone()
    return row["seq"] if row else 0


async def seq_known_at(conn: AsyncConnection, tenant_id, as_of: datetime, top: int) -> int:
    """Largest seq recorded at or before as_of (0 if none): ~22 primary-key reads at 3M transactions."""
    lo, hi = 0, top
    while lo < hi:
        mid = (lo + hi + 1) // 2
        row = await (await conn.execute(
            "SELECT recorded_at <= %s AS known FROM ledger_transactions WHERE tenant_id = %s AND seq = %s",
            (as_of, tenant_id, mid))).fetchone()
        if row and row["known"]:
            lo = mid
        else:
            hi = mid - 1
    return lo


async def summary(conn: AsyncConnection, tenant_id, as_of: datetime | None) -> dict:
    top = await head(conn, tenant_id)
    visible = await seq_known_at(conn, tenant_id, as_of, top) if as_of else top
    ends = await (await conn.execute(
        "SELECT seq, recorded_at FROM ledger_transactions WHERE tenant_id = %s AND seq IN (1, %s)",
        (tenant_id, top))).fetchall()
    times = {r["seq"]: r["recorded_at"] for r in ends}
    return {"head_seq": top, "visible_seq": visible, "as_of": as_of,
            "first_recorded_at": times.get(1), "last_recorded_at": times.get(top)}


async def transactions(conn: AsyncConnection, tenant_id, *, from_seq: int, limit: int, upto_seq: int,
                       kind: str | None = None, account: str | None = None, customer_id: str | None = None,
                       eff_from: date | None = None, eff_to: date | None = None) -> dict:
    limit = max(1, min(limit, PAGE_MAX))
    from_seq = max(from_seq, 1)
    filtered = any(v is not None for v in (kind, account, customer_id, eff_from, eff_to))
    if not filtered:                                    # random access: row i is seq i
        rows = await (await conn.execute(
            f"""SELECT {COLUMNS} FROM ledger_transactions t
                 WHERE t.tenant_id = %s AND t.seq BETWEEN %s AND %s ORDER BY t.seq""",
            (tenant_id, from_seq, min(from_seq + limit - 1, upto_seq)))).fetchall()
        return {"rows": rows, "next_seq": from_seq + len(rows) if rows else None, "done": False}

    where, args = ["t.tenant_id = %s", "t.seq >= %s", "t.seq <= %s"], [tenant_id, from_seq, upto_seq]
    if customer_id is not None:
        # A customer's transactions are the entries on their accounts: an index
        # lookup, no scan of the tenant's ledger.
        where.append("""t.seq IN (SELECT e.txn_seq FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                                  WHERE a.tenant_id = %s AND a.customer_id = %s)""")
        args += [tenant_id, customer_id]
        window_end = upto_seq
    else:
        window_end = min(upto_seq, from_seq + SCAN_WINDOW - 1)
        where.append("t.seq <= %s")
        args.append(window_end)
    if kind is not None:
        where.append("t.kind = %s")
        args.append(kind)
    if eff_from is not None:
        where.append("t.effective_date >= %s")
        args.append(eff_from)
    if eff_to is not None:
        where.append("t.effective_date <= %s")
        args.append(eff_to)
    if account is not None:
        where.append("""EXISTS (SELECT 1 FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                                 WHERE e.tenant_id = t.tenant_id AND e.txn_seq = t.seq AND a.code = %s)""")
        args.append(account)
    rows = await (await conn.execute(
        f"SELECT {COLUMNS} FROM ledger_transactions t WHERE {' AND '.join(where)} ORDER BY t.seq LIMIT %s",
        (*args, limit))).fetchall()
    if len(rows) == limit:
        next_seq = rows[-1]["seq"] + 1
    else:
        next_seq = window_end + 1                       # nothing more in this window: continue after it
    done = next_seq > upto_seq
    return {"rows": rows, "next_seq": None if done else next_seq, "done": done, "scanned_to": min(next_seq - 1, upto_seq)}


# --------------------------------------------------------------------------
# Dashboard figures
# --------------------------------------------------------------------------
def _month_add(d: date, n: int) -> date:
    m = d.year * 12 + d.month - 1 + n
    return date(m // 12, m % 12 + 1, 1)


async def dashboard(conn: AsyncConnection, tenant_id, months: int = 12) -> dict:
    """Monthly revenue, cash received and invoice postings, plus balances.

    Built from the sealed monthly rollups and, for the months not sealed yet,
    the entries recorded since (about a month at most), so it costs the same
    at 10M entries as at 10k. Only tenant-wide accounts are rolled up; the
    receivable across all customers follows from double entry: the customer
    AR accounts sum to minus everything else, because every transaction sums
    to zero.
    """
    from datetime import timezone
    accts = {r["id"]: r["code"] for r in await (await conn.execute(
        "SELECT id, code FROM accounts WHERE tenant_id = %s AND customer_id IS NULL", (tenant_id,))).fetchall()}
    if not accts:
        return {"months": [], "series": {}, "balances": {}, "currency": None}
    sealed = (await (await conn.execute(
        "SELECT max(recorded_month) AS m FROM ledger_rollup_months WHERE tenant_id = %s", (tenant_id,))).fetchone())["m"]
    bound = _month_add(sealed, 1) if sealed else None
    per: dict[tuple[str, date], list] = {}

    def add(code: str, month: date, amount, entries: int) -> None:
        cell = per.setdefault((code, month), [0, 0])
        cell[0] += amount
        cell[1] += entries

    if bound:
        for r in await (await conn.execute(
                """SELECT account_id, effective_month AS m, sum(amount) AS a, sum(entries) AS n FROM ledger_rollups
                    WHERE tenant_id = %s AND recorded_month < %s GROUP BY 1, 2""", (tenant_id, bound))).fetchall():
            add(accts[r["account_id"]], r["m"], r["a"], r["n"])
    since = datetime.combine(bound, datetime.min.time(), timezone.utc) if bound else datetime.min.replace(tzinfo=timezone.utc)
    for r in await (await conn.execute(
            """SELECT account_id, date_trunc('month', effective_date)::date AS m, sum(amount) AS a, count(*) AS n
                 FROM ledger_entries WHERE account_id = ANY(%s) AND recorded_at >= %s GROUP BY 1, 2""",
            (list(accts), since))).fetchall():
        add(accts[r["account_id"]], r["m"], r["a"], r["n"])

    now = (await (await conn.execute("SELECT now() AS t")).fetchone())["t"]
    this_month = now.astimezone(timezone.utc).date().replace(day=1)
    window = [_month_add(this_month, i - months + 1) for i in range(months)]
    series = {
        "revenue": [str(-per.get(("REVENUE", m), [0, 0])[0]) for m in window],
        "cash_in": [str(per.get(("CASH", m), [0, 0])[0]) for m in window],
        "invoices": [per.get(("REVENUE", m), [0, 0])[1] for m in window],
    }
    totals: dict[str, float] = {}
    for (code, _), (amount, _) in per.items():
        totals[code] = totals.get(code, 0) + amount
    revenue_total = -totals.get("REVENUE", 0)
    cash_total = totals.get("CASH", 0)
    receivable = -sum(totals.values())
    tenant = await (await conn.execute("SELECT name, currency FROM tenants")).fetchone()
    last_close = await (await conn.execute(
        "SELECT id, month, status, customers_done, customers_total, finished_at FROM close_runs "
        "ORDER BY started_at DESC LIMIT 1")).fetchone()
    return {
        "currency": tenant["currency"].strip() if tenant else None,
        "months": [m.isoformat() for m in window],
        "series": series,
        "balances": {"cash": str(cash_total), "revenue": str(revenue_total), "receivable": str(receivable)},
        "sealed_through": sealed.isoformat() if sealed else None,
        "last_close": last_close,
    }


# --------------------------------------------------------------------------
# Invoice list, newest first
# --------------------------------------------------------------------------
async def invoice_page(conn: AsyncConnection, tenant_id, page: int, page_size: int) -> dict:
    """One page of invoices, newest first, with exact totals.

    Invoice numbers are gapless per financial year (that is the business
    rule), so invoice_counters says exactly how many each year has, and
    position i in the list maps straight to (year, number): every page is an
    index range on (tenant, fy, number), however deep, with no OFFSET scan.
    """
    from . import customers as cust_svc
    years = [(r["fy"], r["last_number"]) for r in await (await conn.execute(
        "SELECT fy, last_number FROM invoice_counters WHERE last_number > 0 ORDER BY fy DESC")).fetchall()]
    total = sum(n for _, n in years)
    page_size = max(1, min(page_size, 200))
    pages = max(1, -(-total // page_size))
    page = min(max(1, page), pages)
    start, end = (page - 1) * page_size, min(total, page * page_size) - 1
    rows: list = []
    offset = 0
    for fy, count in years:
        lo_i, hi_i = max(start, offset), min(end, offset + count - 1)
        if lo_i <= hi_i:
            # Position offset+k in the list is number count-k of this year.
            hi_n, lo_n = count - (lo_i - offset), count - (hi_i - offset)
            rows += await (await conn.execute(
                """SELECT i.id, i.fy, i.number, i.kind, i.customer_id, i.period_month, i.currency, i.total,
                          i.issued_at, i.request_key, i.close_run_id,
                          c.external_ref, c.pii_cipher, k.dek,
                          (SELECT count(*) FROM invoice_lines l WHERE l.invoice_id = i.id) AS lines
                     FROM invoices i
                     JOIN customers c ON c.id = i.customer_id
                     LEFT JOIN customer_keys k ON k.customer_id = c.id
                    WHERE i.fy = %s AND i.number BETWEEN %s AND %s
                    ORDER BY i.number DESC""", (fy, lo_n, hi_n))).fetchall()
        offset += count
    out = []
    for r in rows:
        pii = cust_svc.decrypt(r["customer_id"], r["pii_cipher"], r["dek"])
        source = "period close" if r["close_run_id"] else {"manual": "API", "seed": "imported"}.get(
            r["request_key"].split(":", 1)[0], r["request_key"].split(":", 1)[0])
        out.append({"id": r["id"], "fy": r["fy"], "number": r["number"], "kind": r["kind"],
                    "customer_id": r["customer_id"], "customer_ref": r["external_ref"],
                    "customer_name": (pii or {}).get("name"), "period_month": r["period_month"],
                    "currency": r["currency"].strip(), "total": str(r["total"]), "issued_at": r["issued_at"],
                    "source": source, "lines": r["lines"]})
    return {"invoices": out, "total": total, "page": page, "pages": pages, "page_size": page_size,
            "years": [{"fy": fy, "count": n} for fy, n in years]}
