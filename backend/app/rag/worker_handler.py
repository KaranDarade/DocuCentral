"""Worker handler executing index_document jobs to populate chunk embeddings."""

import asyncio
import json
import uuid

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import AIProvider
from app.core.database import set_tenant_context
from app.documents.models import DocumentPage
from app.documents.repository import DocumentRepository
from app.organizations.lifecycle import (
    acquire_execution_lease,
    release_execution_lease,
    verify_org_active_for_commit,
)
from app.processing.worker import ClaimedJob, NonRetryableJobError
from app.rag.chunking import chunk_document_pages

logger = structlog.get_logger("docucentral.worker.rag")


def _vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


async def has_pgvector_extension(session: AsyncSession) -> bool:
    res = await session.execute(
        text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
    )
    return bool(res.scalar_one())


async def handle_index_document(
    job: ClaimedJob,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    ai_provider: AIProvider,
    execution_lease_ttl_seconds: int = 180,
) -> None:
    """Chunk parsed pages, embed batches, and insert searchable vectors under RLS."""
    lease_id = None
    async with session_factory() as db:
        lease_id, _ = await acquire_execution_lease(
            db,
            organization_id=job.organization_id,
            expected_generation=job.org_lifecycle_generation,
            kind="worker_external",
            holder_id=f"index:{job.id}",
            ttl_seconds=execution_lease_ttl_seconds,
        )
        doc = await DocumentRepository.get_document(
            db,
            organization_id=job.organization_id,
            document_id=job.document_id,
        )
        if doc is None:
            await db.rollback()
            await release_execution_lease(
                session_factory, organization_id=job.organization_id, lease_id=lease_id
            )
            raise NonRetryableJobError("Target document missing or archived for indexing.")

        pages = list(
            (
                await db.execute(
                    select(DocumentPage)
                    .where(
                        DocumentPage.document_id == doc.id,
                        DocumentPage.organization_id == job.organization_id,
                        DocumentPage.version_number == job.document_ver,
                    )
                    .order_by(DocumentPage.page_number.asc())
                )
            )
            .scalars()
            .all()
        )
        pgvec = await has_pgvector_extension(db)
        await db.commit()

    chunks = chunk_document_pages(pages)
    embed_provider = getattr(ai_provider, "embed_provider_name", ai_provider.provider_name)
    embed_model = getattr(ai_provider, "embed_model_name", ai_provider.model_name)
    expected_dim = 768
    deleted_stale_chunks = 0

    try:
        embeddings: list[list[float]] = []
        if chunks:
            embeddings = await ai_provider.embed_texts([c.content for c in chunks])
            if len(embeddings) != len(chunks):
                raise NonRetryableJobError(
                    f"Embedding count mismatch: expected {len(chunks)}, got {len(embeddings)}."
                )
            for vec in embeddings:
                if len(vec) != expected_dim:
                    raise NonRetryableJobError(
                        f"Embedding dimension mismatch: expected {expected_dim}, got {len(vec)}."
                    )

        chunk_meta_json = json.dumps(
            {
                "embedding_provider": embed_provider,
                "embedding_model": embed_model,
                "embedding_dim": expected_dim,
            }
        )

        async with session_factory() as db:
            await verify_org_active_for_commit(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
            )
            await set_tenant_context(db, job.organization_id)
            doc = await DocumentRepository.get_document(
                db,
                organization_id=job.organization_id,
                document_id=job.document_id,
                for_update=True,
            )
            if doc is None:
                await db.rollback()
                raise NonRetryableJobError(
                    "Target document no longer exists or was archived during indexing."
                )
            del_res = await db.execute(
                text(
                    "DELETE FROM public.document_chunks "
                    "WHERE organization_id = :org_id AND document_id = :doc_id "
                    "AND version_number = :ver"
                ),
                {"org_id": job.organization_id, "doc_id": job.document_id, "ver": job.document_ver},
            )
            deleted_stale_chunks = int(del_res.rowcount or 0)  # type: ignore[attr-defined]

            for chunk, vec in zip(chunks, embeddings, strict=True):
                chunk_id = uuid.uuid4()
                if pgvec:
                    await db.execute(
                        text(
                            """
                            INSERT INTO public.document_chunks
                            (id, organization_id, document_id, version_number, page_number,
                             chunk_index, content, token_count, embedding, metadata_json)
                            VALUES (:id, :org_id, :doc_id, :ver, :pg, :idx, :content, :tok,
                                    CAST(:vec AS vector), CAST(:meta AS jsonb))
                            """
                        ),
                        {
                            "id": chunk_id,
                            "org_id": job.organization_id,
                            "doc_id": job.document_id,
                            "ver": job.document_ver,
                            "pg": chunk.page_number,
                            "idx": chunk.chunk_index,
                            "content": chunk.content,
                            "tok": chunk.token_count,
                            "vec": _vector_literal(vec),
                            "meta": chunk_meta_json,
                        },
                    )
                else:
                    await db.execute(
                        text(
                            """
                            INSERT INTO public.document_chunks
                            (id, organization_id, document_id, version_number, page_number,
                             chunk_index, content, token_count, embedding_arr, metadata_json)
                            VALUES (:id, :org_id, :doc_id, :ver, :pg, :idx, :content, :tok,
                                    :vec, CAST(:meta AS jsonb))
                            """
                        ),
                        {
                            "id": chunk_id,
                            "org_id": job.organization_id,
                            "doc_id": job.document_id,
                            "ver": job.document_ver,
                            "pg": chunk.page_number,
                            "idx": chunk.chunk_index,
                            "content": chunk.content,
                            "tok": chunk.token_count,
                            "vec": vec,
                            "meta": chunk_meta_json,
                        },
                    )
            await db.commit()
    finally:
        if lease_id is not None:
            await asyncio.shield(
                release_execution_lease(
                    session_factory,
                    organization_id=job.organization_id,
                    lease_id=lease_id,
                )
            )

    logger.info(
        "document_indexed_for_rag",
        document_id=str(job.document_id),
        chunk_count=len(chunks),
        deleted_stale_chunks=deleted_stale_chunks,
        pgvector=pgvec,
        embedding_provider=embed_provider,
        embedding_model=embed_model,
    )
