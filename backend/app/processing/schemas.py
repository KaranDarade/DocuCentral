"""Pydantic schemas for processing jobs."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class EnqueueJobRequest(BaseModel):
    document_id: UUID
    document_ver: int = Field(default=1, ge=1)
    job_type: str = Field(min_length=2, max_length=80)
    content_sha256: str = Field(min_length=8, max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=0, ge=-10, le=10)


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    organization_id: UUID
    document_id: UUID
    document_ver: int
    job_type: str
    idempotency_key: str
    status: str
    priority: int
    attempts: int
    max_attempts: int
    fencing_token: int
    last_error: str | None
    locked_by: str | None
    lease_expires_at: datetime | None
    run_at: datetime
    created_at: datetime
    updated_at: datetime


class EnqueueResultResponse(BaseModel):
    created: bool
    idempotency_key: str
    status: str
    job: JobResponse | None = None


class JobHealthResponse(BaseModel):
    ready_depth: int
    scheduled_retry_depth: int
    running_depth: int
    expired_leases: int
    dead_count: int
