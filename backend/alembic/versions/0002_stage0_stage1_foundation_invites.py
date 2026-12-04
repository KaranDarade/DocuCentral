"""Stage 0 & Stage 1: updated_at triggers, reaper sync, retention cleanup, and organization invites.

Revision ID: 0002_stage0_stage1_foundation_invites
Revises: 0001_phase1_foundation
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_foundation_invites"
down_revision: str | None = "0001_phase1_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _exec(*statements: str) -> None:
    """Execute each SQL statement separately (asyncpg rejects multi-statement prepared calls)."""
    for stmt in statements:
        op.execute(stmt)


def upgrade() -> None:
    # 1. Generic updated_at trigger function and triggers for mutable tables
    _exec(
        """
        CREATE OR REPLACE FUNCTION public.touch_updated_at()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            NEW.updated_at = pg_catalog.now();
            RETURN NEW;
        END;
        $$;
        """,
    )
    for tbl in (
        "users",
        "organizations",
        "organization_members",
        "processing_jobs",
        "upload_intents",
    ):
        _exec(
            f"""
            CREATE TRIGGER trg_{tbl}_touch_updated_at
                BEFORE UPDATE ON public.{tbl}
                FOR EACH ROW
                EXECUTE FUNCTION public.touch_updated_at();
            """
        )

    # 2. Organization invitations (tenant-scoped with FORCE RLS)
    op.create_table(
        "organization_invites",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("role", sa.String(32), nullable=False, server_default="reviewer"),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column(
            "invited_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index(
        "ix_organization_invites_organization_id",
        "organization_invites",
        ["organization_id"],
    )
    op.create_index(
        "ix_organization_invites_token_hash",
        "organization_invites",
        ["token_hash"],
        unique=True,
    )
    _exec(
        "ALTER TABLE public.organization_invites ENABLE ROW LEVEL SECURITY;",
        "ALTER TABLE public.organization_invites FORCE ROW LEVEL SECURITY;",
        """
        CREATE POLICY tenant_isolation_organization_invites ON public.organization_invites
            USING (
                organization_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')::uuid
            )
            WITH CHECK (
                organization_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')::uuid
            );
        """,
        "GRANT SELECT, INSERT, UPDATE, DELETE ON public.organization_invites TO docucentral_app;",
    )

    # 3. Minimum column-level grants for docucentral_queue_definer
    _exec(
        """
        GRANT SELECT (organization_id, idempotency_key, expires_at),
              UPDATE (status_snapshot),
              DELETE
        ON public.job_idempotency_keys TO docucentral_queue_definer;
        """,
        """
        GRANT SELECT (id, status, updated_at), DELETE
        ON public.processing_jobs TO docucentral_queue_definer;
        """,
        """
        GRANT SELECT (id, absolute_expires_at, idle_expires_at), DELETE
        ON public.sessions TO docucentral_queue_definer;
        """,
        """
        GRANT SELECT (id, used_at, expires_at), DELETE
        ON public.password_reset_tokens TO docucentral_queue_definer;
        """,
        """
        GRANT SELECT (id, organization_id, email, role, token_hash, expires_at, accepted_at, revoked_at)
        ON public.organization_invites TO docucentral_queue_definer;
        """,
        "GRANT SELECT (id, name) ON public.organizations TO docucentral_queue_definer;",
    )

    # 4. Sync job_idempotency_keys tombstone when reap_expired_jobs() marks a job dead
    _exec(
        "GRANT CREATE ON SCHEMA public TO docucentral_queue_definer;",
        "SET LOCAL ROLE docucentral_queue_definer;",
        """
        CREATE OR REPLACE FUNCTION public.reap_expired_jobs()
        RETURNS INT
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH updated AS (
                UPDATE public.processing_jobs
                SET status = CASE
                        WHEN attempts >= max_attempts THEN 'dead'::public.job_status
                        ELSE 'pending'::public.job_status
                    END,
                    run_at = CASE
                        WHEN attempts >= max_attempts THEN pg_catalog.now()
                        ELSE pg_catalog.now() + pg_catalog.make_interval(
                            secs => pg_catalog.random() * LEAST(3600.0, 5.0 * pg_catalog.power(2, GREATEST(attempts - 1, 0)))
                        )
                    END,
                    locked_by = NULL,
                    lease_expires_at = NULL,
                    last_error = COALESCE(last_error, '') || E'\\n[reaper] lease expired at ' || pg_catalog.now()::text,
                    updated_at = pg_catalog.now()
                WHERE status = 'running'
                  AND lease_expires_at < pg_catalog.now()
                RETURNING organization_id, idempotency_key, status
            ),
            sync_tombstones AS (
                UPDATE public.job_idempotency_keys AS jik
                SET status_snapshot = 'dead'
                FROM updated AS u
                WHERE u.status = 'dead'::public.job_status
                  AND jik.organization_id = u.organization_id
                  AND jik.idempotency_key = u.idempotency_key
            )
            SELECT pg_catalog.count(*)::INT FROM updated;
        $$;
        """,
        "RESET ROLE;",
        "REVOKE CREATE ON SCHEMA public FROM docucentral_queue_definer;",
    )

    # 5. Bounded retention cleanup & exact-hash invite resolution
    _exec(
        "GRANT CREATE ON SCHEMA public TO docucentral_queue_definer;",
        "SET LOCAL ROLE docucentral_queue_definer;",
        """
        CREATE FUNCTION public.cleanup_expired_auth_and_queue_data(p_batch_size INT DEFAULT 500)
        RETURNS INT
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH del_sessions AS (
                DELETE FROM public.sessions
                WHERE id IN (
                    SELECT id FROM public.sessions
                    WHERE absolute_expires_at < pg_catalog.now() - interval '7 days'
                       OR idle_expires_at < pg_catalog.now() - interval '7 days'
                    LIMIT p_batch_size
                )
                RETURNING 1
            ),
            del_resets AS (
                DELETE FROM public.password_reset_tokens
                WHERE id IN (
                    SELECT id FROM public.password_reset_tokens
                    WHERE expires_at < pg_catalog.now() - interval '7 days'
                       OR used_at < pg_catalog.now() - interval '7 days'
                    LIMIT p_batch_size
                )
                RETURNING 1
            ),
            del_jobs AS (
                DELETE FROM public.processing_jobs
                WHERE id IN (
                    SELECT id FROM public.processing_jobs
                    WHERE status IN ('completed', 'dead')
                      AND updated_at < pg_catalog.now() - interval '90 days'
                    LIMIT p_batch_size
                )
                RETURNING 1
            ),
            del_tombstones AS (
                DELETE FROM public.job_idempotency_keys
                WHERE (organization_id, idempotency_key) IN (
                    SELECT organization_id, idempotency_key
                    FROM public.job_idempotency_keys
                    WHERE expires_at < pg_catalog.now()
                    LIMIT p_batch_size
                )
                RETURNING 1
            )
            SELECT (
                (SELECT pg_catalog.count(*) FROM del_sessions) +
                (SELECT pg_catalog.count(*) FROM del_resets) +
                (SELECT pg_catalog.count(*) FROM del_jobs) +
                (SELECT pg_catalog.count(*) FROM del_tombstones)
            )::INT;
        $$;
        """,
        "REVOKE ALL ON FUNCTION public.cleanup_expired_auth_and_queue_data(INT) FROM PUBLIC, docucentral_app;",
        "GRANT EXECUTE ON FUNCTION public.cleanup_expired_auth_and_queue_data(INT) TO docucentral_worker;",
        """
        CREATE FUNCTION public.resolve_organization_invite(p_token_hash TEXT)
        RETURNS TABLE (
            invite_id UUID,
            organization_id UUID,
            organization_name TEXT,
            email TEXT,
            role TEXT,
            expires_at TIMESTAMPTZ,
            accepted_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ
        )
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT i.id, i.organization_id, o.name, i.email, i.role,
                   i.expires_at, i.accepted_at, i.revoked_at
            FROM public.organization_invites AS i
            JOIN public.organizations AS o ON o.id = i.organization_id
            WHERE i.token_hash = p_token_hash
            LIMIT 1;
        $$;
        """,
        "REVOKE ALL ON FUNCTION public.resolve_organization_invite(TEXT) FROM PUBLIC, docucentral_worker;",
        "GRANT EXECUTE ON FUNCTION public.resolve_organization_invite(TEXT) TO docucentral_app;",
        "RESET ROLE;",
        "REVOKE CREATE ON SCHEMA public FROM docucentral_queue_definer;",
    )


def downgrade() -> None:
    _exec(
        "GRANT CREATE ON SCHEMA public TO docucentral_queue_definer;",
        "SET LOCAL ROLE docucentral_queue_definer;",
        "DROP FUNCTION IF EXISTS public.resolve_organization_invite(TEXT);",
        "DROP FUNCTION IF EXISTS public.cleanup_expired_auth_and_queue_data(INT);",
        """
        CREATE OR REPLACE FUNCTION public.reap_expired_jobs()
        RETURNS INT
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH updated AS (
                UPDATE public.processing_jobs
                SET status = CASE
                        WHEN attempts >= max_attempts THEN 'dead'::public.job_status
                        ELSE 'pending'::public.job_status
                    END,
                    run_at = CASE
                        WHEN attempts >= max_attempts THEN pg_catalog.now()
                        ELSE pg_catalog.now() + pg_catalog.make_interval(
                            secs => pg_catalog.random() * LEAST(3600.0, 5.0 * pg_catalog.power(2, GREATEST(attempts - 1, 0)))
                        )
                    END,
                    locked_by = NULL,
                    lease_expires_at = NULL,
                    last_error = COALESCE(last_error, '') || E'\\n[reaper] lease expired at ' || pg_catalog.now()::text,
                    updated_at = pg_catalog.now()
                WHERE status = 'running'
                  AND lease_expires_at < pg_catalog.now()
                RETURNING 1
            )
            SELECT pg_catalog.count(*)::INT FROM updated;
        $$;
        """,
        "RESET ROLE;",
        "REVOKE CREATE ON SCHEMA public FROM docucentral_queue_definer;",
        "REVOKE SELECT, UPDATE, DELETE ON public.job_idempotency_keys FROM docucentral_queue_definer;",
        "REVOKE DELETE ON public.processing_jobs FROM docucentral_queue_definer;",
        "REVOKE SELECT, DELETE ON public.sessions FROM docucentral_queue_definer;",
        "REVOKE SELECT, DELETE ON public.password_reset_tokens FROM docucentral_queue_definer;",
        "REVOKE SELECT ON public.organizations FROM docucentral_queue_definer;",
    )
    op.drop_table("organization_invites")
    for tbl in (
        "users",
        "organizations",
        "organization_members",
        "processing_jobs",
        "upload_intents",
    ):
        _exec(f"DROP TRIGGER IF EXISTS trg_{tbl}_touch_updated_at ON public.{tbl};")
    _exec("DROP FUNCTION IF EXISTS public.touch_updated_at();")
