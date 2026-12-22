"""Streaming page-by-page parser across PDF, images, Office OOXML, and UTF-8 text."""

import contextlib
import io
import math
import re
import warnings
from collections.abc import Iterator
from html.parser import HTMLParser
from typing import Any

from PIL import Image, ImageSequence, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError, PyPdfError

from app.core.exceptions import UnsupportedMediaTypeError
from app.parsing.models import ParsedDocument, ParsedPage
from app.parsing.ocr import MAX_IMAGE_DIMENSION, MAX_IMAGE_PIXELS, OCREngine, get_ocr_engine

MAX_PDF_PAGES = 200
MAX_EXTRACTED_CHARS = 2_000_000
MAX_TIFF_FRAMES = 50
MAX_XLSX_ROWS = 50_000

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


class PermanentParseError(UnsupportedMediaTypeError):
    """Deterministic parse or resource-limit failure that must not be retried."""


@contextlib.contextmanager
def _strict_image_open(data: bytes) -> Iterator[Image.Image]:
    """Open an image while promoting Pillow DecompressionBombWarning to an error."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            with Image.open(io.BytesIO(data)) as img:
                yield img
        except (
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
            UnidentifiedImageError,
            OSError,
            ValueError,
        ) as exc:
            raise PermanentParseError(
                f"Image exceeds safety bounds or is corrupt: {exc}",
                code="invalid_or_oversized_image",
            ) from exc


def _validate_image_bounds(
    width: int,
    height: int,
    *,
    max_pixels: int,
    max_dimension: int,
) -> None:
    if (
        width <= 0
        or height <= 0
        or width > max_dimension
        or height > max_dimension
        or (width * height) > max_pixels
    ):
        raise PermanentParseError(
            f"Image dimensions ({width}x{height}) exceed safe limit "
            f"(max_pixels={max_pixels}, max_dimension={max_dimension}).",
            code="image_limit_exceeded",
        )


def _cap_text(text: str, remaining_chars: int) -> tuple[str, int]:
    if remaining_chars <= 0:
        return "", 0
    if len(text) <= remaining_chars:
        return text, remaining_chars - len(text)
    return text[:remaining_chars], 0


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
    max_pdf_pages: int = MAX_PDF_PAGES,
    max_extracted_chars: int = MAX_EXTRACTED_CHARS,
    max_image_pixels: int = MAX_IMAGE_PIXELS,
    max_image_dimension: int = MAX_IMAGE_DIMENSION,
) -> list[ParsedPage]:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and reader.decrypt("") == 0:
            raise PermanentParseError(
                "Encrypted PDF document cannot be parsed.",
                code="encrypted_pdf",
            )
        num_pages = len(reader.pages)
    except PermanentParseError:
        raise
    except (PdfReadError, PyPdfError, ValueError, EOFError, OSError) as exc:
        raise PermanentParseError(
            f"Corrupt or unreadable PDF document: {exc}",
            code="corrupt_pdf",
        ) from exc

    if num_pages > max_pdf_pages:
        raise PermanentParseError(
            f"PDF page count ({num_pages}) exceeds maximum allowed ({max_pdf_pages}).",
            code="pdf_page_limit_exceeded",
        )

    pages: list[ParsedPage] = []
    remaining_chars = max(0, max_extracted_chars)
    plumber_pdf: Any = None
    pdfium_doc: Any = None

    try:
        for idx, page in enumerate(reader.pages, start=1):
            if remaining_chars <= 0:
                break
            try:
                text = (page.extract_text() or "").strip()
                box = page.mediabox
                width = int(float(box.width)) if box else None
                height = int(float(box.height)) if box else None
            except (PyPdfError, ValueError, TypeError, KeyError, IndexError) as exc:
                raise PermanentParseError(
                    f"Corrupt PDF page {idx}: {exc}",
                    code="corrupt_pdf",
                ) from exc

            ocr_used = False
            ocr_conf: float | None = None

            if len(text) < ocr_char_threshold:
                try:
                    if plumber_pdf is None:
                        import pdfplumber

                        plumber_pdf = pdfplumber.open(io.BytesIO(data))
                    if idx - 1 < len(plumber_pdf.pages):
                        alt_text = (plumber_pdf.pages[idx - 1].extract_text() or "").strip()
                        if len(alt_text) > len(text):
                            text = alt_text
                except Exception as exc:
                    raise PermanentParseError(
                        f"Corrupt PDF layout on page {idx}: {exc}",
                        code="corrupt_pdf",
                    ) from exc

            if enable_ocr and len(text) < ocr_char_threshold:
                try:
                    if pdfium_doc is None:
                        import pypdfium2 as pdfium  # type: ignore[import-untyped]

                        pdfium_doc = pdfium.PdfDocument(data)
                    if idx - 1 < len(pdfium_doc):
                        pg = pdfium_doc[idx - 1]
                        try:
                            if not math.isfinite(render_scale) or render_scale <= 0:
                                raise PermanentParseError(
                                    "Invalid PDF render scale.",
                                    code="image_limit_exceeded",
                                )
                            pts_w, pts_h = pg.get_size()
                            if (
                                not math.isfinite(float(pts_w))
                                or not math.isfinite(float(pts_h))
                                or float(pts_w) <= 0
                                or float(pts_h) <= 0
                            ):
                                raise PermanentParseError(
                                    f"Invalid PDF page {idx} dimensions ({pts_w}x{pts_h}).",
                                    code="image_limit_exceeded",
                                )
                            projected_width = max(1, math.ceil(float(pts_w) * render_scale))
                            projected_height = max(1, math.ceil(float(pts_h) * render_scale))
                            _validate_image_bounds(
                                projected_width,
                                projected_height,
                                max_pixels=max_image_pixels,
                                max_dimension=max_image_dimension,
                            )

                            bitmap = pg.render(scale=render_scale)
                            try:
                                with bitmap.to_pil() as pil_img:
                                    width, height = pil_img.size
                                    _validate_image_bounds(
                                        width,
                                        height,
                                        max_pixels=max_image_pixels,
                                        max_dimension=max_image_dimension,
                                    )
                                    buf = io.BytesIO()
                                    pil_img.save(buf, format="PNG")
                                    png_bytes = buf.getvalue()
                                    buf.close()
                            finally:
                                bitmap.close()
                        finally:
                            pg.close()

                        ocr_text, ocr_conf = ocr_engine.recognize_image_bytes(png_bytes)
                        if len(ocr_text.strip()) > len(text):
                            text = ocr_text.strip()
                            ocr_used = True
                except PermanentParseError:
                    raise
                except Exception as exc:
                    raise PermanentParseError(
                        f"Failed to render PDF page {idx}: {exc}",
                        code="corrupt_pdf",
                    ) from exc

            text, remaining_chars = _cap_text(text, remaining_chars)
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
            with contextlib.suppress(Exception):
                plumber_pdf.close()
        if pdfium_doc is not None:
            with contextlib.suppress(Exception):
                pdfium_doc.close()

    return pages


def _parse_image(
    data: bytes,
    *,
    ocr_engine: OCREngine,
    enable_ocr: bool,
    max_image_pixels: int = MAX_IMAGE_PIXELS,
    max_image_dimension: int = MAX_IMAGE_DIMENSION,
    max_tiff_frames: int = MAX_TIFF_FRAMES,
    max_extracted_chars: int = MAX_EXTRACTED_CHARS,
) -> list[ParsedPage]:
    pages: list[ParsedPage] = []
    remaining_chars = max(0, max_extracted_chars)

    with _strict_image_open(data) as img:
        n_frames = int(getattr(img, "n_frames", 1) or 1)
        if n_frames > max_tiff_frames:
            raise PermanentParseError(
                f"Image frame count ({n_frames}) exceeds maximum allowed ({max_tiff_frames}).",
                code="image_frame_limit_exceeded",
            )
        for frame_idx, frame in enumerate(ImageSequence.Iterator(img), start=1):
            if frame_idx > max_tiff_frames:
                raise PermanentParseError(
                    f"Image frame count exceeds maximum allowed ({max_tiff_frames}).",
                    code="image_frame_limit_exceeded",
                )
            width, height = frame.size
            _validate_image_bounds(
                width,
                height,
                max_pixels=max_image_pixels,
                max_dimension=max_image_dimension,
            )
            text = ""
            conf: float | None = None
            if enable_ocr and remaining_chars > 0:
                if n_frames == 1 and frame_idx == 1:
                    frame_bytes = data
                else:
                    buf = io.BytesIO()
                    rgb_frame = frame.convert("RGB")
                    try:
                        rgb_frame.save(buf, format="PNG")
                    finally:
                        rgb_frame.close()
                    frame_bytes = buf.getvalue()
                    buf.close()
                try:
                    text, conf = ocr_engine.recognize_image_bytes(frame_bytes)
                except (
                    Image.DecompressionBombError,
                    Image.DecompressionBombWarning,
                    UnidentifiedImageError,
                ) as exc:
                    raise PermanentParseError(
                        f"Image frame {frame_idx} failed safety validation: {exc}",
                        code="invalid_or_oversized_image",
                    ) from exc
                text, remaining_chars = _cap_text(text.strip(), remaining_chars)

            pages.append(
                ParsedPage(
                    page_number=frame_idx,
                    text=text,
                    ocr_used=bool(text),
                    ocr_confidence=conf,
                    width=width,
                    height=height,
                )
            )
    return pages


def _parse_docx(data: bytes, *, max_extracted_chars: int = MAX_EXTRACTED_CHARS) -> list[ParsedPage]:
    from docx import Document as DocxDocument

    from app.documents.mime import validate_ooxml_archive

    stream = io.BytesIO(data)
    validate_ooxml_archive(stream, ext=".docx")
    stream.seek(0)
    doc = DocxDocument(stream)
    parts: list[str] = []
    acc = 0
    for p in doc.paragraphs:
        txt = p.text.strip()
        if txt:
            clipped, rem = _cap_text(txt, max_extracted_chars - acc)
            if clipped:
                parts.append(clipped)
                acc += len(clipped) + 1
            if rem == 0 or acc >= max_extracted_chars:
                break
    if acc < max_extracted_chars:
        for tbl in doc.tables:
            for row in tbl.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    line = " | ".join(cells)
                    clipped, rem = _cap_text(line, max_extracted_chars - acc)
                    if clipped:
                        parts.append(clipped)
                        acc += len(clipped) + 1
                    if rem == 0 or acc >= max_extracted_chars:
                        break
            if acc >= max_extracted_chars:
                break
    full_text = "\n".join(parts).strip()[:max_extracted_chars]
    return _split_text_to_pages(full_text, max_extracted_chars=max_extracted_chars)


def _parse_xlsx(
    data: bytes,
    *,
    max_extracted_chars: int = MAX_EXTRACTED_CHARS,
    max_rows: int = MAX_XLSX_ROWS,
) -> list[ParsedPage]:
    from openpyxl import load_workbook  # type: ignore[import-untyped]

    from app.documents.mime import validate_ooxml_archive

    stream = io.BytesIO(data)
    validate_ooxml_archive(stream, ext=".xlsx")
    stream.seek(0)
    wb = load_workbook(stream, read_only=True, data_only=True)
    pages: list[ParsedPage] = []
    remaining_chars = max(0, max_extracted_chars)
    total_rows = 0
    try:
        for idx, sheet in enumerate(wb.worksheets, start=1):
            if remaining_chars <= 0 or total_rows >= max_rows:
                break
            header, remaining_chars = _cap_text(f"# Sheet: {sheet.title}", remaining_chars)
            lines: list[str] = [header] if header else []
            for row in sheet.iter_rows(values_only=True):
                total_rows += 1
                if total_rows > max_rows or remaining_chars <= 0:
                    break
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    line, remaining_chars = _cap_text(" | ".join(vals), remaining_chars)
                    if line:
                        lines.append(line)
            pages.append(ParsedPage(page_number=idx, text="\n".join(lines).strip()))
    finally:
        wb.close()
    return pages or [ParsedPage(page_number=1, text="")]


def _parse_pptx(data: bytes, *, max_extracted_chars: int = MAX_EXTRACTED_CHARS) -> list[ParsedPage]:
    from pptx import Presentation

    from app.documents.mime import validate_ooxml_archive

    stream = io.BytesIO(data)
    validate_ooxml_archive(stream, ext=".pptx")
    stream.seek(0)
    prs = Presentation(stream)
    pages: list[ParsedPage] = []
    remaining_chars = max(0, max_extracted_chars)
    for idx, slide in enumerate(prs.slides, start=1):
        if remaining_chars <= 0:
            break
        lines: list[str] = []
        for shape in slide.shapes:
            if remaining_chars <= 0:
                break
            if getattr(shape, "has_text_frame", False) and shape.text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    clipped, remaining_chars = _cap_text(txt, remaining_chars)
                    if clipped:
                        lines.append(clipped)
            if remaining_chars > 0 and getattr(shape, "has_table", False) and shape.table:
                for row in shape.table.rows:
                    if remaining_chars <= 0:
                        break
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        clipped, remaining_chars = _cap_text(" | ".join(cells), remaining_chars)
                        if clipped:
                            lines.append(clipped)
        pages.append(ParsedPage(page_number=idx, text="\n".join(lines).strip()))
    return pages or [ParsedPage(page_number=1, text="")]


def _split_text_to_pages(
    text: str,
    *,
    chars_per_page: int = 4000,
    max_extracted_chars: int = MAX_EXTRACTED_CHARS,
) -> list[ParsedPage]:
    bounded = text[:max_extracted_chars]
    if not bounded:
        return [ParsedPage(page_number=1, text="")]
    pages: list[ParsedPage] = []
    pos = 0
    page_num = 1
    while pos < len(bounded):
        end = min(len(bounded), pos + chars_per_page)
        if end < len(bounded):
            nl = bounded.rfind("\n", pos, end)
            if nl > pos + chars_per_page // 2:
                end = nl + 1
        chunk = bounded[pos:end].strip()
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
    max_pdf_pages: int = MAX_PDF_PAGES,
    max_extracted_chars: int = MAX_EXTRACTED_CHARS,
    max_image_pixels: int = MAX_IMAGE_PIXELS,
    max_image_dimension: int = MAX_IMAGE_DIMENSION,
    max_tiff_frames: int = MAX_TIFF_FRAMES,
) -> ParsedDocument:
    """Parse supported document MIME types page-by-page under strict resource limits."""
    engine = ocr_engine or get_ocr_engine()
    if mime_type == "application/pdf":
        pages = _parse_pdf(
            data,
            ocr_engine=engine,
            ocr_char_threshold=ocr_char_threshold,
            render_scale=render_scale,
            enable_ocr=enable_ocr,
            max_pdf_pages=max_pdf_pages,
            max_extracted_chars=max_extracted_chars,
            max_image_pixels=max_image_pixels,
            max_image_dimension=max_image_dimension,
        )
    elif mime_type.startswith("image/"):
        pages = _parse_image(
            data,
            ocr_engine=engine,
            enable_ocr=enable_ocr,
            max_image_pixels=max_image_pixels,
            max_image_dimension=max_image_dimension,
            max_tiff_frames=max_tiff_frames,
            max_extracted_chars=max_extracted_chars,
        )
    elif mime_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        pages = _parse_docx(data, max_extracted_chars=max_extracted_chars)
    elif mime_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
        pages = _parse_xlsx(data, max_extracted_chars=max_extracted_chars)
    elif mime_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        pages = _parse_pptx(data, max_extracted_chars=max_extracted_chars)
    elif mime_type == "text/html":
        extractor = _HTMLTextExtractor()
        extractor.feed(data.decode("utf-8", errors="replace"))
        pages = _split_text_to_pages(
            extractor.text(),
            max_extracted_chars=max_extracted_chars,
        )
    else:
        raw_text = data.decode("utf-8", errors="replace").strip()
        pages = _split_text_to_pages(raw_text, max_extracted_chars=max_extracted_chars)

    total_chars = sum(len(p.text) for p in pages)
    ocr_pages = sum(1 for p in pages if p.ocr_used)
    return ParsedDocument(
        pages=pages,
        total_chars=total_chars,
        ocr_pages=ocr_pages,
        metadata={"mime_type": mime_type, "page_count": len(pages), "ocr_pages": ocr_pages},
    )
