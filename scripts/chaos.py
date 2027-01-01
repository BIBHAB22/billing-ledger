#!/usr/bin/env python3
"""make chaos: crash processes at random while real work is running, then check
every financial rule.

    python3 scripts/chaos.py [--seed 42] [--duration 120] [--compose "docker compose"]

Runs on the host with the standard library only. What it does:

1. Creates a fresh tenant with history and a finished month of usage
   (backend/scripts/chaos_setup.py), so this run's results stand alone.
2. Starts work through the load balancer, the way a client would:
     - usage batches (100 events each);
     - invoices, each followed by a payment for it (the simulated provider keeps
       its faults on: timeouts after charging, errors, duplicate and reordered
       notifications);
     - the period close of the finished month.
   Every request is retried until it succeeds, with the same idempotency key,
   as a careful client would. What each request was acknowledged with is
   recorded.
3. Meanwhile crashes a random process every few seconds: an API process, a
   worker, the database, the payment provider or the load balancer. Once the
   close is about 20% done, it also crashes the worker running it. A crash is a
   SIGKILL to the container's main process, sent from the Docker host's process
   namespace: no shutdown, no cleanup. Docker's restart policy restarts it; this
   script never repairs anything.
4. Stops crashing, waits for the system to settle (payments final, close done),
   then runs backend/scripts/chaos_check.py: what the client was told against
   what is stored, provider charges, reconciliation, close recalculation, and
   the full `make verify`.

The crash schedule comes from --seed, so a run can be repeated.
"""
from __future__ import annotations

import argparse
import json
import random
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
T0 = time.monotonic()
LOCK = threading.Lock()
COMPOSE: list[str] = ["docker", "compose"]
# Weights: how often each process is picked. API processes and workers do most
# of the work; the database and load balancer are single points, killed less.
VICTIMS = {"api1": 3, "api2": 3, "api3": 3, "worker1": 3, "worker2": 3, "db": 2, "provider": 1, "lb": 1}


def log(msg: str) -> None:
    with LOCK:
        print(f"[{time.monotonic() - T0:6.1f}s] {msg}", flush=True)


def compose(*args: str, input: str | None = None, check: bool = True) -> str:
    r = subprocess.run(COMPOSE + list(args), cwd=ROOT, input=input, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(COMPOSE + list(args))} failed:\n{r.stderr[-2000:]}")
    return r.stdout


def env_value(name: str, default: str) -> str:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip()
    return default


# --------------------------------------------------------------------------
# HTTP client that retries like a careful client
# --------------------------------------------------------------------------
class Api:
    def __init__(self, base: str, key: str):
        self.base, self.key = base, key
        self.transient: Counter = Counter()      # (operation, status) -> count; status 0 = no response
        self.requests = 0
        self.waits: list[tuple[float, str]] = []    # (seconds until success, op) for requests that needed retries

    def call(self, method: str, path: str, body: dict | None = None, headers: dict | None = None,
             timeout: float = 15) -> tuple[int, dict | None]:
        data = json.dumps(body).encode() if body is not None else None
        h = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        with LOCK:
            self.requests += 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None
        except (urllib.error.URLError, OSError, ValueError):
            return 0, None

    def until_ok(self, op: str, method: str, path: str, ok: tuple[int, ...], body: dict | None = None,
                 headers: dict | None = None, give_up_after: float = 600) -> dict:
        """Retry with the same body and headers (so the same idempotency key)
        until one of `ok` comes back."""
        start = time.monotonic()
        deadline, delay, tries = start + give_up_after, 0.2, 0
        while True:
            status, data = self.call(method, path, body, headers)
            tries += 1
            if status in ok:
                if tries > 1:
                    with LOCK:
                        self.waits.append((time.monotonic() - start, op))
                return data or {}
            if status in (400, 401, 403, 404, 409, 422):
                raise RuntimeError(f"{op}: {status} {data} is not retryable")
            with LOCK:
                self.transient[(op, status)] += 1
            if time.monotonic() > deadline:
                raise RuntimeError(f"{op}: still failing after {give_up_after:.0f}s (last status {status})")
            time.sleep(delay)
            delay = min(delay * 1.5, 2.0)


# --------------------------------------------------------------------------
# Crashing processes
# --------------------------------------------------------------------------
def crash(service: str) -> str:
    """SIGKILL the service's main process from the Docker host's PID namespace.
    To Docker this is a crash, so the restart policy brings it back."""
    cid = compose("ps", "-q", service).strip()
    if not cid:
        return "not running"
    info = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}} {{.Config.Image}} {{.RestartCount}}", cid],
                          capture_output=True, text=True).stdout.split()
    if len(info) != 3 or info[0] == "0":
        return "not running"
    pid, image, restarts = info
    # Any image with a shell will do; use the service's own so nothing is downloaded.
    subprocess.run(["docker", "run", "--rm", "--pid=host", "--network=none", "--entrypoint", "sh",
                    image, "-c", f"kill -9 {pid}"], capture_output=True, text=True)
    return f"pid {pid} killed (restart #{int(restarts) + 1})"


def running(service: str) -> bool:
    cid = compose("ps", "-q", service).strip()
    if not cid:
        return False
    return subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", cid],
                          capture_output=True, text=True).stdout.strip() == "true"


# --------------------------------------------------------------------------
def main() -> int:
    global COMPOSE
    ap = argparse.ArgumentParser(description="make chaos")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--duration", type=float, default=120, help="seconds of crashing")
    ap.add_argument("--gap", type=float, nargs=2, default=(4, 10), metavar=("MIN", "MAX"),
                    help="seconds between crashes")
    ap.add_argument("--customers", type=int, default=4000)
    ap.add_argument("--compose", default="docker compose")
    args = ap.parse_args()
    COMPOSE = shlex.split(args.compose)
    rng = random.Random(args.seed)
    base = f"http://localhost:{env_value('LB_PORT', '8088')}/api"

    log(f"seed {args.seed}: {args.duration:.0f}s of crashes every {args.gap[0]:.0f}-{args.gap[1]:.0f}s, "
        f"through {base}")
    compose("up", "-d", "--wait")
    out = compose("run", "--rm", "--no-deps", "-T", "migrate", "python", "-m", "scripts.chaos_setup",
                  "--seed", str(args.seed), "--customers", str(args.customers))
    setup = json.loads(out.strip().splitlines()[-1])
    api = Api(base, setup["key"])
    customers = setup["customers"]
    run = uuid.uuid4().hex[:8]
    log(f"tenant {setup['tenant_id']}: {setup['transactions']:,} history transactions, "
        f"{setup['open_month_events']:,} usage events in {setup['month'][:7]} to close")

    rec = {"tenant_id": setup["tenant_id"], "event_prefix": f"chaos-{run}-", "events_acked": 0,
           "invoice_prefix": f"chaos-{run}-inv-", "invoices": [], "payment_prefix": f"chaos-{run}-pay-",
           "payments": [], "close_run_id": None}
    stop_work = threading.Event()
    stop_crashing = threading.Event()
    errors: list[str] = []
    crashes: list[str] = []

    def guarded(fn):
        def wrapper():
            try:
                fn()
            except Exception as e:                      # a client that gave up is a finding
                errors.append(f"{fn.__name__}: {e}")
                log(f"ERROR {fn.__name__}: {e}")
        return wrapper

    @guarded
    def ingest():
        wr = random.Random(rng.random())
        while not stop_work.is_set():
            now = datetime.now(timezone.utc)
            batch_id = uuid.uuid4().hex[:10]
            events = [{"event_id": f"{rec['event_prefix']}{batch_id}-{i}", "customer_id": wr.choice(customers),
                       "meter": "api_calls", "quantity": str(wr.randint(1, 500)),
                       "occurred_at": (now - timedelta(seconds=wr.randint(0, 3600))).isoformat()}
                      for i in range(100)]
            res = api.until_ok("usage", "POST", "/v1/usage", (200,), body={"events": events})
            counts = res.get("counts", {})
            if counts.get("accepted", 0) + counts.get("duplicate", 0) != 100:
                errors.append(f"usage batch {batch_id}: unexpected outcome {counts}")
            with LOCK:
                rec["events_acked"] += 100
            time.sleep(0.25)

    @guarded
    def invoice_and_pay():
        wr = random.Random(rng.random())
        while not stop_work.is_set():
            n = uuid.uuid4().hex[:12]
            key = f"{rec['invoice_prefix']}{n}"
            body = {"customer_id": wr.choice(customers),
                    "lines": [{"description": "chaos service", "quantity": str(wr.randint(1, 5)),
                               "unit_price": f"{wr.randint(100, 9999) / 100:.2f}"}]}
            inv = api.until_ok("invoice", "POST", "/v1/invoices", (201,), body=body,
                               headers={"Idempotency-Key": key})
            with LOCK:
                rec["invoices"].append({"key": key, "id": inv["id"], "sequence": inv["sequence"]})
            pay = api.until_ok("payment", "POST", "/v1/payments", (202,), body={"invoice_id": inv["id"]},
                               headers={"Idempotency-Key": f"{rec['payment_prefix']}{n}"})
            with LOCK:
                rec["payments"].append(pay["id"])
            time.sleep(0.3)

    @guarded
    def period_close():
        r = api.until_ok("close", "POST", f"/v1/periods/{setup['month']}/close", (202,))
        rec["close_run_id"] = r["id"]
        log(f"close of {setup['month'][:7]} started: run {r['id']}")

    def close_progress() -> dict | None:
        if not rec["close_run_id"]:
            return None
        status, r = api.call("GET", f"/v1/close-runs/{rec['close_run_id']}")
        return r if status == 200 else None

    @guarded
    def crasher():
        forced = False
        while not stop_crashing.wait(rng.uniform(*args.gap)):
            p = close_progress()
            if (not forced and p and p["customers_total"]
                    and p["customers_done"] >= 0.2 * p["customers_total"] and p["status"] == "running"):
                who = compose("exec", "-T", "db", "psql", "-U", "postgres", "-d", "billing", "-Atqc",
                              f"SELECT locked_by FROM jobs WHERE dedupe_key = 'close:{rec['close_run_id']}'",
                              check=False).strip()
                if who in VICTIMS and running(who):
                    forced = True
                    what = crash(who)
                    crashes.append(who)
                    log(f"CRASH {who} (running the close, at {p['customers_done']}/{p['customers_total']}): {what}")
                    continue
            victim = rng.choices(list(VICTIMS), weights=list(VICTIMS.values()))[0]
            if not running(victim):
                log(f"skip {victim}: still restarting")
                continue
            what = crash(victim)
            crashes.append(victim)
            p = close_progress()
            log(f"CRASH {victim}: {what}" + (f"  (close {p['customers_done']}/{p['customers_total']} {p['status']})"
                                             if p else ""))

    stalls: list[float] = []                            # seconds the close made no progress, per pause

    def close_watch():
        last_done, since = None, time.monotonic()
        while True:
            p = close_progress()
            if p and p["status"] == "done":
                if last_done is not None and last_done < p["customers_done"]:
                    stalls.append(time.monotonic() - since)
                return
            if p:
                if p["customers_done"] != last_done:
                    if last_done is not None:
                        stalls.append(time.monotonic() - since)
                    last_done, since = p["customers_done"], time.monotonic()
            time.sleep(1)

    threads = [threading.Thread(target=f) for f in (ingest, ingest, invoice_and_pay, invoice_and_pay, period_close)]
    watcher = threading.Thread(target=close_watch, daemon=True)
    watcher.start()
    for t in threads:
        t.start()
    killer = threading.Thread(target=crasher)
    killer.start()

    t_end = time.monotonic() + args.duration
    while time.monotonic() < t_end:
        time.sleep(10)
        p = close_progress()
        log(f"progress: {rec['events_acked']:,} events, {len(rec['invoices'])} invoices, "
            f"{len(rec['payments'])} payments acknowledged; close "
            + (f"{p['customers_done']}/{p['customers_total']} {p['status']}" if p else "n/a")
            + f"; {sum(api.transient.values())} failed attempts retried so far")
    stop_crashing.set()
    killer.join()
    log(f"crashes stopped ({len(crashes)}: {dict(Counter(crashes))}); letting clients finish")
    stop_work.set()
    for t in threads:
        t.join()
    log("waiting for every service to be healthy again")
    compose("up", "-d", "--wait")

    # Settle: every payment final, close done. Only waiting, never repairing.
    deadline = time.monotonic() + 600
    pending = set(rec["payments"])
    while pending and time.monotonic() < deadline:
        for pid in list(pending):
            status, p = api.call("GET", f"/v1/payments/{pid}")
            if status == 200 and p["status"] in ("succeeded", "failed"):
                pending.discard(pid)
        if pending:
            time.sleep(2)
    log(f"payments: {len(rec['payments']) - len(pending)}/{len(rec['payments'])} final")
    while time.monotonic() < deadline:
        p = close_progress()
        if p and p["status"] == "done":
            break
        time.sleep(2)
    p = close_progress()
    log(f"close: {p['customers_done']}/{p['customers_total']} {p['status']}" if p else "close: no run")
    watcher.join(timeout=5)

    print("\nclient view")
    print(f"  requests sent: {api.requests:,}; failed attempts retried with the same key:")
    for (op, status), n in sorted(api.transient.items()):
        print(f"    {op:8s} {'no response' if status == 0 else status}: {n}")
    if api.waits:
        waits = sorted(api.waits)
        print(f"  requests that needed retries: {len(waits)}; time until they succeeded: "
              f"median {waits[len(waits) // 2][0]:.1f}s, longest {waits[-1][0]:.1f}s ({waits[-1][1]})")
    if stalls:
        long = sorted(s for s in stalls if s >= 3)
        print(f"  close: longest pause without progress {max(stalls):.0f}s; pauses of 3s or more: "
              f"{', '.join(f'{s:.0f}s' for s in long) or 'none'}")
    for e in errors:
        print(f"  CLIENT ERROR {e}")

    print("\nchecks", flush=True)
    r = subprocess.run(COMPOSE + ["run", "--rm", "--no-deps", "-T", "migrate", "python", "-m", "scripts.chaos_check"],
                       cwd=ROOT, input=json.dumps(rec), text=True, stderr=subprocess.DEVNULL)
    ok = r.returncode == 0 and not errors
    print(f"\nCHAOS {'PASSED' if ok else 'FAILED'}: {len(crashes)} crashes {dict(Counter(crashes))}, "
          f"seed {args.seed}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
