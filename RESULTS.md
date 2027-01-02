# Results

Everything here was measured with `make seed SIZE=large` then `make load`. The
raw output of every run quoted here is in [`results/`](results/).

These measurements were taken on 2027-01-01 with the seed's tenants labelled
in USD, EUR and GBP. The project later switched to Indian rupees (DECISIONS.md);
the seed writes the same amounts in the same order, so only the currency label
changed. After re-seeding from scratch in INR (9.95M entries, 2.6M invoices),
`make verify` passed every rule in 142 s.

## Hardware

| | |
|---|---|
| Host | Apple M4 Pro (12 cores), 24 GB, macOS 27.3 |
| Limit | Colima VM with **4 CPUs and 8 GB**, Docker 29.5 (everything runs inside it) |
| Inside the VM | db 1.5 CPU / 3 GB, api1-3 0.5 CPU / 512 MB each, worker1-2 0.35 CPU each, provider 0.15, nginx 0.15 (= 4.0 CPU). The load generator runs in the same VM without a limit, so it competes with the system for the same 4 CPUs. |
| Data | 9,957,278 ledger entries (seed 42, size large: 5 tenants, 113k customers, 23 months of history), plus 75k open-month usage events |

## Targets

Full run: [`results/load-full.txt`](results/load-full.txt) (2027-01-01, 9,957,278 entries).
Fairness re-run with warm-up and a flood phase: [`results/fairness.txt`](results/fairness.txt).

| Area | Target | Measured | |
|---|---|---|---|
| Ingestion | 2,000 events/s for 10 min, 5% duplicates | 2,000 events/s over 600 s; p95 20 ms; 1,140,000 accepted = 1,140,000 rows stored; 59,965 of 59,965 re-sent duplicates reported as duplicates; 0 errors, 0 retries | PASS |
| Balance on a past date | p95 < 300 ms at 10M entries | p95 55 ms on a warm cache, 147 ms in the full run right after `make verify`; 0 of 50 answers differ from a plain SUM (see bottleneck below) | PASS |
| Concurrent invoicing | 200 simultaneous for one client | 200/200 created, numbers 3001..3200 contiguous, 0 duplicates, 0 server errors; the whole financial year is gapless in the database | PASS |
| Fairness | a client at 10x normal load adds <= 25% to others | victim p95 22 ms alone, 11 ms with the other client at 10x | PASS, but see below |
| Fairness under flood (our own, harder test) | | victim p95 22 ms alone -> **10 ms** while one client sends as fast as 64 connections allow, with the per-tenant event budget (2 Jan). Without the budget, same test: 83 ms. The first runs of this test (574 ms) were mostly time spent inside the load client; see below | PASS (after fix) |
| Recovery | work resumes after any single process is killed | `make chaos`: 16 crashes in 2 minutes (API processes, workers, database, load balancer) during ingestion, invoicing, payments and a 4,000-customer close; every check passes, nothing repaired by hand; clients waited at most 3.2 s; the close paused at most 17 s (the 15 s worker lease). See [Recovery](#recovery-make-chaos) | PASS |

**How "normal load" is defined.** The victim (Orchid Health) sends 10
ingestion batches of 20 events and 5 balance reads per second. 10x is the
noisy client (Bluebird Logistics) at 100 batches of 20 events per second,
2,000 events/s.

**The fairness pass is weaker than it looks.** 10x normal load does not come
near this system's capacity, so it never exercises the per-tenant limit (0 of
3,000 requests got 429). The victim was even *faster* with the noisy client
running, after an unmeasured warm-up too; a likely cause is idle virtual CPUs
waking up slowly at low load, not confirmed. So we added a flood phase: the
noisy client sends batches of 500 events as fast as 64 connections allow. It
gets about 69,000 events/s accepted and 2,079 of 6,245 requests rejected with
429, and the victim's p95 rises from 22 ms to 574 ms (p99 1.1 s), with no
errors. The limit counts concurrent requests per tenant (3 per API process),
not the work in them: 9 concurrent batches of 500 events still take all of
the database's 1.5 CPUs.

**Event budget added, and the measurement fixed (2 Jan 2027).** Each API
process now charges an ingestion batch its number of events against a
per-tenant token bucket (6,000 events/s per tenant in total, split over the 3
processes, burst 5,000; `app/fairness.py`), and refuses a repeat of a batch it
just refused before reading its body.

With only that change the victim's p95 under the flood stayed at 568 ms
([`results/fairness-budget.txt`](results/fairness-budget.txt)), although the
flooding client was held to ~6,500 events/s. `docker stats` during the flood
showed why: the load client was at 100% CPU while the API processes were at
about 5%, the database about 20% and the load balancer about 6%. The victim's
requests were sent from the same Python event loop as the 64 flooding
connections, so most of the measured time was spent waiting inside the load
client. `make load` now runs the flood in its own process. Same test, both
ways, raw output kept:

| Flood phase (flood in its own process) | Without the budget | With the budget |
|---|---|---|
| Events/s accepted for the flooding client | ~61,000 | ~6,500 |
| Victim p95 / p99 | 83 ms / 149 ms | **10 ms / 25 ms** |
| Victim errors | 0 | 0 |
| Raw output | [`fairness-no-budget-separate-client.txt`](results/fairness-no-budget-separate-client.txt) | [`fairness-budget-separate-client.txt`](results/fairness-budget-separate-client.txt) |

So the budget is what keeps the victim fast (83 -> 10 ms), and the earlier
574 ms mostly measured the load client, not the system. The normal 10x test
still passes (victim p95 22 -> 11 ms, 0 of 3,000 refused). Two attempts made
before the measurement was fixed are kept too: checking the budget after
parsing the body ([`fairness-budget-parse-first.txt`](results/fairness-budget-parse-first.txt))
and a 60 requests/s per-key cap in nginx, removed because it refused 1,141 of
3,000 requests from the normal 10x client
([`fairness-budget-nginx-cap.txt`](results/fairness-budget-nginx-cap.txt)).
Limit: the bucket is per API process, so a tenant whose traffic lands unevenly
on the processes gets a little more or less than 6,000 events/s in total.

## Issuing invoices while the database is down

`python3 scripts/db_outage_demo.py <api key>` stops the database container,
posts five invoices through the load balancer, starts the database and polls
each provisional reference ([raw](results/db-outage.txt)):

| | |
|---|---|
| With the database stopped | 5 of 5 `POST /v1/invoices` answered `202 spooled` in 0-10 ms |
| After it started | all 5 issued 3.1 s later, numbered 2027-000002..000006 in the order accepted, no gaps |

The first attempt at this demo accepted only 1 of 5: the other API processes
had never seen the key and could not check it without the database, and
waited 3 s for a connection first. Fixed with a key cache shared through the
spool volume (hashes only, 24 h) and by not waiting on a database that failed
in the last 2 s.

## Recovery (`make chaos`)

`make chaos` creates a fresh tenant, then for 120 s runs real work through the
load balancer (usage batches, invoices each followed by a payment with the
provider's faults on, and the close of a 4,000-customer month) while it
SIGKILLs a random process every 4-10 s: API processes, workers, the database,
the provider or nginx, plus the worker running the close once it is 20% done.
The kill comes from the Docker host's process namespace, so Docker sees a
crash and its restart policy brings the process back; the script never
repairs anything. Clients retry with the same idempotency keys. Afterwards it
compares what every client was told with what is stored, and runs the full
`make verify`.

Final run, seed 42 ([raw](results/chaos/3-after-resume-fix-seed42.txt)):

| Check | Result |
|---|---|
| crashes | 16: worker1 x4, api1 x3, db x3, worker2 x2, api3 x2, api2, lb |
| every acknowledged usage event stored exactly once | 80,400 acknowledged, 80,400 stored |
| each invoice request created exactly one invoice, the one the client was told | 685 / 685, 0 differ |
| each payment request created one payment, which reached a final state | 685 / 685 (654 succeeded, 31 declined) |
| provider asked to charge each payment key at most once | 685 charges, 0 keys charged twice; 35 payments needed up to 4 submit attempts |
| reconciliation | 685 matched, 0 errors, 0 pending |
| close finished and recalculates identically | 4000/4000, identical |
| `make verify` (every tenant, 10M entries) | all rules hold |
| client impact | 17 requests needed retries; median 0.2 s, longest 3.2 s until success |
| close impact | longest pause 17 s; four pauses of 15-17 s, one per worker crash during the close |

A second seed ([raw](results/chaos/4-after-resume-fix-seed7.txt)) crashed a different mix 18 times
(api1-3 x3 each, worker1 x4, worker2 x3, db, lb): every check passes, 705 payments
matched, clients waited at most 2.9 s, the close paused at most 17 s.

With the invoice spool and anchors in place ([raw](results/chaos/5-with-spool-and-anchors-seed42.txt)):
16 crashes including the database 4 times; every check passes, including
"ledger matches anchors kept outside the database". 262 invoice attempts were
answered `202 spooled` during or just after a database crash; the chaos
client retried each until it got its number, and each of the 411 requests
still produced exactly one invoice. Fewer invoices went through than in
earlier runs (411 vs ~690) because of those retries.

**What chaos found, and what changed.** Every run passed every financial
check, but the close recovered far more slowly than designed:

1. *First run* ([raw](results/chaos/1-first-run-seed42.txt)): the close sat at
   1,253 of 4,000 customers for about 50 s. After two database crashes the
   close job had failed twice with "server closed the connection", and the
   worker counted that as a failed attempt, so its retry delay grew as for a
   bug, up to 30 s. **Fix:** database errors now retry after 1 s; other
   failures keep the growing delay (`b7df32c`, with a test).
2. *Second run* ([raw](results/chaos/2-after-retry-fix-seed42.txt)): the close
   made no progress for **114 s**. Cause: a resumed close re-planned every
   customer it had already invoiced, only to rebuild the run's result hash,
   and the progress counter did not move until it passed its old position.
   Each crash at customer N cost N customers of work, and the next crash
   started the walk again. **Fix:** each customer's digest is stored in the
   same transaction as its invoice and the progress counter, and a resume
   starts at the next customer (migration 006, with a test).
   `recalculate()` still re-derives everything from the frozen inputs, so a
   wrong stored digest would be caught.
3. *After both fixes*: longest pause 17 s, the 15 s lease plus a poll. The
   close advanced from 244 to 2,601 customers while processes were being
   crashed.

**What chaos does not cover.** It crashes one process at a time. It does not
cut the network between processes, fill the disk, lose the database's data
(only the process), or crash the host; those belong to FAILURES.md. nginx is
a single process: while it restarts (about a second) every request fails and
clients retry. Recovery after a worker crash is bounded by the 15 s lease; a
shorter lease means faster takeover but more false takeovers from a worker
that is only slow.

## Bottleneck: balance on a past date at 10M entries

**Symptom.** With 10M entries, `make load` measured a p95 of **1,374 ms** for
past-date balances, far over 300 ms. Per-customer balances were acceptable
(p95 93 ms); tenant-wide accounts were not: REVENUE p95 2,088 ms, CASH p95
1,802 ms ([raw](results/bottleneck/1-before-load.txt)).

**Where the time went** ([plans](results/bottleneck/1-before-explain.txt)):

1. *Tenant-wide accounts.* Northwind's REVENUE account has ~1.4M entries. A
   balance on 2026-03-15 summed 871,836 of them. The plan was an `Index Scan`,
   not an `Index Only Scan`, with `Filter: (tenant_id = ...)`: the row-level
   security policy adds `tenant_id = app_tenant()` to every query, `tenant_id`
   was not in the index, so each of the 871,836 entries cost a heap visit
   (29,315 buffers, 256 ms for one query on a warm cache). Sixteen of these at a
   time on 1.5 database CPUs queue up into seconds.
2. *Per-customer accounts.* The account lookup used
   `customer_id IS NOT DISTINCT FROM $1`, which cannot use the unique index on
   `(tenant_id, code, customer_id)`: every lookup was a sequential scan of
   119,237 account rows (5 ms each, p50 61 ms under load).

**Fix, in two steps, each measured.**

| Step | customer AR p50 / p95 | tenant CASH p95 | tenant REVENUE p95 | all p95 | throughput |
|---|---|---|---|---|---|
| Before | 61 / 93 ms | 1,802 ms | 2,088 ms | **1,374 ms** | 67 req/s |
| 1. `tenant_id` in a covering index, exact account lookup | 2 / 67 ms | 3,801 ms | 4,778 ms | 2,802 ms | 38 req/s |
| 2. + sealed monthly rollups | 8 / 42 ms | 96 ms | 66 ms | **55 ms** | 940 req/s |

Raw: [step 1](results/bottleneck/2-covering-index-load.txt),
[step 2](results/bottleneck/3-rollups-load.txt),
[step 2 plan](results/bottleneck/3-rollups-explain.txt).

*Step 1 fixed customer balances but not tenant-wide ones.* The plan became an
index-only scan with 0 heap fetches and read 4x fewer pages (7,155 buffers),
yet the single query still took 257 ms (316 ms in the
[saved plan](results/bottleneck/2-covering-index-explain.txt)): the cost is summing ~0.9M numerics
(and, as the plan shows, evaluating the RLS expression per row), not reading
them. Under load it was even slower than before, p95 2.8 s; we did not dig
into the extra slowdown because the approach was a dead end either way: no index can
make a sum over 0.9M rows cheap.

*Step 2 changes the amount of work.* `ledger_rollups` holds the sum of
entries per (account, month recorded, month effective) for every fully
finished recorded month. A balance on date D as known at time T is

    rollups recorded before B and effective before D's month
  + entries effective from the start of D's month up to D, recorded up to T
  + entries effective before D's month, recorded from B up to T

where B is the end of the sealed months (at most the start of T's month), so
the two entry terms each cover at most about one month. The same REVENUE
query now reads 14 rollup rows and one month of entries: **4 ms instead of
257 ms**. Why this is safe:

- A month is sealed only after taking and releasing the tenant's ledger head
  lock after the month ended. `ledger.post` stamps `recorded_at` while holding
  that lock, so no entry can appear in a sealed month afterwards.
- Rollups are append-only (trigger) and `make verify` recomputes every one of
  them from the entries ("balance rollups match entries").
- `test_rollups.py` compares 300 random (account, date, as-of) balances
  against a plain sum, with effective and recorded times deliberately out of
  step, and shows that `verify` catches an entry slipped into a sealed month.
- `make load` compares 50 balances from the API with a plain `SUM` computed
  directly in the database: 0 of 50 differ.

*Cost.* A second 641 MB index on `ledger_entries` at 10M entries (the table
with its indexes is 2.7 GB; the whole database 7.0 GB against 1 GB of
`shared_buffers`), 233 rollup rows, and 2 s to seal all 117 tenant-months at
10M entries. Sealing runs after every period close and at the end of
`make seed`. If sealing stops, balances stay correct and get slower.

**Variance.** The full `make load` run, right after `make verify` had read all
10M entries and pushed the indexes out of memory, measured p95 147 ms for
the same scenario ([raw](results/load-full.txt)). Still under the target.

## Other bottlenecks found while building the interface

Raw output: [`results/ui-bottlenecks.txt`](results/ui-bottlenecks.txt), re-measured
2027-01-01 on the large seed (Northwind: 2,735,203 transactions, 1,432,302
invoices) by [`scripts/measure_ui_bottlenecks.sh`](scripts/measure_ui_bottlenecks.sh).

**Reconciliation scanned the whole ledger.** To find which payments were
already posted, reconciliation selected every transaction of kind `payment`.
There is no index on `kind`, so for Northwind it read all 2.7M transactions,
although Northwind has no card payments. Fix (`17716b8`): look the postings
up by their idempotency keys (`payment:<id>`), which have a unique index per
tenant.

| Query, as `billing_app` under row-level security | Plan | Time (3 runs) |
|---|---|---|
| Before: `WHERE kind = 'payment'` | Seq Scan, ~188k pages read | 1,451 / 786 / 725 ms |
| After: `WHERE tenant_id = … AND idempotency_key = ANY(…)` | Index Scan | under 0.1 ms |

The whole `GET /v1/reconciliation` now takes 3-6 ms through nginx. When the
fix was made the endpoint was timed at about 5 s before and 0.13 s after, on
the development server; that output was not saved, so the figures above, which
re-run the old query against the same data, replace it.

**Invoice pages at any depth.** Paging 1.43M invoices with OFFSET would read
and discard every earlier row on deep pages. Because invoice numbers are
gapless per financial year, the position of an invoice in the list is
computable from the yearly counters, so every page is an index range on
(tenant, year, number). Through nginx, 50 per page, 5 runs each:

| Page | 5 runs |
|---|---|
| 1 | 4-6 ms |
| 14,000 | 4 ms |
| 28,647 (last) | 2-3 ms |

Deep pages cost the same as the first one. (An earlier note gave 47-98 ms;
that was through the development server and was not saved.)
