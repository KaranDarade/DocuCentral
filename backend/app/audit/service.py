"""Audit event recording, metadata redaction, enrichment, and RBAC-scoped queries."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Select, String, and_, case, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.models import AuditEvent
from app.audit.schemas import AuditEventResponse
from app.auth.models import User
from app.core.database import set_tenant_context
from app.core.exceptions import BadRequestError
from app.documents.models import Document
from app.organizations.permissions import OrgRole
from app.reviews.models import ReviewTask

# Strict allowlist per action prefix from PR #2 plan
_ACTION_METADATA_ALLOWLIST: dict[str, frozenset[str]] = {
    "document.": frozenset(
        {
            "filename",
            "title",
            "mime_type",
            "size_bytes",
            "sha256",
            "version_number",
            "page_count",
            "ocr_pages",
            "parser",
            "document_type_slug",
            "status",
            "has_validation_error",
            "job_type",
            "reprocess_seq",
        }
    ),
    "review.": frozenset({"document_id", "edited_fields", "decision"}),
    "workflow.": frozenset({"trigger_event", "is_active", "rule_name"}),
    "document_type.": frozenset({"slug", "is_active", "name"}),
    "organization.": frozenset(
        {
            "name",
            "slug",
            "old_name",
            "new_name",
            "target_user_id",
            "role",
            "old_role",
            "new_role",
            "email",
            "reason",
            "lifecycle_generation",
        }
    ),
    "rag.": frozenset(
        {
            "top_k",
            "has_document_filter",
            "has_document_scope",
            "document_count",
            "result_count",
            "reason",
        }
    ),
    "job.": frozenset({"job_type", "idempotency_key", "fencing_token"}),
    "audit.": frozenset(
        {
            "status",
            "result_count",
            "action_filter_count",
            "provider",
            "external_ai_used",
            "degraded",
        }
    ),
}

_FORBIDDEN_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "password_hash",
        "current_password",
        "new_password",
        "token",
        "raw_token",
        "token_hash",
        "secret",
        "api_key",
        "reset_url",
        "invite_url",
        "action_url",
        "authorization",
        "cookie",
        "extracted_text",
        "content",
        "chunk_text",
        "raw_value",
        "body",
    }
)

_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "secret",
    "api_key",
    "cookie",
    "authorization",
    "reset_url",
    "invite_url",
    "action_url",
    "extracted_text",
    "chunk_text",
    "raw_value",
)

_REVIEWER_VISIBLE_ACTIONS: tuple[str, ...] = (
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
)


def _is_forbidden_key(key: str, *, allow_fencing_token: bool) -> bool:
    lowered = key.lower().strip()
    if lowered in _FORBIDDEN_METADATA_KEYS:
        return True
    if any(sub in lowered for sub in _FORBIDDEN_KEY_SUBSTRINGS):
        return True
    return "token" in lowered and not (allow_fencing_token and lowered == "fencing_token")


def _sanitize_value(value: Any, *, allow_fencing_token: bool) -> Any:
    if isinstance(value, dict):
        return {
            str(k): _sanitize_value(v, allow_fencing_token=allow_fencing_token)
            for k, v in value.items()
            if not _is_forbidden_key(str(k), allow_fencing_token=allow_fencing_token)
        }
    if isinstance(value, list):
        return [_sanitize_value(item, allow_fencing_token=allow_fencing_token) for item in value]
    if isinstance(value, str):
        lowered = value.lower()
        if any(marker in lowered for marker in ("?token=", "&token=", "reset-password?token")):
            return "[REDACTED]"
    return value


def sanitize_audit_metadata(action: str, raw_meta: dict[str, Any] | None) -> dict[str, Any]:
    """Return an action-allowlisted, redacted copy of audit metadata."""
    if not raw_meta or not isinstance(raw_meta, dict):
        return {}

    allowed_keys: frozenset[str] = frozenset()
    for prefix, keys in _ACTION_METADATA_ALLOWLIST.items():
        if action.startswith(prefix):
            allowed_keys = keys
            break
    if not allowed_keys:
        return {}

    allow_fencing_token = action.startswith("job.")
    sanitized: dict[str, Any] = {}
    for key, value in raw_meta.items():
        if key not in allowed_keys:
            continue
        if _is_forbidden_key(key, allow_fencing_token=allow_fencing_token):
            continue
        if action.startswith("review.") and key == "edited_fields":
            # Expose only modified field keys, never field values
            if isinstance(value, dict):
                sanitized[key] = [str(k) for k in value]
            elif isinstance(value, list):
                sanitized[key] = [str(item) for item in value if isinstance(item, str)]
            continue
        sanitized[key] = _sanitize_value(value, allow_fencing_token=allow_fencing_token)
    return sanitized


def format_action_summary(
    action: str,
    *,
    document_filename: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Return a readable description distinguishing archival vs deletion and domain events."""
    meta = metadata or {}
    doc_label = f'"{document_filename}"' if document_filename else "document"

    summaries: dict[str, str] = {
        "document.uploaded": f"Uploaded {doc_label}",
        "document.parsed": (
            f"Parsed {doc_label} ({meta['page_count']} pages)"
            if meta.get("page_count") is not None
            else f"Parsed {doc_label}"
        ),
        "document.extracted": (
            f"Extracted fields from {doc_label} ({meta['status']})"
            if meta.get("status")
            else f"Extracted fields from {doc_label}"
        ),
        "document.updated": f"Updated metadata for {doc_label}",
        "document.archived": f"Archived {doc_label} (soft delete; history retained)",
        "document.permanently_deleted": f"Permanently deleted {doc_label}",
        "document.reprocess_enqueued": f"Queued reprocessing for {doc_label}",
        "review.claimed": f"Claimed review task for {doc_label}",
        "review.approve": f"Approved review for {doc_label}",
        "review.reject": f"Rejected review for {doc_label}",
        "workflow.rule_created": (
            f"Created workflow rule ({meta['trigger_event']})"
            if meta.get("trigger_event")
            else "Created workflow rule"
        ),
        "workflow.rule_updated": (
            f"Updated workflow rule ({meta['trigger_event']})"
            if meta.get("trigger_event")
            else "Updated workflow rule"
        ),
        "document_type.created": (
            f'Created document type "{meta["slug"]}"'
            if meta.get("slug")
            else "Created document type"
        ),
        "document_type.updated": (
            f'Updated document type "{meta["slug"]}"'
            if meta.get("slug")
            else "Updated document type"
        ),
        "organization.created": (
            f'Created organization "{meta["name"]}"' if meta.get("name") else "Created organization"
        ),
        "organization.updated": (
            f'Renamed organization from "{meta["old_name"]}" to "{meta["new_name"]}"'
            if meta.get("old_name") and meta.get("new_name")
            else "Updated organization settings"
        ),
        "organization.deactivated": (
            f'Deactivated organization "{meta["name"]}"'
            if meta.get("name")
            else "Deactivated organization"
        ),
        "organization.restored": (
            f'Restored organization "{meta["name"]}"'
            if meta.get("name")
            else "Restored organization"
        ),
        "organization.member_added": (
            f"Added member ({meta['role']})" if meta.get("role") else "Added member"
        ),
        "organization.member_role_updated": (
            f"Changed member role from {meta['old_role']} to {meta['new_role']}"
            if meta.get("old_role") and meta.get("new_role")
            else "Updated member role"
        ),
        "organization.member_removed": "Removed organization member",
        "organization.invite_created": (
            f"Invited {meta['email']} as {meta.get('role', 'member')}"
            if meta.get("email")
            else "Created organization invitation"
        ),
        "organization.invite_revoked": (
            f"Revoked invitation for {meta['email']}"
            if meta.get("email")
            else "Revoked organization invitation"
        ),
        "organization.invite_accepted": (
            f"Accepted organization invitation ({meta['role']})"
            if meta.get("role")
            else "Accepted organization invitation"
        ),
        "rag.search": (
            f"Searched knowledge base ({meta['result_count']} results)"
            if meta.get("result_count") is not None
            else "Searched knowledge base"
        ),
        "rag.conversation_created": "Started knowledge base conversation",
        "rag.conversation_deleted": "Deleted knowledge base conversation",
        "rag.message_submitted": "Asked knowledge base question",
        "rag.access_denied": "Blocked unauthorized conversation access",
        "job.enqueued": (
            f"Enqueued job ({meta['job_type']})" if meta.get("job_type") else "Enqueued job"
        ),
        "job.replayed": "Replayed background job",
        "audit.assistant_queried": (
            f"Queried AI audit assistant ({meta['result_count']} results)"
            if meta.get("result_count") is not None
            else "Queried AI audit assistant"
        ),
    }
    if action in summaries:
        return summaries[action]
    return action.replace(".", " ").replace("_", " ").capitalize()


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_dt(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _try_uuid(raw: str | None) -> UUID | None:
    if not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _visibility_scope_for_role(role: str) -> str:
    if role == OrgRole.ADMIN.value:
        return "all_organization"
    if role == OrgRole.REVIEWER.value:
        return "own_and_documents"
    return "own_only"


class AuditService:
    """Service for recording and querying tenant-scoped audit events."""

    @staticmethod
    async def record(
        session: AsyncSession,
        *,
        organization_id: UUID,
        actor_user_id: UUID | None,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        actor_user: User | None = None,
        actor_name_snapshot: str | None = None,
        actor_email_snapshot: str | None = None,
    ) -> AuditEvent:
        resolved_name = actor_name_snapshot
        resolved_email = actor_email_snapshot
        if actor_user is not None:
            if resolved_name is None:
                resolved_name = actor_user.full_name[:200]
            if resolved_email is None:
                resolved_email = actor_user.email[:320]
        elif actor_user_id is not None and (resolved_name is None or resolved_email is None):
            looked_up = await session.get(User, actor_user_id)
            if looked_up is not None:
                if resolved_name is None:
                    resolved_name = looked_up.full_name[:200]
                if resolved_email is None:
                    resolved_email = looked_up.email[:320]

        event = AuditEvent(
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            actor_name_snapshot=resolved_name,
            actor_email_snapshot=resolved_email,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata_json=metadata or {},
        )
        session.add(event)
        await session.flush()
        return event

    @staticmethod
    async def list_events(
        session: AsyncSession,
        *,
        organization_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEvent]:
        stmt = (
            select(AuditEvent)
            .where(AuditEvent.organization_id == organization_id)
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    def _build_action_clause(action_filter: str) -> Any:
        act = action_filter.strip()
        if "." in act:
            return AuditEvent.action == act
        return AuditEvent.action.ilike(f"{_escape_like(act)}.%", escape="\\")

    @staticmethod
    def _build_filtered_stmt(
        *,
        organization_id: UUID,
        viewer_role: str = OrgRole.ADMIN.value,
        viewer_user_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        actor: str | None = None,
        action: str | None = None,
        actions: Sequence[str] | None = None,
        exclude_actions: Sequence[str] | None = None,
        resource_type: str | None = None,
        document_query: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        q: str | None = None,
    ) -> tuple[Select[AuditEvent, str, str], bool]:
        """Build parameterized, tenant- and RBAC-scoped audit SELECT statement."""
        stmt = (
            select(AuditEvent, User.full_name, User.email)
            .outerjoin(User, User.id == AuditEvent.actor_user_id)
            .where(AuditEvent.organization_id == organization_id)
        )

        # Enforce role visibility strictly at query time
        if viewer_role == OrgRole.VIEWER.value:
            if viewer_user_id is None:
                return stmt, True
            stmt = stmt.where(AuditEvent.actor_user_id == viewer_user_id)
        elif viewer_role == OrgRole.REVIEWER.value:
            org_doc_ids = select(cast(Document.id, String)).where(
                Document.organization_id == organization_id
            )
            org_review_task_ids = select(cast(ReviewTask.id, String)).where(
                ReviewTask.organization_id == organization_id
            )
            reviewer_doc_clause = and_(
                AuditEvent.action.in_(_REVIEWER_VISIBLE_ACTIONS),
                or_(
                    and_(
                        AuditEvent.resource_type == "document",
                        AuditEvent.resource_id.in_(org_doc_ids),
                    ),
                    and_(
                        AuditEvent.resource_type == "review_task",
                        or_(
                            AuditEvent.resource_id.in_(org_review_task_ids),
                            AuditEvent.metadata_json["document_id"].astext.in_(org_doc_ids),
                        ),
                    ),
                ),
            )
            if viewer_user_id is not None:
                stmt = stmt.where(
                    or_(AuditEvent.actor_user_id == viewer_user_id, reviewer_doc_clause)
                )
            else:
                stmt = stmt.where(reviewer_doc_clause)

        if actor_user_id is not None:
            stmt = stmt.where(AuditEvent.actor_user_id == actor_user_id)

        if actor and actor.strip():
            actor_term = actor.strip()
            if actor_term.lower() in {"system", "system worker"}:
                stmt = stmt.where(AuditEvent.actor_user_id.is_(None))
            else:
                actor_pattern = f"%{_escape_like(actor_term)}%"
                stmt = stmt.where(
                    or_(
                        AuditEvent.actor_name_snapshot.ilike(actor_pattern, escape="\\"),
                        AuditEvent.actor_email_snapshot.ilike(actor_pattern, escape="\\"),
                        User.full_name.ilike(actor_pattern, escape="\\"),
                        User.email.ilike(actor_pattern, escape="\\"),
                    )
                )

        normalized_actions = [a.strip() for a in (actions or ()) if a and a.strip()]
        if action and action.strip() and action.strip() not in normalized_actions:
            normalized_actions.append(action.strip())
        if len(normalized_actions) == 1:
            stmt = stmt.where(AuditService._build_action_clause(normalized_actions[0]))
        elif len(normalized_actions) > 1:
            stmt = stmt.where(
                or_(*(AuditService._build_action_clause(a) for a in normalized_actions))
            )

        if exclude_actions:
            excluded_exact = [a.strip() for a in exclude_actions if a and "." in a.strip()]
            excluded_prefix = [a.strip() for a in exclude_actions if a and "." not in a.strip()]
            if excluded_exact:
                stmt = stmt.where(~AuditEvent.action.in_(excluded_exact))
            for pref in excluded_prefix:
                stmt = stmt.where(~AuditEvent.action.ilike(f"{_escape_like(pref)}.%", escape="\\"))

        if resource_type and resource_type.strip():
            stmt = stmt.where(AuditEvent.resource_type == resource_type.strip())

        if document_query and document_query.strip():
            doc_term = f"%{_escape_like(document_query.strip())}%"
            doc_matches = select(cast(Document.id, String)).where(
                Document.organization_id == organization_id,
                or_(
                    Document.original_filename.ilike(doc_term, escape="\\"),
                    Document.title.ilike(doc_term, escape="\\"),
                ),
            )
            task_matches = select(cast(ReviewTask.id, String)).where(
                ReviewTask.organization_id == organization_id,
                cast(ReviewTask.document_id, String).in_(doc_matches),
            )
            stmt = stmt.where(
                or_(
                    AuditEvent.metadata_json["filename"].astext.ilike(doc_term, escape="\\"),
                    and_(
                        AuditEvent.resource_type == "document",
                        AuditEvent.resource_id.in_(doc_matches),
                    ),
                    and_(
                        AuditEvent.resource_type == "review_task",
                        or_(
                            AuditEvent.resource_id.in_(task_matches),
                            AuditEvent.metadata_json["document_id"].astext.in_(doc_matches),
                        ),
                    ),
                )
            )

        dt_from = _normalize_dt(date_from)
        dt_to = _normalize_dt(date_to)
        if dt_from is not None and dt_to is not None and dt_from > dt_to:
            raise BadRequestError("date_from must be earlier than or equal to date_to.")
        if dt_from is not None:
            stmt = stmt.where(AuditEvent.created_at >= dt_from)
        if dt_to is not None:
            stmt = stmt.where(AuditEvent.created_at <= dt_to)

        if q and q.strip():
            term = f"%{_escape_like(q.strip())}%"
            matching_doc_ids = select(cast(Document.id, String)).where(
                Document.organization_id == organization_id,
                or_(
                    Document.original_filename.ilike(term, escape="\\"),
                    Document.title.ilike(term, escape="\\"),
                ),
            )
            matching_task_ids = select(cast(ReviewTask.id, String)).where(
                ReviewTask.organization_id == organization_id,
                cast(ReviewTask.document_id, String).in_(matching_doc_ids),
            )
            stmt = stmt.where(
                or_(
                    AuditEvent.action.ilike(term, escape="\\"),
                    AuditEvent.resource_type.ilike(term, escape="\\"),
                    AuditEvent.resource_id.ilike(term, escape="\\"),
                    AuditEvent.actor_name_snapshot.ilike(term, escape="\\"),
                    AuditEvent.actor_email_snapshot.ilike(term, escape="\\"),
                    User.full_name.ilike(term, escape="\\"),
                    User.email.ilike(term, escape="\\"),
                    AuditEvent.metadata_json["filename"].astext.ilike(term, escape="\\"),
                    AuditEvent.metadata_json["email"].astext.ilike(term, escape="\\"),
                    and_(
                        AuditEvent.resource_type == "document",
                        AuditEvent.resource_id.in_(matching_doc_ids),
                    ),
                    and_(
                        AuditEvent.resource_type == "review_task",
                        or_(
                            AuditEvent.resource_id.in_(matching_task_ids),
                            AuditEvent.metadata_json["document_id"].astext.in_(matching_doc_ids),
                        ),
                    ),
                )
            )

        return stmt, False

    @staticmethod
    async def query_enriched_events(
        session: AsyncSession,
        *,
        organization_id: UUID,
        viewer_role: str = OrgRole.ADMIN.value,
        viewer_user_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        actor: str | None = None,
        action: str | None = None,
        actions: Sequence[str] | None = None,
        exclude_actions: Sequence[str] | None = None,
        resource_type: str | None = None,
        document_query: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        q: str | None = None,
        sort_order: Literal["asc", "desc"] = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AuditEventResponse], int]:
        """Query enriched, redacted audit events with server-side RBAC scoping and filters."""
        await set_tenant_context(session, organization_id)
        stmt, empty = AuditService._build_filtered_stmt(
            organization_id=organization_id,
            viewer_role=viewer_role,
            viewer_user_id=viewer_user_id,
            actor_user_id=actor_user_id,
            actor=actor,
            action=action,
            actions=actions,
            exclude_actions=exclude_actions,
            resource_type=resource_type,
            document_query=document_query,
            date_from=date_from,
            date_to=date_to,
            q=q,
        )
        if empty:
            return [], 0

        count_subq = stmt.with_only_columns(AuditEvent.id).subquery()
        total = int(
            (await session.execute(select(func.count()).select_from(count_subq))).scalar_one()
        )

        order_clauses = (
            (AuditEvent.created_at.asc(), AuditEvent.id.asc())
            if sort_order == "asc"
            else (AuditEvent.created_at.desc(), AuditEvent.id.desc())
        )
        page_rows = (
            await session.execute(stmt.order_by(*order_clauses).limit(limit).offset(offset))
        ).all()

        # Batch-resolve review_task -> document_id and document metadata within org
        review_task_ids: set[UUID] = set()
        direct_doc_ids: set[UUID] = set()
        for ev, _user_name, _user_email in page_rows:
            if ev.resource_type == "document":
                doc_uuid = _try_uuid(ev.resource_id)
                if doc_uuid is not None:
                    direct_doc_ids.add(doc_uuid)
            elif ev.resource_type == "review_task":
                meta_doc_uuid = _try_uuid(
                    ev.metadata_json.get("document_id")
                    if isinstance(ev.metadata_json, dict)
                    else None
                )
                if meta_doc_uuid is not None:
                    direct_doc_ids.add(meta_doc_uuid)
                else:
                    task_uuid = _try_uuid(ev.resource_id)
                    if task_uuid is not None:
                        review_task_ids.add(task_uuid)

        task_to_doc: dict[str, UUID] = {}
        if review_task_ids:
            task_rows = (
                await session.execute(
                    select(ReviewTask.id, ReviewTask.document_id).where(
                        ReviewTask.organization_id == organization_id,
                        ReviewTask.id.in_(review_task_ids),
                    )
                )
            ).all()
            for task_id, doc_id in task_rows:
                task_to_doc[str(task_id)] = doc_id
                direct_doc_ids.add(doc_id)

        docs_by_id: dict[UUID, tuple[str, datetime | None]] = {}
        if direct_doc_ids:
            doc_rows = (
                await session.execute(
                    select(Document.id, Document.original_filename, Document.deleted_at).where(
                        Document.organization_id == organization_id,
                        Document.id.in_(direct_doc_ids),
                    )
                )
            ).all()
            for doc_id, filename, deleted_at in doc_rows:
                docs_by_id[doc_id] = (filename, deleted_at)

        enriched: list[AuditEventResponse] = []
        for ev, user_name, user_email in page_rows:
            resolved_actor_name = (
                ev.actor_name_snapshot
                or user_name
                or ("System Worker" if ev.actor_user_id is None else "Unknown User")
            )
            resolved_actor_email = ev.actor_email_snapshot or user_email

            sanitized_meta = sanitize_audit_metadata(ev.action, ev.metadata_json)

            doc_uuid = None
            if ev.resource_type == "document":
                doc_uuid = _try_uuid(ev.resource_id)
            elif ev.resource_type == "review_task":
                doc_uuid = _try_uuid(
                    ev.metadata_json.get("document_id")
                    if isinstance(ev.metadata_json, dict)
                    else None
                )
                if doc_uuid is None and ev.resource_id is not None:
                    doc_uuid = task_to_doc.get(ev.resource_id)

            doc_filename: str | None = None
            doc_archived = False
            if doc_uuid is not None and doc_uuid in docs_by_id:
                doc_filename, deleted_at = docs_by_id[doc_uuid]
                doc_archived = deleted_at is not None
            elif ev.action == "document.permanently_deleted" and isinstance(
                sanitized_meta.get("filename"), str
            ):
                doc_filename = sanitized_meta["filename"]
                doc_archived = False
            elif ev.action == "document.archived" and isinstance(
                sanitized_meta.get("filename"), str
            ):
                doc_filename = sanitized_meta["filename"]
                doc_archived = True

            summary = format_action_summary(
                ev.action,
                document_filename=doc_filename,
                metadata=sanitized_meta,
            )

            enriched.append(
                AuditEventResponse(
                    id=ev.id,
                    organization_id=ev.organization_id,
                    actor_user_id=ev.actor_user_id,
                    actor_name=resolved_actor_name,
                    actor_email=resolved_actor_email,
                    action=ev.action,
                    summary=summary,
                    resource_type=ev.resource_type,
                    resource_id=ev.resource_id,
                    document_id=doc_uuid,
                    document_filename=doc_filename,
                    document_is_archived=doc_archived,
                    metadata_json=sanitized_meta,
                    created_at=ev.created_at,
                )
            )

        return enriched, total

    @staticmethod
    async def aggregate_event_counts(
        session: AsyncSession,
        *,
        organization_id: UUID,
        viewer_role: str = OrgRole.ADMIN.value,
        viewer_user_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        actor: str | None = None,
        action: str | None = None,
        actions: Sequence[str] | None = None,
        exclude_actions: Sequence[str] | None = None,
        resource_type: str | None = None,
        document_query: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        q: str | None = None,
        max_action_buckets: int = 20,
        max_actor_buckets: int = 10,
    ) -> dict[str, Any]:
        """Compute bounded factual totals, action counts, and top-actor counts under tenant RLS."""
        await set_tenant_context(session, organization_id)
        stmt, empty = AuditService._build_filtered_stmt(
            organization_id=organization_id,
            viewer_role=viewer_role,
            viewer_user_id=viewer_user_id,
            actor_user_id=actor_user_id,
            actor=actor,
            action=action,
            actions=actions,
            exclude_actions=exclude_actions,
            resource_type=resource_type,
            document_query=document_query,
            date_from=date_from,
            date_to=date_to,
            q=q,
        )
        if empty:
            return {"total": 0, "action_counts": [], "top_actors": []}

        fallback_actor_label = case(
            (AuditEvent.actor_user_id.is_(None), literal("System Worker")),
            else_=literal("Unknown User"),
        )
        resolved_actor_name = func.coalesce(
            func.nullif(AuditEvent.actor_name_snapshot, ""),
            func.nullif(User.full_name, ""),
            fallback_actor_label,
        ).label("resolved_actor_name")
        resolved_actor_email = func.coalesce(
            func.nullif(AuditEvent.actor_email_snapshot, ""),
            func.nullif(User.email, ""),
        ).label("resolved_actor_email")

        base_subq = stmt.with_only_columns(
            AuditEvent.id.label("event_id"),
            AuditEvent.action.label("action"),
            AuditEvent.actor_user_id.label("actor_user_id"),
            resolved_actor_name,
            resolved_actor_email,
        ).subquery()

        total = int(
            (await session.execute(select(func.count()).select_from(base_subq))).scalar_one()
        )

        action_rows = (
            await session.execute(
                select(base_subq.c.action, func.count().label("cnt"))
                .group_by(base_subq.c.action)
                .order_by(func.count().desc(), base_subq.c.action.asc())
                .limit(max(1, min(max_action_buckets, 50)))
            )
        ).all()

        actor_rows = (
            await session.execute(
                select(
                    base_subq.c.actor_user_id,
                    base_subq.c.resolved_actor_name,
                    base_subq.c.resolved_actor_email,
                    func.count().label("cnt"),
                )
                .group_by(
                    base_subq.c.actor_user_id,
                    base_subq.c.resolved_actor_name,
                    base_subq.c.resolved_actor_email,
                )
                .order_by(func.count().desc(), base_subq.c.resolved_actor_name.asc())
                .limit(max(1, min(max_actor_buckets, 25)))
            )
        ).all()

        return {
            "total": total,
            "action_counts": [{"action": str(row[0]), "count": int(row[1])} for row in action_rows],
            "top_actors": [
                {
                    "actor_user_id": row[0],
                    "actor_name": (
                        "System Worker"
                        if row[0] is None and not row[1]
                        else (str(row[1]) if row[1] else "Unknown User")
                    ),
                    "actor_email": row[2],
                    "count": int(row[3]),
                }
                for row in actor_rows
            ],
        }

    @staticmethod
    def visibility_scope_for_role(role: str) -> str:
        return _visibility_scope_for_role(role)
