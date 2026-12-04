"""Processing job service."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.models import User
from app.core.exceptions import ConflictError, NotFoundError
from app.processing.models import JobStatus, ProcessingJob
from app.processing.repository import JobRepository


class JobService:
    """Service layer for enqueueing, inspecting, and manually replaying jobs."""

    @staticmethod
    async def enqueue(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        document_id: UUID,
        document_ver: int,
        job_type: str,
        content_sha256: str,
        payload: dict[str, object],
        priority: int = 0,
    ) -> tuple[bool, str, str, ProcessingJob | None]:
        created, idem_key, status_snap, job = await JobRepository.enqueue_idempotent(
            db,
            organization_id=organization_id,
            document_id=document_id,
            document_ver=document_ver,
            job_type=job_type,
            content_sha256=content_sha256,
            payload=dict(payload),
            priority=priority,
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
    ) -> ProcessingJob:
        job = await JobRepository.get_job(db, organization_id=organization_id, job_id=job_id)
        if job is None:
            raise NotFoundError("Processing job not found.")
        if job.status != JobStatus.DEAD:
            raise ConflictError("Only dead-letter jobs can be replayed in place.")

        job.status = JobStatus.PENDING
        job.attempts = 0
        job.run_at = datetime.now(UTC)
        job.locked_by = None
        job.lease_expires_at = None
        job.last_error = None
        # fencing_token is preserved and incremented monotonically on next claim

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
