"""Pluggable StorageBackend protocol with LocalStorageBackend and S3StorageBackend."""

import asyncio
import contextlib
import hashlib
import os
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.core.config import Settings
from app.core.exceptions import BadRequestError, NotFoundError, PayloadTooLargeError

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def validate_storage_key(storage_key: str) -> str:
    """Validate normalized storage key and reject path traversal attempts."""
    if (
        not storage_key
        or len(storage_key) > 512
        or "\x00" in storage_key
        or "\\" in storage_key
        or storage_key.startswith("/")
        or ".." in storage_key.split("/")
        or not _SAFE_KEY_RE.match(storage_key)
    ):
        raise BadRequestError("Invalid storage key.", code="invalid_storage_key")
    return storage_key


@dataclass(frozen=True)
class StoredObjectInfo:
    size_bytes: int
    sha256: str
    header_bytes: bytes


@dataclass(frozen=True)
class StoredObjectInventoryEntry:
    storage_key: str
    size_bytes: int
    etag: str | None = None


class StorageBackend(Protocol):
    """Protocol implemented by local filesystem and S3-compatible object backends."""

    async def put_bytes(
        self, storage_key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObjectInfo: ...

    async def put_stream(
        self,
        storage_key: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
        content_type: str | None = None,
    ) -> StoredObjectInfo: ...

    async def get_bytes(self, storage_key: str) -> bytes: ...

    def open_stream(self, storage_key: str, *, chunk_size: int = 65536) -> AsyncIterator[bytes]: ...

    async def delete(self, storage_key: str) -> None: ...

    async def exists(self, storage_key: str) -> bool: ...

    def iter_objects(
        self, *, prefix: str = "orgs/"
    ) -> AsyncIterator[StoredObjectInventoryEntry]: ...


def _win_long_path(path: Path) -> Path:
    """Apply Windows extended-length path prefix when paths approach MAX_PATH."""
    if os.name == "nt":
        raw = str(path)
        if not raw.startswith("\\\\?\\") and len(raw) >= 200:
            if raw.startswith("\\\\"):
                return Path("\\\\?\\UNC\\" + raw[2:])
            return Path("\\\\?\\" + raw)
    return path


class LocalStorageBackend:
    """Atomic, traversal-safe local filesystem storage backend."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve()
        _win_long_path(self.root).mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, storage_key: str) -> Path:
        validate_storage_key(storage_key)
        candidate = (self.root / storage_key).resolve()
        if not candidate.is_relative_to(self.root):
            raise BadRequestError("Storage path escapes root.", code="invalid_storage_key")
        return _win_long_path(candidate)

    async def put_bytes(
        self, storage_key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObjectInfo:
        async def _single() -> AsyncIterator[bytes]:
            yield data

        return await self.put_stream(
            storage_key, _single(), max_bytes=max(len(data), 1), content_type=content_type
        )

    async def put_stream(
        self,
        storage_key: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
        content_type: str | None = None,
    ) -> StoredObjectInfo:
        _ = content_type
        dest = self._resolve_path(storage_key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest.with_name(f".{uuid.uuid4().hex[:12]}.tmp")

        hasher = hashlib.sha256()
        total_bytes = 0
        header = bytearray()

        try:
            with tmp_path.open("wb") as fh:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise PayloadTooLargeError(
                            f"File exceeds maximum allowed size of {max_bytes} bytes."
                        )
                    hasher.update(chunk)
                    if len(header) < 8192:
                        need = 8192 - len(header)
                        header.extend(chunk[:need])
                    await asyncio.to_thread(fh.write, chunk)
            await asyncio.to_thread(os.replace, tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        return StoredObjectInfo(
            size_bytes=total_bytes,
            sha256=hasher.hexdigest(),
            header_bytes=bytes(header),
        )

    async def get_bytes(self, storage_key: str) -> bytes:
        path = self._resolve_path(storage_key)
        if not path.is_file():
            raise NotFoundError("Stored document content not found.")
        return await asyncio.to_thread(path.read_bytes)

    async def open_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]:
        path = self._resolve_path(storage_key)
        if not path.is_file():
            raise NotFoundError("Stored document content not found.")

        def _read_chunk(fh: Any) -> bytes:
            return bytes(fh.read(chunk_size))

        with path.open("rb") as fh:
            while True:
                chunk = await asyncio.to_thread(_read_chunk, fh)
                if not chunk:
                    break
                yield chunk

    async def delete(self, storage_key: str) -> None:
        path = self._resolve_path(storage_key)
        await asyncio.to_thread(path.unlink, missing_ok=True)

    async def exists(self, storage_key: str) -> bool:
        path = self._resolve_path(storage_key)
        return await asyncio.to_thread(path.is_file)

    async def iter_objects(
        self, *, prefix: str = "orgs/"
    ) -> AsyncIterator[StoredObjectInventoryEntry]:
        clean_prefix = prefix.strip("/")

        def _collect() -> list[StoredObjectInventoryEntry]:
            base = (
                _win_long_path(self.root / clean_prefix)
                if clean_prefix
                else _win_long_path(self.root)
            )
            if not base.exists():
                return []
            entries: list[StoredObjectInventoryEntry] = []
            for p in base.rglob("*"):
                if not p.is_file() or p.name.startswith("."):
                    continue
                rel = p.relative_to(_win_long_path(self.root)).as_posix()
                entries.append(
                    StoredObjectInventoryEntry(storage_key=rel, size_bytes=p.stat().st_size)
                )
            return entries

        for entry in await asyncio.to_thread(_collect):
            yield entry


class S3StorageBackend:
    """S3-compatible object storage backend (AWS S3, MinIO, Cloudflare R2)."""

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        client: Any | None = None,
    ) -> None:
        self.bucket = bucket
        if client is not None:
            self._client = client
        else:
            import boto3  # type: ignore[import-untyped]

            self._client = boto3.client(
                "s3",
                region_name=region,
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
            )

    async def put_bytes(
        self, storage_key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObjectInfo:
        validate_storage_key(storage_key)
        extra: dict[str, Any] = {"Bucket": self.bucket, "Key": storage_key, "Body": data}
        if content_type:
            extra["ContentType"] = content_type
        await asyncio.to_thread(self._client.put_object, **extra)
        return StoredObjectInfo(
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            header_bytes=data[:8192],
        )

    async def put_stream(
        self,
        storage_key: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
        content_type: str | None = None,
    ) -> StoredObjectInfo:
        validate_storage_key(storage_key)
        buf = bytearray()
        async for chunk in chunks:
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                raise PayloadTooLargeError(
                    f"File exceeds maximum allowed size of {max_bytes} bytes."
                )
            buf.extend(chunk)
        return await self.put_bytes(storage_key, bytes(buf), content_type=content_type)

    async def get_bytes(self, storage_key: str) -> bytes:
        validate_storage_key(storage_key)
        try:
            obj = await asyncio.to_thread(
                self._client.get_object, Bucket=self.bucket, Key=storage_key
            )
            return bytes(await asyncio.to_thread(obj["Body"].read))
        except Exception as exc:
            raise NotFoundError("Stored document content not found.") from exc

    async def open_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]:
        validate_storage_key(storage_key)
        try:
            obj = await asyncio.to_thread(
                self._client.get_object, Bucket=self.bucket, Key=storage_key
            )
        except Exception as exc:
            raise NotFoundError("Stored document content not found.") from exc

        body = obj.get("Body")
        if body is None:
            raise NotFoundError("Stored document content not found.")

        iter_chunks_fn = getattr(body, "iter_chunks", None)
        read_fn = getattr(body, "read", None)
        chunk_iter: Iterator[bytes] | None = (
            iter_chunks_fn(chunk_size=chunk_size) if callable(iter_chunks_fn) else None
        )
        read_supports_size = True
        full_buffer_emitted = False

        try:
            while True:
                if chunk_iter is not None:
                    chunk = await asyncio.to_thread(next, chunk_iter, b"")
                    if not chunk:
                        break
                    yield bytes(chunk)
                elif callable(read_fn):
                    if read_supports_size:
                        try:
                            chunk = await asyncio.to_thread(read_fn, chunk_size)
                        except TypeError:
                            read_supports_size = False
                            continue
                        if not chunk:
                            break
                        yield bytes(chunk)
                    else:
                        if full_buffer_emitted:
                            break
                        full_bytes = bytes(await asyncio.to_thread(read_fn))
                        full_buffer_emitted = True
                        for idx in range(0, len(full_bytes), chunk_size):
                            yield full_bytes[idx : idx + chunk_size]
                else:
                    raise NotFoundError("Stored document stream body is unreadable.")
        finally:
            if chunk_iter is not None:
                iter_close = getattr(chunk_iter, "close", None)
                if callable(iter_close):
                    with contextlib.suppress(Exception):
                        iter_close()
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()

    async def delete(self, storage_key: str) -> None:
        validate_storage_key(storage_key)
        await asyncio.to_thread(self._client.delete_object, Bucket=self.bucket, Key=storage_key)

    async def exists(self, storage_key: str) -> bool:
        validate_storage_key(storage_key)
        try:
            await asyncio.to_thread(self._client.head_object, Bucket=self.bucket, Key=storage_key)
            return True
        except Exception:
            return False

    async def iter_objects(
        self, *, prefix: str = "orgs/"
    ) -> AsyncIterator[StoredObjectInventoryEntry]:
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token is not None:
                kwargs["ContinuationToken"] = token
            page = await asyncio.to_thread(self._client.list_objects_v2, **kwargs)
            for item in page.get("Contents") or []:
                yield StoredObjectInventoryEntry(
                    storage_key=str(item["Key"]),
                    size_bytes=int(item.get("Size", 0)),
                    etag=str(item["ETag"]).strip('"') if item.get("ETag") else None,
                )
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
            if not token:
                break


def get_storage_backend(settings: Settings) -> StorageBackend:
    """Instantiate configured StorageBackend from Settings."""
    if settings.storage_backend == "s3":
        if not settings.s3_bucket:
            raise RuntimeError("S3_BUCKET must be set when STORAGE_BACKEND=s3.")
        return S3StorageBackend(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=settings.s3_secret_access_key,
        )
    return LocalStorageBackend(settings.local_storage_dir)
