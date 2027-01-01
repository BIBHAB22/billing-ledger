# Results

Everything here was measured with `make seed SIZE=large` then `make load`. The
raw output of every run quoted here is in [`results/`](results/).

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
| Fairness under flood (our own, harder test) | | victim p95 22 ms -> **574 ms** while one client sends as fast as 64 connections allow | **FAIL** |
| Recovery | work resumes after any single process is killed | not driven by `make load`; `make chaos` is next | not yet measured |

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
the database's 1.5 CPUs. The fix would be to budget by events (a per-tenant token
bucket sized in events/s, shared through the database or split across API
processes) and to cap a tenant's share of each process's DB pool. Not done
yet; recorded in FAILURES.md when that is written.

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
