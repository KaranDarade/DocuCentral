"""Database repository for documents, document_versions, document_pages, and upload_intents."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import asc, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.documents.models import Document, DocumentPage, DocumentStatus, DocumentVersion
from app.processing.models import UploadIntent, UploadIntentStatus


class DocumentRepository:
    """Tenant-scoped repository for document entities (queries rely on PostgreSQL FORCE RLS)."""

    @staticmethod
    async def create_upload_intent(
        session: AsyncSession,
        *,
        intent_id: UUID,
        organization_id: UUID,
        document_id: UUID,
        storage_key: str,
        expires_at: datetime,
    ) -> UploadIntent:
        intent = UploadIntent(
            intent_id=intent_id,
            organization_id=organization_id,
            document_id=document_id,
            storage_key=storage_key,
            status=UploadIntentStatus.STAGING,
            expires_at=expires_at,
        )
        session.add(intent)
        await session.flush()
        return intent

    @staticmethod
    async def lock_upload_intent(
        session: AsyncSession, *, organization_id: UUID, intent_id: UUID
    ) -> UploadIntent | None:
        stmt = (
            select(UploadIntent)
            .where(
                UploadIntent.intent_id == intent_id,
                UploadIntent.organization_id == organization_id,
            )
            .with_for_update()
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def list_documents(
        session: AsyncSession,
        *,
        organization_id: UUID,
        q: str | None = None,
        status: DocumentStatus | None = None,
        document_type_slug: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Document], int]:
        filters = [
            Document.organization_id == organization_id,
            Document.deleted_at.is_(None),
        ]
        if q:
            like_pat = f"%{q.strip()}%"
            filters.append(
                Document.title.ilike(like_pat) | Document.original_filename.ilike(like_pat)
            )
        if status is not None:
            filters.append(Document.status == status)
        if document_type_slug:
            filters.append(Document.document_type_slug == document_type_slug)

        count_stmt = select(func.count()).select_from(Document).where(*filters)
        total = int((await session.execute(count_stmt)).scalar_one())

        rows_stmt = (
            select(Document)
            .where(*filters)
            .order_by(desc(Document.created_at))
            .limit(limit)
            .offset(offset)
        )
        items = list((await session.execute(rows_stmt)).scalars().all())
        return items, total

    @staticmethod
    async def get_document(
        session: AsyncSession,
        *,
        organization_id: UUID,
        document_id: UUID,
        for_update: bool = False,
        include_archived: bool = False,
    ) -> Document | None:
        filters = [
            Document.id == document_id,
            Document.organization_id == organization_id,
        ]
        if not include_archived:
            filters.extend(
                [
                    Document.deleted_at.is_(None),
                    Document.status != DocumentStatus.ARCHIVED,
                ]
            )
        stmt = select(Document).where(*filters)
        if for_update:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def list_versions(
        session: AsyncSession, *, organization_id: UUID, document_id: UUID
    ) -> list[DocumentVersion]:
        stmt = (
            select(DocumentVersion)
            .where(
                DocumentVersion.document_id == document_id,
                DocumentVersion.organization_id == organization_id,
            )
            .order_by(desc(DocumentVersion.version_number))
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_version(
        session: AsyncSession,
        *,
        organization_id: UUID,
        document_id: UUID,
        version_number: int,
    ) -> DocumentVersion | None:
        stmt = select(DocumentVersion).where(
            DocumentVersion.document_id == document_id,
            DocumentVersion.organization_id == organization_id,
            DocumentVersion.version_number == version_number,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def list_pages(
        session: AsyncSession,
        *,
        organization_id: UUID,
        document_id: UUID,
        version_number: int,
    ) -> list[DocumentPage]:
        stmt = (
            select(DocumentPage)
            .where(
                DocumentPage.document_id == document_id,
                DocumentPage.organization_id == organization_id,
                DocumentPage.version_number == version_number,
            )
            .order_by(asc(DocumentPage.page_number))
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def soft_delete_document(session: AsyncSession, doc: Document) -> None:
        doc.deleted_at = datetime.now(UTC)
        doc.status = DocumentStatus.ARCHIVED
        await session.flush()
