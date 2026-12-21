"""Organization and membership business logic."""

import asyncio
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.service import AuditService
from app.auth.email import get_email_provider, mask_email
from app.auth.models import Session, User
from app.auth.repository import AuthRepository
from app.core.config import Settings
from app.core.database import (
    acquire_org_lifecycle_exclusive_lock,
    is_unique_violation,
    set_tenant_context,
)
from app.core.exceptions import (
    AuthenticationError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnprocessableEntityError,
)
from app.core.security import generate_token, hash_token, verify_password
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    verify_org_active_for_commit,
)
from app.organizations.models import (
    Organization,
    OrganizationExecutionLease,
    OrganizationInvite,
    OrganizationMember,
)
from app.organizations.permissions import OrgRole
from app.organizations.repository import OrganizationRepository
from app.processing.models import JobStatus, ProcessingJob


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "org"
    return f"{base[:90]}-{secrets.token_hex(3)}"


logger = structlog.get_logger("docucentral.organizations")


async def _verify_org_active_and_lock_members(db: AsyncSession, *, organization_id: UUID) -> None:
    """Enforce parent-first lock order: org lifecycle shared lock -> org_members:<org_id>."""
    try:
        await verify_org_active_for_commit(db, organization_id=organization_id)
    except (OrganizationDeactivatedError, StaleOrgGenerationError) as exc:
        raise ConflictError(
            "Organization is deactivating or deactivated.", code="org_not_active"
        ) from exc
    await OrganizationRepository.acquire_members_lock(db, organization_id=organization_id)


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

        try:
            async with db.begin_nested():
                org = await OrganizationRepository.create_org(db, name=name, slug=final_slug)
        except IntegrityError as exc:
            if is_unique_violation(exc):
                raise ConflictError(
                    "Organization slug already exists.", code="slug_exists"
                ) from exc
            raise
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

        await _verify_org_active_and_lock_members(db, organization_id=organization_id)

        existing = await OrganizationRepository.get_member_by_user(
            db, organization_id=organization_id, user_id=target_user.id
        )
        if existing is not None:
            raise ConflictError("User is already a member of this organization.")

        try:
            async with db.begin_nested():
                member = await OrganizationRepository.add_member(
                    db,
                    organization_id=organization_id,
                    user_id=target_user.id,
                    role=role.value,
                )
        except IntegrityError as exc:
            if is_unique_violation(exc):
                raise ConflictError("User is already a member of this organization.") from exc
            raise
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
        await _verify_org_active_and_lock_members(db, organization_id=organization_id)
        member = await OrganizationRepository.get_member_by_id(
            db, organization_id=organization_id, member_id=member_id, for_update=True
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
        await _verify_org_active_and_lock_members(db, organization_id=organization_id)
        member = await OrganizationRepository.get_member_by_id(
            db, organization_id=organization_id, member_id=member_id, for_update=True
        )
        if member is None:
            raise NotFoundError("Organization member not found.")

        if member.role == OrgRole.ADMIN.value:
            admin_count = await OrganizationRepository.count_admins(db, organization_id)
            if admin_count <= 1:
                raise ConflictError("Cannot remove the last organization administrator.")

        target_user_id = str(member.user_id)
        deleted = await OrganizationRepository.remove_member_and_clear_sessions(
            db, organization_id=organization_id, member=member
        )
        if deleted != 1:
            raise ConflictError("Organization member was concurrently removed.")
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
        try:
            await verify_org_active_for_commit(db, organization_id=org.id)
        except (OrganizationDeactivatedError, StaleOrgGenerationError) as exc:
            raise ConflictError(
                "Organization is deactivating or deactivated.", code="org_not_active"
            ) from exc

        await OrganizationRepository.acquire_invite_lock(
            db, organization_id=org.id, email=normalized_email
        )
        existing_user = await AuthRepository.get_user_by_email(db, normalized_email)
        if existing_user is not None:
            existing_member = await OrganizationRepository.get_member_by_user(
                db, organization_id=org.id, user_id=existing_user.id
            )
            if existing_member is not None:
                raise ConflictError("User is already a member of this organization.")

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
        await AuditService.record(
            db,
            organization_id=org.id,
            actor_user_id=actor.id,
            action="organization.invite_created",
            resource_type="organization_invite",
            resource_id=str(invite.id),
            metadata={"email": normalized_email, "role": role.value},
        )
        # Persist invitation & audit log before releasing DB locks / invoking external SMTP.
        await db.commit()

        invite_url = f"{settings.frontend_url}/accept-invite?token={raw_token}"
        try:
            await get_email_provider(settings).send_organization_invite(
                normalized_email,
                organization_name=org.name,
                role=role.value,
                invite_url=invite_url,
            )
        except Exception as exc:
            logger.error(
                "organization_invite_email_failed",
                organization_id=str(org.id),
                recipient=mask_email(normalized_email),
                error_type=type(exc).__name__,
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
        try:
            await verify_org_active_for_commit(db, organization_id=org_id)
        except OrganizationDeactivatedError as exc:
            raise NotFoundError("Invitation is no longer valid.") from exc

        await OrganizationRepository.acquire_members_lock(db, organization_id=org_id)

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
            try:
                async with db.begin_nested():
                    member = await OrganizationRepository.add_member(
                        db,
                        organization_id=org_id,
                        user_id=user.id,
                        role=invite.role,
                    )
            except IntegrityError as exc:
                if is_unique_violation(exc):
                    existing_retry = await OrganizationRepository.get_member_by_user(
                        db, organization_id=org_id, user_id=user.id
                    )
                    if existing_retry is None:
                        raise
                    member = existing_retry
                else:
                    raise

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

    @staticmethod
    async def list_deactivated_admin_orgs(db: AsyncSession, *, user_id: UUID) -> list[Organization]:
        return await OrganizationRepository.list_deactivated_admin_orgs(db, user_id)

    @staticmethod
    async def count_active_barrier_work(
        db: AsyncSession, *, organization_id: UUID
    ) -> tuple[int, int]:
        """Count unexpired running jobs and active execution leases for drain/restore checks."""
        await set_tenant_context(db, organization_id)
        now = datetime.now(UTC)
        running_jobs = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(ProcessingJob)
                    .where(
                        ProcessingJob.organization_id == organization_id,
                        ProcessingJob.status == JobStatus.RUNNING,
                        ProcessingJob.lease_expires_at.is_not(None),
                        ProcessingJob.lease_expires_at > now,
                    )
                )
            ).scalar_one()
        )
        active_leases = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(OrganizationExecutionLease)
                    .where(
                        OrganizationExecutionLease.organization_id == organization_id,
                        OrganizationExecutionLease.lease_expires_at > now,
                    )
                )
            ).scalar_one()
        )
        return running_jobs, active_leases

    @staticmethod
    async def get_lifecycle_snapshot(
        db: AsyncSession, *, org_id: UUID
    ) -> tuple[Organization, int, int]:
        org = (
            await db.execute(select(Organization).where(Organization.id == org_id))
        ).scalar_one_or_none()
        if org is None:
            raise NotFoundError("Organization not found.")
        running_jobs, active_leases = await OrganizationService.count_active_barrier_work(
            db, organization_id=org.id
        )
        return org, running_jobs, active_leases

    @staticmethod
    async def deactivate_organization(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        org_id: UUID,
        actor: User,
        confirm_name: str,
        confirm_slug: str,
        current_password: str,
        reason: str | None,
        drain_timeout_seconds: float,
    ) -> Organization:
        """Two-phase deactivation barrier (TX-A -> Async Drain -> TX-B)."""
        if not verify_password(current_password, actor.password_hash):
            raise AuthenticationError("Incorrect password.")

        clean_reason = reason.strip() if reason and reason.strip() else None

        # Phase 1 — TX-A: Enter 'deactivating' barrier under exclusive org_lifecycle lock
        async with session_factory() as db:
            await acquire_org_lifecycle_exclusive_lock(db, org_id)
            org = (
                await db.execute(
                    select(Organization).where(Organization.id == org_id).with_for_update()
                )
            ).scalar_one_or_none()
            if org is None:
                raise NotFoundError("Organization not found.")

            await set_tenant_context(db, org.id)
            if confirm_name.strip() != org.name or confirm_slug.strip() != org.slug:
                raise UnprocessableEntityError(
                    "Organization name and slug confirmation must exactly match."
                )

            if org.lifecycle_status == "deactivated":
                raise ConflictError(
                    "Organization is already deactivated.", code="already_deactivated"
                )

            if org.lifecycle_status == "active":
                org.lifecycle_status = "deactivating"
                org.lifecycle_generation += 1
                org.deactivation_requested_at = datetime.now(UTC)
                org.deactivated_by_user_id = actor.id
                org.deactivation_reason = clean_reason
            elif (
                org.lifecycle_status == "deactivating"
                and clean_reason
                and not org.deactivation_reason
            ):
                org.deactivation_reason = clean_reason
            deactivating_generation = int(org.lifecycle_generation)
            await db.commit()

        # Phase 2 — Bounded async drain outside any DB transaction
        deadline = time.monotonic() + max(0.05, drain_timeout_seconds)
        drained = False
        while True:
            async with session_factory() as db:
                running_jobs, active_leases = await OrganizationService.count_active_barrier_work(
                    db, organization_id=org_id
                )
                await db.commit()
            if running_jobs == 0 and active_leases == 0:
                drained = True
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(0.15, max(0.02, deadline - time.monotonic())))

        if not drained:
            raise ConflictError(
                "Organization deactivation is still draining in-flight operations; retry shortly.",
                code="org_deactivation_draining",
            )

        # Phase 3 — TX-B: Finalize 'deactivated' once zero running jobs and zero leases exist
        async with session_factory() as db:
            await acquire_org_lifecycle_exclusive_lock(db, org_id)
            org = (
                await db.execute(
                    select(Organization).where(Organization.id == org_id).with_for_update()
                )
            ).scalar_one_or_none()
            if org is None:
                raise NotFoundError("Organization not found.")

            await set_tenant_context(db, org.id)
            if (
                org.lifecycle_status == "deactivated"
                and int(org.lifecycle_generation) == deactivating_generation
            ):
                await db.commit()
                return org
            if (
                org.lifecycle_status != "deactivating"
                or int(org.lifecycle_generation) != deactivating_generation
            ):
                await db.commit()
                raise ConflictError(
                    "Organization lifecycle state changed concurrently; deactivation aborted.",
                    code="org_lifecycle_conflict",
                )

            running_jobs, active_leases = await OrganizationService.count_active_barrier_work(
                db, organization_id=org_id
            )
            if running_jobs > 0 or active_leases > 0:
                await db.commit()
                raise ConflictError(
                    "Organization deactivation is draining new/active operations; retry shortly.",
                    code="org_deactivation_draining",
                )

            now = datetime.now(UTC)
            org.lifecycle_status = "deactivated"
            org.deactivated_at = now
            org.deactivated_by_user_id = actor.id

            # Revoke pending invites & clear sessions referencing this organization
            await db.execute(
                update(OrganizationInvite)
                .where(
                    OrganizationInvite.organization_id == org_id,
                    OrganizationInvite.accepted_at.is_(None),
                    OrganizationInvite.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            await db.execute(
                update(Session)
                .where(Session.active_organization_id == org_id)
                .values(active_organization_id=None)
            )
            await AuditService.record(
                db,
                organization_id=org.id,
                actor_user_id=actor.id,
                actor_user=actor,
                action="organization.deactivated",
                resource_type="organization",
                resource_id=str(org.id),
                metadata={
                    "name": org.name,
                    "slug": org.slug,
                    "reason": org.deactivation_reason,
                    "lifecycle_generation": org.lifecycle_generation,
                },
            )
            await db.commit()
            await db.refresh(org)
            return org

    @staticmethod
    async def restore_organization(
        db: AsyncSession,
        *,
        org_id: UUID,
        actor: User,
        session_id: UUID,
        current_password: str,
    ) -> Organization:
        """Restore a deactivated (or drained deactivating) org under exclusive lock."""
        if not verify_password(current_password, actor.password_hash):
            raise AuthenticationError("Incorrect password.")

        await acquire_org_lifecycle_exclusive_lock(db, org_id)
        org = (
            await db.execute(
                select(Organization).where(Organization.id == org_id).with_for_update()
            )
        ).scalar_one_or_none()
        if org is None:
            raise NotFoundError("Organization not found.")

        await set_tenant_context(db, org.id)
        if org.lifecycle_status == "active":
            raise ConflictError("Organization is already active.", code="already_active")

        running_jobs, active_leases = await OrganizationService.count_active_barrier_work(
            db, organization_id=org_id
        )
        if running_jobs > 0 or active_leases > 0:
            raise ConflictError(
                "Cannot restore organization while previous jobs or execution leases remain open.",
                code="org_deactivation_draining",
            )

        org.lifecycle_status = "active"
        org.deactivated_at = None
        org.deactivation_requested_at = None
        org.deactivated_by_user_id = None
        org.deactivation_reason = None
        org.lifecycle_generation += 1

        await db.execute(
            update(Session).where(Session.id == session_id).values(active_organization_id=org.id)
        )
        await AuditService.record(
            db,
            organization_id=org.id,
            actor_user_id=actor.id,
            actor_user=actor,
            action="organization.restored",
            resource_type="organization",
            resource_id=str(org.id),
            metadata={
                "name": org.name,
                "slug": org.slug,
                "lifecycle_generation": org.lifecycle_generation,
            },
        )
        await db.flush()
        return org
