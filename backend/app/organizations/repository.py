"""Database repository for organizations and memberships."""

from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import Session, User
from app.organizations.models import Organization, OrganizationMember


class OrganizationRepository:
    """Data-access layer for organizations and organization_members."""

    @staticmethod
    async def get_by_slug(session: AsyncSession, slug: str) -> Organization | None:
        stmt = select(Organization).where(Organization.slug == slug)
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def create_org(session: AsyncSession, *, name: str, slug: str) -> Organization:
        org = Organization(name=name.strip(), slug=slug)
        session.add(org)
        await session.flush()
        return org

    @staticmethod
    async def add_member(
        session: AsyncSession,
        *,
        organization_id: UUID,
        user_id: UUID,
        role: str,
    ) -> OrganizationMember:
        member = OrganizationMember(
            organization_id=organization_id,
            user_id=user_id,
            role=role,
        )
        session.add(member)
        await session.flush()
        return member

    @staticmethod
    async def list_user_orgs(
        session: AsyncSession, user_id: UUID
    ) -> list[tuple[Organization, str]]:
        stmt = (
            select(Organization, OrganizationMember.role)
            .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
            .where(OrganizationMember.user_id == user_id)
            .order_by(Organization.created_at.asc())
        )
        rows = (await session.execute(stmt)).all()
        return [(r[0], r[1]) for r in rows]

    @staticmethod
    async def list_members(
        session: AsyncSession, organization_id: UUID
    ) -> list[tuple[OrganizationMember, User]]:
        stmt = (
            select(OrganizationMember, User)
            .join(User, User.id == OrganizationMember.user_id)
            .where(OrganizationMember.organization_id == organization_id)
            .order_by(OrganizationMember.created_at.asc())
        )
        rows = (await session.execute(stmt)).all()
        return [(r[0], r[1]) for r in rows]

    @staticmethod
    async def get_member_by_id(
        session: AsyncSession, *, organization_id: UUID, member_id: UUID
    ) -> OrganizationMember | None:
        stmt = select(OrganizationMember).where(
            OrganizationMember.id == member_id,
            OrganizationMember.organization_id == organization_id,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def get_member_by_user(
        session: AsyncSession, *, organization_id: UUID, user_id: UUID
    ) -> OrganizationMember | None:
        stmt = select(OrganizationMember).where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.user_id == user_id,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def count_admins(session: AsyncSession, organization_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(OrganizationMember)
            .where(
                OrganizationMember.organization_id == organization_id,
                OrganizationMember.role == "admin",
            )
        )
        return int((await session.execute(stmt)).scalar_one())

    @staticmethod
    async def remove_member_and_clear_sessions(
        session: AsyncSession, *, organization_id: UUID, member: OrganizationMember
    ) -> None:
        """Atomically remove membership and clear active_organization_id on affected sessions."""
        user_id = member.user_id
        await session.execute(delete(OrganizationMember).where(OrganizationMember.id == member.id))
        await session.execute(
            update(Session)
            .where(
                Session.user_id == user_id,
                Session.active_organization_id == organization_id,
            )
            .values(active_organization_id=None)
        )
