"""make seed: repeatable test data.

    python -m scripts.seed --seed 42 --size small|medium|large|<ledger entries>

The same seed and size give identical data: tenant, customer, invoice and
transaction ids, amounts, timestamps and therefore every ledger hash. (Dates are
anchored to the current month: the last full month before today is left open
with raw usage so it can be closed, the 23 months before it are history.)

Five tenants share the entries unevenly (55/20/10/10/5 %), so one tenant is
large enough to stress "balance on a past date". Each tenant gets:
  * customers with encrypted personal data and a per-customer key;
  * a tiered price for api_calls and a flat one for storage_gb;
  * 23 closed months of history: one usage invoice per customer per month and,
    for most invoices, a bank receipt some days later (kind 'receipt', so the
    payment-provider reconciliation does not expect a charge for it);
  * raw usage events for the open month, for a slice of customers.

History is written with COPY as the database owner, because COPY cannot run
under row-level security. It is not a shortcut around the rules: it uses the
same canonical form and hash chain as services/ledger.post, the balance and
append-only triggers stay on, and `make verify` checks the result like any
other data. Entries are streamed in recorded_at order, so memory stays flat.
"""
import argparse
import asyncio
import hashlib
import heapq
import json
import random
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings
from app.domain.ledger import GENESIS, Posting, canonical, chain_hash
from app.domain.money import money_str, mul, round_total
from app.services.close import month_start, next_month, prev_month
from app.services.ingest import EventIn
from app.services.invoicing import financial_year

SIZES = {"small": 100_000, "medium": 1_000_000, "large": 10_000_000}
HISTORY_MONTHS = 23
TENANTS = [  # name, weight, currency, financial-year start month (April is India's; others test the FY logic)
    ("Northwind Analytics", 0.55, "INR", 4),
    ("Bluebird Logistics", 0.20, "INR", 1),
    ("Kestrel Media", 0.10, "INR", 4),
    ("Orchid Health", 0.10, "INR", 7),
    ("Quarry Games", 0.05, "INR", 1),
]
PAID_SHARE = 0.92
ENTRIES_PER_CUSTOMER_MONTH = 2 + 2 * PAID_SHARE
API_TIERS = [{"up_to": "100000", "unit_price": "0.0020"}, {"up_to": None, "unit_price": "0.0015"}]
STORAGE_TIERS = [{"up_to": None, "unit_price": "0.1000"}]
OPEN_MONTH_CUSTOMERS = 1500          # per tenant; keeps a demo close to a few minutes
CHUNK = 20_000                       # ledger transactions per database transaction
UTC = timezone.utc


def parse_size(s: str) -> int:
    return SIZES[s] if s in SIZES else int(s.replace("_", ""))


class Rng(random.Random):
    def uuid(self) -> uuid.UUID:
        return uuid.UUID(int=self.getrandbits(128), version=4)


def at(d: date, seconds: float = 0.0) -> datetime:
    return datetime.combine(d, dtime(), UTC) + timedelta(seconds=seconds)


def bytea(b: bytes) -> str:
    return "\\\\x" + b.hex()          # COPY text format: the backslash itself is escaped


def nullable(v) -> str:
    return "\\N" if v is None else str(v)


@dataclass
class Txn:
    """One ledger transaction plus the rows that belong with it."""
    kind: str
    effective_date: date
    recorded_at: datetime
    key: str
    ref_type: str
    ref_id: str
    memo: dict
    postings: list[Posting]
    invoice: tuple | None = None       # (id, customer, service month, qty, exact, total, fy, number)


class TenantSeeder:
    def __init__(self, conn: psycopg.Connection, rng: Rng, name: str, currency: str, fy_start: int,
                 customers: int, open_month: date, now: datetime):
        self.conn, self.rng = conn, rng
        self.name, self.currency, self.fy_start = name, currency, fy_start
        self.n_customers, self.open_month, self.now = customers, open_month, now
        self.tenant_id = rng.uuid()
        self.history = [open_month]
        for _ in range(HISTORY_MONTHS):
            self.history.insert(0, prev_month(self.history[0]))
        self.history.pop()                                  # history = the months before the open one
        self.seq, self.head = 0, GENESIS
        self.last_recorded = at(self.history[0]) - timedelta(days=1)
        self.counters: dict[int, int] = {}
        self.entries = 0
        self.open_customers = OPEN_MONTH_CUSTOMERS     # customers with raw usage in the open month

    # -- setup -------------------------------------------------------------
    def existing_transactions(self) -> int | None:
        """None if this tenant was never seeded, else how many transactions it holds."""
        if not self.conn.execute("SELECT 1 FROM tenants WHERE id = %s", (self.tenant_id,)).fetchone():
            return None
        row = self.conn.execute("SELECT seq FROM ledger_heads WHERE tenant_id = %s", (self.tenant_id,)).fetchone()
        return row[0] if row else 0

    def create_reference_data(self) -> None:
        rng, tid, start = self.rng, self.tenant_id, self.history[0]
        self.conn.execute("INSERT INTO tenants (id, name, currency, fy_start_month) VALUES (%s, %s, %s, %s)",
                          (tid, self.name, self.currency, self.fy_start))
        self.api_price, self.storage_price = rng.uuid(), rng.uuid()
        for pid, meter, tiers in ((self.api_price, "api_calls", API_TIERS),
                                  (self.storage_price, "storage_gb", STORAGE_TIERS)):
            self.conn.execute(
                """INSERT INTO price_versions (id, tenant_id, meter, effective_from, recorded_at, tiers, note)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, 'seed')""",
                (pid, tid, meter, start, at(start) - timedelta(days=7), json.dumps(tiers)))

        self.customers: list[uuid.UUID] = []
        cust_rows, key_rows = [], []
        for i in range(self.n_customers):
            cid, dek, nonce = rng.uuid(), rng.randbytes(32), rng.randbytes(12)
            pii = json.dumps({"name": f"Customer {i:06d}", "email": f"billing+{i:06d}@example.test"})
            cipher = nonce + AESGCM(dek).encrypt(nonce, pii.encode(), cid.bytes)
            cust_rows.append(f"{cid}\t{tid}\tcust-{i:06d}\t{bytea(cipher)}\t{at(start) - timedelta(days=30)}\n")
            key_rows.append(f"{cid}\t{tid}\t{bytea(dek)}\n")
            self.customers.append(cid)
        # One COPY at a time per connection.
        with self.conn.cursor().copy("COPY customers (id, tenant_id, external_ref, pii_cipher, created_at) "
                                     "FROM STDIN") as cp:
            for row in cust_rows:
                cp.write(row)
        with self.conn.cursor().copy("COPY customer_keys (customer_id, tenant_id, dek) FROM STDIN") as cp:
            for row in key_rows:
                cp.write(row)

        with self.conn.cursor().copy("COPY accounts (tenant_id, code, customer_id) FROM STDIN") as cp:
            cp.write(f"{tid}\tREVENUE\t\\N\n{tid}\tCASH\t\\N\n")
            for cid in self.customers:
                cp.write(f"{tid}\tAR\t{cid}\n")
        self.accounts = {(r[0], str(r[1]) if r[1] else None): r[2] for r in self.conn.execute(
            "SELECT code, customer_id, id FROM accounts WHERE tenant_id = %s", (tid,))}
        self.conn.execute("INSERT INTO ledger_heads (tenant_id, seq, hash) VALUES (%s, 0, %s)", (tid, GENESIS))

    # -- history -----------------------------------------------------------
    def events(self):
        """Yield ledger transactions in recorded_at order: each month's invoices
        on the 1st of the next month, receipts 3-40 days after their invoice."""
        rng, heap, n = self.rng, [], 0
        for m in self.history:
            issue_day = next_month(m)
            for i, cid in enumerate(self.customers):
                qty = Decimal(rng.randint(1_000, 100_000))           # stays within api_calls tier 1
                unit = Decimal(API_TIERS[0]["unit_price"])
                exact = mul(qty, unit)
                total = round_total(exact)
                inv_id = rng.uuid()
                t = at(issue_day, 7200 + i * 0.02)                   # 02:00, 20 ms apart
                heapq.heappush(heap, (t, n, ("invoice", inv_id, cid, m, qty, exact, total)))
                n += 1
            horizon = at(next_month(issue_day), 7200)
            while heap and heap[0][0] < horizon:
                t, _, item = heapq.heappop(heap)
                yield from self._emit(t, item, heap, n)
                n += 1
        while heap:
            t, _, item = heapq.heappop(heap)
            if t < self.now - timedelta(hours=1):
                yield from self._emit(t, item, heap, n)
                n += 1

    def _emit(self, t: datetime, item, heap, n):
        rng = self.rng
        t = max(t, self.last_recorded + timedelta(microseconds=1))   # strictly increasing within a tenant
        self.last_recorded = t
        if item[0] == "invoice":
            _, inv_id, cid, m, qty, exact, total = item
            fy = financial_year(t.date(), self.fy_start)
            number = self.counters[fy] = self.counters.get(fy, 0) + 1
            eff = next_month(m) - timedelta(days=1)
            yield Txn("invoice", eff, t, f"invoice:{inv_id}", "invoice", str(inv_id), {"number": f"{fy}-{number}"},
                      [Posting("AR", str(cid), total), Posting("REVENUE", None, -total)],
                      invoice=(inv_id, cid, m, qty, exact, total, fy, number))
            if rng.random() < PAID_SHARE:
                paid = at(t.date() + timedelta(days=rng.randint(3, 40)), rng.randint(8 * 3600, 18 * 3600))
                heapq.heappush(heap, (paid, n, ("receipt", rng.uuid(), cid, inv_id, total)))
        else:
            _, rid, cid, inv_id, amount = item
            yield Txn("receipt", t.date(), t, f"receipt:{rid}", "bank_import", str(rid), {"invoice_id": str(inv_id)},
                      [Posting("CASH", None, amount), Posting("AR", str(cid), -amount)])

    def write_history(self) -> None:
        batch: list[Txn] = []
        for txn in self.events():
            batch.append(txn)
            if len(batch) >= CHUNK:
                self._write(batch)
                batch = []
        if batch:
            self._write(batch)

    def _write(self, batch: list[Txn]) -> None:
        tid = str(self.tenant_id)
        with self.conn.transaction():
            cur = self.conn.cursor()
            with cur.copy("""COPY ledger_transactions (tenant_id, seq, id, idempotency_key, kind, effective_date,
                                 recorded_at, ref_type, ref_id, memo, prev_hash, hash) FROM STDIN""") as cp_t:
                entries = []
                for txn in batch:
                    self.seq += 1
                    txn_id = self.rng.uuid()
                    digest = chain_hash(self.head, canonical(
                        tenant_id=tid, seq=self.seq, txn_id=str(txn_id), idempotency_key=txn.key, kind=txn.kind,
                        effective_date=txn.effective_date, recorded_at=txn.recorded_at, ref_type=txn.ref_type,
                        ref_id=txn.ref_id, memo=txn.memo, postings=txn.postings))
                    cp_t.write(f"{tid}\t{self.seq}\t{txn_id}\t{txn.key}\t{txn.kind}\t{txn.effective_date}\t"
                               f"{txn.recorded_at.isoformat()}\t{txn.ref_type}\t{txn.ref_id}\t"
                               f"{json.dumps(txn.memo, sort_keys=True)}\t{bytea(self.head)}\t{bytea(digest)}\n")
                    self.head = digest
                    for line_no, p in enumerate(txn.postings, start=1):
                        entries.append(f"{tid}\t{self.seq}\t{line_no}\t{self.accounts[(p.account, p.customer_id)]}\t"
                                       f"{money_str(p.amount)}\t{txn.effective_date}\t{txn.recorded_at.isoformat()}\n")
            with cur.copy("""COPY ledger_entries (tenant_id, txn_seq, line_no, account_id, amount, effective_date,
                                 recorded_at) FROM STDIN""") as cp_e:
                for row in entries:
                    cp_e.write(row)
            self.entries += len(entries)
            invoices = [t for t in batch if t.invoice]
            with cur.copy("""COPY invoices (id, tenant_id, customer_id, fy, number, kind, period_month, currency,
                                 total, issued_at, request_key) FROM STDIN""") as cp_i:
                for t in invoices:
                    inv_id, cid, m, qty, exact, total, fy, number = t.invoice
                    cp_i.write(f"{inv_id}\t{tid}\t{cid}\t{fy}\t{number}\tinvoice\t{m}\t{self.currency}\t"
                               f"{money_str(total)}\t{t.recorded_at.isoformat()}\tseed:{inv_id}\n")
            with cur.copy("""COPY invoice_lines (invoice_id, line_no, tenant_id, description, meter, price_version_id,
                                 tier_index, quantity, unit_price, exact_amount, amount, service_month, kind)
                             FROM STDIN""") as cp_l:
                for t in invoices:
                    inv_id, cid, m, qty, exact, total, fy, number = t.invoice
                    cp_l.write(f"{inv_id}\t1\t{tid}\tapi_calls tier 1 @ {API_TIERS[0]['unit_price']}\tapi_calls\t"
                               f"{self.api_price}\t0\t{qty}\t{API_TIERS[0]['unit_price']}\t{exact}\t"
                               f"{money_str(total)}\t{m}\tusage\n")
            for fy, last in self.counters.items():
                cur.execute("""INSERT INTO invoice_counters (tenant_id, fy, last_number) VALUES (%s, %s, %s)
                               ON CONFLICT (tenant_id, fy) DO UPDATE SET last_number = EXCLUDED.last_number""",
                            (tid, fy, last))
            cur.execute("UPDATE ledger_heads SET seq = %s, hash = %s WHERE tenant_id = %s",
                        (self.seq, self.head, tid))

    # -- periods and the open month -----------------------------------------
    def close_history_periods(self) -> None:
        for m in self.history:
            cutoff = at(next_month(m), 3600)
            self.conn.execute(
                """INSERT INTO periods (tenant_id, month, status, cutoff_at, closed_at)
                   VALUES (%s, %s, 'closed', %s, %s)""", (self.tenant_id, m, cutoff, cutoff + timedelta(hours=2)))

    def open_month_usage(self) -> int:
        rng, m, tid = self.rng, self.open_month, self.tenant_id
        days = (next_month(m) - m).days
        n = 0
        with self.conn.cursor().copy("""COPY usage_events (tenant_id, event_id, revision, customer_id, meter,
                                            quantity, occurred_at, received_at, payload_hash) FROM STDIN""") as cp:
            for i, cid in enumerate(self.customers[:self.open_customers]):
                for k in range(10):
                    meter = "api_calls" if k < 8 else "storage_gb"
                    qty = Decimal(rng.randint(100, 30_000)) if meter == "api_calls" else Decimal(rng.randint(1, 500))
                    occurred = at(m, rng.uniform(0, days * 86400 - 120)).replace(microsecond=0)
                    received = min(occurred + timedelta(seconds=rng.randint(1, 60)), self.now)
                    ev = EventIn(f"seed-{m:%Y%m}-{i:06d}-{k}", 0, cid, meter, qty, occurred)
                    cp.write(f"{tid}\t{ev.event_id}\t0\t{cid}\t{meter}\t{qty}\t{occurred.isoformat()}\t"
                             f"{received.isoformat()}\t{bytea(ev.content_hash())}\n")
                    n += 1
        return n


async def seal_all(tenant_ids) -> int:
    """Seal balance rollups for every tenant with a ledger (idempotent), once
    its backfilled history is complete."""
    from app import db
    from app.services import rollups
    await db.open_pools()
    try:
        return sum([len(await rollups.seal(t)) for t in tenant_ids])
    finally:
        await db.close_pools()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--size", default="small", help="small (100k entries), medium (1M), large (10M) or a number")
    args = ap.parse_args()
    target = parse_size(args.size)
    now = datetime.now(UTC)
    open_month = prev_month(month_start(now.date()))
    print(f"seed={args.seed} size={target:,} entries  open month {open_month:%Y-%m}, "
          f"history {HISTORY_MONTHS} months before it")

    t_all = time.monotonic()
    with psycopg.connect(settings.owner_db, autocommit=True) as conn:
        conn.execute("SET synchronous_commit = off")      # seed only; a crash just means re-running it
        for idx, (name, weight, currency, fy_start) in enumerate(TENANTS):
            # One random stream per tenant: skipping a seeded tenant cannot shift the others.
            rng = Rng(f"billing-ledger:{args.seed}:{target}:{idx}")
            customers = max(10, round(target * weight / (ENTRIES_PER_CUSTOMER_MONTH * HISTORY_MONTHS)))
            s = TenantSeeder(conn, rng, name, currency, fy_start, customers, open_month, now)
            done = s.existing_transactions()
            if done is not None:
                print(f"  {name}: already seeded ({s.tenant_id}, {done:,} transactions), skipped. "
                      f"If an earlier seed was interrupted, run `make clean up seed`.")
                continue
            t0 = time.monotonic()
            with conn.transaction():
                s.create_reference_data()
                s.close_history_periods()
                events = s.open_month_usage()
            s.write_history()
            print(f"  {name} ({s.tenant_id}): {customers:,} customers, {s.seq:,} transactions, "
                  f"{s.entries:,} entries, {events:,} open-month events in {time.monotonic() - t0:.0f}s")
        t0 = time.monotonic()
        sealed = asyncio.run(seal_all([r[0] for r in conn.execute("SELECT tenant_id FROM ledger_heads")]))
        print(f"sealed {sealed} months of balance rollups in {time.monotonic() - t0:.0f}s")
        # VACUUM, not just ANALYZE: it sets the visibility map, without which an
        # index-only scan still visits the table for every row.
        print("vacuum + analyze ...")
        conn.execute("VACUUM (ANALYZE)")
    print(f"done in {time.monotonic() - t_all:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
