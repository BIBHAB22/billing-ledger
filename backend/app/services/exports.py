"""Downloads: the ledger, invoices, customers and payments as CSV or Excel.

Two steps, so the browser can download natively (no file held in the page's
memory, however large):
  1. POST /v1/exports (authenticated) returns a short-lived signed link;
  2. GET /v1/exports/download?token=... streams the file.
The token names the tenant, the dataset, the filters and an expiry, signed
with HMAC, so any API process can check it without shared state. It grants
one read-only export for two minutes, nothing else.

Rows are read with a server-side cursor inside the tenant's transaction (RLS
applies as everywhere else). CSV streams any number of rows, with a UTF-8 BOM
so Excel shows ₹ and names correctly. XLSX is capped at Excel's sheet limit of
1,048,576 rows; the file says so if it had to stop.
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import tempfile
import time
from datetime import date, datetime
from typing import AsyncIterator

from ..db import tenant_tx
from . import customers as cust_svc

TTL_SECONDS = 120
XLSX_MAX_ROWS = 1_048_575            # Excel's limit is 1,048,576 rows including the header
DATASETS = ("ledger", "invoices", "customers", "payments")
FORMATS = ("csv", "xlsx")


class ExportError(Exception):
    pass


# --------------------------------------------------------------------------
# Signed links
# --------------------------------------------------------------------------
def _key() -> bytes:
    # Derived from a secret every API process already has; rotating it simply
    # invalidates links that live two minutes anyway.
    return hashlib.sha256(("export-links:" + os.environ.get("APP_DB_PASSWORD", "")).encode()).digest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(tenant_id, dataset: str, fmt: str, params: dict, now: float | None = None) -> str:
    if dataset not in DATASETS:
        raise ExportError(f"unknown dataset {dataset!r}")
    if fmt not in FORMATS:
        raise ExportError(f"unknown format {fmt!r}")
    body = json.dumps({"t": str(tenant_id), "d": dataset, "f": fmt, "p": params,
                       "exp": int((now or time.time()) + TTL_SECONDS)}, sort_keys=True).encode()
    return _b64(body) + "." + _b64(hmac.new(_key(), body, hashlib.sha256).digest())


def read_token(token: str, now: float | None = None) -> dict:
    try:
        body_s, sig_s = token.split(".", 1)
        body = _unb64(body_s)
        ok = hmac.compare_digest(_unb64(sig_s), hmac.new(_key(), body, hashlib.sha256).digest())
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise ExportError("invalid download link")
    claims = json.loads(body)
    if claims["exp"] < (now or time.time()):
        raise ExportError("download link expired; ask for a new one")
    return claims


# --------------------------------------------------------------------------
# Datasets: (header, async row iterator)
# --------------------------------------------------------------------------
LEDGER_COLS = ["seq", "effective_date", "recorded_at", "kind", "reference", "ref_type", "ref_id",
               "debit_account", "debit_customer_id", "credit_account", "credit_customer_id", "amount",
               "all_entries", "hash"]


async def _ledger(conn, p: dict) -> AsyncIterator[list]:
    where, args = ["t.seq <= %s"], [int(p.get("upto_seq") or 2**62)]
    if p.get("kind"):
        where.append("t.kind = %s"); args.append(p["kind"])
    if p.get("eff_from"):
        where.append("t.effective_date >= %s"); args.append(p["eff_from"])
    if p.get("eff_to"):
        where.append("t.effective_date <= %s"); args.append(p["eff_to"])
    if p.get("account"):
        where.append("""EXISTS (SELECT 1 FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                                 WHERE e.tenant_id = t.tenant_id AND e.txn_seq = t.seq AND a.code = %s)""")
        args.append(p["account"])
    if p.get("customer_id"):
        where.append("""t.seq IN (SELECT e.txn_seq FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                                  WHERE a.customer_id = %s)""")
        args.append(p["customer_id"])
    sql = f"""SELECT t.seq, t.effective_date, t.recorded_at, t.kind, t.ref_type, t.ref_id, t.memo,
                     encode(t.hash, 'hex') AS hash,
                     (SELECT json_agg(json_build_array(a.code, a.customer_id, e.amount::text) ORDER BY e.line_no)
                        FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                       WHERE e.tenant_id = t.tenant_id AND e.txn_seq = t.seq) AS entries
                FROM ledger_transactions t WHERE {' AND '.join(where)} ORDER BY t.seq"""
    async with conn.cursor(name="export_ledger") as cur:
        await cur.execute(sql, args)
        async for r in cur:
            entries = r["entries"] or []
            dr = next((e for e in entries if not e[2].startswith("-")), [None, None, None])
            cr = next((e for e in entries if e[2].startswith("-")), [None, None, None])
            total = sum(_dec(e[2]) for e in entries if not e[2].startswith("-"))
            yield [r["seq"], r["effective_date"], r["recorded_at"], r["kind"],
                   r["memo"].get("number", ""), r["ref_type"] or "", r["ref_id"] or "",
                   dr[0] or "", dr[1] or "", cr[0] or "", cr[1] or "", total,
                   "; ".join(f"{c}{'/' + str(cu) if cu else ''} {a}" for c, cu, a in entries), r["hash"]]


INVOICE_COLS = ["invoice_number", "financial_year", "number", "invoice_id", "kind", "customer_ref", "customer_id",
                "service_month", "lines", "total", "currency", "issued_at", "source"]


async def _invoices(conn, p: dict) -> AsyncIterator[list]:
    sql = """SELECT i.id, i.fy, i.number, i.kind, i.customer_id, c.external_ref, i.period_month, i.total,
                    i.currency, i.issued_at, i.request_key, i.close_run_id,
                    (SELECT count(*) FROM invoice_lines l WHERE l.invoice_id = i.id) AS lines
               FROM invoices i JOIN customers c ON c.id = i.customer_id
              ORDER BY i.fy DESC, i.number DESC"""
    async with conn.cursor(name="export_invoices") as cur:
        await cur.execute(sql)
        async for r in cur:
            source = "period close" if r["close_run_id"] else {"manual": "API", "seed": "imported"}.get(
                r["request_key"].split(":", 1)[0], r["request_key"].split(":", 1)[0])
            yield [f"{r['fy']}-{r['number']:06d}", r["fy"], r["number"], r["id"], r["kind"], r["external_ref"],
                   r["customer_id"], r["period_month"], r["lines"], r["total"], r["currency"].strip(),
                   r["issued_at"], source]


CUSTOMER_COLS = ["customer_ref", "customer_id", "name", "email", "erased", "erased_at", "created_at"]


async def _customers(conn, p: dict) -> AsyncIterator[list]:
    q = (p.get("q") or "").replace("%", r"\%").replace("_", r"\_") + "%"
    sql = """SELECT c.id, c.external_ref, c.erased_at, c.created_at, c.pii_cipher, k.dek
               FROM customers c LEFT JOIN customer_keys k ON k.customer_id = c.id
              WHERE c.external_ref LIKE %s ORDER BY c.external_ref"""
    async with conn.cursor(name="export_customers") as cur:
        await cur.execute(sql, (q,))
        async for r in cur:
            pii = cust_svc.decrypt(r["id"], r["pii_cipher"], r["dek"]) or {}
            yield [r["external_ref"], r["id"], pii.get("name") or "", pii.get("email") or "",
                   "yes" if r["erased_at"] else "no", r["erased_at"] or "", r["created_at"]]


PAYMENT_COLS = ["payment_id", "invoice_number", "invoice_id", "amount", "currency", "status", "attempts",
                "provider_charge_id", "last_error", "created_at", "updated_at"]


async def _payments(conn, p: dict) -> AsyncIterator[list]:
    sql = """SELECT p.id, p.invoice_id, i.fy, i.number, p.amount, p.currency, p.status, p.attempts,
                    p.provider_charge_id, p.last_error, p.created_at, p.updated_at
               FROM payments p JOIN invoices i ON i.id = p.invoice_id ORDER BY p.created_at"""
    async with conn.cursor(name="export_payments") as cur:
        await cur.execute(sql)
        async for r in cur:
            yield [r["id"], f"{r['fy']}-{r['number']:06d}", r["invoice_id"], r["amount"], r["currency"].strip(),
                   r["status"], r["attempts"], r["provider_charge_id"] or "", (r["last_error"] or "")[:200],
                   r["created_at"], r["updated_at"]]


DATASET_SPECS = {"ledger": (LEDGER_COLS, _ledger), "invoices": (INVOICE_COLS, _invoices),
                 "customers": (CUSTOMER_COLS, _customers), "payments": (PAYMENT_COLS, _payments)}


def _dec(s: str):
    from decimal import Decimal
    return Decimal(s)


def _cell(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if v is None:
        return ""
    return str(v) if not isinstance(v, (int, float)) else v


# --------------------------------------------------------------------------
# Writers
# --------------------------------------------------------------------------
async def stream_csv(tenant_id, dataset: str, params: dict) -> AsyncIterator[bytes]:
    cols, rows = DATASET_SPECS[dataset]
    buf = io.StringIO()
    w = csv.writer(buf)
    yield "\ufeff".encode()                      # BOM: Excel then reads the file as UTF-8
    w.writerow(cols)
    async with tenant_tx(tenant_id) as conn:
        async for row in rows(conn, params):
            w.writerow([_cell(v) for v in row])
            if buf.tell() > 64_000:
                yield buf.getvalue().encode()
                buf.seek(0); buf.truncate()
    yield buf.getvalue().encode()


async def build_xlsx(tenant_id, dataset: str, params: dict) -> tuple[tempfile.SpooledTemporaryFile, int, bool]:
    """Write the workbook to a temporary file (openpyxl's write-only mode keeps
    memory flat) and return it with the row count and whether it was cut."""
    from openpyxl import Workbook
    cols, rows = DATASET_SPECS[dataset]
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(dataset)
    ws.append(cols)
    n, cut = 0, False
    async with tenant_tx(tenant_id) as conn:
        async for row in rows(conn, params):
            if n >= XLSX_MAX_ROWS - 1:
                cut = True
                break
            ws.append([_xl(v) for v in row])
            n += 1
    if cut:
        ws.append([f"Stopped at Excel's row limit after {n:,} rows; download CSV for everything."])
    out = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    wb.save(out)
    out.seek(0)
    return out, n, cut


def _xl(v):
    from decimal import Decimal
    if isinstance(v, Decimal):
        return float(v) if abs(v) < 10**15 else str(v)   # numbers stay numbers in Excel
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)                      # Excel has no time zones; values are UTC
    if v is None:
        return ""
    if isinstance(v, (int, float, date)):
        return v
    return str(v)
