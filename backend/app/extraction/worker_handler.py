"""Worker handler for AI classification, extraction, validation, and HITL routing."""

import asyncio
import json

import structlog
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import AIProvider
from app.audit.service import AuditService
from app.core.config import Settings
from app.core.database import set_tenant_context
from app.documents.models import Document, DocumentPage, DocumentStatus
from app.eval.metrics import apply_temperature
from app.eval.models import EvalRun
from app.extraction.defaults import ensure_default_document_types
from app.extraction.models import AIRun, DocumentType, ExtractedField, ValidationResult
from app.extraction.validation_engine import evaluate_validation_rules, normalize_field_value
from app.organizations.lifecycle import (
    acquire_execution_lease,
    release_execution_lease,
    verify_org_active_for_commit,
)
from app.processing.worker import ClaimedJob, NonRetryableJobError
from app.reviews.models import ReviewTask
from app.workflows.service import WorkflowService

logger = structlog.get_logger("docucentral.worker.extract")


def _locate_quote_page(quote: str | None, pages: list[DocumentPage]) -> int | None:
    if not quote or not pages:
        return pages[0].page_number if pages else None
    needle = quote.strip().lower()[:60]
    for p in pages:
        if needle and needle in p.extracted_text.lower():
            return p.page_number
    return pages[0].page_number


_QUALITATIVE_CONFIDENCE: dict[str, float] = {
    "high": 0.9,
    "medium": 0.65,
    "moderate": 0.65,
    "low": 0.35,
}


def _parse_confidence(raw: object, *, default: float = 0.5) -> float:
    """Coerce numeric, percentage, or qualitative LLM confidence labels into [0.0, 1.0]."""
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        val = float(raw)
        if 1.0 < val <= 100.0:
            val /= 100.0
        return min(1.0, max(0.0, val))
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in _QUALITATIVE_CONFIDENCE:
            return _QUALITATIVE_CONFIDENCE[cleaned]
        has_pct = cleaned.endswith("%")
        num_str = cleaned[:-1].strip() if has_pct else cleaned
        try:
            val = float(num_str)
        except ValueError:
            return default
        if has_pct or (1.0 < val <= 100.0):
            val /= 100.0
        return min(1.0, max(0.0, val))
    return default


async def handle_classify_extract(
    job: ClaimedJob,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    ai_provider: AIProvider,
    settings: Settings,
) -> None:
    """Classify document, extract structured fields, validate deterministically, route to review."""
    lease_id = None
    async with session_factory() as db:
        lease_id, _ = await acquire_execution_lease(
            db,
            organization_id=job.organization_id,
            expected_generation=job.org_lifecycle_generation,
            kind="worker_external",
            holder_id=f"extract:{job.id}",
            ttl_seconds=settings.org_execution_lease_ttl_seconds,
        )
        doc = (
            await db.execute(
                select(Document).where(
                    Document.id == job.document_id,
                    Document.organization_id == job.organization_id,
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            await db.rollback()
            await release_execution_lease(
                session_factory, organization_id=job.organization_id, lease_id=lease_id
            )
            raise NonRetryableJobError("Target document missing.")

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
        await ensure_default_document_types(db, job.organization_id)
        doc_types = list(
            (
                await db.execute(
                    select(DocumentType).where(
                        DocumentType.organization_id == job.organization_id,
                        DocumentType.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        await db.commit()

    full_text = "\n\n".join(f"[Page {p.page_number}]\n{p.extracted_text}" for p in pages)
    truncated_text = full_text[:24000]
    type_by_slug = {dt.slug: dt for dt in doc_types}
    slug_list = ", ".join(sorted(type_by_slug.keys()))

    try:
        # 1. Classification
        cls_res = await ai_provider.generate_json(
            system_prompt=(
                f"Classify the document into one of these slugs: [{slug_list}]. "
                "Return JSON with document_type_slug, confidence (0-1), rationale."
            ),
            user_prompt=truncated_text,
        )
        chosen_slug = str(cls_res.data.get("document_type_slug", "general_document")).strip()
        if chosen_slug not in type_by_slug:
            chosen_slug = (
                "general_document" if "general_document" in type_by_slug else doc_types[0].slug
            )
        chosen_type = type_by_slug[chosen_slug]

        # 2. Structured Extraction
        schema_desc = json.dumps(chosen_type.field_schema)
        ext_res = await ai_provider.generate_json(
            system_prompt=(
                f"Extract structured fields for document type '{chosen_slug}'. "
                f"Target schema: {schema_desc}. "
                "Return JSON {'fields': [{'field_key', 'value', 'confidence', 'source_quote'}]}."
            ),
            user_prompt=truncated_text,
        )

        # Map extracted fields + ensure schema coverage
        raw_items = ext_res.data.get("fields", [])
        extracted_by_key: dict[str, dict[str, object]] = {}
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, dict) and item.get("field_key"):
                    extracted_by_key[str(item["field_key"])] = item

        schema_specs = {
            str(s["key"]): s for s in chosen_type.field_schema if isinstance(s, dict) and "key" in s
        }
        ordered_keys = list(schema_specs.keys()) + [
            k for k in extracted_by_key if k not in schema_specs
        ]

        async with session_factory() as db:
            await verify_org_active_for_commit(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
            )
            await set_tenant_context(db, job.organization_id)
            doc = (
                await db.execute(
                    select(Document).where(
                        Document.id == job.document_id,
                        Document.organization_id == job.organization_id,
                    )
                )
            ).scalar_one_or_none()
            if doc is None:
                return

            db.add(
                AIRun(
                    organization_id=doc.organization_id,
                    document_id=doc.id,
                    version_number=job.document_ver,
                    task_type="classify",
                    provider=cls_res.provider,
                    model_name=cls_res.model,
                    status="completed",
                    prompt_tokens=cls_res.prompt_tokens,
                    completion_tokens=cls_res.completion_tokens,
                    latency_ms=cls_res.latency_ms,
                    raw_response_json=cls_res.data,
                )
            )
            db.add(
                AIRun(
                    organization_id=doc.organization_id,
                    document_id=doc.id,
                    version_number=job.document_ver,
                    task_type="extract",
                    provider=ext_res.provider,
                    model_name=ext_res.model,
                    status="completed",
                    prompt_tokens=ext_res.prompt_tokens,
                    completion_tokens=ext_res.completion_tokens,
                    latency_ms=ext_res.latency_ms,
                    raw_response_json=ext_res.data,
                )
            )

            await db.execute(
                delete(ExtractedField).where(
                    ExtractedField.document_id == doc.id,
                    ExtractedField.organization_id == doc.organization_id,
                    ExtractedField.version_number == job.document_ver,
                )
            )
            await db.execute(
                delete(ValidationResult).where(
                    ValidationResult.document_id == doc.id,
                    ValidationResult.organization_id == doc.organization_id,
                    ValidationResult.version_number == job.document_ver,
                )
            )

            latest_eval = (
                await db.execute(
                    select(EvalRun)
                    .where(EvalRun.organization_id == doc.organization_id)
                    .order_by(desc(EvalRun.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            fitted_temperature: float | None = None
            if (
                latest_eval is not None
                and latest_eval.calibration_count > 0
                and isinstance(latest_eval.calibration_params, dict)
            ):
                raw_temp = latest_eval.calibration_params.get("temperature")
                if isinstance(raw_temp, (int, float)) and raw_temp > 0:
                    fitted_temperature = float(raw_temp)

            field_values: dict[str, str | None] = {}
            low_confidence = False
            cls_conf = _parse_confidence(cls_res.data.get("confidence"), default=0.5)
            effective_cls_conf = (
                apply_temperature(cls_conf, fitted_temperature)
                if fitted_temperature is not None
                else cls_conf
            )
            if effective_cls_conf < settings.extraction_review_confidence_threshold:
                low_confidence = True

            for key in ordered_keys:
                spec = schema_specs.get(key, {})
                item = extracted_by_key.get(key, {})
                raw_val_obj = item.get("value")
                raw_val = str(raw_val_obj).strip() if raw_val_obj is not None else None
                conf_default = 0.0 if raw_val is None else 0.7
                raw_conf = _parse_confidence(
                    item.get("confidence", conf_default), default=conf_default
                )
                cal_conf = (
                    round(apply_temperature(raw_conf, fitted_temperature), 4)
                    if fitted_temperature is not None
                    else None
                )
                quote_obj = item.get("source_quote")
                quote = str(quote_obj) if quote_obj is not None else None
                ftype = str(spec.get("type", "string"))
                flabel = str(spec.get("label", key.replace("_", " ").title()))

                effective_conf = cal_conf if cal_conf is not None else raw_conf
                if (
                    raw_val is not None
                    and effective_conf < settings.extraction_review_confidence_threshold
                ):
                    low_confidence = True

                field_values[key] = raw_val
                db.add(
                    ExtractedField(
                        organization_id=doc.organization_id,
                        document_id=doc.id,
                        version_number=job.document_ver,
                        field_key=key,
                        field_label=flabel,
                        field_type=ftype,
                        raw_value=raw_val,
                        normalized_value=normalize_field_value(raw_val, ftype),
                        raw_confidence=raw_conf,
                        calibrated_confidence=cal_conf,
                        source_page=_locate_quote_page(quote, pages),
                        source_quote=quote,
                    )
                )

            outcomes = evaluate_validation_rules(
                field_values=field_values, rules=chosen_type.validation_rules
            )
            has_validation_error = False
            reasons: list[str] = []
            for o in outcomes:
                db.add(
                    ValidationResult(
                        organization_id=doc.organization_id,
                        document_id=doc.id,
                        version_number=job.document_ver,
                        rule_key=o.rule_key,
                        rule_label=o.rule_label,
                        severity=o.severity,
                        passed=o.passed,
                        message=o.message,
                        field_keys=o.field_keys,
                    )
                )
                if not o.passed and o.severity == "error":
                    has_validation_error = True
                    reasons.append(o.message)

            if low_confidence:
                thresh = settings.extraction_review_confidence_threshold
                reasons.append(f"Confidence below threshold ({thresh:.2f}).")

            doc.document_type_slug = chosen_slug
            if has_validation_error or low_confidence:
                doc.status = DocumentStatus.NEEDS_REVIEW
                existing_open = (
                    await db.execute(
                        select(ReviewTask).where(
                            ReviewTask.organization_id == doc.organization_id,
                            ReviewTask.document_id == doc.id,
                            ReviewTask.version_number == job.document_ver,
                            ReviewTask.status.in_(["pending", "in_progress"]),
                        )
                    )
                ).scalar_one_or_none()
                if existing_open is None:
                    db.add(
                        ReviewTask(
                            organization_id=doc.organization_id,
                            document_id=doc.id,
                            version_number=job.document_ver,
                            status="pending",
                            priority=10 if has_validation_error else 5,
                            reason="; ".join(reasons)[:1000] or "Manual review requested.",
                        )
                    )
            else:
                doc.status = DocumentStatus.VALIDATED

            ev_data = {
                "document_type_slug": chosen_slug,
                "status": doc.status.value,
                "has_validation_error": has_validation_error,
            }
            await WorkflowService.dispatch_event(
                db,
                organization_id=doc.organization_id,
                trigger_event="document.extracted",
                document=doc,
                event_data=ev_data,
                settings=settings,
            )
            if has_validation_error:
                await WorkflowService.dispatch_event(
                    db,
                    organization_id=doc.organization_id,
                    trigger_event="validation.failed",
                    document=doc,
                    event_data=ev_data,
                    settings=settings,
                )

            await AuditService.record(
                db,
                organization_id=doc.organization_id,
                actor_user_id=None,
                action="document.extracted",
                resource_type="document",
                resource_id=str(doc.id),
                metadata=ev_data,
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
        "document_classified_and_extracted",
        document_id=str(job.document_id),
        document_type=chosen_slug,
        needs_review=has_validation_error or low_confidence,
    )
