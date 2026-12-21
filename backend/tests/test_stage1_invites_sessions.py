"""Stage 0 & 1 tests: bounded rate limit, profile/sessions/password, org invites, reconciler."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.email import get_dev_outbox
from app.core.config import Settings
from app.core.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.processing.reaper import (
    reconcile_expired_upload_intents,
    run_reaper_cycle,
    run_retention_cleanup,
)
from app.processing.worker import JobWorker


def test_rate_limiter_bounded_bucket_eviction() -> None:
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60, max_buckets=3)
    limiter.check("k1")
    limiter.check("k2")
    limiter.check("k3")
    limiter.check("k4")
    assert limiter.bucket_count() <= 3


def _make_mock_request(
    *,
    client_host: str | None,
    headers: dict[str, str] | None = None,
) -> object:
    from starlette.requests import Request

    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/login",
        "headers": raw_headers,
        "client": (client_host, 12345) if client_host is not None else None,
    }
    return Request(scope)


def test_extract_client_ip_prefers_caddy_real_ip_and_rejects_spoofed_xff() -> None:
    caddy_settings = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        trust_proxy_headers=True,
        trusted_proxy_cidrs=["172.30.0.2/32"],
    )
    # 1. Single-Caddy path: X-Real-IP overwrites remote host; spoofed leftmost XFF must be ignored
    req_caddy = _make_mock_request(
        client_host="172.30.0.2",
        headers={
            "X-Forwarded-For": "203.0.113.1, 198.51.100.77",
            "X-Real-IP": "198.51.100.77",
        },
    )
    assert extract_client_ip(req_caddy, caddy_settings) == "198.51.100.77"  # type: ignore[arg-type]

    # 2. Without X-Real-IP, walk X-Forwarded-For right-to-left skipping trusted proxy hops
    req_xff_only = _make_mock_request(
        client_host="172.30.0.2",
        headers={"X-Forwarded-For": "203.0.113.1, 198.51.100.77, 172.30.0.2"},
    )
    assert extract_client_ip(req_xff_only, caddy_settings) == "198.51.100.77"  # type: ignore[arg-type]

    # 3. Non-proxy app container on the same Docker subnet cannot spoof headers
    req_sibling_app = _make_mock_request(
        client_host="172.30.0.3",
        headers={"X-Real-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"},
    )
    assert extract_client_ip(req_sibling_app, caddy_settings) == "172.30.0.3"  # type: ignore[arg-type]

    # 4. Default trusted_proxy_cidrs trusts loopback only (RFC1918/ULA/link-local untrusted)
    default_trusted_settings = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        trust_proxy_headers=True,
    )
    for non_proxy_peer in ("172.18.0.5", "10.0.0.5", "192.168.1.10", "fd00::1", "fe80::1"):
        req_app = _make_mock_request(
            client_host=non_proxy_peer,
            headers={"X-Real-IP": "198.51.100.9", "X-Forwarded-For": "198.51.100.9"},
        )
        assert extract_client_ip(req_app, default_trusted_settings) == non_proxy_peer  # type: ignore[arg-type]

    # 5. Direct untrusted public peer cannot spoof X-Real-IP or X-Forwarded-For
    req_untrusted_peer = _make_mock_request(
        client_host="198.51.100.55",
        headers={"X-Real-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"},
    )
    assert extract_client_ip(req_untrusted_peer, caddy_settings) == "198.51.100.55"  # type: ignore[arg-type]

    # 6. Garbage forwarded headers fall back to peer IP
    req_garbage = _make_mock_request(
        client_host="172.30.0.2",
        headers={"X-Real-IP": "not-an-ip", "X-Forwarded-For": "bad-hop"},
    )
    assert extract_client_ip(req_garbage, caddy_settings) == "172.30.0.2"  # type: ignore[arg-type]

    # 7. Proxy headers disabled: ignore all forwarded headers and handle missing client safely
    untrusted_settings = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        trust_proxy_headers=False,
    )
    assert extract_client_ip(req_caddy, untrusted_settings) == "172.30.0.2"  # type: ignore[arg-type]
    req_no_client = _make_mock_request(client_host=None, headers={"X-Real-IP": "1.2.3.4"})
    assert extract_client_ip(req_no_client, caddy_settings) == "unknown"  # type: ignore[arg-type]


async def test_auth_rate_limit_cannot_be_bypassed_by_rotating_spoofed_xff(
    client: AsyncClient,
) -> None:
    from httpx import ASGITransport

    from app.auth.router import auth_rate_limiter
    from app.core.config import get_settings

    transport = client._transport
    assert isinstance(transport, ASGITransport)
    fastapi_app = transport.app
    prev_override = fastapi_app.dependency_overrides.get(get_settings)  # type: ignore[attr-defined]
    base = prev_override() if prev_override is not None else get_settings()
    hardened = base.model_copy(
        update={
            "trust_proxy_headers": True,
            "auth_rate_limit_max_requests": 2,
            "auth_rate_limit_window_seconds": 60,
        }
    )
    fastapi_app.dependency_overrides[get_settings] = lambda: hardened  # type: ignore[attr-defined]
    auth_rate_limiter.reset()
    try:
        for idx in range(2):
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "missing@example.com", "password": "WrongPassword123!"},
                headers={
                    "X-Forwarded-For": f"203.0.113.{10 + idx}",
                    "X-Real-IP": "198.51.100.77",
                },
            )
            assert resp.status_code == 401

        blocked = await client.post(
            "/api/v1/auth/login",
            json={"email": "missing@example.com", "password": "WrongPassword123!"},
            headers={
                "X-Forwarded-For": "203.0.113.99",
                "X-Real-IP": "198.51.100.77",
            },
        )
        assert blocked.status_code == 429
    finally:
        if prev_override is not None:
            fastapi_app.dependency_overrides[get_settings] = prev_override  # type: ignore[attr-defined]
        else:
            fastapi_app.dependency_overrides.pop(get_settings, None)  # type: ignore[attr-defined]
        auth_rate_limiter.reset()


async def test_profile_change_password_and_session_management(client: AsyncClient) -> None:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "security@example.com",
            "full_name": "Sec User",
            "password": "OldPassword123!",
        },
    )
    assert reg.status_code == 201

    # Update profile
    upd = await client.patch("/api/v1/auth/me", json={"full_name": "Updated Sec User"})
    assert upd.status_code == 200
    assert upd.json()["user"]["full_name"] == "Updated Sec User"

    # List active sessions
    sessions_res = await client.get("/api/v1/auth/sessions")
    assert sessions_res.status_code == 200
    sessions = sessions_res.json()
    assert len(sessions) == 1
    assert sessions[0]["is_current"] is True

    # Change password with wrong current password fails
    bad = await client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "WrongPassword!", "new_password": "NewPassword123!"},
    )
    assert bad.status_code == 401

    # Change password with valid current password succeeds and keeps rotated session active
    ok = await client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "OldPassword123!", "new_password": "NewPassword123!"},
    )
    assert ok.status_code == 200
    assert (await client.get("/api/v1/auth/me")).status_code == 200


async def test_organization_invite_lifecycle_and_email_verification(client: AsyncClient) -> None:
    # Admin registers and creates org
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "admin-inv@example.com",
            "full_name": "Org Admin",
            "password": "Password12345!",
        },
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Invite Org"})
    assert org_res.status_code == 201
    org_id = org_res.json()["id"]

    # Create invite for invitee
    inv_res = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "Invitee@Example.com", "role": "reviewer"},
    )
    assert inv_res.status_code == 201
    invite_id = inv_res.json()["id"]
    assert inv_res.json()["email"] == "invitee@example.com"
    assert len(get_dev_outbox()) == 1
    raw_token = get_dev_outbox()[0].action_url.split("token=")[1]

    # Wrong user cannot accept invite
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "wrong-person@example.com",
            "full_name": "Wrong Person",
            "password": "Password12345!",
        },
    )
    wrong_accept = await client.post(
        "/api/v1/organizations/invites/accept",
        json={"token": raw_token},
    )
    assert wrong_accept.status_code == 403

    # Matching user previews and accepts invite cleanly
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "invitee@example.com",
            "full_name": "Invited Reviewer",
            "password": "Password12345!",
        },
    )
    preview = await client.get(f"/api/v1/organizations/invites/preview?token={raw_token}")
    assert preview.status_code == 200
    assert preview.json()["organization_name"] == "Invite Org"
    assert preview.json()["role"] == "reviewer"

    accept = await client.post(
        "/api/v1/organizations/invites/accept",
        json={"token": raw_token},
    )
    assert accept.status_code == 200
    assert accept.json()["role"] == "reviewer"
    assert (await client.get("/api/v1/auth/me")).json()["active_organization_id"] == org_id

    # Admin still sees accepted invite cleanly (and cannot revoke accepted invite)
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "admin-inv@example.com", "password": "Password12345!"},
    )
    revoke_accepted = await client.delete(
        f"/api/v1/organizations/current/invites/{invite_id}",
        headers={"X-Organization-Id": org_id},
    )
    assert revoke_accepted.status_code == 409


async def test_reaper_dead_job_syncs_tombstone_and_reconciles_upload_intents(
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    intent_id = uuid.uuid4()

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.organizations (id, name, slug) VALUES (:id, 'R Org', 'r-org')"
            ),
            {"id": str(org_id)},
        )
        await db.execute(
            text(
                "INSERT INTO public.job_idempotency_keys "
                "(organization_id, idempotency_key, document_id, job_type, status_snapshot) "
                "VALUES (:o, 'k-dead', :d, 'noop', 'running')"
            ),
            {"o": str(org_id), "d": str(doc_id)},
        )
        await db.execute(
            text(
                "INSERT INTO public.processing_jobs "
                "(organization_id, document_id, job_type, idempotency_key, status, "
                "attempts, max_attempts, lease_expires_at, locked_by) "
                "VALUES (:o, :d, 'noop', 'k-dead', 'running', 5, 5, :past, 'w-dead')"
            ),
            {"o": str(org_id), "d": str(doc_id), "past": datetime.now(UTC) - timedelta(minutes=2)},
        )
        await db.execute(
            text(
                "INSERT INTO public.upload_intents "
                "(intent_id, organization_id, document_id, storage_key, status, expires_at) "
                "VALUES (:iid, :o, :d, 'orgs/r/orphan.pdf', 'staging', :past)"
            ),
            {
                "iid": str(intent_id),
                "o": str(org_id),
                "d": str(doc_id),
                "past": datetime.now(UTC) - timedelta(minutes=10),
            },
        )
        await db.commit()

    deleted_keys: list[str] = []

    async def fake_delete(key: str) -> None:
        deleted_keys.append(key)

    async with worker_session_factory() as wdb:
        jobs_reaped, _ = await run_reaper_cycle(wdb)
        assert jobs_reaped == 1
        aborted = await reconcile_expired_upload_intents(
            wdb, worker_id="reconciler-1", delete_object=fake_delete
        )
        assert aborted == 1
        cleaned = await run_retention_cleanup(wdb, batch_size=50)
        assert cleaned == 0

    assert deleted_keys == ["orgs/r/orphan.pdf"]

    async with admin_session_factory() as db:
        snap = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE organization_id = :o AND idempotency_key = 'k-dead'"
                ),
                {"o": str(org_id)},
            )
        ).scalar_one()
        assert snap == "dead"

        intent_status = (
            await db.execute(
                text("SELECT status::text FROM public.upload_intents WHERE intent_id = :iid"),
                {"iid": str(intent_id)},
            )
        ).scalar_one()
        assert intent_status == "aborted"

    # Concurrent worker run_once claims > 1 job cleanly
    worker = JobWorker(
        worker_session_factory,
        worker_id="concurrent-w",
        max_concurrent_jobs=3,
    )
    async with admin_session_factory() as db:
        for i in range(2):
            await db.execute(
                text(
                    "INSERT INTO public.job_idempotency_keys "
                    "(organization_id, idempotency_key, document_id, job_type, status_snapshot) "
                    "VALUES (:o, :k, :d, 'noop', 'pending')"
                ),
                {"o": str(org_id), "k": f"batch-{i}", "d": str(doc_id)},
            )
            await db.execute(
                text(
                    "INSERT INTO public.processing_jobs "
                    "(organization_id, document_id, job_type, idempotency_key, status) "
                    "VALUES (:o, :d, 'noop', :k, 'pending')"
                ),
                {"o": str(org_id), "k": f"batch-{i}", "d": str(doc_id)},
            )
        await db.commit()

    processed = await worker.run_once(include_maintenance=False)
    assert processed == 2


def test_smtp_email_provider_renders_glass_document_html_branding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import smtplib

    from app.auth.email import SMTPEmailProvider
    from app.core.config import Settings

    sent_messages = []

    class _FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
            self.host = host
            self.port = port

        def __enter__(self) -> "_FakeSMTP":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def ehlo(self) -> None:
            return None

        def starttls(self, context: object = None) -> None:
            return None

        def send_message(self, msg: object) -> None:
            sent_messages.append(msg)

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    provider = SMTPEmailProvider(
        Settings(
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_from_email="no-reply@docucentral.local",
            smtp_use_tls=True,
        )
    )
    html_body = provider._render_html(
        heading="Invitation to join <script>alert(1)</script>",
        intro="You have been invited to DocuCentral.",
        cta_label="Accept Invitation",
        cta_url="https://app.example.com/accept?token=abc",
    )
    provider._send_sync(
        to_email="user@example.com",
        subject="You're invited to DocuCentral",
        body="Hello\nhttps://app.example.com/accept?token=abc",
        html_body=html_body,
    )

    assert len(sent_messages) == 1
    msg = sent_messages[0]
    html_part = msg.get_body(preferencelist=("html",))
    plain_part = msg.get_body(preferencelist=("plain",))
    assert plain_part is not None
    assert html_part is not None
    html_content = html_part.get_content()
    assert "<svg" in html_content
    assert "DocuCentral" in html_content
    assert "<script>" not in html_content
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_content


async def test_ipv4_mapped_ipv6_and_independent_rate_limits(client: AsyncClient) -> None:
    from httpx import ASGITransport

    from app.auth.router import auth_rate_limiter
    from app.core.config import get_settings

    caddy_settings = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        trust_proxy_headers=True,
        trusted_proxy_cidrs=["172.30.0.2/32"],
    )
    # Dual-stack IPv4-mapped IPv6 peer matches IPv4 proxy CIDR and normalizes client IP
    req_mapped_proxy = _make_mock_request(
        client_host="::ffff:172.30.0.2",
        headers={"X-Real-IP": "::ffff:198.51.100.42"},
    )
    assert extract_client_ip(req_mapped_proxy, caddy_settings) == "198.51.100.42"  # type: ignore[arg-type]

    req_mapped_untrusted = _make_mock_request(
        client_host="::ffff:198.51.100.99",
        headers={"X-Real-IP": "1.2.3.4"},
    )
    assert extract_client_ip(req_mapped_untrusted, caddy_settings) == "198.51.100.99"  # type: ignore[arg-type]

    transport = client._transport
    assert isinstance(transport, ASGITransport)
    fastapi_app = transport.app
    prev_override = fastapi_app.dependency_overrides.get(get_settings)  # type: ignore[attr-defined]
    base = prev_override() if prev_override is not None else get_settings()
    hardened = base.model_copy(
        update={
            "trust_proxy_headers": True,
            "trusted_proxy_cidrs": ["127.0.0.0/8", "172.30.0.2/32"],
            "auth_rate_limit_max_requests": 3,
            "auth_rate_limit_window_seconds": 60,
        }
    )
    fastapi_app.dependency_overrides[get_settings] = lambda: hardened  # type: ignore[attr-defined]
    auth_rate_limiter.reset()
    try:
        # 1. Single-IP password spraying across distinct emails triggers 429 & caps bucket growth
        for i in range(3):
            res = await client.post(
                "/api/v1/auth/login",
                json={"email": f"spray-{i}@example.com", "password": "WrongPassword123!"},
                headers={"X-Real-IP": "203.0.113.10"},
            )
            assert res.status_code == 401
        buckets_before = auth_rate_limiter.bucket_count()
        blocked_spray = await client.post(
            "/api/v1/auth/login",
            json={"email": "spray-new@example.com", "password": "WrongPassword123!"},
            headers={"X-Real-IP": "203.0.113.10"},
        )
        assert blocked_spray.status_code == 429
        assert auth_rate_limiter.bucket_count() == buckets_before

        # 2. Distributed IPs targeting one email triggers 429 on /login
        for i in range(3):
            res = await client.post(
                "/api/v1/auth/login",
                json={"email": "victim-login@example.com", "password": "WrongPassword123!"},
                headers={"X-Real-IP": f"198.51.100.{10 + i}"},
            )
            assert res.status_code == 401
        blocked_dist_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "victim-login@example.com", "password": "WrongPassword123!"},
            headers={"X-Real-IP": "198.51.100.99"},
        )
        assert blocked_dist_login.status_code == 429

        # 3. Distributed IPs targeting one email triggers 429 on /password-reset/request
        for i in range(3):
            res = await client.post(
                "/api/v1/auth/password-reset/request",
                json={"email": "victim-reset@example.com"},
                headers={"X-Real-IP": f"192.0.2.{10 + i}"},
            )
            assert res.status_code == 200
        blocked_dist_reset = await client.post(
            "/api/v1/auth/password-reset/request",
            json={"email": "victim-reset@example.com"},
            headers={"X-Real-IP": "192.0.2.99"},
        )
        assert blocked_dist_reset.status_code == 429

        # 4. /invites/preview throttling triggers 429
        for _ in range(3):
            preview = await client.get(
                "/api/v1/organizations/invites/preview?token=" + ("a" * 32),
                headers={"X-Real-IP": "203.0.113.55"},
            )
            assert preview.status_code == 404
        blocked_preview = await client.get(
            "/api/v1/organizations/invites/preview?token=" + ("a" * 32),
            headers={"X-Real-IP": "203.0.113.55"},
        )
        assert blocked_preview.status_code == 429

        # 5. /change-password throttling triggers 429
        auth_rate_limiter.reset()
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "cpw-throttle@example.com",
                "full_name": "Throttle User",
                "password": "OldPassword123!",
            },
            headers={"X-Real-IP": "203.0.113.70"},
        )
        assert reg.status_code == 201
        for _ in range(3):
            bad_cpw = await client.post(
                "/api/v1/auth/change-password",
                json={"current_password": "WrongPassword123!", "new_password": "NewPassword456!"},
                headers={"X-Real-IP": "203.0.113.70"},
            )
            assert bad_cpw.status_code == 401
        blocked_cpw = await client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "WrongPassword123!", "new_password": "NewPassword456!"},
            headers={"X-Real-IP": "203.0.113.70"},
        )
        assert blocked_cpw.status_code == 429
    finally:
        if prev_override is not None:
            fastapi_app.dependency_overrides[get_settings] = prev_override  # type: ignore[attr-defined]
        else:
            fastapi_app.dependency_overrides.pop(get_settings, None)  # type: ignore[attr-defined]
        auth_rate_limiter.reset()
