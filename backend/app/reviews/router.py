"""HITL review queue and decision API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.dependencies import OrgContext, get_db, require_permission
from app.documents.schemas import DocumentPageResponse, DocumentResponse
from app.extraction.schemas import ExtractedFieldResponse, ValidationResultResponse
from app.organizations.permissions import Permission
from app.reviews.schemas import (
    ReviewDecisionRequest,
    ReviewDecisionResponse,
    ReviewQueueItemResponse,
    ReviewTaskResponse,
    ReviewWorkspaceResponse,
)
from app.reviews.service import ReviewService

router = APIRouter(prefix="/reviews", tags=["reviews"])


@router.get("", response_model=list[ReviewQueueItemResponse])
async def list_review_queue(
    status: str | None = Query(default=None),
    assigned_to_me: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[ReviewQueueItemResponse]:
    rows = await ReviewService.list_tasks(
        db,
        organization_id=ctx.organization.id,
        status_filter=status,
        assigned_to_user_id=ctx.user.id if assigned_to_me else None,
        limit=limit,
    )
    return [
        ReviewQueueItemResponse(
            **ReviewTaskResponse.model_validate(task).model_dump(),
            document_title=doc_title,
            document_type_slug=doc_type,
        )
        for task, doc_title, doc_type in rows
    ]


@router.get("/{task_id}", response_model=ReviewWorkspaceResponse)
async def get_review_workspace(
    task_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> ReviewWorkspaceResponse:
    task, doc, pages, fields, validations, decisions = await ReviewService.get_workspace(
        db, organization_id=ctx.organization.id, task_id=task_id
    )
    return ReviewWorkspaceResponse(
        task=ReviewTaskResponse.model_validate(task),
        document=DocumentResponse.model_validate(doc),
        pages=[DocumentPageResponse.model_validate(p) for p in pages],
        fields=[ExtractedFieldResponse.model_validate(f) for f in fields],
        validations=[ValidationResultResponse.model_validate(v) for v in validations],
        decisions=[ReviewDecisionResponse.model_validate(d) for d in decisions],
    )


@router.post("/{task_id}/claim", response_model=ReviewTaskResponse)
async def claim_review_task(
    task_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_REVIEW)),
    db: AsyncSession = Depends(get_db),
) -> ReviewTaskResponse:
    task = await ReviewService.claim_task(
        db, organization_id=ctx.organization.id, actor=ctx.user, task_id=task_id
    )
    return ReviewTaskResponse.model_validate(task)


@router.post("/{task_id}/decision", response_model=ReviewDecisionResponse)
async def submit_review_decision(
    task_id: UUID,
    payload: ReviewDecisionRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_REVIEW)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ReviewDecisionResponse:
    _, decision = await ReviewService.submit_decision(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        task_id=task_id,
        decision=payload.decision,
        comment=payload.comment,
        field_updates=payload.field_updates,
        settings=settings,
    )
    return ReviewDecisionResponse.model_validate(decision)
