"""Pydantic schemas for organization, member, and invitation endpoints."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, computed_field

from app.organizations.permissions import OrgRole


class CreateOrgRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=120, pattern=r"^[a-z0-9-]+$")


class UpdateOrgRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)


class InviteMemberRequest(BaseModel):
    email: EmailStr
    role: OrgRole = OrgRole.REVIEWER
    replace_existing: bool = False


class AcceptInviteRequest(BaseModel):
    token: str = Field(min_length=16, max_length=256)


class UpdateMemberRoleRequest(BaseModel):
    role: OrgRole


class OrganizationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    created_at: datetime
    role: str | None = None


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
