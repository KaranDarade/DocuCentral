"""PostgreSQL role-membership, SECURITY DEFINER, and privilege-escalation tests."""

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import DEFAULT_APP_URL, DEFAULT_WORKER_URL


def _to_asyncpg_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://")


async def test_role_catalog_and_function_ownership(
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with admin_session_factory() as db:
        # 1. Zero direct or transitive membership paths to queue_definer or migrator
        paths = (
            await db.execute(
                text(
                    """
                    WITH RECURSIVE role_tree AS (
                        SELECT member, roleid FROM pg_catalog.pg_auth_members
                        UNION ALL
                        SELECT rt.member, am.roleid
                        FROM role_tree rt
                        JOIN pg_catalog.pg_auth_members am ON am.member = rt.roleid
                    )
                    SELECT count(*)
                    FROM role_tree rt
                    JOIN pg_catalog.pg_roles src ON src.oid = rt.member
                    JOIN pg_catalog.pg_roles dst ON dst.oid = rt.roleid
                    WHERE src.rolname IN ('docucentral_app', 'docucentral_worker')
                      AND dst.rolname IN ('docucentral_queue_definer', 'docucentral_migrator')
                    """
                )
            )
        ).scalar_one()
        assert paths == 0

        # 2. NOINHERIT, NOCREATEROLE, NOSUPERUSER on runtime/definer roles; BYPASSRLS on definer
        rows = (
            (
                await db.execute(
                    text(
                        """
                    SELECT rolname, rolinherit, rolcreaterole, rolsuper, rolcanlogin, rolbypassrls
                    FROM pg_catalog.pg_roles
                    WHERE rolname IN (
                        'docucentral_app', 'docucentral_worker', 'docucentral_queue_definer'
                    )
                    """
                    )
                )
            )
            .mappings()
            .all()
        )
        by_name = {r["rolname"]: r for r in rows}
        assert len(by_name) == 3
        for name in ("docucentral_app", "docucentral_worker", "docucentral_queue_definer"):
            assert by_name[name]["rolinherit"] is False
            assert by_name[name]["rolcreaterole"] is False
            assert by_name[name]["rolsuper"] is False
        assert by_name["docucentral_app"]["rolbypassrls"] is False
        assert by_name["docucentral_worker"]["rolbypassrls"] is False
        assert by_name["docucentral_queue_definer"]["rolbypassrls"] is True
        assert by_name["docucentral_queue_definer"]["rolcanlogin"] is False

        # 3. No CREATE privilege on public for runtime/definer roles
        for role in ("docucentral_app", "docucentral_worker", "docucentral_queue_definer"):
            has_create = (
                await db.execute(
                    text("SELECT has_schema_privilege(:r, 'public', 'CREATE')"), {"r": role}
                )
            ).scalar_one()
            assert has_create is False

        # 4. Exactly the 4 intended SECURITY DEFINER functions owned by docucentral_queue_definer
        fns = (
            (
                await db.execute(
                    text(
                        """
                    SELECT p.proname
                    FROM pg_catalog.pg_proc p
                    JOIN pg_catalog.pg_roles r ON r.oid = p.proowner
                    WHERE r.rolname = 'docucentral_queue_definer'
                      AND p.prosecdef = true
                    ORDER BY p.proname
                    """
                    )
                )
            )
            .scalars()
            .all()
        )
        assert list(fns) == [
            "claim_expired_upload_intents",
            "claim_next_jobs",
            "cleanup_expired_auth_and_queue_data",
            "reap_expired_jobs",
            "reap_stuck_upload_intents",
            "resolve_organization_invite",
        ]

        # 5. FORCE ROW LEVEL SECURITY enabled on all tenant tables
        forced = (
            (
                await db.execute(
                    text(
                        """
                    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relname IN (
                        'ai_runs', 'audit_events', 'conversation_messages', 'conversations',
                        'document_chunks', 'document_pages', 'document_types',
                        'document_versions', 'documents', 'eval_datasets', 'eval_examples',
                        'eval_runs', 'extracted_fields', 'job_idempotency_keys',
                        'notification_preferences', 'notifications', 'organization_invites',
                        'processing_jobs', 'review_decisions', 'review_tasks',
                        'upload_intents', 'validation_results', 'webhook_deliveries',
                        'workflow_executions', 'workflow_rules'
                      )
                    """
                    )
                )
            )
            .mappings()
            .all()
        )
        assert len(forced) == 25
        for tbl in forced:
            assert tbl["relrowsecurity"] is True
            assert tbl["relforcerowsecurity"] is True


async def test_runtime_role_escalation_rejected_with_42501() -> None:
    app_conn = await asyncpg.connect(_to_asyncpg_dsn(DEFAULT_APP_URL))
    worker_conn = await asyncpg.connect(_to_asyncpg_dsn(DEFAULT_WORKER_URL))
    try:
        for stmt in (
            "SET ROLE docucentral_queue_definer",
            "ALTER ROLE docucentral_app BYPASSRLS",
            "ALTER FUNCTION public.claim_next_jobs(TEXT, INT, INT) OWNER TO docucentral_app",
            "CREATE TABLE public.evil_app (x int)",
            "SELECT * FROM public.claim_next_jobs('x', 1, 60)",
            "SELECT public.reap_expired_jobs()",
            "SELECT * FROM public.claim_expired_upload_intents('x', 1, 60)",
            "SELECT public.reap_stuck_upload_intents()",
            "SELECT public.cleanup_expired_auth_and_queue_data(10)",
        ):
            try:
                await app_conn.execute(stmt)
            except asyncpg.InsufficientPrivilegeError as exc:
                assert exc.sqlstate == "42501"
            else:
                pytest.fail(f"Expected 42501 for docucentral_app executing: {stmt}")

        for stmt in (
            "SET ROLE docucentral_queue_definer",
            "GRANT docucentral_queue_definer TO docucentral_worker",
            "ALTER ROLE docucentral_worker BYPASSRLS",
            "CREATE OR REPLACE FUNCTION public.reap_expired_jobs() "
            "RETURNS INT LANGUAGE sql AS 'SELECT 0;'",
            "ALTER FUNCTION public.claim_expired_upload_intents(TEXT, INT, INT) "
            "OWNER TO docucentral_worker",
            "SELECT count(*) FROM public.users",
            "SELECT * FROM public.resolve_organization_invite('deadbeef')",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc_info:
                await worker_conn.execute(stmt)
            assert exc_info.value.sqlstate == "42501"
    finally:
        await app_conn.close()
        await worker_conn.close()
