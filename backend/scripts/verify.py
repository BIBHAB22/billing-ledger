"""make verify: every financial rule, against the live database. Exit 1 on any finding."""
import os
import sys
import time

from app.services.verify import run_all


def main() -> int:
    url = os.environ.get("SYSTEM_DATABASE_URL") or os.environ["OWNER_DATABASE_URL"]
    t0 = time.monotonic()
    results = run_all(url)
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
