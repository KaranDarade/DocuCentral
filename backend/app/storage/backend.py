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

from botocore.config import Config as BotoConfig  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from app.core.config import Settings
from app.core.exceptions import (
    AppError,
    BadRequestError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
)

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

    async def prepare_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]: ...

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

    async def prepare_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]:
        path = self._resolve_path(storage_key)

        def _open_file() -> Any:
            return path.open("rb")

        try:
            fh = await asyncio.to_thread(_open_file)
        except (FileNotFoundError, IsADirectoryError) as exc:
            raise NotFoundError("Stored document content not found.") from exc
        except OSError as exc:
            raise ServiceUnavailableError(
                "Document storage is temporarily unavailable.",
                code="storage_unavailable",
            ) from exc

        def _read_chunk(handle: Any) -> bytes:
            return bytes(handle.read(chunk_size))

        async def _stream() -> AsyncIterator[bytes]:
            try:
                while True:
                    chunk = await asyncio.to_thread(_read_chunk, fh)
                    if not chunk:
                        break
                    yield chunk
            finally:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(fh.close)

        return _stream()

    async def open_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]:
        stream = await self.prepare_stream(storage_key, chunk_size=chunk_size)
        try:
            async for chunk in stream:
                yield chunk
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await aclose()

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

        def _collect_dirs_and_files() -> list[StoredObjectInventoryEntry]:
            base = (
                _win_long_path(self.root / clean_prefix)
                if clean_prefix
                else _win_long_path(self.root)
            )
            if not base.exists() or base.is_symlink():
                return []
            entries: list[StoredObjectInventoryEntry] = []
            stack: list[Path] = [base]
            resolved_root = _win_long_path(self.root)
            while stack:
                current = stack.pop()
                try:
                    with os.scandir(current) as it:
                        dir_items = list(it)
                except OSError:
                    continue
                for item in dir_items:
                    if item.name.startswith("."):
                        continue
                    try:
                        if item.is_symlink():
                            continue
                        if item.is_dir(follow_symlinks=False):
                            stack.append(Path(item.path))
                        elif item.is_file(follow_symlinks=False):
                            p = Path(item.path)
                            rel = p.relative_to(resolved_root).as_posix()
                            stat_res = item.stat(follow_symlinks=False)
                            entries.append(
                                StoredObjectInventoryEntry(
                                    storage_key=rel, size_bytes=stat_res.st_size
                                )
                            )
                    except OSError:
                        continue
            return entries

        for entry in await asyncio.to_thread(_collect_dirs_and_files):
            yield entry


def _map_s3_error(exc: Exception, *, default_message: str) -> AppError:
    if isinstance(exc, AppError):
        return exc
    if isinstance(exc, KeyError):
        return NotFoundError("Stored document content not found.")
    if isinstance(exc, ClientError):
        err_code = str(exc.response.get("Error", {}).get("Code", ""))
        http_status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        if err_code in {"NoSuchKey", "404", "NotFound"} or http_status == 404:
            return NotFoundError("Stored document content not found.")
        return ServiceUnavailableError(default_message, code="storage_unavailable")
    if isinstance(exc, (BotoCoreError, TimeoutError, ConnectionError, OSError)):
        return ServiceUnavailableError(default_message, code="storage_unavailable")
    return ServiceUnavailableError(default_message, code="storage_unavailable")


class S3StorageBackend:
    """S3-compatible object storage backend (AWS S3, MinIO, Cloudflare R2)."""

    _DEFAULT_MULTIPART_PART_SIZE = 5 * 1024 * 1024  # 5 MiB S3 minimum part size

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        client: Any | None = None,
        multipart_part_size_bytes: int = _DEFAULT_MULTIPART_PART_SIZE,
    ) -> None:
        self.bucket = bucket
        self._part_size = max(1024, int(multipart_part_size_bytes))
        self._boto_config = BotoConfig(
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
        )
        norm_endpoint = endpoint_url.strip() if endpoint_url and endpoint_url.strip() else None
        norm_access = access_key_id.strip() if access_key_id and access_key_id.strip() else None
        norm_secret = (
            secret_access_key.strip() if secret_access_key and secret_access_key.strip() else None
        )
        if client is not None:
            self._client = client
        else:
            import boto3  # type: ignore[import-untyped]

            self._client = boto3.client(
                "s3",
                region_name=region,
                endpoint_url=norm_endpoint,
                aws_access_key_id=norm_access,
                aws_secret_access_key=norm_secret,
                config=self._boto_config,
            )

    async def put_bytes(
        self, storage_key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObjectInfo:
        validate_storage_key(storage_key)
        extra: dict[str, Any] = {"Bucket": self.bucket, "Key": storage_key, "Body": data}
        if content_type:
            extra["ContentType"] = content_type
        try:
            await asyncio.to_thread(self._client.put_object, **extra)
        except Exception as exc:
            raise _map_s3_error(exc, default_message="Object storage upload failed.") from exc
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
        hasher = hashlib.sha256()
        total_bytes = 0
        header = bytearray()
        part_buf = bytearray()
        upload_id: str | None = None
        parts: list[dict[str, Any]] = []
        part_number = 1

        async def _flush_part() -> None:
            nonlocal upload_id, part_number
            if upload_id is None:
                create_kwargs: dict[str, Any] = {"Bucket": self.bucket, "Key": storage_key}
                if content_type:
                    create_kwargs["ContentType"] = content_type
                created = await asyncio.to_thread(
                    self._client.create_multipart_upload, **create_kwargs
                )
                upload_id = str(created["UploadId"])
            part_bytes = bytes(part_buf)
            part_buf.clear()
            resp = await asyncio.to_thread(
                self._client.upload_part,
                Bucket=self.bucket,
                Key=storage_key,
                UploadId=upload_id,
                PartNumber=part_number,
                Body=part_bytes,
            )
            parts.append({"PartNumber": part_number, "ETag": resp["ETag"]})
            part_number += 1

        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                offset = 0
                chunk_len = len(chunk)
                while offset < chunk_len:
                    space = self._part_size - len(part_buf)
                    piece = chunk[offset : offset + space]
                    offset += len(piece)
                    total_bytes += len(piece)
                    if total_bytes > max_bytes:
                        raise PayloadTooLargeError(
                            f"File exceeds maximum allowed size of {max_bytes} bytes."
                        )
                    hasher.update(piece)
                    if len(header) < 8192:
                        need = 8192 - len(header)
                        header.extend(piece[:need])
                    part_buf.extend(piece)
                    if len(part_buf) >= self._part_size:
                        await _flush_part()

            if upload_id is None:
                single_body = bytes(part_buf)
                part_buf.clear()
                extra: dict[str, Any] = {
                    "Bucket": self.bucket,
                    "Key": storage_key,
                    "Body": single_body,
                }
                if content_type:
                    extra["ContentType"] = content_type
                await asyncio.to_thread(self._client.put_object, **extra)
            else:
                if part_buf:
                    await _flush_part()
                await asyncio.to_thread(
                    self._client.complete_multipart_upload,
                    Bucket=self.bucket,
                    Key=storage_key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                )
        except Exception as exc:
            if upload_id is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self._client.abort_multipart_upload,
                        Bucket=self.bucket,
                        Key=storage_key,
                        UploadId=upload_id,
                    )
            if isinstance(exc, (PayloadTooLargeError, BadRequestError, ServiceUnavailableError)):
                raise
            if isinstance(
                exc, (ClientError, BotoCoreError, TimeoutError, ConnectionError, OSError)
            ):
                raise _map_s3_error(exc, default_message="Object storage upload failed.") from exc
            raise

        return StoredObjectInfo(
            size_bytes=total_bytes,
            sha256=hasher.hexdigest(),
            header_bytes=bytes(header),
        )

    async def get_bytes(self, storage_key: str) -> bytes:
        validate_storage_key(storage_key)
        try:
            obj = await asyncio.to_thread(
                self._client.get_object, Bucket=self.bucket, Key=storage_key
            )
            body = obj.get("Body")
            if body is None:
                raise NotFoundError("Stored document content not found.")
            try:
                return bytes(await asyncio.to_thread(body.read))
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()
        except Exception as exc:
            raise _map_s3_error(exc, default_message="Object storage read failed.") from exc

    async def prepare_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]:
        validate_storage_key(storage_key)
        try:
            obj = await asyncio.to_thread(
                self._client.get_object, Bucket=self.bucket, Key=storage_key
            )
        except Exception as exc:
            raise _map_s3_error(exc, default_message="Object storage stream failed.") from exc

        body = obj.get("Body")
        if body is None:
            raise NotFoundError("Stored document content not found.")

        iter_chunks_fn = getattr(body, "iter_chunks", None)
        read_fn = getattr(body, "read", None)
        if not callable(iter_chunks_fn) and not callable(read_fn):
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
            raise ServiceUnavailableError(
                "Stored document stream body is unreadable.", code="storage_unavailable"
            )

        chunk_iter: Iterator[bytes] | None = (
            iter_chunks_fn(chunk_size=chunk_size) if callable(iter_chunks_fn) else None
        )

        async def _stream() -> AsyncIterator[bytes]:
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

        return _stream()

    async def open_stream(
        self, storage_key: str, *, chunk_size: int = 65536
    ) -> AsyncIterator[bytes]:
        stream = await self.prepare_stream(storage_key, chunk_size=chunk_size)
        try:
            async for chunk in stream:
                yield chunk
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await aclose()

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
