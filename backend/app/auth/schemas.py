"""Pydantic schemas for authentication and account security endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.security import reject_control_chars, validate_clean_text


class RegisterRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=200)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, v: str) -> str:
        return validate_clean_text(v, field_name="full_name", min_length=2, max_length=200)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str) -> str:
        return validate_clean_text(
            v, field_name="password", min_length=10, max_length=128, strip=False
        )


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str) -> str:
        return reject_control_chars(v, field_name="password")


class SwitchOrgRequest(BaseModel):
    organization_id: UUID


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    token: str = Field(min_length=16, max_length=256)
    new_password: str = Field(min_length=10, max_length=128)

    @field_validator("token")
    @classmethod
    def _validate_token(cls, v: str) -> str:
        return validate_clean_text(v, field_name="token", min_length=16, max_length=256)

    @field_validator("new_password")
    @classmethod
    def _validate_new_password(cls, v: str) -> str:
        return validate_clean_text(
            v, field_name="new_password", min_length=10, max_length=128, strip=False
        )


class UpdateProfileRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, v: str) -> str:
        return validate_clean_text(v, field_name="full_name", min_length=2, max_length=200)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=10, max_length=128)

    @field_validator("current_password")
    @classmethod
    def _validate_current_password(cls, v: str) -> str:
        return reject_control_chars(v, field_name="current_password")

    @field_validator("new_password")
    @classmethod
    def _validate_new_password(cls, v: str) -> str:
        return validate_clean_text(
            v, field_name="new_password", min_length=10, max_length=128, strip=False
        )


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    full_name: str
    is_active: bool
    created_at: datetime


class AuthResponse(BaseModel):
    user: UserResponse
    active_organization_id: UUID | None


class SessionResponse(BaseModel):
    id: UUID
    active_organization_id: UUID | None
    ip_address: str | None
    user_agent: str | None
    last_seen_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    created_at: datetime
    is_current: bool


class MessageResponse(BaseModel):
    message: str
