"""Password reset, SMTP STARTTLS/auth, failure handling, and notification tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.email import ConsoleEmailProvider, SMTPEmailProvider, mask_email
from app.auth.models import PasswordResetToken, User
from app.auth.service import AuthService
from app.core.config import Settings
from tests.conftest import get_test_settings


def test_mask_email_and_smtp_config_validation() -> None:
    assert mask_email("alice@example.com") == "a***@example.com"
    assert mask_email("invalid") == "***"

    with pytest.raises(ValueError, match="SMTP_HOST"):
        Settings(
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            database_url="postgresql+asyncpg://u:p@localhost:5432/db",
            email_provider="smtp",
            smtp_host="",
        )


async def test_smtp_provider_starttls_auth_and_password_changed_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_messages: list[object] = []
    smtp_instance = MagicMock()
    smtp_instance.__enter__ = MagicMock(return_value=smtp_instance)
    smtp_instance.__exit__ = MagicMock(return_value=False)
    smtp_instance.send_message = MagicMock(side_effect=lambda msg: sent_messages.append(msg))

    smtp_cls = MagicMock(return_value=smtp_instance)
    monkeypatch.setattr("smtplib.SMTP", smtp_cls)

    cfg = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url="postgresql+asyncpg://u:p@localhost:5432/db",
        email_provider="smtp",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="mailer@example.com",
        smtp_password="super-secret-smtp-password",
        smtp_from_email="noreply@example.com",
        smtp_use_tls=True,
    )
    provider = SMTPEmailProvider(cfg)
    await provider.send_password_reset(
        "user@example.com",
        "https://app.example.com/reset-password?token=raw-tok-123",
        ttl_minutes=20,
    )
    await provider.send_password_changed("user@example.com")

    smtp_cls.assert_called_with("smtp.example.com", 587, timeout=15)
    assert smtp_instance.starttls.call_count == 2
    assert smtp_instance.login.call_count == 2
    assert len(sent_messages) == 2

    reset_msg = sent_messages[0]
    assert "20 minutes" in str(reset_msg)
    assert "raw-tok-123" in str(reset_msg)

    changed_msg = sent_messages[1]
    assert "password was changed" in str(changed_msg).lower()
    assert "raw-tok-123" not in str(changed_msg)


async def test_password_reset_full_lifecycle_notifications_and_no_secret_logs(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "reset-flow@example.com",
            "full_name": "Reset Flow",
            "password": "OldPassword123!",
        },
    )

    provider = ConsoleEmailProvider()
    async with admin_session_factory() as db:
        svc = AuthService(get_test_settings(), email_provider=provider)
        await svc.request_password_reset(db, "reset-flow@example.com")
        await svc.request_password_reset(db, "unknown-user@example.com")

    # Only existing active account receives email; earlier token invalidated if requested again
    assert len(provider.outbox) == 1
    first_url = provider.outbox[0].reset_url
    assert "20 minutes" in provider.outbox[0].body
    token = first_url.split("token=")[-1]

    # Confirm password reset
    confirm = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "NewPassword123!"},
    )
    assert confirm.status_code == 200

    # Token is single-use
    reuse = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "AnotherPassword123!"},
    )
    assert reuse.status_code == 401

    # Old password rejected, new password accepted
    old_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset-flow@example.com", "password": "OldPassword123!"},
    )
    assert old_login.status_code == 401

    new_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset-flow@example.com", "password": "NewPassword123!"},
    )
    assert new_login.status_code == 200

    # Verify logs never contain raw email, token, or password
    log_text = capsys.readouterr().out
    assert token not in log_text
    assert "NewPassword123!" not in log_text
    assert "reset-flow@example.com" not in log_text
    assert "r***@example.com" in log_text


async def test_password_reset_request_anti_enumeration_and_expired_token(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "active-reset@example.com",
            "full_name": "Active Reset",
            "password": "Password123!",
        },
    )
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "inactive-reset@example.com",
            "full_name": "Inactive Reset",
            "password": "Password123!",
        },
    )
    async with admin_session_factory() as db:
        await db.execute(
            update(User).where(User.email == "inactive-reset@example.com").values(is_active=False)
        )
        await db.commit()

    expected_body = {
        "message": "If an account with that email exists, a password reset link has been sent."
    }

    # 1. Existing active account
    r1 = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "active-reset@example.com"},
    )
    assert r1.status_code == 200
    assert r1.json() == expected_body

    # 2. Non-existing account
    r2 = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "does-not-exist@example.com"},
    )
    assert r2.status_code == 200
    assert r2.json() == expected_body

    # 3. Inactive account
    r3 = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "inactive-reset@example.com"},
    )
    assert r3.status_code == 200
    assert r3.json() == expected_body

    # 4. Existing active account when SMTP delivery fails
    failing_provider = MagicMock()
    failing_provider.send_password_reset = MagicMock(side_effect=OSError("SMTP unreachable"))
    monkeypatch.setattr("app.auth.service.get_email_provider", lambda _cfg: failing_provider)

    r4 = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "active-reset@example.com"},
    )
    assert r4.status_code == 200
    assert r4.json() == expected_body
    captured_out = capsys.readouterr().out
    assert "password_reset_email_failed" in captured_out
    assert "a***@example.com" in captured_out
    assert "active-reset@example.com" not in captured_out

    # Expired token rejected
    provider = ConsoleEmailProvider()
    async with admin_session_factory() as db:
        svc = AuthService(get_test_settings(), email_provider=provider)
        await svc.request_password_reset(db, "active-reset@example.com")
        await db.execute(
            update(PasswordResetToken).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()
    expired_token = provider.outbox[0].reset_url.split("token=")[-1]
    res = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": expired_token, "new_password": "NewPassword123!"},
    )
    assert res.status_code == 401
