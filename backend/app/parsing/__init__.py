"""Permissive (MIT/Apache/BSD) document parsing and OCR pipeline."""

from app.parsing.models import ParsedDocument, ParsedPage
from app.parsing.ocr import OCREngine, RapidOCREngine, get_ocr_engine
from app.parsing.pipeline import parse_document_bytes

__all__ = [
    "OCREngine",
    "ParsedDocument",
    "ParsedPage",
    "RapidOCREngine",
    "get_ocr_engine",
    "parse_document_bytes",
]
