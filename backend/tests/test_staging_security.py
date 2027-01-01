"""Regression coverage for production/staging fail-closed secrets and Compose port isolation."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi import Response
from pydantic import ValidationError

from app.auth.router import _clear_session_cookie, _set_session_cookie
from app.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def _valid_staging_kwargs() -> dict[str, Any]:
    app_pw = secrets.token_urlsafe(18)
    wrk_pw = secrets.token_urlsafe(18)
    mig_pw = secrets.token_urlsafe(18)
    return {
        "app_env": "production",
        "debug": False,
        "secret_key": secrets.token_urlsafe(36),
        "database_url": f"postgresql+asyncpg://docucentral_app:{app_pw}@db:5432/docucentral",
        "worker_database_url": f"postgresql+asyncpg://docucentral_worker:{wrk_pw}@db:5432/docucentral",
        "migrator_database_url": (
            f"postgresql+asyncpg://docucentral_migrator:{mig_pw}@db:5432/docucentral"
        ),
        "session_cookie_secure": True,
        "trust_proxy_headers": True,
        "webhook_allow_private_ips": False,
        "cors_origins": ["https://staging.docucentral.example.com"],
        "frontend_url": "https://staging.docucentral.example.com",
        "storage_backend": "s3",
        "s3_bucket": "docucentral-staging-bucket",
        "email_provider": "smtp",
        "smtp_host": "smtp.staging.example.com",
        "ai_provider": "ollama",
        "embedding_provider": "ollama",
    }


def _valid_staging_compose_env() -> dict[str, str]:
    clean = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "APP_ENV",
            "DEBUG",
            "SECRET_KEY",
            "POSTGRES_PASSWORD",
            "APP_DB_PASSWORD",
            "WORKER_DB_PASSWORD",
            "MIGRATOR_DB_PASSWORD",
            "STAGING_DOMAIN",
            "CORS_ORIGINS",
            "FRONTEND_URL",
            "STORAGE_BACKEND",
            "S3_BUCKET",
            "EMAIL_PROVIDER",
            "SMTP_HOST",
            "AI_PROVIDER",
            "EMBEDDING_PROVIDER",
            "SESSION_COOKIE_SECURE",
            "TRUST_PROXY_HEADERS",
            "WEBHOOK_ALLOW_PRIVATE_IPS",
        }
    }
    clean.update(
        {
            "SECRET_KEY": secrets.token_urlsafe(36),
            "POSTGRES_PASSWORD": secrets.token_urlsafe(18),
            "APP_DB_PASSWORD": secrets.token_urlsafe(18),
            "WORKER_DB_PASSWORD": secrets.token_urlsafe(18),
            "MIGRATOR_DB_PASSWORD": secrets.token_urlsafe(18),
            "STAGING_DOMAIN": "staging.docucentral.example.com",
            "CORS_ORIGINS": '["https://staging.docucentral.example.com"]',
            "FRONTEND_URL": "https://staging.docucentral.example.com",
            "STORAGE_BACKEND": "s3",
            "S3_BUCKET": "docucentral-staging-bucket",
            "EMAIL_PROVIDER": "smtp",
            "SMTP_HOST": "smtp.staging.example.com",
            "AI_PROVIDER": "ollama",
            "EMBEDDING_PROVIDER": "ollama",
        }
    )
    return clean


def test_staging_settings_fail_closed_on_missing_and_dev_credentials() -> None:
    valid = _valid_staging_kwargs()
    cfg = Settings(**valid)
    assert cfg.app_env == "production"
    assert cfg.session_cookie_secure is True
    assert cfg.trust_proxy_headers is True

    # 1. Missing/dev SECRET_KEY is rejected without leaking the secret value in error output
    dev_secret = "local-dev-secret-key-change-before-production-use"
    with pytest.raises(ValidationError) as exc_info:
        Settings(**{**valid, "secret_key": dev_secret})
    assert "SECRET_KEY" in str(exc_info.value)
    assert dev_secret not in str(exc_info.value)

    example_secret = "replace-with-at-least-32-character-random-secret-key"
    with pytest.raises(ValidationError) as exc_info:
        Settings(**{**valid, "secret_key": example_secret})
    assert "SECRET_KEY" in str(exc_info.value)
    assert example_secret not in str(exc_info.value)

    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(**{**valid, "secret_key": "x" * 36})

    # 2. Known development DB passwords are rejected for app, worker, and migrator without leaking
    for field_name, env_var, dev_pw in (
        ("database_url", "DATABASE_URL", "dev_app_pw"),
        ("worker_database_url", "WORKER_DATABASE_URL", "dev_worker_pw"),
        ("migrator_database_url", "MIGRATOR_DATABASE_URL", "dev_migrator_pw"),
    ):
        with pytest.raises(ValidationError) as db_exc:
            Settings(**{**valid, field_name: f"postgresql+asyncpg://role:{dev_pw}@db:5432/dc"})
        assert env_var in str(db_exc.value)
        assert dev_pw not in str(db_exc.value)

    missing_worker = dict(valid)
    missing_worker.pop("worker_database_url")
    with pytest.raises(ValidationError, match="WORKER_DATABASE_URL"):
        Settings(**missing_worker)

    # 3. Accidental APP_ENV=development with HTTPS or secure cookies is rejected
    with pytest.raises(ValidationError, match="APP_ENV"):
        Settings(**{**valid, "app_env": "development"})

    # 4. Insecure cookie, debug, SSRF, and localhost origins are rejected in production/staging
    with pytest.raises(ValidationError, match="SESSION_COOKIE_SECURE"):
        Settings(**{**valid, "session_cookie_secure": False})
    with pytest.raises(ValidationError, match="TRUST_PROXY_HEADERS"):
        Settings(**{**valid, "trust_proxy_headers": False})
    with pytest.raises(ValidationError, match="DEBUG"):
        Settings(**{**valid, "debug": True})
    with pytest.raises(ValidationError, match="WEBHOOK_ALLOW_PRIVATE_IPS"):
        Settings(**{**valid, "webhook_allow_private_ips": True})
    with pytest.raises(ValidationError, match="FRONTEND_URL"):
        Settings(**{**valid, "frontend_url": "http://localhost:3000"})
    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        Settings(**{**valid, "cors_origins": ["http://localhost:3000"]})

    # 5. Provider choices must be explicitly supplied in production/staging
    for omitted, env_var in (
        ("storage_backend", "STORAGE_BACKEND"),
        ("email_provider", "EMAIL_PROVIDER"),
        ("ai_provider", "AI_PROVIDER"),
        ("embedding_provider", "EMBEDDING_PROVIDER"),
    ):
        partial = dict(valid)
        partial.pop(omitted)
        with pytest.raises(ValidationError, match=env_var):
            Settings(**partial)


def _run_compose(
    docker_bin: str, args: list[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [
            docker_bin,
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.staging.yml",
            *args,
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_staging_compose_port_isolation_and_rendered_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("SECRET_KEY", "DATABASE_URL", "WORKER_DATABASE_URL", "MIGRATOR_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        pytest.skip("docker CLI is not available in this test environment")

    valid_env = _valid_staging_compose_env()

    # Missing secrets, domain, or provider choices must fail closed in Compose config rendering
    required_vars = (
        "SECRET_KEY",
        "POSTGRES_PASSWORD",
        "APP_DB_PASSWORD",
        "WORKER_DB_PASSWORD",
        "MIGRATOR_DB_PASSWORD",
        "STAGING_DOMAIN",
        "CORS_ORIGINS",
        "FRONTEND_URL",
        "STORAGE_BACKEND",
        "EMAIL_PROVIDER",
        "AI_PROVIDER",
        "EMBEDDING_PROVIDER",
    )
    for missing in required_vars:
        bad_env = dict(valid_env)
        bad_env.pop(missing)
        bad_proc = _run_compose(docker_bin, ["config", "--quiet"], bad_env)
        assert bad_proc.returncode != 0
        assert missing in (bad_proc.stderr + bad_proc.stdout)

    # Known dev secrets/passwords in staging Compose must fail backend Settings validation
    for bad_key, bad_val in (
        ("SECRET_KEY", "local-dev-secret-key-change-before-production-use"),
        ("APP_DB_PASSWORD", "dev_app_pw"),
        ("WORKER_DB_PASSWORD", "dev_worker_pw"),
        ("MIGRATOR_DB_PASSWORD", "dev_migrator_pw"),
    ):
        dev_env = dict(valid_env)
        dev_env[bad_key] = bad_val
        dev_proc = _run_compose(docker_bin, ["config", "--format", "json"], dev_env)
        assert dev_proc.returncode == 0, dev_proc.stderr
        rendered_backend_env = json.loads(dev_proc.stdout)["services"]["backend"]["environment"]
        kwargs = {k.lower(): v for k, v in rendered_backend_env.items() if v != ""}
        for list_key in (
            "cors_origins",
            "trusted_proxy_cidrs",
            "dev_outbox_trusted_cidrs",
            "audit_assistant_trusted_ollama_hosts",
            "audit_assistant_trusted_ollama_cidrs",
        ):
            if list_key in kwargs and isinstance(kwargs[list_key], str):
                kwargs[list_key] = json.loads(kwargs[list_key])
        with pytest.raises(ValidationError):
            Settings(**kwargs)

    # Valid staging Compose renders with zero host ports on internal services and 80/443 on proxy
    ok_proc = _run_compose(docker_bin, ["config", "--format", "json"], valid_env)
    assert ok_proc.returncode == 0, ok_proc.stderr
    rendered = json.loads(ok_proc.stdout)
    services = rendered["services"]

    for hidden in ("db", "backend", "worker", "frontend"):
        assert not services[hidden].get("ports"), f"{hidden} must not publish host ports"

    proxy_ports = sorted(
        (int(p["published"]), int(p["target"])) for p in services["proxy"]["ports"]
    )
    assert proxy_ports == [(80, 80), (443, 443)]

    # Feed rendered backend & worker env maps directly into Settings to confirm runtime parity
    for svc_name in ("backend", "worker"):
        raw_env = services[svc_name]["environment"]
        assert raw_env["APP_ENV"] == "production"
        assert raw_env["SESSION_COOKIE_SECURE"] == "true"
        assert raw_env["TRUST_PROXY_HEADERS"] == "true"
        kwargs = {k.lower(): v for k, v in raw_env.items() if v != ""}
        for list_key in (
            "cors_origins",
            "trusted_proxy_cidrs",
            "dev_outbox_trusted_cidrs",
            "audit_assistant_trusted_ollama_hosts",
            "audit_assistant_trusted_ollama_cidrs",
        ):
            if list_key in kwargs and isinstance(kwargs[list_key], str):
                kwargs[list_key] = json.loads(kwargs[list_key])
        validated = Settings(**kwargs)
        assert validated.session_cookie_secure is True
        assert validated.trust_proxy_headers is True
        assert validated.audit_assistant_allow_external_ai is False
        assert validated.audit_assistant_trusted_ollama_hosts == []
        assert validated.audit_assistant_trusted_ollama_cidrs == []
        assert validated.outbound_webhooks_enabled is False
        assert validated.dev_outbox_trusted_cidrs == []
        if svc_name == "backend":
            assert validated.trusted_proxy_cidrs == ["172.30.0.2/32"]


async def test_production_settings_issue_secure_httponly_samesite_cookies() -> None:
    cfg = Settings(
        app_env="production",
        debug=False,
        secret_key=secrets.token_urlsafe(36),
        database_url="postgresql+asyncpg://docucentral_app:AppStrongProdCookie123@db:5432/docucentral",
        worker_database_url=(
            "postgresql+asyncpg://docucentral_worker:WrkStrongProdCookie123@db:5432/docucentral"
        ),
        migrator_database_url=(
            "postgresql+asyncpg://docucentral_migrator:MigStrongProdCookie123@db:5432/docucentral"
        ),
        session_cookie_secure=True,
        trust_proxy_headers=True,
        webhook_allow_private_ips=False,
        cors_origins=["https://staging.docucentral.example.com"],
        frontend_url="https://staging.docucentral.example.com",
        storage_backend="local",
        email_provider="console",
        ai_provider="deterministic",
        embedding_provider="deterministic",
    )
    probe = Response()
    _set_session_cookie(probe, "opaque-session-token-value", cfg)
    set_cookie = probe.headers["set-cookie"]
    assert "HttpOnly" in set_cookie
    assert "Secure" in set_cookie
    assert "SameSite=lax" in set_cookie

    cleared = Response()
    _clear_session_cookie(cleared, cfg)
    clear_cookie = cleared.headers["set-cookie"]
    assert "HttpOnly" in clear_cookie
    assert "Secure" in clear_cookie
    assert "SameSite=lax" in clear_cookie

    assert cfg.session_cookie_secure is True
    assert cfg.trust_proxy_headers is True


def test_app_env_trusted_proxy_cidrs_and_smtp_tls_validation() -> None:
    valid = _valid_staging_kwargs()

    for bad_env in ("qa", "sandbox", "", "staging-2", "unknown"):
        with pytest.raises(ValidationError, match="Unsupported APP_ENV"):
            Settings(**{**valid, "app_env": bad_env})

    for valid_local in ("development", "dev", "local", "test"):
        local_cfg = Settings(
            app_env=valid_local,
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        )
        assert local_cfg.app_env == valid_local

    for bad_proxy in (
        [""],
        ["not-a-cidr"],
        ["0.0.0.0/0"],
        ["::/0"],
        ["0.0.0.0/1"],
        ["2000::/3"],
    ):
        with pytest.raises(ValidationError, match="TRUSTED_PROXY_CIDRS"):
            Settings(**{**valid, "trusted_proxy_cidrs": bad_proxy})

    for bad_deployed_env in ("staging", "stage", "production", "prod"):
        with pytest.raises(ValidationError, match="SMTP_USE_TLS"):
            Settings(
                **{
                    **valid,
                    "app_env": bad_deployed_env,
                    "email_provider": "smtp",
                    "smtp_use_tls": False,
                }
            )


def _valid_aws_compose_env() -> dict[str, str]:
    env = _valid_staging_compose_env()
    env.update(
        {
            "COMPOSE_DISABLE_ENV_FILE": "1",
            "STAGING_DOMAIN": "docucentral-demo.duckdns.org",
            "CORS_ORIGINS": '["https://docucentral-demo.duckdns.org"]',
            "FRONTEND_URL": "https://docucentral-demo.duckdns.org",
            "STORAGE_BACKEND": "s3",
            "S3_BUCKET": "docucentral-staging-123456789012-ap-southeast-2",
            "S3_REGION": "ap-southeast-2",
            "EMAIL_PROVIDER": "console",
            "AI_PROVIDER": "deterministic",
            "EMBEDDING_PROVIDER": "deterministic",
        }
    )
    env.pop("SMTP_HOST", None)
    return env


@pytest.mark.parametrize(
    ("compose_files", "env_builder"),
    [
        (["docker-compose.yml", "docker-compose.staging.yml"], _valid_staging_compose_env),
        (
            ["docker-compose.yml", "docker-compose.staging.yml", "docker-compose.aws.yml"],
            _valid_aws_compose_env,
        ),
    ],
    ids=["staging", "aws"],
)
def test_compose_rendered_env_vars_parse_via_settings_without_stripping_empty_strings(
    compose_files: list[str],
    env_builder: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Build Settings directly from raw rendered Compose os.environ (keeping '' intact)."""
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        pytest.skip("docker CLI is not available in this test environment")

    compose_env = {**env_builder(), "COMPOSE_DISABLE_ENV_FILE": "1"}
    cmd = [docker_bin, "compose"]
    for cf in compose_files:
        cmd.extend(["-f", cf])
    cmd.extend(["config", "--format", "json"])
    proc = subprocess.run(  # noqa: S603
        cmd,
        cwd=str(REPO_ROOT),
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    services = json.loads(proc.stdout)["services"]

    for svc_name in ("backend", "worker"):
        raw_env: dict[str, Any] = services[svc_name]["environment"]
        assert raw_env["DEV_OUTBOX_TRUSTED_CIDRS"] == "[]"
        assert raw_env["DEV_OUTBOX_PROXY_SECRET"] == ""

        with monkeypatch.context() as mp:
            for key in list(os.environ.keys()):
                mp.delenv(key, raising=False)
            for key, value in raw_env.items():
                mp.setenv(key, str(value))

            loaded = Settings(_env_file=None)
        assert loaded.app_env == "production"
        assert loaded.dev_outbox_trusted_cidrs == []
        assert loaded.dev_outbox_proxy_secret == ""
        assert loaded.outbound_webhooks_enabled is False
        assert loaded.audit_assistant_allow_external_ai is False
