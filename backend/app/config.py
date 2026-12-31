import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    app_db_url: str = os.environ.get("APP_DATABASE_URL", "postgresql://billing_app:billing_app@localhost:55432/billing")
    system_db_url: str = os.environ.get("SYSTEM_DATABASE_URL", "postgresql://billing_system:billing_system@localhost:55432/billing")
    owner_db_url: str = os.environ.get("OWNER_DATABASE_URL", "postgresql://postgres@localhost:55432/billing")
    provider_url: str = os.environ.get("PROVIDER_URL", "http://localhost:8100")
    spool_dir: str = os.environ.get("SPOOL_DIR", "./spool")
    pool_size: int = int(os.environ.get("DB_POOL_SIZE", "10"))
    late_window_hours: int = int(os.environ.get("LATE_WINDOW_HOURS", "72"))
    worker_id: str = os.environ.get("WORKER_ID", f"worker-{os.getpid()}")


settings = Settings()
