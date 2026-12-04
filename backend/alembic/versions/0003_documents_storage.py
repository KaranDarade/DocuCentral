"""Stage 2: documents, document_versions, and document_pages with FORCE RLS.

Revision ID: 0003_documents_storage
Revises: 0002_foundation_invites
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_documents_storage"
down_revision: str | None = "0002_foundation_invites"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _exec(*statements: str) -> None:
    for stmt in statements:
        op.execute(stmt)


def upgrade() -> None:
    doc_status = postgresql.ENUM(
        "uploaded",
        "parsing",
        "parsed",
        "classified",
        "extracted",
        "validated",
        "needs_review",
        "approved",
        "rejected",
        "failed",
        "archived",
        name="document_status",
    )

    op.create_table(
        "documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(128), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("status", doc_status, nullable=False, server_default="uploaded"),
        sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("document_type_slug", sa.String(100), nullable=True),
        sa.Column(
            "uploaded_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("tags", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column(
            "metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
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
    op.create_index("ix_documents_organization_id", "documents", ["organization_id"])
    op.create_index("ix_documents_content_sha256", "documents", ["content_sha256"])
    op.create_index(
        "idx_documents_org_status_created",
        "documents",
        ["organization_id", "status", "created_at"],
    )

    op.create_table(
        "document_versions",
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
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("mime_type", sa.String(128), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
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
        sa.UniqueConstraint("document_id", "version_number", name="uq_doc_versions_doc_ver"),
    )
    op.create_index(
        "ix_document_versions_organization_id", "document_versions", ["organization_id"]
    )
    op.create_index("ix_document_versions_document_id", "document_versions", ["document_id"])

    op.create_table(
        "document_pages",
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
        sa.Column("extracted_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("ocr_used", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("ocr_confidence", sa.Float(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("char_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("pg_catalog.now()"),
        ),
        sa.UniqueConstraint(
            "document_id", "version_number", "page_number", name="uq_doc_pages_ver_pg"
        ),
    )
    op.create_index("ix_document_pages_organization_id", "document_pages", ["organization_id"])
    op.create_index("ix_document_pages_document_id", "document_pages", ["document_id"])

    _exec(
        """
        CREATE TRIGGER trg_documents_touch_updated_at
            BEFORE UPDATE ON public.documents
            FOR EACH ROW
            EXECUTE FUNCTION public.touch_updated_at();
        """
    )

    for tbl in ("documents", "document_versions", "document_pages"):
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
    _exec("DROP TRIGGER IF EXISTS trg_documents_touch_updated_at ON public.documents;")
    op.drop_table("document_pages")
    op.drop_table("document_versions")
    op.drop_table("documents")
    _exec("DROP TYPE IF EXISTS public.document_status;")
