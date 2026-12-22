"""Phase 4A-2A regression tests for archived document and worker concurrency protection."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ai.providers import AIGenerationResult, DeterministicAIProvider
from app.core.config import Settings
from app.core.database import set_tenant_context
from app.extraction.worker_handler import handle_classify_extract
from app.organizations.lifecycle import acquire_execution_lease, release_execution_lease
from app.parsing.worker_handler import handle_parse_document
from app.processing.worker import (
    ClaimedJob,
    JobWorker,
    NonRetryableJobError,
    StaleLeaseError,
    build_engine,
    run_worker_forever,
)
from app.rag.worker_handler import handle_index_document
from app.storage.backend import LocalStorageBackend
from tests.conftest import get_test_settings


async def _register_org_and_upload(
    client: AsyncClient,
    *,
    email: str,
    org_name: str,
    filename: str = "sample.txt",
    content: bytes = b"Sample enterprise invoice content.\nSubtotal: $100.00\nTotal: $100.00\n",
) -> tuple[str, str]:
    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": "Archive Race User", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": org_name})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": (filename, content, "text/plain")},
    )
    assert up.status_code == 201
    return org_id, up.json()["id"]


def _full_pipeline_worker(
    worker_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    storage: LocalStorageBackend | None = None,
    ai_provider: DeterministicAIProvider | None = None,
) -> JobWorker:
    st = storage or LocalStorageBackend(settings.local_storage_dir)
    ai = ai_provider or DeterministicAIProvider()
    return JobWorker(
        worker_session_factory,
        worker_id="archive-race-worker",
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j,
                session_factory=worker_session_factory,
                storage=st,
                enable_ocr=False,
                execution_lease_ttl_seconds=settings.org_execution_lease_ttl_seconds,
            ),
            "classify_extract": lambda j: handle_classify_extract(
                j,
                session_factory=worker_session_factory,
                ai_provider=ai,
                settings=settings,
            ),
            "index_document": lambda j: handle_index_document(
                j,
                session_factory=worker_session_factory,
                ai_provider=ai,
                execution_lease_ttl_seconds=settings.org_execution_lease_ttl_seconds,
            ),
        },
        max_concurrent_jobs=1,
    )


async def test_pending_pipeline_jobs_cannot_process_archived_documents(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scenarios 1-3: Archived docs cancel pending jobs and handlers reject execution cleanly."""
    settings = get_test_settings()
    storage = LocalStorageBackend(settings.local_storage_dir)
    ai = DeterministicAIProvider()

    # 1. Archive before parse_document executes
    org_id, doc1_id = await _register_org_and_upload(
        client, email="arch-before-parse@example.com", org_name="Archive Parse Org"
    )
    assert (
        await client.delete(f"/api/v1/documents/{doc1_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200

    worker = _full_pipeline_worker(
        worker_session_factory, settings, storage=storage, ai_provider=ai
    )
    # Pending parse job was cancelled by archive, so worker claims nothing
    assert await worker.run_once(include_maintenance=False) == 0

    # Even if a parse_document job was already claimed before archive, handler refuses cleanly
    direct_parse_job = ClaimedJob(
        id=99001,
        organization_id=uuid.UUID(org_id),
        document_id=uuid.UUID(doc1_id),
        document_ver=1,
        job_type="parse_document",
        idempotency_key="direct-parse-archived",
        payload={},
        attempts=1,
        max_attempts=5,
        fencing_token=1,
    )
    with pytest.raises(NonRetryableJobError):
        await handle_parse_document(
            direct_parse_job,
            session_factory=worker_session_factory,
            storage=storage,
            enable_ocr=False,
        )

    # 2 & 3. Parse second doc, archive BEFORE classify_extract / index_document run
    up2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("parsed-then-arch.txt", b"Invoice Total: $250.00", "text/plain")},
    )
    assert up2.status_code == 201
    doc2_id = up2.json()["id"]
    assert await worker.run_once(include_maintenance=False) == 1  # executes parse_document

    assert (
        await client.delete(f"/api/v1/documents/{doc2_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200
    assert await worker.run_once(include_maintenance=False) == 0

    direct_extract_job = ClaimedJob(
        id=99002,
        organization_id=uuid.UUID(org_id),
        document_id=uuid.UUID(doc2_id),
        document_ver=1,
        job_type="classify_extract",
        idempotency_key="direct-extract-archived",
        payload={},
        attempts=1,
        max_attempts=5,
        fencing_token=1,
    )
    with pytest.raises(NonRetryableJobError):
        await handle_classify_extract(
            direct_extract_job,
            session_factory=worker_session_factory,
            ai_provider=ai,
            settings=settings,
        )

    direct_index_job = ClaimedJob(
        id=99003,
        organization_id=uuid.UUID(org_id),
        document_id=uuid.UUID(doc2_id),
        document_ver=1,
        job_type="index_document",
        idempotency_key="direct-index-archived",
        payload={},
        attempts=1,
        max_attempts=5,
        fencing_token=1,
    )
    with pytest.raises(NonRetryableJobError):
        await handle_index_document(
            direct_index_job,
            session_factory=worker_session_factory,
            ai_provider=ai,
        )

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc1 = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc1_id},
            )
        ).one()
        assert doc1[0] == "archived" and doc1[1] is not None
        pages1 = (
            await db.execute(
                text("SELECT count(*) FROM public.document_pages WHERE document_id = :d"),
                {"d": doc1_id},
            )
        ).scalar_one()
        assert pages1 == 0

        doc2 = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc2_id},
            )
        ).one()
        assert doc2[0] == "archived" and doc2[1] is not None
        reviews2 = (
            await db.execute(
                text("SELECT count(*) FROM public.review_tasks WHERE document_id = :d"),
                {"d": doc2_id},
            )
        ).scalar_one()
        chunks2 = (
            await db.execute(
                text("SELECT count(*) FROM public.document_chunks WHERE document_id = :d"),
                {"d": doc2_id},
            )
        ).scalar_one()
        assert reviews2 == 0 and chunks2 == 0
        leases = (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one()
        assert leases == 0


async def test_archiving_during_parsing_prevents_status_resurrection(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scenario 4: Archiving between parse TX1 and TX2 leaves doc archived with zero pages."""
    settings = get_test_settings()
    org_id, doc_id = await _register_org_and_upload(
        client, email="race-parse@example.com", org_name="Race Parse Org"
    )

    class _ArchiveDuringReadStorage(LocalStorageBackend):
        async def get_bytes(self, storage_key: str) -> bytes:
            data = await super().get_bytes(storage_key)
            res = await client.delete(
                f"/api/v1/documents/{doc_id}",
                headers={"X-Organization-Id": org_id},
            )
            assert res.status_code == 200
            return data

    worker = _full_pipeline_worker(
        worker_session_factory,
        settings,
        storage=_ArchiveDuringReadStorage(settings.local_storage_dir),
    )
    assert await worker.run_once(include_maintenance=False) == 1

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_row = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "archived" and doc_row[1] is not None
        assert (
            await db.execute(
                text("SELECT count(*) FROM public.document_pages WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one() == 0
        assert (
            await db.execute(
                text(
                    "SELECT count(*) FROM public.processing_jobs "
                    "WHERE document_id = :d AND job_type IN ('classify_extract', 'index_document')"
                ),
                {"d": doc_id},
            )
        ).scalar_one() == 0
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0


async def test_archiving_during_extraction_prevents_review_tasks_and_artifacts(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scenario 5: Archiving during LLM extraction creates no review tasks or fields."""
    settings = get_test_settings()
    org_id, doc_id = await _register_org_and_upload(
        client,
        email="race-extract@example.com",
        org_name="Race Extract Org",
        filename="bad-math.txt",
        content=(
            b"Vendor: Acme Corp\nInvoice Number: INV-RACE-1\n"
            b"Date: 2026-12-01\nSubtotal: $100.00\nTax: $10.00\nTotal: $999.00\n"
        ),
    )

    class _ArchiveDuringExtractAI(DeterministicAIProvider):
        def __init__(self) -> None:
            super().__init__()
            self.json_calls = 0

        async def generate_json(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            json_schema: dict[str, Any] | None = None,
        ) -> AIGenerationResult:
            self.json_calls += 1
            res = await super().generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_schema=json_schema,
            )
            if self.json_calls == 2:
                del_res = await client.delete(
                    f"/api/v1/documents/{doc_id}",
                    headers={"X-Organization-Id": org_id},
                )
                assert del_res.status_code == 200
            return res

    worker = _full_pipeline_worker(
        worker_session_factory,
        settings,
        ai_provider=_ArchiveDuringExtractAI(),
    )
    assert await worker.run_once(include_maintenance=False) == 1  # parse_document
    assert await worker.run_once(include_maintenance=False) == 1  # classify_extract

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_row = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "archived" and doc_row[1] is not None
        assert (
            await db.execute(
                text("SELECT count(*) FROM public.review_tasks WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one() == 0
        assert (
            await db.execute(
                text("SELECT count(*) FROM public.extracted_fields WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one() == 0
        assert (
            await db.execute(
                text("SELECT count(*) FROM public.ai_runs WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one() == 0
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0


async def test_archiving_during_indexing_prevents_chunk_creation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scenario 6: Archiving during embedding generation inserts zero RAG chunks."""
    settings = get_test_settings()
    org_id, doc_id = await _register_org_and_upload(
        client,
        email="race-index@example.com",
        org_name="Race Index Org",
        filename="indexable.txt",
        content=b"Confidential policy agreement clause regarding retention.",
    )

    class _ArchiveDuringEmbedAI(DeterministicAIProvider):
        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            res = await super().embed_texts(texts)
            del_res = await client.delete(
                f"/api/v1/documents/{doc_id}",
                headers={"X-Organization-Id": org_id},
            )
            assert del_res.status_code == 200
            return res

    worker = _full_pipeline_worker(
        worker_session_factory,
        settings,
        ai_provider=_ArchiveDuringEmbedAI(),
    )
    assert await worker.run_once(include_maintenance=False) == 1  # parse_document
    assert await worker.run_once(include_maintenance=False) == 1  # classify_extract (prio 5)
    assert await worker.run_once(include_maintenance=False) == 1  # index_document (prio 3)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_row = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "archived" and doc_row[1] is not None
        assert (
            await db.execute(
                text("SELECT count(*) FROM public.document_chunks WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one() == 0
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0


async def test_archive_cancellation_preserves_terminal_unrelated_and_other_docs(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scenarios 7-10: Cancel pending/claimed jobs; keep terminal & active safe."""
    settings = get_test_settings()
    org_a_id, doc_a1_id = await _register_org_and_upload(
        client,
        email="cancel-a@example.com",
        org_name="Cancel Org A",
        filename="archive-me.txt",
        content=b"Doc A1 content",
    )
    up_a2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_a_id},
        files={
            "file": (
                "active-a2.txt",
                (
                    b"Vendor: Globex\nInvoice Number: INV-ACT-2\n"
                    b"Date: 2026-12-02\nSubtotal: $100.00\nTax: $10.00\nTotal: $999.00\n"
                ),
                "text/plain",
            )
        },
    )
    assert up_a2.status_code == 201
    doc_a2_id = up_a2.json()["id"]

    # Second org B with its own active document (using a distinct login, then re-sign in as A)
    org_b_id, doc_b1_id = await _register_org_and_upload(
        client,
        email="cancel-b@example.com",
        org_name="Cancel Org B",
        filename="other-org-b.txt",
        content=b"Doc B1 content",
    )
    login_a = await client.post(
        "/api/v1/auth/login",
        json={"email": "cancel-a@example.com", "password": "Password123!"},
    )
    assert login_a.status_code == 200

    # Shape Doc A1 jobs: completed, already-dead, running (claimed), pending, and unrelated noop
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_a_id))
        await db.execute(
            text(
                "UPDATE public.processing_jobs SET status = 'completed', fencing_token = 1 "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_a1_id},
        )
        await db.execute(
            text(
                "UPDATE public.job_idempotency_keys SET status_snapshot = 'completed' "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_a1_id},
        )
        await db.commit()

    from app.processing.repository import JobRepository

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_a_id))
        for jt, sha in (
            ("index_document", "dead-sha"),
            ("classify_extract", "pending-sha"),
            ("noop", "noop-sha"),
        ):
            created, _, _, _ = await JobRepository.enqueue_idempotent(
                db,
                organization_id=uuid.UUID(org_a_id),
                document_id=uuid.UUID(doc_a1_id),
                document_ver=1,
                job_type=jt,
                content_sha256=sha,
                payload={},
            )
            assert created is True

        # Claimed running job on Doc A1 + pre-existing dead job
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'dead', fencing_token = 4, last_error = 'prior failure' "
                "WHERE document_id = :d AND job_type = 'index_document'"
            ),
            {"d": doc_a1_id},
        )
        await db.execute(
            text(
                "UPDATE public.job_idempotency_keys SET status_snapshot = 'dead' "
                "WHERE document_id = :d AND job_type = 'index_document'"
            ),
            {"d": doc_a1_id},
        )

        # Enqueue a fresh claimed (running) index_document job for Doc A1
        created_run, _, _, run_job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=uuid.UUID(org_a_id),
            document_id=uuid.UUID(doc_a1_id),
            document_ver=1,
            job_type="index_document",
            content_sha256="running-sha",
            payload={},
        )
        assert created_run is True
        assert run_job is not None
        running_job_id = run_job.id
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'running', locked_by = 'external-w', fencing_token = 2, "
                "lease_expires_at = pg_catalog.now() + interval '120 seconds' "
                "WHERE id = :jid"
            ),
            {"jid": running_job_id},
        )
        await db.commit()

    # Archive Doc A1
    del_res = await client.delete(
        f"/api/v1/documents/{doc_a1_id}",
        headers={"X-Organization-Id": org_a_id},
    )
    assert del_res.status_code == 200

    # Verify stale running worker cannot complete the cancelled claimed job (fencing bumped)
    stale_worker = _full_pipeline_worker(worker_session_factory, settings)
    stale_worker.worker_id = "external-w"
    with pytest.raises(StaleLeaseError):
        await stale_worker.complete_job(
            ClaimedJob(
                id=running_job_id,
                organization_id=uuid.UUID(org_a_id),
                document_id=uuid.UUID(doc_a1_id),
                document_ver=1,
                job_type="index_document",
                idempotency_key=f"{doc_a1_id}:1:index_document:running-sha:r0",
                payload={},
                attempts=1,
                max_attempts=5,
                fencing_token=2,
            )
        )

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_a_id))
        rows = (
            (
                await db.execute(
                    text(
                        "SELECT id, job_type, status::text, locked_by, fencing_token, last_error, "
                        "idempotency_key "
                        "FROM public.processing_jobs WHERE document_id = :d ORDER BY id"
                    ),
                    {"d": doc_a1_id},
                )
            )
            .mappings()
            .all()
        )
        by_key = {r["idempotency_key"]: r for r in rows}

        # Completed job preserved
        parse_r = next(r for r in rows if r["job_type"] == "parse_document")
        assert parse_r["status"] == "completed" and parse_r["fencing_token"] == 1

        # Prior dead job preserved untouched
        prior_dead = by_key[f"{doc_a1_id}:1:index_document:dead-sha:r0"]
        assert prior_dead["status"] == "dead"
        assert prior_dead["fencing_token"] == 4
        assert prior_dead["last_error"] == "prior failure"

        # Pending classify_extract and running index_document cancelled cleanly
        pend_cancelled = by_key[f"{doc_a1_id}:1:classify_extract:pending-sha:r0"]
        assert pend_cancelled["status"] == "dead"
        assert pend_cancelled["fencing_token"] == 1
        assert "archived" in (pend_cancelled["last_error"] or "").lower()

        run_cancelled = by_key[f"{doc_a1_id}:1:index_document:running-sha:r0"]
        assert run_cancelled["status"] == "dead"
        assert run_cancelled["locked_by"] is None
        assert run_cancelled["fencing_token"] == 3

        # Unrelated noop job untouched
        noop_r = by_key[f"{doc_a1_id}:1:noop:noop-sha:r0"]
        assert noop_r["status"] == "pending" and noop_r["fencing_token"] == 0

        # Verify idempotency tombstones match cancelled, terminal, and unrelated job states
        idem_rows = (
            (
                await db.execute(
                    text(
                        "SELECT idempotency_key, status_snapshot "
                        "FROM public.job_idempotency_keys WHERE document_id = :d"
                    ),
                    {"d": doc_a1_id},
                )
            )
            .mappings()
            .all()
        )
        idem_by_key = {r["idempotency_key"]: r["status_snapshot"] for r in idem_rows}
        assert idem_by_key[parse_r["idempotency_key"]] == "completed"
        assert idem_by_key[f"{doc_a1_id}:1:index_document:dead-sha:r0"] == "dead"
        assert idem_by_key[f"{doc_a1_id}:1:classify_extract:pending-sha:r0"] == "dead"
        assert idem_by_key[f"{doc_a1_id}:1:index_document:running-sha:r0"] == "dead"
        assert idem_by_key[f"{doc_a1_id}:1:noop:noop-sha:r0"] == "pending"

        # Sibling active Doc A2 job untouched
        a2_parse = (
            await db.execute(
                text("SELECT status::text FROM public.processing_jobs WHERE document_id = :d"),
                {"d": doc_a2_id},
            )
        ).scalar_one()
        assert a2_parse == "pending"

        # Cross-tenant Org B Doc B1 untouched
        await set_tenant_context(db, uuid.UUID(org_b_id))
        b1_parse = (
            await db.execute(
                text("SELECT status::text FROM public.processing_jobs WHERE document_id = :d"),
                {"d": doc_b1_id},
            )
        ).scalar_one()
        assert b1_parse == "pending"

    # Active Doc A2 continues to process normally through parse -> extract -> index
    pipeline_worker = _full_pipeline_worker(worker_session_factory, settings)
    for _ in range(8):
        if await pipeline_worker.run_once(include_maintenance=False) == 0:
            break

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_a_id))
        a2_status = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc_a2_id},
            )
        ).scalar_one()
        assert a2_status == "needs_review"
        assert (
            await db.execute(
                text("SELECT count(*) FROM public.document_chunks WHERE document_id = :d"),
                {"d": doc_a2_id},
            )
        ).scalar_one() >= 1


async def test_concurrent_fail_job_and_archive_avoid_deadlock(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Section 3B: Concurrent fail_job and delete_document share doc-first lock order."""
    from app.processing.repository import JobRepository

    org_id, doc_id = await _register_org_and_upload(
        client, email="deadlock-test@example.com", org_name="Deadlock Safety Org"
    )
    worker = JobWorker(worker_session_factory, worker_id="deadlock-w")
    claimed = await worker.claim_batch(batch_size=1)
    assert len(claimed) == 1
    job = claimed[0]

    archive_holds_doc_lock = asyncio.Event()
    orig_cancel = JobRepository.cancel_document_pipeline_jobs

    async def _synchronized_cancel(*args: Any, **kwargs: Any) -> int:
        archive_holds_doc_lock.set()
        # Wait deterministically until fail_job is blocked on PostgreSQL's Lock wait
        for _ in range(40):
            async with admin_session_factory() as probe_db:
                blocked = (
                    await probe_db.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "  AND pid <> pg_backend_pid() "
                            "  AND wait_event_type = 'Lock'"
                        )
                    )
                ).scalar_one()
            if blocked >= 1:
                break
            await asyncio.sleep(0.025)
        return await orig_cancel(*args, **kwargs)

    monkeypatch.setattr(JobRepository, "cancel_document_pipeline_jobs", _synchronized_cancel)

    async def _run_delete() -> None:
        res = await client.delete(
            f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id}
        )
        assert res.status_code == 200

    async def _run_fail() -> None:
        await archive_holds_doc_lock.wait()
        await worker.fail_job(job, error_msg="Terminal parse error", retryable=False)

    await asyncio.gather(_run_delete(), _run_fail())

    with pytest.raises(StaleLeaseError):
        await worker.complete_job(job)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_row = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "archived" and doc_row[1] is not None

        job_row = (
            await db.execute(
                text("SELECT status::text, locked_by FROM public.processing_jobs WHERE id = :jid"),
                {"jid": job.id},
            )
        ).one()
        assert job_row[0] == "dead" and job_row[1] is None

        snap = (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE organization_id = :o AND idempotency_key = :k"
                ),
                {"o": org_id, "k": job.idempotency_key},
            )
        ).scalar_one()
        assert snap == "dead"


async def test_post_tx2_archive_and_genuine_stale_lease_handling(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Section 3C: Post-TX2 archive vs genuine stale lease log cleanly without crashing worker."""
    settings = get_test_settings()
    storage = LocalStorageBackend(settings.local_storage_dir)
    org_id, doc1_id = await _register_org_and_upload(
        client, email="post-tx2-race@example.com", org_name="Post TX2 Org"
    )

    class _PostTX2HookWorker(JobWorker):
        def __init__(
            self,
            *args: Any,
            on_before_complete: Callable[[ClaimedJob], Awaitable[None]],
            **kwargs: Any,
        ) -> None:
            super().__init__(*args, **kwargs)
            self._on_before_complete = on_before_complete

        async def complete_job(self, job: ClaimedJob) -> None:
            await self._on_before_complete(job)
            await super().complete_job(job)

    def _parsed_logs(raw: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("{"):
                events.append(json.loads(line))
        return events

    # 1. Archive and cancel running job right after TX2 commits, before complete_job()
    async def _archive_before_complete(job: ClaimedJob) -> None:
        del_res = await client.delete(
            f"/api/v1/documents/{job.document_id}",
            headers={"X-Organization-Id": str(job.organization_id)},
        )
        assert del_res.status_code == 200

    worker1 = _PostTX2HookWorker(
        worker_session_factory,
        worker_id="post-tx2-w1",
        on_before_complete=_archive_before_complete,
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j,
                session_factory=worker_session_factory,
                storage=storage,
                enable_ocr=False,
                execution_lease_ttl_seconds=settings.org_execution_lease_ttl_seconds,
            )
        },
    )
    capsys.readouterr()
    assert await worker1.run_once(include_maintenance=False) == 1
    logs1 = _parsed_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_job_cancelled_archived" and ev.get("level") == "info"
        for ev in logs1
    )
    assert not any(ev.get("level") == "error" for ev in logs1)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc1 = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc1_id},
            )
        ).one()
        assert doc1[0] == "archived" and doc1[1] is not None
        p_job = (
            await db.execute(
                text(
                    "SELECT status::text, idempotency_key FROM public.processing_jobs "
                    "WHERE document_id = :d AND job_type = 'parse_document'"
                ),
                {"d": doc1_id},
            )
        ).one()
        assert p_job[0] == "dead"
        assert (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE organization_id = :o AND idempotency_key = :k"
                ),
                {"o": org_id, "k": p_job[1]},
            )
        ).scalar_one() == "dead"

    # 2. Genuine stale lease (reaper resets job to pending on active doc) -> warning, no crash
    up2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("reaped-active.txt", b"Active reaped doc text", "text/plain")},
    )
    assert up2.status_code == 201
    doc2_id = up2.json()["id"]

    async def _reap_before_complete(job: ClaimedJob) -> None:
        async with admin_session_factory() as db:
            await set_tenant_context(db, job.organization_id)
            await db.execute(
                text(
                    "UPDATE public.processing_jobs "
                    "SET status = 'pending', locked_by = NULL, lease_expires_at = NULL, "
                    "fencing_token = fencing_token + 1 "
                    "WHERE id = :jid"
                ),
                {"jid": job.id},
            )
            await db.commit()

    worker2 = _PostTX2HookWorker(
        worker_session_factory,
        worker_id="post-tx2-w2",
        on_before_complete=_reap_before_complete,
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j,
                session_factory=worker_session_factory,
                storage=storage,
                enable_ocr=False,
                execution_lease_ttl_seconds=settings.org_execution_lease_ttl_seconds,
            )
        },
    )
    capsys.readouterr()
    assert await worker2.run_once(include_maintenance=False) == 1
    logs2 = _parsed_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_job_stale_lease" and ev.get("level") == "warning" for ev in logs2
    )
    assert not any(ev.get("event") == "worker_job_cancelled_archived" for ev in logs2)
    assert not any(ev.get("level") == "error" for ev in logs2)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc2_status = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc2_id},
            )
        ).scalar_one()
        assert doc2_status == "parsed"


def _parse_json_logs(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("{"):
            events.append(json.loads(line))
    return events


async def test_heartbeat_cancellation_archive_org_deactivation_and_reaper(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Heartbeat cancels only handler_task cleanly across archive, org deactivation, and reaper."""
    monkeypatch.setattr("app.processing.worker.compute_worker_heartbeat_interval", lambda _: 0.01)
    settings = get_test_settings()
    storage = LocalStorageBackend(settings.local_storage_dir)

    allow_heartbeat = asyncio.Event()
    entered_by_doc: dict[str, asyncio.Event] = {}
    finally_by_doc: dict[str, asyncio.Event] = {}
    blocked_docs: set[str] = set()

    class _ControlledHeartbeatWorker(JobWorker):
        async def extend_lease(self, job: ClaimedJob) -> bool:
            await allow_heartbeat.wait()
            return await super().extend_lease(job)

    async def _parse_or_block(job: ClaimedJob) -> None:
        doc_key = str(job.document_id)
        if doc_key not in blocked_docs:
            await handle_parse_document(
                job,
                session_factory=worker_session_factory,
                storage=storage,
                enable_ocr=False,
                execution_lease_ttl_seconds=settings.org_execution_lease_ttl_seconds,
            )
            return

        async with worker_session_factory() as db:
            lease_id, _ = await acquire_execution_lease(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
                kind="worker_external",
                holder_id=f"parse:{job.id}",
                ttl_seconds=settings.org_execution_lease_ttl_seconds,
            )
            await db.commit()
        entered_by_doc[doc_key].set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.shield(
                release_execution_lease(
                    worker_session_factory,
                    organization_id=job.organization_id,
                    lease_id=lease_id,
                )
            )
            finally_by_doc[doc_key].set()

    worker = _ControlledHeartbeatWorker(
        worker_session_factory,
        worker_id="hb-iso-w",
        handlers={"parse_document": _parse_or_block},
    )

    # 1. Archive during active handler -> lease lost, handler cancelled, run_once survives
    org_id, doc1_id = await _register_org_and_upload(
        client, email="hb-arch@example.com", org_name="HB Archive Org"
    )
    up2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("hb-active-2.txt", b"Active second document", "text/plain")},
    )
    assert up2.status_code == 201
    doc2_id = up2.json()["id"]

    blocked_docs.add(doc1_id)
    entered_by_doc[doc1_id] = asyncio.Event()
    finally_by_doc[doc1_id] = asyncio.Event()

    capsys.readouterr()
    run1 = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(entered_by_doc[doc1_id].wait(), timeout=5)
    assert (
        await client.delete(f"/api/v1/documents/{doc1_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200
    allow_heartbeat.set()

    assert await asyncio.wait_for(run1, timeout=5) == 1
    assert finally_by_doc[doc1_id].is_set()
    logs1 = _parse_json_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_job_cancelled_archived" and ev.get("level") == "info"
        for ev in logs1
    )
    assert not any(ev.get("level") == "error" for ev in logs1)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        d1 = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc1_id},
            )
        ).one()
        assert d1[0] == "archived" and d1[1] is not None
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0

    # Active sibling doc2 processes cleanly in the next run_once call
    assert await worker.run_once(include_maintenance=False) == 1
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        d2_status = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc2_id},
            )
        ).scalar_one()
        assert d2_status == "parsed"
        await db.execute(
            text(
                "DELETE FROM public.processing_jobs WHERE document_id = :d AND status = 'pending'"
            ),
            {"d": doc2_id},
        )
        await db.commit()

    # 2. Organization deactivation during handler -> parks job to pending without crashing worker
    org3_id, doc3_id = await _register_org_and_upload(
        client, email="hb-deact@example.com", org_name="HB Deact Org"
    )
    allow_heartbeat.clear()
    blocked_docs.add(doc3_id)
    entered_by_doc[doc3_id] = asyncio.Event()
    finally_by_doc[doc3_id] = asyncio.Event()

    capsys.readouterr()
    run3 = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(entered_by_doc[doc3_id].wait(), timeout=5)
    async with admin_session_factory() as db:
        await db.execute(
            text(
                "UPDATE public.organizations "
                "SET lifecycle_status = 'deactivating', lifecycle_generation = 2 "
                "WHERE id = :oid"
            ),
            {"oid": org3_id},
        )
        await db.commit()
    allow_heartbeat.set()

    assert await asyncio.wait_for(run3, timeout=5) == 1
    assert finally_by_doc[doc3_id].is_set()
    logs3 = _parse_json_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_job_parked_org_deactivating" and ev.get("level") == "info"
        for ev in logs3
    )
    assert not any(ev.get("level") == "error" for ev in logs3)
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org3_id))
        j3 = (
            await db.execute(
                text(
                    "SELECT status::text, attempts, locked_by "
                    "FROM public.processing_jobs WHERE document_id = :d"
                ),
                {"d": doc3_id},
            )
        ).one()
        assert j3[0] == "pending" and j3[1] == 0 and j3[2] is None

    # 3. Genuine reaper/lease loss -> logs warning and does not crash worker loop
    org4_id, doc4_id = await _register_org_and_upload(
        client, email="hb-reaper@example.com", org_name="HB Reaper Org"
    )
    allow_heartbeat.clear()
    blocked_docs.add(doc4_id)
    entered_by_doc[doc4_id] = asyncio.Event()
    finally_by_doc[doc4_id] = asyncio.Event()

    capsys.readouterr()
    run4 = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(entered_by_doc[doc4_id].wait(), timeout=5)
    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org4_id))
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'pending', locked_by = NULL, lease_expires_at = NULL, "
                "fencing_token = fencing_token + 1 "
                "WHERE document_id = :d"
            ),
            {"d": doc4_id},
        )
        await db.commit()
    allow_heartbeat.set()

    assert await asyncio.wait_for(run4, timeout=5) == 1
    assert finally_by_doc[doc4_id].is_set()
    logs4 = _parse_json_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_job_stale_lease" and ev.get("level") == "warning" for ev in logs4
    )
    assert not any(ev.get("event") == "worker_job_cancelled_archived" for ev in logs4)
    assert not any(ev.get("level") == "error" for ev in logs4)


async def test_run_worker_forever_survives_heartbeat_archive_and_shuts_down_cleanly(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_worker_forever stays alive across archive cancellation and exits on external cancel."""
    monkeypatch.setattr("app.processing.worker.compute_worker_heartbeat_interval", lambda _: 0.01)
    dispose_calls = {"count": 0}
    target_engine: dict[str, AsyncEngine | None] = {"eng": None}
    orig_class_dispose = AsyncEngine.dispose

    def _capture_engine(*args: Any, **kwargs: Any) -> AsyncEngine:
        eng = build_engine(*args, **kwargs)
        target_engine["eng"] = eng
        return eng

    async def _spied_dispose(self: AsyncEngine, close: bool = True) -> None:
        if self is target_engine["eng"]:
            dispose_calls["count"] += 1
        await orig_class_dispose(self, close=close)

    monkeypatch.setattr("app.processing.worker.build_engine", _capture_engine)
    monkeypatch.setattr(AsyncEngine, "dispose", _spied_dispose)

    cfg = get_test_settings().model_copy(
        update={
            "worker_poll_interval_seconds": 0.02,
            "worker_reaper_interval_seconds": 60.0,
        }
    )
    storage = LocalStorageBackend(cfg.local_storage_dir)

    org_id, doc1_id = await _register_org_and_upload(
        client, email="forever-hb@example.com", org_name="Forever HB Org"
    )
    doc1_started = asyncio.Event()
    doc1_finally = asyncio.Event()
    doc2_parsed = asyncio.Event()
    doc3_started = asyncio.Event()
    doc3_finally = asyncio.Event()
    state: dict[str, str] = {"doc2": "", "doc3": ""}

    async def _forever_handler(job: ClaimedJob) -> None:
        doc_key = str(job.document_id)
        if doc_key in {doc1_id, state["doc3"]}:
            is_doc1 = doc_key == doc1_id
            async with worker_session_factory() as db:
                lease_id, _ = await acquire_execution_lease(
                    db,
                    organization_id=job.organization_id,
                    expected_generation=job.org_lifecycle_generation,
                    kind="worker_external",
                    holder_id=f"parse:{job.id}",
                    ttl_seconds=cfg.org_execution_lease_ttl_seconds,
                )
                await db.commit()
            (doc1_started if is_doc1 else doc3_started).set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.shield(
                    release_execution_lease(
                        worker_session_factory,
                        organization_id=job.organization_id,
                        lease_id=lease_id,
                    )
                )
                (doc1_finally if is_doc1 else doc3_finally).set()
        else:
            await handle_parse_document(
                job,
                session_factory=worker_session_factory,
                storage=storage,
                enable_ocr=False,
                execution_lease_ttl_seconds=cfg.org_execution_lease_ttl_seconds,
            )
            if doc_key == state["doc2"]:
                doc2_parsed.set()

    async def _noop_downstream(_job: ClaimedJob) -> None:
        return None

    stop_evt = asyncio.Event()
    worker_task = asyncio.create_task(
        run_worker_forever(
            cfg,
            handlers={
                "parse_document": _forever_handler,
                "classify_extract": _noop_downstream,
                "index_document": _noop_downstream,
            },
            stop_event=stop_evt,
        )
    )
    try:
        # 1. Archive doc1 while handler blocks -> worker loop survives and later processes doc2
        done, pending = await asyncio.wait(
            {asyncio.create_task(doc1_started.wait()), worker_task},
            timeout=5,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if worker_task in done:
            exc = worker_task.exception() if not worker_task.cancelled() else None
            raise AssertionError(f"worker_task exited unexpectedly: {exc!r}")
        for p in pending:
            if p is not worker_task:
                p.cancel()
        if not doc1_started.is_set():
            raise TimeoutError("doc1_started was not set within timeout")
        assert (
            await client.delete(
                f"/api/v1/documents/{doc1_id}", headers={"X-Organization-Id": org_id}
            )
        ).status_code == 200
        await asyncio.wait_for(doc1_finally.wait(), timeout=5)
        assert not worker_task.done()

        up2 = await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("forever-doc2.txt", b"Active doc2 survives archive", "text/plain")},
        )
        assert up2.status_code == 201
        state["doc2"] = up2.json()["id"]
        await asyncio.wait_for(doc2_parsed.wait(), timeout=5)
        assert not worker_task.done()

        # 2. Genuine external shutdown cancellation still propagates CancelledError + cleanup
        up3 = await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("forever-doc3.txt", b"Shutdown test doc3", "text/plain")},
        )
        assert up3.status_code == 201
        state["doc3"] = up3.json()["id"]
        await asyncio.wait_for(doc3_started.wait(), timeout=5)

        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker_task, timeout=5)
        assert doc3_finally.is_set()
        assert dispose_calls["count"] == 1

        async with admin_session_factory() as db:
            assert (
                await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
            ).scalar_one() == 0
    finally:
        if not worker_task.done():
            worker_task.cancel()
            with contextlib.suppress(BaseException):
                await worker_task


async def test_external_shutdown_with_cleanup_failure_logs_and_propagates_cancel(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cleanup RuntimeError during external shutdown is logged without masking CancelledError."""
    dispose_calls = {"count": 0}
    target_engine: dict[str, AsyncEngine | None] = {"eng": None}
    orig_class_dispose = AsyncEngine.dispose

    def _capture_engine(*args: Any, **kwargs: Any) -> AsyncEngine:
        eng = build_engine(*args, **kwargs)
        target_engine["eng"] = eng
        return eng

    async def _spied_dispose(self: AsyncEngine, close: bool = True) -> None:
        if self is target_engine["eng"]:
            dispose_calls["count"] += 1
        await orig_class_dispose(self, close=close)

    monkeypatch.setattr("app.processing.worker.build_engine", _capture_engine)
    monkeypatch.setattr(AsyncEngine, "dispose", _spied_dispose)

    cfg = get_test_settings().model_copy(
        update={
            "worker_poll_interval_seconds": 0.02,
            "worker_reaper_interval_seconds": 60.0,
        }
    )
    org_id, doc_id = await _register_org_and_upload(
        client, email="ext-cleanup-err@example.com", org_name="Ext Cleanup Err Org"
    )
    handler_entered = asyncio.Event()

    async def _failing_cleanup_handler(job: ClaimedJob) -> None:
        async with worker_session_factory() as db:
            lease_id, _ = await acquire_execution_lease(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
                kind="worker_external",
                holder_id=f"parse:{job.id}",
                ttl_seconds=cfg.org_execution_lease_ttl_seconds,
            )
            await db.commit()
        handler_entered.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.shield(
                release_execution_lease(
                    worker_session_factory,
                    organization_id=job.organization_id,
                    lease_id=lease_id,
                )
            )
            raise RuntimeError("Simulated cleanup failure during shutdown")

    stop_evt = asyncio.Event()
    worker_task = asyncio.create_task(
        run_worker_forever(
            cfg,
            handlers={"parse_document": _failing_cleanup_handler},
            stop_event=stop_evt,
        )
    )
    try:
        await asyncio.wait_for(handler_entered.wait(), timeout=5)
        capsys.readouterr()
        worker_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker_task, timeout=5)

        logs = _parse_json_logs(capsys.readouterr().out)
        assert any(
            ev.get("event") == "worker_handler_cleanup_failed"
            and ev.get("level") == "warning"
            and ev.get("job_type") == "parse_document"
            and ev.get("document_id") == doc_id
            and ev.get("error_type") == "RuntimeError"
            for ev in logs
        )
        assert dispose_calls["count"] == 1
        async with admin_session_factory() as db:
            assert (
                await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
            ).scalar_one() == 0
    finally:
        if not worker_task.done():
            worker_task.cancel()
            with contextlib.suppress(BaseException):
                await worker_task


async def test_archive_heartbeat_cancel_with_cleanup_failure_logs_and_keeps_worker_alive(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cleanup RuntimeError during archive heartbeat cancel logs visibly without crashing loop."""
    monkeypatch.setattr("app.processing.worker.compute_worker_heartbeat_interval", lambda _: 0.01)
    settings = get_test_settings()
    allow_heartbeat = asyncio.Event()
    handler_entered = asyncio.Event()

    class _ControlledHBWorker(JobWorker):
        async def extend_lease(self, job: ClaimedJob) -> bool:
            await allow_heartbeat.wait()
            return await super().extend_lease(job)

    async def _failing_archive_cleanup_handler(job: ClaimedJob) -> None:
        async with worker_session_factory() as db:
            lease_id, _ = await acquire_execution_lease(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
                kind="worker_external",
                holder_id=f"parse:{job.id}",
                ttl_seconds=settings.org_execution_lease_ttl_seconds,
            )
            await db.commit()
        handler_entered.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.shield(
                release_execution_lease(
                    worker_session_factory,
                    organization_id=job.organization_id,
                    lease_id=lease_id,
                )
            )
            raise RuntimeError("Simulated cleanup failure during archive cancel")

    org_id, doc_id = await _register_org_and_upload(
        client, email="arch-cleanup-err@example.com", org_name="Archive Cleanup Err Org"
    )
    worker = _ControlledHBWorker(
        worker_session_factory,
        worker_id="arch-cleanup-w",
        handlers={"parse_document": _failing_archive_cleanup_handler},
    )

    run_task = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(handler_entered.wait(), timeout=5)
    assert (
        await client.delete(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200
    capsys.readouterr()
    allow_heartbeat.set()

    assert await asyncio.wait_for(run_task, timeout=5) == 1
    logs = _parse_json_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_handler_cleanup_failed"
        and ev.get("level") == "warning"
        and ev.get("job_type") == "parse_document"
        and ev.get("document_id") == doc_id
        and ev.get("error_type") == "RuntimeError"
        for ev in logs
    )
    assert any(
        ev.get("event") == "worker_job_cancelled_archived" and ev.get("level") == "info"
        for ev in logs
    )
    assert not any(ev.get("level") == "error" for ev in logs)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_row = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "archived" and doc_row[1] is not None

        job_row = (
            await db.execute(
                text(
                    "SELECT status::text, idempotency_key FROM public.processing_jobs "
                    "WHERE document_id = :d"
                ),
                {"d": doc_id},
            )
        ).one()
        assert job_row[0] == "dead"
        assert (
            await db.execute(
                text(
                    "SELECT status_snapshot FROM public.job_idempotency_keys "
                    "WHERE organization_id = :o AND idempotency_key = :k"
                ),
                {"o": org_id, "k": job_row[1]},
            )
        ).scalar_one() == "dead"
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0


async def test_ordinary_handler_error_before_heartbeat_cancel_reaches_fail_job(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ordinary handler RuntimeError finished before heartbeat cancel routes to fail_job."""
    monkeypatch.setattr("app.processing.worker.compute_worker_heartbeat_interval", lambda _: 0.0)
    handler_entered = asyncio.Event()
    extend_entered = asyncio.Event()
    allow_handler_fail = asyncio.Event()
    allow_extend_return = asyncio.Event()
    cancel_observations: list[tuple[bool, bool, int]] = []
    fail_calls: list[bool] = []

    class _RacingHBWorker(JobWorker):
        async def extend_lease(self, job: ClaimedJob) -> bool:
            extend_entered.set()
            await allow_extend_return.wait()
            return False

        async def _heartbeat_loop(
            self,
            job: ClaimedJob,
            work_task: asyncio.Task[None],
            cancel_state: dict[str, bool],
        ) -> None:
            orig_cancel = work_task.cancel

            def _spied_cancel(msg: Any = None) -> bool:
                res = orig_cancel(msg)
                cancel_observations.append((res, work_task.done(), work_task.cancelling()))
                return res

            work_task.cancel = _spied_cancel  # type: ignore[method-assign]
            try:
                await super()._heartbeat_loop(job, work_task, cancel_state)
            finally:
                work_task.cancel = orig_cancel  # type: ignore[method-assign]

        async def fail_job(
            self,
            job: ClaimedJob,
            *,
            error_msg: str,
            retryable: bool = True,
        ) -> None:
            fail_calls.append(retryable)
            await super().fail_job(job, error_msg=error_msg, retryable=retryable)

    async def _ordinary_failing_handler(job: ClaimedJob) -> None:
        handler_entered.set()
        await allow_handler_fail.wait()
        raise RuntimeError("Ordinary handler failure before heartbeat cancel")

    org_id, doc_id = await _register_org_and_upload(
        client, email="case-b1-race@example.com", org_name="Case B1 Race Org"
    )
    worker = _RacingHBWorker(
        worker_session_factory,
        worker_id="case-b1-w",
        handlers={"parse_document": _ordinary_failing_handler},
    )

    run_task = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(handler_entered.wait(), timeout=5)
    await asyncio.wait_for(extend_entered.wait(), timeout=5)
    capsys.readouterr()

    # Wake handler first so it raises and marks handler_task done before heartbeat runs
    # work_task.cancel() on the same ready-queue pass prior to process_one resuming.
    allow_handler_fail.set()
    allow_extend_return.set()

    assert await asyncio.wait_for(run_task, timeout=5) == 1
    assert cancel_observations == [(False, True, 0)]
    assert fail_calls == [True]

    logs = _parse_json_logs(capsys.readouterr().out)
    assert any(ev.get("event") == "worker_job_failed" for ev in logs)
    assert any(ev.get("event") == "worker_job_retry_scheduled" for ev in logs)
    assert not any(ev.get("event") == "worker_handler_cleanup_failed" for ev in logs)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        job_row = (
            await db.execute(
                text(
                    "SELECT status::text, attempts, last_error FROM public.processing_jobs "
                    "WHERE document_id = :d"
                ),
                {"d": doc_id},
            )
        ).one()
        assert job_row[0] == "pending"
        assert job_row[1] == 1
        assert "Ordinary handler failure before heartbeat cancel" in (job_row[2] or "")

        # Also verify dead-letter + document failure when attempts reach max_attempts.
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET max_attempts = 2, run_at = pg_catalog.now() "
                "WHERE document_id = :d"
            ),
            {"d": doc_id},
        )
        await db.commit()

    handler_entered.clear()
    extend_entered.clear()
    allow_handler_fail.clear()
    allow_extend_return.clear()

    run_task_2 = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(handler_entered.wait(), timeout=5)
    await asyncio.wait_for(extend_entered.wait(), timeout=5)
    capsys.readouterr()
    allow_handler_fail.set()
    allow_extend_return.set()

    assert await asyncio.wait_for(run_task_2, timeout=5) == 1
    assert cancel_observations == [(False, True, 0), (False, True, 0)]
    assert fail_calls == [True, True]

    logs_2 = _parse_json_logs(capsys.readouterr().out)
    assert any(ev.get("event") == "worker_job_dead" for ev in logs_2)
    assert not any(ev.get("event") == "worker_handler_cleanup_failed" for ev in logs_2)

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        dead_row = (
            await db.execute(
                text(
                    "SELECT status::text, attempts FROM public.processing_jobs "
                    "WHERE document_id = :d"
                ),
                {"d": doc_id},
            )
        ).one()
        assert dead_row[0] == "dead"
        assert dead_row[1] == 2
        doc_status = (
            await db.execute(
                text("SELECT status::text FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()
        assert doc_status == "failed"


async def test_ordinary_handler_error_before_external_cancel_not_mislogged_as_cleanup(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """External cancellation after handler RuntimeError completion preserves cancel semantics."""
    handler_entered = asyncio.Event()
    allow_handler_fail = asyncio.Event()
    observed_handler_state: list[tuple[bool, int]] = []

    class _SpyCancelWorker(JobWorker):
        async def _await_cancelled_handler(
            self, job: ClaimedJob, handler_task: asyncio.Task[None] | None
        ) -> None:
            assert handler_task is not None
            observed_handler_state.append((handler_task.done(), handler_task.cancelling()))
            await super()._await_cancelled_handler(job, handler_task)

    async def _ordinary_failing_handler(job: ClaimedJob) -> None:
        handler_entered.set()
        await allow_handler_fail.wait()
        raise RuntimeError("Ordinary handler failure before external cancel")

    await _register_org_and_upload(
        client, email="case-b2-race@example.com", org_name="Case B2 Race Org"
    )
    worker = _SpyCancelWorker(
        worker_session_factory,
        worker_id="case-b2-w",
        handlers={"parse_document": _ordinary_failing_handler},
    )

    run_task = asyncio.create_task(worker.run_once(include_maintenance=False))
    await asyncio.wait_for(handler_entered.wait(), timeout=5)
    capsys.readouterr()

    # Let handler finish with RuntimeError on the next tick, then cancel run_task
    # before process_one executes fail_job.
    allow_handler_fail.set()
    await asyncio.sleep(0)
    run_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run_task, timeout=5)

    assert observed_handler_state == [(True, 0)]
    logs = _parse_json_logs(capsys.readouterr().out)
    assert any(
        ev.get("event") == "worker_job_failed_before_cancellation"
        and ev.get("level") == "warning"
        and ev.get("error_type") == "RuntimeError"
        for ev in logs
    )
    assert not any(ev.get("event") == "worker_handler_cleanup_failed" for ev in logs)


async def test_reconcile_expired_upload_intents_races_with_upload_completion_and_org_lifecycle(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Upload-intent reconciliation preserves committed uploads and respects deactivation."""
    from datetime import UTC, datetime, timedelta

    from app.auth.repository import AuthRepository
    from app.organizations.service import OrganizationService
    from app.processing.reaper import reconcile_expired_upload_intents, run_reaper_cycle

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "reconcile-race@example.com",
            "full_name": "Reconcile Race",
            "password": "Password123!",
        },
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Reconcile Race Org"})
    assert org_res.status_code == 201
    org_data = org_res.json()
    org_id = uuid.UUID(org_data["id"])

    # 1. Completed upload whose document_version already exists must NOT have its blob deleted
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": str(org_id)},
        files={"file": ("committed_doc.txt", b"Committed invoice body", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = uuid.UUID(up.json()["id"])

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        ver_key = (
            await db.execute(
                text("SELECT storage_key FROM public.document_versions WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()
        committed_intent_id = uuid.uuid4()
        await db.execute(
            text(
                "INSERT INTO public.upload_intents "
                "(intent_id, organization_id, document_id, storage_key, status, expires_at) "
                "VALUES (:iid, :o, :d, :key, 'staging', :past)"
            ),
            {
                "iid": str(committed_intent_id),
                "o": str(org_id),
                "d": str(doc_id),
                "key": ver_key,
                "past": datetime.now(UTC) - timedelta(minutes=10),
            },
        )
        await db.commit()

    deleted_keys: list[str] = []

    async def _track_delete(key: str) -> None:
        deleted_keys.append(key)

    async with worker_session_factory() as wdb:
        aborted = await reconcile_expired_upload_intents(
            wdb, worker_id="reconciler-committed", delete_object=_track_delete
        )
    assert aborted == 0
    assert deleted_keys == []

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        st = (
            await db.execute(
                text("SELECT status::text FROM public.upload_intents WHERE intent_id = :iid"),
                {"iid": str(committed_intent_id)},
            )
        ).scalar_one()
        assert st == "committed"

    # 2. Orphaned expired intent holds execution lease during delete_object so concurrent
    #    deactivate_organization waits cleanly in drain, and a second already-deactivating org skips
    orphan_intent_id = uuid.uuid4()
    orphan_doc_id = uuid.uuid4()
    orphan_key = f"orgs/{org_id}/docs/{orphan_doc_id}/v1/{orphan_intent_id}"
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.upload_intents "
                "(intent_id, organization_id, document_id, storage_key, status, expires_at) "
                "VALUES (:iid, :o, :d, :key, 'staging', :past)"
            ),
            {
                "iid": str(orphan_intent_id),
                "o": str(org_id),
                "d": str(orphan_doc_id),
                "key": orphan_key,
                "past": datetime.now(UTC) - timedelta(minutes=10),
            },
        )
        await db.commit()

    delete_entered = asyncio.Event()
    allow_delete_finish = asyncio.Event()

    async def _slow_delete(key: str) -> None:
        deleted_keys.append(key)
        delete_entered.set()
        await allow_delete_finish.wait()

    async with admin_session_factory() as db:
        admin_user = await AuthRepository.get_user_by_email(db, "reconcile-race@example.com")
        assert admin_user is not None

    async def _run_reconcile() -> int:
        async with worker_session_factory() as wdb:
            return await reconcile_expired_upload_intents(
                wdb, worker_id="reconciler-drain", lease_secs=120, delete_object=_slow_delete
            )

    rec_task = asyncio.create_task(_run_reconcile())
    await asyncio.wait_for(delete_entered.wait(), timeout=5)

    # Start org deactivation while delete_object is active; Drain must wait for execution lease!
    deact_task = asyncio.create_task(
        OrganizationService.deactivate_organization(
            admin_session_factory,
            org_id=org_id,
            actor=admin_user,
            confirm_name=org_data["name"],
            confirm_slug=org_data["slug"],
            current_password="Password123!",
            reason="Reconcile drain barrier test",
            drain_timeout_seconds=5.0,
        )
    )
    # Wait briefly until org enters 'deactivating' while reconciler still holds execution lease
    for _ in range(50):
        async with admin_session_factory() as db:
            row = (
                await db.execute(
                    text("SELECT lifecycle_status FROM public.organizations WHERE id = :o"),
                    {"o": str(org_id)},
                )
            ).one()
            if row[0] == "deactivating":
                break
        await asyncio.sleep(0.02)
    assert not deact_task.done()

    # Release delete_object -> reconciler commits 'aborted', drops lease, then deactivation finishes
    allow_delete_finish.set()
    rec_count, deact_org = await asyncio.gather(rec_task, deact_task)
    assert rec_count == 1
    assert deleted_keys == [orphan_key]
    assert deact_org.lifecycle_status == "deactivated"

    # 3. Expired intent in a deactivated org must NOT call delete_object and must stay safe
    deact_intent_id = uuid.uuid4()
    deact_key = f"orgs/{org_id}/docs/{uuid.uuid4()}/v1/{deact_intent_id}"
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.upload_intents "
                "(intent_id, organization_id, document_id, storage_key, status, expires_at) "
                "VALUES (:iid, :o, :d, :key, 'staging', :past)"
            ),
            {
                "iid": str(deact_intent_id),
                "o": str(org_id),
                "d": str(uuid.uuid4()),
                "key": deact_key,
                "past": datetime.now(UTC) - timedelta(minutes=10),
            },
        )
        await db.commit()

    deleted_keys.clear()
    async with worker_session_factory() as wdb:
        aborted_deact = await reconcile_expired_upload_intents(
            wdb, worker_id="reconciler-deact", delete_object=_track_delete
        )
    assert aborted_deact == 0
    assert deleted_keys == []

    # 4. Reaper final-attempt pipeline dead sync never resurrects an already-archived document
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "UPDATE public.documents "
                "SET status = 'archived'::public.document_status, deleted_at = pg_catalog.now() "
                "WHERE id = :d"
            ),
            {"d": doc_id},
        )
        await db.execute(
            text(
                "UPDATE public.processing_jobs "
                "SET status = 'running'::public.job_status, attempts = 5, max_attempts = 5, "
                "locked_by = 'dead-w', lease_expires_at = pg_catalog.now() - interval '1 minute' "
                "WHERE document_id = :d AND job_type = 'parse_document'"
            ),
            {"d": doc_id},
        )
        await db.commit()

    async with worker_session_factory() as wdb:
        reaped, _ = await run_reaper_cycle(wdb)
        assert reaped == 1

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        doc_row = (
            await db.execute(
                text("SELECT status::text, deleted_at FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "archived"
        assert doc_row[1] is not None
