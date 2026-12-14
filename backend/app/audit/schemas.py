"""Pydantic schemas for audit events, personal activity, and Stage 1 Phase 3 AI Assistant."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ALLOWED_AUDIT_ACTION_PREFIXES: frozenset[str] = frozenset(
    {
        "document",
        "review",
        "workflow",
        "document_type",
        "organization",
        "rag",
        "job",
        "audit",
    }
)

ALLOWED_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "document.uploaded",
        "document.parsed",
        "document.extracted",
        "document.updated",
        "document.archived",
        "document.permanently_deleted",
        "document.reprocess_enqueued",
        "review.claimed",
        "review.approve",
        "review.reject",
        "workflow.rule_created",
        "workflow.rule_updated",
        "document_type.created",
        "document_type.updated",
        "organization.created",
        "organization.updated",
        "organization.deactivated",
        "organization.restored",
        "organization.member_added",
        "organization.member_role_updated",
        "organization.member_removed",
        "organization.invite_created",
        "organization.invite_revoked",
        "organization.invite_accepted",
        "rag.search",
        "rag.conversation_created",
        "rag.conversation_deleted",
        "rag.message_submitted",
        "rag.access_denied",
        "job.enqueued",
        "job.replayed",
        "audit.assistant_queried",
    }
)

ALLOWED_AUDIT_RESOURCE_TYPES: frozenset[str] = frozenset(
    {
        "document",
        "review_task",
        "conversation",
        "rag_search",
        "workflow_rule",
        "document_type",
        "organization",
        "organization_member",
        "organization_invite",
        "processing_job",
        "audit_assistant",
    }
)

AllowedAuditResourceType = Literal[
    "document",
    "review_task",
    "conversation",
    "rag_search",
    "workflow_rule",
    "document_type",
    "organization",
    "organization_member",
    "organization_invite",
    "processing_job",
    "audit_assistant",
]


class AuditEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    actor_user_id: UUID | None
    actor_name: str
    actor_email: str | None = None
    action: str
    summary: str
    resource_type: str
    resource_id: str | None
    document_id: UUID | None = None
    document_filename: str | None = None
    document_is_archived: bool = False
    metadata_json: dict[str, Any]
    created_at: datetime


class AuditEventListResponse(BaseModel):
    items: list[AuditEventResponse]
    total: int
    limit: int
    offset: int
    visibility_scope: str | None = None


class ConversationQuestionTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=300)

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        cleaned = " ".join(value.strip().split())
        if not cleaned:
            raise ValueError("Conversation turn question cannot be blank.")
        return cleaned


class AuditAssistantQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=3, max_length=500)
    conversation_history: list[ConversationQuestionTurn] = Field(
        default_factory=list,
        max_length=3,
    )

    @field_validator("question")
    @classmethod
    def _normalize_question(cls, value: str) -> str:
        cleaned = " ".join(value.strip().split())
        if len(cleaned) < 3:
            raise ValueError("Question must be at least 3 non-whitespace characters.")
        return cleaned

    @model_validator(mode="after")
    def _validate_history_budget(self) -> "AuditAssistantQueryRequest":
        total_chars = sum(len(turn.question) for turn in self.conversation_history)
        if total_chars > 900:
            raise ValueError("Total conversation_history character length cannot exceed 900.")
        return self


class AuditQueryIntent(BaseModel):
    """Strictly allowlisted structured audit query intent (never accepts SQL or org IDs)."""

    model_config = ConfigDict(extra="forbid")

    intent_type: Literal[
        "query_events",
        "summarize_patterns",
        "needs_clarification",
        "out_of_scope",
    ]
    actions: list[str] = Field(default_factory=list, max_length=8)
    include_assistant_usage: bool = False
    actor_query: str | None = Field(default=None, max_length=120)
    resource_type: AllowedAuditResourceType | None = None
    document_query: str | None = Field(default=None, max_length=160)
    search_query: str | None = Field(default=None, max_length=160)
    date_from: datetime | None = None
    date_to: datetime | None = None
    comparison_date_from: datetime | None = None
    comparison_date_to: datetime | None = None
    sort_order: Literal["desc", "asc"] = "desc"
    limit: int = Field(default=20, ge=1, le=50)
    clarification_reason: str | None = Field(default=None, max_length=300)

    @field_validator("actions")
    @classmethod
    def _validate_actions(cls, values: list[str]) -> list[str]:
        deduped: list[str] = []
        for raw in values:
            item = raw.strip()
            if not item:
                continue
            if item not in ALLOWED_AUDIT_ACTIONS and item not in ALLOWED_AUDIT_ACTION_PREFIXES:
                raise ValueError(f"Unsupported audit action filter: {item!r}.")
            if item not in deduped:
                deduped.append(item)
        return deduped

    @field_validator("actor_query", "document_query", "search_query", "clarification_reason")
    @classmethod
    def _clean_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.strip().split())
        return cleaned or None

    @model_validator(mode="after")
    def _validate_assistant_opt_in_and_dates(self) -> "AuditQueryIntent":
        targets_assistant_usage = any(
            a in {"audit", "audit.assistant_queried"} for a in self.actions
        )
        self.include_assistant_usage = targets_assistant_usage
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_from > self.date_to
        ):
            raise ValueError("date_from cannot be later than date_to.")
        if (self.comparison_date_from is None) != (self.comparison_date_to is None):
            raise ValueError(
                "comparison_date_from and comparison_date_to must both be provided together."
            )
        if (
            self.comparison_date_from is not None
            and self.comparison_date_to is not None
            and self.comparison_date_from > self.comparison_date_to
        ):
            raise ValueError("comparison_date_from cannot be later than comparison_date_to.")
        return self


class AuditHighlightDraft(BaseModel):
    """LLM-generated highlight referencing temporary per-request aliases (never DB UUIDs)."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=5, max_length=240)
    evidence_type: Literal[
        "event",
        "action_aggregate",
        "actor_aggregate",
        "period_comparison",
    ]
    event_aliases: list[str] = Field(default_factory=list, max_length=5)
    aggregate_key: str | None = Field(default=None, max_length=120)


class AuditExplanationDraft(BaseModel):
    """Structured Stage 2 LLM response validated against retrieved backend records."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=5, max_length=1200)
    highlights: list[AuditHighlightDraft] = Field(default_factory=list, max_length=5)


class AuditHighlightItem(BaseModel):
    """Authoritative backend-verified highlight returned to the Admin UI."""

    model_config = ConfigDict(extra="forbid")

    text: str
    evidence_type: Literal[
        "event",
        "action_aggregate",
        "actor_aggregate",
        "period_comparison",
    ]
    event_ids: list[UUID] = Field(default_factory=list)
    event_aliases: list[str] = Field(default_factory=list)
    aggregate_key: str | None = None


class AuditActionCountItem(BaseModel):
    action: str
    count: int


class AuditActorCountItem(BaseModel):
    actor_user_id: UUID | None = None
    actor_name: str
    actor_email: str | None = None
    count: int


class AuditPeriodComparisonResponse(BaseModel):
    primary_total: int
    comparison_total: int
    delta: int


class AuditAggregateSummaryResponse(BaseModel):
    total_matching: int
    returned_count: int
    truncated: bool
    action_counts: list[AuditActionCountItem] = Field(default_factory=list)
    top_actors: list[AuditActorCountItem] = Field(default_factory=list)
    comparison_counts: AuditPeriodComparisonResponse | None = None


class AppliedAuditFiltersResponse(BaseModel):
    actions: list[str] = Field(default_factory=list)
    actor: str | None = None
    resource_type: AllowedAuditResourceType | None = None
    document_query: str | None = None
    search_query: str | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None
    comparison_date_from: datetime | None = None
    comparison_date_to: datetime | None = None
    sort_order: Literal["desc", "asc"] = "desc"
    limit: int = 20
    include_assistant_usage: bool = False


class AuditAssistantProviderMetadata(BaseModel):
    provider: str
    model: str
    external_ai_enabled: bool
    degraded: bool = False
    mode: Literal["local_deterministic", "local_ollama", "external_cloud"]


class AuditAssistantQueryResponse(BaseModel):
    status: Literal["answered", "no_results", "needs_clarification", "out_of_scope"]
    summary: str
    highlights: list[AuditHighlightItem] = Field(default_factory=list)
    limitations: str | None = None
    explanation_source: Literal[
        "ai",
        "deterministic_local",
        "deterministic_fallback",
        "system_guardrail",
    ]
    applied_filters: AppliedAuditFiltersResponse
    aggregates: AuditAggregateSummaryResponse
    ambiguous_actors: list[str] = Field(default_factory=list)
    events: list[AuditEventResponse] = Field(default_factory=list)
    provider_metadata: AuditAssistantProviderMetadata


class AuditAssistantPromptSuggestion(BaseModel):
    label: str
    question: str
    category: str


class AuditAssistantCapabilities(BaseModel):
    actions: list[str]
    resource_types: list[str]
    max_question_length: int = 500
    max_history_turns: int = 3
    max_results_per_query: int = 50
    max_lookback_days: int
    read_only: bool = True


class AuditAssistantSuggestionsResponse(BaseModel):
    suggestions: list[AuditAssistantPromptSuggestion]
    capabilities: AuditAssistantCapabilities
    external_ai_enabled: bool
    provider_mode: Literal["local_deterministic", "local_ollama", "external_cloud"]
    provider_label: str
    model_label: str
