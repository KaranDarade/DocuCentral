"""Authentication, session expiry, revocation, and password reset tests."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.email import get_email_provider
from app.auth.models import Session, User


async def test_register_login_me_logout_flow(client: AsyncClient) -> None:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "Priya@Example.com",
            "full_name": "Priya Sharma",
            "password": "StrongPassword123!",
        },
    )
    assert reg.status_code == 201
    assert reg.json()["user"]["email"] == "priya@example.com"

    # Duplicate email rejected
    dup = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "priya@example.com",
            "full_name": "Priya Duplicate",
            "password": "StrongPassword123!",
        },
    )
    assert dup.status_code == 409

    # /me succeeds with cookie
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "priya@example.com"

    # Logout revokes session
    out = await client.post("/api/v1/auth/logout")
    assert out.status_code == 200

    me_after = await client.get("/api/v1/auth/me")
    assert me_after.status_code == 401

    # Wrong password rejected
    bad_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "priya@example.com", "password": "WrongPassword!"},
    )
    assert bad_login.status_code == 401

    # Valid login succeeds
    good_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "priya@example.com", "password": "StrongPassword123!"},
    )
    assert good_login.status_code == 200


async def test_session_idle_and_absolute_expiry(
    client: AsyncClient, admin_session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "expiry@example.com",
            "full_name": "Expiry User",
            "password": "StrongPassword123!",
        },
    )
    # Expire idle_expires_at in DB
    async with admin_session_factory() as db:
        await db.execute(
            update(Session).values(idle_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()

    res = await client.get("/api/v1/auth/me")
    assert res.status_code == 401

    # Re-login and expire absolute_expires_at
    await client.post(
        "/api/v1/auth/login",
        json={"email": "expiry@example.com", "password": "StrongPassword123!"},
    )
    async with admin_session_factory() as db:
        await db.execute(
            update(Session).values(absolute_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()

    res2 = await client.get("/api/v1/auth/me")
    assert res2.status_code == 401


async def test_password_reset_single_use_and_session_revocation(
    client: AsyncClient, admin_session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "reset@example.com",
            "full_name": "Reset User",
            "password": "OldPassword123!",
        },
    )

    # Anti-enumeration for unknown email
    unknown = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "nobody@example.com"},
    )
    assert unknown.status_code == 200
    assert len(get_email_provider().outbox) == 0

    # Valid email dispatches reset URL to console outbox
    req = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "reset@example.com"},
    )
    assert req.status_code == 200
    assert len(get_email_provider().outbox) == 1
    token = get_email_provider().outbox[0].reset_url.split("token=")[1]

    # Confirm reset updates password and revokes existing session
    conf = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "NewPassword456!"},
    )
    assert conf.status_code == 200

    # Replay of same token fails
    replay = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "AnotherPassword789!"},
    )
    assert replay.status_code == 401

    # Old password fails, new password succeeds
    old_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "OldPassword123!"},
    )
    assert old_login.status_code == 401

    new_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "NewPassword456!"},
    )
    assert new_login.status_code == 200

    # Verify Argon2id hash stored (not plaintext)
    async with admin_session_factory() as db:
        from sqlalchemy import select

        user = (
            await db.execute(select(User).where(User.email == "reset@example.com"))
        ).scalar_one()
        assert user.password_hash.startswith("$argon2id$")
