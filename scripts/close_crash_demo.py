#!/usr/bin/env python3
"""Demo for the screen recording: a worker crashes during a period close, and
another one finishes it.

    python3 scripts/close_crash_demo.py <api key> [YYYY-MM-01]

Starts (or reopens) the close of the month, waits until it is about 20% done,
then SIGKILLs the worker running it, the same way `make chaos` does: from the
Docker host's process namespace, so Docker sees a crash and restarts the
container. Prints progress every second until another worker has finished the
close, then recalculates it. Standard library only; works with Docker Desktop,
Colima or Linux, whatever the project folder is called.

Pick a tenant whose month is still open (make key lists tenants). Opening the
Period close page in the UI at the same time shows the same close live.
"""
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chaos import compose, crash, env_value, running  # noqa: E402  (same crash as make chaos)

if len(sys.argv) < 2:
    sys.exit(__doc__)
KEY = sys.argv[1].strip()
MONTH = sys.argv[2] if len(sys.argv) > 2 else (date.today().replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
BASE = f"http://localhost:{env_value('LB_PORT', '8088')}/api"
T0 = time.monotonic()


def call(method: str, path: str) -> dict:
    req = urllib.request.Request(BASE + path, method=method, headers={"Authorization": f"Bearer {KEY}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path}: {e.code} {e.read().decode()[:300]}")


def say(msg: str) -> None:
    print(f"[{time.monotonic() - T0:5.1f}s] {msg}", flush=True)


run = call("POST", f"/v1/periods/{MONTH}/close")
rid = run["id"]
say(f"close of {MONTH[:7]} started: run {rid} ({run['status']})")
if run["status"] == "done":
    sys.exit("that month is already closed; pick a tenant or month that is still open")

while True:
    r = call("GET", f"/v1/close-runs/{rid}")
    if r["status"] != "running" or (r["customers_total"] and r["customers_done"] >= 0.2 * r["customers_total"]):
        break
    time.sleep(0.2)
if r["status"] != "running":
    sys.exit("the close finished before the crash; use a tenant with more customers")

who = compose("exec", "-T", "db", "psql", "-U", "postgres", "-d", "billing", "-Atqc",
              f"SELECT locked_by FROM jobs WHERE dedupe_key = 'close:{rid}'", check=False).strip()
if not who or not running(who):
    sys.exit(f"could not find the worker running the close (got {who!r})")
what = crash(who)
say(f">>> CRASHED {who} at {r['customers_done']:,}/{r['customers_total']:,}: {what}")

last = None
while True:
    try:
        r = call("GET", f"/v1/close-runs/{rid}")
    except SystemExit:
        raise
    state = (r["customers_done"], r["status"])
    if state != last:
        say(f"progress {r['customers_done']:,}/{r['customers_total']:,} {r['status']}")
        last = state
    if r["status"] != "running":
        break
    time.sleep(1)

check = call("POST", f"/v1/close-runs/{rid}/recalculate")
say(f"recalculated from the frozen inputs: {'identical' if check['identical'] else check['detail']}")
say(f"{who} was restarted by Docker: {'yes' if running(who) else 'not yet'}")
