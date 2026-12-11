"""RAG search, conversations, and SSE streaming chat API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers import get_ai_provider
from app.audit.service import AuditService
from app.auth.schemas import MessageResponse
from app.core.config import Settings, get_settings
from app.core.dependencies import (
    OrgContext,
    get_db,
    require_permission,
    require_permission_detached,
)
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
    await AuditService.record(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=ctx.user.id,
        action="rag.search",
        resource_type="rag_search",
        metadata={
            "top_k": payload.top_k,
            "has_document_filter": bool(payload.document_ids),
            "document_count": len(payload.document_ids or []),
            "result_count": len(hits),
        },
    )
    await db.commit()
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
    rows = await RAGService.list_conversations(
        db, organization_id=ctx.organization.id, user_id=ctx.user.id
    )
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
        db,
        organization_id=ctx.organization.id,
        user_id=ctx.user.id,
        conversation_id=conversation_id,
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
    await RAGService.delete_conversation(
        db,
        organization_id=ctx.organization.id,
        user_id=ctx.user.id,
        conversation_id=conversation_id,
    )
    return MessageResponse(message="Conversation deleted.")


@router.post("/conversations/{conversation_id}/messages/stream")
async def stream_conversation_message(
    conversation_id: UUID,
    payload: AskMessageRequest,
    request: Request,
    ctx: OrgContext = Depends(require_permission_detached(Permission.DOCUMENTS_READ)),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    session_factory = request.app.state.db.session_factory
    # Validate conversation & document ownership eagerly before starting the SSE stream
    async with session_factory() as db:
        from app.core.database import set_tenant_context

        await set_tenant_context(db, ctx.organization.id)
        conv, _ = await RAGService.get_conversation_with_messages(
            db,
            organization_id=ctx.organization.id,
            user_id=ctx.user.id,
            conversation_id=conversation_id,
        )
        if conv.document_ids:
            await RAGService.validate_document_scope(
                db,
                organization_id=ctx.organization.id,
                document_ids=[UUID(d) for d in conv.document_ids],
            )
        await db.commit()

    events = RAGService.stream_answer_events(
        session_factory,
        organization_id=ctx.organization.id,
        user_id=ctx.user.id,
        conversation_id=conversation_id,
        question=payload.content,
        ai_provider=get_ai_provider(settings),
        top_k=payload.top_k,
        lease_ttl_seconds=settings.org_execution_lease_ttl_seconds,
    )
    return StreamingResponse(events, media_type="text/event-stream")
