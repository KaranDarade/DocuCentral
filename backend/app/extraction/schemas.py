"""Pydantic schemas for document types, extracted fields, validation results, and AI runs."""

import re
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

_VALID_FIELD_TYPES = frozenset({"string", "number", "date", "boolean"})
_FIELD_KEY_RE = re.compile(r"^[a-z0-9_]{1,80}$")


def _validate_field_schema_entries(schema: list[dict[str, object]]) -> list[dict[str, object]]:
    seen_keys: set[str] = set()
    normalized: list[dict[str, object]] = []
    for item in schema:
        raw_key = str(item.get("key", "")).strip()
        raw_label = str(item.get("label", "")).strip() or raw_key.replace("_", " ").title()
        raw_type = str(item.get("type", "string")).strip().lower()
        if not _FIELD_KEY_RE.fullmatch(raw_key):
            raise ValueError(
                f"Invalid schema field key {raw_key!r}; use lowercase alphanumeric and underscores."
            )
        if raw_key in seen_keys:
            raise ValueError(f"Duplicate field key {raw_key!r} in field_schema.")
        if raw_type not in _VALID_FIELD_TYPES:
            raise ValueError(
                f"Unsupported field type {raw_type!r} for '{raw_key}'; "
                f"must be one of {sorted(_VALID_FIELD_TYPES)}."
            )
        seen_keys.add(raw_key)
        normalized.append(
            {
                "key": raw_key,
                "label": raw_label,
                "type": raw_type,
                "required": bool(item.get("required", False)),
            }
        )
    return normalized


class DocumentTypeCreateRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=100, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=2, max_length=200)
    description: str = ""
    field_schema: list[dict[str, object]] = Field(default_factory=list)
    validation_rules: list[dict[str, object]] = Field(default_factory=list)

    @field_validator("field_schema")
    @classmethod
    def _validate_schema(cls, v: list[dict[str, object]]) -> list[dict[str, object]]:
        return _validate_field_schema_entries(v)


class DocumentTypeUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = None
    field_schema: list[dict[str, object]] | None = None
    validation_rules: list[dict[str, object]] | None = None
    is_active: bool | None = None

    @field_validator("field_schema")
    @classmethod
    def _validate_schema_update(
        cls, v: list[dict[str, object]] | None
    ) -> list[dict[str, object]] | None:
        if v is None:
            return None
        return _validate_field_schema_entries(v)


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
