"""PR #2 Stage 4 tests: Development Email Outbox environment gate, security, and capture."""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.auth.dev_outbox import is_dev_outbox_enabled
from app.auth.email import ConsoleEmailProvider, get_dev_outbox
from app.core.config import Settings
from app.main import create_app
from tests.conftest import get_test_settings


def _build_settings(**overrides: object) -> Settings:
    base = get_test_settings().model_dump()
    base.update(overrides)
    return Settings(**base)


def _valid_prod_overrides() -> dict[str, object]:
    return {
        "app_env": "production",
        "debug": False,
        "secret_key": secrets.token_urlsafe(36),
        "database_url": (
            f"postgresql+asyncpg://docucentral_app:{secrets.token_urlsafe(16)}@db:5432/docucentral"
        ),
        "worker_database_url": (
            f"postgresql+asyncpg://docucentral_worker:{secrets.token_urlsafe(16)}@db:5432/docucentral"
        ),
        "migrator_database_url": (
            f"postgresql+asyncpg://docucentral_migrator:{secrets.token_urlsafe(16)}@db:5432/docucentral"
        ),
        "session_cookie_secure": True,
        "trust_proxy_headers": True,
        "webhook_allow_private_ips": False,
        "cors_origins": ["https://staging.docucentral.example.com"],
        "frontend_url": "https://staging.docucentral.example.com",
        "storage_backend": "local",
        "email_provider": "console",
        "ai_provider": "deterministic",
        "embedding_provider": "deterministic",
    }


def test_dev_outbox_environment_and_provider_gate() -> None:
    for env_name in ("development", "dev", "local", "test"):
        cfg = _build_settings(app_env=env_name, email_provider="console")
        assert is_dev_outbox_enabled(cfg) is True

        smtp_cfg = _build_settings(
            app_env=env_name,
            email_provider="smtp",
            smtp_host="localhost",
        )
        assert is_dev_outbox_enabled(smtp_cfg) is False

    for bad_env in ("staging", "stage", "production", "prod"):
        cfg = _build_settings(**{**_valid_prod_overrides(), "app_env": bad_env})
        assert is_dev_outbox_enabled(cfg) is False

    base_console_cfg = _build_settings(app_env="development", email_provider="console")
    for unsupported_env in ("qa", "", "unknown"):
        with pytest.raises(ValidationError, match="Unsupported APP_ENV"):
            _build_settings(app_env=unsupported_env, email_provider="console")
        # Defense-in-depth: outbox helper still fails closed even if constructed via model_copy
        assert (
            is_dev_outbox_enabled(base_console_cfg.model_copy(update={"app_env": unsupported_env}))
            is False
        )

    # Production/staging Settings fail closed if DEV_OUTBOX_PROXY_SECRET or CIDRs are set
    with pytest.raises(ValidationError, match="DEV_OUTBOX_PROXY_SECRET"):
        Settings(**{**_valid_prod_overrides(), "dev_outbox_proxy_secret": "dev-leak-secret"})
    with pytest.raises(ValidationError, match="DEV_OUTBOX_TRUSTED_CIDRS"):
        Settings(**{**_valid_prod_overrides(), "dev_outbox_trusted_cidrs": ["172.16.0.0/12"]})


async def test_dev_outbox_unmounted_in_staging_and_smtp_modes() -> None:
    prod_cfg = Settings(**_valid_prod_overrides())
    prod_app = create_app(prod_cfg)
    async with AsyncClient(
        transport=ASGITransport(app=prod_app), base_url="http://test"
    ) as prod_client:
        res_list = await prod_client.get("/api/v1/dev/outbox")
        assert res_list.status_code == 404
        res_clear = await prod_client.delete(
            "/api/v1/dev/outbox", headers={"X-Requested-With": "XMLHttpRequest"}
        )
        assert res_clear.status_code == 404

    smtp_cfg = _build_settings(app_env="development", email_provider="smtp", smtp_host="localhost")
    smtp_app = create_app(smtp_cfg)
    async with AsyncClient(
        transport=ASGITransport(app=smtp_app), base_url="http://test"
    ) as smtp_client:
        assert (await smtp_client.get("/api/v1/dev/outbox")).status_code == 404


async def test_dev_outbox_peer_secret_and_spoofing_protection() -> None:
    secret_val = "dev-outbox-test-secret-key-value"
    cfg = _build_settings(
        app_env="development",
        email_provider="console",
        dev_outbox_proxy_secret=secret_val,
        dev_outbox_trusted_cidrs=["172.16.0.0/12"],
    )
    app = create_app(cfg)

    # 1. Loopback peer without secret -> 403; wrong secret -> 403; valid secret -> 200 (signed out)
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("127.0.0.1", 51000)),
        base_url="http://test",
    ) as local_client:
        missing = await local_client.get("/api/v1/dev/outbox")
        assert missing.status_code == 403
        assert secret_val not in missing.text

        bad = await local_client.get(
            "/api/v1/dev/outbox", headers={"X-Dev-Outbox-Key": "wrong-secret"}
        )
        assert bad.status_code == 403
        assert secret_val not in bad.text

        ok = await local_client.get("/api/v1/dev/outbox", headers={"X-Dev-Outbox-Key": secret_val})
        assert ok.status_code == 200

    # 2. Explicitly trusted Docker private peer + matching secret -> 200; wrong secret -> 403
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("172.18.0.5", 51001)),
        base_url="http://test",
    ) as docker_client:
        assert (
            await docker_client.get("/api/v1/dev/outbox", headers={"X-Dev-Outbox-Key": secret_val})
        ).status_code == 200
        assert (
            await docker_client.get("/api/v1/dev/outbox", headers={"X-Dev-Outbox-Key": "spoofed"})
        ).status_code == 403

    # 3. Untrusted Docker IP, link-local IMDS, or external IP CANNOT bypass via headers
    cfg_with_link_local = _build_settings(
        app_env="development",
        email_provider="console",
        dev_outbox_proxy_secret=secret_val,
        dev_outbox_trusted_cidrs=["169.254.0.0/16", "172.16.0.0/12"],
    )
    app_imds = create_app(cfg_with_link_local)
    for untrusted_ip in ("192.168.100.50", "203.0.113.10", "169.254.169.254"):
        async with AsyncClient(
            transport=ASGITransport(app=app_imds, client=(untrusted_ip, 51002)),
            base_url="http://test",
        ) as remote_client:
            spoof = await remote_client.get(
                "/api/v1/dev/outbox",
                headers={
                    "X-Forwarded-For": "127.0.0.1",
                    "X-Real-IP": "127.0.0.1",
                    "Forwarded": "for=127.0.0.1",
                    "X-Dev-Outbox-Key": secret_val,
                },
            )
            assert spoof.status_code == 403

    # 4. Cross-origin Origin rejected on loopback; IPv4-mapped ::ffff:127.0.0.1 is allowed
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("::ffff:127.0.0.1", 51003)),
        base_url="http://test",
    ) as mapped_client:
        assert (
            await mapped_client.get(
                "/api/v1/dev/outbox",
                headers={"X-Dev-Outbox-Key": secret_val, "Origin": "https://evil.example.com"},
            )
        ).status_code == 403
        assert (
            await mapped_client.get(
                "/api/v1/dev/outbox",
                headers={"X-Dev-Outbox-Key": secret_val, "Origin": "http://localhost:3000"},
            )
        ).status_code == 200


async def test_dev_outbox_capture_200_limit_detail_and_clear(client: AsyncClient) -> None:
    get_dev_outbox().clear()

    # Bounded capacity: 205 messages keeps latest 200 in memory
    provider = ConsoleEmailProvider()
    for idx in range(205):
        await provider.send_password_reset(
            f"cap-{idx}@example.com", f"http://localhost:3000/reset-password?token=t{idx}"
        )
    assert len(provider.outbox) == 200
    assert provider.outbox[0].to == "cap-5@example.com"
    assert provider.outbox[-1].to == "cap-204@example.com"

    # Signed-out password reset captures rich plain-text + HTML message via live API
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "outbox-user@example.com",
            "full_name": "Outbox User",
            "password": "Password123!",
        },
    )
    await client.post("/api/v1/auth/logout")
    reset_res = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "outbox-user@example.com"},
    )
    assert reset_res.status_code == 200

    # List & inspect while signed out (test client uses loopback '127.0.0.1')
    list_res = await client.get("/api/v1/dev/outbox")
    assert list_res.status_code == 200
    body = list_res.json()
    assert body["total"] == 1
    assert body["max_capacity"] == 200
    summary = body["items"][0]
    assert summary["to"] == "outbox-user@example.com"
    assert summary["kind"] == "password_reset"
    assert "/reset-password?token=" in summary["action_url"]

    detail_res = await client.get(f"/api/v1/dev/outbox/{summary['id']}")
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert "Reset link:" in detail["body"]
    assert "<html" in (detail["html_body"] or "")
    assert "DocuCentral" in (detail["html_body"] or "")

    # Clear outbox (requires CSRF header; signed-out allowed on localhost)
    assert (
        await client.delete("/api/v1/dev/outbox", headers={"X-Requested-With": ""})
    ).status_code == 403
    clr_res = await client.delete(
        "/api/v1/dev/outbox", headers={"X-Requested-With": "XMLHttpRequest"}
    )
    assert clr_res.status_code == 200
    assert clr_res.json()["cleared"] == 1
    assert (await client.get("/api/v1/dev/outbox")).json()["total"] == 0
    assert (await client.get(f"/api/v1/dev/outbox/{summary['id']}")).status_code == 404


def test_compose_dev_ports_bound_to_loopback() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    dev_compose = yaml.safe_load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc in ("db", "backend", "frontend"):
        ports = dev_compose["services"][svc]["ports"]
        assert ports, f"{svc} must declare local dev ports"
        for mapping in ports:
            assert str(mapping).startswith("127.0.0.1:"), (
                f"{svc} port {mapping!r} must bind 127.0.0.1"
            )
