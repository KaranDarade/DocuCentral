"""Streaming page-by-page parser across PDF, images, Office OOXML, and UTF-8 text."""

import io
import re
from html.parser import HTMLParser
from typing import Any

from PIL import Image
from pypdf import PdfReader

from app.parsing.models import ParsedDocument, ParsedPage
from app.parsing.ocr import OCREngine, get_ocr_engine


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        if tag.lower() in {"script", "style"}:
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"}:
            self._skip = False
        if tag.lower() in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip and data:
            self._chunks.append(data)

    def text(self) -> str:
        raw = "".join(self._chunks)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def _parse_pdf(
    data: bytes,
    *,
    ocr_engine: OCREngine,
    ocr_char_threshold: int,
    render_scale: float,
    enable_ocr: bool,
) -> list[ParsedPage]:
    reader = PdfReader(io.BytesIO(data))
    pages: list[ParsedPage] = []

    plumber_pdf: Any = None
    pdfium_doc: Any = None

    try:
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            box = page.mediabox
            width = int(float(box.width)) if box else None
            height = int(float(box.height)) if box else None
            ocr_used = False
            ocr_conf: float | None = None

            if len(text) < ocr_char_threshold:
                if plumber_pdf is None:
                    import pdfplumber

                    plumber_pdf = pdfplumber.open(io.BytesIO(data))
                if idx - 1 < len(plumber_pdf.pages):
                    alt_text = (plumber_pdf.pages[idx - 1].extract_text() or "").strip()
                    if len(alt_text) > len(text):
                        text = alt_text

            if enable_ocr and len(text) < ocr_char_threshold:
                if pdfium_doc is None:
                    import pypdfium2 as pdfium  # type: ignore[import-untyped]

                    pdfium_doc = pdfium.PdfDocument(data)
                if idx - 1 < len(pdfium_doc):
                    pg = pdfium_doc[idx - 1]
                    bitmap = pg.render(scale=render_scale)
                    pil_img = bitmap.to_pil()
                    buf = io.BytesIO()
                    pil_img.save(buf, format="PNG")
                    width, height = pil_img.size
                    bitmap.close()
                    pg.close()

                    ocr_text, ocr_conf = ocr_engine.recognize_image_bytes(buf.getvalue())
                    if len(ocr_text.strip()) > len(text):
                        text = ocr_text.strip()
                        ocr_used = True

            pages.append(
                ParsedPage(
                    page_number=idx,
                    text=text,
                    ocr_used=ocr_used,
                    ocr_confidence=ocr_conf,
                    width=width,
                    height=height,
                )
            )
    finally:
        if plumber_pdf is not None:
            plumber_pdf.close()
        if pdfium_doc is not None:
            pdfium_doc.close()

    return pages


def _parse_image(data: bytes, *, ocr_engine: OCREngine, enable_ocr: bool) -> list[ParsedPage]:
    with Image.open(io.BytesIO(data)) as img:
        width, height = img.size
    text, conf = ocr_engine.recognize_image_bytes(data) if enable_ocr else ("", None)
    return [
        ParsedPage(
            page_number=1,
            text=text,
            ocr_used=bool(text),
            ocr_confidence=conf,
            width=width,
            height=height,
        )
    ]


def _parse_docx(data: bytes) -> list[ParsedPage]:
    from docx import Document as DocxDocument

    from app.documents.mime import validate_ooxml_archive

    stream = io.BytesIO(data)
    validate_ooxml_archive(stream, ext=".docx")
    stream.seek(0)
    doc = DocxDocument(stream)
    parts: list[str] = []
    for p in doc.paragraphs:
        if p.text.strip():
            parts.append(p.text.strip())
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    full_text = "\n".join(parts).strip()
    return _split_text_to_pages(full_text)


def _parse_xlsx(data: bytes) -> list[ParsedPage]:
    from openpyxl import load_workbook  # type: ignore[import-untyped]

    from app.documents.mime import validate_ooxml_archive

    stream = io.BytesIO(data)
    validate_ooxml_archive(stream, ext=".xlsx")
    stream.seek(0)
    wb = load_workbook(stream, read_only=True, data_only=True)
    pages: list[ParsedPage] = []
    try:
        for idx, sheet in enumerate(wb.worksheets, start=1):
            lines: list[str] = [f"# Sheet: {sheet.title}"]
            for row in sheet.iter_rows(values_only=True):
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    lines.append(" | ".join(vals))
            pages.append(ParsedPage(page_number=idx, text="\n".join(lines).strip()))
    finally:
        wb.close()
    return pages or [ParsedPage(page_number=1, text="")]


def _parse_pptx(data: bytes) -> list[ParsedPage]:
    from pptx import Presentation

    from app.documents.mime import validate_ooxml_archive

    stream = io.BytesIO(data)
    validate_ooxml_archive(stream, ext=".pptx")
    stream.seek(0)
    prs = Presentation(stream)
    pages: list[ParsedPage] = []
    for idx, slide in enumerate(prs.slides, start=1):
        lines: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    lines.append(txt)
            if getattr(shape, "has_table", False) and shape.table:
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        lines.append(" | ".join(cells))
        pages.append(ParsedPage(page_number=idx, text="\n".join(lines).strip()))
    return pages or [ParsedPage(page_number=1, text="")]


def _split_text_to_pages(text: str, *, chars_per_page: int = 4000) -> list[ParsedPage]:
    if not text:
        return [ParsedPage(page_number=1, text="")]
    pages: list[ParsedPage] = []
    pos = 0
    page_num = 1
    while pos < len(text):
        end = min(len(text), pos + chars_per_page)
        if end < len(text):
            nl = text.rfind("\n", pos, end)
            if nl > pos + chars_per_page // 2:
                end = nl + 1
        chunk = text[pos:end].strip()
        pages.append(ParsedPage(page_number=page_num, text=chunk))
        pos = end
        page_num += 1
    return pages


def parse_document_bytes(
    mime_type: str,
    data: bytes,
    *,
    ocr_engine: OCREngine | None = None,
    ocr_char_threshold: int = 40,
    render_scale: float = 1.5,
    enable_ocr: bool = True,
) -> ParsedDocument:
    """Parse supported document MIME types page-by-page under strict memory control."""
    engine = ocr_engine or get_ocr_engine()
    if mime_type == "application/pdf":
        pages = _parse_pdf(
            data,
            ocr_engine=engine,
            ocr_char_threshold=ocr_char_threshold,
            render_scale=render_scale,
            enable_ocr=enable_ocr,
        )
    elif mime_type.startswith("image/"):
        pages = _parse_image(data, ocr_engine=engine, enable_ocr=enable_ocr)
    elif mime_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        pages = _parse_docx(data)
    elif mime_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
        pages = _parse_xlsx(data)
    elif mime_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        pages = _parse_pptx(data)
    elif mime_type == "text/html":
        extractor = _HTMLTextExtractor()
        extractor.feed(data.decode("utf-8", errors="replace"))
        pages = _split_text_to_pages(extractor.text())
    else:
        raw_text = data.decode("utf-8", errors="replace").strip()
        pages = _split_text_to_pages(raw_text)

    total_chars = sum(len(p.text) for p in pages)
    ocr_pages = sum(1 for p in pages if p.ocr_used)
    return ParsedDocument(
        pages=pages,
        total_chars=total_chars,
        ocr_pages=ocr_pages,
        metadata={"mime_type": mime_type, "page_count": len(pages), "ocr_pages": ocr_pages},
    )
