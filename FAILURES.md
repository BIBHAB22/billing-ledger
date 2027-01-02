# Failures

Three ways this system can still break, how each would be noticed, and what to
do about it. All three are known, not hypothetical; the first was measured,
and has since been fixed (kept here with the numbers before and after).

## 1. One client flooding the system slowed everyone else (fixed 2 Jan 2027)

**What breaks.** The fairness guard limited how many ingestion requests a
tenant may have *open at once* (3 per API process, so 9 in total), not how
much work those requests carry. A tenant sending batches of 500 events as
fast as 64 connections allow still keeps the database busy with 9 large
inserts at a time. Measured (RESULTS.md, "Fairness under flood"): another
tenant's p95 latency rose from 22 ms to 574 ms (p99 1.1 s), although the
flooding tenant received 2,079 rejections (429). Nothing was lost or
double-counted; it is a latency failure. At the brief's 10x load it does not
happen (the system has headroom), so the target passes.

**How to detect it.**
- p95 latency per tenant, not just overall; alert when one tenant's latency
  rises while another tenant's request rate spikes.
- 429 responses per tenant: a sustained stream means one client is at its limit.
- Database CPU and active connections by tenant (`pg_stat_activity` with the
  tenant set as `application_name`).

**Since then (2 Jan 2027): fixed.** A per-tenant budget in events per second
is in place (`app/fairness.py`). Measured with the flood in its own process:
the victim's p95 under the flood is 10 ms with the budget and 83 ms without
it, and the flooding client gets ~6,500 events/s instead of ~61,000. The
574 ms above was mostly the load client itself at 100% CPU (RESULTS.md,
"Event budget added").

**What is left.**
- The bucket is per API process; a shared bucket in PostgreSQL or Redis would
  make it exact when a tenant's traffic is uneven across processes.
- Cap each tenant's share of every API process's connection pool (today the
  cap applies to ingestion only).
- Beyond that, take ingestion off the request path: accept into a per-tenant
  queue and insert in the background with round-robin across tenants.

## 2. Everything depends on one PostgreSQL on one host

**What breaks.** The database, the invoice spool, the ledger anchors and the
provider's records all live on Docker volumes of a single machine.
- Losing that disk loses everything since the last backup, and there are no
  backups in this setup.
- The offline invoice spool protects against the *database process* being
  down, not the *host*: if the host dies while invoices sit in the spool,
  those invoices were acknowledged (202) but are lost.
- The external anchors are only "external" to the database. Someone with root
  on the host can rewrite the ledger *and* the anchor file consistently; and
  transactions newer than the last anchor (at most 10 s old) are not covered.
- A full disk stops all writes; PostgreSQL refuses new WAL and every API call
  that writes fails with 503.

**How to detect it.**
- Disk usage alerts on the database and spool volumes (e.g. at 70% and 85%).
- A non-empty spool older than a few minutes means the database has been
  unreachable that long; alert on the oldest spool file's age.
- Regular restore drills: restore last night's backup into a scratch database
  and run `make verify` against it.
- Run `make verify` on a schedule; a failure on "anchors" or "chain" is a
  tampering or corruption alarm.

**What to do.**
- Managed PostgreSQL (or a streaming replica) with point-in-time recovery, so
  the WAL leaves the host continuously.
- Spool to replicated storage (or to a second region's queue) instead of a
  local volume.
- Write anchors to write-once storage in a different account (e.g. object
  storage with object lock), more often than every 10 s for busy tenants, and
  publish a daily root hash to the tenant.

## 3. The job queue is first-come, first-served for every tenant

**What breaks.** Workers claim the oldest ready job, whoever it belongs to.
A period close is one job per tenant-month and keeps a worker busy for its
whole run (Northwind's 62k-customer month would take many minutes). At month
end, when many tenants close at once, two workers can be occupied by two large
closes while other tenants' payment submissions wait behind them. Also, a
single close cannot use more than one worker, so close time grows linearly
with a tenant's customer count. Correctness is unaffected (every job is
idempotent and resumable); timeliness is not.

**How to detect it.**
- Queue depth and the age of the oldest ready job, per job kind and per tenant.
- Close throughput (customers per second) and time to close, per tenant.
- Payment latency from creation to final state; alert when it grows at month end.

**What to do.**
- Fair claiming: pick the next job round-robin by tenant, and give payment
  submissions priority over closes.
- Split a close into chunks (one job per range of customers) so several
  workers share one large close; the per-customer transactions and digest rows
  already make chunks independent, and the finishing step only needs all
  chunks done.
- Scale workers horizontally; they coordinate only through the queue.

## Other known gaps

- **Clock going backwards.** `recorded_at` is assumed to grow within a tenant
  (it is stamped under the ledger head lock), and rollup sealing assumes the
  clock does not step back past a month boundary. A large backwards step on
  the database host would break both assumptions. Detect: `make verify`
  checks that `recorded_at` never decreases as `seq` grows within a tenant,
  and reports any step back as a `clock` finding. It detects the problem; it
  does not repair it.
- **Provider lookup race.** If a first charge attempt is still in flight at
  the provider when the retry's lookup runs, the retry can send a second call
  with the same key. The provider's idempotency on that key still yields one
  charge; reconciliation reports `matched_retried`.
- **API keys during a database outage.** A key seen in the last 24 hours keeps
  working while the database is down, so a key revoked during an outage is
  only blocked once the database is back.
- **Refunds** are not implemented.
