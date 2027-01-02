"""make load: drive the running system through the load balancer and print the
result against every target in the brief.

    python -m scripts.load --base-url http://lb/api [--only balance,invoicing,fairness,ingestion]
                           [--duration 600] [--seed 42]

Needs `make seed` first. It talks to the API over HTTP only; the database
connection (owner role) is used just to create API keys for the seeded tenants
and, afterwards, to check invoice numbers and ingested rows independently of
what the API said.

Scenarios, run one after another so they do not distort each other:
  invoicing  200 simultaneous POST /v1/invoices for one tenant. Target: every
             one 201, numbers contiguous, no duplicates, no 5xx.
  balance    balance on a past date for the largest tenant, 80% per-customer AR,
             20% tenant-wide REVENUE / CASH, half of them "as known at" a past
             time. Target: p95 < 300 ms.
  fairness   tenant B at normal load (10 ingest batches/s of 20 events plus
             5 balance reads/s) alone, then again while tenant A sends 10x
             B's ingest load. Target: B's p95 grows by at most 25%.
  ingestion  2,000 events/s in batches of 100 across every seeded tenant,
             5% of events re-sent duplicates, for --duration seconds (600 = the
             brief's 10 minutes). Target: 2,000 accepted-or-deduplicated events/s
             sustained, no errors, duplicate count exactly as sent.
  recovery   not driven here: `make chaos` kills processes during load.
"""
import argparse
import asyncio
import hashlib
import json
import multiprocessing
import random
import secrets
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import httpx
import psycopg

from app.config import settings

UTC = timezone.utc


# --------------------------------------------------------------------------
# Measurement helpers
# --------------------------------------------------------------------------
@dataclass
class Stats:
    latencies: list[float] = field(default_factory=list)   # seconds, successful requests
    codes: Counter = field(default_factory=Counter)

    def add(self, seconds: float, code: int) -> None:
        self.codes[code] += 1
        if 200 <= code < 300:
            self.latencies.append(seconds)

    def pct(self, p: float) -> float:
        if not self.latencies:
            return float("nan")
        xs = sorted(self.latencies)
        return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))] * 1000

    def summary(self) -> str:
        return (f"n={sum(self.codes.values())} p50={self.pct(50):.1f}ms p95={self.pct(95):.1f}ms "
                f"p99={self.pct(99):.1f}ms max={self.pct(100):.1f}ms codes={dict(sorted(self.codes.items()))}")

    @property
    def server_errors(self) -> int:
        return sum(n for c, n in self.codes.items() if c >= 500 or c == 0)


RESULTS: list[tuple[str, str, str, bool | None]] = []   # area, target, measured, passed


def report(area: str, target: str, measured: str, passed: bool | None) -> None:
    RESULTS.append((area, target, measured, passed))
    verdict = {True: "PASS", False: "FAIL", None: "n/a "}[passed]
    print(f"  => {verdict}  {area}: {measured}  (target: {target})", flush=True)


async def timed(client: httpx.AsyncClient, stats: Stats, method: str, url: str, **kw) -> httpx.Response | None:
    t0 = time.perf_counter()
    try:
        r = await client.request(method, url, **kw)
    except httpx.HTTPError:
        stats.add(time.perf_counter() - t0, 0)          # 0 = connection error / timeout
        return None
    stats.add(time.perf_counter() - t0, r.status_code)
    return r


# --------------------------------------------------------------------------
# Setup: tenants, keys, customers from the seeded data
# --------------------------------------------------------------------------
@dataclass
class TenantInfo:
    id: uuid.UUID
    name: str
    key: str
    transactions: int
    customers: list[uuid.UUID]
    first_day: date
    last_day: date
    fy_start: int


def setup(rng: random.Random) -> tuple[list[TenantInfo], int]:
    with psycopg.connect(settings.owner_db, autocommit=True) as conn:
        rows = conn.execute(
            """SELECT t.id, t.name, t.fy_start_month, h.seq FROM tenants t JOIN ledger_heads h ON h.tenant_id = t.id
                ORDER BY h.seq DESC, t.id""").fetchall()
        if len(rows) < 2:
            sys.exit("need at least two seeded tenants: run `make seed` first")
        entries = conn.execute("SELECT count(*) FROM ledger_entries").fetchone()[0]
        tenants = []
        for tid, name, fy_start, seq in rows:
            key = "load_" + secrets.token_urlsafe(24)
            conn.execute("INSERT INTO api_keys (key_hash, tenant_id, label) VALUES (%s, %s, 'make load')",
                         (hashlib.sha256(key.encode()).digest(), tid))
            custs = [r[0] for r in conn.execute(
                "SELECT id FROM customers WHERE tenant_id = %s AND erased_at IS NULL ORDER BY id LIMIT 5000", (tid,))]
            lo, hi = conn.execute(
                "SELECT min(effective_date), max(effective_date) FROM ledger_transactions WHERE tenant_id = %s",
                (tid,)).fetchone()
            rng.shuffle(custs)
            tenants.append(TenantInfo(tid, name, key, seq, custs, lo or date.today(), hi or date.today(), fy_start))
    return tenants, entries


def auth(t: TenantInfo) -> dict:
    return {"Authorization": f"Bearer {t.key}"}


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------
async def scenario_invoicing(client: httpx.AsyncClient, tenants: list[TenantInfo], rng: random.Random) -> None:
    t = tenants[-1]                       # the smallest tenant: its counter is not touched by other scenarios
    print(f"\n[invoicing] 200 simultaneous invoices for {t.name}", flush=True)
    stats, start = Stats(), asyncio.Event()
    results: list[dict] = []

    async def one(i: int) -> None:
        body = {"customer_id": str(rng.choice(t.customers)),
                "lines": [{"description": "load test service", "quantity": "1", "unit_price": "10.00"}]}
        await start.wait()
        r = await timed(client, stats, "POST", "/v1/invoices", json=body,
                        headers=auth(t) | {"Idempotency-Key": f"load-{uuid.uuid4()}"})
        if r is not None and r.status_code == 201:
            results.append(r.json())
    tasks = [asyncio.create_task(one(i)) for i in range(200)]
    await asyncio.sleep(0.2)
    start.set()                           # release all 200 at once
    await asyncio.gather(*tasks)
    print(f"  {stats.summary()}")

    seqs = sorted(r["sequence"] for r in results)
    fys = {r["fy"] for r in results}
    contiguous = bool(seqs) and seqs == list(range(seqs[0], seqs[0] + len(seqs)))
    with psycopg.connect(settings.owner_db) as conn:
        db_ok = all(conn.execute(
            """SELECT count(*) = max(number) AND count(DISTINCT number) = count(*)
                 AND max(number) = (SELECT last_number FROM invoice_counters WHERE tenant_id = %s AND fy = %s)
                 FROM invoices WHERE tenant_id = %s AND fy = %s""", (t.id, fy, t.id, fy)).fetchone()[0]
            for fy in fys)
    dupes = len(seqs) - len(set(seqs))
    report("Concurrent invoicing", "200 simultaneous: no gaps, duplicates or server errors",
           f"{len(results)}/200 created, numbers {seqs[0] if seqs else '-'}..{seqs[-1] if seqs else '-'}, "
           f"contiguous={contiguous}, duplicates={dupes}, 5xx={stats.server_errors}, whole FY gapless in DB={db_ok}",
           len(results) == 200 and contiguous and dupes == 0 and stats.server_errors == 0 and db_ok)


def balance_request(t: TenantInfo, rng: random.Random) -> tuple[str, str, dict]:
    span = (t.last_day - t.first_day).days
    on = t.first_day + timedelta(days=rng.randint(0, max(span, 0)))
    params = {"on": on.isoformat()}
    if rng.random() < 0.5:                # "as the books stood then": a past transaction time
        params["as_of"] = (datetime.combine(on, datetime.min.time(), UTC)
                           + timedelta(days=rng.randint(1, 60))).isoformat()
    if rng.random() < 0.8:
        return "customer AR", f"/v1/balances/{rng.choice(t.customers)}", params
    code = rng.choice(["REVENUE", "CASH"])
    return f"tenant {code}", f"/v1/accounts/{code}/balance", params


async def scenario_balance(client: httpx.AsyncClient, tenants: list[TenantInfo], entries: int,
                           rng: random.Random, requests: int, concurrency: int) -> None:
    t = tenants[0]
    print(f"\n[balance] {requests} past-date balances for {t.name} ({t.transactions:,} transactions; "
          f"{entries:,} ledger entries in the database), concurrency {concurrency}", flush=True)
    overall, by_kind = Stats(), {}
    queue = [balance_request(t, rng) for _ in range(requests)]
    # Warm-up: a few requests so connection setup is not measured.
    for kind, url, params in queue[:20]:
        await client.get(url, params=params, headers=auth(t))

    async def worker() -> None:
        while queue:
            kind, url, params = queue.pop()
            s = by_kind.setdefault(kind, Stats())
            t0 = time.perf_counter()
            try:
                r = await client.get(url, params=params, headers=auth(t))
                code = r.status_code
            except httpx.HTTPError:
                code = 0
            dt = time.perf_counter() - t0
            s.add(dt, code)
            overall.add(dt, code)
    t0 = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    elapsed = time.perf_counter() - t0
    for kind, s in sorted(by_kind.items()):
        print(f"  {kind:14s} {s.summary()}")
    print(f"  {'all':14s} {overall.summary()}  ({requests / elapsed:.0f} req/s)")
    mismatches = await check_balances(client, t, rng, 50)
    report("Balance on a past date", f"p95 < 300 ms with {entries:,} entries",
           f"p95 {overall.pct(95):.0f} ms overall; " + ", ".join(
               f"{k} p95 {s.pct(95):.0f} ms" for k, s in sorted(by_kind.items())) +
           f"; errors {overall.server_errors}; {mismatches} of 50 answers differ from a plain SUM",
           overall.pct(95) < 300 and overall.server_errors == 0 and mismatches == 0)


async def check_balances(client: httpx.AsyncClient, t: TenantInfo, rng: random.Random, n: int) -> int:
    """Fast is worthless if wrong: compare API answers with a plain SUM over the
    entries, computed directly in the database."""
    bad = 0
    with psycopg.connect(settings.owner_db) as conn:
        for _ in range(n):
            kind, url, params = balance_request(t, rng)
            body = (await client.get(url, params=params, headers=auth(t))).json()
            got = body.get("receivable", body.get("balance"))
            code, cust = ("AR", url.rsplit("/", 1)[1]) if kind == "customer AR" else (kind.split()[1], None)
            expect = conn.execute(
                """SELECT coalesce(sum(e.amount), 0) FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
                    WHERE a.tenant_id = %s AND a.code = %s AND a.customer_id IS NOT DISTINCT FROM %s::uuid
                      AND e.effective_date <= %s AND (%s::timestamptz IS NULL OR e.recorded_at <= %s::timestamptz)""",
                (t.id, code, cust, params["on"], params.get("as_of"), params.get("as_of"))).fetchone()[0]
            if str(expect) != got:
                bad += 1
                print(f"  MISMATCH {kind} {params}: api {got}, plain sum {expect}")
    return bad


def make_events(t: TenantInfo, rng: random.Random, n: int, prefix: str, counter: list[int]) -> list[dict]:
    now = datetime.now(UTC)
    out = []
    for _ in range(n):
        counter[0] += 1
        out.append({"event_id": f"{prefix}-{counter[0]}", "customer_id": str(rng.choice(t.customers)),
                    "meter": "api_calls" if rng.random() < 0.8 else "storage_gb",
                    "quantity": str(rng.randint(1, 500)),
                    "occurred_at": (now - timedelta(seconds=rng.randint(0, 7200))).isoformat()})
    return out


async def paced(rate_per_s: float, duration: float, fn, max_in_flight: int = 256) -> int:
    """Open-loop load: start fn() rate_per_s times a second regardless of how
    long earlier calls take (a closed loop would hide queueing delay)."""
    sem, tasks, sent = asyncio.Semaphore(max_in_flight), set(), 0
    t0 = time.perf_counter()
    while (elapsed := time.perf_counter() - t0) < duration:
        due = int(elapsed * rate_per_s) + 1
        while sent < due:
            await sem.acquire()
            task = asyncio.create_task(fn(sent))
            task.add_done_callback(lambda _t: sem.release())
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            sent += 1
        await asyncio.sleep(max(0.0, (sent / rate_per_s) - (time.perf_counter() - t0)))
    if tasks:
        await asyncio.gather(*tasks)
    return sent


async def scenario_fairness(client: httpx.AsyncClient, tenants: list[TenantInfo], rng: random.Random,
                            phase_seconds: float) -> None:
    a, b = tenants[1], tenants[2]
    run = uuid.uuid4().hex[:8]
    print(f"\n[fairness] victim {b.name}, noisy {a.name}, {phase_seconds:.0f}s per phase", flush=True)
    counter = [0]

    def victim(stats: Stats):
        async def ingest(_: int) -> None:
            await timed(client, stats, "POST", "/v1/usage", headers=auth(b),
                        json={"events": make_events(b, rng, 20, f"fair-{run}-b", counter)})

        async def read(_: int) -> None:
            kind, url, params = balance_request(b, rng)
            await timed(client, stats, "GET", url, params=params, headers=auth(b))
        return ingest, read

    # Warm-up, unmeasured: otherwise "alone" runs on cold connections and caches
    # and looks slower than "loaded", which flatters the result.
    ingest, read = victim(Stats())
    await asyncio.gather(paced(10, 10, ingest), paced(5, 10, read))

    alone = Stats()
    ingest, read = victim(alone)
    await asyncio.gather(paced(10, phase_seconds, ingest), paced(5, phase_seconds, read))
    print(f"  B alone          {alone.summary()}")

    loaded, noisy = Stats(), Stats()
    ingest, read = victim(loaded)

    async def tenfold(_: int) -> None:
        await timed(client, noisy, "POST", "/v1/usage", headers=auth(a),
                    json={"events": make_events(a, rng, 20, f"fair-{run}-a", counter)})
    await asyncio.gather(paced(10, phase_seconds, ingest), paced(5, phase_seconds, read),
                         paced(100, phase_seconds, tenfold))
    print(f"  B with A at 10x  {loaded.summary()}")
    print(f"  A at 10x         {noisy.summary()}")
    growth = (loaded.pct(95) / alone.pct(95) - 1) * 100
    report("Fairness", "noisy tenant at 10x adds <= 25% to others' response time",
           f"B p95 {alone.pct(95):.0f} -> {loaded.pct(95):.0f} ms ({growth:+.0f}%), "
           f"p50 {alone.pct(50):.0f} -> {loaded.pct(50):.0f} ms; B errors {loaded.server_errors}; "
           f"A got {noisy.codes.get(429, 0)} x 429 of {sum(noisy.codes.values())}",
           growth <= 25 and loaded.server_errors == 0 and alone.server_errors == 0)

    # Informational stress: A sends as fast as 64 connections allow, in batches
    # of 500. 10x "normal" does not saturate this system, so this is the phase
    # that actually exercises the per-tenant limit (429 + Retry-After).
    flooded, flood = Stats(), Stats()
    ingest, read = victim(flooded)

    # The flood runs in its own OS process. Generating and sending 500-event
    # batches over 64 connections keeps one Python event loop at 100% CPU; when
    # the victim shared that loop, its measured latency was mostly time spent
    # waiting inside the load client (seen with docker stats: client 100%,
    # API processes ~5%, database ~20%).
    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()
    proc = ctx.Process(target=_flood_process, args=(str(client.base_url), a, phase_seconds, f"fair-{run}-f", q))
    proc.start()
    await asyncio.gather(paced(10, phase_seconds, ingest), paced(5, phase_seconds, read))
    codes, lats = await asyncio.to_thread(q.get)
    await asyncio.to_thread(proc.join)
    flood.codes.update(codes)
    flood.latencies.extend(lats)
    accepted = flood.codes.get(200, 0) * 500 / phase_seconds
    growth_f = (flooded.pct(95) / alone.pct(95) - 1) * 100
    print(f"  B with A flooding {flooded.summary()}")
    print(f"  A flooding       {flood.summary()}  (~{accepted:,.0f} events/s accepted for A)")
    report("Fairness (flood, info)", "B's p95 while A sends as fast as it can",
           f"B p95 {alone.pct(95):.0f} -> {flooded.pct(95):.0f} ms ({growth_f:+.0f}%); B errors "
           f"{flooded.server_errors}; A got {flood.codes.get(429, 0)} x 429 of {sum(flood.codes.values())}", None)


def _flood_process(base_url: str, a: "TenantInfo", seconds: float, prefix: str, q) -> None:
    """Child process for the flood phase: 64 connections sending 500-event batches."""
    async def go() -> None:
        stats, rng, counter = Stats(), random.Random(), [0]
        limits = httpx.Limits(max_connections=64, max_keepalive_connections=64)
        async with httpx.AsyncClient(base_url=base_url, timeout=30, limits=limits) as c:
            stop = time.perf_counter() + seconds

            async def hammer() -> None:
                while time.perf_counter() < stop:
                    await timed(c, stats, "POST", "/v1/usage", headers=auth(a),
                                json={"events": make_events(a, rng, 500, prefix, counter)})
            await asyncio.gather(*[hammer() for _ in range(64)])
        q.put((dict(stats.codes), stats.latencies))
    asyncio.run(go())


async def scenario_ingestion(client: httpx.AsyncClient, tenants: list[TenantInfo], rng: random.Random,
                             duration: float, rate: int = 2000, batch: int = 100, dup_share: float = 0.05) -> None:
    run = uuid.uuid4().hex[:8]
    per_batch_dups = round(batch * dup_share)
    print(f"\n[ingestion] {rate} events/s for {duration:.0f}s, batches of {batch} "
          f"({per_batch_dups} re-sent duplicates each), across {len(tenants)} tenants", flush=True)
    stats, outcome, retries = Stats(), Counter(), Counter()
    sent_recent: dict[uuid.UUID, list[dict]] = {t.id: [] for t in tenants}
    counter, dup_sent = [0], [0]
    weights = [max(t.transactions, 1) for t in tenants]
    t_start = time.perf_counter()
    window: list[tuple[float, int]] = []          # (time, events) for the per-10s throughput line

    async def one(i: int) -> None:
        t = rng.choices(tenants, weights)[0]
        fresh = make_events(t, rng, batch - per_batch_dups, f"ing-{run}", counter)
        pool = sent_recent[t.id]
        dups = [dict(e) for e in rng.sample(pool, min(per_batch_dups, len(pool)))]
        events = fresh + dups
        for attempt in range(5):
            r = await timed(client, stats, "POST", "/v1/usage", headers=auth(t), json={"events": events})
            if r is not None and r.status_code == 200:
                outcome.update(r.json()["counts"])
                dup_sent[0] += len(dups)
                pool.extend(fresh)
                del pool[:-2000]
                window.append((time.perf_counter(), len(events)))
                return
            retries["429" if r is not None and r.status_code == 429 else "error"] += 1
            await asyncio.sleep(1.0 if r is not None and r.status_code == 429 else 0.2 * (attempt + 1))
        outcome["gave_up"] += len(events)

    async def progress() -> None:
        while time.perf_counter() - t_start < duration:
            await asyncio.sleep(10)
            now = time.perf_counter()
            last = sum(n for ts, n in window if ts > now - 10)
            print(f"  t={now - t_start:4.0f}s  last 10s: {last / 10:6.0f} events/s  "
                  f"p95 {stats.pct(95):.0f} ms  retries {dict(retries)}", flush=True)
    prog = asyncio.create_task(progress())
    sent = await paced(rate / batch, duration, one)
    prog.cancel()
    elapsed = time.perf_counter() - t_start
    done_events = outcome["accepted"] + outcome["duplicate"]
    eps = done_events / elapsed
    print(f"  {stats.summary()}")
    print(f"  batches {sent}, outcomes {dict(outcome)}, duplicates sent {dup_sent[0]}, retries {dict(retries)}")
    with psycopg.connect(settings.owner_db) as conn:
        stored = conn.execute("SELECT count(*) FROM usage_events WHERE event_id LIKE %s", (f"ing-{run}-%",)).fetchone()[0]
    print(f"  usage_events rows stored for this run: {stored:,} (accepted per API: {outcome['accepted']:,})")
    ok = (eps >= rate * 0.98 and outcome["gave_up"] == 0 and outcome["duplicate"] == dup_sent[0]
          and stored == outcome["accepted"] and stats.server_errors == 0)
    report("Ingestion", f"{rate:,} events/s for {duration:.0f}s with 5% duplicates",
           f"{eps:,.0f} events/s over {elapsed:.0f}s; p95 {stats.pct(95):.0f} ms; duplicates detected "
           f"{outcome['duplicate']:,}/{dup_sent[0]:,} sent; stored {stored:,} = accepted {outcome['accepted']:,}; "
           f"5xx {stats.server_errors}; 429 retries {retries['429']}", ok)


# --------------------------------------------------------------------------
async def main_async(args) -> int:
    rng = random.Random(args.seed)
    tenants, entries = setup(rng)
    print(f"load test against {args.base_url}: {len(tenants)} tenants, {entries:,} ledger entries")
    only = set(args.only.split(",")) if args.only else {"invoicing", "balance", "fairness", "ingestion"}
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=400)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as client:
        if "invoicing" in only:
            await scenario_invoicing(client, tenants, rng)
        if "balance" in only:
            await scenario_balance(client, tenants, entries, rng, args.balance_requests, args.concurrency)
        if "fairness" in only:
            await scenario_fairness(client, tenants, rng, args.fairness_seconds)
        if "ingestion" in only:
            await scenario_ingestion(client, tenants, rng, args.duration)
    report("Recovery", "work resumes after any single process is killed", "measured by `make chaos`", None)

    print("\n" + "=" * 100)
    print(f"RESULTS  {datetime.now(UTC):%Y-%m-%d %H:%M}Z  entries={entries:,}")
    for area, target, measured, passed in RESULTS:
        print(f"{ {True: 'PASS', False: 'FAIL', None: 'n/a '}[passed]}  {area:24s} {measured}")
    print(json.dumps({"results": [dict(area=a, target=t, measured=m, passed=p) for a, t, m, p in RESULTS]}))
    return 0 if all(p is not False for *_, p in RESULTS) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="make load")
    ap.add_argument("--base-url", default="http://lb/api")
    ap.add_argument("--only", default="", help="comma list: invoicing,balance,fairness,ingestion")
    ap.add_argument("--duration", type=float, default=600, help="ingestion seconds (brief: 600)")
    ap.add_argument("--balance-requests", type=int, default=3000)
    ap.add_argument("--concurrency", type=int, default=16, help="balance scenario concurrency")
    ap.add_argument("--fairness-seconds", type=float, default=30)
    ap.add_argument("--seed", type=int, default=42)
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
