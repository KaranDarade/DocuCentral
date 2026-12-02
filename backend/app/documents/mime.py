"""Filename sanitization and magic-byte MIME verification for uploaded documents."""

import io
import re
import zipfile
from pathlib import Path

from app.core.exceptions import UnsupportedMediaTypeError

_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")

ALLOWED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/tiff",
        "image/webp",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "text/plain",
        "text/csv",
        "text/markdown",
        "text/html",
    }
)

_EXT_TO_MIME: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".webp": "image/webp",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".html": "text/html",
    ".htm": "text/html",
}

_OFFICE_EXTS = {".docx", ".xlsx", ".pptx"}
_TEXT_MIMES = {"text/plain", "text/csv", "text/markdown", "text/html"}


def sanitize_filename(raw_name: str | None) -> str:
    """Normalize client filename safely without directory components."""
    base = Path(raw_name or "document").name.strip()
    cleaned = _UNSAFE_FILENAME_RE.sub("_", base).strip(" .")
    if not cleaned:
        cleaned = "document"
    return cleaned[:255]


def _sniff_magic_mime(header_bytes: bytes, full_or_prefix: bytes, ext: str) -> str | None:
    if header_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    if header_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header_bytes.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if len(header_bytes) >= 12 and header_bytes[:4] == b"RIFF" and header_bytes[8:12] == b"WEBP":
        return "image/webp"

    # Reject executable signatures regardless of extension
    if header_bytes.startswith((b"MZ", b"\x7fELF", b"\xfe\xed\xfa", b"\xcf\xfa\xed\xfe")):
        return None

    # Office OOXML archives start with PK\x03\x04
    if header_bytes.startswith(b"PK\x03\x04") and ext in _OFFICE_EXTS:
        try:
            with zipfile.ZipFile(io.BytesIO(full_or_prefix)) as zf:
                names = set(zf.namelist()[:200])
                if "[Content_Types].xml" not in names:
                    return None
                if any(n.startswith("word/") for n in names):
                    return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                if any(n.startswith("xl/") for n in names):
                    return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if any(n.startswith("ppt/") for n in names):
                    return (
                        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
                    )
        except zipfile.BadZipFile:
            return None
        return None

    return None


def verify_uploaded_mime(
    *,
    filename: str,
    declared_content_type: str | None,
    header_bytes: bytes,
    office_archive_bytes: bytes | None = None,
) -> str:
    """Verify content matches an allowed MIME type using magic bytes rather than trust."""
    if not header_bytes:
        raise UnsupportedMediaTypeError("Uploaded file is empty.", code="empty_file")

    ext = Path(filename).suffix.lower()
    sniffed = _sniff_magic_mime(header_bytes, office_archive_bytes or header_bytes, ext)
    if sniffed is not None:
        if ext and ext in _EXT_TO_MIME and _EXT_TO_MIME[ext] != sniffed:
            raise UnsupportedMediaTypeError(
                f"File content ({sniffed}) does not match extension ({ext})."
            )
        return sniffed

    # Plain UTF-8 text family (txt, csv, md, html)
    expected_text_mime = _EXT_TO_MIME.get(ext) or (
        declared_content_type if declared_content_type in _TEXT_MIMES else None
    )
    if expected_text_mime in _TEXT_MIMES and b"\x00" not in header_bytes:
        try:
            header_bytes.decode("utf-8")
            return expected_text_mime
        except UnicodeDecodeError as exc:
            raise UnsupportedMediaTypeError("Text file is not valid UTF-8.") from exc

    raise UnsupportedMediaTypeError(
        "Unsupported or unrecognized file format. Allowed: PDF, images, Office OOXML, UTF-8 text."
    )
