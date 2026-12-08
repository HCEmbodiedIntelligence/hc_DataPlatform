from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, BinaryIO
from urllib.parse import quote, unquote, urlparse, urlsplit

from hc_data_platform.core.context import retain_current_writer_permit

from .checksums import normalize_etag
from .models import CompletedPartReference, MultipartPart, ObjectMetadata
from .ports import RoutedOssBucket
from .validation import validate_completion_parts


OSS_SINGLE_COPY_LIMIT = 512 * 1024 * 1024
OSS_COPY_PART_SIZE = 64 * 1024 * 1024


class S3ObjectStorage:
    """Production adapter for MinIO and other S3-compatible object stores.

    The injected client is a boto3 S3 client. Keeping construction outside this module lets
    deployments use their normal credential provider chain without importing boto3 in tests.
    """

    def __init__(self, client: Any, bucket: str, *, presign_client: Any | None = None) -> None:
        self._client = client
        self._presign_client = presign_client or client
        self._bucket = bucket

    @classmethod
    def from_boto3(cls, bucket: str, **client_options: Any) -> S3ObjectStorage:
        boto3 = importlib.import_module("boto3")
        return cls(boto3.client("s3", **client_options), bucket)

    def list_object_keys(self, prefix: str) -> tuple[str, ...]:
        keys, token = [], None
        while True:
            page = self._client.list_objects_v2(Bucket=self._bucket, Prefix=prefix,
                **({"ContinuationToken": token} if token else {}))
            keys.extend(str(o["Key"]) for o in page.get("Contents", ()))
            if not page.get("IsTruncated"):
                return tuple(keys)
            token = page["NextContinuationToken"]

    def delete_object(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)

    def create_multipart(self, key: str) -> str:
        if self.head(key) is not None:
            raise _immutable_object_exists()
        response = self._client.create_multipart_upload(Bucket=self._bucket, Key=key)
        return str(response["UploadId"])

    def presign_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        expires_seconds: int,
    ) -> str:
        retain_current_writer_permit(expires_seconds)
        return str(
            self._presign_client.generate_presigned_url(
                "upload_part",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "UploadId": upload_id,
                    "PartNumber": part_number,
                },
                ExpiresIn=expires_seconds,
                HttpMethod="PUT",
            )
        )

    def upload_part_stream(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        body: BinaryIO,
        size: int,
    ) -> MultipartPart:
        response = self._client.upload_part(
            Bucket=self._bucket,
            Key=key,
            UploadId=upload_id,
            PartNumber=part_number,
            Body=body,
            ContentLength=size,
        )
        return MultipartPart(
            part_number=part_number,
            etag=normalize_etag(str(response["ETag"])),
            size=size,
        )

    def list_parts(self, key: str, upload_id: str) -> list[MultipartPart]:
        marker = 0
        found: list[MultipartPart] = []
        while True:
            response = self._client.list_parts(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                PartNumberMarker=marker,
            )
            for value in response.get("Parts", []):
                found.append(
                    MultipartPart(
                        part_number=int(value["PartNumber"]),
                        etag=normalize_etag(str(value["ETag"])),
                        size=int(value["Size"]),
                    )
                )
            if not response.get("IsTruncated", False):
                return sorted(found, key=lambda part: part.part_number)
            marker = int(response["NextPartNumberMarker"])

    def complete_multipart(
        self,
        key: str,
        upload_id: str,
        parts: Sequence[CompletedPartReference],
    ) -> ObjectMetadata:
        validate_completion_parts(parts, self.list_parts(key, upload_id))
        if self.head(key) is not None:
            raise _immutable_object_exists()
        try:
            self._client.complete_multipart_upload(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                IfNoneMatch="*",
                MultipartUpload={
                    "Parts": [{"PartNumber": part.part_number, "ETag": part.etag} for part in parts]
                },
            )
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise
        metadata = self.head(key)
        if metadata is None:
            raise RuntimeError("completed S3 multipart object is not visible")
        return metadata

    def abort_multipart(self, key: str, upload_id: str) -> None:
        self._client.abort_multipart_upload(
            Bucket=self._bucket,
            Key=key,
            UploadId=upload_id,
        )

    def authorize_existing_object(self, uri: str, expected_key: str) -> ObjectMetadata:
        key = _authorized_key(uri, scheme="s3", bucket=self._bucket, expected_key=expected_key)
        metadata = self.head(key)
        if metadata is None:
            raise _object_reference_not_found()
        return metadata

    def head(self, key: str) -> ObjectMetadata | None:
        try:
            response = self._client.head_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            if _not_found(exc):
                return None
            raise
        raw_crc = response.get("Metadata", {}).get("crc64")
        crc64 = None if raw_crc is None else int(raw_crc)
        return ObjectMetadata(
            key=key,
            size=int(response["ContentLength"]),
            crc64=crc64,
            etag=normalize_etag(str(response.get("ETag", "unknown"))),
        )

    def read_chunks(self, key: str, chunk_size: int = 8 * 1024 * 1024) -> Iterable[bytes]:
        response = self._client.get_object(Bucket=self._bucket, Key=key)
        body = response["Body"]
        try:
            yield from body.iter_chunks(chunk_size=chunk_size)
        finally:
            body.close()

    def read_range(self, key: str, start: int, end: int) -> bytes:
        if start < 0 or end < start:
            raise ValueError("invalid object byte range")
        if start == end:
            return b""
        response = self._client.get_object(
            Bucket=self._bucket,
            Key=key,
            Range=f"bytes={start}-{end - 1}",
        )
        body = response["Body"]
        try:
            return bytes(body.read())
        finally:
            body.close()

    def presign_read(
        self, key: str, expires_seconds: int, *, download_name: str | None = None
    ) -> str:
        if expires_seconds < 1:
            raise ValueError("expires_seconds must be positive")
        return str(
            self._presign_client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    # The source URL is credential-like evidence. Keep a browser
                    # or intermediary from retaining its successful response.
                    "ResponseCacheControl": "no-store",
                    **(
                        {
                            "ResponseContentDisposition": "attachment; filename*=UTF-8''"
                            + quote(download_name, safe="")
                        }
                        if download_name
                        else {}
                    ),
                },
                ExpiresIn=expires_seconds,
                HttpMethod="GET",
            )
        )

    def put_json(self, key: str, value: dict[str, Any], *, if_none_match: bool) -> ObjectMetadata:
        body = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        arguments: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": body,
            "ContentType": "application/json",
        }
        if if_none_match:
            arguments["IfNoneMatch"] = "*"
        try:
            self._client.put_object(**arguments)
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise
        metadata = self.head(key)
        if metadata is None:
            raise RuntimeError("written S3 object is not visible")
        return metadata

    def put_bytes(self, key: str, body: bytes, *, if_none_match: bool) -> None:
        arguments: dict[str, Any] = {"Bucket": self._bucket, "Key": key, "Body": body}
        if if_none_match:
            arguments["IfNoneMatch"] = "*"
        try:
            self._client.put_object(**arguments)
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise


class OssObjectStorage:
    """Production adapter for Alibaba Cloud OSS Python SDK V1 buckets."""

    def __init__(
        self,
        bucket: Any,
        *,
        presign_bucket: Any | None = None,
        zip_sources: Any | None = None,
        part_info_factory: Callable[[int, str, int], Any] | None = None,
    ) -> None:
        self.zip_sources = zip_sources
        self._bucket = bucket
        self._presign_bucket = presign_bucket or bucket
        self._part_info_factory = part_info_factory or _oss_part_info

    def immutable_write_target(self, key, size, sha256):
        from .models import ObjectIntegrityError

        bucket = self._bucket
        if not isinstance(bucket, RoutedOssBucket) or not bucket.remote_only:
            return None
        legacy = bucket.legacy_metadata_if_remote_missing(key)
        if legacy:
            _, meta = legacy
            if meta.content_length != size or meta.headers["x-oss-meta-sha256"] != sha256:
                raise ObjectIntegrityError("existing legacy cache identity differs from immutable write")
        # Reads can still use a legacy-only object. A publish retry must prove
        # durability against physical OSS even when those same bytes exist locally.
        return OssObjectStorage(bucket.remote, part_info_factory=self._part_info_factory)

    def list_object_keys(self, prefix: str) -> tuple[str, ...]:
        import oss2
        return tuple(item.key for item in oss2.ObjectIteratorV2(self._bucket, prefix=prefix))

    def persistent_oss_uri(self, key: str) -> str:
        return _reference_uri(self._bucket.bucket_name, self._bucket.physical_key(key))

    def inspect_reference(self, uri: str, *, max_files: int = 10000) -> dict[str, Any]:
        bucket = self._bucket.bucket_name
        prefix = _normalize_prefix(getattr(self._bucket, "key_prefix", ""))
        if self.zip_sources and self.zip_sources.allows(uri):
            parsed = urlparse(uri)
            managed = parsed.netloc == bucket and _reference_key(uri, bucket).startswith(prefix)
            inventory = self.zip_sources.inventory(uri, managed=managed)
            if inventory is not None:
                return inventory
        key = _reference_key(uri, bucket, prefix)
        logical = key[len(prefix) :]
        exact = None if key.endswith("/") else self.head(logical)
        root = key.rpartition("/")[0] if exact else key.rstrip("/")
        files = []
        if exact:
            files.append(
                dict(
                    path=key.rsplit("/", 1)[-1],
                    object_key=_reference_uri(bucket, key),
                    size=exact.size,
                    etag=exact.etag,
                )
            )
        else:
            token = ""
            while True:
                page = self._bucket.list_objects_v2(
                    prefix=logical.rstrip("/") + "/", continuation_token=token, max_keys=1000
                )
                for item in page.object_list:
                    if item.key.endswith("/"):
                        continue
                    physical = prefix + item.key
                    files.append(
                        dict(
                            path=physical[len(root) + 1 :],
                            object_key=_reference_uri(bucket, physical),
                            size=int(item.size),
                            etag=normalize_etag(str(item.etag)),
                        )
                    )
                    if len(files) > max_files:
                        raise ValueError("一次最多导入 10000 个文件，请选择更小的目录。")
                if not page.is_truncated:
                    break
                next_token = page.next_continuation_token
                if not next_token or next_token == token:
                    raise ValueError("OSS 列举未能继续，请重试。")
                token = next_token
        if not files:
            raise ValueError("OSS 地址下没有文件，请检查地址和读取权限。")
        return dict(
            source_uri=_reference_uri(bucket, key) + ("/" if not exact else ""),
            source_prefix=_reference_uri(bucket, root),
            files=sorted(files, key=lambda f: f["path"]),
        )

    def delete_object(self, key: str) -> None:
        self._bucket.delete_object(key)

    def can_server_copy(self, key: str) -> bool:
        if "read_chunks" in vars(self):
            return False
        if self.zip_sources and _is_zip_member(self.zip_sources, key):
            return False
        bucket = self._bucket
        if hasattr(bucket, "remote") and hasattr(bucket, "local_key"):
            if getattr(bucket, "cache", None) is not None and (
                bucket.local_key(key) is not None or bucket.legacy_metadata_if_remote_missing(key) is not None
            ):
                return False
            bucket = bucket.remote
        delegate = getattr(bucket, "_delegate", bucket)
        return bool(getattr(bucket, "bucket_name", None)) and (
            callable(getattr(delegate, "copy_object", None))
            or callable(getattr(delegate, "upload_part_copy", None))
        )

    def copy_object(self, src_key: str, dst_key: str) -> str:
        bucket = getattr(self._bucket, "remote", self._bucket)
        bucket_name = getattr(bucket, "bucket_name", None)
        if not bucket_name:
            raise RuntimeError("OSS bucket adapter does not expose its bucket name")
        meta = self.head(src_key)
        if meta is None:
            raise _object_reference_not_found()
        if self.head(dst_key) is not None:
            raise _immutable_object_exists()
        delegate = getattr(bucket, "_delegate", bucket)
        if meta.size <= OSS_SINGLE_COPY_LIMIT and callable(getattr(delegate, "copy_object", None)):
            try:
                result = bucket.copy_object(
                    bucket_name,
                    src_key,
                    dst_key,
                    headers={"x-oss-forbid-overwrite": "true"},
                )
            except Exception as exc:
                if _precondition_failed(exc):
                    raise _immutable_object_exists() from exc
                raise
            etag = getattr(result, "etag", None)
            if not etag:
                head = self.head(dst_key)
                etag = head.etag if head is not None else ""
            return normalize_etag(str(etag))

        part_size = max(OSS_COPY_PART_SIZE, (meta.size + 9999) // 10000)
        try:
            upload_id = str(
                bucket.init_multipart_upload(
                    dst_key,
                    headers={"x-oss-forbid-overwrite": "true"},
                ).upload_id
            )
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise
        try:
            part_infos = []
            part_number = 1
            start = 0
            while start < meta.size:
                end = min(start + part_size, meta.size)
                res = bucket.upload_part_copy(
                    bucket_name,
                    src_key,
                    (start, end - 1),
                    dst_key,
                    upload_id,
                    part_number,
                )
                part_infos.append(
                    self._part_info_factory(
                        part_number,
                        normalize_etag(str(res.etag)),
                        end - start,
                    )
                )
                start = end
                part_number += 1
            try:
                comp = bucket.complete_multipart_upload(
                    dst_key,
                    upload_id,
                    part_infos,
                    headers={"x-oss-forbid-overwrite": "true"},
                )
            except Exception as exc:
                if _precondition_failed(exc):
                    raise _immutable_object_exists() from exc
                raise
            upload_id = None
            etag = getattr(comp, "etag", None)
            if not etag:
                head = self.head(dst_key)
                etag = head.etag if head is not None else ""
            return normalize_etag(str(etag))
        finally:
            if upload_id is not None:
                bucket.abort_multipart_upload(dst_key, upload_id)

    def create_multipart(self, key: str) -> str:
        if self.head(key) is not None:
            raise _immutable_object_exists()
        return str(
            self._bucket.init_multipart_upload(
                key,
                headers={"x-oss-forbid-overwrite": "true"},
            ).upload_id
        )

    def presign_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        expires_seconds: int,
    ) -> str:
        retain_current_writer_permit(expires_seconds)
        return str(
            self._presign_bucket.sign_url(
                "PUT",
                key,
                expires_seconds,
                params={"uploadId": upload_id, "partNumber": str(part_number)},
                slash_safe=True,
            )
        )

    def upload_part_stream(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        body: BinaryIO,
        size: int,
    ) -> MultipartPart:
        result = self._bucket.upload_part(
            key,
            upload_id,
            part_number,
            body,
            headers={"Content-Length": str(size)},
        )
        headers = getattr(result, "headers", {})
        raw_crc64 = _case_insensitive_header(headers, "x-oss-hash-crc64ecma")
        return MultipartPart(
            part_number=part_number,
            etag=normalize_etag(str(result.etag)),
            size=size,
            crc64=None if raw_crc64 is None else int(raw_crc64),
        )

    def list_parts(self, key: str, upload_id: str) -> list[MultipartPart]:
        marker = "0"
        found: list[MultipartPart] = []
        while True:
            result = self._bucket.list_parts(key, upload_id, marker=marker, max_parts=1000)
            for value in result.parts:
                headers = getattr(value, "headers", {})
                raw_crc64 = _case_insensitive_header(headers, "x-oss-hash-crc64ecma")
                found.append(
                    MultipartPart(
                        part_number=int(value.part_number),
                        etag=normalize_etag(str(value.etag)),
                        size=int(value.size),
                        crc64=None if raw_crc64 is None else int(raw_crc64),
                    )
                )
            if not result.is_truncated:
                return sorted(found, key=lambda part: part.part_number)
            next_marker = str(result.next_marker)
            if not next_marker.isdecimal() or int(next_marker) <= int(marker):
                raise ValueError("OSS ListParts returned a non-advancing marker")
            marker = next_marker

    def complete_multipart(
        self,
        key: str,
        upload_id: str,
        parts: Sequence[CompletedPartReference],
    ) -> ObjectMetadata:
        uploaded = self.list_parts(key, upload_id)
        validate_completion_parts(parts, uploaded)
        if self.head(key) is not None:
            raise _immutable_object_exists()
        sizes = {part.part_number: part.size for part in uploaded}
        part_infos = [
            self._part_info_factory(part.part_number, part.etag, sizes[part.part_number])
            for part in parts
        ]
        try:
            self._bucket.complete_multipart_upload(
                key,
                upload_id,
                part_infos,
                headers={"x-oss-forbid-overwrite": "true"},
            )
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise
        metadata = self.head(key)
        if metadata is None:
            raise RuntimeError("completed OSS multipart object is not visible")
        return metadata

    def abort_multipart(self, key: str, upload_id: str) -> None:
        self._bucket.abort_multipart_upload(key, upload_id)

    def authorize_existing_object(self, uri: str, expected_key: str) -> ObjectMetadata:
        bucket_name = str(
            getattr(self._bucket, "bucket_name", None) or getattr(self._bucket, "name", None) or ""
        )
        if not bucket_name:
            raise RuntimeError("OSS bucket adapter does not expose its bucket name")
        prefix = getattr(self._bucket, "key_prefix", "")
        key = _authorized_key(
            uri,
            scheme="oss",
            bucket=bucket_name,
            expected_key=prefix + expected_key,
        )
        metadata = self.head(key[len(prefix):])
        if metadata is None:
            raise _object_reference_not_found()
        return metadata

    def head(self, key: str) -> ObjectMetadata | None:
        if self.zip_sources and _is_zip_member(self.zip_sources, key):
            return self.zip_sources.head(key)
        try:
            result = self._bucket.get_object_meta(key)
        except Exception as exc:
            if _not_found(exc):
                return None
            raise
        headers = result.headers
        raw_crc64 = _case_insensitive_header(headers, "x-oss-hash-crc64ecma")
        size = _case_insensitive_header(headers, "content-length")
        etag = getattr(result, "etag", None) or _case_insensitive_header(headers, "etag")
        if size is None:
            raise RuntimeError("OSS object metadata has no content-length")
        return ObjectMetadata(
            key=key,
            size=int(size),
            crc64=None if raw_crc64 is None else int(raw_crc64),
            etag=normalize_etag(str(etag)),
        )

    def read_registered_zip_member(self, key, size, etag):
        if self.zip_sources is None:
            raise ValueError("ZIP source access is unavailable")
        return self.zip_sources.chunks(key, 8 * 1024**2, expected_version=(etag, size))

    def read_chunks(self, key: str, chunk_size: int = 8 * 1024 * 1024) -> Iterable[bytes]:
        if self.zip_sources and _is_zip_member(self.zip_sources, key):
            yield from self.zip_sources.chunks(key, chunk_size)
            return
        result = self._bucket.get_object(key)
        try:
            while chunk := result.read(chunk_size):
                yield bytes(chunk)
        finally:
            close = getattr(result, "close", None)
            if close is not None:
                close()

    def read_range(self, key: str, start: int, end: int) -> bytes:
        if start < 0 or end < start:
            raise ValueError("invalid object byte range")
        if start == end:
            return b""
        if self.zip_sources and _is_zip_member(self.zip_sources, key):
            return b"".join(self.zip_sources.chunks(key, 1024**2, start=start, end=end))
        result = self._bucket.get_object(key, byte_range=(start, end - 1))
        try:
            return bytes(result.read())
        finally:
            close = getattr(result, "close", None)
            if close is not None:
                close()

    def presign_read(
        self, key: str, expires_seconds: int, *, download_name: str | None = None
    ) -> str:
        if expires_seconds < 1:
            raise ValueError("expires_seconds must be positive")
        if self.zip_sources and _is_zip_member(self.zip_sources, key):
            return self.zip_sources.presign_member(key, expires_seconds, download_name)
        return str(
            self._presign_bucket.sign_url(
                "GET",
                key,
                expires_seconds,
                params={
                    "response-cache-control": "no-store",
                    **(
                        {
                            "response-content-disposition": "attachment; filename*=UTF-8''"
                            + quote(download_name, safe="")
                        }
                        if download_name
                        else {}
                    ),
                },
                slash_safe=True,
            )
        )

    def put_json(self, key: str, value: dict[str, Any], *, if_none_match: bool) -> ObjectMetadata:
        body = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        headers = {"x-oss-forbid-overwrite": "true"} if if_none_match else None
        try:
            self._bucket.put_object(key, body, headers=headers)
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise
        metadata = self.head(key)
        if metadata is None:
            raise RuntimeError("written OSS object is not visible")
        return metadata

    def put_bytes(self, key: str, body: bytes, *, if_none_match: bool) -> None:
        headers = {"x-oss-forbid-overwrite": "true"} if if_none_match else None
        try:
            self._bucket.put_object(key, body, headers=headers)
        except Exception as exc:
            if _precondition_failed(exc):
                raise _immutable_object_exists() from exc
            raise


def _oss_part_info(part_number: int, etag: str, size: int) -> Any:
    models = importlib.import_module("oss2.models")
    return models.PartInfo(part_number, etag, size=size)


def _case_insensitive_header(headers: Mapping[str, Any], name: str) -> Any | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def _not_found(exc: Exception) -> bool:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if status == 404:
        return True
    response = getattr(exc, "response", {})
    if isinstance(response, Mapping):
        metadata = response.get("ResponseMetadata", {})
        error = response.get("Error", {})
        return metadata.get("HTTPStatusCode") == 404 or error.get("Code") in {
            "404",
            "NoSuchKey",
            "NotFound",
        }
    return False


def _precondition_failed(exc: Exception) -> bool:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if status in {409, 412}:
        return True
    response = getattr(exc, "response", {})
    if isinstance(response, Mapping):
        metadata = response.get("ResponseMetadata", {})
        error = response.get("Error", {})
        return metadata.get("HTTPStatusCode") in {409, 412} or error.get("Code") in {
            "409",
            "412",
            "ConditionalRequestConflict",
            "ObjectAlreadyExists",
            "PreconditionFailed",
        }
    return False


def _authorized_key(uri: str, *, scheme: str, bucket: str, expected_key: str) -> str:
    parsed = urlparse(uri)
    key = unquote(parsed.path.lstrip("/"))
    if (
        parsed.scheme != scheme
        or parsed.netloc != bucket
        or parsed.params
        or parsed.query
        or parsed.fragment
        or key != expected_key
        or "\\" in key
        or any(part in {"", ".", ".."} for part in key.split("/"))
    ):
        from hc_data_platform.core.errors import problem

        raise problem(
            status=422,
            code="OBJECT_STORAGE_REFERENCE_INVALID",
            title="Object storage reference is invalid",
            detail=(
                "Only an address in the configured bucket that exactly matches the "
                "expected immutable Raw key can be registered."
            ),
        )
    return key


def _object_reference_not_found() -> Exception:
    from hc_data_platform.core.errors import problem

    return problem(
        status=404,
        code="OBJECT_STORAGE_OBJECT_NOT_FOUND",
        title="Object storage object not found",
        detail="The authorized object does not exist.",
    )


def _immutable_object_exists() -> Exception:
    from hc_data_platform.core.errors import problem

    return problem(
        status=409,
        code="OBJECT_ALREADY_EXISTS",
        title="Immutable object already exists",
        detail="Raw and manifest objects cannot be overwritten.",
    )


def _is_zip_member(zip_sources: Any, key: str) -> bool:
    check = getattr(zip_sources, "is_member", None)
    if callable(check):
        return bool(check(key))
    return key.startswith("oss://") and "#zip=" in key


def _normalize_prefix(value: str) -> str:
    value = value.rstrip("/")
    if not value:
        return ""
    if (
        "\\" in value
        or any(ord(c) < 32 for c in value)
        or any(p in {"", ".", ".."} for p in value.split("/"))
    ):
        raise ValueError("invalid OSS key prefix")
    return value + "/"


def _reference_uri(bucket: str, key: str) -> str:
    return f"oss://{bucket}/{quote(key, safe='/')}".rstrip("/")


def _reference_key(uri: str, bucket: str, prefix: str = "") -> str:
    parsed = urlsplit(uri)
    key = unquote(parsed.path.lstrip("/"))
    if (
        parsed.scheme != "oss"
        or parsed.netloc != bucket
        or parsed.query
        or parsed.fragment
        or not key
        or "\\" in key
        or any(ord(c) < 32 for c in key)
        or any(p in {"", ".", ".."} for p in key.rstrip("/").split("/"))
        or (prefix and not key.startswith(prefix))
    ):
        raise ValueError("地址必须属于平台已配置的 OSS Bucket 和存储目录，且不能包含签名参数。")
    return key
