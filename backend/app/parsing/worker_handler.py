"""Worker handler executing parse_document jobs and persisting DocumentPage records."""

import asyncio

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.service import AuditService
from app.core.database import set_tenant_context
from app.documents.models import Document, DocumentPage, DocumentStatus, DocumentVersion
from app.organizations.lifecycle import (
    acquire_execution_lease,
    release_execution_lease,
    verify_org_active_for_commit,
)
from app.parsing.pipeline import parse_document_bytes
from app.processing.repository import JobRepository
from app.processing.worker import ClaimedJob, NonRetryableJobError
from app.storage.backend import StorageBackend

logger = structlog.get_logger("docucentral.worker.parse")


async def handle_parse_document(
    job: ClaimedJob,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    storage: StorageBackend,
    enable_ocr: bool = True,
    execution_lease_ttl_seconds: int = 180,
) -> None:
    """Download document version bytes, parse pages/OCR, persist DocumentPage rows."""
    lease_id = None
    async with session_factory() as db:
        lease_id, _ = await acquire_execution_lease(
            db,
            organization_id=job.organization_id,
            expected_generation=job.org_lifecycle_generation,
            kind="worker_external",
            holder_id=f"parse:{job.id}",
            ttl_seconds=execution_lease_ttl_seconds,
        )
        doc = (
            await db.execute(
                select(Document).where(
                    Document.id == job.document_id,
                    Document.organization_id == job.organization_id,
                )
            )
        ).scalar_one_or_none()
        ver = (
            await db.execute(
                select(DocumentVersion).where(
                    DocumentVersion.document_id == job.document_id,
                    DocumentVersion.organization_id == job.organization_id,
                    DocumentVersion.version_number == job.document_ver,
                )
            )
        ).scalar_one_or_none()
        if doc is None or ver is None:
            await db.rollback()
            await release_execution_lease(
                session_factory, organization_id=job.organization_id, lease_id=lease_id
            )
            raise NonRetryableJobError("Target document or version no longer exists.")

        doc.status = DocumentStatus.PARSING
        storage_key = ver.storage_key
        mime_type = ver.mime_type
        content_sha256 = ver.content_sha256
        reprocess_seq = int(doc.metadata_json.get("reprocess_seq", 0))
        await db.commit()

    try:
        raw_bytes = await storage.get_bytes(storage_key)
        parsed = await asyncio.to_thread(
            parse_document_bytes,
            mime_type,
            raw_bytes,
            enable_ocr=enable_ocr,
        )

        async with session_factory() as db:
            await verify_org_active_for_commit(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
            )
            await set_tenant_context(db, job.organization_id)
            doc = (
                await db.execute(
                    select(Document).where(
                        Document.id == job.document_id,
                        Document.organization_id == job.organization_id,
                    )
                )
            ).scalar_one_or_none()
            ver = (
                await db.execute(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == job.document_id,
                        DocumentVersion.organization_id == job.organization_id,
                        DocumentVersion.version_number == job.document_ver,
                    )
                )
            ).scalar_one_or_none()
            if doc is None or ver is None:
                return

            await db.execute(
                delete(DocumentPage).where(
                    DocumentPage.document_id == doc.id,
                    DocumentPage.organization_id == doc.organization_id,
                    DocumentPage.version_number == ver.version_number,
                )
            )
            for p in parsed.pages:
                db.add(
                    DocumentPage(
                        organization_id=doc.organization_id,
                        document_id=doc.id,
                        version_number=ver.version_number,
                        page_number=p.page_number,
                        extracted_text=p.text,
                        ocr_used=p.ocr_used,
                        ocr_confidence=p.ocr_confidence,
                        width=p.width,
                        height=p.height,
                        char_count=len(p.text),
                    )
                )

            ver.page_count = len(parsed.pages)
            doc.status = DocumentStatus.PARSED
            doc.metadata_json = {
                **doc.metadata_json,
                "page_count": len(parsed.pages),
                "total_chars": parsed.total_chars,
                "ocr_pages": parsed.ocr_pages,
            }

            # Fan out next asynchronous pipeline stages cleanly
            await JobRepository.enqueue_idempotent(
                db,
                organization_id=doc.organization_id,
                document_id=doc.id,
                document_ver=ver.version_number,
                job_type="classify_extract",
                content_sha256=content_sha256,
                payload={"page_count": len(parsed.pages)},
                priority=5,
                reprocess_seq=reprocess_seq,
            )
            await JobRepository.enqueue_idempotent(
                db,
                organization_id=doc.organization_id,
                document_id=doc.id,
                document_ver=ver.version_number,
                job_type="index_document",
                content_sha256=content_sha256,
                payload={"page_count": len(parsed.pages)},
                priority=3,
                reprocess_seq=reprocess_seq,
            )
            await AuditService.record(
                db,
                organization_id=doc.organization_id,
                actor_user_id=None,
                action="document.parsed",
                resource_type="document",
                resource_id=str(doc.id),
                metadata={
                    "version_number": ver.version_number,
                    "page_count": len(parsed.pages),
                    "ocr_pages": parsed.ocr_pages,
                },
            )
            await db.commit()
    finally:
        if lease_id is not None:
            await asyncio.shield(
                release_execution_lease(
                    session_factory,
                    organization_id=job.organization_id,
                    lease_id=lease_id,
                )
            )

    logger.info(
        "document_parsed",
        document_id=str(job.document_id),
        pages=len(parsed.pages),
        total_chars=parsed.total_chars,
        ocr_pages=parsed.ocr_pages,
    )
