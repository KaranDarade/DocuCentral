"""RAG search, conversations, and SSE streaming chat API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers import get_ai_provider
from app.auth.schemas import MessageResponse
from app.core.config import Settings, get_settings
from app.core.dependencies import OrgContext, get_db, require_permission
from app.organizations.permissions import Permission
from app.rag.schemas import (
    AskMessageRequest,
    ConversationDetailResponse,
    ConversationMessageResponse,
    ConversationResponse,
    CreateConversationRequest,
    SearchHitResponse,
    SearchRequest,
)
from app.rag.service import RAGService

router = APIRouter(tags=["rag"])


@router.post("/rag/search", response_model=list[SearchHitResponse])
async def search_knowledge_base(
    payload: SearchRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[SearchHitResponse]:
    hits = await RAGService.hybrid_search(
        db,
        organization_id=ctx.organization.id,
        query=payload.query,
        ai_provider=get_ai_provider(settings),
        document_ids=payload.document_ids,
        top_k=payload.top_k,
    )
    return [
        SearchHitResponse(
            chunk_id=h.chunk_id,
            document_id=h.document_id,
            document_title=h.document_title,
            page_number=h.page_number,
            excerpt=h.content[:320],
            score=h.score,
        )
        for h in hits
    ]


@router.get("/conversations", response_model=list[ConversationResponse])
async def list_conversations(
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[ConversationResponse]:
    rows = await RAGService.list_conversations(db, organization_id=ctx.organization.id)
    return [ConversationResponse.model_validate(c) for c in rows]


@router.post(
    "/conversations",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_conversation(
    payload: CreateConversationRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> ConversationResponse:
    conv = await RAGService.create_conversation(
        db,
        organization_id=ctx.organization.id,
        user=ctx.user,
        title=payload.title,
        document_ids=payload.document_ids,
    )
    return ConversationResponse.model_validate(conv)


@router.get("/conversations/{conversation_id}", response_model=ConversationDetailResponse)
async def get_conversation(
    conversation_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> ConversationDetailResponse:
    conv, msgs = await RAGService.get_conversation_with_messages(
        db, organization_id=ctx.organization.id, conversation_id=conversation_id
    )
    base = ConversationResponse.model_validate(conv).model_dump()
    return ConversationDetailResponse(
        **base,
        messages=[ConversationMessageResponse.model_validate(m) for m in msgs],
    )


@router.delete("/conversations/{conversation_id}", response_model=MessageResponse)
async def delete_conversation(
    conversation_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    conv, _ = await RAGService.get_conversation_with_messages(
        db, organization_id=ctx.organization.id, conversation_id=conversation_id
    )
    await db.delete(conv)
    await db.commit()
    return MessageResponse(message="Conversation deleted.")


@router.post("/conversations/{conversation_id}/messages/stream")
async def stream_conversation_message(
    conversation_id: UUID,
    payload: AskMessageRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    # Verify conversation exists before starting stream
    await RAGService.get_conversation_with_messages(
        db, organization_id=ctx.organization.id, conversation_id=conversation_id
    )
    events = RAGService.stream_answer_events(
        db,
        organization_id=ctx.organization.id,
        conversation_id=conversation_id,
        question=payload.content,
        ai_provider=get_ai_provider(settings),
        top_k=payload.top_k,
    )
    return StreamingResponse(events, media_type="text/event-stream")
