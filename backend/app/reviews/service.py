"""HITL review queue service: claim, field correction, deterministic re-validation, decision."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.models import User
from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError
from app.documents.models import Document, DocumentPage, DocumentStatus
from app.extraction.models import DocumentType, ExtractedField, ValidationResult
from app.extraction.validation_engine import evaluate_validation_rules, normalize_field_value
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
            .where(ReviewTask.organization_id == organization_id)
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
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            raise NotFoundError("Associated document not found.")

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
        if task.status in {"approved", "rejected"}:
            raise ConflictError("Review task is already completed.")

        task.assigned_to_user_id = actor.id
        task.status = "in_progress"
        await AuditService.record(
            db,
            organization_id=organization_id,
            actor_user_id=actor.id,
            action="review.claimed",
            resource_type="review_task",
            resource_id=str(task.id),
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
        if task.status in {"approved", "rejected"}:
            raise ConflictError("Review task is already finalized.")

        doc = (
            await db.execute(
                select(Document).where(
                    Document.id == task.document_id, Document.organization_id == organization_id
                )
            )
        ).scalar_one()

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
        now = datetime.now(UTC)
        diffs: dict[str, Any] = {}

        for key, new_val in field_updates.items():
            f = by_key.get(key)
            if f is None:
                f = ExtractedField(
                    organization_id=organization_id,
                    document_id=doc.id,
                    version_number=task.version_number,
                    field_key=key,
                    field_label=key.replace("_", " ").title(),
                    field_type="string",
                    raw_value=None,
                    raw_confidence=0.0,
                )
                db.add(f)
                fields.append(f)
                by_key[key] = f

            old_val = f.raw_value
            if old_val != new_val:
                diffs[key] = {"before": old_val, "after": new_val}
                f.raw_value = new_val
                f.normalized_value = normalize_field_value(new_val, f.field_type)
            f.is_verified = True
            f.verified_by_user_id = actor.id
            f.verified_at = now

        if decision in {"approve", "correct"}:
            for f in fields:
                f.is_verified = True
                f.verified_by_user_id = actor.id
                f.verified_at = now

        # Re-run deterministic validation rules after edits
        if doc.document_type_slug:
            dt = (
                await db.execute(
                    select(DocumentType).where(
                        DocumentType.organization_id == organization_id,
                        DocumentType.slug == doc.document_type_slug,
                    )
                )
            ).scalar_one_or_none()
            if dt is not None:
                await db.execute(
                    delete(ValidationResult).where(
                        ValidationResult.document_id == doc.id,
                        ValidationResult.organization_id == organization_id,
                        ValidationResult.version_number == task.version_number,
                    )
                )
                outcomes = evaluate_validation_rules(
                    field_values={f.field_key: f.raw_value for f in fields},
                    rules=dt.validation_rules,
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
