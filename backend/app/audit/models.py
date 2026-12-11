"""Tenant-scoped AuditEvent ORM model."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "organizations.id",
            ondelete="RESTRICT",
            name="fk_audit_events_organization_id_restrict",
        ),
        nullable=False,
        index=True,
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            ondelete="RESTRICT",
            name="fk_audit_events_actor_user_id_restrict",
        ),
        nullable=True,
    )
    actor_name_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    actor_email_snapshot: Mapped[str | None] = mapped_column(String(320), nullable=True)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(80), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    __table_args__ = (
        Index("idx_audit_events_org_created", "organization_id", "created_at"),
        Index(
            "idx_audit_events_org_actor_created",
            "organization_id",
            "actor_user_id",
            "created_at",
        ),
        Index(
            "idx_audit_events_org_action_created",
            "organization_id",
            "action",
            "created_at",
        ),
        Index(
            "idx_audit_events_org_res_created",
            "organization_id",
            "resource_type",
            "created_at",
        ),
    )
