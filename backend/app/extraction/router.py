"""API routes for document types, extracted fields, validation results, and AI runs."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.core.dependencies import OrgContext, get_db, require_permission
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.documents.models import Document
from app.extraction.defaults import DEFAULT_DOCUMENT_TYPES, ensure_default_document_types
from app.extraction.models import AIRun, DocumentType, ExtractedField, ValidationResult
from app.extraction.schemas import (
    AIRunResponse,
    DocumentExtractionResponse,
    DocumentTypeCreateRequest,
    DocumentTypeResponse,
    DocumentTypeUpdateRequest,
    ExtractedFieldResponse,
    ValidationResultResponse,
)
from app.organizations.permissions import Permission

router = APIRouter(tags=["extraction"])


@router.get("/document-types", response_model=list[DocumentTypeResponse])
async def list_document_types(
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentTypeResponse]:
    await ensure_default_document_types(db, ctx.organization.id)
    rows = (
        (
            await db.execute(
                select(DocumentType)
                .where(DocumentType.organization_id == ctx.organization.id)
                .order_by(DocumentType.slug.asc())
            )
        )
        .scalars()
        .all()
    )
    out = [DocumentTypeResponse.model_validate(r) for r in rows]
    await db.commit()
    return out


@router.post(
    "/document-types",
    response_model=DocumentTypeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_document_type(
    payload: DocumentTypeCreateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
) -> DocumentTypeResponse:
    existing = (
        await db.execute(
            select(DocumentType).where(
                DocumentType.organization_id == ctx.organization.id,
                DocumentType.slug == payload.slug,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("Document type slug already exists.")

    dt = DocumentType(
        organization_id=ctx.organization.id,
        slug=payload.slug,
        name=payload.name.strip(),
        description=payload.description.strip(),
        field_schema=payload.field_schema,
        validation_rules=payload.validation_rules,
    )
    db.add(dt)
    await db.flush()
    await AuditService.record(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=ctx.user.id,
        action="document_type.created",
        resource_type="document_type",
        resource_id=str(dt.id),
        metadata={"slug": dt.slug},
    )
    await db.commit()
    return DocumentTypeResponse.model_validate(dt)


_BUILTIN_DOC_TYPE_SLUGS = frozenset(str(item["slug"]) for item in DEFAULT_DOCUMENT_TYPES)


@router.patch("/document-types/{type_id}", response_model=DocumentTypeResponse)
async def update_document_type(
    type_id: UUID,
    payload: DocumentTypeUpdateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
) -> DocumentTypeResponse:
    dt = (
        await db.execute(
            select(DocumentType).where(
                DocumentType.id == type_id,
                DocumentType.organization_id == ctx.organization.id,
            )
        )
    ).scalar_one_or_none()
    if dt is None:
        raise NotFoundError("Document type not found.")
    if dt.slug in _BUILTIN_DOC_TYPE_SLUGS:
        raise ForbiddenError(f"Built-in document type '{dt.slug}' cannot be modified.")

    if payload.name is not None:
        dt.name = payload.name.strip()
    if payload.description is not None:
        dt.description = payload.description.strip()
    if payload.field_schema is not None:
        dt.field_schema = payload.field_schema
    if payload.validation_rules is not None:
        dt.validation_rules = payload.validation_rules
    if payload.is_active is not None:
        dt.is_active = payload.is_active

    await AuditService.record(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=ctx.user.id,
        action="document_type.updated",
        resource_type="document_type",
        resource_id=str(dt.id),
        metadata={"slug": dt.slug, "is_active": dt.is_active},
    )
    await db.commit()
    return DocumentTypeResponse.model_validate(dt)


@router.get("/documents/{document_id}/extraction", response_model=DocumentExtractionResponse)
async def get_document_extraction(
    document_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> DocumentExtractionResponse:
    doc = (
        await db.execute(
            select(Document).where(
                Document.id == document_id,
                Document.organization_id == ctx.organization.id,
                Document.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if doc is None:
        raise NotFoundError("Document not found.")

    fields = (
        (
            await db.execute(
                select(ExtractedField)
                .where(
                    ExtractedField.document_id == doc.id,
                    ExtractedField.organization_id == ctx.organization.id,
                    ExtractedField.version_number == doc.current_version,
                )
                .order_by(ExtractedField.field_key.asc())
            )
        )
        .scalars()
        .all()
    )
    validations = (
        (
            await db.execute(
                select(ValidationResult)
                .where(
                    ValidationResult.document_id == doc.id,
                    ValidationResult.organization_id == ctx.organization.id,
                    ValidationResult.version_number == doc.current_version,
                )
                .order_by(ValidationResult.rule_key.asc())
            )
        )
        .scalars()
        .all()
    )
    return DocumentExtractionResponse(
        document_id=doc.id,
        document_type_slug=doc.document_type_slug,
        status=doc.status.value,
        fields=[ExtractedFieldResponse.model_validate(f) for f in fields],
        validations=[ValidationResultResponse.model_validate(v) for v in validations],
    )


@router.get("/ai/runs", response_model=list[AIRunResponse])
async def list_ai_runs(
    limit: int = Query(default=50, ge=1, le=200),
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[AIRunResponse]:
    runs = (
        (
            await db.execute(
                select(AIRun)
                .where(AIRun.organization_id == ctx.organization.id)
                .order_by(desc(AIRun.created_at))
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [AIRunResponse.model_validate(r) for r in runs]
