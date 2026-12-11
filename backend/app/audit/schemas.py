"""Pydantic schemas for enriched audit events and personal activity responses."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AuditEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    actor_user_id: UUID | None
    actor_name: str
    actor_email: str | None = None
    action: str
    summary: str
    resource_type: str
    resource_id: str | None
    document_id: UUID | None = None
    document_filename: str | None = None
    document_is_archived: bool = False
    metadata_json: dict[str, Any]
    created_at: datetime


class AuditEventListResponse(BaseModel):
    items: list[AuditEventResponse]
    total: int
    limit: int
    offset: int
    visibility_scope: str | None = None
