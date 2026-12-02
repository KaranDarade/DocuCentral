"""Hybrid search (dense + FTS Reciprocal Rank Fusion) and streaming RAG chat service."""

import json
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers import AIProvider
from app.auth.models import User
from app.core.exceptions import NotFoundError
from app.extraction.models import AIRun
from app.rag.models import Conversation, ConversationMessage
from app.rag.worker_handler import _vector_literal, has_pgvector_extension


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


class RAGService:
    """Hybrid pgvector + PostgreSQL FTS retrieval and grounded citation synthesis."""

    @staticmethod
    async def hybrid_search(
        db: AsyncSession,
        *,
        organization_id: UUID,
        query: str,
        ai_provider: AIProvider,
        document_ids: list[UUID] | None = None,
        top_k: int = 6,
    ) -> list[RetrievedChunk]:
        q_vecs = await ai_provider.embed_texts([query])
        q_vec = q_vecs[0] if q_vecs else []
        pgvec = await has_pgvector_extension(db)
        has_filter = bool(document_ids)
        params: dict[str, Any] = {
            "org_id": organization_id,
            "q": query,
            "lim": max(top_k * 3, 12),
            "has_filter": has_filter,
            "doc_ids": document_ids or [],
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
                        JOIN public.documents AS d ON d.id = c.document_id
                        WHERE c.organization_id = :org_id
                          AND d.deleted_at IS NULL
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

        # 2. Dense vector similarity
        dense_rows: list[dict[str, Any]] = []
        if pgvec and q_vec:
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
                            JOIN public.documents AS d ON d.id = c.document_id
                            WHERE c.organization_id = :org_id
                              AND d.deleted_at IS NULL
                              AND c.embedding IS NOT NULL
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
                            JOIN public.documents AS d ON d.id = c.document_id
                            WHERE c.organization_id = :org_id
                              AND d.deleted_at IS NULL
                              AND c.embedding_arr IS NOT NULL
                              AND (:has_filter = false OR c.document_id = ANY(:doc_ids))
                            LIMIT 500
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
        conv = Conversation(
            organization_id=organization_id,
            user_id=user.id,
            title=title.strip(),
            document_ids=[str(d) for d in document_ids],
        )
        db.add(conv)
        await db.commit()
        return conv

    @staticmethod
    async def list_conversations(db: AsyncSession, *, organization_id: UUID) -> list[Conversation]:
        stmt = (
            select(Conversation)
            .where(Conversation.organization_id == organization_id)
            .order_by(desc(Conversation.updated_at))
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def get_conversation_with_messages(
        db: AsyncSession, *, organization_id: UUID, conversation_id: UUID
    ) -> tuple[Conversation, list[ConversationMessage]]:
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
    async def stream_answer_events(
        db: AsyncSession,
        *,
        organization_id: UUID,
        conversation_id: UUID,
        question: str,
        ai_provider: AIProvider,
        top_k: int = 5,
    ) -> AsyncIterator[str]:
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

        doc_ids = [UUID(d) for d in conv.document_ids] if conv.document_ids else None
        user_msg = ConversationMessage(
            organization_id=organization_id,
            conversation_id=conv.id,
            role="user",
            content=question.strip(),
            citations=[],
        )
        db.add(user_msg)
        await db.flush()

        hits = await RAGService.hybrid_search(
            db,
            organization_id=organization_id,
            query=question,
            ai_provider=ai_provider,
            document_ids=doc_ids,
            top_k=top_k,
        )
        citations_payload = [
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
            "You are DocuCentral Document Assistant. Answer strictly from the provided sources "
            "and cite passage numbers like [1], [2]. If insufficient evidence, say so."
        )
        user_prompt = f"Sources:\n{context_lines}\n\nQuestion: {question.strip()}"

        chunks_text: list[str] = []
        async for delta in ai_provider.generate_stream(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            chunks_text.append(delta)
            yield f"event: chunk\ndata: {json.dumps({'delta': delta})}\n\n"

        full_answer = "".join(chunks_text).strip()
        assistant_msg = ConversationMessage(
            organization_id=organization_id,
            conversation_id=conv.id,
            role="assistant",
            content=full_answer,
            citations=citations_payload,
            prompt_tokens=max(1, len(user_prompt) // 4),
            completion_tokens=max(1, len(full_answer) // 4),
        )
        db.add(assistant_msg)
        db.add(
            AIRun(
                organization_id=organization_id,
                document_id=hits[0].document_id if hits else None,
                task_type="rag",
                provider=ai_provider.provider_name,
                model_name=ai_provider.model_name,
                status="completed",
                prompt_tokens=assistant_msg.prompt_tokens,
                completion_tokens=assistant_msg.completion_tokens,
                latency_ms=10,
                raw_response_json={"citation_count": len(citations_payload)},
            )
        )
        await db.commit()

        done_data = json.dumps({"message_id": str(assistant_msg.id), "content": full_answer})
        yield f"event: citations\ndata: {json.dumps({'citations': citations_payload})}\n\n"
        yield f"event: done\ndata: {done_data}\n\n"
