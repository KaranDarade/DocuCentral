"""Pydantic schemas for RAG search, conversations, and grounded citations."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    document_ids: list[UUID] | None = None
    top_k: int = Field(default=6, ge=1, le=20)


class SearchHitResponse(BaseModel):
    chunk_id: UUID
    document_id: UUID
    document_title: str
    page_number: int
    excerpt: str
    score: float


class CreateConversationRequest(BaseModel):
    title: str = Field(default="New Conversation", min_length=1, max_length=200)
    document_ids: list[UUID] = Field(default_factory=list)


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    document_ids: list[str]
    created_at: datetime
    updated_at: datetime


class AskMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    top_k: int = Field(default=5, ge=1, le=12)


class MessageCitation(BaseModel):
    index: int
    chunk_id: UUID
    document_id: UUID
    document_title: str
    page_number: int
    excerpt: str
    score: float


class ConversationMessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    conversation_id: UUID
    role: str
    content: str
    citations: list[dict[str, object]]
    prompt_tokens: int
    completion_tokens: int
    created_at: datetime


class ConversationDetailResponse(ConversationResponse):
    messages: list[ConversationMessageResponse]
