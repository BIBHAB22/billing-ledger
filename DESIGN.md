# Design

How the system is built, where its transactions begin and end, and what each
part does when it fails. Why these choices were made, and what was rejected,
is in [DECISIONS.md](DECISIONS.md); measurements are in [RESULTS.md](RESULTS.md).

## 1. Topology

```
 browser / client systems
          │ :8088
          ▼
   ┌─────────────┐   serves the built React UI; /api/* least-connections over 3 APIs;
   │ nginx (lb)  │   retries another API on connect errors, never re-sends a POST
   └──────┬──────┘
   ┌──────┼──────────────┐
   ▼      ▼              ▼
 api1   api2   api3      FastAPI (uvicorn). Stateless; tenant from the API key;
   │      │      │       every query inside tenant_tx (RLS). Spool dir on a volume.
   └──────┼──────┘
          ▼
   ┌─────────────┐◄──── worker1, worker2: job queue (closes, payment submission,
   │ PostgreSQL  │       rollup sealing) + housekeeping (anchors every 10 s,
   │     17      │       draining the invoice spool)
   └─────────────┘
          ▲ webhooks (signed) via nginx            charges / lookups
   ┌──────┴──────┐ ◄──────────────────────────────── workers
   │  provider   │   simulated payment provider: idempotent charges, seeded faults
   └─────────────┘   (timeouts after charging, errors, declines, duplicate and
                      reordered notifications)
```

One backend image runs the APIs, the workers, the provider and the one-off
`migrate` container (migrations, seed, verify, load, key); only the command
differs. CPU and memory limits add up to the 4 CPU / 8 GB budget (db 1.5 CPU /
3 GB, each API 0.5, each worker 0.35, provider 0.15, nginx 0.15). Every
long-running container has `restart: unless-stopped`, which is the recovery
mechanism `make chaos` relies on.

Volumes: `pgdata` (database), `spool` (invoices accepted while the database is
down, and the API-key cache shared by API processes), `anchors` (ledger heads
kept outside the database), `providerdata` (the simulator's own records).

## 2. Code layout

| Path | Role |
|---|---|
| `app/main.py` | HTTP API: auth, request validation, routes. Thin: calls services. |
| `app/db.py` | Connection pools; `tenant_tx` (sets `app.tenant_id` for RLS), `system_tx` |
| `app/worker.py`, `app/jobs.py` | Job loop (claim, lease, backoff) and handlers |
| `app/domain/` | Pure functions: exact money and rounding, tier rating, ledger canonical form and hashing |
| `app/services/ledger.py` | `post` (the only way to write the ledger) and `balance` |
| `app/services/invoicing.py` | Issuing an invoice: number, lines, usage links, ledger posting |
| `app/services/close.py` | Period close: start, plan one customer, run, recalculate |
| `app/services/payments.py`, `reconcile.py`, `provider_client.py` | Payments and reconciliation |
| `app/services/rollups.py`, `anchors.py`, `spool.py` | Balance rollups, external anchors, offline invoices |
| `app/services/verify.py` | The independent checks behind `make verify` |
| `app/services/explorer.py` | Read side for the UI (ledger paging, time view, invoice pages, dashboard) |

## 3. Data model

Every tenant-owned table carries `tenant_id` and is protected by row-level
security (section 5). Tables that record financial history are append-only:
a trigger rejects `UPDATE` and `DELETE` even for the table owner.

| Area | Tables | Notes |
|---|---|---|
| Tenancy | `tenants`, `api_keys` | Keys stored as SHA-256 hashes only |
| Customers | `customers`, `customer_keys`, `customer_notes` | Personal data encrypted (AES-GCM) with a per-customer key; erasure deletes key and ciphertext. Notes carry a `version` for conflict-safe edits. |
| Usage | `usage_events` | Primary key `(tenant, event_id, revision)` is the idempotency key; a higher revision is a correction. `received_at` is when we got it. |
| Pricing | `price_versions` | Bitemporal: `effective_from` (valid time), `recorded_at` (when we learned it). Append-only. |
| Ledger | `accounts`, `ledger_heads`, `ledger_transactions`, `ledger_entries` | Double entry. Each transaction has a gapless per-tenant `seq`, `prev_hash` and `hash`; entries repeat `effective_date` and `recorded_at` for index-only balance queries. Append-only; a deferred constraint trigger rejects any transaction whose entries do not sum to zero or has fewer than two. |
| Balance rollups | `ledger_rollups`, `ledger_rollup_months` | Sealed monthly sums for tenant-wide accounts (section 6). Append-only. |
| Closing | `periods`, `close_runs`, `close_run_items` | One close per (tenant, month), unique. `close_run_items` stores each customer's digest with its invoice. |
| Invoices | `invoice_counters`, `invoices`, `invoice_lines`, `invoice_line_usage`, `invoice_spool_results` | Numbers unique per (tenant, financial year); `request_key` unique per tenant (idempotency). `invoice_line_usage` links each line to the usage events it billed (drill-down). Append-only. |
| Payments | `payments`, `provider_notifications` | `payments.idempotency_key` is sent to the provider (one key, one charge). Notifications deduplicated by the provider's event id. |
| Jobs | `jobs` | The work queue. Not tenant-scoped; only the system role reads it. |

Balance in the ledger is debit-positive: an invoice posts AR +total / REVENUE
-total; a payment or bank receipt posts CASH +amount / AR -amount.

## 4. Transaction boundaries

| Operation | Boundary | Why it is safe |
|---|---|---|
| **Ledger posting** (`ledger.post`) | Inside the caller's transaction | Locks the tenant's `ledger_heads` row, reads the last hash, assigns `seq+1`, stamps `recorded_at = clock_timestamp()` after the lock (so it only grows), inserts transaction and entries, moves the head. An idempotency key already posted returns the existing transaction. |
| **Ingest a batch** | One transaction per request | `INSERT … ON CONFLICT DO NOTHING` on the event key; duplicates and conflicting re-sends are classified from the stored hash. Events older than 72 h are `too_late`. |
| **Issue an invoice** | One transaction: counter, invoice, lines, usage links, ledger posting | The counter row is incremented with an UPSERT in the same transaction, so a rollback returns the number: no gaps. Lock order everywhere is `invoice_counters` then `ledger_heads`, so the two never deadlock. A duplicate `request_key` is detected in a savepoint and the caller retries as a lookup. |
| **Start a close** | One transaction | Freezes the cutoff (transaction start), marks the period closing, creates the run and its job. Idempotent: a second start returns the same run. |
| **Close one customer** | One transaction per customer | Plan from frozen inputs, issue the invoice (key `close:<run>:<customer>`), store the digest, advance progress. A crash loses at most the customer in flight; a resume starts at `customers_done + 1`. |
| **Finish a close** | One transaction | Result hash from the stored digests; run done; period closed. `recalculate` re-derives everything and must match. |
| **Create a payment** | One transaction | Payment row and its `payment.submit` job. An advisory lock per invoice stops two payments both taking the outstanding amount. |
| **Submit a payment** | Transaction 1, provider call outside any transaction, transaction 2 | Mark `submitted` and commit *before* calling; if the outcome is unknown (timeout), retry with lookup-by-key before any new charge; apply the result (status + ledger posting, key `payment:<id>`) in its own transaction. Final states never change. |
| **Provider webhook** | One transaction | HMAC checked first; stored by provider event id (duplicates ignored); only final events apply, through the same idempotent `apply`. |
| **Seal rollups** | Barrier transaction, then an aggregation transaction | Taking and releasing the head lock after a month ended guarantees every poster that stamped a time in that month has committed; the sums are then computed in a fresh snapshot. |
| **Anchors** | Read heads (one transaction), then append + fsync the file | The file is chained; a partial line from a crash is ignored and cut off by the next writer. |
| **Spool an invoice** (database down) | File write + fsync + atomic rename | Drain: one transaction per file (issue + result row), then delete the file. A crash in between replays harmlessly: the request key finds the invoice, the result row exists. |
| **Save a note** | One `UPDATE … WHERE version = $expected` | 0 rows means someone else saved: 409 with the current text. |

## 5. Tenant isolation and security

- The API connects as `billing_app`, which does not own the tables, cannot
  bypass RLS, can only `SELECT`/`INSERT` history tables, and `UPDATE` only
  bookkeeping rows (heads, counters, payments state, periods, notes).
- `tenant_tx` sets `app.tenant_id` with transaction scope (`set_config(…, true)`),
  so it can never leak to the next user of a pooled connection. Every policy is
  `tenant_id = app_tenant()`; with no tenant set, queries see nothing.
- `billing_system` (bypasses RLS, read-only except the job queue) claims jobs,
  resolves API keys and runs `make verify`. The owner role is used only by
  migrations and admin scripts.
- Secrets live only in `.env`, generated with random values by `make env`.
  Webhooks are HMAC-signed. Personal data is encrypted per customer.
- UI sign-in is by tenant API key (DECISIONS.md explains why there are no
  user accounts).

## 6. Time, money and balances

- **Two clocks.** `effective_date` is when something counts in the books;
  `recorded_at` is when the system learned it. "Balance on date D as known at
  time T" sums entries with `effective_date <= D` and `recorded_at <= T`.
  Because `recorded_at` only grows with `seq`, "known at T" is also a seq
  range, which the UI's time view uses.
- **Money.** Decimals with an exact context (inexact operations raise); one
  rounding per invoice (half-even on the total), lines allocated by largest
  remainder so they always add up. Tiers are graduated on cumulative usage per
  customer, meter and month.
- **Fast balances.** Tenant-wide accounts hold millions of entries, so their
  balance is sealed monthly rollups plus at most about one month of entries;
  per-customer accounts are summed directly through a covering index. The
  arithmetic and its proof obligations are in `services/ledger.py`; the
  measured effect (1,374 ms to 55 ms p95) in RESULTS.md.
- **Financial years** start in April by default (configurable per tenant);
  invoice numbers restart at 1 each year.

## 7. How each part behaves when it fails

| Failure | What happens | What the client sees |
|---|---|---|
| An API process crashes | nginx routes new requests to the others; Docker restarts it | A request in flight gets a 502 and is retried by the client with the same idempotency key: no duplicate |
| A worker crashes mid-close | Its job lease (15 s) expires; another worker resumes at the next customer | Close progress pauses ~15 s, then continues; result identical |
| A worker crashes mid-payment | `submitted` was committed before the call, so the retry looks the charge up by key first | No double charge (0 in every chaos run) |
| The database is unavailable | APIs answer 503 for most calls; **invoices are spooled** and answered 202; known API keys still authenticate (shared cache); workers retry after 1 s | Invoices are numbered in acceptance order once the database is back |
| The database crashes mid-transaction | PostgreSQL recovers from its WAL; uncommitted work is rolled back, committed work is kept | Clients retry; every operation is idempotent |
| The provider times out after charging | Payment becomes `unknown`; retried by lookup-by-key; a later notification also resolves it | Payment settles once; reconciliation shows `matched_retried` |
| Duplicate or out-of-order notifications | Deduplicated by event id; only final states apply; final states never change | No effect |
| The provider is unreachable | Submissions retry with backoff (capped at 30 s); reconciliation answers 503 with our own side | "Provider can't be reached" on the Payments page |
| nginx crashes | Everything is unreachable for about a second until Docker restarts it | Clients retry |
| A process is killed during a close at any point | Resume is idempotent: invoice keys and digest rows prevent duplicates | `make verify`: closes recalculate identically |
| Someone edits ledger rows directly | The hash chain, the stored head and the external anchors disagree | `make verify` fails and names the transaction |
| Someone removes the newest transactions and rewinds the head | The chain looks consistent, but anchored (seq, hash) pairs are missing | `make verify` fails ("anchored transaction seq N no longer exists") |

Limits of all this are in [FAILURES.md](FAILURES.md).

## 8. The interface

React 18 + TypeScript, built by Vite, served by nginx. No UI library.

- **Ledger explorer.** A hand-written virtual scroller renders only visible
  rows, so millions of rows scroll smoothly; because transaction numbers are
  gapless, row i is transaction i and any position is one request. A Pages
  mode pages by seq (exact totals) or, when filtered, forward from remembered
  cursors. Full keyboard control.
- **Invoices.** Paged by invoice number (gapless per year), so any page of
  1.4M invoices is one index range.
- **Drill-down.** Invoice → lines → price version and tier → usage events.
- **Time view.** "As known at" caps the ledger at the last transaction recorded
  by then and compares balances then vs now.
- **Live close progress.** Server-sent events carrying the full state, read
  through `fetch` so the API key travels in a header; survives reloads (run id
  in the URL, last state in localStorage) and lost connections (backoff,
  reconnect when back online).
- **Conflicting edits.** Drafts kept in localStorage; saves carry the version
  they started from; on conflict the user sees theirs, mine and a merge.
- No page scrolls; long content scrolls inside its own panel.

## 9. Verification

`make verify` reads everything through the system role in one repeatable-read
snapshot and checks: every tenant's hash chain and gapless seq, every
transaction balanced, the stored heads, the external anchors, invoice numbers
gapless per year and matching their counters, invoice lines adding up to
totals, every invoice posted to AR exactly once, every succeeded payment
posted exactly once, rollups equal to a fresh aggregation, and every finished
close recalculating to the same result hash. `make test` has 69 tests,
including property-based tests for pricing and rounding.
