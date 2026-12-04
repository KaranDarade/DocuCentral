"""Stage 4 & 5: document_types, ai_runs, extracted_fields, validation_results, reviews.

Revision ID: 0004_ai_extraction_reviews
Revises: 0003_documents_storage
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_ai_extraction_reviews"
down_revision: str | None = "0003_documents_storage"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _exec(*statements: str) -> None:
    for stmt in statements:
        op.execute(stmt)


def upgrade() -> None:
    op.create_table(
        "document_types",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "field_schema", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column(
            "validation_rules", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")
        ),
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
        sa.UniqueConstraint("organization_id", "slug", name="uq_doc_types_org_slug"),
    )
    op.create_index("ix_document_types_organization_id", "document_types", ["organization_id"])

    op.create_table(
        "ai_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("version_number", sa.Integer(), nullable=True),
        sa.Column("task_type", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model_name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="completed"),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "raw_response_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_ai_runs_organization_id", "ai_runs", ["organization_id"])
    op.create_index("ix_ai_runs_document_id", "ai_runs", ["document_id"])

    op.create_table(
        "extracted_fields",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("field_key", sa.String(120), nullable=False),
        sa.Column("field_label", sa.String(200), nullable=False),
        sa.Column("field_type", sa.String(40), nullable=False, server_default="string"),
        sa.Column("raw_value", sa.Text(), nullable=True),
        sa.Column("normalized_value", postgresql.JSONB(), nullable=True),
        sa.Column("raw_confidence", sa.Float(), nullable=False, server_default="0"),
        sa.Column("calibrated_confidence", sa.Float(), nullable=True),
        sa.Column("source_page", sa.Integer(), nullable=True),
        sa.Column("source_quote", sa.Text(), nullable=True),
        sa.Column("is_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "verified_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint(
            "document_id",
            "version_number",
            "field_key",
            name="uq_extracted_field_doc_ver_key",
        ),
    )
    op.create_index("ix_extracted_fields_organization_id", "extracted_fields", ["organization_id"])
    op.create_index("ix_extracted_fields_document_id", "extracted_fields", ["document_id"])

    op.create_table(
        "validation_results",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("rule_key", sa.String(120), nullable=False),
        sa.Column("rule_label", sa.String(200), nullable=False),
        sa.Column("severity", sa.String(32), nullable=False, server_default="error"),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column(
            "field_keys", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index(
        "ix_validation_results_organization_id", "validation_results", ["organization_id"]
    )
    op.create_index("ix_validation_results_document_id", "validation_results", ["document_id"])

    op.create_table(
        "review_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("priority", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column(
            "assigned_to_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "completed_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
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
    op.create_index("ix_review_tasks_organization_id", "review_tasks", ["organization_id"])
    op.create_index("ix_review_tasks_document_id", "review_tasks", ["document_id"])

    op.create_table(
        "review_decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "review_task_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("review_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "field_diffs", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_review_decisions_organization_id", "review_decisions", ["organization_id"])
    op.create_index("ix_review_decisions_review_task_id", "review_decisions", ["review_task_id"])
    op.create_index("ix_review_decisions_document_id", "review_decisions", ["document_id"])

    for tbl in ("document_types", "extracted_fields", "review_tasks"):
        _exec(
            f"""
            CREATE TRIGGER trg_{tbl}_touch_updated_at
                BEFORE UPDATE ON public.{tbl}
                FOR EACH ROW
                EXECUTE FUNCTION public.touch_updated_at();
            """
        )

    for tbl in (
        "document_types",
        "ai_runs",
        "extracted_fields",
        "validation_results",
        "review_tasks",
        "review_decisions",
    ):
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
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{tbl} TO docucentral_app, docucentral_worker;",
        )


def downgrade() -> None:
    for tbl in ("review_tasks", "extracted_fields", "document_types"):
        _exec(f"DROP TRIGGER IF EXISTS trg_{tbl}_touch_updated_at ON public.{tbl};")
    op.drop_table("review_decisions")
    op.drop_table("review_tasks")
    op.drop_table("validation_results")
    op.drop_table("extracted_fields")
    op.drop_table("ai_runs")
    op.drop_table("document_types")
