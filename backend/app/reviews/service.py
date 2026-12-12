"""HITL review queue service: claim, field correction, deterministic re-validation, decision."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.models import User
from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableEntityError
from app.documents.models import Document, DocumentPage, DocumentStatus
from app.extraction.models import DocumentType, ExtractedField, ValidationResult
from app.extraction.validation_engine import (
    evaluate_validation_rules,
    normalize_field_value,
    validate_field_updates_against_schema,
)
from app.reviews.models import ReviewDecision, ReviewTask
from app.workflows.service import WorkflowService


class ReviewService:
    """Manages HITL review tasks, atomic reviewer decisions, and validation refresh."""

    @staticmethod
    async def list_tasks(
        db: AsyncSession,
        *,
        organization_id: UUID,
        status_filter: str | None = None,
        assigned_to_user_id: UUID | None = None,
        limit: int = 50,
    ) -> list[tuple[ReviewTask, str | None, str | None]]:
        stmt = (
            select(ReviewTask, Document.title, Document.document_type_slug)
            .join(Document, Document.id == ReviewTask.document_id)
            .where(
                ReviewTask.organization_id == organization_id,
                Document.deleted_at.is_(None),
            )
        )
        if status_filter:
            stmt = stmt.where(ReviewTask.status == status_filter)
        if assigned_to_user_id is not None:
            stmt = stmt.where(ReviewTask.assigned_to_user_id == assigned_to_user_id)
        stmt = stmt.order_by(desc(ReviewTask.priority), ReviewTask.created_at.asc()).limit(limit)
        rows = (await db.execute(stmt)).all()
        return [(r[0], r[1], r[2]) for r in rows]

    @staticmethod
    async def get_workspace(
        db: AsyncSession, *, organization_id: UUID, task_id: UUID
    ) -> tuple[
        ReviewTask,
        Document,
        list[DocumentPage],
        list[ExtractedField],
        list[ValidationResult],
        list[ReviewDecision],
    ]:
        task = (
            await db.execute(
                select(ReviewTask).where(
                    ReviewTask.id == task_id, ReviewTask.organization_id == organization_id
                )
            )
        ).scalar_one_or_none()
        if task is None:
            raise NotFoundError("Review task not found.")

        doc = (
            await db.execute(
                select(Document).where(
                    Document.id == task.document_id,
                    Document.organization_id == organization_id,
                    Document.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            raise NotFoundError("Associated document not found or has been archived.")

        pages = list(
            (
                await db.execute(
                    select(DocumentPage)
                    .where(
                        DocumentPage.document_id == doc.id,
                        DocumentPage.organization_id == organization_id,
                        DocumentPage.version_number == task.version_number,
                    )
                    .order_by(DocumentPage.page_number.asc())
                )
            )
            .scalars()
            .all()
        )
        fields = list(
            (
                await db.execute(
                    select(ExtractedField)
                    .where(
                        ExtractedField.document_id == doc.id,
                        ExtractedField.organization_id == organization_id,
                        ExtractedField.version_number == task.version_number,
                    )
                    .order_by(ExtractedField.field_key.asc())
                )
            )
            .scalars()
            .all()
        )
        validations = list(
            (
                await db.execute(
                    select(ValidationResult)
                    .where(
                        ValidationResult.document_id == doc.id,
                        ValidationResult.organization_id == organization_id,
                        ValidationResult.version_number == task.version_number,
                    )
                    .order_by(ValidationResult.rule_key.asc())
                )
            )
            .scalars()
            .all()
        )
        decisions = list(
            (
                await db.execute(
                    select(ReviewDecision)
                    .where(
                        ReviewDecision.review_task_id == task.id,
                        ReviewDecision.organization_id == organization_id,
                    )
                    .order_by(desc(ReviewDecision.created_at))
                )
            )
            .scalars()
            .all()
        )
        return task, doc, pages, fields, validations, decisions

    @staticmethod
    async def claim_task(
        db: AsyncSession, *, organization_id: UUID, actor: User, task_id: UUID
    ) -> ReviewTask:
        task = (
            await db.execute(
                select(ReviewTask)
                .where(ReviewTask.id == task_id, ReviewTask.organization_id == organization_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if task is None:
            raise NotFoundError("Review task not found.")
        if task.status in {"approved", "rejected", "cancelled"}:
            raise ConflictError("Review task is already completed.")

        doc = (
            await db.execute(
                select(Document).where(
                    Document.id == task.document_id,
                    Document.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        if doc is None or doc.deleted_at is not None:
            raise ConflictError("Cannot claim review task for an archived document.")

        task.assigned_to_user_id = actor.id
        task.status = "in_progress"
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="review.claimed",
            resource_type="review_task",
            resource_id=str(task.id),
            metadata={"document_id": str(task.document_id)},
        )
        await db.commit()
        return task

    @staticmethod
    async def submit_decision(
        db: AsyncSession,
        *,
        organization_id: UUID,
        actor: User,
        task_id: UUID,
        decision: str,
        comment: str,
        field_updates: dict[str, str | None],
        settings: Settings | None = None,
    ) -> tuple[ReviewTask, ReviewDecision]:
        task = (
            await db.execute(
                select(ReviewTask)
                .where(ReviewTask.id == task_id, ReviewTask.organization_id == organization_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if task is None:
            raise NotFoundError("Review task not found.")
        if task.status in {"approved", "rejected", "cancelled"}:
            raise ConflictError("Review task is already finalized.")

        doc = (
            await db.execute(
                select(Document).where(
                    Document.id == task.document_id, Document.organization_id == organization_id
                )
            )
        ).scalar_one_or_none()
        if doc is None or doc.deleted_at is not None:
            raise ConflictError("Cannot submit review decision for an archived document.")

        fields = list(
            (
                await db.execute(
                    select(ExtractedField).where(
                        ExtractedField.document_id == doc.id,
                        ExtractedField.organization_id == organization_id,
                        ExtractedField.version_number == task.version_number,
                    )
                )
            )
            .scalars()
            .all()
        )
        by_key = {f.field_key: f for f in fields}

        dt: DocumentType | None = None
        if doc.document_type_slug:
            dt = (
                await db.execute(
                    select(DocumentType).where(
                        DocumentType.organization_id == organization_id,
                        DocumentType.slug == doc.document_type_slug,
                    )
                )
            ).scalar_one_or_none()

        field_specs: dict[str, dict[str, Any]] = {}
        if dt is not None:
            for spec in dt.field_schema:
                if isinstance(spec, dict) and spec.get("key"):
                    field_specs[str(spec["key"])] = dict(spec)
        for f in fields:
            if f.field_key not in field_specs:
                field_specs[f.field_key] = {
                    "key": f.field_key,
                    "label": f.field_label,
                    "type": f.field_type,
                    "required": False,
                }

        proposed_values: dict[str, str | None] = {f.field_key: f.raw_value for f in fields}
        for key, new_val in field_updates.items():
            proposed_values[key] = new_val
            if key not in field_specs:
                field_specs[key] = {
                    "key": key,
                    "label": key.replace("_", " ").title(),
                    "type": "string",
                    "required": False,
                }

        edited_keys = set(field_updates.keys())
        schema_errors = validate_field_updates_against_schema(
            proposed_values=proposed_values,
            edited_keys=edited_keys,
            field_specs=field_specs,
            enforce_required=decision in {"approve", "correct"},
        )
        if schema_errors:
            raise UnprocessableEntityError("; ".join(schema_errors))

        outcomes = (
            evaluate_validation_rules(
                field_values=proposed_values,
                rules=dt.validation_rules,
            )
            if dt is not None
            else []
        )
        if decision in {"approve", "correct"}:
            blocking_failures = [
                o for o in outcomes if not o.passed and o.severity.lower() == "error"
            ]
            if blocking_failures:
                details = "; ".join(f"{o.rule_label}: {o.message}" for o in blocking_failures)
                raise UnprocessableEntityError(
                    f"Cannot approve document with failing validation rules: {details}"
                )

        now = datetime.now(UTC)
        diffs: dict[str, Any] = {}

        for key, new_val in field_updates.items():
            spec = field_specs.get(key, {})
            field_row = by_key.get(key)
            if field_row is None:
                field_row = ExtractedField(
                    organization_id=organization_id,
                    document_id=doc.id,
                    version_number=task.version_number,
                    field_key=key,
                    field_label=str(spec.get("label") or key.replace("_", " ").title()),
                    field_type=str(spec.get("type") or "string"),
                    raw_value=None,
                    raw_confidence=0.0,
                )
                db.add(field_row)
                fields.append(field_row)
                by_key[key] = field_row

            old_val = field_row.raw_value
            if old_val != new_val:
                diffs[key] = {"before": old_val, "after": new_val}
                field_row.raw_value = new_val
                field_row.normalized_value = normalize_field_value(new_val, field_row.field_type)
            field_row.is_verified = True
            field_row.verified_by_user_id = actor.id
            field_row.verified_at = now

        if decision in {"approve", "correct"}:
            for f in fields:
                f.is_verified = True
                f.verified_by_user_id = actor.id
                f.verified_at = now

        # Persist freshly recalculated validation outcomes after schema & rule validation
        if dt is not None:
            await db.execute(
                delete(ValidationResult).where(
                    ValidationResult.document_id == doc.id,
                    ValidationResult.organization_id == organization_id,
                    ValidationResult.version_number == task.version_number,
                )
            )
            for o in outcomes:
                db.add(
                    ValidationResult(
                        organization_id=organization_id,
                        document_id=doc.id,
                        version_number=task.version_number,
                        rule_key=o.rule_key,
                        rule_label=o.rule_label,
                        severity=o.severity,
                        passed=o.passed,
                        message=o.message,
                        field_keys=o.field_keys,
                    )
                )

        if decision == "reject":
            task.status = "rejected"
            doc.status = DocumentStatus.REJECTED
        else:
            task.status = "approved"
            doc.status = DocumentStatus.APPROVED

        task.completed_by_user_id = actor.id
        task.completed_at = now

        rec = ReviewDecision(
            organization_id=organization_id,
            review_task_id=task.id,
            document_id=doc.id,
            actor_user_id=actor.id,
            decision=decision,
            comment=comment.strip(),
            field_diffs=diffs,
        )
        db.add(rec)
        await db.flush()

        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action=f"review.{decision}",
            resource_type="review_task",
            resource_id=str(task.id),
            metadata={"document_id": str(doc.id), "edited_fields": list(diffs.keys())},
        )
        await WorkflowService.dispatch_event(
            db,
            organization_id=organization_id,
            trigger_event="review.completed",
            document=doc,
            event_data={
                "decision": decision,
                "status": doc.status.value,
                "document_type_slug": doc.document_type_slug,
            },
            settings=settings or get_settings(),
        )
        await db.commit()
        return task, rec
