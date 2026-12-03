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
