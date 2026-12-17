"""Hybrid search (dense + FTS Reciprocal Rank Fusion) and streaming RAG chat service."""

import asyncio
import contextlib
import json
import math
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import desc, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import AIProvider, AIProviderError
from app.audit.service import AuditService
from app.auth.models import User
from app.core.database import set_tenant_context
from app.core.exceptions import NotFoundError
from app.extraction.models import AIRun
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    acquire_execution_lease,
    extend_execution_lease,
    release_execution_lease,
    verify_org_active_or_draining_for_commit,
)
from app.rag.models import Conversation, ConversationMessage
from app.rag.worker_handler import _vector_literal, has_pgvector_extension

logger = structlog.get_logger("docucentral.rag")

RAG_VECTOR_DIM = 768
MIN_DENSE_SIMILARITY = 0.25
_INSUFFICIENT_EVIDENCE_ANSWER = (
    "Insufficient evidence: no relevant indexed passages were found for this question."
)
_INSUFFICIENT_EVIDENCE_PHRASES = (
    "insufficient evidence",
    "not enough evidence",
    "no matching indexed passages",
    "no relevant indexed passages",
    "not stated in the provided",
    "not mentioned in the provided",
    "cannot determine from the provided",
    "do not contain information",
    "do not contain enough information",
)


def _extract_citation_indices(answer_text: str) -> list[int]:
    """Return unique cited [n] / [Cn] passage numbers in first-seen order."""
    seen: set[int] = set()
    ordered: list[int] = []
    for raw in re.findall(r"\[C?(\d+)\]", answer_text, flags=re.IGNORECASE):
        idx = int(raw)
        if idx not in seen:
            seen.add(idx)
            ordered.append(idx)
    return ordered


def _is_insufficient_evidence_answer(answer_text: str) -> bool:
    """Detect explicit model abstention phrases indicating inadequate evidence."""
    lowered = " ".join(answer_text.lower().split())
    return any(phrase in lowered for phrase in _INSUFFICIENT_EVIDENCE_PHRASES)


def _validate_citations_for_answer(
    answer_text: str, candidate_citations: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep only cited in-range passages unless the answer states insufficient evidence."""
    if not candidate_citations:
        invalid = _extract_citation_indices(answer_text)
        return [], {
            "insufficient_evidence": True,
            "invalid_citation_indices": invalid,
            "unreferenced_candidate_count": 0,
        }

    by_index = {int(cit["index"]): cit for cit in candidate_citations}
    cited_indices = _extract_citation_indices(answer_text)
    valid_indices = [idx for idx in cited_indices if idx in by_index]
    invalid_indices = [idx for idx in cited_indices if idx not in by_index]

    if _is_insufficient_evidence_answer(answer_text) or not valid_indices:
        return [], {
            "insufficient_evidence": True,
            "invalid_citation_indices": invalid_indices,
            "unreferenced_candidate_count": len(candidate_citations),
        }

    validated = [by_index[idx] for idx in valid_indices]
    return validated, {
        "insufficient_evidence": False,
        "invalid_citation_indices": invalid_indices,
        "unreferenced_candidate_count": len(candidate_citations) - len(validated),
    }


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: UUID
    document_id: UUID
    document_title: str
    page_number: int
    content: str
    score: float


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


async def _configure_hnsw_scan(db: AsyncSession) -> None:
    """Enable pgvector iterative HNSW scanning (pgvector >= 0.8), else raise ef_search."""
    iterative_applied = False
    with contextlib.suppress(SQLAlchemyError):
        async with db.begin_nested():
            await db.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))
            iterative_applied = True
    with contextlib.suppress(SQLAlchemyError):
        async with db.begin_nested():
            target_ef = 80 if iterative_applied else 160
            await db.execute(text(f"SET LOCAL hnsw.ef_search = {target_ef}"))


class RAGService:
    """Hybrid pgvector + PostgreSQL FTS retrieval and grounded citation synthesis."""

    @staticmethod
    async def inspect_embedding_inventory(
        db: AsyncSession, *, organization_id: UUID
    ) -> list[dict[str, Any]]:
        """Summarize chunk counts grouped by stamped embedding provider/model/dim."""
        rows = (
            (
                await db.execute(
                    text(
                        """
                        SELECT
                            COALESCE(c.metadata_json->>'embedding_provider', 'legacy_unstamped')
                                AS embedding_provider,
                            COALESCE(c.metadata_json->>'embedding_model', 'unknown')
                                AS embedding_model,
                            COUNT(*) AS chunk_count
                        FROM public.document_chunks AS c
                        WHERE c.organization_id = :org_id
                        GROUP BY 1, 2
                        ORDER BY chunk_count DESC
                        """
                    ),
                    {"org_id": organization_id},
                )
            )
            .mappings()
            .all()
        )
        return [dict(r) for r in rows]

    @staticmethod
    async def validate_document_scope(
        db: AsyncSession,
        *,
        organization_id: UUID,
        document_ids: list[UUID],
    ) -> list[UUID]:
        """Ensure every requested document_id belongs to organization_id and is not deleted."""
        if not document_ids:
            return []
        unique_ids = list(dict.fromkeys(document_ids))
        found_ids: list[UUID] = list(
            (
                await db.execute(
                    text(
                        "SELECT id FROM public.documents "
                        "WHERE organization_id = :org_id "
                        "  AND deleted_at IS NULL "
                        "  AND id = ANY(:doc_ids)"
                    ),
                    {"org_id": organization_id, "doc_ids": unique_ids},
                )
            )
            .scalars()
            .all()
        )
        if len(found_ids) != len(unique_ids):
            raise NotFoundError("One or more referenced documents were not found.")
        return unique_ids

    @staticmethod
    async def hybrid_search(
        db: AsyncSession,
        *,
        organization_id: UUID,
        query: str,
        ai_provider: AIProvider,
        document_ids: list[UUID] | None = None,
        top_k: int = 6,
        query_embedding: list[float] | None = None,
        validate_scope: bool = True,
        min_dense_similarity: float = MIN_DENSE_SIMILARITY,
    ) -> list[RetrievedChunk]:
        if validate_scope and document_ids:
            document_ids = await RAGService.validate_document_scope(
                db, organization_id=organization_id, document_ids=document_ids
            )

        if query_embedding is None:
            q_vecs = await ai_provider.embed_texts([query])
            q_vec = q_vecs[0] if q_vecs else []
        else:
            q_vec = query_embedding

        if q_vec and len(q_vec) != RAG_VECTOR_DIM:
            raise AIProviderError(
                f"Query embedding returned {len(q_vec)} dimensions; "
                f"schema requires {RAG_VECTOR_DIM}."
            )

        embed_provider = getattr(ai_provider, "embed_provider_name", ai_provider.provider_name)
        embed_model = getattr(ai_provider, "embed_model_name", ai_provider.model_name)

        pgvec = await has_pgvector_extension(db)
        has_filter = bool(document_ids)
        params: dict[str, Any] = {
            "org_id": organization_id,
            "q": query,
            "lim": max(top_k * 3, 12),
            "has_filter": has_filter,
            "doc_ids": document_ids or [],
            "embed_provider": embed_provider,
            "embed_model": embed_model,
        }

        # 1. Sparse FTS rank
        fts_rows = (
            (
                await db.execute(
                    text(
                        """
                        SELECT c.id, c.document_id, d.title AS doc_title,
                               c.page_number, c.content,
                               ts_rank_cd(
                                   c.search_vector, websearch_to_tsquery('english', :q)
                               ) AS rank
                        FROM public.document_chunks AS c
                        JOIN public.documents AS d
                          ON d.id = c.document_id
                         AND d.organization_id = c.organization_id
                        WHERE c.organization_id = :org_id
                          AND d.deleted_at IS NULL
                          AND c.version_number = d.current_version
                          AND c.search_vector @@ websearch_to_tsquery('english', :q)
                          AND (:has_filter = false OR c.document_id = ANY(:doc_ids))
                        ORDER BY rank DESC
                        LIMIT :lim
                        """
                    ),
                    params,
                )
            )
            .mappings()
            .all()
        )

        # 2. Dense vector similarity (strictly isolated to compatible embedding space)
        dense_rows: list[dict[str, Any]] = []
        if pgvec and q_vec:
            await _configure_hnsw_scan(db)
            vec_params = {**params, "qvec": _vector_literal(q_vec)}
            dense_rows = [
                dict(r)
                for r in (
                    await db.execute(
                        text(
                            """
                            SELECT c.id, c.document_id, d.title AS doc_title,
                                   c.page_number, c.content,
                                   1.0 - (c.embedding <=> CAST(:qvec AS vector)) AS sim
                            FROM public.document_chunks AS c
                            JOIN public.documents AS d
                              ON d.id = c.document_id
                             AND d.organization_id = c.organization_id
                            WHERE c.organization_id = :org_id
                              AND d.deleted_at IS NULL
                              AND c.version_number = d.current_version
                              AND c.embedding IS NOT NULL
                              AND (
                                  (c.metadata_json->>'embedding_model') IS NULL
                                  OR (
                                      (c.metadata_json->>'embedding_provider') = :embed_provider
                                      AND (c.metadata_json->>'embedding_model') = :embed_model
                                  )
                              )
                              AND (:has_filter = false OR c.document_id = ANY(:doc_ids))
                            ORDER BY c.embedding <=> CAST(:qvec AS vector) ASC
                            LIMIT :lim
                            """
                        ),
                        vec_params,
                    )
                )
                .mappings()
                .all()
                if float(r["sim"]) >= min_dense_similarity
            ]
        elif q_vec:
            candidates = (
                (
                    await db.execute(
                        text(
                            """
                            SELECT c.id, c.document_id, d.title AS doc_title, c.page_number,
                                   c.content, c.embedding_arr
                            FROM public.document_chunks AS c
                            JOIN public.documents AS d
                              ON d.id = c.document_id
                             AND d.organization_id = c.organization_id
                            WHERE c.organization_id = :org_id
                              AND d.deleted_at IS NULL
                              AND c.version_number = d.current_version
                              AND c.embedding_arr IS NOT NULL
                              AND (
                                  (c.metadata_json->>'embedding_model') IS NULL
                                  OR (
                                      (c.metadata_json->>'embedding_provider') = :embed_provider
                                      AND (c.metadata_json->>'embedding_model') = :embed_model
                                  )
                              )
                              AND (:has_filter = false OR c.document_id = ANY(:doc_ids))
                            LIMIT 5000
                            """
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            scored = []
            for row in candidates:
                sim = _cosine(q_vec, list(row["embedding_arr"]))
                if sim >= min_dense_similarity:
                    scored.append({**dict(row), "sim": sim})
            scored.sort(key=lambda x: float(x["sim"]), reverse=True)
            dense_rows = scored[: max(top_k * 3, 12)]

        # 3. Reciprocal Rank Fusion
        rrf_scores: dict[UUID, float] = {}
        chunk_meta: dict[UUID, RetrievedChunk] = {}

        for rank_idx, r in enumerate(dense_rows, start=1):
            cid: UUID = r["id"]
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60.0 + rank_idx))
            chunk_meta[cid] = RetrievedChunk(
                chunk_id=cid,
                document_id=r["document_id"],
                document_title=str(r["doc_title"]),
                page_number=int(r["page_number"]),
                content=str(r["content"]),
                score=float(r.get("sim", 0.0)),
            )

        for rank_idx, fts_row in enumerate(fts_rows, start=1):
            cid = fts_row["id"]
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.2 / (60.0 + rank_idx))
            if cid not in chunk_meta:
                chunk_meta[cid] = RetrievedChunk(
                    chunk_id=cid,
                    document_id=fts_row["document_id"],
                    document_title=str(fts_row["doc_title"]),
                    page_number=int(fts_row["page_number"]),
                    content=str(fts_row["content"]),
                    score=float(fts_row.get("rank", 0.0)),
                )

        ranked_ids = sorted(rrf_scores.keys(), key=lambda c: rrf_scores[c], reverse=True)[:top_k]
        return [
            RetrievedChunk(
                chunk_id=chunk_meta[cid].chunk_id,
                document_id=chunk_meta[cid].document_id,
                document_title=chunk_meta[cid].document_title,
                page_number=chunk_meta[cid].page_number,
                content=chunk_meta[cid].content,
                score=round(rrf_scores[cid], 5),
            )
            for cid in ranked_ids
        ]

    @staticmethod
    async def create_conversation(
        db: AsyncSession,
        *,
        organization_id: UUID,
        user: User,
        title: str,
        document_ids: list[UUID],
    ) -> Conversation:
        unique_docs = await RAGService.validate_document_scope(
            db, organization_id=organization_id, document_ids=document_ids
        )
        conv = Conversation(
            organization_id=organization_id,
            user_id=user.id,
            title=title.strip(),
            document_ids=[str(d) for d in unique_docs],
        )
        db.add(conv)
        await db.flush()
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=user.id,
            action="rag.conversation_created",
            resource_type="conversation",
            resource_id=str(conv.id),
            metadata={"document_count": len(unique_docs)},
        )
        await db.commit()
        return conv

    @staticmethod
    async def list_conversations(
        db: AsyncSession, *, organization_id: UUID, user_id: UUID
    ) -> list[Conversation]:
        stmt = (
            select(Conversation)
            .where(
                Conversation.organization_id == organization_id,
                Conversation.user_id == user_id,
            )
            .order_by(desc(Conversation.updated_at))
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def _require_owned_conversation(
        db: AsyncSession,
        *,
        organization_id: UUID,
        user_id: UUID,
        conversation_id: UUID,
    ) -> Conversation:
        conv = (
            await db.execute(
                select(Conversation).where(
                    Conversation.id == conversation_id,
                    Conversation.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        if conv is None:
            raise NotFoundError("Conversation not found.")
        if conv.user_id != user_id:
            await AuditService.record(
                db,
                organization_id=organization_id,
                actor_user_id=user_id,
                action="rag.access_denied",
                resource_type="conversation",
                resource_id=str(conversation_id),
                metadata={"reason": "not_conversation_owner"},
            )
            await db.commit()
            raise NotFoundError("Conversation not found.")
        return conv

    @staticmethod
    async def get_conversation_with_messages(
        db: AsyncSession,
        *,
        organization_id: UUID,
        user_id: UUID,
        conversation_id: UUID,
    ) -> tuple[Conversation, list[ConversationMessage]]:
        conv = await RAGService._require_owned_conversation(
            db,
            organization_id=organization_id,
            user_id=user_id,
            conversation_id=conversation_id,
        )
        msgs = list(
            (
                await db.execute(
                    select(ConversationMessage)
                    .where(
                        ConversationMessage.conversation_id == conv.id,
                        ConversationMessage.organization_id == organization_id,
                    )
                    .order_by(ConversationMessage.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        return conv, msgs

    @staticmethod
    async def delete_conversation(
        db: AsyncSession,
        *,
        organization_id: UUID,
        user_id: UUID,
        conversation_id: UUID,
    ) -> None:
        conv = await RAGService._require_owned_conversation(
            db,
            organization_id=organization_id,
            user_id=user_id,
            conversation_id=conversation_id,
        )
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=user_id,
            action="rag.conversation_deleted",
            resource_type="conversation",
            resource_id=str(conv.id),
        )
        await db.delete(conv)
        await db.commit()

    @staticmethod
    async def stream_answer_events(
        session_factory: async_sessionmaker[AsyncSession],
        *,
        organization_id: UUID,
        user_id: UUID,
        conversation_id: UUID,
        question: str,
        ai_provider: AIProvider,
        top_k: int = 5,
        assistant_message_id: UUID | None = None,
        lease_ttl_seconds: int = 180,
    ) -> AsyncIterator[str]:
        """Execute 3-phase SSE stream with execution-lease renewal and zero idle DB locks."""
        msg_id = assistant_message_id or uuid.uuid4()
        lease_id: uuid.UUID | None = None
        acquired_gen = 1

        # Phase 1a (Short DB TX): register rag_stream lease under shared advisory lock,
        # validate ownership, persist user message, and audit submission.
        async with session_factory() as db:
            try:
                lease_id, acquired_gen = await acquire_execution_lease(
                    db,
                    organization_id=organization_id,
                    expected_generation=None,
                    kind="rag_stream",
                    holder_id=f"rag:{msg_id}",
                    ttl_seconds=lease_ttl_seconds,
                )
            except OrganizationDeactivatedError:
                await db.rollback()
                err_payload = json.dumps(
                    {"message": "Organization is unavailable or deactivating."}
                )
                yield f"event: error\ndata: {err_payload}\n\n"
                return

            try:
                await set_tenant_context(db, organization_id)
                conv = await RAGService._require_owned_conversation(
                    db,
                    organization_id=organization_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                )
                doc_ids = [UUID(d) for d in conv.document_ids] if conv.document_ids else None
                if doc_ids:
                    doc_ids = await RAGService.validate_document_scope(
                        db, organization_id=organization_id, document_ids=doc_ids
                    )
                user_msg = ConversationMessage(
                    organization_id=organization_id,
                    conversation_id=conv.id,
                    role="user",
                    content=question.strip(),
                    citations=[],
                )
                db.add(user_msg)
                await AuditService.record(
                    db,
                    organization_id=organization_id,
                    actor_user_id=user_id,
                    action="rag.message_submitted",
                    resource_type="conversation",
                    resource_id=str(conv.id),
                    metadata={"top_k": top_k, "has_document_scope": bool(doc_ids)},
                )
                await db.commit()
            except Exception:
                await db.rollback()
                if lease_id is not None:
                    await release_execution_lease(
                        session_factory, organization_id=organization_id, lease_id=lease_id
                    )
                raise

        chunks_text: list[str] = []
        usage_out: dict[str, int] = {}
        t0 = time.perf_counter()
        stream_status = "completed"
        stream_error: str | None = None
        hits: list[RetrievedChunk] = []
        candidate_citations: list[dict[str, Any]] = []
        citations_payload: list[dict[str, Any]] = []
        citation_diag: dict[str, Any] = {
            "insufficient_evidence": False,
            "invalid_citation_indices": [],
            "unreferenced_candidate_count": 0,
        }
        user_prompt = question.strip()
        persist_outcome_needed = False
        generation_skipped = False

        consumer_task = asyncio.current_task()
        lease_state = {"lost": False}

        async def _lease_heartbeat() -> None:
            interval = max(0.05, float(lease_ttl_seconds) / 3.0)
            while True:
                await asyncio.sleep(interval)
                assert lease_id is not None
                ok = await extend_execution_lease(
                    session_factory,
                    organization_id=organization_id,
                    lease_id=lease_id,
                    expected_generation=acquired_gen,
                    ttl_seconds=lease_ttl_seconds,
                )
                if not ok:
                    lease_state["lost"] = True
                    logger.warning(
                        "rag_execution_lease_lost",
                        organization_id=str(organization_id),
                        lease_id=str(lease_id),
                        conversation_id=str(conversation_id),
                    )
                    if consumer_task is not None and not consumer_task.done():
                        consumer_task.cancel()
                    return

        hb_task = asyncio.create_task(_lease_heartbeat())
        try:
            # Embedding step outside any DB connection
            q_vecs = await ai_provider.embed_texts([question])
            q_vec = q_vecs[0] if q_vecs else []

            # Phase 1b (Short DB TX): hybrid FTS + HNSW vector search, then release connection
            async with session_factory() as db:
                await set_tenant_context(db, organization_id)
                hits = await RAGService.hybrid_search(
                    db,
                    organization_id=organization_id,
                    query=question,
                    ai_provider=ai_provider,
                    document_ids=doc_ids,
                    top_k=top_k,
                    query_embedding=q_vec,
                    validate_scope=False,
                )
                await db.commit()

            if not hits:
                persist_outcome_needed = True
                generation_skipped = True
                chunks_text.append(_INSUFFICIENT_EVIDENCE_ANSWER)
                chunk_data = json.dumps({"delta": _INSUFFICIENT_EVIDENCE_ANSWER})
                yield f"event: chunk\ndata: {chunk_data}\n\n"
            else:
                candidate_citations = [
                    {
                        "index": i,
                        "chunk_id": str(h.chunk_id),
                        "document_id": str(h.document_id),
                        "document_title": h.document_title,
                        "page_number": h.page_number,
                        "excerpt": h.content[:280],
                        "score": h.score,
                    }
                    for i, h in enumerate(hits, start=1)
                ]

                context_lines = "\n".join(
                    f"[C{i}] ({h.document_title}, p.{h.page_number}): {h.content}"
                    for i, h in enumerate(hits, start=1)
                )
                system_prompt = (
                    "You are DocuCentral Document Assistant. Answer strictly from the provided "
                    "sources and cite supporting passage numbers like [1], [2]. If the provided "
                    "sources lack sufficient evidence, state clearly that there is insufficient "
                    "evidence and do not invent facts or citations."
                )
                user_prompt = f"Sources:\n{context_lines}\n\nQuestion: {question.strip()}"

                # Network Phase: zero DB connections held while streaming tokens
                persist_outcome_needed = True
                stream_fn = getattr(ai_provider, "stream_with_usage", None)
                if callable(stream_fn):
                    iterator = stream_fn(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        usage_out=usage_out,
                    )
                else:
                    iterator = ai_provider.generate_stream(
                        system_prompt=system_prompt, user_prompt=user_prompt
                    )
                async for delta in iterator:
                    chunks_text.append(delta)
                    yield f"event: chunk\ndata: {json.dumps({'delta': delta})}\n\n"
        except asyncio.CancelledError:
            stream_status = "cancelled"
            stream_error = (
                "RAG execution lease expired or superseded."
                if lease_state["lost"]
                else "Client disconnected during stream."
            )
            raise
        except Exception as exc:
            stream_status = "failed"
            stream_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "rag_stream_failed",
                conversation_id=str(conversation_id),
                provider=ai_provider.provider_name,
                error=stream_error[:300],
            )
            err_payload = json.dumps({"message": "Upstream model generation failed."})
            yield f"event: error\ndata: {err_payload}\n\n"
            return
        finally:
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task

            if persist_outcome_needed:
                full_answer = "".join(chunks_text).strip()
                citations_payload, citation_diag = _validate_citations_for_answer(
                    full_answer, candidate_citations
                )
                latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
                prompt_tokens = usage_out.get("prompt_tokens", max(1, len(user_prompt) // 4))
                completion_tokens = usage_out.get(
                    "completion_tokens", max(1, len(full_answer) // 4) if full_answer else 0
                )

                async def _persist_outcome() -> None:
                    async with session_factory() as db:
                        try:
                            await verify_org_active_or_draining_for_commit(
                                db,
                                organization_id=organization_id,
                                acquired_generation=acquired_gen,
                            )
                        except (OrganizationDeactivatedError, StaleOrgGenerationError):
                            await db.rollback()
                            return
                        await set_tenant_context(db, organization_id)
                        still_owned = (
                            await db.execute(
                                select(Conversation.id).where(
                                    Conversation.id == conversation_id,
                                    Conversation.organization_id == organization_id,
                                    Conversation.user_id == user_id,
                                )
                            )
                        ).scalar_one_or_none()
                        if still_owned is None:
                            return
                        if stream_status == "completed" or full_answer:
                            answer_body = (
                                full_answer
                                if stream_status == "completed"
                                else f"{full_answer} [cancelled]"
                            )
                            stmt = (
                                pg_insert(ConversationMessage)
                                .values(
                                    id=msg_id,
                                    organization_id=organization_id,
                                    conversation_id=conversation_id,
                                    role="assistant",
                                    content=answer_body,
                                    citations=citations_payload,
                                    prompt_tokens=prompt_tokens,
                                    completion_tokens=completion_tokens,
                                )
                                .on_conflict_do_nothing(index_elements=["id"])
                            )
                            await db.execute(stmt)
                        db.add(
                            AIRun(
                                organization_id=organization_id,
                                document_id=hits[0].document_id if hits else None,
                                task_type="rag",
                                provider=ai_provider.provider_name,
                                model_name=ai_provider.model_name,
                                status=stream_status,
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                                latency_ms=latency_ms,
                                raw_response_json={
                                    "citation_count": len(citations_payload),
                                    "generation_skipped": generation_skipped,
                                    **citation_diag,
                                },
                                error_message=stream_error[:1000] if stream_error else None,
                            )
                        )
                        await db.commit()

                if stream_status == "cancelled":
                    with contextlib.suppress(Exception):
                        await asyncio.shield(_persist_outcome())
                else:
                    await _persist_outcome()

            if lease_id is not None:
                await asyncio.shield(
                    release_execution_lease(
                        session_factory,
                        organization_id=organization_id,
                        lease_id=lease_id,
                    )
                )

        done_data = json.dumps(
            {
                "message_id": str(msg_id),
                "content": "".join(chunks_text).strip(),
                "insufficient_evidence": bool(citation_diag["insufficient_evidence"]),
            }
        )
        yield f"event: citations\ndata: {json.dumps({'citations': citations_payload})}\n\n"
        yield f"event: done\ndata: {done_data}\n\n"
