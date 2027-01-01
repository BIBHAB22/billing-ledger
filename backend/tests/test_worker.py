"""Runs the real worker process (`python -m app.worker`), exactly as Docker does."""
import asyncio
import os
import signal
import subprocess
import sys
import time
from datetime import date

from tests.test_close import JAN, World, at, w  # noqa: F401  (w is a fixture)


async def test_worker_process_runs_a_close_and_survives_a_kill(w):
    w.price()
    for i in range(40):
        w.usage(w.customer(), "3", at(date(2026, 1, 4)))
    run = await w.start(JAN)

    def spawn(name):
        return subprocess.Popen([sys.executable, "-m", "app.worker"], env={**os.environ, "WORKER_ID": name},
                                cwd=os.path.dirname(os.path.dirname(__file__)),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def state():
        return w.o.execute("SELECT status, customers_done FROM close_runs WHERE id = %s", (run["id"],)).fetchone()

    first = spawn("test-worker-1")
    deadline = time.monotonic() + 30
    while state()["customers_done"] < 5 and state()["status"] != "done" and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    first.send_signal(signal.SIGKILL)          # crash, no cleanup
    first.wait()
    killed_at = state()
    assert killed_at["status"] == "running", "worker finished before it could be killed; test proves nothing"

    second = spawn("test-worker-2")            # picks the job up once the lease expires
    try:
        while state()["status"] != "done" and time.monotonic() < deadline + 30:
            await asyncio.sleep(0.2)
    finally:
        second.terminate()
        second.wait()
    assert state()["status"] == "done", f"close did not finish; was at {killed_at} when killed"
    assert [i["number"] for i in w.invoices()] == list(range(1, 41))
    w.clean()


async def test_database_errors_retry_quickly_other_errors_back_off(pools, owner):
    import psycopg as pg

    from app import jobs, worker

    async def lost_db(job):
        raise pg.OperationalError("server closed the connection unexpectedly")

    async def bug(job):
        raise ValueError("a real failure")

    jobs.HANDLERS["test.lost_db"], jobs.HANDLERS["test.bug"] = lost_db, bug
    try:
        # Park other tests' leftover jobs so run_one claims ours.
        owner.execute("UPDATE jobs SET run_after = now() + interval '1 hour' WHERE done_at IS NULL")
        for kind in ("test.lost_db", "test.bug"):
            owner.execute("INSERT INTO jobs (kind, attempts, run_after) VALUES (%s, 4, now() - interval '1 s')",
                          (kind,))
            assert await worker.run_one()
        delay = {r["kind"]: r["s"] for r in owner.execute(
            "SELECT kind, extract(epoch FROM run_after - now()) AS s FROM jobs WHERE kind LIKE 'test.%'")}
        assert delay["test.lost_db"] <= 2                  # straight back once the database is there
        assert delay["test.bug"] >= 20                     # 2^5 capped at 30 s
    finally:
        del jobs.HANDLERS["test.lost_db"], jobs.HANDLERS["test.bug"]
