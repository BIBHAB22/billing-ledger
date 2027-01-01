"""Issuing invoices while the database is down.

The brief asks for invoices that can always be issued immediately, and for
gapless numbers. Only the database can hand out the next number without a
gap or a collision, so while it is unreachable the API does the next best
thing (DECISIONS.md, conflict 1): it writes the request durably to a spool
directory and answers 202 with a provisional reference. A worker drains the
spool when the database is back, in the order requests were accepted, and
issues each one through the normal path, where it gets its number.

Exactly once: the spool file carries the client's Idempotency-Key, and the
drain issues with the same request key as the online path ("manual:<key>").
So a client that retries after the database is back, a second spool file for
the same request, or a drain that crashed after committing but before deleting
the file all end with the one invoice. The reference is derived from tenant
and key, so a retry while still down gets the same reference and file.

What the client gives up: the number, and the invoice's place in the number
sequence, are only known after the drain. The invoice's ledger effective date
is the day it was accepted; its financial year and issued_at are those of the
drain (a request accepted just before a financial year ends and drained after
is numbered in the new year).
"""
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from ..config import settings


def spool_dir() -> Path:
    d = Path(settings.spool_dir) / "invoices"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ref_for(tenant_id, idempotency_key: str) -> str:
    return "sp_" + hashlib.sha256(f"{tenant_id}:{idempotency_key}".encode()).hexdigest()[:24]


def put(tenant_id: UUID, currency: str, fy_start_month: int, idempotency_key: str, body: dict) -> dict:
    """Durably record the request. Returns the spool record (same one on a retry)."""
    ref = ref_for(tenant_id, idempotency_key)
    path = spool_dir() / f"{ref}.json"
    if path.exists():                               # client retried while still down
        return json.loads(path.read_text())
    rec = {"ref": ref, "tenant_id": str(tenant_id), "currency": currency, "fy_start_month": fy_start_month,
           "idempotency_key": idempotency_key, "body": body,
           "accepted_at": datetime.now(timezone.utc).isoformat(), "order": time.time_ns()}
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    with open(tmp, "w") as f:
        json.dump(rec, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)                           # atomic: readers never see half a request
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)                               # and the rename itself survives a crash
    finally:
        os.close(dfd)
    return rec


def pending(ref: str) -> dict | None:
    path = spool_dir() / f"{ref}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _pending_files() -> list[tuple[int, Path]]:
    out = []
    for p in spool_dir().glob("sp_*.json"):
        try:
            out.append((json.loads(p.read_text())["order"], p))
        except (ValueError, KeyError, FileNotFoundError):
            continue                                # being written or already drained
    return sorted(out)


async def drain() -> int:
    """Issue every spooled invoice, oldest first. One drainer at a time across
    workers (advisory lock), so spool order becomes number order."""
    files = _pending_files()
    if not files:
        return 0
    from psycopg import errors

    from ..db import system_pool, tenant_tx
    from . import invoicing
    issued = 0
    async with system_pool().connection() as lock_conn:
        got = (await (await lock_conn.execute(
            "SELECT pg_try_advisory_lock(hashtext('invoice-spool-drain')) AS ok")).fetchone())["ok"]
        if not got:
            return 0
        try:
            for _, path in _pending_files():
                rec = json.loads(path.read_text())
                tid, body = UUID(rec["tenant_id"]), rec["body"]
                key = f"manual:{rec['idempotency_key']}"
                accepted = datetime.fromisoformat(rec["accepted_at"])
                lines = [invoicing.LineIn(l["description"], _dec(l["quantity"]), _dec(l["unit_price"]))
                         for l in body["lines"]]
                try:
                    async with tenant_tx(tid) as conn:
                        done = await (await conn.execute(
                            "SELECT 1 FROM invoice_spool_results WHERE tenant_id = %s AND ref = %s",
                            (tid, rec["ref"]))).fetchone()
                        if not done:
                            customer = await (await conn.execute(
                                "SELECT 1 FROM customers WHERE id = %s", (body["customer_id"],))).fetchone()
                            if customer is None:
                                await _result(conn, rec, "rejected", None, "customer not found")
                            else:
                                inv = await invoicing.issue(
                                    conn, tid, customer_id=UUID(body["customer_id"]), lines=lines, request_key=key,
                                    currency=rec["currency"], fy_start_month=rec["fy_start_month"],
                                    effective_date=accepted.date())
                                await _result(conn, rec, "issued", inv.id, "")
                                issued += 1
                except invoicing.DuplicateRequest:
                    # The client retried online at the same moment and that
                    # request got the invoice; record it on the next pass.
                    continue
                except errors.UniqueViolation:
                    pass                            # another drainer recorded it; the file can go
                path.unlink(missing_ok=True)
        finally:
            await lock_conn.execute("SELECT pg_advisory_unlock(hashtext('invoice-spool-drain'))")
    return issued


async def _result(conn, rec: dict, status: str, invoice_id, detail: str) -> None:
    await conn.execute(
        """INSERT INTO invoice_spool_results (tenant_id, ref, request_key, status, invoice_id, detail, accepted_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (rec["tenant_id"], rec["ref"], f"manual:{rec['idempotency_key']}", status, invoice_id, detail,
         rec["accepted_at"]))


def _dec(v):
    from decimal import Decimal
    return Decimal(str(v))
