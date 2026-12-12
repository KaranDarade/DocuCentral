"""Audit log and role-scoped personal activity API routes."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.schemas import AuditEventListResponse, AuditEventResponse
from app.audit.service import AuditService
from app.core.dependencies import OrgContext, get_db, require_permission
from app.organizations.permissions import Permission

router = APIRouter(prefix="/audit", tags=["audit"])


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
