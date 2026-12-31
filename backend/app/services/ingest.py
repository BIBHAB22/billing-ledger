"""Usage ingestion. One INSERT per batch; the primary key does deduplication.

Per-event outcomes:
  accepted        new (event_id, revision)
  duplicate       same (event_id, revision) seen before with identical content
  conflict        same (event_id, revision) seen before with different content:
                  a correction must use a higher revision
  too_late        occurred more than LATE_WINDOW_HOURS before receipt
  in_future       occurred more than 5 minutes after receipt
  unknown_customer
"""
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from psycopg import AsyncConnection

from ..config import settings


@dataclass(frozen=True)
class EventIn:
    event_id: str
    revision: int
    customer_id: UUID
    meter: str
    quantity: Decimal
    occurred_at: datetime

    def content_hash(self) -> bytes:
        canon = "|".join([self.event_id, str(self.revision), str(self.customer_id), self.meter,
                          str(self.quantity.normalize()), self.occurred_at.astimezone(timezone.utc).isoformat()])
        return hashlib.sha256(canon.encode()).digest()


async def ingest(conn: AsyncConnection, tenant_id: UUID, events: list[EventIn]) -> dict:
    now = (await (await conn.execute("SELECT now() AS t")).fetchone())["t"]
    earliest = now - timedelta(hours=settings.late_window_hours)
    latest = now + timedelta(minutes=5)
    outcome: dict[int, str] = {}
    valid = []
    for i, e in enumerate(events):
        if e.occurred_at < earliest:
            outcome[i] = "too_late"
        elif e.occurred_at > latest:
            outcome[i] = "in_future"
        else:
            valid.append((i, e, e.content_hash()))

    if valid:
        cols = list(zip(*[(e.event_id, e.revision, e.customer_id, e.meter, e.quantity, e.occurred_at, h)
                          for _, e, h in valid]))
        inserted = await (await conn.execute(
            """WITH input AS (
                 SELECT * FROM unnest(%s::text[], %s::int[], %s::uuid[], %s::text[], %s::numeric[],
                                      %s::timestamptz[], %s::bytea[])
                   AS t(event_id, revision, customer_id, meter, quantity, occurred_at, payload_hash))
               INSERT INTO usage_events (tenant_id, event_id, revision, customer_id, meter, quantity,
                                         occurred_at, payload_hash)
               SELECT %s, i.event_id, i.revision, i.customer_id, i.meter, i.quantity, i.occurred_at, i.payload_hash
                 FROM input i
                WHERE EXISTS (SELECT 1 FROM customers c WHERE c.id = i.customer_id AND c.erased_at IS NULL)
               ON CONFLICT DO NOTHING
               RETURNING event_id, revision""",
            (*[list(c) for c in cols], tenant_id))).fetchall()
        new = {(r["event_id"], r["revision"]) for r in inserted}
        rest = [(i, e, h) for i, e, h in valid if (e.event_id, e.revision) not in new]
        existing = {}
        if rest:
            rows = await (await conn.execute(
                """SELECT u.event_id, u.revision, u.payload_hash FROM usage_events u
                    JOIN unnest(%s::text[], %s::int[]) AS k(event_id, revision)
                      ON u.event_id = k.event_id AND u.revision = k.revision""",
                ([e.event_id for _, e, _ in rest], [e.revision for _, e, _ in rest]))).fetchall()
            existing = {(r["event_id"], r["revision"]): bytes(r["payload_hash"]) for r in rows}
        claimed: set = set()
        for i, e, h in valid:
            key = (e.event_id, e.revision)
            if key in new and key not in claimed:
                outcome[i] = "accepted"
                claimed.add(key)
            elif key in new or key in existing:
                stored = h if key in new else existing[key]
                outcome[i] = "duplicate" if stored == h else "conflict"
            else:
                outcome[i] = "unknown_customer"

    counts: dict[str, int] = {}
    for o in outcome.values():
        counts[o] = counts.get(o, 0) + 1
    rejected = [{"index": i, "event_id": events[i].event_id, "reason": o}
                for i, o in sorted(outcome.items()) if o not in ("accepted", "duplicate")]
    return {"counts": counts, "rejected": rejected}
