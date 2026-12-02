"""Pydantic schemas for document types, extracted fields, validation results, and AI runs."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DocumentTypeCreateRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=100, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=2, max_length=200)
    description: str = ""
    field_schema: list[dict[str, object]] = Field(default_factory=list)
    validation_rules: list[dict[str, object]] = Field(default_factory=list)


class DocumentTypeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    slug: str
    name: str
    description: str
    field_schema: list[dict[str, object]]
    validation_rules: list[dict[str, object]]
    is_active: bool
    created_at: datetime


class ExtractedFieldResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    field_key: str
    field_label: str
    field_type: str
    raw_value: str | None
    normalized_value: dict[str, object] | None
    raw_confidence: float
    calibrated_confidence: float | None
    source_page: int | None
    source_quote: str | None
    is_verified: bool
    verified_at: datetime | None


class ValidationResultResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    rule_key: str
    rule_label: str
    severity: str
    passed: bool
    message: str
    field_keys: list[str]


class AIRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: UUID | None
    version_number: int | None
    task_type: str
    provider: str
    model_name: str
    status: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    error_message: str | None
    created_at: datetime


class DocumentExtractionResponse(BaseModel):
    document_id: UUID
    document_type_slug: str | None
    status: str
    fields: list[ExtractedFieldResponse]
    validations: list[ValidationResultResponse]
