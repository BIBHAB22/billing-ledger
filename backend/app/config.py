"""Settings from the environment. No credentials live in the code: database
passwords come from a .env file that `make up` generates with random values
(see .env.example), or from the process environment."""
import os
import pathlib
from dataclasses import dataclass

from psycopg.conninfo import make_conninfo


def _load_dotenv() -> None:
    """Fill unset variables from the nearest .env (repo root or backend/)."""
    here = pathlib.Path(__file__).resolve()
    for d in (here.parent.parent, here.parent.parent.parent, pathlib.Path.cwd()):
        f = d / ".env"
        if f.is_file():
            for line in f.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
            return


_load_dotenv()


def conninfo(user: str, password_env: str | None, dbname: str | None = None) -> str:
    return make_conninfo(
        host=os.environ.get("DB_HOST", "localhost"),
        port=os.environ.get("DB_PORT", "5432"),
        dbname=dbname or os.environ.get("DB_NAME", "billing"),
        user=user,
        password=(os.environ.get(password_env) if password_env else None) or None,
        connect_timeout=3,
        options="-c TimeZone=UTC",   # months and effective dates are UTC everywhere
    )


@dataclass(frozen=True)
class Settings:
    app_db: str = conninfo("billing_app", "APP_DB_PASSWORD")
    system_db: str = conninfo("billing_system", "SYSTEM_DB_PASSWORD")
    owner_db: str = conninfo(os.environ.get("DB_OWNER_USER", "postgres"), "DB_OWNER_PASSWORD")
    provider_url: str = os.environ.get("PROVIDER_URL", "http://localhost:8100")
    provider_timeout: float = float(os.environ.get("PROVIDER_TIMEOUT", "3"))
    webhook_secret: str = os.environ.get("PROVIDER_WEBHOOK_SECRET", "")
    spool_dir: str = os.environ.get("SPOOL_DIR", "./spool")
    anchor_dir: str = os.environ.get("ANCHOR_DIR", "./anchors")
    anchor_interval: float = float(os.environ.get("ANCHOR_INTERVAL", "10"))
    pool_size: int = int(os.environ.get("DB_POOL_SIZE", "10"))
    late_window_hours: int = int(os.environ.get("LATE_WINDOW_HOURS", "72"))
    worker_id: str = os.environ.get("WORKER_ID", f"worker-{os.getpid()}")


settings = Settings()
