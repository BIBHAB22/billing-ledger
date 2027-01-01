"""Prepare a fresh tenant for one `make chaos` run and print it as JSON.

The tenant gets the same shape as a seeded one (scripts/seed.py): closed
history, tiered prices, and raw usage in the last finished month, so the run
can close that month while processes are being killed. A new tenant per run
means runs never interfere and every check can look at this tenant alone.
"""
import argparse
import asyncio
import hashlib
import json
import secrets
import sys
import time
from datetime import datetime, timezone

import psycopg

from app.config import settings
from app.services.close import month_start, prev_month
from scripts.seed import Rng, TenantSeeder, seal_all


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--customers", type=int, default=4000)
    args = ap.parse_args()
    now = datetime.now(timezone.utc)
    open_month = prev_month(month_start(now.date()))
    rng = Rng(f"chaos:{args.seed}:{time.time_ns()}")
    with psycopg.connect(settings.owner_db, autocommit=True) as conn:
        s = TenantSeeder(conn, rng, f"Chaos run {now:%Y-%m-%d %H:%M:%S} seed {args.seed}", "INR", 4,
                         args.customers, open_month, now)
        s.open_customers = args.customers              # every customer has usage: a longer close
        with conn.transaction():
            s.create_reference_data()
            s.close_history_periods()
            events = s.open_month_usage()
        s.write_history()
        key = "chaos_" + secrets.token_urlsafe(24)
        conn.execute("INSERT INTO api_keys (key_hash, tenant_id, label) VALUES (%s, %s, 'make chaos')",
                     (hashlib.sha256(key.encode()).digest(), s.tenant_id))
    asyncio.run(seal_all([s.tenant_id]))
    print(json.dumps({"tenant_id": str(s.tenant_id), "key": key, "month": open_month.isoformat(),
                      "customers": [str(c) for c in s.customers[:500]], "open_month_events": events,
                      "transactions": s.seq}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
