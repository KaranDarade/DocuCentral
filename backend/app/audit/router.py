"""Audit log and role-scoped personal activity API routes."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.assistant import AuditAssistantService
from app.audit.schemas import (
    AuditAssistantQueryRequest,
    AuditAssistantQueryResponse,
    AuditAssistantSuggestionsResponse,
    AuditEventListResponse,
    AuditEventResponse,
)
from app.audit.service import AuditService
from app.core.config import Settings, get_settings
from app.core.dependencies import (
    OrgContext,
    get_db,
    require_permission,
    require_permission_detached,
)
from app.core.rate_limit import SlidingWindowRateLimiter
from app.organizations.permissions import Permission

router = APIRouter(prefix="/audit", tags=["audit"])
audit_assistant_rate_limiter = SlidingWindowRateLimiter(max_requests=15, window_seconds=60)


@dataclass(frozen=True)
class AuditFilterParams:
    limit: int
    offset: int
    actor_user_id: UUID | None
    actor: str | None
    action: str | None
    resource_type: str | None
    date_from: datetime | None
    date_to: datetime | None
    q: str | None


def _audit_filters(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor_user_id: UUID | None = Query(default=None),
    actor: str | None = Query(default=None),
    action: str | None = Query(default=None),
    resource_type: str | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    q: str | None = Query(default=None),
) -> AuditFilterParams:
    return AuditFilterParams(
        limit=limit,
        offset=offset,
        actor_user_id=actor_user_id,
        actor=actor,
        action=action,
        resource_type=resource_type,
        date_from=date_from,
        date_to=date_to,
        q=q,
    )


@router.get("", response_model=list[AuditEventResponse])
async def list_audit_events(
    response: Response,
    filters: AuditFilterParams = Depends(_audit_filters),
    ctx: OrgContext = Depends(require_permission(Permission.AUDIT_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[AuditEventResponse]:
    """Backward-compatible array endpoint for Admin audit log with X-Total-Count."""
    items, total = await AuditService.query_enriched_events(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=filters.actor_user_id,
        actor=filters.actor,
        action=filters.action,
        resource_type=filters.resource_type,
        date_from=filters.date_from,
        date_to=filters.date_to,
        q=filters.q,
        limit=filters.limit,
        offset=filters.offset,
    )
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get("/events", response_model=AuditEventListResponse)
async def list_audit_events_paginated(
    filters: AuditFilterParams = Depends(_audit_filters),
    ctx: OrgContext = Depends(require_permission(Permission.AUDIT_READ)),
    db: AsyncSession = Depends(get_db),
) -> AuditEventListResponse:
    """Paginated detailed audit log for organization administrators."""
    items, total = await AuditService.query_enriched_events(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=filters.actor_user_id,
        actor=filters.actor,
        action=filters.action,
        resource_type=filters.resource_type,
        date_from=filters.date_from,
        date_to=filters.date_to,
        q=filters.q,
        limit=filters.limit,
        offset=filters.offset,
    )
    return AuditEventListResponse(
        items=items,
        total=total,
        limit=filters.limit,
        offset=filters.offset,
        visibility_scope="all_organization",
    )


@router.get("/activity", response_model=AuditEventListResponse)
async def list_personal_activity(
    filters: AuditFilterParams = Depends(_audit_filters),
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> AuditEventListResponse:
    """Role-scoped personal activity feed enforced strictly server-side."""
    role = ctx.membership.role
    items, total = await AuditService.query_enriched_events(
        db,
        organization_id=ctx.organization.id,
        viewer_role=role,
        viewer_user_id=ctx.user.id,
        actor_user_id=filters.actor_user_id,
        actor=filters.actor,
        action=filters.action,
        resource_type=filters.resource_type,
        date_from=filters.date_from,
        date_to=filters.date_to,
        q=filters.q,
        limit=filters.limit,
        offset=filters.offset,
    )
    return AuditEventListResponse(
        items=items,
        total=total,
        limit=filters.limit,
        offset=filters.offset,
        visibility_scope=AuditService.visibility_scope_for_role(role),
    )


@router.get("/assistant/suggestions", response_model=AuditAssistantSuggestionsResponse)
async def get_audit_assistant_suggestions(
    _ctx: OrgContext = Depends(require_permission_detached(Permission.AUDIT_READ)),
    settings: Settings = Depends(get_settings),
) -> AuditAssistantSuggestionsResponse:
    """Return safe factual prompt chips, capabilities, and public provider status (Admin-only)."""
    return AuditAssistantService.get_suggestions(settings)


@router.post("/assistant/query", response_model=AuditAssistantQueryResponse)
async def query_audit_assistant(
    payload: AuditAssistantQueryRequest,
    request: Request,
    ctx: OrgContext = Depends(require_permission_detached(Permission.AUDIT_READ)),
    settings: Settings = Depends(get_settings),
) -> AuditAssistantQueryResponse:
    """Run constrained two-stage AI audit query under Admin RBAC, tenant RLS, and lease safety."""
    audit_assistant_rate_limiter.check(
        f"audit_asst:{ctx.organization.id}:{ctx.user.id}",
        settings=settings,
        max_requests=settings.audit_assistant_rate_limit_max_requests,
        window_seconds=settings.audit_assistant_rate_limit_window_seconds,
    )
    session_factory = request.app.state.db.session_factory
    return await AuditAssistantService.answer_question(
        session_factory,
        organization_id=ctx.organization.id,
        expected_generation=ctx.organization.lifecycle_generation,
        actor=ctx.user,
        payload=payload,
        settings=settings,
    )
