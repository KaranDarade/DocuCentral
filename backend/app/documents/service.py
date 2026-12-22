"""Document upload (two-phase upload_intents TX1/TX2), query, and reprocessing service."""

import asyncio
import contextlib
import tempfile
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, cast
from uuid import UUID

import structlog
from fastapi import UploadFile
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.audit.service import AuditService
from app.auth.models import User
from app.core.config import Settings
from app.core.database import set_tenant_context
from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.documents.mime import (
    expected_text_mime_for_upload,
    sanitize_filename,
    validate_text_stream_chunks,
    verify_uploaded_mime,
)
from app.documents.models import Document, DocumentPage, DocumentStatus, DocumentVersion
from app.documents.repository import DocumentRepository
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    verify_org_active_for_commit,
)
from app.processing.models import ProcessingJob, UploadIntentStatus
from app.processing.repository import JobRepository
from app.processing.worker import DOCUMENT_PIPELINE_JOB_TYPES
from app.reviews.models import ReviewTask
from app.storage.backend import LocalStorageBackend, StorageBackend, get_storage_backend
from app.workflows.models import WorkflowRule

logger = structlog.get_logger("docucentral.documents")


async def _verify_org_active_or_conflict(db: AsyncSession, organization_id: UUID) -> int:
    try:
        return await verify_org_active_for_commit(db, organization_id=organization_id)
    except (OrganizationDeactivatedError, StaleOrgGenerationError) as exc:
        raise ConflictError(
            "Organization is deactivating or deactivated.", code="org_not_active"
        ) from exc


async def _cleanup_staged_upload(
    db: AsyncSession,
    store: StorageBackend,
    *,
    organization_id: UUID,
    intent_id: UUID,
    storage_key: str,
    exc: Exception,
    doc_id: UUID | None = None,
) -> None:
    """Safely reconcile ambiguous upload commits before touching staged storage."""
    with contextlib.suppress(Exception):
        await db.rollback()

    bind = db.get_bind()
    use_fresh_session = isinstance(bind, AsyncEngine)

    @contextlib.asynccontextmanager
    async def _verification_session() -> AsyncIterator[AsyncSession]:
        if use_fresh_session:
            async with AsyncSession(cast(AsyncEngine, bind), expire_on_commit=False) as fresh:
                yield fresh
        else:
            yield db

    try:
        async with _verification_session() as verify_db:
            await set_tenant_context(verify_db, organization_id)
            version_filters = [DocumentVersion.storage_key == storage_key]
            if doc_id is not None:
                version_filters.append(DocumentVersion.document_id == doc_id)
            committed_version = (
                await verify_db.execute(
                    select(DocumentVersion.id, DocumentVersion.document_id)
                    .where(
                        DocumentVersion.organization_id == organization_id,
                        or_(*version_filters),
                    )
                    .limit(1)
                )
            ).first()

            if committed_version is not None:
                intent = await DocumentRepository.lock_upload_intent(
                    verify_db, organization_id=organization_id, intent_id=intent_id
                )
                if intent is not None and intent.status != UploadIntentStatus.COMMITTED:
                    intent.status = UploadIntentStatus.COMMITTED
                    intent.last_error = None
                    await verify_db.commit()
                else:
                    await verify_db.rollback()
                logger.info(
                    "staged_upload_committed_preserved",
                    organization_id=str(organization_id),
                    intent_id=str(intent_id),
                    document_id=str(committed_version.document_id),
                )
                return

            failed_intent = await DocumentRepository.lock_upload_intent(
                verify_db, organization_id=organization_id, intent_id=intent_id
            )
            if failed_intent is not None and failed_intent.status == UploadIntentStatus.STAGING:
                failed_intent.status = UploadIntentStatus.ABORTED
                failed_intent.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                await verify_db.commit()
            else:
                await verify_db.rollback()
    except Exception as db_exc:
        logger.warning(
            "staged_upload_commit_verification_failed",
            organization_id=str(organization_id),
            intent_id=str(intent_id),
            error_type=type(db_exc).__name__,
        )
        return

    try:
        await store.delete(storage_key)
    except Exception as del_exc:
        logger.warning(
            "staged_upload_storage_cleanup_failed",
            organization_id=str(organization_id),
            intent_id=str(intent_id),
            error_type=type(del_exc).__name__,
        )


async def _upload_file_chunks(
    upload_file: UploadFile, chunk_size: int = 65536
) -> AsyncIterator[bytes]:
    while True:
        chunk = await upload_file.read(chunk_size)
        if not chunk:
            break
        yield chunk


class DocumentService:
    """Orchestrates two-phase document ingestion, downloads, and job reprocessing."""

    @staticmethod
    async def upload_document(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        upload_file: UploadFile,
        settings: Settings,
        title: str | None = None,
        tags: list[str] | None = None,
        storage: StorageBackend | None = None,
    ) -> tuple[Document, DocumentVersion]:
        store = storage or get_storage_backend(settings)
        clean_name = sanitize_filename(upload_file.filename)
        doc_title = (title.strip() if title and title.strip() else clean_name)[:255]
        doc_id = uuid.uuid4()
        intent_id = uuid.uuid4()
        storage_key = f"orgs/{organization_id}/docs/{doc_id}/v1/{intent_id}"
        expires_at = datetime.now(UTC) + timedelta(minutes=settings.upload_intent_ttl_minutes)

        # TX1: Verify org is active under lifecycle barrier and persist upload intent
        await _verify_org_active_or_conflict(db, organization_id)
        await set_tenant_context(db, organization_id)
        await DocumentRepository.create_upload_intent(
            db,
            intent_id=intent_id,
            organization_id=organization_id,
            document_id=doc_id,
            storage_key=storage_key,
            expires_at=expires_at,
        )
        await db.commit()

        # Stream to storage outside database transaction lock
        expected_text_mime = expected_text_mime_for_upload(
            filename=clean_name,
            declared_content_type=upload_file.content_type,
        )
        raw_chunks = _upload_file_chunks(upload_file)
        stream_chunks = (
            validate_text_stream_chunks(raw_chunks)
            if expected_text_mime is not None
            else raw_chunks
        )
        try:
            stored = await store.put_stream(
                storage_key,
                stream_chunks,
                max_bytes=settings.max_upload_size_bytes,
                content_type=upload_file.content_type,
            )
            ext = Path(clean_name).suffix.lower()
            if stored.header_bytes.startswith(b"PK\x03\x04") and ext in {".docx", ".xlsx", ".pptx"}:
                if isinstance(store, LocalStorageBackend):
                    local_path = store._resolve_path(storage_key)

                    def _verify_local_ooxml() -> str:
                        with local_path.open("rb") as archive_fh:
                            return verify_uploaded_mime(
                                filename=clean_name,
                                declared_content_type=upload_file.content_type,
                                header_bytes=stored.header_bytes,
                                office_archive_stream=archive_fh,
                            )

                    verified_mime = await asyncio.to_thread(_verify_local_ooxml)
                else:
                    with tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024) as spool:
                        async for chunk in store.open_stream(storage_key):
                            spool.write(chunk)
                        verified_mime = await asyncio.to_thread(
                            verify_uploaded_mime,
                            filename=clean_name,
                            declared_content_type=upload_file.content_type,
                            header_bytes=stored.header_bytes,
                            office_archive_stream=cast(BinaryIO, spool),
                        )
            else:
                verified_mime = verify_uploaded_mime(
                    filename=clean_name,
                    declared_content_type=upload_file.content_type,
                    header_bytes=stored.header_bytes,
                    stream_text_validated=(expected_text_mime is not None),
                )
        except Exception as exc:
            await _cleanup_staged_upload(
                db,
                store,
                organization_id=organization_id,
                intent_id=intent_id,
                storage_key=storage_key,
                exc=exc,
                doc_id=doc_id,
            )
            raise

        # TX2: Acquire org lifecycle barrier, lock intent FOR UPDATE, finalize metadata & jobs
        try:
            await _verify_org_active_or_conflict(db, organization_id)
            await set_tenant_context(db, organization_id)
            intent = await DocumentRepository.lock_upload_intent(
                db, organization_id=organization_id, intent_id=intent_id
            )
            if intent is None or intent.status != UploadIntentStatus.STAGING:
                raise ConflictError("Upload intent expired or was reconciled before completion.")

            intent.status = UploadIntentStatus.COMMITTED

            doc = Document(
                id=doc_id,
                organization_id=organization_id,
                title=doc_title,
                original_filename=clean_name,
                mime_type=verified_mime,
                size_bytes=stored.size_bytes,
                content_sha256=stored.sha256,
                status=DocumentStatus.UPLOADED,
                current_version=1,
                uploaded_by_user_id=actor.id,
                tags=list(tags or []),
                metadata_json={},
            )
            version = DocumentVersion(
                organization_id=organization_id,
                document_id=doc_id,
                version_number=1,
                storage_key=storage_key,
                mime_type=verified_mime,
                size_bytes=stored.size_bytes,
                content_sha256=stored.sha256,
                created_by_user_id=actor.id,
            )
            db.add(doc)
            db.add(version)
            await db.flush()

            await JobRepository.enqueue_idempotent(
                db,
                organization_id=organization_id,
                document_id=doc.id,
                document_ver=1,
                job_type="parse_document",
                content_sha256=stored.sha256,
                payload={"storage_key": storage_key, "mime_type": verified_mime},
                priority=5,
            )
            await AuditService.record(
                db,
                organization_id=organization_id,
                actor_user_id=actor.id,
                action="document.uploaded",
                resource_type="document",
                resource_id=str(doc.id),
                metadata={
                    "filename": clean_name,
                    "mime_type": verified_mime,
                    "size_bytes": stored.size_bytes,
                    "sha256": stored.sha256,
                },
            )
            has_upload_rule = (
                await db.execute(
                    select(WorkflowRule.id)
                    .where(
                        WorkflowRule.organization_id == organization_id,
                        WorkflowRule.trigger_event == "document.uploaded",
                        WorkflowRule.is_active.is_(True),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if has_upload_rule is not None:
                await JobRepository.enqueue_idempotent(
                    db,
                    organization_id=organization_id,
                    document_id=doc.id,
                    document_ver=1,
                    job_type="dispatch_workflow_event",
                    content_sha256=stored.sha256,
                    payload={
                        "trigger_event": "document.uploaded",
                        "document_ver": 1,
                        "event_data": {
                            "status": doc.status.value,
                            "document_type_slug": doc.document_type_slug,
                            "mime_type": doc.mime_type,
                            "size_bytes": doc.size_bytes,
                        },
                    },
                    priority=10,
                )
            await db.commit()
        except Exception as exc:
            await _cleanup_staged_upload(
                db,
                store,
                organization_id=organization_id,
                intent_id=intent_id,
                storage_key=storage_key,
                exc=exc,
                doc_id=doc_id,
            )
            raise
        return doc, version

    @staticmethod
    async def list_documents(
        db: AsyncSession,
        *,
        organization_id: UUID,
        q: str | None = None,
        status: DocumentStatus | None = None,
        document_type_slug: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Document], int]:
        return await DocumentRepository.list_documents(
            db,
            organization_id=organization_id,
            q=q,
            status=status,
            document_type_slug=document_type_slug,
            limit=limit,
            offset=offset,
        )

    @staticmethod
    async def get_document_detail(
        db: AsyncSession, *, organization_id: UUID, document_id: UUID
    ) -> tuple[Document, list[DocumentVersion]]:
        doc = await DocumentRepository.get_document(
            db, organization_id=organization_id, document_id=document_id
        )
        if doc is None:
            raise NotFoundError("Document not found.")
        versions = await DocumentRepository.list_versions(
            db, organization_id=organization_id, document_id=document_id
        )
        return doc, versions

    @staticmethod
    async def get_document_pages(
        db: AsyncSession, *, organization_id: UUID, document_id: UUID
    ) -> list[DocumentPage]:
        doc = await DocumentRepository.get_document(
            db, organization_id=organization_id, document_id=document_id
        )
        if doc is None:
            raise NotFoundError("Document not found.")
        return await DocumentRepository.list_pages(
            db,
            organization_id=organization_id,
            document_id=document_id,
            version_number=doc.current_version,
        )

    @staticmethod
    async def get_download_target(
        db: AsyncSession,
        *,
        organization_id: UUID,
        document_id: UUID,
        version_number: int | None = None,
    ) -> tuple[Document, DocumentVersion]:
        doc = await DocumentRepository.get_document(
            db, organization_id=organization_id, document_id=document_id
        )
        if doc is None:
            raise NotFoundError("Document not found.")
        ver_num = version_number or doc.current_version
        ver = await DocumentRepository.get_version(
            db,
            organization_id=organization_id,
            document_id=document_id,
            version_number=ver_num,
        )
        if ver is None:
            raise NotFoundError("Document version not found.")
        return doc, ver

    @staticmethod
    async def update_document(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        document_id: UUID,
        title: str | None = None,
        tags: list[str] | None = None,
        document_type_slug: str | None = None,
    ) -> Document:
        await _verify_org_active_or_conflict(db, organization_id)
        await set_tenant_context(db, organization_id)
        doc = await DocumentRepository.get_document(
            db,
            organization_id=organization_id,
            document_id=document_id,
            for_update=True,
        )
        if doc is None:
            raise NotFoundError("Document not found.")
        if title is not None:
            doc.title = title.strip()
        if tags is not None:
            doc.tags = [t.strip() for t in tags if t.strip()][:25]
        if document_type_slug is not None:
            doc.document_type_slug = document_type_slug.strip() or None

        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="document.updated",
            resource_type="document",
            resource_id=str(doc.id),
            metadata={"title": doc.title, "document_type_slug": doc.document_type_slug},
        )
        await db.commit()
        return doc

    @staticmethod
    async def delete_document(
        db: AsyncSession, *, organization_id: UUID, actor: User, document_id: UUID
    ) -> None:
        await _verify_org_active_or_conflict(db, organization_id)
        await set_tenant_context(db, organization_id)
        doc = await DocumentRepository.get_document(
            db,
            organization_id=organization_id,
            document_id=document_id,
            for_update=True,
        )
        if doc is None:
            raise NotFoundError("Document not found.")
        await DocumentRepository.soft_delete_document(db, doc)
        # Close active pending/in-progress review tasks so archived docs drop from open queues
        await db.execute(
            update(ReviewTask)
            .where(
                ReviewTask.organization_id == organization_id,
                ReviewTask.document_id == doc.id,
                ReviewTask.status.in_(["pending", "in_progress"]),
            )
            .values(
                status="cancelled",
                completed_by_user_id=actor.id,
                completed_at=datetime.now(UTC),
            )
        )
        # Cancel pending or claimed document-pipeline jobs so workers cannot overwrite archive state
        await JobRepository.cancel_document_pipeline_jobs(
            db,
            organization_id=organization_id,
            document_id=doc.id,
            job_types=sorted(DOCUMENT_PIPELINE_JOB_TYPES),
        )
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="document.archived",
            resource_type="document",
            resource_id=str(doc.id),
            metadata={"filename": doc.original_filename, "title": doc.title},
        )
        await db.commit()

    @staticmethod
    async def enqueue_reprocess(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        document_id: UUID,
        job_type: str = "parse_document",
    ) -> ProcessingJob | None:
        if job_type not in DOCUMENT_PIPELINE_JOB_TYPES:
            raise BadRequestError(
                f"Unsupported job type {job_type!r} for document reprocessing.",
                code="unsupported_job_type",
            )
        await _verify_org_active_or_conflict(db, organization_id)
        await set_tenant_context(db, organization_id)
        doc = await DocumentRepository.get_document(
            db,
            organization_id=organization_id,
            document_id=document_id,
            for_update=True,
        )
        if doc is None:
            raise NotFoundError("Document not found.")
        if doc.status in {DocumentStatus.APPROVED, DocumentStatus.REJECTED}:
            raise ConflictError(
                f"Cannot reprocess finalized document in status {doc.status.value!r}."
            )
        ver = await DocumentRepository.get_version(
            db,
            organization_id=organization_id,
            document_id=document_id,
            version_number=doc.current_version,
        )
        if ver is None:
            raise NotFoundError("Document version not found.")

        reprocess_seq = int(doc.metadata_json.get("reprocess_seq", 0)) + 1
        doc.metadata_json = {**doc.metadata_json, "reprocess_seq": reprocess_seq}
        doc.last_error = None
        if doc.status == DocumentStatus.FAILED:
            doc.status = (
                DocumentStatus.UPLOADED if job_type == "parse_document" else DocumentStatus.PARSED
            )
        server_payload: dict[str, object] = (
            {"storage_key": ver.storage_key, "mime_type": ver.mime_type}
            if job_type == "parse_document"
            else {"page_count": int(ver.page_count or doc.metadata_json.get("page_count", 0))}
        )
        _, _, _, job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=organization_id,
            document_id=doc.id,
            document_ver=doc.current_version,
            job_type=job_type,
            content_sha256=ver.content_sha256,
            payload=server_payload,
            priority=7,
            reprocess_seq=reprocess_seq,
        )
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="document.reprocess_enqueued",
            resource_type="document",
            resource_id=str(doc.id),
            metadata={"job_type": job_type, "reprocess_seq": reprocess_seq},
        )
        await db.commit()
        return job
