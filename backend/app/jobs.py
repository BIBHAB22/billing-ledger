"""Job handler registry and handlers. Each handler must be safe to run twice.

The registry lives here, not in worker.py: the worker is started as
`python -m app.worker`, which loads worker.py as __main__, a different module
object from `app.worker`. A registry there would be split in two.
"""
from typing import Awaitable, Callable
from uuid import UUID

from . import db

LEASE_SECONDS = 15
Handler = Callable[[dict], Awaitable[None]]
HANDLERS: dict[str, Handler] = {}


def handler(kind: str):
    def register(fn: Handler) -> Handler:
        HANDLERS[kind] = fn
        return fn
    return register


async def extend_lease(job: dict) -> None:
    async with db.system_tx() as conn:
        await conn.execute(
            "UPDATE jobs SET locked_until = now() + make_interval(secs => %s) WHERE id = %s",
            (LEASE_SECONDS, job["id"]))


@handler("close")
async def close_job(job: dict) -> None:
    from .services import close

    async def heartbeat(_: int) -> None:
        await extend_lease(job)
    await close.run(UUID(str(job["tenant_id"])), UUID(job["payload"]["run_id"]), after_customer=heartbeat)
    await seal_rollups(job)


@handler("ledger.seal")
async def seal_rollups(job: dict) -> None:
    """Seal finished months of balance rollups. Runs after every close (the
    natural monthly moment) and can be enqueued on its own. Idempotent."""
    from .services import rollups
    await rollups.seal(UUID(str(job["tenant_id"])))


@handler("payment.submit")
async def payment_submit(job: dict) -> None:
    from .services import payments
    from .services.provider_client import get_client
    # RetryLater propagates: the job is retried with backoff until the outcome is known.
    await payments.submit(UUID(str(job["tenant_id"])), UUID(job["payload"]["payment_id"]), get_client())
