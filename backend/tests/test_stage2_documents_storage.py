"""Stage 2 tests: storage backends, magic-byte MIME verification, and two-phase uploads."""

import contextlib
import io
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.database import set_tenant_context
from app.core.exceptions import BadRequestError, UnsupportedMediaTypeError
from app.documents.mime import sanitize_filename, verify_uploaded_mime
from app.storage.backend import LocalStorageBackend, S3StorageBackend, get_storage_backend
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

    # 1. Clean state passes full SHA-256 checksum & size verification (exercising pagination)
    async with admin_session_factory() as db:
        clean = await verify_storage_and_db_consistency(
            db, storage, organization_id=org_id, verify_checksums=True, page_size=1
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


async def test_download_missing_404_and_s3_transient_503_before_streaming(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing objects return 404 JSON and S3 outages return 503 JSON before 200 headers."""
    from botocore.exceptions import ClientError

    await client.post(
        "/api/v1/auth/register",
        json={"email": "dlerr@example.com", "full_name": "DL Err", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "DL Err Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("missing_later.txt", b"stored content", "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    async with admin_session_factory() as db:
        await set_tenant_context(db, up.json()["organization_id"])
        storage_key = (
            await db.execute(
                text("SELECT storage_key FROM public.document_versions WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()

    # Delete local file -> /download returns structured 404 JSON before streaming starts
    storage = LocalStorageBackend(get_test_settings().local_storage_dir)
    await storage.delete(storage_key)
    dl_missing = await client.get(
        f"/api/v1/documents/{doc_id}/download", headers={"X-Organization-Id": org_id}
    )
    assert dl_missing.status_code == 404
    assert dl_missing.json()["error"]["code"] == "not_found"

    # Transient S3 ClientError (503 SlowDown) returns controlled 503 JSON before streaming starts
    class _FailingS3Client:
        def __init__(self, code: str, http_status: int) -> None:
            self.code = code
            self.http_status = http_status

        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            _ = kwargs
            raise ClientError(
                {
                    "Error": {"Code": self.code, "Message": "Backend error"},
                    "ResponseMetadata": {"HTTPStatusCode": self.http_status},
                },
                "GetObject",
            )

    monkeypatch.setattr(
        "app.documents.router.get_storage_backend",
        lambda _s: S3StorageBackend(bucket="test-bucket", client=_FailingS3Client("SlowDown", 503)),
    )
    dl_503 = await client.get(
        f"/api/v1/documents/{doc_id}/download", headers={"X-Organization-Id": org_id}
    )
    assert dl_503.status_code == 503
    assert dl_503.json()["error"]["code"] == "storage_unavailable"

    monkeypatch.setattr(
        "app.documents.router.get_storage_backend",
        lambda _s: S3StorageBackend(
            bucket="test-bucket", client=_FailingS3Client("NoSuchKey", 404)
        ),
    )
    dl_404_s3 = await client.get(
        f"/api/v1/documents/{doc_id}/download", headers={"X-Organization-Id": org_id}
    )
    assert dl_404_s3.status_code == 404


async def test_s3_put_stream_multipart_bounded_memory_and_abort_on_error(
    tmp_path: Path,
) -> None:
    """S3StorageBackend.put_stream bounds multipart RAM, aborts on error, sets timeouts."""
    import hashlib
    from collections.abc import AsyncIterator

    from app.core.exceptions import PayloadTooLargeError

    uploaded_parts: list[tuple[int, bytes]] = []
    aborted_uploads: list[str] = []
    completed_uploads: list[str] = []
    put_object_calls = 0

    class _MultipartFakeS3Client:
        def create_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
            _ = kwargs
            return {"UploadId": "upload-123"}

        def upload_part(self, **kwargs: Any) -> dict[str, Any]:
            part_bytes = bytes(kwargs["Body"])
            uploaded_parts.append((int(kwargs["PartNumber"]), part_bytes))
            return {"ETag": f'"etag-{kwargs["PartNumber"]}"'}

        def complete_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
            completed_uploads.append(str(kwargs["UploadId"]))
            return {}

        def abort_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
            aborted_uploads.append(str(kwargs["UploadId"]))
            return {}

        def put_object(self, **kwargs: Any) -> None:
            nonlocal put_object_calls
            put_object_calls += 1

    s3 = S3StorageBackend(
        bucket="stream-bucket",
        client=_MultipartFakeS3Client(),
        multipart_part_size_bytes=4096,
    )
    assert s3._boto_config.connect_timeout == 5
    assert s3._boto_config.read_timeout == 30
    assert s3._boto_config.retries == {"max_attempts": 3, "mode": "standard"}

    payload = b"0123456789ABCDEF" * 950  # 15,200 bytes -> 4 parts <= 4096 bytes each

    async def _gen_chunks(data: bytes, step: int = 1000) -> AsyncIterator[bytes]:
        for idx in range(0, len(data), step):
            yield data[idx : idx + step]

    info = await s3.put_stream(
        "orgs/o1/multipart.bin",
        _gen_chunks(payload),
        max_bytes=50_000,
        content_type="application/octet-stream",
    )
    assert info.size_bytes == len(payload)
    assert info.sha256 == hashlib.sha256(payload).hexdigest()
    assert put_object_calls == 0
    assert completed_uploads == ["upload-123"]
    assert aborted_uploads == []
    assert [p[0] for p in uploaded_parts] == [1, 2, 3, 4]
    assert all(len(p[1]) <= 4096 for p in uploaded_parts)
    assert b"".join(p[1] for p in uploaded_parts) == payload

    # Exceeding max_bytes mid-multipart aborts the multipart upload cleanly
    uploaded_parts.clear()
    completed_uploads.clear()
    aborted_uploads.clear()
    with pytest.raises(PayloadTooLargeError):
        await s3.put_stream(
            "orgs/o1/too-big.bin",
            _gen_chunks(payload),
            max_bytes=6000,
        )
    assert aborted_uploads == ["upload-123"]
    assert completed_uploads == []

    # LocalStorageBackend.iter_objects skips symlinks and hidden files cleanly
    local = LocalStorageBackend(tmp_path)
    await local.put_bytes("orgs/a/real.txt", b"ok")
    (tmp_path / "orgs" / "a" / ".hidden").write_bytes(b"skip")
    with contextlib.suppress(OSError):
        os.symlink(tmp_path / "orgs" / "a" / "real.txt", tmp_path / "orgs" / "a" / "link.txt")
    listed = [entry.storage_key async for entry in local.iter_objects(prefix="orgs/")]
    assert listed == ["orgs/a/real.txt"]


async def test_ooxml_spoofed_bomb_macros_activex_and_external_rels_rejected(
    client: AsyncClient,
) -> None:
    """OOXML validation detects decompressed bombs and blocks macros/ActiveX/external rels."""
    import struct

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "ooxml-adv@example.com",
            "full_name": "OOXML Adv",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "OOXML Adv Org"})).json()[
        "id"
    ]

    # 1. Spoofed ZipInfo header claiming file_size=10 while decompressing 5 MiB of zeros
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        zf.writestr("word/bomb.xml", b"0" * (5 * 1024 * 1024))
    raw_zip = bytearray(bomb_buf.getvalue())
    # Patch central directory uncompressed size for bomb.xml to spoof tiny size (10)
    cd_offset = raw_zip.rfind(b"PK\x01\x02")
    assert cd_offset != -1
    struct.pack_into("<I", raw_zip, cd_offset + 24, 10)
    assert (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("spoof_bomb.docx", bytes(raw_zip), "application/octet-stream")},
        )
    ).status_code == 415

    # 2. VBA macro archive rejected
    vba_buf = io.BytesIO()
    with zipfile.ZipFile(vba_buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        zf.writestr("word/vbaProject.bin", b"\xd0\xcf\x11\xe0macro")
    assert (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("macro.docx", vba_buf.getvalue(), "application/octet-stream")},
        )
    ).status_code == 415

    # 3. ActiveX archive rejected
    ax_buf = io.BytesIO()
    with zipfile.ZipFile(ax_buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        zf.writestr("word/activeX/activeX1.xml", "<ocx/>")
    assert (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("activex.docx", ax_buf.getvalue(), "application/octet-stream")},
        )
    ).status_code == 415

    # 4. External relationship TargetMode="External" rejected
    rel_buf = io.BytesIO()
    rel_xml = (
        '<?xml version="1.0"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/attachedTemplate" '
        'Target="https://attacker.example/template.dotm" TargetMode="External"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(rel_buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<document/>")
        zf.writestr("word/_rels/document.xml.rels", rel_xml)
    assert (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("external_rel.docx", rel_buf.getvalue(), "application/octet-stream")},
        )
    ).status_code == 415


async def test_text_upload_utf8_and_nul_across_chunk_boundaries_and_filename_preservation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Text validation checks UTF-8 and NUL across >8192 bytes; sanitize_filename keeps ext."""
    from collections.abc import AsyncIterator

    from app.documents.mime import validate_text_stream_chunks

    # Extension-preserving filename sanitization and Content-Disposition encoding
    long_docx = ("x" * 270) + ".docx"
    sanitized_long = sanitize_filename(long_docx)
    assert len(sanitized_long) == 255
    assert sanitized_long.endswith(".docx")
    assert sanitize_filename(r"..\..\secret\report.xlsx") == "report.xlsx"

    # Chunk-boundary NUL detection
    async def _nul_chunks() -> AsyncIterator[bytes]:
        yield b"valid line\n"
        yield b"split" + b"\x00byte"

    with pytest.raises(UnsupportedMediaTypeError):
        _ = [c async for c in validate_text_stream_chunks(_nul_chunks())]

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "txt-stream@example.com",
            "full_name": "Txt Stream",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Txt Stream Org"})).json()[
        "id"
    ]

    # 1. Valid multi-byte UTF-8 character ('€' = \xe2\x82\xac) split across byte 8192 succeeds
    split_utf8 = (b"a" * 8191) + "€".encode() + (b"b" * 100)
    up_ok = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("split_utf8.txt", split_utf8, "text/plain")},
    )
    assert up_ok.status_code == 201

    # 2. Invalid UTF-8 after byte 8192 fails cleanly (415) with no stored artifact
    bad_utf8 = (b"a" * 9000) + b"\xff\xfe\xfd"
    assert (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("late_bad_utf8.txt", bad_utf8, "text/plain")},
        )
    ).status_code == 415

    # 3. NUL byte after byte 8192 fails cleanly (415)
    bad_nul = (b"a" * 9000) + b"\x00" + (b"b" * 100)
    assert (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("late_nul.txt", bad_nul, "text/plain")},
        )
    ).status_code == 415

    # Content-Disposition quotes slashes with safe=""
    dl = await client.get(
        f"/api/v1/documents/{up_ok.json()['id']}/download",
        headers={"X-Organization-Id": org_id},
    )
    assert dl.status_code == 200
    assert "filename*=UTF-8''split_utf8.txt" in dl.headers["content-disposition"]


async def test_upload_document_concurrent_org_deactivation_aborts_cleanly(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent org deactivation during upload streaming aborts TX2 and cleans storage."""
    import asyncio

    from app.auth.repository import AuthRepository
    from app.organizations.service import OrganizationService

    await client.post(
        "/api/v1/auth/register",
        json={"email": "up-deact@example.com", "full_name": "Up Deact", "password": "Password123!"},
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Upload Deact Org"})
    assert org_res.status_code == 201
    org_data = org_res.json()
    org_id = org_data["id"]

    stream_finished = asyncio.Event()
    allow_tx2 = asyncio.Event()
    orig_put_stream = LocalStorageBackend.put_stream
    staged_key_holder: list[str] = []

    async def _slow_put_stream(
        self: LocalStorageBackend,
        storage_key: str,
        chunks: Any,
        *,
        max_bytes: int,
        content_type: str | None = None,
    ) -> Any:
        staged_key_holder.append(storage_key)
        res = await orig_put_stream(
            self, storage_key, chunks, max_bytes=max_bytes, content_type=content_type
        )
        stream_finished.set()
        await allow_tx2.wait()
        return res

    monkeypatch.setattr(LocalStorageBackend, "put_stream", _slow_put_stream)

    up_task = asyncio.create_task(
        client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("race_upload.txt", b"Race upload payload", "text/plain")},
        )
    )
    await asyncio.wait_for(stream_finished.wait(), timeout=5)

    async with admin_session_factory() as db:
        actor = await AuthRepository.get_user_by_email(db, "up-deact@example.com")
        assert actor is not None

    deact_org = await OrganizationService.deactivate_organization(
        admin_session_factory,
        org_id=org_data["id"],
        actor=actor,
        confirm_name=org_data["name"],
        confirm_slug=org_data["slug"],
        current_password="Password123!",
        reason="Deactivate during upload streaming",
        drain_timeout_seconds=3.0,
    )
    assert deact_org.lifecycle_status == "deactivated"

    allow_tx2.set()
    up_res = await asyncio.wait_for(up_task, timeout=5)
    assert up_res.status_code == 409
    assert up_res.json()["error"]["code"] == "org_not_active"

    # Zero Document/ProcessingJob rows committed, intent aborted, and staged file deleted
    storage = LocalStorageBackend(get_test_settings().local_storage_dir)
    assert len(staged_key_holder) == 1
    assert not await storage.exists(staged_key_holder[0])

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_data["id"])
        doc_count = (
            await db.execute(
                text("SELECT COUNT(*) FROM public.documents WHERE organization_id = :o"),
                {"o": org_data["id"]},
            )
        ).scalar_one()
        job_count = (
            await db.execute(
                text("SELECT COUNT(*) FROM public.processing_jobs WHERE organization_id = :o"),
                {"o": org_data["id"]},
            )
        ).scalar_one()
        intent_status = (
            await db.execute(
                text("SELECT status::text FROM public.upload_intents WHERE organization_id = :o"),
                {"o": org_data["id"]},
            )
        ).scalar_one()
        assert doc_count == 0
        assert job_count == 0
        assert intent_status == "aborted"


async def test_cleanup_staged_upload_preserves_object_after_ambiguous_commit(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambiguous commits preserve committed objects; failed DB checks retain staged objects."""
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.documents.service import _cleanup_staged_upload

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "ambig-commit@example.com",
            "full_name": "Ambig Commit",
            "password": "Password123!",
        },
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Ambig Commit Org"})
    org_id = org_res.json()["id"]

    orig_commit = AsyncSession.commit
    staged_key_holder: list[str] = []
    orig_put_stream = LocalStorageBackend.put_stream

    async def _capture_put_stream(
        self: LocalStorageBackend,
        storage_key: str,
        chunks: Any,
        *,
        max_bytes: int,
        content_type: str | None = None,
    ) -> Any:
        staged_key_holder.append(storage_key)
        return await orig_put_stream(
            self, storage_key, chunks, max_bytes=max_bytes, content_type=content_type
        )

    commit_raised = False

    async def _ambiguous_tx2_commit(self: AsyncSession) -> None:
        nonlocal commit_raised
        await orig_commit(self)
        # Fail after PostgreSQL commits TX2 (only after storage upload has staged)
        if staged_key_holder and not commit_raised:
            commit_raised = True
            raise ConnectionResetError("Simulated socket drop after server COMMIT")

    monkeypatch.setattr(LocalStorageBackend, "put_stream", _capture_put_stream)
    monkeypatch.setattr(AsyncSession, "commit", _ambiguous_tx2_commit)

    with pytest.raises(ConnectionResetError):
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("ambiguous_ok.txt", b"Important committed payload", "text/plain")},
        )

    monkeypatch.undo()

    storage = LocalStorageBackend(get_test_settings().local_storage_dir)
    assert len(staged_key_holder) == 1
    assert await storage.exists(staged_key_holder[0])

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        doc_count = (
            await db.execute(
                text("SELECT COUNT(*) FROM public.documents WHERE organization_id = :o"),
                {"o": org_id},
            )
        ).scalar_one()
        ver_count = (
            await db.execute(
                text("SELECT COUNT(*) FROM public.document_versions WHERE organization_id = :o"),
                {"o": org_id},
            )
        ).scalar_one()
        intent_status = (
            await db.execute(
                text("SELECT status::text FROM public.upload_intents WHERE organization_id = :o"),
                {"o": org_id},
            )
        ).scalar_one()
        assert doc_count == 1
        assert ver_count == 1
        assert intent_status == "committed"

    # Also verify that if DB state cannot be established during cleanup, storage object is retained
    orphan_key = f"{org_id}/orphan-unverified/test.txt"
    await storage.put_bytes(orphan_key, b"retain when db unreachable", content_type="text/plain")
    async with admin_session_factory() as db:

        async def _broken_execute(*args: Any, **kwargs: Any) -> Any:
            raise OSError("DB unavailable during reconciliation check")

        monkeypatch.setattr(AsyncSession, "execute", _broken_execute)
        await _cleanup_staged_upload(
            db,
            storage,
            organization_id=uuid.UUID(org_id),
            intent_id=uuid.uuid4(),
            storage_key=orphan_key,
            exc=RuntimeError("commit failure"),
        )
        monkeypatch.undo()

    assert await storage.exists(orphan_key)


def test_s3_storage_backend_init_normalizes_blank_credentials_and_preserves_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty/whitespace S3 options normalize to None for IAM role auth; explicit values stay."""
    import boto3  # type: ignore[import-untyped]

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    sentinel_client = object()

    def _fake_boto_client(*args: Any, **kwargs: Any) -> object:
        calls.append((args, kwargs))
        return sentinel_client

    monkeypatch.setattr(boto3, "client", _fake_boto_client)

    # 1. Empty strings (e.g. Docker Compose :- interpolation) -> None for IAM provider chain
    s3_empty = S3StorageBackend(
        bucket="docucentral-iam-test",
        region="ap-southeast-2",
        endpoint_url="",
        access_key_id="",
        secret_access_key="",
    )
    assert s3_empty._client is sentinel_client
    args, kwargs = calls[-1]
    assert args == ("s3",)
    assert kwargs["region_name"] == "ap-southeast-2"
    assert kwargs["endpoint_url"] is None
    assert kwargs["aws_access_key_id"] is None
    assert kwargs["aws_secret_access_key"] is None
    assert kwargs["config"].connect_timeout == 5
    assert kwargs["config"].read_timeout == 30
    assert kwargs["config"].retries == {"max_attempts": 3, "mode": "standard"}

    # 2. Whitespace-only values -> None (never passed as explicit empty credentials)
    S3StorageBackend(
        bucket="docucentral-iam-test",
        region="ap-southeast-2",
        endpoint_url="   \t ",
        access_key_id="  ",
        secret_access_key="\n\t",
    )
    _, kwargs = calls[-1]
    assert kwargs["endpoint_url"] is None
    assert kwargs["aws_access_key_id"] is None
    assert kwargs["aws_secret_access_key"] is None

    # 3. Explicit static credentials without custom endpoint (trimmed)
    S3StorageBackend(
        bucket="docucentral-static-test",
        region="us-east-1",
        endpoint_url="",
        access_key_id=" AKIAEXAMPLE ",
        secret_access_key=" secret-example ",
    )
    _, kwargs = calls[-1]
    assert kwargs["region_name"] == "us-east-1"
    assert kwargs["endpoint_url"] is None
    assert kwargs["aws_access_key_id"] == "AKIAEXAMPLE"
    assert kwargs["aws_secret_access_key"] == "secret-example"

    # 4. Custom S3-compatible endpoint + explicit static credentials (trimmed)
    S3StorageBackend(
        bucket="docucentral-r2-test",
        region="auto",
        endpoint_url=" https://r2.example.invalid ",
        access_key_id=" key1 ",
        secret_access_key=" sec1 ",
    )
    _, kwargs = calls[-1]
    assert kwargs["region_name"] == "auto"
    assert kwargs["endpoint_url"] == "https://r2.example.invalid"
    assert kwargs["aws_access_key_id"] == "key1"
    assert kwargs["aws_secret_access_key"] == "sec1"

    # 5. get_storage_backend(Settings) wiring with blank optional S3 fields
    settings = Settings(
        _env_file=None,
        app_env="test",
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        storage_backend="s3",
        s3_bucket="docucentral-iam-test",
        s3_region="ap-southeast-2",
        s3_endpoint_url="",
        s3_access_key_id="",
        s3_secret_access_key="",
    )
    backend = get_storage_backend(settings)
    assert isinstance(backend, S3StorageBackend)
    assert backend._client is sentinel_client
    _, kwargs = calls[-1]
    assert kwargs["region_name"] == "ap-southeast-2"
    assert kwargs["endpoint_url"] is None
    assert kwargs["aws_access_key_id"] is None
    assert kwargs["aws_secret_access_key"] is None
    assert len(calls) == 5
