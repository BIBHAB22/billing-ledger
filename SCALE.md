# Scale

What changes at 100 times the load, what changes across two regions, and what
would deliberately not be built yet. The starting point is what was measured
on 4 CPUs / 8 GB (RESULTS.md): 2,000 events/s at p95 20 ms, past-date balances
at p95 55 ms over 10M entries, 200 simultaneous invoices without gaps.

## What 100x means

| | Today (measured) | 100x |
|---|---|---|
| Usage events | 2,000/s | 200,000/s (~17 billion a day) |
| Ledger entries | 10M | 1 billion, growing by hundreds of millions a month |
| Tenants | 5 seeded | hundreds, a few of them very large |
| Month-end close | 62k customers for the largest tenant | millions of customers for the largest |

## What changes at 100x

**1. Ingestion leaves the request path.** 200k events/s will not go through
`INSERT … ON CONFLICT` from API processes into one table. The API validates
and appends each batch to a durable log partitioned by tenant (Kafka or
Redpanda), acknowledging once it is written there; consumers de-duplicate on
the same `(tenant, event_id, revision)` key and load in large batches (COPY)
into `usage_events` partitioned by tenant hash and month. Per-tenant
partitions in the log also give fairness for free: a flooding tenant fills
its own partition, not everyone's queue (FAILURES.md #1).

**2. Shard by tenant.** Every invariant in this design is per tenant: the
hash chain, the gapless transaction seq, invoice counters, closes, balances.
Nothing needs a transaction across tenants. So tenants can be spread over
several PostgreSQL clusters with a tenant-to-shard map (application routing
or Citus with the tenant as distribution key). Inside a shard,
`ledger_entries` and `usage_events` are partitioned by month, so old months
are cheap to archive and vacuum.

**3. The per-tenant serial points get batched.** Two rows serialise writes
within a tenant: the ledger head (hash chain) and the invoice counter. They
are fine for most tenants, but one very large tenant closing millions of
customers would queue on them. Both can take many items per lock:
- a close chunk issues, say, 500 invoices in one transaction: it takes the
  counter once for 500 consecutive numbers and the head once for 500 chained
  postings. Still gapless and still one chain, because the whole batch commits
  or rolls back together;
- if that is not enough, a per-customer sub-chain with a per-tenant Merkle
  root sealed every few seconds keeps tamper-evidence without one global lock.

**4. Closes run in parallel chunks.** A close becomes one job per customer
range (the per-customer transactions and digest rows already make ranges
independent); workers scale horizontally and claim fairly by tenant
(FAILURES.md #3). The finishing step combines the stored digests.

**5. Reads move to replicas.** The explorer, dashboard, reconciliation and
reports read from replicas; balances already cost one month of entries plus
rollups, so they stay flat as history grows. Rollups are sealed daily instead
of monthly to keep the unsealed tail small.

**6. The rest scales sideways.** API processes are stateless (the key cache
is the only local state); add more behind the load balancer. Payment
submission and webhook intake go through the same log as usage, so a provider
outage or a notification storm becomes queue depth, not errors.

## What changes across two regions

**Each tenant has a home region, and only its home region writes its books.**
Gapless invoice numbers and a single hash chain need one writer; two regions
writing the same tenant's ledger would need distributed consensus on every
posting. Home regions also answer data-residency rules, for example keeping
payment data for Indian tenants in an Indian region, as the RBI's
payment-data localisation direction requires of payment systems.

**The other region is for reads and failover, not for writes.**
- Usage can be *accepted* in either region: events are idempotent by their
  key, so the nearer region takes them into the log and forwards them to the
  home region. Invoices requested in the wrong region are forwarded too.
- The ledger replicates to the other region for reads and disaster recovery.

**The real trade-off is failover.** With asynchronous replication, a regional
failover can lose the last seconds of committed work. For most data that is
recoverable (usage is in the log and replays), but the ledger tail and
invoice counters are not: the new primary could hand out invoice numbers that
were already issued. So the ledger, counters and payment state commit
synchronously to a standby in the other region: every ledger write pays one
cross-region round trip (tens of milliseconds), in exchange for no gaps, no
reused numbers and no lost postings after failover. Usage ingestion stays
asynchronous and replays from the log. The external anchors, written to
object storage replicated across both regions, show after any failover
whether the ledger tail survived intact.

**Operationally:** provider webhooks are delivered to both regions and routed
to the tenant's home region; each region keeps its own invoice spool for
database outages; `make verify` runs per region against its replica.

## What not to build yet

- **Active-active writes for the same tenant in two regions.** It breaks
  gapless numbering or needs consensus on every posting. Home regions plus a
  synchronous standby give the same durability without it.
- **Kafka before it is needed.** A single PostgreSQL ingested 2,000 events/s
  with plenty of headroom (p95 20 ms). The log is the right answer at 100x,
  not at 2x; before that, partitioning and batching on PostgreSQL go a long way.
- **Sharding before a single cluster is actually full.** Partition by month
  first; shard when the measurements say so. Design for it (everything is per
  tenant already), do not operate it early.
- **Splitting into microservices.** Invoicing, the ledger and closes share
  transactions today (invoice and its posting commit together). Splitting them
  would trade a transaction for a saga and gain nothing at this size.
- **A blockchain or custom consensus for tamper-evidence.** A hash chain plus
  anchors in write-once storage owned by a different account is enough.
- **Currency conversion.** Each tenant bills in one currency; multi-currency
  reporting can come later without touching the ledger's core.
- **User accounts, roles and SSO** are the first thing a real product would
  add (today a tenant signs in with an API key); they are left out because the
  brief does not ask for them, not because they are hard.
