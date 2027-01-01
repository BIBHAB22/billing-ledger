"""make key: create an API key for a tenant, to try the API by hand.

    python -m scripts.apikey                      # list tenants
    python -m scripts.apikey --tenant "Quarry Games"
    python -m scripts.apikey --tenant "My Co" --create   # new empty tenant

The key is printed once; only its sha256 is stored, like every other key.
"""
import argparse
import hashlib
import secrets
import sys
import uuid

import psycopg

from app.config import settings


def main() -> int:
    ap = argparse.ArgumentParser(description="create an API key")
    ap.add_argument("--tenant", help="tenant name or id")
    ap.add_argument("--create", action="store_true", help="create the tenant if no tenant has this name")
    args = ap.parse_args()
    with psycopg.connect(settings.owner_db, autocommit=True) as conn:
        if not args.tenant:
            print(f"{'tenant id':38s} {'transactions':>12s}  name")
            for tid, name, seq in conn.execute(
                    """SELECT t.id, t.name, coalesce(h.seq, 0) FROM tenants t
                         LEFT JOIN ledger_heads h ON h.tenant_id = t.id ORDER BY 3 DESC, t.name"""):
                print(f"{str(tid):38s} {seq:>12,}  {name}")
            print('\nmake key TENANT="<name or id>"   (add CREATE=1 to make a new empty tenant)')
            return 0
        rows = conn.execute("SELECT id, name FROM tenants WHERE id::text = %s OR name = %s ORDER BY created_at DESC",
                            (args.tenant, args.tenant)).fetchall()
        if not rows:
            if not args.create:
                print(f"no tenant named {args.tenant!r}; run without TENANT to list them, or add CREATE=1")
                return 1
            tid = uuid.uuid4()
            conn.execute("INSERT INTO tenants (id, name) VALUES (%s, %s)", (tid, args.tenant))
            rows = [(tid, args.tenant)]
        if len(rows) > 1:
            print(f"{len(rows)} tenants are named {args.tenant!r} (seeded with different seeds); using the newest. "
                  f"Pass an id to choose.")
        tid, name = rows[0]
        key = "key_" + secrets.token_urlsafe(24)
        conn.execute("INSERT INTO api_keys (key_hash, tenant_id, label) VALUES (%s, %s, 'make key')",
                     (hashlib.sha256(key.encode()).digest(), tid))
    print(f"tenant: {name} ({tid})\nAPI key (shown once): {key}\n")
    print("Open http://localhost:8088/api/docs, click Authorize and paste it, or use curl:")
    print(f'  curl -H "Authorization: Bearer {key}" "http://localhost:8088/api/v1/reconciliation"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
