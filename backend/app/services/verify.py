"""Independent checks of every financial rule. Used by `make verify`, `make chaos`
and the tests. Reads through the system role (RLS bypass, read-only grants) and
streams rows, so memory stays flat at 10M entries.

Each check returns findings; an empty list means the rule holds.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row

from ..domain.ledger import GENESIS, Posting, canonical, chain_hash


@dataclass
class Finding:
    check: str
    tenant_id: str | None
    detail: str

    def __str__(self) -> str:
        return f"[{self.check}] tenant={self.tenant_id} {self.detail}"


def verify_chain(conn: psycopg.Connection) -> list[Finding]:
    """Hash chain, gapless sequence, balanced transactions, stored head."""
    with conn.transaction():
        return _verify_chain(conn)


def _verify_chain(conn: psycopg.Connection) -> list[Finding]:
    out: list[Finding] = []
    heads = {str(r["tenant_id"]): r for r in conn.execute("SELECT * FROM ledger_heads").fetchall()}
    seen_last: dict[str, tuple[int, bytes]] = {}

    cur = conn.cursor(name="verify_chain", row_factory=dict_row)
    cur.itersize = 20000
    cur.execute("""
        SELECT t.tenant_id, t.seq, t.id, t.idempotency_key, t.kind, t.effective_date, t.recorded_at,
               t.ref_type, t.ref_id, t.memo, t.prev_hash, t.hash,
               coalesce(json_agg(json_build_array(a.code, a.customer_id, e.amount::text,
                                                  e.effective_date, e.recorded_at)
                                 ORDER BY e.line_no) FILTER (WHERE e.line_no IS NOT NULL), '[]') AS entries
          FROM ledger_transactions t
          LEFT JOIN ledger_entries e ON e.tenant_id = t.tenant_id AND e.txn_seq = t.seq
          LEFT JOIN accounts a ON a.id = e.account_id
         GROUP BY t.tenant_id, t.seq
         ORDER BY t.tenant_id, t.seq""")
    tenant = None
    expect_seq, prev = 1, GENESIS
    last_rec = None  # recorded_at of the previous transaction of this tenant
    for r in cur:
        tid = str(r["tenant_id"])
        if tid != tenant:
            if tenant is not None:
                seen_last[tenant] = (expect_seq - 1, prev)
            tenant, expect_seq, prev, last_rec = tid, 1, GENESIS, None
        # recorded_at is stamped under the ledger head lock, so it must never go
        # down as seq goes up. If it does, the database clock stepped backwards,
        # and "as known at" views and rollup sealing can no longer be trusted.
        if last_rec is not None and r["recorded_at"] < last_rec:
            out.append(Finding("clock", tid, f"seq {r['seq']}: recorded_at {r['recorded_at']} is earlier "
                                             f"than the previous transaction's {last_rec} (clock went backwards)"))
        last_rec = r["recorded_at"]
        if r["seq"] != expect_seq:
            out.append(Finding("chain", tid, f"sequence gap: expected {expect_seq}, found {r['seq']} "
                                             f"(transactions {expect_seq}..{r['seq'] - 1} missing)"))
        if bytes(r["prev_hash"]) != prev:
            out.append(Finding("chain", tid, f"seq {r['seq']}: prev_hash does not match previous transaction"))
        postings = [Posting(code, cust, Decimal(amt)) for code, cust, amt, _, _ in r["entries"]]
        if len(postings) < 2 or sum((p.amount for p in postings), Decimal(0)) != 0:
            out.append(Finding("balance", tid, f"seq {r['seq']}: {len(postings)} entries, "
                                               f"sum {sum((p.amount for p in postings), Decimal(0))}"))
        for _, _, _, eff, rec in r["entries"]:
            if str(eff) != r["effective_date"].isoformat():
                out.append(Finding("chain", tid, f"seq {r['seq']}: entry effective_date differs from transaction"))
                break
        recomputed = chain_hash(bytes(r["prev_hash"]), canonical(
            tenant_id=tid, seq=r["seq"], txn_id=str(r["id"]), idempotency_key=r["idempotency_key"],
            kind=r["kind"], effective_date=r["effective_date"], recorded_at=r["recorded_at"],
            ref_type=r["ref_type"], ref_id=r["ref_id"], memo=r["memo"], postings=postings))
        if recomputed != bytes(r["hash"]):
            out.append(Finding("chain", tid, f"seq {r['seq']}: content does not match its hash (altered)"))
        prev = bytes(r["hash"])
        expect_seq = r["seq"] + 1
    cur.close()
    if tenant is not None:
        seen_last[tenant] = (expect_seq - 1, prev)

    for tid, h in heads.items():
        last_seq, last_hash = seen_last.get(tid, (0, GENESIS))
        if h["seq"] != last_seq or bytes(h["hash"]) != last_hash:
            out.append(Finding("chain", tid, f"head says seq {h['seq']}, ledger ends at seq {last_seq}: "
                                             f"newest transactions removed or head altered"))
    for tid in seen_last.keys() - heads.keys():
        out.append(Finding("chain", tid, "ledger has transactions but no head"))
    return out


def verify_invoices(conn: psycopg.Connection) -> list[Finding]:
    out: list[Finding] = []
    # Gapless numbering: numbers are exactly 1..N and the counter agrees.
    for r in conn.execute("""
        SELECT c.tenant_id, c.fy, c.last_number, count(i.id) AS n,
               coalesce(min(i.number), 0) AS lo, coalesce(max(i.number), 0) AS hi,
               count(DISTINCT i.number) AS distinct_n
          FROM invoice_counters c LEFT JOIN invoices i ON i.tenant_id = c.tenant_id AND i.fy = c.fy
         GROUP BY c.tenant_id, c.fy, c.last_number""").fetchall():
        if not (r["n"] == r["distinct_n"] == r["hi"] == r["last_number"] and r["lo"] in (0, 1)):
            out.append(Finding("invoice_numbers", str(r["tenant_id"]),
                               f"fy {r['fy']}: {r['n']} invoices, numbers {r['lo']}..{r['hi']}, "
                               f"counter {r['last_number']}"))
    # Lines add up to the total.
    for r in conn.execute("""
        SELECT i.tenant_id, i.id, i.number, i.total, coalesce(sum(l.amount), 0) AS lines
          FROM invoices i LEFT JOIN invoice_lines l ON l.invoice_id = i.id
         GROUP BY i.id HAVING i.total <> coalesce(sum(l.amount), 0)""").fetchall():
        out.append(Finding("invoice_lines", str(r["tenant_id"]),
                           f"invoice {r['number']}: lines {r['lines']} != total {r['total']}"))
    # Every invoice is in the ledger exactly once, for its total, on AR.
    for r in conn.execute("""
        SELECT i.tenant_id, i.id, i.number, i.total, i.customer_id,
               (SELECT sum(e.amount) FROM ledger_transactions t
                  JOIN ledger_entries e ON e.tenant_id = t.tenant_id AND e.txn_seq = t.seq
                  JOIN accounts a ON a.id = e.account_id
                 WHERE t.tenant_id = i.tenant_id AND t.idempotency_key = 'invoice:' || i.id
                   AND a.code = 'AR') AS ar
          FROM invoices i WHERE i.total <> 0""").fetchall():
        if r["ar"] != r["total"]:
            out.append(Finding("invoice_ledger", str(r["tenant_id"]),
                               f"invoice {r['number']} total {r['total']} but AR posting {r['ar']}"))
    return out


def verify_payments(conn: psycopg.Connection) -> list[Finding]:
    out: list[Finding] = []
    for r in conn.execute("""
        SELECT p.tenant_id, p.id, p.status, p.amount,
               (SELECT count(*) FROM ledger_transactions t
                 WHERE t.tenant_id = p.tenant_id AND t.idempotency_key = 'payment:' || p.id) AS posted
          FROM payments p""").fetchall():
        should = 1 if r["status"] == "succeeded" else 0
        if r["posted"] != should:
            out.append(Finding("payment_ledger", str(r["tenant_id"]),
                               f"payment {r['id']} is {r['status']} but posted {r['posted']} times"))
    return out


def verify_rollups(conn: psycopg.Connection) -> list[Finding]:
    """Sealed rollups equal a fresh aggregation of the entries they summarise,
    and sealed months have no holes."""
    out: list[Finding] = []
    for r in conn.execute("""
        SELECT tenant_id, count(*) AS n, min(recorded_month) AS lo, max(recorded_month) AS hi
          FROM ledger_rollup_months GROUP BY tenant_id""").fetchall():
        expect = (r["hi"].year - r["lo"].year) * 12 + r["hi"].month - r["lo"].month + 1
        if r["n"] != expect:
            out.append(Finding("rollups", str(r["tenant_id"]),
                               f"sealed months {r['lo']}..{r['hi']} have holes ({r['n']} of {expect})"))
    for r in conn.execute("""
        WITH sealed AS (
          SELECT tenant_id, (max(recorded_month) + interval '1 month') AT TIME ZONE 'UTC' AS upto
            FROM ledger_rollup_months GROUP BY tenant_id),
        actual AS (
          SELECT a.tenant_id, a.id AS account_id,
                 date_trunc('month', e.recorded_at AT TIME ZONE 'UTC')::date AS recorded_month,
                 date_trunc('month', e.effective_date)::date AS effective_month,
                 sum(e.amount) AS amount, count(*) AS entries
            FROM sealed s JOIN accounts a ON a.tenant_id = s.tenant_id AND a.customer_id IS NULL
            JOIN ledger_entries e ON e.account_id = a.id AND e.recorded_at < s.upto
           GROUP BY 1, 2, 3, 4)
        SELECT coalesce(x.tenant_id, r.tenant_id) AS tenant_id,
               coalesce(x.account_id, r.account_id) AS account_id,
               coalesce(x.recorded_month, r.recorded_month) AS recorded_month,
               coalesce(x.effective_month, r.effective_month) AS effective_month,
               x.amount AS actual, r.amount AS rolled_up
          FROM actual x FULL JOIN ledger_rollups r
            ON r.account_id = x.account_id AND r.recorded_month = x.recorded_month
           AND r.effective_month = x.effective_month
         WHERE x.amount IS DISTINCT FROM r.amount OR x.entries IS DISTINCT FROM r.entries
         LIMIT 100""").fetchall():
        out.append(Finding("rollups", str(r["tenant_id"]),
                           f"account {r['account_id']} recorded {r['recorded_month']:%Y-%m} effective "
                           f"{r['effective_month']:%Y-%m}: entries sum {r['actual']}, rollup {r['rolled_up']}"))
    return out


def verify_anchors(conn: psycopg.Connection, path=None) -> list[Finding]:
    """Every head ever anchored outside the database must still be in the ledger:
    catches removing the newest transactions together with the head, and
    rewriting a tail of the chain with consistent hashes."""
    from .anchors import anchor_file, read
    path = path or anchor_file()
    anchors, problems = read(path)
    out = [Finding("anchors", None, p) for p in problems]
    if not anchors:
        return out
    latest: dict[str, tuple[int, str]] = {}
    for a in anchors:
        if a.seq >= latest.get(a.tenant_id, (0, ""))[0]:
            latest[a.tenant_id] = (a.seq, a.hash)
    rows = conn.execute(
        """SELECT a.tenant_id, a.seq, a.hash, encode(t.hash, 'hex') AS found
             FROM unnest(%s::uuid[], %s::bigint[], %s::text[]) AS a(tenant_id, seq, hash)
             LEFT JOIN ledger_transactions t ON t.tenant_id = a.tenant_id AND t.seq = a.seq""",
        ([a.tenant_id for a in anchors], [a.seq for a in anchors], [a.hash for a in anchors])).fetchall()
    for r in rows:
        if r["found"] is None:
            out.append(Finding("anchors", str(r["tenant_id"]),
                               f"anchored transaction seq {r['seq']} no longer exists: newest transactions removed"))
        elif r["found"] != r["hash"]:
            out.append(Finding("anchors", str(r["tenant_id"]),
                               f"seq {r['seq']} hash differs from its anchor: history rewritten and re-hashed"))
    heads = {str(r["tenant_id"]): r["seq"] for r in conn.execute("SELECT tenant_id, seq FROM ledger_heads")}
    for tid, (seq, _) in latest.items():
        if heads.get(tid, 0) < seq:
            out.append(Finding("anchors", tid, f"head says seq {heads.get(tid, 0)} but seq {seq} was anchored: "
                                              f"head rolled back"))
    return out


def run_all(url: str) -> dict[str, list[Finding]]:
    with psycopg.connect(url, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        return {
            "ledger chain and balance": verify_chain(conn),
            "invoices": verify_invoices(conn),
            "payments": verify_payments(conn),
            "balance rollups match entries": verify_rollups(conn),
            "ledger matches anchors kept outside the database": verify_anchors(conn),
        }
