"""Pydantic schemas for organization, member, and invitation endpoints."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, computed_field, field_validator

from app.core.security import reject_control_chars, validate_clean_text
from app.organizations.permissions import OrgRole


class CreateOrgRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=120, pattern=r"^[a-z0-9-]+$")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return validate_clean_text(v, field_name="name", min_length=2, max_length=200)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_clean_text(v, field_name="slug", min_length=2, max_length=120)


class UpdateOrgRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return validate_clean_text(v, field_name="name", min_length=2, max_length=200)


class InviteMemberRequest(BaseModel):
    email: EmailStr
    role: OrgRole = OrgRole.REVIEWER
    replace_existing: bool = False


class AcceptInviteRequest(BaseModel):
    token: str = Field(min_length=16, max_length=256)

    @field_validator("token")
    @classmethod
    def _validate_token(cls, v: str) -> str:
        return validate_clean_text(v, field_name="token", min_length=16, max_length=256)


class UpdateMemberRoleRequest(BaseModel):
    role: OrgRole


class OrganizationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    lifecycle_status: str = "active"
    lifecycle_generation: int = 1
    deactivation_requested_at: datetime | None = None
    deactivated_at: datetime | None = None
    deactivation_reason: str | None = None
    created_at: datetime
    role: str | None = None


class DeactivateOrgRequest(BaseModel):
    confirm_name: str = Field(min_length=1, max_length=200)
    confirm_slug: str = Field(min_length=1, max_length=120)
    current_password: str = Field(min_length=1, max_length=256)
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("confirm_name")
    @classmethod
    def _validate_confirm_name(cls, v: str) -> str:
        return validate_clean_text(v, field_name="confirm_name", min_length=1, max_length=200)

    @field_validator("confirm_slug")
    @classmethod
    def _validate_confirm_slug(cls, v: str) -> str:
        return validate_clean_text(v, field_name="confirm_slug", min_length=1, max_length=120)

    @field_validator("current_password")
    @classmethod
    def _validate_current_password(cls, v: str) -> str:
        return reject_control_chars(v, field_name="current_password")

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        reject_control_chars(v, field_name="reason")
        cleaned = v.strip()
        if not cleaned:
            return None
        if len(cleaned) > 500:
            raise ValueError("reason must be at most 500 characters.")
        return cleaned


class RestoreOrgRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)

    @field_validator("current_password")
    @classmethod
    def _validate_current_password(cls, v: str) -> str:
        return reject_control_chars(v, field_name="current_password")


class OrgLifecycleStatusResponse(BaseModel):
    id: UUID
    name: str
    slug: str
    lifecycle_status: str
    lifecycle_generation: int
    deactivation_requested_at: datetime | None = None
    deactivated_at: datetime | None = None
    deactivation_reason: str | None = None
    active_running_jobs: int = 0
    active_execution_leases: int = 0
    created_at: datetime


class MemberResponse(BaseModel):
    id: UUID
    user_id: UUID
    email: str
    full_name: str
    role: str
    created_at: datetime


class InviteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    email: str
    role: str
    expires_at: datetime
    accepted_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> Literal["pending", "accepted", "revoked", "expired"]:
        if self.accepted_at is not None:
            return "accepted"
        if self.revoked_at is not None:
            return "revoked"
        exp = (
            self.expires_at
            if self.expires_at.tzinfo is not None
            else self.expires_at.replace(tzinfo=UTC)
        )
        if exp <= datetime.now(UTC):
            return "expired"
        return "pending"


class InvitePreviewResponse(BaseModel):
    organization_id: UUID
    organization_name: str
    email: str
    role: str
    expires_at: datetime
