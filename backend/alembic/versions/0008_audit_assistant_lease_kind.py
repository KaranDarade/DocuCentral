"""Extend organization_execution_leases kind check constraint for audit_assistant.

Revision ID: 0008_audit_assistant_lease_kind
Revises: 0007_audit_org_lifecycle
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008_audit_assistant_lease_kind"
down_revision: str | None = "0007_audit_org_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_org_execution_leases_kind",
        "organization_execution_leases",
        schema="public",
        type_="check",
    )
    op.create_check_constraint(
        "ck_org_execution_leases_kind",
        "organization_execution_leases",
        "kind IN ('worker_external', 'rag_stream', 'audit_assistant')",
        schema="public",
    )


def downgrade() -> None:
    # Serialize against concurrent lease insertions and temporarily disable FORCE RLS
    # within this migration transaction so the table-owner check sees all tenants.
    op.execute("LOCK TABLE public.organization_execution_leases IN ACCESS EXCLUSIVE MODE;")
    op.execute("ALTER TABLE public.organization_execution_leases NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.organization_execution_leases DISABLE ROW LEVEL SECURITY;")

    bind = op.get_bind()
    active_count = int(
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM public.organization_execution_leases "
                "WHERE kind = 'audit_assistant' AND lease_expires_at > pg_catalog.clock_timestamp()"
            )
        ).scalar_one()
    )
    if active_count > 0:
        raise RuntimeError(
            f"Cannot downgrade migration 0008 while {active_count} unexpired "
            "audit_assistant execution lease(s) remain active. Wait for active requests "
            "to drain or expire before downgrading."
        )

    op.execute(
        "DELETE FROM public.organization_execution_leases "
        "WHERE kind = 'audit_assistant' AND lease_expires_at <= pg_catalog.clock_timestamp();"
    )

    op.execute("ALTER TABLE public.organization_execution_leases ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.organization_execution_leases FORCE ROW LEVEL SECURITY;")

    op.drop_constraint(
        "ck_org_execution_leases_kind",
        "organization_execution_leases",
        schema="public",
        type_="check",
    )
    op.create_check_constraint(
        "ck_org_execution_leases_kind",
        "organization_execution_leases",
        "kind IN ('worker_external', 'rag_stream')",
        schema="public",
    )
