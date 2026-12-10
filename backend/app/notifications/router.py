"""Notifications schemas and API router."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MessageResponse
from app.core.dependencies import OrgContext, get_db, require_permission
from app.core.exceptions import NotFoundError
from app.notifications.models import Notification, NotificationPreference
from app.organizations.permissions import Permission

router = APIRouter(prefix="/notifications", tags=["notifications"])


class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: str
    title: str
    body: str
    link_path: str | None
    is_read: bool
    read_at: datetime | None
    created_at: datetime


class NotificationListResponse(BaseModel):
    items: list[NotificationResponse]
    unread_count: int


class NotificationPreferenceSchema(BaseModel):
    in_app_enabled: bool
    email_enabled: bool
    notify_on_review: bool
    notify_on_workflow: bool


@router.get("", response_model=NotificationListResponse)
async def list_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> NotificationListResponse:
    target_filter = or_(
        Notification.user_id.is_(None),
        Notification.user_id == ctx.user.id,
    )
    filters = [Notification.organization_id == ctx.organization.id, target_filter]
    if unread_only:
        filters.append(Notification.is_read.is_(False))

    items = (
        (
            await db.execute(
                select(Notification)
                .where(*filters)
                .order_by(desc(Notification.created_at))
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    unread_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.organization_id == ctx.organization.id,
                    target_filter,
                    Notification.is_read.is_(False),
                )
            )
        ).scalar_one()
    )
    return NotificationListResponse(
        items=[NotificationResponse.model_validate(i) for i in items],
        unread_count=unread_count,
    )


@router.post("/{notification_id}/read", response_model=MessageResponse)
async def mark_notification_read(
    notification_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    now = datetime.now(UTC)
    updated_id = (
        await db.execute(
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.organization_id == ctx.organization.id,
                or_(Notification.user_id.is_(None), Notification.user_id == ctx.user.id),
            )
            .values(is_read=True, read_at=now)
            .returning(Notification.id)
        )
    ).scalar_one_or_none()
    if updated_id is None:
        await db.rollback()
        raise NotFoundError("Notification not found.")
    await db.commit()
    return MessageResponse(message="Notification marked as read.")


@router.post("/read-all", response_model=MessageResponse)
async def mark_all_notifications_read(
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    now = datetime.now(UTC)
    await db.execute(
        update(Notification)
        .where(
            Notification.organization_id == ctx.organization.id,
            or_(Notification.user_id.is_(None), Notification.user_id == ctx.user.id),
            Notification.is_read.is_(False),
        )
        .values(is_read=True, read_at=now)
    )
    await db.commit()
    return MessageResponse(message="All notifications marked as read.")


@router.get("/preferences", response_model=NotificationPreferenceSchema)
async def get_notification_preferences(
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> NotificationPreferenceSchema:
    pref = (
        await db.execute(
            select(NotificationPreference).where(
                NotificationPreference.organization_id == ctx.organization.id,
                NotificationPreference.user_id == ctx.user.id,
            )
        )
    ).scalar_one_or_none()
    if pref is None:
        return NotificationPreferenceSchema(
            in_app_enabled=True,
            email_enabled=False,
            notify_on_review=True,
            notify_on_workflow=True,
        )
    return NotificationPreferenceSchema(
        in_app_enabled=pref.in_app_enabled,
        email_enabled=pref.email_enabled,
        notify_on_review=pref.notify_on_review,
        notify_on_workflow=pref.notify_on_workflow,
    )


@router.put("/preferences", response_model=NotificationPreferenceSchema)
async def update_notification_preferences(
    payload: NotificationPreferenceSchema,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> NotificationPreferenceSchema:
    pref = (
        await db.execute(
            select(NotificationPreference).where(
                NotificationPreference.organization_id == ctx.organization.id,
                NotificationPreference.user_id == ctx.user.id,
            )
        )
    ).scalar_one_or_none()
    if pref is None:
        pref = NotificationPreference(
            organization_id=ctx.organization.id,
            user_id=ctx.user.id,
            **payload.model_dump(),
        )
        db.add(pref)
    else:
        pref.in_app_enabled = payload.in_app_enabled
        pref.email_enabled = payload.email_enabled
        pref.notify_on_review = payload.notify_on_review
        pref.notify_on_workflow = payload.notify_on_workflow
    await db.commit()
    return payload
