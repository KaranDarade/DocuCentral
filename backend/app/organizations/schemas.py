"""Pydantic schemas for organization and member endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.organizations.permissions import OrgRole


class CreateOrgRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=120, pattern=r"^[a-z0-9-]+$")


class UpdateOrgRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)


class InviteMemberRequest(BaseModel):
    email: EmailStr
    role: OrgRole = OrgRole.REVIEWER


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
