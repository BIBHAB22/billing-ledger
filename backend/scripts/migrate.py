"""Apply SQL migrations in order, once each. Also creates the two login roles.

Runs as the database owner. Safe to run repeatedly and concurrently: an
advisory lock serialises runners and applied files are recorded.
"""
import os
import pathlib
import sys

import psycopg

MIGRATIONS = pathlib.Path(__file__).resolve().parent.parent / "migrations"
ROLES = {
    "billing_app": ("APP_DB_PASSWORD", "NOBYPASSRLS"),
    "billing_system": ("SYSTEM_DB_PASSWORD", "BYPASSRLS"),
}


def migrate(url: str, verbose: bool = True) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(7461001)")
        try:
            for role, (env, rls) in ROLES.items():
                pw = os.environ.get(env)
                if not pw:
                    sys.exit(f"{env} is not set: run `make env` or see .env.example")
                exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
                verb = "ALTER" if exists else "CREATE"
                conn.execute(
                    psycopg.sql.SQL("{} ROLE {} LOGIN NOSUPERUSER {} PASSWORD {}").format(
                        psycopg.sql.SQL(verb), psycopg.sql.Identifier(role),
                        psycopg.sql.SQL(rls), psycopg.sql.Literal(pw)))
            conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                              name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""")
            done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
            for f in sorted(MIGRATIONS.glob("*.sql")):
                if f.name in done:
                    continue
                with conn.transaction():
                    conn.execute(f.read_text())
                    conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
                if verbose:
                    print(f"applied {f.name}")
        finally:
            conn.execute("SELECT pg_advisory_unlock(7461001)")


if __name__ == "__main__":
    from app.config import settings
    migrate(settings.owner_db)
