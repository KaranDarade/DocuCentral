"""Pydantic schemas for document ingestion and inspection."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DocumentVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    version_number: int
    mime_type: str
    size_bytes: int
    content_sha256: str
    page_count: int | None
    created_at: datetime


class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    title: str
    original_filename: str
    mime_type: str
    size_bytes: int
    content_sha256: str
    status: str
    current_version: int
    document_type_slug: str | None
    uploaded_by_user_id: UUID | None
    tags: list[str]
    metadata_json: dict[str, object]
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class DocumentDetailResponse(DocumentResponse):
    versions: list[DocumentVersionResponse] = Field(default_factory=list)


class DocumentPageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    page_number: int
    extracted_text: str
    ocr_used: bool
    ocr_confidence: float | None
    width: int | None
    height: int | None
    char_count: int


class DocumentUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    tags: list[str] | None = None
    document_type_slug: str | None = Field(default=None, max_length=100)


class DocumentReprocessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_type: Literal["parse_document", "classify_extract", "index_document"] = "parse_document"


class DocumentListResponse(BaseModel):
    items: list[DocumentResponse]
    total: int
