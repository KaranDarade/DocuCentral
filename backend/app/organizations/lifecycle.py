"""Shared execution-lease and generation-fencing helpers for org lifecycle safety."""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import acquire_org_lifecycle_shared_lock, set_tenant_context
from app.organizations.models import OrganizationExecutionLease

LeaseKind = Literal["worker_external", "rag_stream", "audit_assistant"]


class OrganizationDeactivatedError(RuntimeError):
    """Raised when an operation is blocked because the organization is deactivating/deactivated."""


class StaleOrgGenerationError(RuntimeError):
    """Raised when an in-flight worker belongs to a superseded org lifecycle_generation."""


async def verify_org_active_for_commit(
    session: AsyncSession,
    *,
    organization_id: UUID,
    expected_generation: int | None = None,
) -> int:
    """Acquire shared org_lifecycle lock and verify active status & generation inside TX.

    Requires zero UPDATE privileges on organizations (safe for both docucentral_app and
    docucentral_worker). Serializes against TX-A's exclusive org_lifecycle advisory lock.
    """
    await acquire_org_lifecycle_shared_lock(session, organization_id)
    row = (
        (
            await session.execute(
                text(
                    "SELECT lifecycle_status, lifecycle_generation, deactivated_at "
                    "FROM public.organizations WHERE id = :org_id"
                ),
                {"org_id": organization_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["lifecycle_status"] != "active" or row["deactivated_at"] is not None:
        raise OrganizationDeactivatedError(f"Organization {organization_id} is not active.")
    current_gen = int(row["lifecycle_generation"])
    if expected_generation is not None and current_gen != expected_generation:
        raise StaleOrgGenerationError(
            f"Organization {organization_id} lifecycle_generation={current_gen} "
            f"superseded expected {expected_generation}."
        )
    return current_gen


async def verify_org_active_or_draining_for_commit(
    session: AsyncSession,
    *,
    organization_id: UUID,
    acquired_generation: int,
) -> int:
    """Verify org is either active at acquired_generation OR draining right after TX-A.

    Allows an already-started operation from `acquired_generation` to persist its final
    outcome while the organization is draining (`deactivating` at `acquired_generation + 1`),
    while rejecting `deactivated` orgs or operations superseded by a newer lifecycle era.
    """
    await acquire_org_lifecycle_shared_lock(session, organization_id)
    row = (
        (
            await session.execute(
                text(
                    "SELECT lifecycle_status, lifecycle_generation, deactivated_at "
                    "FROM public.organizations WHERE id = :org_id"
                ),
                {"org_id": organization_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["deactivated_at"] is not None:
        raise OrganizationDeactivatedError(f"Organization {organization_id} is deactivated.")
    status = str(row["lifecycle_status"])
    current_gen = int(row["lifecycle_generation"])
    if status == "active":
        if current_gen != acquired_generation:
            raise StaleOrgGenerationError(
                f"Organization {organization_id} lifecycle_generation={current_gen} "
                f"superseded expected {acquired_generation}."
            )
        return current_gen
    if status == "deactivating" and current_gen == acquired_generation + 1:
        return current_gen
    if status == "deactivating":
        raise StaleOrgGenerationError(
            f"Organization {organization_id} lifecycle_generation={current_gen} "
            f"superseded expected draining generation {acquired_generation + 1}."
        )
    raise OrganizationDeactivatedError(f"Organization {organization_id} is not active.")


async def acquire_execution_lease(
    session: AsyncSession,
    *,
    organization_id: UUID,
    expected_generation: int | None,
    kind: LeaseKind,
    holder_id: str,
    ttl_seconds: int = 180,
) -> tuple[UUID, int]:
    """Verify org is active under shared advisory lock and register an execution lease."""
    current_gen = await verify_org_active_for_commit(
        session,
        organization_id=organization_id,
        expected_generation=expected_generation,
    )
    await set_tenant_context(session, organization_id)
    lease_id = uuid.uuid4()
    session.add(
        OrganizationExecutionLease(
            id=lease_id,
            organization_id=organization_id,
            org_lifecycle_generation=current_gen,
            kind=kind,
            holder_id=holder_id[:120],
            lease_expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        )
    )
    await session.flush()
    return lease_id, current_gen


async def extend_execution_lease(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organization_id: UUID,
    lease_id: UUID,
    expected_generation: int,
    ttl_seconds: int = 180,
) -> bool:
    """Extend an active or draining execution lease's TTL under shared lifecycle lock."""
    async with session_factory() as db:
        try:
            await verify_org_active_or_draining_for_commit(
                db,
                organization_id=organization_id,
                acquired_generation=expected_generation,
            )
        except (OrganizationDeactivatedError, StaleOrgGenerationError):
            await db.rollback()
            return False

        await set_tenant_context(db, organization_id)
        res = await db.execute(
            update(OrganizationExecutionLease)
            .where(
                OrganizationExecutionLease.id == lease_id,
                OrganizationExecutionLease.organization_id == organization_id,
                OrganizationExecutionLease.org_lifecycle_generation == expected_generation,
            )
            .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds))
        )
        await db.commit()
        return (res.rowcount or 0) == 1  # type: ignore[attr-defined]


async def extend_job_execution_leases(
    session: AsyncSession,
    *,
    organization_id: UUID,
    job_id: int,
    expected_generation: int,
    ttl_seconds: int = 180,
) -> int:
    """Extend worker_external execution leases held by an active job under caller TX."""
    await set_tenant_context(session, organization_id)
    holder_ids = (
        f"parse:{job_id}",
        f"extract:{job_id}",
        f"index:{job_id}",
        f"webhook:{job_id}",
    )
    res = await session.execute(
        update(OrganizationExecutionLease)
        .where(
            OrganizationExecutionLease.organization_id == organization_id,
            OrganizationExecutionLease.org_lifecycle_generation == expected_generation,
            OrganizationExecutionLease.holder_id.in_(holder_ids),
        )
        .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds))
    )
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


async def release_execution_lease(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organization_id: UUID,
    lease_id: UUID,
) -> None:
    """Delete an execution lease cleanly in its own short transaction."""
    with contextlib.suppress(Exception):
        async with session_factory() as db:
            await set_tenant_context(db, organization_id)
            await db.execute(
                delete(OrganizationExecutionLease).where(
                    OrganizationExecutionLease.id == lease_id,
                    OrganizationExecutionLease.organization_id == organization_id,
                )
            )
            await db.commit()
