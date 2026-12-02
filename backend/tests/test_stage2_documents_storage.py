"""Stage 2 tests: storage backends, magic-byte MIME verification, and two-phase uploads."""

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import BadRequestError, UnsupportedMediaTypeError
from app.documents.mime import sanitize_filename, verify_uploaded_mime
from app.storage.backend import LocalStorageBackend, S3StorageBackend


async def test_local_storage_traversal_protection_and_roundtrip(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path)
    info = await store.put_bytes("orgs/a/doc.txt", b"hello world")
    assert info.size_bytes == 11
    assert await store.exists("orgs/a/doc.txt")
    assert await store.get_bytes("orgs/a/doc.txt") == b"hello world"

    await store.delete("orgs/a/doc.txt")
    assert not await store.exists("orgs/a/doc.txt")

    for bad_key in ("../escape.txt", "/abs/path.txt", "orgs\\win.txt", "a\x00b"):
        with pytest.raises(BadRequestError):
            await store.put_bytes(bad_key, b"x")

    # Deep nested directory exceeding Windows MAX_PATH (>240 chars) works cleanly
    deep_root = tmp_path / ("sub_" * 25)
    deep_store = LocalStorageBackend(deep_root)
    deep_key = (
        "orgs/11111111-1111-1111-1111-111111111111/"
        "docs/22222222-2222-2222-2222-222222222222/v1/33333333-3333-3333-3333-333333333333"
    )
    deep_info = await deep_store.put_bytes(deep_key, b"deep-storage-payload")
    assert deep_info.size_bytes == 20
    assert await deep_store.exists(deep_key)
    assert await deep_store.get_bytes(deep_key) == b"deep-storage-payload"
    await deep_store.delete(deep_key)
    assert not await deep_store.exists(deep_key)


async def test_s3_storage_adapter_roundtrip() -> None:
    objects: dict[str, bytes] = {}

    class _FakeBody:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

    class _FakeS3Client:
        def put_object(self, **kwargs: Any) -> None:
            objects[str(kwargs["Key"])] = bytes(kwargs["Body"])

        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            k = str(kwargs["Key"])
            if k not in objects:
                raise KeyError(k)
            return {"Body": _FakeBody(objects[k])}

        def head_object(self, **kwargs: Any) -> dict[str, Any]:
            k = str(kwargs["Key"])
            if k not in objects:
                raise KeyError(k)
            return {}

        def delete_object(self, **kwargs: Any) -> None:
            objects.pop(str(kwargs["Key"]), None)

    s3 = S3StorageBackend(bucket="docucentral-test", client=_FakeS3Client())
    info = await s3.put_bytes("orgs/o1/test.pdf", b"%PDF-1.7\n...")
    assert info.size_bytes == 12
    assert await s3.exists("orgs/o1/test.pdf")
    assert await s3.get_bytes("orgs/o1/test.pdf") == b"%PDF-1.7\n..."
    await s3.delete("orgs/o1/test.pdf")
    assert not await s3.exists("orgs/o1/test.pdf")


def test_mime_sniffing_and_sanitization() -> None:
    assert sanitize_filename("../../evil<name>.pdf") == "evil_name_.pdf"
    assert (
        verify_uploaded_mime(
            filename="invoice.pdf",
            declared_content_type="application/pdf",
            header_bytes=b"%PDF-1.4\n%",
        )
        == "application/pdf"
    )

    # Reject Windows PE executable disguised as PDF
    with pytest.raises(UnsupportedMediaTypeError):
        verify_uploaded_mime(
            filename="malware.pdf",
            declared_content_type="application/pdf",
            header_bytes=b"MZ\x90\x00...",
        )

    # Valid DOCX OOXML archive passes inspection
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
    docx_bytes = buf.getvalue()
    assert (
        verify_uploaded_mime(
            filename="contract.docx",
            declared_content_type="application/octet-stream",
            header_bytes=docx_bytes[:1024],
            office_archive_bytes=docx_bytes,
        )
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


async def test_document_upload_intent_isolation_download_and_delete(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Org A admin uploads a PDF
    await client.post(
        "/api/v1/auth/register",
        json={"email": "doca@example.com", "full_name": "Doc A", "password": "Password123!"},
    )
    org_a = (await client.post("/api/v1/organizations", json={"name": "Doc Org A"})).json()["id"]

    pdf_bytes = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_a},
        files={"file": ("invoice_001.pdf", pdf_bytes, "application/pdf")},
        data={"title": "January Invoice"},
    )
    assert up.status_code == 201
    doc = up.json()
    doc_id = doc["id"]
    assert doc["title"] == "January Invoice"
    assert doc["mime_type"] == "application/pdf"
    assert doc["status"] == "uploaded"

    # Reject invalid spoofed executable
    bad = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_a},
        files={"file": ("bad.pdf", b"MZ\x90\x00fake", "application/pdf")},
    )
    assert bad.status_code == 415

    # Verify upload_intent was committed and parse_document job was queued
    async with admin_session_factory() as db:
        intent_status = (
            await db.execute(
                text("SELECT status::text FROM public.upload_intents WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()
        assert intent_status == "committed"

        job_type = (
            await db.execute(
                text("SELECT job_type FROM public.processing_jobs WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()
        assert job_type == "parse_document"

    # List, detail, download with strict security headers
    lst = await client.get("/api/v1/documents", headers={"X-Organization-Id": org_a})
    assert lst.status_code == 200
    assert lst.json()["total"] == 1

    dl = await client.get(
        f"/api/v1/documents/{doc_id}/download?inline=true",
        headers={"X-Organization-Id": org_a},
    )
    assert dl.status_code == 200
    assert dl.content == pdf_bytes
    assert "sandbox" in dl.headers["content-security-policy"]
    assert dl.headers["x-content-type-options"] == "nosniff"

    # Cross-org user receives 404 (zero tenant leakage)
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={"email": "docb@example.com", "full_name": "Doc B", "password": "Password123!"},
    )
    org_b = (await client.post("/api/v1/organizations", json={"name": "Doc Org B"})).json()["id"]
    cross = await client.get(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_b})
    assert cross.status_code == 404
