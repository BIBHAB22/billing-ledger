"""API-key authentication and tenant settings."""
import hashlib
import time
from dataclasses import dataclass
from uuid import UUID

from ..db import system_tx


@dataclass(frozen=True)
class Tenant:
    id: UUID
    currency: str
    fy_start_month: int


_cache: dict[bytes, tuple[float, Tenant | None]] = {}
TTL = 30.0


def hash_key(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


async def tenant_for_key(key: str) -> Tenant | None:
    h = hash_key(key)
    hit = _cache.get(h)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    async with system_tx() as conn:
        row = await (await conn.execute(
            """SELECT t.id, t.currency, t.fy_start_month FROM api_keys k JOIN tenants t ON t.id = k.tenant_id
               WHERE k.key_hash = %s""", (h,))).fetchone()
    tenant = Tenant(row["id"], row["currency"].strip(), row["fy_start_month"]) if row else None
    _cache[h] = (time.monotonic() + TTL, tenant)
    return tenant
