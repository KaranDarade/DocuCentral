"""Pydantic schemas for human-in-the-loop review queue and decisions."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.documents.schemas import DocumentPageResponse, DocumentResponse
from app.extraction.schemas import ExtractedFieldResponse, ValidationResultResponse


class ReviewDecisionRequest(BaseModel):
    decision: Literal["approve", "reject", "correct"]
    comment: str = Field(default="", max_length=2000)
    field_updates: dict[str, str | None] = Field(default_factory=dict)


class ReviewTaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    document_id: UUID
    version_number: int
    status: str
    priority: int
    assigned_to_user_id: UUID | None
    reason: str
    completed_by_user_id: UUID | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ReviewQueueItemResponse(ReviewTaskResponse):
    document_title: str | None = None
    document_type_slug: str | None = None


class ReviewDecisionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    review_task_id: UUID
    document_id: UUID
    actor_user_id: UUID | None
    decision: str
    comment: str
    field_diffs: dict[str, object]
    created_at: datetime


class ReviewWorkspaceResponse(BaseModel):
    task: ReviewTaskResponse
    document: DocumentResponse
    pages: list[DocumentPageResponse]
    fields: list[ExtractedFieldResponse]
    validations: list[ValidationResultResponse]
    decisions: list[ReviewDecisionResponse]
