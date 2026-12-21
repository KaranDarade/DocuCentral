"""Password reset, SMTP STARTTLS/auth, failure handling, and notification tests."""

from __future__ import annotations

import ssl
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


async def test_smtp_starttls_context_implicit_ssl_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time

    import app.auth.email as email_mod

    observed_starttls_contexts: list[ssl.SSLContext | None] = []
    sent_messages: list[object] = []

    smtp_instance = MagicMock()
    smtp_instance.__enter__ = MagicMock(return_value=smtp_instance)
    smtp_instance.__exit__ = MagicMock(return_value=False)
    smtp_instance.starttls = MagicMock(
        side_effect=lambda *, context=None: observed_starttls_contexts.append(context)
    )
    smtp_instance.send_message = MagicMock(side_effect=lambda msg: sent_messages.append(msg))
    monkeypatch.setattr("smtplib.SMTP", MagicMock(return_value=smtp_instance))

    cfg_starttls = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url="postgresql+asyncpg://u:p@localhost:5432/db",
        email_provider="smtp",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_use_tls=True,
    )
    await SMTPEmailProvider(cfg_starttls).send_password_changed("user@example.com")
    assert len(observed_starttls_contexts) == 1
    ctx = observed_starttls_contexts[0]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True

    # Port 465 uses smtplib.SMTP_SSL (implicit TLS) with verified SSLContext and no starttls()
    ssl_kwargs: list[dict[str, object]] = []
    ssl_instance = MagicMock()
    ssl_instance.__enter__ = MagicMock(return_value=ssl_instance)
    ssl_instance.__exit__ = MagicMock(return_value=False)
    ssl_instance.send_message = MagicMock(side_effect=lambda msg: sent_messages.append(msg))

    def _fake_smtp_ssl(host: str, port: int, *, timeout: int, context: ssl.SSLContext) -> MagicMock:
        ssl_kwargs.append({"host": host, "port": port, "timeout": timeout, "context": context})
        return ssl_instance

    monkeypatch.setattr("smtplib.SMTP_SSL", _fake_smtp_ssl)
    cfg_implicit = cfg_starttls.model_copy(update={"smtp_port": 465})
    await SMTPEmailProvider(cfg_implicit).send_password_changed("user@example.com")
    assert len(ssl_kwargs) == 1
    assert ssl_kwargs[0]["port"] == 465
    assert ssl_kwargs[0]["timeout"] == 15
    ssl_ctx = ssl_kwargs[0]["context"]
    assert isinstance(ssl_ctx, ssl.SSLContext)
    assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED
    assert ssl_ctx.check_hostname is True
    ssl_instance.starttls.assert_not_called()
    assert len(sent_messages) == 2

    # Stalled SMTP thread triggers bounded asyncio.wait_for timeout cleanly
    monkeypatch.setattr(email_mod, "_SMTP_ASYNC_WAIT_SECONDS", 0.05)

    def _slow_sync(*_args: object, **_kwargs: object) -> None:
        time.sleep(0.25)

    slow_provider = SMTPEmailProvider(cfg_starttls)
    monkeypatch.setattr(slow_provider, "_send_sync", _slow_sync)
    with pytest.raises(asyncio.TimeoutError):
        await slow_provider.send_password_changed("user@example.com")


async def test_disabled_user_cannot_complete_password_reset_confirm(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from sqlalchemy import select

    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "disabled-confirm@example.com",
            "full_name": "Disabled Confirm",
            "password": "OriginalPassword123!",
        },
    )
    assert reg.status_code == 201

    provider = ConsoleEmailProvider()
    async with admin_session_factory() as db:
        svc = AuthService(get_test_settings(), email_provider=provider)
        await svc.request_password_reset(db, "disabled-confirm@example.com")
        original_hash = (
            await db.execute(
                select(User.password_hash).where(User.email == "disabled-confirm@example.com")
            )
        ).scalar_one()
        await db.execute(
            update(User).where(User.email == "disabled-confirm@example.com").values(is_active=False)
        )
        await db.commit()

    raw_token = provider.outbox[0].reset_url.split("token=")[-1]
    confirm_res = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": raw_token, "new_password": "HijackedPassword123!"},
    )
    assert confirm_res.status_code == 401

    async with admin_session_factory() as db:
        current_hash = (
            await db.execute(
                select(User.password_hash).where(User.email == "disabled-confirm@example.com")
            )
        ).scalar_one()
        assert current_hash == original_hash


async def test_concurrent_password_reset_request_and_confirm_no_deadlock(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from sqlalchemy import func, select, text

    from app.auth.repository import AuthRepository
    from app.core.exceptions import AuthenticationError

    transport = client._transport  # type: ignore[attr-defined]
    session_factory = transport.app.state.db.session_factory  # type: ignore[attr-defined]

    async def _wait_for_tuple_or_tx_waiter() -> None:
        for _ in range(200):
            async with admin_session_factory() as check_db:
                waiters = int(
                    (
                        await check_db.execute(
                            text(
                                "SELECT COUNT(*) FROM pg_locks "
                                "WHERE NOT granted AND locktype IN ('transactionid', 'tuple')"
                            )
                        )
                    ).scalar_one()
                )
            if waiters >= 1:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("Timed out waiting for PostgreSQL row lock contention")

    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "reset-lock-race@example.com",
            "full_name": "Reset Lock Race",
            "password": "InitialPassword123!",
        },
    )
    assert reg.status_code == 201

    provider = ConsoleEmailProvider()
    svc = AuthService(get_test_settings(), email_provider=provider)
    async with session_factory() as db:
        await svc.request_password_reset(db, "reset-lock-race@example.com")
    token_1 = provider.outbox[-1].reset_url.split("token=")[-1]

    # Outcome 1: request_password_reset acquires User FOR UPDATE first; confirm_password_reset
    # blocks on PostgreSQL User row lock, then sees token_1 invalidated and raises 401.
    req_holding_user = asyncio.Event()
    orig_invalidate = AuthRepository.invalidate_unused_reset_tokens
    orig_get_uid = AuthRepository.get_user_id_by_reset_token_hash

    async def _spy_get_uid(session: AsyncSession, token_hash: str) -> object:
        res = await orig_get_uid(session, token_hash)
        await req_holding_user.wait()
        return res

    async def _spy_invalidate(session: AsyncSession, uid: object) -> None:
        req_holding_user.set()
        await _wait_for_tuple_or_tx_waiter()
        await orig_invalidate(session, uid)  # type: ignore[arg-type]

    async def _run_req1() -> None:
        async with session_factory() as req_db:
            await svc.request_password_reset(req_db, "reset-lock-race@example.com")

    async def _run_conf1() -> str:
        async with session_factory() as conf_db:
            try:
                await svc.confirm_password_reset(
                    conf_db, raw_token=token_1, new_password="ShouldFailPassword123!"
                )
                return "ok"
            except AuthenticationError:
                await conf_db.rollback()
                return "rejected"

    with monkeypatch.context() as mp:
        mp.setattr(AuthRepository, "get_user_id_by_reset_token_hash", _spy_get_uid)
        mp.setattr(AuthRepository, "invalidate_unused_reset_tokens", _spy_invalidate)
        _, conf1_outcome = await asyncio.gather(_run_req1(), _run_conf1())
    assert conf1_outcome == "rejected"
    token_2 = provider.outbox[-1].reset_url.split("token=")[-1]
    assert token_2 != token_1

    # Outcome 2: confirm_password_reset (with token_2) acquires User FOR UPDATE first;
    # request_password_reset blocks on User row lock, then issues a fresh valid token_3.
    conf_locked_user = asyncio.Event()
    orig_consume = AuthRepository.consume_reset_token

    async def _spy_consume(session: AsyncSession, token_hash: str) -> object:
        res = await orig_consume(session, token_hash)
        conf_locked_user.set()
        await _wait_for_tuple_or_tx_waiter()
        return res

    async def _run_conf2() -> None:
        async with session_factory() as conf_db:
            await svc.confirm_password_reset(
                conf_db, raw_token=token_2, new_password="ConfirmedPassword456!"
            )

    async def _run_req2() -> None:
        await conf_locked_user.wait()
        async with session_factory() as req_db:
            await svc.request_password_reset(req_db, "reset-lock-race@example.com")

    with monkeypatch.context() as mp:
        mp.setattr(AuthRepository, "consume_reset_token", _spy_consume)
        await asyncio.gather(_run_conf2(), _run_req2())
    token_3 = provider.outbox[-1].reset_url.split("token=")[-1]
    assert token_3 != token_2

    # token_2 cannot be replayed; token_3 issued afterward is valid and single-use
    async with session_factory() as db:
        with pytest.raises(AuthenticationError):
            await svc.confirm_password_reset(
                db, raw_token=token_2, new_password="ReplayShouldFail123!"
            )
    async with session_factory() as db:
        await svc.confirm_password_reset(db, raw_token=token_3, new_password="FinalPassword789!")
    async with session_factory() as db:
        with pytest.raises(AuthenticationError):
            await svc.confirm_password_reset(
                db, raw_token=token_3, new_password="Replay3ShouldFail123!"
            )

    # Outcome 3: Repeated Barrier(2) concurrent races complete with zero deadlocks
    for round_idx in range(3):
        async with session_factory() as db:
            await svc.request_password_reset(db, "reset-lock-race@example.com")
        tok_r = provider.outbox[-1].reset_url.split("token=")[-1]
        barrier = asyncio.Barrier(2)

        async def _barrier_req(b: asyncio.Barrier = barrier) -> None:
            await b.wait()
            async with session_factory() as req_db:
                await svc.request_password_reset(req_db, "reset-lock-race@example.com")

        async def _barrier_conf(
            tok: str = tok_r, idx: int = round_idx, b: asyncio.Barrier = barrier
        ) -> str:
            await b.wait()
            async with session_factory() as conf_db:
                try:
                    await svc.confirm_password_reset(
                        conf_db, raw_token=tok, new_password=f"BarrierPass{idx}123!"
                    )
                    return "confirmed"
                except AuthenticationError:
                    await conf_db.rollback()
                    return "invalidated"

        _, b_conf = await asyncio.gather(_barrier_req(), _barrier_conf())
        assert b_conf in {"confirmed", "invalidated"}

    async with admin_session_factory() as db:
        unused_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(PasswordResetToken)
                    .where(PasswordResetToken.used_at.is_(None))
                )
            ).scalar_one()
        )
        assert unused_count <= 1
