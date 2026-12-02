"""Pluggable StorageBackend protocol with LocalStorageBackend and S3StorageBackend."""

import asyncio
import hashlib
import os
import re
import uuid
from collections.abc import AsyncIterator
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
        data = await self.get_bytes(storage_key)
        for i in range(0, len(data), chunk_size):
            yield data[i : i + chunk_size]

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
