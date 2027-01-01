"""Integration tests run against a fresh database `<DB_NAME>_test` on the same server."""
import os

import psycopg
import pytest

BASE_DB = os.environ.get("DB_NAME", "billing")
os.environ["DB_NAME"] = f"{BASE_DB}_test"     # must happen before app.config is imported
os.environ.setdefault("PROVIDER_WEBHOOK_SECRET", __import__("secrets").token_hex(16))
_tmp = __import__("tempfile").mkdtemp(prefix="billing-test-")
os.environ["ANCHOR_DIR"] = f"{_tmp}/anchors"      # never the real anchor file or spool
os.environ["SPOOL_DIR"] = f"{_tmp}/spool"

from app.config import conninfo, settings  # noqa: E402

TEST_DB = settings.owner_db
ADMIN_DB = conninfo(os.environ.get("DB_OWNER_USER", "postgres"), "DB_OWNER_PASSWORD", dbname=BASE_DB)


@pytest.fixture(scope="session")
def database():
    from scripts.migrate import migrate
    name = os.environ["DB_NAME"]
    with psycopg.connect(ADMIN_DB, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{name}"')
    migrate(TEST_DB, verbose=False)
    return TEST_DB


@pytest.fixture(scope="session")
async def pools(database):
    from app import db
    await db.open_pools()
    yield
    await db.close_pools()


@pytest.fixture
def owner(database):
    from psycopg.rows import dict_row
    with psycopg.connect(database, autocommit=True, row_factory=dict_row) as c:
        yield c


@pytest.fixture
async def tenant(pools, owner):
    """A fresh tenant per test, so tests never see each other's rows."""
    import uuid
    tid = uuid.uuid4()
    owner.execute("INSERT INTO tenants (id, name) VALUES (%s, %s)", (tid, f"t-{tid.hex[:6]}"))
    return tid


@pytest.fixture(autouse=True)
def database_considered_up():
    """A test that simulates an outage must not make the next test spool."""
    from app import db
    db._down_until = 0.0
    yield
    db._down_until = 0.0
