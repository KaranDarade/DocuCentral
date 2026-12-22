"""Filename sanitization and magic-byte MIME verification for uploaded documents."""

import codecs
import io
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from app.core.exceptions import UnsupportedMediaTypeError

_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")

MAX_OOXML_ENTRIES = 10_000
MAX_OOXML_ENTRY_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
MAX_OOXML_COMPRESSION_RATIO = 100.0
MAX_OOXML_RATIO_MIN_BYTES = 64 * 1024
MAX_CONTENT_TYPES_XML_BYTES = 1024 * 1024
_OOXML_STREAM_CHUNK_BYTES = 65536
_MACRO_PART_NAMES = frozenset({"vbaproject.bin", "vbadata.xml", "vbaprojectsignature.bin"})
_DANGEROUS_CONTENT_TYPE_MARKERS = (
    b"vbaproject",
    b"macroenabled",
    b"activex",
)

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
    """Normalize client filename safely without directory components while keeping extension."""
    normalized = (raw_name or "document").replace("\\", "/").strip().rstrip("/")
    base = PurePosixPath(normalized).name.strip()
    if not base:
        return "document"

    parsed = PurePosixPath(base)
    raw_ext = parsed.suffix
    raw_stem = parsed.stem if raw_ext else base

    if raw_ext and raw_stem:
        clean_stem = _UNSAFE_FILENAME_RE.sub("_", raw_stem).strip(" .")
        clean_ext_body = _UNSAFE_FILENAME_RE.sub("_", raw_ext[1:]).strip(" .")
        clean_ext = f".{clean_ext_body}" if clean_ext_body else ""
        if clean_ext and len(clean_ext) > 32:
            clean_ext = clean_ext[:32]
        if not clean_stem:
            clean_stem = "document"
        if clean_ext:
            max_stem = max(1, 255 - len(clean_ext))
            return f"{clean_stem[:max_stem]}{clean_ext}"[:255]
        return clean_stem[:255]

    cleaned = _UNSAFE_FILENAME_RE.sub("_", base).strip(" .")
    return (cleaned or "document")[:255]


def expected_text_mime_for_upload(
    *, filename: str, declared_content_type: str | None
) -> str | None:
    """Return expected text MIME if extension/content-type indicates a plain text family."""
    ext = Path(filename).suffix.lower()
    candidate = _EXT_TO_MIME.get(ext) or (
        declared_content_type if declared_content_type in _TEXT_MIMES else None
    )
    return candidate if candidate in _TEXT_MIMES else None


async def validate_text_stream_chunks(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Incrementally verify NUL-free valid UTF-8 across arbitrary chunk boundaries."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    async for chunk in chunks:
        if not chunk:
            continue
        if b"\x00" in chunk:
            raise UnsupportedMediaTypeError(
                "Text file contains disallowed NUL bytes.",
                code="invalid_text_encoding",
            )
        try:
            decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise UnsupportedMediaTypeError(
                "Text file is not valid UTF-8.",
                code="invalid_text_encoding",
            ) from exc
        yield chunk
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise UnsupportedMediaTypeError(
            "Text file is not valid UTF-8.",
            code="invalid_text_encoding",
        ) from exc


def validate_text_stream(stream: BinaryIO, *, chunk_size: int = _OOXML_STREAM_CHUNK_BYTES) -> None:
    """Synchronously validate a seekable text stream chunk-by-chunk for NUL bytes and UTF-8."""
    stream.seek(0)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        if b"\x00" in chunk:
            raise UnsupportedMediaTypeError(
                "Text file contains disallowed NUL bytes.",
                code="invalid_text_encoding",
            )
        try:
            decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise UnsupportedMediaTypeError(
                "Text file is not valid UTF-8.",
                code="invalid_text_encoding",
            ) from exc
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise UnsupportedMediaTypeError(
            "Text file is not valid UTF-8.",
            code="invalid_text_encoding",
        ) from exc


def _check_ooxml_rels_xml(rels_bytes: bytes) -> None:
    if len(rels_bytes) > MAX_CONTENT_TYPES_XML_BYTES:
        raise UnsupportedMediaTypeError(
            "Office OOXML relationships XML exceeds maximum size.",
            code="archive_bomb",
        )
    low = rels_bytes.lower()
    if b"<!doctype" in low or b"<!entity" in low:
        raise UnsupportedMediaTypeError(
            "Office OOXML relationships XML contains disallowed DTD declarations.",
            code="unsafe_ooxml_external_ref",
        )
    try:
        # Safe: size-capped and <!DOCTYPE>/<!ENTITY> declarations are explicitly rejected above.
        root = ET.fromstring(rels_bytes)  # noqa: S314
    except ET.ParseError as exc:
        raise UnsupportedMediaTypeError(
            "Office OOXML relationships XML is malformed.",
            code="invalid_ooxml_archive",
        ) from exc
    for elem in root.iter():
        if elem.tag.lower().endswith("relationship"):
            target_mode = (elem.attrib.get("TargetMode") or "").strip().lower()
            if target_mode == "external":
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive containing external relationships is not permitted.",
                    code="unsafe_ooxml_external_ref",
                )


def validate_ooxml_archive(stream: BinaryIO, *, ext: str | None = None) -> str:
    """Validate an OOXML ZIP archive via streaming decompression and active-content guards."""
    stream.seek(0)
    try:
        with zipfile.ZipFile(stream) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_OOXML_ENTRIES:
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive exceeds maximum entry count.",
                    code="unsafe_archive",
                )

            total_actual_uncompressed = 0
            total_compressed = 0
            names: list[str] = []
            content_types_bytes: bytes | None = None

            for info in infos:
                name = info.filename
                posix_name = name.replace("\\", "/")
                parts = PurePosixPath(posix_name).parts
                if (
                    name.startswith(("/", "\\"))
                    or "\x00" in name
                    or (":" in (parts[0] if parts else ""))
                    or ".." in parts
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

                lower_posix = posix_name.lower().lstrip("/")
                lower_basename = PurePosixPath(lower_posix).name
                if (
                    lower_basename in _MACRO_PART_NAMES
                    or "/vba/" in f"/{lower_posix}"
                    or (lower_posix.endswith(".bin") and "vba" in lower_posix)
                ):
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive containing VBA macros is not permitted.",
                        code="unsafe_ooxml_macros",
                    )
                if "/activex/" in f"/{lower_posix}" or lower_posix.endswith(".ocx"):
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive containing ActiveX content is not permitted.",
                        code="unsafe_ooxml_activex",
                    )
                if "/externallinks/" in f"/{lower_posix}":
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive containing external links is not permitted.",
                        code="unsafe_ooxml_external_ref",
                    )

                if info.file_size > MAX_OOXML_ENTRY_UNCOMPRESSED_BYTES:
                    raise UnsupportedMediaTypeError(
                        "Office OOXML archive entry exceeds maximum uncompressed size.",
                        code="archive_bomb",
                    )

                is_content_types = name == "[Content_Types].xml"
                is_rels = lower_posix.endswith(".rels")
                captured = bytearray() if (is_content_types or is_rels) else None

                entry_actual_bytes = 0
                total_compressed += max(0, info.compress_size)

                if not info.is_dir():
                    with zf.open(info, "r") as member:
                        while True:
                            chunk = member.read(_OOXML_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            chunk_len = len(chunk)
                            entry_actual_bytes += chunk_len
                            total_actual_uncompressed += chunk_len
                            if entry_actual_bytes > MAX_OOXML_ENTRY_UNCOMPRESSED_BYTES:
                                raise UnsupportedMediaTypeError(
                                    "Office OOXML archive entry exceeds maximum uncompressed size.",
                                    code="archive_bomb",
                                )
                            if total_actual_uncompressed > MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES:
                                raise UnsupportedMediaTypeError(
                                    "Office OOXML archive exceeds maximum total uncompressed size.",
                                    code="archive_bomb",
                                )
                            if info.compress_size == 0 and entry_actual_bytes > 0:
                                raise UnsupportedMediaTypeError(
                                    "Office OOXML archive compression ratio exceeds safe limit.",
                                    code="archive_bomb",
                                )
                            if (
                                entry_actual_bytes > MAX_OOXML_RATIO_MIN_BYTES
                                and (entry_actual_bytes / info.compress_size)
                                > MAX_OOXML_COMPRESSION_RATIO
                            ):
                                raise UnsupportedMediaTypeError(
                                    "Office OOXML archive compression ratio exceeds safe limit.",
                                    code="archive_bomb",
                                )
                            if captured is not None:
                                if len(captured) + chunk_len > MAX_CONTENT_TYPES_XML_BYTES:
                                    raise UnsupportedMediaTypeError(
                                        "Office OOXML control XML exceeds maximum size.",
                                        code="archive_bomb",
                                    )
                                captured.extend(chunk)
                elif info.file_size > 0:
                    raise UnsupportedMediaTypeError(
                        "Invalid directory entry inside Office OOXML archive.",
                        code="invalid_ooxml_archive",
                    )

                if is_content_types:
                    content_types_bytes = bytes(captured or b"")
                elif is_rels and captured is not None:
                    _check_ooxml_rels_xml(bytes(captured))

                names.append(name)

            if total_actual_uncompressed > 512 * 1024 and (
                total_compressed == 0
                or (total_actual_uncompressed / total_compressed) > MAX_OOXML_COMPRESSION_RATIO
            ):
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive aggregate compression ratio exceeds safe limit.",
                    code="archive_bomb",
                )

            if content_types_bytes is None:
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive is missing [Content_Types].xml.",
                    code="invalid_ooxml_archive",
                )
            low_ct = content_types_bytes.lower()
            if b"<!doctype" in low_ct or b"<!entity" in low_ct or b"<types" not in low_ct:
                raise UnsupportedMediaTypeError(
                    "Office OOXML [Content_Types].xml is malformed or unsafe.",
                    code="invalid_ooxml_archive",
                )
            if any(marker in low_ct for marker in _DANGEROUS_CONTENT_TYPE_MARKERS):
                raise UnsupportedMediaTypeError(
                    "Office OOXML archive declares disallowed macro or ActiveX content types.",
                    code="unsafe_ooxml_macros",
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
    text_stream: BinaryIO | None = None,
    stream_text_validated: bool = False,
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

    # Reject executable signatures even if extension claims plain text
    if header_bytes.startswith((b"MZ", b"\x7fELF", b"\xfe\xed\xfa", b"\xcf\xfa\xed\xfe")):
        raise UnsupportedMediaTypeError(
            "Executable binary content is not permitted.",
            code="unsupported_media_type",
        )

    # Plain UTF-8 text family (txt, csv, md, html)
    expected_text_mime = _EXT_TO_MIME.get(ext) or (
        declared_content_type if declared_content_type in _TEXT_MIMES else None
    )
    if expected_text_mime in _TEXT_MIMES:
        if text_stream is not None:
            validate_text_stream(text_stream)
            return expected_text_mime
        if stream_text_validated:
            if b"\x00" in header_bytes:
                raise UnsupportedMediaTypeError(
                    "Text file contains disallowed NUL bytes.",
                    code="invalid_text_encoding",
                )
            return expected_text_mime
        if b"\x00" not in header_bytes:
            try:
                header_bytes.decode("utf-8")
                return expected_text_mime
            except UnicodeDecodeError as exc:
                raise UnsupportedMediaTypeError("Text file is not valid UTF-8.") from exc

    raise UnsupportedMediaTypeError(
        "Unsupported or unrecognized file format. Allowed: PDF, images, Office OOXML, UTF-8 text."
    )
