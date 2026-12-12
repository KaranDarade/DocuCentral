"""Evaluation service (70/30 split + HITL harvest + calibration) and AI Ops telemetry routes."""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers import AIProvider, get_ai_provider
from app.core.config import Settings, get_settings
from app.core.dependencies import OrgContext, get_db, require_permission
from app.core.exceptions import NotFoundError
from app.documents.models import Document, DocumentPage, DocumentStatus
from app.eval.metrics import (
    apply_temperature,
    compute_ece_and_brier,
    compute_field_f1,
    deterministic_split,
    fit_temperature_scaler,
    normalize_compare,
)
from app.eval.models import EvalDataset, EvalExample, EvalRun
from app.extraction.models import AIRun, ExtractedField
from app.organizations.permissions import Permission
from app.processing.repository import JobRepository

router = APIRouter(tags=["eval", "ai-ops"])


class EvalDatasetCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    document_type_slug: str | None = Field(default=None, max_length=100)
    description: str = ""


class EvalExampleCreateRequest(BaseModel):
    input_text: str = Field(min_length=1, max_length=24000)
    expected_type_slug: str = Field(min_length=1, max_length=100)
    expected_fields: dict[str, str | None] = Field(default_factory=dict)
    sample_key: str | None = None


class EvalDatasetResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    document_type_slug: str | None
    description: str
    created_at: datetime


class EvalExampleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    dataset_id: UUID
    split: str
    expected_type_slug: str
    expected_fields: dict[str, str | None]
    created_at: datetime


class EvalRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    dataset_id: UUID
    provider: str
    model_name: str
    calibration_count: int
    holdout_count: int
    classification_accuracy: float
    field_exact_f1: float
    raw_ece: float
    calibrated_ece: float
    raw_brier: float
    calibrated_brier: float
    calibration_params: dict[str, object]
    created_at: datetime


class AIOpsSummaryResponse(BaseModel):
    total_ai_runs: int
    avg_latency_ms: float
    total_prompt_tokens: int
    total_completion_tokens: int
    jobs: dict[str, int]
    latest_eval_run: EvalRunResponse | None


async def run_dataset_evaluation(
    db: AsyncSession,
    *,
    organization_id: UUID,
    dataset_id: UUID,
    ai_provider: AIProvider,
) -> EvalRun:
    ds = (
        await db.execute(
            select(EvalDataset).where(
                EvalDataset.id == dataset_id, EvalDataset.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    if ds is None:
        raise NotFoundError("Evaluation dataset not found.")

    examples = list(
        (
            await db.execute(
                select(EvalExample).where(
                    EvalExample.dataset_id == ds.id,
                    EvalExample.organization_id == organization_id,
                )
            )
        )
        .scalars()
        .all()
    )

    cal_examples = [e for e in examples if e.split == "calibration"]
    holdout_examples = [e for e in examples if e.split == "holdout"]
    # Fallback cleanly if user uploaded < 4 items and none landed in holdout/cal
    if not cal_examples:
        cal_examples = examples
    if not holdout_examples:
        holdout_examples = examples

    async def _eval_example(
        ex: EvalExample,
    ) -> tuple[bool, float, dict[str, str | None], list[float], list[int]]:
        cls_res = await ai_provider.generate_json(
            system_prompt="Classify document into document_type_slug and confidence.",
            user_prompt=ex.input_text[:12000],
        )
        pred_slug = str(cls_res.data.get("document_type_slug", "general_document"))
        cls_ok = pred_slug == ex.expected_type_slug

        ext_res = await ai_provider.generate_json(
            system_prompt=f"Extract fields for '{ex.expected_type_slug}'.",
            user_prompt=ex.input_text[:12000],
        )
        raw_items = ext_res.data.get("fields", [])
        pred_map: dict[str, str | None] = {}
        probs: list[float] = []
        outs: list[int] = []

        conf_by_key: dict[str, float] = {}
        if isinstance(raw_items, list):
            for it in raw_items:
                if isinstance(it, dict) and it.get("field_key"):
                    k = str(it["field_key"])
                    pred_map[k] = str(it["value"]) if it.get("value") is not None else None
                    conf_by_key[k] = float(it.get("confidence", 0.5))

        for k, exp_v in ex.expected_fields.items():
            p = conf_by_key.get(k, 0.5)
            correct = int(normalize_compare(pred_map.get(k)) == normalize_compare(exp_v))
            probs.append(p)
            outs.append(correct)

        f1 = compute_field_f1(pred_map, ex.expected_fields)
        return cls_ok, f1, pred_map, probs, outs

    cal_probs: list[float] = []
    cal_outcomes: list[int] = []
    for ex in cal_examples:
        _, _, _, probs, outs = await _eval_example(ex)
        cal_probs.extend(probs)
        cal_outcomes.extend(outs)

    temperature = fit_temperature_scaler(cal_probs, cal_outcomes)

    hold_cls_correct = 0
    hold_f1s: list[float] = []
    hold_raw_probs: list[float] = []
    hold_cal_probs: list[float] = []
    hold_outcomes: list[int] = []

    for ex in holdout_examples:
        cls_ok, f1, _, probs, outs = await _eval_example(ex)
        if cls_ok:
            hold_cls_correct += 1
        hold_f1s.append(f1)
        hold_raw_probs.extend(probs)
        hold_cal_probs.extend(apply_temperature(p, temperature) for p in probs)
        hold_outcomes.extend(outs)

    raw_ece, raw_brier = compute_ece_and_brier(hold_raw_probs, hold_outcomes)
    cal_ece, cal_brier = compute_ece_and_brier(hold_cal_probs, hold_outcomes)
    cls_acc = round(hold_cls_correct / len(holdout_examples), 4) if holdout_examples else 0.0
    avg_f1 = round(sum(hold_f1s) / len(hold_f1s), 4) if hold_f1s else 0.0

    run = EvalRun(
        organization_id=organization_id,
        dataset_id=ds.id,
        provider=ai_provider.provider_name,
        model_name=ai_provider.model_name,
        calibration_count=len(cal_examples),
        holdout_count=len(holdout_examples),
        classification_accuracy=cls_acc,
        field_exact_f1=avg_f1,
        raw_ece=raw_ece,
        calibrated_ece=cal_ece,
        raw_brier=raw_brier,
        calibrated_brier=cal_brier,
        calibration_params={"temperature": temperature},
        details_json={"total_examples": len(examples)},
    )
    db.add(run)
    await db.commit()
    return run


@router.get("/eval/datasets", response_model=list[EvalDatasetResponse])
async def list_eval_datasets(
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[EvalDatasetResponse]:
    rows = (
        (
            await db.execute(
                select(EvalDataset)
                .where(EvalDataset.organization_id == ctx.organization.id)
                .order_by(desc(EvalDataset.created_at))
            )
        )
        .scalars()
        .all()
    )
    return [EvalDatasetResponse.model_validate(r) for r in rows]


@router.post(
    "/eval/datasets", response_model=EvalDatasetResponse, status_code=status.HTTP_201_CREATED
)
async def create_eval_dataset(
    payload: EvalDatasetCreateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
) -> EvalDatasetResponse:
    ds = EvalDataset(
        organization_id=ctx.organization.id,
        name=payload.name.strip(),
        document_type_slug=payload.document_type_slug,
        description=payload.description.strip(),
    )
    db.add(ds)
    await db.commit()
    return EvalDatasetResponse.model_validate(ds)


@router.post(
    "/eval/datasets/{dataset_id}/examples",
    response_model=EvalExampleResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_eval_example(
    dataset_id: UUID,
    payload: EvalExampleCreateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_WRITE)),
    db: AsyncSession = Depends(get_db),
) -> EvalExampleResponse:
    ds = (
        await db.execute(
            select(EvalDataset).where(
                EvalDataset.id == dataset_id, EvalDataset.organization_id == ctx.organization.id
            )
        )
    ).scalar_one_or_none()
    if ds is None:
        raise NotFoundError("Evaluation dataset not found.")

    split = deterministic_split(payload.sample_key or payload.input_text[:200])
    ex = EvalExample(
        organization_id=ctx.organization.id,
        dataset_id=ds.id,
        split=split,
        input_text=payload.input_text,
        expected_type_slug=payload.expected_type_slug,
        expected_fields=payload.expected_fields,
    )
    db.add(ex)
    await db.commit()
    return EvalExampleResponse.model_validate(ex)


@router.post("/eval/datasets/{dataset_id}/sync-from-reviews", response_model=dict[str, int])
async def sync_eval_from_reviews(
    dataset_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    ds = (
        await db.execute(
            select(EvalDataset).where(
                EvalDataset.id == dataset_id, EvalDataset.organization_id == ctx.organization.id
            )
        )
    ).scalar_one_or_none()
    if ds is None:
        raise NotFoundError("Evaluation dataset not found.")

    docs = (
        (
            await db.execute(
                select(Document).where(
                    Document.organization_id == ctx.organization.id,
                    Document.status == DocumentStatus.APPROVED,
                    Document.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    added = 0
    for d in docs:
        exists = (
            await db.execute(
                select(EvalExample.id).where(
                    EvalExample.dataset_id == ds.id, EvalExample.document_id == d.id
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        pages = (
            (
                await db.execute(
                    select(DocumentPage)
                    .where(
                        DocumentPage.document_id == d.id,
                        DocumentPage.version_number == d.current_version,
                    )
                    .order_by(DocumentPage.page_number.asc())
                )
            )
            .scalars()
            .all()
        )
        fields = (
            (
                await db.execute(
                    select(ExtractedField).where(
                        ExtractedField.document_id == d.id,
                        ExtractedField.version_number == d.current_version,
                        ExtractedField.is_verified.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not pages or not fields:
            continue
        db.add(
            EvalExample(
                organization_id=ctx.organization.id,
                dataset_id=ds.id,
                document_id=d.id,
                split=deterministic_split(str(d.id)),
                input_text="\n".join(p.extracted_text for p in pages)[:16000],
                expected_type_slug=d.document_type_slug or "general_document",
                expected_fields={f.field_key: f.raw_value for f in fields},
            )
        )
        added += 1
    await db.commit()
    return {"added": added}


@router.post("/eval/datasets/{dataset_id}/run", response_model=EvalRunResponse)
async def execute_eval_run(
    dataset_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_REPROCESS)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> EvalRunResponse:
    run = await run_dataset_evaluation(
        db,
        organization_id=ctx.organization.id,
        dataset_id=dataset_id,
        ai_provider=get_ai_provider(settings),
    )
    return EvalRunResponse.model_validate(run)


@router.get("/eval/runs", response_model=list[EvalRunResponse])
async def list_eval_runs(
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[EvalRunResponse]:
    runs = (
        (
            await db.execute(
                select(EvalRun)
                .where(EvalRun.organization_id == ctx.organization.id)
                .order_by(desc(EvalRun.created_at))
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    return [EvalRunResponse.model_validate(r) for r in runs]


@router.get("/ai-ops/summary", response_model=AIOpsSummaryResponse)
async def get_ai_ops_summary(
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> AIOpsSummaryResponse:
    agg: Any = (
        await db.execute(
            select(
                func.count(AIRun.id),
                func.coalesce(func.avg(AIRun.latency_ms), 0.0),
                func.coalesce(func.sum(AIRun.prompt_tokens), 0),
                func.coalesce(func.sum(AIRun.completion_tokens), 0),
            ).where(AIRun.organization_id == ctx.organization.id)
        )
    ).one()
    jobs_health = await JobRepository.get_health(db, ctx.organization.id)
    latest_eval = (
        await db.execute(
            select(EvalRun)
            .where(EvalRun.organization_id == ctx.organization.id)
            .order_by(desc(EvalRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    return AIOpsSummaryResponse(
        total_ai_runs=int(agg[0]),
        avg_latency_ms=round(float(agg[1]), 2),
        total_prompt_tokens=int(agg[2]),
        total_completion_tokens=int(agg[3]),
        jobs=jobs_health,
        latest_eval_run=EvalRunResponse.model_validate(latest_eval) if latest_eval else None,
    )
