# Billing ledger that survives failure

A multi-tenant usage-billing platform: usage ingestion, tiered and
retroactive pricing, a double-entry ledger that is append-only, hash-chained
and bitemporal, month-end close that resumes after a crash, gapless invoice
numbers, a deliberately unreliable simulated payment provider with
reconciliation, and a React + TypeScript interface.

Python 3.12 (FastAPI, psycopg 3), PostgreSQL 17, nginx, React 18 + Vite.
Everything runs under Docker Compose: 3 API processes behind nginx, 2 workers,
PostgreSQL and the payment-provider simulator, within 4 CPUs and 8 GB.

| Document | What it covers |
|---|---|
| [DESIGN.md](DESIGN.md) | Architecture, data model, transaction boundaries, how each part fails |
| [DECISIONS.md](DECISIONS.md) | The conflicting requirements, choices made, approaches rejected |
| [RESULTS.md](RESULTS.md) | Measured results with raw output, the bottleneck before and after, recovery |
| [FAILURES.md](FAILURES.md) | Three ways it can still break, how to detect each, what to do |
| [SCALE.md](SCALE.md) | 100x load, two regions, and what not to build yet |

## Requirements

- Docker with Compose v2 (Docker Desktop, Colima or Linux). Give it 4 CPUs and
  8 GB, e.g. `colima start --cpu 4 --memory 8 --disk 60`.
- `make`, `openssl` (to generate secrets) and `python3` (standard library
  only; used by `make chaos`).
- About 15 GB of free disk for `SIZE=large` (10M ledger entries).

## Run it

```bash
make up                          # build and start everything; first run ~3-5 min
make seed SEED=42 SIZE=large     # 10M ledger entries in ~6 min (small / medium / large / <n>)
make key TENANT="Northwind Analytics"   # print an API key for the UI (lists tenants without TENANT)
```

Open **http://localhost:8088** and sign in with that key. The API is at
`http://localhost:8088/api` (docs: `/api/docs`, **Authorize** with the key).

`make up` creates `.env` with random passwords on first run (never committed).
A clean checkout needs nothing else.

## The commands from the brief

| Command | What it does |
|---|---|
| `make up` | Start the whole system from a clean copy |
| `make seed SEED=n SIZE=small\|medium\|large\|<entries>` | Repeatable data: same seed and size give identical data, down to every ledger hash |
| `make load` | Load test against every target; prints PASS/FAIL, raw output in `results/raw/` (`LOAD_ARGS="--duration 60"` for a shorter ingestion run) |
| `make chaos` | Crash API processes, workers, the database, the provider and nginx at random during real work, then check every financial rule (`SEED=7`, `CHAOS_ARGS="--duration 300"`) |
| `make verify` | Ledger balances and hash chain, clock never going backwards, anchors outside the database, gapless invoices, payments posted once, rollups, closes recalculate identically |
| `make test` | Unit, property-based and integration tests (in Docker) |

Other: `make down` (stop, keep data), `make clean` (stop and **delete all
data**), `make logs`, `make ps`.

## Ports

| Port | What | Change with |
|---|---|---|
| 8088 | UI and API (nginx) | `LB_PORT=9000` in `.env` |
| 15432 | PostgreSQL | `DB_HOST_PORT=15433` in `.env` |

8080 and 5432 are avoided on purpose: other development servers often hold them.

## Running the pieces yourself (outside Docker)

Only PostgreSQL stays in Docker; use one terminal per command.

```bash
make dev-venv       # once: Python 3.12 virtualenv in backend/.venv
make dev-db         # PostgreSQL + migrations
make dev-api        # API with auto-reload on :8010
make dev-worker     # a background worker
make dev-provider   # payment provider on :8110 (needed for payments)
make dev-ui         # React dev server with hot reload on :5180
```

Stop the Docker workers first (`docker compose stop worker1 worker2`) if you
want your own worker to take every job. Ports are overridable, e.g.
`make dev-api DEV_API_PORT=9000`.

## Downloads (CSV and Excel)

Ledger, Invoices, Customers and Payments each have an **Export** button with two formats:

- **CSV**: any size, streamed as it is read (the whole 2.7M-transaction ledger is about 800 MB and starts
  downloading at once). It starts with a UTF-8 byte-order mark so Excel shows ₹ and names correctly.
- **Excel (.xlsx)**: numbers stay numbers. Excel sheets stop at 1,048,576 rows; a bigger export says where
  it stopped and points to CSV.

The ledger export uses the filters and the "as known at" time shown on screen. The customers export holds
decrypted names and emails, so treat the file as personal data.

How: the page asks `POST /v1/exports` for a link signed with HMAC that is valid for two minutes and names
the tenant, the data set and the filters; the browser then downloads `GET /v1/exports/download?token=…`
natively. Any API process can check the link, and the rows are read inside the tenant's own transaction,
so row-level security applies as everywhere else.

## Assistant

The **Ask** button (or Ctrl+/) opens a chat that answers questions about the signed-in organisation's data,
with **no AI model and no outside service**: nothing leaves the system and no key is needed. It reads the
question for what it names (an invoice number like 2026-000123, a customer like cust-000042, a date, an
account, a period like "last 3 months"), picks the kind of question by its keywords, runs the matching
queries inside the tenant's own transaction, and fills an answer template. Answers are exact and
repeatable, and each one ends with follow-up questions to click.

It understands: an overview; who owes the most; billed and collected for the last N months or a named
month; an account balance on a date; an invoice; a customer; the latest invoices; how many customers and
invoices; which months are closed; reconciliation; a ledger transaction by seq. Anything else gets that
list. The code is in `backend/app/services/assistant.py`; adding a kind of question means a keyword set in
`KINDS` and one answer function.

## Demos

```bash
python3 scripts/close_crash_demo.py <api key> [YYYY-MM-01]   # crash the worker mid-close, watch it recover
python3 scripts/db_outage_demo.py <api key>                  # stop the database, issue invoices, watch them get numbers
```

## Layout

```
backend/app/            API (main.py), worker, job handlers, config, pools
backend/app/domain/     pure logic: money and rounding, pricing tiers, ledger hashing
backend/app/services/   ledger, invoicing, close, payments, reconcile, rollups, anchors, spool, ...
backend/migrations/     SQL schema, grants, row-level security
backend/scripts/        migrate, seed, load, verify, chaos checks, apikey
backend/provider/       the simulated payment provider
backend/tests/          pytest: unit, property-based (Hypothesis), integration
frontend/src/           React + TypeScript UI
scripts/                host-side tools: chaos driver, demos
results/                raw output of the measured runs quoted in RESULTS.md
```

## Data and money

- Amounts are exact decimals (no floats), in each tenant's currency; the demo
  data bills in Indian rupees (INR). Rounding: see DECISIONS.md.
- Each tenant (client company) has its own API keys; keys are stored only as
  SHA-256 hashes. Row-level security in PostgreSQL keeps tenants apart even if
  a query forgets its filter.
