"""Processing job service."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.models import User
from app.core.database import set_tenant_context
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.documents.models import DocumentStatus
from app.documents.repository import DocumentRepository
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    verify_org_active_for_commit,
)
from app.organizations.permissions import Permission, has_permission
from app.processing.models import JobStatus, ProcessingJob
from app.processing.repository import JobRepository
from app.processing.worker import DOCUMENT_PIPELINE_JOB_TYPES

_WORKFLOW_JOB_TYPES = frozenset({"deliver_webhook", "dispatch_workflow_event"})


def _derive_pipeline_payload(
    *, job_type: str, storage_key: str, mime_type: str, page_count: int
) -> dict[str, object]:
    if job_type == "parse_document":
        return {"storage_key": storage_key, "mime_type": mime_type}
    return {"page_count": page_count}


class JobService:
    """Service layer for enqueueing, inspecting, and manually replaying jobs."""

    @staticmethod
    async def enqueue(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        document_id: UUID,
        document_ver: int | None = None,
        job_type: str,
        priority: int = 0,
    ) -> tuple[bool, str, str, ProcessingJob | None]:
        if job_type not in DOCUMENT_PIPELINE_JOB_TYPES:
            raise BadRequestError(
                f"Unsupported job type {job_type!r} for API enqueue.",
                code="unsupported_job_type",
            )

        try:
            await verify_org_active_for_commit(db, organization_id=organization_id)
        except (OrganizationDeactivatedError, StaleOrgGenerationError) as exc:
            raise ConflictError(
                "Organization is deactivating or deactivated.", code="org_not_active"
            ) from exc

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
                f"Cannot enqueue pipeline jobs for finalized document ({doc.status.value!r})."
            )

        target_ver = document_ver if document_ver is not None else doc.current_version
        ver = await DocumentRepository.get_version(
            db,
            organization_id=organization_id,
            document_id=doc.id,
            version_number=target_ver,
        )
        if ver is None:
            raise NotFoundError("Document version not found.")

        reprocess_seq = int(doc.metadata_json.get("reprocess_seq", 0))
        page_count = int(ver.page_count or doc.metadata_json.get("page_count", 0))
        server_payload = _derive_pipeline_payload(
            job_type=job_type,
            storage_key=ver.storage_key,
            mime_type=ver.mime_type,
            page_count=page_count,
        )

        created, idem_key, status_snap, job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=organization_id,
            document_id=doc.id,
            document_ver=ver.version_number,
            job_type=job_type,
            content_sha256=ver.content_sha256,
            payload=server_payload,
            priority=priority,
            reprocess_seq=reprocess_seq,
        )
        if created and job is not None:
            await AuditService.record(
                db,
                organization_id=organization_id,
                actor_user_id=actor.id,
                action="job.enqueued",
                resource_type="processing_job",
                resource_id=str(job.id),
                metadata={"job_type": job_type, "idempotency_key": idem_key},
            )
        return created, idem_key, status_snap, job

    @staticmethod
    async def replay_dead_job(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        job_id: int,
        actor_role: str | None = None,
    ) -> ProcessingJob:
        try:
            await verify_org_active_for_commit(db, organization_id=organization_id)
        except (OrganizationDeactivatedError, StaleOrgGenerationError) as exc:
            raise ConflictError(
                "Organization is deactivating or deactivated.", code="org_not_active"
            ) from exc

        await set_tenant_context(db, organization_id)
        preview = await JobRepository.get_job(db, organization_id=organization_id, job_id=job_id)
        if preview is None:
            raise NotFoundError("Processing job not found.")

        is_pipeline = preview.job_type in DOCUMENT_PIPELINE_JOB_TYPES
        if not is_pipeline:
            if preview.job_type not in _WORKFLOW_JOB_TYPES:
                raise BadRequestError(
                    f"Unsupported job type {preview.job_type!r} for replay.",
                    code="unsupported_job_type",
                )
            if actor_role is not None and not has_permission(actor_role, Permission.ORG_UPDATE):
                raise ForbiddenError(
                    "Only organization administrators can replay non-pipeline jobs."
                )

        # Parent-first lock order: documents -> processing_jobs -> job_idempotency_keys
        doc = await DocumentRepository.get_document(
            db,
            organization_id=organization_id,
            document_id=preview.document_id,
            for_update=True,
            include_archived=True,
        )
        if is_pipeline:
            if doc is None or doc.deleted_at is not None or doc.status == DocumentStatus.ARCHIVED:
                raise ConflictError(
                    "Cannot replay job because target document is missing or archived."
                )
            if doc.status in {DocumentStatus.APPROVED, DocumentStatus.REJECTED}:
                raise ConflictError(
                    f"Cannot replay job for finalized document in status {doc.status.value!r}."
                )
            ver = await DocumentRepository.get_version(
                db,
                organization_id=organization_id,
                document_id=doc.id,
                version_number=preview.document_ver,
            )
            if ver is None:
                raise ConflictError("Target document version no longer exists.")
        elif doc is not None and (
            doc.deleted_at is not None or doc.status == DocumentStatus.ARCHIVED
        ):
            raise ConflictError("Cannot replay job for an archived document.")

        job = await JobRepository.get_job(
            db,
            organization_id=organization_id,
            job_id=job_id,
            for_update=True,
        )
        if job is None:
            raise NotFoundError("Processing job not found.")
        if job.status != JobStatus.DEAD:
            raise ConflictError("Only dead-letter jobs can be replayed in place.")

        if is_pipeline and doc is not None:
            doc.last_error = None
            if doc.status == DocumentStatus.FAILED:
                doc.status = (
                    DocumentStatus.UPLOADED
                    if job.job_type == "parse_document"
                    else DocumentStatus.PARSED
                )

        job.status = JobStatus.PENDING
        job.attempts = 0
        job.run_at = datetime.now(UTC)
        job.locked_by = None
        job.lease_expires_at = None
        job.last_error = None
        # fencing_token is preserved and incremented monotonically on next claim
        await JobRepository.update_idempotency_status(
            db,
            organization_id=organization_id,
            idempotency_key=job.idempotency_key,
            status_snapshot=JobStatus.PENDING.value,
        )

        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="job.replayed",
            resource_type="processing_job",
            resource_id=str(job.id),
            metadata={"fencing_token": job.fencing_token},
        )
        return job
