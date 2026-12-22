"""Stage 3 tests: permissive PDF/Office/HTML/OCR parsing and worker parse_document execution."""

import io
import uuid
import zipfile

import pytest
from docx import Document as DocxDocument
from httpx import AsyncClient
from openpyxl import Workbook
from PIL import Image, ImageDraw
from pptx import Presentation
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import set_tenant_context
from app.core.exceptions import UnsupportedMediaTypeError
from app.parsing.pipeline import parse_document_bytes
from app.parsing.worker_handler import handle_parse_document
from app.processing.worker import JobWorker
from app.storage.backend import LocalStorageBackend
from tests.conftest import get_test_settings


class _StubOCR:
    def recognize_image_bytes(self, image_bytes: bytes) -> tuple[str, float | None]:
        _ = image_bytes
        return "INVOICE #9912 Total $420.00", 0.94


def test_parse_office_html_and_scanned_pdf_with_ocr_fallback() -> None:
    # DOCX
    docx = DocxDocument()
    docx.add_paragraph("Contract Agreement Clause 1")
    buf = io.BytesIO()
    docx.save(buf)
    parsed_docx = parse_document_bytes(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        buf.getvalue(),
        enable_ocr=False,
    )
    assert "Contract Agreement Clause 1" in parsed_docx.pages[0].text

    # XLSX
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Item", "Amount"])
    ws.append(["Consulting", "500.00"])
    xbuf = io.BytesIO()
    wb.save(xbuf)
    parsed_xlsx = parse_document_bytes(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        xbuf.getvalue(),
        enable_ocr=False,
    )
    assert "Consulting | 500.00" in parsed_xlsx.pages[0].text

    # PPTX
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    if slide.shapes.title:
        slide.shapes.title.text = "Executive Deck"
    pbuf = io.BytesIO()
    prs.save(pbuf)
    parsed_pptx = parse_document_bytes(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        pbuf.getvalue(),
        enable_ocr=False,
    )
    assert "Executive Deck" in parsed_pptx.pages[0].text

    # HTML strips <script> cleanly
    parsed_html = parse_document_bytes(
        "text/html",
        b"<html><script>alert(1)</script><body><h1>Heading</h1><p>Body text</p></body></html>",
        enable_ocr=False,
    )
    assert "Heading" in parsed_html.pages[0].text
    assert "alert(1)" not in parsed_html.pages[0].text

    # Scanned image PDF triggers pypdfium2 + OCR engine fallback cleanly
    img = Image.new("RGB", (400, 200), color="white")
    ImageDraw.Draw(img).text((20, 40), "SCAN", fill="black")
    pdf_buf = io.BytesIO()
    img.save(pdf_buf, format="PDF")
    parsed_scan = parse_document_bytes(
        "application/pdf",
        pdf_buf.getvalue(),
        ocr_engine=_StubOCR(),
        enable_ocr=True,
    )
    assert parsed_scan.ocr_pages == 1
    assert "INVOICE #9912" in parsed_scan.pages[0].text
    assert parsed_scan.pages[0].ocr_confidence == 0.94


async def test_worker_parse_document_persists_pages_and_enqueues_downstream(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "parse@example.com", "full_name": "Parser", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Parse Org"})).json()["id"]

    # Upload an HTML document for zero-external-model fast deterministic parsing
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "memo.html",
                b"<html><body><h1>Vendor Memo</h1><p>Payment due $250.00</p></body></html>",
                "text/html",
            )
        },
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    storage = LocalStorageBackend(get_test_settings().local_storage_dir)
    worker = JobWorker(
        worker_session_factory,
        worker_id="parse-worker",
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j,
                session_factory=worker_session_factory,
                storage=storage,
                enable_ocr=False,
            )
        },
    )
    processed = await worker.run_once(include_maintenance=False)
    assert processed == 1

    # Verify API returns parsed pages and updated status
    detail = await client.get(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id})
    assert detail.status_code == 200
    assert detail.json()["status"] == "parsed"

    pages_res = await client.get(
        f"/api/v1/documents/{doc_id}/pages", headers={"X-Organization-Id": org_id}
    )
    assert pages_res.status_code == 200
    pages = pages_res.json()
    assert len(pages) == 1
    assert "Payment due $250.00" in pages[0]["extracted_text"]

    # Downstream classify_extract and index_document jobs queued cleanly
    async with admin_session_factory() as db:
        job_types = (
            (
                await db.execute(
                    text(
                        "SELECT job_type FROM public.processing_jobs "
                        "WHERE document_id = :d ORDER BY job_type"
                    ),
                    {"d": uuid.UUID(doc_id)},
                )
            )
            .scalars()
            .all()
        )
        assert list(job_types) == ["classify_extract", "index_document", "parse_document"]


def test_parse_ooxml_rejects_archive_bomb_and_traversal() -> None:
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
        zf.writestr("xl/sharedStrings.xml", b"0" * (4 * 1024 * 1024))

    with pytest.raises(UnsupportedMediaTypeError):
        parse_document_bytes(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            bomb.getvalue(),
            enable_ocr=False,
        )

    trav = io.BytesIO()
    with zipfile.ZipFile(trav, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("ppt/presentation.xml", "<p/>")
        zf.writestr("../escape.txt", "bad")

    with pytest.raises(UnsupportedMediaTypeError):
        parse_document_bytes(
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            trav.getvalue(),
            enable_ocr=False,
        )


async def test_corrupt_pdf_enters_dead_letter_after_one_attempt(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Corrupt PDFs fail deterministically via NonRetryableJobError in 1 attempt."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "corrupt-pdf@example.com",
            "full_name": "Corrupt PDF",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Corrupt PDF Org"})).json()[
        "id"
    ]

    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("corrupt.pdf", b"%PDF-1.4\n%%not-a-valid-pdf-stream", "application/pdf")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    storage = LocalStorageBackend(get_test_settings().local_storage_dir)
    worker = JobWorker(
        worker_session_factory,
        worker_id="corrupt-pdf-worker",
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j,
                session_factory=worker_session_factory,
                storage=storage,
                enable_ocr=False,
            )
        },
    )
    assert await worker.run_once(include_maintenance=False) == 1

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        job_row = (
            await db.execute(
                text(
                    "SELECT status::text, attempts, max_attempts FROM public.processing_jobs "
                    "WHERE document_id = :d AND job_type = 'parse_document'"
                ),
                {"d": doc_id},
            )
        ).one()
        assert job_row == ("dead", 1, 5)
        doc_row = (
            await db.execute(
                text("SELECT status::text, last_error FROM public.documents WHERE id = :d"),
                {"d": doc_id},
            )
        ).one()
        assert doc_row[0] == "failed"
        assert doc_row[1] is not None


def test_pdf_page_limit_extracted_chars_cap_and_image_pixel_tiff_bounds() -> None:
    """Parser rejects PDF page and image pixel/frame limits while supporting multi-frame TIFF."""
    from pypdf import PdfWriter

    # 1. PDF exceeding max_pdf_pages is rejected permanently
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    pdf_buf = io.BytesIO()
    writer.write(pdf_buf)
    with pytest.raises(UnsupportedMediaTypeError, match="page count"):
        parse_document_bytes(
            "application/pdf",
            pdf_buf.getvalue(),
            enable_ocr=False,
            max_pdf_pages=2,
        )

    # 2. Maximum extracted characters bound truncates large text cleanly
    parsed_txt = parse_document_bytes(
        "text/plain",
        b"A" * 5000,
        enable_ocr=False,
        max_extracted_chars=500,
    )
    assert parsed_txt.total_chars <= 500

    # 3. Image exceeding pixel bound rejects before OCR
    big_img = Image.new("RGB", (400, 400), color="white")
    img_buf = io.BytesIO()
    big_img.save(img_buf, format="PNG")
    with pytest.raises(UnsupportedMediaTypeError, match="exceed"):
        parse_document_bytes(
            "image/png",
            img_buf.getvalue(),
            ocr_engine=_StubOCR(),
            enable_ocr=True,
            max_image_pixels=10_000,
        )

    # 4. Multi-frame TIFF extracts bounded frames cleanly and rejects frame counts > limit
    f1 = Image.new("RGB", (100, 100), color="white")
    f2 = Image.new("RGB", (100, 100), color="gray")
    f3 = Image.new("RGB", (100, 100), color="black")
    tiff_buf = io.BytesIO()
    f1.save(tiff_buf, format="TIFF", save_all=True, append_images=[f2, f3])
    parsed_tiff = parse_document_bytes(
        "image/tiff",
        tiff_buf.getvalue(),
        ocr_engine=_StubOCR(),
        enable_ocr=True,
        max_tiff_frames=5,
    )
    assert len(parsed_tiff.pages) == 3
    assert all("INVOICE #9912" in p.text for p in parsed_tiff.pages)

    with pytest.raises(UnsupportedMediaTypeError, match="frame count"):
        parse_document_bytes(
            "image/tiff",
            tiff_buf.getvalue(),
            ocr_engine=_StubOCR(),
            enable_ocr=False,
            max_tiff_frames=2,
        )


def test_oversized_pdf_page_rejected_before_pdfium_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized PDF pages fail PermanentParseError before pg.render() allocates a bitmap."""
    from typing import Any

    import pypdfium2 as pdfium  # type: ignore[import-untyped]
    from pypdf import PdfWriter

    from app.parsing.pipeline import PermanentParseError

    writer = PdfWriter()
    # Page with zero selectable text whose projected raster size exceeds test bounds
    writer.add_blank_page(width=2000, height=2000)
    pdf_buf = io.BytesIO()
    writer.write(pdf_buf)

    render_called = False

    def _forbidden_render(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal render_called
        render_called = True
        raise AssertionError("pg.render() should never be called on oversized page")

    monkeypatch.setattr(pdfium.PdfPage, "render", _forbidden_render)

    with pytest.raises(PermanentParseError, match="exceed safe limit") as exc_info:
        parse_document_bytes(
            "application/pdf",
            pdf_buf.getvalue(),
            ocr_engine=_StubOCR(),
            enable_ocr=True,
            render_scale=1.5,
            max_image_pixels=2_000_000,
            max_image_dimension=2500,
        )

    assert exc_info.value.code == "image_limit_exceeded"
    assert render_called is False
