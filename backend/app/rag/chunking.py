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
    chunks: list[TextChunk] = []
    idx = 0
    step = max(100, max_chars - overlap_chars)

    for page in pages:
        text = " ".join(page.extracted_text.split())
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
            pos = pos + step

    return chunks
