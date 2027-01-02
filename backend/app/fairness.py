"""Per-tenant event budget for ingestion: a token bucket counted in events.

The older guard (a semaphore per tenant in main.py) limits how many requests a
tenant has open at once, not how much work they carry: nine batches of 500
events still kept the database busy for everyone (RESULTS.md, "Fairness under
flood"). This bucket charges a batch its number of events, so a tenant that
sends faster than its budget gets 429 instead of database time.

Each API process keeps its own buckets in memory. nginx spreads requests over
the API processes (least_conn), so each process gets about 1/N of a tenant's
traffic and refills at rate/N. No shared store is needed, at the cost of some
unevenness: a tenant whose requests all land on one process gets 1/N of its
budget there. Rejected alternative: a shared bucket in PostgreSQL would add a
write on every ingestion request to the very database we are protecting.
"""
import math
import os
import time
from dataclasses import dataclass, field

# Events per second one tenant may ingest across the whole system. 6,000/s is 3x
# the brief's system-wide ingestion target (2,000/s), so normal traffic and the
# 10x noisy client never hit it; a flood does.
EVENTS_PER_SECOND = float(os.environ.get("TENANT_EVENTS_PER_SECOND", "6000"))
API_PROCESSES = int(os.environ.get("API_PROCESSES", "3"))
# A bucket must hold at least the largest allowed batch (BatchIn max_length),
# or such a batch could never pass.
MAX_BATCH = 5000


@dataclass
class Bucket:
    rate: float            # tokens (events) added per second
    capacity: float        # most tokens it can hold: the burst a tenant may send
    tokens: float = field(default=-1.0)
    updated: float = field(default=0.0)
    need: float = 0.0      # size of the last batch turned away (0 after one is accepted)

    def refill(self, now: float) -> None:
        if self.tokens < 0:                       # first use: start full
            self.tokens, self.updated = self.capacity, now
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def take(self, cost: int, now: float) -> float:
        """Take `cost` tokens. Returns 0 if allowed, else seconds until it would be."""
        self.refill(now)
        if cost <= self.tokens:
            self.tokens -= cost
            self.need = 0.0
            return 0.0
        self.need = cost
        return (cost - self.tokens) / self.rate


class EventBudget:
    def __init__(self, events_per_second: float = EVENTS_PER_SECOND, processes: int = API_PROCESSES,
                 clock=time.monotonic):
        self.rate = events_per_second / processes
        self.capacity = max(self.rate, MAX_BATCH)
        self.clock = clock
        self.buckets: dict[object, Bucket] = {}

    def check(self, tenant_id, events: int) -> int:
        """0 if the batch may go ahead, else whole seconds the client should wait (Retry-After).
        Runs without awaiting anything, so it is atomic within one event loop."""
        b = self.buckets.get(tenant_id)
        if b is None:
            b = self.buckets[tenant_id] = Bucket(self.rate, self.capacity)
        wait = b.take(events, self.clock())
        return 0 if wait == 0 else max(1, math.ceil(wait))

    def empty(self, tenant_id) -> int:
        """Seconds to wait if this tenant cannot afford even the batch it was last
        refused (a flooding client keeps sending the same size), else 0. Lets a
        middleware turn a flood away before its body is read: parsing 500-event
        batches only to reject them costs API CPU too."""
        b = self.buckets.get(tenant_id)
        if b is None:
            return 0
        b.refill(self.clock())
        floor = max(b.need, 1.0)
        return 0 if b.tokens >= floor else max(1, math.ceil((floor - b.tokens) / b.rate))
