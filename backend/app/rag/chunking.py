"""Structure-preserving page-aware text chunker for RAG indexing."""

from dataclasses import dataclass

from app.documents.models import DocumentPage


@dataclass(frozen=True)
class TextChunk:
    page_number: int
    chunk_index: int
    content: str
    token_count: int


def chunk_document_pages(
    pages: list[DocumentPage],
    *,
    max_chars: int = 900,
    overlap_chars: int = 150,
) -> list[TextChunk]:
    """Split parsed DocumentPage rows into overlapping, page-tracked chunks."""
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1.")
    if overlap_chars < 0 or overlap_chars >= max_chars:
        raise ValueError("overlap_chars must satisfy 0 <= overlap_chars < max_chars.")

    chunks: list[TextChunk] = []
    idx = 0

    for page in pages:
        text = " ".join((page.extracted_text or "").split())
        if not text:
            continue
        pos = 0
        while pos < len(text):
            end = min(len(text), pos + max_chars)
            if end < len(text):
                space = text.rfind(" ", pos + max_chars // 2, end)
                if space > pos:
                    end = space
            segment = text[pos:end].strip()
            if segment:
                chunks.append(
                    TextChunk(
                        page_number=page.page_number,
                        chunk_index=idx,
                        content=segment,
                        token_count=max(1, len(segment) // 4),
                    )
                )
                idx += 1
            if end >= len(text):
                break
            next_pos = max(pos + 1, end - overlap_chars)
            if next_pos < end and overlap_chars > 0:
                overlap_space = text.find(" ", next_pos, end)
                if overlap_space != -1 and overlap_space + 1 > pos:
                    next_pos = overlap_space + 1
            pos = next_pos

    return chunks
