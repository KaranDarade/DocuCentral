"""Stage 2 tests: storage backends, magic-byte MIME verification, and two-phase uploads."""

import io
import os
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
from tests.conftest import get_test_settings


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


async def test_s3_open_stream_large_interrupted_error_and_concurrent() -> None:
    import asyncio
    from collections.abc import Iterator

    objects: dict[str, bytes] = {}
    closed_bodies: list[str] = []

    class _StreamingFakeBody:
        def __init__(self, key: str, data: bytes, *, fail_after_chunks: int | None = None) -> None:
            self.key = key
            self._data = data
            self.fail_after_chunks = fail_after_chunks
            self.read_called = False

        def iter_chunks(self, chunk_size: int = 65536) -> Iterator[bytes]:
            for yielded, idx in enumerate(range(0, len(self._data), chunk_size)):
                if self.fail_after_chunks is not None and yielded >= self.fail_after_chunks:
                    raise RuntimeError("S3 socket reset")
                yield self._data[idx : idx + chunk_size]

        def read(self) -> bytes:
            self.read_called = True
            return self._data

        def close(self) -> None:
            closed_bodies.append(self.key)

    class _StreamingS3Client:
        def __init__(self) -> None:
            self.fail_key: str | None = None
            self.bodies: list[_StreamingFakeBody] = []

        def put_object(self, **kwargs: Any) -> None:
            objects[str(kwargs["Key"])] = bytes(kwargs["Body"])

        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            k = str(kwargs["Key"])
            if k not in objects:
                raise KeyError(k)
            body = _StreamingFakeBody(
                k, objects[k], fail_after_chunks=2 if k == self.fail_key else None
            )
            self.bodies.append(body)
            return {"Body": body}

        def head_object(self, **kwargs: Any) -> dict[str, Any]:
            return {} if str(kwargs["Key"]) in objects else (_ for _ in ()).throw(KeyError())

        def delete_object(self, **kwargs: Any) -> None:
            objects.pop(str(kwargs["Key"]), None)

    client = _StreamingS3Client()
    s3 = S3StorageBackend(bucket="docucentral-stream-test", client=client)

    # 1. Large object (300 KB) streams lazily in chunks without calling full read()
    large_payload = b"ABCD" * (75 * 1024)
    await s3.put_bytes("orgs/o1/large.bin", large_payload, content_type="application/octet-stream")
    chunks: list[bytes] = [c async for c in s3.open_stream("orgs/o1/large.bin", chunk_size=32768)]
    assert len(chunks) > 4
    assert b"".join(chunks) == large_payload
    assert client.bodies[-1].read_called is False
    assert "orgs/o1/large.bin" in closed_bodies

    # 2. Interrupted client disconnect closes underlying S3 body deterministically
    closed_bodies.clear()
    gen = s3.open_stream("orgs/o1/large.bin", chunk_size=32768)
    first = await anext(gen)
    assert len(first) == 32768
    await gen.aclose()
    assert "orgs/o1/large.bin" in closed_bodies

    # 3. Upstream stream error propagates and closes body
    closed_bodies.clear()
    client.fail_key = "orgs/o1/large.bin"
    with pytest.raises(RuntimeError, match="S3 socket reset"):
        _ = [c async for c in s3.open_stream("orgs/o1/large.bin", chunk_size=32768)]
    assert "orgs/o1/large.bin" in closed_bodies

    # 4. Concurrent downloads isolate streams and close every handle cleanly
    client.fail_key = None
    closed_bodies.clear()
    await s3.put_bytes("orgs/o1/b.bin", b"XYZ" * 40000)

    async def _collect(key: str) -> bytes:
        return b"".join([c async for c in s3.open_stream(key, chunk_size=16384)])

    res_a, res_b = await asyncio.gather(_collect("orgs/o1/large.bin"), _collect("orgs/o1/b.bin"))
    assert res_a == large_payload
    assert res_b == b"XYZ" * 40000
    assert closed_bodies.count("orgs/o1/large.bin") == 1
    assert closed_bodies.count("orgs/o1/b.bin") == 1


async def test_storage_recovery_reconciles_checksums_missing_and_orphans(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import uuid

    from app.storage.recovery import verify_storage_and_db_consistency

    await client.post(
        "/api/v1/auth/register",
        json={"email": "rec@example.com", "full_name": "Recovery User", "password": "Password123!"},
    )
    org_id = uuid.UUID(
        (await client.post("/api/v1/organizations", json={"name": "Recovery Org"})).json()["id"]
    )
    pdf_bytes = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": str(org_id)},
        files={"file": ("contract_v1.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 201

    storage = LocalStorageBackend(get_test_settings().local_storage_dir)

    # 1. Clean state passes full SHA-256 checksum & size verification
    async with admin_session_factory() as db:
        clean = await verify_storage_and_db_consistency(
            db, storage, organization_id=org_id, verify_checksums=True
        )
    assert clean.healthy is True
    assert clean.checked_versions == 1
    assert clean.checksum_verified_count == 1

    # 2. Orphaned object + corrupted bytes are caught cleanly
    orphan_key = f"orgs/{org_id}/orphan_leftover.bin"
    await storage.put_bytes(orphan_key, b"orphan data")
    async with admin_session_factory() as db:
        version_key = (
            await db.execute(
                text("SELECT storage_key FROM public.document_versions WHERE organization_id = :o"),
                {"o": org_id},
            )
        ).scalar_one()
    # Flip 1 byte keeping same length -> SHA-256 mismatch
    await storage.put_bytes(version_key, b"%PDF-1.5" + pdf_bytes[8:])
    async with admin_session_factory() as db:
        corrupted = await verify_storage_and_db_consistency(
            db, storage, organization_id=org_id, verify_checksums=True
        )
    assert corrupted.healthy is False
    assert orphan_key in corrupted.orphaned_in_storage
    assert len(corrupted.checksum_mismatches) == 1
    assert corrupted.checksum_mismatches[0]["storage_key"] == version_key

    # 3. Missing object is detected cleanly
    await storage.delete(version_key)
    async with admin_session_factory() as db:
        missing = await verify_storage_and_db_consistency(
            db, storage, organization_id=org_id, verify_checksums=True
        )
    assert missing.healthy is False
    assert version_key in missing.missing_in_storage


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
    assert dl.headers["x-frame-options"] == "SAMEORIGIN"
    assert "inline;" in dl.headers["content-disposition"]

    attach = await client.get(
        f"/api/v1/documents/{doc_id}/download",
        headers={"X-Organization-Id": org_a},
    )
    assert attach.status_code == 200
    assert attach.headers["x-frame-options"] == "DENY"
    assert "attachment;" in attach.headers["content-disposition"]

    # Cross-org user receives 404 on metadata and download/preview (zero tenant leakage)
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={"email": "docb@example.com", "full_name": "Doc B", "password": "Password123!"},
    )
    org_b = (await client.post("/api/v1/organizations", json={"name": "Doc Org B"})).json()["id"]
    cross = await client.get(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_b})
    assert cross.status_code == 404
    cross_dl = await client.get(
        f"/api/v1/documents/{doc_id}/download?inline=true",
        headers={"X-Organization-Id": org_b},
    )
    assert cross_dl.status_code == 404

    # Unauthenticated preview fails with 401
    client.cookies.clear()
    unauth = await client.get(
        f"/api/v1/documents/{doc_id}/download?inline=true",
        headers={"X-Organization-Id": org_a},
    )
    assert unauth.status_code == 401


async def test_large_and_malicious_ooxml_validation(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "ooxml@example.com", "full_name": "OOXML User", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "OOXML Org"})).json()["id"]

    # 1. Legitimate > 10 MB DOCX upload succeeds through full bounded ZIP validation
    large_buf = io.BytesIO()
    incompressible_payload = os.urandom(11 * 1024 * 1024)
    with zipfile.ZipFile(large_buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document><p>Large Valid Contract</p></document>")
        zf.writestr("word/media/attachment.bin", incompressible_payload)
    up_large = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "large_contract.docx",
                large_buf.getvalue(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert up_large.status_code == 201
    assert (
        up_large.json()["mime_type"]
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert up_large.json()["size_bytes"] > 10 * 1024 * 1024

    # 2. Zip bomb exceeding compression ratio (>100:1) is rejected even below 50 MB upload cap
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        zf.writestr("word/bomb.txt", b"A" * (5 * 1024 * 1024))
    bomb_res = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("bomb.docx", bomb_buf.getvalue(), "application/octet-stream")},
    )
    assert bomb_res.status_code == 415

    # 3. Path traversal inside ZIP entry is rejected
    trav_buf = io.BytesIO()
    with zipfile.ZipFile(trav_buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        zf.writestr("../../evil.txt", "pwned")
    trav_res = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("traversal.docx", trav_buf.getvalue(), "application/octet-stream")},
    )
    assert trav_res.status_code == 415

    # 4. Disguised XLSX uploaded with .docx extension is rejected
    disguised_buf = io.BytesIO()
    with zipfile.ZipFile(disguised_buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
    disguised_res = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("disguised.docx", disguised_buf.getvalue(), "application/octet-stream")},
    )
    assert disguised_res.status_code == 415

    # 5. Corrupt PK header archive is rejected cleanly
    corrupt_res = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": ("corrupt.docx", b"PK\x03\x04corrupt_central_dir", "application/octet-stream")
        },
    )
    assert corrupt_res.status_code == 415

    # 6. Direct archive entry-count guard (>10_000 entries) rejects archive bomb
    many_buf = io.BytesIO()
    with zipfile.ZipFile(many_buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        for idx in range(10_005):
            zf.writestr(f"word/e_{idx}.txt", b"x")
    with pytest.raises(UnsupportedMediaTypeError):
        verify_uploaded_mime(
            filename="many_entries.docx",
            declared_content_type="application/octet-stream",
            header_bytes=many_buf.getvalue()[:1024],
            office_archive_stream=many_buf,
        )
