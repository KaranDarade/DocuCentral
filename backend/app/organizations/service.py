"""Organization and membership business logic."""

import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.email import get_email_provider
from app.auth.models import Session, User
from app.auth.repository import AuthRepository
from app.core.config import Settings
from app.core.database import set_tenant_context
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.security import generate_token, hash_token
from app.organizations.models import Organization, OrganizationInvite, OrganizationMember
from app.organizations.permissions import OrgRole
from app.organizations.repository import OrganizationRepository


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "org"
    return f"{base[:90]}-{secrets.token_hex(3)}"


class OrganizationService:
    """Handles organization creation, membership invitations, and role management."""

    @staticmethod
    async def create_organization(
        db: AsyncSession,
        *,
        user: User,
        session: Session,
        name: str,
        slug: str | None = None,
    ) -> tuple[Organization, str]:
        final_slug = slug or _slugify(name)
        existing = await OrganizationRepository.get_by_slug(db, final_slug)
        if existing is not None:
            raise ConflictError("Organization slug already exists.", code="slug_exists")

        org = await OrganizationRepository.create_org(db, name=name, slug=final_slug)
        await OrganizationRepository.add_member(
            db,
            organization_id=org.id,
            user_id=user.id,
            role=OrgRole.ADMIN.value,
        )
        if session.active_organization_id is None:
            session.active_organization_id = org.id

        await set_tenant_context(db, org.id)
        await AuditService.record(
            db,
            organization_id=org.id,
            actor_user_id=user.id,
            action="organization.created",
            resource_type="organization",
            resource_id=str(org.id),
            metadata={"name": org.name, "slug": org.slug},
        )
        return org, OrgRole.ADMIN.value

    @staticmethod
    async def list_user_organizations(
        db: AsyncSession, *, user_id: UUID
    ) -> list[tuple[Organization, str]]:
        return await OrganizationRepository.list_user_orgs(db, user_id)

    @staticmethod
    async def update_organization(
        db: AsyncSession,
        *,
        org: Organization,
        actor: User,
        name: str,
    ) -> Organization:
        old_name = org.name
        org.name = name.strip()
        await AuditService.record(
            db,
            organization_id=org.id,
            actor_user_id=actor.id,
            action="organization.updated",
            resource_type="organization",
            resource_id=str(org.id),
            metadata={"old_name": old_name, "new_name": org.name},
        )
        return org

    @staticmethod
    async def list_members(
        db: AsyncSession, *, organization_id: UUID
    ) -> list[tuple[OrganizationMember, User]]:
        return await OrganizationRepository.list_members(db, organization_id)

    @staticmethod
    async def add_member_by_email(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        email: str,
        role: OrgRole,
    ) -> tuple[OrganizationMember, User]:
        target_user = await AuthRepository.get_user_by_email(db, email)
        if target_user is None:
            raise NotFoundError("No registered user found with that email.")

        existing = await OrganizationRepository.get_member_by_user(
            db, organization_id=organization_id, user_id=target_user.id
        )
        if existing is not None:
            raise ConflictError("User is already a member of this organization.")

        member = await OrganizationRepository.add_member(
            db,
            organization_id=organization_id,
            user_id=target_user.id,
            role=role.value,
        )
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="organization.member_added",
            resource_type="organization_member",
            resource_id=str(member.id),
            metadata={"target_user_id": str(target_user.id), "role": role.value},
        )
        return member, target_user

    @staticmethod
    async def update_member_role(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        member_id: UUID,
        new_role: OrgRole,
    ) -> OrganizationMember:
        member = await OrganizationRepository.get_member_by_id(
            db, organization_id=organization_id, member_id=member_id
        )
        if member is None:
            raise NotFoundError("Organization member not found.")

        if member.role == OrgRole.ADMIN.value and new_role != OrgRole.ADMIN:
            admin_count = await OrganizationRepository.count_admins(db, organization_id)
            if admin_count <= 1:
                raise ConflictError("Cannot demote the last organization administrator.")

        old_role = member.role
        member.role = new_role.value
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="organization.member_role_updated",
            resource_type="organization_member",
            resource_id=str(member.id),
            metadata={"old_role": old_role, "new_role": new_role.value},
        )
        return member

    @staticmethod
    async def remove_member(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        member_id: UUID,
    ) -> None:
        member = await OrganizationRepository.get_member_by_id(
            db, organization_id=organization_id, member_id=member_id
        )
        if member is None:
            raise NotFoundError("Organization member not found.")

        if member.role == OrgRole.ADMIN.value:
            admin_count = await OrganizationRepository.count_admins(db, organization_id)
            if admin_count <= 1:
                raise ConflictError("Cannot remove the last organization administrator.")

        target_user_id = str(member.user_id)
        await OrganizationRepository.remove_member_and_clear_sessions(
            db, organization_id=organization_id, member=member
        )
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="organization.member_removed",
            resource_type="organization_member",
            resource_id=str(member_id),
            metadata={"target_user_id": target_user_id},
        )

    @staticmethod
    async def get_member_with_user(
        db: AsyncSession, *, organization_id: UUID, member_id: UUID
    ) -> tuple[OrganizationMember, User]:
        row = await OrganizationRepository.get_member_with_user(
            db, organization_id=organization_id, member_id=member_id
        )
        if row is None:
            raise NotFoundError("Organization member not found.")
        return row

    @staticmethod
    async def list_invites(db: AsyncSession, *, organization_id: UUID) -> list[OrganizationInvite]:
        return await OrganizationRepository.list_invites(db, organization_id)

    @staticmethod
    async def create_invite(
        db: AsyncSession,
        *,
        org: Organization,
        actor: User,
        email: str,
        role: OrgRole,
        settings: Settings,
        replace_existing: bool = False,
    ) -> OrganizationInvite:
        normalized_email = email.strip().lower()
        existing_user = await AuthRepository.get_user_by_email(db, normalized_email)
        if existing_user is not None:
            existing_member = await OrganizationRepository.get_member_by_user(
                db, organization_id=org.id, user_id=existing_user.id
            )
            if existing_member is not None:
                raise ConflictError("User is already a member of this organization.")

        await OrganizationRepository.acquire_invite_lock(
            db, organization_id=org.id, email=normalized_email
        )
        active_invite = await OrganizationRepository.get_active_invite_for_email(
            db, organization_id=org.id, email=normalized_email
        )
        now = datetime.now(UTC)
        if active_invite is not None:
            if not replace_existing:
                raise ConflictError(
                    (
                        f"An active pending invitation already exists for {normalized_email} "
                        f"(expires {active_invite.expires_at.date().isoformat()}). "
                        "Revoke & resend or wait for expiry."
                    ),
                    code="invite_already_pending",
                )
            active_invite.revoked_at = now
            await AuditService.record(
                db,
                organization_id=org.id,
                actor_user_id=actor.id,
                action="organization.invite_revoked",
                resource_type="organization_invite",
                resource_id=str(active_invite.id),
                metadata={"email": active_invite.email, "reason": "replaced"},
            )

        raw_token = generate_token(32)
        expires_at = datetime.now(UTC) + timedelta(hours=settings.org_invite_ttl_hours)
        invite = await OrganizationRepository.create_invite(
            db,
            organization_id=org.id,
            email=normalized_email,
            role=role.value,
            token_hash=hash_token(raw_token),
            invited_by_user_id=actor.id,
            expires_at=expires_at,
        )
        invite_url = f"{settings.frontend_url}/accept-invite?token={raw_token}"
        await get_email_provider(settings).send_organization_invite(
            normalized_email,
            organization_name=org.name,
            role=role.value,
            invite_url=invite_url,
        )
        await AuditService.record(
            db,
            organization_id=org.id,
            actor_user_id=actor.id,
            action="organization.invite_created",
            resource_type="organization_invite",
            resource_id=str(invite.id),
            metadata={"email": normalized_email, "role": role.value},
        )
        return invite

    @staticmethod
    async def revoke_invite(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        invite_id: UUID,
    ) -> None:
        invite = await OrganizationRepository.get_invite_by_id(
            db, organization_id=organization_id, invite_id=invite_id
        )
        if invite is None:
            raise NotFoundError("Invitation not found.")
        if invite.accepted_at is not None:
            raise ConflictError("Accepted invitations cannot be revoked.")
        if invite.revoked_at is None:
            invite.revoked_at = datetime.now(UTC)
            await AuditService.record(
                db,
                organization_id=organization_id,
                actor_user_id=actor.id,
                action="organization.invite_revoked",
                resource_type="organization_invite",
                resource_id=str(invite.id),
                metadata={"email": invite.email},
            )

    @staticmethod
    async def preview_invite(db: AsyncSession, *, raw_token: str) -> dict[str, object]:
        row = await OrganizationRepository.resolve_invite_by_token_hash(db, hash_token(raw_token))
        if row is None or row["revoked_at"] is not None or row["accepted_at"] is not None:
            raise NotFoundError("Invitation is invalid or has already been used.")
        expires_at = row["expires_at"]
        if not isinstance(expires_at, datetime) or expires_at <= datetime.now(UTC):
            raise NotFoundError("Invitation has expired.")
        return row

    @staticmethod
    async def accept_invite(
        db: AsyncSession,
        *,
        user: User,
        session: Session,
        raw_token: str,
    ) -> OrganizationMember:
        row = await OrganizationService.preview_invite(db, raw_token=raw_token)
        invited_email = str(row["email"]).lower()
        if user.email.lower() != invited_email:
            raise ForbiddenError("This invitation was issued to a different email address.")

        org_id = row["organization_id"]
        invite_id = row["invite_id"]
        assert isinstance(org_id, UUID) and isinstance(invite_id, UUID)

        await set_tenant_context(db, org_id)
        stmt = (
            select(OrganizationInvite)
            .where(OrganizationInvite.id == invite_id, OrganizationInvite.organization_id == org_id)
            .with_for_update()
        )
        invite = (await db.execute(stmt)).scalar_one_or_none()
        if (
            invite is None
            or invite.revoked_at is not None
            or invite.accepted_at is not None
            or invite.expires_at <= datetime.now(UTC)
        ):
            raise NotFoundError("Invitation is no longer valid.")

        invite.accepted_at = datetime.now(UTC)

        existing = await OrganizationRepository.get_member_by_user(
            db, organization_id=org_id, user_id=user.id
        )
        if existing is not None:
            member = existing
        else:
            member = await OrganizationRepository.add_member(
                db,
                organization_id=org_id,
                user_id=user.id,
                role=invite.role,
            )

        session.active_organization_id = org_id
        await AuditService.record(
            db,
            organization_id=org_id,
            actor_user_id=user.id,
            action="organization.invite_accepted",
            resource_type="organization_invite",
            resource_id=str(invite.id),
            metadata={"role": member.role},
        )
        return member
