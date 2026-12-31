"""make verify: every financial rule, against the live database. Exit 1 on any finding."""
import asyncio
import sys
import time

import psycopg

from app.config import settings
from app.services.verify import Finding, run_all


async def verify_closes() -> list[Finding]:
    """Recalculate every finished close from its frozen inputs; it must match what was issued."""
    from app import db
    from app.services import close
    with psycopg.connect(settings.system_db) as conn:
        runs = conn.execute("SELECT tenant_id, id, month FROM close_runs WHERE status = 'done' "
                            "ORDER BY tenant_id, month").fetchall()
    await db.open_pools()
    out = []
    try:
        for tenant_id, run_id, month in runs:
            ok, detail = await close.recalculate(tenant_id, run_id)
            if not ok:
                out.append(Finding("close_recalc", str(tenant_id), f"{month:%Y-%m}: {detail}"))
    finally:
        await db.close_pools()
    return out


def main() -> int:
    t0 = time.monotonic()
    results = run_all(settings.system_db)
    results["period closes recalculate identically"] = asyncio.run(verify_closes())
    failed = 0
    for check, findings in results.items():
        print(f"{'FAIL' if findings else 'ok  '}  {check}" + (f"  ({len(findings)} findings)" if findings else ""))
        for f in findings[:50]:
            print(f"        {f}")
        failed += len(findings)
    print(f"verified in {time.monotonic() - t0:.1f}s: {'FAILED' if failed else 'all rules hold'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
