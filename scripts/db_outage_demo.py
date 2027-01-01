#!/usr/bin/env python3
"""Demo: issue invoices while the database is down, then watch them get numbers.

    python3 scripts/db_outage_demo.py <api key> [count]

Stops the database container, posts invoices through the load balancer (each
answered 202 with a provisional reference), starts the database again and
polls each reference until a worker has issued it. Standard library only.
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEY, COUNT = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 5
def _lb_port() -> str:
    env = ROOT / ".env"
    for line in (env.read_text().splitlines() if env.exists() else []):
        if line.startswith("LB_PORT="):
            return line.split("=", 1)[1].strip()
    return "8088"


BASE = f"http://localhost:{_lb_port()}/api"


def call(method, path, body=None, headers=None):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def compose(*args):
    subprocess.run(["docker", "compose", *args], cwd=ROOT, check=True, capture_output=True)


status, tenant_customers = call("POST", "/v1/customers", {"external_ref": f"outage-demo-{uuid.uuid4().hex[:6]}"})
customer = tenant_customers["id"]
print(f"customer {customer} created while the database is up")

compose("stop", "db")
print(">>> database stopped")
refs = []
for i in range(COUNT):
    t0 = time.monotonic()
    status, body = call("POST", "/v1/invoices",
                        {"customer_id": customer, "lines": [{"description": f"demo {i}", "quantity": "1",
                                                             "unit_price": "25.00"}]},
                        {"Idempotency-Key": f"outage-{uuid.uuid4()}"})
    print(f"  POST /v1/invoices -> {status} in {time.monotonic() - t0:.2f}s: {body.get('status')} "
          f"{body.get('reference', body)}")
    refs.append(body.get("reference"))
status, body = call("GET", f"/v1/spool/{refs[0]}")
print(f"  GET /v1/spool/{refs[0]} -> {body.get('status')}")

compose("start", "db")
print(">>> database started")
t0 = time.monotonic()
pending = set(r for r in refs if r)
while pending and time.monotonic() - t0 < 120:
    for ref in sorted(pending):
        status, body = call("GET", f"/v1/spool/{ref}")
        if status == 200 and body.get("status") in ("issued", "rejected"):
            print(f"  {ref} -> {body['status']} as invoice {body.get('number')} "
                  f"after {time.monotonic() - t0:.1f}s")
            pending.discard(ref)
    time.sleep(1)
print("all spooled invoices issued" if not pending else f"still pending: {pending}")
sys.exit(1 if pending else 0)
