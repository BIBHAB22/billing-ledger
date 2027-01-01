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


def _disk_path(h: bytes):
    from pathlib import Path
    from ..config import settings
    return Path(settings.spool_dir) / "keys" / f"{h.hex()}.json"


def _remember_on_disk(h: bytes, tenant: Tenant) -> None:
    """Shared by every API process through the spool volume, so any of them can
    authenticate a known key while the database is down. Holds only the key's
    hash and tenant settings, the same as api_keys in the database."""
    import json, os
    path = _disk_path(h)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps({"tenant_id": str(tenant.id), "currency": tenant.currency,
                                   "fy_start_month": tenant.fy_start_month, "seen": time.time()}))
        os.replace(tmp, path)
    except OSError:
        pass                                        # an optimisation for outages, never a reason to fail


def _from_disk(h: bytes) -> Tenant | None:
    import json
    from uuid import UUID
    try:
        d = json.loads(_disk_path(h).read_text())
    except (OSError, ValueError):
        return None
    if time.time() - d["seen"] > DISK_TTL:
        return None
    return Tenant(UUID(d["tenant_id"]), d["currency"], d["fy_start_month"])


DISK_TTL = 24 * 3600


async def tenant_for_key(key: str) -> Tenant | None:
    """Keys are cached for 30 s. If the database cannot be reached, a key that
    was valid when last seen keeps working (stale-if-error): from this
    process's memory, or from the disk cache every API process shares, for up
    to 24 h. So invoices can still be spooled during an outage. Revoking a key
    takes effect within 30 s normally, and only after the database is back
    during an outage. Unknown keys are never let in."""
    import psycopg
    from psycopg_pool import PoolTimeout

    from .. import db
    h = hash_key(key)
    hit = _cache.get(h)
    if hit and hit[0] > time.monotonic():
        return hit[1]

    def fallback() -> Tenant | None:
        if hit and hit[1] is not None:
            return hit[1]
        return _from_disk(h)

    if db.probably_down() and (t := fallback()):
        return t
    try:
        async with system_tx(timeout=2) as conn:
            row = await (await conn.execute(
                """SELECT t.id, t.currency, t.fy_start_month FROM api_keys k JOIN tenants t ON t.id = k.tenant_id
                   WHERE k.key_hash = %s""", (h,))).fetchone()
    except (psycopg.OperationalError, PoolTimeout):
        db.mark_down()
        if t := fallback():
            return t
        raise
    tenant = Tenant(row["id"], row["currency"].strip(), row["fy_start_month"]) if row else None
    _cache[h] = (time.monotonic() + TTL, tenant)
    if tenant is not None:
        _remember_on_disk(h, tenant)
    return tenant
