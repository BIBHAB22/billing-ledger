"""Connection pools and the one way to run tenant work.

Every request or job that touches tenant data goes through `tenant_tx`, which
opens a transaction and sets app.tenant_id with SET LOCAL semantics. RLS
policies read that setting, so it ends with the transaction and can never leak
to the next user of a pooled connection.
"""
from contextlib import asynccontextmanager
from typing import AsyncIterator
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import settings

_pools: dict[str, AsyncConnectionPool] = {}

# After a failure, assume the database is still down for a moment instead of
# making every request wait for a connection that will not come: the invoice
# path spools at once and auth uses its cache.
_down_until = 0.0


def mark_down(seconds: float = 2.0) -> None:
    global _down_until
    import time
    _down_until = time.monotonic() + seconds


def probably_down() -> bool:
    import time
    return time.monotonic() < _down_until


async def _configure(conn: AsyncConnection) -> None:
    conn.row_factory = dict_row


def _pool(name: str, url: str, size: int) -> AsyncConnectionPool:
    if name not in _pools:
        _pools[name] = AsyncConnectionPool(url, min_size=1, max_size=size, open=False,
                                           configure=_configure, timeout=10)
    return _pools[name]


def app_pool() -> AsyncConnectionPool:
    return _pool("app", settings.app_db, settings.pool_size)


def system_pool() -> AsyncConnectionPool:
    return _pool("system", settings.system_db, 4)


async def open_pools() -> None:
    for p in (app_pool(), system_pool()):
        await p.open(wait=False)


async def close_pools() -> None:
    for p in list(_pools.values()):
        await p.close()
    _pools.clear()


@asynccontextmanager
async def tenant_tx(tenant_id: UUID | str, pool: AsyncConnectionPool | None = None,
                    isolation: str | None = None, timeout: float | None = None) -> AsyncIterator[AsyncConnection]:
    pool = pool or app_pool()
    async with pool.connection(timeout=timeout) as conn:
        async with conn.transaction():
            if isolation:
                await conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
            await conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
            yield conn


@asynccontextmanager
async def system_tx(timeout: float | None = None) -> AsyncIterator[AsyncConnection]:
    async with system_pool().connection(timeout=timeout) as conn:
        async with conn.transaction():
            yield conn
