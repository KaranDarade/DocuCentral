"""PR #2 Stage 1 integration tests: audit immutability, FKs, org lifecycle, advisory locks."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.models import AuditEvent
from app.audit.service import AuditService
from app.core.database import (
    acquire_org_lifecycle_exclusive_lock,
    acquire_org_lifecycle_shared_lock,
    set_tenant_context,
    try_acquire_org_lifecycle_shared_lock,
)
from app.organizations.models import OrganizationExecutionLease
from tests.conftest import DEFAULT_ADMIN_URL, DEFAULT_APP_URL, DEFAULT_WORKER_URL


def _to_asyncpg_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://")


async def _seed_user_and_org(
    admin_session_factory: async_sessionmaker[AsyncSession],
    *,
    email_prefix: str = "stage1-db",
) -> tuple[uuid.UUID, uuid.UUID]:
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.users (id, email, full_name, password_hash) "
                "VALUES (:id, :email, :full_name, 'hash')"
            ),
            {
                "id": user_id,
                "email": f"{email_prefix}-{user_id.hex[:8]}@example.com",
                "full_name": "Stage1 Tester",
            },
        )
        await db.execute(
            text("INSERT INTO public.organizations (id, name, slug) VALUES (:id, :name, :slug)"),
            {
                "id": org_id,
                "name": f"Org {org_id.hex[:6]}",
                "slug": f"org-{org_id.hex[:8]}",
            },
        )
        await db.commit()
    return user_id, org_id


async def test_audit_immutability_all_three_roles_and_inherited_privileges(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, org_id = await _seed_user_and_org(admin_session_factory, email_prefix="audit-imm")

    # 1. Verify INSERT and SELECT still succeed cleanly for docucentral_app and docucentral_worker
    async with app_session_factory() as app_db:
        await set_tenant_context(app_db, org_id)
        ev_app = AuditEvent(
            organization_id=org_id,
            actor_user_id=user_id,
            actor_name_snapshot="Stage1 Tester",
            actor_email_snapshot="stage1@example.com",
            action="document.uploaded",
            resource_type="document",
            resource_id=str(uuid.uuid4()),
            metadata_json={"filename": "app.pdf"},
        )
        app_db.add(ev_app)
        await app_db.commit()

    async with worker_session_factory() as wrk_db:
        await set_tenant_context(wrk_db, org_id)
        ev_wrk = await AuditService.record(
            wrk_db,
            organization_id=org_id,
            actor_user_id=None,
            action="document.parsed",
            resource_type="document",
            resource_id=str(uuid.uuid4()),
            metadata={"page_count": 1},
        )
        await wrk_db.commit()
        await set_tenant_context(wrk_db, org_id)
        rows = await AuditService.list_events(wrk_db, organization_id=org_id)
        assert {r.id for r in rows} == {ev_app.id, ev_wrk.id}

    # 2. Verify pg_catalog privileges and recursive inheritance for all 3 roles
    async with admin_session_factory() as db:
        for role_name in ("docucentral_app", "docucentral_worker", "docucentral_queue_definer"):
            for priv in ("UPDATE", "DELETE", "TRUNCATE"):
                has_priv = (
                    await db.execute(
                        text(
                            "SELECT pg_catalog.has_table_privilege(:r, 'public.audit_events', :p)"
                        ),
                        {"r": role_name, "p": priv},
                    )
                ).scalar_one()
                assert has_priv is False, f"{role_name} must not have {priv} on audit_events"

        for priv in ("SELECT", "INSERT"):
            has_app = (
                await db.execute(
                    text(
                        "SELECT pg_catalog.has_table_privilege("
                        "'docucentral_app', 'public.audit_events', :p)"
                    ),
                    {"p": priv},
                )
            ).scalar_one()
            has_wrk = (
                await db.execute(
                    text(
                        "SELECT pg_catalog.has_table_privilege("
                        "'docucentral_worker', 'public.audit_events', :p)"
                    ),
                    {"p": priv},
                )
            ).scalar_one()
            has_qd = (
                await db.execute(
                    text(
                        "SELECT pg_catalog.has_table_privilege("
                        "'docucentral_queue_definer', 'public.audit_events', :p)"
                    ),
                    {"p": priv},
                )
            ).scalar_one()
            assert has_app is True
            assert has_wrk is True
            assert has_qd is False

        # Trigger blocks even superuser / table-owner UPDATE & DELETE
        for dml in (
            "UPDATE public.audit_events SET action = 'tampered' WHERE id = :id",
            "DELETE FROM public.audit_events WHERE id = :id",
        ):
            with pytest.raises(Exception) as exc_info:
                await db.execute(text(dml), {"id": ev_app.id})
            assert "42501" in str(exc_info.value) or "append-only" in str(exc_info.value)
            await db.rollback()

    # 3. Direct asyncpg checks for app, worker, and SET LOCAL ROLE queue_definer
    app_conn = await asyncpg.connect(_to_asyncpg_dsn(DEFAULT_APP_URL))
    worker_conn = await asyncpg.connect(_to_asyncpg_dsn(DEFAULT_WORKER_URL))
    admin_conn = await asyncpg.connect(_to_asyncpg_dsn(DEFAULT_ADMIN_URL))
    try:
        for role_label, conn in (
            ("docucentral_app", app_conn),
            ("docucentral_worker", worker_conn),
        ):
            for stmt in (
                "UPDATE public.audit_events SET action = 'tampered'",
                "DELETE FROM public.audit_events",
                "TRUNCATE public.audit_events",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc_info:
                    await conn.execute(stmt)
                assert exc_info.value.sqlstate == "42501", role_label

        # Test NOLOGIN docucentral_queue_definer inside a transaction via SET LOCAL ROLE
        for stmt in (
            "SELECT count(*) FROM public.audit_events",
            "UPDATE public.audit_events SET action = 'tampered'",
            "DELETE FROM public.audit_events",
            "TRUNCATE public.audit_events",
        ):
            async with admin_conn.transaction():
                await admin_conn.execute("SET LOCAL ROLE docucentral_queue_definer")
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc_info:
                    await admin_conn.execute(stmt)
                assert exc_info.value.sqlstate == "42501"
    finally:
        await app_conn.close()
        await worker_conn.close()
        await admin_conn.close()


async def test_audit_fk_restrict_preserves_history_and_blocks_cascade_deletes(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, org_id = await _seed_user_and_org(admin_session_factory, email_prefix="fk-restrict")

    async with app_session_factory() as db:
        await set_tenant_context(db, org_id)
        legacy_row = AuditEvent(
            organization_id=org_id,
            actor_user_id=user_id,
            action="organization.created",
            resource_type="organization",
            resource_id=str(org_id),
            metadata_json={"name": "Preserved Org"},
        )
        db.add(legacy_row)
        await db.commit()

    # Historical row preserves nullable snapshots cleanly while retaining audit record
    async with admin_session_factory() as db:
        stored = (
            (
                await db.execute(
                    text(
                        "SELECT actor_name_snapshot, actor_email_snapshot "
                        "FROM public.audit_events WHERE id = :id"
                    ),
                    {"id": legacy_row.id},
                )
            )
            .mappings()
            .one()
        )
        assert stored["actor_name_snapshot"] is None
        assert stored["actor_email_snapshot"] is None

        with pytest.raises(IntegrityError):
            await db.execute(
                text("DELETE FROM public.organizations WHERE id = :id"), {"id": org_id}
            )
        await db.rollback()

        with pytest.raises(IntegrityError):
            await db.execute(text("DELETE FROM public.users WHERE id = :id"), {"id": user_id})
        await db.rollback()


async def test_org_lifecycle_schema_execution_lease_rls_and_minimal_org_privileges(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, org_a = await _seed_user_and_org(admin_session_factory, email_prefix="lease-a")
    _, org_b = await _seed_user_and_org(admin_session_factory, email_prefix="lease-b")

    # 1. Verify worker & queue_definer have ZERO UPDATE grant on organizations
    async with admin_session_factory() as db:
        for role_name in ("docucentral_worker", "docucentral_queue_definer"):
            has_upd = (
                await db.execute(
                    text(
                        "SELECT pg_catalog.has_table_privilege("
                        ":r, 'public.organizations', 'UPDATE')"
                    ),
                    {"r": role_name},
                )
            ).scalar_one()
            assert has_upd is False

        org_row = (
            (
                await db.execute(
                    text(
                        "SELECT lifecycle_status, lifecycle_generation, deactivated_at "
                        "FROM public.organizations WHERE id = :id"
                    ),
                    {"id": org_a},
                )
            )
            .mappings()
            .one()
        )
        assert org_row["lifecycle_status"] == "active"
        assert org_row["lifecycle_generation"] == 1
        assert org_row["deactivated_at"] is None

        # CHECK constraint rejects invalid lifecycle_status
        with pytest.raises(IntegrityError):
            await db.execute(
                text("UPDATE public.organizations SET lifecycle_status = 'bogus' WHERE id = :id"),
                {"id": org_a},
            )
        await db.rollback()

    # 2. Verify execution_leases FORCE RLS isolates org_a from org_b across app & worker roles
    lease_id = uuid.uuid4()
    async with worker_session_factory() as wrk_db:
        await set_tenant_context(wrk_db, org_a)
        wrk_db.add(
            OrganizationExecutionLease(
                id=lease_id,
                organization_id=org_a,
                org_lifecycle_generation=1,
                kind="worker_external",
                holder_id="worker-test-1",
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
            )
        )
        await wrk_db.commit()

    async with worker_session_factory() as wrk_db:
        await set_tenant_context(wrk_db, org_b)
        worker_cross_tenant_count = (
            await wrk_db.execute(
                text("SELECT count(*) FROM public.organization_execution_leases WHERE id = :id"),
                {"id": lease_id},
            )
        ).scalar_one()
        assert worker_cross_tenant_count == 0

        await set_tenant_context(wrk_db, org_a)
        worker_own_count = (
            await wrk_db.execute(
                text("SELECT count(*) FROM public.organization_execution_leases WHERE id = :id"),
                {"id": lease_id},
            )
        ).scalar_one()
        assert worker_own_count == 1

    async with app_session_factory() as app_db:
        await set_tenant_context(app_db, org_b)
        cross_tenant_count = (
            await app_db.execute(
                text("SELECT count(*) FROM public.organization_execution_leases WHERE id = :id"),
                {"id": lease_id},
            )
        ).scalar_one()
        assert cross_tenant_count == 0

        await set_tenant_context(app_db, org_a)
        own_count = (
            await app_db.execute(
                text("SELECT count(*) FROM public.organization_execution_leases WHERE id = :id"),
                {"id": lease_id},
            )
        ).scalar_one()
        assert own_count == 1

    # 3. Verify resolve_organization_invite excludes deactivating/deactivated orgs
    async with admin_session_factory() as db:
        invite_id = uuid.uuid4()
        token_hash = f"tok-{org_a.hex}"
        await db.execute(
            text(
                "INSERT INTO public.organization_invites "
                "(id, organization_id, email, role, token_hash, expires_at) "
                "VALUES (:id, :org_id, 'inv@example.com', 'reviewer', :th, :exp)"
            ),
            {
                "id": invite_id,
                "org_id": org_a,
                "th": token_hash,
                "exp": datetime.now(UTC) + timedelta(hours=24),
            },
        )
        await db.execute(
            text(
                "UPDATE public.organizations SET lifecycle_status = 'deactivating' WHERE id = :id"
            ),
            {"id": org_a},
        )
        await db.commit()

    async with app_session_factory() as app_db:
        res_deactivating = (
            await app_db.execute(
                text("SELECT * FROM public.resolve_organization_invite(:th)"),
                {"th": token_hash},
            )
        ).all()
        assert res_deactivating == []


async def test_advisory_lock_simultaneous_job_claim_and_lifecycle_barrier(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, org_frozen = await _seed_user_and_org(admin_session_factory, email_prefix="lock-frozen")
    _, org_active = await _seed_user_and_org(admin_session_factory, email_prefix="lock-active")

    # Enqueue 1 job in org_frozen and 1 job in org_active
    async with admin_session_factory() as db:
        for oid, tag in ((org_frozen, "frozen"), (org_active, "active")):
            doc_id = uuid.uuid4()
            idem = f"idem-{tag}-{oid.hex[:6]}"
            await db.execute(
                text(
                    "INSERT INTO public.job_idempotency_keys "
                    "(organization_id, idempotency_key, document_id, job_type, status_snapshot) "
                    "VALUES (:o, :k, :d, 'parse_document', 'pending')"
                ),
                {"o": oid, "k": idem, "d": doc_id},
            )
            await db.execute(
                text(
                    "INSERT INTO public.processing_jobs "
                    "(organization_id, document_id, job_type, idempotency_key, status, priority) "
                    "VALUES (:o, :d, 'parse_document', :k, 'pending', 5)"
                ),
                {"o": oid, "k": idem, "d": doc_id},
            )
        await db.commit()

    # Case 1: Hold exclusive org_lifecycle lock for org_frozen -> worker claims org_active only
    async with app_session_factory() as lock_db:
        await acquire_org_lifecycle_exclusive_lock(lock_db, org_frozen)
        # Try-lock shared for org_frozen must immediately see contention (False)
        async with worker_session_factory() as wrk_probe:
            assert await try_acquire_org_lifecycle_shared_lock(wrk_probe, org_frozen) is False
            await wrk_probe.rollback()

        async with worker_session_factory() as wrk_claim:
            claimed = (
                (
                    await wrk_claim.execute(
                        text(
                            "SELECT id, organization_id, org_lifecycle_generation "
                            "FROM public.claim_next_jobs('wrk-stage1', 5, 120)"
                        )
                    )
                )
                .mappings()
                .all()
            )
            await wrk_claim.commit()

        assert len(claimed) == 1
        assert claimed[0]["organization_id"] == org_active
        assert claimed[0]["org_lifecycle_generation"] == 1

        # Transition org_frozen to 'deactivating' and commit
        await lock_db.execute(
            text(
                "UPDATE public.organizations "
                "SET lifecycle_status = 'deactivating', lifecycle_generation = 2 "
                "WHERE id = :id"
            ),
            {"id": org_frozen},
        )
        await lock_db.commit()

    # Case 2: Subsequent claim_next_jobs skips org_frozen because lifecycle_status = 'deactivating'
    async with worker_session_factory() as wrk_after:
        claimed_after = (
            (
                await wrk_after.execute(
                    text(
                        "SELECT id, organization_id, org_lifecycle_generation "
                        "FROM public.claim_next_jobs('wrk-stage1', 5, 120)"
                    )
                )
            )
            .mappings()
            .all()
        )
        await wrk_after.commit()
    assert claimed_after == []

    # Case 3: Shared lock held by worker TX1 serializes against exclusive lock in TX-A:
    # TX-A blocks until TX1 commits, then sets 'deactivating'; late TX1 sees 'deactivating'.
    _, org_race = await _seed_user_and_org(admin_session_factory, email_prefix="lock-race")
    tx1_locked = asyncio.Event()
    worker_released = False
    tx_a_waited_until_worker_release = False
    late_worker_saw_status: str | None = None

    async def _worker_holder() -> None:
        nonlocal worker_released
        async with worker_session_factory() as wdb:
            await acquire_org_lifecycle_shared_lock(wdb, org_race)
            await set_tenant_context(wdb, org_race)
            tx1_locked.set()
            await asyncio.sleep(0.15)
            wdb.add(
                OrganizationExecutionLease(
                    organization_id=org_race,
                    org_lifecycle_generation=1,
                    kind="worker_external",
                    holder_id="race-worker",
                    lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
                )
            )
            worker_released = True
            await wdb.commit()

    async def _deactivator() -> None:
        nonlocal tx_a_waited_until_worker_release
        await tx1_locked.wait()
        async with app_session_factory() as adb:
            await acquire_org_lifecycle_exclusive_lock(adb, org_race)
            tx_a_waited_until_worker_release = worker_released
            await adb.execute(
                text(
                    "UPDATE public.organizations "
                    "SET lifecycle_status = 'deactivating', lifecycle_generation = 2 "
                    "WHERE id = :id"
                ),
                {"id": org_race},
            )
            await adb.commit()

    async def _late_worker() -> None:
        nonlocal late_worker_saw_status
        await tx1_locked.wait()
        await asyncio.sleep(0.05)
        async with worker_session_factory() as wdb2:
            await acquire_org_lifecycle_shared_lock(wdb2, org_race)
            late_worker_saw_status = (
                await wdb2.execute(
                    text("SELECT lifecycle_status FROM public.organizations WHERE id = :id"),
                    {"id": org_race},
                )
            ).scalar_one()
            await wdb2.rollback()

    await asyncio.gather(_worker_holder(), _deactivator(), _late_worker())
    assert tx_a_waited_until_worker_release is True
    assert late_worker_saw_status == "deactivating"
