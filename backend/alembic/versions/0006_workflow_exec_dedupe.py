"""Add workflow execution dedupe_key for idempotent worker event dispatch.

Revision ID: 0006_workflow_exec_dedupe
Revises: 0005_rag_workflows_eval
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006_workflow_exec_dedupe"
down_revision: str | None = "0005_rag_workflows_eval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workflow_executions",
        sa.Column("dedupe_key", sa.String(180), nullable=True),
    )
    op.create_index(
        "uq_workflow_executions_org_dedupe",
        "workflow_executions",
        ["organization_id", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_workflow_executions_org_dedupe", table_name="workflow_executions")
    op.drop_column("workflow_executions", "dedupe_key")
