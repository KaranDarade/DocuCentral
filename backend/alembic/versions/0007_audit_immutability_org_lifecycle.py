"""Audit immutability, historical actor snapshots, org lifecycle, and execution barrier.

Revision ID: 0007_audit_org_lifecycle
Revises: 0006_workflow_exec_dedupe
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007_audit_org_lifecycle"
down_revision: str | None = "0006_workflow_exec_dedupe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _exec(*statements: str) -> None:
    """Execute each SQL statement separately (asyncpg rejects multi-statement prepared calls)."""
    for stmt in statements:
        op.execute(stmt)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # A. Audit immutability, historical actor snapshots, and RESTRICT FKs
    # ------------------------------------------------------------------
    op.add_column(
        "audit_events",
        sa.Column("actor_name_snapshot", sa.String(200), nullable=True),
    )
    op.add_column(
        "audit_events",
        sa.Column("actor_email_snapshot", sa.String(320), nullable=True),
    )
    op.create_index(
        "idx_audit_events_org_actor_created",
        "audit_events",
        ["organization_id", "actor_user_id", "created_at"],
    )
    op.create_index(
        "idx_audit_events_org_action_created",
        "audit_events",
        ["organization_id", "action", "created_at"],
    )
    op.create_index(
        "idx_audit_events_org_res_created",
        "audit_events",
        ["organization_id", "resource_type", "created_at"],
    )

    # Drop only existing FKs on audit_events.organization_id and audit_events.actor_user_id
    _exec(
        """
        DO $$
        DECLARE
            r RECORD;
        BEGIN
            FOR r IN
                SELECT DISTINCT c.conname
                FROM pg_catalog.pg_constraint AS c
                JOIN pg_catalog.pg_attribute AS a
                  ON a.attrelid = c.conrelid
                 AND a.attnum = ANY(c.conkey)
                WHERE c.conrelid = 'public.audit_events'::regclass
                  AND c.contype = 'f'
                  AND a.attname IN ('organization_id', 'actor_user_id')
            LOOP
                EXECUTE pg_catalog.format(
                    'ALTER TABLE public.audit_events DROP CONSTRAINT %I', r.conname
                );
            END LOOP;
        END $$;
        """,
        """
        ALTER TABLE public.audit_events
            ADD CONSTRAINT fk_audit_events_organization_id_restrict
                FOREIGN KEY (organization_id) REFERENCES public.organizations(id)
                ON DELETE RESTRICT,
            ADD CONSTRAINT fk_audit_events_actor_user_id_restrict
                FOREIGN KEY (actor_user_id) REFERENCES public.users(id)
                ON DELETE RESTRICT;
        """,
        # Enforce least-privilege append-only runtime permissions on audit_events
        "REVOKE UPDATE, DELETE, TRUNCATE ON public.audit_events "
        "FROM PUBLIC, docucentral_app, docucentral_worker;",
        "REVOKE ALL ON public.audit_events FROM PUBLIC, docucentral_queue_definer;",
        "GRANT SELECT, INSERT ON public.audit_events TO docucentral_app, docucentral_worker;",
        # Trigger blocking row-level UPDATE/DELETE without blocking superuser TRUNCATE
        """
        CREATE FUNCTION public.prevent_audit_event_mutation()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events are append-only and cannot be modified or deleted'
                USING ERRCODE = '42501';
        END;
        $$;
        """,
        """
        CREATE TRIGGER trg_audit_events_immutable
            BEFORE UPDATE OR DELETE ON public.audit_events
            FOR EACH ROW
            EXECUTE FUNCTION public.prevent_audit_event_mutation();
        """,
    )

    # ------------------------------------------------------------------
    # B. Organization lifecycle schema (reversible deactivation & recovery)
    # ------------------------------------------------------------------
    op.add_column(
        "organizations",
        sa.Column(
            "lifecycle_status",
            sa.String(24),
            nullable=False,
            server_default="active",
        ),
    )
    op.add_column(
        "organizations",
        sa.Column(
            "lifecycle_generation",
            sa.BigInteger(),
            nullable=False,
            server_default="1",
        ),
    )
    op.add_column(
        "organizations",
        sa.Column("deactivation_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "organizations",
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "organizations",
        sa.Column(
            "deactivated_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT", name="fk_organizations_deactivated_by"),
            nullable=True,
        ),
    )
    op.add_column(
        "organizations",
        sa.Column("deactivation_reason", sa.String(500), nullable=True),
    )
    op.create_check_constraint(
        "ck_organizations_lifecycle_status",
        "organizations",
        "lifecycle_status IN ('active', 'deactivating', 'deactivated')",
    )

    # Read-only minimum column grants (ZERO UPDATE granted to worker or queue_definer)
    _exec(
        "GRANT SELECT (id, lifecycle_status, lifecycle_generation, deactivated_at) "
        "ON public.organizations TO docucentral_worker;",
        "GRANT SELECT (lifecycle_status, lifecycle_generation, deactivated_at) "
        "ON public.organizations TO docucentral_queue_definer;",
    )

    # ------------------------------------------------------------------
    # C. Execution-barrier foundation & SECURITY DEFINER queue updates
    # ------------------------------------------------------------------
    op.create_table(
        "organization_execution_leases",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("org_lifecycle_generation", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("holder_id", sa.String(120), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.CheckConstraint(
            "kind IN ('worker_external', 'rag_stream')",
            name="ck_org_execution_leases_kind",
        ),
    )
    op.create_index(
        "ix_organization_execution_leases_organization_id",
        "organization_execution_leases",
        ["organization_id"],
    )
    op.create_index(
        "idx_org_exec_leases_active",
        "organization_execution_leases",
        ["organization_id", "lease_expires_at"],
    )
    _exec(
        "ALTER TABLE public.organization_execution_leases ENABLE ROW LEVEL SECURITY;",
        "ALTER TABLE public.organization_execution_leases FORCE ROW LEVEL SECURITY;",
        """
        CREATE POLICY tenant_isolation_organization_execution_leases
            ON public.organization_execution_leases
            USING (
                organization_id = NULLIF(
                    pg_catalog.current_setting('app.current_org_id', true),
                    ''
                )::uuid
            )
            WITH CHECK (
                organization_id = NULLIF(
                    pg_catalog.current_setting('app.current_org_id', true),
                    ''
                )::uuid
            );
        """,
        "GRANT SELECT, INSERT, UPDATE, DELETE ON public.organization_execution_leases "
        "TO docucentral_app, docucentral_worker;",
    )

    op.add_column(
        "processing_jobs",
        sa.Column(
            "org_lifecycle_generation",
            sa.BigInteger(),
            nullable=False,
            server_default="1",
        ),
    )
    _exec(
        "GRANT SELECT (org_lifecycle_generation), UPDATE (org_lifecycle_generation) "
        "ON public.processing_jobs TO docucentral_queue_definer;",
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("delivery_outcome", sa.String(32), nullable=True),
    )

    # Recreate claim_next_jobs (returning org_lifecycle_generation and taking non-blocking
    # shared advisory locks before processing_jobs) and update resolve_organization_invite.
    _exec(
        "GRANT CREATE ON SCHEMA public TO docucentral_queue_definer;",
        "SET LOCAL ROLE docucentral_queue_definer;",
        "DROP FUNCTION IF EXISTS public.claim_next_jobs(TEXT, INT, INT);",
        """
        CREATE FUNCTION public.claim_next_jobs(
            p_worker_id TEXT,
            p_batch_size INT DEFAULT 1,
            p_lease_secs INT DEFAULT 120
        )
        RETURNS TABLE (
            id BIGINT,
            organization_id UUID,
            document_id UUID,
            document_ver INT,
            job_type TEXT,
            idempotency_key TEXT,
            payload JSONB,
            attempts INT,
            max_attempts INT,
            fencing_token BIGINT,
            org_lifecycle_generation BIGINT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_org_id UUID;
            v_active_orgs UUID[] := ARRAY[]::UUID[];
        BEGIN
            FOR v_org_id IN
                SELECT DISTINCT pj.organization_id
                FROM public.processing_jobs AS pj
                WHERE pj.status = 'pending'
                  AND pj.run_at <= pg_catalog.now()
                ORDER BY pj.organization_id ASC
            LOOP
                IF pg_catalog.pg_try_advisory_xact_lock_shared(
                    pg_catalog.hashtextextended('org_lifecycle:' || v_org_id::text, 0)
                ) THEN
                    IF EXISTS (
                        SELECT 1
                        FROM public.organizations AS o
                        WHERE o.id = v_org_id
                          AND o.lifecycle_status = 'active'
                          AND o.deactivated_at IS NULL
                    ) THEN
                        v_active_orgs := pg_catalog.array_append(v_active_orgs, v_org_id);
                    END IF;
                END IF;
            END LOOP;

            IF pg_catalog.cardinality(v_active_orgs) IS NULL
               OR pg_catalog.cardinality(v_active_orgs) = 0 THEN
                RETURN;
            END IF;

            RETURN QUERY
            WITH next_jobs AS MATERIALIZED (
                SELECT pj.id, o.lifecycle_generation
                FROM public.processing_jobs AS pj
                JOIN public.organizations AS o ON o.id = pj.organization_id
                WHERE pj.organization_id = ANY(v_active_orgs)
                  AND pj.status = 'pending'
                  AND pj.run_at <= pg_catalog.now()
                  AND o.lifecycle_status = 'active'
                  AND o.deactivated_at IS NULL
                ORDER BY pj.priority DESC, pj.run_at ASC, pj.id ASC
                LIMIT p_batch_size
                FOR UPDATE OF pj SKIP LOCKED
            )
            UPDATE public.processing_jobs AS j
            SET status                   = 'running',
                locked_by                = p_worker_id,
                lease_expires_at         = pg_catalog.now()
                                           + pg_catalog.make_interval(secs => p_lease_secs),
                attempts                 = j.attempts + 1,
                fencing_token            = j.fencing_token + 1,
                org_lifecycle_generation = next_jobs.lifecycle_generation,
                updated_at               = pg_catalog.now()
            FROM next_jobs
            WHERE j.id = next_jobs.id
              AND j.status = 'pending'
            RETURNING j.id, j.organization_id, j.document_id, j.document_ver,
                      j.job_type::TEXT, j.idempotency_key::TEXT, j.payload,
                      j.attempts, j.max_attempts, j.fencing_token,
                      j.org_lifecycle_generation;
        END;
        $$;
        """,
        "REVOKE ALL ON FUNCTION public.claim_next_jobs(TEXT, INT, INT) "
        "FROM PUBLIC, docucentral_app;",
        "GRANT EXECUTE ON FUNCTION public.claim_next_jobs(TEXT, INT, INT) TO docucentral_worker;",
        """
        CREATE OR REPLACE FUNCTION public.resolve_organization_invite(p_token_hash TEXT)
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
              AND o.lifecycle_status = 'active'
              AND o.deactivated_at IS NULL
            LIMIT 1;
        $$;
        """,
        "REVOKE ALL ON FUNCTION public.resolve_organization_invite(TEXT) "
        "FROM PUBLIC, docucentral_worker;",
        "GRANT EXECUTE ON FUNCTION public.resolve_organization_invite(TEXT) TO docucentral_app;",
        "RESET ROLE;",
        "REVOKE CREATE ON SCHEMA public FROM docucentral_queue_definer;",
    )


def downgrade() -> None:
    # Restore original claim_next_jobs & resolve_organization_invite
    _exec(
        "GRANT CREATE ON SCHEMA public TO docucentral_queue_definer;",
        "SET LOCAL ROLE docucentral_queue_definer;",
        """
        CREATE OR REPLACE FUNCTION public.resolve_organization_invite(p_token_hash TEXT)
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
        "REVOKE ALL ON FUNCTION public.resolve_organization_invite(TEXT) "
        "FROM PUBLIC, docucentral_worker;",
        "GRANT EXECUTE ON FUNCTION public.resolve_organization_invite(TEXT) TO docucentral_app;",
        "DROP FUNCTION IF EXISTS public.claim_next_jobs(TEXT, INT, INT);",
        """
        CREATE FUNCTION public.claim_next_jobs(
            p_worker_id TEXT,
            p_batch_size INT DEFAULT 1,
            p_lease_secs INT DEFAULT 120
        )
        RETURNS TABLE (
            id BIGINT,
            organization_id UUID,
            document_id UUID,
            document_ver INT,
            job_type TEXT,
            idempotency_key TEXT,
            payload JSONB,
            attempts INT,
            max_attempts INT,
            fencing_token BIGINT
        )
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH next_jobs AS MATERIALIZED (
                SELECT pj.id
                FROM public.processing_jobs AS pj
                WHERE pj.status = 'pending'
                  AND pj.run_at <= pg_catalog.now()
                ORDER BY pj.priority DESC, pj.run_at ASC, pj.id ASC
                LIMIT p_batch_size
                FOR UPDATE OF pj SKIP LOCKED
            )
            UPDATE public.processing_jobs AS j
            SET status           = 'running',
                locked_by        = p_worker_id,
                lease_expires_at = pg_catalog.now()
                                   + pg_catalog.make_interval(secs => p_lease_secs),
                attempts         = j.attempts + 1,
                fencing_token    = j.fencing_token + 1,
                updated_at       = pg_catalog.now()
            FROM next_jobs
            WHERE j.id = next_jobs.id
              AND j.status = 'pending'
            RETURNING j.id, j.organization_id, j.document_id, j.document_ver,
                      j.job_type, j.idempotency_key, j.payload,
                      j.attempts, j.max_attempts, j.fencing_token;
        $$;
        """,
        "REVOKE ALL ON FUNCTION public.claim_next_jobs(TEXT, INT, INT) "
        "FROM PUBLIC, docucentral_app;",
        "GRANT EXECUTE ON FUNCTION public.claim_next_jobs(TEXT, INT, INT) TO docucentral_worker;",
        "RESET ROLE;",
        "REVOKE CREATE ON SCHEMA public FROM docucentral_queue_definer;",
    )

    op.drop_column("webhook_deliveries", "delivery_outcome")
    op.drop_column("processing_jobs", "org_lifecycle_generation")
    op.drop_table("organization_execution_leases")

    _exec(
        "REVOKE SELECT ON public.organizations FROM docucentral_worker;",
        "REVOKE SELECT ON public.organizations FROM docucentral_queue_definer;",
        "GRANT SELECT (id, name) ON public.organizations TO docucentral_queue_definer;",
    )

    op.drop_constraint("ck_organizations_lifecycle_status", "organizations", type_="check")
    op.drop_constraint("fk_organizations_deactivated_by", "organizations", type_="foreignkey")
    op.drop_column("organizations", "deactivation_reason")
    op.drop_column("organizations", "deactivated_by_user_id")
    op.drop_column("organizations", "deactivated_at")
    op.drop_column("organizations", "deactivation_requested_at")
    op.drop_column("organizations", "lifecycle_generation")
    op.drop_column("organizations", "lifecycle_status")

    _exec(
        "DROP TRIGGER IF EXISTS trg_audit_events_immutable ON public.audit_events;",
        "DROP FUNCTION IF EXISTS public.prevent_audit_event_mutation();",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON public.audit_events "
        "TO docucentral_app, docucentral_worker;",
        "ALTER TABLE public.audit_events "
        "DROP CONSTRAINT IF EXISTS fk_audit_events_organization_id_restrict, "
        "DROP CONSTRAINT IF EXISTS fk_audit_events_actor_user_id_restrict;",
        "ALTER TABLE public.audit_events "
        "ADD CONSTRAINT audit_events_organization_id_fkey "
        "FOREIGN KEY (organization_id) REFERENCES public.organizations(id) ON DELETE CASCADE, "
        "ADD CONSTRAINT audit_events_actor_user_id_fkey "
        "FOREIGN KEY (actor_user_id) REFERENCES public.users(id) ON DELETE SET NULL;",
    )
    op.drop_index("idx_audit_events_org_res_created", table_name="audit_events")
    op.drop_index("idx_audit_events_org_action_created", table_name="audit_events")
    op.drop_index("idx_audit_events_org_actor_created", table_name="audit_events")
    op.drop_column("audit_events", "actor_email_snapshot")
    op.drop_column("audit_events", "actor_name_snapshot")
