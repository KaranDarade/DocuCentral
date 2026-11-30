"""Organization and membership business logic."""

import re
import secrets
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.models import Session, User
from app.auth.repository import AuthRepository
from app.core.database import set_tenant_context
from app.core.exceptions import ConflictError, NotFoundError
from app.organizations.models import Organization, OrganizationMember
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
