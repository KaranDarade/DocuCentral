"""Database repository for organizations and memberships."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import Session, User
from app.organizations.models import Organization, OrganizationInvite, OrganizationMember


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
        session: AsyncSession, user_id: UUID, *, include_inactive: bool = False
    ) -> list[tuple[Organization, str]]:
        stmt = (
            select(Organization, OrganizationMember.role)
            .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
            .where(OrganizationMember.user_id == user_id)
        )
        if not include_inactive:
            stmt = stmt.where(
                Organization.lifecycle_status == "active",
                Organization.deactivated_at.is_(None),
            )
        stmt = stmt.order_by(Organization.created_at.asc())
        rows = (await session.execute(stmt)).all()
        return [(r[0], r[1]) for r in rows]

    @staticmethod
    async def list_deactivated_admin_orgs(
        session: AsyncSession, user_id: UUID
    ) -> list[Organization]:
        stmt = (
            select(Organization)
            .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
            .where(
                OrganizationMember.user_id == user_id,
                OrganizationMember.role == "admin",
                Organization.lifecycle_status.in_(["deactivating", "deactivated"]),
            )
            .order_by(Organization.deactivation_requested_at.desc().nullslast())
        )
        return list((await session.execute(stmt)).scalars().all())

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
    async def acquire_members_lock(session: AsyncSession, *, organization_id: UUID) -> None:
        """Serialize organization membership mutations per organization within TX."""
        lock_key = f"org_members:{organization_id}"
        await session.execute(
            text(
                "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:lock_key, 0))"
            ),
            {"lock_key": lock_key},
        )

    @staticmethod
    async def get_member_by_id(
        session: AsyncSession,
        *,
        organization_id: UUID,
        member_id: UUID,
        for_update: bool = False,
    ) -> OrganizationMember | None:
        stmt = select(OrganizationMember).where(
            OrganizationMember.id == member_id,
            OrganizationMember.organization_id == organization_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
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
    async def get_member_with_user(
        session: AsyncSession, *, organization_id: UUID, member_id: UUID
    ) -> tuple[OrganizationMember, User] | None:
        stmt = (
            select(OrganizationMember, User)
            .join(User, User.id == OrganizationMember.user_id)
            .where(
                OrganizationMember.id == member_id,
                OrganizationMember.organization_id == organization_id,
            )
        )
        row = (await session.execute(stmt)).first()
        if row is None:
            return None
        return row[0], row[1]

    @staticmethod
    async def list_invites(
        session: AsyncSession, organization_id: UUID
    ) -> list[OrganizationInvite]:
        stmt = (
            select(OrganizationInvite)
            .where(OrganizationInvite.organization_id == organization_id)
            .order_by(OrganizationInvite.created_at.desc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def acquire_invite_lock(
        session: AsyncSession, *, organization_id: UUID, email: str
    ) -> None:
        """Serialize invite mutations per (organization_id, lowercase email) within TX."""
        lock_key = f"org_invite:{organization_id}:{email.lower()}"
        await session.execute(
            text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(:lock_key))"),
            {"lock_key": lock_key},
        )

    @staticmethod
    async def get_active_invite_for_email(
        session: AsyncSession, *, organization_id: UUID, email: str
    ) -> OrganizationInvite | None:
        now = datetime.now(UTC)
        stmt = (
            select(OrganizationInvite)
            .where(
                OrganizationInvite.organization_id == organization_id,
                func.lower(OrganizationInvite.email) == email.lower(),
                OrganizationInvite.accepted_at.is_(None),
                OrganizationInvite.revoked_at.is_(None),
                OrganizationInvite.expires_at > now,
            )
            .order_by(OrganizationInvite.created_at.desc())
            .limit(1)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def get_invite_by_id(
        session: AsyncSession, *, organization_id: UUID, invite_id: UUID
    ) -> OrganizationInvite | None:
        stmt = select(OrganizationInvite).where(
            OrganizationInvite.id == invite_id,
            OrganizationInvite.organization_id == organization_id,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def create_invite(
        session: AsyncSession,
        *,
        organization_id: UUID,
        email: str,
        role: str,
        token_hash: str,
        invited_by_user_id: UUID,
        expires_at: object,
    ) -> OrganizationInvite:
        invite = OrganizationInvite(
            organization_id=organization_id,
            email=email.lower(),
            role=role,
            token_hash=token_hash,
            invited_by_user_id=invited_by_user_id,
            expires_at=expires_at,
        )
        session.add(invite)
        await session.flush()
        return invite

    @staticmethod
    async def resolve_invite_by_token_hash(
        session: AsyncSession, token_hash: str
    ) -> dict[str, object] | None:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT invite_id, organization_id, organization_name, "
                        "email, role, expires_at, accepted_at, revoked_at "
                        "FROM public.resolve_organization_invite(:token_hash)"
                    ),
                    {"token_hash": token_hash},
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row is not None else None

    @staticmethod
    async def remove_member_and_clear_sessions(
        session: AsyncSession, *, organization_id: UUID, member: OrganizationMember
    ) -> int:
        """Atomically remove membership and clear active_organization_id on affected sessions."""
        user_id = member.user_id
        res = await session.execute(
            delete(OrganizationMember).where(
                OrganizationMember.id == member.id,
                OrganizationMember.organization_id == organization_id,
            )
        )
        deleted = int(res.rowcount or 0)  # type: ignore[attr-defined]
        if deleted:
            await session.execute(
                update(Session)
                .where(
                    Session.user_id == user_id,
                    Session.active_organization_id == organization_id,
                )
                .values(active_organization_id=None)
            )
        return deleted
