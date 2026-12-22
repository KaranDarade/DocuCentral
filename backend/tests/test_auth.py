"""Authentication, session expiry, revocation, and password reset tests."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.email import get_dev_outbox
from app.auth.models import Session, User
from app.auth.service import AuthService
from app.core.config import get_settings
from app.core.database import set_tenant_context
from app.core.exceptions import NotFoundError
from app.core.security import verify_password
from app.organizations.service import OrganizationService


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

    # Valid login succeeds with a browser-session cookie (no persistent Max-Age/Expires)
    good_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "priya@example.com", "password": "StrongPassword123!"},
    )
    assert good_login.status_code == 200
    cookie_headers = [v for k, v in good_login.headers.multi_items() if k.lower() == "set-cookie"]
    session_cookies = [h for h in cookie_headers if "docucentral_session=" in h]
    assert len(session_cookies) == 1
    assert "httponly" in session_cookies[0].lower()
    assert "max-age=" not in session_cookies[0].lower()
    assert "expires=" not in session_cookies[0].lower()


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
    assert len(get_dev_outbox()) == 0

    # Valid email dispatches reset URL to console outbox
    req = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "reset@example.com"},
    )
    assert req.status_code == 200
    assert len(get_dev_outbox()) == 1
    token = get_dev_outbox()[0].reset_url.split("token=")[1]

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


async def test_disabled_user_session_revocation_commits_before_denial(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "disable-revokes@example.com",
            "full_name": "Disabled Session",
            "password": "StrongPassword123!",
        },
    )
    user_agent = "Mozilla/5.0 " + ("X" * 1024)
    transport = client._transport
    assert isinstance(transport, ASGITransport)
    async with AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"X-Requested-With": "XMLHttpRequest", "User-Agent": user_agent},
    ) as second_client:
        login2 = await second_client.post(
            "/api/v1/auth/login",
            json={"email": "disable-revokes@example.com", "password": "StrongPassword123!"},
        )
        assert login2.status_code == 200

        async with admin_session_factory() as db:
            uid = (
                await db.execute(select(User.id).where(User.email == "disable-revokes@example.com"))
            ).scalar_one()
            sess_count_before = int(
                (
                    await db.execute(
                        select(func.count()).select_from(Session).where(Session.user_id == uid)
                    )
                ).scalar_one()
            )
            assert sess_count_before == 2
            await db.execute(update(User).where(User.id == uid).values(is_active=False))
            await db.commit()

        me_disabled = await client.get("/api/v1/auth/me")
        assert me_disabled.status_code == 401

        # Verify revocation persisted (not rolled back) and survives re-activation
        async with admin_session_factory() as db:
            sess_count_after = int(
                (
                    await db.execute(
                        select(func.count()).select_from(Session).where(Session.user_id == uid)
                    )
                ).scalar_one()
            )
            assert sess_count_after == 0
            await db.execute(update(User).where(User.id == uid).values(is_active=True))
            await db.commit()

        assert (await client.get("/api/v1/auth/me")).status_code == 401
        assert (await second_client.get("/api/v1/auth/me")).status_code == 401


async def test_concurrent_register_switch_org_change_password_and_input_validation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # 1. Malformed Argon2 hash fails closed with False instead of crashing
    assert verify_password("any-password", "not-a-valid-argon2-hash") is False

    # 2. Validation rejects whitespace-only & control characters cleanly (422)
    for bad_name in ("   ", "Bad\nName", "Bad\rName", "Null\x00Name"):
        bad_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "bad-name@example.com",
                "full_name": bad_name,
                "password": "StrongPassword123!",
            },
        )
        assert bad_reg.status_code == 422

    # 3. Concurrent /register with same email -> (201, 409) without HTTP 500
    transport = client._transport
    assert isinstance(transport, ASGITransport)
    async with (
        AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest", "User-Agent": "A" * 1024},
        ) as c1,
        AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest", "User-Agent": "B" * 1024},
        ) as c2,
    ):
        reg_payload = {
            "email": "race-user@example.com",
            "full_name": "  Race User  ",
            "password": "StrongPassword123!",
        }
        r_a, r_b = await asyncio.gather(
            c1.post("/api/v1/auth/register", json=reg_payload),
            c2.post("/api/v1/auth/register", json=reg_payload),
        )
        assert sorted([r_a.status_code, r_b.status_code]) == [201, 409]
        winner = c1 if r_a.status_code == 201 else c2

        # Verify User-Agent truncated cleanly to <= 512 chars
        sessions_res = await winner.get("/api/v1/auth/sessions")
        assert sessions_res.status_code == 200
        assert len(sessions_res.json()[0]["user_agent"]) == 512

        org1 = (await winner.post("/api/v1/organizations", json={"name": "Race Org One"})).json()
        org2 = (await winner.post("/api/v1/organizations", json={"name": "Race Org Two"})).json()

        # 4. Concurrent switch-org sharing one session cookie -> strictly one 200 and one 409
        cookie_val = winner.cookies.get("docucentral_session")
        assert cookie_val is not None
        async with (
            AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"X-Requested-With": "XMLHttpRequest"},
                cookies={"docucentral_session": cookie_val},
            ) as s1,
            AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"X-Requested-With": "XMLHttpRequest"},
                cookies={"docucentral_session": cookie_val},
            ) as s2,
        ):
            sw1, sw2 = await asyncio.gather(
                s1.post("/api/v1/auth/switch-org", json={"organization_id": org1["id"]}),
                s2.post("/api/v1/auth/switch-org", json={"organization_id": org2["id"]}),
            )
            assert sorted([sw1.status_code, sw2.status_code]) == [200, 409]

            async with admin_session_factory() as db:
                uid = (
                    await db.execute(select(User.id).where(User.email == "race-user@example.com"))
                ).scalar_one()
                active_sessions = (
                    (await db.execute(select(Session).where(Session.user_id == uid)))
                    .scalars()
                    .all()
                )
                assert len(active_sessions) == 1

            # 5. Concurrent switch-org vs change-password -> zero unrevoked stale session
            winner_sw = sw1 if sw1.status_code == 200 else sw2
            rotated_cookie = winner_sw.cookies.get("docucentral_session")
            assert rotated_cookie is not None
            async with (
                AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                    cookies={"docucentral_session": rotated_cookie},
                ) as race_switch,
                AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                    cookies={"docucentral_session": rotated_cookie},
                ) as race_pw,
            ):
                sw_res, pw_res = await asyncio.gather(
                    race_switch.post(
                        "/api/v1/auth/switch-org", json={"organization_id": org1["id"]}
                    ),
                    race_pw.post(
                        "/api/v1/auth/change-password",
                        json={
                            "current_password": "StrongPassword123!",
                            "new_password": "RotatedPassword456!",
                        },
                    ),
                )
                assert sorted([sw_res.status_code, pw_res.status_code]) == [200, 409]
                if pw_res.status_code == 200:
                    # Old switched cookie must not remain valid
                    assert (await race_switch.get("/api/v1/auth/me")).status_code == 401
                    assert (await race_pw.get("/api/v1/auth/me")).status_code == 200
                else:
                    assert (await race_switch.get("/api/v1/auth/me")).status_code == 200
                    assert (await race_pw.get("/api/v1/auth/me")).status_code == 401


async def _wait_for_advisory_waiter(
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from sqlalchemy import text

    for _ in range(200):
        async with admin_session_factory() as check_db:
            waiters = int(
                (
                    await check_db.execute(
                        text(
                            "SELECT COUNT(*) FROM pg_locks "
                            "WHERE locktype = 'advisory' "
                            "AND mode = 'ExclusiveLock' AND NOT granted"
                        )
                    )
                ).scalar_one()
            )
        if waiters >= 1:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for PostgreSQL advisory lock contention")


async def test_concurrent_switch_organization_and_remove_member_no_stale_org_session(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    transport = client._transport
    assert isinstance(transport, ASGITransport)
    session_factory = transport.app.state.db.session_factory  # type: ignore[attr-defined]
    csrf = {"X-Requested-With": "XMLHttpRequest"}

    async with AsyncClient(transport=transport, base_url="http://testserver", headers=csrf) as adm:
        reg_adm = await adm.post(
            "/api/v1/auth/register",
            json={
                "email": "org-rem-admin@example.com",
                "full_name": "Org Admin",
                "password": "StrongPassword123!",
            },
        )
        assert reg_adm.status_code == 201
        org_a = (await adm.post("/api/v1/organizations", json={"name": "Target Org A"})).json()
        org_a_id = org_a["id"]
        import uuid

        org_a_uuid = uuid.UUID(org_a_id)

        reg_user = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "switch-rem-user@example.com",
                "full_name": "Switch User",
                "password": "StrongPassword123!",
            },
        )
        assert reg_user.status_code == 201
        target_uid = uuid.UUID(reg_user.json()["user"]["id"])

        # Put target user initially in an unrelated org so switch_organization rotates cleanly
        org_other = (await client.post("/api/v1/organizations", json={"name": "Other Org"})).json()
        assert org_other["id"] != org_a_id

        add1 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "switch-rem-user@example.com", "role": "reviewer"},
        )
        assert add1.status_code == 201
        member1_id = uuid.UUID(add1.json()["id"])

        async with admin_session_factory() as db:
            adm_user = (
                await db.execute(select(User).where(User.email == "org-rem-admin@example.com"))
            ).scalar_one()
            target_user = (await db.execute(select(User).where(User.id == target_uid))).scalar_one()
            target_sess1 = (
                await db.execute(select(Session).where(Session.user_id == target_uid))
            ).scalar_one()

        auth_svc = AuthService(get_settings())

        # Outcome 1: switch_organization commits first while remove_member blocks on
        # pg_advisory_xact_lock, then remove_member clears active_organization_id on new session.
        switch_held = asyncio.Event()

        async def _switch_first() -> uuid.UUID:
            async with session_factory() as sw_db:
                new_sess, _ = await auth_svc.switch_organization(
                    sw_db,
                    user=target_user,
                    current_session=target_sess1,
                    target_org_id=org_a_uuid,
                )
                assert new_sess.active_organization_id == org_a_uuid
                switch_held.set()
                await _wait_for_advisory_waiter(admin_session_factory)
                await sw_db.commit()
                return new_sess.id

        async def _remove_second() -> None:
            await switch_held.wait()
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member1_id,
                )
                await rem_db.commit()

        new_sess_id, _ = await asyncio.gather(_switch_first(), _remove_second())

        async with admin_session_factory() as db:
            refreshed = (
                await db.execute(select(Session).where(Session.id == new_sess_id))
            ).scalar_one()
            assert refreshed.active_organization_id is None
            stale = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale == []

        # Outcome 2: remove_member acquires org_members lock first while switch_organization
        # blocks on pg_advisory_xact_lock, then switch_organization fails with NotFoundError.
        add2 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "switch-rem-user@example.com", "role": "reviewer"},
        )
        assert add2.status_code == 201
        member2_id = uuid.UUID(add2.json()["id"])

        async with admin_session_factory() as db:
            target_sess2 = (
                await db.execute(select(Session).where(Session.user_id == target_uid))
            ).scalar_one()

        remove_locked = asyncio.Event()

        async def _remove_first() -> None:
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member2_id,
                )
                remove_locked.set()
                await _wait_for_advisory_waiter(admin_session_factory)
                await rem_db.commit()

        async def _switch_second() -> str:
            await remove_locked.wait()
            async with session_factory() as sw_db:
                try:
                    await auth_svc.switch_organization(
                        sw_db,
                        user=target_user,
                        current_session=target_sess2,
                        target_org_id=org_a_uuid,
                    )
                    await sw_db.commit()
                    return "ok"
                except NotFoundError:
                    await sw_db.rollback()
                    return "not_found"

        _, sw_outcome = await asyncio.gather(_remove_first(), _switch_second())
        assert sw_outcome == "not_found"

        async with admin_session_factory() as db:
            stale2 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale2 == []

        # Simultaneous Barrier(2) race: regardless of winner, no session retains org_a_uuid
        add3 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "switch-rem-user@example.com", "role": "reviewer"},
        )
        assert add3.status_code == 201
        member3_id = uuid.UUID(add3.json()["id"])

        async with admin_session_factory() as db:
            target_sess3 = (
                await db.execute(select(Session).where(Session.user_id == target_uid))
            ).scalar_one()

        barrier = asyncio.Barrier(2)

        async def _barrier_switch() -> str:
            await barrier.wait()
            async with session_factory() as sw_db:
                try:
                    await auth_svc.switch_organization(
                        sw_db,
                        user=target_user,
                        current_session=target_sess3,
                        target_org_id=org_a_uuid,
                    )
                    await sw_db.commit()
                    return "ok"
                except NotFoundError:
                    await sw_db.rollback()
                    return "not_found"

        async def _barrier_remove() -> str:
            await barrier.wait()
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member3_id,
                )
                await rem_db.commit()
                return "ok"

        b_sw, b_rem = await asyncio.gather(_barrier_switch(), _barrier_remove())
        assert b_rem == "ok"
        assert b_sw in {"ok", "not_found"}

        async with admin_session_factory() as db:
            stale3 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale3 == []


async def test_concurrent_login_and_remove_member_consistency(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import uuid

    from app.core.exceptions import AuthenticationError

    transport = client._transport
    assert isinstance(transport, ASGITransport)
    session_factory = transport.app.state.db.session_factory  # type: ignore[attr-defined]
    csrf = {"X-Requested-With": "XMLHttpRequest"}

    async with AsyncClient(transport=transport, base_url="http://testserver", headers=csrf) as adm:
        reg_adm = await adm.post(
            "/api/v1/auth/register",
            json={
                "email": "login-rem-adm@example.com",
                "full_name": "Login Rem Admin",
                "password": "StrongPassword123!",
            },
        )
        assert reg_adm.status_code == 201
        org_a = (await adm.post("/api/v1/organizations", json={"name": "Login Race Org"})).json()
        org_a_id = org_a["id"]
        org_a_uuid = uuid.UUID(org_a_id)

        reg_user = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "login-rem-user@example.com",
                "full_name": "Login Race User",
                "password": "StrongPassword123!",
            },
        )
        assert reg_user.status_code == 201
        target_uid = uuid.UUID(reg_user.json()["user"]["id"])

        add1 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "login-rem-user@example.com", "role": "reviewer"},
        )
        assert add1.status_code == 201
        member1_id = uuid.UUID(add1.json()["id"])

        async with admin_session_factory() as db:
            adm_user = (
                await db.execute(select(User).where(User.email == "login-rem-adm@example.com"))
            ).scalar_one()

        auth_svc = AuthService(get_settings())

        # Baseline valid membership: uncontested login assigns org_a
        async with session_factory() as base_db:
            _, base_sess, _ = await auth_svc.login(
                base_db,
                email="login-rem-user@example.com",
                password="StrongPassword123!",
            )
            await base_db.commit()
            assert base_sess.active_organization_id == org_a_uuid

        # Outcome 1: login acquires org_members lock first while remove_member blocks on
        # pg_advisory_xact_lock, then remove_member commits and clears the new session's org.
        login_locked = asyncio.Event()

        async def _login_first() -> uuid.UUID:
            async with session_factory() as login_db:
                _, new_sess, _ = await auth_svc.login(
                    login_db,
                    email="login-rem-user@example.com",
                    password="StrongPassword123!",
                )
                assert new_sess.active_organization_id == org_a_uuid
                login_locked.set()
                await _wait_for_advisory_waiter(admin_session_factory)
                await login_db.commit()
                return new_sess.id

        async def _remove_after_login() -> None:
            await login_locked.wait()
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member1_id,
                )
                await rem_db.commit()

        sess1_id, _ = await asyncio.gather(_login_first(), _remove_after_login())

        async with admin_session_factory() as db:
            refreshed = (
                await db.execute(select(Session).where(Session.id == sess1_id))
            ).scalar_one()
            assert refreshed.active_organization_id is None
            stale = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale == []

        # Outcome 2: remove_member locks org_members first while login blocks on
        # pg_advisory_xact_lock; login still succeeds with active_organization_id=None.
        add2 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "login-rem-user@example.com", "role": "reviewer"},
        )
        assert add2.status_code == 201
        member2_id = uuid.UUID(add2.json()["id"])
        rem_locked = asyncio.Event()

        async def _remove_first() -> None:
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member2_id,
                )
                rem_locked.set()
                await _wait_for_advisory_waiter(admin_session_factory)
                await rem_db.commit()

        async def _login_after_remove() -> uuid.UUID:
            await rem_locked.wait()
            async with session_factory() as login_db:
                _, new_sess, _ = await auth_svc.login(
                    login_db,
                    email="login-rem-user@example.com",
                    password="StrongPassword123!",
                )
                await login_db.commit()
                assert new_sess.active_organization_id is None
                return new_sess.id

        _, sess2_id = await asyncio.gather(_remove_first(), _login_after_remove())

        async with admin_session_factory() as db:
            refreshed2 = (
                await db.execute(select(Session).where(Session.id == sess2_id))
            ).scalar_one()
            assert refreshed2.active_organization_id is None
            stale2 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale2 == []

        # Simultaneous Barrier(2) race
        add3 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "login-rem-user@example.com", "role": "reviewer"},
        )
        assert add3.status_code == 201
        member3_id = uuid.UUID(add3.json()["id"])
        barrier = asyncio.Barrier(2)

        async def _barrier_login() -> uuid.UUID:
            await barrier.wait()
            async with session_factory() as login_db:
                _, new_sess, _ = await auth_svc.login(
                    login_db,
                    email="login-rem-user@example.com",
                    password="StrongPassword123!",
                )
                await login_db.commit()
                return new_sess.id

        async def _barrier_remove() -> None:
            await barrier.wait()
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member3_id,
                )
                await rem_db.commit()

        await asyncio.gather(_barrier_login(), _barrier_remove())
        async with admin_session_factory() as db:
            stale3 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale3 == []

        # Stale hash check: password changed before locked login verification -> rejected
        from app.core.security import hash_password

        async with admin_session_factory() as db:
            await db.execute(
                update(User)
                .where(User.id == target_uid)
                .values(password_hash=hash_password("UpdatedPassword999!"))
            )
            await db.commit()
        async with session_factory() as stale_db:
            with pytest.raises(AuthenticationError):
                await auth_svc.login(
                    stale_db,
                    email="login-rem-user@example.com",
                    password="StrongPassword123!",
                )


async def test_concurrent_change_password_and_remove_member_consistency(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import uuid

    transport = client._transport
    assert isinstance(transport, ASGITransport)
    session_factory = transport.app.state.db.session_factory  # type: ignore[attr-defined]
    csrf = {"X-Requested-With": "XMLHttpRequest"}

    async with AsyncClient(transport=transport, base_url="http://testserver", headers=csrf) as adm:
        reg_adm = await adm.post(
            "/api/v1/auth/register",
            json={
                "email": "cpw-rem-adm@example.com",
                "full_name": "CPW Rem Admin",
                "password": "StrongPassword123!",
            },
        )
        assert reg_adm.status_code == 201
        org_a = (await adm.post("/api/v1/organizations", json={"name": "CPW Race Org"})).json()
        org_a_id = org_a["id"]
        org_a_uuid = uuid.UUID(org_a_id)

        reg_user = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "cpw-rem-user@example.com",
                "full_name": "CPW Race User",
                "password": "StrongPassword123!",
            },
        )
        assert reg_user.status_code == 201
        target_uid = uuid.UUID(reg_user.json()["user"]["id"])

        add1 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "cpw-rem-user@example.com", "role": "reviewer"},
        )
        assert add1.status_code == 201
        member1_id = uuid.UUID(add1.json()["id"])

        # Switch target user's active session to org_a cleanly
        sw_res = await client.post("/api/v1/auth/switch-org", json={"organization_id": org_a_id})
        assert sw_res.status_code == 200

        async with admin_session_factory() as db:
            adm_user = (
                await db.execute(select(User).where(User.email == "cpw-rem-adm@example.com"))
            ).scalar_one()
            target_user = (await db.execute(select(User).where(User.id == target_uid))).scalar_one()
            sess1 = (
                await db.execute(select(Session).where(Session.user_id == target_uid))
            ).scalar_one()
            assert sess1.active_organization_id == org_a_uuid

        auth_svc = AuthService(get_settings())

        # Baseline valid membership: uncontested change_password preserves org_a
        async with session_factory() as base_db:
            base_new_sess, _ = await auth_svc.change_password(
                base_db,
                user=target_user,
                current_session=sess1,
                current_password="StrongPassword123!",
                new_password="SecondPassword123!",
            )
            await base_db.commit()
            assert base_new_sess.active_organization_id == org_a_uuid

        # Outcome 1: change_password acquires org_members first while remove_member blocks on
        # pg_advisory_xact_lock, then remove_member commits and clears the replacement session.
        cpw_locked = asyncio.Event()

        async def _cpw_first() -> uuid.UUID:
            async with session_factory() as cpw_db:
                new_sess, _ = await auth_svc.change_password(
                    cpw_db,
                    user=target_user,
                    current_session=base_new_sess,
                    current_password="SecondPassword123!",
                    new_password="ThirdPassword123!",
                )
                assert new_sess.active_organization_id == org_a_uuid
                cpw_locked.set()
                await _wait_for_advisory_waiter(admin_session_factory)
                await cpw_db.commit()
                return new_sess.id

        async def _remove_after_cpw() -> None:
            await cpw_locked.wait()
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member1_id,
                )
                await rem_db.commit()

        cpw1_sess_id, _ = await asyncio.gather(_cpw_first(), _remove_after_cpw())

        async with admin_session_factory() as db:
            refreshed1 = (
                await db.execute(select(Session).where(Session.id == cpw1_sess_id))
            ).scalar_one()
            assert refreshed1.active_organization_id is None
            stale1 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale1 == []

        # Outcome 2: remove_member locks org_members first while change_password blocks on
        # pg_advisory_xact_lock; change_password still succeeds with active_organization_id=None.
        add2 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "cpw-rem-user@example.com", "role": "reviewer"},
        )
        assert add2.status_code == 201
        member2_id = uuid.UUID(add2.json()["id"])

        async with admin_session_factory() as db:
            sess2 = (
                await db.execute(select(Session).where(Session.user_id == target_uid))
            ).scalar_one()
            sess2.active_organization_id = org_a_uuid
            await db.commit()

        rem_locked = asyncio.Event()

        async def _remove_first() -> None:
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member2_id,
                )
                rem_locked.set()
                await _wait_for_advisory_waiter(admin_session_factory)
                await rem_db.commit()

        async def _cpw_after_remove() -> uuid.UUID:
            await rem_locked.wait()
            async with session_factory() as cpw_db:
                new_sess, _ = await auth_svc.change_password(
                    cpw_db,
                    user=target_user,
                    current_session=sess2,
                    current_password="ThirdPassword123!",
                    new_password="FourthPassword123!",
                )
                await cpw_db.commit()
                assert new_sess.active_organization_id is None
                return new_sess.id

        _, cpw2_sess_id = await asyncio.gather(_remove_first(), _cpw_after_remove())

        async with admin_session_factory() as db:
            refreshed2 = (
                await db.execute(select(Session).where(Session.id == cpw2_sess_id))
            ).scalar_one()
            assert refreshed2.active_organization_id is None
            stale2 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale2 == []

        # Simultaneous Barrier(2) race
        add3 = await adm.post(
            "/api/v1/organizations/current/members",
            headers={"X-Organization-Id": org_a_id},
            json={"email": "cpw-rem-user@example.com", "role": "reviewer"},
        )
        assert add3.status_code == 201
        member3_id = uuid.UUID(add3.json()["id"])

        async with admin_session_factory() as db:
            sess3 = (
                await db.execute(select(Session).where(Session.user_id == target_uid))
            ).scalar_one()
            sess3.active_organization_id = org_a_uuid
            await db.commit()

        barrier = asyncio.Barrier(2)

        async def _barrier_cpw() -> uuid.UUID:
            await barrier.wait()
            async with session_factory() as cpw_db:
                new_sess, _ = await auth_svc.change_password(
                    cpw_db,
                    user=target_user,
                    current_session=sess3,
                    current_password="FourthPassword123!",
                    new_password="FifthPassword123!",
                )
                await cpw_db.commit()
                return new_sess.id

        async def _barrier_remove() -> None:
            await barrier.wait()
            async with session_factory() as rem_db:
                await set_tenant_context(rem_db, org_a_uuid)
                await OrganizationService.remove_member(
                    rem_db,
                    organization_id=org_a_uuid,
                    actor=adm_user,
                    member_id=member3_id,
                )
                await rem_db.commit()

        _, _ = await asyncio.gather(_barrier_cpw(), _barrier_remove())

        async with admin_session_factory() as db:
            stale3 = (
                (
                    await db.execute(
                        select(Session).where(
                            Session.user_id == target_uid,
                            Session.active_organization_id == org_a_uuid,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert stale3 == []
