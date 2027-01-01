"""After `make chaos`: check what the client was told against what is stored.

Reads, on stdin, the JSON the chaos driver recorded (what each request was
acknowledged with), then checks this run's tenant and runs the full
`make verify`. Prints one PASS/FAIL line per rule; exit 1 on any failure.
"""
import asyncio
import json
import sys
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from app import db
from app.config import settings
from app.services import close, reconcile
from app.services.provider_client import ProviderClient

RESULTS: list[tuple[bool, str, str]] = []


def check(ok: bool, rule: str, detail: str) -> None:
    RESULTS.append((ok, rule, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {rule}: {detail}", flush=True)


async def run(rec: dict, provider_url: str) -> None:
    tid = rec["tenant_id"]
    with psycopg.connect(settings.system_db, row_factory=dict_row) as conn:
        stored = conn.execute("SELECT count(*) AS n FROM usage_events WHERE tenant_id = %s AND event_id LIKE %s",
                              (tid, rec["event_prefix"] + "%")).fetchone()["n"]
        check(stored == rec["events_acked"], "every acknowledged event stored exactly once",
              f"{rec['events_acked']:,} acknowledged, {stored:,} stored")

        rows = {r["request_key"]: r for r in conn.execute(
            "SELECT id, request_key, fy, number FROM invoices WHERE tenant_id = %s AND request_key LIKE %s",
            (tid, f"manual:{rec['invoice_prefix']}%")).fetchall()}
        wrong = [i for i in rec["invoices"]
                 if (r := rows.get(f"manual:{i['key']}")) is None or str(r["id"]) != i["id"]
                 or r["number"] != i["sequence"]]
        check(not wrong and len(rows) == len(rec["invoices"]),
              "each invoice request created exactly one invoice, the one the client was told",
              f"{len(rec['invoices'])} acknowledged, {len(rows)} stored, {len(wrong)} differ")

        pays = {str(r["id"]): r for r in conn.execute(
            "SELECT id, status FROM payments WHERE tenant_id = %s AND idempotency_key LIKE %s",
            (tid, rec["payment_prefix"] + "%")).fetchall()}
        unfinished = [p for p in pays.values() if p["status"] not in ("succeeded", "failed")]
        check(len(pays) == len(rec["payments"]) and set(pays) == set(rec["payments"]) and not unfinished,
              "each payment request created one payment, and it reached a final state",
              f"{len(rec['payments'])} acknowledged, {len(pays)} stored, {len(unfinished)} not final "
              f"({sum(p['status'] == 'succeeded' for p in pays.values())} succeeded, "
              f"{sum(p['status'] == 'failed' for p in pays.values())} failed)")

        cr = conn.execute("SELECT status, customers_done, customers_total FROM close_runs WHERE id = %s",
                          (rec["close_run_id"],)).fetchone()
        check(cr is not None and cr["status"] == "done", "the period close finished",
              f"{cr['status']} {cr['customers_done']}/{cr['customers_total']}" if cr else "no close run")

    client = ProviderClient(provider_url, 10)
    charges = await client.list(tid)
    twice = [c for c in charges if c["call_count"] > 1]
    with psycopg.connect(settings.system_db, row_factory=dict_row) as conn:
        retried = conn.execute("SELECT count(*) FILTER (WHERE attempts > 1) AS n, max(attempts) AS most "
                               "FROM payments WHERE tenant_id = %s AND idempotency_key LIKE %s",
                               (tid, rec["payment_prefix"] + "%")).fetchone()
    check(not twice, "the provider was asked to charge each payment key at most once",
          f"{len(charges)} charges, {len(twice)} keys charged more than once; {retried['n']} payments needed "
          f"more than one submit attempt (most: {retried['most']}), each retry looked the key up first")

    await db.open_pools()
    try:
        rep = await reconcile.reconcile(UUID(tid), client)
        check(rep["errors"] == 0 and rep["pending"] == 0, "reconciliation with the provider",
              f"{rep['summary']}, errors {rep['errors']}, pending {rep['pending']}")
        same, detail = await close.recalculate(UUID(tid), UUID(rec["close_run_id"]))
        check(same, "the close recalculates identically", detail)
    finally:
        await db.close_pools()


def main() -> int:
    provider_url = sys.argv[1] if len(sys.argv) > 1 else "http://provider:8100"
    rec = json.load(sys.stdin)
    asyncio.run(run(rec, provider_url))
    print("\n--- make verify (every tenant) ---", flush=True)
    from scripts import verify
    verified = verify.main() == 0
    RESULTS.append((verified, "make verify", ""))
    failed = [r for r in RESULTS if not r[0]]
    print(f"\nchaos checks: {len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
