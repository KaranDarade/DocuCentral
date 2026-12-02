"""Stage 0 & 1 tests: bounded rate limit, profile/sessions/password, org invites, reconciler."""

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.email import get_dev_outbox
from app.core.rate_limit import SlidingWindowRateLimiter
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
