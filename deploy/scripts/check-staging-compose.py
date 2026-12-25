#!/usr/bin/env python3
"""Verify rendered staging Docker Compose security & fail-closed configuration.

Usage:
    python3 deploy/scripts/check-staging-compose.py
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ["-f", "docker-compose.yml", "-f", "docker-compose.staging.yml"]

REQUIRED_STAGING_VARS = (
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


def _valid_staging_env() -> dict[str, str]:
    # Strip existing overrides first so verification is hermetic.
    clean_keys = set(REQUIRED_STAGING_VARS) | {
        "APP_ENV",
        "DEBUG",
        "SESSION_COOKIE_SECURE",
        "TRUST_PROXY_HEADERS",
        "OUTBOUND_WEBHOOKS_ENABLED",
        "WEBHOOK_ALLOW_PRIVATE_IPS",
        "S3_BUCKET",
        "SMTP_HOST",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
    }
    env = {k: v for k, v in os.environ.items() if k not in clean_keys}
    env.update(
        {
            "SECRET_KEY": secrets.token_urlsafe(36),
            "POSTGRES_PASSWORD": secrets.token_urlsafe(20),
            "APP_DB_PASSWORD": secrets.token_urlsafe(20),
            "WORKER_DB_PASSWORD": secrets.token_urlsafe(20),
            "MIGRATOR_DB_PASSWORD": secrets.token_urlsafe(20),
            "STAGING_DOMAIN": "staging.docucentral.example.com",
            "CORS_ORIGINS": '["https://staging.docucentral.example.com"]',
            "FRONTEND_URL": "https://staging.docucentral.example.com",
            "STORAGE_BACKEND": "s3",
            "S3_BUCKET": "docucentral-staging-artifacts",
            "EMAIL_PROVIDER": "smtp",
            "SMTP_HOST": "smtp.staging.example.com",
            "AI_PROVIDER": "ollama",
            "EMBEDDING_PROVIDER": "ollama",
        }
    )
    return env


def _run_compose_config(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *COMPOSE_FILES, "config", "--format", "json"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def main() -> int:
    # 1. Every required staging secret & choice must fail closed when omitted
    base_env = _valid_staging_env()
    for missing_var in REQUIRED_STAGING_VARS:
        incomplete_env = dict(base_env)
        incomplete_env.pop(missing_var, None)
        proc = _run_compose_config(incomplete_env)
        if proc.returncode == 0:
            print(
                f"FAIL: docker compose config succeeded despite missing {missing_var}",
                file=sys.stderr,
            )
            return 1
        combined_err = (proc.stderr or "") + (proc.stdout or "")
        if missing_var not in combined_err:
            print(
                f"FAIL: missing {missing_var} error did not name the variable: {combined_err}",
                file=sys.stderr,
            )
            return 1

    # 2. Render valid staging compose and inspect final resolved service topology & ports
    rendered_proc = _run_compose_config(base_env)
    if rendered_proc.returncode != 0:
        print(f"FAIL: valid staging compose failed: {rendered_proc.stderr}", file=sys.stderr)
        return 1

    rendered = json.loads(rendered_proc.stdout)
    services: dict[str, dict[str, object]] = rendered.get("services", {})
    if set(services.keys()) != {"db", "backend", "worker", "frontend", "proxy"}:
        print(f"FAIL: unexpected service set: {sorted(services.keys())}", file=sys.stderr)
        return 1

    for internal_svc in ("db", "backend", "worker", "frontend"):
        svc_ports = services[internal_svc].get("ports") or []
        if svc_ports:
            print(
                f"FAIL: service '{internal_svc}' must NOT publish host ports in staging, "
                f"found: {svc_ports}",
                file=sys.stderr,
            )
            return 1

    proxy_ports = services["proxy"].get("ports") or []
    published_targets = sorted(
        (int(p["published"]), int(p["target"]))  # type: ignore[index]
        for p in proxy_ports  # type: ignore[attr-defined]
    )
    if published_targets != [(80, 80), (443, 443)]:
        print(
            f"FAIL: proxy must publish ONLY ports (80->80, 443->443), got: {published_targets}",
            file=sys.stderr,
        )
        return 1

    # 3. Verify fail-closed environment values inside backend, worker, proxy, and frontend
    for svc_name in ("backend", "worker"):
        svc_env: dict[str, str] = dict(services[svc_name].get("environment") or {})  # type: ignore[arg-type]
        if svc_env.get("APP_ENV") != "production":
            print(f"FAIL: {svc_name} APP_ENV={svc_env.get('APP_ENV')!r} != 'production'", file=sys.stderr)
            return 1
        if str(svc_env.get("SESSION_COOKIE_SECURE")).lower() != "true":
            print(f"FAIL: {svc_name} SESSION_COOKIE_SECURE is not true", file=sys.stderr)
            return 1
        if str(svc_env.get("TRUST_PROXY_HEADERS")).lower() != "true":
            print(f"FAIL: {svc_name} TRUST_PROXY_HEADERS is not true", file=sys.stderr)
            return 1
        if str(svc_env.get("WEBHOOK_ALLOW_PRIVATE_IPS")).lower() != "false":
            print(f"FAIL: {svc_name} WEBHOOK_ALLOW_PRIVATE_IPS is not false", file=sys.stderr)
            return 1
        if str(svc_env.get("OUTBOUND_WEBHOOKS_ENABLED", "false")).lower() != "false":
            print(f"FAIL: {svc_name} OUTBOUND_WEBHOOKS_ENABLED must default to false in staging", file=sys.stderr)
            return 1
        if svc_env.get("DEV_OUTBOX_PROXY_SECRET", "") != "":
            print(f"FAIL: {svc_name} DEV_OUTBOX_PROXY_SECRET must be empty in staging", file=sys.stderr)
            return 1
        if svc_env.get("DEV_OUTBOX_TRUSTED_CIDRS", "") != "":
            print(f"FAIL: {svc_name} DEV_OUTBOX_TRUSTED_CIDRS must be empty in staging", file=sys.stderr)
            return 1
        if str(svc_env.get("AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI", "false")).lower() != "false":
            print(
                f"FAIL: {svc_name} AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI must default to false in staging",
                file=sys.stderr,
            )
            return 1

    frontend_env: dict[str, str] = dict(services["frontend"].get("environment") or {})  # type: ignore[arg-type]
    if (
        "BACKEND_INTERNAL_URL" not in frontend_env
        or not set(frontend_env.keys()).issubset({"BACKEND_INTERNAL_URL", "DEV_OUTBOX_PROXY_SECRET"})
        or frontend_env.get("DEV_OUTBOX_PROXY_SECRET", "") != ""
    ):
        print(
            "FAIL: frontend environment must contain BACKEND_INTERNAL_URL and at most an empty "
            f"DEV_OUTBOX_PROXY_SECRET, got: {sorted(frontend_env)}",
            file=sys.stderr,
        )
        return 1

    proxy_env: dict[str, str] = dict(services["proxy"].get("environment") or {})  # type: ignore[arg-type]
    if not proxy_env.get("STAGING_DOMAIN") or "localhost" in proxy_env["STAGING_DOMAIN"]:
        print(f"FAIL: invalid proxy STAGING_DOMAIN={proxy_env.get('STAGING_DOMAIN')!r}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "status": "ok",
                "resolved_ports": {k: v.get("ports") or [] for k, v in services.items()},
                "verified_fail_closed_vars": len(REQUIRED_STAGING_VARS),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
