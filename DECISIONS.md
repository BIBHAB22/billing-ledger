# Decisions

Draft — extended as the system is built.

## Conflicting requirements

### 1. Gapless invoice numbers vs. issuing invoices while the main database is down
A gapless sequence needs one authority that knows the last number used. If the
database that holds it is unreachable, any number handed out elsewhere can
collide with or skip a number assigned by the database.
**Protect:** gapless numbering (it is a legal requirement in many jurisdictions).
**Give up:** the number is not always immediate. While the database is down,
`POST /v1/invoices` writes the request to a spool volume (fsynced, atomic
rename) and answers `202 Accepted` within milliseconds with a provisional
reference. Workers drain the spool in the order requests were accepted, as
soon as the database is back, through the normal issue path, so numbering
stays gapless. `GET /v1/spool/{ref}` says what each became. Measured: five
invoices spooled in 0-10 ms with the database stopped, all numbered 3 s after
it came back, in order (`results/db-outage.txt`).
Exactly once: the drain uses the same request key as the online path, so a
client retry, a duplicate spool file or a crash between commit and deleting
the file all end in one invoice. Also given up: the customer is only checked
at drain time (an unknown customer is rejected then); the financial year and
issued time are those of the drain; an API key is only accepted during an
outage if one of the API processes saw it in the last 24 hours (shared disk
cache of key hashes), and revoking a key during an outage takes effect once
the database is back.

### 2. Ledger history can never change vs. personal data must be completely erased
**Protect:** both, by keeping personal data out of the ledger. Ledger rows and
invoices reference only a random customer UUID. Name, email and address are
encrypted with a per-customer AES-GCM key; erasure deletes that key and the
ciphertext ("crypto-shredding").
**Give up:** a tenant's free-text that contains personal data (an invoice line
description such as "Consulting for Jane Doe") cannot be erased from history.
Backups keep the key until they expire. In production the keys would be
wrapped by a KMS master key.

### 3. The payment provider is called exactly once
Over a network that can time out after the provider took the money, "exactly
once" delivery cannot be guaranteed: after a timeout the caller cannot know
whether the call happened. **Protect:** exactly-once *effect*. Each payment has
one idempotency key (its id), stored before the first call; the payment is
marked `submitted` in a committed transaction before calling; any later attempt
first looks the key up at the provider and only calls charge again if the
provider has no charge for it. The outcome is applied once whether it arrives by
response, lookup or notification; final states never change; the ledger posting
is keyed `payment:<id>`.
**Give up:** a second call is still possible when a lookup and a delayed first
request cross on the network. The provider's idempotency makes it harmless, and
reconciliation reports any key called more than once (`matched_retried`).
Measured: 600 payments with injected timeouts, errors, duplicate and reordered
notifications and a worker crash; 0 keys reached the charge step twice.

### 4. Clients never see each other's data, even if a developer forgets a filter
Met in the database, not the application: row-level security on every tenant
table, `FORCE ROW LEVEL SECURITY`, and the API connects as `billing_app`, which
is neither the table owner nor allowed to bypass RLS. The tenant is set per
transaction with `set_config(..., true)` so it cannot leak across pooled
connections. **Give up:** cross-tenant work (job dispatch, `make verify`) uses a
separate `billing_system` role that does bypass RLS; that code path is small
and read-only except for the job table.

## Other decisions
- **Rounding:** line amounts exact; total rounded once, half-to-even; lines
  allocated by largest remainder so they always sum to the total
  (`app/domain/money.py`, property-tested).
- **Tiers** are graduated and cumulative per customer, meter and period, consumed
  in `(occurred_at, event_id)` order, so arrival order and batch boundaries never
  change a price. A mid-period price change keeps the tier position.
- **Time zone:** all periods and effective dates are UTC.
- **Financial year:** per tenant, default starting April; labelled by the
  calendar year in which it starts.
- **Late window:** events older than 72 h at receipt are rejected per event, not
  per batch.
- **Corrections** reuse the `event_id` with a higher `revision`; resending the
  same revision with different content is rejected as a conflict.
- **Period close cutoff:** a close freezes `cutoff_at` when it starts and sees
  only usage received and prices recorded up to then. That is what makes a
  recalculation identical, and it is how a month can close while its usage
  still arrives: anything after the cutoff is billed by the next close.
- **Late usage, corrections and back-dated prices are all one mechanism:** at
  each close, every earlier month that changed since the previous cutoff is
  re-rated with current knowledge and compared with what was billed for it;
  the difference becomes adjustment lines on this month's invoice, each linked
  to its original month (`service_month`) and to the events involved, with
  negative quantities for superseded revisions. Issued invoices never change.
- **Months close in order** per tenant, so earlier billing is final when a
  later month is restated against it.
- **A close invoices one customer per transaction**, together with its progress
  counter. A crash loses at most the customer in flight; replaying is safe
  because the invoice request key is `close:<run>:<customer>`.
- **Job leases are 15 s** and renewed after each customer, so a crashed worker's
  close resumes on another worker within about 15 s.
- **Balances of tenant-wide accounts come from sealed monthly rollups.**
  REVENUE and CASH collect every invoice and receipt a tenant ever had; at
  10M entries one past-date balance summed ~0.9M rows. Rollups sum entries per
  (account, month recorded, month effective), so a balance reads a few dozen
  rollup rows plus at most about one month of entries, for any date and any
  "as known at" time. A recorded month is sealed only after a barrier on the
  tenant's ledger head lock, so no entry can still arrive in it. Rollups are
  append-only and `make verify` recomputes them from the entries. Per-customer
  accounts hold a few hundred entries and are summed directly. Measured
  effect in RESULTS.md.
- **Seed data is written with COPY as the database owner**, through the same
  canonical form and hash chain as the application, and checked by
  `make verify` like any other data. Going through the API would take hours
  for 10M entries; COPY takes about four minutes.
- **Ledger heads are anchored outside the database every 10 s** (a chained
  JSON-lines file on its own volume; `make verify` checks it). Without this,
  removing the newest transactions and rewinding the head, or rewriting a
  tail with valid hashes, is invisible from inside the database. Entries
  newer than the last anchor are not covered; the file is on the same host.
- **The interface signs in with the tenant's API key; there are no user
  accounts.** The brief asks that clients never see each other's data and
  never mentions users, logins or roles, so isolation is per tenant (the key
  decides the tenant, row-level security enforces it). Given up: individual
  identity (the notes editor asks for a name), roles, and revocation per
  person; the key sits in the browser's localStorage. A real product would add
  sign-in for people (SSO or email), roles and HttpOnly session cookies, and
  keep API keys for machine clients (SCALE.md).
- **Ledger explorer: pages by default, continuous scrolling kept.** The brief
  asks for smooth scrolling over a million entries; people also want page
  numbers. Because transaction numbers are gapless, both are cheap: row i is
  transaction i, so a page or a scroll position is one range read. Filtered
  views page forward from cursors and show "more after" instead of a total,
  because counting every match would scan the whole ledger.
- **Invoices are paged by invoice number.** Numbers are gapless per financial
  year, so a page position maps straight to (year, number): any of 28,000+
  pages is one index range, not an OFFSET scan.
- **Currency: Indian rupees (INR) by default.** The brief names no currency.
  Each tenant has its own currency, fixed once it has issued invoices (they
  are append-only and record their currency); new tenants default to INR and
  the seed data bills in INR. The UI shows INR amounts with Indian grouping
  (₹1,45,03,40,711.18). Amounts are exact decimals in the tenant's currency;
  there is no conversion between currencies.
- **Financial year starts in April by default** (India's), configurable per
  tenant; the seed gives some tenants January and July to exercise the logic.
- **`make chaos` crashes processes, it does not stop them.** The SIGKILL is
  sent from the Docker host's process namespace, so Docker records a crash and
  its restart policy restarts the process, as it would in production. The
  script only waits; recovery has to come from the system itself.
- **Database errors in a job retry after 1 s**, not with the growing delay
  used for real failures: a lost connection says nothing about the job.
- **A resumed close starts at the next customer.** Each customer's digest is
  stored with its invoice, so the run's result hash does not require
  re-planning customers already done.
- **Downloads go through a short-lived signed link**, not a file built in the
  page. A browser can only save a response it fetched itself if the whole file
  sits in memory first, which fails at hundreds of megabytes. The link carries
  the tenant, the data set and the filters, signed with HMAC and valid for two
  minutes, so the key never appears in a URL, any API process can serve it,
  and a leaked link is useless soon after.
- **CSV streams; Excel is capped.** CSV is written row by row from a
  server-side cursor, so memory stays flat at any size. Excel files are built
  with openpyxl's write-only mode in a temporary file and stop at Excel's own
  row limit, saying so in the last row.
- **The assistant uses retrieval and answer templates, not an AI model.** A
  language model would need an API key and would send tenants' figures and
  names to an outside service; it can also state a wrong number fluently,
  which a billing system cannot afford. Here each answer is a query over the
  tenant's own data plus a template, so it is exact, repeatable, free and
  testable word for word. The price is a fixed set of question kinds, matched
  by what the question names and by keywords; anything else gets the list.
- **The assistant only reads**, inside the tenant's transaction with row-level
  security like the pages. "Who owes the most" sums every customer's
  receivable in the ledger (4.5 s over 5.4M entries), because the ledger is
  the record; a maintained per-customer balance would make it instant.

## Approaches considered and rejected
- **A Postgres `SEQUENCE` for invoice numbers.** Fast, but sequences are not
  transactional: a rolled-back insert burns a number and leaves a gap.
  Rejected for a counter row updated in the invoice's own transaction.
- **Re-opening a closed month to add late usage.** Simple, but it changes an
  issued invoice and every report built on it. Rejected for adjustments in the
  next open period.
- **Closing a month as one big transaction.** Atomic, but a crash after
  hours of work loses it all, and it holds locks for the whole close. Rejected
  for per-customer transactions with idempotent replay.
- **Calling the provider inside the database transaction that records the
  payment.** Looks atomic, but a crash after the charge and before commit
  loses our record of money the provider took, and the transaction holds locks
  for the whole network call. Rejected for: commit `submitted`, call, then
  apply the answer in a second transaction, with lookup-before-retry.
- **Treating notifications as the only source of truth.** They can be late,
  duplicated or out of order. Rejected for: apply whichever final answer comes
  first (response, lookup or notification), idempotently.
- **One global hash chain for the whole ledger.** Simplest to verify, but every
  posting from every tenant would serialise on one row lock. Rejected for one
  chain per tenant, which also lets one tenant's ledger be verified alone.
- **A covering index alone for past-date balances.** Tried first: adding
  `tenant_id` to the index turned the plan into an index-only scan with 0 heap
  fetches and 4x fewer pages read, but latency did not move (257 ms for one
  REVENUE balance): the time goes into summing ~0.9M rows, not into reading
  them. Kept for per-customer balances, where it helps; not enough on its own.
- **A running balance per account, updated on every posting.** Constant-time
  reads, but every invoice of a tenant would update the same REVENUE row
  (another serialisation point next to the hash chain head), and it only
  answers "now", not "on a past date as known at a past time". Rejected for
  sealed rollups, which never change once written.
- **`docker kill` / `docker compose kill` for chaos.** Docker treats both as a
  deliberate stop and does not restart the container, so the chaos script
  would have to restart it, which is exactly the manual repair the recovery
  target rules out. `colima ssh kill -9` works but only with Colima.
