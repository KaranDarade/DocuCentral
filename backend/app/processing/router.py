"""Processing job API routes."""

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import OrgContext, get_db, require_permission
from app.core.exceptions import NotFoundError
from app.organizations.permissions import Permission
from app.processing.repository import JobRepository
from app.processing.schemas import (
    EnqueueJobRequest,
    EnqueueResultResponse,
    JobHealthResponse,
    JobResponse,
)
from app.processing.service import JobService

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("", response_model=list[JobResponse])
async def list_jobs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[JobResponse]:
    jobs = await JobRepository.list_jobs(
        db, organization_id=ctx.organization.id, limit=limit, offset=offset
    )
    return [JobResponse.model_validate(j) for j in jobs]


@router.get("/health", response_model=JobHealthResponse)
async def jobs_health(
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> JobHealthResponse:
    metrics = await JobRepository.get_health(db, ctx.organization.id)
    return JobHealthResponse(**metrics)


@router.post("", response_model=EnqueueResultResponse, status_code=status.HTTP_202_ACCEPTED)
async def enqueue_job(
    payload: EnqueueJobRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_WRITE)),
    db: AsyncSession = Depends(get_db),
) -> EnqueueResultResponse:
    created, idem_key, status_snap, job = await JobService.enqueue(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        document_id=payload.document_id,
        document_ver=payload.document_ver,
        job_type=payload.job_type,
        content_sha256=payload.content_sha256,
        payload=payload.payload,
        priority=payload.priority,
    )
    await db.commit()
    return EnqueueResultResponse(
        created=created,
        idempotency_key=idem_key,
        status=status_snap,
        job=JobResponse.model_validate(job) if job is not None else None,
    )


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(
    job_id: int,
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    job = await JobRepository.get_job(db, organization_id=ctx.organization.id, job_id=job_id)
    if job is None:
        raise NotFoundError("Processing job not found.")
    return JobResponse.model_validate(job)


@router.post("/{job_id}/replay", response_model=JobResponse)
async def replay_dead_job(
    job_id: int,
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_REPROCESS)),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    job = await JobService.replay_dead_job(
        db, organization_id=ctx.organization.id, actor=ctx.user, job_id=job_id
    )
    await db.commit()
    return JobResponse.model_validate(job)
