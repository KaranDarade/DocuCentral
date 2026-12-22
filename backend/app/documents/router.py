"""Document ingestion, listing, detail, download, and reprocessing API routes."""

from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MessageResponse
from app.core.config import Settings, get_settings
from app.core.database import set_tenant_context
from app.core.dependencies import (
    OrgContext,
    get_db,
    require_permission,
    require_permission_detached,
)
from app.documents.models import DocumentStatus
from app.documents.schemas import (
    DocumentDetailResponse,
    DocumentListResponse,
    DocumentPageResponse,
    DocumentReprocessRequest,
    DocumentResponse,
    DocumentUpdateRequest,
    DocumentVersionResponse,
)
from app.documents.service import DocumentService
from app.organizations.permissions import Permission
from app.processing.schemas import JobResponse
from app.storage.backend import get_storage_backend

router = APIRouter(prefix="/documents", tags=["documents"])


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    q: str | None = Query(default=None, max_length=200),
    doc_status: DocumentStatus | None = Query(default=None, alias="status"),
    document_type_slug: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> DocumentListResponse:
    items, total = await DocumentService.list_documents(
        db,
        organization_id=ctx.organization.id,
        q=q,
        status=doc_status,
        document_type_slug=document_type_slug,
        limit=limit,
        offset=offset,
    )
    return DocumentListResponse(
        items=[DocumentResponse.model_validate(d) for d in items],
        total=total,
    )


@router.post("", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_WRITE)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> DocumentResponse:
    doc, _ = await DocumentService.upload_document(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        upload_file=file,
        settings=settings,
        title=title,
    )
    return DocumentResponse.model_validate(doc)


@router.get("/{document_id}", response_model=DocumentDetailResponse)
async def get_document(
    document_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> DocumentDetailResponse:
    doc, versions = await DocumentService.get_document_detail(
        db, organization_id=ctx.organization.id, document_id=document_id
    )
    base = DocumentResponse.model_validate(doc).model_dump()
    return DocumentDetailResponse(
        **base,
        versions=[DocumentVersionResponse.model_validate(v) for v in versions],
    )


@router.patch("/{document_id}", response_model=DocumentResponse)
async def update_document(
    document_id: UUID,
    payload: DocumentUpdateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_WRITE)),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    doc = await DocumentService.update_document(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        document_id=document_id,
        title=payload.title,
        tags=payload.tags,
        document_type_slug=payload.document_type_slug,
    )
    return DocumentResponse.model_validate(doc)


@router.delete("/{document_id}", response_model=MessageResponse)
async def delete_document(
    document_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_WRITE)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    await DocumentService.delete_document(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        document_id=document_id,
    )
    return MessageResponse(message="Document archived.")


@router.get("/{document_id}/pages", response_model=list[DocumentPageResponse])
async def list_document_pages(
    document_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.DOCUMENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentPageResponse]:
    pages = await DocumentService.get_document_pages(
        db, organization_id=ctx.organization.id, document_id=document_id
    )
    return [DocumentPageResponse.model_validate(p) for p in pages]


@router.get("/{document_id}/download")
async def download_document(
    document_id: UUID,
    request: Request,
    inline: bool = Query(default=False),
    version: int | None = Query(default=None, ge=1),
    ctx: OrgContext = Depends(require_permission_detached(Permission.DOCUMENTS_READ)),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    session_factory = request.app.state.db.session_factory
    async with session_factory() as db:
        await set_tenant_context(db, ctx.organization.id)
        doc, ver = await DocumentService.get_download_target(
            db,
            organization_id=ctx.organization.id,
            document_id=document_id,
            version_number=version,
        )
        storage_key = ver.storage_key
        mime_type = ver.mime_type
        original_filename = doc.original_filename
        await db.commit()

    storage = get_storage_backend(settings)
    stream = await storage.prepare_stream(storage_key)

    inline_allowed = inline and mime_type in {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
        "text/plain",
    }
    disp = "inline" if inline_allowed else "attachment"
    encoded_name = quote(original_filename, safe="")
    headers = {
        "Content-Disposition": f"{disp}; filename*=UTF-8''{encoded_name}",
        "Content-Security-Policy": (
            "sandbox; default-src 'none'; frame-ancestors 'self'; img-src 'self'; object-src 'self'"
        ),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN" if inline_allowed else "DENY",
    }
    return StreamingResponse(stream, media_type=mime_type, headers=headers)


@router.post("/{document_id}/reprocess", response_model=JobResponse | None, status_code=202)
async def reprocess_document(
    document_id: UUID,
    payload: DocumentReprocessRequest,
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_REPROCESS)),
    db: AsyncSession = Depends(get_db),
) -> JobResponse | None:
    job = await DocumentService.enqueue_reprocess(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        document_id=document_id,
        job_type=payload.job_type,
    )
    return JobResponse.model_validate(job) if job is not None else None
