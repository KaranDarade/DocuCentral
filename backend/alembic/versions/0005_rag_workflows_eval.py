"""Stage 6, 7 & 8: document_chunks (pgvector+FTS), chat, workflows, notifications, eval.

Revision ID: 0005_rag_workflows_eval
Revises: 0004_ai_extraction_reviews
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_rag_workflows_eval"
down_revision: str | None = "0004_ai_extraction_reviews"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _exec(*statements: str) -> None:
    for stmt in statements:
        op.execute(stmt)


def upgrade() -> None:
    # 1. RAG chunks & conversations
    op.create_table(
        "document_chunks",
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
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_document_chunks_organization_id", "document_chunks", ["organization_id"])
    op.create_index("ix_document_chunks_document_id", "document_chunks", ["document_id"])

    _exec(
        """
        ALTER TABLE public.document_chunks
        ADD COLUMN search_vector TSVECTOR
        GENERATED ALWAYS AS (to_tsvector('english', content)) STORED;
        """,
        "CREATE INDEX idx_chunks_search_vector ON public.document_chunks USING GIN (search_vector);",
        "ALTER TABLE public.document_chunks ADD COLUMN embedding_arr DOUBLE PRECISION[];",
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                ALTER TABLE public.document_chunks ADD COLUMN embedding vector(768);
                CREATE INDEX idx_chunks_embedding_hnsw
                    ON public.document_chunks USING hnsw (embedding vector_cosine_ops);
            END IF;
        END $$;
        """,
    )

    op.create_table(
        "conversations",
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
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.String(200), nullable=False, server_default="New Conversation"),
        sa.Column(
            "document_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")
        ),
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
    op.create_index("ix_conversations_organization_id", "conversations", ["organization_id"])

    op.create_table(
        "conversation_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(24), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("citations", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index(
        "ix_conversation_messages_organization_id", "conversation_messages", ["organization_id"]
    )
    op.create_index(
        "ix_conversation_messages_conversation_id", "conversation_messages", ["conversation_id"]
    )

    # 2. Notifications
    op.create_table(
        "notifications",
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
            nullable=True,
        ),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("link_path", sa.String(255), nullable=True),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_notifications_organization_id", "notifications", ["organization_id"])
    op.create_index("ix_notifications_user_id", "notifications", ["user_id"])

    op.create_table(
        "notification_preferences",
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
        sa.Column("in_app_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("email_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "notify_on_review", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "notify_on_workflow", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.UniqueConstraint("organization_id", "user_id", name="uq_notif_pref_org_user"),
    )
    op.create_index(
        "ix_notification_preferences_organization_id",
        "notification_preferences",
        ["organization_id"],
    )

    # 3. Workflows & Webhook Deliveries
    op.create_table(
        "workflow_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("trigger_event", sa.String(80), nullable=False),
        sa.Column(
            "condition_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "actions_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
    op.create_index("ix_workflow_rules_organization_id", "workflow_rules", ["organization_id"])

    op.create_table(
        "workflow_executions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workflow_rule_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workflow_rules.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("trigger_event", sa.String(80), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="completed"),
        sa.Column(
            "actions_taken", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index(
        "ix_workflow_executions_organization_id", "workflow_executions", ["organization_id"]
    )
    op.create_index(
        "ix_workflow_executions_workflow_rule_id", "workflow_executions", ["workflow_rule_id"]
    )

    op.create_table(
        "webhook_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workflow_rule_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workflow_rules.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("target_url", sa.String(500), nullable=False),
        sa.Column("event_type", sa.String(80), nullable=False),
        sa.Column(
            "payload_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("success", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index(
        "ix_webhook_deliveries_organization_id", "webhook_deliveries", ["organization_id"]
    )

    # 4. Eval & Calibration
    op.create_table(
        "eval_datasets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("document_type_slug", sa.String(100), nullable=True),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_eval_datasets_organization_id", "eval_datasets", ["organization_id"])

    op.create_table(
        "eval_examples",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "dataset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("eval_datasets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("split", sa.String(24), nullable=False, server_default="calibration"),
        sa.Column("input_text", sa.Text(), nullable=False),
        sa.Column("expected_type_slug", sa.String(100), nullable=False),
        sa.Column(
            "expected_fields", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_eval_examples_organization_id", "eval_examples", ["organization_id"])
    op.create_index("ix_eval_examples_dataset_id", "eval_examples", ["dataset_id"])

    op.create_table(
        "eval_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "dataset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("eval_datasets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model_name", sa.String(128), nullable=False),
        sa.Column("calibration_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("holdout_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("classification_accuracy", sa.Float(), nullable=False, server_default="0"),
        sa.Column("field_exact_f1", sa.Float(), nullable=False, server_default="0"),
        sa.Column("raw_ece", sa.Float(), nullable=False, server_default="0"),
        sa.Column("calibrated_ece", sa.Float(), nullable=False, server_default="0"),
        sa.Column("raw_brier", sa.Float(), nullable=False, server_default="0"),
        sa.Column("calibrated_brier", sa.Float(), nullable=False, server_default="0"),
        sa.Column(
            "calibration_params",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "details_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
    )
    op.create_index("ix_eval_runs_organization_id", "eval_runs", ["organization_id"])
    op.create_index("ix_eval_runs_dataset_id", "eval_runs", ["dataset_id"])

    for tbl in ("conversations", "notification_preferences", "workflow_rules"):
        _exec(
            f"""
            CREATE TRIGGER trg_{tbl}_touch_updated_at
                BEFORE UPDATE ON public.{tbl}
                FOR EACH ROW
                EXECUTE FUNCTION public.touch_updated_at();
            """
        )

    for tbl in (
        "document_chunks",
        "conversations",
        "conversation_messages",
        "notifications",
        "notification_preferences",
        "workflow_rules",
        "workflow_executions",
        "webhook_deliveries",
        "eval_datasets",
        "eval_examples",
        "eval_runs",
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
    for tbl in ("workflow_rules", "notification_preferences", "conversations"):
        _exec(f"DROP TRIGGER IF EXISTS trg_{tbl}_touch_updated_at ON public.{tbl};")
    op.drop_table("eval_runs")
    op.drop_table("eval_examples")
    op.drop_table("eval_datasets")
    op.drop_table("webhook_deliveries")
    op.drop_table("workflow_executions")
    op.drop_table("workflow_rules")
    op.drop_table("notification_preferences")
    op.drop_table("notifications")
    op.drop_table("conversation_messages")
    op.drop_table("conversations")
    op.drop_table("document_chunks")
