"""Application settings loaded from environment variables."""

import ipaddress
import math
from functools import lru_cache
from urllib.parse import unquote, urlparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_LOCAL_DEV_ENVS = frozenset({"development", "dev", "local", "test"})
_DEPLOYED_ENVS = frozenset({"production", "prod", "staging", "stage"})
_SUPPORTED_APP_ENVS = _LOCAL_DEV_ENVS | _DEPLOYED_ENVS
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_KNOWN_DEV_SECRETS = frozenset(
    {
        "local-dev-secret-key-change-before-production-use",
        "replace-with-at-least-32-character-random-secret-key",
        "test-secret-key-at-least-thirty-two-chars-long",
        "ci-e2e-secret-key-at-least-thirty-two-chars-long",
        "changeme",
        "secret",
        "development",
    }
)
_KNOWN_DEV_PASSWORDS = frozenset(
    {
        "dev_postgres_pw",
        "dev_app_pw",
        "dev_worker_pw",
        "dev_migrator_pw",
        "postgres",
        "password",
        "changeme",
        "app_pw",
        "wrk_pw",
        "ci_migrator_pw",
        "ci_postgres_password",
        "minioadmin",
        "secret",
    }
)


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

    # Trust proxy headers (X-Real-IP / X-Forwarded-For) only when peer is in trusted_proxy_cidrs.
    # Default allows loopback only; deployed Docker/reverse-proxy setups must explicitly pin
    # their proxy CIDR/IP (e.g. ["172.30.0.2/32"]) so non-proxy containers cannot spoof headers.
    trust_proxy_headers: bool = False
    trusted_proxy_cidrs: list[str] = Field(default_factory=lambda: ["127.0.0.0/8", "::1/128"])
    dev_outbox_proxy_secret: str | None = None
    dev_outbox_trusted_cidrs: list[str] = Field(default_factory=list)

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

    # Organization deactivation & execution barrier
    org_deactivation_drain_timeout_seconds: float = 15.0
    org_execution_lease_ttl_seconds: int = 180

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
    gemini_chat_model: str = "gemini-3.1-flash-lite"
    gemini_embed_model: str = "gemini-embedding-001"
    openai_api_key: str | None = None
    openai_chat_model: str = "gpt-4o-mini"
    openai_embed_model: str = "text-embedding-3-small"
    extraction_review_confidence_threshold: float = 0.80
    rag_embedding_dim: int = 768
    outbound_webhooks_enabled: bool = False
    webhook_allow_private_ips: bool = False
    webhook_dns_timeout_seconds: float = 3.0
    webhook_dns_max_concurrency: int = 8
    ai_json_max_response_bytes: int = 262_144
    ai_cloud_trust_env: bool = True

    # Phase 3: AI Audit Assistant (fail-closed defaults; external AI opt-in only)
    audit_assistant_allow_external_ai: bool = False
    audit_assistant_trusted_ollama_hosts: list[str] = Field(default_factory=list)
    audit_assistant_trusted_ollama_cidrs: list[str] = Field(default_factory=list)
    audit_assistant_rate_limit_max_requests: int = 15
    audit_assistant_rate_limit_window_seconds: int = 60
    audit_assistant_timeout_seconds: float = 45.0
    audit_assistant_dns_timeout_seconds: float = 3.0
    audit_assistant_dns_max_concurrency: int = 8
    audit_assistant_max_lookback_days: int = 365
    audit_assistant_hard_max_lookback_days: int = 730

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

    @staticmethod
    def _is_remote_https_url(url: str) -> bool:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        return parsed.scheme.lower() == "https" and bool(host) and host not in _LOOPBACK_HOSTS

    @staticmethod
    def _validate_db_url_password(url: str, *, env_var: str) -> None:
        parsed = urlparse(url.strip())
        password = unquote(parsed.password) if parsed.password is not None else ""
        if not password:
            raise ValueError(
                f"{env_var} must include an explicit non-empty database password in "
                "production/staging."
            )
        low_pw = password.lower()
        if (
            low_pw in _KNOWN_DEV_PASSWORDS
            or low_pw.startswith(("dev_", "replace-", "changeme"))
            or len(password) < 12
        ):
            raise ValueError(
                f"{env_var} password cannot use a known development fallback or weak credential "
                "(<12 characters) in production/staging."
            )

    def _validate_deployed_security(self) -> None:
        secret = self.secret_key.strip()
        if (
            "secret_key" not in self.model_fields_set
            or len(secret) < 32
            or secret.lower() in _KNOWN_DEV_SECRETS
            or secret.lower().startswith(("replace-", "local-dev-", "dev-"))
            or len(set(secret)) < 10
        ):
            raise ValueError(
                "SECRET_KEY must be explicitly set to at least 32 cryptographically random "
                "characters in production/staging and must not use a development fallback."
            )

        self._validate_db_url_password(self.database_url, env_var="DATABASE_URL")
        if not (self.worker_database_url and self.worker_database_url.strip()):
            raise ValueError("WORKER_DATABASE_URL is required in production/staging.")
        self._validate_db_url_password(self.worker_database_url, env_var="WORKER_DATABASE_URL")
        if self.migrator_database_url and self.migrator_database_url.strip():
            self._validate_db_url_password(
                self.migrator_database_url, env_var="MIGRATOR_DATABASE_URL"
            )

        if self.debug:
            raise ValueError("DEBUG must be false in production/staging.")
        if not self.session_cookie_secure:
            raise ValueError("SESSION_COOKIE_SECURE must be true in production/staging.")
        if not self.trust_proxy_headers:
            raise ValueError(
                "TRUST_PROXY_HEADERS must be true in production/staging behind reverse proxy."
            )
        if self.dev_outbox_proxy_secret is not None and self.dev_outbox_proxy_secret.strip():
            raise ValueError(
                "DEV_OUTBOX_PROXY_SECRET must not be configured in production/staging."
            )
        if self.dev_outbox_trusted_cidrs:
            raise ValueError(
                "DEV_OUTBOX_TRUSTED_CIDRS must not be configured in production/staging."
            )
        if self.webhook_allow_private_ips:
            raise ValueError("WEBHOOK_ALLOW_PRIVATE_IPS must be false in production/staging.")

        if "frontend_url" not in self.model_fields_set or not self._is_remote_https_url(
            self.frontend_url
        ):
            raise ValueError(
                "FRONTEND_URL must be explicitly set to a non-local https:// origin in "
                "production/staging."
            )
        if (
            "cors_origins" not in self.model_fields_set
            or not self.cors_origins
            or any("*" in o or not self._is_remote_https_url(o) for o in self.cors_origins)
        ):
            raise ValueError(
                "CORS_ORIGINS must be explicitly set to exact non-local https:// origins in "
                "production/staging."
            )

        if "storage_backend" not in self.model_fields_set:
            raise ValueError("STORAGE_BACKEND must be explicitly set in production/staging.")
        if "email_provider" not in self.model_fields_set:
            raise ValueError("EMAIL_PROVIDER must be explicitly set in production/staging.")
        if "ai_provider" not in self.model_fields_set:
            raise ValueError("AI_PROVIDER must be explicitly set in production/staging.")
        if "embedding_provider" not in self.model_fields_set or not (
            self.embedding_provider and self.embedding_provider.strip()
        ):
            raise ValueError("EMBEDDING_PROVIDER must be explicitly set in production/staging.")

        if (
            self.s3_secret_access_key
            and self.s3_secret_access_key.strip().lower() in _KNOWN_DEV_PASSWORDS
        ):
            raise ValueError(
                "S3_SECRET_ACCESS_KEY cannot use a known development credential in "
                "production/staging."
            )
        if self.smtp_password and self.smtp_password.strip().lower() in _KNOWN_DEV_PASSWORDS:
            raise ValueError(
                "SMTP_PASSWORD cannot use a known development credential in production/staging."
            )
        if (
            self.email_provider.lower().strip() == "smtp"
            and self.smtp_username
            and self.smtp_username.strip()
            and not (self.smtp_password and self.smtp_password.strip())
        ):
            raise ValueError("SMTP_PASSWORD is required when SMTP_USERNAME is set.")
        if self.email_provider.lower().strip() == "smtp" and not self.smtp_use_tls:
            raise ValueError(
                "SMTP_USE_TLS must be true in production/staging when EMAIL_PROVIDER=smtp."
            )

    @model_validator(mode="after")
    def _validate_provider_requirements(self) -> "Settings":
        env = self.app_env.lower().strip()
        if env not in _SUPPORTED_APP_ENVS:
            raise ValueError(
                f"Unsupported APP_ENV: {self.app_env!r}. "
                f"Must be one of {sorted(_SUPPORTED_APP_ENVS)}."
            )
        if env in {"development", "dev", "local"} and (
            self.session_cookie_secure
            or self._is_remote_https_url(self.frontend_url)
            or any(self._is_remote_https_url(o) for o in self.cors_origins)
        ):
            raise ValueError(
                f"APP_ENV cannot be {env!r} when SESSION_COOKIE_SECURE=true or non-local "
                "https:// origins (FRONTEND_URL / CORS_ORIGINS) are configured."
            )

        if env in _DEPLOYED_ENVS:
            self._validate_deployed_security()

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

        if self.worker_lease_seconds < _MIN_WORKER_LEASE_SECONDS:
            raise ValueError(
                f"WORKER_LEASE_SECONDS ({self.worker_lease_seconds}s) must be >= "
                f"{_MIN_WORKER_LEASE_SECONDS}s so the 5.0s minimum heartbeat interval remains "
                "safely shorter than one-third of the worker job lease duration."
            )
        if self.org_execution_lease_ttl_seconds < 1:
            raise ValueError("ORG_EXECUTION_LEASE_TTL_SECONDS must be at least 1.")
        heartbeat_interval = compute_worker_heartbeat_interval(self.worker_lease_seconds)
        min_exec_ttl = max(float(self.worker_lease_seconds), heartbeat_interval * 2.0)
        if float(self.org_execution_lease_ttl_seconds) < min_exec_ttl:
            raise ValueError(
                "ORG_EXECUTION_LEASE_TTL_SECONDS "
                f"({self.org_execution_lease_ttl_seconds}s) must be >= {int(min_exec_ttl)}s "
                "(at least max(WORKER_LEASE_SECONDS, 2 * worker heartbeat interval "
                f"{heartbeat_interval:.1f}s)) so execution leases cannot expire before renewal."
            )

        if self.audit_assistant_rate_limit_max_requests < 1:
            raise ValueError("AUDIT_ASSISTANT_RATE_LIMIT_MAX_REQUESTS must be at least 1.")
        if self.audit_assistant_rate_limit_window_seconds < 1:
            raise ValueError("AUDIT_ASSISTANT_RATE_LIMIT_WINDOW_SECONDS must be at least 1.")
        if self.audit_assistant_timeout_seconds < 1.0:
            raise ValueError("AUDIT_ASSISTANT_TIMEOUT_SECONDS must be at least 1.0.")
        if (
            not math.isfinite(self.audit_assistant_dns_timeout_seconds)
            or self.audit_assistant_dns_timeout_seconds <= 0.0
            or self.audit_assistant_dns_timeout_seconds > 30.0
        ):
            raise ValueError(
                "AUDIT_ASSISTANT_DNS_TIMEOUT_SECONDS must be a finite number > 0 and <= 30.0."
            )
        if (
            self.audit_assistant_dns_max_concurrency < 1
            or self.audit_assistant_dns_max_concurrency > 16
        ):
            raise ValueError(
                "AUDIT_ASSISTANT_DNS_MAX_CONCURRENCY must be an integer between 1 and 16."
            )
        if (
            not math.isfinite(self.webhook_dns_timeout_seconds)
            or self.webhook_dns_timeout_seconds <= 0.0
            or self.webhook_dns_timeout_seconds > 30.0
        ):
            raise ValueError("WEBHOOK_DNS_TIMEOUT_SECONDS must be a finite number > 0 and <= 30.0.")
        if self.webhook_dns_max_concurrency < 1 or self.webhook_dns_max_concurrency > 16:
            raise ValueError("WEBHOOK_DNS_MAX_CONCURRENCY must be an integer between 1 and 16.")
        if self.ai_json_max_response_bytes < 1024 or self.ai_json_max_response_bytes > 10_485_760:
            raise ValueError("AI_JSON_MAX_RESPONSE_BYTES must be between 1024 and 10485760 bytes.")
        if self.audit_assistant_max_lookback_days < 1:
            raise ValueError("AUDIT_ASSISTANT_MAX_LOOKBACK_DAYS must be at least 1.")
        if self.audit_assistant_hard_max_lookback_days < self.audit_assistant_max_lookback_days:
            raise ValueError(
                "AUDIT_ASSISTANT_HARD_MAX_LOOKBACK_DAYS must be >= "
                "AUDIT_ASSISTANT_MAX_LOOKBACK_DAYS."
            )
        for raw_cidr in self.trusted_proxy_cidrs:
            cleaned = raw_cidr.strip()
            if not cleaned:
                raise ValueError("TRUSTED_PROXY_CIDRS entries cannot be empty.")
            try:
                net = ipaddress.ip_network(cleaned, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid CIDR in TRUSTED_PROXY_CIDRS: {raw_cidr!r}.") from exc
            if (
                net.prefixlen == 0
                or (net.version == 4 and net.prefixlen < 8)
                or (net.version == 6 and net.prefixlen < 7)
            ):
                raise ValueError(
                    "TRUSTED_PROXY_CIDRS cannot allow wildcard or overly broad "
                    f"network {raw_cidr!r}."
                )

        for raw_cidr in self.audit_assistant_trusted_ollama_cidrs:
            cleaned = raw_cidr.strip()
            if not cleaned:
                continue
            try:
                net = ipaddress.ip_network(cleaned, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid CIDR in AUDIT_ASSISTANT_TRUSTED_OLLAMA_CIDRS: {raw_cidr!r}."
                ) from exc
            is_loopback_cidr = net.network_address.is_loopback and net.broadcast_address.is_loopback
            if (not is_loopback_cidr) and (
                net.is_link_local or net.is_multicast or net.is_unspecified or net.is_reserved
            ):
                raise ValueError(
                    "AUDIT_ASSISTANT_TRUSTED_OLLAMA_CIDRS cannot allow link-local, multicast, "
                    f"reserved, or unspecified networks ({raw_cidr!r})."
                )

        return self


_MIN_WORKER_LEASE_SECONDS = 15


def compute_worker_heartbeat_interval(worker_lease_seconds: int) -> float:
    """Compute the worker lease heartbeat interval (one-third of lease, floored at 5s)."""
    return max(5.0, float(worker_lease_seconds) / 3.0)


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
