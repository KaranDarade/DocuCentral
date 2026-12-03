"""Application settings loaded from environment variables."""

from functools import lru_cache

from pydantic import Field, model_validator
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

    # Trust proxy headers (X-Forwarded-For / X-Real-IP) only behind Next.js/reverse proxy
    trust_proxy_headers: bool = False

    # D5: Password reset & Email
    email_provider: str = "console"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str = "noreply@docucentral.local"
    smtp_use_tls: bool = True
    password_reset_ttl_minutes: int = 20
    org_invite_ttl_hours: int = 72
    frontend_url: str = "http://localhost:3000"

    # Rate limiting (bounded in-memory sliding window)
    auth_rate_limit_max_requests: int = 20
    auth_rate_limit_window_seconds: int = 60
    auth_rate_limit_max_buckets: int = 10000

    # Background worker & reconciler
    worker_id: str = "worker-local-1"
    worker_poll_interval_seconds: float = 5.0
    worker_reaper_interval_seconds: float = 30.0
    worker_lease_seconds: int = 120
    worker_max_concurrent_jobs: int = 1

    # Storage & Document ingestion
    storage_backend: str = "local"  # "local" | "s3"
    local_storage_dir: str = "./data/storage"
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    max_upload_size_bytes: int = 50 * 1024 * 1024
    upload_intent_ttl_minutes: int = 15

    # AI Providers, Extraction, RAG & Webhooks
    ai_provider: str = "deterministic"  # "deterministic" | "ollama" | "gemini" | "openai"
    embedding_provider: str | None = None  # Defaults to ai_provider when None
    ollama_base_url: str = "http://localhost:11434"
    ollama_chat_model: str = "qwen3:4b"
    ollama_embed_model: str = "nomic-embed-text:latest"
    gemini_api_key: str | None = None
    gemini_chat_model: str = "gemini-2.5-flash"
    gemini_embed_model: str = "gemini-embedding-001"
    openai_api_key: str | None = None
    openai_chat_model: str = "gpt-4o-mini"
    openai_embed_model: str = "text-embedding-3-small"
    extraction_review_confidence_threshold: float = 0.80
    rag_embedding_dim: int = 768
    webhook_allow_private_ips: bool = False

    def effective_embedding_provider(self) -> str:
        raw = self.embedding_provider or self.ai_provider
        return raw.lower().strip()

    def _require_ai_provider_config(self, provider: str, *, env_var: str) -> None:
        if provider not in {"deterministic", "ollama", "gemini", "openai"}:
            raise ValueError(f"Unsupported {env_var}: {provider!r}.")
        if provider == "gemini" and not (self.gemini_api_key and self.gemini_api_key.strip()):
            raise ValueError(f"GEMINI_API_KEY is required when {env_var}=gemini.")
        if provider == "openai" and not (self.openai_api_key and self.openai_api_key.strip()):
            raise ValueError(f"OPENAI_API_KEY is required when {env_var}=openai.")
        if provider == "ollama" and not self.ollama_base_url.strip():
            raise ValueError(f"OLLAMA_BASE_URL is required when {env_var}=ollama.")

    @model_validator(mode="after")
    def _validate_provider_requirements(self) -> "Settings":
        if self.rag_embedding_dim != 768:
            raise ValueError(
                "RAG_EMBEDDING_DIM must be 768 to match the database vector(768) schema."
            )

        storage = self.storage_backend.lower().strip()
        if storage not in {"local", "s3"}:
            raise ValueError(f"Unsupported STORAGE_BACKEND: {self.storage_backend!r}.")
        if storage == "s3" and not (self.s3_bucket and self.s3_bucket.strip()):
            raise ValueError("S3_BUCKET is required when STORAGE_BACKEND=s3.")

        email = self.email_provider.lower().strip()
        if email not in {"console", "smtp"}:
            raise ValueError(f"Unsupported EMAIL_PROVIDER: {self.email_provider!r}.")
        if email == "smtp" and not (self.smtp_host and self.smtp_host.strip()):
            raise ValueError("SMTP_HOST is required when EMAIL_PROVIDER=smtp.")

        self._require_ai_provider_config(self.ai_provider.lower().strip(), env_var="AI_PROVIDER")
        if self.embedding_provider is not None and self.embedding_provider.strip():
            self._require_ai_provider_config(
                self.effective_embedding_provider(), env_var="EMBEDDING_PROVIDER"
            )

        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
