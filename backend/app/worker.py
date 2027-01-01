"""Background worker: claims jobs from the Postgres queue and runs them.

Claiming uses FOR UPDATE SKIP LOCKED, so any number of workers can poll the
same table without taking the same job. A claim is a lease (locked_until): if
the worker dies mid-job, the lease expires and another worker picks the job up.
Handlers must therefore be idempotent; every one is written to be safe to run
twice (e.g. the period close checkpoints and uses unique keys).
"""
import asyncio
import logging
import signal
import traceback

import psycopg
from psycopg_pool import PoolTimeout

from . import db
from .config import settings
from .jobs import HANDLERS, LEASE_SECONDS

log = logging.getLogger("worker")
# Exponential backoff, capped: an outage must not leave a payment waiting minutes
# after the provider is back.
MAX_BACKOFF_SECONDS = 30
# Losing the database says nothing about the job: retry it as soon as the
# database is back instead of letting the delay grow as for a real failure.
# (Measured in `make chaos`: after two database crashes a close waited 30 s.)
TRANSIENT = (psycopg.OperationalError, PoolTimeout, ConnectionError)
TRANSIENT_BACKOFF_SECONDS = 1


async def claim() -> dict | None:
    async with db.system_tx() as conn:
        return await (await conn.execute(
            """WITH next AS (
                 SELECT id FROM jobs
                  WHERE done_at IS NULL AND run_after <= now()
                    AND (locked_until IS NULL OR locked_until < now())
                  ORDER BY run_after, id
                  LIMIT 1 FOR UPDATE SKIP LOCKED)
               UPDATE jobs j SET locked_by = %s, locked_until = now() + make_interval(secs => %s),
                      attempts = attempts + 1
                 FROM next WHERE j.id = next.id
               RETURNING j.*""", (settings.worker_id, LEASE_SECONDS))).fetchone()


async def finish(job: dict, error: str | None, transient: bool = False) -> None:
    async with db.system_tx() as conn:
        if error is None:
            await conn.execute("UPDATE jobs SET done_at = now(), locked_until = NULL, last_error = NULL "
                               "WHERE id = %s AND locked_by = %s", (job["id"], settings.worker_id))
        else:
            backoff = (TRANSIENT_BACKOFF_SECONDS if transient
                       else min(MAX_BACKOFF_SECONDS, 2 ** min(job["attempts"], 8)))
            await conn.execute(
                """UPDATE jobs SET locked_until = NULL, last_error = %s,
                          run_after = now() + make_interval(secs => %s)
                    WHERE id = %s AND locked_by = %s""", (error[-2000:], backoff, job["id"], settings.worker_id))


async def run_one() -> bool:
    job = await claim()
    if job is None:
        return False
    fn = HANDLERS.get(job["kind"])
    try:
        if fn is None:
            raise LookupError(f"no handler for job kind {job['kind']!r}")
        await fn(job)
        await finish(job, None)
    except TRANSIENT as e:
        log.warning("job %s (%s) interrupted by a database problem, retrying: %s", job["id"], job["kind"], e)
        await finish(job, traceback.format_exc(), transient=True)
    except Exception:
        log.exception("job %s (%s) failed", job["id"], job["kind"])
        await finish(job, traceback.format_exc())
    return True


async def housekeeping(stop: asyncio.Event) -> None:
    """Periodic work that is not a queued job: anchoring ledger heads outside the
    database, and draining invoices spooled while the database was down. Both
    are safe in every worker at once (file lock; advisory lock)."""
    from .services import anchors, spool
    next_anchor = 0.0
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        now = loop.time()
        if now >= next_anchor:
            next_anchor = now + settings.anchor_interval
            try:
                if n := await anchors.anchor_all():
                    log.info("anchored %d ledger heads", n)
            except Exception as e:                       # database down: try again next time
                log.warning("anchoring skipped: %s", e)
        try:
            if n := await spool.drain():
                log.info("issued %d spooled invoices", n)
        except Exception as e:
            log.warning("spool drain skipped: %s", e)
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except TimeoutError:
            pass


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    await db.open_pools()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker %s started", settings.worker_id)
    side = asyncio.create_task(housekeeping(stop))
    while not stop.is_set():
        try:
            if not await run_one():
                await asyncio.wait_for(stop.wait(), timeout=0.5)
        except TimeoutError:
            pass
        except Exception:
            log.exception("worker loop error; retrying")   # e.g. database restarting
            await asyncio.sleep(1)
    await side
    await db.close_pools()


if __name__ == "__main__":
    asyncio.run(main())
