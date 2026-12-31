"""Integration tests run against a fresh database `<name>_test` on the same server."""
import os
import re

import psycopg
import pytest

OWNER = os.environ.get("OWNER_DATABASE_URL", "postgresql://postgres@localhost:55432/billing")
TEST_DB = re.sub(r"/([^/?]+)(\?|$)", r"/\1_test\2", OWNER)
HOST = re.sub(r"^postgresql://[^@]*@", "", re.sub(r"/[^/]+$", "", OWNER))

os.environ["OWNER_DATABASE_URL"] = TEST_DB
os.environ["APP_DATABASE_URL"] = f"postgresql://billing_app:billing_app@{HOST}/{TEST_DB.rsplit('/', 1)[1]}"
os.environ["SYSTEM_DATABASE_URL"] = f"postgresql://billing_system:billing_system@{HOST}/{TEST_DB.rsplit('/', 1)[1]}"


@pytest.fixture(scope="session")
def database():
    from scripts.migrate import migrate
    name = TEST_DB.rsplit("/", 1)[1]
    with psycopg.connect(OWNER, autocommit=True) as c:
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
