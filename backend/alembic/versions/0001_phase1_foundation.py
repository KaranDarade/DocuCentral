"""Phase 1 foundation schema, RLS policies, 4-role model, and queue functions.

Revision ID: 0001_phase1_foundation
Revises:
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_phase1_foundation"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _exec(*statements: str) -> None:
    """Execute each SQL statement separately (asyncpg rejects multi-statement prepared calls)."""
    for stmt in statements:
        op.execute(stmt)


def upgrade() -> None:
    # Enable pgvector if extension is installed on the PostgreSQL server
    _exec(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
                CREATE EXTENSION IF NOT EXISTS vector;
            END IF;
        END $$;
        """
    )

    # 1. Roles & Schema Lockdown (idempotent role provisioning)
    _exec(
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC;",
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_migrator') THEN
                CREATE ROLE docucentral_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_app') THEN
                CREATE ROLE docucentral_app LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_worker') THEN
                CREATE ROLE docucentral_worker LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docucentral_queue_definer') THEN
                CREATE ROLE docucentral_queue_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS;
            END IF;
        END $$;
        """,
        "REVOKE CREATE ON SCHEMA public FROM docucentral_app, docucentral_worker;",
        "GRANT CREATE ON SCHEMA public TO docucentral_queue_definer;",
        "GRANT USAGE ON SCHEMA public TO docucentral_migrator, docucentral_app, docucentral_worker, docucentral_queue_definer;",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;",
    )

    # 2. Enum types
    job_status = postgresql.ENUM("pending", "running", "completed", "dead", name="job_status")
    upload_intent_status = postgresql.ENUM(
        "staging",
        "promoted",
        "reconciling",
        "committed",
        "aborted",
        "reconcile_failed",
        name="upload_intent_status",
    )

    # 3. Core Tables
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("full_name", sa.String(200), nullable=False),
        sa.Column("password_hash", sa.String(512), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "organizations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("slug", sa.String(120), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_organizations_slug", "organizations", ["slug"], unique=True)

    op.create_table(
        "organization_members",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(32), nullable=False, server_default="viewer"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.UniqueConstraint("organization_id", "user_id", name="uq_org_members_org_user"),
    )
    op.create_index(
        "ix_organization_members_organization_id", "organization_members", ["organization_id"]
    )
    op.create_index("ix_organization_members_user_id", "organization_members", ["user_id"])

    op.create_table(
        "sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column(
            "active_organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("ip_address", sa.String(64), nullable=True),
        sa.Column("user_agent", sa.String(512), nullable=True),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])
    op.create_index("ix_sessions_token_hash", "sessions", ["token_hash"], unique=True)
    op.create_index("idx_sessions_expiry", "sessions", ["absolute_expires_at", "idle_expires_at"])

    op.create_table(
        "password_reset_tokens",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_password_reset_tokens_user_id", "password_reset_tokens", ["user_id"])
    op.create_index(
        "ix_password_reset_tokens_token_hash", "password_reset_tokens", ["token_hash"], unique=True
    )

    op.create_table(
        "audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.String(120), nullable=False),
        sa.Column("resource_type", sa.String(80), nullable=False),
        sa.Column("resource_id", sa.String(120), nullable=True),
        sa.Column("metadata", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_audit_events_organization_id", "audit_events", ["organization_id"])
    op.create_index(
        "idx_audit_events_org_created", "audit_events", ["organization_id", "created_at"]
    )

    op.create_table(
        "job_idempotency_keys",
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("idempotency_key", sa.String(255), primary_key=True),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_type", sa.String(80), nullable=False),
        sa.Column("status_snapshot", sa.String(32), nullable=False, server_default="pending"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now() + interval '365 days'"),
        ),
    )

    op.create_table(
        "processing_jobs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_ver", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("job_type", sa.String(80), nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("status", job_status, nullable=False, server_default="pending"),
        sa.Column("priority", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column(
            "run_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("locked_by", sa.String(100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_jobs_org_idempotency"),
    )
    op.create_index("ix_processing_jobs_organization_id", "processing_jobs", ["organization_id"])
    op.create_index("ix_processing_jobs_document_id", "processing_jobs", ["document_id"])
    _exec(
        """
        CREATE INDEX idx_jobs_claim
            ON public.processing_jobs (priority DESC, run_at ASC, id ASC)
            WHERE status = 'pending';
        """,
        """
        CREATE INDEX idx_jobs_reaper
            ON public.processing_jobs (lease_expires_at)
            WHERE status = 'running';
        """,
        """
        ALTER TABLE public.processing_jobs SET (
            autovacuum_vacuum_scale_factor = 0.05,
            autovacuum_vacuum_threshold = 500,
            autovacuum_analyze_scale_factor = 0.02
        );
        """,
    )

    op.create_table(
        "upload_intents",
        sa.Column("intent_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("status", upload_intent_status, nullable=False, server_default="staging"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reconcile_locked_by", sa.String(100), nullable=True),
        sa.Column("reconcile_lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reconcile_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reconcile_max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("reconcile_fencing_token", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_upload_intents_organization_id", "upload_intents", ["organization_id"])
    _exec(
        """
        CREATE INDEX idx_upload_intents_reconcile
            ON public.upload_intents (expires_at)
            WHERE status IN ('staging', 'promoted', 'reconciling');
        """
    )

    # 4. Enable & FORCE RLS on all Phase 1 tenant-scoped tables
    for tbl in ("audit_events", "job_idempotency_keys", "processing_jobs", "upload_intents"):
        _exec(
            f"ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY;",
            f"ALTER TABLE public.{tbl} FORCE ROW LEVEL SECURITY;",
            f"""
            CREATE POLICY tenant_isolation_{tbl} ON public.{tbl}
                USING (
                    organization_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')::uuid
                )
                WITH CHECK (
                    organization_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')::uuid
                );
            """,
        )

    # 5. Runtime Grants for App & Worker (subject to FORCE RLS)
    _exec(
        """
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            public.users, public.organizations, public.organization_members,
            public.sessions, public.password_reset_tokens,
            public.audit_events, public.job_idempotency_keys,
            public.processing_jobs, public.upload_intents
        TO docucentral_app;
        """,
        """
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            public.audit_events, public.job_idempotency_keys,
            public.processing_jobs, public.upload_intents
        TO docucentral_worker;
        """,
        "GRANT USAGE, SELECT ON SEQUENCE public.processing_jobs_id_seq TO docucentral_app, docucentral_worker;",
    )

    # 6. Minimum Column-Level Grants for docucentral_queue_definer
    _exec(
        """
        GRANT SELECT (
            id, organization_id, document_id, document_ver, job_type, idempotency_key,
            payload, status, priority, run_at, attempts, max_attempts,
            lease_expires_at, fencing_token, last_error
        ) ON public.processing_jobs TO docucentral_queue_definer;
        """,
        """
        GRANT UPDATE (
            status, run_at, locked_by, lease_expires_at, attempts, fencing_token, last_error, updated_at
        ) ON public.processing_jobs TO docucentral_queue_definer;
        """,
        """
        GRANT SELECT (
            intent_id, organization_id, document_id, storage_key, status, expires_at,
            reconcile_lease_expires_at, reconcile_attempts, reconcile_max_attempts,
            reconcile_fencing_token, last_error
        ) ON public.upload_intents TO docucentral_queue_definer;
        """,
        """
        GRANT UPDATE (
            status, reconcile_locked_by, reconcile_lease_expires_at,
            reconcile_attempts, reconcile_fencing_token, last_error, updated_at
        ) ON public.upload_intents TO docucentral_queue_definer;
        """,
    )

    # 7. Four Verified SECURITY DEFINER Control-Plane Functions
    _exec(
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
                lease_expires_at = pg_catalog.now() + pg_catalog.make_interval(secs => p_lease_secs),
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
        """
        CREATE FUNCTION public.reap_expired_jobs()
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
        """
        CREATE FUNCTION public.claim_expired_upload_intents(
            p_worker_id TEXT,
            p_batch_size INT DEFAULT 10,
            p_lease_secs INT DEFAULT 120
        )
        RETURNS TABLE (
            intent_id UUID,
            organization_id UUID,
            document_id UUID,
            storage_key TEXT,
            reconcile_fencing_token BIGINT,
            reconcile_attempts INT,
            reconcile_max_attempts INT
        )
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH next_intents AS MATERIALIZED (
                SELECT ui.intent_id
                FROM public.upload_intents AS ui
                WHERE (
                    ui.status IN ('staging', 'promoted')
                    AND ui.expires_at + pg_catalog.make_interval(mins => 2) < pg_catalog.now()
                ) OR (
                    ui.status = 'reconciling'
                    AND ui.reconcile_lease_expires_at < pg_catalog.now()
                    AND ui.reconcile_attempts < ui.reconcile_max_attempts
                )
                ORDER BY ui.expires_at ASC, ui.intent_id ASC
                LIMIT p_batch_size
                FOR UPDATE OF ui SKIP LOCKED
            )
            UPDATE public.upload_intents AS ui
            SET status = 'reconciling',
                reconcile_locked_by = p_worker_id,
                reconcile_lease_expires_at = pg_catalog.now() + pg_catalog.make_interval(secs => p_lease_secs),
                reconcile_attempts = ui.reconcile_attempts + 1,
                reconcile_fencing_token = ui.reconcile_fencing_token + 1,
                updated_at = pg_catalog.now()
            FROM next_intents
            WHERE ui.intent_id = next_intents.intent_id
            RETURNING ui.intent_id, ui.organization_id, ui.document_id, ui.storage_key,
                      ui.reconcile_fencing_token, ui.reconcile_attempts, ui.reconcile_max_attempts;
        $$;
        """,
        """
        CREATE FUNCTION public.reap_stuck_upload_intents()
        RETURNS INT
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH updated AS (
                UPDATE public.upload_intents
                SET status = 'reconcile_failed',
                    reconcile_locked_by = NULL,
                    reconcile_lease_expires_at = NULL,
                    last_error = COALESCE(last_error, '') || E'\\n[reaper] max reconcile attempts exceeded',
                    updated_at = pg_catalog.now()
                WHERE status = 'reconciling'
                  AND reconcile_lease_expires_at < pg_catalog.now()
                  AND reconcile_attempts >= reconcile_max_attempts
                RETURNING 1
            )
            SELECT pg_catalog.count(*)::INT FROM updated;
        $$;
        """,
        "ALTER FUNCTION public.claim_next_jobs(TEXT, INT, INT) OWNER TO docucentral_queue_definer;",
        "ALTER FUNCTION public.reap_expired_jobs() OWNER TO docucentral_queue_definer;",
        "ALTER FUNCTION public.claim_expired_upload_intents(TEXT, INT, INT) OWNER TO docucentral_queue_definer;",
        "ALTER FUNCTION public.reap_stuck_upload_intents() OWNER TO docucentral_queue_definer;",
        "REVOKE CREATE ON SCHEMA public FROM docucentral_queue_definer;",
        "SET LOCAL ROLE docucentral_queue_definer;",
        "REVOKE ALL ON FUNCTION public.claim_next_jobs(TEXT, INT, INT) FROM PUBLIC, docucentral_app;",
        "REVOKE ALL ON FUNCTION public.reap_expired_jobs() FROM PUBLIC, docucentral_app;",
        "REVOKE ALL ON FUNCTION public.claim_expired_upload_intents(TEXT, INT, INT) FROM PUBLIC, docucentral_app;",
        "REVOKE ALL ON FUNCTION public.reap_stuck_upload_intents() FROM PUBLIC, docucentral_app;",
        "GRANT EXECUTE ON FUNCTION public.claim_next_jobs(TEXT, INT, INT) TO docucentral_worker;",
        "GRANT EXECUTE ON FUNCTION public.reap_expired_jobs() TO docucentral_worker;",
        "GRANT EXECUTE ON FUNCTION public.claim_expired_upload_intents(TEXT, INT, INT) TO docucentral_worker;",
        "GRANT EXECUTE ON FUNCTION public.reap_stuck_upload_intents() TO docucentral_worker;",
        "RESET ROLE;",
    )


def downgrade() -> None:
    _exec(
        "SET LOCAL ROLE docucentral_queue_definer;",
        "DROP FUNCTION IF EXISTS public.reap_stuck_upload_intents();",
        "DROP FUNCTION IF EXISTS public.claim_expired_upload_intents(TEXT, INT, INT);",
        "DROP FUNCTION IF EXISTS public.reap_expired_jobs();",
        "DROP FUNCTION IF EXISTS public.claim_next_jobs(TEXT, INT, INT);",
        "RESET ROLE;",
    )
    op.drop_table("upload_intents")
    op.drop_table("processing_jobs")
    op.drop_table("job_idempotency_keys")
    op.drop_table("audit_events")
    op.drop_table("password_reset_tokens")
    op.drop_table("sessions")
    op.drop_table("organization_members")
    op.drop_table("organizations")
    op.drop_table("users")
    _exec(
        "DROP TYPE IF EXISTS public.upload_intent_status;",
        "DROP TYPE IF EXISTS public.job_status;",
    )
