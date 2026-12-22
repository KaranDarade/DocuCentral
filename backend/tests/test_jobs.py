"""Background job queue, idempotency, worker claiming, fencing, and reaper tests."""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import set_tenant_context
from app.processing.reaper import run_reaper_cycle
from app.processing.repository import JobRepository
from app.processing.worker import (
    JobWorker,
    NonRetryableJobError,
    StaleLeaseError,
    run_worker_forever,
)
from tests.conftest import DEFAULT_APP_URL, DEFAULT_WORKER_URL, get_test_settings


async def test_idempotency_survives_job_history_purge(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "job@example.com", "full_name": "Job User", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Job Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("idem_doc.txt", b"Idempotency purge test doc", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    payload = {
        "document_id": doc_id,
        "document_ver": 1,
        "job_type": "index_document",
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


async def test_standalone_worker_subprocess_processes_uploaded_invoice(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Spawn python -m app.processing.worker with no app.main import and verify E2E pipeline."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "subproc-w@example.com",
            "full_name": "Subproc Worker",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Subproc Org"})).json()["id"]
    invoice_bytes = (
        b"Vendor: Northwind Cloud\n"
        b"Invoice Number: INV-SUB-100\n"
        b"Date: 2026-12-01\n"
        b"Subtotal: $100.00\n"
        b"Tax: $10.00\n"
        b"Total: $999.00\n"
    )
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("subproc_invoice.txt", invoice_bytes, "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    cfg = get_test_settings()
    backend_dir = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env.update(
        {
            "SECRET_KEY": cfg.secret_key,
            "DATABASE_URL": DEFAULT_APP_URL,
            "WORKER_DATABASE_URL": DEFAULT_WORKER_URL,
            "LOCAL_STORAGE_DIR": cfg.local_storage_dir,
            "AI_PROVIDER": "deterministic",
            "WORKER_POLL_INTERVAL_SECONDS": "0.2",
            "WORKER_REAPER_INTERVAL_SECONDS": "2.0",
            "WORKER_MAX_CONCURRENT_JOBS": "2",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.processing.worker"],
        cwd=str(backend_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        completed = False
        for _ in range(50):
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise AssertionError(
                    f"Worker exited prematurely with {proc.returncode}: {out}\n{err}"
                )
            ext = await client.get(
                f"/api/v1/documents/{doc_id}/extraction",
                headers={"X-Organization-Id": org_id},
            )
            if ext.status_code == 200 and ext.json().get("status") == "needs_review":
                reviews = await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})
                if len(reviews.json()) == 1:
                    completed = True
                    break
            await asyncio.sleep(0.2)
        assert completed, "Standalone worker did not finish parse->extract->review within 10s"

        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            jobs: list[Any] = []
            for _ in range(25):
                jobs = list(
                    (
                        await db.execute(
                            text(
                                "SELECT job_type, status::text, last_error "
                                "FROM public.processing_jobs WHERE document_id = :d "
                                "ORDER BY job_type"
                            ),
                            {"d": doc_id},
                        )
                    )
                    .mappings()
                    .all()
                )
                await db.rollback()
                if len(jobs) == 3 and all(r["status"] == "completed" for r in jobs):
                    break
                await asyncio.sleep(0.2)
            assert [(r["job_type"], r["status"], r["last_error"]) for r in jobs] == [
                ("classify_extract", "completed", None),
                ("index_document", "completed", None),
                ("parse_document", "completed", None),
            ]
        audit_res = await client.get("/api/v1/audit", headers={"X-Organization-Id": org_id})
        audit_actions = [e["action"] for e in audit_res.json()]
        assert "document.uploaded" in audit_actions
        assert "document.parsed" in audit_actions
        assert "document.extracted" in audit_actions
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


async def test_dead_letter_marks_doc_failed_and_maintenance_failure_logged(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-retryable job failures mark document failed and maintenance errors are logged loudly."""
    await client.post(
        "/api/v1/auth/register",
        json={"email": "dlq-w@example.com", "full_name": "DLQ User", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "DLQ Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("bad.txt", b"hello", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    async def _boom(job: object) -> None:
        _ = job
        raise NonRetryableJobError("Simulated permanent parser error")

    worker = JobWorker(
        worker_session_factory,
        worker_id="dlq-w",
        handlers={"parse_document": _boom},
    )
    processed = await worker.run_once(include_maintenance=False)
    assert processed == 1

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        job_row = (
            await db.execute(
                text(
                    "SELECT status::text, last_error FROM public.processing_jobs "
                    "WHERE document_id = :d"
                ),
                {"d": doc_id},
            )
        ).one()
        assert job_row[0] == "dead"
        assert "Simulated permanent parser error" in (job_row[1] or "")

        tombstone = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys WHERE document_id = :d"
                ),
                {"d": doc_id},
            )
        ).scalar_one()
        assert tombstone == "dead"

        doc_row = (
            await db.execute(
                text("SELECT status::text, last_error FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "failed"
        assert "Simulated permanent parser error" in (doc_row[1] or "")

    # Verify maintenance errors propagate on direct run_once(include_maintenance=True),
    # while run_worker_forever survives maintenance errors and still completes queued jobs.
    async def _broken_reaper(session: AsyncSession) -> tuple[int, int]:
        _ = session
        raise RuntimeError("Simulated reaper SQL outage")

    monkeypatch.setattr("app.processing.worker.run_reaper_cycle", _broken_reaper)
    with pytest.raises(RuntimeError, match="Simulated reaper SQL outage"):
        await worker.run_once(include_maintenance=True)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        created, _, _, noop_job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=uuid.UUID(org_id),
            document_id=uuid.UUID(doc_id),
            document_ver=1,
            job_type="noop",
            content_sha256="maint-survive",
            payload={},
        )
        await db.commit()
    assert created is True
    assert noop_job is not None
    noop_id = noop_job.id

    cfg = get_test_settings().model_copy(
        update={
            "worker_poll_interval_seconds": 0.1,
            "worker_reaper_interval_seconds": 0.1,
        }
    )
    stop_evt = asyncio.Event()
    loop_task = asyncio.create_task(run_worker_forever(cfg, stop_event=stop_evt))
    try:
        for _ in range(30):
            async with admin_session_factory() as db:
                await set_tenant_context(db, uuid.UUID(org_id))
                st = (
                    await db.execute(
                        text("SELECT status::text FROM public.processing_jobs WHERE id = :id"),
                        {"id": noop_id},
                    )
                ).scalar_one()
                if st == "completed":
                    break
            await asyncio.sleep(0.1)
        assert st == "completed"
    finally:
        stop_evt.set()
        await asyncio.wait_for(loop_task, timeout=5)


@pytest.mark.parametrize(
    ("job_type", "initial_doc_status", "expect_doc_failed", "expected_doc_status"),
    [
        ("parse_document", "uploaded", True, "failed"),
        ("classify_extract", "parsed", True, "failed"),
        ("index_document", "needs_review", True, "failed"),
        ("index_document", "validated", False, "validated"),
        ("deliver_webhook", "needs_review", False, "needs_review"),
        ("dispatch_workflow_event", "uploaded", False, "uploaded"),
    ],
)
async def test_dead_letter_document_status_isolation_by_job_type(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    job_type: str,
    initial_doc_status: str,
    expect_doc_failed: bool,
    expected_doc_status: str,
) -> None:
    """Only document-pipeline job dead-letters mark non-terminal documents as failed."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": f"iso-{job_type}-{initial_doc_status}@example.com",
            "full_name": "Isolation User",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": f"Iso {job_type}"})).json()[
        "id"
    ]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("isolation.txt", b"hello worker isolation", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    # Clear the upload-enqueued parse_document job and set the target document status
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        await db.execute(
            text("DELETE FROM public.processing_jobs WHERE document_id = :d"),
            {"d": doc_id},
        )
        await db.execute(
            text("DELETE FROM public.job_idempotency_keys WHERE document_id = :d"),
            {"d": doc_id},
        )
        await db.execute(
            text(
                "UPDATE public.documents "
                "SET status = CAST(:st AS public.document_status), last_error = NULL "
                "WHERE id = :d"
            ),
            {"st": initial_doc_status, "d": doc_id},
        )
        await db.commit()

    if job_type in {"parse_document", "classify_extract", "index_document"}:
        enq = await client.post(
            "/api/v1/jobs",
            headers={"X-Organization-Id": org_id},
            json={
                "document_id": doc_id,
                "document_ver": 1,
                "job_type": job_type,
            },
        )
        assert enq.status_code == 202
    else:
        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            created, _, _, _ = await JobRepository.enqueue_idempotent(
                db,
                organization_id=uuid.UUID(org_id),
                document_id=uuid.UUID(doc_id),
                document_ver=1,
                job_type=job_type,
                content_sha256=f"iso-{job_type}-{initial_doc_status}",
                payload={},
            )
            await db.commit()
            assert created is True

    async def _perm_fail(job: object) -> None:
        _ = job
        raise NonRetryableJobError(f"Permanent failure in {job_type}")

    worker = JobWorker(
        worker_session_factory,
        worker_id="iso-worker",
        handlers={job_type: _perm_fail},
    )
    assert await worker.run_once(include_maintenance=False) == 1

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        job_row = (
            await db.execute(
                text(
                    "SELECT status::text, last_error FROM public.processing_jobs "
                    "WHERE document_id = :d AND job_type = :jt"
                ),
                {"d": doc_id, "jt": job_type},
            )
        ).one()
        assert job_row[0] == "dead"
        assert f"Permanent failure in {job_type}" in (job_row[1] or "")

        tombstone = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE document_id = :d AND job_type = :jt"
                ),
                {"d": doc_id, "jt": job_type},
            )
        ).scalar_one()
        assert tombstone == "dead"

        doc_row = (
            await db.execute(
                text("SELECT status::text, last_error FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == expected_doc_status
        if expect_doc_failed:
            assert f"Permanent failure in {job_type}" in (doc_row[1] or "")
        else:
            assert doc_row[1] is None


async def test_retry_exhaustion_preserves_unrelated_job_and_webhook_isolation(
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Retry backoff, retry exhaustion dead-lettering, and non-document jobs work safely."""
    org_id = uuid.uuid4()
    synthetic_ref_id = uuid.uuid4()

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.organizations (id, name, slug) "
                "VALUES (:oid, 'Retry Iso Org', 'retry-iso-org')"
            ),
            {"oid": str(org_id)},
        )
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.job_idempotency_keys "
                "(organization_id, idempotency_key, document_id, job_type, status_snapshot) "
                "VALUES (:oid, 'noop-idem-1', :ref, 'noop', 'pending')"
            ),
            {"oid": str(org_id), "ref": str(synthetic_ref_id)},
        )
        await db.execute(
            text(
                "INSERT INTO public.processing_jobs "
                "(organization_id, document_id, document_ver, job_type, idempotency_key, "
                "status, attempts, max_attempts) "
                "VALUES (:oid, :ref, 1, 'noop', 'noop-idem-1', 'pending', 0, 2)"
            ),
            {"oid": str(org_id), "ref": str(synthetic_ref_id)},
        )
        await db.commit()

    async def _transient_boom(job: object) -> None:
        _ = job
        raise RuntimeError("Transient downstream outage")

    worker = JobWorker(
        worker_session_factory,
        worker_id="retry-worker",
        handlers={"noop": _transient_boom},
    )

    # Attempt 1 fails with retryable error -> pending backoff, tombstone still pending
    assert await worker.run_once(include_maintenance=False) == 1
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        row = (
            await db.execute(
                text(
                    "SELECT status::text, attempts, last_error FROM public.processing_jobs "
                    "WHERE idempotency_key = 'noop-idem-1'"
                )
            )
        ).one()
        assert row[0] == "pending"
        assert row[1] == 1
        assert "Transient downstream outage" in (row[2] or "")

        snap = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE idempotency_key = 'noop-idem-1'"
                )
            )
        ).scalar_one()
        assert snap == "pending"

        # Fast-forward backoff timer for attempt 2
        await db.execute(
            text(
                "UPDATE public.processing_jobs SET run_at = :past "
                "WHERE idempotency_key = 'noop-idem-1'"
            ),
            {"past": datetime.now(UTC) - timedelta(seconds=1)},
        )
        await db.commit()

    # Attempt 2 exhausts max_attempts -> dead, tombstone dead, no documents touched
    assert await worker.run_once(include_maintenance=False) == 1
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        row2 = (
            await db.execute(
                text(
                    "SELECT status::text, attempts, last_error FROM public.processing_jobs "
                    "WHERE idempotency_key = 'noop-idem-1'"
                )
            )
        ).one()
        assert row2[0] == "dead"
        assert row2[1] == 2
        assert "Transient downstream outage" in (row2[2] or "")

        snap2 = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE idempotency_key = 'noop-idem-1'"
                )
            )
        ).scalar_one()
        assert snap2 == "dead"


async def test_api_jobs_rbac_allowlist_and_server_derived_payloads(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """POST /api/v1/jobs and /reprocess enforce JOBS_REPROCESS and pipeline allowlist."""
    from app.auth.repository import AuthRepository
    from app.organizations.repository import OrganizationRepository

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "job-admin@example.com",
            "full_name": "Job Admin",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Job RBAC Org"})).json()[
        "id"
    ]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("rbac_doc.txt", b"RBAC job payload test", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]
    doc_sha = up.json()["content_sha256"]

    # Clear upload's parse_document so we can test server-derived parse_document enqueue cleanly
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        await db.execute(
            text("DELETE FROM public.processing_jobs WHERE document_id = :d"), {"d": doc_id}
        )
        await db.execute(
            text("DELETE FROM public.job_idempotency_keys WHERE document_id = :d"),
            {"d": doc_id},
        )
        ver_key = (
            await db.execute(
                text("SELECT storage_key FROM public.document_versions WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()
        await db.commit()

    # Admin gets server-derived payload and sha256 without trusting client metadata
    ok_res = await client.post(
        "/api/v1/jobs",
        headers={"X-Organization-Id": org_id},
        json={"document_id": doc_id, "job_type": "parse_document"},
    )
    assert ok_res.status_code == 202
    job_body = ok_res.json()["job"]
    assert doc_sha in job_body["idempotency_key"]
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        persisted_payload = (
            await db.execute(
                text("SELECT payload FROM public.processing_jobs WHERE id = :jid"),
                {"jid": job_body["id"]},
            )
        ).scalar_one()
        assert persisted_payload == {"storage_key": ver_key, "mime_type": "text/plain"}

    # Client-supplied payload, content_sha256, or organization_id are rejected
    for bad_body in (
        {"document_id": doc_id, "job_type": "deliver_webhook"},
        {"document_id": doc_id, "job_type": "dispatch_workflow_event"},
        {"document_id": doc_id, "job_type": "noop"},
        {
            "document_id": doc_id,
            "job_type": "parse_document",
            "payload": {"storage_key": "orgs/evil/secret"},
        },
        {
            "document_id": doc_id,
            "job_type": "parse_document",
            "content_sha256": "forged-sha",
        },
        {
            "document_id": doc_id,
            "job_type": "parse_document",
            "organization_id": str(uuid.uuid4()),
        },
    ):
        rej = await client.post(
            "/api/v1/jobs", headers={"X-Organization-Id": org_id}, json=bad_body
        )
        assert rej.status_code == 422

    # Non-existent or foreign document returns 404
    missing_res = await client.post(
        "/api/v1/jobs",
        headers={"X-Organization-Id": org_id},
        json={"document_id": str(uuid.uuid4()), "job_type": "parse_document"},
    )
    assert missing_res.status_code == 404

    # /reprocess rejects arbitrary job types
    rep_bad = await client.post(
        f"/api/v1/documents/{doc_id}/reprocess",
        headers={"X-Organization-Id": org_id},
        json={"job_type": "deliver_webhook"},
    )
    assert rep_bad.status_code == 422

    # Viewer (without JOBS_REPROCESS) is blocked with 403 on both /jobs and /reprocess
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={"email": "job-viewer@example.com", "full_name": "Viewer", "password": "Password123!"},
    )
    async with admin_session_factory() as db:
        viewer_u = await AuthRepository.get_user_by_email(db, "job-viewer@example.com")
        assert viewer_u is not None
        await OrganizationRepository.add_member(
            db, organization_id=uuid.UUID(org_id), user_id=viewer_u.id, role="viewer"
        )
        await db.commit()

    assert (
        await client.post(
            "/api/v1/jobs",
            headers={"X-Organization-Id": org_id},
            json={"document_id": doc_id, "job_type": "parse_document"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/documents/{doc_id}/reprocess",
            headers={"X-Organization-Id": org_id},
            json={"job_type": "parse_document"},
        )
    ).status_code == 403

    # Reviewer (has JOBS_REPROCESS) still cannot enqueue deliver_webhook or replay non-pipeline jobs
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "job-reviewer@example.com",
            "full_name": "Reviewer",
            "password": "Password123!",
        },
    )
    async with admin_session_factory() as db:
        rev_u = await AuthRepository.get_user_by_email(db, "job-reviewer@example.com")
        assert rev_u is not None
        await OrganizationRepository.add_member(
            db, organization_id=uuid.UUID(org_id), user_id=rev_u.id, role="reviewer"
        )
        await db.commit()

    assert (
        await client.post(
            "/api/v1/jobs",
            headers={"X-Organization-Id": org_id},
            json={"document_id": doc_id, "job_type": "deliver_webhook"},
        )
    ).status_code == 422

    # Finalized (approved) and archived documents reject /jobs and /reprocess
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        await db.execute(
            text(
                "UPDATE public.documents SET status = 'approved'::public.document_status "
                "WHERE id = :d"
            ),
            {"d": doc_id},
        )
        await db.commit()
    assert (
        await client.post(
            f"/api/v1/documents/{doc_id}/reprocess",
            headers={"X-Organization-Id": org_id},
            json={"job_type": "parse_document"},
        )
    ).status_code == 409

    # Archive document -> /jobs returns 404
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "job-admin@example.com", "password": "Password123!"},
    )
    assert (
        await client.delete(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/jobs",
            headers={"X-Organization-Id": org_id},
            json={"document_id": doc_id, "job_type": "parse_document"},
        )
    ).status_code == 404


async def test_dead_job_replay_syncs_document_and_rejects_archived_or_non_admin_webhook(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Dead-job replay locks doc/job, syncs tombstone, and blocks archived/webhook replay."""
    from app.auth.repository import AuthRepository
    from app.organizations.repository import OrganizationRepository

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "replay-adm@example.com",
            "full_name": "Replay Adm",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Replay Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("replay_doc.txt", b"Replay test content", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        parse_job_id = (
            await db.execute(
                text(
                    "SELECT id FROM public.processing_jobs "
                    "WHERE document_id = :d AND job_type = 'parse_document'"
                ),
                {"d": doc_id},
            )
        ).scalar_one()
        await db.execute(
            text(
                "UPDATE public.processing_jobs SET status = 'dead', last_error = 'corrupt' "
                "WHERE id = :jid"
            ),
            {"jid": parse_job_id},
        )
        await db.execute(
            text(
                "UPDATE public.job_idempotency_keys SET status_snapshot = 'dead' "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_id},
        )
        await db.execute(
            text(
                "UPDATE public.documents "
                "SET status = 'failed'::public.document_status, last_error = 'corrupt' "
                "WHERE id = :d"
            ),
            {"d": doc_id},
        )
        _, _, _, wh_job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=uuid.UUID(org_id),
            document_id=uuid.UUID(doc_id),
            document_ver=1,
            job_type="deliver_webhook",
            content_sha256="wh-dead-sha",
            payload={"target_url": "https://example.com/hook"},
        )
        assert wh_job is not None
        wh_job_id = wh_job.id
        await db.execute(
            text("UPDATE public.processing_jobs SET status = 'dead' WHERE id = :jid"),
            {"jid": wh_job_id},
        )
        await db.commit()

    # Reviewer cannot replay dead deliver_webhook job (403)
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "replay-rev@example.com",
            "full_name": "Replay Rev",
            "password": "Password123!",
        },
    )
    async with admin_session_factory() as db:
        rev_u = await AuthRepository.get_user_by_email(db, "replay-rev@example.com")
        assert rev_u is not None
        await OrganizationRepository.add_member(
            db, organization_id=uuid.UUID(org_id), user_id=rev_u.id, role="reviewer"
        )
        await db.commit()
    assert (
        await client.post(f"/api/v1/jobs/{wh_job_id}/replay", headers={"X-Organization-Id": org_id})
    ).status_code == 403

    # Admin replays dead parse_document -> doc resets from failed->uploaded & tombstone->pending
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "replay-adm@example.com", "password": "Password123!"},
    )
    rep_ok = await client.post(
        f"/api/v1/jobs/{parse_job_id}/replay", headers={"X-Organization-Id": org_id}
    )
    assert rep_ok.status_code == 200
    assert rep_ok.json()["status"] == "pending"

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_row = (
            await db.execute(
                text("SELECT status::text, last_error FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row == ("uploaded", None)
        snap = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE document_id = :d AND job_type = 'parse_document'"
                ),
                {"d": doc_id},
            )
        ).scalar_one()
        assert snap == "pending"

    # Archive document -> replay of dead job for archived doc returns 409 without resurrection
    assert (
        await client.delete(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200
    rep_arch = await client.post(
        f"/api/v1/jobs/{parse_job_id}/replay", headers={"X-Organization-Id": org_id}
    )
    assert rep_arch.status_code == 409


async def test_reaper_final_attempt_dead_pipeline_marks_doc_failed_safely(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Reaper final-attempt dead-letter marks parsing docs failed while guarding approved."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "reaper-sync@example.com",
            "full_name": "Reaper Sync",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Reaper Sync Org"})).json()[
        "id"
    ]

    up_fail = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("stuck_parse.txt", b"worker OOM simulation", "text/plain")},
    )
    up_ok = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("approved_doc.txt", b"already approved", "text/plain")},
    )
    assert up_fail.status_code == 201 and up_ok.status_code == 201
    doc_fail = up_fail.json()["id"]
    doc_approved = up_ok.json()["id"]

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        past = datetime.now(UTC) - timedelta(minutes=3)
        await db.execute(
            text(
                "UPDATE public.documents SET status = 'parsing'::public.document_status "
                "WHERE id = :d"
            ),
            {"d": doc_fail},
        )
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'running'::public.job_status, attempts = 5, max_attempts = 5, "
                "locked_by = 'crashed-w', lease_expires_at = :past "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_fail, "past": past},
        )

        # Approved doc has an expired final-attempt deliver_webhook + index_document
        await db.execute(
            text(
                "UPDATE public.documents SET status = 'approved'::public.document_status "
                "WHERE id = :d"
            ),
            {"d": doc_approved},
        )
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'running'::public.job_status, attempts = 5, max_attempts = 5, "
                "locked_by = 'crashed-w', lease_expires_at = :past "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_approved, "past": past},
        )
        await JobRepository.enqueue_idempotent(
            db,
            organization_id=uuid.UUID(org_id),
            document_id=uuid.UUID(doc_fail),
            document_ver=1,
            job_type="deliver_webhook",
            content_sha256="wh-exp-sha",
            payload={},
        )
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'running'::public.job_status, attempts = 5, max_attempts = 5, "
                "locked_by = 'crashed-w', lease_expires_at = :past "
                "WHERE document_id = :d AND job_type = 'deliver_webhook'"
            ),
            {"d": doc_fail, "past": past},
        )
        await db.commit()

    async with worker_session_factory() as wdb:
        reaped, _ = await run_reaper_cycle(wdb)
        assert reaped == 3

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        fail_row = (
            await db.execute(
                text("SELECT status::text, last_error FROM public.documents WHERE id = :d"),
                {"d": doc_fail},
            )
        ).one()
        assert fail_row[0] == "failed"
        assert "[reaper] lease expired at" in (fail_row[1] or "")

        app_row = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc_approved},
            )
        ).scalar_one()
        assert app_row == "approved"


async def test_reaper_dead_document_sync_recovers_after_failure_and_is_idempotent(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reaper dead-document sync recovers on retry (even jobs_reaped==0) cleanly."""
    import app.processing.reaper as reaper_mod

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "reaper-recover@example.com",
            "full_name": "Reaper Recover",
            "password": "Password123!",
        },
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Reaper Recover Org"})
    org_id = org_res.json()["id"]

    up_stuck = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("sync_retry.txt", b"first sync crashes", "text/plain")},
    )
    up_reproc = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("reprocessed.txt", b"later reprocessed cleanly", "text/plain")},
    )
    assert up_stuck.status_code == 201 and up_reproc.status_code == 201
    doc_stuck = up_stuck.json()["id"]
    doc_reproc = up_reproc.json()["id"]

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        past = datetime.now(UTC) - timedelta(minutes=3)
        await db.execute(
            text(
                "UPDATE public.documents SET status = 'parsing'::public.document_status "
                "WHERE id = :d"
            ),
            {"d": doc_stuck},
        )
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'running'::public.job_status, attempts = 5, max_attempts = 5, "
                "locked_by = 'crashed-w', lease_expires_at = :past "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_stuck, "past": past},
        )

        # doc_reproc had an old dead reaper job, followed by a newer completed job -> needs_review
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'dead'::public.job_status, attempts = 5, max_attempts = 5, "
                "last_error = '[reaper] lease expired at 2026-01-01T00:00:00Z' "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_reproc},
        )
        _, _, _, new_job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=uuid.UUID(org_id),
            document_id=uuid.UUID(doc_reproc),
            document_ver=1,
            job_type="parse_document",
            content_sha256="reproc-sha",
            payload={},
        )
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'completed'::public.job_status "
                "WHERE id = :jid"
            ),
            {"jid": new_job.id},
        )
        await db.execute(
            text(
                "UPDATE public.documents SET status = 'needs_review'::public.document_status "
                "WHERE id = :d"
            ),
            {"d": doc_reproc},
        )
        await db.commit()

    orig_sync = reaper_mod._sync_reaped_dead_pipeline_documents

    async def _failing_sync(session: AsyncSession) -> int:
        raise RuntimeError("Transient connection failure during sync")

    monkeypatch.setattr(reaper_mod, "_sync_reaped_dead_pipeline_documents", _failing_sync)
    async with worker_session_factory() as wdb:
        with pytest.raises(RuntimeError, match="Transient connection failure"):
            await run_reaper_cycle(wdb)

    # First cycle committed job dead-lettering, but doc_stuck is still 'parsing'
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_status = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc_stuck},
            )
        ).scalar_one()
        assert doc_status == "parsing"

    # Second cycle reports jobs_reaped == 0 yet still recovers and marks doc_stuck failed
    monkeypatch.setattr(reaper_mod, "_sync_reaped_dead_pipeline_documents", orig_sync)
    async with worker_session_factory() as wdb:
        reaped2, _ = await run_reaper_cycle(wdb)
        assert reaped2 == 0

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        stuck_row = (
            await db.execute(
                text("SELECT status::text, updated_at FROM public.documents WHERE id = :d"),
                {"d": doc_stuck},
            )
        ).one()
        assert stuck_row[0] == "failed"
        first_failed_updated_at = stuck_row[1]

        # Reprocessed doc was not clobbered by its historical dead job
        reproc_status = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc_reproc},
            )
        ).scalar_one()
        assert reproc_status == "needs_review"

    # Third cycle is idempotent: does not repeatedly touch already-failed doc
    async with worker_session_factory() as wdb:
        synced3 = await orig_sync(wdb)
        assert synced3 == 0
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        second_updated_at = (
            await db.execute(
                text("SELECT updated_at FROM public.documents WHERE id = :d"),
                {"d": doc_stuck},
            )
        ).scalar_one()
        assert second_updated_at == first_failed_updated_at


async def test_worker_recovers_from_transient_db_error_and_handles_sigterm(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_worker_forever survives transient DB errors with backoff and exits cleanly on SIGTERM."""
    import signal

    from sqlalchemy.exc import OperationalError

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "resilient@example.com",
            "full_name": "Resilient",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Resilient Org"})).json()[
        "id"
    ]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("resilient.txt", b"Transient DB recovery", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        await db.execute(
            text("DELETE FROM public.processing_jobs WHERE document_id = :d"), {"d": doc_id}
        )
        await db.execute(
            text("DELETE FROM public.job_idempotency_keys WHERE document_id = :d"),
            {"d": doc_id},
        )
        _, _, _, noop_job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=uuid.UUID(org_id),
            document_id=uuid.UUID(doc_id),
            document_ver=1,
            job_type="noop",
            content_sha256="transient-db-sha",
            payload={},
        )
        await db.commit()
    assert noop_job is not None

    orig_run_once = JobWorker.run_once
    call_count = 0

    async def _flaky_run_once(self: JobWorker, *, include_maintenance: bool = True) -> int:
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            raise OperationalError("SELECT 1", {}, Exception("transient connection reset"))
        return await orig_run_once(self, include_maintenance=include_maintenance)

    monkeypatch.setattr(JobWorker, "run_once", _flaky_run_once)

    cfg = get_test_settings().model_copy(
        update={
            "worker_poll_interval_seconds": 0.05,
            "worker_reaper_interval_seconds": 60.0,
        }
    )
    loop_task = asyncio.create_task(run_worker_forever(cfg))
    try:
        completed = False
        for _ in range(50):
            async with admin_session_factory() as db:
                await set_tenant_context(db, uuid.UUID(org_id))
                st = (
                    await db.execute(
                        text("SELECT status::text FROM public.processing_jobs WHERE id = :jid"),
                        {"jid": noop_job.id},
                    )
                ).scalar_one()
                if st == "completed":
                    completed = True
                    break
            await asyncio.sleep(0.05)
        assert completed is True
        assert call_count >= 3

        # Deliver real SIGTERM so POSIX exercises loop.add_signal_handler() wakeup
        # and Windows exercises the signal.signal() fallback without terminating pytest.
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        if os.name == "nt":
            signal.raise_signal(signal.SIGTERM)
        else:
            os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(loop_task, timeout=5)
    finally:
        if not loop_task.done():
            import contextlib

            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task


def test_alembic_env_fail_fast_and_explicit_url_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """alembic/env.py fails fast on invalid/deployed config without localhost fallback."""
    import runpy
    import sys
    from types import SimpleNamespace

    from app.core.config import get_settings

    backend_dir = Path(__file__).resolve().parent.parent
    env_path = backend_dir / "alembic" / "env.py"

    def _run_get_url(
        env_vars: dict[str, str | None], ini_url: str = "postgresql+asyncpg://u:p@localhost:5432/db"
    ) -> str:
        for key in ("APP_ENV", "MIGRATOR_DATABASE_URL", "DATABASE_URL", "SECRET_KEY"):
            monkeypatch.delenv(key, raising=False)
        for key, val in env_vars.items():
            if val is not None:
                monkeypatch.setenv(key, val)
        get_settings.cache_clear()

        captured: dict[str, str] = {}

        class _Tx:
            def __enter__(self) -> None:
                return None

            def __exit__(self, *args: Any) -> None:
                return None

        fake_cfg = SimpleNamespace(
            config_file_name=None,
            get_main_option=lambda opt: ini_url if opt == "sqlalchemy.url" else "",
        )
        fake_context = SimpleNamespace(
            config=fake_cfg,
            is_offline_mode=lambda: True,
            configure=lambda **kw: captured.update({"url": str(kw["url"])}),
            begin_transaction=lambda: _Tx(),
            run_migrations=lambda: None,
        )
        monkeypatch.setattr("alembic.context", fake_context, raising=False)
        monkeypatch.setitem(sys.modules, "alembic", SimpleNamespace(context=fake_context))
        runpy.run_path(str(env_path), run_name="alembic_env_test")
        return captured["url"]

    # 1. Deployed APP_ENV with missing/invalid config must fail fast (not fall back to localhost)
    with pytest.raises(ValueError):
        _run_get_url({"APP_ENV": "production", "SECRET_KEY": None, "MIGRATOR_DATABASE_URL": None})

    # 2. Explicitly configured but invalid/empty MIGRATOR_DATABASE_URL fails fast
    with pytest.raises(ValueError, match="MIGRATOR_DATABASE_URL"):
        _run_get_url({"APP_ENV": "development", "MIGRATOR_DATABASE_URL": ""})
    with pytest.raises(ValueError, match="MIGRATOR_DATABASE_URL"):
        _run_get_url({"APP_ENV": "development", "MIGRATOR_DATABASE_URL": "not-a-valid-url"})

    # 3. Valid MIGRATOR_DATABASE_URL is preferred over DATABASE_URL
    resolved = _run_get_url(
        {
            "APP_ENV": "development",
            "MIGRATOR_DATABASE_URL": "postgresql+asyncpg://docucentral_migrator:pw@db:5432/prod",
            "DATABASE_URL": "postgresql+asyncpg://docucentral_app:pw@db:5432/prod",
        }
    )
    assert resolved == "postgresql+asyncpg://docucentral_migrator:pw@db:5432/prod"

    # 4. Unconfigured local dev falls back cleanly to alembic.ini
    local_resolved = _run_get_url(
        {},
        ini_url="postgresql+asyncpg://docucentral_migrator:migrator_pw@localhost:5432/docucentral",
    )
    assert local_resolved.endswith("@localhost:5432/docucentral")
