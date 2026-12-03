"""Filename sanitization and magic-byte MIME verification for uploaded documents."""

import io
import re
import stat
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from app.core.exceptions import UnsupportedMediaTypeError

_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")

MAX_OOXML_ENTRIES = 10_000
MAX_OOXML_ENTRY_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
MAX_OOXML_COMPRESSION_RATIO = 100.0
MAX_CONTENT_TYPES_XML_BYTES = 1024 * 1024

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


def validate_ooxml_archive(stream: BinaryIO, *, ext: str | None = None) -> str:
    """Validate an OOXML ZIP archive using seekable I/O and bounded archive-bomb guards."""
    stream.seek(0)
    try:
        with zipfile.ZipFile(stream) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_OOXML_ENTRIES:
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive exceeds maximum entry count.",
                    code="unsafe_archive",
                )

            total_uncompressed = 0
            names: list[str] = []
            content_types_info: zipfile.ZipInfo | None = None

            for info in infos:
                name = info.filename
                if (
                    name.startswith(("/", "\\"))
                    or ".." in PurePosixPath(name.replace("\\", "/")).parts
                ):
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive contains unsafe path traversal entry.",
                        code="unsafe_archive",
                    )
                mode = (info.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(mode):
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive contains unsupported symbolic link entry.",
                        code="unsafe_archive",
                    )
                if info.file_size > MAX_OOXML_ENTRY_UNCOMPRESSED_BYTES:
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive entry exceeds maximum uncompressed size.",
                        code="archive_bomb",
                    )
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES:
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive exceeds maximum total uncompressed size.",
                        code="archive_bomb",
                    )
                if info.file_size > 1024 * 1024 and (
                    info.compress_size == 0
                    or (info.file_size / info.compress_size) > MAX_OOXML_COMPRESSION_RATIO
                ):
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive compression ratio exceeds safe limit.",
                        code="archive_bomb",
                    )

                names.append(name)
                if name == "[Content_Types].xml":
                    content_types_info = info

            if content_types_info is None:
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive is missing [Content_Types].xml.",
                    code="invalid_ooxml_archive",
                )
            if content_types_info.file_size > MAX_CONTENT_TYPES_XML_BYTES:
                raise UnsupportedMediaTypeError(
                    "Office OOXML [Content_Types].xml exceeds maximum size.",
                    code="archive_bomb",
                )

            with zf.open(content_types_info) as ct_stream:
                ct_bytes = ct_stream.read(MAX_CONTENT_TYPES_XML_BYTES + 1)
            if len(ct_bytes) > MAX_CONTENT_TYPES_XML_BYTES or b"<Types" not in ct_bytes:
                raise UnsupportedMediaTypeError(
                    "Office OOXML [Content_Types].xml is malformed or oversized.",
                    code="invalid_ooxml_archive",
                )
    except UnsupportedMediaTypeError:
        raise
    except (zipfile.BadZipFile, RuntimeError, zlib.error, EOFError, OSError, ValueError) as exc:
        raise UnsupportedMediaTypeError(
            "Invalid or corrupt Office OOXML archive.",
            code="invalid_ooxml_archive",
        ) from exc

    detected: str | None = None
    if any(n.startswith("word/") for n in names):
        detected = _EXT_TO_MIME[".docx"]
    elif any(n.startswith("xl/") for n in names):
        detected = _EXT_TO_MIME[".xlsx"]
    elif any(n.startswith("ppt/") for n in names):
        detected = _EXT_TO_MIME[".pptx"]

    if detected is None:
        raise UnsupportedMediaTypeError(
            "Archive does not contain a recognized Office OOXML document structure.",
            code="invalid_ooxml_archive",
        )
    if ext and ext in _EXT_TO_MIME and _EXT_TO_MIME[ext] != detected:
        raise UnsupportedMediaTypeError(
            f"File content ({detected}) does not match extension ({ext})."
        )
    return detected


def _sniff_magic_mime(
    header_bytes: bytes,
    office_stream: BinaryIO | None,
    ext: str,
) -> str | None:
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
        if office_stream is None:
            raise UnsupportedMediaTypeError(
                "Office OOXML archive requires seekable stream validation.",
                code="invalid_ooxml_archive",
            )
        return validate_ooxml_archive(office_stream, ext=ext)

    return None


def verify_uploaded_mime(
    *,
    filename: str,
    declared_content_type: str | None,
    header_bytes: bytes,
    office_archive_bytes: bytes | None = None,
    office_archive_stream: BinaryIO | None = None,
) -> str:
    """Verify content matches an allowed MIME type using magic bytes rather than trust."""
    if not header_bytes:
        raise UnsupportedMediaTypeError("Uploaded file is empty.", code="empty_file")

    ext = Path(filename).suffix.lower()
    stream = office_archive_stream
    if stream is None and office_archive_bytes is not None:
        stream = io.BytesIO(office_archive_bytes)

    sniffed = _sniff_magic_mime(header_bytes, stream, ext)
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
