"""Application settings loaded from environment variables."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime configuration for DocuCentral API and worker."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "DocuCentral"
    app_env: str = "development"
    app_version: str = "0.1.0"
    debug: bool = False

    secret_key: str = Field(min_length=16)
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    database_url: str
    worker_database_url: str | None = None
    migrator_database_url: str | None = None

    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: int = 30

    # D2: Session expiry windows
    session_absolute_expiry_hours: int = 168  # 7 days
    session_idle_expiry_hours: int = 24  # 24 hours
    session_idle_touch_interval_seconds: int = 300  # 5 min write throttle
    session_cookie_name: str = "docucentral_session"
    session_cookie_secure: bool = False  # True in HTTPS production

    # D5: Password reset
    email_provider: str = "console"
    password_reset_ttl_minutes: int = 20
    frontend_url: str = "http://localhost:3000"

    # Rate limiting (Phase 1 single-instance in-memory sliding window)
    auth_rate_limit_max_requests: int = 20
    auth_rate_limit_window_seconds: int = 60

    # Background worker
    worker_id: str = "worker-local-1"
    worker_poll_interval_seconds: float = 5.0
    worker_lease_seconds: int = 120
    worker_max_concurrent_jobs: int = 1


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
