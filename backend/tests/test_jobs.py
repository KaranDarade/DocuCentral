"""Background job queue, idempotency, worker claiming, fencing, and reaper tests."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import set_tenant_context
from app.processing.reaper import run_reaper_cycle
from app.processing.worker import JobWorker, StaleLeaseError


async def test_idempotency_survives_job_history_purge(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "job@example.com", "full_name": "Job User", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Job Org"})).json()["id"]
    doc_id = str(uuid.uuid4())
    payload = {
        "document_id": doc_id,
        "document_ver": 1,
        "job_type": "process_document",
        "content_sha256": "abc123456789",
        "payload": {"source": "test"},
    }

    r1 = await client.post("/api/v1/jobs", json=payload, headers={"X-Organization-Id": org_id})
    assert r1.status_code == 202
    assert r1.json()["created"] is True

    # Duplicate enqueue returns created=False
    r2 = await client.post("/api/v1/jobs", json=payload, headers={"X-Organization-Id": org_id})
    assert r2.status_code == 202
    assert r2.json()["created"] is False

    # Simulate 90-day processing_jobs purge while job_idempotency_keys tombstone remains
    async with admin_session_factory() as db:
        await db.execute(text("DELETE FROM public.processing_jobs"))
        await db.commit()

    r3 = await client.post("/api/v1/jobs", json=payload, headers={"X-Organization-Id": org_id})
    assert r3.status_code == 202
    assert r3.json()["created"] is False
    assert r3.json()["job"] is None


async def test_worker_claim_complete_fencing_and_reaper(
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    doc_a = uuid.uuid4()
    doc_b = uuid.uuid4()

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.organizations (id, name, slug) VALUES "
                "(:oa, 'Alpha', 'alpha-j'), (:ob, 'Beta', 'beta-j')"
            ),
            {"oa": str(org_a), "ob": str(org_b)},
        )
        await db.execute(
            text(
                "INSERT INTO public.job_idempotency_keys "
                "(organization_id, idempotency_key, document_id, job_type, status_snapshot) "
                "VALUES (:oa, 'ja', :da, 'process', 'pending'), "
                "(:ob, 'jb', :db, 'process', 'pending')"
            ),
            {"oa": str(org_a), "da": str(doc_a), "ob": str(org_b), "db": str(doc_b)},
        )
        await db.execute(
            text(
                "INSERT INTO public.processing_jobs "
                "(organization_id, document_id, job_type, idempotency_key, status) "
                "VALUES (:oa, :da, 'process', 'ja', 'pending'), "
                "(:ob, :db, 'process', 'jb', 'pending')"
            ),
            {"oa": str(org_a), "da": str(doc_a), "ob": str(org_b), "db": str(doc_b)},
        )
        await db.commit()

    w1 = JobWorker(worker_session_factory, worker_id="w1", lease_seconds=120)
    w2 = JobWorker(worker_session_factory, worker_id="w2", lease_seconds=120)

    # Worker 1 claims 1 job; Worker 2 claims the other (no overlap)
    c1 = await w1.claim_batch(batch_size=1)
    c2 = await w2.claim_batch(batch_size=1)
    assert len(c1) == 1 and len(c2) == 1
    assert c1[0].id != c2[0].id
    assert c1[0].fencing_token == 1

    # Simulate lease expiry on c1[0] -> reaper resets it to pending
    async with admin_session_factory() as db:
        await db.execute(
            text("UPDATE public.processing_jobs SET lease_expires_at = :past WHERE id = :jid"),
            {"past": datetime.now(UTC) - timedelta(minutes=1), "jid": c1[0].id},
        )
        await db.commit()

    async with worker_session_factory() as wdb:
        reaped_jobs, _ = await run_reaper_cycle(wdb)
        assert reaped_jobs == 1

    # Old zombie w1 with stale fencing_token=1 cannot complete c1[0]
    with pytest.raises(StaleLeaseError):
        await w1.complete_job(c1[0])

    # c2[0] completes cleanly under RLS
    await w2.complete_job(c2[0])
    async with admin_session_factory() as db:
        await set_tenant_context(db, c2[0].organization_id)
        st = (
            await db.execute(
                text("SELECT status::text FROM public.processing_jobs WHERE id = :jid"),
                {"jid": c2[0].id},
            )
        ).scalar_one()
        assert st == "completed"
