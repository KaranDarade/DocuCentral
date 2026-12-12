"""Typed intermediate structures for parsed pages and document metadata."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ParsedPage:
    page_number: int
    text: str
    ocr_used: bool = False
    ocr_confidence: float | None = None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class ParsedDocument:
    pages: list[ParsedPage] = field(default_factory=list)
    total_chars: int = 0
    ocr_pages: int = 0
    metadata: dict[str, object] = field(default_factory=dict)
