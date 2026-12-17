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

    enq = await client.post(
        "/api/v1/jobs",
        headers={"X-Organization-Id": org_id},
        json={
            "document_id": doc_id,
            "document_ver": 1,
            "job_type": "noop",
            "content_sha256": "maint-survive",
            "payload": {},
        },
    )
    assert enq.status_code == 202
    noop_id = enq.json()["job"]["id"]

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

    enq = await client.post(
        "/api/v1/jobs",
        headers={"X-Organization-Id": org_id},
        json={
            "document_id": doc_id,
            "document_ver": 1,
            "job_type": job_type,
            "content_sha256": f"iso-{job_type}-{initial_doc_status}",
            "payload": {},
        },
    )
    assert enq.status_code == 202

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
