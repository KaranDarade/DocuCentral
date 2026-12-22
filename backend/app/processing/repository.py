"""Database repository for processing_jobs and job_idempotency_keys."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.processing.models import JobIdempotencyKey, JobStatus, ProcessingJob


def build_idempotency_key(
    *,
    document_id: UUID,
    document_ver: int,
    job_type: str,
    content_sha256: str,
    reprocess_seq: int = 0,
) -> str:
    return f"{document_id}:{document_ver}:{job_type}:{content_sha256}:r{reprocess_seq}"


class JobRepository:
    """Data-access layer for tenant-scoped job enqueueing, querying, and health."""

    @staticmethod
    async def enqueue_idempotent(
        session: AsyncSession,
        *,
        organization_id: UUID,
        document_id: UUID,
        document_ver: int,
        job_type: str,
        content_sha256: str,
        payload: dict[str, Any],
        priority: int = 0,
        reprocess_seq: int = 0,
    ) -> tuple[bool, str, str, ProcessingJob | None]:
        """Atomically insert idempotency tombstone and processing job.

        Returns (created, idempotency_key, status_snapshot, job_or_none).
        """
        idem_key = build_idempotency_key(
            document_id=document_id,
            document_ver=document_ver,
            job_type=job_type,
            content_sha256=content_sha256,
            reprocess_seq=reprocess_seq,
        )

        tombstone_stmt = (
            pg_insert(JobIdempotencyKey)
            .values(
                organization_id=organization_id,
                idempotency_key=idem_key,
                document_id=document_id,
                job_type=job_type,
                status_snapshot=JobStatus.PENDING.value,
            )
            .on_conflict_do_nothing(index_elements=["organization_id", "idempotency_key"])
            .returning(JobIdempotencyKey.idempotency_key)
        )
        inserted_key = (await session.execute(tombstone_stmt)).scalar_one_or_none()
        if inserted_key is None:
            existing_job = (
                await session.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.organization_id == organization_id,
                        ProcessingJob.idempotency_key == idem_key,
                    )
                )
            ).scalar_one_or_none()
            if existing_job is not None:
                return False, idem_key, existing_job.status.value, existing_job

            tombstone = (
                await session.execute(
                    select(JobIdempotencyKey).where(
                        JobIdempotencyKey.organization_id == organization_id,
                        JobIdempotencyKey.idempotency_key == idem_key,
                    )
                )
            ).scalar_one()
            return False, idem_key, tombstone.status_snapshot, None

        job = ProcessingJob(
            organization_id=organization_id,
            document_id=document_id,
            document_ver=document_ver,
            job_type=job_type,
            idempotency_key=idem_key,
            payload=payload,
            priority=priority,
            status=JobStatus.PENDING,
            run_at=datetime.now(UTC),
        )
        session.add(job)
        await session.flush()
        return True, idem_key, job.status.value, job

    @staticmethod
    async def list_jobs(
        session: AsyncSession,
        *,
        organization_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ProcessingJob]:
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.organization_id == organization_id)
            .order_by(ProcessingJob.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_job(
        session: AsyncSession,
        *,
        organization_id: UUID,
        job_id: int,
        for_update: bool = False,
    ) -> ProcessingJob | None:
        stmt = select(ProcessingJob).where(
            ProcessingJob.organization_id == organization_id,
            ProcessingJob.id == job_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def update_idempotency_status(
        session: AsyncSession,
        *,
        organization_id: UUID,
        idempotency_key: str,
        status_snapshot: str,
    ) -> None:
        await session.execute(
            update(JobIdempotencyKey)
            .where(
                JobIdempotencyKey.organization_id == organization_id,
                JobIdempotencyKey.idempotency_key == idempotency_key,
            )
            .values(status_snapshot=status_snapshot)
        )

    @staticmethod
    async def get_health(session: AsyncSession, organization_id: UUID) -> dict[str, int]:
        stmt = text(
            """
            SELECT
                count(*) FILTER (
                    WHERE status = 'pending' AND run_at <= pg_catalog.now()
                ) AS ready_depth,
                count(*) FILTER (
                    WHERE status = 'pending' AND run_at > pg_catalog.now()
                ) AS scheduled_retry_depth,
                count(*) FILTER (WHERE status = 'running') AS running_depth,
                count(*) FILTER (
                    WHERE status = 'running' AND lease_expires_at < pg_catalog.now()
                ) AS expired_leases,
                count(*) FILTER (WHERE status = 'dead') AS dead_count
            FROM public.processing_jobs
            WHERE organization_id = :org_id
            """
        )
        row = (await session.execute(stmt, {"org_id": str(organization_id)})).mappings().one()
        return {k: int(v or 0) for k, v in row.items()}

    @staticmethod
    async def cancel_document_pipeline_jobs(
        session: AsyncSession,
        *,
        organization_id: UUID,
        document_id: UUID,
        job_types: Sequence[str],
        reason: str = "Document archived; processing job cancelled.",
    ) -> int:
        """Cancel pending or claimed document-pipeline jobs cleanly under RLS.

        Preserves completed and already-dead jobs, bumps fencing_token so any
        in-flight worker holding an old claim cannot complete or extend leases,
        and updates matching idempotency tombstones to 'dead'.
        """
        if not job_types:
            return 0
        now = datetime.now(UTC)
        cancelled_keys = list(
            (
                await session.execute(
                    update(ProcessingJob)
                    .where(
                        ProcessingJob.organization_id == organization_id,
                        ProcessingJob.document_id == document_id,
                        ProcessingJob.job_type.in_(tuple(job_types)),
                        ProcessingJob.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
                    )
                    .values(
                        status=JobStatus.DEAD,
                        locked_by=None,
                        lease_expires_at=None,
                        fencing_token=ProcessingJob.fencing_token + 1,
                        last_error=reason[:4000],
                        updated_at=now,
                    )
                    .returning(ProcessingJob.idempotency_key)
                )
            )
            .scalars()
            .all()
        )
        if cancelled_keys:
            await session.execute(
                update(JobIdempotencyKey)
                .where(
                    JobIdempotencyKey.organization_id == organization_id,
                    JobIdempotencyKey.idempotency_key.in_(cancelled_keys),
                )
                .values(status_snapshot=JobStatus.DEAD.value)
            )
        return len(cancelled_keys)
