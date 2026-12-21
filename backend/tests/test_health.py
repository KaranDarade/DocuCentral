"""Health, middleware, CSRF, and error-handling tests."""

import asyncio
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from httpx import AsyncClient

import app.main as app_main
from app.core.config import Settings


async def test_health_and_ready(client: AsyncClient) -> None:
    res = await client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert "X-Request-ID" in res.headers
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Frame-Options"] == "DENY"

    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["database"] == "connected"


async def test_csrf_header_required_on_mutations(client: AsyncClient) -> None:
    res = await client.post(
        "/api/v1/auth/login",
        json={"email": "a@example.com", "password": "password1234"},
        headers={"X-Requested-With": ""},
    )
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "csrf_header_missing"


async def test_validation_error_structured_without_stack_trace(client: AsyncClient) -> None:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": "not-an-email", "full_name": "A", "password": "short"},
    )
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "validation_error"
    assert "request_id" in body["error"]


async def test_health_ready_db_timeout_returns_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_main, "_HEALTH_READY_TIMEOUT_SECONDS", 0.05)

    class _SlowSession:
        async def execute(self, _stmt: object) -> None:
            await asyncio.sleep(0.5)

    class _SlowDB:
        @asynccontextmanager
        async def session_factory(self) -> AsyncIterator[_SlowSession]:
            yield _SlowSession()

    original_db = client._transport.app.state.db  # type: ignore[attr-defined]
    client._transport.app.state.db = _SlowDB()  # type: ignore[attr-defined]
    try:
        res = await client.get("/health/ready")
    finally:
        client._transport.app.state.db = original_db  # type: ignore[attr-defined]

    assert res.status_code == 503
    assert res.json() == {"status": "unavailable", "database": "disconnected"}


def _deployed_test_settings(app_env: str = "production") -> Settings:
    return Settings(
        app_env=app_env,
        debug=False,
        secret_key=secrets.token_urlsafe(36),
        database_url=(
            f"postgresql+asyncpg://docucentral_app:{secrets.token_urlsafe(18)}@db:5432/docucentral"
        ),
        worker_database_url=(
            f"postgresql+asyncpg://docucentral_worker:{secrets.token_urlsafe(18)}@db:5432/docucentral"
        ),
        migrator_database_url=None,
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


async def test_docs_disabled_in_deployed_envs_and_hsts_enabled() -> None:
    dev_app = app_main.create_app(
        Settings(
            app_env="test",
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        )
    )
    async with AsyncClient(
        transport=httpx.ASGITransport(app=dev_app), base_url="http://testserver"
    ) as dev_client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            res = await dev_client.get(path)
            assert res.status_code == 200
        health = await dev_client.get("/health")
        assert "Strict-Transport-Security" not in health.headers

    for deployed_env in ("staging", "production"):
        prod_app = app_main.create_app(_deployed_test_settings(deployed_env))
        async with AsyncClient(
            transport=httpx.ASGITransport(app=prod_app), base_url="https://testserver"
        ) as prod_client:
            for path in ("/docs", "/redoc", "/openapi.json"):
                res = await prod_client.get(path)
                assert res.status_code == 404
            health = await prod_client.get("/health")
            assert health.status_code == 200
            assert (
                health.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
            )


async def test_request_id_sanitization_and_auth_no_store_headers(client: AsyncClient) -> None:
    valid_id = "req-123_abc.DEF"
    ok_res = await client.get("/health", headers={"X-Request-ID": valid_id})
    assert ok_res.status_code == 200
    assert ok_res.headers["X-Request-ID"] == valid_id
    assert "Cache-Control" not in ok_res.headers

    for bad_id in ("bad id with spaces", "x" * 65, "bad/slash"):
        sanitized = await client.get("/health", headers={"X-Request-ID": bad_id})
        returned_id = sanitized.headers["X-Request-ID"]
        assert returned_id != bad_id
        assert str(uuid.UUID(returned_id)) == returned_id

    auth_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "a@example.com", "password": "password1234"},
        headers={"X-Requested-With": ""},
    )
    assert auth_res.status_code == 403
    assert auth_res.headers["Cache-Control"] == "no-store"


async def test_max_body_size_middleware_enforces_api_and_upload_limits(
    client: AsyncClient,
) -> None:
    app = app_main.create_app(
        Settings(
            app_env="test",
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
            max_upload_size_bytes=2 * 1024 * 1024,
        )
    )
    app.state.db = client._transport.app.state.db  # type: ignore[attr-defined]
    async with AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as test_client:
        # 1. Explicit oversized Content-Length on ordinary API route -> 413 with security headers
        declared_big = await test_client.post(
            "/api/v1/auth/login",
            content=b"{}",
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/json",
                "Content-Length": str(2 * 1024 * 1024),
            },
        )
        assert declared_big.status_code == 413
        assert declared_big.json()["error"]["code"] == "payload_too_large"
        assert declared_big.headers["X-Frame-Options"] == "DENY"
        assert declared_big.headers["Cache-Control"] == "no-store"

        # 2. Malformed Content-Length -> 400 invalid_content_length
        malformed_len = await test_client.post(
            "/api/v1/auth/login",
            content=b"{}",
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/json",
                "Content-Length": "abc",
            },
        )
        assert malformed_len.status_code == 400
        assert malformed_len.json()["error"]["code"] == "invalid_content_length"

        # 3. Chunked / un-declared body exceeding 1 MiB on ordinary API route -> 413
        async def chunked_over_1mib() -> AsyncIterator[bytes]:
            for _ in range(12):
                yield b"a" * (100 * 1024)

        streamed_big = await test_client.post(
            "/api/v1/auth/login",
            content=chunked_over_1mib(),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/json",
            },
        )
        assert streamed_big.status_code == 413
        assert streamed_big.json()["error"]["code"] == "payload_too_large"

        # 4. Document upload endpoint allows >1 MiB up to max_upload_size_bytes + 1 MiB overhead
        async def chunked_multipart_within_cap() -> AsyncIterator[bytes]:
            yield (
                b"--bound\r\n"
                b'Content-Disposition: form-data; name="file"; filename="test.pdf"\r\n'
                b"Content-Type: application/pdf\r\n\r\n%PDF-1.4\n"
            )
            for _ in range(15):
                yield b"b" * (100 * 1024)
            yield b"\r\n--bound--\r\n"

        allowed_upload = await test_client.post(
            "/api/v1/documents",
            content=chunked_multipart_within_cap(),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "multipart/form-data; boundary=bound",
            },
        )
        # Passed body-size middleware into auth/handler (401 unauthenticated, not 413)
        assert allowed_upload.status_code == 401

        # 5. Document upload chunked body exceeding max_upload_size_bytes + 1 MiB -> 413 pre-auth
        async def chunked_multipart_over_cap() -> AsyncIterator[bytes]:
            yield (
                b"--bound\r\n"
                b'Content-Disposition: form-data; name="file"; filename="huge.pdf"\r\n'
                b"Content-Type: application/pdf\r\n\r\n%PDF-1.4\n"
            )
            for _ in range(34):
                yield b"c" * (100 * 1024)
            yield b"\r\n--bound--\r\n"

        blocked_upload = await test_client.post(
            "/api/v1/documents",
            content=chunked_multipart_over_cap(),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "multipart/form-data; boundary=bound",
            },
        )
        assert blocked_upload.status_code == 413
        assert blocked_upload.json()["error"]["code"] == "payload_too_large"
